# ruff: noqa: RUF001
"""Synthetic network-free evidence; PostgreSQL and immutable replay are real."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.normalizers.cninfo_cash_actions import normalize_observed_cash
from ashare_decision_engine.data.providers import cninfo_cash_actions as native
from ashare_decision_engine.data.providers import cninfo_cash_snapshots as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.qualified_cash_actions import qualified_cash_actions_at
from ashare_decision_engine.storage import cninfo_cash_history as storage
from ashare_decision_engine.storage import cninfo_cash_registration as registration
from ashare_decision_engine.storage import registry
from ashare_decision_engine.storage.catalog import initialize_state_database
from ashare_decision_engine.storage.cninfo_cash_actions import store_evidence
from ashare_decision_engine.storage.state_connection import PostgresStateConnection
from test_cninfo_cash_actions import ROOT, prepare, row
from test_cninfo_cash_actions import source as source
from test_csmar import cli_error_colors as cli_error_colors
from test_csmar import db as db
from test_csmar import postgres_database as postgres_database
from test_postgres_state import pg as pg


@pytest.fixture
def bundle(source, monkeypatch):
    implementation = copy.deepcopy(source[0])
    monkeypatch.setattr(provider, "NOTICES", native.NOTICES)
    # Replace six ordinary synthetic disclosures, preserving the exact 153-row,
    # 22-interval population. No real source payload is embedded in fixtures.
    removed = 0
    for component in implementation["population"]:
        for attempt in component["query_attempts"]:
            values = attempt["response"]["announcements"]
            for value in tuple(values):
                if removed < 6 and value["announcementId"].startswith("5"):
                    values.remove(value)
                    removed += 1
    capsules = {}
    for key, profiles, format_name in (
        ("plans", provider.PLANS, "cash-action-plan-chain-candidate.v1"),
        ("approvals", provider.APPROVALS, "cash-action-shareholder-approval-candidate.v1"),
    ):
        documents, patched = [], {}
        for identifier, profile in profiles.items():
            day, title = provider.SOURCE_METADATA[identifier]
            metadata = row(identifier, title, date.fromisoformat(day))
            for component in implementation["population"]:
                for attempt in component["query_attempts"]:
                    if attempt["start"] <= day <= attempt["end"]:
                        attempt["response"]["announcements"].append(metadata)
            if key == "plans":
                prefix = f"{profile.year}年末期拟以" if profile.annual else ""
                governance = "" if profile.annual else "本次利润分配方案不需提交股东会审议"
                text = f"证券代码：000001 {title} 总股本1,000股为基数，{prefix}每10股派发现金股利人民币1.23元 {governance}"
            else:
                text = f"证券代码：000001 {title} 审议通过了以下议案：《平安银行股份有限公司{profile.year}年度利润分配方案》"
            pages = [text] + ["合成续页"] * (profile.pages - 1)
            pages_sha = hashlib.sha256(canonical_bytes(pages)).hexdigest()
            patched[identifier] = replace(profile, pages_sha256=pages_sha)
            now = datetime.now(UTC).isoformat()
            documents.append(
                {
                    "source_notice_id": identifier,
                    "related_implementation_notice_id": profile.implementation,
                    "metadata": metadata,
                    "source_url": f"https://static.cninfo.com.cn/finalpage/{day}/{identifier}.PDF",
                    "document_sha256": profile.document_sha256,
                    "page_texts_sha256": pages_sha,
                    "byte_size": profile.byte_size,
                    "page_texts": pages,
                    "download_started_at": now,
                    "download_completed_at": now,
                }
            )
        monkeypatch.setattr(provider, key.upper(), patched)
        capsules[key] = {
            "format": format_name,
            "population_sha256": provider.POPULATION_SHA256,
            "documents": documents,
            "observed_at": datetime.now(UTC).isoformat(),
            "canonical_published": False,
            "document_bodies_retained": False,
            "p3_complete": False,
            "revision_chain_admitted": False,
        }
    for component in implementation["population"]:
        for interval, attempt in zip(
            component["accepted_intervals"], component["query_attempts"], strict=True
        ):
            size = len(attempt["response"]["announcements"])
            interval["count"] = attempt["response"]["totalAnnouncement"] = size
        component["native_metadata_count"] = sum(
            i["count"] for i in component["accepted_intervals"]
        )
    return {
        "profile": provider.PROFILE,
        "implementation": implementation,
        **capsules,
        "observed_at": datetime.now(UTC).isoformat(),
    }


def publish(tmp_path, db, bundle):
    prepare(tmp_path)
    capture = store_evidence(db, tmp_path, bundle["implementation"])["capture_sha256"]
    digests = []
    for key, prefix in (
        ("plans", "cash-action-plan-chain-candidate"),
        ("approvals", "cash-action-shareholder-approval-candidate"),
    ):
        raw = canonical_bytes(bundle[key])
        digest = hashlib.sha256(raw).hexdigest()
        storage._write(storage._folder(tmp_path), f"{prefix}-{digest}.json", raw)
        digests.append(digest)
    return storage.publish_observed_cash(db, tmp_path, capture, *digests)


@pytest.fixture
def state_routing(pg, monkeypatch):
    monkeypatch.setattr(
        registration,
        "connect_state_database",
        lambda path, read_only=False: PostgresStateConnection(
            ROOT, schema=pg.schema, read_only=read_only
        ),
    )
    initialize_state_database(pg)
    return pg


def test_atomic_first_observed_snapshot_never_infers_past_availability_or_completion(bundle):
    result = provider.source_result(bundle)
    records = normalize_observed_cash(result, normalized_at=datetime.now(UTC))
    assert len(records) == 4 and {r.source_action_id for r in records} == {
        f"cninfo:{k}" for k in provider.PLANS
    }
    assert all(r.terms[0].gross_cash_per_share_cny == Decimal("0.123") for r in records)
    assert all(
        r.lifecycle_status.value == "implementation_announced" and r.revision_sequence == 0
        for r in records
    )
    assert all(r.pit.available_at == r.pit.observed_at == result.observed_at for r in records)
    assert all(r.announced_at < r.pit.available_at <= r.pit.ingested_at for r in records)
    assert (
        sum(any(c.payment_date is None for c in r.schedule.cash_payment_channels) for r in records)
        == 2
    )
    assert qualified_cash_actions_at(records, result.observed_at - timedelta(microseconds=1)) == ()
    assert qualified_cash_actions_at(records, result.observed_at) == tuple(
        sorted(records, key=lambda r: r.action_key)
    )
    # Six governance documents have not become inferred proposed/approved rows.
    assert {r.source_document_id for r in records} == {f"cninfo:{k}" for k in native.NOTICES}


@pytest.mark.parametrize(
    "change",
    [
        "missing-plan",
        "duplicate-plan",
        "approval-only",
        "wrong-parent",
        "wrong-hash",
        "changed-page",
        "missing-page",
        "wrong-issuer",
        "metadata",
        "wrong-source-url",
        "future",
        "backdated-bundle",
        "backdated-support",
        "authority",
        "wrong-population",
    ],
)
def test_source_bundle_fails_closed(bundle, change):
    b = copy.deepcopy(bundle)
    d = b["plans"]["documents"][0]
    if change == "missing-plan":
        b["plans"]["documents"].pop()
    elif change == "duplicate-plan":
        b["plans"]["documents"][1] = d
    elif change == "approval-only":
        b["implementation"] = b["approvals"]
    elif change == "wrong-parent":
        d["related_implementation_notice_id"] = "wrong"
    elif change == "wrong-hash":
        d["document_sha256"] = "0" * 64
    elif change == "changed-page":
        d["page_texts"][0] += "changed"
    elif change == "missing-page":
        d["page_texts"].pop()
    elif change == "wrong-issuer":
        d["page_texts"][0] = d["page_texts"][0].replace("000001", "000002")
    elif change == "metadata":
        d["metadata"]["announcementTitle"] = "changed"
    elif change == "wrong-source-url":
        d["source_url"] = "https://example.com/x.pdf"
    elif change == "future":
        b["observed_at"] = "2099-01-01T00:00:00+00:00"
    elif change == "backdated-bundle":
        b["observed_at"] = "2025-01-01T00:00:00+00:00"
    elif change == "backdated-support":
        b["plans"]["observed_at"] = "2025-01-01T00:00:00+00:00"
    elif change == "authority":
        b["plans"]["canonical_published"] = True
    elif change == "wrong-population":
        b["plans"]["population_sha256"] = "0" * 64
    with pytest.raises((KeyError, ValueError)):
        provider.source_result(b)


@pytest.mark.parametrize(
    "change", ["amount", "shares", "ambiguous-amount", "period", "approval", "interim-governance"]
)
def test_even_reviewed_text_requires_economic_and_governance_agreement(bundle, monkeypatch, change):
    b = copy.deepcopy(bundle)
    key = "approvals" if change == "approval" else "plans"
    index = 1 if change == "interim-governance" else 0
    d = b[key]["documents"][index]
    text = d["page_texts"][0]
    if change == "amount":
        text = text.replace("1.23", "9.99")
    elif change == "shares":
        text = text.replace("1,000", "9,000")
    elif change == "ambiguous-amount":
        text += "2024年末期拟以每10股派发现金股利人民币1.23元"
    elif change == "period":
        text = text.replace("2024年末期", "2023年末期")
    elif change == "approval":
        text = text.replace("审议通过了", "未通过")
    else:
        text = text.replace("不需提交", "须提交")
    d["page_texts"][0] = text
    digest = hashlib.sha256(canonical_bytes(d["page_texts"])).hexdigest()
    d["page_texts_sha256"] = digest
    profiles = dict(getattr(provider, key.upper()))
    profiles[d["source_notice_id"]] = replace(profiles[d["source_notice_id"]], pages_sha256=digest)
    monkeypatch.setattr(provider, key.upper(), profiles)
    with pytest.raises(ValueError):
        provider.source_result(b)


@pytest.mark.parametrize(
    "clock",
    [datetime(2020, 1, 1, tzinfo=UTC), datetime(2099, 1, 1, tzinfo=UTC), datetime(2026, 1, 1)],
)
def test_normalization_requires_actual_aware_clock(bundle, clock):
    with pytest.raises(ValueError):
        normalize_observed_cash(provider.source_result(bundle), normalized_at=clock)


def test_postgres_bronze_silver_report_replay_is_idempotent_and_preserves_counts(
    tmp_path, db, bundle
):
    first = publish(tmp_path, db, bundle)
    parents = first["parents"]
    assert first == storage.publish_observed_cash(
        db, tmp_path, parents["implementation"], parents["plans"], parents["approvals"]
    )
    assert first == storage.replay_observed_cash(db, tmp_path, first["reference"]["sha256"])
    assert first["native_implementation_count"] == first["canonical_action_count"] == 4
    assert first["supporting_document_count"] == 6
    assert not any(
        first[k]
        for k in (
            "operationally_registered",
            "revision_population_attested",
            "source_acceptance_complete",
            "p3_complete",
            "actionable",
            "execution_authorized",
        )
    )
    assert Path(first["report_path"]).read_text().count("原文未写明") == 2


@pytest.mark.parametrize(
    "change",
    [
        "count",
        "authority",
        "profile",
        "clock",
        "source-sql",
        "bundle-sql",
        "missing-bundle",
        "report",
        "silver",
    ],
)
def test_read_only_replay_rejects_tampering_and_never_repairs(tmp_path, db, bundle, change):
    first = publish(tmp_path, db, bundle)
    layout = storage._layout(tmp_path)
    digest = first["reference"]["sha256"]
    raw_receipt = json.loads((layout.root / first["reference"]["path"]).read_bytes())
    if change in {"count", "authority", "profile", "clock"}:
        field, value = {
            "count": ("canonical_action_count", 10),
            "authority": ("source_acceptance_complete", True),
            "profile": ("normalizer", "other.v1"),
            "clock": ("normalized_at", "2020-01-01T00:00:00+00:00"),
        }[change]
        raw_receipt[field] = value
        raw = canonical_bytes(raw_receipt)
        digest = hashlib.sha256(raw).hexdigest()
        path = layout.root / storage._reference(digest).path
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
    elif change == "source-sql":
        db.execute(
            "DELETE FROM csmar.public_cash_action_evidence WHERE capture_sha256=%s",
            (first["parents"]["implementation"],),
        )
    elif change == "bundle-sql":
        db.execute(
            "DELETE FROM csmar.public_cash_snapshot_evidence WHERE bundle_sha256=%s",
            (first["bundle_sha256"],),
        )
    elif change == "missing-bundle":
        (storage._folder(tmp_path) / f"cash-snapshot-bundle-{first['bundle_sha256']}.json").unlink()
    elif change == "report":
        Path(first["report_path"]).write_text("changed")
    elif change == "silver":
        path = layout.silver / first["silver_reference"]["path"]
        next(path.parent.glob("*.parquet")).write_bytes(b"changed")
    with pytest.raises((OSError, ValueError)):
        storage.replay_observed_cash(db, tmp_path, digest)
    if change == "bundle-sql":
        assert (
            db.execute(
                "SELECT count(*) FROM csmar.public_cash_snapshot_evidence WHERE bundle_sha256=%s",
                (first["bundle_sha256"],),
            ).fetchone()[0]
            == 0
        )


def test_four_native_actions_register_four_canonical_actions_with_read_only_replay(
    state_routing, tmp_path, db, bundle
):
    norm = publish(tmp_path, db, bundle)
    first = registration.register_observed_cash(db, tmp_path, norm["reference"]["sha256"])
    assert first == registration.register_observed_cash(db, tmp_path, norm["reference"]["sha256"])
    assert first == registration.replay_cash_registration(
        db, tmp_path, first["reference"]["sha256"]
    )
    assert (
        first["native_received_rows"]
        == first["native_accepted_rows"]
        == first["canonical_action_rows"]
        == 4
    )
    assert (
        first["operationally_registered"]
        and not first["source_acceptance_complete"]
        and not first["p3_complete"]
    )
    run = state_routing.execute(
        "SELECT status,expected_rows,received_rows,accepted_rows,rejected_rows FROM provider_runs"
    ).fetchone()
    assert tuple(run) == ("SUCCESS", 4, 4, 4, 0)
    assert state_routing.execute("SELECT row_count FROM dataset_versions").fetchone()[0] == 4
    state_routing.execute("DELETE FROM watermarks")
    with pytest.raises(registry.DatasetRegistryError):
        registration.replay_cash_registration(db, tmp_path, first["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM watermarks").fetchone()[0] == 0


def test_registration_rolls_back_and_can_recover(state_routing, tmp_path, db, bundle, monkeypatch):
    norm = publish(tmp_path, db, bundle)
    original = registry._advance_watermark

    def unavailable(*args, **kwargs):
        raise registry.DatasetRegistryConflictError("synthetic watermark conflict")

    monkeypatch.setattr(registry, "_advance_watermark", unavailable)
    with pytest.raises(registry.DatasetRegistryConflictError):
        registration.register_observed_cash(db, tmp_path, norm["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 0
    monkeypatch.setattr(registry, "_advance_watermark", original)
    registration.register_observed_cash(db, tmp_path, norm["reference"]["sha256"])
    assert state_routing.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("native_received_rows", 10),
        ("canonical_action_rows", 10),
        ("source_acceptance_complete", True),
        ("execution_authorized", True),
        ("registration_policy", "other.v1"),
        ("registered_at", "2099-01-01T00:00:00+00:00"),
    ],
)
def test_self_consistently_rehashed_registration_cannot_change_counts_or_authority(
    state_routing, tmp_path, db, bundle, field, value
):
    norm = publish(tmp_path, db, bundle)
    first = registration.register_observed_cash(db, tmp_path, norm["reference"]["sha256"])
    layout = storage._layout(tmp_path)
    changed = json.loads((layout.root / first["reference"]["path"]).read_bytes())
    changed[field] = value
    raw = canonical_bytes(changed)
    digest = hashlib.sha256(raw).hexdigest()
    path = layout.root / registration._reference(digest).path
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        registration.replay_cash_registration(db, tmp_path, digest)
    assert state_routing.execute("SELECT row_count FROM dataset_versions").fetchone()[0] == 4


@pytest.mark.parametrize(
    "command,args",
    [
        ("normalize-public-actions", ["a", "b", "c"]),
        ("replay-normalized-actions", ["a"]),
        ("register-public-actions", ["a"]),
        ("replay-action-registration", ["a"]),
    ],
)
def test_cli_source_failure_does_not_request_csmar_login_or_disclose_secrets(
    tmp_path, monkeypatch, cli_error_colors, command, args
):
    import ashare_decision_engine.storage.postgres as postgres

    def unavailable(root):
        raise RuntimeError("secret-token=synthetic-private-value")

    monkeypatch.setattr(postgres, "connect", unavailable)
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda root: ROOT)
    result = CliRunner().invoke(app, ["csmar", command, *args, "--root", str(ROOT)])
    text = unstyle(result.output)
    assert result.exit_code == 1 and "Official cash-notice operation failed" in text
    assert (
        "secret-token" not in text
        and "synthetic-private-value" not in text
        and "csmar login" not in text
    )
