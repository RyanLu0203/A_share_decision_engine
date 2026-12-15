"""Immutable daily run index, separate from stock- and model-specific records."""

from __future__ import annotations

from datetime import UTC, date, datetime

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting.diagnosis_center import restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.layout import LakeLayout

GROUP = "diagnosis-days"
VERSION = "diagnosis-update.v1"


def history(layout: LakeLayout, seed: str) -> list[Row]:
    require_sha256(seed, field_name="seed")
    results = []
    for path in (layout.reports / GROUP / seed).glob("*.json"):
        item = read_report(layout.reports, f"{GROUP}/{seed}", path.stem)
        start = datetime.fromisoformat(item["started"])
        end = datetime.fromisoformat(item["finished"])
        if (
            item["version"] != VERSION
            or item["seed"] != seed
            or not start <= end <= datetime.now(UTC)
            or any(item.get(k) is not False for k in PERMISSIONS)
            or item["day"] > item["through"]
            or item["month"] > item["day"]
        ):
            raise ValueError("invalid dated research index")
        for field in ("bundle", "previous"):
            require_sha256(item[field], field_name=field)
        results.append({**item, "sha": path.stem})
    return sorted(
        results, key=lambda row: (row["through"], row["finished"], row["sha"]), reverse=True
    )


def latest(layout: LakeLayout, seed: str, through: date) -> tuple[str, Row]:
    """Read the most recent usable publication in this lineage. Fail on integrity errors."""
    for item in history(layout, seed):
        if item["through"] <= through.isoformat() and item["error"] is None:
            data = restore(layout, item["bundle"])
            center = data["center"]
            if (item["day"], item["month"], item["through"]) != (
                center["market"]["day"],
                data["date"],
                center["through"],
            ):
                raise ValueError("daily index points to another observation")
            return item["bundle"], data
    data = restore(layout, seed)
    if data["sample"] or data["center"]["through"] > through.isoformat():
        raise ValueError("real archive on or before requested date required")
    return seed, data


def publish(layout: LakeLayout, run: Row, bundle: str, data: Row, *, error: str | None) -> Row:
    center = data["center"]
    entry = dict(
        **run,
        version=VERSION,
        bundle=bundle,
        day=center["market"]["day"],
        month=data["date"],
        finished=datetime.now(UTC).isoformat(),
        error=error,
        reviewed=len(center["details"]),
        sources={k: center[k]["sha"] for k in ("quarterly", "funding") if k in center},
        monthly=data["refs"]["monthly-quality"],
        panel=center["panel"],
        **PERMISSIONS,
    )
    require_sha256(entry["seed"], field_name="seed")
    ref = save_receipt(layout.reports, f"{GROUP}/{entry['seed']}", entry)
    return {**entry, "sha": ref.stem}
