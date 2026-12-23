"""A secondary, date-aligned China 10Y check. Vendor-only dates have zero decision weight."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.data.providers import treasury_comparison as em
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import diagnosis_rate_history as windows
from ashare_decision_engine.orchestration.diagnosis_market import _clock
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-yield-checks"
VERSION = "cn-10y-cross-check.v1"
TOLERANCE = Decimal("0.005")


def _vendor(days: list[str]) -> Row:
    started = datetime.now(UTC)
    values = {}
    error = None
    try:
        values = em.fetch(days)
    except Exception as exc:
        error = (
            "INVALID"
            if isinstance(exc, (ValueError, TypeError, ArithmeticError))
            else "UNAVAILABLE"
        )
    return dict(
        provider=em.LABEL,
        endpoint=em.ENDPOINT,
        table=em.TABLE,
        days=days,
        values=values,
        started=started.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        error=error,
    )


def capture(reports: Path, market: Row, emit: Callable[[Row], None]) -> str:
    # A single bounded request per source. The first availability is provisional.
    days = market["days"][-20:]
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(_vendor, days), pool.submit(windows._read, "chinabond", days)]
        results = {}
        for f in as_completed(tasks):
            note = f.result()
            results[note["provider"]] = note
            emit(
                dict(
                    stage="CURVE_PREVIEW" if note["values"] else "FAILED",
                    source=note,
                    provisional=True,
                )
            )
    key = save_receipt(reports, windows.GROUP, results["chinabond"]).stem
    row = dict(
        version=VERSION,
        days=days,
        vendor=results[em.LABEL],
        official=key,
        day=days[-1],
        observed=datetime.now(UTC).isoformat(),
        **PERMISSIONS,
    )
    return save_receipt(reports, GROUP, row).stem


def latest(reports: Path, market: Row) -> str | None:
    records = []
    for p in (reports / GROUP).glob("*.json"):
        r = read_report(reports, GROUP, p.stem)
        if r["days"] == market["days"][-20:] and r["version"] == VERSION:
            records.append((_clock(r["observed"]), p.stem))
    return max(records)[1] if records else None


def load(reports: Path, market: Row, status: Row | None, digest: str) -> Row:
    record = read_report(reports, GROUP, digest)
    days = market["days"][-20:]
    vendor = record["vendor"]
    official = windows.load(reports, record["official"])
    if (
        record["version"] != VERSION
        or record["days"] != days
        or len(days) < 6
        or record["day"] != days[-1]
        or official["days"] != days
        or official["provider"] != "chinabond"
        or vendor["days"] != days
        or vendor["endpoint"] != em.ENDPOINT
        or vendor["provider"] != em.LABEL
        or vendor["table"] != em.TABLE
        or not _clock(vendor["started"]) <= _clock(vendor["observed"]) <= _clock(record["observed"])
        or not _clock(official["observed"]) <= _clock(record["observed"])
        or date.fromisoformat(days[-1]) > _clock(vendor["started"]).date()
        or vendor["error"] not in (None, "UNAVAILABLE", "INVALID")
        or bool(vendor["error"]) == bool(vendor["values"])
        or not set(vendor["values"]) <= set(days)
        or any(record.get(k) is not False for k in PERMISSIONS)
    ):
        raise ValueError("inconsistent secondary yield evidence")
    for r in vendor["values"].values():
        em.validate(r)
    pinned = {days[-1]: market["cn"], days[-6]: market["cnPrior"]}
    recovered = (status or {}).get("rateChecks", {}).get("observations", {})
    rows = {}
    for day in days:
        sources = [
            pinned.get(day),
            official["values"].get(day, {}).get("cn_10y_pct"),
            recovered.get("chinabond@" + day, {}).get("values", {}).get("cn_10y_pct"),
        ]
        refs = {Decimal(str(x)) for x in sources if x is not None}
        raw = vendor["values"].get(day, {}).get("ten")
        value = Decimal(raw) if raw is not None else None
        result = "MISSING"
        if len(refs) > 1 or recovered.get("chinabond@" + day, {}).get("conflict"):
            result = "CONFLICT"
        elif refs:
            result = "OFFICIAL"
            if value is not None:
                result = "MATCH" if abs(next(iter(refs)) - value) <= TOLERANCE else "CONFLICT"
        elif value is not None:
            result = "VENDOR_ONLY"
        rows[day] = dict(
            official=str(next(iter(refs))) if len(refs) == 1 else None, secondary=raw, status=result
        )
    return dict(
        **record,
        sha=digest,
        rows=rows,
        officialNote={k: v for k, v in official.items() if k != "values"},
        conflicts=[d for d in pinned if pinned[d] is not None and rows[d]["status"] == "CONFLICT"],
        weight=0,
    )
