import calendar, datetime as dt, math
import asyncio, sqlite3, collections, hashlib, hmac, ipaddress, json, os, re, secrets, ssl, sys, time
from pathlib import Path
from contextvars import ContextVar

# Prefer the managed dependency set before any third-party imports.
_PROXY_DEPS=Path(__file__).resolve().parent/'.proxy-deps-v2'
if _PROXY_DEPS.is_dir():sys.path.insert(0,str(_PROXY_DEPS))

from aiohttp import web
from jinja2 import Environment, FileSystemLoader
import dispatch as d
import reseller
import dnspod

def day_kind(day):
    return '周'+'一二三四五六日'[day.weekday()]

def hourly_profile(db,now):
    history={}
    values=collections.defaultdict(list)
    slot=int(now//3600)
    for i,amount,first,last,gap in db.execute(
            'SELECT * FROM hourly_usage WHERE slot BETWEEN ? AND ? ORDER BY slot',(slot-56*24,slot)):
        start=i*3600
        day=dt.datetime.fromtimestamp(start,d.TZ)
        kind=day_kind(day)
        full=i<slot and first-start<=90 and last-start>=3510 and gap<=120
        gb=amount/d.GB
        history.setdefault(day.date().isoformat(),[]).append((day.hour,gb,full))
        if not full:continue
        for group in (kind,'全部'):
            values[group,day.hour].append(gb)
        group='周末' if day.weekday()>=5 else '工作日'
        values[group,day.hour].append(gb)
    counts=[len(values['全部',h]) for h in range(24)]
    coverage=sum(n>0 for n in counts)
    if coverage<24:return history,{},coverage,0
    profiles={}
    for kind in ['周'+w for w in '一二三四五六日']:
        fallback='周末' if kind in ('周六','周日') else '工作日'
        profile=[]
        for h in range(24):
            samples=values[kind,h] or values[fallback,h] or values['全部',h]
            profile.append(sum(samples)/len(samples))
        profiles[kind]=profile
    return history,profiles,coverage,min(counts)

def demand_curve(profiles,start,end):
    # Prefix sums allow interpolation at each node expiry without rescanning the month.
    if not profiles:return None
    base=int(start//3600)
    prefix=[0]
    for i in range(base,int(end//3600)):
        hour=dt.datetime.fromtimestamp(i*3600,d.TZ)
        prefix.append(prefix[-1]+profiles[day_kind(hour)][hour.hour])
    def total(ts):
        index=int(ts//3600)-base
        if index>=len(prefix)-1:return prefix[-1]
        return prefix[index]+(prefix[index+1]-prefix[index])*(ts%3600)/3600
    offset=total(start)
    return lambda ts:total(ts)-offset

def expiry_loss(pool,start,end,demand):
    if demand is None:return None
    allocated=lost=0
    for deadline,amount in sorted(pool):
        if deadline>=end:break
        available=max(0,demand(deadline)-demand(start)-allocated)
        take=min(amount,available)
        allocated+=take
        lost+=amount-take
    return lost

def purchase_plan(now,boundary,following,demand,available,renew,next_loss,unit=180):
    if demand is None:return None
    # Buy the minimum cumulative count needed before the next order can be ready.
    lead=2*3600
    shortfall=max(0,demand(boundary)-available)
    if shortfall<1e-8:return dict(count=0)
    batches=[]
    added=[]
    best=None
    count=0
    at=now
    while at<boundary:
        tick=(int(at)//3600+1)*3600
        target=demand(min(boundary,tick+lead))-available
        required=math.ceil((target-1e-8)/unit)
        # Month-end date clipping can make an earlier order expire later.
        candidate=(expiry(at).timestamp(),at)
        if best is None or candidate>best:best=candidate
        if required>count:
            deadline,order=best
            qty=required-count
            if batches and batches[-1][0]==order:
                batches[-1][1]+=qty
            else:
                batches.append([order,qty])
            if deadline>boundary:added.append((deadline,qty*unit))
            count=required
        if tick+lead>=boundary:break
        at=tick
    extra=sum(amount for _,amount in added)
    lost=expiry_loss(renew+added,boundary,following,demand)-next_loss
    next_used=min(extra,max(0,extra-lost))
    quota=count*unit+extra
    return dict(count=count,
                batches=[('现在' if ts==now else dt.datetime.fromtimestamp(ts,d.TZ).strftime('%m-%d %H:%M'),qty)
                         for ts,qty in batches],
                urgent=demand(min(boundary,now+lead))>available+1e-8,
                used=shortfall,next_used=next_used,unused=max(0,quota-shortfall-next_used),
                percent=100*(shortfall+next_used)/quota)

def traffic(db,now,pool,unit=180):
    today=dt.datetime.fromtimestamp(now,d.TZ).replace(hour=0,minute=0,second=0,microsecond=0)
    end=today+dt.timedelta(days=calendar.monthrange(today.year,today.month)[1]-today.day+1)
    days=[]
    history,profiles,coverage,count=hourly_profile(db,now)
    current=None
    for day,amount,first,last in db.execute("SELECT * FROM daily_usage WHERE day BETWEEN ? AND ? ORDER BY day DESC",
            ((today.date()-dt.timedelta(days=30)).isoformat(),today.date().isoformat())):
        start=dt.datetime.fromisoformat(day).replace(tzinfo=d.TZ)
        gb=amount/d.GB
        hours=history.get(day,[])
        complete=sum(full for _,_,full in hours)==24
        days.append((day,gb,complete,day_kind(start),hours))
        if start==today:current=gb
    boundary=end.timestamp()
    following=(end+dt.timedelta(days=calendar.monthrange(end.year,end.month)[1])).timestamp()
    demand=demand_curve(profiles,now,following)
    need=demand(boundary) if demand else None
    rate=need*86400/(boundary-now) if demand else None
    current_pool=[]
    renew=[]
    pending=unknown=0
    quota=0
    for joined,used,eligible,ready,*version in pool:
        capacity=unit if version and version[0] else 180
        exact=version[1] if len(version)>1 else None
        deadline=exact or (expiry(joined).timestamp() if joined else boundary)
        if not joined and not exact:unknown+=1
        if deadline<=now:continue
        if eligible:
            quota+=capacity
            current_pool.append((deadline,max(0,capacity-used/d.GB)))
        if deadline>boundary:
            renew.append((deadline,capacity))
            if not ready:pending+=1
    remaining=sum(amount for _,amount in current_pool)
    loss=expiry_loss(current_pool,now,boundary,demand)
    next_loss=expiry_loss(renew,boundary,following,demand)
    plan=purchase_plan(now,boundary,following,demand,remaining-(loss or 0),renew,next_loss,unit)
    return dict(quota=quota,renew_quota=sum(amount for _,amount in renew),unit=unit,plan=plan,usable=len(current_pool),remaining=remaining,loss=loss,renew=len(renew),
                pending=pending,unknown=unknown,next_loss=next_loss,days=days,today=current,rate=rate,count=count,coverage=coverage,need=need,
                gap=None if need is None else need-remaining+loss)

expiry=d.expiry

def estimated_expiry(joined):
    return expiry(joined).strftime('%Y-%m-%d %H:%M') if joined else '—'

def synced_expiries(inventory):
    if not inventory:return {}
    counts=collections.Counter(row[1] for row in inventory)
    dates={}
    for row in inventory:
        ip=row[1]
        if not ip or counts[ip]!=1 or len(row)!=5:continue
        try:date=dt.datetime.strptime(row[4],'%Y-%m-%d %H:%M:%S')
        except (TypeError,ValueError):continue
        if date.year>=2000:dates[ip]=int(date.replace(tzinfo=d.TZ).timestamp())
    return dates

def update_expiries(db,inventory):
    unique={r[0] for r in db.execute("SELECT ip FROM nodes WHERE phase!='retired' GROUP BY ip HAVING COUNT(*)=1")}
    dates=synced_expiries(inventory)
    changes=[]
    for r in db.execute("SELECT id,ip,synced_until FROM nodes WHERE phase!='retired'"):
        exact=dates.get(r['ip']) if r['ip'] in unique else None
        if exact!=r['synced_until']:changes.append((exact,r['id']))
    db.executemany('UPDATE nodes SET synced_until=? WHERE id=?',changes)
    return dates

def archive_released(db,node,ip):
    db.execute("""UPDATE nodes SET phase='retired',archived_at=?,cloud_drain=0
        WHERE id=? AND ip=? AND phase='waiting'""",(int(time.time()),node,ip))

def archive_expired(db,cfg,now):
    candidates=db.execute("""SELECT id,ip,seen,joined,synced_until,cloud_kind,cloud_due FROM nodes
        WHERE phase='waiting' AND rid IS NULL AND old_ip IS NULL AND joined>0
        AND max(seen,joined)<?""",(now-86400,)).fetchall()
    due=[r for r in candidates if d.deadline(r)<=now]
    if not due:return
    # Only dispatch owns DNS deletion. Recheck after the network call in case of a heartbeat.
    addresses={r['Value'] for g in (d.groups(cfg) or [cfg]) for r in d.snapshot(g).values()}
    db.execute('BEGIN IMMEDIATE')
    try:
        db.executemany(f"""UPDATE nodes SET phase='retired',archived_at=?
            WHERE id=? AND ip=? AND seen=? AND phase='waiting' AND rid IS NULL AND old_ip IS NULL AND ({d.DEADLINE_SQL})<=?""",
            ((now,r['id'],r['ip'],r['seen'],now) for r in due if r['ip'] not in addresses))
        db.execute('COMMIT')
    except Exception:
        db.execute('ROLLBACK')
        raise

ROOT=Path('/var/lib/cdt-hub')
HERE=Path(__file__).resolve().parent
TEMPLATE=Environment(loader=FileSystemLoader(HERE),autoescape=True).get_template('panel.html')
NODE='https://raw.githubusercontent.com/zwgwl258/aliyuncdt/9942438c0fb4e0eb4ee976f9eb5d20d58eb763cb/v2/node.sh'
DIGEST='48aeea9c15bd429a21c122d46720d7202fef573b86b474b5576f05972530025a'
NODE_JOIN='https://raw.githubusercontent.com/zwgwl258/aliyuncdt/b82d9731ea0ffb8d333444fa36584403e6f3327e/v2/join-debian.sh'
NODE_JOIN_DIGEST='e8414ebb7efc481a318aa589f5be14ab6e46d557a4ab8732f002cc8f397d7f1e'
PHASE={'waiting':'候补','live':'已解析','adding':'加入中','removing':'退出中','retired':'已归档'}

NY_LABEL={'legacy':'待升级','absent':'未安装','installing':'安装中','ready':'已就绪','running':'运行中','error':'异常'}

def parse_ny(command):
    # Only extract validated fields. Never pass a command string to a shell.
    from urllib.parse import urlsplit
    command=command.strip().replace('\\:',':').replace('\\.','.')
    match=re.fullmatch(r"""bash\s+<\(curl\s+-fLSs\s+https://dl\.nyafw\.com/download/nyanpass-install\.sh\)\s+rel_nodeclient\s+(["'])-t\s+([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\s+-u\s+(https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?)/?\1""",command)
    if not match:raise ValueError()
    url=urlsplit(match[3])
    if url.port==0 or len(url.hostname)>253 or not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in url.hostname.split('.')):
        raise ValueError()
    return dict(token=match[2],url=match[3])

def password(text,salt):
    return hashlib.pbkdf2_hmac('sha256',text.encode(),salt.encode(),600000).hex()

def ipv4(value):
    addr=ipaddress.IPv4Address(value)
    if not addr.is_global or addr.is_multicast:
        raise ValueError('只接受独立公网 IPv4')
    return str(addr)

def configure(host):
    salt=secrets.token_hex(16)
    passwd=secrets.token_urlsafe(21)
    cfg=dict(host=ipv4(host),salt=salt,hash=password(passwd,salt))
    with (ROOT/'auth.json').open('x') as f:json.dump(cfg,f)
    print('面板账号 admin，初始密码（仅显示一次）：'+passwd)

def reset():
    import getpass
    cfg=json.loads((ROOT/'auth.json').read_text())
    pw=getpass.getpass('新密码（至少 14 位）：')
    if len(pw)<14 or pw!=getpass.getpass('重复输入：'):sys.exit('密码长度不足或两次输入不一致')
    cfg['salt']=secrets.token_hex(16)
    cfg['hash']=password(pw,cfg['salt'])
    tmp=ROOT/'auth.tmp'
    tmp.write_text(json.dumps(cfg))
    tmp.replace(ROOT/'auth.json')
    print('请重启 cdt-hub 服务')

def public_error(e):
    return str(e)[:110] if isinstance(e,RuntimeError) else 'DNSPod 接口请求失败，请检查网络、密钥和权限'

def init_carrier_usage(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS carrier_usage(
        stamp INTEGER, line TEXT, amount INTEGER, PRIMARY KEY(stamp,line));
    CREATE TRIGGER IF NOT EXISTS carrier_delta AFTER UPDATE OF used ON nodes
    WHEN NEW.phase='live' AND NEW.carrier IN ('电信','联通','移动')
        AND OLD.seen>0 AND NEW.seen-OLD.seen BETWEEN 0 AND 179 BEGIN
        INSERT INTO carrier_usage VALUES(NEW.seen,NEW.carrier,
            max(0,NEW.used-CASE WHEN NEW.cycle=OLD.cycle THEN OLD.used ELSE 0 END))
        ON CONFLICT(stamp,line) DO UPDATE SET amount=amount+excluded.amount;
        DELETE FROM carrier_usage WHERE stamp<=NEW.seen-3600;
    END;
    """)

def carrier_usage(db,now):
    amounts={line:0 for line in d.CARRIERS}
    for line,total in db.execute("""SELECT line,sum(amount) FROM carrier_usage
            WHERE stamp>? AND stamp<=? GROUP BY line""",(now-3600,now)):
        amounts[line]=total/d.GB
    return amounts

async def reconcile_power(db,session,rows,regions,now,deadline=None):
    details,_=instance_overview(db,rows,now)
    pending=[row for row,state,probe,*_ in details
             if (state,probe) in (('running','offline'),('stopped','online'))]
    refreshed=0
    for row in pending:
        if deadline and time.monotonic()>=deadline:break
        if await reseller.refresh_power(session,row,regions.get(row[0])):
            refreshed+=1
    return len(pending)-refreshed

def instance_overview(db,rows,now):
    nodes=collections.defaultdict(list)
    for n in db.execute("SELECT ip,id,seen FROM nodes WHERE phase!='retired'"):
        nodes[n['ip']].append(n)
    ip_count=collections.Counter(r[1] for r in rows)
    counts=collections.Counter(total=len(rows))
    details=[]
    for row in rows:
        ip=row[1]
        state='running' if row[2]=='运行中' else 'stopped' if row[2] in ('已停止','已关机') else 'other'
        counts[state]+=1
        matches=nodes.get(ip,[])
        label='—'
        if not ip:probe='noip'
        elif ip_count[ip]>1 or len(matches)>1:probe='conflict'
        elif not matches:probe='missing'
        else:
            label='#'+str(matches[0]['id'])
            probe='online' if now-matches[0]['seen']<180 else 'offline'
        if state=='running':counts[probe]+=1
        expiry='unknown'
        remaining='—'
        if len(row)==5 and row[4]:
            try:
                seconds=int(dt.datetime.strptime(row[4],'%Y-%m-%d %H:%M:%S').replace(tzinfo=d.TZ).timestamp())-now
                if seconds<=0:expiry,remaining='expired','已到期'
                else:
                    expiry='soon' if seconds<=604800 else 'later'
                    days,hours=divmod(seconds//3600,24)
                    remaining=f'{days}天 {hours}小时' if days else (f'{hours}小时' if hours else '不足1小时')
            except (ValueError,TypeError,OverflowError,OSError):pass
        counts[expiry]+=1
        details.append((row,state,probe,label,expiry,remaining))
    return details,counts

def init_changes(db):
    db.execute('BEGIN IMMEDIATE')
    with db:
        cols={r[1] for r in db.execute('PRAGMA table_info(ip_changes)')}
        if cols and 'verified' not in cols:
            db.execute('ALTER TABLE ip_changes RENAME TO ip_changes_old')
        db.execute("""CREATE TABLE IF NOT EXISTS ip_changes(
            stamp INTEGER,node INTEGER,instance TEXT,old TEXT,new TEXT,mode TEXT,
            checked INTEGER DEFAULT 0,verified INTEGER DEFAULT 0,reason TEXT DEFAULT '',PRIMARY KEY(instance,old,stamp))""")
        if cols and 'verified' not in cols:
            db.execute("""INSERT INTO ip_changes(stamp,node,instance,old,new,mode)
                          SELECT stamp,node,instance,old,new,mode FROM ip_changes_old""")
            db.execute('DROP TABLE ip_changes_old')
        if 'unlocked_at' not in cols:
            db.execute("ALTER TABLE ip_changes ADD COLUMN unlocked_at INTEGER NOT NULL DEFAULT 0")

def reconcile_changes(db,rows,now):
    latest={r[0]:r[1] for r in rows}
    counts=collections.Counter(r[1] for r in rows)
    for event in db.execute("""SELECT rowid AS ref,* FROM ip_changes WHERE new='' AND verified<2""").fetchall():
        ip=latest.get(event['instance'])
        if not ip or counts[ip]!=1:continue
        matches=db.execute("SELECT id,seen FROM nodes WHERE ip=? AND phase!='retired'",(ip,)).fetchall()
        if len(matches)!=1 or matches[0]['id']!=event['node'] or now-matches[0]['seen']>=180:continue
        if ip!=event['old']:
            db.execute("UPDATE ip_changes SET new=?,reason=reason||' · 后续同步已核实' WHERE rowid=?",(ip,event['ref']))
        elif not event['checked'] or now-event['checked']>=240:
            db.execute("UPDATE ip_changes SET checked=?,verified=verified+1 WHERE rowid=?",
                       (now,event['ref']))

def change_candidates(db,rows,now,manual=False):
    targets={}
    for row,state,probe,label,expiry,_ in instance_overview(db,rows,now)[0]:
        if state!='running' or probe!='online' or expiry not in ('soon','later'):continue
        key,old=row[:2]
        try:addr=ipaddress.IPv4Address(old)
        except ValueError:continue
        if not addr.is_global or addr.is_multicast:continue
        end=dt.datetime.strptime(row[4],'%Y-%m-%d %H:%M:%S').replace(tzinfo=d.TZ)
        if end.timestamp()-now<=86400:continue
        node=int(label[1:])
        heartbeat=db.execute("""SELECT seen FROM nodes WHERE id=? AND ip=? AND net='bad'
            AND phase='waiting' AND rid IS NULL AND alias_id IS NULL AND old_ip IS NULL AND NOT failures
            AND ny IN ('ready','absent') AND reached_at IS NULL AND cycle=?
            AND used<exit_gb*1000000000 AND used<195000000000""",(node,old,d.month(now))).fetchone()
        if not heartbeat:continue
        if db.execute('''SELECT 1 FROM ip_changes WHERE (instance=? OR node=?) AND old=?
            AND new='' AND ?=0 AND unlocked_at=0 LIMIT 1''',(key,node,old,int(manual))).fetchone():continue
        # A recycled IP is eligible only after a heartbeat newer than the last change.
        if db.execute("""SELECT 1 FROM ip_changes WHERE (instance=? OR node=?)
            AND ((new='' AND verified<2) OR (new!='' AND stamp>=?)) LIMIT 1""",
            (key,node,heartbeat[0])).fetchone():continue
        targets[key]=(node,old)
    return targets

def change_locks(db,choices):
    locks={}
    for key,(node,ip) in choices.items():
        row=db.execute("""SELECT stamp,node,instance,reason FROM ip_changes
            WHERE (instance=? OR node=?) AND old=? AND new='' AND unlocked_at=0
            ORDER BY stamp DESC LIMIT 1""",(key,node,ip)).fetchone()
        if row:
            locks[key]=dict(stamp=row['stamp'],same=row['instance']==key and row['node']==node,
                            reason='HTTP 403' if '403' in row['reason'] else '两次核对旧 IP 未变')
    return locks

def unlock_change(db,rows,now,key,node,ip,stamp):
    db.execute('BEGIN IMMEDIATE')
    with db:
        choices=change_candidates(db,rows,now,manual=True)
        if choices.get(key)!=(node,ip):return False
        lock=change_locks(db,{key:(node,ip)}).get(key)
        if not lock or not lock['same'] or lock['stamp']!=stamp:return False
        if db.execute("""SELECT 1 FROM ip_changes WHERE old=? AND (instance=? OR node=?)
            AND (instance!=? OR node!=?) AND new='' AND unlocked_at=0""",(ip,key,node,key,node)).fetchone():return False
        return bool(db.execute("""UPDATE ip_changes SET unlocked_at=? WHERE instance=? AND node=?
            AND old=? AND new='' AND verified>=2 AND unlocked_at=0 AND stamp<=?""",
            (now,key,node,ip,stamp)).rowcount)

async def replace_ip(db,session,rows,regions,target,now):
    choices=change_candidates(db,rows,now,manual=bool(target))
    for key,(node,old) in choices.items():
        if target and (key,node,old)!=target:continue
        region=regions.get(key)
        try:
            summary=reseller.check_change_fields(key,region,old)
        except ValueError as exc:
            reason=f'换址参数 #{node} · {exc} 格式无效，未提交'
            print(reason,flush=True)
            if target:return reason
            continue
        check_started=time.monotonic()
        if not await reseller.confirm_target(session,key,region,old):
            return '换址前复核失败：实例、地域、旧 IP 或运行状态未能确认，未提交。'
        now+=int(time.monotonic()-check_started)
        if change_candidates(db,rows,now,manual=bool(target)).get(key)!=(node,old):
            return '节点资格已变化，未提交。'
        with db:
            db.execute('INSERT INTO ip_changes(stamp,node,instance,old,new,mode) VALUES(?,?,?,?,?,?)',
                       (now,node,key,old,'','手动' if target else '自动'))
        started=time.monotonic()
        denied=False
        def pause():
            nonlocal denied
            denied=True
            db.execute("INSERT OR REPLACE INTO settings(id,data) VALUES(11,'false'),(13,'true')")
        expected,reason=await reseller.change_ip(session,key,region,old,pause)
        elapsed=time.monotonic()-started
        note=f'{elapsed:.3f} 秒 · {summary} · '+(reason or '平台返回成功')
        if denied:note+=' · 自动换 IP 已暂停'
        event=(key,old,now)
        db.execute('UPDATE ip_changes SET reason=? WHERE instance=? AND old=? AND stamp=?',(note+' · 核对中',*event))
        new,check=await reseller.verify_change(session,key,old,expected)
        if denied:
            check+=' · '+('列表会话失效' if 'Expired' in check else '列表读取未确认' if '核对失败' in check else '列表读取正常')
        note+=' · '+check
        db.execute('UPDATE ip_changes SET new=?,reason=? WHERE instance=? AND old=? AND stamp=?',(new,note,*event))
        print(f'换址核对 #{node} · {note}',flush=True)
        if not new:return '换 IP 结果未确认：'+note+'，请在代理商核实。'
        for row in rows:
            if row[0]==key:row[1]=new
        return ''
    return '实例或节点状态已变化，未换 IP。' if target else ''

def link_inventory(db,rows,now):
    nodes=db.execute("SELECT * FROM nodes WHERE phase!='retired' ORDER BY id").fetchall()
    ips=collections.Counter(r[1] for r in rows)
    local=collections.Counter(r['ip'] for r in nodes)
    ids=collections.Counter(r[0] for r in rows)
    missing=[r for r in rows if not r[1] or not local[r[1]] or ips[r[1]]!=1 or ids[r[0]]!=1 or local[r[1]]!=1]
    unique={r[1] for r in rows if ips[r[1]]==ids[r[0]]==1 and r[1]}
    orphan=[r for r in nodes if r['ip'] not in unique or local[r['ip']]!=1]
    return dict(missing=missing,orphan=orphan,matched=len(nodes)-len(orphan),now=now)

def link_check(db,snapshot,node,old,instance,ip,now):
    rows=snapshot.get('rows',[])
    cycle=d.month(now)
    try:stamp=dt.datetime.strptime(snapshot['stamp'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=d.TZ).timestamp()
    except (ValueError,KeyError,TypeError):stamp=0
    if snapshot.get('cycle')!=cycle or not 0<=now-stamp<=600:
        raise web.HTTPConflict(text='请先同步本月实例列表，再重新关联')
    matches=[r for r in rows if r[0]==instance or r[1]==ip]
    until=synced_expiries(rows).get(ip,0)
    if (len(matches)!=1 or list(matches[0][:3])!=[instance,ip,'运行中'] or until<=now
            or not ip or not instance or any(r[1]==old for r in rows)):
        raise web.HTTPConflict(text='实例不唯一、非运行中、已到期或旧 IP 仍在列表中')
    local=db.execute("""SELECT * FROM nodes WHERE phase!='retired'
        AND (ip IN (?,?) OR old_ip IN (?,?))""",(old,ip,old,ip)).fetchall()
    if len(local)!=1:raise web.HTTPConflict(text='地址冲突，请重新核对')
    r=local[0]
    if (r['id']!=node or r['ip']!=old or max(r['seen'],r['joined'])>now-180
            or r['phase']!='waiting' or r['rid'] is not None or r['alias_id'] is not None or r['old_ip']
            or r['failures'] or r['ny_until']):
        raise web.HTTPConflict(text='原节点须失联至少 180 秒，无解析及待处理任务')
    if db.execute("""SELECT 1 FROM month_starts WHERE status!='账号已变更' AND
        ((node=? AND instance!=?) OR (node!=? AND instance=?))""",(node,instance,node,instance)).fetchone():
        raise web.HTTPConflict(text='历史实例归属冲突')
    meter=snapshot.get('meters',{}).get(instance)
    if not meter:raise web.HTTPConflict(text='缺少平台流量，请同步后重试')
    base=max(r['used'] if r['cycle']==cycle else 0,round(meter[0]*d.GB))
    if base>=195*d.GB:raise web.HTTPConflict(text='已达强制关机线，请等待次月重置')
    return base,until

def init_starts(db):
    db.execute("""CREATE TABLE IF NOT EXISTS relinks(
        digest TEXT PRIMARY KEY,node INTEGER UNIQUE,old TEXT,instance TEXT UNIQUE,ip TEXT UNIQUE,
        cycle TEXT,base INTEGER,expires INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS month_starts(
        node INTEGER,cycle TEXT,instance TEXT,ip TEXT,quota REAL,stopped INTEGER,
        confirmed INTEGER DEFAULT 0,attempts INTEGER DEFAULT 0,sent INTEGER DEFAULT 0,
        status TEXT DEFAULT '等待重置',PRIMARY KEY(node,cycle),UNIQUE(instance,cycle))""")

    if 'source' not in {r[1] for r in db.execute('PRAGMA table_info(month_starts)')}:
        db.execute("ALTER TABLE month_starts ADD COLUMN source TEXT DEFAULT '关机上报'")
    if 'evidence' not in {r[1] for r in db.execute('PRAGMA table_info(month_starts)')}:
        db.execute("ALTER TABLE month_starts ADD COLUMN evidence TEXT DEFAULT ''")

def recovery_cycles(now):
    first=dt.datetime.fromtimestamp(now,d.TZ).replace(day=1)
    return d.month(now),(first-dt.timedelta(days=1)).strftime('%Y-%m')

def scan_stops(db,rows,meters,now):
    current,prev=recovery_cycles(now)
    dates=synced_expiries(rows)
    stopped={r[1]:r[0] for r in rows if r[2] in ('已停止','已关机')}
    for n in db.execute("""SELECT * FROM nodes WHERE phase='waiting' AND rid IS NULL AND alias_id IS NULL
            AND old_ip IS NULL AND seen>0 AND seen<=? AND cycle IN (?,?)
            AND ip IN (SELECT ip FROM nodes WHERE phase!='retired' GROUP BY ip HAVING count(*)=1)""",
            (now-180,current,prev)):
        ip=n['ip']
        key=stopped.get(ip)
        if not key or key not in meters or dates.get(ip,0)<=now:continue
        used,total,_=meters[key]
        local=n['used']/d.GB
        reached=bool(n['reached_at']) or (n['exit_gb']>0 and local>=n['exit_gb'])
        if not reached and used<190:continue
        if used<=0 and (n['cycle']==current or not reached or local<=0):continue
        # After rollover the old provider baseline may already be unavailable.
        certain=reached and used>0 and n['cycle']==current
        status='等待重置' if certain else '疑似'
        source='历史达标' if certain else '跨月待核对' if n['cycle']==prev else '代理商高用量'
        db.execute("""INSERT OR IGNORE INTO month_starts
            (node,cycle,instance,ip,quota,stopped,status,source,evidence) VALUES(?,?,?,?,?,?,?,?,?)""",
            (n['id'],n['cycle'],key,ip,total,n['seen'],status,source,f'本地 {local:.2f} / 平台 {used:.2f} GB'))

def review_starts(db,ids,approve,now):
    if not 1<=len(ids)<=100 or any(not re.fullmatch('[0-9]{1,16}',v) for v in ids):
        raise web.HTTPBadRequest(text='请勾选 1 至 100 台')
    allowed=('疑似',) if approve else ('疑似','等待重置','确认中','拒绝')
    db.execute('BEGIN IMMEDIATE')
    with db:
        for key in ids:
            event=db.execute('SELECT cycle,status FROM month_starts WHERE rowid=?',(key,)).fetchone()
            if not event or event['cycle'] not in recovery_cycles(now) or event['status'] not in allowed:
                raise web.HTTPConflict(text='名单已变化，请刷新后重试')
            db.execute("""UPDATE month_starts SET status=?,confirmed=0,
                source=CASE WHEN ? THEN '人工确认' ELSE source END WHERE rowid=?""",
                ('等待重置' if approve else '已排除',approve,key))

def record_limit(db,row,inventory,now):
    if inventory.get('cycle')!=d.month(now):return
    matches=[r for r in inventory.get('rows',[]) if r[1]==row['ip']]
    if len(matches)!=1:return
    key=matches[0][0]
    meter=inventory.get('meters',{}).get(key)
    if not meter or meter[0]<=0:return
    if db.execute("SELECT count(*) FROM nodes WHERE ip=? AND phase!='retired'",(row['ip'],)).fetchone()[0]!=1:return
    db.execute("""INSERT OR IGNORE INTO month_starts(node,cycle,instance,ip,quota,stopped)
        VALUES(?,?,?,?,?,?)""",(row['id'],d.month(now),key,row['ip'],meter[1],now))

async def recover_month(db,session,rows,regions,meters,now,deadline):
    _,prev=recovery_cycles(now)
    inventory={r[0]:r for r in rows}
    dates=synced_expiries(rows)
    db.execute("UPDATE month_starts SET status='待核实' WHERE status='开机中' AND sent<=?",(now-300,))
    pending=db.execute("""SELECT * FROM month_starts WHERE cycle=? AND
        status IN ('等待重置','确认中','拒绝') ORDER BY stopped,node""",(prev,)).fetchall()
    batch=[]
    for event in pending:
        node,key,ip=event['node'],event['instance'],event['ip']
        row=inventory.get(key)
        reset=(row and row[1]==ip and regions.get(key) and ip in dates
               and row[2] in ('已关机','已停止') and meters.get(key)==(0,event['quota'],True))
        expired=row and row[1]==ip and ip in dates and dates[ip]<=now
        status='已到期' if expired else '确认中' if reset else '等待重置'
        db.execute("UPDATE month_starts SET status=?,confirmed=? WHERE node=? AND cycle=?",
                   (status,now if reset else 0,node,prev))
        if status=='确认中' and event['confirmed'] and 240<=now-event['confirmed']<=420:
            batch.append(event)
    sent=0
    for event in batch:
        if sent>=10 or time.monotonic()>=deadline:break
        node,key,ip=event['node'],event['instance'],event['ip']
        row=inventory[key]
        if not await reseller.refresh_power(session,row,regions[key]) or row[2] not in ('已关机','已停止'):
            continue
        stamp=int(time.time())
        if dates[ip]<=stamp or d.month(stamp)!=d.month(now):continue
        match=db.execute("SELECT id,cycle,seen,phase FROM nodes WHERE ip=? AND phase!='retired'",(ip,)).fetchall()
        if (len(match)!=1 or match[0]['id']!=node or match[0]['cycle']!=prev
                or match[0]['phase']!='waiting' or stamp-match[0]['seen']<180):continue
        if not db.execute("""UPDATE month_starts SET status='待核实',attempts=attempts+1,sent=?
            WHERE node=? AND cycle=? AND status='确认中' AND attempts<3""",(stamp,node,prev)).rowcount:continue
        sent+=1
        status=await reseller.start_instance(session,key,regions[key])
        if status=='拒绝' and event['attempts']>=2:status='失败'
        if status=='开机中':row[2]='启动中'
        db.execute("UPDATE month_starts SET status=? WHERE node=? AND cycle=? AND status='待核实'",
                   (status,node,prev))

def probe_userdata(host,pin,invite,base=0):
    import base64
    if not re.fullmatch('[A-Za-z0-9.:-]+',host) or not all(re.fullmatch('[a-f0-9]{64}',x) for x in (invite,pin)):
        raise web.HTTPBadRequest(text='管理端地址或注册参数无效')
    script=f"""#!/bin/bash
set -eu
umask 077
exec >>/var/log/cdt-bootstrap.log 2>&1
if test -e /etc/cdt-node.json; then echo "CDT already configured"; exit 20; fi
export DEBIAN_FRONTEND=noninteractive
f=$(mktemp)
trap 'rm -f "$f"' EXIT
for i in $(seq 1 60); do
    if ! command -v wget >/dev/null; then
        apt-get -o Acquire::Retries=0 update && apt-get install -y wget ca-certificates || true
    fi
    if wget -q -t 1 -T 10 -O "$f" {NODE_JOIN} && echo "{NODE_JOIN_DIGEST}  $f" | sha256sum -c -; then
        rc=0
        bash "$f" <<< '{host} {pin} {invite} {str(base//d.GB)+'.'+str(base%d.GB).zfill(9) if base else '0'}' || rc=$?
        case $rc in 0|21) exit "$rc" ;; esac
        test ! -e /etc/cdt-node.json || exit 1
    fi
    sleep 12
done
exit 1
"""
    return base64.b64encode(script.encode()).decode()

def inbound_rules(text):
    rules=[]
    try:
        for line in text.splitlines():
            if not line.strip():continue
            proto,ports,source=line.lower().split()
            if proto not in ('tcp','udp') or not re.fullmatch(r'[0-9]{1,5}(-[0-9]{1,5})?',ports):raise ValueError()
            pair=ports.split('-')
            lo,hi=int(pair[0]),int(pair[-1])
            cidr=str(ipaddress.IPv4Network(source))
            if not 1<=lo<=hi<=65535:raise ValueError()
            rule=[proto,f'{lo}/{hi}',cidr]
            if rule not in rules:rules.append(rule)
            if len(rules)>30:raise ValueError()
    except ValueError:raise web.HTTPBadRequest(text='最多 30 条，每行示例：TCP 8000-8100 192.0.2.0/24，端口 1–65535')
    return sorted(rules)

async def install_assist(rpc,instance,ip,script,progress):
    async def ecs(action,**params):
        return await rpc('ecs','2014-05-26',action,RegionId='cn-hongkong',**params)
    target={'InstanceId.1':instance}
    progress('等待云助手上线')
    for _ in range(36):
        data=await ecs('DescribeCloudAssistantStatus',**target)
        items=data['InstanceCloudAssistantStatusSet']['InstanceCloudAssistantStatus']
        if any(i['InstanceId']==instance and str(i.get('CloudAssistantStatus')).lower()=='true' for i in items):break
        await asyncio.sleep(5)
    else:raise web.HTTPConflict(text='云助手未上线，请检查 aliyun.service')
    rows=(await ecs('DescribeInstances',InstanceIds=json.dumps([instance])))['Instances']['Instance']
    if len(rows)!=1 or rows[0]['InstanceId']!=instance or rows[0]['Status']!='Running' or rows[0].get('EipAddress',{}).get('IpAddress')!=ip:
        raise web.HTTPConflict(text='实例或绑定 EIP 已变化，请重新同步')
    progress('云助手下发探针')
    job=await ecs('RunCommand',Type='RunShellScript',Name='CDT-bootstrap',CommandContent=script,
                  ContentEncoding='Base64',KeepCommand='false',Timeout=600,**target)
    ident=job['InvokeId']
    progress('云助手安装中',ident)
    for _ in range(125):
        await asyncio.sleep(5)
        data=await ecs('DescribeInvocationResults',InvokeId=ident,InstanceId=instance)
        for item in data['Invocation']['InvocationResults']['InvocationResult']:
            if item.get('InstanceId')!=instance:continue
            status=item.get('InvocationStatus')
            if status=='Success' and str(item.get('ExitCode',0))=='0':return True
            if status in ('Failed','PartialFailed','Success') and str(item.get('ExitCode'))=='21':return False
            if status in ('Failed','Stopped','Cancelled','Timeout','Success','PartialFailed','Terminated'):
                code=str(item.get('ExitCode',''))
                raise web.HTTPConflict(text='执行失败 '+status+' · '+(code if code.isdigit() else '未知退出码')+' · 查看 /var/log/cdt-bootstrap.log')
    raise web.HTTPConflict(text='执行结果超时，先核实云助手任务再重试')

async def cloud_network(rpc,kind,ticket,create,progress,rules=()):
    async def call(action,**kw):
        service,version=('ecs','2014-05-26') if action in ('AuthorizeSecurityGroup','DescribeSecurityGroupAttribute','DescribeAvailableResource','DescribeSecurityGroups','CreateSecurityGroup') else ('vpc','2016-04-28')
        return await rpc(service,version,action,RegionId='cn-hongkong',**kw)
    stock=await call('DescribeAvailableResource',DestinationResource='InstanceType',ResourceType='instance',
        InstanceType=kind,IoOptimized='optimized',InstanceChargeType='PostPaid',SpotStrategy='NoSpot')
    zones=sorted(z['ZoneId'] for z in stock['AvailableZones']['AvailableZone'] if z['Status']=='Available'
        and any(item['Value']==kind and item['Status']=='Available'
                for res in z['AvailableResources']['AvailableResource'] if res['Type']=='InstanceType'
                for item in res['SupportedResources']['SupportedResource']))
    if not zones:raise web.HTTPConflict(text='香港暂无该规格的普通按量实例库存')
    zone=zones[0]
    name='cdt-managed-'+zone
    async def find(action,plural,singular,**filters):
        data=await call(action,**filters)
        rows=data[plural][singular]
        if int(data['TotalCount'])>1:raise web.HTTPConflict(text=name+' 网络资源重名，请手动选择')
        return rows[0] if rows else None
    async def ready(action,plural,singular,**filters):
        for _ in range(30):
            row=await find(action,plural,singular,**filters)
            if row and row['Status']=='Available':return
            await asyncio.sleep(2)
        raise web.HTTPConflict(text='网络资源尚未就绪')
    v=await find('DescribeVpcs','Vpcs','Vpc',VpcName=name)
    if not v:
        if not create:return {}
        progress('创建专用 VPC')
        v=await call('CreateVpc',VpcName=name,CidrBlock='172.29.0.0/16',ClientToken=ticket+'-vpc')
    vid=v['VpcId']
    progress('检查专用网络',vid)
    await ready('DescribeVpcs','Vpcs','Vpc',VpcId=vid)
    sw=await find('DescribeVSwitches','VSwitches','VSwitch',VpcId=vid,ZoneId=zone,VSwitchName=name)
    sgname=name+('-'+hashlib.sha256(json.dumps(rules).encode()).hexdigest()[:16] if rules else '')
    sg=await find('DescribeSecurityGroups','SecurityGroups','SecurityGroup',VpcId=vid,SecurityGroupName=sgname)
    if not create and not (sw and sg):return {}
    if not sw:
        progress('创建交换机')
        sw=await call('CreateVSwitch',VpcId=vid,ZoneId=zone,VSwitchName=name,CidrBlock='172.29.1.0/24',ClientToken=ticket+'-sw')
    sid=sw['VSwitchId']
    progress('等待交换机',sid)
    await ready('DescribeVSwitches','VSwitches','VSwitch',VSwitchId=sid)
    if not sg:
        progress('创建安全组')
        sg=await call('CreateSecurityGroup',VpcId=vid,SecurityGroupName=sgname,ClientToken=ticket+'-sg')
        if rules:
            progress('配置专用安全组入站')
            for proto,ports,cidr in rules:
                await call('AuthorizeSecurityGroup',SecurityGroupId=sg['SecurityGroupId'],IpProtocol=proto,
                           PortRange=ports,SourceCidrIp=cidr,Policy='accept',Description='CDT managed')
    if rules and create:
        progress('核对专用安全组入站')
        expected=set(map(tuple,rules))
        for attempt in range(4):
            info=await call('DescribeSecurityGroupAttribute',SecurityGroupId=sg['SecurityGroupId'],Direction='ingress')
            actual={(p['IpProtocol'].lower(),p['PortRange'],p.get('SourceCidrIp')) for p in info['Permissions']['Permission']
                    if str(p.get('Policy','')).lower()=='accept' and str(p.get('Direction','')).lower()=='ingress'}
            missing=expected-actual
            if not missing:break
            if attempt<3:await asyncio.sleep(2)
        else:
            detail='；'.join(f"{proto.upper()} {ports.replace('/', '-')} {cidr}" for proto,ports,cidr in sorted(missing)[:3])
            if len(missing)>3:detail+=f' 等 {len(missing)} 条'
            raise web.HTTPConflict(text=f"{sg['SecurityGroupId']} 缺少入站：{detail}；未提交创建 ECS")
    progress('核对网络',sg['SecurityGroupId'])
    return dict(VSwitchId=sid,SecurityGroupId=sg['SecurityGroupId'])

def validate_release_time(value,now=None):
    when=dt.datetime.strptime(value,'%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
    now=now if now is not None else dt.datetime.now(dt.timezone.utc)
    year=now.year+3
    latest=now.replace(year=year,day=min(now.day,calendar.monthrange(year,now.month)[1]))
    if not now+dt.timedelta(minutes=30)<=when<=latest:
        raise web.HTTPBadRequest(text='自动释放时间必须在当前时间 30 分钟后至 3 年内，请重新选择')
    return when


def cloud_plan(form,image):
    if not image:raise web.HTTPBadRequest(text='请先设置全局共享镜像 ID')
    vsw,sg=[form.get(k,'').strip() for k in ('vsw','sg')]
    if (not re.fullmatch('m-[A-Za-z0-9]{1,80}',image) or ((vsw or sg) and
            not (re.fullmatch('vsw-[A-Za-z0-9]{1,80}',vsw) and re.fullmatch('sg-[A-Za-z0-9]{1,80}',sg)))):
        raise web.HTTPBadRequest(text='请检查镜像、交换机和安全组 ID')
    params=dict(ImageId=image,VSwitchId=vsw,SecurityGroupId=sg,InstanceType='ecs.e-c4m1.large',
        InstanceChargeType='PostPaid',SpotStrategy='NoSpot',
        PasswordInherit='true',Amount=1,InternetMaxBandwidthOut=0,
        **{'SystemDisk.Category':'cloud_essd','SystemDisk.PerformanceLevel':'PL0','SystemDisk.Size':2})
    if form.get('release_enabled')=='yes':
        value=form.get('release_at','').strip()
        try:
            if not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}',value):raise ValueError()
            when=dt.datetime.strptime(value,'%Y-%m-%dT%H:%M').replace(tzinfo=d.TZ)
            release=when.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        except (ValueError,OverflowError):
            raise web.HTTPBadRequest(text='请选择有效的北京时间作为自动释放时间') from None
        validate_release_time(release)
        params['AutoReleaseTime']=release
    return 'RunInstances',params

SHARED_REGION='cn-hongkong'
SHARED_MBPS=500
SHARED_BILLING='PayByTraffic'
SHARED_RETRY=300


class CloudBandwidth:
    """Only manage the account-scoped package and EIPs recorded by this panel."""
    def __init__(self,db,uid):
        self.db,self.uid=db,uid

    def own(self):
        return self.db.execute('SELECT * FROM cloud_bandwidth WHERE uid=?',(self.uid,)).fetchone()

    def tracks(self,ecs,alloc,ip):
        return bool(self.db.execute('SELECT 1 FROM cloud_bandwidth_eips WHERE uid=? AND ecs=? AND alloc=? AND ip=?',
                                    (self.uid,ecs,alloc,ip)).fetchone())

    def track(self,ecs,alloc,ip):
        if not re.fullmatch(r'eip-[A-Za-z0-9]{1,80}',alloc):raise web.HTTPConflict(text='EIP 标识未确认')
        ipv4(ip)
        if not self.tracks(ecs,alloc,ip):
            self.db.execute('PRAGMA synchronous=FULL')
            try:self.db.execute('INSERT INTO cloud_bandwidth_eips(uid,ecs,alloc,ip) VALUES(?,?,?,?)',(self.uid,ecs,alloc,ip))
            finally:self.db.execute('PRAGMA synchronous=NORMAL')

    def forget(self,alloc):
        self.db.execute('DELETE FROM cloud_bandwidth_eips WHERE uid=? AND alloc=?',(self.uid,alloc))

    @staticmethod
    async def call(rpc,action,**kwargs):
        return await rpc('vpc','2016-04-28',action,RegionId=SHARED_REGION,**kwargs)

    async def describe(self,rpc,owned):
        name='cdt-hk500-'+owned['token']
        lookup=dict(BandwidthPackageId=owned['package']) if owned['package'] else dict(Name=name)
        try:data=await self.call(rpc,'DescribeCommonBandwidthPackages',**lookup)
        except web.HTTPBadGateway as exc:
            if owned['package'] and 'HTTP 404 · InvalidBandwidthPackageId.NotFound ·' in exc.text:return None
            raise
        rows=(data.get('CommonBandwidthPackages') or {}).get('CommonBandwidthPackage',[])
        if not isinstance(rows,list) or data.get('NextToken') or int(data['TotalCount'])!=len(rows) or len(rows)>1:
            raise web.HTTPConflict(text='共享带宽查询结果不唯一')
        if not rows:return None
        row=rows[0]
        package=row['BandwidthPackageId']
        if (not re.fullmatch(r'cbwp-[A-Za-z0-9]{1,80}',package) or owned['package'] and owned['package']!=package
                or (row.get('Name'),row.get('RegionId'),row.get('InstanceChargeType'),row.get('ISP'))!=(
                    name,SHARED_REGION,'PostPaid','BGP')
                or row.get('InternetChargeType') not in (SHARED_BILLING,'PayByDominantTraffic')
                or str(row.get('Bandwidth'))!=str(SHARED_MBPS)):
            raise web.HTTPConflict(text='共享带宽归属、线路或计费配置不符，未改动')
        return row

    @staticmethod
    def members(row,joining=False):
        addresses=row.get('PublicIpAddresses')
        entries=addresses.get('PublicIpAddresse',[]) if isinstance(addresses,dict) else [] if joining and addresses is None else None
        if not isinstance(entries,list) or any(not isinstance(r,dict) or not (r.get('IpInstanceId') or r.get('AllocationId')) for r in entries):
            raise web.HTTPConflict(text='共享带宽成员列表不完整，未改动')
        return entries

    async def ready(self,rpc,owned):
        for attempt in range(12):
            row=await self.describe(rpc,owned)
            if row and row.get('Status')=='Available':
                if not owned['package']:
                    self.db.execute('UPDATE cloud_bandwidth SET package=? WHERE uid=? AND token=?',
                                    (row['BandwidthPackageId'],self.uid,owned['token']))
                return row
            if attempt<11:await asyncio.sleep(2)
        raise web.HTTPConflict(text='共享带宽创建或状态未确认，请核对，不会另建一份')

    async def ensure(self,rpc):
        owned=self.own()
        if owned:return await self.ready(rpc,owned)
        token=secrets.token_hex(16)
        self.db.execute('PRAGMA synchronous=FULL')
        try:self.db.execute('INSERT INTO cloud_bandwidth(uid,token) VALUES(?,?)',(self.uid,token))
        finally:self.db.execute('PRAGMA synchronous=NORMAL')
        try:
            data=await self.call(rpc,'CreateCommonBandwidthPackage',Bandwidth=SHARED_MBPS,ISP='BGP',
                                 InternetChargeType=SHARED_BILLING,Name='cdt-hk500-'+token,ClientToken=token)
        except web.HTTPBadGateway as exc:
            if any(code in exc.text for code in (' · OperationFailed.OpenCdtServiceFirst ·',' · OperationFailed.UpgradeCdtServiceFirst ·')):
                self.db.execute('DELETE FROM cloud_bandwidth WHERE uid=? AND token=?',(self.uid,token))
                raise web.HTTPConflict(text='请先在阿里云 CDT 控制台启用共享带宽的按 CDT 计费；没有切换其他计费方式') from None
            raise
        package=data['BandwidthPackageId']
        if not re.fullmatch(r'cbwp-[A-Za-z0-9]{1,80}',package):raise web.HTTPConflict(text='共享带宽返回标识不明，停止重试创建')
        self.db.execute('UPDATE cloud_bandwidth SET package=? WHERE uid=? AND token=?',(package,self.uid,token))
        return await self.ready(rpc,self.own())

    async def eip(self,rpc,alloc,ip):
        data=await self.call(rpc,'DescribeEipAddresses',AllocationId=alloc)
        rows=(data.get('EipAddresses') or {}).get('EipAddress')
        if str(data.get('TotalCount'))=='0' and rows in (None,[]):return None
        if not isinstance(rows,list):raise web.HTTPConflict(text='EIP 查询结果不完整')
        if not rows:return None
        if len(rows)!=1 or (rows[0].get('AllocationId'),rows[0].get('IpAddress'))!=(alloc,ip):
            raise web.HTTPConflict(text='共享带宽 EIP 归属未确认')
        return rows[0]

    async def join_existing(self,rpc,ecs,ip,ticket):
        reply=await rpc('ecs','2014-05-26','DescribeInstances',RegionId=SHARED_REGION,InstanceIds=json.dumps([ecs]))
        rows=reply['Instances']['Instance']
        if int(reply['TotalCount'])!=1 or len(rows)!=1 or rows[0].get('InstanceId')!=ecs:
            raise web.HTTPConflict(text='香港实例归属未核实，请先同步')
        m=rows[0]
        address=m.get('EipAddress') or {}
        alloc=address.get('AllocationId') or ''
        if (m.get('Status') not in ('Running','Stopped') or m.get('InstanceChargeType')!='PostPaid'
                or address.get('IpAddress')!=ip or not re.fullmatch(r'eip-[A-Za-z0-9]{1,80}',alloc)):
            raise web.HTTPConflict(text='须为绑定当前 EIP 的香港按量实例，请先同步')
        return await self.join(rpc,ecs,alloc,ip,ticket,existing=True)

    async def join(self,rpc,ecs,alloc,ip,ticket,available=False,existing=False):
        eip=await self.eip(rpc,alloc,ip)
        if (not eip or (eip.get('ChargeType'),eip.get('ISP'))!=('PostPaid','BGP')
                or (available and (eip.get('Status')!='Available' or eip.get('InstanceId')))
                or (not available and (eip.get('Status')!='InUse' or eip.get('InstanceId')!=ecs))):
            raise web.HTTPConflict(text='EIP 不是当前任务可操作的香港按量 BGP 地址')
        if eip.get('BandwidthPackageId') and (not self.own() or eip['BandwidthPackageId']!=self.own()['package']):
            raise web.HTTPConflict(text='EIP 已在其他共享带宽，不接管')
        if existing and not eip.get('BandwidthPackageId') and eip.get('InternetChargeType')!='PayByTraffic':
            raise web.HTTPConflict(text='现有 EIP 不是按流量计费，未改动')
        self.track(ecs,alloc,ip)
        package=(await self.ensure(rpc))['BandwidthPackageId']
        owned=self.own()
        found=lambda r:(r.get('IpInstanceId') or r.get('AllocationId'))==alloc
        row=await self.describe(rpc,owned)
        if row and not any(found(m) for m in self.members(row,joining=True)) and eip.get('BandwidthPackageId')!=package:
            token=hashlib.sha256((package+':'+alloc).encode()).hexdigest()[:40] if existing else ticket+'-bw-add'
            await self.call(rpc,'AddCommonBandwidthPackageIp',BandwidthPackageId=package,IpInstanceId=alloc,
                            IpType='EIP',ClientToken=token)
        for attempt in range(12):
            row=await self.describe(rpc,owned)
            if row and any(found(m) and m.get('BandwidthPackageIpRelationStatus')=='BINDED' for m in self.members(row)):
                return package
            if attempt<11:await asyncio.sleep(2)
        raise web.HTTPConflict(text='EIP 加入共享带宽尚未核实，不重复创建')

    def guard(self,ecs,alloc,ip,eip):
        package=eip.get('BandwidthPackageId')
        owned=self.own()
        if package and (not owned or package!=owned['package'] or not self.tracks(ecs,alloc,ip)):
            raise web.HTTPConflict(text='EIP 在未托管的共享带宽，未改动，请先核对')

    async def leave(self,rpc,ecs,alloc,ip,ticket):
        eip=await self.eip(rpc,alloc,ip)
        if not eip:return
        self.guard(ecs,alloc,ip,eip)
        package=eip.get('BandwidthPackageId')
        if not package:return
        if not await self.describe(rpc,self.own()):
            raise web.HTTPConflict(text='共享带宽归属未确认，未移出 EIP')
        await self.call(rpc,'RemoveCommonBandwidthPackageIp',BandwidthPackageId=package,IpInstanceId=alloc,
                        IpType='EIP',ClientToken=ticket+'-bw-remove')
        for attempt in range(10):
            current=await self.eip(rpc,alloc,ip)
            if not current or not current.get('BandwidthPackageId'):return
            if current['BandwidthPackageId']!=package:raise web.HTTPConflict(text='EIP 带宽包发生变化')
            if attempt<9:await asyncio.sleep(2)
        raise web.HTTPConflict(text='EIP 移出共享带宽未确认')

    async def delete_empty(self,rpc):
        owned=self.own()
        if not owned or self.db.execute('SELECT 1 FROM cloud_bandwidth_eips WHERE uid=?',(self.uid,)).fetchone():return False
        row=await self.describe(rpc,owned)
        if not row and not owned['package']:return False
        if row:
            if row.get('Status')!='Available' or self.members(row):return False
            # Never force deletion: a member can be added concurrently outside the panel.
            await self.call(rpc,'DeleteCommonBandwidthPackage',BandwidthPackageId=row['BandwidthPackageId'],Force='false')
            if await self.describe(rpc,dict(owned,package=row['BandwidthPackageId'])):return False
        self.db.execute('DELETE FROM cloud_bandwidth WHERE uid=? AND token=?',(self.uid,owned['token']))
        return True

    async def orphan(self,rpc,ecs,alloc,ip,ticket,clear):
        reply=await rpc('ecs','2014-05-26','DescribeInstances',RegionId=SHARED_REGION,InstanceIds=json.dumps([ecs]))
        if int(reply['TotalCount'])!=0 or reply['Instances']['Instance']:return False
        eip=await self.eip(rpc,alloc,ip)
        if eip:
            if (eip.get('Status')!='Available' or eip.get('InstanceId') or eip.get('ChargeType')!='PostPaid'):return False
            self.guard(ecs,alloc,ip,eip)
            if not await clear():return False
            await self.leave(rpc,ecs,alloc,ip,ticket)
            eip=await self.eip(rpc,alloc,ip)
            if eip:
                if eip.get('Status')!='Available' or eip.get('InstanceId') or eip.get('BandwidthPackageId'):return False
                if not await clear():return False
                await self.call(rpc,'ReleaseEipAddress',AllocationId=alloc)
                if await self.eip(rpc,alloc,ip):return False
        self.forget(alloc)
        return True


async def attach_public_ip(rpc,instance,ticket,progress):
    async def vpc(action,**kwargs):
        return await rpc('vpc','2016-04-28',action,RegionId='cn-hongkong',**kwargs)
    progress('等待 ECS 运行')
    for _ in range(45):
        data=await rpc('ecs','2014-05-26','DescribeInstances',RegionId='cn-hongkong',InstanceIds=json.dumps([instance]))
        rows=data['Instances']['Instance']
        if len(rows)==1 and rows[0]['InstanceId']==instance and rows[0]['Status']=='Running':
            if rows[0].get('EipAddress',{}).get('IpAddress') or rows[0].get('PublicIpAddress',{}).get('IpAddress'):
                raise web.HTTPConflict(text='已有公网地址，未申请新地址')
            break
        await asyncio.sleep(4)
    else:raise web.HTTPConflict(text='ECS 未就绪，未申请 EIP')
    progress('申请 EIP')
    data=await vpc('AllocateEipAddress',InstanceChargeType='PostPaid',InternetChargeType='PayByTraffic',
                   ISP='BGP',Bandwidth='200',ClientToken=ticket+'-alloc')
    allocation=data['AllocationId']
    progress('等待 EIP 可用',allocation)
    async def wait_for_state(state):
        for _ in range(30):
            data=await vpc('DescribeEipAddresses',AllocationId=allocation)
            items=data['EipAddresses']['EipAddress']
            if len(items)==1 and items[0]['AllocationId']==allocation:
                item=items[0]
                if item.get('InstanceId') not in (None,'',instance):
                    raise web.HTTPConflict(text='EIP 归属不符')
                if item['Status']==state and (state=='Available' or item.get('InstanceId')==instance):
                    return item
            await asyncio.sleep(3)
        raise web.HTTPConflict(text='EIP 状态未确认')
    await wait_for_state('Available')
    progress('绑定并核对 EIP')
    await vpc('AssociateEipAddress',InstanceId=instance,InstanceType='EcsInstance',
              AllocationId=allocation,ClientToken=ticket+'-bind')
    bound=await wait_for_state('InUse')
    return str(ipaddress.IPv4Address(bound['IpAddress']))

async def cdt_instances(rpc):
    states=set()
    for page in range(1,11):
        result=await rpc('business','2017-12-14','QueryAvailableInstances',
                         ProductCode='cdt',PageNum=page,PageSize=300)
        if str(result.get('Success')).lower()!='true':
            code=str(result.get('Code',''))
            raise web.HTTPUnprocessableEntity(text=code if re.fullmatch('[a-zA-Z0-9_.-]{1,80}',code) else '查询失败')
        data=result['Data']
        items=data.get('InstanceList') or []
        for row in items:
            if row.get('ProductCode')=='cdt':
                states.add((row.get('ProductType') or 'cdt',row.get('Status') or '未知',row.get('SubStatus') or '—'))
        if page*300>=int(data.get('TotalCount',len(items))):return sorted(states)
    raise web.HTTPUnprocessableEntity(text='结果过多，未完成查询')


def cloud_bill_report():
    return dict(states=[],rows=[],public=False,eip=False,total=None,received=0,matched=0,instance_error='',bill_error='')

def cloud_health_label(states):
    if not states:return '未查到'
    codes={v for _,status,sub in states for v in (status,sub)}
    for code,label in [('Expired','已停服'),('BandwidthLimited','已受限'),('WaitForLimit','即将受限'),('WaitForExpire','即将停服'),('Creating','创建中')]:
        if code in codes:return label
    return '正常' if codes<= {'Normal','—'} and all(s=='Normal' for _,s,_ in states) else '未知'

async def cdt_bill(rpc,uid,cycle):
    from decimal import Decimal
    params=dict(BillingCycle=cycle,ProductCode='cdt',BillOwnerId=uid,IsBillingItem='true',
                IsHideZeroCharge='false',Granularity='MONTHLY',MaxResults=300)
    internet={'internet_traffic','ecs_out_bytes','eip_out_bytes','clb_out_bytes','cbwp_out_bytes','ipv6_out_bytes'}
    groups={}
    seen=set()
    received=matched=0
    while True:
        reply=await rpc('business','2017-12-14','DescribeInstanceBill',**params)
        if str(reply.get('Success')).lower()!='true':
            code=str(reply.get('Code',''))
            raise web.HTTPUnprocessableEntity(text='账单查询失败：'+(code if re.fullmatch('[a-zA-Z0-9_.-]{1,80}',code) else '未知错误'))
        data=reply['Data']
        received+=len(data['Items'])
        for r in data['Items']:
            if str(r.get('OwnerID') or uid)!=uid or r.get('ProductCode')!='cdt':continue
            matched+=1
            key=(r.get('BillingItemCode') or '未知',r.get('Region') or '未区分',r.get('UsageUnit') or '—')
            raw=str(r.get('Usage',''))
            prev=groups.get(key,Decimal(0))
            groups[key]=prev+Decimal(raw) if prev is not None and re.fullmatch(r'[0-9]+(?:[.][0-9]+)?',raw) else None
        token=data.get('NextToken')
        if not token:break
        if token in seen:raise web.HTTPUnprocessableEntity(text='账单分页异常，未展示不完整数据')
        seen.add(token)
        params['NextToken']=token
    rows=[(code,region,unit,qty) for (code,region,unit),qty in sorted(groups.items())]
    public=[qty for code,_,unit,qty in rows if code.lower() in internet and unit.upper()=='GB']
    return dict(received=received,matched=matched,rows=rows,public=any(k[0].lower() in internet for k in groups),
                eip=any(k[0].lower()=='eip_out_bytes' for k in groups),
                total=sum(public) if public and None not in public else None)


def archive_cloud_nodes(db,now):
    db.execute("""UPDATE nodes SET phase='retired',archived_at=?,cloud_drain=0,ny_until=0,note='阿里云已释放'
        WHERE cloud_gone IS NOT NULL AND phase='waiting' AND rid IS NULL AND alias_id IS NULL
              AND old_ip IS NULL AND attempted=0""",(now,))


def cloud_release_at(value):
    if value:
        try:
            when=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
            if when.tzinfo:return int(when.timestamp())
        except (ValueError,OverflowError):pass
    return None


def reconcile_cloud_nodes(db,uid,rows,now):
    by_id={r[0]:r for r in rows}
    for node,digest,ecs,seen,missing in db.execute("""SELECT n.id,p.digest,p.ecs,n.seen,n.cloud_missing
        FROM cloud_probe p JOIN nodes n ON n.id=p.node AND n.token=p.digest
        WHERE p.uid=? AND n.phase!='retired' AND n.cloud_gone IS NULL""",(uid,)).fetchall():
        r=by_id.get(ecs)
        if r:
            payg=r[5] if len(r)>5 else None
            due=cloud_release_at(r[4]) if len(r)>4 else None
            db.execute("""UPDATE nodes SET cloud_missing=NULL,
                cloud_kind=coalesce(?,cloud_kind),cloud_due=CASE WHEN ? IS NOT NULL THEN ? ELSE cloud_due END
                WHERE id=? AND token=?""",
                (None if payg is None else 'payg' if payg else 'other',payg,due,node,digest))
        elif seen and seen<=now-180:
            if db.execute("SELECT 1 FROM cloud_auto WHERE uid=? AND ecs=? AND node=? AND ticket!='' AND deleting=1",
                          (uid,ecs,node)).fetchone():continue
            if missing is not None and now-missing>=60:
                if db.execute("UPDATE nodes SET cloud_gone=?,cloud_drain=1 WHERE id=? AND token=? AND seen=?",
                              (now,node,digest,seen)).rowcount:
                    db.execute("""UPDATE cloud_create_guard SET state='cleared' WHERE state='accepted' AND ecs=?
                        AND ticket IN (SELECT ticket FROM cloud_jobs WHERE uid=?)""",(ecs,uid))
                    db.execute("UPDATE cloud_auto SET note='ECS 已释放，请核对独立 EIP' WHERE uid=? AND ecs=? AND node=? AND ticket!=''",
                               (uid,ecs,node))
                    db.execute('INSERT INTO cloud_jobs VALUES(?,?,?,?,?)',(secrets.token_hex(16),uid,'CloudGone',now,
                               f'{ecs} · 阿里云已释放 · 节点 #{node} 归档（有解析记录时先清退）'))
            elif missing is None:
                db.execute("UPDATE nodes SET cloud_missing=? WHERE id=? AND token=?",(now,node,digest))
    archive_cloud_nodes(db,now)


async def check_loss(db,cloud_key,bindings,submitting,now,inventory=None,gate=None):
    inventory=inventory or aliyun_inventory
    pending=db.execute("""SELECT p.node,p.uid,a.encrypted FROM cloud_probe p
        JOIN nodes n ON n.id=p.node AND n.token=p.digest
        JOIN aliyun_accounts a ON a.uid=p.uid
        LEFT JOIN cloud_loss l ON l.node=n.id
        WHERE n.phase!='retired' AND n.cloud_gone IS NULL AND n.seen>0
          AND (n.seen<=? OR n.cloud_kind IS NULL)
          AND coalesce(l.seen,0)<=?
        ORDER BY coalesce(l.seen,0),n.seen>? ASC,n.seen""",(now-180,now-60,now-180)).fetchall()
    for node,uid,encrypted in pending:
        if uid in bindings or uid in submitting:continue
        db.execute("INSERT OR REPLACE INTO cloud_loss VALUES(?,?)",(node,now))
        submitting.add(uid)
        try:
            creds=reseller.credentials(cloud_key,token=encrypted)
            trace=CLOUD_TRACE.set(('',uid,'失联核对'))
            try:account,rows=await asyncio.wait_for(inventory(*creds),45)
            finally:CLOUD_TRACE.reset(trace)
            if account!=uid:raise ValueError()
            def apply():
                if db.execute("""UPDATE aliyun_accounts SET inventory=?,stamp=? WHERE uid=? AND encrypted=?
                    AND EXISTS(SELECT 1 FROM nodes n JOIN cloud_probe p ON p.node=n.id AND p.digest=n.token
                               WHERE n.id=? AND p.uid=? AND n.phase!='retired')""",
                    (json.dumps(rows),dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S'),uid,encrypted,node,uid)).rowcount:
                    reconcile_cloud_nodes(db,uid,rows,now)
            if gate is None:apply()
            else:
                async with gate:apply()
        except Exception as exc:print('阿里云失联核实失败',uid,node,type(exc).__name__,flush=True)
        finally:submitting.discard(uid)
        break

CLOUD_ACTIVE=('Running','Starting','Pending')
CLOUD_HARD_BYTES=195*d.GB
CLOUD_SYNC_INTERVAL=3600
CLOUD_SWAP_INTERVAL=60
CLOUD_SWAP_BILLING_RETRY=15*60

def cloud_probe_blocked(db,cycle,exit_gb):
    return {uid for uid, in db.execute("""SELECT uid FROM cloud_month_exit WHERE cycle=?
        UNION SELECT uid FROM cloud_usage WHERE cycle=? GROUP BY uid HAVING sum(used)>=?""",
        (cycle,cycle,min(exit_gb*d.GB,CLOUD_HARD_BYTES)))}

def auto_create_enabled(c):
    return c.get('monthly') and c.get('create') and c.get('payg_confirmed') is True


def traffic_only(r):
    return 'traffic_only' in r.keys() and bool(r['traffic_only'])

def auto_due(r,c):
    times=[]
    if c.get('timer') and not traffic_only(r):times.append(r['born']+3600*c['hours'])
    if c.get('traffic') and r['stopped']:times.append(r['stopped']+60*c['delay'])
    return min(times,default=0)

class CloudSwapBillingSkip(web.HTTPConflict):
    pass


def cloud_standard_payg(instance):
    charge,spot=instance.get('InstanceChargeType'),instance.get('SpotStrategy')
    if charge=='PrePaid' or spot in ('SpotAsPriceGo','SpotWithPriceLimit'):return False
    if charge=='PostPaid' and spot=='NoSpot':return True
    return None


async def manual_resource(rpc,action,instance,old,ticket,log,changed,before_swap=None,auto=False,billing_checked=None,bandwidth=None):
    async def call(name,**kw):
        svc,ver=('vpc','2016-04-28') if 'Eip' in name else ('ecs','2014-05-26')
        return await rpc(svc,ver,name,RegionId='cn-hongkong',**kw)
    async def machine():
        data=await call('DescribeInstances',InstanceIds=json.dumps([instance]))
        rows=data['Instances']['Instance']
        if int(data['TotalCount'])!=len(rows) or len(rows)>1 or (rows and rows[0]['InstanceId']!=instance):
            raise web.HTTPConflict(text='实例归属不明确')
        return rows[0] if rows else None
    async def address(key):
        rows=(await call('DescribeEipAddresses',AllocationId=key))['EipAddresses']['EipAddress']
        if not rows:return None
        if len(rows)!=1 or rows[0]['AllocationId']!=key:raise web.HTTPConflict(text='EIP 归属不明确')
        return rows[0]
    async def wait(read,ok):
        for _ in range(36):
            item=await read()
            if ok(item):return item
            await asyncio.sleep(5)
        raise web.HTTPConflict(text='等待云端状态超时')
    m=await machine()
    if action=='swap' and auto:
        if not m:raise CloudSwapBillingSkip(text='未查到目标实例，暂不换址')
        billing=cloud_standard_payg(m)
        if billing_checked:billing_checked(billing)
        if billing is None:raise CloudSwapBillingSkip(text='云端未返回可核实的普通按量类型，暂不换址')
        if not billing:raise CloudSwapBillingSkip(text='云端已确认不是普通按量实例，跳过换址')
    if not m or m.get('InstanceChargeType')!='PostPaid' or m['Status'] not in ('Running','Stopped'):
        raise web.HTTPConflict(text='仅支持运行中或已停止的按量实例')
    link=m.get('EipAddress') or {}
    key=link.get('AllocationId')
    if not key or link.get('IpAddress')!=old:raise web.HTTPConflict(text='不是绑定的 EIP 或地址已变，请同步')
    def bound(e):
        return e and e['IpAddress']==old and e['Status']=='InUse' and e.get('InstanceId')==instance
    prior=await address(key)
    if not bound(prior) or prior.get('ChargeType')!='PostPaid':
        raise web.HTTPConflict(text='仅支持当前实例独占的按量 EIP')
    if bandwidth:bandwidth.guard(instance,key,old,prior)
    elif prior.get('BandwidthPackageId'):raise web.HTTPConflict(text='EIP 在未托管的共享带宽，未改动')
    tracked=bandwidth and bandwidth.tracks(instance,key,old)
    log('核实原地址 '+key)
    async def free(k):
        return await wait(lambda:address(k),lambda e:e and e['Status']=='Available' and not e.get('InstanceId'))
    async def bind(k,suffix):
        await call('AssociateEipAddress',InstanceId=instance,InstanceType='EcsInstance',AllocationId=k,ClientToken=ticket+suffix)
        return await wait(lambda:address(k),lambda e:e and e['Status']=='InUse' and e.get('InstanceId')==instance)
    if action=='swap':
        if m['Status']!='Running' or prior.get('ISP')!='BGP' or prior.get('InternetChargeType')!='PayByTraffic':
            raise web.HTTPConflict(text='换址仅支持运行中的普通 BGP 按流量 EIP')
        if auto and m.get('AutoReleaseTime'):
            due=cloud_release_at(m['AutoReleaseTime'])
            if due is None or due-time.time()<=86400:raise web.HTTPConflict(text='云端计划释放剩余不足 24 小时或无法核实')
        if before_swap:await before_swap('allocate')
        log('申请同带宽 EIP')
        new=(await call('AllocateEipAddress',InstanceChargeType='PostPaid',InternetChargeType='PayByTraffic',
                        ISP='BGP',Bandwidth='200' if tracked else prior['Bandwidth'],ClientToken=ticket+'-new'))['AllocationId']
        log('新 EIP '+new)
        fresh=await free(new)
        if tracked:
            package=await bandwidth.join(rpc,instance,new,fresh['IpAddress'],ticket,available=True)
            log('新 EIP 已加入 500 Mbps 共享带宽 '+package)
        if not bound(await address(key)):raise web.HTTPConflict(text='旧绑定变化，核对新 EIP')
        if before_swap:await before_swap('detach',fresh['IpAddress'])
        log('切换绑定')
        try:
            await call('UnassociateEipAddress',AllocationId=key,InstanceId=instance,InstanceType='EcsInstance',ClientToken=ticket+'-detach')
            await free(key)
            result=await bind(new,'-bind')
            if result['IpAddress']!=fresh['IpAddress']:raise web.HTTPConflict(text='新地址不匹配')
            await wait(machine,lambda row:row and row.get('EipAddress',{}).get('AllocationId')==new)
        except Exception:
            log('绑定结果异常，核实回退条件')
            a,b=await address(key),await address(new)
            current=await machine()
            if (a and b and current and a['Status']==b['Status']=='Available' and not a.get('InstanceId')
                    and not b.get('InstanceId') and not current.get('EipAddress',{}).get('AllocationId')):
                await bind(key,'-restore')
                log('已回绑旧地址，请核对空闲新 EIP')
            raise
        changed(new,result['IpAddress'])
        log('已绑定 '+result['IpAddress'])
    else:
        if m['Status']=='Running':
            log('正常停机')
            await call('StopInstance',InstanceId=instance,ForceStop='false')
        stopped=await wait(machine,lambda item:item and item['Status']=='Stopped')
        if stopped.get('EipAddress',{}).get('AllocationId')!=key or not bound(await address(key)):
            raise web.HTTPConflict(text='停机后绑定发生变化')
        log('释放实例')
        await call('DeleteInstance',InstanceId=instance,Force='false')
        await wait(machine,lambda item:item is None)
        log('已确认实例释放')
    idle=await free(key)
    if idle['IpAddress']!=old:raise web.HTTPConflict(text='旧 EIP 信息变化')
    if tracked:await bandwidth.leave(rpc,instance,key,old,ticket)
    log('释放旧 EIP')
    await call('ReleaseEipAddress',AllocationId=key)
    await wait(lambda:address(key),lambda e:e is None)
    if tracked:bandwidth.forget(key)
    if action=='dispose':changed(None,None)
    if tracked and action=='dispose':
        try:
            if await bandwidth.delete_empty(rpc):log('空共享带宽已删除')
            elif bandwidth.own():log('共享带宽保留，空包由后台复核清理')
        except Exception:log('ECS 和 EIP 已释放，空共享带宽待后台复核')
    log('已核实完成')

def cloud_traffic_sources(db,now,node=None):
    # A missed final report is recoverable only with existing authenticated probe threshold evidence.
    sql="""SELECT n.id,n.ip,n.token,p.uid,p.ecs,a.encrypted FROM cloud_probe p
        JOIN nodes n ON n.id=p.node AND n.token=p.digest JOIN aliyun_accounts a ON a.uid=p.uid
        LEFT JOIN cloud_stop_reports q ON q.node=n.id AND q.digest=n.token AND q.cycle=n.cycle
        WHERE n.phase!='retired' AND n.cloud_gone IS NULL AND n.old_ip IS NULL
        AND (q.stamp IS NOT NULL AND q.stamp>=n.seen OR n.seen>0 AND n.seen<=?
             AND (n.reached_at IS NOT NULL OR n.used>=n.exit_gb*1000000000 OR n.used>=195000000000))"""
    params=[now-180]
    if node is not None:sql+=' AND n.id=?';params.append(node)
    return db.execute(sql+' ORDER BY n.id',params).fetchall()

async def traffic_stopped_eip(rpc,instance,public_ip):
    reply=await rpc('ecs','2014-05-26','DescribeInstances',RegionId='cn-hongkong',InstanceIds=json.dumps([instance]))
    machines=reply['Instances']['Instance']
    if int(reply['TotalCount'])!=1 or len(machines)!=1:return None
    m=machines[0]
    e=m.get('EipAddress') or {}
    alloc=e.get('AllocationId') or ''
    if (m['InstanceId']!=instance or m['Status']!='Stopped' or m.get('InstanceChargeType')!='PostPaid'
            or m.get('SpotStrategy') not in ('NoSpot','SpotAsPriceGo') or e.get('IpAddress')!=public_ip
            or not re.fullmatch('eip-[A-Za-z0-9]{1,80}',alloc)):return None
    reply=await rpc('vpc','2016-04-28','DescribeEipAddresses',RegionId='cn-hongkong',AllocationId=alloc)
    rows=reply['EipAddresses']['EipAddress']
    if len(rows)!=1:return None
    ip=rows[0]
    if (ip.get('AllocationId'),ip.get('IpAddress'),ip.get('InstanceId'),ip.get('Status'),ip.get('ChargeType'))!=(
            alloc,public_ip,instance,'InUse','PostPaid'):return None
    return alloc

async def recycle(rpc,r,allowed,bandwidth=None):
    ecs,alloc=r['ecs'],r['alloc']
    async def call(action,**kw):
        svc,ver=('vpc','2016-04-28') if 'Eip' in action else ('ecs','2014-05-26')
        return await rpc(svc,ver,action,RegionId='cn-hongkong',**kw)
    data=await call('DescribeInstances',InstanceIds=json.dumps([ecs]))
    machines=data['Instances']['Instance']
    if len(machines)!=data['TotalCount'] or len(machines)>1:return '实例查询异常'
    ips=(await call('DescribeEipAddresses',AllocationId=alloc))['EipAddresses']['EipAddress']
    if not ips and not machines and r['deleting']:
        if bandwidth and bandwidth.tracks(ecs,alloc,r['ip']):bandwidth.forget(alloc)
        return '已释放'
    if len(ips)!=1 or ips[0]['AllocationId']!=alloc or ips[0]['IpAddress']!=r['ip']:return '请核实 EIP'
    ip=ips[0]
    if bandwidth:bandwidth.guard(ecs,alloc,r['ip'],ip)
    elif ip.get('BandwidthPackageId'):return 'EIP 在未托管共享带宽，未改动'
    if traffic_only(r) and ip.get('ChargeType')!='PostPaid':return 'EIP 计费类型不符'
    if machines:
        m=machines[0]
        e=m.get('EipAddress') or {}
        if traffic_only(r) and (e.get('AllocationId')!=alloc or e.get('IpAddress')!=r['ip']):
            return 'ECS 的 EIP 绑定已变化'
        if (m['InstanceId']!=ecs or m.get('InstanceChargeType')!='PostPaid' or m.get('SpotStrategy') not in ('NoSpot','SpotAsPriceGo')
                or ip.get('InstanceId')!=ecs or ip['Status']!='InUse'):return '资源绑定不符'
        if m['Status']=='Running':
            if r['stopped']:return '运行中，核对关机'
            if allowed('stop'):await call('StopInstance',InstanceId=ecs,ForceStop='false')
            return '等待停机'
        if m['Status']!='Stopped':return '等待状态稳定'
        if allowed('delete'):await call('DeleteInstance',InstanceId=ecs,Force='false')
        return '已停止'
    if not r['deleting']:return '实例缺失，请核实'
    if ip.get('InstanceId') or ip['Status']!='Available':return '等待 EIP 解绑'
    if allowed('release'):
        if bandwidth and bandwidth.tracks(ecs,alloc,r['ip']):await bandwidth.leave(rpc,ecs,alloc,r['ip'],r['ticket'])
        if allowed('release'):await call('ReleaseEipAddress',AllocationId=alloc)
    return '核实 EIP 释放'

CDT_GB=1024**3

def cdt_overseas_bytes(data):
    rows=data.get('TrafficDetails') if isinstance(data,dict) and not data.get('NextToken') and not data.get('Code') else None
    total=0
    if isinstance(rows,list):
        for row in rows:
            if not isinstance(row,dict):break
            region=row.get('BusinessRegionId')
            amount=row.get('Traffic')
            if not isinstance(region,str) or not re.fullmatch('[a-z]{2}(?:-[a-z0-9]+)+',region):break
            if type(amount) not in (int,float) or not 0<=amount<2**63 or int(amount)!=amount:break
            if not region.startswith('cn-') or region in ('cn-hongkong','cn-macao','cn-macau','cn-taiwan'):
                total+=int(amount)
        else:
            if total<2**63:return total
    raise web.HTTPBadGateway(text='CDT 用量返回不完整，未更新数据')

def cloud_balance_error(code,rid=''):
    if code in ('NotAuthorized','NoPermission','Forbidden','AccessDenied'):
        return web.HTTPForbidden(text='没有查询余额的权限，请核对 RAM 权限 bss:DescribeAcccount')
    if code=='NotApplicable':return web.HTTPUnprocessableEntity(text='该账号类型不支持此余额接口，请到阿里云费用中心核对')
    if code=='AuthSiteFail':return web.HTTPUnprocessableEntity(text='账号所属站点与国际站余额接口不匹配')
    code=code if re.fullmatch('[A-Za-z0-9_.-]{1,80}',str(code)) else 'Unknown'
    rid=rid if re.fullmatch('[A-Za-z0-9-]{1,80}',str(rid)) else '—'
    return web.HTTPBadGateway(text=f'阿里云余额查询失败 · {code} · RequestId {rid}')

def cloud_balance_report(reply):
    if not isinstance(reply,dict):raise web.HTTPBadGateway(text='余额接口返回格式异常')
    if str(reply.get('Success')).lower()!='true':
        raise cloud_balance_error(reply.get('Code'),reply.get('RequestId'))
    data=reply.get('Data')
    if not isinstance(data,dict):raise web.HTTPBadGateway(text='余额接口没有返回数据')
    currency=data.get('Currency')
    values={}
    for key,field in [('cash','AvailableCashAmount'),('available','AvailableAmount'),('credit','CreditAmount')]:
        amount=str(data.get(field,''))
        values[key]=amount if re.fullmatch(r'-?[0-9]{1,30}(?:\.[0-9]{1,12})?',amount) else None
    if (not isinstance(currency,str) or not re.fullmatch('[A-Z]{3}',currency)
            or values['cash'] is None and values['available'] is None):
        raise web.HTTPBadGateway(text='阿里云未返回有效金额或币种，请到费用中心核对')
    return dict(currency=currency,**values)

CLOUD_AUDIT=ContextVar('cloud_audit',default=None)
CLOUD_TRACE=ContextVar('cloud_trace',default=None)
CLOUD_JOB_LABELS={'swap':'更换公网 IP','dispose':'释放实例及 EIP','InstallProbe':'安装探针',
                  'AutoRelease':'自动释放','CloudGone':'阿里云释放','ImportImage':'导入镜像',
                  'AutoCreate':'自动创建','RunInstances':'创建实例','AutoSwap':'自动更换公网 IP','CloudBandwidth':'共享带宽清理','CloudBandwidthJoin':'现有 EIP 加入共享带宽'}

def cloud_job_state(result):
    if re.search('失败|拒绝|超时',result):return 'fail'
    if re.search('中断|未知|未确认|请核对|请到控制台',result):return 'verify'
    if re.search(r'已核实完成$|探针已上线 #\d+$|绑定已核实$|成功$|已释放(?:$| · )|空包已删除$',result):return 'ok'
    if re.search('核对中$|等待探针注册及心跳|创建前检查|创建 ECS|实例已提交|进行中',result):return 'busy'
    return 'verify'

def safe_cloud_token(value):
    return value if isinstance(value,str) and re.fullmatch('[A-Za-z0-9_.-]{1,100}',value) else ''

async def cloud_exchange(send,action,log=None,probe=False,dry_run=False):
    log=CLOUD_AUDIT.get() if log is None else log
    entry=log(action,'busy','请求已开始') if log else None
    try:response=await send()
    except asyncio.CancelledError:
        if log:log(action,'verify','请求中断或超时，结果未确认',entry)
        raise
    except Exception as exc:
        if log:log(action,'fail',type(exc).__name__,entry)
        raise
    status=response if probe else response.status_code
    data=None
    if not probe:
        try:data=response.json()
        except ValueError:pass
    fields=data if isinstance(data,dict) else {}
    code=safe_cloud_token(fields.get('Code'))
    rid=safe_cloud_token(fields.get('RequestId')) or ('' if probe else safe_cloud_token(response.headers.get('x-acs-request-id')))
    preflight=dry_run and status==400 and code=='DryRunOperation'
    ok=(status<500 and status!=429 if probe else preflight or (
        status==200 and data is not None and str(fields.get('Success')).lower()!='false'
        and (action!='business.QueryAccountBalance' or str(fields.get('Success')).lower()=='true')
        and not (fields.get('Code') and action=='cdt.ListCdtInternetTraffic')))
    if log:
        details=[f'HTTP {status}',code,'RequestId '+rid if rid else '',
                 '预检' if dry_run else '', '响应格式无效' if not probe and data is None else '']
        log(action,'ok' if ok else 'fail',' · '.join(x for x in details if x),entry)
    return response,data

async def aliyun_inventory(ak,secret,operation=None,proxy=None):
    import httpx
    from urllib.parse import urlencode,quote
    region='cn-hongkong'
    async with httpx.AsyncClient(trust_env=False,timeout=12,**({"proxy":proxy} if proxy else {})) as client:
        async def rpc(service,version,action,**params):
            host='business.ap-southeast-1.aliyuncs.com' if service=='business' else f'{service}.{region}.aliyuncs.com'
            query=urlencode(sorted(params.items()),quote_via=quote)
            body=''
            if action=='RunCommand':body,query=query,''
            sha=lambda v:hashlib.sha256(v.encode()).hexdigest()
            headers={'host':host,'x-acs-action':action,'x-acs-version':version,
                'x-acs-content-sha256':sha(body),'x-acs-signature-nonce':secrets.token_hex(16),
                'x-acs-date':dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
            names=';'.join(sorted(headers))
            fields=''.join(f'{k}:{headers[k]}\n' for k in sorted(headers))
            method='POST' if action in ('UnassociateEipAddress','RunCommand','AuthorizeSecurityGroup','StopInstance','DeleteInstance','ReleaseEipAddress','RunInstances','AllocateEipAddress','AssociateEipAddress','CreateVpc','CreateVSwitch','CreateSecurityGroup','QueryAccountBalance','CreateCommonBandwidthPackage','AddCommonBandwidthPackageIp',
                                'RemoveCommonBandwidthPackageIp','DeleteCommonBandwidthPackage') else 'GET'
            canonical='\n'.join([method,'/',query,fields,names,sha(body)])
            msg='ACS3-HMAC-SHA256\n'+sha(canonical)
            sig=hmac.new(secret.encode(),msg.encode(),hashlib.sha256).hexdigest()
            headers['Authorization']=f'ACS3-HMAC-SHA256 Credential={ak},SignedHeaders={names},Signature={sig}'
            if body:headers['Content-Type']='application/x-www-form-urlencoded'
            resp,data=await cloud_exchange(
                lambda:client.request(method,'https://'+host+'/'+('?' + query if query else ''),headers=headers,content=body or None),
                service+'.'+action,dry_run=params.get('DryRun')=='true')
            if resp.status_code!=200:
                error=data if isinstance(data,dict) else {}
                code=str(error.get('Code',''))
                rid=str(error.get('RequestId') or resp.headers.get('x-acs-request-id',''))
                if not re.fullmatch('[a-zA-Z0-9-]{1,80}',rid):rid='—'
                if params.get('DryRun')=='true' and code=='DryRunOperation' and resp.status_code==400:return {}
                if action=='QueryAccountBalance':raise cloud_balance_error(code,rid)
                if not re.fullmatch('[A-Za-z0-9_.-]{1,100}',code):code='Unknown'
                raise web.HTTPBadGateway(text=f'{action} · HTTP {resp.status_code} · {code} · RequestId {rid}')
            if data is None:raise web.HTTPBadGateway(text=f'{action} · 响应格式异常')
            return data
        who=await rpc('sts','2015-04-01','GetCallerIdentity')
        if who.get('IdentityType') not in ('Account','RAMUser'):
            raise web.HTTPBadRequest(text='请使用主账号或 RAM 用户的 AccessKey，不支持 RAM 角色临时凭据')
        account_id=str(who.get('AccountId',''))
        if not re.fullmatch('[1-9][0-9]{0,19}',account_id):
            raise web.HTTPBadGateway(text='STS 未返回可核实的主账号 UID')
        if operation:
            uid,action,params=operation
            if account_id!=uid:raise web.HTTPForbidden(text='凭据所属主账号 UID 不符，请核对')
            if action=='balance':
                return cloud_balance_report(await rpc('business','2017-12-14','QueryAccountBalance'))
            if action=='quota':
                # CDT's account-wide operation uses its global endpoint and the RPC V2 signature.
                from base64 import b64encode
                query=urlencode(sorted(dict(AccessKeyId=ak,Action='ListCdtInternetTraffic',Format='JSON',
                    SignatureMethod='HMAC-SHA1',SignatureVersion='1.0',SignatureNonce=secrets.token_hex(16),
                    Timestamp=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    Version='2021-08-13',RegionId='ap-southeast-1').items()),quote_via=quote)
                message='POST&%2F&'+quote(query,safe='')
                signature=b64encode(hmac.digest((secret+'&').encode(),message.encode(),'sha1')).decode()
                response,data=await cloud_exchange(
                    lambda:client.request('POST','https://cdt.aliyuncs.com/?'+query+'&Signature='+quote(signature,safe='')),
                    'cdt.ListCdtInternetTraffic')
                if response.status_code!=200 or isinstance(data,dict) and data.get('Code'):
                    code=data.get('Code') if isinstance(data,dict) else None
                    if isinstance(code,str) and ('AccessDenied' in code or 'Forbidden' in code):
                        raise web.HTTPForbidden(text='无权限，请检查 cdt:ListCdtInternetTraffic')
                    raise web.HTTPBadGateway(text=f'CDT 用量接口未成功（HTTP {response.status_code}）')
                return cdt_overseas_bytes(data)
            if action=='health':return await cdt_instances(rpc)
            if action=='bill':
                report=cloud_bill_report()
                for name,timeout in [('instance',15),('bill',25)]:
                    query=cdt_instances(rpc) if name=='instance' else cdt_bill(rpc,uid,params)
                    try:
                        value=await asyncio.wait_for(query,timeout)
                        if name=='instance':report['states']=value
                        else:report.update(value)
                    except web.HTTPException as exc:report[name+'_error']=exc.text
                    except Exception as exc:report[name+'_error']=type(exc).__name__
                return report
            if action=='bandwidth_join':
                manager,ecs,alloc,ip,ticket=params
                return await manager.join(rpc,ecs,alloc,ip,ticket)
            if action=='bandwidth_existing':
                manager,ecs,ip,ticket=params
                return await manager.join_existing(rpc,ecs,ip,ticket)
            if action=='bandwidth_orphan':
                manager,*target=params
                return await manager.orphan(rpc,*target)
            if action=='bandwidth_empty':return await params.delete_empty(rpc)
            if action=='resource':return await manual_resource(rpc,*params)
            if action=='assist':return await install_assist(rpc,*params)
            if action=='cleanup':return await recycle(rpc,*params)
            if action=='traffic_stop_check':return await traffic_stopped_eip(rpc,*params)
            if action=='attach':
                return await attach_public_ip(rpc,*params)
            if action=='deploy':
                params,progress=params
                action='RunInstances'
            else:progress=lambda *args:None
            if action=='RunInstances':
                params=params.copy()
                if params.get('AutoReleaseTime'):validate_release_time(params['AutoReleaseTime'])
                rules=params.pop('_rules',[])
                before_submit=params.pop('_before_submit',None)
                data=await rpc('ecs','2014-05-26','DescribeImages',RegionId=region,ImageId=params['ImageId'],ImageOwnerAlias='others',IsPublic='false')
                images=data['Images']['Image']
                if len(images)!=1 or images[0].get('ImageId')!=params['ImageId']:
                    raise web.HTTPConflict(text=f'香港地域未找到共享镜像，请检查镜像 ID 并确认已共享给账号 UID {uid}')
                if images[0]['Status']!='Available' or not 0<int(images[0]['Size'])<=2:
                    raise web.HTTPConflict(text='镜像未就绪或超过 2 GiB，不会自动扩容')
                if not params['VSwitchId']:
                    network=await cloud_network(rpc,params['InstanceType'],params['ClientToken'],params['DryRun']=='false',progress,rules)
                    if not network:return {'deferred':True}
                    params=dict(params,**network)
                if params.get('AutoReleaseTime'):validate_release_time(params['AutoReleaseTime'])
                if params['DryRun']=='false':
                    progress('创建前检查')
                    await rpc('ecs','2014-05-26',action,RegionId=region,**dict(params,DryRun='true',ClientToken=secrets.token_hex(16)))
                    progress('创建 ECS')
                    if before_submit:before_submit()
            return await rpc('ecs','2014-05-26',action,RegionId=region,**params)
        rows=[]
        page=1
        expected=None
        while True:
            result=await rpc('ecs','2014-05-26','DescribeInstances',RegionId=region,PageNumber=page,PageSize=100)
            if expected is None:expected=result['TotalCount']
            if result['TotalCount']!=expected:raise ValueError('阿里云实例列表分页期间发生变化')
            batch=result['Instances']['Instance']
            for r in batch:
                ips=r.get('PublicIpAddress',{}).get('IpAddress',[])
                billing=cloud_standard_payg(r)
                rows.append([r['InstanceId'],r.get('EipAddress',{}).get('IpAddress') or (ips[0] if ips else '—'),r['Status'],r.get('InstanceType','—'),r.get('AutoReleaseTime') or '',billing])
            if len(rows)>=result['TotalCount']:break
            if not batch:raise ValueError()
            page+=1
        if len({r[0] for r in rows})!=result['TotalCount']:raise ValueError()
        return account_id,rows

SK5_FOLLOW_SECONDS=30*60
SK5_NY_ELIGIBLE="""phase!='retired' AND ny='running' AND seen>? AND net!='bad'
    AND cloud_drain=0 AND cloud_gone IS NULL AND cycle=? AND reached_at IS NULL AND used<exit_gb*1000000000"""


def sk5_next_target(db,cfg,seen,now,tick,boot,ny_enabled):
    """Choose a single target from nodes already polling for SK5 settings."""
    if not cfg.get('enabled') or not cfg.get('auto'):
        return cfg
    current=cfg.get('node',0)
    args=(now-180,d.month(now))
    def polling(row):
        stamp=seen.get((row['id'],row['ip']))
        return stamp is not None and tick-stamp<45

    if current:
        row=db.execute('SELECT id,ip FROM nodes WHERE '+SK5_NY_ELIGIBLE+' AND id=?',(*args,current)).fetchone() if ny_enabled else None
        if row and row['ip']==cfg['ip'] and (polling(row) or tick-boot<45):
            return cfg
        # Stop offering the old target before any replacement is authorized.
        return dict(cfg,node=0,ip='',until=now+60,rev=secrets.token_hex(16))
    if not ny_enabled or now<cfg.get('until',0):
        return cfg
    for row in db.execute('SELECT id,ip FROM nodes WHERE '+SK5_NY_ELIGIBLE+' ORDER BY exit_gb*1000000000-used DESC,id',args):
        if polling(row):
            return dict(cfg,node=row['id'],ip=row['ip'],until=0,rev=secrets.token_hex(16))
    return cfg


def make_app(root,auth,pin):
    path=root/'pool.sqlite'
    db=d.connect(path)
    d.init(db)
    init_carrier_usage(db)
    init_changes(db)
    init_starts(db)
    db.execute('CREATE INDEX IF NOT EXISTS change_node ON ip_changes(node,stamp)')
    def get(key,default):
        r=db.execute('SELECT data FROM settings WHERE id=?',(key,)).fetchone()
        return json.loads(r[0]) if r else default
    def put(key,data):
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',(key,json.dumps(data)))
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_audit(
        id INTEGER PRIMARY KEY,created INTEGER NOT NULL,kind TEXT NOT NULL,uid TEXT NOT NULL,source TEXT NOT NULL,
        action TEXT NOT NULL,state TEXT NOT NULL,egress TEXT NOT NULL,detail TEXT NOT NULL,job TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS cloud_audit_job ON cloud_audit(job,egress) WHERE job!=''")
    db.execute("UPDATE cloud_audit SET state='verify',detail='管理端重启前未确认结果' WHERE kind='api' AND state='busy'")
    audit_writes=0
    def audit(kind,uid,source,action,state,egress,detail,job='',entry=None):
        nonlocal audit_writes
        try:
            if entry is not None:
                db.execute('UPDATE cloud_audit SET state=?,detail=? WHERE id=?',(state,detail,entry))
                return entry
            row=db.execute('INSERT INTO cloud_audit(created,kind,uid,source,action,state,egress,detail,job) VALUES(?,?,?,?,?,?,?,?,?)',
                           (int(time.time()),kind,uid,source,action,state,egress,detail,job))
            audit_writes+=1
            if audit_writes%128==1:
                db.execute('DELETE FROM cloud_audit WHERE id<=(SELECT id FROM cloud_audit ORDER BY id DESC LIMIT 1 OFFSET 30000)')
            return row.lastrowid
        except sqlite3.Error as exc:print('阿里云审计记录写入失败',type(exc).__name__,file=sys.stderr,flush=True)

    def audit_route(target):
        return (f"#{target['node']} · " if target.get('node') else '')+f"{target['host']}:{target['port']}"

    proxy_key=root/'aliyun-proxy.key'
    follow_lock=asyncio.Lock()
    follow_choice={}
    follow_backoff={}
    def follow_targets():
        sk5=get(34,{})
        pool=bool(sk5.get('pool'))
        if pool:
            rows=sk5_pool_nodes(sk5)
        else:
            view=sk5_view()
            rows=[dict(id=view['node'],ip=view['ip'])] if view.get('node') and view['state']=='运行中' else []
        if not rows:
            raise web.HTTPServiceUnavailable(text='没有就绪的 SK5 出口，阿里云 API 不会回退直连。')
        key=hashlib.sha256(sk5['verifier'].encode()).hexdigest()
        return [dict(node=r['id'],host=r['ip'],port=sk5['port'],username=sk5['username'],
                     key=key,pool=pool,rev=sk5['rev']) for r in rows]

    def proxy_view():
        cfg=get(35,{})
        sk5=sk5_view()
        enabled=cfg.get('enabled',False)
        following=cfg.get('mode')=='follow'
        egress,state='直连','未启用代理'
        if enabled and not following:
            egress,state=audit_route(cfg),'手动 SOCKS5'
        elif enabled:
            egress,state='—','等待可用 SK5 · 不回退直连'
            try:targets=follow_targets()
            except web.HTTPServiceUnavailable:targets=[]
            if targets:
                if not cfg.get('follow_secret') or cfg.get('follow_key')!=targets[0]['key']:
                    state='SK5 凭据已变更 · 需重新保存'
                elif not targets[0]['pool']:
                    egress,state=audit_route(targets[0]),'跟随 SK5'
                else:
                    current=follow_choice.get('target')
                    if (current in targets and follow_choice.get('secret')==cfg['follow_secret']
                            and time.monotonic()<follow_choice.get('until',0)):
                        egress,state=audit_route(current),'跟随 SK5 · 当前已选'
                    else:state='尚未选定 · 下次 API 请求时选择'
        return dict(host=cfg.get('host',''),port=cfg.get('port',1080),username=cfg.get('username',''),
                    enabled=enabled,has_secret=bool(cfg.get('secret')),
                    mode=cfg.get('mode','manual'),follow_saved=bool(cfg.get('follow_secret')),
                    sk5_state=sk5['state'],sk5_pool=bool(sk5.get('pool')),egress=egress,egress_state=state)

    async def probe_proxy(client,target,service='ecs',source='出口测试'):
        async def send():
            async with client.stream('GET',f'https://{service}.cn-hongkong.aliyuncs.com/') as resp:
                return resp.status_code
        status,_=await cloud_exchange(send,service+'.HTTPS 连通性',
            log=lambda action,state,detail,entry=None:audit('api','',source,action,state,audit_route(target),detail,entry=entry),probe=True)
        return status

    def proxy_config(cfg):
        import httpx
        user=cfg.get('username','')
        secret=cfg.get('secret')
        auth=(user,reseller.credentials(proxy_key,token=secret)[0]) if user and secret else None
        return httpx.Proxy(f"socks5://{cfg['host']}:{cfg['port']}",auth=auth)

    async def probe_pool(targets,password,failed=None,source='出口测试'):
        import httpx
        order=list(targets)
        secrets.SystemRandom().shuffle(order)
        pending=iter(order)
        async def probe(client,target):
            status=await probe_proxy(client,target,source=source)
            identity=await probe_proxy(client,target,'sts',source)
            return identity if identity>=500 or identity==429 else status
        async def check():
            for target in pending:
                proxy=httpx.Proxy(f"socks5://{target['host']}:{target['port']}",auth=(target['username'],password))
                try:
                    async with httpx.AsyncClient(proxy=proxy,trust_env=False,timeout=4) as client:
                        status=await asyncio.wait_for(probe(client,target),4)
                    if status<500 and status!=429:return target,proxy,status
                except (httpx.HTTPError,asyncio.TimeoutError):
                    pass
                if failed is not None:failed[(target['host'],target['port'])]=time.monotonic()+20
            return None
        # Connection tests may race; live selection follows the shuffled order, not relative latency.
        workers=4 if failed is None else 1
        tasks=[asyncio.create_task(check()) for _ in range(min(workers,len(order)))]
        try:
            for task in asyncio.as_completed(tasks,timeout=9):
                result=await task
                if result:return result
        except asyncio.TimeoutError:
            pass
        finally:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
        raise web.HTTPBadGateway(text='本轮未找到可访问阿里云 HTTPS 的 SK5 节点，请检查节点安全组、白名单和密码。')

    async def pool_proxy(cfg):
        async with follow_lock:
            if cfg!=get(35,{}):
                raise web.HTTPServiceUnavailable(text='出口设置已变化，请重试。')
            choices=follow_targets()
            if not choices[0]['pool'] or choices[0]['key']!=cfg.get('follow_key'):
                raise web.HTTPServiceUnavailable(text='SK5 配置已变化，请检查出口设置。')
            now=time.monotonic()
            target=follow_choice.get('target')
            if target in choices and follow_choice.get('secret')==cfg['follow_secret'] and now<follow_choice.get('until',0):
                return target,proxy_config(dict(target,secret=cfg['follow_secret']))
            for address,until in list(follow_backoff.items()):
                if now>=until:follow_backoff.pop(address)
            eligible=[t for t in choices if (t['host'],t['port']) not in follow_backoff]
            password=reseller.credentials(proxy_key,token=cfg['follow_secret'])[0]
            target,proxy,_=await probe_pool(eligible,password,follow_backoff,'选择 SK5 出口')
            if cfg!=get(35,{}) or target not in follow_targets():
                raise web.HTTPServiceUnavailable(text='SK5 出口已切换，请重试。')
            follow_choice.update(target=target,secret=cfg['follow_secret'],until=time.monotonic()+SK5_FOLLOW_SECONDS)
            return target,proxy

    async def cloud_inventory(ak,secret,operation=None,*,uid='',job='',source=''):
        trace=CLOUD_TRACE.get()
        if trace:
            job,uid,source=trace
        if operation:uid=operation[0]
        op=operation[1] if operation else 'inventory'
        origin=source or {'inventory':'实例库存','quota':'云端用量','balance':'查询余额','health':'CDT 状态',
                          'bill':'CDT 账单','RunInstances':'创建预检','traffic_stop_check':'流量停机核对'}.get(op,op)
        cfg=get(35,{})
        target=None
        proxy=None
        pool=False
        try:
            if cfg.get('enabled'):
                if cfg.get('mode')=='follow':
                    target=follow_targets()[0]
                    if not cfg.get('follow_secret') or cfg.get('follow_key')!=target['key']:
                        raise web.HTTPServiceUnavailable(text='SK5 密码已变更，请在 API 出口代理中重新填写。')
                    pool=target['pool']
                    if pool:
                        target=None
                        target,proxy=await pool_proxy(cfg)
                    else:proxy=proxy_config(dict(target,secret=cfg['follow_secret']))
                else:
                    target=cfg
                    proxy=proxy_config(cfg)
        except Exception as exc:
            audit('api',uid,origin,'请求未发出','fail','未出站',
                  exc.text if isinstance(exc,(web.HTTPServiceUnavailable,web.HTTPBadGateway)) else type(exc).__name__,job)
            raise
        egress=audit_route(target) if target else '直连'
        traced=False
        def log(action,state,detail,entry=None):
            nonlocal traced
            traced=True
            return audit('api',uid,origin,action,state,egress,detail,job,entry)
        token=CLOUD_AUDIT.set(log)
        try:
            args=(ak,secret,operation) if operation else (ak,secret)
            if proxy:return await aliyun_inventory(*args,proxy=proxy)
            return await aliyun_inventory(*args)
        except asyncio.CancelledError:
            if not traced:log('请求未完成','fail','请求已取消或超时')
            raise
        except Exception as exc:
            import httpx
            if pool and isinstance(exc,httpx.TransportError):
                # Do not replay a cloud operation; the next call picks a different endpoint.
                follow_backoff[(target['host'],target['port'])]=time.monotonic()+20
                if follow_choice.get('target')==target:follow_choice.clear()
            if not traced:log('请求未完成','fail',type(exc).__name__)
            raise
        finally:CLOUD_AUDIT.reset(token)

    d.adopt(db,get(2,{}))
    def group_view(cfg,stats=False):
        now=int(time.time())
        day=dt.datetime.fromtimestamp(now,d.TZ).replace(hour=0,minute=0,second=0,microsecond=0)
        result=[]
        for g in d.groups(cfg):
            item={k:g[k] for k in ('sub','limit','ttl','lines','priority','paused') if k in g}
            if stats:
                rows=d.pool(db,g['sub'])
                item.update(active=len(rows),live=sum(r['phase']=='live' for r in rows),
                            failed=sum(bool(r['failures']) for r in rows))
                usage=db.execute("""SELECT sum(CASE WHEN minute>? THEN amount ELSE 0 END),
                    sum(CASE WHEN minute>=? THEN amount ELSE 0 END),sum(CASE WHEN minute>=? THEN amount ELSE 0 END)
                    FROM group_usage WHERE sub=? AND minute>=?""",
                    (now//60-60,int(day.timestamp())//60,int(day.replace(day=1).timestamp())//60,g['sub'],min(now//60-60,int(day.replace(day=1).timestamp())//60))).fetchone()
                item['usage']=['%.2f'%((v or 0)/d.GB) for v in usage]
            result.append(item)
        return sorted(result,key=lambda g:g.get('priority',1))

    if not get(1,None):put(1,secrets.token_hex(32))
    db.execute('BEGIN IMMEDIATE')
    with db:dates=update_expiries(db,get(9,{}).get('rows',[]))
    gate=asyncio.Lock()
    sessions={}
    rates=collections.OrderedDict()
    recovery_until=time.monotonic()+90
    last={'msg':'请先配置 DNSPod','at':0}
    wake=asyncio.Event()
    def throttle(ip,limit):
        now=int(time.monotonic())//60
        stamp,count=rates.pop(ip,(now,0))
        count=count+1 if stamp==now else 1
        rates[ip]=(now,count)
        if len(rates)>10000:rates.popitem(last=False)
        if count>limit:raise web.HTTPTooManyRequests()
    @web.middleware
    async def secure(req,handler):
        direct=auth['host']+':8787'
        api=req.path.startswith('/api/')
        domain='' if api else get(4,'')
        if req.host!=direct and not (domain and req.host==domain):
            raise web.HTTPBadRequest()
        if req.method=='POST' and not api:
            # BaoTa sends the upstream Host but preserves the browser Origin.
            origins=req.headers.getall('Origin',[])
            allowed={'https://'+req.host}
            if domain:allowed.add('https://'+domain)
            if len(origins)!=1 or origins[0] not in allowed:raise web.HTTPForbidden()
        try:res=await handler(req)
        except web.HTTPException as exc:res=exc
        res.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
            'Referrer-Policy':'same-origin','Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return res
    def session(req):
        s=sessions.get(req.cookies.get('cdt',''))
        return s if s and s[0]>time.monotonic() else None
    def html(**kw):
        return web.Response(text=TEMPLATE.render(policy=get(7,d.DEFAULT_POLICY),offline_minutes=get(8,30),shutdown_minutes=get(5,30),**kw),content_type='text/html')
    login_slots=asyncio.Semaphore(2)
    async def login(req):
        throttle('login'+req.remote,6)
        if req.content_type!='application/x-www-form-urlencoded':raise web.HTTPBadRequest()
        data=await req.post()
        if not isinstance(data.get('password',''),str):raise web.HTTPBadRequest()
        if login_slots.locked():raise web.HTTPTooManyRequests()
        async with login_slots:
            check=await asyncio.to_thread(password,data.get('password',''),auth['salt'])
        if data.get('username')!='admin' or not hmac.compare_digest(check,auth['hash']):
            return html(error='账号或密码错误')
        sid=secrets.token_urlsafe(32)
        if len(sessions)>=64:sessions.pop(next(iter(sessions)))
        sessions[sid]=(time.monotonic()+28800,secrets.token_hex(24))
        res=web.HTTPSeeOther('/')
        res.set_cookie('cdt',sid,secure=True,httponly=True,samesite='Strict',path='/')
        return res
    def snapshot(req):
        now=int(time.time())
        cycle=d.month(now)
        cutoff=now-180
        ny=get(3,{}).get('enabled',False)
        ready=" AND ny IN ('ready','running')" if ny else ''
        ready+=f" AND failures<3 AND net='ok' AND cloud_gone IS NULL AND ({d.DEADLINE_SQL})>{int(now)}"
        totals=db.execute(f"""SELECT count(*),coalesce(sum(seen>?),0),coalesce(sum(phase='live'),0),
              coalesce(sum(phase='waiting' AND seen>? AND cycle=? AND reached_at IS NULL AND used<exit_gb*1000000000{ready}),0),
              coalesce(sum(CASE WHEN cycle=? THEN used ELSE 0 END),0)+
              (SELECT coalesce(sum(used),0) FROM nodes WHERE archived_at IS NOT NULL AND cycle=?)-
              (SELECT coalesce(sum(b.base),0) FROM cloud_base b JOIN nodes n ON n.id=b.node
               WHERE b.cycle=? AND n.cycle=b.cycle AND (n.phase!='retired' OR n.archived_at IS NOT NULL))
              FROM nodes WHERE phase!='retired'""",(cutoff,cutoff,cycle,cycle,cycle,cycle)).fetchone()
        pool=db.execute(f"""SELECT joined,used,
              (phase IN ('live','waiting') AND seen>? AND cycle=? AND reached_at IS NULL AND used<exit_gb*1000000000{ready}),
              (seen>?{ready}),guard195,CASE WHEN cloud_kind='payg' THEN coalesce(cloud_due,4102444800) ELSE synced_until END FROM nodes WHERE phase!='retired'""",(cutoff,cycle,cutoff))
        forecast=traffic(db,now,pool,min(get(7,d.DEFAULT_POLICY)[:2]))
        q=req.query.get('q','').strip()[:45]
        tab=req.query.get('tab','')
        filters={'online':' AND seen>?','offline':' AND seen<=?', 'active':" AND phase IN ('adding','live','removing')",
                 'waiting':" AND phase='waiting' AND seen>? AND cycle=? AND reached_at IS NULL AND used<exit_gb*1000000000",'errors':" AND failures>0"}
        cond=" WHERE phase!='retired' AND (instr(ip,?) OR cast(id AS TEXT)=?)"+filters.get(tab,'')
        args=[q,q]
        if tab in ('online','offline'):args.append(cutoff)
        if tab=='waiting':
            cond+=ready
            args.extend([cutoff,cycle])
        if req.query.get('group'):
            cond+=" AND dns_group=? AND (phase IN ('adding','live','removing') OR ny_until>? OR (cycle=? AND (reached_at IS NOT NULL OR used>=exit_gb*1000000000)))"
            args.extend([req.query['group'],now,cycle])
        count=db.execute('SELECT count(*) FROM nodes'+cond,args).fetchone()[0]
        pages=max(1,(count+49)//50)
        try:page=max(1,min(pages,int(req.query.get('page',1))))
        except ValueError:page=1
        rows=[]
        duration=get(5,30)*60
        order=d.QUEUE_ORDER
        if tab in ('','online','active'):
            order='''CASE
                WHEN seen<=? THEN CASE WHEN cycle=? AND (reached_at IS NOT NULL OR used>=exit_gb*1000000000) THEN 8 ELSE 7 END
                WHEN phase='removing' OR (phase='waiting' AND (ny_until>? OR ny_until=-1 OR
                     (cycle=? AND (reached_at IS NOT NULL OR used>=exit_gb*1000000000)))) THEN 0
                WHEN phase IN ('live','adding') THEN 1 ELSE 5 END,
                CASE WHEN phase IN ('live','adding') THEN dns_group END,
                CASE WHEN phase IN ('live','adding') THEN CASE carrier WHEN '电信' THEN 1 WHEN '联通' THEN 2 WHEN '移动' THEN 3 ELSE 4 END END,'''+order
            args.extend([cutoff,cycle,now,cycle])
        for r in db.execute('SELECT * FROM nodes'+cond+' ORDER BY '+order+' LIMIT 50 OFFSET ?',args+[(page-1)*50]):
            expires=dt.datetime.fromtimestamp(r['synced_until'],d.TZ).strftime('%Y-%m-%d %H:%M:%S') if r['synced_until'] else None
            if r['cloud_kind']=='payg':expires='按量'
            elif not expires:expires=estimated_expiry(r['joined'])+' 估' if r['joined'] else '—'
            linked=db.execute("SELECT ecs FROM cloud_probe WHERE node=? AND digest=?",(r['id'],r['token'])).fetchone()
            age=now-r['seen']
            used=r['used']/d.GB if r['cycle']==cycle else None
            hard=195 if r['guard195'] else 190
            exited=used is not None and (r['reached_at'] is not None or used>=r['exit_gb'])
            phase=PHASE[r['phase']]
            if r['phase']=='waiting' and (age>=180 or used is None or exited):phase='未解析'
            if ny and r['phase']=='waiting' and r['ny'] not in ('ready','running'):phase='等待 NY'
            if r['old_ip'] and r['phase']=='live':phase='换址中'
            if r['failures']:phase='同步异常'
            elif r['phase']=='live' and now-r['checked']>150:phase='巡检过期'
            if r['net']=='bad' and r['phase']=='waiting':phase='等待换 IP'
            rows.append(dict(state=r['phase'],hard=hard,exit_gb=r['exit_gb'],exited=exited,shutdown_at=r['reached_at']+duration if r['reached_at'] and exited else None,
                        ny_until=r['ny_until'] if r['ny']=='running' and r['net']!='bad' and used is not None and not exited else 0,net=r['net'],id=r['id'],ip=r['ip'],expires=expires,online=age<180,age=age,used=used,
                        left=None if used is None else max(0,hard-used),phase=phase,group=r['dns_group'] if r['phase']!='waiting' or r['ny_until']>now or exited else '',carrier=('—' if r['phase']=='waiting' else r['carrier']+(' + 默认' if r['alias_id'] else '')),note=r['note'],ny=NY_LABEL.get(r['ny'],'未知'),bbr=r['bbr'],ecs=linked['ecs'] if linked else ''))
        cfg=get(2,{})
        stats={r[0]:r[1:] for r in db.execute("""SELECT dns_group,sum(phase='live'),
            sum(phase='live' AND seen>? AND ny='running'),sum(phase='adding'),sum(phase='removing'),
            sum(failures>0 OR seen<=?) FROM nodes WHERE phase IN ('live','adding','removing') GROUP BY dns_group""",(cutoff,cutoff))}
        domains=[]
        for g in d.groups(cfg):
            live,running,adding,removing,errors=stats.get(g['sub'],(0,)*5)
            domains.append(dict(sub=g['sub'],host=(g['sub']+'.' if g['sub']!='@' else '')+cfg['zone'],
                target=0 if g.get('paused') else g['limit'],paused=g.get('paused',False),
                live=live,running=running,adding=adding,removing=removing,errors=errors))
        return dict(domains=domains,carrier_gb=carrier_usage(db,now) if any(g.get('lines') and g['limit'] and not g.get('paused') for g in d.groups(cfg)) else None,traffic=forecast,usable=forecast["usable"],remaining=forecast["remaining"],rows=rows,total=totals[0],online=totals[1],live=totals[2],waiting=totals[3],used=totals[4]/d.GB,
                    count=count,pages=pages,page=page,limit=sum(g['limit'] for g in d.groups(cfg) if not g.get('paused')) if cfg else 10,message=last['msg'],
                    checked=last['at'],now=now,cycle=cycle)
    sync_task=None
    sync_error=''
    session_jar=None
    db.execute("CREATE TABLE IF NOT EXISTS aliyun_cdt(uid TEXT PRIMARY KEY,status TEXT,checked TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS aliyun_accounts(
        uid TEXT PRIMARY KEY,label TEXT,encrypted TEXT,inventory TEXT,stamp TEXT,added_order INTEGER NOT NULL DEFAULT 0)""")
    if 'added_order' not in {r[1] for r in db.execute('PRAGMA table_info(aliyun_accounts)')}:
        db.execute('ALTER TABLE aliyun_accounts ADD COLUMN added_order INTEGER NOT NULL DEFAULT 0')
    # Older databases did not record addition times; preserve their existing insertion order.
    last_added=db.execute('SELECT coalesce(max(added_order),0) FROM aliyun_accounts').fetchone()[0]
    db.execute('UPDATE aliyun_accounts SET added_order=?+rowid WHERE added_order=0',(last_added,))
    db.execute("""CREATE TABLE IF NOT EXISTS aliyun_quota(
        uid TEXT PRIMARY KEY,cycle TEXT NOT NULL,used INTEGER,checked TEXT,note TEXT NOT NULL)""")
    quota_pending=set()
    db.execute("""CREATE TABLE IF NOT EXISTS aliyun_balance(
        uid TEXT PRIMARY KEY,available TEXT,currency TEXT NOT NULL,checked TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_account_sync(
        cycle TEXT NOT NULL,uid TEXT NOT NULL,started INTEGER NOT NULL,finished INTEGER NOT NULL DEFAULT 0,
        inventory_error TEXT NOT NULL DEFAULT '',bill_error TEXT NOT NULL DEFAULT '',bill TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY(cycle,uid))""")
    if 'details_error' not in {r[1] for r in db.execute('PRAGMA table_info(cloud_account_sync)')}:
        db.execute("ALTER TABLE cloud_account_sync ADD COLUMN details_error TEXT NOT NULL DEFAULT ''")
    cloud_sync_wake=asyncio.Event()
    cloud_sync_active=None
    cloud_key=root/'aliyun.key'
    db.execute("CREATE TABLE IF NOT EXISTS cloud_jobs(ticket TEXT PRIMARY KEY,uid TEXT,action TEXT,created INTEGER,result TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_bandwidth(
        uid TEXT PRIMARY KEY,token TEXT NOT NULL,package TEXT NOT NULL DEFAULT '',checked INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '')""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_bandwidth_eips(
        uid TEXT NOT NULL,ecs TEXT NOT NULL,alloc TEXT NOT NULL,ip TEXT NOT NULL,
        checked INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(uid,alloc))""")
    db.execute("CREATE TABLE IF NOT EXISTS cloud_create_guard(ticket TEXT PRIMARY KEY,state TEXT NOT NULL,ecs TEXT DEFAULT '')")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_month_exit(cycle TEXT NOT NULL,uid TEXT NOT NULL,
        PRIMARY KEY(cycle,uid))""")
    plans={}
    bindings={}
    submitting=set()
    enrollments={}
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_auto(uid TEXT PRIMARY KEY,enabled INTEGER DEFAULT 0,
        ticket TEXT DEFAULT '',ecs TEXT,alloc TEXT,ip TEXT,node INTEGER,born INTEGER,report INTEGER DEFAULT 0,
        stopped INTEGER DEFAULT 0,deleting INTEGER DEFAULT 0,note TEXT DEFAULT '',
        traffic_only INTEGER NOT NULL DEFAULT 0)""")
    if 'traffic_only' not in {r[1] for r in db.execute('PRAGMA table_info(cloud_auto)')}:
        db.execute('ALTER TABLE cloud_auto ADD COLUMN traffic_only INTEGER NOT NULL DEFAULT 0')
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_ip_changes(
        ticket TEXT PRIMARY KEY,uid TEXT NOT NULL,ecs TEXT NOT NULL,node INTEGER NOT NULL,old TEXT NOT NULL,
        new TEXT NOT NULL DEFAULT '',mode TEXT NOT NULL,state TEXT NOT NULL,started INTEGER NOT NULL,
        held INTEGER NOT NULL DEFAULT 0,detail TEXT NOT NULL DEFAULT '',egress TEXT NOT NULL DEFAULT '')""")
    db.execute('CREATE INDEX IF NOT EXISTS cloud_ip_lock ON cloud_ip_changes(uid,ecs,state)')
    db.execute("""UPDATE nodes SET cloud_drain=0 WHERE id IN (SELECT node FROM cloud_ip_changes WHERE held=1)
        AND cloud_gone IS NULL AND id NOT IN (SELECT node FROM cloud_auto WHERE deleting=1 AND node IS NOT NULL)""")
    db.execute("""UPDATE cloud_ip_changes SET held=0,state=CASE state WHEN 'queued' THEN 'rejected' ELSE 'verify' END,
        detail='管理端重启，换址未完成 · '||detail WHERE state IN ('queued','submitted')""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_stop_reports(
        node INTEGER PRIMARY KEY,digest TEXT NOT NULL,cycle TEXT NOT NULL,stamp INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_probe(
        node INTEGER PRIMARY KEY, digest TEXT NOT NULL, uid TEXT NOT NULL, ecs TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_usage(
        cycle TEXT, uid TEXT, ecs TEXT, used INTEGER NOT NULL, PRIMARY KEY(cycle,uid,ecs))""")
    db.execute("""INSERT OR IGNORE INTO cloud_probe
        SELECT n.id,n.token,c.uid,c.ecs FROM cloud_auto c JOIN nodes n ON n.id=c.node
        WHERE c.ecs!='' AND c.ip=n.ip AND n.joined>=c.born AND n.seen>0""")
    db.execute("""CREATE TABLE IF NOT EXISTS cloud_base(
        node INTEGER PRIMARY KEY, cycle TEXT, base INTEGER NOT NULL)""")
    def spent(uid,cycle):
        return db.execute('SELECT coalesce(sum(used),0) FROM cloud_usage WHERE uid=? AND cycle=?',(uid,cycle)).fetchone()[0]
    def account_usage(node,key,cycle,used):
        db.execute("""INSERT INTO cloud_usage(cycle,uid,ecs,used)
            SELECT ?,uid,ecs,max(0,?-coalesce(b.base,0)) FROM cloud_probe p
            LEFT JOIN cloud_base b ON b.node=p.node AND b.cycle=? WHERE p.node=? AND digest=?
            ON CONFLICT(cycle,uid,ecs) DO UPDATE SET used=excluded.used
            WHERE excluded.used>cloud_usage.used""",(cycle,used,cycle,node,key))
        db.execute("""INSERT OR IGNORE INTO cloud_month_exit
            SELECT ?,p.uid FROM cloud_probe p JOIN nodes n ON n.id=p.node AND n.token=p.digest
            WHERE p.node=? AND p.digest=? AND n.cycle=?
            AND (n.reached_at IS NOT NULL OR ?>=n.exit_gb*? OR ?>=?)""",
            (cycle,node,key,cycle,used,d.GB,used,CLOUD_HARD_BYTES))
    for entry in db.execute("""SELECT n.id,n.token,n.cycle,n.used FROM nodes n JOIN cloud_probe p
            ON n.id=p.node AND n.token=p.digest WHERE n.seen>0""").fetchall():
        account_usage(*entry)
    defaults=dict(create=False,timer=False,traffic=False,hours=24,delay=30,daily=5)
    db.execute('CREATE TABLE IF NOT EXISTS cloud_health(uid TEXT PRIMARY KEY,state TEXT)')
    db.execute('CREATE INDEX IF NOT EXISTS cloud_month ON cloud_jobs(uid,created)')
    def pending_create(uid,now):
        tracked=db.execute("""SELECT j.ticket,g.state,g.ecs FROM cloud_create_guard g
            JOIN cloud_jobs j USING(ticket) WHERE j.uid=? AND g.state!='cleared'
            ORDER BY j.rowid DESC LIMIT 1""",(uid,)).fetchone()
        if tracked:return tuple(tracked)
        last=db.execute("""SELECT j.ticket,j.action,j.created,j.result,g.state FROM cloud_jobs j
            LEFT JOIN cloud_create_guard g USING(ticket) WHERE j.uid=? AND
            (j.action IN ('AutoCreate','RunInstances','AutoRelease') OR
             (j.action='dispose' AND j.result LIKE '%已核实完成')) ORDER BY j.rowid DESC LIMIT 1""",(uid,)).fetchone()
        if not last or last['state'] or last['action'] not in ('AutoCreate','RunInstances'):
            return None
        result=last['result']
        # Older releases had no submission marker. Only recognize the old, pre-RunInstances ingress errors.
        if (result.endswith(' · 专用安全组规则不完整，请在云端核对 · 请核对资源') or
                re.search(r' · sg-[A-Za-z0-9-]+ 缺少入站：[^\n]+；未提交创建 ECS · 请核对资源$',result)):
            return last['ticket'],'prepared',''
        if re.search(r'(?:^| · )i-[A-Za-z0-9]+(?: · |$)',result):
            return (last['ticket'],'legacy_accepted','') if now-last['created']<900 else None
        return last['ticket'],'sent',''

    def occupied(uid,now):
        return uid in bindings or uid in submitting or pending_create(uid,now) is not None

    def reserve_create(ticket,uid,op,now,result):
        db.execute('INSERT INTO cloud_jobs VALUES(?,?,?,?,?)',(ticket,uid,op,now,result))
        db.execute("INSERT INTO cloud_create_guard(ticket,state) VALUES(?,'prepared')",(ticket,))

    def probe_blocked(now):
        return cloud_probe_blocked(db,d.month(now),d.threshold(get(7,d.DEFAULT_POLICY),now))

    def allow_create_traffic(uid,now):
        if uid in probe_blocked(now):
            raise web.HTTPConflict(text='账号当月已使用完毕，不能创建 ECS；次月 1 日 00:00（北京时间）重新评估')

    def keep_exit_after_release(uid,now):
        if uid in probe_blocked(now):
            db.execute('INSERT OR IGNORE INTO cloud_month_exit VALUES(?,?)',(d.month(now),uid))

    def create_payload(params,ticket,uid):
        def before_submit():
            allow_create_traffic(uid,time.time())
            # Flush the marker before sending even if the host loses power during the request.
            db.execute('PRAGMA synchronous=FULL')
            try:updated=db.execute("UPDATE cloud_create_guard SET state='sent' WHERE ticket=? AND state='prepared'",(ticket,))
            finally:db.execute('PRAGMA synchronous=NORMAL')
            if updated.rowcount!=1:raise web.HTTPConflict(text='创建任务已提交或已关闭，拒绝重复提交')
        return dict(params,_before_submit=before_submit)

    def accepted_create(ticket,instance):
        if not isinstance(instance,str) or not re.fullmatch('i-[A-Za-z0-9]{1,80}',instance):
            raise ValueError('创建响应没有有效实例 ID')
        db.execute("UPDATE cloud_create_guard SET state='accepted',ecs=? WHERE ticket=? AND state IN ('prepared','sent')",
                   (instance,ticket))

    def observed_create(uid,instance):
        db.execute("""UPDATE cloud_create_guard SET state='cleared' WHERE state='accepted' AND ecs=?
            AND ticket IN (SELECT ticket FROM cloud_jobs WHERE uid=?)""",(instance,uid))

    def reconcile_create_sync(uid,selected,rows):
        if not selected or selected!=pending_create(uid,time.time()):return
        ticket,state,instance=selected
        if state=='accepted' and any(r[0]==instance for r in rows):
            observed_create(uid,instance)
        if state!='prepared' or rows:return
        auto=db.execute('SELECT ecs,alloc,node FROM cloud_auto WHERE uid=? AND ticket=?',(uid,ticket)).fetchone()
        if auto and any(auto):return
        db.execute("""INSERT INTO cloud_create_guard(ticket,state) VALUES(?,'cleared')
            ON CONFLICT(ticket) DO UPDATE SET state='cleared' WHERE state='prepared'""",(ticket,))
        db.execute("UPDATE cloud_auto SET ticket='',enabled=0,note='已同步确认未创建' WHERE uid=? AND ticket=?",(uid,ticket))
        db.execute("UPDATE cloud_jobs SET result=result||' · 已同步确认无实例，可重新预检' WHERE ticket=?",(ticket,))
    def unavailable(uid,now,blocked):
        return uid in blocked or occupied(uid,now)
    async def health(uid,ak,secret):
        try:
            states=await asyncio.wait_for(cloud_inventory(ak,secret,(uid,'health',None)),12)
            return cloud_health_label(states)
        except Exception:return '查询失败'
    async def sync_cloud_account(uid,encrypted,creds,state=None):
        current=db.execute('SELECT inventory,stamp FROM aliyun_accounts WHERE uid=? AND encrypted=?',
                           (uid,encrypted)).fetchone()
        if not current or uid in bindings or uid in submitting:raise web.HTTPConflict(text='账号有任务或已变更，未同步')
        sync_guard=pending_create(uid,time.time())
        try:account,rows=await asyncio.wait_for(cloud_inventory(*creds),45)
        except web.HTTPException:raise
        except Exception:raise web.HTTPBadGateway(text='阿里云同步失败，保留原数据，请检查网络和授权') from None
        if account!=uid:raise web.HTTPConflict(text='凭据所属主账号 UID 不符，请核对')
        if state is None:state=await health(account,*creds)
        stamp=dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S')
        encoded=json.dumps(rows)
        if uid in bindings or uid in submitting or not db.execute(
            'UPDATE aliyun_accounts SET inventory=?,stamp=? WHERE uid=? AND encrypted=? AND inventory=? AND stamp=?',
            (encoded,stamp,uid,encrypted,*current)).rowcount:
            raise web.HTTPConflict(text='账号或库存有变化，已保留较新的数据')
        if state!='查询失败' or not db.execute('SELECT 1 FROM cloud_health WHERE uid=?',(uid,)).fetchone():
            db.execute('INSERT OR REPLACE INTO cloud_health VALUES(?,?)',(account,state))
        reconcile_create_sync(uid,sync_guard,rows)
        async with gate:
            fresh=db.execute('SELECT inventory,stamp FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,encrypted)).fetchone()
            if fresh and tuple(fresh)==(encoded,stamp) and uid not in bindings and uid not in submitting:
                reconcile_cloud_nodes(db,uid,rows,int(time.time()))
        wake.set()
        return state

    async def refresh_cloud_quota(uid,encrypted,creds=None):
        if uid in quota_pending:return '已有查询正在进行'
        quota_pending.add(uid)
        cycle=d.month(time.time())
        used=checked=None
        note=''
        try:
            if creds is None:creds=reseller.credentials(cloud_key,token=encrypted)
            used=await asyncio.wait_for(cloud_inventory(*creds,(uid,'quota',None)),25)
            if type(used) is not int or used<0:raise ValueError('invalid CDT response')
            checked=dt.datetime.now(d.TZ).strftime('%m-%d %H:%M')
        except web.HTTPException as exc:
            note=exc.text
        except Exception:
            used=None
            note='CDT 查询未完成，请检查管理端网络或 API 出口代理'
        finally:
            quota_pending.discard(uid)
        if cycle!=d.month(time.time()):return '已跨月，请重新同步'
        if not db.execute('SELECT 1 FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,encrypted)).fetchone():
            return '账号已变更，请重新同步'
        db.execute("""INSERT INTO aliyun_quota VALUES(?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
            used=CASE WHEN excluded.cycle=aliyun_quota.cycle THEN coalesce(excluded.used,aliyun_quota.used) ELSE excluded.used END,
            checked=CASE WHEN excluded.cycle=aliyun_quota.cycle THEN coalesce(excluded.checked,aliyun_quota.checked) ELSE excluded.checked END,
            cycle=excluded.cycle,note=excluded.note""",(uid,cycle,used,checked,note))
        return note

    async def refresh_cloud_balance(uid,encrypted,creds):
        balance=await asyncio.wait_for(cloud_inventory(*creds,(uid,'balance',None)),30)
        if not db.execute('SELECT 1 FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,encrypted)).fetchone():
            raise web.HTTPConflict(text='账号已变更，请刷新列表')
        checked=dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S')
        if balance['available'] is not None:
            db.execute("""INSERT INTO aliyun_balance VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
                available=excluded.available,currency=excluded.currency,checked=excluded.checked""",
                (uid,balance['available'],balance['currency'],checked))
        return dict(uid=uid,checked=checked,**balance)

    async def sync_cloud_details(uid,encrypted,creds):
        async def balance_error():
            try:
                result=await refresh_cloud_balance(uid,encrypted,creds)
                return '未返回可用额度' if result['available'] is None else ''
            except web.HTTPException as exc:return exc.text
            except Exception:return '余额未查到，请检查网络、授权和 API 出口代理'
        quota,balance=await asyncio.gather(refresh_cloud_quota(uid,encrypted,creds),balance_error())
        return '；'.join(label+'：'+error for label,error in [('CDT 云端用量',quota),('可用额度',balance)] if error)

    def last_account_sync():
        return db.execute('SELECT coalesce(max(started),0) FROM cloud_account_sync').fetchone()[0]

    async def monthly_account_sync():
        nonlocal cloud_sync_active
        now=int(time.time())
        if cloud_sync_active or not get(36,False) or now<last_account_sync()+CLOUD_SYNC_INTERVAL:return
        cycle=d.month(now)
        rows=db.execute("""SELECT a.uid,a.encrypted FROM aliyun_accounts a WHERE NOT EXISTS
            (SELECT 1 FROM cloud_account_sync s WHERE s.uid=a.uid AND s.cycle=?)
            ORDER BY a.added_order,a.uid""",(cycle,)).fetchall()
        account=next((r for r in rows if r['uid'] not in bindings and r['uid'] not in submitting),None)
        if not account:return
        uid,encrypted=account
        db.execute('INSERT INTO cloud_account_sync(cycle,uid,started) VALUES(?,?,?)',(cycle,uid,now))
        cloud_sync_active=uid
        trace=CLOUD_TRACE.set(('account:'+cycle+':'+uid,uid,'自动同步'))
        bill=cloud_bill_report()
        inventory_error=details_error=''
        try:
            try:
                creds=reseller.credentials(cloud_key,token=encrypted)
            except Exception:
                inventory_error=bill['bill_error']=bill['instance_error']='无法读取已保存的账号凭据'
            else:
                try:bill=await asyncio.wait_for(cloud_inventory(*creds,(uid,'bill',cycle)),55)
                except web.HTTPException as exc:bill['bill_error']=bill['instance_error']=exc.text
                except Exception:bill['bill_error']=bill['instance_error']='CDT 账单未查到，请检查网络和授权'
                state='查询失败' if bill['instance_error'] else cloud_health_label(bill['states'])
                try:await sync_cloud_account(uid,encrypted,creds,state)
                except web.HTTPException as exc:inventory_error=exc.text
                except Exception:inventory_error='库存同步未完成，已保留原数据'
                details_error=await sync_cloud_details(uid,encrypted,creds)
                if bill['instance_error'] and bill['instance_error']!=bill['bill_error']:
                    details_error='；'.join(filter(None,('CDT 状态：'+bill['instance_error'],details_error)))
            if not db.execute('SELECT 1 FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,encrypted)).fetchone():
                bill=cloud_bill_report()
                details_error=''
                inventory_error=bill['bill_error']=bill['instance_error']='账号已移除或变更，本次结果未保存'
            bill_error=bill.pop('bill_error')
            db.execute("""UPDATE cloud_account_sync SET finished=?,inventory_error=?,bill_error=?,details_error=?,bill=?
                WHERE cycle=? AND uid=?""",(int(time.time()),inventory_error,bill_error,details_error,json.dumps(bill,default=str),cycle,uid))
        finally:
            CLOUD_TRACE.reset(trace)
            cloud_sync_active=None

    async def account_sync_clock():
        while True:
            cloud_sync_wake.clear()
            try:await monthly_account_sync()
            except Exception as exc:print('阿里云账号自动同步未完成',type(exc).__name__,flush=True)
            try:await asyncio.wait_for(cloud_sync_wake.wait(),60)
            except asyncio.TimeoutError:pass

    def managed(uid):
        return db.execute('SELECT * FROM cloud_auto WHERE uid=?',(uid,)).fetchone()
    def shortage(now):
        cfg=get(2,{})
        if time.monotonic()<recovery_until or last['msg']!='巡检运行中' or now-last['at']>45 or bindings or submitting:return False
        if db.execute("SELECT 1 FROM nodes WHERE phase IN ('adding','removing') OR (phase='live' AND failures>0)").fetchone():return False
        return any(not g.get('paused') and len(d.pool(db,g['sub']))<g['limit'] and
            not d.candidates(db,now,d.month(now),bool(get(3,{}).get('enabled')),1,g['sub']) for g in d.groups(cfg))
    def swap_lock(uid,ecs,node,old,ignore=''):
        return db.execute("""SELECT * FROM cloud_ip_changes WHERE ticket!=? AND ((uid=? AND ecs=?) OR (node=? AND node!=0))
            AND (state IN ('queued','submitted','verify') OR (state='rejected' AND old=?))
            ORDER BY started DESC,rowid DESC LIMIT 1""",(ignore,uid,ecs,node,old)).fetchone()

    def swap_target(uid,ecs,ip,auto=False,held=0,ignore=''):
        item=db.execute('SELECT inventory FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
        rows=[] if not item else [r for r in json.loads(item[0]) if r[0]==ecs]
        if len(rows)!=1 or rows[0][1]!=ip or rows[0][2]!='Running':return 0,'库存已变化或实例未运行'
        try:ipv4(ip)
        except ValueError:return 0,'不是有效的公网 IPv4'
        row=rows[0]
        now=time.time()
        link=db.execute("""SELECT n.* FROM cloud_probe p JOIN nodes n ON n.id=p.node AND n.token=p.digest
                          WHERE p.uid=? AND p.ecs=? AND n.phase!='retired'""",(uid,ecs)).fetchall()
        matches=db.execute("SELECT id FROM nodes WHERE phase!='retired' AND (ip=? OR old_ip=?)",(ip,ip)).fetchall()
        node=link[0]['id'] if len(link)==1 else 0
        if len(link)>1 or (node and (len(matches)!=1 or matches[0][0]!=node or link[0]['ip']!=ip)) or (not node and matches):
            return node,'账号、实例与探针地址未唯一对应'
        if not node and db.execute("""SELECT 1 FROM cloud_probe p JOIN nodes n ON n.id=p.node
                    WHERE p.uid=? AND p.ecs=? AND n.phase!='retired'""",(uid,ecs)).fetchone():
            return node,'探针身份有变化，请核对'
        lock=swap_lock(uid,ecs,node,ip,ignore)
        if lock:return node,'换址结果待核对' if lock['state']=='verify' else '已有换址锁定'
        if not ignore and (uid in bindings or uid in submitting or uid==cloud_sync_active):return node,'账号有进行中的任务'
        entry=managed(uid)
        if entry and entry['ticket'] and (entry['deleting'] or entry['stopped'] or entry['traffic_only']):
            return node,'实例正在清退或释放'
        proxy=get(35,{})
        if proxy.get('enabled'):
            if proxy.get('mode')!='follow' and proxy.get('host')==ip:
                return node,'该 IP 是当前手动 API 出口，先切换出口'
            if proxy.get('mode')=='follow' and proxy_view()['egress'].endswith(' · '+ip+':'+str(get(34,{}).get('port'))):
                return node,'该 IP 是当前跟随的 API 出口，先切换出口'
        if node:
            n=link[0]
            if (n['phase']!='waiting' or n['ny'] not in ('ready','absent') or any(n[k] for k in
                ('rid','alias_id','old_ip','failures','cloud_gone')) or n['ny_until']<0 or n['ny_until']>now
                or bool(n['cloud_drain'])!=(held==node)):
                return node,'须先退解析、停止 NY，并等待其他任务结束'
            if not 0<=now-n['seen']<180:return node,'探针不在线或心跳已失效'
            if (n['cycle']!=d.month(now) or n['reached_at'] or n['used']>=min(n['exit_gb']*d.GB,CLOUD_HARD_BYTES)
                    or uid in probe_blocked(now)):
                return node,'流量已达限或月份未同步'
        if row[5:6]==[False]:return node,'不是普通按量实例'
        if auto:
            if not node:return 0,'未关联探针'
            if link[0]['net']!='bad':return node,'IP 未异常，仅可手动'
            stamp=row[4] if len(row)>4 else ''
            due=cloud_release_at(stamp)
            if stamp and (due is None or due-now<=86400):return node,'云端计划释放剩余不超过 24 小时或无法核实'
            if not ignore and db.execute("""SELECT 1 FROM cloud_ip_changes WHERE uid=? AND ecs=? AND old=?
                         AND state='skipped' AND started>? LIMIT 1""",(uid,ecs,ip,now-CLOUD_SWAP_BILLING_RETRY)).fetchone():
                return node,'云端核实未通过，稍后自动复查'
        return node,''

    def start_cloud_swap(uid,encrypted,ecs,old,ticket,auto=False):
        node,reason=swap_target(uid,ecs,old,auto)
        if reason:raise web.HTTPConflict(text=reason)
        if db.execute('SELECT 1 FROM cloud_jobs WHERE ticket=?',(ticket,)).fetchone():raise web.HTTPConflict(text='请勿重复提交')
        now=int(time.time())
        db.execute('BEGIN IMMEDIATE')
        with db:
            db.execute("INSERT INTO cloud_jobs VALUES(?,?,?,?,?)",(ticket,uid,'AutoSwap' if auto else 'swap',now,ecs+' · 核对中'))
            db.execute("""INSERT INTO cloud_ip_changes(ticket,uid,ecs,node,old,mode,state,started)
                VALUES(?,?,?,?,?,?,'queued',?)""",(ticket,uid,ecs,node,old,'auto' if auto else 'manual',now))
        bindings[uid]=asyncio.create_task(resource_job(uid,encrypted,'swap',ecs,old,ticket,auto))

    def cloud_ip_view():
        choices=[]
        for account in db.execute('SELECT uid,label,inventory FROM aliyun_accounts ORDER BY added_order,uid'):
            for row in json.loads(account['inventory']):
                if row[2]!='Running' or row[1]=='—':continue
                ecs,old=row[:2]
                uid=account['uid']
                node,manual=swap_target(uid,ecs,old)
                _,auto=swap_target(uid,ecs,old,True)
                lock=swap_lock(uid,ecs,node,old)
                billing_check=not auto and row[5:6]!=[True]
                choices.append(dict(uid=uid,label=account['label'],ecs=ecs,old=old,node=node,manual=not manual,
                                    auto=not auto,billing_check=billing_check,
                                    reason=manual or auto or ('换址前自动核实按量类型' if billing_check else '已退解析 · IP 异常'),
                                    lock=dict(lock) if lock else None))
        logs=db.execute("""SELECT c.*,datetime(started,'unixepoch','+8 hours') AS stamp,
            coalesce(nullif(c.egress,''),(SELECT group_concat(DISTINCT egress)
                FROM cloud_audit WHERE job=c.ticket AND job!='' AND egress!='')) AS used_egress
            FROM cloud_ip_changes c ORDER BY started DESC,rowid DESC LIMIT 30""").fetchall()
        # Keep unresolved locks visible even after the instance drops out of the cached inventory.
        represented={r['lock']['ticket'] for r in choices if r['lock']}
        for r in db.execute("""SELECT * FROM cloud_ip_changes WHERE state IN ('queued','submitted','verify','rejected')"""):
            lock=swap_lock(r['uid'],r['ecs'],r['node'],r['old'])
            if r['ticket'] not in represented and lock and lock['ticket']==r['ticket']:
                choices.append(dict(uid=r['uid'],label='',ecs=r['ecs'],old=r['old'],node=r['node'],manual=False,
                                    auto=False,reason=r['detail'] or '换址待核对',lock=dict(r)))
        return dict(choices=choices,logs=logs,enabled=bool(get(37,False)),paused=bool(get(38,False)),
                    manual=sum(x['manual'] for x in choices),auto=sum(x['auto'] for x in choices),
                    locked=sum(x['lock'] is not None for x in choices))

    async def cloud_swap_clock():
        while True:
            await asyncio.sleep(CLOUD_SWAP_INTERVAL)
            try:
                if not get(37,False) or time.monotonic()<recovery_until or not d.groups(get(2,{})):continue
                if db.execute("SELECT 1 FROM cloud_ip_changes WHERE mode='auto' AND state IN ('queued','submitted')").fetchone():continue
                for row in db.execute("SELECT uid,encrypted,inventory FROM aliyun_accounts ORDER BY added_order,uid"):
                    chosen=next(((r[0],r[1]) for r in json.loads(row['inventory'])
                                 if r[2]=='Running' and not swap_target(row['uid'],r[0],r[1],True)[1]),None)
                    if chosen:
                        start_cloud_swap(row['uid'],row['encrypted'],*chosen,secrets.token_hex(16),True)
                        break
            except Exception as exc:print('阿里云自动换址未提交',type(exc).__name__,flush=True)

    async def resource_job(uid,encrypted,action,instance,ip,ticket,auto=False):
        history=[instance,ip]
        swapping=action=='swap'
        submitted=False
        checking_billing=False
        def billing_checked(value):
            nonlocal checking_billing
            checking_billing=False
            if value is None:return
            item=db.execute('SELECT inventory FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,encrypted)).fetchone()
            if not item:return
            rows=json.loads(item[0])
            for row in rows:
                if row[0]==instance and row[1]==ip:
                    if len(row)==4:row.append('')
                    if len(row)==5:row.append(value)
                    else:row[5]=value
                    db.execute('UPDATE aliyun_accounts SET inventory=? WHERE uid=?',(json.dumps(rows),uid))
                    break
        def log(msg):
            history.append(msg)
            if swapping:db.execute('UPDATE cloud_ip_changes SET detail=? WHERE ticket=?',(msg,ticket))
            db.execute("UPDATE cloud_jobs SET result=? WHERE ticket=?",(' · '.join(history),ticket))
        node=None
        def changed(key,new):
            if new:
                db.execute("UPDATE cloud_auto SET alloc=?,ip=? WHERE uid=? AND ecs=? AND ip=?",(key,new,uid,instance,ip))
                if swapping:db.execute('UPDATE cloud_ip_changes SET new=? WHERE ticket=?',(new,ticket))
            else:
                keep_exit_after_release(uid,time.time())
                db.execute("UPDATE cloud_auto SET ticket='',enabled=0,note='已手动释放' WHERE uid=? AND ecs=? AND ip=?",(uid,instance,ip))
                observed_create(uid,instance)
                if node and db.execute("""SELECT 1 FROM cloud_probe p JOIN nodes n ON n.id=p.node AND n.token=p.digest
                        WHERE p.node=? AND p.uid=? AND p.ecs=?""",(node,uid,instance)).fetchone():
                    archive_released(db,node,ip)
            rows=json.loads(db.execute('SELECT inventory FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()[0])
            if new:
                for row in rows:
                    if row[0]==instance:row[1]=new
            else:rows=[row for row in rows if row[0]!=instance]
            db.execute('UPDATE aliyun_accounts SET inventory=? WHERE uid=?',(json.dumps(rows),uid))
        async def dns_clear():
            cfg=get(2,{})
            if auto and ((not submitted and not get(37,False)) or not d.groups(cfg)):
                raise web.HTTPConflict(text='自动换址已关闭或 DNS 不可核实')
            for group in d.groups(cfg):
                records=await asyncio.to_thread(d.snapshot,group)
                if any(x['Value']==ip for x in records.values()):raise web.HTTPConflict(text='请先退出解析')
            if get(2,{})!=cfg:raise web.HTTPConflict(text='DNS 设置已变化，请重新核对')

        async def before_swap(stage,new=''):
            nonlocal submitted
            async with gate:
                await dns_clear()
                fresh,reason=swap_target(uid,instance,ip,auto,node or 0,ticket)
                if reason or fresh!=(node or 0):raise web.HTTPConflict(text=reason or '换址对象已变化')
                if stage=='allocate':
                    db.execute('PRAGMA synchronous=FULL')
                    try:
                        marked=db.execute("UPDATE cloud_ip_changes SET state='submitted' WHERE ticket=? AND state='queued'",(ticket,)).rowcount
                        if not marked:raise web.HTTPConflict(text='换址提交状态已变化')
                    finally:db.execute('PRAGMA synchronous=NORMAL')
                    submitted=True
                else:
                    db.execute('UPDATE cloud_ip_changes SET new=? WHERE ticket=?',(ipv4(new),ticket))
                    if new==ip or db.execute("SELECT 1 FROM nodes WHERE phase!='retired' AND (ip=? OR old_ip=?)",(new,new)).fetchone():
                        raise web.HTTPConflict(text='新 EIP 与已有节点地址冲突，请核对')

        outcome='rejected'
        try:
            async with gate:
                await dns_clear()
                rows=db.execute("SELECT * FROM nodes WHERE phase!='retired' AND (ip=? OR old_ip=?)",(ip,ip)).fetchall()
                if swapping:
                    _,reason=swap_target(uid,instance,ip,auto,ignore=ticket)
                    if reason:raise web.HTTPConflict(text=reason)
                if rows:
                    r=rows[0]
                    if (len(rows)!=1 or r['phase']!='waiting' or r['old_ip'] or r['rid'] or r['alias_id'] or r['failures']
                        or r['ny_until']>time.time() or r['cloud_drain'] or r['ny']=='running'):
                        raise web.HTTPConflict(text='请先退解析、停 NY 并等待其他任务结束')
                    node=r['id']
                    db.execute('BEGIN IMMEDIATE')
                    with db:
                        db.execute('UPDATE nodes SET cloud_drain=1 WHERE id=?',(node,))
                        if swapping:db.execute('UPDATE cloud_ip_changes SET held=1 WHERE ticket=?',(ticket,))
            creds=reseller.credentials(cloud_key,token=encrypted)
            args=(action,instance,ip,ticket,log,changed)
            bw=CloudBandwidth(db,uid)
            if swapping:args=(*args,before_swap,auto,billing_checked,bw)
            elif bw.own() or db.execute('SELECT 1 FROM cloud_bandwidth_eips WHERE uid=?',(uid,)).fetchone():
                args=(*args,None,False,None,bw)
            op=(uid,'resource',args)
            checking_billing=auto
            await asyncio.wait_for(cloud_inventory(*creds,op,job=ticket,source=CLOUD_JOB_LABELS['AutoSwap' if auto else action]),960)
            if swapping and (not submitted or not db.execute("SELECT 1 FROM cloud_ip_changes WHERE ticket=? AND new!=''",(ticket,)).fetchone()):
                raise web.HTTPConflict(text='没有核实新 EIP')
            outcome='done'
        except web.HTTPException as exc:
            denied=isinstance(exc,web.HTTPForbidden) or bool(re.search(r'HTTP 403\b',exc.text or ''))
            outcome='verify' if submitted else 'skipped' if isinstance(exc,CloudSwapBillingSkip) or (checking_billing and not denied) else 'rejected'
            if auto and denied:
                put(37,False)
                put(38,True)
            log((exc.text or '换址请求失败')+(' · 请核对云端' if submitted or not swapping else ' · 未提交换址')
                +(' · 阿里云自动换址已暂停' if auto and denied else ''))
        except asyncio.CancelledError:
            outcome='verify' if submitted else 'rejected'
            log('任务中断，请核对 ECS 和 EIP' if submitted or not swapping else '任务中断 · 未提交换址')
            raise
        except Exception as exc:
            outcome='verify' if submitted else 'skipped' if checking_billing else 'rejected'
            log(type(exc).__name__+(' · 结果未确认，核对 ECS 和 EIP，勿重复提交' if submitted or not swapping else ' · 未提交换址'))
        finally:
            if swapping or node:
                db.execute('BEGIN IMMEDIATE')
                with db:
                    if node:db.execute('UPDATE nodes SET cloud_drain=0 WHERE id=? AND cloud_gone IS NULL',(node,))
                    if swapping:db.execute("""UPDATE cloud_ip_changes SET state=?,held=0,egress=coalesce(
                        (SELECT group_concat(DISTINCT egress) FROM cloud_audit WHERE job=? AND job!='' AND egress!=''),'')
                        WHERE ticket=?""",(outcome,ticket,ticket))
            bindings.pop(uid,None)
            if swapping:wake.set()
    def current_traffic_source(r,now):
        return any((n['uid'],n['ecs'],n['ip'])==(r['uid'],r['ecs'],r['ip'])
                   for n in cloud_traffic_sources(db,now,r['node']))

    async def inspect_auto(r,c,ak,secret):
        uid=r['uid']
        now=int(time.time())
        if traffic_only(r) and not r['deleting'] and not current_traffic_source(r,now):
            db.execute("UPDATE cloud_auto SET ticket='',note='节点已变化，暂停流量回收' WHERE uid=? AND ticket=?",(uid,r['ticket']))
            db.execute('UPDATE nodes SET cloud_drain=0 WHERE id=? AND ip=?',(r['node'],r['ip']))
            return
        stop_evidence=r['report'] or (c['traffic'] and not r['stopped'] and current_traffic_source(r,now))
        due=auto_due(r,c)
        drain=bool(due and now>=due-900)
        db.execute('UPDATE nodes SET cloud_drain=? WHERE id=? AND ip=?',(int(drain),r['node'],r['ip']))
        if (not due or now<due) and not (stop_evidence and c['traffic'] and not r['stopped']):return
        def ready():
            return db.execute("""SELECT 1 FROM nodes WHERE id=? AND ip=? AND phase='waiting' AND cloud_drain=1
                AND NOT failures AND rid IS NULL AND alias_id IS NULL AND old_ip IS NULL AND ny_until<=?""",
                (r['node'],r['ip'],now)).fetchone()
        async with gate:
            clear=False
            cfg=get(2,{})
            if drain and now>=due and ready() and cfg:
                clear=True
                for g in d.groups(cfg):
                    records=await asyncio.to_thread(d.snapshot,g)
                    if any(x['Value']==r['ip'] for x in records.values()):clear=False
            def allowed(step):
                if not clear or not ready() or get(32,defaults)!=c or get(2,{})!=cfg:return False
                if step=='stop' and (not c['timer'] or traffic_only(r)):return False
                if step=='delete':
                    if traffic_only(r) and not current_traffic_source(r,time.time()):return False
                    db.execute('UPDATE cloud_auto SET deleting=1 WHERE uid=?',(uid,))
                return True
            bw=CloudBandwidth(db,uid)
            args=(r,allowed,bw) if bw.own() or bw.tracks(r['ecs'],r['alloc'],r['ip']) else (r,allowed)
            msg=await asyncio.wait_for(cloud_inventory(ak,secret,(uid,'cleanup',args),
                                                       job='release:'+r['ticket'],source='自动释放'),55)
        if msg=='已停止' and stop_evidence and not r['stopped']:
            db.execute('UPDATE cloud_auto SET stopped=? WHERE uid=?',(int(time.time()),uid))
        if msg=='已释放':
            keep_exit_after_release(uid,time.time())
            db.execute("UPDATE cloud_auto SET ticket='',enabled=0 WHERE uid=?",(uid,))
            observed_create(uid,r['ecs'])
            archive_released(db,r['node'],r['ip'])
            remaining=[x for x in json.loads(r['inventory']) if x[0]!=r['ecs']]
            db.execute("UPDATE aliyun_accounts SET inventory=? WHERE uid=?",(json.dumps(remaining),uid))
            db.execute("INSERT INTO cloud_jobs VALUES(?,?,?,?,?)",('release:'+r['ticket'],uid,'AutoRelease',now,r['ecs']+' / '+r['alloc']+' 已释放'))
        db.execute('UPDATE cloud_auto SET note=? WHERE uid=?',('等待退解析' if drain and not clear and now>=due else msg,uid))
    traffic_retry={}
    async def enroll_traffic_release(c,now):
        if not c['traffic']:return
        for node,until in list(traffic_retry.items()):
            if until<=now:traffic_retry.pop(node)
        candidate=next((r for r in cloud_traffic_sources(db,now)
            if r['id'] not in traffic_retry and r['uid'] not in bindings and r['uid'] not in submitting
            and not db.execute("SELECT 1 FROM cloud_auto WHERE uid=? AND ticket!=''",(r['uid'],)).fetchone()),None)
        if not candidate:return
        uid,ecs,ip,node=candidate['uid'],candidate['ecs'],candidate['ip'],candidate['id']
        traffic_retry[node]=now+300
        submitting.add(uid)
        try:
            creds=reseller.credentials(cloud_key,token=candidate['encrypted'])
            alloc=await asyncio.wait_for(cloud_inventory(*creds,(uid,'traffic_stop_check',(ecs,ip))),30)
            checked=int(time.time())
            if not alloc or get(32,defaults)!=c or candidate not in cloud_traffic_sources(db,checked,node):return
            if db.execute("SELECT 1 FROM cloud_auto WHERE uid=? AND ticket!=''",(uid,)).fetchone():return
            db.execute("""INSERT OR REPLACE INTO cloud_auto(uid,ticket,ecs,alloc,ip,node,stopped,note,traffic_only)
                VALUES(?,?,?,?,?,?,?,'流量达限 · 已确认停机',1)""",(uid,secrets.token_hex(16),ecs,alloc,ip,node,checked))
        except Exception as exc:print('流量回收核对失败',uid,node,type(exc).__name__,flush=True)
        finally:submitting.discard(uid)

    db.execute("CREATE TABLE IF NOT EXISTS cloud_loss(node INTEGER PRIMARY KEY,seen INTEGER)")
    retry_after={}
    async def auto_loop():
        since=0
        while True:
            await asyncio.sleep(60)
            try:
                c=get(32,defaults)
                for r in db.execute("""SELECT c.*,a.* FROM cloud_auto c JOIN aliyun_accounts a USING(uid)
                    JOIN nodes n ON n.id=c.node WHERE c.ticket!='' AND n.cloud_gone IS NULL""").fetchall():
                    if r['uid'] in bindings or not (c['timer'] or c['traffic'] or db.execute('SELECT 1 FROM nodes WHERE id=? AND cloud_drain=1',(r['node'],)).fetchone()):continue
                    submitting.add(r['uid'])
                    try:await inspect_auto(r,c,*reseller.credentials(cloud_key,token=r['encrypted']))
                    except Exception as exc:db.execute('UPDATE cloud_auto SET note=? WHERE uid=?',('请核对资源 · '+type(exc).__name__,r['uid']))
                    finally:submitting.discard(r['uid'])
                now=int(time.time())
                await enroll_traffic_release(c,now)
                await check_loss(db,cloud_key,bindings,submitting,int(time.time()),cloud_inventory,gate)
                if get(32,defaults)!=c or not auto_create_enabled(c) or not shortage(now):
                    since=0
                    continue
                since=since or now
                if now-since<120:continue
                start=(now+28800)//86400*86400-28800
                count,recent=db.execute("SELECT count(*),max(created) FROM cloud_jobs WHERE action='AutoCreate' AND created>=?",(start,)).fetchone()
                if count>=c['daily'] or now-(recent or 0)<600:continue
                image=get(31,'')
                _,params=cloud_plan({},image)
                blocked=probe_blocked(now)
                for r in db.execute("SELECT * FROM aliyun_accounts LEFT JOIN cloud_auto USING(uid) WHERE coalesce(ticket,'')='' ORDER BY added_order,uid").fetchall():
                    uid=r['uid']
                    if unavailable(uid,now,blocked) or json.loads(r['inventory']) or retry_after.get(uid,0)>now:continue
                    retry_after[uid]=now+900
                    try:
                        creds=reseller.credentials(cloud_key,token=r['encrypted'])
                        account,rows=await asyncio.wait_for(cloud_inventory(*creds,uid=uid,source='自动创建前核对'),45)
                        if account!=uid:break
                        state=await health(uid,*creds) if not rows else None
                        if rows or state!='正常':
                            db.execute("UPDATE aliyun_accounts SET inventory=?,stamp=? WHERE uid=? AND encrypted=?",
                                       (json.dumps(rows),dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S'),uid,r['encrypted']))
                            break
                    except Exception:
                        db.execute("UPDATE cloud_auto SET note='库存查询失败' WHERE uid=?",(uid,))
                        break
                    if db.execute('SELECT 1 FROM cloud_jobs WHERE uid=? AND created>=?',(uid,now)).fetchone():continue
                    if not shortage(time.time()) or get(32,defaults)!=c or get(31,'')!=image:break
                    ticket=secrets.token_hex(16)
                    now=int(time.time())
                    if unavailable(uid,now,probe_blocked(now)) or not db.execute('SELECT 1 FROM aliyun_accounts WHERE uid=? AND encrypted=?',(uid,r['encrypted'])).fetchone():continue
                    retry_after.pop(uid,None)
                    db.execute("INSERT OR REPLACE INTO cloud_auto(uid,ticket,born,note) VALUES(?,?,?,'正在部署')",(uid,ticket,now))
                    reserve_create(ticket,uid,'AutoCreate',now,'待核对')
                    payload=create_payload(dict(params,DryRun='false',ClientToken=ticket,_rules=get(33,[])),ticket,uid)
                    bindings[uid]=asyncio.create_task(bind_job(uid,r['encrypted'],'香港',ticket,payload,True,True,shared=c.get('shared_bw',False)))
                    since=0
                    break
            except Exception as exc:print('自动调度暂停本轮',type(exc).__name__,flush=True)

    async def bandwidth_existing_job(uid,encrypted,ecs,ip,ticket):
        result='结果未确认，请在阿里云核对 ECS、EIP 和共享带宽'
        try:
            creds=reseller.credentials(cloud_key,token=encrypted)
            package=await asyncio.wait_for(cloud_inventory(*creds,(uid,'bandwidth_existing',
                (CloudBandwidth(db,uid),ecs,ip,ticket)),job=ticket,source=CLOUD_JOB_LABELS['CloudBandwidthJoin']),90)
            result='加入 '+package+' · 原 IP 不变 · 已核实完成'
        except web.HTTPException as exc:result='请核对 · '+(exc.text or '未完成')
        except Exception as exc:result=type(exc).__name__+' · '+result
        finally:
            db.execute('UPDATE cloud_jobs SET result=? WHERE ticket=?',(ecs+' · '+ip+' · '+result,ticket))
            bindings.pop(uid,None)

    async def bandwidth_cleanup_job(uid,encrypted,ecs,alloc,ip,package):
        tag=secrets.token_hex(16)
        bw=CloudBandwidth(db,uid)
        def log(result):
            db.execute('INSERT INTO cloud_jobs VALUES(?,?,?,?,?)',(tag,uid,'CloudBandwidth',int(time.time()),result))
        async def dns_clear():
            async with gate:
                cfg=get(2,{})
                for group in d.groups(cfg):
                    records=await asyncio.to_thread(d.snapshot,group)
                    if any(x['Value']==ip for x in records.values()):return False
                return cfg==get(2,{})
        try:
            creds=reseller.credentials(cloud_key,token=encrypted)
            if alloc:
                result=await asyncio.wait_for(cloud_inventory(*creds,(uid,'bandwidth_orphan',
                    (bw,ecs,alloc,ip,tag,dns_clear)),job=tag,source='核对共享带宽残留 EIP'),70)
                if not result:return
            removed=False
            if bw.own() and not db.execute('SELECT 1 FROM cloud_bandwidth_eips WHERE uid=?',(uid,)).fetchone():
                removed=await asyncio.wait_for(cloud_inventory(*creds,(uid,'bandwidth_empty',bw),
                                                               job=tag,source='清理空共享带宽'),30)
            if alloc or removed:
                log(' · '.join(x for x in ((ecs+' / '+alloc+' 已释放') if alloc else '',
                                          (package or '托管带宽')+' 空包已删除' if removed else '') if x))
            if bw.own():db.execute("UPDATE cloud_bandwidth SET note='' WHERE uid=?",(uid,))
        except Exception as exc:
            note=exc.text if isinstance(exc,web.HTTPException) else type(exc).__name__
            last=bw.own()
            if not last or last['note']!=note:log((package or alloc)+' · 清理待核对 · '+note)
            if last:db.execute('UPDATE cloud_bandwidth SET note=? WHERE uid=?',(note,uid))
        finally:bindings.pop(uid,None)

    async def bandwidth_clock():
        while True:
            await asyncio.sleep(60)
            now=int(time.time())
            try:
                rows=db.execute("""SELECT t.*,a.encrypted,b.package FROM (
                    SELECT uid,ecs,alloc,ip,checked FROM cloud_bandwidth_eips
                    UNION ALL SELECT uid,'','','',checked FROM cloud_bandwidth b
                    WHERE NOT EXISTS (SELECT 1 FROM cloud_bandwidth_eips WHERE uid=b.uid)
                ) t JOIN aliyun_accounts a ON a.uid=t.uid LEFT JOIN cloud_bandwidth b ON b.uid=t.uid
                WHERE t.checked<=? ORDER BY t.checked,t.uid,t.alloc""",(now-SHARED_RETRY,)).fetchall()
                for uid,ecs,alloc,ip,_,encrypted,package in rows:
                    if uid in bindings or uid in submitting or uid==cloud_sync_active:continue
                    if alloc:db.execute('UPDATE cloud_bandwidth_eips SET checked=? WHERE uid=? AND alloc=?',(now,uid,alloc))
                    else:db.execute('UPDATE cloud_bandwidth SET checked=? WHERE uid=?',(now,uid))
                    bindings[uid]=asyncio.create_task(bandwidth_cleanup_job(uid,encrypted,ecs,alloc,ip,package))
                    break
            except Exception as exc:print('共享带宽清理检查未完成',type(exc).__name__,flush=True)

    def cache_created(uid,instance,ip='—',status='Pending'):
        stamp=dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S')
        db.execute('UPDATE aliyun_accounts SET inventory=?,stamp=? WHERE uid=?',
                   (json.dumps([[instance,ip,status,'—']]),stamp,uid))
    async def bind_job(uid,encrypted,instance,ticket,deploy=None,probe=False,public=True,existing='',shared=False):
        allocation_id=''
        ref=instance
        stage='核实账号'
        job_source='实例部署' if deploy or not probe else '安装探针'
        def progress(status,allocation=None):
            nonlocal ref,stage,allocation_id
            if status=='等待 EIP 可用':allocation_id=allocation
            if allocation:ref+=' · '+allocation
            stage=status
            field={'实例已提交':'ecs','等待 EIP 可用':'alloc','绑定已核实':'ip'}.get(status)
            if field:db.execute(f'UPDATE cloud_auto SET {field}=? WHERE ticket=?',(allocation,ticket))
            db.execute('UPDATE cloud_auto SET note=? WHERE ticket=?',(status,ticket))
            db.execute('UPDATE cloud_jobs SET result=? WHERE ticket=?',(ref+' · '+status,ticket))
        try:
            progress(stage)
            ak,secret=reseller.credentials(cloud_key,token=encrypted)
            if deploy:
                op=(uid,'deploy',(deploy,progress))
                data=await asyncio.wait_for(cloud_inventory(ak,secret,op,job=ticket,source=job_source),240)
                instance=data['InstanceIdSets']['InstanceIdSet'][0]
                accepted_create(ticket,instance)
                cache_created(uid,instance)
                progress('实例已提交',instance)
                if not public:return
            ip=existing
            if not ip:
                op=(uid,'attach',(instance,ticket,progress))
                ip=await asyncio.wait_for(cloud_inventory(ak,secret,op,job=ticket,source=job_source),480)
                cache_created(uid,instance,ip,'Running')
                progress('绑定已核实',ip)
                if shared:
                    bw=CloudBandwidth(db,uid)
                    progress('加入 500 Mbps 按流量共享带宽')
                    try:
                        package=await asyncio.wait_for(cloud_inventory(ak,secret,(uid,'bandwidth_join',
                            (bw,instance,allocation_id,ip,ticket)),job=ticket,source='加入共享带宽'),90)
                        progress('共享带宽绑定已核实',package)
                    except web.HTTPException as exc:
                        progress('共享带宽未编入 · '+(exc.text or '请核对 CDT 和云端资源'))
                        raise
            if probe:
                if db.execute("SELECT 1 FROM nodes WHERE phase!='retired' AND (ip=? OR old_ip=?)",(ip,ip)).fetchone():
                    progress('IP 已登记，跳过安装，请核对心跳')
                    return
                invite=secrets.token_hex(32)
                cycle=d.month(time.time())
                base=spent(uid,cycle)
                if base>=195*d.GB:raise web.HTTPConflict(text='账号本月已达 195 GB')
                grant=dict(ip=ip,node=None,expires=time.time()+900,uid=uid,ecs=instance,base=base,cycle=cycle,
                           payg=bool(deploy and deploy.get('SpotStrategy')=='NoSpot'),
                           due=cloud_release_at(deploy.get('AutoReleaseTime')) if deploy else None)
                enrollments[invite]=grant
                try:
                    script=probe_userdata(auth['host'],pin,invite,base)
                    op=(uid,'assist',(instance,ip,script,progress))
                    sk5_installed=await asyncio.wait_for(cloud_inventory(ak,secret,op,job=ticket,source=job_source),855)
                    progress('等待探针注册及心跳')
                    for _ in range(180):
                        if grant['node'] and db.execute("SELECT 1 FROM nodes WHERE id=? AND ip=? AND seen>0 AND phase!='retired'",(grant['node'],ip)).fetchone():
                            db.execute('UPDATE cloud_auto SET node=? WHERE uid=? AND ecs=? AND ip=? AND ticket!=?',(grant['node'],uid,instance,ip,''))
                            sk5_result='SK5 预装失败，请查看 /var/log/cdt-bootstrap.log' if sk5_installed is False else 'SK5 已预装，由面板控制'
                            progress('探针已上线 #'+str(grant['node']),sk5_result)
                            return
                        await asyncio.sleep(5)
                    progress('探针超时，检查云助手、出站连接与 /var/log/cdt-bootstrap.log')
                finally:enrollments.pop(invite,None)
        except asyncio.CancelledError:
            progress(stage+'中断，请到控制台核对')
            raise
        except web.HTTPException as exc:
            progress(stage+' · '+exc.text+' · 请核对资源')
        except Exception:
            progress(stage+'结果未知，请核对资源，勿重复创建')
        finally:
            bindings.pop(uid,None)
    keyfile=root/'reseller.key'
    async def sync_reseller(account=None,pw=None,save=False,target=None,scheduled=False,power=None):
        nonlocal sync_error,session_jar,dates
        sync_error=''
        saved=get(10,None)
        reuse=account is None
        start=int(time.time())
        if reuse:
            put(10,dict(saved,next=start+300))
            try:account,pw=reseller.credentials(keyfile,token=saved['token'])
            except Exception:
                put(10,dict(saved,paused=True))
                sync_error='无法读取凭据，自动同步已暂停。请检查加密依赖或清除后重新保存。'
                return
        try:
            jar=session_jar if reuse and session_jar is not None else reseller.CookieJar()
            deadline=time.monotonic()+200
            allow_change=target or (scheduled and get(11,False))
            readings={}
            async def reconcile(session,rows,regions,meters):
                readings.update(meters)
                if not reuse:return
                nonlocal sync_error
                if power:
                    sync_error=power[1]+' · '+await reseller.manual_power(session,rows,regions,power)
                    print('实例操作 '+sync_error,flush=True)
                    return
                failed=await reconcile_power(db,session,rows,regions,int(time.time()),deadline)
                if scheduled and get(12,False) and not failed and d.month(start)==d.month(time.time()):
                    await recover_month(db,session,rows,regions,meters,int(time.time()),deadline)
                if allow_change:
                    if failed or time.monotonic()>=deadline:
                        sync_error='同步不完整，跳过换 IP。'
                    else:
                        sync_error=await replace_ip(db,session,rows,regions,target,int(time.time()))
                if failed:sync_error=f'{failed} 台实例刷新失败，仍显示列表状态。'
            rows=await asyncio.wait_for(reseller.inventory(account,pw,jar,reconcile,user_agent=get(14,'')),360 if allow_change else 240)
            if save:
                try:token=reseller.credentials(keyfile,values=[account,pw])
                except Exception:
                    sync_error='无法加密保存，请检查 python3-cryptography 和密钥文件。原配置未修改。'
                    return
            db.execute('BEGIN IMMEDIATE')
            with db:
                if save:
                    db.execute('DELETE FROM relinks')
                    put(11,False)
                    put(13,False)
                    put(12,False)
                    db.execute("UPDATE month_starts SET status='账号已变更' WHERE status IN ('确认中','等待重置','拒绝','疑似')")
                if save or reuse:
                    put(10,dict(token=token if save else saved['token'],paused=False,next=start+300))
                if (save or reuse) and d.month(start)==d.month(time.time()):
                    scan_stops(db,rows,readings,int(time.time()))
                if reuse:reconcile_changes(db,rows,int(time.time()))
                updated_dates=update_expiries(db,rows)
                put(9,dict(rows=rows,meters=readings,cycle=d.month(start),stamp=dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S')))
            dates=updated_dates
            wake.set()
            if save or reuse:session_jar=jar
        except reseller.SyncError as exc:
            sync_error=str(exc)+' 已保留上次结果。'
            if reuse and isinstance(exc,reseller.AuthError):
                session_jar=None
                put(10,dict(saved,paused=True))
        except asyncio.TimeoutError:
            sync_error='代理商请求超时，已保留上次结果。'
        except Exception:
            sync_error='连接失败或响应格式不符，已保留上次结果。'
    async def sync_clock():
        nonlocal sync_task
        while True:
            saved=get(10,None)
            if saved and not saved['paused'] and time.time()>=saved['next'] and (not sync_task or sync_task.done()):
                sync_task=asyncio.create_task(sync_reseller(scheduled=True))
            await asyncio.sleep(1)
    def install_command(invite,base,preinstall=False):
        url,digest=(NODE_JOIN,NODE_JOIN_DIGEST) if preinstall else (NODE,DIGEST)
        return f"""(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" {url} && echo "{digest}  $f" | sha256sum -c - && bash "$f") <<< '{auth["host"]} {pin} {invite} {base//d.GB}.{base%d.GB:09d}'"""
    async def api_egress_status(req):
        if not session(req):raise web.HTTPUnauthorized()
        view=proxy_view()
        return web.json_response({k:view[k] for k in ('egress','egress_state','sk5_state')})

    async def cloud_logs(req):
        if not session(req):raise web.HTTPUnauthorized()
        tab=req.query.get('tab','task')
        page=req.query.get('page','1')
        if tab not in ('api','task') or not re.fullmatch('[1-9][0-9]{0,5}',page):raise web.HTTPBadRequest()
        args=()
        if tab=='api':
            rows_sql="""SELECT id,created,uid,source,action,state,egress,detail FROM cloud_audit WHERE kind='api'"""
        else:
            actions="CASE action "+' '.join(f"WHEN '{k}' THEN '{v}'" for k,v in CLOUD_JOB_LABELS.items())+" ELSE action END"
            rows_sql=f"""SELECT id,created,uid,'' AS source,action,state,
                coalesce((SELECT group_concat(DISTINCT egress) FROM cloud_audit WHERE job=t.job AND job!='' AND egress!=''),'') AS egress,
                detail FROM (
                  SELECT rowid AS id,created,uid,{actions} AS action,'' AS state,result AS detail,ticket AS job FROM cloud_jobs
                  UNION ALL SELECT id,created,uid,action,state,detail,job FROM cloud_audit WHERE kind='task'
                  UNION ALL SELECT rowid,coalesce(nullif(finished,0),started),uid,'自动同步',
                  CASE WHEN finished=0 THEN CASE WHEN uid=? AND started=(SELECT max(started) FROM cloud_account_sync) THEN 'busy' ELSE 'verify' END
                       WHEN inventory_error!='' OR bill_error!='' OR details_error!='' THEN 'partial' ELSE 'ok' END,
                  CASE WHEN finished=0 THEN CASE WHEN uid=? AND started=(SELECT max(started) FROM cloud_account_sync) THEN '正在同步' ELSE '同步未完成' END
                       ELSE coalesce(nullif(trim(inventory_error || ' ' || bill_error || ' ' || details_error),''),
                           '账号本轮同步完成') END,
                  'account:'||cycle||':'||uid FROM cloud_account_sync
                ) t"""
            args=(cloud_sync_active,cloud_sync_active)
        search=req.query.get('q','').strip()[:120]
        if search:
            rows_sql=f"SELECT * FROM ({rows_sql}) WHERE instr(lower(uid||' '||source||' '||action||' '||egress||' '||detail),lower(?))"
            args+=search,
        total=db.execute(f'SELECT count(*) FROM ({rows_sql})',args).fetchone()[0]
        size=12
        pages=max(1,(total+size-1)//size)
        number=min(int(page),pages)
        rows=[]
        for r in db.execute(f"""SELECT uid,source,action,state,egress,detail,datetime(created,'unixepoch','+8 hours') AS stamp
                                FROM ({rows_sql}) ORDER BY created DESC,id DESC,action LIMIT ? OFFSET ?""",
                            (*args,size,(number-1)*size)):
            row=dict(r)
            if not row['state']:row['state']=cloud_job_state(row['detail'])
            rows.append(row)
        return web.json_response(dict(rows=rows,total=total,page=number,pages=pages))

    async def home(req):
        sess=session(req)
        if not sess:return html(changed=req.query.get('changed')=='1')
        view=req.query.get('view','pool')
        if view not in ('setup','join','pool','password','ny','access','compare','reseller','aliyun'):view='pool'
        cfg=get(2,{})
        if view=='aliyun':
            now=time.time()
            cycle=d.month(now)
            accounts=[dict(uid=u,label=l,rows=json.loads(i),stamp=t,cdt=c,checked=k) for u,l,i,t,c,k in
                db.execute("SELECT uid,label,inventory,stamp,status,checked FROM aliyun_accounts LEFT JOIN aliyun_cdt USING(uid) ORDER BY added_order,uid")]
            meters={ip:(node,used) for ip,node,used in db.execute(
                'SELECT ip,min(id),max(used) FROM nodes WHERE archived_at IS NULL GROUP BY ip HAVING count(*)=1 AND max(cycle)=?',
                (cycle,))}
            links={(r[0],r[1]):r[2] for r in db.execute("""SELECT p.uid,p.ecs,n.id FROM cloud_probe p
                JOIN nodes n ON n.id=p.node AND n.token=p.digest WHERE n.phase!='retired'""")}
            usage=dict(db.execute("SELECT uid,sum(used) FROM cloud_usage WHERE cycle=? GROUP BY uid",(cycle,)))
            quota={uid:dict(used=used/CDT_GB if used is not None else None,checked=checked,note=note)
                   for uid,used,checked,note in db.execute('SELECT uid,used,checked,note FROM aliyun_quota WHERE cycle=?',(cycle,))}
            balances={r['uid']:dict(r) for r in db.execute('SELECT uid,available,currency,checked FROM aliyun_balance')}
            blocked=probe_blocked(now)
            bandwidths={r['uid']:dict(r) for r in db.execute('SELECT uid,package,note FROM cloud_bandwidth')}
            sync_runs={r['uid']:dict(r) for r in db.execute(
                'SELECT uid,started,finished,inventory_error,bill_error,details_error FROM cloud_account_sync WHERE cycle=?',(cycle,))}
            sync_count=0
            for account in accounts:
                run=sync_runs.get(account['uid'])
                if run:
                    sync_count+=1
                    run['error']='；'.join(x for x in (run['inventory_error'],run['bill_error'],run['details_error']) if x)
                    run['status']=('有失败' if run['error'] else '已同步') if run['finished'] else (
                        '同步中' if account['uid']==cloud_sync_active else '未完成')
                account['monthly_sync']=run
                account['usage']=usage.get(account['uid'])
                account['quota']=quota.get(account['uid'],{})
                account['balance']=balances.get(account['uid'])
                account['shared_bandwidth']=bandwidths.get(account['uid'])
                account['active']=any(r[2] in CLOUD_ACTIVE for r in account['rows'])
                account['probe_blocked']=account['uid'] in blocked
                account['exhausted']=(account['usage'] or 0)>=CLOUD_HARD_BYTES
            accounts.sort(key=lambda a:2 if a['probe_blocked'] else 0 if a['active'] else 1)
            allrows=[row for account in accounts for row in account['rows']]
            seen=set()
            for item in allrows:
                ip=item[1]
                if ip in seen:meters.pop(ip,None)
                seen.add(ip)
            policy=get(32,defaults)
            policy=dict(policy,create=auto_create_enabled(policy))
            health_map=dict(db.execute('SELECT uid,state FROM cloud_health'))
            pending_uids={a['uid'] for a in accounts if occupied(a['uid'],now)}
            autos={}
            for item in db.execute('SELECT * FROM cloud_auto'):
                due=auto_due(item,policy) if item['ticket'] else 0
                autos[item['uid']]=dict(item,due=dt.datetime.fromtimestamp(due,d.TZ).isoformat() if due else '')
            last_sync_start=last_account_sync()
            monthly_sync=dict(enabled=get(36,False),cycle=cycle,count=sync_count,total=len(accounts),
                              active=cloud_sync_active,next_slot=dt.datetime.fromtimestamp(last_sync_start+CLOUD_SYNC_INTERVAL,d.TZ).strftime('%m-%d %H:%M')
                              if last_sync_start and now<last_sync_start+CLOUD_SYNC_INTERVAL else '')
            return html(view=view,csrf=sess[1],account_saved=req.query.get('account_saved')=='1',monthly_sync=monthly_sync,
                account_sync=req.query.get('account_sync',''),
                make_ticket=lambda:secrets.token_hex(16),inbound=get(33,[]),apolicy=policy,health_map=health_map,pending_uids=pending_uids,autos=autos,meters=meters,cloud_links=links,allrows=allrows,accounts=accounts,shared_image=get(31,''),api_proxy=proxy_view(),cloud_ip=cloud_ip_view())
        if view=='reseller':
            saved=get(10,None)
            last_sync=get(9,{})
            rows=last_sync.get('rows',[])
            now=int(time.time())
            details,counts=instance_overview(db,rows,now)
            choices=change_candidates(db,rows,now,manual=True)
            return html(view=view,csrf=sess[1],details=details,counts=counts,links=link_inventory(db,rows,now),
                month_auto=get(12,False),reviewed=req.query.get('reviewed')=='1',
                review=db.execute("""SELECT rowid AS choice,* FROM month_starts WHERE cycle IN (?,?)
                    AND status IN ('疑似','等待重置','确认中','拒绝','已排除')
                    ORDER BY status='疑似' DESC,cycle,node""",recovery_cycles(time.time())).fetchall(),
                start_counts=db.execute("SELECT status,count(*) AS n FROM month_starts WHERE cycle IN (?,?) GROUP BY status",
                    (d.month(time.time()),(dt.datetime.now(d.TZ).replace(day=1)-dt.timedelta(days=1)).strftime('%Y-%m'))).fetchall(),
                starts=db.execute("SELECT *,datetime(stopped,'unixepoch','+8 hours') AS stop_cn FROM month_starts ORDER BY stopped DESC LIMIT 30").fetchall(),
                choices=choices,locks=change_locks(db,choices),unlocked=req.query.get('unlocked')=='1',automatic=get(11,False),ip_denied=get(13,False),
                changes=db.execute("SELECT *,datetime(unlocked_at,'unixepoch','+8 hours') AS unlock_cn,datetime(stamp,'unixepoch','+8 hours') AS stamp_cn FROM ip_changes ORDER BY stamp DESC LIMIT 20").fetchall(),stamp=last_sync.get('stamp'),
                ua_saved=req.query.get('ua_saved')=='1',reseller_ua=get(14,''),saved=bool(saved),paused=bool(saved and saved["paused"]),busy=bool(sync_task and not sync_task.done()),error=sync_error)
        if view=='ny':
            settings=get(3,{})
            return html(view=view,csrf=sess[1],enabled=settings.get('enabled'),configured='token' in settings,ok=req.query.get('ok')=='1')
        cmd=''
        if view=='join':
            cmd=install_command(get(1,None),0,preinstall=True)
        return html(view=view,csrf=sess[1],domain=get(4,''),cmd=cmd,groups=group_view(cfg,view=='setup'),cfg={k:cfg[k] for k in ('zone','sub','limit','ttl','lines') if k in cfg},
                    sk5=sk5_view(),sk5_nodes=sk5_nodes() if view=='pool' else [],request_sk5_saved=req.query.get('sk5_saved')=='1',ok=req.query.get('ok')=='1')
    async def inventory(req):
        if not session(req):raise web.HTTPUnauthorized()
        cutoff=int(time.time())-180
        return web.json_response({r['ip']:r['seen']>cutoff for r in
            db.execute("SELECT ip,seen FROM nodes WHERE phase!='retired'")})
    async def dns_log(req):
        if not session(req):raise web.HTTPUnauthorized()
        q=req.query.get('q','').strip().lstrip('#')[:253]
        group=req.query.get('group','')
        action=req.query.get('action','')
        try:before=int(req.query.get('before','0'))
        except ValueError:raise web.HTTPBadRequest()
        if not 0<=before<2**63:raise web.HTTPBadRequest()
        sql="SELECT * FROM dns_events WHERE seq<?"
        args=[before or 2**63-1]
        if group:
            sql+=' AND sub=?'
            args.append(group)
        if action:
            sql+=' AND event=?'
            args.append(action)
        if q:
            sql+=' AND (instr(host,?) OR instr(ip,?) OR cast(node AS TEXT)=?)'
            args.extend([q.lower(),q,q])
        rows=[dict(r) for r in db.execute(sql+' ORDER BY seq DESC LIMIT 51',args)]
        for r in rows:r['time']=dt.datetime.fromtimestamp(r['stamp'],d.TZ).strftime('%Y-%m-%d %H:%M:%S')
        return web.json_response(dict(rows=rows[:50],more=len(rows)>50))
    async def data(req):
        if not session(req):raise web.HTTPUnauthorized()
        return web.json_response(snapshot(req))
    sk5_status={}
    sk5_ready=collections.OrderedDict()
    sk5_seen=collections.OrderedDict()
    sk5_boot=time.monotonic()
    def sk5_pool_nodes(cfg):
        now=int(time.time())
        if not cfg.get('enabled') or now<cfg.get('until',0) or not get(3,{}).get('enabled'):
            return []
        tick=time.monotonic()
        rows=db.execute('SELECT id,ip FROM nodes WHERE '+SK5_NY_ELIGIBLE+
                        ' ORDER BY exit_gb*1000000000-used DESC,id',(now-180,d.month(now)))
        return [r for r in rows if (stamp:=sk5_ready.get((r['id'],r['ip']))) and
                stamp[0]==cfg['rev'] and tick-stamp[1]<35]

    def sk5_view():
        cfg=get(34,{})
        state='已关闭'
        if cfg.get('enabled') and cfg.get('pool'):
            ready=len(sk5_pool_nodes(cfg))
            state=f'就绪 {ready} 台' if ready else '等待 NY 运行且 SK5 就绪的节点'
        elif cfg.get('enabled') and cfg.get('auto') and not cfg.get('node'):
            state='切换等待停用' if time.time()<cfg.get('until',0) else '等待 NY 运行节点'
        elif cfg.get('enabled'):
            state='等待节点连接'
            if sk5_status.get('rev')==cfg['rev']:
                state=sk5_status['state'] if time.monotonic()-sk5_status['at']<35 else '节点未响应'
        return dict(cfg,state=state)

    def sk5_nodes():
        now=int(time.time())
        cycle=d.month(now)
        return [dict(id=r['id'],ip=r['ip'],online=r['seen']>now-180,
                     phase=PHASE.get(r['phase'],'未知'),ny=NY_LABEL.get(r['ny'],'未知'),net_bad=r['net']=='bad',
                     used=r['used']/d.GB if r['cycle']==cycle else None,
                     left=max(0,r['exit_gb']-r['used']/d.GB) if r['cycle']==cycle else None)
                for r in db.execute("SELECT id,ip,seen,phase,net,cycle,used,exit_gb,ny FROM nodes WHERE phase!='retired' ORDER BY seen>? DESC,id",(now-180,))]

    async def sk5_config(req):
        throttle('sk5:'+req.remote,12)
        obj=await req.json()
        token=obj.get('token','') if isinstance(obj,dict) else ''
        if not isinstance(token,str) or not re.fullmatch('[0-9a-f]{64}',token):raise web.HTTPForbidden()
        row=db.execute("SELECT id,ip FROM nodes WHERE token=? AND phase!='retired'",(hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        if not row or req.remote!=row['ip']:raise web.HTTPForbidden()
        cfg=get(34,{})
        tick=time.monotonic()
        key=(row['id'],row['ip'])
        sk5_seen[key]=tick
        sk5_seen.move_to_end(key)
        while sk5_seen and tick-next(iter(sk5_seen.values()))>=45:sk5_seen.popitem(last=False)
        now=int(time.time())
        ny_enabled=get(3,{}).get('enabled')
        while sk5_ready and tick-next(iter(sk5_ready.values()))[1]>=35:sk5_ready.popitem(last=False)
        if cfg.get('enabled') and cfg.get('pool'):
            allowed=bool(ny_enabled and now>=cfg.get('until',0) and
                         db.execute('SELECT 1 FROM nodes WHERE '+SK5_NY_ELIGIBLE+' AND id=?',(now-180,d.month(now),row['id'])).fetchone())
            sk5_ready.pop(key,None)
            if not allowed:return web.json_response({'enabled':False})
            if obj.get('rev')==cfg['rev'] and obj.get('state')=='ready':
                sk5_ready[key]=(cfg['rev'],tick)
            return web.json_response({k:cfg[k] for k in ('enabled','rev','port','username','source','verifier')})
        next_cfg=sk5_next_target(db,cfg,sk5_seen,now,tick,sk5_boot,ny_enabled)
        if next_cfg!=cfg:
            put(34,next_cfg)
            cfg=next_cfg
        if not cfg.get('enabled') or cfg['node']!=row['id'] or cfg['ip']!=row['ip']:
            return web.json_response({'enabled':False})
        if obj.get('rev')==cfg['rev'] and obj.get('state') in ('ready','error'):
            sk5_status.update(rev=cfg['rev'],at=time.monotonic(),state='运行中' if obj['state']=='ready' else '启动异常')
        return web.json_response({k:cfg[k] for k in ('enabled','rev','port','username','source','verifier')})

    def same_ip_restore(node_id,now):
        row=db.execute("SELECT * FROM nodes WHERE id=? AND phase!='retired'",(node_id,)).fetchone()
        if not row:raise web.HTTPNotFound(text='找不到可恢复的节点编号')
        ip=row['ip']
        sk5_last=sk5_seen.get((node_id,ip))
        if (max(row['joined'],row['seen'])>now-180 or row['phase']!='waiting'
                or any(row[k] for k in ('rid','alias_id','old_ip','failures','ny_until','cloud_drain','cloud_gone'))
                or sk5_last is not None and time.monotonic()-sk5_last<45):
            raise web.HTTPConflict(text='原节点需失联至少 180 秒，且已退解析、无 NY/SK5 或回收任务')
        if db.execute("SELECT 1 FROM nodes WHERE id!=? AND phase!='retired' AND (ip=? OR old_ip=?)",
                      (node_id,ip,ip)).fetchone():
            raise web.HTTPConflict(text='节点公网 IP 有冲突')
        cycle=d.month(now)
        if db.execute("SELECT 1 FROM relinks WHERE node!=? AND cycle=? AND expires>? AND ? IN (old,ip)",
                      (node_id,cycle,now,ip)).fetchone():
            raise web.HTTPConflict(text='该 IP 已被另一项恢复占用')
        managed=db.execute("SELECT uid,deleting FROM cloud_auto WHERE node=? AND ticket!=''",(node_id,)).fetchone()
        probe=db.execute('SELECT uid FROM cloud_probe WHERE node=? AND digest=?',(node_id,row['token'])).fetchone()
        if ((managed and managed['deleting']) or any(e['uid'] in bindings or e['uid'] in submitting for e in (managed,probe) if e)):
            raise web.HTTPConflict(text='节点关联的阿里云资源仍有任务正在执行')
        base=row['used'] if row['cycle']==cycle else 0
        if base>=195*d.GB:raise web.HTTPConflict(text='本月已达 195 GB 强制关机线，不能恢复在线')
        if not get(2,None):raise web.HTTPConflict(text='请先配置 DNSPod')
        return row,base

    async def setting(req):
        sess=session(req)
        if not sess:raise web.HTTPUnauthorized()
        if req.content_type!='application/x-www-form-urlencoded':raise web.HTTPBadRequest()
        form=await req.post()
        if form.get('csrf')!=sess[1]:raise web.HTTPForbidden()
        if req.path=='/recover-node':
            ident=form.get('node','').strip().lstrip('#')
            if not re.fullmatch('[1-9][0-9]{0,18}',ident) or int(ident)>2**63-1 or form.get('confirm')!='yes':
                raise web.HTTPBadRequest(text='请填写原节点编号，并确认原探针已经停用')
            node_id=int(ident)
            now=int(time.time())
            row,base=same_ip_restore(node_id,now)
            ip=row['ip']
            invite=secrets.token_hex(32)
            digest=hashlib.sha256(invite.encode()).hexdigest()
            db.execute('DELETE FROM relinks WHERE expires<=?',(now,))
            db.execute('INSERT OR REPLACE INTO relinks VALUES(?,?,?,?,?,?,?,?)',
                       (digest,node_id,ip,'same-ip:'+ident,ip,d.month(now),base,now+600))
            return html(view='relink',csrf=sess[1],original=node_id,ip=ip,same_ip=True,
                        base_exact=f'{base//d.GB}.{base%d.GB:09d}',cmd=install_command(invite,base,preinstall=True))
        if req.path=='/api-egress':
            import httpx
            action=form.get('action','save')
            if action not in ('test','save','disable'):raise web.HTTPBadRequest()
            old=get(35,{})
            if action=='disable':
                put(35,dict(old,enabled=False))
                follow_choice.clear()
                follow_backoff.clear()
                return web.json_response(dict(message='已关闭，阿里云 API 恢复直连。'))
            mode=form.get('mode','manual')
            if mode not in ('manual','follow'):raise web.HTTPBadRequest()
            following=mode=='follow'
            target=None
            try:
                if following:
                    targets=follow_targets()
                    target=targets[0]
                    host,port,user=(target[k] for k in ('host','port','username'))
                    proxy_password=form.get('follow_password','')
                    saved=old.get('follow_secret') if old.get('follow_key')==target['key'] else None
                else:
                    host=ipv4(form.get('host','').strip())
                    port=int(form.get('port',''))
                    user=form.get('username','').strip()
                    proxy_password=form.get('password','')
                    saved=old.get('secret') if user and (host,port,user)==(old.get('host'),old.get('port'),old.get('username')) else None
                if not 1<=port<=65535 or len(user.encode())>255 or len(proxy_password.encode())>255 or (proxy_password and not user):raise ValueError()
                if user and not (proxy_password or saved):raise ValueError()
            except web.HTTPServiceUnavailable as exc:
                return web.json_response(dict(message=exc.text),status=503)
            except ValueError:
                message='首次跟随或修改 SK5 密码后，请填写当前 SK5 密码。' if following else '填写公网 IPv4 和有效端口；使用账号时请填写密码。'
                return web.json_response(dict(message=message),status=400)
            cfg=dict(host=host,port=port,username=user,secret=saved)
            if action=='test' or following:
                throttle('aliyun-proxy:'+req.remote,6)
                try:
                    if following and target['pool']:
                        probe_password=proxy_password or reseller.credentials(proxy_key,token=saved)[0]
                        target,_,status=await probe_pool(targets,probe_password,source='出口测试' if action=='test' else '验证出口设置')
                    else:
                        proxy=httpx.Proxy(f'socks5://{host}:{port}',auth=(user,proxy_password)) if proxy_password else proxy_config(cfg)
                        async with httpx.AsyncClient(proxy=proxy,trust_env=False,timeout=8) as client:
                            status=await asyncio.wait_for(probe_proxy(client,target if following else cfg,
                                                                         source='出口测试' if action=='test' else '验证出口设置'),10)
                    if action=='test':
                        node=f" #{target['node']}" if following else ''
                        return web.json_response(dict(message=f'连接成功：已通过 SOCKS5{node} 到达阿里云 HTTPS（HTTP {status}）。'))
                    if get(35,{})!=old or target not in follow_targets():
                        return web.json_response(dict(message='出口已变化，请重新测试。'),status=409)
                except (web.HTTPServiceUnavailable,web.HTTPBadGateway) as exc:
                    return web.json_response(dict(message=exc.text),status=exc.status)
                except (httpx.TimeoutException,asyncio.TimeoutError):
                    return web.json_response(dict(message='SOCKS5 至阿里云 HTTPS 测试超时。'),status=504)
                except httpx.ProxyError:
                    return web.json_response(dict(message='SOCKS5 握手或连接被拒绝，请检查账号、密码及代理规则。'),status=502)
                except ImportError as exc:
                    print('SOCKS5 runtime import failed:',exc.name or type(exc).__name__,file=sys.stderr)
                    return web.json_response(dict(message='管理端缺少 SOCKS5 运行依赖，请重新执行管理端升级。'),status=503)
                except (httpx.HTTPError,ValueError):
                    return web.json_response(dict(message='经 SOCKS5 连接阿里云 HTTPS 失败，请检查管理端到代理的连接。'),status=502)
            if proxy_password:cfg['secret']=reseller.credentials(proxy_key,values=[proxy_password])
            if following:
                put(35,dict(old,enabled=True,mode='follow',follow_secret=cfg['secret'],follow_key=target['key']))
            else:
                put(35,dict(old,mode='manual',enabled=True,**cfg))
            follow_choice.clear()
            follow_backoff.clear()
            return web.json_response(dict(message='已启用，后续阿里云 API 请求将通过代理。'))
        if req.path=='/aliyun':
            uid=form.get('uid','')
            action=form.get('action')
            if action=='monthly_sync':
                put(36,form.get('enabled')=='yes')
                cloud_sync_wake.set()
                raise web.HTTPSeeOther('/?view=aliyun')
            if action=='balance':
                row=db.execute('SELECT encrypted FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                if not row:return web.json_response(dict(message='账号不存在，请刷新列表'),status=404)
                throttle('aliyun-balance:'+req.remote,12)
                try:
                    creds=reseller.credentials(cloud_key,token=row[0])
                    balance=await refresh_cloud_balance(uid,row[0],creds)
                except web.HTTPException as exc:
                    return web.json_response(dict(message=exc.text),status=exc.status)
                except asyncio.TimeoutError:
                    return web.json_response(dict(message='余额查询超时，请稍后重试'),status=504)
                except Exception:
                    return web.json_response(dict(message='余额未查到，请检查网络、授权和 API 出口代理'),status=502)
                return web.json_response(balance)
            if action=='inbound':
                rules=inbound_rules(form.get('rules',''))
                if rules and form.get('confirm')!='yes':raise web.HTTPBadRequest(text='请确认入站范围')
                put(33,rules)
                raise web.HTTPSeeOther('/?view=aliyun')
            if action=='swap-policy':
                enabled=form.get('enabled')=='yes'
                if enabled and (form.get('confirm')!='yes' or not d.groups(get(2,{}))):
                    raise web.HTTPBadRequest(text='请先配置 DNS，并确认换址会更换计费 EIP')
                put(37,enabled)
                if enabled:put(38,False)
                raise web.HTTPSeeOther('/?view=aliyun#cloud-ip')
            if action=='swap-unlock':
                ticket=form.get('ticket','')
                if form.get('confirm')!='yes' or not db.execute(
                        "UPDATE cloud_ip_changes SET state='unlocked' WHERE ticket=? AND uid=? AND state='rejected'",
                        (ticket,uid)).rowcount:
                    raise web.HTTPConflict(text='仅能解除「未提交」锁定；结果不明不能重试')
                raise web.HTTPSeeOther('/?view=aliyun#cloud-ip')
            if action in ('swap','dispose'):
                if uid in bindings or uid in submitting:raise web.HTTPConflict(text='账号已有任务')
                item=db.execute('SELECT encrypted,inventory FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                instance,ip=form.get('instance',''),form.get('ip','')
                if not item or form.get('confirm')!='yes' or form.get('verify','').strip()!=instance:raise web.HTTPBadRequest(text='请核对实例 ID')
                matches=[r for r in json.loads(item['inventory']) if r[0]==instance and r[1]==ip]
                if len(matches)!=1 or ip=='—':raise web.HTTPConflict(text='实例信息已变，请同步')
                entry=managed(uid)
                if entry and entry['ticket'] and entry['deleting']:raise web.HTTPConflict(text='实例正在释放')
                ticket=form.get('ticket','')
                if not re.fullmatch('[0-9a-f]{32}',ticket):raise web.HTTPBadRequest()
                if action=='swap':
                    start_cloud_swap(uid,item['encrypted'],instance,ip,ticket)
                    raise web.HTTPSeeOther('/?view=aliyun#cloud-ip-log')
                if not db.execute('INSERT OR IGNORE INTO cloud_jobs VALUES(?,?,?,?,?)',(ticket,uid,action,int(time.time()),instance+' · 核对中')).rowcount:
                    raise web.HTTPConflict(text='请勿重复提交')
                bindings[uid]=asyncio.create_task(resource_job(uid,item['encrypted'],action,instance,ip,ticket))
                raise web.HTTPSeeOther('/?view=aliyun#jobs')
            if action=='join-bandwidth':
                if uid in bindings or uid in submitting or uid==cloud_sync_active:
                    raise web.HTTPConflict(text='账号已有任务，请稍后操作')
                item=db.execute('SELECT encrypted,inventory FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                ecs,ip,ticket=form.get('instance',''),form.get('ip',''),form.get('ticket','')
                if (not item or form.get('confirm')!='yes' or
                        not re.fullmatch(r'i-[A-Za-z0-9]{1,80}',ecs) or not re.fullmatch(r'[0-9a-f]{32}',ticket)):
                    raise web.HTTPBadRequest(text='请重新选择实例并确认共享带宽费用')
                try:ipv4(ip)
                except ValueError:raise web.HTTPBadRequest(text='公网 IPv4 无效') from None
                matches=[r for r in json.loads(item['inventory']) if r[0]==ecs and r[1]==ip and r[2] in ('Running','Stopped')]
                if len(matches)!=1:raise web.HTTPConflict(text='实例库存已变化，请先同步')
                auto=managed(uid)
                lock=swap_lock(uid,ecs,0,ip)
                if lock and lock['state'] in ('queued','submitted','verify'):
                    raise web.HTTPConflict(text='换址尚未核实，暂不能加入共享带宽')
                if (auto and auto['ticket'] and auto['ecs']==ecs and (auto['deleting'] or auto['stopped'] or auto['traffic_only'])
                        or db.execute("""SELECT 1 FROM cloud_probe p JOIN nodes n ON n.id=p.node AND n.token=p.digest
                            WHERE p.uid=? AND p.ecs=? AND (n.cloud_drain=1 OR n.cloud_gone IS NOT NULL)""",(uid,ecs)).fetchone()):
                    raise web.HTTPConflict(text='实例正在清退或释放，未加入共享带宽')
                if not db.execute("INSERT OR IGNORE INTO cloud_jobs VALUES(?,?,?,?,?)",
                    (ticket,uid,'CloudBandwidthJoin',int(time.time()),ecs+' · '+ip+' · 核对中')).rowcount:
                    raise web.HTTPConflict(text='此请求已提交，请查看日志')
                bindings[uid]=asyncio.create_task(bandwidth_existing_job(uid,item['encrypted'],ecs,ip,ticket))
                raise web.HTTPSeeOther('/?view=aliyun#jobs')
            if action=='install':
                if not get(2,None):raise web.HTTPConflict(text='请先配置 DNSPod')
                if uid in bindings or uid in submitting:raise web.HTTPConflict(text='账号已有任务，请稍后核对')
                item=db.execute('SELECT encrypted,inventory FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                if not item or form.get('confirm')!='yes':raise web.HTTPBadRequest()
                matches=[r for r in json.loads(item['inventory']) if r[0]==form.get('instance') and r[2]=='Running' and r[1]==form.get('ip')]
                if len(matches)!=1:raise web.HTTPConflict(text='实例信息已变，请同步')
                instance,ip=matches[0][:2]
                try:ipaddress.IPv4Address(ip)
                except ValueError:raise web.HTTPConflict(text='请先绑定 EIP')
                ticket=secrets.token_hex(16)
                db.execute('INSERT INTO cloud_jobs VALUES(?,?,?,?,?)',(ticket,uid,'InstallProbe',int(time.time()),instance))
                bindings[uid]=asyncio.create_task(bind_job(uid,item['encrypted'],instance,ticket,probe=True,existing=ip))
                raise web.HTTPSeeOther('/?view=aliyun#jobs')
            if action=='policy':
                try:
                    c={k:form.get(k)=='yes' for k in ('timer','traffic','create')}
                    for k,maximum in [('daily',100),('hours',720),('delay',1440)]:
                        c[k]=int(form[k])
                        if not 1<=c[k]<=maximum:raise ValueError()
                except (ValueError,KeyError):raise web.HTTPBadRequest(text='时间或数量超出范围')
                if c['create']:
                    if form.get('payg_confirmed')!='yes':
                        raise web.HTTPBadRequest(text='请确认自动创建将按普通按量价格计费')
                    cloud_plan({},get(31,''))
                    c['payg_confirmed']=True
                if form.get('shared_bw')=='yes':c['shared_bw']=True
                c['monthly']=True
                put(32,c)
                raise web.HTTPSeeOther('/?view=aliyun')
            entry=managed(uid)
            if entry and entry['ticket'] and action in ('execute','remove','arm','disarm'):
                raise web.HTTPConflict(text='自动任务已登记，请先核对资源')
            if action in ('arm','disarm','confirm_cdt'):raise web.HTTPBadRequest()
            if (uid in bindings or uid in submitting) and action in ('remove','execute'):
                raise web.HTTPConflict(text='此账号正在绑定公网 IP，请等待核对完成')
            if action=='remove':
                if form.get('confirm')!='yes':raise web.HTTPBadRequest()
                if CloudBandwidth(db,uid).own() or db.execute('SELECT 1 FROM cloud_bandwidth_eips WHERE uid=?',(uid,)).fetchone():
                    raise web.HTTPConflict(text='账号仍有面板托管的共享带宽或 EIP，请先核对并清理')
                db.execute('DELETE FROM aliyun_cdt WHERE uid=?',(uid,))
                db.execute('DELETE FROM cloud_health WHERE uid=?',(uid,))
                db.execute('DELETE FROM cloud_auto WHERE uid=?',(uid,))
                db.execute('DELETE FROM aliyun_quota WHERE uid=?',(uid,))
                db.execute('DELETE FROM aliyun_balance WHERE uid=?',(uid,))
                # Retain attempt timestamps for the monthly/hourly limits, but not the removed account's bill.
                db.execute("UPDATE cloud_account_sync SET bill='{}',inventory_error='',bill_error='',details_error='',finished=0 WHERE uid=?",(uid,))
                db.execute('DELETE FROM aliyun_accounts WHERE uid=?',(uid,))
                raise web.HTTPSeeOther('/?view=aliyun')
            if action=='save_image':
                image=form.get('image','').strip()
                if not re.fullmatch('m-[A-Za-z0-9]{1,80}',image):
                    raise web.HTTPBadRequest(text='请填写有效的香港共享镜像 ID（m- 开头）')
                put(31,image)
                raise web.HTTPSeeOther('/?view=aliyun')
            if action=='image':raise web.HTTPBadRequest(text='请刷新页面并使用全局共享镜像')
            if action=='quota':
                row=db.execute('SELECT encrypted FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                if not row:raise web.HTTPNotFound()
                await refresh_cloud_quota(uid,row[0])
                raise web.HTTPSeeOther('/?view=aliyun')
            if action in ('sync','launch','execute'):
                row=db.execute('SELECT encrypted FROM aliyun_accounts WHERE uid=?',(uid,)).fetchone()
                if not row:raise web.HTTPNotFound()
                now=int(time.time())
                if action!='sync':allow_create_traffic(uid,now)
                ak,secret=reseller.credentials(cloud_key,token=row[0])
                if action!='sync':
                    for k in list(plans):
                        if plans[k][0]<=now:plans.pop(k)
                    if action=='execute':
                        ticket=form.get('ticket','')
                        plan=plans.get(ticket)
                        if not plan or plan[1:4]!=(uid,sess[1],row[0]) or form.get('confirm')!='yes':
                            raise web.HTTPConflict(text='确认无效或已过期，请重新预检')
                        op,params,public,probe,shared=plans.pop(ticket)[4:]
                        if '_rules' in params and params['_rules']!=get(33,[]):raise web.HTTPConflict(text='入站规则已更新，重新预检')
                        if params['ImageId']!=get(31,''):
                            raise web.HTTPConflict(text='全局镜像已更新，请重新预检')
                        if params.get('AutoReleaseTime'):
                            if form.get('release_confirm')!='yes':
                                raise web.HTTPBadRequest(text='请确认由阿里云按所选时间自动释放实例')
                            validate_release_time(params['AutoReleaseTime'])
                        if public and form.get('network')!='yes':
                            raise web.HTTPBadRequest(text='请重新预检并确认公网资源费用')
                        if occupied(uid,now):raise web.HTTPConflict(text='账号正在创建或等待云端同步')
                        submitting.add(uid)
                        try:
                            account,instances=await asyncio.wait_for(cloud_inventory(ak,secret,uid=uid,job=ticket,source='创建前核对'),45)
                        except Exception:raise web.HTTPConflict(text='实例核对失败，未提交创建') from None
                        finally:submitting.discard(uid)
                        now=int(time.time())
                        if account!=uid or instances or occupied(uid,now):
                            raise web.HTTPConflict(text='账号已有香港实例或任务，请先核对')
                        allow_create_traffic(uid,now)
                        reserve_create(ticket,uid,op,now,'待核对 · 请勿重复提交')
                    else:
                        op,params=cloud_plan(form,get(31,''))
                        if not params['VSwitchId']:params['_rules']=get(33,[])
                        public=op=='RunInstances' and form.get('public')=='yes'
                        shared=form.get('shared_bw')=='yes'
                        if shared and not public:raise web.HTTPBadRequest(text='500 Mbps 共享带宽需要勾选自动绑定 EIP')
                        ticket=secrets.token_hex(16)
                        probe=op=='RunInstances' and form.get('probe')=='yes'
                        if probe and (not public or not get(2,None)):
                            raise web.HTTPConflict(text='自动安装需要勾选 EIP 并先配置 DNSPod')
                    check=action!='execute'
                    payload=dict(params,DryRun='true' if check else 'false',ClientToken=secrets.token_hex(16) if check else ticket)
                    if not check:payload=create_payload(payload,ticket,uid)
                    if not check and op=='RunInstances' and (probe or not params['VSwitchId']):
                        bindings[uid]=asyncio.create_task(bind_job(uid,row[0],'香港',ticket,payload,probe,public,shared=shared))
                        raise web.HTTPSeeOther('/?view=aliyun')
                    try:
                        if not check:submitting.add(uid)
                        try:data=await asyncio.wait_for(cloud_inventory(ak,secret,(uid,op,payload),job=ticket,
                                                                      source='创建预检' if check else '创建实例'),45)
                        finally:
                            if not check:submitting.discard(uid)
                        if check:
                            plans[ticket]=(now+300,uid,sess[1],row[0],op,params,public,probe,shared)
                            release_beijing=''
                            if params.get('AutoReleaseTime'):
                                release_beijing=dt.datetime.strptime(params['AutoReleaseTime'],'%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).astimezone(d.TZ).strftime('%Y-%m-%d %H:%M')
                            return html(view='cloudConfirm',probe=probe,deferred=data.get('deferred'),csrf=sess[1],uid=uid,op=op,params=params,ticket=ticket,public=public,release_beijing=release_beijing,shared_bw=shared)
                        result=data['InstanceIdSets']['InstanceIdSet'][0]
                        accepted_create(ticket,result)
                        cache_created(uid,result)
                        if public:
                            bindings[uid]=asyncio.create_task(bind_job(uid,row[0],result,ticket,shared=shared))
                        result='已提交 · '+result
                    except web.HTTPException as exc:
                        if check and isinstance(exc,web.HTTPBadGateway):
                            print('阿里云预检失败',uid,exc.text,flush=True)
                            raise web.HTTPUnprocessableEntity(text='预检失败：'+exc.text) from None
                        if check:raise
                        result='请核对 · '+exc.text
                    except Exception as exc:
                        if check:
                            detail=f'{op} 预检未完成 · {type(exc).__name__}'
                            print('阿里云预检失败',uid,detail,flush=True)
                            raise web.HTTPUnprocessableEntity(text=detail) from None
                        result='结果未知，请在云控制台核对，勿重复提交'
                    db.execute('UPDATE cloud_jobs SET result=? WHERE ticket=?',(result,ticket))
                    raise web.HTTPSeeOther('/?view=aliyun')
            elif action=='add':
                wants_json=req.headers.get('Accept')=='application/json'
                def reject(error,message):
                    if wants_json:return web.json_response(dict(message=message),status=error.status_code)
                    raise error(text=message)
                label=form.get('label','').strip()
                ak=form.get('ak','').strip()
                secret=form.get('secret','').strip()
                if not 1<=len(label)<=40 or not re.fullmatch('[a-zA-Z0-9]{8,128}',ak) or not 8<=len(secret)<=256:
                    return reject(web.HTTPBadRequest,'账号备注或 AccessKey 格式不正确，请检查后再保存。')
                uid=uid.strip()
                if not re.fullmatch('[1-9][0-9]{0,19}',uid):
                    return reject(web.HTTPBadRequest,'请输入主账号数字 UID。')
                encrypted=reseller.credentials(cloud_key,values=[ak,secret])
                if not db.execute("""INSERT INTO aliyun_accounts(uid,label,encrypted,inventory,stamp,added_order)
                    VALUES(?,?,?,?,?,(SELECT coalesce(max(added_order),0)+1 FROM aliyun_accounts))
                    ON CONFLICT(uid) DO NOTHING""",(uid,label,encrypted,'[]','')).rowcount:
                    return reject(web.HTTPConflict,'该 UID 已接入。若刚刚已点过保存，请刷新列表核对，不用重复添加。')
                if wants_json:return web.json_response(dict(saved=True),status=201)
                raise web.HTTPSeeOther('/?view=aliyun&account_saved=1')
            else:raise web.HTTPBadRequest()
            task=secrets.token_hex(16)
            trace=CLOUD_TRACE.set((task,uid,'立即同步'))
            try:
                state=await sync_cloud_account(uid,row[0],(ak,secret))
                errors=await sync_cloud_details(uid,row[0],(ak,secret))
                result='；'.join(x for x in ('CDT 状态查询失败' if state=='查询失败' else '',errors) if x)
                status='partial' if result else 'ok'
                audit('task',uid,'','立即同步',status,'',result or '实例、CDT 状态、云端用量和可用额度已更新',task)
            except web.HTTPException as exc:
                audit('task',uid,'','立即同步','fail','',f'同步未完成 · HTTP {exc.status}',task)
                raise
            except asyncio.CancelledError:
                audit('task',uid,'','立即同步','verify','','同步中断',task)
                raise
            finally:CLOUD_TRACE.reset(trace)
            raise web.HTTPSeeOther('/?view=aliyun&account_sync='+status)
        if req.path=='/reseller':
            nonlocal sync_task,sync_error,session_jar
            if sync_task and not sync_task.done():raise web.HTTPConflict(text='正在同步')
            action=form.get('action','once')
            if action=='link-node':
                if not get(10,None) or form.get('confirm')!='yes':raise web.HTTPBadRequest()
                try:
                    ident,old=form['original'].split('|')
                    node_id=int(ident)
                    instance,ip=form['target'].split('|')
                except (ValueError,KeyError):raise web.HTTPBadRequest()
                now=int(time.time())
                base,_=link_check(db,get(9,{}),node_id,old,instance,ip,now)
                invite=secrets.token_hex(32)
                digest=hashlib.sha256(invite.encode()).hexdigest()
                db.execute('DELETE FROM relinks WHERE expires<=?',(now,))
                db.execute('INSERT OR REPLACE INTO relinks VALUES(?,?,?,?,?,?,?,?)',
                           (digest,node_id,old,instance,ip,d.month(now),base,now+600))
                return html(view='relink',csrf=sess[1],original=node_id,ip=ip,base=base/d.GB,
                            cmd=install_command(invite,base))
            if action=='save-ua':
                ua=form.get('user_agent','')
                if len(ua)>512 or any(not ' '<=c<='~' for c in ua):
                    raise web.HTTPBadRequest(text='UA 仅支持最多 512 个可打印 ASCII 字符，不允许换行。')
                if ua.strip()!=get(14,''):
                    put(14,ua.strip())
                    session_jar=None
                return web.HTTPSeeOther('/?view=reseller&ua_saved=1')
            if action in ('power-on','power-off'):
                saved=get(10,None)
                key,ip=form.get('instance',''),form.get('old','')
                expected=('运行中',) if action=='power-off' else ('已停止','已关机')
                if not saved or saved['paused'] or form.get('confirmed')!='yes':
                    raise web.HTTPConflict(text='请核对账号和操作确认')
                matches=[r for r in get(9,{}).get('rows',[]) if r[0]==key and r[1]==ip and r[2] in expected]
                if len(matches)!=1:raise web.HTTPConflict(text='实例状态已变化，请重新同步')
                sync_task=asyncio.create_task(sync_reseller(power=(action,key,ip)))
                return web.HTTPSeeOther('/?view=reseller')
            if action in ('approve-stops','exclude-stops'):
                if not get(10,None):raise web.HTTPConflict()
                review_starts(db,form.getall('pick',[]),action=='approve-stops',time.time())
                return web.HTTPSeeOther('/?view=reseller&reviewed=1')
            if action in ('enable-month','disable-month'):
                if not get(10,None):raise web.HTTPConflict()
                put(12,action=='enable-month')
                db.execute("UPDATE month_starts SET confirmed=0 WHERE attempts=0")
                return web.HTTPSeeOther('/?view=reseller')
            if action in ('enable-ip','disable-ip','change-ip','unlock-ip'):
                saved=get(10,None)
                if not saved or (saved['paused'] and action!='disable-ip'):raise web.HTTPConflict()
                if action=='unlock-ip':
                    if form.get('confirmed')!='yes':raise web.HTTPBadRequest(text='请先核实平台没有进行中的任务')
                    try:node,stamp=int(form['node']),int(form['stamp'])
                    except (ValueError,KeyError):raise web.HTTPBadRequest()
                    if not unlock_change(db,get(9,{}).get('rows',[]),int(time.time()),form.get('instance',''),
                                         node,form.get('old',''),stamp):
                        raise web.HTTPConflict(text='资格或锁定记录已变化，请重新同步后核实。')
                    return web.HTTPSeeOther('/?view=reseller&unlocked=1')
                if action=='change-ip':
                    key=form.get('instance','')
                    choice=change_candidates(db,get(9,{}).get('rows',[]),int(time.time()),manual=True).get(key)
                    if not choice or str(choice[0])!=form.get('node') or choice[1]!=form.get('old'):
                        raise web.HTTPConflict(text='匹配已变化，请重新同步')
                    sync_task=asyncio.create_task(sync_reseller(target=(key,*choice)))
                else:
                    put(11,action=='enable-ip')
                    if action=='enable-ip':put(13,False)
                return web.HTTPSeeOther('/?view=reseller')
            if action=='clear':
                put(12,False)
                put(13,False)
                put(11,False)
                session_jar=None
                db.execute('DELETE FROM relinks')
                db.execute('DELETE FROM settings WHERE id=10')
                keyfile.unlink(missing_ok=True)
                sync_error=''
                return web.HTTPSeeOther('/?view=reseller')
            throttle('reseller',3)
            if action=='now' and get(10,None):
                sync_task=asyncio.create_task(sync_reseller())
                return web.HTTPSeeOther('/?view=reseller')
            if action not in ('once','save') or (get(10,None) and action!='save'):
                raise web.HTTPBadRequest(text='请使用已保存的账号同步，或更新凭据')

            account=form.get('account','').strip()
            pw=form.get('upstream_password','')
            if not account or not pw or len(account)>254 or len(pw)>256 or not (account+pw).isprintable():
                raise web.HTTPBadRequest(text='请检查账号密码')
            sync_error=''
            sync_task=asyncio.create_task(sync_reseller(account,pw,action=='save'))
            return web.HTTPSeeOther('/?view=reseller')
        if req.path=='/shutdown-time':
            raw=form.get('shutdown_minutes','').strip()
            if not re.fullmatch('[0-9]{1,4}',raw) or not 5<=int(raw)<=1440:
                raise web.HTTPBadRequest(text='请输入 5～1440 的整数分钟数，原设置未修改')
            offline=form.get('offline_minutes',str(get(8,30))).strip()
            if not re.fullmatch('[0-9]{1,4}',offline) or not 5<=int(offline)<=1440:
                raise web.HTTPBadRequest(text='失联保护须为 5～1440 分钟')
            policy=get(7,d.DEFAULT_POLICY)
            if any(k in form for k in ('normal','quiet','begin','end')):
                try:policy=[int(form['normal']),int(form['quiet']),form['begin'],form['end']]
                except (KeyError,ValueError,TypeError):raise web.HTTPBadRequest(text='请完整填写退解析设置')
                if not d.valid_policy(policy):
                    raise web.HTTPBadRequest(text='退解析阈值须为 1～194 GB 整数，时段起止不能相同')
            db.execute('BEGIN IMMEDIATE')
            with db:
                put(7,policy)
                put(8,int(offline))
                delta=(int(raw)-get(5,30))*60
                put(5,int(raw))
                db.execute('UPDATE nodes SET ny_until=ny_until+? WHERE ny_until>?',(delta,int(time.time())))
            wake.set()
            return web.HTTPSeeOther('/?view=setup&ok=1')
        if req.path=='/access':
            if 'domain' not in form:raise web.HTTPBadRequest()
            domain=form['domain'].strip().lower()
            if domain and (len(domain)>253 or '.' not in domain or
                    not re.fullmatch('[a-z][a-z0-9-]*',domain.split('.')[-1]) or
                    not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',part) for part in domain.split('.'))):
                return html(view='access',csrf=sess[1],domain=get(4,''),
                            error='请输入完整域名，不含协议、端口、通配符或路径，原设置未修改。')
            if domain!=get(4,''):
                put(4,domain)
                sessions.clear()
                res=web.HTTPSeeOther('/')
                res.del_cookie('cdt')
                return res
            return web.HTTPSeeOther('/?view=access&ok=1')
        if req.path=='/sk5':
            port=form.get('port','').strip()
            user=form.get('username','').strip()
            proxy_password=form.get('password','')
            if form.get('action')!='stop' and (not re.fullmatch('[0-9]{1,5}',port) or not 1024<=int(port)<=65535 or int(port)==8787 or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',user)):
                raise web.HTTPBadRequest(text='请填写有效端口及账号')
            if form.get('action')!='stop' and proxy_password and (not 8<=len(proxy_password)<=128 or any(ord(c)<33 or ord(c)>126 for c in proxy_password)):
                raise web.HTTPBadRequest(text='密码须为 8～128 位可见字符')
            old=get(34,{})
            if form.get('action')=='stop':
                if old.get('enabled'):
                    old.update(enabled=False,until=int(time.time())+60)
                    put(34,old)
                return web.HTTPSeeOther('/?view=pool&sk5_saved=1')
            pool=form.get('node')=='pool'
            auto=form.get('node')=='auto'
            until=old.get('until',0)
            if old.get('pool') and not pool and (old.get('enabled') or time.time()<until):
                raise web.HTTPConflict(text='请先停用多节点模式，等待 60 秒后再改用单节点')
            try:
                source=ipv4(form.get('source','').strip())
                nid=0 if pool else old.get('node',0) if auto and old.get('enabled') else 0 if auto else int(form.get('node',''))
                if not (auto or pool) and not 0<nid<2**63:raise ValueError()
            except ValueError:raise web.HTTPBadRequest(text='请选择自动或一台固定节点，并填写单个公网 IPv4')
            if auto or pool:
                ip=old.get('ip','') if nid else ''
            else:
                row=db.execute("SELECT ip FROM nodes WHERE id=? AND phase!='retired'",(nid,)).fetchone()
                if not row:raise web.HTTPBadRequest(text='节点不存在或已退役')
                ip=row['ip']
                if (old.get('node'),old.get('ip'))!=(nid,ip) and (old.get('enabled') or time.time()<until):
                    raise web.HTTPConflict(text='请先停用旧节点，等待 60 秒后再切换')
                until=0
            if not proxy_password and not old.get('verifier'):raise web.HTTPBadRequest(text='首次启用请重新设置独立密码')
            verifier=old.get('verifier')
            if proxy_password:
                proc=await asyncio.create_subprocess_exec('/usr/bin/openssl','passwd','-6','-stdin',
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE)
                out,_=await proc.communicate((proxy_password+'\n').encode())
                verifier=out.decode().strip()
                if proc.returncode or not verifier.startswith('$6$'):raise web.HTTPInternalServerError()
            if get(34,{})!=old:raise web.HTTPConflict(text='配置已变化，请刷新后重试')
            put(34,dict(enabled=True,auto=auto,pool=pool,node=nid,ip=ip,until=until,port=int(port),username=user,
                        source=source,verifier=verifier,rev=secrets.token_hex(16)))
            return web.HTTPSeeOther('/?view=pool&sk5_saved=1')
        if req.path=='/ny':
            cfg=get(3,{})
            enabled=form.get('enabled')=='on'
            try:
                if form.get('command','').strip():
                    cfg=parse_ny(form['command'])
                if enabled and not cfg.get('token'):raise ValueError()
            except ValueError:
                prev=get(3,{})
                return html(view='ny',csrf=sess[1],enabled=prev.get('enabled'),configured='token' in prev,
                            error='请粘贴完整的官方 rel_nodeclient 命令，面板地址使用 HTTPS。')
            async with gate:
                if not session(req):raise web.HTTPUnauthorized()
                put(3,dict(cfg,enabled=enabled))
                wake.set()
            return web.HTTPSeeOther('/?view=ny&ok=1')
        if req.path=='/password':
            throttle('change'+req.remote,6)
            def reject(message):
                return html(view='password',csrf=sess[1],error=message)
            current=form.get('current','')
            new=form.get('new','')
            if not current or not hmac.compare_digest(
                    await asyncio.to_thread(password,current,auth['salt']),auth['hash']):
                return reject('旧密码不正确')
            if len(new)<14 or len(new)>256 or not new.strip():
                return reject('新密码应为 14 至 256 个字符，不能全为空白')
            if new!=form.get('confirm'):
                return reject('两次输入的新密码不一致')
            if new==current:
                return reject('新密码不能和旧密码相同')
            salt=secrets.token_hex(16)
            digest=await asyncio.to_thread(password,new,salt)
            if session(req)!=sess:raise web.HTTPUnauthorized()
            updated=dict(auth,salt=salt,hash=digest)
            tmp=root/('auth-'+secrets.token_hex(12)+'.tmp')
            try:
                with tmp.open('x') as f:
                    os.chmod(tmp,0o600)
                    json.dump(updated,f)
                    f.flush()
                    os.fsync(f.fileno())
                tmp.replace(root/'auth.json')
            except OSError:
                tmp.unlink(missing_ok=True)
                return reject('保存失败，密码未更改，请检查磁盘空间和目录权限')
            auth.update(updated)
            sessions.clear()
            res=web.HTTPSeeOther('/?changed=1')
            res.del_cookie('cdt')
            return res
        if req.path=='/logout':
            sessions.pop(req.cookies['cdt'],None)
            res=web.HTTPSeeOther('/')
            res.del_cookie('cdt')
            return res
        if req.path=='/rotate':
            put(1,secrets.token_hex(32))
            return web.HTTPSeeOther('/?view=join&ok=1')
        async with gate:
            old=get(2,{})
            try:
                target=form.get('target',old.get('sub',''))
                extra=target!=old.get('sub','')
                current=next((g for g in d.groups(old) if g['sub']==target),{})
                if not old and not form.get('zone'):raise RuntimeError('请先配置主域名')
                if target and not current:raise RuntimeError('记录已变动，请刷新页面')
                others=[g for g in old.get('groups',[]) if g['sub']!=target]
                active=d.pool(db,target)
                action=form.get('action','save')
                if action in ('pause','resume','delete'):
                    if not current:raise RuntimeError('找不到该组')
                    if action=='delete':
                        if not extra or active or not current.get('paused'):
                            raise RuntimeError('请先暂停附加组，待记录全部退出后再删除')
                        old['groups']=others
                    else:
                        item=next(g for g in [old]+old.get('groups',[]) if g['sub']==target)
                        if action=='resume' and active:raise RuntimeError('请等待本组清退完成再恢复')
                        if action=='resume' and await asyncio.to_thread(d.snapshot,current):
                            raise RuntimeError('已有 A 记录，请先核对归属')
                        item['paused']=action=='pause'
                    put(2,old)
                    wake.set()
                    return web.HTTPSeeOther('/?view=setup&ok=1')
                cfg={k:form.get(k,'').strip() for k in ('zone','sub','id','key')}
                if extra:cfg.update(zone=old['zone'],id=old['id'],key=old['key'])
                cfg.update(priority=int(form.get('priority',current.get('priority',1))),paused=current.get('paused',False))
                if not 1<=cfg['priority']<=99:raise RuntimeError('优先级限 1～99')
                cfg.update(limit=int(form['limit']),ttl=int(form['ttl']))
                if form.get('split')=='1':
                    cfg['lines']={k:int(form.get(k,'0')) for k in d.CARRIERS}
                    if not all(1<=n<=10 for n in cfg['lines'].values()):raise RuntimeError('每条线路限 1～10 台')
                    cfg['limit']=sum(cfg['lines'].values())
                if active and bool(current.get('lines'))!=bool(cfg.get('lines')):
                    if cfg.get('lines') or cfg['limit']:
                        raise RuntimeError('切换模式请先取消分线路并将普通目标设为 0，等全部退出后再切换')
                    cfg['lines']=dict.fromkeys(d.CARRIERS,0)
                cfg['zone']=cfg['zone'].lower().rstrip('.')
                cfg['sub']=cfg['sub'].lower()
                name=cfg['zone'] if cfg['sub']=='@' else cfg['sub']+'.'+cfg['zone']
                if '.' not in cfg['zone'] or len(name)>253 or not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in name.split('.')):
                    raise RuntimeError('请核对域名及主机记录')
                if not 1<=cfg['ttl']<=604800 or (not cfg.get('lines') and not 0<=cfg['limit']<=30):raise RuntimeError('名额或 TTL 无效')
                if not cfg['id'] and not cfg['key'] and old:cfg.update(id=old['id'],key=old['key'])
                if not cfg['key'] or not cfg['id']:raise RuntimeError('请同时填写 SecretId 和 SecretKey')
                if any(g['sub']==cfg['sub'] and g['sub']!=target for g in d.groups(old)):
                    raise RuntimeError('主机记录重复')
                if extra and (not re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',cfg['sub']) or (target and cfg['sub']!=target)):
                    raise RuntimeError('附加组只支持单级主机记录，改名请新建')
                if others and cfg['zone']!=old['zone']:raise RuntimeError('请先移除附加组再更换主域名')
                if active and any(cfg[k]!=current[k] for k in ('zone','sub','ttl')):
                    raise RuntimeError('请先将名额设为 0，待旧记录全部退出后再修改域名或 TTL')
                records=await asyncio.to_thread(d.snapshot,cfg)
                if cfg.get('lines') and cfg['limit']:
                    owned={rid for r in active for rid in (r['rid'],r['alias_id']) if rid}
                    if records.keys()-owned:raise RuntimeError('存在非本系统线路记录，请先核对')
                if not active and records and cfg['limit']:
                    raise RuntimeError('请使用独立主机记录；此名称已有 A 记录')
                if extra:
                    item={k:v for k,v in cfg.items() if k not in ('zone','id','key')}
                    position=next((i for i,g in enumerate(old.get('groups',[])) if g['sub']==target),len(others))
                    others.insert(position,item)
                    cfg=old
                if others:cfg['groups']=others
                put(2,cfg)
                wake.set()
            except Exception as e:
                return html(view='setup',csrf=sess[1],groups=group_view(old,True),cfg={k:old.get(k) for k in ('zone','sub','limit','ttl','lines') if k in old},error=public_error(e))
        return web.HTTPSeeOther('/?view=setup&ok=1')
    async def node(req):
        join=req.path=='/api/join'
        throttle(('j' if join else 'h')+req.remote,12 if join else 30)
        try:
            ip=ipv4(req.remote)
            obj=await req.json()
            used=obj['used']
            token=obj['token']
            if not re.fullmatch('[0-9a-f]{64}',token) or type(used)!=int or not 0<=used<10**15:raise ValueError()
        except (KeyError,TypeError,ValueError):raise web.HTTPBadRequest()
        key=hashlib.sha256(token.encode()).hexdigest()
        now=int(time.time())
        cycle=d.month(now)
        modern=obj.get('guard195') is True
        policy=get(7,d.DEFAULT_POLICY)
        limit=d.threshold(policy,now) if modern else 180
        if join:
            invite=obj.get('invite')
            if not isinstance(invite,str):raise web.HTTPForbidden()
            grant=db.execute('SELECT * FROM relinks WHERE digest=? AND expires>? AND cycle=?',
                             (hashlib.sha256(invite.encode()).hexdigest(),now,cycle)).fetchone()
            if grant:
                if not modern or ip!=grant['ip'] or used!=grant['base']:raise web.HTTPForbidden()
                if grant['old']==grant['ip']:
                    async with gate:
                        now=int(time.time())
                        cycle=d.month(now)
                        db.execute('BEGIN IMMEDIATE')
                        with db:
                            if not db.execute('SELECT 1 FROM relinks WHERE digest=? AND expires>? AND cycle=?',
                                              (grant['digest'],now,cycle)).fetchone():raise web.HTTPForbidden()
                            row,base=same_ip_restore(grant['node'],now)
                            if row['ip']!=ip or base!=used:raise web.HTTPConflict(text='IP 或用量已变化，请重新生成恢复命令')
                            try:
                                db.execute("""UPDATE nodes SET token=?,seen=0,used=?,net='unknown',ny='absent',
                                    checked=0,attempted=0,bbr=NULL,guard195=1,cloud_missing=NULL,
                                    reached_at=CASE WHEN cycle=? THEN reached_at ELSE NULL END,cycle=? WHERE id=?""",
                                    (key,used,cycle,cycle,row['id']))
                            except sqlite3.IntegrityError:raise web.HTTPConflict(text='节点凭据已存在，请重新生成恢复命令') from None
                            db.execute('UPDATE cloud_probe SET digest=? WHERE node=? AND digest=?',(key,row['id'],row['token']))
                            db.execute('DELETE FROM relinks WHERE digest=?',(grant['digest'],))
                        sk5_ready.pop((row['id'],ip),None)
                    wake.set()
                    return web.json_response(dict(ip=ip,policy=policy,offline_minutes=get(8,30),shutdown_minutes=get(5,30)))
                base,until=link_check(db,get(9,{}),grant['node'],grant['old'],grant['instance'],ip,now)
                if base>used:raise web.HTTPConflict(text='用量已变化，请重新生成命令')
                if not get(2,None):raise web.HTTPConflict(text='请先配置 DNSPod')
                db.execute('BEGIN IMMEDIATE')
                with db:
                    db.execute("""UPDATE nodes SET token=?,ip=?,seen=0,used=?,net='unknown',ny='absent',
                        checked=0,attempted=0,bbr=NULL,synced_until=?,guard195=1,
                        cloud_kind=NULL,cloud_due=NULL,cloud_missing=NULL,cloud_gone=NULL,
                        reached_at=CASE WHEN cycle=? THEN reached_at ELSE NULL END,cycle=? WHERE id=?""",
                        (key,ip,used,until,cycle,cycle,grant['node']))
                    db.execute('DELETE FROM relinks WHERE digest=?',(grant['digest'],))
                return web.json_response(dict(ip=ip,policy=policy,offline_minutes=get(8,30),shutdown_minutes=get(5,30)))
            enrollment=enrollments.get(invite)
            if enrollment:
                if enrollment['node'] or enrollment['ip']!=ip or enrollment['expires']<=now or not modern:
                    raise web.HTTPForbidden()
                if cycle!=enrollment['cycle'] or used!=enrollment['base'] or used!=spent(enrollment['uid'],cycle):
                    raise web.HTTPForbidden()
            elif not hmac.compare_digest(invite.encode(),get(1,'').encode()):raise web.HTTPForbidden()
            if db.execute('SELECT 1 FROM relinks WHERE expires>? AND cycle=? AND ? IN (ip,old)',(now,cycle,ip)).fetchone():
                raise web.HTTPConflict(text='等待原节点重新关联，请使用专属命令')
            if used>=(195 if enrollment else limit)*d.GB:raise web.HTTPBadRequest()
            if not get(2,None):raise web.HTTPConflict(text='请先配置 DNSPod')
            if db.execute("SELECT 1 FROM nodes WHERE old_ip=?",(ip,)).fetchone():raise web.HTTPConflict()
            prior=db.execute("SELECT * FROM nodes WHERE ip=? AND phase!='retired'",(ip,)).fetchone()
            if enrollment and prior:raise web.HTTPConflict(text='IP 已登记，需人工核对')
            if prior and (prior['joined']>now-180 or prior['seen']>now-180 or prior['phase']!='waiting'):raise web.HTTPConflict()
            if prior and prior['cycle']==cycle and prior['used']>used:raise web.HTTPConflict()
            db.execute('BEGIN IMMEDIATE')
            try:
                if prior:db.execute("UPDATE nodes SET phase='retired' WHERE id=?",(prior['id'],))
                created=db.execute('INSERT INTO nodes(ip,token,used,cycle,joined) VALUES (?,?,?,?,?)',(ip,key,used,cycle,now)).lastrowid
                if enrollment:
                    db.execute("INSERT OR REPLACE INTO cloud_base VALUES(?,?,?)",(created,cycle,used))
                    db.execute("INSERT OR REPLACE INTO cloud_probe VALUES(?,?,?,?)",
                               (created,key,enrollment['uid'],enrollment['ecs']))
                    if enrollment.get('payg'):
                        db.execute("UPDATE nodes SET cloud_kind='payg',cloud_due=? WHERE id=?",(enrollment['due'],created))
                if ip in dates:
                    db.execute('UPDATE nodes SET synced_until=? WHERE token=?',(dates[ip],key))
                db.execute('COMMIT')
                if enrollment:enrollment['node']=created
            except sqlite3.IntegrityError:
                db.execute('ROLLBACK')
                raise web.HTTPConflict()
            except Exception:
                db.execute('ROLLBACK')
                raise
            return web.json_response(dict(ip=ip,policy=policy,offline_minutes=get(8,30),shutdown_minutes=get(5,30)))
        lookup="SELECT * FROM nodes WHERE token=? AND phase!='retired'"
        row=db.execute(lookup,(key,)).fetchone()
        if not row:raise web.HTTPForbidden()
        if req.path=='/api/update':
            idle=(ip==row['ip'] and row['phase']=='waiting' and row['rid'] is None
                  and row['alias_id'] is None and not row['old_ip'] and not row['failures']
                  and row['ny'] in ('ready','absent') and not row['ny_until']
                  and not row['reached_at'] and row['cycle']==cycle and now-row['seen']<90
                  and row['used']<min(row['exit_gb'],limit,190)*d.GB)
            return web.json_response(dict(digest=DIGEST if idle else ''))
        if obj.get('limit_stop') is True:
            if (ip!=row['ip'] or obj.get('cycle')!=cycle or row['cycle']!=cycle or not modern
                    or (used<195*d.GB and not row['reached_at'] and used<row['exit_gb']*d.GB)):
                raise web.HTTPConflict()
            account_usage(row['id'],key,cycle,used)
            record_limit(db,row,get(9,{}),now)
            db.execute("""INSERT INTO cloud_stop_reports(node,digest,cycle,stamp)
                SELECT node,digest,?,? FROM cloud_probe WHERE node=? AND digest=?
                ON CONFLICT(node) DO UPDATE SET digest=excluded.digest,cycle=excluded.cycle,stamp=excluded.stamp""",
                (cycle,now,row['id'],key))
            db.execute("UPDATE cloud_auto SET report=? WHERE ticket!='' AND node=? AND ip=?",(now,row['id'],ip))
            return web.json_response(dict(ok=True))
        net=obj.get('net','unknown')
        if net not in ('ok','bad','unknown'):raise web.HTTPBadRequest()
        if row['ip']!=ip:
            async with gate:
                row=db.execute(lookup,(key,)).fetchone()
                if not row:raise web.HTTPForbidden()
                if row['ip']!=ip and not d.move(db,row,ip):raise web.HTTPConflict()
                if ip in dates:
                    db.execute('UPDATE nodes SET synced_until=? WHERE token=?',(dates[ip],key))
                row=db.execute(lookup,(key,)).fetchone()
                now=int(time.time())
                cycle=d.month(now)
                wake.set()
        if net=='ok' and row['phase']=='waiting' and db.execute(
                'SELECT 1 FROM ip_changes WHERE node=? AND stamp>? AND old!=?',
                (row['id'],now-120,ip)).fetchone():net='unknown'
        if modern and obj.get('cycle',cycle)!=cycle:
            return web.json_response(dict(ip=ip,policy=policy,status='月份同步中',failed=False,offline_minutes=get(8,30),shutdown_minutes=get(5,30)))
        if row['cycle']!=cycle and row['phase']=='waiting' and row['failures']>=3:
            db.execute("UPDATE nodes SET failures=0,note='' WHERE id=?",(row['id'],))
            row=db.execute(lookup,(key,)).fetchone()
        if row['cycle']==cycle:used=max(used,row['used'])
        ny=obj.get('ny','legacy')
        bbr=obj.get('bbr')
        if not isinstance(ny,str) or ny not in NY_LABEL or (bbr is not None and type(bbr)!=bool):
            raise web.HTTPBadRequest()
        if obj.get('probe_ip')!=ip:net='unknown'
        if row['net']=='bad':net='bad'
        reached=row['reached_at'] if row['cycle']==cycle else None
        exited=bool(reached) or used>=limit*d.GB or (modern and obj.get('exited') is True)
        if exited and not reached and (modern or row['cycle']!=cycle or row['used']<limit*d.GB):
            reached=now
        db.execute('UPDATE nodes SET seen=?,used=?,cycle=?,ny=?,bbr=?,net=?,reached_at=?,guard195=?,exit_gb=?,cloud_missing=NULL WHERE id=?',
                   (now,used,cycle,ny,bbr,net,reached,modern,limit,row['id']))
        account_usage(row['id'],key,cycle,used)
        if exited or now-row['seen']>=60 or row['cycle']!=cycle:
            db.execute("""UPDATE month_starts SET status=CASE WHEN attempts>0 THEN '已恢复' ELSE '已自行上线' END
                WHERE node=? AND stopped<? AND status IN ('疑似','等待重置','确认中','拒绝','待核实','开机中')""",(row['id'],now-45))
        if ny!=row['ny'] or net!=row['net'] or not row['seen'] or reached!=row['reached_at']:wake.set()
        stale=time.monotonic()>=recovery_until and row['phase']!='waiting' and now-max(row['checked'],row['attempted'],row['joined'])>180
        settings=get(3,{})
        reply=dict(ip=ip,policy=policy,offline_minutes=get(8,30),shutdown_minutes=get(5,30),blocked=net=='bad',status='IP 异常，等待换址' if net=='bad' else '换址中' if row['old_ip'] else PHASE[row['phase']],failed=row['failures']>=3 or stale,ny_enabled=bool(settings.get('enabled')))
        if modern and exited:reply['exit_cycle']=cycle
        if row['ny_until']>0:
            if net=='bad' or exited or ny in ('ready','absent','installing'):
                db.execute('UPDATE nodes SET ny_until=0 WHERE id=? AND ny_until=?',(row['id'],row['ny_until']))
            elif row['phase']!='live':
                reply['ny_grace']=max(0,row['ny_until']-now)
        if (net=='ok' and not row['cloud_gone'] and d.deadline(row)>now and not row['old_ip'] and reply['ny_enabled'] and ny=='ready' and row['phase']=='live' and row['rid'] is not None
                and not row['failures'] and row['cycle']==cycle and not exited
                and 0<=now-row['checked']<=60 and 0<row['seen']<=now and now-row['seen']<180):
            reply['ny_start']=dict(token=settings['token'],url=settings['url'])
        return web.json_response(reply)
    async def worker():
        next_archive=0
        def sync(cfg):
            nonlocal next_archive
            con=d.connect(path)
            try:
                d.refresh(con,cfg)
                archive_cloud_nodes(con,int(time.time()))
                if time.monotonic()>=next_archive:
                    next_archive=time.monotonic()+3600
                    con.execute('DELETE FROM group_usage WHERE minute<?',(int(time.time())//60-32*1440,))
                    archive_expired(con,cfg,int(time.time()))
            finally:con.close()
        while True:
            wake.clear()
            async with gate:
                cfg=get(2,None)
                if cfg:
                    try:
                        cfg['recovering']=time.monotonic()<recovery_until
                        cfg['ny_enabled']=bool(get(3,{}).get('enabled'))
                        await asyncio.to_thread(sync,cfg)
                        last.update(msg='巡检运行中',at=int(time.time()))
                    except Exception as exc:
                        last.update(msg=public_error(exc),at=int(time.time()))
            await asyncio.sleep(3)
            try:await asyncio.wait_for(wake.wait(),12)
            except asyncio.TimeoutError:pass
    async def lifecycle(app):
        clock=asyncio.create_task(sync_clock())
        task=asyncio.create_task(worker())
        auto=asyncio.create_task(auto_loop())
        account_clock=asyncio.create_task(account_sync_clock())
        swap_clock=asyncio.create_task(cloud_swap_clock())
        shared_clock=asyncio.create_task(bandwidth_clock())
        yield
        auto.cancel()
        account_clock.cancel()
        swap_clock.cancel()
        shared_clock.cancel()
        await asyncio.gather(auto,account_clock,swap_clock,shared_clock,return_exceptions=True)
        for job in bindings.values():job.cancel()
        await asyncio.gather(*bindings.values(),return_exceptions=True)
        clock.cancel()
        task.cancel()
        if sync_task and not sync_task.done():
            sync_task.cancel()
            await asyncio.gather(sync_task,return_exceptions=True)
        await asyncio.gather(task,clock,return_exceptions=True)
        db.close()
    async def script(req):
        return web.Response(body=(HERE/'panel.js').read_bytes(),content_type='application/javascript',charset='utf-8')
    app=web.Application(middlewares=[secure],client_max_size=8192)
    app.cleanup_ctx.append(lifecycle)
    app.add_routes([web.get('/',home),web.get('/panel.js',script),web.get('/panel-script',script),web.get('/data',data),web.get('/dns-log',dns_log),web.get('/aliyun/logs',cloud_logs),web.get('/api-egress/status',api_egress_status),web.get('/inventory',inventory),web.post('/login',login),
        web.post('/recover-node',setting),web.post('/api-egress',setting),web.post('/aliyun',setting),web.post('/reseller',setting),web.post('/shutdown-time',setting),web.post('/access',setting),web.post('/ny',setting),web.post('/sk5',setting),web.post('/password',setting),web.post('/settings',setting),web.post('/rotate',setting),web.post('/logout',setting),
        web.post('/api/sk5',sk5_config),web.post('/api/join',node),web.post('/api/beat',node),web.post('/api/update',node)])
    return app

async def check_socks_runtime():
    """Exercise the lazy SOCKS/async imports without an external network request."""
    import httpx

    async def peer(reader,writer):
        try:
            version,count=await reader.readexactly(2)
            methods=await reader.readexactly(count)
            if version!=5 or 2 not in methods:return
            writer.write(b'\x05\x02')
            await writer.drain()
            if await reader.readexactly(13)!=b'\x01\x05probe\x05probe':return
            writer.write(b'\x01\x00')
            await writer.drain()
            if await reader.readexactly(4)!=b'\x05\x01\x00\x03':return
            size=(await reader.readexactly(1))[0]
            if await reader.readexactly(size+2)!=b'cdt-check.invalid\x00\x50':return
            writer.write(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50')
            await writer.drain()
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server=await asyncio.start_server(peer,'127.0.0.1',0)
    async with server:
        port=server.sockets[0].getsockname()[1]
        proxy=httpx.Proxy(f'socks5://127.0.0.1:{port}',auth=('probe','probe'))
        async with httpx.AsyncClient(proxy=proxy,http2=True,trust_env=False,timeout=5) as client:
            result=await asyncio.wait_for(client.get('http://cdt-check.invalid/'),6)
        if result.status_code!=204:raise RuntimeError('SOCKS5 runtime probe failed')
    print('SOCKS5 runtime OK')

if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:2]==['init']:configure(sys.argv[2])
    elif sys.argv[1:]==['reset']:reset()
    elif sys.argv[1:]==['check-socks']:asyncio.run(check_socks_runtime())
    else:
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(ROOT/'cert.pem',ROOT/'key.pem')
        pin=hashlib.sha256(ssl.PEM_cert_to_DER_cert((ROOT/'cert.pem').read_text())).hexdigest()
        async def startup():
            return make_app(ROOT,json.loads((ROOT/'auth.json').read_text()),pin)
        web.run_app(startup(),host='0.0.0.0',port=8787,
                    ssl_context=ctx,access_log=None,backlog=1024)
