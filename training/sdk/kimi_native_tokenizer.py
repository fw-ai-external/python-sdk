"""Deprecated import alias for fireworks.training.sdk.kimi.k3."""

import sys
import warnings

from .kimi import k3 as _implementation

warnings.warn(
    "fireworks.training.sdk.kimi_native_tokenizer is deprecated and will be removed in a future release. "
    "Use fireworks.training.sdk.kimi.k3 instead.",
    FutureWarning,
    stacklevel=2,
)
sys.modules[__name__] = _implementation
