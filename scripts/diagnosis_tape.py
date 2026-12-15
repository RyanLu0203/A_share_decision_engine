"""Collect public display evidence. Also used by automatic monthly rollover."""

import argparse
import subprocess
from pathlib import Path

from ashare_decision_engine.orchestration.diagnosis_tape import capture, collect

__all__ = ["capture", "collect", "subprocess"]

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, help="SHA-256 of the archived month receipt")
    parser.add_argument("--allow-network", action="store_true", required=True)
    args = parser.parse_args()
    print(
        "Receipt for offline reconciliation",
        capture(Path("data/reports").resolve(), args.market, emit=print),
    )
