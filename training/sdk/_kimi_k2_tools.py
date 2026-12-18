"""Deprecated import alias for fireworks.training.sdk.kimi.tools."""

import sys
import warnings

from .kimi import tools as _implementation

warnings.warn(
    "fireworks.training.sdk._kimi_k2_tools is deprecated and will be removed in a future release. "
    "Use fireworks.training.sdk.kimi.tools instead.",
    FutureWarning,
    stacklevel=2,
)
sys.modules[__name__] = _implementation
