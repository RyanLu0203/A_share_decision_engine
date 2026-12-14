"""Read the locally frozen development universe. No subsequent returns are selected."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Any

import duckdb
from joint_annual import History, annual_history

from ashare_decision_engine.backtest.joint_signals import HistoricalInput, choose, rank_month

PEER = "results/official_v2_full_universe_peer_valuation/stock_month_panel.csv.gz"
SECTOR = "results/official_v2_ev_best_evidence/valuation_and_peers.csv.gz"
DATABASE = "database/fin3083.duckdb"
START = date(2014, 4, 30)
END = date(2024, 3, 29)

_PANEL = """
WITH v AS (
 SELECT review::date AS day, code,tape,industry, fiscal_year::int as fy,
        price,ordinary_shares,book,bp,ordinary_profit,ep,profit_first::date AS first_profit,
        profit_publication::date AS pub_profit, bp_grade
 FROM read_csv_auto(?,all_varchar=true)
), i AS (
 SELECT review::date AS day,code,industry,industry_usable::boolean as admitted
 FROM read_csv_auto(?,all_varchar=true)
)
SELECT v.*, i.admitted, q.fields->>'cfo_cny' AS cfo, q.fields->>'accruals' AS accruals,
       q.fields->>'leverage' AS leverage, q.fields->'pit_quality_sources' AS clocks
FROM v JOIN i USING (day,code,industry)
JOIN dev.top800 u ON u.review=v.day AND u.security_id=v.code AND u.csmar_id=v.tape
JOIN audit.development_pit_quality q ON q.review=v.day AND q.security_id=v.code
WHERE left(v.code,2) IN ('00','60') AND i.admitted AND NOT starts_with(v.industry,'J')
ORDER BY v.day,v.code
"""


def _annual(
    history: History, code: str, fy: int, day: date
) -> tuple[date | None, dict[str, Decimal]]:
    for usable, values in reversed(history.get((code, fy), [])):
        if usable <= day:
            return usable, {k: v for k, v in values.items() if v is not None}
    return None, {}


def _convert(
    r: dict[str, Any], history: History, counts: Counter[str], *, archive_control: bool = False
) -> HistoricalInput | None:
    day, code, fy = r["day"], r["code"], r["fy"]
    if code != r["tape"] or not START <= day < END:
        raise ValueError("wrong historical identifier or date")
    if not fy:
        counts["missing_fy"] += 1
        return None
    clocks = json.loads(r["clocks"] or "{}")
    available = [day]  # Market cap, book and industry come from the frozen review-close panel.
    for key in ("first_profit", "pub_profit"):
        if r[key] is not None and r[key] > day:
            raise ValueError("future profit")

    def valid(key: str) -> bool:
        f = clocks.get(key)
        if not f or int(f["fiscal_year"]) != fy - int(key == "prior_assets"):
            return False
        first = date.fromisoformat(f["first_usable_close"])
        if (
            not date(int(f["fiscal_year"]), 12, 31)
            < date.fromisoformat(f["publication"])
            <= first
            <= day
        ):
            counts["invalid_clock." + key] += 1
            return False
        if not archive_control and f["kind"] == "correction_before":
            counts["reconstructed." + key] += 1
            return False
        available.append(first)
        return True

    proof = {k: valid(k) for k in ("assets", "prior_assets", "net_income", "liabilities", "cfo")}
    cfo = Decimal(r["cfo"]) if r["cfo"] and proof["cfo"] else None
    accruals = (
        Decimal(r["accruals"])
        if r["accruals"] and all(proof[k] for k in ("assets", "prior_assets", "net_income", "cfo"))
        else None
    )
    leverage = (
        Decimal(r["leverage"])
        if r["leverage"] and proof["assets"] and proof["liabilities"]
        else None
    )
    book = Decimal(r["book"]) if r["bp"] and r["book"] else None
    profit = (
        Decimal(r["ordinary_profit"])
        if r["ep"] and r["ordinary_profit"] and r["first_profit"]
        else None
    )
    cap = (
        Decimal(r["price"]) * Decimal(r["ordinary_shares"])
        if r["price"] and r["ordinary_shares"]
        else None
    )
    for amount, key in ((book, "bp"), (profit, "ep")):
        if amount is not None and (
            not cap or cap <= 0 or abs(amount / cap - Decimal(r[key])) > Decimal("1e-7")
        ):
            raise ValueError("inconsistent equity valuation")
    if r["bp_grade"] == "proxy":
        counts["proxy_bp"] += 1
    years = []
    for offset in range(3):
        stamp, values = _annual(history, code, fy - offset, day)
        if stamp:
            available.append(stamp)
        years.append(values)
    return HistoricalInput(
        day,
        code,
        r["industry"],
        fy,
        cap,
        book,
        profit,
        cfo,
        accruals,
        leverage,
        (years[0], years[1], years[2]),
        max(available),
    )


type Portfolios = dict[tuple[str, int, str], dict[date, list[str]]]


def plans(
    db: duckdb.DuckDBPyConnection, root: Path
) -> tuple[Portfolios, dict[str, int], list[dict[str, Any]]]:
    history = annual_history(db)
    print(f"Annual histories: {len(history)}", flush=True)
    data = db.execute(_PANEL, [str(root / PEER), str(root / SECTOR)])
    names = [d[0] for d in data.description]
    portfolio: Portfolios = defaultdict(dict)
    counts: Counter[str] = Counter()
    diagnostics = []
    records = defaultdict(list)
    for row in data.fetchall():
        records[row[0]].append(dict(zip(names, row, strict=True)))
    if (
        len(records) != 119
        or min(records) != START
        or max(records) != date(2024, 2, 29)
        or sum(map(len, records.values())) != 84048
    ):
        raise ValueError("development panel scope changed")
    for day, month in records.items():
        with localcontext(Context(prec=38)):
            primary = [x for r in month if (x := _convert(r, history, counts)) is not None]
            old = [
                x
                for r in month
                if (x := _convert(r, history, Counter(), archive_control=True)) is not None
            ]
        ranked = rank_month(day, primary)
        archived = rank_month(day, old)
        counts.update(
            {
                "inputs": len(primary),
                "ranked": len(ranked),
                "archive_ranked": len(archived),
                "scored": sum(r["score"] is not None for r in ranked),
                **{s: sum(r["screen"] == s for r in ranked) for s in ("PASS", "FAIL", "UNKNOWN")},
            }
        )
        for k in (5, 8):
            for mode, subset in (("primary", ranked), ("matched", ranked), ("bridge", archived)):
                picks = choose(subset, k, matched=mode == "matched")
                for model, selected in picks.items():
                    if mode != "bridge" or model in ("A", "B"):
                        portfolio[mode, k, model][day] = selected
        for r in ranked:
            diagnostics.append(
                {
                    "date": day.isoformat(),
                    "code": r["code"],
                    "industry": r["industry"],
                    "fy": r["fy"],
                    "net_profit": r["metrics"]["net_profit"],
                    "parent_profit": r["metrics"]["parent_profit"],
                    "cfo": r["metrics"]["cfo"],
                    "bp": r["bp"],
                    "blend3": r["blend3"],
                    "bp_top": r["bp_top"],
                    "blend_top": r["blend_top"],
                    "screen": r["screen"],
                    "profitable": r["profitable"],
                    "score": r["score"],
                    "joint": r["joint"],
                    **{
                        k: r["metrics"][k]
                        for k in ("roe", "accruals", "leverage", "margin_volatility")
                    },
                    "accruals_p80": r["p80"]["accruals"],
                    "leverage_p80": r["p80"]["leverage"],
                    "score_peers": r["peers"]["score"],
                }
            )
    return dict(portfolio), dict(counts), diagnostics
