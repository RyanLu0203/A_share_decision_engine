from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ashare_decision_engine.config import ProjectSettings


@dataclass(frozen=True, slots=True)
class LakeLayout:
    """Filesystem contract for the single-user analytical lakehouse."""

    root: Path
    artifacts_root: Path
    state_db: Path
    _repo_root: Path | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.resolve())
        object.__setattr__(self, "artifacts_root", self.artifacts_root.resolve())
        object.__setattr__(self, "state_db", self.state_db.resolve())
        if self._repo_root is not None:
            object.__setattr__(self, "_repo_root", self._repo_root.resolve())
        self._validate_managed_paths()

    @classmethod
    def from_settings(cls, settings: ProjectSettings, *, repo_root: Path) -> LakeLayout:
        resolved_repo_root = repo_root.resolve()
        layout = cls(
            root=settings.resolve_path(
                settings.storage.data_root,
                root=resolved_repo_root,
            ),
            artifacts_root=settings.resolve_path(
                settings.storage.artifacts_root,
                root=resolved_repo_root,
            ),
            state_db=settings.resolve_path(
                settings.storage.state_db,
                root=resolved_repo_root,
            ),
            _repo_root=resolved_repo_root,
        )
        _require_within("storage.data_root", layout.root, resolved_repo_root / "data")
        _require_within(
            "storage.artifacts_root",
            layout.artifacts_root,
            resolved_repo_root / "artifacts",
        )
        _require_within("storage.state_db", layout.state_db, layout.root)
        if layout.state_db == layout.root:
            raise ValueError("storage.state_db must be a file below storage.data_root")
        return layout

    def _validate_managed_paths(self) -> None:
        for name, directory in (
            ("storage.data_root", self.root),
            ("storage.artifacts_root", self.artifacts_root),
            ("storage.state_db parent", self.state_db.parent),
        ):
            _reject_dangerous_directory(name, directory, repo_root=self._repo_root)

        _reject_dangerous_target(
            "storage.state_db",
            self.state_db,
            repo_root=self._repo_root,
        )

    @property
    def bronze(self) -> Path:
        return self.root / "bronze"

    @property
    def silver(self) -> Path:
        return self.root / "silver"

    @property
    def gold(self) -> Path:
        return self.root / "gold"

    @property
    def snapshots(self) -> Path:
        return self.root / "snapshots"

    @property
    def reports(self) -> Path:
        return self.root / "reports"

    @property
    def staging(self) -> Path:
        return self.root / "staging"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    def managed_directories(self) -> tuple[Path, ...]:
        return (
            self.bronze,
            self.silver,
            self.gold,
            self.snapshots,
            self.reports,
            self.staging,
            self.logs,
            self.artifacts_root,
            self.state_db.parent,
        )

    def ensure(self) -> None:
        """Create only local, gitignored runtime directories."""

        self._validate_managed_paths()
        for directory in self.managed_directories():
            if directory.is_symlink():
                raise ValueError(f"managed directory path must not be a symbolic link: {directory}")
            if directory.exists() and not directory.is_dir():
                raise ValueError(f"managed directory path is not a directory: {directory}")
            directory.mkdir(parents=True, exist_ok=True)
        if self.state_db.is_symlink():
            raise ValueError(f"storage.state_db must not be a symbolic link: {self.state_db}")
        if self.state_db.exists() and not self.state_db.is_file():
            raise ValueError(f"storage.state_db is not a file: {self.state_db}")

    def as_dict(self) -> dict[str, str]:
        return {
            "bronze": str(self.bronze),
            "silver": str(self.silver),
            "gold": str(self.gold),
            "snapshots": str(self.snapshots),
            "reports": str(self.reports),
            "staging": str(self.staging),
            "logs": str(self.logs),
            "artifacts": str(self.artifacts_root),
            "state_db": str(self.state_db),
        }


def _reject_dangerous_directory(
    name: str,
    directory: Path,
    *,
    repo_root: Path | None,
) -> None:
    resolved = directory.resolve()
    filesystem_root = Path(resolved.anchor)
    home = Path.home().resolve()

    if resolved == filesystem_root:
        raise ValueError(f"{name} must not be the filesystem root: {resolved}")
    if resolved == home:
        raise ValueError(f"{name} must not be the user home directory: {resolved}")
    if resolved in home.parents:
        raise ValueError(f"{name} must not contain the user home directory: {resolved}")

    if repo_root is None:
        return

    resolved_repo_root = repo_root.resolve()
    if resolved == resolved_repo_root:
        raise ValueError(f"{name} must not be the repository root: {resolved}")
    if resolved in resolved_repo_root.parents:
        raise ValueError(f"{name} must not contain the repository root: {resolved}")


def _reject_dangerous_target(
    name: str,
    target: Path,
    *,
    repo_root: Path | None,
) -> None:
    resolved = target.resolve()
    filesystem_root = Path(resolved.anchor)
    home = Path.home().resolve()

    forbidden_targets = {filesystem_root, home}
    if repo_root is not None:
        forbidden_targets.add(repo_root.resolve())
    if resolved in forbidden_targets:
        raise ValueError(f"{name} points at a protected root: {resolved}")


def _require_within(name: str, path: Path, boundary: Path) -> None:
    resolved = path.resolve()
    resolved_boundary = boundary.resolve()
    if not resolved.is_relative_to(resolved_boundary):
        raise ValueError(f"{name} must stay within {resolved_boundary}: {resolved}")
