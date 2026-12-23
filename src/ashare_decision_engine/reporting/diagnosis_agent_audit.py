"""Reproduce first-seen event judgments against a later pinned official-session window."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache, partial

from ashare_decision_engine.features.event_comparison import compare
from ashare_decision_engine.orchestration.diagnosis_market import load_panel
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting.diagnosis_batch import projection
from ashare_decision_engine.reporting.diagnosis_center import restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-event-comparisons"


def verified_event(layout: LakeLayout, digest: str, load: Callable[[], Row] | None = None) -> Row:
    """Only the verified public inputs of an archived event may be shared within this run."""

    def verify() -> Row:
        evidence = opinions.replay_evidence(layout, digest, base=load() if load else None)
        if evidence["news"] is None or evidence["facts"] is None:
            raise ValueError("a verified event receipt is required")
        return evidence

    return projection(("event-inputs", layout.root, layout.state_db, digest), verify)


def _calculate(layout: LakeLayout, sha: str, at: datetime, refs: list[str]) -> Row:
    panel = load_panel(layout.reports, sha)
    if at.utcoffset() is None or not datetime.fromisoformat(panel.observed) <= at <= datetime.now(
        UTC
    ):
        raise ValueError("market evidence must be available on the audit clock")
    batches: dict[str, list[str]] = defaultdict(list)
    samples = []
    if refs != sorted(set(refs)):
        raise ValueError("duplicate or unordered opinions")
    for digest in refs:
        record = read_report(layout.reports, opinions.GROUP, digest)
        if datetime.fromisoformat(record["observed"]) > at:
            raise ValueError("later opinion in history")
        if record["eventReceipt"]:
            batches[record["bundle"]].append(digest)
        else:
            # A title-only or model-free outcome never becomes a neutral control.
            samples.append({**record, "sha": digest})
    for bundle, targets in batches.items():
        # Rebuild a large historical screen at most once, and only on an evidence miss.
        load = lru_cache(maxsize=1)(partial(restore, layout, bundle, replay=True))
        try:
            for digest in targets:
                samples.append(verified_event(layout, digest, load)["item"])
        finally:
            load.cache_clear()
    result = compare(samples, panel.days, panel.prices, panel.observed)
    return dict(
        **result,
        panel=sha,
        observed=panel.observed,
        firstSession=panel.days[0],
        lastSession=panel.days[-1],
        opinions=refs,
        asOf=at.isoformat(),
    )


def audit(layout: LakeLayout, panel: str, as_of: datetime) -> Row:
    if as_of.utcoffset() is None:
        raise ValueError("explicit time zone required")
    refs = sorted(
        s["sha"] for s in opinions.history(layout) if datetime.fromisoformat(s["observed"]) <= as_of
    )
    row = _calculate(layout, panel, as_of, refs)
    return {**row, "sha": save_receipt(layout.reports, GROUP, row).stem}


def replay(layout: LakeLayout, digest: str) -> Row:
    original = read_report(layout.reports, GROUP, digest)
    row = _calculate(
        layout, original["panel"], datetime.fromisoformat(original["asOf"]), original["opinions"]
    )
    if sha256_bytes(canonical_json_bytes(row)) != digest:
        raise ValueError("comparison failed replay")
    return {**row, "sha": digest}
