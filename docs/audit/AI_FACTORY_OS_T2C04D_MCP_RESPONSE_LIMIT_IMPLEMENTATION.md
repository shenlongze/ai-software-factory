# AI Factory OS — T2-C-04D-M-F MCP Tool 响应大小限制实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未改）
> 范围：**仅** MCP Tool HTTP 响应字节上限。未做流式、文件下载、Tool 重试、权限架构扩展。

---

## 结论：**ACCEPTED**

1 MiB 上限已实现，判定基于**实际序列化后的 UTF-8 字节**。
超限返回 413 + `MCP_RESPONSE_TOO_LARGE`，明确标注 `executed: true`。
15 项专项全绿（含官方 filesystem Server 回归），全量 963 passed。

**但本轮只解决 HTTP 层，不解决 Runtime 内存** —— 见 §3，这是必须如实说明的边界。

---

## 1. 限制所在的层次

```
MCP Server 进程（外部）
   ↓ JSON-RPC 单行响应
StdioMCPClient._request()          ← 完整读入一行并 json.loads
   ↓ dict
MCPAdapter.call_tool()             ← 已完成权限门禁 + 审计
   ↓ {content:[str], isError}
MCPSessionManager.invoke_tool()
   ↓
apps/api/mcp_write.py  call_mcp_tool()
   ├─ _encode_body(payload)        ← ★ 唯一序列化点
   ├─ len(body) > MAX_RESPONSE_BYTES?
   │    否 → Response(body)         ← 复用同一 bytes，不再序列化
   │    是 → 丢弃 body，返回 413
   ↓
HTTP 响应
```

**限制只作用于最后一步（HTTP 响应体）。**

Tool 已经执行、结果已在本进程内存中完整构造。
超限时我们做的是"**不把它发出去**"，不是"不把它读进来"。

---

## 2. 最大响应字节数

```
MAX_RESPONSE_BYTES = 1024 * 1024 = 1,048,576 字节 = 1.0 MiB
```

### 取值依据

实测官方 `@modelcontextprotocol/server-filesystem@2.4.0`：

```
read_text_file(3MB 文件)  ⇒ result 序列化 3,000,035 字节
```

1 MiB 的依据：
- 覆盖正常代码文件、配置、小型数据表（绝大多数 < 500 KB）
- 挡住"一次误读 100 MB 日志"这类明确的误用
- 与既有 `MAX_ARGS_BYTES = 64 KiB`（请求侧）形成合理的不对称（响应本就该更宽松）

### 实测边界（二分求得）

| bytes 参数 | HTTP | 响应体 |
|---|---|---|
| 1,048,439 | 200 | **1,048,576 字节** ← 恰好等于上限，通过 |
| 1,048,440 | **413** | 430 字节 |
| 3,000,000 | 413 | 430 字节 |

413 响应体固定约 **430 字节**（不含原响应）。

---

## 3. 序列化与内存分析 ★

### 做了什么

**序列化只发生一次**：

```python
body = _encode_body(payload)                    # 唯一一次 json.dumps
if len(body) <= MAX_RESPONSE_BYTES:
    return Response(content=body, ...)          # 复用同一 bytes 对象
```

- `payload` 直接引用 `r["result"]`，**不深拷贝**
- `Response(content=body)` 接收 `bytes`，Starlette 不再二次编码
- 判定用的字节数 == 实际发出的字节数，不存在"先估后测"的两次分配

超限路径：
```python
actual = len(body)
del body          # 立即释放大字节串
```

### 没有解决、也不声称解决的

| 风险 | 状态 |
|---|---|
| **Runtime 内存峰值** | ❌ 未解决。Server 返回 100 MB，这 100 MB 仍会进入本进程 |
| **MCP 协议单消息大小** | ❌ 未解决。`StdioMCPClient._request()` 必须完整读入一行 JSON-RPC 才能 `json.loads` |
| **Server 侧资源消耗** | ❌ 未解决，属外部进程 |
| **反复大响应的累积压力** | ❌ 未解决。无速率限制 |

真正的 Runtime 级防护需要 MCP 协议/传输层支持（流式或分块），
**本轮明确不做**（任务 §七 禁止流式）。

**因此**：不能因为 HTTP 层加了 1 MiB 限制，就认为"大响应风险已解决"。
准确表述是：**"HTTP 层不再把超过 1 MiB 的响应发送给客户端"**。

### 一个仍然存在的重复分配

`content` 是 `list[str]`，`json.dumps` 会把字符串再编码一次（str → bytes）。
在 1 MiB 量级下这是可接受的（约 2× 瞬时峰值，1 MiB → 2 MiB），
但**不是零拷贝**。如实记录。

---

## 4. 超限错误语义

HTTP **413 Payload Too Large**（不是 500，不是 200）：

```json
{
  "server_id": "mcp.filesystem",
  "tool": "read_text_file",
  "ok": false,
  "error": "response_too_large",
  "code": "MCP_RESPONSE_TOO_LARGE",
  "executed": true,
  "execution_status": "completed",
  "response_limited": true,
  "response_limit_bytes": 1048576,
  "response_bytes": 3000035,
  "detail": "tool executed successfully but its response exceeded the HTTP size limit and was discarded; do not retry non-idempotent operations",
  "request_id": "..."
}
```

| 字段 | 作用 |
|---|---|
| `code` | 稳定错误码，便于客户端分支处理 |
| `executed: true` | ★ **最关键的字段**：Tool 已执行 |
| `execution_status` | `completed`（区别于 `unknown` / `failed`） |
| `response_limit_bytes` / `response_bytes` | 便于客户端判断要不要换方式取 |
| `request_id` | 关联审计（Codex 中间件提供） |
| `detail` | 人类可读，含 "do not retry" |

### 安全要求逐条对照

| 要求 | 实现 |
|---|---|
| 超限不完整返回大响应 | ✅ 413 体 ~430 字节，不含 `result` |
| 不先复制多份大对象再检测 | ✅ 只序列化一次，`del body` 立即释放 |
| 不伪装成功 | ✅ 413 + `ok:false` |
| 不静默截断 JSON | ✅ 要么完整 200，要么 413，无中间态 |
| 不自动重试 Tool | ✅ 代码中无 retry |
| 不因超限再次执行 | ✅ 实测 `counter` 验证（见 §7.8） |
| 区分失败与超限 | ✅ 不同 code + `executed` 字段 |
| 已执行但超限 → 明确语义 | ✅ `executed:true` |
| 不把完整响应写审计 | ✅ 审计只记 `response_bytes` / `arg_sha256_16` |
| 保留参数脱敏策略 | ✅ `arg_keys` / `arg_sha256_16` / `arg_bytes` 原样保留 |

---

## 5. Tool 执行状态语义

| 情形 | HTTP | `state` | `executed` | `code` |
|---|---|---|---|---|
| 执行成功且未超限 | 200 | `ok` | (未设，隐含 true) | — |
| **执行成功但响应超限** | **413** | `response_too_large` | **true** | `MCP_RESPONSE_TOO_LARGE` |
| Server 未运行 | 409 | `not_running` | — | — |
| 工具不存在 | 404 | `tool_not_found` | — | — |
| 权限门禁拒绝 | 403 | `denied` | — | — |
| Tool 返回 isError | 502 | `tool_error` | — | — |
| Tool 执行抛异常 | 502 | `error` | — | — |

**413 与 502 的区别**是核心：
- 502 = 执行出了问题
- 413 = **执行没问题**，只是结果太大

### 关于"结果未知"

本轮**没有引入** `execution_status: unknown`。
理由：当前所有路径都是同步的，Tool 执行完毕才判断大小，
所以不存在"执行了但不知道结果"的情形。

真需要 `unknown` 的是 **HTTP 客户端超时**（请求发出，服务器还在跑，连接已断）——
那属于代理/网关层，不在本 Router 的控制范围。**如实记录为未覆盖场景**。

---

## 6. 审计脱敏证据

超限审计记录：

```json
{
  "plugin_id": "mcp.ctrl", "tool": "payload",
  "principal": "ops", "action": "mcp.tool.call",
  "ok": false, "state": "response_too_large",
  "executed": true,
  "response_limit_bytes": 1048576,
  "response_bytes": 2500003,
  "error": "response exceeded limit",
  "duration_ms": 12,
  "arg_keys": ["bytes"], "arg_bytes": 15, "arg_sha256_16": "…"
}
```

实测断言（`test_over_limit_audit_no_secret`）：

```
★ Bearer token 不在审计文件中                    ✓
★ "AAAAAAAAAA"（大响应内容）不在审计文件中        ✓
★ arg_keys / arg_sha256_16 策略保留                ✓
```

**审计不记录**：原始响应体、Bearer token、环境变量、敏感路径。
**审计记录**：字节数、参数键名、参数哈希。

---

## 7. 真实 HTTP 测试

15 项全绿，使用真实 FastAPI app + Codex 安全模块 + 隔离 root。

| # | 测试 | 结果 |
|---|---|---|
| 1 | 小于上限正常返回 | ✅ 200 |
| 2 | 恰好边界行为明确 | ✅ 1048576 → 200；1048577 → 413 |
| 3 | 超过上限拒绝 | ✅ 413 |
| 4 | **多字节 UTF-8 按字节算** | ✅ 400k 中文字符(≈1.2MB) → 413；等量 ASCII → 200 |
| 5 | 嵌套 JSON 正确限制 | ✅ depth=5 + 400KB pad → 413 |
| 6 | 超限不泄露原始内容 | ✅ 响应 <4096 字节，无 `AAAAAAA`，无 `result` 字段 |
| 7 | 超限审计不含 Secret | ✅ token 与大内容均不在审计中 |
| 8 | **超限不触发第二次调用** | ✅ `counter` 验证：+2 而非 +3 |
| 9 | 超限时明确返回执行状态 | ✅ `executed:true`, `execution_status:completed` |
| 10 | 后续正常调用不受影响 | ✅ 超限后 `small` 仍 200 |
| 11 | Server 仍可正常 stop | ✅ `stopped:true` |
| 12 | 进程无残留 | ✅ 0 |

### 第 4 项（UTF-8）的证据细节

这是最容易做错的一项 —— 按 `len(str)` 算会漏判：

```
payload_utf8(chars=400000)  → 每字符 3 字节 → 响应 1,200,0xx 字节 → 413 ✓
payload(bytes=400000)       → ASCII 1 字节   → 响应   400,0xx 字节 → 200 ✓
```

若实现中用字符数判断，第二项也会被误拒。实测证明用的是字节。

### 为什么用受控 Server

官方 filesystem 只能通过"读多大文件"间接控制大小，无法精确命中 1,048,576 边界。
受控 Server 的 `payload(bytes=N)` 能精确构造任意字节数，
是验证边界和 UTF-8 语义的**必要条件**。

**同时保留官方 filesystem 回归**（§8）。

---

## 8. 官方 filesystem Server 回归

`@modelcontextprotocol/server-filesystem@2.4.0`（`--read-only`，隔离 `/tmp`）：

```
① start                          → 200 RUNNING
② read_text_file(small.txt)      → 200，内容 "OFFICIAL-OK-4f2a" 完整返回
③ read_text_file(big.txt 3MB)    → 413
                                    code=MCP_RESPONSE_TOO_LARGE
                                    executed=true
                                    response_bytes=3,000,0xx (>1MiB)
                                    响应体 <4096 字节
④ read_text_file(small.txt) 再来 → 200  ← 超限不影响后续
⑤ stop                           → 200
```

**没有为测试修改官方 Server 或生产配置。**

---

## 9. 进程清理

| 检查点 | 进程数 |
|---|---|
| 超限调用后 | 1（Server 仍在运行，正常） |
| `stop` 后 | **0** |
| `shutdown_all_managers()` 后 | **0** |
| 全部测试结束 | **0** |

`ps -eo pid,cmd | grep <script>` 精确判据。

---

## 10. 修改文件清单

| 文件 | 类型 | 说明 |
|---|---|---|
| `apps/api/mcp_write.py` | 修改 | +`MAX_RESPONSE_BYTES`、`_encode_body()`、`_request_id()`、成功分支大小判定 |
| `scripts/test_mcp_response_limit.py` | **新增** | 15 项专项测试 |

**未修改**：`apps/api/main.py`、`security.py`、`mcp_read.py`、
`mcp_session_manager.py`、MCPAdapter、`StdioMCPClient`、Kernel 治理、版本号。

本轮只碰了自己负责的 MCP 写 Router，**未触及 Codex 正在处理的任何文件**。

---

## 11. 未解决风险

| # | 风险 | 层次 | 严重度 |
|---|---|---|---|
| 1 | **Runtime 内存峰值未受控** | MCP 协议/进程 | 中 —— Server 返回 100MB，进程仍要吃下 |
| 2 | **JSON-RPC 单行消息无上限** | `StdioMCPClient._request` | 中 —— 需要协议层改造 |
| 3 | **响应侧 str→bytes 重复分配** | 序列化 | 低 —— 1MiB 量级约 2× 瞬时峰值 |
| 4 | **无速率限制** | Router | 低 —— 高频大响应的累积压力 |
| 5 | **HTTP 客户端超时的"结果未知"未建模** | 代理/网关 | 中 —— 不在本 Router 控制范围 |
| 6 | **客户端可能忽略 413 仍重放** | 客户端契约 | 中 —— 已在 `detail` 与 `executed` 提示，但无法强制 |
| 7 | 无 Tool 级细粒度权限 | 架构 | 承接 T2-C-04D §13，本轮按禁止项未做 |

### 关于第 6 项（值得强调）

我们能做的是**把语义表达清楚**：`executed:true` + `do not retry` + 413。
但 HTTP 协议本身**不能阻止**客户端重放。
如果某个 Tool 是非幂等的（如写文件、删文件），客户端错误重放的后果由客户端负责。

**进一步加强需要**：幂等键（idempotency key）机制 —— 属架构演进，本轮不做。

---

## 12. Git 与生产数据保护证据

| 项 | 值 |
|---|---|
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | main |
| stash | 0 |
| `models.json` SHA | `bb99897d…` 未变 |
| `providers.json` SHA | `0208c5fe…` 未变 |
| `.env` SHA | `122e1bb6…` 未变 |
| 生产 `ops/` | 不存在 |
| 测试 root | `~/.hermes/cache/scratch/pytest-of-*`（隔离） |

未执行 commit / push / reset / clean / stash / checkout / restore。
未修改生产 `~/.factory`，未覆盖 Codex 文件，未删除其他 Agent 修改，未改版本号。

---

## 13. 回归结果

```
MCP 响应限制专项        15 passed   ← 本轮新增
MCP 写 API              41 passed
MCP 读 API              24 passed
MCP Session Manager     29 passed
MCP 集成                32 passed
Plugin Kernel           52 passed
六项合计               193 passed
全量 scripts/          963 passed / 0 failed  (139.52s)
                      └─ T2-C-04D 后基线 939 + 本次 15 + 并行改动 9
```

---

## 14. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 确定序列化方式与真实结构 | ✅ `{content:[str], isError}` |
| 限制实际序列化字节数 | ✅ 唯一序列化点 |
| 初始上限 1 MiB | ✅ 并给出依据 |
| 超限不完整返回 | ✅ ~430 字节 |
| 不重复复制大对象 | ✅ 单次序列化 + `del` |
| 不伪装成功 | ✅ 413 |
| 不静默截断 JSON | ✅ 二态，无中间态 |
| 不自动重试 | ✅ |
| 不因 HTTP 超限再次执行 | ✅ `counter` 验证 |
| 区分失败与超限 | ✅ `executed` + code |
| 已执行但超限明确语义 | ✅ |
| 不把完整响应写审计 | ✅ |
| 保留参数脱敏 | ✅ |
| 如实说明内存风险 | ✅ §3 |
| 不做流式 | ✅ |
| 12 项测试 | ✅ |
| 官方 Server 回归 | ✅ |
| 不改 Codex 文件 | ✅ |
| 不改版本号 | ✅ |
| 全量通过 | ✅ 963 passed |

---

## 15. 给 Codex 的说明

本轮的改动**完全局限在 `apps/api/mcp_write.py`**，不影响你正在处理的文件：

- 新增常量 `MAX_RESPONSE_BYTES`（导出可选）
- 新增内部函数 `_encode_body()` / `_request_id()`
- `call_mcp_tool()` 的成功分支增加大小判定

**唯一需要你注意的**：`_request_id()` 调用 `security.current_request_id()`。
若你调整该函数签名或移除它，这里会退回到空字符串（有 `try/except` 兜底），
不会抛错，但 `request_id` 字段会为空。
