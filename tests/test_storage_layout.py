from pathlib import Path

import pytest

from ashare_decision_engine.config import ProjectSettings, StorageConfig
from ashare_decision_engine.storage import LakeLayout


def test_relative_defaults_resolve_below_repository_root(tmp_path: Path) -> None:
    layout = LakeLayout.from_settings(ProjectSettings(), repo_root=tmp_path)
    layout.ensure()

    assert layout.root == (tmp_path / "data").resolve()
    assert layout.artifacts_root == (tmp_path / "artifacts").resolve()
    assert layout.state_db == (tmp_path / "data/state/decision_engine.sqlite3").resolve()
    assert all(path.is_dir() for path in layout.managed_directories())


@pytest.mark.parametrize("protected_root", [Path("/"), Path.home()])
def test_data_root_rejects_system_and_home_roots(
    tmp_path: Path,
    protected_root: Path,
) -> None:
    settings = ProjectSettings(storage=StorageConfig(data_root=protected_root))

    with pytest.raises(ValueError, match="must not"):
        LakeLayout.from_settings(settings, repo_root=tmp_path)


def test_managed_directories_reject_repository_root_and_ancestors(tmp_path: Path) -> None:
    repository_root = tmp_path / "repository"
    repository_root.mkdir()

    for storage in (
        StorageConfig(data_root=repository_root),
        StorageConfig(artifacts_root=repository_root),
        StorageConfig(data_root=repository_root.parent),
        StorageConfig(state_db=repository_root),
        StorageConfig(state_db=repository_root / "state.sqlite3"),
    ):
        with pytest.raises(ValueError, match="repository root"):
            LakeLayout.from_settings(
                ProjectSettings(storage=storage),
                repo_root=repository_root,
            )


def test_direct_layout_construction_rejects_filesystem_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="filesystem root"):
        LakeLayout(
            root=Path("/"),
            artifacts_root=tmp_path / "artifacts",
            state_db=tmp_path / "state.sqlite3",
        )


def test_configured_paths_cannot_escape_gitignored_boundaries(tmp_path: Path) -> None:
    repository_root = tmp_path / "repository"
    repository_root.mkdir()

    for storage in (
        StorageConfig(data_root=repository_root.parent / "outside-data"),
        StorageConfig(artifacts_root=repository_root / "data/artifacts"),
        StorageConfig(state_db=repository_root / "artifacts/state.sqlite3"),
    ):
        with pytest.raises(ValueError, match="must stay within"):
            LakeLayout.from_settings(
                ProjectSettings(storage=storage),
                repo_root=repository_root,
            )


def test_ensure_rejects_a_file_where_a_managed_directory_is_required(
    tmp_path: Path,
) -> None:
    layout = LakeLayout.from_settings(ProjectSettings(), repo_root=tmp_path)
    layout.root.mkdir()
    layout.bronze.write_text("not a directory", encoding="utf-8")

    with pytest.raises(ValueError, match="not a directory"):
        layout.ensure()


def test_ensure_rejects_symlinked_managed_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "silver").symlink_to(outside, target_is_directory=True)
    layout = LakeLayout(
        root=data_root,
        artifacts_root=tmp_path / "artifacts",
        state_db=data_root / "state" / "state.sqlite3",
    )

    with pytest.raises(ValueError, match="symbolic link"):
        layout.ensure()


def test_ensure_rejects_symlinked_state_database(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    layout = LakeLayout(
        root=data_root,
        artifacts_root=tmp_path / "artifacts",
        state_db=data_root / "state" / "state.sqlite3",
    )
    layout.state_db.parent.mkdir(parents=True)
    real_database = tmp_path / "outside.sqlite3"
    real_database.touch()
    layout.state_db.symlink_to(real_database)

    with pytest.raises(ValueError, match="symbolic link"):
        layout.ensure()
