from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

import ashare_decision_engine.storage.bronze as bronze_module
from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.storage.bronze import (
    BronzeConflictError,
    BronzeIntegrityError,
    BronzeStorageError,
    canonical_bronze_manifest_bytes,
    canonical_provider_result_bytes,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

OBSERVED_AT = datetime(2026, 9, 1, 8, 2, tzinfo=UTC)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _result(
    *,
    run_id: str = "run-001",
    close: str = "10.50",
    empty: bool = False,
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 1),
        symbols=("600000.SH",),
        options={"adjust": "none"},
    )
    columns = ("ts_code", "trade_date", "close")
    rows = () if empty else ({"ts_code": "600000.SH", "trade_date": "20260901", "close": close},)
    return ProviderResult(
        provider="fixture",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=columns,
        source_header_evidence=(
            SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            if empty
            else SourceHeaderEvidence.OBSERVED
        ),
        rows=rows,
        request_id=run_id,
        source_schema_version="fixture.daily.source.v1",
    )


@pytest.mark.parametrize("empty", [False, True])
def test_bronze_roundtrip_is_exact_content_addressed_and_supports_empty(
    tmp_path: Path,
    empty: bool,
) -> None:
    layout = _layout(tmp_path)
    result = _result(empty=empty)

    published = publish_bronze_result(layout=layout, result=result)
    loaded = load_bronze_result(layout.root, published.reference)

    assert published.created is True
    assert loaded.result == result
    assert loaded.manifest == published.manifest
    assert loaded.reference == published.reference
    assert loaded.manifest.row_count == len(result.rows)
    assert loaded.manifest.payload.row_count == len(result.rows)
    assert loaded.payload_path.read_bytes() == canonical_provider_result_bytes(result)
    assert loaded.manifest_path.read_bytes() == canonical_bronze_manifest_bytes(loaded.manifest)
    assert loaded.reference.path == (
        "bronze/provider=fixture/dataset=daily_bar/run_id=run-001/manifest.json"
    )
    assert loaded.source_lineage.source_manifest == loaded.reference
    assert loaded.source_lineage.run_id == result.request_id
    assert loaded.source_lineage.provider == result.provider
    assert loaded.source_lineage.request_fingerprint == result.request_fingerprint


def test_exact_rerun_is_idempotent_but_same_run_with_different_payload_conflicts(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    first = publish_bronze_result(layout=layout, result=_result(close="10.50"))
    second = publish_bronze_result(layout=layout, result=_result(close="10.50"))

    assert first.created is True
    assert second.created is False
    assert second.reference == first.reference
    assert second.manifest == first.manifest

    with pytest.raises(BronzeConflictError, match="existing immutable Bronze"):
        publish_bronze_result(layout=layout, result=_result(close="10.60"))
    assert first.payload_path.read_bytes() == canonical_provider_result_bytes(
        _result(close="10.50")
    )


def test_payload_tamper_breaks_load_and_cannot_be_repaired_by_republication(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    result = _result()
    published = publish_bronze_result(layout=layout, result=result)
    published.payload_path.write_bytes(published.payload_path.read_bytes() + b"tamper")

    with pytest.raises(BronzeIntegrityError, match="size"):
        load_bronze_result(layout.root, published.reference)
    with pytest.raises(BronzeConflictError, match="failed exact verification"):
        publish_bronze_result(layout=layout, result=result)


def test_noncanonical_manifest_and_extra_directory_entry_fail_closed(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = publish_bronze_result(layout=layout, result=_result())
    manifest_object = json.loads(published.manifest_path.read_bytes())
    noncanonical = json.dumps(manifest_object, indent=2, ensure_ascii=False).encode("utf-8")
    published.manifest_path.write_bytes(noncanonical)
    noncanonical_ref = ManifestRef(
        path=published.reference.path,
        sha256=sha256_bytes(noncanonical),
    )

    with pytest.raises(BronzeIntegrityError, match="not canonical"):
        load_bronze_result(layout.root, noncanonical_ref)

    published.manifest_path.write_bytes(canonical_bronze_manifest_bytes(published.manifest))
    (published.version_directory / "unexpected.txt").write_text("unexpected", encoding="utf-8")
    with pytest.raises(BronzeIntegrityError, match="entries"):
        load_bronze_result(layout.root, published.reference)


def test_manifest_cannot_be_replayed_from_a_different_run_path(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = publish_bronze_result(layout=layout, result=_result())
    forged_directory = layout.bronze / "provider=fixture/dataset=daily_bar/run_id=run-forged"
    shutil.copytree(published.version_directory, forged_directory)
    forged_ref = ManifestRef(
        path="bronze/provider=fixture/dataset=daily_bar/run_id=run-forged/manifest.json",
        sha256=published.reference.sha256,
    )

    with pytest.raises(BronzeIntegrityError, match="path is not canonical"):
        load_bronze_result(layout.root, forged_ref)


def test_symlinked_managed_path_is_rejected_without_writing_outside(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    outside = tmp_path / "outside"
    outside.mkdir()
    (layout.bronze / "provider=fixture").symlink_to(outside, target_is_directory=True)

    with pytest.raises(BronzeStorageError, match="symbolic link"):
        publish_bronze_result(layout=layout, result=_result())
    assert tuple(outside.iterdir()) == ()


def test_atomic_publication_never_replaces_a_racing_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    original = bronze_module._rename_directory_no_replace
    marker = b"racing target"

    def create_target_then_rename(source: Path, target: Path) -> None:
        target.mkdir()
        (target / "owner.txt").write_bytes(marker)
        original(source, target)

    monkeypatch.setattr(
        bronze_module,
        "_rename_directory_no_replace",
        create_target_then_rename,
    )

    with pytest.raises(BronzeConflictError, match="failed exact verification"):
        publish_bronze_result(layout=layout, result=_result())
    target = layout.bronze / "provider=fixture/dataset=daily_bar/run_id=run-001"
    assert (target / "owner.txt").read_bytes() == marker
    assert not (target / "manifest.json").exists()


def test_missing_schema_version_and_wrong_root_fail_before_trust(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    missing_version = _result().model_copy(update={"source_schema_version": None})
    with pytest.raises(BronzeStorageError, match="source_schema_version"):
        publish_bronze_result(layout=layout, result=missing_version)
    assert not layout.root.exists()

    published = publish_bronze_result(layout=layout, result=_result())
    with pytest.raises(BronzeIntegrityError, match="does not exist"):
        load_bronze_result(tmp_path / "other-data-root", published.reference)
