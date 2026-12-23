"""Dated, extractive sentiment evidence. Missing, repeated or stale coverage has no direction."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time
from typing import Any

from ashare_decision_engine.backtest.validation_plan import ZONE, deadline
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
SOURCES = {"公告索引", "证券媒体署名"}


def candidates(history: list[Row], signal: Row, opening: str, as_of: datetime) -> dict[str, str]:
    """Fix the first model-backed opinion per symbol, ignoring outcomes, reruns and late work."""
    result: dict[str, str] = {}
    start = datetime.combine(date.fromisoformat(signal["day"]), time(15, 30), ZONE)
    for r in sorted(history, key=lambda r: (datetime.fromisoformat(r["observed"]), r["sha"])):
        at = datetime.fromisoformat(r["observed"])
        if (
            r["symbol"] in signal["stocks"]
            and r["eventReceipt"]
            and r["panel"] == signal["panel"]
            and r["day"] == signal["day"]
            and r["month"] == signal["formation"]
            and start <= at <= as_of
            and at < deadline(opening)
        ):
            result.setdefault(r["symbol"], r["sha"])
    return result


def _keys(symbol: str, article: Row) -> set[str]:
    title = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", article["title"]).casefold())
    links = [article["url"], *(a["url"] for a in article.get("also", []))]
    return {sha256_bytes((symbol + " " + t).encode()) for t in [title, *links] if t}


def evaluate(signal: Row, opinion: Row, model: Row, articles: list[Row], seen: set[str]) -> Row:
    """Inspect novelty before observing performance. Never modify a positive position size."""
    symbol = opinion["symbol"]
    start = datetime.combine(date.fromisoformat(signal["day"]), time(15, 30), ZONE)
    done = datetime.fromisoformat(model["completed"])
    if (
        opinion["eventReceipt"] != model["sha"]
        or model["symbol"] != symbol
        or done > datetime.fromisoformat(opinion["observed"])
        or opinion["result"]["newsWeight"] != 0
        or model["weight"] != 0
        or opinion["eventLabels"] != [g["label"] for g in model["groups"]]
    ):
        raise ValueError("unverified model clock or event labels")
    result: Row = dict(
        opinion=opinion["sha"],
        receipt=model["sha"],
        observed=opinion["observed"],
        model=model["model"],
        completed=model["completed"],
        events=[],
        pause=False,
        direction=None,
        keys=[],
    )
    if done < start:
        return {**result, "status": "STALE"}
    if model["sha"] in seen:
        return {**result, "status": "REPEATED"}
    keys = {model["sha"]}
    counts = {"正向": 0, "负向": 0, "中性": 0}
    allowed = opinion["result"]["state"] in {"WAIT", "PAPER", "WATCH"}
    for g in model["groups"]:
        items = [articles[i - 1] for i in g["references"]]
        fingerprints = set().union(*(_keys(symbol, r) for r in items))
        first = min(t["time"][:10] for t in items)
        if any(t["time"][:10] > signal["day"] for t in items):
            raise ValueError("future news date")
        if fingerprints & (keys | seen):
            status = "REPEATED"
        elif first < signal["newsSince"] or g["novelty"] == "背景":
            status = "OLD"
        elif not allowed:
            status = "RISK"
        elif g["label"] not in counts or g["novelty"] == "待核实":
            status = "UNCERTAIN"
        else:
            counts[g["label"]] += 1
            status = "OBSERVED"
        keys.update(fingerprints)
        pause = (
            status == "OBSERVED"
            and g["label"] == "负向"
            and g["source"] in SOURCES
            and g["novelty"] == "新增披露"
            and g["importance"] == "可能重大"
        )
        result["events"].append(
            dict(
                status=status,
                source=g["source"],
                label=g["label"],
                novelty=g["novelty"],
                importance=g["importance"],
                first=first,
                pause=pause,
            )
        )
        result["pause"] |= pause
    result["keys"] = sorted(keys)
    net = counts["正向"] - counts["负向"]
    if sum(counts.values()):
        return {**result, "status": "OBSERVED", "direction": (net > 0) - (net < 0)}
    return {**result, "status": "INELIGIBLE"}
