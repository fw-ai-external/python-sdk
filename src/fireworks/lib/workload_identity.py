from __future__ import annotations

import os
import time
import random
import asyncio
import threading
from typing import Dict, Callable, Optional, cast
from pathlib import Path
from typing_extensions import Literal, Required, TypedDict, override

import anyio
import httpx

from .._exceptions import FireworksError
from .._utils._logs import logger
from .._utils._sync import to_thread

TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
TOKEN_EXCHANGE_PATH = "/v1/oauth/token"
_DEFAULT_API_HOST = "https://api.fireworks.ai"
DEFAULT_TOKEN_EXCHANGE_URL = "https://api.fireworks.ai/inference/v1/oauth/token"
DEFAULT_REFRESH_BUFFER_SECONDS = 300.0
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MIN_401_REFRESH_INTERVAL_SECONDS = 5.0
RETRY_BASE_DELAY_SECONDS = 0.5
MAX_RETRY_DELAY_SECONDS = 8.0
REFRESH_JITTER_FRACTION = 0.1
K8S_SERVICE_ACCOUNT_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"

SUBJECT_TOKEN_TYPES = {
    "jwt": "urn:ietf:params:oauth:token-type:jwt",
    "id": "urn:ietf:params:oauth:token-type:id_token",
}
_TARGET_FIELDS = ("audience", "resource", "client_id", "identity_provider_id", "service_account_id")
_QUALIFIED_SELECTOR_COLLECTIONS = {
    "identity_provider_id": "workloadIdentityBindings",
    "service_account_id": "users",
}


class WorkloadIdentityError(FireworksError):
    """A subject token could not be read or exchanged for a Fireworks API key."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        error: Optional[str] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.retryable = retryable or (status_code is not None and (status_code in (408, 429) or status_code >= 500))


class SubjectTokenProvider(TypedDict):
    token_type: Literal["jwt", "id"]
    get_token: Callable[[], str]


class WorkloadIdentity(TypedDict, total=False):
    """Optional target fields must name the identity binding configured on Fireworks.

    Pass fully qualified names (`accounts/<account>/workloadIdentityBindings/<id>` or
    `accounts/<account>/users/<id>`), or set `account_id` (here, on the `Fireworks`
    client, or via `FIREWORKS_ACCOUNT_ID`) so bare IDs are qualified automatically.
    """

    provider: Required[SubjectTokenProvider]
    account_id: str
    identity_provider_id: str
    service_account_id: str
    audience: str
    resource: str
    client_id: str
    refresh_buffer_seconds: float
    token_exchange_url: str


def file_token_provider(path: str | Path, *, token_type: Literal["jwt", "id"] = "jwt") -> SubjectTokenProvider:
    """Read the subject token from a file on every exchange, e.g. a projected Kubernetes or Azure token."""

    def get_token() -> str:
        try:
            token = Path(path).read_text().strip()
        except OSError as e:
            raise WorkloadIdentityError(f"Failed to read the subject token file at {path}: {e.strerror}") from None
        if not token:
            raise WorkloadIdentityError(f"The subject token file at {path} is empty")
        return token

    return {"token_type": token_type, "get_token": get_token}


def env_token_provider(name: str, *, token_type: Literal["jwt", "id"] = "jwt") -> SubjectTokenProvider:
    """Read the subject token from the environment variable `name` on every exchange."""

    def get_token() -> str:
        token = os.environ.get(name, "").strip()
        if not token:
            raise WorkloadIdentityError(f"The environment variable {name} is unset or empty")
        return token

    return {"token_type": token_type, "get_token": get_token}


def k8s_service_account_token_provider(path: str | Path = K8S_SERVICE_ACCOUNT_TOKEN_PATH) -> SubjectTokenProvider:
    return file_token_provider(path)


def azure_federated_token_provider(path: str | Path | None = None) -> SubjectTokenProvider:
    """Read the token Azure Workload Identity mounts at `AZURE_FEDERATED_TOKEN_FILE`."""
    path = path or os.environ.get("AZURE_FEDERATED_TOKEN_FILE")
    if not path:
        raise WorkloadIdentityError("AZURE_FEDERATED_TOKEN_FILE is not set")
    return file_token_provider(path)


def token_exchange_url_for(base_url: str | httpx.URL | None) -> str:
    """The token endpoint for `base_url`; the default API host serves it under `/inference`."""
    if base_url is None:
        return DEFAULT_TOKEN_EXCHANGE_URL
    stripped = str(base_url).rstrip("/")
    if not stripped or stripped == _DEFAULT_API_HOST:
        return DEFAULT_TOKEN_EXCHANGE_URL
    return f"{stripped}{TOKEN_EXCHANGE_PATH}"


def _current_async_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _account_from_qualified_selector(value: str, collection: str) -> str | None:
    parts = value.split("/")
    if len(parts) == 4 and parts[0] == "accounts" and parts[1] and parts[2] == collection and parts[3]:
        return parts[1]
    return None


def _resolve_target_fields(
    workload_identity: WorkloadIdentity,
    account_id: str | None = None,
) -> dict[str, str]:
    sibling_account: str | None = None
    for selector_field, selector_collection in _QUALIFIED_SELECTOR_COLLECTIONS.items():
        selector_value = workload_identity.get(selector_field)  # type: ignore[literal-required]
        if isinstance(selector_value, str) and selector_value:
            sibling_account = _account_from_qualified_selector(selector_value, selector_collection)
            if sibling_account is not None:
                break

    raw_account = (
        workload_identity.get("account_id") or sibling_account or account_id or os.environ.get("FIREWORKS_ACCOUNT_ID")
    )
    resolved_account = raw_account.strip() if raw_account else ""
    if resolved_account and "/" in resolved_account:
        raise WorkloadIdentityError(f"Invalid account_id {raw_account!r}; pass the bare account ID without '/'")

    targets: dict[str, str] = {}
    for field in _TARGET_FIELDS:
        value = workload_identity.get(field)  # type: ignore[literal-required]
        if not value:
            continue
        assert isinstance(value, str)
        collection = _QUALIFIED_SELECTOR_COLLECTIONS.get(field)
        if collection is not None and "/" not in value:
            if not resolved_account:
                raise WorkloadIdentityError(
                    f"Bare {field}={value!r} requires an account_id to build a fully qualified name. "
                    f"Pass 'accounts/<account>/{collection}/{value}' directly or set account_id."
                )
            value = f"accounts/{resolved_account}/{collection}/{value}"
        targets[field] = value
    return targets


class WorkloadIdentityAuth:
    """Exchanges a workload's OIDC token for a short-lived Fireworks API key and caches it.

    Safe to share across threads and clients; refreshes before expiry with jitter.
    `async_http_client` is bound to the event loop that first uses this object; pass one
    that has not served requests on another loop, since pooled connections are loop-bound.
    """

    def __init__(
        self,
        *,
        workload_identity: WorkloadIdentity,
        account_id: str | None = None,
        token_exchange_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        token_type = workload_identity["provider"]["token_type"]
        if token_type not in SUBJECT_TOKEN_TYPES:
            raise WorkloadIdentityError(f"Unsupported subject token type {token_type!r}; use 'jwt' or 'id'")
        self.workload_identity = workload_identity
        self._target_fields = _resolve_target_fields(workload_identity, account_id)
        self.token_exchange_url = (
            token_exchange_url or workload_identity.get("token_exchange_url") or DEFAULT_TOKEN_EXCHANGE_URL
        )
        self._timeout = timeout
        self._http_client = http_client
        self._async_http_client = async_http_client
        self._max_retries = max_retries
        self._lock = threading.Lock()
        self._async_lock: anyio.Lock | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._api_key: str | None = None
        self._expires_at = 0.0
        self._refresh_at = 0.0
        self._last_401_refresh_at = float("-inf")

    @override
    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(token_exchange_url={self.token_exchange_url!r}, cached={self._api_key is not None})"

    def get_token(self) -> str:
        """Return a valid Fireworks API key, exchanging the subject token when needed."""
        token = self._cached(fresh=True)
        if token is not None:
            return token
        with self._lock:
            token = self._cached(fresh=True)
            if token is not None:
                return token
            try:
                return self._refresh()
            except WorkloadIdentityError as e:
                return self._cached_or_raise(e)

    def _can_use_async_client(self) -> bool:
        if self._async_http_client is None:
            return False
        current_loop = _current_async_loop()
        if self._async_loop is None:
            self._async_loop = current_loop
            return True
        return current_loop is self._async_loop

    async def get_token_async(self) -> str:
        token = self._cached(fresh=True)
        if token is not None:
            return token
        if not self._can_use_async_client():
            return await to_thread(self.get_token)
        if self._async_lock is None:
            self._async_lock = anyio.Lock()
        async with self._async_lock:
            token = self._cached(fresh=True)
            if token is not None:
                return token
            try:
                body = await to_thread(self._request_body)
                started = time.monotonic()
                return self._store(await self._post_async(body), started)
            except WorkloadIdentityError as e:
                return self._cached_or_raise(e)

    def cached_token(self) -> str | None:
        """Return the cached API key if it has not expired, without exchanging."""
        return self._cached(fresh=False)

    def invalidate(self) -> None:
        with self._lock:
            self._api_key = None
            self._expires_at = self._refresh_at = 0.0

    def invalidate_if_current(self, token: str) -> None:
        """Drop the cached key only if it still matches `token`."""
        with self._lock:
            if self._api_key is not None and self._api_key == token:
                self._api_key = None
                self._expires_at = self._refresh_at = 0.0

    def refresh_after_rejection(
        self,
        rejected_token: str,
        *,
        min_interval: float = DEFAULT_MIN_401_REFRESH_INTERVAL_SECONDS,
    ) -> str | None:
        """Refresh after a 401, returning a new key or None when rate-limited.

        If another caller already rotated past `rejected_token`, returns the
        newer cached key without hitting the exchange endpoint. Keeps the
        previous cached key intact if the refresh exchange fails transiently.
        """
        with self._lock:
            current = self._cached(fresh=False)
            if current is not None and current != rejected_token:
                return current
            now = time.monotonic()
            if now - self._last_401_refresh_at < min_interval:
                return None
            previous_refresh_at, self._last_401_refresh_at = self._last_401_refresh_at, now
            try:
                return self._refresh()
            except WorkloadIdentityError:
                self._last_401_refresh_at = previous_refresh_at
                raise

    async def refresh_after_rejection_async(
        self,
        rejected_token: str,
        *,
        min_interval: float = DEFAULT_MIN_401_REFRESH_INTERVAL_SECONDS,
    ) -> str | None:
        """Async counterpart to `refresh_after_rejection`."""
        current = self._cached(fresh=False)
        if current is not None and current != rejected_token:
            return current
        if not self._can_use_async_client():
            return await to_thread(self.refresh_after_rejection, rejected_token, min_interval=min_interval)
        if self._async_lock is None:
            self._async_lock = anyio.Lock()
        async with self._async_lock:
            current = self._cached(fresh=False)
            if current is not None and current != rejected_token:
                return current
            now = time.monotonic()
            if now - self._last_401_refresh_at < min_interval:
                return None
            previous_refresh_at, self._last_401_refresh_at = self._last_401_refresh_at, now
            try:
                body = await to_thread(self._request_body)
                started = time.monotonic()
                return self._store(await self._post_async(body), started)
            except WorkloadIdentityError:
                self._last_401_refresh_at = previous_refresh_at
                raise

    def handle_rejection(self, response: httpx.Response) -> bool:
        """Drop the cached key a 401 rejected. Returns True if the request should retry once with a new key."""
        authorization = response.request.headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            self.invalidate_if_current(authorization.removeprefix("Bearer "))
        retry_count: str | None = response.request.headers.get("x-stainless-retry-count")
        return retry_count == "0"

    def _cached_or_raise(self, error: WorkloadIdentityError) -> str:
        token = self._cached(fresh=False)
        if token is None:
            raise error
        logger.warning("Workload identity refresh failed; using the cached API key until it expires")
        return token

    def _cached(self, *, fresh: bool) -> str | None:
        now = time.monotonic()
        if self._api_key is None or now >= (self._refresh_at if fresh else self._expires_at):
            return None
        return self._api_key

    def _refresh(self) -> str:
        body = self._request_body()
        started = time.monotonic()
        return self._store(self._post(body), started)

    def _request_body(self) -> dict[str, str]:
        identity = self.workload_identity
        provider = identity["provider"]
        try:
            subject_token = provider["get_token"]()
        except WorkloadIdentityError:
            raise
        except Exception as e:
            raise WorkloadIdentityError(f"The subject token provider failed: {type(e).__name__}") from e
        if not subject_token:
            raise WorkloadIdentityError("The subject token provider returned an empty token")
        body = {
            "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
            "subject_token": subject_token,
            "subject_token_type": SUBJECT_TOKEN_TYPES[provider["token_type"]],
        }
        body.update(self._target_fields)
        return body

    def _post(self, body: dict[str, str]) -> httpx.Response:
        for attempt in range(self._max_retries + 1):
            try:
                if self._http_client is not None:
                    response = self._http_client.post(
                        self.token_exchange_url, json=body, timeout=self._timeout, follow_redirects=False
                    )
                else:
                    with httpx.Client(follow_redirects=False) as client:
                        response = client.post(self.token_exchange_url, json=body, timeout=self._timeout)
            except httpx.TransportError as e:
                if attempt == self._max_retries:
                    raise WorkloadIdentityError(
                        f"Token exchange request failed: {type(e).__name__}", retryable=True
                    ) from None
                response = None
            if response is not None and (attempt == self._max_retries or not _is_retryable(response)):
                return response
            time.sleep(_retry_delay(attempt, response))
        raise AssertionError("unreachable")

    async def _post_async(self, body: dict[str, str]) -> httpx.Response:
        client = self._async_http_client
        assert client is not None
        for attempt in range(self._max_retries + 1):
            try:
                response = await client.post(
                    self.token_exchange_url, json=body, timeout=self._timeout, follow_redirects=False
                )
            except httpx.TransportError as e:
                if attempt == self._max_retries:
                    raise WorkloadIdentityError(
                        f"Token exchange request failed: {type(e).__name__}", retryable=True
                    ) from None
                response = None
            if response is not None and (attempt == self._max_retries or not _is_retryable(response)):
                return response
            await anyio.sleep(_retry_delay(attempt, response))
        raise AssertionError("unreachable")

    def _store(self, response: httpx.Response, started: float) -> str:
        api_key, expires_in = _parse_token_response(response)
        buffer = min(
            self.workload_identity.get("refresh_buffer_seconds", DEFAULT_REFRESH_BUFFER_SECONDS), expires_in / 2
        )
        jitter = random.uniform(0, REFRESH_JITTER_FRACTION) * (expires_in - buffer)
        self._api_key = api_key
        self._expires_at = started + expires_in
        self._refresh_at = started + expires_in - buffer - jitter
        logger.debug("Exchanged workload identity token; API key expires in %.0fs", expires_in)
        return api_key


def _is_retryable(response: httpx.Response) -> bool:
    return response.status_code in (408, 429) or response.status_code >= 500


def _retry_delay(attempt: int, response: httpx.Response | None) -> float:
    retry_after = response.headers.get("retry-after") if response is not None else None
    try:
        if retry_after is not None:
            return min(max(float(retry_after), 0.0), MAX_RETRY_DELAY_SECONDS)
    except ValueError:
        pass
    delay: float = min(RETRY_BASE_DELAY_SECONDS * 2**attempt, MAX_RETRY_DELAY_SECONDS)
    return delay * random.uniform(0.5, 1.0)


def _parse_token_response(response: httpx.Response) -> tuple[str, float]:
    try:
        parsed: object = response.json()
    except ValueError:
        parsed = None
    body = cast(Dict[str, object], parsed) if isinstance(parsed, dict) else {}
    if not response.is_success:
        error = body.get("error")
        error = error if isinstance(error, str) else None
        raise WorkloadIdentityError(
            f"Token exchange failed with status {response.status_code}" + (f": {error}" if error else ""),
            status_code=response.status_code,
            error=error,
        )
    api_key, expires_in = body.get("access_token"), body.get("expires_in")
    if not isinstance(api_key, str) or not api_key:
        raise WorkloadIdentityError("Token exchange response did not include an access_token")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise WorkloadIdentityError("Token exchange response did not include a valid expires_in")
    return api_key, float(expires_in)
