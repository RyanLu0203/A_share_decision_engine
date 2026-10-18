"""Read-only runtime diagnostics. Infrastructure readiness is not decision readiness."""

from __future__ import annotations

import os
import re
import stat
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ashare_decision_engine import __version__
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.state_connection import (
    PostgresStateConnection,
    StateTransportError,
)
from ashare_decision_engine.storage.state_locator import is_postgres_locator, read_locator
from ashare_decision_engine.storage.state_schema import schema_errors


class RuntimeCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    component: Literal["configuration", "runtime_directories", "state_locator", "state_backend"]
    status: Literal["PASS", "FAIL", "NOT_CHECKED"]
    code: Literal[
        "CONFIGURATION_INVALID", "DIRECTORIES_ACCESSIBLE", "DIRECTORIES_UNAVAILABLE",
        "POSTGRES_LOCATOR_VALID", "STATE_NOT_INITIALIZED", "STATE_LOCATOR_INVALID",
        "LEGACY_MIGRATION_REQUIRED", "POSTGRES_SCHEMA_VERIFIED", "POSTGRES_UNAVAILABLE",
        "STATE_SCHEMA_INVALID", "STATE_SCHEMA_UNVERIFIED", "DEPENDENCY_BLOCKED",
    ]
    next_step: Literal[
        "none", "review_configuration", "initialize_local_runtime", "inspect_runtime_paths",
        "inspect_state_locator", "migrate_legacy_state", "start_or_inspect_postgres",
        "inspect_state_schema",
    ] = "none"


class RuntimeReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    contract_version: Literal["runtime-readiness.v1"] = "runtime-readiness.v1"
    package_version: str = __version__
    checked_at: datetime
    status: Literal["RUNTIME_READY", "ACTION_REQUIRED"]
    checks: tuple[RuntimeCheck, ...]
    scope: Literal["LOCAL_RUNTIME_METADATA_ONLY"] = "LOCAL_RUNTIME_METADATA_ONLY"
    data_readiness: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    investment_readiness: Literal["NOT_ASSESSED"] = "NOT_ASSESSED"
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False


def _report(checks: list[RuntimeCheck], checked_at: datetime) -> RuntimeReadiness:
    return RuntimeReadiness(checked_at=checked_at,
                            status="RUNTIME_READY" if all(c.status == "PASS" for c in checks)
                            else "ACTION_REQUIRED", checks=tuple(checks))


def configuration_failure() -> RuntimeReadiness:
    """Never return exception text: config errors can contain arbitrary user input."""
    return _report([RuntimeCheck(component="configuration", status="FAIL",
                                code="CONFIGURATION_INVALID", next_step="review_configuration")],
                   datetime.now(UTC))


def _safe_directory(path: Path) -> bool:
    # Inspect each existing ancestor without following newly introduced symlinks.
    for candidate in (path, *path.parents):
        if not stat.S_ISDIR(candidate.lstat().st_mode):
            return False
    return os.access(path, os.R_OK | os.X_OK)


def _probe_backend(root: Path, schema: str) -> RuntimeCheck:
    try:
        connection = PostgresStateConnection(root, schema=schema, read_only=True)
    except (StateTransportError, ValueError, OSError):
        return RuntimeCheck(component="state_backend", status="FAIL", code="POSTGRES_UNAVAILABLE",
                            next_step="start_or_inspect_postgres")
    try:
        # Probe only metadata in one consistent, read-only snapshot. No full-row
        # integrity scans, migrations, provider requests, or snapshot replay.
        # v1 uses the transport's 5s connect timeout and a 1s per-statement timeout.
        connection.execute("SET statement_timeout = '1000ms'")
        connection.execute("SET lock_timeout = '1000ms'")
        connection.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if schema_errors(connection):
            return RuntimeCheck(component="state_backend", status="FAIL", code="STATE_SCHEMA_INVALID",
                                next_step="inspect_state_schema")
        return RuntimeCheck(component="state_backend", status="PASS", code="POSTGRES_SCHEMA_VERIFIED")
    except (StateTransportError, ValueError, TypeError, OSError):
        return RuntimeCheck(component="state_backend", status="FAIL", code="STATE_SCHEMA_UNVERIFIED",
                            next_step="inspect_state_schema")
    finally:
        with suppress(StateTransportError):
            connection.rollback()
        connection.close()


def check_runtime(layout: LakeLayout) -> RuntimeReadiness:
    """Observe current state without creating directories or opening legacy SQLite."""
    checked_at = datetime.now(UTC)
    checks: list[RuntimeCheck] = []
    try:
        accessible = all(_safe_directory(path) for path in layout.managed_directories())
    except (OSError, ValueError):
        accessible = False
    checks.append(RuntimeCheck(component="runtime_directories", status="PASS" if accessible else "FAIL",
                               code="DIRECTORIES_ACCESSIBLE" if accessible else "DIRECTORIES_UNAVAILABLE",
                               next_step="none" if accessible else "inspect_runtime_paths"))
    try:
        if not _safe_directory(layout.state_db.parent):
            raise ValueError("unsafe state parent")
        if not stat.S_ISREG(layout.state_db.lstat().st_mode):
            raise ValueError("state locator must be a regular file")
        if not is_postgres_locator(layout.state_db):
            check = RuntimeCheck(component="state_locator", status="FAIL", code="LEGACY_MIGRATION_REQUIRED",
                                 next_step="migrate_legacy_state")
        else:
            locator = read_locator(layout.state_db)
            # Validate the schema before making a database connection, even if
            # the locator has been edited outside this process.
            if re.fullmatch(r"state(?:_[a-z0-9_]{1,48})?", locator["schema"]) is None:
                raise ValueError("invalid schema")
            check = RuntimeCheck(component="state_locator", status="PASS", code="POSTGRES_LOCATOR_VALID")
    except FileNotFoundError:
        check = RuntimeCheck(component="state_locator", status="FAIL", code="STATE_NOT_INITIALIZED",
                             next_step="initialize_local_runtime")
    except (OSError, ValueError, TypeError):
        check = RuntimeCheck(component="state_locator", status="FAIL", code="STATE_LOCATOR_INVALID",
                             next_step="inspect_state_locator")
    checks.append(check)
    if check.status == "PASS":
        checks.append(_probe_backend(Path(locator["root"]), locator["schema"]))
    else:
        checks.append(RuntimeCheck(component="state_backend", status="NOT_CHECKED", code="DEPENDENCY_BLOCKED"))
    return _report(checks, checked_at)
