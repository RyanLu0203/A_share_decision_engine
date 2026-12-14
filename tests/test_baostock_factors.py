"""Synthetic, network-free factor intervals and real SQL/Parquet boundaries."""

from __future__ import annotations

import copy
import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers.baostock_factors import (
    NORMALIZER,
    normalize_back_factors,
)
from ashare_decision_engine.data.providers import baostock_factors as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import baostock_factors as storage
from ashare_decision_engine.storage import baostock_market as bars
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    inspect_decision_input_source,
)
from ashare_decision_engine.storage.market import ADJUSTMENT_FACTOR_SPEC
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_baostock_observed import bundle as quote_fixture
from test_baostock_observed import prepare as prepare_quotes
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


@pytest.fixture(autouse=True)
def synthetic_documents(monkeypatch):
    # Small synthetic documentation only. Real publication uses the frozen
    # full-body pins; these fixtures are never live-source acceptance evidence.
    texts = {name: "Synthetic test document for " + name for name, _ in provider.DOCUMENT_PINS}
    monkeypatch.setattr(
        provider,
        "DOCUMENT_PINS",
        tuple((name, hashlib.sha256(text.encode()).hexdigest()) for name, text in texts.items()),
    )
    return texts


def add_events(capture):
    rows = capture["queries"][2]["rows"]
    rows[0].update(
        foreAdjustFactor="0.800000", backAdjustFactor="1.000000", adjustFactor="1.000000"
    )
    rows.append(
        {
            "code": "sz.000001",
            "dividOperateDate": capture["queries"][0]["rows"][-1]["date"],
            "foreAdjustFactor": "1.000000",
            "backAdjustFactor": "1.250000",
            "adjustFactor": "1.250000",
        }
    )
    capture["queries"][2]["row_count"] = capture["queries"][2]["initial_page"]["row_count"] = len(
        rows
    )
    return capture


def verification(quote, *, stamp=None):
    raw = quote["source_capture"]
    if stamp is None:
        stamp = datetime.now(UTC).isoformat()
    out = {k: copy.deepcopy(v) for k, v in raw.items() if k != "queries"}
    out.update(
        format="baostock.adjusted-price-method-candidates.v1",
        capture_started_at=stamp,
        capture_completed_at=stamp,
        queries=[],
    )
    for kind, flag, field in [
        ("back_adjusted", "1", "backAdjustFactor"),
        ("fore_adjusted", "2", "foreAdjustFactor"),
    ]:
        q = copy.deepcopy(raw["queries"][0])
        q.update(kind=kind, capture_started_at=stamp, capture_completed_at=stamp)
        q["request"]["adjustflag"] = flag
        for row in q["rows"]:
            event = max(
                (e for e in raw["queries"][2]["rows"] if e["dividOperateDate"] <= row["date"]),
                key=lambda e: e["dividOperateDate"],
            )
            row["adjustflag"] = flag
            for f in ["open", "high", "low", "close", "preclose"]:
                row[f] = str(Decimal(row[f]) * Decimal(event[field]))
        out["queries"].append(q)
    return out


def documentation(texts, *, stamp=None):
    if stamp is None:
        stamp = datetime.now(UTC).isoformat()
    docs = []
    for name, sha in provider.DOCUMENT_PINS:
        docs.append(
            {
                "name": name,
                "page_url": "https://www.baostock.com/mainContent?file=" + name,
                "request_url": "https://www.baostock.com/helpdocs/api/markdown/" + name,
                "request_method": "POST",
                "request_body": "{}",
                "observed_started_at": stamp,
                "observed_completed_at": stamp,
                "http_status": 200,
                "content_type": "text/plain;charset=UTF-8",
                "byte_size": len(texts[name].encode()),
                "sha256": sha,
                "path": "/fixture/baostock-official-method-" + sha + ".md",
            }
        )
    manifest = {
        "format": "baostock.primary-market-method-documents.v1",
        "capture_started_at": stamp,
        "capture_completed_at": stamp,
        "documents": docs,
    }
    return {"manifest": manifest, "sha256": digest(manifest), "texts": texts}


def fixture_clocks(parent):
    # Consecutive now() calls can share one clock tick. Give each synthetic
    # stage a distinct time relative to the completed parent.
    start = datetime.fromisoformat(parent["created_at"])
    return {
        "observed_at": (start + timedelta(milliseconds=1)).isoformat(),
        "normalized_at": (start + timedelta(milliseconds=2)).isoformat(),
        "created_at": (start + timedelta(milliseconds=3)).isoformat(),
    }


def payload(quote, manifest, texts):
    checked = verification(quote, stamp=quote["created_at"])
    docs = documentation(texts, stamp=quote["created_at"])
    return {
        "profile": provider.PROFILE,
        "quote_bundle": quote,
        "bar_manifest": manifest,
        "bar_reference": {
            "path": "_metadata/public-bar-normalizations/provider=baostock/normalization_sha256="
            + digest(manifest)
            + "/manifest.json",
            "sha256": digest(manifest),
        },
        "verification_capture": checked,
        "verification_sha256": digest(checked),
        "documentation": docs,
        **fixture_clocks(quote),
        "code_version": "working-tree." + "a" * 64,
        "config_sha256": "e" * 64,
    }


def pure_payload(texts):
    quote = quote_fixture()
    # The quote fixture normalizes one second in the past, leaving room for
    # the factor and indicator stages without creating future timestamps.
    quote["created_at"] = quote["normalized_at"]
    add_events(quote["source_capture"])
    quote["source_capture_sha256"] = digest(quote["source_capture"])
    _, table = bars._table(quote)
    fake = ManifestRef(path="fixture/manifest.json", sha256="f" * 64)
    input_sha = bars._input_identity(
        quote["source_capture_sha256"],
        ManifestRef.model_validate(quote["calendar_reference"]),
        quote["config_sha256"],
    )
    manifest = bars._receipt(quote, input_sha, digest(quote), fake, fake, fake, table)
    return payload(quote, manifest, texts)


def prepare(db, tmp_path, texts):
    layout, oldsha, calendar = prepare_quotes(tmp_path)
    source = json.loads(
        (_folder(tmp_path) / f"public-market-source-candidates-{oldsha}.json").read_bytes()
    )
    add_events(source)
    sha = digest(source)
    _write(
        _folder(tmp_path), f"public-market-source-candidates-{sha}.json", canonical_bytes(source)
    )
    bar = bars.publish_observed_bars(db, tmp_path, sha, calendar)
    quote = json.loads(
        (_folder(tmp_path) / f"public-market-bundle-{bar['bundle_sha256']}.json").read_bytes()
    )
    check = verification(quote)
    checksha = digest(check)
    _write(
        _folder(tmp_path), f"public-adjusted-price-method-{checksha}.json", canonical_bytes(check)
    )
    docs = documentation(texts)
    docsha = docs["sha256"]
    _write(
        _folder(tmp_path),
        f"public-market-method-documents-{docsha}.json",
        canonical_bytes(docs["manifest"]),
    )
    for body in texts.values():
        _write(
            _folder(tmp_path),
            f"baostock-official-method-{hashlib.sha256(body.encode()).hexdigest()}.md",
            body.encode(),
        )
    return layout, bar, checksha, docsha


def test_exact_native_quote_drivers_choose_event_including_its_effective_day(synthetic_documents):
    p = pure_payload(synthetic_documents)
    result = provider.factor_result(p)
    normalized = normalize_back_factors(result)
    assert tuple(result.rows) == tuple(p["quote_bundle"]["source_capture"]["queries"][0]["rows"])
    assert len(result.source_columns) == 17 and result.dataset is DatasetName.ADJUSTMENT_FACTOR
    assert [r.adjustment_factor for r in normalized.records] == [Decimal("1"), Decimal("1.25")]
    assert normalized.records[1].pit.source_record_id.endswith("/2025-04-01")
    assert all(
        r.pit.observed_at == r.pit.available_at == result.observed_at
        and r.pit.ingested_at > r.pit.observed_at
        for r in normalized.records
    )
    assert not normalized.records[0].pit.is_available_by(datetime(2025, 4, 3, tzinfo=UTC))
    assert (
        normalized.records[1]
        .pit.event_time.astimezone(provider.source_clock(p["observed_at"]).tzinfo)
        .hour
        == 16
    )
    assert not hasattr(normalized.records[0], "total_return")


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_anchor",
        "duplicate_event",
        "unordered_event",
        "future_event",
        "nan_factor",
        "negative_factor",
        "precision",
        "wrong_price",
        "wrong_nonprice",
        "missing_adjusted_row",
        "wrong_adjustment",
        "wrong_date",
        "bad_count",
        "bad_page",
        "bad_sdk",
        "missing_document",
        "changed_document",
        "wrong_document_sha",
        "document_clock",
        "parent_count",
        "parent_sha",
        "parent_clock",
        "clock_order",
        "future_clock",
        "incomplete_calendar",
    ],
)
def test_source_semantics_fail_closed(synthetic_documents, mutation):
    p = pure_payload(synthetic_documents)
    raw = p["quote_bundle"]["source_capture"]
    events = raw["queries"][2]["rows"]
    checked = p["verification_capture"]
    if mutation == "missing_anchor":
        events.pop(0)
    elif mutation == "duplicate_event":
        events.append(copy.deepcopy(events[-1]))
    elif mutation == "unordered_event":
        events.reverse()
    elif mutation == "future_event":
        events[-1]["dividOperateDate"] = "2099-01-01"
    elif mutation == "nan_factor":
        events[-1]["backAdjustFactor"] = "NaN"
    elif mutation == "negative_factor":
        events[-1]["backAdjustFactor"] = "-1.000000"
    elif mutation == "precision":
        events[-1]["backAdjustFactor"] = "1.2500001"
    elif mutation == "wrong_price":
        checked["queries"][0]["rows"][-1]["close"] = "14.0500000001"
    elif mutation == "wrong_nonprice":
        checked["queries"][0]["rows"][0]["amount"] = "1131"
    elif mutation == "missing_adjusted_row":
        checked["queries"][1]["rows"].pop()
    elif mutation == "wrong_adjustment":
        checked["queries"][1]["rows"][0]["adjustflag"] = "1"
    elif mutation == "wrong_date":
        checked["queries"][1]["rows"][0]["date"] = "2025-03-30"
    elif mutation == "bad_count":
        checked["queries"][1]["row_count"] = True
    elif mutation == "bad_page":
        checked["queries"][1]["initial_page"]["current_page"] = "2"
    elif mutation == "bad_sdk":
        checked["sdk_source_files"][0]["sha256"] = "0" * 64
    elif mutation == "missing_document":
        p["documentation"]["texts"].pop("stockKData.md")
    elif mutation == "changed_document":
        p["documentation"]["texts"]["factorInfo.md"] += "x"
    elif mutation == "wrong_document_sha":
        p["documentation"]["manifest"]["documents"][0]["sha256"] = "0" * 64
    elif mutation == "document_clock":
        p["documentation"]["manifest"]["capture_completed_at"] = raw["capture_started_at"]
    elif mutation == "parent_count":
        p["bar_manifest"]["native_quote_rows"] = 3
    elif mutation == "parent_sha":
        p["bar_manifest"]["bundle_sha256"] = "0" * 64
    elif mutation == "parent_clock":
        p["bar_manifest"]["observed_at"] = raw["capture_started_at"]
    elif mutation == "clock_order":
        p["normalized_at"] = raw["capture_started_at"]
    elif mutation == "future_clock":
        p["observed_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif mutation == "incomplete_calendar":
        p["quote_bundle"]["calendar_records"].pop()
    if mutation in [
        "missing_anchor",
        "duplicate_event",
        "unordered_event",
        "future_event",
        "nan_factor",
        "negative_factor",
        "precision",
    ]:
        raw["queries"][2]["row_count"] = raw["queries"][2]["initial_page"]["row_count"] = len(
            events
        )
        p["quote_bundle"]["source_capture_sha256"] = digest(raw)
        p["bar_manifest"]["capture_sha256"] = digest(raw)
        p["bar_manifest"]["supporting_query_counts"]["factors"] = len(events)
    p["bar_manifest"]["bundle_sha256"] = (
        digest(p["quote_bundle"]) if mutation != "parent_sha" else "0" * 64
    )
    p["bar_reference"]["sha256"] = digest(p["bar_manifest"])
    p["bar_reference"]["path"] = (
        "_metadata/public-bar-normalizations/provider=baostock/normalization_sha256="
        + p["bar_reference"]["sha256"]
        + "/manifest.json"
    )
    p["verification_sha256"] = digest(checked)
    p["documentation"]["sha256"] = digest(p["documentation"]["manifest"])
    with pytest.raises((ValueError, KeyError)):
        normalize_back_factors(provider.factor_result(p))


def test_spliced_primary_rows_cannot_omit_exact_quote_replay(synthetic_documents):
    result = provider.factor_result(pure_payload(synthetic_documents))
    rows = result.model_dump(mode="json")["rows"]
    rows[0]["close"] = "11.31"
    with pytest.raises(ValueError, match="exact source replay"):
        normalize_back_factors(result.model_copy(update={"rows": tuple(rows)}))


def test_postgres_parquet_p3_and_cli_exact_retry(db, tmp_path, synthetic_documents, monkeypatch):
    layout, bar, verified, docs = prepare(db, tmp_path, synthetic_documents)
    args = (db, tmp_path, bar["reference"]["sha256"], verified, docs)
    receipt = storage.publish_back_factors(*args)
    assert storage.publish_back_factors(*args) == receipt
    assert storage.replay_back_factors(db, tmp_path, receipt["reference"]["sha256"]) == receipt
    assert receipt["native_quote_driver_rows"] == receipt["canonical_factor_rows"] == 2
    assert (
        receipt["native_factor_event_rows"] == 2
        and receipt["native_adjusted_verification_rows"] == 4
    )
    assert receipt["exact_price_comparisons"] == 20 and receipt["normalizer"] == NORMALIZER
    assert not any(
        receipt[k]
        for k in [
            "investor_total_return_attested",
            "operationally_registered",
            "default_watermark_changed",
            "source_acceptance_complete",
            "p3_complete",
            "execution_authorized",
        ]
    )
    assert bars.replay_observed_bars(db, tmp_path, bar["reference"]["sha256"]) == bar
    replay = verify_market_dataset_replay(
        layout.root,
        ManifestRef.model_validate(receipt["market_reference"]),
        spec=ADJUSTMENT_FACTOR_SPEC,
    )
    assert len(replay.history.generations) == 1 and len(replay.partitions) == 2
    selected = inspect_decision_input_source(
        layout=layout,
        source=DecisionSnapshotSource(
            DatasetName.ADJUSTMENT_FACTOR, ManifestRef.model_validate(receipt["market_reference"])
        ),
        decision_time=datetime.now(UTC),
    )
    assert selected.row_count == 2
    with pytest.raises(ValueError):
        inspect_decision_input_source(
            layout=layout,
            source=DecisionSnapshotSource(
                DatasetName.ADJUSTMENT_FACTOR,
                ManifestRef.model_validate(receipt["market_reference"]),
            ),
            decision_time=datetime.fromisoformat(receipt["observed_at"])
            - timedelta(microseconds=1),
        )
    assert (
        not layout.state_db.exists()
        and db.execute("SELECT to_regclass('state.watermarks')").fetchone()[0] is None
    )
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(db)
    )
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    for command, rest in [
        ("normalize-public-factors", [bar["reference"]["sha256"], verified, docs]),
        ("replay-normalized-factors", [receipt["reference"]["sha256"]]),
    ]:
        result = CliRunner().invoke(app, ["csmar", command, *rest, "--root", str(tmp_path)])
        assert result.exit_code == 0 and json.loads(result.stdout) == receipt


def test_sql_first_crash_retains_first_factor_clocks(
    db, tmp_path, synthetic_documents, monkeypatch
):
    _, bar, verified, docs = prepare(db, tmp_path, synthetic_documents)
    real = storage.publish_bronze_result
    monkeypatch.setattr(
        storage,
        "publish_bronze_result",
        lambda **_: (_ for _ in ()).throw(RuntimeError("synthetic crash")),
    )
    with pytest.raises(RuntimeError):
        storage.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    source = [
        json.loads(bytes(r[0]))
        for r in db.execute(
            "SELECT source_bytes FROM csmar.public_market_snapshot_evidence"
        ).fetchall()
    ]
    first = next(p for p in source if p["profile"] == provider.PROFILE)
    monkeypatch.setattr(storage, "publish_bronze_result", real)
    receipt = storage.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    assert (
        receipt["observed_at"] == first["observed_at"]
        and receipt["normalized_at"] == first["normalized_at"]
    )
    assert (
        db.execute("SELECT count(*) FROM csmar.public_market_snapshot_evidence").fetchone()[0] == 2
    )


def test_standalone_sql_capture_survives_failed_connection_and_recovers_clocks(
    postgres_database, tmp_path, synthetic_documents, monkeypatch
):
    import psycopg

    from ashare_decision_engine.storage.postgres import connect

    dsn, root, name = postgres_database

    def fresh_connection():
        return psycopg.connect(dsn, dbname=name) if dsn else connect(root, database=name)

    with fresh_connection() as connection:
        _, bar, verified, docs = prepare(connection, tmp_path, synthetic_documents)
    factor_input = storage._input_identity(
        bar["reference"]["sha256"], verified, docs, bar["config_sha256"]
    )
    real = storage.publish_bronze_result
    try:
        monkeypatch.setattr(
            storage,
            "publish_bronze_result",
            lambda **_: (_ for _ in ()).throw(RuntimeError("synthetic crash")),
        )
        with pytest.raises(RuntimeError), fresh_connection() as connection:
            assert connection.info.transaction_status.name == "IDLE"
            storage.publish_back_factors(
                connection, tmp_path, bar["reference"]["sha256"], verified, docs
            )
        with fresh_connection() as connection:
            retained = connection.execute(
                "SELECT source_bytes FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
                (factor_input,),
            ).fetchone()
            assert retained is not None, (
                "SQL-first evidence rolled back with parent-read transaction"
            )
            first = json.loads(bytes(retained[0]))
        monkeypatch.setattr(storage, "publish_bronze_result", real)
        with fresh_connection() as connection:
            receipt = storage.publish_back_factors(
                connection, tmp_path, bar["reference"]["sha256"], verified, docs
            )
        assert receipt["observed_at"] == first["observed_at"]
        assert receipt["normalized_at"] == first["normalized_at"]
        pointer = _folder(tmp_path) / f"observed-public-factors-{factor_input}.json"
        pointer.unlink()
        with fresh_connection() as connection:
            assert (
                storage.publish_back_factors(
                    connection, tmp_path, bar["reference"]["sha256"], verified, docs
                )
                == receipt
            )
    finally:
        with fresh_connection() as connection:
            connection.execute(
                "DELETE FROM csmar.public_market_snapshot_evidence WHERE input_sha256 IN (%s,%s)",
                (bar["input_sha256"], factor_input),
            )


@pytest.mark.parametrize(
    "target",
    [
        "factor_sql",
        "bar_sql",
        "native_adjusted",
        "document",
        "quote_native",
        "calendar",
        "bronze",
        "parquet",
        "report",
    ],
)
def test_missing_evidence_is_readonly_failure_not_repaired(
    db, tmp_path, synthetic_documents, target
):
    layout, bar, verified, docs = prepare(db, tmp_path, synthetic_documents)
    receipt = storage.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    if target in ["factor_sql", "bar_sql"]:
        db.execute(
            "DELETE FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
            ((receipt if target == "factor_sql" else bar)["input_sha256"],),
        )
    else:
        if target == "native_adjusted":
            path = _folder(tmp_path) / f"public-adjusted-price-method-{verified}.json"
        elif target == "document":
            path = _folder(tmp_path) / f"baostock-official-method-{provider.DOCUMENT_PINS[0][1]}.md"
        elif target == "quote_native":
            path = (
                _folder(tmp_path) / f"public-market-source-candidates-{bar['capture_sha256']}.json"
            )
        elif target == "calendar":
            path = layout.silver / bar["calendar_reference"]["path"]
        elif target == "bronze":
            path = load_bronze_result(
                layout.root, ManifestRef.model_validate(receipt["bronze_reference"])
            ).payload_path
        elif target == "report":
            path = Path(receipt["report_path"])
        else:
            r = verify_market_dataset_replay(
                layout.root,
                ManifestRef.model_validate(receipt["market_reference"]),
                spec=ADJUSTMENT_FACTOR_SPEC,
            )
            part = r.partitions[0]
            path = part.manifest_path.parent / part.manifest.files[0].path
        path.unlink()
    with pytest.raises((ValueError, OSError)):
        storage.replay_back_factors(db, tmp_path, receipt["reference"]["sha256"])
    if target not in ["factor_sql", "bar_sql"]:
        assert not path.exists()


def test_rehashed_counts_and_authority_receipt_rejected(db, tmp_path, synthetic_documents):
    from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes

    layout, bar, verified, docs = prepare(db, tmp_path, synthetic_documents)
    receipt = storage.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    for field, value in [
        ("native_factor_event_rows", 132),
        ("investor_total_return_attested", True),
    ]:
        forged = json.loads((layout.root / receipt["reference"]["path"]).read_bytes())
        forged[field] = value
        raw = canonical_bytes(forged)
        ref = storage._reference(hashlib.sha256(raw).hexdigest())
        publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
        with pytest.raises(ValueError, match="receipt changed"):
            storage.replay_back_factors(db, tmp_path, ref.sha256)


@pytest.mark.parametrize("command", ["normalize-public-factors", "replay-normalized-factors"])
def test_cli_errors_mask_private_details(tmp_path, monkeypatch, cli_error_colors, command):
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(object())
    )

    def failed(*args, **kwargs):
        raise RuntimeError("postgres://private:secret@host/token=hidden")

    monkeypatch.setattr(
        storage,
        "publish_back_factors" if command == "normalize-public-factors" else "replay_back_factors",
        failed,
    )
    args = ["a" * 64] * (3 if command == "normalize-public-factors" else 1)
    result = CliRunner().invoke(app, ["csmar", command, *args, "--root", str(tmp_path)])
    out = unstyle(result.output)
    assert result.exit_code == 1 and "Details withheld" in out
    assert all(
        word not in out for word in ["private", "secret", "hidden", "Traceback", "token=", "login"]
    )
