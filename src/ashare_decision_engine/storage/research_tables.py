"""Read-only research views over a single verified receipt. No implicit cross-run joins."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pyarrow as pa

from ashare_decision_engine.storage.restricted_duckdb import open_restricted_connection

MONTH_FIELDS = (
    "close_cny",
    "pe_ttm",
    "pb_mrq",
    "ps_ttm",
    "total_market_cap_cny",
    "turnover_pct",
    "pb",
)
_MONTH_SCHEMA = pa.schema(
    [
        ("receipt_sha256", pa.string()),
        ("trade_date", pa.date32()),
        ("available_at", pa.timestamp("us", tz="UTC")),
        ("symbol", pa.string()),
        ("board", pa.string()),
        ("universe_provider", pa.string()),
        ("status", pa.string()),
        ("policy_use_authorized", pa.bool_()),
        *(
            pair
            for field in MONTH_FIELDS
            for pair in ((field, pa.decimal128(38, 12)), (field + "_provider", pa.string()))
        ),
    ]
)
_ORDER = {
    "monthly_values": "symbol",
    "metrics": 'symbol, "field", provider',
    "attempts": "observed_at, provider",
    "calendar": "calendar_date, provider",
    "universe": "symbol",
    "disclosures": "ALL",
    "quality": "ALL",
}


def monthly_values(universe: pa.Table, metrics: pa.Table) -> pa.Table:
    """Keep all trading stocks, including those without valuations. Never fill from another run."""
    if not universe.num_rows:
        return _MONTH_SCHEMA.empty_table()
    with open_restricted_connection() as db:
        db.register("stocks", universe)
        db.register("observations", metrics)
        if db.execute("""
            SELECT 1 FROM observations GROUP BY symbol, "field" HAVING count(*) > 1
            UNION ALL
            SELECT 1 FROM stocks GROUP BY symbol HAVING count(*) > 1
            LIMIT 1
        """).fetchone():
            raise ValueError("ambiguous monthly metric or stock")
        # Names come only from the fixed projection, never from market text or user input.
        fields = ",".join(
            f"""max(m.{column}) FILTER (WHERE m."field" = '{field}') AS "{field}{suffix}" """
            for field in MONTH_FIELDS
            for column, suffix in (('"value"', ""), ("provider", "_provider"))
        )
        table = db.execute(f"""
            SELECT s.receipt_sha256, s.trade_date, s.available_at, s.symbol, s.board,s.provider AS universe_provider,s.status,s.policy_use_authorized, {fields}
            FROM stocks s LEFT JOIN observations m
              USING (receipt_sha256,trade_date,symbol,available_at)
            WHERE s.is_trading
            GROUP BY s.receipt_sha256,s.trade_date,s.available_at,s.symbol,s.board,s.provider,s.status,s.policy_use_authorized
            ORDER BY s.symbol
        """).to_arrow_table()
    return table.cast(_MONTH_SCHEMA, safe=True)


def select_rows(
    tables: dict[str, pa.Table],
    name: str,
    *,
    as_of: datetime,
    symbol: str | None = None,
    field: str | None = None,
    board: str | None = None,
    limit: int = 100,
) -> tuple[int, pa.Table]:
    """Return a deterministic bounded slice and the untruncated matching count."""
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if (
        name not in _ORDER
        or name not in tables
        or type(limit) is not int
        or not 1 <= limit <= 10000
    ):
        raise ValueError("unknown table or invalid limit")
    table = tables[name]
    filters = ["available_at <= ?"]
    args: list[object] = [as_of.astimezone(UTC)]
    if symbol is not None and not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
        raise ValueError("invalid symbol")
    if board is not None and board not in ("main", "chiNext", "star"):
        raise ValueError("invalid board")
    for key, item in (("symbol", symbol), ("field", field), ("board", board)):
        if item is None:
            continue
        if key not in table.column_names:
            raise ValueError("filter unavailable for selected table")
        filters.append(f'"{key}" = ?')
        args.append(item)
    where = " AND ".join(filters)
    with open_restricted_connection() as db:
        db.register("selected_data", table)
        count = db.execute(f"SELECT count(*) FROM selected_data WHERE {where}", args).fetchone()
        if count is None:
            raise ValueError("no query result")
        result = db.execute(
            f"SELECT * FROM selected_data WHERE {where} ORDER BY {_ORDER[name]} LIMIT ?",
            [*args, limit],
        ).to_arrow_table()
    return int(count[0]), result
