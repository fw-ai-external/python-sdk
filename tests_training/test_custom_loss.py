from __future__ import annotations

import math
import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from pathlib import Path
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, AsyncMock, patch
from concurrent.futures import Future

import httpx
import torch
import pytest
import torch.nn.functional as F

from fireworks.training import sdk
from fireworks.training.sdk import types
from fireworks.training.sdk._wire import codec, training_v2_pb2 as pb
from fireworks.training.sdk._wire.negotiation import WireState
from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder
from fireworks.training.sdk._core.lib.public_interfaces.api_future import AwaitableConcurrentFuture
from fireworks.training.sdk._core.lib.public_interfaces.custom_loss import _encode_arg
from fireworks.training.sdk._core.lib.public_interfaces.service_client import (
    ServiceClient as CoreServiceClient,
)


@torch.fx.wrap
def external_function(value: torch.Tensor) -> torch.Tensor:
    return value.abs()


def weighted(logprobs: torch.Tensor, scale: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    loss = -(logprobs * scale).sum()
    return loss, {"custom/nll:sum": loss, "custom/scale:mean": scale}


def ppo(
    logprobs: torch.Tensor, old: torch.Tensor, advantages: torch.Tensor, clip: torch.Tensor
) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    ratio = (logprobs - old).exp()
    adv = advantages[:, None]
    loss = -torch.minimum(ratio * adv, ratio.clamp(1 - clip, 1 + clip) * adv).sum()
    return loss, {"custom/ratio:mean": ratio.mean()}


def test_ranks_and_ppo() -> None:
    handle = sdk.trace_loss(ppo, {"clip": 0, "advantages": 1, "old": 2, "logprobs": 2}, "s")
    assert handle.input_names == ("old", "advantages", "clip")
    inputs = {
        "target_tokens": [[1, 2]],
        "old": [[-1.0, -2.0]],
        "clip": torch.tensor(0.2),
        "advantages": sdk.TensorData([2.0], "float32"),
    }
    datum = sdk.Datum(sdk.ModelInput.from_ints([1]), inputs)
    sdk.check_loss_inputs(handle, [datum])
    loss, metrics = sdk.run_loss_handle(handle, [datum], [torch.tensor([[-1.0, -2.0]])])
    assert loss.item() == -4 and metrics == {"custom/ratio:mean": 1.0}
    for key in inputs:
        with pytest.raises(ValueError, match=key):
            sdk.check_loss_inputs(handle, [sdk.Datum(datum.model_input, {k: v for k, v in inputs.items() if k != key})])
        with pytest.raises(ValueError, match="has rank"):
            sdk.check_loss_inputs(
                handle, [sdk.Datum(datum.model_input, {**inputs, key: [[1.0]] if key == "advantages" else [1.0]})]
            )


@pytest.mark.parametrize(
    ("fn", "error"),
    [
        (lambda: None, "first parameter"),
        (lambda x: x, "first parameter"),
        (lambda logprobs, Bad: (logprobs, Bad), "lowercase"),
        (lambda logprobs, *, x: (logprobs, x), "positional"),
        (lambda logprobs, *args: (logprobs, args), "positional"),
        (lambda logprobs, **kwargs: (logprobs, kwargs), "positional"),
        (lambda logprobs, x=1: (logprobs, x), "default"),
        (lambda logprobs, _a, _b, _c, _d, _e, _f, _g, _h, _i, _j, _k, _l, _m, _n, _o, _p: logprobs, "at most 16"),
        (lambda logprobs, weights: (logprobs, weights), "input_ranks"),
        (lambda logprobs: 1 if logprobs else 0, "cannot be traced"),
        (lambda logprobs: logprobs.sum(), "must return"),
        (lambda logprobs: (1, {"custom/x:sum": logprobs}), "loss as a torch.Tensor"),
        (lambda logprobs: (logprobs, []), "dict"),
        (lambda logprobs: (logprobs, {"loss:sum": logprobs}), "must be named"),
        (lambda logprobs: (logprobs, {"custom/X:mean": logprobs}), "must be named"),
        (lambda logprobs: (logprobs, {"custom/x:max": logprobs}), "must be named"),
        (lambda logprobs: (logprobs, {"custom/x:sum": 1}), "must be a torch.Tensor"),
        (lambda logprobs: (logprobs + torch.ones(1), {}), "captures a tensor"),
        (lambda logprobs: (logprobs.unknown(), {}), "Tensor method"),
        (lambda logprobs: (logprobs.add_(1), {}), "add_"),
        (lambda logprobs: (torch.rand_like(logprobs), {}), "only call"),
        (lambda logprobs: (logprobs.data.sum(), {}), "attribute"),
        (lambda logprobs: (logprobs.to("cpu"), {}), "devices"),
        (lambda logprobs: (logprobs.item(), {}), "item"),
        (lambda logprobs: (logprobs.tolist(), {}), "tolist"),
        (lambda logprobs: (logprobs.numpy(), {}), "numpy"),
        (lambda logprobs: (logprobs.backward(), {}), "backward"),
        (lambda logprobs, sampler_support_counts: (logprobs.sum() + sampler_support_counts, {}), "reserved"),
        (lambda logprobs, logprob_mask_tokens: (logprobs.sum() + logprob_mask_tokens, {}), "reserved"),
    ],
)
def test_invalid_loss(fn: Any, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        sdk.trace_loss(fn, {"logprobs": 1}, "s")


def test_module_and_external_call_rejected() -> None:
    class Loss(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.activation = torch.nn.ReLU()

        def forward(self, logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
            return self.activation(logprobs).sum(), {}

    with pytest.raises(ValueError, match="calls module"):
        sdk.trace_loss(Loss(), {"logprobs": 1}, "s")
    with pytest.raises(ValueError, match="only call"):
        sdk.trace_loss(lambda logprobs: (external_function(logprobs).sum(), {}), {"logprobs": 1}, "s")


def test_invalid_ranks() -> None:
    for ranks in ({"logprobs": 0, "scale": 1}, {"logprobs": 1, "scale": 3}, {"logprobs": 1, "scale": 1, "extra": 1}):
        with pytest.raises(ValueError):
            sdk.trace_loss(weighted, ranks, "s")


def test_local_loss_must_be_scalar() -> None:
    handle = sdk.trace_loss(lambda logprobs: (logprobs, {}), {"logprobs": 1}, "s")
    datum = sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2]})
    with pytest.raises(ValueError, match="scalar loss"):
        sdk.run_loss_handle(handle, [datum], [torch.ones(1)])


def test_packaged_operator_list_matches_coordinator() -> None:
    sdk_root = Path(__file__).resolve().parents[1]
    protocol = sdk_root.parent.parent / "serving/k8s/trainer-coordinator/protocol/custom_loss_ops.json"
    if protocol.is_file():
        packaged = sdk_root / "training/sdk/_core/lib/public_interfaces/custom_loss_ops.json"
        assert packaged.read_bytes() == protocol.read_bytes()


def test_graph_wire() -> None:
    def sliced(logprobs: torch.Tensor, /) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        x = torch.nn.functional.log_softmax(logprobs[..., 1:], dim=-1, dtype=torch.float32)
        return (x.clamp(min=-math.inf) / math.sqrt(2)).sum(), {"custom/a.b-c:sum": x.mean()}

    handle = sdk.trace_loss(sliced, {"logprobs": 2}, "s")
    graph = sdk.encode_graph(handle)
    nodes = {n.target: n for n in graph.nodes}
    assert nodes["operator.getitem"].args == [
        {"ref": "logprobs"},
        {"tuple": [{"ellipsis": True}, {"slice": [1, None, None]}]},
    ]
    assert nodes["torch.nn.functional.log_softmax"].kwargs["dtype"] == {"dtype": "float32"}
    assert nodes["clamp"].kwargs == {"min": {"float": "-inf"}}
    assert "custom/a.b-c:sum" in nodes["output"].args[0]["tuple"][1]["dict"]
    for arg, tag, value in [
        (torch.strided, "layout", "strided"),
        (torch.contiguous_format, "memory_format", "contiguous_format"),
        (math.nan, "float", "nan"),
    ]:
        assert _encode_arg(arg) == {tag: value}
    with pytest.raises(ValueError, match="literal devices"):
        _encode_arg(torch.device("cpu"))
    with pytest.raises(ValueError, match="dtype"):
        _encode_arg(torch.complex64)
    norm = sdk.trace_loss(lambda logprobs: (torch.linalg.norm(logprobs.T), {}), {"logprobs": 2}, "s")
    assert [n.target for n in sdk.encode_graph(norm).nodes] == [
        "logprobs",
        "builtins.getattr",
        "torch.linalg.norm",
        "output",
    ]
    request = codec.encode_create_custom_loss(3, handle.name, handle.inputs, graph)
    decoded = pb.CreateCustomLossRequest.FromString(request.SerializeToString())
    assert decoded.custom_loss_seq_id == 3 and decoded.name == "sliced"
    assert decoded.inputs[0] == pb.CustomLossInput(name="logprobs", rank=2)
    assert decoded.graph.format == 1
    encoded = {n.target: n for n in decoded.graph.nodes}
    assert encoded["operator.getitem"].args[0].map_value.values["ref"].string_value == "logprobs"
    assert encoded["clamp"].kwargs["min"].map_value.values["float"].string_value == "-inf"
    assert codec.decode_create_custom_loss(pb.CreateCustomLossResponse(loss_id="id")).loss_id == "id"
    with pytest.raises(ValueError, match="empty loss_id"):
        codec.decode_create_custom_loss(pb.CreateCustomLossResponse())


def test_scalar_and_capabilities() -> None:
    for shape in ([], None, [1]):
        tensor = pb.Tensor()
        codec.encode_tensor(sdk.TensorData([1.5], "float32", shape), tensor)
        assert tensor.is_scalar == (shape == [])
        assert codec.decode_tensor(pb.Tensor.FromString(tensor.SerializeToString())).shape == shape
    caps = pb.LossCapabilities(supports_custom_loss_graph=True)
    assert codec.decode_get_info(pb.GetInfoResponse(model_id="m", loss_capabilities=caps)).supports_custom_loss_graph
    assert codec.decode_server_capabilities(
        pb.ServerCapabilities(supports_custom_loss_graph=True)
    ).supports_custom_loss_graph
    result = pb.FutureResponse(create_model=pb.CreateModelResult(loss_capabilities=caps))
    assert codec.decode_future_result(
        result, types.CreateModelResponse, {codec.MODEL_ID_HEADER: "m"}
    ).supports_custom_loss_graph


@pytest.fixture
def service() -> sdk.FiretitanServiceClient:
    holder = InternalClientHolder.__new__(InternalClientHolder)

    def submit(coro: Any) -> AwaitableConcurrentFuture[Any]:
        future = Future()
        try:
            future.set_result(asyncio.run(coro))
        except Exception as exc:
            future.set_exception(exc)
        return AwaitableConcurrentFuture(future)

    holder.run_coroutine_threadsafe = submit
    holder._session_id = "s"
    holder._wire_state = WireState(wire="v2")
    holder._training_client_lock = threading.Lock()
    holder._custom_loss_keys = {}
    holder._custom_loss_seq_counter = 0
    holder._telemetry = None
    holder.aclient = Mock(return_value=nullcontext(Mock(post=AsyncMock())))
    client = sdk.FiretitanServiceClient.__new__(sdk.FiretitanServiceClient)
    client.holder = holder
    return client


async def test_async_upload(service: sdk.FiretitanServiceClient) -> None:
    holder = service.holder
    del holder.run_coroutine_threadsafe
    holder._loop = asyncio.get_running_loop()
    with holder.aclient(None) as http:
        http.post.return_value = httpx.Response(
            200,
            content=pb.CreateCustomLossResponse(loss_id="async").SerializeToString(),
            headers={"content-type": "application/x-protobuf"},
        )
    handle = await service.create_custom_loss_async(weighted, {"logprobs": 1, "scale": 0})
    assert handle.loss_id == "async"
    assert holder.allocate_custom_loss_seq_id() == 1


def test_upload_and_single_pass(service: sdk.FiretitanServiceClient) -> None:
    with service.holder.aclient(None) as http:
        http.post.return_value = httpx.Response(
            200,
            content=pb.CreateCustomLossResponse(loss_id="id").SerializeToString(),
            headers={"content-type": "application/x-protobuf"},
        )
    handle = service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}).result()
    assert handle.loss_id == "id"
    assert http.post.call_args.args == ("/api/v2/create_custom_loss",)
    assert http.post.call_args.kwargs["options"]["headers"]["X-Fireworks-Training-Session"] == "s"
    assert pb.CreateCustomLossRequest.FromString(http.post.call_args.kwargs["body"]).custom_loss_seq_id == 0
    # Creating the same loss again returns the existing handle without another upload.
    assert service.create_custom_loss(weighted, {"scale": 0, "logprobs": 1}).result() == handle
    http.post.assert_called_once()
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    client.forward = Mock()
    client.forward_backward = Mock()
    data = [sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2], "scale": torch.tensor(2.0)})]
    with pytest.raises(ValueError, match="different session"):
        client.forward_backward_custom(data, replace(handle, session_id="other"))
    assert client.forward_backward_custom(data, handle) is client.forward_backward.return_value
    client.forward.assert_not_called()
    client.forward_backward.assert_called_once_with(data, "custom", {"loss_id": "id"})


def test_invalid_graph_is_not_a_fallback(service: sdk.FiretitanServiceClient) -> None:
    with service.holder.aclient(None) as http:
        response = httpx.Response(400, request=httpx.Request("POST", "https://example.org"))
        http.post.side_effect = sdk.APIStatusError("invalid graph", response, None)
    for _ in range(2):
        with pytest.raises(sdk.APIStatusError, match="invalid graph"):
            service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}).result()
    assert http.post.await_count == 2


@pytest.mark.parametrize("status", [400, 404, 405, 415, 422])
def test_upload_errors(service: sdk.FiretitanServiceClient, status: int, caplog: pytest.LogCaptureFixture) -> None:
    content = b'{"detail":"not found"}' if status in (404, 405, 415) else b""
    with service.holder.aclient(None) as http:
        response = httpx.Response(status, content=content, request=httpx.Request("POST", "https://example.org"))
        http.post.side_effect = sdk.APIStatusError(
            "trainer does not support server-side custom loss graphs", response, None
        )
    future = service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0})
    if status == 422:
        with pytest.raises(sdk.APIStatusError):
            future.result()
    else:
        with caplog.at_level("WARNING"):
            assert future.result().loss_id is None
        assert "client-side fallback" in caplog.text


def test_non_json_404_does_not_fall_back(service: sdk.FiretitanServiceClient) -> None:
    # A proxy/ingress 404 HTML page is not a trainer "unsupported" answer.
    with service.holder.aclient(None) as http:
        response = httpx.Response(
            404, content=b"<html>not found</html>", request=httpx.Request("POST", "https://example.org")
        )
        http.post.side_effect = sdk.APIStatusError("proxy error", response, None)
    with pytest.raises(sdk.APIStatusError, match="proxy error"):
        service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}).result()


def completed(output: sdk.ForwardBackwardOutput) -> AwaitableConcurrentFuture[sdk.ForwardBackwardOutput]:
    future = Future()
    future.set_result(output)
    return AwaitableConcurrentFuture(future)


def test_local_fallback(service: sdk.FiretitanServiceClient) -> None:
    service.holder._wire_state = WireState(wire="v1")
    handle = service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}).result()
    assert handle.loss_id is None
    service.holder.aclient.assert_not_called()
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    data = [
        sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2], "scale": torch.tensor(scale)})
        for scale in (2.0, 4.0)
    ]
    outputs = [{"logprobs": sdk.TensorData([-1.0], "float32")}] * 2
    client.forward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", outputs)))
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 7.0})))
    result = client.forward_backward_custom(data, handle).result()
    assert result.metrics == {
        "loss:sum": 6.0,
        "surrogate_loss:sum": 7.0,
        "custom/nll:sum": 6.0,
        "custom/scale:mean": 3.0,
    }
    assert all(set(d.loss_fn_inputs) == {"target_tokens", "weights"} for d in client.forward.call_args.args[0])
    backward, fn, config = client.forward_backward.call_args.args
    assert fn == "cross_entropy" and config is None
    assert [d.loss_fn_inputs["weights"].data for d in backward] == [[2.0], [4.0]]
    precomputed = sdk.ForwardBackwardOutput("test", outputs)
    client.forward_backward.return_value = completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 7.0}))
    reused = client.forward_backward_custom(data, handle, precomputed_forward=precomputed).result()
    assert reused.metrics == result.metrics
    client.forward.assert_called_once()


def test_custom_loss_accepts_none_loss_type_input(service: sdk.FiretitanServiceClient) -> None:
    handle = replace(sdk.trace_loss(weighted, {"logprobs": 1, "scale": 0}, "s"), loss_id="loss-1")
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 1.0})))
    data = [sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2], "scale": torch.tensor(2.0)})]
    result = client.forward_backward_custom(data, handle, loss_type_input=None).result()
    assert result.metrics["loss:sum"] == 1.0


def test_local_fallback_accepts_detached_loss(service: sdk.FiretitanServiceClient) -> None:
    service.holder._wire_state = WireState(wire="v1")

    def detached(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return logprobs.detach().sum(), {}

    handle = service.create_custom_loss(detached, {"logprobs": 1}).result()
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    data = [sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2]})]
    outputs = [{"logprobs": sdk.TensorData([-1.0], "float32")}]
    client.forward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", outputs)))
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 7.0})))
    result = client.forward_backward_custom(data, handle).result()
    assert result.metrics == {"loss:sum": -1.0, "surrogate_loss:sum": 7.0}
    backward, fn, config = client.forward_backward.call_args.args
    assert fn == "cross_entropy" and config is None
    assert backward[0].loss_fn_inputs["weights"].data == [0.0]


def test_registered_handle_reuses_precomputed_forward(service: sdk.FiretitanServiceClient) -> None:
    service.holder._wire_state = WireState(wire="v1")
    handle = service.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}).result()
    handle = replace(handle, loss_id="loss-1")
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    data = [sdk.Datum(sdk.ModelInput.from_ints([1]), {"target_tokens": [2], "scale": torch.tensor(2.0)})]
    precomputed = sdk.ForwardBackwardOutput("test", [{"logprobs": sdk.TensorData([-1.0], "float32")}])
    client.forward = Mock()
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 7.0})))
    result = client.forward_backward_custom(data, handle, precomputed_forward=precomputed).result()
    assert result.metrics["loss:sum"] == 2.0
    client.forward.assert_not_called()
    assert client.forward_backward.call_args.args[1] == "cross_entropy"


def test_local_fallback_computes_gradients_under_no_grad_and_keeps_dense_2d_weights(
    service: sdk.FiretitanServiceClient,
) -> None:
    service.holder._wire_state = WireState(wire="v1")

    def sparse_2d(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        # Sparse gradient on a 2D [T, K] tensor (many zeros) must stay dense for v2 codec.
        return -(logprobs[0, 0]), {}

    handle = service.create_custom_loss(sparse_2d, {"logprobs": 2}).result()
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    targets = sdk.TensorData(data=[1, 2, 3, 4, 5, 6], dtype="int64", shape=[3, 2])
    data = [sdk.Datum(sdk.ModelInput.from_ints([1, 2, 3]), {"target_tokens": targets})]
    outputs = [{"logprobs": sdk.TensorData(data=[-1.0] * 6, dtype="float32", shape=[3, 2])}]
    client.forward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", outputs)))
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 1.0})))
    with torch.no_grad():
        result = client.forward_backward_custom(data, handle).result()
    assert result.metrics["loss:sum"] == 1.0
    backward = client.forward_backward.call_args.args[0]
    weights = backward[0].loss_fn_inputs["weights"]
    assert isinstance(weights, sdk.TensorData)
    assert weights.shape == [3, 2]
    assert weights.data == [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]


def test_trace_loss_rejects_mutating_and_operator_hazards(service: sdk.FiretitanServiceClient) -> None:
    def inplace_kw(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return F.relu(logprobs, inplace=True).sum(), {}

    def inplace_pos(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return F.relu(logprobs, True).sum(), {}

    def out_kw(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return torch.neg(logprobs, out=logprobs).sum(), {}

    def to_bool(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return logprobs.to(True).sum(), {}

    for bad in (inplace_kw, inplace_pos, out_kw, to_bool):
        with pytest.raises(ValueError):
            service.create_custom_loss(bad, {"logprobs": 1})

    # Datum bool list on unknown custom key raises ValueError instead of KeyError.
    with pytest.raises(ValueError, match="Unsupported non-numeric list"):
        sdk.Datum(sdk.ModelInput.from_ints([1, 2]), {"target_tokens": [1, 2], "my_mask": [True, False]})


def test_managed_service_client_delegates_create_custom_loss() -> None:
    managed = sdk.FiretitanServiceClient.__new__(sdk.FiretitanServiceClient)
    managed._managed_handle = None
    with pytest.raises(RuntimeError, match="create_training_client first"):
        managed.create_custom_loss(weighted, {"logprobs": 1, "scale": 0})
    delegate = Mock()
    delegate.holder = Mock()
    managed._managed_handle = SimpleNamespace(service_client=delegate)
    with patch.object(CoreServiceClient, "create_custom_loss", return_value="future") as mock_create:
        assert managed.create_custom_loss(weighted, {"logprobs": 1, "scale": 0}) == "future"
        mock_create.assert_called_once_with(delegate, weighted, {"logprobs": 1, "scale": 0})


@pytest.mark.filterwarnings("ignore:Sparse CSR tensor support is in beta state")
@pytest.mark.filterwarnings("ignore:Sparse invariant checks are implicitly disabled")
def test_local_fallback_masks_ignored_targets_and_handles_sparse_2d_targets(
    service: sdk.FiretitanServiceClient,
) -> None:
    service.holder._wire_state = WireState(wire="v1")

    def neg_sum(logprobs: torch.Tensor) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        return -logprobs.sum(), {}

    handle = service.create_custom_loss(neg_sum, {"logprobs": 2}).result()
    client = sdk.FiretitanTrainingClient(service.holder, 0, "m")
    # 2D target_tokens with -100 ignored positions and mostly zeros -> auto-CSR in Datum.
    raw_targets = torch.zeros((4, 8), dtype=torch.int64)
    raw_targets[0, 0] = -100
    raw_targets[1, 2] = 5
    datum = sdk.Datum(sdk.ModelInput.from_ints([1, 2, 3, 4]), {"target_tokens": raw_targets})
    assert datum.loss_fn_inputs["target_tokens"].sparse_crow_indices is not None
    outputs = [{"logprobs": sdk.TensorData(data=[-1.0] * 32, dtype="float32", shape=[4, 8])}]
    client.forward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", outputs)))
    client.forward_backward = Mock(return_value=completed(sdk.ForwardBackwardOutput("test", [], {"loss:sum": 1.0})))
    client.forward_backward_custom([datum], handle).result()
    backward = client.forward_backward.call_args.args[0]
    weights = backward[0].loss_fn_inputs["weights"].to_numpy()
    assert weights.shape == (4, 8)
    assert weights[0, 0] == 0.0
    assert weights[1, 2] == 1.0

    # Oversized sparse CSR is rejected before allocation on v2.
    huge_sparse = sdk.TensorData(
        data=[1.0],
        dtype="float32",
        shape=[100_000, 100_000],
        sparse_crow_indices=[0] + [1] * 100_000,
        sparse_col_indices=[0],
    )
    with pytest.raises(codec.V2UnsupportedError, match="exceeds v2 limit"):
        codec.encode_tensor(huge_sparse, pb.Tensor())
