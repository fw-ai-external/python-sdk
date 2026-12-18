"""Deprecated import alias for fireworks.training.sdk.kimi.k2_identity."""

import sys
import warnings

from .kimi import k2_identity as _implementation

warnings.warn(
    "fireworks.training.sdk.kimi_k2_identity is deprecated and will be removed in a future release. "
    "Use fireworks.training.sdk.kimi.k2_identity instead.",
    FutureWarning,
    stacklevel=2,
)
sys.modules[__name__] = _implementation
