"""Anonymous mock SDKs only. No account, user directory or network required."""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ashare_decision_engine.data.providers import baostock_session as access
from ashare_decision_engine.interfaces import diagnosis_live


@pytest.fixture(autouse=True)
def separate(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "_home", lambda: tmp_path / "access")


def sdk(code="0"):
    return SimpleNamespace(
        login=Mock(return_value=SimpleNamespace(error_code=code, error_msg="private detail")),
        logout=Mock(),
    )


def test_close_all_pages_before_next_client_even_from_a_different_thread():
    log = []
    barrier = threading.Barrier(4)

    def read(i):
        client = sdk()
        client.login.side_effect = lambda: (log.append(("open", i)), SimpleNamespace(error_code=0))[
            1
        ]
        client.logout.side_effect = lambda: log.append(("close", i))
        barrier.wait(timeout=5)
        with access.session(client):
            time.sleep(0.015)
            log.append(("page", i))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(read, range(4)))
    assert len(log) == 12
    for n in range(0, len(log), 3):
        assert log[n : n + 3] == [(stage, log[n][1]) for stage in ("open", "page", "close")]


def test_process_lock_deadline_and_abandoned_worker(tmp_path):
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from ashare_decision_engine.data.providers import baostock_session as gate
gate._home = lambda: Path(sys.argv[2])
gate.MAX_QUEUE_SECONDS = 0.1
try:
    with gate._exclusive():
        os._exit(0)
except TimeoutError:
    sys.exit(13)
"""

    def child():
        return subprocess.run(
            [
                sys.executable,
                "-BI",
                "-c",
                code,
                str(Path(access.__file__).parents[3]),
                str(access._home()),
            ],
            cwd=tmp_path,
            timeout=15,
            check=False,
        ).returncode

    with access._exclusive():
        assert child() == 13
    assert child() == 0
    # os._exit skipped the child's Python finally block.
    with access.session(sdk()):
        if os.name != "nt":
            assert (access._home() / "baostock.lock").stat().st_mode & 0o077 == 0


def test_restriction_survives_restarts_and_expires_once(monkeypatch):
    t = datetime(2026, 5, 6, 0, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return t.astimezone(tz)

    monkeypatch.setattr(access, "datetime", Clock)
    denied = sdk(10001011)
    allowed = sdk()
    with pytest.raises(ValueError, match="login failed"), access.session(denied):
        pytest.fail("no query on a denied login")
    denied.logout.assert_not_called()
    state_file = access._home() / "baostock.json"
    assert set(json.loads(state_file.read_text())) == {"policy", "observed", "count"}
    assert "private" not in state_file.read_text()
    entry = access.pause(t)
    assert entry == {"provider": "baostock", "retryAfter": "2026-05-06T14:30:00+08:00"}
    t += timedelta(hours=6) - timedelta(microseconds=1)
    with pytest.raises(ValueError, match="access paused"), access.session(allowed):
        pytest.fail()
    allowed.login.assert_not_called()
    assert access.pause(t) == entry
    t += timedelta(microseconds=1)
    assert access.pause(t) is None
    with access.session(allowed):
        pass
    allowed.logout.assert_called_once_with()
    with pytest.raises(ValueError), access.session(denied):
        pytest.fail()
    assert datetime.fromisoformat(access.pause(t)["retryAfter"]) == t + timedelta(hours=12)
    # Shanghai starts a new year before UTC.
    t = datetime(2026, 12, 31, 17, 15, tzinfo=UTC)
    with pytest.raises(ValueError), access.session(denied):
        pytest.fail()
    assert datetime.fromisoformat(access.pause(t)["retryAfter"]) == t + timedelta(hours=6)


def test_other_login_failure_does_not_freeze_or_leak_the_sdk_error():
    bad = sdk("other")
    with pytest.raises(ValueError, match=r"^BaoStock login failed$"), access.session(bad):
        pytest.fail()
    bad.login.side_effect = RuntimeError("not public")
    with pytest.raises(ValueError, match=r"^BaoStock login unavailable$"), access.session(bad):
        pytest.fail()
    bad.logout.assert_not_called()
    assert access.pause(datetime.now(UTC)) is None
    good = sdk()
    with pytest.raises(RuntimeError, match="page"), access.session(good):
        raise RuntimeError("page")
    good.logout.assert_called_once_with()


def test_socket_closed_even_on_sdk_error(monkeypatch):
    client = sdk("4")
    sock = Mock()
    monkeypatch.setitem(sys.modules, "baostock", client)
    monkeypatch.setitem(
        sys.modules, "baostock.common.context", SimpleNamespace(default_socket=sock)
    )
    with pytest.raises(ValueError), access.session(client):
        pytest.fail()
    sock.close.assert_called_once_with()
    client.login.return_value.error_code = "0"
    client.logout.side_effect = RuntimeError("private")
    with (
        pytest.raises(ValueError, match=r"^BaoStock logout unavailable$"),
        access.session(client, strict_logout=True),
    ):
        pass
    assert sock.close.call_count == 2
    with access.session(client):
        pass
    assert sock.close.call_count == 3


@pytest.mark.parametrize("payload", ["bad", "null", "{}", '{"observed": 3}', '{"count": 1}'])
def test_invalid_access_state_does_not_allow_a_login(payload):
    access._home().mkdir()
    (access._home() / "baostock.json").write_text(payload)
    assert access.pause(datetime.now(UTC)) == {
        "provider": "baostock",
        "error": "ACCESS_STATE_UNAVAILABLE",
    }
    client = sdk()
    with pytest.raises(ValueError), access.session(client):
        pytest.fail()
    client.login.assert_not_called()


def test_manual_repair_and_automatic_poll_respect_same_restriction(monkeypatch):
    with pytest.raises(ValueError), access.session(sdk("10001011")):
        pytest.fail()
    live = diagnosis_live.Workbench.__new__(diagnosis_live.Workbench)
    live.lock = threading.Lock()
    live.last = live.failure = None
    live.busy = False
    live.activity = {}
    live.validation = Mock()
    live.validation.status.return_value = {"through": "2026-01-01"}
    live.record = dict(sha="archive", day="2026-01-01")
    worker = Mock()
    monkeypatch.setattr(diagnosis_live, "Thread", worker)
    for manual in (False, True):
        response = live.pulse(manual)
        assert response["sourcePause"]["provider"] == "baostock"
        assert response["workspace"] == "archive"
        assert response["validation"]["through"] == "2026-01-01"
        assert not response["busy"]
    live.validation.check.assert_not_called()
    worker.assert_not_called()
