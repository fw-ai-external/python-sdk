"""Tests for true streaming client_ttft and off-loop large prompt serialization."""

from __future__ import annotations

import json
import asyncio
import threading
from typing import Any

import httpx
import pytest

from fireworks.training.sdk import sampling
from fireworks.training.sdk.sampling import DeploymentSampler


def test_sampling_true_streaming_client_ttft():
    chunk1 = (
        "data: "
        + json.dumps({
            "id": "req-1",
            "choices": [{
                "index": 0, "text": "hi", "token_ids": [10], "prompt_token_ids": [1, 2],
                "logprobs": {"content": [{"token_id": 10, "logprob": -0.1}]},
            }],
        })
        + "\n\n"
    ).encode()
    chunk2 = (
        "data: "
        + json.dumps({
            "id": "req-1",
            "choices": [{
                "index": 0, "text": "!", "token_ids": [11], "prompt_token_ids": [1, 2],
                "finish_reason": "stop",
                "logprobs": {"content": [{"token_id": 11, "logprob": -0.2}]},
            }],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        })
        + "\n\ndata: [DONE]\n\n"
    ).encode()

    class SlowTrailingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk1
            await asyncio.sleep(0.15)
            yield chunk2

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SlowTrailingStream())

    async def _run():
        client = DeploymentSampler(inference_url="http://mock", api_key="test", model="test-model")
        client._async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            res = await client._do_one_completion_result([1, 2], 8, 1.0, None, True, False, False)
            metrics = res.server_metrics
            assert metrics is not None and metrics.client_ttft is not None
            assert metrics.client_latency is not None
            assert metrics.client_ttft < 0.10, f"client_ttft buffered full stream: {metrics.client_ttft:.3f}s"
            assert metrics.client_latency >= 0.14

        finally:
            await client._async_client.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize("header", [None, "application/vnd.example+json"])
async def test_large_prompt_json_encoding_uses_worker_and_preserves_headers(
    monkeypatch: pytest.MonkeyPatch, header: str | None
) -> None:
    caller = threading.get_ident()
    encode = sampling._encode_completion
    threads = []

    def record(value: dict[str, Any]) -> bytes:
        threads.append(threading.get_ident())
        return encode(value)

    monkeypatch.setattr(sampling, "_encode_completion", record)
    prompt = list(range(5000))
    expected = header or "application/json"

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get_list("Content-Type") == [expected]
        assert json.loads(await request.aread())["prompt"] == prompt
        return httpx.Response(200)

    sampler = DeploymentSampler(inference_url="http://mock", api_key="test", model="test-model")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(sampler, "_get_async_client", lambda: client)
        custom = {"content-type": header} if header else {}
        response = await sampler._post_completion({"prompt": prompt}, custom, 10.0)
        await response.aclose()
    assert len(threads) == 1 and threads[0] != caller
