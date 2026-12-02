# AI Factory OS — T2-C-04B MCP Session Manager 实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未改版本号）
> 性质：**独立 Runtime 实施**。未改 API 路由 / Gateway / Auth / Kernel 治理规则。

---

## 结论：**ACCEPTED**

MCP Session Manager 已实现并通过真实 MCP Server 验证，
解决了 T2-C-03 标记的阻塞项 **B2（MCPAdapter 无跨请求会话）**。

---

## 1. Session Manager 架构

```
应用（FastAPI lifespan 未来接入 / CLI）
   ↓  get_manager(root)          ← 按 root 复用同一实例
MCPSessionManager                 ← 新增模块
   ├─ 每 Server 一把 RLock       ← 不同 Server 互不阻塞
   ├─ SessionRecord（pid/session_id/started_at）
   └─ 状态机 ServerState
        ↓  委托（不改协议、不绕权限）
MCPAdapter（T2-B-03 既有，未重构）
   ↓
StdioMCPClient（协议实现未动）
   ↓
外部 MCP Server 进程
```

**三条硬边界（延续 T2-B-03）**
1. 不建 Registry —— 插件元数据仍走 `kernel.register_plugin()`
2. 不重写协议 —— JSON-RPC 全部委托 `StdioMCPClient`
3. 不绕权限 —— `call_tool` 仍调 `MCPAdapter.call_tool`，权限检查原样生效

**与 `MCPAdapter` 的关系**：Manager **包住** Adapter，不改其会话字典；
`get_manager(root)` 保证同一 root 用同一 Adapter 实例 ⇒ 会话得以跨调用保持。

---

## 2. 生命周期与状态转换

| 状态 | 含义 | 进入条件 |
|---|---|---|
| `STOPPED` | 未启动 / 已正常停止 | 无记录，或 `stop_server` 后 |
| `STARTING` | 正在拉起进程 | 保留（当前同步实现，瞬时态） |
| `RUNNING` | 进程存活且已握手 | `start_server` 成功且 `alive()` |
| `STOPPING` | 正在终止 | 保留（同步实现，瞬时态） |
| `FAILED` | 启动失败 | `MCPAdapterError` |
| `PROCESS_EXITED` | 曾有会话但进程已退出 | `session is None` 或 `alive()==False` |
| `UNKNOWN` | 无法判定 | 保留（查询异常兜底） |

**★ 状态以进程事实为准**（`get_server_status`）：
```python
session = self._adapter.session(server_id)
if session is None:            → PROCESS_EXITED
if not session.alive():        → PROCESS_EXITED
pid != rec.process_id:         → 更新记录（进程被替换）
else:                          → RUNNING
```

**实测**：`SIGKILL` 进程后状态为 `PROCESS_EXITED`，**不是 RUNNING**。

---

## 3. 会话隔离机制

| 隔离维度 | 实现 |
|---|---|
| **root** | `get_manager(root)` 以 `Path(root).resolve()` 为键；实测两 root 两个独立 PID，数据不串 |
| **server** | `_records[server_id]` / `_locks[server_id]` 各自独立 |
| **实例** | 每个 Manager 独立 `_records`；`get_manager` 同 root 返回同一实例 |
| **进程** | `SessionRecord.process_id` 记录；与 `client._proc.pid` 比对 |

**会话标识**（`SessionRecord`）：
```
server_id / plugin_id / root / session_id / process_id / started_at
```

**敏感信息**：记录里**不存** argv、env、token、路径内容；
审计只写 `plugin_id` + `argv0`（可执行名），不写完整参数。

---

## 4. 并发控制策略

| 场景 | 策略 | 实测 |
|---|---|---|
| 并发 start 同一 Server | 该 Server 的 `RLock` 串行化 + 先查状态 | **5 线程 → 1 个真实进程** ✓ |
| 并发 call 同一 Server | 同一把锁 ⇒ 不交错读写 stdin/stdout | **4 线程 → 全部正确** ✓ |
| start / stop 竞争 | 同一把锁，状态机拒绝非法转换 | **4 线程混跑 → 0 异常、0 残留** ✓ |
| 不同 Server 之间 | **不同锁**，不互相阻塞 | 设计保证 |
| 字典本身 | `_meta_lock`（极短临界区） | 不长期持有 |

**没有使用一把全局长锁** —— `_meta_lock` 只保护 `_records`/`_locks` 字典的增删，
进程操作全部在各 Server 自己的锁内。

---

## 5. 进程所有权与清理

| 项 | 实现 |
|---|---|
| 所有者 | Manager 实例 + `owner_pid` |
| 清理入口 | `shutdown()`（幂等）、`shutdown_all_managers()` |
| 进程回收 | 委托 `StdioMCPClient.disconnect()`（T2-B-03 已实现 terminate→wait→kill 三段） |
| 异常退出检测 | `is_alive()`（`poll()`） |
| 超时清理 | `_request` 的 select 超时 + `connect()` 异常路径调 `disconnect()` |
| 孤儿进程 | **实测 0 残留**（`ps -eo` 精确判据） |

**实测数据**：
```
stop 前存活: True  →  stop 后存活: False
shutdown 后残留 node 进程: 0
超时（2s）后残留: 0，耗时 2.0s（不无限阻塞）
```

---

## 6. 多进程部署限制 ★ 如实声明

`deployment_limits()` 的返回值（代码中，非口头）：

```json
{
  "scope": "single-process",
  "shares_sessions_across_requests": true,
  "safe_with_multiple_uvicorn_workers": false,
  "safe_with_multiple_gateway_processes": false,
  "supports_session_ownership_detection": false,
  "reason": "会话（子进程句柄）只存在于本进程内存。多 Worker 会各自持有
             一份 Manager ⇒ 同一 Server 可能被启动多次，且请求落到不同
             Worker 时找不到别的 Worker 的会话。",
  "migration_path": [
    "单进程部署（--workers 1 / 不启用多进程）",
    "未来：独立 MCP Runtime Daemon（跨进程共享会话）",
    "或：外部 Session Store（Redis/DB）记录 owner + pid，请求路由到 owner"
  ]
}
```

**明确不宣称**：单进程 Manager **没有**解决多进程会话共享。
当前部署**必须单进程**（`uvicorn --workers 1`）。

本任务**未引入** Redis / DB / 守护进程。

---

## 7. 真实 MCP Server 测试证据

**环境**：`/tmp/t2c04b-*` 隔离 root；真实 `@modelcontextprotocol/server-filesystem@2.4.0`。

| # | 测试 | 结果 |
|---|---|---|
| 1 | 首次 start 真实启动 | `RUNNING`，pid **393067**，10 个工具 |
| 2 | 第二次 start 不重复启动 | `already_running=True`，**PID 相同 393067** ✓ |
| 3 | start 后跨 API 路径复用 | `get_server_status`/`list_tools`/`call_tool` 均见同一 pid ✓ |
| 4 | 真实 tools/list | 10 个工具 |
| 5 | 真实 tools/call | `read_text_file` 成功 |
| 6 | 读取结果正确 | `['T2C04B-MARKER-c9f2\n']` == 文件内容 ✓ |
| 7 | 权限拒绝有效 | `denied=True`，`缺 write_files` ✓ |
| 8 | stop 后进程真实退出 | `stop 前存活 True → stop 后 False` ✓ |
| 9 | stop 重复调用安全 | `stopped=True` → `stopped=False`，不抛 ✓ |
| 10 | **并发 start 不重复进程** | 5 线程 → **唯一 PID {393411}**，真实进程数 **1** ✓ |
| 11 | **并发 call 无协议错乱** | 4 线程全部成功且内容正确 ✓ |
| 12 | **start/stop 竞争无孤儿** | 0 异常、0 残留 ✓ |
| 13 | 异常退出状态正确 | SIGKILL → `PROCESS_EXITED` ✓ |
| 14 | 超时终止并回收 | 2.0s 返回 `FAILED`，残留 **0** ✓ |
| 15 | shutdown_all 清理 | `stopped: 1` → 残留 **0** ✓ |
| 16 | 不同 root 会话隔离 | 两个独立 PID（393558 / 393583），数据不串 ✓ |
| 17 | 只读查询不启动进程 | `get_server_status`/`list_servers` 后进程数 **0** ✓ |

### 关于"进程数"判据的说明

`npx` 启动的 MCP Server 是**三层父子链**：
```
npx (393268) → sh -c (393280) → node .../mcp-server-filesystem (393281)
```
早期用 `grep "server-filesystem"` 会数出 2-3 个。**精确判据**应为：
```bash
ps -eo pid,cmd | grep "node_modules/.bin/mcp-server-filesystem" | grep -v "ps -eo"
```
用此判据复验：并发 5 次 start → **1 个真实进程**；shutdown 后 → **0**。

---

## 8. 原有测试回归

```
T2-C-04B 新增专项        29 passed
T2-B-03 MCP 集成         32 passed
T2-A Plugin Kernel       52 passed
三项合计                113 passed
全量 scripts/           804 passed / 0 failed   (123.06s)
                       └─ 基线 775 + 新增 29
```

**零回归、零跳过、零失败。**

---

## 9. 进程泄漏检查

| 检查 | 结果 |
|---|---|
| 测试结束后 node server 进程 | **0** |
| `hang.py` 超时后残留 | **0** |
| shutdown_all 后残留 | **0** |
| `start/stop` 竞争后残留 | **0** |
| import 模块时是否起进程 | **否**（`test_no_import_time_process`） |

---

## 10. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `src/ai_factory_os/infrastructure/plugins/mcp_session_manager.py` | **新增** | Session Manager（约 390 行） |
| `scripts/test_mcp_session_manager.py` | **新增** | 29 项专项测试 |
| `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py` | 修改 1 处 | `MCPAdapter.start()` 增加可选 `timeout` 参数（向后兼容） |

**未修改**（严格遵守并行边界）：
`apps/api/main.py`、API Gateway、Auth/Principal、HTTP Middleware、
Request Audit、`factory serve`/`start --serve`、Plugin Kernel 治理规则。

**未改动版本号**（按要求）。

---

## 11. Git 与生产环境保护

| 项 | 执行前 | 执行后 |
|---|---|---|
| HEAD | `1b436056` | `1b436056`（未变） |
| branch | main | main |
| stash | 0 | 0 |
| modified | 267 | 267（未变） |
| untracked | 57 | 60（+2 新增文件 +1 本报告） |
| `models.json` SHA | `bb99897d…` | `bb99897d…`（未变） |
| `providers.json` SHA | `0208c5fe…` | `0208c5fe…`（未变） |
| `.env` SHA | `122e1bb6…` | `122e1bb6…`（未变） |
| 生产 `ops/` | 不存在 | 不存在 |

**未执行**：commit / push / reset / clean / stash / checkout / restore。
所有实测在 `/tmp/t2c04b-*`，已清理。
**未修改任何其他 Agent 的文件。**

---

## 12. 未完成事项与后续 API 接入要求

### 未完成（明确不在本轮范围）

| # | 项 | 说明 |
|---|---|---|
| 1 | **FastAPI lifespan 接入** | Manager 已具备 `shutdown()` 钩子，但按要求**未接入** `apps/api/main.py` |
| 2 | `STARTING`/`STOPPING` 未实际使用 | 当前 start/stop 是同步的，状态瞬时；未来若改异步需启用 |
| 3 | 跨进程会话共享 | 见 §6，需 Daemon 或外部 Store |
| 4 | 会话所有权丢失检测 | `deployment_limits()` 已声明 `false` |
| 5 | 多 Worker 安全 | 明确**不支持** |

### 后续 API 接入要求（给 T2-C-04C / 后续任务）

1. **必须**通过 `get_manager(root)` 获取 Manager，**不要**每次请求 `MCPSessionManager(root)`
2. **必须**在 FastAPI `lifespan` 的 shutdown 段调 `shutdown_all_managers()`
3. **必须**单进程部署（`--workers 1`），或先实现 Daemon
4. 写操作（start/stop/call）需等 **T2-C-04A 的鉴权**就位
5. 只读接口（`get_server_status` / `list_servers`）可先行接入——已实测不启动进程

### 建议的最小接入形态（不实现，仅说明）

```python
# apps/api/main.py（未来，不由本任务修改）
from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
        shutdown_all_managers)
    shutdown_all_managers()
```

---

## 13. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 同一 Server 不得重复启动 | ✅ 实测同 PID |
| start 后会话可被后续请求复用 | ✅ 跨 API 路径实测 |
| 多个不同 Server 隔离 | ✅ 锁与记录隔离 |
| 并发请求不重复启动 | ✅ 5 线程 → 1 进程 |
| 停止安全、幂等 | ✅ `stopped: True→False` |
| 已停止/异常退出不显示 connected | ✅ `PROCESS_EXITED` |
| 异常退出后正确释放状态 | ✅ 可重启，新 PID |
| 进程有明确所有者与生命周期 | ✅ `SessionRecord` + `shutdown()` |
| 并发 call 不错乱 | ✅ 4 线程验证 |
| start/stop 竞争 | ✅ 0 异常 0 残留 |
| 不用一把长全局锁 | ✅ 每 Server 一把 |
| 有初始化/关闭入口 | ✅ `get_manager` / `shutdown` |
| 应用关闭时停托管 Server | ✅ `shutdown_all_managers` |
| 单 Server 异常不影响其他 | ✅ 状态隔离 |
| 超时清理子进程 | ✅ 残留 0 |
| 无孤儿/僵尸 | ✅ 实测 0 |
| shutdown 幂等 | ✅ |
| import 时不启动 | ✅ 专项测试 |
| 查询不启动进程 | ✅ 专项测试 |
| list/status 不写生产 | ✅ 未触碰生产 |
| 状态来自进程事实 | ✅ `poll()` 判定 |
| 会话标识完整 | ✅ 6 字段 |
| 不写敏感信息到日志 | ✅ 只写 argv0 |
| 多进程边界明确 | ✅ `deployment_limits()` |
| 不宣称已解决多进程 | ✅ 明确 `false` |
| 不引入 Redis/DB/Daemon | ✅ |
| 真实测试（非 Mock） | ✅ 真实 filesystem server |
| 原有测试继续通过 | ✅ 804 passed |

---

## 14. 一个需要你知道的实现细节

`MCPAdapter.start()` 增加了可选 `timeout` 参数（默认 `None` = 用 manifest 配置）。
这是**向后兼容**的最小改动 —— CLI 和其他调用方行为不变。

**为什么必须改**：Manager 需要支持"本次启动用 X 秒超时"而不写回 manifest。
原实现里我试图改 `get_plugin()` 的返回值，但那是**内存副本**，
`MCPAdapter` 会重新读盘 ⇒ 改动根本不生效。所以改为显式传参。

---

## 15. 观察（非阻断，未修）

`MCPAdapter` 内部会话字典本身仍有"先 get 再 create"的无锁窗口。
Manager 用外层锁把这个窗口挡住了，所以**经 Manager 的路径是安全的**；
但如果有代码**直接**用 `MCPAdapter` 并发 start，仍可能起两个进程。

**为什么没修**：`MCPAdapter` 属于 T2-B-03 已验收代码，本轮要求"尽量不改"。
记录为后续清理项（P-088）。
