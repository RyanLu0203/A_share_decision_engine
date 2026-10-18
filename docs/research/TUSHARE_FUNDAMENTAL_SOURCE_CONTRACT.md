# Tushare financial-statement source contract

Status: implementation evidence reviewed on 2026-09-04.

This note records the provider-native facts that bound the first Tushare
fundamental adapter and normalizer. It is not a claim that a live account has
the required Tushare points, that the upstream service is available, or that
historical A-share coverage has passed acceptance.

## Official interfaces

The accepted source endpoints are the three raw financial statements:

- [`balancesheet`](https://tushare.pro/document/2?doc_id=36)
- [`income`](https://tushare.pro/document/2?doc_id=33)
- [`cashflow`](https://tushare.pro/document/2?doc_id=44)

For all three ordinary endpoints, `ts_code` identifies one security.
`start_date` and `end_date` bound **announcement dates**. The returned
`end_date` is instead the accounting period end. Callers and normalizers must
not confuse those two uses of the same provider-native name. Full-market
quarter retrieval belongs to the separate `*_vip` endpoints and is outside
the first adapter profile.

Every request uses an explicit `fields` projection. The immutable Bronze
result retains the provider-native metadata fields
`ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,end_type,update_flag`
and the metric fields selected by the exact versioned metric dictionary.
`end_type` remains opaque provider-native identity evidence in this profile.
V1 does not interpret it or use it to infer a filing period; canonical period
semantics come from the validated `end_date` boundary. A future profile must
version and test any semantic interpretation before relying on that code.

## Provider codes that must not be inferred

`comp_type` is the company type (`1` industrial, `2` bank, `3` insurer,
`4` securities firm). It is not consolidation scope.

`report_type` combines several independent concepts. The first canonical
profile accepts only:

- `1`: consolidated statement;
- `6`: parent-company statement.

Codes `2`, `3`, `7`, and `8` are single-quarter variants and conflict with the
canonical year-to-date income/cash-flow contract. Codes `4`, `5`, `9`, `10`,
`11`, and `12` represent adjusted comparative or retained pre-adjustment
forms whose semantics are not ordinary canonical revisions. They remain in
Bronze only and fail canonical normalization under this profile.

## Revision and availability boundary

The official [financial-data FAQ](https://tushare.pro/document/1?doc_id=122)
defines `update_flag=0` as initial data and `update_flag=1` as corrected data.
It does not provide a revision number, predecessor, stable announcement ID,
or intraday correction timestamp. Response order and numeric `report_type`
order therefore cannot support a canonical `revision_sequence`.

The first replayable normalizer is deliberately **original-only**:

- it promotes only one unambiguous `update_flag=0` row per exact statement
  identity;
- it rejects corrected, duplicated, or otherwise ambiguous rows instead of
  manufacturing a revision chain;
- it derives sequence zero only from the documented initial-data flag;
- it uses provider-native identity fields for row and revision references,
  never response order or a content hash;
- for date-only publication evidence it takes the later of `ann_date` and
  `f_ann_date`, maps that Shanghai date to exact local end-of-day, and does not
  make the fact available before the next Shanghai midnight.

Corrected rows can be promoted only by a future profile that binds a
source-backed revision chain or an exactly matched announcement document.
The provider's [full announcement interface](https://tushare.pro/document/2?doc_id=176)
is a possible evidence source, but matching and live entitlement are not part
of this stage.

## Metric semantics

The adapter does not own a hidden list of accepted financial fields. A
versioned, hash-bound dictionary owns each source projection, source-to-
canonical metric mapping, company-type profile, unit, currency, and required
metric set. Changing a field, mapping, requiredness rule, or source schema
requires a new dictionary identity. A requested field that is present but
null remains distinct from a field omitted from the projection; normalizers
never zero-fill either case.

The exact request `comp_type` is persisted as canonical
`source_company_type` lineage on every normalized fact. All facts in one
revision bundle must agree on it, and profile-aware completeness checks require
it to equal the selected profile's company type.

`full_statement_snapshot` means that one provider row was interpreted under
one exact dictionary projection as one atomic statement snapshot. It does not
claim that every economic line item published by the issuer was available or
non-null. Completeness is a separate dictionary-profile check with an explicit
caller-supplied statement-identity denominator. That supplied-scope assessment
does not attest the provider's acquisition horizon or historical population.
