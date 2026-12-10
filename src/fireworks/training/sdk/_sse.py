"""Server-Sent Events decoding for streaming completions."""

from __future__ import annotations

import re
from typing import Any, Mapping


class _UpstreamStreamError(RuntimeError):
    """An inference stream explicitly failed, regardless of its wire HTTP status."""

    def __init__(self, payload: Any = None, *, finish_reason: str | None = None) -> None:
        error = payload.get("error") if isinstance(payload, Mapping) else None
        error = error if isinstance(error, Mapping) else {}
        self.upstream_status = None
        for status in (error.get("status_code"), error.get("status")):
            if isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599:
                self.upstream_status = status
                break
        self.upstream_error_code = self._tag(error.get("code"))
        self.upstream_error_type = self._tag(error.get("type"))
        self.upstream_finish_reason = self._tag(finish_reason)
        super().__init__("upstream inference reported an unsuccessful completion stream")

    @staticmethod
    def _tag(value: Any) -> str | None:
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else None


class _SSEProtocolError(ValueError):
    """A completion event could not be decoded without losing stream data."""

    code = "tito_sdk_sampling_parse_error"
    origin = "sdk_parser"


class _SSETruncationError(RuntimeError):
    """Server closed the SSE completion stream mid-generation.

    Raised by :meth:`DeploymentSampler.async_completions_stream` when the
    response stream ends without ``[DONE]``, ``finish_reason``, or
    ``raw_output``. The per-completion retry loop in
    :meth:`DeploymentSampler._do_one_completion` recognises this exact
    type and retries it; other ``RuntimeError`` subclasses propagate
    unchanged.
    """


# =============================================================================
# SSE decoder for streaming completions
# =============================================================================


class _SSEEvent:
    """A single Server-Sent Event."""

    __slots__ = ("data", "event")

    def __init__(self, data: str = "", event: str | None = None):
        self.data = data
        self.event = event


class _SSEDecoder:
    """Minimal async SSE decoder for ``httpx.Response.aiter_bytes``.

    Implements the subset of the `SSE spec`_ used by the Fireworks
    completions endpoint:

    * ``data:`` fields (single- and multi-line)
    * ``event:`` fields
    * Comment lines (``:…``) are skipped
    * ``[DONE]`` sentinel terminates the stream

    .. _SSE spec: https://html.spec.whatwg.org/multipage/server-sent-events.html
    """

    def __init__(self) -> None:
        self._event: str | None = None
        self._data: list[str] = []

    @staticmethod
    async def _aiter_chunks(stream: Any) -> Any:
        """Reassemble raw bytes into SSE chunks (delimited by blank lines)."""
        buf = bytearray()
        pending_cr = False
        async for raw in stream.aiter_bytes():
            if not raw:
                continue
            if pending_cr:
                raw = b"\r" + raw
            pending_cr = raw.endswith(b"\r")
            if pending_cr:
                raw = raw[:-1]
            for line in raw.splitlines(keepends=True):
                buf += line
                if buf.endswith((b"\r\r", b"\n\n", b"\r\n\r\n")):
                    yield bytes(buf)
                    buf = bytearray()
        if pending_cr:
            buf += b"\r"
        if buf:
            yield bytes(buf)

    async def aiter_events(self, response: Any) -> Any:
        """Yield :class:`_SSEEvent` objects from an ``httpx.Response``."""
        encoding = "utf-8-sig"
        async for chunk in self._aiter_chunks(response):
            for raw_line in chunk.splitlines():
                line = raw_line.decode(encoding)
                encoding = "utf-8"
                event = self._decode_line(line)
                if event is not None:
                    yield event

    def _decode_line(self, line: str) -> _SSEEvent | None:
        # Blank line → dispatch accumulated event.
        if not line:
            if not self._data and self._event is None:
                return None
            event = _SSEEvent(data="\n".join(self._data), event=self._event)
            self._data = []
            self._event = None
            return event

        # Comment line.
        if line.startswith(":"):
            return None

        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]

        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value

        return None
