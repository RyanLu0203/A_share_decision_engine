"""Daily operations package with lazy public-contract exports.

Keeping package import lightweight lets the static scheduler run without loading
the optional lakehouse/PyArrow decision stack.  Public contracts remain available
through normal attribute or ``from ... import ...`` access.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "DAILY_RUN_REQUEST_FORMAT_VERSION",
    "DailyRunMode",
    "DailyRunRequest",
    "DailyStage",
    "FailureCategory",
    "OperationalHealth",
    "StageStatus",
    "canonical_model_bytes",
    "canonical_model_sha256",
    "daily_run_id",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    contracts = import_module("ashare_decision_engine.orchestration.contracts")
    value = getattr(contracts, name)
    globals()[name] = value
    return value
