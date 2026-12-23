"""Verified aggregate comparison only. No daily positions, licensed input rows or credentials."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from io import StringIO
from math import isclose, isfinite, prod
from pathlib import Path

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row, verified
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256

GROUP = "diagnosis-comparison"
TRIAL_FILES = {
    "daily",
    "months",
    "orders",
    "pairs",
    "payout_precision",
    "recoveries",
    "signals",
    "summary",
    "targets",
    "years",
}
BASIC = (
    "final_nav",
    "annualized_return",
    "max_drawdown",
    "sharpe",
    "average_cash_weight",
    "annualized_volatility",
    "annualized_one_way_turnover",
    "total_fees",
    "total_slip",
    "average_names",
    "blocked",
    "attempts",
    "underwater_sessions",
    "first_annual",
    "second_annual",
    "held_action_warnings",
    "recovery_completed",
    "recovery_win_rate",
    "recovery_recut_10_count",
    "recovery_recut_10_observed",
    "recovery_early_buy_count",
)
DELTAS = (
    "annual_delta",
    "dd_relief",
    "matched_annual_delta",
    "matched_dd_relief",
    "months",
    "mean_difference",
    "win_rate",
    "ci95_low",
    "ci95_high",
    "nw_lags",
)


def _numeric(record: Row, cols: tuple[str, ...]) -> Row:
    values: Row = {k: (float(record[k]) if record[k] else None) for k in cols}
    if any(v is not None and not isfinite(v) for v in values.values()):
        raise ValueError("invalid trial observation")
    return values


def _key(record: Row) -> tuple[str, int, int]:
    return record["rule"], int(record["slots"]), int(record["cost"])


def _view(manifest: Row, tables: dict[str, list[Row]]) -> Row:
    required = {
        (rule, slots, cost)
        for rule in manifest["experiments"]
        for slots in (5, 8)
        for cost in (1, 2)
    }
    if (
        not {"C", "R6", "MATCH", "EV", "HYBRID"} <= manifest["experiments"].keys()
        or {_key(r) for r in tables["summary"]} != required
        or len(tables["summary"]) != len(required)
    ):
        raise ValueError("incomplete comparison grid")
    accounts = {
        _key(r): dict(
            rule=r["rule"],
            slots=int(r["slots"]),
            cost=int(r["cost"]),
            exploratory=r["rule"] in manifest["exploratory"],
            peak=r["peak_day"],
            trough=r["trough_day"],
            recovery=r["recovery_day"],
            metrics=_numeric(r, BASIC),
            vs={},
            series=[],
            years=[],
        )
        for r in tables["summary"]
    }
    months: dict[tuple[str, int, int], dict[str, float]] = defaultdict(dict)
    for r in tables["months"]:
        series = months[_key(r)]
        if r["month"] in series:
            raise ValueError("duplicate trial month")
        series[r["month"]] = float(r["net_return"])
    labels = sorted(months["C", 5, 1])
    if not labels or set(months) != required:
        raise ValueError("incomplete monthly coverage")
    for key, record in accounts.items():
        series = months[key]
        if sorted(series) != labels:
            raise ValueError("inconsistent month grid")
        values = [series[m] for m in labels]
        if not isclose(
            manifest["capital"] * prod(1 + x for x in values),
            record["metrics"]["final_nav"],
            rel_tol=1e-8,
        ):
            raise ValueError("monthly returns do not tie out to NAV")
        record["series"] = [round(r, 10) for r in values]
    for r in tables["years"]:
        accounts[_key(r)]["years"].append(
            dict(
                year=r["year"],
                start=r["from_day"],
                end=r["through"],
                **_numeric(r, ("total_return", "max_drawdown")),
            )
        )
    for r in tables["pairs"]:
        key = _key(r)
        ref = r["vs"]
        comparators = accounts[key]["vs"]
        if ref in comparators or (ref, *key[1:]) not in required or int(r["months"]) != len(labels):
            raise ValueError("unmatched pair")
        difference = _numeric(r, DELTAS)
        baseline = accounts[ref, *key[1:]]["metrics"]
        subject = accounts[key]["metrics"]
        for metric, delta in (("annualized_return", "annual_delta"), ("max_drawdown", "dd_relief")):
            if not isclose(subject[metric] - baseline[metric], difference[delta], abs_tol=1e-10):
                raise ValueError("comparator metrics disagree")
        comparators[ref] = difference
    warnings = tables["payout_precision"]
    return dict(
        months=labels,
        accounts=list(accounts.values()),
        paired=len(tables["pairs"]),
        precision=dict(
            count=len(warnings),
            maxDelta=max((abs(float(x["nav_difference"])) for x in warnings), default=0),
        ),
    )


def load(reports: Path, digest: str) -> Row:
    require_sha256(digest, field_name="study")
    folder = reports / GROUP / digest
    manifest = json.loads(verified(folder / "manifest.json", digest))
    if (
        manifest["version"] != "diagnosis-comparison.v2"
        or any(manifest.get(k) is not False for k in PERMISSIONS)
        or manifest.get("development_only") is not True
        or manifest.get("point_in_time_certified") is not False
        or manifest.get("news", {}).get("eligible") is not False
        or set(manifest["files"]) != {k + ".csv" for k in TRIAL_FILES}
    ):
        raise ValueError("expected a research-only comparison")
    tables = {}
    for filename, sha in manifest["files"].items():
        raw = verified(folder / filename, sha)
        kind = filename[:-4]
        if kind in ("summary", "pairs", "months", "years", "payout_precision"):
            tables[kind] = list(csv.DictReader(StringIO(raw.decode("utf-8-sig"))))
    fields = (
        "start",
        "end",
        "version",
        "split",
        "capital",
        "sessions",
        "settings",
        "counts",
        "verifiedAccountDays",
        "news",
        "development_only",
        "point_in_time_certified",
        "precision_source",
    )
    return dict(
        sha=digest,
        **{k: manifest[k] for k in fields},
        enterprise={
            k: manifest["enterprise"][k] for k in ("observations", "issuer", "eligible", "policy")
        },
        actionWarnings=len(manifest["action_warnings"]),
        **_view(manifest, tables),
        **PERMISSIONS,
    )
