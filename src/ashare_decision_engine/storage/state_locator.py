"""Fail-closed local PostgreSQL locator at the stable configured registry path.

The path remains stable so historical settings hashes don't change. It contains
a small JSON locator after cutover, NOT a SQLite database. Offline legacy files
remain readable only when their actual SQLite header is present.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

FORMAT = 'ashare.postgresql-state.v1'
SQLITE_HEADER = b'SQLite format 3\x00'


def is_postgres_locator(path: Path, *, allow_empty_legacy: bool = False) -> bool:
    if path.is_symlink():
        raise ValueError('state path must not be a symlink')
    if not path.exists():
        return False
    with path.open('rb') as stream:
        header = stream.read(16)
    # A new SQLite handle can leave a zero-byte file until initialization writes
    # its header. Only the explicit offline legacy factory may accept this
    # state; normal runtime, diagnostics and migration must still fail closed.
    return header != SQLITE_HEADER and not (allow_empty_legacy and header == b'')


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('duplicate locator field')
    return result


def read_locator(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('PostgreSQL state locator must be an owner-only regular file')
    if info.st_size > 16_384:
        raise ValueError('PostgreSQL state locator exceeds size limit')
    try:
        payload = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        # Keep the diagnostic stable for owner-only files. The parser's exception
        # can contain bytes or field names from a private local registry.
        raise ValueError('malformed PostgreSQL state locator') from None
    if (not isinstance(payload, dict)
        or set(payload) != {'format', 'root', 'schema', 'locator', 'backup'}
        or payload['format'] != FORMAT
        or payload['locator'] != str(path.absolute())
        or not all(isinstance(payload[k], str) for k in ('root', 'schema', 'backup'))
        or not Path(payload['root']).is_absolute()):
        raise ValueError('invalid or relocated PostgreSQL state locator')
    return payload


def write_locator(path: Path, *, root: Path, schema: str, backup: str = '') -> None:
    if path.is_symlink():
        raise ValueError('state path must not be a symlink')
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(format=FORMAT, root=str(root.resolve()), schema=schema,
                   locator=str(path.absolute()), backup=backup)
    descriptor, temporary = tempfile.mkstemp(prefix='.postgres-state-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
