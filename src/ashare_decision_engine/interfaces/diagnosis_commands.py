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
    help="Local research center. Only explicit headline analysis can call a model.",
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
        if allow_network and last_cutoff(datetime.now(UTC)) > date.fromisoformat(
            data["center"]["through"]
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
                    "day": data["center"]["market"]["day"],
                    "network": allow_network,
                    "actionable": False,
                }
            )
            if open_browser:
                Timer(0.65, webbrowser.open, args=(url,)).start()
            server.run(sockets=[sock])
