"""Explicit CSMAR login/acquisition and PostgreSQL research intake commands."""

from __future__ import annotations

import getpass
import json
import warnings
from datetime import date
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(no_args_is_help=True, help="CSMAR research data → PostgreSQL (no SQLite).")
Root = Annotated[Path | None, typer.Option(help="Repository root.")]


def _root(root: Path | None) -> Path:
    from ashare_decision_engine.cli import find_repo_root

    return find_repo_root(root)


def _fail(error: Exception | None = None) -> None:
    from ashare_decision_engine.data.providers.csmar import CsmarError

    recovery = {
        "CSMAR_AUTH_REQUIRED": "Run ashare-decision csmar login locally, then repeat the explicit request.",
        "CSMAR_ACCESS_DENIED": "Check CSMAR access rights or network restrictions locally.",
        "CSMAR_RATE_LIMITED": "Wait for the provider cooldown before a new explicit request.",
        "CSMAR_UPSTREAM_UNAVAILABLE": "Check provider availability before a new explicit request.",
        "CSMAR_SOURCE_NOT_READY": "The explicit date scope returned no source rows. Keep the last accepted version and check again after the provider publishes data.",
    }
    if isinstance(error, CsmarError) and error.code in recovery:
        typer.echo(f"{error.code}: {recovery[error.code]}", err=True)
        raise typer.Exit(1) from None
    typer.echo(
        "CSMAR operation failed; check local permissions, login, entitlement or PostgreSQL. Secret-bearing details withheld.",
        err=True,
    )
    raise typer.Exit(1) from None


@app.command("publish-trading")
def publish_trading(session_sha: str, daily_sha: str, event_sha: str, root: Root = None) -> None:
    """Replay a named source closure and publish bounded observed P2 research roots."""
    from ashare_decision_engine.storage.csmar_market import publish_observed_trading
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_observed_trading(connection, resolved, session_sha, daily_sha, event_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("refresh-measures")
def refresh_measures(symbol: str, start: str, end: str, allow_network: bool = False, root: Root = None) -> None:
    """Check normal quotes; publish bounded factor and capitalization P2 roots."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for the bounded CSMAR and official-calendar reads")
    from ashare_decision_engine.data.csmar_session import load_token
    from ashare_decision_engine.data.providers.csmar import CsmarClient
    from ashare_decision_engine.data.providers.csmar_measures import capture
    from ashare_decision_engine.data.providers.szse_coverage import SzseCoverageClient
    from ashare_decision_engine.storage.csmar_measures import publish_measures
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        payload = capture(CsmarClient(load_token(resolved)), SzseCoverageClient(), symbol=symbol,
                          start=date.fromisoformat(start), end=date.fromisoformat(end))
        with connect(resolved) as connection:
            receipt = publish_measures(connection, resolved, payload)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("publish-measures")
def publish_measures(source_sha256: str, backfill: bool = False, root: Root = None) -> None:
    """Offline replay/publication of one exact private measures-source capsule."""
    from ashare_decision_engine.storage.csmar_measures import load_source
    from ashare_decision_engine.storage.csmar_measures import publish_measures as publish
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        payload = load_source(resolved, source_sha256)
        with connect(resolved) as connection:
            receipt = publish(connection, resolved, payload, backfill=backfill)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("publish-daily")
def publish_daily(source_sha256: str, backfill: bool = False, root: Root = None) -> None:
    """Offline daily-closure publication; --backfill preserves the latest event watermark."""
    from ashare_decision_engine.storage.csmar_daily import load_source
    from ashare_decision_engine.storage.csmar_daily import publish_daily as publish
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        payload = load_source(resolved, source_sha256)
        with connect(resolved) as connection:
            receipt = publish(connection, resolved, payload, backfill=backfill)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("publish-industry")
def publish_industry(source_sha256: str, root: Root = None) -> None:
    """Replay a complete CITIC 2.0 tree and dated, annually cross-checked memberships."""
    from ashare_decision_engine.storage.csmar_industry import load_source
    from ashare_decision_engine.storage.csmar_industry import publish_industry as publish
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        payload = load_source(resolved, source_sha256)
        with connect(resolved) as connection:
            receipt = publish(connection, resolved, payload)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("capture-public-actions")
def capture_public_actions(population_sha: str, allow_network: bool = False, root: Root = None) -> None:
    """Capture four reviewed cash notices; no canonical action or state admission."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for the four bounded official cash-notice reads")
    from ashare_decision_engine.storage.cninfo_cash_actions import capture_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = capture_evidence(connection, resolved, population_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("store-public-actions")
def store_public_actions(capture_sha: str, root: Root = None) -> None:
    """Recover native SQL/Bronze storage from an already captured private capsule."""
    from ashare_decision_engine.storage.cninfo_cash_actions import import_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = import_evidence(connection, resolved, capture_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-public-actions")
def replay_public_actions(capture_sha: str, root: Root = None) -> None:
    """Verify exact native source, SQL, Bronze and report without repair or network."""
    from ashare_decision_engine.storage.cninfo_cash_actions import replay_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_evidence(connection, resolved, capture_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


def _fail_public_action_source() -> None:
    typer.echo("Official cash-notice operation failed; check source evidence or PostgreSQL. Details withheld.", err=True)
    raise typer.Exit(1) from None


@app.command("normalize-public-bars")
def normalize_public_bars(capture_sha: str, calendar_path: str, calendar_sha: str, root: Root = None) -> None:
    """Publish an independent public quote root from retained source evidence."""
    from ashare_decision_engine.storage.baostock_market import publish_observed_bars
    from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_observed_bars(connection, resolved, capture_sha,
                ManifestRef(path=calendar_path, sha256=calendar_sha))
    except Exception:
        _fail_public_bar_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-normalized-bars")
def replay_normalized_bars(normalization_sha: str, root: Root = None) -> None:
    """Read-only public quote SQL, native, calendar, Bronze and Parquet replay."""
    from ashare_decision_engine.storage.baostock_market import replay_observed_bars
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_observed_bars(connection, resolved, normalization_sha)
    except Exception:
        _fail_public_bar_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


def _fail_public_bar_source() -> None:
    typer.echo("Public market operation failed; check source evidence or PostgreSQL. Details withheld.", err=True)
    raise typer.Exit(1) from None


@app.command("normalize-public-factors")
def normalize_public_factors(bar_sha: str, verification_sha: str, documents_sha: str, root: Root = None) -> None:
    """Publish a separate quote-driven back-factor root from retained evidence."""
    from ashare_decision_engine.storage.baostock_factors import publish_back_factors
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_back_factors(connection, resolved, bar_sha, verification_sha, documents_sha)
    except Exception:
        _fail_public_factor_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-normalized-factors")
def replay_normalized_factors(normalization_sha: str, root: Root = None) -> None:
    """Read-only factor SQL, original quotes/events, documents and Parquet replay."""
    from ashare_decision_engine.storage.baostock_factors import replay_back_factors
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_back_factors(connection, resolved, normalization_sha)
    except Exception:
        _fail_public_factor_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


def _fail_public_factor_source() -> None:
    typer.echo("Public factor operation failed; check retained source evidence or PostgreSQL. Details withheld.", err=True)
    raise typer.Exit(1) from None


@app.command("normalize-public-indicators")
def normalize_public_indicators(factor_sha: str, root: Root = None) -> None:
    """Publish four native fields from an exactly retained evidence parent."""
    from ashare_decision_engine.storage.baostock_indicators import publish_observed_indicators
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_observed_indicators(connection, resolved, factor_sha)
    except Exception:
        _fail_public_indicator_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-normalized-indicators")
def replay_normalized_indicators(normalization_sha: str, root: Root = None) -> None:
    """Read-only native-indicator SQL, evidence-parent and Parquet replay."""
    from ashare_decision_engine.storage.baostock_indicators import replay_observed_indicators
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_observed_indicators(connection, resolved, normalization_sha)
    except Exception:
        _fail_public_indicator_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


def _fail_public_indicator_source() -> None:
    typer.echo("Public indicator operation failed; check retained source evidence or PostgreSQL. Details withheld.", err=True)
    raise typer.Exit(1) from None


@app.command("derive-public-price-returns")
def derive_public_price_returns(factor_sha: str, decision_time: str, root: Root = None) -> None:
    """Publish observed provider price changes at an explicit knowledge cutoff."""
    from ashare_decision_engine.data.providers.baostock_observed import source_clock
    from ashare_decision_engine.storage.postgres import connect
    from ashare_decision_engine.storage.provider_price_returns import publish_observed_price_returns

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_observed_price_returns(connection, resolved, factor_sha, source_clock(decision_time))
    except Exception:
        _fail_public_price_returns()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-public-price-returns")
def replay_public_price_returns(feature_sha: str, root: Root = None) -> None:
    """Read-only price-change source, feature Parquet and report replay."""
    from ashare_decision_engine.storage.postgres import connect
    from ashare_decision_engine.storage.provider_price_returns import replay_observed_price_returns

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_observed_price_returns(connection, resolved, feature_sha)
    except Exception:
        _fail_public_price_returns()
    typer.echo(json.dumps(receipt, sort_keys=True))


def _fail_public_price_returns() -> None:
    typer.echo("Public price-return operation failed; check retained source evidence, cutoff or PostgreSQL. Details withheld.", err=True)
    raise typer.Exit(1) from None


@app.command("normalize-public-actions")
def normalize_public_actions(capture_sha: str, plan_sha: str, approval_sha: str, root: Root = None) -> None:
    """Publish four qualified observed snapshots from existing private source evidence."""
    from ashare_decision_engine.storage.cninfo_cash_history import publish_observed_cash
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_observed_cash(connection, resolved, capture_sha, plan_sha, approval_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-normalized-actions")
def replay_normalized_actions(normalization_sha: str, root: Root = None) -> None:
    """Read-only source, SQL, Bronze, qualified Silver and report replay."""
    from ashare_decision_engine.storage.cninfo_cash_history import replay_observed_cash
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_observed_cash(connection, resolved, normalization_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("register-public-actions")
def register_public_actions(normalization_sha: str, root: Root = None) -> None:
    """Register the four replayed candidate snapshots without source-acceptance authority."""
    from ashare_decision_engine.storage.cninfo_cash_registration import register_observed_cash
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = register_observed_cash(connection, resolved, normalization_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-action-registration")
def replay_action_registration(registration_sha: str, root: Root = None) -> None:
    """Read-only operational registry replay; never repairs missing rows."""
    from ashare_decision_engine.storage.cninfo_cash_registration import replay_cash_registration
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_cash_registration(connection, resolved, registration_sha)
    except Exception:
        _fail_public_action_source()
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("capture-public-statements")
def capture_public_statements(annual_metadata_sha: str, interim_metadata_sha: str, allow_network: bool = False, root: Root = None) -> None:
    """Capture two reviewed official financial PDFs; store native source evidence only."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for the two bounded official PDF reads")
    from ashare_decision_engine.storage.cninfo_financial import capture_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = capture_evidence(connection, resolved, annual_metadata_sha, interim_metadata_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-public-statements")
def replay_public_statements(source_sha: str, root: Root = None) -> None:
    """Offline hash/pin/metadata/table/SQL/Bronze replay of public financial evidence."""
    from ashare_decision_engine.storage.cninfo_financial import load_evidence, store_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = store_evidence(connection, resolved, load_evidence(resolved, source_sha))
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("normalize-public-statements")
def normalize_public_statements(source_sha: str, root: Root = None) -> None:
    """Publish six typed original-income facts and a readable source-bound report."""
    from ashare_decision_engine.storage.cninfo_fundamentals import publish_original_income
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = publish_original_income(connection, resolved, source_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("archive-public-statement-pdfs")
def archive_public_statement_pdfs(
    source_sha: str, annual_pdf: Path, interim_pdf: Path, root: Root = None,
) -> None:
    """Retain and reparse both pinned original PDFs without network or SQL writes."""
    from ashare_decision_engine.storage.cninfo_financial_documents import archive_full_documents

    try:
        receipt = archive_full_documents(_root(root), source_sha, annual_pdf, interim_pdf)
    except Exception:
        typer.echo("Official financial PDF archive failed; check the source capture, original files and local immutable storage.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-statement-pdfs")
def replay_statement_pdfs(replay_sha: str, root: Root = None) -> None:
    """Read-only full original-byte and selected-table parser replay."""
    from ashare_decision_engine.storage.cninfo_financial_documents import replay_full_documents

    try:
        receipt = replay_full_documents(_root(root), replay_sha)
    except Exception:
        typer.echo("Official financial PDF replay failed; retain the prior evidence and inspect the pinned local bundle.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-normalized-statements")
def replay_normalized_statements(normalization_sha: str, root: Root = None) -> None:
    """Offline exact native-to-Silver/report replay without dataset promotion."""
    from ashare_decision_engine.storage.cninfo_fundamentals import replay_original_income
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_original_income(connection, resolved, normalization_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("retain-statement-review")
def retain_statement_review(review_json: Path, root: Root = None) -> None:
    """Retain a closed observed metadata/body review without admitting a source."""
    from ashare_decision_engine.storage.cninfo_financial_reviews import retain_financial_review

    try:
        receipt = retain_financial_review(_root(root), review_json)
    except Exception:
        typer.echo("Official financial review retention failed; check the closed query scope, pinned originals and review files.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("assess-statement-review")
def assess_statement_review(review_sha: str, decision_time: str, root: Root = None) -> None:
    """Read-only source-review readiness and explicit point-in-time blockers."""
    from datetime import datetime

    from ashare_decision_engine.storage.cninfo_financial_reviews import assess_financial_review

    try:
        result = assess_financial_review(_root(root), review_sha, decision_time=datetime.fromisoformat(decision_time))
    except Exception:
        typer.echo("Official financial review assessment failed; retain prior evidence and inspect the exact bundle and UTC decision time.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result, sort_keys=True))


@app.command("register-public-statements")
def register_public_statements(normalization_sha: str, root: Root = None) -> None:
    """Register two native statements and their six-fact Silver version separately."""
    from ashare_decision_engine.storage.cninfo_registration import register_original_income
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = register_original_income(connection, resolved, normalization_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("replay-statement-registration")
def replay_statement_registration(registration_sha: str, root: Root = None) -> None:
    """Replay exact registered native/fact counts without modifying operational state."""
    from ashare_decision_engine.storage.cninfo_registration import replay_income_registration
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            receipt = replay_income_registration(connection, resolved, registration_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command("ingest-announcements")
def ingest_announcements(csmar_probe_sha: str, allow_network: bool = False, root: Root = None) -> None:
    """Match a bounded CSMAR announcement query to official metadata and actual PDFs."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for the official query and bounded document reads")
    from ashare_decision_engine.storage.announcement_ingestion import ingest_matched_announcements

    try:
        receipt = ingest_matched_announcements(_root(root), csmar_probe_sha)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(receipt, sort_keys=True))


@app.command()
def login(root: Root = None) -> None:
    """Interactively log in once; only the token is stored locally, mode 600."""
    from ashare_decision_engine.data.csmar_session import save_token, session_path
    from ashare_decision_engine.data.providers.csmar import CsmarClient

    resolved = _root(root)
    try:
        session_path(resolved)
        typer.echo("CSMAR 登录: 账号与密码仅用于这次 HTTPS 请求, 不保存。新会话可能替换此前会话。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            account = getpass.getpass("CSMAR 账号(隐藏输入): ")
            password = getpass.getpass("CSMAR 密码(隐藏输入): ")
        token = CsmarClient().login(account, password)
        save_token(resolved, token)
    except Exception as error:
        _fail(error)
    typer.echo("CSMAR 登录成功。令牌已保存到本机私有目录; 行情/公告权限仍需分别验证。")


@app.command("check-access")
def check_access(allow_network: bool = False, root: Root = None) -> None:
    """One explicit database-list request; no claim of announcement entitlement."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for one access check")
    from ashare_decision_engine.data.csmar_session import load_token
    from ashare_decision_engine.data.providers.csmar import CsmarClient

    try:
        databases = CsmarClient(load_token(_root(root))).databases()
    except Exception as error:
        _fail(error)
    typer.echo(
        json.dumps(
            {
                "login_valid": True,
                "database_count": len(databases),
                "announcement_access_verified": False,
            }
        )
    )


@app.command("start-db")
def start_db(root: Root = None) -> None:
    """Initialize/start private local PostgreSQL, then create the intake schema."""
    from ashare_decision_engine.storage.csmar import initialize
    from ashare_decision_engine.storage.postgres import connect, start_local

    try:
        resolved = _root(root)
        start_local(resolved)
        with connect(resolved) as connection:
            initialize(connection)
    except Exception as error:
        _fail(error)
    typer.echo(
        "PostgreSQL ready: ashare_decision_engine; private Unix socket only, no TCP listener."
    )


@app.command("stop-db")
def stop_db(root: Root = None) -> None:
    """Stop only this project's PostgreSQL cluster; retain all data."""
    from ashare_decision_engine.storage.postgres import stop_local

    try:
        stop_local(_root(root))
    except Exception as error:
        _fail(error)
    typer.echo("Project PostgreSQL stopped; data retained.")


@app.command("import-csv")
def import_csv(
    file: Annotated[Path, typer.Option(exists=True, dir_okay=False)], root: Root = None
) -> None:
    """Validate and atomically import a local TRD_Dalyr CSV into PostgreSQL."""
    from ashare_decision_engine.storage.csmar import import_csv as ingest
    from ashare_decision_engine.storage.postgres import connect

    try:
        with connect(_root(root)) as connection:
            result = ingest(connection, file)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("import-file")
def import_file(
    file: Annotated[Path, typer.Option(dir_okay=False, help="TRD_Dalyr CSV with Markettype.")],
    root: Root = None,
) -> None:
    """Verify and commit one complete local export, retaining excluded B-share rows for audit."""
    from ashare_decision_engine.storage.csmar_file import import_file as ingest
    from ashare_decision_engine.storage.postgres import connect

    try:
        with connect(_root(root)) as connection:
            result = ingest(connection, file)
    except Exception:
        typer.echo(
            "CSMAR file import failed. Check the CSV layout, market codes, A-share values, "
            "duplicate keys and local PostgreSQL schema. Run csmar start-db after upgrading.",
            err=True,
        )
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result, indent=2))


@app.command("replay-file")
def replay_file(source_sha256: str, root: Root = None) -> None:
    """Verify a complete file and its A-share observations without the original CSV."""
    from ashare_decision_engine.storage.csmar_file import replay_file as verify
    from ashare_decision_engine.storage.postgres import connect

    try:
        with connect(_root(root)) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = verify(connection, source_sha256)
    except Exception:
        typer.echo("CSMAR file replay failed. Check the file SHA-256 and stored evidence.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result, indent=2))


@app.command("replay")
def replay(batch_id: str, root: Root = None) -> None:
    """Rebuild and compare database observations with the exact stored source."""
    from ashare_decision_engine.storage.csmar import replay as verify
    from ashare_decision_engine.storage.postgres import connect

    try:
        with connect(_root(root)) as connection:
            result = verify(connection, batch_id)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("probe-contract")
def probe_contract(batch_id: str, allow_network: bool = False, root: Root = None) -> None:
    """Capture dictionary plus at most two bounded counts; no market-row import."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for bounded contract probes")
    from datetime import UTC, datetime, timedelta

    from ashare_decision_engine.data.csmar_contract import ContractEvidence
    from ashare_decision_engine.data.csmar_session import load_token
    from ashare_decision_engine.data.providers.csmar import CsmarClient, download_unit_manual
    from ashare_decision_engine.storage.csmar_contract import (
        load_batch,
        project_field_types,
        store_evidence,
    )
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            batch, _ = load_batch(connection, batch_id)
        capture_started_at = datetime.now(UTC)
        client = CsmarClient(load_token(resolved))
        fields = project_field_types(client.daily_fields())
        source_count = expanded_count = None
        expanded_end = None
        scope = batch["request_metadata"]
        if scope:
            start, end = date.fromisoformat(scope["start"]), date.fromisoformat(scope["end"])
            source_count = client.daily_count(scope["symbol"], start, end)
            candidate = end + timedelta(days=1)
            # Never extend beyond the transport's 31-day/past-date budget.
            from zoneinfo import ZoneInfo

            if (candidate - start).days <= 30 and candidate < datetime.now(ZoneInfo("Asia/Shanghai")).date():
                expanded_count = client.daily_count(scope["symbol"], start, candidate)
                expanded_end = candidate
        manual = download_unit_manual()
        evidence = ContractEvidence(batch_id=batch_id, source_sha256=batch["source_sha256"],
            capture_started_at=capture_started_at, observed_at=datetime.now(UTC), schema_fields=fields, request_metadata=scope,
            source_count=source_count, expanded_end=expanded_end, expanded_count=expanded_count)
        sha = store_evidence(resolved, evidence, manual)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps({"evidence_sha256": sha, "batch_id": batch_id,
                          "source_count": source_count, "expanded_count": expanded_count,
                          "policy_use_authorized": False}))


@app.command("contract-check")
def contract_check(batch_id: str, evidence_sha256: str, root: Root = None) -> None:
    """Offline immutable-source/core-unit audit; exit 2 until formal P2 gates close."""
    from ashare_decision_engine.storage.csmar_contract import audit_batch
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = audit_batch(connection, resolved, batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == "BLOCKED":
        raise typer.Exit(2)


@app.command("fetch-daily")
def fetch_daily(
    symbol: str, start: str, end: str, allow_network: bool = False, root: Root = None
) -> None:
    """One stock, ≤31 past civil dates, one API call; research-only SQL intake."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for one query")
    from ashare_decision_engine.data.csmar_session import load_token
    from ashare_decision_engine.data.providers.csmar import CsmarClient
    from ashare_decision_engine.storage.csmar import import_api_rows
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            rows = CsmarClient(load_token(resolved)).query_daily(
                symbol, date.fromisoformat(start), date.fromisoformat(end)
            )
            result = import_api_rows(
                connection, rows, {"symbol": symbol, "start": start, "end": end}
            )
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("probe-coverage")
def probe_coverage(batch_id: str, allow_network: bool = False, root: Root = None) -> None:
    """Public SZSE calendar + ≤10 event pages for one scoped symbol; no token."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for bounded public coverage probes")
    from datetime import UTC, datetime

    from ashare_decision_engine.data.csmar_coverage import CoverageEvidence
    from ashare_decision_engine.data.providers.szse_coverage import (
        SzseCoverageClient,
        source_hashes,
    )
    from ashare_decision_engine.storage.csmar_contract import load_batch
    from ashare_decision_engine.storage.csmar_coverage import batch_scope, store_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            batch, _ = load_batch(connection, batch_id)
        symbol, start, end = batch_scope(batch)
        started = datetime.now(UTC)
        raws = SzseCoverageClient().capture(symbol, start, end)
        evidence = CoverageEvidence(batch_id=batch_id, source_sha256=batch["source_sha256"],
            symbol=symbol, start_date=start, end_date=end, capture_started_at=started,
            capture_completed_at=datetime.now(UTC), source_hashes=source_hashes(raws))
        sha = store_evidence(resolved, evidence, raws)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps({"evidence_sha256": sha, "batch_id": batch_id,
                          "public_source_requests": len(raws), "policy_use_authorized": False}))


@app.command("coverage-check")
def coverage_check(batch_id: str, evidence_sha256: str, root: Root = None) -> None:
    """Offline independent-calendar/event audit; exit 2 while formal gates remain."""
    from ashare_decision_engine.storage.csmar_coverage import audit_batch
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = audit_batch(connection, resolved, batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == "BLOCKED":
        raise typer.Exit(2)


@app.command("probe-status")
def probe_status(batch_id: str, coverage_evidence_sha256: str, allow_network: bool = False, root: Root = None) -> None:
    """Three fixed-table CSMAR requests; six state/measure fields, no adjusted prices."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for bounded historical state probes")
    import hashlib
    from datetime import UTC, datetime

    from ashare_decision_engine.data.csmar_session import load_token
    from ashare_decision_engine.data.csmar_status import StatusEvidence
    from ashare_decision_engine.data.providers.csmar import CsmarClient
    from ashare_decision_engine.data.providers.csmar_status import capture
    from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
    from ashare_decision_engine.storage.csmar_status import load_context, store_evidence
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            _, _, coverage, _ = load_context(connection, resolved, batch_id, coverage_evidence_sha256)
        started = datetime.now(UTC)
        snapshot = capture(CsmarClient(load_token(resolved)), coverage.symbol, coverage.start_date, coverage.end_date)
        evidence = StatusEvidence(batch_id=batch_id, coverage_evidence_sha256=coverage_evidence_sha256,
            snapshot_sha256=hashlib.sha256(canonical_json_bytes(snapshot)).hexdigest(),
            capture_started_at=started, capture_completed_at=datetime.now(UTC))
        sha = store_evidence(resolved, evidence, snapshot)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps({"batch_id": batch_id, "evidence_sha256": sha,
                          "source_count": snapshot["count"], "policy_use_authorized": False}))


@app.command("status-check")
def status_check(batch_id: str, evidence_sha256: str, root: Root = None) -> None:
    """Offline daily-state cross-check; formally blocked audits exit 2."""
    from ashare_decision_engine.storage.csmar_status import audit_batch
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = audit_batch(connection, resolved, batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == "BLOCKED":
        raise typer.Exit(2)


@app.command("session-status-check")
def session_status_check(batch_id: str, evidence_sha256: str, root: Root = None) -> None:
    """Offline v2 open-session/memo sample audit; no provider call or SQL write."""
    from ashare_decision_engine.storage.csmar_suspension_samples import audit_batch
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = audit_batch(connection, resolved, batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == "BLOCKED":
        raise typer.Exit(2)


@app.command("reconciliation-check")
def reconciliation_check(batch_id: str, evidence_sha256: str, root: Root = None) -> None:
    """Explain amount differences and memo identity collisions; retain every blocker."""
    from ashare_decision_engine.storage.csmar_reconciliation import reconcile_batch
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = reconcile_batch(connection, resolved, batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    raise typer.Exit(2)


@app.command("probe-reconciliation")
def probe_reconciliation(
    batch_id: str, evidence_sha256: str, allow_network: bool = False, root: Root = None,
) -> None:
    """Recapture one verified historical sample with five bounded provider requests."""
    if not allow_network:
        raise typer.BadParameter("pass --allow-network for one bounded source recapture")
    from ashare_decision_engine.orchestration.csmar_reconciliation import recapture_sample

    try:
        result = recapture_sample(_root(root), batch_id, evidence_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("upgraded-source-check")
def upgraded_source_check(
    session_evidence_sha256: str, daily_probe_sha256: str, event_probe_sha256: str, root: Root = None,
) -> None:
    """Check explicit upgraded quotes + dated events; no source substitution or P2 promotion."""
    from ashare_decision_engine.storage.csmar_trading_sources import audit_trading_sources
    from ashare_decision_engine.storage.postgres import connect

    try:
        resolved = _root(root)
        with connect(resolved) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            result = audit_trading_sources(connection, resolved, session_evidence_sha256,
                                          daily_probe_sha256, event_probe_sha256)
    except Exception as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    # Scoped consistency never closes the separate end-to-end acceptance gate.
    raise typer.Exit(2)
