"""Self-contained, read-only validation review. No third-party assets or arbitrary HTML input."""

from __future__ import annotations

import base64
from hashlib import sha256
from importlib.resources import files

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes

EDITION = "B"


def render(
    report: Row | None,
    development: Row | None,
    *,
    session: str | None = None,
    live: Row | None = None,
    standalone: bool = False,
) -> bytes:
    for item in (report, development):
        if item is not None and any(item.get(k) is not False for k in PERMISSIONS):
            raise ValueError("expected read-only validation evidence")
    assets = files("ashare_decision_engine.interfaces") / "diagnosis_assets"
    html, css, js = (
        (assets / ("validation." + ext)).read_text(encoding="utf-8")
        for ext in ("html", "css", "js")
    )
    js = "\n".join(
        [
            *(
                (assets / ("validation_" + part + ".js")).read_text(encoding="utf-8")
                for part in ("charts", "forward", "history", "peers", "evidence")
            ),
            js,
        ]
    )
    digest = base64.b64encode(sha256(js.encode()).digest()).decode()
    payload = dict(
        report=report,
        development=development,
        session=session,
        live=live,
        standalone=standalone,
        edition=EDITION,
    )
    data = (
        canonical_json_bytes(payload)
        .decode()
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    if session:
        html = html.replace("connect-src 'none'", "connect-src 'self'")
    return (
        html.replace("{{HASH}}", digest)
        .replace("{{STYLE}}", css)
        .replace("{{APP}}", js)
        .replace("{{DATA}}", data)
        .encode()
    )


def link(raw: bytes, href: str = "/validation") -> bytes:
    """Keep the frozen V2 templates byte-identical. Add navigation at the new presentation edge."""
    if href not in {"/validation", "./模拟验证与月度复盘.html"}:
        raise ValueError("unknown validation destination")
    anchor = b'<div id="notice" hidden>'
    if raw.count(anchor) != 1:
        raise ValueError("unknown workbench layout")
    bar = (
        f'<a href="{href}" id="validationLink" style="display:flex;align-items:center;justify-content:space-between;'
        "gap:10px;background:#e8f5f3;color:#135d58;padding:10px var(--pad);font-size:13px;text-decoration:none;"
        f'border-bottom:1px solid #cde3e1"><b>V2.1 {EDITION}　模拟验证与月度复盘</b><span>C 组 / R6　↗</span></a>'
    )
    return raw.replace(anchor, bar.encode() + anchor)
