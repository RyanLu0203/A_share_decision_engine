"""Read a pinned aggregate band study for the same development comparison."""

from __future__ import annotations

from pathlib import Path

from ashare_decision_engine.features.diagnosis_band_audit import METHODS, VERSION
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.level_study import SIDES
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256

GROUP = "diagnosis-band-study"


def match(reports: Path, study: str | None) -> str | None:
    if not study:
        return None
    require_sha256(study, field_name="study")
    matches = []
    for path in (reports / GROUP).glob("*.json"):
        data = read_report(reports, GROUP, path.stem)
        if data.get("study") == study and data.get("version") == VERSION:
            matches.append(path.stem)
    # A revision must get a new version. Never silently select the more flattering result.
    if len(matches) > 1:
        raise ValueError("ambiguous evidence for this band version")
    return matches[0] if matches else None


def load(reports: Path, study: Row, key: str) -> Row:
    row = read_report(reports, GROUP, key)
    if (
        row.get("version") != VERSION
        or row["study"] != study["sha"]
        or row["scheduled"] != study["counts"]["computed"]
        or row["observations"] + row["missing"] != row["scheduled"]
        or not study["start"] < row["first"] <= row["last"] <= study["end"]
        or any(row.get(k) is not False for k in PERMISSIONS)
        or row.get("development_only") is not True
    ):
        raise ValueError("different chronology or technical experiment")
    for side in SIDES:
        for method in METHODS:
            for group, n in (
                ("individual", row["observations"]),
                ("common", row[side]["pairedCount"]),
            ):
                cell = row[side][group][method]
                counts = cell["counts"]
                hits = counts["rejected"] + counts["passed"] + counts["undecided"]
                if (
                    any(type(x) is not int or x < 0 for x in counts.values())
                    or sum(counts.values()) != n
                    or cell["touched"] != hits
                    or cell["tested"] != hits + counts["not_reached"]
                    or (group == "common" and cell["tested"] != n)
                    or cell["rejectIfTouched"] != (counts["rejected"] / hits if hits else None)
                    or cell["passedIfTouched"] != (counts["passed"] / hits if hits else None)
                    or cell["reach"] != (hits / cell["tested"] if cell["tested"] else None)
                    or cell["rejectPerTest"]
                    != (counts["rejected"] / cell["tested"] if cell["tested"] else None)
                ):
                    raise ValueError("band outcome counts disagree")
    return {**row, "sha": key}
