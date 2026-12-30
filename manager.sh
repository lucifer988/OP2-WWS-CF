#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
unset SSLKEYLOGFILE PYTHONPATH
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
BASE=$(dirname "$(readlink -f "$0")")
D=/var/lib/opp2cf
CUR=$D/current
AUTH=$D/cf.json
PIN=1.0.0.26151
source "$BASE/lib/platform.sh"
source "$BASE/lib/config.sh"
source "$BASE/lib/cloudflare.sh"
source "$BASE/lib/direct.sh"
source "$BASE/lib/guard.sh"
source "$BASE/lib/service.sh"
source "$BASE/lib/edge.sh"
source "$BASE/lib/actions.sh"
source "$BASE/lib/perf.sh"
source "$BASE/lib/monitor.sh"
menu() {
    local input
    while :; do
        cat <<'PANEL'

  OpenPPP2 · Cloudflare 管理器                          v1.6.0
  ── 安装与配置 ───────────────────────────────────────────
  01  直连 / CF 服务端          02  安装 Linux 客户端
  03  更新 / 回退内核版本      04  修改传输协议与端口
  05  域名 / 密钥 / 重导入
  ── Cloudflare ───────────────────────────────────────────
  06  配置 API 凭据            07  严格模式与代理 DNS
  08  重载或签发源站证书         09  检测入口与回源
  10  下载测速与优选 IP       11  自动优选 / 故障切换 / 续签
  ── 服务管理 ─────────────────────────────────────────────
  12  启动                     13  停止
  14  重启                     15  服务状态
  16  实时日志                 17  导出客户端配置
  ── 系统维护 ─────────────────────────────────────────────
  18  网络与环境诊断           19  本机备份 / 恢复
  20  从本地源码更新管理器     21  完整卸载本机
  22  性能诊断 / 并发调整 / 高速与多入口模式
  23  高峰加速 / 智能保速 / 速度优先 / 入口发现与质量统计
  00  退出
PANEL
        read -rp '请选择 [0-23] ' input || return 0
        case "$input" in
            0|00) return 0 ;;
            [1-9]|0[1-9]|1[0-9]|20|21|22|23)
                if ! "$BASE/manager.sh" "$input"; then echo '操作未完成，请查看上面的错误。' >&2; fi
                if [[ ! -e $BASE/manager.sh || $input == 20 ]]; then return 0; fi ;;
            *) echo '无效选项' ;;
        esac
    done
}
if [[ ${1:-} == --menu-preview ]]; then printf '00\n' | menu; exit 0; fi
[[ $EUID == 0 && $BASE == /opt/opp2cf && -f $D/.owned ]] || die '请先以 root 运行 bash install.sh'
if [[ $# == 0 ]]; then menu; exit 0; fi
INIT=$(init_kind) || die '未检测到运行中的 systemd / OpenRC'
# Atomic report snapshots are safe to read during a long benchmark.
if [[ $1 == results && -f $CUR/profile.json ]]; then show_results; exit 0; fi
if [[ $1 == smart-status && -f $CUR/profile.json ]]; then smart_status; exit 0; fi
exec 9>"$D/lock"
flock -n 9 || die '有其它任务正在运行'
NEXT=
PENDING=0
OLD=
WAS_UP=0
TMP=$(mktemp -d "$D/.tmp.XXXXXXXX")
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
if [[ -L $CUR ]]; then
    target=$(readlink "$CUR")
    [[ ${target%/*} == "$D/gens" && ${target##*/} =~ ^[a-zA-Z0-9]{12}$ && ! -L $target ]] || die '配置目录异常'
    case "${1#0}" in 13|15|16|19|21|recover) ;; *) profile_check "$CUR/profile.json" ;; esac
elif [[ -e $CUR ]]; then
    die '当前配置应为管理器创建的链接'
fi
if [[ -e $D/pending.json ]]; then
    [[ $1 != verify ]] || die '存在中断事务，请先运行 opp2cf recover'
    echo '检测到中断事务，正在恢复上次提交的配置' >&2
    rollback || die '恢复失败，请检查服务日志和 pending.json'
    [[ $1 == recover || $1 == tick ]] || die '恢复完成，请重新执行操作'
fi
case "${1#0}" in
    1) setup_server ;;
    2) setup_client ;;
    3) update_ppp ;;
    4) change_transport ;;
    5) change_identity ;;
    6) set_auth ;;
    7) require_role server; if direct_mode "$CUR"; then die '直连模式不操作 CF'; fi; [[ $(value proto) == wss ]] || die '仅支持 WSS'; provision_zone "$(value host)" "$(value origin)"; refresh_ranges ;;
    8)
        require_role server
        [[ $(value proto) == wss ]] || die '仅支持 WSS'
        stage
        if direct_mode "$NEXT"; then copy_direct_cert; else issue_cert; fi
        activate ;;
    9) check_link ;;
    10) manual_rank ;;
    11) watch_menu ;;
    12|14)
        [[ -e $CUR/profile.json ]] || die '尚未部署'
        rm -f "$D/paused"
        if [[ $1 == 12 ]]; then service_action start; else service_action restart; fi
        wait_healthy || die '健康检查未通过' ;;
    13) [[ -f $CUR/profile.json ]] || die '尚未部署'; touch "$D/paused"; service_action stop ;;
    15) service_action status ;;
    16) flock -u 9; service_action logs ;;
    17) export_client ;;
    18) diagnose ;;
    19) case "$(ask '1 备份，2 恢复')" in 1) snapshot ;; 2) restore ;; *) die '取消' ;; esac ;;
    20)
        src=$(ask '已审阅的新源码绝对目录')
        [[ $src == /* && -f $src/install.sh ]] || die '路径错误'
        confirm '将以 root 执行此目录中的安装脚本。'
        rm -rf -- "$TMP"
        trap - EXIT
        flock -u 9
        exec bash "$src/install.sh" --update ;;
    21) remove_all ;;
    22) perf_menu ;;
    23) smart_menu ;;
    peak) enable_smart peak ;;
    peak-off) disable_smart peak ;;
    boost) enable_smart boost ;;
    boost-limits)
        [[ $# == 3 ]] || die '格式为 opp2cf boost-limits 1/2/4/8 预算MiB'
        edge_client
        python3 -IB "$BASE/lib/selector.py" boost-limits "$D" "$2" "$3" ;;
    boost-off) disable_smart boost ;;
    smart) enable_smart ;;
    smart-off) disable_smart ;;
    smart-status) smart_status ;;
    quality) edge_client; python3 -IB "$BASE/lib/smart.py" quality "$D" ;;
    add-feed|add-host|add-site|network) [[ $# == 2 ]] || die '请指定来源或网络名称'; performance_mode "$1" "$2" ;;
    migrate-direct) migrate_direct ;;
    speed|rank|optimize) speed_run "$1" ;;
    discover) edge_client; edge_ranges; select_edge discover ;;
    auto) enable_speed ;;
    turbo|normal) performance_mode "$1" 0 ;;
    lanes) performance_mode lanes "${2:?请指定 0/1/2/4/8，同一服务端才可分流}" ;;
    diagnose)
        [[ $# == 1 || ( $# == 2 && $2 == --sustain ) ]] || die '格式为 opp2cf diagnose [--sustain]'
        shift
        perf_diagnose "$@" ;;
    tls-bench) timeout 240 python3 -IB "$BASE/lib/relay_bench.py" ;;
    tune) tune_service "${2:-}" "${3:-}" "${4:-}" ;;
    history) show_history ;;
    auto-off) require_role client; disable_watch ;;
    results) show_results ;;
    speed-config) show_speed_config ;;
    verify) verify_instance ;;
    recover) echo '没有待处理的配置事务' ;;
    tick) tick ;;
    *) die '无效命令' ;;
esac
