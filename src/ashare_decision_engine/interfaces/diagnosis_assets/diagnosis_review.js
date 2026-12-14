/* Manual hypothetical positions are transient, separate from browser preferences. */
let editedBook = null;
function book() {
  if (editedBook) return editedBook;
  const p = scenario();
  return {
    cash: p.left,
    items: p.lines.filter((l) => l.shares).map((l) => ({ id: l.r.id, qty: l.shares })),
  };
}
function reviewBook() {
  const b = M.inspect(P, U.byId, book()),
    over = b.groups.filter((g) => g.over);
  const from = editedBook
    ? "手动纸面持仓 · 本次窗口有效"
    : `来自当前试算 · ${S.slots} 只容量 · ${S.tier}% 档`;
  const checks = [
    [
      "现金下限",
      b.complete ? (b.cashLow ? "低于下限" : "符合示例下限") : "缺价待核",
      b.cashLow || !b.complete,
    ],
    ["单股集中", b.complete ? b.single + " 只超限" : "缺价待核", b.single || !b.complete],
    ["行业集中", b.complete ? over.length + " 个超限" : "缺价待核", over.length || !b.complete],
    ["不在试算池", b.unqualified + " 只", b.unqualified],
    ["低于双均线", b.weak + " 只", b.weak],
  ];
  return (
    heading(
      "持仓体检",
      `${day(D.date)} 收盘　·　${from}`,
      button("reviewEdit", icon("filter", 15) + " 编辑纸面持仓") +
        (editedBook ? button("reviewPlan", "恢复试算") : go("plan", "调整试算", "btn")) +
        button("print", icon("print", 15) + " 打印体检", "", "btn primary")
    ) +
    `<section class="panel">
      <div class="stats fourevents">
        ${stat("纸面总资产", exists(b.nav) ? cny(b.nav) : "不完整", "按收盘价标记")}
        ${stat("股票市值", exists(b.value) ? cny(b.value) : "—", b.marks.length + " 只股票")}
        ${stat("现金余额", cny(b.cash), exists(b.cashRatio) ? ratio(b.cashRatio) + " 可用现金" : "待核对")}
        ${stat("股票占净资产", b.complete ? ratio(b.value / b.nav) : "—", b.complete ? b.groups.length + " 个行业" : "缺少有效报价")}
      </div>
      <div class="checkstrip">${checks.map(([k, v, warn]) => `<div>${icon(warn ? "alert" : "ok", 16)}${k} ${tag(v, warn ? "warn" : "good")}</div>`).join("")}</div>
    </section>
    ${!b.complete ? tip("有持仓缺少月末报价，暂停组合估值和集中度计算，未按零元处理。", "warn") : ""}
    <section class="panel flush">
      ${cardTitle("逐股核对", "点击股票查看完整诊断。提示仅用于核对，未生成买卖动作。", tag("纸面账户", "blue"))}
      ${
        b.marks.length
          ? `<div class="scroll"><table class="bookrows"><thead><tr><th>股票</th><th>股数</th><th>收盘价</th><th>市值</th><th>占比</th><th>财务门槛</th><th>技术位置</th><th class="left">需关注</th></tr></thead>
      <tbody>${b.marks.map((l) => `<tr data-stock="${esc(l.r.id)}"><td>${stockLink(l.r)}</td><td>${num(l.qty)}</td><td>${num(l.r.price, 2)}</td><td>${exists(l.value) ? cny(l.value) : "—"}</td><td>${ratio(l.weight)}</td><td>${qualityTag(l.r)}</td><td>${l.r.trend}</td><td class="left">${l.issues.length ? l.issues.map((i) => tag(i, "warn")).join(" ") : "无额外提示"}</td></tr>`).join("")}</tbody></table></div>`
          : empty(
              "当前为空仓",
              "可以调整试算档位，或编辑一组纸面持仓。",
              button("reviewEdit", "编辑纸面持仓")
            )
      }
    </section>
    <div class="pair">
      <section class="panel heat">${cardTitle("行业分布", "以全部纸面资产为分母，含现金。")}
        ${b.groups.map((g) => `<div class="heatrow"><div><span>${esc(g.name)}</span><span>${ratio(g.weight)}</span></div>${bar(100 * g.weight, 100, g.over ? "hot" : "cool")}</div>`).join("") || '<p class="note">无可核对的行业市值。</p>'}
      </section>
      <section class="panel reviewrules">${cardTitle("本期核对范围", "", tag("部分覆盖", "warn"))}
        <div class="kv"><span>现金占比下限</span><b>${P.minCashBps / 100}%</b></div>
        <div class="kv"><span>单股占比上限</span><b>${P.maxNameBps / 100}%</b></div>
        <div class="kv"><span>行业占比上限</span><b>${P.maxSectorBps / 100}%</b></div>
        <div class="kv"><span>财务依据</span><b>${D.period.slice(0, 4)} 年报</b></div>
        <div class="kv"><span>组合风险与实际可卖数量</span>${tag("未核实", "warn")}</div>
        <p class="note">仅核对现金、持仓比例和已有指标。发行人关联、相关性、流动性、未实现盈亏及 T+1 可卖数量均未计入。</p>
        ${go("sources", "查看数据与方法 " + icon("go", 14))}
      </section>
    </div>
    ${tip("建仓页按初始本金计算，体检按持仓市值和剩余现金合计的净资产计算，两者相差试算费用及滑点。手动输入仅在本窗口有效。")}`
  );
}
function editBook() {
  const current = book();
  const edits = Array.from({ length: 8 }, (_, i) => {
    const line = current.items[i],
      r = line ? U.byId.get(line.id) : null;
    return `<div class="editrow"><span>${i + 1}</span>
      <div><input autocomplete="off" aria-label="持仓 ${i + 1} 代码或简称" class="bookcode" value="${esc(line?.id)}" placeholder="代码或完整简称"><small>${r ? esc(r.name || r.id) : ""}</small></div>
      <input type="number" min="1" max="100000000" step="1" class="bookqty" aria-label="持仓 ${i + 1} 股数" value="${line?.qty || ""}" placeholder="股数">
      ${button("emptyBookLine", icon("close", 15), i, "iconbtn", "清空第 " + (i + 1) + " 行")}</div>`;
  }).join("");
  modal(
    "编辑纸面持仓",
    `<p>按 ${day(D.date)} 收盘核对。可填 1 至 8 只，也可仅保留现金。请输入完整简称或代码，实际资产与账户凭证无需提供。</p>
    <label class="cashinput">纸面现金（元）<input id="paperCash" type="number" min="0" step=".01" value="${(current.cash / 100).toFixed(2)}"></label>
    <div class="bookeditor">${edits}</div>
    <div class="editfooter"><div id="editerror" role="status"></div><div class="actions">${button("emptyBook", "清空股票", "", "link muted")}${button("close", "取消")}${button("saveBook", "更新体检", "", "btn primary")}</div></div>`
  );
}
function lookupCode(v) {
  const key = M.norm(v);
  if (!key) return null;
  const choices = U.stocks.filter(
    (r) => r.id === key || r.id.split(".")[0] === key || M.norm(r.name) === key
  );
  return choices.length === 1 ? choices[0] : null;
}
function clearLine(i) {
  const line = $$(".editrow")[i];
  $$(".bookcode,.bookqty", line).forEach((el) => (el.value = ""));
  $("small", line).textContent = "";
}
function saveBook() {
  try {
    const cash = $("#paperCash").value;
    if (!/^\d+(\.\d{1,2})?$/.test(cash)) throw Error("现金需要非负数，最多两位小数");
    const items = [];
    $$(".editrow").forEach((line, i) => {
      const v = $(".bookcode", line).value.trim(),
        q = $(".bookqty", line).value;
      if (!v && !q) return;
      const r = lookupCode(v);
      if (!r) throw Error("第 " + (i + 1) + " 行未匹配到本期唯一股票，请用完整代码");
      items.push({ id: r.id, qty: Number(q) });
    });
    const draft = { cash: Math.round(Number(cash) * 100), items };
    M.inspect(P, U.byId, draft);
    editedBook = draft;
    $("#detail").close();
    render(true);
  } catch (err) {
    $("#editerror").textContent = err.message;
  }
}
function reviewPlan() {
  if (editedBook)
    return modal(
      "恢复当前试算",
      `<p>这会将手动输入的纸面持仓和现金替换为当前建仓试算结果。</p><div class="actions">${button("close", "取消")}${button("resetBook", "恢复试算", "", "btn primary")}</div>`
    );
  navigate("review");
}
