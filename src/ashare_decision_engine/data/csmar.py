"""Pure CSMAR daily observations, explicitly not accepted P2 DailyBar records."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from ashare_decision_engine.data.providers.csmar import FIELDS

PROFILE = "csmar.TRD_Dalyr.research-observation.v1"
MAPPING = {
    "Opnprc": "open_cny",
    "Hiprc": "high_cny",
    "Loprc": "low_cny",
    "Clsprc": "close_cny",
    "Dnshrtrd": "volume_shares",
    "Dnvaltrd": "amount_cny",
}


def csv_rows(payload: bytes) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    if not 0 < len(payload) <= 16_777_216:
        raise ValueError("CSV outside byte budget")
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")), strict=True)
    columns = tuple(reader.fieldnames or ())
    if len(columns) != len(set(columns)) or not set(FIELDS) <= set(columns):
        raise ValueError("CSV required columns missing or duplicated")
    rows: list[dict[str, Any]] = []
    for row in reader:
        if None in row or any(v is None for v in row.values()) or len(rows) >= 200_000:
            raise ValueError("ragged or oversized CSV")
        rows.append(dict(row))
    if not rows:
        raise ValueError("empty CSV")
    return columns, rows


def observations(rows: Sequence[Mapping[str, Any]], *, observed_date: date) -> list[dict[str, Any]]:
    result = []
    seen: set[tuple[str, date]] = set()
    for row in rows:
        code = str(row["Stkcd"])
        if not re.fullmatch(r"\d{1,6}", code):
            raise ValueError("invalid CSMAR security code")
        code = code.zfill(6)
        if re.fullmatch(r"60\d{4}|68[89]\d{3}", code):
            symbol = code + ".SH"
        elif re.fullmatch(r"00\d{4}|30\d{4}", code):
            symbol = code + ".SZ"
        else:
            raise ValueError("unsupported market; no inferred BSE or B-share mapping")
        day = date.fromisoformat(str(row["Trddt"]))
        if day > observed_date or (symbol, day) in seen:
            raise ValueError("future trade date or duplicate symbol/date")
        seen.add((symbol, day))
        item: dict[str, Any] = {"symbol": symbol, "trade_date": day}
        for native, canonical in MAPPING.items():
            value = row[native]
            try:
                number = Decimal(str(value))
                if not number.is_finite() or number < 0 or number >= Decimal("1e18"):
                    raise ValueError("invalid numeric domain")
                quantum = Decimal(1) if native == "Dnshrtrd" else Decimal("0.000001")
                if number != number.quantize(quantum):
                    raise ValueError("precision exceeds observation schema; no rounding")
            except (InvalidOperation, ValueError):
                raise ValueError("missing, invalid or out-of-range core numeric field") from None
            item[canonical] = number
        o, h, low, c = (item[k] for k in ("open_cny", "high_cny", "low_cny", "close_cny"))
        if not 0 < low <= min(o, c) <= max(o, c) <= h:
            raise ValueError(
                "OHLC invariant failed; suspended/missing quotes require separate treatment"
            )
        result.append(item)
    if not result:
        raise ValueError("no observations")
    return sorted(result, key=lambda r: (r["symbol"], r["trade_date"]))


def quality_summary(
    rows: Sequence[Mapping[str, Any]], mapped: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "profile": PROFILE,
        "row_count": len(rows),
        "symbol_count": len({r["symbol"] for r in mapped}),
        "symbols": sorted({r["symbol"] for r in mapped}),
        "start_date": min(r["trade_date"] for r in mapped).isoformat(),
        "end_date": max(r["trade_date"] for r in mapped).isoformat(),
        "duplicate_keys": 0,
        "invalid_required_values": 0,
        "status": "RESEARCH_ONLY_UNACCEPTED",
        "policy_use_authorized": False,
        "limitations": [
            "NO_FULL_UNIVERSE_OR_SESSION_COVERAGE_PROOF",
            "PUBLICATION_TIME_UNATTESTED",
            "VENDOR_UNIT_DICTIONARY_NOT_INDEPENDENTLY_VERIFIED",
            "NOT_A_P2_DATASET_COMMIT",
            "NO_ANNOUNCEMENT_ENTITLEMENT_PROOF",
        ],
    }
