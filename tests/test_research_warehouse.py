"""End-to-end synthetic receipts, Parquet replay and isolated PostgreSQL registration."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.quote_review import (
    LEGACY_POLICY,
    LEGACY_PRIORITY,
    POLICY,
    PRIORITY,
)
from ashare_decision_engine.orchestration.public_research import build_stock
from ashare_decision_engine.orchestration.quote_intake import build_review
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.storage import research_warehouse as warehouse
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.public_research import save_research
from ashare_decision_engine.storage.quote_review import save_review
from ashare_decision_engine.storage.research_index import ResearchIndex
from test_monthly_review import _build, _failed, _run
from test_public_research import DAY, RESPONSES, SYMBOL
from test_research_index import NOW
from test_research_index import pg as pg

_SCOPE = f"{SYMBOL}@{DAY}"
_US = timedelta(microseconds=1)


def _attempt(source, clock, failed=False):
    return QuoteAttempt(
        source,
        clock - timedelta(seconds=1),
        clock,
        1000,
        {} if failed else RESPONSES[source],
        "TIMEOUT" if failed else None,
    )


def _quote(layout, *, clock=NOW, legacy=False, failed=False):
    providers = LEGACY_PRIORITY if legacy else PRIORITY
    report = build_review(
        SYMBOL,
        DAY,
        clock - timedelta(seconds=2),
        clock,
        [_attempt(p, clock, failed) for p in providers],
        policy=LEGACY_POLICY if legacy else POLICY,
    )
    return save_review(layout, report)[0]


def _stock(layout):
    report = build_stock(
        SYMBOL, DAY, NOW - timedelta(seconds=2), NOW, [_attempt(p, NOW) for p in RESPONSES]
    )
    return save_research(layout, report)


def _path(root, digest, filename):
    return root / "public-research" / "v1" / f"sha256={digest}" / filename


def test_research_sync_exact_retry_and_verify_without_reports(pg):
    layout, connection, _ = pg
    old = _quote(layout, legacy=True, clock=NOW - _US)
    new = _quote(layout)
    stock = _stock(layout)
    month = save_research(layout, _build(_run(True), True))
    assert warehouse.sync(layout, new)["created"] == [new]
    results = warehouse.sync(layout)
    assert results["created"] == sorted([old, stock, month])
    assert results["unchanged"] == [new] and not results["failed"]
    versions = sorted([old, new, stock, month])
    assert warehouse.sync(layout) == {
        "created": [],
        "unchanged": versions,
        "failed": [],
        "policy_use_authorized": False,
    }
    assert connection.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM watermarks").fetchone()[0] == 0
    layout.reports.rename(layout.root / "offline")
    assert warehouse.sync(layout)["created"] == []
    verified = warehouse.verify(layout)
    assert verified["failed"] == [] and verified["policy_use_authorized"] is False
    counts = {item["receipt_sha256"]: item["row_counts"] for item in verified["verified"]}
    assert sorted(counts) == versions
    assert counts[old]["attempts"] == 3 and counts[new]["attempts"] == 4
    assert counts[month]["monthly_values"] == 4 and counts[month]["calendar"] == 58
    assert counts[stock]["attempts"] == len(RESPONSES) and "monthly_values" not in counts[stock]
    for digest, policy in ((old, LEGACY_POLICY), (new, POLICY)):
        (row,) = warehouse.read(layout, "metrics", receipt=digest, as_of=NOW, field="close_cny")[
            "rows"
        ]
        assert row["policy"] == policy and row["value"] == Decimal("10")
        assert row["receipt_sha256"] == digest and row["policy_use_authorized"] is False
    (pe,) = warehouse.read(
        layout, "metrics", kind="stock", scope=_SCOPE, as_of=NOW, field="pe_ttm"
    )["rows"]
    assert pe["value"] == Decimal("-3.000001") and pe["provider"] == "baostock_valuation"
    assert set(pe["support"]) == {"eastmoney_valuation", "baostock_valuation"}
    sample = warehouse.read(
        layout, "monthly_values", as_of=NOW, kind="month", scope="2024-02", board="main", limit=1
    )
    assert sample["matching"] == 2 and sample["truncated"] is True
    (row,) = sample["rows"]
    assert (
        row["symbol"] == "000001.SZ"
        and row["pb"] == Decimal("2.6")
        and row["pb_mrq"] == Decimal("2.5")
    )
    assert row["pb_provider"] == "tushare_basic" and row["pb_mrq_provider"] == "eastmoney_basic"
    assert sample["status"] == "COMPLETE" and sample["policy_use_authorized"] is False


def test_as_of_cutoff_latest_failure_replaces_success_without_silent_backfill(pg):
    layout = pg[0]
    before = _quote(layout, clock=NOW - _US)
    failed = _quote(layout, failed=True)
    assert not warehouse.sync(layout)["failed"]
    selection = {"kind": "quote", "scope": _SCOPE}
    with pytest.raises(ValueError, match="no available"):
        warehouse.read(layout, "metrics", as_of=NOW - 2 * _US, **selection)
    with pytest.raises(ValueError, match="not yet available"):
        warehouse.read(layout, "metrics", as_of=NOW - _US, receipt=failed)
    prior = warehouse.read(layout, "metrics", as_of=NOW - _US, **selection)
    assert prior["receipt_sha256"] == before and prior["matching"] == 6
    latest = warehouse.read(layout, "metrics", as_of=NOW, **selection)
    assert latest["receipt_sha256"] == failed and latest["status"] == "UNAVAILABLE"
    assert latest["matching"] == 0 and not latest["rows"]
    assert warehouse.read(layout, "metrics", as_of=NOW, receipt=before)["matching"] == 6
    quality = warehouse.read(layout, "quality", as_of=NOW, **selection)
    assert sum(r["issue"] == "SOURCE_ERROR" for r in quality["rows"]) == 4


def test_failed_month_preserves_evidence_with_no_trade_date(pg):
    layout = pg[0]
    calendars = [_failed(a) for a in _run()[:2]]
    digest = save_research(layout, _build(calendars))
    assert warehouse.sync(layout)["created"] == [digest]
    report = warehouse.read(layout, "monthly_values", receipt=digest, as_of=NOW)
    assert report["status"] == "UNAVAILABLE" and not report["rows"]
    audit = warehouse.read(layout, "attempts", receipt=digest, as_of=NOW)
    assert len(audit["rows"]) == 2
    assert all(r["trade_date"] is None and r["error"] == "TIMEOUT" for r in audit["rows"])


def test_same_clock_requires_explicit_pin(pg):
    layout = pg[0]
    old = _quote(layout, legacy=True)
    new = _quote(layout)
    assert len(warehouse.sync(layout)["created"]) == 2
    with pytest.raises(ValueError, match="ambiguous"):
        warehouse.read(layout, "metrics", as_of=NOW, kind="quote", scope=_SCOPE)
    assert warehouse.read(layout, "attempts", receipt=old, as_of=NOW)["matching"] == 3
    assert warehouse.read(layout, "attempts", receipt=new, as_of=NOW)["matching"] == 4


def test_registered_retry_checks_source_but_verify_uses_bronze(pg):
    layout = pg[0]
    bad = _quote(layout)
    good = _stock(layout)
    path = layout.reports / "public-quotes" / f"{bad}.json"
    raw = path.read_bytes()
    path.write_bytes(b"not a verified receipt")
    first = warehouse.sync(layout)
    assert first["failed"] == [bad] and first["created"] == [good]
    assert [entry.receipt_sha256 for entry in ResearchIndex(layout).list_entries()] == [good]
    path.write_bytes(raw)
    assert warehouse.sync(layout, bad)["created"] == [bad]
    path.write_bytes(b"changed")
    assert warehouse.sync(layout, bad)["failed"] == [bad]
    assert not warehouse.verify(layout)["failed"]
    assert warehouse.read(layout, "metrics", as_of=NOW, receipt=bad)["matching"] == 6


def test_failure_before_registration_is_not_visible_and_retry_reuses_identical_files(
    pg, monkeypatch
):
    layout = pg[0]
    digest = _quote(layout)
    path = _path(layout.silver, digest, "manifest.json")
    with monkeypatch.context() as mp:

        def fail(self, entry):
            assert path.is_file() and entry.receipt_sha256 == digest
            raise RuntimeError("PostgreSQL unavailable")

        mp.setattr(ResearchIndex, "register", fail)
        with pytest.raises(RuntimeError, match="PostgreSQL unavailable"):
            warehouse.sync(layout)
    initial = path.stat()
    assert ResearchIndex(layout).list_entries() == []
    with pytest.raises(ValueError, match="not registered"):
        warehouse.read(layout, "metrics", receipt=digest, as_of=NOW)
    assert warehouse.sync(layout)["created"] == [digest]
    assert path.stat().st_ino == initial.st_ino and path.stat().st_mtime_ns == initial.st_mtime_ns
    assert warehouse.verify(layout, digest)["failed"] == []


@pytest.mark.parametrize(
    ("layer", "name"),
    [
        ("bronze", "receipt.json"),
        ("silver", "manifest.json"),
        ("silver", "attempts.parquet"),
        ("silver", "metrics.parquet"),
        ("gold", "monthly_values.parquet"),
    ],
)
def test_corruption_never_repaired_and_all_reads_fail_closed(pg, layer, name):
    layout = pg[0]
    digest = save_research(layout, _build(_run()))
    assert warehouse.sync(layout)["created"] == [digest]
    corrupted = _path(getattr(layout, layer), digest, name)
    corrupted.write_bytes(b"damaged")
    assert warehouse.verify(layout)["failed"] == [digest]
    with pytest.raises(ValueError):
        warehouse.read(layout, "calendar", receipt=digest, as_of=NOW)
    assert warehouse.sync(layout)["failed"] == [digest]
    assert corrupted.read_bytes() == b"damaged"


def test_rehashed_parquet_cannot_rewrite_verified_values(pg):
    layout, connection, schema = pg
    digest = _quote(layout)
    assert warehouse.sync(layout)["created"] == [digest]
    metrics = _path(layout.silver, digest, "metrics.parquet")
    manifest_path = metrics.with_name("manifest.json")
    manifest = json.loads(manifest_path.read_bytes())
    table = pq.ParquetFile(metrics).read()
    i = table.schema.get_field_index("value")
    field = table.schema.field(i)
    replacement = pa.array([Decimal("123.45")] * table.num_rows, type=field.type)
    pq.write_table(table.set_column(i, field, replacement), metrics)
    manifest["files"]["metrics"].update(
        sha256=sha256_bytes(metrics.read_bytes()), size_bytes=metrics.stat().st_size
    )
    raw = canonical_json_bytes(manifest)
    manifest_path.write_bytes(raw)
    connection.execute(
        f'UPDATE "{schema}".receipt_index SET manifest_sha256=? WHERE receipt_sha256=?',
        (sha256_bytes(raw), digest),
    )
    assert warehouse.verify(layout)["failed"] == [digest]
    with pytest.raises(ValueError, match="did not replay"):
        warehouse.read(layout, "metrics", receipt=digest, as_of=NOW)


def test_inconsistent_registered_metadata_cannot_change_receipt_scope(pg):
    layout, connection, schema = pg
    digest = _quote(layout)
    assert warehouse.sync(layout)["created"] == [digest]
    connection.execute(
        f'UPDATE "{schema}".receipt_index SET scope=? WHERE receipt_sha256=?',
        ("600000.SH@2025-01-02", digest),
    )
    assert warehouse.verify(layout, digest)["failed"] == [digest]
    with pytest.raises(ValueError, match="registry"):
        warehouse.read(layout, "metrics", receipt=digest, as_of=NOW)


@pytest.mark.parametrize(
    "bad",
    [
        {"limit": 0},
        {"limit": 10001},
        {"limit": True},
        {"symbol": "bad"},
        {"field": "' OR TRUE --", "board": "other"},
    ],
)
def test_invalid_queries_are_rejected(pg, bad):
    layout = pg[0]
    digest = _quote(layout)
    assert warehouse.sync(layout)["created"] == [digest]
    with pytest.raises(ValueError):
        warehouse.read(layout, "metrics", as_of=NOW, receipt=digest, **bad)


def test_unsupported_filters_and_unsafe_discovery(pg):
    layout = pg[0]
    digest = _quote(layout)
    assert warehouse.sync(layout, digest)["created"] == [digest]
    for bad in ({"kind": "quote"}, {"scope": _SCOPE}, {"kind": "quote", "receipt": digest}):
        with pytest.raises(ValueError):
            warehouse.read(layout, "metrics", as_of=NOW, **bad)
    with pytest.raises(ValueError, match="timezone"):
        warehouse.read(layout, "metrics", receipt=digest, as_of=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="filter"):
        warehouse.read(layout, "attempts", as_of=NOW, receipt=digest, field="close_cny")
    with pytest.raises(ValueError, match="table"):
        warehouse.read(layout, "monthly_values", as_of=NOW, receipt=digest)
    assert (
        warehouse.read(layout, "metrics", as_of=NOW, receipt=digest, field="' OR TRUE --")[
            "matching"
        ]
        == 0
    )
    with pytest.raises(ValueError, match="missing"):
        warehouse.sync(layout, "e" * 64)
    with pytest.raises(ValueError):
        warehouse.sync(layout, "../bad")
    source = layout.reports / "public-quotes" / f"{digest}.json"
    path = layout.reports / "public-research" / source.name
    path.parent.mkdir()
    path.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="duplicated"):
        warehouse.sync(layout)
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(source.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe"):
        warehouse.sync(layout)
