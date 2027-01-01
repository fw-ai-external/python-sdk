"""SamplingClient for Tinker API."""

from __future__ import annotations

import os
import time
import uuid
import asyncio
import logging
import dataclasses
from typing import TYPE_CHECKING, Any, TypeVar, cast
from pathlib import Path
from concurrent.futures import Future as ConcurrentFuture

import fireworks.training.sdk._core as core
from fireworks.training.sdk import types
from fireworks.training.sdk._core._utils import lru_cache
from fireworks.training.sdk.kimi.k2_identity import get_k2_profile
from fireworks.training.sdk._core.lib.sidecar import SidecarRPC, SidecarHandle, create_sidecar_handle
from fireworks.training.sdk.tokenizer_identity import (
    GLM54_MODEL_NAME,
    GLM54_REPOSITORY,
    KIMI_K32_FLASH_MODEL_NAME,
    KIMI_K32_FLASH_REPOSITORY,
    is_code_free_model_name,
    is_minimax_m2_model_name,
    is_kimi_k3_k31_model_name,
    is_minimax_m2_tokenizer_source,
    is_kimi_k3_k31_tokenizer_source,
    is_standard_tokenizer_model_name,
    requires_code_free_tokenizer_loading,
)
from fireworks.training.sdk._core.lib.telemetry import Telemetry, capture_exceptions
from fireworks.training.sdk._core.lib.retry_handler import RetryConfig, RetryHandler
from fireworks.training.sdk._core.lib.api_future_impl import QueueState, QueueStateObserver, _APIFuture
from fireworks.training.sdk._core.lib.telemetry_provider import TelemetryProvider
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import APIFuture, AwaitableConcurrentFuture

if TYPE_CHECKING:
    from transformers.tokenization_utils import PreTrainedTokenizer

    from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder

# pyright: reportPrivateImportUsage=false

logger = logging.getLogger(__name__)

U = TypeVar("U")


# ---------------------------------------------------------------------------
# Pickle serialization state
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _SamplingClientPickleState:
    """Serialized state for pickling SamplingClient across processes."""

    session_id: str
    sampling_session_id: str
    constructor_kwargs: dict[str, Any]
    subprocess_sampling: bool


# ---------------------------------------------------------------------------
# Typed RPCs for subprocess-isolated sampling
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _SampleRPC(SidecarRPC):
    """Typed RPC for SamplingClient.sample()."""

    prompt: types.ModelInput
    num_samples: int
    sampling_params: types.SamplingParams
    include_prompt_logprobs: bool
    topk_prompt_logprobs: int

    async def execute(self, target: Any) -> Any:
        return target.sample(
            prompt=self.prompt,
            num_samples=self.num_samples,
            sampling_params=self.sampling_params,
            include_prompt_logprobs=self.include_prompt_logprobs,
            topk_prompt_logprobs=self.topk_prompt_logprobs,
        )


@dataclasses.dataclass
class _ComputeLogprobsRPC(SidecarRPC):
    """Typed RPC for SamplingClient.compute_logprobs()."""

    prompt: types.ModelInput

    async def execute(self, target: Any) -> Any:
        return target.compute_logprobs(prompt=self.prompt)


def _subprocess_sampling_from_env() -> bool:
    return os.environ.get("TINKER_SUBPROCESS_SAMPLING", "").lower() in ("1", "true", "yes")


def _reject_subprocess_sampling_with_workload_identity(holder: Any) -> None:
    if getattr(holder, "_workload_identity_auth", None) is not None:
        raise ValueError(
            "Subprocess sampling (TINKER_SUBPROCESS_SAMPLING=1 or subprocess_sampling=True) "
            "is not supported with workload_identity: the sidecar would need the subject "
            "token provider serialized into it. Disable subprocess sampling, or authenticate "
            "this client with api_key."
        )


class SamplingClient(TelemetryProvider, QueueStateObserver):
    """Client for text generation and inference from trained or base models.

    The SamplingClient lets you generate text tokens from either a base model or from weights
    you've saved using a TrainingClient. You typically get one by calling
    `service_client.create_sampling_client()` after saving a sampler snapshot.

    Key methods:
    - sample() - generate text completions with customizable parameters
    - compute_logprobs() - get log probabilities for prompt tokens

    Create method parameters:
    - `model_path`: Path to saved model weights (starts with 'tinker://')
    - `base_model`: Name of base model to use for inference (e.g., 'Qwen/Qwen3-8B')
    - `retry_config`: Configuration for retrying failed requests

    Example:
    ```python
    sampling_client = service_client.create_sampling_client(base_model="Qwen/Qwen3-8B")
    prompt = types.ModelInput.from_ints(tokenizer.encode("The weather today is"))
    params = types.SamplingParams(max_tokens=20, temperature=0.7)
    future = sampling_client.sample(prompt=prompt, sampling_params=params, num_samples=1)
    result = future.result()
    ```

    Multi-processing support:
    This class is picklable, so it can be passed to a separate process/worker to sample. It is also
    safe to pass the same instance of SamplingClient to multiple processes/workers.

    If you are using Tinker SDK with more than one process you should always create SamplingClient from
    the main process and then pass it to the other processes/workers.
    ServiceClient and TrainingClient should always be managed from the main process.

    Subprocess isolation:
    Set ``TINKER_SUBPROCESS_SAMPLING=1`` to run sample() and compute_logprobs() in a dedicated
    subprocess, preventing GIL contention from CPU-heavy user code (grading, environment
    interactions) from stalling networking IO and heartbeats. This is transparent — the same
    API works with or without it.
    """

    def __init__(
        self,
        holder: InternalClientHolder,
        *,
        sampling_session_id: str,
        shadow: bool = False,
        retry_config: RetryConfig | None = None,
        subprocess_sampling: bool | None = None,
    ):
        self.holder = holder

        # The limit on concurrent sampling requests is server-controlled via the
        # client config and always overrides max_connections, even on a
        # caller-provided retry_config.
        retry_config = dataclasses.replace(
            retry_config or RetryConfig(),
            max_connections=holder._client_config.sample_max_concurrent_requests,
        )

        if not holder._client_config.sample_enable_stuck_detection:
            retry_config = dataclasses.replace(retry_config, enable_stuck_detection=False)

        # Create retry handler with the provided configuration
        self.retry_handler = _get_retry_handler(
            sampling_session_id, retry_config=retry_config, telemetry=holder.get_telemetry()
        )

        self.feature_gates = set(os.environ.get("TINKER_FEATURE_GATES", "async_sampling").split(","))

        self._last_queue_state_logged: float = 0

        self._sampling_session_id: str = sampling_session_id

        self._request_id_counter: int = 0
        if shadow:
            # Start request_id_counter at a random high value to avoid collisions
            # with the original client or other unpickled copies
            # We use 1B as the base and mod for uuid because the maximum int value is 2^63-1 and 1B*1B is less than 2^63-1.
            self._request_id_counter = 1_000_000_000 * (int(uuid.uuid4()) % 1_000_000_000 + 1)

        # Subprocess isolation: read env var if not explicitly set
        if subprocess_sampling is None:
            subprocess_sampling = _subprocess_sampling_from_env()
        self._sampling_client_sidecar_handle: SidecarHandle | None = None
        if subprocess_sampling:
            _reject_subprocess_sampling_with_workload_identity(holder)
            from fireworks.training.sdk._core.lib.sidecar import _inside_sidecar

            if not _inside_sidecar:
                self._sampling_client_sidecar_handle = create_sidecar_handle(self)

    @staticmethod
    @capture_exceptions(fatal=True)
    async def _create_impl(
        holder: InternalClientHolder,
        *,
        model_path: str | None,
        base_model: str | None,
        sampling_session_id: str | None,
        retry_config: RetryConfig | None,
    ) -> SamplingClient:
        if _subprocess_sampling_from_env():
            _reject_subprocess_sampling_with_workload_identity(holder)
        if sampling_session_id is None:
            sampling_session_id = await holder._create_sampling_session(model_path=model_path, base_model=base_model)
        return SamplingClient(holder, sampling_session_id=sampling_session_id, retry_config=retry_config)

    @staticmethod
    def create(
        holder: InternalClientHolder,
        *,
        model_path: str | None = None,
        base_model: str | None = None,
        sampling_session_id: str | None = None,
        retry_config: RetryConfig | None = None,
    ) -> APIFuture[SamplingClient]:
        return holder.run_coroutine_threadsafe(
            SamplingClient._create_impl(
                holder,
                model_path=model_path,
                base_model=base_model,
                sampling_session_id=sampling_session_id,
                retry_config=retry_config,
            )
        )

    async def _send_asample_request(
        self,
        request_id: int,
        num_samples: int,
        prompt: types.ModelInput,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool,
        topk_prompt_logprobs: int,
    ):
        try:
            request = types.SampleRequest(
                sampling_session_id=self._sampling_session_id,
                seq_id=request_id,
                num_samples=num_samples,
                prompt=prompt,
                sampling_params=sampling_params,
                prompt_logprobs=include_prompt_logprobs,
                topk_prompt_logprobs=topk_prompt_logprobs,
            )
            with self.holder.aclient(ClientConnectionPoolType.SAMPLE) as client:
                return await client.sampling.asample(
                    request=request,
                    max_retries=0,
                    extra_headers={"X-Tinker-Sampling-Backpressure": "1"},
                )
        except core.APIStatusError as e:
            if e.status_code == 429 or self.holder._should_pause_on_billing(e.status_code, e.message):
                return None
            raise e

    async def _sample_async_impl(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool,
        topk_prompt_logprobs: int = 0,
    ) -> types.SampleResponse:
        estimated_bytes_count = self.holder.estimate_bytes_count_in_model_input(prompt)
        request_id = self._request_id_counter
        self._request_id_counter += 1
        async with self.holder.sample_dispatch_rate_limit(estimated_bytes_count):
            while True:
                if (
                    self.holder._sample_backoff_until is not None
                    and time.monotonic() < self.holder._sample_backoff_until
                ):
                    await asyncio.sleep(1)
                    continue

                untyped_future = await self.holder.execute_with_retries(
                    self._send_asample_request,
                    request_id,
                    num_samples,
                    prompt,
                    sampling_params,
                    include_prompt_logprobs,
                    topk_prompt_logprobs,
                )
                if untyped_future is not None:
                    break
                # Handle backoff
                backoff_duration = 1 if estimated_bytes_count <= 128 * 1024 else 5
                self.holder._sample_backoff_until = time.monotonic() + backoff_duration
                continue

        return await _APIFuture(
            types.SampleResponse,
            self.holder,
            untyped_future,
            request_start_time=time.time(),
            request_type="Sample",
            queue_state_observer=self,
        ).result_async()

    def sample(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool = False,
        topk_prompt_logprobs: int = 0,
    ) -> ConcurrentFuture[types.SampleResponse]:
        """Generate text completions from the model.

        Args:
        - `prompt`: The input tokens as ModelInput
        - `num_samples`: Number of independent samples to generate
        - `sampling_params`: Parameters controlling generation (temperature, max_tokens, etc.)
        - `include_prompt_logprobs`: Whether to include log probabilities for prompt tokens
        - `topk_prompt_logprobs`: Number of top token log probabilities to return per position

        Returns:
        - A `Future` containing the `SampleResponse` with generated text

        Example:
        ```python
        prompt = types.ModelInput.from_ints(tokenizer.encode("The weather today is"))
        params = types.SamplingParams(max_tokens=20, temperature=0.7)
        future = sampling_client.sample(prompt=prompt, sampling_params=params, num_samples=1)
        result = future.result()
        for sample in result.samples:
            print(tokenizer.decode(sample.tokens))
        ```
        """
        if self._sampling_client_sidecar_handle is not None:
            return self._sampling_client_sidecar_handle.submit_rpc(
                _SampleRPC(
                    prompt=prompt,
                    num_samples=num_samples,
                    sampling_params=sampling_params,
                    include_prompt_logprobs=include_prompt_logprobs,
                    topk_prompt_logprobs=topk_prompt_logprobs,
                )
            )

        async def _sample_async():
            return await self._sample_async_impl(
                prompt,
                num_samples,
                sampling_params,
                include_prompt_logprobs,
                topk_prompt_logprobs,
            )

        @capture_exceptions(fatal=True)
        async def _sample_async_with_retries() -> types.SampleResponse:
            return await self.retry_handler.execute(_sample_async)

        @capture_exceptions(fatal=True)
        async def _sample_async_without_retries() -> types.SampleResponse:
            # Reference `self` so it lands in this function's closure;
            # @capture_exceptions discovers the TelemetryProvider via
            # `inspect.getclosurevars(...).nonlocals["self"]`.
            _ = self
            return await _sample_async()

        # TODO make max_tokens a required field
        if self.holder._client_config.sample_no_retries:
            return self.holder.run_coroutine_threadsafe(_sample_async_without_retries()).future()

        return self.holder.run_coroutine_threadsafe(_sample_async_with_retries()).future()

    async def sample_async(
        self,
        prompt: types.ModelInput,
        num_samples: int,
        sampling_params: types.SamplingParams,
        include_prompt_logprobs: bool = False,
        topk_prompt_logprobs: int = 0,
    ) -> types.SampleResponse:
        """Async version of sample."""
        return await AwaitableConcurrentFuture(
            self.sample(
                prompt,
                num_samples,
                sampling_params,
                include_prompt_logprobs,
                topk_prompt_logprobs,
            )
        )

    def compute_logprobs(self, prompt: types.ModelInput) -> ConcurrentFuture[list[float | None]]:
        """Compute log probabilities for prompt tokens.

        Args:
        - `prompt`: The input tokens as ModelInput

        Returns:
        - A `Future` containing a list of log probabilities for each token in the prompt.
            None values indicate tokens where log probabilities couldn't be computed.

        Example:
        ```python
        prompt = types.ModelInput.from_ints(tokenizer.encode("Hello world"))
        future = sampling_client.compute_logprobs(prompt)
        logprobs = future.result()
        for i, logprob in enumerate(logprobs):
            if logprob is not None:
                print(f"Token {i}: logprob = {logprob:.4f}")
        ```
        """
        if self._sampling_client_sidecar_handle is not None:
            return self._sampling_client_sidecar_handle.submit_rpc(_ComputeLogprobsRPC(prompt=prompt))

        async def _compute_logprobs_async() -> list[float | None]:
            sample_res = await self._sample_async_impl(
                prompt,
                num_samples=1,
                sampling_params=types.SamplingParams(max_tokens=1),
                include_prompt_logprobs=True,
            )
            return cast(list[float | None], sample_res.prompt_logprobs)

        @capture_exceptions(fatal=True)
        async def _compute_logprobs_async_with_retries() -> list[float | None]:
            return await self.retry_handler.execute(_compute_logprobs_async)

        return self.holder.run_coroutine_threadsafe(_compute_logprobs_async_with_retries()).future()

    async def compute_logprobs_async(self, prompt: types.ModelInput) -> list[float | None]:
        """Async version of compute_logprobs."""
        return await AwaitableConcurrentFuture(self.compute_logprobs(prompt))

    def get_telemetry(self) -> Telemetry | None:
        return self.holder.get_telemetry()

    def __reduce__(self) -> tuple[Any, tuple[_SamplingClientPickleState]]:
        """Enable pickling of SamplingClient for subprocess use.

        Serializes into a ``_SamplingClientPickleState`` dataclass. The
        ``_sampling_client_sidecar_handle`` handle is deliberately omitted — only a
        bool flag is stored. The unpickled copy creates its own handle via
        the per-process sidecar singleton. Do not add ``__getstate__``
        without preserving this behavior.

        Workload-identity-authenticated clients cannot be pickled because
        subject token providers are not serialized across processes.
        """
        if getattr(self.holder, "_workload_identity_auth", None) is not None:
            raise TypeError(
                "Cannot pickle a workload-identity-authenticated SamplingClient because "
                "subject token providers are not serialized across processes. Configure "
                "workload_identity in the worker process or pass a credential-free sampler handle."
            )
        return (
            _unpickle_sampling_client,
            (
                _SamplingClientPickleState(
                    session_id=self.holder.get_session_id(),
                    sampling_session_id=self._sampling_session_id,
                    constructor_kwargs=self.holder.shadow_kwargs,
                    subprocess_sampling=self._sampling_client_sidecar_handle is not None,
                ),
            ),
        )

    def on_queue_state_change(self, queue_state: QueueState, queue_state_reason: str | None) -> None:
        QUEUE_STATE_LOG_INTERVAL = 60
        if queue_state == QueueState.ACTIVE:
            return
        if time.time() - self._last_queue_state_logged < QUEUE_STATE_LOG_INTERVAL:
            return
        if not queue_state_reason:
            if queue_state == QueueState.PAUSED_RATE_LIMIT:
                queue_state_reason = "concurrent sampler weights limit hit"
            elif queue_state == QueueState.PAUSED_CAPACITY:
                queue_state_reason = "training service is short on capacity; sampling resumes when capacity frees up"
            else:
                queue_state_reason = "unknown"
        self._last_queue_state_logged = time.time()

        logger.warning(f"Sampling is paused for sampler {self._sampling_session_id}. Reason: {queue_state_reason}")


def _unpickle_sampling_client(state: _SamplingClientPickleState) -> SamplingClient:
    """Reconstruct a SamplingClient from pickled state.

    Creates a shadow InternalClientHolder and builds a new SamplingClient.
    Subprocess enablement is handled by the constructor.
    """
    from fireworks.training.sdk._core.lib.internal_client_holder import InternalClientHolder

    holder = InternalClientHolder.get_shadow_holder(state.session_id, state.constructor_kwargs)
    return SamplingClient(
        holder,
        sampling_session_id=state.sampling_session_id,
        shadow=True,
        subprocess_sampling=state.subprocess_sampling,
    )


@lru_cache(maxsize=100)
def _get_retry_handler(
    name: str, retry_config: RetryConfig | None = None, telemetry: Telemetry | None = None
) -> RetryHandler:
    retry_config = retry_config or RetryConfig()
    return RetryHandler(config=retry_config, name=name, telemetry=telemetry)


def _resolve_catalog_tokenizer_id(source: str | None) -> str | None:
    """Map Fireworks catalog model IDs to their reviewed Hugging Face repositories."""
    if not source or Path(source).is_dir():
        return source
    lowered = source.strip().rstrip("/").casefold()
    if lowered == GLM54_MODEL_NAME:
        return GLM54_REPOSITORY
    if lowered == KIMI_K32_FLASH_MODEL_NAME:
        return KIMI_K32_FLASH_REPOSITORY
    return source


@lru_cache(maxsize=32)
def _load_tokenizer_from_model_info(
    model_name: str, tokenizer_id: str | None = None, *, model_arch: str | None = None
) -> PreTrainedTokenizer:
    """Load a tokenizer given a model name and optional tokenizer_id.

    This is a shared helper used by both TrainingClient and SamplingClient.

    Args:
        model_name: The model name (e.g., "Qwen/Qwen3-8B")
        tokenizer_id: Optional explicit tokenizer ID. If None, heuristics are applied.

    Returns:
        The loaded PreTrainedTokenizer
    """
    # lazy: tokenizer dependencies and their compatibility backport are optional.
    from transformers.models.auto.tokenization_auto import AutoTokenizer

    from fireworks.training.sdk.tokenizer_compat import try_load_glm54_tokenizer, patch_duplicate_mistral_regex_kwarg

    patch_duplicate_mistral_regex_kwarg()

    local_model = Path(model_name).is_dir()
    if not local_model:
        model_name = model_name.split(":")[0]
    model_context = None if local_model else model_name

    # FireTitan can report the Fireworks base model as model_name or tokenizer_id.
    if not tokenizer_id and model_context:
        mapped = _resolve_catalog_tokenizer_id(model_context)
        if mapped != model_context:
            tokenizer_id = mapped
    else:
        tokenizer_id = _resolve_catalog_tokenizer_id(tokenizer_id)

    # Use tokenizer_id if provided, otherwise fall back to heuristic logic.
    kwargs = {}
    if tokenizer_id is None:
        # We generally adhere to the huggingface convention of "<org>/<model>" but
        # in some cases we'll deploy variants using the format
        # "<org>/<model>/<variant>". In that case, we want to load the tokenizer
        # using the huggingface convention.
        if local_model:
            tokenizer_id = model_name
        elif model_name.startswith("meta-llama/Llama-3"):
            # Avoid gating of Llama 3 models:
            tokenizer_id = "thinkingmachineslabinc/meta-llama-3-instruct-tokenizer"
        elif model_name.count("/") == 2:
            org, model, _variant = model_name.split("/", 2)
            tokenizer_id = f"{org}/{model}"
        else:
            tokenizer_id = model_name

    if tokenizer_id == "moonshotai/Kimi-K2-Thinking":
        kwargs = {
            "revision": "612681931a8c906ddb349f8ad0f582cb552189cd",
        }

    if tokenizer_id in ("moonshotai/Kimi-K2.5-Text-Only", "moonshotai/Kimi-K2.5"):
        tokenizer_id = "moonshotai/Kimi-K2.5"
        kwargs = {
            "revision": "2426b45b6af0da48d0dcce71bbce6225e5c73adc",
        }

    if tokenizer_id == "moonshotai/Kimi-K2.6":
        tokenizer_id = "moonshotai/Kimi-K2.6"
        kwargs = {
            "revision": "b5aabbfb20227ed42becbf5541dbffd213942c58",
        }

    if (
        is_kimi_k3_k31_model_name(model_context)
        or (local_model and is_kimi_k3_k31_tokenizer_source(model_name, local_files_only=True))
        or model_arch
        in (
            "KimiK3ForConditionalGeneration",
            "KimiK31ForConditionalGeneration",
            "KimiK32FlashForConditionalGeneration",
            "KimiK32FlashForCausalLM",
        )
        or is_kimi_k3_k31_tokenizer_source(tokenizer_id, revision=kwargs.get("revision"))
    ):
        # Recognized reviewed Kimi K3/K3.1 data: build the id-identical fast
        # tokenizer from reviewed installed code. Checkpoint Python (the
        # auto_map TikTokenTokenizer) is never imported.
        # lazy: Kimi native conversion depends on optional tokenizers/transformers.
        from fireworks.training.sdk.kimi.k3 import load_native_tokenizer

        return load_native_tokenizer(tokenizer_id, revision=kwargs.get("revision"))

    independent_code_free_context = (
        is_standard_tokenizer_model_name(model_name)
        or is_standard_tokenizer_model_name(model_arch)
        or is_code_free_model_name(model_context)
        or is_code_free_model_name(model_arch)
        or (local_model and requires_code_free_tokenizer_loading(model_name, local_files_only=True))
    )
    if not independent_code_free_context and (profile := get_k2_profile(tokenizer_id, base_model=model_name)):
        # lazy: only selected K2 profiles need the installed tiktoken reader.
        from fireworks.training.sdk.kimi.k2 import load_k2_tokenizer

        return load_k2_tokenizer(tokenizer_id, revision=kwargs.get("revision"), profile=profile)

    if (
        independent_code_free_context
        or is_code_free_model_name(model_arch)
        or is_standard_tokenizer_model_name(model_name)
        or is_standard_tokenizer_model_name(model_arch)
        or is_standard_tokenizer_model_name(tokenizer_id)
        or model_arch in {"DeepseekV4ForCausalLM", "DeepseekV41ForCausalLM", "DeepseekV41ForConditionalGeneration"}
        or requires_code_free_tokenizer_loading(tokenizer_id, revision=kwargs.get("revision"))
    ):
        # Reviewed DeepSeek V4/V4.1 data ships no remote code; an
        # explicit False resolves the identical tokenizer class and keeps any
        # checkpoint-staged Python inert.
        kwargs["trust_remote_code"] = False

    if any(is_minimax_m2_model_name(name) for name in (model_name, model_arch)) or is_minimax_m2_tokenizer_source(
        tokenizer_id
    ):
        return _load_minimax_tokenizer_json(tokenizer_id, fast=True, **kwargs)

    glm54_tokenizer = try_load_glm54_tokenizer(tokenizer_id)
    if glm54_tokenizer is not None:
        return glm54_tokenizer

    return AutoTokenizer.from_pretrained(tokenizer_id, fast=True, **kwargs)


def _load_minimax_tokenizer_json(tokenizer_id: str, **kwargs: Any) -> PreTrainedTokenizer:
    # lazy: both SDK clients need this optional reader only for selected MiniMax data.
    import transformers
    from transformers.models.auto.tokenization_auto import AutoTokenizer, get_tokenizer_config

    kwargs["trust_remote_code"] = False
    tokenizer_backend = getattr(transformers, "TokenizersBackend", None)
    if tokenizer_backend is None:
        # Preserve each caller's prior installed-code reader and keyword arguments.
        return AutoTokenizer.from_pretrained(tokenizer_id, **kwargs)
    config = get_tokenizer_config(tokenizer_id, **kwargs)
    declared_flags = {key: config[key] for key in ("add_bos_token", "add_eos_token") if key in config}
    tokenizer = tokenizer_backend.from_pretrained(tokenizer_id, **{**declared_flags, **kwargs})
    # The generic installed reader needs no checkpoint-code map on export.
    tokenizer.init_kwargs.pop("auto_map", None)
    return tokenizer
