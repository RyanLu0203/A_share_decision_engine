"""Capture exchange financing histories and audit them offline for the V4 study."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any

import flow_eastmoney as em
import flow_sse as sse
import flow_szse as szse
from macro_rates import AS_OF, DATA, START

from ashare_decision_engine.backtest.flow_context import Margin
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

ARCHIVE = DATA / "bronze" / "flow-v4"
END = date(2024, 3, 28)
VERSION = "cn-financing.archive.v1"
MARKETS = {"em-sh": "007", "em-sz": "001"}
type Row = dict[str, Any]
type Table = dict[date, tuple[int, ...]]
type Series = dict[str, Table]


def _parts() -> dict[str, tuple[str, int]]:
    return {
        f"{name}-{year}.json": (name, year)
        for year in range(START.year, END.year + 1)
        for name in ("sse", "em-sh", "em-sz", "szse")
    }


def endpoint(name: str, year: int) -> str:
    if name in MARKETS:
        return em.url_for(year, MARKETS[name])
    return sse.url_for(year) if name == "sse" else szse.url_for(year)


def _parse(name: str, year: int, raw: bytes) -> Table:
    if name in MARKETS:
        return dict(em.parse_year(year, MARKETS[name], raw))
    if name == "sse":
        return dict(sse.parse_year(year, raw))
    return dict(szse.parse_year(year, raw))


def _get(name: str, year: int) -> bytes:
    if name in MARKETS:
        return em.fetch_year(year, MARKETS[name])
    return sse.fetch_year(year) if name == "sse" else szse.fetch_year(year)


def combine(series: Series) -> tuple[dict[date, Margin], Row]:
    sh, sh_check, sz, spot = (series[k] for k in ("sse", "em-sh", "em-sz", "szse"))
    if (
        not sh
        or sh.keys() != sz.keys()
        or sh.keys() != sh_check.keys()
        or not spot
        or not spot.keys() <= sz.keys()
    ):
        raise ValueError("inconsistent financing calendars")
    # SZSE prints 0.01 hundred million CNY. Allow one displayed unit for truncation.
    gaps = {
        d.isoformat(): [a - b for a, b in zip(sz[d][:2], spot[d], strict=True)]
        for d in sorted(spot)
    }
    if any(abs(v) >= 1_000_000 for row in gaps.values() for v in row):
        raise ValueError("SZSE cross-check exceeds display precision")
    conflicts = [d.isoformat() for d in sorted(sh) if sh[d] != sh_check[d]]
    combined = {d: Margin(*(a + b for a, b in zip(sh[d], sz[d], strict=True))) for d in sorted(sh)}
    return combined, {
        "scope": "Shanghai + Shenzhen, market totals including eligible funds. No Beijing.",
        "balance_bought_repaid_cny": "SSE official opDate: rzye/rzmre/rzche + Eastmoney 001: RZYE/RZMRE/RZCHE",
        "net_cny": "Daily bought minus repaid. Not balance change or total capital flows.",
        "shanghai_checked": len(sh_check),
        "sse_over_em_sh_dates": conflicts,
        "szse_spot_balance_buy_gaps_cny": gaps,
        "sessions": len(combined),
    }


def capture() -> str:
    parts = _parts()
    files: dict[str, bytes] = {}
    logs: dict[str, Row] = {}
    series: Series = {k: {} for k, _ in parts.values()}
    print(
        json.dumps({"as_of": AS_OF, "sources": {k: endpoint(k, 2014) for k in series}}), flush=True
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {pool.submit(_get, *job): key for key, job in parts.items()}
        for task in as_completed(pending):
            key = pending[task]
            name, year = parts[key]
            log = logs[key] = dict(
                provider=name, url=endpoint(name, year), received_at=datetime.now(UTC).isoformat()
            )
            try:
                raw = task.result()
                files[key] = raw
                log.update(sha256=sha256_bytes(raw))
                observations = _parse(name, year, raw)
                series[name].update(observations)
                log.update(observations=len(observations))
                print(
                    key,
                    "provisional",
                    len(observations),
                    max(observations).isoformat(),
                    observations[max(observations)],
                    flush=True,
                )
            except Exception as exc:
                log["failure"] = type(exc).__name__
                print(key, "failed", log["failure"], flush=True)
    audit: Row = {}
    complete = all("failure" not in log for log in logs.values())
    if complete:
        try:
            _, audit = combine(series)
        except ValueError as exc:
            complete = False
            audit = {"failed_check": str(exc)}
    receipt = {
        "version": VERSION,
        "as_of": AS_OF,
        "files": logs,
        "complete": complete,
        "audit": audit,
        "point_in_time_certified": False,
        "vintage": "Historical exports, publication and correction timestamps unknown.",
    }
    manifest = canonical_json_bytes(receipt)
    digest = sha256_bytes(manifest)
    for key, raw in {**files, "manifest.json": manifest}.items():
        publish_immutable_bytes(
            root=resolve_existing_root(DATA), target=ARCHIVE / digest / key, payload=raw
        )
    print(json.dumps(dict(margin_sha256=digest, complete=complete, audit=audit)), flush=True)
    if not complete:
        raise ValueError("financing capture incomplete, retained receipt")
    return digest


def load_margin(digest: str, days: list[date]) -> tuple[dict[date, Margin], Row]:
    require_sha256(digest, field_name="financing archive")
    folder = ARCHIVE / digest
    _, payload = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(payload) != digest:
        raise ValueError("financing receipt digest mismatch")
    receipt = json.loads(payload)
    if (
        not isinstance(receipt, dict)
        or canonical_json_bytes(receipt) != payload
        or receipt.get("version") != VERSION
        or receipt.get("as_of") != AS_OF
        or receipt.get("complete") is not True
        or receipt.get("point_in_time_certified") is not False
        or set(receipt["files"]) != set(_parts())
    ):
        raise ValueError("incompatible financing receipt")
    series: Series = {}
    for key, (name, year) in _parts().items():
        log = receipt["files"][key]
        _, raw = read_regular_file_without_symlinks(folder / key)
        if (
            "failure" in log
            or log["sha256"] != sha256_bytes(raw)
            or log["provider"] != name
            or log["url"] != endpoint(name, year)
        ):
            raise ValueError("source mismatch: " + key)
        rows = _parse(name, year, raw)
        if (
            type(log.get("observations")) is not int
            or len(rows) != log["observations"]
            or datetime.fromisoformat(log.get("received_at", "")).tzinfo is None
        ):
            raise ValueError("count mismatch: " + key)
        series.setdefault(name, {}).update(rows)
    combined, audit = combine(series)
    if audit != receipt["audit"] or [*sorted(combined), date.fromisoformat(AS_OF[:10])] != days:
        raise ValueError("financing check or dates differ from archive")
    sh, em_sh, sz = series["sse"], series["em-sh"], series["em-sz"]
    ordered = sorted(sz)
    comparisons = {
        "shanghai_disagreements": {
            col: sum(sh[d][i] != em_sh[d][i] for d in sh)
            for i, col in enumerate(("balance", "bought", "repaid"))
        },
        "shenzhen_pairs": len(ordered) - 1,
        "shenzhen_net_differs_from_change": sum(
            sz[d][0] - sz[prev][0] != sz[d][1] - sz[d][2] for prev, d in pairwise(ordered)
        ),
    }
    return combined, {**receipt, "offline_comparison": comparisons}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--as-of", required=True, choices=[AS_OF])
    cli.add_argument("--capture", action="store_true", required=True)
    cli.parse_args()
    capture()
