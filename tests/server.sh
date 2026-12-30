#!/usr/bin/env bash
# Run only on a disposable Linux CI VM. Do not run on a production server.
set -euo pipefail
[[ $EUID == 0 && ${CI:-} == true ]] || exit 1
D=$1
[[ $(readlink /proc/1/ns/net) != "$(readlink /proc/self/ns/net)" ]] || exit 1
ip link set lo up
cd "$D/releases/1.0.0.26151"
jq '.websocket.listen.wss=8443|.ip.interface="127.0.0.1"' "$D/server/appsettings.json" > "$D/local.json"
jq '.port=8443' "$D/server/profile.json" > "$D/local-profile.json"
./ppp --mode=server "--config=$D/local.json" --rt=no > "$D/smoke.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for attempt in 1 2 3 4; do
    sleep "$attempt"
    kill -0 "$pid"
    if python3 -I "$OLDPWD/lib/net.py" probe "$D/local-profile.json" 127.0.0.1 "$D/server/origin-ca.pem"; then
        echo 'PASS real upstream local server WSS'
        exit 0
    fi
done
exit 1
