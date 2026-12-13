"""Explicit source pins for daily preparation and blocked-intake review."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

import typer
from pydantic import AwareDatetime, BaseModel, ConfigDict

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

if TYPE_CHECKING:
    from collections.abc import Iterator

    from ashare_decision_engine.storage.layout import LakeLayout

app = typer.Typer(no_args_is_help=True, help="Collect and replay stock or monthly research, or verify pinned daily inputs.")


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


@app.command("inspect-scope")
def inspect_scope(
    request: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
    symbol: Annotated[list[str], typer.Option(help="Explicit canonical symbol; repeat for each study sample.")],
    root: Path | None = None,
) -> None:
    """Replay partial source pins and publish a per-symbol diagnostic, never a P3/P9 result."""
    from ashare_decision_engine.reporting.daily_scope import render_daily_scope_audit
    from ashare_decision_engine.storage._decision_snapshot_io import (
        canonical_json_bytes,
        publish_immutable_bytes,
        read_regular_file_without_symlinks,
    )
    from ashare_decision_engine.storage.daily_scope import inspect_daily_scope
    from ashare_decision_engine.storage.decision_snapshot import (
        DecisionProjectionProfile,
        DecisionSnapshotSource,
    )
    from ashare_decision_engine.storage.manifest import sha256_bytes

    try:
        _, layout = _context(root)
        _, raw = read_regular_file_without_symlinks(request)
        if len(raw) > 131_072:
            raise ValueError("preparation request exceeds limit")
        value = PreparationRequest.model_validate_json(raw)
        audit = inspect_daily_scope(layout=layout,
            sources=tuple(DecisionSnapshotSource(pin.dataset, pin.reference) for pin in value.sources),
            profile=DecisionProjectionProfile(**value.profile.model_dump()), decision_time=value.decision_time,
            symbols=tuple(symbol), code_version=value.code_version)
        payload = canonical_json_bytes(audit.model_dump(mode="json"))
        digest = sha256_bytes(payload)
        directory = layout.reports / "daily-scope-audit" / f"sha256={digest}"
        publish_immutable_bytes(root=layout.root, target=directory/"report.json", payload=payload)
        publish_immutable_bytes(root=layout.root, target=directory/"report.md",
            payload=render_daily_scope_audit(audit).encode("utf-8"))
    except (OSError, TypeError, ValueError):
        typer.echo("Scope audit failed: check exact pins, scope and PIT clocks. No acceptance was granted.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps({"status": audit.status, "sha256": digest,
        "report_path": str(directory/"report.md")}, sort_keys=True))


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


@app.command("quote")
def quote(
    symbol: str,
    trade_date: str,
    allow_network: bool = False,
    root: Path | None = None,
    store: bool = False,
) -> None:
    """Race public daily quotes, emit a provisional bar, then persist all source evidence."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for the public quote sources")
    from ashare_decision_engine.orchestration.quote_intake import quote_events
    from ashare_decision_engine.storage.quote_review import save_review

    try:
        _, layout = _context(root)
        for event in quote_events(symbol, date.fromisoformat(trade_date)):
            if event["stage"] == "FINAL":
                sha, path = save_review(layout, event)
                event = {
                    **event,
                    "receipt_sha256": sha,
                    "receipt_path": str(path),
                    "report_path": str(path.with_suffix(".md")),
                }
            typer.echo(json.dumps(event, ensure_ascii=False))
            if store and event["stage"] == "FINAL":
                from ashare_decision_engine.interfaces.warehouse_cli import store_review
                typer.echo(json.dumps({"stage": "STORED", **store_review(layout, sha)}))
    except (OSError, ValueError, TypeError, KeyError):
        typer.echo("Quote failed. Check the SH/SZ code, closed trading date and local storage.", err=True)
        raise typer.Exit(1) from None
    if event["status"] != "RECONCILED":
        raise typer.Exit(2)


@app.command("replay-quote")
def replay_quote(receipt_sha256: str, root: Path | None = None) -> None:
    """Rebuild a saved public quote review offline from the exact recorded inputs."""
    from ashare_decision_engine.storage.quote_review import load_review

    try:
        _, layout = _context(root)
        report = load_review(layout, receipt_sha256)
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        typer.echo("Quote replay failed. Check the receipt digest and source evidence.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps({**report, "receipt_sha256": receipt_sha256}, ensure_ascii=False))
    if report["status"] != "RECONCILED":
        raise typer.Exit(2)


def _research_summary(layout: LakeLayout, report: dict[str, Any], sha: str) -> dict[str, Any]:
    from ashare_decision_engine.storage.public_research import receipt_path

    path = receipt_path(layout, sha)
    summary = {
        **report,
        "attempts": [{k: v for k, v in a.items() if k != "values"} for a in report["attempts"]],
        "receipt_sha256": sha,
        "receipt_path": str(path),
        "report_path": str(path.with_suffix(".md")),
    }
    if report["kind"] == "month":
        for key in (
            "main_board", "indicators", "indicator_conflicts", "indicator_sources",
            "indicator_corroboration", "missing_indicators", "extra_indicators",
        ):
            count = len(summary.pop(key))
            if key not in ("indicator_sources", "indicator_corroboration"):
                summary[key + "_count"] = count
        if report["main_board"]:
            summary["csv_path"] = str(path.with_suffix(".csv"))
    return summary


def _run_research(
    root: Path | None,
    events: Iterator[dict[str, Any]] | None = None,
    receipt: str | None = None,
    store: bool = False,
) -> None:
    from ashare_decision_engine.storage.public_research import load_research, save_research

    try:
        _, layout = _context(root)
        if receipt is not None:
            report = load_research(layout, receipt)
        elif events is not None:
            for report in events:
                if report["stage"] == "FINAL":
                    break
                typer.echo(json.dumps(report, ensure_ascii=False))
            else:
                raise ValueError("missing research result")
            receipt = save_research(layout, report)
        else:
            raise ValueError("missing research request")
        typer.echo(json.dumps(_research_summary(layout, report, receipt), ensure_ascii=False))
        if store:
            from ashare_decision_engine.interfaces.warehouse_cli import store_review
            typer.echo(json.dumps({"stage": "STORED", **store_review(layout, receipt)}))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        typer.echo("Research failed. Check the scope, closed dates, receipt and local storage.", err=True)
        raise typer.Exit(1) from None
    if report["status"] != "COMPLETE":
        raise typer.Exit(2)


@app.command("research")
def research(
    symbol: str, trade_date: str, allow_network: bool = False, root: Path | None = None,
    store: bool = False,
) -> None:
    """Check quotes, valuation, trading activity, yields and disclosures for an SH/SZ stock."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network to query public research sources")
    from ashare_decision_engine.orchestration.public_research import research_events

    try:
        day = date.fromisoformat(trade_date)
    except ValueError:
        raise typer.BadParameter("expected YYYY-MM-DD") from None
    _run_research(root, research_events(symbol, day), store=store)


@app.command("month")
def month(
    year_month: str,
    allow_network: bool = False,
    with_tushare: Annotated[bool, typer.Option(help="Also query daily_basic via TUSHARE_TOKEN.")] = False,
    store: bool = False,
    root: Path | None = None,
) -> None:
    """Check two full calendars for an ended YYYY-MM and export main-board observations."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network to query monthly research sources")
    from ashare_decision_engine.orchestration.monthly_review import monthly_events

    _run_research(root, monthly_events(year_month, with_tushare=with_tushare), store=store)


@app.command("replay-research")
def replay_research(receipt_sha256: str, root: Path | None = None) -> None:
    """Verify a stock or monthly review offline and recompute the result from its evidence."""
    _run_research(root, receipt=receipt_sha256)
