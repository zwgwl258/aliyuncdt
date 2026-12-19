#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo '请以 root 运行'; exit 1; }
cd /opt/cdt-hub
systemctl is-active --quiet cdt-hub || { echo '请确认管理端 cdt-hub 正在运行'; exit 1; }
base=https://raw.githubusercontent.com/zwgwl258/aliyuncdt/53622c82a3b5e1a7030bdaabfac25bdf39cc9bab/v2
hash(){ sha256sum "$1" | cut -d' ' -f1; }
if [[ $(hash dispatch.py) == 1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6 && $(hash hub.py) == 09fb2ad0907e41ddaf7f72f3a4da618d80132fd2541f3db137e669592632e201 && $(hash panel.html) == e9eb3f45d3b263423bdf78cc73dcf982351ead14718108939f0a9a2740cc5791 ]]; then
    echo '已支持修改密码'; exit 0
fi
[[ $(hash dispatch.py) == 1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6 || $(hash dispatch.py) == e2b00d9e9638cd8aae0268e6569f05862cbda74e9b7672dde9bf6c4d93bf26a5 ]] || { echo '调度文件版本不匹配，未修改'; exit 1; }
case "$(hash hub.py)" in
    ce528fb82e1d174dc7d942845b2e70fa0df6c6f65eedcc06702417ea4ee8ddaf|3f1d29f4c860cef3e5c46d5c69e231611df924c199bff1c4ed2c6bba270255d1|d2273005f6db7a4b4729a2bb8b98cef1de504a769a84e0907c69e14708d8bb7b) ;;
    *) echo '面板文件版本不匹配，未修改'; exit 1 ;;
esac
[[ $(hash panel.html) == 9f4d13bcddd850ecafc0ba9a49bf053c85ac19ec21ddb17fd97bc19aaec533fa ]] || { echo '面板模板不匹配，未修改'; exit 1; }
umask 077
backup=$(mktemp -d /opt/cdt-hub/panel-backup.XXXXXX)
cp -p hub.py dispatch.py panel.html "$backup/"
echo "备份目录：$backup"
for name in dispatch.py hub.py panel.html; do
    wget -O "$backup/$name.new" "$base/$name"
done
[[ $(hash "$backup/dispatch.py.new") == 1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6 && $(hash "$backup/hub.py.new") == 09fb2ad0907e41ddaf7f72f3a4da618d80132fd2541f3db137e669592632e201 && $(hash "$backup/panel.html.new") == e9eb3f45d3b263423bdf78cc73dcf982351ead14718108939f0a9a2740cc5791 ]] || { echo '校验失败，未修改'; exit 1; }
py=/usr/bin/python3
if [[ -x venv/bin/python ]]; then py=venv/bin/python; fi
"$py" -B -c 'import sys; [compile(open(f,"rb").read(),f,"exec") for f in sys.argv[1:]]' "$backup"/*.py.new
chmod 644 "$backup"/*.new
rollback(){
    trap - ERR
    cp -p "$backup/dispatch.py" "$backup/hub.py" "$backup/panel.html" .
    systemctl restart cdt-hub
    echo '升级失败，已恢复备份'
    exit 1
}
trap rollback ERR
mv "$backup/dispatch.py.new" dispatch.py
mv "$backup/panel.html.new" panel.html
mv "$backup/hub.py.new" hub.py
systemctl restart cdt-hub
sleep 3
systemctl is-active --quiet cdt-hub
trap - ERR
echo '更新完成，请在面板选择「修改密码」'
