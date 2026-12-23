"""One opt-in EOD cycle. Never call a language model, send orders or start a scheduler."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

from ashare_decision_engine.features.diagnosis_focus import priority
from ashare_decision_engine.features.diagnosis_signals import MIN_COVERAGE
from ashare_decision_engine.orchestration import (
    diagnosis_filings,
    diagnosis_funding,
    diagnosis_market,
    diagnosis_month,
    diagnosis_recheck,
    stock_requests,
)
from ashare_decision_engine.orchestration.diagnosis_context import collect_context, recover_history
from ashare_decision_engine.orchestration.diagnosis_detail import detail_events
from ashare_decision_engine.orchestration.diagnosis_enrichment import apply_stock, collect_stock
from ashare_decision_engine.reporting import diagnosis_diary as diary
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_center import build_center, compose, inputs, restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage.layout import LakeLayout

type Notice = Callable[[Row], None]


def _enrich(
    layout: LakeLayout,
    data: Row,
    count: int,
    watch: str | None,
    emit: Notice,
    *,
    repeat: list[str] | None = None,
) -> Row:
    """Small explicit scope. Never roll forward a prior detail or a chart to a new session."""
    c = data["center"]
    symbols = priority(data)[:count] if repeat is None else list(repeat)
    if watch and watch in c["rows"] and watch not in symbols:
        symbols.insert(0, watch)
    existing = c.get("research", {})
    missing = [s for s in symbols if s not in c["details"] or s not in existing]

    def fetch(code: str, send: Notice) -> dict[str, Row]:
        detail = None if code in c["details"] else detail_events(layout, code, c["market"]["days"])
        context = None if code in existing else collect_context(layout, data, code)
        return collect_stock(code, send, detail=detail, context=context)

    observations = stock_requests.collect(missing, fetch, emit)
    if not observations:
        return data
    args = inputs(data)
    for code, results in observations.items():
        for event in apply_stock(code, c, args, results):
            emit(event)
    return compose(layout, **args)


def _preserve_close(layout: LakeLayout, old: Row, fresh: Row, run: Row, emit: Notice) -> Row:
    """Recover only same-session inputs. The ordinary improvement gates still run afterwards."""
    new = fresh["center"]
    if old["market"]["days"] != new["market"]["days"] or old["through"] != new["through"]:
        return fresh
    protected: dict[str, dict[str, str]] = {}
    for name in ("details", "research"):
        for code, before in old.get(name, {}).items():
            now = new.get(name, {}).get(code)
            if not now or before["sha"] == now["sha"]:
                continue
            chosen = None
            if name == "details":
                if diagnosis_recheck.keep_detail(before, now):
                    chosen = before["sha"]
            else:
                prior = before.get("prices", {})
                if (
                    prior.get("coverage", 0) >= 61
                    and not prior.get("provisional")
                    and not now.get("prices", {}).get("coverage")
                ):
                    chosen = recover_history(layout, fresh, code, before["sha"], now["sha"])
            if chosen:
                group = "reviews" if name == "details" else "contexts"
                protected.setdefault(group, {})[now["sha"]] = chosen
                emit(
                    dict(
                        stage="RECOVERED",
                        symbol=code,
                        group=group,
                        attempt=now["sha"],
                        receipt=chosen,
                        prior=before["sha"],
                    )
                )
    if not protected:
        return fresh
    args = inputs(fresh)
    run["recoveredSameDay"] = protected
    for group, replacements in protected.items():
        args[group] = sorted(replacements.get(key, key) for key in args[group])
    return compose(layout, **args)


def _fresh(layout: LakeLayout, base: Row, run: Row, emit: Notice) -> Row:
    old = base["center"]
    args = inputs(base)
    through = date.fromisoformat(run["through"])
    if run["target"] < base["date"][:7]:
        raise ValueError("monthly observation moved backwards")
    if run["target"] != base["date"][:7]:
        run["phase"] = "MONTH"

        def update(event: Row) -> None:
            if event["stage"] in {"MONTH_READY", "MONTH_FAILED"}:
                run["monthReceipt"] = event["receipt"]
            emit(event)

        monthly = diagnosis_month.rollover(layout, run["target"], emit=update)
        args.update(quality=monthly["quality"], tape=monthly["tape"])
    run["phase"] = "MARKET"
    retry_market = run["force"] and any(a["error"] or "fallback" in a for a in old["sources"])
    recheck = bool(run.get("lateCheck"))
    if recheck and diagnosis_recheck.missing_market(old):
        retry_market = True
    if old["through"] != run["through"] or retry_market:
        args["panel"] = diagnosis_market.capture(
            layout.reports, until=through, previous=old["panel"], emit=emit
        )
    run["attemptedPanel"] = args["panel"]
    panel = diagnosis_market.load_panel(layout.reports, args["panel"])
    if panel.day < old["market"]["day"]:
        raise ValueError("market observation moved backwards")
    same = panel.days == old["market"]["days"]
    run["gaps"]["market"] = [[a["provider"], a["day"]] for a in panel.clocks if a["error"]]
    if same and run["gaps"]["market"]:
        successful = {(a["provider"], a["day"]) for a in old["sources"] if not a["error"]}
        if any(tuple(pair) in successful for pair in run["gaps"]["market"]):
            raise ValueError("same-session refresh would lose market evidence")
    if recheck and not same:
        raise ValueError("late observation changed the session window")
    if recheck:
        retained = diagnosis_recheck.reusable_reviews(old)
        run["retainedReviews"] = retained
        args["reviews"] = sorted(retained.values())
    elif not same:
        args["reviews"] = []
    if panel.digest != old["panel"] or recheck:
        for name in ("contexts", "sentiments", "agents", "documents"):
            args.pop(name, None)
    run["phase"] = "FUNDAMENTALS"
    with ThreadPoolExecutor(max_workers=2) as pool:
        filings = None
        financing = None
        if not same or run["force"] or "quarterly" not in args:
            filings = pool.submit(
                diagnosis_filings.collect,
                layout.reports,
                date.fromisoformat(panel.day),
                previous=None if run["force"] else args.get("quarterly"),
                emit=emit,
            )
        if not same or run["force"] or "funding" not in args:
            financing = pool.submit(
                diagnosis_funding.collect, layout.reports, panel.days, emit=emit
            )
        if financing:
            args["funding"] = run["attemptedFunding"] = financing.result()
        if filings:
            args["quarterly"] = run["attemptedFilings"] = filings.result()
            args.pop("agents", None)
            args.pop("documents", None)
    run["phase"] = "VERIFY"
    fresh = compose(layout, **args)
    market = fresh["center"]["market"]
    if (
        fresh["date"][:7] != run["target"]
        or fresh["center"]["through"] != run["through"]
        or market["quoted"] < len(fresh["stocks"]) * MIN_COVERAGE
    ):
        raise ValueError("incomplete coverage or mixed update dates")
    for section in ("quarterly", "funding"):
        rows = fresh["center"][section]
        run["gaps"][section] = [s.get("job") or s["day"] for s in rows["sources"] if s["error"]]
        if same and section in old and rows["complete"] < old[section]["complete"]:
            raise ValueError("same-session refresh would lose verified data")
    return fresh


@within_run
def cycle(
    layout: LakeLayout,
    seed: str,
    *,
    network: bool = False,
    through: date | None = None,
    force: bool = False,
    revisit: bool = False,
    repair: bool = False,
    count: int = 0,
    watch: str | None = None,
    emit: Notice = lambda _: None,
) -> tuple[str, Row, Row]:
    start = datetime.now(UTC)
    today = diagnosis_market.last_cutoff(start)
    until = through or today
    if until > today or type(count) is not int or not 0 <= count <= 25:
        raise ValueError("invalid completed day or review count")
    original, base = diary.latest(layout, seed, until)
    center = base["center"]
    target = diagnosis_month.target(until, start)
    if watch and watch not in center["rows"]:
        raise ValueError("watch symbol outside current archive")
    refresh = bool(
        force
        or center["through"] != until.isoformat()
        or target != base["date"][:7]
        or "quarterly" not in center
        or "funding" not in center
    )
    run: Row = dict(
        seed=seed,
        previous=original,
        started=start.isoformat(),
        through=until.isoformat(),
        target=target,
        watch=watch,
        count=count,
        force=force,
        phase="PLAN",
        gaps={},
    )
    recheck = False
    if repair and (force or through is not None):
        raise ValueError("gap repair requires the current window, without a forced rebuild")
    if (revisit or repair) and not refresh and through is None:
        due = diagnosis_recheck.next_check(
            center, diary.history(layout, seed), original, count, watch
        )
        if due is not None and (repair or start >= due):
            run.update(lateCheck=diagnosis_recheck.VERSION, due=due.isoformat())
            if repair:
                run["requestedRepair"] = True
            recheck = refresh = True
    emit({**run, "stage": "PLAN", "refresh": refresh, "network": network})
    if not network:
        return original, base, run
    try:
        fresh = _fresh(layout, base, run, emit) if refresh else base
        # A historical date is a reconstruction only. Never enrich it with live titles.
        if until == today and (watch or (refresh and count)):
            run["phase"] = "SHORTLIST"
            fresh = _enrich(
                layout,
                fresh,
                count if refresh else 0,
                watch,
                emit,
                repeat=diagnosis_recheck.scope(center) if recheck else None,
            )
        if recheck:
            fresh = _preserve_close(layout, center, fresh, run, emit)
        if recheck and not diagnosis_recheck.improves(center, fresh["center"], run):
            run["phase"] = "UNCHANGED"
            entry = diary.publish(layout, run, original, base, error=None)
            emit({**entry, "stage": "REUSED"})
            return original, base, entry
        if fresh is base:
            for item in diary.history(layout, seed):
                if (
                    not item["error"]
                    and item["bundle"] == original
                    and item["through"] == run["through"]
                ):
                    emit({**item, "stage": "REUSED"})
                    return original, base, item
            digest = original
        else:
            run["phase"] = "ARCHIVE"
            _, receipt = build_center(layout, fresh)
            digest = receipt.stem
            if restore(layout, digest, replay=True) != fresh:
                raise ValueError("new archive failed replay")
        run["phase"] = "CURRENT"
        entry = diary.publish(layout, run, digest, fresh, error=None)
    except Exception as exc:
        # Only a stable stage and class leave the update boundary. Source receipts are retained.
        entry = diary.publish(layout, run, original, base, error=type(exc).__name__)
        emit({**entry, "stage": "REFRESH_FAILED", "mode": "ARCHIVED"})
        return original, base, entry
    emit({**entry, "stage": "PUBLISHED"})
    return digest, fresh, entry
