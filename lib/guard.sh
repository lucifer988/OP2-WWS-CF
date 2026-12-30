#!/usr/bin/env bash
guard() {
    python3 -IB "$BASE/lib/guard.py" "$1" "$D" "${2:-$CUR}/profile.json" "${2:-$CUR}/cf-ips.json"
}
owned_table() { guard status; }
clear_guard() { guard clear; }
free_port() {
    local used
    used=$(ss -H -lnt "sport = :$1") || die '无法查询监听端口'
    [[ -z $used ]] || die "端口 $1 已被占用"
}
fetch_ranges() {
    download https://api.cloudflare.com/client/v4/ips "$TMP/ips"
    jq -e 'select(.success==true)|.result' "$TMP/ips" > "$TMP/api-ranges"
    python3 -IB "$BASE/lib/guard.py" ranges "$TMP/api-ranges" > "$TMP/ranges"
}
refresh_ranges() {
    fetch_ranges
    if ! cmp -s "$TMP/ranges" "$CUR/cf-ips.json"; then
        stage
        cp "$TMP/ranges" "$NEXT/cf-ips.json"
        echo 'Cloudflare 回源网段已更新，重新加载配置'
        activate
    fi
}
