"""Resolve a small public filing set. Retain bytes locally and replay every reported fact."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import UTC, date, datetime
from pathlib import Path

from ashare_decision_engine.data.providers import issuer_documents as source
from ashare_decision_engine.data.providers.public_disclosures import (
    ANNUAL_CATEGORY,
    validate_disclosure_rows,
)
from ashare_decision_engine.features.document_checks import inspect
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.related_party_sales import related_sales
from ashare_decision_engine.reporting.diagnosis_batch import projection
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    publish,
    read_report,
    save_receipt,
    verified,
)
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.manifest import sha256_bytes

LEGACY = "issuer-checks.v1"
PRIOR = "issuer-checks.v2"
VERSION = "issuer-checks.v3"
GROUP = "diagnosis-documents"
PDF = "diagnosis-public-pdf"
INDEX = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
SUMMARY = "cninfo-annual-summary.v1"


def _supplement(plan: Row, news: Row, detail: Row) -> None:
    """Use the remaining slots for dated notices in the same local CNINFO index."""
    day = date.fromisoformat(news["cutoff"][:10])
    if detail["symbol"] != news["symbol"] or detail["trade_date"] != day.isoformat():
        raise ValueError("cannot use another issuer or day for the announcement index")
    require_sha256(detail["sha"], field_name="indexDetail")
    if detail.get("disclosures") is None:
        return
    notices = validate_disclosure_rows(detail["disclosures"], day)
    selected = {item["url"] for item in news["items"] if item["kind"] == "notice"}
    limit = 3 - sum(k != "report" for k in plan)
    priorities = (
        ("风险提示", "立案", "行政处罚", "终止重大合同"),
        ("业绩预告", "业绩快报", "日常关联交易预计"),
    )
    for keywords in priorities:
        for item in reversed(notices):
            if limit <= 0:
                return
            if (
                item["url"] in selected
                or item["day"] >= day.isoformat()
                or not any(word in item["title"] for word in keywords)
            ):
                continue
            plan["index-" + item["id"]] = {k: item[k] for k in ("title", "url", "day")}
            selected.add(item["url"])
            limit -= 1


def _plan(symbol: str, news: Row, quarter: Row | None, detail: Row | None = None) -> dict[str, Row]:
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
    if detail is not None:
        _supplement(plan, news, detail)
    if not plan or any(v["day"] >= news["cutoff"][:10] for v in plan.values()):
        raise ValueError("no in-scope filing before close")
    return plan


def _check_summary(record: Row, job: Row, current: bool) -> None:
    if "reportKind" not in record and "category" not in record:
        return  # Earlier receipts contain the full report, even at year end.
    if (
        not current
        or record.get("reportKind") != SUMMARY
        or record.get("category") != ANNUAL_CATEGORY
        or not job.get("period", "").endswith("-12-31")
        or job["day"] <= job["period"]
    ):
        raise ValueError("wrong annual report index")


def document_pages(body: bytes) -> tuple[str, ...]:
    """Share only isolated parser output. Check the original bytes before every use."""
    from ashare_decision_engine.storage.event_text import pdf_pages

    return tuple(projection(("pdf-pages", sha256_bytes(body)), lambda: list(pdf_pages(body))))


def _extract(
    record: Row,
    job: Row,
    news: Row,
    quarter: Row | None,
    body: bytes,
    *,
    legacy: bool = False,
    tables: bool = True,
) -> Row:
    source.check_url(record["url"], job["day"])
    report = "period" in job
    summary = record.get("reportKind") == SUMMARY
    if report:
        titles = (
            source.summary_titles(job["period"]) if summary else source.report_titles(job["period"])
        )
    else:
        titles = (job["title"],)
    prefix: str | None = ""
    if report and not legacy:
        prefix = source.report_prefix(record["title"], job["period"], summary=summary)
    elif "".join(record["title"].split()) not in {"".join(t.split()) for t in titles}:
        prefix = None
    if (
        prefix is None
        or record["day"] != job["day"]
        or (not report and record["url"] != job["url"])
    ):
        raise ValueError("document not linked to selected evidence")
    # Recheck every public document relationship and amount. Only text extraction is shared.
    pages = document_pages(body)
    checks = inspect(
        pages,
        symbol=news["symbol"],
        titles=titles,
        news=news,
        quarter=quarter if report else None,
        issuer_prefix=prefix,
        legacy=legacy,
        annual=summary,
    )
    if not report and not legacy and tables:
        sales = related_sales(pages, record["title"], record["day"])
        if sales is not None:
            checks["relatedSales"] = sales
    return checks


def _one(reports: Path, job: str, spec: Row, news: Row, quarter: Row | None) -> Row:
    result: Row = dict(job=job, day=spec["day"], started=datetime.now(UTC).isoformat(), error=None)
    stage = "INDEX"
    if job == "report" and spec["period"].endswith("-12-31"):
        result.update(reportKind=SUMMARY, category=ANNUAL_CATEGORY)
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
    reports: Path,
    news: Row,
    quarter: Row | None,
    *,
    detail: Row | None = None,
    emit: Callable[[Row], None] = lambda _: None,
) -> str:
    start = datetime.now(UTC)
    plan = _plan(news["symbol"], news, quarter, detail)
    if start < datetime.fromisoformat(news["cutoff"]) or (
        detail and start < datetime.fromisoformat(detail["decision_time"])
    ):
        raise ValueError("premature document research")
    entries = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(copy_context().run, _one, reports, k, v, news, quarter)
            for k, v in plan.items()
        ]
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
        indexDetail=detail["sha"] if detail else None,
        index=INDEX,
        started=start.isoformat(),
        observed=datetime.now(UTC).isoformat(),
        sources=sorted(entries, key=lambda r: r["job"]),
        **PERMISSIONS,
    )
    sha = save_receipt(reports, GROUP, record).stem
    emit(dict(stage="FINAL", documents=sha, failed=[r["job"] for r in entries if r["error"]]))
    return sha


def load(
    reports: Path, digest: str, news: Row, quarter: Row | None, *, detail: Row | None = None
) -> Row:
    record = read_report(reports, GROUP, digest)
    start = datetime.fromisoformat(record["started"])
    if record.get("indexDetail") is not None:
        if (
            record["version"] != VERSION
            or not detail
            or record["indexDetail"] != detail["sha"]
            or datetime.fromisoformat(detail["decision_time"]) > start
        ):
            raise ValueError("wrong source or clock for supplementary notice")
    else:
        detail = None
    jobs = _plan(news["symbol"], news, quarter, detail)
    end = datetime.fromisoformat(record["observed"])
    if (
        record["version"] not in (VERSION, PRIOR, LEGACY)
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
        _check_summary(item, job, record["version"] == VERSION)
        if "url" in item:
            source.check_url(item["url"], item["day"])
            if item["job"] != "report" and (
                item.get("title") != job["title"] or item["url"] != job["url"]
            ):
                raise ValueError("notice does not match the selected disclosure")
        if "sha" in item:
            sha = item["sha"]
            body = verified(reports / PDF / f"{sha}.pdf", sha)
        else:
            body = b""
        if item["error"]:
            if "checks" in item:
                raise ValueError("failed observation has conclusions")
        elif not body or item["checks"] != _extract(
            item,
            job,
            news,
            quarter,
            body,
            legacy=record["version"] == LEGACY,
            tables=record["version"] == VERSION,
        ):
            raise ValueError("issuer document did not replay")
    return {**record, "sha": digest}


def attach(reports: Path, data: Row, digests: list[str]) -> None:
    center = data["center"]
    if not digests:
        return
    if data["sample"]:
        raise ValueError("cannot attach issuer disclosures to a sample")
    plan: dict[str, str] = {}
    for digest in digests:
        symbol = read_report(reports, GROUP, digest)["symbol"]
        if symbol in plan or symbol not in center.get("research", {}):
            raise ValueError("missing or repeated issuer evidence")
        plan[symbol] = digest

    def check(symbol: str) -> Row:
        news = center["research"][symbol]["news"]
        quarter = center.get("quarterly", {}).get("rows", {}).get(symbol)
        return load(reports, plan[symbol], news, quarter, detail=center["details"].get(symbol))

    # Preserve the existing two-parser budget, isolation, RSS checks and input order.
    if len(plan) == 1:
        documents = {s: check(s) for s in plan}
    else:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="issuer") as pool:
            tasks = {s: pool.submit(copy_context().run, check, s) for s in plan}
            try:
                documents = {s: task.result() for s, task in tasks.items()}
            finally:
                for task in tasks.values():
                    task.cancel()
    center["documents"] = documents
