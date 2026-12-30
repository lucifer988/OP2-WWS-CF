#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
BASE=$PWD
source lib/platform.sh
source lib/config.sh
source lib/service.sh
source lib/cloudflare.sh
source lib/direct.sh
source lib/edge.sh
source lib/actions.sh
source lib/guard.sh
PIN=1.0.0.26151
D=$(mktemp -d)
D=$(readlink -f "$D")
trap 'rm -rf -- "$D"' EXIT
TMP="$D/tmp"
CUR="$D/current"
AUTH="$D/auth"
NEXT="$D/server"
mkdir -p "$D"/{server,client,gens,tmp,releases}
for f in *.sh lib/*.sh tests/*.sh; do bash -n "$f"; done
for f in templates/*.openrc; do sh -n "$f"; done
bash manager.sh --menu-preview > "$TMP/menu"
for n in $(seq -w 1 23); do grep -q " $n  " "$TMP/menu"; done
[[ $(arch_name arm64) == aarch64 && $(arch_name x86_64) == amd64 ]]
if arch_name i386; then exit 1; fi
for name in debian ubuntu rocky almalinux centos fedora alpine arch opensuse-leap gentoo devuan; do
    package_family "$name" >/dev/null
done
echo 'PASS menu, syntax, architecture and package selection'
arch=$(arch_name "$(uname -m)")
archive=${1:-}
if [[ -z $archive ]]; then
    archive="$D/release.zip"
    download "https://github.com/liulilittle/openppp2/releases/download/$PIN/openppp2-linux-$arch.zip" "$archive"
fi
pkg="$D/releases/$PIN"
unpack_release "$archive" "$pkg" "$(pinned_sha "$arch")"
if verify_file "$archive" invalid; then exit 1; fi
[[ ! -f $pkg/starrylink.net.key ]]
if [[ ${NO_EXEC:-0} != 1 ]]; then check_bin "$pkg" "$PIN"; echo 'PASS native help'; fi
make_profile vpn.example.com 1.2.3.4
ln -s "$NEXT" "$CUR"
render "$NEXT" server "$pkg/base.json" "$NEXT/appsettings.json"
jq -e '.websocket.listen=={"ws":20080,"wss":443} and .udp.listen.port==0 and
    .tcp.listen.port==0 and (.websocket|has("verify-peer")|not) and
    .websocket.ssl["verify-peer"]==true and .client.mappings==[] and .client.routes==[]' "$NEXT/appsettings.json" >/dev/null
export_client > /dev/null
cp "$D"/export.* "$D/client/profile.json"
[[ $(stat -c %a "$D"/export.*) == 600 ]]
NEXT="$D/client"
change_profile '.edge="104.16.0.1"'
render "$NEXT" client "$pkg/base.json" "$NEXT/appsettings.json"
jq -e --slurpfile s "$CUR/appsettings.json" '.key==$s[0].key and .client.guid!=$s[0].client.guid and
    .client.server=="ws://vpn.example.com[127.0.0.1]:11081/tun" and
    .websocket.ssl["certificate-key-file"]=="" and .concurrent>=2 and .client.bandwidth==0 and .client["socks-proxy"].port==11080' "$NEXT/appsettings.json" >/dev/null
cp "$D"/export.* "$D/client/profile.json"
for mode in ws tcp; do
    mkdir "$D/$mode"
    jq --arg m "$mode" '.proto=$m|.port=2082' "$CUR/profile.json" > "$D/$mode/profile.json"
    render "$D/$mode" server "$pkg/base.json" "$TMP/$mode"
done
jq -e '.tcp.listen.port==2082 and .websocket.listen.ws==0' "$TMP/tcp" >/dev/null
jq -e '.websocket.listen.ws==2082 and .websocket.listen.wss==0' "$TMP/ws" >/dev/null
if (check_transport "$D/ws/profile.json") 2>/dev/null; then exit 1; fi
check_transport "$D/client/profile.json"
mkdir "$D/direct"
jq '.schema=2|.mode="direct"' "$D/server/profile.json" > "$D/direct/profile.json"
render "$D/direct" server "$pkg/base.json" "$D/direct/appsettings.json"
jq -e '.websocket.listen.wss==443' "$D/direct/appsettings.json" >/dev/null
cp "$pkg/base.json" "$TMP/clean"
printf ' ' >> "$pkg/base.json"
if (verify_release "$pkg") 2>/dev/null; then exit 1; fi
cp "$pkg/files.sha256" "$TMP/list"
(cd "$pkg"; sha256sum ppp base.json cacert.pem > files.sha256)
if (verify_release "$pkg") 2>/dev/null; then exit 1; fi
mv "$TMP/list" "$pkg/files.sha256"
mv "$TMP/clean" "$pkg/base.json"
verify_release "$pkg"
echo 'PASS release integrity, WSS default, server/client rendering, export and secrets'
NEXT="$D/server"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$NEXT/origin.key" -subj /CN=vpn.example.com \
    -addext 'subjectAltName=DNS:vpn.example.com,DNS:backup.example.com' -out "$NEXT/origin.pem" -days 5 2>/dev/null
cp "$NEXT/origin.pem" "$NEXT/origin-ca.pem"
check_certificate "$NEXT" vpn.example.com
python3 -IB tests/net_test.py "$D"
python3 -IB tests/hardening_test.py "$D"
python3 -IB tests/speed_test.py
python3 -IB tests/performance_test.py
python3 -IB tests/smart_test.py
python3 -IB tests/boost_test.py "$D"
python3 -IB tests/diagnostic_test.py "$D"
python3 -IB tests/peak_test.py "$D"
echo '[{"ms":45,"ip":"104.16.0.1"},{"ms":60,"ip":"104.16.0.2"},{"ms":90,"ip":"104.16.0.3"}]' > "$TMP/edges"
[[ $(choose_ip 104.16.0.2 0 "$TMP/edges") == "" ]]
[[ $(choose_ip 104.16.0.3 0 "$TMP/edges") == 104.16.0.1 ]]
[[ $(choose_ip 104.16.0.1 3 "$TMP/edges") == 104.16.0.2 ]]
echo 'PASS improvement threshold, failover ordering'
bash tests/units.sh "$D"
bash tests/cloud.sh "$D"
bash tests/health.sh "$D"
bash tests/peak.sh "$D"
echo "PASS rollback health status inside EXIT trap"
bash tests/transaction.sh "$D"
if [[ ${SMOKE_SERVER:-0} == 1 ]]; then unshare --net bash tests/server.sh "$D"; fi
echo 'ALL SELECTED TESTS PASSED'
