"""One synchronous public-data replay. Drop all derived projections at the outer boundary.

Only pure computations with content-addressed inputs belong here. Caller-visible JSON is
always detached. Outstanding quotes, journals, user sessions, model results and database
connections must never enter this store. Contexts are separate for concurrent requests.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Hashable
from contextvars import ContextVar
from functools import wraps
from threading import Lock
from typing import Any

type Key = tuple[Hashable, ...]
MAX_BYTES = 128 * 1024 * 1024


class _Run:
    def __init__(self) -> None:
        self.entries: OrderedDict[Key, bytes] = OrderedDict()
        self.size = 0
        self.lock = Lock()

    def store(self, key: Key, value: bytes) -> None:
        if len(value) > MAX_BYTES:
            return
        # A nested computation may itself have filled this key.
        prior = self.entries.pop(key, None)
        if prior is not None:
            self.size -= len(prior)
        while self.entries and (self.size + len(value) > MAX_BYTES or len(self.entries) >= 1024):
            self.size -= len(self.entries.popitem(last=False)[1])
        self.size += len(value)
        self.entries[key] = value


_active: ContextVar[_Run | None] = ContextVar("public_diagnosis_run", default=None)


def within_run[**P, T](func: Callable[P, T]) -> Callable[P, T]:
    """Nested stages share work. End the lifetime even if validation raises."""

    @wraps(func)
    def invoke(*args: P.args, **kwargs: P.kwargs) -> T:
        if _active.get() is not None:
            return func(*args, **kwargs)
        token = _active.set(_Run())
        try:
            return func(*args, **kwargs)
        finally:
            _active.reset(token)

    return invoke


def already_projected(key: Key) -> bool:
    """For checks that only require a previously validated input, never its values."""
    run = _active.get()
    if run is None:
        return False
    with run.lock:
        return key in run.entries


def projection[T: (dict[str, Any], list[Any])](key: Key, build: Callable[[], T]) -> T:
    """Preserve insertion order. A consumer can add detail without altering the next reader."""
    run = _active.get()
    if run is None:
        return build()
    with run.lock:
        raw = run.entries.get(key)
        if raw is not None:
            run.entries.move_to_end(key)
    if raw is not None:
        result: T = json.loads(raw)
        return result
    value = build()
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    with run.lock:
        run.store(key, raw)
    return value
