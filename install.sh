#!/bin/bash
set -eu
. /etc/os-release
[[ $ID == debian && $VERSION_ID == 13 && $EUID == 0 && -d /run/systemd/system ]] || { echo '请在 Debian 13 systemd 上以 root 运行'; exit 1; }
umask 077
case "$#:${1-}" in
    0:) ;;
    1:--auto) export DEBIAN_FRONTEND=noninteractive ;;
    *) echo '用法：bash install.sh [--auto]' >&2; exit 2 ;;
esac
if [[ -e /etc/cdt-node.json || -e /var/lib/cdt-node/state.json || -e /etc/systemd/system/cdt-node.service ]]; then
  echo '已安装或存在旧状态，拒绝覆盖。查看：systemctl status cdt-node'; exit 1
fi
if ! command -v python3 >/dev/null || ! command -v ip >/dev/null || [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
  (umask 022; apt-get update; apt-get install -y python3 iproute2 ca-certificates) </dev/null
fi
install -d -m 700 /var/lib/cdt-node
tmp=$(mktemp /usr/local/sbin/.cdt-node.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<'PY'
#!/usr/bin/python3
import datetime as dt, getpass, hashlib, hmac, ipaddress, json, os, re, signal
import subprocess as sp, sys, time, urllib.request as http
from pathlib import Path
from decimal import Decimal

CFG=Path('/etc/cdt-node.json')
STATE=Path('/var/lib/cdt-node/state.json')
GB=10**9
TZ=dt.timezone(dt.timedelta(hours=8))
def month(t):
    return dt.datetime.fromtimestamp(t,TZ).strftime('%Y-%m')

def save(path,data):
    tmp=path.with_suffix('.new')
    with tmp.open('w') as f:
        json.dump(data,f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)

def api(c,action,**args):
    host='dnspod.tencentcloudapi.com'
    stamp=str(int(time.time()))
    day=time.strftime('%Y-%m-%d',time.gmtime(int(stamp)))
    scope=day+'/dnspod/tc3_request'
    body=json.dumps(dict(Domain=c['zone'],**args)).encode()
    sha=lambda b: hashlib.sha256(b).hexdigest()
    ct='application/json; charset=utf-8'
    signed='content-type;host'
    canonical=f'POST\n/\n\ncontent-type:{ct}\nhost:{host}\n\n{signed}\n{sha(body)}'
    alg='TC3-HMAC-SHA256'
    msg=f'{alg}\n{stamp}\n{scope}\n{sha(canonical.encode())}'
    key=('TC3'+c['key']).encode()
    for part in (day,'dnspod','tc3_request',msg):
        key=hmac.digest(key,part.encode(),'sha256')
    auth=f"{alg} Credential={c['id']}/{scope}, SignedHeaders={signed}, Signature={key.hex()}"
    req=http.Request('https://'+host+'/',body,{'Content-Type':ct,'Authorization':auth,
        'X-TC-Timestamp':stamp,'X-TC-Action':action,'X-TC-Version':'2021-03-23'})
    with http.urlopen(req,timeout=5) as res:
        out=json.load(res)['Response']
    if 'Error' in out:
        code=out['Error']['Code']
        if action=='DescribeRecordList' and code=='ResourceNotFound.NoDataOfRecord':
            return {'RecordList':[]}
        raise RuntimeError(action+' '+code+' '+out.get('RequestId',''))
    return out

def matches(c):
    rows=api(c,'DescribeRecordList',SubDomain=c['sub'],RecordType='A',RecordLineId='0',Limit=3000)['RecordList']
    if len(rows)>=3000:
        raise RuntimeError('记录过多，停止操作')
    return [r for r in rows if r['Name'].lower()==c['sub'] and r['Type']=='A'
            and r['Value']==c['ip'] and str(r['LineId'])=='0']

def sync(c,s,leave):
    rows=matches(c)
    if len(rows)>1:
        raise RuntimeError('同 IP 重复记录，请人工处理')
    if rows:
        r=rows[0]
        if s.get('rid') != r['RecordId'] and not s.get('pending'):
            raise RuntimeError('记录 ID 已变，拒绝操作')
        s['rid']=r['RecordId']
        s['pending']=False
        if leave:
            api(c,'DeleteRecord',RecordId=s['rid'])
            if matches(c):
                raise RuntimeError('删除后仍查到本机记录')
            s['rid']=None
        elif r.get('Status') not in ('ENABLE','enable'):
            raise RuntimeError('记录未启用')
    elif not leave:
        s['pending']=True
        save(STATE,s)
        s['rid']=api(c,'CreateRecord',SubDomain=c['sub'],RecordType='A',
                     RecordLine='默认',RecordLineId='0',Value=c['ip'],TTL=c['ttl'])['RecordId']
        s['pending']=False
        check=matches(c)
        if len(check)!=1 or check[0]['RecordId']!=s['rid'] or check[0].get('Status','').upper()!='ENABLE':
            raise RuntimeError('新增记录尚未确认')
    return '已退出' if leave else '已加入'

def sample(c):
    p=Path('/sys/class/net')/c['dev']
    return (Path('/proc/sys/kernel/random/boot_id').read_text().strip()+':'+(p/'ifindex').read_text().strip(),
            int((p/'statistics/tx_bytes').read_text()))

def update(s,now,boot,tx):
    if month(now)>s['month']:
        s.update(month=month(now),used=0,start=None)
    delta=tx-s['tx'] if boot==s['boot'] and tx>=s['tx'] else tx
    s.update(used=s['used']+delta,tx=tx,boot=boot,at=now)
    if s['used']>=180*GB and s['start'] is None:
        s['start']=now

def due(s,now):
    return s['used']>=190*GB or (s['start'] is not None and now>=s['start']+900)

def setup():
    auto=sys.argv[2:]==['--auto']
    if auto:
        fields=sys.stdin.readline().split()
        if not 4<=len(fields)<=6:
            sys.exit('需要：主域名 主机记录 SecretId SecretKey [本月已用GB] [TTL秒]')
        zone,sub,sid,secret=fields[:4]
        try:
            used=int(Decimal(fields[4] if len(fields)>4 else '0')*GB)
            ttl=int(fields[5]) if len(fields)>5 else 60
        except (ValueError,ArithmeticError):
            sys.exit('请检查已用流量和 TTL')
    else:
        zone=input('DNSPod 托管主域名（如 example.com）：')
        sub=input('主机记录（如 cdn，根域填 @）：')
    zone=zone.strip().lower().rstrip('.')
    sub=sub.strip().lower()
    name=zone if sub=='@' else sub+'.'+zone
    if '.' not in zone or len(name)>253 or not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in name.split('.')):
        sys.exit('域名格式错误，请用 ASCII 域名')
    dev=json.loads(sp.check_output(['ip','-j','route','get','1.1.1.1']))[0]['dev']
    try:
        with http.urlopen('https://api.ipify.org',timeout=5) as f:
            guess=str(ipaddress.IPv4Address(f.read(64).decode().strip()))
    except Exception:
        guess=''
    if auto and not guess:
        sys.exit("公网 IPv4 获取失败，停止安装")
    ip=ipaddress.IPv4Address(guess if auto else input(f'确认本机独占固定公网 IPv4 [{guess}]：').strip() or guess)
    if not ip.is_global or ip.is_multicast:
        sys.exit('需公网单播地址')
    if not auto:
        ttl=int(input('TTL 秒，按套餐最低值填写 [60]：') or 60)
        used=int(Decimal(input('本月已用出网 GB（必填，新机填 0）：'))*GB)
    if not 0<=used<180*GB or not 1<=ttl<=604800:
        sys.exit('只允许未达180GB的节点首次加入，请核对 TTL 和用量')
    if not auto:
        sid=input('腾讯云 SecretId：').strip()
        secret=getpass.getpass('腾讯云 SecretKey：').strip()
    c=dict(zone=zone,sub=sub,ip=str(ip),ttl=ttl,dev=dev,id=sid,key=secret)
    if matches(c):
        sys.exit('已有相同 IP 的默认 A 记录，拒绝接管；请先人工核实')
    print(f'{name} → {ip}，网卡 {dev}，180GB 退解析，190GB 或退出计时15分钟关机。连续3次DNS同步失败也会关机。同月重启可能再次关机。')
    if not auto and input('输入 YES 启用：')!='YES':
        sys.exit('已取消')
    b,x=sample(c)
    t=int(time.time())
    save(CFG,c)
    save(STATE,dict(month=month(t),used=used,tx=x,boot=b,at=t,start=None,dns='待同步'))

class StopNode(BaseException):
    pass

def shutdown(s,reason):
    print('请求关机：',reason,flush=True)
    s['dns']='请求关机：'+reason+'；'+s['dns']
    try:
        save(STATE,s)
    except OSError as e:
        print('关机前保存失败',e)
    while True:
        try:
            sp.run(['/usr/bin/systemctl','--no-block','poweroff'],timeout=5,check=True)
        except (OSError,sp.SubprocessError) as e:
            print('关机请求失败，将重试',e)
        time.sleep(5)

def monitor(c,s):
    failures=0
    next_dns=next_save=0
    last_leave=None
    def poll():
        try:
            update(s,int(time.time()),*sample(c))
        except (OSError,ValueError) as e:
            raise StopNode('流量采样失败 '+str(e))
        if due(s,time.time()):
            raise StopNode('达到190GB或退出满15分钟')

    def tick(*_):
        poll()
        if time.monotonic()>=deadline:
            raise TimeoutError('DNSPod 超时')

    signal.signal(signal.SIGALRM,tick)
    while True:
        poll()
        now=time.monotonic()
        leave=s['start'] is not None
        if leave!=last_leave:
            failures=0
            last_leave=leave
            next_dns=next_save=0
        if now>=next_save:
            save(STATE,s)
            next_save=now+30
        if now>=next_dns:
            deadline=now+12
            signal.setitimer(signal.ITIMER_REAL,1,1)
            try:
                s['dns']=sync(c,s,leave)
                failures=0
            except Exception as e:
                failures+=1
                s['dns']=f'同步失败 {failures}/3: {e}'
            finally:
                signal.setitimer(signal.ITIMER_REAL,0)
            print(s['month'],round(s['used']/GB,4),'GB',s['dns'])
            poll()
            if failures>=3:
                raise StopNode('DNS连续3次未确认')
            save(STATE,s)
            next_dns=time.monotonic()+(15 if failures else 60)
            continue
        time.sleep(1)

def run(c,s):
    try:
        monitor(c,s)
    except (StopNode,OSError) as e:
        shutdown(s,str(e))

if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:]==['setup']:
        setup()
    else:
        c=json.loads(CFG.read_text())
        s=json.loads(STATE.read_text())
        if sys.argv[1:]==['run']:
            run(c,s)
        else:
            print(c['sub'],c['zone'],c['ip'],c['dev'],s['month'],round(s['used']/GB,5),'GB',s['dns'])
            print('采样时间',dt.datetime.fromtimestamp(s['at'],TZ))
            if s['start'] is not None:
                print('最迟关机时间（计划）',dt.datetime.fromtimestamp(s['start']+900,TZ))
PY
if [[ $# == 1 ]]; then
    /usr/bin/python3 "$tmp" setup --auto
else
    /usr/bin/python3 "$tmp" setup </dev/tty
fi
chmod 700 "$tmp"
mv -T "$tmp" /usr/local/sbin/cdt-node
cat > /etc/systemd/system/cdt-node.service <<'UNIT'
[Unit]
Description=CDT TX and DNSPod node
Wants=network-online.target
After=network-online.target time-sync.target
[Service]
ExecStart=/usr/bin/python3 -u /usr/local/sbin/cdt-node run
Restart=always
RestartSec=10
UMask=0077
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/cdt-node
[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/cdt-node.service
systemctl daemon-reload
systemctl enable --now cdt-node.service
sleep 3
/usr/local/sbin/cdt-node
echo '请确认状态为已加入。连续3次同步失败将关机！日志：journalctl -u cdt-node -n 20'
