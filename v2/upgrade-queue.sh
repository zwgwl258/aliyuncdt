#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo '请以 root 运行'; exit 1; }
cd /opt/cdt-hub
systemctl is-active --quiet cdt-hub || { echo '请确认管理端 cdt-hub 正在运行'; exit 1; }
base=https://raw.githubusercontent.com/zwgwl258/aliyuncdt/844313a575cd7a744a2bf1a233cf875f9432c69f/v2
hash(){ sha256sum "$1" | cut -d' ' -f1; }
if [[ $(hash dispatch.py) == 1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6 && $(hash hub.py) == ce528fb82e1d174dc7d942845b2e70fa0df6c6f65eedcc06702417ea4ee8ddaf ]]; then
    echo '已是新版排队逻辑'; exit 0
fi
[[ $(hash dispatch.py) == e2b00d9e9638cd8aae0268e6569f05862cbda74e9b7672dde9bf6c4d93bf26a5 ]] || { echo '调度文件版本不匹配，未修改'; exit 1; }
case "$(hash hub.py)" in
    3f1d29f4c860cef3e5c46d5c69e231611df924c199bff1c4ed2c6bba270255d1|d2273005f6db7a4b4729a2bb8b98cef1de504a769a84e0907c69e14708d8bb7b) ;;
    *) echo '面板文件版本不匹配，未修改'; exit 1 ;;
esac
umask 077
backup=$(mktemp -d /opt/cdt-hub/queue-backup.XXXXXX)
cp -p hub.py dispatch.py "$backup/"
echo "备份目录：$backup"
for name in dispatch.py hub.py; do
    wget -O "$backup/$name.new" "$base/$name"
done
[[ $(hash "$backup/dispatch.py.new") == 1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6 && $(hash "$backup/hub.py.new") == ce528fb82e1d174dc7d942845b2e70fa0df6c6f65eedcc06702417ea4ee8ddaf ]] || { echo '校验失败，未修改'; exit 1; }
py=/usr/bin/python3
if [[ -x venv/bin/python ]]; then py=venv/bin/python; fi
"$py" -B -c 'import sys; [compile(open(f,"rb").read(),f,"exec") for f in sys.argv[1:]]' "$backup"/*.new
chmod 644 "$backup"/*.new
rollback(){
    trap - ERR
    cp -p "$backup/dispatch.py" "$backup/hub.py" .
    systemctl restart cdt-hub
    echo '升级失败，已恢复备份'
    exit 1
}
trap rollback ERR
mv "$backup/dispatch.py.new" dispatch.py
mv "$backup/hub.py.new" hub.py
systemctl restart cdt-hub
sleep 3
systemctl is-active --quiet cdt-hub
trap - ERR
echo '更新完成，请在面板选择「在线候补」'
