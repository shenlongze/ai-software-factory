# AI Factory OS — API Gateway / MCP / Plugin / Foundation Integration

> 日期：2026-11-25
> 仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`
> 分支：`main`
> HEAD：`47ab4ad9c9396cf73e8c8a97ac19f81fdb3490fc`

## 0. 结论

**ACCEPTED — 本轮实施、隔离检出验证和全量回归均通过；代码已具备形成完整 Git 提交批次的条件，但尚未 commit。**

本轮没有重新实现 Plugin Kernel、MCP Runtime、Router 或安全体系，而是：

- 核实并固定了完整 API 安全基线；
- 确认四个 HTTP Router 装配到同一 FastAPI App；
- 找到 API/CLI 的最小运行时依赖闭包；
- 修复 Lifecycle API 对“承载当前请求的进程”执行 stop/restart 的架构冲突；
- 在 `git archive HEAD` 隔离树中只叠加候选 31 个文件，验证独立导入、启动和运行。

## 1. 实际实施内容

### 1.1 API Gateway 与安全入口

`apps/api/main.py` 当前真实装配：

- `PluginReadRouter`
- `PluginWriteRouter`
- `MCPReadRouter`
- `MCPWriteRouter`
- `MCPInstallRouter`
- Foundation API 路由
- 既有 TaskTree / Chat / LLM / Verification / Evidence API

同一 App 内统一使用：

- 实例级 `ApiConfig.root`；
- `ApiInstanceLock` 单进程 Root 锁；
- `install_security(app, config)`；
- Bearer Authentication；
- `Principal`；
- deny-by-default `authorization_rule()`；
- Governance `AuditStore` 请求审计；
- MCP lifespan shutdown。

真实路由枚举：

```text
routes=77  method_paths=81  duplicates=0
foundation=12  plugin=8  mcp=12
```

### 1.2 `apps/api/security.py`

该文件 814 行，Git 未跟踪，但属于必需完整模块，不是 Foundation 增量：

- Bearer Token：环境变量、显式 auth file、`<root>/api/auth.json`；
- Token 摘要使用 SHA-256，比较使用 `hmac.compare_digest`；
- 无配置 fail-closed；
- `PUBLIC_PATHS` 仅含最小健康探活和必需的文档入口；
- `FactoryBearer` 写入 OpenAPI；
- 请求认证失败、授权拒绝、业务成功/失败均写审计；
- 审计失败返回 `500 request audit unavailable`，不伪装成功。

权限域：

| 域 | Scope |
|---|---|
| Plugin | `plugin:read`, `plugin:manage`, `plugin:admin` |
| MCP | `mcp:manage`, `mcp:call`, `mcp:install` |
| Repair | `repair:read`, `repair:execute` |
| Uninstall | `uninstall:read`, `uninstall:execute` |
| Lifecycle | `service:read`, `service:manage` |

代表性规则：

```text
GET  /api/v1/plugins                         -> plugin:read
POST /api/v1/plugins                         -> plugin:manage
POST /api/v1/plugins/{id}/enable             -> plugin:manage
POST /api/v1/mcp/servers/{id}/start          -> mcp:manage
POST /api/v1/mcp/servers/{id}/tools/{t}/call -> mcp:call
POST /api/v1/mcp/installations               -> mcp:install
POST /api/foundation/repair/execute          -> repair:execute
POST /api/foundation/uninstall/execute       -> uninstall:execute
POST /api/foundation/service/stop            -> service:manage
```

## 2. Lifecycle API 修复

### 2.1 根因

HTTP stop/restart 请求由目标 API 进程自己处理。同步停止该进程会导致：

- 响应尚未完成；
- 请求审计尚未可靠落盘；
- 当前进程无法在响应返回后验证自身退出；
- start 在已有同 Root API 实例时还会触发单实例锁冲突。

### 2.2 修复

`src/ai_factory_os/services/foundation/lifecycle.py`：

- `start_from_running_api()`：当前 API 已可服务该 Root，返回 `ALREADY_RUNNING`；不启动第二实例、不写生命周期状态。
- `stop_from_running_api()`：返回 `REFUSED`；不发送信号。
- `restart_from_running_api()`：返回 `REFUSED`；不停止当前实例，也不启动第二实例。
- `stop()`：在验证 PID/starttime/cmdline/root 之前增加自 PID 最后防线；即使状态文件误写成本进程，也绝不 kill 自身。
- `restart()`：传播安全拒绝的 `REFUSED`，不再将其混淆为普通 `STOP_FAILED`。

`apps/api/main.py`：

- `POST /api/foundation/service/start` → `200 ALREADY_RUNNING`
- `POST /api/foundation/service/stop` → `409 REFUSED`
- `POST /api/foundation/service/restart` → `409 REFUSED`

真实外部生命周期仍由 CLI / supervisor 使用同一 `LifecycleService`：

```text
CLI start --daemon -> LifecycleService.start() -> child API -> health verify
CLI stop           -> LifecycleService.stop()  -> identity verify -> SIGTERM
CLI restart        -> stop verify -> port verify -> start verify
```

### 2.3 状态转换

| 操作 | 外部 CLI / supervisor | 当前 API 内 HTTP |
|---|---|---|
| start | `STOPPED → STARTING → RUNNING` | `RUNNING → ALREADY_RUNNING` |
| stop | `RUNNING → STOPPING → STOPPED` | `RUNNING → REFUSED` |
| restart | `RUNNING → STOPPED → RUNNING` | `RUNNING → REFUSED` |
| status | 只读 | 只读 |

## 3. 真实验证

### 3.1 干净导出

使用 `git archive HEAD` 导出到 `/tmp`，只叠加下述 31 个候选文件；Python 使用 `-S`，显式设置导出树的 `apps/` 与 `src/` 路径，避免 editable install 回落到当前工作区。

验证结果：

```text
API import                          OK
CLI import                          OK
FastAPI create_app + TestClient      OK
未认证业务请求                        401
有权限 Plugin 列表                    200
CLI doctor / repair / uninstall / status OK
真实 Uvicorn API 启动                OK
/api/health                         200 且无敏感信息
/api/foundation/service/status      RUNNING
/api/foundation/service/start       ALREADY_RUNNING，PID 不变
/api/foundation/service/stop        409 REFUSED，进程仍存活
外部 LifecycleService.stop          进程真实退出
残留 API/MCP 进程                    无
```

### 3.2 Wheel 构建与安装

在同一个 31 文件候选 overlay 上执行隔离 wheel 构建，不写入当前仓库：

```text
pip wheel . --no-deps
 → ai_software_factory-1.4.0-py3-none-any.whl
 → wheel 内容核验通过（共 433 个条目）
 → apps/api/security.py、main.py、chat.html
 → ai_factory_os/infrastructure/plugins/*
 → ai_factory_os/services/foundation/lifecycle.py
```

随后安装到临时 venv，并从 `/tmp`（不在源码目录）验证：

```text
factory --version                    AI Factory OS v1.4.0
apps.api.main.__file__               venv/site-packages/apps/api/main.py
/api/health                          200
/api/v1/plugins（有 plugin:read）     200
factory doctor --json --category F1-01  成功
```

这证明候选闭包不只是源码树可导入，也已通过 wheel 打包和安装后运行。

### 3.3 专项回归

| 测试集 | 结果 |
|---|---|
| `scripts/test_foundation_api_cli_integration.py` | `9 passed` |
| `scripts/test_f4_startup_lifecycle.py` | `20 passed` |
| API/Plugin/MCP/Foundation 联合回归 | `288 passed` |

联合回归包含：

- API 安全、Root 隔离、认证失败、授权失败和审计；
- 真实 Uvicorn 并发请求；
- Plugin Kernel / Plugin Read / Plugin Write；
- MCP Read / Write / Session Manager / Install；
- MCP 假 Server 与官方 filesystem 慢测；
- Foundation Doctor / Repair / Uninstall / Lifecycle。

### 3.4 全量

```text
1366 passed, 1 skipped, 12 warnings in 427.17s
```

唯一跳过：

```text
scripts/test_mcp_response_limit.py:359
npx 不可用
```

原因：全量测试使用临时 `HOME`，该慢测按固定 `Path.home()/.nvm/.../npx` 探测；这是测试环境路径限制，不是产品失败。

## 4. 修改文件

本轮代码修改：

| 文件 | 修改 |
|---|---|
| `apps/api/main.py` | Lifecycle API 改为实例内幂等 start 与显式 stop/restart 拒绝 |
| `src/ai_factory_os/services/foundation/lifecycle.py` | 新增强制安全边界与自 PID 防护 |
| `scripts/test_foundation_api_cli_integration.py` | 增加真实 Uvicorn 自管理拒绝、审计、进程存活测试 |
| `docs/audit/AI_FACTORY_OS_FOUNDATION_API_CLI_INTEGRATION.md` | 更新为最终接线结论 |
| `docs/audit/AI_FACTORY_OS_API_GATEWAY_MCP_PLUGIN_INTEGRATION.md` | 本报告 |

此前已存在、本轮核实并纳入候选闭包的文件不再重复改写。

## 5. 依赖闭包

用户列出的以下文件在实际仓库中不存在，不能创建空实现：

- `apps/api/mcp_installer.py`
- `apps/api/mcp_session_manager.py`
- `apps/api/mcp_runtime.py`

真实实现位于 `src/ai_factory_os/infrastructure/plugins/`。

### 5.1 运行时代码闭包（31 个文件）

API：

```text
apps/api/chat.html
apps/api/main.py
apps/api/mcp_install.py
apps/api/mcp_read.py
apps/api/mcp_write.py
apps/api/plugin_manifests.py
apps/api/plugins.py
apps/api/security.py
```

CLI：

```text
apps/cli/__init__.py
apps/cli/commands.py
apps/cli/context.py
apps/cli/main.py
```

共享兼容与 Plugin/MCP Runtime：

```text
src/ai_factory_os/compat_aliases.py
src/ai_factory_os/infrastructure/plugins/__init__.py
src/ai_factory_os/infrastructure/plugins/kernel.py
src/ai_factory_os/infrastructure/plugins/mcp_installer.py
src/ai_factory_os/infrastructure/plugins/mcp_runtime.py
src/ai_factory_os/infrastructure/plugins/mcp_session_manager.py
src/ai_factory_os/plugins/mcp/client.py
```

Foundation：

```text
src/ai_factory_os/services/foundation/lifecycle.py
```

Audit（API 安全入口真实使用）：

```text
src/ai_factory_os/services/governance/audit/__init__.py
src/ai_factory_os/services/governance/audit/audit_chain.py
src/ai_factory_os/services/governance/audit/audit_context.py
src/ai_factory_os/services/governance/audit/audit_event.py
src/ai_factory_os/services/governance/audit/audit_explain.py
src/ai_factory_os/services/governance/audit/audit_integrity.py
src/ai_factory_os/services/governance/audit/audit_query.py
src/ai_factory_os/services/governance/audit/audit_store.py
src/ai_factory_os/services/governance/audit/trace_context.py
```

API 直接使用的 Validation 模块：

```text
src/ai_factory_os/services/validation/check_policy.py
src/ai_factory_os/services/validation/verification_service.py
```

`audit_emitter.py` 未进入 API import graph，未列入最小闭包；其他无关工作区修改也未纳入。

## 6. 推荐提交分组

### Group 1 — Runtime closure

上述 31 个文件，作为一个提交。该组可独立检出、导入、启动 API，并运行 Foundation CLI。

依赖：

- HEAD `47ab4ad9` 已有的 Foundation F-1～F-4 Service；
- Python 依赖 `fastapi`、`uvicorn`、`pydantic`；
- 不依赖任何未列出的 API/MCP/Plugin Python 文件。

建议 commit message：

```text
feat(api): integrate gateway security with plugin, mcp and foundation
```

### Group 2 — Acceptance tests and reports

```text
scripts/test_api_integration_acceptance.py
scripts/test_api_security.py
scripts/test_foundation_api_cli_integration.py
scripts/test_mcp_installation.py
scripts/test_mcp_installer_verification.py
scripts/test_mcp_plugin_integration.py
scripts/test_mcp_read_api.py
scripts/test_mcp_response_limit.py
scripts/test_mcp_session_manager.py
scripts/test_mcp_write_api.py
scripts/test_plugin_api.py
scripts/test_plugin_kernel.py
scripts/test_plugin_write_api.py
docs/audit/AI_FACTORY_OS_FOUNDATION_API_CLI_INTEGRATION.md
docs/audit/AI_FACTORY_OS_API_GATEWAY_MCP_PLUGIN_INTEGRATION.md
```

依赖 Group 1；不建议单独检出。建议 commit message：

```text
test(api): add gateway, plugin, mcp and foundation acceptance coverage
```

## 7. 未解决问题

1. API 内 `stop` / `restart` 按设计固定拒绝；真实生命周期操作必须通过 CLI 或外部 supervisor。这是明确安全契约，不是伪装成功。
2. `apps/cli/main.py`、`commands.py`、`apps/api/main.py` 等工作区文件仍混合其他功能的未提交修改；按整文件提交会包含这些已核实但本任务未重写的 API/CLI 基线内容。
3. `ruff check` 仍在三个本轮相关文件报告 7 项既有问题；`ruff format --check` 也会要求重排这些大型混合文件。本轮未做无关批量格式化。
4. 唯一跳过测试依赖临时 HOME 下的固定 `npx` 路径；普通用户环境可用时仍可单独运行。

## 8. Git 与生产保护

- 未执行 `git add`、commit、push、reset、clean、stash、checkout、restore。
- HEAD：`47ab4ad9c9396cf73e8c8a97ac19f81fdb3490fc`。
- 分支：`main`。
- stash：0；暂存区：空。
- 未修改版本号。
- 未访问或修改生产 `~/.factory`。
- 所有测试使用 `/tmp` Root、临时 HOME/XDG 和临时 pytest basetemp。
- 验证后未发现 Factory API、MCP Server 或 fake MCP 残留进程。

最终结论：**ACCEPTED**。
