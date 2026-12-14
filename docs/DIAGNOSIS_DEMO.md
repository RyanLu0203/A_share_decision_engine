# A / SHARE 诊股研究台 · V1 Demo

从一份月末报告开始，查一家公司、比较同行、按本金试算，再核对整张纸面持仓。页面内的历史研究有独立的样本和时间轴。这里的 V1 指界面版本，技术择时实验的 V1 仍是原来的 60 日均线对照。

## 快速体验

在仓库根目录执行以下命令。首次安装需要 Python 3.12 或更高版本和 uv。

```bash
uv sync --locked --no-dev
uv run --no-sync ashare-decision demo --sample
```

用浏览器打开输出中 `html` 对应的文件。可离线使用，无需启动服务器。`receipt` 对应一份 JSON，记录页面校验值、数据范围、输入标识、时点、来源、计数和授权状态。两份文件都按内容写入 `data/reports/diagnosis-demo/`，相同输入与相同代码会复用同一文件。

`--sample` 只使用 160 只虚构公司和人工构造的财报、价格，调用原有估值与质量模型。不依赖行情账户、数据库或机器学习包。此模式不生成历史业绩。真实输入缺失、混用或损坏时构建停止，不会自动改用样本。

## 先走一遍

| 步骤 | 页面 | 能核对什么 |
|---|---|---|
| 1 | 研究总览 | 月末主板范围、当日涨跌、相对价格、市场宽度、筛选数量 |
| 2 | 行业观察 | 点击行业查看全部公司，比较估值、财务与价格表现 |
| 3 | 股票筛选 | 从主板逐步缩小到可比公司、行业估值前档、通过质量门槛及可试算名单 |
| 4 | 个股诊断 | 用简称或代码搜索，查看同行名次、三项门槛、原始值、均线、财务变化和披露日期 |
| 5 | 我的自选 | 独立保存关注名单，勾选两三只并排对比 |
| 6 | 模拟建仓 | 选择 5 或 8 个名额，调整资金与仓位档位，检查整手和费用 |
| 7 | 持仓体检 | 带入试算或手填纸面现金和股数，检查单股和行业集中、财务与趋势提示 |
| 8 | 策略复盘 | 比较同成本账户，逐日查看当时可用的研究输入和下一交易日记录，追踪回补事件 |
| 9 | 数据与方法 | 查供应商、接口、异常、校验值、观察时间、规则版本和使用限制 |

按 `⌘ K` 或 `Ctrl K` 搜索。走势图支持指针与左右方向键。自选、试算名单和参数保存在当前浏览器的本地存储中，禁用存储时仅在当前窗口生效。按月报版本隔离，移动文件或切换浏览器后可能无法恢复。手填的持仓体检内容只在当前页面内存中，刷新后恢复试算名单。不要输入账户凭据。

## 数据流程与代码边界

```mermaid
flowchart TD
  M[公开月末清单与收盘] --> V[年报与行业估值]
  V --> Q[三年财务质量]
  M --> D[可选的当月收盘与简称核对]
  Q --> R[按校验值回放月报与财务证据]
  D --> R
  R --> S[行业筛选和逐股诊断]
  S --> B[整手预算和纸面持仓体检]
  H[冻结的历史 V4 研究档案] --> J[原始账户与回补事件]
  H --> K[可选的 12 条统一上限路径]
  J --> T[独立的历史复盘]
  K --> T
  B --> F[单文件离线工作台]
  T --> F
  R --> A[来源、时钟与校验值]
  A --> F
```

| 责任 | 入口 |
|---|---|
| 月末采集、存储、重放 | [主板清单](DAILY_DATA_INTAKE.md#monthly-and-single-stock-research) → [研究仓库](RESEARCH_WAREHOUSE.md) → [年报估值](MONTHLY_VALUATION.md#public-annual) → [财务质量](FINANCIAL_QUALITY.md) |
| 补充展示 | `data/providers/diagnosis_display.py`、`scripts/diagnosis_tape.py` |
| 证据与投影 | `reporting/diagnosis_evidence.py`、`diagnosis_snapshot.py`、`diagnosis_history.py` |
| 模拟与复盘 | `interfaces/diagnosis_assets/diagnosis_model.js`、`scripts/diagnosis_caps.py` |
| 生成与界面 | `interfaces/diagnosis_cli.py`、`reporting/diagnosis_demo.py`、`interfaces/diagnosis_assets/` |

生成器只读研究档案，页面禁止联网。价格补充不能改写原行情、行业归属和因子。生成物与 [P11 本机只读界面](LOCAL_RESEARCH_INTERFACE.md) 分开，未增加任何写接口。P3、P5、P7 和 P8 的输入验收及权限不变。

## 构建真实观察版

公开月报无需 CSMAR。参考[本机启动](../README.md#local-bootstrap)准备 PostgreSQL、研究仓库和公开月报。真实观察构建需要原始回放链，单独复制一份 CSV 不足以完成重放。下列变量均为已归档证据的 64 位 SHA-256。

1. 按[月末清单流程](DAILY_DATA_INTAKE.md#monthly-and-single-stock-research)取得并登记 `MONTH_SHA`。
2. 按[公开年报估值](MONTHLY_VALUATION.md#public-annual)用同一月报获取上一财年报告，再按[质量报告](FINANCIAL_QUALITY.md)用其估值校验值生成 `QUALITY_SHA`。
3. 可选地补充同一个月的显示数据。取最终回执文件名去掉 `.json` 作为 `TAPE_SHA`。

```bash
uv sync --locked --extra lakehouse --extra postgres --extra quotes
uv run --no-sync python scripts/diagnosis_tape.py --market "$MONTH_SHA" --allow-network
uv run --no-sync ashare-decision demo --quality "$QUALITY_SHA" --tape "$TAPE_SHA"
```

补充采集使用原交易日清单。BaoStock 月末证券简称和东方财富日收盘同时开始，最多 3 个并发任务，总时限 100 秒。各来源先输出带时间的临时观察，再将成功、超时或异常的结果写到 `diagnosis-display/`。构建时按固定优先级核对，重放不请求网络。

- 简称优先取 BaoStock，缺失时使用东方财富。交易状态以月报为准。月末价仍取月报，补充价冲突时移除当日图表点和涨跌幅。简称或状态冲突、风险标识、缺价、缺简称和交易状态异常都阻止该股试算。
- 不提供 `--tape` 仍可按代码查看估值和质量。缺失走势保留空白，名称无法核对的公司不进入试算。日收盘来自单一补充来源，不能声称独立交叉验证。
- 年度走势沿用 `reconcile` 对披露日、更新日、主体与报表平衡的检查，拒绝项不填零。展示的历史披露日不能证明该版本在当时已可获取。
- 整体为 `PARTIAL` 时保留逐股去留原因。页面显示行情日和真实核对时钟，超过 31 天的快照在数据页标为过期。所有模式均禁用政策采纳、历史信号回填和交易执行。

## 如何读分数和试算

**C 的观察口径**沿用 [五组实验](JOINT_BACKTEST.md) 中的估值和门槛。B/P、E/P 与经营现金流收益率按行业分位等权，同行至少 10 家，取原始模型的前 1/5 名单，再检查经营现金流为正、应计比率和资产负债率不高于同行 P80。展示分数乘 100。质量分反映 ROE、应计比率、杠杆和三年净利率波动，单独展示。估值与质量各半属于 E。早期 V4 报告中将各半写作 C 的文字有误，旧档案保留原字节用于复现。公开月报覆盖当月主板，与历史 Top 800 样本不能直接拼接。

市场相对价格将收盘完整的月末样本分别按首日归一为 100 后取等权平均。市场宽度为这批公司中收盘不低于 5 日均线的比例。20 日均线上方占比以具备连续 20 个收盘价的公司为分母。日涨跌由供应商提供。区间走势为未复权价格描述，可能受除权影响。均线未改写 C 名单。

**空仓预算**使用 `diagnosis-paper.v1`。默认本金 10 万元，8 个名额，选择 75% 档。自动示例先按行业内可比数量降序，再按行业代码排序，每行业取可试算且估值排名最靠前的公司。手动名单按加入顺序，每行业保留一个名额。名额不满时剩余为现金。

- 股票预算为本金乘以档位、名额数乘 15%、90% 三者中的最小值。按容量等分。5 只的 75% 与 100% 档均限于 75%，8 只最多 90%。
- 每手 100 股。买入费用假设万分之三、最低 5 元，滑点假设万分之五，费用与滑点各向上取整到分。用整数分查找名额预算内容纳的整手数。各档均自空仓开始。
- 体检以股票市值加现金为分母，检查现金下限 10%、单股上限 15%、行业上限 35%。缺价时停止整个组合的估值与集中度核对。未核验发行人、相关性、波动目标、成交能力、可卖数量及盘前增量。

## 可选的历史研究

附加 `--flow "$FLOW_SHA"` 可读取[冻结的 V4 档案](FLOW_STUDY.md)。程序核对清单及引用的日账本、环境与事件文件，使用主试验的 13 条规则、两种容量和两档成本。信号日与下一交易日记录分开显示。逐日回放和 F2 事件页固定用原始 V4 标准成本，不能把旧事件的结果归给下方的新路径。情绪指市场交易行为，未接入新闻文本。

统一上限实验只在有权使用原始历史研究库的本机重跑。它使用已有 V4 档案与相同底层输入，不请求行情，不改动 V4，不接触 2024 年 4 月以后的预留期。将输出文件名去掉 `.json` 作为 `CAPS_SHA`。

```bash
uv run --no-sync python scripts/diagnosis_caps.py \
  --database "$ARCHIVE/database/fin3083.duckdb" --flow "$FLOW_SHA" \
  --as-of 2024-03-29T15:00:00+08:00
uv run --no-sync ashare-decision demo \
  --quality "$QUALITY_SHA" --tape "$TAPE_SHA" --flow "$FLOW_SHA" --caps "$CAPS_SHA"
```

C、R6、F2 分别在 5 或 8 只容量及标准或双倍成本下重建 12 条路径。每条先按原预算逐交易日核对持仓、资金和成本，再用同一 C 名单和信号重算。仅将组合目标截断至 75% 或 90%，保留低档位，不对净值曲线做乘法缩放。实际收盘仓位受取整、未成交与价格变化影响。此试验不等同于 P8 全套风险控制。原 V4 没有满足预设晋级条件的候选，F2 保持研究状态。

## 验收

```bash
uv run --no-sync pytest tests/test_diagnosis_demo.py tests/test_diagnosis_inputs.py
node --test tests/frontend/*.test.cjs
```

完整仓库验收按 [AGENTS.md](../AGENTS.md) 运行。浏览器检查覆盖断网启动、搜索、筛选、对比、诊断、名单替换、整手不足、体检缺价、历史切换、来源导出和打印。不要提交生成的 HTML、回执、市场明细或本地数据库。
若本地已安装 Playwright 与 Chromium，可单独运行下面的离线浏览器检查。传入完整真实版或 `--sample` 版的输出路径。也可通过 `CHROME_BIN` 选择本机 Chrome。

```bash
node tests/frontend/diagnosis.browser.cjs "$HTML_PATH"
```
