"""Owner-only local CSMAR token; no account or password persistence."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def session_path(root: Path) -> Path:
    folder = root / ".local" / "csmar"
    for parent in (root / ".local", folder):
        if parent.is_symlink():
            raise ValueError("session directory must not be a symlink")
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.stat()
        forbidden = 0o077 if parent == folder else 0o022
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & forbidden:
            raise ValueError("session directory must be owner-only (chmod 700)")
    return folder / "token"


def save_token(root: Path, token: str) -> None:
    if (
        not token
        or len(token) > 8192
        or not token.isascii()
        or any(c.isspace() or ord(c) < 33 for c in token)
    ):
        raise ValueError("invalid token format")
    target = session_path(root)
    if target.is_symlink():
        raise ValueError("session token must not be a symlink")
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".token-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(token.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load_token(root: Path) -> str:
    path = session_path(root)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("session token must be a private regular file")
        token = stream.read(8193).decode("ascii")
    if not token or len(token) > 8192 or any(c.isspace() or ord(c) < 33 for c in token):
        raise ValueError("invalid token format")
    return token
