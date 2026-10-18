from __future__ import annotations

import copy
import hashlib
import io
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from click import unstyle
from pypdf import PdfReader, PdfWriter
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers import cninfo_financial as provider
from ashare_decision_engine.data.providers.cninfo import query_request
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_financial as storage
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.event_text import pdf_pages
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_event_text import pdf_fixture


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


@pytest.fixture
def source(monkeypatch):
    filings, documents, metadata = {}, [], []
    for identifier, profile in provider.FILINGS.items():
        year = profile.period_end.year
        header = (
            f"{year}年度\n{year}年度 {year - 1}年度"
            if profile.period_end.month == 12
            else f"截至{year}年6月30日止六个月期间\n{year}年 {year - 1}年"
        )
        pages = [
            "合并利润表\n金额单位均为人民币百万元\n本集团\n"
            + header
            + "\n营业收入合计 1,234 1,111\n四、营业利润 200 190\n六、净利润 (30) 20",
            "合并利润表(续)\n金额单位均为人民币百万元\n本集团",
        ]
        body = b"%PDF-synthetic-known-source"
        filings[identifier] = replace(
            profile,
            document_sha256=hashlib.sha256(body).hexdigest(),
            page_text_sha256=digest(pages),
            byte_size=len(body),
        )
        now = datetime.now(UTC).isoformat()
        native = {
            "selected_announcement_id": identifier,
            "identity_response": [{"code": "000001", "category": "A股", "orgId": "gssz0000001"}],
            "request": query_request(
                "000001.SZ", profile.publication_date, profile.publication_date, "gssz0000001"
            ),
            "response": {
                "totalAnnouncement": 1,
                "hasMore": False,
                "announcements": [
                    {
                        "announcementId": identifier,
                        "secCode": "000001",
                        "adjunctType": "PDF",
                        "announcementTime": int(
                            datetime.combine(
                                profile.publication_date, datetime.min.time(), provider.SHANGHAI
                            ).timestamp()
                            * 1000
                        ),
                        "announcementTitle": profile.title,
                        "adjunctUrl": f"finalpage/{profile.publication_date}/{identifier}.PDF",
                    }
                ],
            },
            "capture_started_at": now,
            "capture_completed_at": now,
        }
        metadata.append(native)
        documents.append(
            {
                "metadata": native,
                "document_sha256": filings[identifier].document_sha256,
                "byte_size": len(body),
                "selected_pages": pages,
                "download_started_at": now,
                "download_completed_at": now,
            }
        )
    monkeypatch.setattr(provider, "FILINGS", filings)
    value = {
        "profile": provider.PROFILE,
        "parser": provider.PARSER,
        "unit_dictionary": provider.UNIT_DICTIONARY,
        "documents": documents,
        "observed_at": datetime.now(UTC).isoformat(),
    }
    return value, tuple(metadata), body


def test_source_projection_preserves_original_publication_units_and_separate_profit_meaning(source):
    value, _, _ = source
    result = provider.source_result(value)
    assert len(result.rows) == 2
    assert all(
        row["revenue_million_cny"] == "1234" and row["total_net_profit_million_cny"] == "-30"
        for row in result.rows
    )
    assert all(
        row["source_unit"] == "CNY_MILLION" and "n_income_attr_p" not in row for row in result.rows
    )
    assert result.observed_at == datetime.fromisoformat(value["observed_at"])
    assert result.rows[0]["publication_date"] == "2026-03-21"
    assert result.request.model_dump(mode="json")["options"] == value


@pytest.mark.parametrize(
    "change",
    [
        "body_hash",
        "text_hash",
        "duplicate",
        "missing",
        "size_bool",
        "size",
        "future",
        "reversed",
        "scope",
        "revised",
        "truncated",
        "wrong_identity",
        "unit",
        "duplicate_row",
        "missing_row",
        "column_order",
        "period",
        "amount",
    ],
)
def test_source_gaps_and_changed_semantics_fail_closed(source, monkeypatch, change):
    value, _, _ = source
    value = copy.deepcopy(value)
    document = value["documents"][0]
    metadata = document["metadata"]
    if change == "body_hash":
        document["document_sha256"] = "a" * 64
    elif change == "text_hash":
        document["selected_pages"][0] += "\nchanged"
    elif change == "duplicate":
        value["documents"][1] = document
    elif change == "missing":
        value["documents"].pop()
    elif change == "size_bool":
        document["byte_size"] = True
    elif change == "size":
        document["byte_size"] += 1
    elif change == "future":
        value["observed_at"] = "2099-01-01T00:00:00+00:00"
    elif change == "reversed":
        document["download_started_at"] = "2020-01-01T00:00:00+00:00"
    elif change == "scope":
        metadata["request"]["seDate"] = "2026-03-20~2026-03-21"
    elif change == "revised":
        metadata["response"]["announcements"][0]["announcementTitle"] += "(更正后)"
    elif change == "truncated":
        metadata["response"]["hasMore"] = True
    elif change == "wrong_identity":
        metadata["identity_response"][0]["code"] = "000002"
    else:
        page = document["selected_pages"][0]
        if change == "unit":
            page = page.replace("人民币百万元", "人民币千元")
        elif change == "duplicate_row":
            page += "\n营业收入合计 1,234 1,111"
        elif change == "missing_row":
            page = page.replace("六、净利润 (30) 20", "")
        elif change == "column_order":
            page = page.replace("2025年度 2024年度", "2024年度 2025年度")
        elif change == "period":
            page = page.replace("2025年度", "2023年度")
        else:
            page = page.replace("1,234 1,111", "1,23 1,111")
        document["selected_pages"][0] = page
        identifier = metadata["selected_announcement_id"]
        # Exercise the independent semantic gates even with a newly reviewed text pin.
        monkeypatch.setitem(
            provider.FILINGS,
            identifier,
            replace(
                provider.FILINGS[identifier], page_text_sha256=digest(document["selected_pages"])
            ),
        )
    with pytest.raises(ValueError):
        provider.source_result(value)


def test_capture_only_fixed_official_urls_no_credentials_and_no_pdf_body_in_result(
    source, monkeypatch
):
    value, metadata, body = source
    pages = {
        provider.FILINGS[d["metadata"]["selected_announcement_id"]].first_page_index: d[
            "selected_pages"
        ]
        for d in value["documents"]
    }
    monkeypatch.setattr(provider, "selected_pdf_pages", lambda raw, first: pages[first])
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "GET" and request.url.host == "static.cninfo.com.cn"
        assert "token" not in request.headers and "authorization" not in request.headers
        return httpx.Response(200, content=body)

    captured = provider.capture(metadata, transport=httpx.MockTransport(handle))
    assert len(calls) == 2 and len(provider.project(captured)) == 2
    assert "body" not in captured["documents"][0] and "body_hex" not in captured["documents"][0]
    with pytest.raises(ValueError):
        provider.capture(
            (metadata[0], metadata[0]),
            transport=httpx.MockTransport(lambda _: pytest.fail("invalid cohort reached network")),
        )


def test_changed_pdf_or_redirect_is_not_retried(source):
    _, metadata, _ = source
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://example.com/"})

    with pytest.raises(ValueError):
        provider.capture(metadata, transport=httpx.MockTransport(handle))
    assert len(calls) == 1
    with pytest.raises(ValueError, match="changed"):
        provider.capture(
            metadata,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"%PDF-other")),
        )


def two_page_pdf(total=2, padding=0):
    writer = PdfWriter()
    reader = PdfReader(io.BytesIO(pdf_fixture()))
    writer.append_pages_from_reader(reader)
    writer.append_pages_from_reader(reader)
    for _ in range(total - 2):
        writer.add_blank_page(width=300, height=200)
    if padding:
        writer.add_metadata({"/FixturePadding": "x" * padding})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_actual_isolated_parser_reads_selected_pages_without_widening_p10():
    body = two_page_pdf(101)
    assert provider.selected_pdf_pages(body, 0) == ["Research investment planned."] * 2
    with pytest.raises(ValueError):
        pdf_pages(body)
    for body, page in ((two_page_pdf(301), 0), (two_page_pdf(), 1), (b"%PDF-broken", 0)):
        with pytest.raises(ValueError):
            provider.selected_pdf_pages(body, page)


def test_large_actual_pdf_finishes_stdin_delivery_before_waiting_for_output():
    body = two_page_pdf(padding=2_000_000)
    assert len(body) > 2_000_000
    assert provider.selected_pdf_pages(body, 0) == ["Research investment planned."] * 2


def test_postgres_and_bronze_source_replay_never_registers_canonical_fundamentals(
    db, tmp_path, source
):
    value, _, _ = source
    repo = Path(__file__).resolve().parents[1]
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/default.yaml").write_bytes((repo / "configs/default.yaml").read_bytes())
    folder = tmp_path / ".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    first = storage.store_evidence(db, tmp_path, value)
    assert first == storage.store_evidence(
        db, tmp_path, storage.load_evidence(tmp_path, first["capture_sha256"])
    )
    assert (
        first["native_statement_count"] == 2
        and not first["canonical_published"]
        and not first["p3_complete"]
    )
    layout = LakeLayout.from_settings(
        storage.load_settings(tmp_path / "configs/default.yaml"), repo_root=tmp_path
    )
    bronze = load_bronze_result(layout.root, ManifestRef.model_validate(first["bronze_reference"]))
    assert bronze.result == provider.source_result(value)
    assert not list(layout.silver.glob("dataset=fundamental_pit/version=*/manifest.json"))
    saved = db.execute(
        "SELECT source_bytes FROM csmar.public_financial_evidence WHERE capture_sha256=%s",
        (first["capture_sha256"],),
    ).fetchone()[0]
    assert bytes(saved) == canonical_bytes(value)
    db.execute(
        "UPDATE csmar.public_financial_evidence SET source_bytes=%s WHERE capture_sha256=%s",
        (b"{}", first["capture_sha256"]),
    )
    with pytest.raises(ValueError, match="PostgreSQL"):
        storage.store_evidence(db, tmp_path, value)


def test_capture_cli_requires_explicit_network_opt_in(cli_error_colors):
    result = CliRunner().invoke(app, ["csmar", "capture-public-statements", "a" * 64, "b" * 64])
    assert result.exit_code == 2
    assert ("\x1b[" in result.output) is cli_error_colors
    assert "pass --allow-network" in unstyle(result.output)
