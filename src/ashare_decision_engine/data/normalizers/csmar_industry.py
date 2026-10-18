"""Observed CSMAR CITIC 2.0 definitions and dated, corroborated memberships.

The native security-specific implementation-start field supplies effective dates.
Annual observations only corroborate those intervals. They never extend or
create an interval. Publication uses the observed response as a conservative
bound, never an invented historical publication timestamp.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    PITMetadata,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.csmar_trading_sources import _day
from ashare_decision_engine.data.industry_membership import (
    IndustryMembershipRecord,
    validate_industry_membership_history,
)
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    validate_industry_taxonomy,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "csmar.citic-effective-history.observed.v1"
TAXONOMY = "citic"
VERSION = "csmar.p0217.2019-12-01"
SYSTEM = "P0217"
SYSTEM_NAME = "中信证券行业分类2.0修订版"
EFFECTIVE = date(2019, 12, 1)
SHANGHAI = ZoneInfo("Asia/Shanghai")
VERSION_FIELDS = ("IndClassifySystemCode", "IndClassifySystem", "ImplementDate", "AbandonDate", "InstitutionName")
NODE_FIELDS = ("INDUSTRYCODE", "INDCLASSIFYSYSTEMCODE", "INDUSTRYNAME", "P_INDUSTRYCODE", "INDUSTRYID", "RANK")
MEMBER_FIELDS = ("InstitutionID", "Symbol", "IndustryClassificationID", "IndustryClassificationName",
                 "ImplementDate", "IndustryCode", "IndustryName")
ANNUAL_FIELDS = ("Symbol", "EndDate", "IndustryClassificationID", "IndustryClassification", "IndustryCode1",
                 "IndustryName1", "IndustryCode2", "IndustryName2", "IndustryCode3", "IndustryName3")
TABLES = {"version": ("STK_INDCLASSIFYVERSION", VERSION_FIELDS, 100),
          "nodes": ("STK_INDCLASSIFYSETS", NODE_FIELDS, 1000),
          "membership": ("STK_INDUSTRYCLASS", MEMBER_FIELDS, 100),
          "annual": ("STK_IndustryClassAnl", ANNUAL_FIELDS, 100)}


def _clock(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("industry capture clock must be explicit")
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(0) or result > datetime.now(UTC):
        raise ValueError("industry capture clock must be observed UTC")
    return result


def _probe(payload: dict[str, Any], kind: str, observed: datetime, end: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    value = payload[kind]
    table, fields, limit = TABLES[kind]
    condition = "" if kind == "version" else "INDCLASSIFYSYSTEMCODE='P0217'" if kind == "nodes" else "Symbol='000001' AND IndustryClassificationID='P0217'"
    start = "" if kind == "nodes" else "2019-01-01" if kind == "annual" else "1990-01-01"
    finish = "" if kind == "nodes" else str(end)
    expected = {"table": table, "columns": list(fields), "condition": condition, "startTime": start, "endTime": finish}
    if (not isinstance(value, dict) or set(value) != {"format", "request", "count", "response", "capture_started_at", "capture_completed_at"}
        or value["format"] != "csmar.source-candidate-probe.v1" or value["request"] != expected
        or type(value["count"]) is not int or not 0 < value["count"] <= limit):
        raise ValueError("industry source scope/count differs")
    began, completed = _clock(value["capture_started_at"]), _clock(value["capture_completed_at"])
    if not began <= completed <= observed or end >= began.astimezone(SHANGHAI).date():
        raise ValueError("industry source history/clock differs")
    response = value["response"]
    if not isinstance(response, dict) or set(response) != {"fieldQueryVos", "previewDatas"}:
        raise ValueError("industry source envelope differs")
    rows, dictionary = response["previewDatas"], response["fieldQueryVos"]
    if not isinstance(rows, list) or len(rows) != value["count"] or any(not isinstance(row, dict) or set(row) != set(fields) for row in rows):
        raise ValueError("industry source truncated or projection differs")
    if not isinstance(dictionary, list) or len(dictionary) != len(fields):
        raise ValueError("industry source dictionary missing")
    by_field = {row.get("field"): row for row in dictionary if isinstance(row, dict)}
    if set(by_field) != set(fields):
        raise ValueError("industry source dictionary grain differs")
    for field in fields:
        kind_type = "Datetime" if field in {"ImplementDate", "AbandonDate", "EndDate"} else "decimal" if field in {"InstitutionID", "INDUSTRYID", "RANK"} else "Nvarchar"
        if by_field[field].get("fieldType") != kind_type:
            raise ValueError("industry source type changed")
    if kind == "membership" and by_field["ImplementDate"].get("fieldTitle") != "实施开始日期":
        raise ValueError("membership date is not attested as implementation start")
    if kind == "version" and by_field["ImplementDate"].get("fieldTitle") != "标准实行日期":
        raise ValueError("taxonomy implementation meaning changed")
    if kind == "nodes" and (by_field["RANK"].get("fieldTitle") != "行业层级" or by_field["P_INDUSTRYCODE"].get("fieldTitle") != "父类行业编码"):
        raise ValueError("taxonomy hierarchy meaning changed")
    return cast(list[dict[str, Any]], rows), cast(dict[str, Any], by_field)


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise ValueError("invalid industry text")
    return value


def normalize(payload: dict[str, Any], *, run_id: str) -> tuple[tuple[IndustryTaxonomyNode, ...], tuple[IndustryMembershipRecord, ...]]:
    if set(payload) != {"profile", "publication_basis", "history_end", "observed_at", *TABLES} or payload["profile"] != PROFILE or payload["publication_basis"] != "OBSERVED_RESPONSE_PUBLICATION_UPPER_BOUND":
        raise ValueError("unaccepted industry source closure")
    observed, end = _clock(payload["observed_at"]), _day(payload["history_end"])
    native = {kind: _probe(payload, kind, observed, end)[0] for kind in TABLES}
    versions = [row for row in native["version"] if row["IndClassifySystemCode"] == SYSTEM]
    if (len(versions) != 1 or versions[0]["IndClassifySystem"] != SYSTEM_NAME
        or _day(versions[0]["ImplementDate"]) != EFFECTIVE or versions[0]["AbandonDate"] is not None
        or versions[0]["InstitutionName"] != "中信证券股份有限公司"):
        raise ValueError("unaccepted taxonomy version or retirement semantics")
    digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    def pit(day: date, identity: str) -> PITMetadata:
        return PITMetadata(event_time=datetime.combine(day, time(), SHANGHAI), available_at=observed,
            observed_at=observed, ingested_at=observed, provider="csmar", source_record_id=identity,
            revision_id=digest, ingestion_run_id=run_id)
    nodes = []
    for row in native["nodes"]:
        if row["INDCLASSIFYSYSTEMCODE"] != SYSTEM or type(row["RANK"]) is not int or row["RANK"] not in {1, 2, 3}:
            raise ValueError("taxonomy source system/level differs")
        parent = _text(row["P_INDUSTRYCODE"])
        if (row["RANK"] == 1) != (parent == "0"):
            raise ValueError("taxonomy root sentinel differs")
        code = _text(row["INDUSTRYCODE"])
        nodes.append(IndustryTaxonomyNode(taxonomy=TAXONOMY, taxonomy_version=VERSION, level=row["RANK"],
            industry_code=code, industry_name=_text(row["INDUSTRYNAME"]), parent_industry_code=None if parent == "0" else parent,
            effective_from=EFFECTIVE, pit=pit(EFFECTIVE, f"{SYSTEM}/{code}")))
    canonical_nodes = tuple(sorted(nodes, key=lambda row: (row.level, row.industry_code)))
    validate_industry_taxonomy(canonical_nodes).raise_for_errors()
    by_code = {node.industry_code: node for node in canonical_nodes}
    if len(by_code) != len(canonical_nodes) or {node.level for node in canonical_nodes} != {1, 2, 3}:
        raise ValueError("taxonomy must contain a complete unique three-level tree")
    history = sorted(native["membership"], key=lambda row: row["ImplementDate"])
    starts = [_day(row["ImplementDate"]) for row in history]
    if len(set(starts)) != len(starts) or starts[0] < EFFECTIVE or starts[-1] > end:
        raise ValueError("membership effective dates outside taxonomy/history")
    paths = []
    for row in history:
        if (row["Symbol"] != "000001" or row["IndustryClassificationID"] != SYSTEM
            or row["IndustryClassificationName"] != SYSTEM_NAME or type(row["InstitutionID"]) is not int
            or row["InstitutionID"] <= 0):
            raise ValueError("membership identity differs")
        node = by_code.get(row["IndustryCode"])
        if node is None or node.level != 3 or node.industry_name != row["IndustryName"]:
            raise ValueError("membership leaf differs from exact taxonomy")
        path = [node]
        while node.parent_industry_code is not None:
            node = by_code[node.parent_industry_code]
            path.append(node)
        paths.append(tuple(reversed(path)))
    if len({row["InstitutionID"] for row in history}) != 1:
        raise ValueError("membership issuer identity changed")
    # A complete annual query independently checks each year-end. It does not
    # supply commencement dates or fill any gap in the effective history.
    expected_years = set(range(starts[0].year, end.year))
    observed_years = set()
    for row in native["annual"]:
        day = _day(row["EndDate"])
        if (day.month, day.day) != (12, 31) or day.year in observed_years or day.year not in expected_years or row["Symbol"] != "000001" or row["IndustryClassificationID"] != SYSTEM or row["IndustryClassification"] != SYSTEM_NAME:
            raise ValueError("annual industry population/date differs")
        observed_years.add(day.year)
        eligible = [index for index, start in enumerate(starts) if start <= day]
        if not eligible:
            raise ValueError("annual evidence predates effective membership")
        for node in paths[eligible[-1]]:
            if row[f"IndustryCode{node.level}"] != node.industry_code or row[f"IndustryName{node.level}"] != node.industry_name:
                raise ValueError("annual membership conflicts with effective history")
    if expected_years != observed_years:
        raise ValueError("annual corroboration history incomplete")
    published = _clock(payload["membership"]["capture_completed_at"])
    members = tuple(IndustryMembershipRecord(symbol="000001.SZ", taxonomy=TAXONOMY, taxonomy_version=VERSION,
        level=node.level, industry_code=node.industry_code, industry_name=node.industry_name,
        effective_from=starts[index], effective_to=starts[index+1] if index+1 < len(starts) else None,
        published_at=published, source_document_reference=f"csmar:observed-industry-response/{digest}",
        evidence_kind="historical_effective_interval", pit=pit(starts[index], f"000001/{SYSTEM}/{starts[index]}/{node.level}"))
        for index, path in enumerate(paths) for node in path)
    validate_industry_membership_history(members).raise_for_errors()
    return canonical_nodes, members


def source_result(payload: dict[str, Any], dataset: DatasetName) -> ProviderResult:
    if dataset not in {DatasetName.INDUSTRY_TAXONOMY, DatasetName.INDUSTRY_MEMBERSHIP}:
        raise ValueError("unsupported industry source dataset")
    identity = hashlib.sha256(canonical_bytes({"dataset": dataset.value, "source": payload})).hexdigest()
    run_id = f"csmar-industry-{identity}"
    # Count the explicit adapter projection, retaining every native query and
    # its independent count in options. One source leaf expands to its three
    # observed ancestors; native count 1 is never represented as native count 3.
    kind = "nodes" if dataset is DatasetName.INDUSTRY_TAXONOMY else "membership"
    request = DataRequest(dataset=dataset, request_id=run_id, start_date=EFFECTIVE,
        end_date=_day(payload["history_end"]), symbols=() if kind == "nodes" else ("000001.SZ",), options=payload)
    nodes, members = normalize(payload, run_id=run_id)
    records = nodes if kind == "nodes" else members
    rows = tuple(row.model_dump(mode="json", exclude={"pit", "schema_version"}) for row in records)
    return ProviderResult(provider="csmar", dataset=dataset, request=request, request_id=run_id,
        request_fingerprint=request_fingerprint(request), observed_at=_clock(payload["observed_at"]),
        source_columns=tuple(sorted(rows[0])), source_header_evidence=SourceHeaderEvidence.OBSERVED,
        source_schema_version=PROFILE+"."+kind, rows=rows)
