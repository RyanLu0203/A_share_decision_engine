"""Atomic import and offline verification of a complete mixed-market TRD_Dalyr file."""

from __future__ import annotations

import hashlib
import io
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from ashare_decision_engine.data import csmar_file as csv
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    open_regular_file_without_symlinks,
    require_sha256,
    utc_text,
)
from ashare_decision_engine.storage.csmar import _identity, _stage_batch, replay


def import_file(connection: Any, path: Path) -> dict[str, Any]:
    """Only commit after rebuilding the file and every observation from PostgreSQL."""
    with open_regular_file_without_symlinks(path) as handle, connection.transaction():
        size = os.fstat(handle.fileno()).st_size
        if not 0 < size <= csv.MAX_FILE_BYTES:
            raise ValueError("CSV outside file byte budget")
        digest = hashlib.sha256()
        remaining = size
        while block := handle.read(min(remaining + 1, 1024 * 1024)):
            remaining -= len(block)
            if remaining < 0:
                raise ValueError("file grew during intake")
            digest.update(block)
        if remaining:
            raise ValueError("file truncated during intake")
        sha = digest.hexdigest()
        handle.seek(0)
        # A concurrent exact reimport must not stage a second set of parts.
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (sha,))
        if not connection.execute(
            "SELECT 1 FROM csmar.daily_file WHERE source_sha256 = %s", (sha,)
        ).fetchone():
            _stage_file(connection, handle, sha, size)
        return replay_file(connection, sha)


def _stage_file(connection: Any, handle: BinaryIO, sha: str, size: int) -> None:
    total = excluded = parts = 0
    for part in csv.csv_parts(handle):
        batch_id = _stage_batch(connection, part.selected, "csv", {}) if part.selected else None
        # An A-only batch already holds the exact bytes. Mixed and B-only parts also
        # keep the unfiltered original so replay can audit every exclusion.
        connection.execute(
            """INSERT INTO csmar.daily_file_part
               (source_sha256, part_no, batch_id, original_bytes) VALUES (%s,%s,%s,%s)""",
            (sha, parts, batch_id, part.raw if part.excluded_count else None),
        )
        total += part.row_count
        excluded += part.excluded_count
        parts += 1
    if total == excluded:
        raise ValueError("no supported A-share rows")
    clock = datetime.now(UTC)
    manifest = _manifest_digest(connection, sha, clock)
    connection.execute(
        """INSERT INTO csmar.daily_file
           (source_sha256, manifest_sha256, profile, observed_at, byte_count, part_count,
            row_count, excluded_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (sha, manifest, csv.PROFILE, clock, size, parts, total, excluded),
    )


def _manifest_digest(connection: Any, sha: str, clock: datetime) -> str:
    """Bind first-observation clocks separately from the reproducible source identity."""
    digest = hashlib.sha256(canonical_json_bytes([csv.PROFILE, sha, utc_text(clock)]))
    for index, batch_id, observed_at in connection.execute(
        """SELECT p.part_no, p.batch_id, b.observed_at
           FROM csmar.daily_file_part AS p LEFT JOIN csmar.import_batch AS b USING (batch_id)
           WHERE p.source_sha256 = %s ORDER BY p.part_no""",
        (sha,),
    ):
        if observed_at is not None and observed_at > clock:
            raise ValueError("batch observed after file import")
        timestamp = utc_text(observed_at) if observed_at is not None else None
        digest.update(canonical_json_bytes([index, batch_id, timestamp]))
    return digest.hexdigest()


def replay_file(connection: Any, sha: str) -> dict[str, Any]:
    """Verify a named research import. This is not a historical availability query."""
    require_sha256(sha, field_name="source_sha256")
    with connection.transaction():
        record = connection.execute(
            """SELECT profile, observed_at, byte_count, part_count, row_count, excluded_count,
                      policy_use_authorized, manifest_sha256
               FROM csmar.daily_file WHERE source_sha256 = %s""",
            (sha,),
        ).fetchone()
        if not record:
            raise ValueError("file not found")
        profile, clock, size, parts, total, excluded, authorized, manifest = record
        if profile != csv.PROFILE or authorized is not False or clock > datetime.now(UTC):
            raise ValueError("invalid file profile, policy or observation clock")
        if manifest != _manifest_digest(connection, sha, clock):
            raise ValueError("file lineage or observation clock changed")
        if _verify_parts(connection, sha) != (size, parts, total, excluded):
            raise ValueError("file manifest does not replay")
        stats = connection.execute(
            """SELECT count(*), count(DISTINCT (d.symbol, d.trade_date)),
                      count(DISTINCT d.symbol), count(DISTINCT d.trade_date),
                      min(d.trade_date), max(d.trade_date)
               FROM csmar.daily_file_part AS p
               JOIN csmar.daily_observation AS d USING (batch_id)
               WHERE p.source_sha256 = %s""",
            (sha,),
        ).fetchone()
        count, distinct_keys, symbols, days, start, end = stats
        if count != total - excluded or count != distinct_keys:
            raise ValueError("missing observations or duplicate symbol/date across file parts")
        return {
            "profile": profile,
            "source_sha256": sha,
            "manifest_sha256": manifest,
            "observed_at": clock.astimezone(UTC).isoformat(),
            "byte_count": size,
            "part_count": parts,
            "source_row_count": total,
            "excluded_b_share_count": excluded,
            "a_share_row_count": count,
            "symbol_count": symbols,
            "trade_date_count": days,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "status": "RESEARCH_ONLY_UNACCEPTED",
            "policy_use_authorized": False,
            "replay_verified": True,
        }


def _verify_parts(connection: Any, sha: str) -> tuple[int, int, int, int]:
    digest = hashlib.sha256()
    size = parts = total = excluded = 0
    header = b""
    previous: csv.CsvPart | None = None
    # Server-side cursor: never fetch all licensed bytes into client memory.
    with connection.cursor(name="verify_csmar_file") as cursor:
        cursor.itersize = 1
        cursor.execute(
            """SELECT p.part_no, p.batch_id, COALESCE(p.original_bytes, b.source_bytes),
                      p.original_bytes IS NOT NULL
               FROM csmar.daily_file_part AS p
               LEFT JOIN csmar.import_batch AS b USING (batch_id)
               WHERE p.source_sha256 = %s ORDER BY p.part_no""",
            (sha,),
        )
        for index, batch_id, raw, has_original in cursor:
            if index != parts or raw is None or len(raw) > csv.MAX_PART_BYTES:
                raise ValueError("invalid file part sequence")
            (part,) = csv.csv_parts(io.BytesIO(bytes(raw)))
            if previous is None:
                header = part.raw[: part.raw.index(b"\n") + 1]
                digest.update(header)
                size += len(header)
            else:
                _verify_boundary(previous, part, header)
            body = memoryview(part.raw)[len(header) :]
            digest.update(body)
            size += len(body)
            expected = _identity(part.selected, "csv", {}) if part.selected else None
            if batch_id != expected or has_original != bool(part.excluded_count):
                raise ValueError("file part selection does not replay")
            if batch_id:
                replay(connection, batch_id)
            parts += 1
            total += part.row_count
            excluded += part.excluded_count
            previous = part
    if digest.hexdigest() != sha:
        raise ValueError("original file hash does not replay")
    return size, parts, total, excluded


def _verify_boundary(previous: csv.CsvPart, part: csv.CsvPart, header: bytes) -> None:
    if not previous.raw.endswith(b"\n") or not part.raw.startswith(header):
        raise ValueError("invalid file part boundary or header")
    end = part.raw.find(b"\n", len(header))
    first_size = (end + 1 if end >= 0 else len(part.raw)) - len(header)
    if (
        previous.row_count < csv.MAX_PART_ROWS
        and len(previous.raw) + first_size <= csv.MAX_PART_BYTES
    ):
        raise ValueError("noncanonical file part boundary")
