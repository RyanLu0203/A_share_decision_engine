"""Portable research view over pinned public subreports. Account state never enters HTML."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import (
    diagnosis_continuity as continuity,
)
from ashare_decision_engine.orchestration import (
    diagnosis_documents as docs,
)
from ashare_decision_engine.orchestration import (
    diagnosis_enterprise as ev,
)
from ashare_decision_engine.orchestration import diagnosis_orders as orders
from ashare_decision_engine.orchestration import (
    diagnosis_recheck as late,
)
from ashare_decision_engine.orchestration import (
    diagnosis_workspace as ws,
)
from ashare_decision_engine.orchestration import diagnosis_yield_check as yields
from ashare_decision_engine.reporting import (
    diagnosis_agent_audit as audit,
)
from ashare_decision_engine.reporting import diagnosis_band_evidence as bands
from ashare_decision_engine.reporting import (
    diagnosis_center,
)
from ashare_decision_engine.reporting import (
    diagnosis_diary as diary,
)
from ashare_decision_engine.reporting import (
    diagnosis_opinions as opinions,
)
from ashare_decision_engine.reporting import (
    diagnosis_trials as trials,
)
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_demo import escaped, render, view_payload
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    publish,
    read_report,
    save_receipt,
    verified,
)
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-workbench"
VERSION = "research-desktop.v2"
_PRE_HEAT_SHELL = "1fb6f76effe56dca80cb93374865ab80a874c1212134582f221f39e01296b86f"


def _history(layout: LakeLayout, record: Row) -> list[Row]:
    result = []
    keys = ("day", "through", "month", "bundle", "error", "phase", "finished", "reviewed", "sha")
    entries = {r["sha"]: r for r in diary.history(layout, record["seed"])}
    for key in record["history"]:
        r = entries[key]
        if datetime.fromisoformat(r["finished"]) > datetime.fromisoformat(record["asOf"]):
            raise ValueError("later diary in an earlier review")
        result.append({k: r[k] for k in keys})
    return result


def _reports(layout: LakeLayout, record: Row, data: Row, *, verify: bool) -> Row:
    root = layout.reports
    center = data["center"]
    now = datetime.fromisoformat(record["asOf"])
    history = _history(layout, record)
    if (
        data["sample"]
        or record["day"] != center["market"]["day"]
        or record["through"] != center["through"]
        or record["period"] != data["date"]
        or datetime.fromisoformat(center["observed"]) > now
    ):
        raise ValueError("mixed research clocks")
    status = None
    if key := record["continuity"]:
        status = (
            continuity._replay(layout, key, record["seed"], (record["current"], center))
            if verify
            else {**read_report(root, continuity.GROUP, key), "sha": key}
        )
        if (
            status["current"] != record["current"]
            or status["seed"] != record["seed"]
            or datetime.fromisoformat(status["finished"]) > now
            or status["day"] != record["day"]
        ):
            raise ValueError("different daily coverage")
    news_id = record["newsAudit"]
    pairs = (
        audit.replay(layout, news_id)
        if verify
        else {**read_report(root, audit.GROUP, news_id), "sha": news_id}
    )
    if (
        pairs["panel"] != center["panel"]
        or datetime.fromisoformat(pairs["asOf"]) > now
        or pairs["newsWeight"] != 0
    ):
        raise ValueError("mismatched news validation")
    values = ev.load(root, data, record["enterprise"]) if record["enterprise"] else None
    docs.attach(root, data, list(record["documents"].values()))
    if any(center["documents"][s]["sha"] != v for s, v in record["documents"].items()):
        raise ValueError("issuer documents changed")
    research = trials.load(root, record["study"]) if record["study"] else None
    if check := record.get("bands"):
        if not research:
            raise ValueError("missing reference for zone outcomes")
        research["bands"] = bands.load(root, research, check)
    if research and research["end"] > record["day"]:
        raise ValueError("comparison ends after observation")
    curve = (
        yields.load(root, center["market"], status, record["curve"])
        if record.get("curve")
        else None
    )
    if curve and datetime.fromisoformat(curve["observed"]) > now:
        raise ValueError("later secondary yield observation")
    windows = {}
    for sym, key in record.get("orders", {}).items():
        if sym not in center.get("research", {}):
            raise ValueError("unknown order history")
        window = orders.load(root, sym, center["market"]["days"][-5:], key)
        if datetime.fromisoformat(window["observed"]) > now:
            raise ValueError("later order history")
        windows[sym] = window
    layer = dict(
        version=VERSION,
        seed=record["seed"],
        sha=record["sha"],
        asOf=record["asOf"],
        bundle=record["current"],
        enterprise=values,
        continuity=status,
        study=research,
        curve=curve,
        confirmTurnover=True,
        orders=windows,
        gaps=sorted(late.missing(center)),
        nextCheck=record["nextCheck"],
        fresh=record["fresh"],
        newsAudit={k: v for k, v in pairs.items() if k not in ("evidence", "pairs", "opinions")},
        **PERMISSIONS,
    )
    return {**data, "diary": history, "workbench": layer}


@within_run
def compose(layout: LakeLayout, seed: str, digest: str, *, verify: bool = False) -> Row:
    record = ws.load(layout.reports, seed, digest)
    base = diagnosis_center.restore(layout, record["current"], replay=verify)
    data = _reports(layout, record, base, verify=verify)
    center = data["center"]
    checks = {}
    for sym, context in sorted(center.get("research", {}).items()):
        item = opinions._opinion(
            layout,
            data,
            bundle=record["current"],
            symbol=sym,
            detail=center["details"].get(sym),
            context=context,
            model=center.get("agents", {}).get(sym),
            observed=record["asOf"],
            documents=center.get("documents", {}).get(sym),
        )
        checks[sym] = {
            k: item[k]
            for k in ("detail", "context", "result", "confirmedReport", "confirmation", "dossier")
        }
    desk = data["workbench"]
    recovered = {
        f"{sym}/orders"
        for sym, review in checks.items()
        if review["confirmation"].get("orders", {}).get("status") == "CONFIRMED"
        and review["confirmedReport"]["activity"]["orders"] is not None
    }
    desk["gaps"] = sorted(set(desk["gaps"]) - recovered)
    if not (late.missing(center, late_only=True) - recovered):
        desk["nextCheck"] = None
    desk["reviews"] = checks
    return data


def summary(data: Row) -> Row:
    layer = data["workbench"]
    study = layer.get("study") or {}
    flow = layer.get("continuity") or {}
    market = data["center"]["market"]
    return dict(
        version=VERSION,
        workspace=layer["sha"],
        seed=layer["seed"],
        current=layer["bundle"],
        observed=layer["asOf"],
        day=market["day"],
        through=data["center"]["through"],
        marketRows=market["quoted"],
        marketIssues=market["issues"],
        gaps=layer["gaps"],
        sessions=len(flow.get("sessions", [])),
        missing=flow.get("missing"),
        late=sum(bool(s.get("reconstructed")) for s in flow.get("sessions", [])),
        reviewed=sorted(layer["reviews"]),
        enterprise=(layer["enterprise"] or {}).get("counts"),
        newsAudit=layer["newsAudit"]["coverage"],
        study=study.get("sha"),
        accounts=len(study.get("accounts", [])),
        **PERMISSIONS,
    )


def publish_view(layout: LakeLayout, data: Row) -> tuple[Path, Path]:
    if "session" in data or "account" in data["workbench"]:
        raise ValueError("session information cannot be published")
    page = publish(layout.reports, GROUP, render(data), "html")
    meta = dict(**summary(data), html=page.stem, content=sha256_bytes(canonical_json_bytes(data)))
    return page, save_receipt(layout.reports, GROUP, meta)


def replay(layout: LakeLayout, digest: str) -> Row:
    saved = read_report(layout.reports, GROUP, digest)
    data = compose(layout, saved["seed"], saved["workspace"], verify=True)
    expected = dict(
        **summary(data), html=saved["html"], content=sha256_bytes(canonical_json_bytes(data))
    )
    if saved != expected or datetime.fromisoformat(saved["observed"]) > datetime.now(UTC):
        raise ValueError("research inputs did not replay")
    page = verified(layout.reports / GROUP / (saved["html"] + ".html"), saved["html"])
    if page != render(data):
        # V2.1 omitted the display-only heat series. Its exact shell and its
        # complete, re-derived data must both match the original receipt.
        prior = diagnosis_center._template(page, escaped(view_payload(data, include_heat=False)))
        if prior is None or sha256_bytes(prior) != _PRE_HEAT_SHELL:
            raise ValueError("workspace template or contents changed")
    return saved
