"""Frozen prior-session zones versus two equal-width controls on the development slice."""

from __future__ import annotations

import argparse
import csv
import json
from collections import deque
from io import StringIO
from math import isclose, isfinite
from pathlib import Path
from typing import Any

from diagnosis_timing import FIRST, LAST

from ashare_decision_engine.features import diagnosis_band_audit as audit
from ashare_decision_engine.features import diagnosis_zones as zones
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.level_study import SIDES
from ashare_decision_engine.reporting import diagnosis_band_evidence as store
from ashare_decision_engine.reporting import diagnosis_trials as trials
from ashare_decision_engine.reporting.diagnosis_evidence import Row, save_receipt, verified
from ashare_decision_engine.storage.manifest import sha256_bytes


def read_inputs(root: Path, key: str) -> tuple[Row, dict[tuple[str, str], Row]]:
    grid = trials.load(root, key)
    folder = root / trials.GROUP / key
    manifest = json.loads(verified(folder / "manifest.json", key))
    if (
        manifest["technical"] != zones.CONFIG
        or grid["end"] != LAST.isoformat()
        or grid["start"] < FIRST.isoformat()
        or sha256_bytes(Path(zones.__file__).read_bytes())
        != manifest["implementation"]["diagnosis_zones.py"]
    ):
        raise ValueError("different technical inputs")
    body = verified(folder / "signals.csv", manifest["files"]["signals.csv"])
    observations = list(csv.DictReader(StringIO(body.decode("utf-8-sig"))))
    keys = {(r["signal_day"], r["symbol"]): r for r in observations}
    if (
        len(keys) != grid["counts"]["computed"]
        or len(keys) != len(observations)
        or any(
            not r["frozen_at"] < d < LAST.isoformat() or d < grid["start"]
            for (d, _), r in keys.items()
        )
    ):
        raise ValueError("invalid or repeated formation session")
    return grid, keys


def _window(db: Any, codes: list[str]) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
    calendar = db.execute(
        """
        SELECT trade_date,bool_and(is_open),bool_or(is_open) FROM dev.calendar
        WHERE market_code='1' AND trade_date BETWEEN ? AND ? GROUP BY 1 ORDER BY 1
        """,
        [FIRST, LAST],
    ).fetchall()
    if any(a is None or a != b for _, a, b in calendar):
        raise ValueError("disputed development calendar")
    days = [d.isoformat() for d, a, _ in calendar if a]
    raw = db.execute(
        """
        SELECT security_id,trade_date,open_cny::DOUBLE,high_cny::DOUBLE,low_cny::DOUBLE,
               close_cny::DOUBLE,previous_close_cny::DOUBLE,volume_shares::DOUBLE,turnover_cny::DOUBLE
        FROM dev.price_unique WHERE trade_date BETWEEN ? AND ?
           AND security_id IN (SELECT unnest(?)) ORDER BY 1,2
        """,
        [FIRST, LAST, codes],
    ).fetchall()
    return {d: i for i, d in enumerate(days)}, raw


def validate(previous: Row, key: Row, bar: zones.Candle) -> None:
    if previous["on"] != key["frozen_at"] or not isclose(
        bar.cl / bar.factor, float(key["adjusted_close"]), rel_tol=1e-10
    ):
        raise ValueError("formation date or close changed")
    for side, field, sign in (("support", "support_low", -1), ("resistance", "resistance_high", 1)):
        center = previous[side]["swing"]
        if (center is None) != (not key[field]) or (
            center is not None
            and not isclose(
                (center + sign * previous["width"]) / bar.factor, float(key[field]), rel_tol=1e-9
            )
        ):
            raise ValueError("frozen prices differ from archived technical study")


def evaluate(
    cal: dict[str, int], raw: list[tuple[Any, ...]], keys: dict[tuple[str, str], Row]
) -> Row:
    prior = None
    queue: deque[zones.Candle] = deque(maxlen=zones.CONFIG["window"])
    previous = None
    factor = 1.0
    planned = set()
    future: Row | None = None
    records = []
    for sym, day, op, hi, lo, cl, ref, volume, amount in raw:
        d = day.isoformat()
        if not FIRST <= day <= LAST or d not in cal or (previous and (sym, d) <= previous):
            raise ValueError("off-calendar, future or unordered bar")
        if not previous or previous[0] != sym or cal[d] != cal[previous[1]] + 1:
            queue.clear()
            factor, prior, future = 1.0, None, None
        previous = (sym, d)
        if any(
            v is None or not isfinite(v) or v <= 0 for v in (op, hi, lo, cl, ref, volume, amount)
        ):
            queue.clear()
            factor, prior, future = 1.0, None, None
            continue
        if prior is not None and prior != ref:
            factor *= prior / ref
        bar = zones.Candle(
            d, op * factor, hi * factor, lo * factor, cl * factor, volume, amount, factor
        )
        if future is not None:
            results = {
                s + "/" + m: audit.outcome(future, s, m, bar) for s in SIDES for m in audit.METHODS
            }
            records.append((d, sym, results))
        formed = (d, sym) in keys
        if formed:
            before = future if future is not None else audit.freeze(list(queue))
            validate(before, keys[d, sym], bar)
            planned.add((d, sym))
        queue.append(bar)
        future = audit.freeze(list(queue)) if formed else None
        prior = cl
    if planned != keys.keys():
        raise ValueError("incomplete chronology")
    return dict(
        scheduled=len(planned), missing=len(planned) - len(records), **audit.report(records)
    )


def run(database: Path, root: Path, study: str, replay: str | None) -> str:
    import duckdb

    grid, keys = read_inputs(root, study)
    before = database.stat()
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        calendar, raw = _window(db, sorted({s for _, s in keys}))
    if (
        max(calendar) != grid["end"]
        or sum(d >= grid["start"] for d in calendar) != grid["sessions"] + 1
    ):
        raise ValueError("different session calendar")
    result = evaluate(calendar, raw, keys)
    after = database.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("development input changed during comparison")
    note = dict(study=study, development_only=True, **result, **PERMISSIONS)
    if replay:
        if store.load(root, grid, replay) != {**note, "sha": replay}:
            raise ValueError("different band outcomes on replay")
        return replay
    key = save_receipt(root, store.GROUP, note).stem
    store.load(root, grid, key)
    return key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--study", required=True)
    parser.add_argument("--reports", type=Path, default=Path("data/reports"))
    parser.add_argument("--replay")
    args = parser.parse_args()
    print(run(args.database, args.reports, args.study, args.replay))
