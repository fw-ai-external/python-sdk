"""Bounded prompt-prefix reuse for renderers with exact text/token parity."""

from __future__ import annotations

import sys
import json
from bisect import bisect_right
from typing import Any
from threading import Lock
from collections import OrderedDict
from dataclasses import dataclass

_MAX_ENTRY_BYTES = 4 * 1024 * 1024
_MAX_CACHE_BYTES = 64 * 1024 * 1024
_TOKEN_BYTES = sys.getsizeof(0xFFFFFFFF)
_IDENTITY_POST_PROCESSOR = {
    "type": "TemplateProcessing",
    "single": [{"Sequence": {"id": "A", "type_id": 0}}],
    "pair": [
        {"Sequence": {"id": "A", "type_id": 0}},
        {"Sequence": {"id": "B", "type_id": 1}},
    ],
    "special_tokens": {},
}


@dataclass(frozen=True, slots=True)
class _PrefixEntry:
    text: str
    token_ids: tuple[int, ...]
    # (end offset, start offset, token index) for verified special tokens.
    boundaries: tuple[tuple[int, int, int], ...]
    bytes: int


class _PromptPrefixCache:
    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._bytes = 0
        self._entries: OrderedDict[object, _PrefixEntry] = OrderedDict()
        self._lock = Lock()

    def get(self, key: object) -> _PrefixEntry | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: object, entry: _PrefixEntry | None) -> None:
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= previous.bytes
            if entry is None or entry.bytes > self._max_bytes:
                return
            while self._bytes + entry.bytes > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._bytes -= evicted.bytes
            self._entries[key] = entry
            self._bytes += entry.bytes


# Engines are trajectory-scoped. Use a process-wide limit so a shared runner
# cannot multiply the per-entry budget by the number of active trajectories.
_PROMPT_PREFIX_CACHE = _PromptPrefixCache(_MAX_CACHE_BYTES)


def _resolve_prefix_boundaries(renderer: Any) -> dict[int, str]:
    """Check the tokenizer contract before using the renderer's text path.

    A renderer that advertises boundaries must guarantee that rendering text
    validates the same requests and that encoding it without added specials
    matches its token method. This check verifies the tokenizer's boundary
    properties before using that opt-in text path.
    """

    tokenizer = getattr(renderer, "tokenizer", None)
    candidates = getattr(renderer, "prompt_prefix_boundaries", None)
    if not candidates or not callable(getattr(renderer, "render_conversation_text", None)):
        return {}
    backend = getattr(tokenizer, "backend_tokenizer", None)
    if (
        not callable(tokenizer)
        or backend is None
        or getattr(tokenizer, "split_special_tokens", True) is not False
        or getattr(backend, "encode_special_tokens", True) is not False
    ):
        return {}
    try:
        processor = backend.post_processor
        if processor is not None and json.loads(processor.__getstate__()) != _IDENTITY_POST_PROCESSOR:
            return {}
        added = backend.get_added_tokens_decoder()
    except (AttributeError, TypeError, ValueError):
        return {}

    result: dict[int, str] = {}
    for boundary in candidates:
        if not isinstance(boundary, str) or not boundary:
            continue
        matches = [(tid, token) for tid, token in added.items() if boundary in token.content]
        if len(matches) != 1:
            continue
        tid, token = matches[0]
        if (
            token.content == boundary
            and token.special
            and not token.normalized
            and not token.single_word
            and not token.lstrip
            and not token.rstrip
        ):
            result[int(tid)] = boundary
    return result


def _shared_text_length(previous: str, current: str) -> int:
    low, high = 0, min(len(previous), len(current))
    if current.startswith(previous) or previous.startswith(current):
        return high
    # The compared slices shrink geometrically on an early rewrite.
    while low < high:
        middle = (low + high + 1) // 2
        if previous[low:middle] == current[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def _encode_prompt(
    tokenizer: Any,
    text: str,
    boundaries: dict[int, str],
    previous: _PrefixEntry | None,
    max_context_tokens: int,
) -> tuple[tuple[int, ...], _PrefixEntry | None]:
    char_start = token_start = keep_boundaries = 0
    if previous is not None:
        common = _shared_text_length(previous.text, text)
        keep_boundaries = bisect_right(previous.boundaries, (common, sys.maxsize, sys.maxsize))
        if keep_boundaries:
            _, char_start, token_start = previous.boundaries[keep_boundaries - 1]

    encoded = tokenizer(text[char_start:], add_special_tokens=False, return_offsets_mapping=True)
    suffix_ids = tuple(int(token) for token in encoded["input_ids"])
    offsets = encoded["offset_mapping"]
    if char_start:
        assert previous is not None
        boundary = boundaries[previous.token_ids[token_start]]
        if (
            not suffix_ids
            or suffix_ids[0] != previous.token_ids[token_start]
            or tuple(offsets[0]) != (0, len(boundary))
        ):
            # The tokenizer did not preserve the boundary in standalone text.
            return _encode_prompt(tokenizer, text, boundaries, None, max_context_tokens)
        token_ids = previous.token_ids[:token_start] + suffix_ids
        retained_boundaries = previous.boundaries[:keep_boundaries - 1]
    else:
        token_ids = suffix_ids
        retained_boundaries = ()

    if len(token_ids) > max_context_tokens:
        return token_ids, None

    positions = retained_boundaries + tuple(
        (end + char_start, start + char_start, index + token_start)
        for index, (token, (start, end)) in enumerate(zip(suffix_ids, offsets, strict=True))
        if (boundary := boundaries.get(token))
        and end - start == len(boundary)
        and text.startswith(boundary, start + char_start)
    )
    size = (
        sys.getsizeof(text)
        + sys.getsizeof(token_ids)
        + _TOKEN_BYTES * len(token_ids)
        + sys.getsizeof(positions)
        + (sys.getsizeof((0, 0, 0)) + 3 * _TOKEN_BYTES) * len(positions)
    )
    retained = _PrefixEntry(text, token_ids, positions, size) if positions and size <= _MAX_ENTRY_BYTES else None
    return token_ids, retained
