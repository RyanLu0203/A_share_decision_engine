"""Exact, scoped checks for upgraded unadjusted quotes and dated suspension events."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from ashare_decision_engine.data.providers.csmar_status import DailyStateObservation

DAILY_FIELDS = ("Stkcd", "Trddt", "Trdsta", "Filling", "Opnprc", "Hiprc", "Loprc", "Clsprc",
                "Dnshrtrd", "Dnvaltrd", "PreClosePrice", "LimitDown", "LimitUp", "LimitStatus")
EVENT_FIELDS = ("Stkcd", "Annctime", "Type", "Suspdate", "Susptime", "Resmdate", "Resmtime", "Timeperd", "Reason")


def _number(value: Any) -> Decimal:
    if type(value) not in {int, float, str} or len(str(value)) > 64:
        raise ValueError("invalid candidate number")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or abs(number) >= Decimal("1e18"):
            raise ValueError("invalid candidate number domain")
    except InvalidOperation:
        raise ValueError("invalid candidate number") from None
    return number


def _day(value: Any) -> date:
    if type(value) is not str or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise ValueError("invalid candidate date")
    return date.fromisoformat(value)


def _clock(value: Any) -> time:
    if type(value) is not str or re.fullmatch(r"\d{1,2}:\d{2}", value) is None:
        raise ValueError("invalid candidate minute clock")
    hour, minute = map(int, value.split(":"))
    return time(hour, minute)


def query_rows(probe: dict[str, Any], *, table: str, fields: tuple[str, ...],
               symbol: str, start: date, end: date, maximum: int) -> list[dict[str, Any]]:
    expected = {"table": table, "columns": list(fields), "condition": f"Stkcd='{symbol[:6]}'",
                "startTime": start.isoformat(), "endTime": end.isoformat()}
    if (probe.get("format") != "csmar.source-candidate-probe.v1" or probe.get("request") != expected
        or type(probe.get("count")) is not int or not 0 <= probe["count"] <= maximum):
        raise ValueError("candidate query scope/count differs")
    response = probe.get("response")
    if not isinstance(response, dict) or not isinstance(response.get("previewDatas"), list):
        raise ValueError("candidate response missing rows")
    rows: list[dict[str, Any]] = response["previewDatas"]
    if len(rows) != probe["count"] or any(
        not isinstance(row, dict) or set(row) != set(fields) or row["Stkcd"] != symbol[:6] for row in rows
    ):
        raise ValueError("candidate projection/count differs")
    dictionary = response.get("fieldQueryVos")
    if not isinstance(dictionary, list) or len(dictionary) != len(fields):
        raise ValueError("candidate query dictionary missing")
    by_field = {row.get("field"): row for row in dictionary if isinstance(row, dict)}
    string_fields = {"Stkcd", "Trddt", "Filling", "Reason"}
    date_fields = {"Annctime", "Suspdate", "Susptime", "Resmdate", "Resmtime"}
    if set(by_field) != set(fields):
        raise ValueError("candidate dictionary grain differs")
    for field in fields:
        expected_type = "Nvarchar" if field in string_fields else "Datetime" if field in date_fields else "decimal"
        if by_field[field].get("fieldType") != expected_type:
            raise ValueError("candidate source type changed")
    if table == "TRDNEW_Dalyr":
        if any("人民币元" not in str(by_field[field].get("fieldExplain"))
               for field in ("Opnprc", "Hiprc", "Loprc", "Clsprc", "Dnvaltrd")):
            raise ValueError("candidate A-share currency declaration missing")
    elif (by_field["Type"].get("fieldExplain") != "1=停牌，2=退市,3=暂停上市"  # noqa: RUF001 — exact vendor text
          or "单位：小时" not in str(by_field["Timeperd"].get("fieldExplain"))):  # noqa: RUF001 — exact vendor text
        raise ValueError("candidate suspension meaning changed")
    return rows


def compare_trading_sources(
    states: list[DailyStateObservation], daily: list[dict[str, Any]], events: list[dict[str, Any]],
    sessions: dict[date, bool], start: date, end: date,
) -> dict[str, Any]:
    """No tolerance or source overwrite; filled quotes never become actual bars.

    Event durations use only the independently observed regular-session calendar.
    Scope is a single month. Cross-month relevant intervals remain unsupported.
    """
    state_by_day = {row.day: row for row in states}
    daily_by_day = {_day(row["Trddt"]): row for row in daily}
    if len(state_by_day) != len(states) or len(daily_by_day) != len(daily):
        raise ValueError("duplicate source dates")
    expected_days = {day for day, is_open in sessions.items() if is_open and start <= day <= end}
    if any(not start <= day <= end for day in daily_by_day):
        raise ValueError("candidate daily dates outside scope")
    failures: set[str] = set()
    if not expected_days:
        failures.add("NO_OFFICIAL_OPEN_SESSION")
    if not expected_days <= set(state_by_day) or not expected_days <= set(daily_by_day):
        failures.add("MISSING_OFFICIAL_OPEN_SESSION")
    filled_dates, normal_dates, amount_conflicts = [], [], []
    with localcontext() as context:
        context.prec = 50
        for day, row in sorted(daily_by_day.items()):
            filling = row["Filling"]
            if type(filling) is not str or filling not in {"0", "1", "2"}:
                raise ValueError("invalid upgraded filling state")
            volume, amount = _number(row["Dnshrtrd"]), _number(row["Dnvaltrd"])
            if volume < 0 or amount < 0 or volume != volume.to_integral_value():
                raise ValueError("invalid upgraded volume or amount")
            if filling != "0":
                filled_dates.append(day.isoformat())
                if volume or amount:
                    failures.add("FILLED_ROW_HAS_TURNOVER")
            else:
                normal_dates.append(day.isoformat())
                o, high, low, close = (_number(row[key]) for key in ("Opnprc", "Hiprc", "Loprc", "Clsprc"))
                if not 0 < low <= min(o, close) <= max(o, close) <= high or volume <= 0 or amount <= 0:
                    failures.add("NORMAL_ROW_PRICE_OR_TURNOVER_INVALID")
                if amount < low * volume - Decimal(10) or amount > high * volume + Decimal(10):
                    failures.add("UNADJUSTED_TURNOVER_OUTSIDE_OHLC_ENVELOPE")
            if (filling != "2") != sessions.get(day):
                failures.add("UPGRADED_CALENDAR_CONFLICT")
            state = state_by_day.get(day)
            if state is not None:
                if state.filling != filling or state.state != {"0": "0", "1": "1", "2": "2"}[filling] or state.volume_shares != volume:
                    failures.add("STATE_FILLING_OR_VOLUME_CONFLICT")
                if state.amount_cny != amount:
                    amount_conflicts.append(day.isoformat())
                    failures.add("STATE_AMOUNT_CONFLICT")
    digests = [hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False).encode()).hexdigest() for row in events]
    if len(set(digests)) != len(digests):
        failures.add("DUPLICATE_DATED_EVENT_ROWS")
    full_days: set[date] = set()
    intraday_days: set[date] = set()
    relevant_events = 0
    event_windows: dict[date, list[tuple[datetime, datetime]]] = {}
    for row in events:
        announced, begin_day, resume_day = (_day(row[key]) for key in ("Annctime", "Suspdate", "Resmdate"))
        begin = datetime.combine(begin_day, _clock(row["Susptime"]))
        resume = datetime.combine(resume_day, _clock(row["Resmtime"]))
        kind, hours = _number(row["Type"]), _number(row["Timeperd"])
        if kind not in {Decimal(1), Decimal(2), Decimal(3)} or resume < begin or announced > begin_day:
            raise ValueError("unsupported source event clocks/type")
        if resume_day < start or begin_day > end:
            continue
        relevant_events += 1
        if kind != 1 or sessions.get(begin_day) is not True or sessions.get(resume_day) is not True:
            failures.add("RELEVANT_EVENT_OUTSIDE_ACCEPTED_MONTH_OR_TYPE")
            continue
        minutes = 0
        for day, is_open in sorted(sessions.items()):
            if not is_open:
                continue
            overlap = 0
            for opening, closing in ((time(9, 30), time(11, 30)), (time(13), time(15))):
                left, right = max(begin, datetime.combine(day, opening)), min(resume, datetime.combine(day, closing))
                overlap += max(0, int((right - left).total_seconds()) // 60)
                if right > left and start <= day <= end:
                    prior = event_windows.setdefault(day, [])
                    if any(left < prior_right and prior_left < right for prior_left, prior_right in prior):
                        failures.add("OVERLAPPING_EVENT_INTERVALS")
                    prior.append((left, right))
            minutes += overlap
            if start <= day <= end:
                if overlap == 240:
                    full_days.add(day)
                elif overlap:
                    intraday_days.add(day)
        with localcontext() as context:
            context.prec = 50
            if Decimal(minutes) / Decimal(60) != hours:
                failures.add("EVENT_DURATION_CONFLICT")
    for day in expected_days:
        state = state_by_day.get(day)
        candidate_row = daily_by_day.get(day)
        if state is None or candidate_row is None:
            continue
        if day in full_days:
            if state.state != "1" or candidate_row["Filling"] != "1":
                failures.add("FULL_DAY_EVENT_STATE_CONFLICT")
        elif state.state != "0" or candidate_row["Filling"] != "0":
            failures.add("UNEXPLAINED_NON_NORMAL_OPEN_SESSION")
    return {
        "source_checks_passed": not failures, "failures": sorted(failures),
        "normal_unadjusted_dates": normal_dates, "filled_dates_excluded_from_bars": filled_dates,
        "exact_amount_conflict_dates": amount_conflicts,
        "dated_event_rows": len(events), "duplicate_dated_event_rows": len(digests) - len(set(digests)),
        "relevant_event_rows": relevant_events,
        "full_day_suspension_dates": sorted(day.isoformat() for day in full_days),
        "intraday_suspension_dates": sorted(day.isoformat() for day in intraday_days),
        "observation_scope_only": True, "policy_use_authorized": False,
    }
