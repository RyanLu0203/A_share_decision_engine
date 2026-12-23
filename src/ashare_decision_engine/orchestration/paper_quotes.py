"""Point-in-time auction evidence. All fills and marking use unadjusted prices."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from statistics import median

from ashare_decision_engine.data.providers import diagnosis_context as charts
from ashare_decision_engine.data.providers import paper_prices as prices
from ashare_decision_engine.data.quote_review import check_scope
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.paper_account import RULES, Refused, rnd
from ashare_decision_engine.orchestration.diagnosis_market import Panel
from ashare_decision_engine.orchestration.quote_race import race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt

GROUP = "diagnosis-paper-quotes"
VERSION = "raw-auction.v1"


def fen(value: object) -> int:
    amount = Decimal(str(value)) * 100
    if not amount.is_finite() or amount != int(amount) or amount <= 0:
        raise Refused("交易价格单位不正确")
    return int(amount)


def _scope(symbol: str, day: date) -> None:
    check_scope(symbol, day, datetime.now(UTC))
    if not symbol.startswith(("600", "601", "603", "605", "000", "001", "002", "003")):
        raise Refused("模拟范围限沪深主板普通股")


def capture(root: Path, panel: Panel, symbol: str, emit: Callable[[Row], None]) -> str:
    day = date.fromisoformat(panel.day)
    _scope(symbol, day)
    attempts = []
    feeds: Row = {}
    first = False
    for a in race_quotes(
        tuple(prices.ENDPOINTS), symbol, day, timeout_seconds=14, fetch=prices.fetch
    ):
        source = a.provider
        note = dict(
            provider=source,
            endpoint=prices.ENDPOINTS[source],
            started=a.started_at.isoformat(),
            observed=a.observed_at.isoformat(),
            ms=a.elapsed_ms,
            error=a.error,
        )
        if not a.error:
            try:
                if source.endswith("_day"):
                    bars = json.loads(a.values["observations"])
                    more = json.loads(a.values["extra"])
                    charts.validate_extra(source, bars, more, day)
                    feeds[source] = dict(
                        quotes={b[0]: b[1:] for b in bars}, activity={b[0]: b[1:] for b in more}
                    )
                else:
                    feeds[source] = json.loads(a.values["data"])
            except (KeyError, TypeError, ValueError):
                note["error"] = "INVALID_RESPONSE"
        attempts.append(note)
        if source in feeds and not first and (q := feeds[source].get("quotes", {}).get(panel.day)):
            emit(dict(stage="PAPER_PREVIEW", symbol=symbol, source=note, raw=q, provisional=True))
            first = True
        else:
            emit(dict(stage="PAPER_SOURCE", symbol=symbol, source=note))
    record = dict(
        version=VERSION,
        symbol=symbol,
        panel=panel.digest,
        day=panel.day,
        attempts=attempts,
        feeds=feeds,
        observed=datetime.now(UTC).isoformat(),
        **PERMISSIONS,
    )
    return save_receipt(root, GROUP, record).stem


def load(root: Path, panel: Panel, symbol: str, digest: str) -> Row:
    record = read_report(root, GROUP, digest)
    _scope(symbol, date.fromisoformat(panel.day))
    if (
        record["version"] != VERSION
        or record["symbol"] != symbol
        or record["panel"] != panel.digest
        or record["day"] != panel.day
        or sorted(a["provider"] for a in record["attempts"]) != sorted(prices.ENDPOINTS)
        or set(record["feeds"]) != {a["provider"] for a in record["attempts"] if not a["error"]}
        or any(record.get(k) is not False for k in PERMISSIONS)
    ):
        raise Refused("模拟行情凭证与交易日不符")
    for a in record["attempts"]:
        if a["endpoint"] != prices.ENDPOINTS[a["provider"]] or not datetime.fromisoformat(
            panel.observed
        ) <= datetime.fromisoformat(a["started"]) <= datetime.fromisoformat(
            a["observed"]
        ) <= datetime.fromisoformat(record["observed"]) <= datetime.now(UTC):
            raise Refused("行情来源或时间校验失败")
    return record


def _distribution(
    feeds: Row, day: str, previous: str, marked: bool, prior: int, ref: int
) -> Row | None:
    a = feeds[prices.NATIVE]["actions"].get(day)
    b = feeds.get(prices.ACTIONS, {}).get("actions", {}).get(day)
    if not any((a, b, marked)):
        if ref != prior:
            raise Refused("前收与除权参考不符")
        return None
    if (
        not a
        or not b
        or not marked
        or a["record"] != previous
        or a["ex"] != day
        or any(a[k] != b[k] for k in ("ex", "record", "cash", "bonus"))
        or not a["notice"] <= previous
        or not b["notice"] <= previous
    ):
        raise Refused("除权标记、金额或日期未能交叉验证")
    cash = Decimal(a["cash"])
    bonus = Decimal(a["bonus"])
    if (
        cash < 0
        or bonus < 0
        or cash + bonus == 0
        or (cash and a["pay"] < day)
        or rnd((Decimal(prior) - 100 * cash) / (1 + bonus)) != ref
    ):
        raise Refused("除权除息参考价未通过核对")
    return dict(a)


def bar(panel: Panel, record: Row, previous: str, day: str) -> Row:
    """Check the agreed panel, all three OHLCs and any change to the reference price."""
    feeds = record["feeds"]
    sym = record["symbol"]
    if (
        previous not in panel.days
        or day not in panel.days
        or panel.days.index(previous) + 1 != panel.days.index(day)
    ):
        raise Refused("缺少相邻交易日证据")
    if not {prices.NATIVE, "sina_day", "tencent_day"} <= feeds.keys():
        raise Refused("模拟需要 BaoStock、新浪与腾讯的原始行情")
    native = feeds[prices.NATIVE]["quotes"]
    b = native.get(day)
    older = native.get(previous)
    if not b or not older:
        raise Refused(f"{day} 缺少交易状态或原始行情")
    prior = fen(older["ohlc"][3])
    ref = fen(b["pre"])
    bars = [feeds[k]["quotes"].get(day) for k in ("tencent_day", "sina_day")]
    anchor = panel.prices[day].get(sym, [None])[0]
    if b["halt"]:
        if (
            b["shares"]
            or Decimal(b["amount"])
            or any(bars)
            or (anchor and fen(anchor) != prior)
            or ref != prior
            or any(day in x.get("actions", {}) for x in feeds.values())
        ):
            raise Refused("停牌状态、收盘价或权益变动不一致")
        return dict(
            prior=prior,
            open=prior,
            close=prior,
            halt=True,
            ordinary=False,
            action=None,
            liquidity=None,
        )
    o, h, low, c = [fen(x) for x in b["ohlc"]]
    if (
        not anchor
        or fen(anchor) != c
        or not 0 < low <= min(o, c) <= max(o, c) <= h
        or any(not v or [fen(x) for x in v] != [o, h, low, c] for v in bars)
    ):
        raise Refused(f"{day} 原始行情缺失或跨源不符")
    qq = feeds["tencent_day"]["activity"].get(day)
    sina = feeds["sina_day"]["activity"].get(day)
    if (
        not qq
        or not sina
        or not qq[1]
        or not b["shares"]
        or b["shares"] != sina[0]
        or abs(qq[0] - sina[0]) > 100
        or abs(Decimal(b["amount"]) - Decimal(str(qq[1]))) > 10000
    ):
        raise Refused("量额口径不一致")
    action = _distribution(feeds, day, previous, qq[2], prior, ref)
    limit = max(1, rnd(Decimal(ref) * RULES["limitPct"] / 100))
    ceiling = ref + limit
    floor = max(1, ref - limit)
    history = sorted(d for d in native if d <= day)
    amounts = [Decimal(native[d]["amount"]) for d in history[-20:]]
    ordinary = not b["risk"] and len(history) > 5 and floor <= o <= ceiling
    return dict(
        prior=prior,
        open=o,
        close=c,
        halt=False,
        ordinary=ordinary,
        action=action,
        floor=floor,
        ceiling=ceiling,
        liquidity=rnd(100 * median(amounts)) if len(amounts) == 20 else None,
    )
