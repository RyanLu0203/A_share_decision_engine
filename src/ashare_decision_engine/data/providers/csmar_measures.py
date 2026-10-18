"""Bounded observed quotes, backward factors and capitalization source closure.

Only normal SZSE sessions for 000001 are admitted. The new profile explicitly
allows same-day observations after 15:30; it does not change older profiles.
Sparse factors are usable only with a carry-in anchor and a price check on every
accepted date. No adjusted price becomes a canonical daily bar.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256
from ashare_decision_engine.data.csmar_trading_sources import (
    DAILY_FIELDS,
    _day,
    _number,
    query_rows,
)
from ashare_decision_engine.data.providers.csmar import CsmarClient, CsmarError
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.providers.szse_coverage import (
    MONTH_URL,
    SzseCoverageClient,
    parse_month,
)

PROFILE = "csmar.observed-market-measures.v1"
HISTORY_START = date(1990, 1, 1)
FACTOR_FIELDS = ("TradingDate", "Symbol", "FwardFactor", "BwardFactor",
                 "CumulateFwardFactor", "CumulateBwardFactor")
MEASURE_FIELDS = ("TradingDate", "Symbol", "Filling", "StateCode", "ClosePrice",
                  "TotalShare", "CirculatedShare", "TurnoverRate1", "MarketValue", "CirculatedMarketValue")
FACTOR_COLUMNS = ("TradingDate", "Symbol", "BackwardFactor")
INDICATOR_COLUMNS = ("TradingDate", "Symbol", "TotalShares", "CirculatingShares",
                     "TotalMarketCapCny", "CirculatingMarketCapCny", "TurnoverPct")
SCHEMAS = {DatasetName.DAILY_BAR: "csmar.measures.unadjusted-quotes.v1",
           DatasetName.ADJUSTMENT_FACTOR: "csmar.measures.anchored-backward-factor.v1",
           DatasetName.DAILY_INDICATOR: "csmar.measures.capitalization.v1"}
COLUMNS = {DatasetName.DAILY_BAR: DAILY_FIELDS, DatasetName.ADJUSTMENT_FACTOR: FACTOR_COLUMNS,
           DatasetName.DAILY_INDICATOR: INDICATOR_COLUMNS}
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _scope(symbol: str, start: date, end: date, clock: datetime) -> None:
    local = clock.astimezone(SHANGHAI)
    if (symbol != "000001.SZ" or start.year < 2005 or not 0 <= (end-start).days <= 30
        or (start.year, start.month) != (end.year, end.month)
        or end > local.date() or (end == local.date() and local.time() < time(15, 30))):
        raise ValueError("measures profile requires one bounded normal-session scope after its close")


def _clock(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("source clock must be explicit")
    clock = datetime.fromisoformat(value)
    if clock.utcoffset() != timedelta(0) or clock > datetime.now(UTC):
        raise ValueError("source clock must be observed UTC")
    return clock


def _rows(probe: Any, *, table: str, fields: tuple[str, ...], start: date, end: date,
          observed: datetime, maximum: int) -> list[dict[str, Any]]:
    if not isinstance(probe, dict) or set(probe) != {"format", "request", "count", "response",
                                                   "capture_started_at", "capture_completed_at"}:
        raise ValueError("source query closure differs")
    if not _clock(probe["capture_started_at"]) <= _clock(probe["capture_completed_at"]) <= observed:
        raise ValueError("source clocks exceed closure")
    expected = {"table": table, "columns": list(fields), "condition": "Symbol='000001'",
                "startTime": str(start), "endTime": str(end)}
    response = probe["response"]
    if (probe["format"] != "csmar.source-candidate-probe.v1" or probe["request"] != expected
        or type(probe["count"]) is not int or not 0 < probe["count"] <= maximum
        or not isinstance(response, dict) or set(response) != {"fieldQueryVos", "previewDatas"}):
        raise ValueError("source query scope/count differs")
    rows, dictionary = response["previewDatas"], response["fieldQueryVos"]
    if (not isinstance(rows, list) or len(rows) != probe["count"]
        or not isinstance(dictionary, list) or len(dictionary) != len(fields)):
        raise ValueError("source count/dictionary differs")
    selected = {row.get("field"): row for row in dictionary if isinstance(row, dict)}
    if set(selected) != set(fields):
        raise ValueError("source dictionary grain differs")
    for field in fields:
        kind = "Datetime" if field == "TradingDate" else "Nvarchar" if field in {"Symbol", "Filling", "StateCode"} else "decimal"
        if selected[field].get("fieldType") != kind:
            raise ValueError("source dictionary type changed")
    semantics = ({"FwardFactor": "复权当日的昨收盘价（交易所）/复权前一交易日收盘价",  # noqa: RUF001 — exact vendor text
                  "BwardFactor": "复权前一交易日收盘价/复权当日的昨收盘价（交易所）",  # noqa: RUF001 — exact vendor text
                  "CumulateBwardFactor": "发行至今的所有后复权因子相乘"}
                 if table == "TRD_AdjustFactor" else
                 {"ClosePrice": "收盘价*后累计复权因子", "MarketValue": "发行总股数与收盘价的乘积",
                  "CirculatedMarketValue": "流通股数与收盘价的乘积"})
    if any(text not in str(selected[field].get("fieldExplain")) for field, text in semantics.items()):
        raise ValueError("source factor/capitalization meaning changed")
    if table != "TRD_AdjustFactor" and any("人民币元" not in str(selected[field].get("fieldExplain"))
                                         for field in ("ClosePrice", "MarketValue", "CirculatedMarketValue")):
        raise ValueError("A-share currency declaration missing")
    days = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(fields) or row["Symbol"] != "000001":
            raise ValueError("source row projection differs")
        day = _day(row["TradingDate"])
        if not start <= day <= end or day in days:
            raise ValueError("duplicate/out-of-scope source date")
        days.add(day)
    return rows


def project(payload: dict[str, Any], *, dataset: DatasetName, symbol: str,
            start: date, end: date) -> tuple[dict[str, Any], ...]:
    if (set(payload) != {"profile", "manual_sha256", "daily_probe", "factor_probe", "measure_probe",
                         "calendar_hex", "calendar_observed_at", "observed_at"}
        or payload["profile"] != PROFILE or payload["manual_sha256"] != MANUAL_SHA256
        or dataset not in SCHEMAS):
        raise ValueError("unaccepted measures source closure")
    observed = _clock(payload["observed_at"])
    _scope(symbol, start, end, observed)
    if _clock(payload["calendar_observed_at"]) > observed:
        raise ValueError("calendar clock exceeds closure")
    sessions = parse_month(bytes.fromhex(payload["calendar_hex"]), start.strftime("%Y-%m"))
    daily_probe = payload["daily_probe"]
    # Reuse the existing native projection/type/currency checks, not its old
    # civil-date acquisition restriction. The new close clock is checked above.
    daily = query_rows(daily_probe, table="TRDNEW_Dalyr", fields=DAILY_FIELDS,
                       symbol=symbol, start=start, end=end, maximum=31)
    if not _clock(daily_probe["capture_started_at"]) <= _clock(daily_probe["capture_completed_at"]) <= observed:
        raise ValueError("daily query clocks exceed closure")
    history_end = _day(payload["factor_probe"]["request"]["endTime"])
    if not 0 <= (history_end-end).days <= 30:
        raise ValueError("factor source history must cover the projection end")
    _scope(symbol, history_end, history_end, _clock(payload["factor_probe"]["capture_started_at"]))
    factors = _rows(payload["factor_probe"], table="TRD_AdjustFactor", fields=FACTOR_FIELDS,
                    start=HISTORY_START, end=history_end, observed=observed, maximum=512)
    measures = _rows(payload["measure_probe"], table="TRD_BwardQuotation", fields=MEASURE_FIELDS,
                     start=start, end=end, observed=observed, maximum=31)
    for name in ("daily_probe", "factor_probe", "measure_probe"):
        _scope(symbol, start, end, _clock(payload[name]["capture_started_at"]))
    daily_by_day = {_day(row["Trddt"]): row for row in daily}
    measure_by_day = {_day(row["TradingDate"]): row for row in measures}
    expected = {day for day, opened in sessions.items() if opened and start <= day <= end}
    if (not expected or len(daily_by_day) != len(daily) or not expected <= daily_by_day.keys()
        or daily_by_day.keys() != measure_by_day.keys()):
        raise ValueError("normal-session coverage/count differs from official calendar")
    anchors = sorted(factors, key=lambda row: row["TradingDate"])
    for row in anchors:
        for field in FACTOR_FIELDS[2:]:
            number = _number(row[field])
            if not 0 < number < Decimal("1000000") or number != number.quantize(Decimal("0.000001")):
                raise ValueError("factor precision/domain differs from pinned manual")
    projected = []
    with localcontext() as context:
        context.prec = 50
        for day, quote in sorted(daily_by_day.items()):
            measure = measure_by_day[day]
            if day not in expected:
                if quote["Filling"] != "2" or measure["Filling"] != "2" or measure["StateCode"] != "2":
                    raise ValueError("non-session row is not an explicit holiday fill")
                continue
            if quote["Filling"] != "0" or measure["Filling"] != "0" or measure["StateCode"] != "0":
                raise ValueError("measures profile does not admit suspended or filled sessions")
            eligible = [row for row in anchors if _day(row["TradingDate"]) <= day]
            if not eligible:
                raise ValueError("missing carry-in factor anchor")
            factor = _number(eligible[-1]["CumulateBwardFactor"])
            close = _number(quote["Clsprc"])
            adjusted = _number(measure["ClosePrice"])
            if (close <= 0 or adjusted != (close*factor).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)):
                raise ValueError("anchored factor fails per-date adjusted-price check")
            volume = _number(quote["Dnshrtrd"])
            total, circulating = (_number(measure[field]) for field in ("TotalShare", "CirculatedShare"))
            if (not 0 < circulating <= total or total != total.to_integral_value()
                or circulating != circulating.to_integral_value() or volume <= 0
                or volume != volume.to_integral_value()):
                raise ValueError("share units/volume domain differs")
            cap, circulating_cap = (_number(measure[field]) for field in ("MarketValue", "CirculatedMarketValue"))
            if (cap != (close*total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                or circulating_cap != (close*circulating).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)):
                raise ValueError("unadjusted capitalization arithmetic disagrees")
            if dataset is DatasetName.DAILY_BAR:
                projected.append(quote)
            elif dataset is DatasetName.ADJUSTMENT_FACTOR:
                projected.append({"TradingDate": str(day), "Symbol": symbol[:6], "BackwardFactor": str(factor)})
            else:
                # Explicit derived percentage points; no undocumented vendor
                # TurnoverRate1 scale or free-float convention is inferred.
                turnover = (volume/circulating*100).quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_UP)
                projected.append({"TradingDate": str(day), "Symbol": symbol[:6], "TotalShares": int(total),
                                  "CirculatingShares": int(circulating), "TotalMarketCapCny": str(cap),
                                  "CirculatingMarketCapCny": str(circulating_cap), "TurnoverPct": str(turnover)})
    return tuple(projected)


def observed_result(payload: dict[str, Any], *, dataset: DatasetName, symbol: str,
                    start: date, end: date) -> ProviderResult:
    rows = project(payload, dataset=dataset, symbol=symbol, start=start, end=end)
    identity = hashlib.sha256(canonical_bytes({"source": payload, "dataset": dataset.value,
                                              "symbol": symbol, "start": str(start), "end": str(end)})).hexdigest()
    request = DataRequest(dataset=dataset, request_id=f"csmar-{identity}", symbols=(symbol,),
                          start_date=start, end_date=end, options=payload)
    return ProviderResult(provider="csmar", dataset=dataset, request=request, request_id=f"csmar-{identity}",
                          request_fingerprint=request_fingerprint(request), observed_at=_clock(payload["observed_at"]),
                          source_columns=COLUMNS[dataset], source_schema_version=SCHEMAS[dataset],
                          source_header_evidence=SourceHeaderEvidence.OBSERVED, rows=rows)


def capture(client: CsmarClient, calendar: SzseCoverageClient, *, symbol: str,
            start: date, end: date) -> dict[str, Any]:
    """Six bounded provider calls and one official calendar read, no retries."""
    _scope(symbol, start, end, datetime.now(UTC))
    probes = {}
    for name, table, fields, key, first, maximum in (
        ("daily_probe", "TRDNEW_Dalyr", DAILY_FIELDS, "Stkcd", start, 31),
        ("factor_probe", "TRD_AdjustFactor", FACTOR_FIELDS, "Symbol", HISTORY_START, 512),
        ("measure_probe", "TRD_BwardQuotation", MEASURE_FIELDS, "Symbol", start, 31),
    ):
        began = datetime.now(UTC)
        request = {"table": table, "columns": list(fields), "condition": f"{key}='{symbol[:6]}'",
                   "startTime": str(first), "endTime": str(end)}
        count = client._call("csmar-single/pythonQuery/getDataCount", request)
        if type(count) is int and count == 0:
            raise CsmarError("source query returned no rows for the explicit scope", code="CSMAR_SOURCE_NOT_READY")
        if type(count) is not int or not 0 < count <= maximum:
            raise ValueError("source count empty or exceeds bounded scope")
        response = client._call("csmar-single/pythonQuery/query", request)
        probes[name] = {"format": "csmar.source-candidate-probe.v1", "request": request, "count": count,
                        "response": response, "capture_started_at": began.isoformat(),
                        "capture_completed_at": datetime.now(UTC).isoformat()}
    raw = calendar._get(MONTH_URL, {"month": start.strftime("%Y-%m")})
    payload = {"profile": PROFILE, "manual_sha256": MANUAL_SHA256, **probes, "calendar_hex": raw.hex(),
               "calendar_observed_at": datetime.now(UTC).isoformat(), "observed_at": datetime.now(UTC).isoformat()}
    observed_result(payload, dataset=DatasetName.DAILY_INDICATOR, symbol=symbol, start=start, end=end)
    return payload
