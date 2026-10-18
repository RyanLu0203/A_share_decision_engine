from __future__ import annotations

import hashlib
import json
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
from ashare_decision_engine.data.fundamentals import fundamental_statement_at
from ashare_decision_engine.data.normalizers.cninfo_financial import (
    DICTIONARY_FILE,
    DICTIONARY_SHA256,
    PROFILE,
    normalize_original_income,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_fundamentals as storage
from ashare_decision_engine.storage.cninfo_financial import store_evidence
from ashare_decision_engine.storage.fundamentals import load_fundamental_fact_history
from test_cninfo_financial import source as source
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database

REPO = Path(__file__).resolve().parents[1]


def dictionary():
    return load_fundamental_metric_dictionary_resource(REPO / "configs" / DICTIONARY_FILE, expected_sha256=DICTIONARY_SHA256)


def prepare(tmp_path, db, value):
    (tmp_path / "configs").mkdir()
    for name in ("default.yaml", DICTIONARY_FILE):
        (tmp_path / "configs" / name).write_bytes((REPO / "configs" / name).read_bytes())
    folder = tmp_path / ".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    return store_evidence(db, tmp_path, value)["capture_sha256"]


def test_normalization_scales_signed_values_and_preserves_atomic_original_semantics(source):
    payload, _, _ = source
    observed = datetime.fromisoformat(payload["observed_at"])
    facts = normalize_original_income(payload, dictionary(), normalized_at=datetime.now(UTC))
    assert len(facts) == 6
    assert {f.metric: f.value for f in facts} == {"revenue": Decimal("1234000000"), "operate_profit": Decimal("200000000"), "net_profit": Decimal("-30000000")}
    assert all(f.pit.provider == "cninfo" and f.source_company_type == "bank" for f in facts)
    assert all(f.pit.observed_at == observed and f.pit.available_at == observed for f in facts)
    assert len({f.revision_id for f in facts}) == 2
    assert all(f.revision_sequence == 0 and f.published_at < observed for f in facts)
    assert not any(f.metric == "n_income_attr_p" for f in facts)
    for identity in {f.statement_identity for f in facts}:
        selected = fundamental_statement_at(facts, observed, identity=identity)
        assert len(selected) == 3
        with pytest.raises(ValueError):
            fundamental_statement_at(facts, observed - timedelta(microseconds=1), identity=identity)
    assert not validate_fundamental_revision_completeness(facts, dictionaries=(dictionary(),), profile_id=PROFILE).has_errors
    assert validate_fundamental_revision_completeness(facts[1:], dictionaries=(dictionary(),), profile_id=PROFILE).has_errors


@pytest.mark.parametrize("clock", [datetime(2020, 1, 1, tzinfo=UTC), datetime(2099, 1, 1, tzinfo=UTC), datetime(2026, 1, 1)])
def test_normalization_rejects_backdated_future_and_naive_ingestion(source, clock):
    with pytest.raises(ValueError, match="clock"):
        normalize_original_income(source[0], dictionary(), normalized_at=clock)


def test_changed_dictionary_and_native_source_are_rejected(source):
    payload, _, _ = source
    changed = dictionary().model_copy(update={"dictionary_version": "changed.v1"})
    with pytest.raises(ValueError, match="dictionary"):
        normalize_original_income(payload, changed, normalized_at=datetime.now(UTC))
    payload["documents"][0]["selected_pages"][0] += "tampered"
    with pytest.raises(ValueError):
        normalize_original_income(payload, dictionary(), normalized_at=datetime.now(UTC))


def test_publication_replays_two_native_statements_to_six_silver_facts_and_report(db, tmp_path, source):
    capture = prepare(tmp_path, db, source[0])
    first = storage.publish_original_income(db, tmp_path, capture)
    assert first == storage.publish_original_income(db, tmp_path, capture)
    assert first == storage.replay_original_income(db, tmp_path, first["reference"]["sha256"])
    assert first["canonical_published"] and first["native_statement_count"] == 2 and first["canonical_fact_count"] == 6
    assert all(first[key] is False for key in ("operationally_registered", "correction_population_attested", "p3_complete", "actionable", "execution_authorized"))
    layout = storage._layout(tmp_path)
    path = layout.silver / first["silver_reference"]["path"]
    assert len(load_fundamental_fact_history(path, expected_manifest_sha256=first["silver_reference"]["sha256"])) == 6
    report = Path(first["report_path"]).read_text()
    assert "1,234,000,000" in report and "-30,000,000" in report and "尚未生成每日决策" in report
    assert not layout.state_db.exists()
    assert db.execute("SELECT count(*) FROM csmar.public_financial_evidence").fetchone()[0] == 1


@pytest.mark.parametrize("change", ["count", "authority", "clock", "lineage", "report", "silver", "native_sql", "dictionary"])
def test_replay_rejects_modified_source_facts_authority_clocks_counts_and_report(db, tmp_path, source, change):
    capture = prepare(tmp_path, db, source[0])
    first = storage.publish_original_income(db, tmp_path, capture)
    layout = storage._layout(tmp_path)
    ref = first["reference"]
    manifest_path = layout.root / ref["path"]
    receipt = json.loads(manifest_path.read_bytes())
    if change in {"count", "authority", "clock", "lineage"}:
        if change == "count":
            receipt["native_statement_count"] = 6
        elif change == "authority":
            receipt["p3_complete"] = True
        elif change == "clock":
            receipt["normalized_at"] = "2020-01-01T00:00:00+00:00"
        else:
            receipt["code_version"] = "spliced"
        raw = canonical_bytes(receipt)
        digest = hashlib.sha256(raw).hexdigest()
        altered = layout.root / storage._reference(digest).path
        altered.parent.mkdir(parents=True)
        altered.write_bytes(raw)
    else:
        digest = ref["sha256"]
        if change == "report":
            Path(first["report_path"]).write_text("changed")
        elif change == "native_sql":
            db.execute("UPDATE csmar.public_financial_evidence SET source_bytes=%s WHERE capture_sha256=%s", (b"{}", capture))
        elif change == "dictionary":
            (layout.silver / receipt["dictionary_reference"]["path"]).write_bytes(b"{}")
        else:
            (layout.silver / receipt["silver_reference"]["path"]).write_bytes(b"{}")
    with pytest.raises(ValueError):
        storage.replay_original_income(db, tmp_path, digest)


def test_publication_pointer_cannot_select_another_capture(db, tmp_path, source):
    capture = prepare(tmp_path, db, source[0])
    first = storage.publish_original_income(db, tmp_path, capture)
    pointer = tmp_path / ".local/csmar/contract-evidence" / f"financial-normalization-{capture}.json"
    pointer.write_bytes(canonical_bytes({**first["reference"], "sha256": "0" * 64}))
    with pytest.raises(ValueError, match="pointer"):
        storage.publish_original_income(db, tmp_path, capture)
