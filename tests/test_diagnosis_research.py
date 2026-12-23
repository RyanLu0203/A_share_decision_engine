"""Synthetic, offline checks for research boards, multi-period prices and evidence clocks."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest

from ashare_decision_engine.data.providers import diagnosis_context as sources
from ashare_decision_engine.features import diagnosis_candles as charts
from ashare_decision_engine.features.diagnosis_focus import focus, monthly, priority
from ashare_decision_engine.features.diagnosis_headlines import headlines
from ashare_decision_engine.features.entry_conditions import activity
from ashare_decision_engine.orchestration import diagnosis_context as intake
from ashare_decision_engine.orchestration import diagnosis_shortlist as batches
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting.diagnosis_examples import example_charts
from ashare_decision_engine.reporting.diagnosis_research import attach, references
from test_public_research import layout as layout

SYM = "000099.SZ"
DAY = date(2025, 1, 21)
END = DAY.isoformat()
CALENDAR = [(DAY - timedelta(days=i)).isoformat() for i in reversed(range(20))]
MARKET = {"day": END, "days": CALENDAR}
ROW = {
    "symbol": SYM,
    "last20": [None] * 19 + [12.0],
    "close": 12.0,
    "suspended": False,
    "currentName": "示例公司",
}
BARS = [["2024-12-31", 8, 10, 7, 9], ["2025-01-20", 10, 12, 9, 11], [END, 11, 13, 10, 12]]
OBS = {
    "tencent_day": BARS,
    "sina_day": BARS,
    "tencent_month": [BARS[0], [END, 10, 13, 9, 12]],
    "tencent_year": [BARS[0], [END, 10, 13, 9, 12]],
}


def stock(symbol=SYM):
    return dict(
        id=symbol,
        name="示例公司",
        industry="AA",
        rank=1,
        price=10,
        status="PASS",
        selected=True,
        flags=[],
        trading="1",
        blend3=0.90,
        score=64,
        checks={"cfo": True, "accruals": True, "leverage": True},
    )


def real():
    report = dict(
        dailyC=True,
        monthlyC=True,
        veto=[],
        state="UNVERIFIED",
        gaps=["尚未完成单股多源核对"],
        value={"score": 81},
        timing={"low": 56},
        waiting=[],
    )
    return {
        "sample": False,
        "stocks": [stock()],
        "center": dict(
            rows={SYM: deepcopy(ROW)},
            market=MARKET,
            panel="a" * 64,
            reports={SYM: report},
            details={},
        ),
    }


def test_monthly_research_uses_frozen_inputs_not_daily_scores():
    data = real()
    assert math.isclose(focus(data)["monthly"][0]["points"], (90 * 35 + 64 * 30) / 65)
    original = monthly(data["stocks"])
    data["center"]["reports"][SYM].update(value={"score": 10}, veto=["halted"])
    assert monthly(data["stocks"]) == original
    assert priority(data) == [SYM]
    data["center"]["details"][SYM] = {}
    assert priority(data) == []
    assert [s["symbol"] for s in monthly([stock("000109.SZ"), stock()])] == [SYM, "000109.SZ"]
    for invalid in (
        dict(blend3=float("nan")),
        dict(score=None),
        dict(score=101),
        dict(rank=0),
        dict(trading="0"),
        dict(status="EXCLUDED"),
        dict(flags=["review"]),
        dict(industry="--"),
        dict(checks={}),
        dict(price=0),
        dict(price=True),
        dict(price=math.inf),
        dict(name=""),
        dict(selected=False),
    ):
        assert monthly([stock() | invalid]) == []
    with pytest.raises(ValueError):
        example_charts(data)


def test_priority_keeps_clear_candidates_before_waiting_names():
    data = real()
    data["stocks"] = [stock(f"00{i:04}.SZ") for i in range(13)]
    r = data["center"]["reports"][SYM]
    data["center"]["reports"] = {s["id"]: deepcopy(r) for s in data["stocks"]}
    data["center"]["reports"]["000010.SZ"]["waiting"] = ["unconfirmed"]
    data["center"]["reports"]["000012.SZ"]["veto"] = ["risk"]
    assert priority(data)[-2:] == ["000011.SZ", "000010.SZ"]


def test_activity_rounds_only_one_ulp_at_the_upper_bound():
    sample = [597733694.62, 798366057.6, 452811700.46, 697043119.06, 358454444.58]
    bars = {
        d: dict(amount_cny=v, close_cny="12")
        for d, v in zip(CALENDAR, [1e8] * 15 + sample, strict=True)
    }
    result = activity(dict(last20=[12] * 20, recentChanges=[1] * 5), dict(days=CALENDAR, bars=bars))
    assert result["participation"] == result["share"] == 100


def test_ohlc_unadjusted_exact_code_and_cutoff():
    raw = {"code": 0, "data": {"sz000099": {"day": [[END, "11", "12", "13", "10", "3"]]}}}
    assert sources.parse_bars(json.dumps(raw).encode(), "tencent_day", SYM, DAY) == [BARS[-1]]
    for rows in (
        [[END, 11, 12, 10, 10, 2]],
        [[END, 11, 12, 13, 10, 0]],
        [[END, 11, 12, 13, 10, "nan"]],
        [[END, "NaN", 12, 13, 10, 1]],
        [[END, 11, 12, 13, 10, 2]] * 2,
        [["2025-01-22", 11, 12, 13, 10, 2]],
        [[END, 1]],
        [],
    ):
        raw["data"]["sz000099"]["day"] = rows
        with pytest.raises(ValueError):
            sources.parse_bars(json.dumps(raw).encode(), "tencent_day", SYM, DAY)
    raw["data"]["sz000099"] = {"qfqday": [[END, 11, 12, 13, 10, 1]]}
    with pytest.raises(KeyError):
        sources.parse_bars(json.dumps(raw).encode(), "tencent_day", SYM, DAY)
    row = dict(day=END, open="11", close="12", high="13", low="10", volume="100")
    sina = ("var _k_sz000099=(" + json.dumps([row, row | {"day": "2025-01-22"}]) + ");").encode()
    assert sources.parse_bars(sina, "sina_day", SYM, DAY) == [BARS[-1]]
    with pytest.raises(ValueError):
        sources.parse_bars(sina, "sina_day", "000001.SZ", DAY)


@pytest.mark.parametrize("kind", ["day", "month", "year"])
def test_exact_aggregates_and_previous_period_levels(kind):
    ctx = dict(symbol=SYM, day=END, observations=OBS)
    result = charts.candles(ctx, MARKET, ROW)[kind]
    assert result["current"] and not result["skipped"]
    assert result["bars"][-1] == ([END, 11, 13, 10, 12] if kind == "day" else [END, 10, 13, 9, 12])
    assert len(result["attribution"][-1].split("+")) == 2
    levels = result["levels"]
    assert levels["anchor"] == result["bars"][-2][0]
    assert levels["s1"] == pytest.approx(2 * levels["pivot"] - result["bars"][-2][2])
    assert levels["s2"] < levels["s1"] < levels["r1"] < levels["r2"]
    assert charts.pivot_levels([*result["bars"][:-1], [END, 1, 3, 1, 2]]) == levels
    assert charts.pivot_levels([BARS[0]]) is None


def test_disagreements_cannot_be_filled_by_the_faster_source():
    obs = deepcopy(OBS)
    obs["sina_day"] = [*BARS[:-1], [END, 11, 14, 10, 12]]
    ctx = dict(symbol=SYM, day=END, observations=obs)
    res = charts.candles(ctx, MARKET, ROW)
    assert not res["day"]["current"] and res["day"]["skipped"] == [END]
    assert res["day"]["levels"] is None
    ctx["observations"] = OBS
    for changed in ({"close": 33}, {"close": None}, {"suspended": True}):
        assert all(
            charts.candles(ctx, MARKET, ROW | changed)[k]["levels"] is None for k in charts.PERIODS
        )
    with pytest.raises(ValueError):
        charts.candles(ctx | {"symbol": "000001.SZ"}, MARKET, ROW)
    with pytest.raises(ValueError):
        charts.candles(ctx | {"observations": {"tencent_day": [BARS[-1], BARS[-1]]}}, MARKET, ROW)


def test_normalize_news_no_scripts_or_late_dates():
    url = "https://finance.sina.com.cn/stock/a.shtml"
    raw = (
        '<title>示例公司(000099)公司</title><div class="datelist">2025-01-21&nbsp;14:59 <a target="_blank" href="'
        + url
        + '">示例公司发布公告</a></div>'
    ).encode("gb18030")
    sina = sources.parse_news(raw, "sina_news", SYM, "1")
    em = dict(
        title="<em>示例公司</em>发布公告",
        url="http://finance.eastmoney.com/a/202501211.html",
        date="2025-01-21 14:58:00",
        mediaName="示例",
    )
    data = "jQuery12(" + json.dumps({"code": 0, "result": {"cmsArticleWebOld": [em]}}) + ");"
    east = sources.parse_news(data.encode(), "eastmoney_news", SYM, "12")
    with pytest.raises(ValueError):
        sources.parse_news(data.encode(), "eastmoney_news", SYM, "2")
    late = sina[0] | {"time": "2025-01-21T15:01:00+08:00"}
    other = sina[0] | {"title": "完全无关的公司"}
    unsafe = sina[0] | {"url": "https://finance.sina.com.cn.fake.com/x"}
    ctx = dict(
        day=END,
        symbol=SYM,
        observations={"sina_news": [*sina, late, other, unsafe], "eastmoney_news": east},
    )
    filing = dict(
        day=END,
        title="临时股东会议",
        url="https://static.cninfo.com.cn/finalpage/2025-01-21/22.PDF",
    )
    detail = dict(symbol=SYM, trade_date=END, disclosures=[filing, filing | {"day": "2025-01-20"}])
    news = headlines(ctx, "示例公司", detail)
    assert news["later"] == news["undated"] == news["duplicates"] == news["unrelated"] == 1
    assert len(news["items"]) == 2 and news["items"][1]["kind"] == "notice"
    assert news["fingerprint"] != headlines(ctx, "示例公司", None)["fingerprint"]
    with pytest.raises(ValueError):
        headlines(ctx, "示例公司", detail | {"trade_date": "2025-01-20"})


def test_context_race_preview_failure_receipt_and_replay(layout, monkeypatch):
    data = real()
    layout.reports.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC)

    def race(*args, **kwargs):
        for name in reversed(sources.ENDPOINTS):
            fail = name.endswith("_news")
            values = {} if fail else {"observations": json.dumps(OBS[name])}
            yield QuoteAttempt(name, stamp, stamp, 2, values, "TIMEOUT" if fail else None)

    monkeypatch.setattr(intake, "race_quotes", race)
    stream = list(intake.collect_context(layout, data, SYM))
    assert stream[0]["stage"] == "PREVIEW" and stream[-1]["stage"] == "FINAL"
    assert len([e for e in stream[:-1] if e["kind"] == "day"]) == 1
    digest = stream[-1]["receipt"]
    record = intake.load_context(layout, data, SYM, digest)
    assert not record["actionable"] and len(record["attempts"]) == 6
    assert "sina_news" not in record["observations"]
    from ashare_decision_engine.reporting import diagnosis_evidence

    inspected = []
    verified = diagnosis_evidence.verified

    def track(path, key):
        if path.parent.name == intake.GROUP:
            inspected.append(key)
        return verified(path, key)

    monkeypatch.setattr(diagnosis_evidence, "verified", track)
    assert references(attach(layout, data, [digest], [])["center"]) == dict(
        contexts=[digest], sentiments=[]
    )
    assert inspected == [digest]
    assert intake.load_attached_context(layout, data, digest) == record
    assert inspected == [digest, digest]
    with pytest.raises(ValueError):
        attach(layout, data, [digest, digest], [])
    with pytest.raises(ValueError):
        attach(layout, data | {"sample": True}, [digest], [])
    data["center"]["panel"] = "b" * 64
    with pytest.raises(ValueError):
        intake.load_context(layout, data, SYM, digest)
    with pytest.raises(ValueError):
        attach(layout, data, [digest], [])
    with pytest.raises(ValueError):
        list(intake.collect_context(layout, data, "300099.SZ"))
    path = layout.reports / intake.GROUP / f"{digest}.json"
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="checksum"):
        attach(layout, data, [digest], [])


def test_jointly_missing_open_session_cannot_anchor_a_pivot_or_rebuild_the_month():
    obs = {k: [BARS[0], BARS[2]] for k in ("sina_day", "tencent_day")}
    ctx = dict(symbol=SYM, day=END, observations=obs)
    row = ROW | {"last20": [None] * 18 + [11.0, 12.0]}
    result = charts.candles(ctx, MARKET, row)
    assert result["day"]["current"]
    assert result["day"]["levels"] is None
    assert result["day"]["skipped"] == ["2025-01-20"]
    assert result["month"]["bars"] == []
    # An independently observed monthly bar remains usable, with no false corroboration.
    obs["tencent_month"] = OBS["tencent_month"]
    result = charts.candles(ctx, MARKET, row)
    assert result["month"]["attribution"][-1] == "tencent_month"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("减持", "增持"),
        ("123456", "123450"),
        ("-2.3%", "+2.3%"),
        ("12.3", "1.23"),
        ("流入", "流出"),
    ],
)
def test_opposite_directions_and_different_amounts_are_not_duplicates(left, right):
    entries = [
        dict(
            title=f"示例公司最新披露本年度股东持股情况变动为{x} 其他股东持股不变",
            time=END + "T12:12:00+08:00",
            media="新浪",
            url=f"https://finance.sina.com.cn/{i}.shtml",
        )
        for i, x in enumerate((left, right))
    ]
    ctx = dict(symbol=SYM, day=END, observations={"sina_news": entries})
    assert len(headlines(ctx, "示例公司", None)["items"]) == 2


def test_shortlist_dry_run_counts_scope_and_never_requests_public_data(layout):
    data = real()
    data["stocks"].append(stock("000107.SZ"))
    opts = dict(count=1, monthly_charts=True, network=False)
    (plan,) = batches.shortlist(layout, data, **opts)
    assert plan == dict(
        stage="PLAN", day=END, details=[SYM], charts=[SYM, "000107.SZ"], network=False
    )
    for invalid, params in (({"sample": True}, opts), (data, opts | dict(count=-1))):
        with pytest.raises(ValueError):
            list(batches.shortlist(layout, invalid, **params))


def test_shortlist_expiry_preserves_record_and_never_reuses_old_sentiment(
    layout, monkeypatch, tmp_path
):
    data = real()
    other = "000107.SZ"
    data["stocks"].append(stock(other))
    data["center"].update(through=END, research={SYM: dict(sentiment={"sha": "obsolete"})})
    updates = []

    def detail(_layout, symbol, days):
        assert symbol == SYM and days == CALENDAR
        yield dict(stage="PREVIEW")
        yield dict(stage="FINAL", detail={"sha": "new", "status": "PARTIAL"})

    def fetch(_layout, _data, symbol):
        assert symbol == other
        yield dict(stage="PREVIEW", symbol=symbol)
        yield dict(stage="FINAL", symbol=symbol, receipt="context")

    def build(_layout, **kw):
        updates.append(kw)
        return dict(day=END, ready=False, stateCounts={"PAPER": 0})

    monkeypatch.setattr(batches, "inputs", lambda x: dict(reviews=[], sentiments=["obsolete"]))
    monkeypatch.setattr(batches, "detail_events", detail)
    monkeypatch.setattr(batches, "collect_context", fetch)
    monkeypatch.setattr(batches, "compose", build)
    monkeypatch.setattr(batches, "summary", lambda x: x)
    monkeypatch.setattr(
        batches, "build_center", lambda *_: (tmp_path / "index.html", tmp_path / "bundle.json")
    )
    opts = dict(count=1, monthly_charts=True, network=True)
    monkeypatch.setattr(batches, "last_cutoff", lambda _: DAY)
    events = list(batches.shortlist(layout, data, **opts))
    assert [e["stage"] for e in events] == [
        "PLAN",
        "PREVIEW",
        "REVIEW",
        "PREVIEW",
        "CONTEXT",
        "FINAL",
    ]
    assert updates[-1] == dict(reviews=["new"], sentiments=[], contexts=["context"])
    assert events[-1]["actionable"] is False
    monkeypatch.setattr(batches, "last_cutoff", lambda _: DAY + timedelta(days=1))
    assert [e["stage"] for e in batches.shortlist(layout, data, **opts)] == [
        "PLAN",
        "EXPIRED",
        "FINAL",
    ]
    assert updates[-1] == dict(reviews=[], sentiments=["obsolete"])
