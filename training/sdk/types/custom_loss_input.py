from typing import Literal

from fireworks.training.sdk._core._models import StrictBase

CustomLossInputRank = Literal[0, 1, 2]


class CustomLossInput(StrictBase):
    name: str
    rank: CustomLossInputRank
