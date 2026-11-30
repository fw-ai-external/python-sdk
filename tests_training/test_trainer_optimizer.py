"""Trainer creation, shape independence, inheritance, and reattach contract."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from fireworks.training.sdk import types, managed
from fireworks.training.sdk.trainer import TrainerJobConfig, TrainerJobManager
from fireworks.training.sdk._trainer_optimizer import validate_reattached_optimizer


@pytest.mark.parametrize("optimizer", [None, "adamw", "dimuon"])
def test_managed_creation_sends_public_optimizer_without_extra_args(optimizer: str | None) -> None:
    config = managed.FiretitanProvisioningConfig(
        base_model="model",
        max_lora_rank=32,
        optimizer=(types.DimuonOptimizerConfig() if optimizer == "dimuon" else types.AdamOptimizerConfig())
        if optimizer is not None
        else None,
    )
    trainer = managed._build_trainer_job_config(
        config, max_context_length=None, profile_training_shape="accounts/a/trainingShapes/s/versions/v"
    )
    trainer.validate()
    payload = TrainerJobManager._build_trainer_create_payload(trainer)
    assert "optimizer" not in payload
    assert "extraArgs" not in payload["trainingConfig"]
    if optimizer is None:
        assert "optimizer" not in payload["trainingConfig"]
    else:
        assert payload["trainingConfig"]["optimizer"] == optimizer


@pytest.mark.parametrize(
    "config",
    [
        {"optimizer": "muon", "lora_rank": 32},
        {"optimizer": types.DimuonOptimizerConfig(), "lora_rank": 0},
        {"optimizer": types.DimuonOptimizerConfig(), "lora_rank": 32, "projection_head_dim": 8},
        {"optimizer": types.DimuonOptimizerConfig(), "lora_rank": 32, "forward_only": True},
    ],
)
def test_invalid_optimizer_rejected_locally(config: dict) -> None:
    with pytest.raises(ValueError):
        TrainerJobConfig(base_model="model", **config).validate()
    with pytest.raises(ValueError):
        managed.FiretitanProvisioningConfig(base_model="model", **config)


@pytest.mark.parametrize("requested", [None, "adamw", "dimuon"])
@pytest.mark.parametrize("actual", ["adamw", "dimuon"])
def test_reattach_never_changes_existing_optimizer(requested: str | None, actual: str) -> None:
    manager = Mock(account_id="a")
    manager.try_get.return_value = {"trainingConfig": {"optimizer": actual}}
    config = managed.FiretitanProvisioningConfig(
        base_model="model",
        max_lora_rank=32,
        optimizer=(types.DimuonOptimizerConfig() if requested == "dimuon" else types.AdamOptimizerConfig())
        if requested is not None
        else None,
        trainer_job_id="existing",
    )
    if (requested or "adamw") == actual:
        assert not managed._start_or_reuse_trainer(
            manager, config, max_context_length=None, profile_training_shape="shape"
        ).created
    else:
        with pytest.raises(ValueError, match="Existing trainer optimizer"):
            managed._start_or_reuse_trainer(manager, config, max_context_length=None, profile_training_shape="shape")
    manager.create.assert_not_called()
    manager.delete.assert_not_called()


def test_forward_only_reference_does_not_inherit_optimizer() -> None:
    config = managed.FiretitanProvisioningConfig(
        base_model="model", max_lora_rank=32, optimizer=types.DimuonOptimizerConfig()
    )
    reference = managed._reference_managed_config(config)
    assert reference.forward_only and reference.optimizer is None


@pytest.mark.parametrize("actual", [None, "", "adamw", "dimuon"])
@pytest.mark.parametrize("legacy_args", [["--optimizer=dimuon"], ["--optimizer", "adamw"]])
def test_reattach_typed_optimizer_is_authoritative(actual: str | None, legacy_args: list[str]) -> None:
    training_config = {"extraArgs": legacy_args}
    if actual is not None:
        training_config["optimizer"] = actual
    job = {"trainingConfig": training_config}
    expected = actual or "adamw"
    validate_reattached_optimizer(job, expected)
    with pytest.raises(ValueError, match="Existing trainer optimizer"):
        validate_reattached_optimizer(job, "adamw" if expected == "dimuon" else "dimuon")


@pytest.mark.parametrize("job", [{}, {"trainingConfig": None}, {"trainingConfig": {}}])
def test_reattach_legacy_job_defaults_to_adamw(job: dict) -> None:
    validate_reattached_optimizer(job, "adamw")
    with pytest.raises(ValueError, match="Existing trainer optimizer"):
        validate_reattached_optimizer(job, "dimuon")
