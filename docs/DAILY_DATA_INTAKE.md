# Daily source intake

`intake prepare` bridges explicit published sources to P3. It replays each supplied
manifest, checks the cutoff and current market range, and reports every missing
dataset. Only all eleven datasets plus the manifest-attested expected universe can
call the existing P3 snapshot factory. Partial input is never a P3 snapshot or a
successful P9 run.

## Monthly and single-stock research

月度价值研究先固定当月最后一个交易日和当日股票清单，再核对指标。以下命令可独立运行，默认无需 CSMAR 许可、数据库、付费令牌或大模型服务。新环境安装 Python 3.12 与 `quotes` 扩展。在现有环境中将 `--extra quotes` 加入原有的安装命令。

```bash
uv sync --locked --python 3.12 --extra quotes --no-editable
uv run --no-sync ashare-decision intake month 2025-01 --allow-network
uv run --no-sync ashare-decision intake research 000001.SZ 2025-01-27 --allow-network
uv run --no-sync ashare-decision intake replay-research RECEIPT_SHA256
```

用月报的 `trade_date` 查询候选股。命令输出为分行 JSON。第一行列出本次要查的数据源与接口，每组首份通过校验的数据以 `PREVIEW` 标识。`FINAL` 行记录结果、每次尝试的耗时和来源。用实际的 `receipt_sha256` 代替上面的占位符即可离线重放。月报和单股报告统一保存在 `data/reports/public-research/`，文件名为规范 JSON 的 SHA-256。

使用 `warehouse sync` 可将已有收据离线入库。在采集命令上加 `--store` 时，完成入库后还会输出 `STORED`。详见[研究仓库操作说明](RESEARCH_WAREHOUSE.md)。

| 输出 | 如何使用 |
| --- | --- |
| `report_path` | 中文 Markdown。看可用范围、单源数据、冲突、错误与耗时。 |
| `csv_path` | 仅当有可用的主板交易清单时生成。证券代码包含交易所后缀，各指标紧邻一列来源，缺项或冲突留空。 |
| `receipt_path` | 规范 JSON 是核对依据。保留请求范围、标准化观测、时间、已脱敏错误、规则版本与复核结果，不存用户凭据。离线重放校验哈希并从观测重新计算。 |
| `status` | `COMPLETE` 表示计划内请求和预期字段齐备，退出码 0。清单差异、缺项或请求失败可得到 `PARTIAL`。冲突为 `CONFLICT`，无法取得有效结果为 `UNAVAILABLE`。后三种返回 2，均保留记录。范围、存储或摘要校验失败返回 1。 |

网络开关默认关闭，缺少 `--allow-network` 时不会发出请求。单项失败时，系统既不使用邻日数据也不把缺项填零。公开来源可能改版、超时或限流。即使状态为 `COMPLETE`，单源字段仍只表示该供应商的观测。回放核对的是本地保存的规范数据，不能证明供应商发布过这些数字，也不会补造历史披露时间。所有研究路径均标记 `policy_use_authorized=false`，不发布正式 P2/P3 数据，不触发仓位动作。

### Monthly review

```mermaid
flowchart TD
  M[已结束月份] --> C1[深交所日历]
  M --> C2[BaoStock 日历]
  C1 --> C{逐日一致且有交易日}
  C2 --> C
  C -->|否| B[保存缺口或冲突并停止]
  C -->|是| D[最后交易日]
  D --> U[BaoStock 交易状态]
  D --> E[东方财富批量估值]
  D -. 显式启用 .-> T[Tushare daily_basic]
  U --> R[按日期和证券代码核对]
  E --> R
  T --> R
  R --> S[全量证据与覆盖差异]
  R --> L[主板交易清单与逐字段来源]
  L --> Q[按代码单独查询估值、行情、两融、利率和公告]
  Q --> F[分组预览后核对冲突并保存独立报告]
```

`public-month.v1` 只接受按上海时间已结束的自然月。先并发查[深交所](https://www.szse.cn/api/report/exchange/onepersistenthour/monthList)和 [BaoStock](https://baostock.com/mainContent?file=DailyUpdates.md) 日历，每源 15 秒。任何一天不一致、缺一份日历或没有交易日时，不启动第二阶段。通过后才按最后一个交易日并发请求以下资料，每项最多 45 秒。

| 资料 | 来源与规则 |
| --- | --- |
| 交易清单 | BaoStock 的 `query_all_stock(day=...)`。核对指定日期回显及交易状态。按代码段统计沪深主板、创业板和科创板。排除北交所、B 股、基金、指数和已识别的存托凭证。保留停牌证据，只有交易状态为 1 的主板股票进入 CSV。 |
| 月末估值 | [东方财富估值表](https://akshare.akfamily.xyz/data/stock/stock_valuation.html)的底层报表 `RPT_VALUEANALYSIS_DET`。按日期过滤、证券代码排序，每页至多 5,000 行、最多 3 页。校验页数、总行数、排序、重复记录、证券代码和交易日。任一页失败则放弃该源的整批值。 |
| 可选复核 | 已有授权时在本机通过环境变量提供 `TUSHARE_TOKEN`，并向 `intake month` 显式追加 `--with-tushare`。只在专用采集子进程读取令牌，向[固定 HTTPS 接口](https://tushare.pro/document/1?doc_id=130)发送一次 [daily_basic](https://tushare.pro/document/2?doc_id=32) 请求。达到 6,000 行上限或出现更多页标记时拒收。缺少令牌、权限或响应时，其他来源继续完成。 |

交易清单和指标以当日全部正常交易的沪深 A 股为对照。查看 `indicator_coverage`、`missing_indicators`、`extra_indicators` 和 `indicator_missing_fields`。若未取回交易清单，`indicator_coverage_checked=false`，不从有价格的股票倒推交易资格。板块由历史代码段筛选，实际上市、风险警示、退市状态、账户权限和最小买入预算仍需在选股层单独验证。

同一指标的两源比较采用十进制数。收盘价要求完全一致，PE TTM、PS TTM 容差为 0.00005 倍，总市值为 0.5 元。这些是版本化舍入容差，尚未按供应商长期误差校准。容差内优先保留东方财富原始精度，缺项可由 Tushare 补全。Tushare 总市值从万元转为元，换手率为百分数。普通 `pb` 与最近季度 `pb_mrq` 并列。冲突字段隔离并保留双方原值，其他字段可用。负市盈率按原值记录，不能据此直接认定低估。

### Single-stock review

`public-stock.v1` 对同一标的和同一天启动 11 项查询，每项独立计时 15 秒。单股和月度路径都采用隔离进程，保存各自真实采集时间。首份有效结果用于预览，先到不增加最终权重。

| 资料 | 核对方法 |
| --- | --- |
| 未复权日线 | 四个行情来源按下节规则核对。单独保留 `quote_status`。 |
| 估值与换手 | [BaoStock](https://baostock.com/mainContent?file=DailyUpdates.md) 与[东方财富](https://akshare.akfamily.xyz/data/stock/stock_valuation.html)核对 PE TTM、PB MRQ、PS TTM。绝对差超过 0.000001 倍则隔离该项。相符时优先采用有交易状态、复权标记的 BaoStock。换手率来自 BaoStock，总市值来自东方财富。 |
| 融资融券 | 按交易所选[上交所](https://www.sse.com.cn/market/othersdata/margin/detail/)或[深交所](https://www.szse.cn/disclosure/margin/margin/index.html)。融资买入、余额用元，融券卖出用股。上海另有融资偿还，深圳按原表亿元和万股换算，保留原有舍入限制。空表不能证明零交易。 |
| 订单规模 | [东方财富资金流](https://data.eastmoney.com/zjlx/detail.html)仅核对最近至多 120 行内的指定日期。资金流分类不能识别买方身份，不能替代逐笔成交。 |
| 宏观利率 | [中债](https://yield.chinabond.com.cn/cbweb-mn/pgxh/showHistory) 1 年和 10 年国债、[美国财政部](https://home.treasury.gov/treasury-daily-interest-rate-xml-feed) 2 年和 10 年国债。各自使用当地日期和百分数，两个市场不能互为补值。同日美债不能作为当日 A 股收盘时已知的输入。 |
| 公告索引 | 通过[巨潮资讯](https://www.cninfo.com.cn/new/commonUrl?url=disclosure%2Flist%2Fnotice)核对发行人。回看含指定日在内的 7 个自然日，排除上海当天尚未结束的公告。超过单页 30 条时拒收。区分成功空页和请求失败，只列日期、标题和链接，不下载 PDF、不生成情绪分。 |

### Financial statement source evaluation

月末倍数用于快速核对。要复现 V/P 和 EV/EBITDA，仍需区分报表期、原始公告日、修订版本及当时可用股本。推荐按以下顺序评估后续来源。

1. 将授权的历史研究样本冻结为可选对照，固定月份、股票、交易范围、公式及数据截止时间。默认采集不读取 CSMAR。
2. 先用 Tushare 与公开源比较月末收盘价、倍数和总市值。AKShare 包装的东方财富数据与同一底层报表只算一家。异常样本回到巨潮披露逐项核对。
3. 对财务历史优先评估 [RQData 的 get_pit_financials_ex](https://www.ricequant.com/doc/rqdata/python/stock-mod) 的日期和多版本查询，再对比[聚宽的日期查询与报告期查询](https://cdn.joinquant.com/help/img/JoinQuantAPI.pdf#page=37)。以更正公告前后的同一报告期为测试样本。RQData、JQData 和 iFinD 尚未接入本路径，许可、成本和实际覆盖均需另行核验。
4. 分来源记录按月字段覆盖率、晚于截止时间才出现的记录数、同口径差值和缺项原因。完成财务口径核验后再比较两套估值排名的秩相关、候选名单重合率和换手影响。财报修订不能反写到更早的决策日。

## Public quote review

The independent public EOD path requires Python 3.12 and the `quotes` extra. No CSMAR,
Tushare, database, event model or personal provider token is needed. In a fresh checkout
run `uv sync --locked --python 3.12 --extra quotes --no-editable`. In an existing development
environment add `--extra quotes` to your usual sync flags. Reinstall the package after edits.

```bash
uv run --no-sync ashare-decision intake quote 000001.SZ 2025-01-02 --allow-network
uv run --no-sync ashare-decision intake replay-quote RECEIPT_SHA256
```

The request covers one unadjusted Shanghai or Shenzhen A share and one civil date.
The EOD cutoff is 15:30 Shanghai time on the requested date. The workflow does not
substitute an adjacent session or infer suspension from missing rows.

| Source | Observation and unit checks |
|---|---|
| [Tencent Securities](https://gu.qq.com/) | Bounded HTTPS response for the exact symbol and date. Only the unadjusted day series is eligible. Positive activity is required. Use only OHLC because native volume units may vary. |
| [Sina Finance](https://finance.sina.com.cn/) | Exact date in a rolling window of up to 1,023 unadjusted daily observations. Check the symbol-bound response. Use OHLC only. |
| [Eastmoney via AKShare](https://akshare.akfamily.xyz/data/stock/stock_quote.html) | Request daily unadjusted data, check SDK projection, date and code, multiply hands by 100, keep CNY turnover. The SDK response does not independently attest the adjustment or trading-status flags. |
| [BaoStock](https://baostock.com/mainContent?file=DailyUpdates.md) | Anonymous SDK session. Verify native symbol, session, unadjusted flag 3 and trading status 1. Use shares and CNY. |

### Reading a run

1. `STARTED` prints the scope, policy, endpoint or SDK method for each source and the
   per-source deadline. Four isolated workers start concurrently. Each gets 15 seconds
   including import and connection time. No automatic retries or credential fallback.
2. `PREVIEW` appears as soon as the first valid, positive OHLC bar is available. It is
   provisional. Malformed or empty responses cannot win. If all attempts fail, skip preview.
3. `FINAL` accounts for every attempt. The receipt stores source identifiers, timings,
   observed normalized inputs or safe failure codes, the provisional source, the final
   source and supporting sources per field, and any conflicting values. `filled` lists
   previously missing fields. `replaced` means the selected source changed, even when the
   numeric value stayed the same. `withheld` lists retracted preview fields.

Existing three-source `public-eod-review.v1` receipts replay under their original policy.
`public-eod-review.v2` ranks validated observations by number of available fields, then
BaoStock, Eastmoney, Tencent, Sina. The tie-break favors explicit status, adjustment and unit
evidence. This is a versioned heuristic, not a measured accuracy ranking. Latency affects
only the preview. Require exact decimal price agreement. A price conflict withholds all
four price fields. For share volume and CNY turnover the largest cross-source difference
must stay within both 0.1% of the smaller observation and the respective absolute cap
of 100 shares or CNY 1,000. A disputed total is withheld. No averaging or zero filling.
All six fields need at least two agreeing observations to obtain `RECONCILED`.

| Status | Meaning | Exit |
|---|---|---|
| `RECONCILED` | Six corroborated fields | 0 |
| `DEGRADED` | Complete, at least one field has only a single source | 2 |
| `PARTIAL` | Missing fields | 2 |
| `CONFLICT` | Conflicting observations withheld | 2 |
| `UNAVAILABLE` | No eligible observation | 2 |

Open `report_path` for the Chinese Markdown summary. The canonical JSON in
`data/reports/public-quotes/<receipt_sha256>.json` remains local. Pass the printed
`receipt_sha256` to `replay-quote` to verify the digest and recompute the review offline.
Replay returns the same quality status. Invalid scope, storage errors and integrity
failures return 1. CLI usage errors, including missing network consent, return 2 before
any query. A receipt preserves normalized observations and does not authenticate a
provider or archive raw network traffic. The decision clock records the actual review time.
This path does not establish historical availability or write a P2, P3 or P9 input.

## Per-symbol coverage before P3 closure

```bash
uv run --no-sync ashare-decision intake inspect-scope --request LOCAL_PREPARATION_REQUEST.json \
  --symbol 000001.SZ --symbol 001356.SZ
```

This read-only diagnostic uses the same explicit preparation-request pins, cutoff
and market range. It can replay a partial source set without inventing a missing
security master or expected universe. All eleven source slots appear in the
content-addressed JSON and Markdown report under `reports/daily-scope-audit`.
Per-symbol rows and exact missing market dates expose gaps hidden by dataset-wide
counts. Market counts use verified current logical heads with PIT filtering,
not a union of historical partitions. Domain counts are PIT-eligible history,
not resolved current values or accepted financial metric coverage.

Known official open dates form an unadjusted diagnostic baseline. Missing natural
calendar dates are separate; no listing or suspension qualification is inferred.
Zero sparse-event rows do not prove no events, and nonzero rows do not prove a
complete event population. A diagnostic never grants source acceptance or a
universe attestation, publishes a P3/P9 result, or changes a head, SQL state,
portfolio or watermark. `intake prepare` still requires the full existing closure.

## Source-observed security-master history

`security_master.observed-history.v1` is a separate, opt-in Silver schema. Each
typed observation carries its canonical master record, actual wrapper PIT clocks,
a whole-history source-profile hash and an explicit `observed_through` date.
The underlying records must still pass the unchanged full legal-lifetime history
validator. An observation bound never excuses a listing/name/status gap or a
finite last interval for a still-listed security.

`publish_observed_master_history` and `load_observed_master_history` preserve the
immutable analytical records and validate outer/nested provider, ingestion-run
and artifact clocks. `load_security_master_for_decision`, expected-universe
construction and P3 replay additionally enforce the decision date against the
source bound and actual availability. Republish time cannot refresh an old
observation. The legacy master reader rejects the new schema; its caller cannot
silently strip the bound. P3 binds explicit observed-history v2 reader/resolver
versions, while original v1 source hashes and behavior remain unchanged.

This contract establishes shape, provenance declarations and temporal eligibility,
not the truth/completeness of a source-profile claim. Actual source qualification,
independent market-population proof and all eleven P3 roots remain mandatory.
Publishing this data never registers a daily decision or advances a watermark.

## Observed public unadjusted quotes

```bash
uv run --no-sync ashare-decision csmar normalize-public-bars CAPTURE_SHA256 CALENDAR_MANIFEST_PATH CALENDAR_MANIFEST_SHA256
uv run --no-sync ashare-decision csmar replay-normalized-bars NORMALIZATION_SHA256
```

The distinct `baostock.observed-unadjusted-bundle.v1` profile consumes an already
retained anonymous SDK 0.9.4 capture. It imports no SDK and makes no network
request. The original 17 quote fields, all three captured queries, source clocks,
short terminal-page metadata and pinned SDK pagination/history implementation
hashes remain in PostgreSQL and exact Bronze. The bounded 000001.SZ quote dates
must equal every open date in an independently replayed official calendar with
complete natural-day coverage. Filled, suspended, adjusted, incomplete or
out-of-scope quote batches fail closed.

`baostock.sdk17.observed-unadjusted.primary-in-scope.v1` maps actual OHLCV and the
source reference prior close into canonical bars, retaining shares and CNY units.
The reference `pre_close` may reflect ex-rights treatment; it cannot substitute
for the prior raw close in return calculations. No binary ST flag, current
identity, indicator, factor event or return is promoted by this profile.

Publication creates an independent, typed P2 dataset root with explicit lineage,
monthly Parquet, a readable report and a content-addressed normalization receipt.
It is directly available to the existing explicit P3 source-inspection reader,
but does not change operational watermarks or the existing CSMAR dataset head.
Actual bundle observation, normalization ingestion and publication clocks are
separate; repeating an input recovers the first stored clocks even after a crash
before its final pointer. Replay is read-only and requires SQL, native capture,
calendar, Bronze, all batch/partition/commit bytes and the report. Missing state
is an error, never an instruction to repair or fetch.

These are canonical candidate bars. Full source acceptance, explicit operational
source selection, the other required datasets, all eleven P3 inputs and the
independent expected universe still gate complete daily decisions. The legacy
BaoStock cross-check, Tushare and CSMAR normalizer meanings remain unchanged.

## Pinned original nonbank financial statements

`data.providers.cninfo_nonbank_financial` and
`data.normalizers.cninfo_nonbank_financial` own a separate closed source epoch
for the retained 001356.SZ 2025 annual and 2026 interim original filings. They
require the exact document identities, original byte sizes/hashes, selected
page/parser hashes, metadata issuer/publication evidence and actual acquisition
clocks. The existing bank source epoch and its million-yuan conversion remain
unchanged. Unreviewed or revised documents require a different reviewed epoch.

`storage.cninfo_nonbank_fundamentals.publish_original_statements` accepts the
source payload and both local original PDFs. It reparses the pinned pages before
publication, retains the native two-document source in PostgreSQL/Bronze, archives
both full PDFs, and publishes the dictionary and twelve typed current-period
facts to immutable Silver. `replay_original_statements` checks the original SQL,
Bronze, PDF bytes/reparse, dictionary, facts, counts and publication lineage
without provider calls or registry writes. The first successful publication and
its ingestion time are reused on exact retry.

The source count is two documents covering six statements, separately from twelve
canonical facts. Assets use the period-end instant; income and cash flows remain
calendar-year-to-date. Amounts stay in CNY yuan with scale one. Total consolidated
net profit and profit attributable to the parent have different metric names;
neither substitutes for parent-company-only profit. Comparative columns remain
source evidence and are not published as new earlier originals. Original reported
publication dates are conservatively represented at Shanghai end of day, while
actual acquisition and later normalization clocks remain separate.

This bounded original cohort does not attest corrections, replacements or the
complete expected financial population. Publication grants no source admission,
operational registration, complete P3 snapshot, daily decision or action authority.
All eleven P3 inputs and the independent universe remain required.

## Observed public back-adjustment factors

```bash
uv run --no-sync ashare-decision csmar normalize-public-factors BAR_NORMALIZATION_SHA256 ADJUSTED_CAPTURE_SHA256 DOCUMENT_CAPTURE_SHA256
uv run --no-sync ashare-decision csmar replay-normalized-factors NORMALIZATION_SHA256
```

The separate `baostock.observed-back-factor-bundle.v1` profile requires the exact
replayed quote normalization above, its original event query, two retained
adjusted-price queries and three full-body hash-pinned official method/field
documents. It imports no SDK and performs no network requests. Every actual
quote date selects the latest original event no later than that date, with an
explicit initial anchor. Missing anchors, incomplete pages, altered SDK hashes,
changed documents or any price disagreement fail before durable publication.
Both forward and backward adjusted OHLC/reference prices must exactly equal
the raw source values multiplied by the selected native factors. The pinned
documents' conflicting direction text/comments are retained; this profile uses
only that observed, exact multiplication and event selection, without a fallback.

The primary source header remains the actual 17 quote fields. Its distinct
`baostock.sdk17.quote-driven-back-factor.v1` schema identifies quotes as drivers,
while all native factor-event rows remain intact in the source closure. The
normalizer emits one back-factor fact per actual quote. Native quote count,
original event count, adjusted-query count and canonical count are reported
separately; it never reports generated daily facts as additional API events.
No missing calendar date is synthesized and no adjusted price replaces an
unadjusted executable bar.

Publication retains the complete bundle in PostgreSQL/Bronze and creates an
independent typed monthly P2 candidate root. The existing P3 single-source
reader can inspect it as of the actual bundle observation; ingestion preserves
the later normalization clock. Exact retries recover the first SQL clocks,
including after a crash. Read-only replay requires the original quote root and
SQL evidence, all native queries, calendar, documents, Bronze, Parquet and report.
No operational registry or watermark is advanced. These provider price factors
do not attest investor distribution returns; the existing Tushare return factory
is unchanged. A separate provider return contract, complete indicator fields, risk history,
expected universe and all eleven P3 inputs still gate daily decisions/reviews.

## Observed public native daily indicators

```bash
uv run --no-sync ashare-decision csmar normalize-public-indicators FACTOR_NORMALIZATION_SHA256
uv run --no-sync ashare-decision csmar replay-normalized-indicators NORMALIZATION_SHA256
```

The `baostock.observed-daily-indicator-bundle.v1` profile replays the exact
factor normalization as an evidence parent: this already closes the original
17-field unadjusted quotes, independent calendar, pinned official field/method
documents and native verification captures. The factor does not enter any
indicator calculation. There is no SDK import, network access or silent choice
of another source. The native header and every original field remain in Bronze.

`turn` maps directly to `turnover_rate_pct` in percentage points, without dividing
by 100. `peTTM`, `pbMRQ` and `psTTM` map to signed PE, PB and PS multiples.
An exact empty string maps to null; zero stays zero. Nonfinite values, whitespace,
exponents, negative turnover and values outside the exact Arrow decimal domain
fail before writes. The eight unavailable canonical fields stay null, including
all capitalization/share fields, free-float turnover, volume ratio and dividend
yield. `pcfNcfTTM` remains raw only. No shares or capitalization are inferred from
turnover, volume, price, factors or distributions. Receipts count nonnull values
per mapped field separately from the number of canonical rows.

Publication retains the complete source bundle in PostgreSQL and Bronze and
creates a separate typed monthly P2 candidate root, available to explicit P3
single-source inspection. Its actual observation and later normalization clocks
are frozen on the first SQL capture and survive a failed publication connection.
Exact retries and read-only replay verify the entire parent chain, source bytes,
Bronze, Parquet and readable report. A missing parent or changed field-count
receipt fails closed; no replay repairs files or advances an operational head.
The native field subset is explicit: row coverage does not establish complete
indicator coverage or formal source acceptance. Security master, independent
expected universe, all eleven P3 inputs and daily decisions/reviews remain gates.

## Observed public price changes

```bash
uv run --no-sync ashare-decision csmar derive-public-price-returns FACTOR_NORMALIZATION_SHA256 DECISION_TIME_ISO8601
uv run --no-sync ashare-decision csmar replay-public-price-returns FEATURE_SHA256
```

The knowledge cutoff is required, timezone-aware and no later than the actual
clock. Publication replays the original observed quote/factor receipts, source
SQL, native pages, pinned documents and independent calendar before opening their
two exact canonical heads. It derives the distinct
`baostock-observed-back-price-ratio.v1` price-change feature across the entire
retained scope. The first observation remains a null anchor. All other values
use the previous actual unadjusted close and corresponding native factor, never
the exchange reference `pre_close`. Both source scopes must match exactly.

The independent typed feature Parquet, complete manifest and readable report
are immutable and replayable. Missing source, Parquet or report bytes cause a
read-only failure; an exact retry does not repair a completed artifact. Partial
publication can resume deterministically at the same explicit cutoff. SQL stores
no derived rows and no source head or watermark advances. This policy describes
provider-adjusted price changes only, with no investor total-return, account
return or execution authority. The original Tushare return factory remains
unchanged and rejects other providers. The research P4/P5/risk path has a separate
registered adapter: it accepts the exact public unadjusted-price/back-factor
normalization epochs only when the replayed commit, partition and batch history
all use those epochs. Provider names or just the latest head label cannot select
this path. Unknown or mixed public epochs fail closed.

The adapter retains `baostock-observed-back-price-ratio.v1` and uses the distinct
`provider_factor_adjusted_price_change.v1` Arrow schema, including explicit
provider-price semantics and no policy-use authorization. It never relabels the
provider or infers investor distribution returns. P4 lineage, P5 replay and
research risk bind that same policy; changing return policy across a previous
P4 regime state requires an explicit reset or migration. All eleven P3 inputs,
accepted source selection, master/universe proof and daily decisions stay gated.
The six-place percentage display in the report also fixes half-even rounding,
so changing the caller's Decimal rounding mode cannot change replayed bytes.

## Original bank-income normalization

After the reviewed public-statement capture has been replayed, these commands
normalize its exact original tables without another network request:

```bash
uv run --no-sync ashare-decision csmar normalize-public-statements SOURCE_CAPTURE_SHA256
uv run --no-sync ashare-decision csmar replay-normalized-statements NORMALIZATION_SHA256
```

`cninfo.original-bank-income.observed.v1` uses the externally hash-pinned
`configs/fundamental_metric_dictionary.cninfo_bank_income.v1.json`. Each original
consolidated bank income statement is one atomic three-metric projection:
`revenue`, `operate_profit`, and `net_profit`. The source currency unit is CNY
million and the explicit dictionary scale is 1,000,000. Total net profit is not
attributable-to-parent profit; comparative columns never create prior filings.

The native capture remains two statements in PostgreSQL/Bronze. Six canonical
facts are published to typed immutable Silver Parquet, alongside an exact
dictionary and a source-linked Markdown verification report. A separate
content-addressed normalization manifest binds native and canonical counts,
Bronze/dictionary/Silver/report hashes, normalization code/config identity and
the actual ingestion clock. Repeating publication replays its first identity.
Offline normalization replay rebuilds the facts from the pinned source table
projection and checks every stored fact and rendered report byte. That receipt
does not retain full PDF bodies or claim a full-PDF parser rerun. The separate
explicit full-document archive below closes the original-byte replay boundary
without changing the normalization receipt or its acceptance flags.

Disclosure dates use Shanghai end-of-day publication timestamps. Locally usable
availability starts at actual source observation; the later normalization clock
is separately retained as ingestion time. These originals cannot create
historical availability, unseen corrections, balance-sheet or cash-flow facts.
Correction-population and full research-scope acceptance remain open. This
publication creates no operational provider-run counts or watermark and does
not remove the fundamental admission blocker, produce a complete P3 snapshot,
or authorize a P9 decision. Source intake must not substitute six generated
facts for two received provider statements.

### Registering the source-to-fact projection

```bash
uv run --no-sync ashare-decision csmar register-public-statements NORMALIZATION_SHA256
uv run --no-sync ashare-decision csmar replay-statement-registration REGISTRATION_SHA256
```

The distinct `cninfo.original-income.native-to-facts-registration.v1` policy
first replays the complete original normalization, native PostgreSQL/Bronze
capture, dictionary, six typed Silver facts and readable report. Counts cannot
be passed by the caller. The source run records `expected/received/accepted=2`
native statements, while its dataset-version row independently records six
canonical facts. The ordinary one-to-one registration API still rejects this
two-to-six projection. Both entrypoints share the existing transactional
lineage, count-conservation, immutable-version and monotonic-watermark checks.
No operational schema migration or analytical SQL row copy is introduced.

The immutable registration receipt binds both counts and all source/normalization
references. Source observation and normalization ingestion retain their original
actual clocks; late registration has its own actual completion clock. A crash
after SQL commit can recover the same receipt from the persisted completion
identity. Offline registration replay uses read-only operational state, rejects
missing or changed SQL records, and does not recreate watermarks or roll a newer
head back to an older version. A transaction failure cannot partially register a
dataset or complete the source run.

This registers a verified original-income projection. Financial correction
population, full source acceptance and the complete eleven-input P3 decision
closure remain unaccepted. Registration does not change the original
normalization receipt's flags, backdate availability, or authorize decisions.

## Cash implementation source evidence

```bash
uv run --no-sync ashare-decision csmar capture-public-actions POPULATION_SHA256 --allow-network
uv run --no-sync ashare-decision csmar store-public-actions SOURCE_CAPTURE_SHA256
uv run --no-sync ashare-decision csmar replay-public-actions SOURCE_CAPTURE_SHA256
```

The separate `cninfo.000001-cash-implementation-evidence.v1` epoch accepts four
reviewed public PDFs and the complete captured 2025-01-01 through 2026-10-17
issuer metadata population: 22 gapless bounded intervals, 153 distinct records.
It rechecks issuer identity, requests, counts, publication dates and actual clocks.
This verifies the captured metadata range; it does not attest the full semantic
action-revision population by filtering titles.

Every PDF and complete page-text projection has a reviewed hash/size pin. The
isolated pypdf 6.19.0 reader accepts at most 1 MiB, eight pages and 60,000 text
characters; the existing financial and P10 profiles retain their own budgets.
Only the current implementation section supplies the gross CNY amount per ten
existing shares. Full-year cumulative dividends, withholding amounts and prior
interim distributions cannot replace the current-event gross amount.

The native projection preserves record/ex dates, explicitly qualified clearing
payment dates, named issuer-direct payees and the distinction between an unstated
issuer-direct date and a non-applicable channel. The clearing date never fills an
unstated issuer-direct date. Past dates do not promote implementation-announced
status to completed. Tax, entitlements, cash movements and adjustment factors
are not computed.

PostgreSQL `csmar.public_cash_action_evidence`, immutable Bronze and a readable
source report must replay exactly. Completed replay never repairs deleted SQL,
changed source/receipt bytes or a modified report. A captured capsule can recover
an interrupted first storage without another source download. No Silver action
history, operational run/watermark, full P3 closure or decision authority is
created by this source-evidence boundary. Canonical payment-channel semantics
and revision coverage remain separate admission work.

### Qualified cash schedule contract

The separate `corporate_action_cash_qualified.v2` epoch supports cash-only
snapshots with a complete source-declared partition of payees. One depository
channel covers all entitled holders, or its explicit named-holder complement
is paired with the same named issuer-direct population. Overlap, missing
populations, coercible input types and a legacy universal payment-date value
are rejected. Dates before the ex-date are invalid.

An issuer-direct date omitted from the complete source is explicitly
`not_stated_in_complete_source`, stays null, and produces an AMBER warning.
It never inherits the depository date. An implementation announcement keeps
that lifecycle; a completed snapshot requires declared dates for every channel.
Proposed/approved snapshots may still lack a payment schedule and remain
incomplete. Point-in-time selection switches whole revisions, never individual
terms or dates.

The dedicated typed Parquet publisher/loader use a registered singleton spec,
strict pre-Arrow checks, domain reconstruction, exact quality comparison,
lineage clocks and manifest/file hashes. The original v1 model bytes, Arrow
fingerprint and uniform-date requirement are preserved; v1 readers reject v2.
The model/storage contract alone grants no source acceptance or settlement,
tax, adjustment-factor or return calculation authority.

### Observed cash implementation input

```bash
uv run --no-sync ashare-decision csmar normalize-public-actions CAPTURE_SHA PLAN_SHA APPROVAL_SHA
uv run --no-sync ashare-decision csmar replay-normalized-actions NORMALIZATION_SHA
uv run --no-sync ashare-decision csmar register-public-actions NORMALIZATION_SHA
uv run --no-sync ashare-decision csmar replay-action-registration REGISTRATION_SHA
```

These offline commands replay the existing four implementation notices, four
original plans and two annual shareholder resolutions. Exact issuer, original
plan-document IDs, fiscal/current-event amounts, share basis, complete text
pins, source metadata and governance clauses bind each implementation snapshot.
The annual current distribution is distinct from the cumulative full-year or
already paid interim amount. Interim plans explicitly use delegated board
approval; an annual shareholder resolution is not invented for them.

`cninfo.000001-first-observed-implementation-bundle.v1` records the actual
complete-bundle assembly clock after every retained parent observation. Native
download clocks remain unchanged. Canonical availability and observation use
that conservative assembly clock; ingestion uses the later normalization
clock. Revision zero means the first **observed complete implementation**,
not the earliest historical authored version. Original plan-document IDs are
source action anchors within this closed profile. The six governance documents
are supporting evidence, never additional full action snapshots or inferred
proposed/approved revisions.

The complete bundle is preserved in PostgreSQL and Bronze; four qualified
canonical rows are published in immutable Silver. Operational registration
records four received/accepted native snapshots and four canonical actions.
Replay requires the original parent source, SQL, Bronze, Silver, exact lineage,
report and committed registry rows, without repairing missing state. Source
revision/correction-population acceptance remains false.

P3 explicitly dispatches the v2 manifest to its qualified loader, resolver and
schema-specific projection hash, including an empty selected projection. The
v1 reader/resolver and hashes stay unchanged. This supports one corporate-action
input; the factory still requires all eleven datasets and independently bound
expected-universe evidence before creating a complete research snapshot.

## CSMAR trading admission

```bash
uv run --no-sync ashare-decision csmar publish-trading SESSION_SHA DAILY_SHA EVENT_SHA
```

This offline command replays the scoped upgraded-source closure before storing it
in PostgreSQL `csmar.trading_source_capture` and publishing Bronze, canonical P2
batches, monthly Parquet, dataset commits and `state` registrations. Original
legacy imports remain unchanged. Repeating a completed request replays its original
receipt and PostgreSQL capture; it does not use a file fallback.

Registered profiles are `csmar.trdnew_dalyr.observed-primary.v1` and
`csmar.tsr_stkstat.observed-primary.v1`. Bronze retains complete native queries,
dictionaries and the official calendar alongside the adapter projection. Pure
replay must reproduce that projection exactly. Filled prices are excluded. Dated
interruptions expand into actual calendar sessions; full-day, intraday and
opening-resumption semantics remain distinct. Publication retains AMBER bounded
research scope. It does not attest whole-market coverage, independent event
population, historical availability or trading authority.

## Observed factors, capitalization and daily refresh

```bash
uv run --no-sync ashare-decision csmar refresh-measures 000001.SZ 2026-10-12 2026-10-14 --allow-network
uv run --no-sync ashare-decision csmar publish-measures SOURCE_CAPSULE_SHA256
```

This separate `csmar.observed-market-measures.v1` profile accepts one month and at
most 31 civil dates for `000001.SZ`. All official open sessions must contain normal,
unfilled quotes. A suspended session stops this profile; it does not replace the
dated-event suspension adapter. Same-day reads require acquisition to begin after
15:30 Shanghai. Empty counts report `CSMAR_SOURCE_NOT_READY` before publication.
The command is an explicit one-shot refresh; it does not schedule future runs.
The offline command verifies the exact private `measures-source-<sha>.json`
capsule and its complete closure; it never acquires missing source data.

The closure retains the full bounded `TRD_AdjustFactor` history query from
1990-01-01 through at least the requested end (at most 30 days later, with an
eligible actual capture clock), its exact count (at most 512), native query
dictionaries, unadjusted quotes, the matching `TRD_BwardQuotation` measures and
complete official calendar month. The pinned vendor manual supplies six-decimal
factor precision, three-decimal adjusted-price precision and share units. Every
source capture and canonical record retains actual observation availability.

`csmar.measures.anchored-backward-factor.v1` selects the latest cumulative backward
factor effective on or before each accepted normal session. A carry-in anchor is
mandatory. Every projected date must reproduce the source adjusted close from the
unadjusted close times that factor, rounded HALF_UP to three decimals. Missing
anchors, truncated history, duplicate dates, changed semantics or price conflicts
stop publication. No factor of one is invented; cumulative forward factors are
never used. This is bounded observed consistency, not evidence of historical
publication availability or a population beyond the requested source history.

`csmar.measures.capitalization-derived-turnover.v1` preserves integer total and
circulating shares and CNY capitalization. The live query explicitly distinguishes
total from circulating capitalization; each must equal unadjusted close times its
corresponding share count rounded to cents. The manual's ambiguous total-market-cap
formula is not used to substitute circulating shares. Turnover is explicitly
derived as volume / circulating shares * 100, HALF_UP to 12 decimal places in
percentage points. Undocumented `TurnoverRate1` scale, free-float shares and
valuation fields remain unused/null.

Unadjusted quotes are canonical-validated cross-check inputs for this command;
the existing daily-bar root remains under its original immutable normalizer.
Refreshing factors/indicators does not silently switch a daily-bar normalizer or
replace its prior history. PostgreSQL
`csmar.market_measures_capture` preserves exact closure bytes before Bronze and
the existing P2 monthly materializer/state registry. Both registered
normalizers independently replay the complete Bronze closure. Completed
publication replay verifies the original roots and SQL bytes even after newer
heads exist. Old profiles and legacy import acceptance remain unchanged. All
published versions retain AMBER bounded research scope and no trading authority.

## Matched official announcements

```bash
uv run --no-sync ashare-decision csmar ingest-announcements CSMAR_ANN_PROBE_SHA --allow-network
```

The accepted CSMAR probe is a complete, bounded `ANN_Security` projection. The
adapter resolves the issuer through CNINFO's official identity lookup, queries a
single complete page and retrieves PDFs only from validated `static.cninfo.com.cn`
references. CSMAR and official ID populations, symbols, dates and titles must
match. Truncation, ambiguity, redirects, unexpected file references, non-PDF
responses and byte/time-budget violations stop publication. No retries or
substitutions occur.

PDF hashes and sizes come from bytes actually retrieved. Downloaded bodies are
discarded after normalization; Silver contains metadata only. This does not grant
P10 body retention or model-transmission rights. Publication dates use conservative
Shanghai day-end; canonical availability is actual capture completion. The profile
supports one SZSE security and at most 30 documents over 31 dates, not a full archive.

## CSMAR industry definitions and dated membership

```bash
uv run --no-sync ashare-decision csmar publish-industry INDUSTRY_SOURCE_SHA256
```

The offline capsule profile `csmar.citic-effective-history.observed.v1` retains
four exact bounded query/count/dictionary closures: `STK_INDCLASSIFYVERSION`,
the complete `STK_INDCLASSIFYSETS` tree for P0217, the security-specific
`STK_INDUSTRYCLASS` effective history, and `STK_IndustryClassAnl` year-end
corroboration. The accepted version is explicitly
`citic / csmar.p0217.2019-12-01`, the source's CITIC 2.0 revision. It is never
renamed to the project's separate CITIC 2024 configuration.

The source version supplies its implementation date; the node dictionary
supplies exact levels and parent codes, including the level-one `0` sentinel.
Counts, unique codes, parent adjacency and the complete three-level tree are
checked before publication. Active P0217 only is supported; retirement-date
inclusivity is not guessed.

Membership dates come exclusively from the source field explicitly titled
`实施开始日期`. Successive dated records close half-open intervals. Exact
parent links derive level-one and level-two membership from the stated
level-three leaf. Annual records must cover every completed year from the
first effective year and agree at all three levels. Annual dates never create
or extend intervals. Current labels, guessed inception dates, conflicting
annual observations and incomplete source queries fail closed.

The original historical publication time is unknown. Membership `published_at`
therefore uses the actual observed response-publication time as a conservative
upper bound, with `OBSERVED_RESPONSE_PUBLICATION_UPPER_BOUND` retained in the
capsule and receipt. `available_at` is the later closure observation. Nothing
becomes eligible for a historical decision before actual observation. This is
observed source admission, not attestation of historical publication or the
full A-share population.

PostgreSQL `csmar.industry_source_capture` stores the exact capsule before
Bronze and typed immutable reference publication. Bronze explicitly counts
adapter projections (a native leaf can expand to three levels), while native
counts remain intact in its closure. Completed replay independently derives
both canonical roots again, compares Silver and Bronze, and verifies SQL bytes.
It does not move current watermarks back to an older receipt. Structural GREEN
validation of reference records does not grant policy authority.

## Public financial-table source evidence

```bash
uv run --no-sync ashare-decision csmar capture-public-statements ANNUAL_METADATA_SHA INTERIM_METADATA_SHA --allow-network
uv run --no-sync ashare-decision csmar replay-public-statements FINANCIAL_EVIDENCE_SHA
```

`cninfo.000001-original-income-evidence.v1` is a closed evidence profile for the
reviewed 000001 annual-2025 and interim-2026 original reports. It requires exact
official issuer lookup, a complete single-day announcement query and the original
document ID/title/date. Both actual PDF hashes and byte sizes are pinned. A
changed, revised, unknown or redirected document stops acquisition without retry.

The isolated `pypdf-6.19.0-layout-selected-two-pages.v1` worker reads only the two
reviewed income-statement pages from at most 300 PDF pages, under byte, CPU, memory
and wall-clock limits. This separate profile does not widen P10's existing PDF
limits. The exact selected-page text hash is independently pinned to the reviewed
PDF/parser combination. Replay also checks the consolidated-group heading,
explicit CNY-million unit, exact period and current/comparative column order, and
unique rows for operating revenue, operating profit and total net profit.
Comparative amounts are not imported as original prior-period facts; total net
profit is not substituted for attributable-to-parent profit.

The complete metadata, selected table pages and actual observation clocks are
stored in `csmar.public_financial_evidence` and Bronze. The capture command
discards full PDF bodies after extraction. Its offline replay verifies SQL bytes and reproduces the
native projection from the independently pinned table evidence; it does not claim
to reparse an unretained full PDF. No P10 body-retention or model-transmission
permission is inferred.

### Retaining and replaying the complete original PDFs

```bash
uv run --no-sync ashare-decision csmar archive-public-statement-pdfs SOURCE_CAPTURE_SHA256 /absolute/annual-original.pdf /absolute/interim-original.pdf
uv run --no-sync ashare-decision csmar replay-statement-pdfs REPLAY_SHA256
```

The separate `cninfo.original-income-full-pdf-replay.v1` contract accepts only
the two original PDFs pinned by the existing source epoch. Both files must match
the exact original SHA-256 and byte size. The existing isolated parser reparses
the two selected income-statement pages in each full PDF and requires exact
equality with the captured native table evidence. Both inputs pass before any
durable publication. Changed originals, missing files, symbolic links, unbounded
inputs, parser failures and different table text fail closed. The parser's
existing byte/page/CPU/memory limits remain unchanged.

An immutable Bronze bundle retains both complete PDFs and a canonical copy of
the original source capture. A content-addressed replay manifest binds those
bytes, both selected-page hashes and page numbers, the original observation
clock and a separate actual full-document retention clock. Exact retries retain
the first retention identity, including recovery after interruption before final
replay-manifest publication. Read-only replay works from the retained data bundle
after staging PDFs and the private capture file are removed. It requires every
retained artifact and never fetches or repairs missing evidence.

These commands use no network or SQL connection and do not change PostgreSQL
sources, watermarks, canonical financial facts or registrations. Complete bytes
plus selected-page reparse do not attest semantic reading of every page,
correction/replacement population completeness, historical availability or full
source acceptance. Existing table-capture and normalization receipts remain
unchanged. All eleven P3 roots and the independent expected universe still gate
daily decisions. This archive grants no P10 model-transmission permission.

Two native statement observations remain two source rows, before canonical
normalization. No Silver fundamental dataset, successful canonical provider run
or P3 input is created by these commands. Source-specific metric dictionary,
canonical profile completeness and revision/correction population admission are
separate remaining gates. Original publication dates and actual acquisition
times remain distinct, and the evidence grants no historical availability.

### Retaining and assessing an observed financial-source review

```bash
uv run --no-sync ashare-decision csmar retain-statement-review /absolute/review.json
uv run --no-sync ashare-decision csmar assess-statement-review REVIEW_RECEIPT_SHA256 2026-10-19T08:00:00+00:00
```

`cninfo.original-income-observed-review.v1` is a strict, canonical input contract
for the existing two-original source epoch. It binds the full-PDF replay digest,
official issuer lookup, contiguous publication-date query intervals, actual query
and review clocks, and the exact sorted metadata/body population. Each interval
uses the existing single-page/31-date query profile. An explicit zero response
closes only that interval; it creates no document or whole-market population.

Every observed document supplies a repository-relative PDF reference, actual body
observation, review extent, hash-pinned JSON/PNG evidence and exactly one relation
to each original statement. The input model is
`data.providers.cninfo_financial_review.FinancialSourceReview`. Selected pages
cannot declare a full-body negative finding. A pre-original-publication relation
must precede the target's original publication day; same-day and later documents
cannot be excluded by that guard. Unresolved and declared-replacement relations
remain explicit. Hashes bind declarations to bytes, not to semantic truth.

Retention first replays the pinned original PDFs with their unchanged parser
limits and validates every input artifact before publication. The separate
retention budget is 2 MiB for the review input, 20 MiB per PDF/JSON/PNG artifact,
and 128 MiB for the deduplicated corpus; it does not widen any PDF parsing budget.
JSON evidence must identify a CNINFO declaration, rather than an arbitrary local
JSON file. Immutable Bronze retains the input and complete referenced files; a
content-addressed receipt preserves the first actual retention time. Exact
retention retries recover that identity after an interrupted final publication.

Assessment uses only the retained data bundle, including the original PDF replay
closure. It requires an explicit observed UTC decision time, reports unavailable
evidence before the maximum review/retention/conservative publication clock, and
never fetches or repairs missing files. It needs neither staging files nor SQL.
It emits document/relation counts and specific blockers; unresolved replacements
require a new source epoch. This review-assessment profile always preserves
`correction_population_attested=false` and `source_acceptance_complete=false`.
It is an executable evidence-integrity/readiness boundary, not the separate final
source-admission policy. It neither edits original normalization/registration
receipts nor writes canonical facts, provider runs, watermarks, accounts or P3/P9
decisions. Full original-body reading, removed/future history, source acceptance
and all eleven P3 roots plus the independent universe remain distinct concerns.

## Historical market backfill

```bash
uv run --no-sync ashare-decision csmar publish-daily TRADING_SOURCE_SHA256 --backfill
uv run --no-sync ashare-decision csmar publish-measures MEASURES_SOURCE_SHA256 --backfill
```

Both commands are offline: they read exact private source capsules, replay the
original native closure and normalizer, and store source bytes in PostgreSQL
before Bronze and immutable P2 publication. `publish-daily` consumes
`trading-source-SHA256.json`; `publish-measures` consumes
`measures-source-SHA256.json` in the private evidence directory. Daily publication
does not create an empty suspension dataset from an empty event projection.

The separate registration policy
`historical-backfill.preserve-high-water.v1` requires an existing registered
parent, nonempty accepted observations, and a trigger scope ending strictly
before the current event watermark. The verified cumulative root must retain
that same maximum event date. Exact source/count/lineage replay and transactional
parent compare-and-swap checks still apply. Only the immutable dataset head and
its run/update time advance; the latest event date stays unchanged. A stale
sibling, missing parent, conflicting count or changed retained maximum fails
without partially completing the provider run.

Omitting `--backfill` retains the existing forward-only registration behavior,
including rejection of regressing event dates. Backfill has a distinct receipt;
the same source capsule cannot be reinterpreted under the other publication
mode. Replaying a completed older receipt verifies its original SQL/source and
immutable root without rolling the current head backward. Historical acquisition
uses its actual observed availability, never a backdated publication time.

## Preparing the daily report

Initialize the virtual account only when explicitly selected:

```bash
uv run --no-sync ashare-decision intake init-virtual-account
uv run --no-sync ashare-decision intake prepare --request /absolute/private/request.json
```

Account inception records CNY 100,000 and no holdings at the actual clock. It does
not manufacture a prior-close P8 mark or historical NAV observations.

The strict request format is `daily-input-preparation-request.v1`, with explicit
`decision_time`, `code_version`, source pins (`dataset`, `reference`), projection
profile and optional expected-universe and virtual-account references. Profile
fields are `market_start_date`, `market_end_date`, `symbol_history_start_date`,
`symbol_history_end_date`, `taxonomy`, `taxonomy_version` and `industry_level`.
Source paths are relative to Silver, as in the P3 contract.

A blocked preparation writes immutable Markdown/JSON and a content-addressed
manifest under `data/reports/daily-intake`, returning exit 2. No missing source is
replaced by an invented empty dataset, P3 object, portfolio decision or successful
P9 journal row. Complete preparation returns an actual P3 reference; `daily-run`
still enforces P8 portfolio evidence and the P9 operating clock.

```bash
uv run --no-sync ashare-decision intake review INTAKE_MANIFEST_PATH INTAKE_SHA
```

Blocked-intake review is an operational review, separate from performance and P6.
Before 15:00 Shanghai it records `WAITING_FOR_CLOSE`. Afterwards it records
`NOT_ASSESSABLE_INPUT_GAPS`: no P9 actions, fills or returns exist to evaluate.
It preserves the original report and leaves P&L null. It is not a completed
portfolio-performance review and does not populate `paper_decision_reviews`
without a genuine registered P9 decision.
