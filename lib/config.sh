#!/usr/bin/env bash
# 密钥和凭据只经过文件、stdin 及非导出的变量。
profile_check() {
    python3 -I "$BASE/lib/net.py" validate "$1"
}
make_profile() {
    local host=$1 origin=$2
    openssl rand -hex 24 > "$TMP/k1"
    openssl rand -hex 32 > "$TMP/k2"
    jq -n --arg host "$host" --arg origin "$origin" --arg ver "$PIN" \
        --arg guid "{$(tr '[:lower:]' '[:upper:]' </proc/sys/kernel/random/uuid)}" \
        --rawfile k1 "$TMP/k1" --rawfile k2 "$TMP/k2" \
        '{schema:1,role:"server",version:$ver,host:$host,origin:$origin,proto:"wss",port:443,edge:"",
          guid:$guid,protocolKey:($k1|rtrimstr("\n")),transportKey:($k2|rtrimstr("\n"))}' > "$NEXT/profile.json"
    profile_check "$NEXT/profile.json"
}
change_profile() {
    jq "$@" "$NEXT/profile.json" > "$TMP/edited"
    profile_check "$TMP/edited"
    mv "$TMP/edited" "$NEXT/profile.json"
}
init_performance() {
    local location=$1
    [[ ! -e $location/performance.json ]] || return 0
    python3 -IB - > "$location/performance.json" <<'EOPY'
import json, os
cpus = len(os.sched_getaffinity(0))
print(json.dumps(dict(threads=max(1, min(cpus, 8)), tls_workers=max(1, min(2, cpus)), buffer_kib=256)))
EOPY
}
render() {
    local loc=$1 role=$2 template=$3 output=$4
    profile_check "$loc/profile.json"
    [[ $(jq -er .role "$loc/profile.json") == "$role" ]] || die '配置角色不一致'
    local threads=2
    if [[ -f $loc/performance.json ]]; then
        threads=$(jq -er '.threads | numbers | select(.>=1 and .<=32 and .==floor)' "$loc/performance.json") || die '内核线程数无效'
    fi
    jq -e --argjson threads "$threads" --slurpfile p "$loc/profile.json" --arg role "$role" --arg dir "$loc" \
        -f "$BASE/templates/config.jq" "$template" > "$output"
    jq -e '.websocket.ssl["verify-peer"]==true and .key.plaintext==false and
           .client["server-proxy"]=="" and .server.backend=="" and .cdn==[0,0]' "$output" >/dev/null
}
export_client() {
    require_role server
    local out
    profile_check "$CUR/profile.json"
    out=$(mktemp "$D/export.XXXXXXXX")
    jq --arg id "{$(tr '[:lower:]' '[:upper:]' </proc/sys/kernel/random/uuid)}" '.role="client"|.origin=""|.edge=""|.guid=$id' "$CUR/profile.json" > "$out"
    profile_check "$out"
    echo "客户端导入文件（含密钥，权限 600）：$out"
    echo '请安全传到客户端，在菜单 02 导入。不要上传到 GitHub。'
}
require_role() {
    [[ -f $CUR/profile.json ]] || die '请先安装实例'
    profile_check "$CUR/profile.json"
    [[ $(jq -r .role "$CUR/profile.json") == "$1" ]] || die "本操作仅适用于 $1"
}
value() { jq -er ".$1" "$CUR/profile.json"; }
next_value() { jq -er ".$1" "$NEXT/profile.json"; }

check_transport() {
    local proto
    proto=$(jq -er .proto "$1")
    [[ $proto == wss || -f $D/allow-insecure ]] ||
        die '默认仅允许 WSS。实验环境 WS/TCP 需按 SECURITY.md 显式启用。'
}

import_client() {
    local src=$1
    [[ $src == /* && -f $src && ! -L $src ]] || die '请使用可信的普通文件绝对路径'
    python3 -I - "$src" "$NEXT/profile.json" <<'PY'
import os, stat, sys
with os.fdopen(os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        sys.exit("导入文件必须是 root 所有的私有普通文件，建议安装为 0600")
    data = f.read(65537)
    if len(data) > 65536:
        sys.exit("导入文件过大")
with open(sys.argv[2], "wb") as f:
    f.write(data)
PY
    profile_check "$NEXT/profile.json"
    [[ $(next_value role) == client && -z $(next_value edge) ]] || die '需要原始客户端文件'
    check_transport "$NEXT/profile.json"
}
