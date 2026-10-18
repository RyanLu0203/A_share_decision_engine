"""Fixed historical-state projection; adjusted prices never leave this adapter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from ashare_decision_engine.data.providers.csmar import CsmarClient, CsmarError
from ashare_decision_engine.data.providers.szse_coverage import supported_scope

TABLE = "TRD_BwardQuotation"
FIELDS = ("TradingDate", "Symbol", "Filling", "StateCode", "Volume", "Amount")
LABELS = ("交易日期", "证券代码", "填充标识", "交易状态编码", "日个股交易股数", "日个股交易金额")


def query_dictionary_attestation(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Pin the dictionary attached to the actual query, separately from listFields.

    Legacy replay intentionally retains its original listFields-only verdict.
    This explicit dictionary profile never infers a type from returned values.
    """
    response = snapshot.get("response")
    dictionary = response.get("fieldQueryVos") if isinstance(response, dict) else None
    profile = "csmar.TRD_BwardQuotation.query-dictionary.v1"
    if dictionary is None:
        return {"profile": profile, "status": "UNATTESTED", "reason": "QUERY_DICTIONARY_ABSENT"}
    expected_types = {"TradingDate": "Datetime", "Symbol": "Nvarchar", "Filling": "Nvarchar",
                      "StateCode": "Nvarchar", "Volume": "decimal", "Amount": "decimal"}
    explanations = {
        "TradingDate": "以YYYY-MM-DD表示。", "Symbol": None,
        "Filling": "0=不填充，正常交易数据。1=非节假日填充，2=节假日填充。",  # noqa: RUF001 — exact vendor text
        "StateCode": "0=正常交易，1=交易日停牌，2=节假日休市",  # noqa: RUF001 — exact vendor text
        "Volume": None, "Amount": "A股以人民币元计，上海B以美元计，深圳B以港币计。",  # noqa: RUF001 — exact vendor text
    }
    labels = dict(zip(FIELDS, LABELS, strict=True))
    valid = isinstance(dictionary, list) and len(dictionary) == len(FIELDS)
    selected = {}
    if valid:
        for row in dictionary:
            if (not isinstance(row, dict) or set(row) != {"field", "fieldType", "fieldTitle", "fieldExplain"}
                or not isinstance(row.get("field"), str) or row["field"] not in expected_types
                or row["field"] in selected):
                valid = False
                break
            field = row["field"]
            selected[field] = row
            if (row["fieldType"] != expected_types[field] or row["fieldTitle"] != labels[field]
                or row["fieldExplain"] != explanations[field]):
                valid = False
    if not valid or set(selected) != set(FIELDS):
        return {"profile": profile, "status": "FAIL", "reason": "QUERY_DICTIONARY_CONTRACT_CHANGED"}
    return {"profile": profile, "status": "PASS", "field_types": expected_types,
            "basis": "EXACT_SOURCE_QUERY_DICTIONARY_NOT_SAMPLE_VALUE_INFERENCE",
            "precision_rule_attested": False,
            "full_day_or_negative_intraday_coverage_attested": False}


@dataclass(frozen=True)
class DailyStateObservation:
    day: date
    symbol: str
    filling: str
    state: str
    volume_shares: Decimal
    amount_cny: Decimal


def request(symbol: str, start: date, end: date) -> dict[str, Any]:
    supported_scope(symbol, start, end)
    return {"table": TABLE, "columns": list(FIELDS), "condition": f"Symbol='{symbol[:6]}'",
            "startTime": start.isoformat(), "endTime": end.isoformat()}


def capture(client: CsmarClient, symbol: str, start: date, end: date) -> dict[str, Any]:
    """Three bounded calls; decoded snapshots, not original wire bytes or signatures."""
    body = request(symbol, start, end)
    metadata = client._call(f"csmar-main/python/listFields?table={TABLE}")
    count = client._call("csmar-single/pythonQuery/getDataCount", body)
    if type(count) is not int or not 0 < count <= 31:
        raise CsmarError("empty or oversized historical status count")
    response = client._call("csmar-single/pythonQuery/query", body)
    snapshot = {"request": body, "metadata": metadata, "count": count, "response": response}
    replay(snapshot, symbol, start, end)
    return snapshot


def _number(value: Any, *, digits: int, scale: int) -> Decimal:
    if type(value) not in {int, float, str} or len(str(value)) > 64:
        raise ValueError("invalid state measure")
    try:
        number = Decimal(str(value))
        if (not number.is_finite() or number < 0 or number >= Decimal(10) ** (digits-scale)
            or number != number.quantize(Decimal(10) ** -scale)):
            raise ValueError("invalid state measure precision or domain")
    except InvalidOperation:
        raise ValueError("invalid state measure") from None
    return number


def replay(snapshot: dict[str, Any], symbol: str, start: date, end: date) -> tuple[list[DailyStateObservation], bool]:
    if set(snapshot) != {"request", "metadata", "count", "response"} or snapshot["request"] != request(symbol, start, end):
        raise ValueError("state snapshot scope mismatch")
    metadata = snapshot["metadata"]
    if not isinstance(metadata, list) or not 0 < len(metadata) <= 500:
        raise ValueError("invalid state dictionary")
    selected: dict[str, dict[str, Any]] = {}
    for item in metadata:
        if not isinstance(item, dict) or not isinstance(item.get("field"), str):
            raise ValueError("invalid state dictionary row")
        field = item["field"]
        if field in FIELDS:
            if field in selected:
                raise ValueError("duplicate state dictionary field")
            selected[field] = item
    if set(selected) != set(FIELDS) or any(selected[field].get("fieldName") != label for field, label in zip(FIELDS, LABELS, strict=True)):
        raise ValueError("state dictionary projection changed")
    # Null metadata is preserved as missing attestation, never guessed from sample values.
    declared = {"TradingDate": "varchar", "Symbol": "varchar", "Filling": "varchar",
                "StateCode": "varchar", "Volume": "decimal", "Amount": "decimal"}
    types_verified = all(selected[field].get("fieldType") == kind for field, kind in declared.items())
    response, count = snapshot["response"], snapshot["count"]
    rows = response.get("previewDatas") if isinstance(response, dict) else None
    if type(count) is not int or not 0 < count <= 31 or not isinstance(rows, list) or len(rows) != count:
        raise ValueError("status preview does not match bounded source count")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise ValueError("status projection mismatch; adjusted prices prohibited")
        if type(row["Symbol"]) is not str or row["Symbol"] != symbol[:6]:
            raise ValueError("status symbol mismatch")
        if type(row["TradingDate"]) is not str:
            raise ValueError("invalid status date")
        day = date.fromisoformat(row["TradingDate"])
        if row["TradingDate"] != day.isoformat() or not start <= day <= end or day in seen:
            raise ValueError("duplicate or out-of-scope status date")
        seen.add(day)
        filling, state = row["Filling"], row["StateCode"]
        if type(filling) is not str or type(state) is not str or filling not in {"0", "1", "2"} or state not in {"0", "1", "2"}:
            raise ValueError("unknown status/filling value")
        result.append(DailyStateObservation(day, symbol, filling, state,
            _number(row["Volume"], digits=16, scale=0), _number(row["Amount"], digits=20, scale=3)))
    return sorted(result, key=lambda row: row.day), types_verified
