# RFC-002 — Decision Policy Architecture

**Status:** Accepted as the MVP design target  
**Date:** 2026-09-01  
**Policy style:** deterministic risk rules + transparent scores + calibrated ML challenger

## 1. Objective

The engine should not answer only “will this stock rise tomorrow?” It should answer a portfolio decision question:

```text
Given the information legally available before the session,
what market risk should be carried, which sectors deserve attention,
which stocks have the best conditional opportunity, and what action is
appropriate after considering the existing portfolio and A-share constraints?
```

The decision policy is deliberately layered:

```text
Market Regime
    ↓ sets total risk envelope
Sector Allocation
    ↓ sets opportunity/avoidance context
Stock Ranking
    ↓ identifies candidates
Forecast Probability
    ↓ measures conditional upside/downside uncertainty
Portfolio Fit
    ↓ penalizes concentration and correlation
Position Sizing
    ↓ applies hard limits and risk budget
Action State Machine
    ↓ ADD/HOLD/REDUCE/EXIT/WATCH/AVOID
```

No single model can bypass the layers above or override a hard tradability/risk constraint.

## 2. What Is Rule-Based, ML-Based and LLM-Based

| Component | MVP implementation | Later implementation | Boundary |
|---|---|---|---|
| Tradability/universe | deterministic rules | same | ML cannot declare a suspended/limit-blocked stock executable |
| Market regime | transparent composite + hysteresis | probabilistic regime challenger | regime label must expose components |
| Sector rotation | transparent cross-sectional score | constrained ranker/ensemble | no opaque policy-only score |
| Stock discovery | transparent score and vetoes | constrained learning-to-rank challenger | every exclusion and contribution visible |
| Forecast | regularized logistic baseline | LightGBM calibrated ensemble | probability only; no direct target weight |
| Portfolio sizing | deterministic risk budget and caps | robust optimizer challenger | hard caps always dominate |
| Action mapping | deterministic state machine | parameter calibration | model cannot emit free-form trade instructions |
| News/announcements | structured extraction + evidence summary | better entity/event models | LLM cannot directly set score/weight without validated structured feature |
| Explanation | templated + LLM-assisted wording | richer evidence synthesis | factual claims must cite stored source evidence |

## 3. Market Regime Engine

### 3.1 Regime labels

- `RISK_ON` — broad trend, breadth and liquidity agree; normal volatility.
- `SELECTIVE_RISK_ON` — opportunity exists but is concentrated by style/sector.
- `NEUTRAL` — mixed evidence or range-bound conditions.
- `RISK_OFF` — weak trend/breadth or rising stress; capital preservation dominates.
- `STRESS` — severe drawdown/volatility/liquidity stress or data uncertainty.

### 3.2 Component families

#### Trend

- index returns and slopes over 20/60/120 sessions;
- price above MA20/MA60/MA120;
- distance from rolling high;
- multi-index agreement: broad market, large cap, mid/small cap, growth boards;
- trend persistence rather than a one-day move.

#### Breadth

- share of tradable stocks above MA20/MA60/MA120;
- advance/decline ratio;
- 20/60-day new highs versus new lows;
- median stock return versus index return;
- up-volume/down-volume breadth;
- breadth divergence from headline indices.

#### Liquidity

- total market turnover and its 5/20-day change;
- median stock turnover;
- turnover concentration in the top names/sectors;
- percentage of stocks with expanding amount;
- illiquidity stress and zero/very-low volume share.

#### Volatility and stress

- realized volatility and downside semivolatility;
- index drawdown and gap risk;
- cross-sectional dispersion;
- limit-up/limit-down counts and one-price-limit share;
- correlation spike across stocks/sectors;
- optional external volatility/rates/FX stress.

#### Style relative strength

- large versus small;
- value versus growth;
- low volatility versus high beta;
- quality/profitability versus speculative/low-price baskets;
- CSI/STAR/ChiNext and broad index relative trends.

#### External risk

- overnight global equities;
- Hang Seng/Hang Seng Tech where relevant;
- CNH/CNY, USD, rates, commodities and volatility proxies;
- important scheduled macro/policy events.

External data is a low-weight context input in MVP because source timing, holidays and transmission to A shares are unstable.

### 3.3 Score construction

For each feature:

1. use a PIT-safe historical window;
2. winsorize cross-section/time-series extremes where appropriate;
3. convert to a robust z-score or bounded percentile;
4. orient the sign so larger means more risk-friendly;
5. aggregate within a family first;
6. aggregate families using versioned transparent weights.

```text
RegimeScore =
  0.25 Trend
+ 0.25 Breadth
+ 0.15 Liquidity
+ 0.20 VolatilityStress
+ 0.10 StyleAgreement
+ 0.05 ExternalRisk
```

The values in `configs/default.yaml` are a v0 hypothesis, not proven optimal weights.

### 3.4 Confidence

Regime confidence decreases when:

- family signals disagree;
- required market coverage is incomplete;
- the score is close to a classification boundary;
- the regime changed within the last few sessions;
- volatility/dispersion is unusually high;
- external and domestic evidence conflict.

A simple initial confidence score combines data quality, component agreement and distance from boundary. It must not be derived from the composite score alone.

### 3.5 Hysteresis

To avoid daily state flipping:

- enter a new regime only after a stronger threshold or two-session confirmation;
- retain the prior regime inside a transition band;
- allow immediate de-risking on hard stress triggers;
- require stronger evidence to re-risk after a stress event.

### 3.6 Exposure bands

Regime selects a range, not a precise target:

| Regime | Initial gross equity exposure band |
|---|---:|
| `RISK_ON` | 70–90% |
| `SELECTIVE_RISK_ON` | 50–75% |
| `NEUTRAL` | 30–55% |
| `RISK_OFF` | 10–35% |
| `STRESS` | 0–15% |

Final exposure is reduced further by portfolio drawdown, data degradation, candidate quality and correlation concentration. These bands require backtest and paper-run calibration before production use.

## 4. Sector Rotation Engine

### 4.1 Unit of analysis

Use a governed taxonomy such as Shenwan industry levels with effective-dated membership. Concept/theme boards may be added only when membership history and source rights are reliable.

### 4.2 Sector score

```text
SectorScore =
  0.30 RelativeStrength
+ 0.20 Breadth
+ 0.15 VolumeTurnover
+ 0.15 TrendQuality
+ 0.10 EarningsMomentum
+ 0.05 Valuation
+ 0.05 CatalystEvidence
```

#### Relative strength

- sector excess return versus broad market over 20/60/120 sessions;
- risk-adjusted excess return;
- percentile rank across sectors;
- recent acceleration without relying only on one-week performance.

#### Breadth

- share above MA20/60/120;
- share making new highs;
- median constituent excess return;
- leadership concentration and participation expansion.

#### Volume/turnover

- sector amount relative to own history;
- median constituent turnover expansion;
- up-day versus down-day volume asymmetry;
- concentration: broad accumulation is preferred to one-stock domination.

#### Trend quality

- slope and persistence;
- drawdown from recent high;
- volatility-adjusted trend;
- breakout/retest or base structure;
- distance from overextension bands.

#### Earnings momentum

- PIT-safe revenue/profit/ROE changes;
- positive-versus-negative revision breadth where data supports it;
- reporting-season surprise breadth;
- avoid using restated latest figures before their publication date.

#### Valuation

Use sector-relative and own-history percentiles rather than absolute PE rules. Valuation is a context and risk-control input, not a timing signal by itself.

#### Catalyst evidence

Only structured, timestamped policy/announcement/industry events count. A language model’s free-form enthusiasm does not count.

### 4.3 Sector stage classification

| Stage | Typical evidence | Treatment |
|---|---|---|
| `EMERGING` | RS turns positive, breadth/volume improve from a base | high watch priority; small initial risk |
| `ADVANCING` | trend, breadth and earnings/catalyst agree | preferred allocation |
| `EXTENDED` | strong trend but extreme distance/turnover/crowding | no chasing; existing positions managed tightly |
| `WEAKENING` | headline price holds while breadth/volume deteriorate | reduce new adds; monitor exits |
| `DECLINING` | negative trend and breadth with weak relative strength | avoid except validated reversal research |

The stage classifier prevents a high trailing return from being interpreted automatically as a fresh opportunity.

## 5. Stock Universe and Tradability

The candidate engine starts with historical security master, then applies hard filters.

### 5.1 Hard filters

- listed and not delisted as of decision time;
- eligible exchange/board/security type;
- sufficient listing age;
- minimum recent trading-session count;
- not suspended on the intended execution day, where known;
- minimum 20-day median amount/liquidity;
- valid prices, adjustment factors and industry membership;
- no unresolved corporate-action or data-quality failure;
- ST/risk-warning treatment according to configured research scope;
- no known one-price-limit condition that makes the proposed action infeasible.

Every rejected symbol receives a machine-readable reason.

### 5.2 Soft penalties

- high illiquidity/amihud proxy;
- frequent limit hits;
- extreme gap/volatility;
- weak cash-flow or balance-sheet quality;
- severe dilution/pledge/event risk where reliable data exists;
- abnormal provider disagreement;
- excessive current portfolio correlation.

## 6. Structural Low Score

“Low price” is not an investment thesis. The system looks for **low-to-middle price location plus repair evidence**, while vetoing persistent deterioration.

### 6.1 Components

#### Price location — 20%

- 120/250-day price percentile;
- distance from 52-week high and low;
- avoid assigning the maximum score to the absolute lowest price;
- prefer a low-to-middle band where stabilization is observable.

#### Trend repair — 25%

- MA20 slope positive;
- MA60 slope flattening/turning;
- close regains MA20/MA60;
- lower-high sequence breaks;
- relative trend improves before absolute breakout.

#### Base quality — 20%

- higher low;
- volatility contraction;
- base duration and depth;
- failed breakdown recovery;
- breakout/retest structure;
- limited overhead supply proxies.

#### Volume quality — 15%

- down-day volume contraction;
- up-day volume expansion;
- accumulation/distribution balance;
- turnover improvement without extreme blow-off.

#### Relative strength repair — 15%

- excess return versus sector and broad index;
- RS line higher low/new high;
- resilience during market/sector weakness.

#### Fundamental/risk confirmation — 5%

- no major deterioration veto;
- liquidity, solvency and profitability floor;
- event-risk check.

```text
StructuralLowScore =
  PriceLocation + TrendRepair + BaseQuality
  + VolumeQuality + RelativeStrengthRepair + Confirmation
```

### 6.2 Falling-knife vetoes

A stock cannot receive a high structural-low grade when any critical condition holds:

- accelerating negative trend with no repair;
- expanding volume on repeated declines;
- new fundamental distress or unresolved delisting/risk-warning issue;
- sector in strong decline with no stock-level relative strength;
- frequent no-liquidity/limit-down behavior;
- price location low only because the denominator is a recent speculative high.

### 6.3 Validation

Validate structural-low components through:

- future 10/20/60-day excess-return deciles;
- maximum adverse excursion;
- breakout success/failure rate;
- performance conditional on market and sector regime;
- turnover and fill feasibility;
- stability across rebalance dates.

A visually attractive chart pattern is not evidence until these tests are passed.

## 7. Stock Opportunity Score

After hard filters:

```text
StockOpportunityScore =
  0.22 RelativeStrength
+ 0.22 TrendAndStructure
+ 0.18 StructuralLow
+ 0.12 VolumeQuality
+ 0.14 FundamentalQuality
+ 0.06 Valuation
+ 0.06 CatalystEvidence
```

### 7.1 Important interactions

The policy should model interactions, not only a weighted sum:

- structural low is valuable only with repair/quality confirmation;
- strong stock momentum is discounted in an extended/weakening sector;
- a high sector score cannot rescue a stock with poor tradability or distress;
- catalyst evidence receives little weight when price/breadth confirmation is absent;
- forecast probability is discounted when the stock is outside the training distribution.

MVP handles these with gates and penalties. A later ranker may learn constrained nonlinear interactions.

### 7.2 Candidate funnel

```text
All historically listed A shares
    ↓ security and tradability filters
Liquid/valid universe
    ↓ quality and risk vetoes
Research universe
    ↓ sector context + stock score
Top 100
    ↓ deep feature/event/portfolio checks
Top 30 diagnosis pool
    ↓ action policy
Top 10 daily report candidates
```

The report should expose both the rank and why other seemingly attractive stocks were excluded.

## 8. Forecast Engine

### 8.1 Targets

For 3/5/10/20 trading-day horizons, maintain separate targets:

- `P(excess_return > threshold)`;
- `P(excess_return < negative_threshold)`;
- expected excess return or rank target;
- maximum adverse excursion/downside-event target.

Use benchmark-relative labels to reduce broad-market contamination. Thresholds should reflect estimated costs and horizon volatility, not arbitrary “up versus down by one cent”.

### 8.2 First model

The primary baseline is regularized logistic regression because it is:

- interpretable;
- hard to overfit relative to deep models;
- easy to calibrate and diagnose;
- a strong benchmark for proving incremental value.

LightGBM is the nonlinear challenger. It is promoted only when it improves out-of-sample calibration and decision value, not merely AUC.

### 8.3 Evaluation design

- expanding or rolling chronological training windows;
- validation and test blocks strictly later than training;
- purge/embargo around overlapping forward-return labels;
- historical universe and PIT fundamentals;
- hyperparameters chosen inside the training/validation process;
- frozen final test periods;
- model comparison by multiple regimes.

### 8.4 Probability calibration

Use validation-only Platt scaling or isotonic regression. Report:

- Brier score;
- log loss;
- expected calibration error;
- reliability diagram;
- base-rate comparison;
- precision and realized return by probability bucket.

A prediction of 70% should mean approximately 70% within comparable out-of-sample buckets. Uncalibrated scores must not be shown as probabilities.

### 8.5 Model confidence and abstention

The forecast layer may abstain when:

- required features are missing;
- data quality is degraded;
- feature distribution is far from training history;
- models disagree materially;
- calibration has deteriorated;
- the security is newly listed or outside learned coverage.

The rules-based ranking path remains available, but the report marks forecast as unavailable.

## 9. Portfolio Fit

A stock can be attractive in isolation and still be a poor portfolio addition.

### 9.1 Inputs

- current positions, available-to-sell inventory and cash;
- cost basis and unrealized/realized P&L;
- sector, board, style and factor exposures;
- rolling volatility and downside volatility;
- correlation clusters and common-event concentration;
- liquidity and expected position exit days;
- portfolio drawdown and recent decision turnover.

### 9.2 Portfolio Fit Score

```text
PortfolioFit =
  DiversificationBenefit
+ RegimeCompatibility
+ LiquidityFit
+ RiskBudgetAvailability
- SectorConcentrationPenalty
- CorrelationClusterPenalty
- DrawdownContributionPenalty
- TurnoverPenalty
```

Hard limits are applied after this score. A good fit cannot override single-name/sector limits.

## 10. Position Sizing

### 10.1 Recommended MVP method

Use a constrained risk-budget method rather than unconstrained mean-variance optimization.

1. regime determines total equity exposure band;
2. portfolio drawdown/data quality may reduce that band;
3. sector opportunity and diversification determine sector risk envelopes;
4. candidate conviction is translated into a bounded score multiplier;
5. inverse volatility or expected downside sets a base position size;
6. liquidity, correlation cluster and hard caps constrain it;
7. action hysteresis and turnover cap determine whether to trade today.

Conceptually:

```text
raw_weight_i =
  total_exposure
  × sector_budget_i
  × conviction_multiplier_i
  × inverse_risk_i
  × portfolio_fit_i

final_weights = project(raw_weights onto hard constraints)
```

### 10.2 Hard constraints v0

- single stock ≤ 15%;
- one sector ≤ 35%;
- one correlated cluster ≤ 45%;
- minimum cash buffer ≥ 10%;
- daily turnover ≤ 20%;
- expected position size must satisfy liquidity/exit constraints;
- new positions may be smaller than adds to already validated positions;
- target annualized volatility around 18% as an initial research parameter;
- drawdown levels apply exposure multipliers.

These numbers are explicit defaults, not universal truths. Backtests and personal risk tolerance determine later versions.

### 10.3 Why not classical mean-variance as core

Expected returns and covariance matrices are noisy, making unconstrained Markowitz weights unstable and concentrated. It may be used as a diagnostic/challenger with shrinkage and strict bounds, not as the first position engine.

### 10.4 Black-Litterman

Black-Litterman can later combine equilibrium-like priors with explicit views, but it requires defensible priors, covariance and view confidence. For a small personal A-share portfolio, a transparent risk-budget policy is simpler and more auditable. Defer Black-Litterman until the forecast/view calibration is credible.

## 11. Action State Machine

Actions are not direct score buckets. They depend on current ownership and target envelope.

### 11.1 No current position

| Condition | Action |
|---|---|
| hard veto or poor data | `AVOID` |
| promising but no entry confirmation/portfolio budget | `WATCH` |
| target weight becomes positive and entry is feasible | `ADD` (new position) |

### 11.2 Existing position

| Condition | Action |
|---|---|
| thesis intact and current weight within target envelope | `HOLD` |
| target upper bound exceeds current weight by trade threshold | `ADD` |
| current weight exceeds target upper bound or risk rises | `REDUCE` |
| thesis invalidation/hard risk or target collapses to zero | `EXIT` |
| sell infeasible due to T+1/suspension/limit | desired action retained but marked `BLOCKED` |

### 11.3 Action hysteresis

To reduce churn:

- require a minimum target-weight difference before trading;
- use separate enter and exit thresholds;
- retain previous action inside a neutral band;
- cap daily turnover;
- record blocked/unfilled actions separately from changed opinions.

## 12. Evidence and Explanation Contract

Each action stores:

- action and prior action;
- target weight range, not fake precision;
- market regime and exposure band;
- sector rank/stage;
- stock score and component contributions;
- calibrated forecast and model availability;
- portfolio-fit score and binding constraints;
- data-quality/freshness;
- evidence references for announcements/news;
- bull/base/bear scenario;
- thesis invalidation conditions;
- execution feasibility;
- policy/model/data versions.

Example:

```text
WATCH 600xxx.SH
Reason:
- Market: SELECTIVE_RISK_ON, exposure 50–75%
- Sector: rank 2, ADVANCING, breadth improving
- Stock: opportunity 81/100; structural low 76/100
- Forecast: 10D calibrated upside probability 0.61; downside 0.21
- Portfolio: communication exposure already high; fit 42/100
- Constraint: sector cap leaves no current risk budget
Invalidation:
- sector breadth falls below threshold;
- price closes below repaired base on expanding volume;
- new fundamental/event risk is confirmed.
```

## 13. LLM and Event Policy

LLM is used for:

- entity/symbol matching assistance;
- structured event type extraction;
- management guidance/capex/order/risk classification;
- policy document summarization;
- evidence-card wording.

LLM is not used for:

- fetching facts without a stored source;
- inventing unavailable publication times;
- free-form sentiment as a dominant alpha;
- direct target weights;
- bypassing hard filters;
- changing an original snapshot after outcomes are known.

A structured event feature must pass timestamp, source, schema and out-of-sample validation before receiving nonzero policy weight.

## 14. A-share Reality in Backtests and Decisions

The engine must explicitly model:

- T+1 sellability for stock inventory;
- effective-dated board/risk-warning price limits;
- no-fill or partial feasibility at one-price limits;
- suspensions and resumptions;
- 100-share lot conventions and applicable exceptions;
- commissions, transfer/handling fees and stamp-duty rules by effective date;
- slippage increasing with volatility and position/turnover participation;
- corporate actions and adjusted cost/inventory;
- delisting/risk-warning events;
- signal time versus executable next-session price.

Any result that assumes frictionless close-to-close trading is research-only and cannot validate the action policy.

## 15. Strategy Evidence Hierarchy

1. **Economic/behavioral hypothesis** — why should the signal exist?
2. **PIT-safe implementation** — could it have been known then?
3. **Standalone statistical evidence** — monotonicity, uncertainty and stability.
4. **Execution-adjusted evidence** — costs, limits, suspension and turnover.
5. **Portfolio incremental value** — does it improve the whole system?
6. **Paper-run evidence** — does the daily operational implementation match research?
7. **Promotion** — versioned, owner-approved decision rule.

GitHub popularity or academic publication alone does not satisfy this hierarchy.

## 16. Monitoring

Daily/weekly monitoring includes:

- regime transition frequency and component disagreement;
- sector rank persistence and breadth divergence;
- stock-score distribution and top-K turnover;
- model base rate, calibration and feature drift;
- realized returns by score/probability bucket;
- action turnover, blocked trades and constraint frequency;
- portfolio volatility, drawdown and concentration;
- decision versus realized maximum adverse/favorable excursion;
- data-quality degradation frequency.

## 17. Versioning

Every published decision references:

- `regime_version`;
- `sector_score_version`;
- `stock_score_version`;
- `feature_set_version`;
- `model_version` and `calibration_version`;
- `portfolio_policy_version`;
- `action_policy_version`;
- config hash and code commit.

Weight or threshold changes create new versions. Historical snapshots are never recomputed silently under a new policy.

## 18. MVP Promotion Criteria

The deterministic decision policy may be called MVP-ready when:

- market/sector/stock component scores are reproducible and explainable;
- candidate score deciles show reasonable sample-out ordering or the weak components are removed;
- execution-aware portfolio backtest is not dependent on one short regime;
- hard constraints and action state machine pass scenario tests;
- 20+ consecutive daily paper runs complete without look-ahead or data edits;
- data degradation suppresses actions correctly;
- the owner accepts the risk limits and understands that probabilities are uncertain.

The ML forecast remains optional until it beats the regularized baseline and is calibrated out of sample.

## 19. Research Foundations

The design draws on, but does not blindly copy:

- cross-sectional momentum: Jegadeesh & Titman (1993), DOI `10.1111/j.1540-6261.1993.tb04702.x`;
- time-series momentum: Moskowitz, Ooi & Pedersen (2012), DOI `10.1016/j.jfineco.2011.11.003`;
- short-horizon reversal/liquidity pressure: Lehmann (1990), DOI `10.2307/2937816`;
- volatility-managed exposure: Moreira & Muir (2017), DOI `10.1111/jofi.12513`;
- probability calibration: Niculescu-Mizil & Caruana (2005), DOI `10.1145/1102351.1102430`;
- A-share anomaly evidence, which indicates value/risk/reversal evidence can differ from mature-market momentum/quality results: Jansen, Swinkels & Zhou (2021), DOI `10.1016/j.pacfin.2021.101607`;
- China price-limit and T+1 literature, which supports modeling market microstructure rather than assuming frictionless fills.

The detailed evidence-to-strategy map is maintained in `docs/research/ACADEMIC_STRATEGY_MAP.md`.
