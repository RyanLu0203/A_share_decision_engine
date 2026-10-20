from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from ashare_decision_engine.data.fundamental_metric_resources import (
    TUSHARE_CORE_V1_METRIC_DICTIONARY_FINGERPRINT,
    TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256,
    TUSHARE_CORE_V1_METRIC_DICTIONARY_VERSION,
    FundamentalMetricResourceIntegrityError,
    load_fundamental_metric_dictionary_resource,
)
from ashare_decision_engine.data.fundamental_metrics import (
    canonical_fundamental_metric_dictionary_bytes,
)
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalUnit,
    PeriodBasis,
    StatementType,
)
from ashare_decision_engine.data.providers.tushare import (
    TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS,
)

RESOURCE = (
    Path(__file__).resolve().parents[1]
    / "configs"
    / "fundamental_metric_dictionary.tushare_core.v1.json"
)

METRICS = {
    StatementType.BALANCE_SHEET: (
        "money_cap",
        "total_assets",
        "total_hldr_eqy_exc_min_int",
        "total_liab",
    ),
    StatementType.CASH_FLOW_STATEMENT: (
        "c_cash_equ_end_period",
        "free_cashflow",
        "n_cash_flows_fnc_act",
        "n_cashflow_act",
        "n_cashflow_inv_act",
    ),
    StatementType.INCOME_STATEMENT: (
        "n_income_attr_p",
        "operate_profit",
        "revenue",
        "total_revenue",
    ),
}
REQUIRED = {
    StatementType.BALANCE_SHEET: {
        "total_assets",
        "total_hldr_eqy_exc_min_int",
        "total_liab",
    },
    StatementType.CASH_FLOW_STATEMENT: {
        "n_cash_flows_fnc_act",
        "n_cashflow_act",
        "n_cashflow_inv_act",
    },
    StatementType.INCOME_STATEMENT: {
        "n_income_attr_p",
        "operate_profit",
        "total_revenue",
    },
}
ENDPOINTS = {
    StatementType.BALANCE_SHEET: (
        "balancesheet",
        "tushare.balancesheet.source.v1",
    ),
    StatementType.CASH_FLOW_STATEMENT: (
        "cashflow",
        "tushare.cashflow.source.v1",
    ),
    StatementType.INCOME_STATEMENT: (
        "income",
        "tushare.income.source.v1",
    ),
}


def _load_baseline():
    return load_fundamental_metric_dictionary_resource(
        RESOURCE,
        expected_sha256=TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256,
    )


def test_tushare_core_v1_resource_is_exact_canonical_and_self_fingerprinted() -> None:
    dictionary = _load_baseline()
    payload = RESOURCE.read_bytes()

    assert hashlib.sha256(payload).hexdigest() == (
        TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256
    )
    assert payload == canonical_fundamental_metric_dictionary_bytes(dictionary)
    assert dictionary.dictionary_version == TUSHARE_CORE_V1_METRIC_DICTIONARY_VERSION
    assert dictionary.provider == "tushare"
    assert dictionary.fingerprint == TUSHARE_CORE_V1_METRIC_DICTIONARY_FINGERPRINT


def test_tushare_core_v1_covers_all_explicit_company_statement_profiles() -> None:
    dictionary = _load_baseline()

    assert len(dictionary.source_projections) == 12
    assert len(dictionary.profiles) == 4
    assert len(dictionary.definitions) == 52
    assert {profile.comp_type for profile in dictionary.profiles} == {"1", "2", "3", "4"}

    for profile in dictionary.profiles:
        assert profile.profile_id == f"tushare-core-comp-type-{profile.comp_type}.v1"
        assert set(profile.statement_types) == set(StatementType)
        assert set(profile.filing_types) == set(FilingType)
        assert set(profile.consolidation_scopes) == set(ConsolidationScope)

        for statement_type in StatementType:
            projection = dictionary.projection_for(statement_type, profile.comp_type)
            endpoint, schema_version = ENDPOINTS[statement_type]
            assert projection.source_endpoint == endpoint
            assert projection.source_schema_version == schema_version
            assert projection.metric_fields == METRICS[statement_type]
            assert projection.nullable_columns == METRICS[statement_type]
            assert set(projection.source_columns) == (
                set(TUSHARE_FUNDAMENTAL_IDENTITY_FIELDS) | set(METRICS[statement_type])
            )

            definitions = dictionary.definitions_for_statement(
                statement_type,
                profile.comp_type,
            )
            assert {definition.source_field for definition in definitions} == set(
                METRICS[statement_type]
            )
            for definition in definitions:
                assert definition.metric == definition.source_field
                assert definition.unit is FundamentalUnit.CURRENCY
                assert definition.currency == "CNY"
                assert definition.source_scale == Decimal("1")
                expected_basis = (
                    PeriodBasis.INSTANT
                    if statement_type is StatementType.BALANCE_SHEET
                    else PeriodBasis.YEAR_TO_DATE
                )
                assert definition.period_basis is expected_basis
                if definition.metric in REQUIRED[statement_type]:
                    assert definition.required_for_profiles == (profile.profile_id,)
                else:
                    assert definition.required_for_profiles == ()


def test_resource_loader_requires_absolute_path_and_external_exact_hash(
    tmp_path: Path,
) -> None:
    relative = Path("configs/fundamental_metric_dictionary.tushare_core.v1.json")
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="absolute"):
        load_fundamental_metric_dictionary_resource(
            relative,
            expected_sha256=TUSHARE_CORE_V1_METRIC_DICTIONARY_RESOURCE_SHA256,
        )

    copied = tmp_path / "dictionary.json"
    copied.write_bytes(RESOURCE.read_bytes())
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="checksum"):
        load_fundamental_metric_dictionary_resource(
            copied,
            expected_sha256="0" * 64,
        )
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="lowercase"):
        load_fundamental_metric_dictionary_resource(
            copied,
            expected_sha256="A" * 64,
        )


def test_resource_loader_rejects_duplicate_and_noncanonical_json(tmp_path: Path) -> None:
    payload = RESOURCE.read_bytes()
    duplicate = payload.replace(
        b'{"definitions":',
        b'{"provider":"tushare","definitions":',
        1,
    )
    duplicate_path = tmp_path / "duplicate.json"
    duplicate_path.write_bytes(duplicate)
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="duplicate JSON key"):
        load_fundamental_metric_dictionary_resource(
            duplicate_path,
            expected_sha256=hashlib.sha256(duplicate).hexdigest(),
        )

    noncanonical = json.dumps(json.loads(payload), indent=2).encode("ascii")
    noncanonical_path = tmp_path / "noncanonical.json"
    noncanonical_path.write_bytes(noncanonical)
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="not canonical"):
        load_fundamental_metric_dictionary_resource(
            noncanonical_path,
            expected_sha256=hashlib.sha256(noncanonical).hexdigest(),
        )


def test_resource_loader_rejects_stale_internal_fingerprint(tmp_path: Path) -> None:
    body = json.loads(RESOURCE.read_bytes())
    body["effective_from"] = "2001-01-01"
    stale = json.dumps(
        body,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    stale_path = tmp_path / "stale.json"
    stale_path.write_bytes(stale)

    with pytest.raises(
        FundamentalMetricResourceIntegrityError,
        match="dictionary_fingerprint",
    ):
        load_fundamental_metric_dictionary_resource(
            stale_path,
            expected_sha256=hashlib.sha256(stale).hexdigest(),
        )


def test_resource_loader_rejects_leaf_and_ancestor_symlinks(tmp_path: Path) -> None:
    real_directory = tmp_path / "real"
    real_directory.mkdir()
    real_resource = real_directory / "dictionary.json"
    payload = RESOURCE.read_bytes()
    real_resource.write_bytes(payload)

    leaf_link = tmp_path / "dictionary-link.json"
    leaf_link.symlink_to(real_resource)
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="symbolic link"):
        load_fundamental_metric_dictionary_resource(
            leaf_link,
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )

    directory_link = tmp_path / "directory-link"
    directory_link.symlink_to(real_directory, target_is_directory=True)
    with pytest.raises(FundamentalMetricResourceIntegrityError, match="symbolic link"):
        load_fundamental_metric_dictionary_resource(
            directory_link / "dictionary.json",
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
