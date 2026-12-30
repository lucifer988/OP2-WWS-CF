#!/usr/bin/env bash
set -eu
D=/var/lib/opp2cf
period() {
    if [[ -e $D/speed.enabled && -s $D/speed.json ]] && jq -e '.smart==true' "$D/speed.json" >/dev/null; then
        echo 60
    else
        echo 300
    fi
}
wait_seconds=$(period)
while sleep "$wait_seconds"; do
    started=$SECONDS
    /opt/opp2cf/manager.sh tick || echo '自动维护未完成，请检查日志' >&2
    wait_seconds=$(( $(period) - (SECONDS - started) ))
    if (( wait_seconds < 5 )); then wait_seconds=5; fi
done
