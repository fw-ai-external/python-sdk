"""Compare native public behavior to the captured pre-migration SDK contract."""

from __future__ import annotations

import json
import inspect
from pathlib import Path

import pytest

from fireworks.training.sdk import client as sdk_client
from tests_training.runtime_probe import shape, wire_probe

_BASELINE = json.loads((Path(__file__).parent / "fixtures/native_runtime_contract.json").read_text())


def test_reserved_training_session_factory_signature() -> None:
    # shape() captures ordinary methods; this explicitly covers the new
    # classmethod without changing the frozen pre-migration contract.
    cls = sdk_client.FiretitanServiceClient
    assert isinstance(vars(cls)["from_reserved_training_session"], classmethod)
    method = cls.from_reserved_training_session
    assert not inspect.iscoroutinefunction(method)
    assert [[p.name, str(p.kind), str(p.default)] for p in inspect.signature(method).parameters.values()] == [
        ["name", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
        ["expected_display_name", "KEYWORD_ONLY", "<class 'inspect._empty'>"],
        ["api_key", "KEYWORD_ONLY", "None"],
        ["base_url", "KEYWORD_ONLY", "None"],
        ["additional_headers", "KEYWORD_ONLY", "None"],
    ]


@pytest.mark.parametrize("route", ["dedicated", "serverless"])
@pytest.mark.parametrize("comms", ["v1", "v2"])
def test_native_json_operations_match_frozen_baseline(route: str, comms: str) -> None:
    expected = json.loads(json.dumps(_BASELINE["wire"][route + "-" + comms]))
    for operation in expected:
        for key in ("forward_input", "forward_backward_input"):
            if key in operation.get("body", {}):
                for datum in operation["body"][key]["data"]:
                    datum["model_input"].pop("routing_matrices", None)
    assert wire_probe(route, comms) == expected


@pytest.mark.parametrize(
    "cls",
    [sdk_client.FiretitanServiceClient, sdk_client.FiretitanTrainingClient, sdk_client.FiretitanSamplingClient],
)
def test_native_public_method_signatures_match_frozen_baseline(cls: type) -> None:
    current = shape(cls)
    if cls is sdk_client.FiretitanTrainingClient:
        for name in ("optim_step", "optim_step_async"):
            assert current[name]["params"].pop() == ["adam_params", "KEYWORD_ONLY", "None"]
            assert current[name]["params"][1] == ["optim_params", "POSITIONAL_OR_KEYWORD", "None"]
            current[name]["params"][1] = ["adam_params", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"]
        assert current.pop("validate_loss_capabilities") == {
            "async": False,
            "params": [
                ["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ["loss_fn", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ["loss_fn_config", "POSITIONAL_OR_KEYWORD", "None"],
            ],
        }
        assert current.pop("unload_model") == {
            "async": False,
            "params": [["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"]],
        }
    if cls is sdk_client.FiretitanServiceClient:
        # Fireworks-only: the serverless tier of one run (keyword-only, outside the Tinker shape).
        run_tier = ["training_tier", "KEYWORD_ONLY", "None"]
        for method in ("create_training_client", "create_lora_training_client", "create_lora_training_client_async"):
            params = current[method]["params"]
            assert run_tier in params
            params.remove(run_tier)
        for name in (
            "create_training_client",
            "create_lora_training_client",
            "create_lora_training_client_async",
            "create_training_client_from_state",
            "create_training_client_from_state_async",
        ):
            assert current[name]["params"].pop() == ["optimizer", "POSITIONAL_OR_KEYWORD", "None"]
        assert current.pop("delete_training_session") == {
            "async": False,
            "params": [["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"]],
        }
        assert current.pop("log_training_metrics") == {
            "async": False,
            "params": [
                ["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ["record", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
            ],
        }
    if cls is sdk_client.FiretitanSamplingClient:
        # Credential-free sampler handles (Tinker get_sampler_handle / from_sampler_handle).
        assert current.pop("get_sampler_handle") == {
            "async": False,
            "params": [["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"]],
        }
        assert current.pop("from_sampler_handle") == {
            "async": False,
            "params": [
                ["handle", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ["api_key", "KEYWORD_ONLY", "None"],
                ["workload_identity", "KEYWORD_ONLY", "None"],
                ["tokenizer", "KEYWORD_ONLY", "None"],
            ],
        }
    expected = dict(_BASELINE["api"][cls.__name__])
    if cls is sdk_client.FiretitanServiceClient:
        for method in (
            "create_deployment_sampler_for_model",
            "create_inference_deployment_sampler",
            "create_deployment_sampler",
        ):
            params = expected[method]["params"].copy()
            params.remove(["concurrency_controller", "KEYWORD_ONLY", "None"])
            expected[method] = {**expected[method], "params": params}
        for method in ("create_custom_loss", "create_custom_loss_async"):
            expected[method] = {
                "async": method.endswith("_async"),
                "params": [
                    ["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                    ["fn", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                    ["input_ranks", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ],
            }
        expected["promote_checkpoint"] = {
            "async": False,
            "params": [
                ["self", "POSITIONAL_OR_KEYWORD", "<class 'inspect._empty'>"],
                ["name", "KEYWORD_ONLY", "<class 'inspect._empty'>"],
                ["output_model_id", "KEYWORD_ONLY", "<class 'inspect._empty'>"],
                ["base_model", "KEYWORD_ONLY", "<class 'inspect._empty'>"],
            ],
        }
    assert current == expected


@pytest.mark.parametrize("comms", ["v1", "v2"])
def test_dimuon_dedicated_json_create_and_step(comms: str) -> None:
    calls = wire_probe("dedicated", comms, dimuon=True)
    create = next(call["body"] for call in calls if call["operation"] == "create_model")
    step = next(call["body"] for call in calls if call["operation"] == "optim_step")
    assert create["optimizer_config"] == {"type": "dimuon"}
    assert "adam_params" not in step
    assert step["optimizer_params"] == {
        "type": "dimuon",
        "learning_rate": 1e-5,
        "beta1": 0.9,
        "grad_clip_norm": 0.0,
        "emit_grad_norm_metrics": "detailed",
    }
