#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
cd "$(dirname "$(readlink -f "$0")")"
source lib/platform.sh
source lib/config.sh
source lib/guard.sh
source lib/service.sh
source lib/cloudflare.sh
source lib/direct.sh
[[ $(uname -s) == Linux ]] || die '仅支持 Linux'
if [[ ${1:-} == --check ]]; then
    runtime_check
    echo "运行环境依赖检查通过：$(arch_name "$(uname -m)")，$(init_kind || echo '未发现活动 init')"
    exit
fi
[[ $EUID == 0 ]] || die '请以 root 运行'
if [[ ${1:-} == --deps ]]; then deps; exit; fi
runtime_check
INIT=$(init_kind) || die '需要运行中的 systemd 或 OpenRC'
target=/opt/opp2cf
D=/var/lib/opp2cf
CUR=$D/current
link=/usr/local/bin/opp2cf
for dir in "$target" "$D" "$target.previous"; do
    [[ ! -L $dir ]] || die "拒绝写入链接 $dir"
    if [[ -e $dir ]]; then
        [[ -d $dir && -f $dir/.owned && ! -L $dir/.owned && $(cat "$dir/.owned") == opp2cf-v1 &&
            $(stat -c%u "$dir") == 0 && $(stat -c%a "$dir") == 700 ]] || die "目录归属或权限不符 $dir"
    fi
done
if [[ -e $link || -L $link ]]; then
    [[ $(readlink "$link") == "$target/manager.sh" ]] || die '存在同名命令'
fi
if [[ -d $target && ${1:-} != --update ]]; then
    echo '已安装，运行 opp2cf；升级请在新版目录执行 bash install.sh --update'
    exit
fi
for dir in "$D"/{.owned,lock,releases,gens}; do [[ ! -L $dir ]] || die "拒绝写入链接 $dir"; done
mkdir -p /opt /usr/local/bin
install -d -m 700 "$D" "$D/releases" "$D/gens"
echo opp2cf-v1 > "$D/.owned"
# v1.0.0 menu 20 starts its child with the manager lock already held.
if [[ ! /proc/$$/fd/9 -ef $D/lock ]]; then exec 9>"$D/lock"; fi
flock -n 9 || die '管理器正在运行，请稍后重试'
[[ ! -e $D/pending.json ]] || die '先用已安装版本执行 opp2cf recover'
if [[ -e $CUR || -L $CUR ]]; then
    [[ -L $CUR && -d $target ]] || die '实例缺少有效的管理器或链接'
    old=$(readlink "$CUR")
    [[ ${old%/*} == "$D/gens" && ${old##*/} =~ ^[a-zA-Z0-9]{12}$ && ! -L $old ]] || die '实例路径错误'
else
    old=
fi
units=0
for svc in opp2cf opp2cf-watch; do
    unit=$(unit_path "$svc")
    if [[ -e $unit || -L $unit ]]; then
        [[ -f $unit && ! -L $unit && -f $target/templates/$svc.$INIT ]] || die "已有自定义或同名服务 $unit"
        cmp -s "$unit" "$target/templates/$svc.$INIT" || die "已有自定义或同名服务 $unit"
        units=$((units+1))
    fi
done
[[ $units == 2 || ( $units == 0 && -z $old ) ]] || die '服务定义不完整，拒绝覆盖'
stage_dir=$(mktemp -d /opt/opp2cf.install.XXXXXXXX)
TMP=$(mktemp -d "$D/.install.XXXXXXXX")
BASE=$stage_dir
NEXT=
up=0
watching=0
moved=0
swapped=0
finish_install() {
    local code=$?
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    if [[ $code != 0 ]]; then
        echo '安装未完成，正在恢复原管理器及服务状态' >&2
        if [[ $swapped == 1 && $units == 2 ]]; then
            service_action stop opp2cf-watch >/dev/null 2>&1
            service_action stop >/dev/null 2>&1
            if [[ -n $old ]]; then point_to "$old" || echo "请手动恢复链接至 $old" >&2; fi
        fi
        if [[ -f $TMP/prior-paths ]]; then
            mv -Tf "$TMP/prior-paths" "$D/paths.json" || echo '请复核入口分配' >&2
        fi
        if [[ $swapped == 1 ]]; then mv -T "$target" "$stage_dir"; fi
        if [[ $moved == 1 ]]; then
            mv -T "$target.previous" "$target" || echo "请检查 $target.previous" >&2
            BASE=$target
            if [[ $units == 2 ]]; then
                for svc in opp2cf opp2cf-watch; do
                    cp -p "$TMP/$svc" "$(unit_path "$svc")"
                done
                if [[ $INIT == systemd ]]; then systemctl daemon-reload; fi
            fi
        fi
        if [[ $up == 1 ]]; then service_action start || echo '请检查旧服务' >&2; fi
        if [[ $watching == 1 ]]; then service_action start opp2cf-watch || echo '请检查维护任务' >&2; fi
        if [[ -n $NEXT && $(readlink "$CUR") != "$NEXT" ]]; then rm -rf -- "$NEXT"; fi
    fi
    rm -rf -- "$stage_dir" "$TMP"
    exit "$code"
}
trap finish_install EXIT
trap 'exit 130' INT TERM HUP
install -d "$stage_dir/lib" "$stage_dir/templates"
install -m 700 manager.sh runner.sh watch.sh "$stage_dir/"
install -m 600 lib/*.sh lib/*.py "$stage_dir/lib/"
install -m 600 templates/* "$stage_dir/templates/"
echo opp2cf-v1 > "$stage_dir/.owned"
for file in "$stage_dir"/*.sh "$stage_dir"/lib/*.sh; do bash -n "$file"; done
"$stage_dir/manager.sh" --menu-preview >/dev/null
python3 -IB - "$stage_dir/lib" <<'PY'
import pathlib, sys
for path in pathlib.Path(sys.argv[1]).glob("*.py"):
    compile(path.read_bytes(), str(path), "exec")
PY
if [[ -n $old ]]; then
    echo '迁移已安装实例，保留快照。运行中的服务将短暂重启。'
    stage
    check_transport "$NEXT/profile.json"
    if [[ $(next_value role) == server && $(next_value proto) == wss && ! -s $NEXT/cf-ips.json ]] && ! direct_mode "$NEXT"; then
        fetch_ranges
        cp "$TMP/ranges" "$NEXT/cf-ips.json"
    fi
fi
if [[ $units == 2 ]]; then
    for svc in opp2cf opp2cf-watch; do cp -p "$(unit_path "$svc")" "$TMP/$svc"; done
    if service_action active opp2cf-watch; then watching=1; service_action stop opp2cf-watch; fi
    if service_action active; then up=1; service_action stop
    elif [[ $INIT == systemd ]]; then service_action stop; fi
fi
if [[ -n $old ]]; then prepare_generation; fi
if [[ -d $target ]]; then
    rm -rf -- "$target.previous"
    mv -T "$target" "$target.previous"
    moved=1
fi
mv -T "$stage_dir" "$target"
swapped=1
BASE=$target
if [[ $units == 2 ]]; then
    mode=644
    if [[ $INIT == openrc ]]; then mode=755; fi
    for svc in opp2cf opp2cf-watch; do
        install -m "$mode" "$target/templates/$svc.$INIT" "$(unit_path "$svc")"
    done
    if [[ $INIT == systemd ]]; then systemctl daemon-reload; fi
    if [[ -n $old ]]; then
        # An in-place code upgrade with an identical profile keeps an unexpired
        # live routing lease. Never copy the provisional comparison plan.
        if [[ -f $D/paths.json && ! -L $D/paths.json && $(next_value role) == client ]] &&
           cmp -s "$old/profile.json" "$NEXT/profile.json" &&
           jq -e --arg gen "${old##*/}" --arg host "$(next_value host)" \
             'select(.host==$host and .generation==$gen and .until>now)' "$D/paths.json" >/dev/null; then
            cp -p "$D/paths.json" "$TMP/prior-paths"
            jq --arg gen "${NEXT##*/}" '.generation=$gen' "$D/paths.json" > "$TMP/updated-paths"
            mv -Tf "$TMP/updated-paths" "$D/paths.json"
        fi
        point_to "$NEXT"
    fi
    if [[ $up == 1 && ! -f $D/paused ]]; then
        service_action start
        wait_healthy || die '更新后健康检查失败'
    fi
    if [[ $watching == 1 ]]; then service_action start opp2cf-watch; fi
fi
ln -sfn "$target/manager.sh" "$link"
echo '管理器 v1.6.0 安装完成，运行 opp2cf 打开管理面板。'
if [[ ${1:-} != --update ]]; then
    trap - EXIT INT TERM HUP
    rm -rf -- "$TMP"
    exec 9>&-
    exec "$target/manager.sh" "$@"
fi
