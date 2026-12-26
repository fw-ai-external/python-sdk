"""Internal client holder for managing native async training clients."""

from __future__ import annotations

import os
import sys
import json
import time
import asyncio
import logging
import weakref
import threading
import traceback
import contextlib
from typing import TYPE_CHECKING, Any, TypeVar, Callable, Awaitable
from contextlib import AbstractContextManager, contextmanager, asynccontextmanager
from collections.abc import Coroutine, Generator
from concurrent.futures import Future as ConcurrentFuture

import httpx

from fireworks.training.sdk import types
from fireworks.training.sdk._wire import codec as wire_codec, transport as wire, training_v2_pb2 as wire_pb
from fireworks.training.sdk.errors import parse_retry_after, _FreeTierRateLimitNotice
from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient, resolve_training_base_url
from fireworks.training.sdk._core._version import PROTOCOL_CLIENT_VERSION as sdk_version
from fireworks.training.sdk._core._constants import DEFAULT_TIMEOUT
from fireworks.training.sdk._core._exceptions import TrainingError, APIStatusError, APIConnectionError
from fireworks.training.sdk._wire.negotiation import WireState
from fireworks.training.sdk._core.lib._jwt_auth import JwtAuthProvider
from fireworks.training.sdk._core.lib.telemetry import Telemetry, is_user_error, init_telemetry
from fireworks.training.sdk._core.lib.telemetry_provider import TelemetryProvider
from fireworks.training.sdk._core.lib._auth_token_provider import (
    AuthTokenProvider,
    ApiKeyAuthProvider,
    WorkloadIdentityAuthProvider,
    resolve_api_key,
    resolve_auth_provider,
    resolve_workload_identity_auth,
)

if TYPE_CHECKING:
    from fireworks.lib.workload_identity import WorkloadIdentity, WorkloadIdentityAuth
from fireworks.training.sdk._core.lib.async_client_provider import AsyncTrainingClientProvider
from fireworks.training.sdk._core.lib.client_connection_pool_type import ClientConnectionPoolType
from fireworks.training.sdk._core.lib.public_interfaces.api_future import AwaitableConcurrentFuture

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_REQUESTS_PER_HTTPX_CLIENT = 50
MAX_CONNECTION_ERROR_RETRIES = 16
CHECKPOINT_SAMPLING_SESSION_READ_TIMEOUT_S = 150.0

BILLING_EXCEPTION_LOGGING_INTERVAL_SEC = 60
BILLING_EXCEPTION_RESET_DURATION_SEC = 60 * 5
SESSION_HEARTBEAT_PERIOD_SEC = 10
SESSION_MISSED_HEARTBEAT_WARNING_THRESHOLD_SEC = 60 * 2
_TERMINAL_HEARTBEAT_STATUS_CODES = frozenset({404, 410, 499})
_CLOSE_FUTURE_DRAIN_TIMEOUT_SEC = 2.0
_EXECUTE_WITH_RETRIES_MAX_RETRY_AFTER_SEC = 60.0


class ClientConnectionPool:
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        max_requests_per_client: int,
        constructor_kwargs: dict[str, Any],
    ):
        self._loop = loop
        self._max_requests_per_client = max_requests_per_client
        self._constructor_kwargs = constructor_kwargs
        self._clients: list[AsyncTrainingHTTPClient] = []
        self._retired_clients: list[AsyncTrainingHTTPClient] = []
        self._closed = False
        self._client_active_refcount: list[int] = []
        self._connection_error_retries_remaining: int = MAX_CONNECTION_ERROR_RETRIES

    @contextmanager
    def aclient(self) -> Generator[AsyncTrainingHTTPClient, None, None]:
        assert _current_loop() is self._loop, "Training HTTP client called from incorrect event loop"
        if self._closed:
            raise RuntimeError("Training HTTP connection pool is closed")
        client_idx = -1
        for i, ref_count in enumerate(self._client_active_refcount):
            if ref_count < self._max_requests_per_client:
                client_idx = i
                break
        if client_idx == -1:
            self._clients.append(AsyncTrainingHTTPClient(**self._constructor_kwargs))
            client_idx = len(self._clients) - 1
            self._client_active_refcount.append(0)

        self._client_active_refcount[client_idx] += 1
        try:
            yield self._clients[client_idx]
            if self._connection_error_retries_remaining < MAX_CONNECTION_ERROR_RETRIES:
                self._connection_error_retries_remaining += 1
        except APIStatusError as e:
            # This indicates request rejected by Cloudflare. Reset the connection and retry
            if e.status_code == 400 and e.response.headers.get("content-length", "0") == "0":
                # Ensure a new connection gets opened
                self._retired_clients.append(self._clients[client_idx])
                self._clients[client_idx] = AsyncTrainingHTTPClient(**self._constructor_kwargs)
                if self._connection_error_retries_remaining > 0:
                    self._connection_error_retries_remaining -= 1
                    raise APIConnectionError(request=e.request) from e
            raise e
        finally:
            self._client_active_refcount[client_idx] -= 1

    async def close(self) -> None:
        self._closed = True
        clients = [*self._clients, *self._retired_clients]
        self._clients = []
        self._retired_clients = []
        results = await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("Failed to close a training HTTP connection: %s", result)


class InternalClientHolderThreadSingleton:
    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started: bool = False
        self._lifecycle_lock: threading.Lock = threading.Lock()

    def _ensure_started(self):
        if self._started:
            return

        with self._lifecycle_lock:
            if self._started:
                return
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._background_thread_func, daemon=True)
            self._thread.start()
            self._started = True

    def _background_thread_func(self):
        assert self._loop is not None, "Loop must not be None"
        self._loop.run_forever()

    def _set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Inject an external event loop (e.g. the sidecar subprocess loop).

        Must be called before any InternalClientHolder is created.
        Prevents _ensure_started from spawning a background thread — the
        caller's loop is used directly.
        """
        with self._lifecycle_lock:
            if self._started:
                raise RuntimeError("Cannot set_loop after singleton has started")
            self._loop = loop
            self._started = True  # prevent _ensure_started from creating a thread

    def get_loop(self) -> asyncio.AbstractEventLoop:
        self._ensure_started()
        assert self._loop is not None, "Loop must not be None"
        return self._loop


_internal_client_holder_thread_singleton = InternalClientHolderThreadSingleton()


class _ShadowHolderSingleton:
    """Singleton to cache shadow InternalClientHolders by constructor args."""

    def __init__(self):
        self._lock: threading.Lock = threading.Lock()
        # Key is (session_id, json-serialized kwargs)
        self._cache: dict[tuple[str, str], weakref.ref[InternalClientHolder]] = {}

    def get_or_create(self, session_id: str, kwargs: dict[str, Any]) -> InternalClientHolder:
        key = (session_id, json.dumps(kwargs, sort_keys=True))
        with self._lock:
            if key in self._cache:
                holder = self._cache[key]()
                if holder is not None:
                    return holder
            holder = InternalClientHolder(session_id=session_id, **kwargs)
            self._cache[key] = weakref.ref(holder)
            return holder


_shadow_holder_singleton = _ShadowHolderSingleton()


class BytesSemaphore:
    def __init__(self, max_bytes: int):
        self._bytes: int = max_bytes
        self._condition: asyncio.Condition = asyncio.Condition()
        self._release_task: asyncio.Task[None] | None = None

    async def _release(self):
        async with self._condition:
            self._condition.notify_all()

    @asynccontextmanager
    async def acquire(self, bytes: int):
        async with self._condition:
            while self._bytes < 0:
                await self._condition.wait()
        self._bytes -= bytes

        try:
            yield
        finally:
            self._bytes += bytes
            # Make sure the release task is never cancelled.
            self._release_task = asyncio.create_task(self._release())


class InternalClientHolder(AsyncTrainingClientProvider, TelemetryProvider):
    def __init__(
        self,
        user_metadata: dict[str, str] | None = None,
        project_id: str | None = None,
        *,
        session_id: str | None = None,
        api_key: str | None = None,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        _client_config: dict[str, str | int | bool] | None = None,
        _jwt_auth_seed: str | None = None,
        _skip_session: bool = False,
        _reserved_session: bool = False,
        **kwargs: Any,
    ) -> None:
        if _reserved_session and (session_id is None or _skip_session):
            raise ValueError("A reserved session requires an explicit session_id and cannot skip session setup")
        if api_key is not None and workload_identity is not None:
            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        # Resolve from env now so shadow_kwargs carries the actual credential
        # across pickle boundaries (workers may not have the env var set).
        self._workload_identity_auth: WorkloadIdentityAuth | None = None
        wif_provider: WorkloadIdentityAuthProvider | None = None
        if workload_identity is not None:
            self._api_key: str | None = None
            resolved_base_url = resolve_training_base_url(kwargs.get("base_url"))
            self._workload_identity_auth = resolve_workload_identity_auth(
                workload_identity,
                base_url=resolved_base_url,
            )
            wif_provider = WorkloadIdentityAuthProvider(self._workload_identity_auth)
        else:
            self._api_key = resolve_api_key(api_key)
        self._constructor_kwargs = dict(kwargs)
        # Not in _constructor_kwargs: those are JSON-serialized for shadow holders.
        self._free_tier_rate_limit_notice = _FreeTierRateLimitNotice()
        self._loop: asyncio.AbstractEventLoop = _internal_client_holder_thread_singleton.get_loop()
        self._closed = False
        self._transport_closed = False
        self._active_api_futures_lock: threading.Lock = threading.Lock()
        self._active_api_futures: set[ConcurrentFuture[Any]] = set()
        self._active_api_tasks: set[asyncio.Task[Any]] = set()
        self._client_pools: dict[ClientConnectionPoolType, ClientConnectionPool] = {}
        self._auxiliary_pools: list[ClientConnectionPool] = []
        self._sample_backoff_until: float | None = None
        self._sample_dispatch_semaphore: asyncio.Semaphore = asyncio.Semaphore(400)
        self._sample_dispatch_throttled_semaphore: asyncio.Semaphore = asyncio.Semaphore(10)
        # Created losses by LossHandle.key; concurrent creators share one pending future.
        self._custom_loss_keys: dict[str, ConcurrentFuture[types.LossHandle]] = {}
        self._custom_loss_seq_counter = 0
        self._training_client_lock: threading.Lock = threading.Lock()
        self._telemetry: Telemetry | None = None
        # One endpoint, one Training API version. A dedicated endpoint is one
        # trainer, so its models share this choice; the serverless gateway
        # routes each model separately, so each model negotiates its own.
        self._serverless = _is_serverless_url(kwargs.get("base_url"))
        self._wire_state = WireState("Training session endpoint")

        # Fetch server-side client config before any server contact so that
        # flags are available for subsequent setup steps.  Shadow holders
        # receive the config via kwargs to avoid a redundant fetch (and
        # potential deadlock on the event loop thread).
        if _client_config is not None:
            self._client_config = types.ClientConfigResponse.model_validate(_client_config)
        else:
            self._assert_not_on_event_loop("fetch client config")
            config_auth = wif_provider if wif_provider is not None else resolve_auth_provider(self._api_key, enforce_cmd=False)
            self._client_config = self.run_coroutine_threadsafe(self._fetch_client_config(config_auth)).result()

        # Hand the resolved feature flags to every training HTTP client, so that they can
        # customize their behavior based on the flags.
        self._constructor_kwargs["_client_config"] = self._client_config

        self._sample_dispatch_bytes_semaphore: BytesSemaphore = BytesSemaphore(
            self._client_config.sample_dispatch_bytes_semaphore_size
        )
        self._inflight_response_bytes_semaphore: BytesSemaphore = BytesSemaphore(
            self._client_config.inflight_response_bytes_semaphore_size
        )

        if not self._client_config.pjwt_auth_enabled:
            # Without JWT exchange, only API keys are accepted by the server.
            # Replace any cmd-based provider with a plain API key provider.
            if wif_provider is not None:
                self._default_auth: AuthTokenProvider = wif_provider
            else:
                self._default_auth = ApiKeyAuthProvider(api_key=self._api_key)
        else:
            # Create a dedicated pool for JWT exchange with the appropriate
            # credential provider.  The lambda captures the pool so it stays alive.
            use_cmd = self._client_config.credential_default_source == "credential_cmd"
            auth_pool_auth = wif_provider if wif_provider is not None else resolve_auth_provider(self._api_key, use_cmd)
            auth_kwargs = {**self._constructor_kwargs, "_auth": auth_pool_auth}
            auth_pool = ClientConnectionPool(self.get_loop(), 1, auth_kwargs)
            self._auxiliary_pools.append(auth_pool)
            auth_aclient = lambda: auth_pool.aclient()  # noqa: E731
            self._default_auth = JwtAuthProvider(auth_aclient, seed_token=_jwt_auth_seed)
            if _jwt_auth_seed:
                # Shadow holder: start refresh in background, don't block.
                self.run_coroutine_threadsafe(self._default_auth.init())
            else:
                # Primary holder: must have a valid JWT before proceeding.
                self._assert_not_on_event_loop("exchange JWT")
                self.run_coroutine_threadsafe(
                    self.execute_with_retries(self._default_auth.init, max_retries=0)
                ).result()

        if _skip_session:
            # Session-less mode: used for raw REST clients (e.g. weights-info
            # lookups under a different token) that never need a session. We skip
            # session creation entirely, so a read-only Default project in the
            # token's org cannot block construction. Auth is already set up above,
            # which is all a REST read needs.
            self._session_id: str | None = None
            self._training_client_counter: int | None = None
            self._sampling_client_counter: int | None = None
        elif session_id is not None:
            # Only the validated reservation factory may start fresh counters.
            # Ordinary shadow holders cannot create new clients.
            self._session_id = session_id
            self._training_client_counter = 0 if _reserved_session else None
            self._sampling_client_counter = 0 if _reserved_session else None
        else:
            # Normal mode: create new session.
            self._assert_not_on_event_loop("create a new session")
            self._session_id = self.run_coroutine_threadsafe(
                self._create_session(user_metadata=user_metadata, project_id=project_id)
            ).result()
            self._training_client_counter = 0
            self._sampling_client_counter = 0

        if _skip_session:
            self._session_heartbeat_task: asyncio.Task[None] | None = None
            self._telemetry: Telemetry | None = None
        else:
            assert self._session_id is not None
            if self._loop.is_running() and _current_loop() is self._loop:
                # Already on the event loop thread — .result() would deadlock.
                # Create the heartbeat task directly instead of via run_coroutine_threadsafe.
                self._session_heartbeat_task = asyncio.create_task(self._session_heartbeat(self._session_id))
            else:
                self._session_heartbeat_task = self.run_coroutine_threadsafe(self._start_heartbeat()).result()
            self._telemetry = init_telemetry(self, session_id=self._session_id)

        self._first_billing_exception_time: float | None = None
        self._last_logged_billing_exception_time: float | None = None

    def _should_pause_on_billing(self, status_code: int, detail: str) -> bool:
        """Return True when status_code is 402 and we're still inside the
        max-pause window. Caller is expected to `await asyncio.sleep(...)`
        and retry without emitting telemetry when this returns True.
        Returns False once the pause window has been exceeded so the caller
        falls through to the normal fatal-error dispatch.
        """
        if status_code != 402:
            return False

        now = time.monotonic()

        # If we haven't seen a billing exception in a while, assume this is a new incident
        if (
            self._last_logged_billing_exception_time is not None
            and now - self._last_logged_billing_exception_time > BILLING_EXCEPTION_RESET_DURATION_SEC
        ):
            self._first_billing_exception_time = None
            self._last_logged_billing_exception_time = None

        if (
            self._first_billing_exception_time
            and now - self._first_billing_exception_time > self._client_config.billing_exception_max_pause_duration_sec
        ):
            logger.error(
                f"The job was paused due to billing status for {now - self._first_billing_exception_time} seconds. This has been happening for too long. Aborting."
            )
            return False

        if (
            not self._last_logged_billing_exception_time
            or now - self._last_logged_billing_exception_time > BILLING_EXCEPTION_LOGGING_INTERVAL_SEC
        ):
            self._last_logged_billing_exception_time = now
            logger.warning(f"The job is paused due to billing status. Error: {detail}")

        if self._first_billing_exception_time is None:
            self._first_billing_exception_time = now

        return True

    @classmethod
    def get_shadow_holder(cls, session_id: str, kwargs: dict[str, Any]) -> InternalClientHolder:
        """Get or create a shadow holder from the singleton cache."""
        return _shadow_holder_singleton.get_or_create(session_id, kwargs)

    def _assert_not_on_event_loop(self, action: str) -> None:
        """Raise if called from the event loop thread (would deadlock on .result())."""
        if self._loop.is_running() and _current_loop() is self._loop:
            raise RuntimeError(
                f"Cannot {action} from the event loop thread. Use session_id= to create a shadow holder instead."
            )

    @property
    def shadow_kwargs(self) -> dict[str, Any]:
        """Constructor kwargs for shadow holders, including cached server config and JWT seed."""
        result = {
            **self._constructor_kwargs,
            "api_key": self._api_key,
            "_client_config": self._client_config.model_dump(),
        }
        if isinstance(self._default_auth, JwtAuthProvider):
            result["_jwt_auth_seed"] = self._default_auth._token
        return result

    @asynccontextmanager
    async def _sample_dispatch_count_rate_limit(self):
        async with self._sample_dispatch_semaphore:
            yield

    @asynccontextmanager
    async def _sample_dispatch_count_throttled_rate_limit(self):
        async with self._sample_dispatch_throttled_semaphore:
            yield

    def _sample_backoff_requested_recently(self) -> bool:
        return self._sample_backoff_until is not None and time.monotonic() - self._sample_backoff_until < 10

    @asynccontextmanager
    async def _sample_dispatch_bytes_rate_limit(self, bytes: int):
        if self._sample_backoff_requested_recently():
            # Rate limit more aggressively if we received backoff response recently
            bytes *= 20
        async with self._sample_dispatch_bytes_semaphore.acquire(bytes):
            yield

    @asynccontextmanager
    async def sample_dispatch_rate_limit(self, estimated_bytes_count: int):
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(self._sample_dispatch_count_rate_limit())
            if self._sample_backoff_requested_recently():
                await stack.enter_async_context(self._sample_dispatch_count_throttled_rate_limit())
            await stack.enter_async_context(self._sample_dispatch_bytes_rate_limit(estimated_bytes_count))

            yield

    async def _session_heartbeat(self, session_id: str):
        last_heartbeat_time = time.monotonic()
        while True:
            await asyncio.sleep(SESSION_HEARTBEAT_PERIOD_SEC)
            if self._closed or self._transport_closed:
                return

            last_exception: str | None = None
            try:
                with self.aclient(ClientConnectionPoolType.SESSION) as client:

                    async def v1() -> Any:
                        return await client.service.session_heartbeat(session_id=session_id, max_retries=0, timeout=10)

                    async def v2() -> Any:
                        return await wire.call(
                            client,
                            "session_heartbeat",
                            wire_pb.SessionHeartbeatRequest(),
                            wire_pb.SessionHeartbeatResponse,
                            session_id=session_id,
                            max_retries=0,
                            timeout=10,
                        )

                    await self._wire_state.call(v1, v2)
                last_heartbeat_time = time.monotonic()
            except APIStatusError as e:
                if e.status_code in _TERMINAL_HEARTBEAT_STATUS_CODES:
                    logger.warning(
                        "Stopping session heartbeat for session %s after terminal HTTP %d: %s",
                        session_id,
                        e.status_code,
                        e,
                    )
                    return
                last_exception = f"{type(e).__name__}: {str(e)}"
            except Exception as e:
                if self._closed or self._transport_closed:
                    return
                last_exception = f"{type(e).__name__}: {str(e)}"
            if time.monotonic() - last_heartbeat_time > SESSION_MISSED_HEARTBEAT_WARNING_THRESHOLD_SEC:
                logger.warning(
                    f"Session heartbeat failed for {time.monotonic() - last_heartbeat_time} seconds for session {session_id}. Last exception: {last_exception}.\n"
                    + "Your connection may be unreliable or Tinker is down. If this persists, the session will be terminated."
                )

    async def _create_sampling_session(self, model_path: str | None = None, base_model: str | None = None) -> str:
        if model_path and not model_path.startswith("tinker://"):
            raise ValueError("model_path must start with 'tinker://'")
        # _create_sampling_session can only be called via a ServiceClient.
        # ServiceClient will never have a shadow holder, so we can safely assert.
        assert self._sampling_client_counter is not None
        assert self._session_id is not None
        sampling_session_seq_id = self._sampling_client_counter
        self._sampling_client_counter += 1
        with self.aclient(ClientConnectionPoolType.SESSION) as client:
            request = types.CreateSamplingSessionRequest(
                session_id=self._session_id,
                sampling_session_seq_id=sampling_session_seq_id,
                model_path=model_path,
                base_model=base_model,
            )
            timeout = client.timeout
            if model_path is not None and timeout == DEFAULT_TIMEOUT:
                # The serverless rollout host can wait 120s for checkpoint readiness.
                timeout = httpx.Timeout(
                    **{**DEFAULT_TIMEOUT.as_dict(), "read": CHECKPOINT_SAMPLING_SESSION_READ_TIMEOUT_S}
                )
            result = await client.service.create_sampling_session(request=request, timeout=timeout)
            return result.sampling_session_id

    async def _start_heartbeat(self) -> asyncio.Task[None]:
        """Start the session heartbeat task."""
        assert self._session_id is not None
        return asyncio.create_task(self._session_heartbeat(self._session_id))

    async def _fetch_client_config(self, auth: AuthTokenProvider) -> types.ClientConfigResponse:
        """Call /api/v1/client/config and return server feature flags.

        Creates a one-off connection pool with the given auth, pinned to
        httpx's default transport (no pyqwest) so the kill-switch in
        ClientConfigResponse.use_pyqwest_transport is always reachable, even
        if pyqwest itself is broken. Retries transient failures via
        execute_with_retries.
        """
        pool = self._create_client_connection_pool(
            max_requests_per_client=1,
            auth=auth,
            client_config=types.ClientConfigResponse(use_pyqwest_transport=False),
        )

        async def _once() -> types.ClientConfigResponse:
            with pool.aclient() as client:
                return await client.service.client_config(
                    request=types.ClientConfigRequest(sdk_version=sdk_version),
                    max_retries=0,
                )

        self._auxiliary_pools.append(pool)
        return await self.execute_with_retries(_once)

    async def _create_session(
        self,
        user_metadata: dict[str, str] | None = None,
        project_id: str | None = None,
    ) -> str:
        if (tags_str := os.environ.get("TINKER_TAGS")) is not None:
            tags: set[str] = set(tags_str.split(","))
        else:
            tags = set()

        async def v1() -> types.CreateSessionResponse:
            with self.aclient(ClientConnectionPoolType.SESSION) as client:
                request = types.CreateSessionRequest(
                    tags=list(tags),
                    user_metadata=user_metadata or {},
                    sdk_version=sdk_version,
                    project_id=project_id,
                )
                return await client.service.create_session(request=request)

        async def v2() -> types.CreateSessionResponse:
            request = wire_codec.encode_create_session(
                tags=list(tags), user_metadata=user_metadata, sdk_version=sdk_version, project_id=project_id
            )
            with self.aclient(ClientConnectionPoolType.SESSION) as client:
                response, _ = await wire.call(client, "create_session", request, wire_pb.CreateSessionResponse)
            return wire_codec.decode_create_session(response)

        result = await self._wire_state.negotiate(v1, v2)
        if result.info_message:
            logger.info(result.info_message)
        if result.warning_message:
            logger.warning(result.warning_message)
        if result.error_message:
            logger.error(result.error_message)
        return result.session_id

    def _create_client_connection_pool(
        self,
        max_requests_per_client: int,
        auth: AuthTokenProvider,
        *,
        client_config: types.ClientConfigResponse | None = None,
    ) -> ClientConnectionPool:
        kwargs = {
            **self._constructor_kwargs,
            "_auth": auth,
            "_free_tier_rate_limit_notice": self._free_tier_rate_limit_notice,
        }
        if client_config is not None:
            kwargs["_client_config"] = client_config
        return ClientConnectionPool(self.get_loop(), max_requests_per_client, kwargs)

    def _get_client_connection_pool(self, client_pool_type: ClientConnectionPoolType) -> ClientConnectionPool:
        if self._transport_closed:
            raise RuntimeError("Training service is closed")
        if client_pool_type not in self._client_pools:
            max_requests_per_client = (
                1 if client_pool_type == ClientConnectionPoolType.TRAIN else MAX_REQUESTS_PER_HTTPX_CLIENT
            )
            client_config = (
                types.ClientConfigResponse(use_pyqwest_transport=False)
                if client_pool_type == ClientConnectionPoolType.CHECKPOINT_ARCHIVE_URL
                else None
            )
            self._client_pools[client_pool_type] = self._create_client_connection_pool(
                max_requests_per_client=max_requests_per_client,
                auth=self._default_auth,
                client_config=client_config,
            )
        return self._client_pools[client_pool_type]

    @property
    def session_wire_state(self) -> WireState:
        state = getattr(self, "_wire_state", None)
        if state is None:
            # Holders built without __init__ (tests, pickles) negotiate on first use.
            state = self._wire_state = WireState("Training session endpoint")
        return state

    def model_wire_state(self) -> WireState:
        """Wire state for a model created on this endpoint."""
        if getattr(self, "_serverless", False):
            return WireState("Serverless training model")
        return self.session_wire_state

    def _register_custom_loss(self, handle: types.LossHandle) -> tuple[ConcurrentFuture[types.LossHandle], bool]:
        """Return this graph's future in the session and whether the caller must upload it."""
        key = handle.key
        with self._training_client_lock:
            existing = self._custom_loss_keys.get(key)
            if existing is not None and not existing.cancelled():
                return existing, False
            future: ConcurrentFuture[types.LossHandle] = ConcurrentFuture()
            self._custom_loss_keys[key] = future
            return future, True

    def _unregister_custom_loss(self, future: ConcurrentFuture[types.LossHandle], handle: types.LossHandle) -> None:
        """Release a failed reservation unless a reset already replaced it."""
        with self._training_client_lock:
            if self._custom_loss_keys.get(handle.key) is future:
                self._custom_loss_keys.pop(handle.key)

    def _clear_custom_losses(self) -> None:
        """Forget cached losses when the trainer may have reset its session registry.

        Only the local dedup cache is cleared: existing handles stay usable, and the
        trainer rejects a loss_id it no longer knows. An upload still in flight
        resolves its own future, which is no longer in the cache, so it cannot
        repopulate it.
        """
        with self._training_client_lock:
            self._custom_loss_keys.clear()

    def allocate_custom_loss_seq_id(self) -> int:
        with self._training_client_lock:
            seq_id = self._custom_loss_seq_counter
            self._custom_loss_seq_counter += 1
            return seq_id

    def get_session_id(self) -> str:
        assert self._session_id is not None, "session_id is unavailable on a session-less client (REST-only)"
        return self._session_id

    def get_client_config(self) -> types.ClientConfigResponse:
        return self._client_config

    def get_training_client_id(self) -> int:
        # get_training_client_id can only be called via a ServiceClient.
        # ServiceClient will never have a shadow holder, so we can safely assert.
        assert self._training_client_counter is not None
        with self._training_client_lock:
            training_client_id = self._training_client_counter
            self._training_client_counter += 1
            return training_client_id

    def aclient(self, client_pool_type: ClientConnectionPoolType) -> AbstractContextManager[AsyncTrainingHTTPClient]:
        return self._get_client_connection_pool(client_pool_type).aclient()

    def get_loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def get_telemetry(self) -> Telemetry | None:
        return self._telemetry

    def run_coroutine_threadsafe(
        self,
        coro: Coroutine[Any, Any, T],
    ) -> AwaitableConcurrentFuture[T]:
        return AwaitableConcurrentFuture(asyncio.run_coroutine_threadsafe(coro, self.get_loop()))

    def _start_tracked_api_future(self, coro: Coroutine[Any, Any, T]) -> AwaitableConcurrentFuture[T]:
        """Run an _APIFuture polling coroutine and track both its future and asyncio task for close()."""
        tasks = getattr(self, "_active_api_tasks", None)

        async def _tracked() -> T:
            task = asyncio.current_task()
            if tasks is not None and task is not None:
                tasks.add(task)
            try:
                return await coro
            finally:
                if tasks is not None and task is not None:
                    tasks.discard(task)

        future = self.run_coroutine_threadsafe(_tracked())
        self._track_api_future(future.future())
        return future

    def _track_api_future(self, future: ConcurrentFuture[Any]) -> None:
        """Track an active _APIFuture polling task so close() cancels it cleanly."""
        lock = getattr(self, "_active_api_futures_lock", None)
        if lock is None:
            return
        with lock:
            if self._closed:
                if not self._loop.is_closed():
                    future.cancel()
                return
            self._active_api_futures.add(future)

        def _discard(done: ConcurrentFuture[Any]) -> None:
            with lock:
                self._active_api_futures.discard(done)

        future.add_done_callback(_discard)

    def close(self) -> None:
        lock = getattr(self, "_active_api_futures_lock", None)
        active_futures: list[ConcurrentFuture[Any]] = []
        if lock is not None:
            with lock:
                if getattr(self, "_closed", True):
                    return
                self._closed = True
                active_futures = list(self._active_api_futures)
                self._active_api_futures.clear()
        else:
            if getattr(self, "_closed", True):
                return
            self._closed = True
        if not self._loop.is_closed():
            for future in active_futures:
                future.cancel()
        task = getattr(self, "_session_heartbeat_task", None)
        if task is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(task.cancel)
        if telemetry := getattr(self, "_telemetry", None):
            if self._loop.is_closed():
                return
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            try:
                # Waiting on our own loop would prevent the flush from running.
                if running_loop is not self._loop:
                    telemetry._trigger_flush()
                    telemetry._wait_until_drained_sync()
            except Exception:
                logger.warning("Failed to drain training telemetry during close")
            finally:
                telemetry.stop()

        if not self._loop.is_closed():

            async def close_pools() -> None:
                tasks = list(getattr(self, "_active_api_tasks", ()))
                for active_task in tasks:
                    if not active_task.done() and active_task.cancelling() == 0:
                        active_task.cancel()
                if tasks:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            asyncio.gather(*tasks, return_exceptions=True),
                            timeout=_CLOSE_FUTURE_DRAIN_TIMEOUT_SEC,
                        )
                auth = getattr(self, "_default_auth", None)
                if isinstance(auth, JwtAuthProvider):
                    await auth.close()
                self._transport_closed = True
                pools = [*getattr(self, "_client_pools", {}).values(), *getattr(self, "_auxiliary_pools", [])]
                await asyncio.gather(*(pool.close() for pool in pools))

            shutdown = self.run_coroutine_threadsafe(close_pools())
            if _current_loop() is not self._loop:
                try:
                    shutdown.result(timeout=5)
                except Exception:
                    logger.warning("Training HTTP connection shutdown did not finish within the close timeout")

    def __del__(self) -> None:
        if getattr(self, "_closed", True) or sys is None or sys.is_finalizing():
            return
        with contextlib.suppress(Exception):
            self.close()

    @staticmethod
    def _is_retryable_status_code(status_code: int) -> bool:
        return status_code in (408, 409, 429) or (500 <= status_code < 600)

    @staticmethod
    def _is_retryable_exception(exception: Exception) -> bool:
        RETRYABLE_EXCEPTIONS = (
            asyncio.TimeoutError,
            APIConnectionError,
            httpx.TimeoutException,
        )
        if isinstance(exception, RETRYABLE_EXCEPTIONS):
            return True
        if isinstance(exception, APIStatusError):
            return InternalClientHolder._is_retryable_status_code(exception.status_code)
        return False

    async def execute_with_retries(self, func: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        MAX_WAIT_TIME = 60 * 5
        start_time = time.time()
        attempt_count = 0
        while True:
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                if isinstance(e, APIStatusError) and self._should_pause_on_billing(e.status_code, e.message):
                    await asyncio.sleep(5)
                    continue
                is_retryable = self._is_retryable_exception(e)
                user_error = is_user_error(e)
                current_time = time.time()
                elapsed_time = current_time - start_time
                if telemetry := self.get_telemetry():
                    telemetry.log(
                        "InternalClientHolder.execute_with_retries.exception",
                        event_data={
                            "func": getattr(func, "__qualname__", getattr(func, "__name__", type(func).__name__)),
                            "exception": str(e),
                            "exception_type": type(e).__name__,
                            "exception_stack": (
                                "".join(traceback.format_exception(type(e), e, e.__traceback__))
                                if e.__traceback__
                                else None
                            ),
                            "status_code": getattr(e, "status_code", None),
                            "is_retryable": is_retryable,
                            "is_user_error": user_error,
                            "attempt_count": attempt_count,
                            "start_time": start_time,
                            "current_time": current_time,
                            "elapsed_time": elapsed_time,
                        },
                        severity="WARNING" if is_retryable or user_error else "ERROR",
                    )
                if is_retryable and elapsed_time < MAX_WAIT_TIME:
                    # Apply exponential backoff
                    time_to_wait = float(min(2**attempt_count, 30))
                    if isinstance(e, APIStatusError):
                        retry_after = parse_retry_after(e.response)
                        if retry_after is not None:
                            time_to_wait = max(
                                time_to_wait, min(retry_after, _EXECUTE_WITH_RETRIES_MAX_RETRY_AFTER_SEC)
                            )
                    attempt_count += 1
                    # Don't wait too long if we're almost at the max wait time
                    time_to_wait = min(time_to_wait, max(0.0, start_time + MAX_WAIT_TIME - current_time))
                    await asyncio.sleep(time_to_wait)
                    continue

                raise e

    def estimate_bytes_count_in_chunk(self, chunk: types.ModelInputChunk) -> int:
        if isinstance(chunk, types.DmelChunk):
            return len(chunk.dmel)
        if isinstance(chunk, types.ImageChunk):
            return len(chunk.data)
        if isinstance(chunk, types.ImageAssetPointerChunk):
            return len(chunk.location)
        return chunk.length * 10

    def estimate_bytes_count_in_model_input(self, model_input: types.ModelInput) -> int:
        return sum(self.estimate_bytes_count_in_chunk(chunk) for chunk in model_input.chunks)


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _is_serverless_url(base_url: Any) -> bool:
    path = httpx.URL(str(resolve_training_base_url(base_url))).path.rstrip("/")
    return path.endswith("/training/v1/serverless")
