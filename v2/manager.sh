#!/bin/bash
set -euo pipefail
umask 077
. /etc/os-release
[[ $ID == debian && $VERSION_ID == 13 && $EUID == 0 && -d /run/systemd/system ]] || { echo '需要 Debian 13 systemd 和 root'; exit 1; }
[[ $# -le 1 ]] || { echo '用法：bash manager.sh [管理端公网IPv4]'; exit 1; }
for path in /etc/cdt-manager.json /etc/cdt-node.json /opt/cdt-hub /var/lib/cdt-hub /etc/systemd/system/cdt-hub.service; do
    [[ ! -e "$path" ]] || { echo "检测到 $path，请用独立干净管理机；未覆盖旧服务"; exit 1; }
done
if getent passwd cdt-hub >/dev/null; then echo 'cdt-hub 用户已存在，停止'; exit 1; fi
export DEBIAN_FRONTEND=noninteractive
(umask 022; apt-get update && apt-get install -y python3 python3-aiohttp python3-jinja2 ca-certificates openssl wget util-linux)
public_ip=$(/usr/bin/python3 - "${1:-}" <<'CHECK'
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
src=https://raw.githubusercontent.com/zwgwl258/aliyuncdt/e6d6dd165c47bfa9334e78ff63f617596ab30d72/v2
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
(
    cd "$tmp"
    for f in hub.py dispatch.py dnspod.py panel.js panel.html;do
        wget -qO "$f" "$src/$f"
    done
    sha256sum -c - <<'HASHES'
9dd3e2d05641c10215b41fda76812e35d17a571eca27dbd225bd5ed3cd92727e  hub.py
e2b00d9e9638cd8aae0268e6569f05862cbda74e9b7672dde9bf6c4d93bf26a5  dispatch.py
6b1a569599c7765dfe7ad1946b7b29754f443e32626e54a30ca25deb265bb4ec  dnspod.py
dc76ea8ded23fd752360e8fdb01a7949e65f9673f871e314a3f3722398888293  panel.js
9f4d13bcddd850ecafc0ba9a49bf053c85ac19ec21ddb17fd97bc19aaec533fa  panel.html
HASHES
    /usr/bin/python3 -B -c 'import hub'
)
useradd --system --user-group --home-dir /var/lib/cdt-hub --shell /usr/sbin/nologin cdt-hub
install -d -m 755 /opt/cdt-hub
install -m 644 "$tmp"/* /opt/cdt-hub/
install -d -m 700 -o cdt-hub -g cdt-hub /var/lib/cdt-hub
cd /var/lib/cdt-hub
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 -subj "/CN=$public_ip" -addext "subjectAltName=IP:$public_ip" -keyout key.pem -out cert.pem
chown cdt-hub:cdt-hub key.pem cert.pem
login=$(runuser -u cdt-hub -- /usr/bin/python3 -B /opt/cdt-hub/hub.py init "$public_ip")
cat > /etc/systemd/system/cdt-hub.service <<'UNIT'
[Unit]
Description=CDT node pool and HTTPS dashboard
Wants=network-online.target
After=network-online.target
[Service]
User=cdt-hub
Group=cdt-hub
WorkingDirectory=/var/lib/cdt-hub
ExecStart=/usr/bin/python3 -Bu /opt/cdt-hub/hub.py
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
/usr/bin/python3 - "$public_ip" <<'VERIFY'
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
