"""Tests for workload identity federation (WIF) in the training SDK (httpx mocks only)."""

from __future__ import annotations

import json
import base64
import pickle
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fireworks.lib import workload_identity as wi
from fireworks.training.sdk._core import TrainingError
from fireworks.training.sdk.client import (
    FiretitanServiceClient,
    FiretitanSamplingClient,
)
from fireworks.training.sdk.trainer import TrainerJobManager
from fireworks.lib.workload_identity import (
    DEFAULT_TOKEN_EXCHANGE_URL,
    WorkloadIdentity,
    WorkloadIdentityAuth,
)
from fireworks.training.sdk.sampling import DeploymentSampler
from fireworks.training.sdk.deployment import DeploymentManager
from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient
from fireworks.training.sdk.weight_syncer import WeightSyncer
from fireworks.training.sdk.fireworks_client import FireworksClient
from fireworks.training.sdk._core.lib._auth_token_provider import (
    DEFAULT_TRAINING_TOKEN_EXCHANGE_URL,
    CredentialCmdAuthProvider,
    WorkloadIdentityAuthProvider,
    resolve_auth_provider,
    training_token_exchange_url_for,
)
from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import SamplingClient


def _make_wif(
    *,
    subject_token: str = "eyJhbGciOiJSUzI1NiJ9.subject.sig",
    identity_provider_id: str = "accounts/test-acct/workloadIdentityBindings/prov-k8s",
    service_account_id: str = "accounts/test-acct/users/sa-train",
    refresh_buffer_seconds: float | None = None,
    token_exchange_url: str | None = None,
) -> WorkloadIdentity:
    cfg: WorkloadIdentity = {
        "provider": {"token_type": "jwt", "get_token": lambda: subject_token},
        "identity_provider_id": identity_provider_id,
        "service_account_id": service_account_id,
    }
    if refresh_buffer_seconds is not None:
        cfg["refresh_buffer_seconds"] = refresh_buffer_seconds
    if token_exchange_url is not None:
        cfg["token_exchange_url"] = token_exchange_url
    return cfg


def _exchange_response(api_key: str, *, expires_in: int = 3600) -> httpx.Response:
    return httpx.Response(
        200,
        json={"access_token": api_key, "token_type": "Bearer", "expires_in": expires_in},
    )


class TestTrainingTokenExchangeUrl:
    @pytest.mark.parametrize(
        ("base_url", "expected"),
        [
            (None, "https://gateway.fireworks.ai/v1/oauth/token"),
            ("https://api.fireworks.ai", "https://gateway.fireworks.ai/v1/oauth/token"),
            (
                "https://api.fireworks.ai/training/v1/serverless",
                "https://gateway.fireworks.ai/v1/oauth/token",
            ),
            (
                "https://api.fireworks.ai/training/v1/rlor/job-123/",
                "https://gateway.fireworks.ai/v1/oauth/token",
            ),
            (
                "https://staging.fireworks.ai/training/v1/serverless/",
                "https://staging.fireworks.ai/v1/oauth/token",
            ),
            (
                "https://custom.example.com",
                "https://custom.example.com/v1/oauth/token",
            ),
        ],
    )
    def test_resolution(self, base_url: str | None, expected: str) -> None:
        assert training_token_exchange_url_for(base_url) == expected

    def test_workload_identity_struct_token_exchange_url_overrides_base_url(self) -> None:
        provider = WorkloadIdentityAuthProvider(
            _make_wif(token_exchange_url="https://auth.internal/custom/token"),
            base_url="https://api.fireworks.ai/training/v1/serverless",
        )
        assert provider.auth.token_exchange_url == "https://auth.internal/custom/token"


class TestWorkloadIdentityAuthProvider:
    def test_sync_exchange_cache_and_401_refresh(self) -> None:
        exchange_calls = 0
        seen_api_keys: list[str] = []

        def exchange_handler(request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            assert str(request.url) == DEFAULT_TOKEN_EXCHANGE_URL
            return _exchange_response(f"fw_ephemeral_{exchange_calls}")

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(exchange_handler)),
        )
        provider = WorkloadIdentityAuthProvider(auth)

        api_calls = 0

        def api_handler(request: httpx.Request) -> httpx.Response:
            nonlocal api_calls
            api_calls += 1
            seen_api_keys.append(request.headers["X-API-Key"])
            if api_calls == 2:
                return httpx.Response(401, json={"error": "revoked"})
            return httpx.Response(200, json={"ok": True})

        with httpx.Client(transport=httpx.MockTransport(api_handler), auth=provider) as client:
            r1 = client.get("https://api.fireworks.ai/training/v1/serverless/health")
            assert r1.status_code == 200
            # Cached key reused on next call; server rejects it with 401 -> refreshes and retries once.
            r2 = client.get("https://api.fireworks.ai/training/v1/serverless/health")
            assert r2.status_code == 200

        assert exchange_calls == 2
        assert seen_api_keys == ["fw_ephemeral_1", "fw_ephemeral_1", "fw_ephemeral_2"]

    def test_sync_401_retries_at_most_once(self) -> None:
        exchange_calls = 0

        def exchange_handler(_request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            return _exchange_response(f"fw_ephemeral_{exchange_calls}")

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(exchange_handler)),
        )
        provider = WorkloadIdentityAuthProvider(auth)

        api_calls = 0

        def always_401(_request: httpx.Request) -> httpx.Response:
            nonlocal api_calls
            api_calls += 1
            return httpx.Response(401, json={"error": "still unauthorized"})

        with httpx.Client(transport=httpx.MockTransport(always_401), auth=provider) as client:
            resp = client.get("https://api.fireworks.ai/v1/accounts")

        assert resp.status_code == 401
        assert api_calls == 2
        assert exchange_calls == 2

    @pytest.mark.asyncio
    async def test_async_exchange_and_401_refresh_and_bearer_header(self) -> None:
        exchange_calls = 0
        seen_headers: list[tuple[str, str]] = []

        def exchange_handler(request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            assert str(request.url) == DEFAULT_TOKEN_EXCHANGE_URL
            return _exchange_response(f"fw_async_{exchange_calls}")

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(exchange_handler)),
        )
        provider = WorkloadIdentityAuthProvider(auth)

        api_calls = 0

        def api_handler(request: httpx.Request) -> httpx.Response:
            nonlocal api_calls
            api_calls += 1
            seen_headers.append((request.headers["X-API-Key"], request.headers.get("Authorization", "")))
            if api_calls == 1:
                return httpx.Response(401, json={"error": "expired"})
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(api_handler), auth=provider) as client:
            resp = await client.post(
                "https://api.fireworks.ai/inference/v1/completions",
                headers={"Authorization": "Bearer "},
            )

        assert resp.status_code == 200
        assert exchange_calls == 2
        assert seen_headers == [
            ("fw_async_1", "Bearer fw_async_1"),
            ("fw_async_2", "Bearer fw_async_2"),
        ]

    def test_pre_expiry_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = [1000.0]
        monkeypatch.setattr(wi, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _s: None))
        monkeypatch.setattr(wi, "random", SimpleNamespace(uniform=lambda _lo, _hi: 0.0))

        exchange_calls = 0

        def exchange_handler(_request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            return _exchange_response(f"fw_key_{exchange_calls}", expires_in=600)

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(refresh_buffer_seconds=300.0),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(exchange_handler)),
        )
        provider = WorkloadIdentityAuthProvider(auth)
        assert provider.get_token_sync() == "fw_key_1"
        now[0] = 1200.0
        assert provider.get_token_sync() == "fw_key_1"
        now[0] = 1301.0
        assert provider.get_token_sync() == "fw_key_2"
        assert exchange_calls == 2

    def test_resolve_auth_provider_mutual_exclusivity_and_credential_cmd_preserved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wif = _make_wif()
        with pytest.raises(TrainingError, match="mutually exclusive"):
            resolve_auth_provider("fw_static", enforce_cmd=False, workload_identity=wif)

        provider = resolve_auth_provider(
            None,
            enforce_cmd=False,
            workload_identity=wif,
            base_url="https://api.fireworks.ai/training/v1/serverless",
        )
        assert isinstance(provider, WorkloadIdentityAuthProvider)
        assert provider.auth.token_exchange_url == DEFAULT_TRAINING_TOKEN_EXCHANGE_URL

        # Existing FIREWORKS_CREDENTIAL_CMD behavior stays unchanged when WIF is not set.
        monkeypatch.setenv("FIREWORKS_CREDENTIAL_CMD", "echo fw_from_cmd")
        cmd_provider = resolve_auth_provider(None, enforce_cmd=True)
        assert isinstance(cmd_provider, CredentialCmdAuthProvider)

    def test_provider_refuses_pickling(self) -> None:
        provider = WorkloadIdentityAuthProvider(_make_wif())
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(provider)

    def test_resolve_auth_provider_qualifies_bare_selectors_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FIREWORKS_ACCOUNT_ID", "env-train-acct")
        provider = resolve_auth_provider(
            None,
            enforce_cmd=False,
            workload_identity=_make_wif(identity_provider_id="prov-k8s", service_account_id="sa-train"),
        )
        assert isinstance(provider, WorkloadIdentityAuthProvider)
        body = provider.auth._request_body()
        assert body["identity_provider_id"] == "accounts/env-train-acct/workloadIdentityBindings/prov-k8s"
        assert body["service_account_id"] == "accounts/env-train-acct/users/sa-train"


class TestAsyncTrainingHTTPClientWif:
    @pytest.mark.asyncio
    async def test_client_sends_x_api_key_and_retries_401(self) -> None:
        exchange_calls = 0
        seen_keys: list[str] = []

        def exchange_handler(request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            assert str(request.url) == DEFAULT_TOKEN_EXCHANGE_URL
            return _exchange_response(f"fw_train_{exchange_calls}")

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(exchange_handler)),
        )

        api_calls = 0

        def api_handler(request: httpx.Request) -> httpx.Response:
            nonlocal api_calls
            api_calls += 1
            seen_keys.append(request.headers["X-API-Key"])
            if api_calls == 1:
                return httpx.Response(401, json={"error": "invalid"})
            return httpx.Response(200, json={"status": "ok"})

        async with AsyncTrainingHTTPClient(
            base_url="https://api.fireworks.ai/training/v1/serverless",
            workload_identity=auth,
            http_client=httpx.AsyncClient(
                base_url="https://api.fireworks.ai/training/v1/serverless",
                transport=httpx.MockTransport(api_handler),
            ),
            max_retries=0,
        ) as client:
            resp = await client.get("/api/v1/healthz", cast_to=httpx.Response)
            assert resp.status_code == 200

        assert exchange_calls == 2
        assert seen_keys == ["fw_train_1", "fw_train_2"]

    def test_client_rejects_api_key_and_workload_identity(self) -> None:
        with pytest.raises(TrainingError, match="mutually exclusive"):
            AsyncTrainingHTTPClient(api_key="fw_static", workload_identity=_make_wif())


class TestManagersAndSamplersWif:
    def test_managers_mutual_exclusivity_and_sync_401_refresh(self) -> None:
        wif = _make_wif()
        for cls in (FireworksClient, TrainerJobManager, DeploymentManager):
            with pytest.raises(TrainingError, match="mutually exclusive"):
                cls(api_key="fw_static", workload_identity=wif)
            with pytest.raises(TrainingError, match="Either api_key or workload_identity"):
                cls()

        exchange_calls = 0

        def exchange_handler(request: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            assert str(request.url) == DEFAULT_TOKEN_EXCHANGE_URL
            return _exchange_response(f"fw_mgr_{exchange_calls}")

        shared_auth = WorkloadIdentityAuth(
            workload_identity=wif,
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(exchange_handler)),
        )

        seen_keys: list[str] = []
        api_calls = 0

        def cp_handler(request: httpx.Request) -> httpx.Response:
            nonlocal api_calls
            api_calls += 1
            seen_keys.append(request.headers["X-API-Key"])
            if api_calls == 1:
                return httpx.Response(401, json={"error": "expired"})
            return httpx.Response(200, json={"accounts": [{"name": "accounts/acct-train"}]})

        mgr = TrainerJobManager(workload_identity=shared_auth)
        mgr._sync_client = httpx.Client(transport=httpx.MockTransport(cp_handler), auth=mgr._httpx_auth)
        try:
            assert mgr.account_id == "acct-train"
        finally:
            mgr.close()

        assert exchange_calls == 2
        assert seen_keys == ["fw_mgr_1", "fw_mgr_2"]

    def test_weight_syncer_propagates_shared_wif_auth(self) -> None:
        shared_auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
        )
        deploy_mgr = DeploymentManager(workload_identity=shared_auth)
        deploy_mgr._account_id = "acct-train"
        try:
            syncer = WeightSyncer(
                policy_client=SimpleNamespace(),  # type: ignore[arg-type]
                deploy_mgr=deploy_mgr,
                deployment_id="dep-1",
                base_model="accounts/fireworks/models/qwen3-8b",
            )
            sampler = syncer.get_deployment_sampler()
            assert sampler._workload_identity_auth is shared_auth
            assert sampler.api_key == ""
        finally:
            deploy_mgr.close()

    def test_deployment_sampler_mutual_exclusivity(self) -> None:
        wif = _make_wif()
        with pytest.raises(TrainingError, match="mutually exclusive"):
            DeploymentSampler(
                inference_url="https://api.fireworks.ai",
                model="accounts/a/models/m",
                api_key="fw_static",
                workload_identity=wif,
            )


class TestFiretitanServiceClientAndSamplerHandlesWif:
    def test_service_client_rejects_both_and_ignores_env_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env_should_not_be_used")
        wif = _make_wif()

        with pytest.raises(TrainingError, match="mutually exclusive"):
            FiretitanServiceClient(api_key="fw_static", workload_identity=wif)

        with pytest.raises(TrainingError, match="mutually exclusive"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw_static",
                workload_identity=wif,
                base_model="accounts/fireworks/models/qwen3-8b",
                lora_rank=16,
            )

        managed_svc = FiretitanServiceClient.from_firetitan_config(
            workload_identity=wif,
            base_model="accounts/fireworks/models/qwen3-8b",
            lora_rank=16,
        )
        assert managed_svc._fireworks_api_key is None
        assert isinstance(managed_svc._workload_identity_auth, WorkloadIdentityAuth)
        assert managed_svc._workload_identity_auth.token_exchange_url == DEFAULT_TRAINING_TOKEN_EXCHANGE_URL

    def test_wif_sampling_client_refuses_pickle_but_supports_credential_free_handle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
        secret_subject_token = "eyJhbGciOiJSUzI1NiJ9.super-secret-oidc-jwt.sig"
        wif = _make_wif(subject_token=secret_subject_token)

        client = FiretitanSamplingClient.create(
            inference_url="https://api.fireworks.ai",
            model="accounts/acct-train/models/m",
            workload_identity=wif,
            additional_headers={"X-Custom-Header": "keep-me", "Authorization": "Bearer drop-me"},
        )
        try:
            with pytest.raises(TypeError, match="Cannot pickle a workload-identity-authenticated"):
                pickle.dumps(client)

            handle = client.get_sampler_handle()
            decoded: dict[str, Any] = json.loads(base64.urlsafe_b64decode(handle))
            assert decoded["api_key"] is None
            assert decoded["additional_headers"] == {"X-Custom-Header": "keep-me"}
            assert secret_subject_token not in handle
            assert "workload_identity" not in decoded

            with pytest.raises(TrainingError, match="mutually exclusive"):
                FiretitanSamplingClient.from_sampler_handle(handle, api_key="fw_static", workload_identity=wif)

            rebuilt = FiretitanSamplingClient.from_sampler_handle(
                handle,
                workload_identity=_make_wif(
                    subject_token="worker-oidc-token",
                    token_exchange_url="https://auth.worker.internal/v1/oauth/token",
                ),
            )
            try:
                assert rebuilt.deployment_sampler._workload_identity_auth is not None
                assert (
                    rebuilt.deployment_sampler._workload_identity_auth.token_exchange_url
                    == "https://auth.worker.internal/v1/oauth/token"
                )
                assert rebuilt.deployment_sampler.api_key == ""
                assert rebuilt.deployment_sampler.additional_headers == {"X-Custom-Header": "keep-me"}
            finally:
                rebuilt.close()
        finally:
            client.close()

    def test_core_sampling_client_refuses_pickle_under_wif(self) -> None:
        class _DummyHolder:
            _workload_identity_auth = WorkloadIdentityAuth(
                workload_identity=_make_wif(),
                token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            )

            def get_telemetry(self) -> None:
                return None

        sc = SamplingClient.__new__(SamplingClient)
        sc.holder = _DummyHolder()  # type: ignore[assignment]
        sc.model_path = "m"
        sc.base_model = None
        sc.sampling_client_id = 1
        with pytest.raises(TypeError, match="Cannot pickle a workload-identity-authenticated"):
            pickle.dumps(sc)

    @pytest.mark.parametrize("use_env", [False, True])
    def test_core_sampling_client_rejects_subprocess_sampling_under_wif(
        self, monkeypatch: pytest.MonkeyPatch, use_env: bool
    ) -> None:
        holder = SimpleNamespace(
            _workload_identity_auth=WorkloadIdentityAuth(
                workload_identity=_make_wif(),
                token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            ),
            _client_config=SimpleNamespace(sample_max_concurrent_requests=4, sample_enable_stuck_detection=True),
            get_telemetry=lambda: None,
        )
        if use_env:
            monkeypatch.setenv("TINKER_SUBPROCESS_SAMPLING", "1")
        with pytest.raises(ValueError, match="Subprocess sampling .* is not supported with workload_identity"):
            SamplingClient(
                holder,  # type: ignore[arg-type]
                sampling_session_id="s",
                subprocess_sampling=None if use_env else True,
            )

    def test_sampling_factory_rejects_subprocess_sampling_before_creating_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        created: list[Any] = []

        async def _create_sampling_session(**kwargs: Any) -> str:
            created.append(kwargs)
            return "s"

        holder = SimpleNamespace(
            _workload_identity_auth=WorkloadIdentityAuth(
                workload_identity=_make_wif(),
                token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            ),
            _create_sampling_session=_create_sampling_session,
        )
        monkeypatch.setenv("TINKER_SUBPROCESS_SAMPLING", "1")
        with pytest.raises(ValueError, match="not supported with workload_identity"):
            asyncio.run(
                SamplingClient._create_impl.__wrapped__(  # type: ignore[attr-defined]
                    holder,
                    model_path=None,
                    base_model="accounts/a/models/m",
                    sampling_session_id=None,
                    retry_config=None,
                )
            )
        assert created == []


class TestExistingApiKeyAuthUnchanged:
    def test_existing_positional_and_api_key_constructions_unchanged(self) -> None:
        trainer_mgr = TrainerJobManager("fw_static", "https://api.fireworks.ai")
        deploy_mgr = DeploymentManager("fw_static", "https://api.fireworks.ai")
        fw_client = FireworksClient("fw_static", "https://api.fireworks.ai")
        sampler = DeploymentSampler("https://api.fireworks.ai", "accounts/a/models/m", "fw_static")
        sampling_client = FiretitanSamplingClient.create(
            inference_url="https://api.fireworks.ai",
            model="accounts/a/models/m",
            api_key="fw_static",
        )
        try:
            assert trainer_mgr.api_key == "fw_static"
            assert trainer_mgr._workload_identity_auth is None
            assert deploy_mgr.api_key == "fw_static"
            assert deploy_mgr._workload_identity_auth is None
            assert fw_client.api_key == "fw_static"
            assert fw_client._workload_identity_auth is None
            assert sampler.api_key == "fw_static"
            assert sampler._workload_identity_auth is None
            assert sampling_client.deployment_sampler.api_key == "fw_static"
            assert sampling_client.deployment_sampler._workload_identity_auth is None
        finally:
            trainer_mgr.close()
            deploy_mgr.close()
            fw_client.close()
            sampler.close()
            sampling_client.close()


class TestReviewHardening:
    def test_rdma_publication_request_resolves_wif_hotload_headers(self) -> None:
        from types import SimpleNamespace

        from fireworks.training.sdk._rdma import _RdmaSamplerBackend

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _req: httpx.Response(200, json={"access_token": "fw_rdma_key", "expires_in": 3600})
                )
            ),
        )
        deploy_mgr = DeploymentManager(workload_identity=auth, base_url="https://api.fireworks.ai")
        deploy_mgr._account_id = "acct-rdma"
        try:
            sampler = SimpleNamespace(
                deploy_mgr=deploy_mgr,
                deployment_id="dep-1",
                base_model="accounts/acct-rdma/models/base",
                reset_prompt_cache="none",
                _deployment_model=lambda: "accounts/acct-rdma/deployments/dep-1",
            )
            pub = _RdmaSamplerBackend(sampler=sampler).publication_request()
            assert pub["hotload_headers"]["Authorization"] == "Bearer fw_rdma_key"
            assert pub["hotload_headers"]["X-Api-Key"] == "fw_rdma_key"
        finally:
            deploy_mgr.close()

    def test_prebuilt_async_auth_reused_across_event_loops(self) -> None:
        import asyncio

        sync_calls = 0

        def _sync_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal sync_calls
            sync_calls += 1
            return httpx.Response(200, json={"access_token": "fw_cross_loop", "expires_in": 3600})

        async_calls = 0

        async def _async_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal async_calls
            async_calls += 1
            return httpx.Response(200, json={"access_token": "fw_loop_a", "expires_in": 3600})

        sync_client = httpx.Client(transport=httpx.MockTransport(_sync_handler))
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(_async_handler))

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=sync_client,
            async_http_client=async_client,
        )
        try:
            # The first loop to use the auth owns its AsyncClient.
            assert asyncio.run(auth.get_token_async()) == "fw_loop_a"
            assert async_calls == 1
            auth.invalidate_if_current("fw_loop_a")
            # A fresh event loop B must fall back to sync to_thread instead of reusing
            # loop A's AsyncClient / anyio.Lock.
            token = asyncio.run(auth.get_token_async())
            assert token == "fw_cross_loop"
            assert sync_calls == 1
            assert async_calls == 1
        finally:
            sync_client.close()
            asyncio.run(async_client.aclose())

    def test_transient_exchange_error_is_retryable_in_auth_flow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import fireworks.training.sdk.errors as sdk_errors
        from fireworks.training.sdk.errors import request_with_retries

        monkeypatch.setattr(sdk_errors, "_backoff_delay", lambda attempt, *_a: 0.0 if attempt < 2 else None)

        exchange_attempts = 0

        def _exchange_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal exchange_attempts
            exchange_attempts += 1
            if exchange_attempts == 1:
                return httpx.Response(503, json={"error": "temporarily_unavailable"})
            return httpx.Response(200, json={"access_token": "fw_after_503", "expires_in": 3600})

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(_exchange_handler)),
            max_retries=0,
        )
        provider = WorkloadIdentityAuthProvider(auth)
        seen_keys: list[str] = []

        def _api_handler(req: httpx.Request) -> httpx.Response:
            seen_keys.append(req.headers.get("X-API-Key", ""))
            return httpx.Response(200, json={"ok": True})

        with httpx.Client(transport=httpx.MockTransport(_api_handler), auth=provider) as client:
            resp = request_with_retries(
                client.request,
                "GET",
                "https://api.fireworks.ai/v1/test",
                max_wait_time=5.0,
            )
            assert resp.status_code == 200
        assert exchange_attempts == 2
        assert seen_keys == ["fw_after_503"]

    def test_non_transient_exchange_error_not_wrapped_as_transport_error(self) -> None:
        from fireworks.lib.workload_identity import WorkloadIdentityError

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(
                transport=httpx.MockTransport(lambda _req: httpx.Response(403, json={"error": "access_denied"}))
            ),
            max_retries=0,
        )
        provider = WorkloadIdentityAuthProvider(auth)
        with httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
            auth=provider,
        ) as client:
            with pytest.raises(WorkloadIdentityError):
                client.get("https://api.fireworks.ai/v1/test")

    def test_401_storm_guard_prevents_repeated_reexchange_within_cooldown(self) -> None:
        exchange_calls = 0

        def _exchange_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal exchange_calls
            exchange_calls += 1
            return httpx.Response(200, json={"access_token": f"fw_key_{exchange_calls}", "expires_in": 3600})

        auth = WorkloadIdentityAuth(
            workload_identity=_make_wif(),
            token_exchange_url=DEFAULT_TOKEN_EXCHANGE_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(_exchange_handler)),
        )
        provider = WorkloadIdentityAuthProvider(auth)
        with httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(401, json={"error": "unauthorized"})),
            auth=provider,
        ) as client:
            r1 = client.get("https://api.fireworks.ai/v1/test")
            r2 = client.get("https://api.fireworks.ai/v1/test")
            assert r1.status_code == 401
            assert r2.status_code == 401
        # Initial exchange (1) + single 401 refresh (2); second request's 401 is rate-limited.
        assert exchange_calls == 2

    def test_firetitan_service_client_honors_tinker_base_url_for_exchange(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TINKER_BASE_URL", "https://dev.tinker.internal/training/v1/serverless")
        monkeypatch.delenv("FIREWORKS_BASE_URL", raising=False)
        client = FiretitanServiceClient(workload_identity=_make_wif(), _skip_session=True)
        try:
            assert client._workload_identity_auth is not None
            assert client._workload_identity_auth.token_exchange_url == "https://dev.tinker.internal/v1/oauth/token"
        finally:
            client.close()

    def test_deployment_sampler_does_not_derive_exchange_url_from_inference_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FIREWORKS_BASE_URL", raising=False)
        sampler = DeploymentSampler(
            inference_url="https://api.fireworks.ai/inference",
            model="accounts/a/models/m",
            workload_identity=_make_wif(),
        )
        try:
            assert sampler._workload_identity_auth is not None
            assert sampler._workload_identity_auth.token_exchange_url == DEFAULT_TRAINING_TOKEN_EXCHANGE_URL
        finally:
            sampler.close()

        sampler_custom = DeploymentSampler(
            inference_url="https://deployment-gateway.example.internal",
            model="accounts/a/models/m",
            workload_identity=_make_wif(),
        )
        try:
            assert sampler_custom._workload_identity_auth is not None
            assert sampler_custom._workload_identity_auth.token_exchange_url == DEFAULT_TRAINING_TOKEN_EXCHANGE_URL
        finally:
            sampler_custom.close()

    @pytest.mark.parametrize("legacy_store", [None, "legacy-nfs"])
    def test_sampling_client_pickle_state_tolerates_sampler_without_wif_attr(self, legacy_store: str | None) -> None:
        from types import SimpleNamespace

        stub_sampler = SimpleNamespace(
            base_url="https://api.fireworks.ai",
            model="accounts/a/models/m",
            additional_headers={},
            _request_context={},
            r3_store_id=legacy_store,
            _r3_binding_required=False,
            api_key="fw_stub",
            tokenizer=None,
        )
        sc = FiretitanSamplingClient.__new__(FiretitanSamplingClient)
        sc.deployment_sampler = stub_sampler  # type: ignore[assignment]
        state = sc._pickle_state()
        assert state.api_key == "fw_stub"
        assert state.r3_store_id == legacy_store and state.replay_recipient is None
        reducer, args = sc.__reduce__()
        assert callable(reducer)
        assert args[0].api_key == "fw_stub"
