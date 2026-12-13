"""Immutable public research storage with a separate, publish-last PostgreSQL index."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ashare_decision_engine.storage import public_research, quote_review
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
    strict_json_object,
    utc_text,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.research_index import IndexEntry, ResearchIndex
from ashare_decision_engine.storage.research_projection import SCHEMAS, project
from ashare_decision_engine.storage.research_tables import monthly_values, select_rows

_VERSION = "public-research-warehouse.v1"
_BASE = Path("public-research") / "v1"
_INPUTS = ("public-quotes", "public-research")


class ResearchUnavailable(ValueError):
    """A safe explanation for an unavailable point-in-time selection."""


def _decode(raw: bytes, source: str, digest: str) -> dict[str, Any]:
    if sha256_bytes(raw) != digest:
        raise ValueError("evidence digest mismatch")
    if source == "public-quotes":
        return quote_review.verify_receipt(raw)
    if source == "public-research":
        return public_research.verify_receipt(raw)
    raise ValueError("unrecognized receipt family")


def _project(report: dict[str, Any], digest: str) -> dict[str, pa.Table]:
    tables = project(report, digest)
    if report.get("kind") == "month":
        tables["monthly_values"] = monthly_values(tables["universe"], tables["metrics"])
    return tables


def _paths(layout: LakeLayout, digest: str, kind: str) -> dict[str, Path]:
    require_sha256(digest, field_name="receipt")
    version = _BASE / f"sha256={digest}"
    silver = layout.silver / version
    paths = {
        "evidence": layout.bronze / version / "receipt.json",
        "manifest": silver / "manifest.json",
        **{name: silver / f"{name}.parquet" for name in SCHEMAS},
    }
    if kind == "month":
        paths["monthly_values"] = layout.gold / version / "monthly_values.parquet"
    return paths


def _descriptor(layout: LakeLayout, path: Path, raw: bytes, rows: int) -> dict[str, Any]:
    return {
        "path": path.relative_to(layout.root).as_posix(),
        "sha256": sha256_bytes(raw),
        "size_bytes": len(raw),
        "rows": rows,
    }


def _parquet(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="zstd", version="2.6", row_group_size=65536)
    return bytes(sink.getvalue())


def _entry(report: dict[str, Any], digest: str, manifest_sha: str) -> IndexEntry:
    kind = report.get("kind", "quote")
    scope = report["month"] if kind == "month" else f"{report['symbol']}@{report['trade_date']}"
    return IndexEntry(
        digest,
        manifest_sha,
        kind,
        scope,
        datetime.fromisoformat(report["decision_time"]),
        report["status"],
    )


def describe(entry: IndexEntry) -> dict[str, Any]:
    return {
        **asdict(entry),
        "decision_time": utc_text(entry.decision_time),
        "policy_use_authorized": False,
    }


def _manifest(report: dict[str, Any], files: dict[str, Any]) -> bytes:
    return canonical_json_bytes(
        {
            "format": _VERSION,
            "kind": report.get("kind", "quote"),
            "policy": report["policy"],
            "trade_date": report["trade_date"],
            "status": report["status"],
            "decision_time": report["decision_time"],
            "policy_use_authorized": False,
            "files": files,
        }
    )


def _verified_files(layout: LakeLayout, entry: IndexEntry) -> tuple[bytes, dict[str, bytes]]:
    """Hash the pinned bytes before parsing Parquet. Do not follow paths from a manifest."""
    digest = entry.receipt_sha256
    paths = _paths(layout, digest, entry.kind)
    _, raw = read_regular_file_without_symlinks(paths["manifest"])
    if sha256_bytes(raw) != entry.manifest_sha256:
        raise ValueError("manifest digest mismatch")
    manifest: dict[str, Any] = strict_json_object(raw)
    payloads = {}
    if set(manifest["files"]) != paths.keys() - {"manifest"}:
        raise ValueError("incomplete research manifest")
    for name, descriptor in manifest["files"].items():
        _, payload = read_regular_file_without_symlinks(paths[name])
        if descriptor != _descriptor(layout, paths[name], payload, descriptor["rows"]):
            raise ValueError("analytical file digest, path or row count mismatch")
        payloads[name] = payload
    if sha256_bytes(payloads["evidence"]) != digest:
        raise ValueError("evidence digest mismatch")
    return raw, payloads


def _verified_tables(layout: LakeLayout, entry: IndexEntry) -> dict[str, pa.Table]:
    """Recheck the pinned evidence, including the complete Silver and Gold projection."""
    digest = entry.receipt_sha256
    paths = _paths(layout, digest, entry.kind)
    raw, payloads = _verified_files(layout, entry)
    bronze = payloads["evidence"]
    source = "public-quotes" if entry.kind == "quote" else "public-research"
    report = _decode(bronze, source, digest)
    if _entry(report, digest, entry.manifest_sha256) != entry:
        raise ValueError("registry does not match evidence")
    files = {"evidence": _descriptor(layout, paths["evidence"], bronze, 1)}
    verified = {}
    for name, expected in _project(report, digest).items():
        data = payloads[name]
        files[name] = _descriptor(layout, paths[name], data, expected.num_rows)
        actual = pq.ParquetFile(pa.BufferReader(data)).read(use_threads=False)
        if not actual.equals(expected, check_metadata=True):
            raise ValueError("analytical table did not replay")
        verified[name] = actual
    if raw != _manifest(report, files):
        raise ValueError("manifest and research projection disagree")
    return verified


def _discover(layout: LakeLayout, receipt: str | None) -> dict[str, Path]:
    if receipt is not None:
        require_sha256(receipt, field_name="receipt")
    found = {}
    for group in _INPUTS:
        directory = layout.reports / group
        if directory.is_symlink() or layout.reports.is_symlink():
            raise ValueError("unsafe receipt directory")
        if not directory.exists():
            continue
        resolve_existing_root(directory)
        for path in directory.glob(f"{receipt or '*'}.json"):
            require_sha256(path.stem, field_name="receipt")
            if path.stem in found:
                raise ValueError("duplicated receipt identity")
            found[path.stem] = path
    if receipt is not None and not found:
        raise ValueError("requested receipt missing")
    return found


def _publish(
    layout: LakeLayout, index: ResearchIndex, source: Path, prior: IndexEntry | None
) -> tuple[IndexEntry, bool]:
    digest = source.stem
    _, raw = read_regular_file_without_symlinks(source)
    if prior is not None:
        if sha256_bytes(raw) != digest or (source.parent.name == "public-quotes") != (
            prior.kind == "quote"
        ):
            raise ValueError("registered receipt source changed")
        # Already verified on registration. Recheck all physical bytes without
        # regenerating historical tables during incremental synchronization.
        _verified_files(layout, prior)
        return prior, False
    report = _decode(raw, source.parent.name, digest)
    paths = _paths(layout, digest, report.get("kind", "quote"))
    root = resolve_existing_root(layout.root)
    files = {}

    def publish(key: str, payload: bytes, rows: int) -> None:
        publish_immutable_bytes(root=root, target=paths[key], payload=payload)
        files[key] = _descriptor(layout, paths[key], payload, rows)

    publish("evidence", raw, 1)
    for name, table in _project(report, digest).items():
        publish(name, _parquet(table), table.num_rows)
    manifest = _manifest(report, files)
    publish_immutable_bytes(root=root, target=paths["manifest"], payload=manifest)
    entry = _entry(report, digest, sha256_bytes(manifest))
    # A crash before commit may leave matching immutable files. No reader can see
    # the run through the warehouse until every file has replayed successfully.
    _verified_tables(layout, entry)
    return entry, index.register(entry)


def sync(layout: LakeLayout, receipt: str | None = None) -> dict[str, Any]:
    """Import local JSON only. Each receipt is an independent commit and retry unit."""
    index = ResearchIndex(layout)
    inputs = _discover(layout, receipt)
    prior = {e.receipt_sha256: e for e in index.list_entries()}
    added: list[str] = []
    retained: list[str] = []
    failed = []
    for digest, path in sorted(inputs.items()):
        try:
            entry, created = _publish(layout, index, path, prior.get(digest))
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            failed.append(digest)
            continue
        (added if created else retained).append(entry.receipt_sha256)
    return {
        "created": added,
        "unchanged": retained,
        "failed": failed,
        "policy_use_authorized": False,
    }


def verify(layout: LakeLayout, receipt: str | None = None) -> dict[str, Any]:
    """Check registered evidence even if the original reports have been moved offline."""
    index = ResearchIndex(layout)
    entries = [index.get(receipt)] if receipt is not None else index.list_entries()
    checked = []
    failed = []
    for entry in entries:
        try:
            tables = _verified_tables(layout, entry)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            failed.append(entry.receipt_sha256)
            continue
        checked.append(
            {
                **describe(entry),
                "row_counts": {k: t.num_rows for k, t in tables.items()},
                "quality_counts": dict(Counter(tables["quality"]["issue"].to_pylist())),
                "single_source_metrics": tables["metrics"]["single_source"].to_pylist().count(True),
                "providers": tables["attempts"]["provider"].to_pylist(),
            }
        )
    return {"verified": checked, "failed": failed, "policy_use_authorized": False}


def verified_review_at(
    layout: LakeLayout,
    *,
    as_of: datetime,
    receipt: str | None = None,
    kind: str | None = None,
    scope: str | None = None,
) -> tuple[IndexEntry, dict[str, pa.Table]]:
    """Pin and verify the complete review once, before any display or analysis filters."""
    cutoff = aware_utc(as_of, field_name="as_of")
    index = ResearchIndex(layout)
    if receipt is not None:
        if kind is not None or scope is not None:
            raise ValueError("choose exact receipt or scope")
        entry = index.get(receipt)
    else:
        if kind is None or scope is None:
            raise ValueError("missing scope")
        entries = index.list_entries(kind=kind, scope=scope, as_of=cutoff)
        if not entries:
            raise ResearchUnavailable("This scope has no available version at --as-of.")
        if len(entries) > 1 and entries[0].decision_time == entries[1].decision_time:
            raise ResearchUnavailable("This timestamp is ambiguous. Pin an exact --receipt.")
        entry = entries[0]
    if entry.decision_time > cutoff:
        raise ResearchUnavailable("The pinned receipt was not yet available at --as-of.")
    return entry, _verified_tables(layout, entry)


def read(
    layout: LakeLayout,
    table: str,
    *,
    as_of: datetime,
    receipt: str | None = None,
    kind: str | None = None,
    scope: str | None = None,
    symbol: str | None = None,
    field: str | None = None,
    board: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Pin one entire review. A newer failure must not resurrect an older success."""
    cutoff = aware_utc(as_of, field_name="as_of")
    entry, tables = verified_review_at(
        layout, as_of=cutoff, receipt=receipt, kind=kind, scope=scope
    )
    count, result = select_rows(
        tables, table, as_of=cutoff, symbol=symbol, field=field, board=board, limit=limit
    )
    return {
        **describe(entry),
        "as_of": utc_text(cutoff),
        "table": table,
        "sources": {r["provider"]: r["endpoint"] for r in tables["attempts"].to_pylist()},
        "matching": count,
        "truncated": count > result.num_rows,
        "rows": result.to_pylist(),
    }
