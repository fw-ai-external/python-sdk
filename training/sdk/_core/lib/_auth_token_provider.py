"""Authentication credential management for the native training SDK.

Provides composable credential providers that plug into httpx's auth flow:
- AuthTokenProvider: abstract base (httpx.Auth) — subclasses implement get_token()
- ApiKeyAuthProvider: resolves from api_key arg or FIREWORKS_API_KEY env var;
  a key from FIREWORKS_API_KEY_FILE is reread on every request
- CredentialCmdAuthProvider: runs a command on every call for fresh credentials
- WorkloadIdentityAuthProvider: exchanges an OIDC token via fireworks.lib.workload_identity
- resolve_auth_provider(): factory that picks the right provider
"""

from __future__ import annotations

import os
import abc
import asyncio
from typing import TYPE_CHECKING, Any
from collections.abc import Generator, AsyncGenerator

import httpx

from fireworks.training.sdk._api_key_file import RenewedApiKey
from fireworks.training.sdk._core._exceptions import TrainingError

if TYPE_CHECKING:
    from fireworks.lib.workload_identity import WorkloadIdentity, WorkloadIdentityAuth

# Training and management exchange directly with the control plane. The public API host
# serves customer REST routes but not this handler, so it must not be derived from the
# training `base_url`.
_DEFAULT_TRAINING_API_HOST = "https://api.fireworks.ai"
DEFAULT_TRAINING_TOKEN_EXCHANGE_URL = "https://gateway.fireworks.ai/v1/oauth/token"


def _load_workload_identity_module() -> Any:
    from fireworks.lib import workload_identity

    return workload_identity


def extract_workload_identity_auth(obj: Any) -> WorkloadIdentityAuth | None:
    """Return `obj._workload_identity_auth` only if it is a real `WorkloadIdentityAuth`."""
    raw = getattr(obj, "_workload_identity_auth", None)
    if raw is None:
        return None
    wi = _load_workload_identity_module()
    if isinstance(raw, wi.WorkloadIdentityAuth):
        return raw
    return None


class AuthTokenProvider(httpx.Auth):
    """Abstract base auth provider. Subclasses implement get_token()."""

    @abc.abstractmethod
    async def get_token(self) -> str | None: ...

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self.get_token()
        if token:
            request.headers["X-API-Key"] = token
        yield request


def resolve_api_key(api_key: str | None = None) -> str | None:
    """Resolve a caller's key before creating providers, headers or workers."""
    return api_key or os.environ.get("FIREWORKS_API_KEY")


_RETRYABLE_EXCHANGE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _is_transient_exchange_error(exc: BaseException) -> bool:
    if getattr(exc, "retryable", False):
        return True
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in _RETRYABLE_EXCHANGE_STATUS_CODES
    return isinstance(exc.__cause__, httpx.TransportError)


def training_token_exchange_url_for(
    base_url: str | httpx.URL | None,
) -> str:
    """Resolve the control-plane `/v1/oauth/token` URL for a training client `base_url`.

    The default public API host maps to the control-plane host, which serves the
    exchange handler. Custom base URLs keep `<base_url>/v1/oauth/token`.
    """
    if base_url is None:
        return DEFAULT_TRAINING_TOKEN_EXCHANGE_URL
    url = str(base_url).rstrip("/")
    for marker in ("/training/v1", "/inference"):
        idx = url.find(marker)
        if idx != -1 and (idx + len(marker) == len(url) or url[idx + len(marker)] == "/"):
            url = url[:idx]
            break
    if not url or url == _DEFAULT_TRAINING_API_HOST:
        return DEFAULT_TRAINING_TOKEN_EXCHANGE_URL
    return f"{url}/v1/oauth/token"


def resolve_workload_identity_auth(
    workload_identity: WorkloadIdentity | WorkloadIdentityAuth,
    *,
    base_url: str | httpx.URL | None = None,
    http_client: httpx.Client | None = None,
    async_http_client: httpx.AsyncClient | None = None,
) -> WorkloadIdentityAuth:
    """Return a shared `WorkloadIdentityAuth` configured for the control-plane token exchange."""
    wi = _load_workload_identity_module()
    if isinstance(workload_identity, wi.WorkloadIdentityAuth):
        return workload_identity
    return wi.WorkloadIdentityAuth(
        workload_identity=workload_identity,
        token_exchange_url=workload_identity.get("token_exchange_url") or training_token_exchange_url_for(base_url),
        http_client=http_client,
        async_http_client=async_http_client,
    )


class ApiKeyAuthProvider(AuthTokenProvider):
    """Resolves api_key from constructor arg or FIREWORKS_API_KEY env var.

    A key that came from ``FIREWORKS_API_KEY_FILE`` is reread from that file
    on every request, so a key the host renews in place is picked up by the
    same long-lived client (see ``RenewedApiKey``).
    """

    def __init__(self, api_key: str | None = None) -> None:
        resolved = resolve_api_key(api_key)
        if not resolved:
            raise TrainingError(
                "The api_key client option must be set either by passing api_key to the client"
                " or by setting the FIREWORKS_API_KEY environment variable"
            )
        self._key = RenewedApiKey.resolve(resolved)

    async def get_token(self) -> str | None:
        return self._key.current()


class CredentialCmdAuthProvider(AuthTokenProvider):
    """Runs FIREWORKS_CREDENTIAL_CMD on every get_token() call.

    Always produces a fresh credential (e.g. short-lived bearer tokens).
    Uses async subprocess to avoid blocking the event loop.
    """

    def __init__(self, cmd: str) -> None:
        if not cmd:
            raise TrainingError(
                "Your organization requires dynamic credentials — set FIREWORKS_CREDENTIAL_CMD"
                " to a command that prints a valid credential."
            )
        self._cmd = cmd

    async def get_token(self) -> str | None:
        proc = await asyncio.create_subprocess_shell(
            self._cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        credential = stdout.decode().strip()
        if not credential:
            raise TrainingError("FIREWORKS_CREDENTIAL_CMD returned an empty credential.")
        return credential


class WorkloadIdentityAuthProvider(AuthTokenProvider):
    """Exchanges a workload OIDC token for a short-lived Fireworks API key.

    Reuses `fireworks.lib.workload_identity.WorkloadIdentityAuth` for exchange,
    caching, jittered pre-expiry refresh, and retry. Sends the key via
    `X-API-Key` (and refreshes `Authorization: Bearer ...` when present on
    inference/hotload requests), retrying once with a fresh key on HTTP 401.
    """

    def __init__(
        self,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth,
        *,
        base_url: str | httpx.URL | None = None,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._auth = resolve_workload_identity_auth(
            workload_identity,
            base_url=base_url,
            http_client=http_client,
            async_http_client=async_http_client,
        )

    @property
    def auth(self) -> WorkloadIdentityAuth:
        return self._auth

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(auth={self._auth!r})"

    def __reduce__(self) -> None:  # type: ignore[override]
        raise TypeError(
            "WorkloadIdentityAuthProvider cannot be pickled because subject token providers "
            "are not serialized across processes."
        )

    def get_token_sync(self) -> str:
        return self._auth.get_token()

    async def get_token(self) -> str | None:
        return await self._auth.get_token_async()

    @staticmethod
    def _apply_token(request: httpx.Request, token: str) -> None:
        request.headers["X-API-Key"] = token
        authorization = request.headers.get("authorization")
        if authorization is not None and authorization.startswith("Bearer "):
            request.headers["Authorization"] = f"Bearer {token}"

    def _get_token_for_sync_flow(self) -> str:
        wi = _load_workload_identity_module()
        try:
            return self._auth.get_token()
        except wi.WorkloadIdentityError as exc:
            if _is_transient_exchange_error(exc):
                raise httpx.ConnectError(str(exc)) from exc
            raise

    async def _get_token_for_async_flow(self) -> str:
        wi = _load_workload_identity_module()
        try:
            return await self._auth.get_token_async()
        except wi.WorkloadIdentityError as exc:
            if _is_transient_exchange_error(exc):
                raise httpx.ConnectError(str(exc)) from exc
            raise

    def _refresh_after_401_sync(self, rejected_token: str) -> str | None:
        wi = _load_workload_identity_module()
        try:
            return self._auth.refresh_after_rejection(rejected_token)
        except wi.WorkloadIdentityError as exc:
            if _is_transient_exchange_error(exc):
                raise httpx.ConnectError(str(exc)) from exc
            raise

    async def _refresh_after_401_async(self, rejected_token: str) -> str | None:
        wi = _load_workload_identity_module()
        try:
            return await self._auth.refresh_after_rejection_async(rejected_token)
        except wi.WorkloadIdentityError as exc:
            if _is_transient_exchange_error(exc):
                raise httpx.ConnectError(str(exc)) from exc
            raise

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = self._get_token_for_sync_flow()
        self._apply_token(request, token)
        response = yield request
        if response.status_code == 401:
            refreshed = self._refresh_after_401_sync(token)
            if refreshed is not None:
                self._apply_token(request, refreshed)
                yield request

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self._get_token_for_async_flow()
        self._apply_token(request, token)
        response = yield request
        if response.status_code == 401:
            refreshed = await self._refresh_after_401_async(token)
            if refreshed is not None:
                self._apply_token(request, refreshed)
                yield request


def resolve_auth_provider(
    api_key: str | None,
    enforce_cmd: bool,
    *,
    workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
    base_url: str | httpx.URL | None = None,
) -> AuthTokenProvider:
    """Construct the appropriate auth provider based on available credentials.

    - workload_identity set: uses WorkloadIdentityAuthProvider (mutually exclusive with api_key)
    - enforce_cmd=True: uses FIREWORKS_CREDENTIAL_CMD, unless the api_key is
      already a JWT (dynamic credential) — in which case it's used directly.
    - enforce_cmd=False: uses api_key or FIREWORKS_API_KEY; never runs a command
    """
    if api_key is not None and workload_identity is not None:
        raise TrainingError("The api_key and workload_identity client options are mutually exclusive")

    if workload_identity is not None:
        return WorkloadIdentityAuthProvider(
            workload_identity,
            base_url=base_url,
        )

    credential_cmd = os.environ.get("FIREWORKS_CREDENTIAL_CMD", "")

    # A JWT passed as api_key is already a dynamic credential — use it
    # directly even when credential_cmd is enforced.
    resolved = resolve_api_key(api_key)
    if resolved and resolved.startswith("eyJ"):
        return ApiKeyAuthProvider(api_key=resolved)

    if enforce_cmd:
        return CredentialCmdAuthProvider(credential_cmd)

    return ApiKeyAuthProvider(api_key=api_key)
