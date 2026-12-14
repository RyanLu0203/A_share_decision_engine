"""Local monthly factor comparisons. Only import lakehouse modules on invocation."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from ashare_decision_engine.interfaces.daily_intake_cli import _context


def valuation(
    as_of: Annotated[
        str | None, typer.Option("--as-of", help="Historical ISO timestamp with UTC offset.")
    ] = None,
    scope: Annotated[str | None, typer.Option(help="Month YYYY-MM.")] = None,
    receipt: Annotated[
        str | None, typer.Option(help="Pin a monthly receipt SHA-256 instead of a month.")
    ] = None,
    refs: Annotated[
        Path | None, typer.Option(help="Pinned FY and historical industry Silver inputs (JSON).")
    ] = None,
    fetch_fy: Annotated[
        int | None,
        typer.Option(
            "--fetch-fy",
            min=1990,
            max=9998,
            help="Collect public annual evidence for an ended month, using the actual clock.",
        ),
    ] = None,
    allow_network: Annotated[
        bool, typer.Option("--allow-network", help="Required for --fetch-fy only.")
    ] = False,
    public_receipt: Annotated[
        str | None, typer.Option(help="Pin a previously observed annual receipt SHA-256.")
    ] = None,
    replay: Annotated[
        str | None, typer.Option(help="Rebuild a saved valuation by SHA-256.")
    ] = None,
    symbol: Annotated[str | None, typer.Option(help="Display only, after scoring.")] = None,
    limit: Annotated[int, typer.Option(min=1, max=10000)] = 10,
    root: Path | None = None,
) -> None:
    """Compare industry B/P and a three-factor research screen on a verified main-board month."""
    if allow_network != (fetch_fy is not None):
        raise typer.BadParameter("--fetch-fy and --allow-network must be used together")
    if sum(v is not None for v in (fetch_fy, public_receipt, refs)) > 1:
        raise typer.BadParameter("choose one of --refs, --public-receipt or --fetch-fy")
    if replay is not None:
        if any(v is not None for v in (as_of, scope, receipt, refs, fetch_fy, public_receipt)):
            raise typer.BadParameter("--replay pins the original cutoff, receipt and inputs")
    elif fetch_fy is not None:
        if as_of is not None or (scope is None) == (receipt is None):
            raise typer.BadParameter(
                "live collection requires a month or market receipt and sets its own --as-of"
            )
    elif as_of is None or (scope is None) == (receipt is None):
        raise typer.BadParameter("provide --as-of and either --scope or --receipt")
    if symbol is not None and not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol):
        raise typer.BadParameter("invalid symbol")
    try:
        from ashare_decision_engine.orchestration import monthly_valuation as mv
        from ashare_decision_engine.storage._decision_snapshot_io import (
            read_regular_file_without_symlinks,
            strict_json_object,
        )
        from ashare_decision_engine.storage.research_warehouse import ResearchUnavailable
    except ImportError:
        typer.echo("Valuation requires the lakehouse and postgres extras.", err=True)
        raise typer.Exit(1) from None

    try:
        _, layout = _context(root)
        if replay is not None:
            result = mv.replay(layout, replay)
            digest = replay
        else:
            if fetch_fy is not None:
                from ashare_decision_engine.orchestration.annual_review import collect
                from ashare_decision_engine.storage.annual_review import archive_review

                review = collect(
                    layout,
                    scope=scope,
                    receipt=receipt,
                    year=fetch_fy,
                    progress=lambda event: typer.echo(
                        json.dumps(event, ensure_ascii=False), err=True
                    ),
                )
                public_receipt = archive_review(layout, review)
                typer.echo(
                    json.dumps(
                        {
                            "stage": "SAVED",
                            "public_receipt": public_receipt,
                            "market_receipt": review.market_receipt,
                            "as_of": review.available_at.isoformat(),
                        }
                    ),
                    err=True,
                )
                receipt, scope, as_of = review.market_receipt, None, review.available_at.isoformat()
            pins = None
            if refs is not None:
                _, raw = read_regular_file_without_symlinks(refs.absolute())
                pins = mv.SilverInputs.model_validate(strict_json_object(raw))
            result = mv.build_report(
                layout,
                as_of=datetime.fromisoformat(as_of or ""),
                scope=scope,
                receipt=receipt,
                refs=pins,
                public_receipt=public_receipt,
            )
            digest = mv.archive(layout, result)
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
            "Valuation unavailable. Check the warehouse, cutoff, pinned manifests and report integrity.",
            err=True,
        )
        raise typer.Exit(1) from None

    rows = [r for r in result["rows"] if symbol is None or r["observation"]["symbol"] == symbol]
    files = {}
    if "public_inputs" in result:
        files["csv_path"] = str(layout.reports / "monthly-valuation" / f"{digest}.csv")
        files["public_receipt_path"] = str(
            layout.reports
            / "annual-research"
            / (result["public_inputs"]["receipt_sha256"] + ".json")
        )
    typer.echo(
        json.dumps(
            {
                **files,
                **result,
                "report_sha256": digest,
                "report_path": str(layout.reports / "monthly-valuation" / f"{digest}.json"),
                "matching": len(rows),
                "truncated": len(rows) > limit,
                "rows": rows[:limit],
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    public = result.get("public_inputs", {})
    if (
        result["status"] != "RANKED"
        or result["market"]["status"] != "COMPLETE"
        or any(a["error"] for a in public.get("sources", []))
        or any("CONFLICT" in k for k in public.get("field_counts", {}))
    ):
        raise typer.Exit(2)
