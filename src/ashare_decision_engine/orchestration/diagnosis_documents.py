"""Resolve a small public filing set. Retain bytes locally and replay every reported fact."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.data.providers import issuer_documents as source
from ashare_decision_engine.features.document_checks import inspect
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    publish,
    read_report,
    save_receipt,
    verified,
)

LEGACY = "issuer-checks.v1"
VERSION = "issuer-checks.v2"
GROUP = "diagnosis-documents"
PDF = "diagnosis-public-pdf"
INDEX = "https://www.cninfo.com.cn/new/hisAnnouncement/query"


def _plan(symbol: str, news: Row, quarter: Row | None) -> dict[str, Row]:
    from ashare_decision_engine.data.quote_review import is_monthly_stock

    if news["symbol"] != symbol or not is_monthly_stock(symbol):
        raise ValueError("incorrect filing scope")
    plan: Row = {}
    if quarter:
        notice = quarter["points"][0]["disclosed"].get("income")
        if notice:
            plan["report"] = dict(day=notice[0], period=quarter["period"])
    for article in [x for x in news["items"] if x["kind"] == "notice"][:3]:
        if article["source"] != "cninfo":
            raise ValueError("invalid filing index")
        plan[str(article["id"])] = dict(
            day=article["time"], title=article["title"], url=article["url"]
        )
    if not plan or any(v["day"] >= news["cutoff"][:10] for v in plan.values()):
        raise ValueError("no in-scope filing before close")
    return plan


def _extract(
    record: Row, job: Row, news: Row, quarter: Row | None, body: bytes, *, legacy: bool = False
) -> Row:
    from ashare_decision_engine.storage.event_text import pdf_pages

    source.check_url(record["url"], job["day"])
    report = "period" in job
    titles = source.report_titles(job["period"]) if report else (job["title"],)
    prefix: str | None = ""
    if report and not legacy:
        prefix = source.report_prefix(record["title"], job["period"])
    elif "".join(record["title"].split()) not in {"".join(t.split()) for t in titles}:
        prefix = None
    if (
        prefix is None
        or record["day"] != job["day"]
        or (not report and record["url"] != job["url"])
    ):
        raise ValueError("document not linked to selected evidence")
    return inspect(
        pdf_pages(body),
        symbol=news["symbol"],
        titles=titles,
        news=news,
        quarter=quarter if report else None,
        issuer_prefix=prefix,
        legacy=legacy,
    )


def _one(reports: Path, job: str, spec: Row, news: Row, quarter: Row | None) -> Row:
    result: Row = dict(job=job, day=spec["day"], started=datetime.now(UTC).isoformat(), error=None)
    stage = "INDEX"
    try:
        row = (
            source.locate(news["symbol"], spec["period"], spec["day"]) if job == "report" else spec
        )
        result.update(title=row["title"], url=row["url"])
        stage = "FETCH"
        body = source.download(row["url"], row["day"])
        result["sha"] = publish(reports, PDF, body, "pdf").stem
        stage = "VERIFY"
        result["checks"] = _extract(result, spec, news, quarter, body)
    except Exception:
        result.update(error=stage)
    return {**result, "observed": datetime.now(UTC).isoformat()}


def collect(
    reports: Path, news: Row, quarter: Row | None, *, emit: Callable[[Row], None] = lambda _: None
) -> str:
    start = datetime.now(UTC)
    plan = _plan(news["symbol"], news, quarter)
    if start < datetime.fromisoformat(news["cutoff"]):
        raise ValueError("premature document research")
    entries = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(_one, reports, k, v, news, quarter) for k, v in plan.items()]
        for future in as_completed(jobs):
            row = future.result()
            entries.append(row)
            emit(
                {
                    **row,
                    "stage": "FAILED" if row["error"] else "PREVIEW",
                    "provisional": not row["error"],
                }
            )
    record = dict(
        version=VERSION,
        symbol=news["symbol"],
        fingerprint=news["fingerprint"],
        index=INDEX,
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        sources=sorted(entries, key=lambda r: r["job"]),
        **PERMISSIONS,
    )
    sha = save_receipt(reports, GROUP, record).stem
    emit(dict(stage="FINAL", documents=sha, failed=[r["job"] for r in entries if r["error"]]))
    return sha


def load(reports: Path, digest: str, news: Row, quarter: Row | None) -> Row:
    record = read_report(reports, GROUP, digest)
    jobs = _plan(news["symbol"], news, quarter)
    start = datetime.fromisoformat(record["started"])
    end = datetime.fromisoformat(record["observed"])
    if (
        record["version"] not in (VERSION, LEGACY)
        or record["index"] != INDEX
        or record["symbol"] != news["symbol"]
        or record["fingerprint"] != news["fingerprint"]
        or any(record.get(k) is not False for k in PERMISSIONS)
        or not datetime.fromisoformat(news["cutoff"]) <= start <= end <= datetime.now(UTC)
        or [r["job"] for r in record["sources"]] != sorted(jobs)
    ):
        raise ValueError("document evidence scope failed")
    for item in record["sources"]:
        job = jobs[item["job"]]
        if (
            item["day"] != job["day"]
            or item["error"] not in (None, "INDEX", "FETCH", "VERIFY")
            or not start
            <= datetime.fromisoformat(item["started"])
            <= datetime.fromisoformat(item["observed"])
            <= end
        ):
            raise ValueError("invalid document observation")
        if "url" in item:
            source.check_url(item["url"], item["day"])
        if "sha" in item:
            sha = item["sha"]
            body = verified(reports / PDF / f"{sha}.pdf", sha)
        else:
            body = b""
        if item["error"]:
            if "checks" in item:
                raise ValueError("failed observation has conclusions")
        elif not body or item["checks"] != _extract(
            item, job, news, quarter, body, legacy=record["version"] == LEGACY
        ):
            raise ValueError("issuer document did not replay")
    return {**record, "sha": digest}


def attach(reports: Path, data: Row, digests: list[str]) -> None:
    center = data["center"]
    if not digests:
        return
    if data["sample"]:
        raise ValueError("cannot attach issuer disclosures to a sample")
    documents: Row = {}
    for digest in digests:
        symbol = read_report(reports, GROUP, digest)["symbol"]
        if symbol in documents or symbol not in center.get("research", {}):
            raise ValueError("missing or repeated issuer evidence")
        news = center["research"][symbol]["news"]
        quarter = center.get("quarterly", {}).get("rows", {}).get(symbol)
        documents[symbol] = load(reports, digest, news, quarter)
    center["documents"] = documents
