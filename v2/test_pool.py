import asyncio, re, time, tempfile
from unittest.mock import patch,AsyncMock
from pathlib import Path
from aiohttp.test_utils import TestServer, TestClient
import dispatch as d
import hub, dnspod

def node_guard(root):
    code=Path(__file__).with_name('node.sh').read_text().split("<<'PY'\n")[1].split('\nPY\n')[0]
    ns={'__name__':'guard_test'}
    exec(compile(code,'node.sh','exec'),ns)
    import hashlib
    package=Path(__file__).with_name('node.sh').read_bytes()
    build=('NODE_BUILD='+str(ns['NODE_BUILD'])).encode()
    newer=package.replace(build,b'NODE_BUILD=999999')
    sha=lambda data:hashlib.sha256(data).hexdigest()
    assert b'NODE_BUILD=999999' in ns['release_body'](newer,sha(newer))
    for data,digest in [(package,sha(package)),(newer,sha(package))]:
        try:ns['release_body'](data,digest)
        except ValueError:pass
        else:raise AssertionError('accepted invalid or stale node build')
    ts=int(d.dt.datetime(2027,1,1,tzinfo=d.TZ).timestamp())
    for policy in (d.DEFAULT_POLICY,[185,192,'22:00','06:00']):
        for minute in range(1440):
            t=ts+minute*60
            assert ns['threshold'](policy,t)==d.threshold(policy,t)
    db=d.connect(root/'guard.db')
    d.init(db)
    db.execute("INSERT INTO nodes(ip,token,used,cycle,seen,net,guard195,exit_gb) VALUES('1','1',?,'2027-01',?,'ok',1,193)",(192*d.GB,ts))
    assert len(d.candidates(db,ts,'2027-01',False,1))==1
    db.execute("UPDATE nodes SET reached_at=?,exit_gb=194",(ts,))
    assert not d.candidates(db,ts,'2027-01',False,1)
    db.close()
    assert not ns['valid_policy']([195,193,'02:00','09:00'])
    def state():
        return dict(used=189*d.GB,boot='a',tx=0,month='2027-01',start=None)
    s=state()
    ns['update'](s,ts+7199,'a',d.GB)
    ns['update'](s,ts+7200,'a',d.GB)
    assert s['start']==ts+7199
    s=state()
    ns['update'](s,ts+7200,'a',3*d.GB)
    assert s['start'] is None
    ns['update'](s,ts+32400,'a',3*d.GB)
    assert s['start']==ts+32400
    s['shutdown_minutes']=1440
    ns['update'](s,ts+32401,'a',6*d.GB)
    assert ns['due'](s,ts+32401)
    ns['update'](s,ts+31*86400,'a',6*d.GB)
    assert s['used']==0 and s['start'] is None
    ns.update(STATE=root/'sim.json',TRIP=root/'trip.json',sample=lambda c:('a',6*d.GB))
    ns['save'](ns['STATE'],state())
    with patch.object(ns['sp'],'run') as command,patch.object(time,'time',return_value=ts),patch.object(time,'sleep',side_effect=InterruptedError):
        for fn,args in [('guard',({},)),('run',({},state()))]:
            command.reset_mock()
            try:ns[fn](*args)
            except InterruptedError:pass
            assert command.call_args_list[-1].args[0][-1]=='poweroff'
            assert ns['load'](ns['TRIP'])=='2027-01'
        events=[]
        def fail_notice(*args):
            events.append('notify')
            raise RuntimeError('no network')
        def power(args,**kwargs):
            events.append(args[-1])
            if args[-1]=='poweroff':raise OSError('systemctl unavailable')
        command.side_effect=power
        with patch.dict(ns,notify_limit=fail_notice):
            try:ns['hard_stop']('2027-01',{'token':'test'})
            except InterruptedError:pass
        assert events[:2]==['poweroff','notify'] and events.count('poweroff')>=2
        events.clear()
        with patch.dict(ns,notify_limit=fail_notice):
            try:ns['shutdown'](dict(state(),dns=''), 'timer', {'token':'test'})
            except InterruptedError:pass
        assert events[:3]==['poweroff','notify','poweroff']
    from unittest.mock import Mock
    health=dict(offline_minutes=30,minutes=30,offline_since=None)
    wake=Mock()
    failed=ns['threading'].Event()
    replies=[ConnectionError()]*4+[dict(status='已解析',failed=False,offline_minutes=60)]
    ns.update(report=Mock(side_effect=replies),active=lambda:True)
    times=[]
    def retry(delay):
        times.append(health['offline_since'])
        if len(times)==5:raise InterruptedError
        assert 12<=delay<=18
    wake.wait.side_effect=retry
    with patch('builtins.print'):
        try:ns['heartbeat']({},state(),wake,failed,health)
        except InterruptedError:pass
    assert not failed.is_set() and times[0] is not None and times[:4]==[times[0]]*4
    assert times[4] is None and health['offline_minutes']==60
    assert not ns['offline_due'](health,99999999)
    health.update(offline_since=10,offline_minutes=30)
    assert not ns['offline_due'](health,1809) and ns['offline_due'](health,1810)
    print('PASS: four missed beats, jitter, reconnect, timeout and cancellation')
    print('PASS: hourly thresholds, latch, independent 195 GB trip, same-month reboot and reset')

def daily(root):
    db=d.connect(root/'daily.db')
    d.init(db)
    ts=int(d.dt.datetime(2026,12,30,tzinfo=d.TZ).timestamp())
    db.execute("INSERT INTO nodes(ip,token,used,cycle) VALUES ('a','a',?,'2026-12')",(90*d.GB,))
    def beat(offset,gb):
        db.execute("UPDATE nodes SET seen=?,used=?,cycle=?",(ts+offset,gb*d.GB,d.month(ts+offset)))
    beat(0,90)
    assert hub.traffic(db,ts,[])['need'] is None
    beat(3600,91)
    assert hub.traffic(db,ts+3600,[])['rate'] is None
    for offset in range(0,86400,60):
        if offset<3600:continue
        beat(offset,90+offset//3600+(3 if offset>=21*3600 else 0))
    beat(86400,116)
    now=ts+129600
    assert hub.traffic(db,now,[])['need'] is None  # first hour incomplete
    db.execute("UPDATE hourly_usage SET first_seen=?,last_seen=?,max_gap=60 WHERE slot=?",(ts,ts+3540,ts//3600))
    t=hub.traffic(db,now,[(ts,177*d.GB,True,True),(ts,183*d.GB,False,False)])
    assert (t['renew'],t['pending'])==(2,1)
    assert hub.expiry_loss([(50,10),(50,30),(100,50)],0,100,lambda x:x/2)==15
    assert hub.traffic(db,now,[(ts-30*86400,0,True,True)])['usable']==0
    assert (t['today'],t['need'],t['gap'])==(0,15,12)
    assert t['plan']['count']==1 and t['plan']['batches']==[('12-31 13:00',1)]
    end=ts+172800
    later=end+31*86400
    demand=lambda x:(x-now)/3600*30
    assert hub.purchase_plan(now,end,later,demand,360,[],0)==dict(count=0)
    plan=hub.purchase_plan(now,end,later,demand,0,[],0)
    assert plan['urgent'] and plan['batches']==[('现在',1),('12-31 16:00',1)]
    assert plan['percent']==100 and plan['unused']==0
    slow=lambda x:min(360,demand(x))+max(0,(x-end)/86400)
    plan=hub.purchase_plan(now,end,later,slow,179,[],0)
    assert plan['count']==2 and plan['used']==181 and plan['next_used']<31
    assert hub.day_kind(d.dt.date(2027,1,1))=='周五'
    assert hub.day_kind(d.dt.date(2027,1,31))=='周日'
    for days,amount in [(3,5),(11,2),(7,7),(8,9)]:
        slot=(ts+days*86400)//3600+21
        db.execute('INSERT INTO hourly_usage VALUES(?,?,?,?,60)',(slot,amount*d.GB,slot*3600,slot*3600+3540))
    _,profile,_,_=hub.hourly_profile(db,ts+12*86400)
    assert profile['周六'][21]==5 and profile['周日'][21]==2
    assert profile['周三'][21]==5.5 and profile['周四'][21]==9
    beat(172800,2)
    assert hub.traffic(db,ts+172800,[])['today']==2
    db.close()

def handoff(root):
    db=d.connect(root/'handoff.db')
    d.init(db)
    midnight=int(d.dt.datetime(2027,1,1,tzinfo=d.TZ).timestamp())
    db.execute("INSERT INTO settings VALUES(5,'45')")
    cfg=dict(limit=1,ny_enabled=True,sub='test',ttl=60)
    for i,day in enumerate((28,5,5),1):
        joined=int(d.dt.datetime(2026,12,day,tzinfo=d.TZ).timestamp())
        db.execute("INSERT INTO nodes(ip,token,joined,used,cycle,seen,net,ny) VALUES (?,?,?,0,'2026-12',?,'ok','ready')",
                   (str(i),str(i),joined,midnight-10))
    db.execute("UPDATE nodes SET phase='live',rid=8,ny='running' WHERE id=1")
    records={8:dict(Value='1',Status='ENABLE')}
    def api(c,action,**args):
        if action=='DeleteRecord':
            del records[args['RecordId']]
        else:
            assert action=='CreateRecord' and not records
            records[9]=dict(Value=args['Value'],Status='ENABLE')
            return dict(RecordId=9)
    with patch.object(dnspod,'records',side_effect=lambda c:dict(records)),patch.object(dnspod,'api',side_effect=api):
        d.refresh(db,cfg,midnight+10)
        assert 8 in records
        db.execute("UPDATE nodes SET cycle='2027-01',seen=?",(midnight+280,))
        d.refresh(db,cfg,midnight+299)
        assert 8 in records
        with patch.object(time,'time',return_value=midnight+300):
            d.refresh(db,cfg,midnight+300)
        assert records[9]['Value']=='2'
        assert db.execute('SELECT ny_until FROM nodes WHERE id=1').fetchone()[0]==midnight+300+45*60
        d.refresh(db,cfg,midnight+310)
        db.execute("UPDATE nodes SET ny='running' WHERE id=2")
        db.execute("UPDATE nodes SET used=100 WHERE id=3")
        d.refresh(db,cfg,midnight+320)
        assert records[9]['Value']=='2'
    db.close()

def priority(root):
    db=d.connect(root/'priority.db')
    d.init(db)
    midnight=int(d.dt.datetime(2026,2,1,tzinfo=d.TZ).timestamp())
    assert hub.estimated_expiry(midnight-1)=='2026-02-28 23:59'
    assert hub.estimated_expiry(0)=='—'
    assert d.month(midnight-1)=='2026-01' and d.month(midnight)=='2026-02'
    now=midnight+600
    # Beijing midnight crosses a registration day while UTC is still Jan 31.
    rows=[(-3600,10),(-1,40),(0,179),(-120,40),(-120,40),(-8000,180)]
    for i,(offset,gb) in enumerate(rows,1):
        db.execute("INSERT INTO nodes(ip,token,joined,used,cycle,seen,net) VALUES (?,?,?,?,?,?,'ok')",
                   (f'10.0.0.{i}',str(i),midnight+offset,gb*d.GB,d.month(now),now))
    db.execute("UPDATE nodes SET cycle='2026-01',used=170000000000 WHERE id=6")
    cfg=dict(limit=4,sub='test',ttl=60)
    with patch.object(dnspod,'records',return_value={}),patch.object(dnspod,'api',return_value={'RecordId':1}) as create:
        d.refresh(db,cfg,now)
        assert [call.kwargs['Value'] for call in create.call_args_list]==[f'10.0.0.{i}' for i in (4,5,2,1)]
    db.close()
    print('PASS: Beijing date, usage, registration time, ID and month boundary')

def multi_dns(root):
    db=d.connect(root/'multi.db')
    d.init(db)
    now=int(time.time())
    db.executemany("INSERT INTO nodes(ip,token,used,cycle,seen,net) VALUES (?,?,?,?,?,'ok')",
        [(f'10.0.1.{i}',str(i),0,d.month(now),now) for i in range(1,5)])
    cfg=dict(sub='a',ttl=60,limit=2)
    records={'a':{},'b':{}}
    rid=0
    def api(c,action,**args):
        nonlocal rid
        target=records[c['sub']]
        if action=='CreateRecord':
            rid+=1
            target[rid]=dict(Value=args['Value'],Status='ENABLE')
            return dict(RecordId=rid)
        assert action=='DeleteRecord'
        del target[args['RecordId']]
    def sync():
        d.refresh(db,cfg,now)
    with patch.object(dnspod,'records',side_effect=lambda c:dict(records[c['sub']])),patch.object(dnspod,'api',side_effect=api):
        sync();sync()
        db.execute("UPDATE nodes SET dns_group=''")
        orig=dict(records['a'])
        cfg['groups']=[dict(sub='b',limit=2,ttl=60)]
        sync();sync()
        assert records['a']==orig and len(records['b'])==2
        assert len({r['Value'] for group in records.values() for r in group.values()})==4
        db.execute("UPDATE nodes SET used=100 WHERE dns_group='b'")
        assert db.execute("SELECT sum(amount) FROM group_usage WHERE sub='b'").fetchone()[0]==200
        cfg['groups'][0]['paused']=True
        cfg['limit']=4
        sync();sync()
        assert records['a']==orig and not records['b']
        events=db.execute("SELECT event,reason FROM dns_events WHERE sub='b' ORDER BY seq").fetchall()
        assert [r[0] for r in events]==['加入解析']*2+['退出解析']*2
        assert events[-1][1]=='暂停解析组'
        db.execute('UPDATE nodes SET ny_until=0')
        sync();sync()
        assert len(records['a'])==4 and not records['b']
        cfg['groups'][0]['paused']=False
        cfg['paused']=True
        with patch.object(dnspod,'records',side_effect=lambda c:dict(records['a']) if c['sub']=='a' else 1/0):
            try:sync()
            except RuntimeError:pass
            else:raise AssertionError()
        assert not records['a']
        db.execute('UPDATE nodes SET ny_until=0')
        cfg.update(paused=False,priority=2)
        cfg['groups'][0]['priority']=1
        sync();sync()
        assert len(records['b'])==2 and len(records['a'])==2
        cfg['priority']=1
        cfg['groups'][0]['priority']=2
        sync()
        assert len(records['b'])==2 and len(records['a'])==2
    db.close()
    print('PASS: multi-domain ownership, usage, pause, grace, isolated failure')

def fleet(root):
    db=d.connect(root/'test.db')
    d.init(db)
    now=int(time.time())
    db.executemany("INSERT INTO nodes(ip,token,used,cycle,seen,net) VALUES (?,?,?,?,?,'ok')",
                   ((f'10.1.{i//256}.{i%256}',str(i),0,d.month(now),now) for i in range(5000)))
    cfg=dict(limit=10,sub='test',ttl=60)
    records={}
    ident=0
    def api(c,action,**args):
        nonlocal ident
        if action=='CreateRecord':
            ident+=1
            records[ident]=dict(Value=args['Value'],Status='ENABLE')
            assert len(records)<=10
            return dict(RecordId=ident)
        assert action=='DeleteRecord'
        del records[args['RecordId']]
    def sync():
        d.refresh(db,cfg,now)
    with patch.object(dnspod,'records',side_effect=lambda c:dict(records)),patch.object(dnspod,'api',side_effect=api):
        sync();sync()
        assert len(records)==10 and all(r['phase']=='live' for r in d.pool(db))
        db.execute("UPDATE nodes SET ny='running',used=? WHERE id=10",(20*d.GB,))
        db.execute("UPDATE nodes SET ny='running' WHERE id=9")
        db.execute('UPDATE nodes SET seen=? WHERE id=1',(now-600,))
        cfg['recovering']=True
        sync()
        assert len(records)==10 and d.pool(db)[0]['phase']=='live'
        cfg['recovering']=False
        db.execute('UPDATE nodes SET seen=? WHERE id=1',(now,))
        cfg['limit']=9
        with patch.object(dnspod,'api',side_effect=RuntimeError('timeout')):
            sync()
        def grace():
            return db.execute('SELECT ny_until FROM nodes WHERE id=9').fetchone()[0]
        assert grace()==-1
        with patch.object(time,'time',return_value=now+5):sync()
        assert grace()==now+1805 and len(records)==9
        cfg['limit']=10
        sync()
        assert grace()==now+1805
        sync()
        assert grace()==0 and len(records)==10
        db.execute("UPDATE nodes SET used=0,ny='legacy' WHERE id IN (9,10)")
        db.execute('UPDATE nodes SET used=? WHERE id=1',(180*d.GB,))
        db.execute('UPDATE nodes SET seen=? WHERE id=2',(now-180,))
        sync();sync();sync()
        assert [r['id'] for r in d.pool(db)]==list(range(3,13))
        with patch.object(dnspod,'api',side_effect=RuntimeError('timeout')):
            db.execute('UPDATE nodes SET used=? WHERE id=3',(180*d.GB,))
            sync();sync();sync()
            assert d.pool(db)[0]['failures']==3 and len(records)==10
        sync();sync();sync()
        assert 13 in [r['id'] for r in d.pool(db)]
        cfg['limit']=0
        sync()
        assert not records and not d.pool(db)
        records[800]=dict(Value='10.1.0.20',Status='ENABLE')
        cfg['limit']=10
        sync();sync()
        assert len(records)==10 and 800 in records
        cfg['limit']=0
        sync()
        assert list(records)==[800]
        records.clear()
        db.execute("UPDATE nodes SET net='unknown'")
        db.execute("UPDATE nodes SET net='ok' WHERE id IN (14,15)")
        cfg['limit']=1
        sync();sync()
        first=d.pool(db)[0]['id']
        db.execute("UPDATE nodes SET net='bad' WHERE id=?",(first,))
        sync();sync();sync()
        assert len(records)==1 and d.pool(db)[0]['id']!=first
        cfg['limit']=0
        sync()
        db.execute("UPDATE nodes SET net='ok'")
        cfg.update(ny_enabled=True,limit=2)
        db.execute("UPDATE nodes SET ny='ready' WHERE id=14")
        sync();sync()
        assert [r['id'] for r in d.pool(db)]==[14]
        db.execute("UPDATE nodes SET ny='error' WHERE id=14")
        sync()
        assert not records
    db.close()
    print('PASS: 5000 simulated nodes, queue, replacement, failures and ownership')

def migration(root):
    db=d.connect(root/'move.db')
    d.init(db)
    now=int(time.time())
    cfg=dict(limit=1,sub='test',ttl=60)
    for i in (1,2):
        db.execute("INSERT INTO nodes(ip,token,joined,used,cycle,seen,net) VALUES (?,?,?,?,?,?,'ok')",
                   (f'10.0.0.{i}',str(i),now-i,85*d.GB,d.month(now),now))
    def row(i):
        return db.execute('SELECT * FROM nodes WHERE id=?',(i,)).fetchone()
    assert d.move(db,row(2),'10.0.0.4') and not row(2)['old_ip']
    db.execute("UPDATE nodes SET phase='live',rid=17 WHERE id=1")
    assert not d.move(db,row(1),row(2)['ip'])
    assert d.move(db,row(1),'10.0.0.3')
    assert not d.move(db,row(2),'10.0.0.1')
    records={17:dict(Value='10.0.0.1',Status='ENABLE')}
    actions=[]
    def api(c,action,**kw):
        actions.append(action)
        assert kw['RecordId']==17
        if action=='DeleteRecord':records.clear()
        else:records[17]['Value']=kw['Value']
    with patch.object(dnspod,'records',side_effect=lambda c:dict(records)),patch.object(dnspod,'api',side_effect=api):
        d.refresh(db,cfg,now)
        assert actions==['ModifyRecord'] and records[17]['Value']==row(1)['ip']
        assert row(1)['rid']==17 and row(1)['phase']=='live' and not row(1)['old_ip']
        assert row(1)['used']==85*d.GB and row(1)['joined']==now-1
        assert d.move(db,row(1),'10.0.0.5')
        with patch.object(dnspod,'api',side_effect=RuntimeError('timeout')):
            for _ in range(3):d.refresh(db,cfg,now)
        assert row(1)['failures']==3
        d.refresh(db,cfg,now)
        assert not records and row(1)['phase']=='waiting' and row(1)['failures']==3
        db.execute('UPDATE nodes SET seen=0 WHERE id=2')
        d.refresh(db,cfg,now)
        assert not d.pool(db)
    db.close()
    print('PASS: move, collision, record identity, cleanup and shutdown latch')

def archive(root):
    db=d.connect(root/'expiry.db')
    d.init(db)
    now=int(d.dt.datetime(2026,2,28,12,tzinfo=d.TZ).timestamp())
    joined=int(d.dt.datetime(2026,1,31,12,tzinfo=d.TZ).timestamp())
    for i in range(1,8):
        db.execute('INSERT INTO nodes(ip,token,joined,seen,cycle,used) VALUES (?,?,?,?,?,?)',
                   (str(i),str(i),joined+(i==2),now-(86400 if i==3 else 90000),'2026-02',182*d.GB))
    db.execute("UPDATE nodes SET phase='removing',rid=7 WHERE id=4")
    db.execute('UPDATE nodes SET joined=0 WHERE id=7')
    def records(cfg):
        db.execute('UPDATE nodes SET seen=? WHERE id=6',(now,))
        return {8:dict(Value='5')}
    with patch.object(dnspod,'records',side_effect=records):
        hub.archive_expired(db,{},now)
        hub.archive_expired(db,{},now)
    assert [r['id'] for r in db.execute("SELECT * FROM nodes WHERE phase='retired'")]==[1]
    assert db.execute('SELECT sum(used) FROM nodes WHERE archived_at IS NOT NULL').fetchone()[0]==182*d.GB
    ip='192.0.2.88'
    node=db.execute("INSERT INTO nodes(ip,token,used,cycle,phase,cloud_drain) VALUES (?,?,?,?,'waiting',1)",(ip,'released',8*d.GB,d.month(now))).lastrowid
    hub.archive_released(db,node,'192.0.2.89')
    assert db.execute("SELECT phase FROM nodes WHERE id=?",(node,)).fetchone()[0]=='waiting'
    hub.archive_released(db,node,ip)
    hub.archive_released(db,node,ip)
    assert db.execute("SELECT sum(used) FROM nodes WHERE archived_at IS NOT NULL").fetchone()[0]==190*d.GB
    assert db.execute("SELECT count(*) FROM nodes WHERE id=? AND phase='retired' AND archived_at IS NOT NULL AND cloud_drain=0",(node,)).fetchone()[0]==1
    db.close()
    print('PASS: month-end, exact 24h, DNS ownership, heartbeat race, archive retention')


def cloud_node_test(root):
    db=d.connect(root/'cloud-nodes.db')
    d.init(db)
    db.executescript("""CREATE TABLE cloud_probe(node PRIMARY KEY,digest,uid,ecs);
        CREATE TABLE cloud_jobs(ticket PRIMARY KEY,uid,action,created,result);
        CREATE TABLE cloud_create_guard(ticket PRIMARY KEY,state,ecs);
        CREATE TABLE cloud_auto(uid,ecs,node,ticket,deleting,note);""")
    now=int(d.dt.datetime(2026,5,10,12,tzinfo=d.TZ).timestamp())
    cycle=d.month(now)
    for i in (1,2,3):
        db.execute("""INSERT INTO nodes(id,ip,token,joined,seen,used,cycle,net,ny) VALUES(?,?,?,?,?,0,?,'ok','ready')""",
                   (i,f'192.0.2.{i}','key'+str(i),now-(50 if i==2 else 5)*86400,now,cycle))
    db.executemany('INSERT INTO cloud_probe VALUES(?,?,?,?)',
                   [(2,'key2','123','i-payg'),(3,'wrong-token','123','i-mismatch')])
    def row(n=2):
        return db.execute('SELECT * FROM nodes WHERE id=?',(n,)).fetchone()
    # Match by instance ID and registration even if the public IP changed.
    res=[['i-payg','192.0.2.99','Running','small','',True],['i-mismatch','192.0.2.3','Running','small','',True]]
    hub.reconcile_cloud_nodes(db,'123',res,now)
    assert row()['cloud_kind']=='payg' and row(3)['cloud_kind'] is None and d.deadline(row())>now
    assert [r['id'] for r in d.candidates(db,now,cycle,True,3,prefer_cloud=True)]==[2,1,3]
    assert d.candidates(db,now,cycle,True,1)[0]['id']==1
    db.execute("UPDATE nodes SET ny='absent' WHERE id=2")
    assert d.candidates(db,now,cycle,True,1,prefer_cloud=True)[0]['id']==1
    db.execute("UPDATE nodes SET ny='ready' WHERE id=2")
    cfg=dict(zone='example.com',sub='test',limit=1,ttl=60,recovering=False)
    records={5:dict(Value=row(1)['ip'],Status='ENABLE')}
    db.execute("UPDATE nodes SET phase='live',rid=5,dns_group='test' WHERE id=1")
    def api(c,action,**kw):
        if action=='DeleteRecord':records.pop(kw['RecordId'])
        else:
            assert action=='CreateRecord'
            k=max(records,default=5)+1
            records[k]=dict(Value=kw['Value'],Status='ENABLE')
            return dict(RecordId=k)
    with patch.object(dnspod,'records',side_effect=lambda c:dict(records)),patch.object(dnspod,'api',side_effect=api) as calls:
        d.refresh(db,cfg,now)
        calls.assert_not_called()  # no eviction for a waiting PAYG node
        cfg['limit']=2
        d.refresh(db,cfg,now)
        assert set(r['Value'] for r in records.values())=={row(1)['ip'],row()['ip']}
        d.refresh(db,cfg,now+1)
        hub.reconcile_cloud_nodes(db,'123',[],now+1)
        assert not row()['cloud_missing']  # a live heartbeat protects against incomplete/stale inventory
        res[0][2]='Stopped'
        hub.reconcile_cloud_nodes(db,'123',res,now+180)
        assert not row()['cloud_missing'] and row()['phase']=='live'
        hub.reconcile_cloud_nodes(db,'123',[],now+181)
        assert row()['cloud_missing'] and not row()['cloud_gone']
        hub.reconcile_cloud_nodes(db,'456',[],now+260)
        assert not row()['cloud_gone']
        hub.reconcile_cloud_nodes(db,'123',[],now+260)
        assert row()['cloud_gone'] and row()['phase']=='live' and row()['rid']
        hub.archive_cloud_nodes(db,now+260)
        assert row()['phase']=='live'
        db.execute('UPDATE nodes SET seen=? WHERE id IN (1,3)',(now+260,))
        d.refresh(db,cfg,now+260)
        hub.archive_cloud_nodes(db,now+260)
        assert row()['phase']=='retired' and row()['note']=='阿里云已释放' and row()['rid'] is None
        assert row(3)['phase']!='retired'
    db.close()
    print('PASS: exact ECS link, PAYG no estimated expiry, priority only for vacancies, verified release archives after DNS cleanup')

async def proxy(root):
    root.mkdir()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    direct={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    proxied=dict(direct,Origin='https://panel.example.com')
    credentials=dict(username='admin',password='testing')
    async def login(headers):
        r=await client.post('/login',headers=headers,data=credentials,allow_redirects=False)
        assert r.status==303,r.status
        user=dict(headers,Cookie='cdt='+r.cookies['cdt'].value)
        page=await (await client.get('/?view=access',headers=user)).text()
        assert 'action="/access"' in page
        return user,re.search('name="csrf" value="([0-9a-f]+)"',page)[1]
    async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
        assert (await client.post('/login',headers=proxied,data=credentials)).status==403
        user,csrf=await login(direct)
        assert (await client.post('/access',headers=user,data=dict(domain='panel.example.com'))).status==403
        for value in ('*.example.com','https://panel.example.com','panel.example.com:8080'):
            r=await client.post('/access',headers=user,data=dict(domain=value,csrf=csrf),allow_redirects=False)
            assert '原设置未修改' in await r.text()
        assert (await client.post('/access',headers=user,data=dict(domain='Panel.Example.Com',csrf=csrf),allow_redirects=False)).status==303
        assert (await client.get('/data',headers=user)).status==401
    async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
        for origin in ('http://panel.example.com','https://panel.example.com.invalid','null'):
            assert (await client.post('/login',headers=dict(direct,Origin=origin),data=credentials)).status==403
        user,csrf=await login(proxied)
        assert (await client.post('/access',headers=user,data=dict(domain='',csrf=csrf),allow_redirects=False)).status==303
        assert (await client.post('/login',headers=proxied,data=credentials)).status==403
        await login(direct)
    print('PASS: BaoTa origin, session invalidation, persistence, removal and direct login')

def overview_test():
    db=d.connect(':memory:')
    d.init(db)
    now=int(d.dt.datetime(2027,1,1,tzinfo=d.TZ).timestamp())
    for ip,age in [('a',179),('b',180),('c',500)]:
        db.execute("INSERT INTO nodes(ip,token,used,cycle,seen) VALUES(?,?,0,'m',?)",(ip,ip,now-age))
    rows=[['i-a','a','运行中','','2027-01-08 00:00:00'],
          ['i-b','b','运行中','','2027-01-01 00:00:00'],
          ['i-c','c','已停止','','2027-01-08 00:00:01'],
          ['i-d','d','运行中'],['i-e','e','运行中'],['i-f','e','运行中'],['i-g','','停止中']]
    assert hub.synced_expiries(rows+[rows[1],['i-x','c','运行中','','错误']])=={'a':now+7*86400}
    assert hub.synced_expiries([rows[0][:3],rows[1][:4]+['无效']])=={}
    db.execute("UPDATE nodes SET joined=?,cycle=?,net='ok',seen=?",(now,d.month(now),now))
    hub.update_expiries(db,rows)
    assert [r['ip'] for r in d.candidates(db,now,d.month(now),False,10)]==['a','c']
    db.execute("UPDATE nodes SET seen=? WHERE ip='a'",(now-179,))
    db.execute("UPDATE nodes SET seen=? WHERE ip='b'",(now-180,))
    db.execute("UPDATE nodes SET seen=? WHERE ip='c'",(now-500,))
    details,counts=hub.instance_overview(db,rows,now)
    assert [r[2] for r in details]==['online','offline','offline','missing','conflict','conflict','noip']
    assert counts['offline']==counts['soon']==counts['expired']==counts['missing']==1
    assert counts['running']==5 and counts['stopped']==1 and counts['other']==1
    db.close()
    print('PASS: reseller matching, conflicts, offline, expiry and old records')

def historical_stops_test():
    db=d.connect(':memory:')
    d.init(db)
    hub.init_starts(db)
    now=int(d.dt.datetime(2026,12,30,tzinfo=d.TZ).timestamp())
    rows=[]
    meters={}
    for i,(local,platform) in enumerate([(182,185),(12,195),(10,11),(195,197),(195,196),(195,195)],1):
        ip=f'192.0.2.{i}'
        key=f'i-{i}'
        db.execute("INSERT INTO nodes(ip,token,used,cycle,seen) VALUES(?,?,?,'2026-12',?)",
                   (ip,key,local*d.GB,now-3600))
        rows.append([key,ip,'运行中' if i==4 else '已停止','','2026-12-29 00:00:00' if i==5 else '2027-01-20 00:00:00'])
        meters[key]=(platform,200,False)
    rows.append(['i-copy',rows[-1][1],'已停止','','2027-01-20 00:00:00'])
    hub.scan_stops(db,rows,meters,now)
    def states():return dict(db.execute('SELECT node,status FROM month_starts'))
    assert states()=={1:'等待重置',2:'疑似'}
    ids=[str(r[0]) for r in db.execute('SELECT rowid FROM month_starts ORDER BY node')]
    hub.review_starts(db,ids[1:],True,now)
    assert states()[2]=='等待重置'
    hub.review_starts(db,ids,False,now)
    hub.scan_stops(db,rows,meters,now)
    assert states()=={1:'已排除',2:'已排除'}
    db.close()
    print('PASS: historical stop, suspect, manual approval, exclusion, duplicates and expiry')

async def month_start_test():
    db=d.connect(':memory:')
    d.init(db)
    hub.init_starts(db)
    now=int(d.dt.datetime(2027,1,1,tzinfo=d.TZ).timestamp())
    rows=[]
    regions={}
    meters={}
    for i in range(1,16):
        key,ip=f'i-{i}',f'192.0.2.{i}'
        db.execute("INSERT INTO nodes(ip,token,used,cycle,seen) VALUES(?,?,?,'2026-12',?)",(ip,key,195*d.GB,now-3600))
        row=[key,ip,'已停止','','2027-01-20 00:00:00' if i!=12 else '2027-01-01 00:00:00']
        rows.append(row)
        regions[key]='cn-test'
        meters[key]=(0,200,True)
        if i!=13:
            hub.record_limit(db,db.execute('SELECT * FROM nodes WHERE id=?',(i,)).fetchone(),
                             dict(cycle='2026-12',rows=[row],meters={key:[195,200,False]}),now-3600)
    meters['i-14']=(0,200,False)
    meters['i-15']=(5,200,True)
    async def tick(at):
        with patch.object(time,'time',return_value=at):
            await hub.recover_month(db,None,rows,regions,meters,at,float('inf'))
    with patch.object(hub.reseller,'refresh_power',return_value=True),patch.object(hub.reseller,'start_instance',return_value='开机中') as start:
        await tick(now)
        assert not start.called
        await tick(now+300)
        assert start.await_count==10
        await tick(now+600)
        await tick(now+900)
        assert start.await_count==11
        assert {c.args[1] for c in start.await_args_list}=={f'i-{i}' for i in range(1,12)}
    db.close()
    print('PASS: December rollover, two resets, 10+1, manual stop, expiry, quota and replay')

async def change_test():
    from aiohttp import web
    db=d.connect(':memory:')
    d.init(db)
    hub.init_changes(db)
    now=int(d.dt.datetime(2027,1,1,tzinfo=d.TZ).timestamp())
    old='47.76.211.201'
    db.execute("""INSERT INTO nodes(id,ip,token,used,cycle,seen,net,ny)
        VALUES(168,?,'demo',123,?,?,'bad','ready')""",(old,d.month(now),now))
    rows=[['i-demo',old,'运行中','','2027-01-28 18:14:00']]
    assert not hub.change_candidates(db,rows*2,now)
    assert not hub.change_candidates(db,rows,now+180)
    calls=[]
    checks=[]
    denial=0
    async def change(req):
        if denial==1:return web.Response(status=403,text='<html>SECRET</html>',content_type='text/html')
        if denial==2:return web.json_response(dict(code='403',message='没有操作权限 token=SECRET'),headers={'X-Request-ID':'abc-1234'})
        if denial==3:return web.json_response(dict(code=403,msg='来源验证失败 cookie=SECRET'),status=403)
        assert req.headers['Origin']==hub.reseller.SITE
        assert req.headers['Referer']==hub.reseller.SITE+'/instances'
        assert req.headers['Sec-Fetch-Site']=='same-origin'
        calls.append(await req.json())
        return web.json_response(dict(code=200,ip_address='8.8.8.8'))
    async def verify(req):
        checks.append(req.method)
        item=dict(ecs_id='i-demo',region_id='cn-test',eip=old if len(checks)%2 or denial else '8.8.8.8',status='Running')
        return web.json_response(dict(code=200,data=dict(page=1,pages=1,total=1,items=[item])))
    app=web.Application()
    app.router.add_post('/api/ecs/change_ip',change)
    app.router.add_get('/api/instances',verify)
    async with TestServer(app) as server,hub.reseller.httpx.AsyncClient(http2=True,trust_env=False) as session:
        with patch.object(hub.reseller,'SITE',str(server.make_url('')).rstrip('/')):
            args=(db,session,rows,{'i-demo':'cn-test'})
            assert await hub.replace_ip(*args,('i-demo',167,old),now)
            assert not calls
            for bad in (None,'','cn-test ','cn-test\n','香港'):
                result=await hub.replace_ip(db,session,rows,{'i-demo':bad},('i-demo',168,old),now)
                assert 'region' in result and '未提交' in result
            assert not calls and not db.execute('SELECT 1 FROM ip_changes').fetchone()
            for alias in ('list','instances'):
                data=dict(page=1,pages=1,total=1)
                data[alias]=[dict(id=25195,uuid='i-demo',zone_region='cn-test',public_ip_address=old,status='Running')]
                with patch.object(hub.reseller,'request',return_value=data):
                    assert await hub.reseller.confirm_target(session,'i-demo','cn-test',old)
                    assert not await hub.reseller.confirm_target(session,'i-demo','other',old)
                    assert not await hub.reseller.confirm_target(session,'i-demo','cn-test','8.8.4.4')
                    data[alias][0].pop('uuid')
                    assert not await hub.reseller.confirm_target(session,'i-demo','cn-test',old)
            with patch.object(hub.reseller,'confirm_target',return_value=False):
                assert '未提交' in await hub.replace_ip(*args,('i-demo',168,old),now)
            assert not calls and not db.execute('SELECT 1 FROM ip_changes').fetchone()
            for key,ip in [('25195',old),('i-demo','127.0.0.1')]:
                try:hub.reseller.check_change_fields(key,'cn-hongkong',ip)
                except ValueError:pass
                else:raise AssertionError('invalid fields accepted')
            assert not await hub.replace_ip(*args,('i-demo',168,old),now)
            assert rows[0][1]=='8.8.8.8'
            rows[0][1]=old
            await hub.replace_ip(*args,None,now)
            assert calls==[dict(instance_id='i-demo',region='cn-test',eip=old)]
            assert db.execute('SELECT used FROM nodes').fetchone()[0]==123
            assert checks==['GET','GET']
            db.execute("INSERT INTO ip_changes(stamp,node,instance,old,new,mode) VALUES(?,168,'i-demo','8.8.8.8',?,'自动')",(now+300,old))
            db.execute("UPDATE nodes SET seen=?",(now+300,))
            assert not hub.change_candidates(db,rows,now+300)
            db.execute("UPDATE nodes SET seen=?,net='unknown'",(now+600,))
            assert not hub.change_candidates(db,rows,now+600)
            db.execute("UPDATE nodes SET net='bad'")
            for manual in (True,False):
                choices=hub.change_candidates(db,rows,now+600,manual)
                assert choices=={'i-demo':(168,old)} and not hub.change_locks(db,choices)
            db.execute("DELETE FROM ip_changes WHERE stamp=?",(now+300,))
            db.execute("UPDATE nodes SET seen=?",(now,))
            note=db.execute('SELECT reason FROM ip_changes').fetchone()[0]
            assert '秒' in note and '平台列表已核实' in note
            assert 'region=cn-test' in note and 'eip=47.*.*.201' in note and old not in note
            error=hub.reseller.change_error(dict(code=403,msg='权限不足 token=SECRET'))
            assert '权限不足' in error and 'SECRET' not in error
            for field in ('message','detail','error'):
                error=hub.reseller.change_error(dict(code=403,msg='网络错误',**{field:'权限不足 token=SECRET'}))
                assert '权限受限' in error and 'SECRET' not in error and '权限不足' not in error
            assert hub.reseller.change_error({'code':403,'detail':None})=='平台错误码 403'
            with patch.object(hub.reseller,'read_pages',side_effect=asyncio.TimeoutError):
                assert not (await hub.reseller.verify_change(session,'i-demo',old,''))[0]
            with patch.object(asyncio,'sleep',new_callable=AsyncMock) as sleep:
                with patch.object(hub.reseller,'read_pages',return_value=rows) as read:
                    ip,note=await hub.reseller.verify_change(session,'i-demo',old,'8.8.8.8')
                    assert not ip and read.await_count==6 and '6 次' in note
                    assert [c.args for c in sleep.await_args_list]==[(3,)]*6
                with patch.object(hub.reseller,'read_pages',side_effect=[rows,[['i-demo','']],[['i-demo','8.8.8.8']]]) as read:
                    ip,note=await hub.reseller.verify_change(session,'i-demo',old,'8.8.8.8')
                    assert ip=='8.8.8.8' and read.await_count==3 and '第 3 次' in note
                with patch.object(hub.reseller,'read_pages',return_value=rows) as read:
                    assert not (await hub.reseller.verify_change(session,'i-demo',old,''))[0]
                    assert read.await_count==1
            assert len(calls)==1
            with patch.object(session,'post',side_effect=asyncio.TimeoutError) as post:
                db.execute('DELETE FROM ip_changes')
                assert not await hub.replace_ip(*args,('i-demo',168,old),now)
                assert post.call_count==1 and post.call_args.kwargs['timeout']==120
                assert checks==['GET']*4 and rows[0][1]=='8.8.8.8'
                rows[0][1]=old
            for denial in (1,2,3):
                db.execute('DELETE FROM ip_changes')
                db.execute("INSERT OR REPLACE INTO settings VALUES(11,'true'),(12,'true')")
                rows[0][1]=old
                with patch.object(hub.reseller,'verify_change',return_value=('','列表仍为旧 IP')):
                    result=await hub.replace_ip(*args,None,now)
                flags=dict(db.execute('SELECT id,data FROM settings'))
                assert flags[11]=='false' and flags[12]==flags[13]=='true'
                assert '403' in result and 'SECRET' not in result
                if denial==2:assert 'abc-1234' in result and '没有操作权限' in result
    db.execute('DROP TABLE ip_changes')
    db.execute('CREATE TABLE ip_changes(stamp INTEGER,node INTEGER,instance TEXT,old TEXT,new TEXT,mode TEXT,PRIMARY KEY(instance,old))')
    db.execute("INSERT INTO ip_changes VALUES(?,168,'i-demo',?,'','自动')",(now,old))
    hub.init_changes(db)
    hub.init_changes(db)
    for offset in (60,360,1801):
        stamp=now+offset
        db.execute("UPDATE nodes SET seen=?",(stamp,))
        hub.reconcile_changes(db,rows,stamp)
        assert not hub.change_candidates(db,rows,stamp)
        assert bool(hub.change_candidates(db,rows,stamp,manual=True))==(offset>=360)
    db.execute("INSERT INTO ip_changes(stamp,node,instance,old,new,mode,verified) VALUES(?,168,'i-demo',?,'','手动',2)",(stamp-1,old))
    assert hub.change_candidates(db,rows,stamp,manual=True)
    assert not hub.change_candidates(db,rows,stamp)
    flags=db.execute('SELECT * FROM settings WHERE id IN (11,13)').fetchall()
    assert not hub.unlock_change(db,rows,stamp,'i-demo',168,old,now)
    assert hub.unlock_change(db,rows,stamp,'i-demo',168,old,stamp-1)
    assert not hub.unlock_change(db,rows,stamp,'i-demo',168,old,stamp-1)
    assert db.execute('SELECT * FROM settings WHERE id IN (11,13)').fetchall()==flags
    assert hub.change_candidates(db,rows,stamp)=={'i-demo':(168,old)}
    assert db.execute('SELECT count(*) FROM ip_changes WHERE unlocked_at>0').fetchone()[0]==2
    db.execute("INSERT INTO ip_changes(stamp,node,instance,old,new,mode) VALUES(?,168,'i-demo',?,'','自动')",(stamp,old))
    assert not hub.change_candidates(db,rows,stamp)
    assert not hub.unlock_change(db,rows,stamp,'i-demo',168,old,stamp)
    db.close()
    print('PASS: simulated #168, unique match, stale, wrong target, replay and usage')

async def inventory_http():
    from aiohttp import web
    from unittest.mock import AsyncMock
    for action,initial,final,path in [('power-on','已停止','运行中','start'),('power-off','运行中','已停止','stop')]:
        ops=[]
        async def post(req):
            ops.append(await req.json())
            return web.json_response({'code':200})
        async def refresh(session,row,region):
            row[2]=final if ops else initial
            return True
        app=web.Application()
        app.router.add_post('/api/ecs/'+path,post)
        async with TestServer(app) as server,hub.reseller.httpx.AsyncClient(http2=True,trust_env=False) as client:
            rows=[['i-demo','192.0.2.1',initial]]
            args=(client,rows,{'i-demo':'cn-test'})
            target=(action,'i-demo','192.0.2.1')
            with patch.object(hub.reseller,'SITE',str(server.make_url('')).rstrip('/')),patch.object(hub.reseller,'refresh_power',refresh),patch.object(asyncio,'sleep',AsyncMock()):
                assert '未提交' in await hub.reseller.manual_power(*args,(action,'i-demo','192.0.2.2'))
                assert not ops
                assert '已核实' in await hub.reseller.manual_power(*args,target)
                assert '未提交' in await hub.reseller.manual_power(*args,target)
                assert ops==[dict(instance_id='i-demo',region='cn-test')]
    from aiohttp import web
    upstream=web.Application()
    logins=[]
    reject=None
    async def login(req):
        logins.append(True)
        data=await req.json()
        if data!={'username':'demo','password':'example'}:return web.json_response({'code':403})
        res=web.json_response({'code':200,'data':{'user_id':7,'username':'demo','role':'user'}})
        res.set_cookie('test','session')
        return res
    duplicate=False
    async def listing(req):
        if req.cookies.get('test')!='session':raise web.HTTPUnauthorized()
        if reject: return web.Response(status=reject)
        p=int(req.query['page'])
        item=dict(instance_id='i-'+str(1 if duplicate else p),public_ip='192.0.2.1' if p==1 else None,
                  status='Running' if p==1 else 'Stopped',remark='not retained')
        if p==1:item.update(region='cn-test',created_at='2026-12-28 17:57:16',expired_time='2027-01-29 00:00:00')
        return web.json_response(dict(code=200,data=dict(page=p,pages=2,total=2,items=[item])))
    calls=[]
    async def refresh(req):
        assert req.cookies.get('test')=='session'
        calls.append(dict(req.query))
        if req.query['instance_id']=='i-bad':return web.json_response(dict(code=500))
        return web.json_response(dict(code=200,data=dict(status='Stopped')))
    profile=dict(id=7,username='demo',role='user')
    checks=[]
    async def current(req):
        if req.cookies.get('test')!='session':raise web.HTTPUnauthorized()
        checks.append(1)
        return web.json_response(dict(code=200,data=profile))
    upstream.add_routes([web.get('/api/current_user',current),web.post('/api/login',login),web.get('/api/instances',listing),
                         web.get('/api/ecs/refresh',refresh)])
    async with TestServer(upstream) as server:
        with patch.object(hub.reseller,'SITE','http://localhost:'+str(server.port)):
            assert await hub.reseller.inventory('demo','example')==[['i-1','192.0.2.1','运行中','2026-12-28 17:57:16','2027-01-29 00:00:00'],['i-2','','已停止','','']]
            jar=hub.reseller.CookieJar()
            logins.clear()
            db=d.connect(':memory:')
            d.init(db)
            db.execute("INSERT INTO nodes(ip,token,used,cycle,seen) VALUES('192.0.2.1','demo',0,'m',0)")
            async def check(session,rows,regions,meters):
                assert session.headers['User-Agent']=='CDT/1.0'
                assert await hub.reconcile_power(db,session,rows,regions,180)==0
                assert await hub.reconcile_power(db,session,rows,regions,180)==0
                bad=[['i-bad','192.0.2.1','已停止']]
                assert await hub.reconcile_power(db,session,bad,{'i-bad':'cn-test'},179)==1
                assert bad[0][2]=='已停止'
            result=await hub.reseller.inventory('demo','example',jar,check,user_agent='CDT/1.0')
            assert result[0][2]=='已停止' and calls==[dict(instance_id=k,region='cn-test') for k in ('i-1','i-bad')]
            db.close()
            await hub.reseller.inventory('demo','example',jar)
            assert len(logins)==1 and len(checks)==3
            for field,value in [('id',8),('role','changed'),('username','other'),('role',None)]:
                with patch.dict(profile,{field:value}):
                    try:await hub.reseller.inventory('demo','example',jar)
                    except hub.reseller.AuthError:pass
                    else:raise AssertionError('identity mismatch accepted')
            assert len(logins)==1
            next(c for c in jar if c.name=='test').value='expired'
            await hub.reseller.inventory('demo','example',jar)
            assert len(logins)==2
            for reject in (403,429,401):
                try:await hub.reseller.inventory('demo','example',jar)
                except hub.reseller.AuthError:pass
                else:raise AssertionError('expected rejection')
                assert len(logins)==(3 if reject==401 else 2)
            reject=None
            with patch.dict(profile,{'id':99}):
                try:await hub.reseller.inventory('demo','example')
                except hub.reseller.AuthError:pass
                else:raise AssertionError('fresh login identity mismatch accepted')
            duplicate=True
            for pw in ['example','invalid']:
                try:await hub.reseller.inventory('demo',pw)
                except hub.reseller.SyncError:pass
                else:raise AssertionError('duplicate or failed login accepted')
    print('PASS: local HTTP login, session, pagination, stopped, rejected login, duplicate')

async def autosync(root):
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    root.mkdir()
    async def setup(client):
        res=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
        h=dict(headers,Cookie='cdt='+res.cookies['cdt'].value)
        text=await (await client.get('/?view=reseller',headers=h)).text()
        return h,re.search('name="csrf" value="([0-9a-f]+)"',text)[1]
    async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
        h,csrf=await setup(client)
        for ua,status in [('bad\r\nX: 1',400),('A'*513,400),('CDT/1.0',303),('',303)]:
            res=await client.post('/reseller',headers=h,data=dict(csrf=csrf,action='save-ua',user_agent=ua),allow_redirects=False)
            assert res.status==status
            if status==303:
                assert f'name="user_agent" maxlength="512" value="{ua}"' in await (await client.get('/?view=reseller',headers=h)).text()
        with patch.object(hub.reseller,'inventory',return_value=[['i-demo','192.0.2.1','运行中']]):
            res=await client.post('/reseller',headers=h,data=dict(csrf=csrf,action='save',account='demo',upstream_password='test-private'),allow_redirects=False)
            assert res.status==303
            await asyncio.sleep(.1)
            text=await (await client.get('/?view=reseller',headers=h)).text()
            assert '每 5 分钟自动同步' in text and 'test-private' not in text
            assert 'instanceAction' in text and 'value="power-off"' in text
            for ip,confirm in [('192.0.2.1','no'),('192.0.2.2','yes')]:
                res=await client.post('/reseller',headers=h,data=dict(csrf=csrf,action='power-off',instance='i-demo',old=ip,confirmed=confirm),allow_redirects=False)
                assert res.status==409
    db=d.connect(root/'pool.sqlite')
    import json
    entry=json.loads(db.execute('SELECT data FROM settings WHERE id=10').fetchone()[0])
    assert 295<entry['next']-time.time()<=300
    assert b'test-private' not in (root/'pool.sqlite').read_bytes()
    entry['next']=0
    db.execute('UPDATE settings SET data=? WHERE id=10',(json.dumps(entry),))
    with patch.object(hub.reseller,'inventory',side_effect=hub.reseller.AuthError('denied')) as call:
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            h,csrf=await setup(client)
            await asyncio.sleep(.1)
            call.assert_awaited_once()
            assert call.await_args.args[:2]==('demo','test-private')
            text=await (await client.get('/?view=reseller',headers=h)).text()
            assert '自动同步已暂停' in text and '192.0.2.1' in text
            await client.post('/reseller',headers=h,data=dict(csrf=csrf,action='clear'),allow_redirects=False)
            assert not (root/'reseller.key').exists() and not db.execute('SELECT 1 FROM settings WHERE id=10').fetchone()
    db.close()
    print('PASS: encrypted credentials, 300s scheduling, restart, auth pause, clear')

async def network_test():
    calls=[]
    async def fake(service,version,action,**kw):
        calls.append(action)
        if action=='DescribeAvailableResource':
            assert kw['InstanceChargeType']=='PostPaid' and kw['SpotStrategy']=='NoSpot'
            item=dict(Value='test',Status='Available')
            zone=dict(ZoneId='cn-hongkong-b',Status='Available',AvailableResources=dict(AvailableResource=[
                dict(Type='InstanceType',SupportedResources=dict(SupportedResource=[item]))]))
            return dict(AvailableZones=dict(AvailableZone=[zone]))
        if action.startswith('Create'):return {action[6:]+'Id':action}
        key=action[8:]
        single=key[:-2] if key=='VSwitches' else key[:-1]
        rows=[dict(Status='Available')] if single+'Id' in kw else []
        return {key:{single:rows},'TotalCount':len(rows)}
    assert not await hub.cloud_network(fake,'test','ticket',False,lambda *x:None)
    assert not any(x.startswith('Create') for x in calls)
    assert await hub.cloud_network(fake,'test','ticket',True,lambda *x:None)==dict(VSwitchId='CreateVSwitch',SecurityGroupId='CreateSecurityGroup')
    import base64
    script=base64.b64decode(hub.probe_userdata('1.1.1.1','a'*64,'f'*64,12*d.GB+34)).decode()
    assert hub.NODE_JOIN in script and hub.NODE_JOIN_DIGEST in script
    assert hub.NODE not in script and '12.000000034' in script
    allowed=[]
    reads=0
    wanted=hub.inbound_rules('UDP 8000-8100 192.0.2.0/24')
    async def group(service,version,action,**kw):
        nonlocal reads
        if action=='AuthorizeSecurityGroup':
            allowed.append(kw)
            return {}
        if action=='DescribeSecurityGroupAttribute':
            reads+=1
            entries=[dict(allowed[0],Direction='ingress',IpProtocol='UDP',Policy='Accept')] if reads>1 else []
            return dict(Permissions=dict(Permission=entries))
        return await fake(service,version,action,**kw)
    with patch.object(asyncio,'sleep',new_callable=AsyncMock) as pause:
        await hub.cloud_network(group,'test','ticket',True,lambda *a:None,wanted)
        pause.assert_awaited_once_with(2)
    assert reads==2 and len(allowed)==1
    assert allowed[0]['PortRange']=='8000/8100' and allowed[0]['SourceCidrIp']=='192.0.2.0/24'
    async def incomplete(service,version,action,**kw):
        assert action!='AuthorizeSecurityGroup','reuse must not broaden existing rules'
        if action=='DescribeSecurityGroups':
            return dict(SecurityGroups=dict(SecurityGroup=[dict(SecurityGroupId='sg-existing')]),TotalCount=1)
        if action=='DescribeSecurityGroupAttribute':
            return dict(Permissions=dict(Permission=[
                dict(allowed[0],Direction='ingress',Policy='Drop'),
                dict(allowed[0],Direction='egress',Policy='Accept'),
                dict(allowed[0],Direction='ingress',Policy='Accept',SourceCidrIp='0.0.0.0/0'),
            ]))
        return await fake(service,version,action,**kw)
    with patch.object(asyncio,'sleep',new_callable=AsyncMock) as pause:
        try:await hub.cloud_network(incomplete,'test','ticket',True,lambda *a:None,wanted)
        except hub.web.HTTPConflict as exc:
            assert 'sg-existing' in exc.text and 'UDP 8000-8100 192.0.2.0/24' in exc.text and '未提交创建 ECS' in exc.text
        else:assert False
        assert pause.await_count==3
    print('PASS: ECS ingress API casing and read-after-write; reject wrong CIDR, direction or deny; no changes to reused groups')
    assert hub.inbound_rules('TCP 443 192.0.2.0/24')==[['tcp','443/443','192.0.2.0/24']]
    for bad in ['TCP 0 0.0.0.0/0','UDP 99-2 192.0.2.1','TCP 443 bad']:
        try:hub.inbound_rules(bad)
        except hub.web.HTTPBadRequest:pass
        else:assert False
    steps=[]
    exit_code=0
    async def agent(s,v,action,**kw):
        steps.append(action)
        if action=='DescribeCloudAssistantStatus':return dict(InstanceCloudAssistantStatusSet=dict(InstanceCloudAssistantStatus=[dict(InstanceId='i-test',CloudAssistantStatus='true')]))
        if action=='DescribeInstances':return dict(Instances=dict(Instance=[dict(InstanceId='i-test',Status='Running',EipAddress=dict(IpAddress='9.9.9.9'))]))
        if action=='RunCommand':
            assert kw['InstanceId.1']=='i-test' and kw['KeepCommand']=='false' and kw['CommandContent']==script
            return dict(InvokeId='job')
        return dict(Invocation=dict(InvocationResults=dict(InvocationResult=[dict(InstanceId='i-test',InvocationStatus='Failed' if exit_code else 'Success',ExitCode=exit_code)])))
    with patch.object(asyncio,'sleep'):
        assert await hub.install_assist(agent,'i-test','9.9.9.9',script,lambda *a:None) is True
        exit_code=21
        assert await hub.install_assist(agent,'i-test','9.9.9.9',script,lambda *a:None) is False
        exit_code=1
        try:await hub.install_assist(agent,'i-test','9.9.9.9',script,lambda *a:None)
        except hub.web.HTTPConflict:pass
        else:assert False
        try:await hub.install_assist(agent,'i-test','1.1.1.1',script,lambda *a:None)
        except hub.web.HTTPConflict:pass
        else:assert False
    assert steps.count('RunCommand')==3
    assert script.startswith('#!/bin/bash') and 'sha256sum -c' in script

async def resource_test():
    for op in ('swap','dispose','mismatch','rollback'):
        machine=dict(InstanceId='i-demo',Status='Running',InstanceChargeType='PostPaid')
        ips={'old':dict(AllocationId='old',InstanceId='i-demo',Status='InUse',ChargeType='PostPaid',ISP='BGP',
                        InternetChargeType='PayByTraffic',Bandwidth='200',IpAddress='192.0.2.1')}
        machine['EipAddress']=ips['old'].copy()
        changed=[]
        async def rpc(service,version,action,**kw):
            key=kw.get('AllocationId')
            if action=='DescribeInstances':return dict(Instances=dict(Instance=[machine] if machine else []),TotalCount=int(bool(machine)))
            if action=='DescribeEipAddresses':return dict(EipAddresses=dict(EipAddress=[ips[key]] if key in ips else []))
            if action=='AllocateEipAddress':
                ips['new']=dict(AllocationId='new',InstanceId='',Status='Available',IpAddress='192.0.2.2')
                return ips['new']
            if action=='UnassociateEipAddress':
                assert 'new' in ips
                ips[key].update(Status='Available',InstanceId='')
                machine['EipAddress']={}
            elif action=='AssociateEipAddress':
                if op=='rollback' and key=='new':raise RuntimeError('failed')
                ips[key].update(Status='InUse',InstanceId='i-demo')
                machine['EipAddress']=ips[key].copy()
            elif action=='StopInstance':machine['Status']='Stopped'
            elif action=='DeleteInstance':
                assert machine['Status']=='Stopped' and kw['Force']=='false'
                machine.clear()
                ips['old'].update(Status='Available',InstanceId='')
            elif action=='ReleaseEipAddress':
                assert key=='old' and ips[key]['Status']=='Available' and (not machine or machine['EipAddress']['AllocationId']=='new')
                del ips[key]
            else:raise AssertionError(action)
        try:
            await hub.manual_resource(rpc,'dispose' if op=='dispose' else 'swap','i-demo','192.0.2.9' if op=='mismatch' else '192.0.2.1','demo',lambda msg:None,lambda *x:changed.append(x))
        except hub.web.HTTPConflict:assert op=='mismatch'
        except RuntimeError:assert op=='rollback'
        if op=='swap':assert changed==[('new','192.0.2.2')] and 'old' not in ips
        elif op=='dispose':assert not machine and not ips and changed==[(None,None)]
        else:assert not changed and ips['old']['InstanceId']=='i-demo'

async def eip_test():
    await resource_test()
    await network_test()
    calls=[]
    async def rpc(service,version,action,**params):
        calls.append(action)
        if action=='DescribeInstances':
            return {'Instances':{'Instance':[dict(InstanceId='i-test',Status='Running')]}}
        assert service=='vpc' and params['RegionId']=='cn-hongkong'
        if action=='AllocateEipAddress':
            assert params['Bandwidth']=='200' and params['InternetChargeType']=='PayByTraffic'
            return {'AllocationId':'eip-test'}
        assert params['AllocationId']=='eip-test'
        if action=='AssociateEipAddress':
            assert params['InstanceId']=='i-test'
            return {}
        bound='AssociateEipAddress' in calls
        item=dict(AllocationId='eip-test',IpAddress='1.0.0.1',Status='InUse' if bound else 'Available',
                  InstanceId='i-test' if bound else '')
        return {'EipAddresses':{'EipAddress':[item]}}
    assert await hub.attach_public_ip(rpc,'i-test','ticket',lambda *args:None)=='1.0.0.1'
    assert calls.count('AllocateEipAddress')==calls.count('AssociateEipAddress')==1
    assert calls.count('DescribeEipAddresses')==2

async def relink_test(root):
    await eip_test()
    r=dict(ecs='i-test',alloc='eip-test',ip='192.0.2.1',born=10,stopped=60,report=50,deleting=0)
    assert not hub.auto_due(r,{})
    assert hub.auto_due(r,dict(timer=True,hours=1,traffic=True,delay=5))==360
    calls=[]
    machines=[dict(InstanceId=r['ecs'],InstanceChargeType='PostPaid',SpotStrategy='SpotAsPriceGo',Status='Stopped')]
    address=dict(AllocationId=r['alloc'],IpAddress=r['ip'],InstanceId='other',Status='InUse')
    async def fake_rpc(s,v,a,**kw):
        if a=='DescribeInstances':return dict(Instances=dict(Instance=machines),TotalCount=len(machines))
        if a=='DescribeEipAddresses':return dict(EipAddresses=dict(EipAddress=[address]))
        calls.append(a)
    await hub.recycle(fake_rpc,r,lambda _:True)
    assert not calls
    address['InstanceId']=r['ecs']
    await hub.recycle(fake_rpc,r,lambda _:False)
    assert not calls
    await hub.recycle(fake_rpc,r,lambda _:True)
    assert calls==['DeleteInstance']
    calls.clear()
    machines[0]['SpotStrategy']='NoSpot'
    assert await hub.recycle(fake_rpc,r,lambda _:True)=='已停止'
    machines.clear()
    r['deleting']=1
    address.update(Status='Available',InstanceId='')
    await hub.recycle(fake_rpc,r,lambda _:True)
    assert calls==['DeleteInstance','ReleaseEipAddress']
    import json
    root.mkdir()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    h={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    ip='1.0.0.1'
    with patch.object(hub,'ipv4',return_value=ip):
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            res=await client.post('/login',headers=h,data={'username':'admin','password':'testing'},allow_redirects=False)
            login=dict(h,Cookie='cdt='+res.cookies['cdt'].value)
            db=d.connect(root/'pool.sqlite')
            now=int(time.time())
            snap=dict(rows=[['i-test',ip,'运行中','','2099-01-01 00:00:00']],meters={'i-test':[179,200,True]},
                cycle=d.month(now),stamp=d.dt.datetime.now(d.TZ).strftime('%Y-%m-%d %H:%M:%S'))
            for k,v in [(9,snap),(10,dict(paused=True)),(2,dict(limit=0,sub='test',zone='example.com'))]:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',(k,json.dumps(v)))
            db.execute("INSERT INTO nodes(id,ip,used,cycle,token,joined) VALUES(47,'8.8.8.8',180210000000,?,'old',?)",(d.month(now),now-600))
            html=await (await client.get('/?view=reseller',headers=login)).text()
            assert '双向核对 · 1 / 1' in html,html[:80]
            csrf=re.search('name="csrf" value="([0-9a-f]+)"',html)[1]
            async def cloud(**params):
                return await client.post('/aliyun',headers=login,data=dict(csrf=csrf,**params),allow_redirects=False)
            assert (await client.get('/?view=aliyun',headers=login)).status==200
            assert (await cloud(action='policy',hours='0',delay='30',daily='5')).status==400
            assert (await cloud(action='policy',hours='24',delay='30',daily='5')).status==303
            saved=json.loads(db.execute('SELECT data FROM settings WHERE id=32').fetchone()[0])
            assert not any(saved[k] for k in ('timer','traffic','create'))
            real_inventory=hub.aliyun_inventory
            with patch.object(hub,'aliyun_inventory',return_value=('123',[['i-demo',ip,'Running','small']])) as add_api:
                args=dict(action='add',uid='123',label='test',ak='dummykey',secret='demoSecret')
                saved_account=await cloud(**args)
                assert saved_account.status==303 and saved_account.headers['Location']=='/?view=aliyun&account_saved=1'
                notice=await (await client.get(saved_account.headers['Location'],headers=login)).text()
                assert '账号已保存。可点「立即同步」' in notice
                assert (await cloud(**args)).status==409
                assert '待验证' in await (await client.get('/?view=aliyun',headers=login)).text()
                add_api.assert_not_called()
                assert (await cloud(action='sync',uid='123')).status==303
                page=await (await client.get('/?view=aliyun',headers=login)).text()
                assert 'i-demo' in page and 'demoSecret' not in page
                assert '安装探针' in page and '安全组入站' in page
                assert (await cloud(action='inbound',rules='TCP 443 192.0.2.1/32')).status==400
                assert (await cloud(action='inbound',rules='TCP 443 192.0.2.1/32',confirm='yes')).status==303
                assert (await cloud(action='install',uid='123',instance='i-demo',ip='9.9.9.9',confirm='yes')).status==409
                with patch.object(hub,'aliyun_inventory',side_effect=hub.web.HTTPConflict(text='mock offline')) as installer:
                    assert (await cloud(action='install',uid='123',instance='i-demo',ip=ip,confirm='yes')).status==303
                    for _ in range(10):await asyncio.sleep(0)
                    assert installer.await_count==1 and installer.await_args.args[2][1]=='assist'
                assert '账号与实例' in page and '待同步' in page and 'data-list="instances"' not in page
                assert '查询余额' in page and '查询 CDT 账单' not in page and '查看自动账单' not in page
                assert (await cloud(action='bill',uid='123')).status==400
                assert (await cloud(action='cached_bill',uid='123')).status==400
                def item(code,qty):
                    return dict(ProductCode='cdt',BillingItemCode=code,Usage=qty,UsageUnit='GB')
                import httpx
                with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',side_effect=[
                        httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='123')),
                        httpx.Response(200,json=dict(Success=True,Data=dict(InstanceList=[dict(ProductCode='cdt',Status='Normal')]))),
                        httpx.Response(200,json=dict(Success=True,Data=dict(Items=[item('Eip_Out_Bytes','2.1')],NextToken='more'))),
                        httpx.Response(200,json=dict(Success=True,Data=dict(Items=[item('internet_traffic','3'),item('inter_region_traffic','8')])))] ) as calls:
                    result=await real_inventory('dummykey','demoSecret',('123','bill','2027-01'))
                    assert hub.cloud_health_label(result['states'])=='正常' and result['matched']==3
                    assert str(result['total'])=='5.1' and result['eip'] and 'NextToken=more' in calls.call_args.args[1]
                with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',side_effect=[
                        httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='123')),
                        httpx.Response(403,json=dict(Code='Forbidden')),
                        httpx.Response(200,json=dict(Success=True,Data=dict(Items=[])))]):
                    result=await real_inventory('dummykey','demoSecret',('123','bill','2027-01'))
                    assert result['instance_error'] and not result['bill_error'] and result['matched']==0
                assert '200 GB 折算剩余' not in page and '可用额度' in page and '待查询</span>' in page
                identity=httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='123'))
                with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',side_effect=[
                        identity,httpx.Response(200,json=dict(Success=True,Data=dict(
                            AvailableCashAmount='-0.50',AvailableAmount='901.2300',Currency='USD')))]) as balance_api:
                    response=await cloud(action='balance',uid='123')
                    result=await response.json()
                    assert response.status==200 and result['cash']=='-0.50' and result['available']=='901.2300'
                    assert result['credit'] is None and result['currency']=='USD' and result['uid']=='123'
                    assert balance_api.call_args.args[:2]==('POST','https://business.ap-southeast-1.aliyuncs.com/')
                    assert balance_api.call_args.kwargs['headers']['x-acs-action']=='QueryAccountBalance'
                    assert balance_api.call_args.kwargs['headers']['x-acs-version']=='2017-12-14'
                saved=db.execute('SELECT available,currency,checked FROM aliyun_balance WHERE uid=?',('123',)).fetchone()
                assert (saved['available'],saved['currency'])==('901.2300','USD') and saved['checked']==result['checked']
                balance_page=await (await client.get('/?view=aliyun',headers=login)).text()
                assert '>901.2300 USD</span>' in balance_page and '-0.50 USD' not in balance_page
                with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',side_effect=[
                        httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='456'))]) as balance_api:
                    response=await cloud(action='balance',uid='123')
                    assert response.status==403 and 'UID 不符' in (await response.json())['message']
                    assert balance_api.await_count==1
                for code,status in [('NotAuthorized',403),('NotApplicable',422),('AuthSiteFail',422)]:
                    with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',
                            side_effect=[identity,httpx.Response(400,json=dict(Code=code,Message='private-example'))]):
                        response=await cloud(action='balance',uid='123')
                        result=await response.json()
                        assert response.status==status and 'private-example' not in str(result) and 'cash' not in result
                assert tuple(db.execute('SELECT available,checked FROM aliyun_balance WHERE uid=?',('123',)).fetchone())==(
                    saved['available'],saved['checked'])
                balance_page=await (await client.get('/?view=aliyun',headers=login)).text()
                assert '>901.2300 USD</span>' in balance_page and saved['checked'] in balance_page
                assert hub.cloud_balance_report(dict(Success=True,Data=dict(AvailableCashAmount='0',Currency='JPY')))['cash']=='0'
                try:hub.cloud_balance_report(dict(Success=True,Data=dict(AvailableAmount='1.00')))
                except hub.web.HTTPBadGateway:pass
                else:raise AssertionError('missing currency should not be fabricated')
                print('PASS: read-only international balance POST, exact amounts, currency, UID guard and no invented zero')
                assert 'EIP · 人工' not in page and '允许自动创建一次' not in page
                for states,label in [([], '未查到'),([('cdt','Normal','Normal')],'正常'),([('cdt','Normal','BandwidthLimited')],'已受限')]:
                    with patch.object(hub,'aliyun_inventory',side_effect=[('123',[]),states]):
                        assert (await cloud(action='sync',uid='123')).status==303
                    assert db.execute('SELECT state FROM cloud_health').fetchone()[0]==label
                import httpx
                with patch.object(hub,'aliyun_inventory',new=real_inventory), patch.object(httpx.AsyncClient,'request',side_effect=[
                        httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='123')),
                        httpx.Response(403,json=dict(Code='Forbidden.Image',RequestId='test-123',Message='private-value'))]):
                    assert (await cloud(action='save_image',image='m-test')).status==303
                    failure=await cloud(action='launch',uid='123')
                    detail=await failure.text()
                    assert failure.status==422 and 'Forbidden.Image' in detail and 'test-123' in detail and 'private-value' not in detail
                with patch.object(hub,'aliyun_inventory',return_value={}) as api:
                    assert 'OSS 试导入' not in page and '全局镜像设置' in page
                    assert (await cloud(action='image',uid='123')).status==400
                    assert (await cloud(action='save_image',image='invalid')).status==400
                    opts=dict(action='launch',uid='123',image='m-ignore',vsw='vsw-test',sg='sg-test')
                    assert '未设置' in page
                    api.assert_not_called()
                    for image in ['m-other','m-test']:
                        assert (await cloud(action='save_image',image=image)).status==303
                        preview=await (await cloud(**opts)).text()
                        params=api.call_args.args[2][2]
                        assert params['ImageId']==image and params['DryRun']=='true'
                        assert params['SystemDisk.Size']==2 and params['PasswordInherit']=='true'
                        assert '确认创建 1 台普通按量付费 ECS' in preview
                        assert params['InstanceChargeType']=='PostPaid' and params['SpotStrategy']=='NoSpot'
                        ticket=re.search('name="ticket" value="([a-f0-9]+)"',preview)[1]
                        if image=='m-other':stale=ticket
                    assert (await cloud(action='execute',ticket=stale,uid='123',confirm='yes')).status==409
                    submit=dict(action='execute',uid='123',ticket=ticket)
                    assert (await cloud(**submit)).status==409
                    chosen=d.dt.datetime.now(d.TZ)+d.dt.timedelta(hours=2)
                    scheduled=dict(opts,release_enabled='yes',release_at=chosen.strftime('%Y-%m-%dT%H:%M'))
                    preview=await (await cloud(**scheduled)).text()
                    assert chosen.strftime('%Y-%m-%d %H:%M') in preview and 'name="release_confirm"' in preview
                    expected_release=chosen.astimezone(d.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:00Z')
                    assert api.call_args.args[2][2]['AutoReleaseTime']==expected_release
                    ticket=re.search('name="ticket" value="([a-f0-9]+)"',preview)[1]
                    assert (await cloud(action='execute',uid='123',ticket=ticket,confirm='yes')).status==400
                    preview=await (await cloud(**scheduled)).text()
                    submit=dict(action='execute',uid='123',ticket=re.search('name="ticket" value="([a-f0-9]+)"',preview)[1])
                    api.side_effect=[('123',[]),{'InstanceIdSets':{'InstanceIdSet':['i-test']}},{}]
                    assert (await cloud(**submit,confirm='yes',release_confirm='yes',release_at='2000-01-01T00:00')).status==303
                    params=api.call_args.args[2][2]
                    assert params['DryRun']=='false' and params['AutoReleaseTime']==expected_release
                    assert (await cloud(**submit,confirm='yes')).status==409
                    again=await (await cloud(**opts)).text()
                    extra=re.search('name="ticket" value="([a-f0-9]+)"',again)[1]
                    assert (await cloud(action='execute',uid='123',ticket=extra,confirm='yes')).status==409
                    api.side_effect=[('123',[['i-test','—','Running','small']]),[]]
                    assert (await cloud(action='sync',uid='123')).status==303
                with patch.object(hub,'aliyun_inventory',side_effect=[{},('123',[]),dict(InstanceIdSets=dict(InstanceIdSet=['i-test'])),'1.0.0.1']):
                    page=await (await cloud(action='launch',uid='123',image='m-test',vsw='vsw-test',sg='sg-test',public='yes')).text()
                    assert 'name="network"' in page
                    ticket=re.search('name="ticket" value="([a-f0-9]+)"',page)[1]
                    assert (await cloud(action='execute',uid='123',ticket=ticket,confirm='yes',network='yes')).status==303
                    for _ in range(10):await asyncio.sleep(0)
                    assert '绑定已核实' in db.execute('SELECT result FROM cloud_jobs WHERE ticket=?',(ticket,)).fetchone()[0]
                with patch.object(hub,'aliyun_inventory',side_effect=[('123',[['i-test',ip,'Running','small']]),[]]):
                    assert (await cloud(action='sync',uid='123')).status==303
                db.execute("INSERT INTO cloud_jobs VALUES('release-ok','123','dispose',?,'已核实完成')",(int(time.time()),))
                db.execute("INSERT OR REPLACE INTO cloud_usage VALUES(?,?,?,?)",(d.month(time.time()),'123','i-prior',195*d.GB))
                with patch.object(hub,'aliyun_inventory') as check:
                    res=await cloud(**opts)
                    assert res.status==409 and '当月已使用' in await res.text()
                    check.assert_not_called()
                db.execute("INSERT OR REPLACE INTO cloud_usage VALUES(?,?,?,?)",(d.month(time.time()),'123','i-prior',120*d.GB))
                with patch.object(hub,'aliyun_inventory',side_effect=[{},('123',[['i-stopped','—','Stopped']])]) as check:
                    page=await (await cloud(**opts)).text()
                    trial=re.search('name="ticket" value="([a-f0-9]+)"',page)[1]
                    assert (await cloud(action='execute',uid='123',ticket=trial,confirm='yes')).status==409
                    assert check.await_count==2
                import base64
                with patch.object(hub,'aliyun_inventory',side_effect=[dict(deferred=True),('123',[]),dict(InstanceIdSets=dict(InstanceIdSet=['i-test'])),'9.9.9.9',None]) as api:
                    preview=await (await cloud(action='launch',uid='123',image='m-test',public='yes',probe='yes')).text()
                    assert '网络待创建' in preview
                    ticket=re.search('name="ticket" value="([a-f0-9]+)"',preview)[1]
                    assert (await cloud(action='execute',uid='123',ticket=ticket,confirm='yes',network='yes')).status==303
                    for _ in range(20):await asyncio.sleep(0)
                    script=base64.b64decode(api.await_args_list[4].args[2][2][2]).decode()
                    invite=re.search(r'([a-f0-9]{64}) 120[.]000000000',script)[1]
                    payload=dict(token='c'*64,guard195=True,used=120*d.GB,invite=invite)
                    async def register():
                        return (await client.post('/api/join',headers=h,json=payload)).status
                    assert await register()==403
                    with patch.object(hub,'ipv4',return_value='9.9.9.9'):
                        assert await register()==200 and await register()==403
                        assert (await client.post('/api/beat',headers=h,json=payload)).status==200
                    await asyncio.sleep(5.2)
                    assert '探针已上线' in db.execute('SELECT result FROM cloud_jobs WHERE ticket=?',(ticket,)).fetchone()[0]
                    payload_view=await (await client.get('/data?q=9.9.9.9',headers=login)).json()
                    entry=payload_view['rows'][0]
                    assert entry['ecs']=='i-test' and entry['expires']=='按量'
                    assert ('节点 #'+str(entry['id'])) in await (await client.get('/?view=aliyun',headers=login)).text()
                    with patch.object(hub,'ipv4',return_value='9.9.9.9'):
                        for amount in (128,128,125):
                            payload['used']=amount*d.GB
                            assert (await client.post('/api/beat',headers=h,json=payload)).status==200
                    assert db.execute("SELECT used FROM cloud_usage WHERE uid='123' AND ecs='i-test'").fetchone()[0]==8*d.GB
                    with patch.object(hub,'aliyun_inventory',return_value=('123',[])) as lost, patch.object(hub.reseller,'credentials',return_value=('fake','fake')):
                        seen=db.execute("SELECT seen FROM nodes WHERE ip='9.9.9.9'").fetchone()[0]
                        for age,count in [(179,0),(180,1),(239,1),(300,2)]:
                            await hub.check_loss(db,None,{},set(),seen+age)
                            assert lost.await_count==count
                    db.execute("DELETE FROM nodes WHERE ip='9.9.9.9'")
                    account_page=await (await client.get('/?view=aliyun',headers=login)).text()
                    assert '128.00 GB' in account_page and '72.00 GB' not in account_page and '查询失败' in account_page
                    assert '>901.2300 USD</span>' in account_page
                assert 'm-test' in await (await client.get('/?view=aliyun',headers=login)).text()
                assert (await cloud(action='remove',uid='123',confirm='yes')).status==303
                assert not db.execute("SELECT 1 FROM aliyun_cdt WHERE uid='123'").fetchone()
                assert not db.execute("SELECT 1 FROM aliyun_balance WHERE uid='123'").fetchone()
            form=dict(csrf=csrf,action='link-node',original='47|8.8.8.8',target='i-test|'+ip,confirm='yes')
            page=await (await client.post('/reseller',headers=login,data=form)).text()
            invite=re.search(r'([0-9a-f]{64}) 180[.]210000000',page)[1]
            payload=dict(token='b'*64,used=180210000000,guard195=True,invite=invite)
            async def join(**kw):
                return (await client.post('/api/join',headers=h,json=dict(payload,**kw))).status
            assert await join(used=0)==403
            with patch.object(hub,'ipv4',return_value='9.9.9.9'):assert await join()==403
            assert await join()==200 and await join()==403
            assert tuple(db.execute('SELECT id,ip,used,joined FROM nodes').fetchone())==(47,ip,180210000000,now-600)
            assert hub.link_inventory(db,snap['rows'],now)['matched']==1
            db.close()

async def same_ip_restore_test(root):
    import json
    root.mkdir()
    app=hub.make_app(root,dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo')),'a'*64)
    h={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    ip='47.239.101.174'
    old='a'*64
    new='b'*64
    old_key=hub.hashlib.sha256(old.encode()).hexdigest()
    new_key=hub.hashlib.sha256(new.encode()).hexdigest()
    now=int(time.time())
    cycle=d.month(now)
    old_joined=now-3600
    db=d.connect(root/'pool.sqlite')
    try:
        db.execute('INSERT OR REPLACE INTO settings VALUES(2,?)',(json.dumps(dict(limit=0,sub='test',zone='example.com')),))
        db.execute("""INSERT INTO nodes(id,ip,token,used,cycle,joined,seen,synced_until,cloud_kind,cloud_due)
            VALUES(4,?,?,12345678,?,?,?,?, 'payg',4102444801)""",
            (ip,old_key,cycle,old_joined,now,4102444800))
        db.execute("INSERT INTO cloud_probe VALUES(4,?,'123','i-restore')",(old_key,))
        db.execute("INSERT INTO cloud_base VALUES(4,?,1000000)",(cycle,))
        db.execute("INSERT INTO cloud_usage VALUES(?,'123','i-restore',11345678)",(cycle,))
        with patch.object(hub,'ipv4',return_value=ip),patch.object(d,'refresh',return_value=None):
            async with TestClient(TestServer(app)) as client:
                res=await client.post('/login',headers=h,data={'username':'admin','password':'testing'},allow_redirects=False)
                login=dict(h,Cookie='cdt='+res.cookies['cdt'].value)
                page=await (await client.get('/?view=join',headers=login)).text()
                csrf=re.search('name="csrf" value="([0-9a-f]+)"',page)[1]
                assert '同 IP 重装恢复' in page
                async def prepare(confirm='yes'):
                    return await client.post('/recover-node',headers=login,data=dict(csrf=csrf,node='#4',confirm=confirm))
                async def use(invite,used=12345678):
                    return await client.post('/api/join',headers=h,json=dict(token=new,used=used,guard195=True,invite=invite))
                assert (await prepare('no')).status==400
                assert (await prepare()).status==409  # Old probe is still online.
                db.execute("UPDATE nodes SET seen=?,phase='live',rid=11 WHERE id=4",(now-300,))
                assert (await prepare()).status==409  # Old DNS assignment is not safe to replace.
                db.execute("UPDATE nodes SET phase='waiting',rid=NULL WHERE id=4")
                async def command():
                    res=await prepare()
                    page=await res.text()
                    assert res.status==200 and '恢复节点 #4' in page and 'join-debian.sh' in page
                    return re.search(r'([0-9a-f]{64}) (0\.[0-9]{9})',page).groups()
                invite,base=await command()
                assert base=='0.012345678'
                with patch.object(hub,'ipv4',return_value='1.0.0.1'):
                    assert (await use(invite)).status==403
                assert (await use(invite,used=0)).status==403
                common=json.loads(db.execute('SELECT data FROM settings WHERE id=1').fetchone()[0])
                assert (await use(common)).status==409  # Generic join cannot bypass the reservation.
                db.execute("UPDATE nodes SET used=12345679 WHERE id=4")
                assert (await use(invite)).status==409
                updated,base=await command()
                assert updated!=invite and base=='0.012345679'
                assert (await use(invite)).status==403
                assert (await use(updated,12345679)).status==200
                assert (await use(updated,12345679)).status==403
                assert [tuple(r) for r in db.execute('SELECT id,ip,token,used,joined,synced_until,cloud_kind,cloud_due FROM nodes')]==[
                    (4,ip,new_key,12345679,old_joined,4102444800,'payg',4102444801)]
                assert db.execute('SELECT digest FROM cloud_probe WHERE node=4').fetchone()[0]==new_key
                assert db.execute('SELECT used FROM cloud_usage WHERE uid=?',('123',)).fetchone()[0]==11345678
                beat=dict(token=old,used=12345686,cycle=cycle,guard195=True,probe_ip=ip)
                assert (await client.post('/api/beat',headers=h,json=beat)).status==403
                beat['token']=new
                assert (await client.post('/api/beat',headers=h,json=beat)).status==200
                assert db.execute('SELECT used FROM cloud_usage WHERE uid=?',('123',)).fetchone()[0]==11345686
                assert (await prepare()).status==409  # The new live probe cannot be replaced.
    finally:db.close()
    print('PASS: same-IP restore retains original node, exact usage and link; denies active conflicts, wrong IP and replay')

async def cloud_traffic_release_test(root):
    import json
    from types import SimpleNamespace
    root.mkdir()
    now=int(time.time())
    clock=SimpleNamespace(now=now,monotonic=time.monotonic)
    clock.time=lambda:clock.now
    advance=asyncio.Event()
    real_sleep=asyncio.sleep
    class TestAsyncio:
        def __getattr__(self,name):return getattr(asyncio,name)
        async def sleep(self,seconds):
            if seconds==60:
                await advance.wait()
                advance.clear()
            else:await real_sleep(seconds)
    uid,ecs,ip,alloc='123','i-traffic','47.238.144.161','eip-old'
    state=dict(machine='Stopped',exists=True,owner=ecs,dns=True,charge='PostPaid')
    writes=[]
    reads=[]
    async def rpc(service,version,action,**kw):
        reads.append(action)
        if action=='DescribeInstances':
            items=[dict(InstanceId=ecs,Status=state['machine'],InstanceChargeType='PostPaid',SpotStrategy='NoSpot',
                        EipAddress=dict(AllocationId=alloc,IpAddress=ip))] if state['machine'] else []
            return dict(Instances=dict(Instance=items),TotalCount=len(items))
        if action=='DescribeEipAddresses':
            assert kw['AllocationId']==alloc
            rows=[dict(AllocationId=alloc,IpAddress=ip,InstanceId=state['owner'],ChargeType=state['charge'],
                       Status='InUse' if state['owner'] else 'Available')] if state['exists'] else []
            return dict(EipAddresses=dict(EipAddress=rows))
        writes.append(action)
        if action=='DeleteInstance':
            assert state['machine']=='Stopped'
            state.update(machine=None,owner='')
        elif action=='ReleaseEipAddress':
            assert state['machine'] is None and not state['owner']
            state['exists']=False
        else:raise AssertionError(action)
        return {}
    async def inventory(ak,secret,operation=None,proxy=None):
        assert operation and operation[0]==uid
        if operation[1]=='traffic_stop_check':return await hub.traffic_stopped_eip(rpc,*operation[2])
        if operation[1]=='cleanup':return await hub.recycle(rpc,*operation[2])
        raise AssertionError(operation)
    state['machine']='Running'
    assert await hub.traffic_stopped_eip(rpc,ecs,ip) is None
    state.update(machine='Stopped',owner='i-other')
    assert await hub.traffic_stopped_eip(rpc,ecs,ip) is None
    state.update(owner=ecs,charge='PrePaid')
    assert await hub.traffic_stopped_eip(rpc,ecs,ip) is None
    state['charge']='PostPaid'
    assert await hub.traffic_stopped_eip(rpc,ecs,ip)==alloc and not writes
    with patch.object(hub,'time',clock),patch.object(hub,'asyncio',TestAsyncio()), \
         patch.object(hub,'check_loss',return_value=None),patch.object(hub,'aliyun_inventory',inventory), \
         patch.object(d,'refresh',return_value=None),patch.object(d,'snapshot',side_effect=lambda _: {1:dict(Value=ip)} if state['dns'] else {}):
        app=hub.make_app(root,dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo')),'a'*64)
        db=d.connect(root/'pool.sqlite')
        try:
            db.executemany('INSERT OR REPLACE INTO settings VALUES(?,?)',[(2,json.dumps(dict(limit=0,sub='test',zone='example.com'))),
                (32,json.dumps(dict(traffic=True,delay=30,timer=True,hours=24,create=False)))])
            encrypted=hub.reseller.credentials(root/'aliyun.key',values=['TESTKEY123','secret-test'])
            rows=[(204,ip,'key-exhausted',194870000000,now-1000),(205,'47.238.144.162','key-low',100000000, None)]
            for node,addr,token,used,reached in rows:
                db.execute("""INSERT INTO nodes(id,ip,token,used,cycle,seen,joined,exit_gb,reached_at)
                    VALUES(?,?,?,?,?,?,?,190,?)""",(node,addr,token,used,d.month(now),now-900,now-2000,reached))
            db.execute("INSERT INTO aliyun_accounts(uid,label,encrypted,inventory,stamp) VALUES(?,'test',?,?, '')",
                       (uid,encrypted,json.dumps([[ecs,ip,'Stopped','test','']])))
            db.execute("INSERT INTO cloud_probe VALUES(204,'key-exhausted',?,?)",(uid,ecs))
            db.execute("INSERT INTO cloud_probe VALUES(205,'key-low',?,'i-low')",(uid,))
            assert [r['id'] for r in hub.cloud_traffic_sources(db,now)]==[204]
            async with TestClient(TestServer(app)):
                async def tick():
                    advance.set()
                    for _ in range(100):
                        if not advance.is_set():break
                        await real_sleep(.01)
                    await real_sleep(.04)
                await tick()
                adopted=db.execute("SELECT * FROM cloud_auto WHERE uid=?",(uid,)).fetchone()
                assert adopted and adopted['node']==204 and adopted['traffic_only'] and adopted['stopped']==now and not writes
                clock.now=now+1799
                await tick()
                assert not writes
                clock.now=now+1800
                await tick()
                assert not writes and db.execute("SELECT note FROM cloud_auto WHERE uid=?",(uid,)).fetchone()[0]=='等待退解析'
                state['dns']=False
                await tick()
                assert writes==['DeleteInstance']
                await tick()
                assert writes==['DeleteInstance','ReleaseEipAddress']
                await tick()
                assert db.execute("SELECT phase FROM nodes WHERE id=204").fetchone()[0]=='retired'
                assert db.execute("SELECT phase FROM nodes WHERE id=205").fetchone()[0]=='waiting'
                assert db.execute("SELECT count(*) FROM cloud_jobs WHERE action='AutoRelease'").fetchone()[0]==1
        finally:db.close()
    print('PASS: existing manual ECS traffic-limit adoption, real 30-minute hold, DNS gate, ECS then verified EIP release')

async def cloud_quota_api_test():
    from base64 import b64encode
    from urllib.parse import quote
    import hmac
    import httpx
    gb=hub.CDT_GB
    rows=[dict(BusinessRegionId=region,Traffic=count*gb) for region,count in
          [('cn-hangzhou',10),('cn-hongkong',1.5),('ap-southeast-1',2),('us-west-1',.5)]]
    assert hub.cdt_overseas_bytes(dict(TrafficDetails=rows))==4*gb
    assert hub.cdt_overseas_bytes(dict(TrafficDetails=[]))==0
    for data in [{},dict(TrafficDetails=[{}]),dict(TrafficDetails=[],NextToken='more'),
                 dict(TrafficDetails=[dict(BusinessRegionId='cn-hongkong',Traffic=-1)])]:
        try:hub.cdt_overseas_bytes(data)
        except hub.web.HTTPBadGateway:pass
        else:raise AssertionError(data)
    requests=[]
    status=200
    async def request(self,method,url,**kw):
        requests.append((method,url))
        if url.startswith('https://sts.'):
            return httpx.Response(200,json=dict(IdentityType='RAMUser',AccountId='123'))
        assert method=='POST' and url.startswith('https://cdt.aliyuncs.com/?')
        query,signature=url.split('?')[1].split('&Signature=')
        assert 'Action=ListCdtInternetTraffic' in query and 'Version=2021-08-13' in query
        signed=b64encode(hmac.digest(b'example-secret&',('POST&%2F&'+quote(query,safe='')).encode(),'sha1')).decode()
        assert signature==quote(signed,safe='')
        return httpx.Response(status,json=dict(TrafficDetails=rows) if status==200 else dict(Code='AccessDenied'))
    with patch.object(httpx.AsyncClient,'request',request):
        assert await hub.aliyun_inventory('example-ak','example-secret',('123','quota',None))==4*gb
        assert len(requests)==2
        try:await hub.aliyun_inventory('example-ak','example-secret',('456','quota',None))
        except hub.web.HTTPForbidden:pass
        else:raise AssertionError('CDT UID check skipped')
        assert len(requests)==3
        status=403
        try:await hub.aliyun_inventory('example-ak','example-secret',('123','quota',None))
        except hub.web.HTTPForbidden as exc:assert 'cdt:ListCdtInternetTraffic' in exc.text
        else:raise AssertionError('CDT authorization error swallowed')
    print('PASS: CDT read-only API, verified UID, mainland separation, zero and malformed responses')

async def cloud_create_guard_test(root):
    root.mkdir()
    legacy=d.connect(root/'pool.sqlite')
    legacy.execute("CREATE TABLE aliyun_accounts(uid TEXT PRIMARY KEY,label TEXT,encrypted TEXT,inventory TEXT,stamp TEXT)")
    legacy.executemany("INSERT INTO aliyun_accounts VALUES(?,?,'unused','[]','')",
                       [('510','z-first'),('500','a-second')])
    legacy.close()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    with patch.object(hub,'ipv4',return_value='1.0.0.1'):
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            res=await client.post('/login',headers=headers,data={'username':'admin','password':'testing'},allow_redirects=False)
            login=dict(headers,Cookie='cdt='+res.cookies['cdt'].value)
            async def page():
                return await (await client.get('/?view=aliyun',headers=login)).text()
            csrf=re.search('name="csrf" value="([0-9a-f]+)"',await page())[1]
            async def cloud(action,**data):
                return await client.post('/aliyun',headers=login,data={**dict(csrf=csrf,uid='123',action=action),**data},allow_redirects=False)
            async def sync(account='123',rows=()):
                with patch.object(hub,'aliyun_inventory',side_effect=[(account,list(rows)),[]]):
                    return await cloud('sync')
            async def preview():
                with patch.object(hub,'aliyun_inventory',return_value={}):
                    form=await (await cloud('launch',vsw='vsw-test',sg='sg-test')).text()
                    return re.search('name="ticket" value="([a-f0-9]+)"',form)[1]
            async def add_json(**changes):
                data=dict(csrf=csrf,uid='123',action='add',label='test',ak='dummykey',secret='demoSecret')
                data.update(changes)
                return await client.post('/aliyun',headers=dict(login,Accept='application/json'),
                                         data=data,allow_redirects=False)
            with patch.object(hub,'aliyun_inventory') as inventory:
                invalid=await add_json(uid='not-a-uid')
                assert invalid.status==400 and 'UID' in (await invalid.json())['message']
                first,second=await asyncio.gather(add_json(),add_json())
                assert sorted([first.status,second.status])==[201,409]
                results={r.status:await r.json() for r in (first,second)}
                assert results[201]=={'saved':True} and 'UID 已接入' in results[409]['message']
                assert 'demoSecret' not in str(results) and 'dummykey' not in str(results)
                inventory.assert_not_called()
            assert (await cloud('save_image',image='m-test')).status==303
            assert not re.search(r'name="shared_bw"[^>]*checked',await page())
            with patch.object(hub,'aliyun_inventory',return_value={}) as wire:
                assert (await cloud('launch',shared_bw='yes')).status==400
                wire.assert_not_called()
                preview_shared=await cloud('launch',vsw='vsw-test',sg='sg-test',shared_bw='yes',public='yes')
                assert preview_shared.status==200 and '500 Mbps 共享带宽' in await preview_shared.text()
                assert wire.await_args.args[2][2]['DryRun']=='true'
            db=d.connect(root/'pool.sqlite')
            try:
                import json
                assert re.findall(r'<tr data-uid="(\d+)"',await page())==['510','500','123']
                assert (await add_json(uid='101',label='a-new')).status==201
                db.execute("UPDATE aliyun_accounts SET stamp='2026-12-31 16:00:00' WHERE uid='500'")
                db.execute('VACUUM')
                assert re.findall(r'<tr data-uid="(\d+)"',await page())==['510','500','123','101']
                print('PASS: Aliyun account addition order survives legacy migration, sync and VACUUM')
                current=int(time.time())
                period=d.month(current)
                reset=(hub.dt.datetime.fromtimestamp(current,d.TZ).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
                       +hub.dt.timedelta(days=32)).replace(day=1).timestamp()
                db.execute('INSERT OR REPLACE INTO settings VALUES(7,?)',(json.dumps([190,190,'02:00','09:00']),))
                db.execute("INSERT INTO cloud_usage VALUES(?,'510','i-small',320000000)",(period,))
                db.execute("INSERT INTO cloud_jobs VALUES('known','101','RunInstances',?,'已创建')",(current,))
                db.execute("INSERT INTO cloud_create_guard VALUES('known','cleared','i-known')")
                db.execute("UPDATE aliyun_accounts SET inventory=? WHERE uid='101'",
                           (json.dumps([['i-known','—','Running','—']]),))
                db.execute("INSERT INTO aliyun_quota VALUES('123',?,? ,NULL,'')",(period,199*hub.CDT_GB))
                assert hub.cloud_probe_blocked(db,period,190)==set()
                ranked=await page()
                assert re.findall(r'<tr data-uid="(\d+)"',ranked)==['101','510','500','123']
                small=ranked.split('<tr data-uid="510">')[1].split('</tr>')[0]
                assert '0.32 GB' in small and 'value="cloudLaunch"' in small and '退解析达标' not in small
                token='b'*64
                digest=hub.hashlib.sha256(token.encode()).hexdigest()
                node_id=db.execute("INSERT INTO nodes(ip,token,cycle,seen,used) VALUES(?,?,?,?,0)",
                                   ('1.0.0.1',digest,period,current)).lastrowid
                db.execute('INSERT INTO cloud_probe VALUES(?,?,?,?)',(node_id,digest,'500','i-probe'))
                db.execute("UPDATE aliyun_accounts SET inventory=? WHERE uid='500'",
                           (json.dumps([['i-probe','—','Running','—']]),))
                res=await client.post('/api/beat',headers=headers,json=dict(
                    token=token,used=191*d.GB,cycle=period,guard195=True,probe_ip='1.0.0.1'))
                assert res.status==200 and (await res.json())['exit_cycle']==period
                assert hub.cloud_probe_blocked(db,period,190)=={'500'}
                ranked=await page()
                assert re.findall(r'<tr data-uid="(\d+)"',ranked)==['101','510','123','500']
                soft=ranked.split('<tr data-uid="500">')[1].split('</tr>')[0]
                assert '191.00 GB' in soft and '>退解析达标</span>' in soft and 'value="cloudLaunch"' not in soft
                db.execute('INSERT OR REPLACE INTO settings VALUES(7,?)',(json.dumps([194,194,'02:00','09:00']),))
                db.execute('DELETE FROM nodes WHERE id=?',(node_id,))
                db.execute("UPDATE aliyun_accounts SET inventory='[]' WHERE uid='500'")
                assert hub.cloud_probe_blocked(db,period,194)=={'500'}
                db.execute("INSERT INTO cloud_auto(uid,note) VALUES('500','已释放')")
                released=(await page()).split('<tr data-uid="500">')[1].split('</tr>')[0]
                assert '已释放' in released and '>当月已使用</span>' in released and 'value="cloudLaunch"' not in released
                with patch.object(hub,'aliyun_inventory') as api:
                    res=await cloud('launch',uid='500',vsw='vsw-test',sg='sg-test')
                    assert res.status==409 and '当月已使用' in await res.text()
                    api.assert_not_called()
                db.execute("UPDATE cloud_usage SET used=? WHERE uid='510'",(194*d.GB-1,))
                assert hub.cloud_probe_blocked(db,period,194)=={'500'}
                db.execute("UPDATE cloud_usage SET used=? WHERE uid='510'",(100*d.GB,))
                db.execute("INSERT INTO cloud_usage VALUES(?,'510','i-later',?)",(period,95*d.GB))
                assert hub.cloud_probe_blocked(db,period,195)=={'500','510'}
                ranked=await page()
                assert re.findall(r'<tr data-uid="(\d+)"',ranked)==['101','123','510','500']
                hard=ranked.split('<tr data-uid="510">')[1].split('</tr>')[0]
                assert '>当月已使用</span>' in hard and 'value="cloudLaunch"' not in hard
                assert hub.cloud_probe_blocked(db,d.month(reset-1),194)=={'500','510'}
                assert hub.cloud_probe_blocked(db,d.month(reset),194)==set()
                db.execute("DELETE FROM aliyun_accounts WHERE uid!='123'")
                db.execute("DELETE FROM cloud_usage WHERE uid IN ('500','510')")
                db.execute("DELETE FROM cloud_probe WHERE node=?",(node_id,))
                db.execute("DELETE FROM cloud_month_exit WHERE uid='500'")
                db.execute("DELETE FROM cloud_auto WHERE uid='500'")
                db.execute("DELETE FROM cloud_jobs WHERE ticket='known'")
                db.execute("DELETE FROM cloud_create_guard WHERE ticket='known'")
                db.execute("DELETE FROM aliyun_quota WHERE uid='123'")
                db.execute("DELETE FROM settings WHERE id=7")
                print('PASS: 0.32 GB stays in standby, 191 GB probe exit latches, 195 GB blocks, Beijing reset, CDT/history ignored')
                cycle=d.month(time.time())
                db.execute("INSERT INTO cloud_usage VALUES(?,'123','isolated-test',320000000)",(cycle,))
                assert '待查询' in await page() and '0.32 GB' in await page() and '200.00 GB' not in await page()
                with patch.object(hub,'aliyun_inventory',return_value=0) as inventory:
                    assert (await cloud('quota')).status==303
                    updated=await page()
                    assert '200.00 GB' not in updated and '0.00 GB' in updated and '0.32 GB' in updated
                    inventory.assert_awaited_once_with('dummykey','demoSecret',('123','quota',None))
                with patch.object(hub,'aliyun_inventory',return_value=25*hub.CDT_GB):
                    assert (await cloud('quota')).status==303
                with patch.object(hub,'aliyun_inventory',side_effect=OSError):
                    assert (await cloud('quota')).status==303
                cached=await page()
                assert '25.00 GB' in cached and '更新失败，保留上次数据' in cached
                assert db.execute("SELECT used FROM cloud_usage WHERE uid='123'").fetchone()[0]==320000000
                db.execute("UPDATE aliyun_quota SET cycle='2000-01' WHERE uid='123'")
                assert '25.00 GB' not in await page() and '待查询' in await page()
                with patch.object(hub,'aliyun_inventory',side_effect=OSError):
                    assert (await cloud('quota')).status==303
                assert '25.00 GB' not in await page() and '查询失败' in await page()
                async def snapshot(ak,secret,operation=None):
                    if operation is None:return '123',[]
                    return {'health':[('cdt','Normal','Normal')],'quota':26*hub.CDT_GB,
                            'balance':dict(available='3.00',cash='3.00',credit=None,currency='USD')}[operation[1]]
                with patch.object(hub,'aliyun_inventory',side_effect=snapshot) as api:
                    response=await cloud('sync')
                    assert response.status==303 and response.headers['Location'].endswith('account_sync=ok')
                    assert {call.args[2][1] for call in api.await_args_list if len(call.args)==3}=={'health','quota','balance'}
                    assert '26.00 GB' in await page() and '>3.00 USD</span>' in await page()

                async def partial_snapshot(ak,secret,operation=None):
                    if operation and operation[1] in ('quota','health'):
                        raise hub.web.HTTPForbidden(text='权限不足')
                    if operation and operation[1]=='balance':return dict(available='4.00',currency='USD')
                    return await snapshot(ak,secret,operation)
                with patch.object(hub,'aliyun_inventory',side_effect=partial_snapshot):
                    response=await cloud('sync')
                    assert response.status==303 and response.headers['Location'].endswith('account_sync=partial')
                    updated=await (await client.get(response.headers['Location'],headers=login)).text()
                    assert '部分查询未成功' in updated and '26.00 GB' in updated and '>4.00 USD</span>' in updated
                    assert db.execute("SELECT state FROM cloud_health WHERE uid='123'").fetchone()[0]=='正常'
                assert db.execute("SELECT used FROM cloud_usage WHERE uid='123'").fetchone()[0]==320000000
                print('PASS: manual account sync refreshes inventory, CDT and money once; unrelated results survive failures')
                db.execute("DELETE FROM cloud_usage WHERE ecs='isolated-test'")
                print('PASS: CDT panel snapshot, failure retention, monthly reset, isolated probe usage')
                old_policy=dict(create=True,monthly=True,timer=True,traffic=True,daily=3,hours=24,delay=30)
                db.execute('INSERT OR REPLACE INTO settings VALUES(32,?)',(json.dumps(old_policy),))
                assert not hub.auto_create_enabled(old_policy)
                before=await page()
                assert not re.search('name="create"[^>]*checked',before)
                assert re.search('name="timer"[^>]*checked',before)
                policy=dict(create='yes',timer='yes',traffic='yes',daily='3',hours='24',delay='30')
                assert (await cloud('policy',**policy)).status==400
                assert (await cloud('policy',**policy,payg_confirmed='yes',shared_bw='yes')).status==303
                assert hub.json.loads(db.execute('SELECT data FROM settings WHERE id=32').fetchone()[0])['shared_bw'] is True
                assert hub.auto_create_enabled(json.loads(db.execute('SELECT data FROM settings WHERE id=32').fetchone()[0]))
                assert re.search('name="create"[^>]*checked',await page())
                policy.update(create='no')
                assert (await cloud('policy',**policy)).status==303
                assert not hub.auto_create_enabled(json.loads(db.execute('SELECT data FROM settings WHERE id=32').fetchone()[0]))
                def state(ticket):
                    return db.execute('SELECT state FROM cloud_create_guard WHERE ticket=?',(ticket,)).fetchone()[0]
                now=int(time.time())
                old='配置专用安全组入站 · 专用安全组规则不完整，请在云端核对 · 请核对资源'
                db.execute("INSERT INTO cloud_jobs VALUES('old','123','RunInstances',?,?)",(now,old))
                assert '任务待核对' in await page()
                assert (await sync(account='456')).status==409
                assert '任务待核对' in await page()
                assert (await sync()).status==303
                assert state('old')=='cleared' and '任务待核对' not in await page()

                expired_by_probe=await preview()
                db.execute('INSERT INTO cloud_month_exit VALUES(?,?)',(cycle,'123'))
                with patch.object(hub,'aliyun_inventory') as api:
                    res=await cloud('execute',ticket=expired_by_probe,confirm='yes')
                    assert res.status==409 and '当月已使用' in await res.text()
                    api.assert_not_called()
                assert db.execute('SELECT 1 FROM cloud_create_guard WHERE ticket=?',(expired_by_probe,)).fetchone() is None
                db.execute("DELETE FROM cloud_month_exit WHERE uid='123'")
                assert (await sync()).status==303
                print('PASS: released and exhausted label, manual launch and existing preview blocked before cloud calls')

                ticket=await preview()
                with patch.object(hub,'aliyun_inventory',side_effect=[('123',[]),hub.web.HTTPConflict(text='pre-submit test')]):
                    assert (await cloud('execute',ticket=ticket,confirm='yes')).status==303
                assert state(ticket)=='prepared'
                assert (await sync(rows=[['i-other','—','Running','small']])).status==303
                assert state(ticket)=='prepared'
                assert (await sync()).status==303 and state(ticket)=='cleared'
                assert '123' not in hub.cloud_probe_blocked(db,d.month(time.time()),190)

                async def unknown(ak,secret,op=None):
                    if not op:return '123',[]
                    op[2]['_before_submit']()
                    raise TimeoutError('lost create response')
                ticket=await preview()
                with patch.object(hub,'aliyun_inventory',side_effect=unknown):
                    assert (await cloud('execute',ticket=ticket,confirm='yes')).status==303
                assert state(ticket)=='sent'
                db.execute('UPDATE cloud_jobs SET created=? WHERE ticket=?',(now-3600,ticket))
                assert (await sync()).status==303 and state(ticket)=='sent'
                assert '任务待核对' in await page()
                retry=await preview()
                with patch.object(hub,'aliyun_inventory') as api:
                    assert (await cloud('execute',ticket=retry,confirm='yes')).status==409
                    api.assert_not_called()
            finally:db.close()
    print('PASS: ECS empty sync clears proven pre-submit only; unknown after timeout stays locked')


async def panel(root):
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    with patch.object(dnspod,'records',return_value={}),patch.object(dnspod,'api',return_value={'RecordId':123}),patch.object(hub,'ipv4',return_value='1.0.0.1'):
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            page=await client.get('/',headers=headers)
            assert page.status==200 and page.headers['Referrer-Policy']=='same-origin'
            for origin in ('null','https://example.org'):
                res=await client.post('/login',headers=dict(headers,Origin=origin),data={'username':'admin','password':'testing'})
                assert res.status==403
            assert (await client.get('/data',headers=headers)).status==401
            res=await client.post('/login',headers=headers,data={'username':'admin','password':'testing'},allow_redirects=False)
            assert res.status==303,res.status
            login=dict(headers,Cookie='cdt='+res.cookies['cdt'].value)
            res=await client.get('/?view=setup',headers=login)
            csrf=re.search('name="csrf" value="([0-9a-f]+)"',await res.text())[1]
            assert (await client.get('/?view=reseller',headers=login)).status==200
            sample=dict(account='demo',upstream_password='secret-test-value')
            assert (await client.post('/reseller',headers=login,data=sample)).status==403
            with patch.object(hub.reseller,'inventory',return_value=[['i-demo','192.0.2.1','运行中']]):
                res=await client.post('/reseller',headers=login,data=dict(sample,csrf=csrf),allow_redirects=False)
                assert res.status==303
                await asyncio.sleep(0.05)
                content=await (await client.get('/?view=reseller',headers=login)).text()
                assert '192.0.2.1' in content and 'secret-test-value' not in content
                assert all(b'secret-test-value' not in p.read_bytes() for p in root.glob('pool.sqlite*'))
            form=dict(zone='example.com',sub='cdn',id='DEMO',key='TEST-SECRET',limit='30',ttl='60')
            assert (await client.post('/settings',headers=login,data=form)).status==403
            form['csrf']=csrf
            invalid=await client.post('/settings',headers=login,data=dict(form,limit='31'),allow_redirects=False)
            assert '名额或 TTL 无效' in await invalid.text()
            res=await client.post('/settings',headers=login,data=form,allow_redirects=False)
            assert res.status==303,res.status
            assert 'TEST-SECRET' not in await (await client.get('/?view=setup',headers=login)).text()
            async def group_post(**values):
                return await client.post('/settings',headers=login,data=dict(csrf=csrf,**values),allow_redirects=False)
            assert (await group_post(target='',sub='hk2',limit=1,ttl=60)).status==303
            assert (await client.get('/dns-log',headers=login)).status==200
            assert (await client.get('/dns-log',headers=headers)).status==401
            assert 'hk2.example.com' in await (await client.get('/?view=setup',headers=login)).text()
            assert '记录重复' in await (await group_post(target='',sub='HK2',limit=1,ttl=60)).text()
            for action in ('pause','resume','pause','delete'):
                assert (await group_post(target='hk2',action=action)).status==303
            html=await (await client.get('/?view=join',headers=login)).text()
            assert hub.NODE_JOIN in html and hub.NODE_JOIN_DIGEST in html
            invite=re.search(r'([0-9a-f]{64}) 0(?![0-9a-f])',html)[1]
            payload=dict(token='b'*64,used=0,net='ok',probe_ip='1.0.0.1')
            assert (await client.post('/api/join',headers=headers,json=payload)).status==403
            assert (await client.post('/api/join',headers=headers,json=dict(payload,invite=invite))).status==200
            assert (await client.post('/api/beat',headers=headers,json=payload)).status==200
            async def timer(value,token=csrf):
                return (await client.post('/shutdown-time',headers=login,data=dict(csrf=token,shutdown_minutes=value),allow_redirects=False)).status
            async def reported():
                return (await (await client.post('/api/beat',headers=headers,json=payload)).json())['shutdown_minutes']
            assert await reported()==30
            for value,status in [('60',303),('4',400),('1441',400)]:
                opts=dict(csrf=csrf,shutdown_minutes='30',offline_minutes=value)
                assert (await client.post('/shutdown-time',headers=login,data=opts,allow_redirects=False)).status==status
            ans=await (await client.post('/api/beat',headers=headers,json=payload)).json()
            assert ans['offline_minutes']==60 and ans['shutdown_minutes']==30
            assert await timer('10','bad')==403
            for value in ('5','120','121','1440'):
                assert await timer(value)==303 and await reported()==int(value)
            for value in ('4','1441','10000','2.5',''):
                assert await timer(value)==400
            assert await reported()==1440
            await client.post('/rotate',headers=login,data=dict(csrf=csrf),allow_redirects=False)
            assert (await client.post('/api/join',headers=headers,json=dict(payload,invite=invite))).status==403
            assert (await client.post('/api/beat',headers=headers,json=payload)).status==200
            data=await (await client.get('/data',headers=login)).json()
            assert (await client.get('/inventory',headers=headers)).status==401
            assert '批量 IP 核对' in await (await client.get('/?view=compare',headers=login)).text()
            assert data['online']==1 and data['rows'][0]['left']==190
            assert data['rows'][0]['expires']!='—'
            assert (data['usable'],data['remaining'])==(1,180)
            sql=d.connect(root/'pool.sqlite')
            try:
                now=int(time.time())
                for i,(net,age,used) in enumerate([('ok',0,35),('bad',0,1),('unknown',0,2),('ok',190,0),('ok',0,185)]):
                    sql.execute("INSERT INTO nodes(ip,token,used,cycle,seen,net) VALUES (?,?,?,?,?,?)",
                                (f'10.0.0.{i}',str(i),used*d.GB,d.month(now),now-age,net))
                summary=await (await client.get('/data?q=none',headers=login)).json()
                assert (summary['usable'],summary['remaining'])==(2,325)
                sql.execute("INSERT INTO nodes(ip,token,used,cycle,phase,archived_at) VALUES ('10.0.0.99','archived',?,?,'retired',?)",(182*d.GB,d.month(now),now))
                after=await (await client.get('/data',headers=login)).json()
                assert after['used']==summary['used']+182 and after['total']==summary['total']
                sql.execute("UPDATE nodes SET seen=? WHERE ip='10.0.0.4'",(now-200,))
                sql.executemany("INSERT INTO nodes(ip,token,used,cycle,seen,net) VALUES (?,?,?,?,?,'ok')",
                                [(f'10.0.0.{i}',str(i),0,d.month(now),now) for i in range(5,51)])
                first=await (await client.get('/data',headers=login)).json()
                last=await (await client.get('/data?page=2',headers=login)).json()
                inventory=await (await client.get('/inventory',headers=login)).json()
                assert len(inventory)==52 and inventory['1.0.0.1'] and not inventory['10.0.0.4']
                assert '10.0.0.99' not in inventory
                assert len(first['rows'])==50 and all(r['online'] for r in first['rows'])
                assert [r['ip'] for r in last['rows']]==['10.0.0.3','10.0.0.4']
                sql.execute("UPDATE nodes SET seen=?,joined=(SELECT joined FROM nodes WHERE ip='1.0.0.1') WHERE ip='10.0.0.4'",(now,))
                first=await (await client.get('/data',headers=login)).json()
                assert first['rows'][0]['ip']=='10.0.0.4'
            finally:
                sql.execute("DELETE FROM nodes WHERE ip LIKE '10.0.0.%'")
                sql.close()
            import uuid
            fake=str(uuid.uuid4())
            command=f'bash <(curl -fLSs https://dl.nyafw.com/download/nyanpass-install.sh) rel_nodeclient "-t {fake} -u https://example.com"'
            opts=dict(csrf=csrf,enabled='on',command=command)
            assert (await client.post('/ny',headers=login,data=dict(opts,command=command+' extra'),allow_redirects=False)).status==200
            assert (await client.post('/ny',headers=login,data=opts,allow_redirects=False)).status==303
            assert fake not in await (await client.get('/?view=ny',headers=login)).text()
            async def beat(status,used=0):
                msg=dict(payload,ny=status,bbr=True,used=used)
                return await (await client.post('/api/beat',headers=headers,json=msg)).json()
            assert 'ny_start' not in await beat('installing')
            assert 'ny_start' not in await beat('ready')
            sql=d.connect(root/'pool.sqlite')
            original=int(time.time())-120
            sql.execute("UPDATE nodes SET ny_until=?",(original+1440*60,))
            assert await timer('45')==303
            assert 2570<=(await beat('running'))['ny_grace']<=2580
            assert await timer('1440')==303
            assert sql.execute("SELECT ny_until FROM nodes").fetchone()[0]==original+1440*60
            sql.execute("UPDATE nodes SET ny_until=?",(int(time.time())-1,))
            assert (await beat('running'))['ny_grace']==0
            assert 'ny_grace' not in await beat('ready')
            sql.execute("UPDATE nodes SET phase='live',rid=123,checked=?",(int(time.time()),))
            assert (await beat('ready'))['ny_start']['token']==fake
            assert 'ny_start' not in await beat('running')
            with patch.object(hub,'ipv4',return_value='1.0.0.2'):
                answer=await beat('ready',85*d.GB)
                assert answer['status']=='换址中' and 'ny_start' not in answer
                assert tuple(sql.execute('SELECT ip,old_ip,used FROM nodes').fetchone())==('1.0.0.2','1.0.0.1',85*d.GB)
            assert 'ny_start' not in await beat('ready',180*d.GB)
            sql.execute("UPDATE nodes SET phase='waiting',rid=NULL,old_ip=NULL")
            assert 'ny_start' not in await beat('running',180*d.GB)
            assert fake not in await (await client.get('/data',headers=login)).text()
            async def timer_row():
                return (await (await client.get('/data',headers=login)).json())['rows'][0]
            item=await timer_row()
            started=sql.execute('SELECT reached_at FROM nodes').fetchone()[0]
            assert item['shutdown_at']==started+1440*60 and item['ny_until']==0
            assert await timer('30')==303
            await beat('running',180*d.GB)
            assert (await timer_row())['shutdown_at']==started+1800
            sql.execute('UPDATE nodes SET reached_at=NULL')
            await beat('running',180*d.GB)
            assert (await timer_row())['shutdown_at'] is None
            payload['net']='bad'
            assert (await beat('ready',180*d.GB))['blocked']
            payload['net']='ok'
            assert (await beat('ready',180*d.GB))['blocked']
            with patch.object(hub,'ipv4',return_value='1.0.0.3'):
                assert not (await beat('ready',180*d.GB))['blocked']
                assert sql.execute('SELECT net FROM nodes').fetchone()[0]=='unknown'
                payload['probe_ip']='1.0.0.3'
                await beat('ready')
                assert tuple(sql.execute('SELECT net,used FROM nodes').fetchone())==('ok',180*d.GB)
            async def configure_limit(n):
                opts=dict(csrf=csrf,shutdown_minutes='30',normal=str(n),quiet=str(n),begin='02:00',end='09:00')
                return (await client.post('/shutdown-time',headers=login,data=opts,allow_redirects=False)).status
            assert await configure_limit(195)==400
            assert await configure_limit(190)==303
            sql.execute("UPDATE nodes SET used=0,reached_at=NULL,net='ok',ip='1.0.0.1',old_ip=NULL")
            payload.update(probe_ip='1.0.0.1',guard195=True,cycle=d.month(time.time()))
            assert 'exit_cycle' not in await beat('ready',189*d.GB)
            item=await timer_row()
            assert (item['left'],item['exit_gb'],item['hard'])==(6,190,195)
            assert (await beat('ready',190*d.GB))['exit_cycle']==payload['cycle']
            assert await configure_limit(194)==303
            assert 'exit_cycle' in await beat('ready',190*d.GB)
            assert (await timer_row())['exited']
            sql.close()
            change=dict(current='testing',new='local-test-credential',confirm='local-test-credential')
            async def submit(h,data):
                return await client.post('/password',headers=h,data=data,allow_redirects=False)
            assert (await submit(headers,change)).status==401
            assert (await submit(login,change)).status==403
            change['csrf']=csrf
            for bad in (dict(current='wrong'),dict(confirm='mismatch'),dict(new='short',confirm='short')):
                result=await submit(login,dict(change,**bad))
                assert result.status==200 and 'role="alert"' in await result.text()
            assert (await submit(login,change)).status==303
            assert (await client.get('/data',headers=login)).status==401
            saved=hub.json.loads((root/'auth.json').read_text())
            assert saved['hash']==hub.password(change['new'],saved['salt'])
            assert change['new'] not in (root/'auth.json').read_text()
            for value,status in [('testing',200),(change['new'],303)]:
                res=await client.post('/login',headers=headers,data=dict(username='admin',password=value),allow_redirects=False)
                assert res.status==status
            assert (await client.post('/api/beat',headers=headers,json=payload)).status==200
    print('PASS: login, settings, enrollment, heartbeat, dashboard, rotation and password change')

def group_usage(root):
    path=root/'carrier.db'
    db=d.connect(path)
    d.init(db)
    hub.init_carrier_usage(db)
    db.execute("INSERT INTO nodes(ip,token,used,cycle,seen,carrier,phase,alias_id) VALUES('a','a',0,'m',10,'电信','live',33)")
    def beat(t,n):
        db.execute('UPDATE nodes SET seen=?,used=?',(t,n*d.GB))
    beat(40,2)
    db.execute("UPDATE nodes SET phase='waiting'")
    beat(70,3)
    db.execute("UPDATE nodes SET phase='live',carrier='联通'")
    beat(100,6)
    db.execute("UPDATE nodes SET cycle='n',used=?,seen=130",(d.GB,))
    db.close()
    db=d.connect(path)
    hub.init_carrier_usage(db)
    assert hub.carrier_usage(db,3639)=={'电信':2,'联通':4,'移动':0}
    assert hub.carrier_usage(db,3640)['电信']==0
    beat(3740,10)
    assert sum(hub.carrier_usage(db,3740).values())==0
    db.close()
    print('PASS: rolling GB, standby, alias, carrier handoff, reset, restart and expiry')

def legacy_lines():
    db=d.connect(':memory:')
    d.init(db)
    now=int(time.time())
    for i in range(1,6):
        db.execute("INSERT INTO nodes(ip,token,used,cycle,seen,net,phase,rid,failures,note) VALUES(?,?,0,?,?,'ok','live',?,7,'线路归属变化，请人工核对')",(str(i),str(i),d.month(now),now,i))
    rows=[dict(Name='cdn',Type='A',RecordId=i,Value=str(i),LineId='0',Line='Default',Status='ENABLE') for i in range(1,6)]
    with patch.object(dnspod,'api',return_value={'RecordList':rows}) as api:
        d.refresh(db,dict(limit=5,sub='cdn'),now)
        assert len(d.pool(db))==5 and all(r['phase']=='live' and not r['failures'] and not r['note'] for r in d.pool(db))
        assert api.call_count==1 and api.call_args.args[1]=='DescribeRecordList'
    db.close()
    print('PASS: five legacy default records recovered without DNS writes')

def carriers():
    db=d.connect(':memory:')
    d.init(db)
    now=int(time.time())
    records={}
    serial=0
    def api(c,action,**args):
        nonlocal serial
        if action=='DescribeRecordList':return {'RecordList':[dict(r,Line='localized') for r in records.values()]}
        if action=='DeleteRecord':
            del records[args['RecordId']]
            return
        assert action=='CreateRecord'
        serial+=1
        records[serial]=dict(RecordId=serial,Name='cdn',Type='A',Line=args['RecordLine'],LineId=args['RecordLineId'],Value=args['Value'],Status='ENABLE')
        return dict(RecordId=serial)
    for i in range(1,36):
        db.execute("INSERT INTO nodes(ip,token,used,cycle,seen,net) VALUES(?,?,?,?,?,'ok')",(str(i),str(i),i,d.month(now),now))
    def check(counts):
        c=dict(lines=dict(zip(d.CARRIERS,counts)),limit=sum(counts),ttl=60,sub='cdn')
        for i in range(3):d.refresh(db,c,now+i)
        active=d.pool(db)
        assert len(active)==sum(counts) and len(records)==sum(counts)+(3 if sum(counts) else 0)
        assert len({r['ip'] for r in active})==len(active)
        for line,n in c['lines'].items():
            group=[r for r in active if r['carrier']==line]
            assert len(group)==n and all(records[r['rid']]['Line']==line for r in group)
            if n:
                owner,=[r for r in group if r['alias_id']]
                rec=records[owner['alias_id']]
                assert rec['Line']=='默认' and rec['Value']==owner['ip']
    with patch.object(dnspod,'api',api):
        for n in (30,10,0):
            for _ in range(2):d.refresh(db,dict(limit=n,sub='cdn',ttl=60),now)
            assert len(records)==len(d.pool(db))==n
            assert all(r['phase']=='live' and r['carrier']=='默认' for r in d.pool(db))
        check([5,3,2])
        owner=next(r for r in d.pool(db) if r['alias_id'])
        db.execute('UPDATE nodes SET reached_at=? WHERE id=?',(now,owner['id']))
        check([5,3,2])
        assert not any(v['Value']==owner['ip'] for v in records.values())
        check([1,1,1])
        check([10,10,10])
        del records[next(r['alias_id'] for r in d.pool(db) if r['alias_id'])]
        check([10,10,10])
        check([0,0,0])
    db.close()
    print('PASS: carrier quotas, default reuse, replacement, repair and drain')

def sk5_failover():
    import sqlite3
    db=sqlite3.connect(':memory:')
    db.row_factory=sqlite3.Row
    db.execute("""CREATE TABLE nodes(id INTEGER PRIMARY KEY,ip,phase,ny,seen,net,cloud_drain,
        cycle,reached_at,used,exit_gb,cloud_gone)""")
    now=1800000000
    cycle=d.month(now)
    def add(i,used=0,ny='running',seen=now,phase='live',drain=0,node_cycle=cycle):
        db.execute("INSERT INTO nodes VALUES(?,?,?,?,?,'ok',?,?,NULL,?,195,NULL)",
                   (i,f'192.0.2.{i}',phase,ny,seen,drain,node_cycle,used*d.GB))
    add(1,20)
    add(2,50)
    add(3,1,ny='ready')
    add(4,2,seen=now-180)
    add(5,3,phase='retired')
    add(6,195)
    add(7,4,drain=1)
    add(8,5)  # Has not polled the SK5 endpoint.
    add(9,6,node_cycle='2020-01')
    polls={(i,f'192.0.2.{i}'):100 for i in (1,2,3,4,5,6,7,9)}
    choose=hub.sk5_next_target
    initial=dict(enabled=True,auto=True,node=0,ip='',rev='initial')
    assert choose(db,initial,polls,now,100,0,False)==initial
    assert choose(db,initial,polls,now,145,0,True)==initial
    assert choose(db,dict(initial,auto=False),polls,now,100,0,True)['node']==0
    active=choose(db,initial,polls,now,100,0,True)
    assert active['node']==1
    assert choose(db,active,{},now,100,80,True)==active
    db.execute('UPDATE nodes SET used=0 WHERE id=2')
    assert choose(db,active,polls,now,101,0,True)==active
    db.execute("UPDATE nodes SET ny='ready' WHERE id=1")
    paused=choose(db,active,polls,now,101,0,True)
    assert paused['node']==0 and paused['until']==now+60 and paused['rev']!=active['rev']
    polls[(2,'192.0.2.2')]=161
    assert choose(db,paused,polls,now+59,160,0,True)==paused
    replacement=choose(db,paused,polls,now+60,161,0,True)
    assert replacement['node']==2 and replacement['rev']!=paused['rev']
    assert choose(db,replacement,polls,now+61,162,0,False)['node']==0
    db.close()
    print('PASS: SK5 read-only NY selection, ineligible peers, sticky target and delayed failover')

async def cloud_account_autosync_test(root):
    from decimal import Decimal
    from types import SimpleNamespace
    root.mkdir()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    start=int(hub.dt.datetime(2027,4,30,19,0,tzinfo=d.TZ).timestamp())
    clock=SimpleNamespace(now=start,monotonic=time.monotonic)
    clock.time=lambda:clock.now
    calls=[]
    block_first=asyncio.Event()
    started_first=asyncio.Event()
    async def inventory(ak,secret,operation=None,proxy=None):
        uid=ak.removeprefix('TESTKEY')
        calls.append((uid,operation[1] if operation else 'inventory',operation[2] if operation else None))
        if operation:
            assert operation[0]==uid
            if operation[1]=='quota':
                if uid=='100':raise hub.web.HTTPForbidden(text='CDT 用量授权不足')
                return 7*hub.CDT_GB
            if operation[1]=='balance':
                if uid=='300':raise hub.web.HTTPForbidden(text='余额授权不足')
                return dict(available='3.20',currency='USD')
            assert operation[1]=='bill'
            if uid=='200' and not block_first.is_set():
                started_first.set()
                await block_first.wait()
            if uid=='100':raise hub.web.HTTPForbidden(text='账单授权不足')
            return dict(hub.cloud_bill_report(),states=[('cdt','Normal','—')],total=Decimal('12.345'),
                        rows=[('internet_traffic','cn-hongkong','GB',Decimal('12.345'))],received=1,matched=1,public=True)
        return uid,[['i-test'+uid,'—','Running','test','']]
    with patch.object(hub,'time',clock),patch.object(hub,'aliyun_inventory',inventory):
        async def login(client):
            result=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
            assert result.status==303
            h=dict(headers,Cookie='cdt='+result.cookies['cdt'].value)
            page=await (await client.get('/?view=aliyun',headers=h)).text()
            csrf=re.search('name="csrf" value="([0-9a-f]+)"',page)[1]
            async def post(action,**kw):
                return await client.post('/aliyun',headers=h,data=dict(csrf=csrf,action=action,**kw),allow_redirects=False)
            return h,post
        def expected(uid,cycle='2027-04'):
            return [(uid,'bill',cycle),(uid,'inventory',None),(uid,'quota',None),(uid,'balance',None)]
        async def done(db,uid,cycle='2027-04'):
            for _ in range(100):
                row=db.execute('SELECT * FROM cloud_account_sync WHERE uid=? AND cycle=?',(uid,cycle)).fetchone()
                if row and row['finished']:return row
                await asyncio.sleep(.01)
            raise AssertionError('monthly sync did not finish')
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            h,post=await login(client)
            db=d.connect(root/'pool.sqlite')
            try:
                for uid in ('200','100','300'):
                    assert (await post('add',uid=uid,label=uid,ak='TESTKEY'+uid,secret='secret-test')).status==303
                assert '自动同步 · 关闭' in await (await client.get('/?view=aliyun',headers=h)).text() and not calls
                assert (await post('monthly_sync',enabled='yes')).status==303
                await asyncio.wait_for(started_first.wait(),1)
                assert (await post('monthly_sync',enabled='yes')).status==303
                assert db.execute('SELECT uid FROM cloud_account_sync').fetchall()[0][0]=='200'
                block_first.set()
                first=await done(db,'200')
                assert first['started']==start and first['bill_error']==first['inventory_error']==first['details_error']==''
                assert calls==expected('200')
                page=await (await client.get('/?view=aliyun',headers=h)).text()
                assert '已尝试 1 / 3' in page and 'i-test200' in page and '查看自动账单' not in page
                assert '7.00 GB' in page and '>3.20 USD</span>' in page
                logs=await (await client.get('/aliyun/logs?tab=task&q=自动同步',headers=h)).json()
                assert logs['total']==1 and logs['rows'][0]['uid']=='200' and logs['rows'][0]['state']=='ok'
                assert hub.json.loads(first['bill'])['total']=='12.345'
                assert (await post('cached_bill',uid='200')).status==400 and len(calls)==4
                clock.now=start+3599
                assert (await post('monthly_sync',enabled='yes')).status==303
                await asyncio.sleep(.03)
                assert len(calls)==4
            finally:db.close()
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            h,post=await login(client)
            db=d.connect(root/'pool.sqlite')
            try:
                await asyncio.sleep(.03)
                assert len(calls)==4  # Restart did not reset the persisted hourly interval.
                db.execute("INSERT INTO aliyun_quota VALUES('100','2027-04',?,'04-30 18:00','')",(2*hub.CDT_GB,))
                db.execute("INSERT INTO aliyun_balance VALUES('300','5.30','USD','2027-04-30 18:00:00')")
                clock.now=start+3600
                assert (await post('monthly_sync',enabled='yes')).status==303
                second=await done(db,'100')
                assert second['started']==start+3600 and second['bill_error']=='账单授权不足' and not second['inventory_error']
                assert calls[-4:]==expected('100')
                assert second['details_error']=='CDT 云端用量：CDT 用量授权不足'
                assert db.execute("SELECT used FROM aliyun_quota WHERE uid='100'").fetchone()[0]==2*hub.CDT_GB
                assert db.execute("SELECT available FROM aliyun_balance WHERE uid='100'").fetchone()[0]=='3.20'
                page=await (await client.get('/?view=aliyun',headers=h)).text()
                assert '账单授权不足' in page and '自动 · 有失败' in page
                logs=await (await client.get('/aliyun/logs?tab=task&q=100',headers=h)).json()
                assert logs['rows'][0]['state']=='partial' and 'CDT 用量授权不足' in logs['rows'][0]['detail']
                clock.now=start+7200
                assert (await post('monthly_sync',enabled='yes')).status==303
                third=await done(db,'300')
                assert third['started']==start+7200 and third['details_error']=='可用额度：余额授权不足'
                assert db.execute("SELECT used FROM aliyun_quota WHERE uid='300'").fetchone()[0]==7*hub.CDT_GB
                assert db.execute("SELECT available FROM aliyun_balance WHERE uid='300'").fetchone()[0]=='5.30'
                clock.now=start+10800
                assert (await post('monthly_sync',enabled='yes')).status==303
                await asyncio.sleep(.03)
                assert len(calls)==12  # An April failure is also an April attempt, not an automatic retry.
                clock.now=int(hub.dt.datetime(2027,5,1,0,0,tzinfo=d.TZ).timestamp())
                assert (await post('monthly_sync',enabled='yes')).status==303
                assert (await done(db,'200','2027-05'))['started']==clock.now
                assert calls[-4:]==expected('200','2027-05')
                assert (await post('monthly_sync')).status==303
                assert '自动同步 · 关闭' in await (await client.get('/?view=aliyun',headers=h)).text()
            finally:db.close()
    print('PASS: hourly one-account sync, one attempt per Beijing month, persisted restart limits, CDT and balance refresh, cached values and isolated errors')

async def sk5_api_follow(root):
    import hashlib,json,httpx
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    root.mkdir()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    app=hub.make_app(root,auth,'a'*64)
    db=d.connect(root/'pool.sqlite')
    def setcfg(key,cfg):
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(cfg)))
    def getcfg(key):
        return json.loads(db.execute('SELECT data FROM settings WHERE id=?',(key,)).fetchone()[0])
    now=int(time.time())
    def seed(id,ip,token,used):
        db.execute("""INSERT INTO nodes(id,ip,token,used,cycle,seen,ny,phase,net)
                      VALUES(?,?,?,?,?,?,'running','live','ok')""",
                   (id,ip,hashlib.sha256(token.encode()).hexdigest(),used*d.GB,d.month(now),now))
    seed(1,'8.8.8.8','a'*64,1)
    seed(2,'9.9.9.9','b'*64,2)
    setcfg(3,dict(enabled=True))
    setcfg(34,dict(enabled=True,auto=True,node=1,ip='8.8.8.8',port=1080,username='testuser',
                   source='1.1.1.1',verifier='$6$initial',rev='initial'))
    setcfg(35,dict(enabled=True,host='8.8.4.4',port=8888,username=''))
    endpoint=next(r.handler for r in app.router.routes() if r.resource.canonical=='/api/sk5')
    async def poll(ip,token,rev=None):
        async def body():return dict(token=token,rev=rev,state='ready')
        return json.loads((await endpoint(SimpleNamespace(remote=ip,json=body))).text)

    probes=[]
    calls=[]
    bad=set()
    slow=set()
    transport_fault=set()
    class Probe:
        def __init__(self,proxy,**kwargs):
            self.address=str(proxy.url)
            probes.append(self.address)
        async def __aenter__(self):return self
        async def __aexit__(self,*exc):pass
        @asynccontextmanager
        async def stream(self,method,url):
            assert method=='GET' and url in ('https://ecs.cn-hongkong.aliyuncs.com/','https://sts.cn-hongkong.aliyuncs.com/')
            if self.address in bad:raise httpx.ProxyError('test unreachable')
            if self.address in slow:await asyncio.sleep(.02)
            yield httpx.Response(400)
    async def inventory(ak,secret,operation=None,proxy=None):
        address=str(proxy.url) if proxy else None
        calls.append(address)
        if address in transport_fault:raise httpx.ConnectError('test transport failure')
        if not operation:return '123',[]
        return {'health':[],'quota':0,'balance':dict(available='0.00',currency='USD')}[operation[1]]

    async with TestClient(TestServer(app)) as client:
        r=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
        assert r.status==303
        user=dict(headers,Cookie='cdt='+r.cookies['cdt'].value)
        page=await (await client.get('/?view=aliyun',headers=user)).text()
        assert '跟随当前 SK5 节点' in page
        csrf=re.search('name="csrf" value="([0-9a-f]+)"',page)[1]
        async def post(path,**kwargs):
            return await client.post(path,headers=user,data=dict(csrf=csrf,**kwargs),allow_redirects=False)
        assert (await post('/aliyun',action='add',uid='123',label='Test',ak='TESTKEY123',secret='cloudsecret123')).status==303
        assert not (await poll('9.9.9.9','b'*64))['enabled']
        assert (await poll('8.8.8.8','a'*64,'initial'))['enabled']
        with patch.object(httpx,'AsyncClient',Probe),patch.object(hub,'aliyun_inventory',inventory):
            assert (await post('/api-egress',action='test',mode='follow')).status==400
            assert (await post('/api-egress',action='test',mode='follow',follow_password='private-example')).status==200
            assert 'follow_secret' not in getcfg(35)
            assert (await post('/api-egress',action='save',mode='follow',follow_password='private-example')).status==200
            stored=getcfg(35)
            assert stored['host']=='8.8.4.4' and stored['port']==8888 and 'private-example' not in json.dumps(stored)
            assert probes==['socks5://8.8.8.8:1080']*2
            assert (await post('/aliyun',action='sync',uid='123')).status==303
            assert calls==['socks5://8.8.8.8:1080']*4
            db.execute("UPDATE nodes SET ny='ready' WHERE id=1")
            assert not (await poll('8.8.8.8','a'*64))['enabled']
            calls.clear()
            assert (await post('/aliyun',action='sync',uid='123')).status==503 and calls==[]
            paused=getcfg(34)
            setcfg(34,dict(paused,until=0))
            replacement=await poll('9.9.9.9','b'*64)
            assert replacement['enabled']
            assert (await post('/aliyun',action='sync',uid='123')).status==503 and calls==[]
            await poll('9.9.9.9','b'*64,replacement['rev'])
            assert (await post('/aliyun',action='sync',uid='123')).status==303
            assert calls==['socks5://9.9.9.9:1080']*4 and getcfg(35)==stored
            setcfg(34,dict(getcfg(34),verifier='$6$changed',rev='changed'))
            await poll('9.9.9.9','b'*64,'changed')
            calls.clear()
            assert (await post('/aliyun',action='sync',uid='123')).status==503 and calls==[]
            assert (await post('/api-egress',action='save',mode='manual',host='8.8.4.4',port='8888')).status==200
            assert (await post('/aliyun',action='sync',uid='123')).status==303
            assert calls==['socks5://8.8.4.4:8888']*4
            # Both authorized nodes may run in pool mode; only a ready and reachable one forwards API traffic.
            assert (await post('/sk5',node='pool',source='1.1.1.1',port='1080',username='testuser')).status==303
            db.execute("UPDATE nodes SET ny='running' WHERE id=1")
            seed(3,'1.0.0.1','c'*64,3)
            db.execute("UPDATE nodes SET ny='ready' WHERE id=3")
            assert not (await poll('1.0.0.1','c'*64))['enabled']
            first=await poll('8.8.8.8','a'*64)
            second=await poll('9.9.9.9','b'*64)
            assert first['enabled'] and second['enabled'] and first['rev']==second['rev']
            await poll('8.8.8.8','a'*64,first['rev'])
            await poll('9.9.9.9','b'*64,second['rev'])
            bad.add('socks5://8.8.8.8:1080')
            r=await post('/api-egress',action='test',mode='follow',follow_password='private-example')
            assert r.status==200 and '#2' in (await r.json())['message']
            assert (await post('/api-egress',action='save',mode='follow',follow_password='private-example')).status==200
            calls.clear()
            bad.clear()
            slow.add('socks5://8.8.8.8:1080')
            preferred=1
            def choose_first(_,targets):
                targets.sort(key=lambda item:item['node']!=preferred)
            clock=SimpleNamespace(offset=0,time=time.time)
            clock.monotonic=lambda:time.monotonic()+clock.offset
            async def refresh_ready():
                await poll('8.8.8.8','a'*64,first['rev'])
                await poll('9.9.9.9','b'*64,second['rev'])
            with patch.object(hub,'time',clock),patch.object(hub.secrets.SystemRandom,'shuffle',choose_first):
                first_route='socks5://8.8.8.8:1080'
                second_route='socks5://9.9.9.9:1080'
                probes.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==303
                assert calls==[first_route]*4 and probes==[first_route]  # Random choice, not fastest or most quota.
                body=await (await client.get('/?view=aliyun',headers=user)).text()
                assert '当前出口' in body and '#1 · 8.8.8.8:1080' in body and '复用 30 分钟' in body
                route=await (await client.get('/api-egress/status',headers=user)).json()
                assert route['egress']=='#1 · 8.8.8.8:1080' and '当前已选' in route['egress_state']
                api_logs=await (await client.get('/aliyun/logs?tab=api&q=选择 SK5 出口',headers=user)).json()
                assert {row['action'] for row in api_logs['rows']}=={'ecs.HTTPS 连通性','sts.HTTPS 连通性'}
                assert api_logs['rows'][0]['egress']=='#1 · 8.8.8.8:1080'
                preferred=2
                clock.offset+=1795
                await refresh_ready()
                calls.clear()
                probes.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==303
                assert calls==[first_route]*4 and not probes
                clock.offset+=10
                preferred=1
                bad.add(first_route)
                await refresh_ready()
                calls.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==303
                assert calls==[second_route]*4 and probes==[first_route,second_route]
                route=await (await client.get('/api-egress/status',headers=user)).json()
                assert route['egress']=='#2 · 9.9.9.9:1080'
                api_logs=await (await client.get('/aliyun/logs?tab=api&q=选择 SK5 出口',headers=user)).json()
                assert any(row['state']=='fail' and row['egress']=='#1 · 8.8.8.8:1080' for row in api_logs['rows'])
                bad.clear()
                clock.offset+=21
                await refresh_ready()
                transport_fault.add(second_route)
                calls.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==502
                assert calls==[second_route]  # No replay after the RPC starts.
                transport_fault.clear()
                preferred=2
                calls.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==303
                assert calls==[first_route]*4  # The failed peer is in cooldown even if shuffled first.
                clock.offset+=21
                db.execute("UPDATE nodes SET ny='ready' WHERE id=1")
                assert not (await poll('8.8.8.8','a'*64,first['rev']))['enabled']
                await poll('9.9.9.9','b'*64,second['rev'])
                calls.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==303
                assert calls==[second_route]*4  # Readiness loss breaks the lease before 30 minutes.
                db.execute("UPDATE nodes SET ny='ready' WHERE id=2")
                assert not (await poll('9.9.9.9','b'*64,second['rev']))['enabled']
                calls.clear()
                assert (await post('/aliyun',action='sync',uid='123')).status==503 and calls==[]
    db.close()
    print('PASS: SK5 random API exit, 30-minute reuse, timed rotation, early failover, no replay or direct fallback')


async def cloud_bandwidth_test(root):
    root.mkdir()
    auth=dict(host='1.1.1.1',salt='test',hash=hub.password('testing','test'))
    app=hub.make_app(root,auth,'a'*64)
    async with TestClient(TestServer(app)) as client:
        db=d.connect(root/'pool.sqlite')
        try:
            from functools import partial
            state={}
            history=[]
            def account(uid):
                return state.setdefault(uid,dict(package=None,eips={},ecs=set(),mode=''))
            def eip(uid,ecs,alloc,ip):
                account(uid)['ecs'].add(ecs)
                account(uid)['eips'][alloc]=dict(AllocationId=alloc,IpAddress=ip,InstanceId=ecs,Status='InUse',
                                                ChargeType='PostPaid',ISP='BGP',InternetChargeType='PayByTraffic')
            async def rpc(uid,service,version,action,**p):
                assert p['RegionId']=='cn-hongkong'
                x=account(uid)
                package=x['package']
                history.append((uid,action,p))
                if action=='DescribeEipAddresses':
                    value=x['eips'].get(p['AllocationId'])
                    return dict(EipAddresses=dict(EipAddress=[value.copy()] if value else []))
                if action=='DescribeCommonBandwidthPackages':
                    rows=[package] if package and (p.get('Name')==package['Name'] or p.get('BandwidthPackageId')==package['BandwidthPackageId']) else []
                    return dict(TotalCount=len(rows),CommonBandwidthPackages=dict(CommonBandwidthPackage=rows))
                if action=='CreateCommonBandwidthPackage':
                    assert package is None and p['Bandwidth']==500 and p['ISP']=='BGP' and p['InternetChargeType']=='PayByTraffic'
                    if x['mode']=='cdt-disabled':
                        raise hub.web.HTTPBadGateway(text='CreateCommonBandwidthPackage · HTTP 400 · OperationFailed.UpgradeCdtServiceFirst · RequestId test')
                    package=dict(BandwidthPackageId='cbwp-'+uid,Name=p['Name'],RegionId='cn-hongkong',Bandwidth='500',
                                 ISP='BGP',InstanceChargeType='PostPaid',InternetChargeType='PayByTraffic',Status='Available',
                                 PublicIpAddresses=dict(PublicIpAddresse=[]))
                    x['package']=package
                    if x['mode']=='lost-create':raise TimeoutError()
                    return dict(BandwidthPackageId=package['BandwidthPackageId'])
                if action=='DescribeInstances':
                    key=hub.json.loads(p['InstanceIds'])[0]
                    assigned=next((value for value in x['eips'].values() if value['InstanceId']==key),{})
                    rows=[dict(InstanceId=key,Status='Running',InstanceChargeType='PostPaid',EipAddress=assigned)] if key in x['ecs'] else []
                    return dict(TotalCount=len(rows),Instances=dict(Instance=rows))
                if action=='ReleaseEipAddress':
                    value=x['eips'][p['AllocationId']]
                    assert not value.get('BandwidthPackageId') and not value['InstanceId']
                    del x['eips'][p['AllocationId']]
                    return {}
                assert p['BandwidthPackageId']==package['BandwidthPackageId']
                members=package['PublicIpAddresses']['PublicIpAddresse']
                if action=='AddCommonBandwidthPackageIp':
                    k=p['IpInstanceId']
                    x['eips'][k]['BandwidthPackageId']=package['BandwidthPackageId']
                    members.append(dict(AllocationId=k,BandwidthPackageIpRelationStatus='BINDED'))
                elif action=='RemoveCommonBandwidthPackageIp':
                    k=p['IpInstanceId']
                    members[:]=[m for m in members if m['AllocationId']!=k]
                    x['eips'][k].pop('BandwidthPackageId',None)
                elif action=='DeleteCommonBandwidthPackage':
                    assert not members and p['Force']=='false'
                    x['package']=None
                else:raise AssertionError(action)
                return {}
            a,b,c=map(lambda u:hub.CloudBandwidth(db,u),('101','102','103'))
            ca,cb,cc=map(lambda u:partial(rpc,u),('101','102','103'))
            eip('101','i-one','eip-one','9.9.9.9')
            eip('101','i-two','eip-two','8.8.4.4')
            eip('102','i-three','eip-three','1.1.1.1')
            eip('103','i-four','eip-four','1.0.0.1')
            try:await a.join_existing(ca,'i-one','9.9.9.8','bad')
            except hub.web.HTTPConflict:pass
            else:raise AssertionError('accepted stale IP')
            assert a.own() is None
            headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
            logon=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
            assert logon.status==303
            user=dict(headers,Cookie='cdt='+logon.cookies['cdt'].value)
            page=await (await client.get('/?view=aliyun',headers=user)).text()
            csrf=re.search('name="csrf" value="([a-f0-9]+)"',page)[1]
            async def post(**parts):
                return await client.post('/aliyun',headers=user,data=dict(csrf=csrf,uid='101',**parts),allow_redirects=False)
            assert (await post(action='add',label='demo',ak='TESTKEY101',secret='secret-test')).status==303
            db.execute("UPDATE aliyun_accounts SET inventory=? WHERE uid='101'",
                       (hub.json.dumps([['i-one','9.9.9.9','Running','small','',True]]),))
            assert '现有 EIP 加入 500M 共享带宽' in await (await client.get('/?view=aliyun',headers=user)).text()
            data=dict(action='join-bandwidth',instance='i-one',ip='9.9.9.9',ticket='1'*32)
            assert (await post(**data)).status==400
            assert (await post(**dict(data,ip='9.9.9.8'),confirm='yes')).status==409
            assert a.own() is None
            async def wire(ak,secret,operation,proxy=None):
                assert ak=='TESTKEY101' and operation[:2]==('101','bandwidth_existing')
                manager,*args=operation[2]
                return await manager.join_existing(ca,*args)
            with patch.object(hub,'aliyun_inventory',wire):
                assert (await post(**data,confirm='yes')).status==303
                for _ in range(50):
                    result=db.execute('SELECT result FROM cloud_jobs WHERE ticket=?',(data['ticket'],)).fetchone()[0]
                    if '已核实完成' in result:break
                    await asyncio.sleep(.01)
                assert 'cbwp-101' in result and '原 IP 不变' in result
                assert (await post(**data,confirm='yes')).status==409
            assert a.tracks('i-one','eip-one','9.9.9.9')
            assert await a.join_existing(ca,'i-one','9.9.9.9','different-ticket')=='cbwp-101'
            assert sum(action=='AddCommonBandwidthPackageIp' for _,action,_ in history)==1
            assert not any(action in ('AllocateEipAddress','RunInstances','AssociateEipAddress') for _,action,_ in history)
            assert await a.join(ca,'i-two','eip-two','8.8.4.4','test2')=='cbwp-101'
            account('102')['mode']='lost-create'
            try:await b.join(cb,'i-three','eip-three','1.1.1.1','test3')
            except TimeoutError:pass
            else:raise AssertionError('lost create result not simulated')
            assert not b.own()['package']
            assert await b.join(cb,'i-three','eip-three','1.1.1.1','test3')=='cbwp-102'
            assert sum(action=='CreateCommonBandwidthPackage' for _,action,_ in history)==2
            remote=account('103')['eips']['eip-four']
            remote['BandwidthPackageId']='cbwp-foreign'
            try:await c.join_existing(cc,'i-four','1.0.0.1','test4')
            except hub.web.HTTPConflict as exc:assert '不接管' in exc.text
            else:raise AssertionError('adopted an unowned bandwidth')
            assert c.own() is None
            remote.pop('BandwidthPackageId')
            account('103')['mode']='cdt-disabled'
            try:await c.join(cc,'i-four','eip-four','1.0.0.1','test4')
            except hub.web.HTTPConflict as exc:assert 'CDT 控制台' in exc.text
            else:raise AssertionError('CDT upgrade requirement accepted')
            assert c.own() is None
            async def clear():return True
            async def blocked():return False
            assert not await a.orphan(ca,'i-one','eip-one','9.9.9.9','remove1',clear)
            account('101')['ecs'].remove('i-one')
            account('101')['eips']['eip-one'].update(Status='Available',InstanceId='')
            assert not await a.orphan(ca,'i-one','eip-one','9.9.9.9','remove1',blocked)
            assert await a.orphan(ca,'i-one','eip-one','9.9.9.9','remove1',clear)
            assert not await a.delete_empty(ca)
            assert account('101')['eips']['eip-two']['BandwidthPackageId']=='cbwp-101'
            account('101')['ecs'].remove('i-two')
            account('101')['eips']['eip-two'].update(Status='Available',InstanceId='')
            assert await a.orphan(ca,'i-two','eip-two','8.8.4.4','remove2',clear)
            members=account('101')['package']['PublicIpAddresses']['PublicIpAddresse']
            members.append(dict(AllocationId='eip-external',BandwidthPackageIpRelationStatus='BINDED'))
            assert not await a.delete_empty(ca)
            members.clear()
            assert await a.delete_empty(ca)
            assert a.own() is None and b.own()['package']=='cbwp-102'
        finally:db.close()
    print('PASS: existing EIP join, unchanged IP, duplicate and foreign-package refusal, bandwidth isolation and safe cleanup')


async def cloud_ip_swap_test(root):
    import httpx
    assert hub.cloud_standard_payg(dict(InstanceChargeType='PostPaid',SpotStrategy='NoSpot')) is True
    assert hub.cloud_standard_payg(dict(InstanceChargeType='PostPaid',SpotStrategy='SpotAsPriceGo')) is False
    assert hub.cloud_standard_payg(dict(InstanceChargeType='PrePaid')) is False
    assert hub.cloud_standard_payg(dict(InstanceChargeType='PostPaid')) is None
    assert hub.cloud_standard_payg(dict(SpotStrategy='NoSpot')) is None
    from types import SimpleNamespace
    from urllib.parse import parse_qs,urlsplit
    root.mkdir()
    now=int(time.time())
    offset=0
    clock=SimpleNamespace(time=time.time,monotonic=lambda:time.monotonic()+offset)
    tick=asyncio.Event()
    asyncio_module=asyncio
    class ClockSleep:
        def __getattr__(self,key):return getattr(asyncio_module,key)
        async def sleep(self,seconds):
            if seconds==617:
                await tick.wait()
                tick.clear()
            else:await asyncio_module.sleep(seconds)
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    uid='123'
    old,new,other='9.9.9.9','1.0.0.1','8.8.4.4'
    machines={}
    eips={}
    for ecs,ip,alloc in [('i-alpha',old,'eip-old'),('i-beta',other,'eip-other')]:
        eip=dict(AllocationId=alloc,IpAddress=ip,InstanceId=ecs,Status='InUse',ChargeType='PostPaid',ISP='BGP',
                 InternetChargeType='PayByTraffic',Bandwidth='200')
        machines[ecs]=dict(InstanceId=ecs,Status='Running',InstanceChargeType='PostPaid',SpotStrategy='NoSpot',
                           EipAddress=dict(eip))
        eips[alloc]=eip
    dns_has_old=True
    mode='normal'
    writes=[]
    async def wire(_,method,url,**kwargs):
        action=kwargs['headers']['x-acs-action']
        params={k:v[0] for k,v in parse_qs(urlsplit(url).query).items()}
        if action=='GetCallerIdentity':
            return httpx.Response(200,json=dict(AccountId=uid,IdentityType='Account'))
        if action=='DescribeInstances':
            ids=hub.json.loads(params['InstanceIds']) if 'InstanceIds' in params else list(machines)
            if mode=='deny' and ids==['i-beta']:return httpx.Response(403,json=dict(Code='Forbidden'))
            rows=[machines[key].copy() for key in ids]
            if mode=='unknown' and ids==['i-beta']:rows[0].pop('SpotStrategy')
            return httpx.Response(200,json=dict(Instances=dict(Instance=rows),TotalCount=len(rows)))
        key=params.get('AllocationId')
        if action=='DescribeEipAddresses':
            return httpx.Response(200,json=dict(EipAddresses=dict(EipAddress=[eips[key]] if key in eips else [])))
        writes.append(action)
        if action=='AllocateEipAddress':
            assert params['Bandwidth']=='200' and params['InternetChargeType']=='PayByTraffic'
            if mode=='lost':raise httpx.ReadTimeout('simulated uncertain allocation')
            eips['eip-new']=dict(AllocationId='eip-new',IpAddress=new,Status='Available',InstanceId='')
            return httpx.Response(200,json=dict(AllocationId='eip-new'))
        if action=='UnassociateEipAddress':
            assert 'eip-new' in eips and key=='eip-old'
            eips[key].update(Status='Available',InstanceId='')
            machines['i-alpha']['EipAddress']={}
        elif action=='AssociateEipAddress':
            assert key=='eip-new' and params['InstanceId']=='i-alpha'
            eips[key].update(Status='InUse',InstanceId='i-alpha')
            machines['i-alpha']['EipAddress']=dict(eips[key])
        elif action=='ReleaseEipAddress':
            assert key=='eip-old' and machines['i-alpha']['EipAddress']['AllocationId']=='eip-new'
            del eips[key]
        else:raise AssertionError('unexpected mutation '+action)
        return httpx.Response(200,json={})

    async def access(client):
        r=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
        user=dict(headers,Cookie='cdt='+r.cookies['cdt'].value)
        async def page():return await (await client.get('/?view=aliyun',headers=user)).text()
        csrf=re.search('name="csrf" value="([a-f0-9]+)"',await page())[1]
        async def post(action,**fields):
            return await client.post('/aliyun',headers=user,data=dict(csrf=csrf,action=action,uid=uid,**fields),allow_redirects=False)
        return post,page
    def snapshot(cfg):
        return {'one':dict(Value=old)} if dns_has_old else {}
    with (patch.object(hub,'time',clock),patch.object(hub,'asyncio',ClockSleep()),
          patch.object(hub,'CLOUD_SWAP_INTERVAL',617),patch.object(d,'snapshot',side_effect=snapshot),
          patch.object(d,'refresh'),patch.object(httpx.AsyncClient,'request',new=wire)):
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
            db=d.connect(root/'pool.sqlite')
            try:
                post,page=await access(client)
                assert '公网 IP 管理' in await page() and '自动换 IP · 已关闭' in await page()
                assert (await post('add',label='demo',ak='TESTKEY123',secret='secret-test')).status==303
                db.execute('INSERT INTO settings VALUES(2,?)',(hub.json.dumps(dict(sub='test',zone='example.com',limit=0)),))
                soon=hub.dt.datetime.fromtimestamp(now+3600,hub.dt.timezone.utc).isoformat()
                inv=[['i-alpha',old,'Running','small'],['i-beta',other,'Running','small',soon,None]]
                db.execute('UPDATE aliyun_accounts SET inventory=? WHERE uid=?',(hub.json.dumps(inv),uid))
                for node,ecs,ip in [(71,'i-alpha',old),(72,'i-beta',other)]:
                    token=hub.hashlib.sha256((str(node%10)*64).encode()).hexdigest()
                    db.execute("""INSERT INTO nodes(id,ip,token,joined,seen,used,cycle,net,ny,exit_gb,cloud_kind)
                        VALUES(?,?,?,?,?,?,?,'bad','ready',190,'payg')""",(node,ip,token,now-600,now,12*d.GB,d.month(now)))
                    db.execute('INSERT INTO cloud_probe VALUES(?,?,?,?)',(node,token,uid,ecs))
                offset=100
                tick.set()
                await asyncio.sleep(.04)
                assert not db.execute('SELECT 1 FROM cloud_ip_changes').fetchone()
                assert (await post('swap-policy',enabled='yes')).status==400
                assert (await post('swap-policy',enabled='yes',confirm='yes')).status==303
                assert '云端计划释放剩余不超过 24 小时' in await page() and '待自动核实' in await page()

                async def done(ecs,state):
                    for _ in range(130):
                        event=db.execute("SELECT * FROM cloud_ip_changes WHERE ecs=? ORDER BY rowid DESC LIMIT 1",(ecs,)).fetchone()
                        if event and event['state']==state:return event
                        await asyncio.sleep(.01)
                    raise AssertionError((ecs,state,dict(event) if event else None))

                tick.set()
                blocked=await done('i-alpha','rejected')
                assert '退出解析' in blocked['detail'] and not writes, (dict(blocked),writes)
                assert (await post('swap-unlock',ticket=blocked['ticket'],confirm='yes')).status==303
                dns_has_old=False
                tick.set()
                finished=await done('i-alpha','done')
                assert finished['new']==new and finished['mode']=='auto' and finished['egress']=='直连'
                cache=hub.json.loads(db.execute('SELECT inventory FROM aliyun_accounts').fetchone()[0])
                assert cache[0][1]==new and cache[0][5] is True
                assert writes==['AllocateEipAddress','UnassociateEipAddress','AssociateEipAddress','ReleaseEipAddress']
                assert db.execute("SELECT count(*) FROM cloud_ip_changes WHERE ecs='i-beta'").fetchone()[0]==0
                assert 'eip-old' not in eips and 'i-alpha' in machines
                real_ip=hub.ipv4
                with patch.object(hub,'ipv4',side_effect=lambda ip:new if ip=='127.0.0.1' else real_ip(ip)):
                    heartbeat=await client.post('/api/beat',headers=headers,json=dict(
                        token='1'*64,net='ok',ny='ready',guard195=True,probe_ip=new,used=13*d.GB,cycle=d.month(now)))
                    assert heartbeat.status==200,await heartbeat.text()
                row=db.execute('SELECT ip,used,phase,cloud_drain FROM nodes WHERE id=71').fetchone()
                assert tuple(row)==(new,13*d.GB,'waiting',0)
                assert db.execute('SELECT ecs FROM cloud_probe WHERE node=71').fetchone()[0]=='i-alpha'

                latest=hub.json.loads(db.execute('SELECT inventory FROM aliyun_accounts').fetchone()[0])
                latest[1][4]=''
                db.execute('UPDATE aliyun_accounts SET inventory=?',(hub.json.dumps(latest),))
                mode='unknown'
                tick.set()
                skipped=await done('i-beta','skipped')
                assert '云端未返回' in skipped['detail'] and skipped['new']==''
                assert writes.count('AllocateEipAddress')==1
                assert '云端核实未通过，稍后自动复查' in await page()
                tick.set()
                await asyncio.sleep(.05)
                assert db.execute("SELECT count(*) FROM cloud_ip_changes WHERE ecs='i-beta'").fetchone()[0]==1
                db.execute('UPDATE cloud_ip_changes SET started=? WHERE ticket=?',(now-hub.CLOUD_SWAP_BILLING_RETRY-1,skipped['ticket']))
                mode='deny'
                tick.set()
                denied=await done('i-beta','rejected')
                assert '403' in denied['detail'] and '403 已暂停' in await page()
                assert db.execute('SELECT data FROM settings WHERE id=37').fetchone()[0]=='false'
                assert (await post('swap-unlock',ticket=denied['ticket'],confirm='yes')).status==303

                mode='lost'
                params=dict(instance='i-beta',ip=other,verify='i-beta',confirm='yes')
                assert (await post('swap',ticket='a'*32,**params)).status==303
                pending=await done('i-beta','verify')
                assert pending['mode']=='manual' and pending['egress']=='直连'
                assert (await post('swap',ticket='b'*32,**params)).status==409
                assert (await post('swap-unlock',ticket=pending['ticket'],confirm='yes')).status==409
                assert writes.count('AllocateEipAddress')==2
                assert '勿重复提交' in await page()
            finally:db.close()
        async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as restarted:
            post,_=await access(restarted)
            assert (await post('swap',ticket='c'*32,**params)).status==409
    print('PASS: Aliyun EIP swap automatic billing checks, cooldown without EIP writes, DNS/expiry gates, preserved usage and 403/unknown locks')


async def cloud_logs_test(root):
    import httpx
    root.mkdir()
    auth=dict(host='1.1.1.1',salt='demo',hash=hub.password('testing','demo'))
    headers={'Host':'1.1.1.1:8787','Origin':'https://1.1.1.1:8787'}
    started=asyncio.Event()
    unblock=asyncio.Event()
    fail_balance=False
    async def wire(_,method,url,**kwargs):
        signed=kwargs.get('headers',{})
        action=signed.get('x-acs-action')
        if action=='GetCallerIdentity':
            assert 'TESTKEY123' in signed['Authorization']
            return httpx.Response(200,json=dict(AccountId='123',IdentityType='Account'))
        if action=='DescribeInstances':
            return httpx.Response(200,json=dict(TotalCount=0,Instances=dict(Instance=[])))
        if action=='QueryAccountBalance':
            started.set()
            await unblock.wait()
            if fail_balance:return httpx.Response(403,json=dict(Code='NotAuthorized',RequestId='BILL-123',Message='private-payload'))
            return httpx.Response(200,json=dict(Success=True,Data=dict(AvailableAmount='6.00',Currency='USD')))
        if action is None and 'ListCdtInternetTraffic' in url:
            assert 'Signature=' in url
            return httpx.Response(200,json=dict(TrafficDetails=[]))
        return httpx.Response(200,json=dict(Success=True,Data=dict(InstanceList=[])))
    async with TestClient(TestServer(hub.make_app(root,auth,'a'*64))) as client:
        for path in ('/aliyun/logs','/api-egress/status'):
            assert (await client.get(path,headers=headers)).status==401
        r=await client.post('/login',headers=headers,data=dict(username='admin',password='testing'),allow_redirects=False)
        user=dict(headers,Cookie='cdt='+r.cookies['cdt'].value)
        page=await (await client.get('/?view=aliyun',headers=user)).text()
        csrf=re.search('name="csrf" value="([a-f0-9]+)"',page)[1]
        async def post(action,**kwargs):
            return await client.post('/aliyun',headers=user,data=dict(csrf=csrf,action=action,uid='123',**kwargs),allow_redirects=False)
        async def logs(query):
            res=await client.get('/aliyun/logs?'+query,headers=user)
            assert res.status==200,await res.text()
            return await res.json()
        assert (await post('add',label='demo',ak='TESTKEY123',secret='secret-test')).status==303
        with patch.object(httpx.AsyncClient,'request',new=wire):
            syncing=asyncio.create_task(post('sync'))
            await asyncio.wait_for(started.wait(),2)
            busy=await logs('tab=api&q=QueryAccountBalance')
            assert busy['rows'][0]['state']=='busy'
            unblock.set()
            assert (await syncing).status==303
            tasks=await logs('tab=task&q=立即同步')
            assert tasks['total']==1 and tasks['rows'][0]['egress']=='直连' and tasks['rows'][0]['state']=='ok'
            api=await logs('tab=api&q=123')
            assert {'sts.GetCallerIdentity','ecs.DescribeInstances','cdt.ListCdtInternetTraffic','business.QueryAccountBalance'}<={
                row['action'] for row in api['rows']}
            assert all(row['egress']=='直连' and row['source']=='立即同步' for row in api['rows'])
            fail_balance=True
            assert (await post('balance')).status==403
            failed=await logs('tab=api&q=BILL-123')
            assert failed['total']==1 and failed['rows'][0]['state']=='fail'
            assert 'HTTP 403' in failed['rows'][0]['detail'] and 'NotAuthorized' in failed['rows'][0]['detail']
            encoded=hub.json.dumps([api,failed,tasks])
            assert not any(value in encoded for value in ('secret-test','TESTKEY123','private-payload','Authorization','Signature='))
            proxy=await client.post('/api-egress',headers=user,
                data=dict(csrf=csrf,action='save',mode='manual',host='8.8.4.4',port='1080'))
            assert proxy.status==200
            for _ in range(4):assert (await post('quota')).status==303
            moved=await logs('tab=api&q=8.8.4.4%3A1080')
            assert moved['total']==8 and all(row['egress']=='8.8.4.4:1080' for row in moved['rows'])
            old=await logs('tab=api&q=直连')
            assert any(row['source']=='立即同步' and row['egress']=='直连' for row in old['rows'])
            later=await logs('tab=api&page=2')
            assert later['page']==2 and 1<=len(later['rows'])<=12 and later['total']>12
    print('PASS: cloud task and request audit, pending and finished status, direct egress, redaction, search and paging')


async def native_release_test():
    import httpx
    from urllib.parse import parse_qs,urlsplit
    now=d.dt.datetime(2028,2,29,1,30,tzinfo=d.dt.timezone.utc)
    assert hub.validate_release_time('2028-02-29T02:00:00Z',now).minute==0
    assert hub.validate_release_time('2031-02-28T01:30:00Z',now).year==2031
    for bad in ('2028-02-29T01:59:00Z','2031-02-28T01:31:00Z'):
        try:hub.validate_release_time(bad,now)
        except hub.web.HTTPBadRequest:pass
        else:assert False,bad
    chosen=d.dt.datetime.now(d.TZ)+d.dt.timedelta(hours=2)
    form=dict(vsw='vsw-test',sg='sg-test',release_at=chosen.strftime('%Y-%m-%dT%H:%M'))
    assert 'AutoReleaseTime' not in hub.cloud_plan(form,'m-test')[1]
    for bad in ('','2026-02-30T12:00','2026-01-01T25:00','2099-01-01T00:00'):
        try:hub.cloud_plan(dict(form,release_enabled='yes',release_at=bad),'m-test')
        except hub.web.HTTPBadRequest:pass
        else:assert False,bad
    _,params=hub.cloud_plan(dict(form,release_enabled='yes'),'m-test')
    utc=chosen.astimezone(d.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:00Z')
    assert params['AutoReleaseTime']==utc
    assert params['InstanceChargeType']=='PostPaid' and params['SpotStrategy']=='NoSpot'
    assert not {'SpotDuration','SpotInterruptionBehavior','SpotPriceLimit'}.intersection(params)
    calls=[]
    async def fake(client,method,url,**kwargs):
        action=kwargs['headers']['x-acs-action']
        if action=='GetCallerIdentity':return httpx.Response(200,json=dict(IdentityType='Account',AccountId='123'))
        if action=='DescribeImages':return httpx.Response(200,json=dict(Images=dict(Image=[dict(ImageId='m-test',Status='Available',Size=2)])))
        assert action=='RunInstances',action
        query=parse_qs(urlsplit(url).query)
        assert '_before_submit' not in query
        assert markers==([2] if query['DryRun']==['false'] else [])
        calls.append(query)
        if query['DryRun']==['true']:return httpx.Response(400,json=dict(Code='DryRunOperation'))
        return httpx.Response(200,json=dict(InstanceIdSets=dict(InstanceIdSet=['i-test'])))
    markers=[]
    with patch.object(httpx.AsyncClient,'request',fake):
        def mark():markers.append(len(calls))
        await hub.aliyun_inventory('mock-key','mock-secret',('123','RunInstances',dict(params,DryRun='true',_before_submit=mark)))
        await hub.aliyun_inventory('mock-key','mock-secret',('123','RunInstances',dict(params,DryRun='false',_before_submit=mark)))
    assert markers==[2]
    assert [c['DryRun'][0] for c in calls]==['true','true','false']
    assert all(c['AutoReleaseTime']==[utc] for c in calls)
    assert all(c['InstanceChargeType']==['PostPaid'] and c['SpotStrategy']==['NoSpot'] for c in calls)
    assert all(not {'SpotDuration','SpotInterruptionBehavior','SpotPriceLimit'}.intersection(c) for c in calls)
    for kind,account,error in [
        ('AssumedRoleUser','123',hub.web.HTTPBadRequest),
        ('Account','456',hub.web.HTTPForbidden),
        ('Account',None,hub.web.HTTPBadGateway),
    ]:
        with patch.object(httpx.AsyncClient,'request',return_value=httpx.Response(200,json=dict(IdentityType=kind,AccountId=account))) as request:
            try:await hub.aliyun_inventory('mock-key','mock-secret',('123','RunInstances',dict(params,DryRun='false')))
            except error:pass
            else:assert False,kind
            request.assert_awaited_once()
            assert request.call_args.kwargs['headers']['x-acs-action']=='GetCallerIdentity'
    print('PASS: ECS on-demand wire payload in preflight and submit; native release UTC and identity checks')


if __name__=='__main__':
    asyncio.run(cloud_quota_api_test())
    asyncio.run(native_release_test())
    sk5_failover()
    legacy_lines()
    carriers()
    with tempfile.TemporaryDirectory() as tmp:
        group_usage(Path(tmp))
        archive(Path(tmp))
        cloud_node_test(Path(tmp))
        node_guard(Path(tmp))
        daily(Path(tmp))
        handoff(Path(tmp))
        priority(Path(tmp))
        migration(Path(tmp))
        multi_dns(Path(tmp))
        fleet(Path(tmp))
        asyncio.run(proxy(Path(tmp)/'proxy'))
        asyncio.run(autosync(Path(tmp)/'auto'))
        overview_test()
        historical_stops_test()
        asyncio.run(month_start_test())
        asyncio.run(change_test())
        asyncio.run(inventory_http())
        asyncio.run(relink_test(Path(tmp)/'relink'))
        asyncio.run(same_ip_restore_test(Path(tmp)/'same-ip-restore'))
        asyncio.run(cloud_traffic_release_test(Path(tmp)/'cloud-traffic-release'))
        asyncio.run(cloud_create_guard_test(Path(tmp)/'cloud-create'))
        asyncio.run(cloud_account_autosync_test(Path(tmp)/'cloud-account-sync'))
        asyncio.run(sk5_api_follow(Path(tmp)/'sk5-api'))
        asyncio.run(cloud_logs_test(Path(tmp)/'cloud-logs'))
        asyncio.run(cloud_ip_swap_test(Path(tmp)/'cloud-ip-swap'))
        asyncio.run(cloud_bandwidth_test(Path(tmp)/'cloud-bandwidth'))
        asyncio.run(panel(Path(tmp)))
