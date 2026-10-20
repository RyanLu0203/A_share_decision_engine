"""Synthetic mathematics, explicit semantics and retained-source replay."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal, localcontext
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.features.adjusted_returns import (
    ADJUSTED_DAILY_RETURN_SCHEMA,
    AdjustedDailyReturnBatch,
    AdjustedDailyReturnIntegrityError,
    derive_factor_adjusted_daily_returns,
)
from ashare_decision_engine.features.provider_price_returns import (
    POLICY,
    SCHEMA,
    ProviderPriceReturnError,
    _ratio,
    derive_provider_price_returns,
)
from ashare_decision_engine.storage import baostock_factors as factors
from ashare_decision_engine.storage import provider_price_returns as storage
from ashare_decision_engine.storage.csmar_contract import _folder
from test_adjusted_returns import _bar, _catalog, _factor
from test_baostock_factors import prepare
from test_baostock_factors import synthetic_documents as synthetic_documents
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

FIRST, SECOND, THIRD = date(2025, 3, 28), date(2025, 3, 31), date(2025, 4, 1)


def inputs():
    bars = [
        _bar(FIRST, "10", provider="baostock"),
        _bar(SECOND, "9.9", pre_close="8.7", provider="baostock"),
        _bar(THIRD, "11", provider="baostock"),
    ]
    fs = [
        _factor(FIRST, "1", provider="baostock"),
        _factor(SECOND, "1.02", provider="baostock"),
        _factor(THIRD, "1.02", provider="baostock"),
    ]
    return bars, fs


def derive(bars=None, fs=None, **kwargs):
    default_bars, default_fs = inputs()
    return derive_provider_price_returns(
        _catalog(default_bars if bars is None else bars, default_fs if fs is None else fs),
        history_start_date=FIRST,
        output_start_date=kwargs.pop("output_start_date", FIRST),
        end_date=THIRD,
        **kwargs,
    )


def test_exact_ratio_anchor_weekend_and_distinct_schema():
    result = derive()
    rows = result.table.to_pylist()
    assert result.policy_version == POLICY and result.table.schema.equals(
        SCHEMA, check_metadata=True
    )
    assert not SCHEMA.equals(ADJUSTED_DAILY_RETURN_SCHEMA, check_metadata=True)
    assert not isinstance(result, AdjustedDailyReturnBatch)
    assert rows[0]["return_status"] == "NO_PREVIOUS_INPUT_BAR"
    assert all(
        rows[0][name] is None
        for name in [
            "previous_trade_date",
            "previous_close_cny",
            "previous_back_price_factor",
            "provider_adjusted_price_return",
        ]
    )
    assert rows[1]["previous_trade_date"] == FIRST and rows[1]["trade_date"] == SECOND
    assert rows[1]["previous_close_cny"] == Decimal("10")
    assert rows[1]["provider_adjusted_price_return"] == Decimal("0.009800000000")
    assert rows[2]["provider_adjusted_price_return"] == Decimal("0.111111111111")
    assert not result.investor_total_return_attested and not result.policy_use_authorized
    assert b"not_investor_total_return" in SCHEMA.metadata[b"semantics"]
    with pytest.raises(ProviderPriceReturnError, match="exact factory"):
        replace(result, policy_version=POLICY)


def test_pre_close_never_changes_the_price_feature():
    bars, fs = inputs()
    before = derive(bars, fs)
    bars[1] = _bar(SECOND, "9.9", pre_close="100", provider="baostock")
    assert derive(bars, fs).table.equals(before.table, check_metadata=True)


def test_history_can_precede_output_and_generator_scope_materialized_once():
    result = derive(output_start_date=SECOND, symbols=(s for s in ["600000.SH"]))
    assert result.table.num_rows == 2 and result.symbols == ("600000.SH",)
    assert all(r["return_status"] == "OK" for r in result.table.to_pylist())


def test_maximum_all_four_sources_and_amber_quality():
    bars, fs = inputs()
    delayed = datetime(2025, 4, 2, tzinfo=UTC)
    fs[0] = _factor(
        FIRST,
        "1",
        provider="baostock",
        pit=fs[0].pit.model_copy(
            update={
                "available_at": delayed,
                "observed_at": delayed + timedelta(minutes=1),
                "ingested_at": delayed + timedelta(minutes=2),
            }
        ),
    )
    result = derive_provider_price_returns(
        _catalog(bars, fs, qualities={DatasetName.ADJUSTMENT_FACTOR: QualityStatus.AMBER}),
        history_start_date=FIRST,
        output_start_date=SECOND,
        end_date=THIRD,
    )
    row = result.table.to_pylist()[0]
    assert (
        row["available_at"] == delayed
        and row["observed_at"] == delayed + timedelta(minutes=1)
        and row["ingested_at"] == delayed + timedelta(minutes=2)
    )
    assert result.quality_status is QualityStatus.AMBER


@pytest.mark.parametrize(
    "mode",
    [
        "missing_factor",
        "orphan_factor",
        "mixed_price",
        "mixed_factor",
        "zero_price",
        "wrong_cutoff",
    ],
)
def test_invalid_pairs_fail_complete_batch(mode):
    bars, fs = inputs()
    if mode == "missing_factor":
        fs.pop()
    elif mode == "orphan_factor":
        fs.append(_factor(date(2025, 3, 29), "1", provider="baostock"))
    elif mode == "mixed_price":
        bars[0] = _bar(FIRST, "10", provider="tushare")
    elif mode == "mixed_factor":
        fs[0] = _factor(FIRST, "1", provider="csmar")
    elif mode == "zero_price":
        bars[0] = bars[0].model_copy(update={"close": Decimal(0)})
    elif mode == "wrong_cutoff":
        from ashare_decision_engine.storage.market import (
            ADJUSTMENT_FACTOR_SPEC,
            DAILY_BAR_SPEC,
            market_records_to_arrow_table,
        )
        from test_adjusted_returns import _catalog_from_tables

        catalog = _catalog_from_tables(
            market_records_to_arrow_table(bars, spec=DAILY_BAR_SPEC),
            market_records_to_arrow_table(fs, spec=ADJUSTMENT_FACTOR_SPEC),
        )
        original = catalog.attestation

        def changed(dataset):
            att = original(dataset)
            return (
                replace(att, decision_time=att.decision_time + timedelta(seconds=1))
                if dataset is DatasetName.ADJUSTMENT_FACTOR
                else att
            )

        catalog.attestation = changed
        with pytest.raises(ValueError):
            derive_provider_price_returns(
                catalog, history_start_date=FIRST, output_start_date=FIRST, end_date=THIRD
            )
        return
    with pytest.raises(ValueError):
        derive(bars, fs)


@pytest.mark.parametrize(
    "bad", [Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity"), 1.0]
)
def test_invalid_decimal_math_rejected(bad):
    with pytest.raises(ProviderPriceReturnError):
        _ratio(bad, Decimal("1"), Decimal("1"), Decimal("1"))


def test_rounding_extreme_domain_and_caller_decimal_context():
    with localcontext() as ctx:
        ctx.prec = 4
        assert _ratio(Decimal("11"), Decimal("1.02"), Decimal("9.9"), Decimal("1.02")) == Decimal(
            "0.111111111111"
        )
        assert _ratio(Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1")) == Decimal(
            "0.000000000000"
        )
    with pytest.raises(ProviderPriceReturnError, match="decimal128"):
        _ratio(Decimal("1e20"), Decimal("1"), Decimal("1"), Decimal("1"))


@pytest.mark.parametrize(
    "close,expected",
    [
        ("1.0000000000005", "0.000000000000"),
        ("1.0000000000015", "0.000000000002"),
        ("0.9999999999995", "0.000000000000"),
        ("0.9999999999985", "-0.000000000002"),
    ],
)
def test_half_even_ties(close, expected):
    assert _ratio(Decimal(close), Decimal(1), Decimal(1), Decimal(1)) == Decimal(expected)


def test_previous_observations_stay_with_their_symbol():
    bars, fs = inputs()
    bars += [
        _bar(FIRST, "20", symbol="600001.SH", provider="baostock"),
        _bar(SECOND, "10", symbol="600001.SH", provider="baostock"),
    ]
    fs += [
        _factor(FIRST, "2", symbol="600001.SH", provider="baostock"),
        _factor(SECOND, "4", symbol="600001.SH", provider="baostock"),
    ]
    result = derive(bars, fs)
    other = [row for row in result.table.to_pylist() if row["symbol"] == "600001.SH"]
    assert other[0]["provider_adjusted_price_return"] is None
    assert other[1]["previous_close_cny"] == 20
    assert other[1]["provider_adjusted_price_return"] == 0


def test_report_bytes_ignore_caller_decimal_rounding():
    batch = derive()
    parent = {"reference": {"sha256": "a" * 64}}
    expected = storage._report(parent, parent, batch)
    with localcontext() as ctx:
        ctx.prec = 4
        ctx.rounding = ROUND_UP
        assert storage._report(parent, parent, batch) == expected


@pytest.mark.parametrize(
    "bounds",
    [(THIRD, FIRST, SECOND), (FIRST, THIRD, SECOND), (datetime(2025, 3, 28), SECOND, THIRD)],
)
def test_invalid_scopes_rejected(bounds):
    bars, fs = inputs()
    with pytest.raises(ValueError):
        derive_provider_price_returns(
            _catalog(bars, fs),
            history_start_date=bounds[0],
            output_start_date=bounds[1],
            end_date=bounds[2],
        )


def test_legacy_tushare_factory_still_rejects_new_provider():
    bars, fs = inputs()
    with pytest.raises(
        AdjustedDailyReturnIntegrityError, match="provider must be exactly 'tushare'"
    ):
        derive_factor_adjusted_daily_returns(
            _catalog(bars, fs), history_start_date=FIRST, output_start_date=SECOND, end_date=THIRD
        )


def setup_source(db, tmp_path, texts):
    layout, bar, verified, docs = prepare(db, tmp_path, texts)
    factor = factors.publish_back_factors(db, tmp_path, bar["reference"]["sha256"], verified, docs)
    return layout, bar, factor


def test_retained_source_parquet_replay_and_cli(db, tmp_path, synthetic_documents, monkeypatch):
    layout, bar, factor = setup_source(db, tmp_path, synthetic_documents)
    cutoff = datetime.now(UTC)
    args = (db, tmp_path, factor["reference"]["sha256"], cutoff)
    before = db.execute("SELECT count(*) FROM csmar.public_market_snapshot_evidence").fetchone()[0]
    receipt = storage.publish_observed_price_returns(*args)
    assert (
        receipt["row_count"] == 2
        and receipt["valid_price_change_rows"] == 1
        and receipt["null_anchor_rows"] == 1
    )
    assert (
        receipt["quality_status"] == QualityStatus.AMBER.value
        and receipt["policy_version"] == POLICY
    )
    assert not any(
        receipt[k]
        for k in [
            "investor_total_return_attested",
            "policy_use_authorized",
            "operationally_registered",
            "default_watermark_changed",
            "source_acceptance_complete",
            "p3_complete",
            "actionable",
            "execution_authorized",
        ]
    )
    assert storage.publish_observed_price_returns(*args) == receipt
    assert (
        storage.replay_observed_price_returns(db, tmp_path, receipt["reference"]["sha256"])
        == receipt
    )
    assert factors.replay_back_factors(db, tmp_path, factor["reference"]["sha256"]) == factor
    assert (
        db.execute("SELECT count(*) FROM csmar.public_market_snapshot_evidence").fetchone()[0]
        == before
    )
    assert (
        db.execute("SELECT to_regclass('state.watermarks')").fetchone()[0] is None
        and not layout.state_db.exists()
    )
    with pytest.raises(ValueError):
        storage.publish_observed_price_returns(
            db, tmp_path, factor["reference"]["sha256"], cutoff.replace(tzinfo=None)
        )
    with pytest.raises(ValueError):
        storage.publish_observed_price_returns(
            db,
            tmp_path,
            factor["reference"]["sha256"],
            datetime.fromisoformat(factor["observed_at"]) - timedelta(microseconds=1),
        )
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(db)
    )
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    for command, rest in [
        ("derive-public-price-returns", [factor["reference"]["sha256"], cutoff.isoformat()]),
        ("replay-public-price-returns", [receipt["reference"]["sha256"]]),
    ]:
        output = CliRunner().invoke(app, ["csmar", command, *rest, "--root", str(tmp_path)])
        assert output.exit_code == 0 and json.loads(output.stdout) == receipt
    assert receipt["daily_bar_normalization"] == bar["reference"]


@pytest.mark.parametrize("target", ["factor_sql", "native_document", "parquet", "report"])
def test_missing_evidence_fails_without_repair(db, tmp_path, synthetic_documents, target):
    layout, _, factor = setup_source(db, tmp_path, synthetic_documents)
    cutoff = datetime.now(UTC)
    receipt = storage.publish_observed_price_returns(
        db, tmp_path, factor["reference"]["sha256"], cutoff
    )
    if target == "factor_sql":
        db.execute(
            "DELETE FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
            (factor["input_sha256"],),
        )
    else:
        if target == "native_document":
            from ashare_decision_engine.data.providers.baostock_factors import DOCUMENT_PINS

            path = _folder(tmp_path) / f"baostock-official-method-{DOCUMENT_PINS[0][1]}.md"
        elif target == "parquet":
            path = layout.root / receipt["parquet_reference"]["path"]
        else:
            path = Path(receipt["report_path"])
        path.unlink()
    with pytest.raises((ValueError, OSError)):
        storage.replay_observed_price_returns(db, tmp_path, receipt["reference"]["sha256"])
    with pytest.raises((ValueError, OSError)):
        storage.publish_observed_price_returns(db, tmp_path, factor["reference"]["sha256"], cutoff)
    if target != "factor_sql":
        assert not path.exists()


def test_interrupted_publication_reuses_explicit_cutoff(
    db, tmp_path, synthetic_documents, monkeypatch
):
    layout, _, factor = setup_source(db, tmp_path, synthetic_documents)
    cutoff = datetime.now(UTC)
    real = storage.publish_immutable_bytes

    def interrupted(**kwargs):
        if kwargs["target"].name == "manifest.json":
            raise RuntimeError("synthetic interruption")
        return real(**kwargs)

    monkeypatch.setattr(storage, "publish_immutable_bytes", interrupted)
    with pytest.raises(RuntimeError):
        storage.publish_observed_price_returns(db, tmp_path, factor["reference"]["sha256"], cutoff)
    assert len(list((layout.root / "gold/provider-price-returns").rglob("*.parquet"))) == 1
    monkeypatch.setattr(storage, "publish_immutable_bytes", real)
    receipt = storage.publish_observed_price_returns(
        db, tmp_path, factor["reference"]["sha256"], cutoff
    )
    assert receipt["decision_time"] == cutoff.isoformat()
    assert len(list((layout.root / "gold/provider-price-returns").rglob("*.parquet"))) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("investor_total_return_attested", True),
        ("valid_price_change_rows", 2),
        ("policy_use_authorized", 0),
    ],
)
def test_rehashed_manifest_does_not_grant_semantics_or_authority(
    db, tmp_path, synthetic_documents, field, value
):
    from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

    layout, _, factor = setup_source(db, tmp_path, synthetic_documents)
    receipt = storage.publish_observed_price_returns(
        db, tmp_path, factor["reference"]["sha256"], datetime.now(UTC)
    )
    forged = json.loads((layout.root / receipt["reference"]["path"]).read_bytes())
    forged[field] = value
    raw = canonical_bytes(forged)
    ref = storage._reference(hashlib.sha256(raw).hexdigest())
    storage.publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
    with pytest.raises(ValueError, match="manifest changed"):
        storage.replay_observed_price_returns(db, tmp_path, ref.sha256)


@pytest.mark.parametrize("command", ["derive-public-price-returns", "replay-public-price-returns"])
def test_cli_failure_masks_details(tmp_path, monkeypatch, cli_error_colors, command):
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda _: nullcontext(object())
    )

    def fail(*args, **kwargs):
        raise RuntimeError("postgres://private:secret@host/token=hidden")

    monkeypatch.setattr(
        storage,
        "publish_observed_price_returns"
        if command == "derive-public-price-returns"
        else "replay_observed_price_returns",
        fail,
    )
    rest = (
        ["a" * 64, datetime.now(UTC).isoformat()]
        if command == "derive-public-price-returns"
        else ["a" * 64]
    )
    output = CliRunner().invoke(app, ["csmar", command, *rest, "--root", str(tmp_path)])
    text = unstyle(output.output)
    assert output.exit_code == 1 and "Details withheld" in text
    assert all(s not in text for s in ["private", "secret", "token=", "Traceback", "login"])
