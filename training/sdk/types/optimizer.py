"""Optimizer families supported by the Fireworks training wire contract."""

from __future__ import annotations

from typing import Union
from typing_extensions import Literal

from pydantic import Field

from fireworks.training.sdk._core._models import StrictBase


class AdamOptimizerConfig(StrictBase):
    type: Literal["adamw"] = "adamw"


class DimuonOptimizerConfig(StrictBase):
    type: Literal["dimuon"] = "dimuon"


class DimuonParams(StrictBase):
    """DiMuon step settings; beta1 controls momentum. Adam-only fields are rejected."""

    type: Literal["dimuon"] = "dimuon"
    learning_rate: float = Field(ge=0, allow_inf_nan=False)
    beta1: float = Field(default=0.9, ge=0, lt=1, allow_inf_nan=False)
    grad_clip_norm: float = Field(default=0.0, allow_inf_nan=False)
    emit_grad_norm_metrics: Literal["off", "basic", "detailed"] | bool = False


OptimizerConfig = Union[AdamOptimizerConfig, DimuonOptimizerConfig]
