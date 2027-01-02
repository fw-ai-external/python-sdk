"""Deployment completions sampling with client-side tokenization (token-in, token-out)."""

from __future__ import annotations

import os
import json
import time
import uuid
import random
import asyncio
import logging
from math import ceil, isfinite
from typing import TYPE_CHECKING, Any, List, Literal, Mapping, Iterator, AsyncIterator
from contextlib import suppress, contextmanager
from collections import deque
from dataclasses import dataclass

import httpx

# The standalone TITO sidecar bundles this module without the training extras.
try:
    import orjson
except ImportError:
    orjson = None

try:
    import pydantic_core
except ImportError:
    pydantic_core = None

if TYPE_CHECKING:
    from transformers import PreTrainedTokenizerBase

from fireworks.training.sdk._sse import _SSEDecoder, _SSEProtocolError, _SSETruncationError, _UpstreamStreamError
from fireworks.training.sdk.errors import (
    DOCS_SDK,
    format_sdk_error,
    parse_retry_after,
    _FreeTierRateLimitNotice,
    _is_serverless_gateway_url,
    _attach_training_error_source,
    _serverless_gateway_source_error,
)
from fireworks.training.sdk.routing import (
    R3_TTL_HEADER,
    R3_STORE_HEADER,
    PROTECTED_STORE_PREFIX,
    REPLAY_ADMISSION_HEADER,
    REPLAY_RECIPIENT_HEADER,
    ROLLOUT_TOKENS_FORMAT_HEADER,
    RoutingReferences,
    RoutingMatrixFormat,
    routing_has_gaps,
    parse_protected_store,
    validate_rollout_tokens_references,
)
from fireworks.training.sdk._constants import (
    INFLIGHT_SAMPLING_HEADER,
    INFLIGHT_MIN_WEIGHT_VERSION_HEADER,
)
from fireworks.training.sdk._rest_client import _RestClient
from fireworks.training.sdk.sampling_observability import (
    REQUEST_ID_HEADER,
    ERROR_KIND_TIMEOUT,
    ERROR_KIND_CONNECTION,
    ERROR_KIND_HTTP_STATUS,
    ERROR_KIND_SSE_TRUNCATION,
    ERROR_KIND_UPSTREAM_STREAM,
    SamplingRequestError,
    DeploymentSamplerTimeoutError,
    clean_context,
    extract_request_id,
)

logger = logging.getLogger(__name__)

_SSE_EVIDENCE_LIMIT = 16 * 1024 * 1024


def _can_encode_completion_value(value: Any) -> bool:
    # orjson also accepts dataclasses and maps non-finite floats to null.
    # Leave arbitrary options to the strict stdlib encoder.
    if type(value) is list:
        return set(map(type, value)) <= {int, str}  # token IDs or stop sequences
    if type(value) is float:
        return isfinite(value)
    return value is None or type(value) in (str, int, bool)


def _encode_completion(payload: dict[str, Any]) -> bytes:
    if orjson is not None:
        with suppress(TypeError):  # e.g. integers outside orjson's 64-bit range
            # Check options first so structured requests skip the full token scan.
            options = (value for key, value in payload.items() if key != "prompt")
            if all(map(_can_encode_completion_value, options)) and _can_encode_completion_value(payload["prompt"]):
                return orjson.dumps(payload)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _decode_completion_event(data: str) -> Any:
    # Preserve arbitrary-size integers and non-finite logprobs. Fall back for
    # inputs such as lone surrogate escapes accepted by the stdlib.
    if pydantic_core is not None:
        try:
            return pydantic_core.from_json(data, allow_inf_nan=True, cache_strings="keys")
        except ValueError:
            pass
    return json.loads(data)


class _CompletionBody:
    def __init__(self, response: httpx.Response) -> None:
        self.prefix = bytearray()
        self.complete = False
        self._iterator = self._read(response)

    async def _read(self, response: httpx.Response) -> AsyncIterator[bytes]:
        async for raw in response.aiter_bytes():
            remaining = _SSE_EVIDENCE_LIMIT + 1 - len(self.prefix)
            if remaining:
                self.prefix.extend(raw[:remaining])
            # A buffered response delivers its whole decoded body in one chunk.
            if response.is_closed:
                self.complete = True
            yield raw
        self.complete = True

    def aiter_bytes(self) -> AsyncIterator[bytes]:
        return self._iterator


@contextmanager
def _sampling_response_evidence(response: httpx.Response, prompt: list[int], body: _CompletionBody) -> Iterator[None]:
    """Keep HTTP-200 stream decoding failures distinct from transport failures."""
    try:
        yield
    except Exception as error:
        error._fireworks_wire_status = response.status_code
        error._fireworks_response_request_id = extract_request_id(response.headers)
        error._fireworks_upstream_response_id = response.extensions.get("fireworks_upstream_response_id")
        error._fireworks_response_evidence = response
        if not isinstance(error, (_SSETruncationError, httpx.RequestError)):
            error._fireworks_http_status = response.status_code
        error._fireworks_prompt_token_ids = tuple(prompt)
        error._fireworks_sampled_response = {
            "sse_body": body.prefix[:_SSE_EVIDENCE_LIMIT].decode("utf-8", errors="replace"),
            "body_truncated": not body.complete or len(body.prefix) > _SSE_EVIDENCE_LIMIT,
        }
        raise


# Finished-choice fields describing R3 and top-K references in the trainer-shared store.
_STORAGE_REFERENCE_FIELDS = (
    "routing_references",
    "routing_matrix_format",
    "r3_store_id",
    "top_sampling_references",
    "top_sampling_format",
    "sampling_mask_format",
    "sampling_mask_references",
    "sample_extra_format",
    "sample_extra_references",
    "rollout_tokens_format",
    "rollout_tokens_references",
)
_PARQUET_CAPTURE_FIELDS = ("top_sampling_format", "sampling_mask", "sample_extra_format")
# Mirrors inference GeneratorParams.needs_sampling: any of these makes decoding deterministic.
_GREEDY_SETTINGS = (
    ("temperature", lambda value: value <= 0),
    ("top_p", lambda value: value <= 0),
    ("min_p", lambda value: value >= 1),
    ("top_k", lambda value: value == 1),
)

# Per-attempt ServerMetrics retained between drains. A training step drains
# far fewer; the cap only bounds memory for callers that never drain.
_RECENT_METRICS_MAX = 65_536
# Most recent attempts kept for timeout diagnostics, independent of drains,
# and how long one stays "recent".
_DIAGNOSTIC_METRICS_MAX = 32
_DIAGNOSTIC_MAX_AGE_S = 600.0

# =============================================================================
# DeploymentSampler — completions API with client-side tokenization
# =============================================================================


@dataclass
class ServerMetrics:
    """Server-side metrics extracted from response headers.

    Available on dedicated deployments.  Fields are ``None`` when the
    header is absent (e.g. serverless deployments).
    """

    num_concurrent_requests: int | None = None
    prefill_queue_duration: float | None = None
    generation_queue_duration: float | None = None
    server_ttft: float | None = None
    cached_prompt_tokens: int | None = None
    prompt_tokens: int | None = None
    server_processing_time: float | None = None
    tokenizer_queue_duration: float | None = None
    tokenizer_duration: float | None = None
    prefill_duration: float | None = None
    generation_duration: float | None = None
    client_ttft: float | None = None
    """Client-measured time-to-first-token (seconds).  Only set for streaming."""
    client_latency: float | None = None
    """Client-measured seconds from sending this attempt to its final stream
    chunk. Compare with ``server_processing_time`` to separate serving time
    from transport and gateway overhead.  Only set for completed streams."""
    completion_tokens: int | None = None
    """Generated tokens reported by the response ``usage`` block."""
    http_status_code: int | None = None
    transport_error: bool = False
    """True when the attempt failed below HTTP (connect/read/write error)."""
    retry_attempt: int | None = None
    """1-based attempt index that produced this observation."""
    error: str | None = None
    """Why this attempt failed (for example ``"HTTP 503"`` or ``"SSE truncation"``);
    ``None`` when it completed."""
    response_request_id: str | None = None
    """Request ID returned by the inference gateway for log correlation."""
    backend_host: str | None = None
    """Serving pod selected for this request, when exposed by the deployment."""
    deployment: str | None = None
    """Resolved deployment resource returned by the serving stack."""
    pod_template_hash: str | None = None
    """Selected serving replica-set hash, when exposed by the deployment."""
    client_request_started_at: float | None = None
    """Client monotonic timestamp at the start of this HTTP attempt."""

    @staticmethod
    def from_headers(
        headers: Mapping[str, object],
        client_ttft: float | None = None,
        http_status_code: int | None = None,
        retry_attempt: int | None = None,
        client_latency: float | None = None,
        completion_tokens: int | None = None,
    ) -> "ServerMetrics":
        """Parse server metrics from HTTP response headers."""

        normalized = {str(key).lower(): value for key, value in headers.items()}

        def _value(key: str) -> object | None:
            value = normalized.get(key)
            if value is not None and value != "":
                return value
            return normalized.get(f"fireworks-{key}")

        def _float(key: str) -> float | None:
            v = _value(key)
            if v is None:
                return None
            try:
                return float(v)
            except (ValueError, TypeError):
                return None

        def _int(key: str) -> int | None:
            v = _value(key)
            if v is None:
                return None
            try:
                return int(v)
            except (ValueError, TypeError):
                return None

        def _string(key: str) -> str | None:
            value = _value(key)
            return str(value) if value not in (None, "") else None

        return ServerMetrics(
            num_concurrent_requests=_int("num-concurrent-requests"),
            prefill_queue_duration=_float("prefill-queue-duration"),
            generation_queue_duration=_float("generation-queue-duration"),
            server_ttft=_float("server-time-to-first-token"),
            cached_prompt_tokens=_int("cached-prompt-tokens"),
            prompt_tokens=_int("prompt-tokens"),
            server_processing_time=_float("server-processing-time"),
            tokenizer_queue_duration=_float("tokenizer-queue-duration"),
            tokenizer_duration=_float("tokenizer-duration"),
            prefill_duration=_float("prefill-duration"),
            generation_duration=_float("generation-duration"),
            client_ttft=client_ttft,
            client_latency=client_latency,
            completion_tokens=completion_tokens,
            http_status_code=http_status_code,
            retry_attempt=retry_attempt,
            response_request_id=extract_request_id(normalized),
            backend_host=_string("backend-host"),
            deployment=_string("deployment"),
            pod_template_hash=_string("pod-template-hash"),
        )


@dataclass
class SampledCompletion:
    """A single sampled completion with tokenized representation.

    Contains the full token sequence (prompt + completion) needed for training,
    with prompt tokens from client-side tokenization and completion tokens from
    the deployment's exact token-ID response.
    """

    text: str
    full_tokens: List[int]  # prompt_token_ids + completion_token_ids
    prompt_len: int
    finish_reason: str = "unknown"
    completion_len: int = 0
    inference_logprobs: List[float] | None = None
    """Raw model logprobs from ``logprobs.content[].logprob``."""
    sampling_logprobs: List[float | None] | None = None
    """Behavior-policy logprobs from ``logprobs.content[].sampling_logprob``."""
    logprobs_echoed: bool = False
    """True when echo=True was used: logprob lists have P+C-1 entries
    (training-aligned).  False: completion-only."""
    routing_matrices: RoutingReferences | None = None
    echoed_prompt_logprob_count: int = 0
    top_sampling_references: RoutingReferences | None = None
    sampling_mask_references: RoutingReferences | None = None
    """Completion-only references to the complete support when ``sampling_mask="parquet_v1"`` was requested."""
    sample_extra_references: RoutingReferences | None = None
    """Completion-only shared-storage references, set when ``sample_extra_format="parquet_v1"``."""
    rollout_tokens_references: RoutingReferences | None = None
    """Full prompt+completion shared-storage references, set when ``include_rollout_tokens=True`` is honored."""
    rollout_tokens_unavailable_reason: str | None = None
    """Reason ``rollout_tokens_references`` is ``None`` when ``include_rollout_tokens=True`` was requested."""


@dataclass(frozen=True)
class SampledServerAttempt:
    """One transport attempt inside a logical deployment-sampling call."""

    index: int
    outcome: Literal["succeeded", "retryable_error", "failed", "cancelled"]
    status_code: int | None = None
    error_kind: str | None = None
    response_request_id: str | None = None
    upstream_response_id: str | None = None
    server_metrics: ServerMetrics | None = None


@dataclass
class SampledRequestResult:
    """One logical deployment-sampling call and its attributable facts."""

    completions: List[SampledCompletion]
    server_metrics: ServerMetrics | None
    logical_request_id: str
    attempts: int
    wall_seconds: float
    upstream_response_id: str | None = None
    """Top-level completion response ID emitted by the upstream inference API."""
    server_attempts: tuple[SampledServerAttempt, ...] = ()


class DeploymentSampler(_RestClient):
    """Wraps Fireworks deployment completions API with client-side tokenization.

    Uses a local HuggingFace tokenizer to apply chat templates and tokenize
    prompts, then sends token IDs to the ``/inference/v1/completions`` endpoint
    (token-in, token-out).  Completion token IDs come back via SSE token deltas.

    BOS and special tokens are handled by the tokenizer's chat template --
    no manual prepend is needed.

    Handles URL construction, auth headers, SSL verification, and basic
    retries -- so training scripts never do raw HTTP for sampling.

    Serving handles admission. Bound task creation in the rollout loop to
    control how much pending work the application holds in memory.

    Example::

        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained("Qwen/Qwen3-1.7B")
        sampler = DeploymentSampler(
            inference_url="https://api.fireworks.ai",
            model="accounts/your-account/deployments/my-deploy",
            api_key="...",
            tokenizer=tokenizer,
        )

        completions = await sampler.sample_with_tokens(messages=[...], n=4)
        for c in completions:
            print(c.text, len(c.full_tokens), c.finish_reason)
    """

    # Preserve the defaults for instances deserialized from an older SDK.
    _r3_binding_required = False
    replay_recipient: str | None = None

    def __init__(
        self,
        inference_url: str,
        model: str,
        api_key: str | None = None,
        tokenizer: PreTrainedTokenizerBase | None = None,
        *,
        workload_identity: Any | None = None,
        additional_headers: dict[str, str] | None = None,
        request_context: dict[str, Any] | None = None,
        cache_namespace: str | None = None,
        min_weight_version: int | None = None,
        inflight: bool = False,
    ):
        if cache_namespace is not None and not isinstance(cache_namespace, str):
            raise ValueError("cache_namespace must be a string or None")
        if min_weight_version is not None and (type(min_weight_version) is not int or min_weight_version < 0):
            raise ValueError("min_weight_version must be a non-negative integer or None")
        super().__init__(
            api_key=api_key,
            base_url=inference_url,
            additional_headers=additional_headers,
            workload_identity=workload_identity,
            _token_exchange_base_url=os.environ.get("FIREWORKS_BASE_URL") or "https://api.fireworks.ai",
        )
        self.model = model
        self.tokenizer = tokenizer
        # Bounded so a caller that never drains cannot grow memory without
        # limit; drain once per training step to observe every request.
        self._recent_metrics: deque[ServerMetrics] = deque(maxlen=_RECENT_METRICS_MAX)
        self._diagnostic_metrics: deque[tuple[float, ServerMetrics]] = deque(maxlen=_DIAGNOSTIC_METRICS_MAX)
        self._warned_missing_sampling_logprob_fallback = False
        self._warned_rollout_tokens_unavailable = False
        self._free_tier_rate_limit_notice = _FreeTierRateLimitNotice()
        # Optional non-sensitive identity (session/run/checkpoint/step) attached
        # to the structured error so a failure is attributable. A plain dict;
        # only recognized keys survive. Unset simply means no extra context.
        self._request_context = request_context
        self.r3_store_id: str | None = None
        self._rollout_tokens_supported: bool = False
        # Inflight-sampling state. ``cache_namespace`` scopes prompt-cache
        # isolation, ``min_weight_version`` gates serving on an inflight weight
        # version, and ``inflight`` marks requests for shared inflight weights.
        self.cache_namespace = cache_namespace
        self.min_weight_version = min_weight_version
        self.inflight = inflight

    def _copy_for_r3_binding(self) -> DeploymentSampler:
        # Each binding owns its HTTP clients: closing or collecting another
        # handle must not close this one's transports or change its protocol.
        bound = DeploymentSampler(
            inference_url=self.base_url,
            model=self.model,
            api_key=None if self._workload_identity_auth is not None else self.api_key,
            workload_identity=self._workload_identity_auth,
            tokenizer=self.tokenizer,
            additional_headers=self.additional_headers,
            request_context=self._request_context,
            cache_namespace=self.cache_namespace,
            min_weight_version=self.min_weight_version,
            inflight=self.inflight,
        )
        # One free-tier rate-limit notice per sampler, shared with its bindings.
        bound._free_tier_rate_limit_notice = self._free_tier_rate_limit_notice
        return bound

    def _validate_replay_endpoint(self, recipient: str | None) -> None:
        if recipient == "dedicated" and _is_serverless_gateway_url(getattr(self, "base_url", "")):
            raise ValueError("Protected replay for a dedicated trainer requires its dedicated sampler deployment")

    def negotiate_routing_matrix_format(
        self,
        trainer_format: RoutingMatrixFormat | None,
        store_id: str | None,
        *,
        rollout_tokens_supported: bool = False,
        replay_recipient: str | None = None,
    ) -> None:
        """Bind the trainer's shared store when it supports Parquet replay."""
        physical = store_id if trainer_format == "parquet_v1" else None
        if replay_recipient and not physical:
            raise ValueError("Protected replay requires a physical Parquet store")
        if protected := parse_protected_store(physical):
            scope, physical = protected
            if not replay_recipient:
                raise ValueError("Protected replay requires the bound training recipient")
            if scope is not None and (scope == "dedicated") != (replay_recipient == "dedicated"):
                raise ValueError("Protected replay store scope does not match the training recipient")
        self._validate_replay_endpoint(replay_recipient)
        # A failed rebind must not pair a new store with the previous recipient.
        self.r3_store_id = physical
        self.replay_recipient = replay_recipient if physical else None
        self._rollout_tokens_supported = bool(rollout_tokens_supported and physical and not self.replay_recipient)

    @property
    def negotiated_replay_store(self) -> str | None:
        """Keep the protected version marker across processes and SDK upgrades."""
        if self.replay_recipient and self.r3_store_id:
            return PROTECTED_STORE_PREFIX + self.r3_store_id
        return self.r3_store_id

    @property
    def routing_matrix_format(self) -> RoutingMatrixFormat | None:
        return "parquet_v1" if self.r3_store_id else None

    @property
    def rollout_tokens_supported(self) -> bool:
        """True when bound to a v2 trainer with shared storage that accepts rollout_tokens_references."""
        return self._rollout_tokens_supported and bool(self.r3_store_id)

    @staticmethod
    def _parquet_capture_requested(kwargs: Mapping[str, Any]) -> bool:
        return bool(
            kwargs.get("top_sampling_logprobs") or kwargs.get("sample_extra_tokens") or kwargs.get("sampling_mask")
        )

    @staticmethod
    def _set_capture_formats(payload: dict[str, Any]) -> None:
        for count_key, format_key in (
            ("top_sampling_logprobs", "top_sampling_format"),
            ("sample_extra_tokens", "sample_extra_format"),
        ):
            count = payload.get(count_key)
            wire_format = payload.get(format_key)
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError(f"{count_key} must be a nonnegative integer")
            if wire_format not in (None, "parquet_v1"):
                raise ValueError(f"{format_key} only accepts shared-storage capture")
            if count:
                payload[format_key] = "parquet_v1"
            elif wire_format is not None:
                raise ValueError(f"{format_key} requires a positive integer {count_key}")
        mask = payload.pop("sampling_mask", None)
        if mask is True or mask == "parquet_v1":
            payload["sampling_mask"] = "parquet_v1"
        elif mask is not False and mask is not None:
            raise ValueError("sampling_mask must request shared-storage capture")

    def _set_shared_storage_headers(self, headers: dict[str, str], r3_ttl_seconds: int | None) -> None:
        self._validate_replay_endpoint(self.replay_recipient)
        headers[R3_STORE_HEADER] = self.negotiated_replay_store
        # Dedicated trainers select their job from the mounted deployment binding.
        if self.replay_recipient and self.replay_recipient != "dedicated":
            headers[REPLAY_RECIPIENT_HEADER] = self.replay_recipient
        if r3_ttl_seconds is not None:
            headers[R3_TTL_HEADER] = str(r3_ttl_seconds)

    def _compose_prompt_cache_isolation_key(self, caller_key: str | None) -> str | None:
        """Scope a request's prompt-cache isolation key to this client's namespace.

        Distinct inflight clients carry distinct namespaces, so they never share
        KV; one client reuses its namespace across turns and weight updates.
        """
        if self.cache_namespace is None:
            return caller_key
        if caller_key is None or caller_key == "":
            return self.cache_namespace
        return f"{self.cache_namespace}:{caller_key}"

    def _apply_inflight_headers(self, headers: dict[str, str]) -> None:
        if self.min_weight_version is not None:
            headers[INFLIGHT_MIN_WEIGHT_VERSION_HEADER] = str(self.min_weight_version)
        if self.inflight:
            headers[INFLIGHT_SAMPLING_HEADER] = "1"

    def _validate_parquet_capture_request(self, payload: Mapping[str, Any]) -> None:
        if payload.get("top_sampling_format") == payload.get("sample_extra_format") == "parquet_v1":
            raise ValueError("Top sampling and extra sampling SC candidates are mutually exclusive")
        for count_key, format_key in (
            ("top_sampling_logprobs", "top_sampling_format"),
            ("sample_extra_tokens", "sample_extra_format"),
        ):
            k = payload.get(count_key) or 0
            if payload.get(format_key) == "parquet_v1" and (type(k) is not int or k < 1):
                raise ValueError(f"{format_key} requires a positive integer {count_key}")
            if type(k) is not int or k < 0:
                raise ValueError(f"{count_key} must be a nonnegative integer")
        if payload.get("sample_extra_tokens"):
            if payload.get("logprobs") is not True:
                raise ValueError(
                    f"sample_extra_tokens requires logprobs=True; got logprobs={payload.get('logprobs')!r}"
                )
            for name, greedy in _GREEDY_SETTINGS:
                value = payload.get(name)
                if value is not None and greedy(value):
                    raise ValueError(
                        f"sample_extra_tokens requires stochastic sampling, but {name}={value} makes decoding greedy, "
                        "so every draw would repeat the sampled token; use temperature>0, top_p>0, min_p<1 and top_k!=1"
                    )
        if not self.r3_store_id:
            requested = [key for key in _PARQUET_CAPTURE_FIELDS if payload.get(key) == "parquet_v1"]
            raise ValueError(
                f"{requested[0] if requested else 'Parquet capture'}='parquet_v1' writes to trainer shared storage; "
                "create the sampler with create_deployment_sampler(..., training_client=<trainer>) on a trainer "
                "that has shared storage"
            )

    @staticmethod
    def _unsupported_parquet_capture(response: httpx.Response) -> bool:
        if response.status_code != 400:
            return False
        try:
            body = response.json()
        except (ValueError, httpx.ResponseNotRead):
            return False
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict) or error.get("code") not in ("invalid_request_error", "INVALID_ARGUMENT"):
            return False
        message = error.get("message")
        if not isinstance(message, str):
            return False
        # Older serving schemas can know the field but reject its shared-storage enum value.
        if "Input should be " in message and any(
            f"field: '{field}', value: 'parquet_v1'" in message for field in _PARQUET_CAPTURE_FIELDS
        ):
            return True
        return any(
            f"Extra inputs are not permitted, field: '{field}'" in message
            for field in ("top_sampling_logprobs", "top_sampling_format", "sampling_mask", "sample_extra_format")
        )

    async def _post_completion(self, payload: dict, headers: Mapping[str, str], timeout: float) -> httpx.Response:
        client = self._get_async_client()
        url = f"{self.base_url}/inference/v1/completions"
        prompt = payload.get("prompt")
        if isinstance(prompt, list) and len(prompt) >= 4096:
            body = await asyncio.to_thread(_encode_completion, payload)
            request_headers = httpx.Headers(headers)
            request_headers.setdefault("Content-Type", "application/json")
            request = client.build_request("POST", url, headers=request_headers, content=body, timeout=timeout)
        else:
            request = client.build_request("POST", url, headers=headers, json=payload, timeout=timeout)
        return await client.send(request, stream=True)

    def _inference_headers(
        self,
        additional_headers_snapshot: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Headers for inference completions requests."""
        if additional_headers_snapshot is not None:
            return self._headers_from_additional(
                additional_headers_snapshot,
                Authorization=self._bearer_auth_header(),
            )
        return self._headers(Authorization=self._bearer_auth_header())

    _HOTLOAD_RETRY_INTERVAL_S = 5.0
    _HOTLOAD_MAX_RETRIES = 10

    async def async_completions_stream(
        self,
        prompt: list[int],
        max_tokens: int = 1024,
        temperature: float = 1.0,
        hotload_retry_interval: float = _HOTLOAD_RETRY_INTERVAL_S,
        hotload_max_retries: int = _HOTLOAD_MAX_RETRIES,
        logical_request_id: str | None = None,
        prompt_cache_key: str | None = None,
        additional_headers_snapshot: Mapping[str, str] | None = None,
        r3_ttl_seconds: int | None = None,
        include_rollout_tokens: bool = False,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], ServerMetrics]:
        """Streaming n=1 async completions request.

        Opens an SSE stream, accumulates chunks into the same response
        format that ``async_completions`` returns, and extracts
        ``ServerMetrics`` from both:

        * **HTTP response headers** -- available immediately (partial:
          ``prompt-tokens``, ``cached-prompt-tokens``, ``server-time-to-first-token``).
        * **``perf_metrics`` in the final SSE chunk** -- available after
          completion (full timing: ``prefill-queue-duration``,
          ``generation-queue-duration``, ``num-concurrent-requests``, etc.).

        The request automatically sets ``perf_metrics_in_response=True``
        so the server includes complete metrics in the last chunk.

        ``r3_ttl_seconds`` sets Parquet R3 retention from file creation;
        omission uses six hours.

        ``include_rollout_tokens=True`` requests Parquet rollout-token capture
        in the trainer's shared store (requires ``logprobs=True`` and a
        trainer-bound sampler; incompatible with multimodal ``images``,
        speculative ``prediction``/``speculation``, protected replay, and ``return_token_ids_only``).

        Positive probability-head and extra-draw widths capture training data
        in the trainer's shared store. Enable the support mask with sampling_mask.
        """
        if r3_ttl_seconds is not None and (type(r3_ttl_seconds) is not int or r3_ttl_seconds <= 0):
            raise ValueError("r3_ttl_seconds must be a positive integer")
        if not isinstance(include_rollout_tokens, bool):
            raise ValueError("include_rollout_tokens must be a boolean")
        if "routing_matrix_format" in kwargs:
            raise ValueError("routing_matrix_format is selected by the trainer-bound sampler")
        if "rollout_tokens_format" in kwargs:
            raise ValueError("Request shared-storage rollout tokens with include_rollout_tokens=True")
        http_timeout = kwargs.pop("http_timeout", 600)
        if kwargs.get("raw_output"):
            raise ValueError(
                "DeploymentSampler requires raw_output=False; use the inference client for raw diagnostics"
            )
        kwargs["raw_output"] = False
        kwargs["return_token_ids"] = True
        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "n": 1,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
            "perf_metrics_in_response": True,
            **kwargs,
        }
        if prompt_cache_key is not None:
            payload["prompt_cache_key"] = prompt_cache_key
        # Default to full-distribution sampling for on-policy RL rollouts.
        # Without this the serving stack falls back to the model's
        # generation_config.json sampling defaults (e.g. Qwen3.5 ships
        # top_k=20/top_p=0.95), which silently truncate rollouts and bias the
        # policy-gradient estimator. Explicit caller kwargs still win.
        payload.setdefault("top_p", 1.0)
        payload.setdefault("top_k", 0)
        isolation_key = self._compose_prompt_cache_isolation_key(payload.get("prompt_cache_isolation_key"))
        if isolation_key is not None:
            payload["prompt_cache_isolation_key"] = isolation_key
        headers = self._inference_headers(additional_headers_snapshot)
        self._apply_inflight_headers(headers)
        if "routing_matrix_format" in payload:
            raise ValueError("Request shared-storage routing with include_routing_matrix=True")
        self._set_capture_formats(payload)
        parquet_capture = self._parquet_capture_requested(payload)
        if (payload.get("include_routing_matrix") or parquet_capture or include_rollout_tokens) and getattr(
            self, "_r3_binding_required", False
        ):
            raise ValueError(
                "Bind the sampler to training_client= for R3 or Parquet top-K when the service has multiple model handles"
            )
        # These headers are owned by the trainer-bound negotiation, not caller overrides.
        headers = {
            key: value
            for key, value in headers.items()
            if key.lower()
            not in (
                R3_STORE_HEADER,
                R3_TTL_HEADER,
                ROLLOUT_TOKENS_FORMAT_HEADER,
                REPLAY_RECIPIENT_HEADER,
                REPLAY_ADMISSION_HEADER,
            )
        }
        if parquet_capture:
            self._validate_parquet_capture_request(payload)
            self._set_shared_storage_headers(headers, r3_ttl_seconds)
        if include_rollout_tokens:
            if self.replay_recipient:
                raise ValueError("Protected replay does not support include_rollout_tokens")
            if payload.get("logprobs") is not True:
                raise ValueError(
                    f"include_rollout_tokens=True requires logprobs=True; got logprobs={payload.get('logprobs')!r}"
                )
            if not self.r3_store_id:
                raise ValueError("include_rollout_tokens=True requires a trainer-bound sampler with shared storage")
            if payload.get("images"):
                raise ValueError("include_rollout_tokens=True is not supported with multimodal images")
            if payload.get("prediction") is not None or payload.get("speculation") is not None:
                raise ValueError("include_rollout_tokens=True is not supported with speculative decoding")
            if payload.get("return_token_ids_only"):
                raise ValueError("include_rollout_tokens=True is not supported with return_token_ids_only")
            headers[ROLLOUT_TOKENS_FORMAT_HEADER] = "parquet_v1"
            self._set_shared_storage_headers(headers, r3_ttl_seconds)
        if payload.pop("include_routing_matrix", False):
            if not self.r3_store_id:
                raise ValueError("Router replay requires a trainer-bound sampler with shared storage")
            payload["routing_matrix_format"] = "parquet_v1"
            self._set_shared_storage_headers(headers, r3_ttl_seconds)
        if logical_request_id:
            # Send the SDK's stable correlation id; the gateway/fw-proxy echoes
            # it back on the response so a failure is searchable in server logs.
            headers = {**headers, REQUEST_ID_HEADER: logical_request_id}
        prompt_len = len(prompt)

        for hotload_attempt in range(hotload_max_retries + 1):
            t0 = time.monotonic()
            try:
                resp = await self._post_completion(payload, headers, http_timeout)
            except httpx.HTTPStatusError as exc:
                resp = exc.response

            try:
                retry_hotload = resp.status_code in (404, 425) and hotload_attempt < hotload_max_retries
                if not retry_hotload:
                    if resp.status_code >= 400:
                        # Preserve headers and status if the error body disconnects.
                        with suppress(httpx.RequestError):
                            await resp.aread()
                    if parquet_capture and self._unsupported_parquet_capture(resp):
                        raise httpx.HTTPStatusError(
                            "Deployment does not support Parquet sampling references; "
                            "use a serving image that supports the requested Parquet sampling channels",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    body = _CompletionBody(resp)
                    with _sampling_response_evidence(resp, prompt, body):
                        return await self._consume_completion_stream(resp, payload, prompt_len, t0, body)
            finally:
                with suppress(httpx.RequestError):
                    await resp.aclose()

            logger.info(
                "Deployment not ready (HTTP %d), retry %d/%d in %ds...",
                resp.status_code,
                hotload_attempt + 1,
                hotload_max_retries,
                int(hotload_retry_interval),
            )
            await asyncio.sleep(hotload_retry_interval)

        raise RuntimeError("Exhausted hotload retries in streaming mode")

    async def _consume_completion_stream(
        self, resp: httpx.Response, payload: dict, prompt_len: int, t0: float, body: _CompletionBody
    ) -> tuple[dict[str, Any], ServerMetrics]:
        accumulated_text = ""
        accumulated_logprobs: list[dict] = []
        accumulated_token_ids: list[int] | None = None
        server_prompt_ids: list[int] | None = None
        missing_token_ids = False
        finish_reason = None
        usage_info = None
        routing_metadata = {}
        perf_metrics_dict: dict[str, str] | None = None
        first_token_time: float | None = None
        upstream_response_id: str | None = None

        decoder = _SSEDecoder()
        async for sse in decoder.aiter_events(body):
            if sse.event == "error":
                try:
                    error_payload = json.loads(sse.data)
                except (ValueError, TypeError):
                    error_payload = None
                if isinstance(error_payload, dict) and isinstance(error_payload.get("id"), str):
                    upstream_response_id = error_payload["id"][:256]
                    resp.extensions["fireworks_upstream_response_id"] = upstream_response_id
                error = _UpstreamStreamError(error_payload)
                error._fireworks_upstream_response_id = upstream_response_id
                raise error
            if sse.data.strip() == "[DONE]":
                # Ignore post-terminal SSE data while consuming the HTTP body for transport errors and reuse.
                async for _ in body.aiter_bytes():
                    pass
                break
            if not sse.data.strip():
                continue

            try:
                chunk = _decode_completion_event(sse.data)
            except (ValueError, TypeError) as exc:
                if sse.event in {"ping", "heartbeat", "keepalive"}:
                    continue
                raise _SSEProtocolError("invalid JSON in completion stream") from exc

            if not isinstance(chunk, dict):
                raise _SSEProtocolError("completion stream event must be an object")

            if upstream_response_id is None and isinstance(chunk.get("id"), str):
                upstream_response_id = chunk["id"][:256]
                resp.extensions["fireworks_upstream_response_id"] = upstream_response_id
            if chunk.get("error") is not None:
                error = _UpstreamStreamError(chunk)
                error._fireworks_upstream_response_id = upstream_response_id
                raise error
            if chunk.get("usage") is not None and not isinstance(chunk["usage"], dict):
                raise _SSEProtocolError("completion usage must be an object")
            if not isinstance(chunk.get("choices", []), list) or any(
                not isinstance(choice, dict) for choice in chunk.get("choices", [])
            ):
                raise _SSEProtocolError("completion choices must be a list of objects")

            for choice in chunk.get("choices", []):
                if choice.get("index", 0) != 0:
                    raise _SSEProtocolError("streaming completions require n=1")
                for key in _STORAGE_REFERENCE_FIELDS:
                    if key not in choice:
                        continue
                    value = choice[key]
                    if key in routing_metadata and routing_metadata[key] != value:
                        raise _SSEProtocolError(f"conflicting {key} values within the completion stream")
                    routing_metadata[key] = value
                text_delta = choice.get("text", "")
                if text_delta:
                    if first_token_time is None:
                        first_token_time = time.monotonic()
                    accumulated_text += text_delta

                lp = choice.get("logprobs")
                content = lp.get("content") if isinstance(lp, dict) else None
                if lp and isinstance(lp, dict):
                    if isinstance(content, list):
                        accumulated_logprobs.extend(content)

                token_ids = choice.get("token_ids")
                if token_ids is not None:
                    if not isinstance(token_ids, list) or any(type(token) is not int for token in token_ids):
                        raise _SSEProtocolError("completion token_ids must be a list of integers")
                    if content is not None:
                        if not isinstance(content, list) or len(content) != len(token_ids):
                            raise _SSEProtocolError("completion token IDs and logprobs are not aligned")
                        if any(
                            not isinstance(row, dict) or (row.get("token_id") is not None and row["token_id"] != token)
                            for token, row in zip(token_ids, content)
                        ):
                            raise _SSEProtocolError("completion token IDs disagree with logprob token IDs")
                    if accumulated_token_ids is None:
                        accumulated_token_ids = []
                    accumulated_token_ids.extend(token_ids)
                elif text_delta or content:
                    missing_token_ids = True

                prompt_ids = choice.get("prompt_token_ids")
                if prompt_ids is not None:
                    if not isinstance(prompt_ids, list) or any(type(token) is not int for token in prompt_ids):
                        raise _SSEProtocolError("prompt_token_ids must be a list of integers")
                    if server_prompt_ids is not None and prompt_ids != server_prompt_ids:
                        raise _SSEProtocolError("prompt token IDs changed within the completion stream")
                    server_prompt_ids = prompt_ids

                fr = choice.get("finish_reason")
                if fr:
                    if fr not in ("stop", "length", "tool_calls"):
                        error = _UpstreamStreamError(finish_reason=fr)
                        error._fireworks_upstream_response_id = upstream_response_id
                        raise error
                    finish_reason = fr

            if "usage" in chunk:
                usage_info = chunk["usage"]

            # perf_metrics is patched into the final chunk by the server
            # (with is_completed=True, so it has full timing data).
            if "perf_metrics" in chunk:
                perf_metrics_dict = chunk["perf_metrics"]

        if finish_reason is None:
            raise _SSETruncationError("inference stream ended without a successful finish reason")

        if missing_token_ids or accumulated_token_ids is None or server_prompt_ids is None:
            raise _SSEProtocolError(
                "deployment did not return complete token IDs; serving must support return_token_ids and prompt_token_ids"
            )
        if payload.get("logprobs") and len(accumulated_logprobs) != len(accumulated_token_ids):
            raise _SSEProtocolError("completion token IDs and logprobs are not aligned")
        generated_count = usage_info.get("completion_tokens") if usage_info else None
        echo_count = payload.get("echo_last")
        if echo_count is None:
            echo_count = len(server_prompt_ids) if payload.get("echo") else 0
        if type(generated_count) is int and type(echo_count) is int:
            expected_count = generated_count + min(echo_count, len(server_prompt_ids))
            if len(accumulated_token_ids) != expected_count:
                raise _SSEProtocolError("completion token count disagrees with usage")

        client_ttft = (first_token_time - t0) if first_token_time else None
        elapsed = time.monotonic() - t0
        completion_tokens = usage_info.get("completion_tokens") if usage_info else None

        # Build ServerMetrics: prefer perf_metrics from final chunk
        # (has complete timing), fall back to HTTP headers (partial).
        # The final perf-metrics event contains the most complete timing
        # values, while gateway correlation facts such as x-request-id are
        # response-header-only. Preserve both in one attributable record.
        metrics_source = {**dict(resp.headers), **(perf_metrics_dict or {})}
        server_metrics = ServerMetrics.from_headers(
            metrics_source,
            client_ttft=client_ttft,
            http_status_code=resp.status_code,
            client_latency=elapsed,
            completion_tokens=(
                completion_tokens
                if isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool)
                else None
            ),
        )

        assembled_choice: dict[str, Any] = {
            "text": accumulated_text,
            "finish_reason": finish_reason,
            "token_ids": accumulated_token_ids,
            "prompt_token_ids": server_prompt_ids,
        }
        assembled_choice.update(routing_metadata)
        if accumulated_logprobs:
            assembled_choice["logprobs"] = {"content": accumulated_logprobs}
        result: dict[str, Any] = {"choices": [assembled_choice]}
        if upstream_response_id is not None:
            result["id"] = upstream_response_id
        if usage_info:
            result["usage"] = usage_info

        logger.debug(
            "Stream completions: prompt=%d, text_len=%d, %.1fs",
            prompt_len,
            len(accumulated_text),
            elapsed,
        )
        return result, server_metrics

    @staticmethod
    def _extract_logprobs(
        choice: dict[str, Any],
        *,
        field: str = "logprob",
        allow_none: bool = False,
    ) -> List[float | None] | None:
        """Extract per-token logprobs from a completions response.

        Expects modern structured logprobs format:
        ``choice.logprobs.content[]`` with the selected logprob field.

        Returns:
            List of per-token logprobs, or ``None`` if absent/empty.
        """
        lp_data = choice.get("logprobs")
        if not lp_data or not isinstance(lp_data, dict):
            return None
        content = lp_data.get("content")
        if isinstance(content, list) and content:
            values: list[float | None] = []
            for tok in content:
                value = tok.get(field)
                if value is None:
                    if allow_none:
                        values.append(None)
                    else:
                        return None
                else:
                    values.append(float(value))
            return values
        return None

    async def sample_with_tokens(
        self,
        messages: list[dict[str, str]],
        n: int = 1,
        max_tokens: int = 1024,
        temperature: float = 1.0,
        max_seq_len: int | None = None,
        *,
        include_rollout_tokens: bool = False,
        **kwargs: Any,
    ) -> List[SampledCompletion]:
        """Sample n completions via streaming, firing n individual requests concurrently.

        Each completion is an independent async streaming request.
        Use ``drain_metrics()`` to inspect per-attempt observations.
        Pass ``r3_ttl_seconds`` to set Parquet R3 retention (default: six hours).
        Pass ``include_rollout_tokens=True`` to capture Parquet rollout-token references.
        """
        if self.tokenizer is None:
            raise ValueError("Tokenizer is required for sample_with_tokens")
        user_requested_logprobs = kwargs.get("logprobs", False)
        routing_requested = kwargs.get("include_routing_matrix", False)
        echo_mode = kwargs.get("echo", False)

        prompt_ids: list[int] = self.tokenizer.apply_chat_template(
            messages,
            tokenize=True,
            add_generation_prompt=True,
            return_dict=False,
        )

        if max_seq_len is not None and len(prompt_ids) >= max_seq_len:
            return []

        async def _one(idx: int) -> List[SampledCompletion]:
            return await self._do_one_completion(
                prompt_ids,
                max_tokens,
                temperature,
                max_seq_len,
                user_requested_logprobs,
                routing_requested,
                echo_mode,
                include_rollout_tokens=include_rollout_tokens,
                **kwargs,
            )

        results = await asyncio.gather(*[_one(i) for i in range(n)])
        return [c for batch in results for c in batch]

    async def sample_with_prompt_tokens(
        self,
        prompt_token_ids: list[int],
        n: int = 1,
        max_tokens: int = 1024,
        temperature: float = 1.0,
        max_seq_len: int | None = None,
        stop: list[str] | list[int] | None = None,
        prompt_cache_key: str | None = None,
        additional_headers_snapshot: Mapping[str, str] | None = None,
        *,
        include_rollout_tokens: bool = False,
        **kwargs: Any,
    ) -> List[SampledCompletion]:
        """Sample n completions from a pre-tokenized prompt.

        Unlike :meth:`sample_with_tokens`, this primitive accepts ``prompt_token_ids``
        directly and never invokes ``tokenizer.apply_chat_template(...)``. It is the
        sampler entry point for renderer-backed RL rollouts where the prompt has
        already been built from a token-native renderer.

        Concurrency control, echo semantics, ``max_seq_len`` filtering,
        and logprob extraction are inherited from :meth:`_do_one_completion` and
        :meth:`_parse_completions_result`.

        By default, collect exact token IDs from SSE deltas and
        omit the duplicate raw snapshot. This requires a deployment that returns
        incremental token IDs. ``raw_output=True`` is not supported by this sampler;
        use the inference client directly for raw diagnostics.

        Pass ``images`` (base64 data URLs) for vision models with an unexpanded
        token prompt (one ``<|image_pad|>`` token per image). The server expands
        image pads; ``return_token_ids`` is set automatically so
        :class:`SampledCompletion` uses the expanded ``prompt_token_ids``.

        ``list[str]`` stops are forwarded as string stop sequences. ``list[int]``
        stops are decoded with the sampler tokenizer before forwarding because
        the completions API only accepts string stop sequences.
        Pass ``r3_ttl_seconds`` to set Parquet R3 retention (default: six hours).
        Pass ``include_rollout_tokens=True`` to capture Parquet rollout-token references.
        """
        if max_seq_len is not None and len(prompt_token_ids) >= max_seq_len:
            return []

        user_requested_logprobs = kwargs.get("logprobs", False)
        routing_requested = kwargs.get("include_routing_matrix", False)
        echo_mode = kwargs.get("echo", False)
        normalized_stop = self._normalize_stop(stop)
        if normalized_stop is not None:
            kwargs["stop"] = normalized_stop

        async def _one(_idx: int) -> List[SampledCompletion]:
            return await self._do_one_completion(
                prompt_token_ids,
                max_tokens,
                temperature,
                max_seq_len,
                user_requested_logprobs,
                routing_requested,
                echo_mode,
                prompt_cache_key=prompt_cache_key,
                additional_headers_snapshot=additional_headers_snapshot,
                include_rollout_tokens=include_rollout_tokens,
                **kwargs,
            )

        results = await asyncio.gather(*[_one(i) for i in range(n)])
        return [c for batch in results for c in batch]

    async def sample_with_prompt_tokens_result(
        self,
        prompt_token_ids: list[int],
        *,
        max_tokens: int = 1024,
        temperature: float = 1.0,
        max_seq_len: int | None = None,
        stop: list[str] | list[int] | None = None,
        prompt_cache_key: str | None = None,
        additional_headers_snapshot: Mapping[str, str] | None = None,
        logical_request_id: str | None = None,
        include_rollout_tokens: bool = False,
        **kwargs: Any,
    ) -> SampledRequestResult:
        """Sample one exact prompt and return request-attributed facts."""
        if max_seq_len is not None and len(prompt_token_ids) >= max_seq_len:
            raise ValueError("prompt_token_ids already exhaust max_seq_len")
        normalized_stop = self._normalize_stop(stop)
        if normalized_stop is not None:
            kwargs["stop"] = normalized_stop

        return await self._do_one_completion_result(
            prompt_token_ids,
            max_tokens,
            temperature,
            max_seq_len,
            kwargs.get("logprobs", False),
            kwargs.get("include_routing_matrix", False),
            kwargs.get("echo", False),
            prompt_cache_key=prompt_cache_key,
            additional_headers_snapshot=additional_headers_snapshot,
            logical_request_id=logical_request_id,
            include_rollout_tokens=include_rollout_tokens,
            **kwargs,
        )

    def _normalize_stop(
        self,
        stop: list[str] | list[int] | None,
    ) -> list[str] | None:
        """Normalize completions stop values once for both exact-token APIs."""
        if stop is None:
            return None
        if all(type(item) is str for item in stop):
            return list(stop)
        if all(type(item) is int for item in stop):
            if self.tokenizer is None:
                raise ValueError(
                    "Tokenizer is required to convert integer stop token IDs "
                    "to string stop sequences for the completions API"
                )
            return [self.tokenizer.decode([token_id], skip_special_tokens=False) for token_id in stop]
        raise ValueError("stop must be list[str] or list[int]")

    @staticmethod
    def _attach_attempt_context(
        error: BaseException,
        logical_request_id: str,
        attempts: int,
        server_attempts: list[SampledServerAttempt],
    ) -> None:
        """Attach payload-free retry attribution to a propagated exception."""
        error.logical_request_id = logical_request_id  # type: ignore[attr-defined]
        error.attempts = attempts  # type: ignore[attr-defined]
        error.server_attempts = tuple(server_attempts)  # type: ignore[attr-defined]

    def _record_attempt(self, record: ServerMetrics) -> None:
        self._recent_metrics.append(record)
        # Only observations timeout diagnostics can use, so a burst of
        # metricless failures cannot evict the last serving-pressure evidence.
        if any(
            value is not None
            for value in (
                record.prefill_queue_duration,
                record.generation_queue_duration,
                record.client_ttft,
                record.num_concurrent_requests,
            )
        ):
            self._diagnostic_metrics.append((time.monotonic(), record))

    def drain_metrics(self) -> list[ServerMetrics]:
        """Return and clear the ServerMetrics collected since the last drain.

        One record is kept per completed or failed attempt, up to the most
        recent ``_RECENT_METRICS_MAX``; older records are discarded first.
        Every record carries its 1-based ``retry_attempt``; failed attempts set
        ``error``. Cancelled attempts are not recorded. Draining does not
        affect the recent history that timeout diagnostics read.
        """
        out = list(self._recent_metrics)
        self._recent_metrics.clear()
        return out

    # Per-completion retry covers two transient server-side classes:
    # 1. SSE truncation: the deployment closes the stream mid-generation
    #    without [DONE]/finish_reason/token_ids. Surfaces as a RuntimeError
    #    raised from async_completions_stream.
    # 2. Transient HTTP / connection errors right after a fresh deployment
    #    or hotload: 408/429/502/503/504 plus httpx connection-level errors.
    # Backoff is exponential with jitter to avoid retry-storm
    # synchronization across concurrent in-flight completions.
    _RETRY_MAX_ATTEMPTS = 7
    _RETRY_BASE_BACKOFF_S = 2.0
    _RETRY_MAX_BACKOFF_S = 30.0
    # 500 is included because the transport helper (errors.py) previously
    # retried it before this loop became the single owner of the sampling
    # retry budget. Gateway maps upstream 583 (SERVER_OVERLOADED) -> 503 for
    # external clients, so 503 already covers serving overload here.
    _RETRY_HTTP_TRANSIENT_CODES = (408, 429, 500, 502, 503, 504)
    _RETRY_HTTPX_CONNECTION_EXC = (
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.ReadTimeout,
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.WriteError,
        httpx.WriteTimeout,
        httpx.PoolTimeout,
    )

    _RETRY_TIMEOUT_STATUS_CODES = (408, 504)
    _RL_TIMEOUT_WORKLOADS = ("async_rl_rollout", "rl_rollout")

    async def _backoff_after_transient(self, current_backoff: float, retry_after_s: float | None) -> float:
        """Honor Retry-After as a floor capped at the maximum backoff."""
        jittered = current_backoff * (0.5 + random.random())
        sleep_s = jittered
        if retry_after_s is not None:
            sleep_s = max(jittered, min(retry_after_s, self._RETRY_MAX_BACKOFF_S))
        await asyncio.sleep(sleep_s)
        return min(current_backoff * 2, self._RETRY_MAX_BACKOFF_S)

    def _is_timeout_like_transient(self, transient: BaseException) -> bool:
        if isinstance(transient, httpx.TimeoutException):
            return True
        if isinstance(transient, httpx.HTTPStatusError):
            return transient.response.status_code in self._RETRY_TIMEOUT_STATUS_CODES
        return False

    @staticmethod
    def _p95(values: list[float]) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        index = min(len(ordered) - 1, ceil(0.95 * len(ordered)) - 1)
        return ordered[index]

    @staticmethod
    def _format_seconds(value: float | None) -> str | None:
        if value is None:
            return None
        return f"{value:.1f}s"

    def _recent_metrics_diagnostic(self) -> list[str]:
        oldest = time.monotonic() - _DIAGNOSTIC_MAX_AGE_S
        recent = [record for observed, record in self._diagnostic_metrics if observed >= oldest]
        if not recent:
            return []

        fields: list[str] = []
        prefill_p95 = self._p95([m.prefill_queue_duration for m in recent if m.prefill_queue_duration is not None])
        generation_p95 = self._p95(
            [m.generation_queue_duration for m in recent if m.generation_queue_duration is not None]
        )
        ttft_p95 = self._p95([m.client_ttft for m in recent if m.client_ttft is not None])
        concurrent = [m.num_concurrent_requests for m in recent if m.num_concurrent_requests is not None]

        for name, value in (
            ("recent_prefill_queue_p95", prefill_p95),
            ("recent_generation_queue_p95", generation_p95),
            ("recent_client_ttft_p95", ttft_p95),
        ):
            formatted = self._format_seconds(value)
            if formatted:
                fields.append(f"{name}={formatted}")
        if concurrent:
            fields.append(f"recent_concurrent_requests_max={max(concurrent)}")
        return fields

    @staticmethod
    def _format_timeout_diagnostic_context(context: Any) -> list[str]:
        if not isinstance(context, dict):
            return []
        fields: list[str] = []
        for key in sorted(context):
            value = context[key]
            if value is None:
                continue
            fields.append(f"{key}={value}")
        return fields

    def _timeout_diagnostic(
        self,
        label: str,
        prompt_ids: list[int],
        max_tokens: int,
        kwargs: dict[str, Any],
        diagnostic_context: Any,
    ) -> str:
        http_timeout = kwargs.get("http_timeout", 600)
        is_rl_rollout = (
            isinstance(diagnostic_context, dict) and diagnostic_context.get("workload") in self._RL_TIMEOUT_WORKLOADS
        )
        fields = [
            "DeploymentSampler request failed after exhausting retries on a timeout-like error.",
            f"raw_error={label}",
            f"model={self.model}",
            f"prompt_tokens={len(prompt_ids)}",
            f"max_tokens={max_tokens}",
            f"http_timeout={http_timeout}s",
        ]

        if is_rl_rollout:
            fields.append(
                "RL rollout context detected. If recent queue/TTFT metrics "
                "are high, rollout sampling may be exceeding sampler capacity."
            )

        fields.extend(self._format_timeout_diagnostic_context(diagnostic_context))
        fields.extend(self._recent_metrics_diagnostic())
        if is_rl_rollout:
            fields.append(
                "Check recent queue/TTFT metrics. If they are elevated, reduce "
                "rollout concurrency and/or max_completion_tokens, "
                "or increase sampler capacity; otherwise investigate gateway, "
                "network, or client timeout limits."
            )
        else:
            fields.append(
                "Check serving queue/TTFT metrics, gateway timeout limits, "
                "network stability, and request shape before changing capacity."
            )
        return " ".join(fields)

    def _build_context(self, sampling_context: Any) -> dict[str, Any]:
        """Merge sampler-static and per-call context into a small flat dict.

        Only recognized, non-``None`` keys survive (session/run/checkpoint/
        step/group/item); anything else (including payloads) is dropped.
        """
        merged: dict[str, Any] = {}
        merged.update(clean_context(self._request_context))
        merged.update(clean_context(sampling_context))
        return merged

    @staticmethod
    def _classify_transient(transient: BaseException) -> str:
        if isinstance(transient, _UpstreamStreamError):
            return ERROR_KIND_UPSTREAM_STREAM
        if isinstance(transient, _SSETruncationError):
            return ERROR_KIND_SSE_TRUNCATION
        if isinstance(transient, httpx.TimeoutException):
            return ERROR_KIND_TIMEOUT
        if isinstance(transient, httpx.HTTPStatusError):
            if transient.response.status_code in DeploymentSampler._RETRY_TIMEOUT_STATUS_CODES:
                return ERROR_KIND_TIMEOUT
            return ERROR_KIND_HTTP_STATUS
        return ERROR_KIND_CONNECTION

    def _terminal_error(
        self,
        transient: BaseException,
        *,
        attempts: int,
        final_status: int | None,
        final_error_kind: str,
        request_id: str | None,
        context: dict[str, Any],
        logical_request_id: str,
        label: str,
        prompt_ids: list[int],
        max_tokens: int,
        kwargs: dict[str, Any],
        diagnostic_context: Any,
    ) -> SamplingRequestError:
        response = getattr(transient, "_fireworks_response_evidence", None) or getattr(transient, "response", None)
        wire_status = getattr(transient, "_fireworks_wire_status", None)
        if wire_status is None and response is not None:
            wire_status = response.status_code
        common = dict(
            logical_request_id=logical_request_id,
            model=self.model,
            attempts=attempts,
            final_status=final_status,
            final_error_kind=final_error_kind,
            request_id=request_id,
            context=context,
            wire_status=wire_status,
            upstream_response_id=getattr(transient, "_fireworks_upstream_response_id", None),
            upstream_error_code=getattr(transient, "upstream_error_code", None),
            upstream_error_type=getattr(transient, "upstream_error_type", None),
            upstream_finish_reason=getattr(transient, "upstream_finish_reason", None),
            retry_budget_exhausted=(
                attempts == self._RETRY_MAX_ATTEMPTS
                and (
                    not isinstance(transient, _UpstreamStreamError) or final_status in self._RETRY_HTTP_TRANSIENT_CODES
                )
            ),
        )
        if self._is_timeout_like_transient(transient):
            # Preserve the existing rich timeout diagnostic as the message while
            # attaching the structured attempt history.
            message = self._timeout_diagnostic(label, prompt_ids, max_tokens, kwargs, diagnostic_context)
            error = DeploymentSamplerTimeoutError(message, **common)
        else:
            error = SamplingRequestError(**common)

        self._attach_serverless_gateway_source(error, transient)
        for name in ("_fireworks_sampled_response", "_fireworks_prompt_token_ids"):
            value = getattr(transient, name, None)
            if value is not None:
                setattr(error, name, value)
        return error

    def _attach_serverless_gateway_source(
        self,
        target: BaseException,
        source: BaseException,
    ) -> None:
        """Copy bounded gateway context without changing public exceptions."""

        response = getattr(source, "response", None)
        if response is None or not _is_serverless_gateway_url(self.base_url):
            return
        try:
            body = response.json()
        except Exception:
            body = None
        _attach_training_error_source(
            target,
            _serverless_gateway_source_error(body),
        )

    async def _do_one_completion(
        self,
        prompt_ids: list[int],
        max_tokens: int,
        temperature: float,
        max_seq_len: int | None,
        user_requested_logprobs: bool,
        routing_requested: bool,
        echo_mode: bool,
        **kwargs: Any,
    ) -> List[SampledCompletion]:
        result = await self._do_one_completion_result(
            prompt_ids,
            max_tokens,
            temperature,
            max_seq_len,
            user_requested_logprobs,
            routing_requested,
            echo_mode,
            **kwargs,
        )
        return result.completions

    async def _do_one_completion_result(
        self,
        prompt_ids: list[int],
        max_tokens: int,
        temperature: float,
        max_seq_len: int | None,
        user_requested_logprobs: bool,
        routing_requested: bool,
        echo_mode: bool,
        logical_request_id: str | None = None,
        include_rollout_tokens: bool = False,
        **kwargs: Any,
    ) -> SampledRequestResult:
        request_started = time.monotonic()
        server_attempts: list[SampledServerAttempt] = []
        backoff = self._RETRY_BASE_BACKOFF_S
        diagnostic_context = kwargs.pop("timeout_diagnostic_context", None)
        sampling_context = kwargs.pop("sampling_context", None)
        kwargs.setdefault("raw_output", False)
        kwargs["return_token_ids"] = True
        # One stable id for this logical request, constant across every retry and
        # sent as X-Request-Id so a failure is searchable in server logs.
        logical_request_id = logical_request_id or uuid.uuid4().hex
        context = self._build_context(sampling_context)

        for attempt in range(1, self._RETRY_MAX_ATTEMPTS + 1):
            attempt_started_at = time.monotonic()
            server_metrics: ServerMetrics | None = None
            transient: BaseException | None = None
            label = ""
            try:
                result, server_metrics = await self.async_completions_stream(
                    prompt=prompt_ids,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    logical_request_id=logical_request_id,
                    include_rollout_tokens=include_rollout_tokens,
                    **kwargs,
                )
                server_metrics.retry_attempt = attempt
            except _UpstreamStreamError as e:
                server_metrics = ServerMetrics(
                    http_status_code=getattr(e, "_fireworks_wire_status", None),
                    response_request_id=getattr(e, "_fireworks_response_request_id", None),
                    retry_attempt=attempt,
                    error=ERROR_KIND_UPSTREAM_STREAM,
                )
                transient, label = e, "upstream stream error"
            except _SSETruncationError as e:
                # HTTP 200 whose stream closed before completing.
                server_metrics = ServerMetrics(
                    http_status_code=getattr(e, "_fireworks_wire_status", 200),
                    response_request_id=getattr(e, "_fireworks_response_request_id", None),
                    retry_attempt=attempt,
                    error="SSE truncation",
                )
                transient, label = e, "SSE truncation"
            except httpx.HTTPStatusError as e:
                server_metrics = ServerMetrics.from_headers(
                    dict(e.response.headers),
                    http_status_code=e.response.status_code,
                    retry_attempt=attempt,
                )
                server_metrics.error = f"HTTP {e.response.status_code}"
                if e.response.status_code not in self._RETRY_HTTP_TRANSIENT_CODES:
                    # Non-retryable (e.g. 400/401/403/404/409/422): fail fast
                    # with the same raw HTTP error and additive private context.
                    self._attach_serverless_gateway_source(e, e)
                    server_attempts.append(
                        SampledServerAttempt(
                            index=attempt,
                            outcome="failed",
                            status_code=e.response.status_code,
                            error_kind=self._classify_transient(e),
                            response_request_id=extract_request_id(e.response.headers),
                            server_metrics=server_metrics,
                        )
                    )
                    self._attach_attempt_context(e, logical_request_id, attempt, server_attempts)
                    raise
                transient, label = e, f"HTTP {e.response.status_code}"
            except self._RETRY_HTTPX_CONNECTION_EXC as e:
                server_metrics = ServerMetrics(transport_error=True, retry_attempt=attempt, error=type(e).__name__)
                transient, label = e, type(e).__name__
            except asyncio.CancelledError as e:
                server_attempts.append(SampledServerAttempt(index=attempt, outcome="cancelled"))
                self._attach_attempt_context(e, logical_request_id, attempt, server_attempts)
                raise
            except Exception as e:
                status = getattr(e, "_fireworks_http_status", None)
                request_id = getattr(e, "_fireworks_response_request_id", None)
                server_metrics = ServerMetrics(
                    retry_attempt=attempt,
                    error=type(e).__name__,
                    http_status_code=status,
                    response_request_id=request_id,
                )
                server_attempts.append(
                    SampledServerAttempt(
                        index=attempt,
                        outcome="failed",
                        status_code=status,
                        response_request_id=request_id,
                        error_kind=type(e).__name__,
                        server_metrics=server_metrics,
                    )
                )
                self._attach_attempt_context(e, logical_request_id, attempt, server_attempts)
                raise
            finally:
                if server_metrics is not None:
                    server_metrics.client_request_started_at = attempt_started_at
                    self._record_attempt(server_metrics)

            if transient is None:
                try:
                    completions = self._parse_completions_result(
                        result,
                        prompt_ids,
                        max_seq_len,
                        user_requested_logprobs,
                        routing_requested,
                        echo_mode,
                        temperature=temperature,
                        request_options=kwargs,
                        echo_last=kwargs.get("echo_last"),
                        top_sampling_requested=bool(kwargs.get("top_sampling_logprobs")),
                        sampling_mask_requested=bool(kwargs.get("sampling_mask")),
                        sample_extra_requested=bool(kwargs.get("sample_extra_tokens")),
                        rollout_tokens_requested=bool(include_rollout_tokens),
                    )
                except Exception as e:
                    # Keep the successful raw response available to the local
                    # TITO failure recorder when SDK decoding fails. It is not
                    # included in payload-free logs or as_error_record().
                    e._fireworks_sampled_response = result
                    e._fireworks_prompt_token_ids = tuple(prompt_ids)
                    # Mark the same record exposed by drain_metrics() as failed.
                    if server_metrics is not None:
                        server_metrics.error = type(e).__name__
                    upstream_response_id = str(result["id"]) if result.get("id") else None
                    server_attempts.append(
                        SampledServerAttempt(
                            index=attempt,
                            outcome="failed",
                            status_code=200,
                            error_kind=type(e).__name__,
                            response_request_id=(
                                server_metrics.response_request_id if server_metrics is not None else None
                            ),
                            upstream_response_id=upstream_response_id,
                            server_metrics=server_metrics,
                        )
                    )
                    self._attach_attempt_context(e, logical_request_id, attempt, server_attempts)
                    raise
                upstream_response_id = str(result["id"]) if result.get("id") else None
                server_attempts.append(
                    SampledServerAttempt(
                        index=attempt,
                        outcome="succeeded",
                        status_code=200,
                        response_request_id=(
                            server_metrics.response_request_id if server_metrics is not None else None
                        ),
                        upstream_response_id=upstream_response_id,
                        server_metrics=server_metrics,
                    )
                )
                return SampledRequestResult(
                    completions=completions,
                    server_metrics=server_metrics,
                    logical_request_id=logical_request_id,
                    attempts=attempt,
                    wall_seconds=time.monotonic() - request_started,
                    upstream_response_id=upstream_response_id,
                    server_attempts=tuple(server_attempts),
                )

            # Extract payload-free failure facts for this attempt.
            response = getattr(transient, "_fireworks_response_evidence", None) or getattr(transient, "response", None)
            wire_status = getattr(response, "status_code", None)
            status = (
                transient.upstream_status
                if isinstance(transient, _UpstreamStreamError)
                else (wire_status if isinstance(transient, httpx.HTTPStatusError) else None)
            )
            request_id = getattr(transient, "_fireworks_response_request_id", None) or extract_request_id(
                getattr(response, "headers", None)
            )
            error_kind = self._classify_transient(transient)
            retryable = not isinstance(transient, _UpstreamStreamError) or status in self._RETRY_HTTP_TRANSIENT_CODES
            retry_after_s = parse_retry_after(response) if response is not None else None
            server_attempts.append(
                SampledServerAttempt(
                    index=attempt,
                    outcome="retryable_error" if retryable else "failed",
                    status_code=wire_status,
                    error_kind=error_kind,
                    response_request_id=request_id,
                    upstream_response_id=getattr(transient, "_fireworks_upstream_response_id", None),
                    server_metrics=server_metrics,
                )
            )

            if attempt == self._RETRY_MAX_ATTEMPTS or not retryable:
                terminal = self._terminal_error(
                    transient,
                    attempts=attempt,
                    final_status=status,
                    final_error_kind=error_kind,
                    request_id=request_id,
                    context=context,
                    logical_request_id=logical_request_id,
                    label=label,
                    prompt_ids=prompt_ids,
                    max_tokens=max_tokens,
                    kwargs=kwargs,
                    diagnostic_context=diagnostic_context,
                )
                self._attach_attempt_context(terminal, logical_request_id, attempt, server_attempts)
                raise terminal from transient

            if wire_status == 429 and isinstance(response, httpx.Response):
                notice = getattr(self, "_free_tier_rate_limit_notice", None)
                if notice is None:
                    notice = self._free_tier_rate_limit_notice = _FreeTierRateLimitNotice()
                notice.observe(response)
            try:
                backoff = await self._backoff_after_transient(backoff, retry_after_s=retry_after_s)
            except asyncio.CancelledError as exc:
                self._attach_attempt_context(exc, logical_request_id, attempt, server_attempts)
                raise

        # Range above guarantees the last attempt either returns or re-raises.
        # This line is here only to satisfy the type checker's flow analysis.
        raise AssertionError("unreachable: retry loop exited without return/raise")

    @staticmethod
    def _raw_logprobs_match_sampling_params(temperature: float, kwargs: Mapping[str, Any]) -> bool:
        """Check whether the request permits the legacy raw-logprob fallback."""
        neutral_values = (
            ("top_p", 1.0),
            ("top_k", 0),
            ("min_p", 0.0),
            ("typical_p", 1.0),
            ("frequency_penalty", 0.0),
            ("presence_penalty", 0.0),
            ("repetition_penalty", 1.0),
            ("cycle_multiplier", 0.0),
            ("min_tokens", 0),
            ("ignore_eos", False),
            ("watermark", False),
        )
        if temperature != 1.0 or any(kwargs.get(key, default) != default for key, default in neutral_values):
            return False
        if any(
            kwargs.get(key) is not None
            for key in (
                "dynamic_temperature",
                "mirostat_target",
                "fw_grammar",
                "grammar",
                "guided_decoding",
                "forced_generation",
                "acceptance_probs_override",
                "cactus_delta",
            )
        ):
            return False
        response_format = kwargs.get("response_format")
        return not kwargs.get("logit_bias") and response_format in (None, {"type": "text"})

    def _warn_missing_sampling_logprob_fallback(self) -> None:
        if self._warned_missing_sampling_logprob_fallback:
            return
        self._warned_missing_sampling_logprob_fallback = True
        logger.warning(
            "Deployment response omitted logprobs.content[].sampling_logprob; "
            "using raw logprob for a request with neutral sampling options "
            "(temperature=1, top_p=1, top_k=0). Requests with sampling "
            "filters, penalties, or constraints require serving to emit sampling_logprob."
        )

    def _parse_completions_result(
        self,
        result: dict[str, Any],
        prompt_ids: list[int],
        max_seq_len: int | None,
        user_requested_logprobs: bool,
        routing_requested: bool,
        echo_mode: bool,
        *,
        temperature: float = 1.0,
        request_options: Mapping[str, Any] | None = None,
        echo_last: int | None = None,
        top_sampling_requested: bool = False,
        sampling_mask_requested: bool = False,
        sample_extra_requested: bool = False,
        rollout_tokens_requested: bool = False,
    ) -> List[SampledCompletion]:
        """Parse a completions API response into SampledCompletion objects."""
        completions: List[SampledCompletion] = []
        for choice in result.get("choices", []):
            text = choice.get("text", "")
            finish_reason = choice.get("finish_reason", "unknown")
            completion_ids = choice.get("token_ids")

            if completion_ids is None:
                raise RuntimeError(
                    format_sdk_error(
                        "Deployment did not return completion token IDs",
                        f"The API response is missing choice.token_ids. Got choice keys: {list(choice.keys())}",
                        "Token-in RL rollouts require exact completion token IDs. "
                        "Serving must return incremental token IDs and server prompt IDs.",
                        docs_url=DOCS_SDK,
                        show_support=True,
                    )
                )

            raw_logprobs = self._extract_logprobs(choice, field="logprob") if user_requested_logprobs else None
            sampling_logprobs = (
                self._extract_logprobs(choice, field="sampling_logprob", allow_none=True)
                if user_requested_logprobs
                else None
            )
            used_raw_logprob_fallback = False
            if (
                sampling_logprobs is not None
                and all(value is None for value in sampling_logprobs)
                and raw_logprobs is not None
                and request_options is not None
                and self._raw_logprobs_match_sampling_params(temperature, request_options)
            ):
                # Backward compatibility for legacy completions routes that
                # expose only raw logprob for full-distribution sampling.
                self._warn_missing_sampling_logprob_fallback()
                sampling_logprobs = list(raw_logprobs)
                used_raw_logprob_fallback = bool(sampling_logprobs)
            routing_matrices = None
            if routing_requested:
                if (
                    not self.r3_store_id
                    or choice.get("routing_matrix_format") != "parquet_v1"
                    or choice.get("r3_store_id") != self.r3_store_id
                    or "routing_references" not in choice
                ):
                    raise ValueError("Deployment did not return R3 references in the trainer's shared storage domain")
                routing_matrices = RoutingReferences.from_dict(choice["routing_references"])
                if any(file.get("store_id") != self.r3_store_id for file in routing_matrices.files):
                    raise ValueError("R3 references belong to a different shared storage domain")
            sampling_references = {}
            for requested, column in (
                (top_sampling_requested, "top_sampling"),
                (sampling_mask_requested, "sampling_mask"),
                (sample_extra_requested, "sample_extra"),
            ):
                if not requested:
                    continue
                if choice.get(f"{column}_format") != "parquet_v1" or f"{column}_references" not in choice:
                    raise ValueError(f"Deployment did not return Parquet {column} references")
                if not self.r3_store_id or choice.get("r3_store_id") != self.r3_store_id:
                    raise ValueError(
                        "Deployment did not acknowledge Parquet sampling in the trainer's shared storage domain"
                    )
                references = RoutingReferences.from_dict(choice[f"{column}_references"])
                if any(file.get("store_id") != self.r3_store_id for file in references.files):
                    raise ValueError("Sampling references belong to a different shared storage domain")
                sampling_references[column] = references

            rollout_tokens_references = None
            rollout_tokens_unavailable_reason: str | None = None
            has_rollout_refs = "rollout_tokens_references" in choice
            has_rollout_fmt = "rollout_tokens_format" in choice
            if has_rollout_refs or has_rollout_fmt:
                if self.replay_recipient:
                    raise ValueError("Protected replay does not support rollout_tokens_references")
                if choice.get("rollout_tokens_format") != "parquet_v1" or not has_rollout_refs:
                    raise ValueError("Deployment returned incomplete Parquet rollout_tokens references")
                if not self.r3_store_id or choice.get("r3_store_id") != self.r3_store_id:
                    raise ValueError(
                        "Deployment did not acknowledge Parquet rollout_tokens in the trainer's shared storage domain"
                    )
                rollout_tokens_references = validate_rollout_tokens_references(
                    choice["rollout_tokens_references"],
                    store_id=self.r3_store_id,
                    min_length=1,
                )
            elif rollout_tokens_requested:
                rollout_tokens_unavailable_reason = "not_returned_by_deployment"
                if not self._warned_rollout_tokens_unavailable:
                    self._warned_rollout_tokens_unavailable = True
                    logger.warning(
                        "include_rollout_tokens=True was requested, but deployment %s did not return "
                        "rollout_tokens_references; continuing with inline tokens",
                        self.model,
                    )

            expanded_prompt_ids = choice.get("prompt_token_ids")
            if expanded_prompt_ids is not None:
                prompt_for_full = [int(x) for x in expanded_prompt_ids]
            else:
                prompt_for_full = list(prompt_ids)

            # With echo=True the API returns P+C tokens in
            # choice.token_ids and logprobs cover all P+C positions.
            # Strip the prompt prefix (verified by actual content match)
            # and drop the unconditional first-token logprob to get
            # P+C-1 training-aligned entries.
            lp_is_echo = False
            echoed_count = 0
            if echo_last is not None:
                if isinstance(echo_last, bool) or not isinstance(echo_last, int) or echo_last < 0:
                    raise ValueError("echo_last must be a nonnegative integer")
                echo_count = min(echo_last, len(prompt_for_full))
            else:
                echo_count = len(prompt_for_full) if echo_mode else 0
            if echo_count:
                expected_prefix = prompt_for_full[-echo_count:]
                if completion_ids[:echo_count] != expected_prefix:
                    raise RuntimeError("Echo response format mismatch: echoed suffix differs from prompt token IDs")
                response_count = len(completion_ids)
                for values in (
                    raw_logprobs,
                    sampling_logprobs,
                    routing_matrices,
                ):
                    if values is not None and len(values) != response_count:
                        raise RuntimeError("Echo response arrays do not align with returned token IDs")
                completion_ids = completion_ids[echo_count:]
                # Only a full echo contains the unconditional first-token row.
                drop = int(echo_count == len(prompt_for_full))
                echoed_count = echo_count - drop
                lp_is_echo = raw_logprobs is not None or sampling_logprobs is not None
                if raw_logprobs is not None:
                    raw_logprobs = raw_logprobs[drop:]
                if sampling_logprobs is not None:
                    sampling_logprobs = sampling_logprobs[drop:]
                if routing_matrices is not None:
                    routing_matrices = routing_matrices[drop:]
                # Echoed prompt rows carry no sampling payload; keep completion rows only.
                for column, references in sampling_references.items():
                    if len(references) == response_count:
                        sampling_references[column] = references[echo_count:]
            if routing_matrices is not None:
                completion_count = len(completion_ids)
                if len(routing_matrices) != echoed_count + completion_count:
                    raise RuntimeError("R3 references do not align with returned token IDs")
                if completion_count and routing_has_gaps(routing_matrices[echoed_count:]):
                    raise ValueError("Deployment returned R3 references without stored rows for generated tokens")
            for column, references in sampling_references.items():
                if len(references) != len(completion_ids):
                    raise RuntimeError(f"{column} references do not align with completion token IDs")
                if any(span.get("file_index") is None for span in references.spans):
                    raise ValueError(
                        f"Deployment returned {column} references without stored rows for generated tokens"
                    )

            full_tokens = prompt_for_full + list(completion_ids)
            if rollout_tokens_references is not None and len(rollout_tokens_references) != len(full_tokens):
                raise RuntimeError("rollout_tokens references do not align with full token IDs")
            # Prompt-only echoes (len(completion_ids) == 0) legitimately have no sampling_logprob;
            # only discard rollout_tokens_references when raw logprobs substituted for generated tokens.
            if rollout_tokens_references is not None and used_raw_logprob_fallback and len(completion_ids) > 0:
                logger.warning(
                    "Discarding rollout_tokens_references because sampling_logprob was absent "
                    "and synthesized from raw inference_logprobs (Parquet rows may carry NaN logprobs)"
                )
                rollout_tokens_references = None
                rollout_tokens_unavailable_reason = "raw_logprob_fallback"
            if max_seq_len is not None and len(full_tokens) > max_seq_len:
                logger.debug(
                    "Completion post-filtered: %d tokens > max_seq_len %d",
                    len(full_tokens),
                    max_seq_len,
                )
                continue

            completions.append(
                SampledCompletion(
                    text=text,
                    full_tokens=full_tokens,
                    prompt_len=len(prompt_for_full),
                    finish_reason=finish_reason,
                    completion_len=len(completion_ids),
                    inference_logprobs=raw_logprobs,
                    sampling_logprobs=sampling_logprobs,
                    logprobs_echoed=lp_is_echo,
                    echoed_prompt_logprob_count=echoed_count,
                    routing_matrices=routing_matrices,
                    top_sampling_references=sampling_references.get("top_sampling"),
                    sampling_mask_references=sampling_references.get("sampling_mask"),
                    sample_extra_references=sampling_references.get("sample_extra"),
                    rollout_tokens_references=rollout_tokens_references,
                    rollout_tokens_unavailable_reason=rollout_tokens_unavailable_reason,
                )
            )

        return completions
