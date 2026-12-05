# Security Autonomy Fixer

[English](README.md) · [AgentGraph 架构](../../docs/architecture/agent-graph_ZH.md)

Security Autonomy Fixer 是一个自包含的 L2 AgentGraph 应用。它读取目标 GitHub
Commit 和 SonarQube Findings，选择有界源码上下文，生成并评审 Patch，通过确定性
门禁与人工审批，经 GitHub 交付修改，重新检查 SonarQube，最后发布报告。

应用的全部配置位于本目录，并运行在通用 L1 Flowgent 引擎之上。Nodes、Edges、
Agents、Integrations 与验证资产属于本应用；引擎不包含 Security Fixer 专属调度逻辑。

## 一键真实 E2E 与企业鉴权预设

本地 runner 静默加载 `~/.secret.env` 等现有环境配置，显式导出的变量优先。
完整修复验收使用 `--e2e-llm-provider official`，需要 `DEEPSEEK_API_KEY`；
CI 从同名仓库 Secret 注入。真实 PR 交付还需要对目标测试仓库
`wl4g/rengine` 具有 Contents、Pull requests 写权限的令牌：本地使用
`GITHUB_TOKEN`，CI 配置 `FLOWGENT_E2E_GITHUB_TOKEN` Secret。
Actions 默认令牌仅限 Flowgent 仓库，无法向另一个仓库交付修改；缺少写权限时交付验收失败。

```bash
cd /home/agent/flowgent
HTTPS_PROXY=http://127.0.0.1:8800 make e2e-security-autonomy-fixer-with-helm
```

该命令统一完成构建、K8s Helm 部署、配置导入与真实用例验证，并验证
`GitHub OAuth → AuthGuard AuthN → Envoy JWT → AuthGuard AuthZ → Flowgent` 以及
LDAP 联邦 Principal 搜索/物化。成功后不会卸载 Helm；执行
`python3 runner.py --deployer k8s --access` 可保持人工体验所需的本地隧道。

部署固定使用 `e2e-flowgent-system`、`e2e-flowgent-workload-*` 等 namespace
作为环境隔离边界；namespace 内资源保持正式命名，不再重复 `e2e-` 前缀，并使用独立
Gateway controllerName 和特殊端口，
Flowgent/AuthGuard 数据分别使用 `e2e_flowgent` 与
`e2e_flowgent_authguard` schema，不会清理、读取或接管隔壁 AuthGuard 默认 E2E。

轻量 E2E 的应用级 JobManager 使用 128 MiB，TaskManager 和 Sandbox 使用
256 MiB（含驻留会话工作负载），以控制共享 8 GiB 开发节点的资源预留；正式部署默认值不变。

保留给人工验收的正式同源入口为 `https://flowgent.wl4g.com`。E2E Gateway 与
AuthGuard Application 默认直接使用该真实域名；仅在其他指定环境中才通过
`FLOWGENT_E2E_APPLICATION_HOST` 覆盖。运行时不要传 `--clean-after-run`，即可保留
导入的资源、运行记录和验证证据。Web 仍保留诊断用 NodePort `31080`，但其 API
反代只能进入受保护的 Flowgent listener，匿名请求会 fail-closed。保留的独立验收
账号保存在 `e2e-flowgent-authguard-system` 的 Kubernetes Secret
`acceptance-credentials` 中（运行日志不会
打印密码）；该密码验收账号特意关闭 TOTP。

可复制执行的人工验收步骤见
[`MANUAL_ACCEPTANCE.md`](MANUAL_ACCEPTANCE.md)。验收完成后执行
`python3 runner.py --deployer k8s --cleanup`：命令先走正常 Helm/Namespace
删除，仅在有界超时后对本 E2E 拥有的对象移除 finalizer，并最终确认 release、
namespace、Pod、PV 和集群级 E2E 资源均已消失。

AuthGuard 的 `authn.totp.enabled` 会启用 TOTP 注册/校验能力，并在 Application
metadata 中发布 `standalone.password.totp.enabled=true`，Hosted Login 据此显示验证码输入框；但该开关
本身不会强制每个密码身份都输入 TOTP。只有某个身份已经注册且存在未撤销的 TOTP
credential 时，服务端才会要求并校验验证码。本验收环境将其设为 `false`，因此保留账号
明确采用纯密码登录。

同一个入口还提供功能等价的 Docker Compose 部署模式：

```bash
HTTPS_PROXY=http://127.0.0.1:8800 make e2e-security-autonomy-fixer-with-docker
```

两种后端执行完全相同的有序 verifier 矩阵。K8s 后端使用 Helm、隔离
Namespace 与运行时 Pod；Docker 后端使用 `e2e-flowgent-docker` Compose Project
和进程内 standalone runtime。两者均真实部署 Flowgent/Web、PostgreSQL、MQTT、
Jaeger、LDAP、GitHub OAuth Mock、AuthGuard AuthN/AuthZ/Web、Redis 与 Envoy，并
使用独立前缀和非默认回环端口。

| 预设角色 | 典型金融企业职责 | 默认能力 |
| --- | --- | --- |
| Global Platform Security Administrator | 全球平台安全、受控 break-glass | 全部读写与删除 |
| Security Automation Owner | Security Autonomy Fixer 产品负责人 | 全部流程生命周期能力 |
| Application Security Analyst | EMEA AppSec 调查与修复运营 | 读取与非破坏性操作 |
| Independent Model Risk Approver | 独立模型风险与人工门禁审批 | 读取、审批；绑定要求 MFA |
| Regulatory Auditor | 内审/监管取证 | 全局只读 |

LDAP 预置组分别为 `global-platform-security`、`security-automation-owners`、`emea-appsec`、
`global-model-risk`、`global-regulatory-audit`。E2E GitHub 身份仅绑定全球平台安全
管理员角色；区域 LDAP 组采用租户范围 URN，策略执行 deny-by-default 和职责分离。为保持按需
配置，启用 LDAP 发现、GitHub 联邦及验收密码账户；原生 OIDC 统一签发业务 Token，
独立 Redis 保存一次性联邦与授权码状态；外部 OIDC Provider、Keycloak、SCIM 与自定义
发现连接器仍关闭。

macOS 搭配 ARM64 引擎时，仅 Flowgent 后端及其构建基础镜像自动选择原生
`linux/arm64`。API、JM、TM 与 Sandbox 共用该后端镜像，seccomp 通知过滤必须
匹配原生 Linux syscall ABI。Web、AuthGuard 和其余中间件保留各自平台策略，
包括已有的 SonarQube/Solana 原生例外；仍使用同一个正式 Dockerfile，不新建 VM。

## 应用边界

```text
security-autonomy-fixer/
├── runner.py
├── deploy/                       # horizontal service/component ownership
│   ├── flowgent/                 # official Docker links + config/ + docker-compose.yaml
│   └── <mock-xxx-service-or-case-dependency>/
│       ├── source/
│       ├── Dockerfile
│       ├── docker-compose.yaml
│       └── helm/
├── util/                         # generic helper entry points only
├── verifier/
│   ├── context.py                # shared context, lifecycle and application API
│   ├── infra/sNN_*.py
│   ├── core/sNN_*.py
│   ├── agentgraph/sNN_*.py
│   ├── otel/sNN_*.py
│   └── web/sNN_*.py
└── reports/                      # ignored evidence and rolling archives
```

正式中间件统一定义在 [`deploy/helm/flowgent`](../../deploy/helm/flowgent/) 和 [`deploy/docker/docker-compose.yaml`](../../deploy/docker/docker-compose.yaml)。本用例只继承配置，不另建 PostgreSQL、Redis、EMQX、Jaeger、Prometheus、Envoy 或 AuthGuard 部署目录。AuthGuard 与 AgentVault 一样通过正式 Helm Chart 依赖集成；身份 mock 与验收逻辑归用例所有。

通用运行时实现集中在 `tests/e2e_util/`，各 case 的 `util/` 提供规定名称的入口。镜像由 `E2EImagesDefinitions` 根据 `IN_GFW=true/false`（兼容 `IN_CN_GFW`）选择上游或阿里云地址。三个无第三方依赖的 Python mock 默认共用官方 Python 镜像；Dockerfile 仅用于按需打包，E2E 不额外构建中间镜像。已确认范围见 [review 清单](../../docs/development/use-cases-review_ZH.md)。UI 与主流程的遥测均关联持久化执行证据；已知运行时缺口明确失败。


| 资源   | 规范文件                                                                    | 作用                                                    |
| ------ | --------------------------------------------------------------------------- | ------------------------------------------------------- |
| 主流程 | [`security-autonomy-fixer.yaml`](deploy/flowgent/config/agent-graphs/security-autonomy-fixer.yaml) | 29 Nodes、33 Edges 的修复 DAG                           |
| 子流程 | [`sub-fix.yaml`](deploy/flowgent/config/agent-graphs/sub-fix.yaml)                                 | 三节点 analyze → patch → validate；当前为独立可复用定义 |
| Agents | [`deploy/flowgent/config/agents/`](deploy/flowgent/config/agents/)                                      | Supervisor、Detector、Fixer、三个 Reviewer 与 Git Role  |
| MCPs   | [`deploy/flowgent/config/mcps/`](deploy/flowgent/config/mcps/)                                          | GitHub 交付与 SonarQube Issue/Scan 访问                 |
| Envoy  | [`deploy/flowgent/config/envoy/envoy.yaml`](deploy/flowgent/config/envoy/envoy.yaml)                    | 声明式边缘代理配置，与部署代码分离                       |
| E2E    | [`runner.py`](runner.py)                                                  | 部署、验证、人工访问与可选清理的唯一入口               |

YAML Manifest 是可执行事实来源。本文解释其意图和当前行为；发生差异时，以
Manifest 与实际 E2E 证据为准。

集群模式统一命名为 `--deployer k8s`，旧值 `kubernetes` 仅作为兼容别名并
自动归一化。镜像导入会探测 k3s 内置 containerd、标准 Kubernetes containerd
的 `k8s.io` Namespace，以及本地 kind、minikube、k3d；不再硬编码某个
containerd Socket 或存储目录。远程/多节点集群可通过
`FLOWGENT_E2E_IMAGE_IMPORT_COMMAND` 配置带 `{image}` 或 `{archive}` 占位符的
导入命令。

Agent 默认通过 `--e2e-llm-provider=mock` 使用确定性 Fixture。指定
`--e2e-llm-provider=official` 时会选择已导入的 DeepSeek Provider，并在部署
Flowgent 前校验其 `api_key_env` 指定的环境变量。

## AgentGraph 契约

主流程有 **29 个 Nodes、33 条 Edges**，使用 8 种通用 AgentGraph Node：

| Node Type    | 数量 | 应用用途                                       |
| ------------ | ---: | ---------------------------------------------- |
| `tool`       |   11 | GitHub、SonarQube 与 Scanner MCP 操作                   |
| `agent`      |    7 | Finding 规范化、Patch 生成、Review、比较与报告 |
| `sandbox`    |    2 | 仓库 Clone 与有界源码读取            |
| `condition`  |    3 | Review 批准、PR 路由与完成路由                 |
| `committee`  |    1 | 确定性多数投票                                 |
| `supervisor` |    1 | 受 Quota 约束的编排决策                        |
| `human`      |    1 | Git 修改前的持久化人工审批                     |
| `noop`       |    3 | 否定条件前向兜底与终止节点                     |

外部 MCP 集成为 GitHub 与 SonarQube。Sandbox Script 还可在明确的 Network
Allowlist 下访问 GitHub 仓库、配置的 Proxy Endpoint 与 SonarQube。

## 端到端 DAG

```mermaid
flowchart TD
    N01[get-commit<br/>tool: GitHub] --> N02[scan-sonarqube<br/>tool: SonarQube]
    N02 --> N03[aggregate-issues<br/>agent]
    N03 --> N04[git-clone<br/>sandbox]
    N04 --> N05[read-source-files<br/>sandbox]
    N05 --> N06[generate-fixes<br/>agent]

    N06 --> N07[review-security<br/>agent]
    N06 --> N08[review-quality<br/>agent]
    N06 --> N09[review-arch<br/>agent]
    N07 --> N10[committee<br/>majority]
    N08 --> N10
    N09 --> N10
    N10 --> N11[supervisor-check]
    N11 --> N12{is-approved}

    N12 -->|true| N13[human-approval]
    N12 -->|false| N12F[review-needs-human<br/>noop]
    N12F --> N13
    N13 --> N14[check-existing-pr<br/>tool: GitHub]
    N14 --> N15{pr-exists}

    N15 -->|false| N16[create-branch]
    N16 --> N17[commit-fixes]
    N17 --> N18[create-pr]
    N15 -->|true| N19[commit-to-existing]

    N18 --> N20[trigger-rescan<br/>tool: StartAnalysis]
    N19 --> N20
    N20 --> N21[wait-rescan<br/>tool: WaitAnalysis]
    N21 --> N22[check-resolved<br/>tool: SonarQube]
    N22 --> N23[compare-results<br/>agent]
    N23 --> N24{fix-complete}
    N24 -->|true| N25[summary-report<br/>agent]
    N24 -->|false| N24F[remediation-incomplete<br/>noop]
    N24F --> N25
    N25 --> N26[notify-pr<br/>tool: GitHub]
    N26 --> N27[end<br/>noop]
```

全部箭头都是当前可执行的前向依赖。Review 反对意见进入持久化人工门禁，复扫
未完成结果进入最终报告。在 Node Reset 语义实现前，多轮修复必须使用显式有界
SubGraph 或 Run 边界。

## 业务阶段

|              阶段 | Nodes                                                                                                | 行为与数据边界                                                                             |
| ----------------: | ---------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
|    1. Commit 发现 | `get-commit`                                                                                         | 从 GitHub 读取 `${vars.repo}` 的 `master` Commit Metadata。                                |
|   2. Finding 发现 | `scan-sonarqube`                                                                                     | 对仓库 Project 和 `master` Branch 调用 SonarQube `GetIssuesSearch`。                       |
|   3. 规范化与排序 | `aggregate-issues`                                                                                   | 按 File/Rule 去重，按 Severity 排序，最多选择 10 个 Findings。                             |
| 4. 有界源码上下文 | `git-clone`, `read-source-files`                                                                     | Clone 到共享 Workspace，过滤生成代码；默认至多 1 个文件、2 个 Issues、每文件 12,000 字符。 |
|       5. 生成修复 | `generate-fixes`                                                                                     | 返回完整修正文件内容与结构化 Patch Metadata，而不是 Diff。                                 |
|  6. 多角色 Review | `review-security`, `review-quality`, `review-arch`                                                   | 三个 Agent 独立判断安全、质量和架构影响。                                                  |
|     7. 确定性控制 | `committee`, `supervisor-check`, `is-approved`                                                       | 多数投票保持确定性；Supervisor 受 Retry、Node、Injection 与 Action Quota 约束。            |
|       8. 人工门禁 | `human-approval`                                                                                     | 在任何 Git 修改前持久化 24 小时 Approve/Reject Gate。                                      |
|   9. 幂等交付路由 | `check-existing-pr`, `pr-exists`, `create-branch`, `commit-fixes`, `create-pr`, `commit-to-existing` | 选择新 PR 或已有 PR 路径，再推送完整文件内容。                                             |
|          10. 验证 | `trigger-rescan`, `wait-rescan`, `check-resolved`, `compare-results`, `fix-complete`                 | 按交付提交发起真实分析，等待对应 CE 任务，比较前后 Findings 并判断完成。                   |
|          11. 报告 | `summary-report`, `notify-pr`, `end`                                                                 | 生成结构化摘要，通过 GitHub Issue/PR Comment 发布并终止。                                  |

## Nodes 与 Edges

### Nodes

|     # | Node                                                               | Type         | 主要输入或动作                                      |
| ----: | ------------------------------------------------------------------ | ------------ | --------------------------------------------------- |
|     1 | `get-commit`                                                       | `tool`       | GitHub `get_commit`                                 |
|     2 | `scan-sonarqube`                                                   | `tool`       | SonarQube `GetIssuesSearch`                         |
|     3 | `aggregate-issues`                                                 | `agent`      | 用 `issue-detector` 规范化 `${scan-sonarqube}`      |
|     4 | `git-clone`                                                        | `sandbox`    | 在 GitHub/Proxy Allowlist 下 Clone                  |
|     5 | `read-source-files`                                                | `sandbox`    | 从 Workspace 选择有界文件与 Issues                  |
|     6 | `generate-fixes`                                                   | `agent`      | 生成受 Schema 约束的 `files` 与 `patches`           |
|   7–9 | `review-security`, `review-quality`, `review-arch`                 | `agent`      | 独立结构化 Patch Votes                              |
|    10 | `committee`                                                        | `committee`  | 三个 Review Decision 的多数投票                     |
|    11 | `supervisor-check`                                                 | `supervisor` | Quota 内的 `continue`、`retry`、`inject` 或 `abort` |
|    12 | `is-approved`                                                      | `condition`  | `${committee.decision} == true`                     |
|    13 | `human-approval`                                                   | `human`      | 24 小时持久化门禁                                   |
|    14 | `check-existing-pr`                                                | `tool`       | GitHub `list_pull_requests`                         |
|    15 | `pr-exists`                                                        | `condition`  | 当前 Manifest Expression 为 Literal `true`          |
| 16–19 | `create-branch`, `commit-fixes`, `create-pr`, `commit-to-existing` | `tool`       | 交付到 `fix/flowgent_sec_auto_fix`                  |
|    20 | `trigger-rescan`                                                   | `tool`       | Scanner `StartAnalysis`，绑定交付提交               |
|    21 | `wait-rescan`                                                      | `tool`       | Scanner `WaitAnalysis`，绑定任务，限时 1,200 秒 |
|    22 | `check-resolved`                                                   | `tool`       | 修改后 SonarQube `GetIssuesSearch`                  |
|    23 | `compare-results`                                                  | `agent`      | 分类 complete/partial/none/max-iterations           |
|    24 | `fix-complete`                                                     | `condition`  | Complete 或 Max-iterations Decision                 |
|    25 | `summary-report`                                                   | `agent`      | 结构化最终报告与 PR Number                          |
|    26 | `notify-pr`                                                        | `tool`       | GitHub `add_issue_comment`                          |
|    27 | `end`                                                              | `noop`       | 终止                                                |

### 条件 Edges

其余 27 条 Edges 是无条件依赖；以下 6 条携带显式 Boolean Condition：

| From           | Condition | To                       | 当前含义                                    |
| -------------- | --------: | ------------------------ | ------------------------------------------- |
| `is-approved`  |    `true` | `human-approval`         | Review 通过后直接进入持久化人工门禁         |
| `is-approved`  |   `false` | `review-needs-human`     | Review 反对时经可审计兜底 Node 进入同一门禁 |
| `pr-exists`    |   `false` | `create-branch`          | 新 Branch 与 PR 路径                        |
| `pr-exists`    |    `true` | `commit-to-existing`     | 推送固定已有 Branch 路径                    |
| `fix-complete` |    `true` | `summary-report`         | 修复完成后直接进入报告                      |
| `fix-complete` |   `false` | `remediation-incomplete` | 修复未完成时经可审计兜底 Node 进入报告      |

## 应用资源

| 资源              | 文件                                                      | 作用                                                                |
| ----------------- | --------------------------------------------------------- | ------------------------------------------------------------------- |
| Agent Definitions | `deploy/flowgent/config/agents/01-supervisor.yaml` 至 `07-git-agent.yaml` | Model、Instruction、Schema 与 Role 配置                             |
| LLM Provider      | `deploy/flowgent/config/llmproviders/deepseek.yaml`                       | Agents 使用的 Model/Provider Connection                             |
| GitHub MCP        | `deploy/flowgent/config/mcps/github.yaml`                                 | Commit/PR 查询、Branch 创建、文件推送、PR 创建与 Comment            |
| SonarQube MCP     | `deploy/flowgent/config/mcps/sonarqube.yaml`                              | Finding 发现、Export/Recheck 与修改后比较输入                       |
| Notifiers         | `deploy/flowgent/config/notifiers/email.yaml`, `webhook.yaml`             | 可导入的通知 Channel；29 节点主 DAG 当前以 GitHub Comment Tool 终止 |

运行时凭据 **MUST** 通过部署 Secret 或环境契约注入，**MUST NOT** 嵌入 AgentGraph、
Agent、MCP 或 README。

## 当前限制

1. `pr-exists.expression` 是 Literal `true`，因此当前 Manifest 总是选择
   `commit-to-existing`。可复用版本 **MUST** 从 `check-existing-pr` 输出导出条件。
2. Review 反对仍进入人工门禁，复扫未完成仍进入 `summary-report`；这是重复
   Node Reset 语义实现前的安全 One-shot Fallback。
3. `${vars.iteration}` 初始为 `0`，本流程不会修改它；`max_iterations` 比较本身
   不会实现重复执行。
4. Review Siblings 逻辑独立，但 JobManager 对每个 `Schedule()` 阻塞，因此当前
   仍顺序分派。
5. 复扫使用 E2E Scanner CI 适配器，必须关联实际交付 SHA、新的成功 CE 任务和同 SHA
   的分析版本；使用其他部署方式时，需要提供等价的 CI 适配器契约。
6. 主 Manifest 没有 Node 引用 `sub-fix`；它是独立可复用 AgentGraph，不属于 29 节点路径。

重复节点 Reset 语义实现前，可执行的多轮设计 **MUST** 使用有界 Node Retry 或
明确的 SubGraph/Run 边界。

## 验证与运维

在仓库根目录执行完整真实集群验收：

```bash
HTTPS_PROXY=http://127.0.0.1:8800 make e2e-security-autonomy-fixer-with-helm
```

统一 runner 会构建 Flowgent 镜像，通过根 Helm Chart 或功能等价的 Compose
拓扑部署 AuthGuard/Envoy，导入 `config`，并验证基础设施、LDAP Principal 发现、
GitHub OAuth、边缘 allow/deny 策略、Telemetry、API Server、Notifier、Controller、
MQTT、A2A、修复、PR 交付、Knowledge、共享 Workspace，以及通过已发布 Web UI
完成 sandbox AgentGraph 的真实 Chromium 创建、执行、更新与删除。CI 外执行浏览器场景前，
请安装 E2E 依赖和 Chromium：

```bash
python3 -m venv use-cases/security-autonomy-fixer/.venv
use-cases/security-autonomy-fixer/.venv/bin/python -m pip install -r use-cases/security-autonomy-fixer/requirements.txt
use-cases/security-autonomy-fixer/.venv/bin/python -m playwright install chromium
```

常用模式：

```bash
E2E_ARGS="--scenario 14 --skip-sonarqube --skip-build --skip-import --skip-deploy" make e2e-security-autonomy-fixer-with-helm
E2E_ARGS="--scenario 41 --skip-sonarqube --skip-build --skip-import --skip-deploy" make e2e-security-autonomy-fixer-with-helm
python3 use-cases/security-autonomy-fixer/runner.py --deployer k8s --access
E2E_ARGS="--clean-after-run" make e2e-security-autonomy-fixer-with-helm
make e2e-security-autonomy-fixer-with-docker
python3 use-cases/security-autonomy-fixer/runner.py --deployer docker cleanup
```

清理为显式选择：`--clean-after-run` 默认 false。普通成功运行会保留所选后端
供人工体验；启用该参数时只删除 `e2e-flowgent-*` Helm 资源与专用
Namespace，或 `e2e-flowgent-docker` Compose Project 及其命名 Volume。

生成内容统一组织为 `reports/round-XX/`：轮次根目录保存 verifier Markdown，
机器证据与截图放在 `evidence/<scenario>/`，跨 verifier 的瞬态状态隐藏在
`reports/.state/`。这些产物是执行证据，不是设计来源，**MUST NOT** 替代对
Manifest、REST State、MQTT Routing、PostgreSQL、Kubernetes Resource 或外部系统
结果的断言。

## 预期行为

1. **给定**主 Manifest，**当**加载时，**则 MUST** 包含 29 个唯一命名 Nodes、
   33 条有效 Edges，并符合上述 Node Type 数量。
2. **给定** SonarQube Findings，**当**选择源码上下文时，**则 SHOULD** 排除生成
   代码路径，并 **MUST** 遵守配置的文件、Issue 与字符上限。
3. **给定**生成的 Fixes，**当** Review 完成时，**则**三个 Vote **MUST** 在
   Supervisor 或人工审批前全部进入确定性 Committee。
4. **给定**任一 Git 修改，**当**它可执行时，**则** Committee、Supervisor、
   Condition 与持久化人工门禁 **MUST** 已全部通过。
5. **给定**任一交付分支，**当**代码被 Push 时，**则**流程 **MUST** 汇合到
   SonarQube Recheck、Comparison、Report 与 GitHub Comment。
6. **给定** Review 反对或复扫未完成，**当** One-shot Runtime 继续执行时，
   **则 MUST** 到达人工门禁或最终报告，且不得尝试重跑已完成 Node。
7. **给定**应用评审或 E2E 验证，**当**观察行为与本文冲突时，**则 MUST** 以
   可执行 Manifest 和实际 Runtime 证据为准。

真实分析组件位于 `deploy/sonar-scanner-service/`，直接复用固定版本的官方 SonarScanner
镜像，按 GitHub 提交 SHA 获取源码并执行分析。s31 记录初始 CE 任务、分析版本和
实际 finding；复扫必须对应交付提交与新的成功 CE 任务，并逐项查询选中的 finding。

当前 Java 源码分析没有编译依赖字节码，因此不能据此声称完整的字节码/类型解析覆盖。

新增 vNext 场景：`61` 验证Static SubGraph、Adaptive Supervisor 扩图、Seal、图 CAS
和决策重放；`62` 验证 10 个持久领取、重复完成、结果事务 Outbox 与旧 Attempt
拒绝。使用确定性 LLM 测试服务执行。这些是协议与编排验证；尚未实现的恢复边界见
[AgentGraph 实现边界](../../docs/architecture/agent-graph_ZH.md#agentgraph-领域与持久恢复)。

场景 `63` 验证 Sandbox 修改期间 SIGKILL、新 NodeRun Attempt 执行前恢复基线、
最终 WorkspaceSnapshot 校验、GraphRun 快照不可变及 GraphCheckpoint 一致恢复。
REST/MQTT 使用统一的 AgentGraph 领域命名，旧别名已删除。
