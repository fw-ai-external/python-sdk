from typing import (
    Union as _Union,
    Mapping as _Mapping,
    ClassVar as _ClassVar,
    Iterable as _Iterable,
    Optional as _Optional,
)

from google.protobuf import message as _message, descriptor as _descriptor
from google.protobuf.internal import containers as _containers, enum_type_wrapper as _enum_type_wrapper

DESCRIPTOR: _descriptor.FileDescriptor

class DType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DTYPE_UNSPECIFIED: _ClassVar[DType]
    DTYPE_INT64: _ClassVar[DType]
    DTYPE_FLOAT32: _ClassVar[DType]

class NullValue(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    NULL_VALUE: _ClassVar[NullValue]

class Severity(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SEVERITY_UNSPECIFIED: _ClassVar[Severity]
    SEVERITY_DEBUG: _ClassVar[Severity]
    SEVERITY_INFO: _ClassVar[Severity]
    SEVERITY_WARNING: _ClassVar[Severity]
    SEVERITY_ERROR: _ClassVar[Severity]
    SEVERITY_CRITICAL: _ClassVar[Severity]

DTYPE_UNSPECIFIED: DType
DTYPE_INT64: DType
DTYPE_FLOAT32: DType
NULL_VALUE: NullValue
SEVERITY_UNSPECIFIED: Severity
SEVERITY_DEBUG: Severity
SEVERITY_INFO: Severity
SEVERITY_WARNING: Severity
SEVERITY_ERROR: Severity
SEVERITY_CRITICAL: Severity

class Tensor(_message.Message):
    __slots__ = ("dtype", "shape", "data", "is_scalar")
    DTYPE_FIELD_NUMBER: _ClassVar[int]
    SHAPE_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    IS_SCALAR_FIELD_NUMBER: _ClassVar[int]
    dtype: DType
    shape: _containers.RepeatedScalarFieldContainer[int]
    data: bytes
    is_scalar: bool
    def __init__(
        self,
        dtype: _Optional[_Union[DType, str]] = ...,
        shape: _Optional[_Iterable[int]] = ...,
        data: _Optional[bytes] = ...,
        is_scalar: bool = ...,
    ) -> None: ...

class TextChunk(_message.Message):
    __slots__ = ("tokens",)
    TOKENS_FIELD_NUMBER: _ClassVar[int]
    tokens: bytes
    def __init__(self, tokens: _Optional[bytes] = ...) -> None: ...

class ImageChunk(_message.Message):
    __slots__ = ("data", "expected_tokens")
    DATA_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_TOKENS_FIELD_NUMBER: _ClassVar[int]
    data: bytes
    expected_tokens: int
    def __init__(self, data: _Optional[bytes] = ..., expected_tokens: _Optional[int] = ...) -> None: ...

class Chunk(_message.Message):
    __slots__ = ("text", "image")
    TEXT_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    text: TextChunk
    image: ImageChunk
    def __init__(
        self, text: _Optional[_Union[TextChunk, _Mapping]] = ..., image: _Optional[_Union[ImageChunk, _Mapping]] = ...
    ) -> None: ...

class StorageFile(_message.Message):
    __slots__ = ("store_id", "file_id", "format", "row_count", "expires_at")
    STORE_ID_FIELD_NUMBER: _ClassVar[int]
    FILE_ID_FIELD_NUMBER: _ClassVar[int]
    FORMAT_FIELD_NUMBER: _ClassVar[int]
    ROW_COUNT_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_AT_FIELD_NUMBER: _ClassVar[int]
    store_id: str
    file_id: str
    format: str
    row_count: int
    expires_at: int
    def __init__(
        self,
        store_id: _Optional[str] = ...,
        file_id: _Optional[str] = ...,
        format: _Optional[str] = ...,
        row_count: _Optional[int] = ...,
        expires_at: _Optional[int] = ...,
    ) -> None: ...

class StorageSpan(_message.Message):
    __slots__ = ("file_index", "file_row_start", "input_token_start", "count")
    FILE_INDEX_FIELD_NUMBER: _ClassVar[int]
    FILE_ROW_START_FIELD_NUMBER: _ClassVar[int]
    INPUT_TOKEN_START_FIELD_NUMBER: _ClassVar[int]
    COUNT_FIELD_NUMBER: _ClassVar[int]
    file_index: int
    file_row_start: int
    input_token_start: int
    count: int
    def __init__(
        self,
        file_index: _Optional[int] = ...,
        file_row_start: _Optional[int] = ...,
        input_token_start: _Optional[int] = ...,
        count: _Optional[int] = ...,
    ) -> None: ...

class References(_message.Message):
    __slots__ = ("length", "files", "spans")
    LENGTH_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    SPANS_FIELD_NUMBER: _ClassVar[int]
    length: int
    files: _containers.RepeatedCompositeFieldContainer[StorageFile]
    spans: _containers.RepeatedCompositeFieldContainer[StorageSpan]
    def __init__(
        self,
        length: _Optional[int] = ...,
        files: _Optional[_Iterable[_Union[StorageFile, _Mapping]]] = ...,
        spans: _Optional[_Iterable[_Union[StorageSpan, _Mapping]]] = ...,
    ) -> None: ...

class Datum(_message.Message):
    __slots__ = ("chunks", "loss_fn_inputs", "routing", "sampling_mask", "sample_extra", "rollout_tokens", "advantage")
    class LossFnInputsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: Tensor
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[Tensor, _Mapping]] = ...) -> None: ...

    CHUNKS_FIELD_NUMBER: _ClassVar[int]
    LOSS_FN_INPUTS_FIELD_NUMBER: _ClassVar[int]
    ROUTING_FIELD_NUMBER: _ClassVar[int]
    SAMPLING_MASK_FIELD_NUMBER: _ClassVar[int]
    SAMPLE_EXTRA_FIELD_NUMBER: _ClassVar[int]
    ROLLOUT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    ADVANTAGE_FIELD_NUMBER: _ClassVar[int]
    chunks: _containers.RepeatedCompositeFieldContainer[Chunk]
    loss_fn_inputs: _containers.MessageMap[str, Tensor]
    routing: References
    sampling_mask: References
    sample_extra: References
    rollout_tokens: References
    advantage: float
    def __init__(
        self,
        chunks: _Optional[_Iterable[_Union[Chunk, _Mapping]]] = ...,
        loss_fn_inputs: _Optional[_Mapping[str, Tensor]] = ...,
        routing: _Optional[_Union[References, _Mapping]] = ...,
        sampling_mask: _Optional[_Union[References, _Mapping]] = ...,
        sample_extra: _Optional[_Union[References, _Mapping]] = ...,
        rollout_tokens: _Optional[_Union[References, _Mapping]] = ...,
        advantage: _Optional[float] = ...,
    ) -> None: ...

class ConfigValue(_message.Message):
    __slots__ = ("bool_value", "int_value", "float_value", "string_value", "null_value", "list_value", "map_value")
    BOOL_VALUE_FIELD_NUMBER: _ClassVar[int]
    INT_VALUE_FIELD_NUMBER: _ClassVar[int]
    FLOAT_VALUE_FIELD_NUMBER: _ClassVar[int]
    STRING_VALUE_FIELD_NUMBER: _ClassVar[int]
    NULL_VALUE_FIELD_NUMBER: _ClassVar[int]
    LIST_VALUE_FIELD_NUMBER: _ClassVar[int]
    MAP_VALUE_FIELD_NUMBER: _ClassVar[int]
    bool_value: bool
    int_value: int
    float_value: float
    string_value: str
    null_value: NullValue
    list_value: ConfigList
    map_value: ConfigMap
    def __init__(
        self,
        bool_value: bool = ...,
        int_value: _Optional[int] = ...,
        float_value: _Optional[float] = ...,
        string_value: _Optional[str] = ...,
        null_value: _Optional[_Union[NullValue, str]] = ...,
        list_value: _Optional[_Union[ConfigList, _Mapping]] = ...,
        map_value: _Optional[_Union[ConfigMap, _Mapping]] = ...,
    ) -> None: ...

class ConfigList(_message.Message):
    __slots__ = ("values",)
    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.RepeatedCompositeFieldContainer[ConfigValue]
    def __init__(self, values: _Optional[_Iterable[_Union[ConfigValue, _Mapping]]] = ...) -> None: ...

class ConfigMap(_message.Message):
    __slots__ = ("values",)
    class ValuesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: ConfigValue
        def __init__(
            self, key: _Optional[str] = ..., value: _Optional[_Union[ConfigValue, _Mapping]] = ...
        ) -> None: ...

    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.MessageMap[str, ConfigValue]
    def __init__(self, values: _Optional[_Mapping[str, ConfigValue]] = ...) -> None: ...

class TrainingRequest(_message.Message):
    __slots__ = ("seq_id", "data", "loss_fn", "loss_fn_config", "pretrain_step")
    class LossFnConfigEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: ConfigValue
        def __init__(
            self, key: _Optional[str] = ..., value: _Optional[_Union[ConfigValue, _Mapping]] = ...
        ) -> None: ...

    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    LOSS_FN_FIELD_NUMBER: _ClassVar[int]
    LOSS_FN_CONFIG_FIELD_NUMBER: _ClassVar[int]
    PRETRAIN_STEP_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    data: _containers.RepeatedCompositeFieldContainer[Datum]
    loss_fn: str
    loss_fn_config: _containers.MessageMap[str, ConfigValue]
    pretrain_step: int
    def __init__(
        self,
        seq_id: _Optional[int] = ...,
        data: _Optional[_Iterable[_Union[Datum, _Mapping]]] = ...,
        loss_fn: _Optional[str] = ...,
        loss_fn_config: _Optional[_Mapping[str, ConfigValue]] = ...,
        pretrain_step: _Optional[int] = ...,
    ) -> None: ...

class CustomLossInput(_message.Message):
    __slots__ = ("name", "rank")
    NAME_FIELD_NUMBER: _ClassVar[int]
    RANK_FIELD_NUMBER: _ClassVar[int]
    name: str
    rank: int
    def __init__(self, name: _Optional[str] = ..., rank: _Optional[int] = ...) -> None: ...

class CustomLossNode(_message.Message):
    __slots__ = ("op", "name", "target", "args", "kwargs")
    class KwargsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: ConfigValue
        def __init__(
            self, key: _Optional[str] = ..., value: _Optional[_Union[ConfigValue, _Mapping]] = ...
        ) -> None: ...

    OP_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ARGS_FIELD_NUMBER: _ClassVar[int]
    KWARGS_FIELD_NUMBER: _ClassVar[int]
    op: str
    name: str
    target: str
    args: _containers.RepeatedCompositeFieldContainer[ConfigValue]
    kwargs: _containers.MessageMap[str, ConfigValue]
    def __init__(
        self,
        op: _Optional[str] = ...,
        name: _Optional[str] = ...,
        target: _Optional[str] = ...,
        args: _Optional[_Iterable[_Union[ConfigValue, _Mapping]]] = ...,
        kwargs: _Optional[_Mapping[str, ConfigValue]] = ...,
    ) -> None: ...

class CustomLossGraph(_message.Message):
    __slots__ = ("format", "nodes")
    FORMAT_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    format: int
    nodes: _containers.RepeatedCompositeFieldContainer[CustomLossNode]
    def __init__(
        self, format: _Optional[int] = ..., nodes: _Optional[_Iterable[_Union[CustomLossNode, _Mapping]]] = ...
    ) -> None: ...

class CreateCustomLossRequest(_message.Message):
    __slots__ = ("custom_loss_seq_id", "name", "inputs", "graph")
    CUSTOM_LOSS_SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    INPUTS_FIELD_NUMBER: _ClassVar[int]
    GRAPH_FIELD_NUMBER: _ClassVar[int]
    custom_loss_seq_id: int
    name: str
    inputs: _containers.RepeatedCompositeFieldContainer[CustomLossInput]
    graph: CustomLossGraph
    def __init__(
        self,
        custom_loss_seq_id: _Optional[int] = ...,
        name: _Optional[str] = ...,
        inputs: _Optional[_Iterable[_Union[CustomLossInput, _Mapping]]] = ...,
        graph: _Optional[_Union[CustomLossGraph, _Mapping]] = ...,
    ) -> None: ...

class CreateCustomLossResponse(_message.Message):
    __slots__ = ("loss_id",)
    LOSS_ID_FIELD_NUMBER: _ClassVar[int]
    loss_id: str
    def __init__(self, loss_id: _Optional[str] = ...) -> None: ...

class CreateSessionRequest(_message.Message):
    __slots__ = ("tags", "user_metadata", "sdk_version", "project_id")
    class UserMetadataEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...

    TAGS_FIELD_NUMBER: _ClassVar[int]
    USER_METADATA_FIELD_NUMBER: _ClassVar[int]
    SDK_VERSION_FIELD_NUMBER: _ClassVar[int]
    PROJECT_ID_FIELD_NUMBER: _ClassVar[int]
    tags: _containers.RepeatedScalarFieldContainer[str]
    user_metadata: _containers.ScalarMap[str, str]
    sdk_version: str
    project_id: str
    def __init__(
        self,
        tags: _Optional[_Iterable[str]] = ...,
        user_metadata: _Optional[_Mapping[str, str]] = ...,
        sdk_version: _Optional[str] = ...,
        project_id: _Optional[str] = ...,
    ) -> None: ...

class CreateSessionResponse(_message.Message):
    __slots__ = ("session_id", "info_message", "warning_message", "error_message")
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    INFO_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    WARNING_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    ERROR_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    session_id: str
    info_message: str
    warning_message: str
    error_message: str
    def __init__(
        self,
        session_id: _Optional[str] = ...,
        info_message: _Optional[str] = ...,
        warning_message: _Optional[str] = ...,
        error_message: _Optional[str] = ...,
    ) -> None: ...

class SessionHeartbeatRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SessionHeartbeatResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SessionStart(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class SessionEnd(_message.Message):
    __slots__ = ("duration",)
    DURATION_FIELD_NUMBER: _ClassVar[int]
    duration: str
    def __init__(self, duration: _Optional[str] = ...) -> None: ...

class UnhandledException(_message.Message):
    __slots__ = ("error_type", "error_message", "traceback")
    ERROR_TYPE_FIELD_NUMBER: _ClassVar[int]
    ERROR_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    TRACEBACK_FIELD_NUMBER: _ClassVar[int]
    error_type: str
    error_message: str
    traceback: str
    def __init__(
        self, error_type: _Optional[str] = ..., error_message: _Optional[str] = ..., traceback: _Optional[str] = ...
    ) -> None: ...

class GenericEvent(_message.Message):
    __slots__ = ("event_name", "event_data")
    class EventDataEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...

    EVENT_NAME_FIELD_NUMBER: _ClassVar[int]
    EVENT_DATA_FIELD_NUMBER: _ClassVar[int]
    event_name: str
    event_data: _containers.ScalarMap[str, str]
    def __init__(self, event_name: _Optional[str] = ..., event_data: _Optional[_Mapping[str, str]] = ...) -> None: ...

class TelemetryEvent(_message.Message):
    __slots__ = (
        "event_id",
        "event_session_index",
        "severity",
        "timestamp",
        "session_start",
        "session_end",
        "unhandled_exception",
        "generic",
    )
    EVENT_ID_FIELD_NUMBER: _ClassVar[int]
    EVENT_SESSION_INDEX_FIELD_NUMBER: _ClassVar[int]
    SEVERITY_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    SESSION_START_FIELD_NUMBER: _ClassVar[int]
    SESSION_END_FIELD_NUMBER: _ClassVar[int]
    UNHANDLED_EXCEPTION_FIELD_NUMBER: _ClassVar[int]
    GENERIC_FIELD_NUMBER: _ClassVar[int]
    event_id: str
    event_session_index: int
    severity: Severity
    timestamp: str
    session_start: SessionStart
    session_end: SessionEnd
    unhandled_exception: UnhandledException
    generic: GenericEvent
    def __init__(
        self,
        event_id: _Optional[str] = ...,
        event_session_index: _Optional[int] = ...,
        severity: _Optional[_Union[Severity, str]] = ...,
        timestamp: _Optional[str] = ...,
        session_start: _Optional[_Union[SessionStart, _Mapping]] = ...,
        session_end: _Optional[_Union[SessionEnd, _Mapping]] = ...,
        unhandled_exception: _Optional[_Union[UnhandledException, _Mapping]] = ...,
        generic: _Optional[_Union[GenericEvent, _Mapping]] = ...,
    ) -> None: ...

class TelemetryRequest(_message.Message):
    __slots__ = ("platform", "sdk_version", "events")
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    SDK_VERSION_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    platform: str
    sdk_version: str
    events: _containers.RepeatedCompositeFieldContainer[TelemetryEvent]
    def __init__(
        self,
        platform: _Optional[str] = ...,
        sdk_version: _Optional[str] = ...,
        events: _Optional[_Iterable[_Union[TelemetryEvent, _Mapping]]] = ...,
    ) -> None: ...

class TelemetryResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class LoraConfig(_message.Message):
    __slots__ = ("rank", "alpha", "seed", "train_unembed", "train_mlp", "train_attn", "init_method")
    RANK_FIELD_NUMBER: _ClassVar[int]
    ALPHA_FIELD_NUMBER: _ClassVar[int]
    SEED_FIELD_NUMBER: _ClassVar[int]
    TRAIN_UNEMBED_FIELD_NUMBER: _ClassVar[int]
    TRAIN_MLP_FIELD_NUMBER: _ClassVar[int]
    TRAIN_ATTN_FIELD_NUMBER: _ClassVar[int]
    INIT_METHOD_FIELD_NUMBER: _ClassVar[int]
    rank: int
    alpha: int
    seed: int
    train_unembed: bool
    train_mlp: bool
    train_attn: bool
    init_method: str
    def __init__(
        self,
        rank: _Optional[int] = ...,
        alpha: _Optional[int] = ...,
        seed: _Optional[int] = ...,
        train_unembed: bool = ...,
        train_mlp: bool = ...,
        train_attn: bool = ...,
        init_method: _Optional[str] = ...,
    ) -> None: ...

class CreateModelRequest(_message.Message):
    __slots__ = ("model_seq_id", "base_model", "user_metadata", "lora_config", "base_only", "optimizer")
    class UserMetadataEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...

    MODEL_SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    BASE_MODEL_FIELD_NUMBER: _ClassVar[int]
    USER_METADATA_FIELD_NUMBER: _ClassVar[int]
    LORA_CONFIG_FIELD_NUMBER: _ClassVar[int]
    BASE_ONLY_FIELD_NUMBER: _ClassVar[int]
    OPTIMIZER_FIELD_NUMBER: _ClassVar[int]
    model_seq_id: int
    base_model: str
    user_metadata: _containers.ScalarMap[str, str]
    lora_config: LoraConfig
    base_only: bool
    optimizer: str
    def __init__(
        self,
        model_seq_id: _Optional[int] = ...,
        base_model: _Optional[str] = ...,
        user_metadata: _Optional[_Mapping[str, str]] = ...,
        lora_config: _Optional[_Union[LoraConfig, _Mapping]] = ...,
        base_only: bool = ...,
        optimizer: _Optional[str] = ...,
    ) -> None: ...

class LossCapabilities(_message.Message):
    __slots__ = (
        "supports_target_logprob_support",
        "supports_reinforce",
        "supports_score_centering",
        "supports_policy_importance_sampling",
        "supports_mc_score_centering",
        "supports_custom_loss_graph",
    )
    SUPPORTS_TARGET_LOGPROB_SUPPORT_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_REINFORCE_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_SCORE_CENTERING_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_POLICY_IMPORTANCE_SAMPLING_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_MC_SCORE_CENTERING_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_CUSTOM_LOSS_GRAPH_FIELD_NUMBER: _ClassVar[int]
    supports_target_logprob_support: bool
    supports_reinforce: bool
    supports_score_centering: bool
    supports_policy_importance_sampling: bool
    supports_mc_score_centering: bool
    supports_custom_loss_graph: bool
    def __init__(
        self,
        supports_target_logprob_support: bool = ...,
        supports_reinforce: bool = ...,
        supports_score_centering: bool = ...,
        supports_policy_importance_sampling: bool = ...,
        supports_mc_score_centering: bool = ...,
        supports_custom_loss_graph: bool = ...,
    ) -> None: ...

class CreateModelResult(_message.Message):
    __slots__ = (
        "model_id",
        "r3_store_id",
        "supports_router_replay",
        "supports_rdma_weight_sync",
        "rdma_weight_sync_enabled",
        "loss_capabilities",
        "supports_rollout_tokens_references",
    )
    MODEL_ID_FIELD_NUMBER: _ClassVar[int]
    R3_STORE_ID_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_ROUTER_REPLAY_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_RDMA_WEIGHT_SYNC_FIELD_NUMBER: _ClassVar[int]
    RDMA_WEIGHT_SYNC_ENABLED_FIELD_NUMBER: _ClassVar[int]
    LOSS_CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_ROLLOUT_TOKENS_REFERENCES_FIELD_NUMBER: _ClassVar[int]
    model_id: str
    r3_store_id: str
    supports_router_replay: bool
    supports_rdma_weight_sync: bool
    rdma_weight_sync_enabled: bool
    loss_capabilities: LossCapabilities
    supports_rollout_tokens_references: bool
    def __init__(
        self,
        model_id: _Optional[str] = ...,
        r3_store_id: _Optional[str] = ...,
        supports_router_replay: bool = ...,
        supports_rdma_weight_sync: bool = ...,
        rdma_weight_sync_enabled: bool = ...,
        loss_capabilities: _Optional[_Union[LossCapabilities, _Mapping]] = ...,
        supports_rollout_tokens_references: bool = ...,
    ) -> None: ...

class GetInfoRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class GetInfoResponse(_message.Message):
    __slots__ = (
        "model_id",
        "model_name",
        "architecture",
        "tokenizer_id",
        "is_lora",
        "lora_rank",
        "supports_router_replay",
        "loss_capabilities",
        "supports_rollout_tokens_references",
        "supports_pretrain_steps",
        "next_step",
    )
    MODEL_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_NAME_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    TOKENIZER_ID_FIELD_NUMBER: _ClassVar[int]
    IS_LORA_FIELD_NUMBER: _ClassVar[int]
    LORA_RANK_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_ROUTER_REPLAY_FIELD_NUMBER: _ClassVar[int]
    LOSS_CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_ROLLOUT_TOKENS_REFERENCES_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_PRETRAIN_STEPS_FIELD_NUMBER: _ClassVar[int]
    NEXT_STEP_FIELD_NUMBER: _ClassVar[int]
    model_id: str
    model_name: str
    architecture: str
    tokenizer_id: str
    is_lora: bool
    lora_rank: int
    supports_router_replay: bool
    loss_capabilities: LossCapabilities
    supports_rollout_tokens_references: bool
    supports_pretrain_steps: bool
    next_step: int
    def __init__(
        self,
        model_id: _Optional[str] = ...,
        model_name: _Optional[str] = ...,
        architecture: _Optional[str] = ...,
        tokenizer_id: _Optional[str] = ...,
        is_lora: bool = ...,
        lora_rank: _Optional[int] = ...,
        supports_router_replay: bool = ...,
        loss_capabilities: _Optional[_Union[LossCapabilities, _Mapping]] = ...,
        supports_rollout_tokens_references: bool = ...,
        supports_pretrain_steps: bool = ...,
        next_step: _Optional[int] = ...,
    ) -> None: ...

class UnloadModelRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class UnloadModelResult(_message.Message):
    __slots__ = ("model_id",)
    MODEL_ID_FIELD_NUMBER: _ClassVar[int]
    model_id: str
    def __init__(self, model_id: _Optional[str] = ...) -> None: ...

class AdamParams(_message.Message):
    __slots__ = (
        "learning_rate",
        "beta1",
        "beta2",
        "eps",
        "weight_decay",
        "grad_clip_norm",
        "return_grad_norms",
        "emit_grad_norm_metrics_enabled",
        "emit_grad_norm_metrics_policy",
    )
    LEARNING_RATE_FIELD_NUMBER: _ClassVar[int]
    BETA1_FIELD_NUMBER: _ClassVar[int]
    BETA2_FIELD_NUMBER: _ClassVar[int]
    EPS_FIELD_NUMBER: _ClassVar[int]
    WEIGHT_DECAY_FIELD_NUMBER: _ClassVar[int]
    GRAD_CLIP_NORM_FIELD_NUMBER: _ClassVar[int]
    RETURN_GRAD_NORMS_FIELD_NUMBER: _ClassVar[int]
    EMIT_GRAD_NORM_METRICS_ENABLED_FIELD_NUMBER: _ClassVar[int]
    EMIT_GRAD_NORM_METRICS_POLICY_FIELD_NUMBER: _ClassVar[int]
    learning_rate: float
    beta1: float
    beta2: float
    eps: float
    weight_decay: float
    grad_clip_norm: float
    return_grad_norms: bool
    emit_grad_norm_metrics_enabled: bool
    emit_grad_norm_metrics_policy: str
    def __init__(
        self,
        learning_rate: _Optional[float] = ...,
        beta1: _Optional[float] = ...,
        beta2: _Optional[float] = ...,
        eps: _Optional[float] = ...,
        weight_decay: _Optional[float] = ...,
        grad_clip_norm: _Optional[float] = ...,
        return_grad_norms: bool = ...,
        emit_grad_norm_metrics_enabled: bool = ...,
        emit_grad_norm_metrics_policy: _Optional[str] = ...,
    ) -> None: ...

class DimuonParams(_message.Message):
    __slots__ = (
        "learning_rate",
        "beta1",
        "grad_clip_norm",
        "emit_grad_norm_metrics_enabled",
        "emit_grad_norm_metrics_policy",
    )
    LEARNING_RATE_FIELD_NUMBER: _ClassVar[int]
    BETA1_FIELD_NUMBER: _ClassVar[int]
    GRAD_CLIP_NORM_FIELD_NUMBER: _ClassVar[int]
    EMIT_GRAD_NORM_METRICS_ENABLED_FIELD_NUMBER: _ClassVar[int]
    EMIT_GRAD_NORM_METRICS_POLICY_FIELD_NUMBER: _ClassVar[int]
    learning_rate: float
    beta1: float
    grad_clip_norm: float
    emit_grad_norm_metrics_enabled: bool
    emit_grad_norm_metrics_policy: str
    def __init__(
        self,
        learning_rate: _Optional[float] = ...,
        beta1: _Optional[float] = ...,
        grad_clip_norm: _Optional[float] = ...,
        emit_grad_norm_metrics_enabled: bool = ...,
        emit_grad_norm_metrics_policy: _Optional[str] = ...,
    ) -> None: ...

class OptimizerParams(_message.Message):
    __slots__ = ("dimuon",)
    DIMUON_FIELD_NUMBER: _ClassVar[int]
    dimuon: DimuonParams
    def __init__(self, dimuon: _Optional[_Union[DimuonParams, _Mapping]] = ...) -> None: ...

class OptimStepRequest(_message.Message):
    __slots__ = ("seq_id", "adam_params", "grad_accumulation_normalization", "optimizer_params")
    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    ADAM_PARAMS_FIELD_NUMBER: _ClassVar[int]
    GRAD_ACCUMULATION_NORMALIZATION_FIELD_NUMBER: _ClassVar[int]
    OPTIMIZER_PARAMS_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    adam_params: AdamParams
    grad_accumulation_normalization: str
    optimizer_params: OptimizerParams
    def __init__(
        self,
        seq_id: _Optional[int] = ...,
        adam_params: _Optional[_Union[AdamParams, _Mapping]] = ...,
        grad_accumulation_normalization: _Optional[str] = ...,
        optimizer_params: _Optional[_Union[OptimizerParams, _Mapping]] = ...,
    ) -> None: ...

class OptimStepResult(_message.Message):
    __slots__ = ("metrics",)
    class MetricsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...

    METRICS_FIELD_NUMBER: _ClassVar[int]
    metrics: _containers.ScalarMap[str, float]
    def __init__(self, metrics: _Optional[_Mapping[str, float]] = ...) -> None: ...

class SaveWeightsRequest(_message.Message):
    __slots__ = ("seq_id", "path", "ttl_seconds")
    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    TTL_SECONDS_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    path: str
    ttl_seconds: int
    def __init__(
        self, seq_id: _Optional[int] = ..., path: _Optional[str] = ..., ttl_seconds: _Optional[int] = ...
    ) -> None: ...

class PretrainPoint(_message.Message):
    __slots__ = ("step", "doc", "offset", "identity")
    STEP_FIELD_NUMBER: _ClassVar[int]
    DOC_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    step: int
    doc: int
    offset: int
    identity: str
    def __init__(
        self,
        step: _Optional[int] = ...,
        doc: _Optional[int] = ...,
        offset: _Optional[int] = ...,
        identity: _Optional[str] = ...,
    ) -> None: ...

class SaveWeightsResult(_message.Message):
    __slots__ = ("path", "pretrain")
    PATH_FIELD_NUMBER: _ClassVar[int]
    PRETRAIN_FIELD_NUMBER: _ClassVar[int]
    path: str
    pretrain: PretrainPoint
    def __init__(
        self, path: _Optional[str] = ..., pretrain: _Optional[_Union[PretrainPoint, _Mapping]] = ...
    ) -> None: ...

class DecisionCalibration(_message.Message):
    __slots__ = ("contract", "objective", "temperature", "fit_rows", "metrics")
    class TemperatureEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...

    class FitRowsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...

    class MetricsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: DecisionMetrics
        def __init__(
            self, key: _Optional[str] = ..., value: _Optional[_Union[DecisionMetrics, _Mapping]] = ...
        ) -> None: ...

    CONTRACT_FIELD_NUMBER: _ClassVar[int]
    OBJECTIVE_FIELD_NUMBER: _ClassVar[int]
    TEMPERATURE_FIELD_NUMBER: _ClassVar[int]
    FIT_ROWS_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    contract: str
    objective: str
    temperature: _containers.ScalarMap[str, float]
    fit_rows: _containers.ScalarMap[str, int]
    metrics: _containers.MessageMap[str, DecisionMetrics]
    def __init__(
        self,
        contract: _Optional[str] = ...,
        objective: _Optional[str] = ...,
        temperature: _Optional[_Mapping[str, float]] = ...,
        fit_rows: _Optional[_Mapping[str, int]] = ...,
        metrics: _Optional[_Mapping[str, DecisionMetrics]] = ...,
    ) -> None: ...

class DecisionMetrics(_message.Message):
    __slots__ = ("values",)
    class ValuesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...

    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.ScalarMap[str, float]
    def __init__(self, values: _Optional[_Mapping[str, float]] = ...) -> None: ...

class SamplerCheckpointMetadata(_message.Message):
    __slots__ = ("decision_calibration",)
    DECISION_CALIBRATION_FIELD_NUMBER: _ClassVar[int]
    decision_calibration: DecisionCalibration
    def __init__(self, decision_calibration: _Optional[_Union[DecisionCalibration, _Mapping]] = ...) -> None: ...

class SaveWeightsForSamplerRequest(_message.Message):
    __slots__ = (
        "seq_id",
        "path",
        "sampling_session_seq_id",
        "ttl_seconds",
        "checkpoint_type",
        "export_precision",
        "export_rounding",
        "metadata",
    )
    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    SAMPLING_SESSION_SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    TTL_SECONDS_FIELD_NUMBER: _ClassVar[int]
    CHECKPOINT_TYPE_FIELD_NUMBER: _ClassVar[int]
    EXPORT_PRECISION_FIELD_NUMBER: _ClassVar[int]
    EXPORT_ROUNDING_FIELD_NUMBER: _ClassVar[int]
    METADATA_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    path: str
    sampling_session_seq_id: int
    ttl_seconds: int
    checkpoint_type: str
    export_precision: str
    export_rounding: str
    metadata: SamplerCheckpointMetadata
    def __init__(
        self,
        seq_id: _Optional[int] = ...,
        path: _Optional[str] = ...,
        sampling_session_seq_id: _Optional[int] = ...,
        ttl_seconds: _Optional[int] = ...,
        checkpoint_type: _Optional[str] = ...,
        export_precision: _Optional[str] = ...,
        export_rounding: _Optional[str] = ...,
        metadata: _Optional[_Union[SamplerCheckpointMetadata, _Mapping]] = ...,
    ) -> None: ...

class SaveWeightsForSamplerResult(_message.Message):
    __slots__ = ("path",)
    PATH_FIELD_NUMBER: _ClassVar[int]
    path: str
    def __init__(self, path: _Optional[str] = ...) -> None: ...

class LoadWeightsRequest(_message.Message):
    __slots__ = ("seq_id", "path", "optimizer")
    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    OPTIMIZER_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    path: str
    optimizer: bool
    def __init__(self, seq_id: _Optional[int] = ..., path: _Optional[str] = ..., optimizer: bool = ...) -> None: ...

class LoadWeightsResult(_message.Message):
    __slots__ = ("path", "pretrain")
    PATH_FIELD_NUMBER: _ClassVar[int]
    PRETRAIN_FIELD_NUMBER: _ClassVar[int]
    path: str
    pretrain: PretrainPoint
    def __init__(
        self, path: _Optional[str] = ..., pretrain: _Optional[_Union[PretrainPoint, _Mapping]] = ...
    ) -> None: ...

class LoadAdapterRequest(_message.Message):
    __slots__ = ("seq_id", "adapter_path")
    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    ADAPTER_PATH_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    adapter_path: str
    def __init__(self, seq_id: _Optional[int] = ..., adapter_path: _Optional[str] = ...) -> None: ...

class LoadAdapterResult(_message.Message):
    __slots__ = ("model_id", "adapter_ref", "adapter_path", "lora_rank")
    MODEL_ID_FIELD_NUMBER: _ClassVar[int]
    ADAPTER_REF_FIELD_NUMBER: _ClassVar[int]
    ADAPTER_PATH_FIELD_NUMBER: _ClassVar[int]
    LORA_RANK_FIELD_NUMBER: _ClassVar[int]
    model_id: str
    adapter_ref: str
    adapter_path: str
    lora_rank: int
    def __init__(
        self,
        model_id: _Optional[str] = ...,
        adapter_ref: _Optional[str] = ...,
        adapter_path: _Optional[str] = ...,
        lora_rank: _Optional[int] = ...,
    ) -> None: ...

class WeightSyncRequest(_message.Message):
    __slots__ = (
        "seq_id",
        "session_id",
        "source_epoch",
        "operation_id",
        "hotload_url",
        "hotload_headers",
        "deployment",
        "reset_prompt_cache",
        "protocol_version",
        "transport",
    )
    class HotloadHeadersEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...

    SEQ_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_EPOCH_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    HOTLOAD_URL_FIELD_NUMBER: _ClassVar[int]
    HOTLOAD_HEADERS_FIELD_NUMBER: _ClassVar[int]
    DEPLOYMENT_FIELD_NUMBER: _ClassVar[int]
    RESET_PROMPT_CACHE_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    TRANSPORT_FIELD_NUMBER: _ClassVar[int]
    seq_id: int
    session_id: str
    source_epoch: str
    operation_id: str
    hotload_url: str
    hotload_headers: _containers.ScalarMap[str, str]
    deployment: str
    reset_prompt_cache: str
    protocol_version: int
    transport: str
    def __init__(
        self,
        seq_id: _Optional[int] = ...,
        session_id: _Optional[str] = ...,
        source_epoch: _Optional[str] = ...,
        operation_id: _Optional[str] = ...,
        hotload_url: _Optional[str] = ...,
        hotload_headers: _Optional[_Mapping[str, str]] = ...,
        deployment: _Optional[str] = ...,
        reset_prompt_cache: _Optional[str] = ...,
        protocol_version: _Optional[int] = ...,
        transport: _Optional[str] = ...,
    ) -> None: ...

class WeightSyncResult(_message.Message):
    __slots__ = ("version", "optimizer_version", "metrics")
    class MetricsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...

    VERSION_FIELD_NUMBER: _ClassVar[int]
    OPTIMIZER_VERSION_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    version: str
    optimizer_version: int
    metrics: _containers.ScalarMap[str, float]
    def __init__(
        self,
        version: _Optional[str] = ...,
        optimizer_version: _Optional[int] = ...,
        metrics: _Optional[_Mapping[str, float]] = ...,
    ) -> None: ...

class ServerCapabilities(_message.Message):
    __slots__ = (
        "supported_models",
        "max_request_seq_len",
        "internal_seq_len",
        "seq_len_alignment",
        "seq_len_min",
        "supports_custom_loss_graph",
    )
    SUPPORTED_MODELS_FIELD_NUMBER: _ClassVar[int]
    MAX_REQUEST_SEQ_LEN_FIELD_NUMBER: _ClassVar[int]
    INTERNAL_SEQ_LEN_FIELD_NUMBER: _ClassVar[int]
    SEQ_LEN_ALIGNMENT_FIELD_NUMBER: _ClassVar[int]
    SEQ_LEN_MIN_FIELD_NUMBER: _ClassVar[int]
    SUPPORTS_CUSTOM_LOSS_GRAPH_FIELD_NUMBER: _ClassVar[int]
    supported_models: _containers.RepeatedScalarFieldContainer[str]
    max_request_seq_len: int
    internal_seq_len: int
    seq_len_alignment: int
    seq_len_min: int
    supports_custom_loss_graph: bool
    def __init__(
        self,
        supported_models: _Optional[_Iterable[str]] = ...,
        max_request_seq_len: _Optional[int] = ...,
        internal_seq_len: _Optional[int] = ...,
        seq_len_alignment: _Optional[int] = ...,
        seq_len_min: _Optional[int] = ...,
        supports_custom_loss_graph: bool = ...,
    ) -> None: ...

class Checkpoint(_message.Message):
    __slots__ = ("checkpoint_id", "checkpoint_type")
    CHECKPOINT_ID_FIELD_NUMBER: _ClassVar[int]
    CHECKPOINT_TYPE_FIELD_NUMBER: _ClassVar[int]
    checkpoint_id: str
    checkpoint_type: str
    def __init__(self, checkpoint_id: _Optional[str] = ..., checkpoint_type: _Optional[str] = ...) -> None: ...

class CheckpointList(_message.Message):
    __slots__ = ("checkpoints",)
    CHECKPOINTS_FIELD_NUMBER: _ClassVar[int]
    checkpoints: _containers.RepeatedCompositeFieldContainer[Checkpoint]
    def __init__(self, checkpoints: _Optional[_Iterable[_Union[Checkpoint, _Mapping]]] = ...) -> None: ...

class SubmitResponse(_message.Message):
    __slots__ = ("request_id",)
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    def __init__(self, request_id: _Optional[str] = ...) -> None: ...

class RetrieveFutureRequest(_message.Message):
    __slots__ = ("allow_metadata_only",)
    ALLOW_METADATA_ONLY_FIELD_NUMBER: _ClassVar[int]
    allow_metadata_only: bool
    def __init__(self, allow_metadata_only: bool = ...) -> None: ...

class DatumOutput(_message.Message):
    __slots__ = ("tensors",)
    class TensorsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: Tensor
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[Tensor, _Mapping]] = ...) -> None: ...

    TENSORS_FIELD_NUMBER: _ClassVar[int]
    tensors: _containers.MessageMap[str, Tensor]
    def __init__(self, tensors: _Optional[_Mapping[str, Tensor]] = ...) -> None: ...

class TrainingResult(_message.Message):
    __slots__ = ("loss_fn_output_type", "outputs", "metrics")
    class MetricsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...

    LOSS_FN_OUTPUT_TYPE_FIELD_NUMBER: _ClassVar[int]
    OUTPUTS_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    loss_fn_output_type: str
    outputs: _containers.RepeatedCompositeFieldContainer[DatumOutput]
    metrics: _containers.ScalarMap[str, float]
    def __init__(
        self,
        loss_fn_output_type: _Optional[str] = ...,
        outputs: _Optional[_Iterable[_Union[DatumOutput, _Mapping]]] = ...,
        metrics: _Optional[_Mapping[str, float]] = ...,
    ) -> None: ...

class FuturePending(_message.Message):
    __slots__ = ("checkpoint_loading", "message", "progress", "queue_snapshot")
    CHECKPOINT_LOADING_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    QUEUE_SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    checkpoint_loading: bool
    message: str
    progress: str
    queue_snapshot: FutureQueueSnapshot
    def __init__(
        self,
        checkpoint_loading: bool = ...,
        message: _Optional[str] = ...,
        progress: _Optional[str] = ...,
        queue_snapshot: _Optional[_Union[FutureQueueSnapshot, _Mapping]] = ...,
    ) -> None: ...

class FutureQueueSnapshot(_message.Message):
    __slots__ = ("running", "estimated_wait_seconds")
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    ESTIMATED_WAIT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    running: bool
    estimated_wait_seconds: float
    def __init__(self, running: bool = ..., estimated_wait_seconds: _Optional[float] = ...) -> None: ...

class FutureMetadata(_message.Message):
    __slots__ = ("response_payload_size",)
    RESPONSE_PAYLOAD_SIZE_FIELD_NUMBER: _ClassVar[int]
    response_payload_size: int
    def __init__(self, response_payload_size: _Optional[int] = ...) -> None: ...

class FieldError(_message.Message):
    __slots__ = ("path", "message", "kind")
    PATH_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    path: str
    message: str
    kind: str
    def __init__(
        self, path: _Optional[str] = ..., message: _Optional[str] = ..., kind: _Optional[str] = ...
    ) -> None: ...

class Error(_message.Message):
    __slots__ = ("status", "message", "category", "error_class", "fields")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    CATEGORY_FIELD_NUMBER: _ClassVar[int]
    ERROR_CLASS_FIELD_NUMBER: _ClassVar[int]
    FIELDS_FIELD_NUMBER: _ClassVar[int]
    status: int
    message: str
    category: str
    error_class: str
    fields: _containers.RepeatedCompositeFieldContainer[FieldError]
    def __init__(
        self,
        status: _Optional[int] = ...,
        message: _Optional[str] = ...,
        category: _Optional[str] = ...,
        error_class: _Optional[str] = ...,
        fields: _Optional[_Iterable[_Union[FieldError, _Mapping]]] = ...,
    ) -> None: ...

class FutureResponse(_message.Message):
    __slots__ = (
        "pending",
        "metadata",
        "error",
        "training",
        "optim_step",
        "create_model",
        "unload_model",
        "save_weights",
        "save_weights_for_sampler",
        "load_weights",
        "load_adapter",
        "weight_sync",
    )
    PENDING_FIELD_NUMBER: _ClassVar[int]
    METADATA_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    TRAINING_FIELD_NUMBER: _ClassVar[int]
    OPTIM_STEP_FIELD_NUMBER: _ClassVar[int]
    CREATE_MODEL_FIELD_NUMBER: _ClassVar[int]
    UNLOAD_MODEL_FIELD_NUMBER: _ClassVar[int]
    SAVE_WEIGHTS_FIELD_NUMBER: _ClassVar[int]
    SAVE_WEIGHTS_FOR_SAMPLER_FIELD_NUMBER: _ClassVar[int]
    LOAD_WEIGHTS_FIELD_NUMBER: _ClassVar[int]
    LOAD_ADAPTER_FIELD_NUMBER: _ClassVar[int]
    WEIGHT_SYNC_FIELD_NUMBER: _ClassVar[int]
    pending: FuturePending
    metadata: FutureMetadata
    error: Error
    training: TrainingResult
    optim_step: OptimStepResult
    create_model: CreateModelResult
    unload_model: UnloadModelResult
    save_weights: SaveWeightsResult
    save_weights_for_sampler: SaveWeightsForSamplerResult
    load_weights: LoadWeightsResult
    load_adapter: LoadAdapterResult
    weight_sync: WeightSyncResult
    def __init__(
        self,
        pending: _Optional[_Union[FuturePending, _Mapping]] = ...,
        metadata: _Optional[_Union[FutureMetadata, _Mapping]] = ...,
        error: _Optional[_Union[Error, _Mapping]] = ...,
        training: _Optional[_Union[TrainingResult, _Mapping]] = ...,
        optim_step: _Optional[_Union[OptimStepResult, _Mapping]] = ...,
        create_model: _Optional[_Union[CreateModelResult, _Mapping]] = ...,
        unload_model: _Optional[_Union[UnloadModelResult, _Mapping]] = ...,
        save_weights: _Optional[_Union[SaveWeightsResult, _Mapping]] = ...,
        save_weights_for_sampler: _Optional[_Union[SaveWeightsForSamplerResult, _Mapping]] = ...,
        load_weights: _Optional[_Union[LoadWeightsResult, _Mapping]] = ...,
        load_adapter: _Optional[_Union[LoadAdapterResult, _Mapping]] = ...,
        weight_sync: _Optional[_Union[WeightSyncResult, _Mapping]] = ...,
    ) -> None: ...
