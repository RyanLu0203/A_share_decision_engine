# 月末主板财务质量研究

`quality` 读取一份可回放的[公开年报估值报告](MONTHLY_VALUATION.md#public-annual)，保留全体主板股票和原先两份估值名单。它独立回答三个问题。

1. 经营现金流、应计比率、资产负债率能否同时过关？
2. 公司在同行中盈利、现金支撑、负债水平和稳定性分别如何？
3. 原 B/P 名单和 B/P、E/P、经营现金流收益率三项等权名单各有多少公司过关？其中有多少同时实现合并和归母盈利？

这是事后观察研究。报告保留实际采集时间，禁止回填历史信号。程序不改变估值名次、P5 选股或 P8 仓位，不发送交易指令。暂不支持直接输入 Silver 估值报告或裸股票代码。

## 运行与回放

按[本机启动](../README.md#local-bootstrap)准备环境及本地 PostgreSQL，启用 `lakehouse`、`postgres`、`quotes`。数据采集不依赖 CSMAR。先运行 `valuation` 的公开年报模式，将输出的 **report_sha256** 赋给 `VALUE`。

```bash
# 并发读取现有东方财富接口。系统确定实际采集时钟
uv run --no-sync ashare-decision quality --valuation "$VALUE" --fetch --allow-network --limit 3

# 固定质量凭据和带时区的截止时刻重新计算
uv run --no-sync ashare-decision quality --valuation "$VALUE" --receipt "$QUALITY_INPUT" --as-of "$CUTOFF"

# 离线重放完整证据链，最后只展示一家公司
uv run --no-sync ashare-decision quality --replay "$QUALITY_REPORT" --symbol 600519.SH
```

第二、三条命令使用首次输出中的 `quality_receipt_sha256`、`as_of` 和 `report_sha256`。估值、质量输入和质量报告是三个不同的 SHA-256。只有第一条命令联网。先用全样本确定同行门槛，再按 `--symbol` 或 `--limit` 控制终端展示。CSV 始终包含全部公司。

每个任务有 150 秒独立时限。标准错误流先显示来源、范围和首批有效观测，再记录每项结果或失败码及归档凭据。标准输出为最终 JSON。来源先后顺序不影响计算。原始市场、估值年报、质量报表以及各表的端点、报告名、时间和失败记录可分别从 `market_sources`、`valuation_inputs.sources`、`sources` 及对应凭据追溯。时间均保留时区。

| 路径 | 内容 |
| --- | --- |
| `data/reports/quality-inputs/<SHA>.json` | 十个任务的规范化观测、时钟、错误与估值版本 |
| `data/reports/monthly-quality/<SHA>.json` | 公式版本、来源、名单对照、逐股证据、门槛、分项分与风险提示 |
| `data/reports/monthly-quality/<同一SHA>.csv` | UTF-8 中文查看副本。金额单位元，比率用小数，质量分取 0 至 100 |

只读回放重验上游存储、估值报告与 CSV、质量凭据，再重建质量 JSON 和 CSV 逐字节比对。采集开始须不早于估值报告的截止时刻，重算时刻不得早于采集完成或晚于当前时间。退出码 0 表示流程完整，1 表示不可用或完整性检查失败，2 可能为参数错误，或输出了带 `PARTIAL` 标记的报告。应读取 `warnings` 和每行 `issues`。整体完整也可能有个股缺值、金融业或小行业未评分。

## 每个指标从哪里来

月末主板范围及 BaoStock 按日查询的证监会行业沿用估值凭据。金融业 J 类及金融专用报表单列为 `EXCLUDED`。财报来自[东方财富数据中心](https://datacenter-web.eastmoney.com/api/data/v1/get)。令 T 为估值凭据固定的财年年末。默认采用交易日上一自然年，诊股自动换月在 1 至 4 月使用前年以保持同一年度的可比性，T、T−1、T−2 各取三张 CNY 年报，T 另取一张指标表。

| 表 | 源字段 | 用途 |
| --- | --- | --- |
| `RPT_F10_FINANCE_GBALANCE` | TOTAL_ASSETS、TOTAL_LIABILITIES、TOTAL_EQUITY、TOTAL_PARENT_EQUITY | 合并资产、负债、权益及归母权益 |
| `RPT_F10_FINANCE_GINCOME` | NETPROFIT、PARENT_NETPROFIT、OPERATE_INCOME、OPERATE_COST | 合并净利润、归母净利润、营业收入及成本 |
| `RPT_F10_FINANCE_GCASHFLOW` | NETCASH_OPERATE | 经营活动现金流量净额，简称 CFO |
| `RPT_F10_FINANCE_MAINFINADATA` | ROIC | 供应商百分数除以 100。完整计算口径未独立验证，仅作观察 |

逐表要求财年结束日 < 披露日 ≤ 更新日 < 交易日。该条件仅排除已知晚到的修订，无法证明当时已采得数据。跨期、跨表与估值凭据核对主体。三项重叠金额逐一精确比较，冲突或证据迟到时屏蔽相关表。缺项仅允许从同一主体、同财年、日期有效的已固定估值明细补回对应字段，记录 `PINNED_DETAIL`。同源匹配不计作独立验证。资产、负债、合并权益齐备时，资产减负债和合并权益的差额绝对值超过 1 元就停用该表。该容差用于处理尾差。

## 三项质检和行业评分

`industry-quality.fy.v1` 先在各行业的完整主板范围内计算。三个条件均可判定时才输出 `PASS` 或 `FAIL`。缺少任一条件保留 `UNKNOWN`，仍展示已知的单项结果。同行包含自身，每个门槛分别要求至少 10 家有效观察，按排序后从零开始的下标 `0.8 × (n − 1)` 线性插值，等于门槛算通过。

| 指标 | 算法 | 质检条件 | 同行分方向 |
| --- | --- | --- | --- |
| CFO | 当年经营活动现金净额 | 严格大于 0 | 不单独计分 |
| 应计比率 | (合并净利润 − CFO) / 期初期末平均总资产 | ≤ 同行业 P80 | 低为优 |
| 资产负债率 | 期末总负债 / 期末总资产 | ≤ 同行业 P80 | 低为优 |
| ROE | 归母净利润 / 期初期末平均归母权益 | 单列 | 高为优 |
| 净利率波动 | 三个连续财年的合并净利润 / 营业收入，取总体标准差 | 单列 | 低为优 |

平均资产、平均权益要求两期分母分别为正。收入须为正。计算现金转化率时要求对应年度或三年累计的合并净利润为正。保留亏损、利润增加但现金流下降、毛利率及 ROIC 等诊断。亏损企业可能有很低的应计比率，故 `profitable_pass` 额外要求当年合并和归母净利润均为正。质检通过不保证盈利。

四个评分指标在同一行业共同有值的样本上比较，至少 10 家，方向调整后并列取平均名次。每项为 `100 × (名次 − 1) / (样本数 − 1)`，四项等权，全部并列时得 50 分。缺项不补零或重新配权。质量分和质检结论分别展示，高分可同时触发某个单项风险。原估值名单交集统计见 `coverage.both`，单项未通过数可重复计数，也包括待核实公司已知的未通过项。

## 研究依据与进一步验证

[MSCI Quality 2022 方法附录](https://www.msci.com/indexes/documents/methodology/2_MSCI_Quality_Indexes_Methodology_20220519.pdf#page=10)使用 ROE、债务权益比和五年每股收益增速波动。[CFA Institute 财报质量评估](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/evaluating-quality-financial-reports)讨论了盈利、现金流、资产负债表与跨期比较。这里沿用原研究的三项质检，另用平均权益 ROE、总负债率、三年净利率波动和应计比率构成一个待检验的本地版本。P80、最低同行数、三年窗口和等权都属于研究假设。

三因子估值已使用利润和 CFO，名单重叠和通过率不能证明增量收益。后续须使用当时已可得的多月历史数据，固定股票池、交易约束和成本，分别比较原估值、加质检、再加盈利条件和质量分排序。应对照样本外收益、最大回撤、换手率和行业集中度，再决定是否接入策略。
