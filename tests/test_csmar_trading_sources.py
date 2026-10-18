from __future__ import annotations

import copy
import hashlib
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.csmar_trading_sources import (
    DAILY_FIELDS,
    EVENT_FIELDS,
    compare_trading_sources,
    query_rows,
)
from ashare_decision_engine.data.providers.csmar import CsmarClient
from ashare_decision_engine.data.providers.csmar_status import replay
from ashare_decision_engine.storage import csmar_trading_sources as storage
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from ashare_decision_engine.storage.csmar_suspension_samples import store_evidence
from test_csmar import db as db
from test_csmar import native
from test_csmar import postgres_database as postgres_database
from test_csmar_suspension_samples import END, START, calendar, setup_private, source


def daily_rows():
    normal = {**native(Trddt="2025-01-03"), "Trdsta": 1, "Filling": "0",
              "PreClosePrice": "10", "LimitDown": "9", "LimitUp": "11", "LimitStatus": 0}
    filled = {**normal, "Trddt": "2025-01-02", "Filling": "1", "Dnshrtrd": 0,
              "Dnvaltrd": 0, "LimitStatus": None}
    return [filled, normal]


def events():
    return [{"Stkcd": "000001", "Annctime": "2025-01-02", "Type": 1,
             "Suspdate": "2025-01-02", "Susptime": "9:30", "Resmdate": "2025-01-03",
             "Resmtime": "9:30", "Timeperd": 4, "Reason": "synthetic"}]


def probe(table, fields, rows, start=START, end=END):
    strings = {"Stkcd", "Trddt", "Filling", "Reason"}
    dates = {"Annctime", "Suspdate", "Susptime", "Resmdate", "Resmtime"}
    dictionary = [{"field": field, "fieldTitle": field,
                   "fieldType": "Nvarchar" if field in strings else "Datetime" if field in dates else "decimal",
                   "fieldExplain": "人民币元"} for field in fields]
    for row in dictionary:
        if row["field"] == "Type":
            row["fieldExplain"] = "1=停牌，2=退市,3=暂停上市"  # noqa: RUF001 — exact vendor text
        elif row["field"] == "Timeperd":
            row["fieldExplain"] = "单位：小时"  # noqa: RUF001 — exact vendor text
    now = datetime.now(UTC).isoformat()
    return {"format": "csmar.source-candidate-probe.v1",
            "request": {"table": table, "columns": list(fields), "condition": "Stkcd='000001'",
                        "startTime": str(start), "endTime": str(end)},
            "count": len(rows), "response": {"previewDatas": rows, "fieldQueryVos": dictionary},
            "capture_started_at": now, "capture_completed_at": now}


def test_exact_new_source_family_excludes_filled_quotes_and_preserves_full_day_evidence():
    states, _ = replay(source(), "000001.SZ", START, END)
    result = compare_trading_sources(states, daily_rows(), events(), calendar(), START, END)
    assert result["source_checks_passed"] and not result["exact_amount_conflict_dates"]
    assert result["normal_unadjusted_dates"] == ["2025-01-03"]
    assert result["filled_dates_excluded_from_bars"] == result["full_day_suspension_dates"] == ["2025-01-02"]
    assert not result["policy_use_authorized"]


def test_intraday_event_is_not_misclassified_as_full_day():
    snapshot = source()
    snapshot["response"]["previewDatas"][0].update(Filling="0", StateCode="0", Volume=100, Amount=1100)
    states, _ = replay(snapshot, "000001.SZ", START, END)
    rows = daily_rows()
    rows[0].update(Filling="0", Dnshrtrd=100, Dnvaltrd=1100)
    event = events()[0]
    event.update(Resmdate="2025-01-02", Resmtime="10:30", Timeperd=1)
    result = compare_trading_sources(states, rows, [event], calendar(), START, END)
    assert result["source_checks_passed"] and result["intraday_suspension_dates"] == ["2025-01-02"]
    assert not result["full_day_suspension_dates"]


@pytest.mark.parametrize("mutation", ["amount", "filled_volume", "missing_day", "duration", "duplicate_event", "unexplained", "overlap"])
def test_source_conflicts_still_block(mutation):
    states, _ = replay(source(), "000001.SZ", START, END)
    rows, notices = daily_rows(), events()
    if mutation == "amount":
        rows[1]["Dnvaltrd"] = "1100.01"
    elif mutation == "filled_volume":
        rows[0]["Dnshrtrd"] = 1
    elif mutation == "missing_day":
        rows.pop()
    elif mutation == "duration":
        notices[0]["Timeperd"] = 1
    elif mutation == "duplicate_event":
        notices *= 2
    elif mutation == "unexplained":
        notices = []
    else:
        notices.append({**notices[0], "Reason": "other synthetic notice"})
    result = compare_trading_sources(states, rows, notices, calendar(), START, END)
    assert not result["source_checks_passed"] and result["failures"]


@pytest.mark.parametrize("mutation", ["scope", "count", "projection", "dictionary", "currency", "event_meaning"])
def test_changed_source_query_is_rejected(mutation):
    table, fields, rows = ("TSR_Stkstat", EVENT_FIELDS, events()) if mutation == "event_meaning" else ("TRDNEW_Dalyr", DAILY_FIELDS, daily_rows())
    value = probe(table, fields, rows)
    if mutation == "scope":
        value["request"]["condition"] = "Stkcd='300001'"
    elif mutation == "count":
        value["count"] = True
    elif mutation == "projection":
        value["response"]["previewDatas"][0]["unexpected"] = 1
    elif mutation == "dictionary":
        value["response"]["fieldQueryVos"][0]["fieldType"] = None
    elif mutation == "currency":
        value["response"]["fieldQueryVos"][-5]["fieldExplain"] = None
    else:
        next(row for row in value["response"]["fieldQueryVos"] if row["field"] == "Type")["fieldExplain"] = "changed"
    with pytest.raises(ValueError):
        query_rows(value, table=table, fields=fields, symbol="000001.SZ", start=START, end=END, maximum=31)


def store_probe(root, value):
    raw = canonical_json_bytes(value)
    digest = hashlib.sha256(raw).hexdigest()
    _write(_folder(root), f"candidate-probe-{digest}.json", raw)
    return digest


def test_offline_scoped_acceptance_cannot_promote_p2_or_backdate_knowledge(db, tmp_path, monkeypatch):
    evidence, _ = setup_private(db, tmp_path, monkeypatch)
    evidence_sha = store_evidence(tmp_path, evidence)
    daily_sha = store_probe(tmp_path, probe("TRDNEW_Dalyr", DAILY_FIELDS, daily_rows()))
    history_end = datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
    event_sha = store_probe(tmp_path, probe("TSR_Stkstat", EVENT_FIELDS, events(), date(1997, 3, 3), history_end))
    before = db.execute("SELECT * FROM csmar.import_batch").fetchall()
    monkeypatch.setattr(CsmarClient, "_call", lambda *a, **k: pytest.fail("offline network call"))
    result = storage.audit_trading_sources(db, tmp_path, evidence_sha, daily_sha, event_sha)
    assert result["status"] == "SCOPED_SOURCE_VALIDATED"
    assert result["end_to_end_acceptance"] == "BLOCKED" and result["remaining_gates"]
    assert not result["historical_pit_authorized"] and not result["policy_use_authorized"]
    assert datetime.fromisoformat(result["available_at"]) >= evidence.capture_completed_at
    assert db.execute("SELECT * FROM csmar.import_batch").fetchall() == before
    path = tmp_path / ".local/csmar/contract-evidence" / f"upgraded-source-audit-{result['audit_sha256']}.json"
    assert path.stat().st_mode & 0o077 == 0
    raw = copy.deepcopy(probe("TRDNEW_Dalyr", DAILY_FIELDS, daily_rows()))
    raw["capture_completed_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    bad_sha = store_probe(tmp_path, raw)
    with pytest.raises(ValueError, match="clocks"):
        storage.audit_trading_sources(db, tmp_path, evidence_sha, bad_sha, event_sha)


@pytest.mark.parametrize("fail", [False, True])
def test_cli_scoped_success_still_exits_blocked_and_is_readonly(monkeypatch, tmp_path, fail):
    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)

    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda _: nullcontext(Connection()))

    def check(*args):
        assert statements == ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"]
        if fail:
            raise ValueError("secret source response")
        return {"status": "SCOPED_SOURCE_VALIDATED", "end_to_end_acceptance": "BLOCKED"}

    monkeypatch.setattr(storage, "audit_trading_sources", check)
    result = CliRunner().invoke(app, ["csmar", "upgraded-source-check", "a" * 64, "b" * 64, "c" * 64])
    assert result.exit_code == (1 if fail else 2) and "secret" not in result.output
