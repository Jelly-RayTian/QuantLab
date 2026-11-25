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
let stream;
let quotePacket;
let streamSeen = 0;
let streamFailed = false;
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
      if (Array.isArray(value)) {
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
  $('asset').value = asset;
  for (const [key, card] of cardNodes) card.button.setAttribute('aria-pressed', String(key === asset));
  selectChart('market');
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
  ctx.strokeStyle = marks.at(-1) > marks[0] ? '#168463' : marks.at(-1) < marks[0] ? '#ba5267' : '#6f60ed';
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
  const packet = quotePacket?.group === group ? quotePacket : null;
  const pushing = packet && performance.now() - streamSeen < 1800;
  const rows = packet?.markets || [];
  const live = rows.filter((row) => pushing && row.fresh);
  if (packet && !packet.enabled) connection('本组待启用', 'waiting');
  else if (live.length) connection('盘口在线 ' + live.length + '/' + assetGroups[group].length, 'live');
  else if (streamFailed || packet?.error || packet && !pushing) connection('行情连接中断', 'offline', packet?.error || '');
  else connection(rows.some((row) => row.seen) ? '等待新盘口' : '同步 Kraken 盘口', 'waiting');
  for (const row of rows) {
    const card = cardNodes.get(row.asset);
    if (!card) continue;
    const fresh = pushing && row.fresh;
    card.button.dataset.stale = String(!fresh);
    card.meta.textContent = fresh ? '中间价' : row.seen ? '盘口过期' : '等待已校验盘口';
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
  $('submit-order').disabled = pendingOrder !== null || !live.some((row) => row.asset === $('asset').value);
  text('market-title', '盘口与延迟');
  text('market-note', 'Kraken Spot · WebSocket v2 · 事件及接收时间均为多伦多时间 · 时差含时钟偏差');
  if (!pushing) {
    table('market', [], [], '等待浏览器收到已校验的 Kraken 盘口。');
    return;
  }
  table('market', ['交易对','买一 USD','卖一 USD','中间价 USD','价差 bps','交易所事件','本机接收','接收时差 ms','状态'],
    rows.map((r) => [
      r.asset + ' / USD', r.fresh ? price(r.bid) : '—', r.fresh ? price(r.ask) : '—',
      r.fresh ? price(r.mid) : '—', r.fresh ? number(r.spread_bps) : '—',
      preciseAt(r.event_at), preciseAt(r.seen), number(r.latency_ms),
      r.fresh ? ['已校验','positive'] : r.seen ? ['过期','negative'] : ['待同步','']
    ]), '等待行情。');
}

function openQuoteStream() {
  stream?.close();
  stream = null;
  streamFailed = false;
  quotePacket = null;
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
  $('chart-market').disabled = group === 'C';
  for (const item of ['market','equity']) $('chart-' + item).setAttribute('aria-pressed', String(item === chartMode));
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
  const isMarket = chartMode === 'market';
  const points = isMarket ? marketPoints : state?.group === group ? state.curve : [];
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
  ctx.fillStyle = '#606984';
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
  ctx.strokeStyle = '#ececf7';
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
  shade.addColorStop(0, '#7666fa37');
  shade.addColorStop(1, '#7666fa04');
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
    ctx.strokeStyle = '#5b47ee';
    ctx.lineWidth = 2.2;
    ctx.lineJoin = 'round';
    ctx.stroke();
  }
  const tail = points.at(-1);
  ctx.beginPath(); ctx.arc(x(tail[0]), y(tail[1]), 4, 0, Math.PI * 2); ctx.fillStyle = '#5b47ee'; ctx.fill();
  ctx.textAlign = 'left'; ctx.fillStyle = '#606984';
  ctx.fillText(at(points[0][0]), left, height - 9);
  ctx.textAlign = 'right';
  ctx.fillText(at(tail[0]), right, height - 9);
  if (hover === null) return;
  const i = Math.min(Math.max(hover, 0), points.length - 1);
  const point = points[i], cursor = x(point[0]);
  ctx.setLineDash([3, 3]);
  ctx.beginPath(); ctx.moveTo(cursor, top); ctx.lineTo(cursor, bottom);
  ctx.strokeStyle = '#8b80c4'; ctx.lineWidth = 1; ctx.stroke();
  ctx.setLineDash([]);
  ctx.beginPath(); ctx.arc(cursor, y(point[1]), 4, 0, Math.PI * 2); ctx.fillStyle = '#5b47ee'; ctx.fill();
  tooltip.value = at(point[0]) + ' · ' + usd(point[1]);
  tooltip.hidden = false;
  tooltip.classList.toggle('chart-hover-end', cursor >= width / 2);
}

function renderPaper() {
  const account = state.account;
  text('equity', money(account.equity));
  text('cash', '可用资金 ' + money(account.cash));
  text('return', pct(account.return));
  $('return').className = account.return > 0 ? 'positive' : account.return < 0 ? 'negative' : '';
  text('sharpe', '日频 Sharpe ' + number(state.sharpe));
  text('drawdown', pct(account.max_dd));
  text('risk', account.halt ? '已暂停新增敞口' : '买入暂停阈值 15%');
  text('cost', money(account.fees + account.slippage));
  text('fee-slip', '手续费 ' + money(account.fees) + ' / 滑点 ' + money(account.slippage));
  text('order-note', group === 'C' ? '等待链上执行与成本模型' :
    state.paper_enabled ? '按 Kraken 可见深度模拟成交' : '启动时加 --group-b 启用本组');
  if (group === 'C') {
    connection(state.errors.dex_screener ? '发现源暂不可用' : 'DEX 定时扫描',
      state.errors.dex_screener ? 'offline' : 'waiting');
    text('market-title', 'Solana 新池候选');
    text('market-note', 'DEX Screener 最新资料样本 · 池龄不超过 48 小时 · 多伦多时间');
    table('market', ['代币','交易场所','美元价格','美元流动性','首次发现','最近发现','Mint'],
      state.discovery.map((r) => [r.symbol,r.dex,price(r.price_usd),money(r.liquidity_usd),at(r.first_seen),at(r.last_seen),[r.mint,'mono']]), '等待下一次发现扫描。');
  }
  table('positions', ['币种','数量','估值 USD','敞口','净损益 USD'], account.positions.map((p) => [
    p.asset, px.format(p.qty), money(p.value), pct(p.weight), money(p.pnl)
  ]), '暂无币种敞口或已实现损益。');
  const correlation = state.correlations;
  text('corr-note', '共同 1 小时收益样本 ' + (correlation.samples || 0) + ' · 至少 24 个');
  table('corr', ['币种', ...(correlation.assets || [])], (correlation.assets || []).map(a =>
    [a, ...correlation.assets.map(b => number(correlation.values[a + '/' + b]))]), '相关性数据尚未就绪。');
  table('fills', ['时间','币种','方向','数量','成交均价 USD','费用 USD','滑点 USD','执行 ms','盘口事件时间','盘口来源'],
    state.fills.map(f => [at(f.at), f.asset, f.side === 'buy' ? '买入' : '卖出', px.format(f.qty), price(f.price),
      money(f.fee), money(f.slip), number(f.execution_ms), preciseAt(f.quote_event_at),
      f.quote_source === 'kraken_ws_v2' ? 'Kraken WS v2' : '旧版记录'
    ]), '暂无组合成交。');
  table('candidates', ['策略','版本','币种','周期','收益','最大回撤','成交','最近决策'],
    state.candidates.map(r => [r.strategy,r.version,r.asset,r.timeframe,pct(r.return),pct(r.max_dd),r.fills,r.status]), '等待注册策略算法和有效行情。');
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
  try {
    const response = await fetch('/api/state?group=' + selected, {cache:'no-store'});
    if (!response.ok) throw Error('仪表板请求失败');
    const next = await response.json();
    if (selected !== group) return;
    state = next;
    renderPaper();
    renderResearch();
    text('updated', '账本读取于 ' + at(state.at) + ' ET');
  } catch (error) {
    text('updated', error.message);
  } finally {
    refreshing = false;
    if (selected !== group) refresh();
  }
}

function selectGroup(key) {
  group = key;
  selectedAsset = assetGroups[group][0] || '';
  requestedSeries = '';
  seriesRequest++;
  marketPoints = [];
  experiment = '';
  state = null;
  text('order-result', '');
  text('view-note', group === 'C' ? 'Solana DEX · 新池发现' : 'Kraken 现货 · USD');
  options($('asset'), assetGroups[group].map(asset => [asset, asset + ' / USD']));
  $('asset').value = selectedAsset;
  $('submit-order').disabled = true;
  for (const item of document.querySelectorAll('[data-group]')) item.setAttribute('aria-pressed', String(item.dataset.group === group));
  openQuoteStream();
  selectChart('market');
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
    text('view-title', tab === 'paper' ? '市场与组合' : '策略与实验');
    animate($(tab + '-panel'), 'view-enter');
    scheduleCurve();
  });
}
for (const chart of ['market','equity']) $('chart-' + chart).addEventListener('click', () => selectChart(chart));
$('asset').addEventListener('change', (event) => selectAsset(event.target.value));
for (const button of document.querySelectorAll('[data-side]')) {
  button.addEventListener('click', () => {
    $('side').value = button.dataset.side;
    for (const item of document.querySelectorAll('[data-side]')) item.setAttribute('aria-pressed', String(item === button));
  });
}
for (const button of document.querySelectorAll('[data-amount]')) {
  button.addEventListener('click', () => { $('amount').value = button.dataset.amount; });
}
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
  if ($('submit-order').disabled || pendingOrder) return;
  const input = {group,asset:$('asset').value,side:$('side').value,amount:Number($('amount').value)};
  const canonical = JSON.stringify(input);
  const id = sessionStorage.getItem(canonical) || crypto.randomUUID();
  sessionStorage.setItem(canonical, id);
  pendingOrder = id;
  $('submit-order').disabled = true;
  $('order-result').className = 'pending';
  text('order-result', '处理模拟委托…');
  try {
    const response = await fetch('/api/paper-order', {
      method:'POST',headers:{'Content-Type':'application/json','X-QuantLab':'paper'},
      body:JSON.stringify({...input,request_id:id})
    });
    const result = await response.json();
    sessionStorage.removeItem(canonical);
    if (!response.ok) throw Error(result.error === 'No fresh, eligible Kraken order book'
      ? '盘口已失效，等待新的 Kraken 快照。' : result.error);
    if (input.group === group) {
      $('order-result').className = '';
      text('order-result', '模拟成交 ' + result.asset + ' · 均价 ' + usd(result.price) + ' · 费用 ' + money(result.fee));
      animate(document.querySelector('.ticket'), 'fill-confirmed');
    }
  } catch (error) {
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
selectGroup('A');
setInterval(refresh, 5000);
setInterval(refreshQuoteDisplay, 1000);
setInterval(() => loadSeries(true), 12000);
