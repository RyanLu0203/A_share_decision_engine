"""Stable exhaustive pytest-node sharding with a fresh test process.

Forecast modules run with ML extras in their own job. All other modules,
including tests whose names mention forecasts, belong to the core family.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest


class Collection:
    def __init__(self) -> None:
        self.nodeids: list[str] = []

    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        self.nodeids = sorted(item.nodeid for item in items)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--family", choices=("core", "forecast", "all"), default="core")
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--list-only", action="store_true")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 0 <= args.shard < args.shards:
        parser.error("require 0 <= shard < shards")
    root = Path(__file__).resolve().parents[1]
    modules = sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("*.py")
        if (p.name.startswith("test_") or p.name.endswith("_test.py"))
        and (args.family == "all" or (p.name.startswith("test_forecast_") == (args.family == "forecast"))))
    collection = Collection()
    diagnostic = io.StringIO()
    with contextlib.chdir(root), contextlib.redirect_stdout(diagnostic), contextlib.redirect_stderr(diagnostic):
        code = pytest.main([*modules, "--collect-only", "-q", "-p", "no:cacheprovider"], plugins=[collection])
    if code != 0:
        sys.stderr.write(diagnostic.getvalue())
        return int(code)
    if len(collection.nodeids) != len(set(collection.nodeids)):
        raise ValueError("pytest collection produced duplicate node identities")
    selected = [node for node in collection.nodeids
        if int.from_bytes(hashlib.sha256(node.encode()).digest()[:8], "big") % args.shards == args.shard]
    if args.list_only:
        print(json.dumps(selected))
        return 0
    if not selected:
        parser.error("selected shard is empty")
    print(f"{args.family} shard {args.shard + 1}/{args.shards}: {len(selected)} of {len(collection.nodeids)} tests", flush=True)
    pytest_args = args.pytest_args[1:] if args.pytest_args[:1] == ["--"] else args.pytest_args
    # Collection imports must not leak module state into the execution process.
    return subprocess.run([sys.executable, "-m", "pytest", *selected, *pytest_args], cwd=root, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
