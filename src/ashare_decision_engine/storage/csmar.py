"""Transactional, source-preserving CSMAR research observations in PostgreSQL."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.csmar import PROFILE, csv_rows, observations, quality_summary
from ashare_decision_engine.data.providers.csmar import FIELDS, validate_scope

COLUMNS = (
    "symbol",
    "trade_date",
    "open_cny",
    "high_cny",
    "low_cny",
    "close_cny",
    "volume_shares",
    "amount_cny",
)

DDL = """
CREATE SCHEMA IF NOT EXISTS csmar;
CREATE TABLE IF NOT EXISTS csmar.import_batch (
    batch_id text PRIMARY KEY CHECK (batch_id ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'csmar.TRD_Dalyr.research-observation.v1'),
    source_format text NOT NULL CHECK (source_format IN ('csv', 'api_json')),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 16777216),
    observed_at timestamptz NOT NULL,
    request_metadata jsonb NOT NULL,
    quality jsonb NOT NULL,
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 200000),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
CREATE TABLE IF NOT EXISTS csmar.daily_observation (
    batch_id text NOT NULL REFERENCES csmar.import_batch(batch_id),
    symbol text NOT NULL CHECK (symbol ~ '^[0-9]{6}\\.(SH|SZ)$'),
    trade_date date NOT NULL,
    open_cny numeric(24,6) NOT NULL,
    high_cny numeric(24,6) NOT NULL,
    low_cny numeric(24,6) NOT NULL CHECK (low_cny > 0),
    close_cny numeric(24,6) NOT NULL,
    volume_shares numeric(24,0) NOT NULL CHECK (volume_shares >= 0),
    amount_cny numeric(24,6) NOT NULL CHECK (amount_cny >= 0),
    PRIMARY KEY (batch_id, symbol, trade_date),
    CHECK (low_cny <= open_cny AND low_cny <= close_cny AND high_cny >= open_cny AND high_cny >= close_cny)
);
CREATE INDEX IF NOT EXISTS daily_observation_symbol_date ON csmar.daily_observation (symbol, trade_date);
CREATE TABLE IF NOT EXISTS csmar.daily_file (
    source_sha256 text PRIMARY KEY CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'csmar.TRD_Dalyr.file.v1'),
    observed_at timestamptz NOT NULL,
    byte_count bigint NOT NULL CHECK (byte_count BETWEEN 1 AND 2147483648),
    part_count integer NOT NULL CHECK (part_count > 0),
    row_count integer NOT NULL CHECK (row_count > 0),
    excluded_count integer NOT NULL CHECK (excluded_count >= 0 AND excluded_count < row_count),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
CREATE TABLE IF NOT EXISTS csmar.daily_file_part (
    source_sha256 text NOT NULL REFERENCES csmar.daily_file DEFERRABLE INITIALLY DEFERRED,
    part_no integer NOT NULL CHECK (part_no >= 0),
    batch_id text REFERENCES csmar.import_batch,
    original_bytes bytea CHECK (octet_length(original_bytes) BETWEEN 1 AND 8388608),
    PRIMARY KEY (source_sha256, part_no),
    CHECK (batch_id IS NOT NULL OR original_bytes IS NOT NULL)
);
"""


def initialize(connection: Any) -> None:
    with connection.transaction():
        connection.execute(DDL)


def _json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _identity(source: bytes, source_format: str, metadata: dict[str, Any]) -> str:
    # Exact reimports retain the first observation clock; changed source/request => new batch.
    return hashlib.sha256(
        _json(
            {
                "profile": PROFILE,
                "format": source_format,
                "source_sha256": hashlib.sha256(source).hexdigest(),
                "request": metadata,
            }
        )
    ).hexdigest()


def _rows(source: bytes, source_format: str) -> list[dict[str, Any]]:
    if not 0 < len(source) <= 16_777_216:
        raise ValueError("source exceeds intake byte budget")
    if source_format == "csv":
        return csv_rows(source)[1]
    if source_format != "api_json":
        raise ValueError("unknown source format")
    value = json.loads(source)
    if (
        not isinstance(value, list)
        or not 0 < len(value) <= 31
        or not all(isinstance(r, dict) for r in value)
    ):
        raise ValueError("invalid API source rows")
    return value


def _validate_scope(
    native: list[dict[str, Any]], source_format: str, metadata: dict[str, Any]
) -> None:
    if source_format == "csv":
        if metadata:
            raise ValueError("CSV request metadata must be empty")
        return
    if set(metadata) != {"symbol", "start", "end"} or not all(
        isinstance(v, str) for v in metadata.values()
    ):
        raise ValueError("API request metadata must contain only symbol/start/end strings")
    start, end = date.fromisoformat(metadata["start"]), date.fromisoformat(metadata["end"])
    code = validate_scope(metadata["symbol"], start, end)
    for row in native:
        if (
            set(row) != set(FIELDS)
            or str(row["Stkcd"]).zfill(6) != code
            or not start <= date.fromisoformat(str(row["Trddt"])) <= end
        ):
            raise ValueError("API source rows do not match request scope/schema")


def publish(
    connection: Any, source: bytes, source_format: str, metadata: dict[str, Any]
) -> dict[str, Any]:
    with connection.transaction():
        batch_id = _stage_batch(connection, source, source_format, metadata)
        return replay(connection, batch_id)


def _stage_batch(
    connection: Any, source: bytes, source_format: str, metadata: dict[str, Any]
) -> str:
    """Stage an exact batch. The enclosing publisher must verify replay before commit."""
    from psycopg.types.json import Jsonb

    native = _rows(source, source_format)
    _validate_scope(native, source_format, metadata)
    now = datetime.now(UTC)
    mapped = observations(native, observed_date=now.astimezone(ZoneInfo("Asia/Shanghai")).date())
    quality = quality_summary(native, mapped)
    batch_id = _identity(source, source_format, metadata)
    inserted = connection.execute(
        """INSERT INTO csmar.import_batch
           (batch_id, profile, source_format, source_sha256, source_bytes, observed_at,
            request_metadata, quality, row_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (batch_id) DO NOTHING RETURNING batch_id""",
        (
            batch_id,
            PROFILE,
            source_format,
            hashlib.sha256(source).hexdigest(),
            source,
            now,
            Jsonb(metadata),
            Jsonb(quality),
            len(mapped),
        ),
    ).fetchone()
    if inserted:
        with (
            connection.cursor() as cursor,
            cursor.copy(
                """COPY csmar.daily_observation
               (batch_id, symbol, trade_date, open_cny, high_cny, low_cny, close_cny,
                volume_shares, amount_cny) FROM STDIN"""
            ) as writer,
        ):
            for row in mapped:
                writer.write_row((batch_id, *(row[column] for column in COLUMNS)))
    return batch_id


def import_csv(connection: Any, path: Path) -> dict[str, Any]:
    from ashare_decision_engine.storage._decision_snapshot_io import (
        read_regular_file_without_symlinks,
    )

    if path.stat().st_size > 16_777_216:
        raise ValueError("CSV exceeds intake byte budget")
    _, source = read_regular_file_without_symlinks(path)
    return publish(connection, source, "csv", {})


def import_api_rows(
    connection: Any, rows: list[dict[str, Any]], metadata: dict[str, Any]
) -> dict[str, Any]:
    return publish(connection, _json(rows), "api_json", metadata)


def replay(connection: Any, batch_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{64}", batch_id):
        raise ValueError("invalid batch ID")
    record = connection.execute(
        "SELECT profile,source_format,source_sha256,source_bytes,observed_at,request_metadata,quality,row_count,policy_use_authorized FROM csmar.import_batch WHERE batch_id=%s",
        (batch_id,),
    ).fetchone()
    if not record:
        raise ValueError("batch not found")
    profile, source_format, sha, raw, observed_at, metadata, quality, count, authorized = record
    source = bytes(raw)
    if (
        profile != PROFILE
        or authorized is not False
        or hashlib.sha256(source).hexdigest() != sha
        or _identity(source, source_format, metadata) != batch_id
    ):
        raise ValueError("stored source identity mismatch")
    if observed_at > datetime.now(UTC):
        raise ValueError("future observation clock")
    native = _rows(source, source_format)
    _validate_scope(native, source_format, metadata)
    mapped = observations(
        native, observed_date=observed_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
    )
    rebuilt = quality_summary(native, mapped)
    actual = connection.execute(
        "SELECT symbol,trade_date,open_cny,high_cny,low_cny,close_cny,volume_shares,amount_cny FROM csmar.daily_observation WHERE batch_id=%s ORDER BY symbol,trade_date",
        (batch_id,),
    ).fetchall()
    if (
        actual != [tuple(row[column] for column in COLUMNS) for row in mapped]
        or count != len(mapped)
        or quality != rebuilt
    ):
        raise ValueError("stored observations or quality do not replay")
    return {
        "batch_id": batch_id,
        "database": "PostgreSQL",
        "replay_verified": True,
        "observed_at": observed_at.isoformat(),
        **rebuilt,
    }
