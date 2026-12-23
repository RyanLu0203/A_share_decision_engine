"""Build, inspect, replay and serve the single-stock research center."""

from __future__ import annotations

import json
import socket
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Timer
from typing import Annotated, Any

import typer

from ashare_decision_engine.interfaces.daily_intake_cli import _context

app = typer.Typer(
    help="Local research center. Only explicitly authorized headline or event analysis can call a model.",
    no_args_is_help=True,
)
Root = Annotated[Path | None, typer.Option(help="Repository root override.")]


def _show(data: dict[str, Any]) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, allow_nan=False))


@contextmanager
def _guard() -> Iterator[None]:
    try:
        yield
    except (
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        ArithmeticError,
        OSError,
        ImportError,
        IndexError,
    ) as e:
        typer.echo(
            f"Research stopped ({type(e).__name__}). Check pinned receipts, scope, dates and dependencies.",
            err=True,
        )
        raise typer.Exit(1) from None


@app.command()
def market(
    root: Root = None,
    through: str | None = None,
    previous: str | None = None,
    allow_network: bool = False,
) -> None:
    """Acquire the last 61 sessions through a completed Shanghai date."""
    if not allow_network:
        raise typer.BadParameter("market acquisition requires --allow-network")
    from ashare_decision_engine.orchestration.diagnosis_market import capture, load_panel

    with _guard():
        _, layout = _context(root)
        ref = capture(
            layout.reports,
            until=date.fromisoformat(through) if through else None,
            previous=previous,
            emit=_show,
        )
        load_panel(layout.reports, ref)


@app.command()
def financing(panel: str, root: Root = None, allow_network: bool = False) -> None:
    """Observe the previous five completed margin financing sessions."""
    if not allow_network:
        raise typer.BadParameter("financing data requires --allow-network")
    from ashare_decision_engine.orchestration import diagnosis_funding, diagnosis_market

    with _guard():
        _, layout = _context(root)
        market = diagnosis_market.load_panel(layout.reports, panel)
        diagnosis_funding.collect(layout.reports, market.days, emit=_show)


@app.command()
def filings(
    panel: str, root: Root = None, previous: str | None = None, allow_network: bool = False
) -> None:
    """Collect cumulative filings for the last session in a verified market panel."""
    if not allow_network:
        raise typer.BadParameter("filing collection requires --allow-network")
    from ashare_decision_engine.orchestration import diagnosis_filings, diagnosis_market

    with _guard():
        _, layout = _context(root)
        day = diagnosis_market.load_panel(layout.reports, panel).day
        diagnosis_filings.collect(
            layout.reports, date.fromisoformat(day), previous=previous, emit=_show
        )


@app.command()
def collect(symbol: str, panel: str, root: Root = None, allow_network: bool = False) -> None:
    """Preview public observations for one symbol and publish a detail receipt."""
    if not allow_network:
        raise typer.BadParameter("single-stock acquisition requires --allow-network")
    from ashare_decision_engine.orchestration.diagnosis_detail import detail_events
    from ashare_decision_engine.orchestration.diagnosis_market import load_panel

    with _guard():
        _, layout = _context(root)
        board = load_panel(layout.reports, panel)
        for item in detail_events(layout, symbol, board.days):
            _show(item)


@app.command()
def context(symbol: str, bundle: str, root: Root = None, allow_network: bool = False) -> None:
    """Fetch public unadjusted candles and news titles for one stock in a pinned center."""
    if not allow_network:
        raise typer.BadParameter("context requires --allow-network")
    from ashare_decision_engine.orchestration.diagnosis_context import collect_context
    from ashare_decision_engine.reporting.diagnosis_center import restore

    with _guard():
        _, layout = _context(root)
        data = restore(layout, bundle)
        for event in collect_context(layout, data, symbol):
            _show(event)


@app.command()
def sentiment(
    symbol: str,
    bundle: str,
    context: str,
    root: Root = None,
    allow_paid_call: bool = False,
    allow_source_transmission: bool = False,
) -> None:
    """One paid analysis of a bounded, reviewable list of public titles. Default is preview."""
    from ashare_decision_engine.features.headline_sentiment import prompt_input
    from ashare_decision_engine.reporting.diagnosis_center import restore
    from ashare_decision_engine.reporting.diagnosis_research import research

    with _guard():
        repo, layout = _context(root)
        data = restore(layout, bundle)
        news = research(layout, data, symbol, context, data["center"]["details"].get(symbol))[
            "news"
        ]
        if not (allow_paid_call and allow_source_transmission):
            _show(dict(stage="PREVIEW", external_call=False, **prompt_input(news)))
            return
        from ashare_decision_engine.orchestration.diagnosis_sentiment import analyze

        result = analyze(
            layout,
            news,
            repo=repo,
            allow_paid_call=allow_paid_call,
            allow_source_transmission=allow_source_transmission,
        )
        _show(result)
        if result.get("error"):
            raise typer.Exit(1)


@app.command()
def build(
    root: Root = None,
    sample: bool = False,
    quality: str | None = None,
    tape: str | None = None,
    flow: str | None = None,
    caps: str | None = None,
    panel: str | None = None,
    quarterly: str | None = None,
    funding: str | None = None,
    document: Annotated[
        list[str] | None, typer.Option(help="Verified issuer PDF research receipt.")
    ] = None,
    agent: Annotated[
        list[str] | None, typer.Option(help="Verified event research receipt.")
    ] = None,
    detail: Annotated[
        list[str] | None, typer.Option(help="Detail digest. Repeat once per stock.")
    ] = None,
    context: Annotated[
        list[str] | None, typer.Option(help="Chart/news receipt, one per stock.")
    ] = None,
    sentiment: Annotated[
        list[str] | None, typer.Option(help="Verified headline labels, one per stock.")
    ] = None,
) -> None:
    """Generate an offline single-stock center from receipts or fictional examples."""
    from ashare_decision_engine.reporting.diagnosis_center import build_center, compose, summary

    with _guard():
        _, layout = _context(root)
        data = compose(
            layout,
            sample=sample,
            quality=quality,
            tape=tape,
            flow=flow,
            caps=caps,
            panel=panel,
            reviews=detail,
            contexts=context,
            sentiments=sentiment,
            quarterly=quarterly,
            funding=funding,
            agents=agent,
            documents=document,
        )
        html, receipt = build_center(layout, data)
        report = summary(data)
        _show(
            {
                k: report[k]
                for k in (
                    "day",
                    "month",
                    "stockCount",
                    "ready",
                    "sample",
                    "stateCounts",
                    "execution_authorized",
                )
            }
            | dict(bundle=receipt.stem, html=str(html), receipt=str(receipt))
        )


@app.command()
def shortlist(
    bundle: str,
    root: Root = None,
    count: Annotated[int, typer.Option(min=0, help="Maximum missing daily reviews.")] = 5,
    monthly_charts: bool = False,
    allow_network: bool = False,
) -> None:
    """Preview the selection, or enrich a new dated archive using only public sources."""
    from ashare_decision_engine.orchestration.diagnosis_shortlist import shortlist as prepare
    from ashare_decision_engine.reporting.diagnosis_center import restore

    with _guard():
        _, layout = _context(root)
        for event in prepare(
            layout,
            restore(layout, bundle),
            count=count,
            monthly_charts=monthly_charts,
            network=allow_network,
        ):
            _show(event)


@app.command()
def replay(receipt: str, root: Root = None, single: bool = False) -> None:
    """Offline replay of the full daily bundle or an individual saved review."""
    from ashare_decision_engine.reporting.diagnosis_center import replay_review, restore

    with _guard():
        _, layout = _context(root)
        if single:
            _show(replay_review(layout, receipt))
        else:
            data = restore(layout, receipt, replay=True)
            _show(
                {
                    "verified": receipt,
                    "day": data["center"]["market"]["day"],
                    "stocks": len(data["stocks"]),
                    "sample": data["sample"],
                    "actionable": False,
                }
            )


@app.command()
def serve(
    bundle: str,
    root: Root = None,
    port: Annotated[int, typer.Option(min=0, max=65535)] = 8766,
    allow_network: bool = False,
    open_browser: bool = False,
    daily: bool = False,
    workbench: bool = False,
    study: str | None = None,
    review_count: Annotated[int, typer.Option(min=0, max=25)] = 5,
    watch: str | None = None,
    validation: bool = False,
    development: str | None = None,
) -> None:
    """Serve a pinned center on 127.0.0.1. Public lookups require --allow-network."""
    from ashare_decision_engine.orchestration.diagnosis_market import capture, last_cutoff
    from ashare_decision_engine.reporting.diagnosis_center import (
        build_center,
        refresh,
        restore,
    )

    with _guard():
        import uvicorn

        from ashare_decision_engine.interfaces.diagnosis_service import create_center

        repo, layout = _context(root)
        data = restore(layout, bundle)
        if allow_network and data["sample"]:
            raise typer.BadParameter("no network for fictional examples")
        if validation and not (workbench and allow_network):
            raise typer.BadParameter(
                "--validation needs --workbench --allow-network, use diagnose validation for offline review"
            )
        if development and not (validation and study):
            raise typer.BadParameter("--development requires --validation and its V2 --study")
        if study and not workbench:
            raise typer.BadParameter("--study requires --workbench")
        if workbench and data["sample"]:
            raise typer.BadParameter("workbench needs a public market lineage")
        if daily and not allow_network:
            raise typer.BadParameter("--daily requires --allow-network")
        if (
            allow_network
            and not daily
            and not workbench
            and last_cutoff(datetime.now(UTC)) > date.fromisoformat(data["center"]["through"])
        ):
            try:
                new = capture(layout.reports, previous=data["center"]["panel"], emit=_show)
                fresh = refresh(layout, data, new)
                _, receipt = build_center(layout, fresh)
                data, bundle = fresh, receipt.stem
            except (OSError, ValueError, ImportError, RuntimeError, KeyError, TypeError):
                allow_network = False
                _show({"stage": "REFRESH_FAILED", "mode": "ARCHIVED", "bundle": bundle})
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))
            actual = sock.getsockname()[1]
            visible_day = data["center"]["market"]["day"]
            center: Any
            if workbench:
                if allow_network:
                    from ashare_decision_engine.interfaces.diagnosis_live import Workbench

                    center = Workbench(
                        layout,
                        repo,
                        bundle,
                        port=actual,
                        count=review_count,
                        watch=watch,
                        study=study,
                        emit=_show,
                        validation=validation,
                        development=development,
                    )
                    bundle, visible_day = center.record["current"], center.record["day"]
                else:
                    from ashare_decision_engine.orchestration import diagnosis_workspace as ws
                    from ashare_decision_engine.reporting import diagnosis_workbench as desk

                    record = ws.latest(layout, bundle, study, review_count, watch) or ws.acquire(
                        layout, bundle, count=review_count, watch=watch, study=study
                    )
                    data = desk.compose(layout, bundle, record["sha"])
                    bundle, visible_day = record["current"], record["day"]
                    center = create_center(
                        layout, bundle, data, port=actual, network=False, repo=repo
                    )
            elif daily:
                from ashare_decision_engine.interfaces.diagnosis_roll import DailyCenter

                center = DailyCenter(
                    layout, repo, bundle, port=actual, count=review_count, watch=watch, emit=_show
                )
                bundle, visible_day, allow_network = center.bundle, center.day, center.online
            else:
                center = create_center(
                    layout, bundle, data, port=actual, network=allow_network, repo=repo
                )
            url = f"http://127.0.0.1:{actual}/"
            server = uvicorn.Server(
                uvicorn.Config(center, access_log=False, log_level="warning", proxy_headers=False)
            )
            _show(
                {
                    "stage": "LOCAL",
                    "url": url,
                    "bundle": bundle,
                    "day": visible_day,
                    "network": allow_network,
                    "actionable": False,
                }
            )
            if open_browser:
                Timer(0.65, webbrowser.open, args=(url,)).start()
            server.run(sockets=[sock])


@app.command()
def agent(
    symbol: str,
    bundle: str,
    root: Root = None,
    allow_paid_call: bool = False,
    allow_source_transmission: bool = False,
    context: str | None = None,
) -> None:
    """Save an independent opinion. Both approvals are required to transmit public evidence."""
    from ashare_decision_engine.features.event_research import background, public_input
    from ashare_decision_engine.orchestration import diagnosis_agent
    from ashare_decision_engine.reporting import diagnosis_opinions as opinions
    from ashare_decision_engine.reporting.diagnosis_center import restore
    from ashare_decision_engine.reporting.diagnosis_research import research

    if allow_paid_call != allow_source_transmission:
        raise typer.BadParameter("both transmission and payment must be explicitly authorized")
    with _guard():
        repo, layout = _context(root)
        data = restore(layout, bundle, replay=True)
        c = data["center"]
        if data["sample"] or symbol not in c["rows"]:
            raise ValueError("real stock needed")
        detail = c["details"].get(symbol)
        sources = (
            research(layout, data, symbol, context, detail)
            if context
            else c.get("research", {}).get(symbol)
        )
        facts = background(data, symbol)
        news = sources["news"] if sources else None
        model = None
        if news and news["items"]:
            _show(dict(stage="PREVIEW", external_call=False, public=public_input(news, facts)))
            if allow_paid_call:
                model = diagnosis_agent.study(
                    layout,
                    news,
                    facts,
                    repo=repo,
                    allow_paid_call=True,
                    allow_source_transmission=True,
                )
            else:
                model = diagnosis_agent.cached(layout, news, facts)
        elif allow_paid_call:
            raise typer.BadParameter("eligible public headlines are required")
        failure = model if model and model.get("error") else None
        if failure:
            model = None
        entry = opinions.save(
            layout, data, bundle, symbol, detail=detail, context=sources, model=model
        )
        _show(dict(stage="FINAL", history=entry, evidence=model, failure=failure))
        if failure:
            raise typer.Exit(1)


@app.command("agent-history")
def agent_history(root: Root = None, symbol: str | None = None, receipt: str | None = None) -> None:
    """Read saved judgments or reproduce one from its original sources, fully offline."""
    from ashare_decision_engine.reporting import diagnosis_opinions as opinions

    with _guard():
        _, layout = _context(root)
        if receipt:
            _show(opinions.replay(layout, receipt))
        else:
            _show({"history": opinions.history(layout, symbol)})


@app.command()
def update(
    bundle: str,
    root: Root = None,
    through: str | None = None,
    allow_network: bool = False,
    force: bool = False,
    repair: bool = False,
    review_count: Annotated[int, typer.Option(min=0, max=25)] = 5,
    watch: str | None = None,
) -> None:
    """Plan by default. On opt-in, reconcile the latest complete month and daily evidence."""
    from ashare_decision_engine.orchestration.diagnosis_daily import cycle

    with _guard():
        _, layout = _context(root)
        _, _, run = cycle(
            layout,
            bundle,
            network=allow_network,
            through=date.fromisoformat(through) if through else None,
            force=force,
            repair=repair,
            revisit=through is None,
            count=review_count,
            watch=watch,
            emit=_show,
        )
        if run.get("error"):
            raise typer.Exit(1)


@app.command()
def history(bundle: str, root: Root = None) -> None:
    """Read successes and failed attempts in one daily archive family. No network."""
    from ashare_decision_engine.reporting.diagnosis_diary import history as list_days

    with _guard():
        _, layout = _context(root)
        _show({"days": list_days(layout, bundle)})


@app.command()
def documents(symbol: str, bundle: str, root: Root = None, allow_network: bool = False) -> None:
    """Verify the latest supported quarterly PDF and up to three pinned announcements."""
    from ashare_decision_engine.orchestration import diagnosis_documents
    from ashare_decision_engine.reporting.diagnosis_center import restore

    with _guard():
        _, layout = _context(root)
        data = restore(layout, bundle)
        if data["sample"]:
            raise typer.BadParameter("requires observed news")
        center = data["center"]
        news = center["research"][symbol]["news"]
        q = center.get("quarterly", {}).get("rows", {}).get(symbol)
        if not allow_network:
            _show(
                dict(
                    stage="PLAN",
                    external=False,
                    documents=diagnosis_documents._plan(
                        symbol, news, q, center["details"].get(symbol)
                    ),
                )
            )
            return
        diagnosis_documents.collect(
            layout.reports, news, q, detail=center["details"].get(symbol), emit=_show
        )


@app.command("agent-audit")
def agent_audit(
    root: Root = None,
    panel: str | None = None,
    as_of: str | None = None,
    receipt: str | None = None,
) -> None:
    """Compare matched forward paths only after an explicit observation clock. Never call a model."""
    from ashare_decision_engine.reporting import diagnosis_agent_audit as audit

    with _guard():
        _, layout = _context(root)
        if receipt and not panel and not as_of:
            _show(audit.replay(layout, receipt))
        elif panel and as_of and not receipt:
            _show(audit.audit(layout, panel, datetime.fromisoformat(as_of)))
        else:
            raise typer.BadParameter(
                "supply --panel with --as-of (ISO timestamp and offset), or --receipt"
            )


@app.command()
def continuity(
    bundle: str,
    root: Root = None,
    allow_network: bool = False,
    limit: Annotated[int, typer.Option(min=0, max=60)] = 10,
    review_count: Annotated[int, typer.Option(min=0, max=25)] = 5,
    watch: str | None = None,
) -> None:
    """Audit verified sessions. With opt-in, refresh and fill missed closes without calling a model."""
    from ashare_decision_engine.orchestration.diagnosis_continuity import reconcile

    with _guard():
        _, layout = _context(root)
        result = reconcile(
            layout,
            bundle,
            network=allow_network,
            limit=limit,
            count=review_count,
            watch=watch,
            emit=_show,
        )
        _show(result)
        if result["refreshError"] or result["missing"] or result["through"] != result["until"]:
            raise typer.Exit(1)


@app.command("enterprise")
def enterprise(
    bundle: str,
    root: Root = None,
    receipt: str | None = None,
    allow_network: bool = False,
    symbol: str | None = None,
) -> None:
    """Reconcile the annual EV/EBITDA bridge. No network or external model by default."""
    from ashare_decision_engine.orchestration import diagnosis_enterprise as bridge
    from ashare_decision_engine.reporting.diagnosis_center import restore

    if receipt and allow_network:
        raise typer.BadParameter("choose an archived observation or collect a new one")
    with _guard():
        _, layout = _context(root)
        data = restore(layout, bundle)
        if data["sample"]:
            raise ValueError("a public market bundle is required")
        if symbol and symbol not in data["center"]["rows"]:
            raise ValueError("unknown stock")
        result = (
            bridge.load(layout.reports, data, receipt)
            if receipt
            else bridge.current(layout.reports, data, allow_network, _show)
        )
        if not result:
            _show({"status": "MISSING", "period": data["period"]})
            raise typer.Exit(1)
        _show(
            {
                **{k: v for k, v in result.items() if k != "rows"},
                "symbol": symbol,
                "detail": result["rows"][symbol] if symbol else None,
            }
        )
        if any(n["error"] for n in result["sources"]):
            raise typer.Exit(1)


@app.command("workspace")
def workspace(
    seed: str,
    root: Root = None,
    allow_network: bool = False,
    study: str | None = None,
    receipt: str | None = None,
    replay: str | None = None,
    watch: str | None = None,
    review_count: Annotated[int, typer.Option(min=0, max=25)] = 5,
) -> None:
    """Create a portable V2 snapshot or fully replay a pinned offline release."""
    from ashare_decision_engine.orchestration import diagnosis_workspace as ws
    from ashare_decision_engine.reporting import diagnosis_workbench as desk

    if sum([bool(receipt), bool(replay), allow_network]) > 1 or ((receipt or replay) and study):
        raise typer.BadParameter("choose one of acquisition, pinned inputs or offline replay")
    with _guard():
        _, layout = _context(root)
        if replay:
            verified = desk.replay(layout, replay)
            if verified["seed"] != seed:
                raise ValueError("different lineage")
            _show(dict(status="VERIFIED", **verified))
            return
        if not receipt:
            receipt = ws.acquire(
                layout,
                seed,
                study=study,
                network=allow_network,
                count=review_count,
                watch=watch,
                emit=_show,
            )["sha"]
        view = desk.compose(layout, seed, receipt)
        page, manifest = desk.publish_view(layout, view)
        _show(dict(page=str(page), receipt=manifest.stem, **desk.summary(view)))


@app.command("paper")
def paper_review(
    seed: str, root: Root = None, settle: bool = False, allow_network: bool = False
) -> None:
    """Replay local positions and monthly attribution. Only --settle can post due paper closes."""
    from ashare_decision_engine.orchestration import (
        diagnosis_market as market,
    )
    from ashare_decision_engine.orchestration import (
        diagnosis_paper as paper,
    )
    from ashare_decision_engine.reporting import diagnosis_diary as diary

    if settle != allow_network:
        raise typer.BadParameter(
            "use --settle with --allow-network for public quote reconciliation"
        )
    with _guard():
        _, layout = _context(root)
        if settle:
            bundle, data = diary.latest(layout, seed, market.last_cutoff(datetime.now(UTC)))
            _show(paper.settle(layout, seed, bundle, data, emit=_show))
        _show(paper.replay(layout, seed))


@app.command("validation")
def validation_review(
    seed: str,
    root: Root = None,
    study: str | None = None,
    development: str | None = None,
    workspace: str | None = None,
    allow_network: bool = False,
    verify: bool = False,
    watch: str | None = None,
) -> None:
    """Review the independent C/R6 journal. Optional public refresh never calls a model."""
    from ashare_decision_engine.interfaces.validation_render import render
    from ashare_decision_engine.orchestration import diagnosis_workspace as ws
    from ashare_decision_engine.orchestration import validation_cycle
    from ashare_decision_engine.reporting import validation_development as archive
    from ashare_decision_engine.reporting import validation_report as report
    from ashare_decision_engine.reporting.diagnosis_evidence import publish

    if (workspace or watch) and not allow_network:
        raise typer.BadParameter("offline review only consumes the sealed journal")
    if development and not study:
        raise typer.BadParameter("give the matching --study for --development")
    if workspace and watch:
        raise typer.BadParameter("a pinned workspace already defines its watch list")
    with _guard():
        _, layout = _context(root)
        history = archive.load(layout.reports, development, study) if development else None
        run = None
        if allow_network:
            if not workspace:
                workspace = ws.acquire(
                    layout, seed, study=study, network=True, count=5, watch=watch, emit=_show
                )["sha"]
            run = validation_cycle.update(layout, seed, workspace, network=True, emit=_show)
            _show(run)
        summary = report.build(layout, seed, save=True, verify=verify)
        page = publish(
            layout.reports, report.GROUP, render(summary, history, standalone=True), "html"
        )
        _show(
            dict(
                status="VERIFIED" if verify else "ARCHIVED",
                through=summary["through"],
                registered=summary["registered"],
                first=summary["first"],
                last=summary["last"],
                sessions=(summary["cumulative"] or {}).get("days", 0),
                closed=summary["closedReceipts"],
                receipt=summary["sha"],
                page=str(page),
            )
        )
        if run and run["status"] in {"PARTIAL", "BLOCKED"}:
            raise typer.Exit(1)
