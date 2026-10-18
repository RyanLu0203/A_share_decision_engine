"""Small dependency-injected bounded retry primitive for P9 stage adapters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ashare_decision_engine.config import OperationsRetryConfig
from ashare_decision_engine.data.providers.common import (
    ProviderError,
    ProviderErrorCategory,
)
from ashare_decision_engine.orchestration.contracts import FailureCategory

_RETRYABLE_CATEGORIES = frozenset(
    {
        FailureCategory.UPSTREAM_TRANSIENT,
    }
)

_PROVIDER_FAILURE_CATEGORIES: dict[ProviderErrorCategory, FailureCategory] = {
    ProviderErrorCategory.CLIENT_UNAVAILABLE: FailureCategory.UPSTREAM_TRANSIENT,
    ProviderErrorCategory.UPSTREAM_FAILURE: FailureCategory.UPSTREAM_TRANSIENT,
    ProviderErrorCategory.INVALID_REQUEST: FailureCategory.INVALID_REQUEST,
    ProviderErrorCategory.UNSUPPORTED_DATASET: FailureCategory.INVALID_REQUEST,
    ProviderErrorCategory.SOURCE_SHAPE: FailureCategory.INTEGRITY,
}


class StageOperationError(RuntimeError):
    """Categorized stage failure that may or may not be safe to retry."""

    def __init__(self, category: FailureCategory, message: str) -> None:
        if type(category) is not FailureCategory:
            raise TypeError("category must be an exact FailureCategory")
        if category is FailureCategory.NONE:
            raise ValueError("stage operation error requires a failure category")
        if type(message) is not str:
            raise TypeError("message must be an exact string")
        if not message or message != message.strip():
            raise ValueError("message must be canonical nonblank safe text")
        super().__init__(message)
        self.category = category
        self.safe_message = message


@dataclass(frozen=True, slots=True)
class RetryResult[T]:
    value: T
    attempts: int


def map_provider_error_category(
    category: ProviderErrorCategory,
) -> FailureCategory:
    """Map every stable provider failure category onto the P9 failure taxonomy."""

    if type(category) is not ProviderErrorCategory:
        raise TypeError("category must be an exact ProviderErrorCategory")
    try:
        return _PROVIDER_FAILURE_CATEGORIES[category]
    except KeyError as exc:  # pragma: no cover - exhaustive enum guard
        raise ValueError(f"unsupported provider error category: {category!r}") from exc


def _stage_error_from_provider(error: ProviderError) -> StageOperationError:
    if not isinstance(error, ProviderError):
        raise TypeError("error must be a ProviderError")
    return StageOperationError(
        map_provider_error_category(error.category),
        error.safe_message,
    )


def _revalidate_policy(policy: OperationsRetryConfig) -> OperationsRetryConfig:
    if type(policy) is not OperationsRetryConfig:
        raise TypeError("policy must be an exact OperationsRetryConfig")
    # ``model_copy(update=...)`` intentionally skips Pydantic validation.  Rebuild
    # from plain data so even a forged frozen instance cannot bypass the runner's
    # bounded-attempt and positive-delay invariants.
    return OperationsRetryConfig.model_validate(
        policy.model_dump(mode="python", round_trip=True),
        strict=True,
    )


def run_with_bounded_retry[T](
    operation: Callable[[int], T],
    *,
    policy: OperationsRetryConfig,
    sleeper: Callable[[float], None],
) -> RetryResult[T]:
    """Retry only explicitly transient failures with deterministic backoff."""

    if not callable(operation):
        raise TypeError("operation must be callable")
    if not callable(sleeper):
        raise TypeError("sleeper must be callable")
    validated_policy = _revalidate_policy(policy)

    delay = validated_policy.initial_backoff_seconds
    for attempt in range(1, validated_policy.maximum_attempts + 1):
        try:
            try:
                value = operation(attempt)
            except ProviderError as error:
                raise _stage_error_from_provider(error) from error
            return RetryResult(value=value, attempts=attempt)
        except StageOperationError as error:
            if (
                error.category not in _RETRYABLE_CATEGORIES
                or attempt >= validated_policy.maximum_attempts
            ):
                raise
            sleeper(delay)
            delay = min(
                validated_policy.maximum_backoff_seconds,
                delay * validated_policy.backoff_multiplier,
            )
    raise AssertionError("bounded retry loop exhausted without returning or raising")


__all__ = [
    "RetryResult",
    "StageOperationError",
    "map_provider_error_category",
    "run_with_bounded_retry",
]
