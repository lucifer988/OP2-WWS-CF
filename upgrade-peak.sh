#!/usr/bin/env bash
# Upgrade an existing WSS client from the unpacked, trusted release directory.
set +x
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
cd "$(dirname "$(readlink -f "$0")")"
[[ $EUID == 0 ]] || { echo '请以 root 在已部署的客户端执行。' >&2; exit 1; }
sha256sum --quiet -c SHA256SUMS
bash install.sh --check
data=/var/lib/opp2cf
client=/usr/local/bin/opp2cf
if [[ ! -x $client || ! -L $data/current || -e $data/paused || -e $data/allow-insecure ]] ||
   ! jq -e '.role=="client" and .proto=="wss"' "$data/current/profile.json" >/dev/null; then
    echo '只用于已部署、未暂停、关闭实验模式的 WSS 客户端。新安装请先按 README 部署。' >&2
    exit 1
fi
python3 -IB lib/speed.py defaults "$data" | jq -r '
    "保留测速站  " + (((if (.urls|length)>0 then .urls else [.url] end) + .backup_urls)
    | map(split("/")[2]) | unique | join("、")),
    "高峰时段  UTC 偏移 \(.utc_offset)  \(.peak_start) 时至 \(.peak_end) 时",
    (if .lanes >= 2 then "已开启多入口，新连接最多试用 \([.lanes,4]|max) 个入口。"
     else "新连接试用单入口，不自动开启多入口分流。" end)'
echo '将创建本机实例快照、升级并短暂重启客户端，验收通过后立即自动测速。'
echo '测速滚动上限 1 TiB，可能占满带宽。请确认测速站允许大流量下载，所有入口都已授权并连接同一服务。'
echo '请保留独立管理通道和离线备份。快照不含全部数据。'
read -r -p '输入 YES 继续，直接回车取消。 ' answer
[[ $answer == YES ]] || { echo '已取消。'; exit 0; }
"$client" 19 <<< 1
bash install.sh --update
"$client" verify
if ! "$client" peak; then
    echo '首次优选未完成，自动任务可能已开启。请查看下方状态，可执行 opp2cf peak-off 停止并恢复测速参数。' >&2
    "$client" smart-status || true
    exit 1
fi
"$client" results
"$client" smart-status
echo '以后用 opp2cf results 查看选路，opp2cf peak-off 停止并恢复测速设置。'
