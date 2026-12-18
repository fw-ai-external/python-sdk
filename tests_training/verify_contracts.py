"""CrossHair contracts over the installed training SDK."""

from fireworks.training.sdk._snapshot_chain import (
    resolve_export_rounding,
    resolve_export_precision,
    build_incremental_metadata,
    resolve_next_checkpoint_type,
)


def next_kind(rank: int, saved: bool, first_delta: bool, override: bool) -> str:
    """
    pre: rank >= 0
    post: _ == ("merged_base" if override else "delta" if rank == 0 and (saved or first_delta) else "base")
    """
    return resolve_next_checkpoint_type(
        lora_rank=rank,
        base_saved=saved,
        first_checkpoint_type="delta" if first_delta else "base",
        explicit="merged_base" if override else None,
    )


def incremental(rank: int, delta: bool, loaded: bool) -> bool:
    """
    pre: rank >= 0
    post: _ == (rank == 0 and delta and loaded)
    """
    metadata = build_incremental_metadata(
        lora_rank=rank,
        checkpoint_type="delta" if delta else "base",
        base_identity="previous" if loaded else None,
        compression_format="arc_v2",
    )
    if metadata is None:
        return False
    assert metadata["previous_snapshot_identity"] == "previous"
    assert metadata["compression_format"] == "arc_v2"
    return True


def export_options(merged: bool, precision: bool, rounding: bool) -> bool:
    """
    post: _ == (merged or not (precision or rounding))
    """
    kind = "merged_base" if merged else "base"
    try:
        resolve_export_precision(checkpoint_type=kind, precision="bf16" if precision else None)
        resolve_export_rounding(checkpoint_type=kind, rounding="nearest" if rounding else None)
    except ValueError:
        return False
    return True
