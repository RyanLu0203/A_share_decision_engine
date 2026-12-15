# 月末主板估值研究

`valuation` 在本地读取一份经过复验的月末收据，按交易日收盘时可见的年报和行业归属，比较同行 B/P 与三项等权排名。默认不联网，可选公开补采模式。所有模式均无需 CSMAR，不改数据库结构，不产生交易指令。研究结果没有接入 P4、P5 或 P8 的评分和仓位。

## 使用

沿用[研究仓库](RESEARCH_WAREHOUSE.md)的 PostgreSQL 工作区和 `lakehouse`、`postgres` 扩展。若本机安装了旧的非编辑版包，需要先重装当前源码。已有依赖的开发环境可用 `uv pip install --no-deps .`。

```bash
uv run --no-sync ashare-decision valuation --scope 2026-11 \
  --as-of 2026-12-13T17:00:00+08:00 --limit 5

uv run --no-sync ashare-decision valuation --receipt "$MONTH_SHA" \
  --as-of "$CUTOFF" --refs valuation-inputs.json --symbol 600001.SH

uv run --no-sync ashare-decision valuation --replay "$REPORT_SHA"
```

第一条命令只使用月报，不提供年报和行业时会返回诊断及退出码 2。第二条使用固定的三个 Silver 清单。第三条重新验证市场收据、清单与原始时钟，并逐字节比对结果。使用实际的月份、可用时钟和摘要替换示例。

- `--scope YYYY-MM` 和 `--receipt SHA256` 二选一。仅允许带时区且不晚于当前时间的 `--as-of`。按月选择截止时刻前的最新收据，包括失败版。相同时刻有多版时需要指定摘要。
- 交易日和收据完成时刻单独保留。补采的月末行情只在核对完成后可用。12 月才取得的 11 月行情不能据此成为 11 月收盘时已知的交易信号。
- 不用 `--refs` 时仅计算正 `pb_mrq` 的倒数和非零 `pe_ttm` 的倒数。负盈利保留。独立的 `pb` 不替代 `pb_mrq`，两个诊断值不补年报因子。
- 所有在该月末交易的沪深主板股票先进入计算。随后才按 `--symbol` 和 `--limit` 展示，默认按代码显示 10 条。`matching`、`truncated` 只描述显示结果，`coverage` 始终描述全体。
- `report_path` 指向 `data/reports/monthly-valuation/<report_sha256>.json` 的完整、不可覆盖报告。每股保留观测、因子、行业、来源、名次和排除原因。整体保留来源端点、响应时刻、错误、覆盖、数据版本、质量与规则版本。重放只接受报告摘要，不接受其他时钟或清单。

| 退出码 | 含义 |
| --- | --- |
| 0 | 月报完整且至少有一个可比较的行业。公开补采时还要求各任务成功、没有已隔离的冲突。个股仍可能有排除原因 |
| 2 | 合法查询的结果为缺交易名单、无可排名行业、原收据质量不完整、公开来源任务失败或存在冲突。报告保留。命令行参数格式错误也可由 Typer 返回 2，此时无报告 |
| 1 | 无可见版本、清单错误、证据损坏、重放不一致或依赖缺失，停止输出 |

<a id="public-annual"></a>
## 公开年报和行业补采

适用于已有月报、缺正式 Silver 年报或行业归属的研究环境。安装 `quotes`、`lakehouse` 和 `postgres` 扩展。首次联网需要同时指定 `--fetch-fy` 与 `--allow-network`，财年固定为交易日上一自然年。下列命令按本机已有月份调整。

```bash
uv run --no-sync ashare-decision valuation --scope 2026-11 --fetch-fy 2025 --allow-network
uv run --no-sync ashare-decision valuation --receipt "$MONTH_SHA" \
    --as-of "$CUTOFF" --public-receipt "$PUBLIC_SHA"
uv run --no-sync ashare-decision valuation --replay "$REPORT_SHA" --limit 5
```

第一条按实际开始时钟固定月报，不能指定历史 `--as-of`。并发启动 6 个隔离进程，单任务最多 150 秒。标准错误流先显示计划，再按完成顺序显示每张通过验证的表的临时样例或安全错误码，保存后显示收据摘要与可用时钟。标准输出为最终 JSON。临时样例不参与排名。第二条按原月报摘要、年报收据摘要及不早于核对完成的截止时间离线计算。第三条重新验证输入、JSON 和完整 CSV。不重发网络请求。原先无公开补采的估值报告仍按原格式重放。

- `market.receipt_sha256` 固定一份已核验的交易清单和市值。`public_inputs.receipt_sha256` 固定一次财报和行业采集，收据必须绑定前述月报。`--public-receipt`、`--fetch-fy`、`--refs` 互斥。
- 计算只读取 `data/reports/annual-research/<PUBLIC_SHA>.json` 中保留的规范字段、来源表名、端点和时钟。失败或缺项同样留存，不从以前的成功批次补齐。原始网络载荷与官方年报全文不在收据内。
- `public_inputs.available_at` 是本次采集的实际完成时间。声明的财报日期和行业更新日期只用于筛选。严禁回填到当时的决策输入。该路径不生成正式财报修订链、行业生效区间或历史交易资格，不发布至 P3，不覆盖 Silver 清单。
- 结果保存在 `data/reports/monthly-valuation/<REPORT_SHA>.json` 和同名 UTF-8 CSV。CSV 保留全部股票和未排名原因，按行业与三项组合行业内名次展示，数字列四舍五入到 8 位小数。完整精度、各表失败、冲突原值、每项来源与覆盖见 JSON。排名标志仅为比较样本，不是买入建议。

**诊股自动换月。** 独立的 `diagnose update` 流程按完整自然月选择统一财年。1 至 4 月显式使用前年年报，5 至 12 月改用上年年报。该选择随采集凭据固定，估值和三年质量使用相同财年。手动 `valuation --fetch-fy` 仍沿用上面的规则。最近季度属于独立复核，不替换月末排序。

### 财报及行业校验

| 输入 | 来源与条件 |
| --- | --- |
| 归母权益 | 东方财富 `RPT_F10_FINANCE_GBALANCE.TOTAL_PARENT_EQUITY`。没有精确值时保留缺项，不用含少数股东权益的总额 |
| 归母净利润 | 东方财富 `RPT_F10_FINANCE_GINCOME.PARENT_NETPROFIT`，与 `RPT_DMSK_FN_INCOME` 同字段比对 |
| 经营现金净额 | 东方财富 `RPT_F10_FINANCE_GCASHFLOW.NETCASH_OPERATE`，与 `RPT_DMSK_FN_CASHFLOW` 同字段比对 |
| 行业 | [BaoStock 行业分类](https://www.baostock.com/mainContent?file=stockIndustry.md)按交易日查询证监会行业周截面，全表使用同一更新日。日期晚于交易日拒绝该表，超过 7 个自然日不给排名，剔除 J 类金融行业，不使用历史查询返回的当前股票名称 |

五张财报表来自同一供应商。保留主板证券，按日期、标识、分页总量和顺序检查完整性。明细采用 CNY 年报总额。仅日期的披露和明细更新必须早于交易日，明细更新不早于披露。已知日期不合格时禁止从汇总表绕过。主体不一致或企业类型冲突时隔离该公司，金融专用报表不进入普通企业模型。

两表金额一致时优先明细，标记 `SAME_VENDOR_MATCH`。只有明细或汇总时保留 `DETAIL_ONLY` 或 `SUMMARY_ONLY`，金额不一致时隔离该字段。汇总缺独立更新日，不能视为已验证的历史修订。缺失、冲突、少同行及金融排除原因可重叠。EBIT/EV 仍要求完整的企业价值桥接数据，本次公开采集不提供这些字段。

## 固定年报和行业证据

`--refs` 接受下列结构。示例中版本、摘要与行业代码为占位符。三个路径分别以 Silver 根目录为基准，version 和 sha256 均必须是对应的 64 位小写十六进制值。引用实际已发布的数据，不把本地文件名或当前成分名单视为历史证据。

```json
{
  "fundamentals": {
    "path": "dataset=fundamental_pit/version=<FY_VERSION>/manifest.json",
    "sha256": "<FY_MANIFEST_SHA>"
  },
  "membership": {
    "path": "dataset=industry_membership/version=<MEMBERSHIP_VERSION>/manifest.json",
    "sha256": "<MEMBERSHIP_MANIFEST_SHA>"
  },
  "taxonomy_nodes": {
    "path": "dataset=industry_taxonomy/version=<TAXONOMY_VERSION>/manifest.json",
    "sha256": "<TAXONOMY_MANIFEST_SHA>"
  },
  "taxonomy": "CITIC",
  "taxonomy_version": "<EXACT_EDITION>",
  "level": 1,
  "financial_industry_codes": ["<FINANCIAL_CODE_1>", "<FINANCIAL_CODE_2>"]
}
```

选择分类标准、版本和层级后，应明确列全该层级的金融行业代码。使用精确匹配，不接受通配符、前缀替代或当时无效的代码。程序核实每个指定代码在分类表可见，无法判断人工清单是否漏列。行业节点与股票归属在交易日满足左闭右开有效期。

系统以交易日上海时间 15:00 为财报和行业证据截止时点。要求当时已公布、可用、观测并入库。按股票选择最新可见合并财年，再逐表读取该财年最高可见修订；未完整采集的修订不从旧版拿数。缺少某张报表时不退回上一个完整年度。年末距交易日超过 550 个自然日时标记 `STALE_FY`，该阈值是研究假设。原始文档地址和可能含私人信息的来源记录标识不会直接写入报告。

## 计算口径

`industry-value.fy.v1` 使用 CNY 总额，分母是同一月末收据中正的总市值，年报使用合并口径。归母权益和归母净利润没有额外剥离其他权益工具。多股类公司需另核实总市值和权益的可比性。

| 字段 | 公式或约束 |
| --- | --- |
| `bp` | 正的归母权益 `total_hldr_eqy_exc_min_int` / 总市值 |
| `ep` | 归母净利润 `n_income_attr_p` / 总市值，保留零和负数 |
| `cfo_p` | 经营现金净流量 `n_cashflow_act` / 总市值，保留零和负数 |
| `enterprise_value` | 总市值 + `interest_bearing_debt` + `preferred_equity` + `minority_interest` − `cash_equivalents`。四项资产负债表输入均需明确提供非负值 |
| `ebit_ev` | 年报 `ebit` / 正 EV，独立诊断。已配置的基础字典缺少完整桥接时留空，不将营业利润或总负债替代 EBIT 或有息债务 |

B/P 基准和三项等权共用三项均有值的样本。每个行业至少 10 只合格股票，含自身。各项从低到高取平均名次，除以行业样本数。三项先用整数形式的二倍名次加总，统一换成等权百分位，保持真正的并列。分别按 B/P 和组合得分降序排列，并列按证券代码升序，行业内各取向下取整的前 20%。不使用 V/P 门槛，不按缺失因子重新分配权重。没有行业证据时不退回全市场排名。

结果为研究比较。合成的跨层测试验证数据管道。它不能证明实际历史覆盖、成交或收益优势。上线需要独立的时点数据验收、交易约束与含成本样本外验证。
