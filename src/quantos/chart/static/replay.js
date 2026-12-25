/* Render the existing Backtrader report, never derive simulated fills from display data. */
function clearReplay(reason = "") {
  const showReason = (report || replayJob) && reason;
  replayJob?.abort();
  replayJob = report = null;
  markers.setMarkers([]);
  equity?.remove();
  equity = null;
  $("result").hidden = true;
  $("feedback").dataset.state = "";
  set("feedback", showReason ? reason : "");
  set("run", "运行回测");
  $("run").disabled = !revision;
}

function showReport(result) {
  const {strategy, benchmark, chart: meta, timestamps} = result;
  const times = timestamps.map(value => Date.parse(value) / 1000);
  if (meta.symbol !== symbol || meta.interval !== interval || !times.length ||
      !times.every((time, i) => rows[i]?.closed && rows[i].time === time)) {
    throw new Error("回测数据与当前图表不一致，请重新同步");
  }
  const orders = strategy.orders;
  markers.setMarkers(orders.map(o => {
    const buy = o.side === "buy";
    return {
      time: times[o.fill], position: buy ? "belowBar" : "aboveBar",
      color: buy ? up : down, shape: buy ? "arrowUp" : "arrowDown", text: buy ? "买" : "卖",
    };
  }));
  const shortTime = index => stamp(times[index]).slice(0, 16);
  $("orders").replaceChildren();
  for (const order of orders) {
    const tr = $("orders").insertRow();
    for (const value of [shortTime(order.signal), shortTime(order.fill),
      order.side === "buy" ? "买入" : "卖出", vol(order.price), order.units, vol(order.fee)]) {
      tr.insertCell().textContent = value;
    }
  }
  if (!orders.length) {
    const empty = $("orders").insertRow().insertCell();
    empty.colSpan = 6;
    empty.textContent = "这段历史没有产生模拟成交";
  }
  set("resultScope", `${symbol} · ${selected()} · ${shortTime(0)} – ${stamp(meta.last_close_ms / 1000).slice(0, 16)} 北京时间`);
  for (const [id, run] of [["returns", strategy], ["hold", benchmark]]) {
    set(id, pct(run.return_pct));
    $(id).dataset.move = run.return_pct > 0 ? "up" : run.return_pct < 0 ? "down" : "";
  }
  set("fees", fmt(strategy.fees, 4));
  set("drawdown", strategy.max_drawdown_pct.toFixed(3) + "%");
  set("fills", orders.length);
  const pending = strategy.pending ? "末根有未成交信号。" : "";
  set("assumptions", `Backtrader ${result.engine_version} · ${times.length} 根已收盘 K 线，含 ${meta.zero_volume_count} 根零成交量。假定下一根开盘前已知信号，按固定滑点和费率计算，未模拟盘口深度。${pending}历史结果不能预示未来收益。`);
  $("result").hidden = false;
  equity = makeChart($("equity"));
  for (const [run, paint, lineStyle] of [[strategy, color("accent"), 0], [benchmark, color("blue"), 2]]) {
    const series = equity.addSeries(tv.LineSeries, {
      color: paint, lineStyle, lineWidth: 2, priceLineVisible: false, lastValueVisible: false,
    });
    series.setData(times.map((time, i) => ({time, value: run.equity[i]})));
  }
  equity.timeScale().fitContent();
  report = result;
  const summary = document.createElement("a");
  summary.href = "#result";
  summary.textContent = `模拟成交 ${orders.length} 次 · 查看回测结果 ↓`;
  $("feedback").replaceChildren(summary);
}
$("replay").oninput = () => clearReplay("参数已更改，请重新回测");
$("replay").onsubmit = async event => {
  event.preventDefault();
  if (!revision || replayJob) return;
  clearReplay();
  const job = new AbortController();
  replayJob = job;
  const body = {id: revision};
  for (const [name, value] of new FormData($("replay"))) body[name] = Number(value);
  set("run", "回测中…");
  $("run").disabled = true;
  try {
    const response = await fetch("/api/replay", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body), signal: job.signal,
    });
    const result = await response.json();
    if (job !== replayJob || revision !== body.id) return;
    if (!response.ok) throw new Error(result.message || "回测失败，请检查输入");
    showReport(result);
    $("result").scrollIntoView({block:"nearest"});
  } catch (err) {
    if (job !== replayJob) return;
    $("feedback").dataset.state = "error";
    set("feedback", err.message || "本地回测不可用");
  } finally {
    if (job === replayJob) {
      replayJob = null;
      set("run", "运行回测");
      $("run").disabled = !revision;
    }
  }
};

function download(ext) {
  if (!report) return;
  const csv = ext === "csv";
  const file = csv ? report.chart.ohlc_csv : JSON.stringify(report, null, 2);
  const type = csv ? "text/csv" : "application/json";
  const link = document.createElement("a");
  link.download = `${symbol}-${interval}-${report.chart.last_close_ms}.${ext}`;
  link.href = URL.createObjectURL(new Blob([file], {type}));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
$("json").onclick = () => download("json");
$("csv").onclick = () => download("csv");
selectPair(symbol, interval);
