"""Trace per-datum tensor losses for execution on the trainer or locally."""

from __future__ import annotations

import re
import json
import math
import hashlib
import inspect
import builtins
import operator
from typing import TYPE_CHECKING, Any, Mapping, Callable, Sequence, Concatenate
from pathlib import Path
from dataclasses import field, dataclass

from fireworks.training.sdk._core._utils import lru_cache

if TYPE_CHECKING:
    import torch
    import torch.fx

    from fireworks.training.sdk import types

PerDatumLossFn = Callable[Concatenate["torch.Tensor", ...], tuple["torch.Tensor", Mapping[str, "torch.Tensor"]]]


# The standalone SDK ships the coordinator's protocol/custom_loss_ops.json.
@lru_cache(maxsize=1)
def _rules() -> dict[str, Any]:
    return json.loads(Path(__file__).with_name("custom_loss_ops.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _function_names() -> dict[Callable[..., Any], str]:
    # lazy: torch is optional. FX can report private C names for public torch functions.
    import torch

    modules = {"builtins": builtins, "operator": operator, "math": math, "torch": torch}
    names = {}
    for target in _rules()["allowed_functions"]:
        module, path = target.split(".", 1)
        try:
            function = operator.attrgetter(path)(modules[module])
        except AttributeError:
            # Some functions are unavailable on older torch versions.
            continue
        names.setdefault(function, target)
    return names


@dataclass(frozen=True)
class LossHandle:
    """A session-scoped traced loss. A missing loss_id selects local execution."""

    name: str
    inputs: tuple[types.CustomLossInput, ...]
    session_id: str
    graph: torch.fx.GraphModule = field(repr=False, compare=False)
    loss_id: str | None = None

    @property
    def key(self) -> str:
        return hashlib.sha256((self.name + "\0" + self.graph.code + repr(self.inputs)).encode()).hexdigest()

    @property
    def input_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.inputs[1:])


def trace_loss(fn: PerDatumLossFn, input_ranks: Mapping[str, types.CustomLossInputRank], session_id: str) -> LossHandle:
    """Validate the function signature and trace a tensor-only computation."""
    # lazy: torch is optional and types re-exports LossHandle.
    import torch.fx

    from fireworks.training.sdk import types

    name = getattr(fn, "__name__", type(fn).__name__)
    rules = _rules()
    if not name or len(name.encode()) > rules["max_name_len"]:
        raise ValueError("Invalid custom loss name")
    params = inspect.signature(fn.forward if isinstance(fn, torch.nn.Module) else fn).parameters
    if next(iter(params), None) != "logprobs":
        raise ValueError(f"{name} must take logprobs as its first parameter")
    if len(params) > rules["max_inputs"]:
        raise ValueError(f"{name} takes at most {rules['max_inputs']} inputs including logprobs")
    for key, param in params.items():
        if not re.fullmatch(rules["input_name_pattern"], key):
            raise ValueError(f"{key!r} must be a lowercase input name of at most 64 characters")
        if key in ("sampler_support_counts", "logprob_mask_tokens"):
            raise ValueError(f"{key!r} is a reserved custom loss input name")
        if param.kind not in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD):
            raise ValueError(f"{key} must be a plain positional parameter")
        if param.default is not param.empty:
            raise ValueError(f"{key} has a default, all inputs are required")
    if set(input_ranks) != set(params):
        raise ValueError(
            f"input_ranks must give a rank for each parameter of {name}: {list(params)}, got {list(input_ranks)}"
        )
    for key, rank in input_ranks.items():
        if type(rank) is not int or rank not in (0, 1, 2):
            raise ValueError(f"{key} rank must be 0, 1 or 2")
    if input_ranks["logprobs"] == 0:
        raise ValueError("logprobs has rank 1 ([T]) or 2 ([T, K])")
    if "target_tokens" in input_ranks and input_ranks["target_tokens"] != input_ranks["logprobs"]:
        raise ValueError("target_tokens input rank must match logprobs")
    inputs = tuple(types.CustomLossInput(name=key, rank=input_ranks[key]) for key in params)
    try:
        graph = torch.fx.symbolic_trace(fn)
    except Exception as exc:
        # FX also propagates exceptions from the user function during tracing.
        raise ValueError(f"{name} cannot be traced by torch.fx: {exc}") from exc

    if len(graph.graph.nodes) > rules["max_nodes"]:
        raise ValueError("Too many custom loss nodes")
    inplace_positions = {"relu": 1, "relu6": 1, "silu": 1, "leaky_relu": 2, "hardtanh": 3, "threshold": 3}
    # FX represents tensors, metadata and tuples of tensors with the same Node type.
    metadata: set[torch.fx.Node] = set()
    tensor_tuples: set[torch.fx.Node] = set()
    for node in graph.graph.nodes:
        target = node.target
        if len(node.name.encode()) > rules["max_name_len"]:
            raise ValueError("Custom loss node name is too long")
        if node.kwargs.get("out") is not None or node.kwargs.get("inplace", False) is not False:
            raise ValueError(f"Mutating custom loss operations are unsupported in {name} node {node.name}")
        if "device" in node.kwargs and not isinstance(node.kwargs["device"], torch.fx.Node):
            raise ValueError("Custom losses cannot specify literal devices")
        if node.op == "call_function":
            if target not in _function_names():
                raise ValueError(f"{name} node {node.name} may only call supported functions, got {target}")
            target_name = _function_names()[target]
            op = target_name.removeprefix("torch.")
            if (
                target_name.startswith(("operator.", "math."))
                and target_name != "operator.getitem"
                and any(isinstance(arg, (str, list, tuple)) for arg in node.args)
            ):
                raise ValueError("Custom loss arithmetic does not support sequences")
            if target_name in ("operator.pow", "operator.lshift", "operator.rshift") and len(node.args) == 2:
                base, exponent = node.args
                if (
                    isinstance(base, int)
                    and isinstance(exponent, int)
                    and abs(exponent) > (64 if target_name == "operator.pow" else 63)
                ):
                    raise ValueError("Custom loss integer exponent or shift exceeds limit")
            if target is getattr and (
                len(node.args) != 2 or node.args[1] not in rules["allowed_getattr_attrs"] or node.kwargs
            ):
                raise ValueError(f"Unsupported tensor attribute in {name}")
            if (
                target_name in ("torch.norm", "torch.nn.functional.normalize")
                and len(node.args) > 4
                and node.args[4] is not None
            ):
                raise ValueError("Custom loss cannot specify an output buffer")
            pos = inplace_positions.get(target_name.removeprefix("torch.nn.functional."))
            if pos is not None and len(node.args) > pos and node.args[pos] is not False:
                raise ValueError(f"In-place custom loss operations are unsupported in {name} node {node.name}")
        elif node.op == "call_method":
            if target not in rules["allowed_methods"]:
                raise ValueError(f"Unsupported torch.Tensor method {target!r} in {name} node {node.name}")
            op = str(target)
            receiver = node.args[0] if node.args else None
            if not isinstance(receiver, torch.fx.Node) or receiver in metadata or receiver in tensor_tuples:
                raise ValueError(f"Custom loss method {target!r} requires a tensor in {name} node {node.name}")
            if target == "to" and (
                "device" in node.kwargs
                or ("tensor" in node.kwargs and not isinstance(node.kwargs["tensor"], (torch.fx.Node, torch.dtype)))
                or (len(node.args) > 1 and not isinstance(node.args[1], (torch.fx.Node, torch.dtype)))
            ):
                raise ValueError("Custom losses cannot move tensors between devices")
        elif node.op == "call_module":
            raise ValueError(f"{name} calls module {target}, use torch.nn.functional instead")
        elif node.op == "get_attr":
            raise ValueError(f"{name} captures a tensor {target}, pass it as an input")
        else:
            if node.op == "output":
                _check_output(name, node.args[0])
            continue

        if op == "gather" and node.kwargs.get("sparse_grad", False) is not False:
            raise ValueError("gather does not support sparse_grad")
        if op in ("dim", "ndim", "ndimension", "numel", "size") or op.startswith("math."):
            metadata.add(node)
        elif target is getattr and node.args[1] != "T":
            metadata.add(node)
        elif target is operator.getitem and isinstance(node.args[0], torch.fx.Node):
            source, index = node.args
            if source in metadata:
                metadata.add(node)
            elif source in tensor_tuples and isinstance(index, slice):
                tensor_tuples.add(node)
        elif op.startswith("operator.") and all(arg in metadata for arg in node.all_input_nodes):
            metadata.add(node)
        elif op in ("chunk", "split", "unbind", "sort", "topk", "linalg.slogdet", "linalg.svd"):
            tensor_tuples.add(node)
        elif op in ("min", "max") and ("dim" in node.kwargs or (len(node.args) > 1 and isinstance(node.args[1], int))):
            tensor_tuples.add(node)
        elif target is torch.where and len(node.args) + len(node.kwargs) == 1:
            tensor_tuples.add(node)
    return LossHandle(name, inputs, session_id, graph)


def _check_output(name: str, output: Any) -> None:
    # lazy: torch is optional.
    from torch.fx import Node

    if not isinstance(output, (tuple, list)) or len(output) != 2:
        raise ValueError(f"{name} must return (loss, metrics)")
    loss, metrics = output
    if not isinstance(loss, Node):
        raise ValueError(f"{name} must return its loss as a torch.Tensor")
    if not isinstance(metrics, dict):
        raise ValueError(f"{name} must return its metrics as a dict")
    if len(metrics) > _rules()["max_metrics"]:
        raise ValueError("Too many custom loss metrics")
    for key, value in metrics.items():
        if not isinstance(key, str) or not re.fullmatch(_rules()["metric_key_pattern"], key):
            raise ValueError(f"metric {key!r} must be named custom/<name>:sum or custom/<name>:mean")
        if not isinstance(value, Node):
            raise ValueError(f"metric {key!r} must be a torch.Tensor")


def check_loss_inputs(handle: LossHandle, data: Sequence[types.Datum]) -> None:
    """Match the logprob rank to target_tokens and other ranks to named inputs."""
    for index, datum in enumerate(data):
        for position, item in enumerate(handle.inputs):
            key = item.name if position else "target_tokens"
            if key not in datum.loss_fn_inputs:
                raise ValueError(f"datum[{index}] has no loss_fn_inputs[{key!r}] for loss {handle.name}")
            shape = datum.loss_fn_inputs[key].shape
            rank = 1 if shape is None else len(shape)
            if rank != item.rank:
                raise ValueError(
                    f"datum[{index}] loss_fn_inputs[{key!r}] has rank {rank}, "
                    f"but {handle.name} declared {item.name} with rank {item.rank}"
                )


def encode_graph(handle: LossHandle) -> types.CustomLossGraph:
    """Encode FX nodes in dependency order with public operator names."""
    # lazy: types re-exports LossHandle.
    from fireworks.training.sdk import types

    nodes = []
    for node in handle.graph.graph.nodes:
        target = str(node.target)
        if node.op == "call_function":
            target = _function_names()[node.target]
        nodes.append(
            types.CustomLossNode(
                op=node.op,
                name=node.name,
                target=target,
                args=[_encode_arg(arg) for arg in node.args],
                kwargs={k: _encode_arg(v) for k, v in node.kwargs.items()},
            )
        )
    return types.CustomLossGraph(nodes=nodes)


def _encode_arg(arg: Any) -> Any:
    # lazy: torch is optional.
    import torch.fx

    if isinstance(arg, torch.fx.Node):
        return {"ref": arg.name}
    if isinstance(arg, float) and not math.isfinite(arg):
        return {"float": str(arg)}
    if arg is None or isinstance(arg, (bool, int, float, str)):
        return arg
    if isinstance(arg, list):
        return [_encode_arg(value) for value in arg]
    if isinstance(arg, tuple):
        return {"tuple": [_encode_arg(value) for value in arg]}
    if isinstance(arg, dict) and all(isinstance(k, str) for k in arg):
        return {"dict": {k: _encode_arg(v) for k, v in arg.items()}}
    if isinstance(arg, slice):
        return {"slice": [_encode_arg(v) for v in (arg.start, arg.stop, arg.step)]}
    if arg is Ellipsis:
        return {"ellipsis": True}
    if isinstance(arg, torch.device):
        raise ValueError("Custom losses cannot specify literal devices")
    if isinstance(arg, (torch.dtype, torch.layout, torch.memory_format)):
        tag = type(arg).__name__
        value = str(arg).removeprefix("torch.")
        if value not in _rules()[f"allowed_{tag}s"]:
            raise ValueError(f"Unsupported custom loss {tag}: {value}")
        return {tag: value}
    raise ValueError(f"Cannot encode custom loss argument of type {type(arg).__name__}")


def run_loss_handle(
    handle: LossHandle, data: Sequence[types.Datum], logprobs_list: Sequence[torch.Tensor]
) -> tuple[torch.Tensor, dict[str, float]]:
    """Sum differentiable losses and reduce detached metrics across datums."""
    # lazy: torch is optional.
    import torch

    total = None
    metrics: dict[str, float] = {}
    for datum, logprobs in zip(data, logprobs_list, strict=True):
        inputs = [datum.loss_fn_inputs[key].to_torch().to(device=logprobs.device) for key in handle.input_names]
        loss, values = handle.graph(logprobs, *inputs)
        if not isinstance(loss, torch.Tensor):
            raise ValueError(f"{handle.name} must return its loss as a torch.Tensor")
        if loss.ndim != 0:
            raise ValueError(f"{handle.name} must return a scalar loss, got shape {tuple(loss.shape)}")
        total = loss if total is None else total + loss
        for key, value in values.items():
            if not isinstance(value, torch.Tensor):
                raise ValueError(f"{handle.name} metric {key!r} must be a torch.Tensor")
            if value.ndim != 0:
                raise ValueError(f"{handle.name} metric {key!r} must be a scalar tensor, got shape {tuple(value.shape)}")
            metrics[key] = metrics.get(key, 0.0) + float(value.detach().item())
    if total is None:
        raise ValueError("A custom loss requires at least one datum")
    for key in metrics:
        if key.endswith(":mean"):
            metrics[key] /= len(data)
    return total, metrics
