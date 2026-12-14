"""Month-end market proxy for the archived nonfinancial main-board universe."""

from __future__ import annotations

import json
from datetime import date
from decimal import Context, localcontext
from pathlib import Path
from typing import Any

import duckdb
from joint_panel import DATABASE, PEER, SECTOR, START

from ashare_decision_engine.backtest.macro_context import Valuation
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

_LAST = date(2024, 2, 29)

# As in the joint study, use ordinary-share amounts from the review panel,
# never the industry's percentile ranks in diagnostics.csv. Separately require
# dated parent equity and earnings for this issuer and year. They validate the
# filing clocks, not the exact proxy amounts adjusted for capital changes.
_MONTHS = """
WITH panel AS (
    SELECT review::date AS d, code, tape, industry, fiscal_year::int AS fy,
           price::decimal(18,6) * ordinary_shares::decimal(20,6) AS cap,
           book::decimal(32,7) AS equity, ordinary_profit::decimal(32,7) AS profit,
           bp::double AS bp, ep::double AS ep, bp_grade, profit_evidence_grade,
           profit_publication::date AS published, profit_first::date AS usable
    FROM read_csv_auto(?, all_varchar=true)
    WHERE review::date BETWEEN ? AND ?
), sectors AS (
    SELECT review::date AS d, code, industry
    FROM read_csv_auto(?, all_varchar=true)
    WHERE review::date BETWEEN ? AND ? AND industry_usable::boolean
), universe AS (
    SELECT p.*, u.quote_date, (u.payload->>'industry_publication')::date AS industry_date
    FROM panel p JOIN sectors USING (d,code,industry)
    JOIN dev.top800 u ON u.review=p.d AND u.security_id=p.code AND u.csmar_id=p.tape
                     AND u.industry=p.industry
    WHERE regexp_full_match(p.code, '(00|60)[0-9]{4}') AND NOT starts_with(p.industry,'J')
), revisions AS (
    SELECT csmar_id AS code, year(fiscal_period) AS fy, first_usable_close AS available, field,
           count(*)=count(value_cny) AND count(DISTINCT value_cny)=1 AS supported
    FROM dev.statement_versions
    WHERE field IN ('A003100000','B002000101') AND review_only IS NULL
      AND evidence_type <> 'correction_before' AND first_usable_close <= ?
      AND month(fiscal_period)=12 AND day(fiscal_period)=31 AND fiscal_period<publication_date
      AND (publication_date<first_usable_close OR
           (publication_date=first_usable_close AND verified_release_time<TIME '15:00'))
    GROUP BY code, fy, available, field
), dated AS (
    SELECT p.*, b.supported AND e.supported AS has_evidence,
           bp IS NOT NULL AND ep IS NOT NULL AND equity>0 AND cap>0 AND profit IS NOT NULL
           AND d-make_date(p.fy,12,31) BETWEEN 1 AND 550
           AND make_date(p.fy,12,31)<published AND published<usable AND usable<=d
           AND industry_date<=d AND quote_date=d AS available
    FROM universe p
    ASOF LEFT JOIN (SELECT * FROM revisions WHERE field='A003100000') b
      ON p.code=b.code AND p.fy=b.fy AND p.d>=b.available
    ASOF LEFT JOIN (SELECT * FROM revisions WHERE field='B002000101') e
      ON p.code=e.code AND p.fy=e.fy AND p.d>=e.available
), checked AS (
    SELECT *, available AND has_evidence AS eligible FROM dated
)
SELECT d,count(*),count(DISTINCT code),
       countif(code<>tape OR quote_date>d OR industry_date>d OR published>d OR usable>d
               OR (available AND (NOT isfinite(bp) OR NOT isfinite(ep)
                   OR abs(equity/cap-bp)>1e-7 OR abs(profit/cap-ep)>1e-7))),
       count(*) FILTER(available), count(*) FILTER(eligible),
       sum(profit) FILTER(eligible), sum(equity) FILTER(eligible), sum(cap) FILTER(eligible),
       count(*) FILTER(eligible AND profit<0), count(*) FILTER(eligible AND bp_grade='proxy'),
       count(*) FILTER(eligible AND profit_evidence_grade='reference')
FROM checked GROUP BY d ORDER BY d
"""


def _aggregate(
    db: duckdb.DuckDBPyConnection, peer: Path, sector: Path
) -> tuple[dict[date, Valuation], dict[str, Any]]:
    rows = db.execute(
        _MONTHS, [str(peer), START, _LAST, str(sector), START, _LAST, _LAST]
    ).fetchall()
    values = {}
    coverage = {}
    for day, total, unique, invalid, usable, n, income, book, cap, losses, proxy, ref in rows:
        if invalid or unique != total or not n:
            raise ValueError(f"invalid, duplicate or empty valuation cross-section on {day}")
        with localcontext(Context(prec=38)):
            values[day] = Valuation(float(income / cap), float(book / cap), n)
        coverage[day.isoformat()] = {
            "universe": total,
            "missing_or_stale": total - usable,
            "missing_version": usable - n,
            "included": n,
            "losses": losses,
            "proxy_book": proxy,
            "reference_profit": ref,
        }
    return values, coverage


def load_valuation(folder: Path, database: Path) -> tuple[dict[date, Valuation], dict[str, Any]]:
    """Use the same read-only database already SHA-verified by regime_inputs.load_inputs."""
    require_sha256(folder.name, field_name="joint report")
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != folder.name:
        raise ValueError("joint valuation manifest mismatch")
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or canonical_json_bytes(manifest) != raw
        or manifest.get("development_only") is not True
        or manifest.get("policy") != "main-board-value-quality.v1"
        or manifest.get("as_of") != "2024-03-29T15:00:00+08:00"
    ):
        raise ValueError("unexpected joint valuation scope")
    root = database.parent.parent
    files = [root / PEER, root / SECTOR]

    def stamps() -> list[tuple[int, int, int]]:
        return [(s.st_ino, s.st_size, s.st_mtime_ns) for s in (p.stat() for p in files)]

    before = stamps()
    for file in files:
        _, payload = read_regular_file_without_symlinks(file)
        if sha256_bytes(payload) != manifest["sha256"][str(file.relative_to(root))]:
            raise ValueError(f"valuation panel digest mismatch: {file.name}")
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        values, coverage = _aggregate(db, *files)
    if stamps() != before:
        raise ValueError("valuation panels changed during execution")
    if (
        len(values) != 119
        or min(values) != START
        or max(values) != _LAST
        or sum(v["universe"] for v in coverage.values()) != 84048
    ):
        raise ValueError("incomplete joint valuation panel")
    return values, {
        "version": "main-board-aggregate.v1",
        "joint_report": folder.name,
        "input_sha256": {k: manifest["sha256"][k] for k in (DATABASE, PEER, SECTOR)},
        "sources": ["dev.top800", "dev.statement_versions", PEER, SECTOR],
        "scope": "Month-end top 800, nonfinancial 00/60 main-board subset, positive ordinary book, common matched coverage. Includes proxies and vendor-dated candidates.",
        "earnings_yield": "sum(ordinary_profit including losses) / sum(price * ordinary_shares)",
        "book_yield": "sum(book) / sum(price * ordinary_shares)",
        "coverage": coverage,
    }
