#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset SSLKEYLOGFILE PYTHONPATH
BASE=/opt/opp2cf
D=/var/lib/opp2cf
CUR=$D/current
source "$BASE/lib/platform.sh"
source "$BASE/lib/config.sh"
source "$BASE/lib/guard.sh"
if [[ ${1:-} == clean ]]; then clear_guard; exit 0; fi
[[ ! -f $D/paused ]] || die '已暂停，使用 opp2cf 12 恢复'
if [[ -e $D/pending.json ]]; then
    exec 7<>"$D/activating.lock"
    if flock -n 7; then die '存在中断事务，请运行 opp2cf recover'; fi
    exec 7>&-
fi
loc=$(readlink -f "$CUR")
[[ ${loc%/*} == "$D/gens" ]] || die '当前配置路径错误'
profile_check "$loc/profile.json"
check_transport "$loc/profile.json"
role=$(value role)
version=$(value version)
cd "$D/releases/$version"
verify_release . "$version"
# Also covers changes to the installed template and legacy client configurations.
test_file=$(mktemp "$D/.verify.XXXXXX")
trap 'rm -f -- "$test_file"' EXIT
render "$loc" "$role" base.json "$test_file"
cmp -s "$test_file" "$loc/appsettings.json" || die '运行配置与参数不一致，请重新激活配置'
rm -f -- "$test_file"
trap - EXIT
options=()
if [[ $role == server ]]; then
    free_port "$(value port)"
    if [[ $(value proto) == wss ]]; then free_port 20080; fi
else
    client_preflight
    free_port 11080
    if [[ $(value proto) == wss ]]; then free_port 11081; fi
    options=(--tun=opp2tun --tun-host=no --tun-static=no --tun-protect=no --vbgp=no)
fi
guard install "$loc"
exec python3 -IB "$BASE/lib/supervise.py" "${options[@]}"
