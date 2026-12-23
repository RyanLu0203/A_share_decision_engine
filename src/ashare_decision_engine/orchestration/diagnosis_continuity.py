"""Audit and rebuild missed closes without backdating current research or overwriting history."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import diagnosis_daily as daily
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_rate_history as rates
from ashare_decision_engine.reporting import diagnosis_diary as diary
from ashare_decision_engine.reporting.diagnosis_center import restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage.layout import LakeLayout

VERSION = "close-continuity.v2"
GROUP = "diagnosis-continuity"


def coverage(days: list[str], history: list[Row], first: str, seed: str) -> list[Row]:
    """Use exact sessions from the reconciled calendar. A failed carry-forward is not a close."""
    if not days or days != sorted(set(days)) or first > days[-1]:
        raise ValueError("invalid close window")
    saved = {first: seed}
    for item in sorted(history, key=lambda x: (x["finished"], x["sha"])):
        if not item["error"] and item["day"] == item["through"]:
            saved[item["day"]] = item["bundle"]
    return [{"day": day, "bundle": saved.get(day)} for day in days if day >= first]


def _describe(layout: LakeLayout, items: list[Row]) -> None:
    for entry in items:
        day = entry["day"]
        if not entry["bundle"]:
            continue
        receipt = read_report(layout.reports, "diagnosis-center", entry["bundle"])
        panel = market.panel_window(layout.reports, receipt["inputs"]["panel"])
        if panel.day != day or receipt["day"] != day:
            raise ValueError("invalid day binding")
        late = market._clock(panel.observed).astimezone(market.SHANGHAI).date().isoformat() > day
        entry.update(
            panel=panel.digest,
            observed=panel.observed,
            reconstructed=late,
            failures=[f"{x['provider']}@{x['day']}" for x in panel.clocks if x["error"]],
        )


def reconcile(
    layout: LakeLayout,
    seed: str,
    *,
    network: bool = False,
    repair: bool = False,
    limit: int = 10,
    count: int = 5,
    watch: str | None = None,
    emit: Callable[[Row], None] = lambda _: None,
) -> Row:
    """Advance the current archive first. Reconstruct only missed market/filing sessions."""
    if type(limit) is not int or not 0 <= limit < market.WINDOW:
        raise ValueError("invalid number of rebuilds")
    start = datetime.now(UTC)
    first = restore(layout, seed)["center"]["market"]["day"]
    digest, data, run = daily.cycle(
        layout,
        seed,
        network=network,
        revisit=True,
        repair=repair,
        count=count,
        watch=watch,
        emit=emit,
    )
    center = data["center"]
    days = center["market"]["days"]
    now = market.last_cutoff(start).isoformat()
    items = coverage(days, diary.history(layout, seed), first, seed)
    attempts: list[Row] = []
    for entry in items:
        day = entry["day"]
        if entry["bundle"] is None and network and day < now and len(attempts) < limit:
            emit({"stage": "RECONSTRUCT", "day": day})
            saved, _, job = daily.cycle(
                layout, seed, network=True, through=date.fromisoformat(day), emit=emit
            )
            attempts.append({k: job[k] for k in ("sha", "through", "day", "phase", "error")})
            if job["day"] == day == job["through"] and not job["error"]:
                entry["bundle"] = saved
    _describe(layout, items)
    rates_info = rates.supplement(layout.reports, items, now, network, emit)
    status = dict(
        version=VERSION,
        seed=seed,
        started=start.isoformat(),
        finished=datetime.now(UTC).isoformat(),
        until=now,
        current=digest,
        through=center["through"],
        day=days[-1],
        refreshError=run.get("error"),
        run=run.get("sha"),
        first=first,
        beforeWindow=first < days[0],
        sessions=items,
        rateChecks=rates_info,
        attempts=attempts,
        missing=[a["day"] for a in items if not a["bundle"]],
        **PERMISSIONS,
    )
    if network:
        status["sha"] = save_receipt(layout.reports, GROUP, status).stem
    return status


def replay(layout: LakeLayout, sha: str, seed: str) -> Row:
    return _replay(layout, sha, seed, None)


def _replay(layout: LakeLayout, sha: str, seed: str, current: tuple[str, Row] | None) -> Row:
    """Verify each link, date and late retrieval. No network access or mutable current pointer."""
    record = read_report(layout.reports, GROUP, sha)
    finished = market._clock(record["finished"])
    started = market._clock(record["started"])
    if (
        record["version"] != VERSION
        or record["seed"] != seed
        or any(record.get(k) is not False for k in PERMISSIONS)
        or not started <= finished <= datetime.now(UTC)
        or market.last_cutoff(started).isoformat() != record["until"]
    ):
        raise ValueError("invalid continuity record")
    history = [x for x in diary.history(layout, seed) if market._clock(x["finished"]) <= finished]
    by_sha = {x["sha"]: x for x in history}
    job = by_sha[record["run"]]
    if (
        job["bundle"] != record["current"]
        or job["error"] != record["refreshError"]
        or job["through"] != record["until"]
    ):
        raise ValueError("wrong refresh reference")
    first = restore(layout, seed)["center"]["market"]["day"]
    if current is None:
        center = restore(layout, record["current"])["center"]
    else:
        # In workbench verification this exact archive has just passed full replay.
        key, center = current
        if key != record["current"]:
            raise ValueError("different daily coverage")
    days = center["market"]["days"]
    through = center["through"]
    del center
    expected = coverage(days, history, first, seed)
    _describe(layout, expected)
    if (
        record["first"] != first
        or record["day"] != days[-1]
        or record["through"] != through
        or record["beforeWindow"] != (first < days[0])
        or expected != record["sessions"]
        or record["missing"] != [r["day"] for r in expected if not r["bundle"]]
    ):
        raise ValueError("close window mismatch")
    for item in record["attempts"]:
        source = by_sha[item["sha"]]
        if (
            item != {k: source[k] for k in ("sha", "through", "day", "phase", "error")}
            or not started <= market._clock(source["started"])
            or source["through"] >= record["until"]
        ):
            raise ValueError("invalid reconstruction")
    rates.verify_checks(layout.reports, expected, record["until"], record["rateChecks"], finished)
    return {**record, "sha": sha}
