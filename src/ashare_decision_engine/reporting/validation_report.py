"""Read-only monthly and live review of immutable trial checkpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from math import isfinite
from pathlib import Path

from ashare_decision_engine.backtest import validation_accounts, validation_review
from ashare_decision_engine.backtest.validation_plan import HORIZONS, PROTOCOL, VERSION
from ashare_decision_engine.backtest.validation_reconciliation import reconcile
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.diagnosis_market import load_panel
from ashare_decision_engine.reporting import diagnosis_agent_audit as audit
from ashare_decision_engine.reporting import validation_controls, validation_news
from ashare_decision_engine.reporting import validation_journal as journal
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "validation-reviews"
CASES = "validation-events"


def event_cases(layout: LakeLayout, signal: Row, *, save: bool, verify: bool = False) -> list[Row]:
    root = layout.reports
    digest = signal["newsAudit"]
    folder = root / CASES / digest
    if not verify and folder.is_dir():
        paths = list(folder.glob("*.json"))
        if len(paths) > 1:
            raise ValueError("conflicting model reviews")
        if paths:
            cached = read_report(root, CASES + "/" + digest, paths[0].stem)
            if (
                cached["audit"] != digest
                or cached["panel"] != signal["panel"]
                or cached["version"] != VERSION
            ):
                raise ValueError("unrelated event outcomes")
            return list(cached["examples"])
    examples = validation_news.examples(layout, load_panel(root, signal["panel"]), digest)
    if save:
        record = dict(
            version=VERSION, audit=digest, panel=signal["panel"], examples=examples, **PERMISSIONS
        )
        save_receipt(root, CASES + "/" + digest, record)
    return examples


def merge_examples(batches: list[list[Row]]) -> list[Row]:
    """Pin each horizon on its first verified observation, even after a rolling panel expires."""
    by_opinion: dict[str, Row] = {}
    for batch in batches:
        for example in batch:
            opinion = example["opinion"]
            old = by_opinion.get(opinion)
            if old is None:
                by_opinion[opinion] = example
                continue
            if any(
                old[k] != example[k] for k in ("receipt", "events", "day", "observed", "symbol")
            ):
                raise ValueError("event identity changed")
            results = []
            for a, b in zip(old["outcomes"], example["outcomes"], strict=True):
                if a["sessions"] != b["sessions"]:
                    raise ValueError("event horizons changed")
                if a["status"] == "OBSERVED" or b["status"] == "OUTSIDE_WINDOW":
                    results.append(a if a["status"] != "PENDING" else b)
                else:
                    results.append(b)
            by_opinion[opinion] = dict(old, outcomes=results)
    return sorted(by_opinion.values(), key=lambda e: (e["observed"], e["opinion"]), reverse=True)


def market_context(examples: list[Row], items: list[Row]) -> list[Row]:
    """Context only. Use the earliest sealed R6 tape covering the exact case window."""
    windows: dict[tuple[str, str, int], Row] = {}
    for item in items:
        if item["kind"] != "SIGNAL":
            continue
        tape = item["data"]["r6"].get("tail", [])
        if not tape:
            continue
        dates = [d for d, _ in tape]
        if dates != sorted(set(dates)) or dates[-1] != item["data"]["day"]:
            raise ValueError("misdated index context")
        for h in HORIZONS:
            for (start, a), (end, b) in zip(tape[:-h], tape[h:], strict=True):
                first, last = float(a), float(b)
                if not 0 < first < 1e8 or not 0 < last < 1e8:
                    raise ValueError("invalid index mark")
                windows.setdefault(
                    (start, end, h),
                    dict(
                        series="H00906",
                        change=last / first - 1,
                        asOf=item["asOf"],
                        index=item["inputs"]["index"],
                    ),
                )

    def add(outcome: Row) -> Row:
        if outcome["status"] != "OBSERVED":
            return outcome
        window = windows.get((outcome["start"], outcome["end"], outcome["sessions"]))
        if window is None:
            return outcome
        difference = outcome["change"] - window["change"]
        if not isfinite(difference):
            raise ValueError("invalid event context")
        return {**outcome, "market": dict(window, difference=difference)}

    return [dict(example, outcomes=[add(r) for r in example["outcomes"]]) for example in examples]


def _closed(items: list[Row], results: list[Row]) -> list[Row]:
    """Use the first subsequent official mark as proof of month-end, never later performance."""
    output = []
    for m in results:
        if not m["closed"]:
            continue
        proof = next(
            item for item in items if item["kind"] == "CLOSE" and item["data"]["day"] > m["through"]
        )
        output.append(
            dict(
                version=VERSION,
                seed=items[0]["seed"],
                inception=items[0]["sha"],
                verifiedBy=proof["sha"],
                month=m["month"],
                review=m,
                **PERMISSIONS,
            )
        )
    return output


def close_months(
    root: Path, items: list[Row], results: list[Row], *, save: bool = True
) -> list[Row]:
    refs = []
    for row in _closed(items, results):
        folder = journal.CLOSED + "/" + row["seed"] + "/" + row["month"]
        desired = sha256_bytes(canonical_json_bytes(row))
        if any(f.stem != desired for f in (root / folder).glob("*.json")):
            raise ValueError("closed monthly evidence changed")
        key = desired
        if save:
            save_receipt(root, folder, row)
        elif not (root / folder / (key + ".json")).exists():
            continue
        if read_report(root, folder, key) != row:
            raise ValueError("inconsistent monthly summary")
        refs.append(dict(month=row["month"], sha=key))
    return refs


def latest_run(root: Path, seed: str) -> Row | None:
    group = journal.RUNS + "/" + seed
    records = []
    for p in (root / group).glob("*.json"):
        row = read_report(root, group, p.stem)
        if row["seed"] != seed or row["version"] != VERSION:
            raise ValueError("incompatible update evidence")
        records.append(
            dict(
                sha=p.stem,
                reason=row.get("reason"),
                peerReview=row.get("peerReview"),
                **{k: row[k] for k in ("observed", "day", "stage", "error", "status", "workspace")},
            )
        )
    return max(records, key=lambda x: x["observed"], default=None)


@within_run
def build(layout: LakeLayout, seed: str, *, save: bool = False, verify: bool = False) -> Row:
    items = journal.load(layout.reports, seed)
    if not items:
        raise ValueError("no registered trial yet")
    if verify:
        from ashare_decision_engine.orchestration import validation_cycle

        trial = validation_cycle.verify(layout, seed, items)
    else:
        trial = validation_accounts.replay(items)
        reconcile(trial, items)
    signal = journal.previous_signal(items)
    if signal is None:
        raise ValueError("missing inception record")
    now = datetime.now(UTC)
    fresh = {}
    if trial.pending:
        day = (
            signal["nextSession"]
            or (date.fromisoformat(signal["day"]) + timedelta(days=1)).isoformat()
        )
        selected = validation_news.eligible(layout, signal, day, now)
        fresh = validation_news.evidence(layout, signal, day, now, selected, trial.seen)
    audits = []
    batches = []
    for item in items:
        if item["kind"] != "SIGNAL":
            continue
        x = item["data"]
        report = read_report(layout.reports, audit.GROUP, x["newsAudit"])
        if (
            report["panel"] != x["panel"]
            or report["newsWeight"] != 0
            or report["lastSession"] != x["day"]
        ):
            raise ValueError("changed model context")
        audits.append(report)
        batches.append(event_cases(layout, x, save=save, verify=verify))
    report = audits[-1]
    cases = market_context(merge_examples(batches), items)
    stats = validation_review.review(trial)
    closes = [r for r in items if r["kind"] == "CLOSE"]
    last = items[-1]
    matched = validation_news.paired_history(audits)
    data = dict(
        version=VERSION,
        seed=seed,
        protocol=PROTOCOL,
        asOf=now.isoformat(),
        start=items[0]["data"]["day"],
        first=items[0]["sha"],
        through=trial.day,
        last=last["sha"],
        lastObserved=last["asOf"],
        total=len(items),
        signal=signal,
        registered=bool(trial.pending),
        preview=validation_review.pending(trial, fresh),
        currentNews=fresh,
        eventAudit={
            k: report[k] for k in ("asOf", "coverage", "horizons", "firstSession", "lastSession")
        },
        examples=cases,
        matched=matched,
        peerReview=validation_controls.track(layout, items, matched, now, verify=verify),
        latestRun=latest_run(layout.reports, seed),
        inputs=next(r["inputs"] for r in reversed(items) if r["kind"] == "SIGNAL"),
        marks=closes[-1]["inputs"] if closes else None,
        settlements=[
            dict(
                sha=c["sha"],
                asOf=c["asOf"],
                panel=c["inputs"]["panel"],
                days=c["data"]["sessions"],
                sources=c["data"]["sources"],
            )
            for c in closes
        ],
        signals=[
            dict(
                sha=r["sha"],
                day=r["data"]["day"],
                asOf=r["asOf"],
                workspace=r["inputs"].get("workspace"),
                panel=r["data"]["panel"],
                formation=r["data"]["formation"],
                budget=r["data"]["r6"]["target"],
                index=r["inputs"].get("index"),
                quotes=r["inputs"].get("quotes", {}),
                newsAudit=r["data"]["newsAudit"],
            )
            for r in items
            if r["kind"] == "SIGNAL"
        ],
        **stats,
        daily=[
            dict(rule=name, cost=cost, **r)
            for (name, cost), book in trial.books.items()
            for r in book.daily
        ],
        trades=[
            dict(rule=name, cost=cost, **r)
            for (name, cost), book in trial.books.items()
            for r in book.trades
        ],
        decisions=[
            dict(
                day=row["day"],
                signal=row["signal"]["day"] if row["signal"] else None,
                news=row["news"],
            )
            for row in trial.history
        ],
        **PERMISSIONS,
    )
    data["closedReceipts"] = close_months(layout.reports, items, stats["months"], save=save)
    if save:
        key = save_receipt(layout.reports, GROUP, data).stem
        return {**data, "sha": key}
    return data
