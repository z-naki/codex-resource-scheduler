'use strict';
const $=id=>document.getElementById(id), esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])), set=(id,html)=>{if($(id).innerHTML!==html)$(id).innerHTML=html};
const paths={
 up:'M12 20V6m-6 6 6-6 6 6M5 3h14',down:'M12 4v14m-6-6 6 6 6-6M5 21h14',
 grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',lock:'M12 2 3 6v6c0 5 5 8 9 10 4-2 9-5 9-10V6zM8 12l3 3 5-6',
 chat:'M20 15a4 4 0 0 1-4 4H9l-6 3 1-6a4 4 0 0 1-1-3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4v6q0 1-1 2M8 9h8M8 13h5',
 plus:'M12 4v16M4 12h16',menu:'M3 6h18M3 12h18M3 18h18',x:'M6 6l12 12M18 6 6 18',
 settings:'M3 6h4m4 0h10M3 18h10m4 0h4M3 12h11m4 0h3M7 4h4v4H7zM14 10h4v4h-4zM13 16h4v4h-4z',
 cpu:'M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3M19 9h3m-3 6h3',
 gpu:'M2 5h19v13H2zM5 18v2h11v-2M16 9h2m-2 4h2M6 11.5a3.5 3.5 0 1 0 7 0 3.5 3.5 0 1 0-7 0',
 ram:'M2 6h20v11H2zM6 10v3m4-3v3m4-3v3m4-3v3M5 17v2m4-2v2m6-2v2m4-2v2',
 vram:'M12 3 2 8l10 5 10-5zM2 12l10 5 10-5M2 16l10 5 10-5',pc:'M3 4h18v13H3zM12 17v3M8 21h8',
 doc:'M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14',
 folder:'M2 6a2 2 0 0 1 2-2h6l3 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2zM2 10h20',
 arrow:'M5 12h14m-6-6 6 6-6 6',copy:'M8 8h13v13H8zM16 5V3H3v13h2',log:'M4 4v5h5M4 9a9 9 0 1 1-.5 5M12 7v6l3 2',
 queue:'M8 5h13M8 12h13M8 19h13M3 5h.2M3 12h.2M3 19h.2',wave:'M2 12h5l3-9 4 18 3-9h5',terminal:'M3 4h18v16H3zM7 9l3 3-3 3m6 0h4',send:'M2 10 22 2l-8 20-3-9zM11 13 22 2',
 refresh:'M20 4v6h-6M4 20v-6h6M20 10A8 8 0 0 0 5 8m-1 6a8 8 0 0 0 15 2'
};
const ic=k=>'<svg class="i" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round"><path d="'+paths[k]+'"/></svg>';
const btn=(act,label,icon='',cls='',id='',title='')=>'<button type="button" data-act="'+act+'" data-id="'+esc(id)+'" class="'+cls+'"'+(title?' title="'+esc(title)+'" aria-label="'+esc(title)+'"':'')+'>'+(icon?ic(icon):'')+label+'</button>';
const names={home:'资源总览',jobs:'任务队列',messages:'项目通信',access:'接入管理',events:'协调记录'},colors=['#6455ed','#0eaa91','#3688ef','#ee9944'],labels=['CPU','GPU','内存','显存'];
const pad=n=>String(n).padStart(2,'0'),fmt=(t,mode='time')=>{if(!t)return '尚未申报';let d=new Date(t*1000),date=[d.getFullYear(),pad(d.getMonth()+1),pad(d.getDate())].join('-'),h=pad(d.getHours());return mode==='hour'?date+' '+h+'h':(mode==='date'?date+' ':'')+h+':'+pad(d.getMinutes())+(mode==='date'?'':':'+pad(d.getSeconds()))};
const val=(v,n=1)=>v==null?'—':(Number(v).toFixed(n)),pct=(a,b)=>b&&a!=null?a/b*100:null,clamp=x=>Math.max(0,Math.min(100,x||0)),now=()=>Date.now()/1000;
const tag=(label,cls='')=>'<span class="tag '+cls+'"><span class="dot"></span>'+esc(label)+'</span>',emp=(icon,title,text,action='')=>'<div class="empty"><span class="feature">'+ic(icon)+'</span><h3>'+esc(title)+'</h3>'+esc(text)+action+'</div>';
const title=p=>p?.display_name||p?.name||'已移除项目',active=j=>['running','waiting'].includes(j.status);
let data,page='home',pid='',view='process',span=60,device=0,sortBy='ram',hidden=new Set(),timer,stopped=false,loading=false,online=false,fresh=false,modalAction=null,copyText='',chartX=null;
// Quote paths and project names as literal PowerShell arguments.
const psLiteral=value=>"'"+value.replace(/['\u2018-\u201b]/g,"$&$&")+"'";
const hubFile=name=>(data?.install_dir||'.').replace(/[\\/]$/,'')+'\\'+name;
function clientCommand(){
 const path=hubFile('client.py');
 const arg=path.startsWith('~\\')?'(Join-Path $HOME '+psLiteral(path.slice(2))+')':psLiteral(path);
 return 'python '+arg
}
const joinCommand=()=>clientCommand()+' join --wait 120';
const getP=id=>data.projects.find(p=>p.id===id),approved=()=>data.projects.filter(p=>p.status==='approved').sort((a,b)=>(b.last_request||0)-(a.last_request||0)||b.created-a.created);
function api(path,body){
 return fetch('/api/admin/'+path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Hub-Admin':'1'},body:body===undefined?undefined:JSON.stringify(body),cache:'no-store',signal:AbortSignal.timeout(path==='dispatch'?40000:6500)}).then(async r=>{const x=await r.json();if(!r.ok)throw Object.assign(new Error(x.error),{status:r.status});return x})
}
function note(msg){let el=$('dialog').open?$('modalMsg'):$('snack');el.textContent=msg;el.classList.add('on');clearTimeout(timer);timer=setTimeout(()=>{el.textContent='';el.classList.remove('on')},3500)}
function login(text){dismissMenu();$('gateText').textContent=text;$('shell').hidden=true;$('gate').hidden=false;if($('dialog').open)$('dialog').close()}
const uiRevision=document.querySelector('meta[name="hub-ui"]')?.content;
function refreshAssets(){
 if(!uiRevision||!data.ui_revision||uiRevision===data.ui_revision||$('dialog').open||!queueMenu.hidden)return false;
 try{sessionStorage.setItem('hub-view',JSON.stringify({page,view,pid,span,device,y:scrollY}))}catch{}
 location.reload();return true
}
async function refresh(){
 if(stopped||loading)return;
 loading=true;
 try{data=await api('state');if(refreshAssets())return;online=true;fresh=!data.stale;$('gate').hidden=true;$('shell').hidden=false;render()}
 catch(e){online=false;if(e.status===401){stopped=true;login('请双击资源协调台目录下的「打开控制台.cmd」进入管理页面。')}else if(!data)login('暂时无法连接本机服务。请运行打开控制台.cmd。');else $('alerts').innerHTML='<div class="alert">暂时离线，以下为最后一次采样。正在重连…</div>';console.warn(e)}
 finally{loading=false}
}
function avatar(p){return '<span class="avatar" style="--color:'+colors[parseInt(p.id.slice(-1),16)%4]+'">'+esc(Array.from(title(p))[0]?.toUpperCase())+'</span>'}
function nav(){
 const pending=data.projects.filter(p=>p.status==='pending').length, waiting=data.jobs.filter(j=>j.status==='waiting').length, list=approved();
 set('nav',Object.keys(names).map((k,i)=>{let n=k==='access'?pending:k==='jobs'?waiting:0;return btn('page',names[k]+(n?'<span class="bubble">'+n+'</span>':''),['grid','queue','chat','lock','log'][i],'nav '+(page===k?'active':''),k)}).join(''));
 set('count',list.length+'');
 const items=list.map(p=>btn('project',avatar(p)+'<span style="flex:1;min-width:0"><span class="names">'+esc(title(p))+'</span><small>'+fmt(p.last_request,'hour')+'</small></span>'+(data.jobs.some(j=>j.project_id===p.id&&j.status==='running')?'<span class="dot green"></span>':''),'','nav project '+(pid===p.id?'active':''),p.id,title(p)+' · 最近申报 '+fmt(p.last_request,'hour'))).join('');
 set('projects',items||'<div class="emptySide">'+ic('folder')+'<div>尚无接入项目</div>'+btn('invite','获取接入命令','','link')+'</div>');
 set('server','<div class="machine">'+ic('pc')+'<div><b>本机服务'+(data.version?' · v'+esc(data.version):' · 待更新')+'</b><small>'+esc(location.host)+'</small></div><span class="dot '+(online?'green':'bad')+'"></span></div>');
}
function values(h){return [h.cpu,h.gpu[device],h.ram,h.vram[device]]}
function line(points){return points.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ')}
function spark(i){
 let a=data.history.slice(-36).map(h=>values(h)[i]).filter(v=>v!=null),max=Math.max(...a,5),min=Math.min(...a,max-5),color=colors[i];
 if(!a.length)return '';
 let ps=a.map((v,j)=>[2+j*98/Math.max(1,a.length-1),33-(v-min)/(max-min)*25]);
 let d=line(ps);
 return '<svg class="spark" viewBox="0 0 102 42" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="a'+i+'" x2="0" y2="1"><stop stop-color="'+color+'" stop-opacity=".21"/><stop offset="1" stop-color="'+color+'" stop-opacity=".01"/></linearGradient></defs><path d="'+d+' L'+ps.at(-1)[0]+' 42 L2 42Z" fill="url(#a'+i+')"/><path d="'+d+'" stroke="'+color+'" stroke-width="1.85" vector-effect="non-scaling-stroke" stroke-linejoin="round" stroke-linecap="round" fill="none"/></svg>'
}
function overview(){
 const m=data.metrics,c=m.cpu,r=m.memory,g=m.gpus[device]||{},b=data.budget,gb=b.gpus[device]||{};
 const recent=fresh&&g.percent==null&&gb.busy!=null;
 const viaSmi=m.warnings.some(w=>w.endsWith('负载来自 nvidia-smi')&&w.slice(4).split(' 负载')[0].split(', ').includes(String(g.id)));
 const usage=[c.percent,recent?gb.busy:g.percent,r.percent,pct(g.used,g.total)];
 let detail=[c.logical+' 线程 · '+(c.mhz?val(c.mhz/1000,2)+' GHz':'频率未知'),g.name?(val(g.temp,0)+' °C · '+val(g.power,0)+' W'):'未检测到设备',val(r.used)+' / '+val(r.total)+' GiB',g.name?val(g.used)+' / '+val(g.total)+' GiB':'暂无读数'];
 if(recent)detail[1]='近 8 秒有效读数平均值';
 else if(viaSmi)detail[1]='独立采样 · nvidia-smi';
 else if(g.name&&g.percent==null)detail[1]='暂时没有有效读数';
 let stats=usage.map((v,i)=>'<section class="card metric" style="--color:'+colors[i]+'"><div class="itemhead"><span class="tile">'+ic(['cpu','gpu','ram','vram'][i])+'</span>'+['CPU 使用率','GPU 使用率','物理内存','专用显存'][i]+'</div><div class="row"><strong class="big">'+val(v,0)+'<span>%</span></strong>'+spark(i)+'</div><div class="subtitle">'+detail[i]+'</div></section>').join('');
 let legend=labels.map((l,i)=>btn('legend','<span class="dot" style="color:'+colors[i]+'"></span>'+l,'',hidden.has(i)?'off':'',i)).join('');
 let chart='<section class="card pad"><div class="itemhead"><h2>资源使用趋势</h2><div class="seg">'+[60,300,900].map(s=>btn('span',s/60+' 分钟','',s===span?'selected':'',s)).join('')+'</div></div><div class="legend">'+legend+'</div><div id="plot" class="plot"></div></section>';
 let caps=[['CPU',b.cpu,c.logical,'线程',0],['GPU 份额',gb.high?0:gb.gpu,100,'%',1],['物理内存',b.ram,r.total,'GiB',2],['专用显存',gb.vram,g.total,'GiB',3],['提交额度',b.commit,r.limit,'GiB',4]];
 let pool='<section class="card pad pool"><div class="itemhead"><h2>当前可分配</h2>'+btn('capacity','计算方式','','link sm')+'</div>'+caps.map(([key,x,total,u,i])=>'<div class="cap" style="--color:'+(colors[i]||'#919bb6')+'"><div class="row"><span>'+key+'</span><span><b>'+(x==null?'—':i<2?x:val(x,2))+'</b> <span class="muted">'+u+'</span></span></div><div class="track"><i style="width:'+clamp(pct(x,total))+'%"></i></div></div>').join('')+'</section>';
 const hardware='<div class="foot"><span>'+esc(c.name)+'</span><span>'+esc(g.name)+'</span>'+m.disks.map(d=>'<span>'+esc(d.name)+' 可用 '+val(d.free,0)+' GiB</span>').join('')+'</div>';
 return '<div class="stats">'+stats+'</div><div class="middle">'+chart+pool+'</div>'+jobPanel() +hardware
}
function plot(){
 let el=$('plot');if(!el||!data)return;
 let w=el.clientWidth,h=el.clientHeight;if(w<100)return;
 const l=40,r=w-12,t=9,b=h-27,end=data.history.at(-1)?.t||data.now, hist=data.history.filter(a=>a.t>=end-span),start=Math.max(end-span,Math.min(end-8,hist[0]?.t||end)),x=a=>l+(a-start)/(end-start)*(r-l),y=a=>b-(b-t)*clamp(a)/100;
 let s='<svg viewBox="0 0 '+w+' '+h+'" xmlns="http://www.w3.org/2000/svg">';
 for(let v=0;v<=100;v+=25)s+='<path d="M'+l+' '+y(v)+' H'+r+'" stroke="#e7eaf2" stroke-dasharray="'+(v?'4 4':'0')+'"/><text x="0" y="'+(y(v)+4)+'" font-size="11" fill="#8a93a8">'+v+'%</text>';
 let nn=w>520?5:3;for(let i=0;i<=nn;i++)s+='<text x="'+(l+i/nn*(r-l))+'" y="'+(b+22)+'" text-anchor="'+(i===0?'start':i===nn?'end':'middle')+'" font-size="11" fill="#8a93a8">'+fmt(start+(end-start)*i/nn)+'</text>';
 colors.forEach((color,i)=>{
  if(hidden.has(i))return;
  let d='',prev=0,pt;
  hist.forEach(a=>{let v=values(a)[i];if(v==null){prev=0;return}pt=[x(a.t),y(v)];d+=(a.t-prev>5?'M':'L')+pt[0].toFixed(1)+' '+pt[1].toFixed(1)+' ';prev=a.t});
  if(d)s+='<path d="'+d+'" fill="none" stroke="'+color+'" stroke-width="2.15" stroke-linejoin="round" stroke-linecap="round"/><circle cx="'+pt[0]+'" cy="'+pt[1]+'" r="3.5" stroke="white" stroke-width="1.4" fill="'+color+'"/>'
 });
 let tip='';
 if(chartX!=null&&hist.length){
  let tm=start+(end-start)*(chartX-l)/(r-l),a=hist.reduce((p,a)=>Math.abs(a.t-tm)<Math.abs(p.t-tm)?a:p);
  s+='<path d="M'+x(a.t)+' '+t+' V'+b+'" stroke="#9aa2bf" stroke-dasharray="3 3"/>';
  tip='<div class="hover" style="left:'+Math.max(0,Math.min(w-158,x(a.t)+(x(a.t)>w*.56?-160:12)))+'px">'+fmt(a.t)+values(a).map((v,i)=>hidden.has(i)?'':'<div><i class="dot" style="color:'+colors[i]+'"></i>'+labels[i]+'　'+val(v)+'%</div>').join('')+'</div>'
 }
 el.innerHTML=s+'</svg>'+tip;
 el.onpointermove=e=>{chartX=e.clientX-el.getBoundingClientRect().left;plot()};el.onpointerleave=()=>{chartX=null;plot()}
}


const stateName={running:'运行中',waiting:'排队中',released:'已释放',expired:'已过期',cancelled:'已取消',revoked:'已撤销',failed:'失败',approved:'已授权',rejected:'已拒绝',pending:'申请中'};
const jobState=j=>tag(j.lost?'失去心跳':stateName[j.status],j.lost||j.status==='waiting'?'wait':j.status==='running'?'':j.status==='failed'?'red':'gray');
function amounts(j){return 'CPU '+j.cpu+' 线程 · 内存 '+j.ram+' GiB'+(j.gpu?' · GPU '+j.gpu+'% · 显存 '+j.vram+' GiB':'')+(j.commit!==j.ram?' · 提交 '+j.commit+' GiB':'')}
const table=(head,rows)=>'<div class="scroll"><table><thead><tr>'+head.map(v=>'<th class="'+(v.startsWith('!')?'num':'')+'">'+v.replace(/^!/,'')+'</th>').join('')+'</tr></thead><tbody>'+rows+'</tbody></table></div>';
function processes(){
 let rows=data.metrics.processes.slice().sort((a,b)=>(b[sortBy]??-1)-(a[sortBy]??-1)).slice(0,10);
 if(!rows.length)return emp('pc','暂无进程读数','等待本机进程采样');
 let heads=['进程名称','PID',...['cpu','ram','vram','private'].map((v,i)=>'!'+btn('sort',['CPU','内存','显存','专用提交'][i]+(v===sortBy?' ↓':''),'','',v))];
 return table(heads,rows.map(p=>'<tr><td><span class="softicon">'+ic('terminal')+'</span>'+esc(p.name)+(p.script?' <small style="display:inline">'+esc(p.script)+'</small>':'')+'</td><td class="muted">'+p.pid+'</td>'+['cpu','ram','vram','private'].map((k,i)=>'<td class="num">'+(p[k]==null?'—':val(p[k],i===0?1:2)+(i===0?'%':' GiB'))+'</td>').join('')+'</tr>').join(''))
}
const queueMenu=document.createElement('div');
queueMenu.id='queueMenu';queueMenu.hidden=true;queueMenu.setAttribute('role','menu');
queueMenu.setAttribute('aria-label','排队任务操作');document.body.append(queueMenu);
function moreButton(j){
 return '<button type="button" class="queueMore" data-act="more" data-id="'+esc(j.id)+'" aria-label="'+esc(j.label)+' 的更多操作" title="更多操作" aria-haspopup="menu" aria-expanded="false" aria-controls="queueMenu"><svg aria-hidden="true" viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><circle cx="5" cy="12" r="1.9"/><circle cx="12" cy="12" r="1.9"/><circle cx="19" cy="12" r="1.9"/></svg></button>'
}
function menuAnchor(){return document.querySelector('.queueMore[data-id="'+queueMenu.dataset.job+'"]')}
function dismissMenu(restore=false){
 if(queueMenu.hidden)return;
 let anchor=menuAnchor();queueMenu.hidden=true;queueMenu.replaceChildren();
 if(anchor){anchor.setAttribute('aria-expanded','false');if(restore)anchor.focus({preventScroll:true})}
}
function alignMenu(){
 if(queueMenu.hidden)return;
 const anchor=menuAnchor(),j=data.jobs.find(j=>j.id===queueMenu.dataset.job);
 if(!anchor||j?.status!=='waiting'||String(!!j.priority)!==queueMenu.dataset.priority)return dismissMenu();
 anchor.setAttribute('aria-expanded','true');
 const a=anchor.getBoundingClientRect(),w=queueMenu.offsetWidth,h=queueMenu.offsetHeight;
 if(a.bottom<0||a.top>innerHeight||a.right<0||a.left>innerWidth)return dismissMenu();
 queueMenu.style.left=Math.max(8,Math.min(innerWidth-w-8,a.right-w))+'px';
 queueMenu.style.top=Math.max(8,a.bottom+6+h<innerHeight-8?a.bottom+6:a.top-6-h)+'px'
}
function showMenu(id){
 const j=data.jobs.find(j=>j.id===id&&j.status==='waiting');
 if(!j)return;
 const same=!queueMenu.hidden&&queueMenu.dataset.job===id;
 dismissMenu();if(same)return;
 queueMenu.dataset.job=id;queueMenu.dataset.priority=String(!!j.priority);
 queueMenu.innerHTML=btn(j.priority?'unprioritize':'prioritize',j.priority?'取消最高优先级':'设为最高优先级',j.priority?'down':'up','',id)+btn('cancel','取消排队','x','bad',id);
 for(const item of queueMenu.children)item.setAttribute('role','menuitem');
 queueMenu.hidden=false;alignMenu();queueMenu.firstElementChild?.focus({preventScroll:true})
}
document.addEventListener('pointerdown',e=>{if(!e.target.closest('#queueMenu,.queueMore'))dismissMenu()});
document.addEventListener('keydown',e=>{
 if(queueMenu.hidden)return;
 if(e.key==='Escape'||e.key==='Tab'){dismissMenu(true);if(e.key==='Escape')e.preventDefault();return}
 if(['ArrowUp','ArrowDown','Home','End'].includes(e.key)){
  e.preventDefault();let first=queueMenu.firstElementChild,last=queueMenu.lastElementChild;
  (e.key==='Home'||e.key!=='End'&&document.activeElement===last?first:last).focus()
 }
});
window.addEventListener('resize',alignMenu);
document.addEventListener('scroll',alignMenu,true);
function jobPanel(){
 let jobs=data.jobs.filter(j=>!pid||j.project_id===pid);
 let options=[['running','运行中'],['waiting','排队中'],['done','已结束']];
 if(page==='home')options.unshift(['process','占用进程']);
 const list=k=>jobs.filter(j=>k==='done'?!active(j):j.status===k);
 let tabs=options.map(([k,n])=>btn('tab',n+(k==='process'?'':'<i>'+list(k).length+'</i>'),'',view===k?'selected':'',k)).join('');
 let rows=list(view);
 if(view==='waiting')rows.sort((a,b)=>Number(!!b.priority)-Number(!!a.priority)||a.position-b.position||a.queued-b.queued);
 if(view==='done')rows.reverse();
 let body=view==='process'?processes():rows.length?table(['任务 / 项目','资源需求','预计时长','状态',''],rows.map(j=>{
  let p=getP(j.project_id);
  let action=j.status==='waiting'?moreButton(j):j.status==='running'&&j.lost?btn('free','释放额度','','link bad sm',j.id):'';
  let timing=j.started?fmt(j.started,'date')+' 开始':fmt(j.queued,'date')+' 申报';
  return '<tr'+(j.priority?' class="priority"':'')+'><td>'+(j.status==='waiting'?'<span class="rank">'+j.position+'</span>':'')+esc(j.label)+'<small>'+esc(p?title(p):j.project)+'</small></td><td>'+amounts(j)+'<small>'+esc(j.reason||timing)+'</small></td><td class="nowrap">'+j.minutes+' 分钟'+(j.started&&j.status==='running'?'<small>已运行 '+Math.max(0,Math.floor((data.now-j.started)/60))+' 分钟</small>':'')+'</td><td>'+(j.priority?tag('最高优先级','purple'):jobState(j))+'</td><td class="jobAction">'+action+'</td></tr>'}).join('')):emp('queue',view==='waiting'?'没有任务在排队':view==='running'?'当前没有运行中的任务':'还没有已结束的任务','接入的会话使用 run 后，任务会出现在这里。');
 return '<section class="card"><div class="tabbar"><div class="tabs">'+tabs+'</div><small class="muted hideSmall">'+(view==='process'?'按占用排序 · 前 10 项':'自动协调')+'</small></div>'+body+'</section>'
}
function project(){
 let p=getP(pid);
 return '<section class="card pad"><div class="itemhead"><div class="flex">'+avatar(p)+'<div><h2>'+esc(title(p))+'</h2><small>'+esc(p.agent||'Codex')+' · 最近申报 '+fmt(p.last_request,'hour')+'</small></div></div>'+tag('已授权')+'</div>'+(p.plan?'<p class="tip" style="margin-top:12px">最近计划　'+fmt(p.plan.ts,'date')+'　'+esc([p.plan.label,p.plan.gpu?'GPU '+p.plan.gpu+'%':'',p.plan.cpu?'CPU '+p.plan.cpu+' 线程':'',p.plan.ram?'内存 '+p.plan.ram+' GiB':'',p.plan.vram?'显存 '+p.plan.vram+' GiB':'',p.plan.commit?'提交量 '+p.plan.commit+' GiB':'',p.plan.minutes+' 分钟'].filter(Boolean).join(' · '))+'</p>':'')+(p.note?'<p class="muted break" style="margin-top:10px">'+esc(p.note)+'</p>':'')+'<div class="tools" style="margin-top:18px">'+btn('write','发送消息','chat','',p.id)+btn('rotate','更换密钥','','',p.id)+btn('revoke','撤销授权','','bad',p.id)+btn('delete','移除项目','','bad link',p.id)+'</div></section>'+jobPanel()+messages()
}
function access(){
 let groups=[['待确认的接入申请',['pending']],['已授权',['approved']],['已撤销或拒绝',['rejected','revoked']]];
 return groups.map(([h,keys],i)=>{
  let ps=data.projects.filter(p=>keys.includes(p.status)).reverse();if(!ps.length&&i===2)return '';
  return '<section class="card pad"><div class="row"><h2>'+h+'　<small>'+ps.length+'</small></h2>'+(i===1?btn('manual','手动添加','plus','compact'):'')+'</div>'+(ps.length?ps.map(p=>{
   let controls=i===0?btn('reject','拒绝','','',p.id)+btn('approve','允许接入','','primary',p.id):i===1?btn('project','详情','','',p.id)+btn('revoke','撤销授权','','bad',p.id):btn('delete','删除记录','','bad',p.id);
   return '<div class="item"><div class="flex">'+avatar(p)+'<div><h3>'+esc(title(p))+' '+(i===2?tag(stateName[p.status],'gray'):'')+'</h3><small>'+esc(p.agent||'Codex')+' · '+(i===1?'最近申报 '+fmt(p.last_request,'hour'):fmt(p.created,'date'))+(p.thread_id?' · 会话 '+esc(p.thread_id.slice(0,8)):' · 手动名称')+'</small>'+(p.note?'<p>'+esc(p.note)+'</p>':'')+'</div></div><div class="tools">'+controls+'</div></div>'
  }).join(''):emp('lock',i===0?'暂无接入申请':'暂未授权任何项目',i===0?'只在会话首次接入时确认，后续任务自动协调。':'把接入命令发给需要协作的 Codex 会话。'))+'</section>'
 }).join('')
}
function messages(){
 const rows=data.messages.filter(m=>!pid||m.sender===pid||m.receiver===pid);
 const who=(id,n)=>id==='*'?'全部项目':getP(id)?title(getP(id)):n;
 const status={sending:['投递中','gray'],queued:['已入队',''],queued_warning:['待会话恢复','wait'],failed:['未发送','red'],unknown:['待核实','wait']};
 return '<section class="card pad"><div class="row"><div><h2>项目通信</h2><small>你发送的消息直接进入所选 Codex 会话队列。项目间的资源协商仍按需查阅。</small></div>'+btn('write','发送消息','send','compact nowrap',pid)+'</div>'+(rows.length?rows.map(m=>{
  const badge=m.kind==='direct'?tag(...(status[m.delivery]||status.unknown)):m.kind==='negotiation'?tag('协商请求','purple'):m.kind==='plan'?tag('历史计划','gray'):'';
  return '<div class="item"><div style="min-width:0"><h3>'+esc(who(m.sender,m.from))+' <span class="muted"> → </span> '+esc(who(m.receiver,m.to))+' '+badge+'</h3><p class="directText">'+esc(m.text)+'</p>'+(m.detail?'<small>'+esc(m.detail)+'</small>':'')+'</div><small class="nowrap">'+fmt(m.ts,'date')+'</small></div>'
 }).join(''):emp('chat','暂无消息','发送给会话的消息和资源协商记录会显示在这里。'))+'</section>'
}
function events(){let types={notice:'提醒',config:'设置',access:'接入',grant:'获配',request:'申请',release:'结束',resize:'调额',priority:'优先级'};
 return '<section class="card pad"><h2>最近活动</h2>'+(data.events.length?data.events.map(e=>'<div class="item"><div class="flex">'+tag(types[e.kind]||'事件',e.kind==='grant'?'':'gray')+esc(e.text)+'</div><small class="nowrap">'+fmt(e.ts,'date')+'</small></div>').join(''):emp('log','暂无协调记录','接入、排队、获配和释放会自动记录。'))+'</section>'}
function render(){
 if(page==='project'&&getP(pid)?.status!=='approved'){page='access';pid=''}
 if(device>=data.metrics.gpus.length)device=0;
 nav();
 $('heading').textContent=page==='project'?'项目详情':names[page];
 const pending=data.projects.filter(p=>p.status==='pending').length;
 set('badge',!fresh?tag('采样中断','red'):data.settings.paused?tag('已暂停','wait'):tag('实时监测'));
 let picker=data.metrics.gpus.length>1?'<select aria-label="选择显卡" id="device">'+data.metrics.gpus.map((g,i)=>'<option '+(device===i?'selected':'')+' value="'+i+'">GPU '+g.id+'</option>').join('')+'</select>':'';
 set('actions',picker+'<small class="hideSmall">'+fmt(data.metrics.ts)+' 更新　</small>'+btn('settings','','settings','icon','','协调设置')+btn('invite','接入项目','plus','primary'));
 let alerts=data.metrics.warnings.filter(w=>{
  if(page!=='home'||!fresh||data.metrics.gpus.length!==1)return true;
  const card=data.metrics.gpus[0], busy=data.budget.gpus[0]?.busy;
  if(w.endsWith('负载来自 nvidia-smi'))return false;
  if(busy==null||card.free==null||card.total==null)return true;
  return !w.endsWith('负载或显存读数不完整')&&w!=='下一轮将重新连接 GPU 监测接口';
 });
 if(!data.ui_revision)alerts.push('新版服务将在队列空闲时切换。切换前暂不能设优先级或直达会话。');
 if(!fresh)alerts.push('监测中断，自动暂停新任务。');
 if(data.settings.paused)alerts.push('新任务将进入队列，已有任务继续运行。');
 if(data.budget.commit<1)alerts.push('Windows 提交余量紧张。新增任务将按可用量排队。');
 if(pending&&page!=='access')alerts.push(pending+' 个会话正在等待接入。');
 set('alerts',alerts.length?'<div class="alert">'+esc(alerts.join('　'))+(pending&&page!=='access'?btn('page','前往接入管理','arrow','link','access'):'')+'</div>':'');
 const top=$('content').querySelector('.scroll')?.scrollLeft||0;
 let html=({home:overview,jobs:jobPanel,project,access,messages,events})[page]();
 set('content','<div class="stack">'+html+'</div>');
 if(top&&$('content').querySelector('.scroll'))$('content').querySelector('.scroll').scrollLeft=top;
 if(page==='home')plot();alignMenu()
}
function openPage(k,id=''){page=k;pid=id;view=k==='home'?'process':data.jobs.some(j=>j.status==='running'&&(!id||j.project_id===id))?'running':data.jobs.some(j=>j.status==='waiting'&&(!id||j.project_id===id))?'waiting':'running';document.body.classList.remove('expanded');chartX=null;render();window.scrollTo(0,0)}
function modal(title,html,button,submit,bad=false){
 let d=$('dialog');modalAction=submit;
 d.innerHTML='<div class="row"><h2>'+title+'</h2>'+btn('close','','x','ghost icon','','关闭')+'</div><form class="modal">'+html+'<span id="modalMsg" style="font-size:13px;color:#8b5e22;overflow-wrap:anywhere"></span>'+(button?'<div class="tools">'+btn('close','取消')+'<button type="submit" class="'+(bad?'bad solid':'primary')+'">'+button+'</button></div>':'')+'</form>';
 if(!d.open)d.showModal()
}
function close(){modalAction=null;copyText='';$('dialog').close();$('dialog').innerHTML=''}
function keyBox(r){
 copyText=r.key;
 const cmd=clientCommand()+' set-key'+(r.project.thread_id?'':' --project '+psLiteral(r.project.name));
 modal('项目密钥','<p>'+esc(r.project.name)+' 的新密钥只在这里展示一次。请在该项目的 PowerShell 中运行 set-key 并粘贴密钥。</p><code>'+esc(r.key)+'</code><code>'+esc(cmd)+'</code><div class="tools">'+btn('copy','复制密钥','copy')+btn('close','完成','','primary')+'</div>')
}
function inviteDialog(){
 copyText='请先读「'+hubFile('给Codex的接入说明.md')+'」，在 PowerShell 中执行 '+joinCommand()+' 申请接入。获准后，涉及明显 CPU、GPU、内存占用的任务都先通过这个工具申报并协调，结束归还。';
 modal('接入 Codex 会话','<p>把下面这段话发给要接入的会话。它会使用自己的对话标题申请，你只需确认首次接入。</p><code>'+esc(copyText)+'</code><div class="tip"><strong>接入后自动协调</strong><br>各项目自行申报资源和时长。余量充足时并行，不足时自动排队。密钥在本机领取并保存。</div><div class="tools">'+btn('manual','手动创建密钥')+btn('copy','复制接入指令','copy','primary')+'</div>')
}
function settings(){
 let s=data.settings;
 let fields=[['cpu_keep','保留 CPU 线程',0,1],['ram_keep','保留内存 · GiB',0,.01],['vram_keep','每卡保留显存 · GiB',0,.01],['commit_keep','保留提交额度 · GiB',0,.01],['gpu_busy','GPU 繁忙阈值 · %',1,1],['bypass','允许后续任务先行次数',0,1]];
 modal('协调设置','<div class="pair">'+fields.map(([k,l,min,step])=>'<label>'+l+'<input required name="'+k+'" type="number" min="'+min+'" step="'+step+'" value="'+s[k]+'"></label>').join('')+'</div><p class="sm">近 8 秒平均 GPU 负载达到阈值时，新 GPU 任务等待。设为 101 可关闭这一条件。保留量仅用于判断新任务能否启动。</p><div class="flex">'+btn('pause',s.paused?'恢复自动协调':'暂停放行新任务','','compact')+btn('stop','停止本机服务','','compact bad')+'</div>','保存设置',async f=>{let d={};fields.forEach(([k])=>d[k]=Number(f.get(k)));await api('settings',d);close();note('设置已更新')})
}
async function act(k,id){
 let p=getP(id);
 switch(k){
 case 'menu':document.body.classList.toggle('expanded');return;
 case 'page':return openPage(id);
 case 'project':return openPage('project',id);
 case 'tab':view=id;return render();
 case 'span':span=Number(id);return render();
 case 'legend':if(hidden.has(+id))hidden.delete(+id);else if(hidden.size<3)hidden.add(+id);return render();
 case 'sort':sortBy=id;return render();
 case 'close':return close();
 case 'copy':await navigator.clipboard.writeText(copyText);return note('已复制到剪贴板');
 case 'invite':return inviteDialog();
 case 'settings':return settings();
 case 'pause':await api('settings',{paused:!data.settings.paused});close();break;
 case 'stop':return modal('停止本机服务','<p>所有会话将暂时无法使用资源协调功能。重新双击启动器即可恢复，已有授权会保留。</p>','停止服务',async()=>{await api('stop',{});stopped=true;close();login('本机服务已停止。双击打开控制台.cmd 可重新启动。')},true);
 case 'capacity':return modal('可分配量怎么算','<p>计算时从整机实时余量中扣除系统保留量，再扣除已获配但尚未实际使用的部分。不能确认进程用量时，按完整申报量预留。</p><div class="tip">CPU 按逻辑线程折算。GPU 以已分配份额和近期负载中的较高值估算，5% 以内的桌面负载忽略不计。显存另算。当前已提交 '+val(data.metrics.memory.commit)+' / '+val(data.metrics.memory.limit)+' GiB。</div><p>这些数字用于模型间协作。实际用量由各进程控制，服务不强制限速或结束进程。</p><div class="tools">'+btn('settings','查看保留量','settings')+'</div>');
 case 'help':return modal('使用说明','<p>先把接入指令交给会话，再到“接入管理”确认。左侧显示已授权项目的会话标题和最近申报时间，精确到小时。</p><div class="tip"><strong>一句话申报</strong><br>例如预计用 GPU 30%，持续 20 分钟。plan 记录本项目的计划，run 自动申报并等待可用资源。</div><p>在“排队中”点任务右侧的 ⋯ 可设为最高优先级或取消排队。置顶只对该任务生效，其他任务等待它先启动。</p><p>可关闭这个网页，后台服务继续协调。要退出服务，请打开右上角设置。完整说明在本机目录。</p><code>'+esc(hubFile('使用说明.md'))+'</code><div class="tools">'+btn('invite','接入项目','plus','primary')+'</div>');
 case 'manual':return modal('手动创建项目','<label>项目名称<input required name="name" maxlength="120" placeholder="输入项目名称"></label><label>模型或会话别名（可选）<input name="agent" maxlength="80"></label><p class="sm">如需自动跟随 Codex 会话标题，请使用接入指令。</p>','创建密钥',async f=>keyBox(await api('projects',Object.fromEntries(f))));
 case 'write':{
  if(!data.ui_revision)return note('旧版服务还在运行，空闲升级后即可投递消息');
  const targets=approved().filter(q=>q.thread_id);
  if(!targets.length||id&&!targets.some(q=>q.id===id))return modal('会话尚未绑定','<p>请在目标 Codex 会话的 PowerShell 中执行接入命令，允许接入后即可定向发送消息。</p><code>'+esc(joinCommand())+'</code><div class="tools">'+btn('close','知道了','','primary')+'</div>');
  let request='',last='';
  return modal('发送消息','<label>收件会话<select class="address" name="project_id" required><option value="" disabled '+(!id?'selected':'')+'>选择一个已授权会话</option>'+targets.map(q=>'<option value="'+esc(q.id)+'" '+(q.id===id?'selected':'')+'>'+esc(title(q))+' · '+esc(q.thread_id.slice(-8))+'</option>').join('')+'</select></label><label>消息内容<textarea required name="text" maxlength="1200" placeholder="输入要发送给这个会话的消息"></textarea></label><p class="sm">消息开头会显示「来自控制台 User」。发送后立即提交给 Codex，空闲会话可能开始处理。入队回执不代表已读。</p>','发送',async f=>{
   const body=Object.fromEntries(f);body.text=body.text.trim();
   if(!body.text)return note('请填写消息内容');
   if(last!==JSON.stringify(body)){last=JSON.stringify(body);request=crypto.randomUUID()}
   const form=$('dialog').querySelector('form'),submit=form.querySelector('button[type=submit]');
   submit.textContent='发送中…';form.querySelector('textarea').readOnly=true;form.querySelector('select').disabled=true;
   try{
    const m=await api('dispatch',{...body,request_id:request});
    if(form.isConnected)close();note(m.detail)
   }catch(e){note(e.status?e.message:'尚未收到回执，请先核对项目通信记录，避免重复投递')}
   finally{submit.textContent='发送';form.querySelector('textarea').readOnly=false;form.querySelector('select').disabled=false}
  })}
 case 'approve':case 'reject':await api('projects/'+id+'/'+k,{});note(k==='approve'?'已允许该会话接入':'已拒绝申请');break;
 case 'revoke':case 'delete':case 'rotate':{
  let name=({revoke:'撤销授权',delete:'移除项目',rotate:'更换密钥'})[k],what=k==='rotate'?'旧密钥立即失效。请在本地重新配置客户端。':'将取消该项目的排队任务。已启动的进程不会被强制终止。'+(k==='delete'?'该项目的授权和关联消息会一并删除。':'');
  return modal(name,'<p class="break"><strong>'+esc(title(p))+'</strong></p><p>'+what+'</p>',name,async()=>{let r=await api('projects/'+id+'/'+k,{});if(r.key)return keyBox(r);close();if(page==='project')openPage('access');note('已更新授权')},true)}
 case 'more':return showMenu(id);
 case 'prioritize':case 'unprioritize':{
  if(!data.ui_revision)return note('旧版服务还在运行，空闲升级后即可调整优先级');
  const j=await api('jobs/'+id+'/'+k,{});
  note(j.status==='running'?'已获准运行':k==='prioritize'?'已设为最高优先级':'已取消最高优先级');break}
 case 'cancel':case 'free':return modal(k==='free'?'手动释放额度':'取消排队','<p>'+(k==='free'?'请先确认任务确已停止。释放额度不会结束原进程。':'确认取消「'+esc(data.jobs.find(j=>j.id===id)?.label)+'」的排队？此任务将不会启动。')+'</p>','确认',async()=>{await api('jobs/'+id+'/'+k,{});close()},true)
 }
 await refresh()
}
document.addEventListener('click',async e=>{let target=e.target.closest('[data-act]');if(!target||target.disabled)return;if(target.dataset.act!=='more')dismissMenu();try{await act(target.dataset.act,target.dataset.id)}catch(err){note(err.message)}});
document.addEventListener('submit',async e=>{e.preventDefault();if(!modalAction)return;const button=e.submitter;try{if(button)button.disabled=true;await modalAction(new FormData(e.target));await refresh()}catch(err){note(err.message)}finally{if(button)button.disabled=false}});
$('dialog').addEventListener('cancel',e=>{e.preventDefault();close()});
document.addEventListener('change',e=>{if(e.target.id==='device'){device=Number(e.target.value);render()}});
window.addEventListener('resize',plot);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});
(async()=>{
 $('guide').innerHTML=ic('doc')+'使用说明';$('sideAdd').innerHTML=ic('plus');$('menu').innerHTML=ic('menu');
 let ticket=new URLSearchParams(location.hash.slice(1)).get('open');
 if(ticket){history.replaceState(null,'','/');try{await api('session',{ticket})}catch(e){console.warn(e.message)}}
 let y=0;
 try{
  const s=JSON.parse(sessionStorage.getItem('hub-view'));sessionStorage.removeItem('hub-view');
  if(s&&(s.page==='project'||Object.hasOwn(names,s.page))&&['process','running','waiting','done'].includes(s.view)){
   page=s.page;view=s.view;pid=s.pid;span=s.span;device=s.device;y=s.y
  }
 }catch{}
 await refresh();if(y)scrollTo(0,y);setInterval(()=>{if(!document.hidden)refresh()},1800)
})();

