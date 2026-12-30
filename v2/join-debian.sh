#!/bin/bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run as root'; exit 1; }
IFS= read -r enrollment
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
cd "$dir"
raw=https://raw.githubusercontent.com/zwgwl258/aliyuncdt
get(){
    wget -qO "$3" "$raw/$1/v2/$3" &&
        printf '%s  %s\n' "$2" "$3" | sha256sum -c -
}
get aaf4f30accc9eb285a3b3d0117d7ebf10681f97b 9276201d84b972d7953065cf7f9a72074a8b429a27fe1988bc23a19a681a0963 node.sh
if ! bash node.sh <<< "$enrollment"; then exit 1; fi
unset enrollment
if ! (get 672807c50a9fab43948adbab4e6a33fcaf040775 3593943491ce7103f098205d93fa1db1802ff68e8335d81bb8f1b4a9ec4d85a1 sk5-debian.sh && bash sk5-debian.sh </dev/null); then
    echo 'SK5 setup failed; node enrollment succeeded.' >&2
    exit 21
fi
