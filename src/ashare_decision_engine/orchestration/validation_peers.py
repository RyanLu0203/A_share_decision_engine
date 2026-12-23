"""Independent public-data peer checks. Nothing here can change a registered account."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ashare_decision_engine.backtest.validation_plan import deadline
from ashare_decision_engine.features import validation_peers as peers
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import (
    diagnosis_daily,
    diagnosis_orders,
    diagnosis_workspace,
    validation_inputs,
)
from ashare_decision_engine.orchestration.diagnosis_market import load_panel
from ashare_decision_engine.reporting import (
    diagnosis_center,
    diagnosis_opinions,
    diagnosis_workbench,
)
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    strict_json_object,
)
from ashare_decision_engine.storage.layout import LakeLayout

GROUP = "validation-peers"
INDEX = "validation-peer-index"


def _until(signal: Row) -> datetime:
    day = (
        signal["nextSession"] or (date.fromisoformat(signal["day"]) + timedelta(days=1)).isoformat()
    )
    return deadline(day)


def _path(root: Path, entry: Row) -> Path:
    require_sha256(entry["sha"], field_name="peer signal")
    if entry["kind"] != "SIGNAL":
        raise ValueError("peer check without signal")
    return root / INDEX / f"{entry['sha']}.json"


def _read(layout: LakeLayout, data: Row, symbol: str, at: datetime) -> Row:
    c = data["center"]
    context = c["research"][symbol]
    item = diagnosis_opinions._opinion(
        layout,
        data,
        bundle=data["workbench"]["bundle"],
        symbol=symbol,
        detail=c["details"][symbol],
        context=context,
        model=None,
        observed=at.isoformat(),
        documents=c.get("documents", {}).get(symbol),
    )
    return dict(
        symbol=symbol,
        day=item["day"],
        panel=item["panel"],
        state=item["result"]["state"],
        baseline=item["result"]["baseline"],
        **item["comparison"],
        quant=item["quant"],
        headlines=len(context["news"]["items"]),
        detail=item["detail"],
        context=item["context"],
        orders=data["workbench"]["orders"].get(symbol, {}).get("sha"),
        documents=item["documents"],
    )


def _derive(layout: LakeLayout, base: Row, entry: Row, refs: Row, at: datetime) -> Row:
    s = entry["data"]
    if (
        not datetime.fromisoformat(entry["asOf"]) <= at < _until(s)
        or at > datetime.now(UTC)
        or base["workbench"]["sha"] != entry["inputs"]["workspace"]
    ):
        raise ValueError("peer scope or clock differs")
    plans = peers.shortlist(base, s)
    data = validation_inputs._stocks(layout, base, refs, load_panel(layout.reports, s["panel"]), at)
    if not all(
        set(entry["inputs"]["inputs"].get(k, [])) <= set(refs["inputs"].get(k, []))
        for k in ("reviews", "contexts", "documents")
    ):
        raise ValueError("anchor evidence changed")
    checks = []
    for group in plans:
        if not group["candidates"]:
            continue
        anchor = group["anchor"]
        target = _read(layout, data, anchor, at)
        known = s["stocks"][anchor]
        if (
            target["quant"] != known["quant"]
            or target["state"] != known["state"]
            or target["context"] != known["context"]
            or target["detail"] != known["detail"]
        ):
            raise ValueError("anchor controls changed")
        for candidate in group["candidates"]:
            peer = _read(layout, data, candidate["symbol"], at)
            checks.append(dict(anchor=target, peer=peer, **peers.compare(target, peer)))
    return dict(
        version=peers.VERSION,
        signal=entry["sha"],
        day=s["day"],
        panel=s["panel"],
        asOf=at.isoformat(),
        until=_until(s).isoformat(),
        limit=peers.LIMIT,
        plans=plans,
        checks=checks,
        inputs=refs,
        newsWeight=0,
        **PERMISSIONS,
    )


def load(layout: LakeLayout, entry: Row, *, verify: bool = False) -> Row | None:
    path = _path(layout.reports, entry)
    if not path.exists():
        return None
    _, raw = read_regular_file_without_symlinks(path)
    digest = str(strict_json_object(raw)["sha"])
    row = read_report(layout.reports, GROUP, digest)
    s = entry["data"]
    at = datetime.fromisoformat(row["asOf"])
    if (
        row["signal"] != entry["sha"]
        or row["version"] != peers.VERSION
        or row["newsWeight"] != 0
        or row["day"] != s["day"]
        or row["panel"] != s["panel"]
        or row["until"] != _until(s).isoformat()
        or any(row.get(k) is not False for k in PERMISSIONS)
        or not datetime.fromisoformat(entry["asOf"]) <= at < _until(s)
        or at > datetime.now(UTC)
    ):
        raise ValueError("unrelated peer receipt")
    if verify:
        base = diagnosis_workbench.compose(layout, entry["seed"], entry["inputs"]["workspace"])
        if canonical_json_bytes(
            _derive(layout, base, entry, row["inputs"], at)
        ) != canonical_json_bytes(row):
            raise ValueError("peer replay differs")
    return {**row, "sha": digest}


def acquire(layout: LakeLayout, base: Row, entry: Row, emit: Callable[[Row], None]) -> str | None:
    """Run once after a signal. A failed public supplement must never block core settlement."""
    root = layout.reports
    if old := load(layout, entry):
        return str(old["sha"])
    s = entry["data"]
    if datetime.now(UTC) >= _until(s):
        return None
    prior = entry["inputs"]
    if base["workbench"]["sha"] != prior["workspace"]:
        base = diagnosis_workbench.compose(layout, entry["seed"], prior["workspace"])
    plans = peers.shortlist(base, s)
    codes = [x["symbol"] for g in plans for x in g["candidates"]]
    emit(dict(stage="VALIDATION_PEERS", day=s["day"], count=len(codes)))
    original = validation_inputs._stocks(
        layout, base, prior, load_panel(root, s["panel"]), datetime.fromisoformat(entry["asOf"])
    )
    extra = diagnosis_daily._enrich(layout, original, 0, None, emit, repeat=codes)
    args = diagnosis_center.inputs(extra)
    center = extra["center"]
    scope = {**center, "research": {k: center["research"][k] for k in codes}}
    docs = diagnosis_workspace._documents(root, scope, True, emit)
    args["documents"] = sorted(
        set(docs.values())
        | {x["sha"] for k, x in center.get("documents", {}).items() if k not in docs}
    )
    orders = {**diagnosis_orders.resolve(root, scope, True, emit), **prior["orders"]}
    refs = dict(inputs=args, orders=orders)
    record = _derive(layout, base, entry, refs, datetime.now(UTC))
    key = save_receipt(root, GROUP, record).stem
    publish_immutable_bytes(
        root=root, target=_path(root, entry), payload=canonical_json_bytes({"sha": key})
    )
    return key
