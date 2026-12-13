"""Explicit, offline warehouse operations. Basic intake still needs no database."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from ashare_decision_engine.interfaces import daily_intake_cli, financial_history_cli

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

app = typer.Typer(
    no_args_is_help=True, help="Store, audit and query local research by evidence time."
)
financial_history_cli.register(app)
_Cutoff = Annotated[
    str,
    typer.Option("--as-of", help="ISO timestamp with UTC offset, e.g. 2026-12-13T16:32:00+08:00."),
]
_Kind = Annotated[str | None, typer.Option(help="month, stock or quote.")]
_Scope = Annotated[str | None, typer.Option(help="YYYY-MM or 000001.SZ@YYYY-MM-DD.")]
_Receipt = Annotated[str | None, typer.Option(help="Exact receipt SHA-256.")]


def _encode(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError("unrecognized result")


def _emit(result: dict[str, Any]) -> None:
    typer.echo(json.dumps(result, default=_encode, ensure_ascii=False, allow_nan=False))
    if result.get("failed"):
        raise typer.Exit(1)


def _cutoff(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.utcoffset() is None or dt > datetime.now(UTC):
        raise ValueError("invalid cutoff")
    return dt


@contextmanager
def _safe() -> Iterator[None]:
    try:
        yield
    except typer.Exit:
        raise
    except ImportError:
        typer.echo("Install the lakehouse and postgres extras for warehouse operations.", err=True)
        raise typer.Exit(1) from None
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
        RuntimeError,
    ):
        typer.echo(
            "Warehouse unavailable. Check init-local, PostgreSQL, receipt integrity, scope and --as-of.",
            err=True,
        )
        raise typer.Exit(1) from None


def store_review(layout: LakeLayout, sha: str) -> dict[str, Any]:
    """The original review survives any warehouse failure and can be synced offline."""
    with _safe():
        from ashare_decision_engine.storage.research_warehouse import sync

        result = sync(layout, sha)
        if result["failed"]:
            typer.echo(f"Receipt {sha} was saved but failed warehouse verification.", err=True)
            raise typer.Exit(1)
        return result


@app.command("sync")
def sync_command(receipt: _Receipt = None, root: Path | None = None) -> None:
    """Incrementally store public quote, stock and monthly receipts. No network calls."""
    with _safe():
        from ashare_decision_engine.storage.research_warehouse import sync

        _, layout = daily_intake_cli._context(root)
        _emit(sync(layout, receipt))


@app.command("verify")
def verify_command(receipt: _Receipt = None, root: Path | None = None) -> None:
    """Replay registered evidence and compare the manifest, every table and the index."""
    with _safe():
        from ashare_decision_engine.storage.research_warehouse import verify

        _, layout = daily_intake_cli._context(root)
        _emit(verify(layout, receipt))


@app.command("history")
def history(
    as_of: _Cutoff, kind: _Kind = None, scope: _Scope = None, root: Path | None = None
) -> None:
    """List registered research versions visible at a cutoff, newest first."""
    with _safe():
        from ashare_decision_engine.storage.research_index import ResearchIndex
        from ashare_decision_engine.storage.research_warehouse import describe

        _, layout = daily_intake_cli._context(root)
        entries = ResearchIndex(layout).list_entries(as_of=_cutoff(as_of), kind=kind, scope=scope)
        _emit(
            {
                "versions": [describe(e) for e in entries],
                "as_of": as_of,
                "policy_use_authorized": False,
            }
        )


@app.command("read")
def read_command(
    table: Annotated[
        str,
        typer.Argument(
            help="metrics, attempts, quality, universe, calendar, disclosures or monthly_values."
        ),
    ],
    as_of: _Cutoff,
    receipt: _Receipt = None,
    kind: _Kind = None,
    scope: _Scope = None,
    symbol: str | None = None,
    field: str | None = None,
    board: str | None = None,
    limit: Annotated[int, typer.Option(min=1, max=10000)] = 100,
    root: Path | None = None,
) -> None:
    """Read one complete version by --receipt or --kind and --scope, no cross-run fills."""
    if (receipt is None and (kind is None or scope is None)) or (receipt and (kind or scope)):
        raise typer.BadParameter("choose --receipt or both --kind and --scope")
    with _safe():
        from ashare_decision_engine.storage.research_warehouse import ResearchUnavailable, read

        _, layout = daily_intake_cli._context(root)
        try:
            result = read(
                layout,
                table,
                as_of=_cutoff(as_of),
                receipt=receipt,
                kind=kind,
                scope=scope,
                symbol=symbol,
                field=field,
                board=board,
                limit=limit,
            )
        except ResearchUnavailable as error:
            typer.echo(str(error), err=True)
            raise typer.Exit(1) from None
        _emit(result)
