# GitHub Project Benchmark Matrix

**Purpose:** learn architecture patterns without turning this repository into a fork or dependency bundle.  
**Review date:** 2026-09-05

## 1. Evaluation Criteria

A repository is useful to this project only when it helps a **single-user, daily EOD/premarket, A-share decision-support pipeline**. Star count alone is not a reason to adopt it.

Scoring dimensions:

- fit with EOD decision intelligence rather than live execution;
- data abstraction and point-in-time support;
- research/backtest reproducibility;
- portfolio/risk architecture;
- A-share adaptability;
- current maintenance and documentation quality;
- dependency and operational burden;
- ability to use only a small component without surrendering architecture.

## 2. Matrix

| Project | Main strength | What to borrow | What not to borrow | Fit | Decision |
|---|---|---|---|---:|---|
| [Microsoft Qlib](https://github.com/microsoft/qlib) | end-to-end quant research, data handlers, workflows, model/backtest/portfolio chain, PIT concepts | dataset/handler separation, experiment recorder, rolling workflow, model/prediction separation, benchmark protocol | full platform dependency, alpha/factor-first scope, online serving/RL complexity, Qlib binary data as canonical store | 4/5 | **Reference architecture; optional experiment adapter later** |
| [vectorbt](https://github.com/polakowo/vectorbt) | fast vectorized signal research, parameter sweeps and portfolio analytics | rapid score/threshold validation, signal arrays, drawdown/turnover analytics, research notebooks | production truth, event realism for T+1/limit/suspension, unrestricted parameter search | 4/5 | **Optional research tool, never sole validator** |
| [QuantConnect LEAN](https://github.com/QuantConnect/Lean) | mature event-driven backtest/live engine with fee, slippage and order models | execution-model interfaces, security lifecycle, brokerage/fee/slippage concepts, separation of alpha/portfolio/execution | C# engine, cloud/live/broker focus, huge dependency surface, foreign-market defaults | 3/5 | **Borrow execution abstractions only** |
| [vn.py](https://github.com/vnpy/vnpy) | China-oriented event-driven trading gateways and production integrations | gateway/provider boundary, event/message patterns, China-market operational awareness | live trading core, broker gateways, event bus everywhere, desktop trading UI | 2.5/5 | **Concept reference, not dependency** |
| [NautilusTrader](https://github.com/nautechsystems/nautilus_trader) | high-performance event-driven trading architecture and deterministic simulation | strong domain objects, clocks/events, fill/risk model separation, reproducible simulation mindset | high-frequency/live execution architecture, Rust/Python complexity, order-book scope | 2.5/5 | **Backtest design reference only** |
| [zipline-reloaded](https://github.com/stefan-jansen/zipline-reloaded) | event-driven daily research, Pipeline-style factors and corporate actions | as-of data pipeline, asset lifecycle, scheduled rebalance, corporate-action treatment | US calendar/assets assumptions, direct adoption without A-share rule rewrite | 3/5 | **Borrow Pipeline concepts; build our own simulator** |
| [Backtrader](https://github.com/mementum/backtrader) | simple data feed/strategy/broker/analyzer interfaces | small readable strategy/broker abstraction and analyzers | aging ecosystem as core foundation, global mutable strategy style, optimistic default fills | 2.5/5 | **Educational reference only** |
| [OpenBB](https://github.com/OpenBB-finance/OpenBB) | broad provider abstraction and standardized financial-data access | provider router ideas, canonical query/result schemas, source-specific metadata | full terminal/platform, large provider surface, US/global-first assumptions, UI/plugin complexity | 3.5/5 | **Borrow provider-standardization ideas** |
| [FinRL](https://github.com/AI4Finance-Foundation/FinRL) | reinforcement-learning examples and market environments | later benchmark of why reward/environment assumptions matter | DQN/PPO-first roadmap, small-data RL, direct action policies, simulated fills that ignore A-share details | 1.5/5 | **Defer beyond V2; no MVP dependency** |
| [RD-Agent](https://github.com/microsoft/RD-Agent) | agentic factor/model R&D automation | experiment documentation and hypothesis-tracking ideas | autonomous factor mining, uncontrolled search, agent-generated production signals | 1.5/5 | **Do not adopt now** |
| [PyPortfolioOpt](https://github.com/robertmartin8/PyPortfolioOpt) | accessible portfolio optimization toolkit | shrinkage/frontier diagnostics, constrained optimizer challenger, Black-Litterman experiments | unconstrained expected-return optimization as default position engine | 3/5 | **Optional diagnostics after risk-budget baseline** |
| [Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) | broad risk measures and portfolio optimization | risk parity, hierarchical risk parity, CVaR and cluster diagnostics | turning a large optimizer menu into production policy without stability tests | 3.5/5 | **Research challenger, not core dependency** |
| [scikit-learn](https://github.com/scikit-learn/scikit-learn) | stable linear baselines, pipelines, probability metrics and calibration | Logistic/Ridge baselines, fold-local preprocessing, Brier/log-loss/reliability primitives | default random folds for financial panels, treating serialized estimators as portable/trusted data | 5/5 for P7 baseline | **Direct `ml` extra dependency; custom chronological splitter** |
| [LightGBM](https://github.com/lightgbm-org/LightGBM) | efficient nonlinear tree boosting | deterministic bounded challenger behind the same OOS/calibration contract | eager core import, class-weighted output presented as probability, large parameter search | 4/5 for P7 challenger | **Lazy optional challenger only** |
| [MLflow](https://github.com/mlflow/mlflow) | experiment lineage and model-registry lifecycle | manifest lineage and champion/challenger naming | service/database platform before a single-user need exists | 3/5 | **Borrow pattern; no P7 dependency** |
| [Evidently](https://github.com/evidentlyai/evidently) | reference/current data and model monitoring reports | immutable reference/current snapshots and explicit tests | monitoring framework as production authority or automatic retraining trigger | 3/5 | **Borrow report shape; native P7 metrics first** |

## 3. Best Patterns for This Project

### 3.1 From Qlib

Adopt the conceptual separation:

```text
Data source/storage
    → dataset/feature view
    → model training
    → prediction records
    → strategy/portfolio policy
    → backtest analysis
```

Specific lessons:

- models consume a declared dataset/feature contract rather than provider files;
- predictions are persisted and evaluated independently from portfolio construction;
- rolling experiments and recorders tie result to configuration;
- PIT handling is an explicit data-layer concern;
- loose coupling lets individual components be replaced.

Do not install Qlib as the storage or orchestration foundation in MVP. Its breadth would duplicate our lake, decision policy and A-share simulator, and could pull development back toward model/factor accumulation.

### 3.2 From vectorbt

Use it to answer narrow research questions quickly:

- does a sector score show rank monotonicity?
- how sensitive is a threshold to small changes?
- what is the turnover/cost shape?
- what happens across multiple rebalance intervals?

Then validate any promoted rule in the event-driven A-share simulator. Vectorized signal backtests cannot be trusted for T+1 inventory, one-price limit, suspensions and path-dependent fills without custom logic.

### 3.3 From LEAN/Nautilus/vn.py

Borrow interfaces, not engines:

```text
Signal
→ Desired Portfolio State
→ Order/Action Intent
→ Feasibility/Fill Model
→ Actual Portfolio State
```

Even though MVP does not place orders, this separation matters. “The policy wanted to exit” and “the position was sellable/fillable” are different facts.

Useful abstractions:

- fee model;
- slippage model;
- tradability/security-status model;
- transaction/fill record;
- portfolio state transition;
- clock/decision time;
- provider/gateway health.

### 3.4 From OpenBB

Borrow a narrow provider router:

```text
canonical request
→ selected provider adapter
→ provider result + metadata
→ dataset-specific normalizer
→ canonical result
```

Never expose provider DataFrames or provider field names beyond the adapter/normalizer boundary.

### 3.5 From Zipline

Borrow:

- historical asset lifecycle;
- scheduled daily events;
- pipeline-style feature calculation;
- separation of market data and strategy;
- corporate-action awareness.

Rewrite all market rules for A shares instead of adapting US assumptions incrementally.

### 3.6 From portfolio libraries

Use PyPortfolioOpt/Riskfolio only as challengers for:

- covariance shrinkage diagnostics;
- hierarchical clusters;
- risk parity/CVaR comparisons;
- constrained Black-Litterman experiments.

The default production policy remains a bounded risk budget because expected-return estimates are noisy and a personal portfolio requires predictable behavior.

### 3.7 From scikit-learn and LightGBM

Use scikit-learn for regularized Logistic/Ridge, train-only `StandardScaler`, Brier/log loss and
Platt/isotonic primitives. Do not use a random split or default integer/`None`
`CalibratedClassifierCV`: P7 must supply its own date-grouped, label-interval-aware purged
train/calibration-fit/calibration-select/test plan. Persist OOS predictions and calibration evidence separately
from a serialized estimator, which is trusted-local and version-bound only.

Load LightGBM lazily from the optional `ml` extra. It is a deterministic, bounded challenger,
not a required import for the rules-only application. Explicit seeds and forced row/column
processing are part of the model identity. Avoid class weighting when calibrated probabilities
are the product; the [official parameter documentation](https://lightgbm.readthedocs.io/en/latest/Parameters.html)
warns that `is_unbalance` and `scale_pos_weight` harm individual probability estimates.

### 3.8 From MLflow and Evidently

Borrow MLflow's separation of immutable run lineage from a mutable champion/challenger alias,
but implement P7 with compact content-addressed research artifacts rather than adding a tracking server.
Borrow Evidently's reference-versus-current monitoring/report shape, but compute the small
approved metric set directly. Distribution shift is evidence for review or abstention, never
automatic proof of model failure and never an auto-retraining instruction.

## 4. Recommended Architecture Blend

The project should combine:

```text
Qlib-style data/model/record separation
+ OpenBB-style narrow provider abstraction
+ DuckDB/Polars lakehouse
+ vectorbt-style rapid research
+ LEAN/Nautilus-style execution realism
+ risk-budget portfolio policy
+ a much smaller local CLI/report product
```

No single external framework should own the whole system.

## 5. What We Should Build Ourselves

These are project-specific and should remain first-party:

- A-share historical security master and market-rule table;
- provider reconciliation and availability-time semantics;
- market-regime and sector-stage definitions;
- structural-low and portfolio-fit scores;
- A-share T+1/limit/suspension feasibility engine;
- decision action state machine;
- immutable daily snapshot/report;
- personal portfolio and risk rules;
- degradation policy.

## 6. What Can Be External Dependencies

### Core runtime

- Polars, PyArrow and DuckDB;
- Pydantic and Typer;
- scikit-learn in the `ml` research extra; LightGBM as a lazy optional challenger within that
  extra, with core/rules-only imports tested when ML packages are absent;
- FastAPI only after snapshot APIs are needed.

### Optional research extras

- vectorbt;
- Qlib experiment adapter;
- PyPortfolioOpt/Riskfolio-Lib;
- statsmodels.

Optional libraries cannot become required for the daily rules-only path.

## 7. Anti-Patterns Observed Across Quant Repositories

Avoid:

- notebooks as production orchestration;
- one giant strategy class that fetches data, calculates features and trades;
- provider-specific fields inside factors;
- random train/test splits for time series;
- hundreds of indicator combinations without preregistered hypotheses;
- frictionless fills;
- current constituents used across history;
- adjusted prices mixed with cash/cost accounting;
- model score presented as calibrated probability;
- a Ridge estimate presented as a probability;
- calibration fitted on training predictions or a frozen test block;
- a current/equal-weight universe benchmark presented as an independent official index;
- a synthetic model pass interpreted as trading authorization;
- dashboards that recompute business logic;
- live-trading infrastructure before the daily research process is reliable.

## 8. Fit with the Legacy Repository

`A_share_premarket_core` already learned several good lessons seen in mature projects:

- normalization before use;
- PIT and provenance checks;
- immutable snapshots;
- provider health/failure handling;
- read-model separation;
- tests around security and no-lookahead.

Its weakness is not lack of engineering. It is excessive preservation of research-governance stages inside the runtime tree, plus a product boundary designed around a locked read-only workspace. The new repository keeps the mature patterns while discarding `goal*`, workflow-preservation, giant audit artifacts and premature UI breadth.

## 9. Adoption Checklist for Any New GitHub Dependency

Before adding a dependency:

- [ ] Does it solve a current accepted milestone?
- [ ] Can it be isolated behind our contract?
- [ ] Is the license compatible with private use and potential future distribution?
- [ ] Is it actively maintained enough for our Python/runtime version?
- [ ] Does it force a storage/data format we do not want?
- [ ] Does it introduce live-execution scope?
- [ ] Can a small internal implementation be safer and simpler?
- [ ] Is there a fixture test protecting against API changes?
- [ ] Can the rules-only daily path run without it?
- [ ] Are exact package versions and the upstream license recorded in the artifact manifest?

## 10. Final Recommendation

- **Study Qlib most deeply** for research workflow and record separation.
- **Use vectorbt selectively** for fast experiments.
- **Design the custom backtester with LEAN/Nautilus/Zipline concepts**, but implement A-share rules ourselves.
- **Use OpenBB as inspiration for provider normalization**, not as the system shell.
- **Use risk libraries as challengers**, not as the automatic production portfolio engine.
- **Do not build on FinRL/RD-Agent/DQN now.** Their research appeal is high, but they directly conflict with the project’s current data volume, explainability and operational goals.
- **For P7, borrow record/registry/monitoring patterns without adopting another platform.** Keep
  `equal_weight_effective_universe_daily.v1` explicitly survivorship-blocked, all current
  real-input models disabled, synthetic results non-authorizing and P8 rules-only.

License boundary at review time: scikit-learn is
[BSD-3-Clause](https://github.com/scikit-learn/scikit-learn/blob/main/COPYING),
[LightGBM](https://github.com/lightgbm-org/LightGBM/blob/master/LICENSE) and
[Qlib](https://github.com/microsoft/qlib/blob/main/LICENSE) are MIT, and
[MLflow](https://github.com/mlflow/mlflow/blob/master/LICENSE.txt) and
[Evidently](https://github.com/evidentlyai/evidently/blob/main/LICENSE) are Apache-2.0. Recheck
the pinned release and transitive dependencies before adoption; a repository license is not a
market-data redistribution right.

The current lock resolves scikit-learn `1.9.0`, LightGBM `4.7.0` and SciPy `1.18.1`; every
model/calibration artifact must retain its exact runtime versions rather than relying only on
the broad `pyproject.toml` ranges. Use the current canonical
[`lightgbm-org/LightGBM`](https://github.com/lightgbm-org/LightGBM) origin in provenance.
scikit-learn does not support arbitrary cross-version pickle/joblib loading, so P7 stores the
linear/calibration parameters as safe JSON and treats LightGBM native model text as a
hash-and-version-bound local research payload.
