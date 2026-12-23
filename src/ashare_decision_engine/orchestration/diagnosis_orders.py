"""Recover an entire five-session table from the same source. Never splice stock days."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.data.providers import order_history as feed
from ashare_decision_engine.data.quote_review import check_scope
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.diagnosis_market import _clock
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-orders"
VERSION = "order-history.v2"


def capture(root: Path, symbol: str, days: list[str], *, response: bytes | None = None) -> str:
    start = datetime.now(UTC)
    check_scope(symbol, date.fromisoformat(days[-1]), start)
    packet: Row = {}
    error = None
    try:
        packet = (
            feed.fetch(symbol, days)
            if response is None
            else feed.from_response(response, symbol, days)
        )
    except (ArithmeticError, ValueError, TypeError, IndexError, KeyError):
        error = "UNAVAILABLE_OR_INVALID"
    row = dict(
        version=VERSION,
        provider=feed.LABEL,
        endpoint=feed.ENDPOINT,
        page=feed.page(symbol),
        columns=feed.COLUMNS,
        symbol=symbol,
        days=days,
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        packet=packet,
        origin="RECHECKED_RESPONSE" if response is not None else "NETWORK",
        error=error,
        **PERMISSIONS,
    )
    return save_receipt(root, GROUP, row).stem


def load(root: Path, symbol: str, days: list[str], key: str) -> Row:
    row = read_report(root, GROUP, key)
    check_scope(symbol, date.fromisoformat(days[-1]), _clock(row["started"]))
    if (
        row["version"] != VERSION
        or row["provider"] != feed.LABEL
        or row["endpoint"] != feed.ENDPOINT
        or row["page"] != feed.page(symbol)
        or row["columns"] != feed.COLUMNS
        or row["symbol"] != symbol
        or row["days"] != days
        or _clock(row["started"]) > _clock(row["observed"])
        or row["error"] not in (None, "UNAVAILABLE_OR_INVALID")
        or row["origin"] not in ("NETWORK", "RECHECKED_RESPONSE")
        or bool(row["packet"]) == bool(row["error"])
        or any(row.get(k) is not False for k in PERMISSIONS)
    ):
        raise ValueError("wrong stock, session, authority or flow evidence")
    payload = row.pop("packet")
    values = {}
    if not row["error"]:
        if payload != feed.evidence(payload, symbol, days):
            raise ValueError("unexpected additional flow fields")
        values = feed.project(payload, symbol, days)
    return {**row, "sha": key, "values": values}


def resolve(
    root: Path,
    center: Row,
    network: bool,
    emit: Callable[[Row], None],
) -> dict[str, str]:
    wanted = {
        sym
        for sym, detail in center.get("details", {}).items()
        if "flow" in detail and len(detail["flow"]) < 5 and sym in center.get("research", {})
    }
    if not wanted:
        return {}
    return reconcile(root, center["market"]["days"][-5:], wanted, network, emit)


def reconcile(
    root: Path,
    days: list[str],
    wanted: set[str],
    network: bool,
    emit: Callable[[Row], None],
) -> dict[str, str]:
    result: dict[str, str] = {}
    cache: dict[str, list[Row]] = {}
    for p in (root / GROUP).glob("*.json"):
        prior = read_report(root, GROUP, p.stem)
        sym = prior["symbol"]
        if sym in wanted and prior["version"] == VERSION and prior["days"] == days:
            cache.setdefault(sym, []).append(load(root, sym, days, p.stem))

    def store(item: Row, reused: bool) -> None:
        sym = item["symbol"]
        result[sym] = item["sha"]
        emit(
            dict(
                stage="ORDER_HISTORY",
                symbol=sym,
                receipt=item["sha"],
                reused=reused,
                source={k: item[k] for k in ("provider", "endpoint", "observed", "error")},
            )
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {}
        for sym in sorted(wanted):
            rows = cache.get(sym, [])
            # A later outage cannot displace a verified same-window receipt.
            best = max(rows, key=lambda r: (not r["error"], r["observed"], r["sha"]), default=None)
            if best and (not best["error"] or not network):
                store(best, True)
            elif network:
                tasks[pool.submit(capture, root, sym, days)] = sym
        for job in as_completed(tasks):
            store(load(root, tasks[job], days, job.result()), False)
    return result


def apply(
    center: Row,
    symbol: str,
    detail: Row | None,
    item: Row,
) -> tuple[Row | None, Row]:
    """Use the exact original raw prices and amounts. Preserve the original review."""
    days = center["market"]["days"][-5:]
    if item["symbol"] != symbol or item["days"] != days:
        raise ValueError("different flow scope")
    log = {
        k: item[k] for k in ("sha", "provider", "endpoint", "page", "observed", "days", "origin")
    }
    if not detail or item["error"] or detail.get("days", [])[-5:] != days:
        return detail, {**log, "status": "MISSING"}
    if detail["symbol"] != symbol:
        raise ValueError("wrong detail for order history")
    prior = detail["flow"]
    window = {}
    for day, price in zip(days, center["rows"][symbol]["last20"][-5:], strict=True):
        row = item["values"][day]
        bar = detail["bars"].get(day)
        if not bar or price is None:
            return detail, {**log, "status": "INCOMPLETE"}
        close = Decimal(row["close_cny"])
        net = {k: v for k, v in row.items() if k != "close_cny"}
        if (
            Decimal(str(price)) != close
            or Decimal(str(bar["close_cny"])) != close
            or max(abs(Decimal(v)) for v in net.values()) > Decimal(str(bar["amount_cny"]))
            or (day in prior and any(Decimal(prior[day][k]) != Decimal(v) for k, v in net.items()))
        ):
            return detail, {**log, "status": "DISPUTED"}
        window[day] = net
    return {**detail, "flow": window}, {
        **log,
        "status": "MATCH" if len(prior) == 5 else "CONFIRMED",
        "values": item["values"],
    }
