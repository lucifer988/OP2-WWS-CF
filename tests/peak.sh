#!/usr/bin/env bash
# Exercise the real menu actions and scheduled decision without an installed
# service, an external lookup, or a bandwidth test.
set -euo pipefail
source lib/platform.sh
source lib/config.sh
source lib/direct.sh
source lib/edge.sh
source lib/perf.sh
source lib/monitor.sh
BASE=$PWD
D=$1/peak-client
CUR=$D/current
TMP=$D/tmp
mkdir -p "$CUR" "$TMP"
cp "$1/client/profile.json" "$CUR/profile.json"
echo '{"lanes":2,"doh":false,"network_label":"lab"}' > "$D/speed.json"
service_action() {
    if [[ ${2:-} != opp2cf-watch ]]; then [[ $1 == active ]]; return; fi
    case "$1" in
        active) [[ -f $D/running ]] ;;
        start) touch "$D/running" ;;
        stop) rm -f "$D/running" ;;
        enable|disable) : ;;
        *) return 2 ;;
    esac
}
healthy() { return 0; }
speed_run() { echo "$1" >> "$D/jobs"; }
smart_menu <<< $'12\nYES'
jq -e '.peak and .smart and .boost and (.lanes==4) and (.daily_mib==1048576)' "$D/speed.json" >/dev/null
[[ -f $D/speed.enabled && -f $D/running && $(cat "$D/jobs") == optimize ]]
if (disable_smart boost) 2>/dev/null; then exit 1; fi
[[ -f $D/running ]]
echo 0 > "$D/speed.next"
tick
[[ $(grep -c '^optimize$' "$D/jobs") == 2 ]]
smart_status > "$TMP/status"
grep -q '客户端自动任务运行中' "$TMP/status"
smart_menu <<< 13
[[ ! -f $D/speed.enabled && ! -e $D/running ]]
jq -e '(.lanes==2) and (.doh==false) and (.peak==null)' "$D/speed.json" >/dev/null
echo 'PASS peak menu, scheduled comparison, stop and restore'
