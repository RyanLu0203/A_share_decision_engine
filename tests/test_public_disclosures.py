"""Synthetic issuer lookups and metadata only. No attachments or network access."""

import json
from datetime import date, datetime
from functools import partial
from unittest.mock import patch
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from ashare_decision_engine.data.providers import public_disclosures as notices

DAY = date(2025, 1, 2)
ZONE = ZoneInfo("Asia/Shanghai")
ISSUER = {"code": "000001", "category": "A股", "orgId": "gssz0000001"}
ITEM = {
    "day": "2024-12-27",
    "id": "1234567890",
    "title": "合成测试公告",
    "url": "https://static.cninfo.com.cn/finalpage/2024-12-27/1234567890.PDF",
}


def _row(day: str = ITEM["day"], key: str = ITEM["id"]) -> dict[str, object]:
    return {
        "secCode": ISSUER["code"],
        "orgId": ISSUER["orgId"],
        "announcementId": key,
        "announcementTime": int(datetime.fromisoformat(day).replace(tzinfo=ZONE).timestamp())
        * 1000,
        "announcementTitle": ITEM["title"],
        "adjunctType": "PDF",
        "adjunctUrl": f"finalpage/{day}/{key}.PDF",
        "announcementContent": "content must not enter results",
    }


def _page(*rows: dict[str, object]) -> dict[str, object]:
    return {"hasMore": False, "totalAnnouncement": len(rows), "announcements": list(rows)}


def _mock(
    monkeypatch: pytest.MonkeyPatch, lookup: object, page: object
) -> list[dict[str, list[str]]]:
    forms: list[dict[str, list[str]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == (
            notices.IDENTITY_URL if not forms else notices.ENDPOINTS["cninfo"]
        )
        forms.append(parse_qs(request.content.decode()))
        data = lookup if len(forms) == 1 else page
        return httpx.Response(200, json=data)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handle))
    )
    return forms


@pytest.mark.parametrize(
    ("symbol", "org", "column"),
    [("000001.SZ", "gssz0000001", "szse"), ("600000.SH", "gssh0600000", "sse")],
)
def test_bound_identity_sorted_metadata_and_offline_replay(
    monkeypatch: pytest.MonkeyPatch, symbol: str, org: str, column: str
) -> None:
    code = symbol[:6]
    issuer = ISSUER | {"code": code, "orgId": org}
    rows = [
        row | {"secCode": code, "orgId": org}
        for row in [_row("2025-01-02", "1234567888"), _row(key="1234567891"), _row()]
    ]
    forms = _mock(monkeypatch, [issuer | {"category": "债券"}, issuer], _page(*rows))
    result = notices.fetch_disclosures(symbol, DAY)
    assert "content must not enter" not in result["disclosures"]
    verified = notices.validate_disclosures(result, DAY)
    assert verified[0] == ITEM
    assert [row["id"] for row in verified] == [ITEM["id"], "1234567891", "1234567888"]
    identity, query = forms
    assert identity == {"keyWord": [code], "maxNum": ["10"]}
    assert query["column"] == [column]
    assert query["stock"] == [f"{code},{org}"]
    assert query["seDate"] == ["2024-12-27~2025-01-02"]
    assert query["pageSize"] == ["30"]
    reversed_json = json.dumps(
        verified[::-1], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    with pytest.raises(ValueError, match="noncanonical"):
        notices.validate_disclosures({"disclosures": reversed_json}, DAY)


@pytest.mark.parametrize("empty", [None, []])
def test_confirmed_empty_page(monkeypatch: pytest.MonkeyPatch, empty: object) -> None:
    _mock(monkeypatch, [ISSUER], _page() | {"announcements": empty})
    assert notices.fetch_disclosures("000001.SZ", DAY) == {"disclosures": "[]"}


def test_response_limit_stops_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    forms = _mock(monkeypatch, [ISSUER | {"junk": "x" * 131072}], _page())
    with pytest.raises(ValueError, match="budget"):
        notices.fetch_disclosures("000001.SZ", DAY)
    assert len(forms) == 1


def test_today_is_unfinished_in_shanghai(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock(monkeypatch, [ISSUER], _page(_row("2025-01-02", "1234567891"), _row()))
    with patch.object(notices, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2025, 1, 2, 16, tzinfo=ZONE)
        result = notices.fetch_disclosures("000001.SZ", DAY)
    assert notices.validate_disclosures(result, DAY) == [ITEM]


@pytest.mark.parametrize(
    "lookup",
    [
        [],
        [ISSUER, ISSUER],
        [ISSUER | {"category": "债券"}],
        [ISSUER | {"code": "000002"}],
        [ISSUER | {"orgId": "a,other"}],
        [ISSUER | {"orgId": None}],
        [None],
    ],
)
def test_issuer_failure_stops_before_search(
    monkeypatch: pytest.MonkeyPatch, lookup: object
) -> None:
    forms = _mock(monkeypatch, lookup, _page())
    with pytest.raises(ValueError):
        notices.fetch_disclosures("000001.SZ", DAY)
    assert len(forms) == 1


@pytest.mark.parametrize(
    "page",
    [
        {"hasMore": False, "totalAnnouncement": 0},
        _page() | {"hasMore": True},
        _page() | {"totalAnnouncement": False},
        _page() | {"totalRecordNum": 1},
        _page() | {"totalAnnouncement": 31},
        _page() | {"totalAnnouncement": 1},
        _page(_row() | {"secCode": "000002"}),
        _page(_row() | {"orgId": "gssh0600000"}),
        _page(_row() | {"adjunctType": "HTML"}),
        _page(_row() | {"announcementTime": True}),
        _page(_row() | {"adjunctUrl": "finalpage/2024-12-28/1234567890.PDF"}),
        _page(_row(), _row()),
        _page(_row("2024-12-26")),
        _page(_row("2025-01-03")),
    ],
)
def test_never_accept_incomplete_or_unrelated_pages(
    monkeypatch: pytest.MonkeyPatch, page: object
) -> None:
    _mock(monkeypatch, [ISSUER], page)
    with pytest.raises(ValueError):
        notices.fetch_disclosures("000001.SZ", DAY)


@pytest.mark.parametrize(
    "records",
    [
        [ITEM, ITEM],
        [ITEM | {"extra": "x"}],
        [ITEM | {"id": 1234567890}],
        [ITEM | {"id": "\uff11" * 10}],
        [ITEM | {"day": "20241227"}],
        [ITEM | {"day": "2024-12-26"}],
        [ITEM | {"day": "2025-01-03"}],
        [ITEM | {"url": ITEM["url"] + "?secret"}],
        [ITEM | {"url": ITEM["url"].replace(".cn/", ".cn.invalid/")}],
        [ITEM | {"url": ITEM["url"].replace("1234567890", "1234567891")}],
        [ITEM | {"title": "<b>HTML</b>"}],
        [ITEM | {"title": "bad\nheading"}],
        [ITEM | {"title": "[link](https://example.org)"}],
        [ITEM | {"title": "bad\u202etitle"}],
        [ITEM | {"title": "   "}],
        [ITEM | {"title": "x" * 513}],
    ],
)
def test_reject_tampered_index_offline(records: object) -> None:
    text = json.dumps(records, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    with pytest.raises(ValueError):
        notices.validate_disclosures({"disclosures": text}, DAY)


@pytest.mark.parametrize(
    "payload",
    [
        {"disclosures": "[]", "extra": ""},
        {"disclosures": "[ ]"},
        {"disclosures": '[{"day":"fake","day":"another"}]'},
        {"disclosures": "{}"},
    ],
)
def test_require_canonical_envelope(payload: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        notices.validate_disclosures(payload, DAY)


def test_annual_index_isolated_from_news_and_tied_to_one_day(monkeypatch):
    forms = _mock(monkeypatch, [ISSUER], _page(_row(DAY.isoformat())))
    data = notices.fetch_annual_index("000001.SZ", DAY)
    assert notices.validate_disclosures(data, DAY)[0]["day"] == DAY.isoformat()
    assert forms[1]["seDate"] == ["2025-01-02~2025-01-02"]
    assert forms[1]["category"] == ["category_ndbg_szsh"]
    assert forms[1]["stock"] == ["000001,gssz0000001"]
    forms = _mock(monkeypatch, [ISSUER], _page(_row()))
    with pytest.raises(ValueError, match="different filing date"):
        notices.fetch_annual_index("000001.SZ", DAY)
    forms = _mock(monkeypatch, [ISSUER], _page(_row()))
    data = notices.fetch_disclosures("000001.SZ", DAY)
    assert notices.validate_disclosures(data, DAY) == [ITEM]
    assert forms[1].get("category") in (None, [""])
    assert forms[1]["seDate"] == ["2024-12-27~2025-01-02"]
