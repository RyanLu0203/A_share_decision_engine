# RFC-001 — Data & Storage Architecture

**Status:** Accepted for MVP  
**Decision:** PostgreSQL for durable SQL intake and operational state; immutable Parquet/DuckDB analytical lake retained
**Date:** 2026-09-01

## 1. Context

The target workload is not high-frequency order-book processing. It is a single-user analytical system that refreshes approximately 5,000+ A-share securities daily and stores:

- security/reference histories;
- daily OHLCV, valuation, turnover and adjustment factors;
- financial statements and later metric-dictionary-backed indicators with
  publication/revision times;
- sector membership histories;
- announcements/news and external-market context;
- versioned features, labels, predictions and portfolio decisions;
- immutable daily snapshots and reports.

The workload is dominated by append/incremental batch writes and columnar analytical reads. It needs reproducibility and point-in-time correctness more than concurrent transactional throughput.

## 2. Decision

### User-directed PostgreSQL amendment (2026-09-19)

The user explicitly requests SQL storage without SQLite. New CSMAR intake therefore stores
exact CSV bytes (or canonical API result rows), provenance, normalized research observations
and quality reports in PostgreSQL 17, not in SQLite or a new Parquet-only landing path.
`csmar.import_batch` and `csmar.daily_observation` are written in one transaction. Duplicate
source/profile/request identities retain the first import and observation clock. Source
corrections create separate batches; readers must choose a batch, not sum overlapping imports.
Replay checks source identity, normalization, row count and the complete quality summary.
PostgreSQL NUMERIC preserves decimal values; ingestion refuses values requiring rounding.

The [whole-file intake profile](../CSMAR_POSTGRES.md#offline-file-import) binds deterministic
TRD_Dalyr CSV parts to a single source SHA-256 in `csmar.daily_file` and
`csmar.daily_file_part`. Each part with selected A shares references a standard observation
batch. Parts containing excluded B shares retain their complete original CSV bytes as well.
File registration, observation writes, exact replay, and file-wide A-share key checks share
one transaction. These research observations confer no historical availability or P2 status.

This amendment supersedes the PostgreSQL deferral below. Operational schema 7 now has a native
PostgreSQL backend for all 15 tables, with explicit copy/compare/cutover from legacy SQLite.
Configuration identities, immutable Parquet manifests, journal IDs and replay contracts remain
unchanged. A private JSON locator occupies the stable configured state path after cutover;
the consistent SQLite backup remains offline. PostgreSQL failures never trigger SQLite fallback.
See [the state operating guide](../STATE_POSTGRES.md) for writer quiescence, typed all-table
parity, native constraints, advisory-lock CAS, schema drift checks and recovery limitations.
The historical SQLite DDL/transaction descriptions below document legacy compatibility and
domain contracts, not the default production backend. No new production SQLite storage.

Local PostgreSQL uses a dedicated project cluster, peer authentication and an owner-only Unix
socket, with TCP disabled. Credentials/raw licensed bytes remain outside Git. This is not a
shared production service or protection against the machine owner editing their database.
Read [the operating guide](../CSMAR_POSTGRES.md) for initialization, import and backup.
CSMAR observations remain research-only: import does not attest publication times, full-market
coverage, vendor unit definitions, announcement entitlement or the accepted P2 contract.

### Concurrent public research intake

The [public EOD review](../DAILY_DATA_INTAKE.md#public-quote-review) implements a separate
user-directed fast preview and quality review. Compatible sources run concurrently without
a CSMAR dependency. Preview is provisional, final selection is independent of arrival order,
and source-specific gaps, errors, disagreements and field choices remain auditable under a
versioned policy. Only normalized research observations and their review are retained in
these local receipts. The formal comparison-only P2 contract below is unchanged. This
review cannot replace rows in an accepted market dataset or advance a watermark.

The [research warehouse](../RESEARCH_WAREHOUSE.md) archives the canonical review
as Bronze evidence, projects six research-only Silver tables, and builds a monthly
Gold valuation table from that version's trading list and reviewed fields. A separate
PostgreSQL `research` schema registers each manifest after full replay. The existing
`state` v7 schema and CSMAR tables are unchanged. Availability begins at the recorded
review time. A failed version is retained, with no cross-run backfill.

### Existing lake and registry implementation

Use three complementary components:

1. **Parquet** — durable columnar storage for bronze, silver, gold and snapshot analytical tables.
2. **DuckDB** — embedded SQL engine for normalization, joins, feature generation, quality queries, research and backtest reads.
3. **PostgreSQL** — mutable operational state for job runs, watermarks, dataset registry, portfolio state, watchlists, manual annotations and decision journal; also source-preserving CSMAR research intake.

Use **Polars** as the default ETL/feature DataFrame engine. Use Pandas only at provider or library boundaries that require it, and convert immediately to Arrow/Polars-compatible structures.

## 3. Why Not the Alternatives Now

| Option | Decision | Reason |
|---|---|---|
| PostgreSQL / TimescaleDB | PostgreSQL accepted by amendment; TimescaleDB deferred | CSMAR intake and operational state use PostgreSQL; no time-series extension is required. Legacy files have an explicit verified migration. |
| ClickHouse | Reject for MVP | Excellent large-scale analytics, but unnecessary for daily single-user data volumes and costly to maintain. |
| SQLite for all data | Reject | Simple but poor fit for wide multi-year analytical scans, schema evolution and column pruning. |
| DuckDB database file for all durable data | Reject | Useful cache/query layer, but Parquet datasets provide cleaner partitioning, portability, versioning and recovery. |
| Pandas-only CSV lake | Reject | CSV loses types, is large/slow and makes schema drift and null semantics fragile. |
| Full Iceberg/Delta/Hudi | Defer | Their catalog/concurrency/time-travel machinery is disproportionate for a local single-writer project. Manifests and immutable snapshots provide the required reproducibility. |

### Scale-up trigger

The original scale-up triggers below explain the former deferral; the user-directed amendment
has already introduced PostgreSQL without requiring these triggers:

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
│   └── provider=<provider>/dataset=<dataset>/run_id=<id>/
│       ├── payload.json
│       └── manifest.json
├── silver/
│   └── dataset=<dataset>/year=YYYY/month=MM/part-*.parquet
├── gold/
│   ├── feature_set=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
│   ├── labels/version=<version>/year=YYYY/month=MM/part-*.parquet
│   ├── predictions/model=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
│   └── scores/policy=<version>/as_of_date=YYYY-MM-DD/part-*.parquet
├── snapshots/
│   └── decision_date=YYYY-MM-DD/decision_time=HHMMSSffffff/snapshot_id=<content-hash>/
│       ├── manifest.json        # commit point; published last
│       ├── request.json
│       ├── decision.json       # completed P9 runs only
│       ├── report.json
│       └── report.md
├── reports/
│   └── YYYY/MM/DD/<snapshot_id>.{json,md}
├── staging/
├── logs/
└── state/
    └── decision_engine.sqlite3  # private JSON PostgreSQL locator after cutover; suffix retained for config identity

artifacts/
└── forecast/
    ├── experiments/<artifact_id>/artifact.json
    ├── models/<artifact_id>/artifact.json
    ├── calibration/<artifact_id>/artifact.json
    └── reports/<artifact_id>/artifact.json
```

The P7 paths above are immutable content identities, never model-version aliases or `latest`
pointers. They are local research evidence rather than Gold or serving-registry state.

### Important partition rule

Do **not** create one file per symbol per day. It produces millions of tiny files and cripples metadata scans. Partition mainly by dataset and year/month; sort rows by `trade_date, symbol`. Daily ingestion writes a run-level staged file, then compacts into monthly partitions.

Target compacted file size is approximately 128–512 MB where practical. Small reference tables may remain single files with versioned replacements.

## 5. Lake Layers

### 5.1 Bronze — source-preserving ingestion

Purpose:

- retain sufficient source representation to diagnose schema changes;
- retain the exact input required for deterministic normalization replay and later normalizer
  migrations;
- isolate provider failures from canonical tables.

Rules:

- append-only by `run_id`;
- never consumed directly by features or decisions;
- include provider name, request parameters excluding secrets, observation time, response/schema fingerprint and ingestion version;
- raw licensed data may be kept only where the provider contract permits; otherwise store a bounded normalized landing table plus non-sensitive structural metadata;
- never commit bronze data to GitHub.

The implemented provider-result artifact is immutable and exact-idempotent: a repeated
`run_id` may select the existing directory only when both canonical payload and manifest bytes
match. The manifest pins the request fingerprint, source schema/header evidence, observation
time, row count, byte size and payload checksum. Strict market replay resolves the
data-root-relative manifest reference and verifies those bytes for every owning batch. This
source evidence is joined to deterministic output evidence for the four supported Tushare
market projections: immutable v1 profiles bind the exact primary result, normalizer,
all-in-scope row selection and deterministic PIT attribution. Trusted publication,
materialization, commit, registration and historical-replay paths rebuild and compare the
complete canonical table. Supporting sources remain exact audit evidence and cannot
contribute accepted rows under v1. A deterministic normalizer-domain failure is instead
published as a separate, content-addressed `market-normalization-failure.v1` JSON artifact.
It is not a `BatchManifest`, quality artifact or commit and cannot contribute canonical rows.
Verification reloads exact Bronze, reloads the pinned expected universe when the scope is
full-universe, reruns the frozen normalizer over the exact scope, and requires structural
equality with the declaration. Its diagnostic payload stores only an allowlisted
stage/kind/exception type and a non-sensitive diagnostic hash; it never stores or hashes raw
exception text, tracebacks or provider-native values. Successful normalization,
preflight/integrity failures and unexpected/system exceptions produce no artifact. A
comparison-only daily-bar reconciliation policy is now implemented separately: it replays
exact Tushare and BaoStock Bronze inputs but preserves Tushare as the only accepted source.
Provider selection, secondary-row substitution and automatic fallback remain future work.

### 5.2 Silver — canonical facts

Purpose:

- provider-independent field names and units;
- deduplicated effective-dated and point-in-time facts;
- stable source for features, research and replay.

Rules:

- primary keys are explicit;
- writes occur through `staging → validate → atomic promote`;
- published reference data lives in immutable, content-addressed version directories; a
  correction creates a new version rather than replacing accepted files;
- each published version has a canonical manifest that pins schema and normalizer versions,
  primary key, row/date bounds, provider/run lineage, quality summary and file checksums;
- provider-native column names never escape adapters/normalizers;
- missing values remain null, never zero-filled by default;
- records retain provenance and revision fields;
- unadjusted prices are canonical; adjusted series are derived through explicit factor joins.

### 5.2.1 Verified market analytics read boundary

The implemented catalog is a manifest-pinned read boundary over the four identity-registered
P2 market contracts: `daily_bar`, `daily_indicator`, `adjustment_factor` and `suspension`.
Every included dataset is supplied as an explicit exact commit-manifest reference. Opening the
catalog first completes the highest-level Bronze-through-Silver replay, including all retained
history and transitive evidence, and then materializes only the partition map named by the
current head generation. It does not glob lake directories, discover unreferenced files or
resolve a mutable "latest" pointer. A head commit created after the requested decision time is
rejected.

The public Arrow projection is independently bounded by the five canonical PIT clocks. The
row's event, availability, observation and ingestion timestamps must all be present and no
later than `decision_time`; `source_updated_at` may be null, but when present must also be no
later than the cutoff. The catalog attestation records exact head identity, schema/content
hashes, row counts and the commit, partition, batch and optional reconciliation statuses. Its
effective status is the worst of those components, so an AMBER comparison cannot be hidden by
a GREEN commit; GREEN and AMBER are retained and RED is refused at catalog construction.

The catalog stores only canonical Arrow tables and opens a disposable in-memory DuckDB
connection for each bounded selection. Its public query API accepts an identity-registered
dataset plus validated column, date and canonical-symbol filters; it does not accept caller
SQL. DuckDB external access, extension installation/loading/autoload and temporary spill are
disabled before verified Arrow is registered or a generated query is evaluated. Memory,
threading, logging/profiling and related resource settings are fixed and the connection
configuration is locked. Closing or discarding this cache cannot affect manifest or Parquet
truth, and no persistent DuckDB file is created.

Feature consumers receive a `MarketFeatureInput` only through its loader. The loader binds the
requested dataset to the catalog view and attestation, requires the exact registered Arrow
schema and deterministic sort order, verifies that the source row count is exactly attested,
and then rechecks PIT and the requested date/symbol scope. Construction is closed over the
loader so a caller cannot splice a subset under an unrelated or larger attestation. An end
date after the catalog decision date in `Asia/Shanghai` fails even when the requested result
would be empty. Arrow remains the required interchange; Polars is imported lazily only for an
optional conversion. The loader itself publishes neither derived values nor durable state;
adjusted-return calculation is the separate, closed transform below, and neither boundary
publishes Gold or provides a persistent analytical database.

### 5.2.2 Factor-adjusted daily-return feature boundary

The implemented `factor_adjusted_daily_return.v1` transform consumes only the verified
`daily_bar` and `adjustment_factor` feature inputs and returns a factory-only Arrow batch. For
each symbol it requires the price and factor provider to be exactly Tushare, joins every
history-scope bar to its exact same-day factor, and calculates adjacent actual-bar return:

```text
(P_t F_t) / (P_{t-1} F_{t-1}) - 1
```

`history_start_date` may precede `output_start_date` to provide the previous actual bar for the
first requested result. Adjacency follows accepted observations rather than calendar days, so
weekends, holidays and suspension gaps retain the real `previous_trade_date`; the first bar
without history carries a null return and `NO_PREVIOUS_INPUT_BAR`. Every history-scope bar must
have one exact same-day factor. The transform does not zero-fill, interpolate, substitute
`pre_close` or mix providers, and a missing, duplicate, non-positive or wrong-provider input
fails the complete batch.

Arithmetic runs in a high-precision Decimal context and rounds only the final return to
`1e-12` using round-half-even. The public schema remains `decimal128(24,12)`; a mathematically
valid extreme that cannot fit that type is a deterministic whole-batch failure rather than a
silent widening or partial result. `event_time` is the current bar event. `available_at`,
`observed_at` and `ingested_at` are the maxima across the current bar/factor and, when a prior
bar exists, the previous bar/factor. The output retains both exact catalog attestations and
exposes the worse upstream GREEN/AMBER quality; RED never enters the transform.

This output is a feature-only total-return measure derived from factor-adjusted closes, not a
price at which a backtest or portfolio may execute. It is not yet independently reconciled against a
corporate-action ledger, published as Gold, backed by a persistent DuckDB database or validated
against live provider access.

### 5.2.3 Observed provider adjusted-price-change feature

The separate `provider_adjusted_price_return.v1` schema and
`baostock-observed-back-price-ratio.v1` policy consume verified canonical bars
and factors with the exact same symbol/date keys and provider. Each current
unadjusted close times its native back-price factor is compared with the previous
actual close times its factor. `pre_close` is unused. Observation gaps retain
their actual previous date, and the first observation has a null anchor.
The fixed 64-digit Decimal calculation rounds only the final decimal fraction
to `1e-12` with half-even rounding; invalid, unmatched or unrepresentable inputs
fail the whole request. All four contributing source clocks remain bounded by
the explicit knowledge cutoff, with derived clocks taking their maxima.

Its factory-only batch has a distinct type, schema and price-change field; it
does not change the Tushare v1 transform, its metadata, P4/P5 consumer contracts
or their promotion conditions. Provider-adjusted price changes do not attest
investor distribution returns, dividend reinvestment, tax, payment, cash flows
or account NAV.

The observed-source publisher first replays the exact PostgreSQL/native/
document/calendar/Parquet closure of the retained quote and factor normalizations.
That profile proves official-session coverage; the generic canonical arithmetic
alone makes no such coverage claim. Derived rows are stored only in immutable
Gold Parquet with content-addressed manifests and a readable report. The manifest
binds both source receipts and heads, the explicit decision time, complete fixed
policy, schema/content identities, code provenance, quality and byte references.
Read-only replay rebuilds the canonical feature from the same source closure and
requires exact stored rows and report bytes. Exact retries check the completed
manifest first and never repair missing evidence. No operational registry,
watermark, full eleven-input P3 closure or decision journal is changed. Artifacts
remain research-only with `policy_use_authorized=false` and
`investor_total_return_attested=false`.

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

The P4 v1 market/sector result is currently a content-addressed in-process Gold contract rather
than a persisted Gold dataset. `market-sector-baseline.v1` binds the exact P3 decision-snapshot
path/SHA and snapshot ID, a required P4 `code_version`, the complete regime and sector policies,
and the hashed regime and sector diagnostics. Its builder reopens the four exact market heads and compares each
scoped Arrow table byte-semantically and by canonical content hash with the replayed P3
projection. Industry histories are reloaded from their exact manifest refs. Persistence may be
added only with the same immutable write/load/replay discipline; a mutable `latest` pointer or
SQLite row must never become analytical authority.

P4 v1 deliberately records `historical_universe_coverage_attested=false`, mandatory
`HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED` and
`HISTORICAL_SESSION_CALENDAR_UNATTESTED`, `DEGRADED` readiness and non-execution semantics.
Source integrity can remain GREEN while those analytical-coverage limitations remain degraded.

P5 v1 follows the same in-process Gold boundary. Its storage-backed builder first reattests the
exact P3 snapshot and content-addressed P4 result, then reopens the four pinned market heads,
compares the scoped Arrow tables with the P3 projections and derives factor-adjusted returns.
`stock-discovery-result.v1` binds the P3 snapshot identity, P4 sector-leaderboard identity,
expected-universe hash, market/table hashes, membership projection, eligibility evidence,
optional-evidence state and complete stock-discovery policy. A second
`stock-discovery-baseline.v1` envelope binds that result to the exact P3 manifest reference, P4
baseline ID and code version. Both identifiers are hashes of canonical semantic content. Runtime
integrity checks rebuild the nested contracts and re-run envelope invariants; rehashing a mutated
object cannot promote the research-only flags or the v1 unavailable optional feature families.

No mutable catalog pointer, caller-supplied row set or deserialized unverified snapshot is an
analytical authority. P5 is not yet a persisted Gold dataset: cross-process reuse will require an
immutable write/load/replay contract equivalent to P3. The v1 output is always `DEGRADED` because
historical universe/session coverage and upcoming execution-session tradability are unattested;
it is research priority only and cannot authorize an order.

#### 5.3.1 P7 Forecast V1 research artifacts

P7 does not turn a mutable model file or experiment row into analytical truth. Its implemented
contracts use canonical semantic hashes for `forecast-feature-panel.v1`,
`forecast-label-panel.v1` and `expanding-purged-four-block.v1`; linear/LightGBM model,
calibration and promotion-assessment objects are also canonical, while OOS metrics are
reconstructable summaries. The compact `forecast-research-artifact.v1` store can atomically
publish canonical JSON payloads under the closed `experiments`, `models`, `calibration` and
`reports` kinds. Publication as Gold and a mutable serving/champion registry remain separate
work. A hash proves content integrity only: it does not attest live source acquisition,
historical coverage, model value or authority to change a portfolio.

The feature panel binds the exact P3/P5 source gate, feature schema/set version, symbol,
official signal session and feature `decision_time`/`as_of_date`. Forecast V1 fixes that
decision clock at 08:30 Asia/Shanghai, requires a strictly prior `as_of_date`, and accepts a
regular-session return close only at exactly 15:00 Asia/Shanghai. The label panel separately
binds label `available_at`, status and every stock/benchmark return observation used across the
3/5/10/20-session horizons. Every non-`AVAILABLE` outcome retains an explicit reason status and
cannot carry partial outcome values or be imputed. An exchange-open-session sequence is a
required input; horizons are never derived from natural
days or from the next non-null security rows.

The benchmark is an independent labelled series in the forecast contract. The configured v1
research default is `equal_weight_effective_universe_daily.v1`, derived from the effective
research universe. It is not an official CSI feed or independent index implementation. Because
the current upstream boundary does not attest complete historical effective-universe coverage,
that comparator carries a survivorship blocker. A future official benchmark must arrive through
its own licensed/source-backed ingestion, PIT timestamps, calendar semantics, immutable bytes
and replay manifest; citing an index methodology does not satisfy that storage contract.

Every fold-plan artifact preserves the complete date-grouped membership of chronological
train, calibration-fit, calibration-select and test blocks, plus the purged rows and
official-session embargo at each boundary. All symbols from one signal session remain together.
Scaling/model fitting may use train only; calibrator candidates fit on calibration-fit, are
chosen on the later calibration-select block and are refit on the combined calibration rows;
the frozen test partition is evaluation-only. Each local artifact uses
`<kind>/<artifact_id>/artifact.json`, exact canonical bytes, no-clobber publication and
byte-verified load; symlinks, traversal, broad roots and mutable `latest` paths fail closed. A
future promotable experiment/report payload must bind at least:

- exact input snapshot/source-gate, feature panel and label panel hashes;
- benchmark and historical-universe warning state;
- label, split, estimator, calibration and metric policy versions;
- every fold boundary and OOS prediction hash;
- code/config commit or hash and exact Python/scikit-learn/LightGBM versions;
- Brier score, log loss, ECE/reliability, precision@K, daily rank IC and P6 cost-evidence refs;
- readiness, disabled reasons and `policy_use_authorized=false`.

The current P7 research bundle embeds the exact validated config and its canonical hash, and
the model artifacts bind their relevant library versions. It deliberately does not claim a
source-control revision or P6 cost-evidence reference while those acceptance artifacts do not
exist; both remain explicit prerequisites outside this disabled research store.

The linear and calibration artifacts store JSON-safe parameters rather than pickle/joblib.
LightGBM stores native model text plus its exact text hash, parameters and library version.
Neither is identity or authority outside its content-addressed envelope. LightGBM remains a lazy
`ml` extra, so loading the core package or P8 rules-only path must not import it.

`SYNTHETIC_VALIDATED` is restricted to closed fixtures and never grants recommendation or
trading authority. The current `P3_P5_RESEARCH` source mode and every real-input/model result are
`RESEARCH_ONLY_DEGRADED` and disabled. P8 remains rules-only and no decision snapshot may treat
a P7 research artifact as a policy input.

### 5.4 Snapshots — immutable decision truth

A snapshot freezes exactly what the user could see and act on at a given decision time.
Snapshot contents never change after publication. Corrections create a new snapshot with
`supersedes_snapshot_id`; the original remains intact.

The implemented `decision-input-snapshot.v1` is the input boundary, not a decision or report.
It contains no score, model prediction, policy action, target weight or portfolio mutation. It
requires exactly eleven replay roots: Silver security master and trading calendar; P2 daily
bar, daily indicator, adjustment-factor and suspension dataset commits; and Silver industry
taxonomy, industry membership, fundamental, corporate-action and announcement histories.
Each root binds its canonical content-addressed path, externally supplied manifest SHA-256,
logical dataset version, schema and closed reader version, source artifact creation time and
effective replay quality. Market `effective_quality` is the verified catalog's transitive
worst quality, not merely the top commit's local quality.

Each root also carries a separate `resolved-pit-projection.v1`: one canonical explicit scope,
closed resolver version, shared UTC `decision_time`, selected-row count and selected-row
content hash. The scope preimage—not only its hash—is durable. It records the expected-universe
hash and the exact exchange/date range, taxonomy/version/level or symbol-history range needed
for replay. The four P2 scopes are identical, taxonomy and membership scopes are identical,
and fundamental/corporate-action/announcement scopes are identical. Inclusive range ends may
not exceed the Shanghai decision date. Replay applies the dataset's publication/effective and
`available_at` rules and rejects selected evidence whose system clocks (`observed_at`,
`ingested_at` or source-update clock when present) exceed the cutoff.

All eleven source artifacts must have `artifact_created_at <= decision_time <= created_at`.
`expected-universe-artifact.v1` is the deliberate exception only with respect to the derived
JSON's own creation time: v1 has no such field, so the same deterministic proof may be generated
after the cutoff. It is not evidence that the derived JSON existed historically. Its exact
security-master/calendar paths, manifest hashes and logical versions must equal the two source
bindings; those source manifests must predate the cutoff, and replay must reproduce the same
universe hash, symbols, exchange scope and warnings at that cutoff.

The snapshot ID equals its canonical content hash. Publication uses
`snapshots/decision_date=<date>/decision_time=<HHMMSSffffff>/snapshot_id=<hash>/manifest.json`,
never a mutable `latest` pointer, and exact existing bytes are the only idempotent reuse.
Integrity is separate from readiness and history coverage: successful byte/domain replay is
GREEN integrity, while unsupported BSE scope, effective AMBER input quality and unavailable
optional modules keep readiness degraded. V1 fixes `history_coverage_attested=false` and
retains `HISTORY_COVERAGE_UNATTESTED`; `market_rule` and `security_trading_event` remain
explicit unavailable optional modules. Registration replays this complete closure before
SQLite mutation. The existing registry column named `policy_version` stores
`decision-input-binding-profile.v1` for these rows; that value identifies this input-binding
contract and is not a trading or allocation policy. `model_version` remains null and `status`
stores replay-derived input readiness. Supersession inserts a new immutable registry row and
never updates the old snapshot's bytes or meaning.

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
| `effective_from`, `effective_to` | Half-open `[effective_from, effective_to)` validity interval for membership/status/reference facts |
| `revision_id` | Version of a revised fact |
| `ingestion_run_id` | Lineage to a concrete fetch/normalization run |

Core PIT rule:

```text
A row is decision-eligible only when available_at is known
and available_at <= decision_time.
```

If a provider supplies only a date, the normalizer applies a documented conservative availability time by dataset. It must never infer an earlier time simply to increase coverage.

For canonical security history, `list_date` is inclusive and `delist_date` is exclusive:
`delist_date` is the first date on which the security is no longer legally listed. A provider
whose field means “last listed date” must convert it explicitly in a versioned normalizer;
the canonical query must not guess.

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

Legal-universe queries additionally require known `available_at <= decision_time`. ST and
other risk-warning securities remain part of the legal listed universe; later candidate
filters decide whether they are investable. Current identity observations from a provider
that omits effective history are retained only as reconciliation evidence. They cannot be
converted into historical `security_master_history` rows by backfilling today’s identity.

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

The canonical calendar contains one row per exchange and natural day, including closed days.
Previous/next open-session links are derived from the accepted open/closed sequence. A primary
and fallback open/closed disagreement is a hard failure; fallback unavailability is an
explicit degraded warning rather than silent agreement.

The implemented offline adapter/normalizer scope is deliberately narrower than the canonical
contract: Tushare accepts SSE/SZSE calendars and BaoStock accepts SSE only. No accepted BSE
trading-calendar source has been implemented. BSE or otherwise unsupported calendar requests
therefore fail closed; a complete three-exchange calendar is not yet operationally validated.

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
- nonnegative volume/amount, with `(volume_shares == 0) iff (amount_cny == 0)`;
- for positive turnover, `low * volume_shares - 10 CNY <= amount_cny <= high *
  volume_shares + 10 CNY` under the versioned `daily_bar.v1` rounding tolerance;
- price continuity against pre-close and corporate actions;
- expected-symbol coverage;
- duplicate and impossible-date rejection.

The first P2 implementation slice provides strict, frozen canonical records for daily bars,
adjustment factors, daily indicators and suspensions. Numeric contracts reject silent bool,
NaN/Inf and lossy coercion; bars remain explicitly unadjusted and use shares/CNY canonical
units. The daily completeness gate accepts only an expected-universe snapshot rebuilt from
exact hash-pinned security-master and calendar manifests. It derives the legal universe at
the snapshot `decision_time`, including ST securities, and requires every bar or suspension
used as evidence to satisfy `available_at <= decision_time`. For one primary provider it
requires exactly one eligible bar per expected non-suspended symbol; only one same-date,
same-provider, eligible `FULL_DAY_SUSPENSION` record can explain an absent bar. Intraday
suspension and resumption events cannot explain a missing daily bar. Duplicates, conflicts,
mixed runs within either source batch, unexpected symbols and unexplained gaps are hard
failures. The current coverage policy proves SSE/SZSE while marking BSE as explicitly
unsupported/degraded; a closed supported exchange is not confused with an unsupported one.
The storage boundary does not trust a caller-supplied GREEN result. A full-universe daily-bar
`BatchManifest v2` pins the completeness-policy version and one exact suspension
`BatchManifest`. Publication, materialization, commit, registration and historical replay
reload the expected universe, replay both canonical tables from their exact Bronze bytes,
require `expected_rows == universe_count`, and reproduce the complete quality artifact. The
pinned suspension batch must have the same scope and universe, the same derived primary
provider, non-RED exact quality, and a creation time no later than the bar batch.

The existing v2 contract remains unchanged for non-reconciled batches. A reconciled daily-bar
batch instead uses `partitioned-batch-manifest.v3`, which extends the same primary normalizer
and, when applicable, daily-completeness bindings with one exact content-addressed
`market-reconciliation.v1` reference. Full-universe v3 batches still carry and replay the v2
daily-completeness evidence; reconciliation does not weaken or replace that gate.

The Tushare `daily`, `daily_basic`, `adj_factor` and `suspend_d` request adapters and
normalizers are fixture-tested offline with injected clients, pinned source versions and
columns, bounded response scope, explicit canonical-unit conversion and schema-drift failure.
Suspensions retain full-day, intraday-window and resumption semantics instead of collapsing to
one boolean. Explicit Arrow schemas pin canonical field types and unit metadata; immutable
partition-manifest contracts pin structured source-run lineage, quality-report references,
monthly partitions, removals, empty datasets and complete dataset roots. Canonical logical-row
hashes are independent of row order, Arrow chunking and Parquet layout; each batch manifest now
binds the exact accepted canonical-table content so a same-count, same-scope substitute cannot
be materialized. The local publisher stages and verifies exact Parquet and quality-report
bytes, expected-universe attestations and the complete parent commit graph before publishing a
new immutable root. SQLite registration then compare-and-swaps the exact parent watermark in
the same transaction that completes the provider run and registers the cumulative version. A
read-only replay verifies every retained commit, partition, Parquet file, quality artifact and
expected-universe artifact without network access. Bronze stores each canonical
`ProviderResult` payload and a manifest that binds its resolved request, source header/schema,
observation time, row count, byte size and hashes. Every batch owner independently reloads and
matches that exact artifact during publication, materialization, commit, registration and
complete historical replay. The accepted canonical table is separately bound by its logical
content hash. For the four supported Tushare projections, immutable v1 profiles now close the
derivation gap: the primary run is selected from the exact batch reference, request and scope
are matched exactly, every primary source row is normalized with deterministic PIT
attribution, and the full canonical output is compared by row count, logical hash and Arrow
equality. Unknown and cross-dataset profiles fail closed. Supporting-source selection,
substitution and fallback remain deliberately outside the successful primary-only v1
normalization profile.

The implemented daily-bar reconciliation profile is comparison-only and is currently limited
to single-session SSE/SZSE scopes exercised with offline fixtures. It independently normalizes
one exact Tushare primary Bronze result and one exact BaoStock secondary Bronze result. Tushare
is always the complete accepted projection; BaoStock cannot fill a missing primary row and is
never averaged, substituted or mixed into Silver. The frozen v1 policy compares
OHLC/pre-close at `0.01 CNY` absolute tolerance, volume at `100 shares`, and amount at
`1,000 CNY`. Complete agreement within tolerance is GREEN, missing secondary coverage is
AMBER, and a substantive value conflict is RED. Unexpected or duplicate rows, wrong-provider
records, scope violations and PIT violations are invalid evidence; they fail the replay rather
than becoming a normal comparison result.

The reconciliation artifact stores controlled counts, stable missing/conflict keys and hashes,
profile/policy/status and both source-content hashes; raw provider values remain only in their
exact Bronze artifacts. Publication, materialization, commit, schema-v6 registration and
historical replay reload both Bronze results, rerun both frozen normalizers and the core
comparison, bind the artifact reference and batch invocation context, and require the accepted
Arrow table to equal the Tushare primary byte-for-logical-byte. RED fails before a durable
reconciliation artifact or v3 batch is written. This is not an automatic fallback mechanism.

Deterministic domain failures have their own content-addressed
`market-normalization-failure.v1` contract and exact Bronze/normalizer/scope/universe replay;
that evidence is non-promotable and cannot be loaded as a partitioned manifest. Only narrowly
classified, non-sensitive diagnostics persist, while successful and unexpected/system-error
paths create no failure artifact. These offline contracts are not proof of live endpoint,
credential, points/entitlement, BSE-calendar or historical-coverage readiness. BSE daily-bar
reconciliation and live provider credentials/endpoints remain unimplemented.

### 7.4 Daily indicators

**Table:** `daily_indicator`

Key:

```text
(symbol, trade_date, provider)
```

This is the provider-normalized comparison key. A separately reconciled accepted projection
must resolve to one selected record per `(symbol, trade_date)` and retain its resolution
reason; downstream joins must not read the multi-provider comparison table as though it were
already reconciled.

Fields include, where licensed/available:

- turnover rate;
- volume ratio;
- total/circulating market capitalization;
- PE/PB/PS and dividend yield;
- total/circulating/free-float shares;
- provider and availability lineage.

Units are defined in the schema registry. Provider labels are never assumed equivalent without reconciliation.

### 7.5 Adjustment factors and corporate actions

**Tables:** `adjustment_factor`, `corporate_action_history`

Adjustment factors are stored independently. Derived adjusted price views specify:

- forward or backward adjustment convention;
- anchor date;
- factor source/version;
- dividend/split/rights treatment.

Backtests should use unadjusted executable prices while total-return features may use explicit adjusted-return views. Mixing adjusted entry prices with unadjusted cash flows is forbidden.

The currently implemented feature is the narrowly versioned
`factor_adjusted_daily_return.v1`, which uses same-day Tushare factors and adjacent actual
Tushare bars under the formula `(P_t F_t)/(P_{t-1} F_{t-1})-1`. It does not construct an
executable adjusted-price series and does not establish independent corporate-action
reconciliation; those controls remain required before corporate-action-sensitive backtest
cash flows can be accepted.

P3 adds `corporate_action_pit.v1`, a separate source-terms ledger limited to explicitly
classified ordinary A shares. One `(symbol, source_action_id)` keeps an atomic, ordered
revision history beginning at zero with an exact `supersedes_revision_id` chain and a stable
provider; separate action identities may have different providers. Every eligible revision is
a complete source snapshot, and an as-of query switches the whole snapshot only when both its
`announced_at` and `available_at` cutoffs have passed. Cash dividends, stock/bonus
distributions and capitalization issues may coexist inside one distribution snapshot; rights
issues, splits and consolidations remain explicit action kinds. All amounts and ratios are
finite explicit Decimal values. The schedule distinguishes entitlement record, ex-entitlement,
cash payment, share credit/listing, rights-subscription and split/consolidation effective dates.

Each action snapshot binds one closed official source authority (`SSE`, `SZSE`, `BSE` or
`CNINFO`) to a matching namespaced document identity and authoritative HTTPS host or
source-native reference. The evidence also binds its announcement timestamp/basis, lowercase
SHA-256, media type and positive byte size of authoritative document bytes actually retrieved
under a closed byte-hash basis. One document may support multiple actions only when all that
evidence is identical; reuse of an ID or reference with conflicting evidence fails closed, and
revisions within one action must cite distinct document IDs without authority drift. A URL,
title or metadata envelope is not accepted as document-byte provenance.

Proposed, approved, implementation-announced, completed and cancelled states are source
evidence, not inferred execution instructions. Terms corrections preserve lifecycle state,
status updates only move forward, and leaving cancellation requires a source-backed
reinstatement. Corrections never overwrite earlier revisions, and duplicate visible actions in
one symbol/term/economic-event slot fail instead of being mixed. The ledger never computes
adjustment factors, after-tax cash, entitlement quantities or portfolio mutations.
Differential distributions, excluded-share bases and special ex-right/ex-dividend formulae
therefore remain unusable for execution-sensitive backtests until a later source-specific
policy models them explicitly.

The exact Arrow spec, typed publish/load helpers and registered-domain path are implemented
offline. Silver is primary-key sorted and immutable/content-addressed; load requires an
externally pinned manifest hash, verifies Parquet/schema/content, reconstructs the strict
records and reruns full domain quality. Registry admission performs the same canonical replay
before advancing SQLite state. This is storage reproducibility, not live acquisition,
historical coverage, adjustment reconciliation or execution eligibility.

### 7.6 Suspension and price-limit rules

**Tables:** `suspension`, `market_rule_history`, `security_trading_event_history`

`market_rule_history` stores the ordinary daily price-limit rule for one explicit market
classification. Its key is:

```text
(exchange, board, risk_warning_status, effective_from)
```

Required fields are `upper_limit_ratio`, `lower_limit_ratio`, `tick_size`,
`minimum_limit_ticks`, `minimum_price`, `rounding_mode`, `effective_from`, `effective_to`,
`source_document_reference` and full PIT lineage. Ratios are finite Decimal fractions, not
percentage-point integers. Rule histories for the same `(exchange, board,
risk_warning_status)` must not overlap.

`security_trading_event_history` stores security-specific exceptions separately from the
baseline rule. Its key is:

```text
(symbol, event_type, event_date, effective_from)
```

Required fields are the explicit event type, event date, `price_limit_effect`, effective
interval, `source_document_reference` and full PIT lineage. An event declares its effect; the
resolver does not infer a no-limit period from an event label, listing age, security name or
`ST`/`*ST` text. Security-master `risk_warning_status` is likewise explicit reference data,
not name parsing.

Both histories use half-open `[effective_from, effective_to)` intervals and require
source-backed provenance plus conservative `available_at`. A decision-time resolution can
use only the security classification, rule and event evidence available by that decision
time. Exactly one baseline rule must match the security's exchange, board and risk-warning
status for the session; at most one explicit effective event may remove the price limit.

The implemented resolver is a pure function over those records and an explicit Decimal
reference price. It applies the stored upper/lower ratios, tick size, minimum band in ticks,
minimum price and rounding mode, returning both the matched baseline rule and any matched
event as audit evidence. The module deliberately contains no real-world exchange ratios,
effective dates or universal 10%/5% assumptions: policy changes are new source-backed rows,
not code edits.

Typed publish/load helpers validate these histories and store them as immutable,
content-addressed Silver Parquet versions with checksummed manifests; Decimal fields use a
fixed Decimal128 representation and are revalidated on replay. The contracts, resolver and
reference-storage path are implemented and fixture-tested. A verified official historical
rule/event corpus, its acquisition/normalization pipeline and live acceptance remain pending.
An accepted BSE trading calendar is also still required before claiming complete
three-exchange session coverage.

### 7.7 Industry taxonomy and membership history

P1 stores the effective-dated classification tree independently from security membership.

**Table:** `industry_taxonomy`

Key:

```text
(taxonomy, taxonomy_version, industry_code, effective_from)
```

Fields include taxonomy/version, level, code/name, parent code, half-open effective interval
and PIT lineage. A node's `pit.event_time` must resolve to `effective_from` in
`Asia/Shanghai`, and `source_updated_at`, when present, cannot be later than `available_at`.
Parent coverage and interval non-overlap are validated. A taxonomy node says what an industry
classification is; it does not say which securities belong to it.

P3 stores effective-dated security membership in the separate table below.

**Table:** `industry_membership_history`

Key:

```text
(symbol, taxonomy, taxonomy_version, level, effective_from)
```

Fields:

- exact taxonomy, taxonomy version, level and industry code/name;
- half-open `[effective_from, effective_to)` interval;
- timezone-aware `published_at` and a nonblank `source_document_reference`;
- literal evidence kind `historical_effective_interval`, never a current-snapshot claim;
- PIT lineage including mandatory `available_at`, `source_record_id` and `revision_id`.

`pit.event_time` must resolve to `effective_from` in `Asia/Shanghai`; `published_at` cannot be
later than `available_at`, and `source_updated_at`, when present, cannot be later than
`available_at`. `taxonomy_version` and `level` are part of the natural key so classification
versions and levels cannot collide. The full-history validator enforces one provider per
`(taxonomy, taxonomy_version)`. Duplicate natural keys, overlapping membership intervals,
multiple providers or multiple revisions of one key are RED. The v1 contract deliberately
does not choose a winning revision.

The implemented pure `industry_membership_at` resolver:

- converts the aware decision timestamp to an `Asia/Shanghai` decision date;
- requires one exact taxonomy, taxonomy version and positive level;
- selects the membership interval effective on that date and then requires the selected row
  to be available by the decision timestamp;
- joins one exact taxonomy node with the same taxonomy/version/level/code, effective on the
  same date, available by the same timestamp, and with an exactly matching industry name;
- optionally requires one effective membership for every canonical symbol in
  `expected_symbols`.

There is no backfill, older-interval fallback, label/code inference or provider fusion. In
particular, when a newly effective membership is not yet available, resolution fails instead
of returning the previously effective label. A current identity or taxonomy snapshot cannot
stand in for source-backed membership history.

The Silver contract stores the following exact Arrow fields and order:

```text
schema_version: string non-null
symbol: string non-null
taxonomy: string non-null
taxonomy_version: string non-null
level: int64 non-null
industry_code: string non-null
industry_name: string non-null
effective_from: date32 non-null
effective_to: date32 nullable
published_at: timestamp[us, UTC] non-null
source_document_reference: string non-null
evidence_kind: string non-null
pit: canonical PIT struct non-null
```

Schema metadata pins `canonical_schema=industry_membership_history.v1`,
`effective_interval=[effective_from,effective_to)` and
`current_snapshot_backfill=forbidden`; the dataset spec also pins
`industry_membership_history.normalizer.v1`. Typed publish validates the complete history and
rejects RED before writing. The common publisher recognizes only the official membership spec,
recomputes domain quality and binds row providers and ingestion run IDs to manifest lineage
before any layout or artifact write. Typed load and registry replay the official spec and
domain semantics before advancing the SQLite run or watermark. Accepted publication stages a
deterministic Parquet file, verifies it and publishes an immutable content-addressed version
with a checksummed manifest; typed load reconstructs every `IndustryMembershipRecord` and
reruns the full history validator.

This slice does not include a live/licensed provider adapter or validated historical
coverage. It has no provider fusion/fallback and no multi-revision correction/tombstone
selection for membership. Membership and taxonomy remain independently replayable Silver
artifacts; `decision-input-snapshot.v1` now binds their exact versions to the same taxonomy
scope, expected universe, security master and decision cutoff. That closure is reproducibility
evidence, not a claim of live acquisition or historical population coverage.

### 7.8 Fundamental PIT facts

`fundamental_fact_pit.v1` is a long-fact contract for provider-issued financial-statement
snapshots. It admits only `balance_sheet`, `income_statement` and `cash_flow_statement` in v1.
Provider `financial_indicator` rows are not a fourth statement type. The current external
dictionary maps raw statement fields only and does not define derived-indicator semantics.

**Table:** `fundamental_fact_pit`

**Statement identity:**

```text
(symbol, statement_type, consolidation_scope, filing_type,
 period_basis, period_start, period_end)
```

`consolidation_scope` is `consolidated` or `parent_company`; `filing_type` is `q1`, `h1`,
`q3` or `fy`; and `period_basis` is `instant` or `year_to_date`. A balance sheet is an
instant statement and therefore requires `period_start == period_end`. Income and cash-flow
statements use calendar-year-to-date periods beginning January 1. V1 maps `q1`, `h1`, `q3`
and `fy` strictly to March 31, June 30, September 30 and December 31. These fields are identity,
not optional descriptive metadata: facts with different scope, filing or period semantics
must never be combined.

**Fact key:**

```text
FundamentalStatementIdentity + (metric, revision_id)
```

The canonical field order is:

```text
schema_version, symbol, statement_type, consolidation_scope, filing_type,
period_basis, period_start, period_end, metric, value, unit, currency,
source_company_type, revision_id, revision_sequence, revision_status, published_at,
publication_time_basis, source_document_reference, evidence_kind, pit
```

The implemented Arrow schema fixes those columns and their nullability exactly: period bounds
are `date32`, publication is `timestamp[us, UTC]`, revision sequence is `int32`, `value` is
`decimal128(38,12)`, `source_company_type` is a required string, and `pit` is the canonical
non-null PIT struct. Its metadata pins `source_company_type` as a provider-normalized opaque
code, atomic full-statement revision semantics, the dual publication/availability cutoff, the
requirement that metric completeness be evaluated under an exact versioned dictionary
profile, and the reject-only Decimal policy. The primary key is the complete statement identity
plus `(metric, revision_id)`; `period_end` supplies manifest date bounds.

`revision_id` is an opaque source-backed identifier at the fact top level and must exactly
equal `pit.revision_id`; it is never derived from content or provider row order.
`revision_sequence` is a nonnegative evidence-backed int32. Within one statement identity,
sequence zero is `original`, positive sequences are `restated`, and the observed history must
start at zero and remain contiguous without gaps. `published_at` and PIT `available_at` are
nondecreasing across that sequence.

Every revision uses `evidence_kind=full_statement_snapshot`. This literal records the
provider/source assertion that the supplied rows belong to one atomic statement snapshot. It
does not prove that the source supplied every possible statement line item. An exact dictionary
profile can prove only its declared required metric set. All metrics in the same revision
bundle share `source_company_type`, revision ID/sequence/status, provider, publication
timestamp/basis, availability timestamp, source-document reference and evidence kind.
`source_company_type` is not canonical statement identity, but bundle validation requires one
consistent value and profile completeness compares every bundle with `profile.comp_type`.
Metric-level `source_record_id` values may differ, but are mandatory and nonblank, as are PIT
`available_at`, PIT `revision_id` and `source_document_reference`. Each provided metric occurs
at most once in a bundle, and one validated dataset is owned by exactly one provider;
validation does not fuse, substitute or fall back between providers.

`published_at` is timezone-aware UTC. `publication_time_basis` is either
`source_timestamp` or `source_date_end_of_day`. An exact source timestamp is preserved. When
the source supplies only a date, normalization maps `published_at` to
`23:59:59.999999` on that date in `Asia/Shanghai` and requires `available_at` to be no earlier
than `00:00` on the following Shanghai date. A date-only filing is never assigned an earlier
intraday time to increase coverage. PIT `event_time` resolves to `period_end` in Shanghai and
must not follow `published_at`; publication must not follow observation or availability, and
`source_updated_at`, when present, must not follow availability.

**Tushare v1 acquisition and dictionary profile.** The fixture-tested injected-client adapter
supports only the ordinary Tushare `balancesheet`, `income` and `cashflow` endpoints. Each
request owns one explicit symbol, bounded announcement-date inputs and one exact statement,
`report_type`, `comp_type`, metric-dictionary version and metric-dictionary fingerprint. The
source projection contains
`ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,end_type,update_flag` plus only the
metric fields selected by that dictionary. The adapter accepts `report_type=1` as consolidated
and `report_type=6` as parent-company scope; other report types fail closed. Provider
`comp_type=1..4` is company type, not consolidation scope. These rules follow
[`TUSHARE_FUNDAMENTAL_SOURCE_CONTRACT.md`](../research/TUSHARE_FUNDAMENTAL_SOURCE_CONTRACT.md).
Provider `end_type` remains an opaque, nonblank provider-native identity field. Neither the
adapter nor normalizer interprets it as filing type or quarter; canonical filing semantics
derive only from the `end_date` period boundary.

The baseline dictionary is the canonical external resource
`configs/fundamental_metric_dictionary.tushare_core.v1.json`, with version
`tushare-core.v1`, semantic fingerprint
`255bab98152f107216114f915425b4c779c42b37844d68eb48cd90251b114656`, and exact resource
SHA-256 `b3946c23ac4a731b0bbc85c5e25cfd6e81ecd7af2f21be3637f365dc2446da76`.
It binds a projection for each raw statement and company type, source schema identity,
source-to-canonical mapping, explicit Decimal scale, unit/currency and profile-required metric
sets. Loading the repository resource requires an absolute path and its exact SHA. Durable
replay publishes the canonical bytes under
`_metadata/fundamental-metric-dictionaries/provider=.../dictionary_version=.../dictionary_sha256=.../dictionary.json`
and reloads them only through the exact content-addressed reference. Dictionary identity is
configuration evidence; it says nothing about live access or population coverage.

**Original-only normalization and exact replay.** The first normalizer accepts only one
unambiguous `update_flag=0` provider row per canonical statement identity and maps it to
`revision_sequence=0`/`original`. It rejects `update_flag=1`, duplicate or ambiguous identities
and unsupported report types. Tushare's binary correction flag does not prove a predecessor,
stable revision number or intraday correction order, so response order, content hash and
`report_type` are never used to manufacture a revision chain. Null projected metrics are
omitted rather than zero-filled; the selected company-type profile must still contain every
required metric before promotion. The request-bound `comp_type` is persisted on every fact as
`source_company_type`, and each revision bundle must match the selected profile's
`profile.comp_type`. For date-only publication evidence, normalization uses the later of
`ann_date` and `f_ann_date`, maps it to Shanghai end-of-day, and does not make the facts
available before the next Shanghai midnight.

`fundamental-bronze-silver-replay.v1` binds one exact Bronze manifest and request/schema,
the exact content-addressed dictionary artifact and bytes, normalizer/profile/company type,
exact Silver manifest/schema/content and raw/fact row counts. Publishing performs
Bronze → dictionary profile → normalized facts → Silver and persists the attestation only
after immediate replay succeeds. Loading hash-verifies every reference, reruns normalization
and profile completeness, reloads Silver, and requires structural equality with the
reconstructed facts.

**Caller-supplied completeness boundary.**
`assess_fundamental_supplied_scope_completeness` evaluates only caller-supplied in-memory facts
and `expected_identities` under one exact dictionary profile. The returned
`FundamentalSuppliedScopeCompletenessReport` is `complete_supplied_scope` or
`incomplete_supplied_scope`, and fixes all evidence boundaries explicitly:

- `denominator_kind=caller_supplied_identities`;
- `history_coverage_claim=false`;
- `source_horizon_verified=false`;
- `fact_artifact_attested=false`.

It also binds canonical `records_fingerprint` and `expected_scope_fingerprint` values. Those
fingerprints make the supplied inputs deterministic; they do not prove where the rows came
from, which acquisition horizon was attempted, whether an artifact was replayed or whether the
provider's market/history population was covered. Real historical collection coverage needs a
future source-horizon and artifact-attested acceptance path.

The value/unit contract is closed in v1:

- `value` must be an explicit finite `Decimal`; binary floats are rejected;
- `metric` is a nonblank canonical lower-snake-case identifier; within one statement type,
  the same metric cannot change unit, currency or period basis across identities/revisions;
- `unit` is one of `currency`, `shares`, `currency_per_share`, `decimal_fraction` or
  `multiple`;
- `currency` and `currency_per_share` require `currency=CNY`, expressed in RMB base units;
- `shares` requires an integral value and null currency;
- `decimal_fraction` and `multiple` require null currency; percentages are stored as fractions,
  not percentage points;
- no layer may silently round, truncate, scale or zero-fill a fact.

The Silver representation is `decimal128(38,12)`. Its publisher rejects the entire batch if a
value's original `Decimal` representation has more than 12 fractional digits or more than 26
integer digits; it never quantizes a value to make it fit. Input scale is checked before Arrow
conversion, including trailing fractional zeros, so a numerically equivalent value with scale
13 is still rejected rather than silently normalized.

Typed publication first validates the complete fundamental history, then passes the strict
model rows through the official `FUNDAMENTAL_FACT_PIT_SPEC`. The common publisher rejects
shadow specs, rebuilds canonical records from the exact Arrow values, recomputes the complete
domain quality report, and requires exact agreement with the supplied quality plus the
declared provider and ingestion-run context before it creates a layout or writes an artifact.
Accepted rows are stably primary-key sorted and published as immutable, content-addressed
Silver Parquet. The logical content-derived `dataset_version`, Parquet SHA-256, checksummed
manifest and canonical schema fingerprint bind content, schema, quality summary, request/source
lineage, providers and run IDs; identical content reuses the already verified version.

This reuse is storage-publication idempotency only. Registered-domain operational state cannot
be advanced by a new run borrowing the older artifact unless a separate reuse-attestation
contract is implemented.

Typed load requires the artifact's externally pinned exact manifest SHA-256. It verifies all
file bytes, exact Arrow schema/metadata, primary-key order and uniqueness, date
bounds and content-derived dataset version, then reconstructs strict
`FundamentalFactRecord` models. The full history validator, manifest quality summary and exact
provider/run lineage are replayed before records are returned. Dataset registry admission
performs that same official-spec load/replay before opening the state-changing SQLite
transaction. Every admission also requires the primary run to be declared in the manifest and
referenced by row PIT with the same provider/request/schema/code/config lineage. Its start must
not follow row ingestion; row ingestion cannot follow artifact creation; and artifact creation
cannot follow the registration end. Supporting-row lineage additionally requires
`started_at <= ingested_at <= ended_at <= manifest.created_at`. Consequently, a semantically
invalid, temporally impossible, unrelated or merely internally rehashed artifact cannot
advance run status, dataset versions or watermarks.

The pure resolver is:

```python
fundamental_statement_at(
    records,
    decision_time,
    *,
    identity: FundamentalStatementIdentity,
    expected_metrics=None,
) -> tuple[FundamentalFactRecord, ...]
```

It validates the entire supplied history before filtering. A revision is eligible only when
both `published_at <= decision_time` and `available_at <= decision_time`; provider observation
and ingestion clocks remain lineage and are not substituted for economic availability. The
resolver returns every provided fact in the source-asserted bundle at the highest eligible
revision sequence, in stable metric order. If a newer revision is not yet available, the prior
source-asserted bundle remains visible; at the eligibility boundary, the whole supplied bundle
switches atomically. The resolver never takes one metric from an old revision and another from
a new revision. Omitting `expected_metrics` is permitted for raw inspection, but makes no
claim that the selected bundle covers the metric universe. When `expected_metrics` is
supplied, every requested metric must exist in the selected bundle or resolution fails;
additional provider facts are allowed. Feature, ratio or growth callers can instead use the
profile-aware resolver, which checks all applicable bundles against the selected dictionary
profile and resolves with that profile's required metric set. Missing identity history, no
eligible revision, ambiguous facts or invalid history also fail closed.

This stage implements the canonical contract, history validation, pure resolvers, immutable
Silver publish/load with registered-domain replay, an external canonical metric dictionary,
the injected Tushare three-statement adapter, original-only normalization, caller-supplied-scope
completeness and an exact Bronze/dictionary/Silver replay attestation. It does not implement provider
fusion/fallback, live credential/points/entitlement acceptance, validated real historical
coverage, a corrected-statement revision chain or large-scale partitioning. Features such as
earnings growth, ROE or margin remain downstream consumers and must resolve one
decision-eligible source-asserted revision and pass an explicit or dictionary-profile required
set before calculation. Neither storage, `full_statement_snapshot`, nor supplied-scope
dictionary completeness certifies the complete economic metric universe, acquisition horizon
or full market.

### 7.9 Announcement and news events

**Tables:** `announcement_metadata_history`, later `event_extraction`

Metadata fields:

- source document ID, URL/reference and hash;
- title, publisher/source, symbol/entity map;
- published time, observed time and language;
- document type and attachment reference;
- license/retention policy.

LLM output is a versioned derived record containing prompt/model version, structured event type, sentiment/catalyst/risk tags, quoted evidence spans where legally allowed and confidence. It never overwrites source metadata.

The P3 announcement boundary is an immutable document-metadata corpus, not a mutable
"latest announcement" table. A correction, supplement or replacement is a new document with
an explicit relationship to an already retained document. Source-status evidence may record
that a source stopped serving a document, but it is never a tombstone and cannot erase the
historical fact that the earlier document was available. As-of resolution validates the full
corpus first, then returns only documents, relationships and status observations whose own
publication and availability cutoffs have passed. Date-only source observations carry an
explicit conservative time basis and cannot become eligible during the source date. Canonical
metadata stores hashes only for bytes actually obtained under the applicable source terms; a
URL/title envelope is not represented as a document-content hash. Announcement bodies,
summaries, sentiment, extracted events and LLM outputs are outside this source table.

`announcement_document_metadata.v1` uses a globally authority-namespaced `document_id` as its
primary key. Corrections, supplements, replacements and action-cancellation notices form
explicit, acyclic, PIT-ordered relationships to already retained documents. Source-status
unavailable/restored observations are immutable nested evidence and are filtered by their own
cutoffs during resolution; they never delete the document. Typed publication and load use the
exact Arrow schema and immutable content-addressed manifest. Load and registered-domain
admission reconstruct every nested record, rerun corpus/relationship quality and require an
external exact manifest SHA-256 before state can advance.

The admission and deferred execution boundary for both event datasets is specified in
[`A_SHARE_EVENT_SOURCE_CONTRACT.md`](../research/A_SHARE_EVENT_SOURCE_CONTRACT.md). Neither
contract includes a live adapter, credential/entitlement validation, population/page coverage,
source-body retention, event/LLM extraction, cash/holding mutation or an adjustment-factor
reconciliation claim.

### 7.10 Global market and macro

**Tables:** `global_market_daily`, `macro_observation_pit`

Macro data must distinguish observation period from release/revision time. Revised macro series require vintage or availability-aware treatment; otherwise they are used only as contemporaneous context, not historical predictive features.

## 8. Data Source Matrix

| Dataset | Preferred source | Fallback/cross-check | Frequency | Main risk | MVP policy |
|---|---|---|---|---|---|
| Security list/basic | Tushare | AKShare / exchange lists | daily + history rebuild | status/history gaps | primary canonical after reconciliation |
| Trading calendar | Tushare (implemented: SSE/SZSE) | BaoStock (implemented: SSE) / exchange | annual + daily check | BSE source unresolved; holiday/special-session drift | supported scopes reconcile; BSE fails closed |
| Daily OHLCV | Tushare unadjusted (sole accepted primary) | BaoStock unadjusted history (implemented offline SSE/SZSE cross-check); AKShare/Tencent candidates | after close | endpoint/schema/partial batch | comparison-only v1; no averaging, substitution or automatic fallback |
| Daily valuation/turnover | Tushare `daily_basic` | AKShare spot/history where comparable | after close | field/unit differences | Tushare primary; fallback marked |
| Adjustment factor | Tushare `adj_factor` | independent return continuity checks | daily | convention errors | explicit factor table |
| Suspension/status/name | Tushare + exchange | AKShare | daily | historical incompleteness | effective-dated records |
| Price-limit rules/events | SSE/SZSE/BSE official rules and notices | documented provider observations | rule/event-driven | amendments, effective-session mapping and incomplete history | explicit source-backed history; official corpus ingestion/acceptance pending |
| Industry membership | licensed/official taxonomy source (not yet adapted/accepted) | Tushare/other documented source (not a fallback in v1) | periodic | current-only membership and unproven history | implemented historical-evidence contract/resolver/Silver replay; no live coverage claim, fusion or fallback |
| Financial statements | Tushare ordinary statement endpoints (implemented offline for one-symbol bounded requests) | none; fusion/fallback requires a future profile | announcement-driven | revision evidence, PIT, entitlement and population coverage | external hash-pinned dictionary, original-only Tushare adapter/normalizer, supplied-scope completeness and exact Bronze/dictionary/Silver replay implemented; live access, corrected rows and real collection coverage unaccepted |
| Corporate actions | SSE/SZSE/BSE/CNINFO official evidence; no adapter accepted | documented provider candidate only | event-driven | revisions, differential terms, execution/accounting leakage | offline atomic snapshot contract/resolver/Silver replay only; no acquisition, coverage, adjustment or execution claim |
| Announcements | SSE/SZSE/BSE/CNINFO; no adapter accepted | licensed aggregator candidate | event-driven | identity/relationship completeness, access rights, document parsing | offline immutable metadata/hash contract/resolver/Silver replay only; no body retention, coverage or extraction claim |
| News/policy | selected licensed/public sources | optional provider | premarket | licensing/timestamp/noise | context only until validated |
| iFinD | optional paid source | never required for MVP | provider-specific | entitlement/schema/license | disabled by default |
| Overseas market | public/global adapter | secondary public source | premarket | outages/ticker changes | optional; stale flag |
| Macro/rates | official series such as FRED/central banks | secondary official source | release-driven | revisions/vintages | preserve release time |

### Source principles

- Tushare is the preferred structured A-share EOD/reference source when the account has sufficient access and fields.
- AKShare is valuable for breadth and rapid prototyping, but any cross-check or fallback is
  dataset-specific and must sit behind an accepted versioned policy, adapter and fixtures.
- BaoStock is a useful free historical/calendaring cross-check. For `daily_bar` v1 it is never
  canonical or a fallback: Tushare remains the only accepted source.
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

The implemented boundary includes injected-client adapters and fixture-tested normalizers for
narrow accepted projections: Tushare SSE/SZSE calendars, unadjusted daily bars, daily
indicators, adjustment factors, suspension/resumption events, and ordinary `balancesheet`,
`income` and `cashflow` requests under the exact external metric dictionary; AKShare current
identity; and BaoStock SSE calendars, current identity and unadjusted SSE/SZSE daily bars used
only by the comparison-only reconciliation profile. Exact source versions and columns are
fingerprinted and schema drift fails closed. BSE market symbols are accepted by the Tushare
market projections, but neither an accepted BSE trading-calendar source nor BSE daily-bar
reconciliation has been implemented.

Current-list identity projections are observations of the present provider response, not PIT
history, and are explicitly ineligible for historical membership. Offline tests do not claim
that real endpoints, credentials, Tushare points/entitlements or historical provider coverage
have been validated. Live validation remains a separate opt-in operational concern behind
this contract.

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
  on an allowlisted deterministic domain failure, publish only separate failure evidence
VALIDATE
  schema, keys, ranges, coverage, PIT and reconciliation
PROMOTE
  atomic no-clobber Silver partition-version publication + new dataset version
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
- atomically publish a new immutable partition-version directory without replacing an existing
  target;
- only then advance SQLite watermark;
- interrupted staging directories are recoverable and never queried as canonical.

The deterministic normalization-failure branch has a narrower publication boundary. It first
publishes and exactly replays only `market-normalization-failure.v1`; the registry then verifies
the caller object, canonical reference/path, Bronze and any pinned universe before opening its
SQLite write transaction. Within one immediate transaction it changes the primary provider run
from `RUNNING` to `FAILED` and inserts the exact reference into `normalization_failures`.
Supporting runs must already be exact `SUCCESS` records. An exact retry is a no-op after full
comparison, and the branch never inserts `dataset_versions` or advances `watermarks`.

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

The implemented v1 contract is `daily_bar` comparison evidence, not source fusion. Tushare is
the sole accepted primary and BaoStock is a cross-check only. Never average, backfill,
substitute or interleave their rows, and never treat BaoStock availability as permission to
repair an absent Tushare row.

The frozen absolute tolerances are:

- OHLC and pre-close: `0.01 CNY`;
- volume: `100 shares`;
- amount: `1,000 CNY`.

GREEN requires complete secondary coverage with every compared field inside tolerance. Missing
secondary coverage is AMBER. A substantive field conflict is RED, and RED is rejected before
reconciliation-artifact, v3 batch, canonical dataset or registry publication. Unexpected or
duplicate rows, invalid providers, scope violations and PIT-invalid evidence fail closed as
integrity errors instead of being converted into a reconciliation status.

The canonical reconciliation report deliberately omits raw provider-native values and raw
differences. It retains deterministic row counts, missing keys, stable conflict-field summaries
and hashes, both source-content hashes, profile/policy and status. Exact source values remain in
their independently hash-pinned Bronze artifacts. `partitioned-batch-manifest.v3` binds this
content-addressed report to the same Tushare-only accepted hash; v2 batches and readers retain
their existing behavior.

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

normalization_failures(
  run_id PK/FK, manifest_path, manifest_hash,
  normalizer_version, failure_kind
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

daily_runs(
  run_id PK, idempotency_key UNIQUE, portfolio_id, decision_time,
  operations_version, code_commit, config_hash, mode, status,
  operational_health, started_at, ended_at, attempt_count, warning_count,
  failure_category, output_manifest_path, output_manifest_hash
)

daily_job_attempts(
  run_id FK, job_name, attempt_no, status, started_at, ended_at,
  warning_count, failure_category, output_manifest_path, output_manifest_hash,
  PK(run_id, job_name, attempt_no)
)

daily_decision_registry(
  snapshot_id PK, run_id UNIQUE/FK, decision_time, portfolio_id,
  input_snapshot_id FK, decision_id, manifest_path, manifest_hash,
  code_commit, config_hash, portfolio_policy_version, action_policy_version,
  operational_health, decision_readiness, registered_at, previous_snapshot_id FK
)

paper_decision_reviews(
  review_id PK, snapshot_id FK, status, reviewed_at, registered_at,
  manifest_path, manifest_hash, warning_count, failure_category
)
```

Portfolio history is effective-dated. Editing today’s position must not alter a historical replay.

SQLite is the transactional control plane, not the analytical reference store. It registers
provider runs, immutable dataset-version manifests and watermarks atomically. State schema v6
adds a dedicated `normalization_failures` table that binds at most one provider run to one
unique artifact reference; the artifact itself remains the content-addressed Silver JSON
evidence. Its registry API atomically pairs the primary `RUNNING → FAILED` transition with that
insert, fixes the terminal category to `normalization_failed`, records
`received=observed, accepted=0, rejected=observed, warning_count=0`, clears the schema
fingerprint, and leaves dataset versions and watermarks untouched. Canonical security,
calendar and taxonomy rows remain in manifest-pinned Silver Parquet; SQLite does not duplicate
them.

State schema v7 adds the four P9 tables above as a separate control plane. A terminal
`daily_runs` row must bind an immutable output manifest; `SUCCESS` pairs only with GREEN,
`DEGRADED` pairs only with AMBER/ORANGE, and `FAILED` pairs only with RED. Stage attempts retain
their own status, warning count and failure category. The report/manifest retain all eight
ordered stage summaries, but `daily_job_attempts` stores only actual non-zero attempts; it does
not manufacture rows for disabled, deferred or blocked stages. Only the `publish-report`
attempt references the final daily manifest because that manifest is not an output of earlier
stages. Only a completed non-RED bundle enters
`daily_decision_registry`; a RED bundle remains journaled in `daily_runs` without a partial
decision row. `paper_decision_reviews` is a separate outcome-review registry reserved for
independently supported evidence. A review must reference rather than alter the original
immutable decision bundle. `decision_id` has a non-unique lookup index because distinct P9
runs can legitimately reuse the same deterministic P8 result while changing only operational
mode or health. Reviews are append-only by `review_id`, so a failed review attempt never
overwrites a later retry for the same decision snapshot. The table's existence does not assert
that a review was performed or that P6 execution evidence exists.

## 13. Snapshot Manifests

### 13.1 P3 decision-input manifest

The implemented `decision-input-snapshot.v1` `manifest.json` includes:

- content-addressed snapshot ID, UTC decision time, creation time and optional immutable
  supersession relation;
- code version plus config version and exact config SHA-256;
- the exact content-addressed expected-universe artifact and its two source-manifest
  path/hash/version bindings;
- all eleven required dataset artifact kinds, canonical paths, external manifest hashes,
  logical dataset/schema/reader versions, creation clocks and effective quality;
- each dataset's explicit canonical projection scope and scope hash, closed resolver version,
  selected-row count and selected-row content hash;
- GREEN replay-integrity status separately from derived readiness status, exact warning codes
  and the fixed `history_coverage_attested=false` boundary;
- six required enabled input modules and the explicit degraded/disabled state and reason for
  the optional market-rule and security-trading-event modules.

This input manifest deliberately excludes feature/model results, policy versions/actions,
portfolio state and report files. Those belong to later Gold/decision-output manifests and may
reference this snapshot ID without changing it. Replay resolves only the pinned local inputs,
reconstructs the expected universe, reopens the four verified market heads, reruns all P1/P3
domain readers and PIT resolvers, and compares exact scopes, rows, counts, hashes, clocks and
effective quality. It never fetches current provider data. Publication, load and registry
admission share this replay boundary; registry mutation happens only after it succeeds.

### 13.2 P9 daily-decision manifest

`daily-decision-manifest.v1` consumes, but never edits, one already-published
`decision-input-snapshot.v1` with the exact eleven-source P3 closure. The P9 request also binds
the complete portfolio ledger snapshot, classifications, policy overlays, prior actions, focus
symbols, requested core-input state, optional-model status, decision clock and code version. P9 does
not fetch providers or replace the pinned P3 reference with a current head. The request records
the desired `CURRENT`/`STALE_ACCEPTED` policy state, but no caller-supplied age is trusted: the
runner derives the minimum common market as-of date from daily bars, daily indicators and
adjustment factors, then counts completed sessions in the hash-pinned official calendar.

For a completed run the immutable child closure is canonical `request.json`, `decision.json`,
`report.json` and reproducible `report.md`. For an explicit RED failure, `decision.json` is
absent and the report contains no lineage, portfolio summary or actions. Each child path,
SHA-256 and byte size is bound by the content-addressed manifest, which is published last as
the commit point. Immutable JSON/Markdown convenience copies are also written below
`reports/YYYY/MM/DD/`; they do not replace the manifest-rooted truth.

Hash-first load verifies the external manifest reference, canonical JSON bytes, every child
hash/size, report/manifest links and the deterministic Markdown rendering before interpreting
stored content. `replay-run` additionally requires the current complete config hash, rebuilds
the factory P3 → P4 → P5 → risk → P8 rules-only chain without network access, and compares the
exact P8/report bytes and every recorded identity. Stored public JSON is not granted an
in-process factory seal; only successful reconstruction establishes that provenance. RED
bundles receive the same treatment: replay must re-trigger the same failed stage and failure
category and reproduce the report bytes, rather than treating a self-consistent failure JSON
closure as proof of the failure. SQLite admission accepts only the sealed result of that replay
for both completed and RED runs, and derives the operations-policy version from the validated
settings used by replay rather than from a free registry argument.

Operational health is separate from decision readiness. Pinned-only P9 v1 can complete as
AMBER when derived core age is canonical or ORANGE when a within-fallback age is explicitly
accepted; GREEN is reserved and unreachable because P7 is not executed. Every completed bundle
remains `RESEARCH_ONLY_DEGRADED`, `actionable=false` and `execution_authorized=false`. RED means
`UNAVAILABLE` and contains no decision. P7 is optional status context only and never enters P8;
its stage is `DISABLED/0` on a completed path or `BLOCKED/0` after an earlier terminal failure.
The report and manifest retain `UNASSESSED_P6_CLOCK_MISMATCH`, because an 08:30 P8 decision
cannot be evaluated as though P6's close-signal/next-open evidence already existed.

### 13.3 P10 event-evidence sidecar

The offline `event-evidence.v1` policy adds a separate content-addressed closure:

| Location below the data root | Exact retained content |
| --- | --- |
| `bronze/event_evidence/source-body/<sha256>.bin` | Original document bytes, not normalized text |
| `bronze/event_evidence/source/<sha256>.json` | Full pinned P3 metadata, body reference, retention basis/reference/time |
| `bronze/event_evidence/response/<sha256>.json` | Exact external extraction response bytes |
| `bronze/event_evidence/extraction/<sha256>.json` | Source/response references, declared model, prompt/version/hash, generation/recording clocks |
| `bronze/event_evidence/text-document/<sha256>.json` | Original source/hash, pinned PDF parser, page text, joined-text hash and parsing clock |
| `bronze/event_evidence/text-extraction/<sha256>.json` | Exact derived document/response, prompt/model and generation/recording clocks |
| `bronze/event_evidence/model-request/<sha256>.json` | Exact model request without authorization header |
| `bronze/event_evidence/model-response/<sha256>.json` | Successful transport's exact response envelope |
| `bronze/event_evidence/invocation/<sha256>.json` | Local request/response/extraction closure, requested/returned model, response ID and transport clocks |
| `gold/event_evidence/request/<sha256>.json` | Decision clock, exact P3 and optional P9 references, explicit selected sources/extractions, policy/code version |
| `gold/event_evidence/report/<sha256>.json` | Per-document evidence status, relationships, source hash/time and validated quotes |
| `gold/event_evidence/features/<sha256>.parquet` | Typed per-document/symbol/claim research rows |
| `reports/event_evidence/cards/<sha256>.md` | Escaped human-readable source/quote cards |
| `gold/event_evidence/bundle/<sha256>.json` | Request/report/features/cards references; published last |

These artifacts are local, gitignored and do not change P3 Silver schemas or SQLite truth.
The existing JSON-only `ManifestRef` remains unchanged; `EvidenceFileRef` carries original
binary, Parquet and Markdown references. Both are constrained again to exact canonical
content-addressed locations before reading; symlinks, mismatched hashes and conflicting existing
bytes fail closed. Referenced source/response artifacts must remain retained for replay.

The P3 snapshot is storage-replayed before its announcement projection is used. Supplied sources
must match that exact metadata, not a current catalog head. Optional P9 linkage performs full P9
replay and requires its same exact P3 reference and decision cutoff. There are no `latest` lookup,
network fallback, mutable event registry, P8 input edge or updates to the P9 run journal.

Source/response inputs are size-limited by the versioned policy. Original UTF-8 `text/plain`
retains its existing v1 trace. PDF uses separate `event-text.v1` and `event-text-extraction.v1`
contracts with `pypdf-6.19.0-plain.v1`, original/derived hashes and page mapping; each quote must
stay inside one page of the exact joined text. Load re-extracts the original PDF. Parsing must
follow retention and precede generation. The isolated parser delivers the complete source through
one bounded stdin exchange while a separate Darwin RSS watchdog enforces the existing memory
limit. Its 15-second wall clock, 10-second CPU, 768-MiB memory, 16-MiB input, 100-page and
250,000-character text limits remain unchanged; timeout or watchdog failure kills and reaps the
worker. HTML/OCR remain unsupported. Explicit DeepSeek calls
retain local transport receipts, which are not cryptographic provider attestations; replay
reconstructs the request and validates response/trace/clock bindings without network access.
All source knowledge, local retention, generation and recording clocks must be <= the cutoff.
The maximum publication age is 168 hours by default, not a claim about event economic duration.
An empty extraction means `NO_CLAIMS`, not no economic event; per-symbol rows without a quote
also have null claim fields. Missing/future/unsupported/stale documents retain explicit statuses.
Correction relationships are preserved, not interpreted as new weights or an adjudicated lifecycle.

Replay revalidates original bytes and exact quote spans, then reconstructs the canonical report,
Markdown bytes and Arrow feature table including its schema metadata. Even hash-consistent forged
derived artifacts fail reconstruction. All outputs have `policy_use_authorized=false`, and all
model labels/confidence remain unverified. This proves byte/contract consistency within the pinned
scope, not model honesty, semantic accuracy, source entitlements or market-wide completeness.

### 13.4 Read-only snapshot interface

The local FastAPI interface opens PostgreSQL state in a read-only session (or an explicitly
retained offline legacy file in SQLite read-only mode) and selects bounded terminal run
identities. It loads the exact immutable daily bundle through the existing hash/identity
validator. API GETs do not migrate state, call providers/models, run factories or publish new
artifacts. PostgreSQL initialization and legacy migration are separate explicit operations.
The API labels integrity `PERSISTED_BYTES_VALIDATED_NOT_FACTORY_REPLAYED`; full semantic
reconstruction belongs to offline `replay-run`. History and JSON downloads expose only typed
persisted reports, not filesystem browsing or raw source bodies. The five-view static UI is
same-origin and research-only. Loopback binding is not multi-user authentication.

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
- bronze: retain every artifact referenced by a retained commit history, subject to provider
  license; prune only unreferenced/expired payloads under an explicit reachability policy,
  because deleting a referenced artifact intentionally breaks strict replay;
- cross-dataset daily-completeness dependencies are strong retained references: the pinned
  suspension batch, its quality artifact and every transitive Bronze/universe input remain
  reachable for as long as the owning daily-bar history is retained;
- v3 reconciliation dependencies are strong retained references: retain the exact
  content-addressed reconciliation artifact, both Tushare and BaoStock Bronze inputs, and any
  pinned universe for as long as the owning daily-bar history is retained; deleting or
  tampering with either side deliberately breaks materialization, commit, registration and
  historical replay;
- retain every registered `market-normalization-failure.v1` artifact together with all exact
  Bronze inputs and any expected-universe inputs required by its replay; pruning either side
  deliberately invalidates the failure evidence and must follow an explicit reachability and
  provider-license policy;
- P7 models/experiments/calibration/reports: retain every referenced immutable artifact and a
  bounded unreferenced research history; v1 has no promoted artifact or mutable champion alias;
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
3. Tushare/AKShare/BaoStock injected-client adapters and source-schema normalizers using
   synthetic/legal fixtures within their documented supported projections.
4. security master, natural-day calendar and industry taxonomy contracts.
5. versioned Silver manifests, atomic publication and SQLite registration.
6. strict market-data contracts, daily completeness gate and offline Tushare `daily`,
   `daily_basic`, `adj_factor` and `suspend_d` adapters/normalizers.
7. resolve a licensed/accepted BSE calendar source and run opt-in live endpoint, credential,
   points/entitlement and historical-coverage validation.
8. explicit market Arrow schemas, partitioned-manifest contracts, accepted-content binding,
   physical Silver publisher, registry CAS and complete Silver graph replay.
9. immutable Bronze provider-result publication, exact lineage verification and deterministic
   primary-only normalizer invocation/source-row/output replay for the four Tushare market
   projections, plus separate content-addressed `market-normalization-failure.v1` publication
   and exact offline replay for allowlisted deterministic domain failures, followed by
   schema-v6 atomic failed-run registration with no dataset-version/watermark mutation
   (implemented). Comparison-only daily-bar reconciliation v1 is also implemented from exact
   Tushare/BaoStock Bronze; provider selection, fusion and automatic fallback remain future
   work.
10. `BatchManifest v2` daily completeness binding to an exact suspension batch, with
    deterministic Bronze-through-quality replay at every promotion/registration boundary
    (implemented); `partitioned-batch-manifest.v3` adds a content-addressed reconciliation
    artifact and exact publish/materialize/commit/registry/history replay without changing v2
    behavior (implemented).
11. effective-dated market-rule/security-event contracts, pure resolver and immutable
    reference publication/replay (implemented); then ingest and accept a verified official
    historical corpus.
12. manifest-pinned read-only DuckDB market catalog, exact Arrow feature-input loader and
    optional Polars conversion, followed by factory-only
    `factor_adjusted_daily_return.v1` over exact Tushare bar/factor inputs with adjacent
    actual-bar lookback, PIT maxima, attestation-quality propagation and deterministic Decimal
    rounding/overflow failure (implemented); independent corporate-action reconciliation,
    Gold publication, a persistent analytical database and live-provider validation remain
    future work.
13. source-backed `industry_membership_history.v1`, pure Shanghai-date PIT resolver and
    exact-schema immutable Silver publish/load with content-addressed manifests and full replay
    revalidation (implemented); add a live/licensed provider adapter and validate historical
    coverage.
14. `fundamental_fact_pit.v1` statement identity, revision-bundle validation, pure
    `fundamental_statement_at` resolver and exact-schema `decimal128(38,12)` immutable Silver
    publish/load with manifest/content, domain quality, provider/run and pre-transaction
    registry replay (implemented); external `tushare-core.v1` dictionary/resource publication,
    injected-client `balancesheet`/`income`/`cashflow` adapter, original-only normalizer,
    persisted source company type, company-type profile completeness, caller-supplied-scope
    completeness and exact Bronze/dictionary/Silver replay attestation are also implemented
    offline. Next run opt-in live credential/points/entitlement and real historical-collection
    coverage acceptance, design a source-backed corrected-statement profile, then implement
    large-scale partitioning.
15. `corporate_action_pit.v1` and `announcement_document_metadata.v1` strict histories, pure
    dual-cutoff PIT resolvers, exact Arrow specs, typed immutable Silver publication/load and
    pre-transaction registered-domain replay (implemented offline). Next add accepted live
    acquisition/coverage; keep source-body retention, LLM extraction, adjustment
    reconciliation and execution/accounting state outside this slice.
16. `decision-input-snapshot.v1` pure contract, exact eleven-root replay builder, immutable
    content-addressed writer/reader and pre-mutation registry admission (implemented); later
    output snapshots may add Gold/model/policy/report references without changing this input
    contract.
17. deterministic P6 daily execution mechanics and exact research-table adapter (implemented
    offline): strict close-signal/next-open timing, T+1 lots, raw price-limit resolution,
    explicit negative suspension/corporate-action coverage, replay-bounded PIT fee/history
    evidence, exact-prior-open capacity/slippage and dedicated pre-open call-auction evidence
    with a declared source digest, bounded observation window, executable-price envelope and
    side-specific liquidity. Every supplied open session closes by `replay_as_of`; the request
    binds whole-signal-batch provenance, including an empty batch. Each fill uses one
    cash-quantum settlement delta for cash and book cost/proceeds. Capacity retains a raw
    whole-share ceiling until lot policy is applied so legal full-position odd-lot sells survive
    standard-lot rounding. Results bind request and replay knowledge cutoff, bind final-state
    economic time to the exact official close of the last replayed session, and reconstruct
    accounting identities. These content hashes are integrity identities, not trusted signatures. This is
    an in-memory synthetic/research boundary; externally pinned accepted source manifests, a
    longitudinal backtest-input manifest, corporate-action accounting reconciliation, Gold
    publication and real historical promotion remain future work.
18. immutable P9 daily request/bundle/report contracts, calendar-derived core freshness,
    zero-network success/failure replay, schema-v7 run/stage/decision/review control plane,
    explicit reserved-GREEN/AMBER/ORANGE/RED degradation, a transient-only reusable retry
    primitive and static eight-stage schedule rendering (implemented). This
    does not install an operating-system scheduler, fetch live eleven-source inputs, create an
    order, complete a P6 outcome review or prove five consecutive trading-day operation.
19. correction/tombstone policy, compaction, backup and data-health reporting.

## 18. Acceptance Tests

- same ingestion run executed twice creates no duplicate canonical records;
- provider schema change is detected before promotion;
- effective intervals are half-open and delist-date boundary behavior is explicit;
- current identity observations cannot be promoted as historical security membership;
- unsupported BSE calendar acquisition fails closed until an accepted source is configured;
- within the manifest-attested supported exchange scope, the expected daily universe explains
  every absent symbol as suspension/listing/status/provider failure;
- historical universe excludes future listings and includes later-delisted securities while active;
- P1 taxonomy nodes cannot leak current security membership into a historical date;
- taxonomy nodes require the Shanghai PIT event date to equal `effective_from`, and any
  source update cannot postdate availability;
- `industry_membership_history.v1` uses
  `(symbol,taxonomy,taxonomy_version,level,effective_from)` as its key, requires
  `historical_effective_interval`, `published_at`, source-document evidence and PIT
  `available_at`/`source_record_id`/`revision_id`, and rejects duplicate keys, half-open
  interval overlaps, multiple revisions or multiple providers for one taxonomy/version as RED;
- membership resolution uses the `Asia/Shanghai` decision date, exact
  taxonomy/version/level, and one exact effective and available taxonomy code/name; optional
  `expected_symbols` must have complete one-row coverage, and a newly effective but unavailable
  row fails rather than falling back to an older label;
- current industry membership cannot leak into a prior date, and no resolver path backfills,
  infers, fuses providers or substitutes taxonomy nodes for membership evidence;
- industry-membership Silver publication pins the exact Arrow schema and interval/backfill
  metadata in an immutable content-addressed manifest; replay verifies the manifest and
  Parquet content, reconstructs typed records and reruns the complete validator;
- generic membership publication recomputes official domain quality and provider/run lineage
  before writing, while load and registry replay the official spec before advancing SQLite
  state;
- `fundamental_fact_pit.v1` admits only balance, income and cash-flow statement identities;
  scope, filing type, period basis, period start and period end are part of identity, while
  `financial_indicator` remains excluded because the current dictionary defines raw statement
  fields only;
- each fundamental fact and the Arrow v1 schema require opaque `source_company_type`; every
  revision bundle agrees on it, and profile completeness rejects a bundle whose value differs
  from `profile.comp_type`;
- each fundamental fact key includes its opaque source-backed revision ID, which equals PIT
  `revision_id`; evidence-backed sequences begin at zero without gaps, original/restated
  status agrees with sequence, and publication/availability do not move backward;
- one provider owns a validated fundamental dataset, and each
  `full_statement_snapshot` revision shares bundle-level publication, availability, source and
  revision lineage while retaining metric-level source record IDs; the literal remains a
  source assertion and is not accepted as proof of the complete metric universe;
- `fundamental_statement_at` validates the entire supplied history, requires publication and
  availability by the decision time, and returns all provided facts from the highest eligible
  source-asserted revision atomically; before a restatement is available the prior bundle
  remains visible, and at the boundary no metric is mixed across revisions;
- omitted fundamental `expected_metrics` is limited to raw inspection and carries no
  completeness claim; every feature/ratio/growth caller supplies an explicit required set or
  exact company-type dictionary profile, which fails closed when any metric is absent but
  permits extra facts; missing identity/no eligible revision and mixed providers also fail;
- the external `tushare-core.v1` canonical JSON resource must match its exact resource SHA and
  semantic fingerprint; every projection, mapping, unit/currency/scale and required set is
  version-bound, and its durable artifact reloads only through an exact content-addressed
  reference;
- the Tushare adapter binds a one-symbol, bounded announcement-date request to one exact
  dictionary projection and accepts only report types `1`/`6`; the original-only normalizer
  promotes `update_flag=0`, rejects corrected/ambiguous rows and never derives revision order
  from response position or content; `end_type` is retained only in provider-native identity,
  while filing/quarter semantics derive solely from `end_date`;
- fundamental replay reloads exact Bronze and dictionary bytes, reruns the normalizer and
  company-type profile completeness, reloads exact Silver, and requires structural equality;
  the separate supplied-scope assessment binds record/scope fingerprints but fixes
  `history_coverage_claim`, `source_horizon_verified` and `fact_artifact_attested` to false;
- supplied-scope status is only `complete_supplied_scope|incomplete_supplied_scope` with
  `denominator_kind=caller_supplied_identities`; neither status asserts provider-history or
  acquisition coverage;
- exact publication timestamps remain exact, while date-only publications map to Shanghai
  end-of-day and cannot be available before the following Shanghai date;
- fundamental values accept only finite Decimal, enforce integral shares and exact
  unit/currency combinations, and publish as `decimal128(38,12)` only when every original
  Decimal fits; excess fractional scale (including trailing zeros) or integer width rejects the
  entire batch without rounding, truncation or quantization;
- fundamental publication accepts only the official spec, recomputes exact domain quality and
  binds provider/run context before writing an immutable content-addressed Silver artifact;
  load verifies manifest/file/content hashes, exact Arrow schema, typed reconstruction,
  quality and provider/run lineage;
- fundamental registry admission performs official-spec domain replay before its
  state-changing transaction, so a forged but self-consistently rehashed artifact cannot
  advance run, dataset-version or watermark state;
- announcement corrections/supplements/replacements/cancellations publish as new immutable,
  explicitly related documents; corporate-action corrections publish as new revisions and
  never overwrite earlier source state;
- event source timestamps remain exact, while date-only disclosures map to Shanghai end-of-day
  and cannot become available before the following Shanghai date;
- corporate-action as-of resolution selects one whole eligible revision per source action,
  retains cancellation, and never mixes terms or schedules across revisions or conflicting
  economic-event slots;
- both event histories load only from an externally hash-pinned immutable manifest, rerun typed
  domain validation fully offline, and complete the same replay before registry mutation;
- `decision-input-snapshot.v1` accepts exactly eleven canonical roots and eight exact module
  states; missing, duplicate, extra, unordered, escaping or mutable-latest references fail;
- the expected-universe artifact replays its exact security-master/calendar source refs and
  cutoff; its lack of a v1 creation clock is treated only as permission to regenerate derived
  proof later, never as evidence that the JSON itself existed at the cutoff;
- all source artifacts predate the UTC cutoff, ranged scopes end no later than its Shanghai
  date, and market, industry and fundamental/event scope families are internally identical;
- replay recomputes every explicit system-as-of projection and exact selected-row count/hash;
  tampered scopes, reader/resolver versions, data bytes, effective quality or post-decision
  evidence prevent publication, load and registry mutation;
- GREEN snapshot integrity cannot erase expected-universe warnings, effective AMBER input
  quality, unavailable optional modules or `HISTORY_COVERAGE_UNATTESTED`; supersession creates
  a new content-addressed snapshot and leaves the original replayable;
- `factor_adjusted_daily_return.v1` joins each history-scope Tushare bar to exactly one
  same-day Tushare factor, derives only adjacent actual-bar
  `(P_t F_t)/(P_{t-1} F_{t-1})-1`, uses the explicit history/output lookback boundary, and
  rejects missing/duplicate/wrong-provider factors without fill, interpolation or provider
  mixing;
- adjusted-return output rounds once to `1e-12` with Decimal round-half-even, fails the whole
  batch on `decimal128(24,12)` overflow, carries PIT maxima over the current/previous bar and
  factor inputs, preserves both exact attestations and exposes the worse GREEN/AMBER status;
  its exact-schema Arrow batch can be created only by the derivation factory and cannot be
  forged or subset-spliced through direct construction/replacement;
- market-rule and security-event intervals are non-overlapping, PIT-eligible and replay from
  immutable manifests; no-limit treatment requires an explicit accepted event;
- P6 close signals receive exactly one next-open attempt from explicit exchange-calendar links;
  T+1, whole-lot/cash/capacity, suspension and adverse price-limit constraints materially alter
  fills; future record versions, sessions not closed by `replay_as_of`, broken calendar chains,
  zero-volume bars and absent or out-of-window opening-call-auction evidence cannot fill;
  zero-volume holdings carry a stale prior mark, and an unexplained held-position raw
  `pre_close` discontinuity fails closed pending corporate-action accounting;
  opening evidence binds declared source digest, price envelope and side-specific liquidity;
  actual-price participation is capped; one cash-quantum settlement delta reconciles cash and
  book cost/proceeds; fixed-context Decimal arithmetic makes the same request independent of
  caller precision, with bounded coefficient/share domains and minimum-price enforcement on
  explicit no-limit sessions; and all fees, slippage, NAV, gross/one-way turnover, fill ratios and
  constraint reasons are reconstructible from request-bound detail rows;
- a closed synthetic P6 fixture may be `SYNTHETIC_VALIDATED`, while every real-data v1 run is
  `RESEARCH_ONLY_DEGRADED` and execution-forbidden; missing P3 market-rule/security-event roots,
  unattested longitudinal history or unreconciled corporate-action accounting can never be
  converted into clearance by an absent row or a self-consistently rehashed artifact; real
  promotion requires externally pinned accepted manifests and source verification;
- a P7 label cannot mature before its final official-session stock and independent benchmark
  observations are available; natural-day counting, future label `available_at`, benchmark-row
  substitution and incomplete-horizon imputation fail closed;
- a P7 fold plan keeps one signal date atomic, orders
  train/calibration-fit/calibration-select/test, purges every
  cross-boundary overlapping label and applies the declared official-session embargo; neither
  calibration partition can inspect the frozen test membership;
- P7 feature, label, fold, model, calibration and promotion IDs reproduce from canonical
  content; the local artifact store publishes exact-idempotent JSON only under the closed kind
  and content path, and rejects altered bytes, forged references, symlinks, traversal, mutable
  `latest` paths and non-JSON/non-finite payloads;
- linear and calibration replay executes no pickle/joblib payload; LightGBM native text is bound
  to its exact hash, parameters and runtime version, and none of these artifacts confers policy
  authority;
- LightGBM absence does not break core-package import or the P8 rules-only path; when the `ml`
  extra is installed, focused forecast tests cover the deterministic challenger;
- only a closed P7 fixture may be `SYNTHETIC_VALIDATED`, still with
  `policy_use_authorized=false`; the current real `P3_P5_RESEARCH` mode, the survivorship-unsafe
  `equal_weight_effective_universe_daily.v1` comparator and every dependent model remain
  `RESEARCH_ONLY_DEGRADED` and disabled;
- while separate P6 cost/fill evidence is unavailable, the P7 promotion assessment records
  `COST_AWARE_BACKTEST_UNAVAILABLE` and `statistical_eligible=false`; it also fixes source and
  operational eligibility false, effective status `DISABLED` and execution authorization false
  for synthetic, research-real and reserved future-source inputs alike;
- a P9 daily request consumes exactly one immutable, already-published eleven-source P3
  closure plus its complete portfolio evidence; it performs no provider fetch, and an exact
  rerun cannot duplicate or overwrite the manifest bundle or SQLite journal;
- P9 derives core session age from the three replayed market heads and the manifest-pinned
  complete calendar interval; false `CURRENT`/`STALE_ACCEPTED` declarations, missing calendar
  days, out-of-budget ages, historical LIVE dates/windows and closed LIVE sessions fail closed;
- a completed P9 replay hash-validates every child and deterministically rebuilds P3 → P4 → P5
  → risk → P8, requiring all identities and exact decision/report bytes to match; altered
  children, paths, config or source artifacts fail before a result is trusted;
- critical P9 input/integrity failure produces a RED bundle with no decision/actions and replay
  must reproduce its exact cause; AMBER and ORANGE remain explicit completed-but-degraded
  states, while GREEN is reserved and unreachable in pinned-only v1;
- P7 state is status-only, creates no attempt row and cannot change the P8 decision; the
  reusable retry primitive admits only explicit `UPSTREAM_TRANSIENT`, while the offline v1
  runner has no retryable provider operation;
- `daily-schedule` renders eight fixed Asia/Shanghai civil windows from an explicit EOD trigger
  date without inferring a trading calendar or installing/mutating an OS scheduler, and the
  paper review stays `UNASSESSED_P6_CLOCK_MISMATCH` until independent P6-clock evidence exists;
- fixture-backed P9 tests do not count as the outstanding five-consecutive-trading-day rollout
  run or the later 20-trading-day acceptance window;
- interrupted staging does not advance watermark;
- a repeated Bronze run is exact-idempotent, while conflicting, missing or tampered Bronze
  bytes prevent batch publication, materialization, commit registration and historical replay;
- every supported market batch is deterministically rebuilt from its exact primary Bronze
  result; altered rows, scope laundering, unknown versions and supporting-source substitution
  prevent publication, materialization, commit registration and historical replay;
- an allowlisted deterministic normalizer-domain failure publishes one exact-idempotent,
  content-addressed `market-normalization-failure.v1` artifact and replays from its exact
  Bronze, frozen normalizer, scope and pinned universe; success, preflight/integrity failure or
  unexpected/system exception writes no failure artifact, and the artifact cannot be accepted
  as quality, a `BatchManifest` or a dataset commit;
- registration of that exact failure atomically changes only the primary `RUNNING` run to
  `FAILED` and inserts one exact-idempotent schema-v6 reference; supporting runs must already
  be exact `SUCCESS` records, while `dataset_versions` and `watermarks` remain unchanged;
- every v3 daily-bar batch exactly replays Tushare primary plus BaoStock cross-check Bronze,
  reproduces the fixed-tolerance GREEN/AMBER report and exposes only Tushare accepted rows;
  RED creates no durable reconciliation/batch/commit/registry state, while deleting or
  tampering with the artifact or secondary Bronze breaks materialization, commit,
  registration and historical replay; the same v2 history continues to replay unchanged;
- every full-universe daily-bar batch reproduces its exact quality report from the pinned
  expected universe, daily Bronze and suspension Bronze; post-decision evidence, unexplained
  omissions, mismatched providers and forged GREEN reports cannot advance the dataset;
- a verified market catalog accepts only explicit exact P2 heads, completes full replay before
  selecting the current head partition map, filters all five PIT clocks, propagates worst
  GREEN/AMBER quality and rejects RED; typed bounded reads expose exact ordered Arrow without
  caller SQL, external access, extensions, temporary spill or persistent DuckDB state, while
  the loader-only feature input rejects attestation/subset splicing and future Shanghai dates;
- deleting DuckDB cache does not destroy durable analytical data;
- repository scan finds no credential, raw paid payload, Parquet lake or SQLite database.

## 19. References and Benchmark Sources

- DuckDB Parquet documentation: <https://duckdb.org/docs/stable/data/parquet/overview>
- DuckDB partitioned writes: <https://duckdb.org/docs/stable/data/partitioning/partitioned_writes>
- Tushare A-share documentation: <https://tushare.pro/document/2>
- AKShare stock documentation: <https://akshare.akfamily.xyz/data/stock/stock.html>
- BaoStock: <http://baostock.com/>
- SSE Trading Rules (2026): <https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml>
- SZSE Trading Rules notice (2026): <https://www.szse.cn/lawrules/rule/trade/current/t20260424_620190.html>
- SZSE Trading Rules PDF (2026): <https://docs.static.szse.cn/www/lawrules/rule/trade/current/W020260424690713155663.pdf>
- SSE risk-warning rule announcement (2026): <https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20260424_10816474.shtml>
- BSE Trading Rules (2026): <https://www.bse.cn/jygl_list/200028217.html>
- Microsoft Qlib data layer: <https://github.com/microsoft/qlib>
- scikit-learn time-series splitting: <https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html>
- scikit-learn probability calibration: <https://scikit-learn.org/stable/modules/calibration.html>
- scikit-learn model persistence: <https://scikit-learn.org/stable/model_persistence.html>
- LightGBM parameters: <https://lightgbm.readthedocs.io/en/latest/Parameters.html>
- CSI All Share methodology (design reference only; no CSI data implementation is claimed):
  <https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/20231208175438-000985_Index_Methodology_cn.pdf>

These references inform the design; the implementation remains intentionally smaller than a general-purpose quant platform.
