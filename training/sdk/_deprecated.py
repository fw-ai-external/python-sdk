"""Training compatibility functions retained until their announced removal.

Import implementations inside each function to keep lightweight clients lazy.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping
from typing_extensions import deprecated

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo

    # lazy: avoid a cycle with the original module that exports this alias
    from .managed import _ManagedTinkerConfig
    from .trainer import TrainerJobManager, TrainerServiceEndpoint
    from .deployment import DeploymentInfo, DeploymentManager


@deprecated(
    "_get_or_create_trainer is deprecated and will be removed in a future release. "
    "Use FiretitanServiceClient.from_firetitan_config instead.",
    category=FutureWarning,
)
def _get_or_create_trainer(
    trainer_mgr: TrainerJobManager,
    config: _ManagedTinkerConfig,
    *,
    max_context_length: int | None,
    profile_training_shape: str | None,
) -> TrainerServiceEndpoint:
    # lazy: avoid a cycle with the original module that exports this alias
    from .managed import _start_or_reuse_trainer, _wait_for_started_trainer

    started_trainer = _start_or_reuse_trainer(
        trainer_mgr,
        config,
        max_context_length=max_context_length,
        profile_training_shape=profile_training_shape,
    )
    return _wait_for_started_trainer(trainer_mgr, started_trainer.job, config)


@deprecated(
    "_create_or_reattach_deployment is deprecated and will be removed in a future release. "
    "Use FiretitanServiceClient.from_firetitan_config instead.",
    category=FutureWarning,
)
def _create_or_reattach_deployment(
    deploy_mgr: DeploymentManager,
    config: _ManagedTinkerConfig,
    *,
    trainer_job_name: str,
    deployment_shape: str | None,
) -> DeploymentInfo:
    # lazy: avoid a cycle with the original module that exports this alias
    from .managed import _create_or_reattach_deployment_result

    return _create_or_reattach_deployment_result(
        deploy_mgr,
        config,
        trainer_job_name=trainer_job_name,
        deployment_shape=deployment_shape,
    ).deployment


@deprecated(
    "_first_error_info is deprecated and will be removed in a future release. "
    "Use parse_training_api_error for structured errors instead.",
    category=FutureWarning,
)
def _first_error_info(value: Mapping[str, Any]) -> Mapping[str, Any] | None:
    # lazy: avoid a cycle with the original module that exports this alias
    from .errors import _ERROR_INFO_TYPE

    details = value.get("details", [])
    if not isinstance(details, list):
        return None
    for detail in details:
        if isinstance(detail, Mapping) and detail.get("@type") == _ERROR_INFO_TYPE:
            return detail
    return None


@deprecated(
    "_construct_field is deprecated and will be removed in a future release. "
    "Use model validation on the destination type instead.",
    category=FutureWarning,
)
def _construct_field(value: object, field: FieldInfo, key: str) -> object:
    # lazy: avoid a cycle with the original module that exports this alias
    from ._core._compat import field_get_default
    from ._core._models import construct_type

    if value is None:
        return field_get_default(field)

    type_ = field.annotation

    if type_ is None:
        raise RuntimeError(f"Unexpected field type is None for {key}")

    return construct_type(value=value, type_=type_, metadata=getattr(field, "metadata", None))
