"""Build, inspect, replay and serve the V1.2 single-stock research center."""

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
    help="Single-stock research center. No orders or model calls.", no_args_is_help=True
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

        _, layout = _context(root)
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
            center = create_center(layout, bundle, data, port=actual, network=allow_network)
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
