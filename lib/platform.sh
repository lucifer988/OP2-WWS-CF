#!/usr/bin/env bash
die() { printf '错误：%s\n' "$*" >&2; exit 1; }
ask() { local answer; read -r -p "$1 " answer || die '输入中断'; printf '%s' "$answer"; }
confirm() { [[ $(ask "$1 输入 YES 确认") == YES ]] || die '已取消'; }
arch_name() {
    case "$1" in
        x86_64|amd64) echo amd64 ;;
        aarch64|arm64) echo aarch64 ;;
        *) return 1 ;;
    esac
}
package_family() {
    case "$1" in
        debian|ubuntu|linuxmint|devuan|raspbian) echo apt ;;
        rocky|almalinux|centos|rhel|fedora|ol) echo dnf ;;
        arch|manjaro|artix) echo pacman ;;
        alpine) echo apk ;;
        opensuse*|sles) echo zypper ;;
        gentoo) echo emerge ;;
        *) return 1 ;;
    esac
}
deps() {
    local family
    family=$(package_family "$(. /etc/os-release; echo "$ID")") || die '请按 README 手动安装依赖'
    case "$family" in
        apt) apt-get update; apt-get install -y jq curl unzip openssl ca-certificates python3 iproute2 nftables util-linux mount coreutils diffutils ;;
        dnf)
            if ! command -v curl >/dev/null; then dnf install -y curl; fi
            dnf install -y jq unzip openssl ca-certificates python3 iproute nftables util-linux diffutils ;;
        pacman) pacman -S --needed jq curl unzip openssl ca-certificates python iproute2 nftables util-linux coreutils diffutils ;;
        apk) apk add jq curl unzip openssl ca-certificates python3 iproute2 nftables util-linux coreutils diffutils gcompat ;;
        zypper) zypper install jq curl unzip openssl ca-certificates python3 iproute2 nftables util-linux coreutils diffutils ;;
        emerge) emerge --ask app-misc/jq net-misc/curl app-arch/unzip dev-libs/openssl app-misc/ca-certificates dev-lang/python sys-apps/iproute2 net-firewall/nftables sys-apps/util-linux sys-apps/coreutils ;;
    esac
}
runtime_check() {
    local t
    for t in jq curl unzip openssl python3 ip ss nft flock sha256sum timeout install readlink mktemp setpriv cmp stat sync awk; do
        command -v "$t" >/dev/null || die "缺少 $t，请按 README 安装依赖"
    done
    (( BASH_VERSINFO[0] >= 5 )) || die '需要 Bash 5+'
    setpriv --help | grep -F -- --pdeathsig >/dev/null || die 'setpriv 缺少 --pdeathsig'
    python3 -I -c 'import sys,ssl;assert sys.version_info >= (3,9) and ssl.HAS_TLSv1_3' || die '需要 Python 3.9+ 和 TLS 1.3'
    jq -ne 'all([1,2][];numbers)' >/dev/null
    [[ $(jq --version) =~ ^jq-(1\.([6-9]|[1-9][0-9]+)|[2-9]) ]] || die '需要 jq 1.6+'
    curl --version >/dev/null || die 'curl 不可用'
    arch_name "$(uname -m)" >/dev/null || die '仅支持 x86_64、aarch64'
}
init_kind() {
    if [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null; then
        echo systemd
    elif [[ -d /run/openrc ]] && command -v rc-service >/dev/null; then
        echo openrc
    else
        return 1
    fi
}
download() {
    curl -q -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 12 --max-time 180 --retry 2 "$1" -o "$2"
}
verify_file() {
    local sum
    sum=$(sha256sum "$1") || return 1
    [[ ${sum%% *} == "$2" ]]
}
pinned_sha() {
    case "$1" in
        amd64) echo ecf363dc80e2d4bc62197c819035505371546d554e80acfd3af3148fee474a05 ;;
        aarch64) echo eb49d5b2bb48d24d8400b93d120e15b6dc01cdf2b72e03057ac8bc244b34448c ;;
        *) return 1 ;;
    esac
}
valid_version() { [[ $1 =~ ^[0-9]{1,10}(\.[0-9]{1,10}){3}$ ]]; }
verify_release() {
    local dir=$1 f version=${2:-${1##*/}} arch manifest
    for f in ppp base.json cacert.pem files.sha256 archive.sha256; do
        [[ -s $dir/$f && ! -L $dir/$f ]] || die "缺少或不可信的文件 $f"
    done
    [[ ! -L $dir && ! -e $dir/appsettings.json ]] || die '发行目录包含意外的默认配置或链接'
    if [[ $version == 1.0.0.26151 ]]; then
        arch=$(arch_name "$(uname -m)") || die '处理器架构不支持'
        case "$arch" in
            amd64) manifest=a7ba3a0dbb4fe9162341e1482145407456e45f17cde6f1544b0bf370fa3f3b04 ;;
            aarch64) manifest=8e5ea7b76f49a6e4b22f91d0a4b501855c81a763900d5bcb0c760a707e1cf9fa ;;
        esac
        [[ $(cat "$dir/archive.sha256") == "$(pinned_sha "$arch")" ]] || die '基准版本 ZIP 摘要不符'
        verify_file "$dir/files.sha256" "$manifest" || die '基准版本文件清单摘要不符'
    fi
    (cd "$dir" || exit; sha256sum ppp base.json cacert.pem | cmp -s - files.sha256) || die '发行文件完整性校验失败'
}
unpack_release() {
    local archive=$1 dest=$2 sha=$3 f
    verify_file "$archive" "$sha" || die '发行包 SHA-256 不符'
    mkdir -p "$dest"
    for f in ppp appsettings.json cacert.pem; do
        [[ $(unzip -Z1 "$archive" "$f") == "$f" ]] || die "文件缺失或重复 $f"
        unzip -p "$archive" "$f" > "$dest/$f"
        [[ -s $dest/$f ]] || die "空文件 $f"
    done
    chmod 700 "$dest/ppp"
    jq -e '.websocket.ssl.ciphersuites and .key["protocol-key"] and .key["transport-key"] and
        .tcp.listen and .udp.static and .client["socks-proxy"] and .server' "$dest/appsettings.json" >/dev/null
    mv "$dest/appsettings.json" "$dest/base.json"
    printf '%s\n' "$sha" > "$dest/archive.sha256"
    (cd "$dest" || exit; sha256sum ppp base.json cacert.pem > files.sha256)
}
check_bin() {
    local dir=$1 ver=$2
    verify_release "$dir" "$ver"
    local status=0
    (cd "$dir" || exit; timeout -k 3 12 ./ppp --help > "$TMP/help" 2>&1) || status=$?
    [[ $status == 0 || $status == 255 ]] || die "ppp --help 异常退出 ($status)"
    awk -v ver="$ver" '$1=="Version:" && $2==ver {found=1} END{exit !found}' "$TMP/help" || die '版本自检失败，请检查 CPU / glibc'
    grep -Fq -- '--mode=' "$TMP/help" || die '未找到 --mode'
    grep -Fq -- '--config=' "$TMP/help" || die 'ppp --help 运行失败，检查架构、glibc、CPU 和版本'
}
fetch_release() {
    local ver=$1 sha="" arch dest
    valid_version "$ver" || die '版本应为四段数字'
    arch=$(arch_name "$(uname -m)")
    dest="$D/releases/$ver"
    if [[ $ver == "$PIN" ]]; then
        sha=$(pinned_sha "$arch")
    else
        sha=$(ask "非基准版 $ver，输入已独立核实的官方 $arch ZIP SHA-256")
        [[ $sha =~ ^[0-9a-f]{64}$ ]] || die '无效 SHA-256'
        confirm '未核查该版本的配置语义，继续更新会重启服务。'
    fi
    if [[ ! -d $dest ]]; then
        download "https://github.com/liulilittle/openppp2/releases/download/$ver/openppp2-linux-$arch.zip" "$TMP/release.zip"
        unpack_release "$TMP/release.zip" "$TMP/pkg" "$sha"
        check_bin "$TMP/pkg" "$ver"
        mv "$TMP/pkg" "$dest"
    else
        [[ $(cat "$dest/archive.sha256") == "$sha" ]] || die '已有版本摘要不同'
        check_bin "$dest" "$ver"
    fi
}

client_preflight() {
    [[ -c /dev/net/tun ]] || die '缺少 /dev/net/tun'
    if ip link show opp2tun >/dev/null 2>&1; then die 'opp2tun 已存在'; fi
    ip -j -4 route show table all | python3 -IB "$BASE/lib/net.py" routes || die '无法确认 TUN 路由无冲突'
}
