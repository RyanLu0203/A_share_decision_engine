from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ashare_decision_engine.data.fundamental_metric_resources import (
    load_fundamental_metric_dictionary_resource,
)
from ashare_decision_engine.data.fundamental_metrics import (
    validate_fundamental_revision_completeness,
)
from ashare_decision_engine.data.fundamentals import StatementType, fundamental_statement_at
from ashare_decision_engine.data.normalizers.cninfo_nonbank_financial import (
    DICTIONARY_FILE,
    DICTIONARY_SHA256,
    PROFILE,
    normalize_original_statements,
)
from ashare_decision_engine.data.providers import cninfo_nonbank_financial as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_nonbank_fundamentals as storage
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.fundamentals import load_fundamental_fact_history
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

REPO = Path(__file__).resolve().parents[1]


def dictionary():
    return load_fundamental_metric_dictionary_resource(REPO / "configs" / DICTIONARY_FILE, expected_sha256=DICTIONARY_SHA256)


@pytest.fixture
def source(monkeypatch, tmp_path):
    filings, documents, pdf_paths, parsed = {}, [], {}, {}
    for identifier, profile in provider.FILINGS.items():
        body = b"%PDF-synthetic-nonbank-" + identifier.encode()
        pairs = []
        for first, _ in profile.page_pairs:
            lines = ["合并资产负债表", "合并利润表", "合并现金流量表", "单位：元"]  # noqa: RUF001
            for field, index, _ in profile.metrics:
                if first != index:
                    continue
                label, value = {
                    "total_assets_cny": ("资产总计", "2000.00"),
                    "revenue_cny": ("其中：营业收入", "1000.00"),  # noqa: RUF001
                    "operating_profit_cny": ("三、营业利润（亏损以“－”号填列）", "20.00"),  # noqa: RUF001
                    "consolidated_net_profit_cny": ("五、净利润（净亏损以“－”号填列）", "5.00"),  # noqa: RUF001
                    "attributable_net_profit_cny": ("1.归属于母公司股东的净利润", "4.00"),
                    "operating_cash_flow_net_cny": ("经营活动产生的现金流量净额", "-30.00"),
                }[field]
                lines.append(f"{label} {value} 777.00")
            pages = ["\n".join(lines), "合并报表续页"]
            pairs.append({"first_page_index": first, "pages": pages})
            parsed[body, first] = pages
        filings[identifier] = replace(profile, document_sha256=hashlib.sha256(body).hexdigest(), byte_size=len(body),
            page_pairs=tuple((x["first_page_index"], hashlib.sha256(canonical_bytes(x["pages"])).hexdigest()) for x in pairs))
        now = datetime.now(UTC).isoformat()
        documents.append({"metadata": {"announcementId": identifier, "secCode": "001356", "orgId": "9900056292",
            "announcementTitle": profile.title, "adjunctType": "PDF",
            "adjunctUrl": f"finalpage/{profile.publication_date}/{identifier}.PDF",
            "announcementTime": int(datetime.combine(profile.publication_date, datetime.min.time(), provider.SHANGHAI).timestamp() * 1000)},
            "metadata_observed_at": now, "document_sha256": filings[identifier].document_sha256,
            "byte_size": len(body), "selected_page_pairs": pairs,
            "download_started_at": now, "download_completed_at": now})
        pdf_paths[identifier] = tmp_path / f"{identifier}.pdf"
        pdf_paths[identifier].write_bytes(body)
    monkeypatch.setattr(provider, "FILINGS", filings)
    monkeypatch.setattr(storage, "FILINGS", filings)
    monkeypatch.setattr(storage, "selected_pdf_pages", lambda raw, index: parsed[raw, index])
    payload = {"profile": provider.PROFILE, "parser": provider.PARSER, "unit_dictionary": provider.UNIT_DICTIONARY,
        "documents": documents, "observed_at": datetime.now(UTC).isoformat()}
    return payload, pdf_paths


def prepare(tmp_path):
    folder = tmp_path / ".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    (tmp_path / "configs").mkdir()
    for name in ["default.yaml", DICTIONARY_FILE]:
        (tmp_path / "configs" / name).write_bytes((REPO / "configs" / name).read_bytes())


def test_current_yuan_columns_preserve_statement_periods_profit_ownership_and_pit(source):
    payload, _ = source
    result = provider.source_result(payload)
    facts = normalize_original_statements(payload, dictionary(), normalized_at=datetime.now(UTC))
    assert len(result.rows) == 2 and len(facts) == 12
    assert {f.period_end.year for f in facts} == {2025, 2026}
    assert all(f.source_company_type == "nonbank" for f in facts)
    assert {f.metric: f.value for f in facts} == {"total_assets": Decimal("2000"), "revenue": Decimal("1000"),
        "operate_profit": Decimal("20"), "net_profit": Decimal("5"), "n_income_attr_p": Decimal("4"), "n_cashflow_act": Decimal("-30")}
    assert all(f.pit.available_at == result.observed_at and f.pit.observed_at == result.observed_at for f in facts)
    for f in facts:
        assert (f.period_start == f.period_end) == (f.statement_type is StatementType.BALANCE_SHEET)
    for identity in {f.statement_identity for f in facts}:
        assert len(fundamental_statement_at(facts, result.observed_at, identity=identity)) == (4 if identity.statement_type is StatementType.INCOME_STATEMENT else 1)
        with pytest.raises(ValueError):
            fundamental_statement_at(facts, result.observed_at - timedelta(microseconds=1), identity=identity)
    assert not validate_fundamental_revision_completeness(facts, dictionaries=(dictionary(),), profile_id=PROFILE).has_errors
    assert validate_fundamental_revision_completeness(facts[:2] + facts[3:], dictionaries=(dictionary(),), profile_id=PROFILE).has_errors


@pytest.mark.parametrize("case", ["bank_epoch", "wrong_issuer", "wrong_date", "missing_doc", "wrong_unit", "reordered_pages", "changed_column", "old_clock"])
def test_source_epoch_and_semantic_mutations_fail_closed(source, case):
    payload = copy.deepcopy(source[0])
    doc = payload["documents"][0]
    if case == "bank_epoch":
        payload["profile"] = "cninfo.000001-original-income-evidence.v1"
    elif case == "wrong_issuer":
        doc["metadata"]["secCode"] = "000001"
    elif case == "wrong_date":
        doc["metadata"]["announcementTime"] -= 86_400_000
    elif case == "missing_doc":
        payload["documents"].pop()
    elif case == "wrong_unit":
        payload["unit_dictionary"] = "CNY_MILLION"
    elif case == "reordered_pages":
        doc["selected_page_pairs"].reverse()
    elif case == "changed_column":
        doc["selected_page_pairs"][1]["pages"][0] += "changed"
    else:
        payload["observed_at"] = "2000-01-01T00:00:00+00:00"
    with pytest.raises(ValueError):
        provider.source_result(payload)


@pytest.mark.parametrize("clock", [datetime(2000, 1, 1, tzinfo=UTC), datetime(2099, 1, 1, tzinfo=UTC), datetime(2026, 1, 1)])
def test_normalization_clocks_are_actual_aware_and_conservative(source, clock):
    with pytest.raises(ValueError, match="clock"):
        normalize_original_statements(source[0], dictionary(), normalized_at=clock)


def test_changed_dictionary_is_not_an_implicit_bank_or_nonbank_conversion(source):
    changed = dictionary().model_copy(update={"dictionary_version": "unreviewed.v1"})
    with pytest.raises(ValueError, match="dictionary"):
        normalize_original_statements(source[0], changed, normalized_at=datetime.now(UTC))


@pytest.mark.parametrize("case", ["pdf", "publication_after_observation"])
def test_invalid_originals_or_fact_clocks_fail_before_native_sql_publication(db, tmp_path, source, case):
    prepare(tmp_path)
    payload, paths = copy.deepcopy(source)
    if case == "pdf":
        next(iter(paths.values())).write_bytes(b"%PDF-changed")
    else:
        payload["observed_at"] = "2000-01-01T00:00:00+00:00"
        for doc in payload["documents"]:
            for key in ["metadata_observed_at", "download_started_at", "download_completed_at"]:
                doc[key] = payload["observed_at"]
    with pytest.raises(ValueError):
        storage.publish_original_statements(db, tmp_path, payload, pdf_paths=paths)
    assert db.execute("SELECT to_regclass('csmar.public_nonbank_financial_evidence')").fetchone()[0] is None


def test_full_pdf_and_postgres_bronze_silver_replay_preserves_counts_without_registration(db, tmp_path, source):
    prepare(tmp_path)
    payload, paths = source
    first = storage.publish_original_statements(db, tmp_path, payload, pdf_paths=paths)
    assert first == storage.publish_original_statements(db, tmp_path, payload, pdf_paths=paths)
    assert first == storage.replay_original_statements(db, tmp_path, first["reference"]["sha256"])
    assert (first["native_document_count"], first["source_statement_scope_count"], first["canonical_fact_count"]) == (2, 6, 12)
    assert first["canonical_published"]
    assert all(first[k] is False for k in (*storage._FLAGS, "comparative_columns_published_as_originals"))
    layout = storage._layout(tmp_path)
    assert len(load_bronze_result(layout.root, ManifestRef.model_validate(first["bronze_reference"])).result.rows) == 2
    assert len(load_fundamental_fact_history(layout.silver / first["silver_reference"]["path"], expected_manifest_sha256=first["silver_reference"]["sha256"])) == 12
    assert db.execute("SELECT count(*),max(native_document_count) FROM csmar.public_nonbank_financial_evidence").fetchone() == (1, 2)
    assert not layout.state_db.exists()


@pytest.mark.parametrize("case", ["native_count", "authority", "comparative_promotion", "clock", "code_lineage", "pdf", "sql", "silver"])
def test_replay_rejects_rehashed_claims_and_changed_original_closure(db, tmp_path, source, case):
    prepare(tmp_path)
    first = storage.publish_original_statements(db, tmp_path, source[0], pdf_paths=source[1])
    layout = storage._layout(tmp_path)
    value = {k: v for k, v in first.items() if k != "reference"}
    digest = first["reference"]["sha256"]
    if case in ["native_count", "authority", "comparative_promotion", "clock", "code_lineage"]:
        if case == "native_count":
            value["native_document_count"] = 12
        elif case == "authority":
            value["p3_complete"] = True
        elif case == "comparative_promotion":
            value["comparative_columns_published_as_originals"] = True
        elif case == "clock":
            value["normalized_at"] = "2000-01-01T00:00:00+00:00"
        else:
            value["code_version"] = "forged"
        raw = canonical_bytes(value)
        digest = hashlib.sha256(raw).hexdigest()
        path = layout.root / storage._reference(digest).path
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
    elif case == "pdf":
        (layout.root / next(iter(first["pdf_references"].values()))["path"]).write_bytes(b"changed")
    elif case == "sql":
        db.execute("UPDATE csmar.public_nonbank_financial_evidence SET source_bytes=%s", (b"{}",))
    else:
        (layout.silver / first["silver_reference"]["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError):
        storage.replay_original_statements(db, tmp_path, digest)
