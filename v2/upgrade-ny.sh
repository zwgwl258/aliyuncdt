#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo '请以 root 运行'; exit 1; }
cd /opt/cdt-hub
systemctl is-active --quiet cdt-hub || { echo '请确认管理端 cdt-hub 正在运行'; exit 1; }
base=https://raw.githubusercontent.com/zwgwl258/aliyuncdt/aca7bffea3b328726546f05a4aa0c4ea15ab8156/v2
hash(){ sha256sum "$1" | cut -d' ' -f1; }
if [[ $(hash hub.py) == aa757f18135f52628605a30374ae66fe4b20024df571644b7a35acc4a9cdba6d && $(hash dispatch.py) == 057158979b875364cf22b6a95e4281fbee8690c938b842f5cfb145f30275dc84 && $(hash panel.html) == 91b6e6939984815af270c8f5d45e55a237f6374cc99d1d5a21344f373e6cbd66 && $(hash panel.js) == 9da8b56114152752a57c5e5f996df1066fb4bd4404184fd18dd2d43211ea4022 ]]; then echo '已支持每日流量和月底预测'; exit 0; fi
case "$(hash hub.py)" in
    aa757f18135f52628605a30374ae66fe4b20024df571644b7a35acc4a9cdba6d|8d8afe2126625549ec828b915bb99d8bbf8799730a527973fab4fe47dd2972e7|68daed7556374b761ebe2ff601217ef9ea05543551b3b68a47f2dfd8521c264d|fdada00c107b432b55c2e9dab59824fb19d1929ea7246173ac1d4fdc16ca330e|6a834b41a00cd6a20605cc42a61f26e0610ccee894318058f45fa11779129c65|a6bd66b9b0433813a3f639ff1f61f86df301783ecd6bdb7bbfdadd814296cd8f|a3fb07205a3e648b75af4f19216482222e595b077d52786cd2b0ca942a84d8e9|a306709aaa95930f7d7bc46156d77c48c59f89bd3364c0f795e2b82dedc884dc|23fb9af3fbb7395721a865dac4aa3e5d009daea03e646f555ebe475620477074|c711e62f6df3bfca59b9d4e6608533797bace4142d359a1ed58db87befeb6ba2|b3837a1802d29033a3d75bcd6a31718779375b4520e6d40aaf38688413330b09|da11df7be05941727b551ae9dabb1fb73540af1b4bda6a71af92bf5a26df9000|dd7c80a6865b7376ece1a4aa0eb66b7cdebe7c5457affcabe30662425798ea4e|b221149d4d745c7cdedd0e6b9cbc3445a7ead3ea7e5f6dcebd3600a7f91940f6|89fc1aafa6f2691521c383ad32ca22be03619f2d0298c2dbd8ae0966fd9d608f|f2dced0c352214314bc921639f432780357ac21eb3f7665719681d20b594dbf5|b12318e21ab7aa3e5d55809eeab35958791d1b5b1ffed71dbd9952d45e76868f|2fad4c9e0e4dae3ce7751bd8bf30f61bc2eacbb03f2475dfc1d29d487fd7b258|ff48f985435b142a28e287f412b9d7e28322f878fafe9432013fd7c985f1b3ad|612ae7a7cf148fe97555dc28446eb61ffe36b7633263d42deda9bd8325332cd2|1d6a59f94dea7973b4d4e17cfe27c6403c9a91f445811dee877e2473c94afca2|09fb2ad0907e41ddaf7f72f3a4da618d80132fd2541f3db137e669592632e201|ce528fb82e1d174dc7d942845b2e70fa0df6c6f65eedcc06702417ea4ee8ddaf|3f1d29f4c860cef3e5c46d5c69e231611df924c199bff1c4ed2c6bba270255d1|d2273005f6db7a4b4729a2bb8b98cef1de504a769a84e0907c69e14708d8bb7b ) ;;
    *) echo "hub.py 版本不符，未修改"; exit 1 ;;
esac
case "$(hash dispatch.py)" in
    057158979b875364cf22b6a95e4281fbee8690c938b842f5cfb145f30275dc84|bf0d922ecf12d8f9e5e1cc4e622fdcf2bda94496815a927f7a6dd6fbe3f262dc|483b0c9a183f90e3b7b7d85e2401fc1a67c7a1f2fd1c34784db3fbc7bf00db20|747586927cd7c35b358c60f90b54e71e9a6e40dbf141b5ccabb6e743d14a4fc5|33321cd5e0b7e7cad09bff862371a3b77226b48cd8ccef7fdfff272ee6d43316|ad5ff5153fe3331d65e47249617e8adf56270bcff2fbe1cce37758ca8a1cecc3|7c9d060707409fbd281318be4fd039611d4285a656c60844a10738e97558729f|1641e6b734b04ee5ce679fd6b2c7391b140f49b1828cb89fee225201ef74a5b6|e2b00d9e9638cd8aae0268e6569f05862cbda74e9b7672dde9bf6c4d93bf26a5 ) ;;
    *) echo "dispatch.py 版本不符，未修改"; exit 1 ;;
esac
case "$(hash panel.html)" in
    91b6e6939984815af270c8f5d45e55a237f6374cc99d1d5a21344f373e6cbd66|e389566bccec566f42dd8f7a89edc2de99246b9a6cdee8855f0ecf77905c0991|60ab2d9f0aed965de00e0a5ab686283f4ef891caec600f337301fa0cc7c27d4d|3090a4012fb112d89fb2b9281c29d07e283b92fd517912b5fe79bd82a2a9ea75|46b860f26bdc115566c75e1890f089cce52acd087bb7101e9f4ea56000c23945|3d1bfd0b27a6c8d6844edfc12727a69a8d028ef7c1b5d77e874bc3198f0af07d|8b6aa2e382d9d5fb5fca7a5c493fe519e19a05dc6e2a9bde4c782ef5aff717c4|5984a6c0cd1f65196f511ba4cbae772a18f332f6fc74490760db61050df01df3|f704fa24db9b98d5d51662cc68ea33fb1d0d8feee476922cd06b1e451e086886|57eab86a5b934366e717ad61784978c394600f7dae92c38fa92c4d484dfecac9|ef52ce639025c69a6d52f79f3805997527c5ddaa8b448beed6c9ad04e6157854|5d18968fd052fcef71a2b5ecdf810c6c0a760b12bc2e700ed896d3e4a502be88|5834debf4554b05c7774ca022039285eac0dff9955748898794b16374f397f81|b5dc0056876b753e28058593ca20dc1ace8185ec431f9a52b113e3b8fdaa1a4f|a9d07c1df4144f0acf0d9223de9e0ddb1e09f0053b9a977939b0343e4dfbde77|e9eb3f45d3b263423bdf78cc73dcf982351ead14718108939f0a9a2740cc5791|9f4d13bcddd850ecafc0ba9a49bf053c85ac19ec21ddb17fd97bc19aaec533fa ) ;;
    *) echo "panel.html 版本不符，未修改"; exit 1 ;;
esac
case "$(hash panel.js)" in
    9da8b56114152752a57c5e5f996df1066fb4bd4404184fd18dd2d43211ea4022|aabe4954320f6b1de6de674c0a7c26a4dacef883fff594376e13435e8e79ab9f|8634331fe5692784999b3e7e3097a8242fb0b88e586cc7748395ade004bcbad9|4c1bfc451876e690ddfe4258244c323236966aa8338ab03cdf6abd5524fe9220|f194c3034334373d71105586ad427e4ea919f6696b4d64e15f4411930f7577c0|c20317f35c4ddd603ba18862a508260c43824328516301ccc4c41f85e17e47f1|ac7454fbef785555fe11560c7dcbc25f0739c69f1338a16288eaec4066352e4b|9c3fa69b494ac58aa2e43819bd953a7dc205360e4ef1583aab45586730737af5|4f757441b107af8c05bffdc59865f24eb3f87d98b03416493db574c3ff18a58b|c2b5b869022cb624016762873eb9225267b9c9dbb28586af2638920962e117e7|1b90263a2be6d1fcb3367e3ddea1e814fcf36953d7a086db4cf12f9ed75c3dab|dc76ea8ded23fd752360e8fdb01a7949e65f9673f871e314a3f3722398888293 ) ;;
    *) echo "panel.js 版本不符，未修改"; exit 1 ;;
esac
umask 077
backup=$(mktemp -d /opt/cdt-hub/ny-backup.XXXXXX)
cp -p hub.py dispatch.py panel.html panel.js "$backup/"
echo "备份目录：$backup"
for name in dispatch.py hub.py panel.html panel.js; do
    wget -O "$backup/$name.new" "$base/$name"
done
[[ $(hash "$backup/hub.py.new") == aa757f18135f52628605a30374ae66fe4b20024df571644b7a35acc4a9cdba6d && $(hash "$backup/dispatch.py.new") == 057158979b875364cf22b6a95e4281fbee8690c938b842f5cfb145f30275dc84 && $(hash "$backup/panel.html.new") == 91b6e6939984815af270c8f5d45e55a237f6374cc99d1d5a21344f373e6cbd66 && $(hash "$backup/panel.js.new") == 9da8b56114152752a57c5e5f996df1066fb4bd4404184fd18dd2d43211ea4022 ]] || { echo '校验失败，未修改'; exit 1; }
py=/usr/bin/python3
if [[ -x venv/bin/python ]]; then py=venv/bin/python; fi
"$py" -B -c 'import sys; [compile(open(f,"rb").read(),f,"exec") for f in sys.argv[1:]]' "$backup"/*.py.new
chmod 644 "$backup"/*.new
rollback(){
    trap - ERR
    cp -p "$backup/dispatch.py" "$backup/hub.py" "$backup/panel.html" "$backup/panel.js" .
    systemctl restart cdt-hub
    echo '升级失败，已恢复备份'
    exit 1
}
trap rollback ERR
mv "$backup/dispatch.py.new" dispatch.py
mv "$backup/panel.html.new" panel.html
mv "$backup/panel.js.new" panel.js
mv "$backup/hub.py.new" hub.py
systemctl restart cdt-hub
sleep 3
systemctl is-active --quiet cdt-hub
trap - ERR
echo '管理端更新完成，已支持每日流量和月底预测'
