# AI Factory OS — T2-C-04C-M MCP 只读 HTTP API 实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未改）
> 范围：**只读四个 GET**。未实现 start / stop / restart / call / 注册 / 注销 / 配置更新。

---

## 结论：**ACCEPTED**

MCP 只读 HTTP Router 已实现、已通过真实 HTTP 测试（24 项专项 + 137 项 MCP 相关 + 全量 864 passed）。
安全完全复用 Codex 的 T2-C-04A 模块，会话完全复用 T2-C-04B 的 Session Manager。
**未修改 `apps/api/main.py` 与 `apps/api/security.py`**，等待 Codex 装配。

---

## 1. Router 架构

```
HTTP 请求
  ↓
security.install_security() 中间件     ← Codex（未改）
  ├─ Bearer 解析 → Principal           ← 401 / 403 / 401(expired)
  └─ 请求审计 → <root>/audit/audit_events.json
  ↓
apps/api/mcp_read.py  router          ← 本轮新增
  ├─ Depends(require_principal_for_route)  ← 复用，不新建
  └─ 四个只读 GET
  ↓
get_manager(root)                      ← T2-C-04B，app 实例内复用
  ├─ get_server_status()   纯只读
  ├─ peek_tools()          纯只读（新增）
  └─ list_servers()        纯只读
  ↓
MCPAdapter → StdioMCPClient → 外部进程（查询时**不启动**）
```

**没有任何一层被绕过。**

---

## 2. 实际路由清单

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/api/v1/mcp/servers` | 已注册 MCP Server 列表 + 会话状态 |
| GET | `/api/v1/mcp/servers/{server_id}` | 注册详情（脱敏） |
| GET | `/api/v1/mcp/servers/{server_id}/status` | 真实会话状态 |
| GET | `/api/v1/mcp/servers/{server_id}/tools` | 已发现工具（**不启动**） |

**状态字段语义**（任务要求区分九种）：

| 字段 | 值域 | 说明 |
|---|---|---|
| `state` | `STOPPED` / `STARTING` / `RUNNING` / `STOPPING` / `FAILED` / `PROCESS_EXITED` / `UNKNOWN` | 来自 Session Manager |
| `registered` | bool | ★ 注册 ≠ 运行 |
| `running` | bool | `state == RUNNING` |
| `stale` | bool（tools） | 进程已退出，缓存是历史值 |

**tools 的四种状态**（不得混淆）：
- `not_running` —— 未启动，**尚无工具信息**（不是"空工具集"）
- `running` —— 真实 `tools/list`
- `stale` —— 进程已退出，返回的是历史缓存
- `unavailable` —— 会话异常

---

## 3. 完整真实调用链（实测输出）

```
① 未启动 → 状态
   state=STOPPED  running=False
② 未启动 → 工具列表
   state=not_running  count=0
   ★ 进程数: 0                    ← 不启动
③ 经 Session Manager 启动（内部，非 HTTP）
   pid=399231  tools=10
④ 运行中 → 状态
   state=RUNNING  running=True  process_id=None   ← 普通权限看不到 PID
⑤ 运行中 → 真实工具列表
   state=running  count=10  stale=False
   前 3 个: ['read_file', 'read_text_file', 'read_media_file']
⑥ 详情脱敏
   config: {'command_basename':'npx','arg_count':4,
            'has_sensitive_args':False,'timeout':120}
   ★ 不含 npx 全路径: True
   ★ 不含 workspace 路径: True
⑦ SIGKILL 后
   state=PROCESS_EXITED  running=False
   tools state=stale  stale=True
```

真实 server：`@modelcontextprotocol/server-filesystem@2.4.0`，**10 个工具**。

---

## 4. Session Manager 复用证据

| 要求 | 实现 | 证据 |
|---|---|---|
| 不每请求 new Manager | `get_manager(root)` 按 root 缓存 | `test_get_manager_same_root_same_instance` |
| 不每请求 new Adapter | Manager 内持有单一 Adapter | 同上 |
| 不用未管理的全局 Adapter | 通过 Manager 取 | 代码审查 |
| 不通过 CLI subprocess 查询 | 纯 Python 调用 | 无 subprocess |
| 不绕过 Session Manager | 只调其公开方法 | 代码审查 |
| 查询不自动启动 Server | 新增 `peek_tools()` | `test_tools_not_running_returns_not_running` |

### 新增的纯只读方法

`MCPSessionManager.list_tools()` **会启动进程**（CLI 语义："要工具必须连上"），
HTTP 只读**不能**用它。因此新增：

```python
peek_tools(server_id) -> {
    "state": "not_running" | "running" | "stale" | "unavailable",
    "stale": bool, "count": int, "tools": [...], "reason": str
}
```

**绝不调用 `start_server`**，只读取已有会话的 `tools` 缓存。

---

## 5. Principal 与权限设计

### 复用现有机制（未新建 MCP 私有权限）

Codex 的 `security.py` 采用 **deny-by-default**：
```python
READ_PERMISSION = "api:read"
UNKNOWN_WRITE_PERMISSION = "api:write"   # 未知路径一律按写操作
```
GET 请求统一要求 `api:read`。

**结论：MCP 只读 API 不需要新增 scope**，直接使用 `api:read`。

### 内部 PID 的额外保护

任务要求"普通 API 不得泄露内部 PID"。实现：

```python
def _pid_visible(principal, pid):
    trusted = ("api:write", "mcp:manage", "plugin:manage", "*")
    if any(principal.has_permission(p) for p in trusted):
        return int(pid)
    return None
```

| 权限 | 能看到 `process_id` |
|---|---|
| `api:read` | ❌ `None` |
| `api:read` + `api:write` | ✅ 真实 PID |

实测：reader 得 `process_id=None`，admin 得真实整数。

### 401 / 403 实测

| 场景 | 状态码 |
|---|---|
| 无 Token | 401 |
| 错误 Token | 401 |
| Token 过短（<32） | 401 |
| 有 Token 但无 `api:read` | 403 |
| 有 `api:read` | 200 |

**四个路由全部要求认证**（`test_all_four_routes_require_auth`），
且 `APIRouter(dependencies=[Depends(...)])` 保证 OpenAPI 声明 Bearer
（`test_openapi_declares_security`）。

---

## 6. 审计事件证据

| 要求 | 结果 |
|---|---|
| 每请求产生审计 | ✅ `test_request_produces_audit`（after > before） |
| 审计含路径与 principal | ✅ `test_audit_records_path_and_principal` |
| 不绕过 AuditStore | ✅ 本模块**不写审计**，全由中间件负责 |
| 审计失败请求不伪装成功 | ✅ Codex 中间件已实现，本轮未改 |

证据位置：`<root>/audit/audit_events.json`。

---

## 7. 只读无副作用证据

| 检查 | 实测 |
|---|---|
| 查询状态不创建进程 | ✅ 进程数 0 |
| 查询工具不创建进程 | ✅ 进程数 0 |
| 查询列表不启动 Server | ✅ 进程数 0 |
| 列表不修改注册文件 | ✅ SHA 不变 + mtime **完全不变** |
| 不创建生产目录 | ✅ root 来自 `current_api_config()` |
| 并发 5 个 GET | ✅ 0 进程、全部 200 |

`test_list_does_not_modify_registry` 同时校验 `sha256` 与 `st_mtime_ns`。

---

## 8. 真实 HTTP 测试结果

### 专项 24 项全绿

| 分组 | 项数 | 内容 |
|---|---|---|
| 认证/授权 | 5 | 401×2、403、200、四路由全需认证 |
| 列表/详情 | 6 | 与真实注册一致、不启动、不改注册、404、非 mcp 404、脱敏 |
| 状态 | 5 | STOPPED、不启动、RUNNING+PID 隐藏、PROCESS_EXITED |
| 工具 | 3 | not_running / running / stale |
| 审计 | 2 | 落盘、含 principal |
| 并发/隔离 | 3 | 并发无进程、root 隔离、shutdown 仍有效 |
| OpenAPI | 1 | 声明 Bearer |

### 脱敏实测

构造 args 含 `--token SUPERSECRET123 --dir <private>`：
```
★ "SUPERSECRET123" 不在响应中     ✓
★ 私有目录路径 不在响应中        ✓
★ 响应无 "args" 字段             ✓
   has_sensitive_args=True       ← 提示存在敏感参数
```

---

## 9. 真实进程检查

```
启动后进程数: 1
shutdown 返回耗时: 0.02s
  t=0.0s 进程数=1     ← SIGTERM 已发，进程尚未退出
  t=0.3s 进程数=0     ← 回收完成
```

**回收有约 0.3s 的异步延迟**（SIGTERM → 进程实际退出），**不是泄漏**。
`shutdown()` 返回即刻（0.02s），进程在毫秒级后消失。

测试结束进程终检：**无 `mcp-server-filesystem` 残留**。

---

## 10. 原有测试回归

```
MCP 只读 API 专项       24 passed   ← 本轮新增
MCP Session Manager     29 passed
MCP 集成                32 passed
Plugin Kernel           52 passed
四项合计               137 passed
全量 scripts/          864 passed / 0 failed  (132.54s)
                      └─ T2-C-04B 后基线 804 + 本次 24 + 并行改动 36
```

零失败、零跳过。

---

## 11. 给 Codex 的集成契约 ★

### 1. Router 模块路径
```
apps/api/mcp_read.py
```

### 2. 导出对象
```python
from apps.api.mcp_read import MCP_READ_ROUTER   # 或 router
MCP_READ_PREFIX = "/api/v1/mcp"
```

### 3. 依赖注入要求

| 依赖 | 来源 | 说明 |
|---|---|---|
| root | `security.current_api_config().root` | ★ 已由 Router 内部读取，**无需注入** |
| Manager | `get_manager(root)` | ★ 已由 Router 内部获取，**无需注入** |
| Principal | `require_principal_for_route` | ★ 已在 `APIRouter(dependencies=...)` 挂好 |

**无需 Codex 传任何额外依赖。**

### 4. 所需权限 scope
```
api:read        ← 现有 scope，未新增
```
- GET 全部按 `api:read`
- 内部 PID 仅对同时具备 `api:write` / `mcp:manage` / `plugin:manage` 的 principal 可见

### 5. 错误响应语义

| 状态码 | 条件 | body |
|---|---|---|
| 401 | 无/错/过期 Token | `{"detail": "..."}` |
| 403 | 有 Token 无 `api:read` | `{"detail": "..."}` |
| 404 | 未注册 或 type ≠ mcp | `{"detail": "mcp server not registered: X"}` |
| 503 | root 未配置 或 Manager 已关闭 | `{"detail": "..."}` |

审计失败按 Codex 中间件既有语义（501/500），本轮未改。

### 6. 如何注册到 FastAPI app

```python
from apps.api.mcp_read import MCP_READ_ROUTER
app.include_router(MCP_READ_ROUTER)
```

放在 `install_security(app, cfg)` **之后**（顺序其实不敏感，但保持一致）。

**装配后建议**（Codex 负责）：
```python
@asynccontextmanager
async def lifespan(app):
    yield
    from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
        shutdown_all_managers)
    shutdown_all_managers()
```

---

## 12. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `apps/api/mcp_read.py` | **新增** | MCP 只读 Router（~290 行） |
| `scripts/test_mcp_read_api.py` | **新增** | 24 项 HTTP 测试 |
| `src/.../mcp_session_manager.py` | 修改 | 新增 `peek_tools()` + `_tool_payload()`（纯只读） |

**未修改**（严格遵守边界）：
- ❌ `apps/api/main.py`
- ❌ `apps/api/security.py`
- ❌ API Gateway / 全局认证授权 / 全局 Request Audit
- ❌ `factory serve` / `factory start --serve`
- ❌ Plugin Kernel 治理规则
- ❌ Codex 的 Plugin API Router
- ❌ 版本号

---

## 13. 未解决问题

| # | 项 | 状态 |
|---|---|---|
| 1 | **Router 尚未装配到 `main.py`** | 等 Codex（本轮禁止修改） |
| 2 | **多进程部署** | 仍 `safe_with_multiple_uvicorn_workers=false`，必须 `--workers 1`。Router 未绕过该限制（它只读 `get_manager`），但也**未解决** |
| 3 | **P-088** `MCPAdapter` 并发窗口 | **OPEN**，按任务要求不动 |
| 4 | `STARTING` / `STOPPING` | 同步实现下为瞬时态，HTTP 极少观测到 |
| 5 | `unavailable` tools 状态 | 代码已实现，但难以稳定构造，未单独测试 |
| 6 | 内部 PID 的"受信任"判定 | 用 `api:write`/`mcp:manage`/`plugin:manage` 三选一；若 Codex 后续定义更细的 `mcp:read`，应调整 |

---

## 14. Git 与生产环境保护证据

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | main |
| stash | 0 |
| `models.json` SHA | `bb99897d…`（未变） |
| `providers.json` SHA | `0208c5fe…`（未变） |
| `.env` SHA | `122e1bb6…`（未变） |
| 生产 `ops/` | 不存在 |
| 测试 root | `/tmp/t2c04c-verify-*`（隔离） |

**未执行**：commit / push / reset / clean / stash / checkout / restore。
**未覆盖任何已有修改**，**未清理其他 Agent 文件**。

### 关于 `main.py` / `security.py` 的 mtime 变化

本轮期间这两个文件的 mtime 有变化（17:36 / 17:40），
是 **Codex 的 T2-C-04A / T2-C-04C-P 并行修改**，**不是我**。
我从未打开写入句柄。文件内也不含任何 `mcp_read` / `MCPSessionManager` 引用。

---

## 15. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 四个只读 GET | ✅ |
| 区分九种状态 | ✅ `state` 七态 + `registered` + `running` |
| 已注册 ≠ 运行中 | ✅ 独立字段 |
| Manifest 工具 ≠ 发现工具 | ✅ 不暴露 manifest 声明，只暴露 `peek_tools` |
| 所有 GET 认证 | ✅ |
| 经过 Principal | ✅ |
| 服务级授权 | ✅ `api:read` |
| 请求审计 | ✅ |
| 无 Token 401 | ✅ |
| 无权限 403 | ✅ |
| 不实现第二套认证 | ✅ |
| 不绕过 AuditStore | ✅ |
| 不因只读开放匿名 | ✅ |
| 不改 Codex 安全模块 | ✅ |
| 复用 `get_manager(root)` | ✅ |
| 不每请求 new Manager | ✅ |
| 不通过 CLI subprocess | ✅ |
| 不自动启动 Server | ✅ |
| 不创建生产目录 | ✅ |
| 列表不自动注册 | ✅ |
| 详情不返回敏感信息 | ✅ 实测 3 项 |
| Status 来自 Session Manager | ✅ |
| Tools 四态区分 | ✅ |
| 不借 start/call 实现只读 | ✅ 新增 `peek_tools` |
| 独立 Router | ✅ |
| 不 import 时创建 Manager | ✅ |
| root 来自 app 实例 | ✅ `current_api_config()` |
| 不给 Codex 假依赖 | ✅ 全部真实接口 |
| 提供集成契约 | ✅ §11 |
| 不做启停/调用 API | ✅ |
| P-088 保持 OPEN | ✅ |
| 不改版本号 | ✅ |
| 全量测试通过 | ✅ 864 passed |
