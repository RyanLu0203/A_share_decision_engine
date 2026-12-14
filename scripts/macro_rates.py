"""Capture public historical rate series once and verify them offline for V3."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from macro_shibor import SHIBOR_URL, fetch_shibor, parse_shibor

from ashare_decision_engine.backtest.macro_context import Curve
from ashare_decision_engine.data.providers.public_rates import (
    ENDPOINTS,
    _download,
    _percent,
    _unique_fields,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

DATA = Path(__file__).resolve().parents[1] / "data"
ARCHIVE = DATA / "bronze" / "macro-v3"
START = date(2014, 4, 2)
END = date(2024, 3, 29)
AS_OF = "2024-03-29T15:00:00+08:00"
VERSION = "cn-yields-shibor.archive.v1"
SOURCES = {"chinabond": ENDPOINTS["chinabond"], "shibor": SHIBOR_URL}
type Row = dict[str, Any]


def _parts() -> dict[str, tuple[str, date, date]]:
    return {
        f"{provider}-{year}.{extension}": (
            provider,
            max(START, date(year, 1, 1)),
            min(END, date(year, 12, 31)),
        )
        for year in range(START.year, END.year + 1)
        for provider, extension in (("chinabond", "json"), ("shibor", "xlsx"))
    }


def parse_curve(data: bytes, start: date, end: date) -> dict[date, Curve]:
    rows = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    if not isinstance(rows, list) or not rows or not START <= start <= end <= END:
        raise ValueError("invalid ChinaBond interval or payload")
    curve = {}
    for r in rows:
        if not isinstance(r, dict) or r.get("qxmc") != "中债国债收益率曲线":
            raise ValueError("unexpected curve")
        d = date.fromisoformat(r["workTime"])
        if d.isoformat() != r["workTime"] or d in curve or not start <= d <= end:
            raise ValueError("duplicate or out-of-range yield observation")
        curve[d] = Curve(
            float(_percent(r.get("oneYear"))) / 100, float(_percent(r.get("tenYear"))) / 100
        )
    return curve


def _request(source: str, start: date, end: date) -> tuple[bytes, int]:
    if source == "shibor":
        raw = fetch_shibor(start, end)
        return raw, len(parse_shibor(raw, start, end))
    params = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "gjqx": "0",
        "locale": "cn_ZH",
    }
    raw = _download("chinabond", params).encode("utf-8")
    return raw, len(parse_curve(raw, start, end))


def capture() -> str:
    """Distinct fields require both publishers. No first response is promoted alone."""
    parts = _parts()
    files: dict[str, bytes] = {}
    logs: dict[str, Row] = {}
    print(json.dumps({"as_of": AS_OF, "endpoints": SOURCES}), flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {pool.submit(_request, *job): name for name, job in parts.items()}
        for task in as_completed(pending):
            name = pending[task]
            provider, start, end = parts[name]
            log = logs[name] = dict(
                provider=provider,
                start=start.isoformat(),
                end=end.isoformat(),
                received_at=datetime.now(UTC).isoformat(),
            )
            try:
                raw, count = task.result()
            except Exception as exc:
                log["failure"] = type(exc).__name__
                print(name, "failed", log["failure"], flush=True)
                continue
            files[name] = raw
            log.update(sha256=sha256_bytes(raw), observations=count)
            print(name, count, "provisional", flush=True)
    ok = files.keys() == parts.keys()
    receipt = {
        "version": VERSION,
        "as_of": AS_OF,
        "endpoints": SOURCES,
        "files": logs,
        "complete": ok,
        "point_in_time_certified": False,
        "vintage": "Historical exports retrieved after the sample. Actual publication and correction timestamps unavailable.",
    }
    manifest = canonical_json_bytes(receipt)
    digest = sha256_bytes(manifest)
    for name, raw in {**files, "manifest.json": manifest}.items():
        publish_immutable_bytes(
            root=resolve_existing_root(DATA), target=ARCHIVE / digest / name, payload=raw
        )
    print(
        json.dumps({"rates_sha256": digest, "complete": ok, "folder": str(ARCHIVE / digest)}),
        flush=True,
    )
    if not ok:
        raise ValueError("source incomplete, retained capture receipt")
    return digest


def load_rates(digest: str) -> tuple[dict[date, Curve], dict[date, float], Row]:
    require_sha256(digest, field_name="rate receipt")
    folder = ARCHIVE / digest
    _, raw = read_regular_file_without_symlinks(folder / "manifest.json")
    if sha256_bytes(raw) != digest:
        raise ValueError("invalid rate receipt digest")
    receipt = json.loads(raw)
    if (
        not isinstance(receipt, dict)
        or canonical_json_bytes(receipt) != raw
        or receipt.get("version") != VERSION
        or receipt.get("complete") is not True
        or receipt.get("point_in_time_certified") is not False
        or receipt.get("as_of") != AS_OF
        or receipt.get("endpoints") != SOURCES
        or set(receipt["files"]) != set(_parts())
    ):
        raise ValueError("incomplete or incompatible rate receipt")
    yields: dict[date, Curve] = {}
    shibor: dict[date, float] = {}
    for name, (source, start, end) in _parts().items():
        log = receipt["files"][name]
        _, data = read_regular_file_without_symlinks(folder / name)
        if (
            "failure" in log
            or log["sha256"] != sha256_bytes(data)
            or source != log["provider"]
            or log["start"] != start.isoformat()
            or log["end"] != end.isoformat()
        ):
            raise ValueError("rate source changed: " + name)
        if source == "shibor":
            rate = parse_shibor(data, start, end)
            count = len(rate)
            shibor.update(rate)
        else:
            curve = parse_curve(data, start, end)
            count = len(curve)
            yields.update(curve)
        if type(log["observations"]) is not int or count != log["observations"]:
            raise ValueError("changed observation count")
    return yields, shibor, receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--as-of", required=True, choices=[AS_OF])
    cli.add_argument("--capture", action="store_true", required=True)
    cli.parse_args()
    capture()
