from typing import List, Literal

from fireworks.training.sdk._core._models import StrictBase
from fireworks.training.sdk.types.custom_loss_graph import CustomLossGraph
from fireworks.training.sdk.types.custom_loss_input import CustomLossInput


class CreateCustomLossRequest(StrictBase):
    custom_loss_seq_id: int
    name: str
    inputs: List[CustomLossInput]
    graph: CustomLossGraph
    type: Literal["create_custom_loss"] = "create_custom_loss"
