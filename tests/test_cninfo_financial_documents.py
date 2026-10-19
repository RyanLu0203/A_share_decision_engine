from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ashare_decision_engine.cli import app
from ashare_decision_engine.data.providers import cninfo_financial as provider
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage import cninfo_financial_documents as storage
from test_cninfo_financial import source as source

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def archive(tmp_path, source, monkeypatch):
    payload, _, body = source
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/default.yaml").write_bytes((REPO / "configs/default.yaml").read_bytes())
    folder = tmp_path / ".local/csmar/contract-evidence"
    folder.mkdir(parents=True, mode=0o700)
    raw = canonical_bytes(payload)
    source_sha = hashlib.sha256(raw).hexdigest()
    p = folder / f"financial-evidence-{source_sha}.json"
    p.write_bytes(raw)
    p.chmod(0o600)
    inputs = (tmp_path / "annual.pdf", tmp_path / "interim.pdf")
    for p in inputs:
        p.write_bytes(body)
    pages = {
        provider.FILINGS[d["metadata"]["selected_announcement_id"]].first_page_index: d["selected_pages"]
        for d in payload["documents"]
    }
    parser = Mock(side_effect=lambda raw, first: copy.deepcopy(pages[first]))
    monkeypatch.setattr(provider, "selected_pdf_pages", parser)
    return tmp_path, source_sha, inputs, parser


def publish(archive):
    root, digest, inputs, _ = archive
    return storage.archive_full_documents(root, digest, *inputs)


def test_full_documents_reparse_and_retry_keep_source_and_first_retention_clocks(archive):
    root, digest, inputs, parser = archive
    receipt = publish(archive)
    assert receipt == publish(archive)
    assert receipt == storage.replay_full_documents(root, receipt["reference"]["sha256"])
    assert receipt["source_capture_sha256"] == digest
    assert len(receipt["documents"]) == receipt["native_statement_count"] == 2
    assert parser.call_count >= 6
    assert datetime.fromisoformat(receipt["source_observed_at"].replace("Z", "+00:00")) <= datetime.fromisoformat(receipt["full_documents_retained_at"].replace("Z", "+00:00"))
    for key in ("source_acceptance_complete", "correction_population_attested", "canonical_published", "operationally_registered",
                "historical_availability_backfilled", "full_document_semantic_review_attested", "p3_complete", "actionable", "execution_authorized"):
        assert receipt[key] is False
    layout = storage._layout(root)
    assert not list(layout.silver.rglob("*.parquet")) and not layout.state_db.exists()
    # A portable data bundle needs neither the staging PDFs nor private capture
    # JSON, PostgreSQL, an HTTP client or any publication/repair operation.
    for p in inputs:
        p.unlink()
    (root / ".local/csmar/contract-evidence" / f"financial-evidence-{digest}.json").unlink()
    return_value = storage.replay_full_documents(root, receipt["reference"]["sha256"])
    assert return_value == receipt


def test_replay_is_read_only_and_never_falls_back_to_network_or_database(archive, monkeypatch):
    root, _, _, _ = archive
    receipt = publish(archive)
    layout = storage._layout(root)
    paths = [p for p in layout.root.rglob("*") if p.is_file()]
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
    forbidden = Mock(side_effect=AssertionError("unexpected mutation or network"))
    monkeypatch.setattr(storage, "publish_immutable_bytes", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    monkeypatch.setattr("ashare_decision_engine.storage.postgres.connect", forbidden)
    assert storage.replay_full_documents(root, receipt["reference"]["sha256"]) == receipt
    forbidden.assert_not_called()
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


@pytest.mark.parametrize("change", ["changed_bytes", "swapped_source", "parser_failure", "parser_disagreement", "symlink", "parent_symlink", "oversize", "directory"])
def test_invalid_or_unparseable_input_has_no_durable_output(archive, monkeypatch, change):
    root, digest, inputs, parser = archive
    if change == "changed_bytes":
        inputs[1].write_bytes(inputs[1].read_bytes() + b"changed")
    elif change == "swapped_source":
        inputs[1].write_bytes(b"%PDF-another-source")
    elif change == "parser_failure":
        parser.side_effect = ValueError("isolated parser unavailable")
    elif change == "parser_disagreement":
        original = parser.side_effect
        parser.side_effect = lambda body, page: [original(body, page)[0] + "changed", original(body, page)[1]]
    elif change == "symlink":
        target = root / "real.pdf"
        inputs[1].rename(target)
        inputs[1].symlink_to(target)
    elif change == "parent_symlink":
        directory = root / "real"
        directory.mkdir()
        inputs[1].rename(directory / "interim.pdf")
        linked = root / "linked"
        linked.symlink_to(directory, target_is_directory=True)
        inputs = (inputs[0], linked / "interim.pdf")
    elif change == "oversize":
        inputs[1].write_bytes(b"%PDF-" + b"x" * 4_194_304)
    elif change == "directory":
        inputs[1].unlink()
        inputs[1].mkdir()
    with pytest.raises((ValueError, OSError)):
        storage.archive_full_documents(root, digest, *inputs)
    assert not storage._layout(root).root.exists()


@pytest.mark.parametrize("artifact", ["pdf", "source", "origin", "manifest", "missing_pdf", "missing_origin"])
def test_replay_rejects_changed_or_missing_retained_evidence_without_repair(archive, artifact):
    root, digest, _, _ = archive
    receipt = publish(archive)
    layout = storage._layout(root)
    paths = {
        "pdf": layout.root / receipt["documents"][0]["document_reference"]["path"],
        "source": layout.root / receipt["source_reference"]["path"],
        "origin": layout.root / storage._bundle_path(digest) / "retention.json",
        "manifest": layout.root / receipt["reference"]["path"],
    }
    path = paths.get(artifact.removeprefix("missing_"), paths["pdf"])
    if artifact.startswith("missing_"):
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b"changed")
    before = {p: p.read_bytes() for p in layout.root.rglob("*") if p.is_file()}
    with pytest.raises((ValueError, OSError)):
        storage.replay_full_documents(root, receipt["reference"]["sha256"])
    assert before == {p: p.read_bytes() for p in layout.root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("change", ["authority", "count", "cohort", "path", "clock", "naive_clock", "backdated_clock", "text_hash", "extra"])
def test_even_rehashed_manifest_cannot_change_epoch_authority_clocks_or_references(archive, change):
    root, digest, _, _ = archive
    receipt = publish(archive)
    value = {k: v for k, v in receipt.items() if k != "reference"}
    if change == "authority":
        value["source_acceptance_complete"] = True
    elif change == "count":
        value["native_statement_count"] = True
    elif change == "cohort":
        value["documents"][1] = copy.deepcopy(value["documents"][0])
    elif change == "path":
        value["documents"][0]["document_reference"]["path"] = "other/source.pdf"
    elif change == "clock":
        value["full_documents_retained_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif change == "naive_clock":
        value["full_documents_retained_at"] = datetime.now().isoformat()
    elif change == "backdated_clock":
        value["full_documents_retained_at"] = "2020-01-01T00:00:00Z"
    elif change == "text_hash":
        value["documents"][0]["selected_page_texts_sha256"] = "a" * 64
    else:
        value["latest"] = True
    raw = canonical_bytes(value)
    ref = storage._reference(hashlib.sha256(raw).hexdigest())
    layout = storage._layout(root)
    p = layout.root / ref.path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    (layout.root / storage._bundle_path(digest) / "retention.json").write_bytes(raw)
    with pytest.raises(ValueError):
        storage.replay_full_documents(root, ref.sha256)


def test_explicit_retry_recovers_first_retention_after_manifest_publication_failure(archive, monkeypatch):
    root, digest, _, _ = archive
    original = storage.publish_immutable_bytes

    def fail_manifest(**kwargs):
        if kwargs["target"].name == "manifest.json":
            raise OSError("publication interrupted")
        return original(**kwargs)

    monkeypatch.setattr(storage, "publish_immutable_bytes", fail_manifest)
    with pytest.raises(OSError):
        publish(archive)
    origin = storage._layout(root).root / storage._bundle_path(digest) / "retention.json"
    first = origin.read_bytes()
    monkeypatch.setattr(storage, "publish_immutable_bytes", original)
    receipt = publish(archive)
    assert origin.read_bytes() == first
    assert receipt["full_documents_retained_at"] == json.loads(first)["full_documents_retained_at"]


def test_cli_success_and_safe_offline_failure(archive, monkeypatch):
    root, digest, inputs, _ = archive
    monkeypatch.setattr("ashare_decision_engine.interfaces.csmar_cli._root", lambda root: archive[0])
    runner = CliRunner()
    result = runner.invoke(app, ["csmar", "archive-public-statement-pdfs", digest, *(str(p) for p in inputs)])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    result = runner.invoke(app, ["csmar", "replay-statement-pdfs", receipt["reference"]["sha256"]])
    assert result.exit_code == 0 and json.loads(result.output) == receipt
    result = runner.invoke(app, ["csmar", "replay-statement-pdfs", "a" * 64])
    assert result.exit_code == 1 and "retain the prior evidence" in result.output
    assert str(root) not in result.output
