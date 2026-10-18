from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import ClassVar
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DataRequest, DatasetName
from ashare_decision_engine.data.normalizers import (
    normalize_baostock_trade_dates,
    normalize_tushare_trade_calendar,
)
from ashare_decision_engine.data.providers import BaoStockAdapter, TushareAdapter
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    open_exchanges_at,
    reconcile_trading_calendars,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.reference import (
    load_trading_calendar,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.registry import (
    ProviderRunStart,
    complete_provider_run,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import SilverWriteContext

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_STARTED_AT = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
_OBSERVED_AT = datetime(2026, 8, 1, 0, 1, tzinfo=UTC)
_ENDED_AT = datetime(2026, 8, 1, 0, 2, tzinfo=UTC)
_CREATED_AT = datetime(2026, 8, 1, 0, 3, tzinfo=UTC)


class _Frame:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows
        self.columns = tuple(rows[0])

    def to_dict(self, *, orient: str) -> list[dict[str, object]]:
        assert orient == "records"
        return [dict(row) for row in self._rows]


class _TushareClient:
    def trade_cal(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        fields: str,
    ) -> object:
        assert (exchange, start_date, end_date) == ("SSE", "20260901", "20260902")
        assert fields == "exchange,cal_date,is_open,pretrade_date"
        return _Frame(
            [
                {
                    "exchange": "SSE",
                    "cal_date": "20260901",
                    "is_open": 1,
                    "pretrade_date": "20260831",
                },
                {
                    "exchange": "SSE",
                    "cal_date": "20260902",
                    "is_open": 1,
                    "pretrade_date": "20260901",
                },
            ]
        )


class _Cursor:
    fields: ClassVar[tuple[str, ...]] = ("calendar_date", "is_trading_day")
    error_code = "0"

    def __init__(self) -> None:
        self._rows = (("2026-09-01", "1"), ("2026-09-02", "1"))
        self._index = -1

    def next(self) -> bool:
        self._index += 1
        return self._index < len(self._rows)

    def get_row_data(self) -> list[str]:
        return list(self._rows[self._index])


class _BaoStockClient:
    def query_trade_dates(self, *, start_date: str, end_date: str) -> object:
        assert (start_date, end_date) == ("2026-09-01", "2026-09-02")
        return _Cursor()

    def query_stock_basic(self) -> object:
        raise AssertionError("identity endpoint is outside this pipeline")


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )


def test_fixture_calendar_pipeline_publishes_registers_and_replays_pit(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    connection = connect_legacy_state_database(layout.state_db)
    initialize_state_database(connection)
    primary_run_id = "calendar-primary-202609"
    fallback_run_id = "calendar-fallback-202609"
    primary_request_hash = "request-calendar-primary-v1"
    fallback_request_hash = "request-calendar-fallback-v1"
    common_run_fields = {
        "dataset": DatasetName.TRADING_CALENDAR,
        "started_at": _STARTED_AT,
        "code_commit": "commit-fixture",
        "config_hash": "config-fixture",
        "expected_rows": 2,
    }
    try:
        start_provider_run(
            connection,
            ProviderRunStart(
                run_id=primary_run_id,
                provider="tushare",
                request_hash=primary_request_hash,
                **common_run_fields,
            ),
        )
        start_provider_run(
            connection,
            ProviderRunStart(
                run_id=fallback_run_id,
                provider="baostock",
                request_hash=fallback_request_hash,
                **common_run_fields,
            ),
        )
        primary_result = TushareAdapter(
            client=_TushareClient(),
            clock=lambda: _OBSERVED_AT,
        ).fetch(
            DataRequest(
                dataset=DatasetName.TRADING_CALENDAR,
                request_id=primary_run_id,
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 2),
                options={"exchange": "SSE"},
            )
        )
        fallback_result = BaoStockAdapter(
            client=_BaoStockClient(),
            clock=lambda: _OBSERVED_AT,
        ).fetch(
            DataRequest(
                dataset=DatasetName.TRADING_CALENDAR,
                request_id=fallback_run_id,
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 2),
                options={"exchange": "SSE"},
            )
        )
        primary = normalize_tushare_trade_calendar(primary_result)
        fallback = normalize_baostock_trade_dates(
            fallback_result,
            exchange=Exchange.SSE,
        )
        complete_provider_run(
            connection,
            run_id=fallback_run_id,
            ended_at=_ENDED_AT,
            received_rows=2,
            accepted_rows=2,
            rejected_rows=0,
            source_schema_fingerprint=fallback.schema_fingerprint,
        )
        reconciliation = reconcile_trading_calendars(
            primary.records,
            fallback.records,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            exchanges=(Exchange.SSE,),
        )
        reconciliation.report.raise_for_errors()
        published = publish_trading_calendar(
            layout=layout,
            records=reconciliation.records,
            quality_report=reconciliation.report,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            exchanges=(Exchange.SSE,),
            context=SilverWriteContext(
                run_ids=(primary_run_id, fallback_run_id),
                providers=("tushare", "baostock"),
                request_fingerprints=(
                    primary_request_hash,
                    fallback_request_hash,
                ),
                source_schema_fingerprints=(
                    primary.schema_fingerprint,
                    fallback.schema_fingerprint,
                ),
                code_commit="commit-fixture",
                config_hash="config-fixture",
                created_at=_CREATED_AT,
            ),
        )
        registration = register_published_dataset(
            connection,
            published,
            data_root=layout.root,
            primary_run_id=primary_run_id,
            ended_at=_CREATED_AT,
            received_rows=2,
            accepted_rows=2,
            rejected_rows=0,
            primary_source_schema_fingerprint=primary.schema_fingerprint,
            last_successful_event_date=date(2026, 9, 2),
        )

        replayed = load_trading_calendar(
            published.manifest_path,
            expected_manifest_sha256=published.manifest_sha256,
        )
        decision_time = datetime(2026, 9, 1, 8, tzinfo=_SHANGHAI)

        assert registration.created_version
        assert primary_result.request_id == primary_run_id
        assert fallback_result.request_id == fallback_run_id
        assert open_exchanges_at(
            replayed,
            decision_time,
            exchanges=(Exchange.SSE,),
        ) == (Exchange.SSE,)
        assert (
            connection.execute(
                "SELECT status FROM provider_runs WHERE run_id = ?",
                (primary_run_id,),
            ).fetchone()[0]
            == "SUCCESS"
        )
        watermark = connection.execute(
            "SELECT last_dataset_version, last_run_id FROM watermarks "
            "WHERE dataset = 'trading_calendar'"
        ).fetchone()
        assert tuple(watermark) == (published.manifest.dataset_version, primary_run_id)
    finally:
        connection.close()
