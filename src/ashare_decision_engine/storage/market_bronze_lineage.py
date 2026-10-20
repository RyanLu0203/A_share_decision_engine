"""Exact Bronze lineage verification for market-data artifact owners.

The verifier in this module is deliberately read-only.  It resolves every
``SourceRunLineage`` reference through the strict Bronze reader, then binds the
loaded artifact back to each owner that cited it.  Loading is de-duplicated,
but owner validation is not: two owners that cite the same bytes must both
describe those bytes exactly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.storage.bronze import (
    BronzeStorageError,
    LoadedBronzeResult,
    load_bronze_result,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef, SourceRunLineage


class MarketBronzeLineageError(ValueError):
    """Base error raised when market Bronze lineage cannot be verified."""


class MarketBronzeLineageIntegrityError(MarketBronzeLineageError):
    """Raised when referenced Bronze bytes do not prove an owner's lineage."""


@dataclass(frozen=True, slots=True)
class VerifiedMarketBronzeLineage:
    """Unique, byte-verified Bronze results in canonical reference order."""

    results: tuple[LoadedBronzeResult, ...]

    @property
    def by_reference(self) -> Mapping[ManifestRef, LoadedBronzeResult]:
        """Return an immutable lookup keyed by the exact manifest reference."""

        return MappingProxyType({result.reference: result for result in self.results})

    def get_by_reference(self, reference: ManifestRef) -> LoadedBronzeResult:
        """Return the verified result for ``reference`` or raise ``KeyError``."""

        if not isinstance(reference, ManifestRef):
            raise TypeError("reference must be a ManifestRef")
        try:
            return self.by_reference[reference]
        except KeyError:
            raise KeyError(
                f"Bronze manifest reference was not verified: {reference.path}@{reference.sha256}"
            ) from None


def verify_market_bronze_lineage(
    data_root: Path,
    *,
    dataset: DatasetName,
    owner_created_at: datetime,
    source_runs: tuple[SourceRunLineage, ...],
) -> VerifiedMarketBronzeLineage:
    """Verify exact Bronze artifacts and their binding to every lineage owner.

    A manifest reference is loaded at most once per call.  Every occurrence in
    ``source_runs`` is nevertheless compared with the loaded lineage, so a
    duplicated reference cannot hide a provider, run, request, or source-schema
    splice.  Bronze observations from after the owner's creation time are also
    rejected as causally impossible.
    """

    _validate_inputs(
        data_root=data_root,
        dataset=dataset,
        owner_created_at=owner_created_at,
        source_runs=source_runs,
    )
    owner_cutoff = owner_created_at.astimezone(UTC)
    loaded_by_reference: dict[ManifestRef, LoadedBronzeResult] = {}

    for owner in source_runs:
        reference = owner.source_manifest
        loaded = loaded_by_reference.get(reference)
        if loaded is None:
            try:
                loaded = load_bronze_result(data_root, reference)
            except (BronzeStorageError, OSError) as error:
                raise MarketBronzeLineageIntegrityError(
                    "Bronze source artifact failed exact verification: "
                    f"{reference.path}@{reference.sha256}: {error}"
                ) from error
            loaded_by_reference[reference] = loaded
        _verify_owner_binding(
            loaded=loaded,
            owner=owner,
            dataset=dataset,
            owner_cutoff=owner_cutoff,
        )

    ordered_references = sorted(
        loaded_by_reference,
        key=lambda reference: (reference.path, reference.sha256),
    )
    return VerifiedMarketBronzeLineage(
        results=tuple(loaded_by_reference[reference] for reference in ordered_references)
    )


def _validate_inputs(
    *,
    data_root: Path,
    dataset: DatasetName,
    owner_created_at: datetime,
    source_runs: tuple[SourceRunLineage, ...],
) -> None:
    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(dataset, DatasetName):
        raise TypeError("dataset must be a DatasetName")
    if not isinstance(owner_created_at, datetime):
        raise TypeError("owner_created_at must be a datetime")
    if owner_created_at.tzinfo is None or owner_created_at.utcoffset() is None:
        raise MarketBronzeLineageError("owner_created_at must be timezone-aware")
    if not isinstance(source_runs, tuple):
        raise TypeError("source_runs must be a tuple")
    if not source_runs:
        raise MarketBronzeLineageError("source_runs must contain at least one lineage owner")
    if any(not isinstance(owner, SourceRunLineage) for owner in source_runs):
        raise TypeError("source_runs must contain only SourceRunLineage values")


def _verify_owner_binding(
    *,
    loaded: LoadedBronzeResult,
    owner: SourceRunLineage,
    dataset: DatasetName,
    owner_cutoff: datetime,
) -> None:
    reference = owner.source_manifest
    if loaded.source_lineage != owner:
        raise MarketBronzeLineageIntegrityError(
            "Bronze source lineage does not exactly match its owner: "
            f"{reference.path}@{reference.sha256}"
        )
    if loaded.manifest.dataset is not dataset:
        raise MarketBronzeLineageIntegrityError(
            "Bronze dataset does not match its owner dataset: "
            f"expected {dataset.value}, got {loaded.manifest.dataset.value}"
        )
    if loaded.manifest.observed_at > owner_cutoff:
        raise MarketBronzeLineageIntegrityError(
            "Bronze observed_at is later than owner_created_at: "
            f"{loaded.manifest.observed_at.isoformat()} > {owner_cutoff.isoformat()}"
        )


__all__ = [
    "MarketBronzeLineageError",
    "MarketBronzeLineageIntegrityError",
    "VerifiedMarketBronzeLineage",
    "verify_market_bronze_lineage",
]
