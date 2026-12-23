"""Public replay reuse must never change clocks, entitlements, attribution or signed bytes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from ashare_decision_engine.orchestration import diagnosis_documents as docs
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.reporting import diagnosis_agent_audit as audit
from ashare_decision_engine.reporting import diagnosis_batch as batch
from ashare_decision_engine.reporting import diagnosis_center as center
from ashare_decision_engine.reporting import diagnosis_demo as demo
from ashare_decision_engine.reporting.diagnosis_evidence import publish
from ashare_decision_engine.storage import event_text
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes
from test_diagnosis_documents import package, sources
from test_public_research import layout as layout


def test_scopes_are_isolated_even_on_failure_and_mutation():
    calls = []

    def get():
        calls.append(1)
        return dict(a=[[len(calls)]])

    def access():
        return batch.projection(("row",), get)

    @batch.within_run
    def again():
        return access()

    @batch.within_run
    def outer():
        x = access()
        initial = x["a"][0][0]
        x["a"][0][0] = 0
        assert again()["a"][0][0] == initial
        raise OSError

    with pytest.raises(OSError):
        outer()
    assert batch._active.get() is None
    assert again() == dict(a=[[2]])
    assert access() == dict(a=[[3]])
    assert access() == dict(a=[[4]])


def test_requests_run_concurrently_without_sharing_mutable_state():
    barrier = Barrier(2)

    @batch.within_run
    def worker(tag):
        batch.projection(("same",), lambda: [tag])
        barrier.wait(timeout=5)
        return batch.projection(("same",), lambda: [])

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(worker, ["one", "two"])) == [["one"], ["two"]]


def test_budget_eviction_and_failed_build_do_not_change_results(monkeypatch):
    monkeypatch.setattr(batch, "MAX_BYTES", 6)

    @batch.within_run
    def read():
        def fail():
            raise ValueError("test")

        with pytest.raises(ValueError):
            batch.projection(("x",), fail)
        assert batch.projection(("x",), lambda: [1]) == [1]
        assert batch.projection(("y",), lambda: [2]) == [2]
        assert batch.projection(("x",), fail) == [1]
        assert batch.projection(("z",), lambda: [3]) == [3]
        assert batch.projection(("y",), lambda: [4]) == [4]
        assert batch.projection(("big",), lambda: ["abcdef"]) == ["abcdef"]
        assert batch.projection(("big",), lambda: [5]) == [5]
        run = batch._active.get()
        assert run.size == 6 == sum(map(len, run.entries.values()))

    read()


def test_monthly_values_must_change_with_todays_cap_or_day(layout, monkeypatch):
    stamp = "2025-03-04T00:00:00+00:00"
    c = dict(observed=stamp, market={"day": "2025-03-04"}, rows={"000099.SZ": {"cap": 10}})
    calls = []

    def load(reports, sha, day, stocks):
        calls.append((sha, day, stocks["000099.SZ"]["cap"]))
        return dict(observed=stamp, cap=stocks["000099.SZ"]["cap"])

    monkeypatch.setattr(center.diagnosis_filings, "load", load)

    @batch.within_run
    def check():
        for cap, day, sha in [(10, 4, "x"), (10, 4, "x"), (11, 4, "x"), (11, 5, "x"), (11, 5, "y")]:
            c["market"]["day"] = f"2025-03-{day:02}"
            c["rows"]["000099.SZ"]["cap"] = cap
            center._add_quarterly(layout, dict(center=c), sha)
            assert c["quarterly"]["cap"] == cap
            c["quarterly"]["cap"] = 0

    check()
    assert len(calls) == 4


def test_panel_receipts_and_provider_are_independent():
    key = "000099.SZ"

    @batch.within_run
    def read():
        first = market._verified_fields(market.BAR, "a", {key: '["10","2"]'})
        first[key][0] = "0"
        assert market._verified_fields(market.BAR, "a", {key: '["10","2"]'})[key][0] == "10"
        assert market._verified_fields(market.BAR, "b", {key: '["9","1"]'})[key][0] == "9"
        with pytest.raises(ValueError):
            market._verified_fields(market.STATUS, "a", {key: '["10","2"]'})

    read()


def test_pdf_reuse_still_checks_each_file_and_numeric_claim(layout, monkeypatch):
    layout.reports.mkdir(parents=True)
    sources(monkeypatch)
    _, quarter, news = package()
    old = event_text.pdf_pages
    calls = []

    def count(raw):
        calls.append(raw)
        return old(raw)

    monkeypatch.setattr(event_text, "pdf_pages", count)

    @batch.within_run
    def read():
        root = layout.reports
        sha = docs.collect(root, news, quarter)
        row = docs.load(root, sha, news, quarter)
        assert len(calls) == 2 and not any(item["error"] for item in row["sources"])
        quarter["points"][0]["amounts"]["revenue"] = "100"
        with pytest.raises(ValueError, match="did not replay"):
            docs.load(root, sha, news, quarter)
        assert len(calls) == 2
        item = row["sources"][0]
        (root / docs.PDF / (item["sha"] + ".pdf")).write_bytes(b"changed")
        with pytest.raises(ValueError, match="checksum"):
            docs.load(root, sha, news, quarter)

    read()


def test_event_scope_replays_only_a_bound_public_event_even_after_failure(layout, monkeypatch):
    count = []

    def replay(layout, digest, *, base):
        count.append(digest)
        return dict(item={"sha": digest}, news=[] if digest == "x" else None, facts={})

    monkeypatch.setattr(audit.opinions, "replay_evidence", replay)

    @batch.within_run
    def check():
        audit.verified_event(layout, "x")["item"].clear()
        assert audit.verified_event(layout, "x")["item"]["sha"] == "x"
        for _ in range(2):
            with pytest.raises(ValueError, match="event receipt"):
                audit.verified_event(layout, "y")

    check()
    check()
    assert count == ["x", "y", "y"] * 2


def test_pages_remain_byte_identical_and_unrecognized_shells_are_rejected(layout, monkeypatch):
    layout.reports.mkdir(parents=True)
    data = {"center": {}, "name": "中文</script>&<> {{DATA}}"}
    raw = (
        canonical_json_bytes(data)
        .decode()
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .encode()
    )
    assert raw == demo.escaped(data)
    shell = b"A{{DATA}}B"
    monkeypatch.setattr(center, "page_parts", lambda _: (shell, data))

    def matches(html):
        stamp = publish(layout.reports, center.GROUP, html, "html").stem
        return center._matches_view(layout, data, stamp)

    assert matches(b"A" + raw + b"B")
    assert not matches(b"A" + raw + raw + b"B")
    assert not matches(b"A" + raw + b"Bmalicious")
    assert not matches(b"A" + raw.replace(b"name", b"bad") + b"B")
    assert not matches(b"old" + raw + b"tail")
    monkeypatch.setattr(center, "_NO_OPINIONS", sha256_bytes(b"old{{DATA}}tail"))
    assert matches(b"old" + raw + b"tail")
    data["center"]["opinions"] = {}
    assert not matches(b"old" + demo.escaped(data) + b"tail")
    assert not matches(b"old" + raw + b"tail")
    assert center._template(b"x" + raw + raw, raw) is None


@pytest.mark.parametrize(
    "data",
    [
        {},
        {
            "b": "🌸",
            "a": 1e-15,
            "center": {"rows": {1: ["\\", "<", -0.0, True, None]}, "a": "中文"},
        },
        {7: "b", 2: "a"},
        {"center": None},
    ],
)
def test_archive_sections_preserve_exact_snapshot_profile(data):
    from ashare_decision_engine.reporting.diagnosis_evidence import archive_chunks, archive_digest

    raw = canonical_json_bytes(data)
    assert raw == b"".join(archive_chunks(data))
    assert archive_digest(data) == sha256_bytes(raw)
    with pytest.raises(ValueError):
        archive_digest({"center": {"amount": float("nan")}})


def test_continuity_verifies_original_sources_without_materialising_price_tables(
    layout, monkeypatch
):
    from test_diagnosis_panel import DAY, market_race

    monkeypatch.setattr(market, "race_quotes", market_race)
    key = market.capture(layout.reports, until=DAY)
    full = market.load_panel(layout.reports, key)

    @batch.within_run
    def compare():
        for _ in range(2):
            meta = market.panel_window(layout.reports, key)
            assert not hasattr(meta, "prices")
            assert (meta.digest, meta.days, meta.day, meta.observed, meta.clocks) == (
                full.digest,
                full.days,
                full.day,
                full.observed,
                full.clocks,
            )
        assert market.load_panel(layout.reports, key) == full
        source = next(x for x in full.clocks if x["provider"] == market.BAR)
        (layout.reports / market.OBS / (source["sha"] + ".json")).write_bytes(b"{}")
        with pytest.raises(ValueError, match="checksum"):
            market.panel_window(layout.reports, key)

    compare()
