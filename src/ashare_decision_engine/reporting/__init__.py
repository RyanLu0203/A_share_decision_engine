"""Deterministic P9 research-report contracts and renderers."""

from ashare_decision_engine.reporting.daily import (
    DAILY_REPORT_FORMAT_VERSION,
    PAPER_RESEARCH_DISCLAIMER,
    DailyDecisionReport,
    build_failure_report,
    build_success_report,
    render_daily_report_markdown,
)

__all__ = [
    "DAILY_REPORT_FORMAT_VERSION",
    "PAPER_RESEARCH_DISCLAIMER",
    "DailyDecisionReport",
    "build_failure_report",
    "build_success_report",
    "render_daily_report_markdown",
]
