"""One opt-in Tushare daily_basic observation for monthly research, outside P2."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime
from decimal import Context, Decimal, localcontext
from multiprocessing import parent_process

from ashare_decision_engine.data.quote_review import check_eod, is_monthly_stock

# https://tushare.pro/document/1?doc_id=130 explicitly supports HTTPS POST.
# The destination is independent of both the environment and receipt metadata.
_URL = "https://api.tushare.pro"
ENDPOINTS: dict[str, str] = {"tushare_basic": _URL}
DOCUMENTATION = {"tushare_basic": "https://tushare.pro/document/2?doc_id=32"}
_ROW_LIMIT = 6_000
_COLUMNS = {
    "close": "close_cny",
    "turnover_rate": "turnover_pct",
    "pe_ttm": "pe_ttm",
    "pb": "pb",
    "ps_ttm": "ps_ttm",
    "total_mv": "total_market_cap_cny",
}
_FIELDS = ("ts_code", "trade_date", *_COLUMNS)
_ALLOWED = frozenset(_COLUMNS.values())
_PLAIN = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate market indicator field")
    return fields


def _validate(fields: dict[str, str]) -> None:
    if not fields or not fields.keys() <= _ALLOWED:
        raise ValueError("invalid market indicator fields")
    for name, value in fields.items():
        if not isinstance(value, str) or not _PLAIN.fullmatch(value):
            raise ValueError("expected plain decimal indicator values")
        if name in {"close_cny", "total_market_cap_cny"} and Decimal(value) <= 0:
            raise ValueError("expected positive price or capitalization")
        if name == "turnover_pct" and Decimal(value) < 0:
            raise ValueError("negative turnover")


def parse_indicators(values: dict[str, str]) -> dict[str, dict[str, str]]:
    """Replay validated security observations with no client or credentials."""
    if not isinstance(values, dict) or not 0 < len(values) < _ROW_LIMIT:
        raise ValueError("empty or potentially truncated indicator receipt")
    result = {}
    for code, encoded in values.items():
        if not is_monthly_stock(code) or not isinstance(encoded, str) or len(encoded) > 1024:
            raise ValueError("invalid indicator receipt entry")
        fields = json.loads(encoded, object_pairs_hook=_unique_fields)
        if not isinstance(fields, dict):
            raise ValueError("expected an indicator object")
        _validate(fields)
        result[code] = fields
    return result


def _project(row: dict[str, object]) -> str:
    fields = {}
    for column, name in _COLUMNS.items():
        raw = row[column]
        if raw is None or raw == "":
            continue  # In particular, Tushare reports loss-making PE as null.
        text = str(raw)
        if not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,16})?(?:[Ee][+-]?[0-9]{1,3})?", text):
            raise ValueError("invalid daily_basic number")
        value = Decimal(text)
        if column == "total_mv":
            # Tushare quotes total_mv in ten thousand CNY; turnover_rate is already %.
            with localcontext(Context(prec=40)):
                value = value.scaleb(4)
        fields[name] = format(value, "f")
    _validate(fields)
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def _parse_response(raw: bytearray, day: str) -> dict[str, str]:
    payload = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique_fields)
    if (
        not isinstance(payload, dict)
        or type(payload.get("code")) is not int
        or payload["code"] != 0
        or not isinstance(payload.get("data"), dict)
    ):
        raise ValueError("daily_basic request failed")
    data = payload["data"]
    columns, rows = data.get("fields"), data.get("items")
    if (
        not isinstance(columns, list)
        or len(columns) != len(_FIELDS)
        or set(columns) != set(_FIELDS)
        or not isinstance(rows, list)
        or not 0 < len(rows) < _ROW_LIMIT
        or data.get("has_more")
        or payload.get("has_more")
    ):
        raise ValueError("invalid or potentially truncated daily_basic response")
    seen: set[str] = set()
    result = {}
    for item in rows:
        if not isinstance(item, list) or len(item) != len(columns):
            raise ValueError("invalid daily_basic row")
        row = dict(zip(columns, item, strict=True))
        code = row["ts_code"]
        if row["trade_date"] != day or not isinstance(code, str) or code in seen:
            raise ValueError("unexpected daily_basic date or duplicate security")
        seen.add(code)
        if is_monthly_stock(code):
            result[code] = _project(row)
    if not result:
        raise ValueError("no supported mainland exchange A shares")
    return dict(sorted(result.items()))


def fetch_indicators(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Request one complete date in the opt-in worker. No symbol filter is sent."""
    if provider != "tushare_basic" or type(trade_date) is not date:
        raise ValueError("invalid market indicator request")
    check_eod(trade_date, datetime.now(UTC))
    if parent_process() is None:
        raise ValueError("daily_basic requires an explicit collection worker")

    import httpx

    token = os.getenv("TUSHARE_TOKEN")
    if not token or not token.strip() or token != token.strip():
        raise ValueError("daily_basic credential unavailable")
    day = trade_date.strftime("%Y%m%d")
    body = {
        "api_name": "daily_basic",
        "params": {"trade_date": day},
        "fields": ",".join(_FIELDS),
        "token": token,
    }
    try:
        with (
            httpx.Client(
                timeout=10, verify=True, follow_redirects=False, trust_env=False
            ) as client,
            client.stream("POST", _URL, json=body) as response,
        ):
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) > 4_194_304:
                    raise ValueError("daily_basic response beyond budget")
        return _parse_response(raw, day)
    except Exception:
        # Neither transport errors nor vendor messages are safe receipt contents.
        raise ValueError("daily_basic observation unavailable") from None
