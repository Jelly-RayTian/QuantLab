'use strict';

const $ = id => document.getElementById(id);
const money = value => Number.isFinite(value) ? usd.format(value) : '—';
const price = value => Number.isFinite(value) ? significant.format(value) : '—';
const rate = (value, digits=2) => Number.isFinite(value) ? (100 * value).toFixed(digits) + '%' : '—';
const when = value => value ? clock.format(new Date(value * 1000)) : '—';
const usd = new Intl.NumberFormat('en-US', {style:'currency',currency:'USD'});
const significant = new Intl.NumberFormat('en-US', {maximumSignificantDigits:8});
const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:'America/Toronto', month:'2-digit',day:'2-digit',
  hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
const labels = {momentum:'动量',trend_following:'趋势跟随',mean_reversion:'均值回归',
  volume_breakout:'放量突破',volatility_breakout:'波动突破'};
const reasons = {manual:'手动',stop:'标记价止损',signal:'策略退出',exposure:'敞口限制',reset:'重置平仓'};
let state, loading = false, dirty = false, pending = false;
let capitalCycle, resetRequest;
const positionRows = new Map();

function text(id, value) {
  $(id).textContent = value;
}

function table(id, headings, rows, empty) {
  if (!rows.length) {
    const message = document.createElement('p');
    message.className = 'empty-table';
    message.textContent = empty;
    $(id).replaceChildren(message);
    return;
  }
  const result = document.createElement('table');
  const head = result.createTHead().insertRow();
  for (const label of headings) {
    const item = document.createElement('th');
    item.scope = 'col';
    item.textContent = label;
    head.append(item);
  }
  const body = result.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      if (value instanceof Element) cell.append(value);
      else cell.textContent = value;
    }
  }
  $(id).replaceChildren(result);
}

function preview() {
  const budget = $('f-budget').valueAsNumber;
  const risk = $('f-risk').valueAsNumber;
  const equity = state?.account.equity;
  const loss = Number.isFinite(equity) && budget > 0 && risk > 0 ? Math.min(budget,equity)*risk/100 : null;
  text('f-risk-preview', '自动开仓止损预算 ' + money(loss));
}

function closeButton(lot) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'control-button quiet';
  button.textContent = '模拟平仓';
  button.setAttribute('aria-label', lot.asset + ' 模拟平仓');
  button.addEventListener('click', () => mutate('/api/futures-close', {lot:lot.id,request_id:crypto.randomUUID()},
    'f-open-status', lot.asset + ' 已模拟平仓'));
  return button;
}

function renderPositions(lots) {
  const open = lots.filter(lot=>lot.closed === null);
  const list = $('f-open-lots');
  for (const [id, row] of positionRows) {
    if (!open.some(lot=>lot.id === id)) {
      row.remove();
      positionRows.delete(id);
    }
  }
  for (const lot of open) {
    if (!positionRows.has(lot.id)) {
      const row = document.createElement('li');
      row.append(document.createElement('div'), closeButton(lot));
      positionRows.set(lot.id,row);
      list.append(row);
    }
    const row = positionRows.get(lot.id);
    row.firstElementChild.textContent = lot.asset + ' ' + (lot.direction > 0 ? '做多' : '做空') + ' · ' +
      money(lot.notional) + ' · 浮动盈亏 ' + money(lot.net);
    row.lastElementChild.disabled = pending;
  }
  list.hidden = !open.length;
  text('f-open-title',open.length ? '当前持仓 · ' + open.length + ' 笔' : '当前持仓 · 空仓');
}

function render() {
  if (!state) return;
  const account = state.account;
  const markets = state.markets;
  const available = markets.filter(row => row.mark !== null);
  const badge = $('futures-feed');
  badge.dataset.status = available.length ? 'live' : 'offline';
  badge.lastElementChild.textContent = available.length ? '标记价在线 ' + available.length + '/' + markets.length : '等待标记价';
  text('f-initial',money(account.initial));
  text('f-gross',money(account.gross));
  text('f-reserved',account.gross === 0 ? '当前没有未平仓合约' : '已占用名义预算 ' + money(account.reserved));
  text('f-free',money(account.free));
  text('f-lock','剩余仓位预算 ' + money(Math.max(0,account.budget-account.reserved)));
  text('f-equity',money(account.equity));
  text('f-drawdown','最大回撤 ' + rate(account.max_dd));
  $('f-initialize').disabled = pending || !account.cycle;
  $('f-reset').disabled = pending || !account.cycle;
  $('f-history').hidden = !state.archive_count;
  renderPositions(state.lots);
  text('f-costs','吃单费 ' + rate(state.fee) + ' · 累计手续费 ' + money(account.fees) +
    ' · 已结算资金费 ' + money(account.funding));
  $('futures-auto-status').dataset.mode = account.enabled && !account.halted && state.eligible.length ? 'active' : 'paused';
  text('futures-auto-status',account.halted ? '回撤限制生效' : !account.enabled ? '自动开仓已暂停' :
    state.eligible.length ? '自动开仓运行中' : '等待策略验证');
  const live = Number.isFinite(state.worker_at) && state.at - state.worker_at < 60;
  text('f-cycle', !live ? '等待自动交易服务响应' : state.errors.feed || state.errors.signals ?
    '自动交易服务暂时受阻 · ' + (state.errors.feed || state.errors.signals) :
    account.enabled && !account.halted ? '后台在线 · 下次收盘评估 ' + when(state.next_close) + ' ET' : '后台在线 · 持仓风控运行中');
  const coverage = state.coverage ?? {};
  const allowed = markets.filter(row => coverage[row.asset]?.length);
  const activity = state.activity;
  const lastTrade = activity?.last_auto;
  const side = lastTrade?.direction === 1 ? '做多' : '做空';
  text('f-last-auto',!lastTrade ? '暂无自动成交' :
    lastTrade.asset + ' ' + side + ' · ' + (labels[lastTrade.strategy] || lastTrade.strategy) + ' · ' + money(lastTrade.notional) +
    (lastTrade.closed ? ' · ' + when(lastTrade.closed) + ' 已平仓 · 净盈亏 ' + money(lastTrade.net) :
      ' · ' + when(lastTrade.opened) + ' 已开仓'));
  $('f-last-auto').dataset.pnl = lastTrade?.net < 0 ? 'loss' : lastTrade?.net > 0 ? 'gain' : '';
  text('f-cycle-history',activity && allowed.length ? '近 ' + activity.hours + ' 小时评估记录 · ' +
    allowed.map(({asset}) => asset + ' ' + activity.evaluated[asset] + '/' + activity.cycles + ' 轮').join(' · ') : '');
  const shortPending = state.short_validation && !allowed.some(row => coverage[row.asset].includes(-1));
  text('f-coverage', allowed.length ? '自动开仓覆盖 · ' + allowed.map(row =>
    row.asset + ' ' + coverage[row.asset].map(side => side > 0 ? '做多' : '做空').join('/')).join(' · ') +
    (shortPending ? ' · 做空暂无通过项' : '') : '等待合约策略通过验证');
  const decisionLabels = {no_signal:'暂无入场信号',manual_holding:'手动持仓',holding:'策略持仓中',closed:'已退出',
    bought:'已模拟开多',opened_long:'已模拟开多',opened_short:'已模拟开空',blocked:'受风控限制',conflicting:'多空信号冲突，本周期观望'};
  const decisions = markets.filter(({asset}) => coverage[asset]?.length || state.decisions.some(row => row.asset === asset)).map(({asset}) => {
    const row = state.decisions.find(item => item.asset === asset);
    const item = document.createElement('li');
    const error = state.errors[asset] || state.errors[asset + '-candles'];
    let note = row ? when(row.bar_end) + ' · ' + (row.detail || decisionLabels[row.status] || row.status) : '等待首次收盘评估';
    if (error) note = error;
    else if (!coverage[asset]?.length && !row) note = '暂无通过验证的候选';
    item.textContent = asset + ' · ' + note;
    return item;
  });
  $('f-decision').replaceChildren(...decisions);
  if (!dirty) {
    $('f-budget').value = account.budget;
    $('f-risk').value = account.risk;
  }
  preview();
  $('f-save').disabled = pending;
  text('f-save',account.enabled ? '保存预算和风险' : '启动自动开仓');
  $('f-pause').hidden = !account.enabled;
  $('f-pause').disabled = pending;
  const assetSelect = $('f-asset');
  if (assetSelect.options.length !== markets.length) {
    const selection = assetSelect.value;
    assetSelect.replaceChildren(...markets.map(({asset})=>new Option(asset,asset)));
    if (markets.some(({asset})=>asset === selection)) assetSelect.value = selection;
  }
  $('f-order-button').disabled = pending || account.halted || !available.some(row => row.asset === $('f-asset').value);

  const query = $('contract-query').value.trim().toUpperCase();
  const order = $('contract-sort').value;
  const matches = markets.filter(m => m.asset.includes(query));
  if (order !== 'default') matches.sort((a,b) =>
    Number(a.funding == null)-Number(b.funding == null) || (order === 'high' ? b.funding-a.funding : a.funding-b.funding));
  $('perp-chart').href='/chart?venue=kraken-perpetual&asset='+encodeURIComponent(assetSelect.value);
  const cards = matches.map(row => {
    const card = document.createElement('a');
    card.href='/chart?venue=kraken-perpetual&asset='+encodeURIComponent(row.asset);
    card.title='查看 '+row.asset+' 合约 K 线';
    card.className = 'quote futures-quote';
    const name = document.createElement('div');
    name.className = 'quote-symbol';
    name.textContent = row.asset + ' / USD · 永续';
    const mark = document.createElement('strong');
    mark.textContent = row.mark === null ? '—' : '$' + price(row.mark);
    const meta = document.createElement('p');
    meta.className = 'quote-meta';
    meta.textContent = row.mark === null ? '等待有效标记价' :
      '标记价 · 指数 ' + price(row.index) + ' · 每小时资金费率 ' + rate(row.funding,4);
    card.append(name,mark,meta);
    return card;
  });
  $('f-markets').replaceChildren(...cards);
  if (!cards.length) text('f-markets','没有匹配的合约');
  const filter = $('lot-filter').value;
  const lots = state.lots.filter(lot => ({
    all:true, open:!lot.closed, closed:!!lot.closed, manual:!lot.strategy, auto:!!lot.strategy
  })[filter]);

  table('f-lots',['合约','方向','来源','状态','入场价','名义金额','净盈亏','资金费','手续费','滑点成本','止损价','开仓时间','平仓时间'],lots.map(lot=>[
    lot.asset, lot.direction > 0 ? '多' : '空', lot.strategy ? '自动 · ' + (labels[lot.strategy] || lot.strategy) : '手动',
    lot.closed ? '已平 · ' + (reasons[lot.reason] || '平仓') : '持仓中',
    price(lot.entry), money(lot.notional), money(lot.net), money(lot.funding),
    money(lot.fee_in + (lot.fee_out ?? 0)), money(lot.slip_in + (lot.slip_out ?? 0)),
    price(lot.stop), when(lot.opened),
    when(lot.closed),
  ]),'没有符合条件的合约成交。');
  const studies = state.studies ?? [state.validation, state.short_validation].filter(Boolean);
  text('f-study-note',studies.length ? '计入手续费、滑点和历史资金费。逐周验证的收益取四周平均。最终测试封存。' : '等待独立的历史验证。');
  const cells = studies.flatMap(study => study.results.map(r => {
    const short = (r.direction ?? study.plan.direction) === -1;
    return [r.asset,short ? '做空' : '做多',labels[r.strategy] || r.strategy,r.exits,rate(r.net_return),
      r.weeks ? r.positive_weeks + '/' + r.weeks.length : '—',rate(r.drawdown),typeof r.passed === 'boolean' ? r.passed ? '通过' : '未通过' : '—'];
  }));
  table('f-study',['合约','方向','策略','平仓','净收益','盈利周','最大回撤','筛选结果'],cells,
    '暂无合约验证结果。');
}

async function refresh() {
  if (loading) return;
  loading = true;
  try {
    const res = await fetch('/api/futures-state',{cache:'no-store'});
    if (!res.ok) throw new Error('合约账本暂不可用');
    state = await res.json();
    render();
  } catch (error) {
    $('f-order-button').disabled = true;
    $('futures-feed').dataset.status = 'offline';
    $('futures-feed').lastElementChild.textContent = error.message;
    text('f-cycle','暂时无法读取后台状态');
  } finally {
    loading = false;
  }
}

async function mutate(path, payload, message, success) {
  if (pending) return;
  pending = true;
  render();
  text(message,'正在处理模拟操作…');
  try {
    const result = await paperPost(path,payload);
    if (path === '/api/futures-settings') {
      state.account = {...state.account,...result};
      dirty = false;
    }
    text(message,success);
  } catch (error) {
    text(message,error.message);
  } finally {
    pending = false;
    render();
    refresh();
  }
}

async function paperPost(path, payload) {
  const response = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-QuantLab':'paper'},
    body:JSON.stringify(payload)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '模拟操作未完成');
  return result;
}

for (const id of ['f-budget','f-risk']) $(id).addEventListener('input',()=>{dirty = true; preview();});
for (const id of ['lot-filter','contract-query','contract-sort']) {
  $(id).addEventListener('input',()=>{ if(state) render(); });
}
$('f-asset').addEventListener('change',render);
$('futures-settings').addEventListener('submit',event=>{
  event.preventDefault();
  mutate('/api/futures-settings',{enabled:true,budget:$('f-budget').value,risk:$('f-risk').value,cycle:state.account.cycle},'f-message','合约自动开仓设置已保存');
});
$('f-pause').addEventListener('click',()=>{
  mutate('/api/futures-settings',{enabled:false,budget:state.account.budget,risk:state.account.risk,cycle:state.account.cycle},'f-message','自动开仓已暂停');
});
$('f-order').addEventListener('submit',event=>{
  event.preventDefault();
  mutate('/api/futures-order',{asset:$('f-asset').value,direction:Number($('f-direction').value),
    amount:$('f-amount').value,request_id:crypto.randomUUID(),cycle:state.account.cycle},'f-order-message','模拟开仓成交');
});
function openCapitalDialog(reset) {
  capitalCycle = state.account.cycle;
  resetRequest = crypto.randomUUID();
  $('f-capital-amount').value = state.account.initial;
  $('f-capital-error').hidden = true;
  $('f-capital-field').hidden = reset;
  text('f-capital-heading',reset ? '重置 D 组模拟' : '设置 D 组起始资金');
  text('f-capital-note', (reset ? '以 ' + money(state.account.initial) + ' 重新开始。' : '用新金额开启一轮模拟。') +
    '系统会按最新盘口平掉所有未平仓合约，归档旧账本，并暂停新一轮自动开仓。');
  text('f-capital-submit',reset ? '确认重置' : '创建新账本');
  $('f-capital-dialog').showModal();
  if (!reset) $('f-capital-amount').focus();
}
$('f-initialize').addEventListener('click',()=>openCapitalDialog(false));
$('f-reset').addEventListener('click',()=>openCapitalDialog(true));
$('f-capital-cancel').addEventListener('click',()=>$('f-capital-dialog').close());
$('f-capital-dialog').addEventListener('cancel',event=>{ if (pending) event.preventDefault(); });
$('f-capital-amount').addEventListener('input',()=>{resetRequest=crypto.randomUUID();});
$('f-capital-form').addEventListener('submit',async event=>{
  event.preventDefault();
  if (pending) return;
  pending = true;
  $('f-capital-error').hidden = true;
  for (const id of ['f-capital-submit','f-capital-cancel','f-capital-amount']) $(id).disabled = true;
  try {
    const result = await paperPost('/api/futures-initialize',{
      initial:$('f-capital-amount').value,cycle:capitalCycle,request_id:resetRequest,close_open:true,
    });
    dirty = false;
    $('f-capital-dialog').close();
    text('f-open-status','');
    text('f-message','已创建 ' + money(result.initial) + ' 模拟账本，可启动自动开仓。');
  } catch (error) {
    $('f-capital-error').hidden = false;
    text('f-capital-error',error.message);
  } finally {
    pending = false;
    for (const id of ['f-capital-submit','f-capital-cancel','f-capital-amount']) $(id).disabled = false;
    refresh();
  }
});

async function loadHistory() {
  const select = $('f-history-select');
  const cycle = select.value;
  text('f-history-status','读取成交记录…');
  try {
    const resp = await fetch('/api/futures-history?cycle=' + encodeURIComponent(cycle),{cache:'no-store'});
    if (!resp.ok) throw new Error('历史账本暂不可用');
    const {account,lots} = await resp.json();
    if (select.value !== cycle) return;
    text('f-history-status','起始 ' + money(account.initial) + ' · 归档净值 ' + money(account.wallet) +
      ' · 净盈亏 ' + money(account.wallet-account.initial));
    table('f-history-lots',['合约','方向','来源','名义金额','净盈亏','平仓原因','平仓时间'],lots.map(lot=>[
      lot.asset,lot.direction>0?'多':'空',lot.strategy?(labels[lot.strategy] || lot.strategy):'手动',
      money(lot.notional),money(lot.net),reasons[lot.reason] || '—',when(lot.closed),
    ]),'这轮账本没有成交。');
  } catch (error) {
    text('f-history-status',error.message);
  }
}

$('f-history-select').addEventListener('change',loadHistory);
$('f-history').addEventListener('click',async ()=>{
  const select = $('f-history-select');
  select.disabled = true;
  select.replaceChildren();
  $('f-history-lots').replaceChildren();
  text('f-history-status','读取已归档账本…');
  $('f-history-dialog').showModal();
  try {
    const resp = await fetch('/api/futures-history',{cache:'no-store'});
    if (!resp.ok) throw new Error('历史账本暂不可用');
    const archives = await resp.json();
    select.replaceChildren(...archives.map(row=>new Option(when(row.archived_at) + ' · ' + money(row.initial),row.cycle)));
    select.disabled = !archives.length;
    if (archives.length) await loadHistory();
    else text('f-history-status','暂无历史账本');
  } catch (error) {
    text('f-history-status',error.message);
  }
});
refresh();
setInterval(refresh,3000);
