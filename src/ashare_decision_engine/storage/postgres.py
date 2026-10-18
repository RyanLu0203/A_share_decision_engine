"""Dedicated local PostgreSQL cluster; never falls back to SQLite."""

from __future__ import annotations

import getpass
import hashlib
import os
import shutil
import stat
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

DATABASE = "ashare_decision_engine"


def socket_dir(root: Path) -> Path:
    # Unix sockets have a short OS path limit; do not place them in a deep checkout.
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]
    return Path.home() / ".ashare-postgres" / identity


def connect(root: Path, *, database: str = DATABASE) -> Any:
    import psycopg

    return psycopg.connect(
        host=str(socket_dir(root)),
        dbname=database,
        user=getpass.getuser(),
        port=5432,
        connect_timeout=5,
        options="-c statement_timeout=30000 -c lock_timeout=5000",
    )


def _binary(name: str) -> str:
    for directory in (
        Path("/opt/homebrew/opt/postgresql@17/bin"),
        Path("/usr/local/opt/postgresql@17/bin"),
    ):
        target = directory / name
        if target.is_file():
            return str(target)
    found = shutil.which(name)
    if not found:
        raise RuntimeError("PostgreSQL binaries missing; install PostgreSQL 17")
    return found


def _private(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("PostgreSQL path must not be a symlink")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("PostgreSQL directory must be owner-only")


def _cluster(root: Path) -> Path:
    parent = root / ".local"
    if parent.is_symlink():
        raise ValueError("local directory must not be a symlink")
    parent.mkdir(mode=0o700, exist_ok=True)
    if parent.stat().st_uid != os.getuid() or stat.S_IMODE(parent.stat().st_mode) & 0o022:
        raise ValueError("local directory must not be writable by others")
    path = parent / "postgres"
    if path.is_symlink():
        raise ValueError("PostgreSQL cluster must not be a symlink")
    return path


def _run(arguments: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=timeout)


def start_local(root: Path) -> None:
    import psycopg
    from psycopg import sql

    cluster = _cluster(root)
    socket = socket_dir(root)
    _private(socket.parent)
    _private(socket)
    if not (cluster / "PG_VERSION").exists():
        if cluster.exists():
            raise ValueError("existing unrecognized PostgreSQL directory; refusing initialization")
        _run(
            [
                _binary("initdb"),
                "-D",
                str(cluster),
                "--auth-local=peer",
                "--auth-host=scram-sha-256",
                "--encoding=UTF8",
                "--locale=C",
            ]
        )
    _private(cluster)
    status = subprocess.run([_binary("pg_ctl"), "-D", str(cluster), "status"], capture_output=True)
    if status.returncode == 3:
        _run(
            [
                _binary("pg_ctl"),
                "-D",
                str(cluster),
                "-l",
                str(cluster / "server.log"),
                "-o",
                f"-c listen_addresses='' -c unix_socket_directories='{socket}' -c unix_socket_permissions=0700",
                "-w",
                "-t",
                "30",
                "start",
            ]
        )
    elif status.returncode != 0:
        raise RuntimeError("could not inspect PostgreSQL status")
    with connect(root, database="postgres") as connection:
        connection.autocommit = True
        if connection.execute("SHOW listen_addresses").fetchone()[0] != "":
            raise ValueError("project PostgreSQL must not expose a TCP listener")
        if not connection.execute(
            "SELECT 1 FROM pg_database WHERE datname=%s", (DATABASE,)
        ).fetchone():
            with suppress(psycopg.errors.DuplicateDatabase):
                connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DATABASE)))


def stop_local(root: Path) -> None:
    cluster = _cluster(root)
    if not (cluster / "PG_VERSION").is_file():
        raise ValueError("project PostgreSQL is not initialized")
    _private(cluster)
    _run([_binary("pg_ctl"), "-D", str(cluster), "-m", "fast", "-w", "-t", "30", "stop"])
