import calendar, functools, sqlite3, re
import datetime as dt
import time
import dnspod

GB=10**9
TZ=dt.timezone(dt.timedelta(hours=8))
DEADLINE_SQL="CASE WHEN cloud_kind='payg' THEN coalesce(cloud_due,253402214400) ELSE coalesce(synced_until,expires(joined)) END"
QUEUE_ORDER=f"date({DEADLINE_SQL},'unixepoch','+8 hours') ASC, used DESC, joined ASC, id ASC"

def expiry(joined):
    start=dt.datetime.fromtimestamp(joined,TZ)
    year=start.year+(start.month==12)
    month=start.month%12+1
    day=min(start.day,calendar.monthrange(year,month)[1])
    return start.replace(year=year,month=month,day=day)

@functools.lru_cache(maxsize=16384)
def expires(joined):
    return int(expiry(joined).timestamp()) if joined else 253402214400

DEFAULT_POLICY=[190,193,'02:00','09:00']

def valid_policy(v):
    return (isinstance(v,list) and len(v)==4 and all(type(n) is int and 1<=n<195 for n in v[:2])
            and all(isinstance(x,str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',x) for x in v[2:])
            and v[2]!=v[3])

def threshold(policy,now):
    normal,quiet,start,end=policy
    clock=dt.datetime.fromtimestamp(now,TZ).strftime('%H:%M')
    low=start<=clock<end if start<end else clock>=start or clock<end
    return quiet if low else normal

def deadline(row):
    if row['cloud_kind']=='payg':return row['cloud_due'] or expires(0)
    return row['synced_until'] or expires(row['joined'])

def month(now):
    return dt.datetime.fromtimestamp(now,TZ).strftime('%Y-%m')

def connect(path):
    db=sqlite3.connect(path,isolation_level=None,timeout=5)
    db.create_function('expires',1,expires,deterministic=True)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA synchronous=NORMAL')
    return db

def init(db):
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS nodes(
        id INTEGER PRIMARY KEY, ip TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
        joined INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL, cycle TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT 'waiting', rid INTEGER, failures INTEGER DEFAULT 0,
        note TEXT DEFAULT '', checked INTEGER DEFAULT 0, attempted INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS pool ON nodes(phase,id);
    CREATE INDEX IF NOT EXISTS address ON nodes(ip);
    CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, data TEXT);
    CREATE TABLE IF NOT EXISTS daily_usage(day TEXT PRIMARY KEY, amount INTEGER, first_seen INTEGER, last_seen INTEGER);
    CREATE TABLE IF NOT EXISTS hourly_usage(
        slot INTEGER PRIMARY KEY, amount INTEGER, first_seen INTEGER, last_seen INTEGER, max_gap INTEGER);
    CREATE TRIGGER IF NOT EXISTS hourly_delta AFTER UPDATE OF used ON nodes
    WHEN NEW.seen>0 AND NEW.phase!='retired' BEGIN
        INSERT INTO hourly_usage VALUES(NEW.seen/3600,
            max(0,NEW.used-CASE WHEN NEW.cycle=OLD.cycle THEN OLD.used ELSE 0 END),NEW.seen,NEW.seen,0)
        ON CONFLICT(slot) DO UPDATE SET amount=amount+excluded.amount,
            max_gap=max(max_gap,excluded.last_seen-last_seen),last_seen=max(last_seen,excluded.last_seen);
    END;
    CREATE TRIGGER IF NOT EXISTS daily_delta AFTER UPDATE OF used ON nodes
    WHEN NEW.seen>0 AND NEW.phase!='retired' BEGIN
        INSERT INTO daily_usage VALUES(date(NEW.seen,'unixepoch','+8 hours'),
            max(0,NEW.used-CASE WHEN NEW.cycle=OLD.cycle THEN OLD.used ELSE 0 END),NEW.seen,NEW.seen)
        ON CONFLICT(day) DO UPDATE SET amount=amount+excluded.amount,last_seen=max(last_seen,excluded.last_seen);
    END;
    """)

    columns={r[1] for r in db.execute('PRAGMA table_info(nodes)')}
    if 'synced_until' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN synced_until INTEGER')
    if 'carrier' not in columns:
        db.execute("ALTER TABLE nodes ADD COLUMN carrier TEXT NOT NULL DEFAULT '默认'")
    if 'alias_id' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN alias_id INTEGER')
    if 'guard195' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN guard195 INTEGER NOT NULL DEFAULT 0')
    if 'exit_gb' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN exit_gb INTEGER NOT NULL DEFAULT 180')
    if 'archived_at' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN archived_at INTEGER')
    if 'ny' not in columns:
        db.execute("ALTER TABLE nodes ADD COLUMN ny TEXT NOT NULL DEFAULT 'legacy'")
    if 'bbr' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN bbr INTEGER')

    if 'old_ip' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN old_ip TEXT')

    if 'net' not in columns:
        db.execute("ALTER TABLE nodes ADD COLUMN net TEXT NOT NULL DEFAULT 'unknown'")

    # -1: scheduled removal pending DNS confirmation; positive: NY stop deadline.
    if 'reached_at' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN reached_at INTEGER')
    if 'cloud_drain' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN cloud_drain INTEGER NOT NULL DEFAULT 0')
    if 'ny_until' not in columns:
        db.execute('ALTER TABLE nodes ADD COLUMN ny_until INTEGER NOT NULL DEFAULT 0')

    if 'dns_group' not in columns:
        db.execute("ALTER TABLE nodes ADD COLUMN dns_group TEXT NOT NULL DEFAULT ''")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS group_usage(sub TEXT,minute INTEGER,amount INTEGER,PRIMARY KEY(sub,minute));
    CREATE TRIGGER IF NOT EXISTS group_delta AFTER UPDATE OF used ON nodes
    WHEN NEW.dns_group!='' AND (NEW.phase IN ('live','removing') OR NEW.ny_until>NEW.seen)
       AND OLD.seen>0 AND NEW.seen-OLD.seen BETWEEN 0 AND 179 BEGIN
        INSERT INTO group_usage VALUES(NEW.dns_group,NEW.seen/60,
            max(0,NEW.used-CASE WHEN NEW.cycle=OLD.cycle THEN OLD.used ELSE 0 END))
        ON CONFLICT(sub,minute) DO UPDATE SET amount=amount+excluded.amount;
    END;
    """)
    for name,kind in [('cloud_kind','TEXT'),('cloud_due','INTEGER'),('cloud_missing','INTEGER'),('cloud_gone','INTEGER')]:
        if name not in columns:db.execute(f'ALTER TABLE nodes ADD COLUMN {name} {kind}')
    if 'dns_reason' not in columns:
        db.execute("ALTER TABLE nodes ADD COLUMN dns_reason TEXT NOT NULL DEFAULT ''")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS dns_events(
        seq INTEGER PRIMARY KEY,stamp INTEGER,host TEXT,sub TEXT,node INTEGER,ip TEXT,line TEXT,event TEXT,reason TEXT);
    CREATE INDEX IF NOT EXISTS dns_events_sub ON dns_events(sub,seq);
    CREATE TRIGGER IF NOT EXISTS dns_transition AFTER UPDATE OF phase ON nodes
    WHEN (NEW.phase='live' AND (OLD.phase='adding' OR (OLD.old_ip IS NOT NULL AND NEW.old_ip IS NULL)))
      OR (OLD.phase='removing' AND NEW.phase='waiting')
    BEGIN
        INSERT INTO dns_events(stamp,host,sub,node,ip,line,event,reason)
        VALUES(cast(strftime('%s','now') AS INTEGER),
            CASE WHEN NEW.dns_group='@' THEN '' ELSE NEW.dns_group||'.' END ||
            coalesce((SELECT json_extract(data,'$.zone') FROM settings WHERE id=2),''),
            NEW.dns_group,NEW.id,CASE WHEN NEW.phase='waiting' THEN coalesce(OLD.old_ip,OLD.ip) ELSE NEW.ip END,
            NEW.carrier,
            CASE WHEN NEW.phase='waiting' THEN CASE WHEN OLD.rid IS NULL THEN '取消加入' ELSE '退出解析' END
                 WHEN OLD.old_ip IS NOT NULL THEN '更新解析' ELSE '加入解析' END,
            CASE WHEN NEW.phase='waiting' THEN coalesce(nullif(OLD.dns_reason,''),'清退完成')
                 WHEN OLD.old_ip IS NOT NULL THEN '公网 IP 变更：'||OLD.old_ip
                 ELSE coalesce(nullif(OLD.dns_reason,''),'候补补位') END);
    END;
    """)
    # Migrate outstanding legacy 15-minute deadlines once, preserving their start.
    db.execute('BEGIN IMMEDIATE')
    with db:
        if db.execute("INSERT OR IGNORE INTO settings VALUES(6,'true')").rowcount:
            db.execute("""UPDATE nodes SET ny_until=ny_until+
                (coalesce((SELECT data FROM settings WHERE id=5),30)-15)*60 WHERE ny_until>?""",(int(time.time()),))

def move(db,row,ip):
    if db.execute("SELECT 1 FROM nodes WHERE id!=? AND phase!='retired' AND (ip=? OR old_ip=?)",
                  (row['id'],ip,ip)).fetchone():return False
    if row['old_ip'] and ip!=row['old_ip']:return False
    old=None if row['phase']=='waiting' else row['ip']
    db.execute("""UPDATE nodes SET ip=?,old_ip=?,synced_until=NULL,net='unknown',
                dns_reason=CASE WHEN net='bad' AND phase!='waiting' THEN 'IP 异常后换址' ELSE dns_reason END,
                phase=CASE WHEN net='bad' AND phase!='waiting' THEN 'removing' ELSE phase END
                WHERE id=?""",(ip,old,row['id']))
    return True

def groups(cfg):
    if not cfg:return []
    return [cfg]+[dict(cfg,lines=None) | item for item in cfg.get('groups',[])]

def adopt(db,cfg):
    if cfg and cfg.get('sub'):
        db.execute("UPDATE nodes SET dns_group=? WHERE dns_group='' AND (phase IN ('live','adding','removing') OR ny_until>0)",(cfg['sub'],))

def pool(db,sub=None):
    sql="SELECT * FROM nodes WHERE phase IN ('adding','live','removing')"
    if sub is not None:sql+=' AND dns_group=?'
    return db.execute(sql+' ORDER BY '+QUEUE_ORDER,() if sub is None else (sub,)).fetchall()

def fail(db,row,now,msg):
    db.execute("UPDATE nodes SET failures=failures+1,note=?,checked=? WHERE id=?",(msg[:120],now,row['id']))

def candidates(db,now,cycle,ny,limit,sub='',prefer_cloud=False):
    order=("CASE WHEN cloud_kind='payg' THEN 0 ELSE 1 END, " if prefer_cloud else '')+QUEUE_ORDER
    return db.execute(f"""SELECT * FROM nodes WHERE phase='waiting' AND cloud_drain=0 AND cloud_gone IS NULL AND (ny_until<=? OR dns_group=?) AND net='ok' AND failures<3 AND seen>?
        AND cycle=? AND reached_at IS NULL AND used<exit_gb*1000000000 AND (?=0 OR ny IN ('ready','running')) AND ({DEADLINE_SQL})>?
        ORDER BY {order} LIMIT ?""",(now,sub,now-180,cycle,ny,now,limit)).fetchall()

CARRIERS=('电信','联通','移动')

LINE_IDS={'默认':'0','电信':'10=0','联通':'10=1','移动':'10=3'}
LINE_NAMES={v:k for k,v in LINE_IDS.items()}

def snapshot(c):
    if not c.get('lines'):
        # records() already restricts results to LineId 0. Line is localized.
        return {k:dict(v,Line='默认') for k,v in dnspod.records(c).items()}
    rows=dnspod.api(c,'DescribeRecordList',SubDomain=c['sub'],RecordType='A',Limit=3000)['RecordList']
    if len(rows)>=3000:raise RuntimeError('记录过多，暂停同步')
    return {int(r['RecordId']):dict(r,Line=LINE_NAMES[str(r['LineId'])]) for r in rows if r['Name'].lower()==c['sub']
            and r['Type']=='A' and str(r['LineId']) in LINE_NAMES}

def primary(c,records):
    if not c.get('lines'):return records
    return {k:v for k,v in records.items() if v['Line']!='默认'}

def drop_alias(db,c,row,records):
    rid=row['alias_id']
    rec=records.get(rid)
    if rec:
        if rec['Line']!='默认' or rec['Value'] not in (row['ip'],row['old_ip']):
            raise RuntimeError('默认记录归属变化，请人工核对')
        dnspod.api(c,'DeleteRecord',RecordId=rid)
        if rid in snapshot(c):raise RuntimeError('默认记录删除待确认')
    db.execute('UPDATE nodes SET alias_id=NULL WHERE id=?',(row['id'],))

def sync_defaults(db,c,now):
    records=snapshot(c)
    active=pool(db,c.get('sub',''))
    owners={r['alias_id'] for r in active if r['alias_id']}
    if any(k not in owners and v['Line']=='默认' for k,v in records.items()):
        raise RuntimeError('默认线路存在非本系统记录，请核对')
    errors=[]
    for line in CARRIERS:
        group=[r for r in active if r['carrier']==line]
        owner=next((r for r in group if r['alias_id']),None)
        if owner and owner['alias_id'] not in records:
            # Confirm absence before replacing a missing secondary record.
            if owner['alias_id'] in snapshot(c):continue
            db.execute('UPDATE nodes SET alias_id=NULL WHERE id=?',(owner['id'],))
            owner=None
        if owner:
            rec=records.get(owner['alias_id'])
            if not rec or rec['Line']!='默认' or rec['Value'] not in (owner['ip'],owner['old_ip']) or rec['Status'].upper()!='ENABLE':
                errors.append(line+'默认记录待确认')
            continue
        choices=[r for r in group if r['phase']=='live' and not r['failures'] and not r['old_ip']
                 and r['net']=='ok' and r['checked']==now and not r['cloud_drain'] and r['reached_at'] is None
                 and records.get(r['rid'],{}).get('Value')==r['ip']]
        if not choices:continue
        row=min(choices,key=lambda r:(r['used'],r['id']))
        try:
            res=dnspod.api(c,'CreateRecord',SubDomain=c['sub'],RecordType='A',
                           RecordLine='默认',RecordLineId=LINE_IDS['默认'],Value=row['ip'],TTL=c['ttl'])
            db.execute('UPDATE nodes SET alias_id=? WHERE id=?',(int(res['RecordId']),row['id']))
        except Exception:
            errors.append(line+'默认记录创建失败')
    if errors:raise RuntimeError('；'.join(errors))

def refresh(db,c,now=None):
    now=int(time.time()) if now is None else now
    adopt(db,c)
    errors=[]
    for group in sorted(groups(c),key=lambda g:g.get('priority',1)):
        if group.get('paused'):
            group=dict(group,limit=0,lines=dict.fromkeys(CARRIERS,0) if group.get('lines') else None)
        try:
            refresh_group(db,group,now)
        except Exception as exc:
            if not c.get('groups'):raise
            errors.append(group['sub']+'：'+(str(exc) if isinstance(exc,RuntimeError) else '同步异常'))
    if errors:raise RuntimeError('；'.join(errors))

def refresh_group(db,c,now):
    cycle=month(now)
    active=pool(db,c.get('sub',''))
    if not active and not c['limit']:return
    try:
        all_records=snapshot(c)
        records=primary(c,all_records)
    except Exception:
        for row in active:
            fail(db,row,now,'DNS 查询失败')
        raise
    # Never delete an IP match without the exact ID returned on creation.
    # A pending operation reserves its slot even while DNSPod indexing lags.
    ny=c.get('ny_enabled',False)
    local=dt.datetime.fromtimestamp(now,TZ)
    settling=local.day==1 and local.hour==0 and local.minute<5
    previous=month(now-300)
    recovering=c.get('recovering',False)
    eligible=[r for r in active if r['net']!='bad' and r['phase']!='removing' and not (r['old_ip'] and r['failures']>=3) and (now-r['seen']<180 or (recovering and r['phase']=='live'))
              and deadline(r)>now and not r['cloud_drain'] and not r['cloud_gone'] and r['reached_at'] is None and r['used']<r['exit_gb']*GB
              and (r['cycle']==cycle or (settling and r['cycle']==previous and r['phase']=='live'))
              and (not ny or r['ny'] in ('ready','running'))]
    targets=c.get('lines') or {'默认':c['limit']}
    remaining=targets.copy()
    keep=set()
    shrink=set()
    rotation=None
    for r in eligible:
        line=r['carrier']
        if remaining.get(line,0):
            keep.add(r['id'])
            remaining[line]-=1
        else:shrink.add(r['id'])
    # Exchange only one confirmed record per pass. Same-day usage never causes churn.
    if (not recovering and not settling and len(keep)==len(active)==len(records)==c['limit'] and keep
            and all(r['phase']=='live' and not r['old_ip'] and not r['failures']
                    and records.get(r['rid'],{}).get('Value')==r['ip']
                    and records[r['rid']]['Status'].upper()=='ENABLE'
                    and (not ny or r['ny']=='running') for r in active)):
        ips={r['ip'] for r in active}
        first=next((r for r in candidates(db,now,cycle,ny,len(ips)+1,c.get("sub","")) if r['ip'] not in ips),None)
        last=next((r for r in reversed(eligible) if r['cloud_kind']!='payg'),None)
        if (first and last and first['joined'] and last['joined'] and last['net']=='ok'
                and (deadline(first)+28800)//86400<(deadline(last)+28800)//86400):
            keep.remove(last['id'])
            rotation=last['id']
            shrink.add(rotation)
    for row in active:
        i=row['id']
        line=row['carrier']
        rid=row['rid']
        ip=row['ip']
        matches=[k for k,v in records.items() if v['Value']==ip]
        leave=i not in keep
        if leave:
            scheduled=i in shrink or (row['phase']=='live' and deadline(row)<=now)
            pending=-1 if scheduled and not row['ny_until'] else row['ny_until']
            if row['phase']=='removing' and row['dns_reason']:reason=row['dns_reason']
            elif row['cloud_gone']:reason='阿里云已释放'
            elif row['cloud_drain']:reason='定时释放'
            elif row['reached_at'] is not None or row['used']>=row['exit_gb']*GB:reason=f"流量达标 · {row['used']/GB:.2f} GB"
            elif row['net']=='bad':reason='IP 异常'
            elif deadline(row)<=now:reason='实例到期'
            elif c.get('paused'):reason='暂停解析组'
            elif i==rotation:reason='优先使用临期节点'
            elif i in shrink:reason='缩减解析名额'
            elif now-row['seen']>=180:reason='节点失联'
            elif row['cycle']!=cycle:reason='跨月未同步'
            elif row['old_ip'] and row['failures']>=3:reason='换址同步失败'
            else:reason='NY 后端未就绪'
            db.execute("UPDATE nodes SET phase='removing',ny_until=?,dns_reason=? WHERE id=?",(pending,reason,i))
        try:
            if rid in records and records[rid].get('Line','默认')!=line:
                raise RuntimeError('线路归属变化，请人工核对')
            if row['alias_id'] and (leave or row['old_ip'] or rid not in records):
                drop_alias(db,c,row,all_records)
            if row['old_ip']:
                record=records.get(rid)
                if record and record['Value'] not in (ip,row['old_ip']):
                    raise RuntimeError('记录归属变化，请人工核对')
                if leave:
                    if record:matches=[rid]
                    elif any(v['Value']==row['old_ip'] for v in records.values()):
                        raise RuntimeError('原地址记录归属待确认')
                else:
                    if not record or record['Status'].upper()!='ENABLE' or any(k!=rid for k in matches):
                        raise RuntimeError('换址记录缺失、禁用或冲突')
                    if record['Value']!=ip:
                        dnspod.api(c,'ModifyRecord',RecordId=rid,SubDomain=c['sub'],RecordType='A',
                                   RecordLine=line,RecordLineId=LINE_IDS[line],Value=ip,TTL=c['ttl'])
                        record=primary(c,snapshot(c)).get(rid)
                        if not record or record['Value']!=ip or record['Status'].upper()!='ENABLE':
                            raise RuntimeError('换址回查未确认')
                    db.execute("UPDATE nodes SET phase='live',ny_until=0,old_ip=NULL,failures=0,checked=?,note='' WHERE id=?",(now,i))
                    continue
            if rid in records and rid not in matches:
                raise RuntimeError('记录归属变化，请人工核对')
            if leave:
                if rid in matches:
                    dnspod.api(c,'DeleteRecord',RecordId=rid)
                    records=primary(c,snapshot(c))
                    if rid in records:
                        raise RuntimeError('删除待确认')
                elif matches:
                    raise RuntimeError('存在非本系统记录')
                elif row['attempted'] and now-row['attempted']<45 and rid is None:
                    continue
                db.execute("""UPDATE nodes SET phase='waiting',rid=NULL,old_ip=NULL,
                    ny_until=CASE WHEN net='bad' OR reached_at IS NOT NULL OR used>=exit_gb*1000000000 THEN 0 WHEN ny_until=-1 THEN ?+60*coalesce((SELECT data FROM settings WHERE id=5),30) ELSE ny_until END,
                    failures=CASE WHEN old_ip IS NOT NULL AND failures>=3 THEN 3 ELSE 0 END,
                    note=CASE WHEN old_ip IS NOT NULL AND failures>=3 THEN '换址失败，本月暂停' ELSE '' END,checked=?,attempted=0 WHERE id=?""",(int(time.time()),now,i))
                continue
            if rid in matches and records[rid]['Status'].upper()=='ENABLE':
                db.execute("UPDATE nodes SET phase='live',ny_until=0,failures=0,checked=?,note='' WHERE id=?",(now,i))
                continue
            if matches:
                raise RuntimeError('存在冲突或禁用记录')
            if row['attempted'] and now-row['attempted']<45:
                continue
            if rid is not None and row['phase']=='adding':
                raise RuntimeError('新增后未查到对应记录')
            create(db,c,row,now)
        except Exception as exc:
            fail(db,row,now,str(exc))
    # Reuse the confirmed DNS snapshot to fill freed slots in this pass.
    active=pool(db,c.get('sub',''))
    slots=targets.copy()
    for rec in records.values():
        slots[rec.get('Line','默认')]-=1
    for r in active:
        if r['rid'] not in records:slots[r['carrier']]-=1
    vacancies=[line for i in range(max(slots.values())) for line in slots if slots[line]>i]
    ips={v['Value'] for v in records.values()} | {ip for r in pool(db) for ip in (r['ip'],r['old_ip']) if ip}
    queue=candidates(db,now,cycle,ny,len(vacancies)+len(ips),c.get('sub',''),prefer_cloud=True) if vacancies else []
    for row in queue:
        if not vacancies:break
        if row['ip'] in ips:continue
        ips.add(row['ip'])
        line=vacancies.pop(0)
        reason='按量节点优先补位' if row['cloud_kind']=='payg' else '候补补位 · 线路有空位'
        db.execute("UPDATE nodes SET phase='adding',dns_reason=?,carrier=?,dns_group=? WHERE id=? AND phase='waiting'",(reason,line,c.get('sub',''),row['id']))
        try:
            create(db,c,row,now)
        except Exception as exc:
            fail(db,row,now,str(exc))

    if c.get('lines'):sync_defaults(db,c,now)

def create(db,c,row,now):
    i=row['id']
    fresh=db.execute('SELECT * FROM nodes WHERE id=?',(i,)).fetchone()
    if (fresh['cloud_drain'] or fresh['cloud_gone'] or deadline(fresh)<=now or fresh['cycle']!=month(now) or fresh['net']!='ok' or fresh['reached_at'] is not None or fresh['used']>=fresh['exit_gb']*GB or now-fresh['seen']>=180 or
            (c.get('ny_enabled') and fresh['ny'] not in ('ready','running'))):
        db.execute("UPDATE nodes SET phase='waiting' WHERE id=?",(i,))
        return
    db.execute("UPDATE nodes SET phase='adding',dns_reason=CASE WHEN phase='live' THEN '解析缺失重建' ELSE dns_reason END,attempted=?,rid=NULL,checked=? WHERE id=?",(now,now,i))
    result=dnspod.api(c,'CreateRecord',SubDomain=c['sub'],RecordType='A',
                      RecordLine=fresh['carrier'],RecordLineId=LINE_IDS[fresh['carrier']],Value=row['ip'],TTL=c['ttl'])
    db.execute('UPDATE nodes SET rid=? WHERE id=?',(int(result['RecordId']),i))
    # Verify with the next shared list, not a separate query for each queued node.
