"""Offline projection, bounded preview, evidence binding and calendar tests."""

from __future__ import annotations

import calendar
import json
from datetime import UTC, datetime, timedelta

import pytest

from ashare_decision_engine.data.providers import diagnosis_panel as vendor
from ashare_decision_engine.data.providers import public_activity as activity
from ashare_decision_engine.orchestration import diagnosis_detail as detail
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_observed_valuation import DAY, SYM, SYMBOLS
from test_public_research import RESPONSES, SYMBOL, obs
from test_public_research import layout as layout


def market_race(providers, symbol, day, **kwargs):
    for source in providers:
        if source in market.CALENDAR_ENDPOINTS:
            n = calendar.monthrange(day.year, day.month)[1]
            values = {
                (day + timedelta(days=i)).isoformat(): str(
                    int((day + timedelta(days=i)).weekday() < 5)
                )
                for i in range(n)
            }
        elif source == vendor.STATUS:
            values = {s: json.dumps([f"样本{i}", "1"]) for i, s in enumerate(SYMBOLS)}
        elif source in (vendor.BAR, vendor.LATEST):
            values = {
                s: json.dumps(
                    ["10", "0"]
                    + (["-3", "1", "12345", f"样本{i}"] if source == vendor.LATEST else [])
                )
                for i, s in enumerate(SYMBOLS)
            }
        else:
            values = RESPONSES[source]
        yield obs(source, values)


def detail_race(days, *, invalid=False, unavailable=False):
    def fake(providers, symbol, day, **kwargs):
        assert (
            len(providers) == 13 and day.isoformat() == days[-1] and kwargs["timeout_seconds"] == 15
        )
        for p in sorted(providers, key=lambda p: p != "tencent"):
            if unavailable:
                yield obs(p, error="TIMEOUT")
                continue
            name = detail._source(symbol) if p.startswith("margin_") else p
            values = (
                RESPONSES["szse_margin"] | {"financing_repaid_cny": "0"}
                if name == "sse_margin"
                else RESPONSES[name]
            )
            if name in ("baostock", "eastmoney_flow"):
                subset = days[-20:] if name == "baostock" else days[-5:]
                history = dict.fromkeys(subset, values)
                if invalid:
                    history["1999-12-31"] = values
                values = values | {"_daily": json.dumps(history)}
            if invalid and p == "margin_prior":
                values = {"bad": "1"}
            yield obs(p, values)

    return fake


def _days():
    return sorted(
        (DAY - timedelta(days=i)).isoformat()
        for i in range(31)
        if (DAY - timedelta(days=i)).weekday() < 5
    )[-20:]


def test_cutoff_and_exact_window():
    assert market.last_cutoff(datetime(2025, 4, 30, 7, 29, tzinfo=UTC)) == DAY - timedelta(days=1)
    assert market.last_cutoff(datetime(2025, 4, 30, 7, 30, tzinfo=UTC)) == DAY
    with pytest.raises(ValueError):
        market.last_cutoff(datetime(2025, 4, 30))
    with pytest.raises(ValueError):
        market._calendar(DAY, {})


def test_market_replay_cached_bars_partial_inputs_and_tampering(layout, monkeypatch):
    monkeypatch.setattr(market, "race_quotes", market_race)
    notices = []
    ref = market.capture(layout.reports, until=DAY, emit=notices.append)
    panel = market.load_panel(layout.reports, ref)
    assert notices[0]["stage"] == "STARTED" and notices[-1]["stage"] == "FINAL"
    assert panel.day == str(DAY) and len(panel.days) == 61
    assert panel.prices[panel.day][SYM] == ["10", "0", "-3", "1", "12345", "样本0"]
    assert "us_treasury" + panel.days[-2] in panel.rates
    assert "us_treasury" + panel.day not in panel.rates
    following = []

    def partial(providers, *a, **kw):
        if providers == ("chinabond",):
            yield obs("chinabond", error="TIMEOUT")
        else:
            yield from market_race(providers, *a, **kw)

    monkeypatch.setattr(market, "race_quotes", partial)
    new = market.capture(
        layout.reports, until=DAY + timedelta(days=1), previous=ref, emit=following.append
    )
    assert sum(n["stage"] == "CACHED" for n in following) == 59
    rebuilt = market.load_panel(layout.reports, new)
    assert len(rebuilt.rates) == 1 and len(following[-1]["errors"]) == 2
    failed = [n for n in following if n["stage"] == "FAILED"]
    assert len(failed) == 2 and all(
        n["error"] == "TIMEOUT" and not n["provisional"] for n in failed
    )
    assert all(not n["error"] for n in following if n["stage"] == "PREVIEW")
    meta = read_report(layout.reports, market.PANELS, ref)
    for corrupt in (
        {"days": panel.days[1:]},
        {"started": meta["observed"]},
        {"attempts": meta["attempts"][:-1]},
    ):
        bad = save_receipt(layout.reports, market.PANELS, meta | corrupt)
        with pytest.raises(ValueError):
            market.load_panel(layout.reports, bad.stem)
    (layout.reports / market.OBS / (panel.clocks[0]["sha"] + ".json")).write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        market.load_panel(layout.reports, ref)


def test_disagreeing_calendars_stop_before_quotes_but_retain_receipt(layout, monkeypatch):
    def conflict(providers, *a, **kw):
        assert set(providers) == set(market.CALENDAR_ENDPOINTS)
        first, second = market_race(providers, *a, **kw)
        first.values[DAY.isoformat()] = "0"
        yield first
        yield second

    monkeypatch.setattr(market, "race_quotes", conflict)
    sha = market.capture(layout.reports, until=DAY)
    assert len(read_report(layout.reports, market.PANELS, sha)["attempts"]) == 2
    with pytest.raises(ValueError, match="two matching"):
        market.load_panel(layout.reports, sha)


def test_adapter_exact_dates_unique_prices_and_main_board_projection(monkeypatch):
    row = dict(
        SECUCODE=SYM,
        TRADE_DATE=f"{DAY} 00:00:00",
        SECURITY_NAME_ABBR="样本",
        PE_TTM=None,
        PB_MRQ=1.3,
        TOTAL_MARKET_CAP=10000,
        CLOSE_PRICE=12,
        CHANGE_RATE=2,
    )

    def page(*args, **kwargs):
        return 1, [row]

    monkeypatch.setattr(vendor.monthly_valuation, "valuation_page", page)
    assert json.loads(vendor.fetch(vendor.LATEST, "", DAY)[SYM]) == [
        "12",
        "2",
        None,
        "1.3",
        "10000",
        "样本",
    ]
    for fields in (
        {"CLOSE_PRICE": -1},
        {"CHANGE_RATE": -100},
        {"TRADE_DATE": "2025-04-29 00:00:00"},
        {"PB_MRQ": "NaN"},
    ):
        monkeypatch.setattr(
            vendor.monthly_valuation,
            "valuation_page",
            lambda *a, fields=fields, **kw: (1, [row | fields]),
        )
        with pytest.raises(ValueError):
            vendor.fetch(vendor.LATEST, "", DAY)
    monkeypatch.setattr(
        vendor.monthly_valuation, "valuation_page", lambda *a, **kw: (2, [row, row])
    )
    with pytest.raises(ValueError):
        vendor.fetch(vendor.LATEST, "", DAY)
    with pytest.raises(ValueError):
        market._decode(vendor.BAR, {SYM: '["-1","20"]'})


def test_flow_native_window_preserves_missing(monkeypatch):
    days = tuple(_days()[-5:])
    monkeypatch.setattr(activity, "_flow_rows", lambda sym: {d: ["-11"] * 5 for d in days[1:]})
    result = activity.flow_window(SYM, days)
    assert set(result) == set(days[1:]) and float(result[days[-1]]["main_net_cny"]) == -11
    with pytest.raises(ValueError):
        activity.flow_window(SYM, days[::-1])
    with pytest.raises(ValueError):
        activity.flow_window(SYM, days[:1])


def test_first_valid_preview_and_final_replay(layout, monkeypatch):
    days = _days()
    monkeypatch.setattr(detail, "race_quotes", detail_race(days))
    stream = detail.detail_events(layout, SYMBOL, days)
    assert next(stream)["stage"] == "STARTED"
    preview = next(stream)
    assert preview["provider"] == "tencent" and preview["provisional"]
    *_, finish = stream
    r = finish["detail"]
    assert r["status"] == "COMPLETE" and r["fields"]["close_cny"]["provider"] == "baostock"
    assert len(r["bars"]) == 20 and len(r["flow"]) == 5 and len(r["margin"]) == 2
    assert r == detail.load_detail(layout, r["sha"], days=days, symbol=SYMBOL)
    data = read_report(layout.reports, detail.EXTRA, r["sha"])
    data["bars"][days[-1]]["close_cny"] = "15"
    bad = save_receipt(layout.reports, detail.EXTRA, data)
    with pytest.raises(ValueError):
        detail.load_detail(layout, bad.stem, days=days, symbol=SYMBOL)
    with pytest.raises(ValueError):
        detail.load_detail(layout, r["sha"], days=days, symbol=SYM)
    with pytest.raises(ValueError):
        list(detail.detail_events(layout, SYMBOL, days[:-1]))


@pytest.mark.parametrize("unavailable", [True, False])
def test_faulty_windows_and_partial_outage_are_auditable(layout, monkeypatch, unavailable):
    days = _days()
    monkeypatch.setattr(
        detail, "race_quotes", detail_race(days, invalid=True, unavailable=unavailable)
    )
    result = list(detail.detail_events(layout, SYM, days))[-1]["detail"]
    assert not result["bars"] and not result["flow"] and len(result["attempts"]) == 11
    assert result["margin"][days[-5]]["error"] == ("TIMEOUT" if unavailable else "INVALID_VALUES")
    assert result["status"] == ("UNAVAILABLE" if unavailable else "PARTIAL")
    assert detail.load_detail(layout, result["sha"], days=days, symbol=SYM) == result
