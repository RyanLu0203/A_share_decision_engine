"""Build deterministic stock reports from immutable research observations. No network."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from ashare_decision_engine.features.diagnosis_signals import compute
from ashare_decision_engine.features.entry_conditions import PERMISSIONS, RULES, evaluate
from ashare_decision_engine.features.valuation import Observation
from ashare_decision_engine.orchestration import (
    diagnosis_documents,
    diagnosis_filings,
    diagnosis_funding,
)
from ashare_decision_engine.orchestration.diagnosis_detail import EXTRA, load_detail
from ashare_decision_engine.orchestration.diagnosis_market import PANELS, Panel, load_panel
from ashare_decision_engine.reporting.diagnosis_batch import projection
from ashare_decision_engine.reporting.diagnosis_demo import assemble, escaped, page_parts, render
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    archive_chunks,
    archive_digest,
    publish,
    read_report,
    save_receipt,
    verified,
)
from ashare_decision_engine.reporting.diagnosis_examples import examples
from ashare_decision_engine.reporting.diagnosis_opinions import attach_agents
from ashare_decision_engine.reporting.diagnosis_research import attach, references
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-center"
SINGLES = "diagnosis-reviews"
VERSION = "diagnosis-center.v1.2"


def _daily(layout: LakeLayout, base: Row, panel: Panel) -> Row:
    if panel.day < base["date"]:
        raise ValueError("cannot use monthly evidence from a later trading session")
    inputs: dict[str, Observation] = {}
    excluded = set()
    if not base["sample"]:
        source = read_report(layout.reports, "monthly-valuation", base["refs"]["monthly-valuation"])
        for record in source["rows"]:
            observation = Observation.model_validate_json(json.dumps(record["observation"]))
            inputs[observation.symbol] = observation
            if observation.industry and "EXCLUDED_INDUSTRY" in record["exclusions"]:
                excluded.add(observation.industry)
    return compute(base["stocks"], panel, inputs, frozenset(excluded))


def inspect_stock(data: Row, base: Row, detail: Row | None) -> Row:
    center = data["center"]
    return evaluate(
        base,
        center["rows"][base["id"]],
        center["sectors"][base["industry"]],
        center["market"],
        data["date"],
        detail,
    )


def _as_of(base: Row, panel: Panel) -> str:
    return max(
        (x for x in (base["asOf"], base["tapeAsOf"], panel.observed) if x),
        key=datetime.fromisoformat,
    )


def compose(
    layout: LakeLayout,
    *,
    sample: bool = False,
    quality: str | None = None,
    tape: str | None = None,
    flow: str | None = None,
    caps: str | None = None,
    panel: str | None = None,
    reviews: list[str] | None = None,
    contexts: list[str] | None = None,
    sentiments: list[str] | None = None,
    quarterly: str | None = None,
    funding: str | None = None,
    agents: list[str] | None = None,
    documents: list[str] | None = None,
) -> Row:
    """Pin all clocks separately. Day describes observed prices, never historic availability."""
    if (sample and (panel or reviews or quarterly or funding)) or (not sample and not panel):
        raise ValueError("choose sample or a pinned real market panel")
    # Pin the monthly projection once per exact warehouse and complete receipt set.
    base = projection(
        ("monthly-diagnosis", layout.root, layout.state_db, sample, quality, tape, flow, caps),
        lambda: assemble(layout, sample=sample, quality=quality, tape=tape, flow=flow, caps=caps),
    )
    details: dict[str, Row] = {}
    if sample:
        observed, details = examples(base)
    elif panel:
        observed = load_panel(layout.reports, panel)
        scope = {s["id"] for s in base["stocks"]}
        for sha in reviews or []:
            symbol = read_report(layout.reports, EXTRA, sha)["symbol"]
            if symbol not in scope or symbol in details:
                raise ValueError("out of universe or duplicate detail")
            details[symbol] = load_detail(layout, sha, days=observed.days[-20:], symbol=symbol)
    else:
        raise ValueError("market panel required")
    data = _assemble_center(layout, base, observed, details)
    if quarterly is not None:
        _add_quarterly(layout, data, quarterly)
    if funding is not None:
        _add_funding(layout, data, funding)
    attach(layout, data, contexts or [], sentiments or [])
    diagnosis_documents.attach(layout.reports, data, documents or [])
    return attach_agents(layout, data, agents or [])


def _add_funding(layout: LakeLayout, data: Row, sha: str) -> None:
    c = data["center"]
    evidence = diagnosis_funding.load(
        layout.reports, sha, c["market"]["days"], c["rows"], c["details"]
    )
    c["funding"] = evidence
    c["observed"] = max(c["observed"], evidence["observed"], key=datetime.fromisoformat)


def _add_quarterly(layout: LakeLayout, data: Row, sha: str) -> None:
    c = data["center"]
    day = date.fromisoformat(c["market"]["day"])
    # Same statement book, different close -> different market capitalisations.
    caps = sha256_bytes(canonical_json_bytes([(k, v["cap"]) for k, v in c["rows"].items()]))
    evidence = projection(
        ("quarterly", layout.reports, sha, day, caps),
        lambda: diagnosis_filings.load(layout.reports, sha, day, c["rows"]),
    )
    c["quarterly"] = evidence
    c["observed"] = max(c["observed"], evidence["observed"], key=datetime.fromisoformat)


def _assemble_center(
    layout: LakeLayout, base: Row, observed: Panel, details: dict[str, Row]
) -> Row:
    center = _daily(layout, base, observed)
    center.update(
        version=VERSION,
        policy=RULES,
        panel=observed.digest,
        observed=_as_of(base, observed),
        through=observed.day
        if base["sample"]
        else read_report(layout.reports, PANELS, observed.digest)["through"],
        sources=observed.clocks,
        details=details,
        **PERMISSIONS,
    )
    base["center"] = center
    center["reports"] = {
        s["id"]: inspect_stock(base, s, details.get(s["id"])) for s in base["stocks"]
    }
    return base


def refresh(layout: LakeLayout, data: Row, panel: str) -> Row:
    """Retain the verified monthly archive. Never carry individual reviews across days."""
    if data["sample"]:
        raise ValueError("cannot refresh a sample")
    observed = load_panel(layout.reports, panel)
    old = data["center"]
    if observed.day < old["market"]["day"]:
        raise ValueError("calendar moved backwards")
    details = old["details"] if observed.days == old["market"]["days"] else {}
    refreshed = _assemble_center(layout, dict(data), observed, details)
    if old["market"]["day"] == observed.day and "quarterly" in old:
        _add_quarterly(layout, refreshed, old["quarterly"]["sha"])
    if observed.days == old["market"]["days"] and "funding" in old:
        _add_funding(layout, refreshed, old["funding"]["sha"])
    if old["panel"] == observed.digest and "research" in old:
        refreshed["center"]["research"] = old["research"]
        if old.get("documents"):
            refreshed["center"]["documents"] = old["documents"]
    agents = (
        [m["sha"] for m in old.get("agents", {}).values()]
        if old["panel"] == observed.digest
        else []
    )
    return attach_agents(layout, refreshed, agents)


def inputs(data: Row) -> Row:
    if data["sample"]:
        return {"sample": True}
    refs = data["refs"]
    c = data["center"]
    return dict(
        quality=refs["monthly-quality"],
        tape=refs.get("diagnosis-display"),
        flow=refs.get("flow-v4"),
        caps=refs.get("diagnosis-caps"),
        panel=c["panel"],
        reviews=sorted(d["sha"] for d in c["details"].values()),
        **references(c),
        **(
            {"documents": sorted(a["sha"] for a in c["documents"].values())}
            if c.get("documents")
            else {}
        ),
        **({"funding": c["funding"]["sha"]} if "funding" in c else {}),
        **({"agents": sorted(a["sha"] for a in c["agents"].values())} if c.get("agents") else {}),
        **({"quarterly": c["quarterly"]["sha"]} if "quarterly" in c else {}),
    )


def _group(layout: LakeLayout, folder: str) -> tuple[Path, str]:
    layout.root.mkdir(exist_ok=True, parents=True)
    root = resolve_existing_root(layout.root)
    return root, str(layout.reports.relative_to(root) / folder)


def summary(data: Row) -> Row:
    c = data["center"]
    m = c["market"]
    tickers = sorted(c["rows"])
    return dict(
        version=VERSION,
        inputs=inputs(data),
        sample=data["sample"],
        refs=data["refs"],
        month=data["date"],
        status=data["status"],
        day=m["day"],
        observed=c["observed"],
        policy=RULES,
        stockCount=len(tickers),
        **(
            {
                "funding": {
                    k: c["funding"][k]
                    for k in ("sha", "days", "complete", "counts", "missing", "sources", "observed")
                }
            }
            if "funding" in c
            else {}
        ),
        **(
            {"opinionCounts": dict(Counter(r["state"] for r in c["opinions"].values()))}
            if "opinions" in c
            else {}
        ),
        **(
            {
                "quarterly": {
                    k: c["quarterly"][k]
                    for k in (
                        "sha",
                        "targets",
                        "complete",
                        "byPeriod",
                        "missing",
                        "sources",
                        "observed",
                    )
                }
            }
            if "quarterly" in c
            else {}
        ),
        complete=m["complete"],
        ready=len(c["details"]),
        stateCounts=dict(Counter(row["state"] for row in c["reports"].values())),
        sources=c["sources"],
        monthlySources=data["sources"],
        details={
            s: {
                "sha": r["sha"],
                "stock": r["stock"],
                "observed": r["decision_time"],
                "status": r["status"],
            }
            for s, r in c["details"].items()
        },
        **PERMISSIONS,
    )


def build_center(layout: LakeLayout, data: Row) -> tuple[Path, Path]:
    root, folder = _group(layout, GROUP)
    html = publish(root, folder, render(data), "html")
    payload = publish(root, folder, b"".join(archive_chunks(data)), "json")
    receipt = save_receipt(
        root, folder, {**summary(data), "archive": payload.stem, "html": html.stem}
    )
    return html, receipt


# Earlier templates are replayable only with their exact historical payload and authority.
_EARLIER = frozenset(
    {
        "0c34bab16fba679c5bdde07ad0bcbc96ac43c9115fd7b4cab3e437747f10c967",
        "0d3260df913ba3072c048b7c5eacecee9866547ebb6d2a7931276b012e220c22",
        "687c215045dc4b983f036dc9067cf7e064f796f4b94894dca7c2cc8817c161c1",
        "cb7889a702fa6d86c7e5dc1444330e16e0a78466301e8c19e92701c6f7273356",
        "610448fcc459e0972c9f31e8869893f3c061e65694fe725522fba18aaabcab66",
    }
)
_NO_OPINIONS = "ca33949857a2060e426d17bd509fb92e2af80e629d17ee7b7a5c3d9892a99568"
_NO_CHARTS = "af35a5bcfe54f5d08827c09554f89e7859371dbda5f61e897194cbdd32a8b975"


def _template(prior: bytes, payload: bytes) -> bytes | None:
    """Check the unique embedded payload once, irrespective of the number of old templates."""
    pos = prior.find(payload)
    if pos < 0 or prior.find(payload, pos + len(payload)) >= 0:
        return None
    return prior[:pos] + b"{{DATA}}" + prior[pos + len(payload) :]


def _matches_view(layout: LakeLayout, data: Row, expected: str) -> bool:
    require_sha256(expected, field_name="html")
    prior = verified(layout.reports / GROUP / f"{expected}.html", expected)
    current, view = page_parts(data)
    payload = escaped(view)
    # Common case: no extra copy or search over the full archived payload.
    header, footer = current.split(b"{{DATA}}")
    if (
        len(prior) == len(header) + len(payload) + len(footer)
        and prior.startswith(header)
        and prior.endswith(footer)
        and prior.startswith(payload, len(header))
    ):
        return True
    # Only the pinned earlier shells used the pre-heat payload. Never strip
    # heat from a new page to make a damaged current view pass verification.
    if "marketHeat" in view:
        payload = escaped({k: v for k, v in view.items() if k != "marketHeat"})
    shell = _template(prior, payload)
    stamp = sha256_bytes(shell) if shell else ""
    if stamp in _EARLIER:
        return True
    if "opinions" in data["center"] or "funding" in data["center"]:
        return False
    if stamp == _NO_OPINIONS:
        return True
    if data["center"].get("research"):
        return False
    legacy = _template(prior, escaped(data))
    return legacy is not None and sha256_bytes(legacy) == _NO_CHARTS


def restore(layout: LakeLayout, receipt: str, *, replay: bool = False) -> Row:
    meta = read_report(layout.reports, GROUP, receipt)
    if meta["version"] != VERSION or meta["policy"] != RULES:
        raise ValueError("different diagnosis policy")
    if replay:
        digest = meta["archive"]
        require_sha256(digest, field_name="archive")
        verified(layout.reports / GROUP / f"{digest}.json", digest)
        data = compose(layout, **meta["inputs"])
    else:
        data = read_report(layout.reports, GROUP, meta["archive"])
    if (
        archive_digest(data) != meta["archive"]
        or meta != {**summary(data), "archive": meta["archive"], "html": meta["html"]}
        or any(data["center"].get(k) is not False for k in PERMISSIONS)
        or (replay and not _matches_view(layout, data, meta["html"]))
    ):
        raise ValueError("diagnosis archive did not replay")
    return data


def _review(bundle: str, data: Row, symbol: str, detail: Row) -> Row:
    if data["sample"]:
        raise ValueError("cannot add observations to a sample")
    stock = next((r for r in data["stocks"] if r["id"] == symbol), None)
    if stock is None:
        raise ValueError("symbol outside observed universe")
    result = inspect_stock(data, stock, detail)
    return dict(
        version=VERSION,
        bundle=bundle,
        day=data["center"]["market"]["day"],
        symbol=symbol,
        detail=detail["sha"],
        decision_time=detail["decision_time"],
        report=result,
        **PERMISSIONS,
    )


def save_review(layout: LakeLayout, bundle: str, data: Row, symbol: str, detail: Row) -> Row:
    """Persist a small replay plan and the conclusion, referencing the full inputs by hash."""
    record = _review(bundle, data, symbol, detail)
    root, folder = _group(layout, SINGLES)
    ref = save_receipt(root, folder, record)
    return dict(detail=detail, report=record["report"], receipt=ref.stem)


def replay_review(layout: LakeLayout, sha: str) -> Row:
    record = read_report(layout.reports, SINGLES, sha)
    base = restore(layout, record["bundle"], replay=True)
    detail = load_detail(
        layout,
        record["detail"],
        symbol=record["symbol"],
        days=base["center"]["market"]["days"][-20:],
    )
    result = _review(record["bundle"], base, record["symbol"], detail)
    if sha256_bytes(canonical_json_bytes(result)) != sha:
        raise ValueError("stock review did not replay")
    return dict(detail=detail, report=result["report"], receipt=sha)
