"""Read explicitly pinned Silver statement and corporate-action revisions."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.quality import DataQualityError

_Manifest = Annotated[str, typer.Argument(help="Manifest path relative to the Silver root.")]
_Cutoff = Annotated[
    str, typer.Option("--as-of", help="Decision timestamp with explicit UTC offset.")
]


def register(app: typer.Typer) -> None:
    """Add the read-only subcommands without importing a lakehouse dependency."""
    app.command("statement")(statement)
    app.command("actions")(actions)


@contextmanager
def _safe_read() -> Iterator[None]:
    try:
        yield
    except DataQualityError as error:
        codes = sorted({issue.code for issue in error.report.issues})
        typer.echo("History unavailable: " + ", ".join(codes), err=True)
        raise typer.Exit(1) from None
    except ImportError:
        typer.echo("History queries require the lakehouse extra.", err=True)
        raise typer.Exit(1) from None
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError):
        typer.echo("Check the Silver manifest path, SHA-256, scope and --as-of clock.", err=True)
        raise typer.Exit(1) from None


def _resolve(
    root: Path | None, dataset: DatasetName, manifest: str, sha256: str, as_of: str
) -> tuple[Path, datetime]:
    from ashare_decision_engine.interfaces.daily_intake_cli import _context
    from ashare_decision_engine.storage._decision_snapshot_io import resolve_silver_reference
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    cutoff = datetime.fromisoformat(as_of)
    if cutoff.utcoffset() is None or cutoff > datetime.now(UTC):
        raise ValueError("expected an aware historical decision time")
    if not re.fullmatch(
        rf"dataset={dataset.value}/version=[a-f0-9]{{64}}/manifest\.json", manifest
    ):
        raise ValueError("expected an exact Silver version")
    _, layout = _context(root)
    path = resolve_silver_reference(layout, ManifestRef(path=manifest, sha256=sha256))
    return path, cutoff.astimezone(UTC)


def _emit(
    path: Path, sha256: str, symbol: str, cutoff: datetime, records: Iterable[BaseModel]
) -> None:
    # Preserve source and revision IDs. A vendor's document URL can contain private parameters.
    rows = [
        record.model_dump(mode="json", exclude={"source_document_reference"}) for record in records
    ]
    result = {
        "symbol": symbol,
        "as_of": cutoff.isoformat(),
        "dataset": path.parent.parent.name.removeprefix("dataset="),
        "dataset_version": path.parent.name.removeprefix("version="),
        "manifest": path.relative_to(path.parents[2]).as_posix(),
        "manifest_sha256": sha256,
        "status": "VISIBLE" if rows else "NO_VISIBLE_ROWS",
        "records": rows,
        "policy_use_authorized": False,
        "execution_authorized": False,
    }
    typer.echo(json.dumps(result, ensure_ascii=False, allow_nan=False))


def statement(
    manifest: _Manifest,
    sha256: str,
    symbol: str,
    as_of: _Cutoff,
    statement_type: Annotated[
        str, typer.Option(help="balance_sheet, income_statement or cash_flow_statement")
    ],
    scope: Annotated[str, typer.Option(help="consolidated or parent_company")],
    filing_type: Annotated[str, typer.Option(help="q1, h1, q3 or fy")],
    period_basis: Annotated[str, typer.Option(help="instant or year_to_date")],
    period_start: Annotated[str, typer.Option(help="YYYY-MM-DD")],
    period_end: Annotated[str, typer.Option(help="YYYY-MM-DD")],
    metric: Annotated[
        list[str] | None, typer.Option(help="Require and return this metric. Repeat for more.")
    ] = None,
    root: Path | None = None,
) -> None:
    """Select one visible, atomic financial statement revision without filling from older filings."""
    with _safe_read():
        from ashare_decision_engine.data.fundamentals import (
            ConsolidationScope,
            FilingType,
            FundamentalStatementIdentity,
            PeriodBasis,
            StatementType,
            fundamental_statement_at,
        )
        from ashare_decision_engine.storage.fundamentals import load_fundamental_fact_history

        path, cutoff = _resolve(root, DatasetName.FUNDAMENTAL_PIT, manifest, sha256, as_of)
        identity = FundamentalStatementIdentity(
            symbol=symbol,
            statement_type=StatementType(statement_type),
            consolidation_scope=ConsolidationScope(scope),
            filing_type=FilingType(filing_type),
            period_basis=PeriodBasis(period_basis),
            period_start=date.fromisoformat(period_start),
            period_end=date.fromisoformat(period_end),
        )
        records = load_fundamental_fact_history(path, expected_manifest_sha256=sha256)
        selected = fundamental_statement_at(
            records, cutoff, identity=identity, expected_metrics=metric or None
        )
        _emit(
            path, sha256, symbol, cutoff, (r for r in selected if not metric or r.metric in metric)
        )


def actions(
    manifest: _Manifest,
    sha256: str,
    symbol: str,
    as_of: _Cutoff,
    root: Path | None = None,
) -> None:
    """Return visible corporate-action revisions for one symbol, including cancellations."""
    with _safe_read():
        from ashare_decision_engine.data.corporate_actions import corporate_actions_at
        from ashare_decision_engine.storage.corporate_actions import load_corporate_action_history

        path, cutoff = _resolve(root, DatasetName.CORPORATE_ACTION, manifest, sha256, as_of)
        records = load_corporate_action_history(path, expected_manifest_sha256=sha256)
        _emit(
            path, sha256, symbol, cutoff, corporate_actions_at(records, cutoff, symbols=(symbol,))
        )
