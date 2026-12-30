# OpenPPP2-CF-Manager · v1.6.0

在两台 Linux 主机之间部署和管理 OpenPPP2。服务端接收 WSS 连接，客户端为**本机应用**提供 SOCKS5。默认使用直连 WSS，不需要 Cloudflare 账号。有相应授权时也可选 Cloudflare 回源。

```text
客户端主机                                      服务端主机
应用 → SOCKS5 127.0.0.1:11080 → OpenPPP2 ── WSS/TCP 443 ──→ OpenPPP2 → 目标站点
```

**第一次安装**：[准备环境](#从零部署) → [安装服务端](#安装服务端) → [导入客户端](#导入客户端) → [验证连接](#验证连接)。  
**已经安装**：运行 `opp2cf` 打开菜单，或查看 [常用操作](#常用操作) · [升级](#常规升级) · [测速与优选](#测速与优选) · [完整菜单](#命令与目录)。

> 本仓库是独立社区管理器，使用 OPENPPP2 `1.0.0.26151`，与上游及 Cloudflare 无隶属关系。安装时需要联网下载上游程序。首次部署不需要运行 `upgrade-peak.sh`，也不需要开启自动测速。

## 选择模式

| 模式 | 适用条件 | 证书与网络 |
|---|---|---|
| 直连 WSS，默认 | 使用自己管理的源站，不经 Cloudflare 代理 | 域名 A 记录包含源站。准备受信任的完整证书链与无口令私钥，独立管理续期。只向可信客户端地址开放 TCP 443 |
| Cloudflare WSS，可选 | 已获得允许此用途的书面授权，并符合适用合同 | 专用子域名、代理 A 记录、严格回源、WebSockets、Origin CA。外层防火墙只允许 Cloudflare 回源 |

[Cloudflare 自助订阅协议](https://www.cloudflare.com/terms/) 第 2.2.1 条 (j) 对提供 VPN 或类似代理服务有限制，(b) 还限制将代理域名流量发往未分配给它的地址。自助订阅用户未获明确书面许可时请使用直连模式，勿开启橙云或使用其代理网络。若适用单独合同，以实际授权范围为准。

## 从零部署

推荐 Debian 13、systemd、glibc、x86_64，使用独立主机及带外控制台。支持选择 aarch64 的官方包。需 Bash 5+、Python 3.9+（带 TLS 1.3）、jq 1.6+、OpenSSL、curl、CA 根库、unzip、iproute2、nftables、coreutils、util-linux（含 setpriv、flock、unshare、mount）及 diffutils。优先使用仍获发行版安全维护的版本。OpenRC 保留兼容入口，未实机验收。

- 两台主机均需 root、内核 nftables 权限、可用的 DNS、准确系统时间，以及访问上游发行包的 HTTPS 网络。保留专用表 `inet opp2cf_local` 和未分配 GID 64182。普通受限容器通常缺乏所需权限。
- 源站有公网 IPv4，443 和 20080 空闲。请先限制安全组，在允许列表中保留运维通道，始终禁止外部使用 20080。直连时避免把 443 开给无关来源。
- 客户端需 `/dev/net/tun`，可管理网络，`opp2tun`、`10.0.0.0/30`、11080、11081 可用。仅信任本机用户时使用此无密码 SOCKS5。请在外围防火墙拒绝所有非必要入站。
- 直连域名使用小写 ASCII，最多 64 字符。A 记录中必须有当前源站，可同时配置其它能提供相同服务的已授权公网 IPv4，不配置 AAAA。证书链与私钥必须在 `/etc` 下，推荐使用已配置自动续期的 ACME 客户端管理。例为 `/etc/letsencrypt/live/你的域名/fullchain.pem` 与同目录 `privkey.pem`。链文件以叶证书开头，私钥为 root 所有，权限 0600。支持指向 /etc 下安全目录的证书软链接。

### 两台主机都要执行

以下以 Debian 为例。使用 root 在两台主机上分别下载源码、校验文件、安装依赖。首次安装使用空目录，已有安装请看[常规升级](#常规升级)。

```bash
apt-get update && apt-get install -y git ca-certificates
cd /root
git clone https://github.com/lucifer988/OP2-WWS-CF.git
cd /root/OP2-WWS-CF
sha256sum -c SHA256SUMS && bash install.sh --deps && bash install.sh --check
```

确认校验全部通过并看到「运行环境依赖检查通过」再继续。`--deps` 调用系统包管理器，`--check` 不会创建服务。不要在同一台主机上依次安装两个角色。

## 安装服务端

**仅在有公网 IPv4 的服务端执行：**

```bash
cd /root/OP2-WWS-CF && bash install.sh 01
```

默认直连模式按回车，依次填写以下内容。示例域名、路径请换成实际值。

| 提示 | 填写内容 |
|---|---|
| 域名 | `vpn.example.com`，不带 `https://` 或端口 |
| 公网 IPv4 | 该域名 A 记录指向的服务端公网地址 |
| 完整证书链 | `/etc/letsencrypt/live/vpn.example.com/fullchain.pem` |
| 私钥 | `/etc/letsencrypt/live/vpn.example.com/privkey.pem` |

核对后输入 `YES`。完成后运行 `opp2cf verify`，保存终端提示的导出文件路径。需要重新导出时运行 `opp2cf 17`，每个客户端单独导出。

**如果使用已获授权的 Cloudflare 模式**，在 `01` 中选择 `2`，不要照填上面的直连证书路径。先按 [Cloudflare 配置说明](docs/CLOUDFLARE.md) 准备 Zone ID、专用子域名和限定权限的 API Token，检查严格回源和 WebSockets。部署完成后同样运行 `opp2cf verify`，再用 `opp2cf 17` 导出。

## 导入客户端

通过已验证主机身份的 SSH/SFTP，把服务端的 `/var/lib/opp2cf/export.XXXXXXXX` 传到客户端 `/root/opp2cf-client.json`。`XXXXXXXX` 表示本次实际生成的后缀。**文件包含共享密钥，不要发到聊天、工单或 Git 仓库。**

**仅在客户端执行：**

```bash
chown root:root /root/opp2cf-client.json && chmod 600 /root/opp2cf-client.json
cd /root/OP2-WWS-CF && bash install.sh 02
```

提示导入时填写 `/root/opp2cf-client.json`，不要填写服务端路径。已有客户端重新导入使用 `opp2cf 05`。验收通过后妥善保管或删除两端的临时文件。

## 验证连接

在服务端和客户端分别运行 `opp2cf verify`。随后在**客户端**执行下方测试。返回 `2xx` 表示经 SOCKS5 访问这个站点成功；仍需用实际业务程序确认目标可用。应用选择 SOCKS5，地址 `127.0.0.1`，端口 `11080`，支持时启用代理端 DNS 解析。其他设备上的 `127.0.0.1` 指向它们自己，不能直接使用这个地址。

直连客户端默认经 SOCKS 检查 `https://www.debian.org/`。若出口受限，可在运行 02 前把自己的 HTTPS 健康检查地址单独写到 `/var/lib/opp2cf/health-url`，只允许默认端口、简单路径、无令牌、无参数的地址，响应需为 2xx 且小于 2 MiB。建议为正式环境使用自有健康检查端点。外部端点异常可导致部署回滚。激活验证可用以下命令复查。

```bash
opp2cf verify
curl -q --noproxy '' --proxy socks5h://127.0.0.1:11080 --max-time 15 -fsS -o /dev/null -w '%{http_code}\n' https://www.debian.org/
```

## 常用操作

| 目的 | 命令 |
|---|---|
| 打开菜单、查看状态、查看日志 | `opp2cf`、`opp2cf 15`、`opp2cf 16` |
| 启动、停止、重启 | `opp2cf 12`、`opp2cf 13`、`opp2cf 14` |
| 证书续期后重载、检查链路 | `opp2cf 08`、`opp2cf verify` |
| 环境诊断、快照与恢复 | `opp2cf 18`、`opp2cf 19` |
| 彻底卸载 | `opp2cf 21`，会删除本机实例和数据，先做离线备份 |

### 常见问题

- **找不到 `opp2cf`**：只安装依赖不会创建命令。确认已完成对应角色安装，再试 `/usr/local/bin/opp2cf 15`。
- **服务端验证失败**：先核对 A 记录、证书链、系统时间、443 占用和安全组。CF 模式等待 DNS 与边缘证书生效后再验证，不要重复创建记录。
- **客户端导入失败或回滚**：检查导入文件权限、`/dev/net/tun`、地址与端口冲突，以及健康检查站点是否可达。用 `opp2cf 16` 查看原因。
- **提示事务中断**：按提示执行 `opp2cf recover` 后重新验证，不要手动修改 `current` 链接。

详见 [运维清单](docs/OPERATIONS.md) · [安全边界](SECURITY.md) · [测试报告](docs/TEST-REPORT.md) · [更新日志](CHANGELOG.md)。

## 常规升级

适用于 v1.0.0 至 v1.5.1。使用新下载并核验过的源码目录，不要在 `/opt/opp2cf` 内执行。先在旧版运行 19 备份并离线加密保管整个数据目录、旧脚本及服务文件。升级会短暂中断连接，请预留维护窗口。升级保留原来的部署模式，运行中的旧 CF 实例会继续通过 CF 连接。若不具备所需授权，**先在旧版两端执行 13 停止**，再升级并改为直连。

```bash
# 在新版源码目录，以 root 执行
sha256sum -c SHA256SUMS
bash install.sh --check
bash install.sh --update
```

- 已有 WSS 实例会迁移配置和原始服务模板。更新器不会覆盖自定义服务定义。旧 CF 服务端首次迁移会读取公开 IP 清单。若更新失败，安装器尝试退回原脚本、服务定义和当前配置。执行后核查服务状态。旧 WS/TCP 测试实例请先迁移到 WSS。
- **从 CF 切换为直连**，先准备新域名、直连 DNS、证书和可信来源安全组。在升级后的服务端执行 `opp2cf migrate-direct`，然后在客户端通过 05 导入新文件。切换后核对并按需撤销旧 Token、旧证书、旧记录及本地 cf.json。不要在需要保留历史站点的 Zone 上盲目清理。
- **继续使用已授权的 CF 模式**，参见 [CF 操作说明](docs/CLOUDFLARE.md)。原客户端导出文件仍支持导入。schema 2 直连文件需要新版管理器。

## 命令与目录

| 编号 | 功能 | 编号 | 功能 |
|---|---|---|---|
| 01 | 直连或 CF 服务端 | 12 | 启动 |
| 02 | 导入客户端 | 13 | 停止并跨重启暂停 |
| 03 | 上游版本变更或恢复 | 14 | 重启 |
| 04 | CF 端口与实验协议 | 15 | 状态 |
| 05 | 域名、密钥、重导入 | 16 | 日志 |
| 06 | 保存 CF 凭据 | 17 | 导出客户端参数 |
| 07 | CF 设置、DNS 和网段 | 18 | 环境与网络诊断 |
| 08 | 重载直连证书或重签 Origin CA | 19 | 本机快照或恢复 |
| 09 | 服务与链路检查 | 20 | 可信本地源码升级 |
| 10 | 下载测速与 IP 优选 | 21 | 删除本机实例与全部数据 |
| 11 | 自动优选、维护与日志 | 22 | 性能诊断与多入口 |
| 00 | 退出 | 23 | 高峰加速、智能保速、速度优先与入口来源 |

管理器安装到 `/opt/opp2cf`，命令入口为 `/usr/local/bin/opp2cf`。数据目录 `/var/lib/opp2cf` 内的 `releases` 存储上游包文件，`gens` 存储配置、证书和快照，`current` 指向当前生效目录。不要手动替换链接或原地编辑生成配置。管理器代码遵循 MIT 协议。上游二进制、真实凭据和证书未打包。

## 测速与优选

这些功能都是可选项。先验证基本连接，再根据流量费用选择模式。只想检查当前状态，用 `opp2cf smart-status`；只想比较入口、不切换，用 `opp2cf rank`（会下载测速）。

## 标准模式下自动测速和切换入口

已有 v1.1.0 或 v1.2.0 WSS 客户端时，按上方升级说明在客户端更新，再运行以下命令。首次安装请先按上方说明部署两端。

```bash
opp2cf verify
opp2cf auto
opp2cf results
```

目标默认 1000 Mbps。自动发现并轮换检查最多 512 个授权 IPv4，每轮优先选出 3 个候选进行独立隧道下载测速。即便都未达到目标，也会选本轮实测最快的入口。切换后再次实测，未改善就尝试恢复原配置。测速期间可能抢占业务带宽，切换时连接会短暂中断。首次开启前请核对流量费用、测速站和公共 DNS 查询范围。默认每轮最多预留 640 MiB，近 24 小时预算 4096 MiB，预算按小时保守统计。

查看 [带宽优选配置与操作](docs/SPEED.md)，了解如何添加已授权的地址来源、设置自有测速文件和调整预算。仅比较不切换可运行 `opp2cf rank`。关闭自动任务使用 `opp2cf auto-off`。单入口部署无法凭空增加带宽。

