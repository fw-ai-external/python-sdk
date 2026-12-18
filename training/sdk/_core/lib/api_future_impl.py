from __future__ import annotations

import re
import time
import random
import asyncio
import logging
import traceback
import contextlib
from abc import ABC, abstractmethod
from enum import Enum
from typing import TYPE_CHECKING, Any, List, Type, TypeVar, Callable, cast
from dataclasses import dataclass

import httpx
import orjson

import fireworks.training.sdk._core as core
from fireworks.training.sdk import types
from fireworks.training.sdk.types import RequestErrorCategory
from fireworks.training.sdk.errors import (
    parse_retry_after,
    _tinker_source_error,
    _copy_training_error_source,
    _attach_training_error_source,
    _FireworksTrainingErrorSource,
)
from fireworks.training.sdk._core._response import async_to_streamed_response_wrapper
from fireworks.training.sdk._core._exceptions import RequestFailedError
from fireworks.training.sdk._core.lib.sync_only import sync_only
from fireworks.training.sdk._core.lib.telemetry import Telemetry
from fireworks.training.sdk._core.lib._pydantic_conv import deserialize_json_response
from fireworks.training.sdk._core.lib.capacity_retry import _is_retryable_capacity_409, _is_serverless_trainer_request
from fireworks.training.sdk._core.lib.retryable_exception import RetryableException
from fireworks.training.sdk.types.future_retrieve_request import FutureRetrieveRequest
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import APIFuture

if TYPE_CHECKING:
    from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder

from fireworks.training.sdk._wire import codec as wire_codec, transport as wire, training_v2_pb2 as wire_pb
from fireworks.training.sdk._core.proto.response_conv import PROTO_SUPPORTED_TYPES, deserialize_proto_response

logger = logging.getLogger(__name__)
# A pending poll can report queue status, I/O progress, or a cold checkpoint load.
# The SDK sets this module's own logger to ERROR to keep retry noise quiet.
pending_logger = logging.getLogger("fireworks.training.sdk.progress")

T = TypeVar("T")
U = TypeVar("U")

# Sentinel object to indicate that the function hasn't been called yet
_UNCOMPUTED = object()
_RETRIEVE_FUTURE_HEADER_TIMEOUT_SECONDS = 45.0
_RETRIEVE_FUTURE_BODY_IDLE_TIMEOUT_SECONDS = 45.0
_CHECKPOINT_LOADING_LOG_INTERVAL_SECONDS = 60.0
_BACKOFF_INITIAL_SECONDS = 0.5
_BACKOFF_MAX_SECONDS = 30.0
_BACKOFF_MAX_RETRY_AFTER_SECONDS = 60.0
_BACKOFF_JITTER_FACTOR = 0.25
_BACKOFF_MAX_EXPONENT = 10
_PROGRESS_PERCENT = re.compile(r"(\d+)%")
_DIAGNOSTIC_HEADERS = frozenset(
    {
        "content-type",
        "content-length",
        "content-encoding",
        "retry-after",
        "x-request-id",
        "x-fireworks-request-id",
        "x-fireworks-trace-id",
        "x-envoy-upstream-service-time",
        "server",
        "via",
    }
)


def _diagnostic_headers(headers: httpx.Headers) -> dict[str, str]:
    # Caller-defined headers may contain credentials under arbitrary names.
    # Capture only known diagnostic fields, on both sides of the request.
    return {name: value for name, value in headers.items() if name.lower() in _DIAGNOSTIC_HEADERS}


class QueueState(Enum):
    ACTIVE = "active"
    PAUSED_RATE_LIMIT = "paused_rate_limit"
    PAUSED_CAPACITY = "paused_capacity"
    UNKNOWN = "unknown"


class QueueStateObserver(ABC):
    @abstractmethod
    def on_queue_state_change(self, queue_state: QueueState, queue_state_reason: str | None) -> None:
        raise NotImplementedError


# Internal outcome types — `_fetch_via_rest` produces one of these, and
# `_handle_outcome` dispatches.


@dataclass
class _SuccessProto:
    proto_bytes: bytes


@dataclass
class _SuccessV2:
    """A done Training API v2 future and the response headers that name its IDs."""

    response: wire_pb.FutureResponse
    headers: httpx.Headers


@dataclass
class _SuccessJson:
    result_dict: dict[str, Any]


@dataclass
class _QueueSnapshot:
    running: bool
    estimated_wait_seconds: float | None = None

    @classmethod
    def from_json(cls, snapshot: Any) -> _QueueSnapshot | None:
        if not isinstance(snapshot, dict):
            return None
        if snapshot.get("running") is True:
            return cls(running=True)
        if snapshot.get("running") is not False:
            return None
        eta = snapshot.get("estimated_wait_seconds")
        return cls(running=False, estimated_wait_seconds=eta if type(eta) in (int, float) else None)

    def message(self) -> str:
        if self.running:
            return "Running"
        if self.estimated_wait_seconds is not None:
            return f"Queued: estimated start in ~{self.estimated_wait_seconds:.0f}s"
        return "Queued"


@dataclass
class _TryAgain:
    queue_state: QueueState
    queue_state_reason: str | None = None
    queue_snapshot: _QueueSnapshot | None = None


@dataclass
class _MetadataOnly:
    payload_size: int


@dataclass
class _Failed:
    error_message: str
    error_category: RequestErrorCategory
    _fireworks_training_error_source: _FireworksTrainingErrorSource | None = None


_Outcome = _SuccessProto | _SuccessV2 | _SuccessJson | _TryAgain | _MetadataOnly | _Failed


@dataclass
class _LoopState:
    """Mutable state carried across retry iterations of _result_async."""

    allow_metadata_only: bool = True
    connection_error_retries: int = 0
    bad_request_retries: int = 0


_MAX_BAD_REQUEST_RETRIES = 3


class _TransportErrorKind(Enum):
    """How the outer loop should react to a transport-layer error."""

    # Immediate retry without backoff. Maps to HTTP 408.
    RETRY = "retry"
    # Retry with exponential backoff. Maps to connection errors, HTTP 429/5xx,
    # and retryable capacity 409.
    RETRY_WITH_BACKOFF = "retry_with_backoff"
    # Retry up to _MAX_BAD_REQUEST_RETRIES. Maps to bare HTTP 400, which
    # an upstream proxy may inject spuriously.
    RETRY_IF_BUDGET = "retry_if_budget"
    # Raise RetryableException so the outer-outer client can retry the
    # *original* request (promise is gone/corrupt). Maps to HTTP 410.
    RETRYABLE_EXCEPTION = "retryable_exception"
    # Everything else — auth/permission/not_found/etc. Raise ValueError.
    FATAL = "fatal"


@dataclass
class _TransportError:
    """Transport-layer error.

    `_fetch_via_rest` translates exceptions into this shape;
    `_handle_transport_error` picks the retry action based on `.kind` and
    emits the telemetry event in one place.
    """

    kind: _TransportErrorKind
    # HTTP status. 0 means "transport error with no HTTP response"
    # (e.g. connection refused).
    status_code: int
    detail: str
    exception: Exception
    # Telemetry event name. "api_status_error" is the catch-all;
    # "connection_error" identifies cases where no usable response came
    # back from the server (APIConnectionError).
    event_name: str = "api_status_error"
    # HTTP 408 carries queue_state in the body. Plumb it through so the
    # handler can still notify the observer.
    try_again_body: dict[str, Any] | None = None
    # Server-advised retry delay from Retry-After, when present.
    retry_after: float | None = None
    # Post-mortem context for terminal errors (auth headers, error body).
    response_headers: dict[str, str] | None = None
    request_headers: dict[str, str] | None = None
    response_body: object | None = None


def _compute_backoff_delay(retries: int, retry_after: float | None = None) -> float:
    """Compute jittered exponential backoff delay, honoring Retry-After as a bounded floor."""
    base = min(_BACKOFF_INITIAL_SECONDS * (2 ** min(retries, _BACKOFF_MAX_EXPONENT)), _BACKOFF_MAX_SECONDS)
    delay = base * (1.0 - _BACKOFF_JITTER_FACTOR * random.random())
    if retry_after is not None:
        delay = max(delay, min(retry_after, _BACKOFF_MAX_RETRY_AFTER_SECONDS))
    return delay


_REST_QUEUE_STATE_TO_ENUM: dict[str, QueueState] = {
    "active": QueueState.ACTIVE,
    "paused_capacity": QueueState.PAUSED_CAPACITY,
    "paused_rate_limit": QueueState.PAUSED_RATE_LIMIT,
}


def _rest_queue_state_to_enum(value: str) -> QueueState:
    return _REST_QUEUE_STATE_TO_ENUM.get(value, QueueState.UNKNOWN)


def _rest_status_error_to_transport_error(e: core.APIStatusError, *, supervised_retry: bool = False) -> _TransportError:
    status = e.response.status_code
    try_again_body: dict[str, Any] | None = None
    if status == 408:
        # 408 is a try_again pretending to be an HTTP error; the body
        # carries queue_state. Capture it here so the shared handler can
        # notify the observer even though the outcome isn't a _TryAgain.
        with contextlib.suppress(Exception):
            try_again_body = e.response.json()
        kind = _TransportErrorKind.RETRY
    elif status == 410:
        kind = _TransportErrorKind.RETRYABLE_EXCEPTION
    elif 500 <= status < 600:
        kind = _TransportErrorKind.RETRY_WITH_BACKOFF
    elif status == 429:
        # Rate limit / capacity. Back off so the retry has a chance of
        # finding the bucket refilled.
        kind = _TransportErrorKind.RETRY_WITH_BACKOFF
    elif status == 400:
        kind = _TransportErrorKind.RETRY_IF_BUDGET
    else:
        kind = _TransportErrorKind.FATAL

    if (
        status == 409
        and supervised_retry
        and _is_serverless_trainer_request(e)
        and _is_retryable_capacity_409(e, str(e))
    ):
        kind = _TransportErrorKind.RETRY_WITH_BACKOFF

    retry_after = parse_retry_after(e.response) if kind == _TransportErrorKind.RETRY_WITH_BACKOFF else None

    # Capture request/response headers + body for post-mortems on errors
    # that don't have a clean retry path: FATAL (auth/permission/not_found)
    # and RETRY_IF_BUDGET (bare 400 from an upstream proxy — useful to
    # identify which L7 hop injected the 400). Skipped on simple-retry codes
    # to keep retry-loop events light.
    response_headers: dict[str, str] | None = None
    request_headers: dict[str, str] | None = None
    response_body: object | None = None
    if status == 409 or kind in (_TransportErrorKind.FATAL, _TransportErrorKind.RETRY_IF_BUDGET):
        response_headers = _diagnostic_headers(e.response.headers)
        request_headers = _diagnostic_headers(e.request.headers)
        response_body = e.body

    return _TransportError(
        kind=kind,
        status_code=status,
        detail=str(e),
        exception=e,
        try_again_body=try_again_body,
        retry_after=retry_after,
        response_headers=response_headers,
        request_headers=request_headers,
        response_body=response_body,
    )


class _APIFuture(APIFuture[T]):  # pyright: ignore[reportUnusedClass]
    def __init__(
        self,
        model_cls: Type[T],
        holder: InternalClientHolder,
        untyped_future: types.UntypedAPIFuture,
        request_start_time: float,
        request_type: str,
        queue_state_observer: QueueStateObserver | None = None,
        checkpoint: str | None = None,
    ):
        self.model_cls = model_cls
        self.holder = holder
        self.untyped_future = untyped_future
        self.request_type = request_type
        # Pending lines name a save's or load's checkpoint (the last part of its name, path or cross-job ref, such
        # as "step-2"), and other requests by their id.
        self._pending_log_name = (checkpoint or "").rstrip("/").rpartition("/")[2] or untyped_future.request_id
        self._cached_result: Any = _UNCOMPUTED

        # This helps us collect telemetry about how long (1) it takes the
        # client to serialize the request, (2) round-trip time to the server
        # and back, and (3) how long the server takes to process the request.
        # We send this delta in a header to the server when retrieving the promise
        # result.
        self.request_start_time = request_start_time
        self.request_future_start_time = time.time()
        self.request_queue_roundtrip_time = self.request_future_start_time - request_start_time
        start_tracked = getattr(self.holder, "_start_tracked_api_future", None)
        if start_tracked is not None:
            self._future = start_tracked(self._result_async())
        else:
            self._future = self.holder.run_coroutine_threadsafe(self._result_async())
            track_api_future = getattr(self.holder, "_track_api_future", None)
            if track_api_future is not None:
                track_api_future(self._future.future())
        self._queue_state_observer: QueueStateObserver | None = queue_state_observer

    async def _result_async(self, timeout: float | None = None) -> T:
        """Get the result of this future, with automatic retries for transient errors."""
        if self._cached_result is not _UNCOMPUTED:
            return cast(T, self._cached_result)

        start_time = time.time()
        iteration = -1
        state = _LoopState()

        async with contextlib.AsyncExitStack() as stack:
            while True:
                iteration += 1
                self._check_timeout(timeout, iteration, start_time)

                if timeout is None:
                    fetched = await self._fetch_via_rest(state, iteration)
                else:
                    remaining = max(0.0, timeout - (time.time() - start_time))
                    try:
                        fetched = await asyncio.wait_for(self._fetch_via_rest(state, iteration), timeout=remaining)
                    except asyncio.TimeoutError:
                        self._check_timeout(timeout, iteration, start_time)
                        raise
                if isinstance(fetched, _TransportError):
                    await self._handle_transport_error(fetched, state, iteration, start_time, timeout=timeout)
                    continue

                result = await self._handle_outcome(fetched, state, stack, iteration, start_time)
                if result is None:
                    # Business-level retry (try_again / metadata-only peek).
                    continue
                return result

        # Unreachable: the while-True either returns or raises.
        raise AssertionError("unreachable")

    async def _handle_transport_error(
        self,
        err: _TransportError,
        state: _LoopState,
        iteration: int,
        start_time: float,
        *,
        timeout: float | None = None,
    ) -> None:
        try:
            await self._handle_transport_error_impl(err, state, iteration, start_time, timeout=timeout)
        except Exception as exc:
            _copy_training_error_source(exc, err.exception)
            raise

    async def _handle_transport_error_impl(
        self,
        err: _TransportError,
        state: _LoopState,
        iteration: int,
        start_time: float,
        *,
        timeout: float | None = None,
    ) -> None:
        """Retry / telemetry / raise dispatch for transport errors.
        Returns (loop continues) or raises.
        """
        # Billing-pause: while the holder says we're still inside the
        # max-pause window, sleep and retry silently (no telemetry — the
        # events stream stays clean for these). Once the window is
        # exceeded, fall through to the regular dispatch which raises.
        if err.status_code == 402 and self.holder._should_pause_on_billing(err.status_code, err.detail):
            await asyncio.sleep(5)
            return

        # FATAL and RETRY_IF_BUDGET log at ERROR so retry-loop dashboards
        # catch spurious 400 spikes from upstream proxies; other retryable
        # kinds stay at WARNING.
        severity = (
            "ERROR" if err.kind in (_TransportErrorKind.FATAL, _TransportErrorKind.RETRY_IF_BUDGET) else "WARNING"
        )
        is_user = 400 <= err.status_code < 500 and err.status_code != 408
        if telemetry := self.get_telemetry():
            event_data: dict[str, object] = {
                "request_id": self.request_id,
                "request_type": self.request_type,
                "status_code": err.status_code,
                "detail": err.detail,
                "kind": err.kind.value,
                "should_retry": err.kind != _TransportErrorKind.FATAL,
                "is_user_error": is_user,
                "exception": str(err.exception),
                "exception_type": type(err.exception).__name__,
                "iteration": iteration,
                "elapsed_time": time.time() - start_time,
                "bad_request_retries": state.bad_request_retries,
                "connection_error_retries": state.connection_error_retries,
            }
            # Capture safe diagnostic headers and the error body for post-mortems.
            if err.response_headers is not None:
                event_data["response_headers"] = err.response_headers
            if err.request_headers is not None:
                event_data["request_headers"] = err.request_headers
            if err.response_body is not None:
                event_data["response_body"] = err.response_body
            telemetry.log(
                f"APIFuture.result_async.{err.event_name}",
                event_data=event_data,
                severity=severity,
            )

        # Getting any HTTP response (even an error one) proves the connection
        # is alive, so reset the connection-backoff exponent. Without this,
        # a transient outage that incremented connection_error_retries stays
        # inflated after the server recovers, producing unnecessarily long
        # sleeps on subsequent UNAVAILABLE-ish errors.
        if err.kind != _TransportErrorKind.RETRY_WITH_BACKOFF:
            state.connection_error_retries = 0

        if err.kind == _TransportErrorKind.RETRY:
            # HTTP 408 carries queue_state in the body; surface it to the
            # observer so clients can render progress. Reset the
            # bad_request budget too — a 408 is a successful round-trip and
            # an earlier 400 shouldn't fence off subsequent retries.
            if err.try_again_body is not None:
                state.bad_request_retries = 0
            if err.try_again_body and self._queue_state_observer is not None:
                with contextlib.suppress(Exception):
                    qs = err.try_again_body.get("queue_state")
                    if qs:
                        self._queue_state_observer.on_queue_state_change(
                            _rest_queue_state_to_enum(qs),
                            err.try_again_body.get("queue_state_reason"),
                        )
            return

        if err.kind == _TransportErrorKind.RETRY_WITH_BACKOFF:
            delay = _compute_backoff_delay(state.connection_error_retries, err.retry_after)
            if timeout is not None:
                delay = min(delay, max(0.0, timeout - (time.time() - start_time)))
            await asyncio.sleep(delay)
            state.connection_error_retries += 1
            return

        if err.kind == _TransportErrorKind.RETRY_IF_BUDGET:
            if state.bad_request_retries < _MAX_BAD_REQUEST_RETRIES:
                state.bad_request_retries += 1
                return
            raise ValueError(
                f"Error retrieving result: {err.detail} (status {err.status_code}) "
                f"for {self.request_id=} — exceeded {_MAX_BAD_REQUEST_RETRIES} retries"
            ) from err.exception

        if err.kind == _TransportErrorKind.RETRYABLE_EXCEPTION:
            raise RetryableException(
                message=f"Promise expired/broken for request {self.untyped_future.request_id}"
            ) from err.exception

        # FATAL
        raise ValueError(
            f"Error retrieving result: {err.detail} with status {err.status_code} for "
            f"{self.request_id=} and expected type {self.model_cls=}"
        ) from err.exception

    def _check_timeout(self, timeout: float | None, iteration: int, start_time: float) -> None:
        if timeout is None or time.time() - start_time <= timeout:
            return
        if telemetry := self.get_telemetry():
            telemetry.log(
                "APIFuture.result_async.timeout",
                event_data={
                    "request_id": self.request_id,
                    "request_type": self.request_type,
                    "timeout": timeout,
                    "iteration": iteration,
                    "elapsed_time": time.time() - start_time,
                },
                severity="ERROR",
            )
        raise TimeoutError(f"Timeout of {timeout} seconds reached while waiting for result of {self.request_id=}")

    async def _fetch_via_rest(self, state: _LoopState, iteration: int) -> _Outcome | _TransportError:
        if isinstance(self.untyped_future, wire.V2Future):
            return await self._fetch_via_v2(self.untyped_future, state, iteration)
        headers = {
            "X-Tinker-Request-Iteration": str(iteration),
            "X-Tinker-Request-Type": self.request_type,
        }
        if self.model_cls in PROTO_SUPPORTED_TYPES:
            headers["Accept"] = "application/x-protobuf, application/json"
        if iteration == 0:
            headers["X-Tinker-Create-Promise-Roundtrip-Time"] = str(self.request_queue_roundtrip_time)

        async def _retrieve_response() -> dict[str, Any] | _SuccessProto:
            with self.holder.aclient(ClientConnectionPoolType.RETRIEVE_PROMISE) as client:
                retrieve_streaming = async_to_streamed_response_wrapper(client.futures.retrieve)
                stream_context = retrieve_streaming(
                    request=FutureRetrieveRequest(
                        request_id=self.request_id,
                        allow_metadata_only=state.allow_metadata_only,
                    ),
                    # pyqwest combines read/write into a whole-request deadline.
                    # Bound headers and body inactivity ourselves instead.
                    timeout=httpx.Timeout(_RETRIEVE_FUTURE_HEADER_TIMEOUT_SECONDS, read=None),
                    extra_headers=headers,
                    max_retries=0,
                )
                async with contextlib.AsyncExitStack() as responses:
                    response = await asyncio.wait_for(
                        responses.enter_async_context(stream_context),
                        timeout=_RETRIEVE_FUTURE_HEADER_TIMEOUT_SECONDS,
                    )
                    chunks = []
                    body_iterator = response.iter_bytes().__aiter__()
                    while True:
                        try:
                            chunk = await asyncio.wait_for(
                                body_iterator.__anext__(), timeout=_RETRIEVE_FUTURE_BODY_IDLE_TIMEOUT_SECONDS
                            )
                        except StopAsyncIteration:
                            break
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if "application/x-protobuf" in response.headers.get("content-type", ""):
                        return _SuccessProto(proto_bytes=body)
                    return cast(dict[str, Any], orjson.loads(body))

        try:
            result = await _retrieve_response()
        except core.APIStatusError as exc:
            return _rest_status_error_to_transport_error(
                exc,
                supervised_retry=getattr(self.holder, "_fireworks_serverless_supervised_409_retry", False) is True,
            )
        except core.APIConnectionError as exc:
            return _TransportError(
                kind=_TransportErrorKind.RETRY_WITH_BACKOFF,
                status_code=0,
                detail=str(exc),
                exception=exc,
                event_name="connection_error",
            )
        except (asyncio.TimeoutError, httpx.TransportError) as exc:
            return _TransportError(
                kind=_TransportErrorKind.RETRY_WITH_BACKOFF,
                status_code=0,
                detail=(
                    "Timed out or lost the connection while retrieving future "
                    f"{self.request_id}: {type(exc).__name__}: {exc}"
                ),
                exception=exc,
                event_name="connection_error",
            )

        if isinstance(result, _SuccessProto):
            return result
        result_dict: Any = result

        if result_dict.get("type") == "try_again":
            queue_state = result_dict.get("queue_state") or ""
            return _TryAgain(
                queue_state=_rest_queue_state_to_enum(queue_state),
                queue_state_reason=result_dict.get("queue_state_reason"),
                queue_snapshot=_QueueSnapshot.from_json(result_dict.get("queue_snapshot")),
            )
        if result_dict.get("status") == "complete_metadata":
            return _MetadataOnly(payload_size=result_dict.get("response_payload_size") or 0)
        if "error" in result_dict:
            error_category = RequestErrorCategory.Unknown
            with contextlib.suppress(Exception):
                error_category = RequestErrorCategory(result_dict.get("category"))
            failed = _Failed(
                error_message=result_dict["error"],
                error_category=error_category,
            )
            source = _tinker_source_error(
                error=result_dict.get("error"),
                category=result_dict.get("category"),
                error_class=result_dict.get("error_class"),
            )
            if source is not None:
                failed._fireworks_training_error_source = source
            return failed
        return _SuccessJson(result_dict=result_dict)

    async def _fetch_via_v2(
        self, future: wire.V2Future, state: _LoopState, iteration: int
    ) -> _Outcome | _TransportError:
        """Poll ``POST /api/v2/retrieve_future`` with the v1 retry and timeout rules."""
        headers = {
            "X-Tinker-Request-Iteration": str(iteration),
            "X-Tinker-Request-Type": self.request_type,
        }
        if iteration == 0:
            headers["X-Tinker-Create-Promise-Roundtrip-Time"] = str(self.request_queue_roundtrip_time)
        try:
            with self.holder.aclient(ClientConnectionPoolType.RETRIEVE_PROMISE) as client:
                response, response_headers = await wire.retrieve_future(
                    client,
                    future.request_id,
                    allow_metadata_only=state.allow_metadata_only,
                    headers=headers,
                    header_timeout=_RETRIEVE_FUTURE_HEADER_TIMEOUT_SECONDS,
                    body_idle_timeout=_RETRIEVE_FUTURE_BODY_IDLE_TIMEOUT_SECONDS,
                )
        except core.APIStatusError as exc:
            return _rest_status_error_to_transport_error(
                exc,
                supervised_retry=getattr(self.holder, "_fireworks_serverless_supervised_409_retry", False) is True,
            )
        except core.APIConnectionError as exc:
            return _TransportError(
                kind=_TransportErrorKind.RETRY_WITH_BACKOFF,
                status_code=0,
                detail=str(exc),
                exception=exc,
                event_name="connection_error",
            )
        except (asyncio.TimeoutError, httpx.TransportError) as exc:
            return _TransportError(
                kind=_TransportErrorKind.RETRY_WITH_BACKOFF,
                status_code=0,
                detail=(
                    "Timed out or lost the connection while retrieving future "
                    f"{self.request_id}: {type(exc).__name__}: {exc}"
                ),
                exception=exc,
                event_name="connection_error",
            )

        future_state = wire.future_state(response, response_headers)
        if future_state == "pending":
            pending = response.pending
            if pending.progress:
                # How far the trainer's checkpoint or weights I/O for this call has come (a save, an export or a
                # load). A trainer without it sends a load's message alone.
                self._log_progress(pending.progress)
            elif pending.checkpoint_loading:
                self._log_checkpoint_loading(pending.message)
            queue_snapshot = None
            if pending.HasField("queue_snapshot"):
                snapshot = pending.queue_snapshot
                queue_snapshot = _QueueSnapshot(
                    running=snapshot.running,
                    estimated_wait_seconds=(
                        snapshot.estimated_wait_seconds if snapshot.HasField("estimated_wait_seconds") else None
                    ),
                )
            reason = None if pending.checkpoint_loading else pending.message or None
            return _TryAgain(
                queue_state=QueueState.UNKNOWN if reason else QueueState.ACTIVE,
                queue_state_reason=reason,
                queue_snapshot=queue_snapshot,
            )
        if future_state == "metadata":
            return _MetadataOnly(payload_size=response.metadata.response_payload_size)
        wire.check_future_operation(future.operation, response, response_headers)
        if future_state == "error":
            error = response.error
            error_category = RequestErrorCategory.Unknown
            with contextlib.suppress(ValueError):
                error_category = RequestErrorCategory((wire.error_category(error, response_headers) or "").lower())
            failed = _Failed(error_message=error.message, error_category=error_category)
            source = wire.error_source(error, response_headers)
            if source is not None:
                failed._fireworks_training_error_source = source
            return failed
        return _SuccessV2(response=response, headers=response_headers)

    def _log_checkpoint_loading(self, message: str) -> None:
        if self._pending_log_due():
            detail = f": {message}" if message else ""
            pending_logger.info(
                "%s %s is waiting for a checkpoint to load%s", self.request_type, self._pending_log_name, detail
            )

    def _log_progress(self, progress: str) -> None:
        # "<stage>[: <percent>%[, <time left>]]". A line when the stage changes (a load's GPU read after its
        # preparation) or reaches a new tenth, otherwise at most once a minute.
        stage = progress.partition(":")[0]
        percent = _PROGRESS_PERCENT.search(progress)
        tenth = int(percent.group(1)) // 10 if percent else -1
        last_stage, last_tenth = getattr(self, "_progress_logged", (None, -1))
        if stage != last_stage:
            last_tenth = -1
        if stage != last_stage or tenth > last_tenth:
            self._checkpoint_loading_logged_at = time.monotonic()
        elif not self._pending_log_due():
            return
        self._progress_logged = (stage, max(tenth, last_tenth))
        pending_logger.info("%s %s is in progress: %s", self.request_type, self._pending_log_name, progress)

    def _pending_log_due(self) -> bool:
        now = time.monotonic()
        last = getattr(self, "_checkpoint_loading_logged_at", None)
        if last is not None and now - last < _CHECKPOINT_LOADING_LOG_INTERVAL_SECONDS:
            return False
        self._checkpoint_loading_logged_at = now
        return True

    async def _handle_outcome(
        self,
        outcome: _Outcome,
        state: _LoopState,
        stack: contextlib.AsyncExitStack,
        iteration: int,
        start_time: float,
    ) -> T | None:
        """Dispatch the resolved outcome. Returns T on success, None when
        the caller should loop (try_again / metadata-only peek). Raises for
        terminal failure or deserialization error.
        """
        # Any outcome means we got a complete response from the server.
        # Reset the connection-backoff exponent so a recovered server
        # doesn't keep paying for an earlier outage.
        state.connection_error_retries = 0

        if isinstance(outcome, _TryAgain):
            if outcome.queue_snapshot is not None:
                pending_logger.info(
                    "%s %s: %s", self.request_type, self._pending_log_name, outcome.queue_snapshot.message()
                )
            # Skip notification when the server didn't supply a queue_state:
            # UNKNOWN with no reason means there's nothing observer-worthy.
            if self._queue_state_observer is not None and (
                outcome.queue_state != QueueState.UNKNOWN or outcome.queue_state_reason is not None
            ):
                self._queue_state_observer.on_queue_state_change(outcome.queue_state, outcome.queue_state_reason)
            return None
        if isinstance(outcome, _MetadataOnly):
            assert state.allow_metadata_only, (
                "got metadata_only but the flag was off — server should not emit this twice"
            )
            state.allow_metadata_only = False
            await stack.enter_async_context(
                self.holder._inflight_response_bytes_semaphore.acquire(outcome.payload_size)
            )
            return None
        if isinstance(outcome, _Failed):
            if telemetry := self.get_telemetry():
                is_user = outcome.error_category is RequestErrorCategory.User
                telemetry.log(
                    "APIFuture.result_async.application_error",
                    event_data={
                        "request_id": self.request_id,
                        "request_type": self.request_type,
                        "error": outcome.error_message,
                        "error_category": outcome.error_category.name,
                        "is_user_error": is_user,
                        "iteration": iteration,
                        "elapsed_time": time.time() - start_time,
                    },
                    severity="WARNING" if is_user else "ERROR",
                )
            exc = RequestFailedError(
                f"Request failed: {outcome.error_message} for {self.request_id=} and expected type {self.model_cls=}",
                request_id=self.request_id,
                category=outcome.error_category,
            )
            _attach_training_error_source(exc, outcome._fireworks_training_error_source)
            raise exc
        if isinstance(outcome, _SuccessV2):
            try:
                self._cached_result = wire_codec.decode_future_result(outcome.response, self.model_cls, outcome.headers)
                return cast(T, self._cached_result)
            except Exception as e:
                if telemetry := self.get_telemetry():
                    telemetry.log(
                        "APIFuture.result_async.proto_deserialization_error",
                        event_data={
                            "request_id": self.request_id,
                            "request_type": self.request_type,
                            "exception": str(e),
                            "exception_type": type(e).__name__,
                            "outcome": outcome.response.WhichOneof("outcome"),
                            "model_cls": str(self.model_cls),
                            "iteration": iteration,
                            "elapsed_time": time.time() - start_time,
                        },
                        severity="ERROR",
                    )
                raise ValueError(
                    f"Proto deserialization failed: {e} for {self.request_id=} and expected type {self.model_cls=}"
                ) from e
        if isinstance(outcome, _SuccessProto):
            try:
                self._cached_result = deserialize_proto_response(outcome.proto_bytes, self.model_cls)
                return cast(T, self._cached_result)
            except Exception as e:
                if telemetry := self.get_telemetry():
                    telemetry.log(
                        "APIFuture.result_async.proto_deserialization_error",
                        event_data={
                            "request_id": self.request_id,
                            "request_type": self.request_type,
                            "exception": str(e),
                            "exception_type": type(e).__name__,
                            "proto_bytes_len": len(outcome.proto_bytes),
                            "model_cls": str(self.model_cls),
                            "iteration": iteration,
                            "elapsed_time": time.time() - start_time,
                        },
                        severity="ERROR",
                    )
                raise ValueError(
                    f"Proto deserialization failed: {e} for {self.request_id=} and expected type {self.model_cls=}"
                ) from e
        # _SuccessJson
        try:
            self._cached_result = self._deserialize_json_response(outcome.result_dict, self.model_cls)
            return cast(T, self._cached_result)
        except Exception as e:
            if telemetry := self.get_telemetry():
                telemetry.log(
                    "APIFuture.result_async.validation_error",
                    event_data={
                        "request_id": self.request_id,
                        "request_type": self.request_type,
                        "exception": str(e),
                        "exception_type": type(e).__name__,
                        "exception_stack": (
                            "".join(traceback.format_exception(type(e), e, e.__traceback__))
                            if e.__traceback__
                            else None
                        ),
                        "model_cls": str(self.model_cls),
                        "iteration": iteration,
                        "elapsed_time": time.time() - start_time,
                    },
                    severity="ERROR",
                )
            raise ValueError(
                f"Error retrieving result: {e} for {self.request_id=} and expected type {self.model_cls=}"
            ) from e

    def _deserialize_json_response(self, result_dict: dict[str, Any], model_cls: type) -> Any:
        return deserialize_json_response(result_dict, model_cls)

    @property
    def request_id(self) -> str:
        return self.untyped_future.request_id

    @sync_only
    def result(self, timeout: float | None = None) -> T:
        return self._future.result(timeout)

    async def result_async(self, timeout: float | None = None) -> T:
        return await self._future.result_async(timeout)

    def get_telemetry(self) -> Telemetry | None:
        return self.holder.get_telemetry()


class _CombinedAPIFuture(APIFuture[T]):  # pyright: ignore[reportUnusedClass]
    def __init__(
        self,
        futures: List[APIFuture[T]],
        transform: Callable[[List[T]], T],
        holder: InternalClientHolder,
    ):
        self.futures = futures
        self.transform = transform
        self.holder = holder

    @sync_only
    def result(self, timeout: float | None = None) -> T:
        return self.holder.run_coroutine_threadsafe(self.result_async(timeout)).result()

    async def result_async(self, timeout: float | None = None) -> T:
        results = await asyncio.gather(*[future.result_async(timeout) for future in self.futures])
        return self.transform(results)
