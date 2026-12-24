"""One anonymous BaoStock connection per local user, across workers and checkouts."""

from __future__ import annotations

import errno
import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

# https://www.baostock.com/blacklist forbids concurrent connections.
# An outer quote deadline can terminate a waiting worker sooner.
POLICY = "baostock.access.v1"
MAX_QUEUE_SECONDS = 10.0
RESTRICTION = "10001011"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _home() -> Path:
    # Shared by isolated A/B installations. No SDK credentials, IPs or market records.
    return Path.home() / ".ashare-decision-engine" / "access"


def _try_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _exclusive() -> Iterator[None]:
    folder = _home()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Never replace or unlink the lock inode. Closing the descriptor releases it
    # even if a quote deadline kills the worker while the SDK is blocked.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(folder / "baostock.lock", flags, 0o600)
    try:
        deadline = time.monotonic() + MAX_QUEUE_SECONDS
        while True:
            try:
                _try_lock(fd)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("BaoStock queue deadline exceeded") from None
                time.sleep(min(left, 0.05))
                if time.monotonic() >= deadline:
                    raise TimeoutError("BaoStock queue deadline exceeded") from None
        yield
    finally:
        os.close(fd)


def _read() -> tuple[datetime, int] | None:
    try:
        raw = (_home() / "baostock.json").read_bytes()
    except FileNotFoundError:
        return None
    try:
        record = json.loads(raw)
        when = datetime.fromisoformat(record["observed"])
        count = record["count"]
        if (
            record["policy"] != POLICY
            or when.utcoffset() != timedelta(0)
            or type(count) is not int
            or not 1 <= count <= 366
        ):
            raise ValueError
        return when, count
    except (ValueError, KeyError, TypeError):
        raise ValueError("invalid BaoStock access state") from None


def _retry(entry: tuple[datetime, int]) -> datetime:
    # Locally observed strikes are a lower bound for all clients on a shared IP.
    return entry[0] + timedelta(hours=6 * entry[1])


def _restricted(when: datetime, previous: tuple[datetime, int] | None) -> None:
    count = 1
    if previous and previous[0].astimezone(SHANGHAI).year == when.astimezone(SHANGHAI).year:
        count += previous[1]
    with NamedTemporaryFile(mode="w", dir=_home(), delete=False) as handle:
        json.dump(dict(policy=POLICY, observed=when.isoformat(), count=count), handle)
    Path(handle.name).replace(_home() / "baostock.json")


def pause(now: datetime) -> dict[str, str] | None:
    """A local lower bound for retry, never a promise of upstream availability."""
    try:
        entry = _read()
        if entry and now < _retry(entry):
            return {
                "provider": "baostock",
                "retryAfter": _retry(entry).astimezone(SHANGHAI).isoformat(),
            }
    except (OSError, ValueError, OverflowError):
        return {"provider": "baostock", "error": "ACCESS_STATE_UNAVAILABLE"}
    return None


def _disconnect(client: object) -> None:
    # SDK 0.9 can return before closing the global socket on failed login/logout.
    if client is sys.modules.get("baostock"):
        context = sys.modules.get("baostock.common.context")
        sock = getattr(context, "default_socket", None)
        if sock is not None:
            with suppress(Exception):
                sock.close()


@contextmanager
def session(client: object, *, strict_logout: bool = False) -> Iterator[None]:
    """Own the whole operation, including reading every cursor page and logout."""
    with _exclusive():
        previous = _read()
        if previous and datetime.now(UTC) < _retry(previous):
            raise ValueError("BaoStock access paused")
        connected = False
        try:
            try:
                login = getattr(client, "login", None)
                if not callable(login):
                    raise ValueError("missing login")
                code = str(getattr(login(), "error_code", ""))
            except Exception:
                raise ValueError("BaoStock login unavailable") from None
            if code == RESTRICTION:
                _restricted(datetime.now(UTC), previous)
            if code != "0":
                raise ValueError("BaoStock login failed")
            connected = True
            yield
        finally:
            try:
                if connected:
                    logout = getattr(client, "logout", None)
                    if callable(logout):
                        logout()
            except Exception:
                if strict_logout:
                    raise ValueError("BaoStock logout unavailable") from None
            finally:
                _disconnect(client)
