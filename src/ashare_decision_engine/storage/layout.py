from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ashare_decision_engine.config import ProjectSettings


@dataclass(frozen=True, slots=True)
class LakeLayout:
    """Filesystem contract for the single-user analytical lakehouse."""

    root: Path
    artifacts_root: Path
    state_db: Path

    @classmethod
    def from_settings(cls, settings: ProjectSettings, *, repo_root: Path) -> LakeLayout:
        return cls(
            root=settings.resolve_path(settings.storage.data_root, root=repo_root),
            artifacts_root=settings.resolve_path(
                settings.storage.artifacts_root,
                root=repo_root,
            ),
            state_db=settings.resolve_path(settings.storage.state_db, root=repo_root),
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

        for directory in self.managed_directories():
            directory.mkdir(parents=True, exist_ok=True)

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
