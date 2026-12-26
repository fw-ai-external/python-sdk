"""Map public SDK types to Training API v2 messages and back.

Tensors travel as raw little-endian bytes taken straight from the numpy buffer
behind ``TensorData`` and come back through ``np.frombuffer``; no tensor ever
passes through a Python list. Routing, model, request and session IDs are
headers (see ``transport``), so no encoder here writes them into a body.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping, Iterable, Sequence
from datetime import datetime, timezone

import httpx
import numpy as np
import orjson
from pydantic import TypeAdapter

from fireworks.training.sdk import types
from fireworks.training.sdk._wire import training_v2_pb2 as pb
from fireworks.training.sdk.routing import RoutingReferences, validate_rollout_tokens_references
from fireworks.training.sdk.decision import SamplerCheckpointMetadata

__all__ = [
    "V2UnsupportedError",
    "decode_checkpoint_list",
    "decode_create_session",
    "decode_future_result",
    "decode_create_custom_loss",
    "decode_get_info",
    "decode_server_capabilities",
    "decode_tensor",
    "decode_training_result",
    "encode_create_custom_loss",
    "encode_create_model",
    "encode_create_session",
    "encode_load_adapter",
    "encode_load_weights",
    "encode_optim_step",
    "encode_save_weights",
    "encode_save_weights_for_sampler",
    "encode_telemetry",
    "encode_tensor",
    "encode_training_request",
    "encode_weight_sync",
]

_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1

_MAX_GRAPH_BYTES = 64 * 1024
_MAX_STRING_BYTES = 4096
_MAX_CONTAINER_LEN = 256
_MAX_ARG_DEPTH = 32

# Public dtype name -> (wire enum, little-endian numpy dtype).
_TENSOR_DTYPES: dict[str, tuple[int, np.dtype[Any]]] = {
    "int64": (pb.DTYPE_INT64, np.dtype("<i8")),
    "float32": (pb.DTYPE_FLOAT32, np.dtype("<f4")),
}
_WIRE_TENSOR_DTYPES: dict[int, tuple[types.TensorDtype, np.dtype[Any]]] = {
    pb.DTYPE_INT64: ("int64", np.dtype("<i8")),
    pb.DTYPE_FLOAT32: ("float32", np.dtype("<f4")),
}

_SEVERITIES: dict[str, int] = {
    "DEBUG": pb.SEVERITY_DEBUG,
    "INFO": pb.SEVERITY_INFO,
    "WARNING": pb.SEVERITY_WARNING,
    "ERROR": pb.SEVERITY_ERROR,
    "CRITICAL": pb.SEVERITY_CRITICAL,
}
# A done create_model future names the new model in this header, not the body.
MODEL_ID_HEADER = "X-Fireworks-Model-Id"


class V2UnsupportedError(ValueError):
    """The request uses something Training API v2 cannot express."""


def check_rollout_wire_support(
    data: Sequence[types.Datum],
    *,
    wire: str,
    supports_rollout_tokens_references: bool,
) -> None:
    """Reject rollout_tokens_references and scalar Datum.advantage on unsupported wires/trainers."""
    has_rollout_refs = any(getattr(datum.model_input, "rollout_tokens_references", None) is not None for datum in data)
    has_scalar_advantage = any(getattr(datum, "advantage", None) is not None for datum in data)
    if not has_rollout_refs and not has_scalar_advantage:
        return
    if wire != "v2":
        raise ValueError("rollout_tokens_references and scalar Datum.advantage require Training API v2")
    if not supports_rollout_tokens_references:
        if has_rollout_refs:
            raise ValueError(
                "Trainer does not advertise rollout_tokens_references support; "
                "enable rollout references on the trainer or pass inline tokens"
            )
        raise ValueError(
            "Trainer does not advertise rollout_tokens_references support (required for scalar Datum.advantage); "
            "pass per-token loss_fn_inputs['advantages'] instead"
        )


def check_training_data(data: Sequence[types.Datum]) -> None:
    """Reject datums v2 cannot carry before a sequence ID is reserved: a reserved ID that is never sent fails every
    later call on the model."""
    for datum in data:
        model_input = datum.model_input
        if getattr(model_input, "top_sampling_references", None) is not None:
            raise V2UnsupportedError("top_sampling_references are not supported by this trainer")
        rollout_refs = getattr(model_input, "rollout_tokens_references", None)
        if rollout_refs is not None:
            validate_rollout_tokens_references(rollout_refs, has_chunks=bool(model_input.chunks))
        advantage = getattr(datum, "advantage", None)
        if advantage is not None:
            if isinstance(advantage, bool) or not isinstance(advantage, (int, float, np.floating, np.integer)):
                raise TypeError(f"Datum.advantage must be a float, got {type(advantage).__name__}")
            if "advantages" in datum.loss_fn_inputs:
                raise ValueError("Datum cannot specify both scalar advantage and loss_fn_inputs['advantages']")
        for chunk in model_input.chunks:
            if not isinstance(chunk, _SUPPORTED_CHUNKS):
                raise _unsupported_chunk(chunk)
        for tensor in datum.loss_fn_inputs.values():
            _wire_dtype(tensor)


# ---------------------------------------------------------------- tensors


_MAX_SPARSE_DENSE_ELEMENTS = 64 * 1024 * 1024


def _validate_sparse_csr(tensor: types.TensorData) -> tuple[int, int] | None:
    """Validate CSR metadata without allocating a dense copy; return (rows, cols) if sparse."""
    crow, col = tensor.sparse_crow_indices, tensor.sparse_col_indices
    if crow is None and col is None:
        return None
    shape = tensor.shape
    if crow is None or col is None or shape is None or len(shape) != 2:
        raise V2UnsupportedError("Malformed sparse CSR TensorData: sparse tensors must be 2-D with both index arrays")
    rows, cols = int(shape[0]), int(shape[1])
    if rows < 0 or cols < 0 or rows * cols > _MAX_SPARSE_DENSE_ELEMENTS:
        raise V2UnsupportedError(
            f"Sparse CSR TensorData dense size {rows}x{cols} exceeds v2 limit ({_MAX_SPARSE_DENSE_ELEMENTS} elements)"
        )
    values_len = int(tensor._numpy.size)
    crow_arr = np.asarray(crow, dtype=np.int64)
    col_arr = np.asarray(col, dtype=np.int64)
    if (
        crow_arr.ndim != 1
        or col_arr.ndim != 1
        or len(crow_arr) != rows + 1
        or len(col_arr) != values_len
        or int(crow_arr[0]) != 0
        or int(crow_arr[-1]) != values_len
        or bool((np.diff(crow_arr) < 0).any())
    ):
        raise V2UnsupportedError("Malformed sparse CSR TensorData: inconsistent row pointers or column indices")
    if col_arr.size and (int(col_arr.min()) < 0 or int(col_arr.max()) >= cols):
        raise V2UnsupportedError("Malformed sparse CSR TensorData: column index out of range")
    return rows, cols


def _dense_tensor(tensor: types.TensorData) -> types.TensorData:
    """Return a dense TensorData; sparse CSR tensors are expanded vectorized for v2."""
    dims = _validate_sparse_csr(tensor)
    if dims is None:
        return tensor
    rows, cols = dims
    crow_arr = np.asarray(tensor.sparse_crow_indices, dtype=np.int64)
    col_arr = np.asarray(tensor.sparse_col_indices, dtype=np.int64)
    values = np.asarray(tensor._numpy).reshape(-1)
    dense = np.zeros((rows, cols), dtype=values.dtype)
    if values.size:
        row_idx = np.repeat(np.arange(rows, dtype=np.int64), np.diff(crow_arr))
        # Match torch.sparse_csr_tensor().to_dense(): duplicate entries in a column sum.
        np.add.at(dense, (row_idx, col_arr), values)
    return types.TensorData(data=dense, dtype=tensor.dtype, shape=[rows, cols])


def _wire_dtype(tensor: types.TensorData) -> tuple[int, np.dtype[Any]]:
    """The wire dtype of a tensor v2 can carry: int64 or float32 (sparse CSR is validated without expanding)."""
    if not isinstance(tensor, types.TensorData):
        raise TypeError(f"Expected TensorData, got {type(tensor).__name__}")
    _validate_sparse_csr(tensor)
    entry = _TENSOR_DTYPES.get(tensor.dtype)
    if entry is None:
        raise ValueError(f"Unsupported tensor dtype {tensor.dtype!r}; expected 'int64' or 'float32'")
    return entry


def _refuse_nonfinite_as_v1(value: float) -> None:
    """Raise what a v1 body raises for a NaN or infinity: HTTPX encodes JSON with ``allow_nan=False``.

    v2 can carry these values, but the same call on v1 never reaches the trainer, so v2 refuses it too."""
    if not math.isfinite(value):
        json.dumps(float(value), allow_nan=False)


_ADAM_FLOAT_FIELDS = ("learning_rate", "beta1", "beta2", "eps", "weight_decay", "grad_clip_norm")


def check_finite_inputs(data: Sequence[types.Datum]) -> None:
    """Refuse a NaN or infinity in a float input on either wire, before a sequence ID is reserved: a reserved ID
    that is never sent fails every later call on the model. The first such value in body order is named."""
    for datum in data:
        for tensor in datum.loss_fn_inputs.values():
            _refuse_nonfinite_tensor_as_v1(tensor)
        advantage = getattr(datum, "advantage", None)
        if advantage is not None:
            _refuse_nonfinite_as_v1(float(advantage))


_DIMUON_FLOAT_FIELDS = ("learning_rate", "beta1", "grad_clip_norm")


def check_finite_adam_params(adam_params: types.OptimParams) -> None:
    """Refuse a NaN or infinity in the optimizer parameters (AdamW or DiMuon), in v1 body order, before a sequence ID
    is reserved."""
    fields = _DIMUON_FLOAT_FIELDS if isinstance(adam_params, types.DimuonParams) else _ADAM_FLOAT_FIELDS
    for name in fields:
        _refuse_nonfinite_as_v1(getattr(adam_params, name))


def _refuse_nonfinite_tensor_as_v1(tensor: types.TensorData) -> None:
    """A float input tensor holding NaN or infinity fails as its v1 body does, naming the first such value."""
    if tensor._numpy.dtype.kind == "f":
        flat = tensor._numpy.reshape(-1)
        nonfinite = ~np.isfinite(flat)
        if nonfinite.any():
            _refuse_nonfinite_as_v1(flat[int(np.argmax(nonfinite))])


def encode_tensor(tensor: types.TensorData, out: pb.Tensor) -> None:
    """Write ``tensor``'s numpy buffer into ``out`` as little-endian bytes."""
    tensor = _dense_tensor(tensor)
    wire_dtype_enum, wire_dtype = _wire_dtype(tensor)
    out.is_scalar = tensor.shape is not None and len(tensor.shape) == 0
    out.dtype = wire_dtype_enum  # type: ignore[assignment]
    # An unset shape means one dimension holding every element, which is what
    # a shapeless TensorData has always meant.
    if tensor.shape is not None:
        out.shape.extend(int(dim) for dim in tensor.shape)
    out.data = tensor._numpy.astype(wire_dtype, copy=False).tobytes(order="C")


def decode_tensor(tensor: pb.Tensor, *, name: str = "tensor") -> types.TensorData:
    """Build a TensorData over ``tensor.data`` with ``np.frombuffer``."""
    entry = _WIRE_TENSOR_DTYPES.get(tensor.dtype)
    if entry is None:
        raise ValueError(f"{name}: unsupported tensor dtype {tensor.dtype}")
    public_dtype, wire_dtype = entry
    data = tensor.data
    if len(data) % wire_dtype.itemsize:
        raise ValueError(f"{name}: {len(data)} bytes is not a whole number of {public_dtype} elements")
    array = np.frombuffer(data, dtype=wire_dtype)
    shape = [] if tensor.is_scalar else list(tensor.shape) or None
    if shape is not None and math.prod(shape) != array.size:
        raise ValueError(f"{name}: shape {shape} does not match {array.size} elements")
    return types.TensorData(data=array, dtype=public_dtype, shape=shape)


# ---------------------------------------------------------------- inputs


def _token_bytes(tokens: Sequence[int]) -> bytes:
    array = np.asarray(tokens)
    if array.size == 0:
        return b""
    if array.ndim != 1 or array.dtype.kind not in "iu":
        raise ValueError("Text chunk tokens must be a flat sequence of int32 token IDs")
    low, high = int(array.min()), int(array.max())
    if low < _INT32_MIN or high > _INT32_MAX:
        bad = low if low < _INT32_MIN else high
        raise ValueError(f"Token ID {bad} is outside the int32 range Training API v2 carries")
    return array.astype("<i4", copy=False).tobytes()


_SUPPORTED_CHUNKS = (types.EncodedTextChunk, types.ImageChunk)


def _unsupported_chunk(chunk: Any) -> V2UnsupportedError:
    kind = getattr(chunk, "type", type(chunk).__name__)
    return V2UnsupportedError(f"{kind} input chunks are not supported; use encoded text or inline image chunks")


def _encode_chunk(chunk: Any, out: pb.Chunk) -> None:
    if isinstance(chunk, types.EncodedTextChunk):
        out.text.SetInParent()
        out.text.tokens = _token_bytes(chunk.tokens)
    elif isinstance(chunk, types.ImageChunk):
        out.image.SetInParent()
        out.image.data = chunk.data
        if chunk.expected_tokens is not None:
            out.image.expected_tokens = chunk.expected_tokens
    else:
        raise _unsupported_chunk(chunk)


def _encode_references(value: RoutingReferences | Mapping[str, Any], out: pb.References, *, field: str) -> None:
    if isinstance(value, RoutingReferences):
        value = value.to_dict()
    try:
        out.length = int(value["length"])
        for file in value["files"]:
            out.files.add(
                store_id=str(file["store_id"]),
                file_id=str(file["file_id"]),
                format=str(file["format"]),
                row_count=int(file["row_count"]),
                expires_at=int(file.get("expires_at") or 0),
            )
        for span in value["spans"]:
            wire_span = out.spans.add(input_token_start=int(span["input_token_start"]), count=int(span["count"]))
            if span.get("file_index") is not None:
                wire_span.file_index = int(span["file_index"])
                wire_span.file_row_start = int(span["file_row_start"])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Malformed {field}: {exc}") from exc


def _encode_datum(datum: types.Datum, out: pb.Datum) -> None:
    check_training_data([datum])
    model_input = datum.model_input
    for chunk in model_input.chunks:
        _encode_chunk(chunk, out.chunks.add())
    for name, tensor in datum.loss_fn_inputs.items():
        _refuse_nonfinite_tensor_as_v1(tensor)
        encode_tensor(tensor, out.loss_fn_inputs[name])
    if model_input.routing_references is not None:
        _encode_references(model_input.routing_references, out.routing, field="routing_references")
    if model_input.sampling_mask_references is not None:
        _encode_references(model_input.sampling_mask_references, out.sampling_mask, field="sampling_mask_references")
    if model_input.sample_extra_references is not None:
        _encode_references(model_input.sample_extra_references, out.sample_extra, field="sample_extra_references")
    rollout_refs = getattr(model_input, "rollout_tokens_references", None)
    if rollout_refs is not None:
        _encode_references(rollout_refs, out.rollout_tokens, field="rollout_tokens_references")
    advantage = getattr(datum, "advantage", None)
    if advantage is not None:
        _refuse_nonfinite_as_v1(float(advantage))
        out.advantage = float(advantage)


def _encode_config_value(field: str, value: Any, out: pb.ConfigValue) -> None:
    if value is None:
        out.null_value = pb.NULL_VALUE
    # bool before int: bool is an int subclass.
    elif isinstance(value, (bool, np.bool_)):
        out.bool_value = bool(value)
    elif isinstance(value, (int, np.integer)):
        if not _INT64_MIN <= int(value) <= _INT64_MAX:
            raise ValueError(f"{field}={value} does not fit in int64")
        out.int_value = int(value)
    elif isinstance(value, (float, np.floating)):
        # v1 serializes loss_fn_config in pydantic's JSON mode, which writes NaN and infinity as null; send the same.
        if math.isfinite(value):
            out.float_value = float(value)
        else:
            out.null_value = pb.NULL_VALUE
    elif isinstance(value, str):
        out.string_value = value
    elif isinstance(value, Mapping):
        out.map_value.SetInParent()
        for name, item in value.items():
            if not isinstance(name, str):
                raise V2UnsupportedError(f"{field} has a non-string key {name!r}")
            _encode_config_value(f"{field}.{name}", item, out.map_value.values[name])
    elif isinstance(value, (list, tuple)):
        out.list_value.SetInParent()
        for index, item in enumerate(value):
            _encode_config_value(f"{field}[{index}]", item, out.list_value.values.add())
    else:
        raise V2UnsupportedError(
            f"{field} has type {type(value).__name__}; "
            "values must be bool, int, float, str, None, lists or string-keyed mappings of them"
        )


def check_loss_fn_config(loss_fn_config: Mapping[str, Any] | None) -> None:
    """Reject config values v2 cannot carry before any request is reserved."""
    for key, value in (loss_fn_config or {}).items():
        _encode_config_value(f"loss_fn_config[{key!r}]", value, pb.ConfigValue())


def encode_training_request(
    *,
    seq_id: int,
    data: Sequence[types.Datum],
    loss_fn: str,
    loss_fn_config: Mapping[str, Any] | None,
) -> pb.TrainingRequest:
    """Body of forward and forward_backward."""
    request = pb.TrainingRequest(seq_id=seq_id, loss_fn=loss_fn)
    for key, value in (loss_fn_config or {}).items():
        _encode_config_value(f"loss_fn_config[{key!r}]", value, request.loss_fn_config[key])
    for datum in data:
        _encode_datum(datum, request.data.add())
    return request


# ---------------------------------------------------------------- sessions and models


_USER_METADATA: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])


def _v1_json_text(value: Any) -> str:
    """The JSON text of ``value`` in a v1 body: the HTTP client encodes request bodies."""
    return httpx.Request("POST", "http://localhost", json=value).content.decode("utf-8")


def _user_metadata(values: Mapping[str, Any] | None) -> dict[str, str]:
    """``user_metadata`` as strings, exactly as the gateway translates a v1 body's for a v2 trainer.

    v1 sends the request model's ``model_dump(mode="json")``; the translator keeps a JSON string as the string,
    turns null into "" and writes any other value as its JSON text. Matching it keeps create_model's idempotency
    fingerprint the same whichever wire a retry takes.
    """
    for key in values or {}:
        if not isinstance(key, str):
            raise V2UnsupportedError(f"user_metadata keys must be strings; got {key!r}")
    if not values:
        return {}
    dumped = _USER_METADATA.dump_python(dict(values), mode="json")
    return {
        key: value if isinstance(value, str) else "" if value is None else _v1_json_text(value)
        for key, value in dumped.items()
    }


def _string_map(field: str, values: Mapping[str, Any] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in (values or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise V2UnsupportedError(
                f"{field} must map strings to strings on this trainer; {key!r} has a {type(value).__name__} value"
            )
        result[key] = value
    return result


def encode_create_session(
    *,
    tags: Sequence[str],
    user_metadata: Mapping[str, Any] | None,
    sdk_version: str,
    project_id: str | None,
) -> pb.CreateSessionRequest:
    request = pb.CreateSessionRequest(
        tags=list(tags),
        user_metadata=_user_metadata(user_metadata),
        sdk_version=sdk_version,
    )
    if project_id is not None:
        request.project_id = project_id
    return request


def decode_create_session(message: pb.CreateSessionResponse) -> types.CreateSessionResponse:
    if not message.session_id:
        raise ValueError("create_session response has no session_id")
    return types.CreateSessionResponse(
        session_id=message.session_id,
        info_message=message.info_message or None,
        warning_message=message.warning_message or None,
        error_message=message.error_message or None,
    )


def _rfc3339(timestamp: datetime) -> str:
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _event_data_string(value: object) -> str:
    if isinstance(value, str):
        return value
    # Telemetry must never fail on an odd value; keep it readable instead.
    return json.dumps(value, default=str, sort_keys=True)


def encode_telemetry(batch: types.TelemetryBatch) -> pb.TelemetryRequest:
    """Telemetry body; the session ID travels in a header."""
    request = pb.TelemetryRequest(platform=batch.platform, sdk_version=batch.sdk_version)
    for event in batch.events:
        wire = request.events.add(
            event_id=event.event_id,
            event_session_index=event.event_session_index,
            severity=_SEVERITIES.get(event.severity, pb.SEVERITY_UNSPECIFIED),  # type: ignore[arg-type]
            timestamp=_rfc3339(event.timestamp),
        )
        if isinstance(event, types.SessionStartEvent):
            wire.session_start.SetInParent()
        elif isinstance(event, types.SessionEndEvent):
            wire.session_end.duration = event.duration
        elif isinstance(event, types.UnhandledExceptionEvent):
            wire.unhandled_exception.error_type = event.error_type
            wire.unhandled_exception.error_message = event.error_message
            if event.traceback is not None:
                wire.unhandled_exception.traceback = event.traceback
        else:
            wire.generic.event_name = event.event_name
            for key, value in event.event_data.items():
                wire.generic.event_data[str(key)] = _event_data_string(value)
    return request


def _check_graph_arg(value: Any, depth: int, seen: set[str]) -> None:
    if depth > _MAX_ARG_DEPTH:
        raise ValueError("Custom loss argument nesting exceeds 32")
    if isinstance(value, str):
        if len(value.encode()) > _MAX_STRING_BYTES:
            raise ValueError("Custom loss string exceeds 4096 bytes")
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, (list, tuple)):
        if len(value) > _MAX_CONTAINER_LEN:
            raise ValueError("Custom loss container exceeds 256 items")
        for item in value:
            _check_graph_arg(item, depth + 1, seen)
        return
    if not isinstance(value, Mapping):
        raise ValueError(f"Unsupported custom loss argument type {type(value).__name__}")
    if len(value) != 1:
        raise ValueError("Custom loss argument mappings must use a container tag")
    tag, payload = next(iter(value.items()))
    if not isinstance(tag, str) or len(tag.encode()) > _MAX_STRING_BYTES:
        raise ValueError("Custom loss keys must be strings of at most 4096 bytes")
    if tag == "ref":
        if not isinstance(payload, str) or payload not in seen:
            raise ValueError("Custom loss reference to an unknown node")
        return
    if tag == "tuple":
        if not isinstance(payload, list):
            raise ValueError("Invalid custom loss tuple argument")
        if len(payload) > _MAX_CONTAINER_LEN:
            raise ValueError("Custom loss container exceeds 256 items")
        for item in payload:
            _check_graph_arg(item, depth + 2, seen)
        return
    if tag == "slice":
        if not isinstance(payload, list) or len(payload) != 3:
            raise ValueError("Invalid custom loss slice argument")
        for item in payload:
            _check_graph_arg(item, depth + 2, seen)
        return
    if tag == "dict":
        if not isinstance(payload, Mapping):
            raise ValueError("Invalid custom loss dict argument")
        if len(payload) > _MAX_CONTAINER_LEN:
            raise ValueError("Custom loss container exceeds 256 items")
        if "__firetitan_float__" in payload:
            raise ValueError("Reserved custom loss map key")
        for key, item in payload.items():
            if not isinstance(key, str) or len(key.encode()) > _MAX_STRING_BYTES:
                raise ValueError("Custom loss keys must be strings of at most 4096 bytes")
            _check_graph_arg(item, depth + 2, seen)
        return
    if tag == "ellipsis":
        if payload is not True:
            raise ValueError("Invalid custom loss ellipsis argument")
        return
    if tag == "float":
        if payload not in ("inf", "-inf", "nan"):
            raise ValueError("Invalid custom loss float argument")
        return
    if tag in ("dtype", "layout", "memory_format"):
        # lazy: avoid a module import cycle with the tracer.
        from fireworks.training.sdk._core.lib.public_interfaces.custom_loss import _rules

        if not isinstance(payload, str) or payload not in _rules()[f"allowed_{tag}s"]:
            raise ValueError(f"Unsupported custom loss {tag}: {payload!r}")
        return
    raise ValueError(f"Unknown custom loss argument tag {tag!r}")


def _check_graph_container(values: Sequence[Any] | Mapping[str, Any], depth: int, seen: set[str]) -> None:
    if len(values) > _MAX_CONTAINER_LEN:
        raise ValueError("Custom loss container exceeds 256 items")
    if isinstance(values, Mapping):
        if len(values) == 1 and "__firetitan_float__" in values:
            raise ValueError("Reserved custom loss map key")
        if any(not isinstance(key, str) or len(key.encode()) > _MAX_STRING_BYTES for key in values):
            raise ValueError("Custom loss keys must be strings of at most 4096 bytes")
        items: Iterable[Any] = values.values()
    else:
        items = values
    for value in items:
        _check_graph_arg(value, depth, seen)


def encode_create_custom_loss(
    custom_loss_seq_id: int, name: str, inputs: Sequence[types.CustomLossInput], graph: types.CustomLossGraph
) -> pb.CreateCustomLossRequest:
    request = pb.CreateCustomLossRequest(custom_loss_seq_id=custom_loss_seq_id, name=name)
    for item in inputs:
        request.inputs.add(name=item.name, rank=item.rank)
    request.graph.format = graph.format
    seen: set[str] = set()
    for node in graph.nodes:
        if len(node.target.encode()) > _MAX_STRING_BYTES:
            raise ValueError("Custom loss node target is too long")
        _check_graph_container(node.args, 0, seen)
        _check_graph_container(node.kwargs, 0, seen)
        out = request.graph.nodes.add(op=node.op, name=node.name, target=node.target)
        for index, arg in enumerate(node.args):
            _encode_config_value(f"graph.{node.name}.args[{index}]", arg, out.args.add())
        for key, value in node.kwargs.items():
            _encode_config_value(f"graph.{node.name}.kwargs[{key!r}]", value, out.kwargs[key])
        seen.add(node.name)
    # The coordinator bounds the compact JSON definition, including the name and inputs.
    definition = {"name": name, "inputs": [item.model_dump() for item in inputs], **graph.model_dump()}
    if len(orjson.dumps(definition, option=orjson.OPT_SERIALIZE_NUMPY)) > _MAX_GRAPH_BYTES:
        raise ValueError("Custom loss graph exceeds 64 KiB")
    return request


def decode_create_custom_loss(response: pb.CreateCustomLossResponse) -> types.CreateCustomLossResponse:
    if not response.loss_id:
        raise ValueError("create_custom_loss returned an empty loss_id")
    return types.CreateCustomLossResponse(loss_id=response.loss_id)


def encode_create_model(
    *,
    model_seq_id: int,
    base_model: str,
    user_metadata: Mapping[str, Any] | None,
    lora_config: types.LoraConfig | None,
    base_only: bool = False,
    optimizer: types.OptimizerConfig | None = None,
) -> pb.CreateModelRequest:
    """create_model body; the session ID travels in a header. ``optimizer`` is the v1 ``optimizer_config``'s type
    ("adamw" or "dimuon"); omitted, the trainer's default (AdamW)."""
    request = pb.CreateModelRequest(
        model_seq_id=model_seq_id,
        base_model=base_model,
        user_metadata=_user_metadata(user_metadata),
        base_only=base_only,
        optimizer=optimizer.type if optimizer is not None else "",
    )
    if lora_config is not None:
        lora = request.lora_config
        lora.rank = lora_config.rank
        if lora_config.alpha is not None:
            lora.alpha = lora_config.alpha
        if lora_config.seed is not None:
            lora.seed = lora_config.seed
        lora.train_unembed = lora_config.train_unembed
        lora.train_mlp = lora_config.train_mlp
        lora.train_attn = lora_config.train_attn
        if lora_config.init_method is not None:
            lora.init_method = lora_config.init_method
    return request


def decode_get_info(message: pb.GetInfoResponse) -> types.GetInfoResponse:
    return types.GetInfoResponse(
        type="get_info",
        supports_custom_loss_graph=message.loss_capabilities.supports_custom_loss_graph,
        model_id=message.model_id,
        model_name=message.model_name or None,
        is_lora=message.is_lora if message.HasField("is_lora") else None,
        lora_rank=message.lora_rank if message.HasField("lora_rank") else None,
        model_data=types.ModelData(
            arch=message.architecture or None,
            model_name=message.model_name or None,
            # Revision suffixes are not part of the tokenizer name.
            tokenizer_id=message.tokenizer_id.split(":")[0] or None,
        ),
    )


def decode_server_capabilities(message: pb.ServerCapabilities) -> types.GetServerCapabilitiesResponse:
    max_length = message.max_request_seq_len if message.HasField("max_request_seq_len") else None
    return types.GetServerCapabilitiesResponse(
        supports_custom_loss_graph=message.supports_custom_loss_graph,
        supported_models=[
            types.SupportedModel(model_name=name, max_context_length=max_length) for name in message.supported_models
        ]
    )


def decode_checkpoint_list(message: pb.CheckpointList) -> list[dict[str, str]]:
    """The checkpoint entries exactly as a v1 trainer lists them, sampler exports included."""
    return [
        {"checkpoint_id": checkpoint.checkpoint_id, "checkpoint_type": checkpoint.checkpoint_type}
        for checkpoint in message.checkpoints
    ]


# ---------------------------------------------------------------- optimizer and weights


def encode_optim_step(
    *,
    seq_id: int,
    optim_params: types.OptimParams,
    grad_accumulation_normalization: str | None = None,
) -> pb.OptimStepRequest:
    """optim_step body: AdamW parameters in ``adam_params``, DiMuon's in ``optimizer_params.dimuon`` (exactly one, as
    the v1 body's ``adam_params`` / ``optimizer_params``)."""
    request = pb.OptimStepRequest(seq_id=seq_id)
    check_finite_adam_params(optim_params)
    if isinstance(optim_params, types.DimuonParams):
        params = request.optimizer_params.dimuon
        params.learning_rate = optim_params.learning_rate
        params.beta1 = optim_params.beta1
        params.grad_clip_norm = optim_params.grad_clip_norm
    elif isinstance(optim_params, types.AdamParams):
        params = request.adam_params
        params.learning_rate = optim_params.learning_rate
        params.beta1 = optim_params.beta1
        params.beta2 = optim_params.beta2
        params.eps = optim_params.eps
        params.weight_decay = optim_params.weight_decay
        params.grad_clip_norm = optim_params.grad_clip_norm
    else:
        raise TypeError("optim_step requires AdamParams or DimuonParams")
    emit = optim_params.emit_grad_norm_metrics
    if isinstance(emit, bool):
        params.emit_grad_norm_metrics_enabled = emit
    elif emit is not None:
        params.emit_grad_norm_metrics_policy = emit
    if grad_accumulation_normalization is not None:
        request.grad_accumulation_normalization = grad_accumulation_normalization
    return request


def encode_save_weights(*, seq_id: int, path: str | None, ttl_seconds: int | None) -> pb.SaveWeightsRequest:
    request = pb.SaveWeightsRequest(seq_id=seq_id)
    if path is not None:
        request.path = path
    if ttl_seconds is not None:
        request.ttl_seconds = ttl_seconds
    return request


def encode_save_weights_for_sampler(
    *,
    seq_id: int,
    path: str | None,
    ttl_seconds: int | None,
    checkpoint_type: str | None = None,
    export_precision: str | None = None,
    export_rounding: str | None = None,
    metadata: SamplerCheckpointMetadata | None = None,
) -> pb.SaveWeightsForSamplerRequest:
    request = pb.SaveWeightsForSamplerRequest(seq_id=seq_id)
    if path is not None:
        request.path = path
    if ttl_seconds is not None:
        request.ttl_seconds = ttl_seconds
    if checkpoint_type is not None:
        request.checkpoint_type = checkpoint_type
    if export_precision is not None:
        request.export_precision = export_precision
    if export_rounding is not None:
        request.export_rounding = export_rounding
    if metadata is not None:
        _encode_sampler_metadata(metadata, request.metadata)
    return request


def _encode_sampler_metadata(metadata: SamplerCheckpointMetadata, out: pb.SamplerCheckpointMetadata) -> None:
    """Every field of the validated model, defaults included, as v1 sends ``model_dump(mode="json")``."""
    out.SetInParent()
    calibration = metadata.decision_calibration
    if calibration is None:
        return
    wire = out.decision_calibration
    wire.contract = calibration.contract
    wire.objective = calibration.objective
    for question, temperature in calibration.temperature.items():
        wire.temperature[question] = float(temperature)
    for question, rows in calibration.fit_rows.items():
        wire.fit_rows[question] = int(rows)
    for group, values in calibration.metrics.items():
        wire.metrics[group].SetInParent()
        for name, value in values.items():
            wire.metrics[group].values[name] = float(value)


def encode_load_weights(*, seq_id: int, path: str, optimizer: bool) -> pb.LoadWeightsRequest:
    return pb.LoadWeightsRequest(seq_id=seq_id, path=path, optimizer=optimizer)


def encode_load_adapter(*, seq_id: int, adapter_path: str) -> pb.LoadAdapterRequest:
    return pb.LoadAdapterRequest(seq_id=seq_id, adapter_path=adapter_path)


def encode_weight_sync(*, seq_id: int, publication: Mapping[str, Any]) -> pb.WeightSyncRequest:
    """RDMA publication body built from ``_RdmaSamplerBackend.publication_request``."""
    return pb.WeightSyncRequest(
        seq_id=seq_id,
        session_id=publication["session_id"],
        source_epoch=publication["source_epoch"],
        operation_id=publication["operation_id"],
        hotload_url=publication["hotload_url"],
        hotload_headers=_string_map("hotload_headers", publication["hotload_headers"]),
        deployment=publication["deployment"],
        reset_prompt_cache=publication["reset_prompt_cache"],
        protocol_version=publication["protocol_version"],
        transport=publication["transport"],
    )


# ---------------------------------------------------------------- results


def decode_training_result(result: pb.TrainingResult) -> types.ForwardBackwardOutput:
    return types.ForwardBackwardOutput(
        loss_fn_output_type=result.loss_fn_output_type,
        loss_fn_outputs=[
            {name: decode_tensor(tensor, name=f"outputs[{index}][{name!r}]") for name, tensor in output.tensors.items()}
            for index, output in enumerate(result.outputs)
        ],
        metrics=dict(result.metrics),
    )


def _create_model_payload(result: pb.CreateModelResult, headers: Mapping[str, str]) -> dict[str, Any]:
    model_id = headers.get(MODEL_ID_HEADER)
    if not model_id:
        raise ValueError(f"create_model completed without the {MODEL_ID_HEADER} response header")
    payload: dict[str, Any] = {
        "type": "create_model",
        "model_id": model_id,
        # R3 on this wire is always shared-storage references.
        "routing_matrix_format": "parquet_v1" if result.r3_store_id else None,
        "r3_store_id": result.r3_store_id or None,
        "supports_router_replay": result.supports_router_replay,
        "supports_rdma_weight_sync": result.supports_rdma_weight_sync,
        "rdma_weight_sync_enabled": result.rdma_weight_sync_enabled,
        "supports_rollout_tokens_references": result.supports_rollout_tokens_references,
    }
    capabilities = result.loss_capabilities
    for field in (
        "supports_target_logprob_support",
        "supports_reinforce",
        "supports_score_centering",
        "supports_policy_importance_sampling",
        "supports_mc_score_centering",
        "supports_custom_loss_graph",
    ):
        if capabilities.HasField(field):
            payload[field] = getattr(capabilities, field)
    return payload


def _result_payload(outcome: str, response: pb.FutureResponse, headers: Mapping[str, str]) -> dict[str, Any]:
    """The JSON shape the same operation has always produced, for model validation."""
    if outcome == "optim_step":
        return {"metrics": dict(response.optim_step.metrics)}
    if outcome == "create_model":
        return _create_model_payload(response.create_model, headers)
    if outcome == "unload_model":
        return {"type": "unload_model", "model_id": response.unload_model.model_id}
    if outcome == "save_weights":
        return {"type": "save_weights", "path": response.save_weights.path}
    if outcome == "save_weights_for_sampler":
        return {"type": "save_weights_for_sampler", "path": response.save_weights_for_sampler.path}
    if outcome == "load_weights":
        return {"type": "load_weights", "path": response.load_weights.path or None}
    if outcome == "load_adapter":
        # As a v1 trainer answers: the promoted Model ref names the adapter, so
        # adapter_path is set only for an adapter no ref names.
        result = response.load_adapter
        return {
            "type": "load_adapter",
            "model_id": result.model_id,
            "adapter_path": result.adapter_path if result.HasField("adapter_path") else None,
            "adapter_ref": result.adapter_ref or None,
            "lora_rank": result.lora_rank if result.HasField("lora_rank") else None,
        }
    if outcome == "weight_sync":
        result = response.weight_sync
        return {
            "version": result.version,
            "optimizer_version": result.optimizer_version if result.HasField("optimizer_version") else None,
            "metrics": dict(result.metrics),
        }
    raise ValueError(f"Future outcome {outcome!r} is not a result")


def decode_future_result(response: pb.FutureResponse, model_cls: type, headers: Mapping[str, str]) -> Any:
    """Decode a done future into ``model_cls``, the type the operation returns."""
    outcome = response.WhichOneof("outcome")
    if outcome is None:
        raise ValueError("Future response has no outcome")
    if outcome == "training":
        if not (isinstance(model_cls, type) and issubclass(model_cls, types.ForwardBackwardOutput)):
            raise ValueError(f"Got a training result, expected {model_cls!r}")
        return decode_training_result(response.training)
    payload = _result_payload(outcome, response, headers)
    if model_cls is dict:
        return payload
    validate = getattr(model_cls, "model_validate", None)
    if validate is None:
        raise ValueError(f"Got a {outcome} result, expected {model_cls!r}")
    return validate(payload)
