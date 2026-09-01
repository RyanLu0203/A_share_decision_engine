# A Share Decision Engine — Project Construction Plan

**Status:** approved baseline for implementation  
**Date:** 2026-09-01  
**Product type:** single-user, local-first, EOD + premarket decision-support system

## 1. Executive Decision

新项目采用独立仓库构建，旧仓库 `A_share_premarket_core` 冻结为研究与数据治理档案。新仓库不做“旧系统换皮”，而是围绕每天真实使用的决策闭环重建：

```text
可信数据 → 市场状态 → 行业机会 → 个股候选 → 概率预测
      → 组合适配 → 仓位与行动 → 盘前报告 → 事后验证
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
- 申万行业与可治理主题板块轮动；
- 全市场 Stock Screener 与 Structural Low 识别；
- 3/5/10/20 个交易日方向、超额收益和下行风险概率；
- 持仓、现金、成本、行业暴露、相关性、集中度和回撤分析；
- 透明仓位规则和 `ADD/HOLD/REDUCE/EXIT/WATCH/AVOID` 行动；
- A 股约束下的回测、walk-forward 和概率校准；
- EOD、夜间和盘前三段式调度；
- JSON/Markdown 报告，后续接 FastAPI/Next.js。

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

```text
┌─────────────────────────────────────────────────────────────┐
│ Provider Adapters                                           │
│ Tushare / AKShare / BaoStock / Exchange-CNINFO / Global     │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Data Platform                                                │
│ Bronze → Normalize → PIT/Quality/Reconcile → Silver          │
│                     → Features/Labels/Models → Gold           │
│                     → Immutable Decision Snapshot             │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Decision Intelligence                                        │
│ Regime → Sector → Discovery → Forecast → Portfolio → Policy  │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Backtest / Evaluation / Monitoring                           │
│ A-share simulator, walk-forward, calibration, drift, journal │
└──────────────────────────────┬──────────────────────────────┘
                               ↓
┌─────────────────────────────────────────────────────────────┐
│ Interfaces                                                   │
│ CLI + Reports → FastAPI → compact Next.js dashboard          │
└─────────────────────────────────────────────────────────────┘
```

### 3.1 Module Responsibilities

| Module | Responsibility | Must not do |
|---|---|---|
| `data/providers` | Fetch provider-native payloads and health metadata | Emit provider DataFrames into decision code |
| `data/schemas` | Canonical field, unit and PIT contracts | Contain strategy logic |
| `data/ingestion` | Incremental jobs, watermarks, retries, staging | Silently accept partial or duplicate batches |
| `data/quality` | Completeness, uniqueness, range, freshness, reconciliation | Repair missing financial facts by fabrication |
| `storage` | Parquet datasets, manifests, checksums, SQLite state | Store secrets or paid raw payloads in Git |
| `features` | Deterministic, versioned feature computation | Use forward returns in feature rows |
| `decision/regime` | Market state and exposure range | Select individual stocks |
| `decision/sector` | Industry ranking and cycle-stage labels | Ignore market regime |
| `decision/discovery` | Tradable universe, stock scores, candidate funnel | Produce target weight alone |
| `decision/forecast` | Calibrated probabilities and uncertainty | Override hard risk vetoes |
| `decision/portfolio` | Risk exposure, sizing envelope and portfolio fit | Place orders |
| `decision/policy` | Convert evidence into actions with reasons | Hide thresholds or invalidation conditions |
| `backtest` | Simulate A-share feasibility and evaluate policy | Assume every signal is fillable |
| `reporting` | Snapshot and human-readable output | Fetch providers during report reads |

## 4. Milestone Plan

Estimates assume one primary developer assisted by coding agents. “Workday” means focused development day, not calendar day.

| Phase | Priority | Objective | Main Tasks | Deliverables | Acceptance Criteria | Dependency | Estimate |
|---|---:|---|---|---|---|---|---:|
| **P0 Foundation** | S | Create a small, runnable core | package, config, CLI, local paths, JSON logging, CI, coding conventions, RFCs | installable package; `doctor`; CI | clean clone installs; lint/type/tests pass; no network call in doctor | none | 2–3 days |
| **P1 Reference Data** | S | Define the historical universe correctly | security master, exchange/board, list/delist, name/ST history, trade calendar, industry taxonomy | canonical schemas; adapters; silver tables | historical query never uses today’s membership; calendar reconciles | P0 | 4–6 days |
| **P2 Market Data Lake** | S | Build full-market incremental EOD data | daily bar, daily indicator, adjustment factor, suspension, price-limit/rule table, cross-provider checks | bronze/silver Parquet; watermarks; manifests | idempotent rerun; complete expected universe or explicit degraded status; adjusted-return tests pass | P1 | 5–7 days |
| **P3 PIT Fundamentals & Events** | S | Make non-price data legally usable in backtests | statement periods, announcement dates, revisions, corporate actions, industry membership history, announcement metadata | PIT tables; event records; revision logic | `available_at <= decision_time` enforced; later restatement cannot leak backward | P1–P2 | 6–8 days |
| **P4 Market & Sector Baseline** | S | Deliver the first useful market diagnosis | trend, breadth, liquidity, volatility, style; industry RS/breadth/turnover/stage | regime score; sector leaderboard | historical as-of run works; component scores explain label; exposure band stable under small perturbations | P2 | 5–7 days |
| **P5 Stock Discovery** | S | Scan the full market and surface candidates | tradability/quality filters, relative strength, trend repair, volume quality, structural-low score, stock opportunity score | candidate funnel; top-30 diagnostics; top-10 report | every exclusion has reason; no falling-knife-only low score; ranks reproducible | P2–P4 | 6–8 days |
| **P6 A-share Backtest** | S | Test decisions under executable constraints | T+1 inventory, board/rule-version price limits, suspensions, lot size, fees, slippage, no-fill logic, corporate actions | event-driven daily simulator; vectorized research adapter | synthetic scenarios pass; impossible fills rejected; results include turnover/cost/capacity | P2–P5 | 7–10 days |
| **P7 Forecast V1** | A | Add calibrated predictive probabilities | labels, purged walk-forward, Logistic/Ridge, LightGBM challenger, calibration, feature attribution | model registry; OOS predictions; calibration report | beats naive probability on Brier/log loss or remains disabled; no random split; no in-sample promotion | P3, P5–P6 | 7–10 days |
| **P8 Portfolio & Policy** | S | Convert signals into portfolio-aware actions | risk budget, inverse-vol sizing, sector/cluster caps, drawdown de-risking, confidence mapping, action state machine | portfolio diagnostics; target envelope; actions | weights respect all hard limits; same evidence yields deterministic action; vetoes visible | P4–P7 | 6–8 days |
| **P9 Daily Operations** | S | Run the entire chain every day | EOD refresh, night features/models, premarket global/events update, snapshots, reports, retry/degrade, alerts | one-command daily run; scheduler definitions; run journal | idempotent; partial provider failure produces explicit degraded report; replay hash matches | P1–P8 | 5–7 days |
| **P10 News/LLM Evidence** | A | Add event intelligence without surrendering control | source ingestion, publication time, entity mapping, structured extraction, evidence citations, prompt/version logging | event feature table; evidence cards | LLM cannot write weights; every summary links to source/hash/time; leakage test passes | P3, P9 | 5–8 days |
| **P11 API/UI** | B | Improve use, not alter truth | read-only FastAPI, compact 5-page dashboard, snapshot browser | API schema; dashboard | UI reads only persisted snapshot; no provider calls in GET; no duplicated decision logic | P9 | 7–10 days |

## 5. Twelve-Week Execution Schedule

### Week 1 — Bootstrap and contracts

- Finish P0 package, config, logging, state schema and CI.
- Finalize Data & Storage RFC and Decision Policy RFC.
- Create dataset registry and naming/version conventions.
- Define “decision time”, “available time” and “as-of replay” tests before fetching data.

**Exit:** a clean clone runs `ashare-decision doctor`, tests pass, and architecture decisions are explicit.

### Week 2 — Security master and provider boundary

- Implement `ProviderAdapter` for Tushare, AKShare and BaoStock.
- Build security master with exchange, board, list/delist and status history.
- Build trading calendar with primary/fallback reconciliation.
- Store provider requests and run metadata, never credentials.

**Exit:** query `universe(as_of=historical_date)` returns only securities legally present that day.

### Week 3 — EOD market lake

- Ingest unadjusted daily bar, daily indicators and adjustment factors.
- Add suspension and market-rule effective-date tables.
- Implement atomic staging → validate → promote.
- Add monthly partition compaction and row-level dedup.

**Exit:** full-market daily refresh is idempotent and emits a manifest with row counts, coverage and hashes.

### Week 4 — Fundamentals and industry history

- Add effective-dated industry membership.
- Add PIT financial statement/indicator data using announcement availability.
- Add corporate actions, name changes and revision handling.
- Create snapshot query helpers that enforce `available_at`.

**Exit:** a historical decision snapshot contains no post-decision announcement or current-only industry label.

### Week 5 — Market Regime Engine

- Create index trend, breadth, liquidity, volatility and style components.
- Define five regime labels and exposure bands.
- Add component attribution and confidence based on agreement/data quality.
- Test regime persistence and transition frequency.

**Exit:** daily regime output is interpretable and stable; thresholds are versioned.

### Week 6 — Sector Rotation and Stock Discovery

- Rank industries by multi-horizon relative strength, breadth and turnover.
- Label industry stage: emerging, advancing, extended, weakening, declining.
- Apply stock tradability and quality filters.
- Implement structural-low and stock-opportunity scores.

**Exit:** a full-market funnel produces exclusion reasons, top sectors and top candidates for any historical date.

### Week 7 — Realistic backtest engine

- Implement signal-at-close / next-session-open execution convention.
- Track T+1 sellable inventory by acquisition date.
- Version board-specific price limits and reject impossible fills.
- Add suspensions, lot size, fees, slippage and delisting/corporate actions.

**Exit:** unit scenarios prove the simulator does not buy/sell unavailable shares or fill through one-price limits.

### Week 8 — Strategy validation before complex ML

- Backtest regime exposure, sector ranking and stock score separately.
- Run decile monotonicity, turnover, cost and regime stability tests.
- Remove unstable/redundant features rather than adding more.
- Freeze `score_v0` only if sample-out evidence is acceptable.

**Exit:** each score family has an evidence card: hypothesis, data, OOS result, failure cases and promotion decision.

### Week 9 — Forecast V1

- Build 3/5/10/20D labels and excess-return/downside targets.
- Train regularized logistic baseline using chronological purged folds.
- Train LightGBM challenger.
- Select Platt or isotonic calibration from validation-only data.

**Exit:** calibrated probabilities are stored separately from actions; a model that fails calibration/value tests stays disabled.

### Week 10 — Portfolio and action policy

- Add manual/imported positions and cash ledger.
- Compute sector, style, volatility, correlation-cluster and drawdown exposures.
- Convert score/probability/data quality into desired risk contribution.
- Apply hard caps and action hysteresis to reduce churn.

**Exit:** every proposed add/reduce can be traced through regime, stock evidence, portfolio fit and limit checks.

### Week 11 — Daily orchestration and paper journal

- Implement EOD, nightly and premarket jobs.
- Persist immutable snapshot, decision JSON, Markdown report and run metrics.
- Add stale-data, partial-data and model-disabled banners.
- Start daily paper journal with planned action versus realized outcome.

**Exit:** 5 consecutive trading-day dry run succeeds without manual code edits.

### Week 12 — Event intelligence and compact interface

- Add exchange/CNINFO announcement metadata and optional LLM structured extraction.
- Build read-only FastAPI endpoints over snapshots.
- Build a compact dashboard only for Market, Sector, Candidates, Portfolio and History.
- Review 10–20 paper-run days and prioritize fixes.

**Exit:** UI never recalculates truth; it only renders versioned decision snapshots.

## 6. MVP, V1 and V2

### MVP — Useful and testable

- P0–P6, P8 and P9 rule-based path;
- full-market EOD data and PIT-safe basics;
- market/sector/stock deterministic scores;
- realistic backtest;
- portfolio risk and action policy;
- CLI + JSON/Markdown report;
- at least 20 trading days of paper-run logs before reliance.

Forecast ML is allowed in MVP only as a disabled-by-default challenger until it passes promotion criteria.

### V1 — Better probability and evidence

- calibrated Logistic + LightGBM ensemble;
- PIT fundamentals and event features at reliable coverage;
- announcement/news evidence extraction;
- read-only API and compact dashboard;
- drift, calibration and decision-quality monitoring;
- reproducible model registry.

### V2 — Scale and optional paid data

- richer iFinD or other licensed data after schema/rights acceptance;
- concept/theme membership histories;
- more advanced rankers and regime-adaptive ensembles;
- cloud backup or Postgres if multi-device/multi-user writes become necessary;
- optional paper-broker connector behind an explicit safety boundary.

Real-time automated execution remains a separate product decision, not an automatic V2 outcome.

## 7. Daily Operating Schedule

All times are Asia/Shanghai and must be configurable.

| Window | Job | Output | Failure policy |
|---|---|---|---|
| 15:30–17:30 | `eod-ingest` | T-day market, valuation, adjustment, suspension, calendar data | retry boundedly; never promote partial canonical batch without status |
| 18:00–20:00 | `normalize-and-validate` | silver tables, reconciliation, data-health manifest | failed datasets retain previous accepted version and are marked stale |
| 20:00–23:00 | `build-features` | market/sector/stock gold features | feature set fails closed if required inputs are incomplete |
| 23:00–02:00 | `train-or-score` | scheduled model refresh or daily predictions | scoring may use last promoted model; training failure must not block rules path |
| 06:00–07:30 | `premarket-context` | global market, FX/rates/commodities, announcements/news | optional context can degrade independently |
| 07:30–08:10 | `portfolio-and-policy` | risk, target envelope and actions | stale positions or cash block actionable output |
| 08:10–08:30 | `publish-report` | immutable snapshot, JSON and Markdown report | report displays exact freshness and disabled modules |
| after close | `decision-review` | realized return, fill feasibility, calibration and journal | never back-edit original decision snapshot |

## 8. Testing Strategy

### Unit Tests

- symbol and board normalization;
- adjustment-factor calculations;
- PIT timestamp eligibility;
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
- no future `available_at` in a snapshot.

### Integration Tests

- provider fixture → bronze → silver → gold → snapshot;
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

- chronological, purged walk-forward only;
- compared with naive/base-rate and regularized linear baseline;
- Brier score, log loss and calibration error reported;
- precision@K/rank IC and cost-aware portfolio impact reported;
- no single fold or short bull period drives the result;
- prediction distribution and feature drift monitored;
- model artifact, code version, data snapshot and parameters registered.

### Decision-policy gate

- all hard risk constraints pass;
- action hysteresis prevents unnecessary daily flipping;
- costs and failed fills included;
- paper-run log has sufficient observations;
- owner explicitly accepts the new policy version.

## 10. Observability and Failure Degradation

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
| `GREEN` | core and optional data current | full pipeline |
| `AMBER` | core current; optional context stale | output with explicit reduced confidence |
| `ORANGE` | one core dataset stale but previous accepted snapshot usable | diagnostics only or conservative unchanged action |
| `RED` | portfolio state, calendar, bars or critical PIT contract invalid | no actionable output |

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
