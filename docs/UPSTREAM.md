# 上游核查记录

以下内容保留原包对上游实现的记录。v1.5.0 客户端实际使用 ws://域名[127.0.0.1]:11081/tun，由本机守护程序对外建立 WSS，逐连接核验主机名。直连模式使用本机受信证书链，不调用 CF API。下文原生 WSS 地址是上游解析能力说明。

## 性能相关核查

固定版本的 main.cpp 第 1285 行以 concurrent 减一配置调度器，原发行模板为 1。管理器按主机可用 CPU 写入该参数，并允许手动调节。VEthernetExchanger.cpp 的 ConnectTransmission 会在主会话已建立后创建额外数据传输并沿用会话 ID，因此仅在明确共享同一服务端实例时开启多入口。没有改变上游传输协议或开启 tun-mux。

在审阅的 SslSocket.h 和 SSL.cpp 路径中看到了 SNI 和证书链校验，未确认覆盖所有原生 WSS 连接的主机名校验。因此保留独立的外层 TLS 主机名检查，没有为了跑分改成原生 WSS 或关闭验证。没有引入额外的编译工具链或预编译转发器。

## 版本边界

核查对象为 [1.0.0.26151 Release](https://github.com/liulilittle/openppp2/releases/tag/1.0.0.26151)，标签指向 [8cc7864707503157c98dc24fac3be055be49b6ba](https://github.com/liulilittle/openppp2/tree/8cc7864707503157c98dc24fac3be055be49b6ba)。本次取回标签对应源码压缩包，逐文件对照两个发行包内的 appsettings.json，并读取两架构程序帮助。未做二进制可复现构建比对。管理器直接使用发行包内模板，不依赖 main 的新字段。

| 普通 Linux 构建 | 本次下载实算 SHA-256，与 GitHub API digest 一致 |
|---|---|
| openppp2-linux-amd64.zip | `ecf363dc80e2d4bc62197c819035505371546d554e80acfd3af3148fee474a05` |
| openppp2-linux-aarch64.zip | `eb49d5b2bb48d24d8400b93d120e15b6dc01cdf2b72e03057ac8bc244b34448c` |

仅解出 ppp、appsettings.json 和 cacert.pem。样例域名密钥、代理、后端、端口映射和静态 UDP 目标不应用于部署。上游程序和模板的授权见 [上游项目](https://github.com/liulilittle/openppp2)。

## 源码与落地选择

链接固定到上述提交，行号仅对该提交有效。

| 依据 | 行为与处理 |
|---|---|
| [main.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/main.cpp#L2178-L2229) 和同文件 1820、1896、2423 行 | 通过 --mode=server 或 --mode=client、--config=绝对路径、--rt=no 前台运行。正式运行检查 root。工作目录设为已校验发行目录，移走默认 appsettings.json 避免错误回退。 |
| [AppConfiguration.cpp 406–430](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/configurations/AppConfiguration.cpp#L406-L430) | 域名、路径或证书不符合条件会禁用相应监听，ws 为 0 会清空 host/path。服务端 WSS 用 443 和受限的 20080。客户端监听为 0，拨号 Host 和 Path 来自 URI。 |
| [AppConfiguration.cpp 739–751](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/configurations/AppConfiguration.cpp#L739-L751) | 此版加载 websocket.ssl.verify-peer，发行样例却放在 websocket 下。管理器纠正位置。另核查到 [main 快照](https://github.com/liulilittle/openppp2/blob/654db73a7526af8fafe67c23c44369bcc1f17706/ppp/configurations/AppConfiguration.cpp#L1932-L1934) 有外层字段兼容逻辑，不能倒推旧版。 |
| [VirtualEthernetSwitcher.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/app/server/VirtualEthernetSwitcher.cpp#L438-L473) 和 [sniproxy.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/net/proxies/sniproxy.cpp#L513-L565) | TCP、WS、WSS、两个 cdn 端口各自监听。cdn 是内部 SNI/HTTP 转发入口，匹配本站可转 loopback，其他目标另有解析路径。普通 Cloudflare 回源可直接指定 WSS 端口，管理器选 cdn=[0,0]。上游任一监听成功即可继续，因此健康检查要求目标端口真正可用。 |
| [UriAuxiliary.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/auxiliary/UriAuxiliary.cpp#L134-L233) 与 [VEthernetExchanger.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/app/client/VEthernetExchanger.cpp#L212-L314) | URI 提取方括号 IP，hostname 独立保留。形如 `wss://vpn.example.com[104.16.0.1]:443/tun`，仅语法示例。直连使用明确接受的 tcp://。清空 server-proxy，防止经代理重新解析。 |
| [VEthernetExchanger.h](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/app/client/VEthernetExchanger.h#L155-L175)、[IWebsocketTransmission.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/transmissions/IWebsocketTransmission.cpp#L94-L123)、[WebSocket.h](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/net/asio/templates/WebSocket.h#L56-L114) | 客户端将 URI 的 hostname/path 传至 WebSocket 握手。服务端读取请求后检查路径。 |
| [SslSocket.h](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/net/asio/templates/SslSocket.h#L60-L87) 与 [SSL.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/ssl/SSL.cpp#L50-L175) | 设置 SNI、TLS 1.3 和证书链校验。证书文件、链文件、私钥都要可读。Origin CA 单叶证书作证书及链文件，根证书单独供探测信任。同一连接上的证书主机名检查边界见 SECURITY.md。 |
| [VEthernetNetworkSwitcher.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/app/client/VEthernetNetworkSwitcher.cpp#L1051-L1136)、[VEthernetLocalProxySwitcher.cpp](https://github.com/liulilittle/openppp2/blob/8cc7864707503157c98dc24fac3be055be49b6ba/ppp/app/client/proxys/VEthernetLocalProxySwitcher.cpp#L77-L115) | HostedNetwork 分支会添加系统路由。选 --tun-host=no，同时仍创建 TUN。代理存在通配地址回退路径，额外限制客户端端口外部访问。 |

## Cloudflare v4

| 官方接口 | 本项目行为 |
|---|---|
| [Zone](https://developers.cloudflare.com/api/zones/methods/get/) | GET /zones/{id}，校验激活状态及域名归属。 |
| [列出记录](https://developers.cloudflare.com/api/dns/records/methods/list/) 与 [创建记录](https://developers.cloudflare.com/api/dns/records/methods/create/) | GET 按完整名称查询，缺失才 POST 一条 TTL 自动、代理开启的 A 记录。 |
| [读取](https://developers.cloudflare.com/api/zones/settings/methods/get/) 与 [修改](https://developers.cloudflare.com/api/zones/settings/methods/edit/) | GET/PATCH ssl 和 websockets。仅收到独立确认才 PATCH。参见 [Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/) 和 [WebSockets](https://developers.cloudflare.com/network/websockets/)。 |
| [Origin CA](https://developers.cloudflare.com/ssl/origin-configuration/origin-ca/) 与 [POST /certificates](https://developers.cloudflare.com/api/ssl/origin-ca-certificates/methods/create/) | Bearer Token，本地 RSA 2048 生成 CSR，hostnames 单域名、request_type 为 origin-rsa、requested_validity 为 365。部署前校验叶证书、域名、期限与私钥。 |
| [GET /ips](https://developers.cloudflare.com/api/ips/methods/list/) 和 [可代理端口](https://developers.cloudflare.com/fundamentals/reference/network-ports/) | 获取 ipv4_cidrs 限制候选地址。WSS 限制在官方 HTTPS 端口集合。 |

这些选择属于本管理器的部署策略，没有将其表述为上游作者推荐。
