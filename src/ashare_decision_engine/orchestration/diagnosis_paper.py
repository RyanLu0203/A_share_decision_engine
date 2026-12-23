"""Simulation only. Accept quantities and notes from the operator, never prices or verdicts."""

# ruff: noqa: RUF001
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.features import paper_account as book
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import paper_quotes
from ashare_decision_engine.reporting import (
    diagnosis_center,
    diagnosis_diary,
    diagnosis_opinions,
    paper_ledger,
)
from ashare_decision_engine.reporting.diagnosis_evidence import Row, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.layout import LakeLayout

GROUP = "diagnosis-paper-reviews"
FIELDS = {
    "CREATE": {"cash"},
    "WATCH": {"symbol", "note"},
    "REMOVE": {"symbol"},
    "NOTE": {"note"},
    "BUY": {"symbol", "qty", "note", "opinion"},
    "SELL": {"symbol", "qty", "note"},
    "CANCEL": {"symbol"},
}


def _check(x: Row) -> None:
    kind = x["kind"]
    if (
        kind not in FIELDS
        or set(x) != FIELDS[kind] | {"kind"}
        or not isinstance(x.get("note", ""), str)
        or len(x.get("note", "")) > 300
        or any(ord(c) < 32 for c in x.get("note", ""))
    ):
        raise book.Refused("仅填写模拟数量和 300 字以内的单行记录")
    if kind == "BUY":
        require_sha256(x["opinion"], field_name="bound opinion")


def _instruction(
    layout: LakeLayout, base: Row, bundle: str, prior: Row | None, command: Row, at: str
) -> Row:
    _check(command)
    center = base["center"]
    day = center["market"]["day"]
    if base["sample"] or not datetime.fromisoformat(center["observed"]) <= datetime.fromisoformat(
        at
    ):
        raise book.Refused("请先完成真实公开数据核对")
    event = dict(**command, bundle=bundle, at=at, day=day)
    kind = command["kind"]
    if kind in ("CREATE", "NOTE", "CANCEL", "REMOVE"):
        return event
    sym = command["symbol"]
    if kind == "SELL":
        position = (prior or {}).get("positions", {}).get(sym)
        if not position:
            raise book.Refused("未持有此股票")
        return dict(
            **event,
            prior=position["mark"],
            liquidity=position.get("liquidity", 0),
            opinion=position["opinion"],
        )
    stock = next((s for s in base["stocks"] if s["id"] == sym), None)
    if not stock or sym not in center["rows"]:
        raise book.Refused("该股不在本期样本内")
    row = center["rows"][sym]
    event.update(name=row.get("currentName") or stock["name"], industry=stock["industry"])
    if kind == "WATCH":
        return dict(**event, close=row["close"], state=center["reports"][sym]["state"])
    paper_quotes._scope(sym, date.fromisoformat(day))
    opinion = diagnosis_opinions.replay(layout, command["opinion"], base=base)
    result = opinion["result"]
    report = opinion.get("confirmedReport", {})
    if (
        opinion["symbol"] != sym
        or opinion["bundle"] != bundle
        or opinion["day"] != day
        or datetime.fromisoformat(opinion["observed"]) > datetime.fromisoformat(at)
        or result["state"] != "PAPER"
        or result["veto"]
        or result["gaps"]
        or report.get("state") != "PAPER"
        or not opinion.get("context")
        or row["suspended"]
        or row["riskLabel"]
        or opinion.get("confirmation", {}).get("status") not in ("DIRECT", "CONFIRMED")
    ):
        raise book.Refused("当日诊断尚未通过模拟建仓条件或存在风险否决")
    liquidity = book.rnd(Decimal(str(report["activity"]["medianAmount"])) * 100)
    return dict(
        **event, state=result["state"], prior=paper_quotes.fen(row["close"]), liquidity=liquidity
    )


def submit(
    layout: LakeLayout,
    seed: str,
    bundle: str,
    data: Row,
    tip: str,
    command: Row,
    *,
    latest: Row | None = None,
) -> Row:
    account = paper_ledger.read(layout.reports, seed)
    now = datetime.now(UTC)
    if data["center"]["through"] != market.last_cutoff(now).isoformat():
        raise book.Refused("先刷新至最近已结束的交易日")
    if tip != account.tip:
        raise book.Refused("账户已变化，请刷新")
    _check(command)
    if command["kind"] == "BUY":
        sym = command["symbol"]
        # A previously saved, more permissive assessment cannot bypass a later conflict.
        opinion = next(
            (x for x in diagnosis_opinions.history(layout, sym) if x["bundle"] == bundle), None
        )
        workbench = data.get("workbench", {})
        curve = workbench.get("curve") or {}
        if (
            not opinion
            or not workbench.get("fresh", False)
            or curve.get("conflicts")
            or opinion.get("confirmation", {}).get("orders", {}).get("sha")
            != workbench.get("orders", {}).get(sym, {}).get("sha")
            or opinion.get("yieldCheck") != curve.get("sha")
            or (
                curve
                and opinion.get("yieldHistory") != (workbench.get("continuity") or {}).get("sha")
            )
            or opinion.get("dossier", {}).get("enterprise")
            != (workbench.get("enterprise") or {}).get("sha")
            or opinion["sha"] != command["opinion"]
            or (latest and any(latest[k] != opinion[k] for k in ("detail", "context")))
        ):
            raise book.Refused("请先保存与当前页面一致的最新研究结论")
    event = _instruction(layout, data, bundle, account.state, command, now.isoformat())
    account.append(event, tip)
    return account.review()


def _record(
    panel: market.Panel,
    previous: str,
    day: str,
    bundle: str,
    receipts: dict[str, Row],
    symbols: set[str],
    at: str,
) -> Row:
    if (
        previous not in panel.days
        or day not in panel.days
        or panel.days.index(day) != panel.days.index(previous) + 1
    ):
        raise book.Refused("缺少连续交易日")
    if datetime.fromisoformat(panel.observed) > datetime.fromisoformat(at):
        raise book.Refused("未取得当日行情")
    bars = {}
    hashes = {}
    for sym in sorted(symbols):
        record = receipts[sym]
        if datetime.fromisoformat(record["observed"]) > datetime.fromisoformat(at):
            raise book.Refused("结算凭证晚于记账时间")
        bars[sym] = paper_quotes.bar(panel, record, previous, day)
        hashes[sym] = record["sha"]
    return dict(
        at=at,
        kind="CLOSE",
        day=day,
        previous=previous,
        panel=panel.digest,
        bundle=bundle,
        receipts=hashes,
        bars=bars,
    )


def _symbols(state: Row) -> set[str]:
    return set(state["positions"]) | set(state["pending"])


def _settle_window(
    root: Path,
    ledger: paper_ledger.Ledger,
    panel: market.Panel,
    bundle: str,
    emit: Callable[[Row], None],
    attempts: list[Row],
) -> None:
    state = ledger.state
    if not state or state["day"] not in panel.days:
        raise book.Refused("账户日期超出可核对窗口，保留上次净值")
    receipts = {}
    for sym in sorted(_symbols(state)):
        sha = paper_quotes.capture(root, panel, sym, emit)
        row = paper_quotes.load(root, panel, sym, sha)
        receipts[sym] = {**row, "sha": sha}
        attempts.append(dict(symbol=sym, sha=sha, panel=panel.digest, sources=row["attempts"]))
    for day in panel.days[panel.days.index(state["day"]) + 1 :]:
        if not ledger.state:
            raise book.Refused("账户不存在")
        previous = ledger.state["day"]
        event = _record(
            panel,
            previous,
            day,
            bundle,
            receipts,
            _symbols(ledger.state),
            datetime.now(UTC).isoformat(),
        )
        ledger.append(event, ledger.tip)


def settle(
    layout: LakeLayout,
    seed: str,
    bundle: str,
    data: Row,
    emit: Callable[[Row], None] = lambda _: None,
) -> Row:
    """Manually invoked close processing, including missed sessions. A failure never drops a day."""
    ledger = paper_ledger.read(layout.reports, seed)
    day = data["center"]["market"]["day"]
    if data["sample"]:
        raise book.Refused("演示数据不可记账")
    if not ledger.state or ledger.state["day"] == day:
        return dict(status="EMPTY" if not ledger.state else "CURRENT", day=day)
    report: Row = dict(
        started=datetime.now(UTC).isoformat(),
        before=ledger.tip,
        seed=seed,
        bundle=bundle,
        day=day,
        attempts=[],
        error=None,
        **PERMISSIONS,
    )
    try:
        # Bridge older windows only with a verified intervening archive.
        panel = market.load_panel(layout.reports, data["center"]["panel"])
        if ledger.state["day"] < panel.days[0]:
            choices = sorted(
                (
                    a
                    for a in diagnosis_diary.history(layout, seed)
                    if not a["error"] and a["day"] < day
                ),
                key=lambda a: a["day"],
            )
            for entry in choices:
                if ledger.state["day"] >= panel.days[0]:
                    break
                if entry["day"] <= ledger.state["day"]:
                    continue
                meta = diagnosis_center.restore(layout, entry["bundle"])
                prior = market.load_panel(layout.reports, meta["center"]["panel"])
                _settle_window(
                    layout.reports, ledger, prior, entry["bundle"], emit, report["attempts"]
                )
        _settle_window(layout.reports, ledger, panel, bundle, emit, report["attempts"])
    except book.Refused as exc:
        report["error"] = str(exc)
    except Exception:
        report["error"] = "行情或账本未通过校验，暂停结算"
    report.update(
        through=ledger.state["day"],
        finished=datetime.now(UTC).isoformat(),
        after=ledger.tip,
        status="BLOCKED" if report["error"] else "CURRENT",
    )
    return {**report, "sha": save_receipt(layout.reports, GROUP, report).stem}


def replay(layout: LakeLayout, seed: str) -> Row:
    """Full offline provenance check, including the exact assessment used for every addition."""
    ledger = paper_ledger.read(layout.reports, seed)
    state: Row | None = None
    cached: Row = {}
    lineage = {seed} | {
        a["bundle"] for a in diagnosis_diary.history(layout, seed) if not a["error"]
    }
    previous = ""
    data: Row = {}
    panel: market.Panel | None = None
    for e in ledger.entries:
        event = e["event"]
        key = event["bundle"]
        if key not in lineage:
            raise book.Refused("模拟结论来自另一条研究记录")
        if key != previous:
            data = diagnosis_center.restore(layout, key, replay=True)
            panel = None
            previous = key
        if event["kind"] == "CLOSE":
            if not state:
                raise book.Refused("缺少账户起点")
            if panel is None:
                panel = market.load_panel(layout.reports, data["center"]["panel"])
            records = {}
            for sym, sha in event["receipts"].items():
                if sha not in cached:
                    cached[sha] = paper_quotes.load(layout.reports, panel, sym, sha)
                if cached[sha]["symbol"] != sym or cached[sha]["panel"] != panel.digest:
                    raise book.Refused("行情凭证与持仓不符")
                records[sym] = {**cached[sha], "sha": sha}
            expected = _record(
                panel, state["day"], event["day"], key, records, _symbols(state), event["at"]
            )
        else:
            cmd = {k: event[k] for k in FIELDS[event["kind"]] | {"kind"}}
            expected = _instruction(layout, data, key, state, cmd, event["at"])
        if event != expected:
            raise book.Refused("模拟账本与原始证据不符")
        state = e["state"]
    return ledger.review()
