from pathlib import Path

import ashare_decision_engine
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.storage import LakeLayout

ROOT = Path(__file__).resolve().parents[1]


def test_package_version_is_declared() -> None:
    assert ashare_decision_engine.__version__ == "0.1.0"


def test_default_configuration_loads() -> None:
    settings = load_settings(ROOT / "configs/default.yaml")
    assert settings.app.timezone == "Asia/Shanghai"
    assert settings.app.decision_time == "08:30"


def test_local_lake_layout_is_created_under_requested_root(tmp_path: Path) -> None:
    settings = load_settings(ROOT / "configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=tmp_path)
    layout.ensure()

    assert layout.bronze.is_dir()
    assert layout.silver.is_dir()
    assert layout.gold.is_dir()
    assert layout.snapshots.is_dir()
    assert layout.reports.is_dir()
    assert layout.state_db.parent.is_dir()
