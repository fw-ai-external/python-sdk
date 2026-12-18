"""Compatibility contract until the flat Kimi modules are removed."""

import importlib

import pytest

from fireworks.training.sdk.kimi.encoding import iter_chunks


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("_kimi_k2_tools", "tools"),
        ("kimi_k2_identity", "k2_identity"),
        ("kimi_k2_tokenizer", "k2"),
        ("kimi_native_tokenizer", "k3"),
    ],
)
def test_deprecated_module_identity(old: str, new: str) -> None:
    target = importlib.import_module(f"fireworks.training.sdk.kimi.{new}")
    with pytest.warns(FutureWarning, match=rf"{old} is deprecated.*removed.*kimi\.{new}"):
        legacy = importlib.import_module(f"fireworks.training.sdk.{old}")
    assert legacy is target


@pytest.mark.parametrize("char", [" ", "語", "\u2003"])
@pytest.mark.parametrize("size", [0, 1, 24_999, 25_000, 25_001, 399_999, 400_000, 400_001])
def test_tokenizer_chunk_boundaries(char: str, size: int) -> None:
    text = char * size
    assert list(iter_chunks(text)) == [text[i : i + 25_000] for i in range(0, size, 25_000)]


def test_chunking_resets_run_on_whitespace_change_and_block_boundary() -> None:
    prefix = "x " * 199_998
    assert list(iter_chunks(prefix + "a" * 25_005)) == [prefix + "aaaa", "a" * 25_000, "a"]
