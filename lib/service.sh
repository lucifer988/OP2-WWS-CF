#!/usr/bin/env bash
service_action() {
    local op=$1 svc=${2:-opp2cf}
    if [[ $INIT == systemd ]]; then
        case "$op" in
            active) systemctl is-active --quiet "$svc.service" ;;
            enabled) systemctl is-enabled --quiet "$svc.service" ;;
            enable|disable) systemctl "$op" "$svc.service" ;;
            status) systemctl --no-pager --full status "$svc.service" ;;
            logs) journalctl -u "$svc.service" -n 80 -f ;;
            *) systemctl "$op" "$svc.service" ;;
        esac
    else
        case "$op" in
            active) rc-service "$svc" status >/dev/null 2>&1 ;;
            enabled) [[ -L /etc/runlevels/default/$svc ]] ;;
            enable) rc-update add "$svc" default ;;
            disable) rc-update del "$svc" default ;;
            logs) tail -n 80 -F "$D/$svc.log" ;;
            *) rc-service "$svc" "$op" 8>&- 9>&- ;;
        esac
    fi
}
unit_path() {
    if [[ $INIT == systemd ]]; then echo "/etc/systemd/system/$1.service"
    else echo "/etc/init.d/$1"; fi
}
install_units() {
    local svc file mode
    for svc in opp2cf opp2cf-watch; do
        file=$(unit_path "$svc")
        [[ ! -L $file ]] || die "同名服务是符号链接 $file"
        [[ ! -e $file ]] || cmp -s "$BASE/templates/$svc.$INIT" "$file" || die "已有同名服务 $file，拒绝覆盖"
    done
    mode=644
    if [[ $INIT == openrc ]]; then mode=755; fi
    for svc in opp2cf opp2cf-watch; do
        install -m "$mode" "$BASE/templates/$svc.$INIT" "$(unit_path "$svc")"
    done
    if [[ $INIT == systemd ]]; then systemctl daemon-reload; fi
}
probe_edge() {
    timeout 15 python3 -I "$BASE/lib/net.py" probe "$CUR/profile.json" "$(value edge)"
}
probe_local() {
    local ca=()
    if [[ $(value proto) == wss ]] && ! direct_mode "$CUR"; then ca=("$CUR/origin-ca.pem"); fi
    timeout 12 python3 -I "$BASE/lib/net.py" probe "$CUR/profile.json" 127.0.0.1 "${ca[@]}"
}
tunnel_ok() {
    if direct_mode "$CUR"; then
        local url=https://www.debian.org/
        if [[ -s $D/health-url ]]; then
            url=$(cat "$D/health-url") || return 1
            [[ $url =~ ^https://[a-zA-Z0-9.-]+(/[a-zA-Z0-9._/-]*)?$ ]] || return 1
        fi
        curl -q --noproxy '' --proxy socks5h://127.0.0.1:11080 --connect-timeout 5 --max-time 12 \
            --proto '=https' --max-filesize 2097152 -fsS -o /dev/null -w '%{http_code}' "$url" | grep -Eq '^2[0-9][0-9]$' || return 1
        # A bare return inside an EXIT trap inherits the original failing status.
        return 0
    fi
    curl -q --noproxy '' --proxy socks5h://127.0.0.1:11080 --connect-timeout 5 --max-time 10 \
        -fsS 'https://www.cloudflare.com/cdn-cgi/trace' | grep '^ip=' >/dev/null
}
healthy() {
    service_action active || return 1
    guard status || return 1
    if [[ $(value role) == server ]]; then
        probe_local
    else
        tunnel_ok
    fi
}
wait_healthy() {
    local attempt
    for attempt in 1 2 3 4 5 6; do
        sleep "$attempt"
        if healthy >"$TMP/health.log" 2>&1; then return 0; fi
    done
    cat "$TMP/health.log" >&2
    return 1
}
stage() {
    NEXT=$(mktemp -d "$D/gens/XXXXXXXXXXXX")
    if [[ -L $CUR ]]; then
        profile_check "$CUR/profile.json"
        cp -a "$CUR/." "$NEXT/"
    fi
}
point_to() {
    rm -f "$TMP/new-link" && ln -s "$1" "$TMP/new-link" && mv -Tf "$TMP/new-link" "$CUR"
}
# Commit the journal before stopping a running instance. A surviving journal
# always means that the previous generation is the last committed version.
begin_activation() {
    local was_paused=0
    if [[ -e $D/paused ]]; then was_paused=1; fi
    exec 8>"$D/activating.lock"
    flock -n 8 || die '另一项配置事务仍在运行'
    jq -n --arg old "$OLD" --arg new "$NEXT" --argjson up "$WAS_UP" --argjson paused "$was_paused" \
        '{old:$old,new:$new,up:$up,paused:$paused}' > "$TMP/transaction"
    mv -T "$TMP/transaction" "$D/pending.json"
    PENDING=1
    sync -f "$D"
}
rollback() {
    local old new up paused journal="$D/pending.json" link
    [[ -f $journal ]] || return 0
    old=$(jq -er '.old|strings' "$journal") || return 1
    new=$(jq -er '.new|strings' "$journal") || return 1
    up=$(jq -er '.up|numbers' "$journal") || return 1
    paused=$(jq -er '.paused|numbers' "$journal") || return 1
    link=$(readlink "$CUR" || :)
    [[ $link == "$new" || $link == "$old" ]] || return 1
    [[ ${new%/*} == "$D/gens" && ${new##*/} =~ ^[a-zA-Z0-9]{12}$ ]] || return 1
    if [[ -n $old ]]; then
        [[ ${old%/*} == "$D/gens" && ${old##*/} =~ ^[a-zA-Z0-9]{12}$ && -f $old/profile.json ]] || return 1
    fi
    if [[ $INIT == systemd ]] || service_action active; then service_action stop || return 1; fi
    if [[ $paused == 1 ]]; then touch "$D/paused" || return 1
    else rm -f "$D/paused" || return 1; fi
    if [[ -n $old ]]; then
        point_to "$old" || return 1
    else
        rm -f "$CUR" || return 1
        service_action disable >/dev/null 2>&1 || echo '请核对开机项' >&2
    fi
    sync -f "$D" || return 1
    rm -f "$journal" || return 1
    if [[ $up == 1 && $paused == 0 && -n $old ]]; then
        if [[ $INIT == systemd ]]; then systemctl reset-failed opp2cf.service >/dev/null 2>&1 || :; fi
        if ! service_action start || ! wait_healthy; then
            echo '旧配置已恢复，健康检查仍失败，请查日志' >&2
            return 1
        fi
        echo '旧配置已恢复，健康检查通过' >&2
    fi
}
cleanup() {
    local code=$?
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    if [[ ${PENDING:-0} == 1 ]]; then
        echo '新配置未通过，正在回滚本机版本与配置…' >&2
        rollback || echo '回滚未完全成功，检查日志和 opp2cf recover' >&2
        code=1
    fi
    if [[ $code != 0 && -n ${NEXT:-} && -s $NEXT/origin.id && -s $NEXT/origin.key ]] &&
            ! cmp -s "$NEXT/origin.id" "$CUR/origin.id"; then
        echo "已签发但未启用的证书保留在 $NEXT，请检查并按需撤销" >&2
        NEXT=
    fi
    if [[ -n ${NEXT:-} && ${NEXT%/*} == "$D/gens" && $(readlink "$CUR") != "$NEXT" && ! -f $D/pending.json ]]; then
        rm -rf -- "$NEXT"
    fi
    rm -rf -- "$TMP"
    exit "$code"
}
prepare_generation() {
    local role version bin
    profile_check "$NEXT/profile.json"
    check_transport "$NEXT/profile.json"
    role=$(next_value role)
    version=$(next_value version)
    bin="$D/releases/$version"
    check_bin "$bin" "$version"
    if [[ $role == server && $(next_value proto) == wss ]]; then
        check_certificate "$NEXT" "$(next_value host)"
        if [[ ! -f $NEXT/cf-ips.json ]] && ! direct_mode "$NEXT"; then
            fetch_ranges
            cp "$TMP/ranges" "$NEXT/cf-ips.json"
        fi
    fi
    init_performance "$NEXT"
    render "$NEXT" "$role" "$bin/base.json" "$NEXT/appsettings.json"
    guard check "$NEXT"
}
activate() {
    local role version
    prepare_generation
    role=$(next_value role)
    version=$(next_value version)
    OLD=$(readlink "$CUR" || :)
    WAS_UP=0
    if service_action active; then WAS_UP=1; fi
    begin_activation
    if [[ $WAS_UP == 1 || $INIT == systemd ]]; then service_action stop; fi
    point_to "$NEXT"
    rm -f "$D/paused"
    service_action start
    wait_healthy || die '新配置未通过健康检查'
    if [[ ${POST_SPEED_CHECK:-0} == 1 ]]; then
        timeout -k 5 540 python3 -IB "$BASE/lib/selector.py" confirm "$D" ||
            die '新入口复测未通过，恢复原配置'
    fi
    if [[ -z $OLD ]]; then service_action enable; fi
    sync -f "$D"
    rm -f "$D/pending.json"
    PENDING=0
    NEXT=
    exec 8>&-
    sync -f "$D"
    echo "已启用 $role $version；上一份配置 ${OLD:-无}"
}
snapshot() {
    [[ -f $CUR/profile.json ]] || die '没有实例'
    stage
    echo "本机备份 ID：${NEXT##*/}"
    NEXT=
}
restore() {
    local id source_dir
    for source_dir in "$D"/gens/*; do
        [[ -f $source_dir/profile.json ]] || continue
        printf '%s  %s  ' "${source_dir##*/}" "$(date -r "$source_dir/profile.json" '+%F %R')"
        jq -r '[.version,.role,.host,.proto,.port]|@tsv' "$source_dir/profile.json"
    done
    id=$(ask '输入要恢复的备份 ID')
    [[ $id =~ ^[A-Za-z0-9]{12}$ && -f $D/gens/$id/profile.json ]] || die '无效 ID'
    source_dir="$D/gens/$id"
    [[ ! -L $source_dir ]] || die '备份路径无效'
    profile_check "$source_dir/profile.json"
    require_role "$(jq -er .role "$source_dir/profile.json")"
    confirm '恢复本机配置及版本并启动，CF 远端设置不会改变。'
    NEXT=$(mktemp -d "$D/gens/XXXXXXXXXXXX")
    cp -a "$source_dir/." "$NEXT/"
    activate
}
