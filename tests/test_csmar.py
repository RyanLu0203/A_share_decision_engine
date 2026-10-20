from __future__ import annotations

import csv
import io
import json
import os
import warnings
from datetime import date
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from click import unstyle
from psycopg import sql
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.csmar import csv_rows, observations
from ashare_decision_engine.data.csmar_session import load_token, save_token, session_path
from ashare_decision_engine.data.providers.csmar import FIELDS, CsmarClient, CsmarError
from ashare_decision_engine.storage.csmar import import_api_rows, initialize, publish, replay
from ashare_decision_engine.storage.postgres import connect


def native(**changes):
    return {
        "Stkcd": "000001",
        "Trddt": "2025-01-02",
        "Opnprc": "10",
        "Hiprc": "12",
        "Loprc": "9",
        "Clsprc": "11",
        "Dnshrtrd": "100",
        "Dnvaltrd": "1100",
        **changes,
    }


def csv_bytes(rows):
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def client_response(payload, *, status=200):
    return CsmarClient(
        "synthetic-token",
        transport=httpx.MockTransport(lambda request: httpx.Response(status, content=payload)),
    )


def test_csv_preserves_source_and_leading_zero():
    raw = csv_bytes([native(StockName="synthetic")])
    columns, rows = csv_rows(raw)
    assert columns[-1] == "StockName"
    assert rows[0]["Stkcd"] == "000001"
    assert observations(rows, observed_date=date(2025, 1, 3))[0]["symbol"] == "000001.SZ"


@pytest.mark.parametrize(
    "changes",
    [
        {"Clsprc": ""},
        {"Clsprc": "NaN"},
        {"Clsprc": "Infinity"},
        {"Dnvaltrd": "-1"},
        {"Dnshrtrd": "1.2"},
        {"Opnprc": "10.0000001"},
        {"Hiprc": "8"},
        {"Loprc": "0"},
        {"Stkcd": "900001"},
        {"Stkcd": True},
        {"Trddt": "2099-01-01"},
        {"Clsprc": "1e19"},
    ],
)
def test_bad_observations_fail(changes):
    with pytest.raises(ValueError):
        observations([native(**changes)], observed_date=date(2025, 1, 3))


def test_duplicates_fail():
    with pytest.raises(ValueError, match="duplicate"):
        observations([native(), native()], observed_date=date(2025, 1, 3))


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"a,b\n1,2",
        b"\xff",
        csv_bytes([native()]).replace(b"Clsprc", b"Hiprc"),
        csv_bytes([native()]) + b"1,2\n",
    ],
)
def test_bad_csv_fails(payload):
    with pytest.raises((ValueError, UnicodeError)):
        csv_rows(payload)


@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        b"null",
        b'{"code":true,"data":[]}',
        b'{"code":0,"code":0,"data":[]}',
        b'{"code":0,"data":NaN}',
        b'{"code":-3004,"msg":"secret-echo"}',
        b'{"code":0}',
    ],
)
def test_api_failure_sanitized(payload):
    with pytest.raises(CsmarError) as exc:
        client_response(payload).databases()
    assert "secret-echo" not in str(exc.value)


def test_api_redirect_not_followed():
    with pytest.raises(CsmarError):
        client_response(b"", status=302).databases()


def test_api_request_contract_and_login():
    calls = []

    def handle(request):
        calls.append(request)
        assert str(request.url).startswith("https://data.csmar.com/api/")
        if request.url.path.endswith("login"):
            assert json.loads(request.content)["pwd"] == "synthetic-password"
            return httpx.Response(200, json={"code": 0, "data": {"token": "synthetic-token"}})
        assert request.headers["Token"] == "synthetic-token"
        body = json.loads(request.content)
        assert body["columns"] == list(FIELDS)
        assert body["condition"] == "Stkcd='000001'"
        return httpx.Response(200, json={"code": 0, "data": {"previewDatas": [native()]}})

    client = CsmarClient(transport=httpx.MockTransport(handle))
    assert client.login("synthetic-account", "synthetic-password") == "synthetic-token"
    assert client.query_daily("000001.SZ", date(2025, 1, 1), date(2025, 1, 3)) == [native()]
    assert len(calls) == 2


@pytest.mark.parametrize(
    "symbol,start,end",
    [
        ("000001';drop", date(2025, 1, 1), date(2025, 1, 3)),
        ("000001.SZ", date(2025, 1, 1), date(2025, 2, 2)),
        ("000001.SZ", date(2099, 1, 1), date(2099, 1, 2)),
    ],
)
def test_api_scope_before_network(symbol, start, end):
    def forbidden(request):
        raise AssertionError("network forbidden")

    with pytest.raises(CsmarError):
        CsmarClient("test", transport=httpx.MockTransport(forbidden)).query_daily(
            symbol, start, end
        )


def test_private_session(tmp_path):
    save_token(tmp_path, "synthetic-only")
    assert load_token(tmp_path) == "synthetic-only"
    token_file = session_path(tmp_path)
    assert token_file.stat().st_mode & 0o777 == 0o600
    token_file.chmod(0o644)
    with pytest.raises(ValueError):
        load_token(tmp_path)


def test_session_symlink_refused(tmp_path):
    (tmp_path / ".local").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        save_token(tmp_path, "synthetic-only")


@pytest.fixture(params=[False, True], ids=["plain", "color"])
def cli_error_colors(request, monkeypatch):
    import typer.rich_utils

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(typer.rich_utils, "FORCE_TERMINAL", request.param)
    monkeypatch.setattr(typer.rich_utils, "COLOR_SYSTEM", "standard" if request.param else None)
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root",
                        lambda *_: pytest.fail("unauthorized command reached private source setup"))
    return request.param


def test_cli_requires_explicit_network(cli_error_colors):
    result = CliRunner().invoke(app, ["csmar", "check-access"])
    assert result.exit_code == 2
    assert ("\x1b[" in result.output) is cli_error_colors
    assert "pass --allow-network" in unstyle(result.output)


def test_login_never_prints_credentials(monkeypatch, tmp_path):
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "src").mkdir()
    monkeypatch.setattr("getpass.getpass", lambda prompt: "synthetic-password")
    monkeypatch.setattr(CsmarClient, "login", lambda *args: "synthetic-token")
    result = CliRunner().invoke(app, ["csmar", "login", "--root", str(tmp_path)])
    assert result.exit_code == 0
    assert "synthetic" not in result.output
    assert load_token(tmp_path) == "synthetic-token"


def test_login_refuses_nonhidden_fallback(monkeypatch, tmp_path):
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "src").mkdir()

    def no_tty(prompt):
        from getpass import GetPassWarning

        warnings.warn("cannot disable echo", GetPassWarning, stacklevel=2)
        raise AssertionError("must not fall back to visible input")

    monkeypatch.setattr("getpass.getpass", no_tty)
    result = CliRunner().invoke(app, ["csmar", "login", "--root", str(tmp_path)])
    assert result.exit_code == 1
    assert not session_path(tmp_path).exists()


@pytest.fixture(scope="module")
def postgres_database():
    """A disposable real PostgreSQL database; never SQLite, never user tables."""
    root = Path(__file__).resolve().parents[1]
    dsn = os.environ.get("CSMAR_TEST_ADMIN_DSN")
    admin = psycopg.connect(dsn) if dsn else connect(root, database="postgres")
    admin.autocommit = True
    name = "ashare_csmar_test_" + uuid4().hex
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        connection = psycopg.connect(dsn, dbname=name) if dsn else connect(root, database=name)
        with connection:
            initialize(connection)
        yield (dsn, root, name)
    finally:
        admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        admin.close()


@pytest.fixture()
def db(postgres_database):
    dsn, root, name = postgres_database
    connection = psycopg.connect(dsn, dbname=name) if dsn else connect(root, database=name)
    try:
        with connection.transaction():
            yield connection
            raise psycopg.Rollback()
    finally:
        connection.close()


def test_sql_roundtrip_exact_source_and_idempotency(db):
    raw = csv_bytes([native(StockName="synthetic")])
    first = publish(db, raw, "csv", {})
    second = publish(db, raw, "csv", {})
    assert first == second
    assert first["row_count"] == 1
    assert first["policy_use_authorized"] is False
    assert db.execute("SELECT count(*) FROM csmar.daily_observation").fetchone()[0] == 1
    assert bytes(db.execute("SELECT source_bytes FROM csmar.import_batch").fetchone()[0]) == raw


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE csmar.daily_observation SET close_cny=10.5",
        "UPDATE csmar.import_batch SET quality='{}'::jsonb",
        "UPDATE csmar.import_batch SET source_bytes='changed'::bytea",
    ],
)
def test_sql_replay_detects_tampering(db, statement):
    receipt = publish(db, csv_bytes([native()]), "csv", {})
    db.execute(statement)
    with pytest.raises(ValueError):
        replay(db, receipt["batch_id"])


def test_sql_rollback_whole_batch_on_storage_failure(db):
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute(
            "ALTER TABLE csmar.daily_observation ADD CONSTRAINT reject_synthetic CHECK (close_cny < 1)"
        )
        publish(db, csv_bytes([native()]), "csv", {})
    assert db.execute("SELECT count(*) FROM csmar.import_batch").fetchone()[0] == 0


def test_sql_rejects_invalid_batch_before_write(db):
    with pytest.raises(ValueError):
        publish(db, csv_bytes([native(), native()]), "csv", {})
    assert db.execute("SELECT count(*) FROM csmar.import_batch").fetchone()[0] == 0


def test_sql_api_roundtrip(db):
    receipt = import_api_rows(
        db, [native()], {"symbol": "000001.SZ", "start": "2025-01-01", "end": "2025-01-03"}
    )
    assert receipt["replay_verified"]


def test_sql_policy_guard(db):
    publish(db, csv_bytes([native()]), "csv", {})
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute("UPDATE csmar.import_batch SET policy_use_authorized=true")


@pytest.mark.parametrize(
    "changes", [{"Stkcd": "000002"}, {"Trddt": "2024-12-31"}, {"Unexpected": "secret-field"}]
)
def test_sql_api_scope_before_write(db, changes):
    with pytest.raises(ValueError):
        import_api_rows(
            db,
            [native(**changes)],
            {"symbol": "000001.SZ", "start": "2025-01-01", "end": "2025-01-03"},
        )
    assert db.execute("SELECT count(*) FROM csmar.import_batch").fetchone()[0] == 0
