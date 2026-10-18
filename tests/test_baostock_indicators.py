"""Network-free native-field semantics and real SQL/Parquet/P3 boundaries."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers.baostock_indicators import (
    NORMALIZER,
    normalize_daily_indicators,
)
from ashare_decision_engine.data.providers import baostock_indicators as provider
from ashare_decision_engine.data.providers.baostock_observed import SHANGHAI
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import baostock_factors as factors
from ashare_decision_engine.storage import baostock_indicators as storage
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.csmar_contract import _folder
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    inspect_decision_input_source,
)
from ashare_decision_engine.storage.market import DAILY_INDICATOR_SPEC
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_baostock_factors import digest, prepare, pure_payload, verification
from test_baostock_factors import synthetic_documents as synthetic_documents
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database


def wrap(bundle, manifest):
    return {
        "profile": provider.PROFILE,
        "factor_bundle": bundle,
        "factor_manifest": manifest,
        "factor_reference": {
            "path": "_metadata/public-factor-normalizations/provider=baostock/normalization_sha256="
            + digest(manifest)
            + "/manifest.json",
            "sha256": digest(manifest),
        },
        "observed_at": datetime.now(UTC).isoformat(),
        "normalized_at": datetime.now(UTC).isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
        "code_version": "working-tree." + "a" * 64,
        "config_sha256": "e" * 64,
    }


def sample(texts):
    p = pure_payload(texts)
    quote = p["quote_bundle"]
    for row in quote["source_capture"]["queries"][0]["rows"]:
        row.update(turn="0.123456", peTTM="-7.125", pbMRQ="0", psTTM="", pcfNcfTTM="99.123")
    quote["source_capture_sha256"] = digest(quote["source_capture"])
    p["bar_manifest"].update(
        capture_sha256=quote["source_capture_sha256"], bundle_sha256=digest(quote)
    )
    p["bar_reference"].update(
        sha256=digest(p["bar_manifest"]),
        path="_metadata/public-bar-normalizations/provider=baostock/normalization_sha256="
        + digest(p["bar_manifest"])
        + "/manifest.json",
    )
    p["verification_capture"] = verification(quote)
    p["verification_sha256"] = digest(p["verification_capture"])
    for key in ("observed_at", "normalized_at", "created_at"):
        p[key] = datetime.now(UTC).isoformat()
    _, table = factors._table(p)
    fake = ManifestRef(path="fixture/manifest.json", sha256="f" * 64)
    identity = factors._input_identity(
        p["bar_reference"]["sha256"],
        p["verification_sha256"],
        p["documentation"]["sha256"],
        p["config_sha256"],
    )
    manifest = factors._receipt(p, identity, digest(p), fake, fake, fake, table)
    return wrap(p, manifest)


def setup_parent(db, tmp_path, texts):
    layout, bar, verified, docs = prepare(db, tmp_path, texts)
    factor = factors.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    return layout, bar, factor


def test_four_direct_fields_signed_null_and_percentage_unit(synthetic_documents):
    p = sample(synthetic_documents)
    result = provider.indicator_result(p)
    rows = normalize_daily_indicators(result).records
    assert result.dataset is DatasetName.DAILY_INDICATOR and len(result.source_columns) == 17
    assert len(rows) == 2
    for row in rows:
        assert row.turnover_rate_pct == Decimal("0.123456")
        assert row.pe_ttm == Decimal("-7.125") and row.pb == 0 and row.ps_ttm is None
        assert all(getattr(row, f) is None for f in provider.UNAVAILABLE_FIELDS)
        assert row.pit.observed_at == row.pit.available_at == result.observed_at
        assert row.pit.ingested_at > row.pit.observed_at
        assert row.pit.event_time.astimezone(SHANGHAI).hour == 15
        assert not row.pit.is_available_by(datetime(2025, 4, 3, tzinfo=UTC))
        assert not hasattr(row, "pcf_ncf")
    assert result.rows[0]["pcfNcfTTM"] == "99.123"


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        1.1,
        " ",
        "NaN",
        "Infinity",
        "-Infinity",
        "1e2",
        "+1",
        "1.1234567890123",
        "1000000000000",
        "-1000000000000",
    ],
)
def test_invalid_native_numbers_rejected(value):
    with pytest.raises(ValueError):
        provider.native_number(value)


def test_null_zero_negative_and_exact_precision():
    assert provider.native_number("") is None
    assert provider.native_number("0", nonnegative=True) == 0
    assert provider.native_number("-999999999999.123456789012") == Decimal(
        "-999999999999.123456789012"
    )
    with pytest.raises(ValueError):
        provider.native_number("-0.1", nonnegative=True)
    with localcontext() as ctx:
        ctx.prec = 5
        assert provider.native_number("999999999999.123456789012") == Decimal(
            "999999999999.123456789012"
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "profile",
        "extra",
        "parent_sha",
        "parent_path",
        "parent_bundle",
        "parent_count",
        "parent_authority",
        "missing_document",
        "clock_order",
        "future_clock",
        "old_clock",
        "normalizer",
        "bad_config",
    ],
)
def test_source_closure_and_stale_clocks_fail_closed(synthetic_documents, mutation):
    p = sample(synthetic_documents)
    if mutation == "profile":
        p["profile"] += "x"
    elif mutation == "extra":
        p["fallback"] = True
    elif mutation == "parent_sha":
        p["factor_reference"]["sha256"] = "0" * 64
    elif mutation == "parent_path":
        p["factor_reference"]["path"] = "../manifest.json"
    elif mutation == "parent_bundle":
        p["factor_manifest"]["bundle_sha256"] = "0" * 64
    elif mutation == "parent_count":
        p["factor_manifest"]["native_quote_driver_rows"] = True
    elif mutation == "parent_authority":
        p["factor_manifest"]["source_acceptance_complete"] = True
    elif mutation == "missing_document":
        p["factor_bundle"]["documentation"]["texts"].pop("stockKData.md")
    elif mutation == "clock_order":
        p["normalized_at"] = "2025-01-01T00:00:00+00:00"
    elif mutation == "future_clock":
        p["created_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif mutation == "old_clock":
        p["observed_at"] = "2025-01-01T00:00:00+00:00"
    elif mutation == "normalizer":
        p["factor_manifest"]["normalizer"] += "x"
    elif mutation == "bad_config":
        p["config_sha256"] = "../../private"
    if mutation in ["parent_bundle", "parent_count", "parent_authority", "normalizer"]:
        p["factor_reference"].update(
            sha256=digest(p["factor_manifest"]),
            path="_metadata/public-factor-normalizations/provider=baostock/normalization_sha256="
            + digest(p["factor_manifest"])
            + "/manifest.json",
        )
    with pytest.raises((ValueError, KeyError)):
        provider.indicator_result(p)


def test_primary_rows_cannot_be_spliced(synthetic_documents):
    result = provider.indicator_result(sample(synthetic_documents))
    rows = result.model_dump(mode="json")["rows"]
    rows[0]["turn"] = "12.3"
    with pytest.raises(ValueError, match="exact source replay"):
        normalize_daily_indicators(result.model_copy(update={"rows": tuple(rows)}))


def test_sql_parquet_p3_and_cli_exact_retry(db, tmp_path, synthetic_documents, monkeypatch):
    layout, bar, factor = setup_parent(db, tmp_path, synthetic_documents)
    args = (db, tmp_path, factor["reference"]["sha256"])
    receipt = storage.publish_observed_indicators(*args)
    assert storage.publish_observed_indicators(*args) == receipt
    assert (
        storage.replay_observed_indicators(db, tmp_path, receipt["reference"]["sha256"]) == receipt
    )
    assert receipt["native_quote_rows"] == receipt["canonical_indicator_rows"] == 2
    assert receipt["normalizer"] == NORMALIZER
    assert receipt["field_nonnull_counts"] == {
        "turnover_rate_pct": 2,
        "pe_ttm": 0,
        "pb": 0,
        "ps_ttm": 0,
    }
    assert receipt["unavailable_fields"] == list(provider.UNAVAILABLE_FIELDS)
    assert receipt["turnover_unit"] == "percentage_points"
    assert not any(
        receipt[k]
        for k in [
            "pcf_ncf_mapped",
            "operationally_registered",
            "default_watermark_changed",
            "source_acceptance_complete",
            "p3_complete",
            "actionable",
            "execution_authorized",
        ]
    )
    assert factors.replay_back_factors(db, tmp_path, factor["reference"]["sha256"]) == factor
    replayed = verify_market_dataset_replay(
        layout.root,
        ManifestRef.model_validate(receipt["market_reference"]),
        spec=DAILY_INDICATOR_SPEC,
    )
    assert len(replayed.history.generations) == 1 and len(replayed.partitions) == 2
    source = DecisionSnapshotSource(
        DatasetName.DAILY_INDICATOR, ManifestRef.model_validate(receipt["market_reference"])
    )
    assert (
        inspect_decision_input_source(
            layout=layout, source=source, decision_time=datetime.now(UTC)
        ).row_count
        == 2
    )
    with pytest.raises(ValueError):
        inspect_decision_input_source(
            layout=layout,
            source=source,
            decision_time=datetime.fromisoformat(receipt["observed_at"])
            - timedelta(microseconds=1),
        )
    assert not layout.state_db.exists()
    assert db.execute("SELECT to_regclass('state.watermarks')").fetchone()[0] is None
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(db)
    )
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    for command, sha in [
        ("normalize-public-indicators", factor["reference"]["sha256"]),
        ("replay-normalized-indicators", receipt["reference"]["sha256"]),
    ]:
        out = CliRunner().invoke(app, ["csmar", command, sha, "--root", str(tmp_path)])
        assert out.exit_code == 0 and json.loads(out.stdout) == receipt
    assert receipt["factor_reference"] == factor["reference"] and bar["canonical_bar_rows"] == 2


def test_standalone_sql_capture_survives_failure_and_pointer_loss(
    postgres_database, tmp_path, synthetic_documents, monkeypatch
):
    import psycopg

    from ashare_decision_engine.storage.postgres import connect

    dsn, root, name = postgres_database

    def fresh():
        return psycopg.connect(dsn, dbname=name) if dsn else connect(root, database=name)

    with fresh() as con:
        _, bar, factor = setup_parent(con, tmp_path, synthetic_documents)
    identity = storage._input_identity(factor["reference"]["sha256"], factor["config_sha256"])
    real = storage.publish_bronze_result
    try:
        monkeypatch.setattr(
            storage,
            "publish_bronze_result",
            lambda **_: (_ for _ in ()).throw(RuntimeError("synthetic crash")),
        )
        with pytest.raises(RuntimeError), fresh() as con:
            storage.publish_observed_indicators(con, tmp_path, factor["reference"]["sha256"])
        with fresh() as con:
            row = con.execute(
                "SELECT source_bytes FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
                (identity,),
            ).fetchone()
            assert row is not None
            first = json.loads(bytes(row[0]))
        monkeypatch.setattr(storage, "publish_bronze_result", real)
        with fresh() as con:
            receipt = storage.publish_observed_indicators(
                con, tmp_path, factor["reference"]["sha256"]
            )
        assert (
            receipt["observed_at"] == first["observed_at"]
            and receipt["normalized_at"] == first["normalized_at"]
        )
        (_folder(tmp_path) / f"observed-public-indicators-{identity}.json").unlink()
        with fresh() as con:
            assert (
                storage.publish_observed_indicators(con, tmp_path, factor["reference"]["sha256"])
                == receipt
            )
    finally:
        with fresh() as con:
            con.execute(
                "DELETE FROM csmar.public_market_snapshot_evidence WHERE input_sha256 IN (%s,%s,%s)",
                (identity, factor["input_sha256"], bar["input_sha256"]),
            )


@pytest.mark.parametrize(
    "target", ["sql", "parent_sql", "parent_manifest", "document", "bronze", "parquet", "report"]
)
def test_missing_evidence_stops_readonly_replay(db, tmp_path, synthetic_documents, target):
    layout, _, factor = setup_parent(db, tmp_path, synthetic_documents)
    receipt = storage.publish_observed_indicators(db, tmp_path, factor["reference"]["sha256"])
    if target in ["sql", "parent_sql"]:
        db.execute(
            "DELETE FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
            ((receipt if target == "sql" else factor)["input_sha256"],),
        )
    else:
        if target == "parent_manifest":
            path = layout.root / factor["reference"]["path"]
        elif target == "document":
            from ashare_decision_engine.data.providers.baostock_factors import DOCUMENT_PINS

            path = _folder(tmp_path) / f"baostock-official-method-{DOCUMENT_PINS[0][1]}.md"
        elif target == "bronze":
            path = load_bronze_result(
                layout.root, ManifestRef.model_validate(receipt["bronze_reference"])
            ).payload_path
        elif target == "report":
            path = Path(receipt["report_path"])
        else:
            p = verify_market_dataset_replay(
                layout.root,
                ManifestRef.model_validate(receipt["market_reference"]),
                spec=DAILY_INDICATOR_SPEC,
            ).partitions[0]
            path = p.manifest_path.parent / p.manifest.files[0].path
        path.unlink()
    with pytest.raises((ValueError, OSError)):
        storage.replay_observed_indicators(db, tmp_path, receipt["reference"]["sha256"])
    if target not in ["sql", "parent_sql"]:
        assert not path.exists()


def test_rehashed_missingness_and_authority_not_trusted(db, tmp_path, synthetic_documents):
    from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes

    layout, _, factor = setup_parent(db, tmp_path, synthetic_documents)
    receipt = storage.publish_observed_indicators(db, tmp_path, factor["reference"]["sha256"])
    for key, value in [
        ("field_nonnull_counts", {"pe_ttm": 2}),
        ("unavailable_fields", []),
        ("source_acceptance_complete", True),
        ("pcf_ncf_mapped", 0),
    ]:
        forged = json.loads((layout.root / receipt["reference"]["path"]).read_bytes())
        forged[key] = value
        raw = canonical_bytes(forged)
        ref = storage._reference(hashlib.sha256(raw).hexdigest())
        publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
        with pytest.raises(ValueError, match="receipt changed"):
            storage.replay_observed_indicators(db, tmp_path, ref.sha256)


@pytest.mark.parametrize("command", ["normalize-public-indicators", "replay-normalized-indicators"])
def test_cli_failure_masks_private_details(tmp_path, monkeypatch, cli_error_colors, command):
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(object())
    )

    def fail(*args, **kwargs):
        raise RuntimeError("postgres://private:secret@host/token=hidden")

    monkeypatch.setattr(
        storage,
        "publish_observed_indicators"
        if command == "normalize-public-indicators"
        else "replay_observed_indicators",
        fail,
    )
    result = CliRunner().invoke(app, ["csmar", command, "a" * 64, "--root", str(tmp_path)])
    out = unstyle(result.output)
    assert result.exit_code == 1 and "Details withheld" in out
    assert all(
        word not in out for word in ["secret", "private", "hidden", "Traceback", "token=", "login"]
    )
