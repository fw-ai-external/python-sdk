"""ServiceClient for Tinker API."""

from __future__ import annotations

import os
import json
import time
import asyncio
import logging
import dataclasses
from typing import TYPE_CHECKING, Any, Mapping

from fireworks.training.sdk import types
from fireworks.training.sdk._wire import codec as wire_codec, transport as wire, training_v2_pb2 as wire_pb
from fireworks.training.sdk._core._exceptions import APIError, APIStatusError
from fireworks.training.sdk._wire.negotiation import model_wire_state, session_wire_state
from fireworks.training.sdk._core.lib.sync_only import sync_only
from fireworks.training.sdk._core.lib.telemetry import Telemetry, capture_exceptions
from fireworks.training.sdk._core.lib.retry_handler import RetryConfig
from fireworks.training.sdk._core.lib.api_future_impl import _APIFuture
from fireworks.training.sdk._core.lib.queue_state_logger import QueueStateLogger
from fireworks.training.sdk._core.lib.telemetry_provider import TelemetryProvider
from fireworks.training.sdk._core.lib._auth_token_provider import resolve_api_key
from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import APIFuture, AwaitableConcurrentFuture
from fireworks.training.sdk._core.lib.public_interfaces.custom_loss import (
    LossHandle,
    PerDatumLossFn,
    trace_loss,
    encode_graph,
)

if TYPE_CHECKING:
    from fireworks.training.sdk._core.lib.public_interfaces.rest_client import RestClient
    from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import SamplingClient
    from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient

# pyright: reportPrivateImportUsage=false

logger = logging.getLogger(__name__)

_CUSTOM_LOSS_UNSUPPORTED = "does not support server-side custom loss graphs"
# The trainer router's own answer for a route it does not serve (FastAPI's
# ``{"detail": ...}`` shape, also used by the Rust coordinator's fallback).
_ROUTE_MISS_DETAIL = {404: "not found", 405: "method not allowed", 415: "unsupported media type"}


def _error_body(exc: APIStatusError) -> object:
    body = getattr(exc, "body", None)
    if isinstance(body, (dict, list)):
        return body
    candidates = [body]
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            candidates.append(response.text)
        except Exception:
            pass
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            try:
                return json.loads(candidate)
            except ValueError:
                continue
    return None


def _custom_loss_graphs_unsupported(exc: APIStatusError) -> bool:
    """Whether a create_custom_loss error means the trainer has no graph support.

    A 400 carrying the trainer's own validation message is explicit. A 404/405/415
    counts only when it is the trainer router's route-miss document. Gateway errors
    (an ``error`` envelope for a missing trainer, or a ``create_custom_loss: ...``
    detail for an expired session), proxy pages and other real 404s must reach the
    caller instead of permanently downgrading the loss to the client-side fallback.
    """
    if exc.status_code == 400:
        return _CUSTOM_LOSS_UNSUPPORTED in f"{exc} {getattr(exc, 'body', '')}".lower()
    expected = _ROUTE_MISS_DETAIL.get(exc.status_code)
    if expected is None:
        return False
    body = _error_body(exc)
    if not isinstance(body, dict) or "error" in body:
        return False
    detail = body.get("detail")
    return isinstance(detail, str) and detail.strip().lower() == expected


class ServiceClient(TelemetryProvider):
    """The ServiceClient is the main entry point for the Tinker API. It provides methods to:
    - Query server capabilities and health status
    - Generate TrainingClient instances for model training workflows
    - Generate SamplingClient instances for text generation and inference
    - Generate RestClient instances for REST API operations like listing weights

    Args:
        user_metadata: Optional metadata attached to the created session.
        project_id: Reserved for the protocol; Fireworks clients reject project assignment.
        **kwargs: advanced options passed to the underlying HTTP client,
                 including API keys, headers, and connection settings.

    Example:
    ```python
    # Near instant
    client = ServiceClient()

    # Takes a moment as we initialize the model and assign resources
    training_client = client.create_lora_training_client(base_model="Qwen/Qwen3-8B")

    # Near-instant
    sampling_client = client.create_sampling_client(base_model="Qwen/Qwen3-8B")

    # Near-instant
    rest_client = client.create_rest_client()
    ```
    """

    def __init__(
        self,
        user_metadata: dict[str, str] | None = None,
        project_id: str | None = None,
        **kwargs: Any,
    ):
        default_headers = _get_default_headers(
            include_env_api_key=kwargs.get("workload_identity") is None
        ) | kwargs.pop("default_headers", {})
        kwargs["_strict_response_validation"] = True
        self.holder = InternalClientHolder(
            user_metadata=user_metadata,
            project_id=project_id,
            **kwargs,
            default_headers=default_headers,
        )
        logger.info(f"ServiceClient initialized for session {self.holder._session_id}")

    async def _custom_loss_graph_support(self) -> bool | None:
        try:
            capabilities = await self._get_server_capabilities_v2()
        except APIStatusError as exc:
            # An old v1-only trainer answers get_server_capabilities with 404; treat it as unsupported.
            if _custom_loss_graphs_unsupported(exc):
                return False
            raise
        if not capabilities.HasField("supports_custom_loss_graph"):
            return None
        return capabilities.supports_custom_loss_graph

    def create_custom_loss(
        self, fn: PerDatumLossFn, input_ranks: Mapping[str, types.CustomLossInputRank]
    ) -> APIFuture[LossHandle]:
        """Trace a per-datum (loss, metrics) function once for this session.

        Declare logprobs first, then named loss_fn_inputs. Ranks are 0 for scalars,
        1 for [T] and 2 for [T, K]. Trainers without graph support run the trace locally.
        """
        handle = trace_loss(fn, input_ranks, self.holder.get_session_id())

        async def upload() -> LossHandle:
            if session_wire_state(self.holder).wire == "v1":
                logger.warning(
                    "create_custom_loss: trainer uses Training API v1, which has no server-side custom loss graphs; using client-side fallback"
                )
                return handle
            # Validate the upload before reserving a sequence number. Local losses never need a wire graph.
            try:
                graph = encode_graph(handle)
                request = wire_codec.encode_create_custom_loss(0, handle.name, handle.inputs, graph)
            except ValueError as encoding_error:
                # An oversized graph never reaches the trainer's capability check.
                try:
                    supported = await self._custom_loss_graph_support()
                except APIError as exc:
                    raise encoding_error from exc
                if supported is not False:
                    raise
                logger.warning(
                    "create_custom_loss: trainer does not support server-side custom loss graphs; using client-side fallback"
                )
                return handle
            request.custom_loss_seq_id = self.holder.allocate_custom_loss_seq_id()

            async def send() -> LossHandle:
                try:
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        response, _ = await wire.call(
                            client,
                            "create_custom_loss",
                            request,
                            wire_pb.CreateCustomLossResponse,
                            session_id=handle.session_id,
                            max_retries=0,
                        )
                except APIStatusError as exc:
                    if _custom_loss_graphs_unsupported(exc):
                        logger.warning(
                            "create_custom_loss: trainer does not support server-side custom loss graphs; using client-side fallback (%s)",
                            exc,
                        )
                        return handle
                    raise
                return dataclasses.replace(handle, loss_id=wire_codec.decode_create_custom_loss(response).loss_id)

            # Idempotent: retries reuse the same custom_loss_seq_id and graph.
            return await self.holder.execute_with_retries(send)

        async def register() -> LossHandle:
            # The trainer answers a repeated graph with its existing loss_id, so
            # creating the same loss again in this session returns the same handle;
            # concurrent creators await the first creator's upload.
            future, owner = self.holder._register_custom_loss(handle)
            while not owner:
                shared = asyncio.wrap_future(future)
                # A waiter cancelled before the creator settles would otherwise leave
                # the shared failure unretrieved on garbage collection.
                shared.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                # asyncio.wait raises only when this caller is cancelled, and never
                # cancels the shared upload for the other callers.
                await asyncio.wait([shared])
                if not shared.cancelled():
                    return shared.result()
                # The creator was cancelled; take over the upload or join a newer one.
                future, owner = self.holder._register_custom_loss(handle)
            try:
                result = await upload()
            except BaseException as exc:
                # A failed or cancelled upload must not prevent retrying this graph.
                self.holder._unregister_custom_loss(future, handle)
                if isinstance(exc, asyncio.CancelledError):
                    future.cancel()
                else:
                    future.set_exception(exc)
                raise
            future.set_result(result)
            return result

        return self.holder.run_coroutine_threadsafe(register())

    async def create_custom_loss_async(
        self, fn: PerDatumLossFn, input_ranks: Mapping[str, types.CustomLossInputRank]
    ) -> LossHandle:
        """Trace and await registration of a per-datum loss."""
        return await self.create_custom_loss(fn, input_ranks)

    async def _get_server_capabilities_v2(self) -> wire_pb.ServerCapabilities:
        with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
            response, _ = await wire.call(
                client,
                "get_server_capabilities",
                None,
                wire_pb.ServerCapabilities,
                max_retries=0,
            )
        return response

    def _get_server_capabilities_submit(
        self,
    ) -> AwaitableConcurrentFuture[types.GetServerCapabilitiesResponse]:
        @capture_exceptions(fatal=True)
        async def _get_server_capabilities_async():
            async def _send_request():
                async def v1():
                    with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                        return await client.service.get_server_capabilities(max_retries=0)

                async def v2() -> types.GetServerCapabilitiesResponse:
                    return wire_codec.decode_server_capabilities(await self._get_server_capabilities_v2())

                return await session_wire_state(self.holder).call(v1, v2)

            return await self.holder.execute_with_retries(_send_request)

        return self.holder.run_coroutine_threadsafe(_get_server_capabilities_async())

    @sync_only
    def get_server_capabilities(self) -> types.GetServerCapabilitiesResponse:
        """Query the server's supported features and capabilities.

        Returns:
        - `GetServerCapabilitiesResponse` with available models, features, and limits

        Example:
        ```python
        capabilities = service_client.get_server_capabilities()
        print(f"Supported models: {capabilities.supported_models}")
        print(f"Max batch size: {capabilities.max_batch_size}")
        ```
        """
        return self._get_server_capabilities_submit().result()

    async def get_server_capabilities_async(self) -> types.GetServerCapabilitiesResponse:
        """Async version of get_server_capabilities."""
        return await self._get_server_capabilities_submit()

    def _create_lora_training_client_submit(
        self,
        base_model: str,
        rank: int,
        seed: int | None,
        train_mlp: bool,
        train_attn: bool,
        train_unembed: bool,
        user_metadata: dict[str, str] | None,
    ) -> AwaitableConcurrentFuture[TrainingClient]:
        assert any(
            [train_mlp, train_attn, train_unembed]
        ), "At least one of train_mlp, train_attn, or train_unembed must be True"
        session_id = self.holder.get_session_id()
        model_seq_id = self.holder.get_training_client_id()
        lora_config = types.LoraConfig(
            rank=rank,
            seed=seed,
            train_mlp=train_mlp,
            train_attn=train_attn,
            train_unembed=train_unembed,
        )

        @capture_exceptions(fatal=True)
        async def _create_lora_training_client_async():
            start_time = time.time()
            wire_state = model_wire_state(self.holder)

            async def v1():
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    request = types.CreateModelRequest(
                        session_id=session_id,
                        model_seq_id=model_seq_id,
                        base_model=base_model,
                        lora_config=lora_config,
                        user_metadata=user_metadata,
                    )
                    return await client.models.create(request=request)

            async def v2():
                request = wire_codec.encode_create_model(
                    model_seq_id=model_seq_id,
                    base_model=base_model,
                    user_metadata=user_metadata,
                    lora_config=lora_config,
                )
                with self.holder.aclient(ClientConnectionPoolType.TRAIN) as client:
                    return await wire.submit(client, "create_model", request, session_id=session_id)

            future = await wire_state.negotiate(v1, v2)
            create_model_response = await _APIFuture(
                types.CreateModelResponse,
                self.holder,
                future,
                request_start_time=start_time,
                request_type="CreateModel",
                queue_state_observer=QueueStateLogger(base_model, "Model creation"),
            ).result_async()
            model_id = create_model_response.model_id
            if not getattr(self.holder, "_serverless", False):
                # Creating a model on a dedicated trainer resets its session-scoped
                # custom-loss registry; drop local dedup keys so the same loss can
                # be registered again for the new model.
                self.holder._clear_custom_losses()
            from fireworks.training.sdk._core.lib.public_interfaces.training_client import TrainingClient

            training_client = TrainingClient(self.holder, model_seq_id=model_seq_id, model_id=model_id)
            training_client._wire_state = wire_state
            logger.info(f"TrainingClient initialized for model {model_id}")
            return training_client

        return self.holder.run_coroutine_threadsafe(_create_lora_training_client_async())

    @sync_only
    def create_lora_training_client(
        self,
        base_model: str,
        rank: int = 32,
        seed: int | None = None,
        train_mlp: bool = True,
        train_attn: bool = True,
        train_unembed: bool = True,
        user_metadata: dict[str, str] | None = None,
    ) -> TrainingClient:
        """Create a TrainingClient for LoRA fine-tuning.

        Args:
        - `base_model`: Name of the base model to fine-tune (e.g., "Qwen/Qwen3-8B")
        - `rank`: LoRA rank controlling the size of adaptation matrices (default 32)
        - `seed`: Random seed for initialization. None means random seed.
        - `train_mlp`: Whether to train MLP layers (default True)
        - `train_attn`: Whether to train attention layers (default True)
        - `train_unembed`: Whether to train unembedding layers (default True)
        - `user_metadata`: Optional metadata to attach to the training run

        Returns:
        - `TrainingClient` configured for LoRA training

        Example:
        ```python
        training_client = service_client.create_lora_training_client(
            base_model="Qwen/Qwen3-8B", rank=16, train_mlp=True, train_attn=True
        )
        # Now use training_client.forward_backward() to train
        ```
        """
        return self._create_lora_training_client_submit(
            base_model,
            rank,
            seed,
            train_mlp,
            train_attn,
            train_unembed,
            user_metadata,
        ).result()

    async def create_lora_training_client_async(
        self,
        base_model: str,
        rank: int = 32,
        seed: int | None = None,
        train_mlp: bool = True,
        train_attn: bool = True,
        train_unembed: bool = True,
        user_metadata: dict[str, str] | None = None,
    ) -> TrainingClient:
        """Async version of create_lora_training_client."""
        return await self._create_lora_training_client_submit(
            base_model,
            rank,
            seed,
            train_mlp,
            train_attn,
            train_unembed,
            user_metadata,
        ).result_async()

    def _get_rest_client_for_weights(self, weights_access_token: str | None = None) -> RestClient:
        """Get a rest client for weights info lookups.

        If weights_access_token is provided, creates a separate ServiceClient
        authenticated with that token.
        """
        if weights_access_token is not None:
            # REST-only client under the source token: it only reads weights info,
            # so skip session creation. Creating a session here would land in the
            # token's org Default project (we must NOT inherit this client's
            # project_id, since the token belongs to a different org), which fails
            # if that Default is read-only.
            token_client = ServiceClient(
                api_key=weights_access_token,
                _skip_session=True,
                **self.holder._constructor_kwargs,
            )
            return token_client.create_rest_client()
        return self.create_rest_client()

    @sync_only
    def create_training_client_from_state(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
    ) -> TrainingClient:
        """Create a TrainingClient from saved model weights.

        This loads only the model weights, not optimizer state. To also restore
        optimizer state (e.g., Adam momentum), use create_training_client_from_state_with_optimizer.

        Args:
        - `path`: Tinker path to saved weights (e.g., "tinker://run-id/weights/checkpoint-001")
        - `user_metadata`: Optional metadata to attach to the new training run
        - `weights_access_token`: Optional access token for loading checkpoints under a different account.

        Returns:
        - `TrainingClient` loaded with the specified weights

        Example:
        ```python
        # Resume training from a checkpoint (weights only, optimizer resets)
        training_client = service_client.create_training_client_from_state("tinker://run-id/weights/checkpoint-001")
        # Continue training from the loaded state
        ```
        """
        rest_client = self._get_rest_client_for_weights(weights_access_token)
        # Use weights info endpoint which allows access to models with public checkpoints
        weights_info = rest_client.get_weights_info_by_tinker_path(path).result()

        training_client = self.create_lora_training_client(
            base_model=weights_info.base_model,
            rank=weights_info.lora_rank,
            train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
            train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
            train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
            user_metadata=user_metadata,
        )

        auth_token = (
            self.holder.run_coroutine_threadsafe(rest_client.holder._default_auth.get_token()).result()
            if weights_access_token is not None
            else None
        )

        training_client.load_state(path, weights_access_token=auth_token).result()
        return training_client

    async def create_training_client_from_state_async(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
    ) -> TrainingClient:
        """Async version of create_training_client_from_state."""
        rest_client = self._get_rest_client_for_weights(weights_access_token)
        # Use weights info endpoint which allows access to models with public checkpoints
        weights_info = await rest_client.get_weights_info_by_tinker_path(path)

        # Right now all training runs are LoRa runs.
        assert weights_info.is_lora and weights_info.lora_rank is not None

        training_client = await self.create_lora_training_client_async(
            base_model=weights_info.base_model,
            rank=weights_info.lora_rank,
            train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
            train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
            train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
            user_metadata=user_metadata,
        )

        load_future = await training_client.load_state_async(path, weights_access_token=weights_access_token)
        await load_future.result_async()
        return training_client

    @sync_only
    def create_training_client_from_state_with_optimizer(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
    ) -> TrainingClient:
        """Create a TrainingClient from saved model weights and optimizer state.

        This is similar to create_training_client_from_state but also restores
        optimizer state (e.g., Adam momentum), which is useful for resuming
        training exactly where it left off.

        Args:
        - `path`: Tinker path to saved weights (e.g., "tinker://run-id/weights/checkpoint-001")
        - `user_metadata`: Optional metadata to attach to the new training run
        - `weights_access_token`: Optional access token for loading checkpoints under a different account.

        Returns:
        - `TrainingClient` loaded with the specified weights and optimizer state

        Example:
        ```python
        # Resume training from a checkpoint with optimizer state
        training_client = service_client.create_training_client_from_state_with_optimizer(
            "tinker://run-id/weights/checkpoint-001"
        )
        # Continue training with restored optimizer momentum
        ```
        """
        rest_client = self._get_rest_client_for_weights(weights_access_token)
        # Use weights info endpoint which allows access to models with public checkpoints
        weights_info = rest_client.get_weights_info_by_tinker_path(path).result()

        training_client = self.create_lora_training_client(
            base_model=weights_info.base_model,
            rank=weights_info.lora_rank,
            train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
            train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
            train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
            user_metadata=user_metadata,
        )

        training_client.load_state_with_optimizer(path, weights_access_token=weights_access_token).result()
        return training_client

    async def create_training_client_from_state_with_optimizer_async(
        self,
        path: str,
        user_metadata: dict[str, str] | None = None,
        weights_access_token: str | None = None,
    ) -> TrainingClient:
        """Async version of create_training_client_from_state_with_optimizer."""
        rest_client = self._get_rest_client_for_weights(weights_access_token)
        # Use weights info endpoint which allows access to models with public checkpoints
        weights_info = await rest_client.get_weights_info_by_tinker_path(path)

        # Right now all training runs are LoRa runs.
        assert weights_info.is_lora and weights_info.lora_rank is not None

        training_client = await self.create_lora_training_client_async(
            base_model=weights_info.base_model,
            rank=weights_info.lora_rank,
            train_unembed=weights_info.train_unembed if weights_info.train_unembed is not None else True,
            train_mlp=weights_info.train_mlp if weights_info.train_mlp is not None else True,
            train_attn=weights_info.train_attn if weights_info.train_attn is not None else True,
            user_metadata=user_metadata,
        )

        load_future = await training_client.load_state_with_optimizer_async(
            path, weights_access_token=weights_access_token
        )
        await load_future.result_async()
        return training_client

    def create_sampling_client(
        self,
        model_path: str | None = None,
        base_model: str | None = None,
        retry_config: RetryConfig | None = None,
    ) -> SamplingClient:
        """Create a SamplingClient for text generation.

        Sampling sessions created from saved weights use a default HTTP read
        timeout of 150 seconds to allow for checkpoint availability or restore.

        Args:
        - `model_path`: Path to saved model weights (e.g., "tinker://run-id/weights/checkpoint-001")
        - `base_model`: Name of base model to use (e.g., "Qwen/Qwen3-8B")
        - `retry_config`: Optional configuration for retrying failed requests

        Returns:
        - `SamplingClient` configured for text generation

        Raises:
            ValueError: If neither model_path nor base_model is provided

        Example:
        ```python
        # Use a base model
        sampling_client = service_client.create_sampling_client(base_model="Qwen/Qwen3-8B")

        # Or use saved weights
        sampling_client = service_client.create_sampling_client(model_path="tinker://run-id/weights/checkpoint-001")
        ```
        """
        from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import SamplingClient

        if model_path is None and base_model is None:
            raise ValueError("Either model_path or base_model must be provided")
        return SamplingClient.create(
            self.holder,
            model_path=model_path,
            base_model=base_model,
            retry_config=retry_config,
        ).result()

    async def create_sampling_client_async(
        self,
        model_path: str | None = None,
        base_model: str | None = None,
        retry_config: RetryConfig | None = None,
    ) -> SamplingClient:
        """Async version of create_sampling_client."""
        from fireworks.training.sdk._core.lib.public_interfaces.sampling_client import SamplingClient

        if model_path is None and base_model is None:
            raise ValueError("Either model_path or base_model must be provided")
        return await SamplingClient.create(
            self.holder,
            model_path=model_path,
            base_model=base_model,
            retry_config=retry_config,
        )

    def create_rest_client(self) -> RestClient:
        """Create a REST client for supported serverless checkpoint metadata.

        Use native training/service clients for checkpoint listing and promotion.
        """
        from fireworks.training.sdk._core.lib.public_interfaces.rest_client import RestClient

        return RestClient(self.holder)

    def get_telemetry(self) -> Telemetry | None:
        return self.holder.get_telemetry()


def _get_default_headers(*, include_env_api_key: bool = True) -> dict[str, str]:
    headers = {}

    if include_env_api_key and (api_key := resolve_api_key()):
        headers["X-API-Key"] = api_key

    if (client_id := os.environ.get("CLOUDFLARE_ACCESS_CLIENT_ID")) and "CF-Access-Client-Id" not in headers:
        headers["CF-Access-Client-Id"] = client_id
    if (
        client_secret := os.environ.get("CLOUDFLARE_ACCESS_CLIENT_SECRET")
    ) and "CF-Access-Client-Secret" not in headers:
        headers["CF-Access-Client-Secret"] = client_secret
    return headers
