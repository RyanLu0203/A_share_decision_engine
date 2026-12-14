from __future__ import annotations

import json
import platform
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from ashare_decision_engine import __version__
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.interfaces.csmar_cli import app as csmar_app
from ashare_decision_engine.interfaces.daily_intake_cli import app as intake_app
from ashare_decision_engine.interfaces.diagnosis_cli import demo
from ashare_decision_engine.interfaces.diagnosis_commands import app as diagnosis_app
from ashare_decision_engine.interfaces.quality_cli import quality
from ashare_decision_engine.interfaces.valuation_cli import valuation
from ashare_decision_engine.interfaces.warehouse_cli import app as warehouse_app
from ashare_decision_engine.orchestration.scheduler import render_daily_schedule
from ashare_decision_engine.storage import LakeLayout
from ashare_decision_engine.storage.catalog import (
    LATEST_SCHEMA_VERSION,
    REQUIRED_OPERATIONAL_TABLES,
    STATE_APPLICATION_ID,
    application_id,
    connect_legacy_state_database,
    connect_state_database,
    initialize_state_database,
    missing_operational_tables,
    operational_integrity_errors,
    operational_schema_errors,
    schema_version,
)
from ashare_decision_engine.storage.state_connection import StateTransportError

app = typer.Typer(
    name="ashare-decision",
    help="Daily A-share data, market, stock and portfolio decision engine.",
    no_args_is_help=True,
)

ConfigOption = Annotated[Path, typer.Option(help="Project YAML path.")]
app.add_typer(csmar_app, name="csmar")
app.add_typer(intake_app, name="intake")
app.add_typer(warehouse_app, name="warehouse")
app.command("valuation")(valuation)
app.command("quality")(quality)
app.command("demo")(demo)
app.add_typer(diagnosis_app, name="diagnose")
RootOption = Annotated[Path | None, typer.Option(help="Repository root override.")]
RequestOption = Annotated[Path, typer.Option(help="Strict request JSON path.")]


def find_repo_root(start: Path | None = None) -> Path:
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "src").is_dir():
            return candidate
    raise typer.BadParameter(
        f"Could not find a repository root from {current}. "
        "Run the command inside the repository or pass --root explicitly."
    )


def resolve_config_path(config: Path, *, repo_root: Path) -> Path:
    return config if config.is_absolute() else repo_root / config


@app.command()
def version() -> None:
    """Print package version."""

    typer.echo(__version__)


@app.command("init-local")
def init_local(
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
    backend: Annotated[str, typer.Option(help="postgresql (default) or explicit sqlite-legacy compatibility.")] = 'postgresql',
) -> None:
    """Create gitignored local data, state and artifact directories."""

    repo_root = find_repo_root(root)
    config_path = resolve_config_path(config, repo_root=repo_root)
    settings = load_settings(config_path)
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    layout.ensure()
    if backend == 'postgresql':
        from ashare_decision_engine.storage.postgres import start_local
        from ashare_decision_engine.storage.state_migration import initialize_postgres_state
        start_local(repo_root)
        initialize_postgres_state(layout.state_db, root=repo_root)
    elif backend != 'sqlite-legacy':
        raise typer.BadParameter('backend must be postgresql or sqlite-legacy')
    connection = (connect_legacy_state_database(layout.state_db) if backend == 'sqlite-legacy'
                  else connect_state_database(layout.state_db))
    try:
        state_schema_version = initialize_state_database(connection)
    finally:
        connection.close()
    typer.echo(
        json.dumps(
            {
                "local_paths": layout.as_dict(),
                "state_schema_version": state_schema_version,
                "state_backend": getattr(connection, 'backend', 'sqlite-legacy'),
            },
            indent=2,
            ensure_ascii=False,
        )
    )


@app.command("runtime-check")
def runtime_check(
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Read-only runtime readiness; exit 2 when action is required. No provider calls."""
    from yaml import YAMLError

    from ashare_decision_engine.observability.readiness import check_runtime, configuration_failure

    try:
        repo_root = find_repo_root(root)
        settings = load_settings(resolve_config_path(config, repo_root=repo_root))
        layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    except (OSError, ValueError, typer.BadParameter, YAMLError):
        result = configuration_failure()
    else:
        result = check_runtime(layout)
    typer.echo(result.model_dump_json(indent=2))
    if result.status != "RUNTIME_READY":
        raise typer.Exit(2)


@app.command('migrate-state-postgres')
def migrate_state_postgres(
    config: ConfigOption = Path('configs/default.yaml'),
    root: RootOption = None,
    writers_stopped: Annotated[bool, typer.Option(help='Confirm all old state writers are stopped.')] = False,
) -> None:
    """Back up and migrate all 15 registry tables; verify before atomic activation."""
    from ashare_decision_engine.storage.state_migration import migrate_state

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    receipt = migrate_state(layout.state_db, root=repo_root, writers_stopped=writers_stopped)
    typer.echo(json.dumps(receipt, indent=2, ensure_ascii=False))


@app.command()
def doctor(
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Report bootstrap readiness without contacting any data provider."""

    repo_root = find_repo_root(root)
    config_path = resolve_config_path(config, repo_root=repo_root)
    settings = load_settings(config_path)
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)

    path_status: dict[str, dict[str, object]] = {}
    for name, path_text in layout.as_dict().items():
        path = Path(path_text)
        expected_type = "file" if name == "state_db" else "directory"
        valid_type = path.is_file() if expected_type == "file" else path.is_dir()
        path_status[name] = {
            "path": path_text,
            "exists": path.exists(),
            "expected_type": expected_type,
            "valid_type": valid_type,
        }
    state_report: dict[str, object] = {
        "path": str(layout.state_db),
        "exists": layout.state_db.exists(),
        "latest_supported_schema_version": LATEST_SCHEMA_VERSION,
        "schema_version": None,
        "expected_application_id": STATE_APPLICATION_ID,
        "application_id": None,
        "ownership_valid": False,
        "missing_tables": sorted(REQUIRED_OPERATIONAL_TABLES),
        "schema_errors": [],
        "integrity_errors": [],
        "error": None,
    }
    if layout.state_db.exists():
        try:
            connection = connect_state_database(layout.state_db)
            try:
                state_report['backend'] = getattr(connection, 'backend', 'sqlite-legacy')
                state_report["schema_version"] = schema_version(connection)
                state_report["application_id"] = application_id(connection)
                state_report["ownership_valid"] = (
                    state_report["application_id"] == STATE_APPLICATION_ID
                )
                state_report["missing_tables"] = list(missing_operational_tables(connection))
                state_report["schema_errors"] = list(operational_schema_errors(connection))
                state_report["integrity_errors"] = list(operational_integrity_errors(connection))
            finally:
                connection.close()
        except (OSError, sqlite3.DatabaseError, StateTransportError, ValueError) as exc:
            state_report["error"] = f"{type(exc).__name__}: {exc}"

    python_supported = sys.version_info >= (3, 12)
    state_ready = (
        state_report["schema_version"] == LATEST_SCHEMA_VERSION
        and state_report["ownership_valid"] is True
        and state_report["missing_tables"] == []
        and state_report["schema_errors"] == []
        and state_report["integrity_errors"] == []
        and state_report["error"] is None
    )
    paths_ready = all(
        item["exists"] is True and item["valid_type"] is True for item in path_status.values()
    )
    p0_ready = config_path.exists() and python_supported and state_ready and paths_ready
    report = {
        "package_version": __version__,
        "python": platform.python_version(),
        "python_supported": python_supported,
        "repo_root": str(repo_root),
        "config": {
            "path": str(config_path),
            "exists": config_path.exists(),
            "timezone": settings.app.timezone,
            "decision_time": settings.app.decision_time,
        },
        "local_paths": path_status,
        "state": state_report,
        "network_calls": 0,
        "status": "READY_FOR_P1" if p0_ready else "P0_ACTION_REQUIRED",
    }
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))


@app.command("daily-run")
def daily_run(
    request: RequestOption,
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Build or idempotently replay one immutable research-only daily report."""

    from ashare_decision_engine.orchestration.contracts import (
        DailyRunRequest,
        OperationalHealth,
    )
    from ashare_decision_engine.orchestration.daily import (
        DailyOperationsError,
        run_daily,
    )
    from ashare_decision_engine.storage._decision_snapshot_io import strict_json_object

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    request_path = request if request.is_absolute() else repo_root / request
    try:
        payload = request_path.read_bytes()
        strict_json_object(payload)
        parsed = DailyRunRequest.model_validate_json(payload, strict=True)
    except (OSError, ValidationError, TypeError, ValueError) as error:
        raise typer.BadParameter(
            f"Daily-run request is invalid: {error}",
            param_hint="--request",
        ) from error
    try:
        execution = run_daily(parsed, layout=layout, settings=settings)
    except DailyOperationsError as error:
        typer.echo(json.dumps({"status": "FAILED_TO_COMMIT", "error": str(error)}))
        raise typer.Exit(code=21) from error
    manifest = execution.replayed.loaded.manifest
    output = {
        "run_id": manifest.run_id,
        "snapshot_id": manifest.snapshot_id,
        "status": manifest.status.value,
        "operational_health": manifest.operational_health.value,
        "decision_readiness": manifest.decision_readiness,
        "actionable": False,
        "execution_authorized": False,
        "idempotent_replay": execution.idempotent_replay,
        "manifest": {
            "path": execution.replayed.loaded.reference.path,
            "sha256": execution.replayed.loaded.reference.sha256,
        },
    }
    typer.echo(json.dumps(output, indent=2, ensure_ascii=False))
    if manifest.operational_health in {OperationalHealth.ORANGE, OperationalHealth.RED}:
        raise typer.Exit(code=10)


@app.command("replay-run")
def replay_run(
    manifest_path: Annotated[
        str,
        typer.Option(help="Data-root-relative immutable daily manifest path."),
    ],
    manifest_sha256: Annotated[
        str,
        typer.Option(help="Exact lowercase SHA-256 of the daily manifest."),
    ],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Rebuild a stored P3-to-P8 result with zero network access."""

    from ashare_decision_engine.orchestration.daily import (
        DailyOperationsError,
        replay_daily_decision_snapshot,
    )
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        reference = ManifestRef(path=manifest_path, sha256=manifest_sha256)
        replayed = replay_daily_decision_snapshot(
            layout=layout,
            settings=settings,
            reference=reference,
        )
    except (DailyOperationsError, ValidationError, TypeError, ValueError) as error:
        typer.echo(json.dumps({"status": "REPLAY_FAILED", "error": str(error)}))
        raise typer.Exit(code=21) from error
    manifest = replayed.loaded.manifest
    typer.echo(
        json.dumps(
            {
                "status": "REPLAY_VERIFIED",
                "run_id": manifest.run_id,
                "snapshot_id": manifest.snapshot_id,
                "portfolio_decision_id": manifest.portfolio_decision_id,
                "factory_rebuilt": replayed.decision is not None,
                "network_calls": 0,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


@app.command("daily-schedule")
def daily_schedule(
    eod_trigger_date: Annotated[
        str,
        typer.Option(
            help="Shanghai civil date (YYYY-MM-DD) on which the EOD trigger fires."
        ),
    ],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Render the versioned schedule without installing or mutating a scheduler."""

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    try:
        parsed_eod_trigger_date = date.fromisoformat(eod_trigger_date)
        if parsed_eod_trigger_date.isoformat() != eod_trigger_date:
            raise ValueError("date must use canonical YYYY-MM-DD form")
    except ValueError as error:
        raise typer.BadParameter(
            f"EOD trigger date is invalid: {error}",
            param_hint="--eod-trigger-date",
        ) from error
    schedule = render_daily_schedule(
        settings.operations,
        eod_trigger_date=parsed_eod_trigger_date,
    )
    typer.echo(
        json.dumps(
            {
                "policy_version": schedule.policy_version,
                "eod_trigger_date": schedule.eod_trigger_date.isoformat(),
                "timezone": schedule.timezone,
                "installed": False,
                "windows": [
                    {
                        "stage": item.stage,
                        "start_at": item.start_at.isoformat(),
                        "end_at": item.end_at.isoformat(),
                    }
                    for item in schedule.windows
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
    )


@app.command("event-source")
def event_source(
    snapshot_path: Annotated[str, typer.Option(help="Pinned P3 manifest path relative to data root.")],
    snapshot_sha256: Annotated[str, typer.Option(help="Exact P3 manifest SHA-256.")],
    document_id: Annotated[str, typer.Option(help="Document identity in the pinned projection.")],
    body_file: Annotated[Path, typer.Option(help="Locally held original document bytes.")],
    retention_reference: Annotated[
        str, typer.Option(help="Evidence supporting your right to retain these bytes locally.")
    ],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Retain exact source bytes locally; does not fetch or grant redistribution rights."""
    from ashare_decision_engine.orchestration.event_evidence import pinned_announcements
    from ashare_decision_engine.storage._decision_snapshot_io import (
        read_regular_file_without_symlinks,
    )
    from ashare_decision_engine.storage.decision_snapshot import load_decision_input_snapshot
    from ashare_decision_engine.storage.event_evidence import retain_event_source
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        inputs = load_decision_input_snapshot(
            layout, ManifestRef(path=snapshot_path, sha256=snapshot_sha256)
        )
        documents = pinned_announcements(inputs, layout=layout)
        metadata = next((doc for doc in documents if doc.document_id == document_id), None)
        if metadata is None:
            raise ValueError("document is outside pinned scope")
        _, body = read_regular_file_without_symlinks(
            body_file if body_file.is_absolute() else repo_root / body_file
        )
        reference = retain_event_source(
            layout=layout, metadata=metadata, body=body, retained_at=datetime.now(UTC),
            retention_basis="user_attested_local_research", retention_reference=retention_reference,
        )
    except (OSError, TypeError, ValueError) as error:
        # Do not echo source text, response contents or credential-bearing references.
        typer.echo(json.dumps({"status": "SOURCE_REJECTED", "error_type": type(error).__name__}))
        raise typer.Exit(code=21) from error
    typer.echo(reference.model_dump_json(indent=2))


@app.command("event-extraction")
def event_extraction(
    source_path: Annotated[str, typer.Option(help="Retained source manifest path.")],
    source_sha256: Annotated[str, typer.Option(help="Exact retained source manifest SHA-256.")],
    response_file: Annotated[Path, typer.Option(help="Exact external model response JSON.")],
    prompt_file: Annotated[Path, typer.Option(help="Exact prompt used; must match event-quotes.v1.")],
    model: Annotated[str, typer.Option(help="Externally declared model identifier/version.")],
    generated_at: Annotated[str, typer.Option(help="Externally declared timezone-aware generation time.")],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Validate an external extraction; this command does not invoke an LLM."""
    from ashare_decision_engine.storage._decision_snapshot_io import (
        read_regular_file_without_symlinks,
    )
    from ashare_decision_engine.storage.event_evidence import record_event_extraction
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        _, response = read_regular_file_without_symlinks(
            response_file if response_file.is_absolute() else repo_root / response_file
        )
        _, prompt = read_regular_file_without_symlinks(
            prompt_file if prompt_file.is_absolute() else repo_root / prompt_file
        )
        reference = record_event_extraction(
            layout=layout, source_reference=ManifestRef(path=source_path, sha256=source_sha256),
            response_bytes=response, prompt=prompt.decode("utf-8"), model=model,
            generated_at=datetime.fromisoformat(generated_at), recorded_at=datetime.now(UTC),
        )
    except (OSError, TypeError, ValueError) as error:
        typer.echo(json.dumps({"status": "EXTRACTION_REJECTED", "error_type": type(error).__name__}))
        raise typer.Exit(code=21) from error
    typer.echo(reference.model_dump_json(indent=2))


@app.command("event-evidence")
def event_evidence(
    request: RequestOption,
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Publish a research-only event table and evidence cards over pinned P3 inputs."""
    from ashare_decision_engine.data.event_evidence import EventEvidenceRequest
    from ashare_decision_engine.orchestration.event_evidence import run_event_evidence
    from ashare_decision_engine.storage._decision_snapshot_io import strict_json_object

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        payload = (request if request.is_absolute() else repo_root / request).read_bytes()
        strict_json_object(payload)
        parsed = EventEvidenceRequest.model_validate_json(payload, strict=True)
        reference = run_event_evidence(parsed, layout=layout, settings=settings)
    except (OSError, TypeError, ValueError) as error:
        typer.echo(json.dumps({"status": "EVIDENCE_REJECTED", "error_type": type(error).__name__}))
        raise typer.Exit(code=21) from error
    typer.echo(json.dumps({"status": "RESEARCH_ONLY_DEGRADED", "policy_use_authorized": False,
                          "manifest": reference.model_dump(mode="json")}, indent=2))


@app.command("replay-event-evidence")
def replay_event_evidence_command(
    manifest_path: Annotated[str, typer.Option(help="Exact event bundle manifest path.")],
    manifest_sha256: Annotated[str, typer.Option(help="Exact event bundle manifest SHA-256.")],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Rebuild and verify original bytes, quote spans, feature rows and cards offline."""
    from ashare_decision_engine.orchestration.event_evidence import replay_event_evidence
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        report = replay_event_evidence(
            ManifestRef(path=manifest_path, sha256=manifest_sha256), layout=layout, settings=settings
        )
    except (OSError, TypeError, ValueError) as error:
        typer.echo(json.dumps({"status": "EVIDENCE_REPLAY_FAILED", "error_type": type(error).__name__}))
        raise typer.Exit(code=21) from error
    typer.echo(json.dumps({"status": "REPLAY_VERIFIED", "network_calls": 0,
                          "documents": len(report.cards), "policy_use_authorized": False}))


@app.command("event-parse-pdf")
def event_parse_pdf(
    source_path: Annotated[str, typer.Option(help="Exact retained source manifest path.")],
    source_sha256: Annotated[str, typer.Option(help="Exact retained source hash.")],
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Retain versioned PDF text/page provenance without changing the original bytes."""
    from ashare_decision_engine.storage.event_text import parse_event_pdf
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        reference = parse_event_pdf(layout=layout,
            source_reference=ManifestRef(path=source_path, sha256=source_sha256),
            parsed_at=datetime.now(UTC))
    except (OSError, ValueError, TypeError) as error:
        typer.echo(json.dumps({"status": "PDF_REJECTED", "error_type": type(error).__name__}))
        raise typer.Exit(21) from error
    typer.echo(reference.model_dump_json(indent=2))


@app.command("event-text-extraction")
def event_text_extraction(
    document_path: Annotated[str, typer.Option(help="Versioned parsed-text manifest path.")],
    document_sha256: Annotated[str, typer.Option(help="Exact parsed-text manifest hash.")],
    response_file: Annotated[Path, typer.Option(help="Exact external model response JSON.")],
    prompt_file: Annotated[Path, typer.Option(help="Exact event-text-quotes.v1 prompt.")],
    model: Annotated[str, typer.Option(help="Declared model version.")],
    generated_at: Annotated[str, typer.Option(help="Timezone-aware generation timestamp.")],
    config: ConfigOption = Path("configs/default.yaml"), root: RootOption = None,
) -> None:
    """Bind an external response to exact PDF-derived text and page spans."""
    from ashare_decision_engine.storage._decision_snapshot_io import (
        read_regular_file_without_symlinks,
    )
    from ashare_decision_engine.storage.event_text import record_parsed_extraction
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        _, response = read_regular_file_without_symlinks(response_file if response_file.is_absolute() else repo_root / response_file)
        _, prompt = read_regular_file_without_symlinks(prompt_file if prompt_file.is_absolute() else repo_root / prompt_file)
        reference = record_parsed_extraction(layout=layout,
            document_reference=ManifestRef(path=document_path, sha256=document_sha256),
            response_bytes=response, model=model, prompt=prompt.decode(),
            generated_at=datetime.fromisoformat(generated_at), recorded_at=datetime.now(UTC))
    except (OSError, ValueError, TypeError) as error:
        typer.echo(json.dumps({"status": "EXTRACTION_REJECTED", "error_type": type(error).__name__}))
        raise typer.Exit(21) from error
    typer.echo(reference.model_dump_json(indent=2))


@app.command("credentials-status")
def credentials_status(root: RootOption = None) -> None:
    """Report credential presence only. Makes no network calls and never prints values."""
    from ashare_decision_engine.data.providers.local_secrets import local_secret

    repo_root = find_repo_root(root)
    try:
        status = {name: bool(local_secret(repo_root, name)) for name in ("DEEPSEEK_API_KEY", "TUSHARE_TOKEN")}
    except (OSError, ValueError) as error:
        raise typer.BadParameter("private credential file unavailable or unsafe") from error
    typer.echo(json.dumps({"configured": status, "network_calls": 0}))


@app.command("deepseek-extract")
def deepseek_extract(
    source_path: Annotated[str, typer.Option(help="Exact retained source manifest path.")],
    source_sha256: Annotated[str, typer.Option(help="Exact retained source hash.")],
    document_path: Annotated[str | None, typer.Option(help="Optional exact PDF-text manifest path.")] = None,
    document_sha256: Annotated[str | None, typer.Option(help="Optional exact PDF-text hash.")] = None,
    model: Annotated[str, typer.Option(help="deepseek-flash or deepseek-v4-pro.")] = "deepseek-flash",
    allow_paid_call: Annotated[bool, typer.Option(help="Explicitly authorize one billed model request.")] = False,
    allow_source_transmission: Annotated[bool, typer.Option(help="Confirm rights to send this text to DeepSeek.")] = False,
    config: ConfigOption = Path("configs/default.yaml"), root: RootOption = None,
) -> None:
    """Make one explicitly authorized DeepSeek request and retain a replayable local receipt."""
    from ashare_decision_engine.data.providers.deepseek_events import (
        invoke_deepseek,
        replay_invocation,
    )
    from ashare_decision_engine.data.providers.local_secrets import local_secret
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

    if not allow_paid_call or not allow_source_transmission:
        raise typer.BadParameter("both payment and source-transmission flags are required")
    if model not in {"deepseek-flash", "deepseek-v4-pro"}:
        raise typer.BadParameter("unsupported model")
    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    try:
        document = None
        if document_path is not None or document_sha256 is not None:
            if document_path is None or document_sha256 is None:
                raise ValueError("both document fields are required")
            document = ManifestRef(path=document_path, sha256=document_sha256)
        key = local_secret(repo_root, "DEEPSEEK_API_KEY")
        if not key:
            raise ValueError("missing credential")
        reference = invoke_deepseek(layout=layout,
            source=ManifestRef(path=source_path, sha256=source_sha256), document=document,
            api_key=key, model=model,  # type: ignore[arg-type]
            allow_paid_call=True, allow_source_transmission=True)
        receipt = replay_invocation(layout, reference)
    except (OSError, ValueError, TypeError) as error:
        typer.echo(json.dumps({"status": "EXTRACTION_FAILED", "error_type": type(error).__name__}))
        raise typer.Exit(21) from error
    typer.echo(json.dumps({"invocation": reference.model_dump(), "extraction": receipt.extraction.model_dump(),
                          "policy_use_authorized": False}, indent=2))


@app.command("serve")
def serve(
    port: Annotated[int, typer.Option(min=1024, max=65535)] = 8765,
    config: ConfigOption = Path("configs/default.yaml"), root: RootOption = None,
) -> None:
    """Start a loopback-only, read-only snapshot browser (requires the api extra)."""
    import uvicorn

    from ashare_decision_engine.interfaces.api import create_app

    repo_root = find_repo_root(root)
    settings = load_settings(resolve_config_path(config, repo_root=repo_root))
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    uvicorn.run(create_app(layout), host="127.0.0.1", port=port, access_log=False)


if __name__ == "__main__":
    app()
