# AuthGuard 集成

Flowgent 使用 AuthGuard **6.2.0**，Go SDK 固定到发布提交 `5d10a4a97fd9`。Helm 依赖来自 `oci://ghcr.io/wl4g/authguard-charts`，OCI 清单摘要为 `sha256:ae024157f2d83e2f118c055cea06d8631ad072d1989e11d9fcea06d28758d5aa`。仓库保存两层 Helm 锁文件和依赖包。

| 模式 | 部署 IAM | 启用业务集成 |
|---|---:|---:|
| 独立运行 | false | false |
| 随应用部署 IAM | true | true |
| 共用 IAM | false | true |

两个开关分别为 `authguard.server.enabled` 和 `authguard.integration.enabled`，默认独立运行。[随应用部署配置](../../deploy/helm/flowgent/values-bundled-iam.yaml) · [共用 IAM 配置](../../deploy/helm/flowgent/values-shared-iam.yaml)

## 部署

- 提供 cert-manager、Gateway API 和 Envoy Gateway 控制器。可用 `global.pki.issuerRef` 复用平台签发者，也可通过 `authguard.integration.pki.issuerRef` 设置 Flowgent 专用签发者。随应用部署时可由 AuthGuard 创建私有 CA 并签发 Flowgent 证书。新建网关时，先应用 Chart 的 PKI 资源并等待证书签发，再安装工作负载。
- 在 `authguard.integration` 填写 Application ID、HTTPS issuer、精确主机名与网关。随应用部署示例使用 `flowgent.wl4g.com`。更换域名时同步更新 issuer、OIDC 回调、Application 主机名与允许返回的 URI。提供 canonical JWKS ConfigMap，并在环境配置中启用实际所需的认证提供方。
- 分建 AuthN 和 AuthZ 的 Secret，每个 Secret 提供独立的 `env`。AuthN 使用其 canonical 签名私钥和提供方凭据。AuthZ 使用管理 API 凭据、canonical 公钥、作用域 HMAC 和重签名私钥。Flowgent 的校验 Secret 只提供作用域 HMAC 和 Base64 编码的重签名 PEM 公钥。使用 gRPC 解析作用域令牌时，为业务 Pod 配置 AuthZ CA。
- 共用 IAM 时，由管理员注册 Application、OIDC 客户端和策略绑定，并确认 SecurityPolicy 选中 Flowgent 的 API HTTPRoute。跨命名空间选择路由时，通过 `gateway.policyNamespace` 创建相应 ReferenceGrant。HTTPS 监听器需允许 Flowgent 的命名空间。不同源部署可通过 `authguard.integration.remoteBackends` 接入管理员批准的 Web、AuthN 和 AuthZ 后端，并协调 TLS 信任与跨命名空间授权。

## 请求与会话

Go SDK 使用 `ForApplication` 校验 AuthZ 重签名令牌，将令牌主体与签名作用域绑定，并核对 HTTP 方法及路径。策略使用 `urn:iam:prod:flowgent:flowgent-api:api/v1/*/graphs/**` 这样的 URN。图列表使用 `GET /api/v1/{namespace}/graphs`，其中 `graphs` 可作为 AuthGuard 行过滤键。通过 AuthGuard 管理 API 发布路由策略和 RoleBinding。Flowgent 将有效授权路径编译成参数绑定的 SQL 条件。公网 API 通过网关进入受保护的 :9999 端口，:9990 专供受信任的控制面。受保护的 A2A 入口为 `/api/v1/<namespace>/a2a`，使用独立的 `a2a` 资源类型，RPC 请求体的命名空间也必须在签名范围内。

同一 Web 镜像从 `/runtime-config.json` 读取集成开关。IAM 模式下按需加载访问管理、员工 Profile 和偏好菜单。切换页面时保留 Flowgent 顶栏。同源时 AuthGuard 完成 Authorization Code + S256 PKCE 并设置 HttpOnly Cookie。不同源时，为 Flowgent 注册 `browser_session: false` 的公共客户端，添加 `openid profile api` 作用域及精确的 `/authguard/oidc/callback` HTTPS 回调。Flowgent 将业务令牌保存在内存，提供给本应用的网关及嵌入页面。退出先清除本地会话，使用 issuer 公布的退出端点，或在下一次登录时要求重新认证。

[English](authguard-integration.md)
