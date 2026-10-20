# Academic Evidence → Project Decision Strategy Map

**Question:** which ideas have academic support, which are common in open-source quant engineering, and which actually belong in this project’s MVP?

## 1. Evidence Standard

The project separates three claims:

1. **Academic evidence** — a relation was documented in a particular market/sample/method.
2. **Engineering convention** — a feature or optimizer is easy and popular to implement.
3. **Project promotion** — the relation survives our A-share, PIT-safe, cost-aware, walk-forward tests and improves the full decision pipeline.

Only the third claim permits nonzero production weight. Academic publication is a hypothesis source, not an automatic trading rule.

## 2. Strategy Map

| Strategy/theory | Academic evidence | Common GitHub implementation | A-share concern | MVP decision |
|---|---|---|---|---|
| Cross-sectional momentum | classic 3–12 month winner/loser continuation evidence | rank trailing returns, long top quantile | China evidence is less stable and can shift toward reversal; long-only and limits alter implementation | **Use as relative-strength component, not standalone strategy** |
| Time-series momentum/trend | own past return/trend persistence across many asset classes | MA crossovers, breakout and sign of trailing return | stock-level results and volatility scaling are debated; A shares have policy/regime breaks | **Use for market/sector trend state, modest stock weight** |
| Short-term reversal | one-week/short-horizon reversals linked to liquidity pressure/overreaction | RSI/oversold/bottom fishing | falling knives, limit-down cascades, T+1 and illiquidity make naive reversal dangerous | **Use only with repair/liquidity/quality confirmation** |
| Value | broad evidence that cheap characteristics relate to future returns | low PE/PB/PS ranking | industry composition, SOEs, cyclicality and accounting timing; cheap can reflect distress | **Context and medium-horizon quality-adjusted input** |
| Quality/profitability | profitability, safety and investment quality have international evidence | ROE/margin/growth/composite quality score | A-share quality evidence can be weaker; revisions and reporting lags matter | **Risk filter and stabilizer before strong alpha claim** |
| Low volatility / high-idiosyncratic-vol penalty | high idiosyncratic volatility has often been associated with lower subsequent returns | inverse-vol weights, low-beta screens | speculative small caps and limit behavior amplify nonlinear tail risk | **Core risk penalty and sizing input** |
| Volatility targeting | reducing exposure in high-volatility states can improve risk-adjusted results in studied portfolios | target-vol scaling | leverage is unavailable/undesired; fast de-risk/re-risk can churn | **Use only to reduce exposure, with caps and hysteresis** |
| Market breadth | practitioner/market-internals evidence; theoretically measures participation | % above MA, advance/decline, highs/lows | universe and suspension/listing history can bias breadth | **Core Market Regime input** |
| Sector rotation | momentum/relative strength and business-cycle rationale | rank sector returns and breadth | policy/news-driven rotations, current-membership leakage and concentrated leaders | **Core, but with breadth/stage and historical membership** |
| Risk parity / risk budgeting | diversification by risk contribution rather than capital | inverse-vol, ERC, HRP | correlation instability and small portfolios; sector clusters dominate | **Core sizing baseline with hard caps** |
| Mean-variance optimization | foundational portfolio theory | expected return + covariance optimizer | highly unstable weights and noisy expected returns | **Diagnostic/challenger only** |
| Black-Litterman | combines equilibrium prior, views and view uncertainty | PyPortfolioOpt BL examples | defensible A-share prior and calibrated views are not ready | **Defer** |
| Gradient-boosted trees | nonlinear interactions can improve cross-sectional prediction | XGBoost/LightGBM on technical/fundamental features | high overfit risk, labels overlap, low signal-to-noise | **LightGBM challenger after Logistic baseline** |
| Deep neural networks | flexible nonlinear prediction; some large-sample studies | LSTM/Transformer return models | insufficient clean data, nonstationarity, weak interpretability | **Reject for MVP** |
| Probability calibration | classifier scores often need Platt/isotonic calibration | `CalibratedClassifierCV`, reliability plots | calibration changes by regime and base rate | **Mandatory for displayed probabilities** |
| Ensemble | model averaging can reduce model-specific error | average/vote multiple models | correlated models can create false confidence | **Small diversity-aware ensemble later** |
| Meta-labeling | secondary model decides whether to act on a primary signal | popular in financial ML projects | easy to add leakage and overfit; needs enough independent events | **Defer until primary policy is stable** |
| Reinforcement learning | sequential decision framework | DQN/PPO trading agents | reward misspecification, unrealistic environment/fills, sample inefficiency | **Reject through MVP/V1** |

## 3. Cross-Sectional Momentum

Jegadeesh and Titman (1993) document positive returns to buying past winners and selling past losers over intermediate horizons. The insight is useful, but this project is long-only and operates in a different market structure.

### Project translation

Use multi-horizon **relative strength** rather than a direct winner-minus-loser portfolio:

- 20/60/120-day excess return versus market;
- excess return versus industry;
- volatility-adjusted rank;
- persistence and recent acceleration;
- skip or downweight very short-term return where reversal/liquidity effects dominate;
- penalize extreme overextension and blow-off turnover.

### Why not a pure momentum strategy

China A-share studies report weaker or time-varying momentum and meaningful reversal. A 2021 anomaly review finds stronger evidence for value, risk and reversal categories than for many size/quality/past-return signals, except residual momentum/reversal. A 2023 study reports that momentum/reversal behavior evolves over time and that medium-term momentum may disappear in some samples.

Therefore momentum is a **ranking family conditioned on regime, sector stage and liquidity**, not the project’s single thesis.

## 4. Time-Series Momentum and Trend

Moskowitz, Ooi and Pedersen (2012) document return persistence across futures, while later work questions how much comes from volatility scaling and statistical design.

### Project translation

Use trend mainly to identify state:

- market index above/below long trend;
- sector trend persistence;
- MA slopes rather than crossover events alone;
- drawdown and breakout/retest context;
- breadth confirmation.

This is appropriate for `Market Regime` and `Sector Stage`. It receives less stock-level weight because individual A-share returns can be dominated by idiosyncratic events and daily-limit mechanics.

## 5. Short-Term Reversal

Lehmann (1990) and related literature link short-horizon reversals to liquidity pressure and overreaction. China-specific evidence also supports meaningful reversal, but that does not justify buying every decline.

### Project translation: Structural Low

A reversal candidate needs:

- low-to-middle price location;
- trend repair or higher low;
- volatility contraction/base formation;
- relative strength versus sector/index;
- healthier up-volume/down-volume asymmetry;
- no fundamental distress or liquidity veto.

This converts reversal from “oversold” into **conditional repair after pressure**.

## 6. Value and Quality

Value is used as a valuation context and medium-horizon return/risk input. Quality uses profitability, operating stability, cash conversion, leverage/safety and investment discipline.

### MVP quality design

Prefer a few robust, PIT-safe metrics:

- ROE/ROA or operating profitability;
- gross/operating margin level and stability;
- operating cash flow relative to profit;
- leverage and interest coverage;
- revenue/profit growth consistency;
- dilution/capital expenditure context where available.

Avoid a 50-metric “fundamental factor zoo.” Financial statement features need publication and revision times; the latest restated value cannot be used historically.

### Role in decision policy

- hard distress veto;
- stock-score stabilizer;
- sector/stock tie-breaker;
- size/volatility quality control;
- not a precise short-term timing signal.

## 7. Low Volatility and Volatility Management

Ang, Hodrick, Xing and Zhang document poor average returns for high-idiosyncratic-volatility stocks in their samples. Moreira and Muir show that reducing portfolio risk when volatility is high can improve risk-adjusted performance for studied factors.

### Project translation

- penalize extreme idiosyncratic/downside volatility;
- size positions by inverse risk within strict bounds;
- reduce total exposure in high-volatility/stress regimes;
- monitor correlation spikes and downside semivolatility;
- never lever the portfolio to force a target volatility;
- use hysteresis so a one-day volatility spike does not cause full churn.

This is one of the strongest reasons to make `Market Regime` and `Portfolio Risk` first-class modules rather than appendices to stock prediction.

## 8. Breadth and Sector Rotation

Breadth is not treated as a magical factor. It measures whether an index/sector move is supported by many constituents.

### Core features

- percentage above MA20/60/120;
- advancing versus declining stocks;
- new highs versus new lows;
- median constituent excess return;
- up-volume/down-volume participation;
- leadership concentration;
- breadth-price divergence.

### Sector rotation policy

Use relative strength only when it is supported by breadth and trend quality. A sector with high return but one-stock leadership and deteriorating median constituent behavior is labeled `EXTENDED` or `WEAKENING`, not automatically preferred.

Historical industry membership is mandatory. Applying current constituents backward creates survivorship and classification leakage.

## 9. Portfolio Theory

### 9.1 Risk budgeting is the default

For a small personal portfolio, risk budgeting gives predictable behavior:

- regime sets total exposure;
- sectors receive bounded budgets;
- stocks receive inverse-risk/conviction allocations;
- correlation clusters and liquidity reduce weights;
- hard caps and cash buffer dominate.

### 9.2 Mean-variance limitations

Sample expected returns and covariances are noisy; small estimation changes can produce extreme weights. The project may later compare:

- covariance shrinkage;
- constrained minimum variance;
- equal risk contribution;
- hierarchical risk parity;
- CVaR allocations.

The optimizer must be a challenger with turnover/liquidity constraints, not an authority.

### 9.3 Black-Litterman

Black-Litterman improves the behavior of optimization by starting with equilibrium-like returns and blending views according to confidence. It becomes useful only after the system can defend:

- a market-cap/benchmark prior;
- view definitions;
- calibrated view confidence;
- stable covariance;
- portfolio constraints.

Those prerequisites are not available in MVP, so BL is deferred.

## 10. Machine Learning

Gu, Kelly and Xiu show that nonlinear ML can improve asset-pricing predictions in large empirical settings and that important signal families include momentum, liquidity and volatility. They also emphasize regularization and out-of-sample evaluation; their results do not imply that deep learning is automatically best for a small personal dataset.

### Required model ladder

1. base rate / naive benchmark;
2. regularized Logistic/Ridge;
3. LightGBM challenger;
4. small calibrated ensemble if challenger adds stable value;
5. deeper models only after data scale and repeated OOS evidence justify them.

### Why Logistic first

- exposes sign and coefficient stability;
- reveals whether the data contains useful linear structure;
- provides a strong calibration baseline;
- makes leakage and preprocessing mistakes easier to detect;
- prevents a boosted tree from hiding a broken data pipeline.

### Evaluation

- group every cross-section by signal session and use a chronological expanding
  train/calibration-fit/calibration-select/test plan;
- purge earlier rows whose 3/5/10/20-session forward-label interval overlaps a later block and
  apply an official-session embargo; a fixed row gap is not a substitute;
- record feature `decision_time`/`as_of_date` separately from label `available_at`; incomplete
  labels remain explicitly unavailable;
- report OOS-row Brier/log loss and improvement versus the training-fold base rate, plus
  the frozen fixed-width 10-bin ECE/reliability evidence rather than accuracy only;
- report daily rank IC, precision@K/lift, realized net excess return, turnover and P6
  cost/fill evidence;
- compare folds and regimes and keep the final test block frozen;
- monitor feature, prediction and calibration drift without treating distribution shift as
  automatic proof of performance loss.

This follows chronological financial-ML evaluation rather than random panel-row splitting;
see [Gu, Kelly & Xiu (2020)](https://academic.oup.com/rfs/article/33/5/2223/5758276). The
project's label-aware purge is stricter than scikit-learn's fixed-sample
[`TimeSeriesSplit(gap=...)`](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html).

## 11. Probability Calibration

Niculescu-Mizil and Caruana (2005) show that common classifiers may produce distorted probabilities and that Platt scaling or isotonic regression can improve calibration.

Project rule:

- raw LightGBM score is not a probability;
- Platt is the default; isotonic requires a sufficiently large later calibration partition
  containing both classes;
- calibration uses validation-only predictions and never the frozen test block;
- default integer/`None` `CalibratedClassifierCV` folds are prohibited for this panel because
  they are not chronological;
- calibration is monitored by horizon and regime;
- Brier and log loss determine probabilistic value; ECE and reliability diagrams diagnose
  calibration but ECE is bin-sensitive and never the sole gate;
- probabilities are hidden/disabled when reliability deteriorates;
- decision policy may use calibrated probability buckets, not false two-decimal precision.

The implementation constraints follow the official
[scikit-learn calibration guide](https://scikit-learn.org/stable/modules/calibration.html),
[CalibratedClassifierCV contract](https://scikit-learn.org/stable/modules/generated/sklearn.calibration.CalibratedClassifierCV.html)
and [Niculescu-Mizil & Caruana (2005)](https://icml.cc/Conferences/2005/proceedings/papers/079_GoodProbabilities_NiculescuMizilCaruana.pdf).

## 12. Ensembles and Meta-Labeling

### Ensemble

A useful ensemble needs model diversity. Combining five variants of the same features/tree model does not create five independent opinions. Start with Logistic + LightGBM, calibrate separately and combine only when their errors are complementary.

### Meta-labeling

A secondary model can estimate whether a primary signal should be acted upon, but it introduces another label/purge/calibration layer. It is deferred until:

- primary signals are frozen and generate enough events;
- entry/exit definitions are stable;
- realistic fills exist;
- the second model can be evaluated on truly later data.

## 13. A-share Microstructure Implications

Academic signal results must be translated through:

- T+1 selling constraint;
- board/risk-warning price-limit regimes;
- suspensions and resumptions;
- one-price limit and failed-fill risk;
- lot size and fees;
- retail attention/herding and policy events;
- limited shorting for an ordinary investor;
- changing listing/board rules;
- high turnover and sector-theme concentration.

Studies of China’s price limits reach mixed conclusions: some find stabilization benefits, while others find delayed price discovery, next-day reversal or destructive behavior. The engineering conclusion is not to choose a side; it is to model limit hits and fill feasibility explicitly and test behavior around them.

T+1 also means a new position cannot be treated as freely reversible on the same day. Position sizing and adverse-excursion analysis must acknowledge this overnight risk.

## 14. Final MVP Strategy

### Layer 1 — Market exposure

Transparent regime score + volatility/drawdown overlay.

### Layer 2 — Sector preference

Relative strength + breadth + trend quality + turnover + modest PIT fundamentals/events.

### Layer 3 — Stock candidates

Tradability/quality filters + relative strength + trend repair + structural-low + volume quality.

### Layer 4 — Forecast challenger

Separate regularized Logistic probabilities and Ridge continuous-return/rank estimates for
3/5/10/20 official trading sessions, followed by a lazy optional calibrated LightGBM
challenger. Stock and benchmark series are independent and share the same official session
chain. The current `equal_weight_effective_universe_daily.v1` comparator is research-only and
survivorship-blocked; no CSI data implementation is claimed. All real-input models remain
disabled, synthetic evidence cannot grant trading authority, and P8 stays rules-only.

### Layer 5 — Portfolio fit

Risk budget + inverse volatility + sector/correlation/liquidity penalties + hard caps.

### Layer 6 — Action

Deterministic state machine with target range, hysteresis, data-quality gates and invalidation conditions.

This is deliberately a **multi-layer decision policy**, not a single alpha factor and not an end-to-end neural trading agent.

## 15. Research Queue

Order of empirical testing:

1. market regime and volatility/drawdown overlay;
2. sector relative strength plus breadth/stage;
3. liquidity/tradability filters;
4. stock relative strength and trend repair;
5. structural-low interactions;
6. quality and valuation stabilizers;
7. forecast baseline and calibration;
8. portfolio risk budgeting;
9. structured announcement/event features;
10. optimizer/meta-labeling/deeper ML challengers.

A later item cannot be pulled forward merely because it is technically exciting.

## 16. Key References

- Jegadeesh, N. & Titman, S. (1993), “Returns to Buying Winners and Selling Losers,” *Journal of Finance*, DOI `10.1111/j.1540-6261.1993.tb04702.x`.
- Moskowitz, T., Ooi, Y. H. & Pedersen, L. H. (2012), “Time Series Momentum,” *Journal of Financial Economics*, DOI `10.1016/j.jfineco.2011.11.003`.
- Lehmann, B. (1990), “Fads, Martingales, and Market Efficiency,” *Quarterly Journal of Economics*, DOI `10.2307/2937816`.
- Ang, A., Hodrick, R., Xing, Y. & Zhang, X. (2006), “The Cross-Section of Volatility and Expected Returns,” *Journal of Finance*, DOI `10.1111/j.1540-6261.2006.00836.x`.
- Moreira, A. & Muir, T. (2017), “Volatility-Managed Portfolios,” *Journal of Finance*, DOI `10.1111/jofi.12513`.
- Black, F. & Litterman, R. (1992), “Global Portfolio Optimization,” *Financial Analysts Journal*, DOI `10.2469/faj.v48.n5.28`.
- [Niculescu-Mizil, A. & Caruana, R. (2005), “Predicting Good Probabilities with Supervised Learning,” ICML](https://icml.cc/Conferences/2005/proceedings/papers/079_GoodProbabilities_NiculescuMizilCaruana.pdf), DOI `10.1145/1102351.1102430`.
- [Gu, S., Kelly, B. & Xiu, D. (2020), “Empirical Asset Pricing via Machine Learning,” *Review of Financial Studies*](https://academic.oup.com/rfs/article/33/5/2223/5758276), DOI `10.1093/rfs/hhaa009`.
- [Gu, S., Zhang, Y. & Zhou, G., “Machine Learning in the Chinese Stock Market”](https://www.sciencedirect.com/science/article/pii/S0304405X21003743), *Journal of Financial Economics*.
- [Roelofs et al. (2022), “Mitigating Bias in Calibration Error Estimation”](https://proceedings.mlr.press/v151/roelofs22a.html), AISTATS.
- Asness, C., Frazzini, A. & Pedersen, L. (2019), “Quality Minus Junk,” *Review of Accounting Studies*, 24, 34–112.
- Jansen, M., Swinkels, L. & Zhou, W. (2021), “Anomalies in the China A-share Market,” *Pacific-Basin Finance Journal*, DOI `10.1016/j.pacfin.2021.101607`.
- Li, B., Liu, Z., Teka, H. & Wang, S. (2023), “The Evolvement of Momentum Effects in China,” *Research in International Business and Finance*, DOI `10.1016/j.ribaf.2022.101833`.
- Chen, T., Gao, Z., He, J., Jiang, W. & Xiong, W. (2018), “Daily Price Limits and Destructive Market Behavior,” *Journal of Econometrics* / NBER WP 24014.
- Liu, Y. & Zeng, T. (2018), “Does the T+1 Rule Really Reduce Speculation?” *Accounting & Finance*, DOI `10.1111/acfi.12330`.
