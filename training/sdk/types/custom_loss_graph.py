from typing import Any, Dict, List, Literal

from pydantic import Field

from fireworks.training.sdk._core._models import StrictBase

CustomLossNodeOp = Literal["placeholder", "call_function", "call_method", "output"]


class CustomLossNode(StrictBase):
    op: CustomLossNodeOp
    name: str
    target: str
    args: List[Any] = Field(default_factory=list)
    kwargs: Dict[str, Any] = Field(default_factory=dict)


class CustomLossGraph(StrictBase):
    format: Literal[1] = 1
    nodes: List[CustomLossNode]
