"""Explicit common annual anchors for cross-sectional research."""

from datetime import date


def anchor(day: date, *, before_filing_deadline: bool = False) -> date:
    """Never mix issuers' fiscal years inside a cohort. Legacy callers keep prior-FY rules."""
    if before_filing_deadline and day.month > 4:
        raise ValueError("early-year annual policy is limited to January through April")
    return date(day.year - (2 if before_filing_deadline else 1), 12, 31)
