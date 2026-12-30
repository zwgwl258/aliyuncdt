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
enable_node_swap() (
    local file=/cdtswap unit=/etc/systemd/system/cdtswap.swap free scratch stage size bytes expected fstype
    local new_file=0 new_unit=0
    exec 8>/run/cdt-swap.lock
    flock -n 8 || { echo 'Swap 配置正在执行，请稍后再试'; return 1; }
    if [[ -L $file || -L $unit ]]; then
        echo 'CDT Swap 路径是符号链接，未修改' >&2
        return 1
    fi
    if [[ -e $file ]]; then
        if [[ ! -f $file || $(stat -c '%u:%a' "$file") != 0:600 || $(blkid -p -s TYPE -o value "$file") != swap ]]; then
            echo '已有 /cdtswap 不是预期的 Swap 文件，未覆盖' >&2
            return 1
        fi
        bytes=$(stat -c %s "$file") || return 1
        case $bytes in
            524288000|314572800|209715200|104857600) size=$(( bytes/1048576 )) ;;
            *) echo '已有 /cdtswap 大小不符合 CDT 格式，未修改' >&2; return 1 ;;
        esac
    else
        if [[ -e $unit ]] || systemctl cat cdtswap.swap >/dev/null 2>&1; then
            echo '已有 Swap 服务但找不到对应文件，未覆盖，请核对配置' >&2
            return 1
        fi
        free=$(df -Pk / | awk 'END {print $4}') || return 1
        [[ $free =~ ^[0-9]+$ ]] || return 1
        if (( free >= 800*1024 )); then size=500
        elif (( free >= 600*1024 )); then size=300
        elif (( free >= 500*1024 )); then size=200
        elif (( free >= 400*1024 )); then size=100
        else
            echo '根分区可用空间不足 400 MiB，跳过 Swap'
            return 0
        fi
    fi
    for tool in mkswap swapon; do
        command -v "$tool" >/dev/null || { echo "Swap 缺少 $tool，未修改" >&2; return 1; }
    done
    expected=$(printf '[Unit]\nDescription=CDT node %s MiB swap\n[Swap]\nWhat=/cdtswap\n[Install]\nWantedBy=swap.target' "$size")
    if [[ -e $unit ]]; then
        if [[ ! -f $unit || $(cat "$unit") != "$expected" ]]; then
            echo '已有非 CDT Swap 服务，未覆盖' >&2
            return 1
        fi
    elif systemctl cat cdtswap.swap >/dev/null 2>&1; then
        echo '已有其他来源的 cdtswap.swap，未覆盖' >&2
        return 1
    fi
    if [[ -e $unit ]] && grep -q '^/cdtswap[[:space:]]' /proc/swaps && systemctl is-enabled --quiet cdtswap.swap; then
        echo 'CDT Swap 已启用，未修改'
        return 0
    fi
    if [[ ! -e $file ]]; then
        fstype=$(findmnt -n -o FSTYPE --target /) || return 1
        case $fstype in
            ext2|ext3|ext4|xfs|btrfs) ;;
            *) echo "根分区文件系统 $fstype 不支持当前自动 Swap 文件方案，跳过"; return 0 ;;
        esac
        if [[ $fstype == btrfs ]] && ! command -v btrfs >/dev/null; then
            if [[ $pm == apt-get ]]; then
                apt-get update </dev/null &&
                    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y btrfs-progs </dev/null || return 1
            else
                "$pm" install -y btrfs-progs </dev/null || return 1
            fi
        fi
        scratch=$(mktemp -d /.cdtswap.XXXXXX) || return 1
        stage=$scratch/swap
        trap 'rm -f -- "$stage"; rmdir -- "$scratch"' EXIT
        if [[ $fstype == btrfs ]]; then
            echo '检测到 Btrfs，创建不使用写时复制的 Swap 文件'
            btrfs filesystem mkswapfile --size "${size}m" "$stage" &&
                btrfs inspect-internal map-swapfile "$stage" >/dev/null || return 1
            if [[ $(getconf PAGESIZE) != 4096 ]]; then mkswap "$stage" || return 1; fi
        else
            dd if=/dev/zero of="$stage" bs=1M count="$size" status=none &&
                mkswap "$stage" || return 1
        fi
        chmod 600 "$stage" && ln -T "$stage" "$file" || return 1
        if ! rm -f -- "$stage"; then rm -f -- "$file"; return 1; fi
        new_file=1
    fi
    if [[ ! -e $unit ]]; then
        if ! (set -C; printf '%s\n' "$expected" > "$unit"); then
            if (( new_file )); then rm -f -- "$file"; fi
            return 1
        fi
        new_unit=1
    fi
    if ! chmod 644 "$unit" || ! systemctl daemon-reload || ! systemctl start cdtswap.swap ||
       ! grep -q '^/cdtswap[[:space:]]' /proc/swaps; then
        if ! grep -q '^/cdtswap[[:space:]]' /proc/swaps; then
            if (( new_unit )); then rm -f -- "$unit"; fi
            if (( new_file )); then rm -f -- "$file"; fi
            systemctl daemon-reload
        fi
        echo 'Swap 启动失败，请查看 journalctl -u cdtswap.swap' >&2
        return 1
    fi
    systemctl enable cdtswap.swap || return 1
    echo "CDT Swap 已启用：${size} MiB，开机自动启用"
)
if [[ ${1:-} == --swap-only ]]; then
    [[ -s /etc/cdt-node.json && -s /var/lib/cdt-node/state.json &&
       -x /usr/local/sbin/cdt-node ]] || { echo '请在已接入的 CDT 节点执行'; exit 1; }
    enable_node_swap
    exit
fi
app=cdt-node
upgrade=0
if [[ ${1:-} == --upgrade ]]; then
    upgrade=1
    [[ -s /etc/cdt-node.json && -s /var/lib/cdt-node/state.json && -x /usr/local/sbin/cdt-node && -f /etc/systemd/system/cdt-node.service ]] || { echo '未发现完整 V2 节点'; exit 1; }
    case "$(sha256sum /usr/local/sbin/cdt-node | cut -d' ' -f1)" in
        0ee102f91630dfb8e1229f5d7a0de50fe870767f67b03ed87242bd83cde724f4)
            enable_node_swap || echo 'Swap 配置未完成，请检查磁盘和系统支持；节点服务继续运行'
            exit 0 ;;
        a5807c442094d13046c707b11cdfba2e348f54a335226ca307858c438aa76e33|d304667038fb0a135abd0440c5a9f0b40415285dda2226e0f429e1a133c734cc|835ab5f0137a63f594f26643eadf1a93cf6bedad80461684563422e66fcadf9e|c132151b1f61bbd507bd291b1a0cf1629c87babc449804222e867db8625f59d9|69ae84d9b2af61f532a4a6d7a2f74c50fcd5cc90e00011286cf0ac7458c65a06|4a0ee44afc982da40a507966a8527a63f06d08fefa799f6779f79efa8036608a|297918aeb29c2695efb28c57d6cadb07268a8e51b20c782ccd50c07871437572|b6c373030b5d1e4140d2bd595f7c634b03334ba6faf30e3852d5e6a3398c4bdd|64887d6bdc34eb78017b5c11a3cb15fc96c9f15bfa43f808885b1836f34660f5|6e0a74f62cba993602c4cb895257fcc212a3930ac4a2509f4b6bc88c5d851b6c|96a476747f97108b9aa4005826eb1a84aeccaacc322a69a951592059c85f7d56|3acabce8664bcb7cb06542219ada72a757d2a0b7d1512b6d71c051225ccb8b17|486198c9e50b593369039035574b522cbdb3a39e4825275306a6d90121575134|36f71dfae2502371c184dc80ba9f4d1d69f88cf6b0228f103e4b0d1a5a88a092|36199fb07b4405be5d1213d4ee1de5121d515a70e39033aaaf075639ef4f56a2) ;;
        *) echo '节点版本不同或已升级，未修改'; exit 1 ;;
    esac
else
    for path in /etc/$app.json /var/lib/$app /usr/local/sbin/$app /etc/systemd/system/$app.service; do
        [[ ! -e "$path" ]] || { echo "已存在 $path，拒绝覆盖"; exit 1; }
    done
fi
if [[ -e /etc/systemd/system/cdt-guard.service ]] || systemctl cat cdt-guard.service >/dev/null 2>&1; then
    if (( !upgrade )) || [[ $(sha256sum /etc/systemd/system/cdt-guard.service | cut -d' ' -f1) != 88b7cc593420fb393b08e63e54b81556c94867a184fd3467bcd70bb677acf9d6 ]]; then
        echo '已有非预期 cdt-guard.service，未覆盖'; exit 1
    fi
fi
ny_unit=/etc/systemd/system/cdt-ny.service
if [[ -e $ny_unit ]] && { (( !upgrade )) || [[ $(sha256sum "$ny_unit" | cut -d' ' -f1) != fac1aa8e533a06a87b7a8e671895e84bd1f4635bc89b87a37409905b0c824f90 ]]; }; then
    echo '已有非预期 cdt-ny.service，未覆盖'; exit 1
fi
if [[ -d /opt/nyanpass ]] || systemctl cat nyanpass.service >/dev/null 2>&1; then
    echo '发现现有 NY 服务，请先人工核实，避免重复对接；未接管'
    exit 1
fi
install_deps() (
    set -e
    umask 022
    if [[ $pm == apt-get ]]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y python3 ca-certificates iproute2 openssl procps curl unzip iputils-ping util-linux mount
    else
        "$pm" install -y python3 ca-certificates iproute openssl procps-ng unzip iputils util-linux
        command -v curl >/dev/null || "$pm" install -y curl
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
import subprocess as sp, sys, time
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

HARD=195*GB
TRIP=ROOT/'hard-stop.json'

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
    if s['start'] is None and s['used']>=threshold(s.get('policy',DEFAULT_POLICY),now)*GB:
        s['start']=now

def minutes(value,default=30):
    return value if type(value) is int and 5<=value<=1440 else default

def deadline(s):
    return s['start']+60*minutes(s.get('shutdown_minutes'))

def due(s,now):
    return s['used']>=HARD or (s['start'] is not None and now>=deadline(s))

def notify_limit(c,cycle,used):
    # Best effort only. Never wait for the hub before a hard shutdown.
    def send():
        try:report(c,used=used,cycle=cycle,limit_stop=True)
        except Exception:pass
    try:
        worker=threading.Thread(target=send,daemon=True)
        worker.start()
    except Exception:pass

def hard_stop(cycle,c=None):
    # Stop only the managed service; no DNS, manager or remote shell dependency.
    try:
        marker=TRIP.with_name('hard-'+str(os.getpid())+'.json')
        save(marker,cycle)
        marker.replace(TRIP)
    except OSError:pass
    shutdown_request()
    if c:
        try:notify_limit(c,cycle,HARD)
        except Exception:pass
    try:print('195 GB 硬保护触发',cycle,flush=True)
    except OSError:pass
    for args in (['--no-block','stop','cdt-ny.service'],['kill','--signal=KILL','cdt-ny.service']):
        try:sp.run(['/usr/bin/systemctl']+args,timeout=1,check=False)
        except (OSError,sp.SubprocessError):pass
    while True:
        shutdown_request()
        time.sleep(3)

def guard(c):
    # Keep counting independently even if the main service stops saving STATE.
    s=load(STATE)
    while True:
        now=int(time.time())
        if TRIP.exists() and load(TRIP)==month(now):hard_stop(month(now),c)
        try:
            main=load(STATE)
            boot,tx=sample(c)
            update(s,now,boot,tx)
            if main['month']==s['month']:
                update(main,now,boot,tx)
                s['used']=max(s['used'],main['used'])
        except (OSError,ValueError,KeyError):
            shutdown_request()
        if s['used']>=HARD:hard_stop(s['month'],c)
        time.sleep(1)

def shutdown_request():
    try:sp.run(['/usr/bin/systemctl','--no-block','poweroff'],timeout=3,check=True)
    except (OSError,sp.SubprocessError):pass

def shutdown(s,reason,limit_config=None):
    print('请求关机：',reason,flush=True)
    s['dns']='请求关机：'+reason+'；'+s['dns']
    try:
        save(STATE,s)
    except OSError as e:
        print('关机前保存失败',e)
    if limit_config:
        shutdown_request()
        try:notify_limit(limit_config,s['month'],s['used'])
        except Exception:pass
    while True:
        try:
            sp.run(['/usr/bin/systemctl','--no-block','poweroff'],timeout=5,check=True)
        except (OSError,sp.SubprocessError) as e:
            print('关机请求失败，将重试',e)
        time.sleep(5)


import platform, tempfile

NY_DIR=ROOT/'ny'
NY_BIN=NY_DIR/'rel_nodeclient'
ENV_FILE=Path('/run/cdt-node/ny.env')
BBR=Path('/proc/sys/net/ipv4/tcp_congestion_control')
NY_SOURCE='https://dl.nyafw.com'
INSTALLER_HASH='1e1bf1708bd1f1b1d46e778a3f88d8858202fac9103c2af05961f6b478e1aef2'
DOWNLOADER_HASH='36ee5b5471e1181226fd7ef7ea0766260fba0ea020fcde09f8e71e06da7c1eef'

def official_script(name,digest):
    raw=sp.check_output(['curl','-q','--proto','=https','-fLSs','--retry','2',
                         '--max-time','35',NY_SOURCE+'/download/'+name],timeout=120)
    if hashlib.sha256(raw).hexdigest()!=digest:
        raise RuntimeError(name+' 官方脚本版本已变化，停止安装，请更新探针')
    return raw.decode()

def prepare_ny():
    # Use only the official architecture selection and download stages.
    # Its final service registration would enable and start NY before admission.
    NY_DIR.mkdir(mode=0o700,exist_ok=True)
    installer=official_script('nyanpass-install.sh',INSTALLER_HASH)
    downloader=official_script('download.sh',DOWNLOADER_HASH)
    arch=installer.split('#### 判断处理器架构',1)[1].split('#### 重复安装',1)[0]
    with tempfile.TemporaryDirectory(dir=NY_DIR) as folder:
        stage=Path(folder)
        (stage/'download.sh').write_text(downloader,encoding='utf-8')
        command='set -e\nPRODUCT_EXE=rel_nodeclient\nerror(){ echo "$*" >&2; exit 1; }\n'+arch
        command+='\nbash download.sh "$DOWNLOAD_HOST" "$PRODUCT"\n'
        env=dict(PATH='/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                 HOME=folder,DOWNLOAD_HOST=NY_SOURCE,LANG='C',CURL_FLAGS='--proto =https --retry 2 --max-time 120')
        with sp.Popen(['bash','-c',command],cwd=folder,env=env,stdin=sp.DEVNULL,
                      start_new_session=True) as child:
            try:
                if child.wait(timeout=480)!=0:raise RuntimeError('官方安装器下载阶段失败')
            except sp.TimeoutExpired:
                os.killpg(child.pid,9)
                raise
        binary=stage/'rel_nodeclient'
        if binary.is_symlink() or not binary.is_file():
            raise RuntimeError('官方压缩包中没有 rel_nodeclient')
        with binary.open('rb') as f:
            header=f.read(20)
        machine={'x86_64':62,'amd64':62,'aarch64':183,'arm64':183}.get(platform.machine())
        if header[:6]!=b'\x7fELF\x02\x01' or int.from_bytes(header[18:20],'little')!=machine:
            raise RuntimeError('NY 文件格式或架构不匹配')
        binary.chmod(0o700)
        binary.replace(NY_BIN)
    print('NY 官方安装阶段完成，等待 DNS 回查确认')

def active():
    return sp.run(['systemctl','is-active','--quiet','cdt-ny.service'],timeout=4).returncode==0

def start_ny(config):
    token,url=config['token'],config['url']
    if not re.fullmatch('[a-fA-F0-9-]{36}',token) or not re.fullmatch(r'https://[a-zA-Z0-9.:-]+',url):
        raise ValueError('NY 参数格式错误')
    tmp=ENV_FILE.with_suffix('.tmp')
    tmp.write_text(f'NY_TOKEN={token}\nNY_URL={url}\n')
    tmp.chmod(0o600)
    tmp.replace(ENV_FILE)
    sp.run(['systemctl','start','cdt-ny.service'],timeout=8,check=True,stdout=sp.DEVNULL,stderr=sp.DEVNULL)
    time.sleep(1)
    if not active():raise RuntimeError('NY 未运行')

class NY:
    def __init__(self,wake):
        self.status='ready' if NY_BIN.is_file() else 'absent'
        self.wake=wake
        self.retry=0

    def download(self):
        try:
            prepare_ny()
            self.status='ready'
        except Exception as exc:
            print('NY 安装失败',type(exc).__name__,str(exc) if isinstance(exc,RuntimeError) else '')
            self.retry=time.monotonic()+300
            self.status='error'
        self.wake.set()

    def apply(self,ans,s):
        if not ans.get('ny_enabled') or self.status=='installing':return
        previous=self.status
        try:
            if not NY_BIN.is_file():
                if time.monotonic()>=self.retry:
                    self.status='installing'
                    threading.Thread(target=self.download,daemon=True).start()
                return
            if active():
                self.status='running'
            elif ans.get('ny_start') and ans.get('status')=='已解析' and not ans.get('failed') and s['start'] is None and s['used']<HARD:
                start_ny(ans['ny_start'])
                self.status='running'
            elif previous=='running' or previous=='error' and time.monotonic()<self.retry:
                self.status='error'
            else:
                self.status='ready'
        except Exception as exc:
            print('NY 启动或检测失败',type(exc).__name__)
            self.status='error'
            self.retry=time.monotonic()+300
        if self.status!=previous:self.wake.set()

def bbr_status():
    try:return BBR.read_text().strip()=='bbr'
    except OSError:return False

def probe():
    try:
        result=sp.run(['ping','-c','5','-W','2','-i','0.2','baidu.com'],
                      env=dict(os.environ,LC_ALL='C'),timeout=12,
                      stdout=sp.PIPE,stderr=sp.DEVNULL)
    except (OSError,sp.TimeoutExpired):
        return 'unknown'
    if result.returncode==1 and b'100% packet loss' in result.stdout:return 'fail'
    return 'ok' if result.returncode==0 else 'unknown'

class Link:
    def __init__(self,ip=None):
        self.ip=ip
        self.state='unknown'
        self.misses=0
        self.next=0

    def check(self):
        if not self.ip or self.state=='bad' or time.monotonic()<self.next:return
        started=time.monotonic()
        result=probe()
        self.next=started+(30 if result=='fail' else 300)
        self.misses=self.misses+1 if result=='fail' else 0
        self.state='bad' if self.misses>=3 else ('ok' if result=='ok' else 'unknown')

def stop_ny(ny):
    try:
        sp.run(['systemctl','stop','cdt-ny.service'],timeout=10,check=True)
        if active():raise RuntimeError('NY 仍在运行')
        ny.status='ready' if NY_BIN.is_file() else 'absent'
        return True
    except (OSError,sp.SubprocessError,RuntimeError):
        ny.status='error'
        print('NY 停止失败')
        return False

def report(c,used=None,invite=None,ny=None,link=None,cycle=None,started=None,limit_stop=False,update_check=False):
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
        data=dict(token=c['token'],used=used,guard195=True,cycle=cycle,exited=started is not None)
        if limit_stop:data['limit_stop']=True
        if ny is not None:data.update(ny=ny,bbr=bbr_status())
        if link:data.update(net=link.state,probe_ip=link.ip)
        if invite:data['invite']=invite
        conn.request('POST','/api/update' if update_check else '/api/join' if invite else '/api/beat',json.dumps(data),{'Content-Type':'application/json'})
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
    if not 0<=used<HARD:
        sys.exit('首次安装需低于195GB')
    host=public(host)
    dev=json.loads(sp.check_output(['ip','-j','route','get','1.1.1.1']))[0]['dev']
    c=dict(manager=host,pin=pin,token=secrets.token_hex(32),dev=dev)
    ans=report(c,used,token)
    print('管理端确认节点公网地址',ans['ip'],'网卡',dev)
    b,x=sample(c)
    t=int(time.time())
    ROOT.mkdir(mode=0o700)
    save(CFG,c)
    save(STATE,dict(month=month(t),used=used,tx=x,boot=b,at=t,start=None,policy=ans.get('policy',DEFAULT_POLICY),offline_minutes=minutes(ans.get('offline_minutes')),shutdown_minutes=minutes(ans.get('shutdown_minutes')),dns='待同步'))

def offline_due(health,now):
    since=health.get('offline_since')
    return since is not None and now-since>=health['offline_minutes']*60

def heartbeat(c,s,wake,failed,health):
    errors=0
    ny=NY(wake)
    try:
        if active():ny.status='running'
    except (OSError,sp.SubprocessError):
        ny.status='error'
    link=Link()
    while True:
        health['tick']=time.monotonic()
        wake.clear()
        grace=None
        try:
            link.check()
            stopped=False
            if link.state=='bad':
                stopped=stop_ny(ny)
                if not stopped:failed.set()
            snap=s.copy()
            used=snap['used']
            ans=report(c,used,ny=ny.status,link=link,cycle=snap['month'],started=snap['start'])
            if not isinstance(ans.get('status'),str) or type(ans.get('failed')) is not bool:
                raise ValueError('管理端心跳响应不完整')
            health['offline_since']=None
            health['offline_minutes']=minutes(ans.get('offline_minutes'),health['offline_minutes'])
            if valid_policy(ans.get('policy')):health['policy']=ans['policy']
            if ans.get('exit_cycle')==snap['month']:health['exit_cycle']=snap['month']
            health['minutes']=minutes(ans.get('shutdown_minutes'),health['minutes'])
            if ans.get('ip')!=link.ip:
                link=Link(ans.get('ip'))
                wake.set()
            if ans.get('blocked'):
                link.state='bad'
                if not stopped and not stop_ny(ny):failed.set()
            if ans['failed']:
                s['dns']='管理端报告 DNS 同步失败或巡检过期'
                failed.set()
                return
            errors=0
            s['dns']=ans['status']
            if link.state!='bad':
                grace=ans.get('ny_grace')
                if grace==0 and s['start'] is None and s['used']<HARD:
                    if stop_ny(ny):wake.set()
                else:
                    ny.apply(ans,s)
        except Exception as e:
            errors+=1
            if health.get('offline_since') is None:health['offline_since']=time.monotonic()
            elapsed=int(time.monotonic()-health['offline_since'])
            s['dns']=f"心跳异常 {errors} 次，失联 {elapsed}/{health['offline_minutes']*60} 秒，重试中：{type(e).__name__}"
        print(s['dns'],round(s['used']/GB,4),'GB')
        delay=12+secrets.randbelow(7) if errors else 27+secrets.randbelow(7)
        if not errors and link.ip and link.state!='bad':
            delay=min(delay,max(0,link.next-time.monotonic()))
        if grace and grace>0:delay=min(delay,grace)
        wake.wait(delay)

def run(c,s):
    cycle=month(time.time())
    if TRIP.exists() and load(TRIP)==cycle:hard_stop(cycle,c)
    if s['month']==cycle and s['used']>=HARD:hard_stop(cycle,c)
    if not valid_policy(s.get('policy')):s['policy']=DEFAULT_POLICY
    wake=threading.Event()
    failed=threading.Event()
    health={'policy':s['policy'],'tick':time.monotonic(),'minutes':minutes(s.get('shutdown_minutes'))}
    # A service restart on the same boot must not extend an outage.
    since=s.get('offline_since')
    if since is not None and not s['boot'].startswith(Path('/proc/sys/kernel/random/boot_id').read_text().strip()+':'):
        since=None
    health.update(offline_since=since,offline_minutes=minutes(s.get('offline_minutes')))
    thread=None
    next_save=0
    while True:
        try:
            prev=s['start']
            interval=health['minutes']
            changed=s.get('shutdown_minutes')!=interval or s['policy']!=health['policy']
            s['policy']=health['policy']
            s['shutdown_minutes']=interval
            update(s,int(time.time()),*sample(c))
            if s['used']>=HARD:hard_stop(s['month'],c)
            if s['start'] is None and health.get('exit_cycle')==s['month']:s['start']=s['at']
            if due(s,time.time()):
                shutdown(s,f'退出解析已满{interval}分钟',c)
            if failed.is_set():shutdown(s,'DNS 或 NY 安全保护')
            stamp=time.monotonic()
            if (stamp-health['tick']>90 or (thread and not thread.is_alive())) and health['offline_since'] is None:
                health['offline_since']=health['tick']
            if offline_due(health,stamp):shutdown(s,'管理端持续失联超时')
            outage=(health['offline_since'],health['offline_minutes'])
            changed=changed or outage!=(s.get('offline_since'),s.get('offline_minutes'))
            s['offline_since'],s['offline_minutes']=outage
            if changed or time.monotonic()>=next_save or prev!=s['start']:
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

NODE_BUILD=2

def release_body(package,digest):
    if not hmac.compare_digest(hashlib.sha256(package).hexdigest(),digest):
        raise ValueError('节点版本与管理端不一致')
    body=package.split(b"cat > "+b'"$tmp" <<'+b"'PY'\n",1)[1].split(b'\nPY\n',1)[0]+b'\n'
    build=re.search(rb'^NODE_BUILD=(\d+)$',body,re.M)
    if not build or int(build[1])<=NODE_BUILD:raise ValueError('拒绝重复更新或降级')
    compile(body,'cdt-node','exec')
    return body

def auto_update(c):
    import tempfile
    def ready():
        s=load(STATE)
        now=time.time()
        if (s['month']!=month(now) or s['start'] is not None or s['used']>=190*GB
                or (TRIP.exists() and load(TRIP)==s['month'])):return ''
        for unit in ('cdt-guard','cdt-node'):
            if sp.run(['systemctl','is-active','--quiet',unit],timeout=5).returncode:return ''
        if sp.run(['systemctl','is-active','--quiet','cdt-ny'],timeout=5).returncode==0:return ''
        return report(c,used=s['used'],cycle=s['month'],update_check=True).get('digest','')
    digest=ready()
    if not re.fullmatch('[0-9a-f]{64}',digest):return
    installed=ROOT/'release.sha256'
    if installed.exists() and installed.read_text().strip()==digest:return
    # The hub can pin a checksum, never a download host, script or command.
    package=sp.check_output(['/usr/bin/curl','-q','-fsS','--max-time','45','--max-filesize','1048576',
        'https://raw.githubusercontent.com/zwgwl258/aliyuncdt/main/v2/node.sh'],timeout=50)
    body=release_body(package,digest)
    path=Path('/usr/local/sbin/cdt-node')
    backup=path.with_name('.cdt-node.previous')
    def stage(target,data):
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
            f.write(data)
            os.fchmod(f.fileno(),0o700)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name,target)
    def restart(unit):
        sp.run(['systemctl','restart',unit],check=True,timeout=30)
        time.sleep(4)
        sp.run(['systemctl','is-active','--quiet',unit],check=True,timeout=5)
    if ready()!=digest:return
    stage(backup,path.read_bytes())
    stage(path,body)
    try:
        restart('cdt-node')
        restart('cdt-guard')
    except Exception:
        os.replace(backup,path)
        try:restart('cdt-node')
        finally:restart('cdt-guard')
        raise
    installed.write_text(digest)
    print('自动更新完成',digest[:12])

if __name__=='__main__':
    os.umask(0o077)
    if sys.argv[1:]==['setup']:
        setup()
    elif sys.argv[1:]==['update']:
        auto_update(load(CFG))
    elif sys.argv[1:]==['guard']:
        try:guard(load(CFG))
        except (OSError,ValueError,KeyError):
            shutdown_request()
            raise
    elif sys.argv[1:]==['run']:
        run(load(CFG),load(STATE))
    else:
        s=load(STATE)
        print(s['month'],round(s['used']/GB,5),'GB',s['dns'])
        print('本地硬关机 195 GB，当前退解析 GB',threshold(s.get('policy',DEFAULT_POLICY),time.time()),'延迟分钟',minutes(s.get('shutdown_minutes')))
        print('管理端失联保护分钟数',minutes(s.get('offline_minutes')))
        if s['start'] is not None:
            print('计划关机时间',dt.datetime.fromtimestamp(deadline(s),TZ))
PY
if (( upgrade )); then
    backup=$(mktemp -d /var/lib/cdt-node/backup-XXXXXX)
    cp -p /usr/local/sbin/cdt-node /etc/systemd/system/cdt-node.service "$backup/"
    if [[ -e $ny_unit ]]; then cp -p "$ny_unit" "$backup/"; fi
    echo "备份：$backup"
else
    /usr/bin/python3 "$tmp" setup
fi
chmod 700 "$tmp"
mv -T "$tmp" /usr/local/sbin/$app
# Do not run third-party tuning menus or enable forwarding.
enable_bbr() {
    local file=/etc/sysctl.d/99-cdt-bbr.conf
    if [[ -e $file ]]; then return; fi
    if command -v modprobe >/dev/null; then
        modprobe tcp_bbr 2>/dev/null || true
        modprobe sch_fq 2>/dev/null || true
    fi
    if ! grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control; then
        echo '本机内核不提供 BBR，跳过；不更换内核'
        return
    fi
    if sysctl -qw net.ipv4.tcp_congestion_control=bbr; then
        local conf
        conf=$(mktemp /etc/sysctl.d/.cdt-bbr-XXXXXX) || return 1
        echo 'net.ipv4.tcp_congestion_control=bbr' > "$conf"
        if sysctl -qw net.core.default_qdisc=fq; then
            echo 'net.core.default_qdisc=fq' >> "$conf"
        fi
        mv "$conf" "$file"
        echo 'BBR 已开启，不改转发或内核'
    else
        echo '当前系统不允许开启 BBR，保留现状'
    fi
}
enable_bbr || echo 'BBR 配置失败，继续安装流量保护'
cat > /etc/systemd/system/cdt-ny.service <<'NYUNIT'
[Unit]
Description=CDT managed NY client
After=network-online.target
ConditionPathExists=/run/cdt-node/ny.env
[Service]
WorkingDirectory=/var/lib/cdt-node/ny
EnvironmentFile=/run/cdt-node/ny.env
ExecStart=/var/lib/cdt-node/ny/rel_nodeclient -t ${NY_TOKEN} -u ${NY_URL}
LimitNOFILE=999999
LimitCORE=0
UMask=0077
Restart=on-failure
RestartSec=5
StandardOutput=null
StandardError=null
NYUNIT
chmod 644 /etc/systemd/system/cdt-ny.service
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
RuntimeDirectory=cdt-node
RuntimeDirectoryMode=0700
ReadWritePaths=/var/lib/$app
[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/$app.service
cat > /etc/systemd/system/cdt-guard.service <<'GUARD'
[Unit]
Description=CDT independent 195 GB egress guard
After=network.target time-sync.target
[Service]
ExecStart=/usr/bin/python3 -u /usr/local/sbin/cdt-node guard
Restart=always
RestartSec=2
UMask=0077
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/cdt-node
[Install]
WantedBy=multi-user.target
GUARD
chmod 644 /etc/systemd/system/cdt-guard.service
cat > /etc/systemd/system/cdt-update.service <<'UPDATE'
[Unit]
Description=CDT idle node update check
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/flock -n /run/cdt-update.lock /usr/bin/python3 /usr/local/sbin/cdt-node update
TimeoutStartSec=240
UMask=0077
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/usr/local/sbin /var/lib/cdt-node /run
PrivateTmp=yes
UPDATE
cat > /etc/systemd/system/cdt-update.timer <<'TIMER'
[Unit]
Description=CDT periodic idle update
[Timer]
OnBootSec=5min
OnUnitInactiveSec=30min
RandomizedDelaySec=5min
[Install]
WantedBy=timers.target
TIMER
chmod 644 /etc/systemd/system/cdt-update.{service,timer}
if [[ -f $0 ]]; then sha256sum "$0" | cut -d' ' -f1 > /var/lib/cdt-node/release.sha256; fi
systemctl daemon-reload
systemctl enable --now cdt-guard
if (( upgrade )); then
    systemctl restart "$app"
    systemctl restart cdt-guard
else
    systemctl enable --now "$app"
fi
sleep 2
systemctl is-active --quiet cdt-guard || { echo "独立流量保护未运行"; exit 1; }
systemctl is-active --quiet "$app" || { journalctl -u "$app" -n 10; exit 1; }
systemctl enable --now cdt-update.timer
/usr/local/sbin/$app status
enable_node_swap || echo 'Swap 配置未完成，请检查磁盘和系统支持；节点服务继续运行'
