const $ = s => document.querySelector(s);
const [candles, equity] = document.querySelectorAll('canvas');
const pct = x => (100*x).toFixed(2)+'%';
const date = x => new Date(x*1000).toISOString().slice(0,16).replace('T',' ')+' UTC';
let data, current, bars;
function comparisons(){
  const mode=$('#compare').value;
  if(mode==='off')return [];
  const market=data.bars.slice(data.start);
  const series=[{name:data.asset+' 买入持有',curve:market.map(b=>b[1]/market[0][1]),tone:'#ffca76'}];
  if(mode==='all')data.results.forEach((r,i)=>{
    if(r!==current)series.push({...r,tone:'hsl('+((i*137+200)%360)+' 78% 69%)'});
  });
  return series;
}
function plot(canvas, values, cursor=-1) {
  const w=canvas.clientWidth,h=canvas.clientHeight,d=devicePixelRatio;
  canvas.width=w*d; canvas.height=h*d;
  const c=canvas.getContext('2d'); c.scale(d,d);
  const price=canvas===candles;
  const extra=price?[]:comparisons();
  const other=extra.flatMap(r=>r.curve);
  const lo=Math.min(...other,...values.map(v=>price?v[3]:v)), hi=Math.max(...other,...values.map(v=>price?v[2]:v));
  const y=v=>12+(hi-v)/(hi-lo||1)*(h-44), dx=(w-74)/values.length;
  c.font='12px monospace';
  c.fillStyle='#a6b8cc';
  const times=price?bars:data.bars.slice(data.start);
  const ticks=w<460?2:4;
  for(let j=0;j<ticks;j++){
    const f=j/(ticks-1);
    c.fillText(date(times[Math.round(f*(times.length-1))][0]).slice(5,16),f*(w-152),h-4);
  }
  for(let i=0;i<=4;i++){
    const v=lo+(hi-lo)*i/4;
    c.fillStyle='#243546'; c.fillRect(0,y(v),w-74,1);
    c.fillStyle='#a6b8cc'; c.fillText(v.toFixed(price?2:4),w-70,y(v)+4);
  }
  c.beginPath();
  values.forEach((v,i)=>{
    const x=(i+.5)*dx;
    if(!price){c.lineTo(x,y(v));return}
    if(i===cursor){c.fillStyle='#394e60';c.fillRect(x,0,1,h)}
    c.fillStyle=v[4]>=v[1]?'#54dfc2':'#ff827e';
    c.fillRect(x,y(v[2]),1,y(v[3])-y(v[2]));
    c.fillRect(x-dx*.35,y(Math.max(v[1],v[4])),Math.max(1,dx*.7),Math.max(1,Math.abs(y(v[1])-y(v[4]))));
  });
  if(!price){
    const color=values.at(-1)<1?'#ff8191':'#47d9ae';
    c.strokeStyle=color;c.lineWidth=2;c.stroke();
    c.lineTo(w-74,h-24);c.lineTo(0,h-24);c.closePath();
    const shade=c.createLinearGradient(0,0,0,h);
    shade.addColorStop(0,color+'38');shade.addColorStop(1,color+'00');
    c.fillStyle=shade;c.fill();
    const legend=$('#legend');
    legend.replaceChildren();
    for(const s of [{...current,tone:color},...extra]){
      const node=document.createElement('span');
      node.style.color=s.tone;
      node.textContent=s.name+' '+pct((cursor<0?s.curve.at(-1):s.curve[cursor])-1);
      legend.append(node);
    }
    for(const s of extra){
      c.beginPath();c.strokeStyle=s.tone;c.lineWidth=1.4;
      s.curve.forEach((v,i)=>c.lineTo((i+.5)*dx,y(v)));c.stroke();
    }
    if(cursor>=0){
      const x=(cursor+.5)*dx;
      c.fillStyle='#a8d8ff';c.fillRect(x,0,1,h-24);
      c.fillRect(x-3,y(values[cursor])-3,7,7);
    }
  }
}
function hover(i){
  const [t,o,h,l,c,v]=bars[i];
  $('#ohlc').textContent=date(t)+'　开 '+o+'　高 '+h+'　低 '+l+'　收 '+c+'　量 '+v.toFixed(2);
  plot(candles,bars,i);
}
function draw(){
  if(!data)return;
  bars=data.bars.slice(-Number($('[type=range]').value));
  hover(bars.length-1);plot(equity,current.curve);
}
candles.onpointermove=e=>hover(Math.max(0,Math.min(bars.length-1,Math.floor(e.offsetX/(candles.clientWidth-74)*bars.length))));
$('[type=range]').oninput=draw;
window.onresize=draw;
equity.onpointermove=e=>{
  const i=Math.max(0,Math.min(current.curve.length-1,Math.floor(e.offsetX/(equity.clientWidth-74)*current.curve.length)));
  $('#selected').textContent=current.name+' · '+date(data.bars[data.start+i][0])+' · '+pct(current.curve[i]-1);
  plot(equity,current.curve,i);
};
equity.onpointerleave=()=>{
  if(!data)return;
  $('#selected').textContent=current.name+' · 样本外净值';
  plot(equity,current.curve);
};
function select(r,row){
  current=r;
  $('.summary').replaceChildren();
  for(const [label,value,kind] of [
    ['当前策略',r.name,''],['样本外净收益',pct(r.net),r.net<0?'loss':'gain'],
    ['最大回撤',pct(r.dd),'loss'],['夏普比率',r.sharpe?.toFixed(2)??'—',''],
    ['模拟回撤 P95',pct(r.stress),'']]){
    const cell=document.createElement('div');
    const title=document.createElement('span'), number=document.createElement('strong');
    title.textContent=label;number.textContent=value;number.className=kind;
    cell.append(title,number);$('.summary').append(cell);
  }
  document.querySelectorAll('#slow tbody tr').forEach(el=>el.classList.toggle('active',el===row));
  $('#selected').textContent=r.name+' · 样本外净值';
  $('#detail').textContent=r.description+'。发生交易的小时数 '+r.trades+'　手续费占初始净值  '+pct(r.fees)+'　滑点占初始净值  '+pct(r.slips)+'　训练与测试小时均收益差 '+(r.gap*10000).toFixed(2)+' bp'+(r.warning?'　⚠ 样本外表现不稳':'');
  $('#folds').textContent='分段净收益　'+r.folds.map(pct).join('　');
  draw();
}
async function run(e){
  e?.preventDefault();
  const selected=[...document.querySelectorAll('#choices input:checked')];
  if(!selected.length)return;
  const params=new URLSearchParams(new FormData($('form')));
  selected.forEach(item=>params.append('strategy',item.value));
  $('section').hidden=true;data=null;
  lock(true);
  $('form button').disabled=true;$('#status').textContent='读取本机行情…';
  try{
    const response=await fetch('/api/lab?'+params);
    const result=await response.json();
    if(!response.ok)throw Error(result.error);
    data=result;
    $('section').hidden=false;
    $('#status').textContent=data.asset+' · '+data.results.length+' 个策略 · '+data.results.filter(r=>r.eligible).length+' 个入围　'+date(data.bars[data.start][0])+' — '+date(data.bars.at(-1)[0]);
    $('#title').textContent=data.asset+'/USD　·　配对基准 '+data.peer;
    $('tbody').replaceChildren();
    data.results.forEach((r,i)=>{
      const row=$('tbody').insertRow();
      for(const v of [r.name,pct(r.net),pct(r.fees+r.slips),r.trades,pct(r.dd),r.sharpe?.toFixed(2)??'—',r.sortino?.toFixed(2)??'—',pct(r.stress),r.eligible?'入围':'淘汰'])row.insertCell().textContent=v;
      row.cells[1].className=r.net<0?'loss':'gain';
      row.tabIndex=0;row.onclick=()=>select(r,row);
      row.onkeydown=e=>{if(e.key==='Enter')row.click()};
      if(!i)row.click();
    });
  }catch(err){$('#status').textContent=err.message+'。请检查 BTC 和配对币种的本地小时线。'}
  finally{lock(false);updateSelection(false)}
}
$('#compare').onchange=draw;
$('#export').onclick=()=>{
  const market=data.bars.slice(data.start);
  const rows=[['UTC',...data.results.map(r=>r.name),data.asset+' 买入持有'],
    ...market.map((b,i)=>[date(b[0]),...data.results.map(r=>r.curve[i]),b[1]/market[0][1]])];
  const a=document.createElement('a');
  a.download=data.asset+'-equity.csv';
  a.href=URL.createObjectURL(new Blob(['\ufeff'+rows.map(r=>r.join(',')).join('\r\n')],{type:'text/csv'}));
  a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
};
const requested=new URLSearchParams(location.search).get('asset');
if(['BTC','ETH','SOL'].includes(requested))$('[name=asset]').value=requested;
$('form').onsubmit=run;

function lock(value){
  for(const control of document.querySelectorAll('#choices input,form select,form input,#all,#clear'))control.disabled=value;
}
function updateSelection(dirty=true){
  const count=document.querySelectorAll('#choices input:checked').length;
  $('#selection').textContent='已选 '+count+' 个策略';
  $('form button').disabled=!count;
  if(dirty){
    $('section').hidden=true;
    $('#status').textContent=count?'选择完成后点击运行回测。':'请选择一个或多个策略。';
  }
}
async function setup(){
  try{
    const response=await fetch('/api/strategies');
    if(response.status===404 && location.port==='8875'){
      location.replace('http://127.0.0.1:8876/lab'+location.search+location.hash);return;
    }
    const catalog=await response.json();
    for(const [key,[name,desc]] of Object.entries(catalog)){
      const label=document.createElement('label'), input=document.createElement('input');
      input.type='checkbox';input.value=key;input.checked=true;
      label.title=desc;label.append(input,name);$('#choices').append(label);
    }
    updateSelection(false);
    await run();
  }catch{ $('#selection').textContent='无法加载策略，请刷新重试'; }
}
for(const id of ['all','clear'])$('#'+id).onclick=()=>{
  for(const box of document.querySelectorAll('#choices input'))box.checked=id==='all';
  updateSelection();
};
$('#choices').onchange=$('form').oninput=()=>updateSelection();
let loading=false;
async function refreshFast(){
  if($('#fast').hidden||document.hidden||loading)return;
  loading=true;
  try{
    const response=await fetch('/api/fast',{cache:'no-store'});
    const stats=(await response.json())[$('#fast-asset').value];
    const fresh=stats.age!==null&&stats.age<=3;
    $('#feed').textContent=(fresh?'盘口在线':'等待新盘口')+'　·　'+stats.events.toLocaleString()+' 次更新　·　五档失衡 '+(fresh?pct(stats.depth):'—')+'　·　微价格偏移 '+(fresh?pct(stats.micro)+' 价差':'—');
    const rows=$('#fast-rows');rows.replaceChildren();
    for(const s of stats.results){
      const row=rows.insertRow();
      for(const value of [s.name,s.signals,s.closed,s.gross.toFixed(4),s.fees.toFixed(4),s.net.toFixed(4),
        s.latency_ms?.toFixed(0)??'—',s.rejected,s.interrupted,!fresh?'行情中断':s.pending?(s.open?'待退出':'待买入'):s.open?'持仓':'空仓']){
        row.insertCell().textContent=value;
      }
      row.cells[5].className=s.net<0?'loss':s.net>0?'gain':'';
    }
  }catch{$('#feed').textContent='连接中断，正在重试';$('#fast-rows').replaceChildren()}
  finally{loading=false}
}
function switchView(fast){
  $('#slow').hidden=fast;$('#fast').hidden=!fast;
  $('#slow-mode').setAttribute('aria-pressed',String(!fast));
  $('#fast-mode').setAttribute('aria-pressed',String(fast));
  if(fast)refreshFast();else if(data)draw();
}
$('#fast-mode').onclick=()=>switchView(true);
$('#slow-mode').onclick=()=>switchView(false);
$('#fast-asset').onchange=refreshFast;
setInterval(refreshFast,1000);
if(location.hash==='#fast')switchView(true);
setup();
