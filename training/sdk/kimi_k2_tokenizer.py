"""Deprecated import alias for fireworks.training.sdk.kimi.k2."""

import sys
import warnings

from .kimi import k2 as _implementation

warnings.warn(
    "fireworks.training.sdk.kimi_k2_tokenizer is deprecated and will be removed in a future release. "
    "Use fireworks.training.sdk.kimi.k2 instead.",
    FutureWarning,
    stacklevel=2,
)
sys.modules[__name__] = _implementation
