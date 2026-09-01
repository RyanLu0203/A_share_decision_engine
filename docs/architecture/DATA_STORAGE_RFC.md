# RFC-001 — Data & Storage Architecture

**Status:** Accepted for MVP  
**Decision:** Parquet + DuckDB + SQLite, local-first lakehouse  
**Date:** 2026-09-01

## 1. Context

The target workload is not high-frequency order-book processing. It is a single-user analytical system that refreshes approximately 5,000+ A-share securities daily and stores:

- security/reference histories;
- daily OHLCV, valuation, turnover and adjustment factors;
- financial statements and indicators with publication/revision times;
- sector membership histories;
- announcements/news and external-market context;
- versioned features, labels, predictions and portfolio decisions;
- immutable daily snapshots and reports.

The workload is dominated by append/incremental batch writes and columnar analytical reads. It needs reproducibility and point-in-time correctness more than concurrent transactional throughput.

## 2. Decision

Use three complementary components:

1. **Parquet** — durable columnar storage for bronze, silver, gold and snapshot analytical tables.
2. **DuckDB** — embedded SQL engine for normalization, joins, feature generation, quality queries, research and backtest reads.
3. **SQLite** — mutable operational state for job runs, watermarks, dataset registry, portfolio state, watchlists, manual annotations and decision journal.

Use **Polars** as the default ETL/feature DataFrame engine. Use Pandas only at provider or library boundaries that require it, and convert immediately to Arrow/Polars-compatible structures.

## 3. Why Not the Alternatives Now

| Option | Decision | Reason |
|---|---|---|
| PostgreSQL / TimescaleDB | Defer | Valuable for remote multi-user/concurrent writes, but adds server operations, migrations and backup complexity without solving the current analytical bottleneck. |
| ClickHouse | Reject for MVP | Excellent large-scale analytics, but unnecessary for daily single-user data volumes and costly to maintain. |
| SQLite for all data | Reject | Simple but poor fit for wide multi-year analytical scans, schema evolution and column pruning. |
| DuckDB database file for all durable data | Reject | Useful cache/query layer, but Parquet datasets provide cleaner partitioning, portability, versioning and recovery. |
| Pandas-only CSV lake | Reject | CSV loses types, is large/slow and makes schema drift and null semantics fragile. |
| Full Iceberg/Delta/Hudi | Defer | Their catalog/concurrency/time-travel machinery is disproportionate for a local single-writer project. Manifests and immutable snapshots provide the required reproducibility. |

### Scale-up trigger

Reconsider PostgreSQL only when one of these becomes real:

- more than one writer or user;
- remote/mobile access requires shared mutable state;
- portfolio/annotation writes happen concurrently;
- local scheduling moves to a persistent server;
- operational state exceeds what a single SQLite writer comfortably handles.

Parquet/DuckDB can remain the analytical layer even after PostgreSQL is introduced.

## 4. Physical Layout

The data root is local and gitignored.

```text
data/
├── bronze/
│   └── provider=<provider>/dataset=<dataset>/ingest_date=YYYY-MM-DD/run_id=<id>/
├── silver/
│   └── dataset=<dataset>/year=YYYY/month=MM/part-*.parquet
├── gold/
│   ├── feature_set=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
│   ├── labels/version=<version>/year=YYYY/month=MM/part-*.parquet
│   ├── predictions/model=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
│   └── scores/policy=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
├── snapshots/
│   └── decision_date=YYYY-MM-DD/decision_time=HHMM/snapshot_id=<id>/
│       ├── manifest.json
│       ├── market.parquet
│       ├── sectors.parquet
│       ├── candidates.parquet
│       ├── portfolio.parquet
│       ├── actions.parquet
│       └── evidence.parquet
├── reports/
│   └── YYYY/MM/DD/<snapshot_id>.{json,md,html}
├── staging/
├── logs/
└── state/
    └── decision_engine.sqlite3

artifacts/
├── models/<model_version>/
├── calibration/<model_version>/
├── experiments/<experiment_id>/
└── benchmarks/<run_id>/
```

### Important partition rule

Do **not** create one file per symbol per day. It produces millions of tiny files and cripples metadata scans. Partition mainly by dataset and year/month; sort rows by `trade_date, symbol`. Daily ingestion writes a run-level staged file, then compacts into monthly partitions.

Target compacted file size is approximately 128–512 MB where practical. Small reference tables may remain single files with versioned replacements.

## 5. Lake Layers

### 5.1 Bronze — source-preserving ingestion

Purpose:

- retain sufficient source representation to diagnose schema changes;
- permit deterministic re-normalization;
- isolate provider failures from canonical tables.

Rules:

- append-only by `run_id`;
- never consumed directly by features or decisions;
- include provider name, request parameters excluding secrets, observation time, response/schema fingerprint and ingestion version;
- raw licensed data may be kept only where the provider contract permits; otherwise store a bounded normalized landing table plus non-sensitive structural metadata;
- never commit bronze data to GitHub.

### 5.2 Silver — canonical facts

Purpose:

- provider-independent field names and units;
- deduplicated effective-dated and point-in-time facts;
- stable source for features, research and replay.

Rules:

- primary keys are explicit;
- writes occur through `staging → validate → atomic promote`;
- provider-native column names never escape adapters/normalizers;
- missing values remain null, never zero-filled by default;
- records retain provenance and revision fields;
- unadjusted prices are canonical; adjusted series are derived through explicit factor joins.

### 5.3 Gold — versioned analytical products

Gold contains:

- features;
- labels;
- regime/sector/stock scores;
- model predictions and calibration outputs;
- portfolio risk measures;
- policy actions.

Every row includes:

- `as_of_time`;
- `feature_set_version` or `policy_version`;
- upstream dataset-version references;
- code commit and config hash;
- data-quality status.

Gold is rebuildable from silver and versioned code/config. It is not manually edited.

### 5.4 Snapshots — immutable decision truth

A snapshot freezes exactly what the user could see and act on at a given decision time. Snapshot contents never change after publication. Corrections create a new snapshot with `supersedes_snapshot_id`; the original remains intact.

## 6. Canonical Time Semantics

All nontrivial datasets carry explicit time semantics:

| Field | Meaning |
|---|---|
| `event_time` / `trade_date` | When the economic or market event occurred |
| `period_end` | Accounting period represented by a fundamental fact |
| `published_at` | Provider/source publication timestamp, when available |
| `available_at` | Earliest conservative time the fact could legally be known to the strategy |
| `observed_at` | Time this system obtained the payload |
| `ingested_at` | Time the normalized row entered the pipeline |
| `source_updated_at` | Provider’s last-update time, if supplied |
| `effective_from`, `effective_to` | Validity interval for membership/status/reference facts |
| `revision_id` | Version of a revised fact |
| `ingestion_run_id` | Lineage to a concrete fetch/normalization run |

Core PIT rule:

```text
A row is decision-eligible only when available_at is known
and available_at <= decision_time.
```

If a provider supplies only a date, the normalizer applies a documented conservative availability time by dataset. It must never infer an earlier time simply to increase coverage.

## 7. Canonical Dataset Contracts

### 7.1 Security master history

**Table:** `security_master_history`

Key:

```text
(symbol, effective_from)
```

Required fields:

- canonical symbol and provider symbols;
- exchange, board, security type and currency;
- list date, delist date;
- effective name;
- normal/ST/*ST/other risk-warning status;
- trading unit/lot size;
- effective interval and source lineage.

Never overwrite history with the latest name, board or status. Historical universe queries use the effective interval and decision date.

### 7.2 Trading calendar

**Table:** `trading_calendar`

Key:

```text
(exchange, session_date)
```

Fields:

- open/closed;
- previous/next open session;
- session open/close times;
- special session flags;
- rule version.

The expected daily universe is derived from both the calendar and security master—not from whichever symbols happen to return data.

### 7.3 Daily bars

**Table:** `daily_bar`

Key:

```text
(symbol, trade_date, provider)
```

Canonical accepted projection normally resolves to one primary record per `(symbol, trade_date)` while retaining source comparison evidence.

Fields:

- unadjusted open/high/low/close/pre-close;
- volume in shares and amount in CNY;
- return derived from unadjusted close/pre-close;
- suspension/tradability flags;
- board/rule version;
- provenance/PIT fields.

Checks:

- `low <= open, close <= high`;
- nonnegative volume/amount;
- price continuity against pre-close and corporate actions;
- expected-symbol coverage;
- duplicate and impossible-date rejection.

### 7.4 Daily indicators

**Table:** `daily_indicator`

Key:

```text
(symbol, trade_date)
```

Fields include, where licensed/available:

- turnover rate;
- volume ratio;
- total/free-float market capitalization;
- PE/PB/PS and dividend yield;
- total/free-float shares;
- provider and availability lineage.

Units are defined in the schema registry. Provider labels are never assumed equivalent without reconciliation.

### 7.5 Adjustment factors and corporate actions

**Tables:** `adjustment_factor`, `corporate_action`

Adjustment factors are stored independently. Derived adjusted price views specify:

- forward or backward adjustment convention;
- anchor date;
- factor source/version;
- dividend/split/rights treatment.

Backtests should use unadjusted executable prices while total-return features may use explicit adjusted-return views. Mixing adjusted entry prices with unadjusted cash flows is forbidden.

### 7.6 Suspension and price-limit rules

**Tables:** `suspension`, `market_rule_history`

The rule table is effective-dated by exchange, board, risk-warning status and event type. Do not hard-code one universal 10% or 5% rule: limits and special cases vary by board and have changed over time.

Store:

- limit ratio/rule;
- no-limit periods such as eligible new-listing sessions;
- rounding method/tick size;
- effective dates;
- source document reference.

### 7.7 Industry membership history

**Table:** `industry_membership_history`

Key:

```text
(symbol, taxonomy, level, effective_from)
```

Fields:

- taxonomy version, level and industry code/name;
- effective interval;
- announcement/publication and availability time;
- source and revision.

Current industry labels must never be backfilled across history. If a reliable historical membership source is unavailable, sector backtests start only from the first trustworthy effective date.

### 7.8 Fundamental PIT facts

Prefer a long fact table plus curated wide views.

**Table:** `fundamental_fact_pit`

Key:

```text
(symbol, statement_type, period_end, metric, revision_id)
```

Fields:

- report type and period;
- metric, value, unit and currency;
- announcement/publication time;
- `available_at`;
- original/revised status;
- source lineage.

Features such as earnings growth, ROE or margin must select the latest revision available at the decision time, not the latest revision known today.

### 7.9 Announcement and news events

**Tables:** `document_metadata`, `event_extraction`

Metadata fields:

- source document ID, URL/reference and hash;
- title, publisher/source, symbol/entity map;
- published time, observed time and language;
- document type and attachment reference;
- license/retention policy.

LLM output is a versioned derived record containing prompt/model version, structured event type, sentiment/catalyst/risk tags, quoted evidence spans where legally allowed and confidence. It never overwrites source metadata.

### 7.10 Global market and macro

**Tables:** `global_market_daily`, `macro_observation_pit`

Macro data must distinguish observation period from release/revision time. Revised macro series require vintage or availability-aware treatment; otherwise they are used only as contemporaneous context, not historical predictive features.

## 8. Data Source Matrix

| Dataset | Preferred source | Fallback/cross-check | Frequency | Main risk | MVP policy |
|---|---|---|---|---|---|
| Security list/basic | Tushare | AKShare / exchange lists | daily + history rebuild | status/history gaps | primary canonical after reconciliation |
| Trading calendar | Tushare | BaoStock / exchange | annual + daily check | holiday/special-session drift | two-source check |
| Daily OHLCV | Tushare unadjusted | AKShare/Tencent; BaoStock history | after close | endpoint/schema/partial batch | full-universe completeness gate |
| Daily valuation/turnover | Tushare `daily_basic` | AKShare spot/history where comparable | after close | field/unit differences | Tushare primary; fallback marked |
| Adjustment factor | Tushare `adj_factor` | independent return continuity checks | daily | convention errors | explicit factor table |
| Suspension/status/name | Tushare + exchange | AKShare | daily | historical incompleteness | effective-dated records |
| Industry membership | licensed/official taxonomy source | Tushare/other documented source | periodic | current-only membership | no historical backfill without evidence |
| Financial statements | Tushare or licensed source | iFinD after acceptance | announcement-driven | revisions/PIT | require announcement availability |
| Announcements | SSE/SZSE/BSE/CNINFO | licensed aggregator | event-driven | anti-bot, document parsing | metadata first; bounded retry |
| News/policy | selected licensed/public sources | optional provider | premarket | licensing/timestamp/noise | context only until validated |
| iFinD | optional paid source | never required for MVP | provider-specific | entitlement/schema/license | disabled by default |
| Overseas market | public/global adapter | secondary public source | premarket | outages/ticker changes | optional; stale flag |
| Macro/rates | official series such as FRED/central banks | secondary official source | release-driven | revisions/vintages | preserve release time |

### Source principles

- Tushare is the preferred structured A-share EOD/reference source when the account has sufficient access and fields.
- AKShare is valuable for breadth, rapid prototyping and cross-check/fallback, but provider webpages and schemas may change; it should sit behind adapters and fixtures.
- BaoStock is a useful free historical/calendaring cross-check, not the only canonical provider.
- Exchange/CNINFO announcements are authoritative, but acquisition must comply with access and data-use terms.
- iFinD is additive. The core system must remain useful when it is unavailable.

## 9. Provider Adapter Design

Each provider implements a narrow contract:

```python
class ProviderAdapter(Protocol):
    name: str
    def healthcheck(self) -> ProviderHealth: ...
    def fetch(self, request: DataRequest) -> ProviderResult: ...
```

Adapter responsibilities:

- translate canonical requests to provider calls;
- rate limiting, bounded retries and timeout;
- capture observation/request metadata;
- return source-shaped records to the normalizer;
- classify failures.

Adapter must not:

- calculate strategy indicators;
- silently fill missing rows;
- write silver/gold data directly;
- print credentials or full licensed payloads;
- make unbounded retries;
- change source units without a versioned normalizer.

## 10. Incremental Ingestion Protocol

Every dataset job follows:

```text
PLAN
  expected dates + expected universe + provider + prior watermark
FETCH
  bounded provider request(s)
LAND
  write run-scoped bronze/staging files
NORMALIZE
  canonical names, types, units and timestamps
VALIDATE
  schema, keys, ranges, coverage, PIT and reconciliation
PROMOTE
  atomic silver partition replacement + new dataset version
REGISTER
  SQLite run, watermark, manifest and lineage
COMPACT
  scheduled monthly optimization, never during incomplete runs
```

### Idempotency

A deterministic idempotency key includes:

```text
(dataset, provider, requested scope, normalization version, source snapshot identity)
```

Re-running a successful request must either become a no-op or create a new explicit provider revision; it must not duplicate canonical rows.

### Atomicity

- write to `staging/<run_id>`;
- fsync/close and validate;
- create manifest and checksums;
- replace/promote target partition atomically where supported;
- only then advance SQLite watermark;
- interrupted staging directories are recoverable and never queried as canonical.

## 11. Reconciliation and Quality

### Hard failures

- missing or duplicate primary key;
- impossible OHLC/negative volume;
- unknown symbol/board for a required market row;
- PIT timestamps violate decision availability;
- adjustment convention unknown;
- full daily batch below required core coverage;
- schema fingerprint changes without an accepted normalizer version.

### Soft warnings

- optional field missing;
- secondary provider unavailable;
- valuation differences within documented tolerance;
- optional global/news data stale;
- small number of newly listed or suspended symbols absent for explainable reasons.

### Provider reconciliation

Do not average conflicting source prices. Use an explicit source precedence policy and retain differences. A mismatch produces:

- primary value;
- secondary value;
- absolute/relative difference;
- tolerance result;
- resolution reason;
- dataset quality status.

## 12. SQLite Operational Schema

Minimum tables:

```text
provider_runs(
  run_id PK, provider, dataset, request_hash, started_at, ended_at,
  status, expected_rows, received_rows, accepted_rows, rejected_rows,
  schema_fingerprint, warning_count, error_category, code_commit, config_hash
)

watermarks(
  dataset PK, last_successful_event_date, last_dataset_version,
  last_run_id, updated_at
)

dataset_versions(
  dataset_version PK, dataset, manifest_path, manifest_hash,
  created_at, row_count, min_event_time, max_event_time, quality_status
)

snapshot_registry(
  snapshot_id PK, decision_time, manifest_path, manifest_hash,
  code_commit, config_hash, policy_version, model_version, status,
  supersedes_snapshot_id
)

portfolio_positions(
  portfolio_id, symbol, quantity, average_cost, acquired_at,
  source, effective_from, effective_to
)

cash_ledger(
  portfolio_id, event_id PK, event_time, amount, event_type, note
)

watchlist(
  symbol, effective_from, effective_to, thesis, invalidation, tags
)

decision_log(
  snapshot_id, symbol, action, prior_action, score, probability,
  target_weight_low, target_weight_high, reason_json, status
)

manual_overrides(
  override_id PK, effective_from, effective_to, scope, value_json,
  reason, created_at
)
```

Portfolio history is effective-dated. Editing today’s position must not alter a historical replay.

## 13. Snapshot Manifest

`manifest.json` includes:

- snapshot ID and decision time/timezone;
- Git commit;
- config and policy hashes;
- feature/model versions;
- all upstream dataset versions and hashes;
- data-health/degradation state;
- row counts and file checksums;
- portfolio-state version;
- report files;
- disabled modules and reasons;
- creation time and supersession relation.

A replay command resolves only manifest-pinned inputs. It never fetches current provider data.

## 14. Schema Evolution

- every dataset has a semantic schema version;
- additive nullable columns are backward-compatible when documented;
- unit, meaning, key or timestamp changes require a major schema version;
- normalizers are versioned and old snapshots retain their original version;
- DuckDB views expose a stable current projection while raw historical partitions remain unchanged;
- migration scripts produce new versions rather than mutating published snapshots.

## 15. Backup and Retention

- source code/config/docs: private GitHub;
- silver/gold/snapshots/SQLite: encrypted local backup plus periodic encrypted external/cloud backup;
- bronze: retain according to provider license and debugging value; prune reproducible public-source payloads on a schedule;
- models/experiments: retain promoted artifacts and bounded research history;
- paid raw data: follow license and never place in public repositories or general-purpose chat logs;
- test fixtures: synthetic or legally redistributable, small and sanitized.

Before copying SQLite, use a consistent backup operation or stop writers. Backup manifests and Parquet partitions together so registry references remain valid.

## 16. Security and Secrets

Secrets are obtained at runtime from environment variables or OS Keychain/secret store. Never place them in:

- YAML/TOML tracked files;
- commands saved to shell history where avoidable;
- log fields;
- manifests;
- exception messages;
- screenshots or chat;
- test fixtures.

Provider requests log parameter names and hashes, not tokens or unrestricted raw responses.

## 17. Implementation Sequence

1. SQLite schema and migration runner.
2. dataset registry and canonical schema definitions.
3. Tushare/AKShare/BaoStock adapters using recorded fixtures.
4. security master and calendar.
5. daily bar/indicator/adjustment/suspension jobs.
6. manifest/checksum and atomic promotion.
7. DuckDB catalog/views and Polars feature inputs.
8. industry/fundamental/event PIT tables.
9. snapshot writer and replay reader.
10. compaction, backup and data-health reporting.

## 18. Acceptance Tests

- same ingestion run executed twice creates no duplicate canonical records;
- provider schema change is detected before promotion;
- expected daily universe explains every absent symbol as suspension/listing/status/provider failure;
- historical universe excludes future listings and includes later-delisted securities while active;
- current industry membership cannot leak into a prior date;
- revised fundamentals are visible only after their availability time;
- adjusted-return view reconciles with corporate actions;
- interrupted staging does not advance watermark;
- snapshot replay produces identical hashes without network access;
- deleting DuckDB cache does not destroy durable analytical data;
- repository scan finds no credential, raw paid payload, Parquet lake or SQLite database.

## 19. References and Benchmark Sources

- DuckDB Parquet documentation: <https://duckdb.org/docs/stable/data/parquet/overview>
- DuckDB partitioned writes: <https://duckdb.org/docs/stable/data/partitioning/partitioned_writes>
- Tushare A-share documentation: <https://tushare.pro/document/2>
- AKShare stock documentation: <https://akshare.akfamily.xyz/data/stock/stock.html>
- BaoStock: <http://baostock.com/>
- Microsoft Qlib data layer: <https://github.com/microsoft/qlib>

These references inform the design; the implementation remains intentionally smaller than a general-purpose quant platform.
