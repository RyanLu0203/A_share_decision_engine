"""Calendar, issuer continuity, seasonal statements and financing. Entirely synthetic."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ashare_decision_engine.data.providers import annual_statements as feed
from ashare_decision_engine.data.providers import financing_history as margin
from ashare_decision_engine.data.providers import quarterly_statements as provider
from ashare_decision_engine.features import quarterly as q
from ashare_decision_engine.features.fiscal import anchor
from ashare_decision_engine.orchestration import diagnosis_filings as filings
from ashare_decision_engine.orchestration import diagnosis_funding as funding
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_public_research import layout as layout
from test_public_research import obs

DAY = date(2025, 11, 6)
SYM = "600001.SH"
STOCKS = {SYM: dict(cap=1750)}
DAYS = ["2025-10-30", "2025-10-31", "2025-11-03", "2025-11-04", "2025-11-05", "2025-11-06"]
PERIOD = "2025-09-30"


def cell(kind, end):
    notice = str(end + timedelta(days=15))
    checking = kind.startswith("check_")
    n = {PERIOD: 6, "2024-09-30": 5, "2024-12-31": 7}.get(str(end), 3)
    numbers = dict(
        revenue=100 * n,
        profit=5 * n,
        cfo=2 * n,
        assets=600,
        liabilities=150,
        equity=350,
        total_equity=450,
    )
    return dict(
        issuer="515",
        type=None if checking else "通用",
        period=str(end),
        notice=notice,
        update=None if checking else notice,
        **{k: str(numbers[k]) for k in provider._FIELDS[kind]},
    )


def book(day=DAY):
    return {(k, str(d)): {SYM: cell(k, d)} for k, d in q.schedule(day).values()}


def statement_race(jobs, symbol, day, **kwargs):
    assert len(jobs) <= 5
    for job in reversed(jobs):
        kind, period = q.schedule(day)[job]
        yield obs(job, {SYM: feed._dump(cell(kind, period))})


def funding_race(jobs, symbol, day, **kwargs):
    assert len(jobs) == 5 and day.isoformat() > max(jobs)
    for job in reversed(jobs):
        yield obs(
            job, {SYM: feed._dump(dict(day=job, balance=50, buy=8, repaid=10, net=-2, net5=-10))}
        )


@pytest.mark.parametrize(
    "day,ends",
    [
        ("2025-01-02", ["2024-12-31", "2024-09-30"]),
        ("2025-04-30", ["2025-03-31", "2024-12-31", "2024-09-30"]),
        ("2025-05-01", ["2025-03-31"]),
        ("2025-08-01", ["2025-06-30", "2025-03-31"]),
        ("2025-09-30", ["2025-06-30"]),
        ("2025-10-31", ["2025-09-30", "2025-06-30"]),
        ("2025-11-01", ["2025-09-30"]),
    ],
)
def test_completed_quarters_and_fiscal_policy(day, ends):
    d = date.fromisoformat(day)
    assert list(map(str, q.periods(d))) == ends
    assert anchor(d).year == 2024
    if d.month <= 4:
        assert anchor(d, before_filing_deadline=True).year == 2023
    else:
        with pytest.raises(ValueError):
            anchor(d, before_filing_deadline=True)


def test_exact_ttm_and_annual_without_double_count():
    point = q.snapshot(DAY, book(), STOCKS)
    row = point["rows"][SYM]
    assert point["complete"] == 1 and point["weight"] == 0
    assert row["period"] == PERIOD and row["ttm"] == dict(revenue="800", profit="40", cfo="16")
    assert row["yoy"]["profit"] == 20 and row["pe"] == 43.75 and row["pb"] == 5
    assert row["points"][0]["matches"] == ["profit", "cfo"]
    early = date(2025, 1, 15)
    assert q.snapshot(early, book(early), STOCKS)["rows"][SYM]["period"] == "2024-09-30"
    later = date(2025, 2, 15)
    fy = q.snapshot(later, book(later), STOCKS)["rows"][SYM]
    assert len(fy["points"]) == 2 and fy["ttm"]["profit"] == "35"


def test_conflicting_dates_identities_and_denominators_never_filled():
    data = book()
    data["check_profit", PERIOD][SYM]["profit"] = "200"
    result = q.snapshot(DAY, data, STOCKS)["rows"][SYM]
    assert result["pe"] is None and "profit:CONFLICT" in result["points"][0]["issues"]
    data = book()
    data["cash", PERIOD][SYM]["update"] = str(DAY)
    result = q.snapshot(DAY, data, STOCKS)["rows"][SYM]
    assert not result["complete"] and "cash:DATE" in result["points"][0]["issues"]
    data = book()
    data["cash", PERIOD][SYM]["issuer"] = "516"
    result = q.snapshot(DAY, data, STOCKS)["rows"][SYM]
    assert "IDENTITY" in result["points"][0]["issues"] and result["pe"] is None
    data = book()
    data["balance", PERIOD][SYM]["assets"] = "610"
    assert q.snapshot(DAY, data, STOCKS)["rows"][SYM]["pb"] is None
    data = book()
    data["balance", PERIOD][SYM]["equity"] = "-1"
    for table in ("check_profit", "income"):
        data[table, PERIOD][SYM]["profit"] = "-222"
    result = q.snapshot(DAY, data, STOCKS)["rows"][SYM]
    assert result["pb"] is result["pe"] is None and "NONPOSITIVE_EQUITY" in result["issues"]
    assert "NONPOSITIVE_PROFIT" in result["issues"]


def test_offline_filing_collection_reuse_and_hash_validation(layout, monkeypatch):
    layout.reports.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(filings, "race_quotes", statement_race)
    notices = []
    sha = filings.collect(layout.reports, DAY, emit=notices.append)
    assert (
        len(notices) == 14 and notices[0]["stage"] == "PREVIEW" and notices[-1]["stage"] == "FINAL"
    )
    assert filings.load(layout.reports, sha, DAY, STOCKS)["complete"] == 1
    with pytest.raises(ValueError):
        filings.load(layout.reports, sha, DAY + timedelta(days=1), STOCKS)
    next_day = DAY + timedelta(days=1)
    events = []
    second = filings.collect(layout.reports, next_day, previous=sha, emit=events.append)
    assert sum(e["stage"] == "PREVIEW" for e in events) == 5
    assert filings.load(layout.reports, second, next_day, STOCKS)["weight"] == 0
    altered = read_report(layout.reports, filings.GROUP, second)
    altered["sources"][0]["count"] = 999
    bad = save_receipt(layout.reports, filings.GROUP, altered)
    with pytest.raises(ValueError):
        filings.load(layout.reports, bad.stem, next_day, STOCKS)


def test_lagged_margin_scope_precision_and_conflicts(layout, monkeypatch):
    layout.reports.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(funding, "race_quotes", funding_race)
    events = []
    sha = funding.collect(layout.reports, DAYS, emit=events.append)
    assert events[0]["day"] == DAYS[-2] and events[-1]["stage"] == "FINAL"
    detail = {
        SYM: dict(margin={DAYS[-2]: dict(error=None, values={"financing_balance_cny": "50"})})
    }
    got = funding.load(layout.reports, sha, DAYS, STOCKS, detail)
    assert got["weight"] == 0 and got["days"] == DAYS[:-1]
    assert got["rows"][SYM]["net5"] == -10 and got["rows"][SYM]["status"] == "COMPARED"
    endpoint = detail[SYM]["margin"][DAYS[-2]]["values"]
    endpoint["financing_balance_cny"] = "51"
    conflict = funding.load(layout.reports, sha, DAYS, STOCKS, detail)
    assert conflict["rows"][SYM]["net5"] is None and conflict["rows"][SYM]["status"] == "CONFLICT"
    rows = [dict(net=-2, net5=-10, balance=50, buy=8, repaid=10) for _ in range(5)]
    assert funding.reconcile("000099.SZ", DAYS[:-1], rows, detail[SYM])["status"] == "COMPARED"
    endpoint["financing_balance_cny"] = "1000050"
    assert funding.reconcile("000099.SZ", DAYS[:-1], rows, detail[SYM])["status"] == "CONFLICT"
    rows[-1]["net5"] = 999
    assert funding.reconcile(SYM, DAYS[:-1], rows, None)["conflicts"] == ["WINDOW"]
    rows[0] = None
    assert funding.reconcile(SYM, DAYS[:-1], rows, None)["status"] == "PARTIAL"
    with pytest.raises(ValueError):
        funding.load(layout.reports, sha, DAYS[::-1], STOCKS, {})
    with pytest.raises(ValueError):
        margin.parse(
            DAY, {SYM: feed._dump(dict(day=str(DAY), balance=11, buy=3, repaid=1, net=1, net5=15))}
        )


def test_vendor_adapters_validate_raw_schema_and_period(monkeypatch):
    stamp = "2025-10-20 00:00:00"
    row = dict(
        SECUCODE=SYM,
        SECURITY_CODE=SYM[:6],
        SECURITY_TYPE_CODE="058001001",
        REPORT_DATE=PERIOD + " 00:00:00",
        NOTICE_DATE=stamp,
        ORG_CODE="515",
        ORG_TYPE="通用",
        UPDATE_DATE=stamp,
        CURRENCY="CNY",
        REPORT_TYPE="三季报",
        PARENT_NETPROFIT=30,
        OPERATE_INCOME=600,
    )
    monkeypatch.setattr(feed, "_page", lambda *a, **k: (1, [row]))
    end = date.fromisoformat(PERIOD)
    data = provider.fetch("income", end)
    assert provider.parse("income", end, data)[SYM]["profit"] == "30"
    row["CURRENCY"] = "USD"
    with pytest.raises(ValueError):
        provider.fetch("income", end)
    with pytest.raises(ValueError):
        provider.parse("income", DAY, data)
    record = dict(
        zip(
            margin.COLUMNS,
            [DAYS[-2] + " 00:00:00", "上交所主板", SYM[:6], SYM, 42, 11, 9, 2, 10],
            strict=True,
        )
    )
    monkeypatch.setattr(feed, "_page_rows", lambda *a, **k: (1, [record]))
    assert (
        margin.parse(date.fromisoformat(DAYS[-2]), margin.fetch(DAYS[-2], "", DAY))[SYM]["net"] == 2
    )
    with pytest.raises(ValueError):
        margin.fetch(DAYS[-1], "", DAY)
    record["SCODE"] = "000099"
    with pytest.raises(ValueError):
        margin.fetch(DAYS[-2], "", DAY)
