from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.manifest import (
    ManifestFile,
    ManifestIntegrityError,
    ManifestQualitySummary,
    SilverManifest,
    canonical_manifest_bytes,
    load_manifest,
    sha256_bytes,
    sha256_file,
    write_manifest,
)


def _manifest(file: ManifestFile) -> SilverManifest:
    return SilverManifest(
        dataset=DatasetName.SECURITY_MASTER,
        table="security_master_history",
        schema_version="security_master.v1",
        normalizer_version="security_master.normalizer.v1",
        canonical_schema_fingerprint="a" * 64,
        dataset_version="b" * 64,
        created_at=datetime(2026, 9, 2, 8, tzinfo=UTC),
        run_ids=("run-001",),
        providers=("fixture",),
        request_fingerprints=("request-sha256",),
        source_schema_fingerprints=("source-schema-sha256",),
        primary_key=("symbol", "effective_from"),
        row_count=file.row_count,
        date_column="effective_from",
        min_date=date(2020, 1, 1),
        max_date=date(2020, 1, 1),
        files=(file,),
        quality=ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count=0,
            error_count=0,
        ),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _write_data_file(version_directory: Path) -> Path:
    version_directory.mkdir(parents=True)
    data_file = version_directory / "part-00000.parquet"
    data_file.write_bytes(b"synthetic parquet bytes")
    return data_file


def test_manifest_has_canonical_exact_bytes_and_verified_files(tmp_path: Path) -> None:
    version_directory = tmp_path / "version"
    data_file = _write_data_file(version_directory)
    manifest = _manifest(
        ManifestFile(
            path=data_file.name,
            size_bytes=data_file.stat().st_size,
            row_count=2,
            sha256=sha256_file(data_file),
        )
    )

    manifest_path = version_directory / "manifest.json"
    digest = write_manifest(manifest_path, manifest)
    loaded = load_manifest(manifest_path, expected_sha256=digest)

    assert manifest_path.read_bytes() == canonical_manifest_bytes(manifest)
    assert digest == sha256_bytes(manifest_path.read_bytes()) == loaded.sha256
    assert loaded.manifest == manifest
    assert not manifest_path.read_bytes().endswith(b"\n")


def test_manifest_load_rejects_parquet_tampering(tmp_path: Path) -> None:
    version_directory = tmp_path / "version"
    data_file = _write_data_file(version_directory)
    manifest = _manifest(
        ManifestFile(
            path=data_file.name,
            size_bytes=data_file.stat().st_size,
            row_count=1,
            sha256=sha256_file(data_file),
        )
    )
    manifest_path = version_directory / "manifest.json"
    write_manifest(manifest_path, manifest)

    data_file.write_bytes(b"tampered")

    with pytest.raises(ManifestIntegrityError, match=r"size mismatch|checksum mismatch"):
        load_manifest(manifest_path)


def test_manifest_rejects_symlinked_pinned_file_before_resolving(tmp_path: Path) -> None:
    version_directory = tmp_path / "version"
    real_file = _write_data_file(version_directory)
    pinned_link = version_directory / "linked.parquet"
    pinned_link.symlink_to(real_file.name)
    manifest = _manifest(
        ManifestFile(
            path=pinned_link.name,
            size_bytes=real_file.stat().st_size,
            row_count=1,
            sha256=sha256_file(real_file),
        )
    )
    manifest_path = version_directory / "manifest.json"
    write_manifest(manifest_path, manifest)

    with pytest.raises(ManifestIntegrityError, match="symbolic link"):
        load_manifest(manifest_path)


@pytest.mark.parametrize(
    "unsafe_path",
    ["../part.parquet", "/tmp/part.parquet", "nested/../../part.parquet", "C:\\part.parquet"],
)
def test_manifest_rejects_absolute_and_traversal_paths(unsafe_path: str) -> None:
    with pytest.raises(ValidationError, match=r"relative|POSIX"):
        ManifestFile(
            path=unsafe_path,
            size_bytes=1,
            row_count=1,
            sha256="a" * 64,
        )


def test_manifest_rejects_noncanonical_json_and_wrong_exact_hash(tmp_path: Path) -> None:
    version_directory = tmp_path / "version"
    data_file = _write_data_file(version_directory)
    manifest = _manifest(
        ManifestFile(
            path=data_file.name,
            size_bytes=data_file.stat().st_size,
            row_count=1,
            sha256=sha256_file(data_file),
        )
    )
    payload = manifest.model_dump(mode="json")
    manifest_path = version_directory / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with pytest.raises(ManifestIntegrityError, match="canonical JSON"):
        load_manifest(manifest_path)
    with pytest.raises(ManifestIntegrityError, match="byte checksum"):
        load_manifest(manifest_path, expected_sha256="0" * 64)


def test_manifest_contract_rejects_red_quality_and_bad_cross_fields() -> None:
    with pytest.raises(ValidationError, match="quality status"):
        ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count=1,
            error_count=0,
        )

    file = ManifestFile(
        path="part-00000.parquet",
        size_bytes=1,
        row_count=1,
        sha256="a" * 64,
    )
    values = _manifest(file).model_dump()
    values["min_date"] = date(2021, 1, 1)
    values["max_date"] = date(2020, 1, 1)
    with pytest.raises(ValidationError, match="min_date"):
        SilverManifest(**values)


def test_manifest_models_reject_python_type_coercion() -> None:
    with pytest.raises(ValidationError, match="valid integer"):
        ManifestFile(
            path="part-00000.parquet",
            size_bytes="1",
            row_count=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValidationError, match="valid integer"):
        ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count="0",
            error_count=0,
        )
