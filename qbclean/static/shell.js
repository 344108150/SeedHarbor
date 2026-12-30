'use strict';

const SIDEBAR_KEY='qbclean.sidebar';
const PERF_KEY='qbclean.performance';
const DRAWER_KINDS=new Set(['station-dialog','resource-tasks-dialog','bonus-rule-dialog','coverage-dialog']);

const PAGE_META={
 overview:{title:'总览',sub:'PT 玩家辅助工作台 · 双端下载器、魔力、空间与安全清理'},
 crossseed:{title:'清理',sub:'先清退非保留站，空间仍不足时再精简保留站'},
 sites:{title:'站点',sub:'查看各站占用、每小时魔力与保护规则'},
 'site-manager':{title:'站点管理',sub:'常用站点与主页'},
 disk:{title:'空间',sub:'按目录热力图查看真实物理占用'},
 client:{title:'下载器管理',sub:'统一管理 qBittorrent 与 Transmission 实时任务'},
 transfer:{title:'转种',sub:'qBittorrent → Transmission'},
 settings:{title:'设置',sub:'管理下载器、NAS、扫描路径、外观与更新'},
};

function applySidebarState(){
 try{
  const collapsed=localStorage.getItem(SIDEBAR_KEY)==='collapsed';
  if(collapsed)document.documentElement.dataset.sidebar='collapsed';
  else delete document.documentElement.dataset.sidebar;
  const btn=$('#sidebar-collapse-btn');
  if(btn)btn.setAttribute('aria-pressed',String(collapsed));
 }catch{}
}

function toggleSidebarCollapse(){
 const next=document.documentElement.dataset.sidebar==='collapsed'?'expanded':'collapsed';
 try{localStorage.setItem(SIDEBAR_KEY,next);}catch{}
 applySidebarState();
 if(typeof crossTableReady!=='undefined'&&crossTableReady&&typeof crossTable!=='undefined')setTimeout(()=>crossTable.redraw(true),260);
 if(typeof optTableReady!=='undefined'&&optTableReady&&typeof optTable!=='undefined')setTimeout(()=>optTable.redraw(true),260);
}

function applyPerformanceMode(){
 try{
  const enabled=localStorage.getItem(PERF_KEY)==='1';
  if(enabled)document.documentElement.dataset.performance='1';
  else delete document.documentElement.dataset.performance;
  const box=$('#settings-performance-mode');
  if(box)box.checked=enabled;
 }catch{}
}

function setPerformanceMode(enabled){
 try{localStorage.setItem(PERF_KEY,enabled?'1':'0');}catch{}
 applyPerformanceMode();
}

function updateTopbarTitle(name){
 const meta=PAGE_META[name]||PAGE_META.overview;
 const t=$('#topbar-page-title'),s=$('#topbar-page-sub');
 if(t)t.textContent=meta.title;
 if(s)s.textContent=meta.sub;
}

function syncTopbarHairline(pct,active){
 const bar=$('#topbar-hairline-bar');
 if(!bar)return;
 bar.style.width=active?`${Math.max(8,Math.min(100,Number(pct)||15))}%`:'0';
}

function isDrawerDialogKind(kind){
 return Boolean(kind&&String(kind).split(/\s+/).some(c=>DRAWER_KINDS.has(c)));
}

function renderOverviewRedesign(){
 const heroNum=$('#overview-hero-number'),heroSub=$('#overview-hero-sub'),heroBtn=$('#overview-hero-cta');
 if(heroNum&&heroSub&&heroBtn){
  const resources=data?.cross_seed?.resources||[];
  const kept=new Set(policy?.resource_keep_sites||[]);
  if(!data){
   heroNum.textContent='等待连接';
   heroSub.textContent='连接下载器并同步一次，即可查看可安全释放的空间与各站魔力。';
   heroBtn.textContent='去设置连接 →';
   heroBtn.dataset.heroAction='settings';
  }else if(!data.files_complete){
   heroNum.textContent='待扫描明细';
   heroSub.textContent=`已读取 ${number(data.summary?.tasks||0)} 个任务，扫描文件明细后即可计算去重可腾空间。`;
   heroBtn.textContent='立即扫描明细 →';
   heroBtn.dataset.heroAction='details';
  }else{
   const cleanable=resources.filter(g=>g.eligible&&!g.sites.some(s=>kept.has(s)));
   const reclaim=cleanable.reduce((sum,g)=>sum+(g.estimated_reclaim!=null?g.estimated_reclaim:(g.allocated||0)),0);
   const hasMeasured=cleanable.some(g=>g.estimated_reclaim!=null||g.allocated!=null);
   heroNum.textContent=hasMeasured?bytes(reclaim):`${number(cleanable.length)} 份`;
   heroSub.textContent=cleanable.length
    ?`来自 ${number(cleanable.length)} 份可安全清理资源${kept.size?` · 已保护 ${kept.size} 个保留站`:''}`
    :'当前保留站之外暂无可清理资源；可进入「保留站精简」按性价比腾盘。';
   heroBtn.textContent='开始清理 →';
   heroBtn.dataset.heroAction='crossseed';
  }
 }

 const bonusTotalEl=$('#overview-bonus-total'),bonusListEl=$('#overview-bonus-list');
 if(bonusTotalEl&&bonusListEl){
  const sites=(data?.sites||[]).filter(s=>visibleStorageSite(s)&&s.bonus&&Number(s.bonus.total_b)>0)
   .sort((a,b)=>(Number(b.bonus.total_b)||0)-(Number(a.bonus.total_b)||0));
  const total=sites.reduce((sum,s)=>sum+(Number(s.bonus.total_b)||0),0);
  bonusTotalEl.innerHTML=sites.length?`${total.toFixed(1)}<small>/h · ${sites.length} 个站点</small>`:'—<small>同步任务明细后显示</small>';
  const headHtml=sites.length?'<div class="bonus-overview-head"><span>站点</span><span>做种 / 体积</span><span>饱和度</span><span>占比</span><span>时魔</span></div>':'';
  bonusListEl.innerHTML=sites.length?(headHtml+sites.map(s=>{
   const sat=s.bonus.saturation_pct!=null?Math.max(0,Math.min(100,Number(s.bonus.saturation_pct)||0)):0;
   const satLabel=s.bonus.saturation_pct!=null?`${Math.round(sat)}%`:'—';
   const barCls=sat>=85?'high':sat>=50?'mid':'low';
   const amt=typeof siteAmount==='function'?siteAmount(s):null;
   const volText=amt!=null?bytes(amt):'—';
   const seedMeta=`${number(s.count||0)}种 · ${volText}`;
   return `<button type="button" class="bonus-overview-row" data-site-detail="${esc(s.id)}"><span class="bonus-overview-name" title="${esc(s.name)}">${esc(s.name)}</span><span class="bonus-overview-seed" title="${esc(seedMeta)}">${esc(seedMeta)}</span><progress class="bonus-sat-progress ${barCls}" max="100" value="${sat.toFixed(1)}" aria-label="${esc(s.name)} 饱和度 ${satLabel}"></progress><span class="bonus-overview-sat">${satLabel}</span><span class="bonus-overview-rate">${Number(s.bonus.total_b).toFixed(1)}/h</span></button>`;
  }).join('')):'<p class="muted">读取任务明细后自动按各站规则估算时魔与饱和度。</p>';
 }
 refreshOverviewInstances();
}

let _ovInstTimer=null;
function ensureOverviewLivePoll(){
 if(_ovInstTimer)return;
 _ovInstTimer=setInterval(()=>{
  if(typeof page!=='undefined'&&page==='overview'&&!document.hidden){
   refreshOverviewInstances(true);
  }
 },3000);
}
async function refreshOverviewInstances(force=false){
 const box=$('#overview-instances-grid');
 if(!box||typeof api!=='function')return;
 ensureOverviewLivePoll();
 if(!force&&!box.classList.contains('hidden')&&box.dataset.loaded==='1')return;
 try{
  const w=await api('widget/summary');
  const clients=w?.clients||[];
  if(!clients.length){box.classList.add('hidden');return;}
  box.dataset.loaded='1';
  const fmt=typeof formatSpeed==='function'?formatSpeed:(v=>`${number(v)} B/s`);
  const summaryCard=`<div class="qui-ov-inst-card total">
   <div class="qui-ov-inst-head"><span class="client-dl-badge all">ALL</span><strong>实时传输总览</strong><button type="button" class="text-button" data-ov-open-client="all">管理全部 →</button></div>
   <div class="qui-ov-inst-metrics">
    <div><span>总任务</span><strong>${number(w.total||0)}</strong></div>
    <div><span>上传速度</span><strong class="client-speed up">↑ ${fmt(w.upspeed)}</strong></div>
    <div><span>下载速度</span><strong class="client-speed dl">↓ ${fmt(w.dlspeed)}</strong></div>
    <div><span>站方死种</span><strong class="${w.dead?'ratio-bad':''}">${number(w.dead||0)}</strong></div>
   </div>
  </div>`;
  const clientCards=clients.map(c=>`<div class="qui-ov-inst-card">
   <div class="qui-ov-inst-head"><span class="client-dl-badge ${c.id==='qb'?'qb':'tr'}">${c.id==='qb'?'qB':'TR'}</span><strong>${esc(c.name)}</strong><span class="qui-ov-pill ${c.online?'ok':'err'}">${c.online?'在线':'离线'}</span><button type="button" class="text-button" data-ov-open-client="${esc(c.id)}">打开 →</button></div>
   <div class="qui-ov-inst-metrics">
    <div><span>任务数</span><strong>${number(c.count||0)}</strong></div>
    <div><span>剩余空间</span><strong class="${c.online&&c.free_space!=null&&c.free_space<10*1073741824?'error-text':''}" title="${c.online?'下载器报告的所在磁盘可用空间':'离线时无法读取'}">${c.online&&c.free_space!=null?bytes(c.free_space):'—'}</strong></div>
    <div><span>上传</span><strong class="client-speed up">↑ ${fmt(c.upspeed)}</strong></div>
    <div><span>下载</span><strong class="client-speed dl">↓ ${fmt(c.dlspeed)}</strong></div>
    <div><span>限速模式</span><strong class="qui-ico-btn"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons.svg#${c.alt_speed?'turtle':'rabbit'}"></use></svg><span>${c.alt_speed?'备用限速':'全速'}</span></strong></div>
   </div>
  </div>`).join('');
  box.innerHTML=summaryCard+clientCards;
  box.classList.remove('hidden');
  box.querySelectorAll('[data-ov-open-client]').forEach(btn=>btn.addEventListener('click',()=>{
   if(typeof openClientManager==='function')openClientManager(btn.dataset.ovOpenClient||'all');
  }));
 }catch{}
}

// ⌘K Command Palette
let cmdkItems=[],cmdkActiveIndex=0;

function buildCmdkItems(query){
 const q=query.trim().toLowerCase();
 const groups=[];
 const match=text=>!q||String(text||'').toLowerCase().includes(q);

 const navEntries=[
  {label:'总览',hint:'Overview',run:()=>showPage('overview')},
  {label:'清理 · 清退非保留站',hint:'Cleanup',run:()=>{showPage('crossseed');setCrossActiveTab('exclude');}},
  {label:'清理 · 保留站精简',hint:'Optimize Kept Sites',run:()=>{showPage('crossseed');setCrossActiveTab('optimize');}},
  {label:'清理 · 磁盘残留（未关联文件）',hint:'Orphan Files',run:()=>{showPage('disk');if(typeof setDiskView==='function')setDiskView('files');}},
  {label:'站点',hint:'Sites',run:()=>showPage('sites')},
  {label:'站点管理',hint:'Site Manager',run:()=>showPage('site-manager')},
  {label:'空间热力图',hint:'Space',run:()=>{showPage('disk');if(typeof setDiskView==='function')setDiskView('map');}},
  {label:'下载器管理 · 全部下载器',hint:'Torrents / Instances',run:()=>{if(typeof openClientManager==='function')openClientManager('all');}},
  {label:'下载器管理 · qBittorrent',hint:'qBittorrent',run:()=>{if(typeof openClientManager==='function')openClientManager('qb');}},
  {label:'下载器管理 · Transmission',hint:'Transmission',run:()=>{if(typeof openClientManager==='function')openClientManager('transmission');}},
  {label:'设置',hint:'Settings',run:()=>showPage('settings')},
 ].filter(x=>match(x.label+' '+x.hint));
 if(navEntries.length)groups.push({title:'跳转',items:navEntries});

 const actions=[
  {label:'同步下载器变化',hint:'Sync Downloader',run:()=>launch('refresh')},
  {label:'核对 NAS 变化',hint:'Scan NAS',run:()=>launch('disk')},
  {label:'添加种子 / 磁力链接',hint:'Add Torrent',run:()=>{if(typeof openAddTorrentModal==='function')openAddTorrentModal();}},
  {label:'qB → TR 安全转种迁移',hint:'Transfer qB to TR',run:()=>showPage('transfer')},
  {label:'Bark 通知推送设置',hint:'Bark Notifications',run:()=>{showPage('settings');document.querySelector('[data-settings-tab="notifications"]')?.click();}},
  {label:'切换深色 / 浅色主题',hint:'Toggle Theme',run:()=>{const cur=document.documentElement.dataset.theme==='light'?'dark':'light';if(typeof applyAppearance==='function')applyAppearance({theme:cur});}},
  {label:'切换语言（中 / EN）',hint:'Switch Language',run:()=>{if(typeof setLang==='function'&&typeof getLang==='function')setLang(getLang()==='en'?'zh-CN':'en');}},
  {label:'切换性能模式（关闭毛玻璃）',hint:'Performance Mode',run:()=>{const next=document.documentElement.dataset.performance!=='1';setPerformanceMode(next);toast(next?'已开启性能模式（关闭毛玻璃）':'已恢复毛玻璃效果');}},
  {label:'检查软件更新',hint:'Check Updates',run:()=>{if(typeof openUpdatesDialog==='function')openUpdatesDialog();}},
 ].filter(x=>match(x.label+' '+x.hint));
 if(actions.length)groups.push({title:'操作',items:actions});

 const siteMatches=(data?.sites||[]).filter(s=>visibleStorageSite(s)&&match([s.name,...(s.aka||[]),...(s.hosts||[])].join(' '))).slice(0,8)
  .map(s=>({label:s.name,hint:Number(s.bonus?.total_b)>0?`${Number(s.bonus.total_b).toFixed(1)}/h · ${number(s.count)} 任务`:`${number(s.count)} 任务`,run:()=>{showPage('sites');if(typeof openSiteDetail==='function')openSiteDetail(s.id);}}));
 if(siteMatches.length)groups.push({title:'站点',items:siteMatches});

 if(q.length>=2&&typeof crossResources==='function'){
  const resMatches=crossResources().filter(g=>g.search.includes(q)).slice(0,12)
   .map(g=>({label:g.title,hint:`${g.site_count} 站 · ${bytes(g.allocated||g.logical_size||0)}`,run:()=>{showPage('crossseed');openCrossGroup(g.id);}}));
  if(resMatches.length)groups.push({title:'资源',items:resMatches});
 }
 return groups;
}

function renderCmdkList(query=''){
 const list=$('#cmdk-list');if(!list)return;
 const groups=buildCmdkItems(query);
 cmdkItems=[];
 let html='';
 for(const grp of groups){
  html+=`<div class="cmdk-group-label">${esc(grp.title)}</div>`;
  for(const item of grp.items){
   const idx=cmdkItems.length;
   cmdkItems.push(item);
   html+=`<button type="button" class="cmdk-item${idx===0?' active':''}" data-cmdk-index="${idx}"><span>${esc(item.label)}</span><small>${esc(item.hint||'')}</small></button>`;
  }
 }
 cmdkActiveIndex=0;
 list.innerHTML=html||'<div class="empty command-empty">没有匹配的页面、站点或资源</div>';
}

function openCmdk(){
 const dlg=$('#cmdk-dialog');if(!dlg)return;
 const input=$('#cmdk-input');
 if(input)input.value='';
 renderCmdkList('');
 if(!dlg.open)dlg.showModal();
 input?.focus();
}

function initShell(){
 applySidebarState();
 applyPerformanceMode();
 on('#sidebar-collapse-btn','click',toggleSidebarCollapse);
 on('#cmdk-trigger','click',openCmdk);
 on('#overview-hero-cta','click',e=>{
  const act=e.currentTarget.dataset.heroAction;
  if(act==='settings')showPage('settings');
  else if(act==='details')launch('details');
  else showPage('crossseed');
 });
 on('#overview-bonus-list','click',e=>{
  const btn=e.target.closest('[data-site-detail]');
  if(btn&&typeof openSiteDetail==='function')openSiteDetail(btn.dataset.siteDetail);
 });
 const perfBox=$('#settings-performance-mode');
 if(perfBox)perfBox.addEventListener('change',e=>setPerformanceMode(e.target.checked));

 const dlg=$('#cmdk-dialog'),input=$('#cmdk-input'),list=$('#cmdk-list');
 if(dlg&&input&&list){
  dlg.addEventListener('click',e=>{if(e.target===dlg)dlg.close();});
  input.addEventListener('input',e=>renderCmdkList(e.target.value));
  input.addEventListener('keydown',e=>{
   if(e.key==='ArrowDown'||e.key==='ArrowUp'){
    e.preventDefault();
    if(!cmdkItems.length)return;
    cmdkActiveIndex=(cmdkActiveIndex+(e.key==='ArrowDown'?1:-1)+cmdkItems.length)%cmdkItems.length;
    for(const el of $$('#cmdk-list .cmdk-item'))el.classList.toggle('active',Number(el.dataset.cmdkIndex)===cmdkActiveIndex);
    list.querySelector('.cmdk-item.active')?.scrollIntoView({block:'nearest'});
   }else if(e.key==='Enter'){
    e.preventDefault();
    const chosen=cmdkItems[cmdkActiveIndex];
    if(chosen){dlg.close();chosen.run();}
   }
  });
  list.addEventListener('click',e=>{
   const btn=e.target.closest('[data-cmdk-index]');
   if(!btn)return;
   const chosen=cmdkItems[Number(btn.dataset.cmdkIndex)];
   if(chosen){dlg.close();chosen.run();}
  });
 }

 document.addEventListener('keydown',e=>{
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){
   e.preventDefault();
   if(dlg?.open)dlg.close();else openCmdk();
  }
 });
 initExtraConnectionEvents();
}

// Device manager: unified downloader + SSH host lists in settings
let extraDlDraft=[],extraSshDraft=[];
let deviceEditing=null;

function renderExtraConnections(connection){
 extraDlDraft=(connection?.extra_downloaders||[]).map(d=>({...d,password:''}));
 extraSshDraft=(connection?.extra_ssh_hosts||[]).map(h=>({...h,password:''}));
 deviceEditing=null;
 renderDeviceLists();
}

function nextExtraId(prefix,list){
 let n=2;
 const used=new Set(list.map(x=>x.id));
 while(used.has(`${prefix}-${n}`))n++;
 return `${prefix}-${n}`;
}

function formFields(){const f=$('#connection-form');return f?f.elements:null;}
function formVal(name){const f=formFields();return f&&f[name]?String(f[name].value||''):'';}
function setFormVal(name,value){const f=formFields();if(f&&f[name])f[name].value=value;}

function dlRows(){
 const f=formFields(),rows=[];
 if(!f)return rows;
 if(f.qb_enabled?.checked)rows.push({rid:'qb',kind:'qb',extra:false,label:'默认 qBittorrent',name:formVal('qb_name'),url:formVal('qb_url'),username:formVal('qb_username'),enabled:true});
 if(f.transmission_enabled?.checked)rows.push({rid:'transmission',kind:'transmission',extra:false,label:'默认 Transmission',name:formVal('transmission_name'),url:formVal('transmission_url'),username:formVal('transmission_username'),enabled:true});
 for(const d of extraDlDraft)rows.push({rid:'extra:dl:'+d.id,id:d.id,kind:d.kind==='transmission'?'transmission':'qb',extra:true,label:'',name:d.name||'',url:d.url||'',username:d.username||'',enabled:Boolean(d.enabled)});
 return rows;
}

function sshRows(){
 const f=formFields(),rows=[];
 if(!f)return rows;
 if(f.ssh_enabled?.checked)rows.push({rid:'nas',extra:false,label:'主扫描主机',name:formVal('ssh_name'),host:formVal('ssh_host'),port:formVal('ssh_port')||'22',username:formVal('ssh_username'),key:formVal('ssh_key'),enabled:true});
 for(const h of extraSshDraft)rows.push({rid:'extra:ssh:'+h.id,id:h.id,extra:true,label:'额外主机',name:h.name||'',host:h.host||'',port:String(h.port||22),username:h.username||'',key:h.key||'',enabled:Boolean(h.enabled)});
 return rows;
}

function deviceIcon(kind){
 return kind==='transmission'?'dl-tr':kind==='qb'?'dl-qb':'server';
}
function deviceIconClass(kind){return kind==='transmission'?'tr':kind==='qb'?'qb':'nas';}
function deviceKindLabel(row,kind){return kind==='ssh'?'SSH 主机':kind==='transmission'?'Transmission':'qBittorrent';}

function deviceSummary(row,kind){
 const title=row.name||(kind==='transmission'?'Transmission':kind==='qb'?'qBittorrent':'SSH 主机');
 const addr=kind==='ssh'?`${row.host||'未填写主机'}${row.port?':'+row.port:''}`:(row.url||'未填写管理地址');
 const meta=[addr,row.username?`用户 ${row.username}`:''].filter(Boolean).join(' · ');
 const flags=row.extra
  ?`<span class="device-flag ${row.enabled?'on':'off'}">${row.enabled?'已启用':'已停用'}</span>`
  :`<span class="settings-status" data-device-status="${row.rid}">未检查</span>`;
 return `<div class="dev-summary">
  <span class="service-icon ${deviceIconClass(kind)}"><svg class="ui-icon" aria-hidden="true"><use href="/static/icons.svg#${deviceIcon(kind)}"></use></svg></span>
  <div class="dev-main">
   <div class="dev-title"><strong>${esc(title)}</strong><span class="dev-kind">${kind==='ssh'?(row.extra?'SSH · 额外主机':'SSH · 主扫描主机'):deviceKindLabel(row,kind)+(row.extra?'':' · 默认')}</span>${flags}</div>
   <div class="dev-sub">${esc(meta)}${kind==='ssh'?'':`<span class="dev-space" data-device-space="${esc(row.rid)}"></span>`}</div>
  </div>
  <div class="dev-row-actions">
   <button type="button" class="button secondary small" data-dev-action="edit" data-dev-key="${esc(row.rid)}">编辑</button>
   <button type="button" class="text-button" data-dev-action="remove" data-dev-key="${esc(row.rid)}">移除</button>
  </div>
 </div>`;
}

function dlEditor(row,kind){
 const isExtra=row.extra;
 const src=isExtra?extraDlDraft.find(d=>d.id===row.id):null;
 const v=(field)=>{
  if(isExtra)return src?src[field]??'':'';
  const name=kind==='transmission'?`transmission_${field}`:`qb_${field}`;
  return field==='password'?'':formVal(name);
 };
 return `<div class="dev-editor" data-dev-editor="${esc(row.rid)}">
  <div class="form-grid">
   <label>显示名称<input data-dev-field="name" value="${esc(v('name'))}" placeholder="${kind==='transmission'?'例如：盒子 TR':'例如：客厅 qB'}"></label>
   ${isExtra?`<label class="switch-label dev-toggle"><input type="checkbox" data-dev-field="enabled" ${row.enabled?'checked':''}>参与同步与统计</label>`:''}
   <label class="wide">管理地址<input data-dev-field="url" type="url" value="${esc(v('url'))}" placeholder="${kind==='transmission'?'http://NAS:9091/transmission/rpc':'http://NAS:8080'}"></label>
   <label>用户名<input data-dev-field="username" value="${esc(v('username'))}" placeholder="免登录时留空" autocomplete="off"></label>
   <label>密码<input data-dev-field="password" type="password" value="" placeholder="留空保留当前密码" autocomplete="new-password"></label>
  </div>
  <div class="dev-row-actions">
   <button type="button" class="button primary small" data-dev-action="save" data-dev-key="${esc(row.rid)}">保存</button>
   <button type="button" class="button secondary small" data-dev-action="test" data-dev-key="${esc(row.rid)}">保存并测试</button>
   <button type="button" class="text-button" data-dev-action="close" data-dev-key="${esc(row.rid)}">取消</button>
   <span class="muted dev-result" data-dev-result></span>
  </div>
 </div>`;
}

function sshEditor(row){
 const isExtra=row.extra;
 const src=isExtra?extraSshDraft.find(h=>h.id===row.id):null;
 const v=(field)=>{
  if(isExtra)return src?src[field]??'':'';
  if(field==='port')return formVal('ssh_port')||'22';
  if(field==='python')return formVal('ssh_python')||'auto';
  if(field==='fingerprint')return formVal('ssh_fingerprint');
  if(field==='password')return '';
  return formVal('ssh_'+field);
 };
 const fp=isExtra?String(src?.fingerprint||''):formVal('ssh_fingerprint');
 return `<div class="dev-editor" data-dev-editor="${esc(row.rid)}">
  <div class="form-grid">
   <label>设备名称<input data-dev-field="name" value="${esc(v('name'))}" placeholder="例如：主力 NAS / 美国大盘鸡 SSH"></label>
   ${isExtra?`<label class="switch-label dev-toggle"><input type="checkbox" data-dev-field="enabled" ${row.enabled?'checked':''}>启用</label>`:''}
   <label>主机<input data-dev-field="host" value="${esc(v('host'))}" placeholder="IP 或主机名，例如 192.168.1.10"></label>
   <label>端口<input data-dev-field="port" type="number" min="1" max="65535" value="${esc(v('port'))}"></label>
   <label>用户名<input data-dev-field="username" value="${esc(v('username'))}" autocomplete="off"></label>
   <label>远程 Python<select data-dev-field="python"><option value="auto" ${v('python')==='auto'?'selected':''}>自动检测（推荐）</option><option value="python3" ${v('python')==='python3'?'selected':''}>python3 · Linux / macOS</option><option value="python" ${v('python')==='python'?'selected':''}>python · Windows</option><option value="py -3" ${v('python')==='py -3'?'selected':''}>py -3 · Windows</option></select></label>
   <label class="wide">私钥路径<input data-dev-field="key" value="${esc(v('key'))}" placeholder="留空使用密码或默认密钥 ~/.ssh/id_rsa 与 ssh-agent"></label>
   <label>密码<input data-dev-field="password" type="password" value="" placeholder="密钥登录请留空" autocomplete="new-password"></label>
   ${isExtra?`<label class="wide">主机指纹<input data-dev-field="fingerprint" value="${esc(fp)}" placeholder="首次成功连接后自动记录"></label>`:''}
  </div>
  ${!isExtra?`<div class="dev-fp-row"><span class="muted">${fp?'已信任主机指纹：'+esc(fp):'首次连接时自动记录主机指纹'}</span>${fp?`<button type="button" class="text-button" data-dev-action="reset-fp">重置指纹</button>`:''}</div>`:''}
  <div class="dev-row-actions">
   <button type="button" class="button primary small" data-dev-action="save" data-dev-key="${esc(row.rid)}">保存</button>
   <button type="button" class="button secondary small" data-dev-action="test" data-dev-key="${esc(row.rid)}">保存并测试 SSH</button>
   ${isExtra?`<button type="button" class="text-button" data-dev-action="promote" data-dev-key="${esc(row.rid)}">设为主扫描主机</button>`:''}
   <button type="button" class="text-button" data-dev-action="close" data-dev-key="${esc(row.rid)}">取消</button>
   <span class="muted dev-result" data-dev-result></span>
  </div>
 </div>`;
}

function deviceRowHtml(row,kind){
 const editing=deviceEditing===row.rid;
 return `<article class="dev-row${editing?' editing':''}" data-device-key="${esc(row.rid)}" data-device-kind="${kind}">
  ${deviceSummary(row,kind)}
  ${editing?(kind==='ssh'?sshEditor(row):dlEditor(row,kind)):''}
 </article>`;
}

function renderDeviceLists(){
 const dls=dlRows(),hosts=sshRows();
 const dlBox=$('#device-list-downloaders'),hostBox=$('#device-list-hosts');
 if(dlBox){
  dlBox.innerHTML=dls.map(r=>deviceRowHtml(r,r.kind)).join('');
  $('#device-empty-downloaders')?.classList.toggle('hidden',dls.length>0);
 }
 if(hostBox){
  hostBox.innerHTML=hosts.map(r=>deviceRowHtml(r,'ssh')).join('');
  $('#device-empty-hosts')?.classList.toggle('hidden',hosts.length>0);
 }
 syncDraftsFromDom();
 if(typeof renderConnectionHealth==='function')renderConnectionHealth();
 refreshDeviceSpaces();
}

async function refreshDeviceSpaces(){
 const nodes=document.querySelectorAll('[data-device-space]');
 if(!nodes.length||typeof api!=='function')return;
 try{
  const w=await api('widget/summary');
  const map=new Map((w?.clients||[]).map(c=>[String(c.id),c]));
  for(const el of nodes){
   const key=String(el.dataset.deviceSpace||'').replace(/^extra:dl:/,''),client=map.get(key);
   el.textContent=client?.online&&client.free_space!=null?` · 剩余 ${bytes(client.free_space)}`:'';
  }
 }catch{}
}

function syncDraftsFromDom(){
 const card=$('.dev-row.editing');
 if(!card)return;
 const key=card.dataset.deviceKey||'';
 const kind=card.dataset.deviceKind;
 if(kind!=='ssh'){
  const src=extraDlDraft.find(d=>'extra:dl:'+d.id===key);if(!src)return;
  for(const el of card.querySelectorAll('[data-dev-field]')){
   const f=el.dataset.devField;
   src[f]=el.type==='checkbox'?el.checked:el.value.trim();
  }
 }else{
  const src=extraSshDraft.find(h=>'extra:ssh:'+h.id===key);if(!src)return;
  for(const el of card.querySelectorAll('[data-dev-field]')){
   const f=el.dataset.devField;
   src[f]=el.type==='checkbox'?el.checked:f==='port'?Number(el.value||22):el.value.trim();
  }
 }
}

function collectExtraConnections(){
 syncDraftsFromDom();
 return {
  extra_downloaders:extraDlDraft.map(d=>({id:d.id,kind:d.kind,name:d.name||'',enabled:Boolean(d.enabled),url:d.url||'',username:d.username||'',password:d.password||''})),
  extra_ssh_hosts:extraSshDraft.map(h=>({id:h.id,name:h.name||'',enabled:Boolean(h.enabled),host:h.host||'',port:Number(h.port||22),username:h.username||'',password:h.password||'',key:h.key||'',fingerprint:h.fingerprint||'',python:h.python||'auto'})),
 };
}

function commitEditor(key,kind){
 const card=$('.dev-row.editing');if(!card)return;
 const values={};
 for(const el of card.querySelectorAll('[data-dev-field]')){
  const f=el.dataset.devField;
  values[f]=el.type==='checkbox'?el.checked:el.value.trim();
 }
 const isExtraDl=kind!=='ssh'&&key.startsWith('extra:dl:');
 const isExtraSsh=kind==='ssh'&&key.startsWith('extra:ssh:');
 if(isExtraDl){
  const src=extraDlDraft.find(d=>'extra:dl:'+d.id===key);if(src)Object.assign(src,values,{enabled:Boolean(values.enabled)});
 }else if(isExtraSsh){
  const src=extraSshDraft.find(h=>'extra:ssh:'+h.id===key);
  if(src)Object.assign(src,values,{enabled:Boolean(values.enabled),port:Number(values.port||22),python:values.python||'auto'});
 }else if(kind==='ssh'){
  setFormVal('ssh_name',values.name||'');setFormVal('ssh_host',values.host||'');setFormVal('ssh_port',String(Number(values.port||22)));
  setFormVal('ssh_username',values.username||'');setFormVal('ssh_key',values.key||'');setFormVal('ssh_python',values.python||'auto');
  if(values.password)setFormVal('ssh_password',values.password);
 }else{
  const prefix=kind==='transmission'?'transmission_':'qb_';
  setFormVal(prefix+'name',values.name||'');setFormVal(prefix+'url',values.url||'');setFormVal(prefix+'username',values.username||'');
  if(values.password)setFormVal(prefix+'password',values.password);
 }
}
function showDeviceResult(message,ok=true){
 const box=$('#device-live-result');
 if(box){box.classList.remove('hidden');box.textContent=message;box.dataset.state=ok?'ok':'error';}
 toast(message);
}

async function runDeviceSave(key,kind,{afterTest=false}={}){
 if(typeof connectionAction!=='function')return;
 commitEditor(key,kind);
 const primaryKey=key==='qb'?'qb':key==='transmission'?'transmission':key==='nas'?'nas':'';
 deviceEditing=null;
 const extraDlId=key.startsWith('extra:dl:')?key.slice(9):'';
 const extraSshId=key.startsWith('extra:ssh:')?key.slice(10):'';
 try{
  await connectionAction(async()=>{
   if(afterTest){
    if(extraDlId){
     const r=await api('connection/test-extra',{id:extraDlId});
     showDeviceResult(`连接成功：${(extraDlDraft.find(d=>d.id===extraDlId)?.name)||extraDlId}（${r.version}）`);
    }else if(extraSshId){
     const r=await api('ssh/test?host_id='+encodeURIComponent(extraSshId),{});
     showDeviceResult(`SSH 连接成功：${(extraSshDraft.find(h=>h.id===extraSshId)?.name)||extraSshId}（${r.system||r.platform||'OK'}）`);
    }else if(key==='nas'){
     const r=await api('ssh/test',{});
     if(r.fingerprint){setFormVal('ssh_fingerprint',r.fingerprint);if(typeof connectionConfig!=='undefined'&&connectionConfig)connectionConfig.ssh_fingerprint=r.fingerprint;}
     if(typeof checkConnections==='function')await checkConnections(true,'nas');
     showDeviceResult(`SSH 连接成功：${r.hostname||''} · Python ${r.python||''}`);
    }else if(key==='qb'||key==='transmission'){
     if(typeof checkConnections==='function')await checkConnections(true,kind);
     const h=typeof connectionHealth!=='undefined'?connectionHealth?.[kind]:null;
     showDeviceResult(`${kind==='qb'?'qBittorrent':'Transmission'}：${h?.detail||h?.status||'已测试'}`);
    }
   }else{
    if(typeof checkConnections==='function')await checkConnections(true,primaryKey||undefined);
    showDeviceResult('已保存。');
   }
   if(typeof renderDeviceLists==='function')renderDeviceLists();
  },primaryKey);
 }catch(err){
  deviceEditing=key;
  renderDeviceLists();
  showDeviceResult('操作失败：'+(err?.message||err),false);
 }
}

function initExtraConnectionEvents(){
 const pane=document.querySelector('[data-settings-pane="connection"]');
 if(pane){
  pane.addEventListener('click',e=>{
   const add=e.target.closest('[data-add-device]');
   if(add){
    syncDraftsFromDom();
    const kind=add.dataset.addDevice;
    if(kind==='ssh'){
     const id=nextExtraId('nas',extraSshDraft);
     extraSshDraft.push({id,name:'',enabled:true,host:'',port:22,username:'',password:'',key:'',fingerprint:'',python:'auto'});
     deviceEditing='extra:ssh:'+id;
    }else{
     const id=nextExtraId(kind==='transmission'?'tr':'qb',extraDlDraft);
     extraDlDraft.push({id,kind,name:'',enabled:true,url:'',username:'',password:''});
     deviceEditing='extra:dl:'+id;
    }
    renderDeviceLists();
    const editing=document.querySelector('.dev-row.editing');
    editing?.scrollIntoView({block:'nearest',behavior:'smooth'});
    editing?.querySelector('[data-dev-field="name"]')?.focus();
    return;
   }
   const actionBtn=e.target.closest('[data-dev-action]');
   if(actionBtn){
    const action=actionBtn.dataset.devAction,key=actionBtn.dataset.devKey||'';
    const card=actionBtn.closest('.dev-row');
    const kind=card?.dataset.deviceKind||'';
    if(action==='edit'){syncDraftsFromDom();deviceEditing=key;renderDeviceLists();return;}
    if(action==='close'){deviceEditing=null;renderDeviceLists();return;}
    if(action==='save'){runDeviceSave(key,kind,{afterTest:false});return;}
    if(action==='test'){runDeviceSave(key,kind,{afterTest:true});return;}
    if(action==='remove'){
     if(key.startsWith('extra:dl:')){
      syncDraftsFromDom();
      const id=key.slice(9);
      extraDlDraft=extraDlDraft.filter(d=>d.id!==id);
      deviceEditing=null;renderDeviceLists();
      if(typeof connectionAction==='function')connectionAction(async()=>{showDeviceResult('已移除下载器。');});
     }else if(key.startsWith('extra:ssh:')){
      syncDraftsFromDom();
      const id=key.slice(10);
      extraSshDraft=extraSshDraft.filter(h=>h.id!==id);
      deviceEditing=null;renderDeviceLists();
      if(typeof connectionAction==='function')connectionAction(async()=>{showDeviceResult('已移除 SSH 主机。');});
     }else if(typeof removeConnection==='function'){
      deviceEditing=null;removeConnection(key==='transmission'?'transmission':key==='nas'?'nas':'qb');
     }
     return;
    }
    if(action==='promote'){
     syncDraftsFromDom();
     const id=key.slice(10);
     const src=extraSshDraft.find(h=>h.id===id);
     if(src){
      const f=formFields();
      if(f&&f.ssh_enabled)f.ssh_enabled.checked=true;
      setFormVal('ssh_name',src.name||'');setFormVal('ssh_host',src.host||'');setFormVal('ssh_port',String(src.port||22));
      setFormVal('ssh_username',src.username||'');setFormVal('ssh_key',src.key||'');setFormVal('ssh_python',src.python||'auto');
      setFormVal('ssh_fingerprint',src.fingerprint||'');
      if(src.password)setFormVal('ssh_password',src.password);
      extraSshDraft=extraSshDraft.filter(h=>h.id!==id);
      deviceEditing=null;renderDeviceLists();
      if(typeof connectionAction==='function')connectionAction(async()=>{showDeviceResult('已设为主扫描主机。');});
     }
     return;
    }
    if(action==='reset-fp'){
     (async()=>{
      try{
       const res=await api('ssh/reset-fingerprint',{});
       if(res?.connection){setFormVal('ssh_fingerprint','');if(typeof connectionConfig!=='undefined')connectionConfig=res.connection;}
       showDeviceResult('已重置主机指纹，下次连接会重新记录。');
       renderDeviceLists();
      }catch(err){showDeviceResult('重置失败：'+(err?.message||err),false);}
     })();
     return;
    }
   }
  });
  pane.addEventListener('input',()=>syncDraftsFromDom());
  pane.addEventListener('change',()=>syncDraftsFromDom());
 }
 on('#sidebar-instances','click',e=>{
  const openBtn=e.target.closest('[data-instance-open]');
  if(openBtn&&typeof openClientManager==='function'){
   e.preventDefault();
   openClientManager(openBtn.dataset.instanceOpen||'all');
   return;
  }
  const btn=e.target.closest('[data-instance-check]');
  if(btn&&typeof checkConnections==='function'){
   e.preventDefault();
   checkConnections(true,btn.dataset.instanceCheck||'');
  }
 });
}
