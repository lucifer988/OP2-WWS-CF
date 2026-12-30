#!/usr/bin/env bash
fresh() {
    [[ ! -e $CUR && ! -L $CUR ]] || die '本机已有实例，拒绝覆盖。可用 03、04、05 或 19 修改。'
    if service_action active; then die '已存在同名服务'; fi
}
setup_server() {
    local name ip
    fresh
    case "$(ask '回车或 1 直连 WSS，2 使用已获书面授权的 Cloudflare 服务')" in
        ""|1) setup_direct; return ;;
        2) confirm '已核对适用协议并持有 Cloudflare 允许本用途的书面授权？' ;;
        *) die '已取消' ;;
    esac
    name=$(ask '专用子域名（小写，例如 vpn.example.com）')
    ip=$(ask 'VPS 公网 IPv4')
    stage
    make_profile "$name" "$ip"
    if [[ ! -f $AUTH ]]; then set_auth; fi
    echo '将启用 WSS 443、限制辅助端口 20080、申请 Origin CA 并创建代理 A 记录。'
    echo '需自行允许 Cloudflare 回源，远端操作不会随本机失败自动撤销。'
    confirm '开始安装并启用自动续签？'
    free_port 443
    free_port 20080
    fetch_ranges
    cp "$TMP/ranges" "$NEXT/cf-ips.json"
    guard check "$NEXT"
    fetch_release "$PIN"
    install_units
    provision_zone "$name" "$ip"
    issue_cert
    activate
    service_action enable opp2cf-watch
    service_action start opp2cf-watch
    export_client
    if ! probe_edge; then
        echo '本地服务已保留，公网入口尚未通过，暂勿切流。检查 DNS、回源防火墙与 TLS 后运行 opp2cf verify。' >&2
        return 2
    fi
}
setup_client() {
    local src
    fresh
    client_preflight
    src=$(ask '服务端 17 导出的导入文件绝对路径')
    stage
    import_client "$src"
    if ! direct_mode "$NEXT" && [[ $(next_value proto) == wss ]]; then
        confirm '此文件使用 CF 模式，已确认具有适用于本用途的书面授权？'
    fi
    echo "连接 $(next_value proto)://$(next_value host):$(next_value port)，本地 SOCKS5 127.0.0.1:11080"
    confirm '将创建 opp2tun，可能影响路由。已检查 10.0.0.0/30 无冲突且有应急控制台？'
    free_port 11080
    if [[ $(next_value proto) == wss ]]; then free_port 11081; fi
    guard check "$NEXT"
    fetch_release "$(next_value version)"
    install_units
    activate
    echo '运行 opp2cf verify 验收，10 下载测速，11 开启自动带宽优选。'
}
change_transport() {
    local proto port
    [[ -e $CUR/profile.json ]] || die '请先安装'
    if direct_mode "$CUR"; then die '直连模式固定使用 WSS 443'; fi
    proto=$(ask '协议 wss / ws / tcp')
    port=$(ask '端口（WSS 默认 443，排除 20080）')
    [[ $port =~ ^[1-9][0-9]{0,4}$ ]] || die '端口格式错误'
    if [[ $proto != wss ]]; then
        confirm 'WS/TCP 无 TLS。TCP 需直连域名，WS 需无重定向的 HTTP 入口。请先安排两端及 DNS。'
    fi
    stage
    # shellcheck disable=SC2016 # jq evaluates its own variables.
    change_profile --arg proto "$proto" --argjson port "$port" '.proto=$proto|.port=$port|.edge=""'
    check_transport "$NEXT/profile.json"
    if [[ $(next_value role) == server && $proto == wss ]]; then
        if [[ $port != "$(value port)" ]]; then free_port "$port"; fi
        fetch_ranges
        cp "$TMP/ranges" "$NEXT/cf-ips.json"
        guard check "$NEXT"
        provision_zone "$(next_value host)" "$(next_value origin)"
        if [[ ! -f $NEXT/origin.pem ]] || ! openssl x509 -checkend 3600 -noout -in "$NEXT/origin.pem"; then issue_cert; fi
    fi
    activate
    echo '请确保另一端同步。在服务端可用 17 导出。'
}
change_identity() {
    local name src
    stage
    if [[ $(value role) == server ]]; then
        name=$(ask '新域名，回车保持')
        if [[ -n $name && $name != "$(value host)" ]]; then
            # shellcheck disable=SC2016 # jq evaluates its own variables.
            change_profile --arg name "$name" '.host=$name'
            rm -f "$NEXT"/origin.{pem,key,id} "$NEXT/origin-ca.pem"
            if direct_mode "$NEXT"; then
                direct_dns "$NEXT"
                select_direct_cert
            elif [[ $(next_value proto) == wss ]]; then
                provision_zone "$name" "$(next_value origin)"
                issue_cert
            fi
        fi
        if [[ $(ask '同时重置共享密钥？输入 ROTATE 执行，需更新所有客户端') == ROTATE ]]; then
            openssl rand -hex 24 > "$TMP/k1"
            openssl rand -hex 32 > "$TMP/k2"
            # shellcheck disable=SC2016 # jq evaluates its own variables.
            change_profile --rawfile a "$TMP/k1" --rawfile b "$TMP/k2" \
                '.protocolKey=($a|rtrimstr("\n"))|.transportKey=($b|rtrimstr("\n"))'
        fi
    else
        src=$(ask '重新导入 17 导出的文件，输入绝对路径')
        import_client "$src"
        echo "导入 $(next_value proto)://$(next_value host):$(next_value port)"
        confirm '确认替换当前连接及共享密钥？'
        fetch_release "$(next_value version)"
    fi
    activate
    if [[ $(value role) == server ]]; then export_client; fi
}
update_ppp() {
    local ver
    [[ -e $CUR/profile.json ]] || die '请先安装'
    echo "当前 $(value version)，基准 $PIN"
    ver=$(ask '输入四段上游版本号，回车从备份回退')
    if [[ -z $ver ]]; then restore; return; fi
    fetch_release "$ver"
    stage
    # shellcheck disable=SC2016 # jq evaluates its own variables.
    change_profile --arg v "$ver" '.version=$v'
    activate
}
diagnose() {
    echo "架构 $(uname -m)，服务管理 $INIT，Bash $BASH_VERSION"
    python3 -I -c 'import ssl; print(ssl.OPENSSL_VERSION)'
    df -h "$D"
    ip -br address
    ip route show default
    ss -lnt
    if [[ ! -c /dev/net/tun ]]; then echo '缺少 TUN（仅客户端必须）'; fi
    if [[ -f $CUR/profile.json ]]; then
        profile_check "$CUR/profile.json"
        jq '{role,version,host,proto,port,edge}' "$CUR/profile.json"
        if [[ -f $CUR/origin.pem ]]; then openssl x509 -in "$CUR/origin.pem" -noout -dates; fi
        if ! owned_table; then echo '未发现匹配的防火墙保护规则'; fi
        if ! healthy; then echo '健康检查失败'; fi
    fi
}
check_link() {
    [[ -e $CUR/profile.json ]] || die '请先安装'
    profile_check "$CUR/profile.json"
    service_action active || die '服务未运行'
    guard status
    if [[ $(value role) == server ]]; then
        echo '本机源站'
        probe_local
        if direct_mode "$CUR"; then
            direct_dns "$CUR"
            check_certificate "$CUR" "$(value host)"
            echo '源站自检通过，请从外部客户端验收公网路径。'
            return 0
        elif [[ $(value proto) == wss ]]; then
            zone_guard "$(value host)"
            verify_zone "$(value host)" "$(value origin)"
            check_certificate "$CUR" "$(value host)"
        fi
    fi
    echo '对外入口（TCP 仅检查建连）'
    probe_edge
    if [[ $(value role) == client ]]; then tunnel_ok || die 'SOCKS 出口检查失败'; echo 'SOCKS 出口 HTTPS 正常'; fi
}
remove_all() {
    local svc f
    [[ $(cat "$D/.owned") == opp2cf-v1 && $(cat "$BASE/.owned") == opp2cf-v1 ]] || die '缺少安装标记'
    confirm "删除本机服务、保护表、程序和 $D（含所有备份、令牌、私钥）。请先离线备份。CF 记录和证书须另行处理。"
    for svc in opp2cf-watch opp2cf; do
        f=$(unit_path "$svc")
        [[ ! -L $f ]] || die "拒绝删除链接 $f"
        if [[ -e $f ]]; then cmp -s "$BASE/templates/$svc.$INIT" "$f" || die "非原始服务文件 $f，停止卸载"; fi
    done
    for svc in opp2cf-watch opp2cf; do
        f=$(unit_path "$svc")
        [[ -e $f ]] || continue
        if [[ $INIT == systemd ]] || service_action active "$svc"; then service_action stop "$svc"; fi
        service_action disable "$svc" || echo "请检查开机项 $svc"
        rm -f "$f"
    done
    if [[ $INIT == systemd ]]; then systemctl daemon-reload; fi
    clear_guard
    [[ $D == /var/lib/opp2cf && -f $D/.owned && $BASE == /opt/opp2cf ]] || die '目录校验失败'
    if [[ $(readlink /usr/local/bin/opp2cf) == "$BASE/manager.sh" ]]; then rm /usr/local/bin/opp2cf; fi
    if [[ -f /opt/opp2cf.previous/.owned && $(cat /opt/opp2cf.previous/.owned) == opp2cf-v1 ]]; then rm -rf -- /opt/opp2cf.previous; fi
    rm -rf -- "$D" "$BASE"
    echo '本机卸载完成。外部证书、DNS 记录和其它云端资源需单独核对。'
}

verify_instance() {
    local loc role version file port
    [[ -f $CUR/profile.json && ! -e $D/paused ]] || die '实例未部署或已暂停'
    [[ ! -e $D/allow-insecure && $(value proto) == wss ]] || die '验收要求使用 WSS 并关闭实验模式'
    loc=$(readlink -f "$CUR")
    role=$(value role)
    version=$(value version)
    [[ $(stat -c %u:%a "$D") == 0:700 && $(stat -c %u:%a "$loc") == 0:700 ]] || die '实例目录权限应为 root 0700'
    for file in "$loc/profile.json" "$loc/appsettings.json"; do private_file "$file"; done
    verify_release "$D/releases/$version"
    render "$loc" "$role" "$D/releases/$version/base.json" "$TMP/expected"
    cmp -s "$TMP/expected" "$loc/appsettings.json" || die '运行配置与档案不一致'
    service_action enabled || die '主服务未设置开机启动'
    if [[ $role == server ]]; then
        private_file "$loc/origin.key"
        openssl x509 -checkend 604800 -noout -in "$loc/origin.pem" || die '证书有效期不足 7 天'
        if ! service_action enabled opp2cf-watch || ! service_action active opp2cf-watch; then
            die '请通过 11 开启自动续签'
        fi
        if direct_mode "$loc"; then
            private_file "$loc/direct.json"
            cmp -s "$(jq -er .chain "$loc/direct.json")" "$loc/origin.pem" || die '磁盘证书较新，请先运行 08'
            cmp -s "$(jq -er .key "$loc/direct.json")" "$loc/origin.key" || die '磁盘私钥已变化，请核对证书'
        else
            private_file "$AUTH"
            verify_file "$loc/origin-ca.pem" "$(origin_ca_sha)" || die '回源 CA 摘要不符'
            fetch_ranges
            cmp -s "$TMP/ranges" "$loc/cf-ips.json" || die 'CF 地址清单已变化，请通过 07 核对并刷新'
        fi
    else
        ip link show opp2tun >/dev/null || die '未找到 opp2tun'
        for port in 11080 11081; do
            [[ $(ss -H -lnt "sport = :$port" | awk '{print $4}') == "127.0.0.1:$port" ]] || die "端口 $port 未独占绑定在回环地址"
        done
    fi
    check_link
    echo "验收通过，角色 $role，上游 $version，域名 $(value host)"
}
private_file() {
    [[ -f $1 && ! -L $1 && $(stat -c %u:%a "$1") == 0:600 ]] || die "文件应为 root 0600：$1"
}
