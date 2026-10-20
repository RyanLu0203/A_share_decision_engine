from pathlib import Path
from runpy import run_path

import pytest


@pytest.fixture(scope="module")
def allocate():
    path = Path(__file__).resolve().parents[1] / "scripts/ci_test_shards.py"
    return run_path(str(path))["shard_modules"]


def test_shards_preserve_every_case_and_module_fixture(allocate):
    modules = {f"tests/test_example_{i}.py": [f"tests/test_example_{i}.py::test_case[{j}]"
               for j in range(i + 1)] for i in range(12)}
    shards = allocate(modules, 4)
    expected = {node for nodes in modules.values() for node in nodes}
    actual = [node for shard in shards for node in shard]
    assert set(actual) == expected and len(actual) == len(expected)
    assert all(sum(bool(set(nodes) & set(shard)) for shard in shards) == 1
               for nodes in modules.values())


def test_slow_replays_do_not_share_one_count_balanced_shard(allocate):
    paths = ["tests/test_daily_operations.py", "tests/test_postgres_state.py",
             "tests/test_portfolio_policy.py", "tests/test_market_sector_baseline.py",
             "tests/test_market_regime.py"]
    modules = {path: [f"{path}::test_replay"] for path in paths}
    modules["tests/test_fast.py"] = [f"tests/test_fast.py::test_case[{i}]" for i in range(500)]
    shards = allocate(modules, 4)
    assignments = {path: next(i for i, shard in enumerate(shards) if modules[path][0] in shard)
                   for path in paths}
    assert len({assignments[path] for path in paths[:3]}) == 3
    assert len(set(assignments.values())) == 4
    assert max(sum(assignments[path] == i for path in paths) for i in range(4)) == 2


def test_shard_assignment_is_independent_of_collection_order(allocate):
    modules = {f"tests/test_example_{i}.py": [f"tests/test_example_{i}.py::test_case[{j}]"
               for j in range(i + 1)] for i in range(9)}
    modules["tests/test_postgres_state.py"] = ["tests/test_postgres_state.py::test_replay"]
    reordered = {path: list(reversed(nodes)) for path, nodes in reversed(list(modules.items()))}
    assert [sorted(shard) for shard in allocate(modules, 4)] == [
        sorted(shard) for shard in allocate(reordered, 4)]


@pytest.mark.parametrize("count", [0, -1])
def test_nonpositive_shard_count_is_rejected(allocate, count):
    with pytest.raises(ValueError, match="positive"):
        allocate({"tests/test_example.py": ["tests/test_example.py::test_case"]}, count)
