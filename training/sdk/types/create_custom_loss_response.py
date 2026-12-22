from typing import Literal

from fireworks.training.sdk._core._models import BaseModel


class CreateCustomLossResponse(BaseModel):
    loss_id: str
    type: Literal["create_custom_loss"] = "create_custom_loss"
