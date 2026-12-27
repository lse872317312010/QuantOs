/* A chart is a read-only view. The server owns the replay input and its revision. */
"use strict";
const $ = id => document.getElementById(id);
const set = (id, text) => { $(id).textContent = text; };
const tv = window.LightweightCharts;
if (!tv) {
  set("message", "TradingView 图表组件未加载，请检查本地安装");
  set("status", "加载失败");
  throw new Error("Lightweight Charts unavailable");
}
const style = getComputedStyle(document.documentElement);
const color = name => style.getPropertyValue("--" + name).trim();
const up = color("gain"), down = color("loss");
const beijing = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const stamp = seconds => beijing.format(seconds * 1000);
const clock = ms => stamp(ms / 1000).slice(11);
const fmt = (n, places = 2) => n.toLocaleString("en-US", {
  minimumFractionDigits: places, maximumFractionDigits: places,
});
const vol = n => n.toLocaleString("en-US", {maximumFractionDigits: 8});
const pct = n => (n > 0 ? "+" : "") + n.toFixed(3) + "%";

let {symbol, initial: interval} = document.documentElement.dataset;
let rows = [], precision = 2, inspected = null;
let source, revision, retryTimer, deadline, lastArrival, snapshotAt, attempts = 0;
let pushes = 0, finals = 0;
let requiresRefresh = false;
let replayJob, report, equity;
const base = () => symbol.slice(0, -4);
const price = value => fmt(value, precision);
const selected = () => document.querySelector("#periods [aria-pressed=true]").textContent;
const closedCount = () => rows.length - (rows.at(-1)?.closed === false ? 1 : 0);

function makeChart(element) {
  return tv.createChart(element, {
    autoSize: true,
    layout: {
      background: {type: tv.ColorType.Solid, color: color("panel")},
      textColor: color("muted"), fontSize: 11, attributionLogo: true,
      panes: {separatorColor: color("line"), separatorHoverColor: color("muted")},
    },
    grid: {vertLines: {color: color("grid")}, horzLines: {color: color("grid")}},
    rightPriceScale: {borderColor: color("line"), minimumWidth: 65},
    crosshair: {mode: tv.CrosshairMode.Normal},
    localization: {locale: "zh-CN", timeFormatter: t => stamp(t).slice(0, 16)},
    timeScale: {
      borderColor: color("line"), timeVisible: true, secondsVisible: false,
      rightOffset: 5, barSpacing: 8, minBarSpacing: 1,
      tickMarkFormatter(t, type) {
        const s = stamp(t);
        if (type === tv.TickMarkType.Year) return s.slice(0, 4);
        if (type === tv.TickMarkType.Month) return s.slice(0, 7);
        if (type === tv.TickMarkType.DayOfMonth || interval === "1d") return s.slice(5, 10);
        return s.slice(11, 16);
      },
    },
  });
}
const chart = makeChart($("chart"));
const candles = chart.addSeries(tv.CandlestickSeries, {
  upColor: up, downColor: down, borderVisible: false, wickUpColor: up, wickDownColor: down,
});
const volume = chart.addSeries(tv.HistogramSeries, {
  priceFormat: {type: "volume", precision: 8, minMove: 1e-8}, priceLineVisible: false,
}, 1);
chart.panes()[0].setStretchFactor(4);
chart.panes()[1].setStretchFactor(1);
const markers = tv.createSeriesMarkers(candles, []);
const volumePoint = b => ({
  time: b.time, value: b.volume, color: (b.close >= b.open ? up : down) + "a8",
});

function readBar() {
  const bar = rows.find(b => b.time === inspected) || rows.at(-1);
  if (!bar) return;
  set("barTime", stamp(bar.time).slice(5, 16));
  set("barState", bar.closed ? "已收盘" : "未收盘");
  $("barState").dataset.open = String(!bar.closed);
  set("values", `开 ${price(bar.open)}　高 ${price(bar.high)}　低 ${price(bar.low)}　收 ${price(bar.close)}　量 ${vol(bar.volume)}`);
}
chart.subscribeCrosshairMove(event => {
  inspected = event.time ?? null;
  readBar();
});

function quote() {
  const bar = rows.at(-1);
  set("price", price(bar.close));
  set("change", `本周期 ${pct(100 * (bar.close / bar.open - 1))}`);
  for (const id of ["price", "change"]) {
    $(id).dataset.move = bar.close > bar.open ? "up" : bar.close < bar.open ? "down" : "";
  }
  for (const key of ["open", "high", "low"]) set(key, price(bar[key]));
  set("volume", vol(bar.volume));
  const n = closedCount();
  set("scope", `${symbol} · ${selected()} · ${n} 根已收盘`);
  $("run").disabled = !revision || !n || !!replayJob;
  readBar();
}

function digits(bar) {
  return Math.max(...[bar.open, bar.high, bar.low, bar.close].map(value =>
    (value.toFixed(8).replace(/0+$/, "").split(".")[1] ?? "").length));
}

function setPrecision(digits) {
  precision = Math.max(2, digits);
  candles.applyOptions({priceFormat: {type: "price", precision, minMove: 10 ** -precision}});
}

function drawSnapshot(reset) {
  setPrecision(Math.max(...rows.map(digits)));
  candles.setData(rows);
  volume.setData(rows.map(volumePoint));
  if (reset) chart.timeScale().scrollToRealTime();
}

function canSaveSnapshot() {
  return !!revision && source?.readyState === EventSource.OPEN && !document.hidden && closedCount() > 0;
}

function showReceipts(bar) {
  if (bar) {
    pushes++;
    if (bar.closed) finals++;
  } else {
    pushes = finals = 0;
  }
  set("pushCount", pushes);
  set("closeCount", finals);
  set("latency", bar ? `${bar.received_ms - bar.as_of_ms} ms` : "—");
  $("snapshot").disabled = !canSaveSnapshot();
}

function saveFile(name, file, type) {
  const link = document.createElement("a");
  link.download = name;
  link.href = URL.createObjectURL(new Blob([file], {type}));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

$("snapshot").onclick = () => {
  if (!canSaveSnapshot()) return;
  // Use the received values, never the chart's rounded labels or a replay result.
  const bars = rows.slice(0, closedCount()).map(
    ({time, open, high, low, close, volume, closed, as_of_ms, received_ms}) =>
      ({time, open, high, low, close, volume, closed, as_of_ms, received_ms})
  );
  const data = {schema: "quantos.chart-snapshot.v1", source: "binance.spot.klines", symbol, interval, bars};
  saveFile(`${symbol}-${interval}-${bars.at(-1).time}.snapshot.json`,
    JSON.stringify(data, null, 2), "application/json");
};

function accept(msg) {
  if (msg.symbol !== symbol || msg.interval !== interval || !msg.id) throw new Error();
  const snapshot = msg.kind === "snapshot";
  if (!snapshot && !revision) throw new Error();
  if (revision && revision !== msg.id) clearReplay("已收盘数据已更新，可重新回测");
  revision = msg.id;
  if (snapshot) {
    rows = msg.bars;
    drawSnapshot(true);
  } else {
    const bar = msg.bar;
    if (msg.kind !== "update" || !rows.length || bar.time < rows.at(-1).time) throw new Error();
    if (bar.time === rows.at(-1).time) rows[rows.length - 1] = bar;
    else rows.push(bar);
    if (msg.first !== rows[0].time) {
      rows = rows.filter(b => b.time >= msg.first);
      drawSnapshot(false);
    } else {
      const places = digits(bar);
      if (places > precision) setPrecision(places);
      candles.update(bar);
      volume.update(volumePoint(bar));
    }
  }
  $("message").hidden = true;
  quote();
  const last = rows.at(-1);
  const time = clock(last.received_ms);
  lastArrival = performance.now();
  showReceipts(snapshot ? null : last);
  set("sync", snapshot ? `历史行情 · ${time} 载入，不计推送` : `交易所 ${clock(last.as_of_ms)} · 本地接收 ${time}`);
  if (snapshot) {
    snapshotAt = lastArrival;
    showStatus("等待推送", "idle");
  } else if (last.received_ms - last.as_of_ms > 8000) {
    showStatus("推送延迟", "warn");
  } else {
    // A single tick on a flapping connection must not renew the retry budget.
    if (lastArrival - snapshotAt >= 30000) attempts = 0;
    showStatus("实时行情", "live");
  }
}

function showStatus(text, state) {
  set("status", text);
  $("status").dataset.state = state;
  $("sync").dataset.state = state === "error" || state === "warn" ? "warn" : "";
}

function stop() {
  clearTimeout(retryTimer);
  clearTimeout(deadline);
  source?.close();
  source = revision = lastArrival = null;
  showReceipts(null);
  $("run").disabled = true;
  clearReplay();
}

function failed(message, retryable = true) {
  stop();
  const retry = retryable && attempts < 4;
  requiresRefresh = !retry;
  const delay = 2 ** attempts;
  showStatus(retry ? "重新同步中" : "行情中断", "error");
  set("sync", message + (retry ? ` · ${delay} 秒后重试` : " · 请重新同步"));
  set("message", message);
  $("message").hidden = rows.length > 0;
  if (retry) {
    attempts++;
    retryTimer = setTimeout(connect, delay * 1000);
  }
}

function connect() {
  // Visibility and OS network events must not bypass a refusal or a retry cap.
  if (requiresRefresh) return;
  stop();
  if (document.hidden) {
    showStatus("已暂停", "idle");
    set("sync", "已暂停接收，恢复时重新获取历史");
    return;
  }
  showStatus("同步中", "idle");
  set("sync", "正在同步币安现货行情");
  set("message", "正在加载币安现货 K 线…");
  const channel = new EventSource("/api/stream?" + new URLSearchParams({symbol, interval}));
  source = channel;
  const watch = ms => {
    clearTimeout(deadline);
    deadline = setTimeout(() => { if (channel === source) failed("行情接收超时"); }, ms);
  };
  watch(20000);
  channel.onmessage = event => {
    if (channel !== source) return;
    try {
      const msg = JSON.parse(event.data);
      if (msg.kind === "error") return failed(msg.message, msg.retryable);
      accept(msg);
      // Allow time for a quiet symbol's UTC final plus local transport overhead.
      watch(msg.wait_ms + 15000);
    } catch {
      failed("行情数据无法显示");
    }
  };
  channel.onerror = () => { if (channel === source) failed("行情连接中断"); };
}

setInterval(() => {
  if (lastArrival && performance.now() - lastArrival > 8000) showStatus("等待新行情", "idle");
}, 1000);
function selectPair(nextSymbol, nextInterval) {
  stop();
  symbol = nextSymbol;
  interval = nextInterval;
  attempts = 0;
  requiresRefresh = false;
  rows = [];
  inspected = null;
  candles.setData([]);
  volume.setData([]);
  for (const id of ["price", "change", "open", "high", "low", "volume"]) set(id, "—");
  for (const id of ["barTime", "barState", "values", "scope"]) set(id, "");
  set("pair", base() + " / USDT");
  document.title = `${symbol} · QuantOs`;
  document.querySelectorAll(".base").forEach(el => { el.textContent = base(); });
  for (const button of $("periods").children) {
    button.setAttribute("aria-pressed", String(button.dataset.interval === interval));
  }
  $("message").hidden = false;
  connect();
}

$("choose").onclick = () => {
  $("symbol").setCustomValidity("");
  $("symbol").value = symbol;
  $("picker").showModal();
  $("symbol").select();
};
$("cancel").onclick = () => $("picker").close();
$("symbol").oninput = () => $("symbol").setCustomValidity("");
$("pairForm").onsubmit = event => {
  event.preventDefault();
  const value = $("symbol").value.trim().toUpperCase();
  if (!/^[A-Z0-9]{1,20}USDT$/.test(value)) {
    $("symbol").setCustomValidity("请输入以 USDT 结尾的现货交易对");
    return $("symbol").reportValidity();
  }
  $("picker").close();
  selectPair(value, interval);
};
for (const button of $("shortcuts").children) {
  button.onclick = () => { $("picker").close(); selectPair(button.dataset.symbol, interval); };
}
for (const button of $("periods").children) {
  button.onclick = () => selectPair(symbol, button.dataset.interval);
}
$("refresh").onclick = () => { requiresRefresh = false; attempts = 0; connect(); };
$("latest").onclick = () => chart.timeScale().scrollToRealTime();
$("expand").onclick = () => {
  const expanded = $("plot").classList.toggle("expanded");
  $("expand").setAttribute("aria-pressed", String(expanded));
  $("expand").title = expanded ? "还原图表" : "放大图表";
  $("expand").setAttribute("aria-label", $("expand").title);
};
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && $("plot").classList.contains("expanded")) $("expand").click();
});
document.addEventListener("visibilitychange", connect);
window.addEventListener("pagehide", stop);
window.addEventListener("pageshow", e => { if (e.persisted) connect(); });
window.addEventListener("online", connect);
window.addEventListener("offline", () => {
  if (requiresRefresh) return;
  stop();
  showStatus("网络离线", "error");
  set("sync", "网络恢复后重新同步");
  if (!rows.length) set("message", "网络离线");
});
