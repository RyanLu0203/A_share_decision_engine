from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pydantic
import pytest

import ashare_decision_engine.forecast.registry as registry_module
from ashare_decision_engine.forecast.registry import (
    FORECAST_ARTIFACT_FORMAT_VERSION,
    ForecastArtifactError,
    ForecastArtifactIntegrityError,
    ForecastArtifactKind,
    ForecastArtifactReference,
    ForecastArtifactWriteConflictError,
    canonical_forecast_artifact_bytes,
    forecast_artifact_reference,
    load_forecast_artifact,
    publish_forecast_artifact,
)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("kind", tuple(ForecastArtifactKind))
def test_all_closed_artifact_kinds_publish_to_their_content_path(
    tmp_path: Path,
    kind: ForecastArtifactKind,
) -> None:
    payload = {"name": "offline research", "rows": 3, "values": [0.1, True, None]}

    reference = publish_forecast_artifact(tmp_path / "forecast", kind=kind, payload=payload)

    assert reference.kind is kind
    assert reference.relative_path == (
        f"{kind.value}/{reference.artifact_id}/artifact.json"
    )
    assert reference.file_sha256 == _sha256(
        canonical_forecast_artifact_bytes(kind=kind, payload=payload)
    )
    assert reference.byte_size > 0
    assert load_forecast_artifact(tmp_path / "forecast", reference) == payload


def test_canonical_payload_order_has_one_identity_and_exact_envelope() -> None:
    left = {"z": [3, 2, 1], "a": {"beta": 2, "alpha": 1}}
    right = {"a": {"alpha": 1, "beta": 2}, "z": (3, 2, 1)}

    left_reference = forecast_artifact_reference(
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload=left,
    )
    right_reference = forecast_artifact_reference(
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload=right,
    )
    encoded = canonical_forecast_artifact_bytes(
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload=left,
    )

    assert left_reference == right_reference
    assert encoded == canonical_forecast_artifact_bytes(
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload=right,
    )
    assert encoded == json.dumps(
        {
            "artifact_id": left_reference.artifact_id,
            "format_version": FORECAST_ARTIFACT_FORMAT_VERSION,
            "kind": "experiments",
            "payload": {"a": {"alpha": 1, "beta": 2}, "z": [3, 2, 1]},
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def test_identical_publish_is_idempotent_without_replacing_the_file(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    payload = {"model": "logistic", "coefficients": [0.2, -0.1]}
    first = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.MODELS,
        payload=payload,
    )
    target = root / first.relative_path
    first_stat = target.stat()

    second = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.MODELS,
        payload={"coefficients": (0.2, -0.1), "model": "logistic"},
    )
    second_stat = target.stat()

    assert second == first
    assert (second_stat.st_dev, second_stat.st_ino) == (
        first_stat.st_dev,
        first_stat.st_ino,
    )
    assert not tuple(target.parent.glob(".*.tmp"))


def test_concurrent_identical_publish_converges_without_partial_reads(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    payload = {"experiment": "purged-folds", "rows": list(range(200))}

    def publish(_: int) -> ForecastArtifactReference:
        return publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.EXPERIMENTS,
            payload=payload,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        references = tuple(executor.map(publish, range(32)))

    assert len(set(references)) == 1
    reference = references[0]
    assert load_forecast_artifact(root, reference) == payload
    assert tuple(path.name for path in root.rglob("artifact.json")) == (
        "artifact.json",
    )
    assert not tuple(root.rglob("*.tmp"))


def test_publish_rejects_parent_symlink_swap_without_writing_outside_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "forecast"
    outside = tmp_path / "outside"
    outside.mkdir()
    payload = {"model": "logistic", "state": "disabled"}
    reference = forecast_artifact_reference(
        kind=ForecastArtifactKind.MODELS,
        payload=payload,
    )
    content_directory = root / "models" / reference.artifact_id
    detached_directory = content_directory.with_name(
        f"{content_directory.name}.detached"
    )
    original = registry_module._create_temporary_regular_file_at

    def swap_parent_then_create(
        directory_descriptor: int,
        filename: str,
    ) -> tuple[str, int]:
        content_directory.rename(detached_directory)
        content_directory.symlink_to(outside, target_is_directory=True)
        return original(directory_descriptor, filename)

    monkeypatch.setattr(
        registry_module,
        "_create_temporary_regular_file_at",
        swap_parent_then_create,
    )

    with pytest.raises(ForecastArtifactIntegrityError, match=r"symbolic link|binding"):
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.MODELS,
            payload=payload,
        )

    assert not tuple(outside.iterdir())
    assert not (detached_directory / "artifact.json").exists()
    assert not tuple(detached_directory.glob("*.tmp"))


def test_load_rejects_parent_symlink_swap_even_for_identical_external_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "forecast"
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.REPORTS,
        payload={"metric": "brier", "value": 0.2},
    )
    content_directory = (root / reference.relative_path).parent
    detached_directory = content_directory.with_name(
        f"{content_directory.name}.detached"
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    external_artifact = outside / "artifact.json"
    external_artifact.write_bytes((content_directory / "artifact.json").read_bytes())
    original = registry_module._read_regular_file_at

    def swap_parent_then_read(
        directory_descriptor: int,
        filename: str,
        *,
        expected_size: int,
    ) -> tuple[bytes, os.stat_result]:
        content_directory.rename(detached_directory)
        content_directory.symlink_to(outside, target_is_directory=True)
        return original(
            directory_descriptor,
            filename,
            expected_size=expected_size,
        )

    monkeypatch.setattr(
        registry_module,
        "_read_regular_file_at",
        swap_parent_then_read,
    )

    with pytest.raises(ForecastArtifactIntegrityError, match=r"symbolic link|binding"):
        load_forecast_artifact(root, reference)

    assert external_artifact.exists()
    assert (detached_directory / "artifact.json").exists()


def test_different_payloads_never_replace_an_existing_artifact(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    first_payload = {"model": "logistic", "state": "disabled"}
    second_payload = {"model": "ridge", "state": "disabled"}
    first = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.MODELS,
        payload=first_payload,
    )
    first_bytes = (root / first.relative_path).read_bytes()

    second = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.MODELS,
        payload=second_payload,
    )

    assert second.artifact_id != first.artifact_id
    assert (root / first.relative_path).read_bytes() == first_bytes
    assert load_forecast_artifact(root, first) == first_payload
    assert load_forecast_artifact(root, second) == second_payload


def test_publish_refuses_a_conflicting_preexisting_content_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    payload = {"calibrator": "platt"}
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.CALIBRATION,
        payload=payload,
    )
    target = root / reference.relative_path
    target.write_bytes(b"different bytes")

    with pytest.raises(ForecastArtifactWriteConflictError, match="different bytes"):
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.CALIBRATION,
            payload=payload,
        )
    assert target.read_bytes() == b"different bytes"


def test_load_checks_size_then_checksum_before_parsing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.REPORTS,
        payload={"report": "calibration"},
    )

    wrong_size = reference.model_copy(update={"byte_size": reference.byte_size + 1})
    with pytest.raises(ForecastArtifactIntegrityError, match="byte size"):
        load_forecast_artifact(root, wrong_size)

    wrong_checksum = reference.model_copy(update={"file_sha256": "0" * 64})
    with pytest.raises(ForecastArtifactIntegrityError, match="byte checksum"):
        load_forecast_artifact(root, wrong_checksum)


def test_load_rejects_forged_or_noncanonical_envelopes_even_with_matching_file_hash(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.REPORTS,
        payload={"metric": "brier", "value": 0.20},
    )
    target = root / reference.relative_path
    raw = json.loads(target.read_text(encoding="utf-8"))
    forged_bytes = json.dumps(raw, indent=2, sort_keys=True).encode("utf-8")
    target.write_bytes(forged_bytes)
    forged_reference = ForecastArtifactReference(
        kind=reference.kind,
        artifact_id=reference.artifact_id,
        relative_path=reference.relative_path,
        file_sha256=_sha256(forged_bytes),
        byte_size=len(forged_bytes),
    )

    with pytest.raises(ForecastArtifactIntegrityError, match="not canonical JSON"):
        load_forecast_artifact(root, forged_reference)


def test_load_rejects_duplicate_envelope_keys_before_contract_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "forecast"
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.REPORTS,
        payload={"metric": "ece"},
    )
    target = root / reference.relative_path
    original = target.read_text(encoding="utf-8")
    duplicate = original.replace(
        '"format_version":"forecast-research-artifact.v1"',
        '"format_version":"forecast-research-artifact.v1",'
        '"format_version":"forecast-research-artifact.v1"',
        1,
    ).encode("utf-8")
    target.write_bytes(duplicate)
    forged_reference = ForecastArtifactReference(
        kind=reference.kind,
        artifact_id=reference.artifact_id,
        relative_path=reference.relative_path,
        file_sha256=_sha256(duplicate),
        byte_size=len(duplicate),
    )

    with pytest.raises(ForecastArtifactIntegrityError, match="duplicate JSON key"):
        load_forecast_artifact(root, forged_reference)


@pytest.mark.parametrize(
    "unsafe_path",
    (
        "/models/" + "0" * 64 + "/artifact.json",
        "../models/" + "0" * 64 + "/artifact.json",
        "models/../" + "0" * 64 + "/artifact.json",
        "models\\" + "0" * 64 + "\\artifact.json",
        "latest/" + "0" * 64 + "/artifact.json",
    ),
)
def test_reference_rejects_absolute_traversal_and_mutable_latest_paths(
    unsafe_path: str,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="canonical safe POSIX syntax"):
        ForecastArtifactReference(
            kind=ForecastArtifactKind.MODELS,
            artifact_id="0" * 64,
            relative_path=unsafe_path,
            file_sha256="1" * 64,
            byte_size=1,
        )


def test_load_defensively_revalidates_a_model_constructed_reference(
    tmp_path: Path,
) -> None:
    forged = ForecastArtifactReference.model_construct(
        kind=ForecastArtifactKind.MODELS,
        artifact_id="0" * 64,
        relative_path="../artifact.json",
        file_sha256="1" * 64,
        byte_size=1,
    )

    with pytest.raises(ForecastArtifactIntegrityError, match="defensive validation"):
        load_forecast_artifact(tmp_path / "forecast", forged)


@pytest.mark.parametrize("root", (Path("/"), Path.home(), Path.home().parent))
def test_publish_rejects_broad_store_roots(root: Path) -> None:
    with pytest.raises(ForecastArtifactError, match="artifact root"):
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.EXPERIMENTS,
            payload={"safe": True},
        )


def test_store_rejects_root_directory_and_file_symlinks(tmp_path: Path) -> None:
    actual_root = tmp_path / "actual"
    actual_root.mkdir()
    linked_root = tmp_path / "linked"
    linked_root.symlink_to(actual_root, target_is_directory=True)

    with pytest.raises(ForecastArtifactIntegrityError, match="symbolic link"):
        publish_forecast_artifact(
            linked_root,
            kind=ForecastArtifactKind.MODELS,
            payload={"model": "ridge"},
        )

    root = tmp_path / "forecast"
    reference = publish_forecast_artifact(
        root,
        kind=ForecastArtifactKind.MODELS,
        payload={"model": "logistic"},
    )
    target = root / reference.relative_path
    external = tmp_path / "external.json"
    external.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(external)

    with pytest.raises(ForecastArtifactIntegrityError, match="symbolic link"):
        load_forecast_artifact(root, reference)
    with pytest.raises(ForecastArtifactIntegrityError, match="symbolic link"):
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.MODELS,
            payload={"model": "logistic"},
        )


def test_store_rejects_a_symlinked_kind_directory(tmp_path: Path) -> None:
    root = tmp_path / "forecast"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (root / "calibration").symlink_to(external, target_is_directory=True)

    with pytest.raises(ForecastArtifactIntegrityError, match="symbolic link"):
        publish_forecast_artifact(
            root,
            kind=ForecastArtifactKind.CALIBRATION,
            payload={"method": "isotonic"},
        )
    assert not tuple(external.iterdir())


@pytest.mark.parametrize(
    "payload",
    (
        {"value": float("nan")},
        {"value": float("inf")},
        {"value": b"bytes"},
        {"value": Decimal("0.1")},
        {1: "non-string-key"},
    ),
)
def test_publish_rejects_non_json_or_nonfinite_payloads(
    tmp_path: Path,
    payload: dict[object, object],
) -> None:
    with pytest.raises((TypeError, ValueError), match="payload"):
        publish_forecast_artifact(
            tmp_path / "forecast",
            kind=ForecastArtifactKind.EXPERIMENTS,
            payload=payload,  # type: ignore[arg-type]
        )
    assert not (tmp_path / "forecast").exists()


def test_load_rejects_missing_root_and_publish_rejects_file_root(tmp_path: Path) -> None:
    reference = forecast_artifact_reference(
        kind=ForecastArtifactKind.EXPERIMENTS,
        payload={"experiment": 1},
    )
    with pytest.raises(ForecastArtifactIntegrityError, match="does not exist"):
        load_forecast_artifact(tmp_path / "missing", reference)

    file_root = tmp_path / "file-root"
    file_root.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ForecastArtifactIntegrityError, match="not a real directory"):
        publish_forecast_artifact(
            file_root,
            kind=ForecastArtifactKind.EXPERIMENTS,
            payload={"experiment": 1},
        )
