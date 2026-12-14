"""Optional, isolated public display enrichment for one already-observed month."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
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
DEADLINE_SECONDS = 100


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
            timeout=min(remaining, 60 if provider == "baostock_names" else 19),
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


def capture(reports: Path, market_sha: str) -> Path:
    market = market_report(reports, market_sha)
    scope = set(market["main_board"])
    end = market["trade_date"]
    plan = [("baostock_names", end)]
    plan.extend(("eastmoney_close", day) for day in reversed(market["trading_days"]))
    start = _now()
    observed: list[Row] = []
    deadline = monotonic() + DEADLINE_SECONDS
    print(f"{market_sha} | {market['month']} | {len(scope)} | {ENDPOINTS}", flush=True)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = [pool.submit(collect, *pair, scope, deadline) for pair in plan]
        for job in as_completed(jobs):
            attempt = job.result()
            observed.append(attempt)
            first = next(iter(attempt["rows"].items()), None)
            print(
                "PROVISIONAL",
                attempt["provider"],
                attempt["date"],
                attempt["observed_at"],
                len(attempt["rows"]),
                attempt["error"],
                first,
                flush=True,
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, help="SHA-256 of the archived month receipt")
    parser.add_argument("--allow-network", action="store_true", required=True)
    args = parser.parse_args()
    print(
        "Receipt for offline reconciliation", capture(Path("data/reports").resolve(), args.market)
    )
