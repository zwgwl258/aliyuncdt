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
get 9942438c0fb4e0eb4ee976f9eb5d20d58eb763cb 48aeea9c15bd429a21c122d46720d7202fef573b86b474b5576f05972530025a node.sh
if ! bash node.sh <<< "$enrollment"; then exit 1; fi
unset enrollment
if ! (get f98bc524ebc3e3450de3cc1e6126d9bd2567fb13 1e74818ca5dbc1eaa98ad70eaa36c2f4220e6b8174c44724d79a63c6072bfec2 sk5-debian.sh && bash sk5-debian.sh </dev/null); then
    echo 'SK5 setup failed; node enrollment succeeded.' >&2
    exit 21
fi
