"""MC sampling payload contracts, including echo and malformed responses."""

import json

import httpx
import pytest

from fireworks.training.sdk._sse import _SSEProtocolError
from fireworks.training.sdk.types import ModelInput
from fireworks.training.sdk.sampling import DeploymentSampler


def _payload(echo):
    rows = [
        {
            "logprob": -0.2,
            "sampling_logprob": -0.2,
            "extra_tokens": [7, 7, 9],
            "extra_logprobs": [-100.0] * 3,
            "extra_sampling_logprobs": [-0.3, -0.3, -1.2],
        }
        for _ in range(2)
    ]
    if echo:
        rows = [{"logprob": -0.1, "sampling_logprob": None} for _ in range(3)] + rows
    return {
        "choices": [
            {
                "text": "ok",
                "finish_reason": "length",
                "token_ids": ([1, 2, 3] if echo else []) + [4, 5],
                "prompt_token_ids": [1, 2, 3],
                "logprobs": {"content": rows},
            }
        ]
    }


def _parse(payload, echo=False, parquet=False):
    sampler = DeploymentSampler(inference_url="https://api.example.com", model="m", api_key="test", tokenizer=None)
    try:
        return sampler._parse_completions_result(
            payload, [1, 2, 3], None, True, False, echo, sample_extra_requested=parquet
        )[0]
    finally:
        sampler.close()


@pytest.mark.parametrize("echo", [False, True])
def test_plain_inline_response_keeps_main_behavior(echo):
    assert _parse(_payload(echo), echo).sample_extra_references is None
    with pytest.raises(ValueError, match="sample_extra references"):
        _parse(_payload(echo), echo, parquet=True)


def test_plain_response_without_extra_logprobs_remains_compatible():
    payload = _payload(False)
    for row in payload["choices"][0]["logprobs"]["content"]:
        row.pop("extra_sampling_logprobs")
    assert _parse(payload).sample_extra_references is None


@pytest.mark.parametrize("echo", [False, True])
def test_parquet_mc_returns_references_instead_of_inline_rows(echo):
    payload = _payload(echo)
    length = len(payload["choices"][0]["token_ids"])
    file = {"store_id": "store", "file_id": "f", "format": "parquet_v1", "expires_at": 2, "row_count": length}
    references = {
        "length": length,
        "files": [file],
        "spans": [{"input_token_start": 0, "count": length, "file_index": 0, "file_row_start": 0}],
    }
    for row in payload["choices"][0]["logprobs"]["content"]:
        for key in ("extra_tokens", "extra_logprobs", "extra_sampling_logprobs"):
            row.pop(key, None)
    payload["choices"][0].update(
        sample_extra_format="parquet_v1", sample_extra_references=references, r3_store_id="store"
    )
    sampler = DeploymentSampler(inference_url="https://api.example.com", model="m", api_key="test", tokenizer=None)
    sampler.r3_store_id = "store"
    try:
        (completion,) = sampler._parse_completions_result(
            payload, [1, 2, 3], None, True, False, echo, sample_extra_requested=True
        )
        assert len(completion.sample_extra_references) == 2
        payload["choices"][0].pop("sample_extra_references")
        with pytest.raises(ValueError, match="sample_extra references"):
            sampler._parse_completions_result(payload, [1, 2, 3], None, True, False, echo, sample_extra_requested=True)
    finally:
        sampler.close()
    assert DeploymentSampler._parquet_capture_requested({"sample_extra_tokens": 4})


_CAPTURE_CHANNELS = (
    ("top_sampling_logprobs", "top_sampling_format", "top_sampling"),
    ("sample_extra_tokens", "sample_extra_format", "sample_extra"),
)


@pytest.mark.parametrize("count_key,format_key,column", _CAPTURE_CHANNELS)
async def test_explicit_parquet_capture_at_http_boundary(count_key, format_key, column):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.r3_store_id = "store"
    calls = []
    payload = _payload(False)
    choice = payload["choices"][0]
    choice.update(
        r3_store_id="store",
        **{
            f"{column}_format": "parquet_v1",
            f"{column}_references": {
                "length": 2,
                "files": [
                    {"store_id": "store", "file_id": "f", "format": "parquet_v1", "expires_at": 2, "row_count": 2}
                ],
                "spans": [{"input_token_start": 0, "count": 2, "file_index": 0, "file_row_start": 0}],
            },
        },
    )
    for row in choice["logprobs"]["content"]:
        for key in ("extra_tokens", "extra_logprobs", "extra_sampling_logprobs"):
            row.pop(key)

    async def post(body, headers, timeout):
        calls.append((body.copy(), headers.copy()))
        return httpx.Response(
            200,
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
            request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
        )

    sampler._post_completion = post
    try:
        result = await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3], logprobs=True, r3_ttl_seconds=60, **{count_key: 3, format_key: "parquet_v1"}
        )
        assert len(getattr(result.completions[0], f"{column}_references")) == 2
        assert len(calls) == 1
        body, headers = calls[0]
        assert body[format_key] == "parquet_v1"
        assert body[count_key] == 3
        assert headers["x-fireworks-r3-store-id"] == "store"
        assert headers["x-fireworks-r3-ttl-seconds"] == "60"
        assert "include_routing_matrix" not in body
    finally:
        sampler.close()


@pytest.mark.parametrize("count_key,format_key,column", _CAPTURE_CHANNELS)
async def test_explicit_parquet_requires_binding_before_http(count_key, format_key, column):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    calls = []

    async def post(*args):
        calls.append(args)
        raise AssertionError("unsupported capture must be rejected before HTTP")

    sampler._post_completion = post
    kwargs = {count_key: 3, format_key: "parquet_v1"}
    try:
        with pytest.raises(ValueError, match="writes to trainer shared storage"):
            await sampler.sample_with_prompt_tokens_result([1, 2, 3], logprobs=True, **kwargs)
        assert not calls
    finally:
        sampler.close()


@pytest.mark.parametrize(
    "sampling,message",
    [
        ({"top_sampling_format": "parquet_v1", "top_sampling_logprobs": 4}, "mutually exclusive"),
        ({"logprobs": None}, "sample_extra_tokens requires logprobs=True; got logprobs=None"),
        ({"temperature": 0.0}, "temperature=0.0 makes decoding greedy"),
        ({"top_k": 1}, "top_k=1 makes decoding greedy"),
        ({"top_p": 0.0}, "top_p=0.0 makes decoding greedy"),
        ({"min_p": 1.0}, "min_p=1.0 makes decoding greedy"),
    ],
)
async def test_mc_capture_rejects_conflicting_sampling_before_http(sampling, message):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    calls = []

    async def post(*args):
        calls.append(args)
        raise AssertionError("conflicting MC capture must be rejected before HTTP")

    sampler._post_completion = post
    kwargs = {"logprobs": True, "sample_extra_tokens": 4, "sample_extra_format": "parquet_v1", **sampling}
    try:
        with pytest.raises(ValueError, match=message):
            await sampler.sample_with_prompt_tokens_result([1, 2, 3], **kwargs)
        assert not calls
    finally:
        sampler.close()


@pytest.mark.parametrize("count_key,format_key,column", _CAPTURE_CHANNELS)
@pytest.mark.parametrize("reply", ["compatible", "missing", "empty", "different_store"])
async def test_rollout_validates_requested_references_in_trainers_store(count_key, format_key, column, reply):
    from contextlib import nullcontext

    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.r3_store_id = "store"
    payload = _payload(False)
    choice = payload["choices"][0]
    choice["token_ids"] = [4]
    choice["logprobs"]["content"] = [{"logprob": -0.2, "sampling_logprob": -0.2}]
    store = "other" if reply == "different_store" else "store"
    file = {"store_id": store, "file_id": "f", "format": "parquet_v1", "expires_at": 2, "row_count": 1}
    refs = {
        "length": 1,
        "files": [file],
        "spans": [{"input_token_start": 0, "count": 1, "file_index": 0, "file_row_start": 0}],
    }
    choice.update(r3_store_id=store, sampling_mask_format="parquet_v1", sampling_mask_references=refs)
    if reply != "missing":
        choice[format_key] = "parquet_v1"
        choice[f"{column}_references"] = (
            {"length": 1, "files": [], "spans": [{"input_token_start": 0, "count": 1}]} if reply == "empty" else refs
        )

    async def post(body, headers, timeout):
        assert body["prompt"] == [1, 2, 3] and body["max_tokens"] == 100 and body["top_k"] == 8
        assert body[count_key] == 4 and body[format_key] == "parquet_v1"
        assert headers["x-fireworks-r3-store-id"] == "store" and "x-fireworks-r3-ttl-seconds" not in headers
        return httpx.Response(
            200,
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
            request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
        )

    sampler._post_completion = post
    messages = {"missing": "did not return", "empty": "without stored rows", "different_store": "shared storage domain"}
    try:
        with pytest.raises(ValueError, match=messages[reply]) if reply in messages else nullcontext():
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3],
                max_tokens=100,
                logprobs=True,
                top_k=8,
                sampling_mask="parquet_v1",
                **{count_key: 4, format_key: "parquet_v1"},
            )
    finally:
        sampler.close()


_UUID_A = "00000000-0000-0000-0000-000000000001"
_UUID_B = "00000000-0000-0000-0000-000000000002"


def _rollout_refs(length: int = 5, *, store_id: str = "store", file_id: str = _UUID_A, expires_at: int = 1_900_000_000):
    return {
        "length": length,
        "files": [
            {
                "store_id": store_id,
                "file_id": file_id,
                "format": "parquet_v1",
                "expires_at": expires_at,
                "row_count": length,
            }
        ],
        "spans": [{"input_token_start": 0, "count": length, "file_index": 0, "file_row_start": 0}],
    }


@pytest.mark.parametrize("echo", [False, True])
async def test_rollout_tokens_header_and_sse_parsing(echo):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.negotiate_routing_matrix_format("parquet_v1", "store", rollout_tokens_supported=True)
    assert sampler.rollout_tokens_supported is True
    payload = _payload(echo)
    choice = payload["choices"][0]
    refs = _rollout_refs(5)
    choice.update(r3_store_id="store", rollout_tokens_format="parquet_v1", rollout_tokens_references=refs)

    async def post(body, headers, timeout):
        assert "rollout_tokens_format" not in body
        assert "include_rollout_tokens" not in body
        assert headers["x-fireworks-rollout-tokens-format"] == "parquet_v1"
        assert headers["x-fireworks-r3-store-id"] == "store"
        assert headers["x-fireworks-r3-ttl-seconds"] == "120"
        return httpx.Response(
            200,
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
            request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
        )

    sampler._post_completion = post
    try:
        result = await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3],
            max_tokens=2,
            logprobs=True,
            echo=echo,
            include_rollout_tokens=True,
            r3_ttl_seconds=120,
        )
        (completion,) = result.completions
        assert completion.rollout_tokens_references is not None
        assert completion.rollout_tokens_unavailable_reason is None
        assert len(completion.rollout_tokens_references) == len(completion.full_tokens) == 5
        assert completion.rollout_tokens_references.to_dict() == refs

        # Also exercise sample_with_prompt_tokens and sample_with_tokens entrypoints.
        completions = await sampler.sample_with_prompt_tokens(
            [1, 2, 3],
            n=1,
            max_tokens=2,
            logprobs=True,
            echo=echo,
            include_rollout_tokens=True,
            r3_ttl_seconds=120,
        )
        assert len(completions) == 1
        assert completions[0].rollout_tokens_references.to_dict() == refs

        class _FakeTokenizer:
            def apply_chat_template(self, messages, **_kwargs):
                return [1, 2, 3]

        sampler.tokenizer = _FakeTokenizer()
        chat_completions = await sampler.sample_with_tokens(
            [{"role": "user", "content": "hi"}],
            n=1,
            max_tokens=2,
            logprobs=True,
            echo=echo,
            include_rollout_tokens=True,
            r3_ttl_seconds=120,
        )
        assert len(chat_completions) == 1
        assert chat_completions[0].rollout_tokens_references.to_dict() == refs
    finally:
        sampler.close()


async def test_rollout_tokens_coexists_with_r3_and_sampling_mask_and_echo_last():
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.negotiate_routing_matrix_format("parquet_v1", "store", rollout_tokens_supported=True)
    # echo_last=2 echoes last 2 prompt tokens [2, 3] + 2 completion tokens [4, 5].
    ids = [2, 3, 4, 5]
    choice = {
        "index": 0,
        "text": "ok",
        "finish_reason": "stop",
        "token_ids": ids,
        "prompt_token_ids": [1, 2, 3],
        "logprobs": {"content": [{"token_id": t, "logprob": -1.0, "sampling_logprob": -0.5} for t in ids]},
        "r3_store_id": "store",
        "routing_matrix_format": "parquet_v1",
        "routing_references": _rollout_refs(4, file_id=_UUID_A),
        "sampling_mask_format": "parquet_v1",
        "sampling_mask_references": _rollout_refs(2, file_id=_UUID_B),
        "rollout_tokens_format": "parquet_v1",
        "rollout_tokens_references": _rollout_refs(5, file_id=_UUID_A),
    }

    async def post(body, headers, timeout):
        assert headers["x-fireworks-rollout-tokens-format"] == "parquet_v1"
        assert body["routing_matrix_format"] == "parquet_v1"
        assert body["sampling_mask"] == "parquet_v1"
        return httpx.Response(
            200,
            content=f"data: {json.dumps({'id': 'c1', 'choices': [choice]})}\n\ndata: [DONE]\n\n".encode(),
            request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
        )

    sampler._post_completion = post
    try:
        res = await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3],
            max_tokens=2,
            logprobs=True,
            echo_last=2,
            include_routing_matrix=True,
            sampling_mask="parquet_v1",
            include_rollout_tokens=True,
        )
        (comp,) = res.completions
        assert comp.full_tokens == [1, 2, 3, 4, 5]
        assert comp.rollout_tokens_references is not None and len(comp.rollout_tokens_references) == 5
        assert comp.routing_matrices is not None and len(comp.routing_matrices) == 4
        assert comp.sampling_mask_references is not None and len(comp.sampling_mask_references) == 2

        # Server-expanded prompt_token_ids (length 4 + 2 completion = 6) and max_seq_len filtering.
        expanded = _payload(False)
        expanded["choices"][0]["prompt_token_ids"] = [10, 1, 2, 3]
        expanded["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(6),
        )
        comps = sampler._parse_completions_result(
            expanded, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True
        )
        assert len(comps) == 1 and len(comps[0].rollout_tokens_references) == 6
        assert (
            sampler._parse_completions_result(
                expanded, [1, 2, 3], 5, True, False, False, rollout_tokens_requested=True
            )
            == []
        )
    finally:
        sampler.close()


async def test_rollout_tokens_soft_fallback_warnings_and_validation(caplog):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.negotiate_routing_matrix_format("parquet_v1", "store", rollout_tokens_supported=True)
    payload = _payload(False)
    seen_headers: list[dict[str, str]] = []

    async def post(body, headers, timeout):
        seen_headers.append({k.lower(): v for k, v in headers.items()})
        assert "rollout_tokens_format" not in body
        assert "include_rollout_tokens" not in body
        return httpx.Response(
            200,
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
            request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
        )

    sampler._post_completion = post
    try:
        # Caller-supplied header is stripped when include_rollout_tokens=False.
        await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3],
            max_tokens=2,
            logprobs=True,
            additional_headers_snapshot={"X-Fireworks-Rollout-Tokens-Format": "parquet_v1"},
        )
        assert "x-fireworks-rollout-tokens-format" not in seen_headers[-1]

        # When requested and deployment omits refs: soft fallback with typed reason + once-per-sampler warning.
        with caplog.at_level("WARNING"):
            result1 = await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True
            )
            result2 = await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True
            )
        assert seen_headers[-1]["x-fireworks-rollout-tokens-format"] == "parquet_v1"
        assert result1.completions[0].rollout_tokens_references is None
        assert result1.completions[0].rollout_tokens_unavailable_reason == "not_returned_by_deployment"
        assert result2.completions[0].rollout_tokens_unavailable_reason == "not_returned_by_deployment"
        warnings = [r for r in caplog.records if "did not return rollout_tokens_references" in r.getMessage()]
        assert len(warnings) == 1

        # Pre-flight validation errors.
        with pytest.raises(ValueError, match="include_rollout_tokens=True"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, rollout_tokens_format="parquet_v1"
            )
        with pytest.raises(ValueError, match="must be a boolean"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens="parquet_v1"  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="requires logprobs=True"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=False, include_rollout_tokens=True
            )
        with pytest.raises(ValueError, match="multimodal images"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True, images=["data:image/png;base64,AA=="]
            )
        with pytest.raises(ValueError, match="speculative decoding"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True, prediction={"type": "content"}
            )
        with pytest.raises(ValueError, match="return_token_ids_only"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True, return_token_ids_only=True
            )

        # Multi-handle binding check.
        sampler._r3_binding_required = True
        with pytest.raises(ValueError, match="Bind the sampler"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True
            )
        sampler._r3_binding_required = False

        # Parse validation errors: length mismatch, foreign store, non-UUID file_id, missing expires_at, incomplete.
        bad_len = _payload(False)
        bad_len["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(4),
        )
        with pytest.raises(RuntimeError, match="do not align"):
            sampler._parse_completions_result(bad_len, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True)

        bad_store = _payload(False)
        bad_store["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(5, store_id="other"),
        )
        with pytest.raises(ValueError, match="different shared storage domain"):
            sampler._parse_completions_result(
                bad_store, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True
            )

        bad_uuid = _payload(False)
        bad_uuid["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(5, file_id="NOT-A-UUID"),
        )
        with pytest.raises(ValueError, match="canonical lowercase UUID"):
            sampler._parse_completions_result(
                bad_uuid, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True
            )

        bad_exp = _payload(False)
        bad_exp["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(5, expires_at=0),
        )
        with pytest.raises(ValueError, match="expires_at"):
            sampler._parse_completions_result(
                bad_exp, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True
            )

        incomplete = _payload(False)
        incomplete["choices"][0].update(r3_store_id="store", rollout_tokens_format="parquet_v1")
        with pytest.raises(ValueError, match="incomplete Parquet rollout_tokens"):
            sampler._parse_completions_result(
                incomplete, [1, 2, 3], None, True, False, False, rollout_tokens_requested=True
            )

        sampler.r3_store_id = None
        assert sampler.rollout_tokens_supported is False
        with pytest.raises(ValueError, match="trainer-bound sampler"):
            await sampler.sample_with_prompt_tokens_result(
                [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True
            )
    finally:
        sampler.close()


async def test_rollout_tokens_discarded_on_raw_logprob_fallback_and_sse_conflict_rejected():
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    sampler.negotiate_routing_matrix_format("parquet_v1", "store", rollout_tokens_supported=True)
    try:
        # When sampling_logprob is absent and SDK falls back to raw inference_logprob,
        # rollout_tokens_references must be discarded so trainer does not hit NaN Parquet logprobs.
        fallback_payload = _payload(False)
        for row in fallback_payload["choices"][0]["logprobs"]["content"]:
            row.pop("sampling_logprob")
        fallback_payload["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(5),
        )
        (comp,) = sampler._parse_completions_result(
            fallback_payload,
            [1, 2, 3],
            None,
            True,
            False,
            False,
            temperature=1.0,
            request_options={"top_p": 1.0, "top_k": 0},
            rollout_tokens_requested=True,
        )
        assert comp.sampling_logprobs == [-0.2, -0.2]
        assert comp.rollout_tokens_references is None
        assert comp.rollout_tokens_unavailable_reason == "raw_logprob_fallback"

        # Mismatched length must fail even when raw fallback would otherwise discard references.
        bad_len_payload = _payload(False)
        for row in bad_len_payload["choices"][0]["logprobs"]["content"]:
            row.pop("sampling_logprob")
        bad_len_payload["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(4),
        )
        with pytest.raises(RuntimeError, match="align with full token IDs"):
            sampler._parse_completions_result(
                bad_len_payload,
                [1, 2, 3],
                None,
                True,
                False,
                False,
                temperature=1.0,
                request_options={"top_p": 1.0, "top_k": 0},
                rollout_tokens_requested=True,
            )

        # Prompt-only partial echo (max_tokens=0, echo_last=1) has no generated tokens;
        # raw logprobs on echoed prompt rows must NOT trigger raw_logprob_fallback discard.
        prompt_only_payload = {
            "choices": [
                {
                    "text": "",
                    "finish_reason": "length",
                    "token_ids": [3],
                    "prompt_token_ids": [1, 2, 3],
                    "logprobs": {"content": [{"logprob": -0.1, "sampling_logprob": None}]},
                    "r3_store_id": "store",
                    "rollout_tokens_format": "parquet_v1",
                    "rollout_tokens_references": _rollout_refs(3),
                }
            ]
        }
        (prompt_only,) = sampler._parse_completions_result(
            prompt_only_payload,
            [1, 2, 3],
            None,
            True,
            False,
            False,
            echo_last=1,
            temperature=1.0,
            request_options={"top_p": 1.0, "top_k": 0},
            rollout_tokens_requested=True,
        )
        assert prompt_only.completion_len == 0
        assert prompt_only.rollout_tokens_references.to_dict() == _rollout_refs(3)
        assert prompt_only.rollout_tokens_unavailable_reason is None

        # Single-token prompt-only echo succeeds at sampling time while ModelInput still enforces >= 2.
        one_token_refs = _rollout_refs(1)
        one_token_payload = {
            "choices": [
                {
                    "text": "",
                    "finish_reason": "length",
                    "token_ids": [1],
                    "prompt_token_ids": [1],
                    "logprobs": {"content": [{"logprob": None, "sampling_logprob": None}]},
                    "r3_store_id": "store",
                    "rollout_tokens_format": "parquet_v1",
                    "rollout_tokens_references": one_token_refs,
                }
            ]
        }
        (one_token,) = sampler._parse_completions_result(
            one_token_payload,
            [1],
            None,
            True,
            False,
            True,
            temperature=1.0,
            request_options={"top_p": 1.0, "top_k": 0},
            rollout_tokens_requested=True,
        )
        assert one_token.rollout_tokens_references.to_dict() == one_token_refs
        with pytest.raises(ValueError, match="at least 2 tokens"):
            ModelInput.from_rollout_tokens(one_token_refs)

        # Canonical UUID validation rejects trailing newline characters.
        newline_uuid_payload = _payload(False)
        newline_uuid_payload["choices"][0].update(
            r3_store_id="store",
            rollout_tokens_format="parquet_v1",
            rollout_tokens_references=_rollout_refs(5, file_id=f"{_UUID_A}\n"),
        )
        with pytest.raises(ValueError, match="canonical lowercase UUID"):
            sampler._parse_completions_result(
                newline_uuid_payload,
                [1, 2, 3],
                None,
                True,
                False,
                False,
                rollout_tokens_requested=True,
            )

        # Identical duplicate storage metadata across SSE chunks is accepted; conflicting metadata fails.
        chunk1 = {
            "id": "c1",
            "choices": [
                {
                    "index": 0,
                    "text": "a",
                    "token_ids": [4],
                    "prompt_token_ids": [1, 2, 3],
                    "logprobs": {"content": [{"token_id": 4, "logprob": -1.0, "sampling_logprob": -0.5}]},
                    "r3_store_id": "store",
                    "rollout_tokens_format": "parquet_v1",
                    "rollout_tokens_references": _rollout_refs(5, file_id=_UUID_A),
                }
            ],
        }
        chunk2_same = {
            "id": "c1",
            "choices": [
                {
                    "index": 0,
                    "text": "b",
                    "finish_reason": "stop",
                    "token_ids": [5],
                    "prompt_token_ids": [1, 2, 3],
                    "logprobs": {"content": [{"token_id": 5, "logprob": -1.0, "sampling_logprob": -0.5}]},
                    "r3_store_id": "store",
                    "rollout_tokens_format": "parquet_v1",
                    "rollout_tokens_references": _rollout_refs(5, file_id=_UUID_A),
                }
            ],
        }
        chunk2_conflict = {
            "id": "c1",
            "choices": [
                {
                    **chunk2_same["choices"][0],
                    "rollout_tokens_references": _rollout_refs(5, file_id=_UUID_B),
                }
            ],
        }

        async def post_same(body, headers, timeout):
            stream = f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2_same)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200,
                content=stream.encode(),
                request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
            )

        sampler._post_completion = post_same
        res = await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True
        )
        assert res.completions[0].rollout_tokens_references.to_dict() == _rollout_refs(5, file_id=_UUID_A)

        async def post_conflict(body, headers, timeout):
            stream = f"data: {json.dumps(chunk1)}\n\ndata: {json.dumps(chunk2_conflict)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200,
                content=stream.encode(),
                request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
            )

        sampler._post_completion = post_conflict
        with pytest.raises(_SSEProtocolError, match="conflicting rollout_tokens_references"):
            await sampler.async_completions_stream([1, 2, 3], max_tokens=2, logprobs=True, include_rollout_tokens=True)
    finally:
        sampler.close()


@pytest.mark.parametrize("recipient", ["dedicated", "accounts/test/trainingRuns/run-" + "b" * 32])
async def test_protected_replay_keeps_rollout_tokens_inline(recipient):
    sampler = DeploymentSampler("https://api.example.com", "m", "test")
    try:
        sampler.negotiate_routing_matrix_format("parquet_v1", "store", rollout_tokens_supported=True)
        assert sampler.rollout_tokens_supported
        sampler.negotiate_routing_matrix_format(
            "parquet_v1", "store", replay_recipient=recipient, rollout_tokens_supported=True
        )
        assert not sampler.rollout_tokens_supported
        for capture_r3 in (True, False):
            with pytest.raises(ValueError, match="Protected replay does not support include_rollout_tokens"):
                await sampler.async_completions_stream(
                    [1, 2, 3],
                    max_tokens=2,
                    logprobs=True,
                    include_routing_matrix=capture_r3,
                    include_rollout_tokens=True,
                )

        payload = _payload(False)
        payload["choices"][0].update(
            r3_store_id="store", routing_matrix_format="parquet_v1", routing_references=_rollout_refs(2)
        )

        async def post(body, headers, timeout):
            normalized = {k.lower(): v for k, v in headers.items()}
            assert "x-fireworks-rollout-tokens-format" not in normalized
            assert "x-fireworks-replay-admission" not in normalized
            assert normalized["x-fireworks-r3-store-id"] == "cmek-replay-v1:store"
            assert normalized.get("x-fireworks-replay-recipient") == (None if recipient == "dedicated" else recipient)
            return httpx.Response(
                200,
                content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode(),
                request=httpx.Request("POST", "https://api.example.com/inference/v1/completions"),
            )

        sampler._post_completion = post
        result = await sampler.sample_with_prompt_tokens_result(
            [1, 2, 3],
            max_tokens=2,
            logprobs=True,
            include_routing_matrix=True,
            additional_headers_snapshot={
                "X-Fireworks-Rollout-Tokens-Format": "parquet_v1",
                "X-Fireworks-Replay-Recipient": "untrusted",
                "X-Fireworks-Replay-Admission": "untrusted",
            },
        )
        (completion,) = result.completions
        assert completion.full_tokens == [1, 2, 3, 4, 5]
        assert completion.rollout_tokens_references is None
        assert len(completion.routing_matrices) == 2
        payload["choices"][0].update(rollout_tokens_format="parquet_v1", rollout_tokens_references=_rollout_refs(5))
        with pytest.raises(ValueError, match="Protected replay does not support rollout_tokens_references"):
            sampler._parse_completions_result(payload, [1, 2, 3], None, True, False, False)
    finally:
        sampler.close()
