#!/usr/bin/env bash
# No native PPP executable or public network required. The empty template
# exercises rendering in the simulated transaction test only.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
BASE=$PWD
source lib/platform.sh
source lib/config.sh
source lib/service.sh
PIN=1.0.0.26151
D=$(mktemp -d)
D=$(readlink -f "$D")
trap 'rm -rf -- "$D"' EXIT
TMP="$D/tmp"
CUR="$D/current"
NEXT="$D/server"
mkdir -p "$D"/{server,client,gens,tmp} "$D/releases/$PIN"
echo '{}' > "$D/releases/$PIN/base.json"
for f in *.sh lib/*.sh tests/*.sh; do bash -n "$f"; done
for f in templates/*.openrc; do sh -n "$f"; done
bash manager.sh --menu-preview > "$TMP/menu"
for n in $(seq -w 1 23); do grep -q " $n  " "$TMP/menu"; done
make_profile vpn.example.com 1.2.3.4
ln -s "$NEXT" "$CUR"
export_client >/dev/null
cp "$D"/export.* "$D/client/profile.json"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$NEXT/origin.key" -subj /CN=vpn.example.com \
    -addext 'subjectAltName=DNS:vpn.example.com,DNS:backup.example.com' -out "$NEXT/origin.pem" -days 5 2>/dev/null
cp "$NEXT/origin.pem" "$NEXT/origin-ca.pem"
for test in net hardening speed performance smart boost diagnostic peak; do
    args=()
    case "$test" in net|hardening|boost|diagnostic|peak) args=("$D");; esac
    "${PYTHON:-python3}" -IB "tests/${test}_test.py" "${args[@]}"
done
for test in units cloud health peak transaction; do
    bash "tests/$test.sh" "$D"
done
echo 'PASS offline tests (no native OpenPPP2 or production network)'
