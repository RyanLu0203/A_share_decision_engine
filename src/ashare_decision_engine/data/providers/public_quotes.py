"""Single-session public observations for the quote race, separate from P2 admission."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal

from ashare_decision_engine.data.contracts import DataRequest, DatasetName
from ashare_decision_engine.data.providers.baostock import BaoStockAdapter
from ashare_decision_engine.data.providers.common import (
    ProviderError,
    ProviderErrorCategory,
    source_table,
)
from ashare_decision_engine.data.providers.sina_quote import SINA_URL, fetch_sina
from ashare_decision_engine.data.providers.tencent_quote import TENCENT_URL, fetch_tencent
from ashare_decision_engine.data.quote_review import check_scope

ENDPOINTS: dict[str, str] = {
    "baostock": "baostock.query_history_k_data_plus",
    "eastmoney": "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "tencent": TENCENT_URL,
    "sina": SINA_URL,
}
DOCUMENTATION: dict[str, str] = {
    "baostock": "https://baostock.com/mainContent?file=DailyUpdates.md",
    "eastmoney": "https://akshare.akfamily.xyz/data/stock/stock_quote.html",
}

_EASTMONEY_COLUMNS = frozenset(
    (
        "日期",
        "股票代码",
        "开盘",
        "最高",
        "最低",
        "收盘",
        "成交量",
        "成交额",
        "振幅",
        "涨跌幅",
        "涨跌额",
        "换手率",
    )
)


def _positive(value: object) -> Decimal:
    # Decimal(str(float)) preserves the SDK's displayed precision, not binary float noise.
    text = str(value)
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]{1,3})?", text):
        raise ValueError("invalid public quote number")
    number = Decimal(text)
    if number <= 0:
        raise ValueError("quote requires positive prices and trading activity")
    return number


def _values(
    row: Mapping[str, object],
    fields: tuple[str, str, str, str, str, str],
    *,
    shares_per_unit: int,
) -> dict[str, str]:
    opened, high, low, close, volume, amount = fields
    opening, peak, trough, closing = (_positive(row.get(key)) for key in (opened, high, low, close))
    if not trough <= min(opening, closing) <= max(opening, closing) <= peak:
        raise ValueError("inconsistent daily price range")
    units = _positive(row.get(volume))
    if units != units.to_integral_value():
        raise ValueError("non-integral volume in provider units")
    result = {
        "open_cny": format(opening, "f"),
        "high_cny": format(peak, "f"),
        "low_cny": format(trough, "f"),
        "close_cny": format(closing, "f"),
        "volume_shares": str(int(units) * shares_per_unit),
    }
    turnover = row.get(amount)
    if turnover is not None and turnover != "":
        result["amount_cny"] = format(_positive(turnover), "f")
    return result


def baostock_window(symbol: str, days: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Return only the requested trading days. Keep absent/suspended rows missing."""
    if not 1 <= len(days) <= 20 or days != tuple(sorted(set(days))):
        raise ValueError("invalid BaoStock history scope")
    check_scope(symbol, date.fromisoformat(days[-1]), datetime.now(UTC))
    # The existing adapter checks the returned native code, date and adjustment flag.
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        symbols=(symbol,),
        start_date=date.fromisoformat(days[0]),
        end_date=date.fromisoformat(days[-1]),
        options={"frequency": "d", "adjustflag": "3"},
    )
    try:
        rows = BaoStockAdapter().fetch(request).rows
    except ProviderError as exc:
        if exc.category == ProviderErrorCategory.CLIENT_UNAVAILABLE:
            raise ImportError("BaoStock SDK unavailable") from None
        raise
    result = {}
    seen: set[str] = set()
    for row in rows:
        when = row["date"]
        if when not in days or when in seen:
            raise ValueError("duplicate or unexpected bar")
        seen.add(when)
        if row["tradestatus"] == "1":
            result[when] = _values(
                row, ("open", "high", "low", "close", "volume", "amount"), shares_per_unit=1
            )
    if days[-1] not in result:
        raise ValueError("expected a normally traded BaoStock session")
    return result


def _baostock(symbol: str, day: date) -> dict[str, str]:
    return baostock_window(symbol, (day.isoformat(),))[day.isoformat()]


def _eastmoney(symbol: str, day: date) -> dict[str, str]:
    import akshare

    # The locked SDK calls this stock_zh_a_hist. Newer releases qualify it with _em.
    history = getattr(akshare, "stock_zh_a_hist", None)
    if history is None:
        history = akshare.stock_zh_a_hist_em
    code, query_day = symbol[:6], day.strftime("%Y%m%d")
    try:
        payload = history(
            symbol=code, period="daily", start_date=query_day, end_date=query_day, adjust=""
        )
        table = source_table(payload)
    except Exception:
        raise ValueError("Eastmoney daily quote unavailable") from None
    # No status or adjustment flag is returned. Require the documented unadjusted
    # projection, exact session, and positive volume. Do not infer a suspension.
    if len(table.rows) != 1 or not set(table.columns) <= _EASTMONEY_COLUMNS:
        raise ValueError("expected one Eastmoney daily quote with documented columns")
    row = table.rows[0]
    if row.get("股票代码") != code or row.get("日期") not in (day, day.isoformat()):
        raise ValueError("unexpected Eastmoney symbol or session")
    return _values(row, ("开盘", "最高", "最低", "收盘", "成交量", "成交额"), shares_per_unit=100)


def fetch_quote(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Return unadjusted prices and available activity in shares and CNY for a closed day."""
    if type(trade_date) is not date or not isinstance(symbol, str):
        raise ValueError("expected an SSE/SZSE A-share symbol and trading date")
    check_scope(symbol, trade_date, datetime.now(UTC))
    if provider == "baostock":
        return _baostock(symbol, trade_date)
    if provider == "eastmoney":
        return _eastmoney(symbol, trade_date)
    if provider == "tencent":
        return fetch_tencent(symbol, trade_date)
    if provider == "sina":
        return fetch_sina(symbol, trade_date)
    raise ValueError("unknown public quote provider")
