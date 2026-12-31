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
[[ $# -le 1 ]] || { echo '用法：bash manager.sh [管理端公网IPv4]'; exit 1; }
for path in /etc/cdt-manager.json /etc/cdt-node.json /opt/cdt-hub /var/lib/cdt-hub /etc/systemd/system/cdt-hub.service; do
    [[ ! -e "$path" ]] || { echo "检测到 $path，请用独立干净管理机；未覆盖旧服务"; exit 1; }
done
if getent passwd cdt-hub >/dev/null; then echo 'cdt-hub 用户已存在，停止'; exit 1; fi
install_deps() (
    set -e
    umask 022
    if [[ $pm == apt-get ]]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y python3 python3-aiohttp python3-httpx python3-h2 python3-socksio python3-jinja2 python3-cryptography ca-certificates openssl wget util-linux passwd
    else
        "$pm" install -y python3 ca-certificates openssl wget util-linux shadow-utils
    fi
)
install_deps </dev/null
py=/usr/bin/python3
if ! "$py" -c 'import sys; sys.exit(sys.version_info < (3,9))'; then
    if [[ $pm != apt-get ]]; then
        (umask 022; "$pm" install -y python3.11 python3.11-pip)
        py=/usr/bin/python3.11
    else
        echo '管理端需要 Python 3.9+，请使用 Debian 11+ 或 Ubuntu 22.04+'
        exit 1
    fi
fi
public_ip=$("$py" - "${1:-}" <<'CHECK'
import ipaddress, socket, subprocess, sys

def validate(value):
    ip=ipaddress.IPv4Address(value.strip())
    if not ip.is_global or ip.is_multicast:
        raise ValueError
    return ip

if sys.argv[1]:
    try:
        ip=validate(sys.argv[1])
    except ValueError:
        sys.exit('请使用管理机的固定公网 IPv4')
else:
    for url in ('https://api.ipify.org','https://checkip.amazonaws.com'):
        try:
            value=subprocess.check_output(['wget','-4','--no-proxy','-qO-','-T','5','-t','1',url],timeout=8)
            ip=validate(value.decode('ascii'))
            break
        except (ValueError,subprocess.SubprocessError):
            continue
    else:
        sys.exit('未能自动获取公网 IPv4，请检查网络或执行 bash manager.sh 公网IPv4')
with socket.socket() as s:s.bind(('0.0.0.0',8787))
print(ip)
CHECK
)
echo "管理端公网 IPv4：$public_ip"
src=https://raw.githubusercontent.com/zwgwl258/aliyuncdt/3c5863fd13cc42b5acd8e6ed1812312f7363f503/v2
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
(
    cd "$tmp"
    for f in change_ip_cli.py hub.py reseller.py dispatch.py dnspod.py panel.js panel.html;do
        wget -qO "$f" "$src/$f"
    done
    sha256sum -c - <<'HASHES'
ccd3629d6dcb93c58859ad131b4b10f6b64d9680887b1f4e137f81f079f058cd  change_ip_cli.py
4015f021eb0ca27448d1c0613fc136001364ebdb244fbb49ae95d9718aee6df2  reseller.py
bd4b95214f987044b441afebd7a981b6bc64fa5751f87f5db1e3a28bd4c71560  hub.py
07b663d6c86494f975512f56a3934894c3361c9e8f0f50f15bb634770beee6bc  dispatch.py
6b1a569599c7765dfe7ad1946b7b29754f443e32626e54a30ca25deb265bb4ec  dnspod.py
be6301dca66525376ae26d6e2e1ea3cccdef08bc243e1947783ec8a0ddd8081f  panel.js
415533bf9646393e159f5c8a2bdb6c821088cd8f3d9c9c7b6dcadb36dc6598b3  panel.html
HASHES
)
if [[ $pm != apt-get ]]; then
    if [[ $py == /usr/bin/python3 ]]; then (umask 022; "$pm" install -y python3-pip); fi
    (
        umask 022
        "$py" -m venv /opt/cdt-hub/venv
        /opt/cdt-hub/venv/bin/python -m pip install --disable-pip-version-check 'aiohttp>=3.8,<4' 'Jinja2>=3.1,<4' cryptography 'httpx[http2,socks]>=0.27,<1'
    )
    py=/opt/cdt-hub/venv/bin/python
fi
(cd "$tmp"; "$py" -B -c 'import hub')
if [[ -x /usr/sbin/nologin ]]; then nologin=/usr/sbin/nologin; else nologin=/sbin/nologin; fi
useradd --system --user-group --home-dir /var/lib/cdt-hub --shell "$nologin" cdt-hub
install -d -m 755 /opt/cdt-hub
install -m 644 "$tmp"/* /opt/cdt-hub/
service_user=cdt-hub
check_socks(){ runuser -u "$service_user" -- "$py" -B /opt/cdt-hub/hub.py check-socks; }
if ! check_socks 2>/dev/null; then
    if ! "$py" -m pip --version >/dev/null 2>&1; then
        if [[ "$py" == /usr/bin/python3 ]] && command -v apt-get >/dev/null; then
            (umask 022; export DEBIAN_FRONTEND=noninteractive; apt-get update && apt-get install -y python3-pip)
        fi
    fi
    deps=/opt/cdt-hub/.proxy-deps-v2
    [[ ! -L "$deps" ]]
    install -d -m 755 "$deps"
    (umask 022; "$py" -m pip install --disable-pip-version-check --upgrade --target "$deps" 'httpx[http2,socks]>=0.27,<1')
    check_socks
fi
install -d -m 700 -o cdt-hub -g cdt-hub /var/lib/cdt-hub
cd /var/lib/cdt-hub
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 -subj "/CN=$public_ip" -addext "subjectAltName=IP:$public_ip" -keyout key.pem -out cert.pem
chown cdt-hub:cdt-hub key.pem cert.pem
login=$(runuser -u cdt-hub -- "$py" -B /opt/cdt-hub/hub.py init "$public_ip")
cat > /etc/systemd/system/cdt-hub.service <<UNIT
[Unit]
Description=CDT node pool and HTTPS dashboard
Wants=network-online.target
After=network-online.target
[Service]
User=cdt-hub
Group=cdt-hub
WorkingDirectory=/var/lib/cdt-hub
ExecStart=$py -Bu /opt/cdt-hub/hub.py
Restart=always
RestartSec=3
UMask=0077
LimitNOFILE=32768
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/cdt-hub
CapabilityBoundingSet=
[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/cdt-hub.service
systemctl daemon-reload
systemctl enable --now cdt-hub
echo "面板地址 https://$public_ip:8787/"
echo "$login"
openssl x509 -in cert.pem -noout -fingerprint -sha256
"$py" - "$public_ip" <<'VERIFY'
import http.client, ssl, sys, time
ctx=ssl.create_default_context(cafile='cert.pem')
for _ in range(20):
    try:
        import socket
        with socket.create_connection(('127.0.0.1',8787),timeout=2) as raw:
            with ctx.wrap_socket(raw,server_hostname=sys.argv[1]) as conn:
                conn.sendall(('GET / HTTP/1.1\r\nHost: '+sys.argv[1]+':8787\r\nConnection: close\r\n\r\n').encode())
                res=http.client.HTTPResponse(conn)
                res.begin()
        if res.status==200:
            print('面板就绪，请先配置 DNSPod，再复制共用接入命令。')
            break
    except OSError:pass
    time.sleep(.5)
else:sys.exit('启动检查失败，请检查 journalctl -u cdt-hub -n 40')
VERIFY
