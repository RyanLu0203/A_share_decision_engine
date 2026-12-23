"""Resolve public inputs for a V2 review. A workspace refresh can never start a paid job."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import (
    diagnosis_continuity as continuity,
)
from ashare_decision_engine.orchestration import (
    diagnosis_documents as docs,
)
from ashare_decision_engine.orchestration import (
    diagnosis_enterprise as ev,
)
from ashare_decision_engine.orchestration import (
    diagnosis_market as market,
)
from ashare_decision_engine.orchestration import diagnosis_orders as orders
from ashare_decision_engine.orchestration import (
    diagnosis_recheck as late,
)
from ashare_decision_engine.orchestration import diagnosis_yield_check as yields
from ashare_decision_engine.reporting import diagnosis_agent_audit as events
from ashare_decision_engine.reporting import diagnosis_band_evidence as bands
from ashare_decision_engine.reporting import diagnosis_center
from ashare_decision_engine.reporting import diagnosis_diary as diary
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.layout import LakeLayout

VERSION = "diagnosis-workspace.v2"
GROUP = "diagnosis-workspace"
DOC_RETRY = timedelta(hours=6)
REFRESH_AFTER = timedelta(minutes=30)


def _documents(
    reports: Path, center: Row, network: bool, emit: Callable[[Row], None]
) -> dict[str, str]:
    """Exact reuse only. A later failed bulletin never replaces a successful extraction."""
    archive: dict[tuple[str, str, str | None], list[Row]] = {}
    for path in (reports / docs.GROUP).glob("*.json"):
        d = read_report(reports, docs.GROUP, path.stem)
        if d["version"] == docs.VERSION:
            key = (d["symbol"], d["fingerprint"], d.get("indexDetail"))
            archive.setdefault(key, []).append({**d, "sha": path.stem})
    result = {}
    for sym, context in sorted(center.get("research", {}).items()):
        detail = center["details"].get(sym)
        q = center.get("quarterly", {}).get("rows", {}).get(sym)
        news = context["news"]
        jobs = set(docs._plan(sym, news, q, detail))
        if not jobs:
            continue
        choices = [
            x
            for x in archive.get((sym, news["fingerprint"], (detail or {}).get("sha")), [])
            if datetime.fromisoformat(x["started"]) >= datetime.fromisoformat(news["cutoff"])
            and {j["job"] for j in x["sources"]} == jobs
        ]
        best: Row | None = None
        supported: set[str] = set()
        latest = None
        for x in sorted(choices, key=lambda r: (r["observed"], r["sha"])):
            valid = {j["job"] for j in x["sources"] if not j["error"]}
            if supported <= valid:
                best = x
                supported = valid
            latest = datetime.fromisoformat(x["observed"])
        if (
            network
            and jobs != supported
            and (latest is None or datetime.now(UTC) - latest >= DOC_RETRY)
        ):
            sha = docs.collect(reports, news, q, detail=detail, emit=emit)
            new = docs.load(reports, sha, news, q, detail=detail)
            if supported <= {j["job"] for j in new["sources"] if not j["error"]}:
                best = new
        if best:
            result[sym] = best["sha"]
            emit(
                dict(
                    stage="DOCUMENTS",
                    symbol=sym,
                    receipt=best["sha"],
                    provider="cninfo",
                    endpoint=docs.INDEX,
                    observed=best["observed"],
                    failed=[j["job"] for j in best["sources"] if j["error"]],
                )
            )
    return result


def _continuity(layout: LakeLayout, seed: str, digest: str) -> Row | None:
    matches = []
    for p in (layout.reports / continuity.GROUP).glob("*.json"):
        r = read_report(layout.reports, continuity.GROUP, p.stem)
        if r["version"] == continuity.VERSION and r["seed"] == seed and r["current"] == digest:
            matches.append((r["finished"], p.stem))
    return continuity.replay(layout, max(matches)[1], seed) if matches else None


def latest(
    layout: LakeLayout, seed: str, study: str | None, count: int, watch: str | None
) -> Row | None:
    require_sha256(seed, field_name="seed")
    candidates = []
    for path in (layout.reports / GROUP / seed).glob("*.json"):
        d = read_report(layout.reports, GROUP + "/" + seed, path.stem)
        if d["version"] == VERSION and (d["study"], d["count"], d["watch"]) == (
            study,
            count,
            watch,
        ):
            candidates.append((d["asOf"], path.stem, {**d, "sha": path.stem}))
    return max(candidates)[2] if candidates else None


@within_run
def acquire(
    layout: LakeLayout,
    seed: str,
    *,
    network: bool = False,
    repair: bool = False,
    count: int = 5,
    watch: str | None = None,
    study: str | None = None,
    emit: Callable[[Row], None] = lambda _: None,
) -> Row:
    """A dated input manifest, with no template, account or mutable local paths embedded."""
    require_sha256(seed, field_name="seed")
    if study:
        require_sha256(study, field_name="study")
    if type(count) is not int or not 0 <= count <= 25:
        raise ValueError("invalid review count")
    started = datetime.now(UTC)
    checked: Row | None
    if network:
        checked = continuity.reconcile(
            layout, seed, network=True, repair=repair, count=count, watch=watch, emit=emit
        )
        bundle = checked["current"]
        data = diagnosis_center.restore(layout, bundle)
    else:
        bundle, data = diary.latest(layout, seed, market.last_cutoff(started))
        checked = _continuity(layout, seed, bundle)
    if data["sample"]:
        raise ValueError("real research bundle required")
    center = data["center"]
    history = diary.history(layout, seed)
    next_check = late.next_check(center, history, bundle, count, watch)
    fresh = (
        not (checked or {}).get("refreshError")
        and center["through"] == market.last_cutoff(started).isoformat()
    )
    enabled = network and fresh
    curve = (
        yields.capture(layout.reports, center["market"], emit)
        if enabled
        else yields.latest(layout.reports, center["market"])
    )
    enterprise = ev.current(layout.reports, data, enabled, emit)
    documents = _documents(layout.reports, center, enabled, emit)
    windows = orders.resolve(layout.reports, center, enabled, emit)
    audit = events.audit(layout, center["panel"], datetime.now(UTC))
    row = dict(
        version=VERSION,
        seed=seed,
        started=started.isoformat(),
        asOf=datetime.now(UTC).isoformat(),
        current=bundle,
        through=center["through"],
        day=center["market"]["day"],
        period=data["date"],
        network=network,
        count=count,
        watch=watch,
        continuity=checked["sha"] if checked else None,
        study=study,
        bands=bands.match(layout.reports, study),
        nextCheck=next_check.isoformat() if next_check else None,
        fresh=fresh,
        documents=documents,
        orders=windows,
        enterprise=enterprise["sha"] if enterprise else None,
        newsAudit=audit["sha"],
        curve=curve,
        history=[r["sha"] for r in history[:30]],
        **PERMISSIONS,
    )
    return {**row, "sha": save_receipt(layout.reports, GROUP + "/" + seed, row).stem}


def load(reports: Path, seed: str, digest: str) -> Row:
    require_sha256(seed, field_name="seed")
    row = read_report(reports, GROUP + "/" + seed, digest)
    if (
        row["version"] != VERSION
        or row["seed"] != seed
        or any(row.get(k) is not False for k in PERMISSIONS)
        or not datetime.fromisoformat(row["started"])
        <= datetime.fromisoformat(row["asOf"])
        <= datetime.now(UTC)
    ):
        raise ValueError("workspace clock, authority or lineage changed")
    return {**row, "sha": digest}
