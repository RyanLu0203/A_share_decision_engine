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
Portfolio Fit
    ↓ penalizes concentration and correlation
Position Sizing
    ↓ applies hard limits and risk budget
Action State Machine
    ↓ ADD/HOLD/REDUCE/EXIT/WATCH/AVOID

Stock Ranking → Forecast V1 research evidence (disabled side branch; no P8 input)
```

No single model can bypass the layers above or override a hard tradability/risk constraint.

## 2. What Is Rule-Based, ML-Based and LLM-Based

| Component | MVP implementation | Later implementation | Boundary |
|---|---|---|---|
| Tradability/universe | deterministic rules | same | ML cannot declare a suspended/limit-blocked stock executable |
| Market regime | transparent composite + hysteresis | probabilistic regime challenger | regime label must expose components |
| Sector rotation | transparent cross-sectional score | constrained ranker/ensemble | no opaque policy-only score |
| Stock discovery | transparent score and vetoes | constrained learning-to-rank challenger | every exclusion and contribution visible |
| Forecast | disabled Logistic/Ridge research baseline | separately promoted calibrated challenger | P7 has no P8/action edge; LightGBM is lazy optional |
| Portfolio sizing | deterministic risk budget and caps | robust optimizer challenger | hard caps always dominate |
| Action mapping | deterministic state machine | parameter calibration | model cannot emit free-form trade instructions |
| News/announcements | structured extraction + evidence summary | better entity/event models | LLM cannot directly set score/weight without validated structured feature |
| Explanation | templated + LLM-assisted wording | richer evidence synthesis | factual claims must cite stored source evidence |

The current offline P3 source boundary stops before the news/announcement row above becomes a
decision feature. `announcement_document_metadata.v1` retains immutable official-document
metadata, exact byte hashes/references and PIT relationships but no source body or LLM output.
`corporate_action_pit.v1` retains atomic source-state revisions but grants no execution
eligibility. Both have pure as-of resolvers and manifest-pinned immutable Silver replay; neither
has a live adapter or accepted population coverage. See
[`A_SHARE_EVENT_SOURCE_CONTRACT.md`](../research/A_SHARE_EVENT_SOURCE_CONTRACT.md).

## 3. Market Regime Engine

### 3.1 Regime labels

- `RISK_ON` — broad trend, breadth and liquidity agree; normal volatility.
- `SELECTIVE_RISK_ON` — opportunity exists but is concentrated by style/sector.
- `NEUTRAL` — mixed evidence or range-bound conditions.
- `RISK_OFF` — weak trend/breadth or rising stress; capital preservation dominates.
- `STRESS` — severe drawdown/volatility/liquidity stress or data uncertainty.

### 3.2 Component families

The lists below are the target feature inventory. P4 v1 deliberately implements a narrower,
fully attributed subset: 20/60/120-session cross-sectional trend, return breadth, 5/20-session
amount and turnover change, realized volatility/drawdown/down-day stress and small-versus-large
capitalization relative strength. Index families, moving-average breadth, limit-event breadth,
correlation stress and external markets remain later inputs rather than silently fabricated
features.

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

### 3.7 P4 v1 executable contract

`build_market_sector_baseline` is the trusted historical entrypoint. It accepts a
storage-loaded `decision-input-snapshot.v1`, never caller-selected rows or symbols, and verifies
that all four exact scoped market tables equal the snapshot replay before deriving adjusted
returns. The result embeds the exact regime policy and hash, every raw/normalized component,
effective weight, contribution, confidence input, warning and source lineage. Formula-family
weights, normalizers, thresholds, hard-stress rules, hysteresis gap and confidence discounts are
strict configuration rather than hidden constants.

The 5% external-risk family is `UNAVAILABLE` in v1 and its weight is renormalized across
available domestic components. A decision-date universe is also reused across the historical
window; this is not survivorship-safe. Because P3 does not yet project the complete historical
open-session calendar, an N-session label means the last N observed market dates and carries
the actual observed date bounds plus `HISTORICAL_SESSION_CALENDAR_UNATTESTED`. These limitations
are mandatory warnings, every result is
therefore `DEGRADED`, and an exposure band is only a research risk envelope with no target-weight,
order or execution authority.

## 4. Sector Rotation Engine

### 4.1 Unit of analysis

Use a governed taxonomy such as Shenwan industry levels with effective-dated membership. Concept/theme boards may be added only when membership history and source rights are reliable.

P4 v1 uses the exact taxonomy/version/level bound by the P3 snapshot (the default is CITIC
level 1) and resolves half-open membership intervals separately for every market date.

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

### 4.4 P4 v1 executable contract

The implemented leaderboard uses sector excess returns over the last 20/60/120 observed market
dates against an equal-weight
daily benchmark, constituent breadth, amount/turnover expansion and trend quality. It exposes
the raw evidence needed to reconstruct every normalized component and contribution. Earnings
momentum, valuation and catalyst evidence are accepted only through future storage-attested
feature artifacts; v1 marks all three `UNAVAILABLE`, sets their effective weights to zero and
renormalizes the available families. Ranking is deterministic by score descending, confidence
descending and industry code ascending.

Each horizon exposes its actual first/last observed date and is not called calendar-attested.
The leaderboard is content-addressed and bound to the exact P3 snapshot, expected-universe
artifact, market heads and industry manifests. Because its historical benchmark is still drawn
from the decision-date universe, it is always `DEGRADED`. Stage labels and research-eligibility
flags are diagnostics only and cannot authorize a position, order or execution.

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

For the current offline event slice, “unresolved corporate action” can only mean that the
source-state history is absent, conflicting, unavailable or cancelled under its PIT contract.
It must not be inverted into a claim that an action is executable: adjustment reconciliation,
distribution-base/exclusion checks, tax, cash and holding effects remain separate later gates.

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

### 7.3 P5 v1 executable contract

The implemented v1 screen is a deterministic research-priority funnel, not a recommendation
engine. Its supported storage-backed entrypoint derives the symbol set, dates, market tables and
industry membership from one exact P3 snapshot and binds the result to the exact P4 market/sector
baseline. Callers cannot replace individual rows or select a more favorable symbol subset.

Hard filters and their thresholds are versioned in `configs/default.yaml`. Every expected-universe
symbol remains present in the result and records every applicable exclusion reason. Eligible
symbols expose 20/60/120-observed-date excess returns against both the broad equal-weight market
and their effective industry; trend-repair, structural-low and volume diagnostics; configured and
effective weights; component contributions; coverage and quality confidence; and all
falling-knife triggers. At least the configured trigger count causes a veto, while partial
falling-knife evidence caps the score. Rank order is score descending, confidence descending and
symbol ascending; the diagnosis and daily-report pools are exact ranking prefixes. Each derived
decision is checked against typed raw diagnostics: hard-filter counts and states, exact observed
horizons, component metrics and formulas, optional-evidence quality, confidence inputs and
falling-knife amounts/acceleration. The universe trade date is the exact Shanghai calendar date
of the P3 decision timestamp, and result/candidate quality is reconstructed from visible inputs.

Fundamental quality, valuation and catalyst inputs are not inferred from the mere presence of raw
P3 rows. They remain `UNAVAILABLE` until a separate PIT feature artifact defines their metric,
formula and provenance, and v1 renormalizes only the available mandatory families. Likewise,
the P3 corporate-action ledger does not attest execution eligibility, and the current source
closure does not prove upcoming-session price-limit or suspension clearance. Those facts are
explicit warnings, never silent `CLEAR` values.

The historical window still reuses the decision-date universe and counts observed market dates
without a complete historical exchange-calendar attestation. Therefore every P5 v1 output is
`DEGRADED`, content-addressed and explicitly unable to authorize a recommendation, target weight,
order or execution. Promotion of a score family requires the P6 walk-forward/cost-aware evidence
gate; deterministic implementation alone is not an alpha claim.

## 8. Forecast Engine

P7 Forecast V1 is a research boundary, not a policy component. Its source gate always sets
`policy_use_authorized=false`: `SYNTHETIC_VALIDATED` means only that a closed fixture reproduced
the mechanics, while the present P3/P5 real-input mode is `RESEARCH_ONLY_DEGRADED`. Neither
state authorizes a recommendation, target weight, order or execution. P8 therefore remains
rules-only and must not read Forecast V1 probabilities.

### 8.1 Labels and the two clocks

Maintain separate labels for 3, 5, 10 and 20 official trading sessions:

- continuous benchmark-relative compounded return for the Ridge magnitude/rank baseline;
- `upside_target = 1[excess_return > upside_threshold(H)]`;
- `downside_target = 1[excess_return < downside_threshold(H)]`, where the configured threshold
  is negative.

Both event boundaries are strict: equality is neutral/false. Thresholds are horizon-specific,
versioned ex-ante research policy rather than the complement of each other.

The frozen `forecast-policy.v1` defaults are:

| Horizon | Upside threshold | Downside threshold |
|---:|---:|---:|
| 3 sessions | `> +1.0%` | `< -1.0%` |
| 5 sessions | `> +1.5%` | `< -1.5%` |
| 10 sessions | `> +2.5%` | `< -2.5%` |
| 20 sessions | `> +4.0%` | `< -4.0%` |

Returns are quantized to `1e-12`. Changing a threshold or quantum creates a new label/policy
version; these defaults are research assumptions, not established alpha.

Each row carries the feature clock (`decision_time` plus `as_of_date`) and a distinct label
`available_at`, the instant when every observation required for the forward outcome was
available. A row is not `AVAILABLE` until the latter clock; absent terminal observations, unresolved
corporate actions or an incomplete session chain cannot be zero-filled or silently dropped.
Forward horizons are positions in one explicit official exchange-calendar sequence, not
natural days and not the count of non-null rows for one security.

The versioned Forecast V1 clock policy admits feature rows only at exactly 08:30
Asia/Shanghai and requires `as_of_date < decision_date`; this prevents a post-open feature from
overlapping its same-session target. Its SSE/SZSE/BSE regular-session contract requires every
return observation's `session_close_at` to equal exactly 15:00 Asia/Shanghai on its
`session_date`. An early claimed close cannot mature a label; any future decision time or
non-regular close schedule needs a separately versioned clock contract before admission.

Stock and benchmark returns are supplied as independent series over the same origin and horizon
sessions. The current implementation default, `equal_weight_effective_universe_daily.v1`, is a
research comparator built from the effective universe. It is not CSI data and is not an
independently sourced index. Until complete historical effective-universe coverage is attested,
it carries a survivorship blocker and every dependent real result remains disabled. A CSI or
other official index can replace it only through an independent source/license, PIT, calendar,
corporate-action and immutable replay contract; the [CSI All Share methodology](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/20231208175438-000985_Index_Methodology_cn.pdf)
is design evidence, not proof that such data is implemented.

### 8.2 Purged four-block walk-forward

All symbols sharing one signal session stay in the same block. The accepted
`expanding-purged-four-block.v1` profile is chronological
`train → calibration_fit → calibration_select → test`:

- the initial train window is at least 960 official sessions and 2,000 eligible rows;
- estimator parameters are versioned inputs and train-only scaling fits in the expanding train
  block;
- Platt and eligible isotonic candidates fit on `calibration_fit`, are compared on the strictly
  later `calibration_select`, and the chosen method is refit on their combined rows;
- the test block is frozen and is never used for preprocessing, model fitting or calibrator
  choice;
- at every boundary, remove each earlier sample whose label interval overlaps the later block;
- embargo uses official trading sessions and is at least the label horizon; a shared plan uses
  the maximum 20-session horizon.

The frozen defaults allocate 120 sessions and at least 400 rows to the complete calibration
period, split 50/50 into fit and selection; test uses 60 sessions and at least 400 rows, advances
in 60-session steps and requires at least 50 rows per class. The embargo is 20 sessions at each
of the three boundaries. A plan that cannot satisfy these row/class/session bounds does not
silently shrink them; it produces no eligible fold.

`TimeSeriesSplit(gap=...)` provides only a fixed sample gap and does not understand panel-date
groups or label intervals. P7 therefore owns a small explicit splitter and persists its full
fold membership. See the official
[scikit-learn TimeSeriesSplit contract](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html)
and the purging/embargo treatment in
[Wiley, *Advances in Financial Machine Learning*](https://uat.store.wiley.com/en-us/advances-in-financial-machine-learning-p-9781119482109).

### 8.3 Models

The mandatory ladder is:

1. training-fold event prevalence as a constant-probability benchmark;
2. fold-local preprocessing plus L2 Logistic classification for each horizon/event;
3. fold-local Ridge regression for continuous excess return and cross-sectional ranking;
4. deterministic LightGBM as a lazy optional challenger.

Ridge scores are not probabilities. The frozen linear defaults are seed `1729`, Logistic
`C=1.0` with at most 2,000 iterations and Ridge `alpha=1.0`; missing values cause abstention,
not imputation. LightGBM must not be imported when the optional `ml` extra
is absent; the rules-only package and P8 must remain import-safe. When installed, set explicit
seeds and deterministic row/column processing. V1 fixes GBDT to 31 leaves, 300 trees,
`learning_rate=0.05`, `min_child_samples=20`, no row/feature subsampling,
`force_col_wise=true` and one thread. Probability models must not use class weighting such as
`is_unbalance`/`scale_pos_weight` without a separately justified probability correction because
the [official LightGBM parameters documentation](https://lightgbm.readthedocs.io/en/latest/Parameters.html)
warns that these settings degrade individual class-probability estimates.

### 8.4 Validation-only probability calibration

Platt/sigmoid is always a candidate. Isotonic is eligible only when the calibration-fit
partition has the configured minimum rows and both classes; small samples leave Platt as the
sole candidate. V1 splits the 120-session calibration period 50/50, requires at least 100 rows
per subpartition, scores candidates by Brier then log loss on calibration-select and breaks an
exact tie in favor of Platt before refitting the selected method on the combined calibration
rows. Each horizon/event has its own calibrator. Never use
`CalibratedClassifierCV(cv=None|integer)`, whose default folds are not chronological; supply
explicit time-ordered folds or a prefit model plus a disjoint later calibration set. See the
[scikit-learn calibration guide](https://scikit-learn.org/stable/modules/calibration.html) and
[CalibratedClassifierCV API](https://scikit-learn.org/stable/modules/generated/sklearn.calibration.CalibratedClassifierCV.html).
Raw margins or uncalibrated LightGBM scores are never displayed as probabilities.

### 8.5 Required OOS evidence

Report probability evidence over untouched OOS rows and cross-sectional evidence by signal
date:

- Brier score and log loss, plus skill relative to the training-fold base-rate predictor;
- fixed-width 10-bin ECE, maximum calibration gap and a reliability table/diagram; ECE is
  descriptive and bin-sensitive, not a standalone promotion gate;
- daily event-probability precision@30, mean same-date event base rate and ratio lift;
- daily cross-sectional Spearman rank IC between the independent Ridge expected-return score
  and realized continuous excess return, reported as the mean and positive-date fraction;
- mean long top-30 excess return after the frozen assumed 20 bp round-trip cost, ranked by the
  Ridge expected-return score. High downside-event probability is not misread as a positive-
  return long score.

These metrics are reconstructable from explicit OOS rows, and the local research store persists
their exact experiment bundle. The current slice does not yet compute a block-bootstrap interval
or execute the stream through P6.
`require_cost_aware_backtest=true` therefore adds `COST_AWARE_BACKTEST_UNAVAILABLE` and keeps
`statistical_eligible=false`; the assumed-cost summary cannot satisfy promotion by itself. The
frozen numerical gate additionally requires at least four folds and 1,600 OOS rows,
at least 90% label coverage, Brier and log-loss improvement of at least `0.001`, ECE no greater
than `0.08`, winning-fold fraction at least `0.75`, no single fold contributing more than 50%
of improvement and non-negative assumed-cost top-30 excess return. Passing these numbers still
cannot override source readiness or the missing P6 evidence; LightGBM additionally requires
strictly positive Brier improvement over the linear baseline. The v1 promotion assessment fixes
`source_eligible=false`, `operational_eligible=false`, `effective_status=DISABLED` and
`execution_authorized=false` even after a future P6-backed statistical gate passes or a caller
supplies the reserved `TRUSTED_REAL_OOS` label. AUC or accuracy alone is insufficient. Authoritative metric
definitions are in the
[scikit-learn model-evaluation guide](https://scikit-learn.org/stable/modules/model_evaluation.html),
and rank IC uses the [SciPy Spearman definition](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.spearmanr.html).

### 8.6 Content-addressed evidence and abstention

The implemented source gate, feature schema/rows/panel, session sequence, return observations,
label rows/panel, fold plan, linear-model parameters, LightGBM model text, calibration parameters
and promotion assessment are strict research objects identified from canonical semantic
content. Linear and calibration objects are JSON-safe; the LightGBM artifact binds its native
text hash and library version. The compact local store atomically publishes canonical JSON
under the closed `experiments/models/calibration/reports/<artifact_id>/artifact.json` paths,
supports exact-idempotent concurrent publication, and rejects changed bytes, symlinks, traversal
and mutable `latest` paths. It is not Gold or a mutable serving/champion registry. These hashes
establish integrity, not source acceptance, historical coverage or alpha value. No pickle/joblib
payload is accepted; see the
[scikit-learn persistence security/version constraints](https://scikit-learn.org/stable/model_persistence.html).

The implemented source/label contracts already abstain on missing features, degraded source
quality, an incomplete official session/label chain, survivorship-unsafe benchmark construction
and schema/artifact mismatch. A live feature/prediction/calibration drift monitor is not yet
implemented. When added, drift must be warning evidence rather than proof of harm and must never
trigger automatic promotion or retraining. The report remains explicit that the rules-based
ranking path, not P7, owns the current actionable output.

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

The v1 portfolio ledger is an exact-close contract: `state_as_of` is 15:00 Asia/Shanghai,
valuation marks and the latest NAV belong to that session, and no lot may be acquired after
the state date. Flow-adjusted NAV uses an end-of-session external-flow convention:

```text
adjusted_nav_t = adjusted_nav_(t-1) × (nav_t - external_flow_t) / nav_(t-1)
```

The first row is a zero-flow raw-NAV anchor. A complete-history attestation is still bounded by
minimum observation/span and maximum-gap policy gates; failure invokes the most conservative
configured exposure multiplier rather than interpreting a truncated series as zero drawdown.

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

Current and T+1-sellable weights retain their exact marked ratios; only strategic target
vectors use the policy weight quantum. The plan is replayed from a sell-only intermediate
state. Each incremental add must remain within settled-cash, single-name, issuer, sector,
correlation-cluster, liquidity, total-exposure and weighted-risk limits, and the serialized
result recomputes the same post-plan checks.

## 12. Evidence and Explanation Contract

Each action stores:

- action and prior action;
- target weight range, not fake precision;
- market regime and exposure band;
- sector rank/stage;
- stock score and component contributions;
- portfolio-fit score and binding constraints;
- data-quality/freshness;
- evidence references for announcements/news;
- bull/base/bear scenario;
- thesis invalidation conditions;
- execution feasibility;
- policy and data versions.

P8 v1 deliberately stores no probability, model or calibration field. Forecast V1 remains a
separate disabled research branch; changing any P7 artifact cannot change a P8 decision hash.

Example:

```text
WATCH 600xxx.SH
Reason:
- Market: SELECTIVE_RISK_ON, exposure 50–75%
- Sector: rank 2, ADVANCING, breadth improving
- Stock: opportunity 81/100; structural low 76/100
- Portfolio: communication exposure already high; fit 42/100
- Constraint: sector cap leaves no current risk budget
Invalidation:
- sector breadth falls below threshold;
- price closes below repaired base on expanding volume;
- new fundamental/event risk is confirmed.
```

### 12.1 Historical input boundary

Policy evaluation must start from one replayed `decision-input-snapshot.v1`, never from current
dataset heads or provider calls. The input snapshot contains no score, prediction, target weight
or action. It binds exactly eleven content-addressed P1/P2/P3 roots and, for each, the explicit
expected-universe-aware scope, closed reader/resolver versions, shared UTC `decision_time`,
selected-row count and selected-row content hash. The four market scopes must match each other;
taxonomy and membership must share one taxonomy/version/level; and fundamental, corporate-action
and announcement projections must share one symbol-history range. No range may end after the
Shanghai decision date, and no selected source evidence may cross the system-as-of cutoff.

The expected-universe artifact is deterministic derived proof and may be regenerated after the
cutoff because its v1 format has no creation clock. Policy must never interpret that fact as
historical file availability. The exact security-master and calendar source refs, their
pre-cutoff manifest clocks and successful same-cutoff replay establish the universe. Snapshot
integrity also does not imply decision readiness or source coverage: v1 preserves unsupported
BSE warnings, effective AMBER data, explicit unavailable `market_rule` and
`security_trading_event` modules, and `HISTORY_COVERAGE_UNATTESTED`. Any required replay mismatch
is a hard stop before policy evaluation. A corrected input set receives a new content-addressed
snapshot with `supersedes_snapshot_id`; prior policy decisions continue to reference the
original immutable input snapshot.

### 12.2 P9 daily-operations boundary

P9 operates the policy from one immutable, already-published eleven-source P3 closure; it is
not a live acquisition path. `daily-run` binds that closure to the full portfolio ledger,
classifications, overlays, prior actions, focus symbols, freshness state, code version and
configuration hash, then rebuilds P4, P5, portfolio risk and P8 through their factory APIs.
The declared core state is checked against an age derived from the replayed daily-bar,
daily-indicator and adjustment-factor dates plus completed sessions in the pinned official
calendar; the request does not supply a trusted age counter.
The resulting JSON/Markdown report and optional P8 decision are committed under one immutable
manifest. `replay-run` makes zero network calls and must reproduce the same P3-to-P8 identities
and exact decision/report bytes. A critical failure produces a RED report with no fabricated
decision or action; replay must independently reproduce its failed stage, failure category and
report bytes rather than accepting hash consistency as causal proof.

P9 operational health has a narrow meaning:

| Health | Policy interpretation |
|---|---|
| `GREEN` | reserved for a later evidence-backed operational/P7 path; unreachable in pinned-only P9 v1 |
| `AMBER` | derived core age is within the canonical budget; P7 is not executed and remains excluded from P8 |
| `ORANGE` | derived core age is above canonical but within fallback and the request explicitly uses `STALE_ACCEPTED` |
| `RED` | a critical input, freshness or integrity condition failed; no portfolio decision or actions exist |

These levels never grant policy or execution authority. P7 remains a status-only optional side
branch: no P7 operation runs, `train-or-score` is `DISABLED/0` on a completed path and
`BLOCKED/0` after an earlier terminal failure, and no model, probability or calibration object
enters the P8 call or output. The reusable bounded-retry primitive admits
only an explicitly categorized `UPSTREAM_TRANSIENT` failure, but the pinned offline v1 runner
has no retryable provider operation. Request, integrity, critical-input, storage and
configuration failures fail closed. `daily-schedule`
only renders the eight versioned Asia/Shanghai civil-time windows from an explicit trigger
date; it neither infers exchange sessions nor installs or mutates an operating-system
scheduler.

A new `LIVE_PAPER` run additionally requires an operating date equal to the current Shanghai
date, a start inside the configured 08:30–08:40 policy window, and an open session for every
covered exchange in the pinned calendar. It still does not claim live provider ingestion.

The daily report's paper-review state is fixed to `UNASSESSED_P6_CLOCK_MISMATCH`. P8 evaluates
an 08:30 premarket decision, whereas P6 v1 accepts a signal generated at or after the close for
one next-open attempt. P9 therefore cannot relabel its decision as a P6-tested order/fill or
manufacture a realized outcome. Completed decisions remain `RESEARCH_ONLY_DEGRADED`,
`actionable=false` and `execution_authorized=false`; RED reports
instead record readiness as `UNAVAILABLE` and contain no decision.

## 13. LLM and Event Policy

The source layer preceding any LLM is immutable and PIT-bounded. Announcement corrections,
supplements, replacements and cancellation notices are additional linked documents rather than
edits; corporate-action corrections are complete atomic revisions rather than patches. Each
corporate-action snapshot binds a closed official authority to a namespaced document identity,
authority-matching reference, publication clock, media type, byte size and the lowercase
SHA-256 of authoritative bytes actually retrieved; inconsistent evidence is rejected, and a
later revision cannot reuse an earlier document identity. Exact timestamps remain exact, while
date-only evidence is conservatively unavailable until the next Shanghai day. Typed Silver
load and registered-domain admission replay exact manifest-pinned artifacts offline before
this evidence may reach a later feature pipeline. A policy or LLM consumer must additionally
enter through the exact event projections pinned by the decision-input snapshot; it may not
re-read a newer event head.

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

P10's event-evidence sidecar is **not an admitted policy feature**. It accepts
external or explicitly requested DeepSeek structured claims only after exact source-hash,
entity, quote-span and knowledge-clock checks, retains the model/prompt trace, and emits research-only
Parquet rows/cards. Quote fidelity does not establish the truth of polarity, event type or model
confidence. All event artifacts fix `policy_use_authorized=false`; P8's rules-only input contract
is unchanged. Missing, unsupported, future or stale evidence must never become a fabricated
neutral sentiment or a reason to increase exposure. PDF-derived quotes additionally bind a
pinned parser, original/derived hashes and page spans. DeepSeek transport receipts prove local
request/response consistency, not provider-signed provenance or interpretation accuracy.
Licensed live-source acceptance, semantic/lifecycle evaluation and leakage-controlled
out-of-sample incremental value remain open acceptance gates. The read-only API/UI preserves
these restrictions and never computes new policy outputs.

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

The implemented P3 event contracts do not yet satisfy the corporate-action accounting item
above. They neither reconcile adjustment factors nor calculate execution eligibility, tax,
cash-ledger entries, adjusted cost or inventory changes. P6 must add and independently validate
that state transition before a corporate-action-sensitive backtest can be promoted.

### 14.1 P6 v1 executable research contract

The implemented P6 v1 boundary is a deterministic offline mechanics engine, not a promotion of
the current P3/P5 data closure. Its sole event simulator accepts strict, immutable records and
uses the following fixed sequence: a signal generated no earlier than the exchange close is
attempted once at that security's explicitly linked next open session; sells run before buys;
T+1 lots, suspension evidence, the raw effective security classification, market-rule history,
security-event history, unadjusted bar, PIT fee schedule, exact-prior-open capacity evidence and
dedicated opening-call-auction evidence are then evaluated before any state mutation. That
evidence declares its source reference/content digest, observation window, executable price
envelope and side-specific buy/sell share availability; the window must lie wholly within the
30 minutes before the official open. A DAY intent never rolls to a later session. Every native
evidence clock is bounded by the request's explicit replay cutoff, and every supplied open
session must have closed by that cutoff; post-cutoff data versions are invalid inputs even when
their economic event date is historical. The request also binds source reference and content
digest for the entire signal batch, including an empty research batch.

Fee statutes and broker commission are effective-dated source/policy records rather than
constants in execution code. Capacity is floored to the security's effective lot size from a
lagged median amount, and slippage is a capped function of lagged volatility and participation;
buy prices round up and sell prices down to the matched rule tick. Actual execution-price
notional—not only benchmark-open notional—must remain within the participation limit. A positive
fill also requires side-specific opening share availability and must lie inside its independent
opening price envelope; the daily high/low alone never authenticates an opening fill. A modeled
price outside the opening envelope or legal price band is rejected, not clipped. Absence of a suspension or
corporate-action row means clear only when the corresponding negative coverage is explicitly
complete. One-price adverse limits and adverse-limit opens without queue evidence are no-fill
events. Full-day suspended or zero-volume holdings carry one explicit prior raw mark and are
labelled stale. A held symbol whose next raw `pre_close` differs from that prior raw mark fails
closed because v1 has no authorized corporate-action ledger that could explain and book the
apparent ex-rights discontinuity.
Each completed fill produces one cash-quantum-aligned settlement delta; that same delta changes
cash and becomes the buy lot's book cost or the sell proceeds used by portfolio accounting.
All simulation, execution and validation arithmetic runs under one fixed Decimal context;
canonical decimal hashing derives directly from coefficient/exponent tuples and is independent
of the caller thread's active precision. Request coefficients and share counts have explicit
bounds. The effective rule's minimum price remains mandatory even when an accepted security
event removes the ordinary daily percentage band; a model price below that floor cannot fill.

Results expose order-level reasons, requested/eligible/filled shares, fee components, slippage,
participation and capacity plus daily cash, positions, NAV, gross turnover, total cost,
share-weighted and order-level fill ratios and drawdown. They are content-addressed, bind a
canonical hash of the complete input request plus its replay cutoff, preserve that cutoff as the
knowledge boundary, and bind final portfolio `state_as_of` to the exact official close of the
last replayed session. Valuation provenance may be published after the economic close but must
be available by the replay cutoff. Results defensively recompute accounting identities and fix
`execution_authorized=false`. The
Arrow-shaped research adapter performs schema validation and order translation only, then calls
the same simulator; it cannot create an alternate frictionless fill path.

Canonical request, signal-source, evidence and result hashes are deterministic content-integrity
identities, not signatures and not independent proof that a declared source was accepted. A
self-consistent rehash cannot promote input; real use must verify source artifacts against
externally pinned accepted manifests and source-specific admission rules.

Only a closed synthetic fixture may report `SYNTHETIC_VALIDATED`. Real-data modes are forced to
`RESEARCH_ONLY_DEGRADED` in v1 because `decision-input-snapshot.v1` is a single cutoff, fixes
historical coverage as unattested, and does not bind market-rule or security-event roots.
Moreover, `corporate_action_pit.v1` has no tax/cash/inventory/cost authority. Unresolved actions
block orders, and one affecting a held position stops NAV calculation. Real historical
promotion requires a separate longitudinal backtest-input artifact, accepted official rule and
event history, independently reconciled corporate-action accounting, externally verified source
manifests and replayable Gold output.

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

P9 now supplies an immutable daily run/stage/decision journal for future monitoring, but it
does not populate realized-outcome evidence and its engineering tests are not longitudinal
operating evidence. The Week 11 gate still requires five consecutive trading-day dry runs
without manual code edits, and the MVP promotion gate below still requires 20+ consecutive
paper runs. Neither sequence is claimed by the implementation itself. P6 outcome comparison
remains unassessed until its clock and source evidence can be bound independently.

The planned P7 monitor will compare a recent unlabeled window with its frozen training reference
and a later mature-label window with frozen OOS behavior; this live monitor is not part of the
current slice. Schema/source/PIT/artifact mismatches and critical missing/stale features must
disable a future forecast immediately. Distribution tests require both multiplicity control and
an effect-size threshold; a detected shift is recorded but does not itself prove harmful model
drift. Performance/calibration failures must persist across versioned windows before model
invalidation, and no monitor may auto-promote or auto-retrain. Every current real-input forecast
is already disabled independently of these future alerts.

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

P8 remains rules-only for the current release. Forecast V1 cannot be promoted from fixture
tests: synthetic evidence validates mechanics but has no trading authority, while all present
real-input/model artifacts remain disabled because their historical-universe, independent
benchmark and source-acceptance prerequisites are open. A later policy version may consume a
forecast only after per-horizon OOS probability, calibration, rank/precision and P6 cost gates
all pass and the owner explicitly approves the separately versioned integration.

P9's immutable runner, replay, degradation and journal contracts complete the engineering
stage only. They do not satisfy the five-day rollout check, the 20-day promotion criterion or
any live-provider, P6-review, order or execution requirement.

## 19. Research Foundations

The design draws on, but does not blindly copy:

- cross-sectional momentum: Jegadeesh & Titman (1993), DOI `10.1111/j.1540-6261.1993.tb04702.x`;
- time-series momentum: Moskowitz, Ooi & Pedersen (2012), DOI `10.1016/j.jfineco.2011.11.003`;
- short-horizon reversal/liquidity pressure: Lehmann (1990), DOI `10.2307/2937816`;
- volatility-managed exposure: Moreira & Muir (2017), DOI `10.1111/jofi.12513`;
- probability calibration: [Niculescu-Mizil & Caruana (2005)](https://icml.cc/Conferences/2005/proceedings/papers/079_GoodProbabilities_NiculescuMizilCaruana.pdf), DOI `10.1145/1102351.1102430`;
- chronological financial-ML evaluation and regularized/nonlinear model comparison:
  [Gu, Kelly & Xiu (2020)](https://academic.oup.com/rfs/article/33/5/2223/5758276);
- A-share-specific nonlinear prediction, liquidity and transaction-cost evidence:
  [Gu, Zhang & Zhou, *Machine Learning in the Chinese Stock Market*](https://www.sciencedirect.com/science/article/pii/S0304405X21003743);
- A-share anomaly evidence, which indicates value/risk/reversal evidence can differ from mature-market momentum/quality results: Jansen, Swinkels & Zhou (2021), DOI `10.1016/j.pacfin.2021.101607`;
- China price-limit and T+1 literature, which supports modeling market microstructure rather than assuming frictionless fills.

The detailed evidence-to-strategy map is maintained in `docs/research/ACADEMIC_STRATEGY_MAP.md`.
