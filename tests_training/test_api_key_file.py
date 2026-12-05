"""A long-lived client keeps working when its host renews the key in FIREWORKS_API_KEY_FILE."""

from __future__ import annotations

import json
import time
import base64
import asyncio
from pathlib import Path
from contextlib import nullcontext

import httpx
import pytest

from fireworks.training.sdk.types import AdamParams, OptimStepRequest
from fireworks.training.sdk.trainer import TrainerJobManager
from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient
from fireworks.training.sdk._core.lib._jwt_auth import JwtAuthProvider
from fireworks.training.sdk._core.lib._auth_token_provider import ApiKeyAuthProvider

pytestmark = pytest.mark.filterwarnings(
    "ignore:The .*construct.* method is deprecated:pydantic.warnings.PydanticDeprecatedSince20"
)


def _jwt(api_key: str) -> str:
    """A JWT minted for one API key, close enough to expiry that every call renews it."""
    claims = json.dumps({"sub": api_key, "exp": time.time() + 30}).encode()
    return f"eyJhbGciOiJub25lIn0.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.sig"


def _jwt_subject(token: str) -> str | None:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]
    except (IndexError, ValueError, KeyError):
        return None


class Server:
    """Accepts only the API key the host issued last, as Fireworks does once the old key expires."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.seen: list[tuple[str, str]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        credential = request.headers.get("X-API-Key", "")
        self.seen.append((request.url.path, credential))
        if request.url.path == "/api/v1/auth/token":
            if credential != self.key:
                return httpx.Response(401, json={"error": "invalid API key"})
            return httpx.Response(200, json={"jwt": _jwt(credential)})
        if credential != self.key and _jwt_subject(credential) != self.key:
            return httpx.Response(401, json={"error": "invalid credential"})
        if request.url.path == "/v1/accounts":
            return httpx.Response(200, json={"accounts": [{"name": "accounts/acme"}]})
        return httpx.Response(200, json={"request_id": "r-1", "model_id": "m-1"})

    def renew(self, key_file: Path, key: str) -> None:
        key_file.write_text(f"{key}\n")
        self.key = key


@pytest.fixture
def key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "api-key"
    path.write_text("fw_first\n")
    monkeypatch.setenv("FIREWORKS_API_KEY_FILE", str(path))
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_first")
    monkeypatch.delenv("FIREWORKS_CREDENTIAL_CMD", raising=False)
    return path


def _training_client(server: Server, auth: object) -> AsyncTrainingHTTPClient:
    return AsyncTrainingHTTPClient(
        base_url="https://trainer.test",
        http_client=httpx.AsyncClient(base_url="https://trainer.test", transport=httpx.MockTransport(server.handle)),
        max_retries=0,
        _auth=auth,  # type: ignore[arg-type]
    )


async def _optim_step(client: AsyncTrainingHTTPClient) -> None:
    await client.training.optim_step(request=OptimStepRequest(adam_params=AdamParams(), model_id="m-1"))


def test_api_key_auth_follows_renewal_on_the_same_client(key_file: Path) -> None:
    server = Server("fw_first")
    client = _training_client(server, ApiKeyAuthProvider("fw_first"))

    async def run() -> None:
        await _optim_step(client)
        server.renew(key_file, "fw_second")
        await _optim_step(client)

    asyncio.run(run())

    assert server.seen == [("/api/v1/optim_step", "fw_first"), ("/api/v1/optim_step", "fw_second")]


def test_a_key_left_in_fireworks_api_key_follows_renewal(key_file: Path) -> None:
    # The file renewed before the client was built; the caller still passes the key from start.
    key_file.write_text("fw_second\n")
    server = Server("fw_second")
    client = _training_client(server, ApiKeyAuthProvider())

    async def run() -> None:
        await _optim_step(client)
        server.renew(key_file, "fw_third")
        await _optim_step(client)

    asyncio.run(run())

    assert [credential for _, credential in server.seen] == ["fw_second", "fw_third"]


def test_jwt_renewal_exchanges_the_renewed_api_key(key_file: Path) -> None:
    server = Server("fw_first")
    exchange = _training_client(server, ApiKeyAuthProvider("fw_first"))
    client = _training_client(server, JwtAuthProvider(lambda: nullcontext(exchange)))

    async def run() -> None:
        await _optim_step(client)
        server.renew(key_file, "fw_second")
        await _optim_step(client)

    asyncio.run(run())

    exchanged = [credential for path, credential in server.seen if path == "/api/v1/auth/token"]
    trained = [_jwt_subject(credential) for path, credential in server.seen if path == "/api/v1/optim_step"]
    assert exchanged == ["fw_first", "fw_second"]
    assert trained == ["fw_first", "fw_second"]


def test_rest_client_follows_renewal_on_the_same_client(key_file: Path) -> None:
    server = Server("fw_first")
    manager = TrainerJobManager(api_key="fw_first", base_url="https://api.test")
    manager._sync_client = httpx.Client(transport=httpx.MockTransport(server.handle))

    assert manager._resolve_account_id() == "acme"
    server.renew(key_file, "fw_second")
    assert manager._resolve_account_id() == "acme"

    assert [credential for _, credential in server.seen] == ["fw_first", "fw_second"]


def test_a_key_the_file_never_held_stays_static(key_file: Path) -> None:
    server = Server("fw_other")
    client = _training_client(server, ApiKeyAuthProvider("fw_other"))
    key_file.write_text("fw_second\n")

    asyncio.run(_optim_step(client))

    assert server.seen == [("/api/v1/optim_step", "fw_other")]


def test_without_a_key_file_the_key_is_static(key_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREWORKS_API_KEY_FILE")
    server = Server("fw_first")
    client = _training_client(server, ApiKeyAuthProvider("fw_first"))
    key_file.write_text("fw_second\n")

    asyncio.run(_optim_step(client))

    assert server.seen == [("/api/v1/optim_step", "fw_first")]


def test_an_unreadable_file_keeps_the_last_key(key_file: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = Server("fw_first")
    client = _training_client(server, ApiKeyAuthProvider("fw_first"))

    async def run() -> None:
        server.renew(key_file, "fw_second")
        await _optim_step(client)
        key_file.unlink()
        await _optim_step(client)
        key_file.write_text("")
        await _optim_step(client)

    asyncio.run(run())

    assert [credential for _, credential in server.seen] == ["fw_second"] * 3
    assert "Cannot read FIREWORKS_API_KEY_FILE" in caplog.text
    assert "fw_first" not in caplog.text and "fw_second" not in caplog.text
