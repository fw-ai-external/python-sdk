from typing_extensions import Literal, TypeAlias

__all__ = ["LossFnType"]

LossFnType: TypeAlias = Literal[
    "custom",
    "cross_entropy",
    "importance_sampling",
    "ppo",
    "cispo",
    "dro",
    "dapo",
    "gspo",
    "dppo",
    "reinforce",
]
