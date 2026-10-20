"""Replay explicit daily risk labels; never manufacture security-master intervals.

This bounded projection is independent of price/fill and legal-listing state. Only
native labels 1/2/3 are supported in v1. Other historical regimes require their own
source qualification. Even complete session coverage is not P1 source acceptance.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.security_master import RiskWarningStatus

FIELDS = ("Stkcd", "Trddt", "Trdsta", "Filling")
# Exact observed vendor dictionary, including its original punctuation.
STATUS_MEANING = (
    "1=正常交易，2=ST，3＝*ST，4＝S（2006年10月9日及之后股改未完成），"  # noqa: RUF001
    "5＝SST，6＝S*ST，7=G（2006年10月9日之前已完成股改），8=GST，9=G*ST，"  # noqa: RUF001
    "10=U（2006年10月9日之前股改未完成），11=UST，12=U*ST，13=N，14=NST，15=N*ST，16=PT"  # noqa: RUF001
)
FILLING_MEANING = "0=不填充，正常交易数据。1=非节假日填充，2=节假日填充。"  # noqa: RUF001
_LABELS = {1: RiskWarningStatus.NORMAL, 2: RiskWarningStatus.ST, 3: RiskWarningStatus.STAR_ST}
_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class RiskStatusObservation:
    symbol: str
    session_date: date
    risk_warning_status: RiskWarningStatus
    available_at: datetime


@dataclass(frozen=True)
class RiskStatusCoverage:
    """Observation coverage only; not legal-listed or continuous risk history."""

    symbol: str
    start_date: date
    end_date: date
    decision_time: datetime
    observations: tuple[RiskStatusObservation, ...]
    missing_session_dates: tuple[date, ...]
    excluded_filled_dates: tuple[date, ...]
    schema_version: Literal["csmar.daily-risk-status-coverage.v1"] = "csmar.daily-risk-status-coverage.v1"

    @property
    def session_coverage_complete(self) -> bool:
        return bool(self.observations) and not self.missing_session_dates


def replay_risk_status_captures(
    captures: Iterable[dict[str, Any]], *, symbol: str, start_date: date, end_date: date,
    sessions: Mapping[date, bool], decision_time: datetime,
) -> RiskStatusCoverage:
    """Require exact successful COUNT/QUERY pairs and independent natural-day calendar.

    Failed captures must be retained separately by intake, not rewritten as successful
    empty responses. Missing or carried-forward session labels remain missing. Source
    query completion is the conservative availability clock, never the historic date.
    """
    cutoff = _aware(decision_time)
    if (re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", symbol) is None
        or start_date > end_date or end_date > cutoff.astimezone(_SHANGHAI).date()):
        raise ValueError("invalid explicit risk-status scope")
    days = {start_date + timedelta(days=i) for i in range((end_date-start_date).days+1)}
    if not days <= sessions.keys() or any(type(sessions[day]) is not bool for day in days):
        raise ValueError("independent natural-day calendar is incomplete")
    expected = {day for day in days if sessions[day]}
    observations: dict[date, RiskStatusObservation] = {}
    filled: set[date] = set()
    seen: set[date] = set()
    for capture in captures:
        rows, first, last, observed = _successful_capture(capture, symbol, cutoff)
        if first < start_date or last > end_date:
            raise ValueError("risk-status request lies outside declared scope")
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(FIELDS) or row["Stkcd"] != symbol[:6]:
                raise ValueError("risk-status row projection/symbol differs")
            day = _day(row["Trddt"])
            if not first <= day <= last or day in seen:
                raise ValueError("duplicate or out-of-request risk-status date")
            seen.add(day)
            label = _label(row["Trdsta"])
            filling = row["Filling"]
            if type(filling) is not str or filling not in {"0", "1", "2"}:
                raise ValueError("unknown risk-status filling code")
            if sessions[day] != (filling != "2"):
                raise ValueError("risk-status filling conflicts with official calendar")
            if filling != "0":
                filled.add(day)
                continue
            if datetime.combine(day, time(15), _SHANGHAI) > observed:
                raise ValueError("daily risk-status observation precedes session close")
            observations[day] = RiskStatusObservation(symbol, day, label, observed)
    return RiskStatusCoverage(
        symbol, start_date, end_date, cutoff,
        tuple(observations[day] for day in sorted(observations)),
        tuple(sorted(expected-observations.keys())), tuple(sorted(filled)),
    )


def _successful_capture(
    capture: dict[str, Any], symbol: str, cutoff: datetime,
) -> tuple[list[dict[str, Any]], date, date, datetime]:
    request = capture.get("request")
    if not isinstance(request, dict):
        raise ValueError("risk-status request missing")
    first, last = _day(request.get("startTime")), _day(request.get("endTime"))
    if (not 0 <= (last-first).days <= 30 or request != {
        "table": "TRDNEW_Dalyr", "columns": list(FIELDS), "condition": f"Stkcd='{symbol[:6]}'",
        "startTime": first.isoformat(), "endTime": last.isoformat(),
    }):
        raise ValueError("risk-status request projection/scope differs")
    calls = capture.get("calls")
    if not isinstance(calls, list) or len(calls) != 2:
        raise ValueError("risk-status COUNT/QUERY pair missing")
    previous: datetime | None = None
    for call, kind, endpoint in zip(calls, ("COUNT", "QUERY"), ("getDataCount", "query"), strict=True):
        if (not isinstance(call, dict) or call.get("kind") != kind or call.get("status") != "SUCCESS"
            or call.get("endpoint") != f"csmar-single/pythonQuery/{endpoint}"
            or call.get("request") != request):
            raise ValueError("risk-status COUNT/QUERY pair failed or differs")
        began, finished = _clock(call.get("capture_started_at")), _clock(call.get("capture_completed_at"))
        if began > finished or finished > cutoff or (previous is not None and began < previous):
            raise ValueError("risk-status source clocks invalid or unavailable at decision time")
        previous = finished
    count, response = calls[0].get("data"), calls[1].get("data")
    if type(count) is not int or not 0 <= count <= 31 or not isinstance(response, dict):
        raise ValueError("risk-status bounded count/response invalid")
    rows, dictionary = response.get("previewDatas"), response.get("fieldQueryVos")
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("risk-status COUNT/QUERY row counts differ")
    if (not isinstance(dictionary, list) or len(dictionary) != len(FIELDS)
        or any(not isinstance(field, dict) for field in dictionary)):
        raise ValueError("risk-status dictionary missing")
    by_field = {field.get("field"): field for field in dictionary}
    if set(by_field) != set(FIELDS) or any(
        by_field[field].get("fieldType") != ("decimal" if field == "Trdsta" else "Nvarchar")
        for field in FIELDS
    ):
        raise ValueError("risk-status dictionary projection/type changed")
    if (by_field["Trdsta"].get("fieldExplain") != STATUS_MEANING
        or by_field["Filling"].get("fieldExplain") != FILLING_MEANING):
        raise ValueError("risk-status dictionary meaning changed")
    assert previous is not None
    return rows, first, last, previous


def _label(value: Any) -> RiskWarningStatus:
    if type(value) not in {str, int, float} or len(str(value)) > 32:
        raise ValueError("unsupported native risk-status code")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number not in _LABELS:
            raise ValueError("unsupported native risk-status code")
        return _LABELS[int(number)]
    except InvalidOperation:
        raise ValueError("unsupported native risk-status code") from None


def _day(value: Any) -> date:
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("invalid risk-status date")
    return date.fromisoformat(value)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("risk-status clock must be timezone aware")
    return value.astimezone(UTC)


def _clock(value: Any) -> datetime:
    if type(value) is not str:
        raise ValueError("risk-status capture clock missing")
    return _aware(datetime.fromisoformat(value))
