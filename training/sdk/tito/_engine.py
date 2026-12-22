"""Exact-token trajectory state machine."""

from __future__ import annotations

import os
import re
import json
import time
import uuid
import asyncio
import hashlib
import logging
import secrets
import threading
import traceback
from types import MappingProxyType
from typing import Any, Literal, Mapping, Callable, Protocol, Sequence
from functools import partial
from dataclasses import field, replace, dataclass
from concurrent.futures import ThreadPoolExecutor

import httpx

from fireworks.training.sdk.routing import freeze_routing, routing_to_wire
from fireworks.training.sdk.sampling import (
    ServerMetrics,
    SampledCompletion,
    SampledRequestResult,
    SampledServerAttempt,
)
from fireworks.training.sdk.tito._types import (
    TITOTurn,
    TITOError,
    TITOCallKind,
    TITOEmission,
    TITORenderer,
    TITOCallRecord,
    TITOCallResult,
    TITOParseError,
    TITOPromptMode,
    TITOCallOutcome,
    TITOChatRequest,
    TITOSegmentResult,
    TITOClassification,
    TITOParsedAssistant,
    TITOResponseAttempt,
    TITOTrajectoryStatus,
    TITOIncrementalPrompt,
    TrajectoryDriftPolicy,
    TITOTrajectoryArtifact,
    TITOIncrementalRenderer,
    _hash_json,
    _plain_json,
    _freeze_json,
    _hash_tokens,
    _MetricAccumulator,
    _server_attempt_value,
    _has_exact_tool_sample,
    _is_retained_tool_reason,
)
from fireworks.training.sdk.tito._prefix_cache import _PROMPT_PREFIX_CACHE, _encode_prompt, _resolve_prefix_boundaries
from fireworks.training.sdk.tito._failure_trace import _FailureTraceRecorder
from fireworks.training.sdk.tito._native_runtime import require_native
from fireworks.training.sdk.sampling_observability import (
    ERROR_KIND_UPSTREAM_STREAM,
    SamplingRequestError,
    extract_request_id,
)

logger = logging.getLogger(__name__)

def _tito_render_workers() -> int:
    raw = os.environ.get("FIREWORKS_TITO_RENDER_WORKERS", "1")
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


# Custom renderers and tokenizers are serial by default. Only set the
# override with renderers and tokenizers that support concurrent calls.
_TITO_RENDER_EXECUTOR = ThreadPoolExecutor(
    max_workers=_tito_render_workers(),
    thread_name_prefix="tito-render",
)
# Keep durable writes and observer callbacks in submission order.
_TITO_OBSERVER_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tito-observer")


@dataclass
class _Segment:
    segment_id: str
    start_reason: str
    render_contract_id: str
    turns: list[TITOTurn] = field(default_factory=list)
    closed_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _PolicyCheckpoint:
    segment: _Segment
    parent: TITOTurn
    messages: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class _PolicyBoundary:
    reason: str
    parent: TITOTurn | None = None
    render_fallback: str | None = None


@dataclass(frozen=True)
class _LastCall:
    idempotency_key: str
    request_fingerprint: str
    prepared_prompt_hash: str
    turn_id: str
    response: Mapping[str, Any]
    parent: TITOTurn | None


@dataclass
class _TrajectoryState:
    trajectory_id: str
    serving_affinity_key: str
    metadata: Mapping[str, Any]
    drift_policy: TrajectoryDriftPolicy
    started_at: float
    segments: list[_Segment] = field(default_factory=list)
    latest_segment: _Segment | None = None
    # Borrow committed turns without storing another copy of messages or token IDs.
    checkpoints: dict[int, list[tuple[_Segment, TITOTurn]]] = field(default_factory=dict)
    calls: list[TITOCallRecord] = field(default_factory=list)
    response_attempts: list[TITOResponseAttempt] = field(default_factory=list)
    last_call: _LastCall | None = None
    policy_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    policy_waiters: set[asyncio.Task[Any]] = field(default_factory=set)
    policy_in_flight: bool = False
    policy_task: asyncio.Task[Any] | None = None
    auxiliary_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    transport_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    discard_error: TITOError | None = None
    malformed_tool_call_id: str | None = None
    terminalizing: bool = False
    termination_intent: _TerminationIntent | None = None
    last_policy_commit_at: float | None = None
    sampler_calls: int = 0
    prompt_prefix_key: object = field(default_factory=object)
    prompt_prefix_lock: threading.Lock = field(default_factory=threading.Lock)
    policy_sampler_calls: int = 0
    metrics: _MetricAccumulator = field(default_factory=_MetricAccumulator)


@dataclass
class _Tombstone:
    status: TITOTrajectoryStatus
    reason: str | None
    terminal_at: float
    metrics: _MetricAccumulator
    termination_intent: _TerminationIntent


@dataclass(frozen=True)
class _TerminationIntent:
    action: str
    requested_status: TITOTrajectoryStatus
    status: TITOTrajectoryStatus
    reason: str | None
    started_at: float
    cause_code: str | None = None
    cause_origin: str | None = None

    def as_context(self) -> dict[str, Any]:
        context = {
            "terminal_action": self.action,
            "requested_terminal_status": self.requested_status,
            "terminal_status": self.status,
            "terminal_reason": self.reason,
            "terminal_started_at": self.started_at,
        }
        if self.cause_code is not None:
            context.update(cause_error_code=self.cause_code, cause_origin=self.cause_origin)
        return context


@dataclass(frozen=True)
class _TurnPlan:
    request: TITOChatRequest
    render_contract_id: str
    request_fingerprint: str
    prepared_prompt_ids: tuple[int, ...]
    prepared_prompt_hash: str
    prompt_disposition: Literal["append", "realign", "new_segment"]
    prefix_match_tokens: int | None
    realign_from_token: int | None
    realigned_masked_tokens: int
    prompt_mode: TITOPromptMode
    incremental_contract_id: str | None
    incremental_junction_kind: str | None
    incremental_checkpoint_trim_tokens: int
    incremental_fallback_reason: str | None
    segment: _Segment | None
    start_reason: str | None
    requested_output_tokens: int
    effective_output_tokens: int
    context_remaining_tokens: int
    parent: TITOTurn | None = None


class TITOEventObserver(Protocol):
    def record(
        self,
        event: str,
        trajectory_id: str,
        payload: Mapping[str, Any],
        arrays: Mapping[str, Sequence[Any]] | None = None,
    ) -> int | None: ...

    def close_trajectory(
        self,
        trajectory_id: str,
        status: str,
        payload: Mapping[str, Any] | None = None,
    ) -> int | None: ...

    def record_tombstone_event(
        self,
        event: str,
        trajectory_id: str,
        payload: Mapping[str, Any],
    ) -> int | None: ...


class _ExactTokenSampler(Protocol):
    """Small sampling boundary required by the TITO transaction core."""

    model: str

    async def sample_with_prompt_tokens_result(
        self,
        prompt_token_ids: list[int],
        **kwargs: Any,
    ) -> SampledRequestResult: ...


class _TrajectoryCore:
    """Serialized exact-token transaction core for exactly one trajectory."""

    def __init__(
        self,
        sampler: _ExactTokenSampler,
        renderer: TITORenderer,
        *,
        max_context_tokens: int,
        max_output_tokens: int,
        call_classifier: Callable[[TITOChatRequest], TITOClassification] | None = None,
        sampling_defaults: Mapping[str, Any] | None = None,
        backend_headers_snapshot: Mapping[str, str] | None = None,
        observer: TITOEventObserver | None = None,
        failure_recorder: _FailureTraceRecorder | None = None,
        default_drift_policy: TrajectoryDriftPolicy | None = None,
        prompt_mode: TITOPromptMode = "full_history",
        max_policy_calls: int | None = None,
    ) -> None:
        if max_context_tokens < 2 or max_output_tokens < 1:
            raise ValueError("invalid context/output token limits")
        if not isinstance(renderer, TITORenderer):
            raise TypeError("renderer does not implement the TITO renderer protocol")
        if prompt_mode not in {"full_history", "incremental"}:
            raise ValueError(f"unknown TITO prompt mode: {prompt_mode!r}")
        if prompt_mode == "incremental" and not isinstance(renderer, TITOIncrementalRenderer):
            raise TypeError("experimental incremental prompt mode requires an incremental renderer")
        self._native = require_native()
        self.sampler = sampler
        self.renderer = renderer
        self._prefix_boundaries = _resolve_prefix_boundaries(renderer)
        self.prompt_mode = prompt_mode
        self.max_context_tokens = max_context_tokens
        self.max_output_tokens = max_output_tokens
        if max_policy_calls is not None and max_policy_calls < 1:
            raise ValueError("max_policy_calls must be positive")
        self.max_policy_calls = max_policy_calls
        self.call_classifier = call_classifier
        defaults = dict(sampling_defaults or {})
        self.incremental_prompt_routing = bool(defaults.pop("incremental_prompt_routing", False))
        default_temperature = defaults.pop("temperature", None)
        self.default_temperature = None if default_temperature is None else float(default_temperature)
        reserved_defaults = sorted(
            name
            for name in (
                "prompt_cache_key",
                "prompt_cache_isolation_key",
                "user",
                "additional_headers_snapshot",
                "logical_request_id",
            )
            if name in defaults
        )
        if reserved_defaults:
            raise ValueError("sampling_defaults cannot set sidecar-owned fields: " + ", ".join(reserved_defaults))
        for name in ("max_seq_len", "max_tokens", "n", "echo", "stop"):
            defaults.pop(name, None)
        defaults["logprobs"] = True
        self.sampling_defaults = MappingProxyType(_freeze_json(defaults))
        self._backend_headers_snapshot = MappingProxyType(dict(backend_headers_snapshot or {}))
        self.observer = observer
        self.failure_recorder = failure_recorder
        self.default_drift_policy = default_drift_policy or TrajectoryDriftPolicy()
        self._state: _TrajectoryState | None = None
        self._tombstone: _Tombstone | None = None
        self._trajectory_id: str | None = None
        self._closing = False

    def _allocate_trajectory(
        self,
        *,
        trajectory_id: str | None = None,
        serving_affinity_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        drift_policy: TrajectoryDriftPolicy | None = None,
    ) -> _TrajectoryState:
        if self._closing:
            raise TITOError("tito_sidecar_closed", 503, "sidecar is shutting down")
        trajectory_id = trajectory_id or uuid.uuid4().hex
        if self._trajectory_id is not None:
            raise RuntimeError("trajectory engine is already bound")
        initial_metadata = dict(metadata or {})
        initial_metadata.pop("tito_malformed_tool_call_id", None)
        state = _TrajectoryState(
            trajectory_id=trajectory_id,
            serving_affinity_key=serving_affinity_key or secrets.token_urlsafe(24),
            metadata=MappingProxyType(_freeze_json(initial_metadata)),
            drift_policy=drift_policy or self.default_drift_policy,
            started_at=time.time(),
        )
        state.metrics.increment("cache/affinity_bound")
        self._state = state
        self._trajectory_id = trajectory_id
        return state

    def _trajectory_open_payload(self, state: _TrajectoryState) -> Mapping[str, Any]:
        return {
            "metadata": dict(state.metadata),
            "renderer_id": self.renderer.renderer_id,
            "renderer_class": type(self.renderer).__qualname__,
            "tokenizer_fingerprint": getattr(self.renderer, "tokenizer_fingerprint", None),
            "certification_id": getattr(self.renderer, "certification_id", None),
            "model": str(getattr(self.sampler, "model", "policy")),
            "max_context_tokens": self.max_context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "prompt_mode": self.prompt_mode,
            "serving_affinity_key_hash": hashlib.sha256(state.serving_affinity_key.encode("utf-8")).hexdigest(),
            "drift_policy": {
                "max_masked_tokens": state.drift_policy.max_masked_tokens,
                "lineage_mode": "tree",
                "on_other_mismatch": state.drift_policy.on_other_mismatch,
                "on_token_drift": state.drift_policy.on_token_drift,
                "on_length_truncation": state.drift_policy.on_length_truncation,
            },
        }

    def create_trajectory(
        self,
        *,
        trajectory_id: str | None = None,
        serving_affinity_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        drift_policy: TrajectoryDriftPolicy | None = None,
    ) -> str:
        state = self._allocate_trajectory(
            trajectory_id=trajectory_id,
            serving_affinity_key=serving_affinity_key,
            metadata=metadata,
            drift_policy=drift_policy,
        )
        try:
            self._record(state, "trajectory_open", self._trajectory_open_payload(state))
        except BaseException:
            self._rollback_trajectory_open(state)
            raise
        return state.trajectory_id

    async def create_trajectory_async(
        self,
        *,
        trajectory_id: str | None = None,
        serving_affinity_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        drift_policy: TrajectoryDriftPolicy | None = None,
    ) -> str:
        state = self._allocate_trajectory(
            trajectory_id=trajectory_id,
            serving_affinity_key=serving_affinity_key,
            metadata=metadata,
            drift_policy=drift_policy,
        )
        try:
            await self._record_async(state, "trajectory_open", self._trajectory_open_payload(state))
        except BaseException:
            self._rollback_trajectory_open(state)
            raise
        return state.trajectory_id

    def _rollback_trajectory_open(self, state: _TrajectoryState) -> None:
        self._state = None
        self._trajectory_id = None
        if self.failure_recorder is not None:
            try:
                self.failure_recorder.close_trajectory(state.trajectory_id, "abandoned")
            except Exception:
                logger.warning("TITO trace cleanup failed after trajectory creation", exc_info=True)

    def _record(
        self,
        state: _TrajectoryState,
        event: str,
        payload: Mapping[str, Any],
        arrays: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        if self.failure_recorder is not None:
            self.failure_recorder.record(event, state.trajectory_id, payload, arrays)
        if self.observer is not None:
            try:
                self.observer.record(event, state.trajectory_id, payload, arrays)
            except Exception as exc:
                raise TITOError(
                    "tito_debug_storage_error",
                    507,
                    f"local TITO debug write failed: {exc}",
                ) from exc

    async def _record_async(
        self,
        state: _TrajectoryState,
        event: str,
        payload: Mapping[str, Any],
        arrays: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        observer = self.observer
        if observer is None and (self.failure_recorder is None or not self.failure_recorder.config.enabled):
            return
        cancelled: asyncio.CancelledError | None = None
        operation = asyncio.get_running_loop().run_in_executor(
            _TITO_OBSERVER_EXECUTOR,
            partial(self._record, state, event, payload, arrays),
        )
        try:
            # Cancellation must not split the debug barrier from the state
            # transition it guards. The writer operation cannot be cancelled
            # once its worker has started, so finish observing its result before
            # propagating cancellation to the caller.
            while True:
                try:
                    await asyncio.shield(operation)
                    break
                except asyncio.CancelledError as exc:
                    cancelled = exc
        except TITOError:
            raise
        except Exception as exc:
            raise TITOError(
                "tito_debug_storage_error",
                507,
                f"local TITO debug write failed: {exc}",
            ) from exc
        if cancelled is not None:
            raise cancelled

    async def _record_and_apply_async(
        self,
        state: _TrajectoryState,
        event: str,
        payload: Mapping[str, Any],
        arrays: Mapping[str, Sequence[Any]] | None,
        apply: Callable[[], Any],
        *,
        return_after_cancelled_commit: bool = False,
    ) -> Any:
        """Keep one durable event and its in-memory transition cancellation-atomic."""

        async def operation() -> Any:
            await self._record_async(state, event, payload, arrays)
            return apply()

        task = asyncio.create_task(operation())
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None and not return_after_cancelled_commit:
            raise cancelled
        return result

    def _render_with_prefix_cache(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
    ) -> Sequence[int]:
        if not self._prefix_boundaries:
            return self.renderer.render_conversation_tokens(request)
        text = self.renderer.render_conversation_text(request)  # type: ignore[attr-defined]
        ids, retained = _encode_prompt(
            self.renderer.tokenizer,  # type: ignore[attr-defined]
            text,
            self._prefix_boundaries,
            _PROMPT_PREFIX_CACHE.get(state.prompt_prefix_key),
            self.max_context_tokens,
        )
        with state.prompt_prefix_lock:
            if not state.terminalizing:
                _PROMPT_PREFIX_CACHE.put(state.prompt_prefix_key, retained)
        return ids

    async def _render_full(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
    ) -> tuple[int, ...]:
        submitted_at = time.monotonic()
        queue_seconds: list[float] = []
        render_seconds: list[float] = []

        def render() -> Sequence[int]:
            queue_seconds.append(time.monotonic() - submitted_at)
            started_at = time.monotonic()
            try:
                return self._render_with_prefix_cache(state, request)
            finally:
                render_seconds.append(time.monotonic() - started_at)

        try:
            rendered = await asyncio.get_running_loop().run_in_executor(
                _TITO_RENDER_EXECUTOR,
                render,
            )
            return tuple(int(token) for token in rendered)
        finally:
            if queue_seconds:
                state.metrics.observe("renderer/render_queue_seconds", queue_seconds[0])
            if render_seconds:
                state.metrics.observe("renderer/full_render_seconds", render_seconds[0])

    async def _render_incremental(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        stored_messages: Sequence[Mapping[str, Any]],
        appended_messages: Sequence[Mapping[str, Any]],
        exact_checkpoint_ids: Sequence[int],
    ) -> TITOIncrementalPrompt | None:
        renderer = self.renderer
        if not isinstance(renderer, TITOIncrementalRenderer):
            raise RuntimeError("incremental renderer capability disappeared")
        submitted_at = time.monotonic()
        queue_seconds: list[float] = []
        render_seconds: list[float] = []

        def render() -> TITOIncrementalPrompt | None:
            queue_seconds.append(time.monotonic() - submitted_at)
            started_at = time.monotonic()
            try:
                return renderer.prepare_incremental_prompt(
                    request,
                    stored_messages,
                    appended_messages,
                    exact_checkpoint_ids,
                )
            finally:
                render_seconds.append(time.monotonic() - started_at)

        try:
            return await asyncio.get_running_loop().run_in_executor(
                _TITO_RENDER_EXECUTOR,
                render,
            )
        finally:
            if queue_seconds:
                state.metrics.observe("renderer/render_queue_seconds", queue_seconds[0])
            if render_seconds:
                state.metrics.observe("renderer/incremental_render_seconds", render_seconds[0])

    def _record_tombstone_event(
        self,
        trajectory_id: str,
        tombstone: _Tombstone,
        event: str,
        payload: Mapping[str, Any],
    ) -> None:
        if self.observer is None:
            return
        record = getattr(self.observer, "record_tombstone_event", None)
        if record is None:
            # Completed trajectory evidence is immutable. Observers predating
            # the writer-level tombstone channel therefore omit this optional
            # event instead of reopening a terminal trajectory artifact.
            return
        try:
            record(event, trajectory_id, payload)
        except Exception:
            # The lifecycle contract wins after terminalization: a late call
            # must remain the exact non-retryable 410 and can never resurrect
            # or replace the completed trajectory.
            return

    def _require_active(
        self,
        trajectory_id: str,
        *,
        count_terminal_request: bool = False,
        request_started_at: float | None = None,
    ) -> _TrajectoryState:
        state = self._state
        if state is not None and state.trajectory_id == trajectory_id:
            if state.terminalizing:
                raise TITOError(
                    "tito_trajectory_closed",
                    410,
                    "trajectory terminalization is in progress",
                    context={
                        **(state.termination_intent.as_context() if state.termination_intent is not None else {}),
                        "termination_phase": "closing",
                    },
                )
            return state
        tombstone = self._tombstone
        if tombstone is not None and self._trajectory_id == trajectory_id:
            if count_terminal_request:
                tombstone.metrics.increment("calls/total")
                tombstone.metrics.increment("calls/policy")
                tombstone.metrics.increment("calls/rejected")
                tombstone.metrics.increment("admission/trajectory_closed")
                tombstone.metrics.observe(
                    "calls/request_wall_seconds",
                    max(0.0, time.time() - (request_started_at or time.time())),
                )
                self._record_tombstone_event(
                    trajectory_id,
                    tombstone,
                    "request_rejected",
                    {
                        "call_kind": "policy",
                        "outcome": "rejected",
                        "error_code": "tito_trajectory_closed",
                        "terminal_status": tombstone.status,
                        **tombstone.termination_intent.as_context(),
                    },
                )
            raise TITOError(
                "tito_trajectory_closed",
                410,
                f"trajectory is already {tombstone.status}",
                context={
                    **tombstone.termination_intent.as_context(),
                    "terminal_at": tombstone.terminal_at,
                    "termination_phase": "terminal",
                },
            )
        raise TITOError("tito_trajectory_not_found", 404, "unknown trajectory")

    def _account_normalization_reject(
        self,
        trajectory_id: str,
        *,
        started_at: float,
        error: BaseException,
        wire_request: Any = None,
        wire_request_body: str | None = None,
    ) -> tuple[_TrajectoryState, Mapping[str, Any]]:
        state = self._require_active(
            trajectory_id,
            count_terminal_request=True,
            request_started_at=started_at,
        )
        state.metrics.increment("calls/total")
        state.metrics.increment("calls/policy")
        state.metrics.increment("calls/rejected")
        state.metrics.increment("admission/normalization_reject")
        state.metrics.observe("calls/request_wall_seconds", max(0.0, time.time() - started_at))
        return state, {
            "call_kind": "policy",
            "classification_source": "normalization_fail_closed",
            "outcome": "rejected",
            "error_code": "tito_invalid_request",
            "phase": "normalization",
            "error": {
                "type": type(error).__name__,
                "message": str(error)[:2000],
            },
            "wire_request": _plain_json(wire_request),
            "wire_request_body": wire_request_body,
        }

    def record_normalization_reject(
        self,
        trajectory_id: str,
        *,
        started_at: float,
        error: BaseException,
        wire_request: Any = None,
        wire_request_body: str | None = None,
    ) -> None:
        """Account for an authenticated wire request that cannot normalize."""
        state, payload = self._account_normalization_reject(
            trajectory_id,
            started_at=started_at,
            error=error,
            wire_request=wire_request,
            wire_request_body=wire_request_body,
        )
        self._record(state, "request_rejected", payload)

    async def record_normalization_reject_async(
        self,
        trajectory_id: str,
        *,
        started_at: float,
        error: BaseException,
        wire_request: Any = None,
        wire_request_body: str | None = None,
    ) -> None:
        """Async transport path for a request that cannot normalize."""
        state, payload = self._account_normalization_reject(
            trajectory_id,
            started_at=started_at,
            error=error,
            wire_request=wire_request,
            wire_request_body=wire_request_body,
        )
        await self._record_async(state, "request_rejected", payload)

    def _classify(
        self,
        request: TITOChatRequest,
    ) -> tuple[TITOCallKind, str, Mapping[str, str] | None]:
        if self.call_classifier is None:
            return "policy", "default", None
        try:
            classified = self.call_classifier(request)
            if isinstance(classified, tuple):
                value, source = classified
            else:
                value, source = classified, "adapter"
            if value not in {"policy", "auxiliary"}:
                raise ValueError(f"unknown classifier result {value!r}")
            if not source:
                raise ValueError("classifier source must not be empty")
            return value, str(source), None
        except Exception as error:
            return (
                "policy",
                "fail_closed",
                {
                    "type": type(error).__name__,
                    "message": str(error)[:2000],
                },
            )

    @staticmethod
    def _request_fingerprint(request: TITOChatRequest, contract: str) -> str:
        return _hash_json(
            {
                "render_contract_id": contract,
                "request": request.canonical_value(),
                "sampling": request.sampling_value(),
            }
        )

    def _turn_plan(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        contract: str,
        fingerprint: str,
        prompt_ids: tuple[int, ...],
        *,
        prompt_disposition: Literal["append", "realign", "new_segment"],
        prefix_match_tokens: int | None,
        realign_from_token: int | None,
        realigned_masked_tokens: int,
        prompt_mode: TITOPromptMode = "full_history",
        incremental_contract_id: str | None = None,
        incremental_junction_kind: str | None = None,
        incremental_checkpoint_trim_tokens: int = 0,
        incremental_fallback_reason: str | None = None,
        parent: TITOTurn | None = None,
        segment: _Segment | None,
        start_reason: str | None,
    ) -> _TurnPlan:
        requested, effective, remaining = self._budget(state, request, len(prompt_ids))
        return _TurnPlan(
            request=request,
            render_contract_id=contract,
            request_fingerprint=fingerprint,
            prepared_prompt_ids=prompt_ids,
            prepared_prompt_hash=_hash_tokens(prompt_ids),
            prompt_disposition=prompt_disposition,
            prefix_match_tokens=prefix_match_tokens,
            realign_from_token=realign_from_token,
            realigned_masked_tokens=realigned_masked_tokens,
            prompt_mode=prompt_mode,
            incremental_contract_id=incremental_contract_id,
            incremental_junction_kind=incremental_junction_kind,
            incremental_checkpoint_trim_tokens=incremental_checkpoint_trim_tokens,
            incremental_fallback_reason=incremental_fallback_reason,
            parent=parent,
            segment=segment,
            start_reason=start_reason,
            requested_output_tokens=requested,
            effective_output_tokens=effective,
            context_remaining_tokens=remaining,
        )

    def _budget(self, state: _TrajectoryState, request: TITOChatRequest, prompt_tokens: int) -> tuple[int, int, int]:
        requested = self.max_output_tokens if request.max_tokens is None else request.max_tokens
        client_capped = min(requested, self.max_output_tokens)
        remaining = self.max_context_tokens - prompt_tokens
        if remaining <= 0:
            state.metrics.increment("budget/context_overflow")
            raise TITOError(
                "tito_context_overflow",
                400,
                "prepared prompt exhausts the model context",
            )
        effective = min(client_capped, remaining)
        if effective < requested and client_capped < requested:
            state.metrics.increment("budget/output_capped_by_sidecar_limit")
        if effective < client_capped:
            state.metrics.increment("budget/output_capped_by_context_limit")
        return requested, effective, remaining

    async def _prepare_policy(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        contract: str,
        fingerprint: str,
    ) -> _TurnPlan:
        # Preserve the original full-history admission path exactly: render the
        # complete request before inspecting lineage state. Incremental mode is
        # the only mode allowed to defer that render and construct a suffix.
        full_prompt = await self._render_full(state, request) if self.prompt_mode == "full_history" else None
        checkpoint = self._resolve_policy_checkpoint(state, request, contract)
        if isinstance(checkpoint, _PolicyBoundary):
            last = checkpoint.parent
            if (
                checkpoint.reason == "length_truncation"
                and last is not None
                and last.assistant.output_kind == "length_truncated_tool_call"
                and isinstance(self.renderer, TITOIncrementalRenderer)
                and (active := self._length_continuation_segment(state, last, contract)) is not None
            ):
                stored = last.request.messages + (last.assistant.message,)
                exact = last.exact_checkpoint_ids
                prepared = await self._render_incremental(state, request, stored, request.messages[len(stored) :], exact)
                if (
                    prepared is not None
                    and not prepared.checkpoint_trim_tokens
                    and len(prepared.prompt_ids) > len(exact)
                    and prepared.prompt_ids[: len(exact)] == exact
                ):
                    return self._turn_plan(
                        state,
                        request,
                        contract,
                        fingerprint,
                        tuple(int(token) for token in prepared.prompt_ids),
                        prompt_disposition="append",
                        prefix_match_tokens=len(exact),
                        realign_from_token=None,
                        realigned_masked_tokens=0,
                        prompt_mode="incremental",
                        incremental_contract_id=prepared.contract_id,
                        incremental_junction_kind=prepared.junction_kind,
                        parent=last,
                        segment=active,
                        start_reason=None,
                    )
            if full_prompt is None:
                full_prompt = await self._render_full(state, request)
            return self._turn_plan(
                state,
                request,
                contract,
                fingerprint,
                full_prompt,
                prompt_disposition="new_segment",
                prefix_match_tokens=None,
                realign_from_token=None,
                realigned_masked_tokens=0,
                incremental_fallback_reason=(checkpoint.render_fallback if self.prompt_mode == "incremental" else None),
                parent=checkpoint.parent,
                segment=None,
                start_reason=checkpoint.reason,
            )

        plan = await self._prepare_continuation(
            state,
            request,
            contract,
            fingerprint,
            full_prompt,
            checkpoint,
        )
        return self._place_policy_turn(state, checkpoint, plan)

    def _resolve_policy_checkpoint(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        contract: str,
    ) -> _PolicyCheckpoint | _PolicyBoundary:
        """Find the semantic checkpoint and handle history or contract boundaries."""
        active, last, reason = self._native.select_parent(
            state.latest_segment, state.checkpoints, request.messages, contract
        )
        if active is not None and last is not None:
            stored = last.request.messages + (last.assistant.message,)
            return _PolicyCheckpoint(active, last, stored)

        if reason == "initial":
            return _PolicyBoundary(reason)

        if reason == "length_truncation" and last is not None and last.assistant.output_kind != "length_truncated_tool_call":
            active = self._length_continuation_segment(state, last, contract)
            if active is not None:
                return _PolicyCheckpoint(active, last, last.request.messages + (last.assistant.message,))
        state.metrics.increment(f"lineage/boundary_reason_{reason}")
        if reason == "length_truncation":
            return _PolicyBoundary(reason, parent=last)
        if reason == "history_rewrite" and state.latest_segment is not None:
            previous = state.latest_segment.turns[-1]
            stored = previous.request.messages + (previous.assistant.message,)
            rewrite_kind = self._native.history_rewrite(stored, request.messages) or "truncated"
            state.metrics.increment(f"lineage/history_rewrite_{rewrite_kind}")
        if state.drift_policy.on_other_mismatch == "reject":
            state.metrics.increment("lineage/reject")
            raise TITOError("tito_lineage_divergence", 409, f"no unique tree checkpoint: {reason}")
        return _PolicyBoundary(reason, parent=last, render_fallback=reason)

    @staticmethod
    def _length_continuation_segment(state: _TrajectoryState, last: TITOTurn, contract: str) -> _Segment | None:
        """The segment a length-truncated tip continues in, when the policy keeps it.

        The truncated completion stays in the loss either way; continuing only
        avoids a new segment that repeats the whole history as masked context.
        """
        if state.drift_policy.on_length_truncation != "continue":
            return None
        segment = state.latest_segment
        if segment is None or not segment.turns or segment.turns[-1] is not last:
            return None
        if segment.render_contract_id != contract:
            return None
        return segment

    def _place_policy_turn(self, state: _TrajectoryState, checkpoint: _PolicyCheckpoint, plan: _TurnPlan) -> _TurnPlan:
        """Place a prepared turn without changing how its prompt was rendered."""
        active, last = checkpoint.segment, checkpoint.parent
        fork_reason = self._native.fork_reason(
            last is active.turns[-1],
            active is state.latest_segment,
            plan.prefix_match_tokens,
            len(last.exact_prompt_ids) + len(last.exact_completion_ids),
        )
        if plan.segment is not None and fork_reason is not None:
            # Preserve sampled loss on the original branch. A new sample uses
            # a fully masked prompt and needs all its prompt routing rows.
            return replace(
                plan,
                parent=last,
                segment=None,
                start_reason=fork_reason,
                prompt_disposition="new_segment",
                realign_from_token=None,
                realigned_masked_tokens=0,
            )
        return replace(plan, parent=last)

    async def _prepare_continuation(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        contract: str,
        fingerprint: str,
        full_prompt: tuple[int, ...] | None,
        checkpoint: _PolicyCheckpoint,
    ) -> _TurnPlan:
        active, last = checkpoint.segment, checkpoint.parent
        is_length_continuation = (
            active.closed_reason == "length_truncation"
            and self._length_continuation_segment(state, last, contract) is active
        )
        exact_checkpoint = last.exact_checkpoint_ids
        if self.prompt_mode == "incremental":
            stored_history = checkpoint.messages
            appended_messages = request.messages[len(stored_history) :]
            prepared = await self._render_incremental(
                state,
                request,
                stored_history,
                appended_messages,
                exact_checkpoint,
            )
            if prepared is None or (is_length_continuation and prepared.checkpoint_trim_tokens > 0):
                if is_length_continuation:
                    state.metrics.increment("lineage/boundary_reason_length_truncation")
                    full_prompt = await self._render_full(state, request)
                    return self._turn_plan(
                        state,
                        request,
                        contract,
                        fingerprint,
                        full_prompt,
                        prompt_disposition="new_segment",
                        prefix_match_tokens=None,
                        realign_from_token=None,
                        realigned_masked_tokens=0,
                        incremental_fallback_reason="length_truncation",
                        segment=None,
                        start_reason="length_truncation",
                    )
                state.metrics.increment("lineage/boundary_reason_incremental_unsupported")
                if state.drift_policy.on_other_mismatch == "reject":
                    state.metrics.increment("lineage/reject")
                    raise TITOError(
                        "tito_lineage_divergence",
                        409,
                        "experimental incremental renderer cannot join this request",
                    )
                full_prompt = await self._render_full(state, request)
                return self._turn_plan(
                    state,
                    request,
                    contract,
                    fingerprint,
                    full_prompt,
                    prompt_disposition="new_segment",
                    prefix_match_tokens=None,
                    realign_from_token=None,
                    realigned_masked_tokens=0,
                    incremental_fallback_reason="unsupported_incremental_join",
                    segment=None,
                    start_reason="incremental_unsupported",
                )

            # Miles Session v2 is the mechanism reference for this experimental
            # path: construct a suffix under a synthetic assistant anchor, then
            # let the model renderer own one bounded junction edit.
            prompt = prepared.prompt_ids
            trim_tokens = prepared.checkpoint_trim_tokens
            checkpoint_length = len(exact_checkpoint)
            if trim_tokens > checkpoint_length or trim_tokens > len(last.exact_completion_ids):
                state.metrics.increment("renderer/incremental_contract_error")
                raise TITOError(
                    "tito_renderer_contract_error",
                    500,
                    "incremental renderer trimmed beyond the prior completion boundary",
                )
            retained_length = checkpoint_length - trim_tokens
            prefix_match_tokens = self._native.common_prefix_tokens(exact_checkpoint, prompt)
            if len(prompt) <= retained_length or prefix_match_tokens < retained_length:
                state.metrics.increment("renderer/incremental_contract_error")
                raise TITOError(
                    "tito_renderer_contract_error",
                    500,
                    "incremental renderer exceeded its declared checkpoint junction",
                )
            state.metrics.increment("lineage/prefix_check")
            if is_length_continuation:
                state.metrics.increment("lineage/length_truncation_continued")
            return self._turn_plan(
                state,
                request,
                contract,
                fingerprint,
                tuple(int(token) for token in prompt),
                prompt_disposition="append",
                prefix_match_tokens=prefix_match_tokens,
                realign_from_token=None,
                realigned_masked_tokens=0,
                prompt_mode="incremental",
                incremental_contract_id=prepared.contract_id,
                incremental_junction_kind=prepared.junction_kind,
                incremental_checkpoint_trim_tokens=trim_tokens,
                segment=active,
                start_reason=None,
            )

        if full_prompt is None:
            raise RuntimeError("full-history prompt was not prepared")
        state.metrics.increment("lineage/prefix_check")
        prefix_match_tokens = self._native.common_prefix_tokens(exact_checkpoint, full_prompt)
        # Only reuse prompt IDs, which were normalized to plain ints.
        shared = min(prefix_match_tokens, len(last.exact_prompt_ids))
        if shared:
            full_prompt = last.exact_prompt_ids[:shared] + full_prompt[shared:]
        response_start = len(last.exact_prompt_ids)
        disposition, masked_tokens = self._native.full_history_alignment(
            prefix_match_tokens, len(exact_checkpoint), response_start, len(full_prompt), state.drift_policy.max_masked_tokens
        )
        if disposition == "append":
            if is_length_continuation:
                state.metrics.increment("lineage/length_truncation_continued")
            return self._turn_plan(
                state,
                request,
                contract,
                fingerprint,
                full_prompt,
                prompt_disposition="append",
                prefix_match_tokens=prefix_match_tokens,
                realign_from_token=None,
                realigned_masked_tokens=0,
                segment=active,
                start_reason=None,
            )

        state.metrics.increment("lineage/prefix_mismatch")
        joined = await self._join_exact_checkpoint(state, request, contract, fingerprint, checkpoint)
        if joined is not None:
            if is_length_continuation:
                state.metrics.increment("lineage/length_truncation_continued")
            return joined
        if is_length_continuation:
            state.metrics.increment("lineage/boundary_reason_length_truncation")
            return self._turn_plan(
                state,
                request,
                contract,
                fingerprint,
                full_prompt,
                prompt_disposition="new_segment",
                prefix_match_tokens=None,
                realign_from_token=None,
                realigned_masked_tokens=0,
                segment=None,
                start_reason="length_truncation",
            )
        if disposition == "realign":
            return self._turn_plan(
                state,
                request,
                contract,
                fingerprint,
                full_prompt,
                prompt_disposition="realign",
                prefix_match_tokens=prefix_match_tokens,
                realign_from_token=response_start,
                realigned_masked_tokens=masked_tokens,
                segment=active,
                start_reason=None,
            )

        state.metrics.increment("lineage/boundary_reason_unbounded_or_ambiguous_drift")
        if state.drift_policy.on_other_mismatch == "reject":
            state.metrics.increment("lineage/reject")
            raise TITOError(
                "tito_lineage_divergence",
                409,
                "full-rendered prompt does not safely extend the active segment",
            )
        return self._turn_plan(
            state,
            request,
            contract,
            fingerprint,
            full_prompt,
            prompt_disposition="new_segment",
            prefix_match_tokens=prefix_match_tokens,
            realign_from_token=None,
            realigned_masked_tokens=0,
            segment=None,
            start_reason="token_drift",
        )

    async def _join_exact_checkpoint(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        contract: str,
        fingerprint: str,
        checkpoint: _PolicyCheckpoint,
    ) -> _TurnPlan | None:
        """Continue the sampled tokens when the full render drifts from them.

        The full render canonicalizes sampled text (whitespace around tool
        calls and reasoning boundaries), so it no longer extends the exact
        checkpoint. The renderer's incremental junction appends only the new
        messages to the exact sampled tokens, which keeps one training
        sequence and the loss on every sampled completion.
        """
        if state.drift_policy.on_token_drift != "exact_join" or not isinstance(
            self.renderer, TITOIncrementalRenderer
        ):
            return None
        active, last = checkpoint.segment, checkpoint.parent
        exact_checkpoint = last.exact_checkpoint_ids
        stored_history = checkpoint.messages
        prepared = await self._render_incremental(
            state,
            request,
            stored_history,
            request.messages[len(stored_history) :],
            exact_checkpoint,
        )
        if prepared is None:
            state.metrics.increment("lineage/drift_join_unsupported")
            return None
        prompt = tuple(int(token) for token in prepared.prompt_ids)
        prefix_match_tokens = self._native.common_prefix_tokens(exact_checkpoint, prompt)
        if (
            prepared.checkpoint_trim_tokens
            or len(prompt) <= len(exact_checkpoint)
            or prefix_match_tokens != len(exact_checkpoint)
        ):
            state.metrics.increment("lineage/drift_join_rejected")
            return None
        state.metrics.increment("lineage/drift_exact_join")
        return self._turn_plan(
            state,
            request,
            contract,
            fingerprint,
            prompt,
            prompt_disposition="append",
            prefix_match_tokens=prefix_match_tokens,
            realign_from_token=None,
            realigned_masked_tokens=0,
            prompt_mode="incremental",
            incremental_contract_id=prepared.contract_id,
            incremental_junction_kind=prepared.junction_kind,
            segment=active,
            start_reason=None,
        )

    @staticmethod
    def _completion_error(reason: str, message: str) -> TITOError:
        return TITOError(
            "tito_sdk_sampling_parse_error",
            422,
            message,
            origin="sdk_parser",
            discard_trajectory=True,
            context={"validation_error_code": reason},
        )

    def _validate_completion(
        self,
        plan: _TurnPlan,
        result: SampledRequestResult,
        include_routing_matrix: bool,
        include_top_sampling: bool,
        include_sampling_mask: bool = False,
        include_sample_extra: bool = False,
    ) -> SampledCompletion:
        if len(result.completions) != 1:
            raise self._completion_error(
                "tito_sampler_contract_error",
                f"expected one completion, got {len(result.completions)}",
            )
        completion = result.completions[0]
        if completion.finish_reason not in ("stop", "length", "tool_calls"):
            raise self._completion_error(
                "tito_sampler_finish_contract_error",
                "sampler returned a completion without a supported successful finish reason",
            )
        prompt = tuple(completion.full_tokens[: completion.prompt_len])
        output = tuple(completion.full_tokens[completion.prompt_len :])
        if prompt != plan.prepared_prompt_ids:
            raise self._completion_error(
                "tito_prompt_mismatch",
                "deployment returned prompt IDs that differ from the prepared prompt",
            )
        if len(output) != completion.completion_len:
            raise self._completion_error(
                "tito_completion_alignment_error",
                "completion token count is inconsistent",
            )
        if not output:
            raise self._completion_error(
                "tito_completion_alignment_error",
                "deployment returned an empty completion",
            )
        if len(output) > plan.effective_output_tokens:
            raise self._completion_error(
                "tito_completion_alignment_error",
                "deployment returned more completion IDs than the effective output budget",
            )
        if len(prompt) + len(output) > self.max_context_tokens:
            raise self._completion_error(
                "tito_completion_alignment_error",
                "deployment response exceeds the sidecar context budget",
            )
        for name, values in (
            ("inference_logprobs", completion.inference_logprobs),
            ("sampling_logprobs", completion.sampling_logprobs),
        ):
            if values is not None and len(values) != len(output):
                raise self._completion_error(
                    "tito_completion_alignment_error",
                    f"{name} is not aligned with completion token IDs",
                )
        if include_routing_matrix and (
            completion.routing_matrices is None or len(completion.routing_matrices) != len(output)
        ):
            raise self._completion_error(
                "tito_completion_alignment_error",
                "completion-only routing matrices are not aligned with completion IDs",
            )
        if include_top_sampling and (
            completion.top_sampling_references is None or len(completion.top_sampling_references) != len(output)
        ):
            raise self._completion_error(
                "tito_completion_alignment_error",
                "top-K sampling references are not aligned with completion IDs",
            )
        if include_sampling_mask and (
            completion.sampling_mask_references is None or len(completion.sampling_mask_references) != len(output)
        ):
            raise self._completion_error(
                "tito_completion_alignment_error",
                "mask sampling references are not aligned with completion IDs",
            )
        if include_sample_extra and (
            completion.sample_extra_references is None or len(completion.sample_extra_references) != len(output)
        ):
            raise self._completion_error(
                "tito_completion_alignment_error",
                "extra-draw references are not aligned with completion IDs",
            )
        return completion

    def _parse(self, request: TITOChatRequest, completion: SampledCompletion) -> TITOParsedAssistant:
        completion_ids = completion.full_tokens[completion.prompt_len :]
        try:
            return self.renderer.parse_assistant(
                request,
                completion_ids,
                completion.text,
                completion.finish_reason,
            )
        except TITOParseError as parser_error:
            context = self._parser_context(request, completion, parser_error)
            context["parser_reason_code"] = self._parser_tag(getattr(parser_error, "reason_code", "unclassified"))
            closed_tool_action = getattr(parser_error, "closed_tool_action", None)
            if isinstance(closed_tool_action, bool):
                context["closed_tool_action"] = closed_tool_action
            raise TITOError(
                "tito_sdk_parse_error",
                422,
                "local TITO parser rejected the sampled output; discard this trajectory",
                origin="sdk_parser",
                discard_trajectory=True,
                context=context,
            ) from parser_error
        except Exception as parser_error:
            raise TITOError(
                "tito_sdk_parser_internal_error",
                422,
                "local TITO parser raised an unexpected exception; discard this trajectory",
                origin="sdk_parser",
                discard_trajectory=True,
                context=self._parser_context(request, completion, parser_error),
            ) from parser_error

    def _parser_context(
        self, request: TITOChatRequest, completion: SampledCompletion, error: Exception
    ) -> dict[str, Any]:
        return {
            "parser_error_type": type(error).__name__,
            "finish_reason": completion.finish_reason
            if completion.finish_reason in {"stop", "length", "tool_calls"}
            else "unknown",
            "prompt_tokens": completion.prompt_len,
            "completion_tokens": len(completion.full_tokens) - completion.prompt_len,
            "requested_max_tokens": request.max_tokens,
            "max_output_tokens": self.max_output_tokens,
            "renderer_id": self._parser_tag(self.renderer.renderer_id),
            "renderer_certification_id": self._parser_tag(getattr(self.renderer, "certification_id", None)),
        }

    @staticmethod
    def _parser_tag(value: Any) -> str:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", value) else "unclassified"

    @staticmethod
    def _operation_error(error: Exception, phase: str) -> TITOError:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            return TITOError(
                "tito_server_http_error",
                status,
                "upstream inference returned an HTTP error",
                origin="server",
                should_retry=status in {408, 429, 500, 502, 503, 504},
                context={
                    "upstream_status": status,
                    "wire_status": status,
                    "upstream_request_id": extract_request_id(error.response.headers),
                    "phase": phase,
                    "transport_hop": "sidecar_to_inference",
                },
            )
        if isinstance(error, SamplingRequestError):
            if error.final_error_kind == ERROR_KIND_UPSTREAM_STREAM:
                return TITOError(
                    "tito_server_stream_error",
                    error.final_status if error.final_status is not None and error.final_status >= 400 else 502,
                    "upstream inference reported a stream failure",
                    origin="server",
                    context={
                        **error.as_error_record(),
                        "upstream_status": error.final_status,
                        "phase": phase,
                        "transport_hop": "sidecar_to_inference",
                        "retry_scope": "logical_request",
                    },
                )
            return TITOError(
                "tito_server_http_error" if error.final_status is not None else "tito_transport_error",
                error.final_status if error.final_status is not None and error.final_status >= 400 else 502,
                f"upstream sampling failed ({error.final_error_kind or 'unknown'}); retry policy completed",
                origin="server" if error.final_status is not None else "transport",
                # The sampler already exhausted its bounded retries. Do not
                # multiply them in the OpenAI client talking to this sidecar.
                context={
                    **error.as_error_record(),
                    "upstream_status": error.final_status,
                    "phase": phase,
                    "transport_hop": "sidecar_to_inference",
                    "retry_scope": "logical_request",
                },
            )
        if isinstance(error, (httpx.RequestError, ConnectionError, TimeoutError)):
            return TITOError(
                "tito_transport_error",
                504 if isinstance(error, (TimeoutError, httpx.TimeoutException)) else 502,
                "upstream inference transport failed",
                origin="transport",
                should_retry=True,
                context={
                    "logical_request_id": getattr(error, "logical_request_id", None),
                    "request_id": getattr(error, "_fireworks_response_request_id", None),
                    "wire_status": getattr(error, "_fireworks_wire_status", None),
                    "phase": phase,
                    "transport_hop": "sidecar_to_inference",
                },
            )
        attempts = getattr(error, "server_attempts", ())
        if phase == "completion_validation" or (phase == "inference" and attempts and attempts[-1].status_code == 200):
            return TITOError(
                "tito_sdk_sampling_parse_error",
                422,
                "local SDK could not decode a successful sampling response; discard this trajectory",
                origin="sdk_parser",
                discard_trajectory=True,
                context={
                    "parser_error_type": type(error).__name__,
                    "phase": phase,
                    "wire_status": getattr(error, "_fireworks_wire_status", None),
                    "request_id": getattr(error, "_fireworks_response_request_id", None),
                    "upstream_response_id": getattr(error, "_fireworks_upstream_response_id", None),
                },
            )
        return TITOError(
            "tito_sdk_internal_error",
            500,
            "local TITO SDK operation failed",
            origin="sdk",
            discard_trajectory=True,
            context={"phase": phase},
        )

    @staticmethod
    def _response(
        turn_id: str,
        parsed: TITOParsedAssistant,
        finish_reason: str,
        model: str,
        *,
        usage: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "id": f"chatcmpl-{turn_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": dict(parsed.response_message),
                    "finish_reason": finish_reason,
                }
            ],
            "usage": dict(usage),
        }

    @staticmethod
    def _usage(
        *,
        prompt_tokens: int,
        completion_tokens: int,
        server_metrics: ServerMetrics | None,
    ) -> dict[str, Any]:
        usage: dict[str, Any] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        cached = None if server_metrics is None else server_metrics.cached_prompt_tokens
        if cached is not None and 0 <= cached <= prompt_tokens:
            usage["prompt_tokens_details"] = {"cached_tokens": cached}
        return usage

    def _call_record(
        self,
        state: _TrajectoryState,
        *,
        call_id: str,
        kind: TITOCallKind,
        classification_source: str,
        outcome: TITOCallOutcome,
        started_at: float,
        fingerprint: str | None = None,
        prompt_hash: str | None = None,
        turn_id: str | None = None,
        sampled: SampledRequestResult | None = None,
        sampler_wall_seconds: float | None = None,
        logical_request_id: str | None = None,
        attempts: int | None = None,
        server_attempts: Sequence[SampledServerAttempt] | None = None,
        error_code: str | None = None,
    ) -> TITOCallRecord:
        record = TITOCallRecord(
            call_id=call_id,
            kind=kind,
            classification_source=classification_source,
            outcome=outcome,
            started_at=started_at,
            ended_at=time.time(),
            request_fingerprint=fingerprint,
            prepared_prompt_hash=prompt_hash,
            turn_id=turn_id,
            logical_request_id=sampled.logical_request_id if sampled else logical_request_id,
            upstream_response_id=sampled.upstream_response_id if sampled else None,
            attempts=sampled.attempts if sampled else int(attempts or 0),
            server_attempts=(sampled.server_attempts if sampled is not None else tuple(server_attempts or ())),
            error_code=error_code,
        )
        state.calls.append(record)
        state.metrics.increment(f"calls/{outcome}")
        state.metrics.observe("calls/request_wall_seconds", record.ended_at - started_at)
        if sampled is not None or sampler_wall_seconds is not None:
            state.metrics.increment("calls/model_requests")
            state.metrics.increment("calls/upstream_attempts", record.attempts)
            state.metrics.increment("calls/upstream_retry_attempts", max(0, record.attempts - 1))
        if sampled is not None:
            state.metrics.increment("calls/upstream_completions")
            state.metrics.increment(
                "calls/generated_tokens", sum(completion.completion_len for completion in sampled.completions)
            )
            self._observe_server_metrics(state, sampled.server_metrics)
            state.metrics.observe("calls/sampler_wall_seconds", sampled.wall_seconds)
        elif sampler_wall_seconds is not None:
            state.metrics.observe("calls/sampler_wall_seconds", sampler_wall_seconds)
        return record

    async def _record_call_terminal(
        self,
        state: _TrajectoryState,
        *,
        event: str,
        call_id: str,
        kind: TITOCallKind,
        classification_source: str,
        outcome: TITOCallOutcome,
        started_at: float,
        fingerprint: str | None,
        prompt_hash: str | None,
        sampled: SampledRequestResult | None,
        sampler_wall_seconds: float | None,
        error_code: str,
        error: BaseException,
        phase: str,
        request: TITOChatRequest | None = None,
        turn_id: str | None = None,
        logical_request_id: str | None = None,
        attempts: int | None = None,
        server_attempts: Sequence[SampledServerAttempt] | None = None,
    ) -> TITOCallRecord:
        logical_request_id = (
            sampled.logical_request_id
            if sampled is not None
            else getattr(error, "logical_request_id", None) or logical_request_id
        )
        attempts = sampled.attempts if sampled is not None else getattr(error, "attempts", None) or attempts
        server_attempts = (
            sampled.server_attempts
            if sampled is not None
            else getattr(error, "server_attempts", None) or server_attempts
        )
        if isinstance(error, TITOError):
            error.context.update(
                trajectory_id=state.trajectory_id,
                call_id=call_id,
                phase=phase,
                renderer_id=self.renderer.renderer_id,
                upstream_attempts=attempts,
                server_attempts=[_server_attempt_value(attempt) for attempt in server_attempts or ()],
                logical_request_id=logical_request_id,
            )
            if sampled is not None:
                error.context.update(attempts=sampled.attempts, upstream_response_id=sampled.upstream_response_id)
                if sampled.server_attempts:
                    last_attempt = sampled.server_attempts[-1]
                    error.context.update(
                        request_id=last_attempt.response_request_id,
                        wire_status=last_attempt.status_code,
                    )
            if error.discard_trajectory:
                if state.discard_error is not error:
                    # A concurrent failure cannot turn into a model reward,
                    # even if the parser's diagnostic write finishes last.
                    state.malformed_tool_call_id = None
                # Poison the trajectory before diagnostic I/O can yield or be
                # cancelled; its successful prefix must never become trainable.
                state.discard_error = error
                state.metadata = MappingProxyType(
                    _freeze_json({**dict(state.metadata), "tito_failure": error.as_error_record()})
                )
        error_record = getattr(error, "as_error_record", None)
        details = error_record() if callable(error_record) else {"type": type(error).__name__, "message": str(error)}
        details = {**details, "exception_chain": traceback.format_exception(type(error), error, error.__traceback__)}
        sampled_payload: dict[str, Any] = {}
        sampled_arrays: dict[str, Sequence[Any]] = {}
        source_error = error.__cause__ if error.__cause__ is not None else error
        cause = source_error
        seen_causes: set[int] = set()
        while cause is not None and id(cause) not in seen_causes:
            seen_causes.add(id(cause))
            if isinstance(cause, httpx.HTTPStatusError):
                try:
                    body = cause.response.text
                    sampled_payload["upstream_error_response"] = {
                        "status": cause.response.status_code,
                        "body": body[:65536],
                        "body_truncated": len(body) > 65536,
                    }
                except (RuntimeError, UnicodeError):
                    pass
                break
            cause = cause.__cause__
        raw_response = getattr(source_error, "_fireworks_sampled_response", None)
        if raw_response is not None:
            sampled_payload["upstream_completion"] = raw_response
            sampled_arrays["prompt_ids"] = getattr(source_error, "_fireworks_prompt_token_ids", ())
        if sampled is not None:
            sampled_payload = {
                "sampled_completion_count": len(sampled.completions),
                "sampled_completions": [
                    {
                        "index": index,
                        "text": completion.text,
                        "prompt_len": completion.prompt_len,
                        "completion_len": completion.completion_len,
                        "finish_reason": completion.finish_reason,
                        "full_tokens_hash": _hash_tokens(completion.full_tokens),
                    }
                    for index, completion in enumerate(sampled.completions)
                ],
                "server_metrics": (vars(sampled.server_metrics) if sampled.server_metrics is not None else None),
            }
            for index, completion in enumerate(sampled.completions):
                prefix = f"completion_{index}"
                sampled_arrays[f"{prefix}_full_tokens"] = completion.full_tokens
                if completion.inference_logprobs is not None:
                    sampled_arrays[f"{prefix}_inference_logprobs"] = completion.inference_logprobs
                if completion.sampling_logprobs is not None:
                    sampled_arrays[f"{prefix}_sampling_logprobs"] = completion.sampling_logprobs
                if completion.routing_matrices is not None:
                    sampled_arrays[f"{prefix}_routing_matrices"] = json.dumps(routing_to_wire(completion.routing_matrices))
                if completion.top_sampling_references is not None:
                    sampled_arrays[f"{prefix}_top_sampling_references"] = json.dumps(
                        routing_to_wire(completion.top_sampling_references)
                    )
                if completion.sampling_mask_references is not None:
                    sampled_arrays[f"{prefix}_sampling_mask_references"] = json.dumps(
                        routing_to_wire(completion.sampling_mask_references)
                    )
                if completion.sample_extra_references is not None:
                    sampled_arrays[f"{prefix}_sample_extra_references"] = json.dumps(
                        routing_to_wire(completion.sample_extra_references)
                    )
        try:
            await self._record_async(
                state,
                event,
                {
                    "call_id": call_id,
                    **({"turn_id": turn_id} if turn_id is not None else {}),
                    "call_kind": kind,
                    "classification_source": classification_source,
                    "outcome": outcome,
                    "error_code": error_code,
                    "phase": phase,
                    "request_fingerprint": fingerprint,
                    "prompt_hash": prompt_hash,
                    "logical_request_id": logical_request_id,
                    "upstream_attempts": attempts,
                    "server_attempts": [_server_attempt_value(attempt) for attempt in server_attempts or ()],
                    "error": details,
                    **(
                        {
                            "request": request.canonical_value(),
                            "wire_request": request.wire_value(),
                            "wire_request_body": request.wire_request_body,
                            "normalization_steps": list(request.normalization_steps),
                            "sampling": request.sampling_value(),
                            "adapter_metadata": dict(request.adapter_metadata),
                        }
                        if request is not None
                        else {}
                    ),
                    **sampled_payload,
                },
                sampled_arrays,
            )
        except TITOError as storage_error:
            if isinstance(error, TITOError) and error.discard_trajectory:
                error.context["debug_storage_error"] = str(storage_error)
            else:
                self._call_record(
                    state,
                    call_id=call_id,
                    kind=kind,
                    classification_source=classification_source,
                    outcome="failed",
                    started_at=started_at,
                    fingerprint=fingerprint,
                    prompt_hash=prompt_hash,
                    sampled=sampled,
                    sampler_wall_seconds=sampler_wall_seconds,
                    logical_request_id=logical_request_id,
                    attempts=attempts,
                    server_attempts=server_attempts,
                    error_code="tito_debug_storage_error",
                )
                raise
        finally:
            if isinstance(error, TITOError):
                if self.failure_recorder is not None:
                    error.context.update(self.failure_recorder.evidence(state.trajectory_id))
                if error.discard_trajectory:
                    state.discard_error = error
                    state.metadata = MappingProxyType(
                        _freeze_json({**dict(state.metadata), "tito_failure": error.as_error_record()})
                    )
                logger.error(
                    "TITO call failed code=%s origin=%s trajectory_id=%s call_id=%s logical_request_id=%s trace_path=%s trace_storage_error=%s",
                    error.code,
                    error.origin,
                    state.trajectory_id,
                    call_id,
                    logical_request_id,
                    error.context.get("trace_path"),
                    error.context.get("trace_storage_error"),
                )
        return self._call_record(
            state,
            call_id=call_id,
            kind=kind,
            turn_id=turn_id,
            classification_source=classification_source,
            outcome=outcome,
            started_at=started_at,
            fingerprint=fingerprint,
            prompt_hash=prompt_hash,
            sampled=sampled,
            sampler_wall_seconds=sampler_wall_seconds,
            logical_request_id=logical_request_id,
            attempts=attempts,
            server_attempts=server_attempts,
            error_code=error_code,
        )

    def _observe_server_metrics(self, state: _TrajectoryState, metrics: ServerMetrics | None) -> None:
        if metrics is None:
            return
        mapping = {
            "server/processing_seconds": metrics.server_processing_time,
            "server/upstream_ttft_seconds": metrics.server_ttft,
            "server/client_ttft_seconds": metrics.client_ttft,
            "server/tokenizer_queue_seconds": metrics.tokenizer_queue_duration,
            "server/tokenizer_seconds": metrics.tokenizer_duration,
            "server/prefill_queue_seconds": metrics.prefill_queue_duration,
            "server/prefill_seconds": metrics.prefill_duration,
            "server/generation_queue_seconds": metrics.generation_queue_duration,
            "server/generation_seconds": metrics.generation_duration,
        }
        for name, value in mapping.items():
            if value is not None:
                state.metrics.observe(name, value)
        if metrics.prefill_duration is not None and metrics.generation_duration is not None:
            state.metrics.observe(
                "server/model_compute_seconds",
                metrics.prefill_duration + metrics.generation_duration,
            )
        if metrics.cached_prompt_tokens is not None and metrics.prompt_tokens is not None:
            state.metrics.observe("cache/cached_prompt_tokens", metrics.cached_prompt_tokens)
            state.metrics.increment("cache/eligible_prompt_tokens_total", metrics.prompt_tokens)

    def _sampling_kwargs(self, state: _TrajectoryState, request: TITOChatRequest) -> dict[str, Any]:
        values = dict(request.sampling_fields)
        # Serving affinity belongs exclusively to the trajectory. Opaque
        # provider fields cannot introduce or override another cache identity.
        affinity_fields = (
            "prompt_cache_key",
            "prompt_cache_isolation_key",
            "user",
        )
        conflicts = sorted(name for name in affinity_fields if name in values)
        if conflicts:
            state.metrics.increment("cache/affinity_conflict")
            raise TITOError(
                "tito_affinity_override",
                400,
                "request cannot override trajectory serving affinity via: " + ", ".join(conflicts),
            )
        internal_fields = (
            "additional_headers_snapshot",
            "include_rollout_tokens",
            "logical_request_id",
            "max_seq_len",
            "n",
            "echo",
            "rollout_tokens_format",
            "stop",
            "prompt",
            "stream",
            "raw_output",
            "perf_metrics_in_response",
        )
        internal_conflicts = sorted(name for name in internal_fields if name in values)
        if internal_conflicts:
            raise TITOError(
                "tito_invalid_sampling_field",
                400,
                "request cannot set SDK-internal sampling fields: " + ", ".join(internal_conflicts),
            )
        values.pop("temperature", None)
        values.update(self.sampling_defaults)
        if values.get("top_sampling_logprobs") and values.get("sample_extra_tokens"):
            raise TITOError(
                "tito_invalid_sampling_field",
                400,
                "Top sampling and extra sampling SC candidates are mutually exclusive",
            )
        values["logprobs"] = True
        return values

    def _renderer_stop_sequences(self, request: TITOChatRequest) -> list[str] | None:
        """Validate the renderer's text-stop contract before sampling."""

        values = list(self.renderer.stop_sequences(request) or ())
        if any(not isinstance(value, str) for value in values):
            raise TITOError(
                "tito_renderer_contract_error",
                500,
                "renderer stop sequences must be strings",
            )
        return values or None

    def _backend_headers_for_call(self, state: _TrajectoryState) -> Mapping[str, str]:
        """Return the immutable construction-time backend header snapshot."""
        del state
        return self._backend_headers_snapshot

    async def complete(
        self,
        trajectory_id: str,
        request: TITOChatRequest,
        *,
        idempotency_key: str | None = None,
        prepared_event: asyncio.Event | None = None,
    ) -> TITOCallResult:
        started_at = time.time()
        call_id = uuid.uuid4().hex
        state = self._require_active(
            trajectory_id,
            count_terminal_request=True,
            request_started_at=started_at,
        )
        if state.discard_error is not None:
            raise state.discard_error
        kind, classification_source, classifier_error = self._classify(request)
        current_task = asyncio.current_task()
        policy_lock_acquired = False
        if kind == "auxiliary":
            if current_task is not None:
                state.auxiliary_tasks.add(current_task)
        else:
            # asyncio.Lock admits waiters in arrival order. Register this task
            # before the first await so terminalization can cancel both the
            # executing policy call and callers queued behind it.
            waited = state.policy_lock.locked()
            wait_started_at = time.monotonic()
            if waited:
                state.metrics.increment("queue/policy_waited")
            if current_task is not None:
                state.policy_waiters.add(current_task)
            try:
                await state.policy_lock.acquire()
                policy_lock_acquired = True
            except asyncio.CancelledError:
                if waited:
                    state.metrics.increment("queue/policy_wait_cancelled")
                    state.metrics.observe(
                        "queue/policy_wait_seconds",
                        time.monotonic() - wait_started_at,
                    )
                raise
            finally:
                if current_task is not None:
                    state.policy_waiters.discard(current_task)
            if waited:
                state.metrics.observe(
                    "queue/policy_wait_seconds",
                    time.monotonic() - wait_started_at,
                )
            try:
                # A queued caller observed no trajectory or replay state while
                # waiting. Revalidate the lifecycle after it owns the cursor;
                # semantic history and idempotency are revalidated below.
                state = self._require_active(
                    trajectory_id,
                    count_terminal_request=True,
                    request_started_at=started_at,
                )
                if state.discard_error is not None:
                    raise state.discard_error
            except BaseException:
                state.policy_lock.release()
                raise
            state.policy_in_flight = True
            state.policy_task = current_task
        state.metrics.increment("calls/total")
        state.metrics.increment(f"calls/{kind}")
        if classifier_error is not None:
            state.metrics.increment("admission/classifier_failed")
        try:
            await self._record_async(
                state,
                "request_normalized",
                {
                    "call_id": call_id,
                    "call_kind": kind,
                    "classification_source": classification_source,
                    "classifier_error": classifier_error,
                    "wire_request": request.wire_value(),
                    "wire_request_body": request.wire_request_body,
                    "canonical_request": request.canonical_value(),
                    "sampling": request.sampling_value(),
                    "adapter_metadata": dict(request.adapter_metadata),
                    "normalization_steps": list(request.normalization_steps),
                },
            )
        except asyncio.CancelledError:
            self._call_record(
                state,
                call_id=call_id,
                kind=kind,
                classification_source=classification_source,
                outcome="cancelled",
                started_at=started_at,
            )
            if kind == "auxiliary":
                if current_task is not None:
                    state.auxiliary_tasks.discard(current_task)
            else:
                state.policy_in_flight = False
                state.policy_task = None
                if policy_lock_acquired:
                    state.policy_lock.release()
            raise
        except TITOError:
            self._call_record(
                state,
                call_id=call_id,
                kind=kind,
                classification_source=classification_source,
                outcome="failed",
                started_at=started_at,
                error_code="tito_debug_storage_error",
            )
            if kind == "auxiliary":
                if current_task is not None:
                    state.auxiliary_tasks.discard(current_task)
            else:
                state.policy_in_flight = False
                state.policy_task = None
                if policy_lock_acquired:
                    state.policy_lock.release()
            raise
        except BaseException:
            if kind == "auxiliary":
                if current_task is not None:
                    state.auxiliary_tasks.discard(current_task)
            else:
                state.policy_in_flight = False
                state.policy_task = None
                if policy_lock_acquired:
                    state.policy_lock.release()
            raise

        if kind == "auxiliary":
            try:
                return await self._complete_auxiliary(
                    state,
                    request,
                    call_id=call_id,
                    classification_source=classification_source,
                    started_at=started_at,
                    prepared_event=prepared_event,
                )
            finally:
                if current_task is not None:
                    state.auxiliary_tasks.discard(current_task)

        sampled: SampledRequestResult | None = None
        malformed_turn_id: str | None = None
        sampler_started_at: float | None = None
        logical_request_id: str | None = None
        fingerprint: str | None = None
        prompt_hash: str | None = None
        phase = "render_contract"
        inter_call_gap = max(0.0, started_at - (state.last_policy_commit_at or state.started_at))
        try:
            contract = self.renderer.render_contract_id(request)
            fingerprint = self._request_fingerprint(request, contract)
            phase = "idempotency"
            if idempotency_key is not None and state.last_call is not None:
                if idempotency_key == state.last_call.idempotency_key:
                    prompt_matches = True
                    if fingerprint == state.last_call.request_fingerprint:
                        last_turn = self._last_policy_turn(state)
                        if (
                            last_turn is None
                            or last_turn.turn_id != state.last_call.turn_id
                            or _hash_tokens(last_turn.exact_prompt_ids) != state.last_call.prepared_prompt_hash
                        ):
                            raise TITOError(
                                "tito_replay_state_error",
                                500,
                                "last-call replay record is not bound to the current cursor",
                            )
                        if last_turn.prompt_mode == "full_history":
                            phase = "idempotency_render"
                            retry_prompt = await self._render_full(state, request)
                            prompt_matches = _hash_tokens(retry_prompt) == state.last_call.prepared_prompt_hash
                        else:
                            prior_turn = state.last_call.parent
                            if prior_turn is None:
                                raise TITOError(
                                    "tito_replay_state_error", 500, "incremental replay has no prior exact checkpoint"
                                )
                            stored_history = prior_turn.request.messages + (prior_turn.assistant.message,)
                            phase = "idempotency_incremental_render"
                            retry_prompt = await self._render_incremental(
                                state,
                                request,
                                stored_history,
                                request.messages[len(stored_history) :],
                                prior_turn.exact_checkpoint_ids,
                            )
                            prompt_matches = (
                                retry_prompt is not None
                                and _hash_tokens(retry_prompt.prompt_ids) == state.last_call.prepared_prompt_hash
                            )
                    if fingerprint != state.last_call.request_fingerprint or not prompt_matches:
                        state.metrics.increment("admission/idempotency_conflict")
                        await self._record_async(
                            state,
                            "request_rejected",
                            {
                                "call_id": call_id,
                                "call_kind": kind,
                                "classification_source": classification_source,
                                "outcome": "rejected",
                                "error_code": "idempotency_key_reused",
                                "request_fingerprint": fingerprint,
                            },
                        )
                        self._call_record(
                            state,
                            call_id=call_id,
                            kind=kind,
                            classification_source=classification_source,
                            outcome="rejected",
                            started_at=started_at,
                            fingerprint=fingerprint,
                            error_code="idempotency_key_reused",
                        )
                        raise TITOError(
                            "idempotency_key_reused",
                            409,
                            "Idempotency-Key was reused with a different request",
                        )
                    await self._record_async(
                        state,
                        "replay",
                        {"call_id": call_id, "turn_id": state.last_call.turn_id},
                    )
                    record = self._call_record(
                        state,
                        call_id=call_id,
                        kind=kind,
                        classification_source=classification_source,
                        outcome="replayed",
                        started_at=started_at,
                        fingerprint=fingerprint,
                        prompt_hash=state.last_call.prepared_prompt_hash,
                        turn_id=state.last_call.turn_id,
                    )
                    if prepared_event is not None:
                        prepared_event.set()
                    return TITOCallResult(
                        response=MappingProxyType(_freeze_json(state.last_call.response)),
                        call=record,
                        turn_id=state.last_call.turn_id,
                        replayed=True,
                    )

            phase = "prepare"
            if self.max_policy_calls is not None and state.policy_sampler_calls >= self.max_policy_calls:
                raise TITOError("tito_policy_call_limit", 400, "trajectory policy call limit reached")
            plan = await self._prepare_policy(state, request, contract, fingerprint)
            prompt_hash = plan.prepared_prompt_hash
            parent_id = plan.parent.turn_id if plan.parent is not None else None
            phase = "sampling_admission"
            sampling_kwargs = self._sampling_kwargs(state, request)
            include_routing = bool(sampling_kwargs.get("include_routing_matrix", False))
            include_top_sampling = bool(sampling_kwargs.get("top_sampling_logprobs"))
            include_sampling_mask = bool(sampling_kwargs.get("sampling_mask"))
            include_sample_extra = bool(sampling_kwargs.get("sample_extra_tokens"))
            if plan.segment is not None:
                prior = plan.segment.turns[-1]
                if (
                    (prior.routing_matrices is not None) != include_routing
                    or (prior.top_sampling_references is not None) != include_top_sampling
                    or (prior.sampling_mask_references is not None) != include_sampling_mask
                    or (prior.sample_extra_references is not None) != include_sample_extra
                ):
                    # Replay metadata must cover every sampled turn in a segment.
                    # A fresh segment requests the complete prompt's routes.
                    state.metrics.increment("lineage/boundary_reason_sampling_evidence_change")
                    plan = replace(
                        plan,
                        segment=None,
                        start_reason="sampling_evidence_change",
                        prompt_disposition="new_segment",
                        realign_from_token=None,
                        realigned_masked_tokens=0,
                    )
            prepare_arrays: Mapping[str, Sequence[Any]] = {
                "prepared_prompt_ids": plan.prepared_prompt_ids,
            }
            phase = "debug_prepare"
            await self._record_async(
                state,
                "prepare",
                {
                    "call_id": call_id,
                    "call_kind": kind,
                    "classification_source": classification_source,
                    "request_fingerprint": fingerprint,
                    "render_contract_id": contract,
                    "prompt_hash": prompt_hash,
                    "prompt_tokens": len(plan.prepared_prompt_ids),
                    "disposition": plan.prompt_disposition,
                    "prefix_match_tokens": plan.prefix_match_tokens,
                    "realign_from_token": plan.realign_from_token,
                    "realigned_masked_tokens": plan.realigned_masked_tokens,
                    "prompt_mode": plan.prompt_mode,
                    "incremental_contract_id": plan.incremental_contract_id,
                    "incremental_junction_kind": plan.incremental_junction_kind,
                    "incremental_checkpoint_trim_tokens": plan.incremental_checkpoint_trim_tokens,
                    "incremental_fallback_reason": (plan.incremental_fallback_reason),
                    "segment_id": plan.segment.segment_id if plan.segment is not None else None,
                    "start_reason": plan.start_reason,
                    "close_reason": None,
                    "prior_checkpoint_hash": (
                        _hash_tokens(plan.parent.exact_checkpoint_ids) if plan.parent is not None else None
                    ),
                    "requested_output_tokens": plan.requested_output_tokens,
                    "effective_output_tokens": plan.effective_output_tokens,
                    "context_remaining_tokens": plan.context_remaining_tokens,
                    "request": request.canonical_value(),
                    "sampling": request.sampling_value(),
                    "adapter_metadata": dict(request.adapter_metadata),
                },
                prepare_arrays,
            )
            phase = "sampling_admission"
            if include_routing and self.incremental_prompt_routing:
                retained = 0
                if plan.segment is not None:
                    if plan.prompt_disposition == "realign":
                        retained = plan.realign_from_token or 0
                    else:
                        retained = plan.prefix_match_tokens or 0
                sampling_kwargs["echo_last"] = len(plan.prepared_prompt_ids) - retained
            if state.sampler_calls:
                state.metrics.increment("cache/affinity_reused")
            state.sampler_calls += 1
            state.policy_sampler_calls += 1
            logical_request_id = uuid.uuid4().hex
            stop_sequences = self._renderer_stop_sequences(request)
            await self._record_async(
                state,
                "inference_start",
                {
                    "call_id": call_id,
                    "prompt_hash": plan.prepared_prompt_hash,
                    "model": str(getattr(self.sampler, "model", request.model)),
                    "max_tokens": plan.effective_output_tokens,
                    "temperature": (
                        self.default_temperature if self.default_temperature is not None else request.temperature
                    ),
                    "stop": stop_sequences,
                    "sampling": sampling_kwargs,
                    "logical_request_id": logical_request_id,
                    "serving_affinity_key_hash": hashlib.sha256(state.serving_affinity_key.encode("utf-8")).hexdigest(),
                },
            )
            # The HTTP sidecar may commit a streamed 200 as soon as this event
            # fires. Keep it after every deterministic admission/preparation
            # step so an invalid request is still returned as a normal JSON
            # error rather than an error event inside a successful stream.
            if prepared_event is not None:
                prepared_event.set()
            phase = "inference"
            sampler_started_at = time.monotonic()
            sampled = await self.sampler.sample_with_prompt_tokens_result(
                list(plan.prepared_prompt_ids),
                max_tokens=plan.effective_output_tokens,
                temperature=(self.default_temperature if self.default_temperature is not None else request.temperature),
                stop=stop_sequences,
                prompt_cache_key=state.serving_affinity_key,
                additional_headers_snapshot=self._backend_headers_for_call(state),
                logical_request_id=logical_request_id,
                **sampling_kwargs,
            )
            await self._record_async(
                state,
                "completion_received",
                {
                    "call_id": call_id,
                    "logical_request_id": sampled.logical_request_id,
                    "upstream_response_id": sampled.upstream_response_id,
                    "completions": [
                        {"text": item.text, "finish_reason": item.finish_reason, "prompt_len": item.prompt_len}
                        for item in sampled.completions
                    ],
                },
                {f"completion_{index}_full_tokens": item.full_tokens for index, item in enumerate(sampled.completions)},
            )
            phase = "completion_validation"
            prompt_routes = None
            prompt_route_start = None
            if include_routing and self.incremental_prompt_routing:
                original = sampled.completions[0]
                count = original.echoed_prompt_logprob_count
                expected_count = min(sampling_kwargs["echo_last"], max(0, original.prompt_len - 1))
                if count != expected_count or original.routing_matrices is None:
                    raise self._completion_error(
                        "tito_completion_alignment_error", "incremental prompt routing length mismatch"
                    )
                prompt_routes = freeze_routing(original.routing_matrices[:count])
                prompt_route_start = original.prompt_len - 1 - count
                normalized = replace(
                    original,
                    inference_logprobs=(
                        None if original.inference_logprobs is None else original.inference_logprobs[count:]
                    ),
                    sampling_logprobs=(
                        None if original.sampling_logprobs is None else original.sampling_logprobs[count:]
                    ),
                    routing_matrices=original.routing_matrices[count:],
                    logprobs_echoed=False,
                    echoed_prompt_logprob_count=0,
                )
                sampled = replace(sampled, completions=[normalized])
            completion = self._validate_completion(
                plan,
                sampled,
                include_routing,
                include_top_sampling,
                include_sampling_mask,
                include_sample_extra,
            )
            phase = "parser"
            malformed_tool_error = None
            try:
                parsed = self._parse(request, completion)
            except TITOError as exc:
                if (
                    state.terminalizing
                    or state.discard_error is not None
                    or classification_source == "fail_closed"
                    or exc.code != "tito_sdk_parse_error"
                    or not _is_retained_tool_reason(exc.context)
                    or not _has_exact_tool_sample(
                        completion.finish_reason, completion.sampling_logprobs, completion.completion_len
                    )
                ):
                    raise
                malformed_tool_error = exc
                # An internal terminal turn can preserve the sample without
                # inventing an executable tool call or a response emission.
                parsed = TITOParsedAssistant(
                    message={"role": "assistant", "content": ""},
                    output_kind="malformed_tool_call",
                )
            else:
                state.metrics.increment("parser/success")

            is_new_segment = plan.segment is None
            segment = plan.segment or _Segment(
                segment_id=uuid.uuid4().hex,
                start_reason=plan.start_reason or "new_segment",
                render_contract_id=plan.render_contract_id,
            )
            output_ids = tuple(completion.full_tokens[completion.prompt_len :])
            turn_id = uuid.uuid4().hex
            response = self._response(
                turn_id,
                parsed,
                completion.finish_reason,
                str(getattr(self.sampler, "model", request.model)),
                usage=self._usage(
                    prompt_tokens=len(plan.prepared_prompt_ids),
                    completion_tokens=len(output_ids),
                    server_metrics=sampled.server_metrics,
                ),
            )
            turn = TITOTurn(
                turn_id=turn_id,
                parent_turn_id=parent_id,
                request=request,
                assistant=parsed,
                exact_prompt_ids=plan.prepared_prompt_ids,
                exact_completion_ids=output_ids,
                inference_logprobs=(
                    tuple(completion.inference_logprobs) if completion.inference_logprobs is not None else None
                ),
                sampling_logprobs=(
                    tuple(completion.sampling_logprobs) if completion.sampling_logprobs is not None else None
                ),
                prompt_routing_start=prompt_route_start,
                prompt_routing_matrices=prompt_routes,
                routing_matrices=(
                    freeze_routing(completion.routing_matrices) if completion.routing_matrices is not None else None
                ),
                top_sampling_references=completion.top_sampling_references,
                sampling_mask_references=completion.sampling_mask_references,
                sample_extra_references=completion.sample_extra_references,
                response_id=str(response["id"]),
                finish_reason=completion.finish_reason,
                prompt_disposition=plan.prompt_disposition,
                prefix_match_tokens=plan.prefix_match_tokens,
                realign_from_token=plan.realign_from_token,
                realigned_masked_tokens=plan.realigned_masked_tokens,
                prompt_mode=plan.prompt_mode,
                incremental_contract_id=plan.incremental_contract_id,
                incremental_junction_kind=plan.incremental_junction_kind,
                incremental_checkpoint_trim_tokens=plan.incremental_checkpoint_trim_tokens,
                incremental_fallback_reason=plan.incremental_fallback_reason,
                requested_output_tokens=plan.requested_output_tokens,
                effective_output_tokens=plan.effective_output_tokens,
                context_remaining_tokens=plan.context_remaining_tokens,
                server_metrics=sampled.server_metrics,
                sampler_wall_seconds=sampled.wall_seconds,
                logical_request_id=sampled.logical_request_id,
                upstream_response_id=sampled.upstream_response_id,
                upstream_attempts=sampled.attempts,
                server_attempts=sampled.server_attempts,
                parser_fallback=parsed.parser_fallback,
            )
            if malformed_tool_error is not None:
                if is_new_segment:
                    state.segments.append(segment)
                elif (
                    state.drift_policy.on_length_truncation == "continue"
                    and segment.closed_reason == "length_truncation"
                    and segment.turns[-1] is plan.parent
                ):
                    segment.closed_reason = None
                segment.turns.append(turn)
                segment.closed_reason = "malformed_tool_call"
                state.latest_segment = segment
                state.discard_error = malformed_tool_error
                state.malformed_tool_call_id = call_id
                malformed_turn_id = turn_id
                raise malformed_tool_error

            commit_payload = {
                "call_id": call_id,
                "turn_id": turn_id,
                "segment_id": segment.segment_id,
                "parent_turn_id": parent_id,
                "segment_start_reason": segment.start_reason if is_new_segment else None,
                "prior_segment_id": None,
                "prior_segment_close_reason": None,
                "segment_close_reason": ("length_truncation" if completion.finish_reason == "length" else None),
                "prompt_disposition": plan.prompt_disposition,
                "prefix_match_tokens": plan.prefix_match_tokens,
                "realign_from_token": plan.realign_from_token,
                "realigned_masked_tokens": plan.realigned_masked_tokens,
                "prompt_mode": plan.prompt_mode,
                "incremental_contract_id": plan.incremental_contract_id,
                "incremental_junction_kind": plan.incremental_junction_kind,
                "incremental_checkpoint_trim_tokens": plan.incremental_checkpoint_trim_tokens,
                "incremental_fallback_reason": plan.incremental_fallback_reason,
                "finish_reason": completion.finish_reason,
                "completion_tokens": len(output_ids),
                "logical_request_id": sampled.logical_request_id,
                "upstream_response_id": sampled.upstream_response_id,
                "upstream_attempts": sampled.attempts,
                "server_attempts": [_server_attempt_value(attempt) for attempt in sampled.server_attempts],
                "sampler_wall_seconds": sampled.wall_seconds,
                "server_metrics": vars(sampled.server_metrics) if sampled.server_metrics is not None else None,
                "assistant": dict(parsed.message),
                "parser_fallback": parsed.parser_fallback,
                "output_kind": parsed.output_kind,
                "completion_text": completion.text,
                "response": response,
            }
            commit_arrays = {
                "completion_ids": output_ids,
                **(
                    {"inference_logprobs": completion.inference_logprobs}
                    if completion.inference_logprobs is not None
                    else {}
                ),
                **(
                    {"sampling_logprobs": completion.sampling_logprobs}
                    if completion.sampling_logprobs is not None
                    else {}
                ),
                **(
                    {"routing_matrices": routing_to_wire(completion.routing_matrices)}
                    if completion.routing_matrices is not None
                    else {}
                ),
                **(
                    {"top_sampling_references": routing_to_wire(completion.top_sampling_references)}
                    if completion.top_sampling_references is not None
                    else {}
                ),
                **(
                    {"sampling_mask_references": routing_to_wire(completion.sampling_mask_references)}
                    if completion.sampling_mask_references is not None
                    else {}
                ),
                **(
                    {"sample_extra_references": routing_to_wire(completion.sample_extra_references)}
                    if completion.sample_extra_references is not None
                    else {}
                ),
            }

            def apply_commit() -> TITOCallResult:
                if is_new_segment:
                    state.segments.append(segment)
                elif (
                    state.drift_policy.on_length_truncation == "continue"
                    and segment.closed_reason == "length_truncation"
                    and segment.turns[-1] is plan.parent
                ):
                    segment.closed_reason = None
                segment.turns.append(turn)
                state.latest_segment = segment
                key = len(request.messages) + 1
                state.checkpoints.setdefault(key, []).append((segment, turn))
                state.metrics.increment(f"lineage/{plan.prompt_disposition}")
                state.metrics.increment(f"prompt_construction/{plan.prompt_mode}")
                if plan.incremental_fallback_reason is not None:
                    state.metrics.increment("prompt_construction/incremental_fallback")
                if plan.incremental_checkpoint_trim_tokens:
                    state.metrics.increment(
                        "prompt_construction/incremental_checkpoint_trim_tokens",
                        plan.incremental_checkpoint_trim_tokens,
                    )
                if plan.prompt_disposition == "realign":
                    state.metrics.increment(
                        "lineage/realigned_masked_tokens",
                        plan.realigned_masked_tokens,
                    )
                if completion.finish_reason == "length":
                    segment.closed_reason = "length_truncation"
                    state.metrics.increment("lineage/boundary_reason_length_closed")
                state.last_policy_commit_at = time.time()
                state.metrics.observe("turn/prompt_tokens", len(plan.prepared_prompt_ids))
                state.metrics.observe("turn/completion_tokens", len(output_ids))
                state.metrics.observe("turn/context_remaining_tokens", plan.context_remaining_tokens)
                state.metrics.observe("turn/effective_output_tokens", plan.effective_output_tokens)
                state.metrics.observe("turn/inter_call_gap_seconds", inter_call_gap)
                finish_reason_label = (
                    completion.finish_reason
                    if completion.finish_reason in {"stop", "length", "tool_calls", "content_filter"}
                    else "other"
                )
                state.metrics.increment(f"calls/finish_reason_{finish_reason_label}")
                if idempotency_key is not None:
                    state.last_call = _LastCall(
                        idempotency_key=idempotency_key,
                        request_fingerprint=fingerprint,
                        prepared_prompt_hash=plan.prepared_prompt_hash,
                        turn_id=turn_id,
                        response=_freeze_json(response),
                        parent=plan.parent,
                    )
                else:
                    state.last_call = None
                record = self._call_record(
                    state,
                    call_id=call_id,
                    kind=kind,
                    classification_source=classification_source,
                    outcome="succeeded",
                    started_at=started_at,
                    fingerprint=fingerprint,
                    prompt_hash=plan.prepared_prompt_hash,
                    turn_id=turn_id,
                    sampled=sampled,
                )
                state.metrics.observe(
                    "turn/request_wall_seconds",
                    record.ended_at - record.started_at,
                )
                return TITOCallResult(
                    response=MappingProxyType(_freeze_json(response)),
                    call=record,
                    turn_id=turn_id,
                )

            # The strict debug barrier and cursor advance are one shielded
            # operation. A cancellation is propagated only after both have
            # completed, so durable evidence and in-memory state cannot split.
            phase = "debug_commit"
            return await self._record_and_apply_async(
                state,
                "commit",
                commit_payload,
                commit_arrays,
                apply_commit,
                # Once both the durable commit record and cursor transition
                # exist, the caller needs the committed turn ID even if a
                # transport cancellation raced the barrier. The HTTP sidecar
                # then records the response as ambiguous instead of silently
                # dropping a trainable action.
                return_after_cancelled_commit=True,
            )
        except asyncio.CancelledError as exc:
            if not any(record.call_id == call_id for record in state.calls):
                self._call_record(
                    state,
                    call_id=call_id,
                    kind=kind,
                    classification_source=classification_source,
                    outcome="cancelled",
                    started_at=started_at,
                    fingerprint=fingerprint,
                    prompt_hash=prompt_hash,
                    sampled=sampled,
                    sampler_wall_seconds=(
                        time.monotonic() - sampler_started_at
                        if sampled is None and sampler_started_at is not None
                        else None
                    ),
                    logical_request_id=(getattr(exc, "logical_request_id", None) or logical_request_id),
                    attempts=getattr(exc, "attempts", 1 if sampler_started_at is not None else None),
                    server_attempts=getattr(exc, "server_attempts", None),
                )
            raise
        except TITOError as exc:
            if not any(record.call_id == call_id for record in state.calls):
                if exc.code == "tito_sdk_parse_error":
                    state.metrics.increment("parser/model_malformed")
                # Wire status and accounting disposition are separate: a
                # renderer rejection is a trajectory-local model outcome,
                # while unexpected parser failures are recorded as failed.
                outcome: TITOCallOutcome = (
                    "model_malformed"
                    if exc.code == "tito_sdk_parse_error"
                    else "failed"
                    if exc.discard_trajectory
                    else "rejected"
                    if exc.status < 500
                    else "failed"
                )
                sampler_wall_seconds = (
                    time.monotonic() - sampler_started_at
                    if sampled is None and sampler_started_at is not None
                    else None
                )
                if exc.code == "tito_debug_storage_error":
                    self._call_record(
                        state,
                        call_id=call_id,
                        kind=kind,
                        classification_source=classification_source,
                        outcome="failed",
                        started_at=started_at,
                        fingerprint=fingerprint,
                        prompt_hash=prompt_hash,
                        sampled=sampled,
                        sampler_wall_seconds=sampler_wall_seconds,
                        logical_request_id=logical_request_id,
                        attempts=(1 if sampler_started_at is not None else None),
                        error_code=exc.code,
                    )
                else:
                    await self._record_call_terminal(
                        state,
                        event="call_terminal",
                        call_id=call_id,
                        kind=kind,
                        classification_source=classification_source,
                        outcome=outcome,
                        started_at=started_at,
                        fingerprint=fingerprint,
                        prompt_hash=prompt_hash,
                        sampled=sampled,
                        sampler_wall_seconds=sampler_wall_seconds,
                        error_code=exc.code,
                        turn_id=malformed_turn_id,
                        error=exc,
                        phase=phase,
                        request=request,
                        logical_request_id=logical_request_id,
                        attempts=(1 if sampler_started_at is not None else None),
                    )
            raise
        except Exception as exc:
            mapped = self._operation_error(exc, phase)
            mapped.__cause__ = exc
            for name in ("logical_request_id", "attempts", "server_attempts"):
                value = getattr(exc, name, None)
                if value is not None:
                    setattr(mapped, name, value)
            await self._record_call_terminal(
                state,
                event="call_terminal",
                call_id=call_id,
                kind=kind,
                classification_source=classification_source,
                outcome="failed",
                started_at=started_at,
                fingerprint=fingerprint,
                prompt_hash=prompt_hash,
                sampled=sampled,
                sampler_wall_seconds=(
                    time.monotonic() - sampler_started_at
                    if sampled is None and sampler_started_at is not None
                    else None
                ),
                error_code=mapped.code,
                error=mapped,
                phase=phase,
                request=request,
                logical_request_id=logical_request_id,
                attempts=(1 if sampler_started_at is not None else None),
            )
            raise mapped from exc
        finally:
            state.policy_in_flight = False
            state.policy_task = None
            if policy_lock_acquired:
                state.policy_lock.release()

    async def _complete_auxiliary(
        self,
        state: _TrajectoryState,
        request: TITOChatRequest,
        *,
        call_id: str,
        classification_source: str,
        started_at: float,
        prepared_event: asyncio.Event | None,
    ) -> TITOCallResult:
        sampled: SampledRequestResult | None = None
        sampler_started_at: float | None = None
        logical_request_id: str | None = None
        phase = "full_render"
        try:
            prompt = await self._render_full(state, request)
            phase = "budget"
            _requested, effective, _remaining = self._budget(state, request, len(prompt))
            contract = self.renderer.render_contract_id(request)
            prompt_hash = _hash_tokens(prompt)
            phase = "debug_prepare"
            await self._record_async(
                state,
                "auxiliary_prepare",
                {
                    "call_id": call_id,
                    "call_kind": "auxiliary",
                    "classification_source": classification_source,
                    "render_contract_id": contract,
                    "prompt_hash": prompt_hash,
                    "prompt_tokens": len(prompt),
                    "requested_output_tokens": _requested,
                    "effective_output_tokens": effective,
                    "context_remaining_tokens": _remaining,
                    "request": request.canonical_value(),
                    "sampling": request.sampling_value(),
                    "adapter_metadata": dict(request.adapter_metadata),
                },
                {"prepared_prompt_ids": prompt},
            )
            phase = "sampling_admission"
            # Auxiliary outputs are never trained, so they skip probability-head and replay-mask publication.
            sampling_kwargs = self._sampling_kwargs(state, request)
            excluded = {"top_sampling_logprobs", "top_sampling_format", "sampling_mask", "sample_extra_tokens", "sample_extra_format"}
            sampling_kwargs = {key: value for key, value in sampling_kwargs.items() if key not in excluded}
            if state.sampler_calls:
                state.metrics.increment("cache/affinity_reused")
            state.sampler_calls += 1
            logical_request_id = uuid.uuid4().hex
            stop_sequences = self._renderer_stop_sequences(request)
            await self._record_async(
                state,
                "auxiliary_inference_start",
                {
                    "call_id": call_id,
                    "prompt_hash": prompt_hash,
                    "model": str(getattr(self.sampler, "model", request.model)),
                    "max_tokens": effective,
                    "temperature": (
                        self.default_temperature if self.default_temperature is not None else request.temperature
                    ),
                    "stop": stop_sequences,
                    "sampling": sampling_kwargs,
                    "logical_request_id": logical_request_id,
                },
            )
            if prepared_event is not None:
                prepared_event.set()
            phase = "inference"
            sampler_started_at = time.monotonic()
            sampled = await self.sampler.sample_with_prompt_tokens_result(
                list(prompt),
                max_tokens=effective,
                temperature=(self.default_temperature if self.default_temperature is not None else request.temperature),
                stop=stop_sequences,
                prompt_cache_key=state.serving_affinity_key,
                additional_headers_snapshot=self._backend_headers_for_call(state),
                logical_request_id=logical_request_id,
                **sampling_kwargs,
            )
            await self._record_async(
                state,
                "completion_received",
                {
                    "call_id": call_id,
                    "logical_request_id": sampled.logical_request_id,
                    "upstream_response_id": sampled.upstream_response_id,
                    "completions": [
                        {"text": item.text, "finish_reason": item.finish_reason, "prompt_len": item.prompt_len}
                        for item in sampled.completions
                    ],
                },
                {f"completion_{index}_full_tokens": item.full_tokens for index, item in enumerate(sampled.completions)},
            )
            phase = "completion_validation"
            completion = self._validate_completion(
                _TurnPlan(
                    request=request,
                    render_contract_id=contract,
                    request_fingerprint="",
                    prepared_prompt_ids=prompt,
                    prepared_prompt_hash=prompt_hash,
                    prompt_disposition="new_segment",
                    prefix_match_tokens=None,
                    realign_from_token=None,
                    realigned_masked_tokens=0,
                    prompt_mode="full_history",
                    incremental_contract_id=None,
                    incremental_junction_kind=None,
                    incremental_checkpoint_trim_tokens=0,
                    incremental_fallback_reason=None,
                    segment=None,
                    start_reason=None,
                    requested_output_tokens=_requested,
                    effective_output_tokens=effective,
                    context_remaining_tokens=_remaining,
                ),
                sampled,
                bool(sampling_kwargs.get("include_routing_matrix", False)),
                include_top_sampling=False,
            )
            phase = "parser"
            parsed = self._parse(request, completion)
            state.metrics.increment("parser/success")
            output_ids = tuple(completion.full_tokens[completion.prompt_len :])
            response = self._response(
                uuid.uuid4().hex,
                parsed,
                completion.finish_reason,
                str(getattr(self.sampler, "model", request.model)),
                usage=self._usage(
                    prompt_tokens=len(prompt),
                    completion_tokens=len(output_ids),
                    server_metrics=sampled.server_metrics,
                ),
            )
            phase = "debug_complete"
            await self._record_async(
                state,
                "auxiliary_complete",
                {
                    "call_id": call_id,
                    "finish_reason": completion.finish_reason,
                    "logical_request_id": sampled.logical_request_id,
                    "upstream_response_id": sampled.upstream_response_id,
                    "upstream_attempts": sampled.attempts,
                    "server_attempts": [_server_attempt_value(attempt) for attempt in sampled.server_attempts],
                    "sampler_wall_seconds": sampled.wall_seconds,
                    "server_metrics": vars(sampled.server_metrics) if sampled.server_metrics is not None else None,
                    "assistant": dict(parsed.message),
                    "parser_fallback": parsed.parser_fallback,
                    "output_kind": parsed.output_kind,
                    "completion_text": completion.text,
                    "response": response,
                },
                {
                    "completion_ids": output_ids,
                    **(
                        {"inference_logprobs": completion.inference_logprobs}
                        if completion.inference_logprobs is not None
                        else {}
                    ),
                    **(
                        {"sampling_logprobs": completion.sampling_logprobs}
                        if completion.sampling_logprobs is not None
                        else {}
                    ),
                    **(
                        {"routing_matrices": routing_to_wire(completion.routing_matrices)}
                        if completion.routing_matrices is not None
                        else {}
                    ),
                },
            )
            finish_reason_label = (
                completion.finish_reason
                if completion.finish_reason in {"stop", "length", "tool_calls", "content_filter"}
                else "other"
            )
            state.metrics.increment(f"calls/finish_reason_{finish_reason_label}")
            record = self._call_record(
                state,
                call_id=call_id,
                kind="auxiliary",
                classification_source=classification_source,
                outcome="succeeded",
                started_at=started_at,
                sampled=sampled,
                sampler_wall_seconds=(
                    time.monotonic() - sampler_started_at
                    if sampled is None and sampler_started_at is not None
                    else None
                ),
            )
            return TITOCallResult(response=MappingProxyType(response), call=record, turn_id=None)
        except asyncio.CancelledError as exc:
            self._call_record(
                state,
                call_id=call_id,
                kind="auxiliary",
                classification_source=classification_source,
                outcome="cancelled",
                started_at=started_at,
                sampled=sampled,
                sampler_wall_seconds=(
                    time.monotonic() - sampler_started_at
                    if sampled is None and sampler_started_at is not None
                    else None
                ),
                logical_request_id=(getattr(exc, "logical_request_id", None) or logical_request_id),
                attempts=getattr(exc, "attempts", 1 if sampler_started_at is not None else None),
                server_attempts=getattr(exc, "server_attempts", None),
            )
            raise
        except TITOError as exc:
            if exc.code == "tito_sdk_parse_error":
                state.metrics.increment("parser/model_malformed")
            outcome: TITOCallOutcome = (
                "model_malformed"
                if exc.code == "tito_sdk_parse_error"
                else "failed"
                if exc.discard_trajectory
                else "rejected"
                if exc.status < 500
                else "failed"
            )
            sampler_wall_seconds = (
                time.monotonic() - sampler_started_at if sampled is None and sampler_started_at is not None else None
            )
            if exc.code == "tito_debug_storage_error":
                self._call_record(
                    state,
                    call_id=call_id,
                    kind="auxiliary",
                    classification_source=classification_source,
                    outcome="failed",
                    started_at=started_at,
                    sampled=sampled,
                    sampler_wall_seconds=sampler_wall_seconds,
                    logical_request_id=logical_request_id,
                    attempts=(1 if sampler_started_at is not None else None),
                    error_code=exc.code,
                )
            else:
                await self._record_call_terminal(
                    state,
                    event="auxiliary_terminal",
                    call_id=call_id,
                    kind="auxiliary",
                    classification_source=classification_source,
                    outcome=outcome,
                    started_at=started_at,
                    fingerprint=None,
                    prompt_hash=None,
                    sampled=sampled,
                    sampler_wall_seconds=sampler_wall_seconds,
                    error_code=exc.code,
                    error=exc,
                    phase=phase,
                    request=request,
                    logical_request_id=logical_request_id,
                    attempts=(1 if sampler_started_at is not None else None),
                )
            raise
        except Exception as exc:
            mapped = self._operation_error(exc, phase)
            mapped.__cause__ = exc
            for name in ("logical_request_id", "attempts", "server_attempts"):
                value = getattr(exc, name, None)
                if value is not None:
                    setattr(mapped, name, value)
            await self._record_call_terminal(
                state,
                event="auxiliary_terminal",
                call_id=call_id,
                kind="auxiliary",
                classification_source=classification_source,
                outcome="failed",
                started_at=started_at,
                sampled=sampled,
                sampler_wall_seconds=(
                    time.monotonic() - sampler_started_at
                    if sampled is None and sampler_started_at is not None
                    else None
                ),
                error_code=mapped.code,
                fingerprint=None,
                prompt_hash=None,
                error=mapped,
                phase=phase,
                request=request,
                logical_request_id=logical_request_id,
                attempts=(1 if sampler_started_at is not None else None),
            )
            raise mapped from exc

    @staticmethod
    def _last_policy_turn(state: _TrajectoryState) -> TITOTurn | None:
        return state.latest_segment.turns[-1] if state.latest_segment is not None else None

    def record_response_emission(
        self,
        trajectory_id: str,
        turn_id: str,
        emission: TITOEmission,
        *,
        wire_evidence: Mapping[str, Any] | None = None,
    ) -> TITOResponseAttempt:
        # A rollout may start abandonment after the policy commit but while
        # the HTTP handler is still writing the response. The terminalizer
        # cancels and awaits that handler; its cancellation path must be able
        # to record the honest ambiguous emission before the terminal marker.
        state = self._state
        if state is None or state.trajectory_id != trajectory_id:
            state = self._require_active(trajectory_id)
        if not any(turn.turn_id == turn_id for segment in state.segments for turn in segment.turns):
            raise ValueError(f"unknown committed turn: {turn_id}")
        attempt = TITOResponseAttempt(
            attempt_id=uuid.uuid4().hex,
            turn_id=turn_id,
            emission=emission,
            created_at=time.time(),
        )
        self._record(
            state,
            "response_emission",
            {
                "attempt_id": attempt.attempt_id,
                "turn_id": turn_id,
                "emission": emission,
                "wire": dict(wire_evidence or {}),
            },
        )
        state.response_attempts.append(attempt)
        state.metrics.increment(f"transport/response_emission_{emission}")
        return attempt

    async def record_response_emission_async(
        self,
        trajectory_id: str,
        turn_id: str,
        emission: TITOEmission,
        *,
        wire_evidence: Mapping[str, Any] | None = None,
    ) -> TITOResponseAttempt:
        state = self._state
        if state is None or state.trajectory_id != trajectory_id:
            state = self._require_active(trajectory_id)
        if not any(turn.turn_id == turn_id for segment in state.segments for turn in segment.turns):
            raise ValueError(f"unknown committed turn: {turn_id}")
        attempt = TITOResponseAttempt(
            attempt_id=uuid.uuid4().hex,
            turn_id=turn_id,
            emission=emission,
            created_at=time.time(),
        )
        payload = {
            "attempt_id": attempt.attempt_id,
            "turn_id": turn_id,
            "emission": emission,
            "wire": dict(wire_evidence or {}),
        }

        def apply_emission() -> TITOResponseAttempt:
            state.response_attempts.append(attempt)
            state.metrics.increment(f"transport/response_emission_{emission}")
            return attempt

        return await self._record_and_apply_async(
            state,
            "response_emission",
            payload,
            None,
            apply_emission,
        )

    @staticmethod
    def _terminal_closed_reason(status: TITOTrajectoryStatus) -> str:
        return {
            "completed": "trajectory_completed",
            "abandoned": "trajectory_abandoned",
            "failed": "trajectory_failed",
            "active": "trajectory_terminal",
        }[status]

    @staticmethod
    def _ensure_no_in_flight(state: _TrajectoryState) -> None:
        state.policy_waiters.difference_update({task for task in state.policy_waiters if task.done()})
        state.auxiliary_tasks.difference_update({task for task in state.auxiliary_tasks if task.done()})
        state.transport_tasks.difference_update({task for task in state.transport_tasks if task.done()})
        if state.policy_in_flight or state.policy_waiters or state.auxiliary_tasks or state.transport_tasks:
            raise TITOError(
                "tito_call_in_flight",
                409,
                "cannot terminalize while a sidecar call is in flight",
            )

    @staticmethod
    def _termination_reason(reason: str | None) -> str | None:
        if reason is None or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", reason):
            return reason
        return "caller_supplied_reason"

    def _begin_terminalization(
        self,
        state: _TrajectoryState,
        status: TITOTrajectoryStatus,
        reason: str | None,
        *,
        action: str,
    ) -> tuple[TITOTrajectoryStatus, str | None]:
        requested_status = status
        cause = state.discard_error
        if cause is not None:
            status, reason = "failed", cause.code
        state.termination_intent = _TerminationIntent(
            action=action,
            requested_status=requested_status,
            status=status,
            reason=self._termination_reason(reason),
            started_at=time.time(),
            cause_code=self._termination_reason(cause.code) if cause is not None else None,
            cause_origin=cause.origin if cause is not None else None,
        )
        state.terminalizing = True
        if self._prefix_boundaries:
            with state.prompt_prefix_lock:
                _PROMPT_PREFIX_CACHE.put(state.prompt_prefix_key, None)
        return status, reason

    def _clear_termination_intent(self, state: _TrajectoryState) -> None:
        if self._state is not state:
            return
        intent = state.termination_intent
        state.terminalizing = False
        state.termination_intent = None
        if intent is not None:
            try:
                context = intent.as_context()
                context.pop("terminal_reason", None)
                context.pop("cause_error_code", None)
                logger.warning("TITO terminalization did not complete", extra={"tito_termination": context})
            except Exception:
                pass

    def _terminal_payload(
        self,
        state: _TrajectoryState,
        status: TITOTrajectoryStatus,
        reason: str | None,
    ) -> Mapping[str, Any]:
        terminal_reason = self._terminal_closed_reason(status)
        return {
            "reason": reason,
            **(state.termination_intent.as_context() if state.termination_intent is not None else {}),
            "metrics": state.metrics.snapshot().flattened(),
            "segments": [
                {
                    "segment_id": segment.segment_id,
                    "start_reason": segment.start_reason,
                    "closed_reason": segment.closed_reason or terminal_reason,
                    "turns": len(segment.turns),
                }
                for segment in state.segments
            ],
        }

    def _retire_state(
        self,
        state: _TrajectoryState,
        status: TITOTrajectoryStatus,
        reason: str | None,
    ) -> _Tombstone:
        for segment in state.segments:
            if segment.closed_reason is None:
                segment.closed_reason = self._terminal_closed_reason(status)
        tombstone = _Tombstone(
            status=status,
            reason=reason,
            terminal_at=time.time(),
            metrics=state.metrics,
            termination_intent=replace(
                state.termination_intent
                or _TerminationIntent(
                    action=status, requested_status=status, status=status, reason=None, started_at=time.time()
                ),
                status=status,
                reason=self._termination_reason(reason),
            ),
        )
        self._state = None
        self._tombstone = tombstone
        return tombstone

    def _terminalize(
        self,
        state: _TrajectoryState,
        status: TITOTrajectoryStatus,
        reason: str | None,
        write_observer: bool = True,
    ) -> _Tombstone:
        self._ensure_no_in_flight(state)
        if write_observer and self.observer is not None:
            try:
                self.observer.close_trajectory(
                    state.trajectory_id,
                    status,
                    self._terminal_payload(state, status, reason),
                )
            except Exception as exc:
                self._handle_debug_close_error(state, exc)
        if self.failure_recorder is not None:
            self.failure_recorder.close_trajectory(state.trajectory_id, status)
        return self._retire_state(state, status, reason)

    @staticmethod
    def _handle_debug_close_error(state: _TrajectoryState, error: Exception) -> None:
        if state.discard_error is None:
            raise TITOError("tito_debug_storage_error", 507, f"local TITO debug close failed: {error}") from error
        state.discard_error.context["debug_storage_error"] = f"local TITO debug close failed: {error}"
        state.metadata = MappingProxyType(
            _freeze_json({**dict(state.metadata), "tito_failure": state.discard_error.as_error_record()})
        )
        logger.warning(
            "TITO debug close failed for discarded trajectory %s: %s",
            state.trajectory_id,
            type(error).__name__,
        )

    async def _terminalize_async(
        self,
        state: _TrajectoryState,
        status: TITOTrajectoryStatus,
        reason: str | None,
        write_observer: bool = True,
    ) -> _Tombstone:
        async def operation() -> _Tombstone:
            self._ensure_no_in_flight(state)
            observer = self.observer
            if write_observer and observer is not None:
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        _TITO_OBSERVER_EXECUTOR,
                        observer.close_trajectory,
                        state.trajectory_id,
                        status,
                        self._terminal_payload(state, status, reason),
                    )
                except Exception as exc:
                    self._handle_debug_close_error(state, exc)
            if self.failure_recorder is not None:
                await asyncio.get_running_loop().run_in_executor(
                    _TITO_OBSERVER_EXECUTOR,
                    self.failure_recorder.close_trajectory,
                    state.trajectory_id,
                    status,
                )
            return self._retire_state(state, status, reason)

        task = asyncio.create_task(operation())
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                tombstone = await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled
        return tombstone

    async def _cancel_and_terminalize(
        self,
        trajectory_id: str,
        status: Literal["abandoned", "failed"],
        reason: str,
    ) -> TITOTrajectoryArtifact:
        state = self._require_active(trajectory_id)
        current = asyncio.current_task()
        if (
            current is state.policy_task
            or current in state.policy_waiters
            or current in state.auxiliary_tasks
            or current in state.transport_tasks
        ):
            raise TITOError(
                "tito_call_in_flight",
                409,
                "a sidecar call cannot terminalize its own trajectory",
            )
        status, reason = self._begin_terminalization(
            state, status, reason, action="fail" if status == "failed" else "abandon"
        )
        finished_at = time.time()
        prior_summary = {name: state.metrics.distributions.get(name) for name in self._trajectory_summary_names()}
        try:
            tasks = {
                task
                for task in ({state.policy_task} | state.policy_waiters | state.auxiliary_tasks | state.transport_tasks)
                if task is not None and task is not current and not task.done()
            }
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
                state.policy_waiters.difference_update(tasks)
                state.auxiliary_tasks.difference_update(tasks)
                state.transport_tasks.difference_update(tasks)
            self._observe_trajectory_summary(state, finished_at)
            try:
                await self._terminalize_async(state, status, reason)
            except BaseException as exc:
                if self._state is state:
                    if isinstance(exc, TITOError) and exc.code == "tito_debug_storage_error":
                        # Debug closure remains fail-closed, but a failed sink
                        # must not strand live token arrays after cancellation.
                        await self._terminalize_async(
                            state,
                            status,
                            f"{reason}_debug_failure",
                            False,
                        )
                    else:
                        self._restore_trajectory_summary(state, prior_summary)
                raise
            return self._trajectory_result(state, finished_at, status=status, reason=reason)
        finally:
            self._clear_termination_intent(state)

    async def _wait_for_transport(self, trajectory_id: str) -> None:
        state = self._require_active(trajectory_id)
        state.transport_tasks.difference_update({task for task in state.transport_tasks if task.done()})
        current = asyncio.current_task()
        if current in state.transport_tasks:
            raise TITOError(
                "tito_call_in_flight",
                409,
                "a sidecar response task cannot finish its own trajectory",
            )
        tasks = {task for task in state.transport_tasks if task is not current and not task.done()}
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            state.transport_tasks.difference_update(tasks)

    def _observe_trajectory_summary(self, state: _TrajectoryState, finished_at: float) -> None:
        policy_turns = sum(len(segment.turns) for segment in state.segments)
        state.metrics.observe("trajectory/policy_turns", policy_turns)
        state.metrics.observe("trajectory/segments", len(state.segments))
        state.metrics.observe("trajectory/wall_seconds", finished_at - state.started_at)
        model_input = sum(len(turn.exact_prompt_ids) for segment in state.segments for turn in segment.turns)
        sampled_output = sum(len(turn.exact_completion_ids) for segment in state.segments for turn in segment.turns)
        state.metrics.observe("trajectory/model_input_tokens", model_input)
        state.metrics.observe("trajectory/sampled_output_tokens", sampled_output)
        state.metrics.observe(
            "trajectory/pre_retention_segment_tokens",
            sum(len(segment.turns[-1].exact_checkpoint_ids) for segment in state.segments if segment.turns),
        )
        last = self._last_policy_turn(state)
        state.metrics.observe(
            "trajectory/final_context_tokens",
            len(last.exact_checkpoint_ids) if last is not None else 0,
        )

    @staticmethod
    def _trajectory_summary_names() -> tuple[str, ...]:
        return (
            "trajectory/policy_turns",
            "trajectory/segments",
            "trajectory/wall_seconds",
            "trajectory/model_input_tokens",
            "trajectory/sampled_output_tokens",
            "trajectory/pre_retention_segment_tokens",
            "trajectory/final_context_tokens",
        )

    def _restore_trajectory_summary(
        self,
        state: _TrajectoryState,
        prior: Mapping[str, Any],
    ) -> None:
        for name in self._trajectory_summary_names():
            value = prior.get(name)
            if value is None:
                state.metrics.distributions.pop(name, None)
            else:
                state.metrics.distributions[name] = value

    @staticmethod
    def _trajectory_result(
        state: _TrajectoryState,
        finished_at: float,
        *,
        status: Literal["completed", "abandoned", "failed"] = "completed",
        reason: str | None = None,
    ) -> TITOTrajectoryArtifact:
        metadata = state.metadata
        if state.malformed_tool_call_id is not None:
            metadata = MappingProxyType(
                {**metadata, "tito_malformed_tool_call_id": state.malformed_tool_call_id}
            )
        return TITOTrajectoryArtifact(
            trajectory_id=state.trajectory_id,
            serving_affinity_key_hash=hashlib.sha256(state.serving_affinity_key.encode("utf-8")).hexdigest(),
            metadata=metadata,
            status=status,
            terminal_reason=reason,
            segments=tuple(
                TITOSegmentResult(
                    segment_id=segment.segment_id,
                    start_reason=segment.start_reason,
                    render_contract_id=segment.render_contract_id,
                    turns=tuple(segment.turns),
                    closed_reason=segment.closed_reason,
                )
                for segment in state.segments
            ),
            calls=tuple(state.calls),
            response_attempts=tuple(state.response_attempts),
            metrics=state.metrics.snapshot(),
            started_at=state.started_at,
            finished_at=finished_at,
        )

    def _terminalize_sync_result(
        self,
        trajectory_id: str,
        status: Literal["completed", "abandoned", "failed"],
        reason: str | None,
    ) -> TITOTrajectoryArtifact:
        state = self._require_active(trajectory_id)
        state.transport_tasks.difference_update({task for task in state.transport_tasks if task.done()})
        self._ensure_no_in_flight(state)
        status, reason = self._begin_terminalization(
            state,
            status,
            reason,
            action={
                "completed": "finish",
                "abandoned": "abandon",
                "failed": "fail",
            }[status],
        )
        finished_at = time.time()
        prior_summary = {name: state.metrics.distributions.get(name) for name in self._trajectory_summary_names()}
        try:
            self._observe_trajectory_summary(state, finished_at)
            self._terminalize(state, status, reason)
        except BaseException:
            self._restore_trajectory_summary(state, prior_summary)
            raise
        finally:
            self._clear_termination_intent(state)
        return self._trajectory_result(
            state,
            finished_at,
            status=status,
            reason=reason,
        )

    def finish(self, trajectory_id: str) -> TITOTrajectoryArtifact:
        return self._terminalize_sync_result(trajectory_id, "completed", None)

    async def finish_async(self, trajectory_id: str) -> TITOTrajectoryArtifact:
        state = self._require_active(trajectory_id)
        status, reason = self._begin_terminalization(state, "completed", None, action="finish")
        try:
            self._ensure_no_in_flight(state)
            finished_at = time.time()
            prior_summary = {name: state.metrics.distributions.get(name) for name in self._trajectory_summary_names()}
            try:
                self._observe_trajectory_summary(state, finished_at)
                await self._terminalize_async(state, status, reason)
            except BaseException:
                if self._state is state:
                    self._restore_trajectory_summary(state, prior_summary)
                raise
            return self._trajectory_result(state, finished_at, status=status, reason=reason)
        finally:
            self._clear_termination_intent(state)

    def abandon(self, trajectory_id: str, reason: str) -> TITOTrajectoryArtifact:
        return self._terminalize_sync_result(trajectory_id, "abandoned", reason)

    def fail(self, trajectory_id: str, reason: str) -> TITOTrajectoryArtifact:
        return self._terminalize_sync_result(trajectory_id, "failed", reason)

    async def close(self) -> None:
        self._closing = True
        current = asyncio.current_task()
        state = self._state
        if state is not None:
            status, reason = self._begin_terminalization(state, "abandoned", "sidecar_shutdown", action="shutdown")
        tasks = {
            task
            for state in (() if state is None else (state,))
            for task in ({state.policy_task} | state.policy_waiters | state.auxiliary_tasks | state.transport_tasks)
            if task is not None and task is not current and not task.done()
        }
        for task in tasks:
            task.cancel()
        terminalization_error: TITOError | None = None
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if state is not None:
                try:
                    await self._terminalize_async(state, status, reason)
                except TITOError as exc:
                    if exc.code != "tito_debug_storage_error":
                        raise
                    terminalization_error = exc
                    await self._terminalize_async(
                        state,
                        status,
                        reason if state.discard_error is not None else "sidecar_shutdown_debug_failure",
                        False,
                    )
        finally:
            if state is not None:
                self._clear_termination_intent(state)
        if terminalization_error is not None:
            raise TITOError(
                "tito_debug_storage_error",
                507,
                f"failed to close debug evidence for the trajectory: {terminalization_error}",
            ) from terminalization_error


class TITOTrajectoryEngine:
    """Internal state machine for exactly one independent trajectory.

    ``_TrajectoryCore`` retains the proven token transaction while this
    object fixes its cardinality to one. The environment sidecar owns the only
    table of these engines; no ancestry or cross-engine state is represented.
    """

    def __init__(
        self,
        engine: _TrajectoryCore,
        trajectory_id: str,
    ) -> None:
        self._core = engine
        self.trajectory_id = trajectory_id
        self._terminal = False

    @property
    def sampler(self) -> _ExactTokenSampler:
        return self._core.sampler

    @property
    def is_terminal(self) -> bool:
        return self._terminal

    def require_active(
        self,
        *,
        count_terminal_request: bool = False,
        request_started_at: float | None = None,
    ) -> _TrajectoryState:
        return self._core._require_active(
            self.trajectory_id,
            count_terminal_request=count_terminal_request,
            request_started_at=request_started_at,
        )

    async def record_normalization_reject_async(
        self,
        *,
        started_at: float,
        error: BaseException,
        wire_request: Mapping[str, Any] | None,
        wire_request_body: str | None,
    ) -> None:
        await self._core.record_normalization_reject_async(
            self.trajectory_id,
            started_at=started_at,
            error=error,
            wire_request=wire_request,
            wire_request_body=wire_request_body,
        )

    async def complete(
        self,
        request: TITOChatRequest | Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        prepared_event: asyncio.Event | None = None,
    ) -> TITOCallResult:
        normalized = request if isinstance(request, TITOChatRequest) else TITOChatRequest.from_openai(request)
        return await self._core.complete(
            self.trajectory_id,
            normalized,
            idempotency_key=idempotency_key,
            prepared_event=prepared_event,
        )

    async def record_sidecar_failure(
        self, error: Exception, request: TITOChatRequest, *, started_at: float
    ) -> TITOError:
        """Preserve local failures that escape the normal completion boundary."""
        mapped = self._core._operation_error(error, "sidecar")
        mapped.__cause__ = error
        await self._core._record_call_terminal(
            self.require_active(),
            event="call_terminal",
            call_id=uuid.uuid4().hex,
            kind="policy",
            classification_source="sidecar",
            outcome="failed",
            started_at=started_at,
            fingerprint=None,
            prompt_hash=None,
            sampled=None,
            sampler_wall_seconds=None,
            error_code=mapped.code,
            error=mapped,
            phase="sidecar",
            request=request,
        )
        return mapped

    async def record_response_emission_async(
        self,
        turn_id: str,
        emission: TITOEmission,
        *,
        wire_evidence: Mapping[str, Any] | None = None,
    ) -> TITOResponseAttempt:
        return await self._core.record_response_emission_async(
            self.trajectory_id,
            turn_id,
            emission,
            wire_evidence=wire_evidence,
        )

    async def finish(self) -> TITOTrajectoryArtifact:
        try:
            await self._core._wait_for_transport(self.trajectory_id)
            return await self._core.finish_async(self.trajectory_id)
        finally:
            self._terminal = self._core._state is None

    async def abandon(self, reason: str = "caller_abandoned") -> TITOTrajectoryArtifact | None:
        if not self._terminal:
            try:
                return await self._core._cancel_and_terminalize(
                    self.trajectory_id,
                    "abandoned",
                    reason,
                )
            finally:
                self._terminal = self._core._state is None
        return None

    async def fail(self, reason: str) -> TITOTrajectoryArtifact | None:
        if not self._terminal:
            try:
                return await self._core._cancel_and_terminalize(
                    self.trajectory_id,
                    "failed",
                    reason,
                )
            finally:
                self._terminal = self._core._state is None
        return None

    async def close(self) -> TITOTrajectoryArtifact | None:
        if self._terminal:
            return None
        return await self.abandon("sidecar_shutdown")

    async def __aenter__(self) -> "TITOTrajectoryEngine":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if not self._terminal:
            await asyncio.shield(self.abandon("trajectory_scope_exit"))
