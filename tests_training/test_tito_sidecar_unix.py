"""Local Unix listener regressions for the SDK's existing TITO HTTP adapter."""

from __future__ import annotations

import stat
import socket
import asyncio
from types import SimpleNamespace
from pathlib import Path

import pytest
import aiohttp
from aiohttp import web

from fireworks.training.sdk import TITOError, TITOSidecar, TITOFailureTraceConfig
from tests_training.test_tito import FakeSampler, FakeRenderer


def _sidecar(tmp_path: Path, *, bind_address: str = "127.0.0.1") -> TITOSidecar:
    return TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(),
        bind_address=bind_address,
        max_context_tokens=256,
        max_output_tokens=32,
        failure_trace_config=TITOFailureTraceConfig(root_dir=tmp_path / "traces"),
    )


def _socket_path(tmp_path):
    root = tmp_path / "unix"
    root.mkdir(mode=0o700)
    return root / "sdk.sock"


async def test_unix_uses_existing_scoped_handler_and_replay(tmp_path):
    path = _socket_path(tmp_path)
    sidecar = _sidecar(tmp_path)
    outcomes = []
    await sidecar._start_unix(
        path, forwarded_port=18765, on_chat_outcome=lambda trajectory, code: outcomes.append((trajectory, code))
    )
    try:
        assert sidecar.port == 0
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with pytest.raises(RuntimeError, match="already running"):
            await sidecar._start_unix(path, forwarded_port=18765)
        first = await sidecar.create_trajectory_async()
        sibling = await sidecar.create_trajectory_async()
        assert first.openai_base_url.startswith("http://127.0.0.1:18765/")
        headers = {"authorization": f"Bearer {first.api_key}", "idempotency-key": "turn-1"}
        body = {"model": "policy", "messages": [{"role": "user", "content": "q"}], "stream": True}
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path)) as client:
            async with client.get(first.openai_base_url + "/models", headers=headers) as models:
                assert models.status == 200
            url = first.openai_base_url + "/chat/completions"
            wrong_scope = {"authorization": f"Bearer {sibling.api_key}"}
            async with client.post(url, headers=wrong_scope, json=body) as response:
                assert response.status == 401
                await response.read()
            attempts = []
            for _ in range(2):
                async with client.post(url, headers=headers, json=body) as response:
                    assert response.status == 200
                    attempts.append(await response.read())
            assert attempts[0] == attempts[1]
            assert attempts[0].endswith(b"data: [DONE]\n\n")
            oversized = {**body, "messages": [{"role": "user", "content": "a" * 300}]}
            sibling_headers = {"authorization": f"Bearer {sibling.api_key}"}
            async with client.post(
                sibling.openai_base_url + "/chat/completions",
                json=oversized,
                headers=sibling_headers,
            ) as response:
                assert response.status == 400
                assert response.headers["x-fireworks-error-code"] == "tito_context_overflow"
                await response.read()
            async with client.post(
                sibling.openai_base_url + "/chat/completions",
                headers=headers,
                data=b"not JSON",
            ) as response:
                assert response.status == 401
                await response.read()
        assert outcomes == [
            (first.trajectory_id, None),
            (first.trajectory_id, None),
            (sibling.trajectory_id, "tito_context_overflow"),
        ]
        artifact = await sidecar.finish_trajectory(first.trajectory_id)
        assert sum(len(segment.turns) for segment in artifact.segments) == 1
        assert len(artifact.response_attempts) == 2
    finally:
        await sidecar.close()
    assert not path.exists()


async def test_unix_applies_protected_normalization_after_authentication(tmp_path):
    normalized = []
    outcomes = []

    class RejectingSidecar(TITOSidecar):
        def _normalize_chat_request(self, payload, *, wire_request_body):
            normalized.append(payload)
            raise TITOError("tito_fixture_request_rejected", 400, "unsupported field")

    sampler = FakeSampler()
    sidecar = RejectingSidecar.from_deployment_sampler(
        sampler, renderer=FakeRenderer(), max_context_tokens=256, max_output_tokens=32,
    )
    path = _socket_path(tmp_path)
    await sidecar._start_unix(
        path, forwarded_port=18765,
        on_chat_outcome=lambda trajectory, code: outcomes.append((trajectory, code)),
    )
    try:
        trajectory = await sidecar.create_trajectory_async()
        url = trajectory.openai_base_url + "/chat/completions"
        body = {"model": "policy", "messages": [{"role": "user", "content": "q"}]}
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path)) as client:
            async with client.post(url, json=body) as response:
                assert response.status == 401
            assert not normalized and not outcomes
            headers = {"authorization": f"Bearer {trajectory.api_key}"}
            async with client.post(url, headers=headers, json=body) as response:
                assert response.status == 400
                assert response.headers["x-fireworks-error-code"] == "tito_fixture_request_rejected"
        assert normalized == [body]
        assert not sampler.calls
        assert outcomes == [(trajectory.trajectory_id, "tito_fixture_request_rejected")]
    finally:
        await sidecar.close()


async def test_unix_start_preserves_existing_path_and_close_preserves_replacement(tmp_path):
    path = _socket_path(tmp_path)
    path.write_text("pre-existing")
    sidecar = _sidecar(tmp_path)
    with pytest.raises(FileExistsError):
        await sidecar._start_unix(path, forwarded_port=18765)
    assert path.read_text() == "pre-existing"
    path.unlink()

    await sidecar._start_unix(path, forwarded_port=18765)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
        try:
            path.unlink()
            replacement.bind(str(path))
            inode = path.stat().st_ino
        finally:
            await sidecar.close()
        assert path.is_socket()
        assert path.stat().st_ino == inode


async def test_unix_startup_failure_is_restartable(tmp_path):
    path = _socket_path(tmp_path)
    sidecar = _sidecar(tmp_path)
    with pytest.raises(OSError):
        await sidecar._start_unix(path.with_name("x" * 120), forwarded_port=18765)
    await sidecar._start_unix(path, forwarded_port=18765)
    await sidecar.close()
    assert not path.exists()


async def test_unix_setup_failure_after_bind_removes_its_socket(tmp_path, monkeypatch):
    path = _socket_path(tmp_path)
    sidecar = _sidecar(tmp_path)
    chmod = Path.chmod

    def fail_for_socket(target, *args, **kwargs):
        if target == path:
            raise PermissionError("fixture mode setup failure")
        return chmod(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "chmod", fail_for_socket)
        with pytest.raises(PermissionError, match="fixture mode setup failure"):
            await sidecar._start_unix(path, forwarded_port=18765)
    assert not path.exists()
    await sidecar._start_unix(path, forwarded_port=18765)
    await sidecar.close()
    assert not path.exists()


@pytest.mark.parametrize(("bind_address", "url_host"), [("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")])
async def test_public_start_resolves_the_bound_port_once(tmp_path, monkeypatch, bind_address, url_host):
    attempts = []

    class Site:
        def __init__(self, _runner, host, port):
            attempts.append((host, port))

        async def start(self):
            sock = SimpleNamespace(getsockname=lambda: (bind_address, 4567))
            self._server = SimpleNamespace(sockets=[sock])

    monkeypatch.setattr(web, "TCPSite", Site)
    sidecar = _sidecar(tmp_path, bind_address=bind_address)
    try:
        await sidecar.start()
        await sidecar.start()
        assert attempts == [(bind_address, 0)]
        endpoint = await sidecar.create_trajectory_async()
        assert endpoint.openai_base_url.startswith(f"http://{url_host}:4567/")
        assert sidecar.port == 4567
    finally:
        await sidecar.close()


@pytest.mark.parametrize("port", [0, 65536, True])
async def test_unix_refuses_invalid_forwarded_ports(tmp_path: Path, port: int) -> None:
    sidecar = _sidecar(tmp_path)
    with pytest.raises(ValueError, match="forwarded_port"):
        await sidecar._start_unix(_socket_path(tmp_path), forwarded_port=port)


async def test_unix_rejects_relative_paths_symlinks_and_open_directories(tmp_path: Path) -> None:
    sidecar = _sidecar(tmp_path)
    path = _socket_path(tmp_path)
    with pytest.raises(ValueError, match="absolute"):
        await sidecar._start_unix(Path("relative.sock"), forwarded_port=18765)
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(FileExistsError):
        await sidecar._start_unix(path, forwarded_port=18765)
    assert path.is_symlink()
    path.unlink()
    path.parent.chmod(0o755)
    with pytest.raises(ValueError, match="0700"):
        await sidecar._start_unix(path, forwarded_port=18765)
    assert not path.exists()



async def test_cancelled_unix_start_releases_bound_path(tmp_path, monkeypatch):
    sidecar = _sidecar(tmp_path)
    path = _socket_path(tmp_path)
    bound = asyncio.Event()

    async def suspended_start(_site):
        assert path.is_socket()
        bound.set()
        await asyncio.Future()

    with monkeypatch.context() as patch:
        patch.setattr(web.SockSite, "start", suspended_start)
        starting = asyncio.create_task(sidecar._start_unix(path, forwarded_port=18765))
        await asyncio.wait_for(bound.wait(), timeout=2)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting

    assert not path.exists()
    await sidecar._start_unix(path, forwarded_port=18765)
    await sidecar.close()
    assert not path.exists()
