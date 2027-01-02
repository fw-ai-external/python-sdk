"""Restrict-only signals for code-free tokenizer loading of reviewed models.

An exact reviewed canonical identifier or recognized config/tokenizer
data forces loaders through installed code. These signals never establish
artifact provenance or authorize Python execution. Without one, failed data
reads leave the caller's existing policy unchanged.

Currently covered families:

* DeepSeek V4 (``deepseek_v4``), recognized by ``tokenizer.json`` digests;
* DeepSeek V4.1, restricted separately without selecting a V4 renderer;
* GLM-5 / GLM-5.3 / GLM-5.3-Flash / GLM-5.4, restricted by exact selected context,
  model configuration or their shared fast-tokenizer data, not chat identity;
* Kimi K3 / K3.1 / K3.2 Flash (``kimi_k3`` / ``kimi_k31`` / ``kimi_k32_flash``),
  recognized by the shared tiktoken vocabulary digest plus a pinned or
  schema-verified ``tokenizer_config.json``. The three models ship
  byte-identical ``tiktoken.model`` vocabularies and equivalent tokenization;
  their XTML chat encoders are distinct reviewed contracts and are never
  aliased.
* Qwen, MiniMax, Gemma and Nemotron selected context restricts checkpoint code
  without certifying artifact identity or model compatibility.
"""

from __future__ import annotations

import re
import json
import hashlib
import logging
from typing import Any
from pathlib import Path

logger = logging.getLogger(__name__)

DEEPSEEK_V4_MODEL_TYPE = "deepseek_v4"
DEEPSEEK_V4_REPOSITORIES = frozenset({"deepseek-ai/DeepSeek-V4-Flash-0731", "deepseek-ai/DeepSeek-V4-Pro-0813"})

# Capability marker for delegation: the cookbook's thin wrapper defers to this
# module only when the constant is present with this exact value, so an
# intermediate SDK carrying the module with an older policy revision falls
# back to the pinned snapshot instead of inheriting the older behavior.
# Capability history: "deepseek-v4-tokenizer-identity/separate-family-and-code-policy"
# covered DeepSeek V4 only; later revisions added V4.1, saved Kimi profiles,
# GLM and exact restrictive standard-family/renderer context.
TOKENIZER_IDENTITY_POLICY_CAPABILITY = "deepseek-v4-v41+kimi-k3-k31+glm5-tokenizer-identity/exact-standard-context-v10"

GLM54_REPOSITORY = "zai-org/GLM-5.4"
GLM54_REPOSITORIES = frozenset({GLM54_REPOSITORY, "zai-org/GLM-5.4-BF16", "zai-org/GLM-5.4-FP8"})
_GLM54_REPOSITORIES_CASEFOLDED = frozenset(repo.casefold() for repo in GLM54_REPOSITORIES)
GLM54_MODEL_NAME = "accounts/fireworks/models/glm-5p4"
GLM54_MODEL_TYPES = frozenset({"glm_loop", "glm_loop_text"})

GLM5_MODEL_TYPES = frozenset({"glm_moe_dsa", "glm5_next", "glm5_next_text"}) | GLM54_MODEL_TYPES
GLM5_REPOSITORIES = (
    frozenset(
        {
            "zai-org/GLM-5",
            "zai-org/GLM-5-FP8",
            "zai-org/GLM-5.3",
            "zai-org/GLM-5.3-BF16",
            "zai-org/GLM-5.3-Flash",
            "zai-org/GLM-5.3-Flash-BF16",
        }
    )
    | GLM54_REPOSITORIES
)
GLM5_MODEL_NAMES = frozenset(
    {
        "zai-org/glm-5",
        "zai-org/glm-5-fp8",
        "zai-org/glm-5.3",
        "zai-org/glm-5.3-bf16",
        "zai-org/glm-5.3-flash",
        "zai-org/glm-5.3-flash-bf16",
        *(repo.lower() for repo in GLM54_REPOSITORIES),
        "accounts/fireworks/models/glm-5",
        "accounts/fireworks/models/glm-5p3",
        "accounts/fireworks/models/glm-5p3-flash",
        GLM54_MODEL_NAME,
        "glm5",
        "glm53",
        "glm53_flash",
        "glmmoedsaforcausallm",
        "glm5nextforconditionalgeneration",
        "glmloopforconditionalgeneration",
    }
)
GLM5_RENDERER_NAMES = frozenset(
    name + suffix
    for name in ("glm5", "glm53", "glm53_flash", "glm54")
    for suffix in ("", "_interleaved", "_preserve_thinking")
) | {
    "glm5_release",
    "glm53_flash_preserve_thinking_low",
    "glm53_flash_preserve_thinking_high",
    "glm53_flash_preserve_thinking_max",
    "glm53_flash_low",
    "glm53_flash_high",
    "glm53_flash_max",
    "glm54_preserve_thinking_low",
    "glm54_preserve_thinking_high",
    "glm54_preserve_thinking_max",
    "glm54_low",
    "glm54_high",
    "glm54_max",
}
# The original and fast-tokenizer save_pretrained forms are byte-identical.
GLM5_TOKENIZER_JSON_SHA256 = frozenset({"19e773648cb4e65de8660ea6365e10acca112d42a854923df93db4a6f333a82d"})
_GLM5_TOKENIZER_JSON_SIZES = frozenset({20_217_442})
_GLM5_TOKENIZER_JSON_GIT_BLOB_SHA1 = frozenset({"32d3bec9f21d17cd2cc753762094ff38fa45a006"})

# Official DeepSeek V4 ``tokenizer.json`` content digests:
# 1. The hub snapshot form (identical for DeepSeek-V4-Flash-0731 and
#    DeepSeek-V4-Pro-0813).
# 2. The AutoTokenizer ``save_pretrained`` form (backend rebuilt from the
#    declared class; identical across the supported Transformers versions).
# 3. The TokenizersBackend ``save_pretrained`` form (verbatim ``tokenizer.json``
#    round-trip, as produced by the cookbook-certified load path on the
#    cookbook-pinned Transformers).
DEEPSEEK_V4_TOKENIZER_JSON_SHA256 = frozenset(
    {
        "8f9f37ca37fdc4f5fd36d5cf4d3b0e8392edb4e894fd10cc0d70b4957c8633cf",
        "8421075aceec0741baf15179b6c337f443f9029e53ea88d8c1e909dd0d69b70b",
        "cc8ae8da67336986713cd73e08ec960320703283e5d6c0f2d50075eedd41a2ab",
    }
)


DEEPSEEK_V41_MODEL_RE = re.compile(r"(?:^|[/_.-])deepseek[-_]?v?4(?:[._-]?1|p1)(?=$|[/_.-])")
DEEPSEEK_V41_MODEL_TYPE = "deepseek_v41"
DEEPSEEK_V41_MODEL_TYPES = frozenset({"deepseek_v41", "deepseek_v41_text", "deepseek_v4.1", "deepseek_v4.1_text"})
DEEPSEEK_V41_REPOSITORIES = frozenset({"deepseek-ai/DeepSeek-V4.1-Flash"})
# Real upstream, AutoTokenizer-saved, and declared-postprocessor cookbook forms.
# These restrict loading only; they must never select the V4 renderer.
DEEPSEEK_V41_TOKENIZER_JSON_SHA256 = frozenset(
    {
        "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b",
        "23136b659802e7e16fc849c551ac4a05a85e708732adeed010610b11dce85290",
        "f8c19e2bc45ba524379b42c29ea07e83c9f856c15c2f7ebb69e36ddcfa1cf650",
    }
)
_DEEPSEEK_V41_TOKENIZER_JSON_SIZES = frozenset({6_367_257, 10_071_774, 10_072_050})
_DEEPSEEK_V41_TOKENIZER_JSON_GIT_BLOB_SHA1 = frozenset(
    {
        "6a15814dd25c934028034531da744c689f87ff21",
        "2345dbdaeeaaf36cb6b01e0a2b282befd18d08ec",
        "48ae10170e965f3508778b75842eb08d1244ffdf",
    }
)

# Byte profiles of the three official ``tokenizer.json`` forms, used only by
# the Hub metadata prefilter: exact byte sizes, and git blob sha1 digests as
# served in non-LFS etags. The blob sha1 is a NEGATIVE-only prefilter (a
# mismatch proves different bytes); positive identification always requires a
# sha256-strength signal -- either the LFS content etag or the byte digest.
_DEEPSEEK_V4_TOKENIZER_JSON_SIZES = frozenset({6_367_146, 10_071_664, 10_071_940})
_DEEPSEEK_V4_TOKENIZER_JSON_GIT_BLOB_SHA1 = frozenset(
    {
        "628e3364caad11bdf9e67cea06eae7878122811d",  # hub snapshot
        "eac7750db932c0387e426de38863912bb4f348f0",  # AutoTokenizer save_pretrained
        "92485c7d3e55b9fb01b453e7629e4c64dbcde423",  # TokenizersBackend save_pretrained
    }
)

_OFFICIAL_HUB_ENDPOINT = "https://huggingface.co"
_HEAD_ABSENT = object()  # sentinel: the server says tokenizer.json does not exist
_HEX_RE = re.compile(r"^[0-9a-f]+$")


# Reviewed canonical DeepSeek V4 identifiers (normalized lowercase form):
# the digest-pinned Hugging Face repositories, the SGLang FP8 mirrors, and
# the Fireworks resource IDs onboarded in the renderer capability registry.
# Exact membership only -- substrings, directory basenames and ancestors
# never contribute identity.
DEEPSEEK_V4_MODEL_NAMES = frozenset(
    {
        "deepseek-ai/deepseek-v4-flash",
        "deepseek-ai/deepseek-v4-flash-0731",
        "deepseek-ai/deepseek-v4-pro",
        "deepseek-ai/deepseek-v4-pro-0813",
        "sgl-project/deepseek-v4-flash-fp8",
        "sgl-project/deepseek-v4-pro-fp8",
        "accounts/fireworks/models/deepseek-v4-flash",
        "accounts/fireworks/models/deepseek-v4-flash-0731",
        "accounts/fireworks/models/deepseek-v4-pro",
        "accounts/fireworks/models/deepseek-v4-flash-fp8",
        "accounts/fireworks/models/deepseek-v4-pro-fp8",
    }
)

# ---------------------------------------------------------------------------
# Kimi K3 / K3.1 / K3.2 Flash (Moonshot AI)
# ---------------------------------------------------------------------------
#
# These checkpoints ship a tiktoken vocabulary (``tiktoken.model``) behind a
# remote-code tokenizer (``auto_map`` on ``tokenizer_config.json``) and no
# ``tokenizer.json``, so the DeepSeek V4 digest file does not apply. The
# recognition data signal is the shared vocabulary digest plus a pinned or
# schema-verified ``tokenizer_config.json``. Checkpoint Python
# (``tokenization_kimi.py`` / ``tokenization_kimi_k32_flash.py``) is never read
# for identity and never imported on any path.
KIMI_K3_MODEL_TYPE = "kimi_k3"
KIMI_K31_MODEL_TYPE = "kimi_k31"
KIMI_K32_FLASH_MODEL_TYPE = "kimi_k32_flash"
KIMI_K32_FLASH_TEXT_MODEL_TYPE = "kimi_k32_flash_text"
KIMI_K32_FLASH_MODEL_TYPES = frozenset({KIMI_K32_FLASH_MODEL_TYPE, KIMI_K32_FLASH_TEXT_MODEL_TYPE})
KIMI_K3_K31_MODEL_TYPES = frozenset({KIMI_K3_MODEL_TYPE, KIMI_K31_MODEL_TYPE}) | KIMI_K32_FLASH_MODEL_TYPES

# Reviewed Hugging Face repositories, recognized without a read.
KIMI_K3_REPOSITORY = "moonshotai/Kimi-K3"
KIMI_K31_REPOSITORY = "moonshotai/Kimi-K3.1-Pro"
KIMI_K32_FLASH_REPOSITORY = "moonshotai/Kimi-K3.2-Flash"
KIMI_K3_K31_REPOSITORIES = frozenset({KIMI_K3_REPOSITORY, KIMI_K31_REPOSITORY, KIMI_K32_FLASH_REPOSITORY})

# Byte-identical across Kimi K3, Kimi K3.1 Pro and Kimi K3.2 Flash: one shared BPE vocabulary.
KIMI_K3_K31_TIKTOKEN_MODEL_SHA256 = "b6c497a7469b33ced9c38afb1ad6e47f03f5e5dc05f15930799210ec050c5103"

# The reviewed ``tokenizer_config.json`` digests of K3 and K3.1, plus the exact
# data schema of K3.2 Flash's ``KimiK32FlashTokenizer`` declaration.
KIMI_K3_TOKENIZER_CONFIG_SHA256 = "5d0803c94db9cd78763499e0956c95fd5a225c14a727e5a6cf5db3f96f010a6e"
KIMI_K31_TOKENIZER_CONFIG_SHA256 = "9fc322181b8ec44236e148916aea4b6c2467b66ded7bfaff0efe623ad750b852"
KIMI_K3_K31_TOKENIZER_CONFIG_SHA256 = frozenset({KIMI_K3_TOKENIZER_CONFIG_SHA256, KIMI_K31_TOKENIZER_CONFIG_SHA256})

_KIMI_K32_FLASH_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "added_tokens_decoder",
        "additional_special_tokens",
        "auto_map",
        "bos_token",
        "clean_up_tokenization_spaces",
        "eos_token",
        "extra_special_tokens",
        "model_max_length",
        "pad_token",
        "tokenizer_class",
        "unk_token",
    }
)
_KIMI_K3_SPECIAL_TOKEN_CONTENTS = {
    "163584": ("[BOS]", True),
    "163585": ("[EOS]", True),
    "163586": ("<|end_of_msg|>", True),
    "163587": ("<|open|>", False),
    "163588": ("<|close|>", False),
    "163589": ("<|sep|>", False),
    "163590": ("[start_header_id]", True),
    "163591": ("[end_header_id]", True),
    "163593": ("[EOT]", True),
    "163602": ("<|media_begin|>", True),
    "163603": ("<|media_content|>", True),
    "163604": ("<|media_end|>", True),
    "163605": ("<|media_pad|>", True),
    "163649": ("<osagent_mode>", True),
    "163838": ("[UNK]", True),
    "163839": ("[PAD]", True),
}
_KIMI_K3_ADDED_TOKENS_DECODER = {
    token_id: {
        "content": content,
        "lstrip": False,
        "normalized": False,
        "rstrip": False,
        "single_word": False,
        "special": special,
    }
    for token_id, (content, special) in _KIMI_K3_SPECIAL_TOKEN_CONTENTS.items()
}
_KIMI_K3_ADDITIONAL_SPECIAL_TOKENS = [
    "<|end_of_msg|>",
    "[start_header_id]",
    "[end_header_id]",
    "[EOT]",
    "<|media_begin|>",
    "<|media_content|>",
    "<|media_end|>",
    "<|media_pad|>",
    "<osagent_mode>",
]


def is_kimi_k32_flash_tokenizer_config(config: Any) -> bool:
    """Validate the reviewed Kimi K3.2 Flash ``tokenizer_config.json`` data schema."""
    if not isinstance(config, dict) or not set(config).issubset(_KIMI_K32_FLASH_ALLOWED_CONFIG_KEYS):
        return False
    model_max_length = config.get("model_max_length", 0)
    return (
        config.get("tokenizer_class") == "KimiK32FlashTokenizer"
        and config.get("auto_map")
        == {"AutoTokenizer": ["tokenization_kimi_k32_flash.KimiK32FlashTokenizer", None]}
        and config.get("bos_token") == "[BOS]"
        and config.get("eos_token") == "[EOS]"
        and config.get("unk_token") == "[UNK]"
        and config.get("pad_token") == "[PAD]"
        and config.get("clean_up_tokenization_spaces") is False
        and config.get("added_tokens_decoder") == _KIMI_K3_ADDED_TOKENS_DECODER
        and config.get("additional_special_tokens") == _KIMI_K3_ADDITIONAL_SPECIAL_TOKENS
        and config.get("extra_special_tokens", {}) == {}
        and type(model_max_length) is int
        and model_max_length > 0
    )


# Reviewed canonical Kimi K3/K3.1/K3.2 Flash identifiers (normalized lowercase form):
# the reviewed Hugging Face repositories and the Fireworks resource IDs
# onboarded in the renderer capability registry. Exact membership only, like
# the DeepSeek V4 names.
KIMI_K3_MODEL_NAMES = frozenset(
    {
        "moonshotai/kimi-k3",
        "accounts/fireworks/models/kimi-k3",
    }
)
KIMI_K31_MODEL_NAMES = frozenset(
    {
        "moonshotai/kimi-k3.1-pro",
        "accounts/fireworks/models/kimi-k3p1-pro",
    }
)
KIMI_K32_FLASH_MODEL_NAME = "accounts/fireworks/models/kimi-k3p2-flash"
KIMI_K32_FLASH_MODEL_NAMES = frozenset(
    {
        "moonshotai/kimi-k3.2-flash",
        KIMI_K32_FLASH_MODEL_NAME,
    }
)
KIMI_K3_K31_MODEL_NAMES = KIMI_K3_MODEL_NAMES | KIMI_K31_MODEL_NAMES | KIMI_K32_FLASH_MODEL_NAMES


def is_deepseek_v4_model_name(model_name: str | None) -> bool:
    """Whether ``model_name`` is reviewed DeepSeek V4 context.

    Two exact forms, normalized like the renderer capability registry
    (stripped, trailing slashes removed, lowercased):

    1. the exact ``model_type`` architecture string (``deepseek_v4``), an
       independently selected context as reported by control-plane model
       metadata -- a distinct role from resource identifiers, or
    2. exact membership in the reviewed canonical IDs
       (``DEEPSEEK_V4_MODEL_NAMES``).

    Basenames, ancestors and substrings never contribute identity: a
    renamed or nested artifact is recognized only through its data
    (``is_deepseek_v4_tokenizer_source``) or through an independently
    selected context passed as this function's argument (explicit base
    model, renderer context, or API ``model_arch``). This signal can only
    restrict code loading; it never authorizes execution.
    """
    if not model_name:
        return False
    normalized = model_name.strip().rstrip("/").lower()
    return normalized == DEEPSEEK_V4_MODEL_TYPE or normalized in DEEPSEEK_V4_MODEL_NAMES


def is_kimi_k3_k31_model_name(model_name: str | None) -> bool:
    """Whether ``model_name`` is reviewed Kimi K3/K3.1 context.

    Same contract as :func:`is_deepseek_v4_model_name`: the exact
    ``model_type`` architecture strings (``kimi_k3`` / ``kimi_k31``) as
    independently selected control-plane context, or exact membership in
    the reviewed canonical IDs (``KIMI_K3_K31_MODEL_NAMES``). Basenames,
    ancestors and substrings never contribute identity. This signal can
    only restrict code loading; it never authorizes execution.
    """
    if not model_name:
        return False
    normalized = model_name.strip().rstrip("/").lower()
    return normalized in KIMI_K3_K31_MODEL_TYPES or normalized in KIMI_K3_K31_MODEL_NAMES


def is_code_free_model_name(model_name: str | None) -> bool:
    """Restrictive selected context, never semantic renderer identity."""
    if is_deepseek_v4_model_name(model_name) or is_glm5_model_name(model_name):
        return True
    if not model_name:
        return False
    return model_name.strip().rstrip("/").lower() in DEEPSEEK_V41_MODEL_TYPES | {
        "deepseek_v41_flash",
        "deepseek-ai/deepseek-v4.1-flash",
        "accounts/fireworks/models/deepseek-v41-flash",
        "accounts/fireworks/models/deepseek-v4.1-flash",
        "accounts/fireworks/models/deepseek-v4p1-flash",
    }


def is_glm54_tokenizer_source(tokenizer_model: str) -> bool:
    """Identify the released tokenizer declaration for fast-backend loading."""
    if not tokenizer_model:
        return False
    root = Path(tokenizer_model)
    if not root.is_dir():
        normalized = tokenizer_model.strip().rstrip("/").casefold()
        return normalized in _GLM54_REPOSITORIES_CASEFOLDED

    model_config = _read_json(root / "config.json") or {}
    model_type = model_config.get("model_type")
    if not isinstance(model_type, str) or model_type not in GLM54_MODEL_TYPES:
        return False

    tokenizer_config = _read_json(root / "tokenizer_config.json") or {}
    return tokenizer_config.get("tokenizer_class") == "TokenizersBackend"


def is_glm5_model_name(model_name: str | None) -> bool:
    """Restrict exact GLM context without assigning a shared chat profile."""
    if not model_name:
        return False
    normalized = model_name.strip().rstrip("/").lower()
    return normalized in GLM5_MODEL_TYPES | GLM5_MODEL_NAMES | GLM5_RENDERER_NAMES


# Literal reviewed identifiers, paired with their catalog aliases where present.
# Whitespace separates entries only; names, namespaces and sizes are never inferred.
_STANDARD_TOKENIZER_MODEL_NAMES = frozenset("""
    meta-models/muse-glimmer-30b accounts/fireworks/models/muse-glimmer-30b
    meta-models/muse-glimmer-1.5-30b accounts/fireworks/models/muse-glimmer-1p5-30b
    meta-models/muse-spark-1.2-816b-a42b-nvfp4-open accounts/fireworks/models/muse-spark-open-nvfp4
    reflection/beam-1.0-501b-a23b reflection/beam-1.0-501b-a23b-nvfp4
    accounts/fireworks/models/beam-1p0-501b-a23b-nvfp4
    minimaxai/minimax-m2 accounts/fireworks/models/minimax-m2
    minimaxai/minimax-m2.1 accounts/fireworks/models/minimax-m2p1
    minimaxai/minimax-m2.5 accounts/fireworks/models/minimax-m2p5
    minimaxai/minimax-m2.7 accounts/fireworks/models/minimax-m2p7
    minimaxai/minimax-m3 accounts/fireworks/models/minimax-m3
    qwen/qwen2.5-32b-instruct accounts/fireworks/models/qwen2p5-32b-instruct
    qwen/qwen3-0.6b accounts/fireworks/models/qwen3-0p6b
    qwen/qwen3-1.7b accounts/fireworks/models/qwen3-1p7b
    qwen/qwen3-4b accounts/fireworks/models/qwen3-4b
    qwen/qwen3-8b accounts/fireworks/models/qwen3-8b
    qwen/qwen3-14b accounts/fireworks/models/qwen3-14b
    qwen/qwen3-32b accounts/fireworks/models/qwen3-32b
    qwen/qwen3-30b-a3b accounts/fireworks/models/qwen3-30b-a3b
    qwen/qwen3-8b-base qwen/qwen3-30b-a3b-base
    qwen/qwen3-4b-instruct-2507 accounts/fireworks/models/qwen3-4b-instruct-2507
    qwen/qwen3-30b-a3b-instruct-2507
    qwen/qwen3-235b-a22b-instruct-2507 accounts/fireworks/models/qwen3-235b-a22b-instruct-2507
    qwen/qwen3-235b-a22b-instruct-2507-fp8
    qwen/qwen3-vl-8b-instruct accounts/fireworks/models/qwen3-vl-8b-instruct
    qwen/qwen3-vl-32b-instruct accounts/fireworks/models/qwen3-vl-32b-instruct
    qwen/qwen3-vl-30b-a3b-instruct accounts/fireworks/models/qwen3-vl-30b-a3b-instruct
    qwen/qwen3-vl-30b-a3b-thinking accounts/fireworks/models/qwen3-vl-30b-a3b-thinking
    qwen/qwen3-vl-235b-a22b-instruct accounts/fireworks/models/qwen3-vl-235b-a22b-instruct
    qwen/qwen3-vl-235b-a22b-thinking accounts/fireworks/models/qwen3-vl-235b-a22b-thinking
    qwen/qwen3.5-0.8b accounts/fireworks/models/qwen3p5-0p8b
    qwen/qwen3.5-4b accounts/fireworks/models/qwen3p5-4b
    qwen/qwen3.5-9b accounts/fireworks/models/qwen3p5-9b
    qwen/qwen3.5-27b accounts/fireworks/models/qwen3p5-27b
    qwen/qwen3.5-35b-a3b accounts/fireworks/models/qwen3p5-35b-a3b
    qwen/qwen3.5-122b-a10b accounts/fireworks/models/qwen3p5-122b-a10b
    qwen/qwen3.5-397b-a17b accounts/fireworks/models/qwen3p5-397b-a17b
    qwen/qwen3.5-9b-base qwen/qwen3.5-35b-a3b-base
    qwen/qwen3.6-27b accounts/fireworks/models/qwen3p6-27b
    qwen/qwen3.6-35b-a3b accounts/fireworks/models/qwen3p6-35b-a3b
    qwen/qwen3.8-27b accounts/fireworks/models/qwen3p8-27b
    google/gemma-4-26b-a4b-it accounts/fireworks/models/gemma-4-26b-a4b-it
    google/gemma-4-26b-a4b-it-assistant accounts/fireworks/models/gemma-4-26b-a4b-it-assistant
    google/gemma-4-31b-it accounts/fireworks/models/gemma-4-31b-it
    google/gemma-4-31b-it-assistant accounts/fireworks/models/gemma-4-31b-it-assistant
    google/gemma-4-e4b accounts/fireworks/models/gemma-4-e4b
    google/gemma-4-e4b-it accounts/fireworks/models/gemma-4-e4b-it
    nvidia/gemma-4-31b-it-nvfp4 accounts/fireworks/models/gemma-4-31b-it-nvfp4
    nvidia/llama-3.1-nemotron-70b-instruct accounts/fireworks/models/llama-v3p1-nemotron-70b-instruct
    nvidia/nvidia-nemotron-3-nano-30b-a3b-bf16 accounts/fireworks/models/nemotron-nano-3-30b-a3b
    nvidia/nvidia-nemotron-3-super-120b-a12b-bf16 accounts/fireworks/models/nemotron-3-super-120b-a12b-bf16
    nvidia/nvidia-nemotron-3-super-120b-a12b-fp8 accounts/fireworks/models/nvidia-nemotron-3-super-120b-a12b-fp8
    nvidia/nvidia-nemotron-3-super-120b-a12b-nvfp4 accounts/fireworks/models/nvidia-nemotron-3-super-120b-a12b-nvfp4
    nvidia/nvidia-nemotron-3-ultra-550b-a55b-bf16 accounts/fireworks/models/nemotron-3-ultra-bf16
    nvidia/nvidia-nemotron-3-ultra-550b-a55b-nvfp4 accounts/fireworks/models/nemotron-3-ultra-nvfp4
    nvidia/nvidia-nemotron-3.5-lightning-30b-a3b-bf16 accounts/fireworks/models/nemotron-lightning-3p5-30b-a3b
    nvidia/nvidia-nemotron-3.5-super-vl-120b-a12b-bf16
    accounts/fireworks/models/nvidia-nemotron-3p5-super-vl-120b-a12b-bf16
    nvidia/nvidia-nemotron-3.5-super-vl-120b-a12b-nvfp4
    accounts/fireworks/models/nvidia-nemotron-3p5-super-vl-120b-a12b-nvfp4
    nvidia/nvidia-nemotron-nano-9b-v2 accounts/fireworks/models/nvidia-nemotron-nano-9b-v2
    nvidia/nvidia-nemotron-nano-12b-v2 accounts/fireworks/models/nvidia-nemotron-nano-12b-v2
    nvidia/nemotron-3-nano-omni-30b-a3b-reasoning-bf16
    accounts/fireworks/models/nvidia-nemotron-3-nano-omni-30b-a3b
    nvidia/nemotron-nano-v2-12b-vl accounts/fireworks/models/nemotron-nano-v2-12b-vl
    """.split())
_STANDARD_TOKENIZER_MODEL_TYPES = frozenset("""
    muse_glimmer muse_spark beam
    museglimmerforconditionalgeneration musesparkforconditionalgeneration beamforcausallm
    qwen2 qwen2_moe qwen3 qwen3_moe qwen3_vl qwen3_vl_moe qwen3_5 qwen3_5_moe
    gemma4 gemma4_assistant minimax_m2 minimax_m3_vl nemotron_h nemotron_h_omni
    qwen2forcausallm qwen3forcausallm qwen3moeforcausallm
    qwen3vlforconditionalgeneration qwen3vlmoeforconditionalgeneration
    qwen3_5forconditionalgeneration qwen3_5moeforconditionalgeneration
    gemma4forconditionalgeneration gemma4assistantforcausallm
    minimaxm2forcausallm minimaxm3sparseforconditionalgeneration
    nemotronhforcausallm nemotronh_omni_reasoning_v3 nemotronh_nano_omni_reasoning_v3
    """.split())
_STANDARD_TOKENIZER_RENDERER_NAMES = frozenset("""
    muse_glimmer
    muse_glimmer_1p5 muse_glimmer_1p5_low muse_glimmer_1p5_medium muse_glimmer_1p5_high muse_glimmer_1p5_xhigh
    muse_spark muse_spark_low muse_spark_medium muse_spark_high muse_spark_xhigh beam
    qwen2_5 qwen3 qwen3_vl qwen3_vl_instruct qwen3_disable_thinking qwen3_instruct
    qwen3_5 qwen3_5_disable_thinking qwen3_5_interleaved qwen3_5_disable_thinking_interleaved
    qwen3_6 qwen3_6_disable_thinking qwen3_6_preserve_thinking qwen3_6_interleaved
    qwen3_6_disable_thinking_interleaved qwen3_6_preserved
    qwen3_8 qwen3_8_interleaved qwen3_8_disable_thinking_interleaved qwen3_8_preserved
    gemma4 gemma4_thinking minimax_m2 minimax_m3 nemotron3 nemotron3_low_thinking
    nemotron3_disable_thinking nemotron3_ultra nemotron3_ultra_disable_thinking
    nemotron3_ultra_medium_thinking nemotron35_vl nemotron35_vl_disable_thinking
    """.split())


def is_standard_tokenizer_renderer_name(renderer_name: str | None) -> bool:
    """Restrict explicit registered renderer context, independent of the filesystem."""
    return isinstance(renderer_name, str) and renderer_name.strip().casefold() in _STANDARD_TOKENIZER_RENDERER_NAMES


def is_standard_tokenizer_model_name(model_name: str | None) -> bool:
    """Restrict exact reviewed context or local declared type, never path names."""
    if not isinstance(model_name, str) or not model_name:
        return False
    root = Path(model_name)
    if root.is_dir():
        model_type = (_read_json(root / "config.json") or {}).get("model_type")
        return isinstance(model_type, str) and model_type.casefold() in _STANDARD_TOKENIZER_MODEL_TYPES
    context = model_name.strip().split(":", 1)[0].rstrip("/").casefold()
    return context in _STANDARD_TOKENIZER_MODEL_NAMES or context in _STANDARD_TOKENIZER_MODEL_TYPES


def is_minimax_m2_model_name(model_name: str | None) -> bool:
    """Use local declarations before exact reviewed literal-JSON contexts."""
    if not isinstance(model_name, str):
        return False
    root = Path(model_name)
    if root.is_dir():
        return (_read_json(root / "config.json") or {}).get("model_type") == "minimax_m2"
    return model_name.strip().split(":", 1)[0].rstrip("/").casefold() in {
        "minimax_m2",
        "minimaxm2forcausallm",
        "minimaxai/minimax-m2",
        "minimaxai/minimax-m2.1",
        "minimaxai/minimax-m2.5",
        "minimaxai/minimax-m2.7",
        "accounts/fireworks/models/minimax-m2",
        "accounts/fireworks/models/minimax-m2p1",
        "accounts/fireworks/models/minimax-m2.1",
        "accounts/fireworks/models/minimax-m2p5",
        "accounts/fireworks/models/minimax-m2.5",
        "accounts/fireworks/models/minimax-m2p7",
        "accounts/fireworks/models/minimax-m2.7",
    }


def is_minimax_m2_tokenizer_source(tokenizer_model: str | None) -> bool:
    """Exact context or local model_type; no Hub lookup or basename inference."""
    return is_minimax_m2_model_name(tokenizer_model)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _hub_download(
    repo_id: str,
    filename: str,
    *,
    revision: str | None,
    local_files_only: bool,
) -> Path | None:
    # lazy: huggingface_hub is an optional dependency of the training SDK.
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        return None
    try:
        return Path(
            hf_hub_download(
                repo_id,
                filename,
                revision=revision,
                local_files_only=local_files_only,
            )
        )
    except Exception:  # noqa: BLE001 -- any failure means "not recognized"
        logger.debug("could not fetch %s for %r; not recognized as official data", filename, repo_id)
        return None


def _official_hub_endpoint() -> bool:
    """Whether Hub traffic goes to the official ``https://huggingface.co``.

    The metadata prefilter relies on that server's etag scheme (LFS content
    sha256, otherwise the git blob sha1). A custom ``HF_ENDPOINT`` (mirror,
    proxy, staging) can serve different or adversarial metadata -- a lying
    mirror could suppress recognition and reopen code execution -- so any
    other endpoint always uses byte reads, even when its etags resemble valid
    40/64-hex values.
    """
    try:
        from huggingface_hub import constants
    except ImportError:
        return False
    return constants.ENDPOINT == _OFFICIAL_HUB_ENDPOINT


def _head_tokenizer_json_metadata(model: str, revision: str | None) -> Any:
    """HEAD metadata for the Hub ``tokenizer.json``.

    Returns the metadata object, ``_HEAD_ABSENT`` when the server says the
    file does not exist (the same outcome as today's download 404), or
    ``None`` on any other failure -- meaning "no usable metadata", in which
    case the caller falls back to byte reads. Never raises.
    """
    try:
        from huggingface_hub import hf_hub_url, get_hf_file_metadata
        from huggingface_hub.utils import EntryNotFoundError
    except ImportError:
        return None
    try:
        return get_hf_file_metadata(hf_hub_url(model, "tokenizer.json", revision=revision))
    except EntryNotFoundError:
        return _HEAD_ABSENT
    except Exception:  # noqa: BLE001 -- any failure means "no usable metadata"
        logger.debug("HEAD metadata unavailable for %r; using byte reads", model)
        return None


def _metadata_decision(size: Any, etag: Any, *, include_v41: bool = False, include_glm: bool = False) -> bool | None:
    """Prefilter decision from HEAD metadata: True/False, or None for bytes.

    ``False`` is returned only when byte inequality is proven by a supported
    etag scheme (LFS content sha256 or git blob sha1 mismatch); ``True`` only
    on the LFS content sha256 (full sha256 strength). A git blob sha1 match
    is merely a candidate -- the byte sha256 confirms it. Fields of the wrong
    type, a missing etag header, an unknown etag scheme, or contradictory
    signals all degrade to byte reads: only the two supported schemes may
    produce a metadata decision at all.
    """
    if size is not None and type(size) is not int:  # bool/float/str/list: no usable size
        return None
    if etag is not None and not isinstance(etag, str):
        return None
    if etag is None:
        # A missing etag header is a missing capability: full byte reads.
        return None
    etag = etag.lower()
    sizes = _DEEPSEEK_V4_TOKENIZER_JSON_SIZES
    digests = DEEPSEEK_V4_TOKENIZER_JSON_SHA256
    blobs = _DEEPSEEK_V4_TOKENIZER_JSON_GIT_BLOB_SHA1
    if include_v41:
        sizes = sizes | _DEEPSEEK_V41_TOKENIZER_JSON_SIZES
        digests = digests | DEEPSEEK_V41_TOKENIZER_JSON_SHA256
        blobs = blobs | _DEEPSEEK_V41_TOKENIZER_JSON_GIT_BLOB_SHA1
    if include_glm:
        sizes |= _GLM5_TOKENIZER_JSON_SIZES
        digests |= GLM5_TOKENIZER_JSON_SHA256
        blobs |= _GLM5_TOKENIZER_JSON_GIT_BLOB_SHA1
    size_matches = (size in sizes) if size is not None else None
    if len(etag) == 64 and _HEX_RE.match(etag):
        if etag in digests:
            # Two proven signals contradicting each other: let bytes decide.
            return None if size_matches is False else True
        return False
    if len(etag) == 40 and _HEX_RE.match(etag):
        if etag in blobs:
            # A candidate even when the size contradicts it: bytes decide.
            return None
        # The blob sha1 alone proves inequality; size agreement is irrelevant.
        return False
    # Unknown etag scheme: byte reads even when the size differs.
    return None


def _pinned_commit(metadata: Any) -> str | None:
    """Validated commit hash from HEAD metadata, or None when unusable.

    Without a readable commit there is no way to keep the metadata read and
    the fallback byte read coherent, so callers must treat the whole metadata
    answer as unusable -- no metadata negative, full byte reads at the
    caller's revision.
    """
    commit = getattr(metadata, "commit_hash", None)
    if isinstance(commit, str) and len(commit) == 40 and _HEX_RE.match(commit):
        return commit
    return None


def _hub_offline() -> bool:
    """Whether the Hub library is in global offline mode (never HEAD)."""
    try:
        from huggingface_hub import constants
    except ImportError:
        return False
    return bool(getattr(constants, "HF_HUB_OFFLINE", False))


def _download_tokenizer_json_matches(
    model: str, *, revision: str | None, local_files_only: bool, include_v41: bool = False, include_glm: bool = False
) -> bool:
    path = _hub_download(model, "tokenizer.json", revision=revision, local_files_only=local_files_only)
    if path is None:
        return False
    digests = DEEPSEEK_V4_TOKENIZER_JSON_SHA256
    if include_v41:
        digests = digests | DEEPSEEK_V41_TOKENIZER_JSON_SHA256
    if include_glm:
        digests |= GLM5_TOKENIZER_JSON_SHA256
    return _sha256(path) in digests


def _hub_tokenizer_json_matches(
    model: str, *, revision: str | None, local_files_only: bool, include_v41: bool = False, include_glm: bool = False
) -> bool:
    """Whether the Hub ``tokenizer.json`` is a pinned official form.

    Online against the official endpoint, one HEAD request answers from
    server metadata when the answer is proven (or sha256-strength), avoiding
    the byte download for unrelated models. Global or per-call offline mode,
    non-official endpoints, metadata failures, malformed fields, unknown etag
    schemes, a missing commit pin, and ambiguous metadata all use the
    unchanged byte-digest path; the fallback download is pinned to the commit
    the HEAD observed so the two reads are coherent. No result is cached.
    """
    if local_files_only or _hub_offline() or not _official_hub_endpoint():
        return _download_tokenizer_json_matches(
            model,
            revision=revision,
            local_files_only=local_files_only,
            include_v41=include_v41,
            include_glm=include_glm,
        )
    metadata = _head_tokenizer_json_metadata(model, revision)
    if metadata is _HEAD_ABSENT:
        return False
    revision_for_download = revision
    if metadata is not None:
        pinned = _pinned_commit(metadata)
        if pinned is not None:
            decision = _metadata_decision(
                getattr(metadata, "size", None),
                getattr(metadata, "etag", None),
                include_v41=include_v41,
                include_glm=include_glm,
            )
            if decision is not None:
                return decision
            revision_for_download = pinned
        # Without a valid commit pin the metadata answer is unusable: no
        # metadata negative, full byte reads at the caller's revision.
    return _download_tokenizer_json_matches(
        model, revision=revision_for_download, local_files_only=False, include_v41=include_v41, include_glm=include_glm
    )


def is_deepseek_v4_tokenizer_source(
    tokenizer_model: str | None,
    *,
    revision: str | None = None,
    local_files_only: bool = False,
) -> bool:
    """Whether a V4 signal restricts ``tokenizer_model`` to installed code.

    Recognition is data-first; names never substitute for missing data:

    1. a local artifact directory is recognized only through its data --
       ``config.json`` ``model_type == "deepseek_v4"`` (read as JSON; never
       an ``AutoConfig`` load, never code execution) or a ``tokenizer.json``
       content digest matching a pinned official digest (which also covers
       sources without a readable ``config.json``, such as a
       ``save_pretrained`` tokenizer-only directory). An explicit different
       model family takes precedence over shared tokenizer bytes, retaining
       its existing renderer and loading policy. Missing/empty model types
       and the generic ``"model"`` saved-tokenizer marker permit digest
       fallback. Directory basenames and ancestors never contribute identity,
       so a renamed artifact keeps
       the decision its data earns and nothing more, or
    2. one of the two digest-reviewed Hugging Face repositories
       (``DEEPSEEK_V4_REPOSITORIES``) is recognized without a read, so a
       failed advisory fetch cannot reopen remote code for an
       already-reviewed source. Other hub or resource IDs -- including
       reviewed mirror/Fireworks aliases -- are recognized only through
       their data, or
    3. a hub source whose ``config.json``/``tokenizer.json`` data matches
       the same rules, fetched data-only.

    This is semantic family recognition, not permission to load code.
    Loading boundaries use ``requires_code_free_tokenizer_loading`` instead:
    shared reviewed bytes can restrict loading without selecting a renderer.
    Neither predicate establishes provenance or authorizes execution.
    ``tokenizer_model`` is used exactly as
    passed (a local directory name may contain a colon; any hub-style
    ``name:suffix`` handling belongs to the caller). Any read or transport
    failure returns ``False`` (not recognized), leaving the caller's
    current family decision unchanged.
    """
    return _tokenizer_source_matches(
        tokenizer_model, revision=revision, local_files_only=local_files_only, explicit_family_wins=True
    )


def is_kimi_k3_k31_tokenizer_source(
    tokenizer_model: str | None,
    *,
    revision: str | None = None,
    local_files_only: bool = False,
) -> bool:
    """Whether a Kimi K3/K3.1 signal restricts ``tokenizer_model`` to installed code.

    Same data-first contract as :func:`is_deepseek_v4_tokenizer_source`,
    with the Kimi data signal: a local artifact directory or hub source is
    recognized through ``config.json`` ``model_type`` in
    ``KIMI_K3_K31_MODEL_TYPES`` (read as JSON; never an ``AutoConfig`` load,
    never code execution), or through the shared ``tiktoken.model``
    vocabulary digest combined with a pinned ``tokenizer_config.json``
    digest. An explicit different model family takes precedence over shared
    tokenizer bytes for family recognition; missing/empty model types and
    the generic ``"model"`` saved-tokenizer marker permit the digest
    fallback. Directory basenames and ancestors never contribute identity.

    This is semantic family recognition, not permission to load code, and
    never establishes provenance. Any read or transport failure returns
    ``False`` (not recognized), leaving the caller's current family
    decision unchanged.
    """
    return _kimi_k3_k31_source_matches(
        tokenizer_model, revision=revision, local_files_only=local_files_only, explicit_family_wins=True
    )


def requires_code_free_tokenizer_loading(
    tokenizer_model: str | None,
    *,
    revision: str | None = None,
    local_files_only: bool = False,
) -> bool:
    """Restrict recognized reviewed data to installed tokenizer/processor code.

    Covers DeepSeek V4/V4.1, Kimi K3/K3.1 and GLM-5 releases. A shared reviewed tokenizer digest
    is restrictive even when mutable
    ``model_type`` names another family. Unlike semantic family recognition,
    this must not select a renderer or encoder: it only keeps checkpoint
    Python inert. Unknown data retains the caller's existing policy.
    A match never establishes authenticity or authorizes execution.
    """
    return _tokenizer_source_matches(
        tokenizer_model, revision=revision, local_files_only=local_files_only, explicit_family_wins=False
    ) or _kimi_k3_k31_source_matches(
        tokenizer_model, revision=revision, local_files_only=local_files_only, explicit_family_wins=False
    )


def _local_kimi_k3_k31_data_matches(root: Path) -> bool:
    """Raw pinned data or a saved native profile; neither authorizes code."""
    config = _read_json(root / "tokenizer_config.json") or {}
    profile = config.get("kimi_native_profile")
    if isinstance(profile, str) and profile in KIMI_K3_K31_MODEL_TYPES and (root / "tokenizer.json").is_file():
        return True
    if _sha256(root / "tiktoken.model") != KIMI_K3_K31_TIKTOKEN_MODEL_SHA256:
        return False
    return (
        _sha256(root / "tokenizer_config.json") in KIMI_K3_K31_TOKENIZER_CONFIG_SHA256
        or is_kimi_k32_flash_tokenizer_config(config)
    )


def _hub_kimi_k3_k31_data_matches(model: str, *, revision: str | None, local_files_only: bool) -> bool:
    """Byte-digest recognition of the reviewed Kimi data on the Hub.

    No metadata prefilter: ``tiktoken.model`` is not LFS-pinned by digest on
    every mirror, and the file is small enough (2.8 MB) that a cached byte
    read is the reliable signal. Both reads are data-only downloads.
    """
    config_path = _hub_download(model, "tokenizer_config.json", revision=revision, local_files_only=local_files_only)
    config = _read_json(config_path) if config_path is not None else None
    profile = config.get("kimi_native_profile") if config else None
    if isinstance(profile, str) and profile in KIMI_K3_K31_MODEL_TYPES:
        return _hub_download(model, "tokenizer.json", revision=revision, local_files_only=local_files_only) is not None
    vocab_path = _hub_download(model, "tiktoken.model", revision=revision, local_files_only=local_files_only)
    if vocab_path is None or _sha256(vocab_path) != KIMI_K3_K31_TIKTOKEN_MODEL_SHA256:
        return False
    if config_path is None:
        config_path = _hub_download(model, "tokenizer_config.json", revision=revision, local_files_only=local_files_only)
        config = _read_json(config_path) if config_path is not None else None
    return config_path is not None and (
        _sha256(config_path) in KIMI_K3_K31_TOKENIZER_CONFIG_SHA256
        or is_kimi_k32_flash_tokenizer_config(config)
    )


def _kimi_k3_k31_source_matches(
    tokenizer_model: str | None,
    *,
    revision: str | None,
    local_files_only: bool,
    explicit_family_wins: bool,
) -> bool:
    """Kimi K3/K3.1 leg of source matching; see the public wrappers."""
    if not tokenizer_model:
        return False
    model = tokenizer_model
    local_dir = Path(model)
    if local_dir.is_dir():
        config = _read_json(local_dir / "config.json")
        model_type = config.get("model_type") if config is not None else None
        if isinstance(model_type, str) and model_type not in {"", "model"}:
            if model_type in KIMI_K3_K31_MODEL_TYPES:
                return True
            if explicit_family_wins:
                return False
        return _local_kimi_k3_k31_data_matches(local_dir)
    # Only the digest-reviewed pair skips the advisory read; reviewed
    # Fireworks aliases are selected-context identities
    # (is_kimi_k3_k31_model_name), not no-read source shortcuts.
    if model in KIMI_K3_K31_REPOSITORIES:
        return True
    config_path = _hub_download(
        model,
        "config.json",
        revision=revision,
        local_files_only=local_files_only,
    )
    if config_path is not None:
        config = _read_json(config_path)
        model_type = config.get("model_type") if config is not None else None
        if isinstance(model_type, str) and model_type not in {"", "model"}:
            if model_type in KIMI_K3_K31_MODEL_TYPES:
                return True
            if explicit_family_wins:
                return False
    return _hub_kimi_k3_k31_data_matches(model, revision=revision, local_files_only=local_files_only)


def _tokenizer_source_matches(
    tokenizer_model: str | None,
    *,
    revision: str | None,
    local_files_only: bool,
    explicit_family_wins: bool,
) -> bool:
    """Share data reads while keeping family selection separate from loading."""
    if not tokenizer_model:
        return False
    model = tokenizer_model
    model_types = {DEEPSEEK_V4_MODEL_TYPE}
    digests = DEEPSEEK_V4_TOKENIZER_JSON_SHA256
    repositories = DEEPSEEK_V4_REPOSITORIES
    if not explicit_family_wins:
        model_types.update(DEEPSEEK_V41_MODEL_TYPES)
        digests = digests | DEEPSEEK_V41_TOKENIZER_JSON_SHA256
        repositories = repositories | DEEPSEEK_V41_REPOSITORIES
        model_types.update(GLM5_MODEL_TYPES)
        digests |= GLM5_TOKENIZER_JSON_SHA256
        repositories |= GLM5_REPOSITORIES
    local_dir = Path(model)
    if local_dir.is_dir():
        config = _read_json(local_dir / "config.json")
        model_type = config.get("model_type") if config is not None else None
        if isinstance(model_type, str) and model_type not in {"", "model"}:
            if model_type in model_types:
                return True
            if explicit_family_wins:
                return False
        return _sha256(local_dir / "tokenizer.json") in digests
    # Only the digest-reviewed pair skips the advisory read; reviewed
    # mirror/Fireworks aliases are selected-context identities
    # (is_deepseek_v4_model_name), not no-read source shortcuts.
    if model in repositories:
        return True
    config_path = _hub_download(
        model,
        "config.json",
        revision=revision,
        local_files_only=local_files_only,
    )
    if config_path is not None:
        config = _read_json(config_path)
        model_type = config.get("model_type") if config is not None else None
        if isinstance(model_type, str) and model_type not in {"", "model"}:
            if model_type in model_types:
                return True
            if explicit_family_wins:
                return False
    return _hub_tokenizer_json_matches(
        model,
        revision=revision,
        local_files_only=local_files_only,
        include_v41=not explicit_family_wins,
        include_glm=not explicit_family_wins,
    )
