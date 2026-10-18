from __future__ import annotations

from collections.abc import Callable

import pytest
from pydantic import ValidationError

from ashare_decision_engine.config import OperationsRetryConfig
from ashare_decision_engine.data.providers.common import (
    ProviderError,
    ProviderErrorCategory,
)
from ashare_decision_engine.orchestration.contracts import FailureCategory
from ashare_decision_engine.orchestration.retry import (
    StageOperationError,
    map_provider_error_category,
    run_with_bounded_retry,
)


@pytest.mark.parametrize(
    ("provider_category", "expected"),
    [
        (
            ProviderErrorCategory.CLIENT_UNAVAILABLE,
            FailureCategory.UPSTREAM_TRANSIENT,
        ),
        (
            ProviderErrorCategory.UPSTREAM_FAILURE,
            FailureCategory.UPSTREAM_TRANSIENT,
        ),
        (ProviderErrorCategory.INVALID_REQUEST, FailureCategory.INVALID_REQUEST),
        (
            ProviderErrorCategory.UNSUPPORTED_DATASET,
            FailureCategory.INVALID_REQUEST,
        ),
        (ProviderErrorCategory.SOURCE_SHAPE, FailureCategory.INTEGRITY),
    ],
)
def test_provider_error_category_mapping_is_exhaustive(
    provider_category: ProviderErrorCategory,
    expected: FailureCategory,
) -> None:
    assert map_provider_error_category(provider_category) is expected


def test_provider_error_category_mapping_rejects_non_enum_value() -> None:
    with pytest.raises(TypeError, match="exact ProviderErrorCategory"):
        map_provider_error_category("client_unavailable")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "category",
    [
        ProviderErrorCategory.CLIENT_UNAVAILABLE,
        ProviderErrorCategory.UPSTREAM_FAILURE,
    ],
)
def test_retry_maps_transient_provider_errors_and_then_succeeds(
    category: ProviderErrorCategory,
) -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def operation(attempt: int) -> str:
        calls.append(attempt)
        if attempt < 3:
            raise ProviderError(
                provider="test_provider",
                category=category,
                message="temporary provider failure",
            )
        return "ok"

    result = run_with_bounded_retry(
        operation,
        policy=OperationsRetryConfig(),
        sleeper=sleeps.append,
    )

    assert result.value == "ok"
    assert result.attempts == 3
    assert calls == [1, 2, 3]
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize(
    ("provider_category", "expected"),
    [
        (ProviderErrorCategory.INVALID_REQUEST, FailureCategory.INVALID_REQUEST),
        (
            ProviderErrorCategory.UNSUPPORTED_DATASET,
            FailureCategory.INVALID_REQUEST,
        ),
        (ProviderErrorCategory.SOURCE_SHAPE, FailureCategory.INTEGRITY),
    ],
)
def test_nonretryable_provider_errors_are_mapped_once_with_original_cause(
    provider_category: ProviderErrorCategory,
    expected: FailureCategory,
) -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def operation(attempt: int) -> None:
        calls.append(attempt)
        raise ProviderError(
            provider="test_provider",
            category=provider_category,
            message="safe provider failure",
        )

    with pytest.raises(StageOperationError) as captured:
        run_with_bounded_retry(
            operation,
            policy=OperationsRetryConfig(),
            sleeper=sleeps.append,
        )

    assert captured.value.category is expected
    assert captured.value.safe_message == "safe provider failure"
    assert isinstance(captured.value.__cause__, ProviderError)
    assert captured.value.__cause__.category is provider_category
    assert calls == [1]
    assert sleeps == []


@pytest.mark.parametrize(
    "category",
    [FailureCategory.NONE, "UPSTREAM_TRANSIENT", None],
)
def test_stage_operation_error_requires_exact_non_none_category(
    category: object,
) -> None:
    error_type = ValueError if category is FailureCategory.NONE else TypeError
    with pytest.raises(error_type):
        StageOperationError(category, "safe")  # type: ignore[arg-type]


@pytest.mark.parametrize("message", ["", " ", " padded", "padded ", "\nunsafe"])
def test_stage_operation_error_requires_canonical_nonblank_message(
    message: str,
) -> None:
    with pytest.raises(ValueError, match="canonical nonblank safe text"):
        StageOperationError(FailureCategory.INTEGRITY, message)


def test_stage_operation_error_requires_exact_string_message() -> None:
    with pytest.raises(TypeError, match="exact string"):
        StageOperationError(FailureCategory.INTEGRITY, 7)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "update",
    [
        {"maximum_attempts": 0},
        {"initial_backoff_seconds": -1.0},
        {"maximum_backoff_seconds": -1.0},
        {"backoff_multiplier": 0.5},
        {"initial_backoff_seconds": 5.0, "maximum_backoff_seconds": 4.0},
    ],
)
def test_forged_retry_policy_is_revalidated_before_any_side_effect(
    update: dict[str, int | float],
) -> None:
    policy = OperationsRetryConfig().model_copy(update=update)
    calls: list[int] = []
    sleeps: list[float] = []

    with pytest.raises(ValidationError):
        run_with_bounded_retry(
            lambda attempt: calls.append(attempt),
            policy=policy,
            sleeper=sleeps.append,
        )

    assert calls == []
    assert sleeps == []


def test_transient_backoff_is_deterministic_bounded_and_capped() -> None:
    calls: list[int] = []
    sleeps: list[float] = []
    policy = OperationsRetryConfig(
        maximum_attempts=5,
        initial_backoff_seconds=2.0,
        maximum_backoff_seconds=5.0,
        backoff_multiplier=3.0,
    )

    def operation(attempt: int) -> None:
        calls.append(attempt)
        raise StageOperationError(
            FailureCategory.UPSTREAM_TRANSIENT,
            "temporary stage failure",
        )

    with pytest.raises(StageOperationError) as captured:
        run_with_bounded_retry(operation, policy=policy, sleeper=sleeps.append)

    assert captured.value.category is FailureCategory.UPSTREAM_TRANSIENT
    assert calls == [1, 2, 3, 4, 5]
    assert sleeps == [2.0, 5.0, 5.0, 5.0]


def test_nonretryable_stage_error_is_not_retried() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def operation(attempt: int) -> None:
        calls.append(attempt)
        raise StageOperationError(FailureCategory.INTEGRITY, "integrity failure")

    with pytest.raises(StageOperationError, match="integrity failure"):
        run_with_bounded_retry(
            operation,
            policy=OperationsRetryConfig(),
            sleeper=sleeps.append,
        )

    assert calls == [1]
    assert sleeps == []


def test_unknown_exception_is_not_wrapped_or_retried() -> None:
    calls: list[int] = []
    sleeps: list[float] = []
    original = LookupError("unknown operation failure")

    def operation(attempt: int) -> None:
        calls.append(attempt)
        raise original

    with pytest.raises(LookupError) as captured:
        run_with_bounded_retry(
            operation,
            policy=OperationsRetryConfig(),
            sleeper=sleeps.append,
        )

    assert captured.value is original
    assert calls == [1]
    assert sleeps == []


@pytest.mark.parametrize(
    ("operation", "sleeper", "message"),
    [
        (None, lambda _: None, "operation must be callable"),
        (lambda _: None, None, "sleeper must be callable"),
    ],
)
def test_retry_requires_callable_dependencies(
    operation: Callable[[int], None] | None,
    sleeper: Callable[[float], None] | None,
    message: str,
) -> None:
    with pytest.raises(TypeError, match=message):
        run_with_bounded_retry(  # type: ignore[arg-type]
            operation,
            policy=OperationsRetryConfig(),
            sleeper=sleeper,
        )


def test_retry_requires_exact_policy_type() -> None:
    with pytest.raises(TypeError, match="exact OperationsRetryConfig"):
        run_with_bounded_retry(
            lambda _: None,
            policy=object(),  # type: ignore[arg-type]
            sleeper=lambda _: None,
        )
