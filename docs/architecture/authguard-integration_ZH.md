# AuthGuard 集成边界

Flowgent 不再实现认证、身份联邦、Session、Role、Policy、API Key 或授权决策；这些
职责全部归 AuthGuard 及其 Envoy Gateway 集成所有。

Flowgent API 使用官方 `authguard/sdk/golang` 模块，锁定到 v4.0.0 对应的源码提交
`58ab8f4b5d17`。v4.0.2 的 SDK 源码与该提交一致。由 `AuthguardAuthzClient.ForApplication("flowgent")` 先校验网关重签 JWT
的签名、业务 audience 与 Principal，再校验签名访问上下文，
并按 HTTP 动作调用 `CurrentScopeForAction`，防止 READ 上下文被复用于 UPDATE/DELETE。
Adapter 把
`urn:iam:prod:global:flowgent:<tenant>:namespace/<namespace>/**` Grant 编译为
嵌入官方 `model.SqlScope` 的 `FlowgentSqlScope`，由 Repository 附加到业务查询。每个
Repository 声明自身的实体资源路径，例如 `graphs/{agent_graph_id}` 或
`runs/{graph_run_id}/node-runs/{node_run_id}`。Adapter 先根据签名请求中的 `resource_urn`
选择匹配映射，再由 SDK 编译 allow/deny Grant，避免共表别名互相越权。读取、更新、删除
均附加该谓词；创建与 upsert 则通过候选行查询或事务校验授权范围。Helm 关闭集成时，
`FlowgentSqlScope` 使用空实现，因此 Flowgent 不会强制依赖 AuthGuard 运行时。

API Service 默认是 `ClusterIP`。公网请求必须经过 AuthGuard 管理的 Gateway 并进入
`:9999` 受保护监听器；缺少、无效、过期、动作不匹配或冲突的 AuthGuard Context
一律失败关闭。Controller、JM、TM、Sandbox 与 Notifier 使用独立的 `:9990` 内部
控制面监听器，其 dummy SDK scope 仅用于维持分布式执行，不实现任何 Flowgent AuthN，
也不得挂载到公网 Gateway。

当 AuthGuard 与 Flowgent 位于不同 Namespace 时，Flowgent Namespace **MUST** 通过
Gateway API `ReferenceGrant` 显式允许 AuthGuard `SecurityPolicy` 选择受保护的
`HTTPRoute`。E2E 拓扑把 AuthGuard 作为独立 Release 部署到
`e2e-flowgent-authguard-system`，只把 Adapter Secret 同步到 Flowgent Namespace，
并让同源 Hosted Login 与账户安全页面继续位于 Gateway 后。生产 Chart 也可通过
`authguard-middleware.enabled` 选择由 Umbrella Chart 管理 AuthGuard 依赖。

LDAP Discovery、GitHub Login、Hosted Login、Principal 生命周期、Role、Policy 与
授权审计均在 AuthGuard 中配置和运维。Flowgent Helm Chart 只负责是否部署 AuthGuard
依赖，并提供 Adapter Resource Mapping 与 SDK 验签密钥环境变量。

当前锁定的中间件是 `oci://ghcr.io/wl4g` 下的 `authguard-charts` 4.0.2。
元数据采用 v2 的 `bizApp`、`federation` 和结构化 `standalone` 能力字段。
用户认证仪式只建立 AS Session；业务 Token 与浏览器 Cookie 统一通过原生
Authorization Code + S256 PKCE 签发。本地 E2E 在 localhost Gateway 同源注册
`flowgent` 公共客户端；生产环境必须使用实际 HTTPS Issuer
`https://flowgent.wl4g.com` 与精确的回调 URI。

4.0.2 的运行配置使用 snake_case 和根级 `applications`。AuthN/AuthZ 分别通过
`secrets.kubernetes.authnSecretName` 与 `authzSecretName` 读取独立 `env` 载荷。
AuthN 持有规范令牌签名、MFA 和登录提供方凭据；AuthZ 持有 API Key、Scope HMAC、
发现凭据与 `authn.resign` 私钥。业务 Pod 只接收 Scope HMAC 与重签公钥，拒绝其他
业务 audience 的令牌。

集成部署需要启用 `application.tls.enabled` 并指定共享 `global.pki.issuerRef`，
跨 Namespace 使用 ClusterIssuer。Flowgent 自主管理 API/Web 的独立 Certificate、
HTTPS 监听器、CA 挂载及 BackendTLSPolicy；应用路由选择 `https`，HTTP 只发出 308
重定向。Gateway 到业务及 AuthGuard 后端、Web 到业务 API 均验证 CA 与 DNS SAN；
ext_authz 使用 TLS，无需应用 mTLS。先准备证书并等待 Ready，再安装 Helm 工作负载
和 Envoy certgen；复用现有 cert-manager controller。证书更新后需滚动重启文件加载型
工作负载，CA 轮换期间保留重叠信任。未启用集成的普通部署保留原有 HTTP 默认行为。

E2E 验收账号经管理员邀请、设置密码和绑定 TOTP 完成激活。公共注册保持关闭，不增加
Turnstile 或 SMTP fixture；密码和 TOTP 因子仅保存在隔离 Namespace 的验收 Secret。

React 宿主按需从同源 `/auth/assets/authguard-remoteEntry.js` 加载 ESM Remote。
业务侧栏与账户菜单都进入 `/access-management/*`，保留宿主 Header，由 Remote
拥有管理侧栏。三个独立菜单组件同步七种 Remote 语言及亮色、暗色、系统主题；
业务文案目前提供中英文，其他语言回退到英文。返回操作恢复原业务 URL，直接深链
默认返回 `/dashboard`；加载失败也保留返回入口。管理 API 使用 Chart 提供的
`/auth/management/api/*` 路由和 Remote 的显式凭据契约，宿主不把共享服务 Token
写进前端包或浏览器存储；账户安全页面使用当前用户 Session。


OCI Chart Manifest 摘要为
`sha256:e0e27b2c04c2572329a55718782f7752dac4b3a7d1dab87138a3f28972bf3e4d`；
入库 tgz 的 SHA-256 为
`4b3ddd643038f16f73a8434c84f4d4b2e03f5018dac759c1b0a5e7a34dcf6c85`，与上游
v4.0.2 GitHub Release 附件一致。

[English](authguard-integration.md)
