"""Build a single read-only HTML file. No server, credentials or live feed."""

from __future__ import annotations

import base64
import hashlib
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    archive_chunks,
    publish,
    save_receipt,
)
from ashare_decision_engine.reporting.diagnosis_snapshot import POLICY
from ashare_decision_engine.storage._decision_snapshot_io import (
    resolve_existing_root,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout

VERSION = "ashare-diagnosis-demo.v1"
ASSETS = (
    "diagnosis.html",
    "diagnosis.css",
    "diagnosis_model.js",
    "diagnosis_ui.js",
    "diagnosis_charts.js",
    "diagnosis_market.js",
    "diagnosis_stocks.js",
    "diagnosis_portfolio.js",
    "diagnosis_review.js",
    "diagnosis_sources.js",
    "diagnosis.js",
)


def view_payload(data: Row, *, include_heat: bool = True) -> Row:
    """The escaped V1.3+ view payload, also needed to verify earlier offline HTML."""
    from ashare_decision_engine.features.diagnosis_focus import focus
    from ashare_decision_engine.features.market_heat import market_heat

    data = {**data, "focus": focus(data)}
    if data["sample"]:
        from ashare_decision_engine.reporting.diagnosis_examples import example_charts, illustrate

        data["focus"]["examples"] = example_charts(data)
        data = illustrate(data)
    if include_heat:
        data["marketHeat"] = market_heat(data)
    return data


def page_parts(data: Row, *, session: str | None = None) -> tuple[bytes, Row]:
    """Keep the small trusted template separate from the multi-MB public payload."""
    root = files("ashare_decision_engine.interfaces") / "diagnosis_assets"
    template, css, *modules = ((root / name).read_text(encoding="utf-8") for name in ASSETS)
    if session is not None:
        if "center" not in data or data.get("sample"):
            raise ValueError("online mode requires a real observation center")
        template = template.replace("connect-src 'none'", "connect-src 'self'")
        data = {**data, "session": session}
    if "center" in data:
        data = view_payload(data)
        for name in (
            "diagnosis_center.css",
            "diagnosis_research.css",
            "diagnosis_agent.css",
            "research_board.css",
        ):
            css += "\n" + (root / name).read_text(encoding="utf-8")
        extras = [
            "research_board.js",
            "diagnosis_focus.js",
            "diagnosis_levels.js",
            "diagnosis_candles.js",
            "diagnosis_news.js",
            "diagnosis_observations.js",
            "diagnosis_agent.js",
            "diagnosis_center.js",
        ]
        if "workbench" in data:
            css += "\n" + (root / "workbench.css").read_text(encoding="utf-8")
            extras.extend(
                [
                    "swing_chart.js",
                    "equity_review.js",
                    "trial_review.js",
                    "paper_review.js",
                    "workbench.js",
                ]
            )
        if session is not None:
            if "workbench" in data:
                extras.append("workbench_online.js")
            extras.extend(["diagnosis_online.js", "diagnosis_research_online.js"])
        modules[-1:-1] = [(root / name).read_text(encoding="utf-8") for name in extras]
    script = "\n".join(modules)
    checksum = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    page = (
        template.replace("{{HASH}}", checksum).replace("{{STYLE}}", css).replace("{{APP}}", script)
    )
    if page.count("{{DATA}}") != 1:
        raise ValueError("unexpected research page template")
    return page.encode("utf-8"), data


def escaped(data: Row) -> bytes:
    return b"".join(
        raw.replace(b"<", b"\\u003c").replace(b">", b"\\u003e").replace(b"&", b"\\u0026")
        for raw in archive_chunks(data)
    )


def render(data: Row, *, session: str | None = None) -> bytes:
    page, payload = page_parts(data, session=session)
    return page.replace(b"{{DATA}}", escaped(payload))


def assemble(
    layout: LakeLayout,
    *,
    sample: bool,
    quality: str | None = None,
    tape: str | None = None,
    flow: str | None = None,
    caps: str | None = None,
) -> Row:
    if sample == bool(quality) or (sample and any((tape, flow, caps))) or (caps and not flow):
        raise ValueError(
            "choose --sample alone or --quality with optional --tape, --flow and --caps"
        )
    if quality:
        from ashare_decision_engine.reporting.diagnosis_snapshot import snapshot

        data = snapshot(layout, quality, tape)
    else:
        from ashare_decision_engine.reporting.diagnosis_sample import sample as fixture

        data = fixture()
    data["history"] = None
    if flow:
        from ashare_decision_engine.reporting.diagnosis_history import history

        data["history"] = history(layout.reports, flow, caps)
        data["refs"]["flow-v4"] = flow
        if caps:
            data["refs"]["diagnosis-caps"] = caps
    data.update(
        version=VERSION,
        policy=POLICY,
        actionable=False,
        execution_authorized=False,
        policy_use_authorized=False,
        historical_signal_authorized=False,
    )
    return data


def build(layout: LakeLayout, data: Row) -> tuple[Path, Path]:
    raw = render(data)
    root = resolve_existing_root(layout.reports.parent.parent)
    if not layout.reports.is_relative_to(root):
        raise ValueError("invalid report directory")
    rows = data["stocks"]
    counts = {
        "main": len(rows),
        "ranked": sum(r["rank"] is not None for r in rows),
        "selected": sum(r["selected"] for r in rows),
        "observed_c": sum(r["selected"] and r["status"] == "PASS" for r in rows),
        "paper": sum(r["selected"] and r["status"] == "PASS" and not r["flags"] for r in rows),
        "complete_prices": sum(None not in r["series"] for r in rows),
    }
    receipt = {
        **{
            k: data[k]
            for k in (
                "version",
                "sample",
                "status",
                "asOf",
                "date",
                "tapeAsOf",
                "sources",
                "refs",
                "policies",
                "policy",
                "warnings",
                "execution_authorized",
                "policy_use_authorized",
                "historical_signal_authorized",
                "actionable",
            )
        },
        "counts": counts,
        "html_sha256": sha256_bytes(raw),
        "history_as_of": data["history"]["asOf"] if data["history"] else None,
    }
    group = str(layout.reports.relative_to(root) / "diagnosis-demo")
    return publish(root, group, raw, "html"), save_receipt(root, group, receipt)
