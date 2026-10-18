"""Private exception definitions shared by decision-snapshot storage modules."""

from __future__ import annotations


class DecisionSnapshotStorageError(ValueError):
    """Base error for historical decision-input storage and replay."""


class DecisionSnapshotIntegrityError(DecisionSnapshotStorageError):
    """Raised when snapshot bytes or a replayed input cannot be trusted."""


class DecisionSnapshotWriteConflictError(DecisionSnapshotIntegrityError):
    """Raised when an immutable snapshot target already has other bytes."""


__all__ = [
    "DecisionSnapshotIntegrityError",
    "DecisionSnapshotStorageError",
    "DecisionSnapshotWriteConflictError",
]
