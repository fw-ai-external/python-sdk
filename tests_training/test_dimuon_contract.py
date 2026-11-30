"""Wire admission tests for the supported optimizer families."""

import pytest
from pydantic import ValidationError

from fireworks.training import sdk
from fireworks.training.sdk import types


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"adam_params": types.AdamParams(), "optimizer_params": sdk.DimuonParams(learning_rate=0.001)},
        {"adam_params": {"type": "dimuon", "learning_rate": 0.001}},
        {"optimizer_params": {"type": "adamw", "learning_rate": 0.001}},
    ],
)
def test_invalid_optimizer_request(fields: dict) -> None:
    with pytest.raises(ValidationError):
        types.OptimStepRequest(model_id="m", **fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"learning_rate": -1},
        {"learning_rate": float("nan")},
        {"learning_rate": float("inf")},
        {"beta1": 1},
        {"beta1": -0.1},
        {"beta1": float("nan")},
        {"grad_clip_norm": float("inf")},
        {"beta2": 0.95},
        {"eps": 1e-8},
        {"weight_decay": 0.01},
    ],
)
def test_invalid_dimuon_hyperparameters(fields: dict) -> None:
    with pytest.raises(ValidationError):
        sdk.DimuonParams(**{"learning_rate": 0.001, **fields})


def test_public_exports_and_adam_compatibility() -> None:
    assert sdk.DimuonOptimizerConfig is types.DimuonOptimizerConfig
    assert sdk.AdamOptimizerConfig is types.AdamOptimizerConfig
    request = types.OptimStepRequest(model_id="m", adam_params=sdk.AdamParams())
    wire = request.model_dump(exclude_none=True)
    assert "optimizer_params" not in wire
    assert "type" not in wire["adam_params"]
    assert wire["adam_params"]["beta2"] == 0.95
