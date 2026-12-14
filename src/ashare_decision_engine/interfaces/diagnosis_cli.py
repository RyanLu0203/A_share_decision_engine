"""Explicit, local-only builds of the portable V1 demo."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from ashare_decision_engine.interfaces.daily_intake_cli import _context


def demo(
    sample: Annotated[bool, typer.Option(help="Only fictional interface fixtures.")] = False,
    quality: Annotated[str | None, typer.Option(help="Monthly quality report SHA-256.")] = None,
    tape: Annotated[str | None, typer.Option(help="Display receipt SHA-256.")] = None,
    flow: Annotated[str | None, typer.Option(help="V4 report SHA-256.")] = None,
    caps: Annotated[str | None, typer.Option(help="Capped account receipt SHA-256.")] = None,
    root: Annotated[Path | None, typer.Option(help="Repository root override.")] = None,
) -> None:
    """Build an offline, research-only stock diagnosis workbench."""
    from ashare_decision_engine.reporting.diagnosis_demo import assemble, build

    if sample == bool(quality) or (sample and any((tape, flow, caps))) or (caps and not flow):
        raise typer.BadParameter(
            "Choose --sample alone or --quality with optional --tape, --flow and --caps. --caps requires --flow."
        )
    try:
        _, layout = _context(root)
        data = assemble(layout, sample=sample, quality=quality, tape=tape, flow=flow, caps=caps)
        html, receipt = build(layout, data)
    except ImportError:
        typer.echo("Monthly replay needs the lakehouse and postgres extras.", err=True)
        raise typer.Exit(1) from None
    except (KeyError, ValueError, OSError, TypeError, RuntimeError, IndexError) as exc:
        typer.echo(
            f"Demo build stopped ({type(exc).__name__}). Check pinned inputs and local reports.",
            err=True,
        )
        raise typer.Exit(1) from None
    typer.echo(
        json.dumps(
            {
                "html": str(html),
                "receipt": str(receipt),
                "sample": sample,
                "trade_date": data["date"],
                "as_of": data["asOf"],
                "refs": data["refs"],
                "stocks": len(data["stocks"]),
                "sources": sorted({item["provider"] for item in data["sources"]}),
                "status": data["status"],
                "execution_authorized": False,
            },
            ensure_ascii=False,
        )
    )
