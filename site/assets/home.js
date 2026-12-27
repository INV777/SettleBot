(() => {
'use strict';
const $=s=>document.querySelector(s), all=s=>[...document.querySelectorAll(s)];
const root=document.documentElement;
const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
const pointer=window.pondPointer={u:.5,v:.5,tx:0,ty:0,inside:false};
addEventListener('pointermove',e=>{
  pointer.u=e.clientX/innerWidth; pointer.v=1-e.clientY/innerHeight;
  pointer.tx=pointer.u*2-1; pointer.ty=pointer.v*2-1; pointer.inside=true;
});
function leave(){pointer.tx=pointer.ty=0;pointer.inside=false}
root.addEventListener('pointerleave',leave);
addEventListener('blur',leave);
function size(){
  const w=root.clientWidth;
  root.style.setProperty('--u',w/(w<=820?390:1440)+'px');
}
size();
addEventListener('resize',size);
const revealHero=()=>root.classList.remove('anim');
setTimeout(revealHero,3000);
if(!reduce && Element.prototype.animate){
  const times=[[0,900,-14],[250,1100,'105%'],[370,1100,'105%'],[620,900,12],[740,900,14],[880,1100,40]];
  all('[data-in]').forEach((el,i)=>{
    const [delay,duration,y]=times[i];
    el.animate([{opacity:0,transform:'translateY('+(typeof y==='number'?y+'px':y)+')'+(i===5?' scale(.96)':'')},{opacity:1,transform:'none'}],
      {delay,duration,easing:'cubic-bezier(.2,.75,.2,1)',fill:'backwards'});
  });
  requestAnimationFrame(revealHero);
}else revealHero();

// Navigation and keyboard dismissal
const menu=$('#menu'),toggle=$('#hamburger'),drops=all('.dropdown>button');
function setDrop(b,on){
  b.setAttribute('aria-expanded',on);
  b.nextElementSibling.hidden=!on;
}
function closeNav(){
  drops.forEach(b=>setDrop(b,false));
  toggle.setAttribute('aria-expanded','false');menu.classList.remove('open');
}
toggle.onclick=()=>{
  if(menu.classList.contains('open'))closeNav();
  else{menu.classList.add('open');toggle.setAttribute('aria-expanded','true')}
};
drops.forEach(b=>b.onclick=()=>{
  const open=b.nextElementSibling.hidden;
  drops.forEach(btn=>setDrop(btn,btn===b&&open));
});
document.addEventListener('click',e=>{
  if(!e.target.closest('#hamburger,.dropdown>button'))closeNav();
});
document.addEventListener('focusin',e=>{if(!e.target.closest('#nav'))closeNav()});
document.addEventListener('keydown',e=>{
  if(e.key!=='Escape')return;
  const open=drops.find(b=>!b.nextElementSibling.hidden);
  if(open){setDrop(open,false);open.focus()}
  else if(menu.classList.contains('open')){closeNav();toggle.focus()}
});

// Start streaming only on request. The site serves byte ranges for native seeking.
const tour=$('#tour'),film=$('#tour video'),detail=$('#detail');
all('.tour').forEach(button=>button.onclick=()=>{
  tour.showModal();
  if(!film.src)film.src='/tour.mp4';
  film.currentTime=Number(button.dataset.time||0);
  film.play().catch(()=>{});
});
tour.onclose=()=>film.pause();
for(const d of [tour,detail])d.onclick=e=>{
  const box=d.getBoundingClientRect();
  if(e.target===d&&(e.clientX<box.left||e.clientX>box.right||e.clientY<box.top||e.clientY>box.bottom))d.close();
};

// Illustrative records, separate from the repository's evaluation scores.
const verdicts=['Verified','Duplicate','Do not pay','Cannot verify'];
const colors=['#7cf0bd','#ffca86','#ff96db','#a7bfff'];
const rows=[
  ['Swiggy Limited','UPI/SWIGGY','₹1,240',0,'A recorded Crustdata response names “Swiggy Limited”. The bank description matches that name, so SettleBot posts the line to account 6110, Staff meals.','The original passage stays with the entry for review.'],
  ['VRL Logistlcs','INV-341','₹48,500',2,'The invoice says “VRL Logistlcs”. The vendor on file is “VRL Logistics”. A lowercase L replaces the second i in Logistics.','SettleBot blocks payment and flags the spelling change for review.'],
  ['Deccan Freight','INV-0101','₹32,900',1,'This vendor already sent INV-101. Removing the extra zero from INV-0101 reveals the match.','The second invoice stays on hold until a reviewer decides whether to release it.'],
  ['Paytm transfer','UPI/PAYTM','₹2,650',3,'The bank line names the payment platform, but the available records do not identify the merchant.','A reviewer needs a receipt or a clearer reference before posting this line.']
];
function showRecord(i){
  const [name,ref,amount,v,why,next]=rows[i];
  $('#detailTitle').textContent=name;
  $('#info').innerHTML='<span class="chip" style="color:'+colors[v]+'">'+verdicts[v]+'</span><p><b>'+ref+' &nbsp; · &nbsp; '+amount+'</b></p><p>'+why+'</p><p>'+next+'</p>';
  detail.showModal();
}
document.addEventListener('click',e=>{
  const trigger=e.target.closest('[data-record]');
  if(trigger)showRecord(+trigger.dataset.record);
});
function records(){
  const q=$('#search').value.trim().toLowerCase(),v=$('#filter').value;
  $('#entries').innerHTML=rows.map(([name,ref,amount,idx],i)=>
    (v&&v!==verdicts[idx])||!(name+' '+ref).toLowerCase().includes(q)?'':
    '<button class="record" data-record="'+i+'"><b>'+name+'</b><span>'+ref+'</span><span>'+amount+'</span><span class="chip" style="--c:'+colors[idx]+'">'+verdicts[idx]+'</span><svg><use href="#arrow"/></svg></button>'
  ).join('')||'<p>No matching checks. Try another payee or verdict.</p>';
}
$('#search').oninput=$('#filter').onchange=records;
records();

// Repeatable activity data. The two curves, KPI totals and breakdown use the same period.
function series(n,seed,base,amp,trend){
  let s=seed;
  return Array.from({length:n},(_,i)=>{
    s=(s*9301+49297)%233280;
    return Math.round(base+trend*i/(n-1)+Math.sin(i*.9+seed)*amp*.5+(s/233280-.5)*amp);
  });
}
const sum=a=>a.reduce((a,b)=>a+b,0);
function chart(lines,palette,id,w,h){
  const big=w===600,lo=big?0:Math.min(...lines.flat()),hi=Math.max(...lines.flat())+(big?10:0);
  let svg='<svg viewBox="0 0 '+w+' '+h+'" preserveAspectRatio="none" aria-hidden="true">';
  if(big)for(let i=0;i<5;i++)svg+='<path d="M0 '+(12+i*41.5)+'H600" stroke="#beaaff19" stroke-width="1"/>';
  lines.forEach((line,j)=>{
    const color=palette[j],key=id+j;
    const pts=line.map((v,i)=>[i*w/(line.length-1),h-(big?12:2)-(v-lo)/(hi-lo||1)*(big?160:24)]);
    let path='M'+pts[0];
    for(let i=1;i<pts.length;i++){
      const [x,y]=pts[i],[a,b]=pts[i-1],mid=(x+a)/2;
      path+=' C'+mid+' '+b+' '+mid+' '+y+' '+x+' '+y;
    }
    svg+='<defs><linearGradient id="'+key+'" x2="0" y2="1"><stop stop-color="'+color+'" stop-opacity="'+(big?(j?.22:.42):.35)+'"/><stop offset="1" stop-color="'+color+'" stop-opacity="0"/></linearGradient></defs>';
    svg+='<path class="shade" d="'+path+'V'+h+'H0Z" fill="url(#'+key+')"/><path class="draw" pathLength="1" d="'+path+'" vector-effect="non-scaling-stroke" stroke="'+color+'" stroke-width="'+(big&&!j?2:1.6)+'" style="transition-delay:'+j*.2+'s"/>';
    if(big&&!j){
      const [x,y]=pts[Math.round((line.length-1)*.75)];
      svg+='<g class="shade"><path d="M'+x+' 12V178" stroke="#dcd2ff50" stroke-dasharray="4 5"/><circle cx="'+x+'" cy="'+y+'" r="4.5" fill="#1a1150" stroke="#b9adff" stroke-width="2"/></g>';
    }
  });
  return svg+'</svg>';
}
function plot(days){
  const bank=series(90,2,90,26,60).slice(-days),inv=series(90,9,70,22,30).slice(-days);
  const total=bank.map((v,i)=>v+inv[i]),held=total.map((v,i)=>Math.round(v*(.12+.04*Math.sin(i))));
  const data=[bank,inv,total.map((v,i)=>v-held[i]),held],count=sum(total),exceptions=sum(held);
  const counts=[count-exceptions,Math.round(exceptions*.48),Math.round(exceptions*.32),0];
  counts[3]=count-sum(counts);
  const names=['Bank lines','Invoices','Verified','Needs review'];
  $('.tiles').innerHTML=data.map((a,i)=>'<div class="pane">'+names[i]+'<div class="row">'+sum(a).toLocaleString('en-IN')+'<span class="chip">'+(sum(a)/count*100).toFixed(1)+'%</span></div>'+chart([a.slice(-14)],[['#a397ff','#ff96db','#7cf0bd','#ffca86'][i]],'spark'+i,200,30)+'</div>').join('');
  $('#chart').innerHTML=chart([bank,inv],['#a397ff','#ff96db'],'line',600,190);
  $('#bars').innerHTML=counts.map((n,i)=>'<div><div class="row">'+verdicts[i]+'<span>'+n.toLocaleString('en-IN')+'</span></div><div class="track"><i style="--c:'+colors[i]+';--size:'+100*n/count+'%"></i></div></div>').join('');
}
all('#range button').forEach(b=>b.onclick=()=>{
  all('#range button').forEach(t=>t.setAttribute('aria-pressed',t===b));
  plot(parseInt(b.textContent,10));
});
plot(30);
const code=JSON.stringify({descriptor:'UPI/SWIGGY',payee:'Swiggy Limited',source:'Crustdata',account:'6110',category:'Staff meals',verdict:'VERIFIED',posted:true},null,2);
const typed=$('#typed');
if(reduce||!('IntersectionObserver' in window)){
  all('.reveal').forEach(n=>n.classList.add('in'));typed.textContent=code;
}else{
  const observer=new IntersectionObserver(entries=>entries.forEach(entry=>{
    if(entry.isIntersecting){entry.target.classList.add('in');observer.unobserve(entry.target)}
  }),{threshold:.15});
  all('.reveal').forEach(n=>observer.observe(n));
  let cursor=0,timer;
  function type(){
    typed.textContent=code.slice(0,cursor);
    const delay=cursor===code.length?3200:code[cursor-1]==='\n'?120:22;
    cursor=(cursor+1)%(code.length+1);
    timer=setTimeout(type,delay);
  }
  new IntersectionObserver(([entry])=>{clearTimeout(timer);if(entry.intersectionRatio>=.3)type()},{threshold:.3}).observe($('.code'));
}

// Blend the pond into the dark workspace and then the moonlit water.
const day=$('#day'),night=$('#night'),violet=$('#violet'),canvas=$('#pondfx');
function smooth(a,b,x){
  const t=Math.min(1,Math.max(0,(x-a)/(b-a)));
  return t*t*(3-2*t);
}
let active=false,frame=0;
const water=reduce?null:canvas.getContext('2d');
function reflections(now){
  if(!water||!active)return;
  const w=day.offsetWidth,h=day.offsetHeight;
  if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h}
  water.clearRect(0,0,w,h);
  const t=now*.001;
  // Glints scatter along the reflection of the bloom. The photograph never moves under them.
  const x=.5*w+.37*Math.max(w,h*16/9);
  for(let i=1;i<76;i++){
    const f=(i*.6180339887)%1;
    const a=x+Math.sin(i*83.4+t*.25)*(.03+.18*f)*w;
    const y=h*(.55+f*.41)+Math.cos(i+t)*1.4;
    const width=w*(.001+.021*f)*(.5+.5*Math.sin(i+t*1.7));
    water.fillStyle='rgba(255,207,212,'+(.21+.19*Math.sin(t*2.2+i))+')';
    water.beginPath();water.ellipse(a,y,width,.55+f*.5,0,0,2*Math.PI);water.fill();
  }
  if(pointer.inside&&pointer.v<.59){
    for(let i=0;i<3;i++){
      const age=(t*.48+i/3)%1;
      water.strokeStyle='rgba(209,209,255,'+Math.sin(age*Math.PI)*.26+')';
      water.beginPath();water.ellipse(pointer.u*w,(1-pointer.v)*h,90*age,16*age,0,0,2*Math.PI);water.stroke();
    }
  }
  frame=requestAnimationFrame(reflections);
}
function scrollScene(){
  const h=innerHeight,y=scrollY,end=$('#end').offsetTop;
  const fade=smooth(.15*h,1.05*h,y),dark=smooth(end-1.1*h,end-.1*h,y);
  day.style.opacity=1-fade;
  day.style.transform='scale('+(1+.08*fade)+') translateY('+(-y*.06)+'px)';
  violet.style.opacity=fade*(1-dark);
  night.style.opacity=dark;
  $('#nav').classList.toggle('scrolled',y>.5*h);
  const play=!reduce&&!document.hidden&&fade<.999;
  if(play!==active){
    active=play;
    if(play&&water){
      canvas.classList.add('playing');
      frame=requestAnimationFrame(reflections);
    }else cancelAnimationFrame(frame);
  }
}
scrollScene();
addEventListener('scroll',scrollScene,{passive:true});
addEventListener('resize',scrollScene);
addEventListener('load',scrollScene);
document.addEventListener('visibilitychange',scrollScene);
})();
