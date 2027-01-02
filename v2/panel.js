const el=id=>document.getElementById(id);
if(el('copy')){
  el('copy').onclick=async()=>{
    el('cmd').select();
    try{await navigator.clipboard.writeText(el('cmd').value);el('copy').textContent='已复制'}
    catch{el('copy').textContent='请按 Ctrl+C 复制'}
  };
  if(el('rotate'))el('rotate').onsubmit=()=>confirm('旧命令将失效，已接入节点不受影响。确定轮换？');
}
function compareIPs(text,inventory){
  const seen=new Set(),missing=[],offline=[];
  let duplicates=0,invalid=0;
  const pattern=/(?:^|[^0-9.])((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?![0-9.])/g;
  let match;
  while((match=pattern.exec(text))!==null){
    const ip=match[1];
    if(ip.split('.').some(v=>Number(v)>255||String(Number(v))!==v)){invalid++;continue}
    if(seen.has(ip)){duplicates++;continue}
    seen.add(ip);
    if(inventory[ip]===undefined)missing.push(ip);
    else if(!inventory[ip])offline.push(ip);
  }
  return {total:seen.size,duplicates,invalid,missing,offline};
}
if(el('compare')){
  const batch=el('batch'),button=el('compare'),result=el('result'),answers=el('answers');
  batch.oninput=()=>{answers.hidden=true;result.textContent=''};
  el('clearBatch').onclick=()=>{batch.value='';batch.oninput();batch.focus()};
  button.onclick=async()=>{
    answers.hidden=true;
    if(!batch.value.trim()){result.textContent='请先粘贴 IP 地址。';batch.focus();return}
    const clear=el('clearBatch');
    button.disabled=clear.disabled=batch.readOnly=true;
    button.textContent='核对中…';result.textContent='正在获取节点列表…';
    const controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),12000);
    try{
      const res=await fetch('/inventory',{cache:'no-store',signal:controller.signal});
      if(res.status===401){result.textContent='登录已过期，请重新登录后核对。';return}
      if(!res.ok){result.textContent='节点列表请求失败，HTTP '+res.status;return}
      const inventory=await res.json();
      if(!inventory||Array.isArray(inventory)||typeof inventory!=='object')throw Error();
      const {total,duplicates,invalid,missing,offline}=compareIPs(batch.value,inventory);
      result.textContent='有效去重 '+total+' · 已对接 '+(total-missing.length)+'（失联 '+offline.length+'） · 未对接 '+missing.length+' · 重复 '+duplicates+' 次 · 无效地址 '+invalid;
      if(!total){result.textContent+=' · 请粘贴有效 IPv4';return}
      for(const [key,ips] of Object.entries({missing,offline})){
        el(key).value=ips.join('\n');
        el('copy-'+key).disabled=!ips.length;
      }
      answers.hidden=false;
    }catch(err){result.textContent=err.name==='AbortError'?'请求超时，请重试。':'节点列表读取失败，请检查管理端和反代。'}
    finally{clearTimeout(timeout);button.disabled=clear.disabled=batch.readOnly=false;button.textContent='开始核对'}
  };
  for(const key of ['missing','offline']){
    el('copy-'+key).onclick=async()=>{
      const field=el(key);
      field.select();
      try{await navigator.clipboard.writeText(field.value);el('copy-'+key).textContent='已复制'}
      catch{el('copy-'+key).textContent='已选中，请手动复制'}
      setTimeout(()=>{el('copy-'+key).textContent=key==='missing'?'复制未对接 IP':'复制已对接但失联 IP'},1600);
    };
  }
  result.textContent='';
  button.disabled=el('clearBatch').disabled=false;
}
if(el('rows')){
  let page=1,seq=0,selected='',domains=[],logSeq=0,cursor=0;
  const folded=new Set();
  function renderTabs(data){
    domains=data.domains;
    const tabs=el('dnsTabs'),offset=tabs.scrollLeft;
    tabs.replaceChildren();
    for(const g of [{sub:'',live:data.live,target:data.limit},...domains]){
      const btn=document.createElement('button'),detail=document.createElement('small');
      btn.type='button';btn.textContent=g.sub||'全部域名';btn.title=g.host||'查看全部节点';
      btn.setAttribute('aria-pressed',String(g.sub===selected));
      detail.textContent=(g.paused?'已暂停':'已解析 '+g.live+' / '+g.target)+(g.sub?' · NY 运行 '+g.running:'')+
        (g.adding?' · 加入中 '+g.adding:'')+(g.removing?' · 退出中 '+g.removing:'')+(g.errors?' · 异常 '+g.errors:'');
      btn.append(detail);tabs.append(btn);
      btn.onclick=()=>{selected=g.sub;page=1;el('tab').value='';el('q').value='';folded.clear();refresh()};
    }
    tabs.scrollLeft=offset;
  }
  async function historyPage(before=0){
    const id=++logSeq;
    el('logMore').disabled=true;
    el('logHint').textContent='正在读取…';
    try{
      const res=await fetch('/dns-log?'+new URLSearchParams({before,group:el('logGroup').value,action:el('logAction').value,q:el('logQ').value}));
      if(!res.ok)throw Error();
      const data=await res.json();
      if(id!==logSeq)return;
      const body=el('dnsEntries');body.replaceChildren();
      for(const r of data.rows){
        const tr=body.insertRow();
        for(const v of [r.time,r.host,'#'+r.node,r.ip,r.line])cell(tr,v);
        cell(tr,r.event,r.event==='加入解析'?'green':r.event==='更新解析'?'muted':'orange');cell(tr,r.reason);
        cursor=r.seq;
      }
      body.parentElement.parentElement.scrollTop=0;
      el('logHint').textContent=data.rows.length?'本页 '+data.rows.length+' 条 · 按确认时间倒序':'暂无匹配记录，日志从升级后开始。';
      el('logMore').disabled=!data.more;
    }catch{if(id===logSeq)el('logHint').textContent='日志读取失败，请刷新重试。'}
  }
  el('dnsLogOpen').onclick=()=>{
    el('logGroup').replaceChildren(new Option('全部域名',''),...domains.map(g=>new Option(g.sub,g.sub)));
    el('logGroup').value=selected;el('logQ').value=el('q').value;el('logAction').value='';
    el('dnsHistory').showModal();historyPage();
  };
  el('dnsClose').onclick=()=>el('dnsHistory').close();
  el('dnsQuery').onsubmit=e=>{e.preventDefault();historyPage()};
  el('logGroup').onchange=el('logAction').onchange=el('logNew').onclick=()=>historyPage();
  el('logMore').onclick=()=>historyPage(cursor);
  const gb=v=>v==null?'—':v.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})+' GB';
  const capacity=v=>v>=1000?(v/1000).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})+' TB':gb(v);
  const ago=t=>t<60?t+' 秒前':t<3600?Math.floor(t/60)+' 分钟前':t<86400?Math.floor(t/3600)+' 小时前':Math.floor(t/86400)+' 天前';
  function cell(tr,text,cls){
    const td=tr.insertCell(),span=document.createElement('span');
    span.textContent=text;
    if(cls)span.className='pill '+cls;
    td.append(span);return td
  }
  function tick(){
    for(const span of document.querySelectorAll('[data-shutdown]')){
      const left=Math.ceil((Number(span.dataset.shutdown)-Date.now())/1000);
      const pad=n=>String(n).padStart(2,'0');
      span.textContent=left>0?'预计关机 '+[Math.floor(left/3600),Math.floor(left/60)%60,left%60].map(pad).join(':'):'预计已到时';
    }
    for(const span of document.querySelectorAll('[data-ny-end]')){
      const left=Math.ceil((Number(span.dataset.nyEnd)-Date.now())/1000);
      span.textContent=left>0?'过渡中 '+Math.floor(left/60)+':'+String(left%60).padStart(2,'0'):'等待 NY 停止确认';
    }
  }
  setInterval(tick,1000);
  async function refresh(){
    const id=++seq;
    try{
      const res=await fetch('/data?'+new URLSearchParams({page,q:el('q').value,tab:el('tab').value,group:selected}));
      if(res.status===401){location.reload();return}
      if(!res.ok)throw Error();
      const data=await res.json();
      if(id!==seq)return;
      const previous=el('rows'),scrollBox=previous.closest('.scroll');
      const top=window.scrollY,left=scrollBox.scrollLeft;
      const anchor=top>0 && [...previous.querySelectorAll('tr[data-node]:not([hidden])')].find(row=>{
        const rect=row.getBoundingClientRect();
        return rect.top>=0 && rect.top<window.innerHeight;
      });
      const anchorTop=anchor && anchor.getBoundingClientRect().top;
      page=data.page;
      const usage=el('carrierUsage'),groups=Object.entries(data.carrier_gb||{});
      usage.hidden=!groups.length;
      usage.replaceChildren();
      if(groups.length)usage.append('近 1 小时');
      const peak=Math.max(0,...groups.map(([,v])=>v));
      for(const [name,value] of groups){
        const item=document.createElement('span'),total=document.createElement('b');
        total.textContent=value.toFixed(2)+' GB';
        item.append(name+' ',total);
        if(peak && value===peak)item.className='fast';
        usage.append(item);
      }
      el('total').textContent=data.online+' / '+data.total;
      el('live').textContent=data.live+' / '+data.limit;
      el('waiting').textContent=data.waiting;
      el('used').textContent=capacity(data.used);
      el('used').title=gb(data.used);
      el('usable').textContent=data.usable;
      el('quota').textContent=capacity(data.traffic.quota);
      el('remaining').textContent=capacity(data.remaining);
      el('remaining').title=gb(data.remaining);
      const t=data.traffic;
      if(t && el('dailyToday')){
        el('dailyToday').textContent=capacity(t.today);
        el('dailyRate').textContent=capacity(t.rate);
        el('dailyNeed').textContent=capacity(t.need);
        el('basis').textContent=t.rate==null?'采样 '+t.coverage+'/24 时段':t.count<7?'分时初估 · 不足一周':'按星期和时段预测';
        const short=t.gap>0;
        el('balanceLabel').textContent=short?'预计缺口':'预计结余';
        el('balance').classList.toggle('short',short);
        el('balance').textContent=t.gap==null?'—':capacity(Math.abs(t.gap));
        const plan=t.plan;
        el('purchase').textContent=!plan?'补机计划 · 等待分时数据':!plan.count?'本月预计无需补机':
          '本月预计补 '+plan.count+' 台 · 首批 '+plan.batches[0][0]+' 购买 '+plan.batches[0][1]+' 台'+
          (plan.urgent?' · 预计 2 小时内额度不足':'');
        el('orders').hidden=!plan?.count;
        el('utilization').textContent=plan?.count?'新增机器预计用量：本月 '+capacity(plan.used)+' · 次月 '+capacity(plan.next_used)+
          ' · 两月未用 '+capacity(plan.unused)+' · 利用率 '+plan.percent.toFixed(1)+'%':'';
        el('batches').replaceChildren(...(plan?.batches||[]).map(([when,qty])=>{
          const row=document.createElement('span');
          row.textContent=when+' · '+qty+' 台';
          return row;
        }));
        el('loss').textContent=(t.loss==null?'数据积累中，暂无法估算到期损耗。':'预计到期未用 '+capacity(t.loss)+' · 有效余额 '+capacity(Math.max(0,t.remaining-t.loss)));
        el('renew').textContent=capacity(t.renew_quota);
        el('machines').textContent='理论额度 · '+t.renew+' 台可重置，含待恢复 '+t.pending+' 台';
        el('afterExpiry').textContent=(t.next_loss==null?'扣除到期损耗后可用量待估算':'扣除到期损耗后预计可用 '+capacity(Math.max(0,t.renew_quota-t.next_loss)))+(t.unknown?' · 另有 '+t.unknown+' 台到期未知未计入':'');
        const history=el('historyDays');
        const expanded=new Set([...history.querySelectorAll('details[open]')].map(x=>x.dataset.day));
        history.replaceChildren(...t.days.map(([day,value,full,kind,hours])=>{
          const item=document.createElement('details'),label=document.createElement('summary');
          item.dataset.day=day;
          item.open=expanded.has(day);
          const valid=(hours||[]).filter(x=>x[2]);
          const peak=valid.reduce((a,b)=>!a||b[1]>a[1]?b:a,null);
          label.textContent=day+' '+kind+'　'+gb(value)+(full?'':' · 部分时段')+
            (peak?' · 已记录峰值 '+peak[0]+':00 '+gb(peak[1]):'');
          const grid=document.createElement('div');
          for(const [hour,amount,ok] of hours||[]){
            const cell=document.createElement('span');
            cell.textContent=String(hour).padStart(2,'0')+':00  '+gb(amount)+(ok?'':' (部分)');
            grid.append(cell);
          }
          if(!hours?.length)grid.textContent='仅有每日汇总';
          item.append(label,grid);
          return item;
        }));
      }
      el('summary').textContent=data.cycle+' · 北京时间 · 每 15 秒刷新';
      el('health').textContent=data.message+(data.checked?' · '+ago(data.now-data.checked):'');
      el('health').className=data.message==='巡检运行中'&&data.now-data.checked<150?'green':'orange';
      const rows=previous.cloneNode(false);
      if(!data.rows.length)cell(rows.insertRow(),'没有匹配的节点，请检查筛选或前往「接入节点」。').colSpan=12;
      renderTabs(data);
      const sections=new Map();
      for(const r of data.rows){
        const key=!r.online?'offline':r.state==='removing'||r.exited||r.ny_until>0?'exit':
          r.state==='waiting'?'pool':'domain:'+r.group;
        if(!sections.has(key))sections.set(key,[]);
        sections.get(key).push(r);
      }
      const rank=k=>k==='exit'?0:k==='pool'?2:k==='offline'?3:1;
      for(const [key,list] of [...sections].sort((a,b)=>rank(a[0])-rank(b[0]))){
        const head=rows.insertRow(),td=head.insertCell(),btn=document.createElement('button');
        const group=domains.find(g=>'domain:'+g.sub===key);
        const title=group?.host||({exit:'退出与倒计时',pool:'候补与待处理',offline:'失联节点'})[key]||list[0].group;
        head.className='dnsBand '+(key==='exit'?'exit':group?'':'other');td.colSpan=12;
        btn.type='button';td.append(btn);
        const children=[];
        function toggle(){
          const closed=folded.has(key);
          btn.setAttribute('aria-expanded',String(!closed));
          btn.textContent=(closed?'▸  ':'▾  ')+title+'   ·   本页 '+list.length+' 台';
          for(const tr of children)tr.hidden=closed;
        }
        btn.onclick=()=>{if(folded.has(key))folded.delete(key);else folded.add(key);toggle()};
        for(const r of list){
        const tr=rows.insertRow();tr.dataset.node=r.id;children.push(tr);
        const node=cell(tr,'#'+r.id);cell(tr,r.ip);
        if(r.ecs){
          const cloud=document.createElement('small');
          cloud.className='dnsLabel';cloud.textContent='阿里云';cloud.title=r.ecs;node.append(cloud);
        }
        const net=r.net==='bad'?'bad':r.online?r.net:'unknown';
        cell(tr,net==='bad'?'异常':net==='ok'?'正常':'未知',net==='bad'?'red':net==='ok'?'green':'orange');
        cell(tr,r.online?'在线':'失联',r.online?'green':'red');
        const used=cell(tr,gb(r.used));
        used.title='退解析 '+r.exit_gb+' GB · 硬关机 '+r.hard+' GB';
        if(r.used!=null){
          const track=document.createElement('div'),bar=document.createElement('i');
          track.className='track '+(r.used>=r.hard?'red':r.exited?'orange':'green');
          bar.style.width=Math.min(100,r.used*100/r.hard)+'%';track.append(bar);used.append(track)
        }
        cell(tr,gb(r.left));
        cell(tr,r.phase,r.phase==='已解析'?'green':r.phase.includes('异常')?'red':['候补','未解析'].includes(r.phase)?'muted':'orange').title=r.note;
        const line=cell(tr,r.carrier);
        if(!group && r.group){
          const label=document.createElement('small');
          label.className='dnsLabel';label.textContent=label.title=r.group;line.append(label)
        }
        if(r.online && r.exited){
          const td=cell(tr,'关机时间未知','orange');
          td.title='NY：'+r.ny+' · 按管理端首次收到达标心跳估算，'+r.hard+' GB 提前关机';
          if(r.shutdown_at!=null)td.firstChild.dataset.shutdown=Date.now()+(r.shutdown_at-data.now)*1000;
        }else if(r.online && r.ny_until>0){
          cell(tr,'','orange').firstChild.dataset.nyEnd=Date.now()+(r.ny_until-data.now)*1000;
        }else cell(tr,r.online?r.ny:'—',!r.online?'muted':r.ny==='运行中'?'green':r.ny==='异常'?'red':'muted');
        cell(tr,!r.online||r.bbr==null?'—':r.bbr?'已开启':'未开启');
        cell(tr,r.expires);
        cell(tr,r.age>=data.now?'从未上报':ago(r.age));
      }
        toggle();
      }
      previous.replaceWith(rows);
      tick();
      el('count').textContent='共 '+data.count+' 台 · 第 '+page+' / '+data.pages+' 页';
      el('prev').disabled=page<=1;el('next').disabled=page>=data.pages;
      scrollBox.scrollLeft=left;
      const same=anchor && rows.querySelector('tr[data-node="'+anchor.dataset.node+'"]:not([hidden])');
      const shift=same?same.getBoundingClientRect().top-anchorTop:0;
      const target=top+(Math.abs(shift)<=150?shift:0);
      if(Math.abs(window.scrollY-target)>0.5)window.scrollTo({top:target,behavior:'instant'});
    }catch{el('health').textContent='刷新失败 · 当前数据可能过期';el('health').className='red'}
  }
  el('prev').onclick=()=>{page--;refresh()};
  el('next').onclick=()=>{page++;refresh()};
  el('search').onsubmit=e=>{e.preventDefault();page=1;refresh()};
  el('tab').onchange=()=>{page=1;refresh()};

  el('refresh').onclick=refresh;
  refresh();setInterval(refresh,15000);
}

if(el('monthOpen')){
  const box=el('monthBox');
  el('monthOpen').onclick=()=>box.showModal();
  if(el('reviewed'))box.showModal();
  const form=el('reviewForm');
  const tabs=box.querySelectorAll('[data-month-tab]'),query=el('monthQuery'),status=el('monthStatus');
  const picks=[...form.querySelectorAll('input[name=pick]:enabled')];
  const suspect=x=>x.dataset.status==='疑似';
  const lists=[el('monthQueue'),el('monthHistory')];
  let log=false;
  function update(){
    const list=picks.filter(x=>x.checked),invalid=!list.length||list.length>100;
    el('picked').textContent='已选 '+list.length+' / 100 台';
    form.querySelector('[value=approve-stops]').disabled=invalid||!list.every(suspect);
    form.querySelector('[value=exclude-stops]').disabled=invalid;
  }
  function filter(){
    const q=query.value.trim().toLowerCase(),mode=log?'log':status.value;
    for(const tab of tabs)tab.setAttribute('aria-pressed',String(tab.dataset.monthTab===mode));
    status.hidden=log;form.hidden=log;lists[1].hidden=!log;
    const table=lists[Number(log)];
    let count=0;
    for(const row of table.querySelectorAll('tbody tr')){
      row.hidden=(!log && mode!=='all' && row.dataset.state!==mode)||!row.textContent.toLowerCase().includes(q);
      if(!row.hidden)count++;
    }
    table.scrollTop=0;
    for(const x of picks)x.checked=false;
    el('monthCount').textContent=(log?'最近 30 条 · 北京时间':'恢复名单')+' · 匹配 '+count+' 条';
    el('monthEmpty').hidden=count>0;
    el('pickSuspects').disabled=!picks.some(x=>suspect(x)&&!x.closest('tr').hidden);
    update();
  }
  for(const tab of tabs)tab.onclick=()=>{
    log=tab.dataset.monthTab==='log';
    status.value=log?'all':tab.dataset.monthTab;
    query.value='';filter();
  };
  query.oninput=status.onchange=filter;
  el('pickSuspects').onclick=()=>{
    let count=0;
    for(const x of picks)x.checked=!x.closest('tr').hidden&&suspect(x)&&count++<100;
    update();
  };
  form.onchange=update;
  form.onreset=()=>setTimeout(update,0);
  form.onsubmit=e=>{
    const count=picks.filter(x=>x.checked).length;
    if(!e.submitter||!count||count>100||!confirm('确认'+e.submitter.textContent+'（'+count+' 台）？本次不会立即开机。'))e.preventDefault();
  };
  box.onclose=()=>{log=false;query.value='';status.value='all';filter()};
  filter();
  el('monthClose').onclick=()=>box.close();
}
if(el('ipOpen')){
  const box=el('ipBox');
  el('ipOpen').onclick=()=>box.showModal();
  el('ipClose').onclick=()=>box.close();
  const confirmBox=el('ipReview'),form=confirmBox.querySelector('form');
  const tabs=box.querySelectorAll('[data-ip-tab]');
  let mode='all';
  function filter(){
    const log=mode==='log',q=el('ipLookup').value.trim().toLowerCase();
    el('ipQueue').hidden=log;el('ipRecords').hidden=!log;
    for(const tab of tabs)tab.setAttribute('aria-pressed',String(tab.dataset.ipTab===mode));
    let count=0;
    for(const row of el(log?'ipRecords':'ipQueue').querySelectorAll('tbody tr')){
      row.hidden=(!log && mode!=='all' && row.dataset.status!==mode) || !row.textContent.toLowerCase().includes(q);
      if(!row.hidden)count++;
    }
    el('ipEmpty').hidden=count>0;
    el('ipCaption').textContent=(log?'最近 20 条 · 北京时间':'节点名单')+' · 匹配 '+count+' 条';
  }
  for(const tab of tabs)tab.onclick=()=>{mode=tab.dataset.ipTab;filter()};
  el('ipLookup').oninput=filter;
  for(const btn of box.querySelectorAll('[data-ip-action]'))btn.onclick=()=>{
    const row=btn.closest('tr').dataset,unlock=btn.dataset.ipAction==='unlock-ip';
    form.reset();
    for(const name of ['instance','node','old','stamp'])form.elements.namedItem(name).value=row[name]||'';
    el('ipReviewTitle').textContent=btn.textContent+' · #'+row.node;
    el('ipReviewTarget').textContent=row.old+' · '+row.instance;
    el('ipReviewWarning').textContent=unlock?'两次核对旧 IP 未变不能证明任务失败。解锁后可再次自动换址，不会立即提交或解除 403 暂停。':'旧 IP 将被释放，现有连接可能中断。此操作仅提交一次。';
    el('ipReviewCheck').textContent=unlock?'已核实上次换址失败，平台无进行中任务':'确认释放当前公网 IP，且平台无进行中任务';
    el('ipReviewSubmit').value=btn.dataset.ipAction;
    el('ipReviewSubmit').textContent=unlock?'确认解锁':'确认更换';
    confirmBox.showModal();
  };
  el('ipReviewCancel').onclick=()=>confirmBox.close();
  box.onclose=()=>{
    box.querySelectorAll('form').forEach(f=>f.reset());
    box.querySelectorAll('details').forEach(d=>d.open=false);
    el('ipLookup').value='';mode='all';filter();
  };
  filter();
}
if(el('linkOpen')){
  el('linkOpen').onclick=()=>el('linkBox').showModal();
  el('linkClose').onclick=()=>el('linkBox').close();
}
if(el('accountOpen')){
  const box=el('accountBox');
  el('accountOpen').onclick=()=>box.showModal();
  el('accountClose').onclick=()=>box.close();
  box.onclose=()=>box.querySelector('form').reset();
}
if(el('syncBusy'))setTimeout(()=>location.reload(),5000);
if(el('findInstance')){
  const search=el('findInstance'),pager=el('instancePager'),body=el('instances');
  const rows=Array.from(body.rows),power=el('powerFilter'),probe=el('probeFilter'),expiry=el('expiryFilter'),sort=el('sortInstances');
  const cards=el('fleetStats').querySelectorAll('button'),copy=el('copyFiltered'),notice=el('copyInfo'),hint=notice.textContent;
  const presets={total:['','',''],running:['running','',''],stopped:['stopped','',''],soon:['','','soon'],missing:['running','missing',''],offline:['running','offline','']};
  let page=1,all=false,matches=[],ips=[];
  try{
    const prev=JSON.parse(sessionStorage.getItem('cdt.reseller.view'));
    sessionStorage.removeItem('cdt.reseller.view');
    if(prev&&Date.now()-prev.time<60000){
      [power.value,probe.value,expiry.value,sort.value,page,all]=prev.values;
    }
  }catch{}
  const modal=el('instanceConfirm'),op=modal.querySelector('form');
  body.addEventListener('change',e=>{
    const select=e.target;
    if(!select.matches('.instanceAction')||!select.value)return;
    const cells=select.closest('tr').cells,action=select.value;
    el('operationTitle').textContent='确认'+select.selectedOptions[0].textContent;
    select.selectedIndex=0;
    const key=cells[0].textContent,ip=cells[1].textContent;
    op.elements.namedItem('instance').value=key;
    op.elements.namedItem('old').value=ip==='—'?'':ip;
    op.elements.namedItem('node').value=select.dataset.node;
    op.elements.namedItem('action').value=action;
    el('operationInfo').textContent=key+' · '+ip;
    el('operationRisk').textContent={'power-on':'开机可能产生费用，流量保护仍生效。','power-off':'关机会中断服务。请先确认已停止业务。','change-ip':'旧 IP 将被释放，连接可能中断。请确认无进行中的换址任务。'}[action];
    modal.showModal();
  });
  el('operationCancel').onclick=()=>modal.close();
  op.onsubmit=e=>{if(op.dataset.sent)e.preventDefault();else op.dataset.sent='1'};
  function filterInstances(){
    const q=search.value.trim().toLowerCase();
    for(const btn of cards)btn.setAttribute('aria-pressed',String(!q&&presets[btn.dataset.mode].join()===[power.value,probe.value,expiry.value].join()));
    matches=rows.filter(r=>(!power.value||power.value===r.dataset.power)&&(!probe.value||probe.value===r.dataset.probe)&&
      (!expiry.value||expiry.value===r.dataset.expiry)&&(!q||[0,1,3].some(i=>r.cells[i].textContent.toLowerCase().includes(q))));
    if(sort.value){
      const col=['old','new'].includes(sort.value)?4:5,dir=['latest','new'].includes(sort.value)?-1:1;
      matches.sort((a,b)=>{
        const x=a.cells[col].textContent,y=b.cells[col].textContent;
        return x===y?0:x==='—'?1:y==='—'?-1:dir*x.localeCompare(y);
      });
    }
    ips=[...new Set(matches.map(r=>r.cells[1].textContent).filter(ip=>ip!=='—'))];
    notice.textContent=hint;
    copy.disabled=!ips.length;
    copy.textContent='复制筛选 IP ('+ips.length+')';
    renderInstances();
  }
  function renderInstances(){
    const count=matches.length,pages=Math.max(1,Math.ceil(count/20));
    page=Math.min(page,pages);
    const visible=all?matches:matches.slice((page-1)*20,page*20);
    for(const row of visible)row.hidden=false;
    body.replaceChildren(...visible);
    const info=document.createElement('small');
    info.textContent=count?'共 '+count+' 台'+(all?'':' · 第 '+page+' / '+pages+' 页'):'没有匹配的实例';
    pager.replaceChildren(info);
    function button(label,target,disabled=false){
      const btn=document.createElement('button');
      btn.type='button';btn.textContent=label;btn.disabled=disabled;
      btn.onclick=()=>{
        if(target===null)all=!all;
        else page=target;
        renderInstances();
        search.scrollIntoView({block:'center'});
      };
      pager.append(btn);
      return btn;
    }
    if(!all){
      button('上一页',page-1,page===1);
      let last=0;
      for(let i=1;i<=pages;i++){
        if(i!==1 && i!==pages && Math.abs(page-i)>1 && !(page===1&&i===3) && !(page===pages&&i===pages-2))continue;
        if(i-last>1)pager.append(' … ');
        const btn=button(String(i),i);
        if(i===page)btn.setAttribute('aria-current','page');
        last=i;
      }
      button('下一页',page+1,page===pages);
    }
    if(count>20)button(all?'恢复分页':'显示全部 ('+count+')',null).className='allRows';
  }
  function resetPage(){page=1;all=false;filterInstances()}
  function preset(mode){
    [power.value,probe.value,expiry.value]=presets[mode];
    search.value='';sort.value=mode==='soon'?'end':'';
    resetPage();
  }
  for(const btn of cards)btn.onclick=()=>preset(btn.dataset.mode);
  el('resetInstances').onclick=()=>preset('total');
  search.oninput=resetPage;
  for(const select of [power,probe,expiry,sort])select.onchange=resetPage;
  copy.onclick=async()=>{
    const list=ips;
    try{await navigator.clipboard.writeText(list.join('\n'));notice.textContent='已复制全部匹配页的 '+list.length+' 个公网 IP（已去重）'}
    catch{notice.textContent='复制失败，请检查浏览器剪贴板权限。'}
  };
  filterInstances();
  if(el('autoSync')&&!el('syncBusy'))setInterval(()=>{
    if(document.hidden||modal.open||el('accountBox').open||el('ipBox')?.open||el('monthBox')?.open||search.value)return;
    try{sessionStorage.setItem('cdt.reseller.view',JSON.stringify({time:Date.now(),values:[power.value,probe.value,expiry.value,sort.value,page,all]}))}catch{return}
    location.reload();
  },300000);
}

for(const form of document.querySelectorAll('.dnsForm')){
  const mode=form.elements.split;
  mode.onchange=()=>{
    form.querySelector('[data-normal]').hidden=mode.value==='1';
    form.querySelector('[data-split]').hidden=mode.value!=='1';
  };
  mode.onchange();
  form.onsubmit=e=>{
    const action=e.submitter?.value;
    if(['pause','delete'].includes(action) && !confirm('确认'+e.submitter.textContent+'：'+form.elements.sub.value+'？'))e.preventDefault();
  };
}

if(el('guardOpen')){
  const guard=el('guardBox');
  el('guardOpen').onclick=()=>guard.showModal();
  el('guardClose').onclick=el('guardCancel').onclick=()=>guard.close();
  guard.onclose=()=>guard.querySelector('form').reset();
}

if(el('cloudTabs')){
  const root=el('cloud'),jobsBox=el('jobsBox');
  function bindList(prefix,name,size){
    const table=root.querySelector('[data-list="'+name+'"]'),search=el(prefix+'Search');
    const prev=el(prefix+'Prev'),next=el(prefix+'Next'),empty=el(prefix+'Empty');
    let page=1;
    function render(){
      const words=search.value.trim().toLowerCase();
      const rows=Array.from(table.tBodies[0].rows);
      const hits=rows.filter(row=>{
        const cells=Array.from(row.cells);
        if(name==='accounts')cells.pop();
        return !words||cells.some(cell=>cell.textContent.toLowerCase().includes(words));
      });
      const total=Math.max(1,Math.ceil(hits.length/size));
      page=Math.min(page,total);
      rows.forEach(row=>row.hidden=true);
      hits.slice((page-1)*size,page*size).forEach(row=>row.hidden=false);
      empty.hidden=!!hits.length;
      empty.textContent=words?'没有匹配的记录':'还没有账号，点击右上角添加账号。';
      el(prefix+'Count').textContent='共 '+hits.length+' 条 · 第 '+page+' / '+total+' 页';
      prev.disabled=page===1;
      next.disabled=page===total;
    }
    search.oninput=()=>{page=1;render();};
    prev.onclick=()=>{page--;render();};
    next.onclick=()=>{page++;render();};
    return render;
  }
  el('cloudSearch').placeholder='搜索账号、UID、实例 ID 或 IP';
  bindList('cloud','accounts',20)();
  const jobsSearch=el('jobsSearch'),jobsRows=el('jobsRows'),jobsEmpty=el('jobsEmpty');
  const jobTags={ok:'成功',fail:'失败',partial:'部分失败',busy:'进行中',verify:'待核对'};
  let logTab='task',logPage=1,logRequest,logSearchTimer;
  function renderLogRow(row){
    const tr=document.createElement('tr');
    const cell=text=>{const td=tr.insertCell();td.textContent=text;return td;};
    const [day,time]=row.stamp?.split(' ')||[];
    const stamp=cell(day||'—');
    if(time){
      const clock=document.createElement('small');
      clock.textContent=time;
      stamp.append(clock);
    }
    cell(row.uid||'—');
    const op=cell(row.action);
    if(row.source){
      const source=document.createElement('small');
      source.textContent=row.source;
      op.append(source);
    }
    cell(row.egress?row.egress.split(',').join(' / '):'—');
    const status=cell(''),tag=document.createElement('span');
    status.className='jobState';
    tag.className=row.state;
    tag.textContent=jobTags[row.state]||'待核对';
    status.append(tag);
    const result=cell(row.detail||'—');
    if(row.detail?.length>90){
      const details=document.createElement('details'),summary=document.createElement('summary'),body=document.createElement('p');
      summary.textContent=row.detail.slice(0,56)+'…';
      body.textContent=row.detail;
      details.append(summary,body);
      result.replaceChildren(details);
    }
    return tr;
  }
  async function refreshLogs(){
    logRequest?.abort();
    const request=new AbortController();
    logRequest=request;
    const button=el('jobsRefresh');
    button.disabled=true;
    el('jobsError').textContent='';
    try{
      const query=new URLSearchParams({tab:logTab,page:logPage,q:jobsSearch.value.trim()});
      const res=await fetch('/aliyun/logs?'+query,{cache:'no-store',signal:request.signal});
      if(!res.ok)throw Error();
      const data=await res.json();
      if(logRequest!==request)return;
      logPage=data.page;
      jobsRows.replaceChildren(...data.rows.map(renderLogRow));
      jobsRows.closest('.scroll').scrollTop=0;
      jobsEmpty.hidden=!!data.rows.length;
      jobsEmpty.textContent=jobsSearch.value.trim()?'没有匹配的记录':'暂无记录';
      el('jobsCount').textContent='共 '+data.total+' 条 · 第 '+data.page+' / '+data.pages+' 页';
      el('jobsPrev').disabled=data.page<=1;
      el('jobsNext').disabled=data.page>=data.pages;
    }catch{
      if(!request.signal.aborted)el('jobsError').textContent='日志刷新失败，请检查网络或登录状态。';
    }finally{
      if(logRequest===request)button.disabled=false;
    }
  }
  function selectLog(tab){
    logTab=tab;
    logPage=1;
    jobsRows.replaceChildren();
    jobsEmpty.hidden=true;
    el('jobsCount').textContent='正在加载…';
    el('jobsPrev').disabled=el('jobsNext').disabled=true;
    for(const b of jobsBox.querySelectorAll('[data-cloud-log-tab]')){
      b.setAttribute('aria-pressed',b.dataset.cloudLogTab===tab?'true':'false');
    }
    refreshLogs();
  }
  function showLogs(search=''){
    jobsSearch.value=search;
    jobsBox.showModal();
    selectLog('task');
  }
  el('jobsOpen').onclick=()=>showLogs();
  el('cloudSyncLogs').onclick=()=>{
    el('cloudAccountSync').close();
    showLogs('自动同步');
  };
  jobsBox.querySelectorAll('[data-cloud-log-tab]').forEach(b=>b.onclick=()=>selectLog(b.dataset.cloudLogTab));
  jobsSearch.oninput=()=>{
    clearTimeout(logSearchTimer);
    logSearchTimer=setTimeout(()=>{logPage=1;refreshLogs();},180);
  };
  el('jobsRefresh').onclick=refreshLogs;
  el('jobsPrev').onclick=()=>{logPage--;refreshLogs();};
  el('jobsNext').onclick=()=>{logPage++;refreshLogs();};
  jobsBox.addEventListener('close',()=>{
    logRequest?.abort();
    clearTimeout(logSearchTimer);
    if(location.hash==='#jobs')history.replaceState(null,'',location.pathname+location.search);
  });
  const cloudIpBox=el('cloudIpBox'),ipSearch=el('cloudIpSearch');
  let ipView='manual';
  function renderCloudIp(){
    const query=ipSearch.value.trim().toLowerCase();
    const logs=ipView==='logs';
    const candidate=el('cloudIpCandidates'),history=el('cloudIpLogs');
    candidate.hidden=logs;
    history.hidden=!logs;
    let matches=0;
    for(const row of (logs?history:candidate).tBodies[0].rows){
      row.hidden=(!logs&&row.dataset[ipView]!=='1')||!row.textContent.toLowerCase().includes(query);
      if(!row.hidden)matches++;
    }
    for(const b of cloudIpBox.querySelectorAll('[data-ip-view]')){
      b.setAttribute('aria-pressed',b.dataset.ipView===ipView?'true':'false');
    }
    el('cloudIpCount').textContent=matches?'匹配 '+matches+' 条':'没有匹配的记录';
    el('cloudIpRefresh').href='/?view=aliyun'+(logs?'#cloud-ip-log':'#cloud-ip');
  }
  function openCloudIp(view='manual'){
    ipView=view;
    ipSearch.value='';
    cloudIpBox.showModal();
    renderCloudIp();
  }
  el('cloudIpOpen').onclick=()=>openCloudIp();
  el('cloudIpRefresh').onclick=e=>{
    e.preventDefault();
    history.replaceState(null,'',e.currentTarget.href);
    location.reload();
  };
  ipSearch.oninput=renderCloudIp;
  cloudIpBox.querySelectorAll('[data-ip-view]').forEach(b=>b.onclick=()=>{
    ipView=b.dataset.ipView;
    renderCloudIp();
  });
  cloudIpBox.addEventListener('submit',e=>{
    if(e.target.classList.contains('cloud-ip-unlock')&&!confirm('本次换址未提交。确认解除重试锁？'))e.preventDefault();
  });
  cloudIpBox.addEventListener('close',()=>{
    if(location.hash.startsWith('#cloud-ip'))history.replaceState(null,'',location.pathname+location.search);
  });
  const openCloud=(id,row)=>{
    const box=el(id);
    box.querySelector('form').reset();
    if(row){
      box.querySelector('[name=uid]').value=row.dataset.uid;
      box.querySelector('small').textContent=row.cells[0].querySelector('b').textContent+' · UID '+row.dataset.uid;
    }
    box.showModal();
    if(id==='cloudProxy')refreshProxyStatus();
  };
  root.addEventListener('change',e=>{
    const menu=e.target;
    if(!menu.matches('.cloud-choice')||!menu.value)return;
    const action=menu.value;
    menu.selectedIndex=0;
    if(action==='sync'||action==='quota'){
      menu.form.elements.namedItem('action').value=action;
      menu.form.requestSubmit();
    }else{
      openCloud(action,menu.closest('tr'));
      if(action==='cloudBalance')el('cloudBalance').querySelector('form').requestSubmit();
    }
  });
  root.addEventListener('click',e=>{
    const b=e.target.closest('button');
    if(!b)return;
    if(b.dataset.ipSwap){
      const account=root.querySelector('tr[data-uid="'+CSS.escape(b.dataset.ipUid)+'"]');
      if(!account||!el(b.dataset.ipSwap))return;
      cloudIpBox.close();
      openCloud(b.dataset.ipSwap,account);
      return;
    }
    if(b.dataset.open)openCloud(b.dataset.open,b.closest('tr'));
    if(b.hasAttribute('data-dismiss'))b.closest('dialog').close();
  });
  root.querySelectorAll('dialog').forEach(box=>box.onclose=()=>box.querySelector('form')?.reset());
  const balanceBox=el('cloudBalance'),balanceForm=balanceBox.querySelector('form');
  const balanceStatus=el('cloudBalanceStatus'),balanceValues=el('cloudBalanceValues');
  const balanceButton=balanceForm.querySelector('button[type=submit]');
  let balanceRequest;
  balanceBox.addEventListener('close',()=>{
    balanceRequest?.abort();
    balanceRequest=null;
    balanceButton.disabled=false;
    balanceStatus.textContent='';
    balanceValues.hidden=true;
  });
  balanceForm.addEventListener('submit',async e=>{
    e.preventDefault();
    balanceRequest?.abort();
    const request=balanceRequest=new AbortController();
    const body=new URLSearchParams(new FormData(balanceForm));
    balanceButton.disabled=true;
    balanceValues.hidden=true;
    balanceStatus.textContent='正在查询…';
    try{
      const res=await fetch(balanceForm.getAttribute('action'),{method:'POST',body,signal:request.signal});
      const data=await res.json().catch(()=>null);
      if(balanceRequest!==request||!balanceBox.open)return;
      if(!res.ok||data?.uid!==body.get('uid')||typeof data.currency!=='string'){
        balanceStatus.textContent=data?.message||(
          [401,403].includes(res.status)?'请刷新页面并重新登录。':res.status===429?'查询太频繁，请稍后重试。':'没有查到余额，请稍后重试。');
        return;
      }
      for(const cell of balanceValues.querySelectorAll('[data-balance]')){
        const amount=data[cell.dataset.balance];
        cell.textContent=amount===null||amount===undefined?'未返回':amount+' '+data.currency;
      }
      balanceValues.hidden=false;
      balanceStatus.textContent='查询时间：'+data.checked+'（北京时间）';
      const amount=root.querySelector('tr[data-uid="'+CSS.escape(data.uid)+'"] [data-account-balance]');
      if(amount){
        amount.textContent=data.available==null?'未返回':data.available+' '+data.currency;
        amount.classList.toggle('muted',data.available==null);
        amount.title=amount.textContent+' · 查询于 '+data.checked+'（北京时间）';
      }
    }catch{
      if(balanceRequest===request&&balanceBox.open)balanceStatus.textContent='查询失败，请检查连接后重试。';
    }finally{
      if(balanceRequest===request){balanceRequest=null;balanceButton.disabled=false;}
    }
  });
  const addBox=el('cloudAdd'),addForm=addBox.querySelector('form'),addStatus=el('cloudAddStatus');
  const saveAccount=addForm.querySelector('button[type=submit]'),closeAdd=addBox.querySelector('[data-dismiss]');
  const saveLabel=saveAccount.textContent;
  let savingAccount=false;
  addForm.addEventListener('reset',()=>{addStatus.hidden=true;addStatus.textContent='';});
  addBox.addEventListener('cancel',e=>{if(savingAccount)e.preventDefault();});
  addForm.onsubmit=async e=>{
    e.preventDefault();
    if(savingAccount)return;
    savingAccount=saveAccount.disabled=closeAdd.disabled=true;
    saveAccount.textContent='保存中…';
    addStatus.hidden=true;
    const body=new URLSearchParams(new FormData(addForm));
    body.set('action','add');
    try{
      const res=await fetch(addForm.getAttribute('action'),{method:'POST',body,headers:{Accept:'application/json'}});
      const result=await res.json().catch(()=>null);
      if(res.status===201 && result?.saved===true){
        addBox.close();
        location.assign('/?view=aliyun&account_saved=1');
        return;
      }
      addStatus.textContent=result?.message||(res.status===401||res.status===403
        ?'登录已过期或页面校验失效，请刷新后重试。'
        :'未能确认保存结果，请先刷新列表核对是否已添加。');
    }catch{
      addStatus.textContent='未收到保存结果，请先刷新列表核对，不要连续提交。';
    }finally{
      if(addBox.open){
        savingAccount=saveAccount.disabled=closeAdd.disabled=false;
        saveAccount.textContent=saveLabel;
        addStatus.hidden=false;
      }
    }
  };
  if(el('cloudAccountSaved')){
    const url=new URL(location.href);
    url.searchParams.delete('account_saved');
    history.replaceState(null,'',url);
  }
  const releaseFlag=el('cloudReleaseEnabled'),releaseBox=el('cloudReleaseTime'),releaseInput=releaseBox.querySelector('input');
  function renderCloudRelease(){
    releaseBox.hidden=releaseInput.disabled=!releaseFlag.checked;
    releaseInput.required=releaseFlag.checked;
  }
  releaseFlag.onchange=renderCloudRelease;
  releaseFlag.form.addEventListener('reset',()=>queueMicrotask(renderCloudRelease));
  renderCloudRelease();
  const proxyForm=el('cloudProxy').querySelector('form'),proxyStatus=el('cloudProxyStatus');
  const proxyMode=proxyForm.elements.namedItem('mode');
  const renderProxyMode=()=>{
    const follow=proxyMode.value==='follow';
    el('cloudProxyManual').hidden=el('cloudProxyManual').disabled=follow;
    el('cloudProxyFollow').hidden=el('cloudProxyFollow').disabled=!follow;
  };
  proxyMode.onchange=()=>{proxyStatus.textContent='';renderProxyMode();};
  proxyForm.addEventListener('reset',()=>queueMicrotask(renderProxyMode));
  renderProxyMode();
  let proxyPoll;
  async function refreshProxyStatus(){
    const dialog=el('cloudProxy');
    clearTimeout(proxyPoll);
    if(!dialog.open)return;
    try{
      const res=await fetch('/api-egress/status',{cache:'no-store'});
      if(!res.ok)throw Error();
      const state=await res.json();
      if(!dialog.open)return;
      el('cloudProxyCurrent').textContent=state.egress;
      el('cloudProxyCurrentState').textContent=state.egress_state;
      el('cloudProxySk5State').textContent=state.sk5_state;
    }catch{
      if(dialog.open)el('cloudProxyCurrentState').textContent='状态刷新失败 · 以上为上次显示';
    }finally{
      if(dialog.open)proxyPoll=setTimeout(refreshProxyStatus,5000);
    }
  }
  el('cloudProxy').addEventListener('close',()=>{
    clearTimeout(proxyPoll);
    proxyStatus.textContent='';
  });
  proxyForm.onsubmit=async e=>{
    e.preventDefault();
    const action=e.submitter.value,body=new URLSearchParams(new FormData(proxyForm));
    body.set('action',action);
    proxyMode.disabled=true;
    for(const b of proxyForm.querySelectorAll('button'))b.disabled=true;
    proxyStatus.textContent=action==='test'?'正在测试…':'正在保存…';
    try{
      const res=await fetch(proxyForm.getAttribute('action'),{method:'POST',body});
      const data=await res.json().catch(()=>null);
      const message=data?.message;
      if(!res.ok){
        const hint=({400:'请求被拒绝，请刷新后重试。',401:'登录已过期，请重新登录。',403:'请求被拒绝，请刷新面板或重新登录。',404:'找不到测试接口，请检查面板版本或反向代理。',405:'测试接口不接受此请求，请检查反向代理。',429:'操作太频繁，请稍后再试。',500:'管理端处理异常，请查看 cdt-hub 日志。'})[res.status];
        proxyStatus.textContent='HTTP '+res.status+' · '+(message||hint||'管理端没有返回可识别的错误信息。');
      }else if(typeof message!=='string'){
        proxyStatus.textContent='HTTP '+res.status+' · 接口未返回预期结果，请检查登录和反向代理。';
      }else{
        proxyStatus.textContent=message;
        if(action!=='test')location.reload();
      }
    }catch{proxyStatus.textContent='未收到管理端响应，请检查网络或浏览器控制台。';}
    finally{proxyMode.disabled=false;for(const b of proxyForm.querySelectorAll('button'))b.disabled=false;}
  };
  const releases=root.querySelectorAll('[data-release]');
  const updateRelease=()=>releases.forEach(t=>{
    const end=Date.parse(t.dataset.release);
    if(!Number.isFinite(end))return;
    const m=Math.ceil((end-Date.now())/60000);
    t.title=t.dataset.release;
    t.textContent=m<=0?'到时待同步':(m>=1440?Math.floor(m/1440)+'天 ':'')+Math.floor(m/60)%24+'时 '+m%60+'分';
  });
  updateRelease();
  if(releases.length)setInterval(updateRelease,60000);
  if(location.hash==='#jobs')showLogs();
  if(location.hash==='#cloud-ip'||location.hash==='#cloud-ip-log')openCloudIp(location.hash.endsWith('-log')?'logs':'manual');
}

if(el('sk5Open')){
  const box=el('sk5Box'),form=box.querySelector('form'),password=form.elements.password;
  const mode=el('sk5Mode'),node=el('sk5Node'),card=el('sk5NodeCard');
  const descriptions={
    fixed:'手动指定一台节点，只有这台运行 SK5。',
    auto:'始终只启用一台。当前节点的 NY 停止后，撤销授权并等待至少 60 秒再切换。',
    pool:'符合条件的 NY 节点同时待命，API 出口可以自动选择可用节点。'
  };
  function renderNode(){
    const fixed=mode.value==='fixed',selected=node.options[node.selectedIndex];
    el('sk5Fixed').hidden=!fixed;
    node.disabled=!fixed;
    node.required=fixed;
    form.elements.namedItem('node').value=fixed?node.value:mode.value;
    el('sk5ModeHelp').textContent=descriptions[mode.value];
    card.hidden=!fixed||!node.value;
    if(card.hidden)return;
    for(const item of card.querySelectorAll('[data-sk5]')){
      const value=selected.dataset[item.dataset.sk5]||'';
      item.textContent=value;
      item.hidden=!value;
      if(item.dataset.sk5==='online')item.classList.toggle('green',value==='在线');
    }
  }
  mode.onchange=node.onchange=renderNode;
  renderNode();
  const random=n=>Array.from(crypto.getRandomValues(new Uint8Array(n)),b=>
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-'[b&63]).join('');
  function reveal(show){
    password.type=show?'text':'password';
    el('showDraft').textContent=show?'隐藏密码':'显示密码';
  }
  el('sk5Open').onclick=()=>box.showModal();
  if(new URLSearchParams(location.search).has('sk5_saved'))box.showModal();
  el('sk5Close').onclick=()=>box.close();
  box.onclose=()=>{form.reset();reveal(false);renderNode();};
  el('randomPair').onclick=()=>{
    form.elements.username.value=random(12);
    password.value=random(24);
    reveal(false);
  };
  el('showDraft').onclick=()=>reveal(password.type==='password');
}
