"""Synthetic source-shaped fixtures; no live-provider acceptance is implied."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta

import pytest

from ashare_decision_engine.data.providers.csmar_risk_status import (
    FIELDS,
    FILLING_MEANING,
    STATUS_MEANING,
    replay_risk_status_captures,
)
from ashare_decision_engine.data.security_master import RiskWarningStatus

START, END = date(2025, 1, 1), date(2025, 1, 3)
CUTOFF = datetime(2026, 10, 19, tzinfo=UTC)
SESSIONS = {START: False, date(2025, 1, 2): True, END: True}


def capture():
    request = {"table": "TRDNEW_Dalyr", "columns": list(FIELDS), "condition": "Stkcd='001356'",
               "startTime": str(START), "endTime": str(END)}
    rows = [{"Stkcd": "001356", "Trddt": str(day), "Trdsta": 1, "Filling": "0" if opened else "2"}
            for day, opened in SESSIONS.items()]
    dictionary = [{"field": field, "fieldType": "decimal" if field == "Trdsta" else "Nvarchar",
                   "fieldExplain": STATUS_MEANING if field == "Trdsta" else FILLING_MEANING if field == "Filling" else "synthetic"}
                  for field in FIELDS]
    return {"request": request, "calls": [
        {"kind": kind, "status": "SUCCESS", "request": copy.deepcopy(request),
         "endpoint": f"csmar-single/pythonQuery/{endpoint}",
         "capture_started_at": (CUTOFF-timedelta(seconds=4-i*2)).isoformat(),
         "capture_completed_at": (CUTOFF-timedelta(seconds=3-i*2)).isoformat(),
         "data": len(rows) if kind == "COUNT" else {"previewDatas": rows, "fieldQueryVos": dictionary}}
        for i, (kind, endpoint) in enumerate((("COUNT", "getDataCount"), ("QUERY", "query")))
    ]}


def replay(value=None, **kwargs):
    return replay_risk_status_captures(
        [value if value is not None else capture()], symbol="001356.SZ", start_date=START,
        end_date=END, sessions=SESSIONS, decision_time=kwargs.pop("decision_time", CUTOFF), **kwargs,
    )


def rows(value):
    return value["calls"][1]["data"]["previewDatas"]


def test_native_normal_status_is_not_inferred_from_names_or_missing_events():
    result = replay()
    assert result.session_coverage_complete
    assert [row.session_date for row in result.observations] == [date(2025, 1, 2), END]
    assert all(row.risk_warning_status is RiskWarningStatus.NORMAL for row in result.observations)


def test_explicit_labels_preserve_actual_availability_without_manufacturing_intervals():
    value = capture()
    rows(value)[1]["Trdsta"] = "2.0"
    rows(value)[2]["Trdsta"] = 3.0
    result = replay(value)
    assert result.session_coverage_complete
    assert result.excluded_filled_dates == (START,)
    assert [row.risk_warning_status for row in result.observations] == [RiskWarningStatus.ST, RiskWarningStatus.STAR_ST]
    assert all(row.available_at == CUTOFF-timedelta(seconds=1) for row in result.observations)
    assert all(not hasattr(row, "effective_from") for row in result.observations)


def test_missing_and_nonholiday_filled_sessions_stay_missing():
    value = capture()
    rows(value)[1]["Filling"] = "1"
    rows(value).pop()
    value["calls"][0]["data"] = 2
    result = replay(value)
    assert not result.session_coverage_complete
    assert not result.observations
    assert result.missing_session_dates == (date(2025, 1, 2), END)
    assert result.excluded_filled_dates == (START, date(2025, 1, 2))


def test_successful_zero_result_is_an_explicit_gap_not_normal_status():
    value = capture()
    rows(value).clear()
    value["calls"][0]["data"] = 0
    result = replay(value)
    assert not result.session_coverage_complete
    assert len(result.missing_session_dates) == 2


@pytest.mark.parametrize("code", [None, True, False, 0, 4, 16, "NaN", "Infinity", "1.01", "unknown"])
def test_unknown_or_unsupported_regimes_never_default_to_normal(code):
    value = capture()
    rows(value)[1]["Trdsta"] = code
    with pytest.raises(ValueError, match="unsupported native risk-status"):
        replay(value)


@pytest.mark.parametrize("mutation", ["missing_dictionary", "duplicate_field", "type", "meaning", "filling_meaning",
                                    "extra_column", "symbol", "date", "duplicate_date", "open_holiday_fill",
                                    "closed_unfilled", "unknown_fill", "count", "boolean_count", "failed_query",
                                    "count_only", "endpoint", "request", "call_request", "long_scope"])
def test_incomplete_or_changed_native_closure_is_rejected(mutation):
    value = capture()
    query = value["calls"][1]
    dictionary = query["data"]["fieldQueryVos"]
    if mutation == "missing_dictionary":
        query["data"].pop("fieldQueryVos")
    elif mutation == "duplicate_field":
        dictionary[-1] = copy.deepcopy(dictionary[0])
    elif mutation == "type":
        dictionary[2]["fieldType"] = "Nvarchar"
    elif mutation == "meaning":
        dictionary[2]["fieldExplain"] = "1=ST"
    elif mutation == "filling_meaning":
        dictionary[3]["fieldExplain"] = "changed"
    elif mutation == "extra_column":
        rows(value)[0]["name"] = "ST-prefix-is-not-evidence"
    elif mutation == "symbol":
        rows(value)[0]["Stkcd"] = "000001"
    elif mutation == "date":
        rows(value)[0]["Trddt"] = "2025-01-04"
    elif mutation == "duplicate_date":
        rows(value)[1]["Trddt"] = str(START)
    elif mutation == "open_holiday_fill":
        rows(value)[1]["Filling"] = "2"
    elif mutation == "closed_unfilled":
        rows(value)[0]["Filling"] = "0"
    elif mutation == "unknown_fill":
        rows(value)[0]["Filling"] = 2
    elif mutation in {"count", "boolean_count"}:
        value["calls"][0]["data"] = 2 if mutation == "count" else True
    elif mutation == "failed_query":
        query["status"] = "REJECTED"
    elif mutation == "count_only":
        value["calls"].pop()
    elif mutation == "endpoint":
        query["endpoint"] = "different/query"
    elif mutation == "request":
        value["request"]["condition"] = "Stkcd='000001'"
    elif mutation == "call_request":
        query["request"]["condition"] = "Stkcd='000001'"
    else:
        value["request"]["endTime"] = "2025-02-01"
    with pytest.raises(ValueError):
        replay(value)


@pytest.mark.parametrize("mutation", ["naive_cutoff", "unavailable", "reversed", "overlapping_calls", "before_close"])
def test_real_source_clocks_and_close_are_enforced(mutation):
    value = capture()
    cutoff = CUTOFF
    if mutation == "naive_cutoff":
        cutoff = cutoff.replace(tzinfo=None)
    elif mutation == "unavailable":
        cutoff -= timedelta(seconds=2)
    elif mutation == "reversed":
        value["calls"][1]["capture_started_at"] = CUTOFF.isoformat()
    elif mutation == "overlapping_calls":
        value["calls"][1]["capture_started_at"] = value["calls"][0]["capture_started_at"]
    else:
        for call in value["calls"]:
            for field in ("capture_started_at", "capture_completed_at"):
                call[field] = datetime(2025, 1, 3, 6, tzinfo=UTC).isoformat()
    with pytest.raises(ValueError):
        replay(value, decision_time=cutoff)


def test_calendar_must_cover_every_natural_day_and_cross_batch_duplicates_fail():
    with pytest.raises(ValueError, match="natural-day calendar"):
        replay_risk_status_captures([capture()], symbol="001356.SZ", start_date=START, end_date=END,
                                    sessions={END: True}, decision_time=CUTOFF)
    with pytest.raises(ValueError, match="duplicate"):
        replay_risk_status_captures([capture(), capture()], symbol="001356.SZ", start_date=START, end_date=END,
                                    sessions=SESSIONS, decision_time=CUTOFF)
