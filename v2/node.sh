#!/bin/bash
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID == 0 ]] || { echo '需要 root 权限，请使用 sudo bash 运行安装器'; exit 1; }
if [[ -r /etc/os-release ]]; then . /etc/os-release; fi
echo "检测系统：${PRETTY_NAME:-Linux} / $(uname -m)"
if ! command -v systemctl >/dev/null || [[ $(cat /proc/1/comm 2>/dev/null || true) != systemd ]]; then
    echo '需要以 systemd 为 PID 1 的 Linux 主机；未检测到运行中的 systemd，无法托管服务'
    exit 1
fi
if command -v apt-get >/dev/null; then pm=apt-get
elif command -v dnf >/dev/null; then pm=dnf
elif command -v yum >/dev/null; then pm=yum
else echo '未找到支持的包管理器：apt-get / dnf / yum'; exit 1
fi
app=cdt-node
for path in /etc/$app.json /var/lib/$app /usr/local/sbin/$app /etc/systemd/system/$app.service; do
    [[ ! -e "$path" ]] || { echo "已存在 $path，拒绝覆盖"; exit 1; }
done
install_deps() (
    set -e
    umask 022
    if [[ $pm == apt-get ]]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y python3 ca-certificates iproute2 openssl
    else
        "$pm" install -y python3 ca-certificates iproute openssl
    fi
)
install_deps </dev/null
/usr/bin/python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else "节点需要 /usr/bin/python3 3.8 或更新版本")'
install -d -m 755 /usr/local/sbin
tmp=$(mktemp /usr/local/sbin/.cdt-XXXXXX)
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<'PY'
#!/usr/bin/python3
import datetime as dt, hashlib, hmac, ipaddress, json, os, re
import subprocess as sp, sys, time, urllib.request as http
from pathlib import Path
from decimal import Decimal

import ssl, threading, secrets, http.client
ROOT=Path('/var/lib/cdt-node')
CFG=Path('/etc/cdt-node.json')
STATE=ROOT/'state.json'
def load(path):
    return json.loads(path.read_text())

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


def report(c,used=None,invite=None):
    # Pin the manager certificate before sending registration or heartbeat data.
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname=False
    ctx.verify_mode=ssl.CERT_NONE
    conn=http.client.HTTPSConnection(c['manager'],8787,context=ctx,timeout=8)
    try:
        conn.connect()
        conn.auto_open=0
        fp=hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(fp,c['pin']):
            raise ValueError('管理端证书指纹不匹配')
        data=dict(token=c['token'],used=used)
        if invite:data['invite']=invite
        conn.request('POST','/api/join' if invite else '/api/beat',json.dumps(data),{'Content-Type':'application/json'})
        res=conn.getresponse()
        if res.status!=200:
            raise ValueError('管理端拒绝请求 HTTP '+str(res.status))
        return json.loads(res.read(4096))
    finally:
        conn.close()

def setup():
    fields=sys.stdin.readline().split()
    if len(fields) not in (3,4):
        sys.exit('管理端IPv4 证书指纹 注册口令 [本月已用GB]')
    host,pin,token=fields[:3]
    if not all(re.fullmatch('[0-9a-f]{64}',v) for v in (pin,token)):
        sys.exit('指纹或令牌格式错误')
    used=int(Decimal(fields[3] if len(fields)==4 else '0')*GB)
    if not 0<=used<180*GB:
        sys.exit('首次安装需低于180GB')
    host=public(host)
    dev=json.loads(sp.check_output(['ip','-j','route','get','1.1.1.1']))[0]['dev']
    c=dict(manager=host,pin=pin,token=secrets.token_hex(32),dev=dev)
    ans=report(c,used,token)
    print('管理端确认节点公网地址',ans['ip'],'网卡',dev)
    b,x=sample(c)
    t=int(time.time())
    ROOT.mkdir(mode=0o700)
    save(CFG,c)
    save(STATE,dict(month=month(t),used=used,tx=x,boot=b,at=t,start=None,dns='待同步'))

def heartbeat(c,s,wake,failed,health):
    errors=0
    while True:
        health['tick']=time.monotonic()
        wake.clear()
        used=s['used']
        try:
            ans=report(c,used)
            if ans['failed']:
                s['dns']='管理端已连续3次DNS同步失败'
                failed.set()
                return
            errors=0
            s['dns']=ans['status']
        except Exception as e:
            errors+=1
            s['dns']=f'心跳或DNS异常 {errors}/3: {e}'
        print(s['dns'],round(used/GB,4),'GB')
        if errors>=3:
            failed.set()
            return
        wake.wait(15 if errors else 27+secrets.randbelow(7))

def run(c,s):
    wake=threading.Event()
    failed=threading.Event()
    health={'tick':time.monotonic()}
    thread=None
    next_save=0
    while True:
        try:
            prev=s['start']
            update(s,int(time.time()),*sample(c))
            if due(s,time.time()):
                shutdown(s,'190GB 或退出满15分钟')
            if failed.is_set() or time.monotonic()-health['tick']>90 or (thread and not thread.is_alive()):
                shutdown(s,'管理端或DNS连续异常')
            if time.monotonic()>=next_save or prev!=s['start']:
                save(STATE,s)
                next_save=time.monotonic()+10
            if thread is None:
                thread=threading.Thread(target=heartbeat,args=(c,s,wake,failed,health),daemon=True)
                thread.start()
            elif prev!=s['start']:
                wake.set()
        except (OSError,ValueError) as e:
            shutdown(s,'计数或存储异常 '+str(e))
        time.sleep(1)

if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:]==['setup']:
        setup()
    elif sys.argv[1:]==['run']:
        run(load(CFG),load(STATE))
    else:
        s=load(STATE)
        print(s['month'],round(s['used']/GB,5),'GB',s['dns'])
        if s['start'] is not None:
            print('计划关机时间',dt.datetime.fromtimestamp(s['start']+900,TZ))
PY
/usr/bin/python3 "$tmp" setup
chmod 700 "$tmp"
mv -T "$tmp" /usr/local/sbin/$app
cat > /etc/systemd/system/$app.service <<UNIT
[Unit]
Description=CDT node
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
/usr/local/sbin/$app status
