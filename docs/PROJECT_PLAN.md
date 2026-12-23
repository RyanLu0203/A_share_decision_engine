# A Share Decision Engine — Project Construction Plan

**Status:** approved baseline for implementation  
**Date:** 2026-09-01  
**Product type:** single-user, local-first, EOD + premarket decision-support system

### Stock diagnosis research track

[The V2.1 validation study](VALIDATION_SIMULATION.md) locks each public C and R6 observation before the next opening. Separate ledgers compare technical entry and exit, adverse news and their combination under two cost schedules. A month closes on the first verified subsequent close. The review distinguishes missing research, unchanged behavior, late evidence and carryover from earlier decisions. All accounts are research simulations. No model submission is triggered by a review.

[The V2 research workbench](DIAGNOSIS_V2.md) adds foreground catch-up, dated price adjustments, support and resistance comparisons, an annual enterprise value bridge, event evidence checks, 104 development accounts and a separate local paper journal. The signed input history and turnover checks are independent of browser state. Scheduled model calls, broker orders, deployment of experimental weights and use of the reserved evaluation period remain outside this track.

[The V1.5 workbench](SINGLE_STOCK_DIAGNOSIS.md) uses public observations and keeps independent immutable monthly, daily, filing, financing, document, event and judgment receipts. Its four logical roles share a single optional, previewed event request. Local rules own all score and risk decisions. News has zero weight. The first-seen matched-pair comparison measures subsequent price changes over 3, 5, 10 and 20 completed sessions. Missing outcomes remain unavailable. This descriptive study grants no P3, P7 or P8 permissions. [Architecture and acceptance plan](DIAGNOSIS_ROADMAP.md) covers the implementation and remaining validation work.

## 1. Executive Decision

新项目采用独立仓库构建，旧仓库 `A_share_premarket_core` 冻结为研究与数据治理档案。新仓库不做“旧系统换皮”，而是围绕每天真实使用的决策闭环重建：

```text
可信数据 → 市场状态 → 行业机会 → 个股候选
                              ├─→ 组合适配 → 仓位与行动 → 盘前报告 → 事后验证
                              └─→ 概率预测研究（P7，当前不进入仓位决策）
```

项目成功标准不是“模型很多”或“页面很多”，而是：

1. 每个交易日稳定完成全市场增量更新；
2. 任意历史决策时点均可回放同一结果；
3. 行业与个股排名在样本外具有方向性、稳定性和成本后价值；
4. 输出考虑当前组合，而非孤立推荐股票；
5. 数据或模型异常时能够明确降级，不生成虚假结论；
6. 连续纸面运行后，建议能够被客观复盘。

## 2. Product Boundary

### 2.1 In Scope

- 全 A 股日频数据底座与可交易股票池；
- 外部市场与宏观风险上下文；
- Market Regime、Breadth、Style、Liquidity 诊断；
- 按历史有效的行业分类研究板块轮动。当前 P4 使用中信行业，申万行业和主题板块需独立验收。
- 全市场 Stock Screener 与 Structural Low 识别；
- 3/5/10/20 个交易日方向、超额收益和下行风险概率；
- 持仓、现金、成本、行业暴露、相关性、集中度和回撤分析；
- 透明仓位规则和 `ADD/HOLD/REDUCE/EXIT/WATCH/AVOID` 行动；
- A 股约束下的回测、walk-forward 和概率校准；
- EOD、夜间和盘前三段式调度；
- JSON/Markdown 报告及本机只读 FastAPI/静态界面；独立 Next.js 应用暂缓。

### 2.2 Explicitly Out of Scope for MVP

- 券商、订单、自动实盘和无人值守交易；
- 分钟/Tick 高频数据和超短线抢板系统；
- DQN、PPO、端到端强化学习；
- LSTM/Transformer 作为第一版预测核心；
- 自动因子挖掘和无约束大规模参数搜索；
- 微服务、Kubernetes、ClickHouse 集群和多用户 SaaS；
- 依赖 iFinD 才能运行的核心链路；
- LLM 直接决定仓位或给出无证据的买卖结论。

## 3. Target Architecture

PostgreSQL 17 separates source captures in `csmar` from the 15 operational tables in `state`
(schema v7). Immutable Parquet datasets and manifests retain analytical history. DuckDB
reads the pinned versions. [RFC-001](architecture/DATA_STORAGE_RFC.md) defines the storage
contract. The [state operations guide](STATE_POSTGRES.md) covers offline SQLite migration,
writer shutdown, backup retention and all-table verification before cutover. A PostgreSQL
failure stops the operation without switching to a legacy file.

[CSMAR intake](CSMAR_POSTGRES.md) uses hidden local terminal input and persists only an
owner-readable session token. It requires no Tushare token. The [daily intake guide](DAILY_DATA_INTAKE.md)
separates per-symbol coverage checks from the complete eleven-source P3 input requirements.
A separate source-bound CSMAR core audit verifies selected field/type pairs, pinned official
units/precision, turnover-price consistency and observed query counts. Its immutable evidence
and offline SQL replay do not close calendar, endpoint, publication-time or P2-commit gates.
See [the CSMAR core contract](research/CSMAR_DAILY_SOURCE_CONTRACT.md).
The separate [SZSE coverage audit](research/CSMAR_SESSION_COVERAGE_CONTRACT.md) now compares
one explicitly scoped API batch with a complete official month and all bounded published
symbol-event pages. Calendar/session checks do not attest daily negative suspension state,
historical universe or historical PIT eligibility.
The [historical daily-state candidate](research/CSMAR_DAILY_STATE_CONTRACT.md) adds a fixed
six-field CSMAR projection and private replay against this independent calendar and exact
unadjusted SQL volume/amount. Missing live type metadata, real suspension/resumption samples,
full-day versus intraday semantics and historical availability remain explicitly unaccepted.
No adjusted prices, canonical suspension events or new policy authority are created.
A separate [v2 positive-sample replay](research/CSMAR_SUSPENSION_SAMPLE_CONTRACT.md) now checks
exact selected one-day, opening-notice-pair and one-hour intraday observations against an
independent calendar and SQL intake. It requires explicit open-session states without
manufacturing absent closed-day rows, preserves v1 semantics, and keeps exact historical
amount mismatches and full-history event duplicates failing. Local sample corroboration
never provides historical negative-state/PIT coverage or canonical event authority.

```text
┌─────────────────────────────────────────────────────────────┐
│ Provider Adapters                                           │
│ CSMAR / Tushare / AKShare / BaoStock / CNINFO / Global      │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Data Platform                                               │
│ Bronze → Normalize → PIT/Quality/Reconcile → Silver         │
│                     → Features/Labels                       │
│                     → P7 research contracts → future Gold   │
│                     → Immutable Decision Snapshot           │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Decision Intelligence                                       │
│ Regime → Sector → Discovery → Portfolio → Policy            │
│                         └─→ P7 research (disabled)          │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Backtest / Evaluation / Monitoring                          │
│ A-share simulator, walk-forward, calibration, drift, journal│
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Interfaces                                                  │
│ CLI + Reports → read-only FastAPI → static dashboard        │
└─────────────────────────────────────────────────────────────┘
```

### 3.1 Module Responsibilities

| Module | Responsibility | Must not do |
|---|---|---|
| `data/providers` | Fetch provider-native payloads and health metadata | Emit provider DataFrames into decision code |
| `data/contracts.py` and domain schemas | Canonical field, unit and PIT contracts | Contain strategy logic |
| `orchestration/` and `storage/` intake jobs | Incremental jobs, watermarks, retries, staging | Silently accept partial or duplicate batches |
| `data/quality.py` and domain validators | Completeness, uniqueness, range, freshness, reconciliation | Repair missing financial facts by fabrication |
| `storage` | Parquet datasets, manifests, checksums, PostgreSQL state | Store secrets or paid raw payloads in Git |
| `features` | Deterministic, versioned feature computation | Use forward returns in feature rows |
| `decision/market_regime.py` | Market state and exposure range | Select individual stocks |
| `decision/sector_rotation.py` | Industry ranking and cycle-stage labels | Ignore market regime |
| `decision/stock_discovery.py` | Tradable universe, stock scores, candidate funnel | Produce target weight alone |
| `forecast` | Disabled dual-clock labels, models, calibration and OOS research evidence | Feed P8/actions or claim durable Gold/registry publication |
| `decision/portfolio.py` | Risk exposure, sizing envelope and portfolio fit | Place orders |
| `decision/` action policy | Convert evidence into actions with reasons | Hide thresholds or invalidation conditions |
| `backtest` | Simulate A-share feasibility and evaluate policy | Assume every signal is fillable |
| `reporting` | Snapshot and human-readable output | Fetch providers during report reads |
| `orchestration` | Replay a pinned P3 closure through the daily rules path, publish and journal it | Fetch live data, install an OS scheduler or create orders |

## 4. Milestone Plan

Estimates assume one primary developer assisted by coding agents. “Workday” means focused development day, not calendar day.

| Phase | Priority | Objective | Main Tasks | Deliverables | Acceptance Criteria | Dependency | Estimate |
|---|---:|---|---|---|---|---|---:|
| **P0 Foundation** | S | Create a small, runnable core | package, config, CLI, local paths, JSON logging, CI, coding conventions, RFCs | installable package; `doctor`; CI | clean clone installs; lint/type/tests pass; no network call in doctor | none | 2–3 days |
| **P1 Reference Data** | S | Define the historical universe correctly | security master, exchange/board, list/delist, name/ST history, trade calendar, industry taxonomy | canonical schemas; offline injected-client adapters and fixture-tested normalizers; versioned Silver tables and registry metadata | legal-universe history never uses current-only identity; supported calendars reconcile; BSE and live-provider validation remain explicit gaps | P0 | 4–6 days |
| **P2 Market Data Lake** | S | Build full-market incremental EOD data | daily bar, daily indicator, adjustment factor, suspension, price-limit/rule table, cross-provider checks | bronze/silver Parquet; watermarks; manifests | idempotent rerun; complete expected universe or explicit degraded status; exact factor-adjusted-return/PIT/lineage tests pass | P1 | 5–7 days |
| **P3 PIT Fundamentals & Events** | S | Make non-price data legally usable in backtests | industry-membership, fundamental and offline event contracts/resolvers/immutable Silver replay; Tushare three-statement ingestion, external metric dictionary and caller-supplied-scope completeness; exact historical decision-input closure; live event acquisition/coverage remain | membership history v1; `fundamental_fact_pit.v1`; hash-pinned metric dictionary; Bronze-to-Silver replay attestation; `corporate_action_pit.v1`; `announcement_document_metadata.v1`; `decision-input-snapshot.v1` | exact effective-and-available membership/taxonomy join; original statements are company-type/profile-complete; event corrections remain immutable and PIT-safe; eleven exact roots and their system-as-of projections replay offline without execution or coverage claims | P1–P2 | 6–8 days |
| **P4 Market & Sector Baseline** | S | Deliver the first useful market diagnosis | trend, breadth, liquidity, volatility, style; industry RS/breadth/turnover/stage | regime score; sector leaderboard | historical as-of run works; component scores explain label; exposure band stable under small perturbations | P2–P3 | 5–7 days |
| **P5 Stock Discovery** | S | Scan the full market and surface candidates | tradability/quality filters, relative strength, trend repair, volume quality, structural-low score, stock opportunity score | candidate funnel; top-30 diagnostics; top-10 report | every exclusion has reason; no falling-knife-only low score; ranks reproducible | P2–P4 | 6–8 days |
| **P6 A-share Backtest** | S | Test decisions under executable constraints | pure v1 mechanics implemented for T+1 inventory, board/rule-version price limits, suspensions, lot size, PIT fee schedules, replay cutoff, prior-open capacity/slippage, pre-open call-auction evidence with source digest and side-specific liquidity, and fail-closed corporate-action evidence; longitudinal trusted history remains open | request-bound content-addressed event-driven daily simulator; exact Arrow-shaped research adapter; P3→P6 source gate | synthetic scenarios pass; impossible fills and future evidence are rejected; results include replay/final-state binding, reconciled cash-quantum settlement, gross/one-way turnover, component cost, share/order fill and capacity evidence; real P3/P5 input remains degraded rather than promoted | P2–P5 | 7–10 days |
| **P7 Forecast V1** | A | Build a disabled research forecast boundary | dual-clock 3/5/10/20-session labels; independent stock/benchmark series; date-grouped purged four-block walk-forward; Logistic/Ridge; lazy optional LightGBM; validation-only calibration | content-addressed feature/label/fold/model/calibration contracts; fail-closed promotion assessment; immutable local research-artifact store; Gold/serving registry deferred | Brier/log-loss/ECE, precision@K, rank-IC and cost evidence are reproducible; every real input/model remains disabled; synthetic validation grants no trading authority | P3, P5–P6 | 7–10 days |
| **P8 Portfolio & Policy** | S | Convert deterministic signals into portfolio-aware actions | rules-only risk budget, inverse-vol sizing, sector/cluster caps, drawdown de-risking, confidence mapping, action state machine | portfolio diagnostics; target envelope; actions | weights respect all hard limits; same evidence yields deterministic action; vetoes visible; P7 output has no policy authority | P4–P6 | 6–8 days |
| **P9 Daily Operations** | S | Operate the immutable rules-only chain every day | consume an already-published eleven-source P3 closure; derive core age from its pinned calendar; rerun P4/P5/risk/P8; publish snapshot/report; fail-closed degradation; static schedule rendering | `daily-run`; `replay-run`; `daily-schedule`; immutable JSON/Markdown bundle; PostgreSQL run journal in `state` | exact rerun is idempotent; stale/failed inputs remain explicit; zero-network replay reproduces success bytes or the same RED cause; no execution authority | P1–P6 + P8; P7 excluded from P8 and not executed in v1 | 5–7 days engineering + rollout evidence |
| **P10 News/LLM Evidence** | A | Add event intelligence without surrendering control | source ingestion, publication time, entity mapping, structured extraction, evidence citations, prompt/version logging | event feature table; evidence cards | LLM cannot write weights; every summary links to source/hash/time; leakage test passes | P3, P9 | 5–8 days |
| **P11 API/UI** | B | Improve use, not alter truth | read-only FastAPI, compact 5-page dashboard, snapshot browser | API schema; dashboard | UI reads only persisted snapshot; no provider calls in GET; no duplicated decision logic | P9 | 7–10 days |

## 5. Twelve-Week Engineering Schedule

The schedule below targets an engineering candidate, not a relied-upon investment process.
The 20-trading-day paper acceptance gate starts only after daily orchestration is stable and
therefore continues beyond Week 12. A rule-based MVP may skip P7; forecast probabilities remain
disabled unless their independent promotion gate passes.

### Week 1 — Bootstrap and contracts

- Finish P0 package, config, logging, state schema and CI.
- Finalize Data & Storage RFC and Decision Policy RFC.
- Create dataset registry and naming/version conventions.
- Define “decision time”, “available time” and “as-of replay” tests before fetching data.

**Exit:** a clean clone follows the [local bootstrap](../README.md#local-bootstrap), initializes
PostgreSQL state and passes `doctor`, `runtime-check` and the quality suite without contacting
a market-data provider.

### Week 2 — Security master and provider boundary

- Keep Tushare, AKShare and BaoStock source shapes behind strict, versioned normalizers. The
  injected-client adapters and fixture-based offline paths are implemented; real endpoints,
  runtime credentials, Tushare points/entitlements and historical coverage still require
  separate opt-in integration validation.
- Build security master with exchange, board, list/delist and status history. All reference
  intervals are `[effective_from, effective_to)`, and `delist_date` is the first non-listed
  date.
- Treat provider current-identity observations as cross-check evidence only; they cannot seed
  historical membership without effective-date and availability evidence.
- Build a natural-day trading calendar with primary/fallback reconciliation and derived
  previous/next open-session links. The implemented Tushare projection accepts SSE/SZSE and
  the BaoStock projection accepts SSE only. No accepted BSE calendar source exists yet, so
  BSE and unsupported reconciliation requests fail closed.
- Store effective-dated industry taxonomy nodes in P1 and keep security-to-industry
  membership as a separate P3 dataset; that membership contract/resolver/storage slice is
  now implemented in Week 4.
- Publish validated reference batches as immutable, versioned Silver Parquet plus checksummed
  manifests. Register provider-run metadata, dataset versions and watermarks in PostgreSQL
  `state`. Keep credentials and analytical reference rows out of the registry.

**Exit:** a timezone-aware historical query returns only securities legally present and PIT
eligible at that decision time; the calendar reconciles or fails closed. Fixture-tested
adapters and normalizers do not by themselves establish live-provider availability or
historical coverage. Full three-exchange calendar acceptance remains blocked on an accepted
BSE source.

### Week 3 — EOD market lake

- Preserve the implemented first slice: strict frozen canonical contracts for unadjusted
  daily bars, adjustment factors, daily indicators and suspensions, plus the primary-provider
  manifest-attested daily completeness gate. The existing non-reconciled path keeps
  `partitioned-batch-manifest.v2`; a full-universe batch binds an exact same-provider
  suspension batch plus the immutable completeness-policy version. Trusted publication,
  materialization, commit, registration and replay rebuild both normalized tables from Bronze
  and reproduce the exact
  report. ST securities remain in the expected legal universe; the gate currently proves
  SSE/SZSE and emits an explicit degraded warning for the unsupported BSE calendar rather than
  claiming full-market coverage.
- Preserve the fixture-tested offline Tushare `daily`, `daily_basic`, `adj_factor` and
  `suspend_d` adapters/normalizers, including explicit source versions and fields, bounded
  request/response scope, canonical units and conservative PIT attribution. This is not
  evidence that live endpoints, credentials, points/entitlements or full-market historical
  coverage work. Preserve the BaoStock unadjusted SSE/SZSE daily-bar adapter/normalizer only
  as the independent comparison input; it is not an accepted or fallback projection.
- Use the explicit market Arrow schemas, reproducible logical-row hashes and immutable
  partition-manifest graph contracts to land, validate and promote market batches. Structured
  source-run lineage, normalized batch-content hashes, exact quality and expected-universe
  artifacts, physical monthly Parquet, complete parent-commit traversal, APPEND/UPSERT
  materialization, transactional registry CAS and read-only Bronze-through-Silver replay are
  implemented. Immutable Bronze provider-result artifacts bind canonical payload bytes to the
  resolved request, source header/schema, observation time, counts, size and hashes; every
  historical batch owner is independently revalidated before promotion or registration.
  Daily completeness dependencies are cross-dataset strong references: deletion or tampering
  of the pinned suspension batch, its Bronze inputs or its quality evidence breaks replay.
- Preserve the implemented deterministic normalization-invocation and row-selection replay
  contract for the four supported Tushare projections. Immutable v1 profiles select one exact
  primary Bronze result, normalize every source row with deterministic PIT attribution, compare
  the complete canonical table and fail closed on unknown or cross-dataset versions at publish,
  materialize, commit, registration and historical replay boundaries. Supporting sources are
  exact audit evidence only and cannot contribute accepted rows in v1. Deterministic failures
  under these frozen profiles are now recorded separately as content-addressed
  `market-normalization-failure.v1` artifacts, never as a `BatchManifest`, quality report or
  commit. Offline replay reloads exact Bronze plus the pinned universe when required, reruns
  the fixed normalizer over the exact scope and compares the complete declared failure.
  Persist only allowlisted domain classifications and a non-sensitive diagnostic hash in the
  diagnostic payload—never raw exception text, tracebacks or provider-native values.
  Successful normalization and unexpected/system exceptions must leave no failure artifact.
  The registry verifies exact artifact/Bronze replay before a transaction that
  atomically records the exact reference and moves the primary run from `RUNNING` to `FAILED`;
  an exact retry is idempotent, supporting runs must already be exact `SUCCESS` records, and no
  dataset version or watermark is written. Design a future versioned provider-selection and
  automatic-fallback profile before enabling any secondary rows.
- Preserve the implemented daily-bar comparison-only reconciliation v1 for the offline,
  fixture-tested SSE/SZSE scope. Tushare is the only accepted primary and BaoStock is only an
  independently normalized cross-check: do not average, backfill, substitute or mix provider
  rows. The immutable policy uses absolute tolerances of `0.01 CNY` for OHLC/pre-close,
  `100 shares` for volume and `1,000 CNY` for amount. Agreement within tolerance is GREEN,
  missing BaoStock coverage is AMBER, and a substantive field mismatch is RED. Duplicate,
  unexpected, wrong-provider, out-of-scope or PIT-invalid secondary rows are invalid evidence
  and fail closed before promotion. Exact Tushare and BaoStock Bronze inputs reproduce a
  content-addressed `market-reconciliation.v1` artifact and
  `partitioned-batch-manifest.v3`; publish, materialize, commit, registration and
  complete historical replay all rerun both normalizers and the frozen comparison, then
  require the accepted Arrow table to equal Tushare exactly. RED fails before artifact or
  batch publication. `BatchManifest v2` behavior remains unchanged. Live endpoints and
  credentials, BSE acceptance and automatic fallback remain unimplemented.
- Preserve the implemented manifest-pinned, read-only market analytics boundary for explicit
  exact heads of `daily_bar`, `daily_indicator`, `adjustment_factor` and `suspension`. It runs
  the complete verified replay before selecting only the current head generation's partition
  map, rejects future commits and any RED effective quality, and carries the worst
  GREEN/AMBER commit, partition, batch and reconciliation status in its attestation. Its
  decision-time projection checks all five PIT clocks: event, availability, observation and
  ingestion must be present and no later than the cutoff, while source update may be null but
  cannot be later. Public reads accept only typed, bounded column/date/symbol filters—never
  caller SQL—and use a disposable in-memory DuckDB connection with external access, extension
  loading/autoload, temporary spill and mutable resource settings disabled or locked. Feed
  features only through the implemented loader-only Arrow boundary: it prevents attestation
  subset splicing, preserves the exact registered schema and deterministic order, rechecks PIT
  and scope, rejects an end date after the Shanghai decision date, and imports Polars only for
  optional conversion.
- Preserve the implemented `factor_adjusted_daily_return.v1` factory-only Arrow transform.
  It joins every history-scope Tushare bar to the exact same-day Tushare factor and calculates
  the adjacent actual-bar value `(P_t F_t)/(P_{t-1} F_{t-1})-1` independently per symbol.
  `history_start_date` may precede `output_start_date` only to provide the preceding actual bar;
  holidays and suspensions create a date gap rather than a synthetic row. A missing factor
  fails the complete batch, and the policy never zero-fills, interpolates, substitutes
  `pre_close` or mixes providers. Decimal arithmetic rounds once to `1e-12` using
  round-half-even; a value outside `decimal128(24,12)` fails the whole batch. Event time is the
  current bar event, while availability, observation and ingestion use the maximum across the
  current and, when present, previous bar/factor pairs. Retain both exact input attestations and
  propagate the worse GREEN/AMBER status. This is a feature-only total-return measure derived
  from factor-adjusted closes, not an execution price. Independent corporate-action
  reconciliation, Gold publication, persistent
  DuckDB and live-provider validation remain future work.
- Preserve the implemented effective-dated `market_rule_history` and
  `security_trading_event_history` contracts, pure PIT-safe price-limit resolver and immutable,
  content-addressed Silver publication/replay. Rule values and effective dates are
  source-backed data; exemptions are explicit security events, never security-name inference
  or hard-coded exchange policy.
- Populate and ingest a verified official historical market-rule/event corpus, then run live
  three-exchange acceptance. This remains separate from the implemented contract/storage
  slice, and complete acceptance still depends on an accepted BSE trading calendar.
- Extend the current immutable staging → validate → no-clobber publish path with scheduled
  monthly compaction, explicit correction policy and per-session tombstone evidence for safe
  partition removal. Row-level primary-key deduplication is already enforced on canonical
  writes and UPSERT preserves every parent primary key.

**Exit:** full-market daily refresh is idempotent and emits a manifest with row counts,
coverage and hashes. The offline local pipeline now satisfies those storage and replay
properties for its supported synthetic/fixture scope, but the operational exit remains open
until live provider, entitlement and historical-coverage validation, three-exchange calendar
acceptance, an official historical rule/event corpus, and production
correction/compaction/tombstone policies have passed. Deterministic normalization-failure
evidence is implemented as a separate non-promotable artifact. Comparison-only daily-bar
reconciliation v1 is implemented without changing accepted-primary semantics; selection of
secondary rows and automatic fallback remain future versioned profiles. Neither changes the
successful primary-only v1 replay contract. The verified read boundary and feature-input
adapter are implemented for exact P2 heads, and the factory-only Tushare
`factor_adjusted_daily_return.v1` transform now provides a deterministic PIT/lineage-preserving
feature result. It remains separate from executable prices and is not yet independently
reconciled to corporate actions. Gold feature publication, a persistent analytical database
and live-provider validation remain open.

### Week 4 — Fundamentals, industry and event history

- `industry_membership_history.v1` uses the primary key
  `(symbol, taxonomy, taxonomy_version, level, effective_from)`; each half-open interval must
  be backed by `historical_effective_interval` evidence, `published_at`, a source-document
  reference and mandatory PIT `available_at`, `source_record_id` and `revision_id`. One
  provider owns each taxonomy/version. Duplicate keys, overlaps, mixed providers and multiple
  revisions of one membership key fail RED rather than being selected or merged.
- The pure membership resolver derives the decision date in `Asia/Shanghai`, requires the
  exact taxonomy/version/level, selects the date-effective membership and exact effective,
  available taxonomy code/name, and optionally requires complete `expected_symbols` coverage.
  Never backfill a current snapshot, infer a label, fuse/fallback providers or retain an older
  interval when a newer effective row is not yet decision-available.
- Immutable, content-addressed Silver publication/replay pins the exact membership
  Arrow schema and metadata. Replay verifies the manifest and Parquet bytes, reconstructs the
  records and reruns the full membership validator.
- `fundamental_fact_pit.v1` limits statement types to `balance_sheet`, `income_statement` and
  `cash_flow_statement`. Its full statement identity is `(symbol, statement_type,
  consolidation_scope, filing_type, period_basis, period_start, period_end)`; a fact key adds
  `(metric, revision_id)`. Provider `financial_indicator` rows remain excluded: the current
  versioned dictionary maps raw statement fields, not derived indicator semantics.
- Every fact persists required `source_company_type` as a canonical, opaque provider-normalized
  code. It is not part of statement identity or the fact key, but all facts in one revision
  bundle must carry the same value. Profile completeness validates every bundle's
  `source_company_type` against `profile.comp_type`; a profile for one company type cannot be
  used to shrink another company's required metric set.
- `consolidation_scope` is `consolidated` or `parent_company`; `filing_type` is `q1`, `h1`,
  `q3` or `fy`. Balance sheets use `instant` with equal start/end dates, while income and cash
  flow statements use calendar-year `year_to_date` periods beginning January 1; v1 accepts
  only the corresponding March 31, June 30, September 30 and December 31 filing boundaries.
- Every revision is a provider-owned `full_statement_snapshot`. This literal is the
  provider/source assertion that the supplied rows form one atomic statement snapshot; even
  with a metric profile, it proves only that profile's required fields rather than every
  possible line item.
  The opaque top-level `revision_id` equals PIT `revision_id`; evidence-backed
  `revision_sequence` starts at zero, is contiguous within one identity and maps zero to
  `original` and later revisions to `restated`. Published and available times never move
  backward across the sequence. All facts in a revision share status, provider, publication
  basis/time, availability, source document and evidence kind; metric-level source record IDs
  may differ.
- The pure `fundamental_statement_at` resolver first validates the entire supplied one-provider
  history, filters revisions by `published_at <= decision_time` and
  `available_at <= decision_time`, then atomically returns the highest eligible revision. A
  newer unavailable revision leaves the prior bundle visible; the resolver never combines
  metrics across revisions. Omitting optional `expected_metrics` is allowed only for raw
  inspection and returns every fact provided in the selected bundle without a completeness
  claim. Feature, ratio and growth callers must either pass explicit `expected_metrics` or use
  the profile-aware resolver; every required metric must exist, while additional facts are
  allowed. Observation and ingestion clocks are lineage, not economic eligibility clocks.
- Fundamental histories publish through a typed immutable Silver boundary. The official
  `fundamental_fact_pit.v1` Arrow spec pins field order, nullability, metadata, the full fact
  primary key and `period_end` date bounds. A logical content-derived dataset version, Parquet
  checksum and manifest hash make storage publication of identical content idempotent. Trusted
  load requires the externally pinned manifest hash so manifest-lineage tampering is
  detectable, reconstructs strict domain models and reruns the full history validator.
- The common publisher accepts only the official fundamental spec, recomputes the exact domain
  quality report and binds every row provider and ingestion run ID to the declared context
  before a write. Load replays domain quality and manifest provider/run lineage. Registry
  admission repeats that official-spec replay before opening its state-changing transaction
  and requires the primary run to be declared by and row-referenced from the artifact, with
  `run.started_at <= row.ingested_at <= manifest.created_at <= ended_at`. Without a separate
  reuse-attestation contract, a new run cannot borrow an older registered artifact. Invalid,
  unrelated or self-consistent forged artifacts cannot advance the operational run, dataset
  version or watermark.
- `publication_time_basis` distinguishes `source_timestamp` from
  `source_date_end_of_day`. A date-only source publication maps to Shanghai
  `23:59:59.999999` and may not be available before `00:00` on the following Shanghai date.
  Fact values require finite `Decimal` inputs, never float: CNY amounts and per-share amounts
  require `currency=CNY`, shares are integral, and decimal fractions/multiples carry no
  currency. The exact Silver value type is `decimal128(38,12)`: publication rejects the whole
  batch on more than 12 fractional digits or 26 integer digits rather than rounding or
  truncating. The original `Decimal` scale is checked, including trailing fractional zeros.
- Preserve the externally versioned canonical dictionary
  `configs/fundamental_metric_dictionary.tushare_core.v1.json`. It is
  `tushare-core.v1`, with semantic fingerprint
  `255bab98152f107216114f915425b4c779c42b37844d68eb48cd90251b114656` and exact resource
  SHA-256 `b3946c23ac4a731b0bbc85c5e25cfd6e81ecd7af2f21be3637f365dc2446da76`.
  It binds the three source projections for `comp_type=1..4`, metric mapping, unit/currency,
  explicit source scale and profile-required sets. The loader requires an absolute path and
  exact hash; durable use publishes the canonical bytes as a content-addressed dictionary
  artifact. Dictionary configuration is not historical-coverage evidence.
- Preserve the fixture-tested injected-client Tushare `balancesheet`, `income` and `cashflow`
  adapter. A request names one symbol, bounds the provider's announcement-date inputs, binds
  dictionary version/fingerprint, and projects the eight identity fields plus only the exact
  dictionary metric fields. Accept only `report_type=1` for consolidated and `report_type=6`
  for parent-company statements; `comp_type` is company type, never consolidation scope. See
  `docs/research/TUSHARE_FUNDAMENTAL_SOURCE_CONTRACT.md` for the provider-native boundary.
  Treat `end_type` as an opaque provider identity value only; derive filing/quarter semantics
  from canonical `end_date`, never from `end_type`.
- Preserve the original-only wide-to-long normalizer. It promotes only an unambiguous
  `update_flag=0` row as `revision_sequence=0`; `update_flag=1`, unsupported report types,
  duplicate identities and ambiguous rows fail closed because Tushare does not supply enough
  evidence to construct an ordered correction chain. For date-only evidence, use the later of
  `ann_date` and `f_ann_date`, map it to Shanghai end-of-day and delay availability until the
  next Shanghai midnight. Persist the request-bound `comp_type` as `source_company_type`; null
  projected values are omitted, never zero-filled, and bundle-level company-type/profile
  completeness determines whether promotion is allowed.
- Preserve `fundamental-bronze-silver-replay.v1`. Its content-addressed attestation binds the
  exact Bronze manifest/request/schema, dictionary artifact and exact bytes,
  normalizer/profile/company type, Silver manifest/schema/content and row counts. Load must
  rerun the normalizer and profile completeness from those exact artifacts and require the
  reconstructed facts to equal Silver structurally.
- Treat `assess_fundamental_supplied_scope_completeness` strictly as an assessment of
  caller-supplied in-memory records and expected identities. Its
  `FundamentalSuppliedScopeCompletenessReport` status is `complete_supplied_scope` or
  `incomplete_supplied_scope`; it fixes `denominator_kind=caller_supplied_identities`,
  `history_coverage_claim=false`, `source_horizon_verified=false` and
  `fact_artifact_attested=false`, and binds `records_fingerprint` plus
  `expected_scope_fingerprint`. Never reinterpret it as provider-history, acquisition-horizon,
  artifact or all-A-share coverage evidence.
- Preserve the implemented `corporate_action_pit.v1` contract and pure resolver. Each ordinary
  A-share `source_action_id` has a source-backed revision chain beginning at zero with exact
  predecessor links; cash/stock/capitalization distribution terms switch as one complete
  snapshot, while rights issues, splits and consolidations remain explicit action kinds.
  Every snapshot binds a closed official authority to a namespaced source-document identity,
  authority-matching reference, announcement clock, media type, byte size and lowercase
  SHA-256 of the authoritative bytes actually retrieved; conflicting document evidence fails
  closed, and each later revision must cite a new document identity.
  Corrections never overwrite prior evidence, and a cancellation remains visible until an
  explicitly source-backed reinstatement. As-of selection requires both `announced_at` and
  `available_at`; it never joins terms or schedules from different revisions.
- Preserve `announcement_document_metadata.v1` as immutable official-document metadata. A
  correction, supplement, replacement or action-cancellation notice is a new document with an
  explicit acyclic relationship to a retained prior document. Hashes refer only to authoritative
  bytes actually retrieved. Source-unavailable/restored observations are nested immutable
  evidence rather than tombstones; the PIT resolver removes future document and nested-status
  evidence. The table retains neither source bodies nor LLM-derived extraction.
- Publish both event histories through their exact Arrow specs and typed immutable Silver
  helpers. Publication recomputes domain quality and provider/run lineage; load requires an
  externally pinned manifest SHA-256, verifies the content-addressed Parquet/manifest bytes,
  reconstructs strict records and reruns the domain validator. Registry admission completes
  the same registered-domain replay before operational state can advance.
- Use [`A_SHARE_EVENT_SOURCE_CONTRACT.md`](research/A_SHARE_EVENT_SOURCE_CONTRACT.md) as the
  admission boundary. Date-only source evidence maps to Shanghai end-of-day and is unavailable
  until the following Shanghai day. Live adapters, credentials/entitlements, acquisition and
  population coverage, document-body retention, LLM extraction, adjustment reconciliation,
  execution eligibility and cash/holding mutation are not implemented by this slice.
- Preserve `decision-input-snapshot.v1` as the pure historical-input closure. It requires exact
  security-master and calendar Silver roots, four exact P2 market dataset commits, and exact
  taxonomy, membership, fundamental, corporate-action and announcement Silver roots. Each
  binding pins its canonical path, external manifest hash, logical dataset/schema/reader
  version, artifact creation clock and effective replay quality. Its separate canonical scope
  pins the expected-universe hash, closed resolver version and parameters, selected-row count
  and selected-row content hash at one UTC `decision_time`.
- Keep scopes coherent: the four market heads share one exchange/date range; taxonomy and
  membership share one taxonomy/version/level; fundamentals and both event histories share one
  symbol-history range. Ranged inputs end no later than the Shanghai decision date. Storage
  replays the expected universe and all eleven roots, reruns the system-as-of resolvers and
  compares the exact selected rows before immutable publication, load or registry admission.
  `market_rule` and `security_trading_event` remain explicit unavailable optional modules.
- Treat `expected-universe-artifact.v1` only as deterministic derived proof. Because v1 has no
  artifact creation clock, it may be rebuilt after the cutoff; its exact security-master and
  calendar source refs, those source manifests' clocks, its cutoff and successful replay are
  the evidence. Never claim that the derived JSON itself existed at decision time.
- Keep snapshot integrity separate from readiness and coverage. An intact/replayable binding
  may be GREEN while readiness is degraded by unsupported BSE coverage, effective AMBER input
  quality or unavailable optional modules. V1 fixes `history_coverage_attested=false` and
  retains `HISTORY_COVERAGE_UNATTESTED`; source-asserted fundamental/event rows do not remove it.
- Keep the current limitations explicit: no live/licensed membership adapter or validated
  historical coverage, no membership provider fusion/fallback or membership revision
  selection, and no validated real fundamental credentials, points/entitlements or historical
  coverage. Corrected Tushare rows have no accepted revision-chain profile, and large-scale
  fundamental partitioning is not implemented. In particular, source-asserted snapshots and
  dictionary profiles do not prove a complete economic metric universe. The event contracts
  and local replay path likewise prove neither live ingestion nor historical population
  coverage and provide no execution authority.

**Exit:** membership fails closed on current-only, unavailable, ambiguous or incomplete
evidence and replays its immutable Silver artifact exactly. Fundamental histories validate
full identities and source-asserted atomic revision bundles. The offline connectability slice
now binds exact Tushare Bronze, the canonical external dictionary/profile, original-only
normalization and exact Silver through a replay attestation; supplied-scope completeness remains
explicitly non-attested and makes no history-coverage claim. Raw inspection may return all
provided facts, but a feature-facing query must pass explicit or profile-required metrics and
fail when one is absent. Event corrections are immutable, date-only disclosures obey the
Shanghai next-day availability boundary, corporate revisions resolve atomically, and exact
manifest-pinned Silver replays offline. The historical input snapshot now binds and replays
the exact eleven-root P1/P2/P3 closure, uses one system-as-of cutoff, records selected-row
hashes/counts, publishes immutable content-addressed JSON and preserves corrections through
`supersedes_snapshot_id`. The full Week 4/P3 exit remains open until live
credentials/points/entitlements and real historical collection coverage pass,
corrected-statement evidence is modeled and event acquisition/coverage is accepted.
Execution-sensitive corporate-action accounting remains a separate P6 gate.

### Week 5 — Market Regime Engine

- Create index trend, breadth, liquidity, volatility and style components.
- Define five regime labels and exposure bands.
- Add component attribution and confidence based on agreement/data quality.
- Test regime persistence and transition frequency.

**Exit:** daily regime output is interpretable and stable; thresholds are versioned.

**P4 v1 boundary:** the supported entrypoint derives its universe, date range and four market
heads from one storage-replayed P3 decision-input snapshot. It implements 20/60/120-session
trend, breadth, 5/20-session liquidity, realized stress and size-style agreement with complete
component/formula attribution, threshold hysteresis and immediate hard-stress overrides. The
external-risk family is explicitly unavailable and reweighted rather than zero-imputed.
Historical observations currently reuse the decision-date universe because daily historical
universe snapshots are not yet available. The P3 calendar projection also does not attest the
full historical open-session sequence, so horizons mean the last N observed market dates and
expose their actual bounds. Consequently every v1 result is `DEGRADED` and is a
research diagnostic, not an executable exposure instruction.

### Week 6 — Sector Rotation and Stock Discovery

- Rank industries by multi-horizon relative strength, breadth and turnover.
- Label industry stage: emerging, advancing, extended, weakening, declining.
- Apply stock tradability and quality filters.
- Implement structural-low and stock-opportunity scores.

**Exit:** a full-market funnel produces exclusion reasons, top sectors and top candidates for any historical date.

**P4 sector v1 boundary:** the sector leaderboard resolves effective-dated CITIC membership for
each observation date and ranks industries by 20/60/120-session relative strength, breadth,
amount/turnover and trend quality. Earnings momentum, valuation and catalyst families remain
explicitly unavailable until a storage-attested feature artifact exists. Scores expose raw
metrics, configured/effective weights and contributions; deterministic ties use score,
confidence and industry code. The same current-universe and historical-calendar limitations
force `DEGRADED` and the
output has no order or execution authority. Stock filtering and ranking are the separate P5
portion of this week.

**P5 stock-discovery v1 boundary:** the supported entrypoint consumes one storage-attested P3
decision-input snapshot together with its exact content-addressed P4 baseline. Every symbol in
the decision-date expected universe receives a canonical candidate record, including all hard
filter exclusions. Eligible names are ranked by 20/60/120-observed-date market/sector relative
strength, trend repair, volume quality and structural-low evidence; fundamental quality,
valuation and catalyst families remain explicitly `UNAVAILABLE` until a separately
storage-attested feature artifact exists, so their weights are set to zero and the mandatory
families are renormalized. Falling-knife triggers can veto a name and cap its score rather than
rewarding low price alone. Ties use score, confidence and symbol, producing deterministic full,
top-30 and top-10 ranking prefixes. Typed raw diagnostics make listing, activity, liquidity,
latest-field presence, eligibility quality and falling-knife evidence independently
reconstructible. The contract binds the candidate trade date to the Shanghai date of the P3
decision timestamp and reconstructs quality, warnings, exclusions and ranking after
deserialization.

The observed-date history is not a historically attested exchange-session sequence. Suspension
evidence describes only the latest observed market date, while upcoming execution-session,
corporate-action and price-limit clearance remain unverified by the P3 v1 source boundary.
Together with decision-date-universe historical reuse, these limitations force every P5 v1
result to `DEGRADED`, research-priority-only semantics with no recommendation, order or
execution authority.

### Week 7 — Realistic backtest engine

- Implement signal-at-close / next-session-open execution convention.
- Track T+1 sellable inventory by acquisition date.
- Version board-specific price limits and reject impossible fills.
- Add suspensions, lot size, fees, slippage and delisting/corporate actions.

**Exit:** unit scenarios prove the simulator does not buy/sell unavailable shares or fill through one-price limits.

The P6 v1 mechanics exit is implemented offline. The pure simulator uses an exact exchange
calendar chain for next-open scheduling, releases acquired inventory only on the next open
session, resolves raw effective-dated rule/event histories from `bar.pre_close`, distinguishes
unknown negative suspension coverage from a clear day, and never clips a modeled price back
inside a bar or legal price band. Effective fee schedules are PIT-resolved independently of
the mechanics policy; capacity and slippage use evidence from the exact prior open and every
positive fill requires a dedicated opening-call-auction observation window wholly within the
30 minutes before the official open, a declared source reference/content digest, an executable
price envelope and side-specific buy/sell liquidity. An explicit replay cutoff excludes later
data versions, and every supplied open session must have closed by that cutoff. Actual fill
notional respects the participation cap; each fill applies one cash-quantum-aligned settlement
delta consistently to cash and book cost or proceeds. Raw capacity remains a whole-share ceiling
until side-specific lot policy is applied, preserving legal full-position odd-lot sells without
relaxing ordinary whole-lot orders. The full request binds signal-batch source provenance,
including an empty batch. The result binds that request and its knowledge cutoff, while final
portfolio `state_as_of` equals the exact official close of the last replayed session. The
vectorized research adapter
validates an exact table schema and delegates every fill to the same simulator.
Synthetic acceptance covers T+1, weekends, suspension, one-price and adverse-limit opens,
zero-volume and missing-opening-evidence rejection, stale prior marks for zero-volume holdings,
lot/cash/capacity partials, arbitrary cash quantum, fee/slippage and NAV accounting, stale
full-day-suspension marks, unsupported held-position raw `pre_close` discontinuities, replay cutoffs,
ambient-Decimal-context independence, bounded numeric domains including aggregate positions,
minimum-price enforcement on
no-limit sessions, content-integrity hashes and deterministic ordering. These hashes are
deterministic identities, not trusted signatures or independent proof of source acceptance.

The operational exit remains open for real historical promotion. P3 v1 is a single-cutoff
snapshot with fixed unattested history coverage and no bound market-rule/security-event roots;
its corporate-action terms cannot mutate cash, cost or inventory. P6 therefore emits only
`SYNTHETIC_VALIDATED` for closed fixtures and forces real-data v1 output to
`RESEARCH_ONLY_DEGRADED` with no execution authority. A longitudinal input manifest,
official historical rule/event acceptance, independently reconciled corporate-action
accounting, Gold persistence, externally pinned accepted manifests/source verification and live
historical-coverage validation are later gates.

### Week 8 — Strategy validation before complex ML

- Backtest regime exposure, sector ranking and stock score separately.
- Run decile monotonicity, turnover, cost and regime stability tests.
- Remove unstable/redundant features rather than adding more.
- Freeze `score_v0` only if sample-out evidence is acceptable.

**Exit:** each score family has an evidence card: hypothesis, data, OOS result, failure cases and promotion decision.

### Week 9 — Forecast V1

- Build 3/5/10/20-official-trading-session excess-return plus strict endpoint upside/downside
  event labels. Store feature `decision_time`/`as_of_date` separately from label
  `available_at`; a label is never `AVAILABLE` before the last required stock and benchmark
  observation is available.
- Require explicit, independent stock and benchmark return series over the same official open
  sessions. The current research default is `equal_weight_effective_universe_daily.v1`, not
  CSI data; it remains blocked by unattested historical effective-universe coverage and cannot
  be presented as an independent market-index benchmark.
- Group all symbols from one signal session together. Build chronological expanding
  train/calibration-fit/calibration-select/test folds, purge every earlier observation whose
  forward label overlaps a later block, apply a trading-session embargo at all three boundaries
  and freeze the test block.
- Train regularized Logistic probability and Ridge continuous-return/ranking baselines inside
  train-only standardization adapters. Load deterministic LightGBM lazily from the optional
  `ml` extra and treat it only as a challenger.
- Fit Platt or sufficiently supported isotonic calibration from the calibration block only;
  neither the calibration block nor the frozen test block may tune the estimator.
- Produce canonical content-addressed feature/label/fold/model/calibration contracts, a
  reconstructable OOS metric/promotion assessment and immutable local JSON research artifacts.
  Gold publication and a mutable serving/champion registry remain deferred. Report Logistic
  event Brier/log-loss/ECE/precision@K separately from Ridge expected-return rank IC and assumed
  round-trip-cost long top-K evidence; later promotion additionally requires a separate P6
  cost-aware run, whose absence keeps `statistical_eligible=false`.
- Freeze v1 defaults in config: endpoint excess thresholds are ±1.0/1.5/2.5/4.0% by horizon;
  feature decisions are exactly 08:30 Asia/Shanghai with a strictly prior `as_of_date`, and
  regular-session return observations close at exactly 15:00 Asia/Shanghai;
  train/calibration/test windows are at least 960/120/60 sessions with 20-session embargo and
  60-session step; calibration splits 50/50 into fit/select; minimum rows are 2,000/400/400.
  The numerical research gate requires four folds, 1,600 OOS rows, 90% label coverage,
  `0.001` improvement in both Brier and log loss, ECE ≤ `0.08`, 75% winning folds, no fold
  contributing over 50% of improvement and non-negative top-30 excess after an assumed 20 bp
  round trip. LightGBM must additionally show positive Brier improvement over the linear
  baseline. None of these results can bypass the real-source or P6 cost-aware blockers.

**Exit:** synthetic fixtures may validate deterministic mechanics only. Every P3/P5 real-input
run and every Forecast V1 model remains `RESEARCH_ONLY_DEGRADED`/disabled for policy use; P8 is
rules-only and consumes no forecast output.

### Week 10 — Portfolio and action policy

- Add manual/imported positions and cash ledger.
- Compute sector, style, volatility, correlation-cluster and drawdown exposures.
- Convert only deterministic P4/P5 scores and data quality into desired risk contribution;
  Forecast V1 has no P8 input edge.
- Apply hard caps and action hysteresis to reduce churn.

**Exit:** every proposed add/reduce can be traced through regime, stock evidence, portfolio fit and limit checks.

The implemented `portfolio-policy.v1` compiles every threshold into an immutable Decimal
policy and derives trailing volatility, downside volatility, drawdown and positive-correlation
connected components from the exact pre-cutoff adjusted-return batch. Under-observed symbols
share one `UNRESOLVED_CORRELATION` cluster so missing pair evidence cannot evade the cluster
cap. Manual/imported/P6-replay holdings are wrapped in a content-addressed snapshot that
reconciles cash, lots, exact 15:00 prior-close marks and a recomputable end-of-session-flow NAV
history. Future lots are rejected; incomplete, short or gapped NAV coverage invokes the
configured conservative exposure multiplier. Risk and final decision objects carry an
in-process factory seal in addition to their public content identity. The sizing path is shrink-only:
regime band → drawdown/quality reduction → inverse-risk score → liquidity/single/issuer/sector/
cluster limits → conservative weighted-risk limit. Lower/base/upper are three jointly feasible
vectors; unused capacity stays in cash.

The action state machine keeps `desired_action` separate from execution feasibility, prioritizes
EXIT/REDUCE before ADD under the 20% gross-turnover limit and uses exact inventory lots for
known T+1 capacity. Current/sellable weights are not rounded away, and planned additions are
revalidated against the sell-only intermediate portfolio so a blocked reduction cannot create
or worsen cash, concentration, liquidity, exposure or risk violations. It never consumes
next-open outcomes or turns an action into a P6 order.
All present results remain `RESEARCH_ONLY_DEGRADED`, non-actionable and non-execution-authorized;
P9 owns persistence, reporting and the control-plane boundary for future paper-run evidence,
not proof that such evidence has already been collected.

### Week 11 — Daily orchestration and paper journal

- The P9 engineering slice is implemented around one immutable, already-published
  `decision-input-snapshot.v1`; it does not claim live eleven-source acquisition. One request
  binds the full portfolio ledger, classifications, overlays, prior actions, focus symbols,
  requested core state and optional-model status, then reruns P3 → P4 → P5 → risk → P8
  offline. Core session age is derived from the replayed market heads and pinned official
  calendar rather than accepted from the caller.
- `daily-run` publishes canonical `request.json`, optional `decision.json`, `report.json` and
  `report.md`, then writes `daily-decision-manifest.v1` last. A critical failure publishes a
  RED report with no partial/fabricated decision; an exact rerun loads the existing immutable
  bundle instead of duplicating state.
- `replay-run` makes zero network calls, verifies every child hash and canonical byte stream,
  rebuilds the factory-sealed P3-to-P8 chain and requires the decision, report and lineage IDs
  to reproduce exactly. A RED replay must reproduce the same failed stage/category and report
  bytes; a merely hash-consistent failure artifact is rejected.
- PostgreSQL schema `state` tracks daily operations in `daily_runs`, `daily_job_attempts`,
  `daily_decision_registry` and `paper_decision_reviews`. Analytical results remain in
  immutable artifacts. Eight stage summaries stay in the report, while
  the attempt table contains only actual non-zero attempts and only the publication attempt
  references the final manifest.
- The versioned eight-stage Asia/Shanghai schedule is rendered from an explicit civil EOD date
  by `daily-schedule`. The renderer does not infer official trading sessions and does not
  install, inspect or mutate launchd, cron or another operating-system scheduler.
  `daily-operations.v1` renders `eod-ingest` 15:30–17:30,
  `normalize-and-validate` 18:00–20:00, `build-features` 20:00–23:00,
  `train-or-score` 23:00–02:00, `premarket-context-and-ledger` 06:00–08:25,
  `portfolio-and-policy` 08:30–08:40, `publish-report` 08:40–09:00 and the
  close-time `decision-review` checkpoint 15:00–15:30; stages after the cross-midnight window
  fall on the following civil date.
- The bounded retry primitive retries only explicitly classified `UPSTREAM_TRANSIENT`
  failures. `INVALID_REQUEST`, `INTEGRITY`, `CRITICAL_INPUT`, `STORAGE` and `CONFIGURATION`
  failures stop rather than being implicitly retried. The pinned offline v1 runner has no
  retryable provider call and does not pretend that the primitive was exercised.
- P7 is optional status context only: `CURRENT`, `STALE`, `DISABLED` or `FAILED` is retained as
  a warning but no P7 operation executes and no state enters P8. `train-or-score` is
  `DISABLED/0` on a completed path, or `BLOCKED/0` when an earlier failure terminates the causal
  chain. A current-core completed run remains AMBER. Every decision remains rules-only,
  `RESEARCH_ONLY_DEGRADED`, `actionable=false` and `execution_authorized=false`.
- A new `LIVE_PAPER` request is bound to its Shanghai operating date, 08:30–08:40 policy
  window and an open session in the pinned calendar. It still consumes pinned P3 inputs and
  explicitly warns that live ingestion is not implemented.
- The review checkpoint remains `UNASSESSED_P6_CLOCK_MISMATCH`. P8's 08:30 decision cannot be
  scored as though it were a P6 `close signal → next open` fill, so the schema reserves an
  independent paper-review table but P9 does not populate it with fabricated realized outcomes
  or alter the immutable original report.

**Engineering status:** the P9 implementation boundary and fixture-backed idempotency,
degradation, immutable publication and replay criteria are complete. This is not production or
paper-run evidence.

**Rollout exit (outstanding):** complete five consecutive trading-day dry runs without manual
code edits. No such five-day sequence is fabricated or claimed by the engineering tests; the
later 20-trading-day acceptance window also remains outstanding.

### Week 12 — Event intelligence and compact interface

- P10's offline evidence foundation is implemented: exact P3 document/body binding, separately
  attested local retention, strict externally produced extraction records with prompt/model/time
  provenance, exact-quote/entity validation, immutable Parquet event rows and Markdown cards,
  optional same-P3 P9 linkage, and zero-network deterministic replay. It is a sidecar only and
  cannot mutate the P9 report or supply P8 weights.
- The original v1 trace accepts UTF-8 `text/plain`; a separate `event-text.v1` contract supports
  pinned PDF parsing with original/derived hashes, page spans and an actual parsing clock.
  Replay re-extracts original bytes; encrypted/image-only PDFs and HTML/OCR remain unsupported.
  Missing, unsupported, future and stale evidence
  remain explicit; absence is not a neutral event score or proof of market-wide completeness.
  External model/prompt declarations and labels remain unverified. The CLI uses actual retention
  and recording clocks, so later imports cannot be backdated into a historical decision.
- Explicit DeepSeek transport supports one bounded opt-in call, strict JSON/quote validation,
  retained request/response bytes and offline-verifiable local invocation receipts. Credentials
  stay in the environment or owner-only ignored `.env.local`, never in artifacts. Synthetic
  connectivity acceptance is not real-announcement quality or licensed data-source acceptance.
- **P10 exit remains open:** documented/licensed live acquisition,
  evaluated semantic/entity accuracy, event lifecycle handling
  and leakage-controlled out-of-sample incremental-value evidence are not delivered by this slice.
  Fixture-backed quote/replay validation does not close these acceptance items.
- Add exchange/CNINFO announcement metadata and optional LLM structured extraction.
- Read-only FastAPI endpoints over persisted snapshots are implemented, with bounded history,
  exact-report JSON download, local-host/same-origin restrictions and no GET-time evaluation.
- A compact same-origin static dashboard implements Market, Sector, Candidates, Portfolio and
  History, including empty/error states and research-only warnings. It deliberately postpones
  a separate Next.js runtime. Live data coverage and paper-run acceptance remain separate gates.
- Review the paper-run days accumulated so far and prioritize fixes; do not waive the full acceptance window.

**Exit:** UI never recalculates truth; it only renders versioned decision snapshots.

### Post-build acceptance — minimum four trading weeks

- Continue the paper journal until at least 20 consecutive trading days have completed.
- Treat any RED day, snapshot replay mismatch, manual code edit or missed required run as a reset
  or an explicitly adjudicated exception.
- Review timeliness, data-quality degradations, abstentions, turnover, costs, drawdown and every
  proposed action versus its recorded evidence and subsequent feasible outcome.

**Exit:** the rule-based MVP may be considered for personal decision support only after this gate;
ML forecasts still require their separate promotion evidence.

## 6. MVP, V1 and V2

### MVP — Useful and testable

- P0–P6, P8 and P9 rule-based path;
- full-market EOD data and PIT-safe basics;
- market/sector/stock deterministic scores;
- realistic backtest;
- portfolio risk and action policy;
- CLI + JSON/Markdown report;
- at least 20 trading days of paper-run logs before reliance.

Forecast ML is a disabled research challenger in MVP. A synthetic pass is not a model
promotion, and P8 remains rules-only even when P7 research artifacts exist.

### V1 — Better probability and evidence

- independently promoted, calibrated Logistic with an optional LightGBM challenger; Ridge
  remains a continuous-return/ranking baseline rather than a probability;
- PIT fundamentals and event features at reliable coverage;
- announcement/news evidence extraction;
- read-only API and compact dashboard;
- drift, calibration and decision-quality monitoring;
- reproducible model registry.

### V2 — Scale and optional paid data

- richer iFinD or other licensed data after schema/rights acceptance;
- concept/theme membership histories;
- more advanced rankers and regime-adaptive ensembles;
- evaluate managed backups and shared PostgreSQL hosting if multiple devices or writers require them.
- optional paper-broker connector behind an explicit safety boundary.

Real-time automated execution remains a separate product decision, not an automatic V2 outcome.

## 7. Daily Operating Schedule

The table describes the target operating schedule in Asia/Shanghai. The current
`daily-schedule` command renders the windows only. The offline `daily-run` starts from
published P3 inputs, disables P7 scoring and leaves performance review unassessed.

| Window | Job | Output | Failure policy |
|---|---|---|---|
| 15:30–17:30 | `eod-ingest` | T-day market, valuation, adjustment, suspension, calendar data | retry boundedly; never promote partial canonical batch without status |
| 18:00–20:00 | `normalize-and-validate` | silver tables, reconciliation, data-health manifest | failed datasets retain previous accepted version and are marked stale |
| 20:00–23:00 | `build-features` | market/sector/stock gold features | feature set fails closed if required inputs are incomplete |
| 23:00–02:00 | `train-or-score` | scheduled model refresh or daily predictions | scoring may use last promoted model; training failure must not block rules path |
| 06:00–08:25 | `premarket-context-and-ledger` | global context plus attested positions/cash | optional context degrades independently; stale ledger blocks policy calculation |
| 08:30–08:40 | `portfolio-and-policy` | risk, target envelope and actions at the configured cutoff | clock mismatch or stale critical evidence fails closed |
| 08:40–09:00 | `publish-report` | immutable snapshot, JSON and Markdown report | report displays exact freshness and disabled modules |
| after close | `decision-review` | realized return, fill feasibility, calibration and journal | never back-edit original decision snapshot |

## 8. Testing Strategy

### Unit Tests

- symbol and board normalization;
- exact adjacent-bar factor-adjusted returns, rounding and overflow failure;
- PIT timestamp eligibility;
- Shanghai-date industry-membership resolution, unavailable-effective-row failure and exact
  taxonomy code/name joins;
- source-asserted statement revision boundary selection, prior-revision retention before
  availability, atomic bundle switching and missing-expected-metric failure;
- raw fundamental inspection without `expected_metrics` makes no metric-completeness claim,
  while feature/ratio/growth queries use an explicit required set or exact dictionary profile;
- exact Tushare metric-dictionary resource hash/fingerprint and company-type profile binding;
- original-only Tushare statement normalization, corrected-row rejection and date-only
  publication mapping to conservative Shanghai availability;
- supplied-scope completeness binds record/scope fingerprints, returns only
  `complete_supplied_scope|incomplete_supplied_scope`, and fixes every history/artifact claim
  flag to false;
- event resolvers enforce both announcement/publication and availability cutoffs, switch
  corporate revisions atomically, preserve cancellation, and filter nested announcement-status
  evidence by its own PIT clocks;
- score transformations and weight sums;
- position caps and action state machine;
- T+1 inventory and price-limit fill rules.

### Data Contract Tests

- primary key uniqueness;
- expected schema and units;
- calendar coverage;
- OHLC invariants;
- nonnegative volume/amount;
- adjustment-factor continuity;
- provider cross-check tolerances;
- effective-date interval non-overlap;
- half-open list/delist and status-boundary behavior;
- current identity observations cannot enter historical membership;
- taxonomy nodes cannot substitute for effective-dated industry membership;
- taxonomy-node PIT event date equals `effective_from` in Shanghai and source updates never
  postdate availability;
- industry-membership keys include taxonomy version and level; intervals are half-open, and
  duplicate keys, overlaps, multiple revisions or multiple providers per taxonomy/version are
  RED;
- historical membership requires `historical_effective_interval`, `published_at`, a source
  document, `available_at`, `source_record_id` and `revision_id`;
- fundamental statement identity includes scope, filing type, period basis and both period
  bounds; v1 accepts only balance, income and cash-flow statements;
- fundamental facts and Arrow v1 require opaque `source_company_type`; every revision bundle
  agrees on it and completeness rejects a mismatch with `profile.comp_type`;
- fundamental revisions are contiguous, evidence-backed full-statement snapshots with one
  provider and nondecreasing publication/availability times; fact keys include the opaque
  revision ID and never collapse restatements;
- `full_statement_snapshot` remains a source assertion rather than proof of the metric universe;
  dictionary completeness proves only one exact company-type profile, with extra facts allowed;
- the canonical external dictionary binds every accepted source projection, mapping,
  unit/currency/scale and required set to its version, semantic fingerprint and exact bytes;
- fundamental values reject float, non-finite Decimal, implicit rounding and invalid
  unit/currency combinations; a metric's unit semantics cannot drift within one statement
  type;
- fundamental Silver uses exact `decimal128(38,12)` and rejects the whole batch when the
  original Decimal scale (including trailing zeros) or integer width exceeds the declared
  boundary;
- corporate-action chains are contiguous and source-backed; authority, document
  ID/reference/hash/media/size and announcement-clock evidence cannot drift or conflict, and
  correction, status, cancellation and reinstatement transitions fail closed when their
  declared semantics are violated;
- announcement corrections and status observations remain immutable related evidence rather
  than overwrites or tombstones;
- `decision-input-snapshot.v1` contains exactly eleven required dataset roots and the exact
  eight-state module profile; missing, duplicate, extra, unordered, mutable-latest or escaping
  references fail closed;
- every projection shares the snapshot UTC cutoff, binds a canonical scope plus closed
  reader/resolver versions and reproduces its selected-row count/content hash; future artifacts,
  future Shanghai range ends and cross-family scope disagreement fail closed;
- snapshot integrity cannot erase degraded readiness, expected-universe warnings or the fixed
  `HISTORY_COVERAGE_UNATTESTED` boundary; no future `available_at` enters a projection.

### Integration Tests

- provider fixture → strict normalizer → versioned Silver + registry;
- validated industry-membership records → content-addressed Silver manifest → byte-verified,
  model-reconstructed and fully revalidated replay;
- generic membership publication recomputes official domain quality and binds provider/run
  lineage before writing. Replay validation must succeed before the PostgreSQL registry advances.
- validated fundamental records → exact-schema immutable Silver manifest → byte/schema/content
  verification → strict model reconstruction → full domain/quality/provider/run replay;
- generic fundamental publication rejects shadow specs, forged quality, undeclared providers
  and ingestion runs before writing; registry replays the official domain artifact before its
  state-changing transaction;
- injected Tushare statement fixture → exact Bronze manifest → hash-pinned dictionary artifact
  → original-only normalizer/profile completeness → exact Silver → content-addressed replay
  attestation → offline structural re-derivation;
- `end_type` changes only provider-native row identity; filing/quarter semantics continue to
  derive solely from canonical `end_date`;
- validated corporate-action and announcement histories → exact-schema immutable Silver →
  externally hash-pinned load → strict typed/domain replay → registered-domain admission;
- exact eleven roots + expected-universe reference → closed system-as-of projections →
  deterministic content-addressed decision-input snapshot → immutable publish/load and
  pre-transaction registry replay; tampered bytes, source refs, scopes or projection hashes do
  not advance state;
- live provider acquisition in an opt-in, credential-aware suite separate from unit tests;
- accepted Silver → later Gold/model/policy output once downstream phases exist; the P3 input
  snapshot itself contains no model or policy output;
- interrupted run and idempotent retry;
- model-disabled rules-only report;
- stale optional provider and healthy core provider;
- complete historical replay.

### Regression Tests

- fixed small A-share fixture with known scores/actions;
- snapshot hash stability;
- backtest execution scenarios;
- previous production model and policy output comparison.

## 9. Promotion Gates

A feature, score or model cannot enter the daily policy merely because it exists.

### Feature family gate

- economic/behavioral hypothesis documented;
- PIT implementation reviewed;
- cross-sectional monotonicity or conditional usefulness tested;
- stable across multiple periods and market regimes;
- turnover/cost impact acceptable;
- missingness and provider dependency understood.

### Forecast model gate

- feature `decision_time`/`as_of_date` and label `available_at` are distinct and bounded;
  3/5/10/20-session labels
  mature only through an official exchange-calendar chain and independent stock/benchmark
  observations;
- all symbols from one signal session remain in one chronological block; only expanding
  purged train/calibration-fit/calibration-select/test plans are accepted, with overlap purge,
  an official-session embargo at every boundary and an untouched final test block;
- estimator parameters are versioned inputs and preprocessing fits on train only; Platt and
  optional isotonic fit on calibration-fit, are compared on calibration-select and are then
  refit only on the combined calibration block; Ridge output is never a probability;
- Logistic and LightGBM are compared with the training-fold naive/base-rate probability using
  untouched OOS-row Brier score and log loss; ECE/reliability evidence is reported but never used
  as the sole promotion statistic;
- event precision@K, Ridge-score daily cross-sectional rank IC, Ridge-ranked realized net
  excess return, turnover and P6 executable cost/fill evidence are reported; downside-event
  probability is not treated as a positive-return long rank, and no single fold or short bull
  period may drive the conclusion;
- source/feature/label/split/model/calibration/promotion identities are canonical and
  content-addressed; any experiment/OOS report published to the local research store binds its
  exact payload and code/config/data/model/library versions; pickle/joblib is never loaded;
- feature, prediction and calibration drift are monitored, but drift alone neither retrains
  nor promotes a model;
- `equal_weight_effective_universe_daily.v1` stays research-only while historical-universe
  survivorship safety is unattested; it is not evidence that an official CSI benchmark feed
  exists;
- every current real-input/model outcome remains disabled and synthetic validation confers no
  recommendation, target-weight, order or execution authority. P8 is rules-only.

### Decision-policy gate

- all hard risk constraints pass;
- action hysteresis prevents unnecessary daily flipping;
- costs and failed fills included;
- paper-run log has sufficient observations;
- owner explicitly accepts the new policy version.

## 10. Observability and Failure Degradation

Local runtime diagnostics are available independently of data acquisition: `runtime-check`
and `GET /api/ready` verify directory access and PostgreSQL state-schema metadata without
changing state. `GET /api/health` checks only process liveness. Fixed failure codes distinguish
missing initialization, legacy migration, invalid locator, unavailable database and unverified
schema. Readiness never promotes data/models or grants trading authority; both investment and
data readiness remain explicitly unassessed. No external monitoring or scheduler is installed.
The five-view browser displays these results with check times and fixed recovery hints. A
manual refresh clears the preceding result; network/timeout/contract failures show an
unconfirmed state. Runtime checks are independent of persisted-snapshot loading.

Each job writes a structured run record containing:

- `run_id`, code commit, config hash and dataset versions;
- start/end time and status;
- provider request counts and latency;
- expected/received/accepted/rejected rows;
- freshness and missingness;
- warnings and failure category;
- upstream/downstream version lineage;
- output manifest and checksum.

Degradation levels:

| Level | Meaning | Decision behavior |
|---|---|---|
| `GREEN` | reserved for a later evidence-backed P7/operational path; unreachable in pinned-only P9 v1 | never fabricated from a caller-declared optional state |
| `AMBER` | calendar-derived core age is within the canonical budget; P7 is not executed | complete report with explicit warning; P7 never feeds P8 |
| `ORANGE` | calendar-derived age is above canonical but within fallback, with explicit `STALE_ACCEPTED` | degraded report; all actions remain non-actionable |
| `RED` | critical input, integrity or freshness contract failed | publish failure report with no decision or action |

Operational health is not investment readiness. A future GREEN would not override P4/P5/P8's
`RESEARCH_ONLY_DEGRADED` boundary, and no level authorizes execution. The P9 runner does not
silently substitute current provider heads for its exact P3 manifest.

## 11. Risk Register

| Risk | Probability | Impact | Control |
|---|---:|---:|---|
| Free/public provider schema or endpoint changes | High | High | narrow adapters, fixtures, schema hashes, primary/fallback, cached accepted data |
| Incomplete full-market daily batch | Medium | High | expected-universe check, atomic promotion, explicit degraded status |
| Survivorship/look-ahead leakage | Medium | Critical | effective-dated master, `available_at`, historical membership, dedicated leakage tests |
| Adjustment and corporate-action errors | Medium | High | unadjusted canonical prices + explicit factor tables + cross-provider checks |
| Overfitting score weights/models | High | High | small hypothesis set, nested walk-forward, frozen test periods, promotion gates |
| A-share execution assumptions too optimistic | High | High | T+1, limit, suspension, lot, fees, slippage and no-fill simulator |
| News/LLM hallucination or timestamp leakage | Medium | High | structured extraction, source/hash/time, deterministic policy veto |
| Portfolio overconcentration | Medium | High | sector/cluster/single-name caps and drawdown de-risking |
| Excessive architecture/governance burden | High | Medium | one-page RFCs, issue acceptance criteria, no goal-number code, no audit duplication |
| Maintenance cost exceeds personal value | Medium | High | local-first monolith, few dependencies, CLI before UI, delete unused modules |
| User over-trusts model probabilities | Medium | Critical | calibration display, uncertainty, invalidation, paper journal, no auto-execution |

## 12. Definition of Done for the First Release

The first release is done only when:

1. `main` passes CI from a clean clone;
2. a single command creates a historical decision snapshot;
3. the snapshot contains code/config/data/model/policy versions and checksums;
4. security universe, industry membership and fundamentals are correct as of that time;
5. market, sector, stock and portfolio components are independently inspectable;
6. A-share execution constraints materially affect backtest fills;
7. data/model failures degrade transparently;
8. no secret, paid raw payload, local DB or lake file is committed;
9. at least 20 consecutive trading-day paper reports are archived locally;
10. post-run review compares decisions with realized outcomes without altering history.

## 13. Features We Should Refuse to Build Now

- a beautiful 20+ page dashboard before the data contract works;
- hundreds of technical indicators with no hypothesis;
- exact next-day closing-price prediction;
- automatic factor mining or agent-generated factors;
- LLM-generated buy/sell weights;
- intraday streaming architecture without a licensed reliable feed;
- DQN/RL trained on a small historical panel;
- unconstrained mean-variance optimization on noisy expected returns;
- database clusters or cloud deployment for a single local user;
- direct copy of old `goal*`, audit, governance and workflow-preservation code.

The correct order is **data truth → realistic evaluation → simple decision rules → calibrated ML → portfolio policy → daily operations → interface**.
