# AI Factory OS — T2-C-01 统一 API 现状盘点与缺口定位

> 日期：2026-11-22 · 版本 v1.4.0
> 性质：**只读调查**。未修改代码、配置、生产数据或既有文档；未 commit / push / reset / clean / stash / checkout / restore。
> 结论：当前系统是 **CLI-first + 一个未认证的局部 HTTP 表面**，不是 API-First 统一网关。HTTP 已有健康、Verification/Evidence、LLM 管理、任务树视图/优先级、会话与聊天等真实功能，但统一身份、授权、请求审计、事件流、租户/数据根隔离和多数领域 API 均缺失。

---

## 1. 范围、方法与证据分级

### 1.1 调查范围

仅覆盖 API 统一交付所需范围：

1. API Gateway、路由、认证、授权、错误处理、事件/SSE。
2. Plugin / MCP 管理。
3. Agent / Runtime 管理。
4. Company / Organization / Project 管理。
5. Work / Task / Execution / Verification / Evidence 管理。
6. Resource / Configuration / Governance / Audit。
7. CLI 命令与上述 API/Service 的对应关系。

不重新审计 Plugin Kernel、MCP 接入或全仓架构；相关既有结论只引用 T2-A / T2-B 报告和当前代码调用链。

### 1.2 三层 API 必须分开看

| 层 | 本轮判据 | 示例 |
|---|---|---|
| 内部 Python API | 应用服务/Store 的真实函数调用链 | `kernel.register_plugin()`、`create_verification()`、`ProjectAdoption.register()` |
| HTTP API | FastAPI 路由 + 方法 + 请求处理函数 + 下游 Service | `POST /api/verifications` → `verification_service.create_verification` |
| CLI 命令 | `apps/cli/main.py:build_parser()` 注册的命令 → dispatch → Service | `factory verification create` → 同一 Verification Service |

“路由文件存在”“函数存在”“注释写了能力”均不构成能力已交付证据。只有真实调用链和可观察结果才算。

### 1.3 状态定义

- **VERIFIED**：该层有可执行调用链，并以隔离数据根做了真实调用；目标结果真实产生。该状态**不自动表示**认证、授权、审计已经完整。
- **IMPLEMENTED_UNVERIFIED**：代码调用链存在，但本轮没有该能力的真实端到端调用证据。
- **PARTIAL**：部分能力存在，但关键部分缺失，例如无统一 Service、无审计、存在平行实现、仅支持只读子集。
- **MISSING**：该层没有对应命令、路由或可用服务入口。

因此，一个功能可以“HTTP 功能 VERIFIED、治理状态 PARTIAL”：它能跑通，但不满足“没有 API 的能力不算完整交付”的最终标准。

---

## 2. 执行前保护状态

| 项 | 调查时快照 |
|---|---|
| 仓库 | `/home/shenl/projects/AI_factory_OS/ai-software-factory` |
| Git HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| stash | `0` |
| 已跟踪修改 | `267` |
| 未跟踪文件 | `55` |
| 合计工作区变化 | `322` |
| 目标报告 | 调查前不存在、无冲突 |

> 工作区已有大量并行开发修改，包括 `apps/api/main.py`、`apps/cli/main.py`、Plugin Kernel、MCP Client 等。本报告以**当前脏工作区**为事实源，不把 HEAD 当成当前运行状态。调查完成后并行工作仍可能继续变化。

所有 HTTP / Service 探针均使用 `/tmp` 下的临时 root；未对生产 `~/.factory` 执行读写操作。

---

## 3. 当前 HTTP Gateway 事实

### 3.1 真实入口

| 入口 | 行为 |
|---|---|
| `apps/api/main.py` | FastAPI 应用，`FastAPI(title="Factory API", version="0.1.0")` |
| `factory serve` | `apps/cli/main.py:5394` 起 uvicorn，默认 `127.0.0.1:8011` |
| `factory start --serve` | `apps/cli/main.py:1544-1559` 起同一 app，并显式 `_api._ROOT = Path(ctx.root)` |
| `python -m apps.api.main` | 默认 `127.0.0.1:8787`，支持 `--root` |
| `factory llm serve` | 独立的 OpenAI 兼容 stdlib HTTP 服务，不是统一 API Gateway |

### 3.2 路由规模

FastAPI `APIRoute` 实测：

```text
业务路由 = 41
GET      = 28
POST     = 13
PUT      = 0
DELETE   = 0
PATCH    = 0
```

另有 FastAPI 内置 `/openapi.json`、`/docs`、`/docs/oauth2-redirect`、`/redoc`。

路由按域分组：

| 域 | 路由 |
|---|---|
| Verification | `GET /api/verifications/plan`、`GET /api/verifications/policy`、`GET /api/verifications`、`GET /api/verifications/{id}`、`POST /api/verifications` |
| Evidence | `GET /api/evidence` |
| LLM Provider / Model | 20 条 `/api/llm/*` GET/POST 路由，覆盖 provider 列表/详情/更新/启停/删除、fallback、model 列表/详情/注册/更新/动作、能力验证、发现与观察 |
| Health | `GET /api/health` |
| Task Tree | `GET /api/trees`、`GET /api/trees/{plan_id}`、`/todo`、`/flow`、`/dataflow`、`/both`、`POST /priority` |
| Status / HTML | `GET /status`、`GET /`、`GET /chat` |
| Conversation / Chat | `GET /api/chat/health`、`GET /api/conversations`、`GET /api/conversations/{id}`、`POST /api/chat` |

应用是**单文件 monolith**，没有 router composition，没有版本前缀（如 `/api/v1`），没有按领域拆分的 Gateway 层。

### 3.3 认证、授权与多租户

实测路由 introspection：

```text
routes = 41
route.dependencies = []
route.dependant.dependencies = []
app.user_middleware = []
```

`apps/api/main.py` 中没有：

- `Depends` / `Security` / `HTTPBearer` / `OAuth2` / API Key；
- Authorization 头校验；
- request principal / tenant / workspace 上下文；
- route-level 或 service-level 授权；
- CORS；
- 请求审计中间件；
- rate limit；
- 标准错误 envelope / request-id / trace-id。

真实隔离探针（无 Authorization 头、临时 `_ROOT`）：

```text
GET /api/health                  200
GET /api/verifications           200
GET /api/evidence                200
GET /api/llm/providers           200
GET /api/trees                   200
GET /api/conversations           200
GET /api/chat/health             200
GET /api/verifications/policy    200

POST /api/trees/NOPE/priority    404  （不是 401/403）
POST /api/llm/providers/NOPE/enable  422  （不是 401/403）
```

结论：当前 HTTP 表面**没有认证，也没有授权**。权限拒绝、认证失败这类语义在 HTTP 层不存在；404/422 是业务对象不存在或参数错误，不是访问控制。

`_ROOT` 是模块级全局变量，不是请求级或 principal 级上下文。一个进程只能服务一个数据根，无法在同一 Gateway 中按用户/租户/工作空间隔离。

### 3.4 13 个无认证写入口

所有 POST 路由均无认证：

```text
POST /api/verifications
POST /api/llm/providers/{provider_id}/update
POST /api/llm/providers/{provider_id}/enable
POST /api/llm/providers/{provider_id}/disable
POST /api/llm/providers/{provider_id}/remove
POST /api/llm/fallback
POST /api/llm/models/{model_id}/verify
POST /api/llm/providers/{provider_id}/discover
POST /api/llm/models
POST /api/llm/models/{model_id}/update
POST /api/llm/models/{model_id}/{action}
POST /api/trees/{plan_id}/priority
POST /api/chat
```

真实写盘探针（临时 root）：

```text
POST /api/trees/PLAN-probe/priority → 200
节点 priority = P1
priority_source = manual
audit/audit_events.json exists = False
```

这说明写操作真实有效，但既无 principal，也无审计留痕。

### 3.5 `factory serve` 数据根错误（P0）

`factory serve` 的实现：

```text
apps/cli/main.py:5404  _os.environ.setdefault("FACTORY_ROOT", str(ctx.root))
apps/cli/main.py:5412  from apps.api.main import app as _app
apps/api/main.py:44    _ROOT = Path.home() / ".factory"
```

`apps/api/main.py` **不读取 `FACTORY_ROOT`**。因此：

- `factory --root /tmp/x serve` 打印的是 `/tmp/x`；
- 实际 API 仍操作 `~/.factory`；
- `factory start --serve` 因为显式执行 `_api._ROOT = Path(ctx.root)`，没有这个问题。

隔离探针结果：

```text
FACTORY_ROOT = /tmp/.../factory-env
api._ROOT     = /home/shenl/.factory
same          = False
```

这是数据根隔离 P0 问题，必须在 API 扩大前先修。

### 3.6 “只读界面”声明与真实行为不符

`factory serve` 打印“只读界面已启动”“只读 ✓ 不改数据”，但当前 app 有 13 个写路由，且已实测写入任务树与 Verification/Evidence。该文案会误导用户和发布脚本。

### 3.7 错误处理与请求契约

- 各路由直接返回 `JSONResponse` / `HTTPException` / FastAPI 默认 422；
- 没有统一 envelope，例如 `{ok, data, error, trace_id}`；
- 没有统一错误码、错误分类、request id 或可观测 correlation；
- 没有分页参数契约，列表接口直接返回全量；
- 没有幂等键、版本化、Depends 注入或 OpenAPI security scheme。

### 3.8 事件、SSE、WebSocket

`apps/api/main.py` 没有：

- `StreamingResponse`；
- `EventSource` / SSE；
- `WebSocket`；
- EventStore / AuditStore 订阅；
- 任何事件推送路由。

目前 CLI/Chat 的进度只能通过同步函数回调完成；HTTP 客户端没有实时事件流。

### 3.9 文档与现役事实漂移

- `docs/ssot/architecture.md:21-25`、`:152-155` 仍写 API 层已删、待从 CLI 重建。
- `docs/adr/0038-api-layer-retirement.md` 仍写手写 HTTP 层整体退役。
- 当前工作区实际存在 `apps/api/main.py`，有 41 条业务路由和 13 个写入口。

需要区分：ADR-0038 主要裁决的是旧 `src/ai_factory_os/api/` 和旧 `fastapi_adapter` 退役；`apps/api/main.py` 是之后新增的消费者入口。但当前 SSoT 没有登记这个现役 HTTP 表面，且其行为已超出“只读视图”，因此文档与实现已经漂移。

---

## 4. 领域能力矩阵

> `CLI 状态` 与 `HTTP 状态` 分开记录。功能 VERIFIED 不等于统一 API 交付完成。

### 4.1 Gateway / Health / 会话

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| 健康检查 | `factory status`、`doctor` | `GET /api/health` | 直接返回 `_ROOT` | 无业务服务，仅进程探活 | ✗ / ✗ | ✗ | 实测 200 | VERIFIED | VERIFIED（功能） |
| 静态 HTML | `factory status` / 文档生成脚本 | `GET /`、`/chat`、`/status` | 读 `apps/api/*.html` | 否 | ✗ / ✗ | ✗ | 路由存在；`/status` 是生成后的静态页 | IMPLEMENTED_UNVERIFIED | IMPLEMENTED_UNVERIFIED |
| 会话列表/详情 | `conversation list/show` | `GET /api/conversations`、`GET /api/conversations/{id}` | `services.conversation.understanding` | 是，CLI/HTTP 同服务 | ✗ / ✗ | ✗ | 实测无认证 GET 200 | IMPLEMENTED_UNVERIFIED | VERIFIED（功能） |
| 对话一轮 | 交互式 shell / `chat_turn` | `POST /api/chat` | `apps.cli.domains.chat.chat_turn` | **反向依赖消费者层**，不是应用服务 | ✗ / ✗ | ✗ | HTTP 未注入 `on_run`/`on_approval`；无完整 LLM 端到端证据 | VERIFIED（CLI 交互） | IMPLEMENTED_UNVERIFIED |
| OpenAI 兼容入站 | `factory llm serve` | `GET /health`、`/v1/models`、`POST /v1/chat/completions` | `infrastructure.llm.serve` + `LLMControlPlane` | 独立网关，不接统一 Gateway | 仅当 `AIFACTORY_GATEWAY_TOKEN` 配置时 Bearer；默认放行 | ✗ | 代码与 docstring；本轮未启动真实外部客户端 | IMPLEMENTED_UNVERIFIED | IMPLEMENTED_UNVERIFIED |

**Chat 的关键事实**：

- `apps/api/main.py:556-561` 调用 `CH.chat_turn(..., project=...)`，没有传 `on_run`、`on_approval`、`on_output`。
- `apps/cli/domains/chat.py:365` 的 `chat_turn` 只有在 `on_run is not None` 时才会执行模型生成的 `RUN:` 命令。
- 因此 HTTP Chat **可以聊天和持久化会话，但不会执行 `RUN:` 命令，也没有审批回路**。
- 即使未来注入回调，当前通过 `apps.cli.domains.chat` 反向依赖 CLI，不是正确的应用服务边界。

### 4.2 Plugin / MCP / Tool

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Plugin 注册/生命周期/健康/解析/执行 | `factory plugin list/inspect/enable/disable/status/health/resolve` | **无** | `infrastructure.plugins.kernel` + Plugin Kernel Store | 是（Kernel 是统一入口） | CLI 无 principal；Kernel 有 capability/permission 门 | Kernel `_audit` 已修，真实写入 AuditStore | T2-A 报告；`test_plugin_kernel.py` 52 项 | VERIFIED | MISSING |
| MCP 扫描/列出/连接诊断 | `factory mcp scan/list/test`；`test` 为诊断，不注册 | **无** | `plugins.tools.discovery`、`MCPClient`、`probe_server` | `mcp test` 与 Kernel 共用协议客户端，但不写 Kernel 状态 | CLI 无 principal；测试不注册不审计 | `mcp test` 按设计不写 Kernel 审计 | T2-B 报告：真实握手、10 个工具、真实 PID | VERIFIED | MISSING |
| MCP 服务生命周期/工具调用/权限拒绝 | 通过 `factory plugin` 与 Kernel 托管 | **无** | `MCPAdapter` → `kernel.register_executor` / `execute_plugin` | 是，MCP 已纳入 Kernel | Kernel 权限门禁 + Adapter 双重只读保护 | `MCP_SERVER_*` / `MCP_TOOL_*` 真实审计 | T2-B 报告；`test_mcp_plugin_integration.py` 32 项 | VERIFIED | MISSING |
| Tool 列表/详情/运行 | `factory tool list/show/run` | **无** | `plugins.tools.registry` + `plugins.tools.adapters` | **否**：直接调用 adapter，绕过 Kernel | 无 principal / 无 Kernel 权限链 | 无 Tool 级审计 | 代码链；本轮无真实 run 证据 | PARTIAL | MISSING |

Plugin/MCP 是目前最接近“能力 + 权限 + 审计”闭环的部分，但**完全没有 HTTP API**。Tool 是另一条绕过 Kernel 的平行实现。

### 4.3 Agent / Skill / Workflow / Runtime

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Agent 注册/列表/分配/释放 | `factory agent add/list/assign/assignments/release` | **无** | `plugins.agents.registry.AgentRegistry` + AgentStore + allocator | 仅 CLI 这一路，未进 Kernel 治理 | 无 principal | EventLogger（CLI 路径） | 代码链；无专项真实证据 | IMPLEMENTED_UNVERIFIED | MISSING |
| Skill 注册/列表 | `factory skill add/list` | **无** | `plugins.skills` / SkillStore / SkillRegistry | 独立 Registry，与 Kernel 并行 | 无 principal | EventLogger（CLI 路径） | 代码链；无专项真实证据 | IMPLEMENTED_UNVERIFIED | MISSING |
| Workflow 定义/运行/状态 | `factory workflow list/add/run/status` | **无** | WorkflowEngine / WorkflowLifecycle | 多套 Workflow 服务并存（execution / organization / product） | 无 principal | EventLogger（部分路径） | 代码链；无统一 HTTP 证据 | IMPLEMENTED_UNVERIFIED | MISSING |
| Runtime 注册/列表/测试/目录 | `factory runtime add/list/test/catalog` | **无** | `services.execution.runtime` RuntimeRegistry / RuntimeStore | Runtime 层有统一 Store，但 Execution 有多平面 | 无 principal | EventLogger | 代码链；无 HTTP 证据 | IMPLEMENTED_UNVERIFIED | MISSING |

### 4.4 Execution / Run

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| 执行记录/运行/状态 | `factory execution run/list/status` | **无** | `services.execution.service.ExecutionService` + RuntimeStore + ExecutionRunner | 一套执行平面 | 无 principal | EventLogger | 代码链；无 HTTP 证据 | PARTIAL（与 exec/run 多平面并存） | MISSING |
| Kernel 执行闭环/审批 | `factory exec run/status/approval` | **无** | `services.execution.kernel` + `ExecStore`（`exec/`） | 第二套执行平面 | 无 principal | EventLogger / exec approval 事件 | 代码链；无 HTTP 证据 | PARTIAL | MISSING |
| 任务/计划执行 | `factory run --task` / `factory run --plan` | **无** | `--task` 走 exec kernel；`--plan` 走 `bootstrap.scheduler_wiring` / scheduler | 第三套调度/执行装配 | 无 principal | EventLogger（部分） | 代码链；无 HTTP 证据 | PARTIAL | MISSING |

当前没有统一 Execution API。更严重的是，CLI 自身存在多个执行平面和 Store 语义，HTTP 若直接包其中一个，会把分裂固化为对外契约。

### 4.5 Company / Organization / Project

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Company 创建/查看 | `factory create company` → `services.organization.cli.cmd_company_create` | **无** | `OrgLifecycle` + `ProjectStore(root/org)` | 是（org 域服务） | 无 principal | 有 EventLogger / `event_seq` | 代码链 | IMPLEMENTED_UNVERIFIED | MISSING |
| Department 创建 | `factory create department` → `cmd_department_create` | **无** | `OrgLifecycle.create_department` | 是 | 无 principal | `_logger_scope` 打开但 lifecycle 未注入 logger；审计不完整 | 代码链 | PARTIAL | MISSING |
| 组织成员归属 | `factory org member list/set` | **无** | `AgentRegistry` / AgentStore | 成员归属写 Agent registry | 无 principal | **无 EventLogger** | 代码链 | PARTIAL | MISSING |
| Project 注册/列表/详情/文档 | `factory create project`、`factory project list/show/docs` | **无** | `ProjectStore` + `ProjectAdoption` | 是（organization 服务） | 无 principal | 注册链路有 org 事件；列表/部分读路径无事件 | 代码链 | IMPLEMENTED_UNVERIFIED | MISSING |
| Project 归属公司/部门 | `factory project org ...` | **无** | `ProjectStore.save_project` | 直接 Store 写入，未走统一 Application Service | 无 principal | **无明确事件** | 代码链 | PARTIAL | MISSING |
| Project Adoption / Build-Test Baseline | `factory project adopt`、`factory create project` | **无** | `ProjectAdoption` + `project_adoption` kernel | 分析、基线、快照有统一服务 | 无 principal | `ProjectAdoption(logger=None)` 后手工记 `ORG_PROJECT_CREATED`；其余无统一审计 | P-076 已由 T2-C-02 实测验收；20 项 P-076 测试 | VERIFIED（功能） | MISSING |

Organization 域有大量真实业务，但 HTTP 完全没有暴露；审计也不是一条统一链。

### 4.6 Work / Task / TaskTree / Verification / Evidence

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Task CRUD/状态 | `factory task create/list/status/update` | **无** | `services.work.TaskStore` / tasks | 是（CLI 路径） | 无 principal | EventLogger | 代码链；无 HTTP 证据 | IMPLEMENTED_UNVERIFIED | MISSING |
| TaskTree 读取/投影 | `factory tasktree list/show/todo/flow/dataflow` | `GET /api/trees`、`/{plan_id}`、`/todo`、`/flow`、`/dataflow`、`/both` | `decomposition` + `user_view` + `data_flow` | 是，CLI/HTTP 共用服务 | ✗ / ✗ | ✗ | 隔离 GET 200；T2-C-01 实测 | IMPLEMENTED_UNVERIFIED | VERIFIED（功能） |
| TaskTree 人工优先级 | `factory tasktree priority` | `POST /api/trees/{plan_id}/priority` | `decomposition.set_node_priority` / `clear_node_priority` | 是，HTTP 薄代理 | ✗ / ✗ | ✗ | 实测 200，priority=P1，audit 不存在 | IMPLEMENTED_UNVERIFIED | VERIFIED（功能） |
| TaskTree 编辑/声明/翻译/展开/拆解/确认 | `tasktree declare/workflow/staffing/edit/translate/expand/decompose/confirm` | **无** | `decomposition` 等 | 部分共用，但 HTTP 无面 | ✗ / ✗ | ✗ | 代码链 | PARTIAL | MISSING |
| Verification | `factory verification list/get/create/plan/trace` | `GET /plan`、`GET /policy`、`GET /`、`GET /{id}`、`POST /api/verifications` | `services.validation.verification_service` + VerificationStore + check_policy | 是，CLI/HTTP 共用 `create_verification` | ✗ / ✗ | **无**：`verification_store.emit_audit()` 无调用者，且相对导入坏掉后被 `except: pass` 吞掉 | `test_verification_service.py` 24 项；`test_http_check_and_policy.py` 31 项；无 HTTP TestClient 测试 | VERIFIED（功能） | VERIFIED（功能） |
| Verification trace | `factory verification trace` | **无** | 同一 Verification/Execution 读取链 | 是 | ✗ / ✗ | ✗ | 代码链 | IMPLEMENTED_UNVERIFIED | MISSING |
| Evidence | `factory evd ...` | `GET /api/evidence` | `evidence_store` / verification service | 部分共用；HTTP 仅列表 | ✗ / ✗ | ✗ | 隔离 GET 200 | IMPLEMENTED_UNVERIFIED | PARTIAL |

**Verification / Evidence 的审计缺陷**：

```text
verification_store.py:167  def emit_audit(...)
verification_store.py:170  from .audit.audit_event import AuditEvent
verification_store.py:192  except Exception: pass

全仓 rg "emit_audit(" → 只有定义，无调用者。
```

因此 Verification 写入不会自动形成审计；HTTP 写入也没有额外事件。该能力有业务服务但没有治理闭环。

### 4.7 LLM Provider / Model / Configuration

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Provider 列表/详情/新增/更新/启停/删除/fallback | `provider add/list/show/update/enable/disable/remove/fallback/use/...` | 20 条 `/api/llm/*` 路由覆盖主要管理面 | `infrastructure.llm.providers.management` | API 是 management 的薄代理；部分 CLI 视图另走 `ProviderRegistry` | ✗ / ✗ | 管理服务中未见 Audit/Event 调用 | `test_llm_management.py` 40 个测试函数；来源字符串断言，不是 HTTP 端到端 | PARTIAL（视图分散） | PARTIAL |
| Model 列表/详情/注册/更新/启停/删除/能力验证 | `model list/show/register/update/enable/disable/remove/capabilities/consistency/verify/verifications` | `/api/llm/models*` | management / capability_verification / discovery | 是，主要共用服务 | ✗ / ✗ | 未发现统一审计 | 相关测试存在；无 HTTP TestClient | PARTIAL | PARTIAL |
| Provider 真实发现 | `provider discover` / `model discover` | `POST /api/llm/providers/{id}/discover`、`GET /api/llm/discoveries*` | `infrastructure.llm.providers.discovery` | 是 | ✗ / ✗ | 无 | 代码链；HTTP 路由未做认证 | IMPLEMENTED_UNVERIFIED | PARTIAL |
| 统一配置 API | **无当前 `factory config` 命令** | **无** | provider 配置是实际配置面；`ProviderRegistry` 是另一视图 | 否 | ✗ / ✗ | 无 | 代码链 | MISSING | MISSING |

Provider/Model 是当前 HTTP 面最完整的管理域，但仍是**无认证、无请求审计、无统一配置契约**的管理 API。

### 4.8 Resource / Governance / Approval / Audit / History

| 能力 | CLI 入口 | HTTP 方法/路径 | Service / Store | 是否统一业务逻辑 | 认证/授权 | 审计 | 测试/真实证据 | CLI 状态 | HTTP 状态 |
|---|---|---|---|---|---|---|---|---|---|
| Resource 管理 | **无专属命令** | **无** | `services.resource` 主要是规则/能力装配，不是 Resource CRUD API | 否 | ✗ / ✗ | 无 | 代码链 | MISSING | MISSING |
| Governance 审批 | `factory approval list/decide/apply` | **无** | `services.governance.ApprovalGate` / ApprovalStore | 是（governance 面） | 无 principal | `approval decide` 有 best-effort exec 事件钩子；不保证全链审计 | 代码链 | PARTIAL | MISSING |
| 组织工作流审批 | `factory workflow ...` / org approval 路径 | **无** | `services.organization` 另有 approval store/gates | 与 governance ApprovalStore 平行 | 无 principal | 部分 org 事件 | 代码链 | PARTIAL | MISSING |
| Exec 审批 | `factory exec approval list/approve/deny/apply` | **无** | `ExecStore` + exec approval | 第三套审批/执行语义 | 无 principal | 部分 EventLogger | 代码链 | PARTIAL | MISSING |
| 审计 / 事件查询 | `factory event logs`、`history ...`、`memory ...`、`knowledge ...` | **无** | `infrastructure.events.EventStore` (`factory.db`)；`services.governance.audit.AuditStore` (`audit_events.json`) | **两套观测存储** | 无 principal | 无统一审计查询 API | 代码链 | PARTIAL | MISSING |
| 实时事件流 | 无 | **无 SSE/WebSocket** | EventStore / AuditStore 未接 HTTP | 否 | ✗ / ✗ | 无 | 代码检查 | MISSING | MISSING |

`AuditStore` 和 `EventStore` 不是同一事实源：Plugin Kernel/MCP 使用 AuditStore；大量 CLI 使用 EventStore；HTTP 两者都不使用。这会造成“控制台能看到事件、审计台看不到”、“插件有审计、Verification 没有审计”等分裂。

---

## 5. 当前真正可用的 API 能力

这里的“可用”指在隔离数据根上真实调用成功，**不代表已完成 API-First 交付**：

1. `GET /api/health`：进程/数据根探活。
2. Verification：计划、策略、列表、详情、创建真实可用；创建走 `verification_service` 并真实产生 Verification/Evidence。
3. Evidence：按过滤条件列表真实可用；没有详情/写入 API。
4. LLM Provider/Model：主要管理动作、能力验证和模型发现真实可用；功能面多于多数业务域。
5. TaskTree：列表、原始树、todo/flow/dataflow/both、人工优先级真实可用。
6. Conversation：列表与会话消息读取真实可用。
7. Chat：可以创建/复用会话并调用 `chat_turn` 聊天；**不能执行 `RUN:`，没有审批，依赖 CLI 模块**。
8. 静态 HTML：`/`、`/chat`、`/status` 可返回页面；`/status` 不是实时状态 API。
9. `factory llm serve`：独立 OpenAI 兼容入站面；默认无鉴权（未设置 token 时放行）。

**没有一条 HTTP 能力同时具备**：统一 principal、服务级授权、请求审计、统一错误契约、真实 HTTP 契约测试。按本轮“API First，CLI/API 同步交付”的标准，**当前没有任何能力达到完整统一 API 交付门槛**。

---

## 6. CLI 有、HTTP 没有的能力

### 6.1 完全缺失 HTTP 面的领域

| 领域 | 代表 CLI 命令 |
|---|---|
| Plugin / MCP | `plugin list/inspect/enable/disable/status/health/resolve`；`mcp scan/list/test` |
| Tool | `tool list/show/run` |
| Agent | `agent add/list/assign/assignments/release` |
| Skill | `skill add/list` |
| Workflow | `workflow list/add/run/status` |
| Runtime | `runtime add/list/test/catalog` |
| Execution / Run | `execution run/list/status`；`exec run/status/approval`；`run`；`run-status` |
| Company / Department | `create company`；`create department` |
| Organization | `org member list/set` |
| Project | `project list/show/docs/org/adopt`（只有创建/注册在 `create project`） |
| Task / TaskTree 管理 | `task create/list/status/update`；`tasktree declare/workflow/staffing/edit/translate/expand/decompose/confirm` |
| Verification 追溯 | `verification trace` |
| Evidence 详情 | `evd ...` 的详情/查询能力（HTTP 只有 `GET /api/evidence`） |
| Governance | `approval list/decide/apply`；组织/产品/exec 审批链 |
| Audit / History | `event logs`；`history ...`；`memory ...`；`knowledge ...` |
| Operations | `dashboard`、`metrics`、`console ...`、`checkpoint ...`、`recover`、`backup` |
| Workspace / Git / Change | `workspace init/show`；`git status/diff/commits`；`change ...` |
| Product / Intelligence | `product ...`；`intelligence ...`；`understand` |

### 6.2 CLI 命令面统计

当前实际顶层命令：**52**。`apps/cli/registry.py` 的 `API_CLI` 也正好是当前 52 个顶层命令；但 `FACTORY_CLI` 仍是旧的 91 命令表：

```text
FACTORY_CLI = 91
与当前实际命令重叠 = 34
表里有、实际没有 = 57
实际有、表里没有 = 18
```

其中 57 个陈旧命令包括 `config`、`audit`、`tools`、`release`、`artifact` 等。`API_CLI` 是 CLI 域映射表，**不是 HTTP API 生成器，也不能作为 HTTP 能力证据**。这说明“从 CLI 注册表自动生成 API”的设想目前缺少可靠的注册表基础。

---

## 7. API 有但权限/审计不完整的能力

### 7.1 全部 41 条业务路由

- 认证：无。
- 授权：无。
- 租户/工作空间隔离：无请求级上下文；只有进程级 `_ROOT`。
- 请求审计：无。
- CORS：无。
- 标准错误契约：无。
- request id / trace id：无。
- rate limit：无。

### 7.2 13 个写入口

所有写入口均可无认证调用；本轮已用 `POST /api/trees/PLAN-probe/priority` 证明：

- 返回 200；
- 真实修改任务树；
- 真实写盘；
- 没有产生 `audit/audit_events.json`。

### 7.3 Verification 专项

- `POST /api/verifications` 走统一 Service，业务结果可信；
- `VerificationStore.emit_audit()` 是死代码：零调用者，且相对导入错误被 `except: pass` 吞掉；
- 没有 HTTP TestClient 集成测试，只有源码字符串断言；
- 没有统一的“谁在何时以何身份创建了哪条 Verification”审计。

### 7.4 LLM 管理专项

- Provider/Model 的 13 个写 POST 没有认证；
- `management` / `discovery` / `capability_verification` 未发现统一 Audit/Event 调用；
- `test_llm_management.py` 的“CLI/API 共用服务”测试读取源码字符串，不是 HTTP 端到端；
- API 缺少 CLI 已有的 `provider use/test/usage/stats/compare/recommend/doctor` 和 `model test/vocabulary`。

### 7.5 Chat 专项

- `POST /api/chat` 没有认证；
- 没有 principal、会话所有权或项目访问控制；
- 直接 import `apps.cli.domains.chat`，API 依赖消费者层；
- 未注入执行/审批回调，因此不会执行 `RUN:`；
- 没有 SSE，只能同步返回整段答案；
- 不是统一 Chat Application Service。

### 7.6 OpenAI 兼容网关专项

- 独立进程、独立状态，不接统一 Gateway；
- 仅配置 `AIFACTORY_GATEWAY_TOKEN` 时校验 Bearer，默认无鉴权；
- 无请求审计、无 EventStore/AuditStore 集成；
- 构造 `LLMControlPlane()` 时没有显式注入 root，需后续确认其数据根隔离语义；
- 不能视为统一 API 的 `/v1` 面。

---

## 8. 缺少统一 Service 的重复实现

| # | 重复/分裂点 | 现状与风险 |
|---|---|---|
| 1 | Execution 三平面 | `factory execution` 用 `ExecutionService` + RuntimeStore；`factory exec` / `run --task` 用 kernel + ExecStore；`run --plan` 用 scheduler_wiring。HTTP 没有统一执行契约。 |
| 2 | Plugin Kernel vs 独立 Registry | MCP 已纳入 Kernel；Tool、Agent、Skill 仍是独立 Registry/adapter，权限和审计不一致。 |
| 3 | 两套审计/事件存储 | Plugin Kernel 用 AuditStore；CLI 多用 EventStore；API 两者都不用；Verification 审计是死代码。 |
| 4 | 多套审批 | governance ApprovalStore、organization workflow approval、exec approval 语义与存储不同。 |
| 5 | Chat 逻辑在 CLI 消费者层 | `apps/api/main.py` 反向 import `apps.cli.domains.chat`；正确的边界应是 Application Service，CLI/API 都只是消费者。 |
| 6 | Provider 管理视图分散 | runtime `providers.json` 经 management；catalog/registry 另走 ProviderRegistry；CLI 一些命令和 HTTP 管理面不是同一视图。 |
| 7 | CLI 注册表漂移 | `FACTORY_CLI` 91 个旧命令 vs 当前 52 个实际命令；`API_CLI` 是域映射，不是 HTTP 生成真源。 |
| 8 | 文档 SSoT 漂移 | architecture/ADR 写 API 退役/待重建，工作区已有 41 路由、13 个写入口的现役 HTTP app。 |

---

## 9. 建议优先实施的最小 API 补齐任务

> 以下是建议，不是本轮实现内容。顺序按依赖，不按功能“看起来容易”。

### P0 — 先建立统一 API 的最低安全地基

1. **统一认证与 principal**
   - 增加 request principal 注入（本地 token / bearer / future OIDC），并定义显式本地模式。
   - 非本地模式必须 fail-closed；不得默认放行。
2. **服务级授权**
   - 把“谁可以对哪个 root/project/plugin/task/verification 做什么”放进 Application Service 或统一 Policy，不允许每个路由自行判断。
3. **统一请求审计**
   - 由 middleware 或共享 audit adapter 记录 principal、action、resource、result、trace_id。
   - Plugin Kernel、Verification、HTTP 写入口统一写入同一审计事实源。
4. **修复数据根隔离**
   - `factory serve` 必须显式注入 `_ROOT = ctx.root`，或让 app 从 request/DI 读取 root；禁止环境变量假装注入。
   - 删除“只读界面”“不改数据”的错误文案，或先移除写路由。
5. **建立 HTTP 契约测试**
   - 每个 API 至少一个 TestClient/httpx 端到端用例；包含未认证、无权限、审计失败、root 隔离的反向测试。

### P1 — 补齐统一只读 API

6. **Project / Organization 只读 API**
   - project list/show/analysis/baseline/snapshot；
   - company/department/member 归属视图；
   - 共享 `ProjectStore` / `OrgLifecycle`。
7. **Plugin / MCP / Tool 只读 API**
   - plugin list/inspect/health/resolve；
   - mcp list/test 诊断（明确不属于 Kernel 托管写操作）；
   - tool list/show；
   - 与 T2-A/T2-B 的 Kernel 调用链共用，不新写注册表。
8. **Agent / Runtime / Execution 只读 API**
   - 明确唯一 Execution 事实源后再暴露；先用只读统一视图，禁止把三平面之一直接包装成对外契约。
9. **Task / TaskTree / Approval / Audit 只读 API**
   - task list/status；tasktree read/edit metadata；approval list；event/audit query。
   - 审计查询必须标明 AuditStore 与 EventStore 的关系，避免形成第二事实源。
10. **Chat Application Service**
    - 把 `chat_turn` 从 `apps.cli.domains.chat` 提取为应用服务；
    - CLI 和 HTTP 都调用同一服务；
    - 明确 `RUN:` 是否允许 HTTP 触发；若允许，必须走统一 Approval + Permission + Audit。

### P2 — 受控写 API 与实时能力

11. 受控写接口：project adoption/register、tasktree edit/confirm/priority、execution run/status、plugin lifecycle、MCP test（经 Kernel）、approval decide。
12. 统一错误 envelope、版本前缀、request id、分页、幂等键、rate limit。
13. SSE / WebSocket 事件流，统一由 EventStore/AuditStore 派生，不另造事件源。
14. 明确 OpenAI 兼容 `/v1` 与统一 Gateway 的关系；只有需要对外售卖时才独立成产品面，且必须继承统一认证、审计与配额。
15. 修正 architecture/ADR/registry 漂移，并决定 `apps/api/main.py` 是临时 view app 还是正式 Gateway。该决定必须先于继续扩张路由。

---

## 10. 测试与真实证据

### 10.1 本轮执行

```text
.venv/bin/python -m pytest -q \
  scripts/test_verification_service.py \
  scripts/test_http_check_and_policy.py \
  scripts/test_llm_management.py

111 passed, 9 warnings
```

### 10.2 路由与隔离探针

```text
APIRoute = 41 (GET 28 / POST 13)
route dependencies = []
app.user_middleware = []

无 Authorization:
GET /api/health                 200
GET /api/verifications          200
GET /api/evidence               200
GET /api/llm/providers          200
GET /api/trees                  200
GET /api/conversations          200
GET /api/chat/health            200
GET /api/verifications/policy   200

fake root:
FACTORY_ROOT != api._ROOT，api._ROOT 仍为 ~/.factory

真实写：
POST /api/trees/PLAN-probe/priority → 200
priority = P1
audit_exists = False
```

### 10.3 既有专项证据

| 证据 | 结论 | 来源 |
|---|---|---|
| Plugin Kernel | 52 项测试；只读不写盘；生命周期审计真实落盘 | T2-A 报告 |
| MCP Filesystem | 32 项测试；真实注册/启动/工具发现/调用/只读拒绝/审计/停止 | T2-B 报告 |
| Verification/HTTP policy | 55 项相关测试通过 | 本轮 111 项中 |
| P-076 Build/Test Baseline | 20 项测试；真实 npm build/test；空命令不进入执行器 | T2-C-02 验收 |

### 10.4 测试缺口

- 全仓未被 `TestClient` 覆盖的 HTTP 路由仍占绝大多数；
- `scripts/smoke_chain_links.py:4162-4193` 只检查 `factory serve -h`、源码中有 `uvicorn.run`、并导入 app 查路径，不发真实 HTTP 请求；
- `test_llm_management.py` / `test_verification_service.py` 的“CLI 与 API 共用服务”是源码字符串断言，不是行为测试；
- 没有认证、授权、审计、CORS、request id、root 隔离、SSE 的负向测试。

### 10.5 发布脚本漂移

`scripts/build-runtime-bundle.sh:80-81` 仍探测 `http://127.0.0.1:$PORT/api/dashboard`，但当前 app 没有 `/api/dashboard`。这会让该发布检查失败或误判，属于 API 面变更未同步的现成证据。

---

## 11. 最终结论

1. **真正可用的 API**：健康、Verification/Evidence、LLM Provider/Model 管理、TaskTree 读取与人工优先级、Conversation 读取、基础 Chat、静态页面；但全部缺少统一认证、授权和请求审计，且没有一条达到完整 API-First 交付标准。
2. **CLI 有、HTTP 没有**：Plugin/MCP/Tool、Agent/Skill/Workflow/Runtime、三套 Execution/Run、Company/Organization/Project、Task/TaskTree 管理、Approval/Governance、Audit/History、Operations/Metrics/Workspace/Git/Change/Product/Intelligence。
3. **HTTP 有但不完整**：全部 41 条路由无认证/授权；13 个写入口可无认证写盘；Verification 审计是死代码；LLM 管理无审计；Chat 无执行审批且反向依赖 CLI；OpenAI 网关默认无鉴权、无统一审计。
4. **重复实现/缺统一 Service**：Execution 三平面、Plugin 与 Tool/Agent/Skill Registry 并行、AuditStore 与 EventStore 双轨、三套审批、Chat 在 CLI 消费者层、Provider 双视图、CLI 注册表漂移、SSoT 漂移。
5. **最小补齐顺序**：先做认证/principal/授权/审计/root 隔离/HTTP 契约测试，再做 Project、Plugin/MCP、Execution、Task、Governance 的统一只读 API，最后才做受控写 API 与 SSE。不要继续在未认证的单文件 app 上堆路由。

**调查边界声明**：本报告只做现状盘点与缺口定位；未修改任何业务代码、配置、生产数据或既有文档。报告本身是唯一新增交付物。Git HEAD 未变；未 commit / push / reset / clean / stash / checkout / restore；未与 Plugin/MCP 相关文件产生修改冲突。
