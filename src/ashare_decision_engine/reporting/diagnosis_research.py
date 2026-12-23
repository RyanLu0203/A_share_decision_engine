"""Optional, replayable chart/news evidence, independent from financial scoring."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ashare_decision_engine.features.diagnosis_candles import candles
from ashare_decision_engine.features.diagnosis_headlines import headlines
from ashare_decision_engine.features.diagnosis_prices import adjusted
from ashare_decision_engine.features.diagnosis_zones import evaluate_prices
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration.diagnosis_context import (
    load_attached_context,
    load_context,
)
from ashare_decision_engine.reporting.diagnosis_batch import projection
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout


def research(layout: LakeLayout, data: Row, symbol: str, digest: str, detail: Row | None) -> Row:
    return _derive(data, load_context(layout, data, symbol, digest), detail)


def _derive(data: Row, receipt: Row, detail: Row | None) -> Row:
    symbol, digest = receipt["symbol"], receipt["sha"]
    center = data["center"]
    row = center["rows"][symbol]
    stock = next(s for s in data["stocks"] if s["id"] == symbol)
    news = headlines(receipt, row.get("currentName") or stock["name"] or "", detail)
    market = center["market"]

    def instruments() -> Row:
        charts = candles(receipt, market, row)
        facts: Row = dict(candles=charts)
        if "extra" in receipt:
            prices = adjusted(receipt, charts["day"], market, row, detail)
            facts.update(prices=prices, zones=evaluate_prices(prices, market))
        return facts

    context = sha256_bytes(canonical_json_bytes((market, row, detail)))
    facts = projection(("technical", digest, context), instruments)
    return dict(
        symbol=symbol,
        day=receipt["day"],
        sha=digest,
        observed=receipt["observed"],
        attempts=receipt["attempts"],
        previews=receipt["previews"],
        news=news,
        **facts,
        **PERMISSIONS,
    )


def attach(layout: LakeLayout, data: Row, contexts: list[str], sentiments: list[str]) -> Row:
    """Derive from canonical receipts, never authorize supplied chart annotations or model labels."""
    if data["sample"] and (contexts or sentiments):
        raise ValueError("real context on a sample")
    if not contexts and not sentiments:
        return data
    attached: dict[str, Row] = {}
    for digest in contexts:
        receipt = load_attached_context(layout, data, digest)
        symbol = receipt["symbol"]
        if symbol in attached:
            raise ValueError("duplicate price history")
        detail = data["center"]["details"].get(symbol)
        attached[symbol] = _derive(data, receipt, detail)
    if sentiments:
        from ashare_decision_engine.orchestration import diagnosis_sentiment as tone

        for digest in sentiments:
            symbol = read_report(layout.reports, tone.GROUP, digest)["symbol"]
            if symbol not in attached or "sentiment" in attached[symbol]:
                raise ValueError("missing or duplicate headline context")
            attached[symbol]["sentiment"] = tone.replay_sentiment(
                layout, attached[symbol]["news"], digest
            )
    data["center"]["research"] = attached
    return data


def references(center: Row) -> Row:
    if not center.get("research"):
        return {}
    rows = list(center["research"].values())
    return dict(
        contexts=sorted(r["sha"] for r in rows),
        sentiments=sorted(r["sentiment"]["sha"] for r in rows if "sentiment" in r),
    )
