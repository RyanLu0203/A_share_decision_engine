"""Dependency-light canonical P9 stage names and execution order."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

type OperationStageName = Literal[
    "eod-ingest",
    "normalize-and-validate",
    "build-features",
    "train-or-score",
    "premarket-context-and-ledger",
    "portfolio-and-policy",
    "publish-report",
    "decision-review",
]


class DailyStage(StrEnum):
    EOD_INGEST = "eod-ingest"
    NORMALIZE_AND_VALIDATE = "normalize-and-validate"
    BUILD_FEATURES = "build-features"
    TRAIN_OR_SCORE = "train-or-score"
    PREMARKET_CONTEXT_AND_LEDGER = "premarket-context-and-ledger"
    PORTFOLIO_AND_POLICY = "portfolio-and-policy"
    PUBLISH_REPORT = "publish-report"
    DECISION_REVIEW = "decision-review"


OPERATION_STAGE_ORDER: tuple[OperationStageName, ...] = tuple(
    stage.value for stage in DailyStage
)

__all__ = ["OPERATION_STAGE_ORDER", "DailyStage", "OperationStageName"]
