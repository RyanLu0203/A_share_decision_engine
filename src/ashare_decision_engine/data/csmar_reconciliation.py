"""Explain observed source disagreements without changing acceptance or source rows."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from ashare_decision_engine.data.providers.csmar_status import DailyStateObservation
from ashare_decision_engine.data.providers.szse_coverage import _decode, replay_sources

PROFILE = "csmar.source-reconciliation.v2"


def turnover_diagnostics(
    states: list[DailyStateObservation], bars: list[dict[str, Any]],
) -> dict[str, Any]:
    """Exact comparison first; a rounding pattern is a hypothesis, never a tolerance."""
    state_by_date = {row.day: row for row in states}
    bar_by_date = {row["trade_date"]: row for row in bars}
    if (not states or len(state_by_date) != len(states) or len(bar_by_date) != len(bars)
        or len({row.symbol for row in states} | {row["symbol"] for row in bars}) != 1):
        raise ValueError("reconciliation requires unique, single-symbol source rows")
    differences = []
    compared = 0
    missing = []
    conflicts = []
    with localcontext() as context:
        context.prec = 50
        for day, state in sorted(state_by_date.items()):
            bar = bar_by_date.get(day)
            if state.state != "0":
                if bar is not None:
                    conflicts.append(day.isoformat())
                continue
            if bar is None:
                missing.append(day.isoformat())
                continue
            compared += 1
            volume_matches = state.volume_shares == bar["volume_shares"]
            amount_matches = state.amount_cny == bar["amount_cny"]
            if not volume_matches or not amount_matches:
                rounded = bar["amount_cny"].quantize(Decimal(1), rounding=ROUND_HALF_UP)
                differences.append({
                    "date": day.isoformat(), "volume_exact_match": volume_matches,
                    "state_amount_cny": str(state.amount_cny),
                    "daily_amount_cny": str(bar["amount_cny"]),
                    "signed_amount_difference_cny": str(state.amount_cny - bar["amount_cny"]),
                    "amount_exact_match": amount_matches,
                    "consistent_with_whole_cny_half_up": (
                        volume_matches and not amount_matches and state.amount_cny == rounded
                    ),
                })
    missing_states = sorted(day.isoformat() for day in set(bar_by_date) - set(state_by_date))
    all_rounding = bool(differences) and all(
        row["consistent_with_whole_cny_half_up"] for row in differences
    )
    return {
        "compared_normal_rows": compared, "differences": differences,
        "normal_dates_missing_bar": missing, "bar_dates_missing_state": missing_states,
        "bar_on_non_normal_state_dates": conflicts,
        "exact_match": not (differences or missing or missing_states or conflicts),
        "observed_pattern": "WHOLE_CNY_HALF_UP" if all_rounding else "NO_COMMON_ROUNDING_PATTERN",
        "rounding_rule_attested": False,
        "interpretation": "OBSERVED_PATTERN_ONLY_NO_VALUE_REPLACEMENT_OR_TOLERANCE",
    }


def memo_identity_diagnostics(raws: list[bytes], symbol: str, month: str) -> dict[str, Any]:
    """Repeated undated projections cannot identify whether actual events repeat."""
    replay_sources(raws, symbol, month)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dated: dict[str, bool] = {}
    total = 0
    for page, raw in enumerate(raws[1:], start=1):
        for position, row in enumerate(_decode(raw)[0]["data"], start=1):
            digest = hashlib.sha256(json.dumps(
                row, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
            groups[digest].append({"page": page, "row": position})
            dated[digest] = bool(row["tpkssj"].strip() or row["fpkssj"].strip())
            total += 1
    collisions: list[dict[str, Any]] = [{
        "source_row_sha256": digest, "occurrences": locations,
        "classification": "DATED_CONTENT_COLLISION" if dated[digest] else "UNDATED_IDENTITY_COLLISION",
    } for digest, locations in sorted(groups.items()) if len(locations) > 1]
    return {
        "published_rows": total, "distinct_projected_rows": len(groups),
        "repeated_projected_rows": total - len(groups), "collisions": collisions,
        "undated_collision_groups": sum(not dated[row["source_row_sha256"]] for row in collisions),
        "dated_collision_groups": sum(dated[row["source_row_sha256"]] for row in collisions),
        "event_identity_attested": False, "rows_removed": 0,
        "interpretation": "CONTENT_IDENTITY_IS_NOT_EVENT_IDENTITY_NO_DEDUPLICATION",
    }


def acceptance_blockers(checks: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Keep every failed or unassessed gate visible, with its exact prior status."""
    return [{"check": check["check"], "status": check["status"]}
            for check in checks if check["status"] not in {"PASS", "NOT_REQUIRED"}]


def report_scope(symbol: str, start: date, end: date) -> dict[str, str]:
    return {"symbol": symbol, "start": start.isoformat(), "end": end.isoformat(), "exchange": "SZSE"}
