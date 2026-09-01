from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Annotated

import typer

from ashare_decision_engine import __version__
from ashare_decision_engine.config import load_settings
from ashare_decision_engine.storage import LakeLayout

app = typer.Typer(
    name="ashare-decision",
    help="Daily A-share data, market, stock and portfolio decision engine.",
    no_args_is_help=True,
)

ConfigOption = Annotated[Path, typer.Option(help="Project YAML path.")]
RootOption = Annotated[Path | None, typer.Option(help="Repository root override.")]


def find_repo_root(start: Path | None = None) -> Path:
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / "pyproject.toml").exists() and (candidate / "src").exists():
            return candidate
    return current


def resolve_config_path(config: Path, *, repo_root: Path) -> Path:
    return config if config.is_absolute() else repo_root / config


@app.command()
def version() -> None:
    """Print package version."""

    typer.echo(__version__)


@app.command("init-local")
def init_local(
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Create gitignored local data, state and artifact directories."""

    repo_root = find_repo_root(root)
    config_path = resolve_config_path(config, repo_root=repo_root)
    settings = load_settings(config_path)
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)
    layout.ensure()
    typer.echo(json.dumps(layout.as_dict(), indent=2, ensure_ascii=False))


@app.command()
def doctor(
    config: ConfigOption = Path("configs/default.yaml"),
    root: RootOption = None,
) -> None:
    """Report bootstrap readiness without contacting any data provider."""

    repo_root = find_repo_root(root)
    config_path = resolve_config_path(config, repo_root=repo_root)
    settings = load_settings(config_path)
    layout = LakeLayout.from_settings(settings, repo_root=repo_root)

    path_status = {
        name: {"path": path, "exists": Path(path).exists()}
        for name, path in layout.as_dict().items()
    }
    report = {
        "package_version": __version__,
        "python": platform.python_version(),
        "repo_root": str(repo_root),
        "config": {
            "path": str(config_path),
            "exists": config_path.exists(),
            "timezone": settings.app.timezone,
            "decision_time": settings.app.decision_time,
        },
        "local_paths": path_status,
        "network_calls": 0,
        "status": "READY_FOR_P0" if config_path.exists() else "CONFIG_DEFAULTS_ONLY",
    }
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    app()
