"""Fireworks training clients for full-parameter and LoRA training.

The clients support:
  1. training-client creation with lora_config=None support
  2. optimizer-step grad_accumulation_normalization and grad-norm metrics controls
  3. routing_matrices-aware JSON request sizing
  4. forward() JSON chunk parallelization
  5. forward_backward() response_tokens backfill for cross_entropy
  6. save_state() blocking waits and unsupported-overwrite guards
  7. save_weights_for_sampler_ext() checkpoint_type support
  8. DCP checkpoint listing
  9. HF PEFT adapter warm-start loading (weights-only)
  10. custom-loss backward reuse of a compatible forward result

Shared request, future and lifecycle behavior lives in the owned runtime.
"""

from __future__ import annotations

import os
import re
import json
import math
import time
import uuid
import base64
import asyncio
import logging
import warnings
import threading
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, TypeVar, Callable, Optional, NamedTuple
from contextlib import nullcontext, asynccontextmanager
from dataclasses import asdict, fields, replace, dataclass, is_dataclass
from collections.abc import Mapping, Sequence, AsyncGenerator
from concurrent.futures import Future as ConcurrentFuture, wait as wait_concurrent_futures

import numpy as np
from pydantic import Field, BaseModel, StrictBool, field_validator, model_validator

from fireworks.training.sdk import types
from fireworks.training.sdk._core import TrainingError, APIStatusError, SamplingClient
from fireworks.training.sdk._core._compat import model_dump as _training_model_dump
from fireworks.training.sdk.kimi.k2_identity import get_k2_profile
from fireworks.training.sdk.tokenizer_identity import (
    GLM54_MODEL_NAME,
    GLM54_REPOSITORY,
    KIMI_K32_FLASH_MODEL_NAME,
    KIMI_K32_FLASH_REPOSITORY,
    is_code_free_model_name,
    is_minimax_m2_model_name,
    is_kimi_k3_k31_model_name,
    is_minimax_m2_tokenizer_source,
    is_kimi_k3_k31_tokenizer_source,
    is_standard_tokenizer_model_name,
    requires_code_free_tokenizer_loading,
)
from fireworks.training.sdk._core.lib._auth_token_provider import (
    extract_workload_identity_auth,
    resolve_workload_identity_auth,
)

if TYPE_CHECKING:
    from transformers import PreTrainedTokenizerBase

    from fireworks.lib.workload_identity import WorkloadIdentity, WorkloadIdentityAuth
from fireworks.training.sdk._wire import codec as wire_codec, transport as wire, training_v2_pb2 as wire_pb
from fireworks.training.sdk._comms import Comms, comms_context
from fireworks.training.sdk.routing import (
    RoutingReferences,
    RoutingMatrixFormat,
    parse_protected_store,
    validate_rollout_tokens_batch,
    validate_rollout_tokens_references,
)
from fireworks.training.sdk.decision import SamplerCheckpointMetadata
from fireworks.training.sdk._constants import (
    INFLIGHT_PUBLISH_WEIGHTS_PATH,
    CLEANUP_DEPLOYMENT_ON_CLOSE_DELETE,
    CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO,
    DeploymentCleanupOnClose,
)
from fireworks.training.sdk.deployment import (
    DeploymentConfig,
    DeploymentManager,
    DeploymentSampler,
)
from fireworks.training.sdk._wire.codec import V2UnsupportedError
from fireworks.training.sdk._rest_client import _RestClient
from fireworks.training.sdk._core._client import resolve_training_base_url
from fireworks.training.sdk._core.lib.comms import CommsV2APIFuture
from fireworks.training.sdk._snapshot_chain import (
    ExportRounding,
    ExportPrecision,
    SamplerCheckpointType,
    resolve_export_rounding,
    resolve_export_precision,
    normalize_checkpoint_type,
    resolve_next_checkpoint_type,
)
from fireworks.training.sdk._wire.negotiation import model_wire_state
from fireworks.training.sdk._core.lib.telemetry import Telemetry
from fireworks.training.sdk.sampling_observability import clean_context
from fireworks.training.sdk._core.lib._pydantic_conv import to_pydantic_input
from fireworks.training.sdk._core.lib.capacity_retry import (
    _mark_serverless_supervised_409_retry,
)
from fireworks.training.sdk._core.lib.api_future_impl import _APIFuture, _CombinedAPIFuture
from fireworks.training.sdk._core.lib.queue_state_logger import QueueStateLogger
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import APIFuture, AwaitableConcurrentFuture
from fireworks.training.sdk._core.lib.public_interfaces.rest_client import RestClient
from fireworks.training.sdk._core.lib.public_interfaces.service_client import ServiceClient, _get_default_headers
from fireworks.training.sdk._core.lib.public_interfaces.training_client import (
    CustomLossFnV1,
    TrainingClient,
    _admit_call,
    _backward_custom_loss,
    _resolve_optim_params,
    _mask_ignored_linear_weights,
    combine_fwd_bwd_output_results,
)


class LoadAdapterResponse(BaseModel):
    """Response from /api/v1/load_adapter after the op completes."""

    model_id: str
    adapter_path: Optional[str] = None
    adapter_ref: Optional[str] = None
    lora_rank: Optional[int] = None
    type: Literal["load_adapter"] = "load_adapter"

    model_config = {"protected_namespaces": ()}


logger = logging.getLogger(__name__)
T = TypeVar("T")
DEFAULT_FIREWORKS_API_URL = "https://api.fireworks.ai"
_INFERENCE_DEPLOYMENT_TERMINAL_STATES = frozenset({"FAILED", "DELETED", "DELETING"})
SAMPLER_SHUTDOWN_TIMEOUT_S: int = 10
# Agentic turns have been observed generating for ~50 minutes before completing.
SAMPLER_DRAIN_TIMEOUT_S: float = 3600.0
DEFAULT_PARALLEL_CHUNK_SEND_CONCURRENCY: int = 128
PARALLEL_CHUNK_SEND_CONCURRENCY_ENV = "FIREWORKS_TRAINING_PARALLEL_CHUNK_SEND_CONCURRENCY"
TRAINING_RELEASE_CHANNEL_ENV = "FIREWORKS_TRAINING_RELEASE_CHANNEL"
TRAINING_RELEASE_CHANNEL_HEADER = "Fireworks-Release-Channel"
TRAINING_TIER_ENV = "FIREWORKS_TRAINING_TIER"
TRAINING_TIER_HEADER = "Fireworks-Training-Tier"
FREE_TIER_RUN_NOTICE = (
    "Free tier run: lower rate limits and slower than paid; it can wait behind paid work. "
    "Use training_tier='paid' for a faster run."
)
FIRETITAN_TINKER_CLIENT_CONFIG: dict[str, bool] = {
    "parallel_fwdbwd_chunks": True,
    "proto_write_fwdbwd": False,
    "proto_compress_fwdbwd": False,
    "sample_no_retries": False,
    "use_pyqwest_transport": True,
}


class _BaseOnlyCreateModelRequest(types.CreateModelRequest):
    base_only: bool = True


class _CreateModelResponse(types.CreateModelResponse):
    """Retain the selected trainer's optional communication capability."""

    comms: Comms = "v1"
    routing_matrix_format: RoutingMatrixFormat | None = None
    r3_store_id: str | None = None
    # Trainer-authoritative Router Replay capability for the loaded base model.
    # None when the trainer predates the field (or its topology is unknown);
    # callers then fall back to probing the model. See supports_router_replay
    # on FiretitanTrainingClient.
    supports_router_replay: bool | None = None
    supports_custom_loss_graph: bool | None = None
    supports_target_logprob_support: bool | None = None
    supports_reinforce: bool | None = None
    supports_score_centering: bool | None = None
    supports_mc_score_centering: bool | None = None
    supports_topk_score_centering: bool | None = None
    supports_policy_importance_sampling: bool | None = None
    supports_policy_diagnostics: bool | None = None
    supports_rollout_tokens_references: bool | None = None
    supports_rdma_weight_sync: bool = False
    rdma_weight_sync_enabled: bool | None = None
    model_config = {"protected_namespaces": ()}

    @field_validator("comms", mode="before")
    @classmethod
    def _known_value_type(cls, value: Any) -> Comms:
        # Unknown optional capabilities must not break otherwise valid models.
        return "v2" if value == "v2" else "v1"

    @field_validator("routing_matrix_format", mode="before")
    @classmethod
    def _known_routing_matrix_format(cls, value: object) -> RoutingMatrixFormat | None:
        return "parquet_v1" if value == "parquet_v1" else None

    @field_validator(
        "supports_router_replay",
        "supports_target_logprob_support",
        "rdma_weight_sync_enabled",
        "supports_reinforce",
        "supports_score_centering",
        "supports_mc_score_centering",
        "supports_topk_score_centering",
        "supports_policy_importance_sampling",
        "supports_policy_diagnostics",
        "supports_rollout_tokens_references",
        mode="before",
    )
    @classmethod
    def _known_router_replay_capability(cls, value: Any) -> bool | None:
        # Only a real bool is a decision; anything else is "unknown" so the
        # caller falls back instead of mis-reading a malformed value.
        return value if isinstance(value, bool) else None

    @field_validator("supports_rdma_weight_sync", mode="before")
    @classmethod
    def _known_rdma_support(cls, value):
        return value is True


class WeightSyncResponse(BaseModel):
    """A completed weight publication and its timing metrics."""

    version: str
    optimizer_version: int | None = None
    metrics: dict[str, float] = Field(default_factory=dict)


class FiretitanSamplingParams(types.SamplingParams):
    """Tinker sampling parameters with optional FireTitan response fields."""

    include_routing_matrix: bool = False
    top_sampling_logprobs: int | None = Field(default=None, gt=0, strict=True)
    """Capture a probability head of at most this width as completion-aligned Parquet references."""
    sample_extra_tokens: int | None = Field(default=None, ge=1, le=64, strict=True)
    """Capture independent draws with replacement as completion-aligned Parquet references."""
    sampling_mask: StrictBool | Literal["parquet_v1"] | None = None
    """Capture complete replay-mask IDs; top_sampling_logprobs is optional and used only for SC."""
    # Parquet R3 retention from file creation. None uses the serving default (6h).
    r3_ttl_seconds: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def validate_score_centering_capture(self):
        if self.top_sampling_logprobs is not None and self.sample_extra_tokens is not None:
            raise ValueError("Top sampling and extra sampling SC candidates are mutually exclusive")
        return self


@dataclass(frozen=True)
class FiretitanSampledSequence(types.SampledSequence):
    """A Tinker sampled sequence with FireTitan-specific token metadata."""

    routing_matrices: RoutingReferences | None = None
    top_sampling_references: RoutingReferences | None = None
    sampling_mask_references: RoutingReferences | None = None
    """Sampling-support rows for generated tokens only, independent of prompt echo."""
    sample_extra_references: RoutingReferences | None = None


@dataclass(frozen=True)
class FiretitanSampleResponse(types.SampleResponse):
    """A Tinker sample response containing extended FireTitan sequences."""

    sequences: Sequence[FiretitanSampledSequence]


# Default LoRA alpha. Tinker pins alpha to this value regardless of rank; the
# FireTitan backend would otherwise default to 2 * rank, so we send it
# explicitly to keep the alpha/rank scale consistent across stacks.
DEFAULT_LORA_ALPHA = 32

# Backend LoRA init method when ``lora_init_method`` is omitted.
DEFAULT_LORA_INIT_METHOD = "kaiming"


class SamplingClientClosedError(RuntimeError):
    """A sampling request was cancelled because its ``FiretitanSamplingClient`` closed.

    The request did not complete. It is safe to resubmit on a live sampling
    client, such as the one bound to the newest snapshot after a weight sync.
    """


_API_KEY_HEADER_MARKERS = ("authorization", "api-key", "apikey")
# Cloudflare Access id + secret are one credential pair; handles drop both so
# a worker's environment pair is never mixed with a producer's.
_CREDENTIAL_HEADER_MARKERS = _API_KEY_HEADER_MARKERS + ("cf-access-client", "secret", "token", "password", "cookie")


def _is_api_key_header(name: str) -> bool:
    """Whether a header carries the Fireworks API key (or another bearer)."""
    lowered = name.lower()
    return any(marker in lowered for marker in _API_KEY_HEADER_MARKERS)


class TrainingTier(str, Enum):
    """Serverless training tier of a run."""

    FREE = "free"
    PAID = "paid"


def _training_tier(field: str, value: Any) -> TrainingTier | None:
    if value is None:
        return None
    try:
        return TrainingTier(value)
    except ValueError:
        raise ValueError(f"{field} must be 'free' or 'paid', got {value!r}") from None


def _serverless_caller_headers(default_headers: Mapping[str, str] | None) -> dict[str, str]:
    """Headers the training holder sends (environment defaults such as
    Cloudflare Access, plus caller ``default_headers``), for serverless ops sent
    outside the holder. The API key is added per request instead."""
    headers = _get_default_headers() | dict(default_headers or {})
    return {key: value for key, value in headers.items() if not _is_api_key_header(key)}


def _is_credential_header(name: str) -> bool:
    """Whether a header may carry a credential; sampler handles never include these."""
    lowered = name.lower()
    return lowered == "x-fireworks-replay-admission" or any(marker in lowered for marker in _CREDENTIAL_HEADER_MARKERS)


@dataclass(frozen=True)
class _SamplingClientPickleState:
    """What a ``FiretitanSamplingClient`` is rebuilt from in another process."""

    inference_url: str
    model: str
    additional_headers: dict[str, str]
    request_context: dict[str, Any] | None
    r3_store_id: str | None
    r3_binding_required: bool
    replay_recipient: str | None = None
    api_key: str | None = None
    # Inflight-sampling state; defaults keep older handles/pickles decodable.
    cache_namespace: str | None = None
    min_weight_version: int | None = None
    inflight: bool = False
    rollout_tokens_supported: bool = False


def _unpickle_firetitan_sampling_client(
    state: _SamplingClientPickleState,
    tokenizer: Any | None = None,
    *,
    workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
) -> "FiretitanSamplingClient":
    """Rebuild a ``FiretitanSamplingClient`` from a pickle or sampler handle."""
    if workload_identity is not None:
        if state.api_key is not None:
            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        api_key: str | None = None
    else:
        api_key = state.api_key or _fireworks_api_key(None)
        if not api_key:
            raise RuntimeError(
                "This sampler handle carries no credentials: set FIREWORKS_API_KEY, pass api_key=, "
                "or pass workload_identity= to FiretitanSamplingClient.from_sampler_handle."
            )
    client = FiretitanSamplingClient.create(
        inference_url=state.inference_url,
        model=state.model,
        api_key=api_key,
        workload_identity=workload_identity,
        tokenizer=tokenizer,
        additional_headers=state.additional_headers,
        cache_namespace=state.cache_namespace,
        min_weight_version=state.min_weight_version,
        inflight=state.inflight,
    )
    client.deployment_sampler._r3_binding_required = state.r3_binding_required
    if state.r3_store_id is not None:
        # Re-negotiate the trainer shared-storage binding; the matrix format
        # upgrade stays lazy (first request probes inference support).
        client.deployment_sampler.negotiate_routing_matrix_format(
            "parquet_v1",
            state.r3_store_id,
            rollout_tokens_supported=state.rollout_tokens_supported,
            replay_recipient=state.replay_recipient,
        )
    if state.request_context is not None:
        client.deployment_sampler._request_context = dict(state.request_context)
    return client


class FiretitanSamplingClient(SamplingClient):
    """Tinker-compatible sampling wrapper backed by a ``DeploymentSampler``.

    The public surface mirrors ``tinker.lib.public_interfaces.SamplingClient``
    for sampling from an already-running Fireworks deployment. Methods return
    ``concurrent.futures.Future`` objects for sync callers and provide async
    convenience methods for coroutine users.
    """

    def __init__(
        self,
        deployment_sampler: DeploymentSampler,
    ):
        self.deployment_sampler = deployment_sampler
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._loop_lock = threading.Lock()
        self._closed = False
        self._pending: set[ConcurrentFuture[Any]] = set()
        self._pending_lock = threading.Lock()
        self._drain_thread: threading.Thread | None = None

    @classmethod
    def create(
        cls,
        *,
        inference_url: str,
        model: str,
        api_key: str | None = None,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        tokenizer: PreTrainedTokenizerBase | None = None,
        additional_headers: dict[str, str] | None = None,
        cache_namespace: str | None = None,
        min_weight_version: int | None = None,
        inflight: bool = False,
    ) -> "FiretitanSamplingClient":
        """Build a Tinker-compatible client and the underlying sampler."""
        sampler = DeploymentSampler(
            inference_url=inference_url,
            model=model,
            api_key=api_key,
            workload_identity=workload_identity,
            tokenizer=tokenizer,
            additional_headers=additional_headers,
            cache_namespace=cache_namespace,
            min_weight_version=min_weight_version,
            inflight=inflight,
        )
        return cls(sampler)

    def _pickle_state(self) -> _SamplingClientPickleState:
        sampler = self.deployment_sampler
        return _SamplingClientPickleState(
            inference_url=sampler.base_url,
            model=sampler.model,
            additional_headers=dict(sampler.additional_headers or {}),
            # Only the recognized identity keys ever reach an error report, so
            # only those are worth carrying (a credential would never be used).
            request_context=clean_context(sampler._request_context) or None,
            # Older deployment samplers expose only the physical store.
            r3_store_id=getattr(sampler, "negotiated_replay_store", sampler.r3_store_id),
            replay_recipient=getattr(sampler, "replay_recipient", None),
            r3_binding_required=getattr(sampler, "_r3_binding_required", False),
            api_key=None if extract_workload_identity_auth(sampler) is not None else sampler.api_key,
            cache_namespace=getattr(sampler, "cache_namespace", None),
            min_weight_version=getattr(sampler, "min_weight_version", None),
            inflight=bool(getattr(sampler, "inflight", False)),
            rollout_tokens_supported=bool(getattr(sampler, "rollout_tokens_supported", False)),
        )

    @property
    def rollout_tokens_supported(self) -> bool:
        """True when this sampler is bound to a v2 trainer that accepts rollout_tokens_references."""
        return self.deployment_sampler.rollout_tokens_supported

    def __reduce__(self):
        """Pickle the client for multi-process use (Tinker parity).

        Like Tinker's ``SamplingClient``, the pickle carries the connection
        state including the API key and headers, so a worker needs no
        environment of its own. Each unpickled copy gets a fresh event loop
        and HTTP clients. The tokenizer must also be picklable. Use
        ``get_sampler_handle`` to hand a sampler to another process without
        credentials.

        Workload-identity-authenticated clients cannot be pickled directly
        because subject token providers are not serialized across processes;
        pass ``get_sampler_handle()`` and call
        ``FiretitanSamplingClient.from_sampler_handle(handle, workload_identity=...)``
        in the worker instead.
        """
        if extract_workload_identity_auth(self.deployment_sampler) is not None:
            raise TypeError(
                "Cannot pickle a workload-identity-authenticated FiretitanSamplingClient because "
                "subject token providers are not serialized across processes. Pass "
                "get_sampler_handle() to the worker and call "
                "FiretitanSamplingClient.from_sampler_handle(handle, workload_identity=...)."
            )
        return (_unpickle_firetitan_sampling_client, (self._pickle_state(), self.deployment_sampler.tokenizer))

    def get_sampler_handle(self) -> str:
        """A string handle to this client's sampler, with no credentials.

        A pickle-free alternative for passing the sampler to another process:
        ``FiretitanSamplingClient.from_sampler_handle`` creates a client for the
        same sampler that authenticates with that process's credentials. The
        handle drops the API key, workload identity provider, and
        credential-like headers, and does not carry the tokenizer.
        """
        state = self._pickle_state()
        headers = {key: value for key, value in state.additional_headers.items() if not _is_credential_header(key)}
        state = replace(state, additional_headers=headers, api_key=None)
        fields_ = asdict(state)
        if state.replay_recipient is None:
            fields_.pop("replay_recipient")
        payload = json.dumps(fields_, separators=(",", ":"))
        return base64.urlsafe_b64encode(payload.encode()).decode()

    @staticmethod
    def from_sampler_handle(
        handle: str,
        *,
        api_key: str | None = None,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        tokenizer: Any | None = None,
    ) -> "FiretitanSamplingClient":
        """Create a client for the sampler behind ``handle``.

        Authenticates with ``workload_identity``, ``api_key``, or
        ``FIREWORKS_API_KEY`` from this process's environment.
        """
        if api_key is not None and workload_identity is not None:
            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        fields_ = json.loads(base64.urlsafe_b64decode(handle))
        state = _SamplingClientPickleState(**{**fields_, "api_key": api_key})
        # Credential headers were dropped when the handle was built; the
        # receiving process supplies its own from its environment (e.g.
        # Cloudflare Access), without overriding carried headers.
        state = replace(state, additional_headers=_serverless_caller_headers(state.additional_headers))
        return _unpickle_firetitan_sampling_client(
            state,
            tokenizer,
            workload_identity=workload_identity,
        )

    @staticmethod
    def _training_types():
        return types

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._closed:
            raise RuntimeError("FiretitanSamplingClient is closed")

        with self._loop_lock:
            if self._loop is not None and self._loop_thread is not None and self._loop_thread.is_alive():
                return self._loop

            loop = asyncio.new_event_loop()
            started = threading.Event()

            def _run_loop() -> None:
                asyncio.set_event_loop(loop)
                started.set()
                loop.run_forever()

            thread = threading.Thread(
                target=_run_loop,
                name="fireworks-sampling-client",
                daemon=True,
            )
            thread.start()
            started.wait()
            self._loop = loop
            self._loop_thread = thread
            return loop

    def _submit(self, coro) -> ConcurrentFuture[Any]:
        try:
            loop = self._ensure_loop()
        except RuntimeError:
            coro.close()
            raise
        future = asyncio.run_coroutine_threadsafe(self._run_until_closed(coro), loop)
        with self._pending_lock:
            self._pending.add(future)
        future.add_done_callback(self._discard_pending)
        return future

    def _discard_pending(self, future: ConcurrentFuture[Any]) -> None:
        with self._pending_lock:
            self._pending.discard(future)

    async def _run_until_closed(self, coro) -> Any:
        try:
            return await coro
        except asyncio.CancelledError:
            if self._closed:
                raise SamplingClientClosedError(
                    "FiretitanSamplingClient was closed while this request was in flight; "
                    "resubmit it on a live sampling client."
                ) from None
            raise

    @staticmethod
    async def _await_concurrent_future(future: ConcurrentFuture[Any]) -> Any:
        return await AwaitableConcurrentFuture(future)

    @staticmethod
    def _sampling_kwargs(sampling_params: types.SamplingParams) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}

        top_p = getattr(sampling_params, "top_p", None)
        if top_p is not None:
            kwargs["top_p"] = top_p

        top_k = getattr(sampling_params, "top_k", None)
        if top_k is not None and top_k >= 0:
            kwargs["top_k"] = top_k

        seed = getattr(sampling_params, "seed", None)
        if seed is not None:
            kwargs["seed"] = seed

        if isinstance(sampling_params, FiretitanSamplingParams):
            if sampling_params.sampling_mask:
                kwargs["sampling_mask"] = sampling_params.sampling_mask
            if sampling_params.include_routing_matrix:
                kwargs["include_routing_matrix"] = True
            if sampling_params.top_sampling_logprobs is not None:
                kwargs["top_sampling_logprobs"] = sampling_params.top_sampling_logprobs
                kwargs["top_sampling_format"] = "parquet_v1"
            if sampling_params.sample_extra_tokens is not None:
                kwargs["sample_extra_tokens"] = sampling_params.sample_extra_tokens
                kwargs["sample_extra_format"] = "parquet_v1"
            if (
                sampling_params.include_routing_matrix
                or sampling_params.sample_extra_tokens is not None
                or sampling_params.top_sampling_logprobs is not None
                or sampling_params.sampling_mask is not None
            ) and sampling_params.r3_ttl_seconds is not None:
                kwargs["r3_ttl_seconds"] = sampling_params.r3_ttl_seconds

        return kwargs

    @staticmethod
    def _stop_reason(finish_reason: str) -> str:
        return "length" if finish_reason == "length" else "stop"

    @staticmethod
    def _check_topk_prompt_logprobs_supported(topk_prompt_logprobs: int) -> None:
        if topk_prompt_logprobs > 0:
            raise NotImplementedError("FiretitanSamplingClient does not support topk_prompt_logprobs")

    @staticmethod
    def _prompt_token_ids(prompt: types.ModelInput) -> list[int]:
        """Flatten a text prompt. Image chunks must be projected by the caller."""
        chunks = getattr(prompt, "chunks", None)
        if chunks is not None and not all(isinstance(chunk, types.EncodedTextChunk) for chunk in chunks):
            raise ValueError(
                "FiretitanSamplingClient.sample accepts text token prompts only. "
                "Project image chunks to one placeholder token per image, then pass "
                "images= with the matching base64 data URLs."
            )
        return list(prompt.to_ints())

    async def _sample_async_impl(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool,
        topk_prompt_logprobs: int = 0,
        *,
        images: list[str] | None = None,
    ) -> types.SampleResponse:
        self._check_topk_prompt_logprobs_supported(topk_prompt_logprobs)

        tinker_types = self._training_types()
        use_firetitan_response = isinstance(sampling_params, FiretitanSamplingParams)
        # Callers with vision prompts must already project renderer image chunks
        # into placeholder tokens (and strip sampler-owned affixes). This keeps
        # the request aligned with training and lets the server expand the pads.
        prompt_token_ids = self._prompt_token_ids(prompt)
        max_tokens = getattr(sampling_params, "max_tokens", None)
        if max_tokens is None:
            max_tokens = 1024
        temperature = getattr(sampling_params, "temperature", 1.0)
        stop = getattr(sampling_params, "stop", None)

        kwargs = self._sampling_kwargs(sampling_params)
        kwargs["logprobs"] = True
        if include_prompt_logprobs:
            kwargs["echo"] = True
        if images:
            kwargs["images"] = list(images)

        completions = await self.deployment_sampler.sample_with_prompt_tokens(
            prompt_token_ids,
            n=num_samples,
            max_tokens=max_tokens,
            temperature=temperature,
            stop=stop,
            **kwargs,
        )

        sequences = []
        prompt_logprobs: list[float | None] | None = None
        for completion in completions:
            completion_tokens = completion.full_tokens[completion.prompt_len :]
            completion_logprobs = completion.sampling_logprobs
            routing_matrices = completion.routing_matrices
            if completion_logprobs is None:
                raise RuntimeError(
                    "Deployment response missing logprobs.content[].sampling_logprob; "
                    "sampled sequence logprobs must use behavior-policy logprobs."
                )
            completion_logprobs = list(completion_logprobs)
            if completion.logprobs_echoed:
                response_start = max(completion.prompt_len - 1, 0)
                raw_logprobs = completion.inference_logprobs
                if include_prompt_logprobs:
                    if raw_logprobs is None:
                        raise RuntimeError(
                            "Deployment response missing logprobs.content[].logprob; "
                            "prompt logprobs require raw model logprobs."
                        )
                    raw_logprobs = list(raw_logprobs)
                    if len(raw_logprobs) < response_start:
                        raise RuntimeError(
                            "Deployment response returned too few raw prompt logprobs "
                            f"({len(raw_logprobs)} < {response_start})."
                        )
                    prompt_logprobs = [None] + raw_logprobs[:response_start] if completion.prompt_len else []
                if len(completion_logprobs) < response_start + len(completion_tokens):
                    raise RuntimeError(
                        "Deployment response returned too few sampling logprobs "
                        f"({len(completion_logprobs)} < {response_start + len(completion_tokens)})."
                    )
                completion_logprobs = completion_logprobs[response_start : response_start + len(completion_tokens)]
                if routing_matrices is not None:
                    routing_matrices = routing_matrices[response_start : response_start + len(completion_tokens)]
            if len(completion_logprobs) != len(completion_tokens):
                raise RuntimeError(
                    "Deployment response sampling_logprobs are not aligned with completion tokens "
                    f"({len(completion_logprobs)} != {len(completion_tokens)})."
                )
            if any(lp is None for lp in completion_logprobs):
                raise RuntimeError(
                    "Deployment response has null logprobs.content[].sampling_logprob for generated tokens."
                )
            if routing_matrices is not None and len(routing_matrices) != len(completion_tokens):
                raise RuntimeError(
                    "Deployment response routing matrices are not aligned with completion tokens "
                    f"({len(routing_matrices)} != {len(completion_tokens)})."
                )
            sampled_logprobs = [float(lp) for lp in completion_logprobs]

            if use_firetitan_response:
                sequences.append(
                    FiretitanSampledSequence(
                        stop_reason=self._stop_reason(completion.finish_reason),
                        _tokens_list=completion_tokens,
                        _logprobs_list=sampled_logprobs,
                        routing_matrices=routing_matrices,
                        top_sampling_references=completion.top_sampling_references,
                        sample_extra_references=completion.sample_extra_references,
                        sampling_mask_references=completion.sampling_mask_references,
                    )
                )
            else:
                sequences.append(
                    tinker_types.SampledSequence(
                        stop_reason=self._stop_reason(completion.finish_reason),
                        _tokens_list=completion_tokens,
                        _logprobs_list=sampled_logprobs,
                    )
                )

        if use_firetitan_response:
            return FiretitanSampleResponse(
                sequences=sequences,
                _prompt_logprobs_list=prompt_logprobs if include_prompt_logprobs else None,
            )
        return tinker_types.SampleResponse(
            sequences=sequences,
            _prompt_logprobs_list=prompt_logprobs if include_prompt_logprobs else None,
        )

    def sample(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool = False,
        topk_prompt_logprobs: int = 0,
        *,
        images: list[str] | None = None,
    ) -> ConcurrentFuture[types.SampleResponse]:
        """Generate completions with the Tinker ``SamplingClient`` signature.

        ``images`` pairs with a token prompt that already contains one
        placeholder per image. Renderer image chunks and sampler-owned
        affixes must be projected before calling this method.
        """
        self._check_topk_prompt_logprobs_supported(topk_prompt_logprobs)
        return self._submit(
            self._sample_async_impl(
                prompt,
                num_samples,
                sampling_params,
                include_prompt_logprobs,
                topk_prompt_logprobs,
                images=images,
            )
        )

    async def sample_async(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool = False,
        topk_prompt_logprobs: int = 0,
        *,
        images: list[str] | None = None,
    ) -> types.SampleResponse:
        """Async version of :meth:`sample`."""
        return await self._await_concurrent_future(
            self.sample(
                prompt,
                num_samples,
                sampling_params,
                include_prompt_logprobs,
                topk_prompt_logprobs,
                images=images,
            )
        )

    async def _compute_logprobs_async_impl(self, prompt: types.ModelInput) -> list[float | None]:
        tinker_types = self._training_types()
        response = await self._sample_async_impl(
            prompt,
            num_samples=1,
            sampling_params=tinker_types.SamplingParams(max_tokens=1, temperature=1.0, top_p=1.0),
            include_prompt_logprobs=True,
        )
        return list(response.prompt_logprobs or [])

    def compute_logprobs(self, prompt: types.ModelInput) -> ConcurrentFuture[list[float | None]]:
        """Compute prompt token logprobs with the Tinker client signature.

        Warning: we don't recommend using the sampling client to compute logprobs.
        Please use ``training_client.forward()`` instead.
        """
        warnings.warn(
            "We don't recommend using the sampling client to compute logprobs. "
            "Please use training_client.forward() instead.",
            UserWarning,
            stacklevel=2,
        )
        return self._submit(self._compute_logprobs_async_impl(prompt))

    async def compute_logprobs_async(self, prompt: types.ModelInput) -> list[float | None]:
        """Async version of :meth:`compute_logprobs`."""
        return await self._await_concurrent_future(self.compute_logprobs(prompt))

    def get_tokenizer(self) -> PreTrainedTokenizerBase:
        """Return the tokenizer attached to the underlying deployment sampler."""
        if self.deployment_sampler.tokenizer is None:
            raise ValueError("DeploymentSampler was created without a tokenizer")
        return self.deployment_sampler.tokenizer

    def get_base_model(self) -> str:
        """Return the model/deployment name used by the underlying sampler."""
        return self.deployment_sampler.model

    async def get_base_model_async(self) -> str:
        """Async version of :meth:`get_base_model`."""
        return self.get_base_model()

    def get_telemetry(self) -> "Telemetry | None":
        """Match Tinker's ``SamplingClient`` telemetry hook.

        FireTitan's deployment sampler has no telemetry sink, so this always
        returns ``None`` — the Tinker-shaped ``Telemetry | None`` return type is
        preserved so callers relying on the contract keep working.
        """
        return None

    async def _aclose_sampler(self) -> None:
        async_client = self.deployment_sampler._async_client
        self.deployment_sampler._async_client = None
        if async_client is not None and not async_client.is_closed:
            await async_client.aclose()
        self.deployment_sampler._sync_client.close()

    async def _shutdown(self) -> None:
        # Cancel before closing transports: a request killed by aclose() instead
        # surfaces as a transport error and may try to retry on a stopped loop.
        current = asyncio.current_task()
        tasks = [task for task in asyncio.all_tasks() if task is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._aclose_sampler()

    def close(self, drain_timeout_s: float = SAMPLER_DRAIN_TIMEOUT_S) -> None:
        """Stop accepting requests, then shut down once in-flight requests finish.

        A weight sync closes the previous snapshot's client while its turns are
        still generating. Those keep streaming on the previous snapshot so their
        trajectories continue; with requests in flight the drain runs in the
        background and this returns immediately. Requests still running after
        ``drain_timeout_s`` are cancelled while the loop still runs and
        their futures fail with :class:`SamplingClientClosedError`.
        """
        if self._closed:
            return
        self._closed = True

        with self._pending_lock:
            pending = list(self._pending)
        if pending and drain_timeout_s > 0 and self._loop_thread is not threading.current_thread():
            self._drain_thread = threading.Thread(
                target=self._drain_and_shutdown,
                args=(pending, drain_timeout_s),
                name="fireworks-sampling-client-drain",
                daemon=True,
            )
            self._drain_thread.start()
            return
        self._shutdown_loop()

    def _drain_and_shutdown(self, pending: list[ConcurrentFuture[Any]], drain_timeout_s: float) -> None:
        wait_concurrent_futures(pending, timeout=drain_timeout_s)
        self._shutdown_loop()

    def _shutdown_loop(self) -> None:
        loop = self._loop
        thread = self._loop_thread
        if loop is not None and loop.is_running():
            if thread is threading.current_thread():
                shutdown = loop.create_task(self._shutdown())
                shutdown.add_done_callback(lambda _: loop.stop())
            else:
                future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                try:
                    future.result(timeout=SAMPLER_SHUTDOWN_TIMEOUT_S)
                except Exception:
                    logger.debug("Failed to close FiretitanSamplingClient cleanly", exc_info=True)
                loop.call_soon_threadsafe(loop.stop)
                if thread is not None:
                    thread.join(timeout=SAMPLER_SHUTDOWN_TIMEOUT_S)
                if thread is None or not thread.is_alive():
                    loop.close()
                else:
                    logger.debug(
                        "Skipped closing FiretitanSamplingClient loop because the loop thread "
                        "did not stop before the close timeout"
                    )
        else:
            self.deployment_sampler.close()

        self._loop = None
        self._loop_thread = None

    def __enter__(self) -> "FiretitanSamplingClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class _TrainingKey(NamedTuple):
    base_model: str
    lora_rank: int
    seed: int | None
    train_mlp: bool
    train_attn: bool
    train_unembed: bool
    lora_alpha: int | None
    projection_head_dim: int | None
    lora_init_method: str | None
    optimizer_family: str = "adamw"
    training_tier: TrainingTier = TrainingTier.PAID


class _MappedAPIFuture(APIFuture[T]):
    """Apply a post-processing transform to another API future."""

    def __init__(self, inner: APIFuture[T], transform: Callable[[T], T]):
        self._inner = inner
        self._transform = transform

    def result(self, timeout: float | None = None) -> T:
        return self._transform(self._inner.result(timeout))

    async def result_async(self, timeout: float | None = None) -> T:
        return self._transform(await self._inner.result_async(timeout))

    def __await__(self):
        return self.result_async().__await__()


class _ImmediateAPIFuture(APIFuture[T]):
    """Already-completed API future for compatibility wrappers."""

    def __init__(self, value: T):
        self._value = value

    def result(self, timeout: float | None = None) -> T:
        return self._value

    async def result_async(self, timeout: float | None = None) -> T:
        return self._value

    def __await__(self):
        return self.result_async().__await__()


_EMBEDDING_OUTPUTS_UNSUPPORTED = (
    "Embedding, projection and contrastive outputs are not supported by this trainer; "
    "it returns logprobs only (forward, forward_backward, forward_backward_custom with output='logprobs')"
)


def _reject_checkpoint_ttl(ttl_seconds: int | None) -> None:
    if ttl_seconds is not None:
        raise NotImplementedError(
            "Fireworks training does not support checkpoint ttl_seconds. "
            "Checkpoint retention is managed separately from save operations."
        )


class GradAccNormalization(str, Enum):
    """Gradient accumulation normalization modes for ``optim_step``."""

    NUM_LOSS_TOKENS = "num_loss_tokens"
    """Divide accumulated gradients by total non-zero-grad tokens (per-token mean)."""
    NUM_SEQUENCES = "num_sequences"
    """Divide accumulated gradients by total sequences with non-zero grads (per-sequence mean)."""
    NONE = "none"
    """No normalization -- gradients used as-is."""


class GradNormMetricsMode(str, Enum):
    """Trainer-side grad-norm metric emission modes for ``optim_step``."""

    OFF = "off"
    """Do not compute or emit grad-norm metrics."""
    BASIC = "basic"
    """Emit global/RMS grad-norm metrics only."""
    DETAILED = "detailed"
    """Emit global/RMS grad-norm metrics plus coarse parameter buckets."""


def _grad_accumulation_normalization_value(
    value: GradAccNormalization | str | None,
) -> str | None:
    if value is None:
        return None
    if isinstance(value, GradAccNormalization):
        return value.value
    try:
        return GradAccNormalization(str(value).lower()).value
    except ValueError as exc:
        valid = ", ".join(mode.value for mode in GradAccNormalization)
        raise ValueError(f"Unknown grad_accumulation_normalization {value!r}; expected one of: {valid}") from exc


def _grad_norm_metrics_mode_value(
    value: GradNormMetricsMode | bool | str | None,
) -> bool | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, GradNormMetricsMode):
        return value.value
    try:
        return GradNormMetricsMode(str(value).lower()).value
    except ValueError as exc:
        valid = ", ".join(mode.value for mode in GradNormMetricsMode)
        raise ValueError(f"Unknown emit_grad_norm_metrics {value!r}; expected bool or one of: {valid}") from exc


def _pop_alias(
    values: dict[str, Any],
    canonical: str,
    *aliases: str,
) -> None:
    present_aliases = [alias for alias in aliases if alias in values]
    if canonical in values and present_aliases:
        alias_list = ", ".join(present_aliases)
        raise ValueError(f"Pass either {canonical!r} or alias {alias_list}, not both")
    if len(present_aliases) > 1:
        alias_list = ", ".join(present_aliases)
        raise ValueError(f"Pass only one alias for {canonical!r}; got {alias_list}")
    if present_aliases:
        values[canonical] = values.pop(present_aliases[0])


def _managed_config_from_kwargs(kwargs: dict[str, Any]):
    """Normalize recipe argument names before validating the provisioning config."""
    from fireworks.training.sdk.managed import FiretitanProvisioningConfig

    _pop_alias(kwargs, "base_model", "model_name")
    _pop_alias(kwargs, "training_shape_id", "training_shape", "training_shape_ref")
    _pop_alias(kwargs, "trainer_job_id", "trainer_id")
    _pop_alias(kwargs, "replica_count", "deployment_replica_count")
    for optional_ref_field in ("reference_training_shape_id", "reference_trainer_job_id"):
        if kwargs.get(optional_ref_field) == "":
            kwargs[optional_ref_field] = None
    return FiretitanProvisioningConfig(**kwargs)


def _validate_provisioning_value(field: str, passed: Any, configured: Any) -> None:
    if passed != configured:
        raise ValueError(f"{field} is fixed by the service config; expected {configured!r}, got {passed!r}")


def _is_serverless_session_id(session_id: Any) -> bool:
    """True for a CP-minted serverless training session id (``ts-<hex>``).

    The serverless gateway mints these at ``create_session``; managed / dedicated
    direct trainers use a different id shape, so the CP training-session resource
    name only applies to ``ts-`` sessions.
    """
    return isinstance(session_id, str) and session_id.startswith("ts-")


_TRAINING_SESSION_CHECKPOINT_RE = re.compile(
    r"^(?:accounts/(?P<account>[^/]+)/)?(?:trainingSessions/)?(?P<session_id>ts-[A-Za-z0-9-]+)(?:/checkpoints/(?P<checkpoint>.+))?$"
)


def _parse_training_session_checkpoint_path(model_path: Any) -> Optional[tuple[str | None, str, str | None]]:
    """Parse a ``model_path`` that explicitly targets an existing training
    session's checkpoint, instead of the trainer-side checkpoint format
    (``<account>/run-.../step-...``) that is resolved against the caller's own
    session.

    Recognized forms (``accounts/`` and ``checkpoints/`` prefixes optional):

    - ``accounts/<a>/trainingSessions/<ts>/checkpoints/<ckpt>``
    - ``trainingSessions/<ts>/checkpoints/<ckpt>``
    - ``<ts>/checkpoints/<ckpt>``

    Returns ``(account_or_None, session_id, checkpoint_or_None)``, or ``None``
    when ``model_path`` does not name a training session.
    """
    if not isinstance(model_path, str):
        return None
    match = _TRAINING_SESSION_CHECKPOINT_RE.match(model_path.strip().strip("/"))
    if match is None or not _is_serverless_session_id(match.group("session_id")):
        return None
    return match.group("account"), match.group("session_id"), match.group("checkpoint")


def _run_id_from_model_id(model_id: Any) -> str | None:
    """The CP run id from a run-scoped ``model_id`` (``{run_id}:train:{seq}``).

    The control plane owns ``run_id`` (``run-<hex>``); the trainer owns the
    ``:train:<seq>`` suffix. Returns None for non-run-scoped ids (base-only
    reference models, managed / dedicated trainers).
    """
    if not isinstance(model_id, str):
        return None
    run_id, sep, _ = model_id.partition(":train:")
    return run_id if sep and run_id.startswith("run-") else None


def _create_base_only_training_client(
    holder: Any,
    base_model: str,
    user_metadata: dict[str, str] | None,
    *,
    request_type: str,
) -> FiretitanTrainingClient:
    session_id = holder.get_session_id()
    model_seq_id = holder.get_training_client_id()

    wire_state = model_wire_state(holder)

    async def _create():
        start = time.time()

        async def v1():
            with holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                return await client.models.create(
                    request=_BaseOnlyCreateModelRequest(
                        session_id=session_id,
                        model_seq_id=model_seq_id,
                        base_model=base_model,
                        base_only=True,
                        user_metadata=user_metadata,
                    ),
                )

        async def v2():
            request = wire_codec.encode_create_model(
                model_seq_id=model_seq_id,
                base_model=base_model,
                user_metadata=user_metadata,
                lora_config=None,
                base_only=True,
            )
            with holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                return await wire.submit(client, "create_model", request, session_id=session_id)

        future = await wire_state.negotiate(v1, v2)
        return await _APIFuture(
            _CreateModelResponse,
            holder,
            future,
            request_start_time=start,
            request_type=request_type,
            queue_state_observer=QueueStateLogger(base_model, "Base model creation"),
        ).result_async()

    response = holder.run_coroutine_threadsafe(_create()).result()
    model_id = response.model_id
    logger.info("Created base-only model %s (reference)", model_id)
    # Base-only reference models are not run-scoped (model_id is a base id), so
    # they have no run_name; the owning session lives on the service client.
    training_client = FiretitanTrainingClient(
        holder=holder,
        model_seq_id=model_seq_id,
        model_id=model_id,
        lora_rank=0,
        comms=response.comms,
        r3_store_id=response.r3_store_id,
        routing_matrix_format=response.routing_matrix_format,
        supports_router_replay=getattr(response, "supports_router_replay", None),
        supports_target_logprob_support=getattr(response, "supports_target_logprob_support", None),
        supports_reinforce=getattr(response, "supports_reinforce", None),
        supports_score_centering=getattr(response, "supports_score_centering", None),
        supports_custom_loss_graph=getattr(response, "supports_custom_loss_graph", None),
        supports_mc_score_centering=getattr(response, "supports_mc_score_centering", None),
        supports_topk_score_centering=getattr(response, "supports_topk_score_centering", None),
        supports_policy_importance_sampling=getattr(response, "supports_policy_importance_sampling", None),
        supports_policy_diagnostics=getattr(response, "supports_policy_diagnostics", None),
        supports_rollout_tokens_references=getattr(response, "supports_rollout_tokens_references", None),
    )
    training_client._wire_state = wire_state
    return training_client


def _fireworks_api_key(api_key: str | None) -> str | None:
    if api_key is not None:
        return api_key
    return os.environ.get("FIREWORKS_API_KEY")


def _fireworks_base_url(base_url: str | None) -> str:
    return base_url or os.environ.get("FIREWORKS_BASE_URL") or DEFAULT_FIREWORKS_API_URL


def _fireworks_api_root_url(base_url: str | None) -> str:
    root = _fireworks_base_url(base_url).rstrip("/")
    for suffix in ("/training/v1/serverless", "/training/v1"):
        if root.endswith(suffix):
            root = root[: -len(suffix)]
            break
    return root or DEFAULT_FIREWORKS_API_URL


# -- Cross-job checkpoint references ------------------------------------------

CROSS_JOB_CHECKPOINT_REF_PREFIX = "cross_job://"
_CHECKPOINT_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_CHECKPOINT_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_CHECKPOINT_RUN_ID_RE = re.compile(r"^run-[0-9a-f]{32}$")


def _validate_logical_checkpoint_path(checkpoint_path: str) -> str:
    normalized_path = checkpoint_path.strip()
    if not normalized_path:
        raise ValueError("checkpoint path cannot be empty")
    if "\x00" in normalized_path or "\\" in normalized_path:
        raise ValueError("checkpoint path contains invalid characters")
    for segment in normalized_path.split("/"):
        if segment in ("", ".", ".."):
            raise ValueError("checkpoint path contains empty or traversal segments")
        if not _CHECKPOINT_DNS_LABEL_RE.fullmatch(segment):
            raise ValueError(f"checkpoint path segment {segment!r} is not a valid DNS label")
    return normalized_path


def _validate_checkpoint_ref(checkpoint_ref: str) -> str:
    normalized_ref = checkpoint_ref.strip()
    if normalized_ref.startswith(CROSS_JOB_CHECKPOINT_REF_PREFIX):
        payload = normalized_ref[len(CROSS_JOB_CHECKPOINT_REF_PREFIX) :]
        source_job_id, separator, checkpoint_name = payload.partition("/")
        if not separator or not source_job_id or not checkpoint_name:
            raise ValueError(
                "Invalid cross-job checkpoint ref format. "
                f"Expected '{CROSS_JOB_CHECKPOINT_REF_PREFIX}<source_job_id>/<checkpoint_name>'"
            )
        normalized_source_job_id = _validate_logical_checkpoint_path(source_job_id)
        if "/" in normalized_source_job_id:
            raise ValueError("source_job_id must be a single DNS label")
        normalized_checkpoint_name = _validate_logical_checkpoint_path(checkpoint_name)
        if "/" in normalized_checkpoint_name:
            raise ValueError("cross-job checkpoint name must be a single DNS label")
        return f"{CROSS_JOB_CHECKPOINT_REF_PREFIX}{normalized_source_job_id}/{normalized_checkpoint_name}"
    if normalized_ref.startswith("/") or _CHECKPOINT_URI_RE.match(normalized_ref):
        raise ValueError("checkpoint path must be a logical name or opaque cross_job:// reference")
    normalized_path = _validate_logical_checkpoint_path(normalized_ref)
    segments = normalized_path.split("/")
    if len(segments) == 1:
        return normalized_path
    if len(segments) >= 3 and _CHECKPOINT_RUN_ID_RE.fullmatch(segments[1]):
        return normalized_path
    raise ValueError(
        "checkpoint path must be a bare logical name, '<account>/<run>/<checkpoint>', or opaque cross_job:// reference"
    )


def _validate_adapter_model_resource(adapter_path: str) -> str:
    normalized_path = adapter_path.strip()
    parts = normalized_path.split("/")
    if len(parts) != 4 or parts[0] != "accounts" or not parts[1] or parts[2] != "models" or not parts[3]:
        raise ValueError("adapter_path must be a Fireworks PEFT model resource: accounts/<account>/models/<model>")
    return normalized_path


def make_cross_job_checkpoint_ref(*, source_job_id: str, checkpoint_name: str) -> str:
    """Build an opaque checkpoint reference for cross-job resume."""
    checkpoint_ref = f"{CROSS_JOB_CHECKPOINT_REF_PREFIX}{source_job_id}/{checkpoint_name}"
    return _validate_checkpoint_ref(checkpoint_ref)


# -- Session-scoped snapshot name qualification --------------------------------
#
# Ensures sampler snapshot GCS paths are unique per training session,
# keeping snapshot names distinct when deployment_id is reused.
# By suffixing every sampler snapshot name with a unique session_id,
# the GCS paths are guaranteed to be unique by construction.


def generate_session_id() -> str:
    """Generate a unique 8-char hex session identifier.

    Called once per training session (including on resume) to produce
    a fresh identifier that namespaces sampler snapshot paths.
    """
    return uuid.uuid4().hex[:8]


def qualify_snapshot_name(session_id: str, name: str) -> str:
    """Suffix a snapshot name with *session_id* for uniqueness across sessions.

    Uses ``-`` so the session suffix remains part of the snapshot basename
    when paths are resolved.

    Args:
        session_id: Unique per-session identifier (from
            :func:`generate_session_id`).
        name: Original snapshot name (e.g. ``"step-0-base"``,
            ``"step-4"``).

    Returns:
        Qualified name, e.g. ``"step-0-base-a1b2c3d4"``.
    """
    return f"{name}-{session_id}"


def _tensor_value_count(tensor: types.TensorData) -> int:
    if isinstance(tensor, types.TensorData):
        # Count stored values, including CSR values, without exporting a list
        # or densifying the tensor. The owned runtime controls this buffer.
        return int(tensor._numpy.size)
    if getattr(tensor, "sparse_crow_indices", None) is not None:
        return len(tensor.data)
    return int(tensor.to_numpy().size)


def _count_response_tokens(data: list[types.Datum]) -> float:
    """Count response tokens in a cross-entropy batch.

    Prefer non-zero ``weights`` when present, since those mark exactly which
    shifted target positions contribute to the loss. Fall back to the length of
    ``target_tokens`` if no weights were supplied.
    """
    total = 0.0
    for datum in data:
        loss_fn_inputs = datum.loss_fn_inputs
        weights = loss_fn_inputs.get("weights")
        if weights is not None:
            if getattr(weights, "sparse_crow_indices", None) is not None:
                total += float(sum(1 for value in weights.data if value != 0))
            else:
                total += float(np.count_nonzero(weights.to_numpy()))
            continue

        target_tokens = loss_fn_inputs.get("target_tokens")
        if target_tokens is not None:
            total += float(_tensor_value_count(target_tokens))

    return total


def _add_cross_entropy_response_tokens(
    output: types.ForwardBackwardOutput,
    *,
    data: list[types.Datum],
) -> types.ForwardBackwardOutput:
    if "response_tokens" in output.metrics:
        return output

    output.metrics["response_tokens"] = _count_response_tokens(data)
    return output


def _dump_tinker_model(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(exclude_unset=True, mode="json")
    if hasattr(obj, "dict"):
        return obj.dict(exclude_unset=True)
    if is_dataclass(obj) and not isinstance(obj, type):
        return {field.name: _dump_tinker_model(getattr(obj, field.name)) for field in fields(obj)}
    if isinstance(obj, dict):
        return {key: _dump_tinker_model(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_dump_tinker_model(value) for value in obj]
    return obj


def _serialize_input_for_extra_body(fb_input: Any) -> dict:
    """Convert mixed dataclass/model input into the existing JSON wire shape."""
    return _training_model_dump(
        to_pydantic_input(fb_input),
        mode="json",
        exclude_none=True,
    )


def _text_token_count(datum: types.Datum) -> int:
    raw_datum = _dump_tinker_model(datum)
    model_input = raw_datum.get("model_input", {})
    return sum(
        len(chunk.get("tokens", []))
        for chunk in model_input.get("chunks", [])
        if chunk.get("type", "encoded_text") == "encoded_text"
    )


def _parallel_chunk_send_concurrency() -> int:
    raw_value = os.environ.get(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV)
    if raw_value is None or raw_value.strip() == "":
        return DEFAULT_PARALLEL_CHUNK_SEND_CONCURRENCY
    try:
        concurrency = int(raw_value)
    except ValueError as err:
        raise ValueError(
            f"{PARALLEL_CHUNK_SEND_CONCURRENCY_ENV} must be a positive integer; got {raw_value!r}"
        ) from err
    if concurrency < 1:
        raise ValueError(f"{PARALLEL_CHUNK_SEND_CONCURRENCY_ENV} must be a positive integer; got {raw_value!r}")
    return concurrency


def _pool_embedding_tensor(
    embedding,
    datum: types.Datum,
    pooling: Literal["mean", "last"],
):
    if embedding.ndim <= 1:
        return embedding
    token_count = _text_token_count(datum)
    if token_count <= 0:
        raise ValueError("Cannot pool embedding from an empty text sequence")
    token_embeddings = embedding[:token_count]
    if pooling == "mean":
        return token_embeddings.mean(dim=0)
    if pooling == "last":
        return token_embeddings[-1]
    raise ValueError(f"Unsupported pooling={pooling!r}; expected 'mean' or 'last'")


def _check_cos_similarity_matrix_single_chunk(
    chunks: list,
    *,
    output: str,
) -> None:
    """Guard ``cos_similarity_matrix`` against silent batch-splitting.

    The trainer builds ``S = Z @ Z.T`` over the per-HTTP-request batch
    (``B_local``), so if the SDK split ``data`` across multiple chunks each
    chunk would only see its own datums and every cross-chunk similarity
    would be dropped — a client ``loss_fn`` that stacks the returned rows
    into a single ``[N, N]`` matrix would then be wrong without any error.

    This function is called with the *natural* chunking the SDK would
    otherwise produce (``MAX_CHUNK_LEN = 1024`` and
    ``MAX_CHUNK_BYTES_COUNT = 5_000_000``). If that produces more than one
    chunk, we raise with a clear remediation hint instead of issuing
    multiple sub-batch similarity matrices.

    Stateless on purpose: takes the already-computed chunk list so it can
    be unit-tested without standing up a real ``FiretitanTrainingClient``.
    """
    if len(chunks) > 1:
        sizes = [len(c) for c in chunks]
        raise ValueError(
            f"output={output!r} requires the entire batch to fit in a single "
            f"HTTP request because the trainer computes the similarity matrix "
            f"S = Z @ Z.T over the per-request batch — splitting across "
            f"chunks would silently drop every cross-chunk pair. "
            f"len(data)={sum(sizes)} would otherwise be split into "
            f"{len(chunks)} chunks of sizes {sizes} "
            f"(SDK caps: MAX_CHUNK_LEN=1024, MAX_CHUNK_BYTES_COUNT=5_000_000). "
            f"Options: (a) reduce len(data) so it fits in one chunk; "
            f"(b) switch to output='contrastive_loss' (server-side InfoNCE, "
            f"no client-side matrix assembly); or (c) switch to "
            f"output='embedding' (per-datum and therefore chunk-safe)."
        )


# -- SaveSamplerResult ---------------------------------------------------------


@dataclass
class SaveSamplerResult:
    """Result of :meth:`FiretitanTrainingClient.save_weights_for_sampler_ext`.

    Attributes:
        path: The public sampler identity returned by the trainer.  This is the
            value to pass to ``create_sampling_client(model_path=...)``.
        snapshot_name: The actual file snapshot name (with session_id suffix).
    """

    path: str
    snapshot_name: str


# -- FiretitanTrainingClient ---------------------------------------------------


def _routing_matrices_wire_bytes(model_input: types.ModelInput) -> int:
    """Count the compact JSON wire representation of shared-storage R3 references."""
    references = getattr(model_input, "routing_references", None)
    if references is None:
        return 0
    return len(
        json.dumps(
            {"routing_matrix_format": "parquet_v1", "routing_references": references}, separators=(",", ":")
        ).encode()
    )


def _sampling_references_wire_bytes(model_input: types.ModelInput) -> int:
    return sum(
        len(json.dumps({field: references}, separators=(",", ":")).encode())
        for field in (
            "top_sampling_references",
            "sampling_mask_references",
            "sample_extra_references",
            "rollout_tokens_references",
        )
        if (references := getattr(model_input, field, None)) is not None
    )


def _target_logprob_support(loss_fn_config: dict[str, float | str | bool] | None) -> str:
    config = loss_fn_config or {}
    for old_key in ("replay", "logprob_normalization", "importance_sampling"):
        if old_key in config:
            raise ValueError(
                f"loss_fn_config.{old_key} is unsupported; use loss_fn_config.target_logprob_support "
                "with 'full_vocabulary', 'sampling_support' or 'candidates'"
            )
    support = config.get("target_logprob_support", "full_vocabulary")
    if not isinstance(support, str) or support not in ("full_vocabulary", "sampling_support", "candidates"):
        raise ValueError(
            "loss_fn_config.target_logprob_support must be 'full_vocabulary', 'sampling_support' or 'candidates'"
        )
    return support


def _score_centering_estimator(config: dict[str, float | str | bool]) -> str | None:
    enabled = config.get("score_centering", False)
    if not isinstance(enabled, bool):
        raise ValueError("score_centering must be a boolean")
    if not enabled:
        if "score_centering_estimator" in config:
            raise ValueError("score_centering_estimator requires score_centering=True")
        if config.get("sampler_kl_coeff", 0):
            raise ValueError("sampler_kl_coeff requires score_centering=True")
        return None
    estimator = config.get("score_centering_estimator", "extra_sampling")
    if estimator == "extra_sampling":
        if "tail_mass_epsilon" in config:
            raise ValueError("tail_mass_epsilon applies only to the top_sampling estimator")
        return "extra_sampling"
    if estimator == "top_sampling":
        return "top_sampling"
    raise ValueError("score_centering_estimator must be 'top_sampling' or 'extra_sampling'")


def _validate_score_centering_references(data: list[types.Datum], estimator: str | None) -> None:
    for index, datum in enumerate(data):
        top = getattr(datum.model_input, "top_sampling_references", None) is not None
        extra = getattr(datum.model_input, "sample_extra_references", None) is not None
        if top and extra:
            raise ValueError(f"Datum {index}: top sampling and extra sampling SC candidates are mutually exclusive")
        if top and estimator != "top_sampling":
            raise ValueError(
                f"Datum {index}: top_sampling_references require score_centering_estimator='top_sampling'"
            )
        if extra and estimator != "extra_sampling":
            raise ValueError(f"Datum {index}: sample_extra_references require extra sampling score centering")
        if estimator == "extra_sampling" and not extra:
            raise ValueError(
                f"Datum {index}: extra sampling SC requires sample_extra_references; "
                "request sample_extra_tokens on a trainer-bound sampler"
            )
        if estimator == "top_sampling" and not top:
            raise ValueError(
                f"Datum {index}: top sampling SC requires top_sampling_references; "
                "request top_sampling_logprobs on a trainer-bound sampler"
            )


class _InflightVersionConflict(RuntimeError):
    """The serving run already published a newer inflight weight version."""

    def __init__(self, current_weight_version: int, message: str) -> None:
        super().__init__(message)
        self.current_weight_version = current_weight_version


class FiretitanTrainingClient(TrainingClient):
    """TrainingClient with firetitan-specific extensions.

    Adds:
      - save_weights_for_sampler_ext(): checkpoint_type support + session_id suffixing
      - list_checkpoints(): DCP checkpoint listing from the trainer
      - Checkpoint name reuse detection (warns on duplicate names within a session)
      - Session-scoped snapshot names that remain distinct across clients
      - run_id / run_name: the CP serverless training run this model is
        (``run-<hex>`` / ``accounts/<a>/trainingRuns/<run_id>``), parsed from
        ``model_id``; what run-based routing and checkpoints key on. None for
        non-run-scoped models. The owning *session* lives on the service client.

    A unique ``session_id`` is generated on creation.  All sampler snapshot
    names are automatically suffixed with it in
    :meth:`save_weights_for_sampler_ext`, ensuring GCS paths never collide
    across training sessions that share the same ``deployment_id``.

    Overrides:
      - optim_step(): adds ``grad_accumulation_normalization`` parameter
      - forward_backward(): backfills ``response_tokens`` for ``cross_entropy``
      - save_state(): supports blocking waits and rejects unsupported overwrite
      - load_state()/load_state_with_optimizer(): reject unsupported cross-account tokens
      - get_tokenizer(): loads from the managed tokenizer_model name, no get_info RPC


    The async/sync surface is otherwise complete by inheritance: the base
    ``forward_async`` / ``forward_backward_async`` / ``save_state_async``
    wrappers call our overridden sync methods, so they pick up wrapper
    behavior unchanged. Other core methods use the owned TrainingClient runtime.
    """

    # Defaults also cover clients restored before replay binding was introduced.
    _replay_recipient: str | None = None
    _resolve_replay_run: Callable[[str], str | None] | None = None

    @property
    def replay_recipient(self) -> str | None:
        if self._resolve_replay_run is not None:
            raise TrainingError("Protected replay requires a resolved recipient run name")
        return self._replay_recipient

    def _ensure_replay_recipient(self) -> None:
        """Retry a missed account lookup before reserving a save or publishing any weights."""
        resolve = self._resolve_replay_run
        if resolve is not None:
            recipient = resolve(self.model_id)
            if not recipient:
                raise TrainingError(
                    "Cannot resolve the recipient run name for protected replay. Retry sampler binding."
                )
            self.run_name = self._replay_recipient = recipient
            self._resolve_replay_run = None

    def __init__(
        self,
        holder,
        model_seq_id: int,
        model_id,
        *,
        lora_rank: int = 0,
        first_sampler_checkpoint_type: SamplerCheckpointType = "base",
        run_name: str | None = None,
        resolve_run_name: Callable[[str], str | None] | None = None,
        comms: Comms = "v1",
        r3_store_id: str | None = None,
        routing_matrix_format: RoutingMatrixFormat | None = None,
        supports_router_replay: bool | None = None,
        supports_target_logprob_support: bool | None = None,
        supports_reinforce: bool | None = None,
        supports_score_centering: bool | None = None,
        supports_custom_loss_graph: bool | None = None,
        supports_mc_score_centering: bool | None = None,
        supports_topk_score_centering: bool | None = None,
        supports_policy_importance_sampling: bool | None = None,
        supports_policy_diagnostics: bool | None = None,
        supports_rollout_tokens_references: bool | None = None,
        supports_rdma_weight_sync: bool = False,
        rdma_weight_sync_enabled: bool | None = None,
    ):
        if comms not in ("v1", "v2"):
            raise ValueError("comms must be 'v1' or 'v2'")
        self._comms = comms
        self.routing_matrix_format = "parquet_v1" if routing_matrix_format == "parquet_v1" else None
        self.r3_store_id = r3_store_id if self.routing_matrix_format == "parquet_v1" else None
        try:
            protected = parse_protected_store(self.r3_store_id)
        except ValueError as error:
            raise TrainingError("Invalid protected replay store advertised by trainer") from error
        if protected:
            scope, physical = protected
            if scope is None:
                raise TrainingError("Invalid protected replay store advertised by trainer")
            if scope == "pooled" and not run_name:
                if resolve_run_name is None or _run_id_from_model_id(model_id) is None:
                    raise TrainingError("Protected pooled replay requires the full recipient run name")
                # The trainer has already created this run. Keep the handle, but
                # never negotiate an unprotected store while the name is unknown.
                self._resolve_replay_run = resolve_run_name
            self.r3_store_id = physical
            self._replay_recipient = run_name if scope == "pooled" else "dedicated"
        # Trainer-authoritative: True/False when the trainer advertised whether
        # its loaded base model has MoE layers Router Replay can replay; None
        # when the trainer predates the field. Unlike routing_matrix_format
        # (the R3 wire format, advertised for dense models too), this is the
        # on/off signal. Lets callers decide R3 without GET-ing the base model,
        # which a private early-access model rejects with 403.
        self.supports_router_replay = supports_router_replay if isinstance(supports_router_replay, bool) else None
        self.supports_target_logprob_support = supports_target_logprob_support is True
        self.supports_reinforce = supports_reinforce is True
        self.supports_score_centering = supports_score_centering is True
        self.supports_custom_loss_graph = supports_custom_loss_graph
        self.supports_mc_score_centering = supports_mc_score_centering is True
        self.supports_topk_score_centering = supports_topk_score_centering is True
        self.supports_policy_importance_sampling = supports_policy_importance_sampling is True
        self.supports_policy_diagnostics = supports_policy_diagnostics is True
        # The separate rollout-token file has no encrypted writer or reader yet.
        self.supports_rollout_tokens_references = supports_rollout_tokens_references is True and not protected
        self._trainer_supports_rdma_weight_sync = supports_rdma_weight_sync is True
        self._trainer_rdma_weight_sync_enabled = rdma_weight_sync_enabled
        super().__init__(holder=holder, model_seq_id=model_seq_id, model_id=model_id)
        self._http_admissions: dict[int, asyncio.Task[Any]] = {}
        self._unload_future: AwaitableConcurrentFuture[types.UnloadModelResponse] | None = None
        self._http_admission_slots: asyncio.Semaphore | None = None
        # Full CP resource name of the serverless training run this model is, i.e.
        # accounts/<a>/trainingRuns/<run_id>. ``run_id`` is exposed as a property
        # derived from ``model_id`` ("{run_id}:train:{seq}"). Both are None for
        # non-serverless / non-run-scoped models (managed, dedicated, base-only).
        # The owning *session* lives on the FiretitanServiceClient, not here — one
        # session holds many runs (1:N). Distinct from ``self.session_id`` below,
        # a local id used only to disambiguate sampler snapshot names.
        self.run_name: str | None = run_name
        # Track checkpoint names to detect reuse within a session.
        # Sampler and state names are tracked separately because the same name
        # (e.g., "step-4") is intentionally used for both — they are different
        # storage types.
        self._saved_sampler_names: set[str] = set()
        self._saved_state_names: set[str] = set()
        self._sampler_backend: Any | None = None
        self._tokenizer_model: str | None = None
        self._tokenizer_base_model: str | None = None
        self._lora_rank = lora_rank
        self._sampler_checkpoint_saved = False
        self._first_sampler_checkpoint_type = self._normalize_sampler_checkpoint_type(first_sampler_checkpoint_type)

        # Unique session identifier — appended to all sampler snapshot names
        # so that GCS paths are unique even when the deployment_id is reused.
        self.session_id: str = generate_session_id()
        logger.info("FiretitanTrainingClient session_id: %s", self.session_id)
        # Inflight sampling bookkeeping: monotonic per-run weight versions
        # and the publish serialization lock.
        self._inflight_weight_version = 0
        self._inflight_version_lock = threading.Lock()
        self._inflight_async_lock: asyncio.Lock | None = None

    def unload_model(self) -> APIFuture[types.UnloadModelResponse]:
        """Unload after accepted operations finish, returning a completion future.

        Full-parameter unload also clears the model's request sequence. New
        training work is rejected once unloading starts. If unloading fails,
        this method can retry cleanup; training stays closed because the
        server may already have accepted the first unload.
        """
        model_id = self._guaranteed_model_id()
        if self._operation_context.get():
            raise RuntimeError("Cannot unload from within an active training operation")

        async def unload() -> types.UnloadModelResponse:
            while True:
                with self._request_id_lock:
                    pending = tuple(self._pending_operations)
                if not pending:
                    break
                await asyncio.gather(
                    *(asyncio.shield(asyncio.wrap_future(marker)) for marker in pending),
                    return_exceptions=True,
                )
            start = time.time()

            async def v1():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await client.models.unload(request=types.UnloadModelRequest(model_id=model_id))

            future = await self._submit_on_wire(v1, "unload_model", wire_pb.UnloadModelRequest)
            response = await _APIFuture(
                types.UnloadModelResponse,
                self.holder,
                future,
                request_start_time=start,
                request_type="Unload model",
            ).result_async()
            # Unloading can clear the server's session registry (the last model
            # of a session), so drop the local dedup keys too.
            self.holder._clear_custom_losses()
            return response

        with self._request_id_lock:
            if self._unload_future is not None:
                pending = self._unload_future.future()
                if not pending.done() or (not pending.cancelled() and pending.exception() is None):
                    return self._unload_future
            self._unloading = True
            self._unload_future = self.holder.run_coroutine_threadsafe(unload())
            return self._unload_future

    @property
    def run_id(self) -> str | None:
        """The CP serverless training run id (``run-<hex>``) this model is, parsed
        from ``model_id`` (``{run_id}:train:{seq}``). None for non-run-scoped
        models (managed / dedicated / base-only)."""
        return _run_id_from_model_id(getattr(self, "model_id", None))

    def _attach_sampler_backend(self, backend: Any) -> "FiretitanTrainingClient":
        """Attach SDK-owned sampler backend state to this training client."""
        self._sampler_backend = backend
        self._refresh_weight_sync_backend()
        return self

    def _refresh_weight_sync_backend(self) -> Any:
        """Recheck the existing status response, retaining the RDMA session binding."""
        from fireworks.training.sdk._rdma import _RdmaSamplerBackend
        from fireworks.training.sdk.managed import _TinkerSamplerBackend

        backend = self._require_sampler_backend()
        sampler = backend.sampler if isinstance(backend, _RdmaSamplerBackend) else backend
        self._rdma_weight_sync_available = False
        trainer_support = self._trainer_supports_rdma_weight_sync
        trainer_enabled = self._trainer_rdma_weight_sync_enabled
        required = trainer_enabled is True or trainer_support or isinstance(backend, _RdmaSamplerBackend)
        if not isinstance(sampler, _TinkerSamplerBackend):
            if required:
                raise RuntimeError("RDMA weight sync is enabled but the sampler backend does not support RDMA")
            return sampler
        eligible = (
            sampler.allow_rdma
            and self.run_name is None
            and self._resolve_replay_run is None
            and not sampler.cmek_resource
        )
        if not eligible and not required:
            # Legacy LoRA/session deployments need not expose base-model hotload
            # status. The rollout enforces its flag at FILE publication as well.
            return sampler
        state = sampler.deploy_mgr.hotload_check_status(sampler.deployment_id, sampler.base_model)
        replicas = state.get("replicas", [])
        receiver_support = [replica.get("supports_rdma_weight_sync") is True for replica in replicas]
        receiver_lora_support = [replica.get("supports_rdma_lora_weight_sync") is True for replica in replicas]
        receiver_enabled = [replica.get("rdma_weight_sync_enabled") for replica in replicas]
        required = required or any(receiver_support) or any(flag is True for flag in receiver_enabled)
        if not required:
            # Both sides disabled, or legacy FILE runtimes with no RDMA advertisement.
            return sampler
        if (
            trainer_enabled is False
            or not trainer_support
            or not receiver_support
            or not all(receiver_support)
            or (self._lora_rank != 0 and not all(receiver_lora_support))
            or any(flag is False for flag in receiver_enabled)
        ):
            raise RuntimeError(
                "RDMA weight sync is enabled but trainer and rollout replicas do not all support it; "
                "check both RDMA flags and startup checks. FILE fallback is not allowed."
            )
        if not eligible or "replica_distribution" in state:
            raise RuntimeError(
                "RDMA weight sync is enabled but this configuration cannot use RDMA; FILE fallback is not allowed"
            )
        if not isinstance(backend, _RdmaSamplerBackend):
            backend = self._sampler_backend = _RdmaSamplerBackend(sampler)
        self._rdma_weight_sync_available = True
        return backend

    @property
    def supports_rdma_weight_sync(self) -> bool:
        """Last negotiated result; weight_sync refreshes support before each publication."""
        return getattr(self, "_rdma_weight_sync_available", False)

    def _require_sampler_backend(self) -> Any:
        if self._sampler_backend is None:
            raise NotImplementedError(
                "FiretitanTrainingClient sampling requires SDK-managed sampler state. "
                "Create the client through the FireTitan SDK Tinker compatibility path."
            )
        return self._sampler_backend

    def _warn_if_name_reused(self, name: str, names_set: set[str], kind: str) -> None:
        """Log a warning if a checkpoint name has already been used."""
        if name in names_set:
            logger.warning(
                "%s checkpoint name '%s' already used in this session — overwriting",
                kind,
                name,
            )

    @staticmethod
    def _normalize_sampler_checkpoint_type(checkpoint_type: str | None) -> SamplerCheckpointType | None:
        return normalize_checkpoint_type(checkpoint_type)

    def _next_sampler_checkpoint_type(self, checkpoint_type: str | None = None) -> SamplerCheckpointType:
        return resolve_next_checkpoint_type(
            lora_rank=self._lora_rank,
            base_saved=self._sampler_checkpoint_saved,
            first_checkpoint_type=self._first_sampler_checkpoint_type or "base",
            explicit=checkpoint_type,
        )

    @property
    def comms(self) -> Comms:
        """Communication version negotiated with this model's trainer."""
        return getattr(self, "_comms", "v1")

    def _comms_request_body(self) -> dict[str, str]:
        return {"comms": "v2"} if self.comms == "v2" else {}

    def _chunked_requests(self, data: list[types.Datum]) -> list[tuple[int, list[types.Datum]]]:
        # Reserve one contiguous range even when callers prepare groups on different threads.
        chunks = list(self._chunked_requests_generator(data))
        with self._request_id_lock:
            first = self._request_id_counter
            self._request_id_counter += len(chunks)
        return list(zip(range(first, first + len(chunks)), chunks))

    @asynccontextmanager
    async def _take_turn(self, min_turn: int, max_turn: int | None = None) -> AsyncGenerator[None, None]:
        """Other operations retain their ordered boundary after parallel F/B uploads."""
        async with super()._take_turn(min_turn, max_turn):
            pending = {rid: task for rid, task in self._http_admissions.items() if rid < min_turn}
            if pending:
                joined = asyncio.gather(*pending.values(), return_exceptions=True)
                try:
                    results = await asyncio.shield(joined)
                except asyncio.CancelledError:
                    await asyncio.shield(joined)
                    raise
                for result in results:
                    if isinstance(result, BaseException):
                        # Keep failed admissions: no later mutation may skip a failed sequence.
                        raise result
                for rid in pending:
                    self._http_admissions.pop(rid, None)
            yield

    async def _submit_parallel_backward(
        self, request_id: int, turn_min: int, turn_max: int | None, send: Callable[..., Any], chunk: list[types.Datum]
    ) -> Any:
        """Retire admission order before ACK, with a client-wide upload limit."""
        if self._http_admission_slots is None:
            self._http_admission_slots = asyncio.Semaphore(_parallel_chunk_send_concurrency())
        slots = self._http_admission_slots
        async with super()._take_turn(turn_min, turn_max):
            await slots.acquire()
            try:
                self._raise_if_sequence_failed()
            except BaseException:
                slots.release()
                raise
            task = asyncio.create_task(self.holder.execute_with_retries(send, request_id, chunk))
            self._http_admissions[request_id] = task

            def completed(upload: asyncio.Task[Any]) -> None:
                if upload.cancelled():
                    self._fail_sequence(asyncio.CancelledError())
                elif (error := upload.exception()) is not None:
                    self._fail_sequence(error)
                slots.release()

            task.add_done_callback(completed)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # An in-flight HTTP request can already own remote work. Join its ACK before unwinding.
            await asyncio.shield(task)
            raise

    def _parallel_chunks_enabled(self) -> bool:
        holder = getattr(self, "holder", None)
        client_config = getattr(holder, "_client_config", None)
        return bool(getattr(client_config, "parallel_fwdbwd_chunks", False))

    def _can_run_firetitan_chunked_requests(self) -> bool:
        if "_chunked_requests" in self.__dict__:
            return True
        holder = getattr(self, "holder", None)
        return holder is not None and hasattr(holder, "estimate_bytes_count_in_model_input")

    def _estimate_bytes_count(self, datum: types.Datum) -> int:
        """Preserve the size estimate without materializing tensor value lists."""
        return (
            self.holder.estimate_bytes_count_in_model_input(datum.model_input)
            + sum(_tensor_value_count(value) * 10 for value in datum.loss_fn_inputs.values())
            + _routing_matrices_wire_bytes(datum.model_input)
            + _sampling_references_wire_bytes(datum.model_input)
        )

    async def _run_chunked_requests(
        self,
        requests: list[tuple[int, list[types.Datum]]],
        send_chunk: Callable[..., Any],
        *,
        request_type: str,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        if not requests:
            raise ValueError("No data provided")

        tasks: list[asyncio.Task[Any]] = []
        try:
            parallel = self._parallel_chunks_enabled()
            min_rid = requests[0][0]
            max_rid = requests[-1][0] if parallel else None
            start_time = time.time()

            async def _submit_chunk(
                request_id: int,
                chunk: list[types.Datum],
            ) -> APIFuture[types.ForwardBackwardOutput]:
                try:
                    turn_min = min_rid if parallel else request_id
                    turn_max = max_rid if parallel else None
                    if parallel and request_type == "ForwardBackward":
                        untyped_future = await self._submit_parallel_backward(
                            request_id, turn_min, turn_max, send_chunk, chunk
                        )
                    else:
                        async with self._take_turn(turn_min, turn_max):
                            untyped_future = await self.holder.execute_with_retries(send_chunk, request_id, chunk)
                    future_type = CommsV2APIFuture if self.comms == "v2" else _APIFuture
                    return future_type(
                        types.ForwardBackwardOutput,
                        self.holder,
                        untyped_future,
                        request_start_time=start_time,
                        request_type=request_type,
                        queue_state_observer=self._queue_state_logger,
                    )
                except BaseException as error:
                    self._fail_sequence(error)
                    raise

            async def _submit_limited(
                semaphore: asyncio.Semaphore,
                request_id: int,
                chunk: list[types.Datum],
            ) -> APIFuture[types.ForwardBackwardOutput]:
                async with semaphore:
                    return await _submit_chunk(request_id, chunk)

            if parallel and request_type == "ForwardBackward":
                # Start the leading sequence first on both wire versions. Shared slots
                # bound uploads across logical calls; a slow ACK does not hold the next turn.
                tasks = [asyncio.create_task(_submit_chunk(request_id, chunk)) for request_id, chunk in requests]
                joined = asyncio.gather(*tasks, return_exceptions=True)
                try:
                    results = await asyncio.shield(joined)
                except asyncio.CancelledError:
                    await asyncio.shield(joined)
                    raise
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                futures = list(results)
            elif parallel and len(requests) > 1:
                concurrency = _parallel_chunk_send_concurrency()
                if concurrency == 1:
                    futures = []
                    for request_id, chunk in requests:
                        futures.append(await _submit_chunk(request_id, chunk))
                elif self.comms != "v2":
                    # Preserve the existing parallel submission order by default.
                    rest_semaphore = asyncio.Semaphore(concurrency - 1)
                    tasks = [
                        asyncio.create_task(_submit_limited(rest_semaphore, request_id, chunk))
                        for request_id, chunk in requests[1:]
                    ]
                    await asyncio.sleep(0)
                    first_request_id, first_chunk = requests[0]
                    first_future = await _submit_chunk(first_request_id, first_chunk)
                    rest_futures = list(await asyncio.gather(*tasks))
                    futures = [first_future] + rest_futures
                else:
                    semaphore = asyncio.Semaphore(concurrency)
                    # The trainer consumes sequence IDs in order. Start the first
                    # chunk before serializing later chunks so it can reach the
                    # trainer while the rest of this logical request is prepared.
                    for request_id, chunk in requests:
                        tasks.append(asyncio.create_task(_submit_limited(semaphore, request_id, chunk)))
                        # Conversion before the first await is synchronous.
                        # Let earlier requests continue toward the transport
                        # before preparing another chunk on this event loop.
                        await asyncio.sleep(0)
                    futures = list(await asyncio.gather(*tasks))
            else:
                tasks = [asyncio.create_task(_submit_chunk(request_id, chunk)) for request_id, chunk in requests]
                futures = list(await asyncio.gather(*tasks))

            return _CombinedAPIFuture(futures, combine_fwd_bwd_output_results, self.holder)
        except BaseException as error:
            self._fail_sequence(error)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def validate_loss_capabilities(
        self,
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None = None,
    ) -> None:
        """Raise ``ValueError`` if this trainer cannot run ``loss_fn`` with ``loss_fn_config``.

        ``forward_backward`` runs the same check; call this at startup to fail before collecting rollouts.
        """
        self._validate_loss_capabilities(loss_fn, loss_fn_config)

    def _validate_loss_capabilities(
        self,
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None,
    ) -> str | None:
        config = loss_fn_config or {}
        support = _target_logprob_support(loss_fn_config)
        if support == "sampling_support" and not getattr(self, "supports_target_logprob_support", False):
            raise ValueError(
                "Trainer does not advertise target_logprob_support='sampling_support'; "
                "upgrade the trainer or select target_logprob_support='full_vocabulary'"
            )
        if config.get("report_policy_diagnostics") is True and not getattr(self, "supports_policy_diagnostics", False):
            raise ValueError("Trainer does not advertise replay policy diagnostics; upgrade the trainer")
        if loss_fn != "reinforce" and ("score_centering" in config or "score_centering_estimator" in config):
            raise ValueError(
                f"loss_fn_config.score_centering requires loss_fn='reinforce', got {loss_fn!r}; score centering "
                "replaces the importance ratio, so other policy losses cannot use it"
            )
        for key in ("sampler_kl_coeff", "sampler_kl_estimator", "sampler_kl_mc_draws"):
            if loss_fn != "reinforce" and key in config:
                raise ValueError(f"{key} requires loss_fn='reinforce'")
        if loss_fn == "reinforce":
            if not getattr(self, "supports_reinforce", False):
                raise ValueError("Trainer does not advertise built-in REINFORCE; upgrade the trainer")
            estimator = _score_centering_estimator(config)
            if estimator == "extra_sampling" and not getattr(self, "supports_mc_score_centering", False):
                raise ValueError("Trainer does not advertise extra sampling score centering; upgrade the trainer")
            if estimator == "top_sampling" and not getattr(self, "supports_topk_score_centering", False):
                raise ValueError("Trainer does not advertise top sampling score centering; upgrade the trainer")
            return estimator
        if config.get("weighting") in ("tis", "mis") or config.get("anchor_logprob_source") == "current_detached":
            if not getattr(self, "supports_policy_importance_sampling", False):
                raise ValueError("Trainer does not advertise server policy TIS/MIS; upgrade the trainer")
        return None

    async def _send_single_forward_request(
        self,
        request_id: int,
        data: list[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None,
    ):
        async def v1():
            request = types.ForwardRequest(
                forward_input=types.ForwardBackwardInput(
                    data=data,
                    loss_fn=loss_fn,
                    loss_fn_config=loss_fn_config,
                ),
                model_id=self._guaranteed_model_id(),
                seq_id=request_id + 1,
            )
            with comms_context(self.comms), self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                kwargs = {"extra_body": self._comms_request_body()} if self.comms == "v2" else {}
                return await client.training.forward(request=request, max_retries=0, **kwargs)

        return await self._submit_on_wire(
            v1,
            "forward",
            lambda: wire_codec.encode_training_request(
                seq_id=request_id + 1, data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config
            ),
            max_retries=0,
        )

    def _check_wire_inputs(
        self,
        data: list[types.Datum],
        loss_fn: str,
        loss_fn_config: Mapping[str, Any] | None,
    ) -> None:
        """Reject inputs the trainer's wire cannot carry. Call before reserving a sequence ID: a reserved
        ID that is never sent fails every later call on this model. ``loss_fn`` is not checked here (the
        trainer knows which losses it serves); callers that reserve their own IDs pass it all the same."""
        wire_codec.check_rollout_wire_support(
            data,
            wire=self.wire,
            supports_rollout_tokens_references=getattr(self, "supports_rollout_tokens_references", False),
        )
        if self.wire == "v2":
            wire_codec.check_training_data(data)
            wire_codec.check_loss_fn_config(loss_fn_config)
        wire_codec.check_finite_inputs(data)

    @_admit_call
    def forward(
        self,
        data: list[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Compute a forward pass, using Fireworks' JSON path with parallel chunks."""
        support = _target_logprob_support(loss_fn_config)
        if support != "full_vocabulary":
            raise ValueError(f"target_logprob_support='{support}' requires forward_backward, not forward")
        estimator = self._validate_loss_capabilities(loss_fn, loss_fn_config)
        _validate_score_centering_references(data, estimator)
        holder = getattr(self, "holder", None)
        client_config = getattr(holder, "_client_config", None)
        if getattr(client_config, "fwd_via_fwdbwd", False) and getattr(
            client_config,
            "proto_write_fwdbwd",
            False,
        ):
            raise NotImplementedError(
                "This training client does not support Tinker's proto forward transport. Use the JSON forward path."
            )

        self._validate_replay_references(data)
        self._check_wire_inputs(data, loss_fn, loss_fn_config)

        requests = self._chunked_requests(data)

        async def _forward_async():
            combined_future = await self._run_chunked_requests(
                requests,
                lambda request_id, chunk: self._send_single_forward_request(
                    request_id,
                    chunk,
                    loss_fn,
                    loss_fn_config,
                ),
                request_type="Forward",
            )
            return await combined_future

        return self._submit_operation(_forward_async())

    async def _send_single_forward_backward_request(
        self,
        request_id: int,
        data: list[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None,
    ) -> Any:
        async def v1():
            request = types.ForwardBackwardRequest(
                forward_backward_input=types.ForwardBackwardInput(
                    data=data,
                    loss_fn=loss_fn,
                    loss_fn_config=loss_fn_config,
                ),
                model_id=self._guaranteed_model_id(),
                seq_id=request_id + 1,
            )
            with comms_context(self.comms), self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                kwargs = {"extra_body": self._comms_request_body()} if self.comms == "v2" else {}
                return await client.training.forward_backward(request=request, max_retries=0, **kwargs)

        return await self._submit_on_wire(
            v1,
            "forward_backward",
            lambda: wire_codec.encode_training_request(
                seq_id=request_id + 1, data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config
            ),
            max_retries=0,
        )

    @_admit_call
    def optim_step(
        self,
        optim_params: types.OptimParams | None = None,
        grad_accumulation_normalization: GradAccNormalization | str | None = None,
        emit_grad_norm_metrics: GradNormMetricsMode | bool | str | None = None,
        *,
        adam_params: types.OptimParams | None = None,
    ):
        """Update model parameters using AdamW or DiMuon.

        Extends the base ``optim_step`` with ``grad_accumulation_normalization``
        to normalize accumulated gradients before clipping and stepping, and
        with ``emit_grad_norm_metrics`` to opt in to trainer-side grad-norm
        telemetry.

        The default is ``None`` (no server-side normalization). Callers whose
        loss function returns a **raw sum** (e.g. RL/GRPO) should pass
        ``GradAccNormalization.NUM_LOSS_TOKENS`` so the server divides by
        total loss tokens.  Callers whose loss function already returns a
        per-token or per-sequence mean (e.g. SFT, DPO, ORPO) should leave
        this as ``None`` to avoid double-normalization.

        Args:
            optim_params: AdamParams or DimuonParams matching the model optimizer.
            adam_params: Legacy keyword alias; cannot be combined with optim_params.
            grad_accumulation_normalization: Server-side normalization mode.
                ``None``: no normalization (default, safe for pre-normalized losses).
                ``GradAccNormalization.NUM_LOSS_TOKENS``: per-token mean
                (use with raw-sum losses like GRPO).
                ``GradAccNormalization.NUM_SEQUENCES``: per-sequence mean.
                ``GradAccNormalization.NONE``: explicit no-op (same as ``None``).
            emit_grad_norm_metrics: Optional grad-norm telemetry mode.
                ``None``: use ``adam_params.emit_grad_norm_metrics`` if set;
                otherwise omit the field, which defaults to off on the trainer.
                ``False``/``GradNormMetricsMode.OFF``: explicitly off.
                ``True``/``GradNormMetricsMode.BASIC``: global/RMS metrics only.
                ``GradNormMetricsMode.DETAILED``: global/RMS plus bucket metrics.
        """
        adam_params = _resolve_optim_params(optim_params, adam_params)
        extra_body: dict = {}
        normalization_value = _grad_accumulation_normalization_value(grad_accumulation_normalization)
        if normalization_value is not None:
            extra_body["grad_accumulation_normalization"] = normalization_value
        grad_norm_metrics_value = _grad_norm_metrics_mode_value(emit_grad_norm_metrics)
        if grad_norm_metrics_value is not None:
            adam_params = adam_params.model_copy(update={"emit_grad_norm_metrics": grad_norm_metrics_value})
        # Before reserving: a NaN or infinity never reaches the trainer on either wire.
        wire_codec.check_finite_adam_params(adam_params)
        request_id = self._get_request_id()

        async def _optim_step_async():
            start = time.time()

            async def _send():
                async def v1():
                    request = types.OptimStepRequest(
                        adam_params=adam_params if isinstance(adam_params, types.AdamParams) else None,
                        optimizer_params=adam_params if isinstance(adam_params, types.DimuonParams) else None,
                        model_id=self._guaranteed_model_id(),
                        seq_id=request_id + 1,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.training.optim_step(
                            request=request,
                            extra_body=extra_body,
                            max_retries=0,
                        )

                return await self._submit_on_wire(
                    v1,
                    "optim_step",
                    lambda: wire_codec.encode_optim_step(
                        seq_id=request_id + 1,
                        optim_params=adam_params,
                        grad_accumulation_normalization=normalization_value,
                    ),
                    max_retries=0,
                )

            async with self._take_turn(request_id):
                future = await self.holder.execute_with_retries(_send)
            return await _APIFuture(
                types.OptimStepResponse,
                self.holder,
                future,
                request_start_time=start,
                request_type="OptimStep",
                queue_state_observer=self._queue_state_logger,
            )

        return self._submit_operation(_optim_step_async())

    async def optim_step_async(
        self,
        optim_params: types.OptimParams | None = None,
        grad_accumulation_normalization: GradAccNormalization | str | None = None,
        emit_grad_norm_metrics: GradNormMetricsMode | bool | str | None = None,
        *,
        adam_params: types.OptimParams | None = None,
    ) -> APIFuture[types.OptimStepResponse]:
        return self.optim_step(
            optim_params,
            adam_params=adam_params,
            grad_accumulation_normalization=grad_accumulation_normalization,
            emit_grad_norm_metrics=emit_grad_norm_metrics,
        )

    @_admit_call
    def forward_backward(
        self,
        data: list[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        estimator = self._validate_loss_capabilities(loss_fn, loss_fn_config)
        _validate_score_centering_references(data, estimator)
        holder = getattr(self, "holder", None)
        client_config = getattr(holder, "_client_config", None)
        proto_write = getattr(client_config, "proto_write_fwdbwd", False)
        proto_compress = getattr(client_config, "proto_compress_fwdbwd", False)
        if proto_write or proto_compress:
            raise NotImplementedError(
                "FiretitanTrainingClient does not support Tinker's proto forward_backward transport. "
                "Use the JSON forward_backward path."
            )
        self._validate_replay_references(data)
        self._check_wire_inputs(data, loss_fn, loss_fn_config)
        if self._can_run_firetitan_chunked_requests():
            requests = self._chunked_requests(data)

            async def _forward_backward_async():
                combined_future = await self._run_chunked_requests(
                    requests,
                    lambda request_id, chunk: self._send_single_forward_backward_request(
                        request_id,
                        chunk,
                        loss_fn,
                        loss_fn_config,
                    ),
                    request_type="ForwardBackward",
                )
                return await combined_future

            future = self._submit_operation(_forward_backward_async())
        else:
            future = super().forward_backward(data, loss_fn, loss_fn_config)
        if loss_fn != "cross_entropy":
            return future

        return _MappedAPIFuture(
            future,
            lambda output: _add_cross_entropy_response_tokens(output, data=data),
        )

    async def _send_single_forward_embedding_request(
        self,
        request_id: int,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ):
        fwd_input = types.ForwardBackwardInput(
            data=data,
            loss_fn="cross_entropy",
            loss_fn_config=None,
        )
        request = types.ForwardRequest(
            forward_input=fwd_input,
            model_id=self._guaranteed_model_id(),
            seq_id=request_id + 1,
        )

        async def v1():
            with comms_context(self.comms):
                # Normalize the request before merging endpoint-specific JSON fields.
                fwd_input_dict = _serialize_input_for_extra_body(fwd_input)
                fwd_input_dict["loss_fn_config"] = {"output": output, "pooling": pooling}
                extra_body = {**self._comms_request_body(), "forward_input": fwd_input_dict}
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await client.training.forward(
                        request=request,
                        extra_body=extra_body,
                        max_retries=0,
                    )

        return await self._trainer_wire().call_v1_only(v1, _EMBEDDING_OUTPUTS_UNSUPPORTED)

    async def _send_single_forward_backward_embedding_request(
        self,
        request_id: int,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ):
        fb_input = types.ForwardBackwardInput(
            data=data,
            loss_fn="cross_entropy",
            loss_fn_config=None,
        )
        request = types.ForwardBackwardRequest(
            forward_backward_input=fb_input,
            model_id=self._guaranteed_model_id(),
            seq_id=request_id + 1,
        )

        async def v1():
            with comms_context(self.comms):
                # Normalize the request before merging endpoint-specific JSON fields.
                fb_input_dict = _serialize_input_for_extra_body(fb_input)
                fb_input_dict["loss_fn_config"] = {"output": output, "pooling": pooling}
                extra_body = {**self._comms_request_body(), "forward_backward_input": fb_input_dict}
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await client.training.forward_backward(
                        request=request,
                        extra_body=extra_body,
                        max_retries=0,
                    )

        return await self._trainer_wire().call_v1_only(v1, _EMBEDDING_OUTPUTS_UNSUPPORTED)

    def _reject_embedding_outputs_on_v2(self) -> None:
        # Before any sequence ID is reserved: a v2 trainer returns logprobs only.
        if self.wire == "v2":
            raise V2UnsupportedError(_EMBEDDING_OUTPUTS_UNSUPPORTED)

    @_admit_call
    def _build_embedding_requests(
        self,
        data: list[types.Datum],
        output: Literal["embedding", "projection", "cos_similarity_matrix"],
    ) -> list[tuple[int, list[types.Datum]]]:
        # ``embedding`` is per-datum and chunk-safe — split via the inherited
        # chunked-requests helper to respect MAX_CHUNK_LEN / MAX_CHUNK_BYTES.
        # ``cos_similarity_matrix`` is fundamentally single-request: the trainer
        # builds ``S = Z @ Z.T`` over the per-request (B_local) batch, so any
        # split would silently drop every cross-chunk similarity. Pre-check the
        # natural chunking and refuse if it would split, then send as one HTTP
        # request with the full batch.
        if output != "cos_similarity_matrix":
            return self._chunked_requests(data)
        natural_chunks = list(self._chunked_requests_generator(data))
        _check_cos_similarity_matrix_single_chunk(natural_chunks, output=output)
        return [(self._get_request_id(), data)]

    @_admit_call
    def _forward_embedding(
        self,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        self._reject_embedding_outputs_on_v2()
        requests = self._build_embedding_requests(data, output)

        async def _forward_embedding_async():
            combined_future = await self._run_chunked_requests(
                requests,
                lambda request_id, chunk: self._send_single_forward_embedding_request(
                    request_id,
                    chunk,
                    pooling,
                    output,
                ),
                request_type="Forward",
            )
            return await combined_future

        return self._submit_operation(_forward_embedding_async())

    async def _forward_embedding_async(
        self,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        return self._forward_embedding(data, pooling, output=output)

    @_admit_call
    def _forward_backward_embedding(
        self,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        self._reject_embedding_outputs_on_v2()
        requests = self._build_embedding_requests(data, output)

        async def _forward_backward_embedding_async():
            combined_future = await self._run_chunked_requests(
                requests,
                lambda request_id, chunk: self._send_single_forward_backward_embedding_request(
                    request_id,
                    chunk,
                    pooling,
                    output,
                ),
                request_type="ForwardBackward",
            )
            return await combined_future

        return self._submit_operation(_forward_backward_embedding_async())

    async def _forward_backward_embedding_async(
        self,
        data: list[types.Datum],
        pooling: Literal["mean", "last"],
        output: Literal["embedding", "projection", "cos_similarity_matrix"] = "embedding",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        # Return the scheduled API future without awaiting trainer completion.
        # Callers can submit follow-up work and choose their own result timeout.
        return self._forward_backward_embedding(data, pooling, output=output)

    def forward_projection(
        self,
        data: list[types.Datum],
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Forward-only raw projection-head outputs, without accumulating gradients.

        ``loss_fn_outputs[i]["projection"]`` holds one ``[tokens, projection_head_dim]``
        tensor for ``data[i]``. Use it to read values from a critic between updates.
        """
        return self._forward_embedding(data, "mean", output="projection")

    async def forward_backward_custom_async(
        self,
        data: list[types.Datum],
        loss_fn: CustomLossFnV1 | types.LossHandle,
        *,
        loss_type_input: Literal["logprobs"] = "logprobs",
        output: Literal["logprobs", "embedding", "projection", "cos_similarity_matrix"] = "logprobs",
        pooling: Literal["mean", "last"] = "mean",
        precomputed_forward: types.ForwardBackwardOutput | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        if isinstance(loss_fn, types.LossHandle):
            if output != "logprobs":
                raise ValueError("LossHandle requires output='logprobs'")
            if loss_fn.loss_id is not None and precomputed_forward is None:
                return await super().forward_backward_custom_async(data, loss_fn, loss_type_input=loss_type_input)
            if precomputed_forward is not None:
                self._validate_loss_handle(loss_fn, data)
        if output == "logprobs":
            if precomputed_forward is not None:
                return await self._forward_backward_custom_from_forward_async(
                    data,
                    loss_fn,
                    precomputed_forward=precomputed_forward,
                    loss_type_input=loss_type_input,
                )
            return await super().forward_backward_custom_async(
                data,
                loss_fn,
                loss_type_input=loss_type_input,
            )
        if precomputed_forward is not None:
            raise ValueError("precomputed_forward is only supported for output='logprobs'")
        if output not in ("embedding", "projection", "cos_similarity_matrix"):
            raise ValueError(
                f"Unsupported output={output!r}; expected 'logprobs', 'embedding', "
                "'projection', or 'cos_similarity_matrix'"
            )
        if loss_type_input != "logprobs":
            raise ValueError(
                f"Set output='{output}' instead of loss_type_input for embedding/cos_similarity_matrix custom loss."
            )
        if pooling not in ("mean", "last"):
            raise ValueError(f"Unsupported pooling={pooling!r}; expected 'mean' or 'last'")

        try:
            import torch
        except ImportError as err:
            raise ImportError("PyTorch is not installed. Cannot run custom forward_backward.") from err

        # For cos_similarity_matrix mode, the trainer returns rows of a [B, B] similarity
        # matrix (each datum's "embedding" field has length B = the batch size,
        # NOT the hidden dim D). Functionally identical client-side handling:
        # the user's loss_fn stacks the per-datum tensors back into a [B, B]
        # matrix and computes its loss against that. Backward gives each row a
        # gradient of length B, which we ship back as embedding_grads (the
        # trainer interprets these as rows of dL/dS in cos_similarity_matrix mode).
        forward_future = await self._forward_embedding_async(data, pooling, output=output)
        forward_result = await forward_future.result_async()

        embeddings = []
        for datum, out in zip(data, forward_result.loss_fn_outputs, strict=True):
            output_field = "projection" if output == "projection" else "embedding"
            if output_field not in out:
                raise ValueError(f"{output} response missing {output_field!r} tensor")
            embedding_data = out[output_field]
            embedding = torch.tensor(embedding_data.data, dtype=torch.float32)
            if embedding_data.shape is not None:
                embedding = embedding.reshape(embedding_data.shape)
            if output == "embedding":
                # Only pool further for legacy "embedding" mode — cos_similarity_matrix
                # rows are already 1-D and should pass through untouched.
                embedding = _pool_embedding_tensor(embedding, datum, pooling)
            embeddings.append(embedding.clone().detach().requires_grad_(True))

        loss, metrics = loss_fn(data, embeddings)
        loss.backward()

        backward_data = []
        for datum, embedding in zip(data, embeddings, strict=True):
            if embedding.grad is None:
                raise ValueError("No gradient computed for embedding tensor")
            grad = embedding.grad.detach().to(dtype=torch.float32).reshape(-1).cpu().tolist()
            grad_field = "projection_grads" if output == "projection" else "embedding_grads"
            backward_data.append(
                types.Datum(
                    model_input=datum.model_input,
                    loss_fn_inputs={
                        grad_field: types.TensorData(
                            data=grad,
                            dtype="float32",
                            shape=list(embedding.grad.shape),
                        )
                    },
                )
            )

        backward_future = await self._forward_backward_embedding_async(
            backward_data,
            pooling,
            output=output,
        )

        def add_custom_metrics(
            output_value: types.ForwardBackwardOutput,
        ) -> types.ForwardBackwardOutput:
            output_value.metrics.update(metrics)
            return output_value

        return _MappedAPIFuture(backward_future, add_custom_metrics)

    async def _forward_backward_custom_from_forward_async(
        self,
        data: list[types.Datum],
        loss_fn: CustomLossFnV1 | types.LossHandle,
        *,
        precomputed_forward: types.ForwardBackwardOutput,
        loss_type_input: Literal["logprobs"],
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Resume a logprob custom loss from a compatible completed forward.

        This follows upstream Tinker's ``forward_backward_custom_async``
        logprob algorithm, starting after the standalone forward: reconstruct
        differentiable logprob tensors, run the client loss, then send the
        resulting linearized cross-entropy weights to the trainer.

        The caller owns the invariant that ``precomputed_forward`` was produced
        by this policy version for ``data`` in the same order. Structural checks
        below prevent a mismatched result from silently training wrong tokens.
        """
        if loss_type_input != "logprobs":
            raise ValueError("precomputed_forward only supports loss_type_input='logprobs'")

        try:
            import torch
        except ImportError as err:
            raise ImportError("PyTorch is not installed. Cannot run custom forward_backward.") from err

        outputs = precomputed_forward.loss_fn_outputs
        if len(outputs) != len(data):
            raise ValueError(
                "precomputed_forward must contain one output per datum; "
                f"got {len(outputs)} outputs for {len(data)} datums"
            )

        logprobs_list = []
        for index, (datum, out) in enumerate(zip(data, outputs, strict=True)):
            target_tokens = datum.loss_fn_inputs.get("target_tokens")
            if target_tokens is None:
                raise ValueError(f"Datum {index} is missing target_tokens")
            if "logprobs" not in out:
                raise ValueError(f"precomputed_forward output {index} is missing logprobs")

            logprob_data = out["logprobs"]
            logprob_count = _tensor_value_count(logprob_data)
            target_count = (
                int(math.prod(target_tokens.shape))
                if getattr(target_tokens, "sparse_crow_indices", None) is not None and target_tokens.shape is not None
                else _tensor_value_count(target_tokens)
            )
            if logprob_count != target_count:
                raise ValueError(
                    "precomputed_forward logprobs must align with target_tokens; "
                    f"datum {index} has {logprob_count} logprobs and "
                    f"{target_count} target tokens"
                )
            # Match list-based torch.tensor dtype inference without boxing values; the
            # trainer evaluates a LossHandle in float32 whatever torch's default dtype.
            float_dtype = torch.float32 if isinstance(loss_fn, types.LossHandle) else torch.get_default_dtype()
            dtype = float_dtype if logprob_data.dtype == "float32" else torch.int64
            logprob = torch.tensor(logprob_data._numpy.ravel(), dtype=dtype)
            if logprob_data.shape is not None:
                try:
                    logprob = logprob.reshape(logprob_data.shape)
                except (RuntimeError, ValueError) as err:
                    raise ValueError(f"precomputed_forward output {index} has an invalid logprob shape") from err
            logprobs_list.append(logprob.requires_grad_(True))

        add_metrics = _backward_custom_loss(loss_fn, data, logprobs_list)

        linear_loss_data = []
        for index, (datum, logprob) in enumerate(zip(data, logprobs_list, strict=True)):
            if logprob.grad is None:
                raise ValueError(f"No gradient computed for precomputed logprob tensor {index}")
            linear_weights = -logprob.grad.detach().to(dtype=torch.float32).reshape(-1).cpu()
            target_tokens = datum.loss_fn_inputs["target_tokens"]
            linear_loss_data.append(
                types.Datum(
                    model_input=datum.model_input,
                    loss_fn_inputs={
                        "target_tokens": target_tokens,
                        # Backend CE computes -logprobs * weights; mask ignored (<0) targets.
                        "weights": types.TensorData(
                            data=_mask_ignored_linear_weights(linear_weights, target_tokens),
                            dtype="float32",
                            shape=list(logprob.grad.shape),
                        ),
                    },
                )
            )

        backward_future = await self.forward_backward_async(
            linear_loss_data,
            "cross_entropy",
            None,
        )

        return _MappedAPIFuture(backward_future, add_metrics)

    def forward_backward_custom(
        self,
        data: list[types.Datum],
        loss_fn: CustomLossFnV1 | types.LossHandle,
        *,
        loss_type_input: Literal["logprobs"] = "logprobs",
        output: Literal["logprobs", "embedding", "projection", "cos_similarity_matrix"] = "logprobs",
        pooling: Literal["mean", "last"] = "mean",
        precomputed_forward: types.ForwardBackwardOutput | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        if output == "logprobs" and precomputed_forward is None:
            return super().forward_backward_custom(
                data,
                loss_fn,
                loss_type_input=loss_type_input,
            )
        return self._submit_operation(
            self.forward_backward_custom_async(
                data,
                loss_fn,
                loss_type_input=loss_type_input,
                output=output,
                pooling=pooling,
                precomputed_forward=precomputed_forward,
            )
        ).result()

    @property
    def rollout_tokens_supported(self) -> bool:
        """True when this client uses Training API v2 with shared storage and trainer rollout_tokens support."""
        return self.wire == "v2" and bool(self.supports_rollout_tokens_references) and bool(self.r3_store_id)

    def _validate_replay_references(self, data: list[types.Datum]) -> None:
        rollout_batch: list[RoutingReferences] = []
        for datum in data:
            model_input = datum.model_input
            if getattr(model_input, "routing_matrices", None) is not None:
                raise ValueError("Inline routing matrices are unsupported; use shared-storage references")
            rollout_raw = getattr(model_input, "rollout_tokens_references", None)
            if rollout_raw is not None:
                if self._resolve_replay_run is not None or self._replay_recipient:
                    raise ValueError("Protected replay does not support rollout_tokens_references")
                if not self.r3_store_id:
                    raise ValueError("rollout_tokens_references require trainer shared storage")
                rollout_batch.append(
                    validate_rollout_tokens_references(
                        rollout_raw,
                        has_chunks=bool(model_input.chunks),
                        store_id=self.r3_store_id,
                    )
                )
            for field in (
                "routing_references",
                "top_sampling_references",
                "sampling_mask_references",
                "sample_extra_references",
            ):
                raw = getattr(model_input, field, None)
                if raw is None:
                    continue
                if (
                    field == "routing_references"
                    and getattr(model_input, "routing_matrix_format", None) != "parquet_v1"
                ):
                    raise ValueError("R3 references require the shared-storage format")
                if not self.r3_store_id:
                    raise ValueError(f"{field} require trainer shared storage")
                references = RoutingReferences.from_dict(raw)
                if references.length != model_input.length:
                    raise ValueError(f"{field} must match the model input token length")
                if any(file.get("store_id") != self.r3_store_id for file in references.files):
                    raise ValueError(f"{field} belong to a different shared storage domain")
        if rollout_batch:
            validate_rollout_tokens_batch(rollout_batch, store_id=self.r3_store_id)

    async def forward_backward_contrastive_async(
        self,
        data: list[types.Datum],
        *,
        num_queries: int,
        temperature: float,
        pooling: Literal["mean", "last"] = "last",
        num_extra_negatives: int = 0,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Server-side bidirectional InfoNCE contrastive loss.

        Single round trip: client sends ``data`` only (no embeddings, no
        gradients), trainer runs forward + pool + L2-normalize + sim
        matrix + cross-entropy + backward, returns scalar loss + metrics.
        ~3-5× faster per step than the embedding-output flow because we
        eliminate both the per-call embedding payload AND one HTTP round
        trip per step.

        Two batch layouts (selected by ``num_extra_negatives``):

        - **Standard** (``num_extra_negatives == 0``, the default):
          ``data == [Q_0..Q_{B-1}, D_0..D_{B-1}]`` where ``B == num_queries``.
          ``D_i`` is the positive for ``Q_i``; the other ``B-1`` D's act as
          in-batch random negatives.

        - **Hard-negative mode** (``num_extra_negatives == K_total > 0``):
          ``data == [Q_0..Q_{B-1}, D_0..D_{B-1}, EN_0..EN_{K_total-1}]``.
          The ``K_total`` extras are unpaired hard negatives that compete
          against the ``B`` positives only in the query→doc direction of
          the bidirectional loss (the doc→query side still sees only the
          ``B`` paired positives — extras have no query to attract).

        Args:
            data: tokenized Datum objects in the layout above.
            num_queries: how many of those datums are queries (``B``).
            temperature: scale for the cosine sim matrix (typical: 0.01-0.05).
            pooling: how to pool last-layer hidden states ("mean" or "last").
            num_extra_negatives: number of tail items that are unpaired hard
                negatives (default ``0``, fully backward-compatible).

        Returns:
            APIFuture whose result carries a ``metrics`` dict with at least
            ``loss``.
        """
        expected_len = 2 * num_queries + num_extra_negatives
        if len(data) != expected_len:
            raise ValueError(
                f"forward_backward_contrastive expects len(data) == "
                f"2*num_queries + num_extra_negatives = "
                f"2*{num_queries} + {num_extra_negatives} = {expected_len}; "
                f"got len(data)={len(data)}."
            )
        if num_extra_negatives < 0:
            raise ValueError(f"num_extra_negatives must be >= 0, got {num_extra_negatives}")
        self._reject_embedding_outputs_on_v2()

        request_id = self._get_request_id()
        loss_fn_config = {
            "output": "contrastive_loss",
            "num_queries": num_queries,
            "temperature": temperature,
            "pooling": pooling,
            "num_extra_negatives": num_extra_negatives,
        }

        async def _send():
            fb_input = types.ForwardBackwardInput(
                data=data,
                loss_fn="cross_entropy",
                loss_fn_config=None,
            )
            request = types.ForwardBackwardRequest(
                forward_backward_input=fb_input,
                model_id=self._guaranteed_model_id(),
                seq_id=request_id + 1,
            )

            async def v1():
                with comms_context(self.comms):
                    # Normalize the request before merging endpoint-specific JSON fields.
                    fb_input_dict = _serialize_input_for_extra_body(fb_input)
                    fb_input_dict["loss_fn_config"] = loss_fn_config
                    extra_body = {**self._comms_request_body(), "forward_backward_input": fb_input_dict}
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.training.forward_backward(
                            request=request,
                            extra_body=extra_body,
                            max_retries=0,
                        )

            return await self._trainer_wire().call_v1_only(v1, _EMBEDDING_OUTPUTS_UNSUPPORTED)

        start = time.time()
        async with self._take_turn(request_id):
            untyped_future = await self.holder.execute_with_retries(_send)

        future_type = CommsV2APIFuture if self.comms == "v2" else _APIFuture
        return future_type(
            types.ForwardBackwardOutput,
            self.holder,
            untyped_future,
            request_start_time=start,
            request_type="ForwardBackward",
            queue_state_observer=self._queue_state_logger,
        )

    def forward_backward_contrastive(
        self,
        data: list[types.Datum],
        *,
        num_queries: int,
        temperature: float,
        pooling: Literal["mean", "last"] = "last",
        num_extra_negatives: int = 0,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Sync wrapper for forward_backward_contrastive_async — see that docstring."""
        return self._submit_operation(
            self.forward_backward_contrastive_async(
                data,
                num_queries=num_queries,
                temperature=temperature,
                pooling=pooling,
                num_extra_negatives=num_extra_negatives,
            )
        ).result()

    def list_checkpoints(self) -> list[str]:
        """List available DCP checkpoints from the trainer.

        This is a firetitan-specific endpoint (not in tinker SDK).
        Uses the trainer's own HTTP connection.

        Returns:
            Sorted checkpoint name list (e.g., ``["step-2", "step-4"]``).
        """

        async def _list():
            async def v1():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    resp = await client.get(
                        "/api/v1/list_checkpoints",
                        cast_to=dict,
                    )
                    return resp

            async def v2():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    response, _ = await wire.call(client, "list_checkpoints", None, wire_pb.CheckpointList)
                return {"checkpoints": wire_codec.decode_checkpoint_list(response)}

            return await self._trainer_wire().call(v1, v2)

        future = self._submit_operation(_list())
        try:
            result = future.result()
            return result.get("checkpoints", [])
        except Exception as e:
            logger.warning(
                "LIST_CHECKPOINTS_ERROR: %s: %s (resume may start from scratch)",
                type(e).__name__,
                e,
            )
            return []

    def resolve_checkpoint_path(
        self,
        checkpoint_name: str,
        source_job_id: str | None = None,
    ) -> str:
        """Resolve checkpoint input to a loadable checkpoint reference.

        Handles two supported cases:

        1. *source_job_id* is given -- returns an opaque cross-job
           checkpoint reference. The trainer resolves this server-side.
        2. Otherwise -- validates and returns a logical checkpoint path.

        Args:
            checkpoint_name: Logical checkpoint path (e.g. ``"step-4"``).
            source_job_id: RLOR job ID that originally saved the
                checkpoint. When provided, the returned value is an opaque
                reference resolved on the trainer side.

        Returns:
            Loadable checkpoint reference suitable for
            ``load_state_with_optimizer()``.
        """
        if source_job_id:
            checkpoint_ref = make_cross_job_checkpoint_ref(
                source_job_id=source_job_id,
                checkpoint_name=checkpoint_name,
            )
            logger.info(
                "Resolved checkpoint '%s' from job '%s' into opaque reference",
                checkpoint_name,
                source_job_id,
            )
            return checkpoint_ref

        return _validate_checkpoint_ref(checkpoint_name)

    @_admit_call
    def weight_sync(self) -> APIFuture[WeightSyncResponse]:
        """Sync weights using the configured transport; enabled RDMA never falls back to FILE.

        Rechecks inference support before each publication without reconnecting.
        The pending future includes negotiation, publication and rollout activation,
        ordered with training operations. FILE results have optimizer_version=None
        because legacy sampler saves do not report it. RDMA negotiation, API, and
        publication errors are surfaced without a FILE retry.

        An RDMA deployment remains bound to its first trainer session. Reuse
        that session for subsequent updates; a new trainer session requires a
        new deployment. Resetting a dedicated trainer session after RDMA sync
        has started is rejected before unloading its models.

        Save resumable checkpoints separately with ``save_state()``.
        """
        from fireworks.training.sdk._rdma import _RdmaSamplerBackend

        self._require_sampler_backend()
        model_id = self._guaranteed_model_id()
        request_id = self._get_request_id()

        async def _submit():
            # Reserve the turn before probing so later optimizer/save operations
            # cannot overtake fallback, including its checkpoint-chain updates.
            async with self._take_turn(request_id):
                backend = await asyncio.to_thread(self._refresh_weight_sync_backend)
                if isinstance(backend, _RdmaSamplerBackend):
                    body = {**backend.publication_request(), "model_id": model_id, "seq_id": request_id + 1}
                    start = time.time()

                    async def _send():
                        async def v1():
                            with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                                return await client.post(
                                    "/api/v1/weight_sync",
                                    body=body,
                                    cast_to=types.UntypedAPIFuture,
                                    options={"max_retries": 0},
                                )

                        return await self._submit_on_wire(
                            v1,
                            "weight_sync",
                            lambda: wire_codec.encode_weight_sync(seq_id=request_id + 1, publication=body),
                            max_retries=0,
                        )

                    try:
                        future = await self.holder.execute_with_retries(_send)
                    except APIStatusError as exc:
                        if exc.status_code not in (404, 405):
                            raise
                        raise RuntimeError(
                            "RDMA weight sync was selected but the trainer RDMA API is unavailable (404/405); "
                            "use a compatible trainer image. FILE fallback is not allowed."
                        ) from exc

                if not isinstance(backend, _RdmaSamplerBackend):
                    saved = await self._save_sampler_snapshot(
                        qualify_snapshot_name(self.session_id, f"weight-sync-{uuid.uuid4().hex}"),
                        resolved_checkpoint_type=self._next_sampler_checkpoint_type(),
                        request_id=request_id,
                        take_turn=False,
                    )
                    if not await asyncio.to_thread(backend.hotload_saved_snapshot, saved.path):
                        raise RuntimeError(f"Hotload failed for sampler snapshot {saved.path!r}")
                    return WeightSyncResponse(version=saved.path)

            # Preserve RDMA's existing submission ordering: later operations may
            # queue while the trainer's publication lease protects live weights.
            return await _APIFuture(
                WeightSyncResponse,
                self.holder,
                future,
                request_start_time=start,
                request_type="WeightSync",
                queue_state_observer=self._queue_state_logger,
            )

        return self._submit_operation(_submit())

    async def weight_sync_async(self) -> APIFuture[WeightSyncResponse]:
        """Async submission with the same native future semantics as optim_step_async."""
        return self.weight_sync()

    def _prepare_explicit_sampler_save(
        self,
        name: str,
        *,
        checkpoint_type: str | None = None,
        ttl_seconds: int | None = None,
        export_precision: ExportPrecision | None = None,
        export_rounding: ExportRounding | None = None,
    ) -> tuple[str, SamplerCheckpointType, ExportPrecision | None, ExportRounding | None]:
        _reject_checkpoint_ttl(ttl_seconds)
        resolved_checkpoint_type = self._next_sampler_checkpoint_type(checkpoint_type)
        resolved_export_precision = resolve_export_precision(
            checkpoint_type=resolved_checkpoint_type,
            precision=export_precision,
        )
        resolved_export_rounding = resolve_export_rounding(
            checkpoint_type=resolved_checkpoint_type,
            rounding=export_rounding,
        )
        actual_name = qualify_snapshot_name(self.session_id, name)
        if not _CHECKPOINT_DNS_LABEL_RE.fullmatch(actual_name):
            max_length = 63 - len(self.session_id) - 1
            raise ValueError(
                "Sampler snapshot name must use lowercase letters, digits, or hyphens, "
                f"start with a letter or digit, and be at most {max_length} characters "
                "to leave room for the session suffix."
            )
        self._warn_if_name_reused(actual_name, self._saved_sampler_names, "Sampler")
        return actual_name, resolved_checkpoint_type, resolved_export_precision, resolved_export_rounding

    @_admit_call
    def save_weights_for_sampler_ext(
        self,
        name: str,
        checkpoint_type: str | None = None,
        ttl_seconds: int | None = None,
        export_precision: ExportPrecision | None = None,
        metadata: SamplerCheckpointMetadata | None = None,
        export_rounding: ExportRounding | None = None,
    ) -> SaveSamplerResult:
        """save_weights_for_sampler with checkpoint_type and session_id suffixing.

        The ``name`` is automatically suffixed with :attr:`session_id` so
        that the snapshot remains distinct per training session, including
        when the same ``deployment_id`` is reused.

        The resolved ``checkpoint_type`` is included in the request JSON body.
        Full-parameter training saves a base checkpoint first and deltas
        after that by default. LoRA training always saves base checkpoints.
        Callers can override with ``checkpoint_type="base"`` or ``"delta"``.
        LoRA sessions may also pass ``checkpoint_type="merged_base"`` to fold the
        active adapter into the base weights and export a full base checkpoint
        (no adapter metadata), which promotes to an ``HF_BASE_MODEL``. Load the
        adapter first via :meth:`load_adapter`; saving from a fresh LoRA session
        fails with a user error because there is no effective adapter delta.

        ``export_precision`` selects the precision of the final standalone
        checkpoint and is only valid with ``checkpoint_type="merged_base"``.
        It defaults to ``"source"``: the trainer discovers the base model's
        storage format and re-encodes the merged weights. Explicit output
        overrides are ``"bf16"``, ``"nvfp4"``, ``"mxfp8"``, and
        ``"fp8_block128"``. No input-precision argument is required. Prefer
        ``"source"`` whenever possible. Explicit conversion is an advanced,
        use-at-your-own-risk override because its tensor/config layout may not
        match the model architecture or downstream serving precision; validate
        serving load and inference before promotion.

        ``export_rounding`` (``merged_base`` only) chooses how merged weights
        are re-encoded onto the source quantization grid: ``"stochastic"``
        keeps sub-step LoRA deltas in expectation, ``"nearest"`` is plain
        round-to-nearest. Omit it to let the trainer use stochastic rounding,
        or nearest when it trains with QAT.

        ``metadata.decision_calibration`` carries held-out decision temperatures into the
        checkpoint's ``decision.json``.

        Returns:
            :class:`SaveSamplerResult` with the trainer-returned public sampler
            identity in ``path`` and the requested snapshot name in
            ``snapshot_name``.
        """
        (
            actual_name,
            resolved_checkpoint_type,
            resolved_export_precision,
            resolved_export_rounding,
        ) = self._prepare_explicit_sampler_save(
            name,
            checkpoint_type=checkpoint_type,
            ttl_seconds=ttl_seconds,
            export_precision=export_precision,
            export_rounding=export_rounding,
        )

        request_id = self._get_request_id()
        return self._submit_operation(
            self._save_sampler_snapshot(
                actual_name,
                resolved_checkpoint_type=resolved_checkpoint_type,
                resolved_export_precision=resolved_export_precision,
                resolved_export_rounding=resolved_export_rounding,
                ttl_seconds=ttl_seconds,
                request_id=request_id,
                metadata=metadata,
            )
        ).result()

    async def _save_sampler_snapshot(
        self,
        actual_name: str,
        *,
        resolved_checkpoint_type: SamplerCheckpointType,
        resolved_export_precision: ExportPrecision | None = None,
        resolved_export_rounding: ExportRounding | None = None,
        ttl_seconds: int | None = None,
        request_id: int,
        take_turn: bool = True,
        metadata: SamplerCheckpointMetadata | None = None,
    ) -> SaveSamplerResult:
        """Shared sampler save and bookkeeping for explicit saves and weight_sync."""
        extra_body: dict[str, Any] = {"checkpoint_type": resolved_checkpoint_type}
        if resolved_export_precision is not None:
            extra_body["export_precision"] = resolved_export_precision
        if resolved_export_rounding is not None:
            extra_body["export_rounding"] = resolved_export_rounding
        if metadata is not None:
            extra_body["metadata"] = metadata.model_dump(mode="json")
        request = types.SaveWeightsForSamplerRequest(
            model_id=self._guaranteed_model_id(),
            path=actual_name,
            seq_id=request_id + 1,
            ttl_seconds=ttl_seconds,
        )
        start = time.time()

        async def _send():
            async def v1():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await client.weights.save_for_sampler(
                        request=request,
                        extra_body=extra_body,
                        max_retries=0,
                    )

            def encode() -> Any:
                return wire_codec.encode_save_weights_for_sampler(
                    seq_id=request_id + 1,
                    path=actual_name,
                    ttl_seconds=ttl_seconds,
                    checkpoint_type=resolved_checkpoint_type,
                    export_precision=resolved_export_precision,
                    export_rounding=resolved_export_rounding,
                    metadata=metadata,
                )

            return await self._submit_on_wire(v1, "save_weights_for_sampler", encode, max_retries=0)

        async with self._take_turn(request_id) if take_turn else nullcontext():
            future = await self.holder.execute_with_retries(_send)
        resp = await _APIFuture(
            types.SaveWeightsForSamplerResponseInternal,
            self.holder,
            future,
            request_start_time=start,
            request_type="SaveWeightsForSampler",
            queue_state_observer=self._queue_state_logger,
            checkpoint=actual_name,
        )
        assert resp.path is not None
        public_path = resp.path

        self._saved_sampler_names.add(actual_name)
        self._sampler_checkpoint_saved = True
        # The trainer may return a run/session-qualified public identity while
        # legacy dedicated helpers still hotload by the actual saved name.
        self._record_saved_snapshot(public_path, resolved_checkpoint_type)
        if public_path != actual_name:
            self._record_saved_snapshot(actual_name, resolved_checkpoint_type)
        return SaveSamplerResult(path=public_path, snapshot_name=actual_name)

    def _record_saved_snapshot(self, snapshot_name: str, checkpoint_type: str) -> None:
        """Hand the saved snapshot type to the sampler backend.

        This is in-memory bookkeeping that pins each ``delta`` snapshot to the
        base it was computed against; the next hotload reads it to build the
        incremental metadata. If it fails the delta chain is silently corrupted
        (subsequent deltas reference a stale or missing base), so we surface the
        failure instead of swallowing it — a hard error here is strictly safer
        than serving a corrupted checkpoint to the sampler.
        """
        if self._sampler_backend is None or not hasattr(self._sampler_backend, "remember_saved_snapshot"):
            return
        try:
            self._sampler_backend.remember_saved_snapshot(
                snapshot_name,
                checkpoint_type=checkpoint_type,
                lora_rank=self._lora_rank,
            )
        except Exception as e:
            logger.error(
                "Failed to record sampler snapshot type for '%s'; the "
                "delta checkpoint chain would be corrupted, aborting the save: %s",
                snapshot_name,
                e,
            )
            raise

    @_admit_call
    def save_weights_for_sampler(
        self,
        name: str,
        ttl_seconds: int | None = None,
        *,
        checkpoint_type: str | None = None,
        export_precision: ExportPrecision | None = None,
        metadata: SamplerCheckpointMetadata | None = None,
        export_rounding: ExportRounding | None = None,
    ) -> APIFuture[types.SaveWeightsForSamplerResponse]:
        """Save sampler weights and return a future for the FireTitan snapshot identity.

        Submits the snapshot save on the client's ordered operation sequence
        without blocking on completion, so callers can pipeline it behind
        preceding operations (such as ``optim_step`` or ``save_state``) and
        await or call ``.result()`` when needed.

        The returned ``path`` is not a raw storage URI. It is the public
        snapshot identity consumed by ``create_sampling_client(model_path=...)``
        on a client/service with an SDK-managed deployment sampler backend. It
        is not a resumable DCP checkpoint and must not be passed to
        ``load_state`` or ``create_training_client_from_state``; use the path
        returned by ``save_state`` for exact training continuation.

        For ``checkpoint_type="merged_base"``, ``export_precision`` is an
        optional final-output override. Omit it to preserve the source storage
        format automatically. Prefer that default whenever possible. Explicit
        conversion may mismatch the model's downstream serving contract and
        should be validated before promotion. ``export_rounding`` is described
        on :meth:`save_weights_for_sampler_ext`.
        """
        (
            actual_name,
            resolved_checkpoint_type,
            resolved_export_precision,
            resolved_export_rounding,
        ) = self._prepare_explicit_sampler_save(
            name,
            checkpoint_type=checkpoint_type,
            ttl_seconds=ttl_seconds,
            export_precision=export_precision,
            export_rounding=export_rounding,
        )
        request_id = self._get_request_id()

        async def _save() -> types.SaveWeightsForSamplerResponse:
            result = await self._save_sampler_snapshot(
                actual_name,
                resolved_checkpoint_type=resolved_checkpoint_type,
                resolved_export_precision=resolved_export_precision,
                resolved_export_rounding=resolved_export_rounding,
                ttl_seconds=ttl_seconds,
                request_id=request_id,
                metadata=metadata,
            )
            return types.SaveWeightsForSamplerResponse(path=result.path)

        return self._submit_operation(_save())

    async def save_weights_for_sampler_async(
        self,
        name: str,
        ttl_seconds: int | None = None,
        *,
        checkpoint_type: str | None = None,
        export_precision: ExportPrecision | None = None,
        metadata: SamplerCheckpointMetadata | None = None,
        export_rounding: ExportRounding | None = None,
    ) -> APIFuture[types.SaveWeightsForSamplerResponse]:
        return self.save_weights_for_sampler(
            name,
            ttl_seconds=ttl_seconds,
            checkpoint_type=checkpoint_type,
            export_precision=export_precision,
            metadata=metadata,
            export_rounding=export_rounding,
        )

    @staticmethod
    def _validate_sampling_client_kind(kind: Any) -> str:
        if kind not in ("snapshot", "inflight"):
            raise ValueError(f"kind must be 'snapshot' or 'inflight', got {kind!r}")
        return kind

    @_admit_call
    def save_weights_and_get_sampling_client(
        self,
        name: str | None = None,
        retry_config=None,
        *,
        kind: Literal["snapshot", "inflight"] = "snapshot",
        ttl_seconds: int | None = None,
    ) -> FiretitanSamplingClient:
        """Save sampler weights and return a sampling client for them.

        ``kind="snapshot"`` preserves pinned snapshot behavior: save the weights
        under ``name`` (auto-generated when omitted) and return a sampling
        client pinned to that snapshot.

        ``kind="inflight"`` (serverless only) saves ephemeral sampler weights
        under an auto-generated name, publishes them non-blockingly to the
        run's shared inflight weights, and returns a sampling client whose
        requests require at least this publish's monotonic ``min_weight_version``
        and carry a fresh per-save ``cache_namespace`` for prompt-cache
        isolation. The publish returns once saved and published; serving
        replicas load the new weights in the background. Dedicated deployments
        reject ``kind="inflight"``.
        """
        kind = self._validate_sampling_client_kind(kind)
        if kind == "snapshot":
            return self._save_snapshot_and_get_sampling_client(name, retry_config, ttl_seconds)
        return self.save_weights_and_get_sampling_client_submit(
            retry_config,
            name=name,
            kind=kind,
            ttl_seconds=ttl_seconds,
        ).result()

    async def save_weights_and_get_sampling_client_async(
        self,
        name: str | None = None,
        retry_config=None,
        *,
        kind: Literal["snapshot", "inflight"] = "snapshot",
        ttl_seconds: int | None = None,
    ) -> FiretitanSamplingClient:
        """Async variant of :meth:`save_weights_and_get_sampling_client`."""
        if self._resolve_replay_run is not None:
            await asyncio.to_thread(self._ensure_replay_recipient)
        return await self.save_weights_and_get_sampling_client_submit(
            retry_config,
            name=name,
            kind=kind,
            ttl_seconds=ttl_seconds,
        )

    @_admit_call
    def save_weights_and_get_sampling_client_submit(
        self,
        retry_config=None,
        *,
        name: str | None = None,
        kind: Literal["snapshot", "inflight"] = "snapshot",
        ttl_seconds: int | None = None,
    ) -> APIFuture[FiretitanSamplingClient]:
        """Submit :meth:`save_weights_and_get_sampling_client` and return a future."""
        kind = self._validate_sampling_client_kind(kind)
        if kind == "snapshot":
            prepared = self._prepare_snapshot_save(name, ttl_seconds)
            request_id = self._get_request_id()

            async def _save_and_bind() -> FiretitanSamplingClient:
                saved = await self._save_prepared_snapshot(prepared, ttl_seconds, request_id)
                return await asyncio.to_thread(self._sampling_client_for_snapshot, saved.path, retry_config)

            return self._submit_operation(_save_and_bind())
        prepared = self._prepare_inflight_call(name)
        return self._submit_operation(
            self._inflight_and_get_sampling_client(
                prepared,
                retry_config=retry_config,
                ttl_seconds=ttl_seconds,
            )
        )

    def _prepare_snapshot_save(
        self,
        name: str | None,
        ttl_seconds: int | None,
    ) -> tuple[str, SamplerCheckpointType, ExportPrecision | None, ExportRounding | None]:
        _reject_checkpoint_ttl(ttl_seconds)
        self._ensure_replay_recipient()
        resolved_name = name if name is not None else f"sampler-{uuid.uuid4().hex[:8]}"
        resolved_checkpoint_type = self._next_sampler_checkpoint_type("base" if self._lora_rank == 0 else None)
        resolved_export_precision = resolve_export_precision(
            checkpoint_type=resolved_checkpoint_type,
            precision=None,
        )
        resolved_export_rounding = resolve_export_rounding(
            checkpoint_type=resolved_checkpoint_type,
            rounding=None,
        )
        actual_name = qualify_snapshot_name(self.session_id, resolved_name)
        if not _CHECKPOINT_DNS_LABEL_RE.fullmatch(actual_name):
            max_length = 63 - len(self.session_id) - 1
            raise ValueError(
                "Sampler snapshot name must use lowercase letters, digits, or hyphens, "
                f"start with a letter or digit, and be at most {max_length} characters "
                "to leave room for the session suffix."
            )
        self._warn_if_name_reused(actual_name, self._saved_sampler_names, "Sampler")
        return actual_name, resolved_checkpoint_type, resolved_export_precision, resolved_export_rounding

    async def _save_prepared_snapshot(
        self,
        prepared: tuple[str, SamplerCheckpointType, ExportPrecision | None, ExportRounding | None],
        ttl_seconds: int | None,
        request_id: int,
    ) -> SaveSamplerResult:
        (
            actual_name,
            resolved_checkpoint_type,
            resolved_export_precision,
            resolved_export_rounding,
        ) = prepared
        return await self._save_sampler_snapshot(
            actual_name,
            resolved_checkpoint_type=resolved_checkpoint_type,
            resolved_export_precision=resolved_export_precision,
            resolved_export_rounding=resolved_export_rounding,
            ttl_seconds=ttl_seconds,
            request_id=request_id,
        )

    def _save_snapshot_and_get_sampling_client(
        self,
        name: str | None,
        retry_config: Any,
        ttl_seconds: int | None,
    ) -> FiretitanSamplingClient:
        """Pinned snapshot behavior: save, then a sampler pinned to that snapshot."""
        prepared = self._prepare_snapshot_save(name, ttl_seconds)
        request_id = self._get_request_id()
        saved = self._submit_operation(self._save_prepared_snapshot(prepared, ttl_seconds, request_id)).result()
        return self._sampling_client_for_snapshot(saved.path, retry_config)

    def _inflight_async_guard(self) -> asyncio.Lock:
        lock = getattr(self, "_inflight_async_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._inflight_async_lock = lock
        return lock

    def _allocate_inflight_weight_version(self, minimum: int | None = None) -> int:
        lock = getattr(self, "_inflight_version_lock", None)
        if lock is None:
            lock = self._inflight_version_lock = threading.Lock()
        with lock:
            current = getattr(self, "_inflight_weight_version", 0)
            if minimum is not None and minimum > current:
                current = minimum
            version = current + 1
            self._inflight_weight_version = version
            return version

    def _prepare_inflight_call(self, name: str | None = None) -> dict[str, Any]:
        if name is not None:
            raise ValueError("name is only supported with kind='snapshot'; inflight saves use auto-generated names")
        # Inflight sampling is serverless-only; fail before saving anything on dedicated.
        self._inflight_target_mode()
        # Validate REST credentials before saving or publishing anything.
        self._inflight_rest_auth_kwargs("inflight sampling")
        self._ensure_replay_recipient()
        save_request_id = self._get_request_id()
        return {
            "cache_namespace": str(uuid.uuid4()),
            "save_request_id": save_request_id,
        }

    def _new_inflight_snapshot_name(self, version: int) -> str:
        existing = set(getattr(self, "_saved_sampler_names", ()) or ())
        for _ in range(16):
            actual_name = qualify_snapshot_name(self.session_id, f"inflight-{version}-{uuid.uuid4().hex[:8]}")
            if actual_name not in existing and _CHECKPOINT_DNS_LABEL_RE.fullmatch(actual_name):
                return actual_name
        raise ValueError("Could not allocate a unique inflight sampler snapshot name")

    async def _publish_serverless_with_version_retry(self, model_path: str, version: int) -> int:
        for _ in range(4):
            try:
                await self._publish_inflight_weights_serverless(model_path, version)
                return version
            except _InflightVersionConflict as exc:
                version = self._allocate_inflight_weight_version(exc.current_weight_version)
        await self._publish_inflight_weights_serverless(model_path, version)
        return version

    async def _inflight_and_get_sampling_client(
        self,
        prepared: dict[str, Any],
        *,
        retry_config: Any,
        ttl_seconds: int | None,
    ) -> FiretitanSamplingClient:
        cache_namespace = prepared["cache_namespace"]
        save_request_id = prepared["save_request_id"]
        # Enter the reserved trainer turn BEFORE taking the inflight guard so
        # concurrent submissions execute in sequence order and never deadlock
        # holding the guard while waiting on an earlier turn.
        async with self._take_turn(save_request_id), self._inflight_async_guard():
            version = self._allocate_inflight_weight_version()
            actual_name = self._new_inflight_snapshot_name(version)

            # Ephemeral inflight snapshots are always full (base) exports so
            # checkpoint retention can reclaim them without breaking an explicit chain.
            previous_saved = getattr(self, "_sampler_checkpoint_saved", False)
            try:
                saved = await self._save_sampler_snapshot(
                    actual_name,
                    resolved_checkpoint_type="base",
                    ttl_seconds=ttl_seconds,
                    request_id=save_request_id,
                    take_turn=False,
                )
                version = await self._publish_serverless_with_version_retry(saved.path, version)
            finally:
                self._sampler_checkpoint_saved = previous_saved

            # TODO(yinghan): superseded ephemeral inflight-* checkpoints are reclaimed by checkpoint
            # retention/TTL (CP default 30d) rather than deleted on publish. Follow up on eager GC once
            # the control plane enables safe sampler checkpoint deletes (samplerDeletesEnabled) with
            # read-pin/ownership checks, or set a shorter ttl_seconds on inflight saves.
            return self._create_serverless_sampling_client(
                saved.path,
                retry_config=retry_config,
                inflight=True,
                cache_namespace=cache_namespace,
                min_weight_version=version,
            )

    def _inflight_target_mode(self) -> str:
        if self._is_serverless_training():
            return "serverless"
        raise NotImplementedError(
            "save_weights_and_get_sampling_client(kind='inflight') is supported only for "
            "serverless training; use kind='snapshot' for dedicated deployments."
        )

    def _is_serverless_training(self) -> bool:
        if self.run_id is not None or getattr(self, "run_name", None) is not None:
            return True
        holder = getattr(self, "holder", None)
        if getattr(holder, "_serverless", False):
            return True
        url = getattr(self, "_training_base_url", None)
        if url is None:
            constructor_kwargs = getattr(holder, "_constructor_kwargs", None)
            if not constructor_kwargs or "base_url" not in constructor_kwargs:
                return False
            url = resolve_training_base_url(constructor_kwargs.get("base_url"))
        return str(url).rstrip("/").endswith("/training/v1/serverless")

    def _inflight_training_base_url(self) -> str:
        url = getattr(self, "_training_base_url", None)
        if not url:
            holder = getattr(self, "holder", None)
            constructor_kwargs = getattr(holder, "_constructor_kwargs", None) or {}
            url = resolve_training_base_url(constructor_kwargs.get("base_url"))
        return str(url).rstrip("/")

    def _inflight_rest_auth_kwargs(self, operation: str) -> dict[str, Any]:
        holder = getattr(self, "holder", None)
        wif_auth = getattr(self, "_workload_identity_auth", None)
        if wif_auth is None:
            wif_auth = getattr(holder, "_workload_identity_auth", None)
        if wif_auth is not None:
            return {"workload_identity": wif_auth}
        api_key = getattr(self, "_fireworks_api_key", None)
        if not api_key or api_key.startswith("tml-"):
            raise ValueError(
                f"{operation} requires a Fireworks API key. "
                "Construct FiretitanServiceClient with api_key=fw_... or set FIREWORKS_API_KEY."
            )
        return {"api_key": api_key}

    def _inflight_additional_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        for attr in ("_serverless_caller_headers", "_managed_additional_headers"):
            headers.update(getattr(self, attr, None) or {})
        if headers:
            return headers
        holder = getattr(self, "holder", None)
        constructor_kwargs = getattr(holder, "_constructor_kwargs", None) or {}
        default_headers = constructor_kwargs.get("default_headers") or {}
        return {key: value for key, value in default_headers.items() if not _is_api_key_header(key)}

    def _holder_session_id(self) -> str | None:
        holder = getattr(self, "holder", None)
        getter = getattr(holder, "get_session_id", None)
        if getter is None:
            return None
        session_id = getter()
        return session_id if isinstance(session_id, str) and session_id else None

    def _serverless_account_and_run(self, checkpoint: str) -> tuple[str | None, str | None]:
        run_name = getattr(self, "run_name", None)
        account: str | None = None
        run_id: str | None = None
        if isinstance(run_name, str):
            match = re.fullmatch(r"accounts/([^/]+)/trainingRuns/([^/]+)", run_name.strip("/"))
            if match is not None:
                account, run_id = match.group(1), match.group(2)
        if run_id is None:
            run_id = self.run_id
        parts = [part for part in checkpoint.strip("/").split("/") if part]
        if account is None and len(parts) >= 3:
            account = parts[0]
        if run_id is None and len(parts) >= 3 and parts[1].startswith("run-"):
            run_id = parts[1]
        return account, run_id

    def _serverless_sampling_model_name_for(self, model_path: str, *, inflight: bool) -> str:
        checkpoint = str(model_path).strip().strip("/").removeprefix("tinker://")
        if not checkpoint:
            raise ValueError("model_path must not be empty; pass base_model to sample base weights.")
        parsed = _parse_training_session_checkpoint_path(checkpoint)
        if parsed is not None:
            target_account, session_id, inner = parsed
            inner = (inner or "").strip("/")
            parts = [part for part in inner.split("/") if part]
            if inflight:
                run_id = parts[1] if len(parts) >= 3 and parts[1].startswith("run-") else self.run_id
                if not target_account or not run_id:
                    raise ValueError(
                        "inflight sampling requires a run-scoped checkpoint path "
                        "<account>/<run_id>/<name>; got "
                        f"{model_path!r}."
                    )
                checkpoint_path = inner if len(parts) >= 3 else f"{target_account}/{run_id}/{inner}".rstrip("/")
            else:
                checkpoint_path = inner
            sampling_model_name = (
                f"accounts/{target_account}/trainingSessions/{session_id}/checkpoints/{checkpoint_path}"
                if checkpoint_path
                else f"accounts/{target_account}/trainingSessions/{session_id}"
            )
            logger.info(f"[sampler model]: {sampling_model_name}")
            return sampling_model_name
        account, run_id = self._serverless_account_and_run(checkpoint)
        session_id = self._holder_session_id()
        if not account or not session_id:
            raise ValueError(
                "serverless sampling requires a resolvable Fireworks account id and a training "
                "session; pass model_path as accounts/<account>/trainingSessions/<ts>/checkpoints/<ckpt> "
                "to target an existing session's rollout host."
            )
        parts = [part for part in checkpoint.split("/") if part]
        if inflight:
            if not run_id:
                raise ValueError(
                    "inflight sampling requires a run-scoped checkpoint path "
                    f"<account>/<run_id>/<name>; got {model_path!r}."
                )
            checkpoint = checkpoint if len(parts) >= 3 else f"{account}/{run_id}/{checkpoint}"
        sampling_model_name = f"accounts/{account}/trainingSessions/{session_id}/checkpoints/{checkpoint}"
        logger.info(f"[sampler model]: {sampling_model_name}")
        return sampling_model_name

    def _create_serverless_sampling_client(
        self,
        model_path: str,
        retry_config: Any = None,
        *,
        inflight: bool = False,
        cache_namespace: str | None = None,
        min_weight_version: int | None = None,
    ) -> FiretitanSamplingClient:
        if retry_config is not None:
            logger.warning("retry_config is currently ignored by FiretitanSamplingClient")
        base_url = self._inflight_training_base_url()
        if not base_url.endswith("/training/v1/serverless"):
            raise ValueError(
                "serverless sampling requires FiretitanServiceClient base_url to end with "
                f"/training/v1/serverless; got {base_url!r}."
            )
        model = self._serverless_sampling_model_name_for(model_path, inflight=inflight)
        sampler = FiretitanSamplingClient.create(
            inference_url=base_url,
            model=model,
            **self._inflight_rest_auth_kwargs("serverless sampling"),
            additional_headers=self._inflight_additional_headers(),
            cache_namespace=cache_namespace,
            min_weight_version=min_weight_version,
            inflight=inflight,
        )
        self._bind_replay_store(sampler.deployment_sampler)
        return sampler

    def _sampling_client_for_snapshot(self, model_path: str, retry_config: Any) -> FiretitanSamplingClient:
        if getattr(self, "_sampler_backend", None) is not None or not self._is_serverless_training():
            return self.create_sampling_client(model_path, retry_config=retry_config)
        return self._create_serverless_sampling_client(model_path, retry_config=retry_config)

    async def _publish_inflight_weights_serverless(self, model_path: str, version: int) -> None:
        base_url = self._inflight_training_base_url()
        if not base_url.endswith("/training/v1/serverless"):
            raise ValueError(
                "serverless inflight publication requires FiretitanServiceClient base_url to end with "
                f"/training/v1/serverless; got {base_url!r}."
            )
        checkpoint = str(model_path).strip().strip("/").removeprefix("tinker://")
        parsed = _parse_training_session_checkpoint_path(checkpoint)
        if parsed is not None and parsed[2]:
            checkpoint = parsed[2].strip("/")
        session_id = self._holder_session_id()
        if not session_id:
            raise ValueError("serverless inflight publication requires a training session id")
        # The gateway routes publish_inflight_weights by session_id like
        # create_sampling_session and validates model_path ownership.
        body = {
            "session_id": session_id,
            "model_path": checkpoint,
            "weight_version": version,
        }
        auth = self._inflight_rest_auth_kwargs("inflight weight publication")
        additional_headers = self._inflight_additional_headers()

        def _post() -> Any:
            with _RestClient(**auth, base_url=base_url, additional_headers=additional_headers) as rest:
                return rest._post(INFLIGHT_PUBLISH_WEIGHTS_PATH, json=body)

        response = await asyncio.to_thread(_post)
        if response.status_code == 409:
            current: Any = None
            try:
                current = json.loads(response.text).get("current_weight_version")
            except (TypeError, ValueError, AttributeError):
                current = None
            if isinstance(current, int) and not isinstance(current, bool):
                raise _InflightVersionConflict(
                    current,
                    f"Failed to publish inflight weights (409): {response.text}",
                )
        if response.status_code >= 400:
            raise RuntimeError(f"Failed to publish inflight weights ({response.status_code}): {response.text}")

    def create_sampling_client(
        self,
        model_path: str,
        retry_config=None,
    ) -> FiretitanSamplingClient:
        """Return a Tinker-shaped sampler for the attached deployment.

        ``model_path`` must be a snapshot identity returned by
        ``save_weights_for_sampler`` / ``save_weights_for_sampler_ext``.
        FireTitan cannot create a sampler without an SDK-managed hot-load
        deployment attached to this client.
        """
        if retry_config is not None:
            logger.warning("retry_config is currently ignored by FiretitanSamplingClient")
        sampler_backend = self._require_sampler_backend()
        if not sampler_backend.hotload_saved_snapshot(model_path):
            raise RuntimeError(f"Hotload failed for sampler snapshot {model_path!r}")
        sampler = sampler_backend.get_sampling_client()
        sampler.deployment_sampler = sampler.deployment_sampler._copy_for_r3_binding()
        sampler.deployment_sampler._r3_binding_required = False
        self._bind_replay_store(sampler.deployment_sampler)
        return sampler

    def _bind_replay_store(self, sampler: DeploymentSampler) -> None:
        self._ensure_replay_recipient()
        recipient = self.replay_recipient
        if recipient:
            sampler.negotiate_routing_matrix_format(
                self.routing_matrix_format, self.r3_store_id, replay_recipient=recipient
            )
        else:
            sampler.negotiate_routing_matrix_format(
                self.routing_matrix_format, self.r3_store_id, rollout_tokens_supported=self.rollout_tokens_supported
            )

    async def create_sampling_client_async(
        self,
        model_path: str,
        retry_config=None,
    ) -> FiretitanSamplingClient:
        return await asyncio.to_thread(
            self.create_sampling_client,
            model_path,
            retry_config=retry_config,
        )

    def get_tokenizer(self):
        """Return the HuggingFace tokenizer for this trainer's base model.

        Loads from the managed ``tokenizer_model`` name (e.g. ``"Qwen/Qwen3-1.7B"``),
        set via ``from_firetitan_config`` or service-client construction.
        Unlike Tinker's managed service, FireTitan does not resolve a tokenizer
        server-side, so ``tokenizer_model`` must be supplied.
        """
        if not self._tokenizer_model:
            raise ValueError(
                "get_tokenizer() requires a tokenizer_model. FireTitan does not "
                "resolve tokenizers server-side; pass tokenizer_model to "
                "from_firetitan_config() or service-client construction."
            )
        # lazy: tokenizer downloads are optional; transport needs no transformers.
        from transformers import AutoTokenizer

        from fireworks.training.sdk.tokenizer_compat import (
            try_load_glm54_tokenizer,
            patch_duplicate_mistral_regex_kwarg,
        )

        patch_duplicate_mistral_regex_kwarg()

        base_model = getattr(self, "_tokenizer_base_model", None)
        local_base = base_model is not None and os.path.isdir(base_model)
        base_context = None if local_base else base_model
        kimi_source = (
            KIMI_K32_FLASH_REPOSITORY
            if not os.path.isdir(self._tokenizer_model)
            and self._tokenizer_model.strip().rstrip("/").casefold() == KIMI_K32_FLASH_MODEL_NAME
            else self._tokenizer_model
        )
        if (
            is_kimi_k3_k31_model_name(base_context)
            or (local_base and is_kimi_k3_k31_tokenizer_source(base_model, local_files_only=True))
            or is_kimi_k3_k31_tokenizer_source(kimi_source)
        ):
            # Recognized reviewed Kimi K3/K3.1/K3.2 Flash data: build the id-identical
            # fast tokenizer from reviewed installed code. Checkpoint Python
            # (the auto_map TikTokenTokenizer / KimiK32FlashTokenizer) is never imported,
            # and an explicit trust_remote_code elsewhere cannot reopen it.
            # lazy: Kimi native conversion depends on optional tokenizers/transformers.
            from fireworks.training.sdk.kimi.k3 import load_native_tokenizer

            return load_native_tokenizer(kimi_source)
        independent_code_free_context = (
            is_standard_tokenizer_model_name(base_model)
            or is_code_free_model_name(base_context)
            or (local_base and requires_code_free_tokenizer_loading(base_model, local_files_only=True))
        )
        if not independent_code_free_context and (
            profile := get_k2_profile(self._tokenizer_model, base_model=base_model)
        ):
            # lazy: only selected K2 profiles need the installed tiktoken reader.
            from fireworks.training.sdk.kimi.k2 import load_k2_tokenizer

            return load_k2_tokenizer(self._tokenizer_model, profile=profile)
        if is_minimax_m2_model_name(base_model) or is_minimax_m2_tokenizer_source(self._tokenizer_model):
            # lazy: share the literal reader without sharing the sampling client's cache.
            from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import _load_minimax_tokenizer_json

            return _load_minimax_tokenizer_json(self._tokenizer_model)
        glm54_source = (
            GLM54_REPOSITORY
            if not os.path.isdir(self._tokenizer_model)
            and self._tokenizer_model.strip().rstrip("/").casefold() == GLM54_MODEL_NAME
            else self._tokenizer_model
        )
        glm54_tokenizer = try_load_glm54_tokenizer(glm54_source)
        if glm54_tokenizer is not None:
            return glm54_tokenizer
        if (
            independent_code_free_context
            or is_standard_tokenizer_model_name(base_model)
            or is_standard_tokenizer_model_name(self._tokenizer_model)
            or requires_code_free_tokenizer_loading(self._tokenizer_model)
        ):
            # Independently selected code-free context keeps checkpoint Python inert.
            return AutoTokenizer.from_pretrained(self._tokenizer_model, trust_remote_code=False)
        return AutoTokenizer.from_pretrained(self._tokenizer_model)

    def create_base_training_client(
        self,
        base_model: str,
        user_metadata: dict[str, str] | None = None,
    ) -> "FiretitanTrainingClient":
        """Create a frozen base-only reference model on this training session."""
        return _create_base_only_training_client(
            self.holder,
            base_model,
            user_metadata,
            request_type="CreateBaseModel",
        )

    def save_state(
        self,
        name: str,
        ttl_seconds: int | None = None,
        overwrite: bool = False,
        *,
        timeout: float | None = None,
    ):
        """Save model weights to persistent storage (DCP checkpoint).

        Overrides the base ``save_state`` to add checkpoint-name reuse
        detection and a compatibility ``timeout`` keyword used by older
        cookbook helpers.

        Warns if ``name`` was already used for a DCP checkpoint in this
        session, then delegates to the parent implementation. The returned
        checkpoint path is authoritative; the name is not a persistent alias.

        When ``timeout`` is provided, this method blocks on the returned
        future before returning it. This preserves the original return type
        while supporting call sites that expect ``save_state(name, timeout=...)``
        to wait for completion.
        """
        _reject_checkpoint_ttl(ttl_seconds)
        if overwrite:
            raise NotImplementedError(
                "FiretitanTrainingClient.save_state(overwrite=True) is not supported. "
                "Use a new checkpoint name instead."
            )
        if name and not _CHECKPOINT_DNS_LABEL_RE.fullmatch(name):
            raise ValueError(
                "Checkpoint name must be 1-63 lowercase letters, digits, or hyphens "
                "and start and end with a letter or digit."
            )
        self._warn_if_name_reused(name, self._saved_state_names, "DCP")
        self._saved_state_names.add(name)
        future = super().save_state(name, ttl_seconds=ttl_seconds, overwrite=overwrite)
        if timeout is not None:
            future.result(timeout=timeout)
        return future

    async def save_state_async(
        self,
        name: str,
        ttl_seconds: int | None = None,
        overwrite: bool = False,
    ):
        return self.save_state(name, ttl_seconds=ttl_seconds, overwrite=overwrite)

    def load_state(
        self,
        path: str,
        weights_access_token: str | None = None,
    ):
        if weights_access_token is not None:
            raise NotImplementedError(
                "FiretitanTrainingClient.load_state(weights_access_token=...) is not supported. "
                "Load checkpoints that are accessible to the current Fireworks API key."
            )
        return super().load_state(
            _validate_checkpoint_ref(path),
            weights_access_token=weights_access_token,
        )

    async def load_state_async(
        self,
        path: str,
        weights_access_token: str | None = None,
    ):
        return self.load_state(path, weights_access_token=weights_access_token)

    def load_state_with_optimizer(
        self,
        path: str,
        weights_access_token: str | None = None,
    ):
        if weights_access_token is not None:
            raise NotImplementedError(
                "FiretitanTrainingClient.load_state_with_optimizer(weights_access_token=...) is not supported. "
                "Load checkpoints that are accessible to the current Fireworks API key."
            )
        return super().load_state_with_optimizer(
            _validate_checkpoint_ref(path),
            weights_access_token=weights_access_token,
        )

    async def load_state_with_optimizer_async(
        self,
        path: str,
        weights_access_token: str | None = None,
    ):
        return self.load_state_with_optimizer(path, weights_access_token=weights_access_token)

    @_admit_call
    def load_adapter(self, adapter_path: str) -> APIFuture[LoadAdapterResponse]:
        """Load HF PEFT adapter weights into a LoRA training session (weights-only).

        ``adapter_path`` must be a promoted PEFT Model resource name
        (``accounts/<account>/models/<name>``).
        """
        adapter_path = _validate_adapter_model_resource(adapter_path or "")

        request_id = self._get_request_id()

        async def _load_adapter_async():
            start = time.time()
            body = {
                "adapter_path": adapter_path,
                "model_id": self._guaranteed_model_id(),
                "seq_id": request_id + 1,
            }

            async def _send():
                async def v1():
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.post(
                            "/api/v1/load_adapter",
                            body=body,
                            cast_to=types.UntypedAPIFuture,
                            options={"max_retries": 0},
                        )

                return await self._submit_on_wire(
                    v1,
                    "load_adapter",
                    lambda: wire_codec.encode_load_adapter(seq_id=request_id + 1, adapter_path=adapter_path),
                    max_retries=0,
                )

            async with self._take_turn(request_id):
                future = await self.holder.execute_with_retries(_send)
            return await _APIFuture(
                LoadAdapterResponse,
                self.holder,
                future,
                request_start_time=start,
                request_type="LoadAdapter",
                queue_state_observer=self._queue_state_logger,
            )

        return self._submit_operation(_load_adapter_async())


# -- FiretitanServiceClient ----------------------------------------------------


class FiretitanServiceClient(ServiceClient):
    """ServiceClient that can create full-param (no LoRA) training clients.

    Managed instances are lazy: they do not create a native holder until the
    SDK has provisioned or reattached a FireTitan trainer endpoint.

    Each training client automatically selects optimized requests when its
    model-creation response advertises ``comms="v2"``. Older trainers retain
    the legacy request path. Inspect ``training_client.comms`` for the selected version.

    ``release_channel`` selects an authorized serverless training session release. When omitted,
    an explicit default header or ``FIREWORKS_TRAINING_RELEASE_CHANNEL`` is used.
    Pass an empty string for the default release. Dedicated clients ignore the
    environment setting and reject an explicit nonempty selection.
    """

    def __init__(
        self,
        *args: Any,
        api_key: str | None = None,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        release_channel: str | None = None,
        **kwargs: Any,
    ) -> None:
        if release_channel is not None and not isinstance(release_channel, str):
            raise ValueError("release_channel must be a string or None")
        if api_key is not None and workload_identity is not None:
            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        project_id = kwargs.get("project_id", args[1] if len(args) > 1 else None)
        if project_id is not None:
            raise NotImplementedError(
                "Fireworks training does not support Tinker project assignment. "
                "Use Fireworks account and trainer identifiers."
            )
        self._managed_config = kwargs.pop("managed_config", None)
        managed_base_url = kwargs.pop("managed_base_url", None)
        constructor_base_url = kwargs.get("base_url")
        self._managed_base_url = managed_base_url or _fireworks_base_url(constructor_base_url)
        self._managed_inference_url = kwargs.pop("managed_inference_url", None)
        self._managed_hotload_api_url = kwargs.pop("managed_hotload_api_url", None)
        self._managed_additional_headers = kwargs.pop(
            "managed_additional_headers",
            None,
        )
        self._managed_verify_ssl = kwargs.pop("managed_verify_ssl", None)
        self._managed_handle: Any | None = None
        self._managed_lifecycle_lock = threading.RLock()
        self._service_closed = False
        self._workload_identity_auth: WorkloadIdentityAuth | None = None
        if workload_identity is not None:
            self._fireworks_api_key: str | None = None
            wif_base_url = (
                constructor_base_url or self._managed_base_url
                if self._managed_config is not None or managed_base_url is not None
                else str(resolve_training_base_url(constructor_base_url))
            )
            self._workload_identity_auth = resolve_workload_identity_auth(
                workload_identity,
                base_url=wif_base_url,
            )
            api_key = None
        else:
            api_key = _fireworks_api_key(api_key)
            self._fireworks_api_key = api_key if api_key and not api_key.startswith("tml-") else None
        self._created_training_configs: set[_TrainingKey] = set()
        self._training_clients: list[FiretitanTrainingClient] = []
        self._created_base_model = False
        self._allow_duplicate_training_configs = False
        self._sampler_backend: Any | None = None
        self._reference_handle: Any | None = None
        # Separate frozen reference trainers this service provisioned and owns
        # (full-param / explicit reference shape). Torn down on close().
        self._owned_reference_handles: list[Any] = []
        self._reference_handles_by_rank: dict[int, Any] = {}
        self._owned_inference_deployments: list[tuple[DeploymentManager, str, DeploymentCleanupOnClose]] = []
        self._default_user_metadata: dict[str, str] | None = kwargs.get("user_metadata")

        if self._managed_config is not None:
            if release_channel:
                raise ValueError("release_channel is only supported for serverless training")
            return

        self._training_base_url = str(resolve_training_base_url(constructor_base_url))
        serverless = self._training_base_url.rstrip("/").endswith("/training/v1/serverless")
        if release_channel and not serverless:
            raise ValueError("release_channel is only supported for serverless training")
        self._default_training_tier: TrainingTier | None = None
        if serverless:
            headers = dict(kwargs.get("default_headers") or {})
            channel_header_names = [
                name for name in headers if name.lower() == TRAINING_RELEASE_CHANNEL_HEADER.lower()
            ]
            if release_channel is None and not channel_header_names:
                release_channel = os.environ.get(TRAINING_RELEASE_CHANNEL_ENV)
            if release_channel is not None:
                for name in channel_header_names:
                    del headers[name]
                if release_channel:
                    headers[TRAINING_RELEASE_CHANNEL_HEADER] = release_channel
            for name in (*headers, *(self._managed_additional_headers or {})):
                if name.lower() == TRAINING_TIER_HEADER.lower():
                    raise ValueError(
                        f"Select the tier with training_tier= or {TRAINING_TIER_ENV}, not a {TRAINING_TIER_HEADER} header"
                    )
            self._default_training_tier = _training_tier(TRAINING_TIER_ENV, os.environ.get(TRAINING_TIER_ENV) or None)
            kwargs["default_headers"] = headers
        self._serverless_caller_headers = _serverless_caller_headers(kwargs.get("default_headers"))
        if self._workload_identity_auth is not None:
            kwargs.setdefault("_client_config", dict(FIRETITAN_TINKER_CLIENT_CONFIG))
            super().__init__(
                *args,
                api_key=None,
                workload_identity=self._workload_identity_auth,
                **kwargs,
            )
            return
        if self._fireworks_api_key is not None:
            headers = dict(kwargs.pop("default_headers", None) or {})
            headers.setdefault("X-API-Key", self._fireworks_api_key)
            kwargs["default_headers"] = headers
            kwargs.setdefault("_client_config", dict(FIRETITAN_TINKER_CLIENT_CONFIG))
        super().__init__(*args, api_key=api_key, **kwargs)

    @property
    def default_training_tier(self) -> TrainingTier | None:
        """``FIREWORKS_TRAINING_TIER`` for new runs, or None to use the server default (paid)."""
        return getattr(self, "_default_training_tier", None)

    def _user_metadata(
        self,
        user_metadata: dict[str, str] | None,
    ) -> dict[str, str] | None:
        return user_metadata if user_metadata is not None else self._default_user_metadata

    @classmethod
    def from_reserved_training_session(
        cls,
        name: str,
        *,
        expected_display_name: str,
        api_key: str | None = None,
        base_url: str | None = None,
        additional_headers: dict[str, str] | None = None,
    ) -> FiretitanServiceClient:
        """Open a freshly reserved, exclusively owned serverless session.

        Reserve the session with ``FireworksClient.reserve_training_session``
        after persisting its ID and ownership marker. Hold an exclusive lease
        from reservation through the first model creation. This factory checks
        the account, marker and unbound state before starting client counters at
        zero. It must never be used to reattach a bound session or reset its
        sequence numbers; recover training into a new session from a checkpoint.

        Closing the returned service stops local clients and heartbeats. Session
        deletion and checkpoint retention remain the caller's responsibility.
        """
        if not isinstance(expected_display_name, str) or not expected_display_name.strip():
            raise ValueError("expected_display_name must be a nonempty ownership marker")
        key = _fireworks_api_key(api_key)
        if not key:
            raise ValueError("A Fireworks API key is required to open a reserved training session")
        root = _fireworks_api_root_url(base_url)
        # lazy: keep platform-client construction out of SDK module import.
        from fireworks.training.sdk.fireworks_client import FireworksClient

        with FireworksClient(api_key=key, base_url=root, additional_headers=additional_headers) as client:
            session = client.get_training_session(name)
            account = client.account_id
        if session is None:
            raise ValueError("Reserved training session does not exist")
        if session.get("displayName") != expected_display_name:
            raise ValueError("Reserved training session ownership marker does not match")
        if session.get("baseModel") or session.get("state") not in (
            None,
            "TRAINING_SESSION_STATE_UNSPECIFIED",
        ):
            raise ValueError("Only a fresh unbound training session can start new client counters")
        service = cls(
            api_key=key,
            base_url=root + "/training/v1/serverless",
            default_headers=additional_headers or {},
            managed_additional_headers=additional_headers,
            session_id=name.rsplit("/", 1)[-1],
            _reserved_session=True,
        )
        service._cp_account_id = account
        return service

    def get_telemetry(self):
        if not hasattr(self, "holder"):
            return None
        return super().get_telemetry()

    def create_rest_client(self):
        endpoint = getattr(self, "_training_base_url", "").rstrip("/")
        return RestClient(
            getattr(self, "holder", None),
            serverless=endpoint.endswith("/training/v1/serverless"),
        )

    def _current_session_id(self) -> Any:
        """The serverless session id this service is bound to, or None (managed /
        dedicated services have no holder; an unconnected service has no session
        yet)."""
        if not hasattr(self, "holder"):
            return None
        return self.holder.get_session_id()

    @property
    def training_session_id(self) -> str | None:
        """The CP serverless training session id (``ts-<hex>``) this service owns,
        or None for non-serverless services / before the session is created.

        One service owns one session; the many models created on it are separate
        runs (see ``FiretitanTrainingClient.run_id``).
        """
        session_id = self._current_session_id()
        return session_id if _is_serverless_session_id(session_id) else None

    @property
    def training_session_name(self) -> str | None:
        """Full CP resource name (``accounts/<a>/trainingSessions/<ts-id>``) of the
        session this service owns, for CP ops (GetTrainingSession, checkpoint
        list/promote, DeleteTrainingSession). None for non-serverless services."""
        return self._serverless_training_session_name(self._current_session_id())

    def _reports_client_metrics(self) -> bool:
        """Whether this service should append script metrics to its trainer job.

        A serverless session shares one trainer, so its loss does not belong on
        that job. A managed SFT or DPO job already records metrics on the
        parent; the child trainer is marked with ``managed_by``. A customer
        RLOR job has neither.
        """
        if self.training_session_id is not None:
            return False
        config = getattr(self, "_managed_config", None)
        managed_by = getattr(config, "managed_by", None)
        return not (isinstance(managed_by, str) and managed_by)

    def log_training_metrics(self, record: dict[str, Any]) -> None:
        """Append one training-script metric record onto a customer RLOR job.

        Serverless sessions and managed child trainers return without writing.
        ``record`` is the dictionary ``log_metrics`` already sends to W&B,
        including ``step``.
        """
        if not self._reports_client_metrics():
            return
        step = record.get("step")
        if isinstance(step, bool) or not isinstance(step, (int, float)):
            raise ValueError("metric record is missing a numeric step")
        metrics: dict[str, float] = {}
        for key, value in record.items():
            if key in {"step", "session_id"}:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            number = float(value)
            if not math.isfinite(number):
                continue
            metrics[str(key)] = number
        if not metrics:
            return
        if not self._fireworks_api_key and getattr(self, "_workload_identity_auth", None) is None:
            raise RuntimeError("Cannot report training metrics without a Fireworks API key")
        # lazy: fireworks_client imports the service client
        from fireworks.training.sdk.fireworks_client import FireworksClient

        with FireworksClient(
            **self._rest_auth_kwargs("reporting training metrics"),
            base_url=_fireworks_api_root_url(getattr(self, "_managed_base_url", None)),
            additional_headers=getattr(self, "_managed_additional_headers", None),
        ) as fw_client:
            # "unset" is the missing-cache sentinel from getattr, not an account id.
            # Dedicated trainers usually have not called _resolved_account_id yet.
            cached = getattr(self, "_cp_account_id", "unset")
            if cached == "unset":
                # One attempt. The default account lookup retries for five
                # minutes, which would stall the training step.
                account = fw_client._resolve_account_id(max_wait_time=0)
                self._cp_account_id = account
            else:
                account = cached
            if not isinstance(account, str) or not account:
                raise RuntimeError("Cannot report training metrics without a resolved account id")
            name = f"accounts/{account}/rlorTrainerJobs/{self.trainer_job_id}"
            body_record: dict[str, Any] = {"step": int(step), "metrics": metrics}
            session_id = record.get("session_id")
            if isinstance(session_id, str) and session_id:
                body_record["session_id"] = session_id
            fw_client.log_rlor_trainer_job_metrics(name, [body_record])

    def delete_training_session(self) -> None:
        """Close this service's serverless training session, releasing its
        concurrent-run quota slot immediately. No-op for non-serverless
        services; idempotent server-side. The trainer reclaims the session's
        LoRA state asynchronously via idle expiry."""
        session_id = self.training_session_id
        if session_id is None:
            return
        if not self._fireworks_api_key and getattr(self, "_workload_identity_auth", None) is None:
            raise RuntimeError(
                f"Cannot resolve the account for training session {session_id!r}; the service has no API key."
            )
        from fireworks.training.sdk.fireworks_client import FireworksClient

        with FireworksClient(
            **self._rest_auth_kwargs("deleting a training session"),
            base_url=_fireworks_api_root_url(getattr(self, "_managed_base_url", None)),
            additional_headers=getattr(self, "_managed_additional_headers", None),
        ) as fw_client:
            # The cached lookup degrades to None on a transient failure; retry
            # here so cleanup surfaces the real error instead of skipping.
            account = self._resolved_account_id() or fw_client.account_id
            fw_client.delete_training_session(f"accounts/{account}/trainingSessions/{session_id}")

    def _enable_serverless_supervised_409_retry(self) -> None:
        """Private SFT/DPO serverless opt-in for capacity-409 retrieve retries.

        The transport layer has no intrinsic job-type fact. The cookbook's
        SFT/DPO serverless setup and standalone examples call this named seam
        before creating or resuming a training client; every future on this
        holder is then eligible.
        Other serverless workloads remain fatal on retrieve-path 409.
        """
        if not hasattr(self, "holder"):
            raise RuntimeError("Cannot enable supervised 409 retry before the service holder exists")
        _mark_serverless_supervised_409_retry(self.holder)

    def _resolved_account_id(self) -> str | None:
        """The Fireworks account id, resolved once and cached, or ``None`` if it
        can't be resolved without an extra control-plane round-trip.

        The durable handles are the ids (``training_session_id`` / ``run_id``),
        which are always available with no I/O; the account is needed only to
        *qualify* them into full resource names, so this is best-effort and
        degrades to ``None`` rather than failing the caller. Resolved via a
        Fireworks REST client; cached across calls.
        """
        cached = getattr(self, "_cp_account_id", "unset")
        if cached != "unset":
            return cached
        # Resolve into a local and publish the cache exactly once, with the final
        # value — never an in-progress None. Otherwise a concurrent caller could
        # observe the transient None (a terminal value here), skip its own lookup,
        # and bake run_name=None into a client created mid-resolution. Worst case
        # two threads both resolve (idempotent, same answer); never a premature None.
        account: str | None = None
        api_key = getattr(self, "_fireworks_api_key", None)
        wif_auth = getattr(self, "_workload_identity_auth", None)
        if api_key or wif_auth is not None:
            try:
                from fireworks.training.sdk.fireworks_client import FireworksClient

                base_url = _fireworks_api_root_url(getattr(self, "_managed_base_url", None))
                account = FireworksClient(
                    api_key=api_key,
                    workload_identity=wif_auth,
                    base_url=base_url,
                    additional_headers=getattr(self, "_managed_additional_headers", None),
                ).account_id
            except Exception:
                # Possibly transient: leave the cache unset so a later call retries.
                return None
        self._cp_account_id = account
        return account

    def _serverless_training_session_name(self, session_id: Any) -> str | None:
        """Full CP resource name (``accounts/<a>/trainingSessions/<ts-id>``) for a
        serverless training session, or ``None`` for non-serverless ids / when the
        account can't be resolved (use ``training_session_id`` + your account)."""
        if not _is_serverless_session_id(session_id):
            return None
        account = self._resolved_account_id()
        return f"accounts/{account}/trainingSessions/{session_id}" if account else None

    def _serverless_run_name(self, model_id: Any) -> str | None:
        """Full CP resource name (``accounts/<a>/trainingRuns/<run_id>``) for a
        run-scoped model, or ``None`` for non-run-scoped ids (base-only) / when the
        account can't be resolved (use ``run_id`` + your account)."""
        run_id = _run_id_from_model_id(model_id)
        if run_id is None:
            return None
        account = self._resolved_account_id()
        return f"accounts/{account}/trainingRuns/{run_id}" if account else None

    def _serverless_sampling_model_name(self, model_path: str) -> str:
        # the model_path here is expected in the format of "account_id/run-abc.../step-1-test1234" which is returned from the trainer side
        checkpoint = str(model_path).strip().strip("/")
        session_id = self.training_session_id
        account = None

        # A model_path that names a training session targets that session's
        # rollout-host route directly. This is the standalone sampling path: a
        # fresh service (e.g. a per-activity harness process) can sample an
        # existing session's checkpoints without calling create_model, and so
        # without consuming a concurrent-training-run slot.
        parsed = _parse_training_session_checkpoint_path(checkpoint)
        if parsed is not None:
            target_account, target_session_id, target_checkpoint = parsed
            account = target_account
            session_id = target_session_id
            checkpoint = target_checkpoint or ""
        if account is None:
            # Only look the account up when the path does not name it.
            account = self._resolved_account_id()

        if account is None or session_id is None:
            raise ValueError(
                "serverless sampling requires a resolvable Fireworks account id and a training "
                "session; pass model_path as accounts/<account>/trainingSessions/<ts>/checkpoints/<ckpt> "
                "to target an existing session's rollout host."
            )

        if checkpoint:
            sampling_model_name = f"accounts/{account}/trainingSessions/{session_id}/checkpoints/{checkpoint}"
        else:
            # No checkpoints segment: the rollout host serves the base weights
            # of the targeted session.
            sampling_model_name = f"accounts/{account}/trainingSessions/{session_id}"
        logger.info(f"[sampler model]: {sampling_model_name}")
        return sampling_model_name

    def _serverless_base_sampling_model_name(self) -> str:
        # No checkpoints segment: the rollout host serves the base model.
        session_id = self.training_session_id
        account = self._resolved_account_id()
        if account is None or session_id is None:
            raise ValueError(
                "serverless base-model sampling requires a resolvable Fireworks "
                "account id and a bound training session."
            )
        sampling_model_name = f"accounts/{account}/trainingSessions/{session_id}"
        logger.info(f"[sampler model (base-only)]: {sampling_model_name}")
        return sampling_model_name

    def _samples_remote_target(self, model: Any) -> bool:
        """Whether a serverless sampler model name targets a standalone
        sampler route or a training session other than this service's own."""
        if not isinstance(model, str):
            return False
        if "/trainingSamplers/" in model:
            return True
        _, sep, rest = model.partition("/trainingSessions/")
        if not sep:
            return False
        return rest.split("/", 1)[0] != self.training_session_id

    def _session_has_model(self) -> bool:
        """Whether this service created a model, which gives its session a
        rollout-host route."""
        return bool(getattr(self, "_training_clients", None)) or getattr(self, "_created_base_model", False)

    def _owns_serverless_run(self, run_id: str) -> bool:
        """Whether a training client created on this service owns ``run_id``,
        so its checkpoints are reachable through this service's session route."""
        return any(client.run_id == run_id for client in getattr(self, "_training_clients", []))

    def _samples_checkpoint_through_session(self, checkpoint: str) -> bool:
        """Whether ``checkpoint`` routes through a session route rather than a
        standalone sampler route."""
        if _parse_training_session_checkpoint_path(checkpoint) is not None:
            return True
        parts = checkpoint.split("/")
        if len(parts) < 3:
            # A short session-relative name only resolves on this service's own session.
            return self._session_has_model()
        return self._owns_serverless_run(parts[1])

    def _standalone_sampler_account(self) -> str:
        account = self._resolved_account_id()
        if account is None:
            raise ValueError("standalone serverless sampling requires a resolvable Fireworks account id.")
        return account

    def _standalone_checkpoint_sampling_model_name(self, checkpoint: str) -> tuple[str, str]:
        """Model name and source run for sampling a saved checkpoint with no
        training session: ``checkpoint`` is the ``<account>/<run_id>/<name>``
        path ``save_weights_for_sampler`` returns."""
        parts = checkpoint.split("/")
        if (
            len(parts) < 3
            or not _CHECKPOINT_RUN_ID_RE.fullmatch(parts[1])
            or not all(_CHECKPOINT_DNS_LABEL_RE.fullmatch(part) for part in parts)
        ):
            raise ValueError(
                f"model_path {checkpoint!r} must be a sampler checkpoint path <account>/<run_id>/<name> "
                "as returned by save_weights_for_sampler."
            )
        account = self._standalone_sampler_account()
        if parts[0] != account:
            raise ValueError(
                f"model_path {checkpoint!r} belongs to account {parts[0]!r}; this service's API key is for {account!r}."
            )
        model = f"accounts/{account}/trainingSamplers/checkpoints/{checkpoint}"
        training_run = f"accounts/{account}/trainingRuns/{parts[1]}"
        return model, training_run

    def _serverless_sampling_headers(self) -> dict[str, str]:
        """Headers for every serverless sampling request (route bind and
        completions): the training holder's headers plus managed routing headers."""
        return {
            **(getattr(self, "_serverless_caller_headers", None) or {}),
            **(getattr(self, "_managed_additional_headers", None) or {}),
        }

    def _bind_standalone_sampler_route(
        self,
        serverless_base_url: str,
        *,
        base_model: str | None = None,
        training_run: str | None = None,
    ) -> None:
        """Have the gateway write the route a standalone sampler needs. This
        creates no training run and uses no concurrent-training-run quota."""
        body = {"base_model": base_model} if base_model is not None else {"training_run": training_run}
        with _RestClient(
            **self._rest_auth_kwargs("serverless sampling"),
            base_url=serverless_base_url,
            additional_headers=self._serverless_sampling_headers(),
        ) as rest:
            response = rest._post("/api/v1/create_sampling_route", json=body)
        if response.status_code != 200:
            raise RuntimeError(
                f"Failed to create a standalone serverless sampler route ({response.status_code}): {response.text}"
            )

    def _server_capabilities_source(self) -> ServiceClient:
        if not hasattr(self, "holder"):
            handle = self._managed_handle
            if handle is None:
                raise NotImplementedError(
                    "Server capabilities are available after creating a dedicated training client. "
                    "Model-creation responses describe the selected model's supported features."
                )
            return handle.service_client
        if self._training_base_url.rstrip("/").endswith("/training/v1/serverless"):
            raise NotImplementedError(
                "Serverless endpoints do not expose server-wide capabilities. "
                "Use the selected training client's model-creation capabilities."
            )
        return self

    def get_server_capabilities(self) -> types.GetServerCapabilitiesResponse:
        return ServiceClient.get_server_capabilities(self._server_capabilities_source())

    async def get_server_capabilities_async(
        self,
    ) -> types.GetServerCapabilitiesResponse:
        return await ServiceClient.get_server_capabilities_async(self._server_capabilities_source())

    async def _custom_loss_graph_support(self) -> bool | None:
        if not self.holder._serverless:
            return await super()._custom_loss_graph_support()
        # Serverless has no server-wide capability endpoint. A session's route binds one
        # trainer, and every training client created in this session (and therefore the
        # create_custom_loss session route) targets it; the newest non-unloading client
        # reports that trainer's capability. None means the trainer never advertised it.
        for client in reversed(self._training_clients):
            if not client._unloading:
                supported = client.supports_custom_loss_graph
                if supported is None and getattr(getattr(client, "_wire_state", None), "wire", None) == "v1":
                    # The model's own negotiation proved this trainer is Training API v1 only.
                    return False
                return supported
        return None

    def _custom_loss_source(self) -> ServiceClient:
        if not hasattr(self, "holder"):
            handle = self._managed_handle
            if handle is None:
                raise RuntimeError(
                    "create_custom_loss requires an active training client in managed mode; "
                    "call create_training_client first"
                )
            return handle.service_client
        return self

    def create_custom_loss(
        self, fn: Any, input_ranks: Mapping[str, types.CustomLossInputRank]
    ) -> APIFuture[types.LossHandle]:
        return ServiceClient.create_custom_loss(self._custom_loss_source(), fn, input_ranks)

    async def create_custom_loss_async(
        self, fn: Any, input_ranks: Mapping[str, types.CustomLossInputRank]
    ) -> types.LossHandle:
        return await ServiceClient.create_custom_loss_async(self._custom_loss_source(), fn, input_ranks)

    @classmethod
    def from_firetitan_config(
        cls,
        *,
        api_key: str | None = None,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        managed_config=None,
        base_url: str | None = None,
        inference_url: str | None = None,
        hotload_api_url: str | None = None,
        additional_headers: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        user_metadata: dict[str, str] | None = None,
        project_id: str | None = None,
        **managed_config_kwargs,
    ) -> "FiretitanServiceClient":
        """Create a lazy SDK-managed FireTitan service client for recipes.

        Pass ``reset_prompt_cache="all"``, ``"new_session"`` (default), or
        ``"none"`` as a managed config keyword to control future-request prefix
        reuse across sampler hotloads.
        """
        if api_key is not None and workload_identity is not None:
            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        if workload_identity is None:
            api_key = _fireworks_api_key(api_key)
        base_url = _fireworks_base_url(base_url)
        if managed_config is None:
            managed_config = _managed_config_from_kwargs(managed_config_kwargs)
        elif managed_config_kwargs:
            raise ValueError("Pass either managed_config or managed config keyword arguments, not both")

        return cls(
            base_url=base_url,
            api_key=api_key,
            workload_identity=workload_identity,
            managed_config=managed_config,
            managed_base_url=base_url,
            managed_inference_url=inference_url,
            managed_hotload_api_url=hotload_api_url,
            managed_additional_headers=additional_headers,
            managed_verify_ssl=verify_ssl,
            user_metadata=user_metadata,
            project_id=project_id,
        )

    def _ensure_managed_lifecycle_state(self) -> Any:
        """Initialize lifecycle state for test/compat instances that bypassed ``__init__``."""
        lifecycle_lock = getattr(self, "_managed_lifecycle_lock", None)
        if lifecycle_lock is None:
            lifecycle_lock = threading.RLock()
            self._managed_lifecycle_lock = lifecycle_lock
        if not hasattr(self, "_service_closed"):
            self._service_closed = False
        if not hasattr(self, "_managed_handle"):
            self._managed_handle = None
        return lifecycle_lock

    def _ensure_managed_handle(
        self,
        *,
        user_metadata: dict[str, str] | None = None,
    ) -> Any:
        """Provision (once) and return the SDK-managed trainer/deployment handle.

        Returns ``None`` for a non-managed service. A managed service provisions
        exactly one trainer/deployment from its immutable ``_managed_config``, so
        the handle is cached on first use and reused thereafter — independent of
        any call-site arguments. A conflicting model or fixed rank raises an error;
        because caching keys off nothing but the single managed config, an ignored
        override can never make a later canonical call look like a different
        training configuration.
        """
        managed_config = self._managed_config
        if managed_config is None:
            return None
        with self._ensure_managed_lifecycle_state():
            if self._service_closed:
                raise RuntimeError("FiretitanServiceClient is closed")
            if self._managed_handle is not None:
                return self._managed_handle
            if self._fireworks_api_key is None and getattr(self, "_workload_identity_auth", None) is None:
                raise ValueError(
                    "FireTitan SDK-managed Tinker compatibility requires a Fireworks API key or workload_identity. "
                    "Construct FiretitanServiceClient with api_key=fw_..., workload_identity=..., or set FIREWORKS_API_KEY."
                )
            return self._provision_managed_handle(managed_config, user_metadata=user_metadata)

    def _provision_managed_handle(
        self,
        managed_config: Any,
        *,
        user_metadata: dict[str, str] | None,
    ) -> Any:
        """Create and cache the one managed trainer/deployment handle.

        Provisions entirely from the immutable ``managed_config`` (the single
        source of truth); call-site ``base_model``/``lora_rank`` never reach here.
        """
        from fireworks.training.sdk.managed import _create_managed_tinker_client

        self._managed_handle = _create_managed_tinker_client(
            **self._rest_auth_kwargs("SDK-managed training"),
            config=managed_config,
            user_metadata=user_metadata,
            base_url=self._managed_base_url,
            inference_url=self._managed_inference_url,
            hotload_api_url=self._managed_hotload_api_url,
            additional_headers=self._managed_additional_headers,
            verify_ssl=self._managed_verify_ssl,
        )
        if self._managed_handle.sampler_backend is not None:
            self._attach_sampler_backend(self._managed_handle.sampler_backend)
        reference_handle = getattr(self._managed_handle, "reference_handle", None)
        if reference_handle is not None:
            self._reference_handle = reference_handle
            self._owned_reference_handles.append(reference_handle)
        return self._managed_handle

    def _attach_sampler_backend(self, backend: Any) -> "FiretitanServiceClient":
        """Attach SDK-owned sampler backend state to this service client."""
        self._sampler_backend = backend
        return self

    def _require_sampler_backend(self) -> Any:
        if self._sampler_backend is None:
            raise NotImplementedError(
                "FiretitanServiceClient.create_sampling_client(model_path=...) requires SDK-managed sampler state. "
                "Create the service through the FireTitan SDK Tinker compatibility path."
            )
        return self._sampler_backend

    @staticmethod
    def _require_managed_value(value: T | None, name: str) -> T:
        if value is None:
            raise RuntimeError(
                f"SDK-managed service did not resolve {name}. "
                "Create the service with FiretitanServiceClient.from_firetitan_config(...) "
                "and call create_training_client() before reading provisioned metadata."
            )
        return value

    @property
    def managed_trainer_job_id(self) -> str | None:
        if self._managed_handle is not None:
            return self._managed_handle.trainer_endpoint.job_id
        if self._managed_config is None:
            return None
        return self._managed_config.trainer_job_id

    @property
    def managed_deployment_id(self) -> str | None:
        if self._managed_handle is not None and self._managed_handle.deployment is not None:
            return self._managed_handle.deployment.deployment_id
        if self._managed_config is None:
            return None
        return self._managed_config.deployment_id

    @property
    def managed_training_profile(self) -> Any | None:
        if self._managed_handle is not None:
            return getattr(self._managed_handle, "training_profile", None)
        return None

    @property
    def managed_accelerator_type(self) -> str | None:
        profile = self.managed_training_profile
        return getattr(profile, "accelerator_type", None)

    @property
    def managed_accelerator_count(self) -> int | None:
        profile = self.managed_training_profile
        return getattr(profile, "accelerator_count", None)

    @property
    def managed_max_context_length(self) -> int | None:
        # Prefer the provisioned handle: when the recipe leaves context length
        # unset, it is resolved from the training shape during provisioning and
        # only the handle carries that resolved value (the original config still
        # reads None). Mirror managed_trainer_job_id's handle-first lookup.
        if self._managed_handle is not None and self._managed_handle.max_context_length is not None:
            return self._managed_handle.max_context_length
        if self._managed_config is None:
            return None
        return self._managed_config.max_context_length

    @property
    def managed_deployment_shape(self) -> str | None:
        if self._managed_handle is not None:
            deployment_shape = getattr(self._managed_handle, "deployment_shape", None)
            if deployment_shape is not None:
                return deployment_shape
        if self._managed_config is None:
            return None
        return self._managed_config.deployment_shape

    @property
    def trainer_job_id(self) -> str:
        """Resolved SDK-managed policy trainer job id."""
        return self._require_managed_value(self.managed_trainer_job_id, "trainer job id")

    @property
    def deployment_id(self) -> str:
        """Resolved SDK-managed hot-load deployment id."""
        return self._require_managed_value(self.managed_deployment_id, "deployment id")

    @property
    def max_context_length(self) -> int:
        """Resolved max context length from config or training shape."""
        return self._require_managed_value(self.managed_max_context_length, "max context length")

    @property
    def deployment_shape(self) -> str:
        """Resolved SDK-managed deployment shape from config or training shape."""
        return self._require_managed_value(self.managed_deployment_shape, "deployment shape")

    @property
    def training_profile(self) -> Any | None:
        """Resolved training shape profile, when a training shape is configured."""
        return self.managed_training_profile

    @property
    def accelerator_type(self) -> str | None:
        """Resolved accelerator type from the training shape profile."""
        return self.managed_accelerator_type

    @property
    def accelerator_count(self) -> int | None:
        """Resolved accelerator count from the training shape profile."""
        return self.managed_accelerator_count

    def _control_plane_client(self) -> Any:
        """Return the managed control-plane trainer client (TrainerJobManager).

        Cookbook checkpoint management (TrainingCheckpoints) treats the service
        as the authoritative control-plane lister/promoter. The actual REST
        client lives on the provisioned handle; surface it so list/promote
        delegate there instead of failing with AttributeError.
        """
        handle = self._managed_handle
        manager = getattr(handle, "trainer_manager", None) if handle is not None else None
        if manager is None:
            raise RuntimeError(
                "Control-plane checkpoint operations require a provisioned trainer. "
                "Call create_training_client() before listing or promoting checkpoints."
            )
        return manager

    def list_checkpoints(self, job_id: str, *, page_size: int = 200) -> list[dict]:
        """Control-plane checkpoint listing for a trainer job.

        Delegates to the managed TrainerJobManager (the cookbook passes the
        service as its control-plane checkpoint client). Returns the same rows
        as ``TrainerJobManager.list_checkpoints`` — sampler + DCP checkpoints
        with promotability metadata.
        """
        return self._control_plane_client().list_checkpoints(job_id, page_size=page_size)

    def promote_checkpoint(self, *, name: str, output_model_id: str, base_model: str) -> dict:
        """Promote a trainer checkpoint using its name from list_checkpoints."""
        return self._control_plane_client().promote_checkpoint(
            name=name, output_model_id=output_model_id, base_model=base_model
        )

    def close(self) -> None:
        with self._ensure_managed_lifecycle_state():
            if self._service_closed:
                return
            self._service_closed = True
        close_error: Exception | None = None

        def record_close_error(exc: Exception) -> None:
            nonlocal close_error
            if close_error is None:
                close_error = exc

        try:
            self.release_references()
        except Exception as exc:
            logger.warning("Reference cleanup failed: %s", exc)
            record_close_error(exc)

        try:
            owned_inference_deployments = getattr(self, "_owned_inference_deployments", [])
            for deploy_mgr, deployment_id, cleanup in owned_inference_deployments:
                try:
                    if cleanup == CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO:
                        deploy_mgr.scale_to_zero(deployment_id)
                    elif cleanup == CLEANUP_DEPLOYMENT_ON_CLOSE_DELETE:
                        deploy_mgr.delete(deployment_id)
                    else:
                        allowed = ", ".join(
                            [
                                CLEANUP_DEPLOYMENT_ON_CLOSE_DELETE,
                                CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO,
                            ]
                        )
                        raise ValueError(f"cleanup_on_close must be one of: {allowed}")
                except Exception as exc:
                    logger.warning("Inference deployment cleanup failed for %s: %s", deployment_id, exc)
                    record_close_error(exc)
        finally:
            getattr(self, "_owned_inference_deployments", []).clear()

        if self._managed_handle is not None:
            try:
                self._managed_handle.close()
            except Exception as exc:
                logger.warning("Managed service cleanup failed: %s", exc)
                record_close_error(exc)

        if holder := getattr(self, "holder", None):
            try:
                holder.close()
            except Exception as exc:
                logger.warning("Service holder cleanup failed: %s", exc)
                record_close_error(exc)

        if close_error is not None:
            raise close_error

    @property
    def reference_job_id(self) -> str | None:
        """Trainer job id of the separate reference trainer, or None if shared.

        Returns None when the reference reused the policy session (LoRA) or no
        reference was created. Used by recipes for run metadata.
        """
        if self._reference_handle is not None:
            return self._reference_handle.trainer_endpoint.job_id
        return None

    @property
    def reference_trainer_job_id(self) -> str | None:
        """Separate reference trainer job id; None when reference is shared."""
        return self.reference_job_id

    @property
    def reference_client_job_id(self) -> str:
        """Trainer job id used by the reference client.

        Shared LoRA references run on the policy trainer. Full-parameter
        references use a separate reference trainer, either auto-selected by the
        backend, explicitly pinned by a compatible LORA_TRAINER or FORWARD_ONLY
        shape, or reattached from an existing job. Recipes should use this for
        reference reconnect metadata.
        """
        return self.reference_job_id or self.trainer_job_id

    def release_references(self) -> None:
        """Tear down any separate reference trainers this service provisioned.

        No-op for shared-session references (nothing extra was provisioned).
        Recipes (e.g. DPO) call this to free the reference trainer as soon as
        all reference forwards finish, while policy training continues.
        """
        lifecycle_lock = getattr(self, "_managed_lifecycle_lock", None)
        if lifecycle_lock is None:
            self._release_references_locked()
            return
        with lifecycle_lock:
            self._release_references_locked()

    def _release_references_locked(self) -> None:
        while self._owned_reference_handles:
            handle = self._owned_reference_handles.pop()
            try:
                handle.close()
            except Exception as e:  # best-effort cleanup
                logger.warning("Failed to release reference trainer: %s", e)
        self._reference_handle = None
        getattr(self, "_reference_handles_by_rank", {}).clear()

    def create_training_client(
        self,
        base_model: str | None = None,
        lora_rank: int = 0,
        seed: int | None = None,
        train_mlp: bool = True,
        train_attn: bool = True,
        train_unembed: bool = True,
        lora_alpha: int | None = DEFAULT_LORA_ALPHA,
        user_metadata: dict[str, str] | None = None,
        projection_head_dim: int | None = None,
        lora_init_method: str | None = None,
        optimizer: types.OptimizerConfig | None = None,
        *,
        training_tier: TrainingTier | str | None = None,
    ) -> FiretitanTrainingClient:
        """Create a FiretitanTrainingClient (full-param or LoRA).

        ``lora_alpha`` defaults to ``DEFAULT_LORA_ALPHA`` (32) and is ignored for
        full-parameter training (``lora_rank == 0``). Pass ``None`` to let the
        backend choose its own default (``2 * lora_rank``).
        ``lora_init_method`` selects the adapter initialization for this model:
        ``"kaiming"`` (standard LoRA) or ``"nora"`` (NoRA-init: Kaiming A with
        each input column L2-normalized over the rank). ``None`` keeps the
        backend default (``"kaiming"``). Ignored for full-parameter training.
        ``optimizer`` selects AdamW (default) or DiMuon. Dedicated
        trainers must launch the same optimizer family. Managed services select
        it with ``from_firetitan_config(optimizer=DimuonOptimizerConfig())``; model clients
        inherit that choice unless explicitly supplied.
        Advanced feature: ``projection_head_dim`` adds a train-only projection
        to the dedicated trainer's language-model output contract. Its dimension
        is fixed when the service is built and sampler export is unsupported.
        """
        if optimizer is not None and not isinstance(
            optimizer, (types.AdamOptimizerConfig, types.DimuonOptimizerConfig)
        ):
            raise TypeError("optimizer requires AdamOptimizerConfig or DimuonOptimizerConfig")
        if self._managed_config is not None:
            trainer_optimizer = getattr(self._managed_config, "optimizer", None) or types.AdamOptimizerConfig()
            if optimizer is None:
                optimizer = getattr(self._managed_config, "optimizer", None)
            elif optimizer is not None and optimizer.type != trainer_optimizer.type:
                raise ValueError(
                    "Model optimizer must match optimizer selected when the managed trainer was configured"
                )
        # Single-model managed services already validated their configured model
        # topology; calls return that model and may omit its rank.
        if isinstance(optimizer, types.DimuonOptimizerConfig) and (
            self._managed_config is None or self._managed_config.max_lora_rank is not None
        ):
            if lora_rank <= 0 or not train_mlp or not train_attn or not train_unembed or projection_head_dim:
                raise ValueError("DiMuon requires LoRA with all adapter categories enabled and no projection head")
        if isinstance(projection_head_dim, bool) or (
            projection_head_dim is not None and not isinstance(projection_head_dim, int)
        ):
            raise ValueError("projection_head_dim must be a non-negative integer when set")
        if projection_head_dim == 0:
            projection_head_dim = None
        elif projection_head_dim is not None and projection_head_dim < 0:
            raise ValueError("projection_head_dim must be a non-negative integer when set")
        managed_config = self._managed_config
        training_tier = _training_tier("training_tier", training_tier)
        if training_tier is not None and (
            managed_config is not None
            or not getattr(self, "_training_base_url", "").rstrip("/").endswith("/training/v1/serverless")
        ):
            raise ValueError("training_tier is only supported for serverless training")
        if managed_config is not None and managed_config.max_lora_rank is not None:
            configured_projection_head_dim = managed_config.projection_head_dim
            if isinstance(optimizer, types.DimuonOptimizerConfig) and configured_projection_head_dim:
                raise ValueError("DiMuon does not support a managed service with a projection head")
            if projection_head_dim is not None and projection_head_dim != configured_projection_head_dim:
                raise ValueError(
                    "projection_head_dim is fixed when a managed service is configured; "
                    f"expected {configured_projection_head_dim!r}, got {projection_head_dim!r}"
                )
            resolved_base_model = base_model or managed_config.base_model
            if resolved_base_model != managed_config.base_model:
                raise ValueError(
                    f"base_model={resolved_base_model!r} does not match the managed trainer base model "
                    f"{managed_config.base_model!r}"
                )
            if not 1 <= lora_rank <= managed_config.max_lora_rank:
                raise ValueError(
                    f"lora_rank must be between 1 and max_lora_rank={managed_config.max_lora_rank}, got {lora_rank}"
                )
            with self._ensure_managed_lifecycle_state():
                if self._service_closed:
                    raise RuntimeError("FiretitanServiceClient is closed")
                managed_handle = self._ensure_managed_handle(
                    user_metadata=self._user_metadata(user_metadata),
                )
                create_model_kwargs: dict[str, Any] = {
                    "base_model": managed_config.base_model,
                    "lora_rank": lora_rank,
                    "seed": seed,
                    "train_mlp": train_mlp,
                    "train_attn": train_attn,
                    "train_unembed": train_unembed,
                    "lora_alpha": lora_alpha,
                    "lora_init_method": lora_init_method,
                    "user_metadata": self._user_metadata(user_metadata),
                }
                if optimizer is not None:
                    create_model_kwargs["optimizer"] = optimizer
                if configured_projection_head_dim is not None:
                    create_model_kwargs["projection_head_dim"] = configured_projection_head_dim
                training_client = managed_handle.service_client.create_training_client(**create_model_kwargs)
                training_client._tokenizer_model = managed_config.tokenizer_model
                training_client._tokenizer_base_model = (
                    managed_config.base_model_type
                    if is_code_free_model_name(managed_config.base_model_type)
                    else managed_config.base_model
                )
                if managed_handle.sampler_backend is not None:
                    training_client._attach_sampler_backend(managed_handle.sampler_backend)
                managed_handle.training_clients.append(training_client)
                return training_client

        if managed_config is not None:
            if base_model is not None:
                _validate_provisioning_value("base_model", base_model, managed_config.base_model)
            if lora_rank != 0 and managed_config.max_lora_rank is None:
                _validate_provisioning_value("lora_rank", lora_rank, managed_config.lora_rank)
            if projection_head_dim is not None and projection_head_dim != managed_config.projection_head_dim:
                raise ValueError(
                    "projection_head_dim is fixed when a managed service is configured; "
                    f"expected {managed_config.projection_head_dim!r}, got {projection_head_dim!r}"
                )
            if lora_init_method is not None:
                raise ValueError(
                    "lora_init_method is not supported on a managed service configured with lora_rank, "
                    "which creates its training client when provisioned; configure the service with "
                    "max_lora_rank so each create_training_client call creates its own model"
                )
        managed_handle = self._ensure_managed_handle(
            user_metadata=self._user_metadata(user_metadata),
        )
        if managed_handle is not None:
            assert managed_handle.training_client is not None
            return managed_handle.training_client

        if base_model is None:
            raise ValueError("base_model is required for a direct training client")
        run_tier = training_tier or self.default_training_tier
        run_tier_kwargs = {"extra_headers": {TRAINING_TIER_HEADER: run_tier.value}} if run_tier else {}
        effective_alpha = lora_alpha if lora_rank > 0 else None
        effective_init_method = lora_init_method if lora_rank > 0 else None
        config_key = _TrainingKey(
            base_model,
            lora_rank,
            seed,
            train_mlp,
            train_attn,
            train_unembed,
            effective_alpha,
            projection_head_dim,
            (effective_init_method or DEFAULT_LORA_INIT_METHOD) if lora_rank > 0 else None,
            optimizer.type if optimizer is not None else "adamw",
            run_tier or TrainingTier.PAID,
        )
        if config_key in self._created_training_configs and not getattr(
            self, "_allow_duplicate_training_configs", False
        ):
            raise ValueError(
                f"A training client for '{base_model}' (lora_rank={lora_rank}) "
                f"already exists on this service. Create a new "
                f"FiretitanServiceClient for a separate trainer."
            )

        session_id = self.holder.get_session_id()
        model_seq_id = self.holder.get_training_client_id()

        lora_config = types.LoraConfig(
            rank=lora_rank,
            alpha=effective_alpha,
            seed=seed,
            train_mlp=train_mlp,
            train_attn=train_attn,
            train_unembed=train_unembed,
            init_method=effective_init_method,
        )

        wire_state = model_wire_state(self.holder)

        async def _create():
            start = time.time()

            async def v1():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await client.models.create(
                        request=types.CreateModelRequest(
                            session_id=session_id,
                            model_seq_id=model_seq_id,
                            base_model=base_model,
                            lora_config=lora_config,
                            projection_head_dim=projection_head_dim,
                            user_metadata=self._user_metadata(user_metadata),
                            **({"optimizer_config": optimizer} if optimizer is not None else {}),
                        ),
                        **run_tier_kwargs,
                    )

            async def v2():
                if projection_head_dim is not None:
                    raise V2UnsupportedError("projection_head_dim is not supported by this trainer")
                request = wire_codec.encode_create_model(
                    model_seq_id=model_seq_id,
                    base_model=base_model,
                    lora_config=lora_config,
                    user_metadata=self._user_metadata(user_metadata),
                    optimizer=optimizer,
                )
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await wire.submit(client, "create_model", request, session_id=session_id, **run_tier_kwargs)

            future = await wire_state.negotiate(v1, v2)
            return await _APIFuture(
                _CreateModelResponse,
                self.holder,
                future,
                request_start_time=start,
                request_type="CreateModel",
                queue_state_observer=QueueStateLogger(
                    base_model, "Model creation", free_tier=run_tier is TrainingTier.FREE
                ),
            ).result_async()

        response = self.holder.run_coroutine_threadsafe(_create()).result()
        model_id = response.model_id
        if not getattr(self.holder, "_serverless", False):
            # A dedicated trainer resets its session-scoped custom loss registry
            # when a model is replaced; let the same loss register again.
            self.holder._clear_custom_losses()
        self._created_training_configs.add(config_key)
        logger.info(
            "Created model %s (lora_rank=%d, training_tier=%s)",
            model_id,
            lora_rank,
            run_tier.value if run_tier else "server default",
        )
        if run_tier is TrainingTier.FREE:
            logger.warning(FREE_TIER_RUN_NOTICE)

        training_client = FiretitanTrainingClient(
            holder=self.holder,
            model_seq_id=model_seq_id,
            model_id=model_id,
            lora_rank=lora_rank,
            run_name=self._serverless_run_name(model_id),
            resolve_run_name=self._serverless_run_name,
            comms=response.comms,
            r3_store_id=response.r3_store_id,
            routing_matrix_format=response.routing_matrix_format,
            supports_router_replay=getattr(response, "supports_router_replay", None),
            supports_target_logprob_support=getattr(response, "supports_target_logprob_support", None),
            supports_reinforce=getattr(response, "supports_reinforce", None),
            supports_score_centering=getattr(response, "supports_score_centering", None),
            supports_custom_loss_graph=getattr(response, "supports_custom_loss_graph", None),
            supports_mc_score_centering=getattr(response, "supports_mc_score_centering", None),
            supports_topk_score_centering=getattr(response, "supports_topk_score_centering", None),
            supports_policy_importance_sampling=getattr(response, "supports_policy_importance_sampling", None),
            supports_policy_diagnostics=getattr(response, "supports_policy_diagnostics", None),
            supports_rollout_tokens_references=getattr(response, "supports_rollout_tokens_references", None),
            supports_rdma_weight_sync=response.supports_rdma_weight_sync,
            rdma_weight_sync_enabled=response.rdma_weight_sync_enabled,
        )
        training_client._wire_state = wire_state
        training_client._queue_state_logger.free_tier = run_tier is TrainingTier.FREE
        # Serverless inflight publication needs the session's rollout-host
        # endpoint and caller headers without reaching back into the service.
        training_client._training_base_url = getattr(self, "_training_base_url", None)
        training_client._serverless_caller_headers = getattr(self, "_serverless_caller_headers", None)
        training_client._managed_additional_headers = getattr(self, "_managed_additional_headers", None)
        training_client._fireworks_api_key = getattr(self, "_fireworks_api_key", None)
        training_client._workload_identity_auth = getattr(self, "_workload_identity_auth", None)
        self._training_clients.append(training_client)
        return training_client

    def create_lora_training_client(
        self,
        base_model: str,
        rank: int = 32,
        seed: int | None = None,
        train_mlp: bool = True,
        train_attn: bool = True,
        train_unembed: bool = True,
        alpha: int | None = DEFAULT_LORA_ALPHA,
        user_metadata: dict[str, str] | None = None,
        projection_head_dim: int | None = None,
        init_method: str | None = None,
        optimizer: types.OptimizerConfig | None = None,
        *,
        training_tier: TrainingTier | str | None = None,
    ) -> FiretitanTrainingClient:
        """Tinker-compatible LoRA factory name.

        ``alpha`` defaults to ``DEFAULT_LORA_ALPHA`` (32); pass ``None`` to let
        the backend pick its own default (``2 * rank``). ``init_method`` is the
        adapter initialization (``"kaiming"`` or ``"nora"``); see
        ``create_training_client``'s ``lora_init_method``.
        """
        return self.create_training_client(
            base_model=base_model,
            lora_rank=rank,
            seed=seed,
            train_mlp=train_mlp,
            train_attn=train_attn,
            train_unembed=train_unembed,
            lora_alpha=alpha,
            user_metadata=user_metadata,
            projection_head_dim=projection_head_dim,
            lora_init_method=init_method,
            **({"optimizer": optimizer} if optimizer is not None else {}),
            training_tier=training_tier,
        )

    async def create_lora_training_client_async(
        self,
        base_model: str,
        rank: int = 32,
        seed: int | None = None,
        train_mlp: bool = True,
        train_attn: bool = True,
        train_unembed: bool = True,
        alpha: int | None = DEFAULT_LORA_ALPHA,
        user_metadata: dict[str, str] | None = None,
        projection_head_dim: int | None = None,
        init_method: str | None = None,
        optimizer: types.OptimizerConfig | None = None,
        *,
        training_tier: TrainingTier | str | None = None,
    ) -> FiretitanTrainingClient:
        return await asyncio.to_thread(
            self.create_lora_training_client,
            base_model,
            rank=rank,
            seed=seed,
            train_mlp=train_mlp,
            train_attn=train_attn,
            train_unembed=train_unembed,
            alpha=alpha,
            user_metadata=user_metadata,
            projection_head_dim=projection_head_dim,
            init_method=init_method,
            **({"optimizer": optimizer} if optimizer is not None else {}),
            training_tier=training_tier,
        )

    def _managed_config_for_resume(self) -> Any | None:
        """The frozen managed config to resume from, or ``None`` to derive the
        config from the checkpoint via the ``/api/v1/weights_info`` endpoint.

        This is the serverless-vs-dedicated gate for
        ``create_training_client_from_state[_with_optimizer]``:

        * Serverless (a connected multi-session service: ``holder`` present,
          no ``_managed_config``) returns ``None`` so resume derives
          ``base_model``/``lora_rank``/``train_*`` from the checkpoint itself
          (the serverless metadata endpoint). This is what lets a
          caller resume a *different* run's checkpoint (cross-run) and get that
          checkpoint's config.
        * SDK-managed / dedicated (an unconnected lazy service: ``_managed_config``
          set, no ``holder`` yet) returns the frozen managed config — a dedicated
          trainer has one fixed configuration, so resume stays pinned to it. This
          path is unchanged.
        """
        if self._managed_config is None or hasattr(self, "holder"):
            return None
        if getattr(self._managed_config, "max_lora_rank", None) is not None:
            raise NotImplementedError(
                "Managed multi-model resume requires checkpoint-derived rank and alpha; "
                "create a model explicitly and call load_state on that training client."
            )
        return self._managed_config

    @staticmethod
    def _reject_weights_access_token(method: str, weights_access_token: str | None) -> None:
        if weights_access_token is not None:
            raise NotImplementedError(
                f"FiretitanServiceClient.{method}(weights_access_token=...) is not supported. "
                "Load checkpoints that are accessible to the current Fireworks API key."
            )

    def create_training_client_from_state(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
        projection_head_dim: int | None = None,
        optimizer: types.OptimizerConfig | None = None,
    ) -> FiretitanTrainingClient:
        """Resume from a DCP checkpoint path returned by ``save_state``.

        Sampler/HF snapshot identities returned by
        ``save_weights_for_sampler`` are not trainer-state checkpoints. Import
        a PEFT adapter through ``load_adapter`` when a weights-only warm start
        with a fresh optimizer is intended. Projection-bearing checkpoints
        must be recreated with the same ``projection_head_dim``.
        """
        if optimizer is not None and not isinstance(
            optimizer, (types.AdamOptimizerConfig, types.DimuonOptimizerConfig)
        ):
            raise TypeError("optimizer requires AdamOptimizerConfig or DimuonOptimizerConfig")
        self._reject_weights_access_token("create_training_client_from_state", weights_access_token)
        managed_config = self._managed_config_for_resume()
        if managed_config is None:
            weights_info = self.create_rest_client().get_weights_info_by_tinker_path(path).result()
            training_client = self._create_training_client_from_weights_info(
                weights_info,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **({"optimizer": optimizer} if optimizer is not None else {}),
            )
            training_client.load_state(path).result()
            return training_client

        training_client = self.create_lora_training_client(
            base_model=managed_config.base_model,
            rank=managed_config.lora_rank,
            **(
                {"optimizer": optimizer or getattr(managed_config, "optimizer", None)}
                if (optimizer or getattr(managed_config, "optimizer", None)) is not None
                else {}
            ),
            seed=managed_config.seed,
            train_unembed=managed_config.train_unembed,
            train_mlp=managed_config.train_mlp,
            train_attn=managed_config.train_attn,
            user_metadata=user_metadata,
            projection_head_dim=(
                projection_head_dim
                if projection_head_dim is not None
                else getattr(managed_config, "projection_head_dim", None)
            ),
        )
        training_client.load_state(path).result()
        return training_client

    async def create_training_client_from_state_async(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
        projection_head_dim: int | None = None,
        optimizer: types.OptimizerConfig | None = None,
    ) -> FiretitanTrainingClient:
        if optimizer is not None and not isinstance(
            optimizer, (types.AdamOptimizerConfig, types.DimuonOptimizerConfig)
        ):
            raise TypeError("optimizer requires AdamOptimizerConfig or DimuonOptimizerConfig")
        self._reject_weights_access_token("create_training_client_from_state_async", weights_access_token)
        managed_config = self._managed_config_for_resume()
        if managed_config is None:
            rest_client = self.create_rest_client()
            weights_info = await rest_client.get_weights_info_by_tinker_path(path)
            training_client = await self._create_training_client_from_weights_info_async(
                weights_info,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **({"optimizer": optimizer} if optimizer is not None else {}),
            )
        else:
            training_client = await self.create_lora_training_client_async(
                base_model=managed_config.base_model,
                rank=managed_config.lora_rank,
                **(
                    {"optimizer": optimizer or getattr(managed_config, "optimizer", None)}
                    if (optimizer or getattr(managed_config, "optimizer", None)) is not None
                    else {}
                ),
                seed=managed_config.seed,
                train_unembed=managed_config.train_unembed,
                train_mlp=managed_config.train_mlp,
                train_attn=managed_config.train_attn,
                user_metadata=user_metadata,
                projection_head_dim=(
                    projection_head_dim
                    if projection_head_dim is not None
                    else getattr(managed_config, "projection_head_dim", None)
                ),
            )

        load_future = await training_client.load_state_async(path)
        await load_future.result_async()
        return training_client

    def create_training_client_from_state_with_optimizer(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
        projection_head_dim: int | None = None,
    ) -> FiretitanTrainingClient:
        self._reject_weights_access_token(
            "create_training_client_from_state_with_optimizer",
            weights_access_token,
        )
        managed_config = self._managed_config_for_resume()
        if managed_config is None:
            weights_info = self.create_rest_client().get_weights_info_by_tinker_path(path).result()
            training_client = self._create_training_client_from_weights_info(
                weights_info,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **(
                    {"optimizer": weights_info.optimizer_config}
                    if getattr(weights_info, "optimizer_config", None) is not None
                    else {}
                ),
            )
            training_client.load_state_with_optimizer(path).result()
            return training_client

        training_client = self.create_lora_training_client(
            base_model=managed_config.base_model,
            rank=managed_config.lora_rank,
            **(
                {"optimizer": getattr(managed_config, "optimizer", None)}
                if getattr(managed_config, "optimizer", None) is not None
                else {}
            ),
            seed=managed_config.seed,
            train_unembed=managed_config.train_unembed,
            train_mlp=managed_config.train_mlp,
            train_attn=managed_config.train_attn,
            user_metadata=user_metadata,
            projection_head_dim=(
                projection_head_dim
                if projection_head_dim is not None
                else getattr(managed_config, "projection_head_dim", None)
            ),
        )
        training_client.load_state_with_optimizer(path).result()
        return training_client

    async def create_training_client_from_state_with_optimizer_async(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
        projection_head_dim: int | None = None,
    ) -> FiretitanTrainingClient:
        self._reject_weights_access_token(
            "create_training_client_from_state_with_optimizer_async",
            weights_access_token,
        )
        managed_config = self._managed_config_for_resume()
        if managed_config is None:
            rest_client = self.create_rest_client()
            weights_info = await rest_client.get_weights_info_by_tinker_path(path)
            training_client = await self._create_training_client_from_weights_info_async(
                weights_info,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **(
                    {"optimizer": weights_info.optimizer_config}
                    if getattr(weights_info, "optimizer_config", None) is not None
                    else {}
                ),
            )
        else:
            training_client = await self.create_lora_training_client_async(
                base_model=managed_config.base_model,
                rank=managed_config.lora_rank,
                **(
                    {"optimizer": getattr(managed_config, "optimizer", None)}
                    if getattr(managed_config, "optimizer", None) is not None
                    else {}
                ),
                seed=managed_config.seed,
                train_unembed=managed_config.train_unembed,
                train_mlp=managed_config.train_mlp,
                train_attn=managed_config.train_attn,
                user_metadata=user_metadata,
                projection_head_dim=(
                    projection_head_dim
                    if projection_head_dim is not None
                    else getattr(managed_config, "projection_head_dim", None)
                ),
            )

        load_future = await training_client.load_state_with_optimizer_async(path)
        await load_future.result_async()
        return training_client

    def _create_training_client_from_weights_info(
        self,
        weights_info: Any,
        *,
        user_metadata: dict[str, str] | None = None,
        projection_head_dim: int | None = None,
        optimizer: types.OptimizerConfig | None = None,
    ) -> FiretitanTrainingClient:
        if projection_head_dim is None:
            projection_head_dim = getattr(weights_info, "projection_head_dim", None)
        if weights_info.is_lora:
            assert weights_info.lora_rank is not None
            return self.create_lora_training_client(
                base_model=weights_info.base_model,
                rank=weights_info.lora_rank,
                train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
                train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
                train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **({"optimizer": optimizer} if optimizer is not None else {}),
            )
        return self.create_training_client(
            base_model=weights_info.base_model,
            lora_rank=0,
            user_metadata=user_metadata,
            projection_head_dim=projection_head_dim,
            **({"optimizer": optimizer} if optimizer is not None else {}),
        )

    async def _create_training_client_from_weights_info_async(
        self,
        weights_info: Any,
        *,
        user_metadata: dict[str, str] | None = None,
        projection_head_dim: int | None = None,
        optimizer: types.OptimizerConfig | None = None,
    ) -> FiretitanTrainingClient:
        if projection_head_dim is None:
            projection_head_dim = getattr(weights_info, "projection_head_dim", None)
        if weights_info.is_lora:
            assert weights_info.lora_rank is not None
            return await self.create_lora_training_client_async(
                base_model=weights_info.base_model,
                rank=weights_info.lora_rank,
                train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
                train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
                train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
                user_metadata=user_metadata,
                projection_head_dim=projection_head_dim,
                **({"optimizer": optimizer} if optimizer is not None else {}),
            )
        return self.create_training_client(
            base_model=weights_info.base_model,
            lora_rank=0,
            user_metadata=user_metadata,
            projection_head_dim=projection_head_dim,
            **({"optimizer": optimizer} if optimizer is not None else {}),
        )

    def create_base_training_client(
        self,
        base_model: str,
        user_metadata: dict[str, str] | None = None,
    ) -> FiretitanTrainingClient:
        """Create a base-only FiretitanTrainingClient (frozen, no LoRA adapter).

        The returned client runs forward passes through the frozen base model
        weights with all LoRA adapters disabled.  This is useful as a KL
        divergence reference model when training with LoRA — no separate
        reference-only trainer job is needed.

        Args:
            base_model: Model name (e.g. ``"accounts/fireworks/models/qwen3-8b"``).
            user_metadata: Optional run metadata.

        Returns:
            A :class:`FiretitanTrainingClient` whose ``forward()`` calls
            run on the base weights only.  Do **not** call ``forward_backward``
            or ``optim_step`` on this client — it exists solely for
            reference log-prob computation.
        """
        training_client = _create_base_only_training_client(
            self.holder,
            base_model,
            self._user_metadata(user_metadata),
            request_type="CreateModel",
        )
        self._created_base_model = True
        return training_client

    def create_sampling_client(
        self,
        *args,
        training_client: FiretitanTrainingClient | None = None,
        **kwargs,
    ):
        tokenizer = kwargs.pop("tokenizer", None)
        sampler = self._create_sampling_client(*args, **kwargs)
        # A reused deployment backend must not change an earlier handle's protocol.
        sampler.deployment_sampler = sampler.deployment_sampler._copy_for_r3_binding()
        if tokenizer is not None:
            sampler.deployment_sampler.tokenizer = tokenizer
        sampler.deployment_sampler._r3_binding_required = False
        if training_client is None and self._samples_remote_target(sampler.deployment_sampler.model):
            # Another session's or a standalone sampler's rollouts are not this
            # service's training data: bind R3 only when the caller asks.
            return sampler
        if training_client is None:
            handle = getattr(self, "_managed_handle", None)
            clients = getattr(handle, "training_clients", None) or getattr(self, "_training_clients", [])
            single = getattr(handle, "training_client", None)
            if single is not None:
                clients = [single]
            if len(clients) == 1:
                training_client = clients[0]
            elif len(clients) > 1 and any(client.routing_matrix_format == "parquet_v1" for client in clients):
                sampler.deployment_sampler._r3_binding_required = True
        if training_client is not None:
            if isinstance(training_client, FiretitanTrainingClient):
                training_client._ensure_replay_recipient()
            sampler.deployment_sampler.negotiate_routing_matrix_format(
                training_client.routing_matrix_format,
                training_client.r3_store_id,
                rollout_tokens_supported=bool(getattr(training_client, "rollout_tokens_supported", False)),
                # Managed handles may supply a pre-binding client with only a physical store.
                replay_recipient=getattr(training_client, "replay_recipient", None),
            )
        return sampler

    def _create_sampling_client(
        self,
        model_path=None,
        base_model=None,
        retry_config=None,
        deployment_sampler: DeploymentSampler | None = None,
    ) -> FiretitanSamplingClient:
        """Create a Tinker-shaped sampler backed by a configured deployment."""
        if retry_config is not None:
            logger.warning("retry_config is currently ignored by FiretitanSamplingClient")
        if deployment_sampler is not None:
            return FiretitanSamplingClient(deployment_sampler)

        managed_config = self._managed_config
        if model_path is not None:
            if self._sampler_backend is None and managed_config is None and self.training_session_id is not None:
                if base_model is not None:
                    logger.warning(
                        "base_model is ignored for serverless create_sampling_client(model_path=...); "
                        "the rollout host is bound to the training session route."
                    )
                serverless_base_url = self._training_base_url
                serverless_base_url = serverless_base_url.rstrip("/")
                if not serverless_base_url.endswith("/training/v1/serverless"):
                    raise ValueError(
                        "serverless sampling requires FiretitanServiceClient base_url to end with "
                        f"/training/v1/serverless; got {serverless_base_url!r}."
                    )
                checkpoint = str(model_path).strip().strip("/")
                if not checkpoint:
                    raise ValueError("model_path must not be empty; pass base_model to sample base weights.")
                if self._samples_checkpoint_through_session(checkpoint):
                    serverless_model = self._serverless_sampling_model_name(model_path)
                else:
                    # A checkpoint from a run this service did not create has no
                    # route on this service's session: bind a standalone one.
                    serverless_model, training_run = self._standalone_checkpoint_sampling_model_name(checkpoint)
                    self._bind_standalone_sampler_route(serverless_base_url, training_run=training_run)
                additional_headers = self._serverless_sampling_headers()
                return FiretitanSamplingClient.create(
                    inference_url=serverless_base_url,
                    model=serverless_model,
                    **self._rest_auth_kwargs("serverless sampling"),
                    additional_headers=additional_headers,
                )
            self.hotload_sampler_snapshot(model_path)
            return self._require_sampler_backend().get_sampling_client()

        # Base-only sampling on a serverless session (no model_path).
        if (
            base_model is not None
            and self._sampler_backend is None
            and managed_config is None
            and self.training_session_id is not None
        ):
            serverless_base_url = self._training_base_url
            serverless_base_url = serverless_base_url.rstrip("/")
            if not serverless_base_url.endswith("/training/v1/serverless"):
                raise ValueError(
                    "serverless sampling requires FiretitanServiceClient base_url to end with "
                    f"/training/v1/serverless; got {serverless_base_url!r}."
                )
            if self._session_has_model():
                # base_model selects base-only routing but its value is not used:
                # the rollout host is bound to the training session's base weights.
                # Warn so a caller who asked for a different reference model isn't
                # silently regularizing against the session base.
                logger.warning(
                    "base_model is ignored for serverless base-only sampling; "
                    "the rollout host serves the training session's base weights."
                )
                serverless_model = self._serverless_base_sampling_model_name()
            else:
                # No model on this service's session, so no session route: bind a
                # standalone route for base_model itself.
                account = self._standalone_sampler_account()
                self._bind_standalone_sampler_route(serverless_base_url, base_model=base_model)
                serverless_model = f"accounts/{account}/trainingSamplers/{base_model}"
                logger.info(f"[sampler model (standalone base-only)]: {serverless_model}")
            additional_headers = self._serverless_sampling_headers()
            return FiretitanSamplingClient.create(
                inference_url=serverless_base_url,
                model=serverless_model,
                **self._rest_auth_kwargs("serverless sampling"),
                additional_headers=additional_headers,
            )

        if self._sampler_backend is not None:
            return self._sampler_backend.get_sampling_client()

        if managed_config is not None:
            handle = self._ensure_managed_handle()
            if handle.sampler_backend is not None:
                return handle.sampler_backend.get_sampling_client()

        raise NotImplementedError(
            "create_sampling_client requires a serverless training session, "
            "SDK-managed sampler state, or deployment_sampler=...."
        )

    def hotload_sampler_snapshot(self, model_path: str) -> None:
        """Hot-load an SDK-managed sampler snapshot into the attached deployment."""
        if self._sampler_backend is None and self._managed_config is not None:
            self._ensure_managed_handle()
        sampler_backend = self._require_sampler_backend()
        if not sampler_backend.hotload_saved_snapshot(model_path):
            raise RuntimeError(f"Hotload failed for sampler snapshot {model_path!r}")
        handle = getattr(self, "_managed_handle", None)
        if handle is not None:
            handle.requires_initial_sampler_sync = False

    def requires_initial_sampler_sync(self) -> bool:
        """Return whether managed setup requires a pre-rollout sampler sync.

        Managed deployment reattach changes the trainer namespace while serving
        may still hold an old hotload snapshot. Recipes use this to trigger one
        explicit base save+hotload before rollout.
        """
        handle = getattr(self, "_managed_handle", None)
        return bool(handle is not None and getattr(handle, "requires_initial_sampler_sync", False))

    def _rest_auth_kwargs(self, operation: str) -> dict[str, Any]:
        wif_auth = getattr(self, "_workload_identity_auth", None)
        if wif_auth is not None:
            return {"workload_identity": wif_auth}
        return {"api_key": self._require_fireworks_api_key(operation)}

    def _require_fireworks_api_key(self, operation: str) -> str:
        api_key = getattr(self, "_fireworks_api_key", None)
        if api_key is None:
            raise ValueError(
                f"{operation} requires a Fireworks API key. "
                "Construct FiretitanServiceClient with api_key=fw_... or set FIREWORKS_API_KEY."
            )
        return api_key

    def _managed_deployment_manager(self) -> DeploymentManager:
        handle = None
        if self._managed_config is not None:
            handle = self._ensure_managed_handle()
        deploy_mgr = getattr(handle, "deployment_manager", None)
        if deploy_mgr is not None:
            return deploy_mgr
        return DeploymentManager(
            **self._rest_auth_kwargs("deployment management"),
            base_url=getattr(self, "_managed_base_url", None) or DEFAULT_FIREWORKS_API_URL,
            inference_url=getattr(self, "_managed_inference_url", None),
            hotload_api_url=getattr(self, "_managed_hotload_api_url", None),
            additional_headers=getattr(self, "_managed_additional_headers", None),
            verify_ssl=getattr(self, "_managed_verify_ssl", None),
        )

    def _resolve_inference_deployment_region(self, requested_region: str | None) -> str | None:
        managed_region = getattr(self._managed_config, "region", None) if self._managed_config is not None else None
        if requested_region is not None and managed_region is not None and requested_region != managed_region:
            raise ValueError(
                "Inference deployment region conflicts with managed trainer region: "
                f"region={requested_region!r}, managed region={managed_region!r}."
            )
        return requested_region or managed_region

    def _resolve_inference_deployment_shape(self, config: DeploymentConfig) -> str | None:
        if config.deployment_shape is not None:
            return config.deployment_shape
        managed_config = self._managed_config
        if managed_config is not None and config.base_model == managed_config.base_model:
            return self.deployment_shape
        return None

    def _track_inference_deployment_cleanup(
        self,
        deploy_mgr: DeploymentManager,
        deployment_id: str,
        cleanup_on_close: DeploymentCleanupOnClose | None,
    ) -> None:
        if cleanup_on_close is None:
            return
        if not hasattr(self, "_owned_inference_deployments"):
            self._owned_inference_deployments = []
        self._owned_inference_deployments.append((deploy_mgr, deployment_id, cleanup_on_close))

    def create_deployment_sampler_for_model(
        self,
        model: str,
        *,
        tokenizer: Any | None = None,
        inference_url: str | None = None,
    ) -> DeploymentSampler:
        """Create a FireTitan-native sampler for an existing inference model."""
        sampler = DeploymentSampler(
            inference_url=(
                inference_url
                or getattr(self, "_managed_inference_url", None)
                or _fireworks_api_root_url(getattr(self, "_managed_base_url", None))
                or DEFAULT_FIREWORKS_API_URL
            ),
            model=model,
            **self._rest_auth_kwargs("deployment sampling"),
            tokenizer=tokenizer,
        )
        return sampler

    def create_inference_deployment_sampler(
        self,
        config: DeploymentConfig,
        *,
        timeout_s: float = 5400,
        cleanup_on_close: DeploymentCleanupOnClose | None = None,
        tokenizer: Any | None = None,
    ) -> DeploymentSampler:
        """Create or reuse an inference deployment and return a sampler for it.

        Managed services reuse the canonical trainer region. If the requested
        deployment is for the same base model as the managed student, the SDK
        also reuses the resolved managed deployment shape unless the caller
        passes an explicit deployment shape.
        """
        if config.max_replica_count <= 0:
            raise ValueError("DeploymentConfig.max_replica_count must be positive for inference sampling.")
        deploy_mgr = self._managed_deployment_manager()
        deployment_shape = self._resolve_inference_deployment_shape(config)
        region = self._resolve_inference_deployment_region(config.region)
        resolved_config = replace(config, deployment_shape=deployment_shape, region=region)

        existing = deploy_mgr.get(resolved_config.deployment_id)
        if existing is not None:
            state = getattr(existing, "state", None)
            if state in _INFERENCE_DEPLOYMENT_TERMINAL_STATES:
                raise RuntimeError(
                    f"Inference deployment {resolved_config.deployment_id!r} is in terminal state {state!r}. "
                    "Use a different deployment_id or restore/delete the old resource."
                )
            logger.info("Re-using inference deployment: %s", resolved_config.deployment_id)
        else:
            deploy_mgr.create_or_get(resolved_config)
            logger.info("Requested inference deployment: %s", resolved_config.deployment_id)
            self._track_inference_deployment_cleanup(
                deploy_mgr,
                resolved_config.deployment_id,
                cleanup_on_close,
            )

        ready = deploy_mgr.wait_for_ready(resolved_config.deployment_id, timeout_s=timeout_s)
        model = (
            ready.inference_model or f"accounts/{deploy_mgr.account_id}/deployments/{resolved_config.deployment_id}"
        )
        return self.create_deployment_sampler_for_model(
            model,
            tokenizer=tokenizer,
            inference_url=deploy_mgr.inference_url,
        )

    async def create_sampling_client_async(
        self,
        model_path=None,
        base_model=None,
        retry_config=None,
        deployment_sampler: DeploymentSampler | None = None,
        *,
        training_client: FiretitanTrainingClient | None = None,
    ) -> FiretitanSamplingClient:
        return await asyncio.to_thread(
            self.create_sampling_client,
            model_path=model_path,
            base_model=base_model,
            retry_config=retry_config,
            deployment_sampler=deployment_sampler,
            training_client=training_client,
        )

    def create_deployment_sampler(
        self,
        model_path: str | None = None,
        *,
        tokenizer: Any | None = None,
        training_client: FiretitanTrainingClient | None = None,
    ) -> DeploymentSampler:
        """Return the FireTitan ``DeploymentSampler`` directly (not the Tinker wrapper).

        The recipes drive the FireTitan-native sampler — client-side
        tokenization, ``/v1/completions`` token-in/out, logprobs, routing
        matrices, TIS echo — which the Tinker-shaped ``SamplingClient`` doesn't
        expose. ``create_sampling_client`` returns that Tinker wrapper; this
        hands back the underlying ``DeploymentSampler`` so callers don't unwrap
        ``.deployment_sampler`` themselves. Same deployment + hot-load.
        """
        sampler = self.create_sampling_client(
            model_path=model_path,
            training_client=training_client,
            tokenizer=tokenizer,
        )
        # Transfer ownership from the unused wrapper to the caller. Its
        # destructor must not close the returned deployment sampler.
        sampler._closed = True
        return sampler.deployment_sampler

    def create_reference_client(
        self,
        base_model: str | None = None,
        *,
        lora_rank: int | None = None,
        policy_client: FiretitanTrainingClient | None = None,
        user_metadata: dict[str, str] | None = None,
    ) -> FiretitanTrainingClient:
        """Create a frozen reference client for KL/DPO baseline logprobs.

        The SDK hides the shared-vs-separate-trainer decision; pass the policy
        ``lora_rank`` and the SDK picks the right backing:

        * LoRA policy without a ``reference_training_shape_id`` → the reference
          reuses the policy trainer session with the adapter disabled (base
          weights). The shared reference uses the policy trainer.
        * Full-parameter policies use a separate frozen reference trainer that
          the SDK owns and tears down on :meth:`close` (or early via
          :meth:`release_references`). If ``reference_training_shape_id`` is not
          set, trainer creation asks the backend to select a LoRA-capable shape.
          An explicit rank-0 reference may pin a compatible ``LORA_TRAINER`` or
          ``FORWARD_ONLY`` shape.
        """
        managed_config = self._managed_config
        if not hasattr(self, "holder") and managed_config is not None:
            return self._create_managed_reference_client(
                base_model=base_model,
                lora_rank=lora_rank,
                policy_client=policy_client,
                user_metadata=user_metadata,
            )
        # Direct (non-managed) holder service: base-only on the same session.
        if base_model is None:
            raise ValueError("base_model is required for a direct reference client")
        return self.create_base_training_client(
            base_model,
            user_metadata=self._user_metadata(user_metadata),
        )

    def _create_managed_reference_client(
        self,
        *,
        base_model: str | None,
        lora_rank: int | None,
        policy_client: FiretitanTrainingClient | None,
        user_metadata: dict[str, str] | None,
    ) -> FiretitanTrainingClient:
        from fireworks.training.sdk.managed import _use_shared_base_reference

        managed_config = self._managed_config
        assert managed_config is not None
        with self._ensure_managed_lifecycle_state():
            if self._service_closed:
                raise RuntimeError("FiretitanServiceClient is closed")
            if base_model is not None:
                _validate_provisioning_value("base_model", base_model, managed_config.base_model)
            max_lora_rank = getattr(managed_config, "max_lora_rank", None)
            if max_lora_rank is not None:
                if policy_client is None:
                    raise ValueError("policy_client is required for a managed multi-model reference")
                handle = self._managed_handle
                if handle is None or not any(client is policy_client for client in handle.training_clients):
                    raise ValueError("policy_client was not created by this managed service")
            else:
                handle = self._ensure_managed_handle(
                    user_metadata=self._user_metadata(user_metadata),
                )

            if policy_client is not None:
                if lora_rank is not None and lora_rank != policy_client._lora_rank:
                    raise ValueError(
                        f"lora_rank={lora_rank} does not match policy_client rank={policy_client._lora_rank}"
                    )
                policy_lora_rank = policy_client._lora_rank
            else:
                policy_lora_rank = lora_rank or managed_config.lora_rank

            if _use_shared_base_reference(managed_config, policy_lora_rank=policy_lora_rank):
                return handle.service_client.create_base_training_client(
                    managed_config.base_model,
                    user_metadata=self._user_metadata(user_metadata),
                )
            if max_lora_rank is not None:
                reference_handle = self._reference_handles_by_rank.get(policy_lora_rank)
                if reference_handle is None:
                    reference_handle = self._provision_reference_handle(
                        user_metadata=self._user_metadata(user_metadata),
                    )
                    self._reference_handles_by_rank[policy_lora_rank] = reference_handle
                self._reference_handle = reference_handle
                return reference_handle.training_client
            if handle.reference_handle is not None:
                self._reference_handle = handle.reference_handle
                return handle.reference_handle.training_client
            reference_handle = self._provision_reference_handle(
                user_metadata=self._user_metadata(user_metadata),
            )
            return reference_handle.training_client

    def _provision_reference_handle(
        self,
        *,
        user_metadata: dict[str, str] | None,
    ) -> Any:
        """Provision a separate frozen reference trainer this service owns."""
        from fireworks.training.sdk.managed import (
            _reference_managed_config,
            _create_managed_tinker_client,
        )

        if self._fireworks_api_key is None and getattr(self, "_workload_identity_auth", None) is None:
            raise ValueError(
                "Provisioning a separate reference trainer requires a Fireworks API key or workload_identity. "
                "Construct FiretitanServiceClient with api_key=fw_..., workload_identity=..., or set FIREWORKS_API_KEY."
            )
        reference_config = _reference_managed_config(self._managed_config)
        handle = _create_managed_tinker_client(
            **self._rest_auth_kwargs("reference trainer provisioning"),
            config=reference_config,
            user_metadata=user_metadata,
            base_url=self._managed_base_url,
            inference_url=self._managed_inference_url,
            hotload_api_url=self._managed_hotload_api_url,
            additional_headers=self._managed_additional_headers,
            verify_ssl=self._managed_verify_ssl,
        )
        self._reference_handle = handle
        self._owned_reference_handles.append(handle)
        return handle
