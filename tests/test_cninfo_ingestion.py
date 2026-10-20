from __future__ import annotations

import copy
from datetime import UTC, date, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from ashare_decision_engine.data.providers import cninfo
from ashare_decision_engine.data.providers.csmar import CsmarError
from test_postgres_state import pg as pg

START, END = date(2025, 1, 2), date(2025, 1, 3)
BODY = b"%PDF-1.7\n"+b"synthetic only\n"*10


def official_row():
    return {"announcementId": "1234567890", "adjunctUrl": "finalpage/2025-01-02/1234567890.PDF",
            "secCode": "000001", "adjunctType": "PDF", "announcementTitle": "Synthetic disclosure",
            "announcementTime": int(datetime(2025, 1, 1, 16, tzinfo=UTC).timestamp()*1000)}


def source_row():
    return {"AnnouncementID": 1234567890, "Symbol": "000001", "DeclareDate": "2025-01-02",
            "Title": "Synthetic disclosure"}


def transport(mutation=None):
    def handle(request):
        assert "Token" not in request.headers and "Authorization" not in request.headers
        if str(request.url) == cninfo.IDENTITY_URL:
            identity = [{"code": "000001", "category": "A股", "orgId": "gssz0000001"}]
            return httpx.Response(200, json=identity*2 if mutation == "identity" else identity)
        if str(request.url) == cninfo.QUERY_URL:
            assert parse_qs(request.content.decode())["stock"] == ["000001,gssz0000001"]
            response = {"announcements": [official_row()], "totalAnnouncement": 1, "hasMore": False}
            if mutation == "count":
                response["totalAnnouncement"] = 2
            elif mutation == "redirect":
                return httpx.Response(302, headers={"Location": "https://untrusted.invalid/"})
            elif mutation == "url":
                response["announcements"][0]["adjunctUrl"] = "https://untrusted.invalid/a.pdf"
            return httpx.Response(200, json=response)
        assert str(request.url) == cninfo.FILE_BASE+official_row()["adjunctUrl"]
        return httpx.Response(200, content=b"x"*4_194_305 if mutation == "budget" else BODY)
    return httpx.MockTransport(handle)


def test_official_identity_query_and_real_byte_hash_are_replayable():
    capture, documents = cninfo.capture("000001.SZ", START, END, transport=transport())
    records = cninfo.normalize(capture, documents, [source_row()], symbol="000001.SZ", start=START, end=END, run_id="synthetic")
    record = records[0]
    import hashlib
    assert record.document_sha256 == hashlib.sha256(BODY).hexdigest()
    assert record.pit.source_record_id == record.document_id == "cninfo:1234567890"
    assert record.publication_time_basis.value == "source_date_end_of_day"
    assert record.pit.available_at == datetime.fromisoformat(capture["capture_completed_at"])
    assert record.byte_size == len(BODY)


@pytest.mark.parametrize("org_id", ["gssz0001234", "9900012345"])
def test_official_issuer_ids_are_used_unchanged_for_another_security(org_id):
    requests = []

    def handle(request):
        requests.append(request)
        assert "Token" not in request.headers and "Authorization" not in request.headers
        if str(request.url) == cninfo.IDENTITY_URL:
            assert parse_qs(request.content.decode())["keyWord"] == ["001234"]
            return httpx.Response(200, json=[{"code": "001234", "category": "A股", "orgId": org_id}])
        if str(request.url) == cninfo.QUERY_URL:
            assert parse_qs(request.content.decode())["stock"] == [f"001234,{org_id}"]
            row = {**official_row(), "secCode": "001234"}
            return httpx.Response(200, json={"announcements": [row], "totalAnnouncement": 1, "hasMore": False})
        assert str(request.url) == cninfo.FILE_BASE+official_row()["adjunctUrl"]
        return httpx.Response(200, content=BODY)

    capture, documents = cninfo.capture("001234.SZ", START, END, transport=httpx.MockTransport(handle))
    native = {**source_row(), "Symbol": "001234"}
    records = cninfo.normalize(capture, documents, [native], symbol="001234.SZ", start=START, end=END, run_id="synthetic")
    assert len(requests) == 3 and records[0].symbols == ("001234.SZ",)
    assert capture["identity_response"][0]["orgId"] == org_id


@pytest.mark.parametrize("org_id", ["990001234", "99000123456", "٩٩٠٠٠١٢٣٤٥",
                                   "9900012345,other", "9900012345&stock=000002", " 9900012345"])
def test_invalid_numeric_issuer_identity_stops_before_disclosure_query(org_id):
    requests = []

    def handle(request):
        requests.append(request)
        assert str(request.url) == cninfo.IDENTITY_URL
        return httpx.Response(200, json=[{"code": "001234", "category": "A股", "orgId": org_id}])

    with pytest.raises(CsmarError):
        cninfo.capture("001234.SZ", START, END, transport=httpx.MockTransport(handle))
    assert len(requests) == 1


@pytest.mark.parametrize("mutation", ["duplicate", "other_security", "other_category"])
def test_numeric_issuer_identity_still_requires_one_exact_a_share_match(mutation):
    rows = [{"code": "001234", "category": "A股", "orgId": "9900012345"}]
    if mutation == "duplicate":
        rows *= 2
    elif mutation == "other_security":
        rows[0]["code"] = "001235"
    else:
        rows[0]["category"] = "B股"

    def handle(request):
        assert str(request.url) == cninfo.IDENTITY_URL
        return httpx.Response(200, json=rows)

    with pytest.raises(CsmarError):
        cninfo.capture("001234.SZ", START, END, transport=httpx.MockTransport(handle))


@pytest.mark.parametrize("mutation", ["identity", "count", "redirect", "url", "budget"])
def test_changed_or_oversized_source_is_rejected_without_network_retry(mutation):
    with pytest.raises(CsmarError):
        cninfo.capture("000001.SZ", START, END, transport=transport(mutation))


@pytest.mark.parametrize("mutation", ["id", "date", "title", "symbol", "body", "missing_document"])
def test_source_conflicts_do_not_become_p3_metadata(mutation):
    capture, documents = cninfo.capture("000001.SZ", START, END, transport=transport())
    native = copy.deepcopy(source_row())
    if mutation == "id":
        native["AnnouncementID"] = 9876543210
    elif mutation == "date":
        native["DeclareDate"] = "2025-01-03"
    elif mutation == "title":
        native["Title"] = "Different"
    elif mutation == "symbol":
        native["Symbol"] = "000002"
    elif mutation == "body":
        documents["1234567890"] = b"not a PDF"
    else:
        documents.clear()
    with pytest.raises(ValueError):
        cninfo.normalize(capture, documents, [native], symbol="000001.SZ", start=START, end=END, run_id="synthetic")


def test_announcement_publisher_registers_real_byte_hash_metadata_in_postgres(pg, tmp_path, monkeypatch):
    from pathlib import Path

    from ashare_decision_engine.storage import announcement_ingestion as storage
    from ashare_decision_engine.storage.announcements import load_announcement_metadata_history
    from ashare_decision_engine.storage.csmar_contract import _folder
    from ashare_decision_engine.storage.state_connection import PostgresStateConnection

    official, documents = cninfo.capture("000001.SZ", START, END, transport=transport())
    fields = ["AnnouncementID", "DeclareDate", "FullDeclareDate", "Title", "Symbol", "SecurityTypeID", "SecurityType"]
    native = {**source_row(), "FullDeclareDate": "2025-01-02 00:00:00", "SecurityTypeID": "P50100", "SecurityType": "A股"}
    probe = {"request": {"table": "ANN_Security", "columns": fields, "condition": "Symbol='000001'",
                          "startTime": str(START), "endTime": str(END)}, "count": 1,
             "response": {"previewDatas": [native]}}
    (tmp_path/"configs").mkdir()
    (tmp_path/"configs/default.yaml").write_bytes((Path(__file__).resolve().parents[1]/"configs/default.yaml").read_bytes())
    _folder(tmp_path, create=True)
    monkeypatch.setattr(storage, "_probe", lambda *args: (probe, datetime(2025, 1, 4, tzinfo=UTC)))
    monkeypatch.setattr(storage, "capture", lambda *args: (official, documents))
    monkeypatch.setattr(storage, "connect_state_database", lambda _: PostgresStateConnection(pg.root, schema=pg.schema))
    receipt = storage.ingest_matched_announcements(tmp_path, "a"*64)
    assert receipt["row_count"] == 1 and not receipt["body_retained"] and not documents
    records = load_announcement_metadata_history(tmp_path/"data/silver"/receipt["reference"]["path"], expected_manifest_sha256=receipt["reference"]["sha256"])
    assert records[0].byte_size == len(BODY)
    assert pg.execute("SELECT count(*) AS n FROM dataset_versions").fetchone()["n"] == 1
    assert not list(tmp_path.rglob("*.pdf"))
    probe["response"]["previewDatas"][0]["unexpected"] = "drift"
    monkeypatch.setattr(storage, "capture", lambda *args: pytest.fail("schema drift reached network"))
    with pytest.raises(ValueError, match="projection/count"):
        storage.ingest_matched_announcements(tmp_path, "a"*64)
