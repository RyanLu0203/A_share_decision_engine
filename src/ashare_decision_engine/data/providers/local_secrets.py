"""Read named credentials at explicit call time; never log their values."""

import io
import os
from pathlib import Path

from dotenv import dotenv_values

from ashare_decision_engine.storage._decision_snapshot_io import read_regular_file_without_symlinks


def local_secret(repo_root: Path, name: str) -> str | None:
    if name not in {"DEEPSEEK_API_KEY", "TUSHARE_TOKEN"}:
        raise ValueError("unsupported credential name")
    if value := os.environ.get(name):
        return value
    path = repo_root / ".env.local"
    if not path.exists() and not path.is_symlink():
        return None
    if path.stat().st_mode & 0o077:
        raise ValueError("private credential file must be owner-only")
    _, payload = read_regular_file_without_symlinks(path)
    if len(payload) > 16_384:
        raise ValueError("credential file exceeds limit")
    return dotenv_values(stream=io.StringIO(payload.decode()), interpolate=False).get(name) or None
