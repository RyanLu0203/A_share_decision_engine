"""The two CCDC renderings are one source. No substitution, time travel or paid services."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ashare_decision_engine.data.providers import chinabond_publication as cb
from ashare_decision_engine.data.providers import public_rates
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_rate_history as windows
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_panel import DAY, market_race
from test_public_research import layout as layout
from test_public_research import obs

DAY_KEY = DAY.isoformat()
RATES = ["0.8000", "0.7000", "1.0000", "1.1100", "1.2345", "1.4000", "1.5555", "2.0000"]


def example(url, rates=RATES):
    header = "".join(f"<th>{txt}</th>" for txt in cb.TENORS[url])
    values = "".join(f"<td><b>{r}</b></td>" for r in rates)
    return (
        f"<table><tr><td>{DAY_KEY} (%)</td>{header}</tr>"
        f"<tr><td>{cb.CURVE}</td>{values}</tr>"
        "<tr><td>Other bonds</td><td>99.9988</td></tr></table>"
    )


def pages():
    return [cb.parse(example(url), url, DAY_KEY) for url in cb.TENORS]


def test_only_the_complete_dated_government_table_is_accepted():
    assert cb.project(pages(), DAY_KEY) == {"cn_1y_pct": RATES[2], "cn_10y_pct": RATES[6]}
    html = example(cb.CN)
    for wrong in (
        html.replace(DAY_KEY, "2001-01-02"),
        html.replace("%", "bps"),
        html.replace(cb.CURVE, "AAA"),
        html.replace("1年", "11年"),
        html + html,
        html.replace("</tr>", "</tr></table><table>"),
        "",
    ):
        with pytest.raises(ValueError):
            cb.parse(wrong, cb.CN, DAY_KEY)


@pytest.mark.parametrize(
    "field, value",
    [
        ("curve", "AAA"),
        ("endpoint", cb.CN),
        ("day", "2024-02-01"),
        ("unit", "bp"),
        ("tenors", cb.TENORS[cb.CN]),
        ("rates", RATES[:-1]),
        ("rates", ["0.8100", *RATES[1:]]),
        ("rates", ["NaN"] * 8),
        ("rates", ["1.2"] * 8),
    ],
)
def test_one_missing_or_conflicting_cell_withholds_both_tenors(field, value):
    pair = pages()
    pair[1][field] = value
    with pytest.raises(ValueError):
        cb.project(pair, DAY_KEY)


def test_public_table_fallback_is_dated_replayed_and_bound_to_a_failed_request(layout, monkeypatch):
    root = layout.reports
    root.mkdir(parents=True)
    now = datetime.now(UTC)
    before = cb.release(DAY_KEY) - timedelta(microseconds=1)
    with pytest.raises(ValueError):
        windows.publication(
            DAY_KEY, pages(), started=before, observed=now, mode="RECHECKED_PUBLIC_TABLES"
        )
    proof = windows.publication(
        DAY_KEY, pages(), started=now, observed=now, mode="RECHECKED_PUBLIC_TABLES"
    )
    key = save_receipt(root, windows.GROUP, proof).stem
    assert windows.load(root, key)["publication"]["mode"] == "RECHECKED_PUBLIC_TABLES"
    monkeypatch.setattr(market, "race_quotes", failed_history)
    monkeypatch.setattr(windows, "try_publication", lambda *a: pytest.fail("should reuse"))
    successful_panel(root, key)
    for change in [
        dict(endpoint=public_rates.ENDPOINTS["chinabond"]),
        dict(error="INVALID"),
        dict(values={}),
        dict(days=[DAY_KEY, DAY_KEY]),
        dict(publication=dict(mode="VENDOR", tables=pages())),
        dict(publication=dict(mode="RECHECKED_PUBLIC_TABLES", tables=pages()[1:])),
        dict(started=before.isoformat()),
        dict(actionable=True),
    ]:
        with pytest.raises(ValueError):
            windows.load(root, save_receipt(root, windows.GROUP, proof | change).stem)


def failed_history(providers, symbol, day, **kwargs):
    if providers == ("chinabond",) and day == DAY:
        yield obs("chinabond", error="TIMEOUT")
    else:
        yield from market_race(providers, symbol, day, **kwargs)


def successful_panel(root, expected_key=None):
    panel_sha = market.capture(root, until=DAY)
    panel = market.load_panel(root, panel_sha)
    assert panel.rates["chinabond" + DAY_KEY]["cn_10y_pct"] == RATES[6]
    manifest = read_report(root, market.PANELS, panel_sha)
    (note,) = [a for a in manifest["attempts"] if "fallback" in a]
    assert note["endpoint"] == cb.CN and note["fallback"]["error"] == "TIMEOUT"
    assert note["fallback"]["endpoint"] == public_rates.ENDPOINTS["chinabond"]
    row = read_report(root, market.OBS, note["sha"])
    if expected_key:
        assert row["rateWindow"] == expected_key
    corrupt = deepcopy(row)
    del corrupt["rateWindow"]
    note["sha"] = save_receipt(root, market.OBS, corrupt).stem
    with pytest.raises(ValueError):
        market.load_panel(root, save_receipt(root, market.PANELS, manifest).stem)
    note["sha"] = save_receipt(root, market.OBS, row).stem
    del note["fallback"]
    with pytest.raises(ValueError, match="unbound"):
        market.load_panel(root, save_receipt(root, market.PANELS, manifest).stem)


def test_automatic_publication_both_pages_exact_network_scope(layout, monkeypatch):
    client = httpx.Client
    requests = []

    def handler(request):
        assert request.method == "GET" and not request.content
        url = str(request.url)
        requests.append(url)
        return httpx.Response(200, text=example(url))

    def mocked(**kw):
        assert kw == dict(timeout=6, follow_redirects=False, trust_env=False)
        return client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "Client", mocked)
    monkeypatch.setattr(market, "race_quotes", failed_history)
    assert windows.try_publication(layout.reports, DAY_KEY, lambda _: None) is None
    assert not requests
    monkeypatch.setattr(cb, "release", lambda _: datetime.now(UTC) - timedelta(minutes=1))
    successful_panel(layout.reports)
    assert sorted(requests) == sorted(cb.TENORS)


@pytest.mark.parametrize("reason", ["UNAVAILABLE", "INVALID", "MISMATCH"])
def test_failed_pair_has_no_values_and_keeps_each_page(layout, monkeypatch, reason):
    monkeypatch.setattr(cb, "release", lambda _: datetime.now(UTC) - timedelta(minutes=1))

    def partial(url, day):
        if url == cb.CN:
            return pages()[0]
        if reason == "MISMATCH":
            return cb.parse(example(cb.EN, [*RATES[:-1], "1.0000"]), cb.EN, day)
        if reason == "INVALID":
            raise ValueError("malformed")
        raise OSError("private diagnostics")

    monkeypatch.setattr(cb, "fetch", partial)
    layout.reports.mkdir(parents=True)
    notices = []
    assert windows.try_publication(layout.reports, DAY_KEY, notices.append) is None
    note = notices[-1]["source"]
    assert note["values"] == {} and note["error"] == (
        "UNAVAILABLE" if reason == "UNAVAILABLE" else "INVALID"
    )
    assert [p["endpoint"] for p in note["publication"]["tables"]] == list(cb.TENORS)
    assert len(notices) == 3 and "private diagnostics" not in str(notices)


def test_bounded_public_download(monkeypatch):
    real = httpx.Client

    def oversized(_):
        return httpx.Response(200, content=b"A" * 524289)

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(oversized))
    )
    with pytest.raises(ValueError, match="budget"):
        cb.fetch(cb.CN, DAY_KEY)
    with pytest.raises(ValueError, match="unknown"):
        cb.fetch("https://invalid.example/", DAY_KEY)
