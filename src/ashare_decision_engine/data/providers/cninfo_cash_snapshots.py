"""Closed observed implementation cohort with source-supplied plan anchors.

Supporting governance documents establish identity, never partial canonical
revisions. The observation epoch is the actual assembly of all ten documents;
it is neither historical publication availability nor revision completeness.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.cninfo import SHANGHAI, document_url
from ashare_decision_engine.data.providers.cninfo_cash_actions import (
    NOTICES,
    _clock,
    _one,
    population_records,
    project,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "cninfo.000001-first-observed-implementation-bundle.v1"
POPULATION_SHA256 = "c3492251cc041685a9fbded22413cffdb991874f80b09a2b195773ec9e7f292a"


@dataclass(frozen=True)
class SupportingDocument:
    implementation: str
    document_sha256: str
    pages_sha256: str
    byte_size: int
    pages: int
    year: int
    annual: bool


PLANS = {
    "1222806519": SupportingDocument(
        "1223765073",
        "b8831b96a9a55d8c8dc693bf70da0d14be14f341dc4d53213a715b0f6676aafc",
        "0376c93f4b7cb9338b40578a4d2c6ff2f46bb56ff868bcd060f1578c4198eab1",
        489128,
        3,
        2024,
        True,
    ),
    "1224558628": SupportingDocument(
        "1224693497",
        "257ac4696047f970ae39e9e3b0c9f28ddd5c5e22ae67869fbf62474f6fca3460",
        "452c8243404f8933a9586013973d90a6842b1baddeb0803d93c9ba2338b1583f",
        145542,
        2,
        2025,
        False,
    ),
    "1225022895": SupportingDocument(
        "1225352449",
        "6f8c2dd53f03da0c7e67d94475708eef7681dd519b4e3b415ec67381b6bb6324",
        "8673ab5ecd968545749cc4cdb130c3623b222a0e124b896f8676caae1a67398d",
        149044,
        3,
        2025,
        True,
    ),
    "1225475347": SupportingDocument(
        "1225568476",
        "a38e0b165c60876460d81b56a065b58be4c158ae4e32979d83d8e29c21644547",
        "2ab51deb317dc702478de0f357d3403adb3eabdedf24fd319742d03aa2946c6c",
        144880,
        2,
        2026,
        False,
    ),
}
APPROVALS = {
    "1223646224": SupportingDocument(
        "1223765073",
        "546e9c7c36c8f0dd706ba337509d642d98f549d83e3db571cdf9f9a761007899",
        "37565f7631383839df019ba453d333381ce9c8c069da987cac6872cee4ab7d8b",
        499976,
        4,
        2024,
        True,
    ),
    "1225327040": SupportingDocument(
        "1225352449",
        "76ae62e0fbd0aad768d721f50acd22a96b401a13dd77af217422eac587ee6a4a",
        "4602eb5b9b75026b4726fc82b35d92de989eb197f49696a381567b1cde69425e",
        147163,
        4,
        2025,
        True,
    ),
}
SOURCE_METADATA = {
    "1222806519": ("2025-03-15", "2024年度利润分配预案公告"),
    "1224558628": ("2025-08-23", "2025年中期利润分配方案公告"),
    "1225022895": ("2026-03-21", "2025年度利润分配预案公告"),
    "1225475347": ("2026-08-15", "2026年中期利润分配方案"),
    "1223646224": ("2025-05-24", "2024年年度股东大会决议公告"),
    "1225327040": ("2026-05-23", "2025年年度股东会决议公告"),
}


def _supporting_documents(
    capsule: Any,
    profiles: dict[str, SupportingDocument],
    metadata: dict[str, Any],
    *,
    observed: str,
    format_name: str,
) -> dict[str, str]:
    if (
        type(capsule) is not dict
        or capsule.get("format") != format_name
        or capsule.get("population_sha256") != POPULATION_SHA256
        or any(
            capsule.get(k) is not False
            for k in (
                "canonical_published",
                "document_bodies_retained",
                "p3_complete",
                "revision_chain_admitted",
            )
        )
        or _clock(capsule["observed_at"]) > _clock(observed)
    ):
        raise ValueError("supporting source epoch, authority or clock differs")
    documents = capsule["documents"]
    if type(documents) is not list or len(documents) != len(profiles):
        raise ValueError("complete supporting source cohort required")
    texts: dict[str, str] = {}
    for document in documents:
        identifier = document["source_notice_id"]
        profile = profiles.get(identifier)
        if profile is None or identifier in texts:
            raise ValueError("unreviewed or duplicate supporting document")
        pages = document["page_texts"]
        day, title = SOURCE_METADATA[identifier]
        if (
            document["metadata"] != metadata.get(identifier)
            or metadata[identifier]["announcementTitle"] != title
            or metadata[identifier]["adjunctUrl"] != f"finalpage/{day}/{identifier}.PDF"
            or datetime.fromtimestamp(metadata[identifier]["announcementTime"] / 1000, SHANGHAI)
            .date()
            .isoformat()
            != day
            or document["related_implementation_notice_id"] != profile.implementation
            or document["source_url"] != document_url(metadata[identifier])
            or document["document_sha256"] != profile.document_sha256
            or type(document["byte_size"]) is not int
            or document["byte_size"] != profile.byte_size
            or type(pages) is not list
            or len(pages) != profile.pages
            or any(type(p) is not str for p in pages)
            or sum(map(len, pages)) > 60_000
            or document["page_texts_sha256"] != profile.pages_sha256
            or hashlib.sha256(canonical_bytes(pages)).hexdigest() != profile.pages_sha256
            or not _clock(document["download_started_at"])
            <= _clock(document["download_completed_at"])
            <= _clock(capsule["observed_at"])
        ):
            raise ValueError("supporting PDF identity, complete text or clock differs")
        text = re.sub(r"\s+", "", "".join(pages))
        if not text.startswith("证券代码：000001"):  # noqa: RUF001 — exact source punctuation
            raise ValueError("supporting source issuer differs")
        texts[identifier] = text
    return texts


def source_result(bundle: dict[str, Any]) -> ProviderResult:
    if (
        set(bundle) != {"profile", "implementation", "plans", "approvals", "observed_at"}
        or bundle["profile"] != PROFILE
    ):
        raise ValueError("observed implementation bundle profile differs")
    observed = _clock(bundle["observed_at"])
    implementation = bundle["implementation"]
    rows = project(implementation)
    if _clock(implementation["observed_at"]) > observed:
        raise ValueError("bundle observation precedes implementation observation")
    metadata = {r["announcementId"]: r for r in population_records(implementation["population"])}
    plans = _supporting_documents(
        bundle["plans"],
        PLANS,
        metadata,
        observed=bundle["observed_at"],
        format_name="cash-action-plan-chain-candidate.v1",
    )
    approvals = _supporting_documents(
        bundle["approvals"],
        APPROVALS,
        metadata,
        observed=bundle["observed_at"],
        format_name="cash-action-shareholder-approval-candidate.v1",
    )
    projected = []
    for identifier, profile in PLANS.items():
        row = next(r for r in rows if r["source_notice_id"] == profile.implementation)
        text = plans[identifier]
        pattern = (
            rf"{profile.year}年末期(?:拟以|以)每10股派发现金股利人民币([0-9]+\.[0-9]+)元"
            if profile.annual
            else r"每10股派发现金股利人民币([0-9]+\.[0-9]+)元"
        )
        (amount,) = _one(pattern, text)
        (shares,) = _one(r"总股本([1-9][0-9,]*)股为基数", text)
        if (
            Decimal(amount) != Decimal(row["cash_per_ten_source_cny"])
            or shares.replace(",", "") != row["source_current_total_shares"]
            or f"{profile.year}年{'年度' if profile.annual else '半年度'}权益分派实施公告"
            != row["source_title"]
        ):
            raise ValueError("source plan and implementation amount, share basis or period differ")
        if profile.annual:
            approval_id = next(
                k for k, p in APPROVALS.items() if p.implementation == profile.implementation
            )
            approval = approvals[approval_id]
            if (
                "审议通过了以下议案" not in approval
                or f"《平安银行股份有限公司{profile.year}年度利润分配方案》" not in approval
            ):
                raise ValueError("annual source approval does not establish the named plan")
        else:
            approval_id = None
            if re.search(r"本次利润分配方案不需提交股东(?:大会|会)审议", text) is None:
                raise ValueError("interim source governance basis is unsupported")
        projected.append(
            {
                **row,
                "source_plan_id": identifier,
                "source_approval_id": approval_id,
                "source_document_byte_size": NOTICES[profile.implementation].byte_size,
            }
        )
    run = "cninfo-cash-bundle-" + hashlib.sha256(canonical_bytes(bundle)).hexdigest()
    request = DataRequest(
        dataset=DatasetName.CORPORATE_ACTION, request_id=run, symbols=("000001.SZ",), options=bundle
    )
    return ProviderResult(
        provider="cninfo",
        dataset=DatasetName.CORPORATE_ACTION,
        request=request,
        request_id=run,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed,
        source_columns=tuple(sorted(projected[0])),
        source_schema_version=PROFILE,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=tuple(projected),
        warnings=(
            "FIRST_OBSERVED_IMPLEMENTATION_SNAPSHOTS_ONLY",
            "ACTION_REVISION_POPULATION_NOT_ATTESTED",
            "NO_EXECUTION_AUTHORITY",
        ),
    )
