from typing import List, Optional

from fireworks.training.sdk._core._models import BaseModel

__all__ = ["GetServerCapabilitiesResponse", "SupportedModel"]


class SupportedModel(BaseModel):
    """Information about a model supported by the server."""

    model_name: Optional[str] = None
    """The name of the supported model."""

    max_context_length: Optional[int] = None
    """The maximum context length (in tokens) supported by this model."""


class GetServerCapabilitiesResponse(BaseModel):
    """Response containing the server's supported models and capabilities."""

    supports_custom_loss_graph: bool = False

    supported_models: List[SupportedModel]
    """List of models available on the server."""
