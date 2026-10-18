from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    UniverseCoverageStatus,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import (
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import SilverWriteContext
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import (
    ExpectedUniverseArtifact,
    ExpectedUniverseArtifactIntegrityError,
    ExpectedUniverseArtifactWriteConflictError,
    canonical_expected_universe_artifact_bytes,
    expected_universe_artifact_reference,
    load_expected_universe_artifact,
    write_expected_universe_artifact,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
DECISION_TIME = datetime(2026, 9, 1, 15, 10, tzinfo=SHANGHAI)
ALL_EXCHANGES = (Exchange.BSE, Exchange.SSE, Exchange.SZSE)


@dataclass(frozen=True, slots=True)
class UniverseFixture:
    root: Path
    snapshot: ExpectedUniverseSnapshot
    security_ref: ManifestRef
    calendar_ref: ManifestRef
    security_manifest_path: Path
    security_parquet_path: Path


def _pit(event_date: date, *, provider: str) -> PITMetadata:
    event_time = datetime.combine(event_date, time(), tzinfo=SHANGHAI)
    observed_at = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=observed_at - timedelta(minutes=1),
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        ingestion_run_id=f"run-{provider}",
    )


def _security(symbol: str, exchange: Exchange) -> SecurityMasterRecord:
    return SecurityMasterRecord(
        symbol=symbol,
        provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
        exchange=exchange,
        board=Board.BSE if exchange is Exchange.BSE else Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name=f"测试{symbol}",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=_pit(date(2020, 1, 1), provider="security"),
    )


def _context(provider: str) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )


def _build_fixture(
    tmp_path: Path,
    *,
    exchanges: tuple[Exchange, ...] = ALL_EXCHANGES,
) -> UniverseFixture:
    layout = LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )
    security_dataset = publish_security_master_history(
        layout=layout,
        records=(
            _security("000001.SZ", Exchange.SZSE),
            _security("430001.BJ", Exchange.BSE),
            _security("600000.SH", Exchange.SSE),
        ),
        context=_context("security"),
    )
    calendar_records = derive_open_session_links(
        tuple(
            TradingSessionRecord(
                exchange=exchange,
                session_date=TRADE_DATE,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="cn-cash-v1",
                pit=_pit(TRADE_DATE, provider="calendar"),
            )
            for exchange in (Exchange.SSE, Exchange.SZSE)
        )
    )
    calendar_dataset = publish_trading_calendar(
        layout=layout,
        records=calendar_records,
        quality_report=validate_calendar_coverage(
            calendar_records,
            start_date=TRADE_DATE,
            end_date=TRADE_DATE,
            exchanges=(Exchange.SSE, Exchange.SZSE),
        ),
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=(Exchange.SSE, Exchange.SZSE),
        context=_context("calendar"),
    )
    security_ref = ManifestRef(
        path=security_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=security_dataset.manifest_sha256,
    )
    calendar_ref = ManifestRef(
        path=calendar_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=calendar_dataset.manifest_sha256,
    )
    snapshot = load_expected_universe_snapshot(
        security_master_manifest_path=security_dataset.manifest_path,
        security_master_manifest_sha256=security_dataset.manifest_sha256,
        calendar_manifest_path=calendar_dataset.manifest_path,
        calendar_manifest_sha256=calendar_dataset.manifest_sha256,
        decision_time=DECISION_TIME,
        trade_date=TRADE_DATE,
        exchanges=exchanges,
    )
    return UniverseFixture(
        root=layout.silver,
        snapshot=snapshot,
        security_ref=security_ref,
        calendar_ref=calendar_ref,
        security_manifest_path=security_dataset.manifest_path,
        security_parquet_path=security_dataset.parquet_path,
    )


def _artifact(fixture: UniverseFixture) -> ExpectedUniverseArtifact:
    return ExpectedUniverseArtifact.from_snapshot(
        fixture.snapshot,
        security_master_manifest=fixture.security_ref,
        calendar_manifest=fixture.calendar_ref,
    )


def _write_raw_artifact(root: Path, payload: bytes) -> ManifestRef:
    digest = hashlib.sha256(payload).hexdigest()
    reference = ManifestRef(
        path=(f"_metadata/expected-universe/snapshots/snapshot_sha256={digest}/snapshot.json"),
        sha256=digest,
    )
    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return reference


def test_roundtrip_is_idempotent_and_returns_manifest_attested_snapshot(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    first = write_expected_universe_artifact(
        fixture.root,
        fixture.snapshot,
        security_master_manifest=fixture.security_ref,
        calendar_manifest=fixture.calendar_ref,
    )
    second = write_expected_universe_artifact(
        fixture.root,
        fixture.snapshot,
        security_master_manifest=fixture.security_ref,
        calendar_manifest=fixture.calendar_ref,
    )
    loaded = load_expected_universe_artifact(fixture.root, first.ref)

    assert first.created is True
    assert second.created is False
    assert second.path == first.path
    assert second.ref == first.ref
    assert first.path.read_bytes() == canonical_expected_universe_artifact_bytes(first.artifact)
    assert loaded.model_dump(mode="json") == fixture.snapshot.model_dump(mode="json")
    loaded.require_manifest_attestation()


def test_degraded_bse_and_scoped_snapshots_roundtrip_with_distinct_artifacts(
    tmp_path: Path,
) -> None:
    degraded = _build_fixture(tmp_path / "degraded")
    scoped = _build_fixture(tmp_path / "scoped", exchanges=(Exchange.SSE,))

    degraded_published = write_expected_universe_artifact(
        degraded.root,
        degraded.snapshot,
        security_master_manifest=degraded.security_ref,
        calendar_manifest=degraded.calendar_ref,
    )
    scoped_published = write_expected_universe_artifact(
        scoped.root,
        scoped.snapshot,
        security_master_manifest=scoped.security_ref,
        calendar_manifest=scoped.calendar_ref,
    )

    assert degraded.snapshot.coverage_status is UniverseCoverageStatus.DEGRADED
    assert degraded.snapshot.unsupported_exchanges == (Exchange.BSE,)
    assert (
        load_expected_universe_artifact(degraded.root, degraded_published.ref).coverage_status
        is UniverseCoverageStatus.DEGRADED
    )
    assert scoped.snapshot.coverage_status is UniverseCoverageStatus.SCOPED
    assert scoped.snapshot.requested_exchanges == (Exchange.SSE,)
    assert (
        load_expected_universe_artifact(scoped.root, scoped_published.ref).coverage_status
        is UniverseCoverageStatus.SCOPED
    )


def test_canonical_bytes_digest_and_path_have_a_golden_vector(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    artifact = _artifact(fixture)
    payload = canonical_expected_universe_artifact_bytes(artifact)
    reference = expected_universe_artifact_reference(artifact)

    assert not payload.endswith(b"\n")
    assert json.loads(payload)["snapshot"]["symbols"] == ["000001.SZ", "600000.SH"]
    assert hashlib.sha256(payload).hexdigest() == reference.sha256
    assert reference.path == (
        f"_metadata/expected-universe/snapshots/snapshot_sha256={reference.sha256}/snapshot.json"
    )
    # Fixed fixture vector: this catches changes to field names, serialization,
    # source binding, ordering, or datetime representation.
    assert reference.sha256 == "e0c2528d30494d837bc3b8f56aa705c8e743af5597505fbca6e360f094d4bfef"


def test_writer_rejects_a_deserialized_or_modified_snapshot(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    deserialized = ExpectedUniverseSnapshot.model_validate(
        fixture.snapshot.model_dump(mode="python")
    )
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="manifest-attested"):
        write_expected_universe_artifact(
            fixture.root,
            deserialized,
            security_master_manifest=fixture.security_ref,
            calendar_manifest=fixture.calendar_ref,
        )

    modified = fixture.snapshot.model_copy(update={"universe_count": 999})
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="manifest-attested"):
        write_expected_universe_artifact(
            fixture.root,
            modified,
            security_master_manifest=fixture.security_ref,
            calendar_manifest=fixture.calendar_ref,
        )


def test_writer_replays_and_rejects_wrong_source_hash_or_path(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    wrong_hash = ManifestRef(path=fixture.security_ref.path, sha256="0" * 64)
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match=r"replay.*checksum"):
        write_expected_universe_artifact(
            fixture.root,
            fixture.snapshot,
            security_master_manifest=wrong_hash,
            calendar_manifest=fixture.calendar_ref,
        )

    wrong_path = ManifestRef.model_construct(
        path=(f"dataset=security_master/version={fixture.snapshot.calendar_version}/manifest.json"),
        sha256=fixture.security_ref.sha256,
    )
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="snapshot version"):
        write_expected_universe_artifact(
            fixture.root,
            fixture.snapshot,
            security_master_manifest=wrong_path,
            calendar_manifest=fixture.calendar_ref,
        )


def test_contract_is_strict_frozen_and_rejects_unknown_or_wrong_source_version(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    artifact = _artifact(fixture)
    values: dict[str, Any] = artifact.model_dump(mode="python")

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ExpectedUniverseArtifact(**(values | {"unknown": True}))
    with pytest.raises(ValidationError, match="Input should be"):
        ExpectedUniverseArtifact(**(values | {"snapshot": "not-a-snapshot"}))
    with pytest.raises(ValidationError, match="snapshot version"):
        ExpectedUniverseArtifact(
            **(
                values
                | {
                    "security_master_manifest": ManifestRef(
                        path=(f"dataset=security_master/version={'0' * 64}/manifest.json"),
                        sha256=fixture.security_ref.sha256,
                    )
                }
            )
        )
    with pytest.raises(ValidationError, match="Instance is frozen"):
        artifact.format_version = "expected-universe-artifact.v1"


def test_loader_rejects_artifact_and_source_tampering(tmp_path: Path) -> None:
    artifact_fixture = _build_fixture(tmp_path / "artifact")
    artifact_published = write_expected_universe_artifact(
        artifact_fixture.root,
        artifact_fixture.snapshot,
        security_master_manifest=artifact_fixture.security_ref,
        calendar_manifest=artifact_fixture.calendar_ref,
    )
    artifact_published.path.write_bytes(b"tampered")
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="checksum"):
        load_expected_universe_artifact(artifact_fixture.root, artifact_published.ref)

    source_fixture = _build_fixture(tmp_path / "source")
    source_published = write_expected_universe_artifact(
        source_fixture.root,
        source_fixture.snapshot,
        security_master_manifest=source_fixture.security_ref,
        calendar_manifest=source_fixture.calendar_ref,
    )
    source_fixture.security_parquet_path.write_bytes(b"tampered")
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match=r"source replay.*mismatch"):
        load_expected_universe_artifact(source_fixture.root, source_published.ref)


def test_loader_rejects_manifest_tampering_after_artifact_hash_verification(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    published = write_expected_universe_artifact(
        fixture.root,
        fixture.snapshot,
        security_master_manifest=fixture.security_ref,
        calendar_manifest=fixture.calendar_ref,
    )
    fixture.security_manifest_path.write_bytes(b"tampered manifest")

    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match=r"source replay.*checksum"):
        load_expected_universe_artifact(fixture.root, published.ref)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("duplicate", "duplicate JSON key"),
        ("nan", "non-finite JSON constant"),
        ("coercion", "contract validation failed"),
        ("unknown", "contract validation failed"),
        ("version", "unknown expected-universe artifact format_version"),
        ("whitespace", "not in canonical JSON form"),
    ],
)
def test_loader_rejects_non_strict_or_noncanonical_json(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    fixture = _build_fixture(tmp_path)
    payload = canonical_expected_universe_artifact_bytes(_artifact(fixture))
    raw = json.loads(payload)
    if mutation == "duplicate":
        payload = payload.replace(
            b'{"calendar_manifest":',
            b'{"format_version":"expected-universe-artifact.v1","calendar_manifest":',
            1,
        )
    elif mutation == "nan":
        payload = payload.replace(b'"universe_count":2', b'"universe_count":NaN')
    elif mutation == "coercion":
        payload = payload.replace(b'"universe_count":2', b'"universe_count":"2"')
    elif mutation == "unknown":
        raw["unknown"] = True
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    elif mutation == "version":
        raw["format_version"] = "expected-universe-artifact.v2"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    else:
        payload = b" " + payload
    reference = _write_raw_artifact(fixture.root, payload)

    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match=message):
        load_expected_universe_artifact(fixture.root, reference)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "/tmp/snapshot.json",
        "../snapshot.json",
        "_metadata/expected-universe/snapshots/../snapshot.json",
        r"C:\snapshot.json",
    ],
)
def test_loader_rejects_path_escape_and_noncanonical_refs(
    tmp_path: Path,
    unsafe_path: str,
) -> None:
    fixture = _build_fixture(tmp_path)
    reference = ManifestRef.model_construct(path=unsafe_path, sha256="a" * 64)

    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match=r"relative|exactly match"):
        load_expected_universe_artifact(fixture.root, reference)


def test_symlink_root_components_and_targets_fail_closed(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path / "component")
    outside = tmp_path / "outside"
    outside.mkdir()
    metadata = fixture.root / "_metadata"
    metadata.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="symbolic link"):
        write_expected_universe_artifact(
            fixture.root,
            fixture.snapshot,
            security_master_manifest=fixture.security_ref,
            calendar_manifest=fixture.calendar_ref,
        )
    assert tuple(outside.iterdir()) == ()

    target_fixture = _build_fixture(tmp_path / "target")
    published = write_expected_universe_artifact(
        target_fixture.root,
        target_fixture.snapshot,
        security_master_manifest=target_fixture.security_ref,
        calendar_manifest=target_fixture.calendar_ref,
    )
    outside_file = tmp_path / "outside.json"
    outside_file.write_text("outside")
    published.path.unlink()
    published.path.symlink_to(outside_file)
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="symbolic link"):
        load_expected_universe_artifact(target_fixture.root, published.ref)
    assert outside_file.read_text() == "outside"


def test_writer_never_overwrites_an_unsafe_or_different_target(tmp_path: Path) -> None:
    unsafe_fixture = _build_fixture(tmp_path / "unsafe")
    artifact = _artifact(unsafe_fixture)
    reference = expected_universe_artifact_reference(artifact)
    target = unsafe_fixture.root.joinpath(*PurePosixPath(reference.path).parts)
    target.mkdir(parents=True)

    with pytest.raises(ExpectedUniverseArtifactWriteConflictError, match="regular file"):
        write_expected_universe_artifact(
            unsafe_fixture.root,
            unsafe_fixture.snapshot,
            security_master_manifest=unsafe_fixture.security_ref,
            calendar_manifest=unsafe_fixture.calendar_ref,
        )

    different_fixture = _build_fixture(tmp_path / "different")
    published = write_expected_universe_artifact(
        different_fixture.root,
        different_fixture.snapshot,
        security_master_manifest=different_fixture.security_ref,
        calendar_manifest=different_fixture.calendar_ref,
    )
    published.path.write_bytes(b"different immutable bytes")
    with pytest.raises(ExpectedUniverseArtifactWriteConflictError, match="different bytes"):
        write_expected_universe_artifact(
            different_fixture.root,
            different_fixture.snapshot,
            security_master_manifest=different_fixture.security_ref,
            calendar_manifest=different_fixture.calendar_ref,
        )
    assert published.path.read_bytes() == b"different immutable bytes"


def test_symlinked_silver_root_or_source_manifest_fails_closed(tmp_path: Path) -> None:
    root_fixture = _build_fixture(tmp_path / "root")
    linked_root = tmp_path / "linked-silver"
    linked_root.symlink_to(root_fixture.root, target_is_directory=True)
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="symbolic link"):
        write_expected_universe_artifact(
            linked_root,
            root_fixture.snapshot,
            security_master_manifest=root_fixture.security_ref,
            calendar_manifest=root_fixture.calendar_ref,
        )

    source_fixture = _build_fixture(tmp_path / "source")
    real_manifest = tmp_path / "real-security-manifest.json"
    source_fixture.security_manifest_path.rename(real_manifest)
    source_fixture.security_manifest_path.symlink_to(real_manifest)
    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="symbolic link"):
        write_expected_universe_artifact(
            source_fixture.root,
            source_fixture.snapshot,
            security_master_manifest=source_fixture.security_ref,
            calendar_manifest=source_fixture.calendar_ref,
        )


def test_loader_detects_embedded_snapshot_forgery_even_with_a_matching_artifact_hash(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    raw = _artifact(fixture).model_dump(mode="json", exclude_none=False)
    # The declared subset is internally shape-consistent, but cannot reproduce
    # the full requested scope from the pinned manifests.
    snapshot = raw["snapshot"]
    assert isinstance(snapshot, dict)
    records = snapshot["records"]
    assert isinstance(records, list)
    snapshot["records"] = records[:1]
    snapshot["symbols"] = ["000001.SZ"]
    snapshot["universe_count"] = 1
    payload = json.dumps(
        raw,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    reference = _write_raw_artifact(fixture.root, payload)

    with pytest.raises(ExpectedUniverseArtifactIntegrityError, match="does not exactly match"):
        load_expected_universe_artifact(fixture.root, reference)
