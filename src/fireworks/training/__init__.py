"""
Fireworks Training - owned GRPO/DPO/SFT clients

Subpackages:
    fireworks.training.sdk      — Native training clients + Fireworks orchestration

Recipe loops (GRPO, DPO, SFT, etc.) now live in the standalone cookbook repo.

Copyright (c) Fireworks AI, Inc. and affiliates.
"""

from __future__ import annotations

from types import ModuleType
from pathlib import Path
from importlib import import_module

# The wheel puts sdk next to this file. A checkout keeps its sources in training/.
_package_dir = Path(__file__).resolve().parent
if not (_package_dir / "sdk" / "__init__.py").is_file():
    _project_dir = _package_dir.parent.parent.parent
    _source_dir = _project_dir / "training"
    if (_project_dir / "pyproject.toml").is_file() and (_source_dir / "sdk" / "__init__.py").is_file():
        __path__.append(str(_source_dir))

sdk: ModuleType
tinker: ModuleType
__all__ = ["sdk", "tinker"]


def __getattr__(name: str) -> ModuleType:
    if name in __all__:
        # lazy: training dependencies are optional for inference-only installs.
        return import_module(".sdk", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
