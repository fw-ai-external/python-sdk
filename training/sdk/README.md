# SDK (`fireworks.training.sdk`)

`fireworks.training.sdk` is the infrastructure layer for Tinker-style training on Fireworks.
It provides trainer/deployment lifecycle APIs, hotload orchestration, and thin Tinker client extensions.

## Main components

| Component | Purpose |
| --- | --- |
| `TrainerJobManager` + `TrainerJobConfig` | Create/resume/delete RLOR trainer jobs and wait for healthy endpoints. Supports training shape resolution via `resolve_training_profile`. |
| `DeploymentManager` + `DeploymentConfig` | Create/get/delete deployments, hotload snapshots, wait for readiness, warmup. |
| `DeploymentSampler` | Token-in/token-out completions wrapper with client-side tokenizer and routing matrix extraction. |
| `FiretitanServiceClient` + `FiretitanTrainingClient` | Tinker-compatible training clients with Fireworks-specific extensions (sampler weights, cross-job resume). |
| `FiretitanProvisioningConfig` | SDK-owned managed infra config consumed by `FiretitanServiceClient.from_firetitan_config(...)`. |
| `WeightSyncer` | Save sampler checkpoints and sync them to inference deployments via delta chain management. |

## Sampling concurrency

Limit in-flight trajectories in your rollout loop, especially when each task
holds a sandbox or requests several completions. Compare successful output
tokens per second across rollout limits using the same workload. Include wait
and retry time. If higher concurrency adds retries without improving throughput,
use the lower limit. Inspect
`sampler.drain_metrics()` for attempt counts and status codes. The SDK retries
transient errors without logging each retry. Avoid a second retry loop.

For long prompts that succeed at lower concurrency but time out during a
burst, reduce concurrency first. If individual requests need longer even at
low concurrency, pass `http_timeout=900` to the sampling call, for example
`await sampler.sample_with_prompt_tokens(ids, max_tokens=256, http_timeout=900)`.
The default is 600 seconds per HTTP operation on each attempt. During
streaming, the read timeout measures the wait for the next chunk. Set a
separate deadline if you need to cap total time including retries.
Increasing `http_timeout` does not extend task or service deadlines.

When upgrading, remove the former fixed or adaptive controller arguments and
backend admission flag. Recreate sampler handles with the new SDK on both ends.

## Validate loss names before a training run

When a loss is selected from a configuration file, optionally validate it before submitting training requests:

```python
client.validate_loss_capabilities(loss_fn, loss_fn_config, require_known_loss=True)
```

This checks the loss names known to the installed SDK as well as advertised trainer capabilities. Leave
`require_known_loss` at its default of `False` when a newer trainer serves a loss name the SDK does not yet list.
A rejected training request can invalidate the ordered request sequence for the model, so catch input mistakes
before submitting the request.

## Tinker compatibility and extensions

Inherited behavior remains the same (`forward`, `forward_backward_custom`, `optim_step`, `save_state`, `load_state_with_optimizer`).

Fireworks-specific additions:

- `save_weights_for_sampler_ext(name, checkpoint_type=...)` — session-scoped sampler checkpoints with base/delta support. Serverless training does not support `checkpoint_type="merged_base"`. Omit `checkpoint_type` to save the LoRA adapter. To export a full model with the adapter merged, use a dedicated trainer. Merged-base output defaults to the source storage format; use `export_precision="bf16"`, `"nvfp4"`, `"mxfp8"`, or `"fp8_block128"` only for an explicit output override.
  With RDMA enabled, delta exports are unsupported. Use `checkpoint_type="base"` for file exports.
- `load_adapter(adapter_path)` — load HF PEFT adapter weights into a LoRA session (weights-only warm-start); required before a `merged_base` save. Pass a promoted PEFT Model resource name (`accounts/<account>/models/<name>`).
  Raw local and `gs://` paths are rejected.
- `list_checkpoints()`
- cross-job checkpoint references for resume (`resolve_checkpoint_path(...)`)

```python
# Source-format output is automatic; no input precision is supplied.
merged = client.save_weights_for_sampler(
    "final-merged",
    checkpoint_type="merged_base",
).result()

# Optional final-output override.
merged_nvfp4 = client.save_weights_for_sampler(
    "final-merged-nvfp4",
    checkpoint_type="merged_base",
    export_precision="nvfp4",
).result()
```

`export_precision` is optional. Prefer omitting it (or passing `"source"`)
whenever possible. Explicit conversion is an advanced, use-at-your-own-risk
override: the requested tensor layout or quantization config may not match the
model architecture or downstream serving precision. Validate that serving can
load and run the exported checkpoint before promotion. `source` and explicit
values use the same merge-and-encode pipeline; `source` only resolves the target
encoding from model metadata. Dense models quantize MLP projections, while MoE
models quantize routed-expert projections. `ExportPrecision` and
`DEFAULT_MERGED_BASE_EXPORT_PRECISION` are exported from
`fireworks.training.sdk` for typed integrations.

- native model-input fields for router replay and top-K sampling references

Training clients, futures, schemas and HTTP transport are owned by this SDK.
Install `fireworks-ai[training-sdk]` for Python 3.11 or later; Tinker is not a
required dependency. Import training data types with
`from fireworks.training.sdk import types` or import `Datum`, `ModelInput`,
`TensorData` and `AdamParams` directly from the package root.

Existing JSON v1/v2 negotiation, request fields, retries and checkpoint paths
are preserved. Use owned data types; returned types and exceptions belong to
Fireworks. The SDK has no Tinker patch kit, global service replacement or
external-class adapter. Existing external recipes should import native types
and adapt their service/publication setup explicitly.

See [Tinker Cookbook compatibility](TINKER_COMPATIBILITY.md) for supported
interfaces, publication modes, backend gaps and explicit workarounds. In
particular, native SDK errors must be caught through Fireworks error types.

## Minimal lifecycle example

```python
from fireworks.training.sdk import (
    TrainerJobManager,
    TrainerJobConfig,
    DeploymentManager,
    DeploymentConfig,
    FiretitanServiceClient,
    WeightSyncer,
)

trainer_mgr = TrainerJobManager(api_key="...", base_url="https://api.fireworks.ai")
deploy_mgr = DeploymentManager(api_key="...", base_url="https://api.fireworks.ai")

profile = trainer_mgr.resolve_training_profile("your-training-shape")
endpoint = trainer_mgr.create_and_wait(
    TrainerJobConfig(
        base_model="accounts/fireworks/models/qwen3-8b",
        display_name="my-trainer",
        training_shape_ref=profile.training_shape,
    )
)
deploy = deploy_mgr.create_or_get(
    DeploymentConfig(
        deployment_id="my-run",
        base_model="accounts/fireworks/models/qwen3-8b",
        deployment_shape=profile.deployment_shape,
        hot_load_trainer_job=endpoint.job_name,
        for_training=True,
    )
)
deploy_mgr.wait_for_ready(deploy.deployment_id)

service = FiretitanServiceClient(base_url=endpoint.base_url, api_key="tml-local")
policy = service.create_training_client(base_model="accounts/fireworks/models/qwen3-8b")

syncer = WeightSyncer(
    policy_client=policy,
    deploy_mgr=deploy_mgr,
    deployment_id=deploy.deployment_id,
    base_model="accounts/fireworks/models/qwen3-8b",
)
syncer.save_and_hotload("step-1")
```

### Prefix-cache policy across weight updates

SDK sampler hotloads default to `reset_prompt_cache="new_session"`. Set the
policy on `FiretitanProvisioningConfig`, pass it directly through
`FiretitanServiceClient.from_firetitan_config(...)`, or set it on low-level
`WeightSyncer` / `DeploymentManager.hotload(...)` calls:

```python
service = FiretitanServiceClient.from_firetitan_config(
    base_model="accounts/fireworks/models/qwen3-8b",
    reset_prompt_cache="new_session",
)
```

| Policy | Future requests after a successful hotload |
| --- | --- |
| `new_session` (default) | Existing sessions retain their prefix-cache namespace; new sessions use the new snapshot's namespace. |
| `all` | Every session uses the new snapshot's namespace, preventing reuse of the old prefix cache. |
| `none` | Existing and new sessions keep using the unchanged cache namespace. |

To reset every prefix-cache namespace, use `reset_prompt_cache="all"`. Existing sessions need a
stable `prompt_cache_key` (or `user`); reuse also depends on prefix matching,
routing and cache availability. Reused KV may have been computed under earlier
weights. This policy does not reset active KV in a request that survives async
hotload, and it does not keep old weights pinned for a session.

These namespace semantics apply to supported native serving backends. The
multi-LoRA serving backend accepts all three values (and legacy booleans) but
currently treats them as no-ops. Setting `new_session` on that backend does not
enable cross-update cache reuse.

RDMA always forwards the selected policy to the trainer's weight-sync API,
including explicit `all`. Supporting trainer runtimes default an omitted policy
to `new_session`, so requests from older SDKs adopt this default after that
runtime update. To request a full reset, explicitly select `all` through a
supporting SDK. RDMA requests require a trainer runtime that accepts
`reset_prompt_cache`; older strict runtimes reject the new field rather than
silently applying a different policy.

Trainer provisioning has separate wait budgets. `pending_timeout_s` controls
how long `TrainerJobManager` waits for GPU capacity while the job is
`JOB_STATE_PENDING` (48 hours by default). `timeout_s` starts after placement
and controls how long the trainer may take to become healthy and ready.

Training APIs require a training-scoped Fireworks API key. The SDK resolves the
account automatically from that key, so you should not pass `account_id` to
`TrainerJobManager`, `DeploymentManager`, or `FireworksClient`.

## Migrating older training clients

- Bind replay sampling to the trainer. Capture R3 with `include_routing_matrix`,
  the sampling support with `sampling_mask=True`, the probability head with
  `top_sampling_logprobs`, or extra draws with `sample_extra_tokens`. Captures
  return shared-storage references. Recapture older artifacts that contain
  inline replay data. Standard decoding still uses `top_k` and `top_p`.
- Deployment-first weight sync has been removed. Create the rollout
  with the trainer's full name in `hot_load_trainer_job`. Without a trainer or an
  explicit bucket type, the SDK creates a regular inference deployment.
- Promote by checkpoint `name` from the checkpoint list. For older checkpoints
  with missing trainer storage metadata, contact Fireworks support.
- Use a named string for the hotload cache policy and `extra_sampling` for the
  extra-draw score-centering estimator.

## Using training shapes

Two launch paths are supported:

### Shape path

Pass `training_shape_ref`. The backend populates accelerator, image tag,
node count, max context length, and sharding from the validated shape.
Do not set infra fields -- the SDK validates this.

```python
profile = trainer_mgr.resolve_training_profile("ts-qwen3-8b-policy")

config = TrainerJobConfig(
    base_model="accounts/fireworks/models/qwen3-8b",
    display_name="my-trainer",
    training_shape_ref=profile.training_shape,
)

if profile.supports_lora:
    print(f"{profile.training_shape} supports LoRA launches")
```

Use the same profile to create the hot-load deployment so the deployment shape
matches the trainer's validated RFT profile:

```python
deploy_config = DeploymentConfig.from_training_profile(
    deployment_id="my-run",
    base_model="accounts/fireworks/models/qwen3-8b",
    profile=profile,
    region="US_VIRGINIA_1",
)
deploy = deploy_mgr.create_or_get(deploy_config)
```

### Manual path

Omit `training_shape_ref` and set all infra fields directly.
The server skips shape validation on this path.

```python
config = TrainerJobConfig(
    base_model="accounts/fireworks/models/qwen3-8b",
    display_name="my-trainer",
    accelerator_type="NVIDIA_A100_80GB",
    accelerator_count=8,
    custom_image_tag="0.33.0",
    node_count=2,
)
```

## SFT datum example

Use `ModelInput.from_ints(...)` for token sequences, then convert the full input
sequence plus weights tensor into a right-shifted training `Datum`:

```python
import torch
from fireworks.training.sdk.types import ModelInput
from training.renderer.supervised import datum_from_model_input_weights

tokens = [151644, 8948, 198, 151645]
weights = torch.tensor([0.0, 0.0, 1.0, 1.0], dtype=torch.float32)

datum = datum_from_model_input_weights(
    model_input=ModelInput.from_ints(tokens),
    weights=weights,
)
```

For `forward_backward(..., "cross_entropy")`, the Fireworks training SDK adds
`response_tokens` automatically so you can compute a mean loss directly:

```python
result = policy.forward_backward([datum], "cross_entropy").result()
mean_nll = result.metrics["loss:sum"] / max(result.metrics["response_tokens"], 1.0)
```

## Complete replay masks with a bounded SC head

```python
from fireworks.training.sdk import FiretitanSamplingParams

params = FiretitanSamplingParams(
    max_tokens=1024, temperature=1.0, top_p=0.95,
    top_sampling_logprobs=128, sampling_mask="parquet_v1",
)
```

Mask capture and probability-head capture are independent. Omit
`top_sampling_logprobs` for replay-only training; omit `sampling_mask` for SC
without replay. The SDK aligns either channel through
`sequence.sampling_mask_references` for replay and
`sequence.top_sampling_references` for SC, including TITO turns. Pass each to
its matching `ModelInput` field; the two references may point to different files.

Replay requires `sampling_mask`; top-k-only files are rejected.

## Error handling and retries

- `errors.py` provides `request_with_retries`, structured error formatting, and status hints.
- Retry behavior mirrors Tinker-style exponential backoff for retryable HTTP/network errors.
- HTTP 425 (deployment hotloading) is intentionally handled at call sites with longer polling intervals.

## Next step

Use this layer directly when building your own algorithm loop, or use the
standalone cookbook repo for ready-to-run training recipes.

## DiMuon optimizer

A compatible dedicated LoRA shape supports both optimizers. Select the family
when provisioning the trainer with
`FiretitanServiceClient.from_firetitan_config(..., optimizer=sdk.DimuonOptimizerConfig())` or
`optimizer=sdk.AdamOptimizerConfig()`. Omitting this field defaults to AdamW. Both `max_lora_rank`
and the eager `lora_rank` path support this selection; managed model clients
inherit it. An explicit model `optimizer` must match the trainer.

Call `client.optim_step(optim_params=sdk.DimuonParams(learning_rate=1e-3, beta1=0.9)).result()`
for DiMuon, or use `AdamParams` for AdamW. Sync and async methods support the
same types. This requires the public trainer-job `training_config.optimizer` field in the
control plane; the choice is fixed for each trainer and does not modify the
shared shape. Reattaching verifies the requested family against the authoritative
persisted `training_config.optimizer`; missing or empty legacy values mean
AdamW. Legacy optimizer flags in `extra_args` never override the typed field,
and a mismatch fails before model creation.

DiMuon requires all LoRA categories enabled and no DoRA or projection head.
Resume only compatible checkpoints; managed resume preserves the trainer
family. Serverless full-state resume
uses recorded checkpoint optimizer identity; weights-only resume can select a
fresh typed `optimizer=` and otherwise defaults to AdamW. Legacy checkpoints
without identity require explicit client creation and state loading.

## Kimi import migration

Importing a deprecated module emits a FutureWarning on first import. The old
paths will be removed in a future release. Each alias resolves to the same
module object as its replacement, including when restoring older pickles.

| Deprecated module under fireworks.training.sdk | Replacement under fireworks.training.sdk |
| --- | --- |
| _kimi_k2_tools | kimi.tools |
| kimi_k2_identity | kimi.k2_identity |
| kimi_k2_tokenizer | kimi.k2 |
| kimi_native_tokenizer | kimi.k3 |

The private setup helpers in managed and the old error and field parsers
now live in the compatibility module. Calling them through their original
paths emits a FutureWarning. Use FiretitanServiceClient.from_firetitan_config
for managed setup, parse_training_api_error for training errors, and the
destination model's validation API for fields.
