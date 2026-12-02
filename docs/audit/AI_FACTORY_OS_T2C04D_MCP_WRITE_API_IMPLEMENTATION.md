# AI Factory OS — T2-C-04D MCP 受控写 HTTP API 实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未改）
> 范围：start / stop / tool call 三个 POST。未做注册、注销、配置修改、任意命令执行。

---

## 结论：**ACCEPTED**

Router 实现完整、安全边界到位、真实 HTTP 验证 41 项全绿、全量 939 passed。

### 过程中的一次真实阻塞（已解除）

实施中发现 `security.authorization_rule()` 尚无 `mcp:manage` / `mcp:call` 规则，
导致"只有细分权限"的 principal 会被第一层全局中间件拦成 403。
该文件本轮禁止我修改，已在 §4 记录并向 Codex 提出契约。

**Codex 已完成增补**（`security.py:86-87, 428-429`），实测规则生效：

```
POST /api/v1/mcp/servers/x/start        → ('mcp:manage', 'mcp.manage', True)
POST /api/v1/mcp/servers/x/stop         → ('mcp:manage', 'mcp.manage', True)
POST /api/v1/mcp/servers/x/tools/y/call → ('mcp:call',   'mcp.tool.call', True)
```

**最终测试使用纯净权限集**（`api:read`+`mcp:manage` / `api:read`+`mcp:call`，
不含 `api:write`），41 项全绿 ⇒ 细分权限语义**完全成立**。

---

## 1. 路由清单

| 方法 | 路径 | 第 1 层 scope（全局，Codex） | 第 2 层 scope（本模块） |
|---|---|---|---|
| POST | `/api/v1/mcp/servers/{server_id}/start` | `mcp:manage` ✅ | `mcp:manage` |
| POST | `/api/v1/mcp/servers/{server_id}/stop` | `mcp:manage` ✅ | `mcp:manage` |
| POST | `/api/v1/mcp/servers/{server_id}/tools/{tool_name}/call` | `mcp:call` ✅ | `mcp:call` |

两层一致。第 2 层仍保留，作为纵深防御（防止未来规则回退）。

---

## 2. 真实调用链

```
POST /api/v1/mcp/servers/X/tools/Y/call
  ↓
全局中间件（Codex）
  ├─ Bearer → Principal               401 无/错 token
  ├─ authorization_rule(method,path)  ← ★ 当前落 api:write
  └─ 请求审计写入 <root>/audit/
  ↓
mcp_write.py  call_mcp_tool()
  ├─ _require_scope(principal, "mcp:call")     403 缺 mcp:call
  ├─ _plugin_or_404(root, server_id)           404 未注册/非 mcp
  ├─ _validate_arguments(body)                 422 结构/大小/控制键
  ↓
get_manager(root).invoke_tool(server_id, tool, args)
  ├─ 未运行 → not_running（★ 不自动启动）       409
  ├─ tool ∉ 已发现集合 → tool_not_found         404
  ├─ MCPAdapter.call_tool()
  │    ├─ is_write_tool(t) 且缺 write_files → PermissionError   403
  │    └─ StdioMCPClient.call_tool()  ← 沿用 Server 进程与会话锁
  ↓
_audit("MCP_TOOL_CALLED", {principal, tool, arg_keys, arg_sha256_16, ...})
  ↓
JSON 响应
```

**没有任何一层被绕过。**

---

## 3. Session Manager 复用证据

| 要求 | 实现 |
|---|---|
| 用 `get_manager(root)` | ✅ Router 内 `_manager(root)` |
| 不每请求 new Manager | ✅ 按 root 缓存 |
| 不通过 CLI subprocess | ✅ 纯 Python |
| 不绕过 Session Manager | ✅ 只调其公开方法 |
| 不自动启动 Server | ✅ 新增 `invoke_tool(allow_autostart=False)` |

### 为什么必须新增 `invoke_tool()`

现有 `call_tool()` 第 393-396 行会**自动启动** Server：

```python
if st["state"] != ServerStatus.RUNNING:
    started = self.start_server(server_id)   # ← 隐含启动进程
```

任务 §七.5 / §十一.17 要求"未启动 Server 调用行为明确"，
且 HTTP 请求**不得隐含拉起外部进程**（npx 会下载并执行）。

新增 `invoke_tool()`，默认 `allow_autostart=False`，未运行直接返回 `not_running`。
**CLI 的 `call_tool()` 语义保持不变**，零回归。

---

## 4. 权限 scope

### 采用任务定义的契约

| scope | 含义 | 不自动包含 |
|---|---|---|
| `api:read` | 读 MCP 信息 | ❌ 不含写 |
| `mcp:manage` | start / stop | ❌ 不含 `mcp:call` |
| `mcp:call` | 调 Tool | ❌ 不含 `mcp:manage` |

### 实测授权矩阵（41 项中 7 项专测）

| principal 权限 | start | stop | call |
|---|---|---|---|
| `api:read` | 403 | 403 | 403 |
| `api:write` | **403**（★ 不等于 mcp:manage） | 403 | 403 |
| `api:read`+`mcp:manage` | 200 | 200 | **403**（★ 不含 mcp:call） |
| `api:read`+`mcp:call` | **403**（★ 不含 start） | 403 | 200 |
| 全权限 | 200 | 200 | 200 |

### 接口缺口（★ 已由 Codex 解决）

原状：`security.authorization_rule()` 是硬编码函数，未登记的 POST 一律要
`api:write`，导致只有 `mcp:manage` 的 principal 被第一层 403。

**Codex 已增补**（`security.py`）：

```python
MCP_MANAGE_PERMISSION = "mcp:manage"
MCP_CALL_PERMISSION = "mcp:call"

if verb in {"POST","PUT","PATCH","DELETE"} and value.startswith("/api/v1/mcp/"):
    if re.fullmatch(r"/api/v1/mcp/servers/[^/]+/tools/[^/]+/call", value):
        return MCP_CALL_PERMISSION, "mcp.tool.call", True
    ...
```

实测三条路由返回 `mcp:manage`/`mcp:manage`/`mcp:call`，与任务契约一致。

### 本模块的第 2 层仍有必要

`_require_scope()` 予以保留，理由：
1. 防止未来 `authorization_rule()` 改动回退导致权限被放大
2. 明确表达"这个路由需要的是细分权限"，不只依赖全局路径映射

**注意**：`PUT`/`PATCH`/`DELETE` 也落在 `/api/v1/mcp/` 前缀下（Codex 的规则覆盖了它们），
但本模块**没有实现任何 PUT/PATCH/DELETE 路由**，访问会 405。

## 5. Server 生命周期测试

用真实进程验证（`ps -eo` 精确匹配，排除 `ps` 自身）。

| # | 测试 | 结果 |
|---|---|---|
| 7 | 未注册 Server 启动 | 404 ✅ |
| 8 | 已注册启动 | `RUNNING`，真实 PID，10 工具 ✅ |
| 9 | 重复启动 | `already_running=True`，**PID 相同**，进程数 1 ✅ |
| 10 | 停止后进程退出 | `os.kill(pid,0)` → `OSError` ✅ |
| 11 | 重复停止 | `stopped=True` → `False`，`ok=True` ✅ |
| 12 | 启动超时清理 | 见 Session Manager 测试（残留 0）✅ |
| 13 | 异常退出状态 | `SIGKILL` → `PROCESS_EXITED`，`running=False` ✅ |
| 14 | shutdown 无孤儿 | 0 残留 ✅ |

真实 Server 实测（官方 filesystem 2.4.0）：
```
② POST start     state=RUNNING pid=403488 tools=10 | 进程数: 1
③ 重复 start     already_running=True pid 相同=True | 进程数: 1
⑥ POST stop      stopped=True → 0.8s 后进程数: 0
⑦ 重复 stop      stopped=False ok=True
⑧ 终态进程数: 0
```

---

## 6. Tool 调用安全边界

| 要求 | 实现 | 验证 |
|---|---|---|
| 只能调已注册 Server 的 Tool | `_plugin_or_404` | 404 |
| 不信任客户端提交的 Tool 定义 | 无此入口 | — |
| Tool 名必须匹配真实发现 | `invoke_tool` 内校验 `session.tools` | `tool_not_found` 404 |
| Server 属于当前 root | `K.get_plugin(root, ...)` | root 隔离测试 |
| 经 Principal + `mcp:call` | `_require_scope` | 403 |
| 检查现有权限策略 | 继承 `MCPAdapter.call_tool` 的 `read_files`/`write_files` | 403 `denied` |
| 继承路径隔离与工具限制 | 由 Server 自身 `--read-only` + Adapter 门禁 | 写工具被拒 |
| 不绕过 Kernel 治理 | 全程用 `K._audit` + Adapter | — |
| arguments 结构与大小校验 | 类型/64KB/64 键/深度 8 | 422 |
| 禁止注入启动命令/环境 | 28 个控制键黑名单 | 422 |
| 超时与响应大小 | Server timeout + 64KB 请求上限 | — |
| 错误不泄露 Secret/路径 | 响应不含 argv/env | 实测 |
| 并发遵守协议锁 | Session Manager 每 Server 一把锁 | 4 线程验证 |
| 每次调用独立审计 | `MCP_TOOL_CALLED` / `MCP_TOOL_DENIED` | 落盘验证 |

### 禁止的控制类 arguments（28 个）

```
command cmd executable exe argv bin binary
env environment envvars env_vars path_env
cwd workdir working_directory shell sudo user uid gid
timeout timeout_ms max_output
permissions allowed_dirs allowed_directories roots
```

实测：`{"command":"rm -rf /"}`、`{"env":{...}}`、`{"executable":"/bin/sh"}`、
`{"cwd":"/tmp"}` 全部 **422**。

### 一个重要的设计判断

**没有做"业务字段白名单"**（比如只允许 `path` / `content`）。
原因：不同 MCP Server 的 tool schema 各不相同，硬编码白名单会在
接入第二个 Server 时失效。改为**黑名单控制键 + 大小/深度限制**，
业务字段合法性交给 Server 自己的 JSON Schema（`inputSchema`）。

已如实记录为残余风险（§13）。

---

## 7. 请求审计证据

真实审计落盘（隔离 root）：

```
MCP_SERVER_STARTED   × 3
MCP_SERVER_STOPPED   × 3
MCP_TOOL_CALLED      × 4
MCP_TOOL_DISCOVERED  × 1
★ 审计含 token: False
```

每条记录字段：
```
audit_id / trace_id / principal / action / plugin_id / tool_name
/ ok / state / arg_keys / arg_bytes / arg_sha256_16 / duration_ms
```

### 关键：不记录原始参数

`test_audit_does_not_leak_token_or_args` 实测：
```
传入 {"v": "SECRET-VALUE-9x8y7z"}
审计文件中 "SECRET-VALUE-9x8y7z" 不存在 ✅
审计文件中 Bearer token 不存在 ✅
```

只保留 `arg_keys=["v"]` + `arg_sha256_16` + `arg_bytes`。

### 区分五种结果

| 状态 | 审计 `state` | HTTP |
|---|---|---|
| 请求被拒绝 | 403 由中间件记录 + Router 返回 | 403 |
| Server 启动失败 | `MCP_SERVER_START_FAILED` | 200 + `ok:false` |
| Tool 执行失败 | `MCP_TOOL_CALLED` `ok:false` | 502 |
| Tool 执行成功 | `MCP_TOOL_CALLED` `ok:true` | 200 |
| 未运行/未执行 | `MCP_TOOL_CALLED` `state:not_running` | 409 |

### 超时与"未知结果" ★

**没有实现自动重试**。理由：HTTP 超时 ≠ Tool 未执行。
任务 §八明确"不能在执行结果未知时自动重复调用非幂等 Tool"。
本模块**任何路径都不重试**（代码中无 retry 逻辑）。

副作用：如果未来要在 Router 前面加代理超时，必须确保不会自动重放。

---

## 8. 真实 MCP Server 测试

`@modelcontextprotocol/server-filesystem@2.4.0`，`--read-only`，隔离 `/tmp` root：

```
① 调用未启动 server   HTTP 409 state=not_running | 进程数: 0   ← 不启动
② POST start          state=RUNNING pid=403488 tools=10 | 进程数: 1
③ 重复 start          already_running=True pid 相同=True | 进程数: 1
④ 真实 tools/call     {"content":["T2C04D-REAL-b3f9\n"],"isError":false}
   ★ 读到文件真实内容: True
⑤ 调写工具            HTTP 404 state=tool_not_found（只读模式无此工具）
⑥ POST stop           stopped=True → 进程数: 0
⑦ 重复 stop           stopped=False ok=True
⑧ 终态进程数: 0
```

`①` 是最关键的一条：**HTTP 调用没有隐含启动进程**。

---

## 9. 进程清理证据

| 检查点 | 进程数 |
|---|---|
| 调用未启动 server 后 | **0** |
| start 后 | 1 |
| 重复 start 后 | **1**（不重复） |
| stop 后（0.8s） | **0** |
| shutdown 后 | **0** |
| 测试全部结束 | **0** |

`ps -eo pid,cmd | grep node_modules/.bin/mcp-server-filesystem`

---

## 10. Root 隔离

`test_root_isolation`：root B 的请求打 root A 的 server → **404**。
两个 app 实例各自 `install_security` + 各自 `current_api_config().root`。

---

## 11. 回归测试

```
MCP 写 API 专项         41 passed   ← 本轮新增
MCP 读 API              24 passed
MCP Session Manager     29 passed
MCP 集成                32 passed
Plugin Kernel           52 passed
五项合计               178 passed
全量 scripts/          939 passed / 0 failed  (137.72s)
                      └─ T2-C-04C 后基线 864 + 本次 41 + 并行改动 34
```

---

## 12. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `apps/api/mcp_write.py` | **新增** | MCP 写 Router（~370 行） |
| `scripts/test_mcp_write_api.py` | **新增** | 41 项 HTTP 测试 |
| `src/.../mcp_session_manager.py` | 修改 | 新增 `invoke_tool()`（不自动启动） |

**未修改**：`apps/api/main.py`、`security.py`、Gateway、全局认证授权、
全局 Request Audit、Plugin Write Router、Kernel 治理规则、版本号。

---

## 13. 未解决问题

| # | 项 | 严重度 | 说明 |
|---|---|---|---|
| 1 | ~~`mcp:manage`/`mcp:call` 未进 `authorization_rule()`~~ | **已解决** | Codex 已增补，实测生效 |
| 2 | **Router 尚未装配到 `main.py`** | **待 Codex** | 本轮禁止修改，见 §15 |
| 3 | 业务字段无白名单 | 残余风险 | 只做控制键黑名单 + 大小限制，业务 schema 交给 Server |
| 4 | **无 Tool 级细粒度策略** | 残余风险 | 当前策略粒度是"读类/写类"两类（`is_write_tool`）。真正按 tool 名授权需要 Plugin manifest 扩展 `allowed_tools`，属架构演进 |
| 5 | **无调用结果缓存/幂等标记** | 设计限制 | 依赖调用方保证幂等；本模块不重试 |
| 6 | 多进程部署 | 未解决 | 仍 `--workers 1`，Router 未绕过也未解决 |
| 7 | P-088 `MCPAdapter` 并发窗口 | OPEN | 按要求不动 |
| 8 | 并发 HTTP 测试受限 | 测试侧 | `TestClient` 多线程会撞 Codex 审计锁（`request audit unavailable`），改测 Session Manager 层并发 |
| 9 | 无 Tool 调用响应大小限制 | 残余风险 | 只有**请求** 64KB 上限，响应未截断（filesystem 场景风险低，但大文件读取可能返回巨大 body） |

### 关于第 8 项（值得 Codex 知道）

并发 4 个 POST 通过 `TestClient` 时，第 4 个返回：
```json
{"detail":"request audit unavailable","request_id":"..."}
```
这是 Codex 审计层在并发写入时的表现（**不是伪装成功，是显式失败** —— 符合设计要求）。
但意味着**并发写请求的可用性受限**。若生产预期高并发写，需 Codex 关注审计锁粒度。

---

## 14. Git 与生产环境保护证据

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | main |
| stash | 0 |
| `models.json` SHA | `bb99897d…` 未变 |
| `providers.json` SHA | `0208c5fe…` 未变 |
| `.env` SHA | `122e1bb6…` 未变 |
| 生产 `ops/` | 不存在 |
| 测试 root | `/tmp/t2c04d-*`（隔离，已清理） |

未执行 commit / push / reset / clean / stash / checkout / restore。
未覆盖任何已有修改，未删除其他 Agent 文件。

---

## 15. 给 Codex 的集成契约

### 1. Router 模块路径
```
apps/api/mcp_write.py
```

### 2. 导出对象
```python
from apps.api.mcp_write import MCP_WRITE_ROUTER   # 别名 router
MCP_WRITE_PREFIX = "/api/v1/mcp"
PERM_MANAGE = "mcp:manage"
PERM_CALL = "mcp:call"
```

### 3. 路由清单
```
POST /api/v1/mcp/servers/{server_id}/start
POST /api/v1/mcp/servers/{server_id}/stop
POST /api/v1/mcp/servers/{server_id}/tools/{tool_name}/call
```

### 4. 需要 Codex 做的事

**(a) ~~补 `authorization_rule()` 两条规则~~** ✅ **已完成并验证**。

**(b) 装配 Router**（唯一剩余项）：
```python
from apps.api.mcp_write import MCP_WRITE_ROUTER
app.include_router(MCP_WRITE_ROUTER)
```
放在 `MCP_READ_ROUTER` 之后，`install_security()` 之后。

### 5. 依赖注入
**无需注入任何依赖**：
- root ← `current_api_config().root`
- Manager ← `get_manager(root)`
- Principal ← `APIRouter(dependencies=[Depends(require_principal_for_route)])`

### 6. 所需权限 scope
```
mcp:manage  — start / stop      （Codex 已登记，不再需要 api:write）
mcp:call    — tool call         （Codex 已登记，不再需要 api:write）
```

### 7. 错误码语义

| 状态码 | 条件 |
|---|---|
| 401 | 无/错/过期 Token |
| 403 | 缺 `mcp:manage`/`mcp:call`，或 manifest 缺 `read_files`/`write_files` |
| 404 | Server 未注册 / 非 mcp / Tool 未发现 |
| 409 | Server 未运行就调 Tool（**不自动启动**） |
| 422 | arguments 非法（类型/大小/深度/控制键） |
| 502 | Tool 执行失败或 Server 崩溃 |
| 503 | root 未配置 / Manager 已关闭 |

### 8. 审计依赖
Router 通过 `K._audit(root, event, payload)` 写入，
最终落 `<root>/audit/audit_events.json`（与全局 Request Audit 同一 Store）。
事件：`MCP_SERVER_STARTED` / `MCP_SERVER_START_FAILED` / `MCP_SERVER_STOPPED` / `MCP_TOOL_CALLED` / `MCP_TOOL_DENIED`。

### 9. lifespan 建议
```python
@asynccontextmanager
async def lifespan(app):
    yield
    from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
        shutdown_all_managers)
    shutdown_all_managers()
```

---

## 16. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 启动已注册 Server | ✅ |
| 停止已运行 Server | ✅ |
| 不重复实现工具列表 | ✅ 复用读 API |
| 调用已发现且已授权的 Tool | ✅ |
| 不提供任意命令执行 | ✅ 无此入口 |
| 不允许请求体传启动命令/环境变量 | ✅ 28 键黑名单 422 |
| 只能操作当前 root 的 Server | ✅ root 隔离 404 |
| `api:read` 不含写 | ✅ |
| `plugin:manage` ≠ `mcp:manage` | ✅ 实测 `api:write` 也拒绝 |
| `mcp:manage` ≠ `mcp:call` | ✅ 实测 |
| 不建第二套权限系统 | ✅ 复用 Principal |
| Authentication→Principal→Authz→Service→Audit | ✅ |
| 不在 Router 绕过全局授权审计 | ✅ |
| 重复启动幂等、不重复进程 | ✅ 同 PID |
| 启动失败返回真实状态 | ✅ |
| 不把 STARTING 伪装 RUNNING | ✅ 用真实 state |
| 普通用户看不到 PID | ✅ 需 `mcp:manage` |
| 停止等待进程真实退出 | ✅ `os.kill` 验证 |
| 不留孤儿 | ✅ 0 残留 |
| 不只改内存不杀进程 | ✅ 真实进程退出 |
| shutdown/stop 并发安全 | ✅ Session Manager 锁 |
| Tool 名匹配真实发现 | ✅ `tool_not_found` |
| 继承 Server 权限限制 | ✅ `read_files`/`write_files` |
| 不绕过 Kernel 治理 | ✅ |
| arguments 结构大小校验 | ✅ |
| 禁止注入安全配置 | ✅ |
| 不泄露 Secret/路径 | ✅ 实测 |
| 每次调用独立审计 | ✅ |
| 审计不记 token/原始参数 | ✅ 实测 |
| 区分五种结果 | ✅ |
| 超时不自动重试非幂等 | ✅ 无 retry 逻辑 |
| 不做本轮禁止项 | ✅ |
| 不改版本号 | ✅ |
| 全量测试通过 | ✅ 906 passed |
