#!/usr/bin/env bash
# Direct WSS uses an externally maintained certificate, never a Cloudflare token.
direct_mode() {
    jq -e '.schema==2 and .mode=="direct"' "$1/profile.json" >/dev/null
}

direct_dns() {
    timeout 15 python3 -IB "$BASE/lib/net.py" dns "$1/profile.json"
}

select_direct_cert() {
    local chain key
    chain=$(ask '受管理的 PEM 完整证书链绝对路径（例如 /etc/letsencrypt/live/域名/fullchain.pem）')
    key=$(ask '对应的无口令 PEM 私钥绝对路径（root 0600）')
    [[ $chain == /etc/* && $key == /etc/* ]] || die '请将自动续期的证书和私钥放在 /etc 下'
    jq -n --arg chain "$chain" --arg key "$key" '{chain:$chain,key:$key}' > "$NEXT/direct.json"
    copy_direct_cert
}

copy_direct_cert() {
    python3 -IB "$BASE/lib/net.py" import-cert "$NEXT/direct.json" "$NEXT"
    rm -f "$NEXT"/origin.id "$NEXT"/origin-ca.pem "$NEXT/cf-ips.json"
    check_certificate "$NEXT" "$(next_value host)"
}

direct_renew() {
    local key chain
    key=$(jq -er .key "$CUR/direct.json")
    chain=$(jq -er .chain "$CUR/direct.json")
    if cmp -s "$chain" "$CUR/origin.pem" && cmp -s "$key" "$CUR/origin.key"; then
        openssl x509 -noout -checkend 604800 -in "$CUR/origin.pem" >/dev/null ||
            die '直连证书将在 7 天内到期，请检查外部续期程序'
        return 0
    fi
    stage
    copy_direct_cert
    activate
}

setup_direct() {
    local name ip
    name=$(ask '直连专用子域名（小写，A 记录含本源站，不开启代理）')
    ip=$(ask '源站公网 IPv4')
    stage
    make_profile "$name" "$ip"
    change_profile '.schema=2 | .mode="direct"'
    direct_dns "$NEXT"
    select_direct_cert
    echo '将启用直连 WSS 443，封锁辅助端口 20080。请在安全组中只允许可信来源。'
    confirm '确认启用并监测证书文件变化？'
    free_port 443
    free_port 20080
    guard check "$NEXT"
    fetch_release "$PIN"
    install_units
    activate
    service_action enable opp2cf-watch
    service_action start opp2cf-watch
    export_client
    echo '本机 WSS 已通过，请在外部客户端导入文件并运行 opp2cf verify。'
}

migrate_direct() {
    require_role server
    [[ $(value proto) == wss ]] || die '请先恢复 WSS'
    local name ip
    name=$(ask '新的直连专用域名（需预先配置 DNS 和证书）')
    ip=$(ask '源站公网 IPv4')
    stage
    # shellcheck disable=SC2016 # jq variables.
    change_profile --arg name "$name" --arg ip "$ip" '.schema=2|.mode="direct"|.host=$name|.origin=$ip|.port=443'
    direct_dns "$NEXT"
    select_direct_cert
    confirm '改为直连 WSS 443，原 CF 记录不会删除。请先在安全组限制来源，确认切换？'
    activate
    service_action enable opp2cf-watch
    service_action start opp2cf-watch
    export_client
    echo '请更新所有客户端，核对旧记录和证书，撤销不再使用的令牌并清理 cf.json。'
}
