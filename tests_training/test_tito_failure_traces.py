"""Synthetic CPU/loopback regressions; no customer replay or live generation."""

from __future__ import annotations

import json
import stat
import base64
import asyncio
from typing import Any
from pathlib import Path
from dataclasses import replace

import httpx
import pytest

from fireworks.training.sdk import (
    TITOError,
    TITOSidecar,
    TITOParseError,
    TITOChatRequest,
    TITOParsedAssistant,
    TITOFailureTraceConfig,
)
from tests_training.test_tito import FakeSampler, FakeRenderer
from fireworks.training.sdk.tito import _failure_trace
from fireworks.training.sdk.sampling import _CompletionBody, _sampling_response_evidence
from fireworks.training.sdk.tito._engine import _TrajectoryCore
from fireworks.training.sdk.tito._failure_trace import _FailureTraceRecorder


def _config(path: Path, **overrides) -> TITOFailureTraceConfig:
    return TITOFailureTraceConfig(root_dir=path.resolve(), min_free_bytes=0, **overrides)


async def test_sidecar_dump_shares_runtime_store_and_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setattr(_failure_trace, "_default_recorder", _FailureTraceRecorder(_config(global_root)))
    root = tmp_path / "sidecar"
    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(fail_parse=True),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(root, max_failed_traces=1),
    )
    await sidecar.start()
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            endpoint = await sidecar.create_trajectory_async()
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "q"}]},
            )
            runtime_path = Path(response.json()["error"]["trace_path"])
            artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
            dumped = sidecar.dump_failure_trace(artifact, ValueError("invalid reward"), code="reward_invalid")
            assert dumped is not None
            adapter_path = Path(dumped)
            assert adapter_path.is_relative_to(root)
            assert stat.S_IMODE(adapter_path.stat().st_mode) == 0o600
            payload = json.loads(adapter_path.read_text().splitlines()[-1])["payload"]
            assert base64.b64decode(payload["artifact_base64"]) == artifact.pack()
            assert not runtime_path.exists()
            endpoint = await sidecar.create_trajectory_async()
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "next"}]},
            )
            retained = Path(response.json()["error"]["trace_path"])
            assert retained.is_file()
            assert not adapter_path.exists()
    finally:
        await sidecar.close()
    assert retained.is_file()
    assert not global_root.exists()


@pytest.mark.parametrize("policy", ["disabled", "unwritable", "symlink", "oversized"])
async def test_sidecar_dump_never_falls_back_to_global_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setattr(_failure_trace, "_default_recorder", _FailureTraceRecorder(_config(global_root)))
    root = tmp_path / "sidecar"
    if policy == "unwritable":
        root.write_text("not a directory")
    elif policy == "symlink":
        target = tmp_path / "outside"
        target.mkdir(mode=0o700)
        root.symlink_to(target, target_is_directory=True)
    config = TITOFailureTraceConfig(
        root_dir=root.absolute(),
        enabled=policy != "disabled",
        min_free_bytes=0,
        max_trajectory_bytes=1 if policy == "oversized" else 32 * 1024 * 1024,
    )
    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=config,
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
        assert sidecar.dump_failure_trace(artifact, ValueError("invalid reward"), code="reward_invalid") is None
    finally:
        await sidecar.close()
    assert not global_root.exists()
    assert not list(tmp_path.rglob("*.jsonl"))


@pytest.mark.parametrize("source_kind", ["regular", "symlink", "outside"])
def test_sidecar_dump_collected_trace_uses_configured_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_kind: str,
) -> None:
    global_root = tmp_path / "global"
    monkeypatch.setattr(_failure_trace, "_default_recorder", _FailureTraceRecorder(_config(global_root)))
    source = tmp_path / "collected.jsonl"
    source.write_text('{"event":"call_terminal"}\n')
    trusted_root = tmp_path
    if source_kind == "symlink":
        link = tmp_path / "linked.jsonl"
        link.symlink_to(source)
        source = link
    elif source_kind == "outside":
        trusted_root = tmp_path / "trial"
        trusted_root.mkdir()
    root = tmp_path / "sidecar"
    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(root),
    )
    retained = sidecar.dump_failure_trace(
        None,
        ValueError("finalization failed"),
        code="artifact_invalid",
        source_trace=source,
        source_trace_root=trusted_root,
    )
    if source_kind == "regular":
        assert retained is not None
        assert Path(retained).is_relative_to(root)
        assert Path(retained).read_bytes() == source.read_bytes()
    else:
        assert retained is None
        assert not list(root.rglob("*.jsonl"))
    assert not global_root.exists()


@pytest.mark.parametrize("stream", [False, True])
async def test_failed_parse_retains_raw_trajectory_and_next_trajectory_succeeds(tmp_path, stream, caplog):
    renderer = FakeRenderer()
    sampler = FakeSampler()
    sidecar = TITOSidecar.from_deployment_sampler(
        sampler,
        renderer=renderer,
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        headers = {"authorization": "Bearer " + endpoint.api_key}
        url = endpoint.openai_base_url + "/chat/completions"
        async with httpx.AsyncClient(trust_env=False) as client:
            messages = [{"role": "user", "content": "q"}]
            first = await client.post(url, headers=headers, json={"messages": messages})
            assert first.status_code == 200
            assert list(tmp_path.rglob("pending/*.jsonl"))
            renderer.fail_parse = True
            messages.extend([first.json()["choices"][0]["message"], {"role": "user", "content": "next"}])
            failed = await client.post(url, headers=headers, json={"messages": messages, "stream": stream})
            if stream:
                assert failed.status_code == 200  # Headers were already committed.
                event = next(line[6:] for line in failed.text.splitlines() if line.startswith("data: {"))
                error = json.loads(event)["error"]
                assert "event: error" in failed.text
            else:
                assert failed.status_code == 422
                assert failed.headers["x-should-retry"] == "false"
                error = failed.json()["error"]
            assert error["code"] == "tito_sdk_parse_error"
            assert error["origin"] == "sdk_parser"
            assert error["discard_trajectory"] is True
            assert error["should_retry"] is False
            trace_path = Path(error["trace_path"])
            events = [json.loads(line) for line in trace_path.read_text().splitlines()]
            assert events[0]["event"] == "trajectory_open"
            terminal = events[-1]
            assert terminal["payload"]["wire_request"]["messages"] == messages
            assert terminal["arrays"]["completion_0_full_tokens"][-2:] == [197, 3]
            assert "TITOParseError: parser failed" in "".join(terminal["payload"]["error"]["exception_chain"])
            assert any(item["event"] == "commit" for item in events)  # Earlier successful turn retained.
            assert stat.S_IMODE(trace_path.stat().st_mode) == 0o600
            assert str(trace_path) in caplog.text
            assert endpoint.api_key not in trace_path.read_text()
            count = len(sampler.calls)
            retried = await client.post(url, headers=headers, json={"messages": messages})
            assert retried.status_code == 422
            assert len(sampler.calls) == count

            artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
            assert artifact.status == "failed"
            assert artifact.metadata["tito_failure"]["trace_path"] == str(trace_path)
            assert trace_path.is_file()

            renderer.fail_parse = False
            next_endpoint = await sidecar.create_trajectory_async()
            success = await client.post(
                next_endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + next_endpoint.api_key},
                json={"messages": [{"role": "user", "content": "healthy"}]},
            )
            assert success.status_code == 200
            await sidecar.finish_trajectory(next_endpoint.trajectory_id)
            assert not list(tmp_path.rglob("pending/*.jsonl"))
    finally:
        await sidecar.close()


@pytest.mark.parametrize(
    ("reason", "finish_reason", "stream", "closed", "retained"),
    [
        ("tool_unknown_name", "stop", False, None, True),
        ("tool_missing_name", "tool_calls", True, None, True),
        ("tool_invalid_json", "stop", False, None, True),
        ("tool_invalid_json", "stop", False, False, False),
        ("tool_invalid_json", "length", False, None, False),
        ("tool_invalid_argument", "stop", False, True, True),
        ("tool_invalid_argument", "stop", False, None, False),
        ("tool_arguments_invalid_json", "stop", False, False, False),
        ("tool_invalid_argument", "tool_calls", True, True, True),
        ("tool_invalid_argument", "length", False, True, False),
        ("tool_unparsed_content", "tool_calls", False, False, False),
        ("tool_unknown_name", "length", False, False, False),
        ("unclean_parse", "stop", False, False, False),
    ],
)
async def test_malformed_tool_keeps_exact_turn_without_emitting_it(
    tmp_path, monkeypatch, reason, finish_reason, stream, closed, retained
) -> None:
    renderer = FakeRenderer()
    sampler = FakeSampler(outputs=[[197, 3], [201, 202, 3]], finishes=["stop", finish_reason])
    sidecar = TITOSidecar.from_deployment_sampler(
        sampler,
        renderer=renderer,
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )

    def reject_tool_call(*_args):
        error = TITOParseError("bad tool call", reason_code=reason)
        if closed is not None:
            error.closed_tool_action = closed
        raise error

    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        headers = {"authorization": "Bearer " + endpoint.api_key}
        url = endpoint.openai_base_url + "/chat/completions"
        async with httpx.AsyncClient(trust_env=False) as client:
            messages = [{"role": "user", "content": "q"}]
            first = await client.post(url, headers=headers, json={"messages": messages})
            assert first.status_code == 200
            messages.extend([first.json()["choices"][0]["message"], {"role": "user", "content": "next"}])
            monkeypatch.setattr(renderer, "parse_assistant", reject_tool_call)
            failed = await client.post(url, headers=headers, json={"messages": messages, "stream": stream})
            if stream:
                assert failed.status_code == 200
                assert "event: error" in failed.text
                first_data = next(line[6:] for line in failed.text.splitlines() if line.startswith("data: {"))
                error = json.loads(first_data)["error"]
            else:
                assert failed.status_code == 422
                error = failed.json()["error"]
            assert error["code"] == "tito_sdk_parse_error"
            assert error["discard_trajectory"] is True

        artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
        assert artifact.status == "failed"
        assert len(artifact.response_attempts) == 1
        artifact = type(artifact).unpack(artifact.pack())
        malformed = artifact.malformed_tool_call
        turns = [turn for segment in artifact.segments for turn in segment.turns]
        if retained:
            assert malformed is not None
            assert malformed.reason_code == reason
            assert turns[-1].turn_id == malformed.turn_id
            assert turns[-1].exact_prompt_ids == sampler.calls[-1]["prompt"]
            assert turns[-1].exact_completion_ids == (201, 202, 3)
            assert turns[-1].sampling_logprobs == (-0.2, -0.2, -0.2)
            assert "tool_calls" not in turns[-1].assistant.message
        else:
            assert malformed is None
            assert len(turns) == 1
    finally:
        await sidecar.close()


async def test_malformed_tool_reward_excludes_a_concurrent_auxiliary_failure(monkeypatch) -> None:
    class Renderer(FakeRenderer):
        def parse_assistant(self, request: TITOChatRequest, *_args: Any) -> TITOParsedAssistant:
            if request.messages[0]["content"] == "aux":
                raise RuntimeError("auxiliary parser failed")
            raise TITOParseError("bad function name", reason_code="tool_unknown_name")

    sampler = FakeSampler()
    core = _TrajectoryCore(
        sampler,
        Renderer(),
        max_context_tokens=100,
        max_output_tokens=10,
        call_classifier=lambda request: "auxiliary" if request.messages[0]["content"] == "aux" else "policy",
    )
    trajectory_id = core.create_trajectory()
    aux_started = asyncio.Event()
    finish_aux = asyncio.Event()
    finish_policy_terminal = asyncio.Event()
    sample = sampler.sample_with_prompt_tokens_result
    record = core._record_async

    async def gated_sample(tokens: list[int], **kwargs: Any) -> Any:
        if tokens == [1, 10, *FakeRenderer._text("aux"), 11, 2]:
            aux_started.set()
            await finish_aux.wait()
        return await sample(tokens, **kwargs)

    async def gated_record(state: Any, event: str, payload: Any, arrays: Any = None) -> Any:
        if event == "call_terminal":
            finish_aux.set()
            await finish_policy_terminal.wait()
        return await record(state, event, payload, arrays)

    monkeypatch.setattr(sampler, "sample_with_prompt_tokens_result", gated_sample)
    monkeypatch.setattr(core, "_record_async", gated_record)

    async def rejected_call(content: str) -> str:
        request = TITOChatRequest(messages=({"role": "user", "content": content},))
        with pytest.raises(TITOError) as failure:
            await core.complete(trajectory_id, request)
        return failure.value.code

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        aux = tasks.create_task(rejected_call("aux"))
        await aux_started.wait()
        policy = tasks.create_task(rejected_call("policy"))
        assert await aux == "tito_sdk_parser_internal_error"
        finish_policy_terminal.set()
        assert await policy == "tito_sdk_parse_error"

    artifact = core.finish(trajectory_id)
    assert artifact.status == "failed"
    assert artifact.malformed_tool_call is None
    assert type(artifact).unpack(artifact.pack()).malformed_tool_call is None


@pytest.mark.parametrize(
    "kind,code,origin,status",
    [
        ("parser_bug", "tito_sdk_parser_internal_error", "sdk_parser", 422),
        ("server", "tito_server_http_error", "server", 503),
        ("transport", "tito_transport_error", "transport", 504),
        ("decoding", "tito_transport_error", "transport", 502),
    ],
)
async def test_error_origin_is_preserved(tmp_path, kind, code, origin, status):
    class Renderer(FakeRenderer):
        def parse_assistant(self, *args):
            if kind == "parser_bug":
                raise TypeError("synthetic implementation bug")
            return super().parse_assistant(*args)

    class Sampler(FakeSampler):
        async def sample_with_prompt_tokens_result(self, *args, **kwargs):
            if kind == "server":
                response = httpx.Response(
                    503,
                    request=httpx.Request("POST", "https://example.invalid"),
                    headers={"x-request-id": "upstream-123"},
                )
                raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)
            if kind == "transport":
                raise httpx.ReadTimeout("synthetic timeout")
            if kind == "decoding":
                raise httpx.DecodingError("synthetic corrupt compressed HTTP body")
            return await super().sample_with_prompt_tokens_result(*args, **kwargs)

    sidecar = TITOSidecar.from_deployment_sampler(
        Sampler(),
        renderer=Renderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "q"}]},
            )
        assert response.status_code == status
        error = response.json()["error"]
        assert error["code"] == code
        assert error["origin"] == origin
        assert error["discard_trajectory"] is (kind == "parser_bug")
        assert Path(error["trace_path"]).is_file()
        if kind == "server":
            assert error["upstream_request_id"] == "upstream-123"
    finally:
        await sidecar.close()


async def test_unwritable_trace_storage_never_replaces_the_parse_failure(tmp_path):
    root = tmp_path / "file"
    root.write_text("cannot create a directory here")
    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(fail_parse=True),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(root),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "q"}]},
            )
        error = response.json()["error"]
        assert error["code"] == "tito_sdk_parse_error"
        assert error["trace_storage_error"]
        assert not error.get("trace_path")
        assert (await sidecar.finish_trajectory(endpoint.trajectory_id)).status == "failed"
    finally:
        await sidecar.close()


def test_default_retention_keeps_five_thousand_failed_traces(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert config.max_failed_traces == 5_000
    assert config.max_local_bytes >= (config.max_failed_traces + config.max_active_traces) * config.max_trajectory_bytes
    recorder = _FailureTraceRecorder(config)
    paths = []
    for index in range(config.max_failed_traces + 1):
        key = str(index)
        recorder.record("call_terminal", key, {"error": "parse failed"})
        paths.append(Path(recorder.evidence(key)["trace_path"]))
        recorder.close_trajectory(key, "failed")
    assert not paths[0].exists()
    assert all(path.is_file() for path in paths[1:])
    assert len(list(tmp_path.glob("writer-*/failed/*.jsonl"))) == 5_000


def test_default_retention_preserves_history_beyond_old_byte_limit(tmp_path: Path) -> None:
    recorder = _FailureTraceRecorder(_config(tmp_path))
    # Two complete events cross the old 32 MiB trajectory limit.
    recorder.record("prepare", "long", {"content": "x" * (17 * 1024 * 1024)})
    recorder.record("call_terminal", "long", {"content": "y" * (17 * 1024 * 1024), "error": "parse failed"})
    evidence = recorder.evidence("long")
    assert evidence["trace_storage_error"] is None
    assert evidence["trace_history_truncated"] is False
    with Path(evidence["trace_path"]).open() as stream:
        assert [json.loads(line)["event"] for line in stream] == ["prepare", "call_terminal"]


def test_trace_retention_is_bounded_and_explicit_about_missing_history(tmp_path):
    recorder = _FailureTraceRecorder(
        _config(tmp_path, max_local_bytes=6000, max_trajectory_bytes=2000, max_failed_traces=1)
    )
    recorder.record("trajectory_open", "../outside", {"authorization": "secret"})
    for _ in range(4):
        recorder.record("prepare", "../outside", {"content": "x" * 500})
    recorder.record("call_terminal", "../outside", {"error": "first failure"})
    first = Path(recorder.evidence("../outside")["trace_path"])
    assert recorder.evidence("../outside")["trace_history_truncated"] is True
    assert first.is_relative_to(tmp_path)
    recorder.record("call_terminal", "second", {"error": "second failure"})
    second = Path(recorder.evidence("second")["trace_path"])
    assert not first.exists()
    assert second.is_file()
    assert sum(path.stat().st_size for path in tmp_path.rglob("*.jsonl")) <= 6000


def test_later_bookkeeping_cannot_erase_retained_failure(tmp_path):
    recorder = _FailureTraceRecorder(_config(tmp_path, max_local_bytes=2000, max_trajectory_bytes=1000))
    recorder.record("call_terminal", "failed", {"error": "preserve this failure", "raw": [123, 456]})
    path = Path(recorder.evidence("failed")["trace_path"])
    original = path.read_bytes()
    for _ in range(10):
        recorder.record("prepare", "failed", {"prompt": "x" * 500})
    recorder.close_trajectory("failed", "completed")
    assert path.read_bytes() == original


def test_abandoned_clean_trace_does_not_evict_a_failure(tmp_path):
    recorder = _FailureTraceRecorder(_config(tmp_path, max_failed_traces=1))
    recorder.record("call_terminal", "failed", {"error": "retain"})
    path = Path(recorder.evidence("failed")["trace_path"])
    recorder.record("trajectory_open", "abandoned", {"prompt": "ordinary cancellation"})
    recorder.close_trajectory("abandoned", "abandoned")
    assert path.is_file()
    assert not list(tmp_path.rglob("pending/*.jsonl"))


def test_rejected_call_does_not_evict_a_diagnosed_failure(tmp_path):
    recorder = _FailureTraceRecorder(_config(tmp_path, max_failed_traces=1))
    recorder.record("call_terminal", "failed", {"error": "retain"})
    retained = Path(recorder.evidence("failed")["trace_path"])
    recorder.record("call_terminal", "rejected", {"outcome": "rejected", "error_code": "tito_context_overflow"})
    recorder.close_trajectory("rejected", "completed")
    assert retained.is_file()
    assert not list(tmp_path.rglob("pending/*.jsonl"))


@pytest.mark.parametrize("kind", ["symlink", "permissions", "owner"])
def test_unsafe_trace_root_is_rejected_without_writing(tmp_path, monkeypatch, kind):
    import os

    root = tmp_path / "root"
    if kind == "symlink":
        target = tmp_path / "outside"
        target.mkdir(mode=0o700)
        root.symlink_to(target, target_is_directory=True)
    else:
        root.mkdir(mode=0o700)
        if kind == "permissions":
            root.chmod(0o755)
        else:
            monkeypatch.setattr(os, "geteuid", lambda: root.stat().st_uid + 1)
    recorder = _FailureTraceRecorder(TITOFailureTraceConfig(root_dir=root.absolute(), min_free_bytes=0))
    recorder.record("trajectory_open", "unsafe", {})
    assert recorder.evidence("unsafe")["trace_storage_error"]
    assert not list(root.iterdir())


@pytest.mark.parametrize("stream,prepared", [(False, False), (True, False), (True, True)])
async def test_sidecar_boundary_failure_discards_an_existing_prefix(tmp_path, stream, prepared):
    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            url = endpoint.openai_base_url + "/chat/completions"
            headers = {"authorization": "Bearer " + endpoint.api_key}
            messages = [{"role": "user", "content": "healthy prefix"}]
            first = await client.post(url, headers=headers, json={"messages": messages})
            assert first.status_code == 200

            async def broken_complete(*args, prepared_event=None, **kwargs):
                if prepared and prepared_event is not None:
                    prepared_event.set()
                raise RuntimeError("sidecar boundary regression")

            sidecar._engines[endpoint.trajectory_id].complete = broken_complete
            messages.extend([first.json()["choices"][0]["message"], {"role": "user", "content": "next"}])
            response = await client.post(url, headers=headers, json={"messages": messages, "stream": stream})
            if stream and prepared:
                assert response.status_code == 200
                payload = next(line[6:] for line in response.text.splitlines() if line.startswith("data: {"))
                error = json.loads(payload)["error"]
            else:
                assert response.status_code == 500
                error = response.json()["error"]
            assert error["code"] == "tito_sdk_internal_error"
            assert error["discard_trajectory"] is True
            artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
            assert artifact.status == "failed"
            assert sum(len(segment.turns) for segment in artifact.segments) == 1
            assert artifact.metadata["tito_failure"]["code"] == error["code"]
            assert "sidecar boundary regression" in Path(error["trace_path"]).read_text()
    finally:
        await sidecar.close()


def test_capture_can_be_disabled_without_creating_files(tmp_path):
    recorder = _FailureTraceRecorder(_config(tmp_path, enabled=False))
    recorder.record("trajectory_open", "disabled", {})
    assert not list(tmp_path.iterdir())
    assert "disabled" in recorder.evidence("disabled")["trace_storage_error"]


def test_only_old_dead_same_host_writers_are_reclaimed(tmp_path, monkeypatch):
    import os
    import time
    import socket

    if os.name != "posix":
        pytest.skip("orphan sweep uses POSIX process liveness")
    for name, pid, hostname, age in [
        ("dead", 99999999, socket.gethostname(), 100),
        ("live", os.getpid(), socket.gethostname(), 100),
        ("fresh", 99999999, socket.gethostname(), 0),
        ("foreign", 99999999, "another-host", 100),
    ]:
        directory = tmp_path / f"writer-{name}"
        directory.mkdir()
        (directory / "owner.json").write_text(
            json.dumps({"pid": pid, "hostname": hostname, "created": time.time() - age})
        )
    (tmp_path / "writer-unmarked").mkdir()
    real_kill = os.kill

    def check_pid(pid, signal):
        if pid == 99999999:
            raise ProcessLookupError
        return real_kill(pid, signal)

    monkeypatch.setattr(os, "kill", check_pid)
    recorder = _FailureTraceRecorder(_config(tmp_path, stale_writer_age_seconds=10))
    recorder.record("trajectory_open", "new", {})
    assert not (tmp_path / "writer-dead").exists()
    assert all((tmp_path / f"writer-{name}").exists() for name in ("live", "fresh", "foreign", "unmarked"))


def test_failure_trace_preserves_packed_bytes_and_redacts_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Artifact:
        trajectory_id = "packed-trace"

        def pack(self) -> bytes:
            return b"already packed binary\x00\xff"

    recorder = _FailureTraceRecorder(_config(tmp_path / "retained"))
    monkeypatch.setattr(_failure_trace, "_default_recorder", recorder)
    sanitizer = _failure_trace.TITOLocalDebugSink.sanitize
    packed_text = base64.b64encode(Artifact().pack()).decode("ascii")

    def sanitize(value, **kwargs):
        assert value != packed_text
        return sanitizer(value, **kwargs)

    monkeypatch.setattr(_failure_trace.TITOLocalDebugSink, "sanitize", staticmethod(sanitize))
    path = _failure_trace.dump_tito_failure_trace(
        Artifact(), ValueError("token=synthetic-placeholder"), code="tito_cookbook_parse_error"
    )
    assert path is not None
    payload = json.loads(Path(path).read_text().splitlines()[-1])["payload"]
    assert "synthetic-placeholder" not in "".join(payload["exception_chain"])
    assert "<redacted>" in "".join(payload["exception_chain"])
    assert base64.b64decode(payload["artifact_base64"]) == Artifact().pack()


@pytest.mark.parametrize("pack_fails", [False, True])
def test_collected_trace_survives_oversized_or_invalid_artifact(tmp_path, monkeypatch, pack_fails):
    from fireworks.training.sdk.tito import _failure_trace

    class Artifact:
        trajectory_id = "large-harbor-artifact"

        def pack(self):
            if pack_fails:
                raise ValueError("synthetic invalid artifact")
            return b"x" * 3000

    recorder = _FailureTraceRecorder(_config(tmp_path / "retained", max_local_bytes=4000, max_trajectory_bytes=2000))
    monkeypatch.setattr(_failure_trace, "_default_recorder", recorder)
    source = tmp_path / "collected.jsonl"
    body = json.dumps({"event": "call_terminal", "payload": {"error": "raw failure", "tokens": [123]}}) + "\n"
    source.write_text(body)
    path = _failure_trace.dump_tito_failure_trace(
        Artifact(), ValueError("parse"), code="tito_sdk_parse_error", source_trace=source
    )
    source.unlink()
    assert path is not None
    assert Path(path).read_text() == body
    assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
    assert sum(p.stat().st_size for p in (tmp_path / "retained").rglob("*.jsonl")) <= 4000


def test_http_decoding_failure_is_not_relabelled_as_sdk_parsing() -> None:
    error = httpx.DecodingError("corrupt compressed HTTP body")
    response = httpx.Response(200)
    with pytest.raises(httpx.DecodingError) as failure, _sampling_response_evidence(
        response, [1], _CompletionBody(response)
    ):
        raise error
    assert failure.value is error
    assert not hasattr(error, "_fireworks_http_status")


@pytest.mark.parametrize("link_kind", ["file", "directory", "collection_root"])
@pytest.mark.parametrize("with_artifact", [False, True])
def test_collected_trace_links_cannot_read_outside_trial(tmp_path, monkeypatch, link_kind, with_artifact):
    from fireworks.training.sdk.tito import _failure_trace

    class Artifact:
        trajectory_id = "symlink-trial"

        def pack(self):
            return b"valid artifact bytes"

    trial = tmp_path / "trial"
    trial.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = "host-file-must-not-enter-diagnostics"
    (outside / "evidence.jsonl").write_text(secret)
    root = trial / "artifacts/tito/failures"
    root.parent.mkdir(parents=True)
    if link_kind == "collection_root":
        root.symlink_to(outside, target_is_directory=True)
        source = root / "evidence.jsonl"
    elif link_kind == "directory":
        root.mkdir()
        (root / "failed").symlink_to(outside, target_is_directory=True)
        source = root / "failed/evidence.jsonl"
    else:
        root.mkdir()
        source = root / "evidence.jsonl"
        source.symlink_to(outside / "evidence.jsonl")
    recorder = _FailureTraceRecorder(_config(tmp_path / "retained", max_active_traces=1))
    monkeypatch.setattr(_failure_trace, "_default_recorder", recorder)
    path = _failure_trace.dump_tito_failure_trace(
        Artifact() if with_artifact else None,
        ValueError("artifact error"),
        code="tito_cookbook_artifact_error",
        source_trace=source,
        source_trace_root=trial,
    )
    if path is not None:
        payload = json.loads(Path(path).read_text().splitlines()[-1])["payload"]
        assert "collected_trace_error" in payload
        assert "collected_trace_jsonl" not in payload
    else:
        assert not with_artifact
    assert all(secret not in p.read_text() for p in (tmp_path / "retained").rglob("*.jsonl"))
    # Invalid imported traces must not exhaust active slots for later failures.
    recorder.record("call_terminal", "subsequent-valid-failure", {"error": "retained"})
    assert recorder.evidence("subsequent-valid-failure")["trace_path"]


@pytest.mark.parametrize("failure_kind", ["alignment", "empty", "sdk_internal"])
async def test_completion_contract_failure_poisoning_retains_successful_prefix(tmp_path, failure_kind):
    class Sampler(FakeSampler):
        async def sample_with_prompt_tokens_result(self, *args, **kwargs):
            result = await super().sample_with_prompt_tokens_result(*args, **kwargs)
            if len(self.calls) == 2:
                if failure_kind == "sdk_internal":
                    raise RuntimeError("synthetic SDK operation failure")
                completions = (
                    []
                    if failure_kind == "empty"
                    else [replace(result.completions[0], completion_len=result.completions[0].completion_len + 1)]
                )
                return replace(result, completions=completions)
            return result

    sampler = Sampler()
    sidecar = TITOSidecar.from_deployment_sampler(
        sampler,
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            messages = [{"role": "user", "content": "first"}]
            headers = {"authorization": "Bearer " + endpoint.api_key}
            url = endpoint.openai_base_url + "/chat/completions"
            first = await client.post(url, headers=headers, json={"messages": messages})
            assert first.status_code == 200
            messages.extend([first.json()["choices"][0]["message"], {"role": "user", "content": "next"}])
            response = await client.post(url, headers=headers, json={"messages": messages})
            error = response.json()["error"]
            internal = failure_kind == "sdk_internal"
            code = "tito_sdk_internal_error" if internal else "tito_sdk_sampling_parse_error"
            assert response.status_code == (500 if internal else 422)
            assert error["code"] == code
            assert error["origin"] == ("sdk" if internal else "sdk_parser")
            assert error["discard_trajectory"] is True
            assert Path(error["trace_path"]).is_file()
            await client.post(url, headers=headers, json={"messages": messages})
            assert len(sampler.calls) == 2
        artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
        assert artifact.status == "failed"
        assert artifact.segments  # Must discard the entire artifact, including this valid prefix.
        assert artifact.metadata["tito_failure"]["code"] == code
    finally:
        await sidecar.close()


async def test_sampler_decode_failure_has_its_own_code_and_raw_evidence(tmp_path):
    from fireworks.training.sdk.sampling import ServerMetrics, DeploymentSampler

    sampler = DeploymentSampler(inference_url="https://example.invalid", model="test", api_key="test-key")
    raw_response = {"id": "raw-response-id", "choices": [{"text": "raw malformed completion"}]}

    async def stream(**kwargs):
        return raw_response, ServerMetrics(response_request_id="server-request-id")

    def decode(*args, **kwargs):
        raise ValueError("synthetic raw response contract mismatch")

    sampler.async_completions_stream = stream
    sampler._parse_completions_result = decode
    sidecar = TITOSidecar.from_deployment_sampler(
        sampler,
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "q"}]},
            )
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "tito_sdk_sampling_parse_error"
        assert error["upstream_attempts"] == 1
        assert error["server_attempts"][0]["response_request_id"] == "server-request-id"
        terminal = json.loads(Path(error["trace_path"]).read_text().splitlines()[-1])
        assert terminal["payload"]["upstream_completion"] == raw_response
        assert terminal["arrays"]["prompt_ids"]
        artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
        assert artifact.status == "failed"
        assert artifact.calls[0].server_attempts[0].status_code == 200
    finally:
        await sidecar.close()
        sampler.close()


@pytest.mark.parametrize("chunk", [{"choices": [0]}, {"usage": 3}])
async def test_malformed_http_200_sse_retains_wire_body_and_discards_trajectory(tmp_path, chunk):
    from fireworks.training.sdk.sampling import DeploymentSampler

    wire_body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
    sampler = DeploymentSampler(inference_url="https://example.invalid", model="test", api_key="test-key")
    sampler._async_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, text=wire_body, headers={"x-request-id": "bad-sse"})
        )
    )
    sidecar = TITOSidecar.from_deployment_sampler(
        sampler,
        renderer=FakeRenderer(),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                endpoint.openai_base_url + "/chat/completions",
                headers={"authorization": "Bearer " + endpoint.api_key},
                json={"messages": [{"role": "user", "content": "q"}]},
            )
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "tito_sdk_sampling_parse_error"
        assert error["origin"] == "sdk_parser"
        assert error["discard_trajectory"] is True
        assert "upstream_error_code" not in error
        assert error["server_attempts"][-1]["status_code"] == 200
        assert error["server_attempts"][-1]["response_request_id"] == "bad-sse"
        terminal = json.loads(Path(error["trace_path"]).read_text().splitlines()[-1])
        assert terminal["payload"]["upstream_completion"]["sse_body"] == wire_body
        assert terminal["payload"]["upstream_completion"]["body_truncated"] is False
        artifact = await sidecar.finish_trajectory(endpoint.trajectory_id)
        assert artifact.status == "failed"
        assert not artifact.segments
    finally:
        await sidecar.close()
        await sampler._async_client.aclose()
        sampler.close()


@pytest.mark.parametrize("async_finish", [False, True])
async def test_debug_write_error_does_not_mask_original_parser_error(tmp_path, async_finish):
    from fireworks.training.sdk import TITOError
    from tests_training.test_tito import _first_request
    from fireworks.training.sdk.tito._engine import _TrajectoryCore

    class Observer:
        def record(self, event, *args):
            if event == "call_terminal":
                raise OSError("synthetic debug disk failure")

        def close_trajectory(self, *args):
            raise OSError("synthetic debug close failure")

    core = _TrajectoryCore(
        FakeSampler(),
        FakeRenderer(fail_parse=True),
        max_context_tokens=4096,
        max_output_tokens=128,
        observer=Observer(),
        failure_recorder=_FailureTraceRecorder(_config(tmp_path)),
    )
    trajectory_id = core.create_trajectory()
    with pytest.raises(TITOError) as failure:
        await core.complete(trajectory_id, _first_request())
    assert failure.value.code == "tito_sdk_parse_error"
    assert "debug disk failure" in failure.value.context["debug_storage_error"]
    assert Path(failure.value.context["trace_path"]).is_file()
    artifact = await core.finish_async(trajectory_id) if async_finish else core.finish(trajectory_id)
    assert artifact.status == "failed"
    assert artifact.metadata["tito_failure"]["code"] == "tito_sdk_parse_error"
    assert "debug close failure" in artifact.metadata["tito_failure"]["debug_storage_error"]


async def test_openai_stream_client_receives_parser_code_and_trace_pointer(tmp_path):
    from openai import APIError, AsyncOpenAI

    sidecar = TITOSidecar.from_deployment_sampler(
        FakeSampler(),
        renderer=FakeRenderer(fail_parse=True),
        max_context_tokens=4096,
        max_output_tokens=128,
        failure_trace_config=_config(tmp_path),
    )
    await sidecar.start()
    try:
        endpoint = await sidecar.create_trajectory_async()
        async with AsyncOpenAI(base_url=endpoint.openai_base_url, api_key=endpoint.api_key) as client:
            stream = await client.chat.completions.create(
                model="policy",
                messages=[{"role": "user", "content": "q"}],
                stream=True,
            )
            with pytest.raises(APIError) as failure:
                async for _chunk in stream:
                    pass
            assert failure.value.code == "tito_sdk_parse_error"
            assert Path(failure.value.body["trace_path"]).is_file()
    finally:
        await sidecar.close()


async def test_cancellation_during_failure_recording_cannot_leave_a_trainable_prefix(tmp_path):
    import asyncio
    import threading

    from tests_training.test_tito import _first_request, _second_request
    from fireworks.training.sdk.tito._engine import _TrajectoryCore

    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class Observer:
        def record(self, event, *args):
            if event == "call_terminal":
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(timeout=2), "test did not release the diagnostic barrier"

        def close_trajectory(self, *args):
            pass

    renderer = FakeRenderer()
    core = _TrajectoryCore(
        FakeSampler(),
        renderer,
        max_context_tokens=4096,
        max_output_tokens=128,
        observer=Observer(),
        failure_recorder=_FailureTraceRecorder(_config(tmp_path)),
    )
    trajectory_id = core.create_trajectory()
    await core.complete(trajectory_id, _first_request())
    renderer.fail_parse = True
    task = asyncio.create_task(core.complete(trajectory_id, _second_request()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    artifact = await core.finish_async(trajectory_id)
    assert artifact.segments  # The earlier valid turn must still be discarded.
    assert artifact.status == "failed"
    failure = artifact.metadata["tito_failure"]
    assert failure["code"] == "tito_sdk_parse_error"
    assert Path(failure["trace_path"]).is_file()


@pytest.mark.parametrize("async_create", [False, True])
async def test_failed_create_releases_trace_slot_for_next_real_failure(tmp_path, async_create):
    from fireworks.training.sdk import TITOError
    from tests_training.test_tito import _engine, _first_request

    class FailOpenObserver:
        def record(self, event, *args):
            if event == "trajectory_open":
                raise OSError("synthetic open failure")

    recorder = _FailureTraceRecorder(_config(tmp_path, max_active_traces=1))
    core = _engine(FakeSampler(), FakeRenderer(fail_parse=True), observer=FailOpenObserver(), failure_recorder=recorder)
    for _ in range(3):
        with pytest.raises(TITOError, match="synthetic open failure"):
            if async_create:
                await core.create_trajectory_async()
            else:
                core.create_trajectory()
        assert not list(tmp_path.rglob("pending/*.jsonl"))
    core.observer = None
    trajectory_id = await core.create_trajectory_async() if async_create else core.create_trajectory()
    with pytest.raises(TITOError) as failure:
        await core.complete(trajectory_id, _first_request())
    assert failure.value.code == "tito_sdk_parse_error"
    assert Path(failure.value.context["trace_path"]).is_file()
    await core.finish_async(trajectory_id)


async def test_cancelled_create_releases_trace_slot(tmp_path):
    import asyncio
    import threading

    from tests_training.test_tito import _engine

    entered = threading.Event()
    release = threading.Event()

    class BlockingOpenObserver:
        def record(self, event, *args):
            if event == "trajectory_open":
                entered.set()
                assert release.wait(2)

    core = _engine(
        FakeSampler(),
        observer=BlockingOpenObserver(),
        failure_recorder=_FailureTraceRecorder(_config(tmp_path, max_active_traces=1)),
    )
    task = asyncio.create_task(core.create_trajectory_async())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.rglob("pending/*.jsonl"))
    core.observer = None
    trajectory_id = await core.create_trajectory_async()
    assert list(tmp_path.rglob("pending/*.jsonl"))
    await core.finish_async(trajectory_id)


def test_failure_trace_omits_both_sampling_reference_channels(tmp_path):
    recorder = _FailureTraceRecorder(_config(tmp_path))
    arrays = {
        "completion_0_full_tokens": [1, 2],
        "completion_0_top_sampling_references": [{"spans": [1] * 500}],
        "completion_0_sampling_mask_references": [{"spans": [2] * 500}],
    }
    recorder.record("call_terminal", "failed", {"error": "parse failure"}, arrays=arrays)
    path = Path(recorder.evidence("failed")["trace_path"])
    event = json.loads(path.read_text().splitlines()[-1])
    assert event["arrays"] == {"completion_0_full_tokens": [1, 2]}
    assert event["omitted_arrays"] == sorted(set(arrays) - {"completion_0_full_tokens"})
