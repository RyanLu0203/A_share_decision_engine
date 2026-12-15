"""Optional, isolated public display enrichment for one already-observed month."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from ashare_decision_engine.data.providers.diagnosis_display import ENDPOINTS
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    market_report,
    save_receipt,
)

VERSION = "diagnosis-display.v1"
WORKERS = 3
DEADLINE_SECONDS = 150


def _now() -> str:
    return datetime.now(UTC).isoformat()


def collect(provider: str, day: str, scope: set[str], deadline: float) -> Row:
    result: Row = {
        "provider": provider,
        "endpoint": ENDPOINTS[provider],
        "date": day,
        "started_at": _now(),
        "error": None,
        "rows": {},
    }
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        command = [
            sys.executable,
            "-m",
            "ashare_decision_engine.data.providers.diagnosis_display",
            provider,
            day,
        ]
        response = subprocess.run(
            command,
            check=True,
            timeout=min(remaining, 120 if provider == "baostock_names" else 19),
            capture_output=True,
        )
        records = json.loads(response.stdout)
        selected = {k: v for k, v in records.items() if k in scope}
        if not selected:
            raise ValueError
        result["rows"] = selected
    except (subprocess.TimeoutExpired, TimeoutError):
        result["error"] = "DEADLINE"
    except (subprocess.CalledProcessError, ValueError, OSError):
        result["error"] = "UNAVAILABLE_OR_INVALID"
    result["observed_at"] = _now()
    return result


def capture(
    reports: Path, market_sha: str, *, emit: Callable[[Row], None] = lambda _: None
) -> Path:
    market = market_report(reports, market_sha)
    scope = set(market["main_board"])
    end = market["trade_date"]
    plan = [("baostock_names", end)]
    plan.extend(("eastmoney_close", day) for day in reversed(market["trading_days"]))
    start = _now()
    observed: list[Row] = []
    deadline = monotonic() + DEADLINE_SECONDS
    emit(
        dict(
            stage="PLAN",
            market=market_sha,
            month=market["month"],
            count=len(scope),
            endpoints=ENDPOINTS,
        )
    )
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = [pool.submit(collect, *pair, scope, deadline) for pair in plan]
        for job in as_completed(jobs):
            attempt = job.result()
            observed.append(attempt)
            first = next(iter(attempt["rows"].items()), None)
            emit(
                dict(
                    stage="PREVIEW" if not attempt["error"] else "FAILED",
                    provisional=not attempt["error"],
                    provider=attempt["provider"],
                    date=attempt["date"],
                    observed=attempt["observed_at"],
                    count=len(attempt["rows"]),
                    error=attempt["error"],
                    first=first,
                )
            )
    receipt = {
        "version": VERSION,
        "market_sha256": market_sha,
        "trade_date": end,
        "started_at": start,
        "available_at": _now(),
        "policy_use_authorized": False,
        "deadline_seconds": DEADLINE_SECONDS,
        "attempts": observed,
    }
    return save_receipt(reports, "diagnosis-display", receipt)
