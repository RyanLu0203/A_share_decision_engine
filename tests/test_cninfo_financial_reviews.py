from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers import cninfo_financial as income
from ashare_decision_engine.data.providers.cninfo import query_request
from ashare_decision_engine.data.providers.cninfo_financial_review import FinancialSourceReview
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_financial_documents as pdf_storage
from ashare_decision_engine.storage import cninfo_financial_reviews as storage
from test_cninfo_financial import source as source
from test_cninfo_financial_documents import archive as archive


@pytest.fixture
def review(archive):
    root, digest, inputs, _ = archive
    replay = pdf_storage.archive_full_documents(root, digest, *inputs)
    payload = json.loads(
        (root / f".local/csmar/contract-evidence/financial-evidence-{digest}.json").read_bytes()
    )
    proof = canonical_bytes(
        {"format": "cninfo.synthetic-review.v1", "note": "Synthetic source-bound review fixture"}
    )
    (root / "proof.json").write_bytes(proof)
    now = datetime.now(UTC).isoformat()
    identifiers = sorted(income.FILINGS)
    documents = []
    rows = []
    for identifier, path in zip(identifiers, inputs, strict=True):
        original = next(
            d
            for d in payload["documents"]
            if d["metadata"]["selected_announcement_id"] == identifier
        )
        rows.extend(original["metadata"]["response"]["announcements"])
        documents.append(
            {
                "document_id": identifier,
                "pdf": {"path": path.name, "sha256": income.FILINGS[identifier].document_sha256},
                "body_observed_at": now,
                "review_scope": "selected_statement_pages",
                "evidence": [{"path": "proof.json", "sha256": hashlib.sha256(proof).hexdigest()}],
                "relations": [
                    {
                        "target_document_id": target,
                        "kind": "original_selected_statement"
                        if target == identifier
                        else (
                            "pre_original_publication"
                            if identifier == identifiers[0]
                            else "selected_corroboration"
                        ),
                        "rationale": "Synthetic selected source relation, not a source-admission attestation.",
                    }
                    for target in identifiers
                ],
            }
        )
    start, end = (income.FILINGS[i].publication_date for i in identifiers)
    queries = []
    cursor = start
    while cursor <= end:
        right = min(cursor + timedelta(days=30), end)
        selected = [
            row
            for row in rows
            if cursor
            <= datetime.fromtimestamp(row["announcementTime"] / 1000, income.SHANGHAI).date()
            <= right
        ]
        response = {"totalAnnouncement": len(selected), "hasMore": False, "announcements": selected}
        if not selected:
            response.update(announcements=None, totalRecordNum=0, totalpages=0)
        queries.append(
            {
                "start": str(cursor),
                "end": str(right),
                "capture_started_at": now,
                "capture_completed_at": now,
                "request": query_request("000001.SZ", cursor, right, "gssz0000001"),
                "response": response,
            }
        )
        cursor = right + timedelta(days=1)
    value = {
        "format": "cninfo.original-income-observed-review.v1",
        "pdf_replay_sha256": replay["reference"]["sha256"],
        "symbol": "000001.SZ",
        "scope_start": str(start),
        "scope_end": str(end),
        "identity_response": payload["documents"][0]["metadata"]["identity_response"],
        "reviewed_at": now,
        "queries": queries,
        "documents": documents,
        "correction_population_attested": False,
        "source_acceptance_complete": False,
    }
    path = root / "review.json"

    def save(v=value):
        canonical = FinancialSourceReview.model_validate_json(canonical_bytes(v))
        path.write_bytes(canonical_bytes(canonical.model_dump(mode="json")))

    save()
    return root, path, value, save, replay


def test_portable_review_retention_and_pit_assessment_never_admit_original_source(review):
    root, path, value, _, _ = review
    receipt = storage.retain_financial_review(root, path)
    assert receipt == storage.retain_financial_review(root, path)
    assert receipt == storage.replay_financial_review(root, receipt["reference"]["sha256"])
    early = datetime.fromisoformat(value["reviewed_at"]) - timedelta(microseconds=1)
    result = storage.assess_financial_review(
        root, receipt["reference"]["sha256"], decision_time=early
    )
    assert "REVIEW_EVIDENCE_UNAVAILABLE_AT_DECISION" in result["blockers"]
    # The data-root bundle is independent of staging/private capture files.
    for name in ["annual.pdf", "interim.pdf", "proof.json", "review.json"]:
        (root / name).unlink()
    for private in (root / ".local/csmar/contract-evidence").glob("*.json"):
        private.unlink()
    result = storage.assess_financial_review(
        root, receipt["reference"]["sha256"], decision_time=datetime.now(UTC)
    )
    assert result["observed_metadata_documents"] == 2 and result["relationship_count"] == 4
    assert result["selected_page_reviews"] == 2 and result["complete_body_reviews"] == 0
    assert "REVIEW_EVIDENCE_UNAVAILABLE_AT_DECISION" not in result["blockers"]
    assert result["blockers"] == [
        "CORRECTION_POPULATION_NOT_ATTESTED",
        "SOURCE_ACCEPTANCE_NOT_ATTESTED",
    ]
    assert (
        result["source_admission_status"] == "blocked"
        and result["hashes_do_not_attest_semantic_truth"]
    )
    for key in [
        "source_acceptance_complete",
        "correction_population_attested",
        "canonical_published",
        "operationally_registered",
        "p3_complete",
        "actionable",
        "execution_authorized",
        "historical_availability_backfilled",
    ]:
        assert result[key] is False
    assert not storage._layout(root).state_db.exists() and not list(
        storage._layout(root).silver.rglob("*.parquet")
    )


@pytest.mark.parametrize(
    "change",
    [
        "gap",
        "scope_end",
        "query_issuer",
        "truncated",
        "missing_body",
        "duplicate_body",
        "missing_relation",
        "wrong_relation_target",
        "same_day_chronology",
        "false_full_body_negative",
        "unreviewed_resolved",
        "changed_original_hash",
        "renamed_original",
        "original_publication_shift",
        "future_review",
        "naive_review",
        "reversed_query",
        "wrong_format",
        "authority",
        "no_rationale",
        "escaping_path",
    ],
)
def test_invalid_scope_semantics_or_authority_has_no_review_publication(review, change):
    root, path, original, _, _ = review
    v = copy.deepcopy(original)
    if change == "gap":
        v["queries"][0]["start"] = "2026-03-22"
    elif change == "scope_end":
        v["scope_end"] = "2026-08-16"
    elif change == "query_issuer":
        v["queries"][0]["request"]["stock"] = "000002,other"
    elif change == "truncated":
        v["queries"][0]["response"]["hasMore"] = True
    elif change == "missing_body":
        v["documents"].pop()
    elif change == "duplicate_body":
        v["documents"][1] = copy.deepcopy(v["documents"][0])
    elif change == "missing_relation":
        v["documents"][0]["relations"].pop()
    elif change == "wrong_relation_target":
        v["documents"][0]["relations"][0]["target_document_id"] = "other"
    elif change == "same_day_chronology":
        v["documents"][1]["relations"][1]["kind"] = "pre_original_publication"
    elif change == "false_full_body_negative":
        v["documents"][1]["relations"][0]["kind"] = "reviewed_body_without_target_revision"
    elif change == "unreviewed_resolved":
        v["documents"][0]["review_scope"] = "unreviewed"
    elif change == "changed_original_hash":
        v["documents"][0]["pdf"]["sha256"] = "a" * 64
    elif change == "renamed_original":
        v["queries"][0]["response"]["announcements"][0]["announcementTitle"] = "revised title"
    elif change == "original_publication_shift":
        v["queries"][0]["response"]["announcements"][0]["announcementTime"] += 86_400_000
    elif change == "future_review":
        v["reviewed_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif change == "naive_review":
        v["reviewed_at"] = datetime.now().isoformat()
    elif change == "reversed_query":
        v["queries"][0]["capture_started_at"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    elif change == "wrong_format":
        v["format"] = "unreviewed"
    elif change == "authority":
        v["source_acceptance_complete"] = True
    elif change == "no_rationale":
        v["documents"][0]["relations"][0]["rationale"] = " "
    else:
        v["documents"][0]["evidence"][0]["path"] = "../outside.json"
    path.write_bytes(canonical_bytes(v))
    with pytest.raises((ValueError, OSError)):
        storage.retain_financial_review(root, path)
    assert not (
        storage._layout(root).root / "bronze/provider=cninfo/financial-source-reviews"
    ).exists()


def test_explicit_zero_page_closes_an_interval_but_does_not_invent_documents(review):
    root, path, original, save, _ = review
    v = copy.deepcopy(original)
    start = income.FILINGS["1225475344"].publication_date + timedelta(days=1)
    v["scope_end"] = str(start)
    v["queries"].append(
        {
            "start": str(start),
            "end": str(start),
            "capture_started_at": v["reviewed_at"],
            "capture_completed_at": v["reviewed_at"],
            "request": query_request("000001.SZ", start, start, "gssz0000001"),
            "response": {
                "totalAnnouncement": 0,
                "totalRecordNum": 0,
                "totalpages": 0,
                "announcements": None,
                "hasMore": False,
            },
        }
    )
    save(v)
    receipt = storage.retain_financial_review(root, path)
    assert (
        storage.assess_financial_review(
            root, receipt["reference"]["sha256"], decision_time=datetime.now(UTC)
        )["observed_metadata_documents"]
        == 2
    )
    v["queries"][-1]["response"]["totalpages"] = True
    path.write_bytes(canonical_bytes(v))
    with pytest.raises(ValueError):
        storage.retain_financial_review(root, path)


@pytest.mark.parametrize(
    "kind,blocker",
    [
        ("unresolved", "UNRESOLVED_DOCUMENT_RELATIONS"),
        ("declared_replacement", "DECLARED_REPLACEMENT_REQUIRES_NEW_SOURCE_EPOCH"),
    ],
)
def test_unresolved_or_replacement_evidence_stays_explicitly_blocked(review, kind, blocker):
    root, path, original, save, _ = review
    v = copy.deepcopy(original)
    v["documents"][1]["relations"][0]["kind"] = kind
    save(v)
    receipt = storage.retain_financial_review(root, path)
    result = storage.assess_financial_review(
        root, receipt["reference"]["sha256"], decision_time=datetime.now(UTC)
    )
    assert blocker in result["blockers"] and result["source_acceptance_complete"] is False


@pytest.mark.parametrize("damage", ["changed", "missing", "symlink", "not_cninfo_json", "oversize"])
def test_invalid_staging_artifacts_are_rejected_before_review_publication(review, damage):
    root, path, original, _, _ = review
    proof = root / "proof.json"
    if damage == "changed":
        proof.write_bytes(proof.read_bytes() + b"changed")
    elif damage == "missing":
        proof.unlink()
    elif damage == "symlink":
        proof.rename(root / "target.json")
        proof.symlink_to(root / "target.json")
    elif damage == "not_cninfo_json":
        body = canonical_bytes({"token": "synthetic-not-a-source"})
        proof.write_bytes(body)
        original["documents"][0]["evidence"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        original["documents"][1]["evidence"][0]["sha256"] = hashlib.sha256(body).hexdigest()
        model = FinancialSourceReview.model_validate_json(canonical_bytes(original))
        path.write_bytes(canonical_bytes(model.model_dump(mode="json")))
    else:
        with proof.open("wb") as handle:
            handle.truncate(storage._MAX_ARTIFACT + 1)
    with pytest.raises((ValueError, OSError)):
        storage.retain_financial_review(root, path)
    assert not (
        storage._layout(root).root / "bronze/provider=cninfo/financial-source-reviews"
    ).exists()


def test_final_receipt_failure_recovers_first_retention_only_on_explicit_retry(review, monkeypatch):
    root, path, _, _, _ = review
    publish = storage.publish_immutable_bytes

    def fail_final(**kwargs):
        if kwargs["target"].name == "manifest.json":
            raise OSError("interrupted final publication")
        return publish(**kwargs)

    monkeypatch.setattr(storage, "publish_immutable_bytes", fail_final)
    with pytest.raises(OSError):
        storage.retain_financial_review(root, path)
    origin = next(
        (storage._layout(root).root / "bronze/provider=cninfo/financial-source-reviews").rglob(
            "retention.json"
        )
    )
    first = origin.read_bytes()
    digest = hashlib.sha256(first).hexdigest()
    with pytest.raises((ValueError, OSError)):
        storage.replay_financial_review(root, digest)
    monkeypatch.setattr(storage, "publish_immutable_bytes", publish)
    receipt = storage.retain_financial_review(root, path)
    assert origin.read_bytes() == first and receipt["reference"]["sha256"] == digest


def test_rehashed_authority_and_changed_retained_body_fail_without_repair(review, monkeypatch):
    root, path, _, _, _ = review
    receipt = storage.retain_financial_review(root, path)
    layout = storage._layout(root)
    before = {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in layout.root.rglob("*") if p.is_file()
    }
    forbidden = Mock(side_effect=AssertionError("network/SQL/publication forbidden"))
    monkeypatch.setattr(storage, "publish_immutable_bytes", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    monkeypatch.setattr("ashare_decision_engine.storage.postgres.connect", forbidden)
    storage.assess_financial_review(
        root, receipt["reference"]["sha256"], decision_time=datetime.now(UTC)
    )
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}
    value = {k: v for k, v in receipt.items() if k != "reference"}
    value["source_acceptance_complete"] = True
    raw = canonical_bytes(value)
    bad = storage._reference(hashlib.sha256(raw).hexdigest())
    target = layout.root / bad.path
    target.parent.mkdir(parents=True)
    target.write_bytes(raw)
    with pytest.raises(ValueError):
        storage.replay_financial_review(root, bad.sha256)
    blob = next((layout.root / storage._bundle(receipt["review_sha256"]) / "files").glob("*.pdf"))
    blob.write_bytes(blob.read_bytes() + b"changed")
    with pytest.raises(ValueError):
        storage.replay_financial_review(root, receipt["reference"]["sha256"])
    forbidden.assert_not_called()


def test_review_cannot_be_backdated_before_its_original_pdf_retention(review):
    root, path, original, save, _ = review
    v = copy.deepcopy(original)
    earlier = datetime(2026, 9, 1, tzinfo=UTC).isoformat()
    v["reviewed_at"] = earlier
    for q in v["queries"]:
        q["capture_started_at"] = q["capture_completed_at"] = earlier
    for d in v["documents"]:
        d["body_observed_at"] = earlier
    save(v)
    with pytest.raises(ValueError, match="precedes the retained original"):
        storage.retain_financial_review(root, path)


def test_current_date_only_disclosure_stays_unavailable_before_conservative_end_of_day(review):
    root, path, original, save, _ = review
    v = copy.deepcopy(original)
    now = datetime.now(UTC)
    today = now.astimezone(income.SHANGHAI).date()
    sample = copy.deepcopy(v["queries"][0]["response"]["announcements"][0])
    sample.update(
        announcementId="1225999999",
        announcementTitle="Synthetic current-day disclosure",
        announcementTime=int(
            datetime.combine(today, datetime.min.time(), income.SHANGHAI).timestamp() * 1000
        ),
        adjunctUrl=f"finalpage/{today}/1225999999.PDF",
    )
    document = copy.deepcopy(v["documents"][0])
    document.update(
        document_id="1225999999", body_observed_at=now.isoformat(), review_scope="complete_body"
    )
    for relation in document["relations"]:
        relation["kind"] = "reviewed_body_without_target_revision"
    v["documents"].append(document)
    cursor = income.FILINGS["1225475344"].publication_date + timedelta(days=1)
    while cursor <= today:
        right = min(cursor + timedelta(days=30), today)
        response = (
            {"totalAnnouncement": 1, "hasMore": False, "announcements": [sample]}
            if right == today
            else {
                "totalAnnouncement": 0,
                "totalRecordNum": 0,
                "totalpages": 0,
                "announcements": None,
                "hasMore": False,
            }
        )
        v["queries"].append(
            {
                "start": str(cursor),
                "end": str(right),
                "capture_started_at": now.isoformat(),
                "capture_completed_at": now.isoformat(),
                "request": query_request("000001.SZ", cursor, right, "gssz0000001"),
                "response": response,
            }
        )
        cursor = right + timedelta(days=1)
    v["scope_end"] = str(today)
    v["reviewed_at"] = now.isoformat()
    save(v)
    receipt = storage.retain_financial_review(root, path)
    result = storage.assess_financial_review(
        root, receipt["reference"]["sha256"], decision_time=datetime.now(UTC)
    )
    assert "REVIEW_EVIDENCE_UNAVAILABLE_AT_DECISION" in result["blockers"]
    assert (
        datetime.fromisoformat(result["review_available_at"]).astimezone(income.SHANGHAI).date()
        == today
    )


def test_cli_retention_assessment_and_safe_failure(review, monkeypatch):
    root, path, _, _, _ = review
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda root: review[0])
    runner = CliRunner()
    result = runner.invoke(app, ["csmar", "retain-statement-review", str(path)])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    result = runner.invoke(
        app,
        [
            "csmar",
            "assess-statement-review",
            receipt["reference"]["sha256"],
            datetime.now(UTC).isoformat(),
        ],
    )
    assert (
        result.exit_code == 0 and json.loads(result.output)["source_admission_status"] == "blocked"
    )
    result = runner.invoke(app, ["csmar", "assess-statement-review", "a" * 64, "2026-01-01"])
    assert result.exit_code == 1 and str(root) not in result.output
