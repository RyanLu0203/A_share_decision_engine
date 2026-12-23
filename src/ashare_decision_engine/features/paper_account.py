"""Independent, local simulation. Currency is integer fen, quantity is whole shares.

No strategy generates an instruction. A single explicit instruction expires after the next
auction. Only prior liquidity and auction prices enter feasibility. Marks follow all fills.
"""

# ruff: noqa: RUF001
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row

ZONE = ZoneInfo("Asia/Shanghai")
RULES: Row = dict(
    version="paper-open.v2.0",
    lot=100,
    maxHoldings=8,
    maxSingle=20,
    maxIndustry=30,
    gross=90,
    commissionBps=3,
    minimumFen=500,
    transferBps="0.1",
    stampSellBps=5,
    slippageBps=5,
    liquidityBps=10,
    limitPct=10,
    cutoff="09:15",
    oldestDays=12,
    cashDividend="gross-on-pay-date",
    sellOdd="exit-only",
    basis="average-including-costs",
)


class Refused(ValueError):
    """Short, public explanation safe to show locally."""


def rnd(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def charges(value: int, sell: bool) -> Row:
    def fee(k: str) -> int:
        return rnd(Decimal(value) * Decimal(RULES[k]) / 10000)

    parts = dict(
        commission=max(RULES["minimumFen"], fee("commissionBps")),
        transfer=fee("transferBps"),
        stamp=fee("stampSellBps") if sell else 0,
        slip=fee("slippageBps"),
    )
    return {**parts, "total": sum(parts.values())}


def _init(x: Row) -> Row:
    cash = x["cash"]
    if type(cash) is not int or not 100000 <= cash <= 10**10:
        raise Refused("模拟本金须为 1,000 至 1 亿元")
    return dict(
        start=x["day"],
        day=x["day"],
        initial=cash,
        cash=cash,
        positions={},
        pending={},
        watch={},
        due=[],
        realized=0,
        income=0,
        expenses=0,
        peak=cash,
        maxDD=0,
        **PERMISSIONS,
    )


def _window(x: Row) -> None:
    now = datetime.fromisoformat(x["at"])
    if now.utcoffset() is None:
        raise Refused("缺少操作时区")
    local = now.astimezone(ZONE)
    if local.weekday() < 5 and time(9, 15) <= local.time() < time(15, 30):
        raise Refused("模拟指令限收盘更新后至下一交易日 09:15 前登记和撤销")
    age = (local.date() - date.fromisoformat(x["day"])).days
    if not 0 <= age <= RULES["oldestDays"] or (age == 0 and local.time() < time(15, 30)):
        raise Refused("行情已过期或尚未收盘，先更新数据")


def _add_limit(state: Row, order: Row, px: int, prices: dict[str, int]) -> str | None:
    positions = state["positions"]
    symbol = order["symbol"]
    if symbol not in positions and len(positions) >= RULES["maxHoldings"]:
        return "持仓数量上限"
    if symbol in positions and positions[symbol]["industry"] != order["industry"]:
        return "持仓行业发生变化，先复核行业敞口"
    gross = px * order["qty"]
    needed = gross + charges(gross, False)["total"]
    if needed > state["cash"]:
        return "现金不足"
    values = {k: p["qty"] * prices[k] for k, p in positions.items()}
    # Do not use the closing mark of the execution day to make an opening decision.
    nav = state["cash"] + sum(values.values()) - needed + gross
    sector = sum(v for k, v in values.items() if positions[k]["industry"] == order["industry"])
    for existing, key, label in (
        (values.get(symbol, 0), "maxSingle", "单股"),
        (sector, "maxIndustry", "行业"),
        (sum(values.values()), "gross", "总"),
    ):
        if (existing + gross) * 100 > nav * RULES[key]:
            return f"{label}仓位上限 {RULES[key]}%"
    return None


def _instruction(state: Row, x: Row) -> None:
    _window(x)
    sym = x["symbol"]
    qty = x["qty"]
    if sym in state["pending"] or len(state["pending"]) >= RULES["maxHoldings"]:
        raise Refused("已有同股指令或待处理数量超限")
    if type(qty) is not int or not 0 < qty <= 10**8:
        raise Refused("股数须为正整数")
    old = state["positions"].get(sym, {}).get("qty", 0)
    if x["kind"] == "BUY":
        if x.get("state") != "PAPER" or not x.get("opinion") or not x.get("industry"):
            raise Refused("仅接受当前证据通过风控的模拟观察标的")
        if qty % RULES["lot"]:
            raise Refused("买入股数须为 100 的整数倍")
        marks = {k: p["mark"] for k, p in state["positions"].items()}
        reason = _add_limit(state, x, x["prior"], marks)
        if reason:
            raise Refused(reason)
    elif qty > old or (qty != old and qty % RULES["lot"]):
        raise Refused("可减持整手或一次退出全部余股，禁止卖空")
    if (
        type(x["liquidity"]) is not int
        or x["liquidity"] <= 0
        or x["prior"] <= 0
        or qty * x["prior"] * 10000 > x["liquidity"] * RULES["liquidityBps"]
    ):
        raise Refused("前二十日成交额不足或超过流动性限制")
    state["pending"][sym] = x


def _auction(state: Row, order: Row, bar: Row, prices: dict[str, int], day: str) -> Row:
    sym = order["symbol"]
    sell = order["kind"] == "SELL"
    px = bar["open"]
    q = order["qty"]
    if bar["prior"] != order["prior"]:
        raise Refused("指令参考收盘价与交易所行情不一致")
    value = q * px
    local = datetime.fromisoformat(order["at"]).astimezone(ZONE)
    reason = None
    if local >= datetime.combine(date.fromisoformat(day), time(9, 15), ZONE):
        raise Refused("模拟指令晚于对应集合竞价截止点")
    if (date.fromisoformat(day) - local.date()).days > RULES["oldestDays"]:
        reason = "指令已过期"
    elif bar["halt"]:
        reason = "确认停牌"
    elif bar.get("action"):
        reason = "除权日旧股数指令失效"
    elif not bar["ordinary"]:
        reason = "交易状态或涨跌幅规则需另核"
    elif (sell and px <= bar["floor"]) or (not sell and px >= bar["ceiling"]):
        reason = "开盘触及不利涨跌停"
    elif value * 10000 > order["liquidity"] * RULES["liquidityBps"]:
        reason = "超过流动性限制"
    elif not sell:
        reason = _add_limit(state, order, px, prices)
    fill = dict(
        day=day,
        symbol=sym,
        side=order["kind"],
        requested=q,
        qty=0,
        price=None,
        reason=reason,
        opinion=order.get("opinion"),
        note=order["note"],
        cost=None,
        realized=0,
    )
    if reason:
        return fill
    positions = state["positions"]
    cost = charges(value, sell)
    fee = cost["total"]
    if sell:
        pos = positions[sym]
        if pos["lastBuy"] >= day or not 0 < q <= pos["qty"]:
            raise Refused("持仓不足或当日买入不可卖出")
        basis = rnd(Decimal(pos["basis"]) * q / pos["qty"])
        pos["basis"] -= basis
        pos["qty"] -= q
        if not pos["qty"]:
            del positions[sym]
        state["cash"] += value - fee
        fill["realized"] = value - fee - basis
        state["realized"] += fill["realized"]
    else:
        pos = positions.setdefault(
            sym, dict(name=order["name"], industry=order["industry"], qty=0, basis=0, opened=day)
        )
        pos.update(lastBuy=day, opinion=order["opinion"], note=order["note"])
        pos["basis"] += value + fee
        pos["qty"] += q
        state["cash"] -= value + fee
    state["expenses"] += fee
    fill.update(qty=q, price=px, cost=cost)
    return fill


def _distribution(state: Row, sym: str, a: Row, day: str) -> Row:
    p = state["positions"][sym]
    units = p["qty"]
    cash = rnd(Decimal(a["cash"]) * units * 100)
    shares = Decimal(a["bonus"]) * units
    if (
        shares != int(shares)
        or (shares and a["listing"] != day)
        or (cash and a["pay"] < day)
        or a["record"] != state["day"]
    ):
        raise Refused("权益登记、零股或新股上市日待核，结算暂停")
    if cash:
        state["due"].append(dict(symbol=sym, amount=cash, pay=a["pay"]))
        state["income"] += cash
    p["qty"] += int(shares)
    return dict(symbol=sym, record=a["record"], ex=day, bonus=int(shares), gross=cash, pay=a["pay"])


def _settle(state: Row, x: Row) -> Row:
    day = x["day"]
    bars = x["bars"]
    if (
        day <= state["day"]
        or x["previous"] != state["day"]
        or set(bars) != set(state["positions"]) | set(state["pending"])
    ):
        raise Refused("交易日不连续或缺少持仓行情")
    actions = []
    for sym, p in sorted(state["positions"].items()):
        b = bars[sym]
        if p["mark"] != b["prior"]:
            raise Refused("前收盘与持仓记录冲突")
        if b.get("action"):
            actions.append(_distribution(state, sym, b["action"], day))
    prices = {k: b["open"] for k, b in bars.items()}
    orders = sorted(
        state["pending"].values(), key=lambda o: (o["kind"] != "SELL", o["at"], o["symbol"])
    )
    fills = [_auction(state, o, bars[o["symbol"]], prices, day) for o in orders]
    state["pending"].clear()
    for sym, pos in state["positions"].items():
        pos["mark"] = bars[sym]["close"]
        pos["halt"] = bars[sym]["halt"]
        if bars[sym].get("liquidity"):
            pos["liquidity"] = bars[sym]["liquidity"]
    paid = [r for r in state["due"] if r["pay"] <= day]
    state["cash"] += sum(r["amount"] for r in paid)
    state["due"] = [r for r in state["due"] if r["pay"] > day]
    state["day"] = day
    return dict(fills=fills, actions=actions, paid=paid)


def snapshot(state: Row) -> Row:
    assets = sum(p["qty"] * p["mark"] for p in state["positions"].values())
    accrual = sum(r["amount"] for r in state["due"])
    nav = state["cash"] + assets + accrual
    unrealized = assets - sum(p["basis"] for p in state["positions"].values())
    if (
        nav != state["initial"] + state["realized"] + unrealized + state["income"]
        or state["cash"] < 0
    ):
        raise Refused("模拟账务勾稽未通过")
    dd = 1 - nav / max(state["peak"], nav)
    return dict(
        day=state["day"],
        nav=nav,
        cash=state["cash"],
        assets=assets,
        receivable=accrual,
        realized=state["realized"],
        income=state["income"],
        unrealized=unrealized,
        expenses=state["expenses"],
        drawdown=dd,
        maxDD=max(state["maxDD"], dd),
        change=nav / state["initial"] - 1,
    )


def step(prior: Row | None, x: Row) -> tuple[Row, Row]:
    """Fold a single trusted event. No network, I/O or hidden clock."""
    kind = x["kind"]
    extra: Row = {}
    if prior is None:
        if kind != "CREATE":
            raise Refused("请先创建模拟账户")
        state = _init(x)
    else:
        state = deepcopy(prior)
        if kind == "CLOSE":
            extra = _settle(state, x)
        elif x["day"] != state["day"]:
            raise Refused("请先逐日结算到最新收盘")
        elif kind in ("BUY", "SELL"):
            _instruction(state, x)
        elif kind == "CANCEL":
            _window(x)
            if state["pending"].pop(x["symbol"], None) is None:
                raise Refused("指令已经处理")
        elif kind == "WATCH":
            if len(state["watch"]) >= 50 and x["symbol"] not in state["watch"]:
                raise Refused("自选股已满 50 只")
            state["watch"][x["symbol"]] = x
        elif kind == "REMOVE":
            if state["watch"].pop(x["symbol"], None) is None:
                raise Refused("该股未在自选中")
        elif kind != "NOTE" or not x["note"]:
            raise Refused("无效的模拟账户操作")
    mark = snapshot(state)
    state.update(peak=max(state["peak"], mark["nav"]), maxDD=mark["maxDD"])
    return state, dict(**extra, mark=mark)
