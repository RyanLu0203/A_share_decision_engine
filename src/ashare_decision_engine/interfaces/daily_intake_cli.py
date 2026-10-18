"""Explicit source pins for daily preparation and blocked-intake review."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
from pydantic import AwareDatetime, BaseModel, ConfigDict

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

app = typer.Typer(no_args_is_help=True, help="Replay daily source pins before building the closed P3 snapshot.")


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourcePin(_Frozen):
    dataset: DatasetName
    reference: ManifestRef


class ProjectionProfile(_Frozen):
    market_start_date: date
    market_end_date: date
    symbol_history_start_date: date
    symbol_history_end_date: date
    taxonomy: str
    taxonomy_version: str
    industry_level: int


class PreparationRequest(_Frozen):
    format_version: Literal["daily-input-preparation-request.v1"]
    decision_time: AwareDatetime
    sources: tuple[SourcePin, ...]
    profile: ProjectionProfile
    code_version: str
    expected_universe_reference: ManifestRef | None = None
    paper_account_reference: ManifestRef | None = None


def _context(root: Path | None) -> tuple[Path, LakeLayout]:
    from ashare_decision_engine.cli import find_repo_root
    from ashare_decision_engine.storage.layout import LakeLayout

    resolved = find_repo_root(root)
    return resolved, LakeLayout.from_settings(load_settings(resolved/"configs/default.yaml"), repo_root=resolved)


@app.command()
def prepare(request: Annotated[Path, typer.Option(exists=True, dir_okay=False)], root: Path | None = None) -> None:
    """Prepare exact P3 inputs or write a RED input-preparation report (exit 2)."""
    from ashare_decision_engine.orchestration.daily_intake import prepare_daily_inputs
    from ashare_decision_engine.storage._decision_snapshot_io import (
        read_regular_file_without_symlinks,
    )
    from ashare_decision_engine.storage.decision_snapshot import (
        DecisionProjectionProfile,
        DecisionSnapshotSource,
    )

    try:
        resolved, layout = _context(root)
        _, raw = read_regular_file_without_symlinks(request)
        if len(raw) > 131_072:
            raise ValueError("preparation request exceeds limit")
        value = PreparationRequest.model_validate_json(raw)
        account = value.paper_account_reference
        receipt = prepare_daily_inputs(layout=layout, settings=load_settings(resolved/"configs/default.yaml"),
            sources=tuple(DecisionSnapshotSource(pin.dataset, pin.reference) for pin in value.sources),
            expected_universe_reference=value.expected_universe_reference,
            profile=DecisionProjectionProfile(**value.profile.model_dump()), decision_time=value.decision_time,
            code_version=value.code_version, paper_account_reference=account)
    except (OSError, TypeError, ValueError):
        typer.echo("Daily intake failed: check exact source pins, scope, clocks and the PostgreSQL/lake state.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(receipt, sort_keys=True))
    if receipt["status"] == "BLOCKED":
        raise typer.Exit(2)


@app.command("init-virtual-account")
def init_virtual_account(root: Path | None = None) -> None:
    """Create the explicitly selected 100,000 CNY virtual empty account."""
    from ashare_decision_engine.orchestration.daily_intake import create_virtual_account
    try:
        _, layout = _context(root)
        reference = create_virtual_account(layout)
    except (OSError, TypeError, ValueError):
        typer.echo("Virtual account initialization failed safely.", err=True)
        raise typer.Exit(1) from None
    typer.echo(reference.model_dump_json())


@app.command()
def review(path: str, sha256: str, root: Path | None = None) -> None:
    """Review a pinned blocked intake; before 15:00, record WAITING_FOR_CLOSE."""
    from ashare_decision_engine.orchestration.intake_review import review_blocked_intake
    try:
        _, layout = _context(root)
        receipt = review_blocked_intake(layout, ManifestRef(path=path, sha256=sha256))
    except (OSError, TypeError, ValueError):
        typer.echo("Intake review failed: check exact manifest and report bytes.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(receipt, sort_keys=True))
    raise typer.Exit(2)
