"""Finite-state exploration of the SDK save/load protocol with transport faults."""

from types import SimpleNamespace
from itertools import product
from unittest.mock import Mock

import pytest

from fireworks.training.sdk.weight_syncer import WeightSyncer


@pytest.mark.parametrize("rank", [0, 8])
def test_snapshot_histories(rank: int) -> None:
    # Distinct names detect accidental use of the latest save as a loaded base.
    for trace in product(("reset", "save_error", "save", "load_error", "load"), repeat=4):
        policy, deployment = Mock(), Mock()
        sync = WeightSyncer(policy, deployment, "deployment", warmup_after_hotload=False, lora_rank=rank)
        sync._deployment_checked = True
        saved, loaded = False, None
        for step, action in enumerate(trace):
            name = f"snapshot-{step}"
            kind = "delta" if saved and rank == 0 else "base"
            assert sync._next_checkpoint_type() == kind, trace
            if action == "reset":
                sync.reset_delta_chain()
                saved, loaded = False, None
            else:
                save = policy.save_weights_for_sampler_ext
                save.return_value = SimpleNamespace(snapshot_name=name)
                save.side_effect = TimeoutError if action == "save_error" else None
                result = sync.save_only(name)
                save.assert_called_with(name, checkpoint_type=kind)
                assert result == (None if action == "save_error" else name), trace
                saved |= result is not None
                if action in ("load", "load_error"):
                    load = deployment.hotload_and_wait
                    load.return_value = action == "load"
                    assert sync.hotload(name, kind) == load.return_value, trace
                    meta = load.call_args.kwargs["incremental_snapshot_metadata"]
                    if kind == "delta" and loaded is not None:
                        assert meta["previous_snapshot_identity"] == loaded, trace
                    else:
                        assert meta is None, trace
                    if load.return_value:
                        loaded = name
            assert (sync.base_saved, sync.base_identity) == (saved, loaded), trace


def test_readiness_timeout_does_not_bypass_next_check(monkeypatch: pytest.MonkeyPatch) -> None:
    deployment = Mock()
    sync = WeightSyncer(Mock(), deployment, "deployment", warmup_after_hotload=False)
    ready = Mock(side_effect=[TimeoutError, None])
    monkeypatch.setattr(sync, "wait_for_hotload_ready", ready)
    monkeypatch.setattr(sync, "check_deployment_state", Mock(return_value="previous-session"))
    assert not sync.hotload("new", "base")
    deployment.hotload_and_wait.assert_not_called()
    assert sync.hotload("new", "base")
    assert ready.call_count == 2
    sync.check_deployment_state.assert_called_once()
