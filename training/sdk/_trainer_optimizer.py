"""Validate optimizer compatibility before attaching to a dedicated trainer."""

from typing import Any


def validate_reattached_optimizer(job: dict[str, Any], requested: str, *, forward_only: bool = False) -> None:
    if forward_only:
        return
    # Persisted typed configuration is authoritative, including for legacy jobs.
    # Missing/empty values mean AdamW; extraArgs never select the optimizer.
    actual = (job.get("trainingConfig") or {}).get("optimizer") or "adamw"
    if actual != requested:
        raise ValueError(
            "Existing trainer optimizer does not match the requested optimizer; "
            "create a new trainer or select its existing optimizer"
        )
