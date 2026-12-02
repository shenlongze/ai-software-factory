# AI Factory OS — T2-C-03 Plugin / MCP 统一 API 专项调查

> 日期：2026-11-22 · 版本 v1.4.0
> 性质：**只读调查 + 接口设计**。未修改 API 路由、Service、Kernel、MCP Client/Adapter、CLI。
> 与 T2-C-01（Codex 全局 API 盘点）**不重叠**：本文只覆盖 Plugin / MCP，全局规范以 T2-C-01 为准。

---

## 0. 结论先行

### **AI Factory OS 当前无法通过 HTTP API 管理 Plugin 和 MCP。**

实测：`apps/api/main.py` 共注册 **38 条 `/api/` 路由**，
其中含 `plugin` / `mcp` 的 **0 条**。

```
GET /api/health        → 200  {'ok': True, 'root': '/home/shenl/.factory'}
GET /api/plugins       → 404  (未实现)
GET /api/mcp/servers   → 404  (未实现)
```

**但底层能力几乎都在**：Plugin Kernel（14 个 public 函数）和 MCP Adapter（8 个方法）
都经过 T2-A / T2-B-03 实测验证，**只差 HTTP 适配层**。

差距可精确概括为：**IC 齐全，插座没装。**

---

## 1. 保护状态

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | main |
| modified / untracked | 267 / 55（与调查前一致，未产生新代码修改） |
| stash | 0 |
| `models.json` SHA | `bb99897d…`（未变） |
| 生产 `ops/` | 不存在 |

**未执行**：commit/push/reset/clean/stash/checkout/restore。
所有实测在 `/tmp/t2c03-*` 隔离 root，已清理。

---

## 2. Plugin/MCP 当前真实能力清单

### 2.1 Plugin Kernel（`infrastructure/plugins/kernel.py`，14 个 public 函数）

| 函数 | 行 | 能力 |
|---|---|---|
| `list_plugins` | 353 | 列插件（只读） |
| `get_plugin` | 345 | 取单个（只读） |
| `scan_manifests` | 241 | 扫描投放目录 → 自动注册 |
| `register_plugin` | 295 | 注册 |
| `unregister_plugin` | 331 | 注销 |
| `plugin_status` | 361 | 生命周期迁移（enable/disable/retire） |
| `plugin_health` | 380 | 健康查询 |
| `plugin_lineage` | 446 | 血缘（history） |
| `execute_plugin` | 399 | 执行（需 executor） |
| `resolve_plugin` | 423 | 按能力解析 |
| `register_executor` | 394 | 挂载执行器 |
| `bootstrap` | 151 | 内置插件落盘（**写**） |
| `manifest_dir` | 224 | 纯路径（不建目录） |
| `ensure_manifest_dir` | 234 | 建目录（**写**） |

### 2.2 MCP Adapter（`infrastructure/plugins/mcp_runtime.py`）

| 方法 | 行 | 能力 |
|---|---|---|
| `start` | 158 | 启动 server（幂等） |
| `stop` | 196 | 停止（幂等） |
| `stop_all` | 211 | 全停 |
| `session` | 219 | 取存活会话 |
| `health` | 227 | 真实健康（进程+list_tools） |
| `call_tool` | 250 | 调工具（含权限门禁） |
| `__call__` | — | Kernel 执行器协议（start/stop/health/list_tools/call_tool） |
| `probe_server` | — | CLI `mcp test` 诊断 |

### 2.3 CLI（实测确认）

```
factory plugin  {list, inspect, enable, disable, status, health, resolve}
factory mcp     {scan, list, test}
```

---

## 3. CLI / HTTP API / Internal Python API 对照矩阵

图例：✅ 已实现且实测可用 · ⚠ 部分 · ❌ 不存在 · 📐 仅设计建议

### 3.1 Plugin 管理

| # | 能力 | CLI | HTTP API | Internal Python | Kernel | Permission | Audit | Persist | Tests | Evidence |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 列表查询 | ✅ `plugin list` | ❌ | ✅ `list_plugins` | ✅ | — | — | ✅ | ✅ | 实测 4 条 |
| 2 | 详情查询 | ✅ `plugin inspect` | ❌ | ✅ `get_plugin` | ✅ | — | — | ✅ | ✅ | 实测 |
| 3 | Manifest 查询 | ⚠ 仅 scan 时 | ❌ | ✅ `manifest_dir` | ✅ | — | — | ✅ | ✅ | 路径函数 |
| 4 | 发现与扫描 | ⚠ list 时隐式 | ❌ | ✅ `scan_manifests` | ✅ | — | — | ✅ 写 registry | ✅ | T2-A |
| 5 | **注册** | ❌ **无命令** | ❌ | ✅ `register_plugin` | ✅ | — | ✅ `PLUGIN_REGISTERED` | ✅ | ✅ | T2-B-03 |
| 6 | 启用 | ✅ `plugin enable` | ❌ | ✅ `plugin_status` | ✅ | ✅ self_elevate 拦截 | ✅ `PLUGIN_STATUS_CHANGED` | ✅ | ✅ | 实测 ENABLED |
| 7 | 禁用 | ✅ `plugin disable` | ❌ | ✅ `plugin_status` | ✅ | ✅ | ✅ | ✅ | ✅ | 实测 DISABLED |
| 8 | **移除/注销** | ❌ **无命令** | ❌ | ✅ `unregister_plugin` | ✅ | ✅ 启用中拒注销 | ✅ `PLUGIN_UNREGISTERED` | ✅ | ✅ | T2-A |
| 9 | 配置读取/更新 | ❌ | ❌ | ⚠ 仅 `register_plugin(configuration=)` 时写入 | ✅ | — | — | ✅ | ⚠ | 无独立 update 函数 |
| 10 | 权限查询/授权 | ⚠ inspect 显示 perms | ❌ | ⚠ 只读字段 | ✅ | ✅ 执行时校验 | ✅ `MCP_TOOL_DENIED` | ✅ | ✅ | T2-B-03 |
| 11 | 健康状态 | ✅ `plugin health` | ❌ | ✅ `plugin_health` | ✅ | — | — | — | ✅ | 实测 `NO_EXECUTOR` |
| 12 | 执行 | ❌ | ❌ | ✅ `execute_plugin` | ✅ | ✅ | ✅ `PLUGIN_EXECUTED` | — | ✅ | T2-B-03 |
| 13 | 审计查询 | ❌ **无命令** | ❌ | ⚠ `plugin_lineage`（仅 history，非审计流） | ✅ | — | ✅ 写 | ✅ | ✅ | audit_events.json |

### 3.2 MCP Server 管理

| # | 能力 | CLI | HTTP API | Internal Python | Kernel | Permission | Audit | Persist | Tests | Evidence |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Server 列表 | ✅ `mcp list`（实为全部插件） | ❌ | ✅ `list_plugins(type="mcp")` | ✅ | — | — | ✅ | ✅ | 实测 4 个 |
| 2 | Server 详情 | ⚠ `plugin inspect` | ❌ | ✅ `get_plugin` | ✅ | — | — | ✅ | ✅ | 间接 |
| 3 | Server 状态 | ❌ | ❌ | ✅ `MCPAdapter.health` | ✅ | — | — | 进程内 | ✅ | `OK`/`PROCESS_EXITED` |
| 4 | 启动 | ❌ **无命令** | ❌ | ✅ `MCPAdapter.start` | ✅ | — | ✅ `MCP_SERVER_STARTED` | 进程内 | ✅ | T2-B-03 pid |
| 5 | 停止 | ❌ **无命令** | ❌ | ✅ `MCPAdapter.stop` | ✅ | — | ✅ `MCP_SERVER_STOPPED` | 进程内 | ✅ | 幂等 |
| 6 | 重启 | ❌ | ❌ | ⚠ stop+start 组合 | ✅ | — | ✅ | — | ⚠ | 无独立方法 |
| 7 | 连接测试 | ✅ `mcp test` | ❌ | ✅ `probe_server` | ❌ 绕过 Kernel（诊断） | — | ❌ 不写审计 | — | ✅ | T2-B-03 实测 10 工具 |
| 8 | Tools 动态发现 | ❌ | ❌ | ✅ `list_tools`（内部） | ✅ | — | ✅ `MCP_TOOL_DISCOVERED` | 缓存 | ✅ | 实测 10 个 |
| 9 | Tool 列表 | ❌ | ❌ | ⚠ `session.tool_names()` | ✅ | — | ✅ | 进程内 | ✅ | 间接 |
| 10 | Tool 详情 | ❌ | ❌ | ⚠ `MCPToolSchema` 有 name/description/input_schema | ✅ | — | — | 进程内 | ⚠ | 结构存在 |
| 11 | Tool 调用 | ❌ | ❌ | ✅ `MCPAdapter.call_tool` | ✅ | ✅ read_files/write_files | ✅ `MCP_TOOL_CALLED`/`DENIED` | — | ✅ | T2-B-03 |
| 12 | 调用结果/错误查询 | ❌ | ❌ | ❌ **无历史查询** | — | — | ✅ 写 | ❌ | ❌ | 只能从 audit 反查 |

### 3.3 外部市场（仅现状，不实现）

| 能力 | 现状 | 说明 |
|---|---|---|
| 搜索 / 详情 / 版本 / 下载 | ❌ 全部不存在 | T2-B-02 只做了**设计**，零代码 |
| 安装 / 验证 / 更新 / 卸载 | ❌ 全部不存在 | 同上 |

> SkillHub、ClawHub 的 Open API 已在 T2-B-02 实测可用，但 Factory 侧**没有任何客户端代码**。

---

## 4. 权限与审计覆盖

### 4.1 ⚠ HTTP API 层**零鉴权**

```python
# apps/api/main.py
from fastapi import FastAPI, HTTPException, Request
app = FastAPI(title="Factory API", version="0.1.0")
```

- **无** `Depends` / `Header` / `Authorization` / `middleware` 鉴权
- 所有路由对任何能访问端口的人开放

⇒ 这决定了新 API 的**治理设计必须谨慎**：在无鉴权前提下暴露 `start`/`call_tool` 等能力 = 暴露任意文件读取。

### 4.2 审计覆盖（真实落盘，已实测）

| 事件 | 触发 | 状态 |
|---|---|---|
| `PLUGIN_REGISTERED` | register | ✅ |
| `PLUGIN_UNREGISTERED` | unregister | ✅ |
| `PLUGIN_STATUS_CHANGED` | enable/disable/retire | ✅ |
| `PLUGIN_EXECUTED` | execute_plugin | ✅ |
| `MCP_SERVER_STARTED` / `STOPPED` / `START_FAILED` | start/stop | ✅ |
| `MCP_TOOL_DISCOVERED` / `CALLED` / `DENIED` | 发现/调用/拒绝 | ✅ |

落盘位置：`<root>/audit/audit_events.json`（实测生成 2607 字节）。
字段：`event_type / trace_id / actor_id / action / timestamp / metadata`。

### 4.3 权限检查（真实生效）

| 检查点 | 位置 | 实测 |
|---|---|---|
| `self_elevate` 禁止 | `kernel.execute_plugin` | ✅ |
| 启用中拒注销 | `unregister_plugin` | ✅ |
| 写工具需 `write_files` | `MCPAdapter.call_tool` | ✅ 实测被拒 |
| 读工具需 `read_files` | 同上 | ✅ |
| 状态机合法迁移 | `_next_state` | ✅ 实测非法迁移抛错 |

---

## 5. 当前 API 设计存在的问题

| # | 问题 | 严重度 | 证据 |
|---|---|---|---|
| **A1** | **Plugin/MCP 完全无 HTTP API** | **高** | 38 条路由中 0 条 |
| **A2** | **API 层零鉴权** | **高** | 无任何 Depends/middleware |
| **A3** | CLI 无 `plugin register` / `unregister` | 中 | argparse choices 实测 |
| **A4** | 无 `plugin audit` / 执行记录查询 | 中 | CLI choices 实测 |
| **A5** | 无配置更新接口（只能注册时写） | 中 | `register_plugin(configuration=)` 后无 update |
| **A6** | 无 MCP `start`/`stop`/`tools`/`call` CLI | 中 | `mcp {scan,list,test}` |
| **A7** | **MCPAdapter 无全局单例** | **高（API 化阻塞项）** | 会话是进程内状态；每次 `MCPAdapter(root)` 新建 ⇒ HTTP 请求间不共享会话 |
| **A8** | Tool 调用无历史查询 | 低 | 只能从 audit 反查 |
| **A9** | `mcp test` 绕过 Kernel（诊断路径） | 低 | 设计如此，但需在 API 中明确不暴露为写操作 |

> **A7 是本轮最需要决策的技术阻塞项**：HTTP 是无状态的，而 MCP Server 是
> 有子进程的有状态资源。直接每次请求 `MCPAdapter(root)` 会导致
> "start → 新进程；下一次调用 → 会话丢失 → 再起一个进程"。
> 这已在 T2-B-03 报告 §20 登记为遗留问题。

---

## 6. 推荐的统一 API 契约（最小可实施）

### 6.1 设计原则（对齐现有规范）

复用 `apps/api/main.py` 已有的 **薄代理** 范式（LLM 管理 v1 已确立）：

```python
@app.get("/api/llm/providers")
def llm_provider_list() -> JSONResponse:
    from ... import management as M
    return JSONResponse(M.provider_list(_ROOT))    # 与 CLI 调同一个服务
```

新 API 必须满足：
1. **薄代理**：路由只做参数解析 + 错误映射，业务全在 Kernel/Adapter
2. **不新建 Registry**（T2-B-02 §4.5 原则）
3. **不复刻状态机**（直接调 `kernel.plugin_status`）
4. **查询只读**（T2-A 已保证 `list/get/resolve/health` 不写盘）
5. **错误映射**：`ValueError/PermissionError` → 4xx，`MCPAdapterError` → 5xx/409

### 6.2 Plugin 接口（建议）

| 方法 | 路径 | 语义 | 准入 | 依赖 |
|---|---|---|---|---|
| `GET` | `/api/plugins` | 列表（可 `?type=`） | 只读 | `list_plugins` |
| `GET` | `/api/plugins/{id}` | 详情 + lineage | 只读 | `get_plugin` + `plugin_lineage` |
| `GET` | `/api/plugins/{id}/health` | 健康 | 只读 | `plugin_health` |
| `GET` | `/api/plugins/manifests` | 投放目录列表 | 只读 | `manifest_dir`（**不建目录**） |
| `POST` | `/api/plugins/scan` | 扫描并注册 | **管理员** | `scan_manifests`（**写**） |
| `POST` | `/api/plugins/{id}/register` | 注册 | **管理员** | `register_plugin`（写） |
| `POST` | `/api/plugins/{id}/enable` | 启用 | **管理员** | `plugin_status`（写） |
| `POST` | `/api/plugins/{id}/disable` | 禁用 | **管理员** | `plugin_status`（写） |
| `DELETE` | `/api/plugins/{id}` | 注销（需 `?force=`） | **管理员** | `unregister_plugin`（写） |
| `PATCH` | `/api/plugins/{id}/configuration` | 更新配置 | **管理员** | ⚠ **需新增** `update_plugin_configuration()` |
| `POST` | `/api/plugins/{id}/execute` | 执行（`action` 在 body） | **管理员** | `execute_plugin` |
| `GET` | `/api/plugins/{id}/audit` | 审计流（过滤 `plugin_id`） | 只读 | ⚠ **需新增** audit 查询函数 |

### 6.3 MCP 接口（建议）

| 方法 | 路径 | 语义 | 准入 | 依赖 |
|---|---|---|---|---|
| `GET` | `/api/mcp/servers` | MCP 类插件列表 | 只读 | `list_plugins(type="mcp")` |
| `GET` | `/api/mcp/servers/{id}` | Server 详情 + 配置 | 只读 | `get_plugin` |
| `GET` | `/api/mcp/servers/{id}/status` | 真实状态 | 只读 | `MCPAdapter.health` |
| `POST` | `/api/mcp/servers/{id}/start` | 启动 | **管理员** | `MCPAdapter.start` |
| `POST` | `/api/mcp/servers/{id}/stop` | 停止 | **管理员** | `MCPAdapter.stop` |
| `GET` | `/api/mcp/servers/{id}/tools` | 工具列表（含 schema） | 只读 | `session.tools` |
| `POST` | `/api/mcp/servers/{id}/tools/{tool}/call` | 调用 | **管理员 + 继承 Plugin 权限** | `call_tool` |
| `POST` | `/api/mcp/servers/{id}/probe` | 连接测试（不注册不审计） | 只读 | `probe_server` |

### 6.4 关键设计裁决

| 议题 | 裁决 | 理由 |
|---|---|---|
| **是否异步任务** | **start/stop 用同步 + 短超时**（不引入任务队列） | MCP 启停实测 < 5s；引入异步会增加状态机复杂度 |
| **是否需要审批** | **本轮不引入**；靠"管理员 + 审计" | 现有系统无审批框架，新建=第二套治理 |
| **管理员如何判定** | ⚠ **A2 阻塞**：当前 API 零鉴权，无法判定 | **必须先解决鉴权，或先只暴露只读接口** |
| **查询是否只读** | **强制只读**，`manifest_dir` 而非 `ensure_manifest_dir` | T2-A 教训 |
| **Tool 调用权限** | **继承 Plugin 的 `permissions`**（read_files/write_files） | T2-B-03 已验证 |
| **统一错误格式** | 复用 `HTTPException(detail=...)` + 上表状态码映射 | 与 LLM 管理 v1 一致 |

### 6.5 状态码映射（建议）

| 异常 | HTTP | 场景 |
|---|---|---|
| `ValueError`（不存在） | 404 | plugin 未注册 |
| `ValueError`（非法迁移） | 409 | ENABLED→REGISTERED |
| `PermissionError` | 403 | 缺 `write_files` / 启用中注销 |
| `ValueError`（参数非法） | 422 | 不支持的字段 |
| `MCPAdapterError` | 503 | server 启动失败 |
| 权限门禁 | 403 | manifest permissions 不足 |

---

## 7. 最小实施任务拆分与依赖

### 阶段 1：只读 API（低风险，可立即做）

| 任务 | 依赖 | 工作量 |
|---|---|---|
| `GET /api/plugins`、`/{id}`、`/{id}/health` | `list_plugins`/`get_plugin`/`plugin_health`（全有） | 小 |
| `GET /api/plugins/manifests` | `manifest_dir`（只读版，已存在） | 小 |
| `GET /api/mcp/servers`、`/{id}` | `list_plugins(type="mcp")` | 小 |

**风险**：低。全部只读，T2-A 已保证不写盘。

### 阶段 2：**MCP 会话单例**（A7，HTTP 化的前置条件）

| 任务 | 依赖 | 说明 |
|---|---|---|
| `MCPAdapter` 全局单例（按 `root` 缓存） | 现有 `MCPAdapter` | **不做这个，MCP 的 start/call 在 HTTP 下无意义** |
| 可选：跨进程单例（socket/pidfile） | 无 | 多进程部署才需要 |

**风险**：中。需谨慎处理线程安全与生命周期。

### 阶段 3：写操作 API（依赖鉴权决策）

| 任务 | 依赖 |
|---|---|
| `POST /api/plugins/{id}/{enable,disable}` | 阶段 1 + **A2 鉴权决策** |
| `DELETE /api/plugins/{id}` | 同上 |
| `POST /api/plugins/scan` | 同上 |
| `POST /api/mcp/servers/{id}/{start,stop}` | 阶段 2 + A2 |
| `POST /api/mcp/servers/{id}/tools/{tool}/call` | 阶段 2 + A2 |

**风险**：**高**（A2 未解决 = 任意人可启停、可读任意白名单外文件）。

### 阶段 4：补齐 Kernel 缺失函数

| 任务 | 说明 |
|---|---|
| `update_plugin_configuration()` | 现无此函数；`register_plugin` 只在注册时写 |
| `query_audit_events(plugin_id=...)` | 现只能从 `audit_events.json` 直读 |

**依赖关系**：
```
阶段1 ──┐
        ├──> 阶段3（需 A2 鉴权决策）
阶段2 ──┘
阶段4 ──> 阶段3 的 configuration/audit 接口
```

---

## 8. 与 T2-C-01 的交叉项

| 交叉点 | 本文立场 |
|---|---|
| 全局错误格式规范 | **不定义**，引用 T2-C-01 |
| 全局鉴权方案（A2） | **不设计**，只标记为 Plugin/MCP 写操作 API 的**硬前置** |
| API 版本策略 | 引用 T2-C-01 |
| 路由命名约定 | 本文沿用 `/api/<域>/<资源>` 现有风格 |

**本文只产出 Plugin/MCP 域的接口清单与依赖图，不产出全局 API 规范。**

---

## 9. 未验证事项与阻断项

### 未验证

| 项 | 原因 |
|---|---|
| `PATCH /api/plugins/{id}/configuration` | 函数不存在，无法验证 |
| `GET /api/plugins/{id}/audit` | 无查询函数，只能直读文件验证结构 |
| Tool 详情 schema 完整性 | `MCPToolSchema` 结构存在，但未测 API 序列化 |
| API 并发下的 MCP 会话行为 | 无单例，无法测 |

### 阻断项

| # | 阻断 | 影响 |
|---|---|---|
| **B1** | **A2 API 零鉴权** | 阶段 3（所有写操作）无法安全实施 |
| **B2** | **A7 MCPAdapter 无单例** | MCP 的 start/call 在 HTTP 下语义失效 |

**B1、B2 必须先解决，否则阶段 3 不能开工。**

---

## 10. 已实现 vs 仅建议设计

### 已实现（有代码 + 实测证据）

| 项 | 证据 |
|---|---|
| Plugin 列表/详情/健康 | CLI 实测 + `list_plugins`/`get_plugin`/`plugin_health` |
| Plugin 启停 | CLI 实测 `ENABLED`→`DISABLED` |
| Plugin 注册/注销 | Kernel 函数 + T2-B-03 实测 |
| Plugin 状态机 + 审计 | audit_events.json 实测生成 |
| Plugin lineage | `plugin_lineage` 返回 2 条 history |
| MCP 启动/停止/健康 | T2-B-03 实测 pid + `OK`/`PROCESS_EXITED` |
| MCP 工具发现（10 个） | T2-B-03 实测 |
| MCP 工具调用 + 权限门禁 | T2-B-03 实测 `PROBE-T2C03` 读取 + 写拒绝 |
| MCP 连接测试 | CLI `mcp test` 实测 |
| 审计 9 类事件 | 实测落盘 |

### 仅建议设计（代码中不存在）

| 项 |
|---|
| **全部 20 条 `/api/plugins/*` / `/api/mcp/*` HTTP 路由** |
| `update_plugin_configuration()` |
| `query_audit_events(plugin_id=)` |
| MCPAdapter 全局单例 |
| API 鉴权机制 |
| 外部市场客户端（搜索/下载/安装/更新/卸载） |
| MCP `start/stop/tools/call` CLI 命令 |

---

## 11. 下一步建议

**唯一推荐：T2-C-04 = 阶段 1（只读 API）+ 阶段 2（MCP 单例）**

理由：
1. **阶段 1 零风险**：全只读，且 `list/get/health` 已由 T2-A 保证不写盘
2. **阶段 2 是 MCP HTTP 化的硬前置**（B2），不做则 MCP 接口无意义
3. **绕开 B1**：阶段 1/2 不需要鉴权即可安全实施，不阻塞在 Codex 的全局鉴权决策上
4. **可验证**：`GET /api/plugins` 返回真实数据、`GET /api/mcp/servers/{id}/tools` 返回 10 个工具，都可断言

阶段 3（写操作）**必须等 B1（鉴权）明确后**再做。

---

## 附：调查方法

```bash
# 路由注册实测
python -c "import apps.api.main as M; \
  print([r.path for r in M.app.routes if 'plugin' in r.path])"
# → []

# HTTP 404 实测
TestClient(app).get('/api/plugins').status_code   # 404
TestClient(app).get('/api/mcp/servers').status_code  # 404

# CLI choices 实测
build_parser() → plugin: {list,inspect,enable,disable,status,health,resolve}
                → mcp: {scan,list,test}

# 隔离 root 能力实测（/tmp/t2c03-*）
plugin list → 4 条 / plugin enable → ENABLED / audit_events.json 2607 bytes
MCPAdapter.start → 10 tools / call_tool → ['PROBE-T2C03']
```
