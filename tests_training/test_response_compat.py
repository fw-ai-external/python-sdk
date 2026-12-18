"""Compatibility for generated helpers outside the training request path."""

import sys
import subprocess

import httpx
import pytest

from fireworks.training.sdk._core import _response
from fireworks.training.sdk._core._constants import RAW_RESPONSE_HEADER, OVERRIDE_CAST_TO_HEADER


def test_training_responses_do_not_load_deprecated_helpers() -> None:
    subprocess.run(
        [
            sys.executable,
            "-Werror::FutureWarning",
            "-c",
            "import sys; from fireworks.training.sdk._core._response import "
            "async_to_raw_response_wrapper, async_to_streamed_response_wrapper; "
            "assert 'fireworks.training.sdk._core._deprecated_response' not in sys.modules",
        ],
        check=True,
    )


@pytest.mark.parametrize("name", sorted(_response._DEPRECATED_RESPONSES))
def test_legacy_response_import_warns_and_preserves_identity(name: str) -> None:
    with pytest.warns(FutureWarning, match=f"{name} is deprecated"):
        legacy = getattr(_response, name)
    with pytest.warns(FutureWarning, match="will be removed"):
        assert getattr(_response, name) is legacy


def test_legacy_custom_response_still_passes_headers_and_writes_bytes(tmp_path) -> None:
    with pytest.warns(FutureWarning, match="BinaryAPIResponse"):
        response_type = _response.BinaryAPIResponse
    with pytest.warns(FutureWarning, match="to_custom_raw_response_wrapper"):
        wrap = _response.to_custom_raw_response_wrapper

    def request(*, extra_headers):
        assert extra_headers[RAW_RESPONSE_HEADER] == "raw"
        assert extra_headers[OVERRIDE_CAST_TO_HEADER] is response_type
        return response_type(
            raw=httpx.Response(200, content=b"example"),
            cast_to=bytes,
            client=None,
            stream=False,
            stream_cls=None,
            options=None,
        )

    path = tmp_path / "response"
    download = wrap(request, response_type)
    download().write_to_file(path)
    assert path.read_bytes() == b"example"
