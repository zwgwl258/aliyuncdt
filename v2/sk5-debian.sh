#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && -f /etc/debian_version && -s /etc/cdt-node.json ]] || { echo "Requires an enrolled Debian node and root"; exit 1; }
base=/opt/cdt-sk5
configure_proxy_dns() (
    set -e
    local dropin=/etc/systemd/system/cdt-sk5.service.d
    install -d -m 755 "$dropin"
    printf '%s\n' 'nameserver 8.8.8.8' 'nameserver 1.1.1.1' 'options timeout:2 attempts:2' >"$base/resolv.conf.new"
    awk '/^[[:space:]]*hosts[[:space:]]*:/ { if (!seen++) print "hosts: dns files"; next } { print } END { if (!seen) print "hosts: dns files" }' /etc/nsswitch.conf >"$base/nsswitch.conf.new"
    chmod 644 "$base/resolv.conf.new" "$base/nsswitch.conf.new"
    mv -f "$base/resolv.conf.new" "$base/resolv.conf"
    mv -f "$base/nsswitch.conf.new" "$base/nsswitch.conf"
    cat >"$dropin/.20-cdt-private-dns.new" <<'DNSUNIT'
[Service]
BindReadOnlyPaths=/opt/cdt-sk5/resolv.conf:/etc/resolv.conf
BindReadOnlyPaths=/opt/cdt-sk5/nsswitch.conf:/etc/nsswitch.conf
DNSUNIT
    chmod 644 "$dropin/.20-cdt-private-dns.new"
    mv -f "$dropin/.20-cdt-private-dns.new" "$dropin/20-cdt-private-dns.conf"
)

if [[ ${1:-} == --dns-fix ]]; then
    [[ -f "$base/sync.py" && -f /etc/systemd/system/cdt-sk5.service && -f /etc/systemd/system/cdt-sk5-sync.service ]] || { echo 'SK5 is not installed on this node' >&2; exit 1; }
    configure_proxy_dns
    systemctl daemon-reload
    if systemctl is-active --quiet cdt-sk5-sync.service; then
        systemctl restart cdt-sk5-sync.service
    fi
    echo 'SK5 private DNS configured; host DNS unchanged'
    exit
fi

if [[ ${1:-} == stop ]]; then
    systemctl disable --now cdt-sk5-sync.service
    systemctl stop cdt-sk5.service
    exit
fi
if [[ -L "$base" || -L "$base/pam" ]] ||
   { [[ -e "$base" && ! -f "$base/sync.py" ]] &&
     [[ -e /etc/systemd/system/cdt-sk5.service || -e /etc/systemd/system/cdt-sk5-sync.service ]]; }; then
    echo 'SK5 has inconsistent existing files or services; inspect them before retrying.' >&2
    exit 1
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install --no-install-recommends -y libpam-pwdfile libwrap0
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
(
    cd "$tmp"
    if ( . /etc/os-release; [[ $ID == debian && $VERSION_ID == 13 ]] ) &&
       [[ $(dpkg --print-architecture) == amd64 ]] &&
       ! apt-cache show dante-server 2>/dev/null | grep '^Version:' >/dev/null; then
        # Trixie has no native package; extract only a compatible verified executable.
        echo 'Debian 13 amd64: downloading verified Dante 1.4.4 without changing APT sources.'
        pkg=dante-server_1.4.4+dfsg2-1+b2_amd64.deb
        wget -nv -t 2 -T 20 -O "$pkg" "https://deb.debian.org/debian/pool/main/d/dante/$pkg" ||
            wget -nv -t 2 -T 20 -O "$pkg" 'https://snapshot.debian.org/file/e0c575f936c9b8677f6b095b0039cb72bd1528f8'
        printf '%s  %s\n' 114b7c1777623ec6b445a8c4ba2d819eaef30d476a9dfea2b4605b67d4adc24e "$pkg" | sha256sum -c -
    else
        apt-get download dante-server
    fi
    dpkg-deb -x ./*.deb extracted
)
danted="$tmp/extracted/usr/sbin/danted"
"$danted" -v
install -d -m 700 "$base" "$base/pam"
install -m755 "$danted" "$base/.danted.new"
mv -f "$base/.danted.new" "$base/danted"
cd "$base"
umask 077
printf '%s\n' 'auth required pam_pwdfile.so pwdfile=/opt/cdt-sk5/users' 'account required pam_permit.so' >pam/danted
cp pam/danted pam/sockd
printf '%s\n' 'auth required pam_deny.so' 'account required pam_deny.so' >pam/other
cat >sync.py <<'PY'
import hashlib,hmac,http.client,ipaddress,json,os,re,ssl,subprocess,time
from pathlib import Path

def fetch(state):
    c=json.loads(Path('/etc/cdt-node.json').read_text())
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname=False
    ctx.verify_mode=ssl.CERT_NONE
    conn=http.client.HTTPSConnection(c['manager'],8787,context=ctx,timeout=6)
    try:
        conn.connect()
        conn.auto_open=0
        if not hmac.compare_digest(hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest(),c['pin']):
            raise ValueError('pin')
        local=ipaddress.IPv4Address(conn.sock.getsockname()[0])
        conn.request('POST','/api/sk5',json.dumps(dict(state,token=c['token'])),{'Content-Type':'application/json'})
        res=conn.getresponse()
        if res.status!=200:raise ValueError('hub')
        return json.loads(res.read(4096)),local
    finally:conn.close()

def configure(cfg,local):
    src=ipaddress.IPv4Address(cfg['source'])
    port=cfg['port']
    user=cfg['username']
    verifier=cfg['verifier']
    if not src.is_global or src.is_multicast or type(port)!=int or not 1024<=port<=65535 or port==8787:raise ValueError()
    if not re.fullmatch('[A-Za-z0-9_.-]{1,64}',user) or not re.fullmatch(r'\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}',verifier):raise ValueError()
    rules=f"""logoutput: stderr
internal: {local} port = {port}
external.protocol: ipv4
external: {local}
user.privileged: root
user.unprivileged: nobody
clientmethod: none
socksmethod: pam.username
client pass {{ from: {src}/32 to: 0.0.0.0/0 }}
"""
    for net in ['0.0.0.0/8','10.0.0.0/8','100.64.0.0/10','127.0.0.0/8','169.254.0.0/16','172.16.0.0/12','192.168.0.0/16','198.18.0.0/15','224.0.0.0/3',str(local)+'/32']:
        rules+=f'socks block {{ from: {src}/32 to: {net} }}\n'
    rules+=f'socks pass {{ from: {src}/32 to: 0.0.0.0/0 command: connect }}\n'
    for name,data in [('users',user+':'+verifier+'\n'),('danted.conf',rules)]:
        Path(name+'.new').write_text(data)
        os.replace(name+'.new',name)
    subprocess.run(['./danted','-V','-f','/opt/cdt-sk5/danted.conf'],check=True,timeout=5)

def service(cmd):
    return subprocess.run(['systemctl',cmd,'cdt-sk5.service'],timeout=10,stdout=subprocess.DEVNULL).returncode==0

def run():
    state={}
    while True:
        rev=''
        try:
            cfg,local=fetch(state)
            if not cfg['enabled']:
                if service('is-active'):service('stop')
                state={}
            else:
                rev=cfg['rev']
                if state.get('rev')!=rev or not service('is-active'):
                    if not service('stop'):raise RuntimeError()
                    configure(cfg,local)
                    if not service('start'):raise RuntimeError()
                    time.sleep(1)
                    if not service('is-active'):raise RuntimeError()
                state=dict(rev=rev,state='ready')
        except Exception as e:
            print('SK5 stopped:',type(e).__name__,flush=True)
            service('stop')
            state=dict(rev=rev,state='error')
        time.sleep(15)

if __name__=='__main__':run()
PY
python3 -m py_compile sync.py
cat >/etc/systemd/system/cdt-sk5.service <<'UNIT'
[Unit]
Description=CDT private SOCKS5
BindsTo=cdt-sk5-sync.service
After=cdt-sk5-sync.service
[Service]
ExecStart=/opt/cdt-sk5/danted -f /opt/cdt-sk5/danted.conf -p /run/cdt-sk5.pid
BindReadOnlyPaths=/opt/cdt-sk5/pam:/etc/pam.d
PrivateTmp=true
ProtectHome=true
ProtectSystem=full
NoNewPrivileges=true
TimeoutStopSec=5
UNIT
cat >/etc/systemd/system/cdt-sk5-sync.service <<'UNIT'
[Unit]
Description=CDT private SOCKS5 settings
After=network-online.target
[Service]
WorkingDirectory=/opt/cdt-sk5
UMask=0077
ExecStart=/usr/bin/python3 -u /opt/cdt-sk5/sync.py
Restart=on-failure
RestartSec=10
[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/cdt-sk5{,-sync}.service
configure_proxy_dns
systemctl daemon-reload
systemctl enable cdt-sk5-sync.service
systemctl restart cdt-sk5-sync.service
sleep 3
systemctl is-active cdt-sk5-sync.service
systemctl is-active cdt-sk5.service || echo "Waiting for settings. Check: journalctl -u cdt-sk5-sync -u cdt-sk5 -n 20"
