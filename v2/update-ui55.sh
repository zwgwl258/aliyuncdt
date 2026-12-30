#!/bin/bash
set -eu
cd /opt/cdt-hub
old=04d91592084282631b0950a87419fb7dc725d9d8b609891714d05e559677fd51
new=6f2e522c3f0925f6fe3353a58b31c17648940f64126057b9b747da8df5f96ef6
check(){ echo "$1  $2" | sha256sum -c -; }
if [ "${1:-}" = rollback ]; then
  check "$new" panel.html
  check "$old" panel.html.ui54.bak
  cp -p panel.html.ui54.bak panel.html.rollback.$$
  mv panel.html.rollback.$$ panel.html
  systemctl restart cdt-hub
  exit
fi
check "$old" panel.html
systemctl is-active --quiet cdt-hub
tmp=$(mktemp ./panel.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cp -p panel.html "$tmp"
python3 - "$tmp" <<'PY'
import sys,pathlib
p=pathlib.Path(sys.argv[1])
css="""/* UI55 */
#cloud.fleet [data-open^="cloud"]:not([data-open="cloudAdd"]){background:white;color:#244456;border:1px solid #cddde5}
#cloud.fleet [data-open^="cloud"]:not([data-open="cloudAdd"]):hover{background:#e8f7f3;border-color:#168575;color:#086758}
#cloud.fleet [data-open^="cloud"],#cloud.fleet dialog button{min-height:36px;border-radius:8px;font-weight:600}
#cloud.fleet dialog{padding:0 24px 22px;box-shadow:0 20px 70px #0f2c4040;line-height:1.65;overflow-wrap:anywhere;background:white;color:#17354e}
#cloud.fleet dialog::backdrop{background:#102e4066}
#cloud.fleet dialog>.line{margin:0 -24px 18px;padding:15px 24px;background:#f6fafb;border-bottom:1px solid #deeaef;display:flex;align-items:center;justify-content:space-between}
#cloud.fleet dialog h2{margin:0;font-size:18px;border-left:4px solid #098673;padding-left:10px;line-height:1.2}
#cloud.fleet dialog [data-dismiss]{background:white;border:1px solid #d4e2ea;color:#436072;min-height:32px;padding:4px 11px}
#cloud.fleet dialog small:empty{display:none}
#cloud.fleet dialog p{font-size:13px;color:#486374;margin:0 0 14px;padding:0}
#cloud.fleet dialog p.note{background:#eff8f7;border-left:3px solid #59b5a6;border-radius:6px;padding:10px 13px}
#cloud.fleet :is(#cloudAuto,#cloudIngress) p.note{color:#85501b;background:#fff7e9;border-color:#e7ab4a;margin-top:14px}
#cloud.fleet dialog label{font-size:13px;font-weight:600;color:#334f61;min-width:0}
#cloud.fleet dialog :is(input:not([type=checkbox]),textarea){box-sizing:border-box;margin-top:5px;border:1px solid #cadbe4;border-radius:8px;padding:9px 11px;font-size:14px;background:#fbfdfe;color:#193849;width:100%}
#cloud.fleet dialog textarea{resize:vertical;line-height:1.65;display:block}
#cloud.fleet dialog :is(input,textarea,button):focus-visible{outline:3px solid #99ddd3;outline-offset:2px}
#cloud.fleet dialog input[type=checkbox]{accent-color:#087664;margin:0 8px 2px 0}
#cloud.fleet dialog form>button[name=action]{display:block;justify-self:end;margin:18px 0 0 auto;padding:9px 18px}
#cloud.fleet #cloudAuto .fields{grid-template-columns:1fr 180px;align-items:center;background:#f6f9fb;border:1px solid #dfebf0;padding:10px 14px;border-radius:10px;gap:8px}
#cloud.fleet #cloudAuto .fields label:last-child{display:flex;align-items:center;justify-content:space-between;font-weight:400}
#cloud.fleet #cloudAuto input[type=number]{width:74px;margin:0;padding:7px}
#cloud.fleet #cloudAdd form{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
#cloud.fleet #cloudAdd form>:nth-last-child(-n+3){grid-column:1/-1}
#cloud.fleet #cloudAdd form>button{margin-top:4px}
@media(max-width:600px){
#cloud.fleet>.line:first-child>.tools:last-child{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));width:100%}
#cloud.fleet [data-open^="cloud"]{max-width:none;padding:7px 3px;white-space:normal}
#cloud.fleet #cloudAuto .fields,#cloud.fleet #cloudAdd form{grid-template-columns:1fr}
#cloud.fleet dialog form>button[name=action]{width:100%}
}
"""
p.write_bytes(p.read_bytes().replace(b'</style>',css.encode()+b'</style>'))
PY
check "$new" "$tmp"
cp -p panel.html panel.html.ui54.bak
mv "$tmp" panel.html
if systemctl restart cdt-hub && sleep 3 && systemctl is-active --quiet cdt-hub; then
 echo "UI55 OK"
else
 echo "Restart failed, restoring UI54"
 cp -p panel.html.ui54.bak "$tmp"
 mv "$tmp" panel.html
 systemctl restart cdt-hub
 exit 1
fi
