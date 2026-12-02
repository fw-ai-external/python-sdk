"""Agent-environment-local OpenAI-compatible sidecar for TITO trajectories."""

from __future__ import annotations

import json
import stat
import time
import uuid
import socket
import asyncio
import secrets
import ipaddress
from typing import Any, Mapping, Callable
from pathlib import Path
from collections import OrderedDict

from fireworks.training.sdk.sampling import DeploymentSampler
from fireworks.training.sdk.tito._types import (
    TITOError,
    TITORenderer,
    TITOCallResult,
    TITOPromptMode,
    TITOChatRequest,
    TITOClassification,
    TrajectoryDriftPolicy,
    TITOTrajectoryArtifact,
    TITOTrajectoryEndpoint,
    _canonical_bytes,
)
from fireworks.training.sdk.tito._engine import (
    TITOEventObserver,
    TITOTrajectoryEngine,
    _TrajectoryCore,
    _ExactTokenSampler,
)
from fireworks.training.sdk.tito._failure_trace import (
    TITOFailureTraceConfig,
    _dump_failure_trace,
    _FailureTraceRecorder,
)
from fireworks.training.sdk.tito._native_runtime import require_native

_FORBIDDEN_AFFINITY_HEADERS = frozenset({"x-multi-turn-session-id", "x-session-affinity"})
_REQUEST_LOCAL_HEADERS = frozenset({"authorization", "x-api-key", "x-fireworks-session-id"})
_TERMINAL_ENGINE_LIMIT = 4096
_RUNTIME_MODULES = (
    "__init__.py",
    "_rest_client.py",
    "_sse.py",
    "concurrency.py",
    "errors.py",
    "routing.py",
    "sampling.py",
    "sampling_observability.py",
    "tito_debug.py",
    "tito/__init__.py",
    "tito/_artifact.py",
    "tito/_engine.py",
    "tito/_failure_trace.py",
    "tito/_native_runtime.py",
    "tito/_sidecar.py",
    "tito/_types.py",
)


class TITOSidecar:
    """Environment-scoped runtime, bound to loopback unless explicitly configured.

    ``bind_address`` must be a specific IPv4 or IPv6 address on this host.
    A Docker bridge gateway permits isolated containers to reach a host-side
    runtime without host networking. Network isolation/firewall rules remain
    the caller's responsibility; trajectory credentials are still required.

    ``on_chat_outcome`` receives the response's SDK error code, or ``None`` if
    no code was sent in the HTTP headers. It runs synchronously once when
    the chat handler returns. Cancelled handlers do not call it.
    """

    _MAX_HTTP_REQUEST_BYTES = 64 * 1024 * 1024

    def __init__(
        self,
        sampler: _ExactTokenSampler,
        *,
        renderer: TITORenderer,
        max_context_tokens: int,
        max_output_tokens: int,
        call_classifier: Callable[[TITOChatRequest], TITOClassification] | None = None,
        sampling_defaults: Mapping[str, Any] | None = None,
        backend_headers_snapshot: Mapping[str, str] | None = None,
        observer: TITOEventObserver | None = None,
        failure_trace_config: TITOFailureTraceConfig | None = None,
        default_drift_policy: TrajectoryDriftPolicy | None = None,
        prompt_mode: TITOPromptMode = "full_history",
        keepalive_seconds: float = 5.0,
        bind_address: str = "127.0.0.1",
        on_chat_outcome: Callable[[str | None], None] | None = None,
        max_policy_calls: int | None = None,
    ) -> None:
        try:
            address = ipaddress.ip_address(bind_address)
        except ValueError as exc:
            raise ValueError("bind_address must be a specific IPv4 or IPv6 address") from exc
        if address.is_unspecified or address.is_multicast:
            raise ValueError("bind_address must be a specific unicast IP address, not a wildcard or multicast address")
        self._bind_address = str(address)
        self._sampler = sampler
        self._renderer = renderer
        self._max_context_tokens = max_context_tokens
        self._max_output_tokens = max_output_tokens
        self._call_classifier = call_classifier
        self._sampling_defaults = dict(sampling_defaults or {})
        self._backend_headers_snapshot = dict(backend_headers_snapshot or {})
        self._observer = observer
        self._failure_recorder = _FailureTraceRecorder(failure_trace_config or TITOFailureTraceConfig())
        self._default_drift_policy = default_drift_policy
        self._prompt_mode = prompt_mode
        self._on_chat_outcome = on_chat_outcome
        self._max_policy_calls = max_policy_calls
        self._engines: dict[str, TITOTrajectoryEngine] = {}
        self._terminal_engines: OrderedDict[str, TITOTrajectoryEngine] = OrderedDict()
        self._trajectory_credentials: dict[str, str] = {}
        self._pending_trajectory_ids: set[str] = set()
        self.keepalive_seconds = keepalive_seconds
        self._runner: Any = None
        self._site: Any = None
        self._base_url: str | None = None
        self._port: int = 0
        self._unix_socket: tuple[Path, int, int] | None = None
        self._unix_on_chat_outcome: Callable[[str, str | None], None] | None = None

    @property
    def port(self) -> int:
        return self._port

    @staticmethod
    def runtime_files() -> dict[str, bytes]:
        """Return archive paths and file bytes for an isolated SDK runtime.

        The target must support the native extension from this installation.
        Install the sidecar's third-party dependencies in the target separately.
        """
        native = require_native()
        tito_root = Path(__file__).resolve().parent
        sdk_root = tito_root.parent
        native_source = Path(native.__file__)
        if native_source.parent != tito_root:
            raise ValueError("TITO runtime requires the native extension inside the installed TITO package")
        package_root = b'"""Package root for the isolated TITO runtime."""\n'
        files = {
            "fireworks/__init__.py": package_root,
            "fireworks/training/__init__.py": package_root,
        }
        for source in (*(sdk_root / name for name in _RUNTIME_MODULES), native_source):
            relative = source.relative_to(sdk_root).as_posix()
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"TITO runtime requires a regular file: {relative}")
            files[f"fireworks/training/sdk/{relative}"] = source.read_bytes()
        return files

    @classmethod
    def from_deployment_sampler(
        cls,
        sampler: DeploymentSampler,
        *,
        renderer: TITORenderer,
        max_context_tokens: int,
        max_output_tokens: int,
        call_classifier: Callable[[TITOChatRequest], TITOClassification] | None = None,
        sampling_defaults: Mapping[str, Any] | None = None,
        observer: TITOEventObserver | None = None,
        failure_trace_config: TITOFailureTraceConfig | None = None,
        keepalive_seconds: float = 5.0,
        default_drift_policy: TrajectoryDriftPolicy | None = None,
        prompt_mode: TITOPromptMode = "full_history",
        bind_address: str = "127.0.0.1",
        on_chat_outcome: Callable[[str | None], None] | None = None,
        max_policy_calls: int | None = None,
    ) -> "TITOSidecar":
        source = dict(sampler.additional_headers or {})
        normalized = {name.lower(): value for name, value in source.items()}
        conflict = sorted(_FORBIDDEN_AFFINITY_HEADERS.intersection(normalized))
        if conflict:
            raise ValueError("sampler additional_headers contains a fixed affinity header: " + ", ".join(conflict))
        request_local_conflict = sorted(_REQUEST_LOCAL_HEADERS.intersection(normalized))
        if request_local_conflict:
            raise ValueError(
                "sampler additional_headers overrides SDK request-local headers: " + ", ".join(request_local_conflict)
            )
        return cls(
            sampler,
            renderer=renderer,
            max_context_tokens=max_context_tokens,
            max_output_tokens=max_output_tokens,
            call_classifier=call_classifier,
            sampling_defaults=sampling_defaults,
            backend_headers_snapshot=normalized,
            observer=observer,
            failure_trace_config=failure_trace_config,
            keepalive_seconds=keepalive_seconds,
            default_drift_policy=default_drift_policy,
            prompt_mode=prompt_mode,
            bind_address=bind_address,
            max_policy_calls=max_policy_calls,
            **({"on_chat_outcome": on_chat_outcome} if on_chat_outcome is not None else {}),
        )

    def create_trajectory(
        self,
        *,
        trajectory_id: str | None = None,
        serving_affinity_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        drift_policy: TrajectoryDriftPolicy | None = None,
    ) -> TITOTrajectoryEndpoint:
        if self._base_url is None:
            raise RuntimeError("start the sidecar before creating a trajectory")
        trajectory_id = trajectory_id or uuid.uuid4().hex
        if (
            trajectory_id in self._engines
            or trajectory_id in self._terminal_engines
            or trajectory_id in self._pending_trajectory_ids
        ):
            raise ValueError(f"duplicate trajectory_id: {trajectory_id}")
        core = _TrajectoryCore(
            self._sampler,
            self._renderer,
            max_context_tokens=self._max_context_tokens,
            max_output_tokens=self._max_output_tokens,
            call_classifier=self._call_classifier,
            sampling_defaults=self._sampling_defaults,
            backend_headers_snapshot=self._backend_headers_snapshot,
            observer=self._observer,
            failure_recorder=self._failure_recorder,
            default_drift_policy=self._default_drift_policy,
            prompt_mode=self._prompt_mode,
            max_policy_calls=self._max_policy_calls,
        )
        trajectory_id = core.create_trajectory(
            trajectory_id=trajectory_id,
            serving_affinity_key=serving_affinity_key,
            metadata=metadata,
            drift_policy=drift_policy,
        )
        engine = TITOTrajectoryEngine(core, trajectory_id)
        self._engines[trajectory_id] = engine
        return self._trajectory_endpoint(trajectory_id)

    async def create_trajectory_async(
        self,
        *,
        trajectory_id: str | None = None,
        serving_affinity_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        drift_policy: TrajectoryDriftPolicy | None = None,
    ) -> TITOTrajectoryEndpoint:
        """Create a trajectory without blocking the caller's event loop on debug I/O."""
        if self._base_url is None:
            raise RuntimeError("start the sidecar before creating a trajectory")
        trajectory_id = trajectory_id or uuid.uuid4().hex
        if (
            trajectory_id in self._engines
            or trajectory_id in self._terminal_engines
            or trajectory_id in self._pending_trajectory_ids
        ):
            raise ValueError(f"duplicate trajectory_id: {trajectory_id}")
        requested_trajectory_id = trajectory_id
        self._pending_trajectory_ids.add(requested_trajectory_id)
        core = _TrajectoryCore(
            self._sampler,
            self._renderer,
            max_context_tokens=self._max_context_tokens,
            max_output_tokens=self._max_output_tokens,
            call_classifier=self._call_classifier,
            sampling_defaults=self._sampling_defaults,
            backend_headers_snapshot=self._backend_headers_snapshot,
            observer=self._observer,
            failure_recorder=self._failure_recorder,
            default_drift_policy=self._default_drift_policy,
            prompt_mode=self._prompt_mode,
            max_policy_calls=self._max_policy_calls,
        )
        try:
            trajectory_id = await core.create_trajectory_async(
                trajectory_id=requested_trajectory_id,
                serving_affinity_key=serving_affinity_key,
                metadata=metadata,
                drift_policy=drift_policy,
            )
        finally:
            self._pending_trajectory_ids.discard(requested_trajectory_id)
        engine = TITOTrajectoryEngine(core, trajectory_id)
        self._engines[trajectory_id] = engine
        return self._trajectory_endpoint(trajectory_id)

    def _trajectory_endpoint(self, trajectory_id: str) -> TITOTrajectoryEndpoint:
        if self._base_url is None:
            raise RuntimeError("sidecar is not running")
        api_key = self._credential_for(trajectory_id)
        return TITOTrajectoryEndpoint(
            trajectory_id=trajectory_id,
            openai_base_url=f"{self._base_url}/trajectories/{trajectory_id}/v1",
            api_key=api_key,
        )

    def _engine_for(self, trajectory_id: str) -> TITOTrajectoryEngine:
        engine = self._engines.get(trajectory_id) or self._terminal_engines.get(trajectory_id)
        if engine is None:
            raise TITOError("tito_trajectory_not_found", 404, "unknown trajectory")
        return engine

    def _retire_engine(self, trajectory_id: str, engine: TITOTrajectoryEngine) -> None:
        if self._engines.get(trajectory_id) is not engine:
            return
        self._engines.pop(trajectory_id)
        self._terminal_engines[trajectory_id] = engine
        while len(self._terminal_engines) > _TERMINAL_ENGINE_LIMIT:
            evicted_id, _engine = self._terminal_engines.popitem(last=False)
            self._trajectory_credentials.pop(evicted_id, None)

    async def finish_trajectory(self, trajectory_id: str) -> TITOTrajectoryArtifact:
        engine = self._engine_for(trajectory_id)
        artifact = await engine.finish()
        self._retire_engine(trajectory_id, engine)
        return artifact

    async def abandon_trajectory(self, trajectory_id: str, reason: str = "caller_abandoned") -> TITOTrajectoryArtifact:
        engine = self._engine_for(trajectory_id)
        try:
            artifact = await engine.abandon(reason)
        finally:
            if engine.is_terminal:
                self._retire_engine(trajectory_id, engine)
        if artifact is None:
            engine.require_active()
            raise AssertionError("active trajectory abandonment returned no artifact")
        return artifact

    async def fail_trajectory(self, trajectory_id: str, reason: str) -> TITOTrajectoryArtifact:
        engine = self._engine_for(trajectory_id)
        try:
            artifact = await engine.fail(reason)
        finally:
            if engine.is_terminal:
                self._retire_engine(trajectory_id, engine)
        if artifact is None:
            engine.require_active()
            raise AssertionError("active trajectory failure returned no artifact")
        return artifact

    def dump_failure_trace(
        self,
        artifact: TITOTrajectoryArtifact | None,
        error: BaseException,
        *,
        code: str,
        source_trace: Path | None = None,
        source_trace_root: Path | None = None,
    ) -> str | None:
        """Retain rejected artifacts using this sidecar's failure-trace policy.

        Uses the same directory, privacy checks, enablement and aggregate
        retention limits as runtime failures; never falls back to the global
        store. Returns a local path or None if capture is disabled or storage
        cannot accept it. Retained paths may be evicted by later failures.

        Collected traces require a trusted ``source_trace_root`` as in
        ``dump_tito_failure_trace``. This performs synchronous filesystem I/O;
        async callers should use ``asyncio.to_thread``.
        """
        return _dump_failure_trace(
            self._failure_recorder,
            artifact,
            error,
            code=code,
            source_trace=source_trace,
            source_trace_root=source_trace_root,
        )

    async def start(self, port: int = 0) -> None:
        """Start the HTTP adapter on the configured interface (default loopback)."""
        if self._runner is not None:
            return
        from aiohttp import web

        def address(site: Any) -> tuple[str, int]:
            sockets = site._server.sockets  # noqa: SLF001 - aiohttp exposes no bound-port API
            bound_port = int(sockets[0].getsockname()[1])
            host = f"[{self._bind_address}]" if ":" in self._bind_address else self._bind_address
            return f"http://{host}:{bound_port}", bound_port

        await self._start_site(lambda runner: web.TCPSite(runner, self._bind_address, port), address)

    async def _start_unix(
        self,
        path: Path,
        *,
        forwarded_port: int,
        on_chat_outcome: Callable[[str, str | None], None] | None = None,
    ) -> None:
        """Serve one private Unix socket and advertise the sandbox loopback forwarder."""
        if self._runner is not None:
            raise RuntimeError("TITO sidecar is already running")
        if type(forwarded_port) is not int or not 1 <= forwarded_port <= 65535:
            raise ValueError("forwarded_port must be a valid TCP port")
        if not path.is_absolute():
            raise ValueError("TITO Unix socket path must be absolute")
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        # The caller owns the private directory for this listener's lifetime.
        parent_mode = path.parent.lstat().st_mode
        if not stat.S_ISDIR(parent_mode) or stat.S_IMODE(parent_mode) != 0o700:
            raise ValueError("TITO Unix socket directory must have mode 0700")
        # lazy: listener dependencies are only needed when serving HTTP.
        from aiohttp import web

        def address(_site: Any) -> tuple[str, int]:
            self._unix_on_chat_outcome = on_chat_outcome
            return f"http://127.0.0.1:{forwarded_port}", 0

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # Record ownership before any await so cancellation cannot strand a bound path.
            listener.bind(str(path))
            info = path.lstat()
            self._unix_socket = (path, info.st_dev, info.st_ino)
            path.chmod(0o600)
            await self._start_site(lambda runner: web.SockSite(runner, listener), address)
        except BaseException:
            listener.close()
            self._unlink_unix_socket()
            raise

    async def _start_site(
        self,
        make_site: Callable[[Any], Any],
        address: Callable[[Any], tuple[str, int]],
    ) -> None:
        from aiohttp import web

        # A long agent history can legitimately exceed aiohttp's 1 MiB default
        # before it reaches the sidecar's exact token budget check.
        application = web.Application(client_max_size=self._MAX_HTTP_REQUEST_BYTES)
        application.router.add_post(
            "/trajectories/{trajectory_id}/v1/chat/completions",
            self._handle_openai_chat,
        )
        application.router.add_get("/trajectories/{trajectory_id}/v1/models", self._handle_openai_models)
        runner = web.AppRunner(application)
        try:
            await runner.setup()
            site = make_site(runner)
            await site.start()
            base_url, bound_port = address(site)
        except BaseException:
            try:
                await runner.cleanup()
            finally:
                self._unlink_unix_socket()
            raise
        self._runner = runner
        self._site = site
        self._port = bound_port
        self._base_url = base_url

    def _unlink_unix_socket(self) -> None:
        if self._unix_socket is None:
            return
        path, device, inode = self._unix_socket
        self._unix_socket = None
        self._unix_on_chat_outcome = None
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == (device, inode):
            path.unlink(missing_ok=True)

    async def _write_error(self, request: Any, error: TITOError) -> Any:
        from aiohttp import web

        headers = {
            "x-should-retry": "true" if error.should_retry else "false",
            "x-fireworks-error-origin": error.origin,
            "x-fireworks-error-code": error.code,
        }
        return web.json_response(error.openai_body(), status=error.status, headers=headers)

    def _credential_for(self, trajectory_id: str) -> str:
        return self._trajectory_credentials.setdefault(
            trajectory_id,
            f"tito_{secrets.token_urlsafe(32)}",
        )

    def _authenticate_trajectory(self, request: Any) -> str:
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            raise TITOError("invalid_api_key", 401, "invalid trajectory credential")
        supplied = authorization[len("Bearer ") :]
        trajectory_id = request.match_info.get("trajectory_id")
        if trajectory_id is None:
            raise TITOError("invalid_api_key", 401, "invalid trajectory credential")
        expected = self._trajectory_credentials.get(trajectory_id)
        if expected is None or not secrets.compare_digest(supplied, expected):
            raise TITOError("invalid_api_key", 401, "invalid trajectory credential")
        return trajectory_id

    async def _handle_openai_models(self, request: Any) -> Any:
        from aiohttp import web

        try:
            trajectory_id = self._authenticate_trajectory(request)
            engine = self._engine_for(trajectory_id)
            engine.require_active()
        except TITOError as exc:
            return await self._write_error(request, exc)
        model = str(getattr(engine.sampler, "model", "policy"))
        model_ids = list(dict.fromkeys(("policy", model)))
        return web.json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": model_id,
                        "object": "model",
                        "created": 0,
                        "owned_by": "fireworks",
                    }
                    for model_id in model_ids
                ],
            }
        )

    def _normalize_chat_request(
        self, payload: Mapping[str, Any], *, wire_request_body: str | None
    ) -> TITOChatRequest:
        """Admit one decoded, authenticated chat request before sampling."""
        return TITOChatRequest.from_openai(payload, wire_request_body=wire_request_body)

    async def _handle_openai_chat(self, request: Any) -> Any:
        started_at = time.time()
        transport_started_at = time.monotonic()
        try:
            trajectory_id = self._authenticate_trajectory(request)
            engine = self._engine_for(trajectory_id)
        except TITOError as exc:
            response = await self._write_error(request, exc)
        else:
            response = await self._serve_openai_chat(
                request, trajectory_id, engine, started_at, transport_started_at
            )
            if self._unix_on_chat_outcome is not None and trajectory_id in self._engines:
                self._unix_on_chat_outcome(trajectory_id, response.headers.get("x-fireworks-error-code"))
        if self._on_chat_outcome is not None:
            self._on_chat_outcome(response.headers.get("x-fireworks-error-code"))
        return response

    async def _serve_openai_chat(
        self,
        request: Any,
        trajectory_id: str,
        engine: TITOTrajectoryEngine,
        started_at: float,
        transport_started_at: float,
    ) -> Any:
        from aiohttp import web

        wire_request_body: str | None = None
        payload: Any = None
        try:
            decoded_body = (await request.read()).decode("utf-8")
            wire_request_body = decoded_body
            payload = json.loads(decoded_body)
            normalized = self._normalize_chat_request(
                payload,
                wire_request_body=wire_request_body,
            )
        except TITOError as exc:
            try:
                await engine.record_normalization_reject_async(
                    started_at=started_at,
                    error=exc,
                    wire_request=payload,
                    wire_request_body=wire_request_body,
                )
            except TITOError as accounting_error:
                return await self._write_error(request, accounting_error)
            return await self._write_error(request, exc)
        except Exception as exc:
            try:
                await engine.record_normalization_reject_async(
                    started_at=started_at,
                    error=exc,
                    wire_request=payload,
                    wire_request_body=wire_request_body,
                )
            except TITOError as accounting_error:
                return await self._write_error(request, accounting_error)
            return await self._write_error(request, TITOError("tito_invalid_request", 400, "invalid JSON request"))

        try:
            state = engine.require_active(
                count_terminal_request=True,
                request_started_at=started_at,
            )
        except TITOError as exc:
            return await self._write_error(request, exc)
        transport_task = asyncio.current_task()
        if transport_task is not None:
            state.transport_tasks.add(transport_task)
            transport_task.add_done_callback(state.transport_tasks.discard)

        idempotency_key = request.headers.get("idempotency-key")
        if not bool(payload.get("stream", False)):
            try:
                result = await engine.complete(normalized, idempotency_key=idempotency_key)
            except TITOError as exc:
                return await self._write_error(request, exc)
            except Exception as exc:
                error = await engine.record_sidecar_failure(exc, normalized, started_at=started_at)
                return await self._write_error(request, error)
            body = json.dumps(dict(result.response), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            response = web.StreamResponse(
                status=200,
                headers={"content-type": "application/json"},
            )
            committed = result.turn_id
            wire_evidence = {
                "transport": "json",
                "status": 200,
                "content_type": "application/json",
                "body": body.decode("utf-8"),
                "body_bytes": len(body),
            }
            try:
                await response.prepare(request)
                await response.write(body)
                await response.write_eof()
                if committed is not None:
                    await engine.record_response_emission_async(
                        committed,
                        "completed",
                        wire_evidence=wire_evidence,
                    )
            except (ConnectionError, OSError):
                if committed is not None:
                    await engine.record_response_emission_async(
                        committed,
                        "ambiguous",
                        wire_evidence=wire_evidence,
                    )
                return response
            except BaseException:
                if committed is not None:
                    await engine.record_response_emission_async(
                        committed,
                        "ambiguous",
                        wire_evidence=wire_evidence,
                    )
                raise
            return response

        stream_options = payload.get("stream_options")
        include_usage = isinstance(stream_options, dict) and stream_options.get("include_usage") is True
        prepared = asyncio.Event()
        task = asyncio.create_task(
            engine.complete(
                normalized,
                idempotency_key=idempotency_key,
                prepared_event=prepared,
            )
        )
        response = web.StreamResponse(
            status=200,
            headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
        )
        committed: str | None = None
        wire_events: list[dict[str, Any]] = []

        async def _write_sse(encoded: bytes, kind: str) -> None:
            await response.write(encoded)
            wire_events.append(
                {
                    "kind": kind,
                    "at_seconds": time.monotonic() - transport_started_at,
                    "data": encoded.decode("utf-8"),
                }
            )

        async def _settle_after_transport_loss() -> bool:
            """Cancel pre-commit work or expose a raced commit as ambiguous."""

            nonlocal committed
            if not task.done():
                task.cancel()
            outcome = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(outcome, TITOCallResult) and outcome.turn_id is not None:
                committed = outcome.turn_id
            if committed is None:
                return False
            await engine.record_response_emission_async(
                committed,
                "ambiguous",
                wire_evidence={"transport": "sse", "events": wire_events},
            )
            return True

        prepare_wait = asyncio.create_task(prepared.wait())
        try:
            done, _pending = await asyncio.wait(
                {task, prepare_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if task in done and not prepared.is_set():
                try:
                    result = task.result()
                except TITOError as exc:
                    return await self._write_error(request, exc)
                except Exception as exc:
                    error = await engine.record_sidecar_failure(exc, normalized, started_at=started_at)
                    return await self._write_error(request, error)
                raise AssertionError(f"completion returned before preparation: {result}")
        except asyncio.CancelledError:
            await _settle_after_transport_loss()
            raise
        finally:
            prepare_wait.cancel()
            await asyncio.gather(prepare_wait, return_exceptions=True)

        async def _write_sse_error(error: TITOError) -> None:
            try:
                await response.write(b"event: error\ndata: " + _canonical_bytes(error.openai_body()) + b"\n\n")
                await response.write_eof()
            except (ConnectionError, OSError):
                pass

        try:
            # Stream preparation belongs to the same cancellation scope as the
            # sampler task. If the client disappears before headers commit, the
            # uncommitted inference is cancelled and awaited below.
            await response.prepare(request)
            state.metrics.observe(
                "transport/downstream_ready_seconds",
                time.monotonic() - transport_started_at,
            )
            while not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=self.keepalive_seconds)
                except asyncio.TimeoutError:
                    await _write_sse(b": keepalive\n\n", "keepalive")
                    state.metrics.increment("transport/keepalives_sent")
            result = await task
            committed = result.turn_id
            choice = dict(result.response)["choices"][0]
            message = dict(choice["message"])
            if message.get("tool_calls"):
                # Stream-only indices must not mutate the cached response or
                # canonical assistant history used for replay/lineage checks.
                message["tool_calls"] = [{**call, "index": index} for index, call in enumerate(message["tool_calls"])]
            delta = {
                "id": dict(result.response)["id"],
                "object": "chat.completion.chunk",
                "created": dict(result.response)["created"],
                "model": dict(result.response)["model"],
                "choices": [{"index": 0, "delta": message, "finish_reason": None}],
            }
            terminal = {
                "id": dict(result.response)["id"],
                "object": "chat.completion.chunk",
                "created": dict(result.response)["created"],
                "model": dict(result.response)["model"],
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": choice["finish_reason"],
                    }
                ],
            }
            if include_usage:
                delta["usage"] = None
                terminal["usage"] = None
            encoded_delta = json.dumps(delta, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            await _write_sse(b"data: " + encoded_delta + b"\n\n", "assistant")
            await _write_sse(b"data: " + _canonical_bytes(terminal) + b"\n\n", "terminal")
            if include_usage:
                usage_chunk = {
                    "id": delta["id"],
                    "object": "chat.completion.chunk",
                    "created": delta["created"],
                    "model": delta["model"],
                    "choices": [],
                    "usage": dict(result.response)["usage"],
                }
                await _write_sse(b"data: " + _canonical_bytes(usage_chunk) + b"\n\n", "usage")
            await _write_sse(b"data: [DONE]\n\n", "done")
            await response.write_eof()
            if committed is not None:
                await engine.record_response_emission_async(
                    committed,
                    "completed",
                    wire_evidence={"transport": "sse", "events": wire_events},
                )
            return response
        except TITOError as exc:
            await _settle_after_transport_loss()
            await _write_sse_error(exc)
            return response
        except (ConnectionError, OSError):
            await _settle_after_transport_loss()
            return response
        except asyncio.CancelledError:
            await _settle_after_transport_loss()
            raise
        except Exception as exc:
            if not await _settle_after_transport_loss():
                error = await engine.record_sidecar_failure(exc, normalized, started_at=started_at)
                await _write_sse_error(error)
            return response

    async def close(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            finally:
                self._unlink_unix_socket()
            self._runner = None
            self._site = None
            self._port = 0
            self._base_url = None
        terminalization_errors: list[BaseException] = []
        for trajectory_id, engine in tuple(self._engines.items()):
            try:
                await engine.close()
            except BaseException as exc:
                terminalization_errors.append(exc)
            finally:
                if engine.is_terminal:
                    self._retire_engine(trajectory_id, engine)
        observer_close = getattr(self._observer, "close", None)
        if observer_close is not None:
            result = observer_close()
            if asyncio.iscoroutine(result):
                await result
        if terminalization_errors:
            raise terminalization_errors[0]

    async def __aenter__(self) -> "TITOSidecar":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.close()
