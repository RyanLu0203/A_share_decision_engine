"""Exercise historical Silver reads against actual immutable synthetic Parquet files."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from ashare_decision_engine.interfaces import daily_intake_cli
from ashare_decision_engine.interfaces.financial_history_cli import register
from ashare_decision_engine.storage.corporate_actions import publish_corporate_action_history
from ashare_decision_engine.storage.fundamentals import publish_fundamental_fact_history
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import PublishedSilverDataset
from test_event_storage import _cash_action
from test_event_storage import _context as action_context
from test_fundamental_storage import _context as fact_context
from test_fundamental_storage import _layout, _revision

_APP = typer.Typer()
register(_APP)
_ORIGINAL = datetime(2024, 3, 29, 8, tzinfo=UTC)
_CORRECTION = datetime(2024, 5, 7, 8, tzinfo=UTC)
_SYMBOL = "600000.SH"


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LakeLayout:
    lake = _layout(tmp_path)
    monkeypatch.setattr(daily_intake_cli, "_context", lambda root: (tmp_path, lake))
    return lake


@pytest.fixture
def history(layout: LakeLayout) -> PublishedSilverDataset:
    # Revenue disappears from the second filing. A query may never carry it forward.
    records = (
        *_revision(0, published_at=_ORIGINAL - timedelta(hours=1), available_at=_ORIGINAL),
        *_revision(
            1,
            published_at=_CORRECTION - timedelta(hours=1),
            available_at=_CORRECTION,
            metrics=("net_profit",),
        ),
    )
    return publish_fundamental_fact_history(layout=layout, records=records, context=fact_context())


def _command(
    layout: LakeLayout,
    published: PublishedSilverDataset,
    cutoff: str,
    *,
    action: bool = False,
    symbol: str = _SYMBOL,
) -> list[str]:
    command = [
        "actions" if action else "statement",
        published.manifest_path.relative_to(layout.silver).as_posix(),
        published.manifest_sha256,
        symbol,
        "--as-of",
        cutoff,
    ]
    if not action:
        command.extend(
            [
                "--statement-type",
                "income_statement",
                "--scope",
                "consolidated",
                "--filing-type",
                "fy",
                "--period-basis",
                "year_to_date",
                "--period-start",
                "2023-01-01",
                "--period-end",
                "2023-12-31",
            ]
        )
    return command


def test_statement_revision_visibility(layout: LakeLayout, history: PublishedSilverDataset) -> None:
    before = _command(layout, history, "2024-05-07T15:59:59.999999+08:00")
    after = _command(layout, history, "2024-05-07T16:00:00+08:00")
    runner = CliRunner()
    first = runner.invoke(_APP, before)
    assert first.exit_code == 0, first.output
    data = json.loads(first.stdout)
    assert {r["metric"] for r in data["records"]} == {"revenue", "net_profit"}
    assert {r["revision_sequence"] for r in data["records"]} == {0}
    assert "source_document_reference" not in first.stdout
    assert data["dataset_version"] == history.manifest.dataset_version
    assert data["manifest_sha256"] == history.manifest_sha256
    assert data["manifest"] == before[1]
    assert not data["policy_use_authorized"] and not data["execution_authorized"]
    second = runner.invoke(_APP, after)
    assert second.exit_code == 0
    revised = json.loads(second.stdout)
    assert revised["as_of"] == _CORRECTION.isoformat()
    (record,) = revised["records"]
    assert record["revision_sequence"] == 1 and record["revision_id"] == "revision-1"
    assert record["metric"] == "net_profit"
    assert record["pit"]["provider"] == "licensed_fundamentals"
    assert isinstance(record["value"], str) and Decimal(record["value"]) == 101
    assert not layout.state_db.exists()


def test_metric_filter_uses_one_revision(
    layout: LakeLayout, history: PublishedSilverDataset
) -> None:
    runner = CliRunner()
    before = _command(layout, history, _ORIGINAL.isoformat())
    after = _command(layout, history, _CORRECTION.isoformat())
    first = runner.invoke(_APP, [*before, "--metric", "revenue"])
    (row,) = json.loads(first.stdout)["records"]
    assert row["metric"] == "revenue"
    missing = runner.invoke(_APP, [*after, "--metric", "revenue", "--metric", "net_profit"])
    assert missing.exit_code == 1 and "EXPECTED_METRIC_MISSING" in missing.output
    assert not missing.stdout
    repeated = runner.invoke(_APP, [*before, "--metric", "revenue", "--metric", "revenue"])
    assert repeated.exit_code == 1


@pytest.mark.parametrize(
    "stamp", ["2024-03-29T07:59:59Z", "2024-05-07T08:00:00", "2099-01-01T00:00:00Z", "invalid"]
)
def test_missing_unavailable_or_bad_clock(
    layout: LakeLayout, history: PublishedSilverDataset, stamp: str
) -> None:
    result = CliRunner().invoke(_APP, _command(layout, history, stamp))
    assert result.exit_code == 1 and not result.stdout
    if stamp.startswith("2024-03-29"):
        assert "NO_AVAILABLE_STATEMENT_REVISION" in result.output


@pytest.mark.parametrize(
    "option,value",
    [
        ("--period-end", "2023-09-30"),
        ("--period-basis", "instant"),
        ("--scope", "parent_company"),
        ("--filing-type", "q1"),
        ("--statement-type", "balance_sheet"),
    ],
)
def test_exact_statement_identity(
    layout: LakeLayout, history: PublishedSilverDataset, option: str, value: str
) -> None:
    args = _command(layout, history, _CORRECTION.isoformat())
    args[args.index(option) + 1] = value
    result = CliRunner().invoke(_APP, args)
    assert result.exit_code == 1 and not result.stdout


def test_actions_switch_at_available_time_and_filter_symbol(layout: LakeLayout) -> None:
    original, correction = _cash_action(), _cash_action(revision_sequence=1)
    published = publish_corporate_action_history(
        layout=layout, records=(original, correction), context=action_context()
    )
    cutoff = correction.pit.available_at
    assert cutoff is not None
    for instant, sequence in [(cutoff - timedelta(microseconds=1), 0), (cutoff, 1)]:
        result = CliRunner().invoke(
            _APP, _command(layout, published, instant.isoformat(), action=True)
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        (record,) = data["records"]
        assert record["revision_sequence"] == sequence
        assert record["terms"][0]["currency"] == "CNY" and "source_document_reference" not in record
        assert data["dataset"] == "corporate_action" and not data["policy_use_authorized"]
    no_match = CliRunner().invoke(
        _APP, _command(layout, published, cutoff.isoformat(), action=True, symbol="000001.SZ")
    )
    assert json.loads(no_match.stdout)["status"] == "NO_VISIBLE_ROWS"
    assert not json.loads(no_match.stdout)["records"]
    bad = CliRunner().invoke(
        _APP, _command(layout, published, cutoff.isoformat(), action=True, symbol="*")
    )
    assert bad.exit_code == 1 and not bad.stdout


@pytest.mark.parametrize(
    "case",
    [
        "wrong_hash",
        "wrong_dataset",
        "absolute",
        "windows",
        "traversal",
        "symlink",
        "parent_symlink",
        "parquet_symlink",
        "tamper",
    ],
)
def test_unsafe_or_corrupt_silver_is_never_read(
    layout: LakeLayout, history: PublishedSilverDataset, case: str
) -> None:
    args = _command(layout, history, _CORRECTION.isoformat())
    if case == "wrong_hash":
        args[2] = "0" * 64
    elif case == "wrong_dataset":
        args = _command(layout, history, _CORRECTION.isoformat(), action=True)
    elif case == "absolute":
        args[1] = str(history.manifest_path)
    elif case == "windows":
        args[1] = args[1].replace("/", chr(92))
    elif case == "traversal":
        args[1] = "../silver/" + args[1]
    elif case == "tamper":
        history.parquet_path.write_bytes(b"damaged")
    else:
        target = {
            "symlink": history.manifest_path,
            "parent_symlink": history.version_directory,
            "parquet_symlink": history.parquet_path,
        }[case]
        hidden = target.with_name("renamed")
        target.rename(hidden)
        target.symlink_to(hidden)
    result = CliRunner().invoke(_APP, args)
    assert result.exit_code == 1 and not result.stdout
    assert "Traceback" not in result.output


def test_command_registration_requires_no_optional_provider_or_storage_extra() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
for package in ("duckdb","pyarrow","psycopg","akshare","baostock","tushare"):
    sys.modules[package] = None
import typer
from typer.testing import CliRunner
from ashare_decision_engine.interfaces.financial_history_cli import register
app=typer.Typer()
register(app)
assert CliRunner().invoke(app, ["actions","--help"]).exit_code==0
assert CliRunner().invoke(app, ["statement","--help"]).exit_code==0
""",
        ],
        cwd=Path(__file__).resolve().parents[1] / "src",
        check=True,
    )
