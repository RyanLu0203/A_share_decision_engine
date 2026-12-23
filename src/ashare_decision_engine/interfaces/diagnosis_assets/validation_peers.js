function peerPanel() {
  const p = R.peerReview?.latest;
  if (!p)
    return panel(
      "同行候选",
      foot("本期尚无独立的同行核对凭证。账户结算按原规则继续，历史配对单独核验。"),
    );
  const names = {};
  for (const item of p.plans) {
    names[item.anchor] = item.name;
    for (const other of item.candidates) names[other.symbol] = other.name;
  }
  function leg(x, side) {
    const sym = x[side].symbol;
    return (
      stock(sym, names[sym]) +
      (x.stamps[side] ? "<small>记录于 " + clock(x.stamps[side]) + "</small>" : "")
    );
  }
  function progress(x) {
    if (x.status !== "COMPARABLE")
      return (
        {
          STATE: "状态不同",
          RISK: riskName[x.peer.state] || "未通过",
          SCORES: "分差超限",
          NO_TITLES: "缺少标题",
        }[x.status] || "待复核"
      );
    if (x.matched) return pill("已配对");
    if (x.prior) return "已有更早或异版记录";
    if (x.submitted === 2) return "待核对方向与日期";
    return p.open ? ["双方未记录", "已记录一方"][x.submitted] : "记录不足";
  }
  const ordered = [...p.checks].sort(
    (x, y) => Number(y.status === "COMPARABLE") - Number(x.status === "COMPARABLE"),
  );
  const rows = ordered.map((x) => [
    esc(x.anchor.industry),
    leg(x, "anchor"),
    leg(x, "peer"),
    num(x.valueGap),
    num(x.timingGap),
    num(x.anchor.headlines, 0) + " / " + num(x.peer.headlines, 0),
    progress(x),
  ]);
  return panel(
    "同行候选 · " + esc(p.day),
    '<div class="inset"><b>初筛 ' +
      p.candidates +
      " 家　→　核对 " +
      p.reviewed +
      " 家　→　可比较 " +
      p.comparable +
      " 组</b><p>每只股票在同日最多配对一次，本期上限 " +
      p.independentCap +
      " 对。同行不加入模拟账户。只有双方都在同一上海自然日完成并保存研究，且方向不同、终审合格，才可能构成配对。</p></div>" +
      (rows.length
        ? table(
            ["行业", "组合样本", "同行", "价值分差", "择时分差", "标题数", "核对进度"],
            rows,
            (i) => ordered[i]?.status === "COMPARABLE",
          )
        : "<p>本期没有通过初筛的同行。</p>") +
      foot(
        "初筛取同业中价值分和共同择时项最接近的至多两家。逐股复核后，风险及基础状态须一致，价值和择时分差各不超过 5 分。标题数依次为组合样本和同行，缺少判断不算中性。",
      ) +
      foot(
        "上海时间 " +
          clock(p.asOf) +
          " 完成筛查，本轮跟踪至 " +
          clock(p.until) +
          " 前。" +
          (session
            ? "进入公司页点击「情绪分析」可留下研究记录，新请求可能计费。"
            : "离线页反映编制时状态。") +
          "最终配对以稍后封存的审计记录为准。",
      ) +
      "<details><summary>同行凭证与初筛范围</summary><code>" +
      esc(p.sha) +
      "</code>" +
      table(
        ["行业", "公司", "初筛通过", "深入核对"],
        p.plans.map((x) => [
          esc(x.industry),
          esc(x.name),
          num(x.eligible, 0),
          num(x.candidates.length, 0),
        ]),
      ) +
      "</details>",
    pill("有效配对 " + p.matched + " 对", "tag"),
    "peer-panel",
  );
}

function peerMonth(m) {
  const days = R.peerReview?.days.filter((x) => x.day.startsWith(m.month)) || [];
  if (!days.length) return "";
  return panel(
    "当月同行跟踪",
    table(
      ["开盘日", "登记日", "初筛", "已核对", "可比组", "独立上限", "双边记录", "有效配对"],
      days.map((x) => [
        esc(x.day),
        esc(x.signal),
        ...["candidates", "reviewed", "comparable", "independentCap", "submitted", "matched"].map((k) =>
          num(x[k], 0),
        ),
      ]),
    ) +
      foot(
        "独立上限按不可复用的组合公司数计算。双边记录只表示本次筛查后双方均有结构化判断。最终配对另核观察日期、方向及分数，可能在后续交易日确认。横线代表缺少当次同行凭证。该表按模拟开盘日归类，不影响当月账户封存。",
      ),
    next("news", "新闻样本"),
  );
}
