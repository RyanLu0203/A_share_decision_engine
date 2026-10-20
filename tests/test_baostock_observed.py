"""Network-free synthetic public quotes; actual PostgreSQL/Parquet replay."""

from __future__ import annotations

import hashlib
import json
import shutil
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.normalizers.baostock_observed import (
    NORMALIZER,
    normalize_observed_bars,
)
from ashare_decision_engine.data.providers import baostock_observed as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
)
from ashare_decision_engine.storage import baostock_market as storage
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    inspect_decision_input_source,
)
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import publish_trading_calendar
from ashare_decision_engine.storage.silver import SilverWriteContext
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

START, END = date(2025, 3, 31), date(2025, 4, 1)
ROOT = Path(__file__).resolve().parents[1]


def capture():
    now = (datetime.now(UTC) - timedelta(seconds=4)).isoformat()
    rows = []
    for day, close, preclose, risk in (
        (START, "11.30", "11.32", "0"),
        (END, "11.24", "10.94", "1"),
    ):
        rows.append(
            dict(
                zip(
                    provider.DAILY_FIELDS,
                    (
                        str(day),
                        "sz.000001",
                        "11",
                        "12",
                        "10",
                        close,
                        preclose,
                        "100",
                        "1130",
                        "3",
                        "0.1",
                        "1",
                        "",
                        "",
                        "",
                        "",
                        risk,
                    ),
                    strict=True,
                )
            )
        )
    projections = [
        (
            "daily",
            "query_history_k_data_plus",
            {
                "code": "sz.000001",
                "fields": ",".join(provider.DAILY_FIELDS),
                "start_date": str(START),
                "end_date": str(END),
                "frequency": "d",
                "adjustflag": "3",
            },
            provider.DAILY_FIELDS,
            rows,
        ),
        (
            "identity",
            "query_stock_basic",
            {"code": "sz.000001"},
            provider._FIELDS["identity"],
            [
                {
                    "code": "sz.000001",
                    "code_name": "Synthetic Bank",
                    "ipoDate": "1991-04-03",
                    "outDate": "",
                    "type": "1",
                    "status": "1",
                }
            ],
        ),
        (
            "factors",
            "query_adjust_factor",
            {"code": "sz.000001", "start_date": "1991-04-03", "end_date": str(END)},
            provider._FIELDS["factors"],
            [
                {
                    "code": "sz.000001",
                    "dividOperateDate": "1991-04-03",
                    "foreAdjustFactor": "1",
                    "backAdjustFactor": "1",
                    "adjustFactor": "1",
                }
            ],
        ),
    ]
    queries = []
    for kind, method, request, fields, native in projections:
        queries.append(
            {
                "kind": kind,
                "method": method,
                "request": request,
                "capture_started_at": now,
                "capture_completed_at": now,
                "status": "CAPTURED_CANDIDATE",
                "source_fields": list(fields),
                "rows": native,
                "row_count": len(native),
                "terminal_short_page": True,
                "final_result_code": "0",
                "initial_page": {
                    "current_page": "1",
                    "per_page_count": "2000",
                    "row_count": len(native),
                    "method": method,
                    "code": "sz.000001",
                    "start_date": request.get("start_date", ""),
                    "end_date": request.get("end_date", ""),
                    "frequency": request.get("frequency", ""),
                    "adjustflag": "",
                },
            }
        )
    return {
        "format": "baostock.public-market-source-candidates.v1",
        "capture_started_at": now,
        "capture_completed_at": now,
        "sdk_version": provider.SDK_VERSION,
        "sdk_source": f"https://pypi.org/project/baostock/{provider.SDK_VERSION}/",
        "sdk_source_files": [
            {"path": name, "sha256": digest} for name, digest in provider.SDK_PINS.items()
        ],
        "sdk_per_page_count": 2000,
        "sdk_diagnostic_sha256": "c" * 64,
        "anonymous": True,
        "login_result_code": "0",
        "queries": queries,
        "canonical_published": False,
        "source_acceptance_granted": False,
        "historical_pit_authorized": False,
        "p3_complete": False,
        "execution_authorized": False,
    }


def calendar():
    observed = datetime(2025, 4, 2, tzinfo=UTC)
    return derive_open_session_links(
        tuple(
            TradingSessionRecord(
                exchange=Exchange.SZSE,
                session_date=day,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="synthetic.v1",
                pit=PITMetadata(
                    event_time=datetime.combine(day, time(), tzinfo=provider.SHANGHAI),
                    available_at=observed,
                    observed_at=observed,
                    ingested_at=observed,
                    provider="szse",
                    ingestion_run_id="fixture-calendar",
                ),
            )
            for day in (START, END)
        )
    )


def bundle():
    source = capture()
    observed = datetime.now(UTC) - timedelta(seconds=2)
    return {
        "profile": provider.PROFILE,
        "source_capture": source,
        "source_capture_sha256": hashlib.sha256(canonical_bytes(source)).hexdigest(),
        "calendar_reference": {
            "path": "dataset=trading_calendar/version=" + "a" * 64 + "/manifest.json",
            "sha256": "b" * 64,
        },
        "calendar_records": [r.model_dump(mode="json") for r in calendar()],
        "observed_at": observed.isoformat(),
        "normalized_at": (observed + timedelta(seconds=1)).isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
        "code_version": "working-tree." + "d" * 64,
        "config_sha256": "e" * 64,
    }


def prepare(tmp_path):
    (tmp_path / ".local" / "csmar" / "contract-evidence").mkdir(parents=True, mode=0o700)
    (tmp_path / "configs").mkdir()
    shutil.copy(ROOT / "configs/default.yaml", tmp_path / "configs/default.yaml")
    layout = storage._layout(tmp_path)
    records = calendar()
    published = publish_trading_calendar(
        layout=layout,
        records=records,
        quality_report=QualityReport(dataset=DatasetName.TRADING_CALENDAR, row_count=2),
        start_date=START,
        end_date=END,
        exchanges=(Exchange.SZSE,),
        context=SilverWriteContext(
            run_ids=("fixture-calendar",),
            providers=("szse",),
            request_fingerprints=("fixture-request",),
            source_schema_fingerprints=("fixture-schema",),
            code_commit="fixture.v1",
            config_hash="fixture.v1",
            created_at=datetime(2025, 4, 2, tzinfo=UTC),
        ),
    )
    ref = ManifestRef(
        path=published.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=published.manifest_sha256,
    )
    raw = canonical_bytes(capture())
    sha = hashlib.sha256(raw).hexdigest()
    _write(_folder(tmp_path), f"public-market-source-candidates-{sha}.json", raw)
    return layout, sha, ref


def test_native17_source_and_separate_actual_clocks_preserve_ex_reference_and_st_flag():
    payload = bundle()
    result = provider.observed_result(payload)
    normalized = normalize_observed_bars(result)
    assert len(result.source_columns) == 17 and len(normalized.records) == 2
    assert result.rows[1]["isST"] == "1" and result.rows[0]["peTTM"] == ""
    first, second = normalized.records
    assert first.close == Decimal("11.30") and second.pre_close == Decimal("10.94")
    assert first.volume_shares == 100 and first.amount_cny == Decimal(1130)
    assert second.pit.observed_at == result.observed_at == second.pit.available_at
    assert second.pit.ingested_at > second.pit.observed_at
    assert not second.pit.is_available_by(datetime(2025, 4, 3, tzinfo=UTC))
    assert not hasattr(second, "risk_warning_status")


@pytest.mark.parametrize(
    "mutation",
    [
        "sdk",
        "empty",
        "calendar_provider",
        "sdk_pin",
        "count",
        "terminal",
        "page_size",
        "page_code",
        "query_scope",
        "adjusted",
        "suspended",
        "duplicate",
        "extra_date",
        "missing_natural_day",
        "closed_session",
        "future_clock",
        "clock_order",
        "risk_flag",
        "volume_fraction",
        "amount_unit",
        "nan",
        "source_type",
    ],
)
def test_bad_native_scope_pages_values_and_clocks_fail_closed(mutation):
    payload = bundle()
    source = payload["source_capture"]
    query = source["queries"][0]
    if mutation == "sdk":
        source["sdk_version"] = "0.9.3"
    elif mutation == "empty":
        query["rows"] = []
        query["row_count"] = query["initial_page"]["row_count"] = 0
    elif mutation == "calendar_provider":
        payload["calendar_records"][0]["pit"]["provider"] = "fixture"
    elif mutation == "sdk_pin":
        source["sdk_source_files"][0]["sha256"] = "0" * 64
    elif mutation == "count":
        query["row_count"] = True
    elif mutation == "terminal":
        query["terminal_short_page"] = False
    elif mutation == "page_size":
        query["initial_page"]["per_page_count"] = "1"
    elif mutation == "page_code":
        query["final_result_code"] = "failed"
    elif mutation == "query_scope":
        query["request"]["code"] = "sz.000002"
    elif mutation == "adjusted":
        query["rows"][0]["adjustflag"] = "2"
    elif mutation == "suspended":
        query["rows"][0]["tradestatus"] = "0"
    elif mutation == "duplicate":
        query["rows"][1]["date"] = query["rows"][0]["date"]
    elif mutation == "extra_date":
        query["rows"][1]["date"] = "2025-04-02"
    elif mutation == "missing_natural_day":
        payload["calendar_records"].pop()
    elif mutation == "closed_session":
        payload["calendar_records"][0].update(is_open=False, open_time=None, close_time=None)
    elif mutation == "future_clock":
        payload["created_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif mutation == "clock_order":
        payload["normalized_at"] = source["capture_started_at"]
    elif mutation == "risk_flag":
        query["rows"][0]["isST"] = "UNKNOWN"
    elif mutation == "volume_fraction":
        query["rows"][0]["volume"] = "100.1"
    elif mutation == "amount_unit":
        query["rows"][0]["amount"] = "1130000"
    elif mutation == "nan":
        query["rows"][0]["close"] = "NaN"
    else:
        query["rows"][0]["volume"] = 100
    payload["source_capture_sha256"] = hashlib.sha256(canonical_bytes(source)).hexdigest()
    with pytest.raises(ValueError):
        normalize_observed_bars(provider.observed_result(payload))


def test_projection_splice_cannot_bypass_retained_source():
    result = provider.observed_result(bundle())
    rows = result.model_dump(mode="json")["rows"]
    rows[0]["close"] = "11.31"
    with pytest.raises(ValueError, match="replay"):
        normalize_observed_bars(result.model_copy(update={"rows": tuple(rows)}))


def test_postgres_independent_root_offline_replay_and_p3_single_reader(db, tmp_path):
    layout, sha, ref = prepare(tmp_path)
    legacy = db.execute("SELECT count(*) FROM csmar.import_batch").fetchone()[0]
    receipt = storage.publish_observed_bars(db, tmp_path, sha, ref)
    assert storage.publish_observed_bars(db, tmp_path, sha, ref) == receipt
    assert storage.replay_observed_bars(db, tmp_path, receipt["reference"]["sha256"]) == receipt
    assert receipt["native_quote_rows"] == receipt["canonical_bar_rows"] == 2
    assert receipt["supporting_query_counts"] == {"identity": 1, "factors": 1}
    assert receipt["normalizer"] == NORMALIZER and not receipt["source_acceptance_complete"]
    assert not receipt["operationally_registered"] and not receipt["default_watermark_changed"]
    assert not receipt["p3_complete"] and not receipt["execution_authorized"]
    assert db.execute("SELECT count(*) FROM csmar.import_batch").fetchone()[0] == legacy
    assert db.execute("SELECT to_regclass('state.watermarks')").fetchone()[0] is None
    assert not layout.state_db.exists()
    market = ManifestRef.model_validate(receipt["market_reference"])
    replayed = verify_market_dataset_replay(layout.root, market, spec=DAILY_BAR_SPEC)
    assert len(replayed.partitions) == 2 and len(replayed.normalization_attestations) == 1
    inspected = inspect_decision_input_source(
        layout=layout,
        source=DecisionSnapshotSource(DatasetName.DAILY_BAR, market),
        decision_time=datetime.now(UTC),
    )
    assert inspected.row_count == 2
    with pytest.raises(ValueError):
        inspect_decision_input_source(
            layout=layout,
            source=DecisionSnapshotSource(DatasetName.DAILY_BAR, market),
            decision_time=datetime(2025, 4, 3, tzinfo=UTC),
        )


def test_crash_after_sql_capture_recovers_first_clocks(db, tmp_path, monkeypatch):
    _, sha, ref = prepare(tmp_path)
    real = storage.publish_bronze_result
    monkeypatch.setattr(
        storage,
        "publish_bronze_result",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("synthetic crash")),
    )
    with pytest.raises(RuntimeError):
        storage.publish_observed_bars(db, tmp_path, sha, ref)
    row = db.execute("SELECT source_bytes FROM csmar.public_market_snapshot_evidence").fetchone()
    first = json.loads(bytes(row[0]))
    monkeypatch.setattr(storage, "publish_bronze_result", real)
    receipt = storage.publish_observed_bars(db, tmp_path, sha, ref)
    assert (
        receipt["observed_at"] == first["observed_at"]
        and receipt["normalized_at"] == first["normalized_at"]
    )
    assert (
        db.execute("SELECT count(*) FROM csmar.public_market_snapshot_evidence").fetchone()[0] == 1
    )


def test_rehashed_receipt_cannot_change_native_or_canonical_counts(db, tmp_path):
    from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes

    layout, sha, ref = prepare(tmp_path)
    receipt = storage.publish_observed_bars(db, tmp_path, sha, ref)
    old = json.loads((layout.root / receipt["reference"]["path"]).read_bytes())
    old["native_quote_rows"] = 3
    raw = canonical_bytes(old)
    forged = storage._reference(hashlib.sha256(raw).hexdigest())
    publish_immutable_bytes(root=layout.root, target=layout.root / forged.path, payload=raw)
    with pytest.raises(ValueError, match="receipt changed"):
        storage.replay_observed_bars(db, tmp_path, forged.sha256)


def test_old_primary_profile_still_forbids_retained_options(tmp_path):
    from ashare_decision_engine.storage.bronze import publish_bronze_result
    from ashare_decision_engine.storage.market_normalization import (
        derive_primary_market_normalization,
    )
    from ashare_decision_engine.storage.partitioned_manifest import BatchScope, PartitionKey

    layout, _, _ = prepare(tmp_path)
    result = provider.observed_result(bundle()).model_copy(update={"provider": "tushare"})
    bronze = publish_bronze_result(layout=layout, result=result)
    with pytest.raises(ValueError, match="empty provider options"):
        derive_primary_market_normalization(
            spec=DAILY_BAR_SPEC,
            normalizer_version="tushare.daily.unadjusted.primary-all-in-scope.v1",
            primary_run_id=result.request_id,
            source_runs=(bronze.source_lineage,),
            bronze_results=(load_bronze_result(layout.root, bronze.reference),),
            scope=BatchScope(
                start_date=START,
                end_date=END,
                symbols=("000001.SZ",),
                full_expected_universe=False,
                expected_universe_snapshot=None,
                affected_partitions=(
                    PartitionKey(year=2025, month=3),
                    PartitionKey(year=2025, month=4),
                ),
            ),
            expected_universe=None,
        )


@pytest.mark.parametrize("target", ["sql", "native", "bronze", "parquet", "report", "calendar"])
def test_replay_missing_or_corrupt_parent_is_not_repaired(db, tmp_path, target):
    layout, sha, ref = prepare(tmp_path)
    receipt = storage.publish_observed_bars(db, tmp_path, sha, ref)
    if target == "sql":
        db.execute("DELETE FROM csmar.public_market_snapshot_evidence")
    else:
        if target == "native":
            path = _folder(tmp_path) / f"public-market-source-candidates-{sha}.json"
        elif target == "bronze":
            path = load_bronze_result(
                layout.root, ManifestRef.model_validate(receipt["bronze_reference"])
            ).payload_path
        elif target == "report":
            path = Path(receipt["report_path"])
        elif target == "calendar":
            path = layout.silver / ref.path
        else:
            replay = verify_market_dataset_replay(
                layout.root,
                ManifestRef.model_validate(receipt["market_reference"]),
                spec=DAILY_BAR_SPEC,
            )
            part = replay.partitions[0]
            path = part.manifest_path.parent / part.manifest.files[0].path
        path.unlink()
    with pytest.raises((ValueError, OSError)):
        storage.replay_observed_bars(db, tmp_path, receipt["reference"]["sha256"])
    if target != "sql":
        assert not path.exists()


@pytest.mark.parametrize("command", ["normalize-public-bars", "replay-normalized-bars"])
def test_public_cli_masks_errors_and_does_not_request_csmar_login(
    tmp_path, monkeypatch, cli_error_colors, command
):
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda _: tmp_path)
    monkeypatch.setattr(
        "ashare_decision_engine.storage.postgres.connect", lambda root: nullcontext(object())
    )

    def failed(*args, **kwargs):
        raise RuntimeError("postgres://private:secret@host/token=hidden")

    monkeypatch.setattr(
        storage,
        "publish_observed_bars" if command == "normalize-public-bars" else "replay_observed_bars",
        failed,
    )
    args = ["csmar", command, "a" * 64]
    if command == "normalize-public-bars":
        args += ["dataset=trading_calendar/version=fixture/manifest.json", "b" * 64]
    result = CliRunner().invoke(app, [*args, "--root", str(tmp_path)])
    output = unstyle(result.output)
    assert result.exit_code == 1 and "Details withheld" in output
    assert all(
        s not in output for s in ("private", "secret", "hidden", "Traceback", "login", "token=")
    )
