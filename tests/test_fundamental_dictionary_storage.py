from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path, PurePosixPath

import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDefinition,
    FundamentalMetricDictionary,
    FundamentalMetricProfile,
    FundamentalSourceProjection,
)
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalUnit,
    PeriodBasis,
    StatementType,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.data.providers.tushare import (
    TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS,
)
from ashare_decision_engine.storage.fundamental_dictionary import (
    FundamentalMetricDictionaryIntegrityError,
    FundamentalMetricDictionaryWriteConflictError,
    canonical_fundamental_metric_dictionary_bytes,
    fundamental_metric_dictionary_reference,
    load_fundamental_metric_dictionary,
    publish_fundamental_metric_dictionary,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

PROFILE = "industrial-balance-core.v1"


def _dictionary() -> FundamentalMetricDictionary:
    source_columns = tuple(sorted((*TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS, "total_assets")))
    schema_version = "tushare.balancesheet.source.v1"
    projection = FundamentalSourceProjection(
        statement_type=StatementType.BALANCE_SHEET,
        comp_type="1",
        source_endpoint="balancesheet",
        source_schema_version=schema_version,
        source_columns=source_columns,
        nullable_columns=("total_assets",),
        metric_fields=("total_assets",),
        source_schema_fingerprint=schema_fingerprint(
            provider="tushare",
            dataset=DatasetName.FUNDAMENTAL_PIT,
            source_schema_version=schema_version,
            columns=source_columns,
        ),
    )
    profile = FundamentalMetricProfile(
        profile_id=PROFILE,
        comp_type="1",
        statement_types=(StatementType.BALANCE_SHEET,),
        filing_types=(FilingType.FY,),
        consolidation_scopes=(ConsolidationScope.CONSOLIDATED,),
    )
    definition = FundamentalMetricDefinition(
        statement_type=StatementType.BALANCE_SHEET,
        comp_type="1",
        source_field="total_assets",
        metric="total_assets",
        unit=FundamentalUnit.CURRENCY,
        currency="CNY",
        period_basis=PeriodBasis.INSTANT,
        source_scale=Decimal("1"),
        required_for_profiles=(PROFILE,),
    )
    return FundamentalMetricDictionary.build(
        dictionary_version="tushare-industrial-core.v1",
        provider="tushare",
        effective_from=date(2000, 1, 1),
        effective_to=None,
        source_projections=(projection,),
        profiles=(profile,),
        definitions=(definition,),
    )


def _write_reference(
    root: Path, payload: bytes, dictionary: FundamentalMetricDictionary
) -> ManifestRef:
    digest = hashlib.sha256(payload).hexdigest()
    reference = ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "fundamental-metric-dictionaries",
            f"provider={dictionary.provider}",
            f"dictionary_version={dictionary.dictionary_version}",
            f"dictionary_sha256={digest}",
            "dictionary.json",
        ).as_posix(),
        sha256=digest,
    )
    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return reference


def test_dictionary_publication_roundtrips_and_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "silver"
    root.mkdir()
    dictionary = _dictionary()

    first = publish_fundamental_metric_dictionary(root, dictionary)
    second = publish_fundamental_metric_dictionary(root, dictionary)
    loaded = load_fundamental_metric_dictionary(root, first.reference)

    assert first.created is True
    assert second.created is False
    assert second.reference == first.reference
    assert loaded.dictionary == dictionary
    assert loaded.reference == first.reference
    assert loaded.path == first.path
    assert first.path.read_bytes() == canonical_fundamental_metric_dictionary_bytes(dictionary)
    assert first.reference == fundamental_metric_dictionary_reference(dictionary)


def test_loader_rejects_wrong_hash_and_noncanonical_path(tmp_path: Path) -> None:
    root = tmp_path / "silver"
    root.mkdir()
    published = publish_fundamental_metric_dictionary(root, _dictionary())

    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="checksum"):
        load_fundamental_metric_dictionary(
            root,
            published.reference.model_copy(update={"sha256": "0" * 64}),
        )

    wrong_path = published.reference.model_copy(
        update={
            "path": published.reference.path.replace(
                "dictionary_version=tushare-industrial-core.v1",
                "dictionary_version=spliced.v1",
            )
        }
    )
    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="does not exist"):
        load_fundamental_metric_dictionary(root, wrong_path)


def test_loader_rejects_noncanonical_json_and_duplicate_keys(tmp_path: Path) -> None:
    root = tmp_path / "silver"
    root.mkdir()
    dictionary = _dictionary()
    canonical = canonical_fundamental_metric_dictionary_bytes(dictionary)
    noncanonical = json.dumps(json.loads(canonical), indent=2).encode()
    noncanonical_ref = _write_reference(root, noncanonical, dictionary)
    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="not canonical"):
        load_fundamental_metric_dictionary(root, noncanonical_ref)

    duplicate = canonical.replace(
        b'{"definitions":',
        b'{"format_version":"fundamental-metric-dictionary.v1","definitions":',
        1,
    )
    duplicate_ref = _write_reference(root, duplicate, dictionary)
    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="duplicate JSON key"):
        load_fundamental_metric_dictionary(root, duplicate_ref)


def test_loader_rejects_a_self_hashed_body_with_stale_semantic_fingerprint(
    tmp_path: Path,
) -> None:
    root = tmp_path / "silver"
    root.mkdir()
    dictionary = _dictionary()
    body = json.loads(canonical_fundamental_metric_dictionary_bytes(dictionary))
    body["effective_from"] = "2001-01-01"
    payload = json.dumps(
        body,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    reference = _write_reference(root, payload, dictionary)

    with pytest.raises(
        FundamentalMetricDictionaryIntegrityError,
        match="dictionary_fingerprint",
    ):
        load_fundamental_metric_dictionary(root, reference)


def test_existing_wrong_bytes_and_symlinked_paths_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "silver"
    root.mkdir()
    dictionary = _dictionary()
    reference = fundamental_metric_dictionary_reference(dictionary)
    target = root.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"wrong")
    with pytest.raises(FundamentalMetricDictionaryWriteConflictError, match="differs"):
        publish_fundamental_metric_dictionary(root, dictionary)

    symlink_root = tmp_path / "symlink-root"
    symlink_root.symlink_to(root, target_is_directory=True)
    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="symbolic link"):
        load_fundamental_metric_dictionary(symlink_root, reference)

    clean_root = tmp_path / "clean-silver"
    clean_root.mkdir()
    linked_target = clean_root.joinpath(*PurePosixPath(reference.path).parts)
    linked_target.parent.mkdir(parents=True)
    linked_target.symlink_to(target)
    with pytest.raises(FundamentalMetricDictionaryIntegrityError, match="symbolic link"):
        load_fundamental_metric_dictionary(clean_root, reference)
