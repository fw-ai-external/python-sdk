"""Training API v2: protobuf codec, header routing, futures and v1/v2 negotiation."""

from __future__ import annotations

import json
import math
import asyncio
import decimal
import logging
import datetime
from types import SimpleNamespace
from typing import Any, Callable, cast

import httpx
import numpy as np
import pytest

from fireworks.training.sdk import types
from fireworks.training.sdk._core import _constants
from fireworks.training.sdk._wire import codec, transport, training_v2_pb2 as pb
from fireworks.training.sdk.client import (
    WeightSyncResponse,
    LoadAdapterResponse,
    FiretitanServiceClient,
    _CreateModelResponse,
)
from fireworks.training.sdk.routing import RoutingReferences
from fireworks.training.sdk.decision import DecisionCalibration, SamplerCheckpointMetadata
from fireworks.training.sdk._core._exceptions import (
    ConflictError,
    NotFoundError,
    APIStatusError,
    BadRequestError,
    APIConnectionError,
    RequestFailedError,
)
from fireworks.training.sdk._wire.negotiation import WireState
from fireworks.training.sdk._core._base_client import AsyncHttpxClientWrapper

pytestmark = pytest.mark.filterwarnings(
    "ignore:The .*construct.* method is deprecated:pydantic.warnings.PydanticDeprecatedSince20"
)

PROTO = "application/x-protobuf"
DEDICATED = "/training/v1/rlorTrainerJobs/test/trainer"
SERVERLESS = "/training/v1/serverless"


def refs(length: int) -> RoutingReferences:
    return RoutingReferences.from_dict(
        {
            "length": length,
            "files": [
                {
                    "store_id": "store-a",
                    "file_id": "00000000-0000-0000-0000-000000000001",
                    "format": "parquet_v1",
                    "row_count": length,
                    "expires_at": 9999999999,
                }
            ],
            "spans": [{"input_token_start": 0, "file_index": 0, "file_row_start": 0, "count": length}],
        }
    )


def proto_response(message: Any, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, content=message.SerializeToString(), headers={"content-type": PROTO, **headers})


def future_headers(request_id: str) -> dict[str, str]:
    return {transport.REQUEST_ID_HEADER: request_id}


# ---------------------------------------------------------------------- codec


@pytest.mark.parametrize("dtype,wire_dtype", [("int64", pb.DTYPE_INT64), ("float32", pb.DTYPE_FLOAT32)])
def test_tensor_round_trip_is_byte_exact(dtype, wire_dtype):
    rng = np.random.default_rng(7)
    if dtype == "float32":
        values = rng.standard_normal((3, 4)).astype(np.float32)
        values[0, 0], values[0, 1], values[0, 2], values[0, 3] = np.nan, np.inf, -np.inf, -0.0
    else:
        values = rng.integers(-(2**62), 2**62, size=(3, 4), dtype=np.int64)
    tensor = types.TensorData.from_numpy(values)
    wire = pb.Tensor()
    codec.encode_tensor(tensor, wire)
    assert wire.dtype == wire_dtype
    assert list(wire.shape) == [3, 4]
    assert wire.data == values.astype("<f4" if dtype == "float32" else "<i8").tobytes()

    decoded = codec.decode_tensor(pb.Tensor.FromString(wire.SerializeToString()))
    assert decoded.dtype == dtype and decoded.shape == [3, 4]
    assert decoded.to_numpy().tobytes() == values.tobytes()


def test_tensor_encode_and_decode_never_box_values(monkeypatch):
    def no_lists(self):
        raise AssertionError("tensor values must stay in numpy")

    monkeypatch.setattr(types.TensorData, "data", property(no_lists))
    monkeypatch.setattr(types.TensorData, "tolist", no_lists)
    tensor = types.TensorData(data=np.arange(5, dtype=np.float32), dtype="float32")
    wire = pb.Tensor()
    codec.encode_tensor(tensor, wire)
    assert list(wire.shape) == []  # shapeless means one dimension of every element
    decoded = codec.decode_tensor(wire)
    assert decoded.shape is None
    np.testing.assert_array_equal(decoded.to_numpy(), np.arange(5, dtype=np.float32))


def test_tensor_decode_rejects_inconsistent_bytes():
    with pytest.raises(ValueError, match="whole number"):
        codec.decode_tensor(pb.Tensor(dtype=pb.DTYPE_FLOAT32, data=b"\x00" * 5))
    with pytest.raises(ValueError, match="shape"):
        codec.decode_tensor(pb.Tensor(dtype=pb.DTYPE_INT64, shape=[3], data=b"\x00" * 16))


def test_sparse_tensor_is_densified_for_v2():
    tensor = types.TensorData(
        data=[1.0, 2.0], dtype="float32", shape=[2, 4], sparse_crow_indices=[0, 1, 2], sparse_col_indices=[1, 3]
    )
    encoded = pb.Tensor()
    codec.encode_tensor(tensor, encoded)
    dense = codec.decode_tensor(encoded)
    assert dense.shape == [2, 4]
    assert dense.data == [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0]
    with pytest.raises(codec.V2UnsupportedError, match="Malformed sparse CSR"):
        codec.encode_tensor(
            types.TensorData(
                data=[1.0], dtype="float32", shape=[2, 2], sparse_crow_indices=[0, 1], sparse_col_indices=[5]
            ),
            pb.Tensor(),
        )


def test_sparse_tensor_duplicate_columns_sum_when_densified():
    tensor = types.TensorData(
        data=[0.25, -0.25, 1.5],
        dtype="float32",
        shape=[1, 2],
        sparse_crow_indices=[0, 3],
        sparse_col_indices=[0, 0, 1],
    )
    encoded = pb.Tensor()
    codec.encode_tensor(tensor, encoded)
    dense = codec.decode_tensor(encoded)
    assert dense.shape == [1, 2]
    assert dense.data == [0.0, 1.5]


def test_training_request_carries_tokens_references_and_config_without_ids():
    image = types.ImageChunk(data=b"\x89PNG\r\n\x1a\nraw-bytes", format="png", expected_tokens=4)
    datum = types.Datum(
        model_input=types.ModelInput(
            chunks=[types.EncodedTextChunk(tokens=[0, 2**31 - 1, 7]), image],
            routing_matrix_format="parquet_v1",
            routing_references=refs(7).to_dict(),
            sampling_mask_references=RoutingReferences.from_dict(
                {"length": 7, "files": [], "spans": [{"input_token_start": 0, "count": 7}]}
            ).to_dict(),
        ),
        loss_fn_inputs={"target_tokens": types.TensorData(data=np.arange(7), dtype="int64")},
    )
    request = codec.encode_training_request(
        seq_id=5,
        data=[datum],
        loss_fn="ppo",
        loss_fn_config={"clip": 0.2, "steps": 3, "centered": True, "mode": "tis", "np": np.float32(0.5)},
    )
    decoded = pb.TrainingRequest.FromString(request.SerializeToString())
    assert decoded.seq_id == 5 and decoded.loss_fn == "ppo"
    assert decoded.loss_fn_config["clip"].float_value == 0.2
    assert decoded.loss_fn_config["steps"].int_value == 3
    assert decoded.loss_fn_config["centered"].bool_value is True
    assert decoded.loss_fn_config["mode"].string_value == "tis"
    assert decoded.loss_fn_config["np"].WhichOneof("kind") == "float_value"
    text, picture = decoded.data[0].chunks
    assert np.frombuffer(text.text.tokens, dtype="<i4").tolist() == [0, 2**31 - 1, 7]
    assert picture.image.data == image.data and picture.image.expected_tokens == 4
    routing = decoded.data[0].routing
    assert routing.length == 7 and routing.files[0].store_id == "store-a"
    assert routing.spans[0].file_index == 0 and routing.spans[0].count == 7
    gap = decoded.data[0].sampling_mask.spans[0]
    assert not gap.HasField("file_index") and gap.count == 7
    assert b"model" not in request.SerializeToString()


@pytest.mark.parametrize("token", [2**31, -(2**31) - 1, 2**40])
def test_token_ids_outside_int32_are_rejected(token):
    datum = types.Datum(model_input=types.ModelInput.from_ints([1, token]))
    with pytest.raises(ValueError, match="int32"):
        codec.encode_training_request(seq_id=1, data=[datum], loss_fn="cross_entropy", loss_fn_config=None)


def test_config_lists_and_maps_nest():
    request = codec.encode_training_request(
        seq_id=1, data=[], loss_fn="ppo", loss_fn_config={"x": [1, {"a": 0.5, "b": None}], "y": (True,)}
    )
    decoded = pb.TrainingRequest.FromString(request.SerializeToString())
    first, second = decoded.loss_fn_config["x"].list_value.values
    assert first.int_value == 1
    assert second.map_value.values["a"].float_value == 0.5
    assert second.map_value.values["b"].WhichOneof("kind") == "null_value"
    assert decoded.loss_fn_config["y"].list_value.values[0].bool_value is True


def test_empty_config_list_and_map_keep_their_kind():
    request = codec.encode_training_request(seq_id=1, data=[], loss_fn="ppo", loss_fn_config={"l": [], "m": {}})
    assert request.loss_fn_config["l"].WhichOneof("kind") == "list_value"
    assert request.loss_fn_config["m"].WhichOneof("kind") == "map_value"


@pytest.mark.parametrize("value", [{1, 2}, {1: "a"}, object()])
def test_config_values_v2_cannot_carry_are_rejected(value):
    with pytest.raises(codec.V2UnsupportedError, match=r"loss_fn_config\['x'\]"):
        codec.encode_training_request(seq_id=1, data=[], loss_fn="ppo", loss_fn_config={"x": value})


def test_none_config_value_is_an_explicit_null():
    # dapo reads eps_clip_c=None as "dual clip off", same as the JSON null v1 sends.
    request = codec.encode_training_request(seq_id=1, data=[], loss_fn="dapo", loss_fn_config={"eps_clip_c": None})
    assert request.loss_fn_config["eps_clip_c"].WhichOneof("kind") == "null_value"


def test_loss_names_pass_through_for_the_trainer_to_check():
    # A loss added to trainers after this SDK's release must still reach them.
    request = codec.encode_training_request(seq_id=1, data=[], loss_fn="loss_added_later", loss_fn_config=None)
    assert request.loss_fn == "loss_added_later"


def test_extra_sampling_references_travel_as_datum_sample_extra():
    # Monte Carlo score-centering draws travel as references, mapped exactly like sampling masks.
    extra = RoutingReferences.from_dict(
        {
            "length": 5,
            "files": [
                {
                    "store_id": "store-a",
                    "file_id": "file-1",
                    "format": "parquet_v1",
                    "row_count": 10,
                    "expires_at": 9999999999,
                },
                {"store_id": "store-b", "file_id": "file-2", "format": "parquet_v1", "row_count": 4},
            ],
            "spans": [
                {"input_token_start": 0, "file_index": 0, "file_row_start": 7, "count": 2},
                {"input_token_start": 2, "count": 1},
                {"input_token_start": 3, "file_index": 1, "file_row_start": 2, "count": 2},
            ],
        }
    )
    datum = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2, 3, 4, 5], sample_extra_references=extra),
        loss_fn_inputs={"target_tokens": types.TensorData(data=np.array([2, 3, 4, 5, 0]), dtype="int64")},
    )
    codec.check_training_data([datum])
    request = codec.encode_training_request(seq_id=1, data=[datum], loss_fn="reinforce", loss_fn_config=None)
    sent = pb.TrainingRequest.FromString(request.SerializeToString()).data[0]
    assert not sent.HasField("routing") and not sent.HasField("sampling_mask")
    assert sent.sample_extra.length == 5
    assert [(f.store_id, f.file_id, f.format, f.row_count, f.expires_at) for f in sent.sample_extra.files] == [
        ("store-a", "file-1", "parquet_v1", 10, 9999999999),
        ("store-b", "file-2", "parquet_v1", 4, 0),
    ]
    spans = [
        (s.file_index if s.HasField("file_index") else None, s.file_row_start, s.input_token_start, s.count)
        for s in sent.sample_extra.spans
    ]
    assert spans == [(0, 7, 0, 2), (None, 0, 2, 1), (1, 2, 3, 2)]

    malformed = types.Datum(
        model_input=types.ModelInput(chunks=[types.EncodedTextChunk(tokens=[1])], sample_extra_references={"length": 1})
    )
    with pytest.raises(ValueError, match="Malformed sample_extra_references"):
        codec.encode_training_request(seq_id=1, data=[malformed], loss_fn="reinforce", loss_fn_config=None)


def test_top_sampling_references_are_rejected_on_v2():
    # Retired top-K score centering has no v2 field; the references must not be dropped silently.
    datum = SimpleNamespace(model_input=SimpleNamespace(top_sampling_references=refs(2).to_dict()))
    with pytest.raises(codec.V2UnsupportedError, match="top_sampling_references"):
        codec.check_training_data([datum])


def test_datum_wire_bindings_expose_rollout_tokens_and_advantage():
    fields = pb.Datum.DESCRIPTOR.fields_by_name
    assert fields["rollout_tokens"].number == 7
    assert fields["rollout_tokens"].message_type is pb.References.DESCRIPTOR
    assert fields["advantage"].number == 8
    assert fields["advantage"].has_presence

    datum = pb.Datum(
        rollout_tokens=pb.References(
            length=6,
            files=[
                pb.StorageFile(
                    store_id="store-a",
                    file_id="00000000-0000-0000-0000-000000000002",
                    format="parquet_v1",
                    row_count=6,
                    expires_at=9999999999,
                )
            ],
            spans=[pb.StorageSpan(file_index=0, file_row_start=0, input_token_start=0, count=6)],
        ),
        advantage=1.25,
    )
    decoded = pb.Datum.FromString(datum.SerializeToString())
    assert decoded.HasField("rollout_tokens")
    assert decoded.rollout_tokens.length == 6
    assert decoded.rollout_tokens.files[0].store_id == "store-a"
    assert decoded.rollout_tokens.spans[0].count == 6
    assert decoded.HasField("advantage")
    assert decoded.advantage == pytest.approx(1.25)

    empty = pb.Datum.FromString(pb.Datum().SerializeToString())
    assert not empty.HasField("rollout_tokens")
    assert not empty.HasField("advantage")


def test_create_model_and_optimizer_requests():
    create = codec.encode_create_model(
        model_seq_id=2,
        base_model="test/model",
        user_metadata={"team": "rl"},
        lora_config=types.LoraConfig(rank=8, alpha=16, seed=3, train_unembed=False, init_method="nora"),
    )
    assert create.lora_config.rank == 8 and create.lora_config.alpha == 16 and create.lora_config.seed == 3
    assert create.lora_config.train_unembed is False and create.lora_config.init_method == "nora"
    assert dict(
        codec.encode_create_model(
            model_seq_id=0, base_model="m", user_metadata={"n": 1}, lora_config=None
        ).user_metadata
    ) == {"n": "1"}
    with pytest.raises(codec.V2UnsupportedError, match="keys must be strings"):
        codec.encode_create_model(model_seq_id=0, base_model="m", user_metadata={1: "n"}, lora_config=None)

    optim = codec.encode_optim_step(
        seq_id=4,
        optim_params=types.AdamParams(learning_rate=3e-5, grad_clip_norm=1.0, emit_grad_norm_metrics="detailed"),
        grad_accumulation_normalization="num_loss_tokens",
    )
    assert optim.adam_params.learning_rate == 3e-5 and optim.adam_params.beta2 == 0.95
    assert optim.adam_params.emit_grad_norm_metrics_policy == "detailed"
    assert optim.grad_accumulation_normalization == "num_loss_tokens"
    enabled = codec.encode_optim_step(seq_id=1, optim_params=types.AdamParams(emit_grad_norm_metrics=True))
    assert enabled.adam_params.emit_grad_norm_metrics_enabled is True
    # DiMuon (the model's optimizer selected at creation) travels in optimizer_params, never adam_params.
    dimuon = codec.encode_optim_step(
        seq_id=5, optim_params=types.DimuonParams(learning_rate=0.02, beta1=0.8, emit_grad_norm_metrics="basic")
    )
    assert not dimuon.HasField("adam_params") and dimuon.optimizer_params.HasField("dimuon")
    assert (dimuon.optimizer_params.dimuon.learning_rate, dimuon.optimizer_params.dimuon.beta1) == (0.02, 0.8)
    assert dimuon.optimizer_params.dimuon.emit_grad_norm_metrics_policy == "basic"
    assert not optim.HasField("optimizer_params")
    # The model's optimizer family: the v1 optimizer_config's type; omitted, the trainer's default (AdamW).
    assert create.optimizer == ""
    for config, family in ((types.AdamOptimizerConfig(), "adamw"), (types.DimuonOptimizerConfig(), "dimuon")):
        typed = codec.encode_create_model(
            model_seq_id=1, base_model="m", user_metadata=None, lora_config=None, optimizer=config
        )
        assert typed.optimizer == family

    sampler = codec.encode_save_weights_for_sampler(
        seq_id=9, path="snap", ttl_seconds=None, checkpoint_type="merged_base", export_precision="fp8_block128"
    )
    assert sampler.checkpoint_type == "merged_base"
    assert sampler.export_precision == "fp8_block128"
    assert not sampler.HasField("ttl_seconds")
    # Unset rounding is empty on the wire: the trainer's default.
    assert sampler.export_rounding == ""
    rounded = codec.encode_save_weights_for_sampler(
        seq_id=9, path="snap", ttl_seconds=None, checkpoint_type="merged_base", export_rounding="nearest"
    )
    assert rounded.export_rounding == "nearest"

    sync = codec.encode_weight_sync(
        seq_id=3,
        publication={
            "protocol_version": 1,
            "transport": "RDMA",
            "session_id": "rdma",
            "source_epoch": "epoch",
            "operation_id": "op",
            "hotload_url": "https://hotload",
            "hotload_headers": {"h": "v"},
            "deployment": "accounts/a/deployments/d",
            "reset_prompt_cache": "all",
            "model_id": "ignored-model",
            "seq_id": 3,
        },
    )
    assert sync.reset_prompt_cache == "all" and dict(sync.hotload_headers) == {"h": "v"}
    assert sync.protocol_version == 1 and sync.transport == "RDMA"
    assert b"ignored-model" not in sync.SerializeToString()


def test_telemetry_events_keep_their_kind():
    from datetime import datetime, timezone

    from fireworks.training.sdk.types.generic_event import GenericEvent

    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    batch = types.TelemetryBatch(
        platform="Linux",
        sdk_version="1.0",
        session_id="sess",
        events=[
            types.SessionStartEvent(
                event="SESSION_START", event_id="a", event_session_index=0, severity="INFO", timestamp=now
            ),
            GenericEvent(
                event="GENERIC_EVENT",
                event_id="b",
                event_session_index=1,
                severity="WARNING",
                timestamp=now,
                event_name="x",
                event_data={"n": 1, "s": "v", "nested": {"k": [1]}},
            ),
            types.UnhandledExceptionEvent(
                event="UNHANDLED_EXCEPTION",
                event_id="c",
                event_session_index=2,
                severity="ERROR",
                timestamp=now,
                error_type="E",
                error_message="boom",
            ),
        ],
    )
    request = codec.encode_telemetry(batch)
    start, generic, failure = request.events
    assert start.WhichOneof("event") == "session_start" and start.timestamp == "2026-01-02T03:04:05Z"
    assert dict(generic.generic.event_data) == {"n": "1", "s": "v", "nested": '{"k": [1]}'}
    assert generic.severity == pb.SEVERITY_WARNING
    assert failure.unhandled_exception.error_message == "boom"
    assert b"sess" not in request.SerializeToString()


def test_results_decode_into_the_v1_result_types():
    headers = httpx.Headers({transport.MODEL_ID_HEADER: "gateway/model-1"})
    training = pb.FutureResponse()
    output = training.training.outputs.add()
    output.tensors["logprobs"].CopyFrom(pb.Tensor(dtype=pb.DTYPE_FLOAT32, data=np.float32([-1, np.nan]).tobytes()))
    training.training.metrics["loss:sum"] = 2.5
    training.training.loss_fn_output_type = "ArrayRecord"
    result = codec.decode_future_result(training, types.ForwardBackwardOutput, headers)
    assert isinstance(result, types.ForwardBackwardOutput)
    assert result.metrics == {"loss:sum": 2.5} and result.loss_fn_output_type == "ArrayRecord"
    assert np.isnan(result.loss_fn_outputs[0]["logprobs"].to_numpy()[1])

    created = pb.FutureResponse()
    created.create_model.model_id = "engine-local-id"
    created.create_model.r3_store_id = "store-a"
    created.create_model.supports_rdma_weight_sync = True
    created.create_model.loss_capabilities.supports_reinforce = True
    model = codec.decode_future_result(created, _CreateModelResponse, headers)
    assert model.model_id == "gateway/model-1"  # from the header, not the body
    assert model.routing_matrix_format == "parquet_v1" and model.r3_store_id == "store-a"
    assert model.supports_reinforce is True and model.supports_score_centering is None
    assert model.supports_mc_score_centering is None
    with pytest.raises(ValueError, match=transport.MODEL_ID_HEADER):
        codec.decode_future_result(created, _CreateModelResponse, httpx.Headers())

    cases: list[tuple[Callable[[pb.FutureResponse], None], type, Callable[[Any], bool]]] = [
        (
            lambda r: r.optim_step.metrics.__setitem__("grad_norm", 1.5),
            types.OptimStepResponse,
            lambda v: v.metrics == {"grad_norm": 1.5},
        ),
        (lambda r: setattr(r.unload_model, "model_id", "m"), types.UnloadModelResponse, lambda v: v.model_id == "m"),
        (lambda r: setattr(r.save_weights, "path", "p"), types.SaveWeightsResponse, lambda v: v.path == "p"),
        (
            lambda r: setattr(r.save_weights_for_sampler, "path", "s"),
            types.SaveWeightsForSamplerResponseInternal,
            lambda v: v.path == "s",
        ),
        (lambda r: setattr(r.load_weights, "path", "l"), types.LoadWeightsResponse, lambda v: v.path == "l"),
        (
            lambda r: r.load_adapter.MergeFrom(pb.LoadAdapterResult(model_id="m", adapter_ref="a", lora_rank=8)),
            LoadAdapterResponse,
            lambda v: (v.model_id, v.adapter_path, v.adapter_ref, v.lora_rank) == ("m", None, "a", 8),
        ),
        (
            lambda r: r.load_adapter.MergeFrom(pb.LoadAdapterResult(model_id="m", adapter_path="/mnt/a")),
            LoadAdapterResponse,
            lambda v: (v.adapter_path, v.adapter_ref, v.lora_rank) == ("/mnt/a", None, None),
        ),
        (
            lambda r: r.weight_sync.MergeFrom(
                pb.WeightSyncResult(version="7", optimizer_version=3, metrics={"hotload_s": 1.5})
            ),
            WeightSyncResponse,
            lambda v: (v.version, v.optimizer_version, v.metrics) == ("7", 3, {"hotload_s": 1.5}),
        ),
    ]
    for fill, model_cls, check in cases:
        response = pb.FutureResponse()
        fill(response)
        value = codec.decode_future_result(response, model_cls, headers)
        assert isinstance(value, model_cls) and check(value), model_cls


@pytest.mark.parametrize("advertised", [True, False, None])
def test_create_model_reports_monte_carlo_score_centering(advertised):
    created = pb.FutureResponse()
    created.create_model.model_id = "engine-local-id"
    if advertised is not None:
        created.create_model.loss_capabilities.supports_mc_score_centering = advertised
    created = pb.FutureResponse.FromString(created.SerializeToString())
    headers = httpx.Headers({transport.MODEL_ID_HEADER: "gateway/model-1"})
    payload = codec.decode_future_result(created, dict, headers)
    assert payload.get("supports_mc_score_centering", "absent") == ("absent" if advertised is None else advertised)
    model = codec.decode_future_result(created, _CreateModelResponse, headers)
    assert model.supports_mc_score_centering is advertised


def test_direct_responses_decode():
    info = codec.decode_get_info(
        pb.GetInfoResponse(
            model_id="m", model_name="test/model", architecture="Qwen3", tokenizer_id="tok:rev", lora_rank=8
        )
    )
    assert info.model_data.tokenizer_id == "tok" and info.model_data.arch == "Qwen3"
    assert info.lora_rank == 8 and info.is_lora is None
    caps = codec.decode_server_capabilities(pb.ServerCapabilities(supported_models=["a"], max_request_seq_len=4096))
    assert caps.supported_models[0].model_name == "a" and caps.supported_models[0].max_context_length == 4096
    listing = pb.CheckpointList(
        checkpoints=[
            pb.Checkpoint(checkpoint_id="step-2", checkpoint_type="training"),
            pb.Checkpoint(checkpoint_id="snap", checkpoint_type="sampler"),
        ]
    )
    # The same entries a v1 trainer lists, so the call answers alike on either engine.
    assert codec.decode_checkpoint_list(listing) == [
        {"checkpoint_id": "step-2", "checkpoint_type": "training"},
        {"checkpoint_id": "snap", "checkpoint_type": "sampler"},
    ]


def test_error_bodies_keep_status_class_message_and_classification():
    request = httpx.Request("POST", "https://trainer.invalid/api/v2/forward_backward")
    error = pb.Error(
        status=409, message="capacity_exhausted: busy", category="Server", error_class="capacity_exhausted"
    )
    response = httpx.Response(409, content=error.SerializeToString(), headers={"content-type": PROTO}, request=request)
    from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient

    client = AsyncTrainingHTTPClient(api_key="k", base_url="https://trainer.invalid")
    exc = client._make_status_error_from_response(response)
    assert isinstance(exc, ConflictError)
    assert "capacity_exhausted: busy" in str(exc)
    assert exc.body == {"detail": "capacity_exhausted: busy", "category": "Server", "error_class": "capacity_exhausted"}
    assert exc._fireworks_training_error_source.error_class == "capacity_exhausted"

    plain = httpx.Response(400, json={"detail": "bad"}, request=request)
    assert isinstance(client._make_status_error_from_response(plain), BadRequestError)


# ---------------------------------------------------------------------- negotiation


def _status(status: int, *, protobuf: bool = False) -> APIStatusError:
    request = httpx.Request("POST", "https://trainer.invalid/api/v2/x")
    if protobuf:
        response = proto_response(pb.Error(status=status, message="m"), status)
        response.request = request
    else:
        response = httpx.Response(status, json={"detail": "Not Found"}, request=request)
    return APIStatusError("m", response=response, body=None)


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("status", [404, 405, 415])
def test_non_protobuf_route_errors_select_v1_and_log_once(status, caplog):
    state = WireState("trainer")
    calls = []

    async def v1():
        calls.append("v1")
        return "v1"

    async def v2():
        calls.append("v2")
        raise _status(status)

    with caplog.at_level(logging.INFO, logger="fireworks.training.sdk._wire.negotiation"):
        assert _run(state.negotiate(v1, v2)) == "v1"
        assert _run(state.call(v1, v2)) == "v1"
        assert _run(state.negotiate(v1, v2)) == "v1"
    assert state.wire == "v1" and calls == ["v2", "v1", "v1", "v1"]
    assert len([r for r in caplog.records if "uses Training API v1" in r.message]) == 1


def test_protobuf_errors_and_other_failures_do_not_select_v1():
    state = WireState("trainer")

    async def v1():
        raise AssertionError("must not fall back")

    async def protobuf_404():
        raise _status(404, protobuf=True)

    with pytest.raises(APIStatusError):
        _run(state.negotiate(v1, protobuf_404))
    assert state.wire == "v2"

    undecided = WireState("trainer")

    async def server_error():
        raise _status(503)

    with pytest.raises(APIStatusError):
        _run(undecided.negotiate(v1, server_error))
    assert undecided.wire is None


def test_calls_before_negotiation_stay_on_v1():
    state = WireState("trainer")

    async def v1():
        return "v1"

    async def v2():
        raise AssertionError("an un-negotiated state must not probe v2")

    assert _run(state.call(v1, v2)) == "v1"
    assert state.wire is None


def test_426_switches_to_v2_and_retries_once():
    state = WireState("trainer", wire="v1")
    calls = []

    async def v1():
        calls.append("v1")
        raise _status(426)

    async def v2():
        calls.append("v2")
        return "v2"

    assert _run(state.call(v1, v2)) == "v2"
    assert _run(state.call(v1, v2)) == "v2"
    assert state.wire == "v2" and calls == ["v1", "v2", "v2"]


def test_connection_failure_then_426_retries_on_v2():
    state = WireState("trainer")
    calls = []

    async def v2():
        calls.append("v2")
        if len(calls) == 1:
            raise APIConnectionError(request=httpx.Request("POST", "https://trainer.invalid/api/v2/create_session"))
        return "v2"

    async def v1():
        calls.append("v1")
        raise _status(426)

    assert _run(state.negotiate(v1, v2)) == "v2"
    assert state.wire == "v2" and calls == ["v2", "v1", "v2"]


@pytest.mark.parametrize("negotiated", [True, False])
def test_transient_404_on_a_v2_trainer_returns_to_v2(negotiated):
    # An ingress can answer a plain 404 while a v2 trainer's pod restarts; the trainer's 426 to the v1 retry
    # sends the call back to v2 instead of failing it.
    state = WireState("trainer", wire="v2" if negotiated else None)
    calls = []
    flaps = iter([True])

    async def v1():
        calls.append("v1")
        raise _status(426)

    async def v2():
        calls.append("v2")
        if next(flaps, False):
            raise _status(404)
        return "v2-ok"

    run = state.call if negotiated else state.negotiate
    assert _run(run(v1, v2)) == "v2-ok"
    assert calls == ["v2", "v1", "v2"] and state.wire == "v2"


def test_repeated_404_and_426_fail_after_one_return_to_v2():
    state = WireState("trainer", wire="v2")
    calls = []

    async def v1():
        calls.append("v1")
        raise _status(426)

    async def v2():
        calls.append("v2")
        raise _status(404)

    with pytest.raises(APIStatusError) as raised:
        _run(state.call(v1, v2))
    assert raised.value.status_code == 404 and calls == ["v2", "v1", "v2"]


def test_rollback_after_v2_falls_back_to_v1():
    state = WireState("trainer", wire="v2")
    answers = iter(["v2-ok"])

    async def v2():
        try:
            return next(answers)
        except StopIteration:
            raise _status(404) from None

    async def v1():
        return "v1-ok"

    assert _run(state.call(v1, v2)) == "v2-ok"
    assert _run(state.call(v1, v2)) == "v1-ok"
    assert state.wire == "v1"


# ---------------------------------------------------------------------- fake trainers


class FakeV2Trainer:
    """A v2 engine that decodes every request with the generated messages."""

    def __init__(
        self,
        *,
        futures: Callable[[str, Any], list[pb.FutureResponse]] | None = None,
        supports_rollout_tokens_references: bool = False,
    ):
        self.calls: list[tuple[str, dict[str, str], Any]] = []
        self.pending: dict[str, tuple[str, list[pb.FutureResponse]]] = {}
        self.retrievals: list[tuple[str, bool]] = []
        self._futures = futures
        self.supports_rollout_tokens_references = supports_rollout_tokens_references
        self.models = 0
        self.v1_calls: list[str] = []
        self.fail: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/api/v1/" in path:
            operation = path.rsplit("/", 1)[-1]
            self.v1_calls.append(operation)
            if operation == "telemetry":
                return httpx.Response(200, json={"status": "accepted"})
            return httpx.Response(426, json={"detail": "Training API v2 required"})
        assert "/api/v2/" in path, path
        operation = path.split("/api/v2/", 1)[1]
        if operation in self.fail:
            return self.fail.pop(operation)
        headers = {k.lower(): v for k, v in request.headers.items() if k.lower().startswith("x-fireworks")}
        if request.method == "POST":
            assert request.headers["content-type"] == PROTO
        assert request.headers["accept"] == PROTO
        body = request.content
        if operation == "retrieve_future":
            message = pb.RetrieveFutureRequest.FromString(body)
            request_id = request.headers[transport.REQUEST_ID_HEADER]
            self.retrievals.append((request_id, message.allow_metadata_only))
            op, outcomes = self.pending[request_id]
            outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
            which = outcome.WhichOneof("outcome")
            state = {"pending": "pending", "metadata": "metadata", "error": "error"}.get(which, "done")
            extra = {transport.FUTURE_STATE_HEADER: state}
            if state in ("done", "error"):
                extra[transport.FUTURE_OP_HEADER] = op
            if which == "create_model":
                extra[transport.MODEL_ID_HEADER] = outcome.create_model.model_id
            return proto_response(outcome, **extra)
        self.calls.append((operation, headers, body))
        if operation == "create_session":
            pb.CreateSessionRequest.FromString(body)
            return proto_response(pb.CreateSessionResponse(session_id="sess-1"))
        if operation in ("session_heartbeat", "telemetry"):
            return proto_response(pb.SessionHeartbeatResponse())
        if operation == "create_custom_loss":
            pb.CreateCustomLossRequest.FromString(body)
            return proto_response(pb.CreateCustomLossResponse(loss_id="loss-1"))
        if operation == "get_server_capabilities":
            return proto_response(pb.ServerCapabilities(supported_models=["test/model"], max_request_seq_len=8192))
        if operation == "list_checkpoints":
            return proto_response(
                pb.CheckpointList(checkpoints=[pb.Checkpoint(checkpoint_id="step-1", checkpoint_type="training")])
            )
        if operation == "get_info":
            return proto_response(
                pb.GetInfoResponse(model_id=headers[transport.MODEL_ID_HEADER.lower()], model_name="test/model")
            )
        request_id = f"req-{len(self.pending)}"
        self.pending[request_id] = (operation, self._outcomes(operation, body))
        return proto_response(pb.SubmitResponse(request_id="body-ids-are-ignored"), **future_headers(request_id))

    def _outcomes(self, operation: str, body: bytes) -> list[pb.FutureResponse]:
        if self._futures is not None:
            custom = self._futures(operation, body)
            if custom:
                return custom
        response = pb.FutureResponse()
        if operation == "create_model":
            self.models += 1
            response.create_model.model_id = f"model-{self.models}"
            response.create_model.r3_store_id = "store-a"
            response.create_model.supports_rollout_tokens_references = self.supports_rollout_tokens_references
            response.create_model.loss_capabilities.supports_reinforce = True
        elif operation in ("forward", "forward_backward"):
            request = pb.TrainingRequest.FromString(body)
            for datum in request.data:
                if datum.chunks:
                    tokens = np.frombuffer(datum.chunks[0].text.tokens, dtype="<i4")
                elif datum.HasField("rollout_tokens"):
                    tokens = np.arange(1, datum.rollout_tokens.length, dtype="<i4")
                else:
                    tokens = np.asarray([], dtype="<i4")
                out = response.training.outputs.add()
                out.tensors["logprobs"].CopyFrom(
                    pb.Tensor(dtype=pb.DTYPE_FLOAT32, data=(-tokens.astype("<f4")).tobytes())
                )
            response.training.metrics["loss:sum"] = float(request.seq_id)
            response.training.loss_fn_output_type = "ArrayRecord"
        elif operation == "optim_step":
            response.optim_step.metrics["seq"] = pb.OptimStepRequest.FromString(body).seq_id
        elif operation == "save_weights":
            response.save_weights.path = "dcp/" + pb.SaveWeightsRequest.FromString(body).path
        elif operation == "save_weights_for_sampler":
            response.save_weights_for_sampler.path = "sampler/" + pb.SaveWeightsForSamplerRequest.FromString(body).path
        elif operation == "load_weights":
            response.load_weights.path = pb.LoadWeightsRequest.FromString(body).path
        elif operation == "load_adapter":
            response.load_adapter.model_id = "model-1"
            response.load_adapter.adapter_ref = pb.LoadAdapterRequest.FromString(body).adapter_path
            response.load_adapter.lora_rank = 8
        elif operation == "unload_model":
            response.unload_model.model_id = "model-1"
        else:
            raise AssertionError(f"Unexpected v2 operation {operation}")
        return [response]


class FakePythonTrainer:
    """A v1 trainer: JSON on /api/v1, 404 on /api/v2."""

    def __init__(self, v2_status: int = 404):
        self.v2_status = v2_status
        self.v2_attempts: list[str] = []
        self.v1_calls: list[tuple[str, dict]] = []
        self.pending: dict[str, dict] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        operation = path.rsplit("/", 1)[-1]
        if "/api/v2/" in path:
            self.v2_attempts.append(operation)
            return httpx.Response(self.v2_status, json={"detail": "Not Found"})
        body = json.loads(request.content) if request.content else {}
        self.v1_calls.append((operation, body))
        if operation == "create_session":
            return httpx.Response(200, json={"session_id": "sess-v1"})
        if operation == "create_model":
            self.pending["create"] = {"type": "create_model", "model_id": "model-v1"}
            return httpx.Response(200, json={"request_id": "create"})
        if operation == "forward_backward":
            self.pending["fb"] = {
                "loss_fn_output_type": "cross_entropy",
                "loss_fn_outputs": [{"logprobs": {"data": [-1.0, -2.0], "dtype": "float32"}}],
                "metrics": {"loss:sum": 3.0},
            }
            return httpx.Response(200, json={"request_id": "fb"})
        if operation == "retrieve_future":
            return httpx.Response(200, json=self.pending[body["request_id"]])
        if operation in ("telemetry", "session_heartbeat"):
            return httpx.Response(200, json={"status": "accepted"})
        raise AssertionError(f"Unexpected v1 request {operation}")


@pytest.fixture
def connect(monkeypatch):
    monkeypatch.setattr("fireworks.training.sdk._core.lib.internal_client_holder.init_telemetry", lambda *_, **__: None)
    monkeypatch.setattr(FiretitanServiceClient, "_resolved_account_id", lambda _: "test")
    resources = []

    def create(handler, *, route: str = DEDICATED, parallel: bool = True):
        http_client = AsyncHttpxClientWrapper(transport=httpx.MockTransport(handler))
        service = FiretitanServiceClient(
            api_key="fw-test",
            base_url="https://training.invalid" + route,
            http_client=http_client,
            _client_config={"use_pyqwest_transport": False, "parallel_fwdbwd_chunks": parallel},
            max_retries=0,
        )
        resources.append((service, http_client))
        return service

    yield create
    for service, http_client in resources:
        service.holder.close()
        service.holder.run_coroutine_threadsafe(http_client.aclose()).result(timeout=5)


def _fb_datum(tokens: list[int]) -> types.Datum:
    return types.Datum(
        model_input=types.ModelInput.from_ints(tokens),
        loss_fn_inputs={
            "target_tokens": types.TensorData(data=np.array(tokens[1:] + [0]), dtype="int64"),
            "weights": types.TensorData(data=np.ones(len(tokens), np.float32), dtype="float32"),
        },
    )


def test_custom_loss_runs_in_one_v2_request(connect: Callable[..., FiretitanServiceClient]) -> None:
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model", lora_rank=0)
    trainer.calls.clear()
    handle = service.create_custom_loss(
        lambda logprobs, scale: (-(logprobs * scale).sum(), {}), {"logprobs": 1, "scale": 0}
    ).result(timeout=10)
    datum = _fb_datum([1, 2])
    datum.loss_fn_inputs["scale"] = types.TensorData(data=[2.0], dtype="float32", shape=[])
    client.forward_backward_custom([datum], handle).result(timeout=10)

    assert [op for op, _, _ in trainer.calls] == ["create_custom_loss", "forward_backward"]
    _, headers, body = trainer.calls[0]
    assert headers[transport.TRAINING_SESSION_HEADER.lower()] == "sess-1"
    assert pb.CreateCustomLossRequest.FromString(body).inputs[0].name == "logprobs"
    request = pb.TrainingRequest.FromString(trainer.calls[1][2])
    assert request.loss_fn == "custom"
    assert request.loss_fn_config["loss_id"].string_value == "loss-1"
    assert request.data[0].loss_fn_inputs["scale"].is_scalar


def test_v2_trainer_routes_every_call_by_header(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    assert service.holder.session_wire_state.wire == "v2"
    client = service.create_training_client("test/model", lora_rank=0)
    assert client.wire == "v2" and client.model_id == "model-1" and client.r3_store_id == "store-a"

    result = client.forward_backward([_fb_datum([5, 6, 7])], "cross_entropy").result(timeout=10)
    assert result.loss_fn_outputs[0]["logprobs"].to_numpy().tolist() == [-5.0, -6.0, -7.0]
    assert result.metrics["loss:sum"] == 1.0
    assert result.metrics["response_tokens"] == 3.0
    forward = client.forward([_fb_datum([1, 2])], "cross_entropy").result(timeout=10)
    assert forward.metrics["loss:sum"] == 2.0
    optim = client.optim_step(types.AdamParams(learning_rate=1e-5), grad_accumulation_normalization="num_sequences")
    assert optim.result(timeout=10).metrics == {"seq": 3.0}
    assert client.save_state("ckpt").result(timeout=10).path == "dcp/ckpt"
    assert client.load_state_with_optimizer("ckpt").result(timeout=10).path == "ckpt"
    saved = client.save_weights_for_sampler_ext("snap", checkpoint_type="base")
    assert saved.path == "sampler/" + saved.snapshot_name
    assert client.list_checkpoints() == [{"checkpoint_id": "step-1", "checkpoint_type": "training"}]
    assert client.get_info().model_data.model_name == "test/model"
    assert service.get_server_capabilities().supported_models[0].max_context_length == 8192
    assert client.unload_model().result(timeout=10).model_id == "model-1"

    seq_ids = {}
    for operation, headers, body in trainer.calls:
        if operation == "create_session":
            assert not any(name.startswith("x-fireworks-") and "session" in name for name in headers)
        elif operation == "create_model":
            assert headers[transport.TRAINING_SESSION_HEADER.lower()] == "sess-1"
            assert "x-fireworks-session-id" not in headers
            assert transport.MODEL_ID_HEADER.lower() not in headers
        elif operation == "get_server_capabilities" or operation == "list_checkpoints":
            assert transport.MODEL_ID_HEADER.lower() not in headers
        else:
            assert headers[transport.MODEL_ID_HEADER.lower()] == "model-1", operation
            assert b"model-1" not in body
        if operation in ("forward_backward", "forward", "optim_step", "save_weights", "load_weights"):
            seq_ids[operation] = (
                {
                    "forward_backward": pb.TrainingRequest,
                    "forward": pb.TrainingRequest,
                    "optim_step": pb.OptimStepRequest,
                    "save_weights": pb.SaveWeightsRequest,
                    "load_weights": pb.LoadWeightsRequest,
                }[operation]
                .FromString(body)
                .seq_id
            )
    assert seq_ids == {"forward_backward": 1, "forward": 2, "optim_step": 3, "save_weights": 4, "load_weights": 5}
    assert all(request_id.startswith("req-") for request_id, _ in trainer.retrievals)
    assert trainer.v1_calls == []


@pytest.mark.parametrize("v2", [False, True])
def test_queue_snapshot_logs_every_pending_poll(
    connect: Callable[[Callable[[httpx.Request], httpx.Response]], FiretitanServiceClient],
    caplog: pytest.LogCaptureFixture,
    v2: bool,
) -> None:
    snapshots = [
        None,
        {"running": False, "estimated_wait_seconds": 20},
        {"running": False, "estimated_wait_seconds": 20},
        {"running": False, "estimated_wait_seconds": 0},
        {"running": False},
        {"running": True},
    ]

    def futures(operation: str, _body: bytes) -> list[pb.FutureResponse]:
        if operation != "forward_backward":
            return []
        outcomes = [
            pb.FutureResponse(
                pending=pb.FuturePending(queue_snapshot=pb.FutureQueueSnapshot(**snapshot) if snapshot else None)
            )
            for snapshot in snapshots
        ]
        done = pb.FutureResponse()
        done.training.outputs.add().tensors["logprobs"].CopyFrom(
            pb.Tensor(dtype=pb.DTYPE_FLOAT32, data=np.float32([-1.0]).tobytes())
        )
        return [*outcomes, done]

    legacy = FakePythonTrainer()
    pending_polls = iter(snapshots)
    exhausted = object()

    def v1_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/v1/retrieve_future") and json.loads(request.content)["request_id"] == "fb":
            snapshot = next(pending_polls, exhausted)
            if snapshot is not exhausted:
                answer: dict[str, Any] = {"type": "try_again", "request_id": "fb", "queue_state": "active"}
                if snapshot is not None:
                    answer["queue_snapshot"] = snapshot
                return httpx.Response(200, json=answer)
        return legacy(request)

    service = connect(FakeV2Trainer(futures=futures) if v2 else v1_handler)
    client = service.create_training_client("test/model")
    with caplog.at_level(logging.INFO, logger="fireworks.training.sdk.progress"):
        client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
    messages = [r.message.split(": ", 1)[1] for r in caplog.records if r.name == "fireworks.training.sdk.progress"]
    assert messages == [
        "Queued: estimated start in ~20s",
        "Queued: estimated start in ~20s",
        "Queued: estimated start in ~0s",
        "Queued",
        "Running",
    ]


def test_v2_future_pending_metadata_then_result(connect, caplog):
    def futures(operation, body):
        if operation != "forward_backward":
            return None
        done = pb.FutureResponse()
        done.training.outputs.add().tensors["logprobs"].CopyFrom(
            pb.Tensor(dtype=pb.DTYPE_FLOAT32, data=np.float32([np.inf]).tobytes())
        )
        return [
            pb.FutureResponse(pending=pb.FuturePending(checkpoint_loading=True, message="restoring step-4")),
            pb.FutureResponse(pending=pb.FuturePending()),
            pb.FutureResponse(metadata=pb.FutureMetadata(response_payload_size=1024)),
            done,
        ]

    trainer = FakeV2Trainer(futures=futures)
    service = connect(trainer)
    client = service.create_training_client("test/model")
    # Only the root level: the SDK's own logger levels stay as it set them on import.
    with caplog.at_level(logging.INFO):
        result = client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
    assert np.isinf(result.loss_fn_outputs[0]["logprobs"].to_numpy()[0])
    fb_polls = [allow for request_id, allow in trainer.retrievals if request_id == "req-1"]
    assert fb_polls == [True, True, True, False]
    # A request that names no checkpoint is named by its id.
    assert any("req-1 is waiting for a checkpoint to load: restoring step-4" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    ("operation", "pending"),
    [
        ("save_weights", {}),
        # A load the trainer prepares keeps its checkpoint_loading message; the SDK shows the progress instead.
        ("load_weights", {"checkpoint_loading": True, "message": "Loading checkpoint from durable remote storage"}),
    ],
)
def test_v2_future_progress_is_logged(
    connect: Callable[..., FiretitanServiceClient],
    caplog: pytest.LogCaptureFixture,
    operation: str,
    pending: dict[str, Any],
) -> None:
    label = "Saving checkpoint" if operation == "save_weights" else "Preparing checkpoint"

    def futures(called: str, body: bytes) -> list[pb.FutureResponse] | None:
        if called != operation:
            return None
        done = pb.FutureResponse()
        if operation == "save_weights":
            done.save_weights.path = "dcp/step-1"
        else:
            done.load_weights.path = "dcp/step-1"
        stages = [label] if operation == "save_weights" else [label, "Loading checkpoint"]
        return [
            pb.FutureResponse(pending=pb.FuturePending(progress=text, **pending))
            for stage in stages
            for text in (stage, f"{stage}: 42%", f"{stage}: 44%, about 3 min left", f"{stage}: 97%")
        ] + [done]

    trainer = FakeV2Trainer(futures=futures)
    service = connect(trainer)
    client = service.create_training_client("test/model")
    # Only the root level, as a user's process sets it: the SDK's own logger levels stay as it set them on import.
    caplog.set_level(logging.INFO)
    if operation == "save_weights":
        client.save_state("step-1").result(timeout=10)
        request_type = "SaveWeights"
    else:
        client.load_state("cross_job://source-job/step-1").result(timeout=10)
        request_type = "LoadWeights"
    messages = [r.getMessage() for r in caplog.records]
    progress_lines = [m for m in messages if "is in progress" in m]
    # Each line names the checkpoint, not the request id; a load names the last part of its ref.
    assert all(m.startswith(f"{request_type} step-1 is in progress: ") for m in progress_lines), progress_lines
    progress = [m.partition("is in progress: ")[2] for m in progress_lines]
    # Each stage's start and each new tenth, instead of the load's message; a poll within the same tenth is
    # logged at most once a minute.
    expected = [label, f"{label}: 42%", f"{label}: 97%"]
    if operation == "load_weights":
        expected += ["Loading checkpoint", "Loading checkpoint: 42%", "Loading checkpoint: 97%"]
    assert progress == expected, progress
    assert not any("waiting for a checkpoint to load" in m for m in messages), messages
    # Progress is not a queue state: nothing reports the call as paused.
    assert not any("is paused" in m for m in messages), messages


def test_v2_future_error_fails_with_category_and_class(connect):
    def futures(operation, body):
        if operation == "optim_step":
            return [
                pb.FutureResponse(
                    error=pb.Error(
                        status=400, message="non-finite gradients", category="User", error_class="non_finite_gradients"
                    )
                )
            ]
        return None

    service = connect(FakeV2Trainer(futures=futures))
    client = service.create_training_client("test/model")
    with pytest.raises(RequestFailedError, match="non-finite gradients") as raised:
        client.optim_step(types.AdamParams()).result(timeout=10)
    assert raised.value.category is types.RequestErrorCategory.User
    assert raised.value._fireworks_training_error_source.error_class == "non_finite_gradients"


def test_v2_http_error_maps_to_the_v1_exception_class(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    trainer.fail["forward_backward"] = proto_response(
        pb.Error(status=404, message="model is not loaded", category="User"), 404
    )
    with pytest.raises(NotFoundError, match="model is not loaded"):
        client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
    assert client.wire == "v2"  # a protobuf 404 is a v2 answer, not a missing route


@pytest.mark.parametrize("parallel", [True, False])
def test_chunked_forward_backward_on_v2(connect, monkeypatch, parallel):
    from fireworks.training.sdk._core.lib.public_interfaces import training_client as tc

    monkeypatch.setattr(tc, "MAX_CHUNK_LEN", 2)
    trainer = FakeV2Trainer()
    service = connect(trainer, parallel=parallel)
    client = service.create_training_client("test/model")
    data = [_fb_datum([i + 1, i + 2]) for i in range(5)]
    result = client.forward_backward(data, "cross_entropy").result(timeout=10)
    assert [out["logprobs"].to_numpy()[0] for out in result.loss_fn_outputs] == [-1.0, -2.0, -3.0, -4.0, -5.0]
    bodies = [pb.TrainingRequest.FromString(body) for op, _, body in trainer.calls if op == "forward_backward"]
    assert sorted((b.seq_id, len(b.data)) for b in bodies) == [(1, 2), (2, 2), (3, 1)]


@pytest.mark.parametrize("status", [404, 415])
def test_python_trainer_falls_back_to_v1_for_the_client(connect, status):
    trainer = FakePythonTrainer(v2_status=status)
    service = connect(trainer)
    assert service.holder.session_wire_state.wire == "v1"
    client = service.create_training_client("test/model")
    assert client.wire == "v1"
    result = client.forward_backward([_fb_datum([1, 2])], "cross_entropy").result(timeout=10)
    assert result.loss_fn_outputs[0]["logprobs"].data == [-1.0, -2.0]
    assert trainer.v2_attempts == ["create_session"]
    assert [op for op, _ in trainer.v1_calls if op != "telemetry"] == [
        "create_session",
        "create_model",
        "retrieve_future",
        "forward_backward",
        "retrieve_future",
    ]


def test_serverless_models_negotiate_separately(connect):
    session_on_gateway = FakePythonTrainer()

    def gateway(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/api/v2/create_session"):
            return httpx.Response(404, json={"detail": "Not Found"})
        if "/api/v1/" in path:
            return session_on_gateway(request)
        return v2_trainer(request)

    v2_trainer = FakeV2Trainer()
    service = connect(gateway, route=SERVERLESS)
    assert service.holder.session_wire_state.wire == "v1"
    client = service.create_lora_training_client("test/model", rank=8)
    assert client.wire == "v2" and client.model_id == "model-1"
    create = [headers for op, headers, _ in v2_trainer.calls if op == "create_model"]
    assert create[0][transport.TRAINING_SESSION_HEADER.lower()] == "sess-v1"


def test_v1_client_switches_to_v2_on_426(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    client._wire_state = WireState("model", wire="v1")
    result = client.forward_backward([_fb_datum([3])], "cross_entropy").result(timeout=10)
    assert result.loss_fn_outputs[0]["logprobs"].to_numpy().tolist() == [-3.0]
    assert trainer.v1_calls == ["forward_backward"] and client.wire == "v2"


def test_rollback_to_python_trainer_after_v2(connect):
    v2_trainer = FakeV2Trainer()
    python_trainer = FakePythonTrainer()
    moved = {"value": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return python_trainer(request) if moved["value"] else v2_trainer(request)

    service = connect(handler)
    client = service.create_training_client("test/model")
    assert client.wire == "v2"
    moved["value"] = True
    python_trainer.pending["create"] = {}
    result = client.forward_backward([_fb_datum([1, 2])], "cross_entropy").result(timeout=10)
    assert result.loss_fn_outputs[0]["logprobs"].data == [-1.0, -2.0]
    assert client.wire == "v1" and python_trainer.v2_attempts == ["forward_backward"]


def test_every_trainer_call_says_the_sdk_speaks_v2(connect):
    # v1 calls carry it too: the gateway's v1 translator leaves such callers alone, so a v2-only trainer's 426
    # reaches this SDK instead of being translated.
    seen = []
    python_trainer = FakePythonTrainer()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get(_constants.ACCEPT_TRAINING_API_HEADER)))
        return python_trainer(request)

    service = connect(handler)
    client = service.create_training_client("test/model")
    client.forward_backward([_fb_datum([1, 2])], "cross_entropy").result(timeout=10)
    assert client.wire == "v1"
    assert any("/api/v1/" in path for path, _ in seen) and any("/api/v2/" in path for path, _ in seen)
    assert {value for _, value in seen} == {"v2"}


def test_transient_404_from_a_v2_trainer_keeps_the_client_on_v2(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    trainer.fail["forward_backward"] = httpx.Response(
        404, text="404 page not found", headers={"content-type": "text/plain"}
    )

    client.forward_backward([_fb_datum([1, 2])], "cross_entropy").result(timeout=10)

    assert client.wire == "v2" and trainer.v1_calls == ["forward_backward"]


# --------------------------------------------------- nonfinite floats: v2 does what the v1 body does

NONFINITE = [math.nan, math.inf, -math.inf]


def _config_json(value: pb.ConfigValue) -> Any:
    kind = value.WhichOneof("kind")
    if kind == "list_value":
        return [_config_json(item) for item in value.list_value.values]
    if kind == "map_value":
        return {name: _config_json(item) for name, item in value.map_value.values.items()}
    return None if kind == "null_value" else getattr(value, kind)


@pytest.mark.parametrize("value", NONFINITE)
def test_nonfinite_loss_config_values_reach_either_trainer_as_null(connect, value):
    # v1 writes loss_fn_config in pydantic's JSON mode, so a NaN or infinity reaches a Python trainer as null.
    config = {"x": value, "nested": [value, {"y": value}], "kept": 0.5}
    python, rust = FakePythonTrainer(), FakeV2Trainer()
    for trainer in (python, rust):
        client = connect(trainer).create_training_client("test/model")
        client.forward_backward([_fb_datum([1, 2])], "cross_entropy", config).result(timeout=10)
    sent = next(body for op, body in python.v1_calls if op == "forward_backward")
    assert sent["forward_backward_input"]["loss_fn_config"] == {"x": None, "nested": [None, {"y": None}], "kept": 0.5}
    body = next(body for op, _, body in rust.calls if op == "forward_backward")
    v2 = pb.TrainingRequest.FromString(body).loss_fn_config
    assert {name: _config_json(item) for name, item in v2.items()} == sent["forward_backward_input"]["loss_fn_config"]


def _json_error(value: float) -> str:
    """The running Python's text for a nonfinite float in strict JSON (3.12 appends the value)."""
    with pytest.raises(ValueError) as failed:
        json.dumps(value, allow_nan=False)
    return str(failed.value)


def _failure_on_both_wires(connect, call) -> list[tuple[str, str, list[str], str]]:
    """Run ``call`` on a Python (v1) and a v2 trainer: its error, what reached the trainer, and the next call."""
    outcomes = []
    for trainer in (FakePythonTrainer(), FakeV2Trainer()):
        client = connect(trainer).create_training_client("test/model")
        with pytest.raises(ValueError) as failed:
            call(client).result(timeout=10)
        calls = trainer.v1_calls if isinstance(trainer, FakePythonTrainer) else trainer.calls
        reached = [op for op, *_ in calls if op != "retrieve_future"]
        try:
            client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
            after = "ok"
        except Exception as error:  # noqa: BLE001 - the outcome is what is compared
            after = f"{type(error).__name__}: {error}"
        outcomes.append((type(failed.value).__name__, str(failed.value), reached, after))
    return outcomes


@pytest.mark.parametrize(
    "params,first",
    [
        ({"learning_rate": math.nan}, math.nan),
        ({"beta1": math.inf, "eps": math.nan}, math.inf),
        ({"weight_decay": -math.inf, "grad_clip_norm": math.nan}, -math.inf),
    ],
)
def test_nonfinite_optimizer_values_fail_as_on_v1(connect, params, first):
    # The v1 body cannot hold them: the request fails in the client and never reaches the trainer.
    python, rust = _failure_on_both_wires(connect, lambda client: client.optim_step(types.AdamParams(**params)))
    assert python == rust
    assert python[1] == _json_error(first)
    assert "optim_step" not in python[2]
    # Refused before a sequence ID was reserved, so the model keeps working.
    assert python[3] == "ok"


def test_nonfinite_tensor_values_fail_as_on_v1(connect):
    def call(client):
        datum = _fb_datum([1, 2, 3])
        datum.loss_fn_inputs["weights"] = types.TensorData(
            data=np.array([1.0, -np.inf, np.nan], np.float32), dtype="float32"
        )
        datum.loss_fn_inputs["advantages"] = types.TensorData(data=np.array([np.nan], np.float32), dtype="float32")
        return client.forward_backward([_fb_datum([4, 5]), datum], "cross_entropy")

    python, rust = _failure_on_both_wires(connect, call)
    assert python == rust
    # The first nonfinite value in body order: datums, then each datum's inputs in order.
    assert python[1] == _json_error(-math.inf)
    assert "forward_backward" not in python[2]
    assert python[3] == "ok"


def test_finite_float_inputs_encode_unchanged():
    datum = _fb_datum([1, 2])
    request = codec.encode_training_request(seq_id=1, data=[datum], loss_fn="ppo", loss_fn_config={"x": 1e300})
    assert request.loss_fn_config["x"].float_value == 1e300
    optim = codec.encode_optim_step(seq_id=1, optim_params=types.AdamParams(learning_rate=0.0, eps=1e-300))
    assert optim.adam_params.eps == 1e-300


@pytest.mark.parametrize("trainer_type", [FakeV2Trainer, FakePythonTrainer])
@pytest.mark.parametrize("method", ["forward", "forward_backward"])
def test_non_string_loss_rejected_before_reserving_sequence(connect, trainer_type, method):
    trainer = trainer_type()
    client = connect(trainer).create_training_client("test/model")
    with pytest.raises(TypeError, match="loss_fn must be a string"):
        getattr(client, method)([_fb_datum([1])], 42)
    assert client._request_id_counter == 0
    client.forward_backward([_fb_datum([2])], "cross_entropy").result(timeout=10)
    if isinstance(trainer, FakeV2Trainer):
        bodies = [pb.TrainingRequest.FromString(body) for op, _, body in trainer.calls if op == "forward_backward"]
        assert [body.seq_id for body in bodies] == [1]
    else:
        assert [body["seq_id"] for op, body in trainer.v1_calls if op == "forward_backward"] == [1]


def test_known_loss_preflight_is_opt_in_and_preserves_sequence(connect):
    trainer = FakeV2Trainer()
    client = connect(trainer).create_training_client("test/model")
    with pytest.raises(ValueError, match="Unknown SDK loss_fn=.*cross_entropyy"):
        client.validate_loss_capabilities(cast(types.LossFnType, "cross_entropyy"), require_known_loss=True)
    assert client._request_id_counter == 0
    client.validate_loss_capabilities("cross_entropy", require_known_loss=True)
    # A newer server may support names this SDK does not list yet.
    future_loss = cast(types.LossFnType, "loss_added_later")
    client.validate_loss_capabilities(future_loss)
    client.forward_backward([_fb_datum([1])], future_loss).result(timeout=10)
    client.forward_backward([_fb_datum([2])], "cross_entropy").result(timeout=10)
    bodies = [pb.TrainingRequest.FromString(body) for op, _, body in trainer.calls if op == "forward_backward"]
    assert [(body.seq_id, body.loss_fn) for body in bodies] == [(1, "loss_added_later"), (2, "cross_entropy")]


@pytest.mark.parametrize("parallel", [True, False])
def test_v2_trainer_rejects_unsupported_inputs_before_reserving_sequence(connect, parallel):
    trainer = FakeV2Trainer()
    service = connect(trainer, parallel=parallel)
    client = service.create_training_client("test/model")
    asset = _fb_datum([1, 2])
    asset.model_input.chunks.append(
        types.ImageAssetPointerChunk(format="png", location="gs://b/i.png", expected_tokens=1)
    )
    with pytest.raises(codec.V2UnsupportedError, match="image_asset_pointer input chunks"):
        client.forward_backward([asset], "cross_entropy")
    with pytest.raises(codec.V2UnsupportedError, match="logprobs only"):
        client.forward_projection([_fb_datum([1])])
    sparse = _fb_datum([1, 2])
    sparse.loss_fn_inputs["weights"] = types.TensorData(
        data=[1.0], dtype="float32", shape=[1, 2], sparse_crow_indices=[0, 1], sparse_col_indices=[1]
    )
    # Sparse 2-D inputs (e.g. from Datum's auto-CSR conversion) are densified for v2.
    client.forward_backward([sparse], "cross_entropy").result(timeout=10)
    client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
    seq_ids = [pb.TrainingRequest.FromString(body).seq_id for op, _, body in trainer.calls if op == "forward_backward"]
    assert seq_ids == [1, 2]


def test_wire_input_check_runs_before_a_caller_reserves_a_sequence_id(connect):
    # Callers that reserve sequence IDs themselves (the Shape CI clients) check first.
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    top = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2], top_sampling_references=refs(2)),
        loss_fn_inputs={"target_tokens": types.TensorData(data=np.array([2, 0]), dtype="int64")},
    )
    with pytest.raises(codec.V2UnsupportedError, match="top_sampling_references"):
        client._check_wire_inputs([top], "cross_entropy", None)
    client.forward_backward([_fb_datum([1])], "cross_entropy").result(timeout=10)
    body = next(body for op, _, body in trainer.calls if op == "forward_backward")
    assert pb.TrainingRequest.FromString(body).seq_id == 1


def test_references_reach_a_v2_trainer(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    datum = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2, 3], routing_matrices=refs(3), sampling_mask_references=refs(3)),
        loss_fn_inputs={
            "target_tokens": types.TensorData(data=np.array([2, 3, 0]), dtype="int64"),
            "logprobs": types.TensorData(data=np.array([-1.0, -1.0, 0.0], np.float32), dtype="float32"),
            "advantages": types.TensorData(data=np.array([1.0, 1.0, 0.0], np.float32), dtype="float32"),
        },
    )
    client.forward_backward([datum], "reinforce").result(timeout=10)
    body = next(body for op, _, body in trainer.calls if op == "forward_backward")
    request = pb.TrainingRequest.FromString(body)
    sent = request.data[0]
    assert sent.routing.length == 3 and sent.sampling_mask.files[0].store_id == "store-a"


def _mc_capable_create_model(operation: str, _body: bytes) -> list[pb.FutureResponse]:
    if operation != "create_model":
        return []
    response = pb.FutureResponse()
    response.create_model.model_id = "model-1"
    response.create_model.r3_store_id = "store-a"
    response.create_model.loss_capabilities.supports_reinforce = True
    response.create_model.loss_capabilities.supports_mc_score_centering = True
    return [response]


def test_extra_sampling_references_reach_a_v2_trainer_that_advertises_them(connect):
    datum = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2, 3], sample_extra_references=refs(3)),
        loss_fn_inputs={
            "target_tokens": types.TensorData(data=np.array([2, 3, 0]), dtype="int64"),
            "logprobs": types.TensorData(data=np.array([-1.0, -1.0, 0.0], np.float32), dtype="float32"),
            "advantages": types.TensorData(data=np.array([1.0, 1.0, 0.0], np.float32), dtype="float32"),
        },
    )
    plain = connect(FakeV2Trainer()).create_training_client("test/model")
    assert plain.supports_mc_score_centering is False
    with pytest.raises(ValueError, match="extra sampling score centering"):
        plain.forward_backward([datum], "reinforce", {"score_centering": True})

    trainer = FakeV2Trainer(futures=_mc_capable_create_model)
    client = connect(trainer).create_training_client("test/model")
    assert client.supports_mc_score_centering is True
    client.forward_backward([datum], "reinforce", {"score_centering": True}).result(timeout=10)
    body = next(body for op, _, body in trainer.calls if op == "forward_backward")
    sent = pb.TrainingRequest.FromString(body).data[0]
    assert sent.sample_extra.length == 3 and sent.sample_extra.files[0].store_id == "store-a"
    assert sent.sample_extra.spans[0].file_index == 0 and sent.sample_extra.spans[0].count == 3


def test_v2_session_calls_carry_the_training_session_header(connect):
    from fireworks.training.sdk._core.lib.telemetry import Telemetry

    trainer = FakeV2Trainer()
    service = connect(trainer)
    holder = service.holder
    telemetry = object.__new__(Telemetry)
    telemetry._tinker_provider = holder
    batch = types.TelemetryBatch(platform="Linux", sdk_version="1", session_id="sess-1", events=[])
    assert holder.run_coroutine_threadsafe(telemetry._send_batch(batch)).result(timeout=10).status == "accepted"

    async def heartbeat():
        with holder.aclient(transport_pool()) as client:
            await transport.call(
                client,
                "session_heartbeat",
                pb.SessionHeartbeatRequest(),
                pb.SessionHeartbeatResponse,
                session_id=holder.get_session_id(),
            )

    holder.run_coroutine_threadsafe(heartbeat()).result(timeout=10)
    for operation in ("telemetry", "session_heartbeat"):
        headers = next(h for op, h, _ in trainer.calls if op == operation)
        assert headers[transport.TRAINING_SESSION_HEADER.lower()] == "sess-1"
        assert "x-fireworks-session-id" not in headers
    assert trainer.v1_calls == []


def transport_pool():
    from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType

    return ClientConnectionPoolType.SESSION


def test_v2_adapter_load_and_a_call_without_a_v2_form(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    loaded = client.load_adapter("accounts/a/models/adapter").result(timeout=10)
    # As from a v1 trainer: the ref names the adapter and no storage path is returned.
    assert (loaded.adapter_ref, loaded.adapter_path, loaded.lora_rank) == ("accounts/a/models/adapter", None, 8)
    with pytest.raises(codec.V2UnsupportedError, match="image_asset_pointer"):
        datum = _fb_datum([1, 2])
        datum.model_input.chunks.append(
            types.ImageAssetPointerChunk(format="png", location="gs://b/i.png", expected_tokens=1)
        )
        client.forward_backward([datum], "cross_entropy")
    # The rejected call reserved no sequence ID: the next operation follows load_adapter.
    assert client.save_state("after").result(timeout=10).path == "dcp/after"
    seq_ids = [
        message.FromString(body).seq_id
        for op, _, body in trainer.calls
        for name, message in (("load_adapter", pb.LoadAdapterRequest), ("save_weights", pb.SaveWeightsRequest))
        if op == name
    ]
    assert seq_ids == [1, 2]


def test_request_without_a_v2_form_runs_on_v1_without_deciding():
    state = WireState("trainer")

    async def v2():
        raise codec.V2UnsupportedError("no v2 field")

    async def v1():
        return "v1"

    assert _run(state.negotiate(v1, v2)) == "v1"
    assert state.wire is None

    async def upgrade_required():
        raise _status(426)

    with pytest.raises(codec.V2UnsupportedError, match="no v2 field"):
        _run(state.negotiate(upgrade_required, v2))
    assert state.wire == "v2"


def test_python_trainer_keeps_v1_only_options(connect):
    trainer = FakePythonTrainer()
    service = connect(trainer)
    client = service.create_training_client("test/model", user_metadata={"step": 3})
    assert client.model_id == "model-v1"
    create = [body for op, body in trainer.v1_calls if op == "create_model"]
    assert create[0]["user_metadata"] == {"step": 3}


def test_load_adapter_results_match_on_both_wires():
    # A v1 trainer's JSON (exclude_none) and the v2 result decode to the same response.
    v1 = LoadAdapterResponse.model_validate(
        {"model_id": "m", "adapter_ref": "accounts/a/models/x", "lora_rank": 16, "type": "load_adapter"}
    )
    response = pb.FutureResponse()
    response.load_adapter.MergeFrom(pb.LoadAdapterResult(model_id="m", adapter_ref="accounts/a/models/x", lora_rank=16))
    v2 = codec.decode_future_result(response, LoadAdapterResponse, httpx.Headers())
    assert v2 == v1 and v2.adapter_path is None


def _sampler_body(trainer: FakeV2Trainer) -> pb.SaveWeightsForSamplerRequest:
    return pb.SaveWeightsForSamplerRequest.FromString(
        [body for op, _, body in trainer.calls if op == "save_weights_for_sampler"][-1]
    )


@pytest.mark.parametrize("rounding", ["stochastic", "nearest", None])
def test_v2_merged_export_carries_its_rounding(connect, rounding):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    client.save_weights_for_sampler_ext("merged", checkpoint_type="merged_base", export_rounding=rounding)
    body = _sampler_body(trainer)
    assert body.checkpoint_type == "merged_base" and body.export_precision == "source"
    assert body.export_rounding == (rounding or "")
    # Validated before anything is sent, as on v1.
    with pytest.raises(ValueError, match="merged_base"):
        client.save_weights_for_sampler_ext("base", checkpoint_type="base", export_rounding="nearest")
    with pytest.raises(ValueError, match="export_rounding must be one of"):
        client.save_weights_for_sampler_ext("odd", checkpoint_type="merged_base", export_rounding="up")
    assert len([op for op, _, _ in trainer.calls if op == "save_weights_for_sampler"]) == 1


def _calibration_dict(message: pb.DecisionCalibration) -> dict[str, Any]:
    return {
        "contract": message.contract,
        "objective": message.objective,
        "temperature": dict(message.temperature),
        "fit_rows": dict(message.fit_rows),
        "metrics": {group: dict(values.values) for group, values in message.metrics.items()},
    }


def test_decision_calibration_carries_every_field_v1_sends():
    calibration = DecisionCalibration(
        contract="systemone-letter-v2",
        temperature={"noul": 2, "choice": 0.75},
        fit_rows={"noul": 120, "score": 0},
        metrics={"held_out": {"nll": 0.5, "ece": 1}, "empty": {}},
    )
    metadata = SamplerCheckpointMetadata(decision_calibration=calibration)
    request = codec.encode_save_weights_for_sampler(seq_id=1, path="s", ttl_seconds=None, metadata=metadata)
    wire = request.metadata.decision_calibration
    assert wire.HasField("contract") and wire.HasField("objective")
    # The same values v1 sends as metadata.model_dump(mode="json").
    assert {"decision_calibration": _calibration_dict(wire)} == metadata.model_dump(mode="json")
    assert type(wire.temperature["noul"]) is float and wire.fit_rows["noul"] == 120

    defaults = codec.encode_save_weights_for_sampler(
        seq_id=1,
        path="s",
        ttl_seconds=None,
        metadata=SamplerCheckpointMetadata(decision_calibration=DecisionCalibration(temperature={})),
    ).metadata.decision_calibration
    assert (defaults.contract, defaults.objective) == ("systemone-letter-v1", "nll")
    assert not defaults.temperature and not defaults.fit_rows and not defaults.metrics

    empty = codec.encode_save_weights_for_sampler(
        seq_id=1, path="s", ttl_seconds=None, metadata=SamplerCheckpointMetadata()
    )
    assert empty.HasField("metadata") and not empty.metadata.HasField("decision_calibration")
    absent = codec.encode_save_weights_for_sampler(seq_id=1, path="s", ttl_seconds=None)
    assert not absent.HasField("metadata")


def test_v2_sampler_export_carries_decision_calibration(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    metadata = SamplerCheckpointMetadata(
        decision_calibration=DecisionCalibration(temperature={"score": 1.5}, fit_rows={"score": 40})
    )
    result = client.save_weights_for_sampler_ext("calibrated", metadata=metadata)
    body = _sampler_body(trainer)
    assert body.path == result.snapshot_name
    assert {"decision_calibration": _calibration_dict(body.metadata.decision_calibration)} == metadata.model_dump(
        mode="json"
    )
    # A plain export sends no metadata.
    client.save_weights_for_sampler_ext("plain")
    assert not _sampler_body(trainer).HasField("metadata")


def test_v2_ignores_options_a_v1_trainer_ignores(connect):
    # Python trainers drop save_state(overwrite=...) and weights_access_token; v2 has no
    # field for either and sends the call without them, on the core client as on v1.
    from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient

    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    assert TrainingClient.save_state(client, "ckpt", overwrite=True).result(timeout=10).path == "dcp/ckpt"
    loaded = TrainingClient.load_state(client, "ckpt", weights_access_token="token").result(timeout=10)
    assert loaded.path == "ckpt"
    restored = TrainingClient.load_state_with_optimizer(client, "ckpt", weights_access_token="token")
    assert restored.result(timeout=10).path == "ckpt"
    bodies = [(op, body) for op, _, body in trainer.calls if op in ("save_weights", "load_weights")]
    assert [op for op, _ in bodies] == ["save_weights", "load_weights", "load_weights"]
    assert pb.SaveWeightsRequest.FromString(bodies[0][1]) == pb.SaveWeightsRequest(seq_id=1, path="ckpt")
    assert pb.LoadWeightsRequest.FromString(bodies[1][1]) == pb.LoadWeightsRequest(seq_id=2, path="ckpt")
    assert pb.LoadWeightsRequest.FromString(bodies[2][1]).optimizer is True
    assert b"token" not in b"".join(body for _, body in bodies)


class _FakePythonWeightsTrainer(FakePythonTrainer):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        operation = request.url.path.rsplit("/", 1)[-1]
        if "/api/v1/" in request.url.path and operation in ("save_weights", "load_weights"):
            body = json.loads(request.content)
            self.v1_calls.append((operation, body))
            self.pending[operation] = {"type": operation, "path": body["path"]}
            return httpx.Response(200, json={"request_id": operation})
        return super().__call__(request)


def test_v1_still_sends_overwrite_and_access_token(connect):
    from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient

    trainer = _FakePythonWeightsTrainer()
    service = connect(trainer)
    client = service.create_training_client("test/model")
    TrainingClient.save_state(client, "ckpt", overwrite=True).result(timeout=10)
    TrainingClient.load_state(client, "ckpt", weights_access_token="token").result(timeout=10)
    calls = dict((op, body) for op, body in trainer.v1_calls if op in ("save_weights", "load_weights"))
    assert calls["save_weights"]["overwrite"] is True
    assert calls["load_weights"]["weights_access_token"] == "token"


# user_metadata as a v1 SDK sends it, and the strings the gateway's translator makes of it
# (trainingv1compat stringMap pins the same pairs).
USER_METADATA = {
    "text": "x",
    "empty": "",
    "none": None,
    "int": 3,
    "float": 1.0,
    "small": 1e-05,
    "big": 1e20,
    "huge": 10**30,
    "flag": True,
    "list": [1, "\u00e9", None, float("nan")],
    "nested": {"k": None, "z": 1, "a": [2.5]},
    "tuple": (1, 2),
    "escapes": '\u2028<>&"',
    "nan": float("nan"),
    "when": datetime.datetime(2024, 1, 2, 3, 4, 5),
    "decimal": decimal.Decimal("1.50"),
}
USER_METADATA_STRINGS = {
    "text": "x",
    "empty": "",
    "none": "",
    "int": "3",
    "float": "1.0",
    "small": "1e-05",
    "big": "1e+20",
    "huge": "1000000000000000000000000000000",
    "flag": "true",
    "list": '[1,"\u00e9",null,null]',
    "nested": '{"k":null,"z":1,"a":[2.5]}',
    "tuple": "[1,2]",
    "escapes": '\u2028<>&"',
    "nan": "",
    "when": "2024-01-02T03:04:05",
    "decimal": "1.50",
}


def test_user_metadata_strings_match_the_translated_v1_body():
    session = codec.encode_create_session(tags=[], user_metadata=USER_METADATA, sdk_version="1", project_id=None)
    assert dict(session.user_metadata) == USER_METADATA_STRINGS
    model = codec.encode_create_model(model_seq_id=1, base_model="m", user_metadata=USER_METADATA, lora_config=None)
    assert dict(model.user_metadata) == USER_METADATA_STRINGS
    # The JSON text is the v1 body's own: exactly what the translator reads.
    v1 = httpx.Request(
        "POST",
        "http://localhost",
        json=types.CreateSessionRequest(tags=[], user_metadata=USER_METADATA, sdk_version="1").model_dump(
            exclude_none=True, mode="json"
        ),
    ).content.decode()
    for key in ("int", "float", "small", "big", "huge", "flag", "list", "nested", "tuple"):
        assert f'"{key}":{USER_METADATA_STRINGS[key]}' in v1, key
    # Hotload headers stay strings only.
    with pytest.raises(codec.V2UnsupportedError, match="strings"):
        codec._string_map("hotload_headers", {"h": 1})


def test_v2_create_model_sends_non_string_user_metadata(connect):
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_training_client("test/model", user_metadata={"step": 3, "tags": ["a"]})
    assert client.wire == "v2" and trainer.v1_calls == []
    create = [body for op, _, body in trainer.calls if op == "create_model"][0]
    assert dict(pb.CreateModelRequest.FromString(create).user_metadata) == {"step": "3", "tags": '["a"]'}


def test_the_sdk_creates_and_steps_adamw_models_only(connect):
    # The public API selects no optimizer (design.mdx: no DiMuon selection), so every
    # model is AdamW: create_model leaves optimizer empty and optim_step sends adam_params.
    trainer = FakeV2Trainer()
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    client.optim_step(types.AdamParams(learning_rate=1e-5)).result(timeout=10)
    create = pb.CreateModelRequest.FromString(next(body for op, _, body in trainer.calls if op == "create_model"))
    step = pb.OptimStepRequest.FromString(next(body for op, _, body in trainer.calls if op == "optim_step"))
    assert create.optimizer == ""
    assert step.HasField("adam_params") and not step.HasField("optimizer_params")


def _rollout_refs(length: int = 5, store_id: str = "r3-store") -> dict:
    return {
        "length": length,
        "files": [
            {
                "store_id": store_id,
                "file_id": "00000000-0000-0000-0000-000000000001",
                "format": "parquet_v1",
                "row_count": length,
                "expires_at": 1_900_000_000,
            }
        ],
        "spans": [
            {
                "file_index": 0,
                "file_row_start": 0,
                "input_token_start": 0,
                "count": length,
            }
        ],
    }


def test_datum_rollout_tokens_and_scalar_advantage_encode_on_v2():
    rollout = _rollout_refs(length=5)
    side = _rollout_refs(length=4)
    model_input = types.ModelInput.from_rollout_tokens(
        rollout,
        routing_matrices=side,
        sampling_mask_references=side,
        sample_extra_references=side,
    )
    assert model_input.chunks == []
    assert model_input.length == 4
    datum = types.Datum(model_input=model_input, loss_fn_inputs={}, advantage=0.0)
    req = codec.encode_training_request(seq_id=3, data=[datum], loss_fn="reinforce", loss_fn_config=None)
    parsed = pb.TrainingRequest.FromString(req.SerializeToString())
    assert parsed.seq_id == 3
    assert len(parsed.data) == 1
    assert len(parsed.data[0].chunks) == 0
    assert parsed.data[0].rollout_tokens.length == 5
    assert parsed.data[0].rollout_tokens.files[0].store_id == "r3-store"
    assert parsed.data[0].routing.length == 4
    assert parsed.data[0].sampling_mask.length == 4
    assert parsed.data[0].sample_extra.length == 4
    assert parsed.data[0].HasField("advantage")
    assert parsed.data[0].advantage == 0.0


def test_datum_rollout_tokens_validation_rejects_bad_inputs():
    rollout = _rollout_refs(length=5)
    mixed = types.ModelInput(chunks=[types.EncodedTextChunk(tokens=[1, 2])], rollout_tokens_references=rollout)
    with pytest.raises(ValueError, match="mutually exclusive"):
        codec.check_training_data([types.Datum(model_input=mixed, loss_fn_inputs={})])

    gap = {
        "length": 4,
        "files": rollout["files"],
        "spans": [{"input_token_start": 0, "count": 4}],
    }
    with pytest.raises(ValueError, match="gap"):
        types.ModelInput.from_rollout_tokens(gap)

    with pytest.raises(ValueError, match="both scalar advantage"):
        types.Datum(
            model_input=types.ModelInput.from_rollout_tokens(rollout),
            loss_fn_inputs={"advantages": types.TensorData.from_numpy(np.zeros(4, dtype=np.float32))},
            advantage=1.0,
        )

    with pytest.raises(TypeError, match="Datum.advantage"):
        types.Datum(model_input=types.ModelInput.from_rollout_tokens(rollout), advantage=True)  # type: ignore[arg-type]

    nonfinite = types.Datum(model_input=types.ModelInput.from_rollout_tokens(rollout), advantage=float("nan"))
    with pytest.raises(ValueError, match="JSON compliant"):
        codec.check_finite_inputs([nonfinite])

    rollout_input = types.ModelInput.from_rollout_tokens(rollout)
    with pytest.raises(ValueError, match="rollout_tokens_references"):
        rollout_input.to_ints()
    assert types.ModelInput.empty().to_ints() == []

    with pytest.raises(ValueError, match="at least 2 tokens"):
        types.ModelInput.from_rollout_tokens(_rollout_refs(1))

    with pytest.raises(ValueError, match="routing_matrices must cover every model input position"):
        types.ModelInput.from_rollout_tokens(_rollout_refs(5), routing_matrices=_rollout_refs(2))

    from fireworks.training.sdk._core.lib._pydantic_conv import to_pydantic_input

    pydantic_fbi = to_pydantic_input(
        types.ForwardBackwardInput(
            data=[types.Datum(model_input=types.ModelInput.from_ints([1, 2]), loss_fn_inputs={}, advantage=1.25)],
            loss_fn="importance_sampling",
        )
    )
    assert pydantic_fbi.model_dump(mode="json")["data"][0]["advantage"] == pytest.approx(1.25)


def test_training_client_rejects_rollout_tokens_without_trainer_capability_and_stays_usable(connect):
    trainer = FakeV2Trainer(supports_rollout_tokens_references=False)
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    assert client.supports_rollout_tokens_references is False

    rollout_datum = types.Datum(
        model_input=types.ModelInput.from_rollout_tokens(_rollout_refs(5, store_id="store-a")),
        loss_fn_inputs={},
        advantage=1.25,
    )
    with pytest.raises(ValueError, match="does not advertise rollout_tokens_references"):
        client.forward_backward([rollout_datum], "importance_sampling")

    # Inherited base TrainingClient v2 path must also enforce the capability check.
    from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient as CoreTrainingClient

    with pytest.raises(ValueError, match="does not advertise rollout_tokens_references"):
        CoreTrainingClient._run_fwd_bwd(client, [rollout_datum], "importance_sampling", None)

    # Scalar Datum.advantage alone must name Datum.advantage in the capability error.
    scalar_only_datum = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2, 3]),
        loss_fn_inputs={},
        advantage=0.5,
    )
    with pytest.raises(ValueError, match="Datum.advantage"):
        client.forward_backward([scalar_only_datum], "importance_sampling")

    # Ordinary inline training must remain usable and start at seq_id=1.
    inline_datum = types.Datum(
        model_input=types.ModelInput.from_ints([1, 2, 3]),
        loss_fn_inputs={
            "target_tokens": types.TensorData.from_numpy(np.array([2, 3, 4], dtype=np.int64)),
            "weights": types.TensorData.from_numpy(np.array([1.0, 1.0, 1.0], dtype=np.float32)),
        },
    )
    client.forward_backward([inline_datum], "cross_entropy").result(timeout=10)
    fb_calls = [pb.TrainingRequest.FromString(body) for op, _, body in trainer.calls if op == "forward_backward"]
    assert len(fb_calls) == 1
    assert fb_calls[0].seq_id == 1


def test_training_client_rollout_tokens_shares_seq_id_with_save_and_optim_step(connect):
    trainer = FakeV2Trainer(supports_rollout_tokens_references=True)
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    assert client.supports_rollout_tokens_references is True

    # Bad input must fail before reserving a seq_id.
    foreign = types.Datum(model_input=types.ModelInput.from_rollout_tokens(_rollout_refs(5, store_id="other-store")))
    with pytest.raises(ValueError, match="different shared storage domain"):
        client.forward_backward([foreign], "importance_sampling")
    nonfinite = types.Datum(
        model_input=types.ModelInput.from_rollout_tokens(_rollout_refs(5, store_id="store-a")),
        loss_fn_inputs={},
        advantage=float("nan"),
    )
    with pytest.raises(ValueError, match="JSON compliant"):
        client.forward_backward([nonfinite], "importance_sampling")

    client.save_state("ckpt-0").result(timeout=10)
    datum = types.Datum(
        model_input=types.ModelInput.from_rollout_tokens(_rollout_refs(5, store_id="store-a")),
        loss_fn_inputs={},
        advantage=1.25,
    )
    client.forward_backward([datum], "importance_sampling").result(timeout=10)
    client.optim_step(types.AdamParams(learning_rate=1e-5)).result(timeout=10)

    seq_ids = []
    fb_req = None
    for op, _, body in trainer.calls:
        if op == "save_weights":
            seq_ids.append((op, pb.SaveWeightsRequest.FromString(body).seq_id))
        elif op == "forward_backward":
            fb_req = pb.TrainingRequest.FromString(body)
            seq_ids.append((op, fb_req.seq_id))
        elif op == "optim_step":
            seq_ids.append((op, pb.OptimStepRequest.FromString(body).seq_id))

    assert seq_ids == [("save_weights", 1), ("forward_backward", 2), ("optim_step", 3)]
    assert fb_req is not None
    assert fb_req.data[0].rollout_tokens.length == 5
    assert fb_req.data[0].HasField("advantage")
    assert fb_req.data[0].advantage == pytest.approx(1.25)


def test_rollout_tokens_supported_capability_and_batch_metadata_validation(connect):
    from fireworks.training.sdk.routing import (
        RoutingReferences,
        validate_rollout_tokens_batch,
        validate_rollout_tokens_references,
    )

    trainer = FakeV2Trainer(supports_rollout_tokens_references=True)
    service = connect(trainer)
    client = service.create_lora_training_client("test/model", rank=8)
    assert client.rollout_tokens_supported is True

    # v1 downgrade or missing r3_store_id disables rollout_tokens_supported.
    client._trainer_wire()._select("v1", "test rollback")
    assert client.rollout_tokens_supported is False
    client._trainer_wire()._select("v2", "test restore")
    assert client.rollout_tokens_supported is True
    orig_store = client.r3_store_id
    client.r3_store_id = None
    assert client.rollout_tokens_supported is False
    client.r3_store_id = orig_store

    # Conflicting metadata for the same (store_id, file_id) within a single ref or across datums is rejected.
    conflicting = RoutingReferences(
        length=4,
        files=(
            {
                "store_id": "store-a",
                "file_id": "00000000-0000-0000-0000-000000000001",
                "format": "parquet_v1",
                "row_count": 4,
                "expires_at": 1_900_000_000,
            },
            {
                "store_id": "store-a",
                "file_id": "00000000-0000-0000-0000-000000000001",
                "format": "parquet_v1",
                "row_count": 5,
                "expires_at": 1_900_000_000,
            },
        ),
        spans=(
            {"file_index": 0, "file_row_start": 0, "input_token_start": 0, "count": 2},
            {"file_index": 1, "file_row_start": 2, "input_token_start": 2, "count": 2},
        ),
    )
    with pytest.raises(ValueError, match="Conflicting metadata"):
        validate_rollout_tokens_references(conflicting, store_id="store-a")

    ref_a = _rollout_refs(5, store_id="store-a")
    ref_b = _rollout_refs(5, store_id="store-a")
    ref_b["files"][0]["expires_at"] = 1_900_000_001
    with pytest.raises(ValueError, match="Conflicting metadata across datums"):
        validate_rollout_tokens_batch([ref_a, ref_b], store_id="store-a")
    with pytest.raises(ValueError, match="Conflicting metadata across datums"):
        client.forward_backward(
            [
                types.Datum(model_input=types.ModelInput.from_rollout_tokens(ref_a), advantage=1.0),
                types.Datum(model_input=types.ModelInput.from_rollout_tokens(ref_b), advantage=1.0),
            ],
            "importance_sampling",
        )
    with pytest.raises(ValueError, match="expired or within min_ttl_seconds"):
        validate_rollout_tokens_batch([ref_a], store_id="store-a", now=1_900_000_000 - 10, min_ttl_seconds=60)
