"""TrainingClient for Tinker API."""

from __future__ import annotations

import math
import time
import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Any, Dict, List, Tuple, Literal, TypeVar, Callable, Awaitable, Generator
from functools import wraps
from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections.abc import Coroutine
from concurrent.futures import Future

from fireworks.training.sdk import types
from fireworks.training.sdk._wire import codec as wire_codec, transport as wire, training_v2_pb2 as wire_pb
from fireworks.training.sdk._core._types import NOT_GIVEN, NotGiven
from fireworks.training.sdk._wire.negotiation import Wire, WireState, model_wire_state
from fireworks.training.sdk._core.lib.sync_only import sync_only
from fireworks.training.sdk._core.lib.telemetry import Telemetry, capture_exceptions
from fireworks.training.sdk._core.lib.retry_handler import RetryConfig
from fireworks.training.sdk._core.lib.api_future_impl import _APIFuture, _CombinedAPIFuture
from fireworks.training.sdk._core.lib.queue_state_logger import QueueStateLogger
from fireworks.training.sdk._core.lib.telemetry_provider import TelemetryProvider
from fireworks.training.sdk._core.lib.chunked_fwdbwd_helpers import combine_fwd_bwd_output_results
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import APIFuture, AwaitableConcurrentFuture
from fireworks.training.sdk._core.lib.public_interfaces.custom_loss import (
    LossHandle,
    run_loss_handle,
    check_loss_inputs,
)
from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import (
    SamplingClient,
    _load_tokenizer_from_model_info,
)

try:
    import torch
except ImportError:
    torch = None


if TYPE_CHECKING:
    from google.protobuf.message import Message
    from transformers.tokenization_utils import PreTrainedTokenizer

    from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder

# pyright: reportPrivateImportUsage=false

logger = logging.getLogger(__name__)
T = TypeVar("T")


# FwdBwdChunkSize
MAX_CHUNK_LEN = 1024
MAX_CHUNK_BYTES_COUNT = 5000000
MODEL_ID_NOT_SET_ERROR = "model_id must be set before calling forward. Try initializing the TrainingClient with a model_id by either calling create_lora_training_client on the ServiceClient, or initiliazing the TrainingClient with an existing model_id."

# Type alias for custom loss functions.
# Args: (data: List[Datum], model_outputs: List[Any]) -> (loss: Any, metrics: Dict[str, float])
CustomLossFnV1 = Callable[[List[types.Datum], List[Any]], Tuple[Any, Dict[str, float]]]

_SUPPORTED_CUSTOM_BACKEND_LOSS_FNS = frozenset({"cross_entropy"})
_CUSTOM_BACKEND_LOSS_FN_BY_INPUT_TYPE: dict[Literal["logprobs"], types.LossFnType] = {
    "logprobs": "cross_entropy",
}


def _mask_ignored_linear_weights(linear_weights: torch.Tensor, target_tokens: types.TensorData) -> Any:
    """Zero linear surrogate weights at ignored (negative) target positions."""
    arr = linear_weights.numpy().copy()
    targets = target_tokens.to_numpy().reshape(-1)
    if targets.shape == arr.shape:
        arr[targets < 0] = 0.0
    return arr


def _mask_ignored_grad(grad: torch.Tensor, datum: types.Datum) -> torch.Tensor:
    """Zero a logprob gradient at ignored (negative) targets, as the trainer does."""
    target_tokens = datum.loss_fn_inputs.get("target_tokens")
    if target_tokens is None:
        return grad
    targets = target_tokens.to_numpy().reshape(-1)
    if targets.size != grad.numel():
        return grad
    ignored = torch.as_tensor(targets < 0, device=grad.device)
    return grad.masked_fill(ignored.reshape(grad.shape), 0.0)


def _backward_custom_loss(
    loss_fn: CustomLossFnV1 | LossHandle,
    data: list[types.Datum],
    logprobs: list[torch.Tensor],
) -> Callable[[types.ForwardBackwardOutput], types.ForwardBackwardOutput]:
    """Populate logprob gradients and retain only scalar metrics while the trainer runs."""
    # torch is optional at import time (torch = None without PyTorch); enter the
    # grad mode here rather than decorating the function at module import.
    with torch.enable_grad():
        if isinstance(loss_fn, LossHandle):
            loss, metrics = run_loss_handle(loss_fn, data, logprobs)
            loss_sum = loss.detach().item()
            grads = (
                torch.autograd.grad(loss, logprobs, allow_unused=True)
                if loss.requires_grad
                else (None,) * len(logprobs)
            )
            # Match the trainer: zero ignored targets, then reject non-finite values
            # before any backward is submitted.
            grads = [
                None if grad is None else _mask_ignored_grad(grad.detach(), datum)
                for datum, grad in zip(data, grads, strict=True)
            ]
            if not math.isfinite(loss_sum):
                raise ValueError("Custom loss returned a non-finite loss")
            if any(not math.isfinite(value) for value in metrics.values()):
                raise ValueError("Custom loss returned a non-finite metric")
            if any(grad is not None and not bool(torch.isfinite(grad).all().item()) for grad in grads):
                raise ValueError("Custom loss produced non-finite gradients")
            for logprob, grad in zip(logprobs, grads, strict=True):
                logprob.grad = torch.zeros_like(logprob) if grad is None else grad
        else:
            loss, metrics = loss_fn(data, logprobs)
            loss_sum = None
            loss.backward()

    def add_metrics(result: types.ForwardBackwardOutput) -> types.ForwardBackwardOutput:
        if loss_sum is not None:
            if "loss:sum" in result.metrics:
                result.metrics.setdefault("surrogate_loss:sum", result.metrics["loss:sum"])
            result.metrics["loss:sum"] = loss_sum
        result.metrics.update(metrics)
        return result

    return add_metrics


def _admit_call(method: Callable[..., T]) -> Callable[..., T]:
    @wraps(method)
    def admitted(self: TrainingClient, *args: Any, **kwargs: Any) -> T:
        if self._operation_context.get():
            return method(self, *args, **kwargs)
        marker = self._register_operation()
        marker.set_running_or_notify_cancel()
        token = self._operation_context.set(True)
        try:
            return method(self, *args, **kwargs)
        finally:
            self._operation_context.reset(token)
            marker.set_result(None)

    return admitted


def _resolve_optim_params(
    optim_params: types.OptimParams | None, adam_params: types.OptimParams | None
) -> types.OptimParams:
    if optim_params is not None and adam_params is not None:
        raise ValueError("Pass optim_params or legacy adam_params, not both")
    params = optim_params if optim_params is not None else adam_params
    if not isinstance(params, (types.AdamParams, types.DimuonParams)):
        raise TypeError("optim_step requires AdamParams or DimuonParams")
    return params


class TrainingClient(TelemetryProvider):
    """Client for training ML models with forward/backward passes and optimization.

    The TrainingClient corresponds to a fine-tuned model that you can train and sample from.
    You typically get one by calling `service_client.create_lora_training_client()`.
    Key methods:
    - forward_backward() - compute gradients for training
    - optim_step() - update model parameters with Adam optimizer
    - save_weights_for_sampler() - export trained model for inference

    Args:
    - `holder`: Internal client managing HTTP connections and async operations
    - `model_id`: Unique identifier for the model to train. Required for training operations.

    Example:
    ```python
    training_client = service_client.create_lora_training_client(base_model="Qwen/Qwen3-8B")
    fwdbwd_future = training_client.forward_backward(training_data, "cross_entropy")
    optim_future = training_client.optim_step(types.AdamParams(learning_rate=1e-4))
    fwdbwd_result = fwdbwd_future.result()  # Wait for gradients
    optim_result = optim_future.result()  # Wait for parameter update
    snapshot = training_client.save_weights_for_sampler("my-model").result()
    sampling_client = training_client.create_sampling_client(snapshot.path)
    ```
    """

    def __init__(self, holder: InternalClientHolder, model_seq_id: int, model_id: types.ModelID):
        self.holder = holder
        self.model_id = model_id

        self._training_client_id: int = model_seq_id

        self._request_id_lock: threading.RLock = threading.RLock()
        self._request_id_counter: int = 0
        self._unloading = False
        self._operation_context: ContextVar[bool] = ContextVar("training_operation", default=False)
        self._pending_operations: set[Future[None]] = set()

        self._sequence_error: BaseException | None = None
        self._turn_counter: int = 0
        # Maps turn id → list of events to wake when _turn_counter reaches that id.
        self._turn_waiters: dict[int, list[asyncio.Event]] = {}

        self._queue_state_logger = QueueStateLogger(str(model_id), "Training")

    # Reserves a request id for a request. Requests are to be executed in the order of request ids.
    def _get_request_id(self) -> int:
        with self._request_id_lock:
            if self._unloading and not self._operation_context.get():
                raise RuntimeError("Model unloading has already started")
            request_id = self._request_id_counter
            self._raise_if_sequence_failed()
            self._request_id_counter += 1
            return request_id

    def _register_operation(self) -> Future[None]:
        marker: Future[None] = Future()
        with self._request_id_lock:
            if self._unloading and not self._operation_context.get():
                raise RuntimeError("Model unloading has already started")
            self._raise_if_sequence_failed()
            self._pending_operations.add(marker)

        def finished(_: Future[None]) -> None:
            with self._request_id_lock:
                self._pending_operations.discard(marker)

        marker.add_done_callback(finished)
        return marker

    def _submit_operation(self, coro: Coroutine[Any, Any, T]) -> AwaitableConcurrentFuture[T]:
        try:
            marker = self._register_operation()
        except BaseException:
            coro.close()
            raise

        async def run() -> T:
            if not marker.set_running_or_notify_cancel():
                raise asyncio.CancelledError
            token = self._operation_context.set(True)
            try:
                return await coro
            finally:
                self._operation_context.reset(token)
                marker.set_result(None)

        wrapped = run()
        try:
            future = self.holder.run_coroutine_threadsafe(wrapped)
        except BaseException:
            wrapped.close()
            coro.close()
            marker.cancel()
            raise

        # Accepted operations own sequence turns. Cancelling a result must not
        # cancel their submission and strand every later turn.
        result: Future[T] = Future()
        result.set_running_or_notify_cancel()

        def completed(source: Future[T]) -> None:
            if source.cancelled():
                if marker.cancel():
                    coro.close()
                result.set_exception(asyncio.CancelledError())
            elif (error := source.exception()) is not None:
                result.set_exception(error)
            else:
                result.set_result(source.result())

        future.future().add_done_callback(completed)
        return AwaitableConcurrentFuture(result)

    def _raise_if_sequence_failed(self) -> None:
        if self._sequence_error is not None:
            raise RuntimeError(
                "Training request sequence failed; unload this model and reconnect"
            ) from self._sequence_error

    def _fail_sequence(self, error: BaseException) -> None:
        # Called on the holder loop. Wake every queued turn without guessing
        # which chunks the server accepted or replaying any training work.
        with self._request_id_lock:
            if self._sequence_error is None:
                self._sequence_error = error
        for waiters in self._turn_waiters.values():
            for event in waiters:
                event.set()
        self._turn_waiters.clear()

    # Waits for the turn to be executed.
    # Counter advances when the context exits (after yield).
    #
    # With a single turn (max_turn not provided, min == max), this is the
    # classic sequential turn: wait until _turn_counter == min_turn.
    #
    # With a range (min_turn < max_turn), multiple callers sharing the
    # same [min, max] can proceed as soon as _turn_counter >= min_turn.
    # Each caller increments the counter on exit, so the counter
    # advances past max_turn before any subsequent caller can proceed.
    # This is used for fwdbwd chunks: all chunks in one forward_backward()
    # call share the same range and fire concurrently once the range is
    # reached.  To gate this off, just don't pass max_turn and chunks
    # will take turns sequentially.
    @asynccontextmanager
    async def _take_turn(self, min_turn: int, max_turn: int | None = None):
        if max_turn is None:
            max_turn = min_turn

        assert min_turn <= max_turn

        self._raise_if_sequence_failed()
        # Wait until _turn_counter reaches at least min_turn
        if self._turn_counter < min_turn:
            event = asyncio.Event()
            self._turn_waiters.setdefault(min_turn, []).append(event)
            await event.wait()

        self._raise_if_sequence_failed()
        assert self._turn_counter >= min_turn
        assert self._turn_counter <= max_turn, f"Turn counter {self._turn_counter} overshot max {max_turn}"

        try:
            yield
        finally:
            self._turn_counter += 1
            for event in self._turn_waiters.pop(self._turn_counter, []):
                event.set()

    def _guaranteed_model_id(self) -> types.ModelID:
        assert self.model_id is not None, MODEL_ID_NOT_SET_ERROR
        return self.model_id

    @property
    def wire(self) -> Wire | None:
        """Training API version this model's trainer speaks; None before the first call."""
        return self._trainer_wire().wire

    def _trainer_wire(self) -> WireState:
        state = self.__dict__.get("_wire_state")
        if state is None:
            # Factories hand each model its negotiated state. A client built
            # directly shares a dedicated holder's state, or else starts on v1
            # and moves to v2 when the trainer answers 426.
            state = self._wire_state = model_wire_state(getattr(self, "holder", None))
        return state

    async def _submit_on_wire(
        self,
        v1: Callable[[], Awaitable[Any]],
        operation: str,
        encode: Callable[[], Message],
        *,
        max_retries: int | NotGiven = NOT_GIVEN,
    ) -> Any:
        """Submit a model operation on the negotiated wire; v2 sends the model ID as a header."""

        async def v2() -> wire.V2Future:
            request = encode()
            model_id = self._guaranteed_model_id()
            with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                return await wire.submit(client, operation, request, model_id=model_id, max_retries=max_retries)

        return await self._trainer_wire().call(v1, v2)

    def _estimate_bytes_count(self, datum: types.Datum) -> int:
        return self.holder.estimate_bytes_count_in_model_input(datum.model_input) + sum(
            len(value.data) * 10 for _, value in datum.loss_fn_inputs.items()
        )

    def _chunked_requests_generator(self, data: List[types.Datum]) -> Generator[List[types.Datum], None, None]:
        current_chunk: List[types.Datum] = []
        current_chunk_bytes_count = 0

        for datum in data:
            estimated_bytes_count = self._estimate_bytes_count(datum)
            if (
                len(current_chunk) > 0 and current_chunk_bytes_count + estimated_bytes_count > MAX_CHUNK_BYTES_COUNT
            ) or (len(current_chunk) == MAX_CHUNK_LEN):
                yield current_chunk
                current_chunk = []
                current_chunk_bytes_count = 0

            current_chunk.append(datum)
            current_chunk_bytes_count += estimated_bytes_count

        if len(current_chunk) > 0:
            yield current_chunk

    @_admit_call
    def _chunked_requests(self, data: List[types.Datum]) -> List[tuple[int, List[types.Datum]]]:
        chunks = list(self._chunked_requests_generator(data))
        with self._request_id_lock:
            return [(self._get_request_id(), chunk) for chunk in chunks]

    @_admit_call
    def forward(
        self,
        data: List[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: Dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Compute forward pass without gradients.

        Args:
        - `data`: List of training data samples
        - `loss_fn`: Loss function type (e.g., "cross_entropy")
        - `loss_fn_config`: Optional configuration for the loss function

        Returns:
        - `APIFuture` containing the forward pass outputs and loss

        Example:
        ```python
        data = [
            types.Datum(
                model_input=types.ModelInput.from_ints(tokenizer.encode("Hello")),
                loss_fn_inputs={"target_tokens": types.ModelInput.from_ints(tokenizer.encode("world"))},
            )
        ]
        future = training_client.forward(data, "cross_entropy")
        result = await future
        print(f"Loss: {result.loss}")
        ```
        """
        wire_codec.check_rollout_wire_support(
            data,
            wire=self.wire,
            supports_rollout_tokens_references=getattr(self, "supports_rollout_tokens_references", False),
        )
        if self.wire == "v2":
            wire_codec.check_training_data(data)
        requests = self._chunked_requests(data)

        @capture_exceptions(fatal=True)
        async def _forward_async():
            start_time = time.time()

            async def _send_request(request_id: int, data: List[types.Datum]):
                async def v1():
                    request = types.ForwardRequest(
                        forward_input=types.ForwardBackwardInput(data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config),
                        model_id=self._guaranteed_model_id(),
                        seq_id=request_id + 1,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.training.forward(
                            request=request,
                            max_retries=0,
                        )

                return await self._submit_on_wire(
                    v1,
                    "forward",
                    lambda: wire_codec.encode_training_request(
                        seq_id=request_id + 1, data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config
                    ),
                    max_retries=0,
                )

            try:
                futures = []
                for request_id, data in requests:
                    async with self._take_turn(request_id):
                        untyped_future = await self.holder.execute_with_retries(_send_request, request_id, data)
                    api_future = _APIFuture(
                        types.ForwardBackwardOutput,
                        self.holder,
                        untyped_future,
                        request_start_time=start_time,
                        request_type="Forward",
                        queue_state_observer=self._queue_state_logger,
                    )
                    futures.append(api_future)
            except BaseException as error:
                if requests:
                    self._fail_sequence(error)
                raise
            return await _CombinedAPIFuture(futures, combine_fwd_bwd_output_results, self.holder)

        return self._submit_operation(_forward_async())

    async def forward_async(
        self,
        data: List[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: Dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Async version of forward."""
        return self.forward(data, loss_fn, loss_fn_config)

    def forward_backward(
        self,
        data: List[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: Dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Compute forward pass and backward pass to calculate gradients.

        Args:
        - `data`: List of training data samples
        - `loss_fn`: Loss function type (e.g., "cross_entropy")
        - `loss_fn_config`: Optional configuration for the loss function

        Returns:
        - `APIFuture` containing the forward/backward outputs, loss, and gradients

        Example:
        ```python
        data = [
            types.Datum(
                model_input=types.ModelInput.from_ints(tokenizer.encode("Hello")),
                loss_fn_inputs={"target_tokens": types.ModelInput.from_ints(tokenizer.encode("world"))},
            )
        ]

        # Compute gradients
        fwdbwd_future = training_client.forward_backward(data, "cross_entropy")

        # Update parameters
        optim_future = training_client.optim_step(types.AdamParams(learning_rate=1e-4))

        fwdbwd_result = await fwdbwd_future
        print(f"Loss: {fwdbwd_result.loss}")
        ```
        """
        return self._run_fwd_bwd(data, loss_fn, loss_fn_config)

    @_admit_call
    def _run_fwd_bwd(
        self,
        data: List[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: Dict[str, float | str | bool] | None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Submit ordered forward/backward chunks, optionally in parallel."""
        wire_codec.check_rollout_wire_support(
            data,
            wire=self.wire,
            supports_rollout_tokens_references=getattr(self, "supports_rollout_tokens_references", False),
        )
        if self.wire == "v2":
            wire_codec.check_training_data(data)
        requests = self._chunked_requests(data)
        if not requests:
            raise ValueError("No data provided")

        parallel = self.holder._client_config.parallel_fwdbwd_chunks
        # When parallel, all chunks share [min, max] range and fire concurrently.
        # When serial, each chunk takes its own turn sequentially.
        min_rid = requests[0][0]
        max_rid = requests[-1][0] if parallel else None
        request_type = "ForwardBackward"

        @capture_exceptions(fatal=True)
        async def _run_async():
            start_time = time.time()

            async def _send_request(request_id: int, data: List[types.Datum]):
                async def v1():
                    request = types.ForwardBackwardRequest(
                        forward_backward_input=types.ForwardBackwardInput(
                            data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config
                        ),
                        model_id=self._guaranteed_model_id(),
                        seq_id=request_id + 1,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.training.forward_backward(request=request, max_retries=0)

                return await self._submit_on_wire(
                    v1,
                    "forward_backward",
                    lambda: wire_codec.encode_training_request(
                        seq_id=request_id + 1, data=data, loss_fn=loss_fn, loss_fn_config=loss_fn_config
                    ),
                    max_retries=0,
                )

            async def _submit_chunk(request_id: int, data: List[types.Datum]) -> APIFuture[types.ForwardBackwardOutput]:
                try:
                    turn_min = min_rid if parallel else request_id
                    turn_max = max_rid if parallel else None
                    async with self._take_turn(turn_min, turn_max):
                        untyped_future = await self.holder.execute_with_retries(_send_request, request_id, data)
                        return _APIFuture(
                            types.ForwardBackwardOutput,
                            self.holder,
                            untyped_future,
                            request_start_time=start_time,
                            request_type=request_type,
                            queue_state_observer=self._queue_state_logger,
                        )
                except BaseException as error:
                    self._fail_sequence(error)
                    raise

            tasks: list[asyncio.Task[Any]] = []
            try:
                if parallel and len(requests) > 1:
                    # Submit the first chunk last so queued later chunks can
                    # be processed together when it arrives.
                    tasks = [asyncio.create_task(_submit_chunk(rid, d)) for rid, d in requests[1:]]
                    rest_futures = list(await asyncio.gather(*tasks))
                    first_rid, first_data = requests[0]
                    first_future = await _submit_chunk(first_rid, first_data)
                    futures = [first_future] + rest_futures
                else:
                    tasks = [asyncio.create_task(_submit_chunk(rid, data)) for rid, data in requests]
                    futures = list(await asyncio.gather(*tasks))

            except BaseException as error:
                if requests:
                    self._fail_sequence(error)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                raise
            return await _CombinedAPIFuture(futures, combine_fwd_bwd_output_results, self.holder)

        return self._submit_operation(_run_async())

    async def forward_backward_async(
        self,
        data: List[types.Datum],
        loss_fn: types.LossFnType,
        loss_fn_config: Dict[str, float | str | bool] | None = None,
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Async version of forward_backward."""
        return self.forward_backward(data, loss_fn, loss_fn_config)

    @sync_only
    def forward_backward_custom(
        self,
        data: List[types.Datum],
        loss_fn: CustomLossFnV1 | LossHandle,
        *,
        loss_type_input: Literal["logprobs"] | None = "logprobs",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Compute forward/backward with a custom loss function.

        Allows you to define custom loss functions that operate on log probabilities.
        The custom function receives logprobs and computes loss and gradients.

        Args:
        - `data`: List of training data samples
        - `loss_fn`: A session loss handle or a callable taking (data, logprobs) and returning (loss, metrics)
        - `loss_type_input`: Input space for `loss_fn`. Currently the only supported value is `"logprobs"`.

        Returns:
        - `APIFuture` containing the forward/backward outputs with custom loss

        Example:
        ```python
        def custom_loss(data, logprobs_list):
            # Custom loss computation
            loss = torch.mean(torch.stack([torch.mean(lp) for lp in logprobs_list]))
            metrics = {"custom_metric": loss.item()}
            return loss, metrics


        future = training_client.forward_backward_custom(data, custom_loss)
        result = future.result()
        print(f"Custom loss: {result.loss}")
        print(f"Metrics: {result.metrics}")
        ```
        """
        return self._submit_operation(
            self.forward_backward_custom_async(
                data,
                loss_fn,
                loss_type_input=loss_type_input,
            )
        ).result()

    async def forward_backward_custom_async(
        self,
        data: List[types.Datum],
        loss_fn: CustomLossFnV1 | LossHandle,
        *,
        loss_type_input: Literal["logprobs"] | None = "logprobs",
    ) -> APIFuture[types.ForwardBackwardOutput]:
        """Async version of forward_backward_custom."""
        if torch is None:
            raise ImportError("PyTorch is not installed. Cannot run custom forward_backward.")

        if loss_type_input is None:
            loss_type_input = "logprobs"
        if loss_type_input not in _CUSTOM_BACKEND_LOSS_FN_BY_INPUT_TYPE:
            supported = ", ".join(sorted(_CUSTOM_BACKEND_LOSS_FN_BY_INPUT_TYPE))
            raise ValueError(f"Unsupported loss_type_input={loss_type_input!r}. Supported values are: {supported}")

        surrogate_loss_fn = _CUSTOM_BACKEND_LOSS_FN_BY_INPUT_TYPE[loss_type_input]

        if isinstance(loss_fn, LossHandle):
            self._validate_loss_handle(loss_fn, data)
            if loss_fn.loss_id is not None:
                return await self.forward_backward_async(data, "custom", {"loss_id": loss_fn.loss_id})
        forward_data = self._get_custom_loss_forward_data(
            data, surrogate_loss_fn, targets_only=isinstance(loss_fn, LossHandle)
        )

        # First do a forward pass and get logprobs
        forward_future = await self.forward_async(
            forward_data,
            surrogate_loss_fn,
            None,
        )
        forward_result = await forward_future.result_async()
        logprobs_list = []
        for out in forward_result.loss_fn_outputs:
            # The trainer evaluates a LossHandle in float32 whatever torch's default dtype;
            # legacy callables keep torch.tensor's default-dtype inference.
            logprob = torch.tensor(
                out["logprobs"].data, dtype=torch.float32 if isinstance(loss_fn, LossHandle) else None
            )
            if out["logprobs"].shape is not None:
                logprob = logprob.reshape(out["logprobs"].shape)
            logprob = logprob.clone().detach().requires_grad_(True)
            logprobs_list.append(logprob)

        add_metrics = _backward_custom_loss(loss_fn, data, logprobs_list)
        grads = []
        for logprob in logprobs_list:
            if logprob.grad is None:
                raise ValueError("No gradient computed for logprob tensor")
            grads.append(logprob.grad)

        linear_loss_data = []
        for datum, grad in zip(data, grads, strict=True):
            linear_weights = -grad.detach().to(dtype=torch.float32).reshape(-1).cpu()
            target_tokens = datum.loss_fn_inputs["target_tokens"]
            loss_fn_inputs: Any = {
                "target_tokens": target_tokens,
                # Backend CE is L = sum(-logprobs * weights), so to backpropagate a
                # client-side custom loss C(logprobs) we must send weights = -dC/dlogprobs
                # with ignored (negative) target positions masked to zero.
                "weights": types.TensorData(
                    data=_mask_ignored_linear_weights(linear_weights, target_tokens),
                    dtype="float32",
                    shape=list(grad.shape),
                ),
            }
            linear_loss_data.append(
                types.Datum(
                    model_input=datum.model_input,
                    loss_fn_inputs=loss_fn_inputs,
                )
            )

        # Do the backward pass with the gradients
        backward_future = await self.forward_backward_async(
            linear_loss_data,
            surrogate_loss_fn,
            None,
        )

        return _CombinedAPIFuture([backward_future], lambda results: add_metrics(results[0]), self.holder)

    def _validate_loss_handle(self, handle: LossHandle, data: List[types.Datum]) -> None:
        if handle.session_id != self.holder.get_session_id():
            raise ValueError("LossHandle belongs to a different session")
        check_loss_inputs(handle, data)

    def _get_custom_loss_forward_data(
        self,
        data: List[types.Datum],
        surrogate_loss_fn: types.LossFnType,
        *,
        targets_only: bool = False,
    ) -> List[types.Datum]:
        assert surrogate_loss_fn in _SUPPORTED_CUSTOM_BACKEND_LOSS_FNS, (
            "forward_backward_custom_async should validate surrogate_loss_fn before "
            "_get_custom_loss_forward_data is called"
        )

        forward_data = []
        for datum in data:
            target_tokens = datum.loss_fn_inputs.get("target_tokens")
            if target_tokens is None:
                raise ValueError("target_tokens must be provided when using cross_entropy")

            unexpected_keys = sorted(set(datum.loss_fn_inputs) - {"target_tokens", "weights"})
            if unexpected_keys and not targets_only:
                raise ValueError(
                    "forward_backward_custom only supports loss_fn_inputs keys "
                    "{'target_tokens', 'weights'}; "
                    f"found unexpected keys: {unexpected_keys}"
                )

            if not targets_only and "weights" in datum.loss_fn_inputs:
                forward_data.append(datum)
                continue

            forward_loss_fn_inputs = {"target_tokens": target_tokens}
            weight_count = (
                math.prod(target_tokens.shape)
                if target_tokens.shape is not None
                else len(target_tokens.data)
            )
            forward_loss_fn_inputs["weights"] = types.TensorData(
                data=[0.0] * weight_count,
                dtype="float32",
                shape=target_tokens.shape,
            )
            forward_data.append(
                types.Datum(
                    model_input=datum.model_input,
                    loss_fn_inputs=forward_loss_fn_inputs,
                )
            )

        return forward_data

    @_admit_call
    def optim_step(
        self, optim_params: types.OptimParams | None = None, *, adam_params: types.OptimParams | None = None
    ) -> APIFuture[types.OptimStepResponse]:
        """Update model parameters using the optimizer selected at creation.

        The Adam optimizer used by tinker is identical
        to [torch.optim.AdamW](https://docs.pytorch.org/docs/stable/generated/torch.optim.AdamW.html).
        Note that unlike PyTorch, Tinker's default weight decay value is 0.0 (no weight decay).


        Args:
        - `optim_params`: AdamParams or DimuonParams matching the model.
        - `adam_params`: Legacy keyword alias; do not pass both.

        Returns:
        - `APIFuture` containing optimizer step response

        Example:
        ```python
        # First compute gradients
        fwdbwd_future = training_client.forward_backward(data, "cross_entropy")

        # Then update parameters
        optim_future = training_client.optim_step(types.AdamParams(learning_rate=1e-4, weight_decay=0.01))

        # Wait for both to complete
        fwdbwd_result = await fwdbwd_future
        optim_result = await optim_future
        ```
        """
        params = _resolve_optim_params(optim_params, adam_params)
        request_id = self._get_request_id()

        @capture_exceptions(fatal=True)
        async def _optim_step_async():
            start_time = time.time()

            async def _send_request():
                async def v1():
                    request = types.OptimStepRequest(
                        adam_params=params if isinstance(params, types.AdamParams) else None,
                        optimizer_params=params if isinstance(params, types.DimuonParams) else None,
                        model_id=self._guaranteed_model_id(),
                        seq_id=request_id + 1,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.training.optim_step(
                            request=request,
                            max_retries=0,
                        )

                return await self._submit_on_wire(
                    v1,
                    "optim_step",
                    lambda: wire_codec.encode_optim_step(seq_id=request_id + 1, optim_params=params),
                    max_retries=0,
                )

            async with self._take_turn(request_id):
                untyped_future = await self.holder.execute_with_retries(_send_request)
            return await _APIFuture(
                types.OptimStepResponse,
                self.holder,
                untyped_future,
                request_start_time=start_time,
                request_type="OptimStep",
                queue_state_observer=self._queue_state_logger,
            )

        return self._submit_operation(_optim_step_async())

    async def optim_step_async(
        self, optim_params: types.OptimParams | None = None, *, adam_params: types.OptimParams | None = None
    ) -> APIFuture[types.OptimStepResponse]:
        """Async version of optim_step."""
        return self.optim_step(optim_params, adam_params=adam_params)

    @_admit_call
    def save_state(
        self, name: str, ttl_seconds: int | None = None, overwrite: bool = False
    ) -> APIFuture[types.SaveWeightsResponse]:
        """Save model weights to persistent storage.

        Args:
        - `name`: Name for the saved checkpoint
        - `ttl_seconds`: Optional TTL in seconds for the checkpoint (None = never expires)
        - `overwrite`: If True, overwrite any existing checkpoint with the same name

        Returns:
        - `APIFuture` containing the save response with checkpoint path

        Example:
        ```python
        # Save after training
        save_future = training_client.save_state("checkpoint-001")
        result = await save_future
        print(f"Saved to: {result.path}")
        ```
        """
        request_id = self._get_request_id()

        @capture_exceptions(fatal=True)
        async def _save_state_async():
            start_time = time.time()

            async def _send_request():
                async def v1():
                    request = types.SaveWeightsRequest(
                        model_id=self._guaranteed_model_id(),
                        path=name,
                        seq_id=request_id + 1,
                        ttl_seconds=ttl_seconds,
                        overwrite=overwrite,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.weights.save(
                            request=request,
                            max_retries=0,
                        )

                def encode() -> Message:
                    # A v1 trainer drops overwrite (its request model ignores unknown
                    # fields), so v2, which has no such field, does not send it either.
                    return wire_codec.encode_save_weights(seq_id=request_id + 1, path=name, ttl_seconds=ttl_seconds)

                return await self._submit_on_wire(v1, "save_weights", encode, max_retries=0)

            async with self._take_turn(request_id):
                future = await self.holder.execute_with_retries(_send_request)

            return await _APIFuture(
                types.SaveWeightsResponse,
                self.holder,
                future,
                request_start_time=start_time,
                request_type="SaveWeights",
                queue_state_observer=self._queue_state_logger,
                checkpoint=name,
            )

        return self._submit_operation(_save_state_async())

    async def save_state_async(
        self, name: str, ttl_seconds: int | None = None, overwrite: bool = False
    ) -> APIFuture[types.SaveWeightsResponse]:
        """Async version of save_state."""
        return self.save_state(name, ttl_seconds=ttl_seconds, overwrite=overwrite)

    @_admit_call
    def _load_state_impl(
        self, path: str, optimizer: bool, weights_access_token: str | None
    ) -> APIFuture[types.LoadWeightsResponse]:
        request_id = self._get_request_id()

        @capture_exceptions(fatal=True)
        async def _load_state_async() -> types.LoadWeightsResponse:
            start_time = time.time()

            async def _send_request():
                async def v1():
                    request = types.LoadWeightsRequest(
                        model_id=self._guaranteed_model_id(),
                        path=path,
                        seq_id=request_id + 1,
                        optimizer=optimizer,
                        weights_access_token=weights_access_token,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.weights.load(
                            request=request,
                            max_retries=0,
                        )

                def encode() -> Message:
                    # A v1 trainer drops weights_access_token (its request model ignores
                    # unknown fields), so v2, which has no such field, does not send it either.
                    return wire_codec.encode_load_weights(seq_id=request_id + 1, path=path, optimizer=optimizer)

                return await self._submit_on_wire(v1, "load_weights", encode, max_retries=0)

            async with self._take_turn(request_id):
                future = await self.holder.execute_with_retries(_send_request)
            return await _APIFuture(
                types.LoadWeightsResponse,
                self.holder,
                future,
                request_start_time=start_time,
                request_type="LoadWeights",
                queue_state_observer=self._queue_state_logger,
                checkpoint=path,
            )

        return self._submit_operation(_load_state_async())

    def load_state(self, path: str, weights_access_token: str | None = None) -> APIFuture[types.LoadWeightsResponse]:
        """Load model weights from a saved checkpoint.

        This loads only the model weights, not optimizer state (e.g., Adam momentum).
        To also restore optimizer state, use load_state_with_optimizer.

        Args:
        - `path`: Tinker path to saved weights (e.g., "tinker://run-id/weights/checkpoint-001")
        - `weights_access_token`: Optional access token for loading checkpoints under a different account.

        Returns:
        - `APIFuture` containing the load response

        Example:
        ```python
        # Load checkpoint to continue training (weights only, optimizer resets)
        load_future = training_client.load_state("tinker://run-id/weights/checkpoint-001")
        await load_future
        # Continue training from loaded state
        ```
        """
        return self._load_state_impl(path, optimizer=False, weights_access_token=weights_access_token)

    async def load_state_async(
        self, path: str, weights_access_token: str | None = None
    ) -> APIFuture[types.LoadWeightsResponse]:
        """Async version of load_state."""
        return self.load_state(path, weights_access_token=weights_access_token)

    def load_state_with_optimizer(
        self, path: str, weights_access_token: str | None = None
    ) -> APIFuture[types.LoadWeightsResponse]:
        """Load model weights and optimizer state from a checkpoint.

        Args:
        - `path`: Tinker path to saved weights (e.g., "tinker://run-id/weights/checkpoint-001")
        - `weights_access_token`: Optional access token for loading checkpoints under a different account.

        Returns:
        - `APIFuture` containing the load response

        Example:
        ```python
        # Resume training with optimizer state
        load_future = training_client.load_state_with_optimizer("tinker://run-id/weights/checkpoint-001")
        await load_future
        # Continue training with restored optimizer momentum
        ```
        """
        return self._load_state_impl(path, optimizer=True, weights_access_token=weights_access_token)

    async def load_state_with_optimizer_async(
        self, path: str, weights_access_token: str | None = None
    ) -> APIFuture[types.LoadWeightsResponse]:
        """Async version of load_state_with_optimizer."""
        return self.load_state_with_optimizer(path, weights_access_token=weights_access_token)

    @_admit_call
    def _save_weights_for_sampler_impl(
        self, name: str, ttl_seconds: int | None
    ) -> APIFuture[types.SaveWeightsForSamplerResponse]:
        request_id = self._get_request_id()

        @capture_exceptions(fatal=True)
        async def _save_weights_for_sampler_async() -> types.SaveWeightsForSamplerResponse:
            start_time = time.time()

            async def _send_request():
                async def v1():
                    request = types.SaveWeightsForSamplerRequest(
                        model_id=self._guaranteed_model_id(),
                        path=name,
                        seq_id=request_id + 1,
                        ttl_seconds=ttl_seconds,
                    )
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.weights.save_for_sampler(
                            request=request,
                            max_retries=0,
                        )

                return await self._submit_on_wire(
                    v1,
                    "save_weights_for_sampler",
                    lambda: wire_codec.encode_save_weights_for_sampler(
                        seq_id=request_id + 1, path=name, ttl_seconds=ttl_seconds
                    ),
                    max_retries=0,
                )

            async with self._take_turn(request_id):
                future = await self.holder.execute_with_retries(_send_request)

            result = await _APIFuture(
                types.SaveWeightsForSamplerResponse,
                self.holder,
                future,
                request_start_time=start_time,
                request_type="SaveWeightsForSampler",
                queue_state_observer=self._queue_state_logger,
                checkpoint=name,
            )
            return result

        return self._submit_operation(_save_weights_for_sampler_async())

    def save_weights_for_sampler(
        self, name: str, ttl_seconds: int | None = None
    ) -> APIFuture[types.SaveWeightsForSamplerResponse]:
        """Save model weights for use with a SamplingClient.

        Args:
        - `name`: Name for the saved sampler weights
        - `ttl_seconds`: Optional TTL in seconds for the checkpoint (None = never expires)

        Returns:
        - `APIFuture` containing the save response with sampler path

        Example:
        ```python
        # Save weights for inference
        save_future = training_client.save_weights_for_sampler("sampler-001")
        result = await save_future
        print(f"Sampler weights saved to: {result.path}")

        # Use the path to create a sampling client
        sampling_client = service_client.create_sampling_client(model_path=result.path)
        ```
        """

        async def _save_weights_for_sampler_async() -> types.SaveWeightsForSamplerResponse:
            return await self._save_weights_for_sampler_impl(name, ttl_seconds)

        return self._submit_operation(_save_weights_for_sampler_async())

    async def save_weights_for_sampler_async(
        self, name: str, ttl_seconds: int | None = None
    ) -> APIFuture[types.SaveWeightsForSamplerResponse]:
        """Async version of save_weights_for_sampler."""
        return self.save_weights_for_sampler(name, ttl_seconds=ttl_seconds)

    def _get_info_submit(self) -> AwaitableConcurrentFuture[types.GetInfoResponse]:
        @capture_exceptions(fatal=True)
        async def _get_info_async():
            async def _send_request():
                async def v1():
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        request = types.GetInfoRequest(model_id=self._guaranteed_model_id())
                        return await client.models.get_info(
                            request=request,
                            max_retries=0,
                        )

                return await self._trainer_wire().call(
                    v1, lambda: _get_info_v2(self.holder, self._guaranteed_model_id(), max_retries=0)
                )

            return await self.holder.execute_with_retries(_send_request)

        return self._submit_operation(_get_info_async())

    @sync_only
    def get_info(self) -> types.GetInfoResponse:
        """Get information about the current model.

        Returns:
        - `GetInfoResponse` with model configuration and metadata

        Example:
        ```python
        info = training_client.get_info()
        print(f"Model ID: {info.model_data.model_id}")
        print(f"Base model: {info.model_data.model_name}")
        print(f"LoRA rank: {info.model_data.lora_rank}")
        ```
        """
        return self._get_info_submit().result()

    async def get_info_async(self) -> types.GetInfoResponse:
        """Async version of get_info."""
        return await self._get_info_submit()

    def get_tokenizer(self) -> PreTrainedTokenizer:
        """Get the tokenizer for the current model.

        Returns:
        - `PreTrainedTokenizer` compatible with the model

        Example:
        ```python
        tokenizer = training_client.get_tokenizer()
        tokens = tokenizer.encode("Hello world")
        text = tokenizer.decode(tokens)
        ```
        """
        return _get_tokenizer(self._guaranteed_model_id(), self.holder, self._trainer_wire())

    def create_sampling_client(self, model_path: str, retry_config: RetryConfig | None = None) -> SamplingClient:
        """Create a SamplingClient from saved weights.

        Args:
        - `model_path`: Tinker path to saved weights
        - `retry_config`: Optional configuration for retrying failed requests

        Returns:
        - `SamplingClient` configured with the specified weights

        Example:
        ```python
        sampling_client = training_client.create_sampling_client("tinker://run-id/weights/checkpoint-001")
        # Use sampling_client for inference
        ```
        """
        return SamplingClient.create(self.holder, model_path=model_path, retry_config=retry_config).result()

    async def create_sampling_client_async(
        self, model_path: str, retry_config: RetryConfig | None = None
    ) -> SamplingClient:
        """Async version of create_sampling_client."""
        return await SamplingClient.create(self.holder, model_path=model_path, retry_config=retry_config)

    def get_telemetry(self) -> Telemetry | None:
        return self.holder.get_telemetry()


def _get_tokenizer(
    model_id: types.ModelID, holder: InternalClientHolder, wire_state: WireState | None = None
) -> PreTrainedTokenizer:
    """Get tokenizer for a training model by fetching model info first."""

    async def _get_info_async():
        with holder.aclient(ClientConnectionPoolType.TRAIN) as client:
            request = types.GetInfoRequest(model_id=model_id)
            return await client.models.get_info(request=request)

    if wire_state is None:
        info = holder.run_coroutine_threadsafe(_get_info_async()).result()
    else:
        info = holder.run_coroutine_threadsafe(
            wire_state.call(_get_info_async, lambda: _get_info_v2(holder, model_id))
        ).result()
    model_name = info.model_data.model_name
    assert model_name is not None, "This shouldn't happen: model_name is None"

    return _load_tokenizer_from_model_info(
        model_name, info.model_data.tokenizer_id, model_arch=getattr(info.model_data, "arch", None)
    )


async def _get_info_v2(
    holder: InternalClientHolder,
    model_id: types.ModelID,
    *,
    max_retries: int | NotGiven = NOT_GIVEN,
) -> types.GetInfoResponse:
    with holder.aclient(ClientConnectionPoolType.TRAIN) as client:
        response, _ = await wire.call(
            client,
            "get_info",
            wire_pb.GetInfoRequest(),
            wire_pb.GetInfoResponse,
            model_id=model_id,
            max_retries=max_retries,
        )
    return wire_codec.decode_get_info(response)
