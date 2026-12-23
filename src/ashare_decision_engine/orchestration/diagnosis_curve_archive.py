"""Recover exact sovereign fixings from a verified public stock observation on that day."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.data.providers.public_rates import ENDPOINTS
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_evidence import Row, verified
from ashare_decision_engine.storage.public_research import verify_receipt


def observation(reports: Path, digest: str, source: str) -> Row:
    proof = verify_receipt(verified(reports / "public-research" / (digest + ".json"), digest))
    if proof["kind"] != "stock" or source not in ENDPOINTS:
        raise ValueError("require a dated single stock observation")
    day = proof["trade_date"]
    (attempt,) = [a for a in proof["attempts"] if a["provider"] == source and not a["error"]]
    if (
        attempt["endpoint"] != ENDPOINTS[source]
        or not attempt["values"]
        or not datetime.fromisoformat(attempt["observed_at"])
        <= datetime.fromisoformat(proof["decision_time"])
        <= datetime.now(UTC)
    ):
        raise ValueError("archived fixing source or date is invalid")
    return dict(
        origin=digest,
        days=[day],
        values={day: attempt["values"]},
        provider=source,
        endpoint=ENDPOINTS[source],
        started=attempt["started_at"],
        observed=attempt["observed_at"],
        error=None,
        **PERMISSIONS,
    )


def find(reports: Path, wanted: set[str]) -> list[Row]:
    """Use hints for lookup only. Re-run the complete receipt before accepting any value."""
    if not wanted:
        return []
    import json

    results = []
    for path in sorted((reports / "public-research").glob("*.json")):
        if path.stat().st_size > 1_000_000:
            continue
        proof = json.loads(verified(path, path.stem))
        if proof.get("kind") != "stock":
            continue
        day = proof["trade_date"]
        for a in proof["attempts"]:
            if a["provider"] + "@" + day in wanted and not a["error"]:
                results.append(observation(reports, path.stem, a["provider"]))
    return results
