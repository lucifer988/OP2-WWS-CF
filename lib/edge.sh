#!/usr/bin/env bash
edge_client() {
    require_role client
    [[ $(value proto) == wss ]] || die '优选仅支持 WSS'
}
edge_ranges() {
    if direct_mode "$CUR"; then echo '{}' > "$TMP/ranges"
    else timeout 45 python3 -IB "$BASE/lib/pool.py" "$D" "$TMP/ranges"; fi
}
select_edge() {
    timeout -k 10 3600 python3 -IB "$BASE/lib/selector.py" "$1" "$D" "$TMP/ranges"
}
rank_edges() {
    edge_client
    edge_ranges
    select_edge latency
    jq -r '.[]|"\(.ip)  \(.ms) ms"' "$D/ranked.json"
}
# Older installations retain low-traffic behavior until explicitly opted in.
choose_ip() {
    local current=$1 failures=$2 file=$3
    jq -r --arg cur "$current" --argjson fail "$failures" '
      (map(select(.ip==$cur))[0].ms) as $old |
      if $fail>=3 then (map(select(.ip!=$cur))[0].ip // "")
      elif ($cur=="" or ($old!=null and .[0].ms < $old*0.7)) then .[0].ip
      else "" end' "$file"
}
switch_ip() {
    local addr=$1
    [[ $(value edge) != "$addr" ]] || return 0
    stage
    # shellcheck disable=SC2016 # jq evaluates its own variables.
    change_profile --arg ip "$addr" '.edge=$ip'
    activate
    echo 0 > "$D/failures"
}
schedule_speed() {
    local delay=$1
    [[ $delay =~ ^[0-9]{1,7}$ ]] || die '复测间隔无效'
    echo "$(( $(date +%s) + delay ))" > "$TMP/next"
    mv -T "$TMP/next" "$D/speed.next"
}
speed_run() {
    local action=$1 ip
    edge_client
    [[ ! -e $D/paused ]] || die '已暂停，请先运行 opp2cf 12'
    if [[ $action != failover ]]; then
        service_action active || die '当前实例未运行'
        guard status
    fi
    if [[ $action != speed ]]; then
        verify_release "$D/releases/$(value version)"
        edge_ranges
    fi
    if [[ $action == optimize || $action == failover ]]; then
        schedule_speed 1800
    fi
    if ! select_edge "$action"; then
        if [[ $action == failover ]]; then
            echo '连续故障且独立测速不可用，按 WSS 可用性尝试恢复。' >&2
            legacy_switch 3
            return
        fi
        die '测速未完成，未切换入口'
    fi
    case "$action" in
        optimize|failover)
            ip=$(jq -er '.winner|strings' "$D/speed-report.json")
            if [[ -n $ip && $(jq -r .status "$D/speed-report.json") == pending ]]; then
                POST_SPEED_CHECK=1 switch_ip "$ip"
            fi
            schedule_speed "$(jq -er '.next_seconds' "$D/speed-report.json")" ;;
    esac
}
manual_rank() {
    local addr
    edge_client
    echo '按 speed.json 执行。高速模式会产生大量流量，切换后另行复测。'
    case "$(ask '1 当前下载，2 排名不切换，3 测速并切换，4 仅握手与手选，5 恢复 DNS，6 上次结果')" in
        1) speed_run speed ;;
        2) speed_run rank ;;
        3) speed_run optimize ;;
        4)
            rank_edges
            addr=$(ask '从已通过的 IP 中选择，回车保留原配置')
            [[ -n $addr ]] || return 0
            jq -e --arg x "$addr" 'any(.[];.ip==$x)' "$D/ranked.json" >/dev/null || die '未通过测速'
            switch_ip "$addr" ;;
        5) switch_ip "" ;;
        6) show_results ;;
        *) die '已取消' ;;
    esac
}
show_results() {
    [[ -s $D/speed-report.json ]] || die '尚无带宽记录'
    jq -r '
      {live:"新连接已切换，旧连接保留",measured:"仅测当前",recommended:"仅排名，未切换",pending:"等待确认，请核对实际配置",
       verified:"新入口复测通过",keep:"保留原入口",retained:"试用未获通过，原分配保留",rejected:"复测未通过，请核查回退结果",
       incomplete:"本轮未完成",testing:"尚未完成"} as $labels |
      "测速时间  " + (.time|todateiso8601) + "    " + .host,
      "目标  \(.target_mbps) Mbps    结果  \($labels[.status] // .status)",
      (if .baseline then "原入口  \(.active)  \(.baseline.mbps) Mbps" else empty end),
      (if .opening_baseline then "开始时为 \(.opening_baseline.mbps) Mbps，选路使用刚复测的当前方案速度" else empty end),
      (if .refresh_skipped then "余额只够保留切换复测，沿用本轮开始时的基准" else empty end),
      (if .discovered then "候选  \(.discovered) 个    本轮握手通过  \(.passed_wss)/\(.tested_wss)" else empty end),
      (.notes[]? | "  " + .),
      (if .shortlisted != null then "独立下载入选 \(.shortlisted) 个（最多 \(.challenger_cap) 个）" +
        (if .excluded_current then "，当前入口已作基准，不重复测试" else "" end) else empty end),
      (if .final_cap then "持续测速名额 \(.final_cap) 个，入选 \(.final_count // 0) 个，成功 \(.tested|length) 个" else empty end),
      (if (.rotation|length)>0 then "本轮额外轮换复测  \(.rotation|join("、"))" else empty end),
      (if .baseline.seconds then "基准持续  \(.baseline.seconds) 秒    最低 \(.baseline.min_mbps)    峰值 \(.baseline.peak_mbps)    标准差 \(.baseline.std_mbps) Mbps" else empty end),
      (if .ipv6 != null then "入口池  IPv4 \(.ipv4) 个    IPv6 \(.ipv6) 个" else empty end),
      (if .passed_v6 != null then "握手通过  IPv4 \(.passed_v4)    IPv6 \(.passed_v6)" else empty end),
      (if .boost and .tested then "初筛  \(if .direct_final then "跳过，直接复测" else ((.quick // [])|length|tostring) end)    下载并发  \(.streams) 路" else empty end),
      (if .eligible != null then "达到最快单入口一半速度（\(.eligible_floor) Mbps）的有 \(.eligible) 个，单次试用最多 \(.route_cap) 个" else empty end),
      (if .peak and .lanes==1 then "当前为单入口平滑切换，未启用多入口分流" else empty end),
      (.parallel[]? | "当前组合并发对照  \(.streams) 路  \(.mbps) Mbps"),
      (.wide_controls[]? | "扩大试用并发前复测原方案  \(.streams) 路  \(.mbps) Mbps"),
      (if .parallel_note then "并发选择  \(.parallel_note)（上限 \(.stream_cap) 路）" else empty end),
      (.parallel_errors[]? | "并发对照失败  \(.streams) 路  \(.reason)"),
      (if .threshold_mbps then "切换门槛  \(.threshold_mbps) Mbps（至少提升 \(.min_gain_pct)%）" else empty end),
      (if .counters then "基准期间最高单核  \(.counters.peak_core_pct)%    系统 TCP 重传  \(.counters.retrans_pct)%    PPP 单线程  \(.counters.max_thread_pct.ppp // "无数据")    TLS 单线程  \(.counters.max_thread_pct.tls // "无数据")" else empty end),
      (if .baseline.steady_mbps then "基准去掉前两秒后  \(.baseline.steady_mbps) Mbps    完整平均值用于选路" else empty end),
      (if .baseline.first_headers_ms then "首个有效响应头等待  \(.baseline.first_headers_ms) ms    含建连平均  \(.baseline.wall_mbps) Mbps" else empty end),
      (if .site then "测速站  \(.site)" else empty end),
      (if .renewed then "原分配已通过逐条测速并续期" else empty end),
      (.quick[]? | "初筛  \(.ip)  \(.mbps) Mbps"),
      (.tested[] | "候选  \(.ip)  \(.mbps) Mbps    \(.ms) ms"),
      (.tested[] | select(.seconds != null) | "稳定性  \(.ip)  \(.seconds) 秒    最低 \(.min_mbps)    峰值 \(.peak_mbps)    标准差 \(.std_mbps) Mbps"),
      (.errors[] | "跳过  \(.ip)  \(.reason)"),
      (if .status == "live" then "本轮采用  \(.new_routes|map(.ip)|join(" + "))  提升 \(.gain_pct // "未知")%"
       elif .winner != "" then "本轮最快的替代入口  \(.winner)" else empty end),
      (.route_checks[]? | "试用  \(.new_routes|map(.ip)|join(" + "))  " +
         (if .post_switch then "\(.post_switch.mbps) Mbps  " else "" end) +
         (if .trial_streams then "并发 \(.trial_streams) 路，对照 \(.control_mbps) Mbps  " else "" end) + (.reason // "达到门槛")),
      (if .post_switch then "试用或切换后实测  \(.post_switch.mbps) Mbps" else empty end),
      (if .reason then .reason else empty end),
      (if .limited then "本轮因预算限制缩减了测试范围" else empty end),
      (if .budget_spacing then "按本轮用量计算，完整比较建议至少间隔 \((.budget_spacing/60)|ceil) 分钟" else empty end),
      (if .budget_left_mib != null then "本轮计入  \(.reserved_mib) MiB    当时剩余  \(.budget_left_mib) MiB" else empty end)
    ' "$D/speed-report.json"
    echo "基础配置 $(value host)，固定 IP 为 $(value edge)（空表示 DNS）"
    if [[ -s $D/paths.pending ]]; then
        jq -r 'select(.until>now) | "正在复测临时入口组合，尚未提交"' "$D/paths.pending"
    fi
    if [[ -s $D/paths.json ]]; then
        jq -r --arg gen "$(basename "$(readlink "$CUR")")" 'select(.generation==$gen and .until>now) | .routes[] | "新连接入口  \(.ip)  分配权重参考值 \(.mbps) Mbps（非实时）"' "$D/paths.json"
    fi
    if [[ -f $D/speed.enabled ]]; then
        if service_action active opp2cf-watch; then
            echo '带宽自动优选服务运行中'
            if [[ -s $D/speed.next ]]; then
                jq -r '"计划复测时间  " + todateiso8601' "$D/speed.next"
            fi
        else echo '自动优选服务未运行'; fi
    fi
    echo "详细记录 $D/speed-report.json"
}
enable_speed() {
    edge_client
    [[ ! -e $D/paused ]] || die '已暂停，请先运行 opp2cf 12'
    if ! command -v unshare >/dev/null || ! command -v mount >/dev/null; then
        die '需要 unshare 和 mount'
    fi
    python3 -IB "$BASE/lib/speed.py" defaults "$D" > /dev/null
    echo '自动优选已请求，立即测速。单入口切换可能重启服务，请留意流量预算。'
    schedule_speed 1800
    touch "$D/speed.enabled"
    service_action enable opp2cf-watch
    if ! service_action active opp2cf-watch; then service_action start opp2cf-watch; fi
    speed_run optimize
}
disable_watch() {
    rm -f "$D/speed.enabled"
    if service_action active opp2cf-watch; then service_action stop opp2cf-watch; fi
    service_action disable opp2cf-watch
}
legacy_switch() {
    local failures=$1 ip
    rank_edges
    date +%s > "$D/rank.at"
    ip=$(choose_ip "$(value edge)" "$failures" "$D/ranked.json")
    if [[ -n $ip ]]; then
        switch_ip "$ip"
    elif (( failures >= 3 )); then
        echo '无其它有效 IP，尝试重启原服务'
        service_action restart
        wait_healthy
    fi
}
smart_recover() {
    local fixed last ip=""
    fixed=$(value edge)
    last=$fixed
    if [[ -z $last && -f $D/active-peer.json ]]; then
        last=$(jq -r --arg h "$(value host)" 'select(.host==$h) | .ip' "$D/active-peer.json")
    fi
    # Give local DNS and the static list the first opportunity. Failed commands
    # must never make us consume a ranked.json from an earlier discovery.
    if edge_ranges; then
        if select_edge latency; then ip=$(choose_ip "$last" 3 "$D/ranked.json"); fi
        if [[ -z $ip ]] && select_edge discover; then
            ip=$(choose_ip "$last" 3 "$D/ranked.json")
        fi
    fi
    if [[ -n $ip && $ip != "$fixed" ]]; then
        switch_ip "$ip"
    else
        echo '暂时没有通过握手的替代入口，尝试重启当前服务'
        service_action restart
        wait_healthy || die '暂未恢复，将在下次检查重试'
    fi
    echo 0 > "$D/failures"
    schedule_speed 120
}
tick() {
    [[ -f $CUR/profile.json && ! -e $D/paused ]] || return 0
    if [[ $(value role) == server ]]; then
        if direct_mode "$CUR"; then direct_renew; return 0; fi
        renew_if_due
        if [[ $(value proto) == wss ]]; then
            if [[ ! -s $D/ranges.at ]] || (( $(date +%s) - $(cat "$D/ranges.at") >= 86400 )); then
                date +%s > "$D/ranges.at"
                refresh_ranges
            fi
        fi
        return 0
    fi
    [[ $(value proto) == wss ]] || return 0
    if direct_mode "$CUR" && [[ ! -f $D/speed.enabled ]]; then return 0; fi
    local failures=0 last=0 now next=0
    if [[ -s $D/failures ]]; then read -r failures < "$D/failures"; fi
    [[ $failures =~ ^[0-9]{1,8}$ ]] || failures=0
    if healthy; then failures=0; else failures=$((failures+1)); fi
    echo "$failures" > "$D/failures"
    now=$(date +%s)
    if (( failures > 0 && failures < 3 )); then return 0; fi
    if [[ -f $D/speed.enabled ]]; then
        if [[ -s $D/speed.next ]]; then read -r next < "$D/speed.next"; fi
        [[ $next =~ ^[0-9]{1,12}$ ]] || next=0
        if (( failures >= 3 )); then
            if smart_enabled; then
                smart_recover
            else speed_run failover; fi
        elif smart_enabled; then
            timeout -k 5 120 python3 -IB "$BASE/lib/smart.py" "$D" "$next" "$TMP/action"
            if [[ $(cat "$TMP/action") == optimize ]]; then speed_run optimize; fi
        elif (( now >= next )); then speed_run optimize; fi
        return 0
    fi
    if [[ -s $D/rank.at ]]; then read -r last < "$D/rank.at"; fi
    if (( failures == 0 && now-last < 21600 )); then return 0; fi
    legacy_switch "$failures"
}
watch_menu() {
    [[ -e $CUR/profile.json ]] || die '请先安装'
    local role
    role=$(value role)
    if [[ $role == client ]]; then
        echo '客户端自动下载测速与切换。先用 speed-config 核对目标和流量预算。'
        echo '会向公共 DoH 查询域名并访问测速站，可用 speed.json 自定义。'
    else echo '服务端证书维护'; fi
    case "$(ask '1 开启，2 关闭，3 日志')" in
        1)
            if [[ $role == client ]]; then enable_speed
            else service_action enable opp2cf-watch; service_action start opp2cf-watch; fi ;;
        2) disable_watch ;;
        3) flock -u 9; service_action logs opp2cf-watch ;;
        *) die '未知选项' ;;
    esac
}
