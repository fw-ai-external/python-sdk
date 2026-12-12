from __future__ import annotations

from fireworks.training.sdk._core._models import BaseModel
from fireworks.training.sdk.types.optimizer import OptimizerConfig

__all__ = ["WeightsInfoResponse"]


class WeightsInfoResponse(BaseModel):
    """Minimal information for loading public checkpoints."""

    base_model: str

    is_lora: bool

    lora_rank: int | None = None

    optimizer_config: OptimizerConfig | None = None

    train_unembed: bool | None = None

    train_mlp: bool | None = None

    train_attn: bool | None = None
