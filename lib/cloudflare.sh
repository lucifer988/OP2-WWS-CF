#!/usr/bin/env bash
# curl 从 stdin 读取授权头，不写入命令行；写请求不自动重试。
cf_api() {
    local method=$1 path=$2 body=() response token
    [[ -z ${3:-} ]] || body=(--data-binary "@$3")
    token=$(jq -er .token "$AUTH") || return 1
    [[ $token =~ ^[A-Za-z0-9._-]{16,512}$ ]] || return 1
    response=$(printf 'Authorization: Bearer %s\n' "$token" |
        curl -q -sS -w '\n%{http_code}' --max-filesize 4194304 --proto '=https' --connect-timeout 10 --max-time 50 -X "$method" \
            -H @- -H 'Content-Type: application/json' "${body[@]}" \
            "https://api.cloudflare.com/client/v4/$path") || return 1
    local status
    status=${response##*$'\n'}
    response=${response%$'\n'*}
    if [[ ! $status =~ ^2[0-9]{2}$ ]] || ! jq -se 'length==1 and .[0].success == true and .[0].result != null' >/dev/null <<<"$response" 2>/dev/null; then
        echo "CF API $method 失败，HTTP $status，请检查权限及远端状态" >&2
        return 1
    fi
    jq -c .result <<<"$response"
}
set_auth() {
    local zone token
    zone=$(ask 'Cloudflare Zone ID（32 位十六进制）')
    [[ $zone =~ ^[0-9a-f]{32}$ ]] || die 'Zone ID 格式错误'
    read -rsp '限定该 Zone 的 API Token（隐藏） ' token || die '输入中断'
    echo
    [[ $token =~ ^[A-Za-z0-9._-]{16,512}$ ]] || die 'Token 格式错误'
    printf '%s' "$token" | jq -Rs --arg zone "$zone" '{token:.,zone:$zone}' > "$TMP/auth"
    unset token
    AUTH="$TMP/auth"
    zone_info
    if [[ -f $CUR/profile.json && $(value role) == server && $(value host) != *."$ZONE_NAME" ]]; then
        confirm '新 Zone 与当前实例不匹配，原域名将无法续签，确认迁移？'
    fi
    mv "$AUTH" "$D/cf.json"
    AUTH="$D/cf.json"
    echo "已验证 Zone $ZONE_NAME。密钥保存在 $AUTH，供续签使用。"
}
zone_info() {
    local details
    [[ -f $AUTH ]] || die '请先用 06 配置 API'
    ZONE=$(jq -er .zone "$AUTH")
    [[ $ZONE =~ ^[0-9a-f]{32}$ ]] || die 'Zone ID 格式错误'
    details=$(cf_api GET "zones/$ZONE")
    ZONE_NAME=$(jq -er 'select(.status=="active") | .name' <<<"$details") || die 'Zone 未激活'
}
zone_guard() {
    zone_info
    [[ $1 == *."$ZONE_NAME" ]] || die '仅支持该 Zone 下的专用子域名'
}
# 先读所有状态，再确认全部 Zone 修改，最后提交。写入结果不明时仅人工核对。
dns_state() {
    local name=$1 ip=$2 records
    records=$(cf_api GET "zones/$ZONE/dns_records?name=$name&per_page=100") || return 1
    if jq -e 'type=="array" and length==0' <<<"$records" >/dev/null; then
        echo missing
    elif jq -e --arg ip "$ip" --arg host "$name" \
        'type=="array" and length==1 and .[0].type=="A" and .[0].name==$host and .[0].content==$ip and .[0].proxied==true' \
        <<<"$records" >/dev/null; then
        echo matched
    else
        die '同名 DNS 记录冲突，未覆盖。请先检查 Cloudflare。'
    fi
}
audit_cf() {
    jq -cn --arg t "$(date -u +%FT%TZ)" --arg zone "$ZONE" --arg op "$1" --arg value "$2" \
        '{time:$t,zone:$zone,operation:$op,value:$value}' >> "$D/cloud-changes.jsonl"
}
get_setting() {
    cf_api GET "zones/$ZONE/settings/$1" | jq -er '.value|strings|select(test("^[a-z_]+$"))'
}
plan_setting() {
    local key=$1 old=$2 wanted=$3
    [[ $old != "$wanted" ]] || return 0
    if [[ $key == ssl && $old == origin_pull ]]; then return 0; fi
    confirm "影响整个 $ZONE_NAME，将 $key 从 $old 修改为 $wanted。"
}
apply_setting() {
    local key=$1 old=$2 wanted=$3 new
    [[ $old != "$wanted" ]] || return 0
    if [[ $key == ssl && $old == origin_pull ]]; then return 0; fi
    [[ $(get_setting "$key") == "$old" ]] || die "设置 $key 已被外部修改，停止"
    jq -n --arg v "$wanted" '{value:$v}' > "$TMP/setting"
    audit_cf "$key.before" "$old"
    new=$(cf_api PATCH "zones/$ZONE/settings/$key" "$TMP/setting" | jq -er .value)
    [[ $new == "$wanted" && $(get_setting "$key") == "$wanted" ]] || die "设置 $key 未通过回读"
    audit_cf "$key.after" "$new"
    echo "已改动 Zone，原值 $key=$old。需要撤回请在 CF 后台恢复。"
}
ensure_dns() {
    local name=$1 ip=$2 state id
    state=$(dns_state "$name" "$ip") || die 'DNS 检查失败'
    if [[ $state == matched ]]; then echo 'DNS 已匹配，未写入'; return 0; fi
    [[ $state == missing ]] || die 'DNS 状态异常'
    jq -n --arg name "$name" --arg ip "$ip" \
        '{type:"A",name:$name,content:$ip,proxied:true,ttl:1}' > "$TMP/dns"
    audit_cf dns.creating "$name"
    id=$(cf_api POST "zones/$ZONE/dns_records" "$TMP/dns" |
        jq -er --arg n "$name" --arg ip "$ip" 'select(.type=="A" and .proxied==true and .name==$n and .content==$ip)|.id|strings')
    audit_cf dns.created "$id"
    [[ $(dns_state "$name" "$ip") == matched ]] || die '新记录回读失败，请在控制台核对'
    echo "已创建并复核代理记录，ID $id"
}
provision_zone() {
    local ssl ws
    zone_guard "$1"
    dns_state "$1" "$2" >/dev/null
    ssl=$(get_setting ssl)
    ws=$(get_setting websockets)
    plan_setting ssl "$ssl" strict
    plan_setting websockets "$ws" on
    apply_setting ssl "$ssl" strict
    apply_setting websockets "$ws" on
    ensure_dns "$1" "$2"
}
verify_zone() {
    local ssl
    ssl=$(get_setting ssl)
    [[ $ssl == strict || $ssl == origin_pull ]] || die 'Zone 回源未使用严格校验'
    [[ $(get_setting websockets) == on ]] || die 'Zone WebSockets 未开启'
    [[ $(dns_state "$1" "$2") == matched ]] || die '代理 A 记录不符'
    echo 'Zone 严格校验、WebSockets 和代理 A 记录通过'
}
check_certificate() {
    local dir=$1 name=$2 a b
    if direct_mode "$dir"; then
        openssl verify -purpose sslserver -untrusted "$dir/origin.pem" -verify_hostname "$name" "$dir/origin.pem"
    else
        openssl verify -purpose sslserver -no-CApath -CAfile "$dir/origin-ca.pem" -verify_hostname "$name" "$dir/origin.pem"
    fi
    openssl x509 -checkend 3600 -noout -in "$dir/origin.pem"
    a=$(openssl x509 -in "$dir/origin.pem" -pubkey -noout)
    b=$(openssl pkey -in "$dir/origin.key" -passin pass: -pubout)
    [[ -n $a && $a == "$b" ]] || die '证书与私钥不匹配'
}
origin_ca_sha() { echo 91a8a5567efa6bf941162aa806b3ba476aaddf7867640e53053b35fb225a5dae; }
issue_cert() {
    local name answer
    name=$(next_value host)
    zone_guard "$name"
    download 'https://developers.cloudflare.com/ssl/static/origin_ca_rsa_root.pem' "$NEXT/origin-ca.pem"
    verify_file "$NEXT/origin-ca.pem" "$(origin_ca_sha)" || die '请核对官方 CA 更新'
    openssl req -new -newkey rsa:2048 -nodes -keyout "$NEXT/origin.key" \
        -subj "/CN=$name" -out "$TMP/request.csr" 2>"$TMP/csr.log" || die 'CSR 生成失败'
    jq -n --rawfile csr "$TMP/request.csr" --arg host "$name" --arg zone "$ZONE" \
        '{csr:$csr,zone_id:$zone,hostnames:[$host],request_type:"origin-rsa",requested_validity:365}' > "$TMP/issue"
    rm -f "$NEXT/origin.id"
    audit_cf certificate.request "$name"
    answer=$(cf_api POST certificates "$TMP/issue")
    jq -er .certificate <<<"$answer" > "$NEXT/origin.pem"
    jq -er .id <<<"$answer" > "$NEXT/origin.id"
    audit_cf certificate.issued "$(cat "$NEXT/origin.id")"
    check_certificate "$NEXT" "$name"
}
renew_if_due() {
    [[ $(value proto) == wss ]] || return 0
    if openssl x509 -noout -checkend 2592000 -in "$CUR/origin.pem" >/dev/null; then return 0; fi
    if [[ -f $D/renew.at ]] && (( $(date +%s) - $(cat "$D/renew.at") < 86400 )); then return 0; fi
    date +%s > "$D/renew.at"
    stage
    issue_cert
    activate
}
