"""Optional public financial quality review for a pinned monthly valuation."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from ashare_decision_engine.interfaces.daily_intake_cli import _context


def quality(
    valuation: Annotated[
        str | None, typer.Option(help="Observed monthly valuation SHA-256.")
    ] = None,
    receipt: Annotated[str | None, typer.Option(help="Quality input receipt SHA-256.")] = None,
    as_of: Annotated[
        str | None, typer.Option("--as-of", help="ISO cutoff with UTC offset.")
    ] = None,
    fetch: Annotated[
        bool, typer.Option("--fetch", help="Observe three annual periods at the actual clock.")
    ] = False,
    allow_network: Annotated[bool, typer.Option("--allow-network")] = False,
    replay: Annotated[
        str | None, typer.Option(help="Rebuild a saved quality report by SHA-256.")
    ] = None,
    symbol: Annotated[str | None, typer.Option(help="Display only, after scoring.")] = None,
    limit: Annotated[int, typer.Option(min=1, max=10000)] = 10,
    root: Path | None = None,
) -> None:
    """Review non-financial quality, industry scores and fixed valuation cohorts."""
    if fetch != allow_network:
        raise typer.BadParameter("--fetch requires --allow-network and vice versa")
    if replay is not None:
        if fetch or any(v is not None for v in (valuation, receipt, as_of)):
            raise typer.BadParameter("--replay pins the valuation, evidence and cutoff")
    elif (
        valuation is None
        or (fetch and (receipt is not None or as_of is not None))
        or (not fetch and (receipt is None or as_of is None))
    ):
        raise typer.BadParameter(
            "provide --valuation and either --fetch --allow-network or --receipt and --as-of"
        )
    if symbol is not None and not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
        raise typer.BadParameter("invalid symbol")
    try:
        from ashare_decision_engine.orchestration import monthly_quality as mq
        from ashare_decision_engine.orchestration.quality_review import collect
        from ashare_decision_engine.storage.quality_review import archive_review
        from ashare_decision_engine.storage.research_warehouse import ResearchUnavailable
    except ImportError:
        typer.echo("Quality requires the lakehouse and postgres extras.", err=True)
        raise typer.Exit(1) from None
    try:
        _, layout = _context(root)
        if replay is not None:
            result = mq.replay(layout, replay)
            digest = replay
        else:
            assert valuation is not None
            if fetch:
                review = collect(
                    layout,
                    valuation,
                    lambda event: typer.echo(json.dumps(event, ensure_ascii=False), err=True),
                )
                receipt = archive_review(layout, review)
                cutoff = review.available_at
                typer.echo(
                    json.dumps(
                        {
                            "stage": "ARCHIVED",
                            "quality_receipt_sha256": receipt,
                            "available_at": cutoff.isoformat(),
                        }
                    ),
                    err=True,
                )
            else:
                assert as_of is not None
                cutoff = datetime.fromisoformat(as_of)
            assert receipt is not None
            result = mq.build_report(layout, valuation=valuation, receipt=receipt, as_of=cutoff)
            digest = mq.archive(layout, result)
    except ResearchUnavailable as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OSError,
        RuntimeError,
        ArithmeticError,
        ImportError,
    ):
        typer.echo(
            "Quality unavailable. Check public valuation, warehouse, cutoff and receipt integrity.",
            err=True,
        )
        raise typer.Exit(1) from None
    rows = [r for r in result["rows"] if symbol is None or r["symbol"] == symbol]
    folder = layout.reports / "monthly-quality"
    typer.echo(
        json.dumps(
            {
                **result,
                "report_sha256": digest,
                "report_path": str(folder / f"{digest}.json"),
                "csv_path": str(folder / f"{digest}.csv"),
                "receipt_path": str(
                    layout.reports / "quality-inputs" / (result["quality_receipt_sha256"] + ".json")
                ),
                "matching": len(rows),
                "truncated": len(rows) > limit,
                "rows": rows[:limit],
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    if result["status"] != "COMPLETE":
        raise typer.Exit(2)
