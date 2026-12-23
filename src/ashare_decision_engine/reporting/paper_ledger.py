"""One append-only simulation journal per diagnosis lineage. Never published in the demo."""

# ruff: noqa: RUF001
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.features import paper_account as book
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage._decision_snapshot_errors import (
    DecisionSnapshotWriteConflictError,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-paper"
GENESIS = "0" * 64
VERSION = "paper-journal.v1"


@dataclass
class Ledger:
    root: Path
    seed: str
    state: Row | None = None
    tip: str = GENESIS
    entries: list[Row] = field(default_factory=list)

    @property
    def directory(self) -> Path:
        require_sha256(self.seed, field_name="paper lineage")
        return self.root / GROUP / self.seed

    def _accept(self, entry: Row, payload: bytes) -> None:
        self.tip = sha256_bytes(payload)
        self.entries.append({**entry, "sha": self.tip})
        self.state = entry["state"]

    def _next(self, event: Row) -> Row:
        stamp = datetime.fromisoformat(event["at"])
        require_sha256(event["bundle"], field_name="paper observation")
        if (
            stamp.utcoffset() is None
            or stamp > datetime.now(UTC)
            or (self.entries and stamp < datetime.fromisoformat(self.entries[-1]["event"]["at"]))
        ):
            raise book.Refused("模拟账本时钟不连续")
        state, result = book.step(self.state, event)
        return dict(
            version=VERSION,
            rules=book.RULES,
            number=len(self.entries) + 1,
            parent=self.tip,
            seed=self.seed,
            state=state,
            result=result,
            event=event,
            **PERMISSIONS,
        )

    def append(self, event: Row, expected: str) -> None:
        if expected != self.tip:
            raise book.Refused("账户已变化，刷新后复核")
        entry = self._next(event)
        raw = canonical_json_bytes(entry)
        slot = self.directory / f"{entry['number']:09d}.json"
        try:
            if not publish_immutable_bytes(root=self.root, target=slot, payload=raw):
                raise book.Refused("请勿重复提交，刷新查看")
        except DecisionSnapshotWriteConflictError:
            raise book.Refused("账户已变化，刷新后复核") from None
        self._accept(entry, raw)

    def review(self) -> Row:
        curve = []
        periods: Row = {}
        activity = []
        records = []
        previous: Row = {}
        held: Row = {}
        for entry in self.entries:
            x = entry["event"]
            result = entry["result"]
            mark = result["mark"]
            if x["kind"] in ("CREATE", "CLOSE"):
                curve.append(mark)
                key = x["day"][:7]
                month = periods.setdefault(
                    key,
                    dict(
                        month=key,
                        opening=(previous or mark)["nav"],
                        fees=0,
                        dividends=0,
                        contribution={},
                        fills=0,
                        expired=0,
                        first=x["day"],
                    ),
                )
                month.update(
                    last=x["day"],
                    closing=mark["nav"],
                    pnl=mark["nav"] - month["opening"],
                    change=mark["nav"] / month["opening"] - 1,
                )
                month["fees"] += mark["expenses"] - previous.get("expenses", 0)
                month["dividends"] += mark["income"] - previous.get("income", 0)
                values = {
                    k: pos["qty"] * pos["mark"] for k, pos in entry["state"]["positions"].items()
                }
                changes = {
                    k: values.get(k, 0) - held.get(k, 0)
                    for k in sorted(values.keys() | held.keys())
                }
                for a in result.get("actions", []):
                    changes[a["symbol"]] += a["gross"]
                for fill in result.get("fills", []):
                    month["fills" if fill["qty"] else "expired"] += 1
                    activity.append(fill)
                    if fill["qty"]:
                        cash_delta = (
                            fill["qty"] * fill["price"] * (1 if fill["side"] == "SELL" else -1)
                        )
                        changes[fill["symbol"]] += cash_delta - fill["cost"]["total"]
                allocations = month["contribution"]
                for sym, change in changes.items():
                    allocations[sym] = allocations.get(sym, 0) + change
                if sum(allocations.values()) != month["pnl"]:
                    raise book.Refused("分股盈亏与组合净值未勾稽")
                previous = mark
                held = values
            records.append(
                dict(
                    sha=entry["sha"],
                    kind=x["kind"],
                    day=x["day"],
                    at=x["at"],
                    symbol=x.get("symbol"),
                    qty=x.get("qty"),
                    note=x.get("note"),
                    opinion=x.get("opinion"),
                    bundle=x["bundle"],
                    actions=result.get("actions", []),
                    paid=result.get("paid", []),
                    receipts=x.get("receipts", {}),
                )
            )
        return dict(
            tip=self.tip,
            entries=len(records),
            state=self.state,
            curve=curve,
            months=list(periods.values())[::-1],
            activity=activity[::-1],
            records=records[::-1],
            rules=book.RULES,
            **PERMISSIONS,
        )


def read(root: Path, seed: str) -> Ledger:
    ledger = Ledger(root, seed)
    for n, path in enumerate(sorted(ledger.directory.glob("*.json")), 1):
        if path.name != f"{n:09d}.json":
            raise book.Refused("模拟流水缺号")
        _, raw = read_regular_file_without_symlinks(path)
        entry = ledger._next(json.loads(raw)["event"])
        if canonical_json_bytes(entry) != raw:
            raise book.Refused("模拟账本校验失败，暂停写入")
        ledger._accept(entry, raw)
    return ledger
