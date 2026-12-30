#!/usr/bin/env bash
smart_enabled() {
    [[ -s $D/speed.json ]] && jq -e '.smart==true' "$D/speed.json" >/dev/null
}
enable_smart() {
    edge_client
    [[ ! -e $D/paused ]] || die '请先恢复服务'
    service_action active || die '服务未运行'
    performance_mode "${1:-smart}" 0
    echo '立即比较当前线路和候选。测速参数如下'
    jq -r '"滚动上限  \(.daily_mib) MiB    持续复测名额  \([.finalists,.lanes]|max)    下载并发上限  \(.streams)"' "$D/speed.json"
    if service_action active opp2cf-watch; then service_action stop opp2cf-watch; fi
    enable_speed
}
disable_smart() {
    edge_client
    local mode="${1:-smart}"
    if [[ $mode != peak && -s $D/speed.json ]] && jq -e '.peak == true' "$D/speed.json" >/dev/null; then
        die '请先运行 opp2cf peak-off 退出高峰加速'
    fi
    if [[ $mode == smart ]] && jq -e '.boost == true' "$D/speed.json" >/dev/null; then
        die '请先运行 opp2cf boost-off'
    fi
    [[ -f $D/speed.before-$mode.json ]] || die '无模式备份'
    disable_watch
    performance_mode "$mode-off" 0
}
smart_status() {
    edge_client
    python3 -IB "$BASE/lib/smart.py" status "$D"
    if service_action active opp2cf-watch && [[ -f $D/speed.enabled ]]; then
        echo '客户端自动任务运行中'
    else
        echo '客户端自动任务未运行'
    fi
}
smart_menu() {
    edge_client
    echo '1 开启智能保速  2 状态和流量  3 入口发现  4 停止并恢复原测速设置'
    echo '5 添加清单  6 添加授权域名  7 添加备用测速站  8 设置网络标签  9 质量统计'
    echo '10 开启速度优先（100 GB）  11 停止速度优先并恢复原参数'
    echo '12 开启高峰加速（1 TiB）   13 停止高峰加速并恢复原参数'
    case "$(ask '请选择')" in
        1) confirm '启用双栈、经隧道回退、自动下载和切换。首次预算约 100 GB。'; enable_smart ;;
        2) smart_status ;;
        3) edge_ranges; select_edge discover ;;
        4) disable_smart ;;
        5) performance_mode add-feed "$(ask '已授权的 HTTPS JSON 清单 URL')" ;;
        6) performance_mode add-host "$(ask '服务商为同一服务授权的域名')" ;;
        7) performance_mode add-site "$(ask '可用于测速的 HTTPS 文件 URL')" ;;
        8) performance_mode network "$(ask '本地网络或运营商标签')" ;;
        9) python3 -IB "$BASE/lib/smart.py" quality "$D" ;;
        10) confirm '启用速度优先，约 100 GB，最多 8 路下载，现有多入口将试用最多 4 路或原有上限。'; enable_smart boost ;;
        11) disable_smart boost ;;
        12) confirm '立即开始大流量测速，滚动上限 1 TiB，会占用带宽。请确认测速站允许。'; enable_smart peak ;;
        13) disable_smart peak ;;
        *) die '已取消'  ;;
    esac
}
