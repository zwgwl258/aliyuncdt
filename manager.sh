#!/bin/bash
set -euo pipefail
umask 077
. /etc/os-release
[[ $ID == debian && $VERSION_ID == 13 && $EUID == 0 && -d /run/systemd/system ]] || { echo '需要 Debian 13 systemd + root'; exit 1; }
app=cdt-manager
for path in /etc/$app.json /var/lib/$app /usr/local/sbin/$app /etc/systemd/system/$app.service; do
    [[ ! -e "$path" ]] || { echo "已存在 $path，拒绝覆盖"; exit 1; }
done
export DEBIAN_FRONTEND=noninteractive
(umask 022; apt-get update && apt-get install -y python3 ca-certificates iproute2 openssl) </dev/null
tmp=$(mktemp /usr/local/sbin/.cdt-XXXXXX)
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<'PY'
#!/usr/bin/python3
import datetime as dt, hashlib, hmac, ipaddress, json, os, re
import subprocess as sp, sys, time, urllib.request as http
from pathlib import Path
from decimal import Decimal

import socket, ssl, threading, secrets
ROOT=Path('/var/lib/cdt-manager')
CFG=Path('/etc/cdt-manager.json')
STATE=ROOT/'state.json'
def load(path):
    return json.loads(path.read_text())

def readmsg(conn):
    with conn.makefile('rb') as f:
        line=f.readline(1025)
    if len(line)>1024 or not line.endswith(b'\n'):
        raise ValueError('message')
    return json.loads(line)

def sendmsg(conn,obj):
    conn.sendall(json.dumps(obj).encode()+b'\n')

def public(ip):
    addr=ipaddress.IPv4Address(ip)
    if not addr.is_global or addr.is_multicast:
        raise ValueError('需要独立公网 IPv4')
    return str(addr)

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
        save(c['state'],s)
        s['rid']=api(c,'CreateRecord',SubDomain=c['sub'],RecordType='A',
                     RecordLine='默认',RecordLineId='0',Value=c['ip'],TTL=c['ttl'])['RecordId']
        s['pending']=False
        save(c['state'],s)
        check=matches(c)
        if len(check)!=1 or check[0]['RecordId']!=s['rid'] or check[0].get('Status','').upper()!='ENABLE':
            raise RuntimeError('新增记录尚未确认')
    return '已退出' if leave else '已加入'


import socketserver
lock=threading.Lock()
slots=threading.BoundedSemaphore(32)
def hb(i):return ROOT/f'{i}.heartbeat'
def dns(i):return ROOT/f'{i}.dns'
def read_or(path,default):
    return load(path) if path.exists() else default

def setup():
    fields=sys.stdin.readline().split()
    if len(fields) not in (5,6):
        sys.exit('管理端IPv4 主域名 主机记录 SecretId SecretKey [TTL]')
    host,zone,sub,sid,key=fields[:5]
    zone=zone.lower().rstrip('.')
    sub=sub.lower()
    name=zone if sub=='@' else sub+'.'+zone
    if '.' not in zone or len(name)>253 or not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',x) for x in name.split('.')):
        sys.exit('域名格式错误')
    c=dict(host=public(host),zone=zone,sub=sub,id=sid,key=key,ttl=int(fields[5]) if len(fields)==6 else 60,
           tokens=[secrets.token_hex(32) for _ in range(10)])
    if not 1<=c['ttl']<=604800:
        sys.exit('TTL 无效')
    matches(dict(c,ip=''))
    ROOT.mkdir(mode=0o700)
    sp.run(['openssl','req','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:prime256v1','-nodes','-days','3650',
            '-subj','/CN=cdt-manager','-keyout',str(ROOT/'key.pem'),'-out',str(ROOT/'cert.pem')],check=True)
    save(CFG,c)

def commands(c):
    der=ssl.PEM_cert_to_DER_cert((ROOT/'cert.pem').read_text())
    pin=hashlib.sha256(der).hexdigest()
    print('以下为私密安装命令，每台使用不同编号，末尾 0 改为本月已用 GB。')
    for i,token in enumerate(c['tokens'],1):
        print(f'# 节点 {i:02d}')
        print(f"""(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/40397a427035a80f4e00eac7a1acb2c75995c2c2/node.sh && echo "50bbfc528bfe2117de06027b59a8a4ac1c3648df76435bd25d0e2a4a8b8942b9  $f" | sha256sum -c - && bash "$f") <<< '{c["host"]} {pin} {token} 0'""")

def receive(c,ip,msg):
    public(ip)
    token=msg['token']
    i=next((j for j,k in enumerate(c['tokens'],1) if hmac.compare_digest(k,token)),None)
    if not i:return dict(ok=False)
    used=msg['used']
    if used is not None and (type(used)!=int or used<0 or used>10**18):
        return dict(ok=False)
    with lock:
        for j in range(1,11):
            row=read_or(hb(j),None)
            if row and ((j==i)!=(row['ip']==ip)):
                return dict(ok=False)
        if used is not None:
            save(hb(i),dict(ip=ip,used=used,seen=int(time.time())))
    state=read_or(dns(i),{})
    stale=state and time.time()-state.get('checked',time.time())>150
    return dict(ok=True,ip=ip,status=state.get('status','等待巡检'),failed=state.get('errors',0)>=3 or bool(stale))

class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(5)
            with self.server.ctx.wrap_socket(self.request,server_side=True) as conn:
                sendmsg(conn,receive(self.server.cfg,self.client_address[0],readmsg(conn)))
        except (OSError,TypeError,ValueError,KeyError,IndexError):
            pass

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=True
    def process_request(self,req,addr):
        if not slots.acquire(False):
            self.shutdown_request(req)
            return
        super().process_request(req,addr)
    def process_request_thread(self,req,addr):
        try:super().process_request_thread(req,addr)
        finally:slots.release()

def leave_now(row,now):
    return row['used']>=180*GB or now-row['seen']>=180

def patrol(c,i):
    state=read_or(dns(i),{})
    last=None
    next_check=0
    while True:
        row=read_or(hb(i),None)
        if row:
            leave=leave_now(row,time.time())
            if last!=leave or time.monotonic()>=next_check:
                if last!=leave:state['errors']=0
                last=leave
                try:
                    state['status']=sync(dict(c,ip=row['ip'],state=dns(i)),state,leave)
                    state['errors']=0
                except Exception as e:
                    state['errors']+=1
                    state['status']='DNS异常 '+str(e)
                state['checked']=int(time.time())
                save(dns(i),state)
                print(i,row['ip'],state['status'])
                next_check=time.monotonic()+(15 if state['errors'] else 60)
        time.sleep(2)

def run(c):
    with Server(('0.0.0.0',8443),Handler) as srv:
        srv.cfg=c
        srv.ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv.ctx.load_cert_chain(ROOT/'cert.pem',ROOT/'key.pem')
        workers=[threading.Thread(target=patrol,args=(c,i),daemon=True) for i in range(1,11)]
        for w in workers:w.start()
        srv.timeout=2
        while all(w.is_alive() for w in workers):srv.handle_request()
        raise RuntimeError('巡检线程退出')

if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:]==['setup']:setup()
    elif sys.argv[1:]==['run']:run(load(CFG))
    elif sys.argv[1:]==['commands']:commands(load(CFG))
    else:
        for i in range(1,11):
            row=read_or(hb(i),None)
            if row:
                print(i,row['ip'],round(row['used']/GB,4),'GB',int(time.time())-row['seen'],'秒前',read_or(dns(i),{}).get('status','待同步'))
            else:print(i,'未注册')
PY
/usr/bin/python3 "$tmp" setup
chmod 700 "$tmp"
mv -T "$tmp" /usr/local/sbin/$app
cat > /etc/systemd/system/$app.service <<UNIT
[Unit]
Description=CDT manager
After=network.target time-sync.target
[Service]
ExecStart=/usr/bin/python3 -u /usr/local/sbin/$app run
Restart=always
RestartSec=3
UMask=0077
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/$app
[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/$app.service
systemctl daemon-reload
systemctl enable --now "$app"
sleep 2
systemctl is-active --quiet "$app" || { journalctl -u "$app" -n 10; exit 1; }
/usr/local/sbin/$app commands
