"""Training tier selection and errors on both Training API v1 and v2."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import patch

import httpx
import pytest

from fireworks.training.sdk import FreeTierError, _rest_client
from fireworks.training.sdk._wire import transport as wire_transport, training_v2_pb2 as wire_pb
from fireworks.training.sdk.types import ClientConfigResponse
from fireworks.training.sdk.client import (
    TRAINING_TIER_ENV,
    FREE_TIER_RUN_NOTICE,
    TRAINING_TIER_HEADER,
    TrainingTier,
    FiretitanServiceClient,
)
from fireworks.training.sdk.errors import (
    FREE_TIER_RATE_LIMIT_NOTICE,
    TrainingAPIError,
    is_free_tier_reason,
    _FreeTierRateLimitNotice,
)
from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient
from fireworks.training.sdk._core._exceptions import RateLimitError
from fireworks.training.sdk._core.lib.retry_handler import RetryHandler
from fireworks.training.sdk._core.lib.api_future_impl import QueueState
from fireworks.training.sdk._core.lib.queue_state_logger import QueueStateLogger
from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder

_MODEL = "accounts/fireworks/models/glm-5p3-flash"
_SERVERLESS = "https://training.example.test/training/v1/serverless"
_DEDICATED = "https://trainer.example.test"


@pytest.fixture(params=["v1", "v2"])
def training_transport(request, monkeypatch):
    protocol, reqs = request.param, []
    v1_body = {
        "create_session": {"session_id": "ts-abc"},
        "create_model": {"request_id": "req-1"},
        "retrieve_future": {"model_id": "model-1"},
        "create_sampling_route": {},
    }

    def proto(msg, **hdrs):
        return httpx.Response(200, content=msg.SerializeToString(), headers={"content-type": wire_transport.PROTOBUF_CONTENT_TYPE, **hdrs})

    def respond(req):
        op, is_v2 = req.url.path.rsplit("/", 1)[-1], "/api/v2/" in req.url.path
        if protocol == "v1" and is_v2:
            return httpx.Response(404, json={"detail": "Not Found"})
        reqs.append(req)
        if is_v2:
            if op == "create_session":
                return proto(wire_pb.CreateSessionResponse(session_id="ts-abc"))
            if op == "create_model":
                return proto(wire_pb.SubmitResponse(), **{wire_transport.REQUEST_ID_HEADER: "req-1"})
            if op == "retrieve_future":
                return proto(
                    wire_pb.FutureResponse(create_model=wire_pb.CreateModelResult(model_id="model-1")),
                    **{wire_transport.FUTURE_STATE_HEADER: "done", wire_transport.FUTURE_OP_HEADER: "create_model", wire_transport.MODEL_ID_HEADER: "model-1"},
                )
        return httpx.Response(200, json=v1_body[op])

    def service(url=_SERVERLESS, **kwargs):
        return FiretitanServiceClient(
            api_key="fw-test", base_url=url, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)), _client_config={"use_pyqwest_transport": False}, **kwargs
        )

    monkeypatch.setenv("TINKER_TELEMETRY", "0")
    monkeypatch.setattr(_rest_client, "_make_sync_client", lambda _: httpx.Client(transport=httpx.MockTransport(respond)))
    return service, reqs


def test_tier_wire_precedence_validation_and_log(monkeypatch, caplog, training_transport):
    service_client, reqs = training_transport
    for env, run, expected in ((None, None, None), ("free", None, "free"), ("free", "paid", "paid"), (None, TrainingTier.FREE, "free")):
        monkeypatch.setenv(TRAINING_TIER_ENV, env) if env else monkeypatch.delenv(TRAINING_TIER_ENV, raising=False)
        reqs.clear()
        with caplog.at_level(logging.INFO, logger="fireworks.training.sdk.client"), closing(service_client(default_headers={"X-Test": "ok"})) as svc:
            svc.create_lora_training_client(_MODEL, training_tier=run)
            with pytest.raises(ValueError, match="already exists"):
                svc.create_lora_training_client(_MODEL, training_tier=run)
            other = "paid" if expected == "free" else "free"
            svc.create_lora_training_client(_MODEL, training_tier=other)
            for bad in ("Free", True):
                with pytest.raises(ValueError, match="training_tier must be 'free' or 'paid'"):
                    svc.create_lora_training_client(_MODEL, training_tier=bad)
        assert [r.headers.get(TRAINING_TIER_HEADER) for r in reqs if r.url.path.endswith("/create_model")] == [expected, other]
        assert all(TRAINING_TIER_HEADER not in r.headers for r in reqs if not r.url.path.endswith("/create_model"))
    assert "training_tier=free" in caplog.text and "training_tier=server default" in caplog.text
    reqs.clear()
    monkeypatch.setenv(TRAINING_TIER_ENV, "premium")
    with pytest.raises(ValueError, match=f"{TRAINING_TIER_ENV} must be 'free' or 'paid'"):
        service_client()
    monkeypatch.setenv(TRAINING_TIER_ENV, "free")
    for header_kwarg in ("default_headers", "managed_additional_headers"):
        with pytest.raises(ValueError, match="not a Fireworks-Training-Tier header"):
            service_client(**{header_kwarg: {"fireworks-training-tier": "free"}})
    with closing(service_client(_DEDICATED)) as dedicated:
        assert dedicated.default_training_tier is None
        with pytest.raises(ValueError, match="only supported for serverless"):
            dedicated.create_lora_training_client(_MODEL, training_tier="free")
    with pytest.raises(ValueError, match="only supported for serverless"):
        service_client(managed_config=SimpleNamespace(base_model=_MODEL, max_lora_rank=16)).create_lora_training_client(_MODEL, training_tier="paid")
    assert not [r for r in reqs if r.url.path.endswith("/create_model")]


@pytest.mark.parametrize(
    ("wire_format", "reason", "status"),
    [("v1", "FREE_TIER_CONCURRENCY_LIMIT", 503), ("v2", "FREE_TIER_CONCURRENCY_LIMIT", 503), ("v1", "FREE_TIER_NOT_AVAILABLE", 403), ("v2", "TRAINING_TIER_INVALID", 400), ("v1", "FREE_TIER_MODEL_NOT_ELIGIBLE", 412), ("v1", "FREE_TIER_RATE_LIMITED", 429)],
)
def test_tier_refusal_is_typed_and_not_retried(wire_format: str, reason: str, status: int) -> None:
    calls, msg = [], f"server says {reason.lower()}"

    def receive(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if wire_format == "v2":
            return httpx.Response(status, content=wire_pb.Error(message=msg, category="User", error_class=reason.lower()).SerializeToString(), headers={"content-type": wire_transport.PROTOBUF_CONTENT_TYPE})
        return httpx.Response(status, json={"error": {"code": 9, "message": msg, "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]}})

    async def run() -> Exception:
        client = AsyncTrainingHTTPClient(api_key="fw-test", base_url=_SERVERLESS, http_client=httpx.AsyncClient(transport=httpx.MockTransport(receive)), _client_config=ClientConfigResponse(use_pyqwest_transport=False), max_retries=1)
        try:
            with patch.object(AsyncTrainingHTTPClient, "_calculate_retry_timeout", return_value=0), pytest.raises((FreeTierError, RateLimitError)) as raised:
                post = client.post(f"/api/{wire_format}/create_model", cast_to=dict[str, object])
                await (post if reason == "FREE_TIER_RATE_LIMITED" else RetryHandler().execute(lambda: post))
        finally:
            await client.close()
        return raised.value

    err = asyncio.run(run())
    if reason == "FREE_TIER_RATE_LIMITED":
        assert isinstance(err, RateLimitError) and len(calls) == 2
        return
    assert isinstance(err, FreeTierError) and isinstance(err, TrainingAPIError) and len(calls) == 1 and err.reason == reason and str(err) == msg
    assert not InternalClientHolder._is_retryable_exception(err)


def test_free_tier_reason_classification() -> None:
    refusals = ("FREE_TIER_CONCURRENCY_LIMIT", "FREE_TIER_MODEL_NOT_ELIGIBLE", "FREE_TIER_NOT_ELIGIBLE", "FREE_TIER_NOT_AVAILABLE", "FREE_TIER_SOMETHING_NEW", "TRAINING_TIER_INVALID", "PAYMENT_METHOD_REQUIRED")
    assert all(map(is_free_tier_reason, refusals))
    assert not any(map(is_free_tier_reason, ("FREE_TIER_RATE_LIMITED", None, "", "RESOURCE_EXHAUSTED")))


def test_free_run_logs_one_notice_and_marks_queue_logger(monkeypatch, caplog, training_transport):
    service_client, _ = training_transport
    monkeypatch.delenv(TRAINING_TIER_ENV, raising=False)
    with caplog.at_level(logging.INFO, logger="fireworks.training.sdk.client"), closing(service_client()) as svc:
        free = svc.create_lora_training_client(_MODEL, training_tier="free")
        paid = svc.create_lora_training_client(_MODEL, training_tier="paid")
    notices = [r for r in caplog.records if r.getMessage() == FREE_TIER_RUN_NOTICE]
    assert len(notices) == 1 and notices[0].levelno == logging.WARNING
    assert free._queue_state_logger.free_tier and not paid._queue_state_logger.free_tier


@pytest.mark.parametrize(("free_tier", "expected"), [(False, "training service is short on capacity"), (True, "free tier run is waiting behind paid work")])
def test_capacity_pause_reason_names_the_tier(caplog, free_tier: bool, expected: str) -> None:
    with caplog.at_level(logging.WARNING, logger="fireworks.training.sdk._core.lib.queue_state_logger"):
        QueueStateLogger("model-1", "Training", free_tier=free_tier).on_queue_state_change(QueueState.PAUSED_CAPACITY, None)
    assert expected in caplog.text and "Tinker" not in caplog.text


_RATE_LIMITED_HEADER = {"Fireworks-Rejection-Reason": "FREE_TIER_RATE_LIMITED"}
_RATE_LIMITED_BODY = {"error": {"code": 8, "message": "slow down", "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "FREE_TIER_RATE_LIMITED"}]}}


@pytest.mark.parametrize(
    ("headers", "body", "warns"),
    [(_RATE_LIMITED_HEADER, {"error": {"message": "slow down"}}, True), ({}, _RATE_LIMITED_BODY, True), ({}, {"error": {"message": "slow down"}}, False)],
)
def test_free_tier_rate_limit_warns_once_per_service(caplog, headers, body, warns: bool) -> None:
    calls = []

    def receive(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(429, json=body, headers=headers)

    notice = _FreeTierRateLimitNotice()

    async def run() -> None:
        # Two pooled clients of one service share the notice.
        clients = [
            AsyncTrainingHTTPClient(api_key="fw-test", base_url=_SERVERLESS, http_client=httpx.AsyncClient(transport=httpx.MockTransport(receive)), _client_config=ClientConfigResponse(use_pyqwest_transport=False), max_retries=2, _free_tier_rate_limit_notice=notice)
            for _ in range(2)
        ]
        try:
            with patch.object(AsyncTrainingHTTPClient, "_calculate_retry_timeout", return_value=0):
                for client in clients:
                    with pytest.raises(RateLimitError):
                        await client.post("/api/v1/forward_backward", cast_to=dict[str, object])
        finally:
            for client in clients:
                await client.close()

    with caplog.at_level(logging.WARNING, logger="fireworks.training.sdk.errors"):
        asyncio.run(run())
    assert len(calls) == 6
    assert [r.getMessage() for r in caplog.records].count(FREE_TIER_RATE_LIMIT_NOTICE) == (1 if warns else 0)


def test_holder_pools_share_one_rate_limit_notice() -> None:
    holder = InternalClientHolder.__new__(InternalClientHolder)
    holder._constructor_kwargs = {"api_key": "fw-test"}
    holder._free_tier_rate_limit_notice = notice = _FreeTierRateLimitNotice()
    holder.get_loop = lambda: None
    pools = [holder._create_client_connection_pool(1, auth=object()) for _ in range(2)]
    assert all(pool._constructor_kwargs["_free_tier_rate_limit_notice"] is notice for pool in pools)
    assert "_free_tier_rate_limit_notice" not in holder._constructor_kwargs
