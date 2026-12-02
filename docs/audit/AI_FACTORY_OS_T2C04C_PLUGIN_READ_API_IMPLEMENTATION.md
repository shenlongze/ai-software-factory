# AI Factory OS — T2-C-04C-P Plugin 只读 HTTP API 实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未修改版本号）
> 基线报告 HEAD：`1b436056e66709e79b815dfd77812e418f4674f8`
> 性质：**实际实施 + 真实 HTTP 测试**。未修改 Plugin Kernel、MCP Client/Adapter、
> MCP Session Manager、`plugins/mcp/` 或 MCP CLI。

## 结论：**ACCEPTED**

Plugin 只读 HTTP API 已通过统一认证、`plugin:read` 服务级授权和 AuditStore 请求审计交付。
5 条目标能力全部有真实 FastAPI TestClient 验证：

- Plugin 列表；
- Plugin inspect / 详情；
- Plugin status；
- Plugin health；
- Plugin resolve / explain（只解析，不执行）。

Hermes 在本轮最终阶段交付了明确的 `MCP_READ_ROUTER` 契约；主入口已完成装配，
未复制 MCP 业务逻辑，也未修改 Hermes 的 MCP Router/Session Manager/Adapter。

---

## 1. 实际 HTTP 路由

现有 API 业务路径没有版本前缀；本轮按任务指定的统一新 API 风格使用 `/api/v1/plugins`，
不改动已有未版本化路由。实际注册路由如下：

| 能力 | 方法 | 路径 | 认证 | 权限 | 只读 |
|---|---|---|---|---|---|
| 列表 | `GET` | `/api/v1/plugins` | Bearer | `plugin:read` | 是 |
| 详情 / inspect | `GET` | `/api/v1/plugins/{plugin_id}` | Bearer | `plugin:read` | 是 |
| 状态 | `GET` | `/api/v1/plugins/{plugin_id}/status` | Bearer | `plugin:read` | 是 |
| 健康 | `GET` | `/api/v1/plugins/{plugin_id}/health` | Bearer | `plugin:read` | 是 |
| 解析 / explain | `POST` | `/api/v1/plugins/resolve` | Bearer | `plugin:read` | 是 |

`resolve` 使用 POST 仅因为 capability/type 放在请求体；它不是写操作，也仍要求
`plugin:read`，不会落到通用的 `api:write` 规则。

列表支持 `?type=tool|mcp|provider|...` 过滤。

## 2. 完整真实调用链

```text
Client
  -> apps/api/security.py::security_middleware
       -> authenticate_header()                         # Bearer / SHA-256 / constant-time
       -> authorization_rule()                          # plugin:* -> plugin:read
       -> authorize(principal, method, path)
       -> trace_context(request_id)
  -> apps/api/plugins.py::plugin_router
       -> require_principal_for_route()                 # OpenAPI-visible defence in depth
       -> current_api_config().root                     # app-instance data root
       -> ai_factory_os.infrastructure.plugins.kernel
            -> list_plugins() / get_plugin()
            -> plugin_health()
            -> resolve_plugin()
  -> response projection / redaction
  -> HttpAuditor -> AuditStore(<root>/audit/audit_events.json)
```

Router 不复制 CLI 业务逻辑，不扫描 manifests，不调用生命周期迁移，不执行 Plugin。

主入口还按并行分工装配 Hermes 导出的 `MCP_READ_ROUTER`：

```text
apps/api/main.py::_build_app()
  -> public_router
  -> protected_router
  -> apps.api.plugins.plugin_router
  -> apps.api.mcp_read.MCP_READ_ROUTER        # Hermes-owned contract
```

主入口只负责 Router 装配，不实现 MCP 逻辑、不假设 MCP 内部路径。

## 3. Kernel 数据来源与字段语义

API 直接读取 Plugin Kernel 的权威函数：

| API 能力 | Kernel 函数 | 说明 |
|---|---|---|
| 列表 | `K.list_plugins(root, type=...)` | Kernel 合并视图；只读，不落盘 |
| 详情 | `K.get_plugin(root, plugin_id)` | 真实 Registry/内置视图记录 |
| 状态 | `K.get_plugin(...)` | 只读生命周期字段，不调用 `plugin_status()` |
| 健康 | `K.plugin_health(...)` | Kernel 执行器存在性/依赖检查，不启动 Plugin |
| 解析 | `K.resolve_plugin(...)` | 确定性 capability + ENABLED + permission 解析 |

重要边界：

1. HTTP 列表**不调用** CLI `plugin list` 使用的 `scan_manifests()`。扫描会自动注册
   manifests，是有副作用的写操作，不符合只读 API 契约。
2. Kernel 的只读视图会合并内置 Plugin 定义和磁盘记录；API 展示的是 Kernel 的权威合并视图，
   不是 API 自己的第二套 Registry。
3. `registered` 从 Kernel 生命周期状态派生（`REGISTERED/ENABLED/DISABLED/RETIRED`），
   不代表 HTTP 执行了安装或扫描。`DISCOVERED` 不标为已注册。
4. `ENABLED` 只表示生命周期启用；status 明确返回 `runtime.state = UNKNOWN`、
   `probed = false`，不把 enabled 猜成 running。

## 4. Principal 与权限

复用 T2-C-04A 的现有安全基础，没有新增第二套 Token 校验：

- Principal 类型：`apps.api.security.Principal`；
- Bearer 认证：现有 `security_middleware` + `authenticate_header()`；
- 常量时间比较：`hmac.compare_digest`；
- Token 支持环境配置、0600 hash 凭证文件；Token 不以明文进入审计；
- 无配置时 fail-closed；
- 健康检查 `/api/health` 仍是唯一匿名最小探活口；
- 文档路径保持公开。

新增权限边界：

```text
PLUGIN_READ_PERMISSION = "plugin:read"
```

有 `api:read` 但没有 `plugin:read` 的 Principal 访问插件 API 返回 **403**。
这是刻意的服务级隔离：插件清单可能暴露供应商、能力、安装和配置元数据，不应由通用
API 读权限自动获得。

OpenAPI：

- `FactoryBearer` security scheme 对 5 条插件路由生效；
- `/api/health` 不带 security；
- 路由级 `require_principal_for_route` 使认证要求在 schema 中可见。

## 5. 响应安全与脱敏

详情返回真实 Kernel manifest 的非敏感字段：

`plugin_id / name / version / type / vendor / description / capabilities / dependencies /
permissions / status / health / created_at / updated_at / history / configuration_schema`。

明确不返回：

- 原始 `configuration` 值；
- Token、Secret、API Key、密码、凭据；
- 环境变量值；
- 私有绝对路径。

`configuration` 仅投影为：

```json
{"configured": true, "key_count": 2}
```

`configuration_schema` 只保留已知类型描述；敏感键被移除，路径被替换为
`[path omitted]`，任意非类型字符串替换为 `[schema value omitted]`，结构化值替换为
`[structured]`。history 的 `note` 也经过路径/敏感赋值脱敏。

真实测试把 Token、API Key、环境密码和 `/home/alice/...` 路径写入隔离 Registry，
断言这些值不出现在 HTTP 响应或 `audit_events.json` 中。

## 6. 请求审计

所有受保护请求复用现有 HTTP 审计中间件和 `AuditStore`，没有另建 EventStore。

成功插件请求的实际 action：

| 请求 | action |
|---|---|
| `GET /api/v1/plugins` | `plugin.list` |
| `GET /api/v1/plugins/{id}` | `plugin.inspect` |
| `GET /api/v1/plugins/{id}/status` | `plugin.status.read` |
| `GET /api/v1/plugins/{id}/health` | `plugin.health` |
| `POST /api/v1/plugins/resolve` | `plugin.resolve` |

每条审计包含：

`trace_id / request_id / principal_id (actor_id) / http_method / resource /
action / decision / http_status / result / timestamp / permission / high_risk`。

安全失败语义：

- 认证失败：`401`，审计 action `http.authenticate`，`decision=deny`；
- 权限拒绝：`403`，审计 action `http.authorize`，metadata 包含 `permission=plugin:read`；
- 业务 404/422/500：授权通过，审计 `decision=allow`、`result/status=failed`；
- 审计写入无法确认：成功业务响应被替换为 `500 request audit unavailable`，
  不伪装成功，并记录异常日志。

实测一次 5 请求证据：

```text
audit_count=5
actions=['plugin.list', 'plugin.inspect', 'plugin.status.read', 'plugin.health', 'plugin.resolve']
actor=evidence-reader
permission=plugin:read (all)
```

## 7. 只读性与无副作用证据

测试在隔离 root 上记录 Registry SHA-256，并 monkeypatch 以下 Kernel 变更入口为立即抛错：

`bootstrap / scan_manifests / register_plugin / unregister_plugin / plugin_status /
execute_plugin / register_executor / _save`。

在该条件下，health 和 resolve 仍正常返回，Registry digest 前后完全一致，且没有生成任何
`PLUGIN_*` 审计事件。空 root 的 list/health/resolve 也没有创建 `ops/` 目录。

额外保证：

- `resolve` 返回 `executed: false`；
- health 返回 `process_started: false`；
- resolve 不使用 LLM、不启动 MCP、不写配置、不注册/启停 Plugin；
- health 不启动 MCP Server 或任何外部进程。

## 8. 真实 HTTP 测试结果

测试文件：`scripts/test_plugin_api.py`，使用真实 FastAPI `TestClient`，全部使用
`pytest tmp_path` 隔离 root 和显式测试 Token。

```text
17 passed, 1 warning
```

覆盖项：

| # | 验收项 | 结果 |
|---|---|---|
| 1 | 无 Token -> 401 | PASS |
| 2 | 错误 Token -> 401 | PASS |
| 3 | 有身份但无 `plugin:read` -> 403 | PASS |
| 4 | 有权限 -> 正常读取 | PASS |
| 5 | 列表与 Kernel 真实视图一致 | PASS |
| 6 | 详情与真实 manifest 一致 | PASS |
| 7 | 不存在 Plugin -> 404 | PASS |
| 8 | 禁用 Plugin 不显示为运行中 | PASS |
| 9 | Health 不启动 Plugin | PASS |
| 10 | Resolve 不执行 Plugin | PASS |
| 11 | Resolve 不修改持久化数据 | PASS |
| 12 | Secret/Token/路径不出现在响应和审计 | PASS |
| 13 | 每个请求产生正确 action 的审计 | PASS |
| 14 | 审计失败 -> 500，不假装成功 | PASS |
| 15 | 不同 root 数据隔离 | PASS |
| 16 | 原 CLI `plugin list` 仍可用 | PASS |
| 17 | 原 Plugin Kernel 测试继续通过 | PASS（52 passed） |

额外覆盖：OpenAPI Bearer、空 capability 422、损坏 Registry 500 且不泄露路径、类型过滤、
禁用 Plugin resolve 跳过，以及主入口成功装配 Hermes `MCP_READ_ROUTER` 契约。

## 9. 回归结果

组合回归（真实执行）：

```text
scripts/test_plugin_api.py                17 passed
scripts/test_api_security.py              20 passed
scripts/test_plugin_kernel.py             52 passed
scripts/test_mcp_plugin_integration.py    32 passed
scripts/test_mcp_session_manager.py       29 passed
scripts/test_mcp_read_api.py              24 passed
----------------------------------------------------
合计                                     174 passed, 0 failed
```

发布守卫：

```text
scripts/smoke_chain_links.py::test_release_chain      PASS
scripts/smoke_chain_links.py::test_traceability       PASS
scripts/smoke_chain_links.py::test_packaging_data     PASS
```

唯一提示为既有 Starlette `TestClient` 弃用 warning，无测试失败、无跳过。

## 10. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `apps/api/plugins.py` | 新增 | Plugin 只读 Router、薄 Kernel 适配、脱敏投影 |
| `apps/api/security.py` | 修改 | 增加 `plugin:read` 授权规则（该文件本身是 T2-C-04A 未提交新文件） |
| `apps/api/main.py` | 修改 | 导入并装配 `plugin_router` 与 Hermes `MCP_READ_ROUTER` |
| `scripts/test_plugin_api.py` | 新增 | 16 项真实 HTTP 安全/行为测试 |
| `docs/audit/AI_FACTORY_OS_T2C04C_PLUGIN_READ_API_IMPLEMENTATION.md` | 新增 | 本报告 |

未修改：

- `src/ai_factory_os/infrastructure/plugins/kernel.py`；
- `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py`；
- `mcp_session_manager.py`；
- `plugins/mcp/`；
- MCP CLI / MCP API Router。

## 11. 未完成问题与下一步依赖

1. **MCP Router 已按契约装配**：Hermes 最终交付 `apps/api/mcp_read.py::MCP_READ_ROUTER`，
   主入口已接线；MCP 行为仍由 Hermes 的 24 项专项测试负责，本轮没有修改其实现文件。
2. **Plugin 写 API 未开放**：注册、注销、启停、配置更新、执行、MCP start/stop/call
   都属于后续任务；本轮明确没有通过 HTTP 暴露这些能力。
3. **运行态探测边界**：status 不宣称 running；health 只调用 Kernel 的确定性执行器存在性检查。
   MCP 实时进程状态应由后续 MCP Router/Session Manager 提供，不能与 Plugin health 混淆。
4. **内置 Plugin 的持久化来源**：Kernel 只读视图合并内置定义与磁盘记录。API 忠实展示该视图，
   但没有新增字段区分“内置”与“磁盘 manifest”；这需要 Kernel Contract 扩展，不属于本轮。

## 12. Git 与生产数据保护证据

开始与结束均检查：

```text
HEAD:  1b436056e66709e79b815dfd77812e418f4674f8
branch: main
stash:  0
```

未执行 commit / push / reset / clean / stash / checkout / restore。

所有本任务测试使用 `tmp_path` 或 `tempfile.TemporaryDirectory`，没有把生产 `~/.factory`
作为测试 root。

较早一次插件专项复跑前后：

```text
prod_before=1795338764 4096
prod_after =1795338764 4096
prod_audit=absent
```

随后在最终集成窗口内，生产 root 出现了一个**外部人类 CLI 活动**：

```text
2026-11-22 17:40:08  conversations/conv-d00a4b303dae.json
created_by: human
message: "nosuchcmd"
```

该活动同时更新了 `factory.db` / `providers/usage.json`，使目录 mtime 变为
`1795340409`。其来源是终端会话 CLI，不是本任务测试：Plugin/MCP HTTP 测试不会调用
conversation/chat，且所有 app root 都是临时目录。如实记录，不把它伪装成“生产 root
全程完全未变”。

为证明本任务测试不写生产 root，最终完整 174 项回归在同一命令内前后比较：

```text
pytest_rc=0
174 passed, 1 warning
prod_mtime_before=1795340409 after=1795340409
prod_size_before=4096 after=4096
prod_files_2level_before=153 after=153
prod_audit=absent
```

即完整测试套件前后生产 root 的 mtime/size/两层文件数均不变，且生产审计文件不存在。
测试结束后没有残留 `uvicorn` / `mcp-server-filesystem` / 测试进程或监听端口。

工作区初始有 330 项未提交变化；最终为 335 项。新增差异中：

- 本轮新增 3 个文件：`apps/api/plugins.py`、`scripts/test_plugin_api.py`、本报告；
- Hermes 并行新增 2 个文件：`apps/api/mcp_read.py`、`scripts/test_mcp_read_api.py`；
- 主入口/安全文件为增量修改，Plugin Kernel 与 MCP Runtime/Session/Adapter 未被本轮修改。

没有覆盖 Hermes 的 MCP 文件或 Plugin Kernel。

---

## 最终结论

**ACCEPTED**

Plugin 只读 HTTP API 的 5 项能力、认证、`plugin:read` 授权、请求审计、脱敏、root 隔离和
无副作用约束均已通过真实 HTTP 测试。Hermes 的 `MCP_READ_ROUTER` 也已由主入口完成装配，
并通过其 24 项专项测试。
