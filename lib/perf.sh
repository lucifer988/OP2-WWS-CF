#!/usr/bin/env bash
perf_diagnose() {
    [[ -f $CUR/profile.json && $(value proto) == wss ]] || die '需要已安装的 WSS 实例'
    service_action active || die '服务未运行'
    guard status
    echo '诊断将直连测速站，客户端还会对比隧道下载。换站时会整组重测，费用计入测速预算。'
    timeout -k 10 420 python3 -IB "$BASE/lib/perf.py" "$D" "$@"
}
tune_service() {
    local threads=$1 workers=$2 buffer=$3
    [[ $threads =~ ^([1-9]|[12][0-9]|3[0-2])$ && $workers =~ ^[1-8]$ &&
       $buffer =~ ^(64|128|256|512)$ ]] || die '格式为 opp2cf tune 内核线程数(1–32) TLS进程数(1–8) 缓冲KiB(64/128/256/512)'
    [[ -f $CUR/profile.json && ! -e $D/paused ]] || die '请先安装并启动服务'
    stage
    jq -n --argjson n "$threads" --argjson w "$workers" --argjson k "$buffer" \
        '{threads:$n,tls_workers:$w,buffer_kib:$k}' > "$NEXT/performance.json"
    activate
}
performance_mode() {
    local command=$1 number=$2
    edge_client
    if [[ $command == turbo ]]; then
        echo '高速模式会将预算提高至 1 TiB，每次自动比较可能消耗数十 GiB。请使用有足够容量的授权测速端点。'
    fi
    python3 -IB "$BASE/lib/selector.py" "$command" "$D" "$number"
}
show_history() {
    edge_client
    [[ -s $D/history.json ]] || die '暂无优选历史'
    jq -er --arg host "$(value host)" 'select(.host==$host) | .rows |
        map(select(.time>now-604800)) | sort_by(-.mbps) | .[:20][] |
        "\(.time|todateiso8601)  \(.ip)  \(.mbps) Mbps"' "$D/history.json"
}
perf_menu() {
    echo '1 性能诊断（含直连）  2 查看并发参数  3 调整并发并重启  4 高速模式'
    echo '5 恢复高速模式前配置  6 分流与平滑切换  7 最近七天速度排行  8 查看测速配置  9 本机 TLS 基准'
    case "$(ask '请选择')" in
        1) confirm '将直连测速站，含换站与可选项目最多预留 464 MiB。'; perf_diagnose ;;
        2) jq . "$CUR/performance.json" ;;
        3) confirm '修改后会短暂重启。'; tune_service "$(ask '内核线程数 1–32')" \
               "$(ask '客户端 TLS 工作进程数 1–8')" "$(ask '缓冲区 KiB，64 / 128 / 256 / 512')" ;;
        4) confirm '高速模式每日测速预算 1 TiB，正在运行的自动任务将使用此配置。'; performance_mode turbo 0 ;;
        5) performance_mode normal 0 ;;
        6) echo '仅限通往同一 OpenPPP2 实例的入口。对新连接生效，已有连接保持原线路。'
           performance_mode lanes "$(ask '0 关闭，1 平滑切换，2 / 4 / 8 多入口分配')" ;;
        7) show_history ;;
        8) show_speed_config ;;
        9) timeout 240 python3 -IB "$BASE/lib/relay_bench.py" ;;
        *) die '已取消' ;;
    esac
}
show_speed_config() {
    [[ -f $CUR/profile.json && $(value proto) == wss ]] || die '需要 WSS 实例'
    if [[ ! -e $D/speed.json ]]; then
        python3 -IB "$BASE/lib/speed.py" defaults "$D" > "$TMP/speed.json"
        mv "$TMP/speed.json" "$D/speed.json"
    fi
    echo "测速配置 $D/speed.json"
    python3 -IB "$BASE/lib/speed.py" defaults "$D"
}
