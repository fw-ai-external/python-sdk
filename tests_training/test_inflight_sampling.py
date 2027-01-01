"""Tests for Tinker-style inflight sampling in the training SDK.

Covers:
- ``save_weights_and_get_sampling_client(kind='snapshot'|'inflight')`` and its
  async/submit variants.
- Non-blocking publication on serverless (dedicated deployments reject inflight).
- Monotonic per-run versions, fresh per-save cache namespaces, and validation
  before any HTTP request.
- Inflight-aware ``DeploymentSampler`` / ``FiretitanSamplingClient`` headers,
  prompt-cache isolation keys, pickle and sampler-handle round-trips.
"""

from __future__ import annotations

import os
import re
import json
import time
import uuid
import base64
import pickle
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from fireworks.training.sdk import client as client_mod
from fireworks.training.sdk.client import (
    FiretitanServiceClient,
    FiretitanSamplingClient,
    FiretitanTrainingClient,
    _SamplingClientPickleState,
    _unpickle_firetitan_sampling_client,
)
from fireworks.training.sdk._constants import (
    INFLIGHT_SAMPLING_HEADER,
    INFLIGHT_MIN_WEIGHT_VERSION_HEADER,
)
from fireworks.training.sdk.deployment import DeploymentSampler
from fireworks.training.sdk._core._base_client import AsyncHttpxClientWrapper

_CHOICE = {
    "text": "hi",
    "finish_reason": "stop",
    "token_ids": [40, 50],
    "prompt_token_ids": [1, 2, 3],
}


def _sse_success() -> bytes:
    chunk = json.dumps({"id": "cmpl-test", "choices": [_CHOICE]})
    return f"data: {chunk}\n\ndata: [DONE]\n\n".encode("utf-8")


class _FakeRestClient:
    """Records serverless publish/delete calls made through ``_RestClient``."""

    posts: list[tuple[str, str, dict]] = []
    deletes: list[tuple[str, str]] = []
    post_status: int = 200
    delete_status: int = 204

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _post(self, path, **kwargs):
        type(self).posts.append((self.kwargs.get("base_url"), path, kwargs.get("json")))
        return SimpleNamespace(status_code=type(self).post_status, text="{}")

    def _delete(self, path, **kwargs):
        type(self).deletes.append((self.kwargs.get("base_url"), path))
        return SimpleNamespace(status_code=type(self).delete_status, text="")


@pytest.fixture
def fake_rest(monkeypatch):
    _FakeRestClient.posts = []
    _FakeRestClient.deletes = []
    _FakeRestClient.post_status = 200
    _FakeRestClient.delete_status = 204
    monkeypatch.setattr(client_mod, "_RestClient", _FakeRestClient)
    return _FakeRestClient


@pytest.fixture
def connect(monkeypatch):
    monkeypatch.setattr(
        "fireworks.training.sdk._core.lib.internal_client_holder.init_telemetry",
        lambda *_, **__: None,
    )
    monkeypatch.setattr(FiretitanServiceClient, "_resolved_account_id", lambda _: "test")
    resources = []

    def create(route="serverless", *, save_path=None):
        prefix = "/training/v1/serverless" if route == "serverless" else "/training/v1/rlorTrainerJobs/test/trainer"
        calls: list[tuple[str, dict]] = []
        pending: dict[str, dict] = {}

        def receive(request: httpx.Request) -> httpx.Response:
            assert request.url.path.startswith(prefix + "/api/v1/")
            operation = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content) if request.content else {}
            calls.append((operation, body))
            if operation == "create_session":
                return httpx.Response(200, json={"session_id": "ts-test"})
            if operation == "create_model":
                model_id = "run-0:train:0" if route == "serverless" else "model-0"
                request_id = f"create-{len(pending)}"
                pending[request_id] = {"type": "create_model", "model_id": model_id}
                return httpx.Response(200, json={"request_id": request_id})
            if operation == "save_weights_for_sampler":
                request_id = f"save-{len(pending)}"
                path = save_path(body["path"]) if save_path is not None else body["path"]
                pending[request_id] = {"path": path}
                return httpx.Response(200, json={"request_id": request_id})
            if operation == "unload_model":
                request_id = f"unload-{len(pending)}"
                pending[request_id] = {"type": "unload_model", "model_id": body["model_id"]}
                return httpx.Response(200, json={"request_id": request_id})
            if operation == "retrieve_future":
                return httpx.Response(200, json=pending[body["request_id"]])
            if operation == "telemetry":
                return httpx.Response(200, json={"status": "accepted"})
            if operation == "session_heartbeat":
                return httpx.Response(200, json={})
            raise AssertionError(f"Unexpected request: {operation}")

        http_client = AsyncHttpxClientWrapper(transport=httpx.MockTransport(receive))
        service = FiretitanServiceClient(
            api_key="fw-test",
            base_url="https://training.invalid" + prefix,
            http_client=http_client,
            _client_config={"use_pyqwest_transport": False, "parallel_fwdbwd_chunks": True},
            max_retries=0,
        )
        resources.append((service, http_client))
        return service, calls

    yield create
    for service, http_client in resources:
        service.holder.close()
        service.holder.run_coroutine_threadsafe(http_client.aclose()).result(timeout=5)


def _make_training_client(connect, route="serverless", *, save_path=None):
    service, calls = connect(route, save_path=save_path)
    client = service.create_training_client("test/model", lora_rank=8 if route == "serverless" else 0)
    return service, client, calls


# ---------------------------------------------------------------------------
# Inflight-aware DeploymentSampler / FiretitanSamplingClient
# ---------------------------------------------------------------------------


def _make_sampler(**kwargs) -> DeploymentSampler:
    defaults = dict(
        inference_url="https://api.example.com",
        model="m",
        api_key="secret-key",
        tokenizer=None,
    )
    defaults.update(kwargs)
    return DeploymentSampler(**defaults)


def test_completion_request_carries_inflight_headers_and_namespaced_isolation_key():
    seen: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "body": json.loads(request.content),
                "min_version": request.headers.get(INFLIGHT_MIN_WEIGHT_VERSION_HEADER),
                "inflight": request.headers.get(INFLIGHT_SAMPLING_HEADER),
            }
        )
        return httpx.Response(200, content=_sse_success())

    sampler = _make_sampler(cache_namespace="ns-1", min_weight_version=3, inflight=True)
    sampler._async_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def _run():
        await sampler.async_completions_stream(prompt=[1, 2, 3])
        await sampler.async_completions_stream(prompt=[1, 2, 3], prompt_cache_isolation_key="caller-key")

    try:
        asyncio.run(_run())
    finally:
        sampler.close()

    assert seen[0]["min_version"] == "3"
    assert seen[0]["inflight"] == "1"
    assert seen[0]["body"]["prompt_cache_isolation_key"] == "ns-1"
    assert seen[1]["body"]["prompt_cache_isolation_key"] == "ns-1:caller-key"


def test_completion_request_without_cache_namespace_leaves_caller_key_unchanged():
    seen: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "body": json.loads(request.content),
                "min_version": request.headers.get(INFLIGHT_MIN_WEIGHT_VERSION_HEADER),
                "inflight": request.headers.get(INFLIGHT_SAMPLING_HEADER),
            }
        )
        return httpx.Response(200, content=_sse_success())

    sampler = _make_sampler()
    sampler._async_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        asyncio.run(sampler.async_completions_stream(prompt=[1, 2, 3], prompt_cache_isolation_key="caller-key"))
    finally:
        sampler.close()

    assert seen[0]["body"]["prompt_cache_isolation_key"] == "caller-key"
    assert seen[0]["min_version"] is None
    assert seen[0]["inflight"] is None


def test_inflight_fields_survive_copy_pickle_and_sampler_handle(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env")
    client = FiretitanSamplingClient.create(
        inference_url="https://api.example.com",
        model="accounts/test/models/inflight--run-1",
        api_key="fw_main",
        cache_namespace="ns-123",
        min_weight_version=7,
        inflight=True,
    )

    copied = client.deployment_sampler._copy_for_r3_binding()
    assert copied.cache_namespace == "ns-123"
    assert copied.min_weight_version == 7
    assert copied.inflight is True

    restored_pickle = pickle.loads(pickle.dumps(client))
    assert restored_pickle.deployment_sampler.cache_namespace == "ns-123"
    assert restored_pickle.deployment_sampler.min_weight_version == 7
    assert restored_pickle.deployment_sampler.inflight is True

    handle = client.get_sampler_handle()
    restored_handle = FiretitanSamplingClient.from_sampler_handle(handle, api_key="fw_worker")
    assert restored_handle.deployment_sampler.cache_namespace == "ns-123"
    assert restored_handle.deployment_sampler.min_weight_version == 7
    assert restored_handle.deployment_sampler.inflight is True

    for item in (client, restored_pickle, restored_handle):
        item.close()


def test_legacy_sampler_handle_and_pickle_state_default_to_non_inflight(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env")
    client = FiretitanSamplingClient.create(
        inference_url="https://api.example.com",
        model="m",
        api_key="fw_main",
    )
    handle = client.get_sampler_handle()
    client.close()

    payload = json.loads(base64.urlsafe_b64decode(handle))
    for key in ("cache_namespace", "min_weight_version", "inflight"):
        payload.pop(key)
    legacy_handle = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    restored = FiretitanSamplingClient.from_sampler_handle(legacy_handle, api_key="fw_worker")
    try:
        assert restored.deployment_sampler.cache_namespace is None
        assert restored.deployment_sampler.min_weight_version is None
        assert restored.deployment_sampler.inflight is False
    finally:
        restored.close()

    # A pickle produced before the inflight fields existed unpickles into the
    # same dataclass with only the legacy attributes set.
    legacy_state = _SamplingClientPickleState(
        inference_url="https://api.example.com",
        model="m",
        additional_headers={},
        request_context=None,
        r3_store_id=None,
        r3_binding_required=False,
        api_key="fw_main",
    )
    for key in ("cache_namespace", "min_weight_version", "inflight"):
        legacy_state.__dict__.pop(key, None)
    rebuilt = _unpickle_firetitan_sampling_client(legacy_state)
    try:
        assert rebuilt.deployment_sampler.cache_namespace is None
        assert rebuilt.deployment_sampler.min_weight_version is None
        assert rebuilt.deployment_sampler.inflight is False
    finally:
        rebuilt.close()


# ---------------------------------------------------------------------------
# Validation before any HTTP request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["live", None, "SNAPSHOT", "", 1])
def test_invalid_kind_raises_before_any_request(connect, fake_rest, kind):
    _, client, calls = _make_training_client(connect)
    before = len(calls)

    with pytest.raises(ValueError, match="kind"):
        client.save_weights_and_get_sampling_client(kind=kind)
    with pytest.raises(ValueError, match="kind"):
        client.save_weights_and_get_sampling_client_submit(kind=kind)
    with pytest.raises(ValueError, match="kind"):
        asyncio.run(client.save_weights_and_get_sampling_client_async(kind=kind))

    assert len(calls) == before
    assert fake_rest.posts == []


# ---------------------------------------------------------------------------
# Snapshot kind preserves pinned behavior
# ---------------------------------------------------------------------------


class _FakeDeployManager:
    def __init__(self):
        self.hotloads: list[tuple[str, dict]] = []
        self.hotload_api_url = "https://api.example.com"
        self.account_id = "test"
        self.hotload_and_wait_calls = 0

    def _hotload_headers(self, *args, **kwargs):
        return {"X-Hotload": "1"}

    def _sync_request(self, url, **kwargs):
        self.hotloads.append((url, kwargs))
        return SimpleNamespace(
            is_success=True,
            status_code=200,
            json=lambda: {"ok": True},
            raise_for_status=lambda: None,
        )

    def hotload_and_wait(self, *args, **kwargs):
        self.hotload_and_wait_calls += 1
        raise AssertionError("hotload_and_wait must not be called for inflight publication")


class _FakeSamplerBackend:
    def __init__(self):
        self.deploy_mgr = _FakeDeployManager()
        self.deployment_id = "dep-1"
        self.base_model = "accounts/test/models/m"
        self.hot_load_bucket_url = None
        self.cmek_resource = None
        self.lora_rank = 0
        self.allow_rdma = False
        self._snapshot_types: dict[str, str] = {}
        self._snapshot_lora_ranks: dict[str, int] = {}
        self._base_identity = None
        self.hotload_calls: list[str] = []
        self.sampler_clients: list[FiretitanSamplingClient] = []

    def remember_saved_snapshot(self, *args, **kwargs):
        return None

    def hotload_saved_snapshot(self, model_path):
        self.hotload_calls.append(model_path)
        return True

    def get_sampling_client(self):
        client = FiretitanSamplingClient(
            DeploymentSampler(
                inference_url="https://inference.example.com",
                model="accounts/test/deployments/dep-1",
                api_key="fw-test",
            )
        )
        self.sampler_clients.append(client)
        return client


def test_snapshot_kind_preserves_pinned_snapshot_behavior(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "dedicated", save_path=lambda name: f"test/run-0/{name}")
    backend = _FakeSamplerBackend()
    client._sampler_backend = backend

    sampler = client.save_weights_and_get_sampling_client("snap", kind="snapshot")
    try:
        assert backend.hotload_calls == [f"test/run-0/snap-{client.session_id}"]
        assert sampler.deployment_sampler.cache_namespace is None
        assert sampler.deployment_sampler.min_weight_version is None
        assert sampler.deployment_sampler.inflight is False
    finally:
        sampler.close()

    saves = [body for op, body in calls if op == "save_weights_for_sampler"]
    assert len(saves) == 1
    assert saves[0]["path"] == f"snap-{client.session_id}"
    assert saves[0]["checkpoint_type"] == "base"
    assert fake_rest.posts == []
    assert fake_rest.deletes == []


def test_snapshot_submit_and_async_variants(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "dedicated", save_path=lambda name: f"test/run-0/{name}")
    backend = _FakeSamplerBackend()
    client._sampler_backend = backend

    submitted = client.save_weights_and_get_sampling_client_submit(name="snap-submit", kind="snapshot")
    async_sampler = asyncio.run(client.save_weights_and_get_sampling_client_async("snap-async", kind="snapshot"))
    submit_sampler = submitted.result(timeout=10)
    try:
        assert set(backend.hotload_calls) == {
            f"test/run-0/snap-submit-{client.session_id}",
            f"test/run-0/snap-async-{client.session_id}",
        }
        assert submit_sampler.deployment_sampler.inflight is False
        assert async_sampler.deployment_sampler.min_weight_version is None
    finally:
        submit_sampler.close()
        async_sampler.close()


@pytest.mark.parametrize("kind", ["snapshot", "inflight"])
def test_serverless_save_and_sample_preserves_protected_replay_binding(connect, fake_rest, kind):
    run = "run-" + "a" * 32
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/{run}/{name}")
    # The trainer already parsed the protected marker into a physical store and recipient.
    client.routing_matrix_format = "parquet_v1"
    client.r3_store_id = "store-1"
    client.supports_rollout_tokens_references = True
    client._replay_recipient = f"accounts/test/trainingRuns/{run}"
    sampler = client.save_weights_and_get_sampling_client(kind=kind)
    try:
        headers = {}
        sampler.deployment_sampler._set_shared_storage_headers(headers, None)
        assert headers["x-fireworks-r3-store-id"] == "cmek-replay-v1:store-1"
        assert headers["x-fireworks-replay-recipient"] == client.replay_recipient
        assert not sampler.deployment_sampler.rollout_tokens_supported
        assert sampler.deployment_sampler.inflight is (kind == "inflight")
    finally:
        sampler.close()


def test_snapshot_kind_auto_generates_name_and_works_on_serverless(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")

    sampler = client.save_weights_and_get_sampling_client(kind="snapshot")
    try:
        assert sampler.deployment_sampler.base_url == "https://training.invalid/training/v1/serverless"
        assert sampler.deployment_sampler.model.startswith(
            "accounts/test/trainingSessions/ts-test/checkpoints/test/run-0/sampler-"
        )
        assert sampler.deployment_sampler.cache_namespace is None
        assert sampler.deployment_sampler.min_weight_version is None
        assert sampler.deployment_sampler.inflight is False
    finally:
        sampler.close()

    saves = [body for op, body in calls if op == "save_weights_for_sampler"]
    assert len(saves) == 1
    assert saves[0]["path"].startswith("sampler-")
    assert fake_rest.posts == []


# ---------------------------------------------------------------------------
# Inflight kind: serverless
# ---------------------------------------------------------------------------


def test_serverless_inflight_publishes_non_blocking_with_monotonic_versions(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")

    clients = [client.save_weights_and_get_sampling_client(kind="inflight") for _ in range(3)]
    try:
        versions = [c.deployment_sampler.min_weight_version for c in clients]
        namespaces = [c.deployment_sampler.cache_namespace for c in clients]
        assert versions == [1, 2, 3]
        assert len(set(namespaces)) == 3
        for namespace in namespaces:
            uuid.UUID(namespace)  # valid UUID
        expected_model_paths = [body["model_path"] for _, _, body in fake_rest.posts]
        for version, (c, path) in enumerate(zip(clients, expected_model_paths), start=1):
            assert c.deployment_sampler.inflight is True
            assert re.fullmatch(rf"test/run-0/inflight-{version}-[0-9a-f]{{8}}-{re.escape(client.session_id)}", path)
            assert c.deployment_sampler.model == f"accounts/test/trainingSessions/ts-test/checkpoints/{path}"
            assert c.deployment_sampler.base_url == "https://training.invalid/training/v1/serverless"
    finally:
        for c in clients:
            c.close()

    assert len(set(expected_model_paths)) == 3
    assert fake_rest.posts == [
        (
            "https://training.invalid/training/v1/serverless",
            "/api/v1/publish_inflight_weights",
            {"session_id": "ts-test", "model_path": path, "weight_version": version},
        )
        for version, path in zip((1, 2, 3), expected_model_paths)
    ]
    # Only create_model and the saves polled trainer futures; publishing never
    # waited for serving replicas to load.
    assert sum(1 for op, _ in calls if op == "retrieve_future") == 4
    # SDK defers checkpoint reclamation to retention/GC instead of blocking on CP DELETE.
    assert fake_rest.deletes == []


def test_concurrent_inflight_submits_do_not_deadlock_when_turn_1_starts_before_turn_0(connect, fake_rest):
    """Thread B parked in turn 1's _take_turn before thread A submits turn 0 must not deadlock."""
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    turn0_reserved = threading.Event()
    release_turn0 = threading.Event()
    orig_prepare = FiretitanTrainingClient._prepare_inflight_call

    def pausing_prepare(self, name=None):
        prepared = orig_prepare(self, name)
        if prepared["save_request_id"] == 0:
            turn0_reserved.set()
            assert release_turn0.wait(timeout=5)
        return prepared

    with (
        patch.object(FiretitanTrainingClient, "_prepare_inflight_call", pausing_prepare),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        fut_a = pool.submit(client.save_weights_and_get_sampling_client_submit, kind="inflight")
        assert turn0_reserved.wait(timeout=5)
        # Thread B submits turn 1 while thread A still holds turn 0's reservation.
        fut_b = client.save_weights_and_get_sampling_client_submit(kind="inflight")
        # Wait until turn 1's coroutine is actually parked waiting on turn 0; only then
        # release thread A. With the old lock order (guard before _take_turn) this deadlocks.
        deadline = time.time() + 5.0
        while not client._turn_waiters.get(1) and time.time() < deadline:
            time.sleep(0.005)
        assert client._turn_waiters.get(1), "turn 1 never reached _take_turn"
        release_turn0.set()
        c_a = fut_a.result(timeout=10).result(timeout=10)
        c_b = fut_b.result(timeout=10)
    try:
        assert [c_a.deployment_sampler.min_weight_version, c_b.deployment_sampler.min_weight_version] == [1, 2]
        assert c_a.deployment_sampler.cache_namespace != c_b.deployment_sampler.cache_namespace
        seqs = [body["seq_id"] for op, body in calls if op == "save_weights_for_sampler"]
        assert seqs == [1, 2]
    finally:
        c_a.close()
        c_b.close()


def test_concurrent_inflight_submits_never_duplicate_versions(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(client.save_weights_and_get_sampling_client_submit, kind="inflight") for _ in range(4)]
        results = [future.result(timeout=20).result(timeout=20) for future in futures]
    try:
        versions = sorted(c.deployment_sampler.min_weight_version for c in results)
        assert versions == [1, 2, 3, 4]
        assert len({c.deployment_sampler.cache_namespace for c in results}) == 4
    finally:
        for c in results:
            c.close()


def test_submit_keeps_retry_config_as_first_positional_argument(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    sampler = client.save_weights_and_get_sampling_client_submit(None, kind="inflight").result(timeout=10)
    try:
        assert sampler.deployment_sampler.min_weight_version == 1
    finally:
        sampler.close()


def test_inflight_async_variant_returns_sampling_client(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    sampler = asyncio.run(client.save_weights_and_get_sampling_client_async(kind="inflight"))
    try:
        assert sampler.deployment_sampler.min_weight_version == 1
        assert sampler.deployment_sampler.inflight is True
        assert sampler.deployment_sampler.cache_namespace is not None
    finally:
        sampler.close()


def test_returned_inflight_client_requests_carry_headers_and_isolated_cache_key(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    c1 = client.save_weights_and_get_sampling_client(kind="inflight")
    c2 = client.save_weights_and_get_sampling_client(kind="inflight")
    seen: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "body": json.loads(request.content),
                "min_version": request.headers.get(INFLIGHT_MIN_WEIGHT_VERSION_HEADER),
                "inflight": request.headers.get(INFLIGHT_SAMPLING_HEADER),
            }
        )
        return httpx.Response(200, content=_sse_success())

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    c1.deployment_sampler._async_client = async_client
    c2.deployment_sampler._async_client = async_client

    async def _run():
        await c1.deployment_sampler.async_completions_stream(prompt=[1, 2, 3])
        await c1.deployment_sampler.async_completions_stream(prompt=[1, 2, 3])
        await c2.deployment_sampler.async_completions_stream(prompt=[1, 2, 3])

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(async_client.aclose())
        c1.close()
        c2.close()

    ns1 = c1.deployment_sampler.cache_namespace
    ns2 = c2.deployment_sampler.cache_namespace
    assert seen[0]["min_version"] == "1"
    assert seen[0]["inflight"] == "1"
    assert seen[0]["body"]["prompt_cache_isolation_key"] == ns1
    assert seen[1]["body"]["prompt_cache_isolation_key"] == ns1
    assert seen[2]["body"]["prompt_cache_isolation_key"] == ns2
    assert ns1 != ns2


# ---------------------------------------------------------------------------
# FiretitanTrainingClient.save_weights_for_sampler_ext stays compatible
# ---------------------------------------------------------------------------


def test_inflight_ttl_seconds_passed_through_and_snapshot_rejects_it(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    sampler = client.save_weights_and_get_sampling_client(kind="inflight", ttl_seconds=30)
    sampler.close()
    saves = [body for op, body in calls if op == "save_weights_for_sampler"]
    assert len(saves) == 1
    assert saves[0]["ttl_seconds"] == 30

    before = len(calls)
    with pytest.raises(NotImplementedError, match="ttl_seconds"):
        client.save_weights_and_get_sampling_client(kind="snapshot", ttl_seconds=30)
    assert len(calls) == before


def test_inflight_does_not_advance_explicit_checkpoint_chain(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")

    sampler = client.save_weights_and_get_sampling_client(kind="inflight")
    sampler.close()
    assert client._sampler_checkpoint_saved is False

    client.save_weights_for_sampler("explicit").result(timeout=5)
    saves = [body for op, body in calls if op == "save_weights_for_sampler"]
    assert [body["checkpoint_type"] for body in saves] == ["base", "base"]


@pytest.mark.parametrize("kind", ["snapshot", "inflight"])
@pytest.mark.parametrize("api", ["sync", "submit", "async"])
def test_unresolved_replay_binding_precedes_save_and_publication(connect, fake_rest, kind, api):
    run = "run-" + "a" * 32
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/{run}/{name}")
    client.routing_matrix_format = "parquet_v1"
    client.r3_store_id = "store-1"
    lookups = []

    def resolve(model_id):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        lookups.append(loop)
        return None if len(lookups) == 1 else f"accounts/test/trainingRuns/{run}"

    client._resolve_replay_run = resolve

    def save():
        if api == "async":
            return asyncio.run(client.save_weights_and_get_sampling_client_async(kind=kind))
        if api == "submit":
            return client.save_weights_and_get_sampling_client_submit(kind=kind).result(timeout=10)
        return client.save_weights_and_get_sampling_client(kind=kind)

    next_id = client._request_id_counter
    with pytest.raises(client_mod.TrainingError, match="recipient run name"):
        save()
    assert not [op for op, _ in calls if op == "save_weights_for_sampler"]
    assert not fake_rest.posts
    assert client._request_id_counter == next_id
    sampler = save()
    try:
        assert lookups == [None, None]
        assert sampler.deployment_sampler.replay_recipient == f"accounts/test/trainingRuns/{run}"
        assert len([op for op, _ in calls if op == "save_weights_for_sampler"]) == 1
        if kind == "inflight":
            assert sampler.deployment_sampler.min_weight_version == 1
            assert len(fake_rest.posts) == 1
    finally:
        sampler.close()


def test_inflight_rest_auth_rejects_legacy_tml_key_before_saving(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    client._fireworks_api_key = None
    client.holder._api_key = "tml-legacy-key"
    with pytest.raises(ValueError, match="Fireworks API key"):
        client.save_weights_and_get_sampling_client(kind="inflight")
    assert [op for op, _ in calls if op == "save_weights_for_sampler"] == []
    assert fake_rest.posts == []


def test_failed_publish_does_not_stall_later_operations(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    fake_rest.post_status = 500
    with pytest.raises(RuntimeError, match="publish inflight weights"):
        client.save_weights_and_get_sampling_client(kind="inflight")
    fake_rest.post_status = 200
    sampler = client.save_weights_and_get_sampling_client(kind="inflight")
    try:
        assert sampler.deployment_sampler.min_weight_version == 2
        saved = client.save_weights_for_sampler("after-failure").result(timeout=5)
        assert saved.path.endswith(f"after-failure-{client.session_id}")
    finally:
        sampler.close()


def test_ephemeral_names_are_random(connect, fake_rest):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    c1 = client.save_weights_and_get_sampling_client(kind="inflight")
    c2 = client.save_weights_and_get_sampling_client(kind="inflight")
    try:
        first_name = os.path.basename(fake_rest.posts[0][2]["model_path"])
        second_name = os.path.basename(fake_rest.posts[1][2]["model_path"])
        assert first_name != f"inflight-1-{client.session_id}"
        assert re.fullmatch(rf"inflight-1-[0-9a-f]{{8}}-{re.escape(client.session_id)}", first_name)
        assert re.fullmatch(rf"inflight-2-[0-9a-f]{{8}}-{re.escape(client.session_id)}", second_name)
        assert fake_rest.deletes == []
    finally:
        c1.close()
        c2.close()


def test_session_qualified_snapshot_path_builds_sampling_client(connect, fake_rest):
    def save_path(name):
        return f"accounts/test/trainingSessions/ts-test/checkpoints/test/run-0/{name}"

    _, client, _ = _make_training_client(connect, "serverless", save_path=save_path)
    sampler = client.save_weights_and_get_sampling_client(kind="snapshot", name="snap-1")
    try:
        assert (
            sampler.deployment_sampler.model
            == f"accounts/test/trainingSessions/ts-test/checkpoints/test/run-0/snap-1-{client.session_id}"
        )
    finally:
        sampler.close()


def test_serverless_inflight_saves_keep_trainer_sequence_contiguous(connect, fake_rest):
    """Serverless publication sends no second trainer op, so only one seq id is consumed."""
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    c1 = client.save_weights_and_get_sampling_client(kind="inflight")
    c2 = client.save_weights_and_get_sampling_client(kind="inflight")
    client.save_weights_for_sampler("explicit").result(timeout=5)
    try:
        seqs = [body["seq_id"] for op, body in calls if op == "save_weights_for_sampler"]
        assert seqs == [1, 2, 3]
    finally:
        c1.close()
        c2.close()


def test_dedicated_inflight_is_rejected_before_saving(connect, fake_rest):
    """Inflight sampling is serverless-only; dedicated clients fail before saving or hot-loading."""
    _, client, calls = _make_training_client(connect, "dedicated", save_path=lambda name: f"test/run-0/{name}")
    backend = _FakeSamplerBackend()
    client._sampler_backend = backend
    with pytest.raises(NotImplementedError, match="serverless"):
        client.save_weights_and_get_sampling_client(kind="inflight")
    assert not any(op == "save_weights_for_sampler" for op, _ in calls)
    assert backend.hotload_calls == []
    assert fake_rest.posts == []
    # Snapshot kind still works on dedicated.
    sampler = client.save_weights_and_get_sampling_client("snap", kind="snapshot")
    sampler.close()


def test_inflight_rejects_explicit_name_before_any_request(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    before = len(calls)
    with pytest.raises(ValueError, match="name"):
        client.save_weights_and_get_sampling_client("step-10", kind="inflight")
    with pytest.raises(ValueError, match="name"):
        asyncio.run(client.save_weights_and_get_sampling_client_async("step-10", kind="inflight"))
    assert len(calls) == before
    assert fake_rest.posts == []


def test_inflight_surfaces_session_lookup_failure(connect, fake_rest, monkeypatch):
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")

    def failing_session_id():
        raise RuntimeError("holder closed")

    monkeypatch.setattr(client.holder, "get_session_id", failing_session_id)
    with pytest.raises(RuntimeError, match="holder closed"):
        client.save_weights_and_get_sampling_client(kind="inflight")
    assert fake_rest.posts == []


def test_serverless_publish_retries_with_newer_version_after_stale_conflict(connect, fake_rest):
    """After SDK reattach, a stale publish advances to the serving pointer's version."""
    _, client, _ = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    responses = [
        SimpleNamespace(status_code=409, text='{"detail": "stale", "current_weight_version": 8}'),
        SimpleNamespace(status_code=200, text="{}"),
    ]
    seen_versions = []

    class RetryRest:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _post(self, path, **kwargs):
            seen_versions.append(kwargs["json"]["weight_version"])
            return responses.pop(0)

        def _delete(self, path, **kwargs):
            return SimpleNamespace(status_code=204, text="")

    with patch.object(client_mod, "_RestClient", RetryRest):
        sampler = client.save_weights_and_get_sampling_client(kind="inflight")
    try:
        assert seen_versions == [1, 9]
        assert sampler.deployment_sampler.min_weight_version == 9
    finally:
        sampler.close()


def test_full_parameter_snapshot_saves_use_base_export_twice(connect, fake_rest):
    _, client, calls = _make_training_client(connect, "dedicated", save_path=lambda name: f"test/run-0/{name}")
    backend = _FakeSamplerBackend()
    client._sampler_backend = backend
    s1 = client.save_weights_and_get_sampling_client("snap1", kind="snapshot")
    s2 = client.save_weights_and_get_sampling_client("snap2", kind="snapshot")
    s1.close()
    s2.close()
    saves = [body for op, body in calls if op == "save_weights_for_sampler"]
    assert [body["checkpoint_type"] for body in saves] == ["base", "base"]


def test_unload_model_waits_for_concurrent_inflight_save(connect, fake_rest):
    """Inflight saves are admitted operations so unload_model waits instead of racing them."""
    _, client, calls = _make_training_client(connect, "serverless", save_path=lambda name: f"test/run-0/{name}")
    save_entered = threading.Event()
    allow_save_finish = threading.Event()
    orig_save = FiretitanTrainingClient._save_sampler_snapshot

    async def gated_save(self, *args, **kwargs):
        save_entered.set()
        await asyncio.to_thread(allow_save_finish.wait, 5)
        return await orig_save(self, *args, **kwargs)

    with patch.object(FiretitanTrainingClient, "_save_sampler_snapshot", gated_save):
        inflight_fut = client.save_weights_and_get_sampling_client_submit(kind="inflight")
        assert save_entered.wait(timeout=5)
        unload_fut = client.unload_model()
        time.sleep(0.1)
        assert not unload_fut.future().done()
        assert not any(op == "unload_model" for op, _ in calls)
        allow_save_finish.set()
        sampler = inflight_fut.result(timeout=5)
        unload_fut.result(timeout=5)
    sampler.close()
    op_names = [op for op, _ in calls if op in ("save_weights_for_sampler", "unload_model")]
    assert op_names == ["save_weights_for_sampler", "unload_model"]
