"""Shared REST client base class for Fireworks SDK HTTP clients.

Two transport layers:
  - Sync ``httpx.Client`` for control-plane operations (deployment CRUD,
    hotload, trainer management, warmup probes).
  - Async ``httpx.AsyncClient`` for high-concurrency sampling (completions).

Each URL's SSL verification is computed independently so mixed-endpoint
setups (control-plane + gateway + hotload at different URLs) get the
correct TLS policy.
"""

from __future__ import annotations

import os
import re
import uuid
import asyncio
import logging
import ipaddress
from typing import TYPE_CHECKING, Mapping
from urllib.parse import urlparse

import httpx
import urllib3

from fireworks.training.sdk.errors import request_with_retries
from fireworks.training.sdk._api_key_file import RenewedApiKey

if TYPE_CHECKING:
    from fireworks.lib.workload_identity import WorkloadIdentity, WorkloadIdentityAuth
    from fireworks.training.sdk._core.lib._auth_token_provider import WorkloadIdentityAuthProvider

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)

logging.getLogger("fireworks.training.sdk._core.lib.api_future_impl").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_CLIENT_SOURCE_RE = re.compile(r"^fireworks-training-skill(?:/[0-9A-Za-z][0-9A-Za-z._+-]{0,63})?$")


def _validated_client_source(value: str | None) -> str | None:
    if not value or len(value) > 128 or not _CLIENT_SOURCE_RE.fullmatch(value):
        return None
    return value


def _validated_session_id(value: str | None) -> str | None:
    if not value or len(value) > 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        return None
    if str(parsed) != value.lower():
        return None
    return value


def _should_verify_ssl(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False
    try:
        ipaddress.ip_address(parsed.hostname)
        return False
    except (ValueError, TypeError):
        return True


def _make_sync_client(verify: bool) -> httpx.Client:
    return httpx.Client(verify=verify, timeout=httpx.Timeout(60.0))


def _make_async_client(verify: bool) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=verify,
        timeout=httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0),
        limits=httpx.Limits(
            max_connections=256,
            # Keep idle connections available for async sampling bursts.
            max_keepalive_connections=64,
        ),
    )


class _RestClient:
    """Base class for Fireworks REST API clients.

    Sync ``httpx.Client`` for control-plane ops; lazy ``httpx.AsyncClient``
    for async sampling.  SSL verification computed per-URL.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://api.fireworks.ai",
        additional_headers: dict[str, str] | None = None,
        verify_ssl: bool | None = None,
        *,
        workload_identity: WorkloadIdentity | WorkloadIdentityAuth | None = None,
        _token_exchange_base_url: str | None = None,
    ):
        if api_key is not None and workload_identity is not None:
            from fireworks.training.sdk._core._exceptions import TrainingError

            raise TrainingError("The api_key and workload_identity client options are mutually exclusive")
        if api_key is None and workload_identity is None:
            from fireworks.training.sdk._core._exceptions import TrainingError

            raise TrainingError("Either api_key or workload_identity must be provided")
        self.api_key = api_key or ""
        self._account_id: str | None = None
        self.base_url = base_url.rstrip("/")
        self.additional_headers = additional_headers
        self._verify_ssl_override = verify_ssl
        self._base_verify = verify_ssl if verify_ssl is not None else _should_verify_ssl(base_url)
        self._workload_identity_auth: WorkloadIdentityAuth | None = None
        self._httpx_auth: WorkloadIdentityAuthProvider | None = None
        if workload_identity is not None:
            from fireworks.training.sdk._core.lib._auth_token_provider import (
                WorkloadIdentityAuthProvider,
                resolve_workload_identity_auth,
            )

            self._workload_identity_auth = resolve_workload_identity_auth(
                workload_identity,
                base_url=_token_exchange_base_url if _token_exchange_base_url is not None else base_url,
            )
            self._httpx_auth = WorkloadIdentityAuthProvider(self._workload_identity_auth)
        self._sync_client = _make_sync_client(self._base_verify)
        if self._httpx_auth is not None:
            self._sync_client.auth = self._httpx_auth
        self._async_client: httpx.AsyncClient | None = None
        self._async_client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def api_key(self) -> str:
        """The key each request sends: reread from ``FIREWORKS_API_KEY_FILE`` when it came from there."""
        return self._api_key.current()

    @api_key.setter
    def api_key(self, api_key: str) -> None:
        self._api_key = RenewedApiKey.resolve(api_key)

    @property
    def account_id(self) -> str:
        """The Fireworks account ID, auto-resolved from the API key on first access."""
        if self._account_id is None:
            self._account_id = self._resolve_account_id()
        return self._account_id

    def _resolve_account_id(self, *, max_wait_time: float | None = None) -> str:
        """Resolve account ID by calling GET /v1/accounts with the current API key.

        ``max_wait_time`` caps the shared retry budget. Metric reporting passes
        0 so a training step does not wait out the default five-minute budget
        when the control plane is unreachable.
        """
        kwargs = {}
        if max_wait_time is not None:
            kwargs["max_wait_time"] = max_wait_time
            kwargs["timeout"] = 5
        resp = self._get("/v1/accounts?pageSize=2", **kwargs)
        resp.raise_for_status()
        data = resp.json()
        accounts = data.get("accounts", []) or []
        if not accounts:
            raise ValueError(
                "API key is not associated with any Fireworks account. "
                "Verify your API key is valid at: https://fireworks.ai/account/api-keys"
            )
        if len(accounts) > 1:
            ids = [a.get("name", "").removeprefix("accounts/") for a in accounts]
            raise ValueError(
                f"API key has access to multiple accounts: {ids}. This is not supported for firetitan training."
            )
        name = accounts[0].get("name", "")
        account_id = name.removeprefix("accounts/")
        if not account_id:
            raise ValueError(f"Could not parse account ID from API response. Got account name: '{name}'")
        logger.info("Auto-resolved account ID: %s", account_id)
        return account_id

    def _verify_for_url(self, url: str) -> bool:
        if self._verify_ssl_override is not None:
            return self._verify_ssl_override
        return _should_verify_ssl(url)

    def _get_async_client(self) -> httpx.AsyncClient:
        # The cached client's pooled connections are bound to the event loop
        # they were created on, and the client does not report is_closed when
        # that loop closes. Callers that drive requests via asyncio.run() per
        # call (fresh loop each time, e.g. a sync adapter in a worker thread)
        # would get the stale client back and die with "RuntimeError: Event
        # loop is closed" on connection cleanup. Rebuild when the loop changes.
        loop = asyncio.get_running_loop()
        if self._async_client is None or self._async_client.is_closed:
            self._async_client = _make_async_client(self._base_verify)
            self._async_client_loop = loop
        elif self._async_client_loop is None:
            # Externally-set client (tests inject MockTransport): adopt it on
            # the current loop instead of discarding it with a rebuild.
            self._async_client_loop = loop
        elif self._async_client_loop is not loop:
            self._async_client = _make_async_client(self._base_verify)
            self._async_client_loop = loop
        if self._httpx_auth is not None and self._async_client.auth is None:
            self._async_client.auth = self._httpx_auth
        return self._async_client

    def _bearer_auth_header(self) -> str:
        """Return the Authorization header value; WIF fills the token in httpx's auth flow."""
        if self._httpx_auth is not None:
            return "Bearer "
        return f"Bearer {self.api_key}"

    def _sync_request(self, url: str, **kwargs) -> httpx.Response:
        """Make a sync request, using a per-URL client if SSL differs from base."""
        if self._httpx_auth is not None:
            kwargs.setdefault("auth", self._httpx_auth)
        verify = self._verify_for_url(url)
        if verify != self._base_verify:
            with httpx.Client(verify=verify) as client:
                return request_with_retries(client.request, kwargs.pop("method", "GET"), url, **kwargs)
        return request_with_retries(self._sync_client.request, kwargs.pop("method", "GET"), url, **kwargs)

    def _headers_from_additional(
        self,
        additional_headers: Mapping[str, str] | None,
        **extra: str,
    ) -> dict[str, str]:
        """Build request headers from an explicit caller-header snapshot.

        ``_headers`` remains the ordinary mutable-client path. Stateful
        facades can capture caller-supplied backend headers once and pass that
        immutable snapshot here without freezing authentication or the SDK's
        standard environment-derived headers.
        """
        headers: dict[str, str] = {
            "Content-Type": "application/json",
        }
        if self._httpx_auth is None:
            headers["X-Api-Key"] = self.api_key
        client_source = _validated_client_source(os.environ.get("FIREWORKS_CLIENT_SOURCE"))
        if client_source:
            headers["X-Fireworks-Client-Source"] = client_source
        session_id = _validated_session_id(os.environ.get("FIREWORKS_SESSION_ID"))
        if session_id:
            headers["X-Fireworks-Session-Id"] = session_id
        if additional_headers:
            # Explicit caller headers win, including case-insensitive duplicates.
            explicit_names = {name.lower() for name in additional_headers}
            headers = {name: value for name, value in headers.items() if name.lower() not in explicit_names}
            headers.update(additional_headers)
        if extra:
            headers.update(extra)
        return headers

    def _headers(self, **extra: str) -> dict[str, str]:
        return self._headers_from_additional(self.additional_headers, **extra)

    # -- Sync HTTP verbs (control-plane) ---------------------------------------

    def _get(self, path: str, **kwargs):
        url = f"{self.base_url}{path}"
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", 30)
        if self._httpx_auth is not None:
            kwargs.setdefault("auth", self._httpx_auth)
        return request_with_retries(self._sync_client.get, url, **kwargs)

    def _post(self, path: str, **kwargs):
        url = f"{self.base_url}{path}"
        retry = kwargs.pop("retry", True)
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", 60)
        if self._httpx_auth is not None:
            kwargs.setdefault("auth", self._httpx_auth)
        post = self._sync_client.post
        if not retry:
            return post(url, **kwargs)
        return request_with_retries(post, url, **kwargs)

    def _delete(self, path: str, **kwargs):
        url = f"{self.base_url}{path}"
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", 60)
        if self._httpx_auth is not None:
            kwargs.setdefault("auth", self._httpx_auth)
        return request_with_retries(self._sync_client.delete, url, **kwargs)

    def _patch(self, path: str, **kwargs):
        url = f"{self.base_url}{path}"
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", 60)
        if self._httpx_auth is not None:
            kwargs.setdefault("auth", self._httpx_auth)
        return request_with_retries(self._sync_client.patch, url, **kwargs)

    # -- Lifecycle -------------------------------------------------------------

    def close(self):
        self._sync_client.close()
        ac = self._async_client
        self._async_client = None
        if ac and not ac.is_closed:
            try:
                import asyncio

                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop and loop.is_running():
                    loop.create_task(ac.aclose())
                else:
                    new_loop = asyncio.new_event_loop()
                    try:
                        new_loop.run_until_complete(ac.aclose())
                    finally:
                        new_loop.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
