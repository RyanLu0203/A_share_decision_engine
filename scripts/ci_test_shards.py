"""Exhaustive pytest-module sharding with versioned replay-cost weights.

Forecast modules run with ML extras in their own job. All other modules,
including tests whose names mention forecasts, belong to the core family.
Keeping a module in one shard preserves its expensive shared data fixtures;
xdist loadfile keeps that same module on one worker inside the shard.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPLAY_COST_PROFILE = "immutable-closure-module-work.v1"
# Conservative relative work weights; unprofiled modules use their case counts.
# These affect scheduling only, never test selection or coverage requirements.
REPLAY_MODULE_WEIGHTS = {
    "tests/test_daily_operations.py": 2700,
    "tests/test_postgres_state.py": 2550,
    "tests/test_portfolio_policy.py": 1360,
    "tests/test_market_sector_baseline.py": 800,
    "tests/test_market_regime.py": 750,
}


def shard_modules(by_module: dict[str, list[str]], shard_count: int) -> list[list[str]]:
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count
    weights = {module: max(len(nodes), REPLAY_MODULE_WEIGHTS.get(module, 0))
               for module, nodes in by_module.items()}
    for module in sorted(by_module, key=lambda path: (-weights[path], path)):
        bucket = min(range(shard_count), key=lambda index: (loads[index], len(buckets[index]), index))
        buckets[bucket].extend(by_module[module])
        loads[bucket] += weights[module]
    return buckets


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
    by_module: dict[str, list[str]] = {}
    for node in collection.nodeids:
        by_module.setdefault(node.split("::", 1)[0], []).append(node)
    buckets = shard_modules(by_module, args.shards)
    selected = sorted(buckets[args.shard])
    if args.list_only:
        print(json.dumps(selected))
        return 0
    if not selected:
        parser.error("selected shard is empty")
    print(f"{args.family} shard {args.shard + 1}/{args.shards}: {len(selected)} of {len(collection.nodeids)} tests; "
          f"cost profile {REPLAY_COST_PROFILE}", flush=True)
    pytest_args = args.pytest_args[1:] if args.pytest_args[:1] == ["--"] else args.pytest_args
    # Every selected module belongs wholly to this shard. Pass paths to the fresh
    # process so large parametrized IDs cannot exceed the OS argument limits.
    paths = sorted({node.partition("::")[0] for node in selected})
    return subprocess.run(
        [sys.executable, "-m", "pytest", *paths, *pytest_args], cwd=root, check=False
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
