"""Pick Training API v2 or v1 once per trainer and keep the choice.

1. The first call to a trainer (``negotiate``: create_session, or create_model
   when the model has its own route) tries v2. Calls on a state nobody has
   negotiated yet run on v1, as before.
2. A protobuf answer (success or ``Error``) means the trainer speaks v2.
3. A 404, 405 or 415 without a protobuf body means it does not: use v1. This
   also covers a trainer that answered v2 earlier and was moved back to a v1
   engine (rollback), so the choice can fall back once without a new release.
4. A v1 call answered with 426 means the trainer is v2-only: switch to v2 and
   retry that call once on v2. This also undoes step 3 when its 404 was
   transient, such as an ingress answering while a v2 trainer's pod restarts.
   Every trainer call carries ``X-Fireworks-Accept-Training-Api: v2`` so the
   gateway's v1 translator lets that 426 through instead of translating.
"""

from __future__ import annotations

import logging
from typing import Any, Literal, TypeVar, Callable, Awaitable

from fireworks.training.sdk._wire.codec import V2UnsupportedError
from fireworks.training.sdk._wire.transport import is_protobuf
from fireworks.training.sdk._core._exceptions import APIStatusError, APIConnectionError

__all__ = ["Wire", "WireState", "model_wire_state", "selects_v1", "session_wire_state"]

logger = logging.getLogger(__name__)

T = TypeVar("T")
Wire = Literal["v1", "v2"]

# Statuses a server without the v2 routes answers: a Python trainer and the
# serverless gateway answer 404; a JSON-enforcing gateway route answers 415.
_V1_SERVER_STATUSES = frozenset({404, 405, 415})
_UPGRADE_REQUIRED = 426


def selects_v1(exc: BaseException) -> bool:
    """A v2 call answered by a server that does not speak v2."""
    return isinstance(exc, APIStatusError) and exc.status_code in _V1_SERVER_STATUSES and not is_protobuf(exc.response)


class WireState:
    """The Training API version one trainer speaks, shared by its callers."""

    def __init__(self, name: str = "trainer", wire: Wire | None = None) -> None:
        if wire not in (None, "v1", "v2"):
            raise ValueError("wire must be 'v1', 'v2' or None")
        self._name = name
        self._wire: Wire | None = wire

    @property
    def wire(self) -> Wire | None:
        """``None`` until the first trainer call decides."""
        return self._wire

    def _select(self, wire: Wire, reason: str) -> None:
        if self._wire == wire:
            return
        self._wire = wire
        logger.info("%s uses Training API %s: %s", self._name, wire, reason)

    async def negotiate(self, v1: Callable[[], Awaitable[T]], v2: Callable[[], Awaitable[T]]) -> T:
        """The first call to a trainer: try v2 and keep what the trainer answers."""
        if self._wire is not None:
            return await self.call(v1, v2)
        try:
            result = await v2()
        except APIStatusError as exc:
            if is_protobuf(exc.response):
                self._select("v2", "the trainer answered a v2 call")
                raise
            if not selects_v1(exc):
                raise
            self._select("v1", f"the trainer answered a v2 call with HTTP {exc.status_code}")
            return await self.call(v1, v2)
        except V2UnsupportedError as unsupported:
            # The request has no v2 form, so this call cannot probe; run it on
            # v1 as before. A v2-only trainer then explains with the v2 error.
            try:
                return await v1()
            except APIStatusError as exc:
                if exc.status_code != _UPGRADE_REQUIRED:
                    raise
                self._select("v2", "a v1 call was answered with HTTP 426")
                raise unsupported from exc
        except APIConnectionError:
            # An endpoint that cannot complete a v2 exchange at all gets the v1
            # call it received before; a v2-only trainer answers that with 426,
            # and ``call`` then retries on v2.
            self._select("v1", "the first v2 call did not complete")
            return await self.call(v1, v2)
        self._select("v2", "the trainer answered a v2 call")
        return result

    async def call(self, v1: Callable[[], Awaitable[T]], v2: Callable[[], Awaitable[T]]) -> T:
        """A later call on the selected wire. Before any negotiation this is v1.

        At most v2, v1, v2: a v2 trainer whose 404 was transient answers the v1
        retry with 426, and the call goes back to v2 once.
        """
        if self._wire == "v2":
            try:
                return await v2()
            except APIStatusError as exc:
                if not selects_v1(exc):
                    raise
                # Rollback: the trainer was moved back to a v1 engine.
                self._select("v1", f"the trainer answered a v2 call with HTTP {exc.status_code}")
        try:
            return await v1()
        except APIStatusError as exc:
            if exc.status_code != _UPGRADE_REQUIRED:
                raise
            self._select("v2", "a v1 call was answered with HTTP 426")
        return await v2()

    async def call_v1_only(self, v1: Callable[[], Awaitable[T]], unsupported: str) -> T:
        """Run a call only v1 trainers support; a v2 trainer fails it with ``unsupported``."""
        if self._wire == "v2":
            raise V2UnsupportedError(unsupported)
        try:
            return await v1()
        except APIStatusError as exc:
            if exc.status_code != _UPGRADE_REQUIRED:
                raise
            self._select("v2", "a v1 call was answered with HTTP 426")
            raise V2UnsupportedError(unsupported) from exc


def _holder_state(holder: Any, method: str) -> WireState:
    # Only a real client holder negotiates; stand-ins keep the v1 behaviour.
    if getattr(type(holder), method, None) is not None:
        state = getattr(holder, method)
        state = state() if callable(state) else state
        if isinstance(state, WireState):
            return state
    return WireState("Training endpoint", wire="v1")


def session_wire_state(holder: Any) -> WireState:
    """The wire state for ``holder``'s session-level calls."""
    return _holder_state(holder, "session_wire_state")


def model_wire_state(holder: Any) -> WireState:
    """The wire state a model created on ``holder`` negotiates with."""
    return _holder_state(holder, "model_wire_state")
