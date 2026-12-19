'use strict';
const el=id=>document.getElementById(id);
const canvas=el('kline'), ctx=canvas.getContext('2d');
const query=new URLSearchParams(location.search);
const embedded=window.parent!==window && query.has('embed');
if(embedded)document.body.classList.add('embedded');
const up='#36d4a3', down='#ff7185', muted='#96a7be';
const periods={'1m':'1分','5m':'5分','15m':'15分','1h':'1小时','4h':'4小时','1d':'日线'};
const averages=[[7,'#ffd580'],[25,'#91caff'],[99,'#d7a7ff']];
const color=x=>x>=0?up:down;
const percent=x=>(x>0?'+':'')+(100*x).toFixed(2)+'%';
const timestamp=t=>new Date(t*1000).toISOString().slice(0,16).replace('T',' ');
const price=v=>v.toFixed(v>=10?2:v>=1?4:v>=.001?6:10);
const volume=v=>v.toLocaleString('en-US',{maximumFractionDigits:3});
const active=id=>el(id).getAttribute('aria-pressed')==='true';
const limit=(v,a,b)=>Math.max(a,Math.min(v,b));
const text=(id,value,tone='')=>{
  const node=el(id);node.textContent=value;node.style.color=tone;
};
let frame=Object.hasOwn(periods,query.get('frame'))?query.get('frame'):'1h';
let dataset=null, count=innerWidth<700?46:112, back=0, cursor=null, drag=null;
let request=0, queued=false, model=null, busy=false;
for(const asset of ['BTC','ETH','SOL','XRP','DOGE','AVAX','LINK','SUI','PEPE']){
  el('asset').add(new Option(asset+'/USD',asset));
}
if([...el('asset').options].some(o=>o.value===query.get('asset'))) el('asset').value=query.get('asset');
if(query.get('venue')==='kraken-perpetual')el('venue').value=query.get('venue');
function status(value,warn=false){
  text('status',value);el('status').dataset.warning=String(warn);
}
function choose(){
  const perp=el('venue').value==='kraken-perpetual';
  if(perp) frame='5m';
  el('frames').replaceChildren();
  for(const [key,label] of Object.entries(periods)){
    if(perp&&key!=='5m')continue;
    const button=document.createElement('button');
    button.textContent=label;button.setAttribute('aria-pressed',String(key===frame));
    button.onclick=()=>{frame=key;choose()};
    el('frames').append(button);
  }
  const asset=el('asset').value;
  el('lab-link').hidden=perp||!['BTC','ETH','SOL'].includes(asset);
  el('lab-link').href='/lab?asset='+asset;
  const params=new URLSearchParams({asset,frame,venue:el('venue').value});
  if(embedded)params.set('embed','1');
  history.replaceState(null,'','/chart?'+params);
  document.title=asset+' / USD · '+periods[frame]+' · QuantLab';
  dataset=null;back=0;cursor=drag=null;
  status('正在读取本地行情…');draw();load();
}
async function load(){
  const token=++request;
  busy=true;
  try{
    const response=await fetch('/api/chart'+location.search,{cache:'no-store'});
    const next=await response.json();
    if(token!==request)return;
    if(!response.ok)throw Error(next.error);
    if(back && dataset?.bars.length){
      const end=dataset.bars[dataset.bars.length-back-1][0];
      const i=next.bars.findIndex(b=>b[0]===end);
      if(i>=0)back=next.bars.length-1-i;
    }
    dataset=next;
    const last=next.bars.at(-1);
    if(!last)status('暂无已收盘行情，请检查本组数据源或选择其他交易对。',true);
    else {
      const stale=next.now-last[0]>=2*next.step;
      status((stale?'行情滞后 · ':'')+'最近收盘 '+timestamp(last[0]+next.step)+' UTC · 每 15 秒检查',stale);
    }
  }catch(error){
    if(token===request)status('刷新失败 · '+(dataset?'保留上次数据':'暂无行情')+' · '+error.message,true);
  }finally{
    if(token===request){busy=false;draw()}
  }
}
function queue(){
  if(!queued){queued=true;requestAnimationFrame(()=>{queued=false;draw()})}
}
function line(x,y,u,v,tone,width=1){
  ctx.beginPath();ctx.strokeStyle=tone;ctx.lineWidth=width;
  ctx.moveTo(x,y);ctx.lineTo(u,v);ctx.stroke();
}
function label(value,x,y,tone=muted,align='left'){
  ctx.textAlign=align;ctx.fillStyle=tone;ctx.fillText(value,x,y);
}
function moving(i,n){
  const a=dataset.bars;
  if(i<n-1||a[i][0]-a[i-n+1][0]!==dataset.step*(n-1))return null;
  let sum=0;
  for(let j=i-n+1;j<=i;j++)sum+=a[j][4];
  return sum/n;
}
function draw(){
  const w=canvas.clientWidth,h=canvas.clientHeight,d=devicePixelRatio;
  if(!w||!h)return;
  if(canvas.width!==Math.round(w*d)||canvas.height!==Math.round(h*d)){
    canvas.width=Math.round(w*d);canvas.height=Math.round(h*d);
  }
  ctx.setTransform(d,0,0,d,0,0);ctx.clearRect(0,0,w,h);
  ctx.font=(w<600?'10':'12')+'px Consolas,monospace';
  const all=dataset?.bars||[];
  el('save').disabled=!all.length;
  if(!all.length){
    model=null;
    for(const id of ['last','move','high','low','change'])text(id,'—');
    text('count','');text('readout','');
    label('等待 K 线数据',w/2,h/2,muted,'center');return;
  }
  const n=Math.min(count,all.length);
  back=limit(back,0,all.length-n);
  const start=all.length-back-n, rows=all.slice(start,start+n);
  const right=w-Math.max(76,ctx.measureText(price(rows.at(-1)[4])).width+18);
  const dx=(right-12)/n,x=i=>8+(i+.5)*dx;
  const base=h-30,bottom=active('volume')?Math.floor(base*.77):base;
  const high=Math.max(...rows.map(b=>b[2])),low=Math.min(...rows.map(b=>b[3]));
  const lines=averages.filter(([k])=>active('ma'+k)).map(([k,tone])=>({
    k,tone,points:rows.map((_,i)=>moving(start+i,k))
  }));
  const ma=lines.flatMap(l=>l.points).filter(v=>v!==null);
  const max=Math.max(high,...ma),min=Math.min(low,...ma);
  const pad=Math.max((max-min)*.09,max*.00001),span=max-min+pad*2;
  const y=v=>10+(max+pad-v)/span*(bottom-20);
  const peak=Math.max(...rows.map(b=>b[5]),1e-12);
  model={rows,start,dx,right};
  const last=all.at(-1),change=rows.at(-1)[4]/rows[0][1]-1;
  text('last',price(last[4]),color(last[4]-last[1]));
  text('move',percent(last[4]/last[1]-1),color(last[4]-last[1]));
  text('high',price(high));text('low',price(low));text('change',percent(change),color(change));
  const ticks=Math.max(3,Math.floor(bottom/62));
  for(let i=0;i<=ticks;i++){
    const v=min-pad+span*i/ticks;
    line(0,y(v),right,y(v),'#232c39');label(price(v),right+7,y(v)+4);
  }
  const stride=Math.max(1,Math.ceil(112/dx));
  for(let i=Math.floor(stride/2);i<n&&x(i)<right-32;i+=stride){
    const t=timestamp(rows[i][0]);
    line(x(i),0,x(i),base,'#1c2632');
    label(frame==='1d'?t.slice(0,10):t.slice(5),x(i),h-10,muted,'center');
  }
  if(active('volume'))line(0,bottom,right,bottom,'#303a47');
  let gaps=0;
  rows.forEach(([t,o,hi,lo,c,v],i)=>{
    const tone=color(c-o),bw=Math.max(1,dx*.7);
    if(i&&t-rows[i-1][0]!==dataset.step){
      gaps++;line(x(i)-dx/2,0,x(i)-dx/2,base,'#e9a755');
    }
    line(x(i),y(hi),x(i),y(lo),tone);
    ctx.fillStyle=tone;ctx.fillRect(x(i)-bw/2,y(Math.max(o,c)),bw,Math.max(1,Math.abs(y(o)-y(c))));
    if(active('volume')){
      ctx.fillStyle=tone+'88';ctx.fillRect(x(i)-bw/2,base,bw,-v/peak*(base-bottom-22));
    }
  });
  for(const {points,tone} of lines){
    for(let i=1;i<n;i++)if(points[i]!==null&&points[i-1]!==null)
      line(x(i-1),y(points[i-1]),x(i),y(points[i]),tone,1.35);
  }
  const end=rows.at(-1),tone=color(end[4]-end[1]);
  ctx.setLineDash([4,4]);line(0,y(end[4]),right,y(end[4]),tone+'99');ctx.setLineDash([]);
  ctx.fillStyle=tone;ctx.fillRect(right,y(end[4])-10,w-right,20);
  label(price(end[4]),right+6,y(end[4])+4,'#0e1520');
  const i=cursor?limit(Math.floor((cursor.x-8)/dx),0,n-1):n-1;
  const [t,o,hi,lo,c,v]=rows[i];
  if(cursor){
    ctx.setLineDash([4,3]);line(x(i),0,x(i),base,'#a6b6c8');
    if(cursor.y>10&&cursor.y<bottom-10){
      line(0,cursor.y,right,cursor.y,'#a6b6c8');
      ctx.fillStyle='#cad6ec';ctx.fillRect(right,cursor.y-10,w-right,20);
      label(price(max+pad-(cursor.y-10)*span/(bottom-20)),right+6,cursor.y+4,'#131b25');
    }
    ctx.setLineDash([]);
  }
  const info=el('readout');info.replaceChildren();
  function item(value,col){
    const node=document.createElement('span');node.textContent=value;node.style.color=col;info.append(node);
  }
  item(timestamp(t)+' UTC',muted);
  for(const [key,value] of [['开',o],['高',hi],['低',lo],['收',c]])item(key+' '+price(value),color(c-o));
  item(percent(c/o-1),color(c-o));
  for(const l of lines)item('MA'+l.k+' '+(l.points[i]===null?'—':price(l.points[i])),l.tone);
  if(active('volume'))label('VOL  '+volume(v),9,bottom+15);
  text('count',(gaps?gaps+' 处缺口（橙线） · ':'')+(back?'历史 · ':'最新 · ')+n+' / '+all.length+' 根',gaps?'#ffc477':'');
}
function zoom(factor,anchor=.5){
  if(!model)return;
  const n=model.rows.length;
  count=limit(Math.round(n*factor),Math.min(12,dataset.bars.length),Math.min(600,dataset.bars.length));
  back+=Math.round((n-count)*(1-anchor));cursor=null;draw();
}
function reset(){back=0;count=innerWidth<700?46:112;cursor=null;draw()}
canvas.onwheel=e=>{
  if(!model)return;
  e.preventDefault();
  zoom(e.deltaY<0?.8:1.25,limit((e.offsetX-8)/(model.right-12),0,1));
};
canvas.onpointerdown=e=>{
  if(!model)return;
  canvas.setPointerCapture(e.pointerId);drag={x:e.offsetX,back};cursor={x:e.offsetX,y:e.offsetY};queue();
};
canvas.onpointermove=e=>{
  if(!model)return;
  if(drag)back=drag.back+Math.round((e.offsetX-drag.x)/model.dx);
  cursor={x:e.offsetX,y:e.offsetY};queue();
};
canvas.onlostpointercapture=()=>{drag=null};
canvas.onpointerleave=()=>{if(!drag){cursor=null;queue()}};
canvas.ondblclick=reset;
canvas.onkeydown=e=>{
  if(!model||!['ArrowLeft','ArrowRight'].includes(e.key))return;
  e.preventDefault();
  const delta=e.key==='ArrowLeft'?-1:1;
  const {dx,rows}=model;
  let i=cursor?Math.floor((cursor.x-8)/dx)+delta:rows.length-1;
  if(i<0||i>=rows.length)back-=delta;
  cursor={x:8+(limit(i,0,rows.length-1)+.5)*dx,y:0};draw();
};
for(const id of ['ma7','ma25','ma99','volume']){
  el(id).onclick=()=>{el(id).setAttribute('aria-pressed',String(!active(id)));draw()};
}
el('plus').onclick=()=>zoom(.8,1);
el('minus').onclick=()=>zoom(1.25,1);
el('reset').onclick=reset;
el('full').onclick=async()=>{
  try{if(document.fullscreenElement)await document.exitFullscreen();else await el('workspace').requestFullscreen()}
  catch{status('浏览器未允许全屏',true)}
};
document.onfullscreenchange=()=>text('full',document.fullscreenElement?'退出全屏':'全屏');
el('save').onclick=()=>{
  if(!model)return;
  const csv=['open_time_utc,open,high,low,close,volume',...model.rows.map(([t,...v])=>[new Date(t*1000).toISOString(),...v].join(','))].join('\r\n');
  const link=document.createElement('a');
  link.download=[dataset.venue,dataset.asset,frame,model.rows[0][0]].join('-')+'.csv';
  link.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),1000);
};
el('asset').onchange=el('venue').onchange=choose;
new ResizeObserver(queue).observe(canvas);
setInterval(()=>{if(!document.hidden&&!busy)load()},15000);
document.onvisibilitychange=()=>{if(!document.hidden&&!busy)load()};
choose();
