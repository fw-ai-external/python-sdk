"""Optimizer identity survives resume without changing the public SDK vocabulary."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from fireworks.training import sdk
from fireworks.training.sdk import types
from fireworks.training.sdk._core.lib.public_interfaces.training_client import _resolve_optim_params


@pytest.mark.parametrize("params", [sdk.AdamParams(), sdk.DimuonParams(learning_rate=0.001)])
def test_step_alias_conflicts_and_missing_parameters(params: types.OptimParams) -> None:
    with pytest.raises(ValueError, match="not both"):
        _resolve_optim_params(params, params)
    with pytest.raises(TypeError):
        _resolve_optim_params(None, None)
    assert _resolve_optim_params(params, None) is params
    assert _resolve_optim_params(None, params) is params


@pytest.mark.parametrize("full_state", [False, True])
@pytest.mark.parametrize("async_call", [False, True])
@pytest.mark.asyncio
async def test_serverless_resume_identity(full_state: bool, async_call: bool) -> None:
    service = object.__new__(sdk.FiretitanServiceClient)
    service._managed_config = None
    weights = types.WeightsInfoResponse(
        base_model="model", is_lora=True, lora_rank=32, optimizer_config={"type": "dimuon"}
    )
    rest = MagicMock()
    if async_call:
        rest.get_weights_info_by_tinker_path = AsyncMock(return_value=weights)
    else:
        rest.get_weights_info_by_tinker_path.return_value.result.return_value = weights
    service.create_rest_client = MagicMock(return_value=rest)
    client = MagicMock()
    client.load_state_async = AsyncMock(return_value=SimpleNamespace(result_async=AsyncMock()))
    client.load_state_with_optimizer_async = AsyncMock(return_value=SimpleNamespace(result_async=AsyncMock()))
    service.create_lora_training_client = MagicMock(return_value=client)
    service.create_lora_training_client_async = AsyncMock(return_value=client)
    name = (
        "create_training_client_from_state"
        + ("_with_optimizer" if full_state else "")
        + ("_async" if async_call else "")
    )
    if async_call:
        await getattr(service, name)("checkpoint")
        kwargs = service.create_lora_training_client_async.call_args.kwargs
    else:
        getattr(service, name)("checkpoint")
        kwargs = service.create_lora_training_client.call_args.kwargs
    if full_state:
        assert kwargs["optimizer"] == sdk.DimuonOptimizerConfig()
    else:
        # Weights-only load intentionally starts a fresh default optimizer.
        assert "optimizer" not in kwargs


@pytest.mark.parametrize("full_state", [False, True])
@pytest.mark.parametrize("async_call", [False, True])
@pytest.mark.asyncio
async def test_managed_resume_keeps_typed_optimizer_pin(full_state: bool, async_call: bool) -> None:
    service = sdk.FiretitanServiceClient.from_firetitan_config(
        api_key="test", base_model="model", lora_rank=32, optimizer=sdk.DimuonOptimizerConfig(), create_deployment=False
    )
    client = MagicMock()
    client.load_state_async = AsyncMock(return_value=SimpleNamespace(result_async=AsyncMock()))
    client.load_state_with_optimizer_async = AsyncMock(return_value=SimpleNamespace(result_async=AsyncMock()))
    service.create_lora_training_client = MagicMock(return_value=client)
    service.create_lora_training_client_async = AsyncMock(return_value=client)
    name = (
        "create_training_client_from_state"
        + ("_with_optimizer" if full_state else "")
        + ("_async" if async_call else "")
    )
    if async_call:
        await getattr(service, name)("checkpoint")
        kwargs = service.create_lora_training_client_async.call_args.kwargs
    else:
        getattr(service, name)("checkpoint")
        kwargs = service.create_lora_training_client.call_args.kwargs
    assert kwargs["optimizer"] == sdk.DimuonOptimizerConfig()
