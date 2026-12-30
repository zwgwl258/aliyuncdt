#!/bin/bash
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID == 0 && -f /etc/debian_version && -s /etc/cdt-node.json &&
   -s /var/lib/cdt-node/state.json && -x /usr/local/sbin/cdt-node ]] ||
    { echo '未更新：请在已接入的 Debian V2 节点以 root 执行'; exit 1; }

same(){ [[ -f "$2" ]] && printf '%s  %s\n' "$1" "$2" | sha256sum -c --status; }
probe_current(){ same a5807c442094d13046c707b11cdfba2e348f54a335226ca307858c438aa76e33 /usr/local/sbin/cdt-node; }
sk5_core_current(){
    [[ -x /opt/cdt-sk5/danted ]] &&
    same 3fff43a1e49b1aaeba25d27e13e850a6ca66b7102f4ba77824505f33ea4f85fa /opt/cdt-sk5/sync.py &&
    same 30c226dabfbc70f4d6d233f0775cd1555aa9d4d60b8a0408356666c7d3ddffa0 /etc/systemd/system/cdt-sk5.service &&
    same 486cc350581732f8153075a58d00510dd1e4e3e5e952492226103a47cd6d801d /etc/systemd/system/cdt-sk5-sync.service
}
sk5_current(){
    sk5_core_current &&
    same e274c613e695ec06e0e2ecef8977bfbd1e4748e1a32f2eeda5b6e563b770cf8b /etc/systemd/system/cdt-sk5.service.d/20-cdt-private-dns.conf &&
    same 425c8a52b6ee6cc8d6e81a8c87641005c28b13b99fb9424d277874e6fc0e3993 /opt/cdt-sk5/resolv.conf &&
    grep -qx 'hosts: dns files' /opt/cdt-sk5/nsswitch.conf 2>/dev/null
}

if probe_current && sk5_current; then
    echo '已是当前版本：探针及 SK5 均未修改'
    exit
fi

exec 9>/run/cdt-update.lock
flock -n 9 || { echo '跳过：节点更新正在执行，等空闲后再试'; exit 0; }

idle(){
    local unit state
    for unit in cdt-ny.service cdt-sk5.service; do
        state=$(systemctl show -p ActiveState --value "$unit" 2>/dev/null) || true
        case "$state" in
            inactive|failed) ;;
            "") [[ $(systemctl show -p LoadState --value "$unit" 2>/dev/null || true) == not-found ]] ||
                { echo "跳过：无法确认 $unit 的状态"; return 1; } ;;
            *) echo "跳过：$unit 未完全停用"; return 1 ;;
        esac
    done
    python3 - <<'PY'
import datetime,json,time
from pathlib import Path
root=Path('/var/lib/cdt-node')
s=json.loads((root/'state.json').read_text())
now=time.time()
month=datetime.datetime.fromtimestamp(now,datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y-%m')
trip=root/'hard-stop.json'
if (s.get('dns')!='候补' or s.get('month')!=month or s.get('start') is not None
        or not 0<=now-s.get('at',0)<180 or not 0<=s.get('used',190*10**9)<190*10**9
        or (trip.exists() and json.loads(trip.read_text())==month)):
    raise SystemExit('跳过：不是本月在线候补节点，或已进入流量保护')
PY
}
idle || exit 0

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
raw=https://raw.githubusercontent.com/zwgwl258/aliyuncdt
get(){
    wget --timeout=15 --tries=2 -qO "$3" "$raw/$1/v2/$3" &&
        printf '%s  %s\n' "$2" "$3" | sha256sum -c -
}
need_probe=0
need_sk5=0
probe_current || need_probe=1
sk5_current || need_sk5=1
if (( need_probe )); then
    get aaf4f30accc9eb285a3b3d0117d7ebf10681f97b 9276201d84b972d7953065cf7f9a72074a8b429a27fe1988bc23a19a681a0963 node.sh
fi
if (( need_sk5 )); then
    get 5fc8227d177d792b9d5f379cc86eae5240dcc5a0 cd3f8b50b524ff40752300e0c9650dd2c66c2fb20edb5d2359b60dbb040237ac sk5-debian.sh
fi
idle || exit 0
if (( need_probe )); then
    echo '[1/2] 更新已接入的节点探针'
    bash node.sh --upgrade </dev/null
    probe_current
    systemctl is-active --quiet cdt-node.service
else
    echo '[1/2] 探针已是当前版本，未修改'
fi
if (( need_sk5 )); then
    idle || { echo 'SK5 暂未更新：等节点重新进入候补后重试'; exit 0; }
    echo '[2/2] 更新 SK5'
    if sk5_core_current; then
        bash sk5-debian.sh --dns-fix </dev/null
    else
        bash sk5-debian.sh </dev/null
    fi
    sk5_current
else
    echo '[2/2] SK5 已是当前版本，未修改'
fi
echo '完成：探针和 SK5 均为当前版本；节点身份和计量记录保留'
