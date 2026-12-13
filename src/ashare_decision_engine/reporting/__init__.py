"""Keep independent quote review usable without the optional P9 analytics stack."""

from importlib import import_module
from typing import Any

__all__ = [
    "DAILY_REPORT_FORMAT_VERSION",
    "PAPER_RESEARCH_DISCLAIMER",
    "DailyDecisionReport",
    "build_failure_report",
    "build_success_report",
    "render_daily_report_markdown",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module("ashare_decision_engine.reporting.daily"), name)
    globals()[name] = value
    return value
