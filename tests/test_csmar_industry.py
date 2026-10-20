from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers import csmar_industry as normalizer
from ashare_decision_engine.storage import csmar_industry as storage
from ashare_decision_engine.storage.csmar_contract import _write
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_postgres_state import pg as pg


def payload():
    now = datetime.now(UTC).isoformat()
    data = {
        "version": [{"IndClassifySystemCode": "P0217", "IndClassifySystem": normalizer.SYSTEM_NAME,
                     "ImplementDate": "2019-12-01", "AbandonDate": None, "InstitutionName": "中信证券股份有限公司"}],
        "nodes": [{"INDUSTRYCODE": code, "INDCLASSIFYSYSTEMCODE": "P0217", "INDUSTRYNAME": name,
                   "P_INDUSTRYCODE": parent, "INDUSTRYID": None, "RANK": level}
                  for code, name, parent, level in (("40", "Synthetic sector", "0", 1),
                      ("4020", "Synthetic group", "40", 2), ("402010", "Synthetic leaf", "4020", 3))],
        "membership": [{"InstitutionID": 1, "Symbol": "000001", "IndustryClassificationID": "P0217",
                        "IndustryClassificationName": normalizer.SYSTEM_NAME, "ImplementDate": "2019-12-01",
                        "IndustryCode": "402010", "IndustryName": "Synthetic leaf"}],
        "annual": [{"Symbol": "000001", "EndDate": f"{year}-12-31", "IndustryClassificationID": "P0217",
                    "IndustryClassification": normalizer.SYSTEM_NAME, "IndustryCode1": "40", "IndustryName1": "Synthetic sector",
                    "IndustryCode2": "4020", "IndustryName2": "Synthetic group", "IndustryCode3": "402010", "IndustryName3": "Synthetic leaf"}
                   for year in range(2019, 2026)],
    }
    result = {"profile": normalizer.PROFILE, "publication_basis": "OBSERVED_RESPONSE_PUBLICATION_UPPER_BOUND",
              "history_end": "2026-10-17"}
    titles = {"version": {"ImplementDate": "标准实行日期"}, "membership": {"ImplementDate": "实施开始日期"},
              "nodes": {"RANK": "行业层级", "P_INDUSTRYCODE": "父类行业编码"}, "annual": {}}
    for kind, (table, fields, _) in normalizer.TABLES.items():
        dictionary = [{"field": field, "fieldTitle": titles[kind].get(field, field), "fieldType":
                       "Datetime" if field in {"ImplementDate", "AbandonDate", "EndDate"} else
                       "decimal" if field in {"InstitutionID", "INDUSTRYID", "RANK"} else "Nvarchar"}
                      for field in fields]
        result[kind] = {"format": "csmar.source-candidate-probe.v1", "request": {"table": table,
            "columns": list(fields), "condition": "" if kind == "version" else "INDCLASSIFYSYSTEMCODE='P0217'" if kind == "nodes" else "Symbol='000001' AND IndustryClassificationID='P0217'",
            "startTime": "" if kind == "nodes" else "2019-01-01" if kind == "annual" else "1990-01-01",
            "endTime": "" if kind == "nodes" else "2026-10-17"}, "count": len(data[kind]),
            "response": {"fieldQueryVos": dictionary, "previewDatas": data[kind]},
            "capture_started_at": now, "capture_completed_at": now}
    result["observed_at"] = datetime.now(UTC).isoformat()
    return result


def test_dated_history_and_exact_ancestors_keep_observed_publication_clock():
    value = payload()
    nodes, members = normalizer.normalize(value, run_id="synthetic-industry-run")
    assert len(nodes) == len(members) == 3
    assert [(row.level, row.industry_code) for row in members] == [(1, "40"), (2, "4020"), (3, "402010")]
    assert all(row.taxonomy_version == normalizer.VERSION != "2024" for row in members)
    assert all(row.published_at == datetime.fromisoformat(value["membership"]["capture_completed_at"]) for row in members)
    assert all(row.pit.available_at == datetime.fromisoformat(value["observed_at"]) for row in members)
    assert not members[0].pit.is_available_by(datetime(2025, 1, 1, tzinfo=UTC))
    source = normalizer.source_result(value, DatasetName.INDUSTRY_MEMBERSHIP)
    assert len(source.rows) == 3 and source.request.options["membership"]["count"] == 1


@pytest.mark.parametrize("change", ["count", "dictionary", "meaning", "parent", "cycle", "version", "start", "duplicate", "annual_gap", "annual_conflict", "symbol", "future", "publication_basis"])
def test_changed_source_and_inferred_dates_are_rejected(change):
    value = payload()
    nodes = value["nodes"]["response"]["previewDatas"]
    if change == "count":
        value["nodes"]["count"] += 1
    elif change == "dictionary":
        value["nodes"]["response"]["fieldQueryVos"][0]["fieldType"] = None
    elif change == "meaning":
        value["membership"]["response"]["fieldQueryVos"][4]["fieldTitle"] = "统计截止时间"
    elif change == "parent":
        nodes[2]["P_INDUSTRYCODE"] = "missing"
    elif change == "cycle":
        nodes[1]["P_INDUSTRYCODE"] = "402010"
    elif change == "version":
        value["version"]["response"]["previewDatas"][0]["IndClassifySystem"] = "CITIC 2024"
    elif change == "start":
        value["membership"]["response"]["previewDatas"][0]["ImplementDate"] = "2019-11-30"
    elif change == "duplicate":
        value["membership"]["response"]["previewDatas"] *= 2
        value["membership"]["count"] *= 2
    elif change == "annual_gap":
        value["annual"]["response"]["previewDatas"].pop()
        value["annual"]["count"] -= 1
    elif change == "annual_conflict":
        value["annual"]["response"]["previewDatas"][0]["IndustryCode3"] = "other"
    elif change == "symbol":
        value["membership"]["response"]["previewDatas"][0]["Symbol"] = "000002"
    elif change == "future":
        value["observed_at"] = "2099-01-01T00:00:00+00:00"
    else:
        value["publication_basis"] = "HISTORICAL_DATE_GUESSED_FROM_EFFECTIVE_DATE"
    with pytest.raises(ValueError):
        normalizer.normalize(value, run_id="synthetic-industry-run")


def test_native_change_closes_old_interval_without_using_annual_dates_as_starts():
    value = payload()
    value["nodes"]["response"]["previewDatas"].append({**value["nodes"]["response"]["previewDatas"][-1],
                                                    "INDUSTRYCODE": "402020", "INDUSTRYNAME": "Other synthetic leaf"})
    value["nodes"]["count"] += 1
    value["membership"]["response"]["previewDatas"].append({**value["membership"]["response"]["previewDatas"][0],
        "ImplementDate": "2022-05-01", "IndustryCode": "402020", "IndustryName": "Other synthetic leaf"})
    value["membership"]["count"] += 1
    for row in value["annual"]["response"]["previewDatas"]:
        if row["EndDate"] >= "2022-12-31":
            row.update(IndustryCode3="402020", IndustryName3="Other synthetic leaf")
    _, members = normalizer.normalize(value, run_id="synthetic-industry-run")
    assert len(members) == 6
    assert all(str(row.effective_to) == "2022-05-01" for row in members[:3])
    assert all(str(row.effective_from) == "2022-05-01" for row in members[3:])


def test_postgresql_capture_tamper_is_not_repaired_from_a_private_file(db):
    value = payload()
    digest = storage._capture(db, value)
    assert storage._capture(db, value) == digest
    db.execute("UPDATE csmar.industry_source_capture SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", digest))
    with pytest.raises(ValueError, match="source replay mismatch"):
        storage._capture(db, value)


def test_postgresql_bronze_silver_publication_and_old_receipt_replay(db, pg, tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    (tmp_path/"configs").mkdir()
    (tmp_path/"configs/default.yaml").write_bytes((repo/"configs/default.yaml").read_bytes())
    folder = tmp_path/".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    monkeypatch.setattr(storage, "connect_state_database", lambda _: PostgresStateConnection(pg.root, schema=pg.schema))
    first_value = payload()
    first = storage.publish_industry(db, tmp_path, first_value)
    assert first == storage.publish_industry(db, tmp_path, first_value)
    second = storage.publish_industry(db, tmp_path, payload())
    assert second["capture_sha256"] != first["capture_sha256"]
    assert first == storage.publish_industry(db, tmp_path, first_value)
    assert all(item["row_count"] == 3 for item in first["datasets"].values())
    assert not first["p3_complete"] and not first["historical_publication_time_attested"]
    assert not first["full_expected_universe_attested"] and not first["actionable"]
    from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
    digest = first["capture_sha256"]
    _write(folder, f"industry-source-{digest}.json", canonical_bytes(first_value))
    assert storage.load_source(tmp_path, digest) == first_value
    with pytest.raises(ValueError):
        storage.load_source(tmp_path, "../invalid")
