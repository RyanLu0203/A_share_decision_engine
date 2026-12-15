"""Research-only projection of an exact monthly quality replay and its observations."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.data.providers.diagnosis_display import ENDPOINTS
from ashare_decision_engine.features.quality_inputs import Parsed, reconcile
from ashare_decision_engine.reporting.diagnosis_evidence import Row, market_report, read_report
from ashare_decision_engine.reporting.financial_quality import _reason

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

POLICY = {
    "version": "diagnosis-paper.v1",
    "capital": 100000,
    "slotOptions": [5, 8],
    "maxNameBps": 1500,
    "maxSectorBps": 3500,
    "minCashBps": 1000,
    "lot": 100,
    "feeBps": 3,
    "minFeeCents": 500,
    "slipBps": 5,
    "tiers": [0, 25, 50, 75, 100],
    "maxCapital": 100000000,
    "minCapital": 1000,
    "maxAgeDays": 31,
}
EXCLUSIONS = {
    "EXCLUDED_INDUSTRY": "金融行业另评",
    "INCOMPLETE_FY_FACTORS": "年报估值因子不全",
    "INSUFFICIENT_PEERS": "估值同行不足 10 家",
}


def _number(value: Any) -> float | None:
    if value is None:
        return None
    result = float(value)
    if not math.isfinite(result) or isinstance(value, bool):
        raise ValueError("invalid research value")
    return round(result, 8)


def _clock(value: str) -> datetime:
    clock = datetime.fromisoformat(value)
    if not clock.tzinfo or clock > datetime.now(UTC):
        raise ValueError("invalid display observation time")
    return clock


def _source(item: Row) -> Row:
    return {
        key: item.get(key)
        for key in (
            "provider",
            "table",
            "endpoint",
            "started_at",
            "observed_at",
            "error",
            "rows",
            "date",
        )
    }


def display_data(
    reports: Path, market: Row, market_sha: str, tape: str | None
) -> tuple[Row, list[Row], str | None]:
    """The display sidecar cannot change membership, money, ranks or signal time."""
    if not tape:
        return {}, [], None
    receipt = read_report(reports, "diagnosis-display", tape)
    if (
        receipt["version"] != "diagnosis-display.v1"
        or receipt["market_sha256"] != market_sha
        or receipt["trade_date"] != market["trade_date"]
        or _clock(receipt["started_at"]) < _clock(market["decision_time"])
    ):
        raise ValueError("display inputs do not match the observed month")
    expected = {("eastmoney_close", d) for d in market["trading_days"]}
    expected.add(("baostock_names", market["trade_date"]))
    output: Row = {}
    sources: list[Row] = []
    scope = set(market["main_board"])
    for a in receipt["attempts"]:
        provider, day, rows = a["provider"], a["date"], a["rows"]
        if (
            (provider, day) not in expected
            or a["endpoint"] != ENDPOINTS[provider]
            or not _clock(receipt["started_at"])
            <= _clock(a["started_at"])
            <= _clock(a["observed_at"])
            <= _clock(receipt["available_at"])
            or not rows.keys() <= scope
            or a["error"] not in (None, "DEADLINE", "UNAVAILABLE_OR_INVALID")
            or (a["error"] is None) != bool(rows)
        ):
            raise ValueError("invalid display attempt")
        expected.remove((provider, day))
        for fields in rows.values():
            label = fields["name"]
            if not label or not label.isprintable() or len(label) > 32:
                raise ValueError("invalid security label")
            if provider == "baostock_names":
                if fields["trading"] not in ("0", "1"):
                    raise ValueError("invalid trade flag")
            elif ("close" in fields and not 0 < float(fields["close"]) < 1e9) or (
                "change" in fields and not math.isfinite(float(fields["change"]))
            ):
                raise ValueError("invalid price observation")
        output["names" if provider == "baostock_names" else day] = rows
        sources.append(_source({**a, "rows": len(rows)}))
    if expected:
        raise ValueError("display attempts missing")
    return (
        output,
        sorted(sources, key=lambda r: (r["date"], r["provider"])),
        receipt["available_at"],
    )


def _normalized(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).upper().split())


def display_row(code: str, market: Row, display: Row, trading: str | None) -> Row:
    days = market["trading_days"]
    prices = [display.get(d, {}).get(code, {}) for d in days]
    end = prices[-1]
    bao = display.get("names", {}).get(code, {})
    observed_name = end.get("name")
    name = bao.get("name") or observed_name
    raw = market["indicators"].get(code, {})
    closed = raw.get("close_cny")
    errors: list[str] = []
    if not name:
        errors.append("缺少当期简称")
    elif bao and end and _normalized(bao["name"]) != _normalized(end["name"]):
        errors.append("两源简称冲突")
    if name and re.search(r"^(?:[NS]?[*]?ST|退)|退市|退$", _normalized(name)):
        errors.append("简称含风险标识")
    if trading != "1":
        errors.append("非正常交易或状态缺失")
    if bao and bao["trading"] != trading:
        errors.append("交易状态冲突")
    if not closed or Decimal(closed) <= 0:
        errors.append("缺少月末收盘")
    if closed and end.get("close") and Decimal(closed) != Decimal(end["close"]):
        errors.append("月末收盘冲突")
        end = {}
        prices[-1] = {}
    return {
        "name": name,
        "altName": observed_name if observed_name != name else None,
        "labelBy": [k for k, obs in (("baostock_names", bao), ("eastmoney_close", end)) if obs],
        "trading": trading,
        "price": _number(closed),
        "change": _number(end.get("change")),
        "pe": _number(raw.get("pe_ttm")),
        "pb": _number(raw.get("pb_mrq")),
        "cap": _number(raw.get("total_market_cap_cny")),
        "flags": errors,
        "series": [_number(row.get("close")) for row in prices],
        "marketBy": market["indicator_sources"].get(code, {}),
    }


def stock(
    r: Row, val: Row, parsed: dict[str, Parsed], trade_date: date, *, early: bool = False
) -> Row:
    """Re-use the same rejection rules for annual trends as for the actual score."""
    if r["symbol"] != val["observation"]["symbol"] or r["valuation"] != val["ranking"]:
        raise ValueError("mixed valuation and quality rows")
    data = reconcile(val, parsed, trade_date, early=early)
    if data.evidence != r["evidence"]:
        raise ValueError("statement provenance differs")
    evidence = val["evidence"]
    value = r["valuation"] or {}
    ranking = {
        k: _number(value.get(k))
        for k in ("blend3", "bp_percentile", "ep_percentile", "cfo_p_percentile")
    }
    latest = date.fromisoformat(val["observation"]["period_end"]).year
    return {
        "id": r["symbol"],
        "industry": r["industry"] or "--",
        "sector": r["industry_name"] or "行业待核",
        "status": r["screen"],
        "score": _number(r["score"]),
        "checks": r["checks"],
        "peers": r["peers"],
        "rank": value.get("blend3_position"),
        "count": value.get("peers"),
        "selected": value.get("blend3_selected") is True,
        **ranking,
        "factors": {k: _number(val["factors"].get(k)) for k in ("bp", "ep", "cfo_p")},
        "issues": list(
            dict.fromkeys(
                [_reason(code) for code in r["issues"]]
                + [EXCLUSIONS.get(code, code) for code in val["exclusions"]]
            )
        ),
        **{k: {f: _number(v) for f, v in r[k].items()} for k in ("metrics", "components", "p80")},
        "annual": [
            {
                "year": latest - i,
                **{
                    k: _number(y.get(k))
                    for k in ("revenue", "net_profit", "cfo", "assets", "equity")
                },
            }
            for i, y in reversed(list(enumerate(data.years)))
        ],
        "proof": {
            "industry": evidence.get("industry"),
            "crosschecks": data.evidence["crosschecks"],
            "reports": [
                [job, row["disclosed"], row["updated"]]
                for job, row in sorted(data.evidence["tables"].items())
            ],
            "anchors": {
                k: [a.get("provider"), a.get("status"), a.get("disclosed"), a.get("updated")]
                for k, a in evidence["annual"].items()
            },
        },
    }


def snapshot(layout: LakeLayout, quality: str, tape: str | None) -> Row:
    # Lazy so sample builds work without a warehouse, ML, or paid data dependencies.
    from ashare_decision_engine.orchestration.monthly_quality import replay
    from ashare_decision_engine.storage.quality_review import load_review

    q = replay(layout, quality)
    v = read_report(layout.reports, "monthly-valuation", q["valuation_sha256"])
    trade_date = date.fromisoformat(q["trade_date"])
    market_sha = q["market"]["receipt_sha256"]
    market = market_report(layout.reports, market_sha)
    if (
        q["format"] != "monthly-quality-observed.v1"
        or v["format"] != "monthly-valuation-observed.v1"
        or q["trade_date"] != market["trade_date"]
        or v["market"]["receipt_sha256"] != market_sha
        or any(
            report[flag] is not False
            for report in (v, q)
            for flag in (
                "actionable",
                "execution_authorized",
                "policy_use_authorized",
                "historical_signal_authorized",
            )
        )
    ):
        raise ValueError("expected observed monthly quality and valuation")
    review = load_review(
        layout,
        q["quality_receipt_sha256"],
        valuation=q["valuation_sha256"],
        trade_date=trade_date,
        valuation_at=_clock(v["as_of"]),
        as_of=_clock(q["as_of"]),
    )
    parsed = review.parse()
    tape_data, sources, available = display_data(layout.reports, market, market_sha, tape)
    quotes: dict[str, str] = next(
        (
            a["values"]
            for a in market["attempts"]
            if a["provider"] == "baostock_market" and not a["error"]
        ),
        {},
    )
    valuation = {r["observation"]["symbol"]: r for r in v["rows"]}
    if (
        sorted(r["symbol"] for r in q["rows"]) != sorted(market["main_board"])
        or len(valuation) != len(v["rows"])
        or set(valuation) != set(market["main_board"])
    ):
        raise ValueError("inconsistent monthly universe")
    rows = []
    for r in q["rows"]:
        code = r["symbol"]
        item = stock(r, valuation[code], parsed, trade_date, early=review.early)
        item.update(display_row(code, market, tape_data, quotes.get(code)))
        rows.append(item)
    return {
        "sample": False,
        "date": q["trade_date"],
        "asOf": q["as_of"],
        "valuationAsOf": q["valuation_as_of"],
        "marketAsOf": q["market"]["decision_time"],
        "tapeAsOf": available,
        "period": q["valuation_inputs"]["period_end"],
        "days": market["trading_days"],
        "status": q["status"],
        "warnings": q["warnings"],
        "policies": [v["policy"]["version"], q["policy"]["version"]],
        "sources": [
            _source(a)
            for a in (q["market_sources"] + q["valuation_inputs"]["sources"] + q["sources"])
        ]
        + sources,
        "refs": {
            "monthly-quality": quality,
            "quality-inputs": q["quality_receipt_sha256"],
            "monthly-valuation": q["valuation_sha256"],
            "annual-research": q["valuation_inputs"]["receipt_sha256"],
            "public-research": market_sha,
            **({"diagnosis-display": tape} if tape else {}),
        },
        "stocks": rows,
    }
