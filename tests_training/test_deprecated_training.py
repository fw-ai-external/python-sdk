"""Legacy training entry points warn only when called."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import Field

from fireworks.training.sdk import errors, managed
from fireworks.training.sdk._core import _models


def test_legacy_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    start = Mock(return_value=SimpleNamespace(job="job"))
    wait = Mock(return_value="endpoint")
    attach = Mock(return_value=SimpleNamespace(deployment="deployment"))
    monkeypatch.setattr(managed, "_start_or_reuse_trainer", start)
    monkeypatch.setattr(managed, "_wait_for_started_trainer", wait)
    monkeypatch.setattr(managed, "_create_or_reattach_deployment_result", attach)
    config = Mock()
    manager = Mock()
    with pytest.warns(FutureWarning, match="_get_or_create_trainer is deprecated.*removed"):
        assert (
            managed._get_or_create_trainer(manager, config, max_context_length=128, profile_training_shape=None)
            == "endpoint"
        )
    wait.assert_called_once_with(manager, "job", config)
    with pytest.warns(FutureWarning, match="_create_or_reattach_deployment is deprecated.*removed"):
        assert (
            managed._create_or_reattach_deployment(manager, config, trainer_job_name="job", deployment_shape=None)
            == "deployment"
        )


def test_legacy_parsers() -> None:
    detail = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "test"}
    with pytest.warns(FutureWarning, match="_first_error_info is deprecated.*removed"):
        assert errors._first_error_info({"details": [detail]}) is detail
    with pytest.warns(FutureWarning, match="_construct_field is deprecated.*removed"):
        assert _models._construct_field(None, Field(default=42), "x") == 42
