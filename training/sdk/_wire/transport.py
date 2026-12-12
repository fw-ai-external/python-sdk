"""Send Training API v2 calls through the training HTTP client stack.

Every call goes through ``AsyncTrainingHTTPClient.post``/``get`` with the
protobuf bytes as ``content``, so it keeps the client's transport selection,
retries, timeouts, auth and caller headers, and idempotency keys. Error bodies
are decoded by ``decode_error_response``, which the client uses to raise the
same exception classes v1 raised for the same HTTP status.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal, Mapping, TypeVar

import httpx
from google.protobuf.message import Message, DecodeError

from fireworks.training.sdk import types
from fireworks.training.sdk._wire import codec, training_v2_pb2 as pb
from fireworks.training.sdk.errors import _tinker_source_error, _FireworksTrainingErrorSource
from fireworks.training.sdk._core._types import NOT_GIVEN, NotGiven
from fireworks.training.sdk._core._constants import RAW_RESPONSE_HEADER
from fireworks.training.sdk._core._exceptions import APIResponseValidationError
from fireworks.training.sdk._core._base_client import make_request_options

if TYPE_CHECKING:
    from fireworks.training.sdk._core._client import AsyncTrainingHTTPClient

__all__ = [
    "ERROR_CATEGORY_HEADER",
    "FUTURE_OP_HEADER",
    "FUTURE_STATE_HEADER",
    "MODEL_ID_HEADER",
    "PROTOBUF_CONTENT_TYPE",
    "REQUEST_ID_HEADER",
    "TRAINING_SESSION_HEADER",
    "V2Future",
    "call",
    "decode_error_response",
    "retrieve_future",
    "submit",
]

M = TypeVar("M", bound=Message)

API_PREFIX = "/api/v2/"
PROTOBUF_CONTENT_TYPE = "application/x-protobuf"
MODEL_ID_HEADER = codec.MODEL_ID_HEADER
REQUEST_ID_HEADER = "X-Fireworks-Request-Id"
TRAINING_SESSION_HEADER = "X-Fireworks-Training-Session"
FUTURE_STATE_HEADER = "X-Fireworks-Future-State"
FUTURE_OP_HEADER = "X-Fireworks-Future-Op"
ERROR_CATEGORY_HEADER = "X-Fireworks-Error-Category"
_PROTOBUF_HEADERS = {"Content-Type": PROTOBUF_CONTENT_TYPE, "Accept": PROTOBUF_CONTENT_TYPE}


class V2Future(types.UntypedAPIFuture):
    """A trainer operation accepted on /api/v2, polled with retrieve_future."""

    operation: str


def is_protobuf(response: httpx.Response) -> bool:
    return response.headers.get("content-type", "").split(";")[0].strip().lower() == PROTOBUF_CONTENT_TYPE


def _routing_headers(
    *,
    model_id: str | None = None,
    session_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if model_id is not None:
        headers[MODEL_ID_HEADER] = model_id
    if session_id is not None:
        headers[TRAINING_SESSION_HEADER] = session_id
    if request_id is not None:
        headers[REQUEST_ID_HEADER] = request_id
    return headers


def _options(
    headers: Mapping[str, str],
    *,
    timeout: float | httpx.Timeout | None | NotGiven = NOT_GIVEN,
    max_retries: int | NotGiven = NOT_GIVEN,
) -> Any:
    options = make_request_options(extra_headers={**_PROTOBUF_HEADERS, **headers}, timeout=timeout)
    if not isinstance(max_retries, NotGiven):
        options["max_retries"] = max_retries
    return options


def parse(response: httpx.Response, message_type: type[M], content: bytes | None = None) -> M:
    """Decode a 2xx v2 response body (``content`` when it was read separately)."""
    if content is None:
        content = response.content
    if not is_protobuf(response):
        raise APIResponseValidationError(
            response,
            body=None,
            message=f"Expected {PROTOBUF_CONTENT_TYPE} from {response.request.url.path}, "
            f"got {response.headers.get('content-type')!r}",
        )
    try:
        return message_type.FromString(content)
    except DecodeError as exc:
        raise APIResponseValidationError(
            response,
            body=None,
            message=f"Malformed {message_type.DESCRIPTOR.name} from {response.request.url.path}: {exc}",
        ) from exc


async def call(
    client: AsyncTrainingHTTPClient,
    operation: str,
    request: Message | None,
    response_type: type[M],
    *,
    model_id: str | None = None,
    session_id: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    timeout: float | httpx.Timeout | None | NotGiven = NOT_GIVEN,
    max_retries: int | NotGiven = NOT_GIVEN,
) -> tuple[M, httpx.Response]:
    """One v2 call; ``request=None`` is a GET route."""
    path = API_PREFIX + operation
    headers = _routing_headers(model_id=model_id, session_id=session_id)
    if extra_headers:
        headers.update(extra_headers)
    options = _options(headers, timeout=timeout, max_retries=max_retries)
    if request is None:
        response = await client.get(path, cast_to=httpx.Response, options=options)
    else:
        response = await client.post(path, body=request.SerializeToString(), cast_to=httpx.Response, options=options)
    return parse(response, response_type), response


async def submit(
    client: AsyncTrainingHTTPClient,
    operation: str,
    request: Message,
    *,
    model_id: str | None = None,
    session_id: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    max_retries: int | NotGiven = NOT_GIVEN,
) -> V2Future:
    """Submit an operation; the future ID comes from the response header."""
    _, response = await call(
        client,
        operation,
        request,
        pb.SubmitResponse,
        model_id=model_id,
        session_id=session_id,
        extra_headers=extra_headers,
        max_retries=max_retries,
    )
    request_id = response.headers.get(REQUEST_ID_HEADER)
    if not request_id:
        raise APIResponseValidationError(
            response, body=None, message=f"{operation} was accepted without a {REQUEST_ID_HEADER} header"
        )
    return V2Future(request_id=request_id, operation=operation)


async def retrieve_future(
    client: AsyncTrainingHTTPClient,
    request_id: str,
    *,
    allow_metadata_only: bool,
    headers: Mapping[str, str],
    header_timeout: float,
    body_idle_timeout: float,
) -> tuple[pb.FutureResponse, httpx.Headers]:
    """Poll a future once, bounding header wait and body inactivity separately."""
    options = _options(
        {**headers, **_routing_headers(request_id=request_id), RAW_RESPONSE_HEADER: "stream"},
        # pyqwest combines read/write into a whole-request deadline; the
        # timeouts below bound the header wait and body inactivity instead.
        timeout=httpx.Timeout(header_timeout, read=None),
        max_retries=0,
    )
    body = pb.RetrieveFutureRequest(allow_metadata_only=allow_metadata_only).SerializeToString()
    response: httpx.Response = await asyncio.wait_for(
        client.post(API_PREFIX + "retrieve_future", body=body, cast_to=httpx.Response, options=options),
        timeout=header_timeout,
    )
    try:
        chunks: list[bytes] = []
        body_iterator = response.aiter_bytes().__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(body_iterator.__anext__(), timeout=body_idle_timeout)
            except StopAsyncIteration:
                break
            chunks.append(chunk)
    finally:
        await response.aclose()
    return parse(response, pb.FutureResponse, b"".join(chunks)), response.headers


# ---------------------------------------------------------------- errors


def error_category(error: pb.Error, headers: Mapping[str, str]) -> str | None:
    return headers.get(ERROR_CATEGORY_HEADER) or error.category or None


def error_source(error: pb.Error, headers: Mapping[str, str]) -> _FireworksTrainingErrorSource | None:
    return _tinker_source_error(
        error=error.message or None,
        category=error_category(error, headers),
        error_class=error.error_class or None,
    )


def decode_error_response(
    response: httpx.Response,
) -> tuple[str, dict[str, Any], _FireworksTrainingErrorSource | None] | None:
    """Message, JSON-shaped body and error source of a protobuf ``Error`` reply.

    Returns None for anything else so the caller keeps its usual handling.
    """
    if not is_protobuf(response) or (response.is_closed and not response.is_stream_consumed):
        return None
    try:
        error = pb.Error.FromString(response.content)
    except DecodeError:
        return None
    body: dict[str, Any] = {"detail": error.message}
    category = error_category(error, response.headers)
    if category:
        body["category"] = category
    if error.error_class:
        body["error_class"] = error.error_class
    if error.fields:
        body["fields"] = [{"path": f.path, "message": f.message, "kind": f.kind} for f in error.fields]
    return f"Error code: {response.status_code} - {body}", body, error_source(error, response.headers)


FutureState = Literal["pending", "metadata", "done", "error"]


def future_state(response: pb.FutureResponse, headers: Mapping[str, str]) -> FutureState:
    """The state named by X-Fireworks-Future-State, checked against the body."""
    outcome = response.WhichOneof("outcome")
    if outcome is None:
        raise ValueError("retrieve_future response has no outcome")
    body_state: FutureState = (
        "pending"
        if outcome == "pending"
        else "metadata"
        if outcome == "metadata"
        else "error"
        if outcome == "error"
        else "done"
    )
    header_state = headers.get(FUTURE_STATE_HEADER)
    if header_state is not None and header_state != body_state:
        raise ValueError(f"{FUTURE_STATE_HEADER}={header_state!r} disagrees with a {outcome} body")
    return body_state


def check_future_operation(operation: str, response: pb.FutureResponse, headers: Mapping[str, str]) -> None:
    """A terminal future must belong to the operation that was submitted."""
    header_operation = headers.get(FUTURE_OP_HEADER)
    if header_operation is not None and header_operation != operation:
        raise ValueError(f"Future for {operation} answered as {FUTURE_OP_HEADER}={header_operation!r}")
    outcome = response.WhichOneof("outcome")
    expected = "training" if operation in ("forward", "forward_backward") else operation
    if outcome not in ("error", expected):
        raise ValueError(f"Future for {operation} returned a {outcome} result")
