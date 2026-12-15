"""Fixed rejection codes for local diagnostics. Never persist rejected model text."""

from __future__ import annotations

from enum import StrEnum


class Issue(StrEnum):
    JSON = "JSON"
    FIELDS = "FIELDS"
    HEADLINES = "HEADLINES"
    TITLE_ID = "TITLE_ID"
    EVENT_ID = "EVENT_ID"
    LABEL = "LABEL"
    QUOTE = "QUOTE"
    SOURCE = "SOURCE"
    GROUPS = "GROUPS"
    EVENT = "EVENT"
    OPTIONS = "OPTIONS"
    CHANNELS = "CHANNELS"
    METRICS = "METRICS"


class RejectedEvidence(ValueError):
    """The optional title number is from a checked position in the public batch."""

    def __init__(self, issue: Issue, title: int | None = None):
        super().__init__(issue.value)
        self.issue = issue
        self.title = title
