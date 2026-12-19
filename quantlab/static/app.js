'use strict';

const $ = (id) => document.getElementById(id);
const format = new Intl.NumberFormat('en-US', {maximumFractionDigits: 2, minimumFractionDigits: 2});
const px = new Intl.NumberFormat('en-US', {maximumSignificantDigits: 8});
const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:'America/Toronto', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'});
const isNumber = (value) => typeof value === 'number' && Number.isFinite(value);
const number = (value) => isNumber(value) ? format.format(value) : '—';
const price = (value) => value == null ? '—' : px.format(Number(value));
const money = (value) => isNumber(value) ? '$' + format.format(value) : '—';
const pct = (value) => isNumber(value) ? number(100 * value) + '%' : '—';
const at = (value) => value ? clock.format(new Date(value * 1000)) : '—';
const durations = {'1m':'1 分钟','5m':'5 分钟','15m':'15 分钟','1h':'1 小时','4h':'4 小时','1d':'1 日'};
const labels = {uptrend:'上涨趋势',downtrend:'下跌趋势',range:'震荡',high_volatility:'高波动',low_volatility:'低波动',unclassified:'未分类'};
const stages = {sealed:'已冻结',validated:'已验证',holdout_consumed:'测试已消耗',released:'测试已发布'};
let group = 'A';
let state;
let experiment = '';
let refreshing = false;
let pendingOrder = null;
let pendingAutomation = false;
let closePlan = null;
let pendingClose = false;
let stateVersion = 0;
let setupPlan = null;
let pendingSetup = false;
let historyEntries = [];
let historyVersion = 0;
let portfolioPending = false;
let portfolioRiskAccount = '';
let portfolioSettingsEdited = false;
let portfolioFollowRisk = false;
let tradeAccount = '';
let tradePage = 1;
let tradeVersion = 0;
let stream;
let quotePacket;
let quoteSnapshot;
let snapshotRequest;
let snapshotSeen = 0;
let streamSeen = 0;
let streamFailed = false;
const quoteTransportWindow = 1800;
let view = 'paper';
let selectedAsset = 'BTC';
let chartMode = 'market';
let marketPoints = [];
let requestedSeries = '';
let seriesRequest = 0;
let hover = null;
let chartLayout = null;
let frame = 0;
const cardNodes = new Map();
const lastTable = new Map();
const motion = matchMedia('(prefers-reduced-motion: reduce)');
const preciseClock = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'America/Toronto', hour:'2-digit', minute:'2-digit', second:'2-digit',
  fractionalSecondDigits:3, hourCycle:'h23'
});
const preciseAt = (value) => value ? preciseClock.format(new Date(value * 1000)) : '—';
const usdDigits = new Intl.NumberFormat('en-US', {minimumFractionDigits:2, maximumFractionDigits:6});
const usd = (value) => isNumber(value) ? '$' + (value >= 1 ? usdDigits.format(value) : px.format(value)) : '—';
const assetGroups = {A:['BTC','ETH','SOL'], B:['XRP','DOGE','PEPE','AVAX','LINK','SUI'], C:[]};

function text(id, value) { $(id).textContent = value; }

function options(node, rows) {
  const current = node.value;
  if (node.options.length === rows.length &&
      rows.every(([value, label], i) => node.options[i].value === value && node.options[i].text === label)) {
    node.disabled = !rows.length;
    return;
  }
  const next = rows.map(([value, title]) => new Option(title, value));
  node.replaceChildren(...next);
  node.disabled = rows.length === 0;
  if (rows.some(([value]) => value === current)) node.value = current;
}

function table(id, columns, rows, empty) {
  const signature = JSON.stringify([columns, rows, empty]);
  if (lastTable.get(id) === signature) return;
  lastTable.set(id, signature);
  const container = $(id);
  if (!rows.length) {
    const message = document.createElement('p');
    message.className = 'empty';
    message.textContent = empty;
    container.replaceChildren(message);
    return;
  }
  const element = document.createElement('table');
  const heading = element.createTHead().insertRow();
  for (const label of columns) {
    const cell = document.createElement('th');
    cell.textContent = label;
    cell.scope = 'col';
    heading.append(cell);
  }
  const body = element.createTBody();
  for (const entry of rows) {
    const tr = body.insertRow();
    for (const value of entry) {
      const td = tr.insertCell();
      if (value?.close) {
        const action = document.createElement('button');
        action.type = 'button';
        action.className = 'control-button quiet';
        action.textContent = value.allowed ? '模拟平仓' : '先暂停本组';
        action.setAttribute('aria-label', value.asset + ' ' + action.textContent);
        action.disabled = !value.allowed;
        action.addEventListener('click', () => showClose(value));
        td.append(action);
      } else if (Array.isArray(value)) {
        td.textContent = value[0];
        td.className = value[1];
      } else td.textContent = value;
    }
  }
  container.replaceChildren(element);
}

function animate(node, className) {
  if (motion.matches) return;
  node.classList.remove(className);
  requestAnimationFrame(() => requestAnimationFrame(() => node.classList.add(className)));
}

function connection(message, status, detail = '') {
  const node = $('connection');
  node.dataset.status = status;
  node.title = detail;
  if (node.lastElementChild.textContent !== message) node.lastElementChild.textContent = message;
}

function prepareCards() {
  cardNodes.clear();
  $('watch').replaceChildren();
  for (const asset of assetGroups[group]) {
    const button = document.createElement('button');
    button.className = 'quote';
    button.type = 'button';
    button.setAttribute('aria-label', asset + ' / USD 行情走势');
    button.setAttribute('aria-pressed', String(asset === selectedAsset));
    const header = document.createElement('span');
    header.className = 'quote-symbol';
    const badge = document.createElement('span');
    badge.className = 'coin';
    badge.dataset.asset = asset;
    badge.textContent = {BTC:'₿', ETH:'♦', SOL:'≋'}[asset] || asset[0];
    badge.setAttribute('aria-hidden', 'true');
    const currency = document.createElement('small');
    currency.textContent = '/ USD';
    header.append(badge, document.createTextNode(asset), currency);
    const body = document.createElement('span');
    const value = document.createElement('strong');
    const meta = document.createElement('small');
    meta.className = 'quote-meta';
    value.textContent = '—';
    meta.textContent = '等待已校验盘口';
    body.append(value, meta);
    const spark = document.createElement('canvas');
    spark.setAttribute('aria-hidden', 'true');
    button.append(header, body, spark);
    button.addEventListener('click', () => selectAsset(asset));
    $('watch').append(button);
    cardNodes.set(asset, {button, value, meta, spark, samples: [], lastMid: null, lastEvent: null});
  }
}

function selectAsset(asset) {
  if (!assetGroups[group].includes(asset)) return;
  selectedAsset = asset;
  syncTools();
  $('asset').value = asset;
  for (const [key, card] of cardNodes) card.button.setAttribute('aria-pressed', String(key === asset));
  selectChart('candles');
  renderAgent();
  orderPreview();
  refreshQuoteDisplay();
}

function sizeCanvas(canvas) {
  const width = canvas.clientWidth, height = canvas.clientHeight;
  if (!width || !height) return null;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const ctx = canvas.getContext('2d');
  ctx.scale(scale, scale);
  return {ctx, width, height};
}

function drawSpark(card) {
  const sized = sizeCanvas(card.spark);
  if (!sized || card.samples.length < 2) return;
  const {ctx, width, height} = sized;
  const marks = card.samples.map((item) => item[1]);
  const low = Math.min(...marks), high = Math.max(...marks);
  const start = card.samples[0][0], duration = card.samples.at(-1)[0] - start;
  ctx.strokeStyle = marks.at(-1) > marks[0] ? '#47d9ae' : marks.at(-1) < marks[0] ? '#ff8191' : '#85c7ff';
  ctx.lineWidth = 1.6;
  ctx.lineJoin = 'round';
  ctx.beginPath();
  card.samples.forEach(([time, mid], index) => {
    const x = 2 + (time - start) / duration * (width - 4);
    const y = high === low ? height / 2 : height - 3 - (mid - low) / (high - low) * (height - 6);
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();
}

function refreshQuoteDisplay() {
  if (group === 'C') return;
  const now = performance.now();
  const streaming = quotePacket?.group === group && now - streamSeen < quoteTransportWindow;
  const polling = !streaming && quoteSnapshot?.group === group && now - snapshotSeen < quoteTransportWindow;
  const active = streaming || polling;
  const packet = streaming ? quotePacket : polling ? quoteSnapshot : quotePacket || quoteSnapshot;
  const elapsed = (now - (streaming ? streamSeen : snapshotSeen)) / 1000;
  const rows = packet?.markets || [];
  const live = rows.filter(row => active && row.fresh &&
    packet.at - Math.min(row.event_at, row.seen) + elapsed <= (packet.book_max_age ?? 12));
  checkAlerts(live, packet?.group);
  const verified = new Set(live.map(row => row.asset));
  const watched = state?.portfolio_auto.validated_assets || [];
  const waiting = watched.filter(asset => !verified.has(asset));
  text('portfolio-market-health', !watched.length ? '' : !active ? '页面在恢复行情连接。'
    : waiting.length ? '策略等待有效盘口 · ' + waiting.join(' · ')
    : '策略盘口已校验 · ' + watched.length + '/' + watched.length);
  if (packet && !packet.enabled) connection('本组待启用', 'waiting');
  else if (live.length) connection('盘口在线 ' + live.length + '/' + assetGroups[group].length + (polling ? ' · 轮询' : ''), 'live');
  else if (packet?.error || (!active && (streamFailed || packet))) connection('行情连接中断', 'offline', packet?.error || '');
  else connection(rows.some((row) => row.seen) ? '等待新盘口' : '同步 Kraken 盘口', 'waiting');
  for (const row of rows) {
    const card = cardNodes.get(row.asset);
    if (!card) continue;
    const fresh = verified.has(row.asset);
    card.button.dataset.stale = String(!fresh);
    card.meta.textContent = fresh ? '中间价' : !active ? '页面行情重连中' : row.seen ? '盘口过期' : '等待已校验盘口';
    card.value.textContent = fresh ? usd(row.mid) : '—';
    if (fresh && row.event_at !== card.lastEvent) {
      if (card.lastMid !== null && usd(row.mid) !== usd(card.lastMid)) {
        card.value.classList.remove('tick-up', 'tick-down');
        animate(card.value, row.mid > card.lastMid ? 'tick-up' : 'tick-down');
      }
      card.lastMid = row.mid;
      card.lastEvent = row.event_at;
      if (!card.samples.length || packet.at - card.samples.at(-1)[0] >= .9) {
        card.samples.push([packet.at, row.mid]);
        card.samples = card.samples.filter(([time]) => packet.at - time <= 45);
        drawSpark(card);
      }
    } else if (!fresh && card.samples.length) {
      card.samples = [];
      card.lastMid = null;
      card.lastEvent = null;
      sizeCanvas(card.spark);
    }
  }
  $('submit-order').disabled = !state || pendingOrder !== null || !live.some((row) => row.asset === $('asset').value);
  text('market-title', '盘口与延迟');
  text('market-note', 'Kraken Spot · WebSocket v2 · 事件及接收时间均为多伦多时间 · 时差含时钟偏差');
  if (!active) {
    table('market', [], [], '等待浏览器收到已校验的 Kraken 盘口。');
    return;
  }
  table('market', ['交易对','买一 USD','卖一 USD','中间价 USD','价差 bps','交易所事件','本机接收','接收时差 ms','状态'],
    rows.map((r) => [
      r.asset + ' / USD', verified.has(r.asset) ? price(r.bid) : '—', verified.has(r.asset) ? price(r.ask) : '—',
      verified.has(r.asset) ? price(r.mid) : '—', verified.has(r.asset) ? number(r.spread_bps) : '—',
      preciseAt(r.event_at), preciseAt(r.seen), number(r.latency_ms),
      verified.has(r.asset) ? ['已校验','positive'] : r.seen ? ['过期','negative'] : ['待同步','']
    ]), '等待行情。');
}

async function refreshQuoteSnapshot() {
  if (!stream || snapshotRequest === stream ||
      (quotePacket?.group === group && performance.now() - streamSeen < quoteTransportWindow)) return;
  const source = stream;
  const started = performance.now();
  snapshotRequest = source;
  try {
    const response = await fetch('/api/quotes?group=' + group + '&snapshot=1',
      {cache:'no-store', signal:AbortSignal.timeout(1600)});
    if (!response.ok) return;
    const next = await response.json();
    if (source !== stream || next.group !== group || performance.now() - started >= quoteTransportWindow) return;
    quoteSnapshot = next;
    snapshotSeen = started;
  } catch {
    // Keep showing the feed state while the next request retries.
  } finally {
    if (snapshotRequest === source) snapshotRequest = null;
    if (source === stream) refreshQuoteDisplay();
  }
}

function openQuoteStream() {
  stream?.close();
  stream = null;
  streamFailed = false;
  quotePacket = null;
  quoteSnapshot = null;
  snapshotSeen = 0;
  streamSeen = 0;
  prepareCards();
  if (group === 'C') {
    connection('DEX 定时扫描', 'waiting');
    $('submit-order').disabled = true;
    return;
  }
  refreshQuoteDisplay();
  const source = new EventSource('/api/quotes?group=' + group);
  stream = source;
  source.onmessage = (event) => {
    if (source !== stream) return;
    streamFailed = false;
    quotePacket = JSON.parse(event.data);
    streamSeen = performance.now();
    refreshQuoteDisplay();
  };
  source.onerror = () => {
    if (source !== stream) return;
    streamFailed = true;
    streamSeen = -Infinity;
    refreshQuoteDisplay();
    refreshQuoteSnapshot();
  };
}

async function loadSeries(force = false) {
  if (group === 'C' || chartMode !== 'market') return;
  const key = group + '/' + selectedAsset;
  if (!force && requestedSeries === key) return;
  const changed = requestedSeries !== key;
  requestedSeries = key;
  if (changed) {
    marketPoints = [];
    scheduleCurve();
  }
  const token = ++seriesRequest;
  try {
    const [cohort, asset] = key.split('/');
    const response = await fetch('/api/market-series?group=' + cohort + '&asset=' + asset, {cache:'no-store'});
    if (token !== seriesRequest || requestedSeries !== key) return;
    if (!response.ok) {
      marketPoints = [];
      scheduleCurve();
      return;
    }
    const points = await response.json();
    if (token !== seriesRequest || requestedSeries !== key) return;
    if (JSON.stringify(points) !== JSON.stringify(marketPoints)) {
      const reveal = marketPoints.length === 0 && points.length > 0;
      marketPoints = points;
      scheduleCurve();
      if (reveal) animate($('curve'), 'chart-reveal');
    }
  } catch {
    if (token === seriesRequest && requestedSeries === key) scheduleCurve();
  }
}

function selectChart(mode) {
  chartMode = group === 'C' ? 'equity' : mode;
  $('chart-market').disabled = $('chart-candles').disabled = group === 'C';
  const candles = chartMode === 'candles';
  $('home-chart').hidden = !candles;
  document.querySelector('.chart-content').hidden = candles;
  if(candles){
    const src='/chart?embed=1&frame=1h&asset='+encodeURIComponent(selectedAsset);
    if($('home-chart').getAttribute('src')!==src)$('home-chart').src=src;
    text('chart-title',selectedAsset+' / USD');
    text('chart-note','Kraken 现货 · 已收盘 K 线 · UTC');
  }
  for (const item of ['candles','market','equity']) $('chart-' + item).setAttribute('aria-pressed', String(item === chartMode));
  hover = null;
  scheduleCurve();
  if (chartMode === 'market') loadSeries();
}

function scheduleCurve() {
  if (!frame) frame = requestAnimationFrame(() => {
    frame = 0;
    curve();
  });
}

function curve() {
  const canvas = $('curve');
  const sized = sizeCanvas(canvas);
  const tooltip = $('chart-hover');
  if (!sized) return;
  const {ctx, width, height} = sized;
  if(chartMode==='candles')return;
  const isMarket = chartMode === 'market';
  const source = isMarket ? marketPoints : state?.group === group ? state.curve : [];
  const period = Number($('periods').querySelector('[aria-pressed=true]').dataset.period);
  const points = period ? source.filter(p => p[0] >= source.at(-1)[0]-period*60) : source;
  const visible = points.map(p=>p[1]);
  text('range-info', visible.length ? '高 '+usd(Math.max(...visible))+'　低 '+usd(Math.min(...visible)) : '暂无区间数据');
  text('chart-title', isMarket ? selectedAsset + ' / USD' : '组合净值');
  text('chart-note', isMarket ? 'Kraken 现货 · 最近 30 分钟 · 1 分钟已收盘价'
    : '组合账本 · 最近 2.5 小时 · 最多每 15 秒一个点');
  text('chart-value', isMarket ? usd(points.at(-1)?.[1]) : money(state?.group === group ? state.account.equity : null));
  const change = isMarket && points.length >= 2 ? points.at(-1)[1] / points[0][1] - 1 : null;
  text('chart-change', change === null ? '' : (change > 0 ? '+' : '') + pct(change) + ' 区间');
  $('chart-change').className = change > 0 ? 'positive' : change < 0 ? 'negative' : '';
  tooltip.hidden = true;
  chartLayout = null;
  ctx.font = '11px ' + getComputedStyle(document.body).fontFamily;
  ctx.fillStyle = '#a2b0c3';
  if (points.length < 2) {
    ctx.fillText(isMarket ? '等待已收盘的历史 K 线' : '收集组合净值中', 8, height / 2);
    return;
  }
  const values = points.map(([,value]) => value);
  const min = Math.min(...values), max = Math.max(...values);
  const padding = Math.max((max - min) * .15, Math.abs(max) * .00015);
  const low = min - padding, range = max + padding - low;
  const top = 15, bottom = height - 30;
  ctx.textAlign = 'right';
  const ticks = Array.from({length:5}, (_, i) => low + range * i / 4);
  const axisLabel = (value) => value >= 1 ? number(value) : px.format(value);
  const left = Math.max(43, Math.ceil(Math.max(...ticks.map(v => ctx.measureText(axisLabel(v)).width))) + 10);
  const right = width - 14, duration = points.at(-1)[0] - points[0][0];
  const x = (t) => left + (t - points[0][0]) / duration * (right - left);
  const y = (v) => bottom - (v - low) / range * (bottom - top);
  chartLayout = {points, x};
  ctx.strokeStyle = '#2b3442';
  ctx.lineWidth = 1;
  for (const value of ticks) {
    ctx.beginPath(); ctx.moveTo(left, y(value)); ctx.lineTo(right, y(value)); ctx.stroke();
    ctx.fillText(axisLabel(value), left - 7, y(value) + 4);
  }

  const segments = [[]];
  points.forEach((point, i) => {
    if (i && point[0] - points[i - 1][0] > (isMarket ? 60 : 30)) segments.push([]);
    segments.at(-1).push(point);
  });
  const shade = ctx.createLinearGradient(0, top, 0, bottom);
  shade.addColorStop(0, '#85c7ff37');
  shade.addColorStop(1, '#85c7ff04');
  const trace = (segment) => {
    ctx.beginPath();
    segment.forEach(([time, value], i) => i ? ctx.lineTo(x(time), y(value)) : ctx.moveTo(x(time), y(value)));
  };
  for (const segment of segments) {
    trace(segment);
    ctx.lineTo(x(segment.at(-1)[0]), bottom);
    ctx.lineTo(x(segment[0][0]), bottom);
    ctx.closePath();
    ctx.fillStyle = shade;
    ctx.fill();
    trace(segment);
    ctx.strokeStyle = '#85c7ff';
    ctx.lineWidth = 2.2;
    ctx.lineJoin = 'round';
    ctx.stroke();
  }
  const tail = points.at(-1);
  ctx.beginPath(); ctx.arc(x(tail[0]), y(tail[1]), 4, 0, Math.PI * 2); ctx.fillStyle = '#85c7ff'; ctx.fill();
  ctx.textAlign = 'left'; ctx.fillStyle = '#a2b0c3';
  ctx.fillText(at(points[0][0]), left, height - 9);
  ctx.textAlign = 'right';
  ctx.fillText(at(tail[0]), right, height - 9);
  if (hover === null) return;
  const i = Math.min(Math.max(hover, 0), points.length - 1);
  const point = points[i], cursor = x(point[0]);
  ctx.setLineDash([3, 3]);
  ctx.beginPath(); ctx.moveTo(cursor, top); ctx.lineTo(cursor, bottom);
  ctx.strokeStyle = '#85c7ff'; ctx.lineWidth = 1; ctx.stroke();
  ctx.setLineDash([]);
  ctx.beginPath(); ctx.arc(cursor, y(point[1]), 4, 0, Math.PI * 2); ctx.fillStyle = '#85c7ff'; ctx.fill();
  tooltip.value = at(point[0]) + ' · ' + usd(point[1]);
  tooltip.hidden = false;
  tooltip.classList.toggle('chart-hover-end', cursor >= width / 2);
}

function renderAutomation() {
  const control = state?.automation;
  const mode = !control?.available ? 'inactive' : control.paused ? 'paused' : control.configured ? 'running' : 'waiting';
  const watchingDex = group === 'C';
  text('automation-heading', watchingDex ? '链上数据控制' : '本组策略控制');
  $('automation-status').dataset.mode = mode;
  text('automation-status', !control ? '读取中'
    : {inactive:'本组未启用', paused:'本组已暂停', waiting:'等待策略', running:'本组运行中'}[mode]);
  text('automation-note', watchingDex ? '控制新池发现、收盘 K 线和公开报价采集。'
    : mode === 'paused' ? '组合与独立策略的自动买卖均已暂停，持仓继续计价。'
      : '控制本组组合与独立策略的自动买卖，包括自动止损。');
  text('pause-group', watchingDex ? (mode === 'paused' ? '恢复 C 组采集' : '暂停 C 组采集')
    : (mode === 'paused' ? '恢复本组' : '暂停本组'));
  $('pause-group').disabled = pendingAutomation || !control?.available;
  $('pause-all').disabled = pendingAutomation || !control?.any_running;
}

function exposureLabel(reason) {
  const labels = {asset:'单币仓位', gross:'组合总仓位', correlated:'高相关币种合计仓位'};
  const label = labels[reason];
  const limit = state?.maximum_weights?.[reason];
  return label && isNumber(limit) ? label + '上限 ' + (limit * 100).toFixed(0) + '%' : label;
}

function orderPreview() {
  const buy = $('side').value === 'buy';
  const amount = $('amount').valueAsNumber;
  const rate = state?.taker_fee;
  const asset = $('asset').value;
  const capacity = state?.buy_capacity?.[asset];
  const maximum = capacity?.maximum;
  const over = buy && isNumber(maximum) && isNumber(amount) && amount > maximum;
  const reasons = {cash:'剩余模拟现金不足', drawdown:'当前回撤已触发买入暂停', valuation:'部分持仓暂时无法估值',
    book:'等待有效盘口', spread:'当前价差过大', depth:'可见盘口深度', managed:'该币种已有自动模拟持仓'};
  $('buy-limit').hidden = !buy || !capacity;
  $('buy-limit').classList.toggle('error', over);
  $('use-buy-limit').disabled = !buy || !isNumber(maximum) || maximum < 10;
  if (capacity) {
    const detail = exposureLabel(capacity.reason) || reasons[capacity.reason] || '';
    text('buy-limit-note', isNumber(maximum) && maximum >= 10 ? asset + ' 当前最多可买 ' + money(maximum) + '（估算）'
      : !isNumber(maximum) ? detail : '当前无可用买入额度 · ' + detail);
  }
  $('submit-order').firstChild.textContent = buy ? '模拟买入 ' : '模拟卖出 ';
  text('order-preview', !isNumber(amount) || amount < 10 ? '最低模拟名义金额 $10.00'
    : over ? '金额超过当前买入额度。' + (exposureLabel(capacity.reason) ? '已触及' + exposureLabel(capacity.reason) + '。' : '')
    : buy && isNumber(rate) ? '预计扣除 ' + money(amount * (1 + rate)) + '（含买入费）'
    : '按实际成交额扣费结算');
}

$('use-buy-limit').addEventListener('click', () => {
  const maximum = state?.buy_capacity?.[$('asset').value]?.maximum;
  if (isNumber(maximum) && maximum >= 10) {
    $('amount').value = maximum.toFixed(2);
    if ($('order-result').classList.contains('error')) text('order-result', '');
    orderPreview();
  }
});

function closeAction(account, asset, position, allowed) {
  return {close:true, account, asset, quantity:position.qty, invested:position.invested, allowed};
}

function showClose(action) {
  closePlan = {group, asset:action.asset, account:action.account, quantity:action.quantity,
    request_id:crypto.randomUUID()};
  text('close-description', '将卖出全部 ' + px.format(action.quantity) + ' ' + action.asset +
    ' · 当前投入 ' + money(action.invested));
  $('close-error').hidden = true;
  $('close-dialog').showModal();
}

async function paperRequest(path, input) {
  const response = await fetch(path, {method:'POST',headers:{'Content-Type':'application/json','X-QuantLab':'paper'},
    body:JSON.stringify(input)});
  const result = await response.json();
  if (!response.ok) {
    const messages = {
      'No fresh, eligible Kraken order book':'盘口已过期，等待新的 Kraken 报价后重试。',
      'The position changed; reopen the confirmation to review it':'持仓已变化，请关闭窗口后重新确认。',
      'Pause this group before closing a strategy position':'请先暂停本组自动模拟。',
      'Spread exceeds 1%':'当前价差超过 1%，暂无法模拟成交。',
      'Insufficient position or visible order book depth':'持仓或可见盘口深度不足。',
      'Insufficient paper cash':'剩余模拟现金不足，请降低金额。',
      'Order breaches the asset exposure limit':'模拟买入被拦截，超过' + (exposureLabel('asset') || '单币仓位上限') + '。可点「填入上限」。',
      'Order breaches the gross exposure limit':'模拟买入被拦截，超过' + (exposureLabel('gross') || '组合总仓位上限') + '。可点「填入上限」。',
      'Order breaches the correlated exposure limit':'模拟买入被拦截，超过' + (exposureLabel('correlated') || '高相关币种合计仓位上限') + '。可点「填入上限」。',
      'Order breaches the asset or gross exposure limit':'模拟买入被拦截，超过单币或组合仓位上限。请查看当前可买额度。',
      'Risk must be 0.01% to 100% with at most two decimals':'请输入 0.01 到 100 之间的百分比，最多两位小数。',
      'Use full close to exit a position managed by portfolio automation':'该币种由组合自动模拟管理。可在持仓中使用模拟平仓。',
      'This portfolio has changed; reload and try again':'当前组合已经切换，请刷新后再操作。',
      'Enter an initial amount between $0.01 and $1,000,000,000 with up to two decimals':
        '请输入 $0.01 到 $1,000,000,000 之间的金额，最多两位小数。',
    };
    const error = Error(messages[result.error] || result.error || '请求失败，请重试。');
    error.rejected = true;
    throw error;
  }
  return result;
}

function actionMessage(id, message, failed=false) {
  const element = $(id);
  element.hidden = !message;
  element.classList.toggle('error', failed);
  element.textContent = message;
}

async function setAutomation(target, paused) {
  if (pendingAutomation) return;
  const selected = group;
  pendingAutomation = true;
  actionMessage('automation-message', '正在更新…');
  renderAutomation();
  try {
    const result = await paperRequest('/api/paper-automation', {group:target, paused});
    stateVersion++;
    if (selected === group) {
      actionMessage('automation-message', result.groups.length > 1 ? '已暂停全部自动模拟。'
        : result.paused ? '已暂停本组自动模拟。' : '已恢复本组自动模拟。');
    }
  } catch (error) {
    if (selected === group) actionMessage('automation-message', error.message, true);
  } finally {
    pendingAutomation = false;
    refresh();
  }
}

function renderCapitalActions() {
  $('setup-capital').disabled = !state || pendingSetup || pendingOrder !== null;
  $('show-history').hidden = !state?.archive_count;
}

$('setup-capital').addEventListener('click', () => {
  if (!state || pendingOrder) return;
  setupPlan = {group, account:state.account.id};
  text('setup-heading', group + ' 组设置起始资金');
  text('setup-note', '新一轮以空仓开始。上一轮的持仓和成交可在「历史账本」查看。');
  $('capital-amount').value = state.account.initial.toFixed(2);
  actionMessage('setup-error', '');
  $('capital-dialog').showModal();
  $('capital-amount').select();
});
$('setup-cancel').addEventListener('click', () => $('capital-dialog').close());
$('capital-dialog').addEventListener('cancel', event => {
  if (pendingSetup) event.preventDefault();
});
$('capital-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (pendingSetup || !setupPlan) return;
  const initial = $('capital-amount').value;
  if (setupPlan.initial !== initial) {
    setupPlan.initial = initial;
    setupPlan.request_id = crypto.randomUUID();
  }
  pendingSetup = true;
  const controls = ['capital-amount','setup-confirm','setup-cancel'];
  for (const id of controls) $(id).disabled = true;
  actionMessage('setup-error', '');
  try {
    const result = await paperRequest('/api/paper-initialize', setupPlan);
    stateVersion++;
    state = null;
    tradeAccount = '';
    tradeVersion++;
    renderCapitalActions();
    renderPortfolioAuto();
    $('submit-order').disabled = true;
    $('capital-dialog').close();
    text('order-result', '');
    actionMessage('close-status', '');
    actionMessage('capital-status', '已开始新一轮模拟 · 起始资金 ' + money(result.initial));
  } catch (error) {
    actionMessage('setup-error', error.message, true);
  } finally {
    pendingSetup = false;
    for (const id of controls) $(id).disabled = false;
    refresh();
  }
});

async function historyRequest(account) {
  const path = '/api/paper-history?group=' + group + (account ? '&account=' + encodeURIComponent(account) : '');
  const response = await fetch(path, {cache:'no-store'});
  if (!response.ok) throw Error('历史账本读取失败，请重试。');
  return response.json();
}

async function showArchive() {
  const id = $('history-select').value;
  const cycle = historyEntries.find(item => item.id === id);
  if (!cycle) return;
  const version = ++historyVersion;
  text('history-status', '正在读取…');
  text('history-summary', '起始资金 ' + money(cycle.initial) + ' · 归档现金 ' + money(cycle.cash) +
    ' · 持仓成本 ' + money(cycle.invested) + ' · 归档净值 ' + money(cycle.archived_equity));
  table('history-positions', [], [], '读取中…');
  table('history-fills', [], [], '读取中…');
  try {
    const details = await historyRequest(id);
    if (version !== historyVersion) return;
    text('history-status', '已归档 · ' + cycle.fills + ' 笔模拟成交');
    table('history-positions', ['币种','数量','持仓成本'], details.positions.map(p =>
      [p.asset, px.format(p.qty), money(p.basis)]), '归档时为空仓。');
    table('history-fills', ['时间','币种','方向','成交额','费用'], details.fills.map(f =>
      [at(f.at), f.asset, f.side === 'buy' ? '买入' : '卖出', money(f.qty * f.price), money(f.fee)]), '暂无模拟成交。');
  } catch (error) {
    if (version === historyVersion) text('history-status', error.message);
  }
}

$('show-history').addEventListener('click', async () => {
  const version = ++historyVersion;
  historyEntries = [];
  text('history-heading', group + ' 组历史账本');
  text('history-status', '正在读取…');
  text('history-summary', '');
  options($('history-select'), []);
  table('history-positions', [], [], '读取中…');
  table('history-fills', [], [], '读取中…');
  $('history-dialog').showModal();
  try {
    const entries = await historyRequest();
    if (version !== historyVersion) return;
    historyEntries = entries;
    options($('history-select'), entries.map((item, i) => [item.id, '归档 ' + at(item.archived_at) + ' ET · ' + money(item.initial) + ' · 第 ' + (entries.length - i) + ' 轮']));
    if (entries.length) await showArchive();
    else text('history-status', '暂无历史账本。');
  } catch (error) {
    if (version === historyVersion) text('history-status', error.message);
  }
});
$('history-select').addEventListener('change', showArchive);
$('history-dialog').addEventListener('close', () => { historyVersion++; });

const portfolioStrategyNames = {
  momentum:'动量', mean_reversion:'均值回归', trend_following:'趋势跟随',
  volume_breakout:'放量突破', volatility_breakout:'波动突破',
};
const portfolioSteps = {'5m':300, '15m':900, '1h':3600};
const portfolioRiskFormat = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2, maximumFractionDigits: 8, useGrouping: false,
});

function portfolioRecommendedRisk(model, input) {
  if (!model?.risk_recommendation) return model?.recommended_risk_pct ?? null;
  const {max_pct, max_loss, step} = model.risk_recommendation;
  const capital = input.valueAsNumber;
  if (!input.validity.valid || !isNumber(capital)) return max_pct;
  const cap = Math.min(max_pct, max_loss * 100 / capital);
  const units = Math.round(1 / Number(step));
  return Math.floor(cap * units + 1e-8) / units;
}

function renderPortfolioAuto() {
  const model = state?.portfolio_auto;
  if (state && portfolioRiskAccount !== state.account.id) {
    portfolioRiskAccount = state.account.id;
    portfolioSettingsEdited = false;
    portfolioFollowRisk = model?.risk_configured === false;
  }
  const capitalInput = $('portfolio-cash-budget');
  const riskInput = $('portfolio-risk');
  const timeframe = $('portfolio-timeframe');
  const recommendation = $('portfolio-risk-recommendation');
  const savedFrame = model?.timeframe || '1h';
  const coverage = model?.validated_timeframes ?? {'1h':model?.validated_assets || []};
  const frameOptions = Object.keys(portfolioSteps).filter(frame => coverage[frame]?.length || frame === '1h' || frame === savedFrame);
  options(timeframe, frameOptions.map(frame => [frame, durations[frame] +
    (coverage[frame]?.length ? ' · ' + coverage[frame].length + ' 币' : ' · 待验证')]));
  if (model && !portfolioSettingsEdited) {
    capitalInput.value = model.capital_budget ?? '';
    riskInput.value = model.risk_pct;
    timeframe.value = savedFrame;
  }
  $('model-field').hidden=group!=='A';
  if(!portfolioSettingsEdited)$('model-mode').value=model?.ai?'ridge':'rules';
  const aiDraft=group==='A' && $('model-mode').value==='ridge';
  if(aiDraft)timeframe.value='1h';
  $('model-mode').disabled=portfolioPending || !model?.available;
  const suggestedRisk = portfolioRecommendedRisk(model, capitalInput);
  if (portfolioFollowRisk && suggestedRisk !== null) riskInput.value = portfolioRiskFormat.format(suggestedRisk);
  const legacy = model?.enabled && !isNumber(model.capital_budget);
  let mode = !model?.available ? 'inactive' : !model.enabled ? 'off' : model.group_paused ? 'paused' : 'active';
  if (mode === 'active' && !legacy) {
    if (!model.ai && !model.validated_assets.length) mode = 'waiting';
    else if (model.startup_pending) mode = 'checking';
  }
  $('auto-indicator').dataset.mode = mode;
  text('auto-indicator', model?.enabled ? '已开启 · 展开管理' : '未开启');
  $('portfolio-auto-status').dataset.mode = mode;
  text('portfolio-auto-status', !model ? '读取中' : {
    inactive:'本组不可用', off:'未启动', paused:'本组已暂停', active:'运行中',
    checking:'正在检查信号', waiting:'等待策略验证',
  }[mode]);
  text('portfolio-strategy-note', model?.ai ? 'AI · 小时评估 BTC、ETH、SOL' : legacy ? '当前运行 1 小时动量 · 保存预算后切换到自动选策略' :
    model?.validated_assets.length ? durations[savedFrame] + '可选策略覆盖 · ' + model.validated_assets.join(' · ') :
    model?.available ? '等待本组 ' + durations[savedFrame] + '策略验证' : '自动选择有验证记录的策略');
  text('portfolio-pool-total', money(model?.capital_budget));
  text('portfolio-pool-used', money(model?.capital_used));
  text('portfolio-pool-free', money(model?.capital_available));
  const rate = riskInput.valueAsNumber;
  const capital = capitalInput.valueAsNumber;
  const equity = state?.account.equity;
  text('portfolio-budget', '止损预算 ' + money(riskInput.validity.valid && capitalInput.validity.valid &&
    isNumber(equity) && isNumber(capital) ? Math.min(capital, equity) * rate / 100 : null));
  const riskDraft = Boolean(model?.risk_configured && rate !== model.risk_pct);
  $('portfolio-saved-risk').dataset.draft = riskDraft;
  text('portfolio-saved-risk', riskDraft ? '未保存 · 生效值 ' + portfolioRiskFormat.format(model.risk_pct) + '%' : '');
  recommendation.textContent = suggestedRisk === null ? '用建议值' : '建议 ' + portfolioRiskFormat.format(suggestedRisk) + '%';
  recommendation.disabled = portfolioPending || !model?.available;
  riskInput.disabled = capitalInput.disabled = portfolioPending || !model?.available;
  timeframe.disabled = aiDraft || portfolioPending || !model?.available;
  text('portfolio-frame-note', timeframe.value !== savedFrame ? '未保存 · 当前 ' + durations[savedFrame]
    : frameOptions.length > 1 ? '每根收盘后评估' : '短周期等待合格结果');
  $('portfolio-start').disabled = portfolioPending || !model?.available;
  text('portfolio-start', model?.enabled && !model.group_paused ? '保存预算和风险' : '启动自动模拟');
  $('portfolio-check').hidden = !model?.enabled || model.group_paused || legacy || (!model.ai && !model.validated_assets.length);
  $('portfolio-check').disabled = portfolioPending || model?.startup_pending;
  $('portfolio-start-scope').hidden = !model?.available || !model.group_paused;
  $('portfolio-stop').hidden = !model?.enabled;
  $('portfolio-stop').disabled = portfolioPending;
  const warning = model?.lots.find(lot => lot.exit_error);
  const latest = model?.latest;
  const recent = model?.allocations || [];
  const filled = recent.filter(item => item.status === 'bought');
  const decisions = {
    no_signal:'暂无买卖信号', holding:'继续持有', exit_requested:'策略已请求退出',
    manual_holding:'已有手动持仓，本次跳过', below_minimum:'预算计算出的委托低于 $10',
    bought:'已模拟买入', budget_used:'可分配预算不足', unavailable_window:'历史行情未通过数据检查',
  };
  let message = {
    paused:'点「启动自动模拟」即可从这里恢复。',
    checking:'正在评估最近收盘的 ' + durations[savedFrame] + '行情，有合格信号时使用当前盘口成交。',
    waiting:'本组有合格的 ' + durations[savedFrame] + '验证结果后开始评估。',
  }[mode] || '';
  if (warning) message = warning.asset + ' 的自动退出等待合格盘口，仍可检查持仓。';
  else if (!message && latest) {
    message = '最近评估 · ' + at(latest.bar_end);
    if (filled.length) message += ' · 已模拟买入 ' + filled.length + ' 笔';
    else if (recent.some(item => item.status === 'no_signal') &&
             recent.every(item => ['no_signal', 'manual_holding', 'holding'].includes(item.status))) {
      message += ' · 暂无买入信号，预算留在现金中';
    } else message += ' · ' + latest.asset + ' · ' + (decisions[latest.status] || '模拟委托未通过风控');
  } else if (!message && mode === 'active') message = '等待已收盘的 ' + durations[savedFrame] + '行情，数据就绪后自动检查。';
  text('portfolio-decision', message);
  const step = portfolioSteps[savedFrame];
  const barEnd = model && Math.floor(state.at / step) * step;
  text('portfolio-next-check', mode === 'active' && latest
    ? '每 ' + durations[savedFrame] + '评估 · ' + (latest.bar_end < barEnd ? '最新评估待完成，行情就绪后自动重试'
      : '下次计划检查 ' + at(barEnd + step) + ' ET') : '');
  const allocations = $('portfolio-allocations');
  allocations.hidden = !filled.length;
  allocations.replaceChildren(...filled.map(item => {
    const li = document.createElement('li');
    const strategy = portfolioStrategyNames[item.strategy || 'momentum'];
    li.textContent = item.asset + ' · ' + strategy + ' · 买入 ' + money(item.amount) + ' · 预计止损 ' +
      money(item.estimated_loss);
    return li;
  }));
}

async function savePortfolioAuto(enabled, checkOnly = false) {
  if (portfolioPending || !state?.portfolio_auto.available) return;
  portfolioPending = true;
  const selected = group;
  const account = state.account.id;
  const startNow = checkOnly || (enabled && (!state.portfolio_auto.enabled || state.portfolio_auto.group_paused));
  const useDraft = enabled && !checkOnly;
  const risk = useDraft ? $('portfolio-risk').value : state.portfolio_auto.risk_pct;
  const capital = useDraft ? $('portfolio-cash-budget').value : state.portfolio_auto.capital_budget;
  const ai = useDraft ? group==='A' && $('model-mode').value==='ridge' : !!state.portfolio_auto.ai;
  const timeframe = useDraft ? $('portfolio-timeframe').value : state.portfolio_auto.timeframe;
  renderPortfolioAuto();
  actionMessage('portfolio-message', '');
  try {
    const result = await paperRequest('/api/paper-auto-settings', {
      group:selected, account, enabled, risk_pct:risk, capital_budget:capital, start_now:startNow, timeframe, ai,
    });
    stateVersion++;
    if (selected === group && account === state?.account.id) {
      if (!checkOnly) {
        portfolioSettingsEdited = false;
        portfolioFollowRisk = false;
      }
      const model = state.portfolio_auto;
      model.ai = !!result.ai;
      model.enabled = result.enabled;
      model.risk_pct = result.risk_pct;
      model.capital_budget = result.capital_budget;
      model.risk_configured = true;
      if (result.timeframe && result.timeframe !== model.timeframe) {
        model.timeframe = result.timeframe;
        model.validated_assets = model.validated_timeframes?.[result.timeframe] || [];
        model.latest = null;
        model.allocations = [];
      }
      if (Object.hasOwn(result, 'startup_bar')) model.startup_pending = result.startup_bar !== null;
      const started = startNow && Object.hasOwn(result, 'startup_bar');
      if (started) {
        model.group_paused = false;
        model.startup_pending = result.startup_bar !== null;
      }
      const saved = started && model.validated_assets.length ? '已启动 · ' : '已保存 · ';
      if (checkOnly) actionMessage('portfolio-message', model.startup_pending ? '已请求检查最新收盘信号。' : '本周期已评估。');
      else actionMessage('portfolio-message', enabled ? saved + money(result.capital_budget) +
        ' 自动预算 · 每笔风险 ' + portfolioRiskFormat.format(result.risk_pct) + '% · ' +
        durations[model.timeframe] + '评估' : '组合自动模拟已停止。');
    }
  } catch (error) {
    if (selected === group) actionMessage('portfolio-message', error.message, true);
  } finally {
    portfolioPending = false;
    renderPortfolioAuto();
    refresh();
  }
}

function holdingTime(value) {
  let seconds = Math.floor(value);
  const result = [];
  for (const [unit, period] of [['天',86400],['小时',3600],['分',60],['秒',1]]) {
    const count = Math.floor(seconds / period);
    if (count) result.push(count + unit);
    seconds %= period;
  }
  return result.slice(0,2).join(' ') || '0 秒';
}

function profit(value) {
  return [(value > 0 ? '+' : '') + money(value), value > 0 ? 'positive' : value < 0 ? 'negative' : ''];
}

async function loadTradePnl() {
  if (!tradeAccount) return;
  const request = ++tradeVersion;
  const query = '/api/paper-trade-pnl?group=' + group + '&account=' + encodeURIComponent(tradeAccount) + '&page=' + tradePage;
  try {
    const response = await fetch(query, {cache:'no-store'});
    if (!response.ok) throw Error('逐笔盈亏读取失败，请重试。');
    const data = await response.json();
    if (request !== tradeVersion) return;
    tradePage = data.page;
    const pages = Math.max(1, Math.ceil(data.total / data.limit));
    text('trade-page-status', '第 ' + tradePage + ' / ' + pages + ' 页 · 共 ' + data.total + ' 笔');
    $('trade-prev').disabled = tradePage <= 1;
    $('trade-next').disabled = tradePage >= pages;
    const statuses = {open:'持仓中', partial:'部分卖出', closed:'已平仓'};
    table('trade-rows', ['币种','合计盈亏','持有时长','状态','已实现盈亏','浮动盈亏','买入成本','来源','买入时间','最近卖出'],
      data.entries.map(item => [
        item.asset, profit(item.net), holdingTime(item.duration),
        data.archived && item.status !== 'closed' ? '归档持仓' : statuses[item.status],
        profit(item.realized), profit(item.unrealized), money(item.cost),
        data.comparison ? '独立策略' : item.origin === 'auto' ?
          '组合自动 · ' + (portfolioStrategyNames[item.strategy] || item.strategy || '动量') + ' · ' +
          (item.timeframe || '1h') : '手动',
        at(item.at), at(item.last_exit),
      ]), '完成模拟买入后，这里会显示这一笔的盈亏和持有时长。');
  } catch (error) {
    if (request === tradeVersion) text('trade-page-status', error.message);
  }
}

function renderTradeAccounts() {
  const accounts = [[state.account.id,'当前组合账户'],
    ...state.candidates.filter(row => row.fills).map(row => [row.id, row.strategy + ' · ' + row.asset + ' / ' + row.timeframe]),
    ...(state.archives || []).map(row => [row.account, '历史账本 · ' + at(row.archived_at)])];
  if (!accounts.some(([id]) => id === tradeAccount)) {
    tradeAccount = state.account.id;
    tradePage = 1;
    table('trade-rows', [], [], '读取逐笔盈亏…');
  }
  options($('trade-account'), accounts);
  $('trade-account').value = tradeAccount;
  loadTradePnl();
}

for (const id of ['portfolio-risk', 'portfolio-cash-budget']) {
  $(id).addEventListener('input', () => {
    portfolioSettingsEdited = true;
    if (id === 'portfolio-risk') portfolioFollowRisk = false;
    renderPortfolioAuto();
  });
}
$('portfolio-timeframe').addEventListener('change', () => {
  portfolioSettingsEdited = true;
  renderPortfolioAuto();
});
$('portfolio-risk-recommendation').addEventListener('click', () => {
  portfolioFollowRisk = true;
  portfolioSettingsEdited = true;
  renderPortfolioAuto();
});
$('portfolio-auto-form').addEventListener('submit', event => {
  event.preventDefault();
  savePortfolioAuto(true);
});
$('portfolio-stop').addEventListener('click', () => savePortfolioAuto(false));
$('portfolio-check').addEventListener('click', () => savePortfolioAuto(true, true));
$('trade-account').addEventListener('change', event => {
  tradeAccount = event.target.value;
  tradePage = 1;
  table('trade-rows', [], [], '读取逐笔盈亏…');
  loadTradePnl();
});
for (const [id, delta] of [['trade-prev', -1], ['trade-next', 1]]) {
  $(id).addEventListener('click', () => {
    tradePage += delta;
    $('trade-prev').disabled = $('trade-next').disabled = true;
    loadTradePnl();
  });
}

function renderPaper() {
  const account = state.account;
  text('initial', money(account.initial));
  text('invested', money(account.invested));
  text('invested-note', account.invested === 0 ? '暂无持仓，成交后计入' : '含买入手续费');
  text('cash', money(account.cash));
  text('equity', money(account.equity));
  text('capital-return', isNumber(account.return) ? '组合收益 ' + pct(account.return) : '等待可用估值');
  $('capital-return').className = account.return > 0 ? 'positive' : account.return < 0 ? 'negative' : '';
  text('sharpe', number(state.sharpe));
  renderAutomation();
  renderCapitalActions();
  renderPortfolioAuto();
  renderAgent();
  renderTradeAccounts();
  orderPreview();
  const invested = isNumber(account.equity) && account.equity > 0 && isNumber(account.cash)
    ? Math.max(0, account.equity - account.cash) : null;
  text('allocation', invested === null ? '—' : pct(invested / account.equity));
  text('allocation-note', invested === null ? '等待估值' : '持仓市值 '+money(invested));
  text('drawdown', pct(account.max_dd));
  text('risk', account.halt ? '已暂停新增敞口' : '买入暂停阈值 15%');
  text('cost', money(account.fees + account.slippage));
  text('fee-slip', '手续费 ' + money(account.fees) + ' / 滑点 ' + money(account.slippage));
  text('order-note', group === 'C' ? 'C 组正在积累模拟交易所需数据' :
    state.paper_enabled ? '按 Kraken 可见深度模拟成交' : '启动时加 --group-b 启用本组');
  if (group === 'C') {
    const watch = state.dex_watch;
    const pools = watch?.pools || [];
    const dexMode = watch?.paused ? 'paused' : state.errors.dex_screener ? 'waiting' : 'active';
    $('dex-watch-status').dataset.mode = dexMode;
    text('dex-watch-status', {paused:'采集暂停',waiting:'发现源暂不可用',active:'采集中'}[dexMode]);
    text('dex-watch-count', pools.length);
    text('dex-history-count', pools.filter(row => row.history_status === 'available').length);
    text('dex-route-count', pools.filter(row => row.quote_status === 'same_pool').length);
    connection(watch?.paused ? 'DEX 采集暂停' : state.errors.dex_screener ? '发现源暂不可用' : 'DEX 定时采集',
      !watch?.paused && state.errors.dex_screener ? 'offline' : 'waiting');
    text('market-title', 'Solana 新池候选');
    text('market-note', '池龄不超过 48 小时 · GeckoTerminal 已收盘 K 线 · Jupiter ' +
      (watch?.probe_usdc ?? 25) + ' USDC 同池双向报价样本，网络费另计');
    const quoteLabels = {same_pool:'双向已核实', pool_mismatch:'路由未匹配', unavailable:'暂不可用', stale:'报价超时'};
    table('market', ['代币','场所','美元价格','美元流动性','连续 5 分钟 K 线','自发现起连续','报价状态','报价往返成本','报价时间','Mint'],
      pools.map(r => [r.symbol,r.dex,price(r.price_usd),money(r.liquidity_usd),r.closed_bars ?? '—',
        r.forward_bars ?? '—',quoteLabels[r.quote_status] || '待检查',
        isNumber(r.roundtrip_cost_pct) ? number(r.roundtrip_cost_pct) + '%' : '—',at(r.quote_at),[r.mint,'mono']]),
      '等待下一次发现扫描。');
  }
  const managed = new Map(state.portfolio_auto.lots.map(lot => [lot.asset,lot]));
  table('positions', ['币种','操作','当前已投入','剩余数量','当前市值','敞口','净损益','自动止损价'], account.positions.map(p => [
    p.asset, p.qty ? closeAction(account.id, p.asset, p, state.paper_enabled) : '已平仓',
    money(p.invested), px.format(p.qty), money(p.value), pct(p.weight), money(p.pnl), usd(managed.get(p.asset)?.stop)
  ]), '当前空仓。完成一笔模拟买入后，持仓和平仓按钮会显示在这里。');
  const correlation = state.correlations;
  text('corr-note', '共同 1 小时收益样本 ' + (correlation.samples || 0) + ' · 至少 24 个');
  table('corr', ['币种', ...(correlation.assets || [])], (correlation.assets || []).map(a =>
    [a, ...correlation.assets.map(b => number(correlation.values[a + '/' + b]))]), '相关性数据尚未就绪。');
  table('fills', ['时间','币种','方向','资金变动','已实现盈亏','数量','成交均价 USD','费用 USD','滑点 USD','执行 ms','盘口事件时间','盘口来源'],
    state.fills.map(f => [at(f.at), f.asset, f.id.startsWith('auto-stop/') ? '自动止损' : f.id.startsWith('auto-signal/') ? '自动退出'
      : f.id.startsWith('auto/') ? '自动买入' : f.side === 'buy' ? '买入' : f.id.startsWith('close/') ? '平仓' : '卖出',
      f.side === 'buy' ? '−' + money(f.qty * f.price + f.fee) : '+' + money(f.qty * f.price - f.fee),
      f.side === 'sell' ? profit(f.realized) : '—', px.format(f.qty), price(f.price), money(f.fee), money(f.slip), number(f.execution_ms), preciseAt(f.quote_event_at),
      f.quote_source === 'kraken_ws_v2' ? 'Kraken WS v2' : '旧版记录'
    ]), '暂无组合成交。');
  const strategyNames = Object.fromEntries(state.catalog.map(r => [r.id, r.name]));
  table('candidates', ['策略','币种 / 周期','已投入','剩余现金','操作','收益','最大回撤','成交','最近决策','版本'],
    state.candidates.map(r => [strategyNames[r.strategy] || r.strategy, r.asset + ' / ' + r.timeframe,
      money(r.invested), money(r.cash), r.qty ? closeAction(r.id, r.asset, r, state.automation.paused && state.paper_enabled) : '—',
      pct(r.return), pct(r.max_dd), r.fills,
      r.status?.startsWith('rejected:') ? '模拟拒单' : ({filled:'已模拟成交',no_signal:'无成交信号'}[r.status] || '—'),
      r.version]), '等待注册策略算法和有效行情。');
  scheduleCurve();
}
function renderResearch() {
  const entries = state.experiments.filter((r) => r.group === group);
  if (!entries.some((r) => r.id === experiment)) experiment = entries[0]?.id || '';
  options($('experiment'), entries.map((r) => [r.id, r.id + ' · ' + stages[r.state]]));
  $('experiment').value = experiment;
  const chosen = entries.find((r) => r.id === experiment);
  const split = $('split').value;
  const result = chosen?.[split] || [];
  const naming = Object.fromEntries(state.catalog.map((r) => [r.id,r.name]));
  const validation = chosen?.validation || [];
  const heatFrames = [...new Set(validation.map((r) => r.frame))];
  options($('frame'), heatFrames.map((f) => [f,durations[f]]));
  const frameRows = validation.filter((r) => r.frame === $('frame').value);
  const assets = [...new Set(frameRows.map((r) => r.asset))];
  const strategies = [...new Set(frameRows.map((r) => r.strategy))];

  table('experiments', ['实验 ID','阶段','组','单元数','快照指纹','登记时间'],
    entries.map((r) => [[r.id,'mono'],stages[r.state],r.group,r.cells,[r.fingerprint,'mono'],at(r.created)]), '本组暂无已登记实验。');
  table('ranking', ['策略','平均名次','单元数'], (chosen?.ranking || []).map((r) => [naming[r.strategy],number(r.mean_rank),r.cells]), '等待验证结果。');
  table('heat', ['策略',...assets], strategies.map((key) => [naming[key],...assets.map((asset) => {
    const value = frameRows.find((r) => r.asset === asset && r.strategy === key)?.return;
    return [pct(value), value > 0 ? 'heat-up' : value < 0 ? 'heat-down' : ''];
  })]), '等待策略矩阵结果。');
  table('results', ['策略','币种','市场','周期','净收益','日频 Sharpe','最大回撤','手续费 USD','滑点 USD','样本数'],
    result.map((r) => [naming[r.strategy],r.asset,r.venue,durations[r.frame],pct(r.return),number(r.sharpe),
      pct(r.max_drawdown),money(r.fees),money(r.slippage),r.bars]), split === 'holdout' ? '最终测试集尚未发布。' : '验证集尚无结果。');
  table('regimes', ['策略','币种','市场','周期','状态','净收益','K 线数'],
    result.flatMap((r) => Object.entries(r.regimes).map(([key, v]) => [naming[r.strategy],r.asset,r.venue,durations[r.frame],labels[key],pct(v.return),v.bars])), '等待回放结果和市场状态标签。');
  const status = {enabled:'可执行', awaiting_algorithm:'待实现算法', data_blocked:'数据或模型未验证'};
  table('catalog', ['策略','状态','所需能力'], state.catalog.map((r) => [r.name,status[r.state],r.requires.join(' · ')]), '');
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  const selected = group;
  const version = stateVersion;
  try {
    const response = await fetch('/api/state?group=' + selected, {cache:'no-store'});
    if (!response.ok) throw Error('仪表板请求失败');
    const next = await response.json();
    if (selected !== group || version !== stateVersion) return;
    state = next;
    renderPaper();
    renderResearch();
    text('updated', '账本读取于 ' + at(state.at) + ' ET');
  } catch (error) {
    text('updated', error.message);
  } finally {
    refreshing = false;
    if (selected !== group || version !== stateVersion) refresh();
  }
}

function selectGroup(key) {
  group = key;
  $('portfolio-auto-panel').hidden = key === 'C';
  $('dex-watch-panel').hidden = key !== 'C';
  selectedAsset = assetGroups[group][0] || '';
  syncTools();
  $('auto-drawer').hidden = key === 'C';
  text('allocation','—');
  text('allocation-note','等待估值');
  requestedSeries = '';
  seriesRequest++;
  marketPoints = [];
  experiment = '';
  state = null;
  tradeAccount = '';
  tradeVersion++;
  options($('trade-account'), []);
  table('trade-rows', [], [], '读取本组逐笔盈亏…');
  text('trade-page-status', '读取中…');
  $('trade-prev').disabled = $('trade-next').disabled = true;
  renderPortfolioAuto();
  actionMessage('portfolio-message', '');
  text('capital-heading', group + ' 组组合资金');
  for (const id of ['initial','invested','cash','equity']) text(id, '—');
  text('capital-return', '');
  renderAutomation();
  renderCapitalActions();
  orderPreview();
  actionMessage('capital-status', '');
  actionMessage('automation-message', '');
  actionMessage('close-status', '');
  actionMessage('candidate-close-status', '');
  table('positions', [], [], '读取本组持仓…');
  table('candidates', [], [], '读取本组策略账户…');
  text('order-result', '');
  text('view-note', group === 'C' ? 'Solana DEX · 新池发现' : 'Kraken 现货 · USD');
  options($('asset'), assetGroups[group].map(asset => [asset, asset + ' / USD']));
  $('asset').value = selectedAsset;
  $('submit-order').disabled = true;
  for (const item of document.querySelectorAll('[data-group]')) item.setAttribute('aria-pressed', String(item.dataset.group === group));
  openQuoteStream();
  selectChart('candles');
  renderAgent();
  animate($(view + '-panel'), 'view-enter');
  refresh();
}

for (const item of document.querySelectorAll('[data-group]')) item.addEventListener('click', () => {
  if (item.dataset.group !== group) selectGroup(item.dataset.group);
});
for (const tab of ['paper','research']) {
  $('tab-' + tab).addEventListener('click', () => {
    view = tab;
    for (const panel of ['paper','research']) {
      $('tab-' + panel).setAttribute('aria-pressed', String(tab === panel));
      $(panel + '-panel').hidden = tab !== panel;
    }
    text('view-title', tab === 'paper' ? '模拟账户' : '策略与实验');
    animate($(tab + '-panel'), 'view-enter');
    scheduleCurve();
  });
}
for (const chart of ['candles','market','equity']) $('chart-' + chart).addEventListener('click', () => selectChart(chart));
$('asset').addEventListener('change', (event) => selectAsset(event.target.value));
for (const button of document.querySelectorAll('[data-side]')) {
  button.addEventListener('click', () => {
    $('side').value = button.dataset.side;
    for (const item of document.querySelectorAll('[data-side]')) item.setAttribute('aria-pressed', String(item === button));
    orderPreview();
  });
}
for (const button of document.querySelectorAll('[data-amount]')) {
  button.addEventListener('click', () => {
    $('amount').value = button.dataset.amount;
    orderPreview();
  });
}
$('amount').addEventListener('input', orderPreview);
$('pause-group').addEventListener('click', () => {
  if (state?.automation.available) setAutomation(group, !state.automation.paused);
});
$('pause-all').addEventListener('click', () => setAutomation('all', true));
$('close-cancel').addEventListener('click', () => $('close-dialog').close());
$('close-dialog').addEventListener('cancel', event => {
  if (pendingClose) event.preventDefault();
});
$('close-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (pendingClose || !closePlan) return;
  pendingClose = true;
  $('close-confirm').disabled = $('close-cancel').disabled = true;
  actionMessage('close-error', '');
  try {
    const result = await paperRequest('/api/paper-close', closePlan);
    stateVersion++;
    $('close-dialog').close();
    actionMessage(result.account === state?.account.id ? 'close-status' : 'candidate-close-status',
      result.asset + ' 已模拟平仓 · 收回 ' +
      money(result.qty * result.price - result.fee) + '（已扣费）');
  } catch (error) {
    actionMessage('close-error', error.message, true);
  } finally {
    pendingClose = false;
    $('close-confirm').disabled = $('close-cancel').disabled = false;
    refresh();
  }
});
$('curve').addEventListener('pointermove', event => {
  if (!chartLayout) return;
  const {points, x} = chartLayout;
  const pointX = event.clientX - event.currentTarget.getBoundingClientRect().left;
  let nearest = 0;
  for (let i = 1; i < points.length; i++) {
    if (Math.abs(x(points[i][0]) - pointX) < Math.abs(x(points[nearest][0]) - pointX)) nearest = i;
  }
  hover = nearest;
  scheduleCurve();
});
for (const event of ['pointerleave', 'blur']) $('curve').addEventListener(event, () => {
  hover = null;
  scheduleCurve();
});
$('curve').addEventListener('keydown', event => {
  if (!chartLayout || !['ArrowLeft','ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  hover = Math.max(0, Math.min(chartLayout.points.length - 1,
    (hover ?? chartLayout.points.length - 1) + (event.key === 'ArrowRight' ? 1 : -1)));
  scheduleCurve();
});
$('experiment').addEventListener('change', event => {
  experiment = event.target.value;
  if (state) renderResearch();
});
for (const id of ['frame','split']) $(id).addEventListener('change', () => { if (state) renderResearch(); });

$('order').addEventListener('submit', async (event) => {
  event.preventDefault();
  if ($('submit-order').disabled || pendingOrder || !state) return;
  const input = {group,account:state.account.id,asset:$('asset').value,
    side:$('side').value,amount:Number($('amount').value)};
  const canonical = JSON.stringify(input);
  const id = sessionStorage.getItem(canonical) || crypto.randomUUID();
  sessionStorage.setItem(canonical, id);
  pendingOrder = id;
  renderCapitalActions();
  $('submit-order').disabled = true;
  $('order-result').className = 'pending';
  text('order-result', '处理模拟委托…');
  try {
    const result = await paperRequest('/api/paper-order', {...input,request_id:id});
    sessionStorage.removeItem(canonical);
    stateVersion++;
    if (input.group === group) {
      $('order-result').className = '';
      const buy = result.side === 'buy';
      const total = result.qty * result.price + (buy ? result.fee : -result.fee);
      text('order-result', (buy ? '模拟买入 ' : '模拟卖出 ') + result.asset +
        (buy ? ' · 已投入 ' : ' · 已收回 ') + money(total) + (buy ? '（含费）' : '（已扣费）'));
      animate(document.querySelector('.ticket'), 'fill-confirmed');
    }
  } catch (error) {
    if (error.rejected) sessionStorage.removeItem(canonical);
    if (input.group === group) {
      $('order-result').className = 'error';
      text('order-result', error.message);
    }
  } finally {
    pendingOrder = null;
    refreshQuoteDisplay();
    refresh();
  }
});
window.addEventListener('resize', () => {
  for (const card of cardNodes.values()) drawSpark(card);
  scheduleCurve();
});
const initialGroup = new URLSearchParams(location.search).get('group');
// Page-local alerts stay separate from the order and account state.
const alerts = [];
function renderAlerts(){
  const pending = alerts.filter(a=>a.group===group && !a.hit);
  text('alert-toggle','价格提醒 · '+pending.length);
  const list = $('alert-list');
  list.replaceChildren();
  const triggered = [];
  for (const a of alerts.filter(a=>a.group===group)) {
    const item = document.createElement('li');
    const label = a.asset+' '+(a.up?'≥':'≤')+' '+usd(a.price);
    item.textContent = label+(a.hit?' · 已触发 '+a.hit:' · 监测中');
    if (a.hit) triggered.push(label+' · '+a.hit);
    const remove = document.createElement('button');
    remove.className='control-button quiet';
    remove.textContent='移除';
    remove.onclick=()=>{alerts.splice(alerts.indexOf(a),1);renderAlerts()};
    item.append(remove);
    list.append(item);
  }
  $('alert-flash').hidden=!triggered.length;
  text('alert-flash','已触发　'+triggered.join('　/　'));
}
function checkAlerts(live, cohort){
  if (cohort!==group || !alerts.length) return;
  let changed=false;
  for(const a of alerts){
    if(a.hit || a.group!==group)continue;
    const quote=live.find(q=>q.asset===a.asset);
    if(quote && isNumber(quote.mid) && (a.up ? quote.mid>=a.price : quote.mid<=a.price)){
      a.hit=usd(quote.mid)+' · '+new Date().toLocaleTimeString();
      changed=true;
    }
  }
  if(changed)renderAlerts();
}
function syncTools(){
  $('spot-tools').hidden=group==='C';
  $('chart-link').href='/chart?asset='+encodeURIComponent(selectedAsset);
  $('study-link').hidden=group!=='A';
  $('study-link').href='/lab?asset='+encodeURIComponent(selectedAsset);
  $('alert-desk').hidden=true;
  $('alert-toggle').setAttribute('aria-expanded','false');
  text('alert-asset',selectedAsset);
  $('alert-price').value='';
  renderAlerts();
}
$('alert-toggle').onclick=()=>{
  const panel=$('alert-desk');
  panel.hidden=!panel.hidden;
  $('alert-toggle').setAttribute('aria-expanded',String(!panel.hidden));
  if(!panel.hidden)$('alert-price').focus();
};
$('alert-form').onsubmit=e=>{
  e.preventDefault();
  const price=$('alert-price').valueAsNumber;
  if(!Number.isFinite(price)||price<=0||!selectedAsset)return;
  alerts.push({group,asset:selectedAsset,price,up:$('alert-side').value==='up'});
  $('alert-price').value='';
  renderAlerts();
  refreshQuoteDisplay();
};
for(const button of $('periods').children){
  button.onclick=()=>{
    for(const item of $('periods').children)item.setAttribute('aria-pressed',String(item===button));
    scheduleCurve();
  };
}

function renderAgent(){
  const a=state?.portfolio_auto;
  const info=a?.insights?.[selectedAsset];
  const enabled=a?.enabled && a.ai;
  const panel=$('assistant-panel');
  panel.hidden=group!=='A';
  panel.parentElement.classList.toggle('wide-chart',panel.hidden);
  if(panel.hidden)return;
  const paused=a?.group_paused;
  const lot=a?.lots.find(l=>l.asset===selectedAsset);
  const mode=!a?'加载中':paused?'本组暂停':!enabled?'仅观察':state.account.halt?'限制开仓':'自动模拟中';
  text('agent-mode',mode);
  $('agent-mode').dataset.mode=paused?'paused':enabled?'active':'inactive';
  text('agent-asset',selectedAsset+' / USD');
  const owned=lot?.strategy==='ridge_6h';
  const action=!isNumber(info?.forecast)?'等待数据':owned?(info.target===0?'退出信号':'持有'):
    info.target>0?'入场候选':'观望';
  text('agent-action',action);
  $('agent-action').className=action==='入场候选'?'positive':action==='退出信号'?'negative':'';
  text('agent-reason',info?.reason||'等待模型数据');
  const stats=$('agent-stats');
  stats.replaceChildren();
  for(const [key,value] of [
    ['未来 6h 预测',pct(info?.forecast)],['入场门槛',pct(info?.threshold)],
    ['近期预测误差',pct(info?.mae)],['零收益基准误差',pct(info?.baseline)],
    ['24h 涨跌',pct(info?.change24)],['小时波动率',pct(info?.volatility)],
    ['24h 成交量 · '+selectedAsset,number(info?.volume24)],['持仓止损',usd(lot?.stop)],
    ['全组自动预算',money(a?.capital_budget)],['可用预算',money(a?.capital_available)]
  ]){
    const cell=document.createElement('div');
    const dt=document.createElement('dt'),dd=document.createElement('dd');
    dt.textContent=key;dd.textContent=value;cell.append(dt,dd);stats.append(cell);
  }
  const decision=a?.allocations.find(d=>d.asset===selectedAsset);
  const labels={no_signal:'观望',bought:'模拟买入',holding:'持有',exit_requested:'请求退出',
    manual_holding:'跳过手动仓位',below_minimum:'低于最小委托',budget_used:'预算不足',unavailable_window:'数据不足'};
  text('agent-log',decision?'组合最近评估 · '+at(decision.bar_end)+' · '+(labels[decision.status]||decision.status):'当前币种暂无组合决策记录');
  text('agent-note',lot?.exit_error?'退出等待有效盘口 · '+lot.exit_error:paused?'本组已暂停，自动止损也已暂停。':
    !enabled?(a?.enabled?'当前由规则策略执行，AI 仅观察。':'AI 仅观察，未开启组合自动交易。'):
    '模拟交易 · 按小时评估，止损随盘口检查。');
  text('agent-setup',enabled?'管理 AI 模拟与预算':'设置 AI 自动模拟');
  $('agent-setup').disabled=!a?.available || portfolioPending;
}
$('model-mode').onchange=()=>{
  portfolioSettingsEdited=true;
  renderPortfolioAuto();
};
$('agent-setup').onclick=()=>{
  $('auto-drawer').open=true;
  $('model-mode').value='ridge';
  $('model-mode').onchange();
  $('portfolio-cash-budget').focus({preventScroll:true});
  $('auto-drawer').scrollIntoView({block:'center'});
};

selectGroup(Object.hasOwn(assetGroups, initialGroup) ? initialGroup : 'A');
setInterval(refresh, 5000);
setInterval(() => {
  refreshQuoteDisplay();
  refreshQuoteSnapshot();
}, 1000);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') refreshQuoteSnapshot();
});
setInterval(() => loadSeries(true), 12000);
if (new URLSearchParams(location.search).get("view") === "research") document.getElementById("tab-research").click();
