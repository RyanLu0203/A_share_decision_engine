from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.fundamentals import StatementType
from ashare_decision_engine.data.providers.common import (
    ProviderError,
    ProviderErrorCategory,
)
from ashare_decision_engine.data.providers.tushare import (
    TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS,
    TushareAdapter,
)

NOW = datetime(2026, 9, 4, 8, tzinfo=UTC)
DICTIONARY_VERSION = "tushare-fundamental-metrics.v1"
DICTIONARY_FINGERPRINT = "a" * 64

_METRIC_FIELDS = {
    StatementType.BALANCE_SHEET: ("total_share", "total_assets"),
    StatementType.INCOME_STATEMENT: ("revenue", "n_income"),
    StatementType.CASH_FLOW_STATEMENT: ("n_cashflow_act", "free_cashflow"),
}


class _Frame:
    def __init__(
        self,
        rows: list[dict[str, object]],
        *,
        columns: tuple[str, ...],
    ) -> None:
        self._rows = rows
        self.columns = columns

    def to_dict(self, *, orient: str) -> list[dict[str, object]]:
        assert orient == "records"
        return [dict(row) for row in self._rows]


@dataclass
class _MetricResolver:
    dictionary_version: str = DICTIONARY_VERSION
    fingerprint: str = DICTIONARY_FINGERPRINT
    fields_by_statement: dict[StatementType, tuple[str, ...]] = field(
        default_factory=lambda: dict(_METRIC_FIELDS)
    )
    calls: list[tuple[StatementType, str]] = field(default_factory=list)

    def source_fields_for(
        self,
        statement_type: StatementType,
        comp_type: str,
    ) -> tuple[str, ...]:
        self.calls.append((statement_type, comp_type))
        return self.fields_by_statement[statement_type]


class _Client:
    def __init__(self, payloads: dict[str, object]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[str, dict[str, str]]] = []

    def balancesheet(self, **kwargs: str) -> object:
        return self._call("balancesheet", kwargs)

    def income(self, **kwargs: str) -> object:
        return self._call("income", kwargs)

    def cashflow(self, **kwargs: str) -> object:
        return self._call("cashflow", kwargs)

    def _call(self, endpoint: str, arguments: dict[str, str]) -> object:
        self.calls.append((endpoint, dict(arguments)))
        payload = self.payloads[endpoint]
        if isinstance(payload, Exception):
            raise payload
        return payload


def _request(
    *,
    statement_type: object = StatementType.BALANCE_SHEET.value,
    report_type: object = "1",
    comp_type: object = "1",
    dictionary_version: object = DICTIONARY_VERSION,
    dictionary_fingerprint: object = DICTIONARY_FINGERPRINT,
    symbols: tuple[str, ...] = ("600000.SH",),
    start_date: date | None = date(2026, 4, 1),
    end_date: date | None = date(2026, 4, 30),
    as_of: datetime | None = None,
    extra_options: dict[str, object] | None = None,
) -> DataRequest:
    options = {
        "statement_type": statement_type,
        "report_type": report_type,
        "comp_type": comp_type,
        "metric_dictionary_version": dictionary_version,
        "metric_dictionary_fingerprint": dictionary_fingerprint,
    }
    if extra_options:
        options.update(extra_options)
    return DataRequest(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request_id="fundamental-run-001",
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        as_of=as_of,
        options=options,
    )


def _columns(statement_type: StatementType) -> tuple[str, ...]:
    return (*TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS, *sorted(_METRIC_FIELDS[statement_type]))


def _row(
    statement_type: StatementType,
    *,
    report_type: str = "1",
    comp_type: str = "1",
    announcement_date: str = "20260420",
    actual_announcement_date: str = "20260421",
    period_end: str = "20260331",
    update_flag: str = "0",
) -> dict[str, object]:
    metrics = {
        field_name: None if index else "100.25"
        for index, field_name in enumerate(sorted(_METRIC_FIELDS[statement_type]))
    }
    return {
        "ts_code": "600000.SH",
        "ann_date": announcement_date,
        "f_ann_date": actual_announcement_date,
        "end_date": period_end,
        "report_type": report_type,
        "comp_type": comp_type,
        "end_type": "1",
        "update_flag": update_flag,
        **metrics,
    }


@pytest.mark.parametrize(
    ("statement_type", "endpoint", "source_schema_version"),
    [
        (
            StatementType.BALANCE_SHEET,
            "balancesheet",
            "tushare.balancesheet.source.v1",
        ),
        (StatementType.INCOME_STATEMENT, "income", "tushare.income.source.v1"),
        (
            StatementType.CASH_FLOW_STATEMENT,
            "cashflow",
            "tushare.cashflow.source.v1",
        ),
    ],
)
def test_fundamental_fetch_dispatches_exact_projection_and_preserves_raw_order(
    statement_type: StatementType,
    endpoint: str,
    source_schema_version: str,
) -> None:
    columns = _columns(statement_type)
    revised = _row(statement_type, update_flag="1")
    original = _row(
        statement_type,
        announcement_date="20260410",
        actual_announcement_date="20260411",
        period_end="20251231",
        update_flag="0",
    )
    client = _Client({endpoint: _Frame([revised, original], columns=columns)})
    resolver = _MetricResolver()
    request = _request(statement_type=statement_type.value)

    result = TushareAdapter(
        client=client,  # type: ignore[arg-type]
        clock=lambda: NOW,
        fundamental_metric_resolver=resolver,
    ).fetch(request)

    assert client.calls == [
        (
            endpoint,
            {
                "ts_code": "600000.SH",
                "start_date": "20260401",
                "end_date": "20260430",
                "report_type": "1",
                "comp_type": "1",
                "fields": ",".join(columns),
            },
        )
    ]
    assert resolver.calls == [(statement_type, "1")]
    assert result.dataset is DatasetName.FUNDAMENTAL_PIT
    assert result.request == request
    assert result.request_fingerprint == request_fingerprint(request)
    assert result.source_columns == columns
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED
    assert result.source_schema_version == source_schema_version
    assert result.observed_at == NOW
    assert tuple(row["update_flag"] for row in result.rows) == ("1", "0")
    assert result.rows[0][sorted(_METRIC_FIELDS[statement_type])[1]] is None


def test_dictionary_identity_is_part_of_request_fingerprint() -> None:
    first = _request()
    second = _request(dictionary_fingerprint="b" * 64)
    third = _request(dictionary_version="tushare-fundamental-metrics.v2")

    assert request_fingerprint(first) != request_fingerprint(second)
    assert request_fingerprint(first) != request_fingerprint(third)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"symbols": ()}, "exactly one symbol"),
        ({"symbols": ("600000.SH", "000001.SZ")}, "exactly one symbol"),
        ({"symbols": ("600000",)}, "ddd"),
        ({"start_date": None}, "both start_date"),
        ({"end_date": None}, "both start_date"),
        ({"as_of": NOW}, "do not accept as_of"),
        ({"statement_type": "financial_indicator"}, "statement_type"),
        ({"statement_type": 1}, "statement_type"),
        ({"report_type": "2"}, "report_type"),
        ({"report_type": "5"}, "report_type"),
        ({"report_type": 1}, "report_type"),
        ({"comp_type": "0"}, "comp_type"),
        ({"comp_type": "5"}, "comp_type"),
        ({"comp_type": 1}, "comp_type"),
        ({"dictionary_version": "wrong"}, "metric_dictionary_version"),
        ({"dictionary_fingerprint": "b" * 64}, "metric_dictionary_fingerprint"),
        ({"extra_options": {"period": "20260331"}}, "exactly match"),
    ],
)
def test_fundamental_request_contract_fails_before_calling_provider(
    changes: dict[str, Any],
    message: str,
) -> None:
    client = _Client({})

    with pytest.raises(ProviderError, match=message) as caught:
        TushareAdapter(
            client=client,  # type: ignore[arg-type]
            fundamental_metric_resolver=_MetricResolver(),
        ).fetch(_request(**changes))

    assert caught.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.calls == []


def test_fundamental_fetch_requires_an_injected_metric_resolver() -> None:
    client = _Client({})

    with pytest.raises(ProviderError, match="metric resolver") as caught:
        TushareAdapter(client=client).fetch(_request())  # type: ignore[arg-type]

    assert caught.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.calls == []


@pytest.mark.parametrize(
    "fields",
    [
        (),
        ["total_assets"],
        ("total_assets", "total_assets"),
        ("total-assets",),
        ("ts_code",),
    ],
)
def test_invalid_injected_projection_fails_before_provider_call(fields: object) -> None:
    resolver = _MetricResolver()
    resolver.fields_by_statement[StatementType.BALANCE_SHEET] = fields  # type: ignore[assignment]
    client = _Client({})

    with pytest.raises(ProviderError, match="projection") as caught:
        TushareAdapter(
            client=client,  # type: ignore[arg-type]
            fundamental_metric_resolver=resolver,
        ).fetch(_request())

    assert caught.value.category is ProviderErrorCategory.INVALID_REQUEST
    assert client.calls == []


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("ts_code", "000001.SZ"),
        ("ann_date", "20260501"),
        ("ann_date", "2026-04-20"),
        ("f_ann_date", "not-a-date"),
        ("end_date", "20260228"),
        ("report_type", "6"),
        ("comp_type", "2"),
        ("end_type", ""),
        ("update_flag", "2"),
        ("update_flag", 0),
    ],
)
def test_out_of_scope_fundamental_response_is_rejected(
    field_name: str,
    value: object,
) -> None:
    statement_type = StatementType.BALANCE_SHEET
    row = _row(statement_type)
    row[field_name] = value
    client = _Client(
        {
            "balancesheet": _Frame(
                [row],
                columns=_columns(statement_type),
            )
        }
    )

    with pytest.raises(ProviderError, match="exact requested") as caught:
        TushareAdapter(
            client=client,  # type: ignore[arg-type]
            fundamental_metric_resolver=_MetricResolver(),
        ).fetch(_request())

    assert caught.value.category is ProviderErrorCategory.SOURCE_SHAPE


def test_unexpected_source_column_is_rejected_without_projection_leakage() -> None:
    statement_type = StatementType.BALANCE_SHEET
    row = _row(statement_type)
    row["provider_surprise"] = "secret-shaped-value"
    client = _Client(
        {
            "balancesheet": _Frame(
                [row],
                columns=(*_columns(statement_type), "provider_surprise"),
            )
        }
    )

    with pytest.raises(ProviderError, match="exact requested") as caught:
        TushareAdapter(
            client=client,  # type: ignore[arg-type]
            fundamental_metric_resolver=_MetricResolver(),
        ).fetch(_request())

    assert caught.value.category is ProviderErrorCategory.SOURCE_SHAPE
    assert "secret-shaped-value" not in str(caught.value)


def test_empty_header_bearing_response_retains_explicit_projection() -> None:
    statement_type = StatementType.BALANCE_SHEET
    columns = _columns(statement_type)
    client = _Client({"balancesheet": _Frame([], columns=columns)})

    result = TushareAdapter(
        client=client,  # type: ignore[arg-type]
        clock=lambda: NOW,
        fundamental_metric_resolver=_MetricResolver(),
    ).fetch(_request())

    assert result.rows == ()
    assert result.source_columns == columns
    assert result.source_header_evidence is SourceHeaderEvidence.OBSERVED


def test_upstream_error_is_safely_categorized() -> None:
    client = _Client({"balancesheet": RuntimeError("credential-shaped secret")})

    with pytest.raises(ProviderError, match="Tushare request failed") as caught:
        TushareAdapter(
            client=client,  # type: ignore[arg-type]
            fundamental_metric_resolver=_MetricResolver(),
        ).fetch(_request())

    assert caught.value.category is ProviderErrorCategory.UPSTREAM_FAILURE
    assert "credential-shaped secret" not in str(caught.value)
