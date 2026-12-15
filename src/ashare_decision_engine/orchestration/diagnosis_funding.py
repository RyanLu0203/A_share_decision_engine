"""Five fully elapsed sessions of financing, available independently of a stock review."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.data.providers import financing_history as source
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-financing"
VERSION = "lagged-financing.v1"


def _scope(days: list[str]) -> list[str]:
    if (
        len(days) < 6
        or days != sorted(set(days))
        or any(date.fromisoformat(d).isoformat() != d for d in days)
    ):
        raise ValueError("ordered trading sessions required")
    return days[-6:-1]


def collect(reports: Path, days: list[str], *, emit: Callable[[Row], None] = lambda _: None) -> str:
    start = datetime.now(UTC)
    scope = _scope(days)
    day = date.fromisoformat(days[-1])
    check_eod(day, start)
    entries: list[Row] = []
    for attempt in race_quotes(tuple(scope), "", day, timeout_seconds=32, fetch=source.fetch):
        error, values = attempt.error, attempt.values
        sample = {}
        if error is None:
            try:
                parsed = source.parse(date.fromisoformat(attempt.provider), values)
                sample = {min(parsed): parsed[min(parsed)]}
            except (ValueError, KeyError, ArithmeticError, TypeError):
                error, values = "INVALID_VALUES", {}
        info = dict(
            day=attempt.provider,
            provider=source.PROVIDER,
            endpoint=source.ENDPOINT,
            table=source.REPORT,
            started=attempt.started_at.isoformat(),
            observed=attempt.observed_at.isoformat(),
            count=len(values),
            error=error,
        )
        emit(
            {
                **info,
                "stage": "FAILED" if error else "PREVIEW",
                "sample": sample,
                "provisional": not error,
            }
        )
        entries.append({**info, "values": values})
    data = dict(
        version=VERSION,
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        day=days[-1],
        sources=sorted(entries, key=lambda r: r["day"]),
        **PERMISSIONS,
    )
    sha = save_receipt(reports, GROUP, data).stem
    emit(dict(stage="FINAL", funding=sha, errors=[s["day"] for s in entries if s["error"]]))
    return sha


def reconcile(symbol: str, scope: list[str], records: list[Row | None], detail: Row | None) -> Row:
    """The official source retains its original precision and exclusive scoring role."""
    last = records[-1] or {}
    compared: list[str] = []
    conflicts: list[str] = []
    for d, r in zip(scope, records, strict=True):
        extra = (detail or {}).get("margin", {}).get(d)
        if not r or not extra or extra["error"]:
            continue
        for name, field in (("balance", "financing_balance_cny"), ("buy", "financing_buy_cny")):
            value = extra["values"].get(field)
            if value is None or r[name] is None:
                continue
            diff = abs(Decimal(value) - Decimal(r[name]))
            # SZSE publishes its public UI in 0.01 hundred-million units.
            match = diff < 1_000_000 if symbol.endswith(".SZ") else diff == 0
            (compared if match else conflicts).append(f"{d}/{name}")
    net = None
    amounts = [(r or {}).get("net") for r in records]
    if all(x is not None for x in amounts):
        total = sum(int(x) for x in amounts if x is not None)
        if last.get("net5") is not None and total != last["net5"]:
            conflicts.append("WINDOW")
        elif all(r and r["buy"] is not None and r["repaid"] is not None for r in records):
            net = total
    if conflicts:
        net = None
    return dict(
        status="CONFLICT"
        if conflicts
        else "PARTIAL"
        if net is None
        else "COMPARED"
        if compared
        else "VENDOR",
        endpoints=[
            {k: r[k] for k in ("balance", "buy")} if r else None for r in (records[1], records[-1])
        ],
        balance=last.get("balance"),
        buy=last.get("buy"),
        repaid=last.get("repaid"),
        nets=amounts,
        net5=net,
        matches=compared,
        conflicts=conflicts,
    )


def load(reports: Path, sha: str, days: list[str], stocks: Row, details: Row) -> Row:
    data = read_report(reports, GROUP, sha)
    scope = _scope(days)
    start = datetime.fromisoformat(data["started"])
    end = datetime.fromisoformat(data["observed"])
    check_eod(date.fromisoformat(days[-1]), start)
    if (
        data["version"] != VERSION
        or data["day"] != days[-1]
        or not start <= end <= datetime.now(UTC)
        or any(data.get(k) is not False for k in PERMISSIONS)
        or [s["day"] for s in data["sources"]] != scope
    ):
        raise ValueError("financing scope mismatch")
    tables: list[Row] = []
    for entry in data["sources"]:
        values = entry.pop("values")
        error = entry["error"]
        if (
            entry["provider"] != source.PROVIDER
            or entry["endpoint"] != source.ENDPOINT
            or entry["table"] != source.REPORT
            or entry["count"] != len(values)
            or not start
            <= datetime.fromisoformat(entry["started"])
            <= datetime.fromisoformat(entry["observed"])
            <= end
            or (error is not None and (error not in SOURCE_ERRORS or values != {}))
        ):
            raise ValueError("invalid financing receipt")
        tables.append({} if error else source.parse(date.fromisoformat(entry["day"]), values))
    rows = {}
    for symbol in stocks:
        records = [t.get(symbol) for t in tables]
        if any(records):
            rows[symbol] = reconcile(symbol, scope, records, details.get(symbol))
    return {
        **data,
        "sha": sha,
        "days": scope,
        "rows": rows,
        "counts": dict(Counter(r["status"] for r in rows.values())),
        "complete": sum(r["net5"] is not None for r in rows.values()),
        "missing": len(stocks) - len(rows),
        "weight": 0,
    }
