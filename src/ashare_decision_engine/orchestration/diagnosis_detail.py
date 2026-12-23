"""Enrich one query with the existing stock review plus dated flow and margin context."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from functools import partial

from ashare_decision_engine.data.providers import public_activity, public_quotes
from ashare_decision_engine.data.quote_review import TIMEOUT_SECONDS, review_quotes
from ashare_decision_engine.data.research_review import source_groups, validate_projection
from ashare_decision_engine.orchestration import public_research
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.public_research import load_research, save_research

EXTRA = "diagnosis-detail"
VERSION = "diagnosis-detail.v1"
_LAGS = {"margin_previous": -2, "margin_prior": -5}


def _source(symbol: str) -> str:
    return "sse_margin" if symbol.endswith(".SH") else "szse_margin"


def _fetch(provider: str, symbol: str, day: date, *, days: tuple[str, ...]) -> dict[str, str]:
    if provider in _LAGS:
        return public_activity.fetch_activity(
            _source(symbol), symbol, date.fromisoformat(days[_LAGS[provider]])
        )
    if provider in ("baostock", "eastmoney"):
        fetch = (
            public_quotes.baostock_window
            if provider == "baostock"
            else public_quotes.eastmoney_window
        )
        bars = fetch(symbol, days)
        return {**bars[days[-1]], "_daily": json.dumps(bars, sort_keys=True)}
    if provider == "eastmoney_flow":
        window = public_activity.flow_window(symbol, days[-5:])
        return {**window[days[-1]], "_daily": json.dumps(window, sort_keys=True)}
    return public_research._fetch(provider, symbol, day)


def _observations(symbol: str, days: tuple[str, ...], supplement: Row) -> Iterator[QuoteAttempt]:
    args = (*source_groups(symbol), *_LAGS)
    for attempt in race_quotes(
        args,
        symbol,
        date.fromisoformat(days[-1]),
        timeout_seconds=TIMEOUT_SECONDS,
        fetch=partial(_fetch, days=days),
    ):
        if attempt.provider in _LAGS:
            when = days[_LAGS[attempt.provider]]
            provider = _source(symbol)
            if not attempt.error:
                try:
                    validate_projection(
                        provider, attempt.values, date.fromisoformat(when), attempt.started_at
                    )
                except (ValueError, TypeError, ArithmeticError, KeyError):
                    attempt = replace(attempt, error="INVALID_VALUES", values={})
            supplement["margin"][when] = dict(
                provider=provider,
                endpoint=public_activity.ENDPOINTS[provider],
                values=attempt.values,
                error=attempt.error,
                started=attempt.started_at.isoformat(),
                observed=attempt.observed_at.isoformat(),
            )
            continue
        if (
            attempt.provider in {"baostock", "eastmoney_flow"}
            or (attempt.provider == "eastmoney" and "_daily" in attempt.values)
        ) and not attempt.error:
            values = attempt.values.copy()
            try:
                window = json.loads(values.pop("_daily"))
                scope = days[-5:] if attempt.provider == "eastmoney_flow" else days
                if (
                    not isinstance(window, dict)
                    or not window.keys() <= set(scope)
                    or window[days[-1]] != values
                ):
                    raise ValueError("invalid flow scope")
                for day, fields in window.items():
                    validate_projection(
                        attempt.provider, fields, date.fromisoformat(day), attempt.started_at
                    )
                supplement[
                    {"baostock": "bars", "eastmoney": "marketBars", "eastmoney_flow": "flow"}[
                        attempt.provider
                    ]
                ] = window
                attempt = replace(attempt, values=values)
            except (ValueError, TypeError, KeyError, ArithmeticError):
                attempt = replace(attempt, error="INVALID_VALUES", values={})
        yield attempt


def detail_events(layout: LakeLayout, symbol: str, sessions: list[str]) -> Iterator[Row]:
    days = tuple(sessions[-20:])
    if len(days) != 20 or tuple(sorted(set(days))) != days:
        raise ValueError("twenty exact sessions required")
    extra: Row = {
        "version": VERSION,
        "days": list(days),
        "symbol": symbol,
        "margin": {},
        "flow": {},
        "bars": {},
        "policy_use_authorized": False,
    }
    start = datetime.now(UTC)
    for item in public_research.stream_review(
        symbol, date.fromisoformat(days[-1]), start, _observations(symbol, days, extra)
    ):
        if item["stage"] == "STARTED":
            yield {
                **item,
                "prior_margin_days": [days[i] for i in _LAGS.values()],
                "flow_days": list(days[-5:]),
                "bar_days": list(days),
            }
        elif item["stage"] == "PREVIEW":
            yield item
        else:
            if "marketBars" in extra:
                extra["version"] = "diagnosis-detail.v2"
            extra["stock"] = save_research(layout, item)
            digest = save_receipt(layout.reports, EXTRA, extra).stem
            yield {
                "stage": "FINAL",
                "detail": load_detail(layout, digest, days=list(days), symbol=symbol),
            }


def load_detail(layout: LakeLayout, digest: str, *, days: list[str], symbol: str) -> Row:
    receipt = read_report(layout.reports, EXTRA, digest)
    if (
        receipt["version"] != ("diagnosis-detail.v2" if "marketBars" in receipt else VERSION)
        or len(days) != 20
        or days != sorted(set(days))
        or receipt["symbol"] != symbol
        or receipt["days"] != days
    ):
        raise ValueError("stock or day mismatch")
    raw = load_research(layout, receipt["stock"])
    if raw["kind"] != "stock" or raw["symbol"] != symbol or raw["trade_date"] != days[-1]:
        raise ValueError("mixed stock observations")
    windows = [("flow", "eastmoney_flow", 5), ("bars", "baostock", 20)]
    if "marketBars" in receipt:
        windows.append(("marketBars", "eastmoney", 20))
    for name, source, period in windows:
        history = receipt[name]
        obs = next(a for a in raw["attempts"] if a["provider"] == source)
        if (
            not isinstance(history, dict)
            or not history.keys() <= set(days[-period:])
            or (bool(history) != (obs["error"] is None))
            or (history and history.get(days[-1]) != obs["values"])
        ):
            raise ValueError("history binding failed")
        for day, fields in history.items():
            validate_projection(
                source, fields, date.fromisoformat(day), datetime.fromisoformat(obs["started_at"])
            )
    margins = receipt["margin"]
    if set(margins) != {days[i] for i in _LAGS.values()}:
        raise ValueError("margin window mismatch")
    provider = _source(symbol)
    for day, a in margins.items():
        start, end = datetime.fromisoformat(a["started"]), datetime.fromisoformat(a["observed"])
        if (
            a["provider"] != provider
            or a["endpoint"] != public_activity.ENDPOINTS[provider]
            or not datetime.fromisoformat(raw["started_at"])
            <= start
            <= end
            <= datetime.fromisoformat(raw["decision_time"])
            or (a["error"] is not None and (a["error"] not in SOURCE_ERRORS or a["values"] != {}))
        ):
            raise ValueError("invalid margin observation")
        if not a["error"]:
            validate_projection(provider, a["values"], date.fromisoformat(day), start)
    return {
        **{
            k: raw[k]
            for k in (
                "symbol",
                "trade_date",
                "decision_time",
                "fields",
                "missing",
                "disclosures",
                "conflicts",
                "status",
                "quote_status",
                "policy",
                "previews",
                "replaced",
                "filled",
                "withheld",
            )
        },
        "attempts": [{k: v for k, v in a.items() if k != "values"} for a in raw["attempts"]],
        "days": days,
        "margin": margins,
        "flow": receipt["flow"],
        **reconcile_history(receipt),
        "stock": receipt["stock"],
        "sha": digest,
    }


def reconcile_history(receipt: Row) -> Row:
    """Rank each dated bar using the same tolerance as the EOD quote. Keep legacy bytes."""
    if "marketBars" not in receipt:
        return {"bars": receipt["bars"]}
    bars: Row = {}
    selected: Row = {}
    disputes: Row = {}
    for day in receipt["days"]:
        quotes = {
            src: receipt[key][day]
            for src, key in (("eastmoney", "marketBars"), ("baostock", "bars"))
            if day in receipt[key]
        }
        if not quotes:
            continue
        result = review_quotes(quotes)
        if result["conflicts"] or result["missing"]:
            disputes[day] = sorted(set(result["conflicts"]) | set(result["missing"]))
            continue
        selected[day] = {k: v["provider"] for k, v in result["fields"].items()}
        bars[day] = {k: v["value"] for k, v in result["fields"].items()}
    return dict(bars=bars, barSources=selected, barConflicts=disputes)
