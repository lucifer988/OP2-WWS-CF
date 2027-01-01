[README .md](https://github.com/user-attachments/files/37067515/README.md)
# OP2-WWS-CF

OpenPPP2 的 Linux 安装和管理脚本。服务端装在 VPS 上，客户端装在需要使用 SOCKS5 的 Linux 机器上。

- 管理器版本：v1.6.0
- 默认 OpenPPP2 内核：1.0.0.26151
- 支持直连 WSS 和 Cloudflare WSS
- 安装后输入 `opp2cf` 即可管理

## 1. 安装前准备

准备两台 Linux 机器，推荐 Debian 13（x86_64 或 ARM64），不要在同一台机器上安装两个角色。

| 需要准备 | 服务端 | 客户端 |
| --- | --- | --- |
| root 权限 | 必须 | 必须 |
| 公网 IPv4 | 必须 | 不要求 |
| 域名 | 必须 | 不要求 |
| TUN 设备 | — | 必须 |
| 空闲 TCP 端口 | 443、20080 | 11080、11081 |

先保留 SSH 和云厂商控制台的访问权限。服务端安全组禁止公网访问 20080；443 只允许可信客户端（直连）或 Cloudflare 回源地址（CF 模式）。客户端不要对外开放 11080、11081。

普通受限容器可能无法运行。客户端还需要 `opp2tun` 和 `10.0.0.0/30` 不与现有网络冲突。

### 选哪种模式？

| | 直连（默认） | Cloudflare |
| --- | --- | --- |
| DNS | 灰云 / DNS only | 橙云 / Proxied |
| 证书 | 自己申请 | 脚本自动申请 Origin CA |
| 续签 | 外部 ACME 工具负责 | 脚本自动续签 |
| CF API Token | 不需要 | 需要 |

没有 Cloudflare 对此用途的书面授权，就选直连。相关限制见 [Cloudflare 服务条款](https://www.cloudflare.com/terms/)。

## 2. 下载脚本

**服务端和客户端都执行下面的命令。** 以下以 Debian 为例，先登录 root。

```bash
apt-get update && apt-get install -y git ca-certificates
cd /root
git clone https://github.com/lucifer988/OP2-WWS-CF.git
cd /root/OP2-WWS-CF
sha256sum -c SHA256SUMS && bash install.sh --deps && bash install.sh --check
```

看到 `运行环境依赖检查通过` 再继续。任何一步报错都先解决，不要跳过校验。

如果已经上传并解压了 ZIP，就进入实际解压目录执行最后一行，不必再 clone。

## 3. 安装服务端（二选一）

下面用 `vpn.example.com` 举例，请全部换成自己的真实域名。

### A. 直连 WSS

#### 第一步：设置域名

在域名的 DNS 管理后台添加 A 记录：

| 类型 | 名称 | 内容 | 代理 |
| --- | --- | --- | --- |
| A | vpn | VPS 公网 IPv4 | DNS only（灰云） |

不要为该子域名添加 AAAA 记录。域名必须是小写 ASCII，最多 64 字符。

#### 第二步：申请证书

**直连模式不会自动申请证书。** 已经有受信任的完整证书链和私钥，可以跳到第三步。

没有证书的 Debian 用户，可以使用外部 Certbot。例如，在域名已经解析到本机、80 端口空闲的情况下：

```bash
apt-get install -y certbot
certbot certonly --standalone -d vpn.example.com
```

将命令里的域名换成自己的。HTTP-01 验证期间需要允许公网访问 TCP 80；如果使用这种方式自动续期，后续验证也需要该端口可达。不能开放 80 时，请改用适合自己 DNS 服务商的 DNS-01 方案。

按 Certbot 提示操作。成功后检查：

```bash
ls -l /etc/letsencrypt/live/vpn.example.com/
certbot renew --dry-run
```

确认外部续期任务已经启用，例如 Debian 上检查 `systemctl status certbot.timer`。不要删除 Certbot 管理的证书目录。

#### 第三步：安装

在第 2 节下载的源码目录中执行：

```bash
bash install.sh 01
```

按下面顺序填写：

| 屏幕提示 | 输入 |
| --- | --- |
| 选择模式 | 直接回车 |
| 直连专用子域名 | 自己的域名 |
| 源站公网 IPv4 | VPS 的公网 IPv4 |
| PEM 完整证书链绝对路径 | `/etc/letsencrypt/live/vpn.example.com/fullchain.pem` |
| PEM 私钥绝对路径 | `/etc/letsencrypt/live/vpn.example.com/privkey.pem` |
| 确认启用 | `YES` |

证书和私钥路径必须在 `/etc` 下，私钥须无口令、root 所有且权限 600。

安装完成后执行：

```bash
opp2cf verify
```

脚本会自动监测证书文件变化并重载，但证书续签仍由 Certbot 等外部工具负责。

### B. Cloudflare WSS（仅限已获授权的用户）

#### 第一步：准备 Cloudflare

登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，确保域名已激活，准备一个专用且未被其他业务使用的子域名。

进入域名概览，找到 Zone ID。再进入个人资料的 API Tokens 页面，创建自定义 Token，仅授权这个 Zone。

所需权限：

| 权限 | 级别 |
| --- | --- |
| Zone | Read |
| DNS | Edit（及读取） |
| Zone Settings | Read |
| SSL and Certificates | Edit |
| Zone Settings | Edit（仅需要脚本修改设置时） |

不要使用 Global API Key。提前检查边缘证书覆盖该子域名，并在安全组中只允许 Cloudflare 回源访问 443。官方回源地址见 [IP 清单](https://www.cloudflare.com/ips/)。

#### 第二步：安装

在源码目录执行：

```bash
bash install.sh 01
```

依次输入：

| 屏幕提示 | 输入 |
| --- | --- |
| 选择模式 | `2` |
| 已取得书面授权 | 确认属实后输入 `YES` |
| 专用子域名 | 自己的域名 |
| VPS 公网 IPv4 | VPS 的公网 IPv4 |
| Cloudflare Zone ID | 刚才复制的 Zone ID |
| API Token | 刚才创建的 Token（输入时不显示） |
| 开始安装并启用自动续签 | `YES` |

如果之前已通过菜单 06 保存凭据，安装时不会再次要求输入。

脚本会检查 DNS、SSL 和 WebSockets。需要修改 Zone 设置时会再次要求输入 `YES`，这些设置可能影响同一域名下的其他网站，确认无影响再继续。

脚本自动创建缺失的橙云 A 记录（已有冲突记录不会覆盖）、申请有效期 365 天的 Origin CA 证书并启动服务。剩余有效期不超过 30 天时尝试自动续签。

```bash
opp2cf verify
```

如果提示公网入口尚未通过，先等待 DNS 和边缘证书生效，再检查防火墙并重新执行 `opp2cf verify`，不要反复安装。更多细节见 [CF 配置说明](docs/CLOUDFLARE.md)。

## 4. 把配置传给客户端

服务端安装成功后会自动生成导入文件，终端会显示类似：

```text
客户端导入文件（含密钥，权限 600）：/var/lib/opp2cf/export.ABC12345
```

没记住路径？在服务端重新执行：

```bash
opp2cf 17
```

每台客户端单独导出一份。

通过可信 SSH/SFTP 将该文件传到客户端的 `/root/opp2cf-client.json`。例如，若客户端可以通过 SSH 以 root 登录服务端，可在**客户端**执行：

```bash
scp root@服务端公网IP:/var/lib/opp2cf/export.ABC12345 /root/opp2cf-client.json
```

把公网 IP 和文件名换成实际值。首次连接请核对 SSH 主机指纹。如果 root SSH 登录被禁用，使用现有受信任的 SFTP/SSH 账号安全传输，不必为此开启 root 远程登录。

这个文件包含连接密钥，不要发给别人或上传到 GitHub。

## 5. 安装客户端

在客户端确认已完成第 2 节，然后执行：

```bash
chown root:root /root/opp2cf-client.json
chmod 600 /root/opp2cf-client.json
bash install.sh 02
```

最后一条命令要在源码目录运行。

- 导入文件绝对路径：输入 `/root/opp2cf-client.json`。
- CF 模式会额外要求确认授权。
- 确认 TUN 和路由没有冲突、应急控制台可用后，输入 `YES`。

## 6. 测试是否成功

在两端分别执行：

```bash
opp2cf verify
```

再在客户端执行：

```bash
curl -q --noproxy '' --proxy socks5h://127.0.0.1:11080 --max-time 15 -fsS -o /dev/null -w '%{http_code}\\n' https://www.debian.org/
```

返回 `200` 等 2xx 状态码，说明本次 SOCKS5 请求成功。

需要使用代理的软件填写：

| 项目 | 内容 |
| --- | --- |
| 类型 | SOCKS5 |
| 地址 | 127.0.0.1 |
| 端口 | 11080 |
| 用户名、密码 | 留空 |

这是客户端**本机**的代理，不是 VPS 公网代理，也不会自动让其他设备走代理。只在信任本机用户的环境中使用。

## 7. 日常管理

输入 `opp2cf` 打开中文菜单，也可以直接执行下面的命令。

| 命令 | 用途 |
| --- | --- |
| `opp2cf 15` | 查看运行状态 |
| `opp2cf 16` | 查看实时日志，Ctrl+C 退出 |
| `opp2cf 12` | 启动 |
| `opp2cf 13` | 停止（重启机器后仍暂停） |
| `opp2cf 14` | 重启 |
| `opp2cf 08` | 服务端重载直连证书 / 重签 CF 证书 |
| `opp2cf 17` | 服务端导出客户端配置 |
| `opp2cf 05` | 修改域名、密钥或客户端重新导入 |
| `opp2cf 18` | 检查网络和环境 |
| `opp2cf 19` | 备份 / 恢复 |
| `opp2cf verify` | 完整验收 |
| `opp2cf recover` | 恢复中断的配置事务 |

## 8. 测速和自动优选（可选）

先确保连接正常。单入口直连用户不必开启优选；只有存在多个可用且已获授权的同一服务入口时，优选才有实际意义。

在客户端运行：

| 命令 | 用途 |
| --- | --- |
| `opp2cf rank` | 下载测速并比较，不切换 |
| `opp2cf auto` | 自动测速与优选 |
| `opp2cf results` | 查看最近测速结果 |
| `opp2cf smart-status` | 查看智能模式状态 |
| `opp2cf auto-off` | 停止自动任务 |

普通自动优选默认近 24 小时测速预算为 4096 MiB。菜单 22 提供性能诊断，菜单 23 提供智能保速、速度优先和高峰加速。

速度优先预算约 100 GB，高峰加速预算 1 TiB，均可能消耗大量流量。不要为了追求速度随意开启。预算不等于运营商账单硬上限，目标 1000 Mbps 也不是速度保证。

进阶说明：[测速](docs/SPEED.md) · [性能](docs/PERFORMANCE.md) · [智能保速](docs/SMART.md) · [速度优先](docs/BOOST.md) · [高峰加速](docs/PEAK.md)。

## 9. 常见问题

| 问题 | 怎么处理 |
| --- | --- |
| `opp2cf: command not found` | 先完成 `bash install.sh 01` 或 `02`，仅安装依赖不会创建命令 |
| 443 或 20080 被占用 | 用 `ss -lntp` 查看占用，不要盲目停止其他业务 |
| 直连证书错误 | 检查域名、证书链、私钥权限和系统时间 |
| CF API 失败 | 检查 Zone ID、Token 权限和控制台实际状态，不要盲目重试写入 |
| 客户端导入失败 | 检查文件绝对路径、root 所有权、600 权限 |
| 缺少 TUN | 执行 `ls -l /dev/net/tun`，确认 VPS 支持 TUN |
| 客户端健康检查失败 | 检查服务端出口、DNS、443 安全组和日志 |
| 提示事务中断 | 执行 `opp2cf recover`，再执行 `opp2cf verify` |

排错优先执行 `opp2cf 15`、`opp2cf 16`、`opp2cf 18`。不要手动修改 `/var/lib/opp2cf/current` 链接。

直连客户端默认健康检查站为 `https://www.debian.org/`。如需使用自有 HTTPS 健康检查端点，可在部署客户端前配置 `/var/lib/opp2cf/health-url`（默认 HTTPS 端口、简单路径、无参数或令牌，返回 2xx 且响应小于 2 MiB）。

## 10. 更新和卸载

更新前运行 `opp2cf 19`，选择 `1` 备份，再将数据目录、旧脚本和服务定义离线加密保存。更新会短暂中断服务。

下载并核验新版源码，在**新版源码目录**运行：

```bash
sha256sum -c SHA256SUMS &&
bash install.sh --check &&
bash install.sh --update &&
opp2cf verify
```

适用于 v1.0.0 至 v1.5.1 的升级。不要在 `/opt/opp2cf` 中运行更新。旧实验 WS/TCP 实例应先迁移到 WSS。

已安装的 CF 实例若要改为直连，先准备新域名、DNS、证书和安全组，再在服务端执行 `opp2cf migrate-direct`，客户端用 `opp2cf 05` 重新导入。没有所需 CF 授权的旧实例应先停止两端服务。

完整卸载：

```bash
opp2cf 21
```

确认后会删除本机服务、程序、配置、私钥、Token 和本机备份。不会自动删除 Cloudflare DNS 记录、远程证书或外部 Certbot 证书。

---

程序目录：`/opt/opp2cf`  
数据目录：`/var/lib/opp2cf`  
命令入口：`/usr/local/bin/opp2cf`

本项目是独立社区管理器，与 [OpenPPP2 上游](https://github.com/liulilittle/openppp2) 和 Cloudflare 无隶属关系。管理器采用 MIT 许可。OpenRC 有兼容入口，但尚未实机验收；真实公网部署及证书签发的测试范围请查看 [测试报告](docs/TEST-REPORT.md)。

[运维说明](docs/OPERATIONS.md) · [安全说明](SECURITY.md) · [更新日志](CHANGELOG.md)
