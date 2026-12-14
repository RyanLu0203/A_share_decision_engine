"""Bounded providers and isolated historical studies. No live request or archive required."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import types
from datetime import date
from pathlib import Path
from time import monotonic

import pytest

from ashare_decision_engine.data.providers import diagnosis_display as display
from ashare_decision_engine.reporting import diagnosis_history as hist
from ashare_decision_engine.reporting.diagnosis_evidence import save_receipt
from test_monthly_valuation import _page
from test_monthly_valuation import exchange as exchange

DAY = "2025-02-28"


def _record(code="600001.SH", **updates):
    return {
        "SECUCODE": code,
        "SECURITY_NAME_ABBR": "示例甲",
        "TRADE_DATE": DAY + " 00:00:00",
        "CLOSE_PRICE": 12.34,
        "CHANGE_RATE": -0.05,
        **updates,
    }


def test_display_projection_and_pagination(exchange):
    req, replies = exchange
    replies.extend(
        [_page(3, _record("000002.SZ"), _record("200001.SZ")), _page(3, _record(CHANGE_RATE=None))]
    )
    result = display.observe("eastmoney_close", DAY)
    assert len(req) == 2 and len(result) == 2
    assert result["000002.SZ"] == {"name": "示例甲", "close": "12.34", "change": "-0.05"}
    assert "change" not in result["600001.SH"]
    assert all(r.url.params["columns"] == ",".join(display.COLUMNS) for r in req)


@pytest.mark.parametrize(
    "bad",
    [
        _record(TRADE_DATE="2025-03-01 00:00:00"),
        _record(CLOSE_PRICE="-1"),
        _record(SECURITY_NAME_ABBR="\n"),
        _record(CLOSE_PRICE="NaN"),
        _record(PRIVATE_FIELD="omit"),
    ],
)
def test_display_rejects_bad_responses(exchange, bad):
    exchange[1].append(_page(1, bad))
    with pytest.raises(ValueError):
        display.observe("eastmoney_close", DAY)


def test_baostock_session_validates_scope_and_closes(monkeypatch):
    calls = []
    table = types.SimpleNamespace(
        columns=("code", "tradeStatus", "code_name"),
        rows=[{"code": "sh.600001", "tradeStatus": "0", "code_name": "示例乙"}],
    )
    module = types.SimpleNamespace(
        login=lambda: types.SimpleNamespace(error_code="0"),
        query_all_stock=lambda day: types.SimpleNamespace(day=day),
        logout=lambda: calls.append("closed"),
    )
    monkeypatch.setitem(sys.modules, "baostock", module)
    monkeypatch.setattr(display, "source_table", lambda cursor: table)
    assert display.observe("baostock_names", DAY) == {
        "600001.SH": {"trading": "0", "name": "示例乙"}
    }
    table.rows *= 2
    with pytest.raises(ValueError, match="duplicate"):
        display.observe("baostock_names", DAY)
    assert calls == ["closed"] * 2


def _script(name, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    return importlib.import_module(name)


def test_timeout_and_partial_receipt(tmp_path, monkeypatch):
    tape = _script("diagnosis_tape", monkeypatch)
    result = tape.collect("baostock_names", DAY, set(), monotonic() - 1)
    assert result["error"] == "DEADLINE" and result["rows"] == {}
    market = {
        "kind": "month",
        "trade_date": DAY,
        "trading_days": [DAY],
        "decision_time": DAY + "T08:00:00Z",
        "main_board": ["600001.SH"],
        "policy_use_authorized": False,
        "month": "2025-02",
    }
    ref = save_receipt(tmp_path, "public-research", market).stem

    def invoke(command, **kwargs):
        if "baostock_names" in command:
            raise tape.subprocess.TimeoutExpired(command, 1)
        return types.SimpleNamespace(
            stdout=b'{"600001.SH":{"name":"abc"},"600002.SH":{"name":"def"}}'
        )

    monkeypatch.setattr(tape.subprocess, "run", invoke)
    receipt = json.loads(tape.capture(tmp_path, ref).read_bytes())
    attempts = {a["provider"]: a for a in receipt["attempts"]}
    assert attempts["baostock_names"]["error"] == "DEADLINE"
    assert attempts["eastmoney_close"]["rows"] == {"600001.SH": {"name": "abc"}}


def test_budget_overlay_does_not_scale_down_a_half_position(monkeypatch):
    cap = _script("diagnosis_caps", monkeypatch)
    rows = [
        {
            "signal_day": f"2024-01-{i:02d}",
            "day": f"2024-01-{i + 1:02d}",
            "budget": target,
            "level": "1",
            "index_mean": "",
            "volatility": "",
            "weak": "False",
            "turbulent": "False",
        }
        for i, target in enumerate((0.25, 0.50, 0.75, 1), 2)
    ]
    for limit, expected in [(0.75, [0.25, 0.5, 0.75, 0.75]), (0.9, [0.25, 0.5, 0.75, 0.9])]:
        signals = cap.overlay(rows, limit)
        assert [v.budget(cap.ANCHOR) for v in signals.values()] == expected
    with pytest.raises(ValueError, match="clock"):
        cap.overlay([*rows, rows[0]], 0.9)
    with pytest.raises(ValueError, match="budget"):
        cap.overlay([{**rows[0], "budget": 0.65}], 0.75)
    assert date(2024, 1, 2) in signals


def test_historical_clocks_and_file_integrity(tmp_path, monkeypatch):
    raw = "mode,rule\nprimary,R6\n".encode("utf-8-sig")
    path = tmp_path / "daily.csv"
    path.write_bytes(raw)
    meta = {"files": {"daily.csv": hashlib.sha256(raw).hexdigest()}, "formation": "2014-04-30"}
    assert next(iter(hist.csv_rows(tmp_path, meta, "daily.csv")))["rule"] == "R6"
    path.write_bytes(raw + b"extra")
    with pytest.raises(ValueError, match="checksum"):
        list(hist.csv_rows(tmp_path, meta, "daily.csv"))
    row = {
        **dict.fromkeys(hist._FIELDS, ""),
        "mode": "primary",
        "signal_day": "2014-04-30",
        "rate_day": "2014-04-29",
        "margin_day": "2014-04-29",
        "review": "2014-04-30",
    }
    monkeypatch.setattr(hist, "csv_rows", lambda *args: [row])
    assert hist._context(tmp_path, meta, ["2014-05-05"])[0]["pe"] is None
    row["margin_day"] = "2014-04-30"
    with pytest.raises(ValueError, match="future information"):
        hist._context(tmp_path, meta, ["2014-05-05"])
    row["signal_day"] = "2014-05-01"
    with pytest.raises(ValueError, match="signal days"):
        hist._context(tmp_path, meta, ["2014-05-05"])


def test_capped_history_needs_every_cost_slot_and_exact_target_path(tmp_path):
    archive = {
        "version": hist.CAP_VERSION,
        "flow_sha256": "1" * 64,
        "as_of": hist.AS_OF,
        "execution_authorized": False,
        "policy_use_authorized": False,
        "verified_account_days": 2413 * 12,
        "caps": {"5": 0.75, "8": 0.9},
    }
    original = [
        {"rule": rule, "slots": n, "cost": cost, "budgets": [100] * 2413}
        for rule in hist.RULES
        for n in hist.CAPS
        for cost in (1, 2)
    ]
    runs = [
        {
            **r,
            "budgets": [int(100 * hist.CAPS[r["slots"]])] * 2413,
            "weights": [5500] * 2413,
            "nav": [100000] * 2413,
            "max_drawdown": 0,
            "final_nav": 100000,
        }
        for r in original
    ]

    def check(rows):
        digest = save_receipt(tmp_path, "diagnosis-caps", {**archive, "runs": rows}).stem
        return hist._capped(tmp_path, digest, "1" * 64, original)

    assert len(check(runs)) == 12
    with pytest.raises(ValueError, match="incomplete"):
        check(runs[:-1])
    runs[0]["budgets"][0] = 50
    with pytest.raises(ValueError, match="outside cap"):
        check(runs)


def test_frozen_series_exposes_only_aggregate_marks():
    rows = [
        {
            "nav": 90000,
            "cash": 5000,
            "claims": 4000,
            "budget": 0.75,
            "holdings": {"raw": "not exported"},
        },
        {"nav": 101000, "cash": 50500, "claims": 0, "budget": 0.5, "holdings": {}},
    ]
    run = {
        **dict.fromkeys(
            (
                "rule",
                "slots",
                "cost",
                "annualized_return",
                "sharpe",
                "annualized_one_way_turnover",
                "average_cash_weight",
                "peak_day",
                "trough_day",
                "recovery_day",
                "underwater_sessions",
                "yearly_returns",
                "total_fees",
                "total_slip",
                "average_names",
            )
        ),
        "max_drawdown": -0.1,
        "final_nav": 101000,
        "account": {"held_warnings": ["not exported"]},
    }
    result = hist.summarize(run, rows)
    assert result["nav"] == [90000, 101000] and result["weights"] == [9000, 5000]
    assert result["budgets"] == [75, 50] and result["account"] == {}
    assert "holdings" not in result
    with pytest.raises(ValueError, match="metrics"):
        hist.summarize({**run, "max_drawdown": -0.09}, rows)


def test_replay_events_require_the_next_session(tmp_path, monkeypatch):
    event = {
        "rule": "F2",
        "slots": "8",
        "cut_day": "2014-04-28",
        "signal_day": "2014-04-30",
        "day": "2014-05-05",
        "end_day": "2014-05-30",
        "lead_sessions": "2",
        "recut_10": "False",
        "execution_excess_r6": "0.01",
        "weight_close": "0.75",
        "r6_weight_close": "0.5",
    }
    sessions = [{"signal_day": "2014-04-30"}, {"signal_day": "2014-05-05"}]
    monkeypatch.setattr(hist, "csv_rows", lambda *args: [event])
    result = hist._events(tmp_path, {}, sessions)
    assert result[0]["lead"] == 2 and not result[0]["recut"]
    event["day"] = "2014-05-06"
    with pytest.raises(ValueError, match="clock"):
        hist._events(tmp_path, {}, sessions)
