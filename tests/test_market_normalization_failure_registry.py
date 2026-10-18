from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC
from ashare_decision_engine.storage.market_normalization_failure import (
    PublishedMarketNormalizationFailure,
    publish_market_normalization_failure,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    ManifestRef,
    PartitionKey,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistryConflictError,
    DatasetRegistryError,
    MarketNormalizationFailureRegistrationResult,
    ProviderRunStart,
    complete_provider_run,
    fail_provider_run,
    register_market_normalization_failure,
    start_provider_run,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
CREATED_AT = OBSERVED_AT + timedelta(minutes=30)
ENDED_AT = CREATED_AT + timedelta(minutes=10)
CODE_COMMIT = "commit-fixture"
CONFIG_HASH = "config-fixture"

DAILY_ROW: dict[str, object] = {
    "ts_code": "600000.SH",
    "trade_date": "20260901",
    "open": "10.10",
    "high": "10.80",
    "low": "9.90",
    "close": "10.50",
    "pre_close": "10.00",
    "vol": "525152.77",
    "amount": "546159.0",
}


@dataclass(frozen=True, slots=True)
class FailureFixture:
    layout: LakeLayout
    published: PublishedMarketNormalizationFailure
    primary: LoadedBronzeResult
    supporting: LoadedBronzeResult | None


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    state = connect_legacy_state_database(tmp_path / "state/registry.sqlite3")
    initialize_state_database(state)
    try:
        yield state
    finally:
        state.close()


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _provider_result(
    *,
    run_id: str,
    valid: bool,
    provider: str = "tushare",
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=("600000.SH",),
        options={},
    )
    row = dict(DAILY_ROW)
    if not valid:
        row["ts_code"] = "not-a-symbol"
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=tuple(DAILY_ROW),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=(row,),
        request_id=run_id,
        source_schema_version="tushare.daily.unadjusted.source.v1",
    )


def _publish_bronze(
    layout: LakeLayout,
    *,
    run_id: str,
    valid: bool,
) -> LoadedBronzeResult:
    published = publish_bronze_result(
        layout=layout,
        result=_provider_result(run_id=run_id, valid=valid),
    )
    return load_bronze_result(layout.root, published.reference)


def _start_run(
    connection: sqlite3.Connection,
    bronze: LoadedBronzeResult,
    *,
    started_at: datetime = OBSERVED_AT - timedelta(minutes=10),
) -> None:
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=bronze.manifest.run_id,
            provider=bronze.manifest.provider,
            dataset=bronze.manifest.dataset,
            request_hash=bronze.manifest.request_fingerprint,
            started_at=started_at,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            expected_rows=1,
        ),
    )


def _build_fixture(
    tmp_path: Path,
    connection: sqlite3.Connection,
    *,
    with_supporting: bool = True,
) -> FailureFixture:
    layout = _layout(tmp_path)
    primary = _publish_bronze(layout, run_id="run-primary", valid=False)
    _start_run(connection, primary)

    supporting: LoadedBronzeResult | None = None
    source_runs = [primary.source_lineage]
    if with_supporting:
        supporting = _publish_bronze(layout, run_id="run-supporting", valid=True)
        _start_run(connection, supporting)
        assert complete_provider_run(
            connection,
            run_id=supporting.manifest.run_id,
            ended_at=OBSERVED_AT + timedelta(minutes=15),
            received_rows=supporting.manifest.row_count,
            accepted_rows=0,
            rejected_rows=supporting.manifest.row_count,
            source_schema_fingerprint=supporting.manifest.source_schema_fingerprint,
            warning_count=2,
        )
        source_runs.append(supporting.source_lineage)

    published = publish_market_normalization_failure(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        created_at=CREATED_AT,
        primary_run_id=primary.manifest.run_id,
        source_runs=tuple(sorted(source_runs, key=lambda item: item.sort_key)),
        parent_dataset_version="1" * 64,
        scope=BatchScope(
            start_date=TRADE_DATE,
            end_date=TRADE_DATE,
            affected_partitions=(PartitionKey(year=2026, month=9),),
            expected_universe_snapshot=None,
            symbols=("600000.SH",),
            full_expected_universe=False,
        ),
        code_commit=CODE_COMMIT,
        config_hash=CONFIG_HASH,
    )
    return FailureFixture(
        layout=layout,
        published=published,
        primary=primary,
        supporting=supporting,
    )


def _register(
    connection: sqlite3.Connection,
    fixture: FailureFixture,
    *,
    published: PublishedMarketNormalizationFailure | None = None,
    ended_at: datetime = ENDED_AT,
) -> MarketNormalizationFailureRegistrationResult:
    return register_market_normalization_failure(
        connection,
        fixture.published if published is None else published,
        layout=fixture.layout,
        spec=DAILY_BAR_SPEC,
        ended_at=ended_at,
    )


def _state_snapshot(connection: sqlite3.Connection) -> dict[str, tuple[tuple[object, ...], ...]]:
    return {
        table: tuple(
            tuple(row)
            for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
        )
        for table in (
            "provider_runs",
            "normalization_failures",
            "dataset_versions",
            "watermarks",
        )
    }


def _assert_rejected_without_state_change(
    connection: sqlite3.Connection,
    fixture: FailureFixture,
    *,
    published: PublishedMarketNormalizationFailure | None = None,
    ended_at: datetime = ENDED_AT,
) -> None:
    before = _state_snapshot(connection)
    with pytest.raises((DatasetRegistryError, DatasetRegistryConflictError)):
        _register(connection, fixture, published=published, ended_at=ended_at)
    assert _state_snapshot(connection) == before
    assert not connection.in_transaction


def test_register_failure_is_atomic_exact_and_idempotent(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    assert fixture.supporting is not None
    support_before = tuple(
        connection.execute("SELECT * FROM provider_runs WHERE run_id = 'run-supporting'").fetchone()
    )

    first = _register(connection, fixture)

    assert first == MarketNormalizationFailureRegistrationResult(
        run_id="run-primary",
        failure_sha256=fixture.published.reference.sha256,
        created_registration=True,
        run_already_failed=False,
    )
    primary = connection.execute(
        "SELECT * FROM provider_runs WHERE run_id = 'run-primary'"
    ).fetchone()
    assert primary is not None
    assert (
        primary["status"],
        primary["ended_at"],
        primary["received_rows"],
        primary["accepted_rows"],
        primary["rejected_rows"],
        primary["schema_fingerprint"],
        primary["warning_count"],
        primary["error_category"],
    ) == (
        "FAILED",
        "2026-09-01T09:10:00.000000Z",
        1,
        0,
        1,
        None,
        0,
        "normalization_failed",
    )
    failure = connection.execute(
        "SELECT * FROM normalization_failures WHERE run_id = 'run-primary'"
    ).fetchone()
    assert failure is not None
    assert tuple(failure) == (
        "run-primary",
        PurePosixPath("silver", fixture.published.reference.path).as_posix(),
        fixture.published.reference.sha256,
        fixture.published.artifact.normalizer_version,
        fixture.published.artifact.failure.kind,
    )
    assert (
        tuple(
            connection.execute(
                "SELECT * FROM provider_runs WHERE run_id = 'run-supporting'"
            ).fetchone()
        )
        == support_before
    )
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0

    after_first = _state_snapshot(connection)
    second = _register(connection, fixture)
    assert second == replace(
        first,
        created_registration=False,
        run_already_failed=True,
    )
    assert _state_snapshot(connection) == after_first


def test_register_failure_without_supporting_source_does_not_advance_dataset_state(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection, with_supporting=False)

    result = _register(connection, fixture)

    assert result == MarketNormalizationFailureRegistrationResult(
        run_id="run-primary",
        failure_sha256=fixture.published.reference.sha256,
        created_registration=True,
        run_already_failed=False,
    )
    assert connection.execute("SELECT COUNT(*) FROM normalization_failures").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("sql", "parameters"),
    (
        ("UPDATE provider_runs SET provider = ? WHERE run_id = 'run-primary'", ("other",)),
        (
            "UPDATE provider_runs SET dataset = ? WHERE run_id = 'run-primary'",
            (DatasetName.DAILY_INDICATOR.value,),
        ),
        (
            "UPDATE provider_runs SET request_hash = ? WHERE run_id = 'run-primary'",
            ("0" * 64,),
        ),
        (
            "UPDATE provider_runs SET code_commit = ? WHERE run_id = 'run-primary'",
            ("other-commit",),
        ),
        (
            "UPDATE provider_runs SET config_hash = ? WHERE run_id = 'run-primary'",
            ("other-config",),
        ),
        (
            "UPDATE provider_runs SET started_at = ? WHERE run_id = 'run-primary'",
            ("2026-09-01T08:31:00.000000Z",),
        ),
        (
            "UPDATE provider_runs SET received_rows = ?, accepted_rows = ?, "
            "rejected_rows = ? WHERE run_id = 'run-primary'",
            (1, 0, 1),
        ),
        (
            "UPDATE provider_runs SET schema_fingerprint = ? WHERE run_id = 'run-primary'",
            ("0" * 64,),
        ),
        (
            "UPDATE provider_runs SET warning_count = ? WHERE run_id = 'run-primary'",
            (1,),
        ),
    ),
)
def test_primary_run_metadata_count_time_and_schema_attacks_are_zero_change(
    tmp_path: Path,
    connection: sqlite3.Connection,
    sql: str,
    parameters: tuple[object, ...],
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    connection.execute(sql, parameters)
    _assert_rejected_without_state_change(connection, fixture)


@pytest.mark.parametrize(
    ("sql", "parameters"),
    (
        (
            "UPDATE provider_runs SET provider = ? WHERE run_id = 'run-supporting'",
            ("other",),
        ),
        (
            "UPDATE provider_runs SET dataset = ? WHERE run_id = 'run-supporting'",
            (DatasetName.DAILY_INDICATOR.value,),
        ),
        (
            "UPDATE provider_runs SET request_hash = ? WHERE run_id = 'run-supporting'",
            ("0" * 64,),
        ),
        (
            "UPDATE provider_runs SET code_commit = ? WHERE run_id = 'run-supporting'",
            ("other-commit",),
        ),
        (
            "UPDATE provider_runs SET config_hash = ? WHERE run_id = 'run-supporting'",
            ("other-config",),
        ),
        (
            "UPDATE provider_runs SET schema_fingerprint = ? WHERE run_id = 'run-supporting'",
            ("0" * 64,),
        ),
        (
            "UPDATE provider_runs SET started_at = ? WHERE run_id = 'run-supporting'",
            ("2026-09-01T08:31:00.000000Z",),
        ),
        (
            "UPDATE provider_runs SET ended_at = ? WHERE run_id = 'run-supporting'",
            ("2026-09-01T08:29:00.000000Z",),
        ),
        (
            "UPDATE provider_runs SET ended_at = ? WHERE run_id = 'run-supporting'",
            ("2026-09-01T09:01:00.000000Z",),
        ),
        (
            "UPDATE provider_runs SET received_rows = ?, accepted_rows = ?, "
            "rejected_rows = ? WHERE run_id = 'run-supporting'",
            (2, 1, 1),
        ),
        (
            "UPDATE provider_runs SET status = ? WHERE run_id = 'run-supporting'",
            ("FAILED",),
        ),
    ),
)
def test_supporting_run_mismatches_are_rejected_without_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    sql: str,
    parameters: tuple[object, ...],
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    connection.execute(sql, parameters)
    _assert_rejected_without_state_change(connection, fixture)


def test_missing_supporting_run_is_rejected_without_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    connection.execute("DELETE FROM provider_runs WHERE run_id = 'run-supporting'")
    _assert_rejected_without_state_change(connection, fixture)


@pytest.mark.parametrize("terminal_status", ("ordinary_failed", "exact_failed", "success"))
def test_ordinary_terminal_primary_runs_are_not_artifact_idempotence(
    tmp_path: Path,
    connection: sqlite3.Connection,
    terminal_status: str,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    if terminal_status == "success":
        assert complete_provider_run(
            connection,
            run_id="run-primary",
            ended_at=ENDED_AT,
            received_rows=1,
            accepted_rows=0,
            rejected_rows=1,
            source_schema_fingerprint=fixture.primary.manifest.source_schema_fingerprint,
        )
    else:
        assert fail_provider_run(
            connection,
            run_id="run-primary",
            ended_at=ENDED_AT,
            error_category=(
                "normalization_failed" if terminal_status == "exact_failed" else "provider_error"
            ),
            received_rows=1,
            accepted_rows=0,
            rejected_rows=1,
        )
    _assert_rejected_without_state_change(connection, fixture)


def test_running_run_with_orphan_failure_row_is_rejected_without_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    connection.execute(
        """
        INSERT INTO normalization_failures(
            run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            "run-primary",
            PurePosixPath("silver", fixture.published.reference.path).as_posix(),
            fixture.published.reference.sha256,
            fixture.published.artifact.normalizer_version,
            fixture.published.artifact.failure.kind,
        ),
    )
    _assert_rejected_without_state_change(connection, fixture)


def test_artifact_path_or_hash_claimed_by_another_run_is_rejected(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    claimant = _publish_bronze(fixture.layout, run_id="run-claimant", valid=True)
    _start_run(connection, claimant)
    connection.execute(
        """
        INSERT INTO normalization_failures(
            run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            "run-claimant",
            "silver/_metadata/claimed-elsewhere.json",
            fixture.published.reference.sha256,
            fixture.published.artifact.normalizer_version,
            fixture.published.artifact.failure.kind,
        ),
    )
    _assert_rejected_without_state_change(connection, fixture)


def test_artifact_path_claimed_with_different_hash_is_rejected_without_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    claimant = _publish_bronze(fixture.layout, run_id="run-claimant", valid=True)
    _start_run(connection, claimant)
    connection.execute(
        """
        INSERT INTO normalization_failures(
            run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            "run-claimant",
            PurePosixPath("silver", fixture.published.reference.path).as_posix(),
            "f" * 64,
            fixture.published.artifact.normalizer_version,
            fixture.published.artifact.failure.kind,
        ),
    )

    _assert_rejected_without_state_change(connection, fixture)


@pytest.mark.parametrize(
    "field", ("manifest_path", "manifest_hash", "normalizer_version", "failure_kind")
)
def test_idempotence_rejects_changed_failure_registration(
    tmp_path: Path,
    connection: sqlite3.Connection,
    field: str,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    _register(connection, fixture)
    connection.execute(
        f'UPDATE normalization_failures SET "{field}" = ? WHERE run_id = ?',
        ("forged", "run-primary"),
    )
    _assert_rejected_without_state_change(connection, fixture)


def test_idempotence_rejects_second_claim_of_same_artifact_hash(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    _register(connection, fixture)
    claimant = _publish_bronze(fixture.layout, run_id="run-claimant", valid=True)
    _start_run(connection, claimant)
    connection.execute(
        """
        INSERT INTO normalization_failures(
            run_id, manifest_path, manifest_hash, normalizer_version, failure_kind
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            "run-claimant",
            "silver/_metadata/other-path.json",
            fixture.published.reference.sha256,
            fixture.published.artifact.normalizer_version,
            fixture.published.artifact.failure.kind,
        ),
    )
    _assert_rejected_without_state_change(connection, fixture)


def test_different_idempotent_end_time_is_rejected_without_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    _register(connection, fixture)
    _assert_rejected_without_state_change(
        connection,
        fixture,
        ended_at=ENDED_AT + timedelta(seconds=1),
    )


def test_ended_at_before_artifact_is_rejected_before_transaction(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    _assert_rejected_without_state_change(
        connection,
        fixture,
        ended_at=CREATED_AT - timedelta(microseconds=1),
    )


def test_forged_published_object_fields_are_rejected_before_transaction(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    forged_path = fixture.layout.silver / "forged-failure.json"
    forged_path.write_bytes(fixture.published.path.read_bytes())
    forged_reference = ManifestRef(
        path=fixture.published.reference.path,
        sha256="0" * 64,
    )
    candidates = (
        replace(
            fixture.published,
            artifact=fixture.published.artifact.model_copy(update={"code_commit": "forged-commit"}),
        ),
        replace(fixture.published, reference=forged_reference),
        replace(fixture.published, path=forged_path),
        replace(
            fixture.published,
            replayed=replace(fixture.published.replayed, bronze_results=()),
        ),
    )
    for candidate in candidates:
        _assert_rejected_without_state_change(
            connection,
            fixture,
            published=candidate,
        )


def test_failure_artifact_tamper_is_rejected_without_database_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    fixture.published.path.write_bytes(b"{}")
    _assert_rejected_without_state_change(connection, fixture)


def test_exact_bronze_tamper_is_rejected_without_database_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    fixture.primary.payload_path.write_bytes(b"{}")
    _assert_rejected_without_state_change(connection, fixture)


def test_insert_failure_rolls_back_primary_failed_transition(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_fixture(tmp_path, connection)
    connection.execute(
        """
        CREATE TRIGGER reject_failure_registration
        BEFORE INSERT ON normalization_failures
        BEGIN
            SELECT RAISE(ABORT, 'injected failure');
        END
        """
    )
    _assert_rejected_without_state_change(connection, fixture)
