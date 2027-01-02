"""Tests for fireworks.training.sdk.client — session ID, snapshot names, checkpoint resolution."""

from __future__ import annotations

import json
import base64
import pickle
import asyncio
import logging
import warnings
from types import SimpleNamespace
from threading import Event, RLock, Thread
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from concurrent.futures import Future, ThreadPoolExecutor

import httpx
import numpy as np
import torch
import pytest

from fireworks.training.sdk import types
from fireworks.training.sdk._core import TrainingError, TrainingClient as CoreTrainingClient
from fireworks.training.sdk.client import (
    FIRETITAN_TINKER_CLIENT_CONFIG,
    PARALLEL_CHUNK_SEND_CONCURRENCY_ENV,
    DEFAULT_PARALLEL_CHUNK_SEND_CONCURRENCY,
    SaveSamplerResult,
    GradNormMetricsMode,
    FiretitanServiceClient,
    FiretitanSamplingClient,
    FiretitanTrainingClient,
    generate_session_id,
    _CreateModelResponse,
    _run_id_from_model_id,
    qualify_snapshot_name,
    _count_response_tokens,
    _is_serverless_session_id,
    _serverless_caller_headers,
    _BaseOnlyCreateModelRequest,
    _parallel_chunk_send_concurrency,
    _check_cos_similarity_matrix_single_chunk,
)
from fireworks.training.sdk.managed import (
    _ManagedTinkerConfig,
    _TinkerSamplerBackend,
    _build_trainer_job_config,
    _create_or_reattach_deployment_result,
)
from fireworks.training.sdk._constants import CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO
from fireworks.training.sdk.deployment import DeploymentConfig
from fireworks.training.sdk._core.lib._auth_token_provider import ApiKeyAuthProvider as _FireworksApiKeyAuthProvider
from fireworks.training.sdk._core.lib.public_interfaces.api_future import AwaitableConcurrentFuture

# ---------------------------------------------------------------------------
# generate_session_id
# ---------------------------------------------------------------------------


class TestGenerateSessionId:
    def test_length(self):
        sid = generate_session_id()
        assert len(sid) == 8

    def test_hex_chars(self):
        sid = generate_session_id()
        int(sid, 16)  # raises ValueError if not hex

    def test_unique_across_calls(self):
        ids = {generate_session_id() for _ in range(100)}
        assert len(ids) == 100


# ---------------------------------------------------------------------------
# qualify_snapshot_name
# ---------------------------------------------------------------------------


class TestQualifySnapshotName:
    def test_basic(self):
        assert qualify_snapshot_name("a1b2c3d4", "step-0-base") == "step-0-base-a1b2c3d4"

    def test_separator_is_dash(self):
        result = qualify_snapshot_name("deadbeef", "ckpt")
        assert "/" not in result
        assert result == "ckpt-deadbeef"


# ---------------------------------------------------------------------------
# FiretitanTrainingClient — checkpoint name reuse detection
# ---------------------------------------------------------------------------


class TestWarnIfNameReused:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        return client

    def test_first_use_no_warning(self, caplog):
        client = self._make_client()
        with caplog.at_level(logging.WARNING):
            client._warn_if_name_reused("step-0", client._saved_sampler_names, "Sampler")
        assert "already used" not in caplog.text

    def test_duplicate_warns(self, caplog):
        client = self._make_client()
        client._saved_sampler_names.add("step-0")
        with caplog.at_level(logging.WARNING):
            client._warn_if_name_reused("step-0", client._saved_sampler_names, "Sampler")
        assert "already used" in caplog.text


# ---------------------------------------------------------------------------
# resolve_checkpoint_path
# ---------------------------------------------------------------------------


class TestResolveCheckpointPath:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        client.holder = SimpleNamespace(
            _client_config=SimpleNamespace(
                parallel_fwdbwd_chunks=False,
                proto_write_fwdbwd=False,
                proto_compress_fwdbwd=False,
            )
        )
        return client

    @pytest.mark.parametrize(
        "checkpoint_ref",
        [
            "gs://bucket/path",
            "GS://bucket/path",
            "tinker://run/weights/step-1",
            "https://example.test/step-1",
            "/tmp/checkpoint",
            "../checkpoint",
            "phase-1/step-1",
            "cross_job://source-job/../../checkpoint",
            "cross_job://source-job/phase-1/step-1",
        ],
    )
    def test_non_schema_path_is_rejected(self, checkpoint_ref):
        client = self._make_client()
        with pytest.raises(ValueError, match="checkpoint"):
            client.resolve_checkpoint_path(checkpoint_ref)

    def test_relative_name_returned_as_is(self):
        client = self._make_client()
        result = client.resolve_checkpoint_path("step-2")
        assert result == "step-2"

    def test_source_job_id_returns_opaque_ref(self):
        client = self._make_client()
        result = client.resolve_checkpoint_path("step-2", source_job_id="old-job")
        assert result == "cross_job://old-job/step-2"


# ---------------------------------------------------------------------------
# FiretitanTrainingClient.save_state — timeout compatibility
# ---------------------------------------------------------------------------


class TestSaveState:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        return client

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_timeout_waits_for_future(self, mock_save_state):
        client = self._make_client()
        future = MagicMock()
        mock_save_state.return_value = future

        result = client.save_state("step-1", timeout=30)

        assert result is future
        mock_save_state.assert_called_once_with("step-1", ttl_seconds=None, overwrite=False)
        future.result.assert_called_once_with(timeout=30)

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_without_timeout_returns_future_immediately(self, mock_save_state):
        client = self._make_client()
        future = MagicMock()
        mock_save_state.return_value = future

        result = client.save_state("step-1")

        assert result is future
        mock_save_state.assert_called_once_with("step-1", ttl_seconds=None, overwrite=False)
        future.result.assert_not_called()

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_overwrite_true_raises_not_implemented(self, mock_save_state):
        client = self._make_client()

        with pytest.raises(NotImplementedError, match="overwrite=True"):
            client.save_state("step-1", overwrite=True)

        mock_save_state.assert_not_called()

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_save_state_async_rejects_overwrite_true(self, mock_save_state):
        client = self._make_client()

        with pytest.raises(NotImplementedError, match="overwrite=True"):
            asyncio.run(client.save_state_async("step-1", overwrite=True))

        mock_save_state.assert_not_called()

    @pytest.mark.parametrize("name", ["Step-1", "a" * 64, "step-"])
    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_invalid_name_rejected_before_submission(self, mock_save_state, name):
        client = self._make_client()

        with pytest.raises(ValueError, match="Checkpoint name must be"):
            asyncio.run(client.save_state_async(name))

        assert not client._saved_state_names
        mock_save_state.assert_not_called()

    @pytest.mark.parametrize("name", ["", "a" * 63])
    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.save_state")
    def test_generated_and_max_length_names_are_accepted(self, mock_save_state, name):
        self._make_client().save_state(name)
        mock_save_state.assert_called_once_with(name, ttl_seconds=None, overwrite=False)


class TestLoadStateCompatibility:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        return client

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.load_state")
    def test_load_state_passes_through_without_access_token(self, mock_load_state):
        client = self._make_client()
        future = MagicMock()
        mock_load_state.return_value = future

        result = client.load_state("step-1")

        assert result is future
        mock_load_state.assert_called_once_with("step-1", weights_access_token=None)

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.load_state")
    def test_load_state_rejects_non_schema_path(self, mock_load_state):
        client = self._make_client()

        with pytest.raises(ValueError, match="checkpoint"):
            client.load_state("tinker://run/weights/step-1")

        mock_load_state.assert_not_called()

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.load_state")
    def test_load_state_rejects_access_token(self, mock_load_state):
        client = self._make_client()

        with pytest.raises(NotImplementedError, match="weights_access_token"):
            client.load_state("step-1", weights_access_token="token")

        mock_load_state.assert_not_called()

    @patch(
        "fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.load_state_with_optimizer"
    )
    def test_load_state_with_optimizer_rejects_access_token(self, mock_load_state):
        client = self._make_client()

        with pytest.raises(NotImplementedError, match="weights_access_token"):
            client.load_state_with_optimizer("step-1", weights_access_token="token")

        mock_load_state.assert_not_called()


class TestForwardBackward:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        client.holder = SimpleNamespace(
            _client_config=SimpleNamespace(
                parallel_fwdbwd_chunks=False,
                proto_write_fwdbwd=False,
                proto_compress_fwdbwd=False,
            )
        )
        return client

    @pytest.mark.parametrize(
        "weights",
        [
            types.TensorData(data=[0.0, 1.0, 1.0, 0.0], dtype="float32", shape=[4]),
            # Stored nonzeros must count separately even when duplicate sparse columns cancel.
            types.TensorData(
                data=[0.25, -0.25, 0.0],
                dtype="float32",
                shape=[1, 2],
                sparse_crow_indices=[0, 3],
                sparse_col_indices=[0, 0, 1],
            ),
        ],
    )
    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward")
    def test_cross_entropy_adds_response_tokens_from_weights(self, mock_forward_backward, weights):
        client = self._make_client()
        future = MagicMock()
        future.result.return_value = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 3.0},
        )
        mock_forward_backward.return_value = future
        datum = MagicMock(spec=types.Datum)
        datum.advantage = None
        datum.model_input = types.ModelInput.from_ints([1])
        datum.loss_fn_inputs = {
            "weights": weights,
            "target_tokens": types.TensorData(data=[10, 11, 12, 13], dtype="int64", shape=[4]),
        }

        result = client.forward_backward([datum], "cross_entropy").result()

        assert result.metrics["response_tokens"] == 2.0
        mock_forward_backward.assert_called_once_with([datum], "cross_entropy", None)

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward")
    def test_cross_entropy_falls_back_to_target_token_length(self, mock_forward_backward):
        client = self._make_client()
        future = MagicMock()
        future.result.return_value = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 1.0},
        )
        mock_forward_backward.return_value = future
        datum = MagicMock(spec=types.Datum)
        datum.advantage = None
        datum.model_input = types.ModelInput.from_ints([1])
        datum.loss_fn_inputs = {
            "target_tokens": types.TensorData(data=[10, 11, 12], dtype="int64", shape=[3]),
        }

        result = client.forward_backward([datum], "cross_entropy").result()

        assert result.metrics["response_tokens"] == 3.0

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward")
    def test_proto_forward_backward_is_rejected(self, mock_forward_backward):
        client = self._make_client()
        client.holder._client_config.proto_write_fwdbwd = True

        with pytest.raises(NotImplementedError, match="proto forward_backward"):
            datum = types.Datum(model_input=types.ModelInput.from_ints([1]), loss_fn_inputs={})
            client.forward_backward([datum], "cross_entropy")

        mock_forward_backward.assert_not_called()

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward")
    def test_parallel_forward_backward_is_preserved_for_firetitan(self, mock_forward_backward):
        client = self._make_client()
        client.holder._client_config.parallel_fwdbwd_chunks = True
        future = MagicMock()
        mock_forward_backward.return_value = future

        result = client.forward_backward(
            [types.Datum(model_input=types.ModelInput.from_ints([1]), loss_fn_inputs={})], "supervised"
        )

        assert result is future
        assert client.holder._client_config.parallel_fwdbwd_chunks is True


class TestRoutingMatrixChunkSizing:
    @staticmethod
    def _make_client() -> FiretitanTrainingClient:
        client = _bare_training_client()
        client.holder = SimpleNamespace(
            estimate_bytes_count_in_model_input=lambda _model_input: 20,
        )
        return client

    def test_dense_sizing_and_diagnostics_do_not_copy_tensor_lists(self):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2, 3]),
            loss_fn_inputs={
                "target_tokens": types.TensorData(data=[2, 3, 4], dtype="int64"),
                "weights": types.TensorData(data=[0.0, 0.25, -0.25], dtype="float32"),
            },
        )
        with patch.object(types.TensorData, "data", new_callable=PropertyMock) as copied:
            copied.side_effect = AssertionError("Dense values copied to a Python list")
            assert client._estimate_bytes_count(datum) == 80
            assert _count_response_tokens([datum]) == 2.0


class TestParallelChunkSubmission:
    class _ClientContext:
        def __init__(self, training):
            self._training = training

        def __enter__(self):
            return SimpleNamespace(training=self._training)

        def __exit__(self, exc_type, exc, tb):
            return False

    class _ImmediateThreadFuture:
        def __init__(self, coro):
            self._value = asyncio.run(coro)
            self._future = Future()
            self._future.set_result(self._value)

        def future(self):
            return self._future

        def result(self, timeout=None):
            return self._value

        async def result_async(self, timeout=None):
            return self._value

        def __await__(self):
            return self.result_async().__await__()

    class _FakeAPIFuture:
        def __init__(self, _model_cls, _holder, untyped_future, **_kwargs):
            self._value = untyped_future

        def result(self, timeout=None):
            return self._value

        async def result_async(self, timeout=None):
            return self._value

        def __await__(self):
            return self.result_async().__await__()

    class _FakeCombinedAPIFuture:
        def __init__(self, futures, _transform, _holder):
            self._futures = futures

        def result(self, timeout=None):
            return asyncio.run(self.result_async(timeout))

        async def result_async(self, timeout=None):
            return [await future.result_async(timeout) for future in self._futures]

        def __await__(self):
            return self.result_async().__await__()

    def _datum(self, token: int = 1) -> types.Datum:
        return types.Datum(
            model_input=types.ModelInput.from_ints([token, token + 1]),
            loss_fn_inputs={"target_tokens": types.TensorData(data=[token + 1], dtype="int64", shape=[1])},
        )

    @pytest.fixture(autouse=True)
    def _mock_submission_futures(self, monkeypatch):
        monkeypatch.setattr("fireworks.training.sdk.client.CommsV2APIFuture", self._FakeAPIFuture)
        monkeypatch.setattr("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture)
        monkeypatch.setattr("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture)

    def _make_client(self, *, parallel: bool, send_order: list[int], comms: str = "v2"):
        client = _bare_training_client()
        client.model_id = "model"
        client._comms = comms
        client._queue_state_logger = None
        client._turn_counter = 0
        client._turn_waiters = {}
        chunks = [[self._datum(1)], [self._datum(10)], [self._datum(20)]]
        client._chunked_requests = MagicMock(return_value=[(0, chunks[0]), (1, chunks[1]), (2, chunks[2])])

        class _Training:
            async def forward(self, *, request, extra_body=None, max_retries=None):
                assert extra_body == ({"comms": "v2"} if comms == "v2" else None)
                assert max_retries == 0
                send_order.append(request.seq_id)
                await asyncio.sleep(0)
                return request.seq_id

            async def forward_backward(self, *, request, extra_body=None, max_retries=None) -> int:
                assert extra_body == ({"comms": "v2"} if comms == "v2" else None)
                assert max_retries == 0
                send_order.append(request.seq_id)
                await asyncio.sleep(0)
                return request.seq_id

        async def execute_with_retries(send, *args):
            return await send(*args)

        holder = MagicMock()
        holder._client_config = SimpleNamespace(
            parallel_fwdbwd_chunks=parallel,
            proto_write_fwdbwd=False,
            proto_compress_fwdbwd=False,
            fwd_via_fwdbwd=False,
        )
        holder.aclient.return_value = self._ClientContext(_Training())
        holder.execute_with_retries.side_effect = execute_with_retries
        holder.run_coroutine_threadsafe.side_effect = self._ImmediateThreadFuture
        client.holder = holder
        return client

    @pytest.mark.parametrize("operation", ["forward", "forward_backward"])
    @pytest.mark.parametrize("comms, expected_order", [("v1", [2, 3, 1]), ("v2", [1, 2, 3])])
    def test_parallel_chunk_order_preserves_default_and_prioritizes_comms_first_chunk(
        self,
        operation,
        comms,
        expected_order,
    ):
        send_order: list[int] = []
        client = self._make_client(parallel=True, send_order=send_order, comms=comms)
        result = getattr(client, operation)([self._datum()], "linear").result()
        assert send_order == ([1, 2, 3] if operation == "forward_backward" else expected_order)
        assert result == [1, 2, 3]

    def test_forward_respects_serial_chunk_flag(self):
        send_order: list[int] = []
        client = self._make_client(parallel=False, send_order=send_order)

        with (
            patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture),
            patch("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture),
        ):
            result = client.forward([self._datum()], "cross_entropy").result()

        assert send_order == [1, 2, 3]
        assert result == [1, 2, 3]

    def test_parallel_chunk_send_concurrency_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, raising=False)

        assert _parallel_chunk_send_concurrency() == DEFAULT_PARALLEL_CHUNK_SEND_CONCURRENCY

    def test_parallel_chunk_send_concurrency_uses_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, "7")

        assert _parallel_chunk_send_concurrency() == 7

    @pytest.mark.parametrize("value", ["0", "-1", "not-an-int"])
    def test_parallel_chunk_send_concurrency_rejects_invalid_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
    ) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, value)

        with pytest.raises(ValueError, match=PARALLEL_CHUNK_SEND_CONCURRENCY_ENV):
            _parallel_chunk_send_concurrency()

    def test_parallel_chunk_submission_respects_env_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, "3")
        client = self._make_client(parallel=True, send_order=[])
        requests = [(index, [self._datum(index)]) for index in range(6)]
        started: list[int] = []
        active = 0
        max_active = 0

        async def send_chunk(request_id: int, _chunk: list[types.Datum]) -> int:
            nonlocal active, max_active
            started.append(request_id)
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            active -= 1
            return request_id + 1

        with (
            patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture),
            patch("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture),
        ):
            future = asyncio.run(
                client._run_chunked_requests(
                    requests,
                    send_chunk,
                    request_type="Forward",
                )
            )
            result = asyncio.run(future.result_async())

        assert max_active <= 3
        assert started[:3] == [0, 1, 2]
        assert result == [1, 2, 3, 4, 5, 6]

    def test_parallel_chunk_submission_cancels_rest_tasks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, "2")
        client = self._make_client(parallel=True, send_order=[])
        requests = [(index, [self._datum(index)]) for index in range(4)]

        async def run_and_cancel() -> None:
            started: list[int] = []
            initial_sends_started = asyncio.Event()
            release_sends = asyncio.Event()

            async def send_chunk(request_id: int, _chunk: list[types.Datum]) -> int:
                started.append(request_id)
                if {0, 1}.issubset(started):
                    initial_sends_started.set()
                await release_sends.wait()
                return request_id + 1

            operation = asyncio.create_task(
                client._run_chunked_requests(
                    requests,
                    send_chunk,
                    request_type="Forward",
                )
            )
            await asyncio.wait_for(initial_sends_started.wait(), timeout=1)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation

            started_before_release = list(started)
            release_sends.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert started_before_release == [0, 1]
            assert started == started_before_release

        asyncio.run(run_and_cancel())

    def test_slow_first_ack_does_not_block_later_chunks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, "2")
        client = self._make_client(parallel=True, send_order=[])

        async def run() -> None:
            later_chunks_done = asyncio.Event()
            completed = []

            async def send_chunk(request_id, _chunk):
                if request_id == 0:
                    await asyncio.wait_for(later_chunks_done.wait(), timeout=1)
                completed.append(request_id)
                if request_id == 3:
                    later_chunks_done.set()
                return request_id

            future = await client._run_chunked_requests(
                [(i, [self._datum(i)]) for i in range(4)], send_chunk, request_type="Forward"
            )
            assert completed == [1, 2, 3, 0]
            assert await future.result_async() == [0, 1, 2, 3]

        asyncio.run(run())

    def test_transport_progress_is_not_starved_by_chunk_preparation(self):
        client = self._make_client(parallel=True, send_order=[])

        async def run():
            prepared = []
            first_transport_progress = []

            async def send_chunk(request_id, _chunk):
                prepared.append(request_id)
                # The HTTP client's initial asynchronous setup yields after
                # synchronous request conversion, before sending the body.
                await asyncio.sleep(0)
                if not first_transport_progress:
                    first_transport_progress.extend(prepared)
                return request_id

            result = await client._run_chunked_requests(
                [(i, [self._datum(i)]) for i in range(20)], send_chunk, request_type="Forward"
            )
            assert len(first_transport_progress) < 20
            assert first_transport_progress[0] == 0
            assert await result.result_async() == list(range(20))

        asyncio.run(run())

    def test_parallel_chunk_submission_env_one_sends_in_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PARALLEL_CHUNK_SEND_CONCURRENCY_ENV, "1")
        send_order: list[int] = []
        client = self._make_client(parallel=True, send_order=send_order)

        with (
            patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture),
            patch("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture),
        ):
            result = client.forward([self._datum()], "cross_entropy").result()

        assert send_order == [1, 2, 3]
        assert result == [1, 2, 3]

    def test_embedding_custom_forward_uses_parallel_chunks(self):
        send_order: list[int] = []
        client = self._make_client(parallel=True, send_order=[])
        client._build_embedding_requests = MagicMock(
            return_value=[
                (0, [self._datum(1)]),
                (1, [self._datum(10)]),
                (2, [self._datum(20)]),
            ]
        )

        async def send_embedding(request_id, _chunk, pooling, output):
            assert pooling == "last"
            assert output == "embedding"
            send_order.append(request_id + 1)
            await asyncio.sleep(0)
            return request_id + 1

        client._send_single_forward_embedding_request = send_embedding

        with (
            patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture),
            patch("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture),
        ):
            result = client._forward_embedding(
                [self._datum()],
                "last",
                output="embedding",
            ).result()

        assert send_order == [1, 2, 3]
        assert result == [1, 2, 3]

    def test_embedding_custom_backward_uses_parallel_chunks(self):
        send_order: list[int] = []
        client = self._make_client(parallel=True, send_order=[])
        client._build_embedding_requests = MagicMock(
            return_value=[
                (0, [self._datum(1)]),
                (1, [self._datum(10)]),
                (2, [self._datum(20)]),
            ]
        )

        async def send_embedding_backward(request_id, _chunk, pooling, output):
            assert pooling == "mean"
            assert output == "embedding"
            send_order.append(request_id + 1)
            await asyncio.sleep(0)
            return request_id + 1

        client._send_single_forward_backward_embedding_request = send_embedding_backward

        with (
            patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture),
            patch("fireworks.training.sdk.client._CombinedAPIFuture", self._FakeCombinedAPIFuture),
        ):
            result = client._forward_backward_embedding(
                [self._datum()],
                "mean",
                output="embedding",
            ).result()

        assert send_order == [1, 2, 3]
        assert result == [1, 2, 3]


class TestOptimStep:
    class _NoopTurn:
        async def __aenter__(self):
            return None

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _ImmediateThreadFuture:
        def __init__(self, coro):
            from fireworks.training.sdk._core.lib.internal_client_holder import (
                _internal_client_holder_thread_singleton,
            )

            self._future = asyncio.run_coroutine_threadsafe(coro, _internal_client_holder_thread_singleton.get_loop())

        def future(self):
            return self._future

        def result(self):
            return self._future.result()

    class _ClientContext:
        def __init__(self, training):
            self._training = training

        def __enter__(self):
            return SimpleNamespace(training=self._training)

        def __exit__(self, exc_type, exc, tb):
            return False

    class _FakeAPIFuture:
        def __init__(self, *args, **kwargs):
            pass

        def __await__(self):
            async def _result():
                return "api-future"

            return _result().__await__()

    def _make_client(self, captured: dict):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._get_request_id = MagicMock(return_value=41)
        client._guaranteed_model_id = MagicMock(return_value="model")
        client._queue_state_logger = None
        client._take_turn = MagicMock(return_value=self._NoopTurn())

        async def optim_step(*, request, extra_body, max_retries=None):
            assert max_retries == 0
            captured["request"] = request
            captured["extra_body"] = extra_body
            return "raw-future"

        async def execute_with_retries(send):
            return await send()

        holder = MagicMock()
        holder.aclient.return_value = self._ClientContext(SimpleNamespace(optim_step=optim_step))
        holder.execute_with_retries.side_effect = execute_with_retries
        holder.run_coroutine_threadsafe.side_effect = self._ImmediateThreadFuture
        client.holder = holder
        return client

    @pytest.mark.parametrize("async_call", [False, True])
    @pytest.mark.parametrize("keyword", [None, "optim_params", "adam_params"])
    def test_dimuon_uses_optimizer_params(self, async_call: bool, keyword: str | None) -> None:
        captured = {}
        client = self._make_client(captured)
        params = types.DimuonParams(learning_rate=0.001, beta1=0.8)
        with patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture):
            if async_call:
                future = asyncio.run(
                    client.optim_step_async(
                        *([params] if keyword is None else []),
                        **({keyword: params} if keyword else {}),
                        emit_grad_norm_metrics="detailed",
                    )
                )
            else:
                future = client.optim_step(
                    *([params] if keyword is None else []),
                    **({keyword: params} if keyword else {}),
                    emit_grad_norm_metrics="detailed",
                )
            assert future.result() == "api-future"
        body = captured["request"].model_dump(exclude_none=True, mode="json")
        assert "adam_params" not in body
        assert body["optimizer_params"] == {
            "type": "dimuon",
            "learning_rate": 0.001,
            "beta1": 0.8,
            "grad_clip_norm": 0.0,
            "emit_grad_norm_metrics": "detailed",
        }
        assert body["seq_id"] == 42
        assert params.emit_grad_norm_metrics is False

    def test_default_omits_grad_norm_metrics_mode(self):
        captured = {}
        client = self._make_client(captured)

        with patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture):
            result = client.optim_step(types.AdamParams()).result()

        assert result == "api-future"
        body = captured["request"].model_dump(
            exclude_unset=False,
            exclude_none=True,
            mode="json",
        )
        assert "emit_grad_norm_metrics" not in body["adam_params"]
        assert captured["extra_body"] == {}

    def test_call_time_grad_norm_metrics_mode_overrides_adam_params(self):
        captured = {}
        client = self._make_client(captured)
        adam_params = types.AdamParams(emit_grad_norm_metrics=False)

        with patch("fireworks.training.sdk.client._APIFuture", self._FakeAPIFuture):
            result = client.optim_step(
                adam_params,
                emit_grad_norm_metrics=GradNormMetricsMode.DETAILED,
            ).result()

        assert result == "api-future"
        assert captured["request"].adam_params.emit_grad_norm_metrics == "detailed"

    def test_invalid_grad_norm_metrics_mode_raises_before_dispatch(self):
        captured = {}
        client = self._make_client(captured)

        with pytest.raises(ValueError, match="emit_grad_norm_metrics"):
            client.optim_step(types.AdamParams(), emit_grad_norm_metrics="global")

        client.holder.run_coroutine_threadsafe.assert_not_called()


@pytest.mark.parametrize("method", ["weight_sync", "weight_sync_async"])
def test_weight_sync_publishes_without_checkpoint_options(method):
    from contextlib import nullcontext

    from fireworks.training.sdk._rdma import _RdmaSamplerBackend

    client = TestOptimStep()._make_client({})
    client._lora_rank = 0
    client.run_name = None
    client._sampler_backend = _RdmaSamplerBackend(sampler=None)
    client._refresh_weight_sync_backend = MagicMock(return_value=client._sampler_backend)
    client._sampler_backend.publication_request = MagicMock(return_value={"transport": "RDMA"})
    post = AsyncMock(return_value="raw-future")
    client.holder.aclient.return_value = nullcontext(SimpleNamespace(post=post))

    with patch("fireworks.training.sdk.client._APIFuture", TestOptimStep._FakeAPIFuture):
        future = getattr(client, method)()
        if method.endswith("_async"):
            future = asyncio.run(future)
        assert future.result() == "api-future"

    post.assert_awaited_once_with(
        "/api/v1/weight_sync",
        body={"transport": "RDMA", "model_id": "model", "seq_id": 42},
        cast_to=types.UntypedAPIFuture,
        options={"max_retries": 0},
    )
    with pytest.raises(TypeError, match="dcp_checkpoint_save"):
        getattr(client, method)(dcp_checkpoint_save=True)


class _FakeInferenceDeploymentManager:
    account_id = "acct"
    api_key = "fw-key"
    inference_url = "https://inference.test"

    def __init__(self, existing=None, wait_error=None, scale_error=None, delete_error=None):
        self.existing = existing
        self.wait_error = wait_error
        self.scale_error = scale_error
        self.delete_error = delete_error
        self.created_config = None
        self.waited = []
        self.scaled_to_zero = []
        self.deleted = []

    def get(self, deployment_id):
        self.get_id = deployment_id
        return self.existing

    def create_or_get(self, config):
        self.created_config = config
        return SimpleNamespace(
            deployment_id=config.deployment_id,
            state="CREATING",
            inference_model=None,
        )

    def wait_for_ready(self, deployment_id, timeout_s):
        self.waited.append((deployment_id, timeout_s))
        if self.wait_error is not None:
            raise self.wait_error
        return SimpleNamespace(
            deployment_id=deployment_id,
            state="READY",
            inference_model=f"accounts/acct/deployments/{deployment_id}",
        )

    def scale_to_zero(self, deployment_id):
        self.scaled_to_zero.append(deployment_id)
        if self.scale_error is not None:
            raise self.scale_error

    def delete(self, deployment_id):
        self.deleted.append(deployment_id)
        if self.delete_error is not None:
            raise self.delete_error


class TestFiretitanServiceClientManagedCompat:
    def _make_service(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        svc._managed_handle = None
        svc._sampler_backend = None
        svc._reference_handle = None
        svc._default_user_metadata = None
        svc.create_training_client = MagicMock(return_value="training-client")
        return svc

    def _make_managed_service(self, deploy_mgr, *, region="US_OHIO_1"):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = SimpleNamespace(
            base_model="accounts/acct/models/base",
            deployment_shape=None,
            region=region,
        )
        svc._managed_handle = SimpleNamespace(
            deployment_manager=deploy_mgr,
            deployment_shape="accounts/acct/deploymentShapes/student/versions/v1",
            close=MagicMock(),
        )
        svc._fireworks_api_key = "fw-key"
        svc._managed_base_url = "https://api.fireworks.ai"
        svc._managed_inference_url = None
        svc._managed_hotload_api_url = None
        svc._managed_additional_headers = None
        svc._managed_verify_ssl = None
        svc._owned_reference_handles = []
        svc._owned_inference_deployments = []
        svc._reference_handle = None
        return svc

    def test_reference_auto_full_param_uses_base_client(self):
        svc = self._make_service()
        svc.create_base_training_client = MagicMock(return_value="base-client")

        result = svc.create_reference_client("accounts/acct/models/base", lora_rank=0)

        assert result == "base-client"
        svc.create_base_training_client.assert_called_once()

    def test_create_inference_deployment_sampler_reuses_managed_region_and_shape(self):
        deploy_mgr = _FakeInferenceDeploymentManager()
        svc = self._make_managed_service(deploy_mgr)

        result = svc.create_inference_deployment_sampler(
            DeploymentConfig(
                deployment_id="teacher-unit",
                base_model="accounts/acct/models/base",
                min_replica_count=2,
                max_replica_count=2,
                hot_load_bucket_type=None,
                enable_hot_load=False,
            ),
            timeout_s=123,
            cleanup_on_close=CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO,
            tokenizer="tokenizer",
        )

        assert deploy_mgr.created_config is not None
        assert deploy_mgr.created_config.deployment_id == "teacher-unit"
        assert deploy_mgr.created_config.base_model == "accounts/acct/models/base"
        assert deploy_mgr.created_config.deployment_shape == "accounts/acct/deploymentShapes/student/versions/v1"
        assert deploy_mgr.created_config.region == "US_OHIO_1"
        assert deploy_mgr.created_config.enable_hot_load is False
        assert deploy_mgr.created_config.hot_load_bucket_type is None
        assert deploy_mgr.created_config.min_replica_count == 2
        assert deploy_mgr.created_config.max_replica_count == 2
        assert deploy_mgr.waited == [("teacher-unit", 123)]
        assert result.model == "accounts/acct/deployments/teacher-unit"
        assert result.base_url == "https://inference.test"
        assert result.tokenizer == "tokenizer"

        svc.close()

        assert deploy_mgr.scaled_to_zero == ["teacher-unit"]
        assert deploy_mgr.deleted == []
        svc._managed_handle.close.assert_called_once()

    def test_create_inference_deployment_sampler_reuses_existing_without_cleanup(self):
        existing = SimpleNamespace(
            deployment_id="teacher-existing",
            state="READY",
            inference_model="accounts/acct/deployments/teacher-existing",
        )
        deploy_mgr = _FakeInferenceDeploymentManager(existing=existing)
        svc = self._make_managed_service(deploy_mgr)

        result = svc.create_inference_deployment_sampler(
            DeploymentConfig(
                deployment_id="teacher-existing",
                base_model="accounts/acct/models/base",
            ),
            cleanup_on_close=CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO,
        )

        assert deploy_mgr.created_config is None
        assert result.model == "accounts/acct/deployments/teacher-existing"
        svc.close()
        assert deploy_mgr.scaled_to_zero == []

    def test_create_inference_deployment_sampler_tracks_cleanup_before_ready(self):
        deploy_mgr = _FakeInferenceDeploymentManager(wait_error=TimeoutError("not ready"))
        svc = self._make_managed_service(deploy_mgr)

        with pytest.raises(TimeoutError, match="not ready"):
            svc.create_inference_deployment_sampler(
                DeploymentConfig(
                    deployment_id="teacher-timeout",
                    base_model="accounts/acct/models/base",
                ),
                cleanup_on_close=CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO,
            )

        svc.close()

        assert deploy_mgr.scaled_to_zero == ["teacher-timeout"]

    def test_close_still_closes_managed_handle_when_inference_cleanup_fails(self):
        deploy_mgr = _FakeInferenceDeploymentManager(scale_error=RuntimeError("cleanup failed"))
        svc = self._make_managed_service(deploy_mgr)
        svc._owned_inference_deployments = [(deploy_mgr, "teacher-unit", CLEANUP_DEPLOYMENT_ON_CLOSE_SCALE_TO_ZERO)]

        with pytest.raises(RuntimeError, match="cleanup failed"):
            svc.close()

        assert deploy_mgr.scaled_to_zero == ["teacher-unit"]
        assert svc._owned_inference_deployments == []
        svc._managed_handle.close.assert_called_once()

    def test_create_inference_deployment_sampler_rejects_region_conflict(self):
        svc = self._make_managed_service(_FakeInferenceDeploymentManager(), region="US_OHIO_1")

        with pytest.raises(ValueError, match="region conflicts"):
            svc.create_inference_deployment_sampler(
                DeploymentConfig(
                    deployment_id="teacher-unit",
                    base_model="accounts/acct/models/base",
                    region="US_VIRGINIA_1",
                )
            )

    def test_create_inference_deployment_sampler_rejects_terminal_existing_deployment(self):
        deploy_mgr = _FakeInferenceDeploymentManager(
            existing=SimpleNamespace(deployment_id="teacher-failed", state="FAILED")
        )
        svc = self._make_managed_service(deploy_mgr)

        with pytest.raises(RuntimeError, match="terminal state"):
            svc.create_inference_deployment_sampler(
                DeploymentConfig(
                    deployment_id="teacher-failed",
                    base_model="accounts/acct/models/base",
                )
            )

    def test_reference_auto_lora_uses_base_client(self):
        svc = self._make_service()
        svc.create_base_training_client = MagicMock(return_value="base-client")

        result = svc.create_reference_client(
            "accounts/acct/models/base",
            lora_rank=16,
            user_metadata={"purpose": "reference"},
        )

        assert result == "base-client"
        svc.create_base_training_client.assert_called_once_with(
            "accounts/acct/models/base",
            user_metadata={"purpose": "reference"},
        )

    def test_base_only_request_marks_flag_as_explicitly_set(self):
        request = _BaseOnlyCreateModelRequest(
            session_id="session-1",
            model_seq_id=1,
            base_model="accounts/acct/models/base",
            base_only=True,
        )

        assert request.base_only is True
        assert request.model_dump(exclude_unset=True)["base_only"] is True

    def test_from_firetitan_config_accepts_aliases(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            model_name="accounts/acct/models/base",
            training_shape="accounts/acct/trainingShapes/shape",
        )

        assert svc._managed_config.base_model == "accounts/acct/models/base"
        assert svc._managed_config.training_shape_id == "accounts/acct/trainingShapes/shape"

    def test_from_firetitan_config_normalizes_blank_optional_reference_fields(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
            reference_training_shape_id="",
            reference_trainer_job_id="",
        )

        assert svc._managed_config.reference_training_shape_id is None
        assert svc._managed_config.reference_trainer_job_id is None

    def test_from_firetitan_config_defaults_speculative_decoding_enabled(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
        )

        assert svc._managed_config.disable_speculative_decoding is False
        assert svc._managed_config.draft_model is None
        assert svc._managed_config.draft_token_count is None

    def test_from_firetitan_config_accepts_draft_model_and_token_count(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
            draft_model="mtp",
            draft_token_count=3,
        )

        assert svc._managed_config.draft_model == "mtp"
        assert svc._managed_config.draft_token_count == 3

    def test_from_firetitan_config_rejects_negative_draft_token_count(self):
        with pytest.raises(ValueError, match="draft_token_count must be >= 0"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_url=None,
                base_model="accounts/acct/models/base",
                training_shape_id="accounts/acct/trainingShapes/shape",
                draft_token_count=-1,
            )

    def test_from_firetitan_config_requires_token_count_with_draft_model(self):
        with pytest.raises(ValueError, match="draft_token_count must be a positive integer"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_url=None,
                base_model="accounts/acct/models/base",
                training_shape_id="accounts/acct/trainingShapes/shape",
                draft_model="mtp",
            )

    def test_from_firetitan_config_rejects_draft_fields_with_disabled_speculation(self):
        with pytest.raises(ValueError, match="cannot be combined with disable_speculative_decoding"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_url=None,
                base_model="accounts/acct/models/base",
                training_shape_id="accounts/acct/trainingShapes/shape",
                draft_model="mtp",
                disable_speculative_decoding=True,
            )

    def test_from_firetitan_config_rejects_conflicting_aliases(self):
        with pytest.raises(ValueError, match="Pass only one alias"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_url=None,
                model_name="accounts/acct/models/base",
                training_shape="shape-a",
                training_shape_ref="shape-b",
            )

    def test_fireworks_key_service_client_uses_local_client_config(self):
        from fireworks.training.sdk._core.lib import internal_client_holder as holder_module

        original_auth_provider = getattr(holder_module, "ApiKeyAuthProvider", None)
        with patch(
            "fireworks.training.sdk._core.lib.public_interfaces.service_client.ServiceClient.__init__",
            return_value=None,
        ) as init:
            FiretitanServiceClient(base_url="https://trainer.test", api_key="fw-key")

        init.assert_called_once()
        assert init.call_args.kwargs["api_key"] == "fw-key"
        assert init.call_args.kwargs["_client_config"] == FIRETITAN_TINKER_CLIENT_CONFIG
        assert init.call_args.kwargs["default_headers"]["X-API-Key"] == "fw-key"
        assert "Authorization" not in init.call_args.kwargs["default_headers"]
        assert getattr(holder_module, "ApiKeyAuthProvider", None) is original_auth_provider

    def test_fireworks_key_auth_provider_sends_control_plane_api_key_header(self):
        async def apply_auth() -> httpx.Request:
            provider = _FireworksApiKeyAuthProvider("fw-key")
            request = httpx.Request("GET", "https://trainer.test/api/v1/healthz")
            async for authed_request in provider.async_auth_flow(request):
                return authed_request
            raise AssertionError("auth flow did not yield a request")

        request = asyncio.run(apply_auth())

        assert request.headers["X-API-Key"] == "fw-key"
        assert "X-TINKER-API" not in request.headers
        assert "Authorization" not in request.headers

    def test_create_training_client_from_state_rejects_access_token(self):
        svc = self._make_service()

        with pytest.raises(NotImplementedError, match="weights_access_token"):
            svc.create_training_client_from_state("step-1", weights_access_token="token")

    def test_create_training_client_from_state_with_optimizer_rejects_access_token(self):
        svc = self._make_service()

        with pytest.raises(NotImplementedError, match="weights_access_token"):
            svc.create_training_client_from_state_with_optimizer(
                "step-1",
                weights_access_token="token",
            )

    def test_create_training_client_from_state_with_optimizer_is_thin_wrapper(self):
        svc = self._make_service()
        svc._managed_config = SimpleNamespace(
            base_model="accounts/acct/models/base",
            lora_rank=8,
            seed=123,
            train_unembed=True,
            train_mlp=True,
            train_attn=True,
            projection_head_dim=2,
        )
        training_client = MagicMock()
        training_client.load_state_with_optimizer.return_value.result.return_value = None
        svc.create_lora_training_client = MagicMock(return_value=training_client)

        result = svc.create_training_client_from_state_with_optimizer(
            "step-1",
            user_metadata={"owner": "test"},
        )

        assert result is training_client
        svc.create_lora_training_client.assert_called_once_with(
            base_model="accounts/acct/models/base",
            rank=8,
            seed=123,
            train_unembed=True,
            train_mlp=True,
            train_attn=True,
            user_metadata={"owner": "test"},
            projection_head_dim=2,
        )
        training_client.load_state_with_optimizer.assert_called_once_with("step-1")

    @staticmethod
    def _weights_info(**overrides):
        base = dict(
            base_model="accounts/acct/models/base",
            is_lora=True,
            lora_rank=16,
            train_unembed=True,
            train_mlp=True,
            train_attn=True,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_create_training_client_from_state_serverless_derives_config_from_weights_info(self):
        # Serverless service: no _managed_config, so resume derives its config
        # from the checkpoint via the real /api/v1/weights_info endpoint (not the
        # frozen managed config), enabling cross-run resume of another run's
        # checkpoint. The bare "<account>/<run>/<name>" ref is passed to both
        # weights_info and load_state unchanged.
        svc = self._make_service()
        assert svc._managed_config is None  # serverless resume branch
        rest = MagicMock()
        rest.get_weights_info_by_tinker_path.return_value.result.return_value = self._weights_info()
        svc.create_rest_client = MagicMock(return_value=rest)
        training_client = MagicMock()
        training_client.load_state.return_value.result.return_value = None
        svc.create_lora_training_client = MagicMock(return_value=training_client)

        path = "acct/run-0123456789abcdef0123456789abcdef/step-5"
        result = svc.create_training_client_from_state(
            path,
            user_metadata={"owner": "t"},
            projection_head_dim=3,
        )

        assert result is training_client
        rest.get_weights_info_by_tinker_path.assert_called_once_with(path)
        svc.create_lora_training_client.assert_called_once_with(
            base_model="accounts/acct/models/base",
            rank=16,
            train_unembed=True,
            train_mlp=True,
            train_attn=True,
            user_metadata={"owner": "t"},
            projection_head_dim=3,
        )
        training_client.load_state.assert_called_once_with(path)

    def test_create_training_client_from_state_with_optimizer_serverless_derives_config(self):
        svc = self._make_service()
        rest = MagicMock()
        rest.get_weights_info_by_tinker_path.return_value.result.return_value = self._weights_info(
            lora_rank=32,
        )
        svc.create_rest_client = MagicMock(return_value=rest)
        training_client = MagicMock()
        training_client.load_state_with_optimizer.return_value.result.return_value = None
        svc.create_lora_training_client = MagicMock(return_value=training_client)

        path = "acct/run-0123456789abcdef0123456789abcdef/step-9"
        result = svc.create_training_client_from_state_with_optimizer(path)

        assert result is training_client
        rest.get_weights_info_by_tinker_path.assert_called_once_with(path)
        assert svc.create_lora_training_client.call_args.kwargs["rank"] == 32
        training_client.load_state_with_optimizer.assert_called_once_with(path)

    def test_create_training_client_from_state_serverless_defaults_train_flags_true(self):
        # weights_info train_* may be null; the SDK defaults them to True.
        svc = self._make_service()
        rest = MagicMock()
        rest.get_weights_info_by_tinker_path.return_value.result.return_value = self._weights_info(
            train_unembed=None,
            train_mlp=None,
            train_attn=None,
        )
        svc.create_rest_client = MagicMock(return_value=rest)
        svc.create_lora_training_client = MagicMock(return_value=MagicMock())

        svc.create_training_client_from_state("acct/run-x/step-1")

        kwargs = svc.create_lora_training_client.call_args.kwargs
        assert kwargs["train_unembed"] is True
        assert kwargs["train_mlp"] is True
        assert kwargs["train_attn"] is True

    def test_create_lora_training_client_lazy_provisions_managed_infra(self):
        handle = SimpleNamespace(training_client="training", sampler_backend=object())
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            lora_rank=4,
            user_metadata={"recipe": "sdft"},
        )

        with patch(
            "fireworks.training.sdk.managed._create_managed_tinker_client",
            return_value=handle,
        ) as create:
            result = svc.create_lora_training_client(
                "accounts/acct/models/base",
                rank=4,
            )

        assert result == "training"
        assert create.call_args.kwargs["user_metadata"] == {"recipe": "sdft"}
        assert svc._sampler_backend is handle.sampler_backend

    @pytest.mark.parametrize(("projection_head_dim", "expected"), [(2, 2), (0, None), (None, None)])
    def test_managed_config_normalizes_projection_head_dim(self, projection_head_dim, expected):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            lora_rank=4,
            projection_head_dim=projection_head_dim,
        )

        assert svc._managed_config.projection_head_dim == expected

    def test_managed_config_rejects_negative_projection_head_dim(self):
        with pytest.raises(ValueError, match="projection_head_dim must be a non-negative integer"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_model="accounts/acct/models/base",
                lora_rank=4,
                projection_head_dim=-1,
            )

    @pytest.mark.parametrize("projection_head_dim", [None, 0, 3])
    def test_managed_projection_head_preserves_opaque_trainer_args(self, projection_head_dim):
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            projection_head_dim=projection_head_dim,
            extra_args=["--test-flag"],
        )
        trainer_config = _build_trainer_job_config(
            config, max_context_length=4096, profile_training_shape="accounts/acct/trainingShapes/shape"
        )
        assert trainer_config.extra_args == ["--test-flag"]

    def test_managed_actor_does_not_add_trainer_extra_args(self):
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            projection_head_dim=None,
            extra_args=None,
        )

        trainer_config = _build_trainer_job_config(
            config,
            max_context_length=4096,
            profile_training_shape="accounts/acct/trainingShapes/shape",
        )

        assert trainer_config.extra_args is None

    def test_managed_service_rejects_late_projection_head_override(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            lora_rank=4,
        )

        with pytest.raises(ValueError, match="fixed when a managed service is configured"):
            svc.create_training_client(lora_rank=4, projection_head_dim=1)

    def test_managed_single_model_rejects_lora_init_method(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            lora_rank=4,
        )
        svc._ensure_managed_handle = MagicMock()

        with pytest.raises(ValueError, match="lora_init_method is not supported"):
            svc.create_training_client(lora_rank=4, lora_init_method="nora")
        svc._ensure_managed_handle.assert_not_called()

    @pytest.mark.parametrize("explicit", [False, True])
    def test_managed_single_model_inherits_dimuon_without_rank(self, explicit: bool) -> None:
        client = MagicMock()
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="test",
            base_model="model-a",
            lora_rank=32,
            optimizer=types.DimuonOptimizerConfig(),
        )
        svc._ensure_managed_handle = MagicMock(return_value=SimpleNamespace(training_client=client))
        assert (
            svc.create_training_client(**({"optimizer": types.DimuonOptimizerConfig()} if explicit else {})) is client
        )

    @pytest.mark.parametrize("explicit", [False, True])
    def test_managed_multi_model_inherits_optimizer_config(self, explicit: bool) -> None:
        inner_service = MagicMock()
        handle = SimpleNamespace(service_client=inner_service, training_clients=[], sampler_backend=None)
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="model-a",
            max_lora_rank=32,
            optimizer=types.DimuonOptimizerConfig(),
        )
        svc._ensure_managed_handle = MagicMock(return_value=handle)
        config = types.DimuonOptimizerConfig()
        svc.create_lora_training_client("model-a", rank=32, **({"optimizer": config} if explicit else {}))
        assert inner_service.create_training_client.call_args.kwargs["optimizer"] == config

    def test_managed_dimuon_rejects_projection_head_before_provisioning(self) -> None:
        with pytest.raises(ValueError, match="projection head"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_model="model-a",
                max_lora_rank=32,
                projection_head_dim=8,
                optimizer=types.DimuonOptimizerConfig(),
            )

    @pytest.mark.parametrize("capacity", [{"lora_rank": 32}, {"max_lora_rank": 32}])
    @pytest.mark.parametrize("trainer,model", [(None, "dimuon"), ("adamw", "dimuon"), ("dimuon", "adamw")])
    def test_managed_rejects_conflicting_optimizer_before_provisioning(self, capacity, trainer, model) -> None:
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="model-a",
            optimizer=(
                (types.DimuonOptimizerConfig() if trainer == "dimuon" else types.AdamOptimizerConfig())
                if trainer is not None
                else None
            ),
            **capacity,
        )
        svc._ensure_managed_handle = MagicMock()
        config = types.DimuonOptimizerConfig() if model == "dimuon" else types.AdamOptimizerConfig()
        with pytest.raises(ValueError, match="must match"):
            svc.create_training_client(lora_rank=32, optimizer=config)
        svc._ensure_managed_handle.assert_not_called()

    def test_managed_multi_model_forwards_lora_init_method(self):
        inner_service = MagicMock()
        handle = SimpleNamespace(service_client=inner_service, training_clients=[], sampler_backend=None)
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        svc._ensure_managed_handle = MagicMock(return_value=handle)

        svc.create_lora_training_client("accounts/acct/models/base", rank=64, init_method="nora")
        svc.create_training_client(lora_rank=64)

        assert [call.kwargs["lora_init_method"] for call in inner_service.create_training_client.call_args_list] == [
            "nora",
            None,
        ]

    def test_managed_multi_model_creates_distinct_clients_on_one_handle(self):
        client_a = MagicMock()
        client_b = MagicMock()
        client_c = MagicMock()
        inner_service = MagicMock()
        inner_service.create_training_client.side_effect = [client_a, client_b, client_c]
        sampler_backend = object()
        handle = SimpleNamespace(
            service_client=inner_service,
            training_clients=[],
            sampler_backend=sampler_backend,
        )
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
            tokenizer_model="Qwen/Qwen3-8B",
            projection_head_dim=1,
        )
        svc._ensure_managed_handle = MagicMock(return_value=handle)

        actual_a = svc.create_training_client(
            lora_rank=64,
            lora_alpha=128,
        )
        actual_b = svc.create_training_client(
            "accounts/acct/models/base",
            lora_rank=256,
            lora_alpha=32,
        )
        actual_c = svc.create_training_client(
            lora_rank=64,
            lora_alpha=128,
        )

        assert actual_a is client_a
        assert actual_b is client_b
        assert actual_c is client_c
        assert handle.training_clients == [client_a, client_b, client_c]
        assert [call.kwargs["lora_rank"] for call in inner_service.create_training_client.call_args_list] == [
            64,
            256,
            64,
        ]
        assert [call.kwargs["lora_alpha"] for call in inner_service.create_training_client.call_args_list] == [
            128,
            32,
            128,
        ]
        assert [
            call.kwargs["projection_head_dim"] for call in inner_service.create_training_client.call_args_list
        ] == [
            1,
            1,
            1,
        ]
        assert client_a._tokenizer_model == "Qwen/Qwen3-8B"
        client_a._attach_sampler_backend.assert_called_once_with(sampler_backend)
        client_b._attach_sampler_backend.assert_called_once_with(sampler_backend)
        client_c._attach_sampler_backend.assert_called_once_with(sampler_backend)

    @pytest.mark.parametrize("lora_rank", [0, 257])
    def test_managed_multi_model_validates_rank_before_provisioning(self, lora_rank):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        svc._ensure_managed_handle = MagicMock()

        with pytest.raises(ValueError, match="between 1 and max_lora_rank=256"):
            svc.create_training_client(
                "accounts/acct/models/base",
                lora_rank=lora_rank,
            )

        svc._ensure_managed_handle.assert_not_called()

    @pytest.mark.parametrize("legacy_kwargs", [{"lora_rank": 64}, {"lora_alpha": 128}])
    def test_managed_multi_model_rejects_service_level_model_config(self, legacy_kwargs):
        with pytest.raises(ValueError, match="cannot be combined"):
            FiretitanServiceClient.from_firetitan_config(
                api_key="fw-key",
                base_model="accounts/acct/models/base",
                max_lora_rank=256,
                **legacy_kwargs,
            )

    def test_managed_multi_model_projection_head_is_fixed_by_service(self):
        inner_service = MagicMock()
        handle = SimpleNamespace(
            service_client=inner_service,
            training_clients=[],
            sampler_backend=None,
        )
        critic_service = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
            projection_head_dim=3,
        )
        critic_service._ensure_managed_handle = MagicMock(return_value=handle)

        critic_service.create_training_client(lora_rank=64)

        assert inner_service.create_training_client.call_args.kwargs["projection_head_dim"] == 3
        with pytest.raises(ValueError, match="expected 3, got 2"):
            critic_service.create_training_client(lora_rank=64, projection_head_dim=2)

    def test_managed_multi_model_actor_service_rejects_projection_head(self):
        inner_service = MagicMock()
        handle = SimpleNamespace(
            service_client=inner_service,
            training_clients=[],
            sampler_backend=None,
        )
        actor_service = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
            projection_head_dim=None,
        )
        actor_service._ensure_managed_handle = MagicMock(return_value=handle)

        actor_service.create_training_client(lora_rank=64)

        assert "projection_head_dim" not in inner_service.create_training_client.call_args.kwargs

        with pytest.raises(ValueError, match="expected None, got 1"):
            actor_service.create_training_client(lora_rank=64, projection_head_dim=1)

        actor_service._ensure_managed_handle.assert_called_once()

    def test_managed_multi_model_rejects_different_base_model(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        svc._ensure_managed_handle = MagicMock()

        with pytest.raises(ValueError, match="does not match the managed trainer base model"):
            svc.create_training_client(
                "accounts/acct/models/other",
                lora_rank=64,
            )

        svc._ensure_managed_handle.assert_not_called()

    def test_managed_multi_model_resume_requires_explicit_model(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )

        with pytest.raises(NotImplementedError, match="checkpoint-derived rank and alpha"):
            svc.create_training_client_from_state("step-1")

    def test_managed_multi_model_reference_uses_selected_policy(self):
        inner_service = MagicMock()
        inner_service.create_base_training_client.return_value = "base-reference"
        policy_client = SimpleNamespace(_lora_rank=64)
        handle = SimpleNamespace(
            service_client=inner_service,
            reference_handle=None,
            training_clients=[policy_client],
        )
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        svc._managed_handle = handle

        result = svc.create_reference_client(policy_client=policy_client)

        assert result == "base-reference"
        inner_service.create_base_training_client.assert_called_once_with(
            "accounts/acct/models/base",
            user_metadata=None,
        )

    def test_managed_multi_model_reference_rejects_foreign_policy(self):
        handle = SimpleNamespace(
            service_client=MagicMock(),
            reference_handle=None,
            training_clients=[],
        )
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        svc._managed_handle = handle
        svc._ensure_managed_handle = MagicMock()

        with pytest.raises(ValueError, match="not created by this managed service"):
            svc.create_reference_client(
                policy_client=SimpleNamespace(_lora_rank=64),
            )
        svc._ensure_managed_handle.assert_not_called()

    def test_managed_handle_provisions_once_under_concurrent_create(self):
        handle = SimpleNamespace(
            training_client=None,
            training_clients=[],
            sampler_backend=None,
            reference_handle=None,
            service_client=MagicMock(),
        )
        started = Event()
        release = Event()

        def create_handle(**_kwargs):
            started.set()
            assert release.wait(timeout=2)
            return handle

        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_model="accounts/acct/models/base",
            max_lora_rank=256,
        )
        with patch(
            "fireworks.training.sdk.managed._create_managed_tinker_client",
            side_effect=create_handle,
        ) as create:
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(svc._ensure_managed_handle)
                assert started.wait(timeout=2)
                second = executor.submit(svc._ensure_managed_handle)
                release.set()
                assert first.result(timeout=2) is handle
                assert second.result(timeout=2) is handle

        create.assert_called_once()

    def test_managed_max_context_length_surfaces_shape_resolved_value(self):
        # The recipe leaves context length unset; it is resolved from the
        # training shape during provisioning and only the handle carries the
        # resolved value. The property must prefer the handle (not the config,
        # which still reads None) so recipes don't raise a spurious ValueError.
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
        )
        assert svc._managed_config.max_context_length is None

        handle = SimpleNamespace(
            training_client="training",
            sampler_backend=None,
            training_profile=SimpleNamespace(
                accelerator_type="NVIDIA_H100_80GB",
                accelerator_count=8,
            ),
            max_context_length=8192,
        )
        with patch(
            "fireworks.training.sdk.managed._create_managed_tinker_client",
            return_value=handle,
        ):
            svc.create_training_client("accounts/acct/models/base")

        assert svc.managed_max_context_length == 8192
        assert svc.managed_training_profile is handle.training_profile
        assert svc.managed_accelerator_type == "NVIDIA_H100_80GB"
        assert svc.managed_accelerator_count == 8

    def test_required_service_properties_return_resolved_metadata(self):
        handle = SimpleNamespace(
            training_client="training",
            sampler_backend=None,
            trainer_endpoint=SimpleNamespace(job_id="trainer-1"),
            deployment=SimpleNamespace(deployment_id="deployment-1"),
            max_context_length=32768,
            deployment_shape="accounts/acct/deploymentShapes/ds/versions/v1",
            training_profile=SimpleNamespace(
                accelerator_type="NVIDIA_H100_80GB",
                accelerator_count=8,
            ),
        )
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
        )

        with patch(
            "fireworks.training.sdk.managed._create_managed_tinker_client",
            return_value=handle,
        ):
            assert svc.create_training_client("accounts/acct/models/base") == "training"

        assert svc.trainer_job_id == "trainer-1"
        assert svc.deployment_id == "deployment-1"
        assert svc.max_context_length == 32768
        assert svc.deployment_shape == "accounts/acct/deploymentShapes/ds/versions/v1"
        assert svc.accelerator_type == "NVIDIA_H100_80GB"
        assert svc.accelerator_count == 8
        assert svc.training_profile is handle.training_profile

    def test_reference_client_job_id_uses_policy_trainer_for_shared_reference(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._owned_reference_handles = []
        svc._reference_handle = None
        svc._managed_handle = SimpleNamespace(
            trainer_endpoint=SimpleNamespace(job_id="trainer-1"),
        )

        assert svc.reference_client_job_id == "trainer-1"
        assert svc.reference_trainer_job_id is None

    def test_reference_client_job_id_uses_separate_reference_trainer(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._owned_reference_handles = []
        svc._reference_handle = SimpleNamespace(trainer_endpoint=SimpleNamespace(job_id="ref-trainer-1"))
        svc._managed_handle = SimpleNamespace(
            trainer_endpoint=SimpleNamespace(job_id="trainer-1"),
        )

        assert svc.reference_client_job_id == "ref-trainer-1"
        assert svc.reference_trainer_job_id == "ref-trainer-1"

    def test_create_reference_client_uses_preprovisioned_reference_handle(self):
        reference_handle = SimpleNamespace(
            training_client="reference-training",
            trainer_endpoint=SimpleNamespace(job_id="ref-trainer-1"),
        )
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = SimpleNamespace(
            base_model="accounts/acct/models/base",
            lora_rank=0,
            reference_training_shape_id="ref-shape",
            reference_trainer_job_id=None,
        )
        svc._default_user_metadata = None
        svc._reference_handle = None
        svc._owned_reference_handles = []
        svc._reference_handles_by_rank = {}
        svc._managed_lifecycle_lock = RLock()
        svc._service_closed = False
        svc._ensure_managed_handle = MagicMock(return_value=SimpleNamespace(reference_handle=reference_handle))
        svc._provision_reference_handle = MagicMock()

        result = svc.create_reference_client("accounts/acct/models/base", lora_rank=0)

        assert result == "reference-training"
        assert svc._reference_handle is reference_handle
        svc._provision_reference_handle.assert_not_called()

    def test_required_service_properties_raise_when_metadata_missing(self):
        handle = SimpleNamespace(
            training_client="training",
            sampler_backend=None,
            trainer_endpoint=SimpleNamespace(job_id="trainer-1"),
            deployment=SimpleNamespace(deployment_id="deployment-1"),
            max_context_length=None,
        )
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            training_shape_id="accounts/acct/trainingShapes/shape",
        )

        with patch(
            "fireworks.training.sdk.managed._create_managed_tinker_client",
            return_value=handle,
        ):
            svc.create_training_client("accounts/acct/models/base")

        with pytest.raises(RuntimeError, match="max context length"):
            _ = svc.max_context_length

    def test_create_training_client_rejects_conflicting_base_model(self):
        # base_model/lora_rank are single-sourced from the service config; a
        # divergent create_training_client value is deprecated + ignored.
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            lora_rank=8,
        )
        handle = SimpleNamespace(training_client="tc", sampler_backend=None)
        with patch("fireworks.training.sdk.managed._create_managed_tinker_client", return_value=handle):
            with pytest.raises(ValueError, match="base_model is fixed"):
                svc.create_training_client("accounts/acct/models/OTHER", lora_rank=8)

    def test_create_training_client_no_deprecation_when_matching(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            lora_rank=8,
        )
        handle = SimpleNamespace(training_client="tc", sampler_backend=None)
        with patch("fireworks.training.sdk.managed._create_managed_tinker_client", return_value=handle):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                svc.create_training_client("accounts/acct/models/base", lora_rank=8)
        assert not any("override is deprecated" in str(w.message) for w in caught)

    def test_managed_deployment_id_prefers_provisioned_handle(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            deployment_id="requested-deployment",
        )
        assert svc.managed_deployment_id == "requested-deployment"

        svc._managed_handle = SimpleNamespace(
            deployment=SimpleNamespace(deployment_id="resolved-deployment"),
        )
        assert svc.managed_deployment_id == "resolved-deployment"

    def test_from_firetitan_config_accepts_managed_by(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            managed_by="parent-job",
        )

        assert svc._managed_config.managed_by == "parent-job"

    def test_from_firetitan_config_accepts_preemptible(self):
        svc = FiretitanServiceClient.from_firetitan_config(
            api_key="fw-key",
            base_url=None,
            base_model="accounts/acct/models/base",
            preemptible=True,
        )

        assert svc._managed_config.preemptible is True

    def test_existing_managed_deployment_is_reattached_with_patch(self):
        deploy_mgr = MagicMock()
        existing = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
            hot_load_trainer_job="accounts/acct/rlorTrainerJobs/old-job",
            hot_load_transition_type=None,
            deployment_shape_version=None,
        )
        deploy_mgr.get.return_value = existing
        deploy_mgr.reattach_trainer.return_value = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
            hot_load_trainer_job="accounts/acct/rlorTrainerJobs/job-1",
        )
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            deployment_id="dep-1",
            reattach_settle_timeout_s=5,
            reattach_poll_interval_s=0.01,
        )

        deployment = _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape=None,
        ).deployment

        assert deployment.deployment_id == "dep-1"
        deploy_mgr.reattach_trainer.assert_called_once_with(
            existing,
            base_model="accounts/acct/models/base",
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            timeout_s=5,
            poll_interval_s=0.01,
            hot_load_transition_type=None,
        )
        deploy_mgr.wait_for_ready.assert_not_called()

    def test_existing_managed_deployment_already_attached_is_reused(self):
        deploy_mgr = MagicMock()
        existing = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
            hot_load_trainer_job="accounts/acct/rlorTrainerJobs/job-1",
            hot_load_transition_type=None,
            deployment_shape_version=None,
        )
        deploy_mgr.get.return_value = existing
        deploy_mgr.reattach_trainer.return_value = existing
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            deployment_id="dep-1",
        )

        deployment = _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape=None,
        ).deployment

        assert deployment is existing
        deploy_mgr.reattach_trainer.assert_called_once_with(
            existing,
            base_model="accounts/acct/models/base",
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            timeout_s=config.reattach_settle_timeout_s,
            poll_interval_s=config.reattach_poll_interval_s,
            hot_load_transition_type=None,
        )

    def test_reattach_forwards_requested_hot_load_transition_type(self):
        deploy_mgr = MagicMock()
        existing = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
            hot_load_trainer_job="accounts/acct/rlorTrainerJobs/job-1",
            hot_load_transition_type="ASYNC",
            deployment_shape_version=None,
        )
        deploy_mgr.get.return_value = existing
        deploy_mgr.reattach_trainer.return_value = existing
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            deployment_id="dep-1",
            hot_load_transition_type="sync",
        )

        result = _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape=None,
        )

        assert result.deployment is existing
        assert result.reattached is True
        assert deploy_mgr.reattach_trainer.call_args.kwargs["hot_load_transition_type"] == "SYNC"

    def test_reattach_does_not_resync_for_default_async_transition(self):
        deploy_mgr = MagicMock()
        existing = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
            hot_load_trainer_job="accounts/acct/rlorTrainerJobs/job-1",
            hot_load_transition_type=None,
            deployment_shape_version=None,
        )
        deploy_mgr.get.return_value = existing
        deploy_mgr.reattach_trainer.return_value = existing
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            deployment_id="dep-1",
            hot_load_transition_type="async",
        )

        result = _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape=None,
        )

        assert result.deployment is existing
        assert result.reattached is False
        assert deploy_mgr.reattach_trainer.call_args.kwargs["hot_load_transition_type"] == "ASYNC"

    def test_created_managed_deployment_carries_hot_load_transition_type(self):
        deploy_mgr = MagicMock()
        deploy_mgr.create_or_get.return_value = SimpleNamespace(
            state="READY",
            deployment_id="dep-1",
        )
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
            hot_load_transition_type="SYNC",
        )

        _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape="accounts/acct/deploymentShapes/shape/versions/1",
        )

        created = deploy_mgr.create_or_get.call_args.args[0]
        assert created.hot_load_transition_type == "SYNC"

    def test_managed_config_rejects_unknown_hot_load_transition_type(self):
        with pytest.raises(ValueError, match="hot_load_transition_type"):
            _ManagedTinkerConfig(
                base_model="accounts/acct/models/base",
                hot_load_transition_type="DRAIN",
            )

    def test_generated_managed_deployment_id_does_not_reattach(self):
        deploy_mgr = MagicMock()
        deploy_mgr.create_or_get.return_value = SimpleNamespace(
            state="READY",
            deployment_id="generated-dep",
        )
        config = _ManagedTinkerConfig(
            base_model="accounts/acct/models/base",
        )

        deployment = _create_or_reattach_deployment_result(
            deploy_mgr,
            config,
            trainer_job_name="accounts/acct/rlorTrainerJobs/job-1",
            deployment_shape="accounts/acct/deploymentShapes/ds/versions/1",
        ).deployment

        assert deployment.deployment_id == "generated-dep"
        deploy_mgr.get.assert_not_called()
        deploy_mgr.update.assert_not_called()

    def test_list_and_promote_checkpoints_delegate_to_managed_trainer_manager(self):
        # The cookbook's TrainingCheckpoints treats the service as its
        # control-plane checkpoint client. These must delegate to the managed
        # TrainerJobManager (TrainerJobManager had them; ServiceClient does not).
        manager = MagicMock()
        manager.list_checkpoints.return_value = [{"name": "cp", "promotable": True}]
        manager.promote_checkpoint.return_value = {"model": "accounts/acct/models/out"}

        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_handle = SimpleNamespace(trainer_manager=manager)

        rows = svc.list_checkpoints("job-1")
        assert rows == [{"name": "cp", "promotable": True}]
        manager.list_checkpoints.assert_called_once_with("job-1", page_size=200)

        result = svc.promote_checkpoint(
            name="accounts/acct/rlorTrainerJobs/job-1/checkpoints/cp",
            output_model_id="out",
            base_model="accounts/acct/models/base",
        )
        assert result == {"model": "accounts/acct/models/out"}
        manager.promote_checkpoint.assert_called_once_with(
            name="accounts/acct/rlorTrainerJobs/job-1/checkpoints/cp",
            output_model_id="out",
            base_model="accounts/acct/models/base",
        )

    def test_checkpoint_ops_without_trainer_raise_runtime_error(self):
        # No provisioned handle -> a clear error, not the AttributeError that
        # _latest_resumable would silently swallow into a spurious fresh start.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_handle = None
        with pytest.raises(RuntimeError, match="require a provisioned trainer"):
            svc.list_checkpoints("job-1")
        with pytest.raises(RuntimeError, match="require a provisioned trainer"):
            svc.promote_checkpoint(name="x", output_model_id="out", base_model="base")

    def test_create_sampling_client_requires_managed_sampler_state(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None

        with pytest.raises(NotImplementedError, match="SDK-managed sampler state"):
            svc.create_sampling_client(base_model="accounts/acct/models/base")

    def test_create_sampling_client_hotloads_sdk_managed_snapshot(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        sampler_backend = MagicMock()
        sampler_backend.hotload_saved_snapshot.return_value = True
        sampler_backend.get_sampling_client.return_value = SimpleNamespace(deployment_sampler=MagicMock())
        svc._sampler_backend = sampler_backend

        result = svc.create_sampling_client(model_path="snapshot-1")

        assert result is sampler_backend.get_sampling_client.return_value
        sampler_backend.hotload_saved_snapshot.assert_called_once_with("snapshot-1")

    def test_create_sampling_client_uses_serverless_completions_route(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {"X-Test-Header": "1"}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        # This service created run-1, so its checkpoints route through its own session.
        svc._training_clients = [SimpleNamespace(run_id="run-1", routing_matrix_format=None, r3_store_id=None)]

        sampler = svc.create_sampling_client(model_path="test-account/run-1/step-1")

        expected_model = "accounts/test-account/trainingSessions/ts-abc123/checkpoints/test-account/run-1/step-1"
        assert sampler.deployment_sampler.base_url == "https://api.example.com/training/v1/serverless"
        assert sampler.deployment_sampler.model == expected_model
        assert sampler.deployment_sampler.api_key == "fw_test"
        assert sampler.deployment_sampler.additional_headers == {"X-Test-Header": "1"}
        sampler.close()

    @pytest.mark.parametrize(
        "model_path,expected_model",
        [
            (
                "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
                "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            ),
            (
                "trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
                "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            ),
            (
                "ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
                "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            ),
            # Session path alone: that session's base weights.
            (
                "accounts/test-account/trainingSessions/ts-remote456",
                "accounts/test-account/trainingSessions/ts-remote456",
            ),
        ],
    )
    def test_create_sampling_client_targets_remote_session_checkpoint(self, model_path, expected_model):
        # A model_path that names a training session routes to that session's
        # rollout host, not the caller's own (unbound) session — the standalone
        # path that avoids create_model and its concurrent-run slot.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-own789")

        sampler = svc.create_sampling_client(model_path=model_path)

        assert sampler.deployment_sampler.model == expected_model
        sampler.close()

    @staticmethod
    def _standalone_sampler_service():
        # A fresh serverless service that never called create_model: its own
        # session has no route, like a per-activity eval worker.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-fresh000")
        svc._training_clients = []
        return svc

    @staticmethod
    def _patch_sampler_route_post(status_code=200, text=""):
        rest = MagicMock()
        rest._post.return_value = SimpleNamespace(status_code=status_code, text=text)
        rest_cls = MagicMock()
        rest_cls.return_value.__enter__.return_value = rest
        return patch("fireworks.training.sdk.client._RestClient", rest_cls), rest_cls, rest

    def test_create_sampling_client_standalone_base_model_binds_route(self):
        # Tinker parity: create_sampling_client(base_model=...) with no
        # create_model anywhere binds its own route and uses no training quota.
        svc = self._standalone_sampler_service()
        patcher, rest_cls, rest = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")

        rest_cls.assert_called_once()
        assert rest_cls.call_args.kwargs["base_url"] == "https://api.example.com/training/v1/serverless"
        rest._post.assert_called_once_with(
            "/api/v1/create_sampling_route", json={"base_model": "accounts/fireworks/models/qwen3p5-9b"}
        )
        assert (
            sampler.deployment_sampler.model
            == "accounts/test-account/trainingSamplers/accounts/fireworks/models/qwen3p5-9b"
        )
        sampler.close()

    def test_create_sampling_client_standalone_checkpoint_binds_route(self):
        # A checkpoint saved by another process's run (training may have ended)
        # samples with no create_model on this service.
        svc = self._standalone_sampler_service()
        patcher, _, rest = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(model_path="test-account/run-99999999999999999999999999999999/step-5")

        rest._post.assert_called_once_with(
            "/api/v1/create_sampling_route",
            json={"training_run": "accounts/test-account/trainingRuns/run-99999999999999999999999999999999"},
        )
        assert (
            sampler.deployment_sampler.model
            == "accounts/test-account/trainingSamplers/checkpoints/test-account/run-99999999999999999999999999999999/step-5"
        )
        sampler.close()

    def test_create_sampling_client_standalone_rejects_cross_account_checkpoint(self):
        svc = self._standalone_sampler_service()
        patcher, _, rest = self._patch_sampler_route_post()
        with patcher, pytest.raises(ValueError, match="belongs to account"):
            svc.create_sampling_client(model_path="other-account/run-99999999999999999999999999999999/step-5")
        rest._post.assert_not_called()

    def test_create_sampling_client_standalone_surfaces_bind_failure(self):
        # e.g. a gateway without create_sampling_route, or a gated pool.
        svc = self._standalone_sampler_service()
        patcher, _, _ = self._patch_sampler_route_post(status_code=403, text="pool is early access")
        with patcher, pytest.raises(RuntimeError, match="403"):
            svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")

    def test_create_sampling_client_session_path_does_not_bind(self):
        # A model_path naming a live session keeps using that session's route.
        svc = self._standalone_sampler_service()
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(
                model_path="accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-1/step-2"
            )
        rest_cls.assert_not_called()
        assert (
            sampler.deployment_sampler.model
            == "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-1/step-2"
        )
        sampler.close()

    def test_create_sampling_client_standalone_rejects_malformed_checkpoint(self):
        svc = self._standalone_sampler_service()
        patcher, _, rest = self._patch_sampler_route_post()
        run = "run-" + "9" * 32
        with patcher:
            for model_path in (
                f"test-account/{run}/../../victim/{run}/step-5",
                f"test-account/{run}/step_5",
                "test-account/run-9/step-5",
            ):
                with pytest.raises(ValueError, match="sampler checkpoint path"):
                    svc.create_sampling_client(model_path=model_path)
        rest._post.assert_not_called()

    def test_create_sampling_client_short_path_uses_own_session(self):
        # A session-relative name still targets this service's own session once
        # it created a model; it never binds a standalone route.
        svc = self._standalone_sampler_service()
        svc._training_clients = [SimpleNamespace(run_id="run-1", routing_matrix_format=None, r3_store_id=None)]
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(model_path="step-5")
        rest_cls.assert_not_called()
        assert (
            sampler.deployment_sampler.model == "accounts/test-account/trainingSessions/ts-fresh000/checkpoints/step-5"
        )
        sampler.close()

    @pytest.mark.parametrize("model_path", ["", "  ", "/", "//"])
    @pytest.mark.parametrize("has_model", [False, True])
    def test_create_sampling_client_rejects_empty_model_path(self, model_path, has_model):
        svc = self._standalone_sampler_service()
        svc._created_base_model = has_model
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher, pytest.raises(ValueError, match="model_path must not be empty"):
            svc.create_sampling_client(model_path=model_path)
        rest_cls.assert_not_called()

    def test_create_sampling_client_base_model_after_reference_model_uses_session(self, caplog):
        # create_base_training_client binds the session without a run-scoped
        # training client; base sampling must stay on that session.
        svc = self._standalone_sampler_service()
        svc._created_base_model = True
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher, caplog.at_level(logging.WARNING):
            sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/other")
        rest_cls.assert_not_called()
        assert sampler.deployment_sampler.model == "accounts/test-account/trainingSessions/ts-fresh000"
        assert "base_model is ignored" in caplog.text
        sampler.close()

    def test_create_sampling_client_standalone_forwards_default_headers(self):
        svc = self._standalone_sampler_service()
        svc._serverless_caller_headers = {"X-Custom": "a"}
        svc._managed_additional_headers = {"X-Routing": "b"}
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")
        assert rest_cls.call_args.kwargs["additional_headers"] == {"X-Custom": "a", "X-Routing": "b"}
        sampler.close()

    def test_create_sampling_client_standalone_unresolved_account_sends_nothing(self):
        svc = self._standalone_sampler_service()
        svc._cp_account_id = None
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher, pytest.raises(ValueError, match="resolvable Fireworks account"):
            svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")
        rest_cls.assert_not_called()

    def test_create_sampling_client_standalone_requires_account(self):
        # No account in the path and none resolvable: fail loudly instead of
        # baking "None" into the route.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = None
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-own789")

        with pytest.raises(ValueError, match="resolvable Fireworks account"):
            svc.create_sampling_client(
                model_path="ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2"
            )

    def test_sampler_handle_keeps_only_recognized_request_context_and_restores_env_access(self, monkeypatch):
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456",
            api_key="fw_main",
            additional_headers={"X-Keep": "1"},
        )
        sampler.deployment_sampler._request_context = {"session": "ts-remote456", "junk": "secret-value"}
        handle = sampler.get_sampler_handle()
        sampler.close()
        assert b"secret-value" not in base64.urlsafe_b64decode(handle)

        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_worker")
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_ID", "cf-id")
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_SECRET", "cf-secret")
        restored = FiretitanSamplingClient.from_sampler_handle(handle)
        try:
            # The receiving process adds its own Cloudflare Access headers.
            assert restored.deployment_sampler.additional_headers == {
                "X-Keep": "1",
                "CF-Access-Client-Id": "cf-id",
                "CF-Access-Client-Secret": "cf-secret",
            }
            assert restored.deployment_sampler._request_context == {"session": "ts-remote456"}
        finally:
            restored.close()

    def test_binding_applies_overrides_without_mutating_the_supplied_sampler(self):
        service = self._standalone_sampler_service()
        original = FiretitanSamplingClient.create(
            inference_url="https://api.example.com",
            model="test-model",
            api_key="test-key",
        )
        original_sampler = original.deployment_sampler
        tokenizer = object()
        bound = service.create_sampling_client(
            None,
            None,
            None,
            original_sampler,
            tokenizer=tokenizer,
        )
        try:
            assert bound.deployment_sampler.tokenizer is tokenizer
            assert original_sampler.tokenizer is None
        finally:
            bound.close()
            original.close()

    def test_firetitan_sampling_client_pickle_roundtrip(self, monkeypatch):
        # Tinker parity: the pickle carries the connection state, credentials
        # included, so a worker needs no environment of its own.
        monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            api_key="fw_main",
            additional_headers={"X-Test-Header": "1"},
        )
        restored = pickle.loads(pickle.dumps(sampler))
        try:
            assert restored.deployment_sampler.api_key == "fw_main"
            assert restored.deployment_sampler.base_url == "https://api.example.com/training/v1/serverless"
            assert (
                restored.deployment_sampler.model
                == "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2"
            )
            assert restored.deployment_sampler.additional_headers == {"X-Test-Header": "1"}
        finally:
            sampler.close()
            restored.close()

    def test_firetitan_sampling_client_sampler_handle_carries_no_credentials(self, monkeypatch):
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            api_key="fw_main_secret",
            additional_headers={
                "Authorization": "Bearer fw_hdr_secret",
                "X-Fireworks-Api-Key": "fw_hdr_key",
                "CF-Access-Client-Secret": "cf_hdr_secret",
                "X-Keep": "1",
            },
        )
        sampler.deployment_sampler.negotiate_routing_matrix_format("parquet_v1", "store-1")
        handle = sampler.get_sampler_handle()
        sampler.close()
        decoded = base64.urlsafe_b64decode(handle)
        for secret in (b"fw_main_secret", b"fw_hdr_secret", b"fw_hdr_key", b"cf_hdr_secret"):
            assert secret not in decoded

        monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="no credentials"):
            FiretitanSamplingClient.from_sampler_handle(handle)

        restored = FiretitanSamplingClient.from_sampler_handle(handle, api_key="fw_worker")
        try:
            assert restored.deployment_sampler.api_key == "fw_worker"
            assert (
                restored.deployment_sampler.model
                == "accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2"
            )
            assert restored.deployment_sampler.additional_headers == {"X-Keep": "1"}
            assert restored.deployment_sampler.r3_store_id == "store-1"
        finally:
            restored.close()

        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env")
        from_env = FiretitanSamplingClient.from_sampler_handle(handle)
        try:
            assert from_env.deployment_sampler.api_key == "fw_env"
        finally:
            from_env.close()

    def test_firetitan_sampling_client_pickle_preserves_negotiated_routing(self, monkeypatch):
        # A negotiated parquet_v1 R3 binding and rollout_tokens_supported must survive pickling to workers.
        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test")
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456/checkpoints/test-account/run-0123456789abcdef0123456789abcdef/step-2",
            api_key="fw_test",
        )
        assert sampler.rollout_tokens_supported is False
        sampler.deployment_sampler.negotiate_routing_matrix_format(
            "parquet_v1", "store-1", rollout_tokens_supported=True
        )
        restored = pickle.loads(pickle.dumps(sampler))
        try:
            assert restored.deployment_sampler.r3_store_id == "store-1"
            assert restored.deployment_sampler.routing_matrix_format == "parquet_v1"
            assert restored.rollout_tokens_supported is True
        finally:
            sampler.close()
            restored.close()

    def test_serverless_caller_headers_keep_cloudflare_access_and_drop_api_keys(self, monkeypatch):
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_ID", "cf-id")
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_SECRET", "cf-secret")
        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_env")
        headers = _serverless_caller_headers({"X-Custom": "a", "X-Fireworks-Api-Key": "fw_hdr"})
        assert headers == {"CF-Access-Client-Id": "cf-id", "CF-Access-Client-Secret": "cf-secret", "X-Custom": "a"}

    def test_sampler_handle_uses_the_worker_cloudflare_pair(self, monkeypatch):
        # A handle never mixes a producer's Cloudflare id with a worker's
        # secret: both headers drop together, and the worker env supplies its
        # own pair.
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456",
            api_key="fw_main",
            additional_headers={"CF-Access-Client-Id": "cf-id-a", "CF-Access-Client-Secret": "cf-secret-a"},
        )
        handle = sampler.get_sampler_handle()
        sampler.close()

        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_worker")
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_ID", "cf-id-b")
        monkeypatch.setenv("CLOUDFLARE_ACCESS_CLIENT_SECRET", "cf-secret-b")
        restored = FiretitanSamplingClient.from_sampler_handle(handle)
        try:
            assert restored.deployment_sampler.additional_headers == {
                "CF-Access-Client-Id": "cf-id-b",
                "CF-Access-Client-Secret": "cf-secret-b",
            }
        finally:
            restored.close()

    def test_create_sampling_client_standalone_samples_with_bind_headers(self):
        svc = self._standalone_sampler_service()
        svc._serverless_caller_headers = {"CF-Access-Client-Id": "cf-id", "X-Custom": "a"}
        svc._managed_additional_headers = {"X-Routing": "b"}
        patcher, rest_cls, _ = self._patch_sampler_route_post()
        with patcher:
            sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")
        expected = {"CF-Access-Client-Id": "cf-id", "X-Custom": "a", "X-Routing": "b"}
        assert rest_cls.call_args.kwargs["additional_headers"] == expected
        assert sampler.deployment_sampler.additional_headers == expected
        sampler.close()

    def test_firetitan_sampling_client_pickle_keeps_r3_guard(self, monkeypatch):
        monkeypatch.setenv("FIREWORKS_API_KEY", "fw_worker")
        sampler = FiretitanSamplingClient.create(
            inference_url="https://api.example.com/training/v1/serverless",
            model="accounts/test-account/trainingSessions/ts-remote456",
            api_key="fw_main",
        )
        sampler.deployment_sampler._r3_binding_required = True
        restored = pickle.loads(pickle.dumps(sampler))
        try:
            assert restored.deployment_sampler._r3_binding_required is True
        finally:
            sampler.close()
            restored.close()

    @pytest.mark.parametrize(
        "model_path,expect_bound",
        [
            ("test-account/run-1/step-1", True),
            (
                "accounts/test-account/trainingSessions/ts-remote456/checkpoints/"
                + "test-account/run-0123456789abcdef0123456789abcdef/step-2",
                False,
            ),
        ],
    )
    def test_create_sampling_client_binds_r3_only_for_own_session(self, model_path, expect_bound):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._training_clients = [
            SimpleNamespace(run_id="run-1", routing_matrix_format="parquet_v1", r3_store_id="store-own")
        ]

        sampler = svc.create_sampling_client(model_path=model_path)
        try:
            assert sampler.deployment_sampler.r3_store_id == ("store-own" if expect_bound else None)
        finally:
            sampler.close()

    @pytest.mark.parametrize("marker", ["", "store", "pooled:", "unknown:store", "dedicated:cmek-replay-v1:store"])
    def test_trainer_requires_a_scoped_protected_store(self, marker):
        with pytest.raises(TrainingError, match="Invalid protected replay store"):
            FiretitanTrainingClient(
                SimpleNamespace(get_session_id=lambda: "ts", _client_config=None),
                0,
                "model",
                routing_matrix_format="parquet_v1",
                r3_store_id="cmek-replay-v1:" + marker,
            )

    def test_pooled_replay_retries_account_lookup_without_recreating_run(self):
        svc = self._standalone_sampler_service()
        svc.holder._client_config = None
        account = "test-account"
        run = "run-" + "b" * 32
        source = "run-" + "a" * 32
        model_id = f"{run}:train:0"
        recipient = f"accounts/{account}/trainingRuns/{run}"
        with patch.object(svc, "_resolved_account_id", side_effect=[None, None, account]) as lookup:
            # CreateModel already succeeded. Keep its durable run ID even when
            # the optional account lookup fails immediately after creation.
            trainer = FiretitanTrainingClient(
                svc.holder,
                0,
                model_id,
                run_name=svc._serverless_run_name(model_id),
                resolve_run_name=svc._serverless_run_name,
                routing_matrix_format="parquet_v1",
                r3_store_id="cmek-replay-v1:pooled:store-1",
                supports_rollout_tokens_references=True,
            )
            assert trainer.run_id == run
            assert trainer.run_name is None
            assert not trainer.supports_rollout_tokens_references
            assert lookup.call_count == 1
            with pytest.raises(TrainingError, match="recipient run name"):
                trainer._bind_replay_store(SimpleNamespace())
            path = f"accounts/{account}/trainingSessions/ts-remote456/checkpoints/{account}/{source}/step-2"
            sampler = svc.create_sampling_client(model_path=path, training_client=trainer)
            try:
                assert sampler.deployment_sampler.replay_recipient == recipient
                assert trainer.run_name == trainer.replay_recipient == recipient
                assert lookup.call_count == 3
            finally:
                sampler.close()

    def test_pooled_replay_requires_run_and_preserves_regional_store(self):
        from fireworks.training.sdk.sampling import DeploymentSampler

        store = "US_VIRGINIA_1_DEV:/mnt/checkpoints/lane"
        marker = "cmek-replay-v1:"
        with pytest.raises(TrainingError, match="recipient run name"):
            FiretitanTrainingClient(
                SimpleNamespace(get_session_id=lambda: "ts", _client_config=None),
                0,
                "model",
                routing_matrix_format="parquet_v1",
                r3_store_id=marker + "pooled:" + store,
            )
        for recipient in ("dedicated", "accounts/test-account/trainingRuns/run-b"):
            ds = DeploymentSampler.__new__(DeploymentSampler)
            ds.negotiate_routing_matrix_format("parquet_v1", marker + store, replay_recipient=recipient)
            assert ds.r3_store_id == store
            assert ds.negotiated_replay_store == marker + store
            with pytest.raises(ValueError):
                ds.negotiate_routing_matrix_format("parquet_v1", None, replay_recipient=recipient)
            assert ds.r3_store_id == store

    @pytest.mark.parametrize(("scope", "recipient_letter"), [("pooled", "a"), ("pooled", "b"), ("dedicated", "b")])
    def test_explicit_replay_binding_uses_recipient_for_adapter_a(self, scope, recipient_letter):
        from fireworks.training.sdk._wire.negotiation import WireState

        account = "test-account"
        run_a = "run-" + "a" * 32
        run_b = "run-" + recipient_letter * 32
        recipient = f"accounts/{account}/trainingRuns/{run_b}"
        svc = self._standalone_sampler_service()
        svc.holder._client_config = None
        trainer = FiretitanTrainingClient(
            svc.holder,
            0,
            run_b + ":train:0",
            run_name=recipient,
            comms="v2",
            routing_matrix_format="parquet_v1",
            r3_store_id=f"cmek-replay-v1:{scope}:store-1",
            supports_rollout_tokens_references=True,
        )
        assert not trainer.supports_rollout_tokens_references
        with pytest.raises(ValueError, match="Protected replay does not support rollout_tokens_references"):
            trainer._validate_replay_references(
                [SimpleNamespace(model_input=SimpleNamespace(rollout_tokens_references={}))]
            )
        path = f"accounts/{account}/trainingSessions/ts-remote456/checkpoints/{account}/{run_a}/step-2"
        if scope == "pooled":
            # Use the same adapter on an unprotected sibling. No replay
            # credential or marked store may leak between the two clients.
            plain = FiretitanTrainingClient(
                svc.holder,
                1,
                "run-" + "c" * 32 + ":train:0",
                run_name=f"accounts/{account}/trainingRuns/run-{'c' * 32}",
                routing_matrix_format="parquet_v1",
                comms="v2",
                r3_store_id="store-1",
                supports_rollout_tokens_references=True,
            )
            # The plaintext control only advertises token files on the v2 wire.
            plain._wire_state = WireState(wire="v2")
            sampler = svc.create_sampling_client(model_path=path, training_client=trainer)
            other = svc.create_sampling_client(model_path=path, training_client=plain)
            try:
                headers = {}
                other.deployment_sampler._set_shared_storage_headers(headers, None)
                assert headers == {"x-fireworks-r3-store-id": "store-1"}
                assert other.deployment_sampler.rollout_tokens_supported
                assert sampler.deployment_sampler.replay_recipient == recipient
            finally:
                other.close()
        else:
            # A dedicated job has a bound deployment. Its store cannot stand in for
            # a recipient run on the pooled session route, even for the same account.
            with pytest.raises(ValueError, match="dedicated sampler"):
                svc.create_sampling_client(model_path=path, training_client=trainer)
            dedicated = FiretitanSamplingClient.create(
                inference_url="https://api.example.com",
                model=f"accounts/{account}/deployments/dep-a",
                api_key="fw_test",
            )
            try:
                sampler = svc.create_sampling_client(
                    deployment_sampler=dedicated.deployment_sampler, training_client=trainer
                )
            finally:
                dedicated.close()
        try:
            handle = sampler.get_sampler_handle()
            restored = FiretitanSamplingClient.from_sampler_handle(handle, api_key="fw_worker")
            try:
                for instance in (sampler, restored):
                    ds = instance.deployment_sampler
                    assert not ds.rollout_tokens_supported
                    if scope == "pooled":
                        assert run_a in ds.model
                        assert ds.base_url == svc._training_base_url
                    else:
                        assert ds.model == f"accounts/{account}/deployments/dep-a"
                        assert ds.base_url == "https://api.example.com"
                    headers = {}
                    ds._set_shared_storage_headers(headers, None)
                    assert headers["x-fireworks-r3-store-id"] == "cmek-replay-v1:store-1"
                    assert headers.get("x-fireworks-replay-recipient") == (recipient if scope == "pooled" else None)
                    # The raw trainer advertisement and a serialized binding must agree.
                    binding = ds.replay_recipient
                    ds.negotiate_routing_matrix_format(
                        "parquet_v1", f"cmek-replay-v1:{scope}:store-1", replay_recipient=binding
                    )
                    assert ds.r3_store_id == "store-1"
                    wrong_scope = "dedicated" if scope == "pooled" else "pooled"
                    with pytest.raises(ValueError, match="scope"):
                        ds.negotiate_routing_matrix_format(
                            "parquet_v1", f"cmek-replay-v1:{wrong_scope}:store-2", replay_recipient=binding
                        )
                    with pytest.raises(ValueError, match="bound training recipient"):
                        ds.negotiate_routing_matrix_format("parquet_v1", "cmek-replay-v1:wrong-store")
                    after = {}
                    ds._set_shared_storage_headers(after, None)
                    assert after == headers
                damaged = json.loads(base64.urlsafe_b64decode(handle))
                damaged.pop("replay_recipient")
                with pytest.raises(ValueError, match="bound training recipient"):
                    FiretitanSamplingClient.from_sampler_handle(
                        base64.urlsafe_b64encode(json.dumps(damaged).encode()).decode(), api_key="fw_worker"
                    )
            finally:
                restored.close()
        finally:
            sampler.close()

    def test_create_sampling_client_account_qualified_path_skips_account_lookup(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-own789")
        model = "accounts/test-account/trainingSessions/ts-remote456"

        with patch.object(FiretitanServiceClient, "_resolved_account_id", side_effect=AssertionError("lookup")):
            sampler = svc.create_sampling_client(model_path=model)
        assert sampler.deployment_sampler.model == model
        sampler.close()

    def test_create_sampling_client_rejects_non_serverless_base_url(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1"
        svc._training_base_url = "https://api.example.com/training/v1"
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")

        with pytest.raises(ValueError, match="/training/v1/serverless"):
            svc.create_sampling_client(model_path="test-account/run-1/step-1")

    def test_create_sampling_client_serverless_base_model_route(self):
        # Base-only route omits /checkpoints/ so the rollout host serves the base model.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {"X-Test-Header": "1"}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._training_clients = [SimpleNamespace(run_id="run-1", routing_matrix_format=None, r3_store_id=None)]

        sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")

        expected_model = "accounts/test-account/trainingSessions/ts-abc123"
        assert sampler.deployment_sampler.base_url == "https://api.example.com/training/v1/serverless"
        assert sampler.deployment_sampler.model == expected_model
        assert sampler.deployment_sampler.api_key == "fw_test"
        assert sampler.deployment_sampler.additional_headers == {"X-Test-Header": "1"}
        sampler.close()

    def test_create_sampling_client_serverless_base_model_warns_value_ignored(self, caplog):
        # base_model selects base-only routing but its value is not used (the
        # rollout host serves the session base); the SDK must warn, not stay silent.
        import logging

        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._managed_additional_headers = {}
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._training_clients = [SimpleNamespace(run_id="run-1", routing_matrix_format=None, r3_store_id=None)]

        with caplog.at_level(logging.WARNING):
            sampler = svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")
        sampler.close()
        assert any("base_model is ignored" in r.message for r in caplog.records)

    def test_create_sampling_client_serverless_base_model_rejects_non_serverless_base_url(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1"
        svc._training_base_url = "https://api.example.com/training/v1"
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = "test-account"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")

        with pytest.raises(ValueError, match="/training/v1/serverless"):
            svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")

    def test_create_sampling_client_base_model_fails_when_account_unresolved(self):
        # Fail loudly instead of baking "None" into the route.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._sampler_backend = None
        svc._managed_config = None
        svc._managed_base_url = "https://api.example.com/training/v1/serverless"
        svc._training_base_url = "https://api.example.com/training/v1/serverless"
        svc._fireworks_api_key = "fw_test"
        svc._cp_account_id = None  # _resolved_account_id() degrades to None.
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._training_clients = [SimpleNamespace(run_id="run-1", routing_matrix_format=None, r3_store_id=None)]

        with pytest.raises(ValueError, match="resolvable Fireworks"):
            svc.create_sampling_client(base_model="accounts/fireworks/models/qwen3p5-9b")

    def test_hotload_sampler_snapshot_returns_none(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        sampler_backend = MagicMock()
        sampler_backend.hotload_saved_snapshot.return_value = True
        svc._sampler_backend = sampler_backend

        result = svc.hotload_sampler_snapshot("snapshot-1")

        assert result is None
        sampler_backend.hotload_saved_snapshot.assert_called_once_with("snapshot-1")

    def test_requires_initial_sampler_sync_until_hotload(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        svc._managed_handle = SimpleNamespace(requires_initial_sampler_sync=True)
        sampler_backend = MagicMock()
        sampler_backend.hotload_saved_snapshot.return_value = True
        svc._sampler_backend = sampler_backend

        assert svc.requires_initial_sampler_sync() is True

        svc.hotload_sampler_snapshot("step-11-session")

        assert svc.requires_initial_sampler_sync() is False
        assert svc._managed_handle.requires_initial_sampler_sync is False

    def test_requires_initial_sampler_sync_noops_without_handle(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_handle = None

        assert svc.requires_initial_sampler_sync() is False


def _bare_training_client():
    """A FiretitanTrainingClient with __init__ bypassed for unit testing."""
    client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
    CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
    client.routing_matrix_format, client.r3_store_id = None, None
    client._http_admissions = {}
    client._http_admission_slots = None
    client._sampler_backend = None
    client._tokenizer_model = None
    client._lora_rank = 0
    client._sampler_checkpoint_saved = False
    client._first_sampler_checkpoint_type = "base"
    return client


class TestGetTokenizer:
    def test_loads_from_managed_tokenizer_model_without_rpc(self):
        client = _bare_training_client()
        client._tokenizer_model = "Qwen/Qwen3-1.7B"
        with patch("transformers.AutoTokenizer.from_pretrained", return_value="tok") as load:
            result = client.get_tokenizer()
        assert result == "tok"
        load.assert_called_once_with("Qwen/Qwen3-1.7B", trust_remote_code=False)

    def test_raises_when_no_tokenizer_model(self):
        client = _bare_training_client()
        client._tokenizer_model = None
        with pytest.raises(ValueError, match="tokenizer_model"):
            client.get_tokenizer()


class TestTrainingClientSamplingHelpers:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client.routing_matrix_format, client.r3_store_id = None, None
        client._trainer_supports_rdma_weight_sync = False
        client._trainer_rdma_weight_sync_enabled = None
        client._http_admissions = {}
        client._http_admission_slots = None
        client._sampler_backend = None
        client._lora_rank = 0
        client._sampler_checkpoint_saved = False
        client._first_sampler_checkpoint_type = "base"
        return client

    @pytest.mark.parametrize("name", ["Step-1", "a" * 55, "dir/step-1"])
    def test_invalid_snapshot_name_rejected_before_submission(self, name):
        client = self._make_client()
        client.session_id = "test1234"

        with patch.object(client, "_get_request_id") as request_id:
            with pytest.raises(ValueError, match="Sampler snapshot name must use lowercase"):
                asyncio.run(client.save_weights_for_sampler_async(name))
            request_id.assert_not_called()

    def test_max_length_snapshot_name_accepted(self):
        client = self._make_client()
        client.session_id = "test1234"
        client._saved_sampler_names = set()
        name = "a" * 53 + "-"
        actual_name = f"{name}-test1234"
        result = SaveSamplerResult(path=actual_name, snapshot_name=actual_name)

        def run_submit(coro):
            out = asyncio.run(coro)
            return SimpleNamespace(result=lambda: out)

        with (
            patch.object(client, "_save_sampler_snapshot", new=AsyncMock(return_value=result)) as save,
            patch.object(client, "_submit_operation", side_effect=run_submit),
        ):
            assert client.save_weights_for_sampler(name).result().path == actual_name
        assert save.call_args.args == (actual_name,)

    def test_sampler_checkpoint_type_defaults_base_then_delta_for_full_param(self):
        client = self._make_client()

        assert client._next_sampler_checkpoint_type() == "base"
        client._sampler_checkpoint_saved = True
        assert client._next_sampler_checkpoint_type() == "delta"

    def test_sampler_checkpoint_type_defaults_base_for_lora(self):
        client = self._make_client()
        client._lora_rank = 8
        client._sampler_checkpoint_saved = True

        assert client._next_sampler_checkpoint_type() == "base"

    def test_sampler_checkpoint_type_accepts_explicit_override(self):
        client = self._make_client()

        assert client._next_sampler_checkpoint_type("delta") == "delta"
        assert client._next_sampler_checkpoint_type("base") == "base"

    def test_sampler_checkpoint_type_rejects_unknown_value(self):
        client = self._make_client()

        with pytest.raises(ValueError, match="checkpoint_type"):
            client._next_sampler_checkpoint_type("full")

    def test_save_weights_for_sampler_passes_checkpoint_override(self):
        client = self._make_client()
        client.session_id = "test1234"
        client._saved_sampler_names = set()
        result = SaveSamplerResult(path="raw/path", snapshot_name="step-1-test1234")

        def run_submit(coro):
            out = asyncio.run(coro)
            return SimpleNamespace(result=lambda: out)

        with (
            patch.object(client, "_save_sampler_snapshot", new=AsyncMock(return_value=result)) as save,
            patch.object(client, "_submit_operation", side_effect=run_submit),
        ):
            future = client.save_weights_for_sampler("step-1", checkpoint_type="base")

        assert future.result().path == "raw/path"
        assert save.call_args.args == ("step-1-test1234",)
        assert save.call_args.kwargs["resolved_checkpoint_type"] == "base"
        assert save.call_args.kwargs["ttl_seconds"] is None

    def test_save_weights_for_sampler_passes_export_precision(self):
        client = self._make_client()
        client.session_id = "test1234"
        client._saved_sampler_names = set()
        result = SaveSamplerResult(path="raw/path", snapshot_name="merged-test1234")

        def run_submit(coro):
            out = asyncio.run(coro)
            return SimpleNamespace(result=lambda: out)

        with (
            patch.object(client, "_save_sampler_snapshot", new=AsyncMock(return_value=result)) as save,
            patch.object(client, "_submit_operation", side_effect=run_submit),
        ):
            future = client.save_weights_for_sampler(
                "merged",
                checkpoint_type="merged_base",
                export_precision="nvfp4",
            )

        assert future.result().path == "raw/path"
        assert save.call_args.args == ("merged-test1234",)
        assert save.call_args.kwargs["resolved_checkpoint_type"] == "merged_base"
        assert save.call_args.kwargs["resolved_export_precision"] == "nvfp4"

    def test_save_weights_for_sampler_passes_export_rounding(self):
        client = self._make_client()
        client.session_id = "test1234"
        client._saved_sampler_names = set()
        result = SaveSamplerResult(path="raw/path", snapshot_name="merged-test1234")

        def run_submit(coro):
            out = asyncio.run(coro)
            return SimpleNamespace(result=lambda: out)

        with (
            patch.object(client, "_save_sampler_snapshot", new=AsyncMock(return_value=result)) as save,
            patch.object(client, "_submit_operation", side_effect=run_submit),
        ):
            future = client.save_weights_for_sampler(
                "merged",
                checkpoint_type="merged_base",
                export_rounding="nearest",
            )

        assert future.result().path == "raw/path"
        assert save.call_args.args == ("merged-test1234",)
        assert save.call_args.kwargs["resolved_checkpoint_type"] == "merged_base"
        assert save.call_args.kwargs["resolved_export_rounding"] == "nearest"

    def test_save_weights_for_sampler_rejects_rounding_without_merged_base(self):
        client = self._make_client()

        with pytest.raises(ValueError, match="export_rounding requires checkpoint_type='merged_base'"):
            client.save_weights_for_sampler_ext("step-1", checkpoint_type="base", export_rounding="nearest")

    def test_public_sdk_exposes_source_default(self):
        from fireworks.training.sdk import DEFAULT_MERGED_BASE_EXPORT_PRECISION

        assert DEFAULT_MERGED_BASE_EXPORT_PRECISION == "source"

    def test_save_weights_for_sampler_rejects_precision_without_merged_base(self):
        client = self._make_client()

        with pytest.raises(ValueError, match="requires checkpoint_type='merged_base'"):
            client.save_weights_for_sampler_ext(
                "step-1",
                checkpoint_type="base",
                export_precision="nvfp4",
            )

    def test_save_weights_for_sampler_records_public_path_and_snapshot_alias(self):
        from contextlib import nullcontext

        client = self._make_client()
        client.session_id = "test1234"
        client.model_id = "model"
        client._saved_sampler_names = set()
        sampler_backend = MagicMock()
        client._attach_sampler_backend(sampler_backend)
        client._get_request_id = MagicMock(return_value=41)

        public_path = "run-abc:train:0/step-1-test1234"

        def run_coroutine_threadsafe(coro):
            pending = Future()
            pending.set_result(asyncio.run(coro))
            return AwaitableConcurrentFuture(pending)

        client._take_turn = MagicMock(return_value=nullcontext())
        client._queue_state_logger = None
        client.holder = SimpleNamespace(
            run_coroutine_threadsafe=MagicMock(side_effect=run_coroutine_threadsafe),
            execute_with_retries=AsyncMock(return_value="save-future"),
        )

        with patch(
            "fireworks.training.sdk.client._APIFuture", AsyncMock(return_value=SimpleNamespace(path=public_path))
        ):
            result = client.save_weights_for_sampler_ext("step-1", checkpoint_type="delta")

        assert result == SaveSamplerResult(path=public_path, snapshot_name="step-1-test1234")
        calls = sampler_backend.remember_saved_snapshot.call_args_list
        assert [call.args[0] for call in calls] == [public_path, "step-1-test1234"]
        assert [call.kwargs for call in calls] == [
            {"checkpoint_type": "delta", "lora_rank": 0},
            {"checkpoint_type": "delta", "lora_rank": 0},
        ]

    def test_attach_sampler_backend_returns_self(self):
        client = self._make_client()
        sampler_backend = object()

        assert client._attach_sampler_backend(sampler_backend) is client
        assert client._sampler_backend is sampler_backend

    def test_create_sampling_client_hotloads_saved_sampler_path(self):
        client = self._make_client()
        sampler_backend = MagicMock()
        sampler_backend.hotload_saved_snapshot.return_value = True
        sampler_backend.get_sampling_client.return_value = SimpleNamespace(deployment_sampler=MagicMock())
        client._attach_sampler_backend(sampler_backend)

        result = client.create_sampling_client("sampler-path")

        assert result is sampler_backend.get_sampling_client.return_value
        sampler_backend.hotload_saved_snapshot.assert_called_once_with("sampler-path")

    def test_tinker_sampler_backend_hotloads_snapshot_identity(self):
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.api_key = "fw-key"
        deploy_mgr.inference_url = "https://inference.test"
        deploy_mgr.hotload_and_wait.return_value = True

        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            hotload_timeout_s=123,
        )

        assert sampler_backend.hotload_saved_snapshot("sampler-path") is True
        deploy_mgr.hotload_and_wait.assert_called_once_with(
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            snapshot_identity="sampler-path",
            incremental_snapshot_metadata=None,
            reset_prompt_cache="new_session",
            timeout_seconds=123,
            path=None,
            cmek_resource=None,
        )
        deploy_mgr.get.assert_not_called()

    def test_tinker_sampler_backend_cmek_uses_exact_snapshot_source(self):
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.api_key = "fw-key"
        deploy_mgr.inference_url = "https://inference.test"
        deploy_mgr.hotload_and_wait.return_value = True

        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            hot_load_bucket_url="gs://bucket/trainer-root/",
            cmek_resource="models/output-model",
            lora_rank=8,
        )

        assert sampler_backend.hotload_saved_snapshot("runs/run-1/step-2") is True
        kwargs = deploy_mgr.hotload_and_wait.call_args.kwargs
        assert kwargs["path"] == "gs://bucket/trainer-root/runs/run-1/step-2/"
        assert kwargs["cmek_resource"] == "models/output-model"
        assert kwargs["incremental_snapshot_metadata"] is None

    def test_tinker_sampler_backend_cmek_requires_bucket_root(self):
        deploy_mgr = MagicMock()
        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            cmek_resource="models/output-model",
            lora_rank=8,
        )

        with pytest.raises(RuntimeError, match="hot_load_bucket_url"):
            sampler_backend.hotload_saved_snapshot("step-1")

        deploy_mgr.hotload_and_wait.assert_not_called()

    def test_tinker_sampler_backend_full_param_delta_chain(self):
        """Full-param: first save is base (FULL hotload), later deltas carry
        incremental metadata referencing the previously loaded snapshot."""
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.get.return_value = SimpleNamespace(hot_load_bucket_url="gs://bucket/prefix")
        deploy_mgr.hotload_and_wait.return_value = True

        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            lora_rank=0,
        )

        # Step 1: base checkpoint -> FULL hotload (no incremental metadata).
        sampler_backend.remember_saved_snapshot("snap-base", checkpoint_type="base")
        assert sampler_backend.hotload_saved_snapshot("snap-base") is True
        assert deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"] is None

        # Step 2: delta checkpoint -> incremental metadata pins the prior snapshot.
        sampler_backend.remember_saved_snapshot("snap-delta", checkpoint_type="delta")
        assert sampler_backend.hotload_saved_snapshot("snap-delta") is True
        meta = deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"]
        assert meta == {
            "previous_snapshot_identity": "snap-base",
            "compression_format": "arc_v2",
            "checksum_format": "alder32",
        }

    def test_tinker_sampler_backend_lora_never_sends_incremental(self):
        """LoRA always hotloads a full adapter, even when typed 'delta'."""
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.get.return_value = SimpleNamespace(hot_load_bucket_url="gs://bucket/prefix")
        deploy_mgr.hotload_and_wait.return_value = True

        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            lora_rank=8,
        )

        sampler_backend.remember_saved_snapshot("snap-a", checkpoint_type="base")
        assert sampler_backend.hotload_saved_snapshot("snap-a") is True
        sampler_backend.remember_saved_snapshot("snap-b", checkpoint_type="delta")
        assert sampler_backend.hotload_saved_snapshot("snap-b") is True
        assert deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"] is None

    def test_tinker_sampler_backend_uses_snapshot_model_rank(self):
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.hotload_and_wait.return_value = True
        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            lora_rank=0,
        )

        sampler_backend.remember_saved_snapshot(
            "base",
            checkpoint_type="base",
            lora_rank=0,
        )
        assert sampler_backend.hotload_saved_snapshot("base") is True
        sampler_backend.remember_saved_snapshot(
            "adapter-a",
            checkpoint_type="delta",
            lora_rank=64,
        )

        assert sampler_backend.hotload_saved_snapshot("adapter-a") is True
        assert deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"] is None

    def test_tinker_sampler_backend_reset_snapshot_chain_forces_full_hotload(self):
        deploy_mgr = MagicMock()
        deploy_mgr.account_id = "acct"
        deploy_mgr.hotload_and_wait.return_value = True

        sampler_backend = _TinkerSamplerBackend(
            deploy_mgr=deploy_mgr,
            deployment_id="dep-1",
            base_model="accounts/acct/models/base",
            lora_rank=0,
        )

        sampler_backend.remember_saved_snapshot("snap-base", checkpoint_type="base")
        assert sampler_backend.hotload_saved_snapshot("snap-base") is True
        sampler_backend.remember_saved_snapshot("snap-delta", checkpoint_type="delta")
        assert sampler_backend.hotload_saved_snapshot("snap-delta") is True
        assert deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"] is not None

        sampler_backend.reset_snapshot_chain()
        sampler_backend.remember_saved_snapshot("snap-after-reattach", checkpoint_type="delta")
        assert sampler_backend.hotload_saved_snapshot("snap-after-reattach") is True

        assert deploy_mgr.hotload_and_wait.call_args.kwargs["incremental_snapshot_metadata"] is None

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward")
    def test_existing_response_tokens_metric_is_preserved(self, mock_forward_backward):
        client = self._make_client()
        future = MagicMock()
        future.result.return_value = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 1.0, "response_tokens": 7.0},
        )
        mock_forward_backward.return_value = future
        datum = MagicMock(spec=types.Datum)
        datum.advantage = None
        datum.model_input = types.ModelInput.from_ints([1])
        datum.loss_fn_inputs = {}

        result = client.forward_backward([datum], "cross_entropy").result()

        assert result.metrics["response_tokens"] == 7.0


class TestForwardBackwardCustomEmbedding:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        return client

    @patch("fireworks.training.sdk._core.lib.public_interfaces.training_client.TrainingClient.forward_backward_custom")
    def test_logprob_output_delegates_to_upstream_tinker(self, mock_forward_backward_custom):
        client = self._make_client()
        future = MagicMock()
        mock_forward_backward_custom.return_value = future

        result = client.forward_backward_custom([], MagicMock())

        assert result is future
        mock_forward_backward_custom.assert_called_once()

    @pytest.mark.parametrize("default_dtype", [torch.float32, torch.float64])
    @pytest.mark.parametrize("strided", [False, True])
    def test_logprob_output_reuses_precomputed_forward(self, monkeypatch, default_dtype, strided):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2]),
            loss_fn_inputs={
                "target_tokens": types.TensorData(
                    data=[2, 3, 4, 5],
                    dtype="int64",
                    shape=[2, 2],
                )
            },
        )
        values = np.array([-0.2, -0.4, -0.6, -0.8], dtype=np.float32)
        if strided:
            values = values[::-1].copy()[::-1]
        precomputed = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[
                {
                    "logprobs": types.TensorData(
                        data=values,
                        dtype="float32",
                        shape=[2, 2],
                    )
                }
            ],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 0.0},
        )
        captured = {}

        class _ImmediateFuture:
            def __init__(self, value):
                self.value = value

            def future(self):
                pending = Future()
                pending.set_result(self.value)
                return pending

            def result(self, timeout=None):
                return self.value

            async def result_async(self, timeout=None):
                return self.value

        class _Holder:
            def run_coroutine_threadsafe(self, coro):
                return _ImmediateFuture(asyncio.run(coro))

        client.holder = _Holder()

        async def fake_forward_backward(data, loss_fn, loss_fn_config):
            captured["data"] = data
            captured["loss_fn"] = loss_fn
            captured["loss_fn_config"] = loss_fn_config
            return _ImmediateFuture(backward_output)

        monkeypatch.setattr(client, "forward_backward_async", fake_forward_backward)

        def loss_fn(data, logprobs):
            assert data == [datum]
            torch.testing.assert_close(
                logprobs[0],
                torch.tensor([[-0.2, -0.4], [-0.6, -0.8]]),
            )
            coefficients = torch.tensor([[3.0, -1.0], [2.0, 4.0]])
            return (logprobs[0] * coefficients).sum(), {"custom": 2.0}

        previous_dtype = torch.get_default_dtype()
        try:
            torch.set_default_dtype(default_dtype)
            with patch.object(types.TensorData, "data", new_callable=PropertyMock) as copied:
                copied.side_effect = AssertionError("Precomputed tensors copied to Python lists")
                future = client.forward_backward_custom(
                    [datum],
                    loss_fn,
                    precomputed_forward=precomputed,
                )
                result = future.result()
        finally:
            torch.set_default_dtype(previous_dtype)

        assert result.metrics["custom"] == 2.0
        assert captured["loss_fn"] == "cross_entropy"
        assert captured["loss_fn_config"] is None
        linear_inputs = captured["data"][0].loss_fn_inputs
        assert linear_inputs["target_tokens"] == datum.loss_fn_inputs["target_tokens"]
        assert linear_inputs["weights"].data == pytest.approx([-3.0, 1.0, -2.0, -4.0])
        assert linear_inputs["weights"].shape == [2, 2]

    @pytest.mark.parametrize(
        ("outputs", "error"),
        [
            ([], "one output per datum"),
            (
                [
                    {
                        "logprobs": types.TensorData(
                            data=[-0.2],
                            dtype="float32",
                            shape=[1],
                        )
                    }
                ],
                "align with target_tokens",
            ),
        ],
    )
    def test_precomputed_forward_rejects_misaligned_outputs(self, outputs, error):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2]),
            loss_fn_inputs={
                "target_tokens": types.TensorData(
                    data=[2, 3],
                    dtype="int64",
                    shape=[2],
                )
            },
        )
        precomputed = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=outputs,
            metrics={},
        )

        with pytest.raises(ValueError, match=error):
            asyncio.run(
                client.forward_backward_custom_async(
                    [datum],
                    MagicMock(),
                    precomputed_forward=precomputed,
                )
            )

    def test_embedding_output_calls_loss_and_sends_embedding_grads(self, monkeypatch):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2]),
            loss_fn_inputs={},
        )
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[
                {
                    "embedding": types.TensorData(
                        data=[1.0, 2.0],
                        dtype="float32",
                        shape=[2],
                    )
                }
            ],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 0.0},
        )
        captured = {}

        class _ImmediateFuture:
            def __init__(self, value):
                self._value = value

            async def result_async(self, timeout=None):
                return self._value

            def result(self, timeout=None):
                return self._value

        async def fake_forward(data, pooling, output="embedding"):
            captured["forward_pooling"] = pooling
            captured["forward_output_mode"] = output
            return _ImmediateFuture(forward_output)

        async def fake_backward(data, pooling, output="embedding"):
            captured["backward_pooling"] = pooling
            captured["backward_output_mode"] = output
            captured["backward_data"] = data
            return _ImmediateFuture(backward_output)

        monkeypatch.setattr(client, "_forward_embedding_async", fake_forward)
        monkeypatch.setattr(client, "_forward_backward_embedding_async", fake_backward)

        def loss_fn(data, embeddings):
            assert data == [datum]
            return (embeddings[0] * torch.tensor([3.0, -1.0])).sum(), {"custom": 2.0}

        future = asyncio.run(
            client.forward_backward_custom_async(
                [datum],
                loss_fn,
                output="embedding",
                pooling="last",
            )
        )
        result = future.result()

        assert result.metrics["custom"] == 2.0
        assert captured["forward_pooling"] == "last"
        assert captured["backward_pooling"] == "last"
        grad_data = captured["backward_data"][0].loss_fn_inputs["embedding_grads"]
        assert grad_data.data == [3.0, -1.0]
        assert grad_data.shape == [2]

    def test_projection_output_preserves_token_rows_and_sends_projection_grads(self, monkeypatch):
        client = self._make_client()
        datum = types.Datum(model_input=types.ModelInput.from_ints([1, 2]), loss_fn_inputs={})
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[
                {
                    "projection": types.TensorData(
                        data=[1.0, 2.0, 3.0, 4.0],
                        dtype="float32",
                        shape=[2, 2],
                    )
                }
            ],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 0.0},
        )
        captured = {}

        class _ImmediateFuture:
            def __init__(self, value):
                self._value = value

            async def result_async(self, timeout=None):
                return self._value

            def result(self, timeout=None):
                return self._value

        async def fake_forward(data, pooling, output="embedding"):
            assert output == "projection"
            return _ImmediateFuture(forward_output)

        async def fake_backward(data, pooling, output="embedding"):
            assert output == "projection"
            captured["backward_data"] = data
            return _ImmediateFuture(backward_output)

        monkeypatch.setattr(client, "_forward_embedding_async", fake_forward)
        monkeypatch.setattr(client, "_forward_backward_embedding_async", fake_backward)

        def loss_fn(_data, projections):
            assert projections[0].shape == (2, 2)
            weights = torch.tensor([[1.0, -1.0], [2.0, -2.0]])
            return (projections[0] * weights).sum(), {}

        future = asyncio.run(client.forward_backward_custom_async([datum], loss_fn, output="projection"))
        future.result()

        grad_data = captured["backward_data"][0].loss_fn_inputs["projection_grads"]
        assert grad_data.data == [1.0, -1.0, 2.0, -2.0]
        assert grad_data.shape == [2, 2]

    @staticmethod
    def _holder_loop_client(client):
        holder_loop = asyncio.new_event_loop()
        holder_thread = Thread(target=holder_loop.run_forever, daemon=True)
        holder_thread.start()

        class Holder:
            def run_coroutine_threadsafe(self, coro):
                return AwaitableConcurrentFuture(asyncio.run_coroutine_threadsafe(coro, holder_loop))

        def stop():
            holder_loop.call_soon_threadsafe(holder_loop.stop)
            holder_thread.join(timeout=5)
            holder_loop.close()

        client.holder = Holder()
        client._build_embedding_requests = lambda data, _output: [(1, data)]
        return holder_loop, stop

    def test_forward_projection_is_forward_only_on_holder_loop(self, monkeypatch):
        client = self._make_client()
        holder_loop, stop = self._holder_loop_client(client)
        datum = types.Datum(model_input=types.ModelInput.from_ints([1, 2]), loss_fn_inputs={})
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[
                {
                    "projection": types.TensorData(
                        data=[1.0, 2.0, 3.0, 4.0],
                        dtype="float32",
                        shape=[2, 2],
                    )
                }
            ],
            metrics={},
        )
        captured = {}

        class Training:
            async def forward(self, *, request, extra_body, max_retries=None):
                assert max_retries == 0
                captured["request"] = request
                captured["extra_body"] = extra_body
                return forward_output

        class ClientContext:
            def __enter__(self):
                return SimpleNamespace(training=Training())

            def __exit__(self, exc_type, exc, tb):
                return False

        client.holder.aclient = lambda _pool_type: ClientContext()
        client._guaranteed_model_id = lambda: "model"

        async def fake_run_chunked_requests(requests, send_chunk, *, request_type):
            assert asyncio.get_running_loop() is holder_loop
            assert requests == [(1, [datum])]
            assert request_type == "Forward"
            result = await send_chunk(*requests[0])

            async def done():
                return result

            return done()

        monkeypatch.setattr(client, "_run_chunked_requests", fake_run_chunked_requests)

        try:
            result = client.forward_projection([datum]).result(timeout=5)
        finally:
            stop()

        assert result.loss_fn_outputs[0]["projection"].data == [1.0, 2.0, 3.0, 4.0]
        assert result.loss_fn_outputs[0]["projection"].shape == [2, 2]
        assert captured["request"].forward_input.data == [datum]
        assert captured["extra_body"]["forward_input"]["loss_fn_config"] == {
            "output": "projection",
            "pooling": "mean",
        }

    @pytest.mark.parametrize("async_caller", [False, True])
    def test_projection_custom_loss_returns_pending_backward_future(
        self,
        monkeypatch,
        async_caller,
    ):
        client = self._make_client()
        _holder_loop, stop = self._holder_loop_client(client)
        datum = types.Datum(model_input=types.ModelInput.from_ints([1, 2]), loss_fn_inputs={})
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[{"projection": types.TensorData(data=[0.0, 0.0], dtype="float32", shape=[2, 1])}],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy", loss_fn_outputs=[], metrics={}
        )
        backward_waiting = Event()
        release_backward = Event()

        class PendingBackwardFuture:
            async def result_async(self, timeout=None):
                backward_waiting.set()
                while not release_backward.is_set():
                    await asyncio.sleep(0.01)
                return backward_output

            def __await__(self):
                return self.result_async().__await__()

        async def fake_run_chunked_requests(_requests, _send_chunk, *, request_type):
            if request_type == "ForwardBackward":
                return PendingBackwardFuture()

            async def forward_done():
                return forward_output

            return forward_done()

        monkeypatch.setattr(client, "_run_chunked_requests", fake_run_chunked_requests)

        def invoke():
            if async_caller:
                return asyncio.run(
                    client.forward_backward_custom_async(
                        [datum],
                        lambda _data, values: (values[0].sum(), {}),
                        output="projection",
                    )
                )
            return client.forward_backward_custom(
                [datum],
                lambda _data, values: (values[0].sum(), {}),
                output="projection",
            )

        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                call = executor.submit(invoke)
                assert backward_waiting.wait(timeout=5)
                try:
                    result_future = call.result(timeout=1)
                except BaseException:
                    release_backward.set()
                    raise
                assert not release_backward.is_set()
                release_backward.set()
                assert result_future.result(timeout=5) is backward_output
        finally:
            release_backward.set()
            stop()

    def test_projection_custom_loss_sends_requests_on_holder_loop(self, monkeypatch):
        client = self._make_client()
        holder_loop, stop = self._holder_loop_client(client)
        datum = types.Datum(model_input=types.ModelInput.from_ints([1, 2]), loss_fn_inputs={})
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[{"projection": types.TensorData(data=[0.0, 0.0], dtype="float32", shape=[2, 1])}],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy", loss_fn_outputs=[], metrics={}
        )
        request_types = []

        async def fake_run_chunked_requests(requests, send_chunk, *, request_type):
            assert asyncio.get_running_loop() is holder_loop
            request_types.append(request_type)
            if request_type == "ForwardBackward":
                assert requests[0][1][0].loss_fn_inputs["projection_grads"].shape == [2, 1]
            value = forward_output if request_type == "Forward" else backward_output

            async def done():
                return value

            return done()

        monkeypatch.setattr(client, "_run_chunked_requests", fake_run_chunked_requests)

        async def run_on_caller_loop():
            future = await client.forward_backward_custom_async(
                [datum], lambda _data, values: (values[0].sum(), {}), output="projection"
            )
            return await future.result_async(timeout=5)

        try:
            assert asyncio.run(run_on_caller_loop()) is backward_output
        finally:
            stop()
        assert request_types == ["Forward", "ForwardBackward"]

    def test_embedding_output_pools_sequence_hidden_states(self, monkeypatch):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2]),
            loss_fn_inputs={},
        )
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[
                {
                    "embedding": types.TensorData(
                        data=[1.0, 2.0, 3.0, 4.0, 100.0, 200.0],
                        dtype="float32",
                        shape=[3, 2],
                    )
                }
            ],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 0.0},
        )
        captured = {}

        class _ImmediateFuture:
            def __init__(self, value):
                self._value = value

            async def result_async(self, timeout=None):
                return self._value

            def result(self, timeout=None):
                return self._value

        async def fake_forward(data, pooling, output="embedding"):
            return _ImmediateFuture(forward_output)

        async def fake_backward(data, pooling, output="embedding"):
            captured["backward_data"] = data
            return _ImmediateFuture(backward_output)

        monkeypatch.setattr(client, "_forward_embedding_async", fake_forward)
        monkeypatch.setattr(client, "_forward_backward_embedding_async", fake_backward)

        def loss_fn(data, embeddings):
            assert embeddings[0].tolist() == [3.0, 4.0]
            return (embeddings[0] * torch.tensor([5.0, -2.0])).sum(), {}

        future = asyncio.run(
            client.forward_backward_custom_async(
                [datum],
                loss_fn,
                output="embedding",
                pooling="last",
            )
        )
        future.result()

        grad_data = captured["backward_data"][0].loss_fn_inputs["embedding_grads"]
        assert grad_data.data == [5.0, -2.0]
        assert grad_data.shape == [2]

    def test_embedding_output_pools_shaped_sequence_hidden_states(self, monkeypatch):
        client = self._make_client()
        datum = types.Datum(
            model_input=types.ModelInput.from_ints([1, 2]),
            loss_fn_inputs={},
        )
        forward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="forward",
            loss_fn_outputs=[
                {
                    "embedding": types.TensorData(
                        data=[1.0, 2.0, 3.0, 4.0, 100.0, 200.0],
                        dtype="float32",
                        shape=[3, 2],
                    )
                }
            ],
            metrics={},
        )
        backward_output = types.ForwardBackwardOutput(
            loss_fn_output_type="cross_entropy",
            loss_fn_outputs=[],
            metrics={"loss:sum": 0.0},
        )
        captured = {}

        class _ImmediateFuture:
            def __init__(self, value):
                self._value = value

            async def result_async(self, timeout=None):
                return self._value

            def result(self, timeout=None):
                return self._value

        async def fake_forward(data, pooling, output="embedding"):
            return _ImmediateFuture(forward_output)

        async def fake_backward(data, pooling, output="embedding"):
            captured["backward_data"] = data
            return _ImmediateFuture(backward_output)

        monkeypatch.setattr(client, "_forward_embedding_async", fake_forward)
        monkeypatch.setattr(client, "_forward_backward_embedding_async", fake_backward)

        def loss_fn(data, embeddings):
            assert embeddings[0].tolist() == [3.0, 4.0]
            return (embeddings[0] * torch.tensor([7.0, -3.0])).sum(), {}

        future = asyncio.run(
            client.forward_backward_custom_async(
                [datum],
                loss_fn,
                output="embedding",
                pooling="last",
            )
        )
        future.result()

        grad_data = captured["backward_data"][0].loss_fn_inputs["embedding_grads"]
        assert grad_data.data == [7.0, -3.0]
        assert grad_data.shape == [2]


# ---------------------------------------------------------------------------
# FiretitanServiceClient.create_training_client — duplicate detection
# ---------------------------------------------------------------------------


class TestCreateTrainingClientDuplicate:
    def test_duplicate_config_raises(self):
        from fireworks.training.sdk.client import FiretitanServiceClient

        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        svc._default_user_metadata = None
        # _created_training_configs is keyed by _TrainingKey
        # (base_model, lora_rank, seed, train_mlp, train_attn, train_unembed,
        # lora_alpha, projection_head_dim, lora_init_method, optimizer_family, training_tier);
        # a namedtuple compares equal to the plain tuple with the same fields.
        svc._created_training_configs = {("model-a", 0, None, True, True, True, None, None, None, "adamw", "paid")}

        with pytest.raises(ValueError, match="already exists"):
            svc.create_training_client("model-a", lora_rank=0)

    @pytest.mark.filterwarnings("ignore::RuntimeWarning")
    @pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
    def test_different_lora_rank_ok(self):
        from fireworks.training.sdk.client import FiretitanServiceClient

        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        svc._default_user_metadata = None
        svc._created_training_configs = {("model-a", 0, None, True, True, True, None, None, None, "adamw", "paid")}
        svc._training_clients = []
        svc.holder = MagicMock()
        svc.holder.get_session_id.return_value = 1
        svc.holder.get_training_client_id.return_value = 1

        class FakeFuture:
            def result(self):
                return _CreateModelResponse(model_id="model-id")

        def run_coroutine_threadsafe(coro):
            coro.close()
            return FakeFuture()

        svc.holder.run_coroutine_threadsafe.side_effect = run_coroutine_threadsafe

        # Should not raise — different lora_rank is a different config
        try:
            svc.create_training_client("model-a", lora_rank=32)
        except ValueError:
            pytest.fail("Should not raise for different lora_rank")


class _ImmediateCreateModelFuture:
    def __init__(self, *args, **kwargs):
        pass

    async def result_async(self):
        return _CreateModelResponse(model_id="model-id")


@patch("fireworks.training.sdk.client._APIFuture", _ImmediateCreateModelFuture)
class TestCreateTrainingClientInitMethod:
    @staticmethod
    def _direct_service() -> tuple[FiretitanServiceClient, list[types.CreateModelRequest]]:
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._managed_config = None
        svc._default_user_metadata = None
        svc._created_training_configs = set()
        svc._training_clients = []
        svc.holder = MagicMock()
        svc.holder.get_session_id.return_value = "session-1"
        svc.holder.get_training_client_id.return_value = 1
        requests: list[types.CreateModelRequest] = []

        class _Models:
            async def create(self, *, request):
                requests.append(request)
                return "future"

        class _ClientContext:
            def __enter__(self):
                return SimpleNamespace(models=_Models())

            def __exit__(self, *exc):
                return False

        svc.holder.aclient.return_value = _ClientContext()
        svc.holder.run_coroutine_threadsafe.side_effect = lambda coro: SimpleNamespace(
            result=lambda: asyncio.run(coro)
        )
        return svc, requests

    @classmethod
    def _create_and_capture_request(cls, **kwargs) -> types.CreateModelRequest:
        svc, requests = cls._direct_service()
        svc.create_lora_training_client("model-a", **kwargs)
        return requests[-1]

    @pytest.mark.parametrize("async_call", [False, True])
    def test_dimuon_create_wire(self, async_call: bool) -> None:
        svc, requests = self._direct_service()
        kwargs = dict(rank=32, optimizer=types.DimuonOptimizerConfig())
        if async_call:
            asyncio.run(svc.create_lora_training_client_async("model-a", **kwargs))
        else:
            svc.create_lora_training_client("model-a", **kwargs)
        assert requests[-1].model_dump(exclude_none=True)["optimizer_config"] == {"type": "dimuon"}

    def test_optimizer_family_is_part_of_create_identity(self) -> None:
        svc, requests = self._direct_service()
        svc.create_lora_training_client("model-a", rank=32)
        assert "optimizer_config" not in requests[-1].model_dump(exclude_none=True)
        with pytest.raises(ValueError, match="already exists"):
            svc.create_lora_training_client("model-a", rank=32, optimizer=types.AdamOptimizerConfig())
        svc.create_lora_training_client("model-a", rank=32, optimizer=types.DimuonOptimizerConfig())
        assert len(requests) == 2

    @pytest.mark.parametrize(
        "kwargs",
        [
            dict(rank=0),
            dict(train_attn=False),
            dict(train_mlp=False),
            dict(train_unembed=False),
            dict(projection_head_dim=8),
        ],
    )
    def test_dimuon_invalid_topology_rejected_before_dispatch(self, kwargs: dict) -> None:
        svc, requests = self._direct_service()
        with pytest.raises(ValueError, match="DiMuon requires"):
            svc.create_lora_training_client("model-a", optimizer=types.DimuonOptimizerConfig(), **kwargs)
        assert not requests

    def test_lora_init_method_is_sent_on_create_model(self):
        request = self._create_and_capture_request(rank=16, init_method="nora")

        assert request.lora_config.init_method == "nora"
        assert request.model_dump(exclude_unset=True)["lora_config"]["init_method"] == "nora"

    def test_lora_init_method_defaults_to_backend_choice(self):
        request = self._create_and_capture_request(rank=16)

        assert request.lora_config.init_method is None

    def test_lora_init_method_ignored_for_full_param(self):
        request = self._create_and_capture_request(rank=0, init_method="nora")

        assert request.lora_config.init_method is None

    def test_default_and_explicit_kaiming_are_the_same_config(self):
        svc, _requests = self._direct_service()
        svc.create_lora_training_client("model-a", rank=16)
        with pytest.raises(ValueError, match="already exists"):
            svc.create_lora_training_client("model-a", rank=16, init_method="kaiming")
        svc.create_lora_training_client("model-a", rank=16, init_method="nora")


# ---------------------------------------------------------------------------
# FiretitanTrainingClient.load_adapter
# ---------------------------------------------------------------------------


class TestLoadAdapter:
    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client._saved_sampler_names = set()
        client._saved_state_names = set()
        client.session_id = "test1234"
        client.holder = MagicMock()
        return client

    def test_empty_path_raises_valueerror(self):
        client = self._make_client()
        with pytest.raises(ValueError, match="adapter_path must be a Fireworks PEFT model resource"):
            client.load_adapter("")

    def test_whitespace_only_path_raises_valueerror(self):
        client = self._make_client()
        with pytest.raises(ValueError, match="adapter_path must be a Fireworks PEFT model resource"):
            client.load_adapter("   ")

    def test_gcs_path_raises_valueerror(self):
        client = self._make_client()
        with pytest.raises(ValueError, match="adapter_path must be a Fireworks PEFT model resource"):
            client.load_adapter("gs://bucket/adapter-dir")

    def test_non_empty_path_schedules_coroutine(self):
        """Valid path should dispatch to holder.run_coroutine_threadsafe with an
        async coroutine that will POST to /api/v1/load_adapter when awaited.

        We don't actually run the coroutine (would require a full async stack);
        we just verify the dispatch happened and the coroutine was constructed.
        """
        client = self._make_client()
        with (
            patch.object(client, "_get_request_id", return_value=42),
            patch.object(client, "_submit_operation") as submit,
        ):
            client.load_adapter("accounts/test-account/models/adapter")

        submit.assert_called_once()
        coro_arg = submit.call_args.args[0]
        assert hasattr(coro_arg, "__await__")
        coro_arg.close()


# ---------------------------------------------------------------------------
# cos_similarity_matrix single-chunk guard
# ---------------------------------------------------------------------------


class TestCheckCosSimilarityMatrixSingleChunk:
    """``output='cos_similarity_matrix'`` is fundamentally a single-HTTP-request
    operation: the trainer builds ``S = Z @ Z.T`` over the request-local batch,
    so any SDK-level chunking would silently drop every cross-chunk similarity
    pair. The guard surfaces that as a loud, actionable error instead.

    These tests pin the contract of the stateless helper so it can be reasoned
    about in isolation from a real ``FiretitanTrainingClient``.
    """

    def test_single_chunk_is_allowed(self):
        # one chunk = one HTTP request = trainer sees the entire batch → safe
        _check_cos_similarity_matrix_single_chunk(
            [["d0", "d1", "d2"]],
            output="cos_similarity_matrix",
        )

    def test_empty_chunks_list_is_allowed(self):
        # degenerate case (no data at all) — len > 1 is the only failure mode
        _check_cos_similarity_matrix_single_chunk([], output="cos_similarity_matrix")

    def test_two_chunks_raises_with_remediation_hint(self):
        chunks = [["d0", "d1"], ["d2", "d3", "d4"]]
        with pytest.raises(ValueError) as exc_info:
            _check_cos_similarity_matrix_single_chunk(
                chunks,
                output="cos_similarity_matrix",
            )
        msg = str(exc_info.value)
        # mentions the offending mode and the actual split sizes
        assert "cos_similarity_matrix" in msg
        assert "[2, 3]" in msg
        assert "2 chunks" in msg or "split into 2" in msg
        # points users at the two viable alternatives
        assert "contrastive_loss" in msg
        assert "embedding" in msg
        # cites the cap constants so the user knows what 'too big' means
        assert "MAX_CHUNK_LEN=1024" in msg
        assert "MAX_CHUNK_BYTES_COUNT=5_000_000" in msg

    def test_many_chunks_reports_total_size_correctly(self):
        chunks = [list(range(1024))] * 5 + [list(range(7))]
        with pytest.raises(ValueError) as exc_info:
            _check_cos_similarity_matrix_single_chunk(
                chunks,
                output="cos_similarity_matrix",
            )
        # sum of chunk sizes is reported as the offending len(data)
        assert "len(data)=5127" in str(exc_info.value)


# ---------------------------------------------------------------------------
# _build_embedding_requests dispatch
# ---------------------------------------------------------------------------


class TestBuildEmbeddingRequestsDispatch:
    """``_build_embedding_requests`` is the single SDK chokepoint that decides
    between the chunked path (``embedding``) and the forced single-request path
    (``cos_similarity_matrix``). Test the dispatch is correct for both, without
    needing a real trainer connection.
    """

    def _make_client(self):
        client = FiretitanTrainingClient.__new__(FiretitanTrainingClient)
        CoreTrainingClient.__init__(client, SimpleNamespace(_client_config=None), 0, "model-test")
        client.session_id = "test1234"
        client.holder = MagicMock()
        return client

    def test_embedding_mode_goes_through_chunked_path(self):
        client = self._make_client()
        # mark the two delegates so we can tell which path was taken
        client._chunked_requests = MagicMock(return_value=[(1, ["d0"]), (2, ["d1"])])
        client._chunked_requests_generator = MagicMock(
            side_effect=AssertionError("embedding mode must NOT call _chunked_requests_generator directly")
        )
        client._get_request_id = MagicMock(return_value=99)

        out = client._build_embedding_requests(["d0", "d1"], "embedding")

        assert out == [(1, ["d0"]), (2, ["d1"])]
        client._chunked_requests.assert_called_once_with(["d0", "d1"])
        client._get_request_id.assert_not_called()

    def test_cos_similarity_matrix_mode_forces_single_request(self):
        client = self._make_client()
        # natural chunking would still produce 1 chunk for small data
        client._chunked_requests_generator = MagicMock(return_value=iter([["d0", "d1"]]))
        client._chunked_requests = MagicMock(
            side_effect=AssertionError("cos_similarity_matrix mode must NOT call _chunked_requests")
        )
        client._get_request_id = MagicMock(return_value=77)

        out = client._build_embedding_requests(["d0", "d1"], "cos_similarity_matrix")

        # exactly one request, carrying the full data (not the chunker's split)
        assert out == [(77, ["d0", "d1"])]
        client._get_request_id.assert_called_once()

    def test_cos_similarity_matrix_mode_raises_when_would_chunk(self):
        client = self._make_client()
        # simulate natural chunking that would split data into 2 chunks
        client._chunked_requests_generator = MagicMock(return_value=iter([["d0", "d1"], ["d2"]]))
        client._get_request_id = MagicMock()

        with pytest.raises(ValueError, match="cos_similarity_matrix"):
            client._build_embedding_requests(
                ["d0", "d1", "d2"],
                "cos_similarity_matrix",
            )
        # never reached request-id allocation
        client._get_request_id.assert_not_called()


# ---------------------------------------------------------------------------
# Serverless identity surfacing: session on the service, run on the client
# ---------------------------------------------------------------------------


class TestServerlessSessionId:
    def test_ts_prefixed_is_serverless(self):
        assert _is_serverless_session_id("ts-0123456789abcdef")

    def test_non_ts_is_not_serverless(self):
        # The legacy tinker short id and the run id are not CP session ids.
        assert not _is_serverless_session_id("0400ab94")
        assert not _is_serverless_session_id("run-deadbeef:train:0")

    def test_none_and_empty_are_not_serverless(self):
        assert not _is_serverless_session_id(None)
        assert not _is_serverless_session_id("")


class TestRunIdFromModelId:
    def test_parses_run_scoped_model_id(self):
        assert _run_id_from_model_id("run-ceb524:train:0") == "run-ceb524"
        assert _run_id_from_model_id("run-abc:train:5") == "run-abc"

    def test_none_for_non_run_scoped(self):
        assert _run_id_from_model_id("base-xyz") is None  # base-only reference
        assert _run_id_from_model_id("ts-abc") is None
        assert _run_id_from_model_id("model-without-suffix") is None

    def test_none_for_non_str(self):
        assert _run_id_from_model_id(None) is None


def _service(account_id: str | None = "test-account", session_id: str = "ts-abc123"):
    # Bypass __init__: exercise the serverless identity surface. We pre-cache the
    # resolved account so the name builders don't do a real whoami in the test;
    # account resolution itself is covered separately.
    svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
    svc.holder = SimpleNamespace(get_session_id=lambda: session_id)
    svc._cp_account_id = account_id
    return svc


class TestServiceTrainingSession:
    """The session is owned by the service (one session : many runs)."""

    def test_session_id_and_name(self):
        svc = _service()
        assert svc.training_session_id == "ts-abc123"
        assert svc.training_session_name == "accounts/test-account/trainingSessions/ts-abc123"

    def test_none_for_non_serverless_session(self):
        svc = _service(session_id="0400ab94")
        assert svc.training_session_id is None
        assert svc.training_session_name is None


class _RecordingFireworksClient:
    instances: list["_RecordingFireworksClient"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.deleted: list[str] = []
        self.closed = False
        _RecordingFireworksClient.instances.append(self)

    @property
    def account_id(self) -> str:
        return "resolved-account"

    def delete_training_session(self, name: str) -> None:
        self.deleted.append(name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


class TestDeleteTrainingSession:
    @pytest.fixture(autouse=True)
    def _recording_client(self):
        _RecordingFireworksClient.instances = []
        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", _RecordingFireworksClient):
            yield

    def test_deletes_owned_session_and_closes_client(self):
        svc = _service()
        svc._fireworks_api_key = "fw_x"
        svc._managed_additional_headers = {"x-test": "1"}

        svc.delete_training_session()

        (fw_client,) = _RecordingFireworksClient.instances
        assert fw_client.deleted == ["accounts/test-account/trainingSessions/ts-abc123"]
        assert fw_client.kwargs["additional_headers"] == {"x-test": "1"}
        assert fw_client.closed

    def test_retries_account_lookup_after_cached_failure(self):
        svc = _service(account_id=None)
        svc._fireworks_api_key = "fw_x"

        svc.delete_training_session()

        (fw_client,) = _RecordingFireworksClient.instances
        assert fw_client.deleted == ["accounts/resolved-account/trainingSessions/ts-abc123"]

    def test_noop_for_non_serverless_session(self):
        svc = _service(session_id="0400ab94")
        svc._fireworks_api_key = "fw_x"

        svc.delete_training_session()

        assert _RecordingFireworksClient.instances == []

    def test_raises_without_api_key(self):
        svc = _service()
        svc._fireworks_api_key = None

        with pytest.raises(RuntimeError, match="no API key"):
            svc.delete_training_session()


class TestServerlessRunName:
    """The run is owned by each training client; the service builds its name."""

    def test_builds_full_run_resource_name(self):
        svc = _service()
        assert svc._serverless_run_name("run-ceb524:train:0") == "accounts/test-account/trainingRuns/run-ceb524"

    def test_none_for_base_only_model(self):
        svc = _service()
        assert svc._serverless_run_name("base-xyz") is None


class TestAccountResolutionBestEffort:
    """The ids are the durable handles; names degrade to None when the account
    can't be resolved — they never fail the caller."""

    def test_no_api_key_degrades_to_none(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._fireworks_api_key = None  # nothing to resolve the account with
        assert svc._resolved_account_id() is None
        assert svc.training_session_id == "ts-abc123"  # id still surfaced
        assert svc.training_session_name is None  # name degrades, no crash
        assert svc._serverless_run_name("run-x:train:0") is None

    def test_failed_account_lookup_is_retried(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        calls = []

        class _Flaky:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            @property
            def account_id(self):
                if len(calls) == 1:
                    raise RuntimeError("transient")
                return "resolved-account"

        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", _Flaky):
            assert svc._resolved_account_id() is None
            assert svc._resolved_account_id() == "resolved-account"
            assert svc._resolved_account_id() == "resolved-account"
        assert len(calls) == 2

    def test_account_cached(self):
        svc = _service()  # pre-cached account
        assert svc._resolved_account_id() == "test-account"
        assert svc._resolved_account_id() == "test-account"

    def test_base_sampling_resolves_account_with_routing_headers(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        svc._fireworks_api_key = "fw_x"
        svc._managed_additional_headers = {"X-Fireworks-Dev-Environment": "dev-test"}

        class RoutedFireworksClient:
            def __init__(self, **kwargs):
                if kwargs.get("additional_headers") != svc._managed_additional_headers:
                    raise PermissionError("Account lookup reached the wrong environment")

            account_id = "test-account"

        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", RoutedFireworksClient):
            assert svc._serverless_base_sampling_model_name() == "accounts/test-account/trainingSessions/ts-abc123"

    def test_no_in_progress_none_published(self):
        # Regression: the cache must never hold a transient None *during*
        # resolution. A concurrent reader must see "unset" (and resolve too) or
        # the final value — never a premature None baked into a mid-flight client.
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        seen = {}

        class _FakeFireworksClient:
            def __init__(self, **kwargs):
                pass

            @property
            def account_id(self):
                # at the moment of the whoami the cache must still be unset
                seen["mid"] = getattr(svc, "_cp_account_id", "unset")
                return "test-account"

        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", _FakeFireworksClient):
            assert svc._resolved_account_id() == "test-account"
        assert seen["mid"] == "unset"  # no premature None observed mid-resolution


class TestLogTrainingMetricsAccount:
    """The first report must resolve the account. The missing-cache sentinel is not an id."""

    def test_unset_cache_resolves_before_writing(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        posted: list[tuple[str, list]] = []

        class _Recording:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def _resolve_account_id(self, *, max_wait_time=None):
                assert max_wait_time == 0
                return "acct-1"

            def log_rlor_trainer_job_metrics(self, name, records):
                posted.append((name, records))

        with (
            patch("fireworks.training.sdk.fireworks_client.FireworksClient", _Recording),
            patch.object(FiretitanServiceClient, "trainer_job_id", new_callable=PropertyMock, return_value="job-1"),
        ):
            svc.log_training_metrics({"step": 2, "train/loss": 0.5})

        assert posted == [
            (
                "accounts/acct-1/rlorTrainerJobs/job-1",
                [{"step": 2, "metrics": {"train/loss": 0.5}}],
            )
        ]
        assert svc._cp_account_id == "acct-1"

    def test_cached_account_is_reused(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        svc._cp_account_id = "cached-acct"
        posted: list[str] = []

        class _Recording:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def _resolve_account_id(self, *, max_wait_time=None):
                raise AssertionError("cached account should not be looked up again")

            def log_rlor_trainer_job_metrics(self, name, records):
                posted.append(name)

        with (
            patch("fireworks.training.sdk.fireworks_client.FireworksClient", _Recording),
            patch.object(FiretitanServiceClient, "trainer_job_id", new_callable=PropertyMock, return_value="job-1"),
        ):
            svc.log_training_metrics({"step": 1, "train/loss": 0.25})

        assert posted == ["accounts/cached-acct/rlorTrainerJobs/job-1"]

    def test_serverless_session_does_not_post(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        svc.holder = SimpleNamespace(get_session_id=lambda: "ts-abc123")
        posted: list[str] = []

        class _Recording:
            def __init__(self, **kwargs):
                posted.append("constructed")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def log_rlor_trainer_job_metrics(self, name, records):
                posted.append(name)

        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", _Recording):
            svc.log_training_metrics({"step": 1, "train/loss": 0.25})

        assert posted == []

    def test_managed_parent_does_not_post(self):
        svc = FiretitanServiceClient.__new__(FiretitanServiceClient)
        svc._fireworks_api_key = "fw_x"
        svc._managed_config = SimpleNamespace(managed_by="managed-sft-job")
        posted: list[str] = []

        class _Recording:
            def __init__(self, **kwargs):
                posted.append("constructed")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def log_rlor_trainer_job_metrics(self, name, records):
                posted.append(name)

        with patch("fireworks.training.sdk.fireworks_client.FireworksClient", _Recording):
            svc.log_training_metrics({"step": 1, "train/loss": 0.25})

        assert posted == []
