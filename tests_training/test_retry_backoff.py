"""Tests for 5xx future polling backoff, single-layer retries, telemetry bounds, and heartbeat termination."""

from __future__ import annotations

import time
import asyncio
import logging
import threading
from typing import Any, cast
from contextlib import contextmanager
from collections import deque
from collections.abc import Generator

import httpx
import pytest

import fireworks.training.sdk._core as core
from fireworks.training import sdk
from fireworks.training.sdk import types
from fireworks.training.sdk._wire import transport as wire_transport, training_v2_pb2 as wire_pb
from fireworks.training.sdk.errors import FREE_TIER_RATE_LIMIT_NOTICE, _FreeTierRateLimitNotice
from fireworks.training.sdk._core.lib import telemetry as telemetry_mod, api_future_impl, internal_client_holder
from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient
from fireworks.training.sdk._wire.negotiation import WireState
from fireworks.training.sdk._core.lib.telemetry import Telemetry
from fireworks.training.sdk._core.lib.api_future_impl import (
    _UNCOMPUTED,
    _APIFuture,
    _TransportErrorKind,
    _compute_backoff_delay,
    _rest_status_error_to_transport_error,
)
from fireworks.training.sdk._core.lib.retryable_exception import RetryableException
from fireworks.training.sdk._core.lib.internal_client_holder import BytesSemaphore, InternalClientHolder
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient


class _SimpleHolder:
    def __init__(self, client: AsyncTrainingHTTPClient, *, wire_version: str = "v1") -> None:
        self._client = client
        self._inflight_response_bytes_semaphore = BytesSemaphore(1024 * 1024)
        self._wire_state = WireState("test", wire=cast(Any, wire_version))

    @property
    def session_wire_state(self) -> WireState:
        return self._wire_state

    @contextmanager
    def aclient(
        self,
        client_pool_type: ClientConnectionPoolType,  # noqa: ARG002
    ) -> Generator[AsyncTrainingHTTPClient, None, None]:
        yield self._client

    def _should_pause_on_billing(
        self,
        status_code: int,  # noqa: ARG002
        detail: str,  # noqa: ARG002
    ) -> bool:
        return False

    def get_telemetry(self) -> None:
        return None


def _make_future(
    holder: Any,
    request_id: str,
    *,
    v2: bool = False,
    model_cls: type[Any] = types.OptimStepResponse,
) -> _APIFuture[Any]:
    future = cast(Any, object.__new__(_APIFuture))
    future.model_cls = model_cls
    future.holder = holder
    future.untyped_future = (
        wire_transport.V2Future(request_id=request_id, operation="optim_step")
        if v2
        else types.UntypedAPIFuture(request_id=request_id)
    )
    future.request_type = "OptimStep"
    future._pending_log_name = request_id
    future.request_start_time = time.time()
    future.request_future_start_time = time.time()
    future.request_queue_roundtrip_time = 0.0
    future._cached_result = _UNCOMPUTED
    future._queue_state_observer = None
    return cast(_APIFuture[Any], future)


def _v2_proto_response(
    message: Any,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return httpx.Response(
        status,
        content=message.SerializeToString(),
        headers={"content-type": wire_transport.PROTOBUF_CONTENT_TYPE, **(headers or {})},
    )


def _datum() -> types.Datum:
    return types.Datum(
        model_input=types.ModelInput.from_ints([1, 2]),
        loss_fn_inputs={"target_tokens": [2, 3], "weights": [1.0, 1.0]},
    )


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_status_maps_to_retry_with_backoff(status: int) -> None:
    request = httpx.Request("POST", "https://trainer.test/api/v1/retrieve_future")
    response = httpx.Response(status, request=request, headers={"Retry-After": "7"}, json={"error": "unavailable"})
    exc = core.APIStatusError("unavailable", response=response, body={"error": "unavailable"})

    transport_err = _rest_status_error_to_transport_error(exc)

    assert transport_err.kind is _TransportErrorKind.RETRY_WITH_BACKOFF
    assert transport_err.retry_after == 7.0


def test_408_410_404_classification_preserved() -> None:
    request = httpx.Request("POST", "https://trainer.test/api/v1/retrieve_future")

    err_408 = _rest_status_error_to_transport_error(
        core.APIStatusError(
            "try again", response=httpx.Response(408, request=request, json={"queue_state": "active"}), body={}
        )
    )
    assert err_408.kind is _TransportErrorKind.RETRY

    err_410 = _rest_status_error_to_transport_error(
        core.APIStatusError("gone", response=httpx.Response(410, request=request, json={"error": "expired"}), body={})
    )
    assert err_410.kind is _TransportErrorKind.RETRYABLE_EXCEPTION

    err_404 = _rest_status_error_to_transport_error(
        core.APIStatusError(
            "missing", response=httpx.Response(404, request=request, json={"error": "not found"}), body={}
        )
    )
    assert err_404.kind is _TransportErrorKind.FATAL


def test_compute_backoff_delay_bounds_jitter_and_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    # random() == 0.0 gives upper edge of jitter range (1.0x base); 1.0 gives lower edge (0.75x base).
    monkeypatch.setattr(api_future_impl.random, "random", lambda: 0.0)
    assert [_compute_backoff_delay(i) for i in range(8)] == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert _compute_backoff_delay(10_000) == 30.0

    monkeypatch.setattr(api_future_impl.random, "random", lambda: 1.0)
    assert _compute_backoff_delay(0) == 0.375
    assert _compute_backoff_delay(6) == 22.5

    # Retry-After acts as a bounded floor and cannot defeat backoff with 0.
    assert _compute_backoff_delay(0, retry_after=5.0) == 5.0
    assert _compute_backoff_delay(0, retry_after=0.0) == 0.375
    assert _compute_backoff_delay(0, retry_after=9999.0) == 60.0


@pytest.mark.parametrize("v2", [False, True])
def test_retrieve_future_503_backs_off_then_recovers(monkeypatch: pytest.MonkeyPatch, v2: bool) -> None:
    sleeps: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(api_future_impl.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(api_future_impl.random, "random", lambda: 0.0)

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        if attempts == 2:
            return httpx.Response(503, headers={"Retry-After": "4"}, json={"error": "unavailable"})
        if attempts == 3:
            return httpx.Response(502, json={"error": "bad gateway"})
        if v2:
            return _v2_proto_response(
                wire_pb.FutureResponse(optim_step=wire_pb.OptimStepResult(metrics={"ok": 1.0})),
                headers={
                    wire_transport.FUTURE_STATE_HEADER: "done",
                    wire_transport.FUTURE_OP_HEADER: "optim_step",
                },
            )
        return httpx.Response(200, json={"metrics": {"ok": 1.0}})

    async def run() -> types.OptimStepResponse:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            base_url="https://trainer.test",
            api_key="fw-test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        try:
            return await _make_future(_SimpleHolder(client), "req-503", v2=v2)._result_async()
        finally:
            await http_client.aclose()

    result = asyncio.run(run())
    assert result.metrics == {"ok": 1.0}
    assert attempts == 4
    assert sleeps == [0.5, 4.0, 2.0]


def test_retrieve_future_408_retries_immediately_and_resets_503_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(api_future_impl.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(api_future_impl.random, "random", lambda: 0.0)

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        if attempts == 2:
            return httpx.Response(503, json={"error": "unavailable"})
        if attempts == 3:
            return httpx.Response(408, json={"queue_state": "active"})
        if attempts == 4:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"metrics": {"step": 1.0}})

    async def run() -> types.OptimStepResponse:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            base_url="https://trainer.test",
            api_key="fw-test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        try:
            return await _make_future(_SimpleHolder(client), "req-408")._result_async()
        finally:
            await http_client.aclose()

    result = asyncio.run(run())
    assert result.metrics == {"step": 1.0}
    # 503 #1 -> 0.5s, 503 #2 -> 1.0s, 408 -> no sleep & resets exponent, 503 #3 -> 0.5s again.
    assert sleeps == [0.5, 1.0, 0.5]


@pytest.mark.parametrize(("status", "expected_exc"), [(404, ValueError), (410, RetryableException)])
def test_retrieve_future_stops_immediately_on_terminal_404_and_410(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected_exc: type[Exception],
) -> None:
    sleeps: list[float] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(api_future_impl.asyncio, "sleep", fake_sleep)

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status, json={"error": "gone"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            base_url="https://trainer.test",
            api_key="fw-test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        try:
            with pytest.raises(expected_exc):
                await _make_future(_SimpleHolder(client), f"req-{status}")._result_async()
        finally:
            await http_client.aclose()

    asyncio.run(run())
    assert attempts == 1
    assert sleeps == []


def test_retrieve_future_timeout_clamps_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_future_impl.random, "random", lambda: 0.0)

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": "30"}, json={"error": "unavailable"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            base_url="https://trainer.test",
            api_key="fw-test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        started = time.monotonic()
        try:
            with pytest.raises(TimeoutError):
                await _make_future(_SimpleHolder(client), "req-timeout")._result_async(timeout=0.05)
        finally:
            await http_client.aclose()
        assert time.monotonic() - started < 1.0

    asyncio.run(run())


def test_holder_close_cancels_active_api_future_polling() -> None:
    polls = 0
    first_poll = asyncio.Event()

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal polls
        polls += 1
        first_poll.set()
        return httpx.Response(503, headers={"Retry-After": "30"}, json={"error": "unavailable"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    future = _APIFuture(
        types.OptimStepResponse,
        service.holder,
        types.UntypedAPIFuture(request_id="req-stuck"),
        request_start_time=time.time(),
        request_type="OptimStep",
    )
    try:
        service.holder.run_coroutine_threadsafe(asyncio.wait_for(first_poll.wait(), timeout=2)).result(timeout=5)
        # Caller timeout preserves the underlying polling future.
        with pytest.raises(TimeoutError):
            future.result(timeout=0.01)
        assert not future._future.future().done()

        started = time.monotonic()
        service.close()
        assert time.monotonic() - started < 2.0
        assert future._future.future().cancelled()
        assert polls == 1
        assert http_client.is_closed
    finally:
        service.close()


@pytest.mark.parametrize("wire_version", ["v1", "v2"])
@pytest.mark.parametrize("operation", ["forward", "forward_backward", "optim_step", "load_state", "get_info"])
def test_training_client_execute_with_retries_does_not_multiply_inner_retries(
    monkeypatch: pytest.MonkeyPatch,
    wire_version: str,
    operation: str,
) -> None:
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(503, json={"error": "unavailable"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    outer_attempts = 0

    async def two_outer_attempts(func: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal outer_attempts
        for _ in range(2):
            outer_attempts += 1
            try:
                return await func(*args, **kwargs)
            except core.APIStatusError:
                if outer_attempts == 2:
                    raise
        raise AssertionError("unreachable")

    monkeypatch.setattr(service.holder, "execute_with_retries", two_outer_attempts)
    client = TrainingClient(service.holder, 0, "model-1")
    client._wire_state = WireState("test", wire=cast(Any, wire_version))

    try:
        with pytest.raises(core.APIStatusError):
            if operation == "forward":
                client.forward([_datum()], "cross_entropy").result(timeout=5)
            elif operation == "forward_backward":
                client.forward_backward([_datum()], "cross_entropy").result(timeout=5)
            elif operation == "optim_step":
                client.optim_step(types.AdamParams(learning_rate=1e-4)).result(timeout=5)
            elif operation == "load_state":
                client.load_state("tinker://run/weights/step-1").result(timeout=5)
            else:
                client.get_info()
        # With DEFAULT_MAX_RETRIES=10, nested retries would send 2 * 11 = 22 requests.
        assert outer_attempts == 2
        assert len(paths) == 2
        assert all(path.startswith(f"/api/{wire_version}/") for path in paths)
    finally:
        service.close()


@pytest.mark.parametrize("wire_version", ["v1", "v2"])
@pytest.mark.parametrize(
    "operation",
    ["forward", "forward_backward", "optim_step", "save_weights_for_sampler", "load_adapter"],
)
def test_firetitan_training_client_does_not_multiply_inner_retries(
    monkeypatch: pytest.MonkeyPatch,
    wire_version: str,
    operation: str,
) -> None:
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(503, json={"error": "unavailable"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    outer_attempts = 0

    async def one_outer_attempt(func: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal outer_attempts
        outer_attempts += 1
        return await func(*args, **kwargs)

    monkeypatch.setattr(service.holder, "execute_with_retries", one_outer_attempt)
    client = sdk.TrainingClient(service.holder, 0, "model-1")
    client._wire_state = WireState("test", wire=cast(Any, wire_version))

    try:
        with pytest.raises(core.APIStatusError):
            if operation == "forward":
                client.forward([_datum()], "cross_entropy").result(timeout=5)
            elif operation == "forward_backward":
                client.forward_backward([_datum()], "cross_entropy").result(timeout=5)
            elif operation == "optim_step":
                client.optim_step(types.AdamParams(learning_rate=1e-4)).result(timeout=5)
            elif operation == "save_weights_for_sampler":
                client.save_weights_for_sampler("step-1").result(timeout=5)
            else:
                client.load_adapter("accounts/acct/models/adapter").result(timeout=5)
        assert outer_attempts == 1
        assert len(paths) == 1
        assert paths[0].startswith(f"/api/{wire_version}/")
    finally:
        service.close()


def test_service_rest_and_config_execute_with_retries_do_not_multiply_inner_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http_calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        http_calls.append(request.url.path)
        return httpx.Response(503, json={"error": "unavailable"})

    async def one_attempt(func: Any, *args: Any, **kwargs: Any) -> Any:
        return await func(*args, **kwargs)

    # Dedicated ServiceClient.get_server_capabilities
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    monkeypatch.setattr(service.holder, "execute_with_retries", one_attempt)
    try:
        with pytest.raises(core.APIStatusError):
            service.get_server_capabilities()
        assert http_calls == ["/api/v1/get_server_capabilities"]
    finally:
        service.close()

    # Serverless RestClient.get_weights_info_by_tinker_path
    http_calls.clear()
    http_client_sls = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    sls_service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://api.fireworks.ai/training/v1/serverless",
        _skip_session=True,
        http_client=http_client_sls,
        _client_config={"use_pyqwest_transport": False},
    )
    monkeypatch.setattr(sls_service.holder, "execute_with_retries", one_attempt)
    try:
        with pytest.raises(core.APIStatusError):
            sls_service.create_rest_client().get_weights_info_by_tinker_path("acct/run/step-1").result(timeout=5)
        assert http_calls == ["/training/v1/serverless/api/v1/weights_info"]
    finally:
        sls_service.close()

    # InternalClientHolder._fetch_client_config
    http_calls.clear()
    http_client_cfg = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cfg_service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client_cfg,
        _client_config={"use_pyqwest_transport": False},
    )
    monkeypatch.setattr(cfg_service.holder, "execute_with_retries", one_attempt)
    try:
        with pytest.raises(core.APIStatusError):
            cfg_service.holder.run_coroutine_threadsafe(
                cfg_service.holder._fetch_client_config(cfg_service.holder._default_auth)
            ).result(timeout=5)
        assert http_calls == ["/api/v1/client/config"]
    finally:
        cfg_service.close()


def test_execute_with_retries_honors_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(internal_client_holder.asyncio, "sleep", fake_sleep)
    holder = object.__new__(InternalClientHolder)
    holder._first_billing_exception_time = None
    holder._last_logged_billing_exception_time = None
    holder._telemetry = None

    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            req = httpx.Request("POST", "https://trainer.test/api/v1/optim_step")
            resp = httpx.Response(503, request=req, headers={"Retry-After": "9"}, json={"error": "busy"})
            raise core.APIStatusError("busy", response=resp, body={"error": "busy"})
        return "ok"

    result = asyncio.run(holder.execute_with_retries(flaky))
    assert result == "ok"
    assert sleeps == [9.0]


def test_execute_with_retries_caps_retry_after_and_clamps_to_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(internal_client_holder.asyncio, "sleep", fake_sleep)
    clock_values = iter([1000.0, 1001.0, 1295.0])
    monkeypatch.setattr(internal_client_holder.time, "time", lambda: next(clock_values))

    holder = object.__new__(InternalClientHolder)
    holder._first_billing_exception_time = None
    holder._last_logged_billing_exception_time = None
    holder._telemetry = None

    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            req = httpx.Request("POST", "https://trainer.test/api/v1/optim_step")
            resp = httpx.Response(503, request=req, headers={"Retry-After": "120"}, json={"error": "busy"})
            raise core.APIStatusError("busy", response=resp, body={"error": "busy"})
        return "ok"

    result = asyncio.run(holder.execute_with_retries(flaky))
    assert result == "ok"
    assert sleeps == [60.0, 5.0]


def test_free_tier_rate_limit_notice_logs_even_with_max_retries_zero(caplog: pytest.LogCaptureFixture) -> None:
    def receive(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Fireworks-Rejection-Reason": "FREE_TIER_RATE_LIMITED"},
            json={"error": {"message": "slow down"}},
        )

    notice = _FreeTierRateLimitNotice()

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
        client = AsyncTrainingHTTPClient(
            api_key="fw-test",
            base_url="https://training.example.test/training/v1/serverless",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
            max_retries=0,
            _free_tier_rate_limit_notice=notice,
        )
        try:
            with pytest.raises(core.RateLimitError):
                await client.post("/api/v1/forward_backward", cast_to=dict[str, object])
        finally:
            await client.close()

    with caplog.at_level(logging.WARNING, logger="fireworks.training.sdk.errors"):
        asyncio.run(run())
    assert [r.getMessage() for r in caplog.records].count(FREE_TIER_RATE_LIMIT_NOTICE) == 1


@pytest.mark.parametrize("wire_version", ["v1", "v2"])
def test_telemetry_send_batch_uses_zero_inner_retries_and_bounded_outer_retries(
    monkeypatch: pytest.MonkeyPatch,
    wire_version: str,
) -> None:
    paths: list[str] = []
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(telemetry_mod.asyncio, "sleep", fake_sleep)

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(503, json={"error": "unavailable"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            api_key="fw-test",
            base_url="https://trainer.test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        telemetry = object.__new__(Telemetry)
        telemetry._tinker_provider = cast(Any, _SimpleHolder(client, wire_version=wire_version))
        batch = types.TelemetryBatch(platform="Linux", sdk_version="1", session_id="sess-1", events=[])
        try:
            result = await telemetry._send_batch_with_retry(batch)
            assert result is None
        finally:
            await http_client.aclose()

    asyncio.run(run())
    # Bounded to MAX_SEND_ATTEMPTS (3) single HTTP calls on the expected wire, never 3 * 11 or infinite.
    assert paths == [f"/api/{wire_version}/telemetry"] * telemetry_mod.MAX_SEND_ATTEMPTS
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
def test_telemetry_drops_batch_immediately_on_terminal_4xx(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    paths: list[str] = []
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(telemetry_mod.asyncio, "sleep", fake_sleep)

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(status, json={"error": "terminal"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            api_key="fw-test",
            base_url="https://trainer.test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        telemetry = object.__new__(Telemetry)
        telemetry._tinker_provider = cast(Any, _SimpleHolder(client, wire_version="v1"))
        batch = types.TelemetryBatch(platform="Linux", sdk_version="1", session_id="sess-1", events=[])
        try:
            result = await telemetry._send_batch_with_retry(batch)
            assert result is None
        finally:
            await http_client.aclose()

    asyncio.run(run())
    assert paths == ["/api/v1/telemetry"]
    assert sleeps == []


def test_telemetry_flush_stops_after_failed_batch_and_advances_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry_mod, "MAX_BATCH_SIZE", 1)
    monkeypatch.setattr(telemetry_mod, "MAX_SEND_ATTEMPTS", 1)
    http_calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(503, json={"error": "unavailable"})

    async def run() -> None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        client = AsyncTrainingHTTPClient(
            api_key="fw-test",
            base_url="https://trainer.test",
            http_client=http_client,
            _client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )
        telemetry = object.__new__(Telemetry)
        telemetry._tinker_provider = cast(Any, _SimpleHolder(client, wire_version="v1"))
        telemetry._session_id = "sess-1"
        telemetry._session_index = 0
        telemetry._session_index_lock = threading.Lock()
        telemetry._queue = deque()
        telemetry._queue_lock = threading.Lock()
        telemetry._push_counter = 0
        telemetry._flush_counter = 0
        telemetry._counter_lock = threading.Lock()
        telemetry.log("event-1")
        telemetry.log("event-2")
        try:
            await telemetry._flush()
        finally:
            await http_client.aclose()
        assert http_calls == 1
        assert telemetry._flush_counter == 1
        assert len(telemetry._queue) == 1

    asyncio.run(run())


@pytest.mark.parametrize("wire_version", ["v1", "v2"])
@pytest.mark.parametrize("status", [404, 410, 499])
def test_session_heartbeat_stops_cleanly_on_terminal_status(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wire_version: str,
    status: int,
) -> None:
    paths: list[str] = []
    monkeypatch.setattr(internal_client_holder, "SESSION_HEARTBEAT_PERIOD_SEC", 0.001)

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if wire_version == "v2":
            return _v2_proto_response(wire_pb.Error(message="session gone"), status=status)
        return httpx.Response(status, json={"detail": "session gone"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    service.holder._wire_state = WireState("test", wire=cast(Any, wire_version))

    try:
        with caplog.at_level(logging.WARNING, logger="fireworks.training.sdk._core.lib.internal_client_holder"):
            service.holder.run_coroutine_threadsafe(service.holder._session_heartbeat("sess-dead")).result(timeout=5)
        assert paths == [f"/api/{wire_version}/session_heartbeat"]
        assert f"terminal HTTP {status}" in caplog.text
    finally:
        # Calling close() after heartbeat exited cleanly remains safe.
        service.close()


def test_session_heartbeat_continues_after_401_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    recovered_after_success = asyncio.Event()
    monkeypatch.setattr(internal_client_holder, "SESSION_HEARTBEAT_PERIOD_SEC", 0.001)

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(401, json={"error": "expired jwt"})
        if calls == 2:
            return httpx.Response(200, json={"type": "session_heartbeat"})
        recovered_after_success.set()
        return httpx.Response(200, json={"type": "session_heartbeat"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    service.holder._wire_state = WireState("test", wire="v1")

    async def run() -> None:
        task = asyncio.create_task(service.holder._session_heartbeat("sess-jwt"))
        try:
            await asyncio.wait_for(recovered_after_success.wait(), timeout=2.0)
            assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    try:
        service.holder.run_coroutine_threadsafe(run()).result(timeout=5)
        assert calls >= 3
    finally:
        service.close()


def test_session_heartbeat_continues_across_transient_503_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    recovered = asyncio.Event()
    monkeypatch.setattr(internal_client_holder, "SESSION_HEARTBEAT_PERIOD_SEC", 0.001)

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503, json={"error": "temporarily unavailable"})
        if calls == 3:
            return httpx.Response(200, json={"type": "session_heartbeat"})
        recovered.set()
        return httpx.Response(503, json={"error": "still looping"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        http_client=http_client,
        _client_config={"use_pyqwest_transport": False},
    )
    service.holder._wire_state = WireState("test", wire="v1")

    async def run() -> None:
        task = asyncio.create_task(service.holder._session_heartbeat("sess-flaky"))
        try:
            await asyncio.wait_for(recovered.wait(), timeout=2.0)
            assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    try:
        service.holder.run_coroutine_threadsafe(run()).result(timeout=5)
        assert calls >= 4
    finally:
        service.close()


def test_holder_close_waits_for_cancelled_poller_cleanup_before_closing_pools() -> None:
    events: list[str] = []
    started = asyncio.Event()
    service = sdk.ServiceClient(
        api_key="fw-test",
        base_url="https://trainer.test",
        _skip_session=True,
        _client_config={"use_pyqwest_transport": False},
    )

    async def poller() -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.01)
            events.append("poller_cleanup_done")

    service.holder._start_tracked_api_future(poller())
    service.holder.run_coroutine_threadsafe(started.wait()).result(timeout=2)

    class _RecordingPool:
        async def close(self) -> None:
            events.append("pool_close")

    service.holder._auxiliary_pools.append(cast(Any, _RecordingPool()))
    service.close()

    assert events == ["poller_cleanup_done", "pool_close"]
