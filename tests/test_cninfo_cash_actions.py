# ruff: noqa: RUF001
# Exact source-language punctuation is intentional in these synthetic notices.
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import httpx
import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers import cninfo_cash_actions as provider
from ashare_decision_engine.data.providers.cninfo import SHANGHAI, query_request
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_cash_actions as storage
from test_cninfo_financial import two_page_pdf
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

ROOT = Path(__file__).resolve().parents[1]


def row(identifier, title, day):
    return {
        "announcementId": identifier,
        "secCode": "000001",
        "adjunctType": "PDF",
        "announcementTitle": title,
        "adjunctUrl": f"finalpage/{day}/{identifier}.PDF",
        "announcementTime": int(datetime.combine(day, time(), SHANGHAI).timestamp() * 1000),
    }


@pytest.fixture
def source(monkeypatch):
    now = datetime.now(UTC)
    begin, end = (now - timedelta(seconds=3)).isoformat(), (now - timedelta(seconds=2)).isoformat()
    intervals = []
    day = provider.POPULATION_START
    while day <= provider.POPULATION_END:
        last = min(day + timedelta(days=30), provider.POPULATION_END)
        intervals.append((day, last, []))
        day = last + timedelta(days=1)
    for index in range(149):
        first, _, rows = intervals[index % len(intervals)]
        rows.append(row(str(5000000000 + index), "合成普通公司公告", first))
    documents, bodies, pages_by_body, profiles = [], {}, {}, {}
    for identifier, profile in provider.NOTICES.items():
        next(rows for first, last, rows in intervals if first <= profile.published <= last).append(
            row(identifier, profile.title, profile.published)
        )
        record = profile.published + timedelta(days=10)
        ex = record + timedelta(days=1)
        payment = f"{ex.year}年{ex.month}月{ex.day}日"
        issuer = (
            (
                "2、以下A股股东的现金红利由本公司自行派发：序号股东账号股东名称"
                "108*****735示例自派股东在权益分派业务申请期间，责任由公司承担。"
            )
            if profile.issuer_direct
            else ""
        )
        text = (
            f"证券代码：000001 {profile.title}\n一、方案 每10股全年累计99.0000元。"
            "本次实施的分配方案与董事会审议通过的分配方案一致。不送红股，不以公积金转增股本。"
            "二、本次实施的权益分派方案以公司现有总股本1,000股为基数，"
            "向全体股东每10股派1.2300元人民币现金（含税；差别化税率）。"
            f"三、股权登记日与除权除息日本次股权登记日为：{record.year}年{record.month}月{record.day}日，"
            f"除权除息日为：{ex.year}年{ex.month}月{ex.day}日。四、对象全体股东。"
            f"五、权益分派方法1、委托中登代派的A股股东现金红利将于{payment}划入账户。"
            f"{issuer}六、咨询机构。"
        )
        pages = [text] + ["合成续页"] * (profile.pages - 1)
        body = b"%PDF-synthetic-" + identifier.encode()
        profiles[identifier] = replace(
            profile,
            document_sha256=hashlib.sha256(body).hexdigest(),
            pages_sha256=hashlib.sha256(canonical_bytes(pages)).hexdigest(),
            byte_size=len(body),
        )
        bodies[identifier] = body
        pages_by_body[body] = pages
        documents.append(
            {
                "source_announcement_id": identifier,
                "source_url": f"https://static.cninfo.com.cn/finalpage/{profile.published}/{identifier}.PDF",
                "document_sha256": profiles[identifier].document_sha256,
                "byte_size": len(body),
                "page_texts": pages,
                "download_started_at": (now - timedelta(seconds=1)).isoformat(),
                "download_completed_at": now.isoformat(),
            }
        )
    components = []
    for subset in (intervals[:15], intervals[15:]):
        attempts, accepted = [], []
        for first, last, rows in subset:
            attempts.append(
                {
                    "start": str(first),
                    "end": str(last),
                    "request": query_request("000001.SZ", first, last, "gssz0000001"),
                    "response": {
                        "announcements": rows,
                        "totalAnnouncement": len(rows),
                        "hasMore": False,
                    },
                    "capture_started_at": begin,
                    "capture_completed_at": end,
                }
            )
            accepted.append(
                {
                    "start": str(first),
                    "end": str(last),
                    "attempt_index": len(attempts) - 1,
                    "count": len(rows),
                }
            )
        components.append(
            {
                "symbol": "000001.SZ",
                "start": str(subset[0][0]),
                "end": str(subset[-1][1]),
                "identity_request": {"keyWord": "000001", "maxNum": "10"},
                "identity_response": [
                    {"code": "000001", "category": "A股", "orgId": "gssz0000001"}
                ],
                "capture_started_at": begin,
                "capture_completed_at": end,
                "query_attempts": attempts,
                "accepted_intervals": accepted,
                "native_metadata_count": sum(item["count"] for item in accepted),
            }
        )
    monkeypatch.setattr(provider, "NOTICES", profiles)
    return (
        {
            "profile": provider.PROFILE,
            "parser": provider.PARSER,
            "unit_rule": provider.UNIT_RULE,
            "population": components,
            "documents": documents,
            "observed_at": now.isoformat(),
        },
        bodies,
        pages_by_body,
    )


def prepare(tmp_path):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/default.yaml").write_bytes((ROOT / "configs/default.yaml").read_bytes())
    (tmp_path / ".local/csmar/contract-evidence").mkdir(parents=True, mode=0o700)


def test_current_cash_and_qualified_channel_dates_are_preserved(source):
    result = provider.source_result(source[0])
    assert (
        len(result.rows) == 4 and len(provider.population_records(source[0]["population"])) == 153
    )
    assert all(
        r["cash_per_ten_source_cny"] == "1.2300"
        and Decimal(r["gross_cash_per_existing_share_cny"]) == Decimal("0.123")
        for r in result.rows
    )
    assert sum(bool(r["issuer_direct_payees"]) for r in result.rows) == 2
    assert all(r["issuer_direct_cash_payment_date"] is None for r in result.rows)
    assert {r["issuer_direct_date_basis"] for r in result.rows} == {"NOT_APPLICABLE", "NOT_STATED"}
    assert all(r["source_lifecycle_status"] == "IMPLEMENTATION_ANNOUNCED" for r in result.rows)
    with localcontext() as context:
        context.prec = 2
        assert provider.source_result(source[0]) == result


@pytest.mark.parametrize(
    "confirmation",
    [
        "本次实施的分配方案与股东会审议通过的分配方案一致",
        "本次权益分配方案内容与公司第十三届董事会第七次会议审议通过的分配方案一致",
    ],
)
def test_reviewed_governance_wording_variants_preserve_explicit_consistency(
    source, monkeypatch, confirmation
):
    value = copy.deepcopy(source[0])
    doc = value["documents"][0]
    doc["page_texts"][0] = doc["page_texts"][0].replace(
        "本次实施的分配方案与董事会审议通过的分配方案一致", confirmation
    )
    identifier = doc["source_announcement_id"]
    monkeypatch.setitem(
        provider.NOTICES,
        identifier,
        replace(
            provider.NOTICES[identifier],
            pages_sha256=hashlib.sha256(canonical_bytes(doc["page_texts"])).hexdigest(),
        ),
    )
    assert len(provider.source_result(value).rows) == 4


def test_reviewed_interim_share_basis_wording_retains_existing_share_count(source, monkeypatch):
    value = copy.deepcopy(source[0])
    doc = value["documents"][-1]
    doc["page_texts"][0] = doc["page_texts"][0].replace(
        "以公司现有总股本1,000股为基数", "公司以总股本1,000股为基数"
    )
    identifier = doc["source_announcement_id"]
    monkeypatch.setitem(
        provider.NOTICES,
        identifier,
        replace(
            provider.NOTICES[identifier],
            pages_sha256=hashlib.sha256(canonical_bytes(doc["page_texts"])).hexdigest(),
        ),
    )
    assert provider.source_result(value).rows[-1]["source_current_total_shares"] == "1000"


@pytest.mark.parametrize(
    "change",
    [
        "missing_doc",
        "duplicate_doc",
        "body",
        "pages",
        "size_bool",
        "future",
        "backdate",
        "profile",
        "metadata_title",
        "publication_clock",
        "metadata_count_bool",
        "truncated",
        "gap",
        "duplicate_id",
    ],
)
def test_source_tampering_and_incomplete_population_fail_closed(source, change):
    value = copy.deepcopy(source[0])
    doc = value["documents"][0]
    component = value["population"][0]
    if change == "missing_doc":
        value["documents"].pop()
    elif change == "duplicate_doc":
        value["documents"][1] = doc
    elif change == "body":
        doc["document_sha256"] = "a" * 64
    elif change == "pages":
        doc["page_texts"][0] += "changed"
    elif change == "size_bool":
        doc["byte_size"] = True
    elif change == "future":
        value["observed_at"] = "2099-01-01T00:00:00+00:00"
    elif change == "backdate":
        value["observed_at"] = (
            datetime.fromisoformat(doc["download_started_at"]) - timedelta(seconds=1)
        ).isoformat()
    elif change == "profile":
        value["profile"] = "unknown.v1"
    elif change in {"metadata_title", "publication_clock"}:
        selected = next(
            r
            for c in value["population"]
            for a in c["query_attempts"]
            for r in a["response"]["announcements"]
            if r["announcementId"] == doc["source_announcement_id"]
        )
        if change == "metadata_title":
            selected["announcementTitle"] += "（更正）"
        else:
            selected["announcementTime"] += 86400000
    elif change == "metadata_count_bool":
        component["accepted_intervals"][0]["count"] = True
    elif change == "truncated":
        component["query_attempts"][0]["response"]["hasMore"] = True
    elif change == "gap":
        component["accepted_intervals"][0]["start"] = "2025-01-02"
    else:
        component["query_attempts"][0]["response"]["announcements"][1]["announcementId"] = (
            component["query_attempts"][0]["response"]["announcements"][0]["announcementId"]
        )
    with pytest.raises(ValueError):
        provider.source_result(value)


@pytest.mark.parametrize(
    "change", ["per_hundred", "net_tax", "stock", "duplicate_cash", "direct_date_as_name"]
)
def test_independent_semantics_reject_newly_pinned_bad_source_text(source, monkeypatch, change):
    value = copy.deepcopy(source[0])
    doc = value["documents"][1 if change == "direct_date_as_name" else 0]
    text = doc["page_texts"][0]
    if change == "per_hundred":
        text = text.replace("向全体股东每10股", "向全体股东每100股")
    elif change == "net_tax":
        text = text.replace("现金（含税；", "现金（税后；")
    elif change == "stock":
        text = text.replace("不送红股", "每10股送1股")
    elif change == "duplicate_cash":
        text = text.replace(
            "三、股权登记日", "向全体股东每10股派1.2300元人民币现金（含税；三、股权登记日"
        )
    else:
        text = text.replace("示例自派股东", "示例自派股东将于2027年1月1日支付")
    doc["page_texts"][0] = text
    identifier = doc["source_announcement_id"]
    monkeypatch.setitem(
        provider.NOTICES,
        identifier,
        replace(
            provider.NOTICES[identifier],
            pages_sha256=hashlib.sha256(canonical_bytes(doc["page_texts"])).hexdigest(),
        ),
    )
    with pytest.raises(ValueError):
        provider.source_result(value)


def test_capture_only_four_fixed_official_urls_without_credentials(source, monkeypatch):
    value, bodies, pages = source
    calls = []
    monkeypatch.setattr(provider, "document_pages", lambda body: pages[body])

    def handler(request):
        calls.append(request)
        assert request.url.host == "static.cninfo.com.cn" and request.method == "GET"
        assert "authorization" not in request.headers and "token" not in request.headers
        return httpx.Response(200, content=bodies[request.url.path.rsplit("/", 1)[-1][:-4]])

    captured = provider.capture(value["population"], transport=httpx.MockTransport(handler))
    assert len(calls) == len(provider.project(captured)) == 4
    assert all("body" not in d for d in captured["documents"])
    invalid = copy.deepcopy(value["population"])
    invalid[0]["accepted_intervals"].pop()
    with pytest.raises(ValueError):
        provider.capture(
            invalid,
            transport=httpx.MockTransport(
                lambda _: pytest.fail("invalid population reached network")
            ),
        )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "https://example.com"}),
        httpx.Response(200, content=b"%PDF-other"),
    ],
)
def test_redirect_and_changed_document_stop_without_retry(source, response):
    calls = []

    def handler(request):
        calls.append(request)
        return response

    with pytest.raises(ValueError):
        provider.capture(source[0]["population"], transport=httpx.MockTransport(handler))
    assert len(calls) == 1


def test_zero_result_interval_keeps_explicit_coverage_without_inventing_rows(source):
    value = copy.deepcopy(source[0])
    component = value["population"][0]
    first, second = component["query_attempts"][:2]
    moved = first["response"]["announcements"]
    target_day = datetime.fromisoformat(second["start"]).date()
    for record in moved:
        record["announcementTime"] = int(
            datetime.combine(target_day, time(), SHANGHAI).timestamp() * 1000
        )
        record["adjunctUrl"] = f"finalpage/{target_day}/{record['announcementId']}.PDF"
    first["response"] = {"totalAnnouncement": 0, "hasMore": False, "announcements": None}
    second["response"]["announcements"].extend(moved)
    second["response"]["totalAnnouncement"] += len(moved)
    component["accepted_intervals"][0]["count"] = 0
    component["accepted_intervals"][1]["count"] += len(moved)
    assert len(provider.population_records(value["population"])) == 153
    assert len(provider.source_result(value).rows) == 4


def test_interrupted_first_storage_recovers_same_capture_without_network(
    db, tmp_path, source, monkeypatch
):
    prepare(tmp_path)
    original = storage.publish_bronze_result

    def unavailable(**kwargs):
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(storage, "publish_bronze_result", unavailable)
    with pytest.raises(OSError, match="publication failure"):
        storage.store_evidence(db, tmp_path, source[0])
    digest = hashlib.sha256(canonical_bytes(source[0])).hexdigest()
    assert db.execute("SELECT count(*) FROM csmar.public_cash_action_evidence").fetchone()[0] == 1
    monkeypatch.setattr(storage, "publish_bronze_result", original)
    monkeypatch.setattr(storage, "capture", lambda *args: pytest.fail("recovery reached network"))
    receipt = storage.import_evidence(db, tmp_path, digest)
    assert receipt["capture_sha256"] == digest and receipt["native_document_count"] == 4
    assert db.execute("SELECT count(*) FROM csmar.public_cash_action_evidence").fetchone()[0] == 1


def test_invalid_source_fails_before_storage_or_private_file_creation(tmp_path, source):
    class NoWrites:
        def transaction(self):
            pytest.fail("invalid source reached SQL")

    invalid = copy.deepcopy(source[0])
    invalid["documents"].pop()
    with pytest.raises(ValueError):
        storage.store_evidence(NoWrites(), tmp_path, invalid)
    assert not list(tmp_path.iterdir())


def test_native_postgres_bronze_and_report_replay_without_silver_or_registration(
    db, tmp_path, source
):
    prepare(tmp_path)
    first = storage.store_evidence(db, tmp_path, source[0])
    sha = first["capture_sha256"]
    assert (
        storage.store_evidence(db, tmp_path, source[0])
        == storage.replay_evidence(db, tmp_path, sha)
        == first
    )
    assert first["native_document_count"] == 4 and first["native_metadata_count"] == 153
    assert all(
        first[k] is False
        for k in (
            "canonical_published",
            "operationally_registered",
            "p3_complete",
            "actionable",
            "execution_authorized",
        )
    )
    assert bytes(
        db.execute("SELECT source_bytes FROM csmar.public_cash_action_evidence").fetchone()[0]
    ) == canonical_bytes(source[0])
    assert not list((tmp_path / "data/silver").rglob("*.parquet"))
    report = Path(first["report_path"]).read_text()
    assert "未写明" in report and "1.2300" in report and "99.0000" not in report
    db.execute("DELETE FROM csmar.public_cash_action_evidence")
    with pytest.raises(ValueError, match="PostgreSQL"):
        storage.replay_evidence(db, tmp_path, sha)
    with pytest.raises(ValueError, match="PostgreSQL"):
        storage.import_evidence(db, tmp_path, sha)
    assert db.execute("SELECT count(*) FROM csmar.public_cash_action_evidence").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["sql", "receipt", "report", "source"])
def test_storage_corruption_is_not_repaired(db, tmp_path, source, change):
    prepare(tmp_path)
    first = storage.store_evidence(db, tmp_path, source[0])
    sha = first["capture_sha256"]
    folder = tmp_path / ".local/csmar/contract-evidence"
    if change == "sql":
        db.execute("UPDATE csmar.public_cash_action_evidence SET source_bytes=%s", (b"{}",))
    elif change == "report":
        Path(first["report_path"]).write_bytes(b"changed")
    elif change == "source":
        (folder / f"cash-action-source-{sha}.json").write_bytes(b"{}")
    else:
        p = folder / f"cash-action-receipt-{sha}.json"
        v = json.loads(p.read_bytes())
        v["canonical_published"] = True
        p.write_bytes(canonical_bytes(v))
    with pytest.raises(ValueError):
        storage.replay_evidence(db, tmp_path, sha)


def test_short_notice_reader_has_separate_page_byte_and_timeout_limits(monkeypatch):
    assert len(provider.document_pages(two_page_pdf())) == 2
    with pytest.raises(ValueError):
        provider.document_pages(two_page_pdf(total=9))
    with pytest.raises(ValueError):
        provider.document_pages(b"%PDF-" + b"x" * 1_048_576)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("worker", 12)

    monkeypatch.setattr(provider.subprocess, "run", timeout)
    with pytest.raises(ValueError, match="timed out"):
        provider.document_pages(two_page_pdf())


def test_capture_cli_rejects_network_before_private_setup(cli_error_colors):
    result = CliRunner().invoke(app, ["csmar", "capture-public-actions", "a" * 64])
    assert result.exit_code == 2 and "pass --allow-network" in unstyle(result.output)
    assert ("\x1b[" in result.output) is cli_error_colors


@pytest.mark.parametrize(
    "command,operation",
    [
        ("capture-public-actions", "capture_evidence"),
        ("store-public-actions", "import_evidence"),
        ("replay-public-actions", "replay_evidence"),
    ],
)
def test_official_source_failures_do_not_suggest_csmar_login_or_expose_details(
    monkeypatch, tmp_path, command, operation
):
    from ashare_decision_engine.interfaces import csmar_cli
    from ashare_decision_engine.storage import postgres

    def fail(*args, **kwargs):
        raise ValueError("private-sentinel-details")

    monkeypatch.setattr(csmar_cli, "_root", lambda _: tmp_path)
    monkeypatch.setattr(postgres, "connect", lambda _: nullcontext(object()))
    monkeypatch.setattr(storage, operation, fail)
    args = ["csmar", command, "a" * 64]
    if command == "capture-public-actions":
        args.append("--allow-network")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "Official cash-notice" in result.output
    assert "private-sentinel" not in result.output and "login" not in result.output
