# 已获书面授权时使用 Cloudflare

请先核对[自助订阅协议第 2.2.1 条](https://www.cloudflare.com/terms/)及自己的合同，尤其是 VPN、类似代理和未分配的入口 IP 限制。没有相应许可时使用 README 的直连流程。

1. 准备已激活 Zone、Zone ID、单独且未使用的子域名。核对边缘证书覆盖该主机名。用云防火墙限制 WSS 仅接受 Cloudflare 回源，禁止辅助端口 20080 公网访问。保持 SSH 与控制台可用。
2. 使用限定到该 Zone 的 API Token，按需授予 Zone 读取、DNS 读写、Zone Settings 读取、SSL and Certificates 编辑。只有需要修改严格模式或 WebSockets 时才给 Zone Settings 编辑。可提前用 06 保存。不要使用 Global Key，也不要把令牌写入命令行。
3. 服务端 01 选择 2 并确认已取得授权。输入域名和公网 IPv4。管理器检查 DNS 冲突、严格校验和 WebSockets，先取得全部变更确认，再按需提交并回读。修改 Zone 设置会影响同区其他站点。已有 origin_pull 时保留更严格的模式。只创建缺失的代理 A 记录，冲突时退出。
4. 本地生成 RSA 私钥和 CSR，请求单域名 Origin CA，验证官方根证书摘要、域名、用途、有效期和私钥。边缘与源站分段建立 TLS。自定义 Origin Rules、WAF 及其他套餐规则需要管理员自行检查。
5. 用 09 和 `opp2cf verify` 检查。公网握手尚未通过时首次部署返回非零，保留本机服务供诊断。等 DNS 和边缘证书生效后复测，不要重复 01。使用 17 导出，客户端 02 导入。CF 客户端健康检查经 SOCKS 请求 Cloudflare 的 HTTPS trace 地址。

服务端维护任务每约 300 秒执行一次。证书剩余不超过 30 天时申请新证书，自动尝试间隔至少 24 小时。每天核对一次官方 IPv4 回源清单，内容变化时重启并验证。07 可立即核对，08 可手动重签。旧证书不会自动撤销。远端操作记录保存在 `cloud-changes.jsonl`，不含 Token 和私钥。若 API 超时，先在控制台确认写入状态。回滚本机配置不会撤销远程操作。部署前另存旧的 Zone 设置和 DNS 清单。

仅在授权覆盖对应地址时使用 10、11 和候选清单。网段过滤无法证明具体地址被分配给你的域名。自动测速使用相同域名和 SNI，按实际隧道下载速度选择，详见 [带宽优选](SPEED.md)。更换地址会重启服务。04 更换 WSS 端口后需要同步两端和外层防火墙。

相关官方资料包括 [Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/)、[Origin CA](https://developers.cloudflare.com/ssl/origin-configuration/origin-ca/)、[WebSockets](https://developers.cloudflare.com/network/websockets/) 和 [回源 IP](https://developers.cloudflare.com/fundamentals/concepts/cloudflare-ip-addresses/)。
