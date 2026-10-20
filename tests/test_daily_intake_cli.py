from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_base_cli_remains_usable_without_optional_analytics_packages():
    result = subprocess.run([sys.executable, "-c", """
import importlib.abc
import sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.split('.')[0] in {'pyarrow', 'duckdb', 'numpy', 'sklearn', 'lightgbm'}:
            raise ImportError('optional analytics unavailable')
sys.meta_path.insert(0, Block())
from typer.testing import CliRunner
from ashare_decision_engine.cli import app
for args in (['version'], ['--help'], ['intake', '--help']):
    response = CliRunner().invoke(app, args)
    assert response.exit_code == 0, response.exception
"""], capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]/"src")})
    assert result.returncode == 0, result.stderr
