#!/usr/bin/env bash
set -euo pipefail
source lib/platform.sh
source lib/config.sh
source lib/cloudflare.sh
source lib/direct.sh
source lib/service.sh
source lib/actions.sh
source lib/edge.sh
source lib/monitor.sh
BASE=$PWD
INIT=openrc
guard() { [[ $1 == check ]]; }
fetch_ranges() { echo '{"ipv4_cidrs":["104.16.0.0/13"]}' > "$TMP/ranges"; }
D=$1
CUR="$D/current"
TMP="$D/tmp-transaction"
mkdir "$TMP"
mv "$D/server" "$D/gens/oldserver001"
point_to "$D/gens/oldserver001"
service_action() { echo "$1" >> "$D/service.log"; }
wait_healthy() { [[ $(readlink "$CUR") == "$D/gens/oldserver001" ]]; }
check_bin() { :; }
set +e
(
    set -e
    trap cleanup EXIT
    stage
    change_profile '.port=8443'
    activate
) > "$D/transaction.log" 2>&1
code=$?
cat "$D/transaction.log"
set -e
[[ $code != 0 && $(readlink "$CUR") == "$D/gens/oldserver001" ]]
grep -q '回滚' "$D/transaction.log"
[[ $(grep -c '^start' "$D/service.log") == 2 ]]
[[ $(value port) == 443 ]]
if (fresh) 2>/dev/null; then exit 1; fi
mkdir "$TMP"
wait_healthy() { return 0; }
stage
change_profile '.port=8443'
activate
[[ $(value port) == 8443 ]]
snapshot
[[ $(find "$D/gens" -name profile.json | wc -l) == 3 ]]
echo 'PASS simulated failure recovery, activation, repeat install refusal and snapshot'
point_to "$D/client"
healthy() { return 1; }
rank_edges() { echo '[{"ms":20,"ip":"104.16.0.3"}]' > "$D/ranked.json"; }
tick
tick
[[ $(value edge) == "" && $(cat "$D/failures") == 2 ]]
tick
[[ $(value edge) == 104.16.0.3 && $(cat "$D/failures") == 0 ]]
(
    touch "$D/speed.enabled"
    echo '{"smart":true}' > "$D/speed.json"
    edge_ranges() { return 0; }
    select_edge() {
        [[ $1 == discover ]] || return 1
        echo '[{"ms":55,"ip":"104.16.0.7"}]' > "$D/ranked.json"
    }
    tick
    tick
    [[ $(value edge) == 104.16.0.3 && $(cat "$D/failures") == 2 ]]
    tick
    [[ $(value edge) == 104.16.0.7 && $(cat "$D/failures") == 0 ]]
    [[ $(cat "$D/speed.next") -gt $(date +%s) ]]
    select_edge() { return 1; }
    echo '[{"ms":55,"ip":"104.16.0.9"}]' > "$D/ranked.json"
    smart_recover
    [[ $(value edge) == 104.16.0.7 && $(tail -n1 "$D/service.log") == restart ]]
    echo 'PASS smart emergency discovery and stale-list rejection'
)
point_to "$D/gens/oldserver001"
echo 'PASS simulated three failures and switch'
service_action() { echo "$1" >> "$D/service.log"; }
snapshot_id=$(find "$D/gens" -name profile.json | while read -r f; do
    if [[ $(jq -r .port "$f") == 8443 && $(jq -r .role "$f") == server ]]; then basename "$(dirname "$f")"; fi
done | sort | head -n1)
restore <<< "$(printf '%s\nYES' "$snapshot_id")"
[[ $(value port) == 8443 && $(value role) == server ]]
echo 'PASS snapshot restore'

OLD=$(readlink "$CUR")
WAS_UP=1
stage
change_profile '.port=443'
begin_activation
point_to "$NEXT"
exec 8>&-
[[ -s $D/pending.json && $(value port) == 443 ]]
rollback
[[ ! -e $D/pending.json && $(readlink "$CUR") == "$OLD" && $(value port) == 8443 ]]
echo 'PASS recovery from an interrupted transaction'
