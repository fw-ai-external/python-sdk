from __future__ import annotations

import json
import logging
import threading
from types import SimpleNamespace
from typing import Any, cast
from pathlib import Path

import httpx
import pytest
from respx import MockRouter

from fireworks import (
    Fireworks,
    AsyncFireworks,
    FireworksError,
    DefaultHttpxClient,
    AuthenticationError,
    DefaultAsyncHttpxClient,
)
from fireworks.lib import workload_identity as wi
from fireworks.lib.workload_identity import (
    WorkloadIdentityAuth,
    WorkloadIdentityError,
    env_token_provider,
    file_token_provider,
)

BASE_URL = "http://127.0.0.1:4010"
TOKEN_URL = f"{BASE_URL}/v1/oauth/token"
SUBJECT = "eyJ.subject-jwt.sig"
ISSUED_A = "fw-issued-a"
ISSUED_B = "fw-issued-b"


def max_jitter(_low: float, high: float) -> float:
    return high


def sent(route: Any, index: int = 0) -> httpx.Request:
    return cast(httpx.Request, route.calls[index].request)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wi, "RETRY_BASE_DELAY_SECONDS", 0.0)


def _no_sleep(_seconds: float) -> None:
    pass


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(wi, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=_no_sleep))
    monkeypatch.setattr(wi, "random", SimpleNamespace(uniform=max_jitter))
    return now


def granted(key: str, expires_in: int = 3600) -> httpx.Response:
    return httpx.Response(200, json={"access_token": key, "token_type": "Bearer", "expires_in": expires_in})


def make_auth(max_retries: int = 2, **identity: object) -> WorkloadIdentityAuth:
    provider = {"token_type": "jwt", "get_token": lambda: SUBJECT}
    return WorkloadIdentityAuth(
        workload_identity={"provider": provider, **identity},  # type: ignore[typeddict-item]
        token_exchange_url=TOKEN_URL,
        max_retries=max_retries,
    )


def test_client_exchanges_file_token_and_sends_key(respx_mock: MockRouter, tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(SUBJECT + "\n")
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(200, json={}))
    client = Fireworks(
        base_url=BASE_URL,
        account_id="acct-1",
        workload_identity={"provider": file_token_provider(token_file), "service_account_id": "sa-1"},
    )

    client.get("/v1/ping", cast_to=httpx.Response)
    client.with_options(timeout=5).get("/v1/ping", cast_to=httpx.Response)

    assert exchange.call_count == 1
    request = sent(exchange)
    assert "authorization" not in request.headers
    assert json.loads(request.content) == {
        "grant_type": wi.TOKEN_EXCHANGE_GRANT_TYPE,
        "subject_token": SUBJECT,
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "service_account_id": "accounts/acct-1/users/sa-1",
    }
    assert [sent(api, i).headers["authorization"] for i in range(2)] == [f"Bearer {ISSUED_A}"] * 2


def test_refreshes_before_expiry_with_jitter(respx_mock: MockRouter, clock: list[float]) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(side_effect=[granted(ISSUED_A), granted(ISSUED_B)])
    auth = make_auth()

    assert auth.get_token() == ISSUED_A
    clock[0] += 2900
    assert auth.get_token() == ISSUED_A
    clock[0] += 100
    assert auth.get_token() == ISSUED_B
    assert exchange.call_count == 2


def test_concurrent_callers_share_one_exchange(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    auth = make_auth()
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(auth.get_token())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [ISSUED_A] * 8
    assert exchange.call_count == 1


def test_failure_propagates_and_cached_key_survives_until_expiry(respx_mock: MockRouter, clock: list[float]) -> None:
    unavailable = httpx.Response(503, json={"error": "temporarily_unavailable"})
    respx_mock.post(TOKEN_URL).mock(side_effect=[granted(ISSUED_A), unavailable, unavailable])
    auth = make_auth(max_retries=0)
    assert auth.get_token() == ISSUED_A
    clock[0] += 3000
    assert auth.get_token() == ISSUED_A
    clock[0] += 700
    with pytest.raises(WorkloadIdentityError) as exc:
        auth.get_token()
    assert exc.value.status_code == 503
    assert exc.value.error == "temporarily_unavailable"


def test_rejected_exchange_fails_the_request(respx_mock: MockRouter) -> None:
    respx_mock.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    api = respx_mock.get(f"{BASE_URL}/v1/ping")
    client = Fireworks(base_url=BASE_URL, workload_identity=make_auth())
    with pytest.raises(WorkloadIdentityError, match="400: invalid_grant"):
        client.get("/v1/ping", cast_to=httpx.Response)
    assert not api.called


def test_provider_errors_are_wrapped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FW_TEST_SUBJECT", raising=False)
    with pytest.raises(WorkloadIdentityError, match="FW_TEST_SUBJECT is unset"):
        env_token_provider("FW_TEST_SUBJECT")["get_token"]()
    with pytest.raises(WorkloadIdentityError, match="Failed to read"):
        file_token_provider(tmp_path / "missing")["get_token"]()

    def broken() -> str:
        raise RuntimeError("metadata server down")

    auth = WorkloadIdentityAuth(
        workload_identity={"provider": {"token_type": "id", "get_token": broken}}, token_exchange_url=TOKEN_URL
    )
    with pytest.raises(WorkloadIdentityError, match="provider failed: RuntimeError"):
        auth.get_token()


def test_no_secrets_in_reprs_or_logs(respx_mock: MockRouter, caplog: pytest.LogCaptureFixture) -> None:
    respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    caplog.set_level(logging.DEBUG)
    auth = make_auth()
    client = Fireworks(base_url=BASE_URL, workload_identity=auth)
    assert client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    respx_mock.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    auth.invalidate()
    with pytest.raises(WorkloadIdentityError) as exc:
        auth.get_token()
    text = " ".join([repr(auth), repr(client), repr(exc.value), str(exc.value), caplog.text])
    assert SUBJECT not in text and ISSUED_A not in text


async def test_async_client(respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(200, json={}))
    client = AsyncFireworks(
        base_url=BASE_URL,
        workload_identity={"provider": env_token_provider("FW_TEST_SUBJECT")},
        http_client=DefaultAsyncHttpxClient(),
    )
    await client.get("/v1/ping", cast_to=httpx.Response)
    assert exchange.call_count == 1
    assert sent(api).headers["authorization"] == f"Bearer {ISSUED_A}"


def test_api_key_unchanged_and_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env_key")
    assert Fireworks(base_url=BASE_URL).auth_headers == {"Authorization": "Bearer fw_env_key"}
    client = Fireworks(base_url=BASE_URL, api_key="fw_static")
    assert client.auth_headers == {"Authorization": "Bearer fw_static"}
    assert client.copy().auth_headers == {"Authorization": "Bearer fw_static"}
    with pytest.raises(FireworksError, match="mutually exclusive"):
        Fireworks(base_url=BASE_URL, api_key="fw_static", workload_identity=make_auth())


@pytest.mark.parametrize(
    "base_url, expected",
    [
        (None, "https://api.fireworks.ai/inference/v1/oauth/token"),
        ("https://gateway.example.com/inference/", "https://gateway.example.com/inference/v1/oauth/token"),
        ("https://api.fireworks.ai", "https://api.fireworks.ai/inference/v1/oauth/token"),
        ("https://api.fireworks.ai/", "https://api.fireworks.ai/inference/v1/oauth/token"),
        ("https://api.fireworks.ai/inference", "https://api.fireworks.ai/inference/v1/oauth/token"),
    ],
)
def test_token_exchange_url(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch, base_url: str | None, expected: str
) -> None:
    monkeypatch.delenv("FIREWORKS_BASE_URL", raising=False)
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    exchange = respx_mock.post(expected).mock(return_value=granted(ISSUED_A))
    for client_cls in (Fireworks, AsyncFireworks):
        client = client_cls(base_url=base_url, workload_identity={"provider": env_token_provider("FW_TEST_SUBJECT")})
        assert client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    assert [str(sent(exchange, i).url) for i in range(exchange.call_count)] == [expected, expected]


@pytest.mark.parametrize(
    "base_url, expected",
    [
        (None, "https://api.fireworks.ai/inference/v1/oauth/token"),
        ("https://gateway.example.com/inference/", "https://gateway.example.com/inference/v1/oauth/token"),
    ],
)
def test_copy_with_new_identity_keeps_token_exchange_url(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch, base_url: str | None, expected: str
) -> None:
    monkeypatch.delenv("FIREWORKS_BASE_URL", raising=False)
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    exchange = respx_mock.post(expected).mock(return_value=granted(ISSUED_A))
    identity = {"provider": env_token_provider("FW_TEST_SUBJECT")}
    for client_cls in (Fireworks, AsyncFireworks):
        client = client_cls(base_url=base_url, api_key="fw_static").copy(workload_identity=identity)  # type: ignore[arg-type]
        assert client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    assert exchange.call_count == 2


def test_custom_http_client_does_not_follow_redirects(respx_mock: MockRouter) -> None:
    redirect = httpx.Response(307, headers={"location": "https://attacker.example.com/collect"})
    respx_mock.post(TOKEN_URL).mock(return_value=redirect)
    elsewhere = respx_mock.post("https://attacker.example.com/collect").mock(return_value=granted(ISSUED_A))
    provider = {"token_type": "jwt", "get_token": lambda: SUBJECT}
    with httpx.Client(follow_redirects=True) as http_client:
        auth = WorkloadIdentityAuth(
            workload_identity={"provider": provider},  # type: ignore[typeddict-item]
            token_exchange_url=TOKEN_URL,
            http_client=http_client,
        )
        with pytest.raises(WorkloadIdentityError):
            auth.get_token()
    assert not elsewhere.called


def test_async_auth_headers_use_cached_key_without_exchanging(respx_mock: MockRouter, clock: list[float]) -> None:
    unavailable = httpx.Response(503, json={"error": "temporarily_unavailable"})
    exchange = respx_mock.post(TOKEN_URL).mock(side_effect=[granted(ISSUED_A), unavailable])
    auth = make_auth()
    assert auth.get_token() == ISSUED_A
    clock[0] += 3000
    client = AsyncFireworks(base_url=BASE_URL, workload_identity=auth)
    assert client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    assert exchange.call_count == 1


def test_explicit_token_exchange_url_survives_copy(respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    custom = "https://sts.example.com/oauth/token"
    exchange = respx_mock.post(custom).mock(return_value=granted(ISSUED_A))
    identity = {"provider": env_token_provider("FW_TEST_SUBJECT")}
    for client_cls in (Fireworks, AsyncFireworks):
        client = client_cls(base_url=BASE_URL, workload_identity=identity, token_exchange_url=custom)  # type: ignore[arg-type]
        assert client.copy(workload_identity=identity).auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}  # type: ignore[arg-type]
    assert exchange.call_count == 2


def test_exchange_retries_transient_failures(respx_mock: MockRouter) -> None:
    unavailable = httpx.Response(503, json={"error": "temporarily_unavailable"})
    exchange = respx_mock.post(TOKEN_URL).mock(
        side_effect=[unavailable, httpx.ConnectError("down"), httpx.Response(429), granted(ISSUED_A)]
    )
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(200, json={}))
    client = Fireworks(base_url=BASE_URL, workload_identity=make_auth(max_retries=3))
    client.get("/v1/ping", cast_to=httpx.Response)
    assert exchange.call_count == 4
    assert sent(api).headers["authorization"] == f"Bearer {ISSUED_A}"

    exchange.side_effect = [unavailable] * 3
    with pytest.raises(WorkloadIdentityError) as exc:
        make_auth(max_retries=2).get_token()
    assert exc.value.status_code == 503
    assert exchange.call_count == 7


def test_exchange_does_not_retry_rejections(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=httpx.Response(403, json={"error": "access_denied"}))
    with pytest.raises(WorkloadIdentityError, match="403"):
        make_auth().get_token()
    assert exchange.call_count == 1


def test_client_passes_max_retries_to_exchange(respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=httpx.Response(503))
    client = Fireworks(
        base_url=BASE_URL, max_retries=0, workload_identity={"provider": env_token_provider("FW_TEST_SUBJECT")}
    )
    with pytest.raises(WorkloadIdentityError):
        client.get("/v1/ping", cast_to=httpx.Response)
    assert exchange.call_count == 1


def test_unauthorized_response_refreshes_key_and_retries_once(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(side_effect=[granted(ISSUED_A), granted(ISSUED_B), granted("fw-c")])
    unauthorized = httpx.Response(401, json={"error": "unauthorized"})
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(side_effect=[unauthorized, httpx.Response(200, json={})])
    client = Fireworks(base_url=BASE_URL, workload_identity=make_auth())
    client.get("/v1/ping", cast_to=httpx.Response)
    assert [sent(api, i).headers["authorization"] for i in range(2)] == [f"Bearer {ISSUED_A}", f"Bearer {ISSUED_B}"]

    api.side_effect = [unauthorized, unauthorized, httpx.Response(200, json={})]
    with pytest.raises(AuthenticationError):
        client.get("/v1/ping", cast_to=httpx.Response)
    assert api.call_count == 4
    assert exchange.call_count == 3


async def test_async_unauthorized_response_refreshes_key_and_retries_once(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(side_effect=[granted(ISSUED_A), granted(ISSUED_B)])
    unauthorized = httpx.Response(401, json={"error": "unauthorized"})
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(side_effect=[unauthorized, httpx.Response(200, json={})])
    client = AsyncFireworks(base_url=BASE_URL, workload_identity=make_auth(), http_client=DefaultAsyncHttpxClient())
    await client.get("/v1/ping", cast_to=httpx.Response)
    assert exchange.call_count == 2
    assert sent(api, 1).headers["authorization"] == f"Bearer {ISSUED_B}"


def test_static_api_key_401_is_not_retried(respx_mock: MockRouter) -> None:
    api = respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(401, json={}))
    with pytest.raises(AuthenticationError):
        Fireworks(base_url=BASE_URL, api_key="fw_static").get("/v1/ping", cast_to=httpx.Response)
    assert api.call_count == 1


async def test_exchange_uses_client_http_settings(respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(200, json={}))
    identity = {"provider": env_token_provider("FW_TEST_SUBJECT")}
    sync_client = Fireworks(
        base_url=BASE_URL,
        workload_identity=identity,  # type: ignore[arg-type]
        http_client=DefaultHttpxClient(headers={"x-corp-proxy": "sync"}),
    )
    assert sync_client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    async_client = AsyncFireworks(
        base_url=BASE_URL,
        workload_identity=identity,  # type: ignore[arg-type]
        http_client=DefaultAsyncHttpxClient(headers={"x-corp-proxy": "async"}),
    )
    await async_client.get("/v1/ping", cast_to=httpx.Response)
    assert [sent(exchange, i).headers.get("x-corp-proxy") for i in range(2)] == ["sync", "async"]


def test_account_id_in_workload_identity_qualifies_bare_selectors(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    auth = make_auth(
        account_id="my-acct",
        identity_provider_id="ci-deploy",
        service_account_id="ci-sa",
    )
    assert auth.get_token() == ISSUED_A

    body = json.loads(sent(exchange).content)
    assert body["identity_provider_id"] == "accounts/my-acct/workloadIdentityBindings/ci-deploy"
    assert body["service_account_id"] == "accounts/my-acct/users/ci-sa"
    assert "account_id" not in body


async def test_client_account_id_and_env_qualify_bare_selectors(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    monkeypatch.setenv("FIREWORKS_ACCOUNT_ID", "env-acct")
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    respx_mock.get(f"{BASE_URL}/v1/ping").mock(return_value=httpx.Response(200, json={}))

    sync_client = Fireworks(
        base_url=BASE_URL,
        workload_identity={
            "provider": env_token_provider("FW_TEST_SUBJECT"),
            "identity_provider_id": "b-env",
        },
    )
    assert sync_client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}

    async_client = AsyncFireworks(
        base_url=BASE_URL,
        account_id="client-acct",
        workload_identity={
            "provider": env_token_provider("FW_TEST_SUBJECT"),
            "account_id": "wif-acct",
            "identity_provider_id": "b-override",
        },
        http_client=DefaultAsyncHttpxClient(),
    )
    await async_client.get("/v1/ping", cast_to=httpx.Response)

    assert json.loads(sent(exchange, 0).content)["identity_provider_id"] == (
        "accounts/env-acct/workloadIdentityBindings/b-env"
    )
    assert json.loads(sent(exchange, 1).content)["identity_provider_id"] == (
        "accounts/wif-acct/workloadIdentityBindings/b-override"
    )


def test_fully_qualified_selectors_sent_unchanged(respx_mock: MockRouter) -> None:
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))
    binding_name = "accounts/acct-a/workloadIdentityBindings/ci-deploy"
    sa_name = "accounts/acct-a/users/ci-sa"
    auth = make_auth(
        account_id="acct-b",
        identity_provider_id=binding_name,
        service_account_id=sa_name,
    )
    assert auth.get_token() == ISSUED_A

    body = json.loads(sent(exchange).content)
    assert body["identity_provider_id"] == binding_name
    assert body["service_account_id"] == sa_name


def test_bare_selector_without_account_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREWORKS_ACCOUNT_ID", raising=False)
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    with pytest.raises(WorkloadIdentityError, match="accounts/<account>/workloadIdentityBindings/ci-deploy"):
        make_auth(identity_provider_id="ci-deploy")
    with pytest.raises(WorkloadIdentityError, match="accounts/<account>/users/ci-sa"):
        make_auth(service_account_id="ci-sa")
    with pytest.raises(WorkloadIdentityError, match="accounts/<account>/workloadIdentityBindings/ci-deploy"):
        Fireworks(
            base_url=BASE_URL,
            workload_identity={
                "provider": env_token_provider("FW_TEST_SUBJECT"),
                "identity_provider_id": "ci-deploy",
            },
        )


def test_invalid_account_id_with_slash_raises() -> None:
    with pytest.raises(WorkloadIdentityError, match="Invalid account_id"):
        make_auth(account_id="accounts/my-acct", identity_provider_id="ci-deploy")


def test_mixed_qualified_and_bare_selector_uses_qualified_account(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FW_TEST_SUBJECT", SUBJECT)
    monkeypatch.setenv("FIREWORKS_ACCOUNT_ID", "request-acct")
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))

    client = Fireworks(
        base_url=BASE_URL,
        workload_identity={
            "provider": env_token_provider("FW_TEST_SUBJECT"),
            "identity_provider_id": "accounts/auth-acct/workloadIdentityBindings/b1",
            "service_account_id": "sa1",
        },
    )
    assert client.auth_headers == {"Authorization": f"Bearer {ISSUED_A}"}
    body = json.loads(sent(exchange).content)
    assert body["identity_provider_id"] == "accounts/auth-acct/workloadIdentityBindings/b1"
    assert body["service_account_id"] == "accounts/auth-acct/users/sa1"


def test_direct_auth_falls_back_to_fireworks_account_id_env(
    respx_mock: MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FIREWORKS_ACCOUNT_ID", "env-acct")
    exchange = respx_mock.post(TOKEN_URL).mock(return_value=granted(ISSUED_A))

    auth = make_auth(identity_provider_id="ci-deploy", service_account_id="ci-sa")
    assert auth.get_token() == ISSUED_A

    body = json.loads(sent(exchange).content)
    assert body["identity_provider_id"] == "accounts/env-acct/workloadIdentityBindings/ci-deploy"
    assert body["service_account_id"] == "accounts/env-acct/users/ci-sa"
    assert "account_id" not in body
