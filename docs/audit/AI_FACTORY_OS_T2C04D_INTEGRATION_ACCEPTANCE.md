# AI Factory OS — T2-C-04D-I 统一 API 集成、审计并发修复与生产验收

日期：2026-11-22

仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`

任务：在 Plugin Read/Write API、MCP Read/Write API 已交付的基础上，完成统一
FastAPI App 的真实集成验收，并修复 AuditStore 并发写入阻断。

最终结论：**ACCEPTED**

---

## 0. 结论先行

本轮完成了以下事实性交付：

1. 统一 `apps/api/main.py::_build_app()` 已装配 Plugin、MCP 读/写路由；所有业务
   路由共享同一 App、同一 `ApiConfig`、同一 Bearer 认证、同一 Principal、同一
   `authorize()` 和同一权威 AuditStore。
2. Plugin 读/写路由在物理上仍是同一个 `apps/api/plugins.py::plugin_router`，不是
   两个独立 Router 对象；其 8 条读/写路由已全部装配。MCP Read/Write 为两个独立
   Router，已分别装配。功能上没有缺失入口，这一点在报告中明确记录。
3. 找到并修复 AuditStore 的真实并发根因：多个 `AuditStore` 实例各自执行无锁的
   `load → seal → append → 固定 tmp 文件 → os.replace`，且写 I/O 失败可能被默认
   fail-safe 吞掉。修复后使用进程内 per-file `RLock`、POSIX `flock`、唯一临时文件、
   `flush + fsync + os.replace`，并让 HTTP 权威审计使用 `strict=True`。
4. 真实 Uvicorn 验证通过：10 并发 Plugin 写、10 并发 MCP start/call/stop、Plugin +
   MCP 混合并发、同一 Plugin 重复启停、MCP 子进程清理、Root A/B 隔离、第二进程
   startup lock 均通过。
5. 全量 `scripts/` 回归：**973 passed, 11 warnings in 144.62s**。
6. 真实生产根 `~/.factory` 在测试前后 mtime、大小、文件数、审计文件哈希均无变化。

本报告不声称解决以下非本轮范围：多进程 MCP、Redis/数据库、MCP Runtime Daemon、
P-088、Web UI 认证桥接、SSE/WebSocket、Plugin 删除 API、Plugin 市场、Agent/Skill API。

---

## 1. 修改文件清单

| 文件 | 变更性质 | 本轮内容 |
|---|---|---|
| `src/ai_factory_os/services/governance/audit/audit_store.py` | 修改 | per-file 进程锁 + POSIX `flock`、唯一临时文件、`flush/fsync`、`strict` 传播 |
| `apps/api/security.py` | 既有未提交文件上修改 | 权威 HTTP 请求审计改为 `append(..., strict=True)`；审计失败继续返回 500，不伪装成功 |
| `apps/api/main.py` | 既有未提交文件上修改 | `ApiInstanceLock`、lifespan 中统一 MCP shutdown、`uvicorn.run(..., workers=1)`；保留并验证统一 Router 装配 |
| `apps/cli/main.py` | 既有未提交文件上修改 | `factory start --serve` 与 `factory serve` 显式 `workers=1`，不改变其他 root 语义 |
| `scripts/test_api_integration_acceptance.py` | 新增 | 真实 Uvicorn HTTP 集成、并发、审计、Root 隔离、进程清理、单进程保护测试 |
| `docs/audit/AI_FACTORY_OS_T2C04D_INTEGRATION_ACCEPTANCE.md` | 新增 | 本报告 |

未修改 Hermes 负责的 MCP 文件：

- `apps/api/mcp_write.py`
- `scripts/test_mcp_write_api.py`
- `src/ai_factory_os/infrastructure/plugins/mcp_session_manager.py`
- `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py`

上述文件在 Git 中仍是并行工作区原有的 modified/untracked 状态；本轮没有写入它们。

---

## 2. 统一 API 主入口与真实调用链

### 2.1 启动链

```text
factory serve / factory start --serve / python -m apps.api.main --root ...
  -> apps.api.main.create_app(root=..., auth_file=...)
  -> load_api_config(root, ...)
       -> 校验 root，禁止回退到 ~/.factory
       -> 读取显式 auth file / FACTORY_API_TOKEN / <root>/api/auth.json
       -> 无认证配置时 fail-closed 抛 ApiConfigError
  -> _build_app(config)
       -> FastAPI(..., lifespan=_app_lifespan)
       -> install_security(app, config)
       -> 逐个装配 public/protected/plugin/MCP_READ/MCP_WRITE routes
```

### 2.2 请求链

```text
HTTP request
  -> security_middleware
       -> request_id / trace_id
       -> authenticate_header()（Bearer，恒定时间摘要比较）
       -> Principal
       -> authorize(principal, method, path)
       -> 业务 Router
            -> Plugin Kernel / MCP Session Manager / 既有 Application Service
       -> HttpAuditor.write(..., strict=True)
       -> <root>/audit/audit_events.json
```

### 2.3 Router 装配实测

当前 `create_app(root=...)` 生成的 App 共 60 条路由，其中 53 条为 `/api/*` 路由。
未发现重复的 `(HTTP method, path)`。

| 能力 | HTTP 路由 | 装配事实 |
|---|---|---|
| Plugin Read | `GET /api/v1/plugins`、`GET /api/v1/plugins/{id}`、`GET .../status`、`GET .../health`、`POST /api/v1/plugins/resolve` | 来自 `apps/api/plugins.py::plugin_router` |
| Plugin Write | `POST /api/v1/plugins`、`POST .../{id}/enable`、`POST .../{id}/disable` | 同上；Plugin 读写物理上属于同一个 Router 对象 |
| MCP Read | `GET /api/v1/mcp/servers`、`GET .../{id}`、`GET .../{id}/status`、`GET .../{id}/tools` | `apps/api/mcp_read.py::MCP_READ_ROUTER` |
| MCP Write | `POST .../{id}/start`、`POST .../{id}/stop`、`POST .../{id}/tools/{tool}/call` | `apps/api/mcp_write.py::MCP_WRITE_ROUTER` |
| Health | `GET /api/health` | 唯一匿名业务探活口，仅返回 `{"ok": true, "service": "factory-api"}` |

装配核验结果：

- 所有业务路由都挂在同一个 FastAPI 实例上；
- 所有业务路由通过同一个 `ApiConfig` 取得 root；
- 所有业务路由依赖 `require_principal_for_route`，OpenAPI 可见 Bearer 要求；
- Plugin/MCP Router 内部未建立第二套认证或第二套 AuditStore；
- MCP Router 的管理/调用二级 scope 校验保留；
- 未发现旁路认证、旁路审计或重复注册。

说明：T2-C-04C 将 Plugin 读/写放在同一个 `plugin_router` 中。它仍是单一权威
Router 装配单元，不是第二套 Registry 或第二套业务实现。若后续要求物理上拆成两个
Router，应作为装配重构任务处理，不能在本轮未经要求重写已验证入口。

---

## 3. 数据根与单进程启动保护

### 3.1 App 实例级 root

`_root()` 从 `current_api_config().root` 取值，不再使用模块级可被请求任意修改的
全局 `_ROOT`。`create_app(root=...)` 必须显式传入 root；缺失或无效 root 时：

- `load_api_config()` 抛 `ApiConfigError`；
- 不静默回退到 `~/.factory`；
- 服务不启动。

### 3.2 per-root 单进程锁

`ApiInstanceLock` 在 App lifespan 启动阶段获取：

```text
<root>/api/server.lock
  fcntl.flock(fd, LOCK_EX | LOCK_NB)
  写入 owner PID + fsync
```

同一 root 的第二个 API 进程无法获得锁，lifespan 启动失败。实测第二条进程返回码
`3`，错误包含：

```text
another Factory API process already owns this data root
```

该锁在 app shutdown 最后释放，避免清理 MCP 子进程时已有第二个进程接入同一 root。

### 3.3 MCP lifespan shutdown

App lifespan 的 finally 段执行：

```python
get_manager(config.root).shutdown()
```

该调用关闭当前 root 管理的全部 MCP Server，并等待子进程退出。shutdown 异常会记录
exception 日志，不会静默隐藏；随后释放 root 锁。实测 MCP 子进程 PID 在 shutdown
后 `alive=false`，匹配脚本进程数 `0`。

### 3.4 CLI 行为一致性

`factory serve` 与 `factory start --serve` 均通过 `_create_api_application(ctx)` 使用
同一个显式 `ctx.root`，并在 `uvicorn.run()` 中显式传入 `workers=1`。单进程限制不只
写在文档里，而是由 per-root file lock 在运行时强制执行。

---

## 4. AuditStore 并发问题根因

### 4.1 旧行为

修复前的 `AuditStore.append()` 是未加锁的读-改-写：

```text
load()
  -> 读取现有事件
  -> seal(previous_event_hash)
  -> append 到内存列表
  -> 写入固定路径 audit_events.json.tmp
  -> os.replace()
```

HTTP 请求审计、Plugin Kernel 审计和 MCP 审计会各自构造独立的 `AuditStore` 对象。
`apps/api/security.py` 里的 `_audit_lock` 只覆盖 HTTP 审计写入，不能覆盖同一请求期
间 Plugin Kernel 或 MCP Adapter 的其他 AuditStore 写入。因此：

- 两个请求可能同时读取同一旧事件列表；
- 后写者覆盖先写者；
- 固定 `.tmp` 路径可能被多个写入者互相覆盖；
- `save()` 的默认 fail-safe 会吞掉部分 I/O 异常；
- 后续 HTTP 权威审计确认失败时，请求返回 `500 request audit unavailable`，但此前的
  审计事件可能已经静默丢失。

这不是“锁获取失败被误报为审计不可用”；真实根因是跨 AuditStore 实例的临界区未
串行化，以及写失败可能不向上传播。

对照旧算法的并发复现结果曾为：50 个线程各调用一次独立 `AuditStore.append()`，
最终仅 2/50 条事件落盘，且没有异常抛出。这直接说明问题不是可用性阈值，而是数据
完整性缺陷。

### 4.2 修复

`audit_store.py` 现在对每个审计文件使用：

1. 进程内 per-file `threading.RLock`，按解析后的文件路径共享；
2. POSIX 上额外的 sibling `.lock` 文件 `fcntl.flock(LOCK_EX)`，覆盖跨 CLI/API 进程；
3. 锁覆盖完整 `load → seal → append → save` 临界区；
4. 使用 `tempfile.mkstemp()` 生成唯一临时文件，避免固定 `.tmp` 竞争；
5. `flush()` + `os.fsync()` 后再 `os.replace()`；
6. 锁获取失败抛 `AuditLockError`；`strict=True` 时 I/O 与锁错误向上传播；
7. 默认 `strict=False` 保留既有非权威调用方的 fail-safe 兼容语义；HTTP 权威请求
   审计明确使用 `strict=True`，不再静默吞掉落盘失败。

HTTP 审计写入后还会按 `audit_id` 回读确认；确认失败则返回
`500 request audit unavailable`，并在服务日志记录审计异常，不伪装业务成功。

### 4.3 边界

AuditStore 仍是 JSON 全量读写实现，单次 append 是 O(n)，本轮没有数据库或 Redis 化。
HTTP 权威路径是严格模式；Kernel/MCP 内部非权威审计调用仍保留既有 best-effort
兼容语义。这是明确的架构边界，不应被误读为“全系统所有审计都已强制事务化”。

---

## 5. 真实 Uvicorn 并发结果

以下数据来自真实 Uvicorn 子进程 + 真实 HTTP 请求，不使用 `TestClient` 代替。

### 5.1 Plugin 并发

| 操作 | 请求数 | 状态码 | 平均 | p95 | 最大 | `request audit unavailable` |
|---|---:|---|---:|---:|---:|---:|
| 并发注册 | 10 | 10 × 201 | 88.76 ms | 136.16 ms | 139.51 ms | 0 |
| 并发启用 | 10 | 10 × 200 | 80.23 ms | 128.55 ms | 132.29 ms | 0 |

审计结果：

```text
total=40
unique audit_id=40
HTTP plugin.register=10
HTTP plugin.enable=10
Kernel plugin.plugin_registered=10
Kernel plugin.plugin_status_changed=10
chain_ok=true
```

### 5.2 MCP 并发

| 操作 | 请求数 | 状态码 | 平均 | p95 | 最大 | `request audit unavailable` |
|---|---:|---|---:|---:|---:|---:|
| 并发 start | 10 | 10 × 200 | 87.68 ms | 93.10 ms | 93.77 ms | 0 |
| 并发 call | 10 | 10 × 200 | 94.77 ms | 159.48 ms | 164.00 ms | 0 |
| 并发 stop | 10 | 10 × 200 | 125.15 ms | 133.37 ms | 133.91 ms | 0 |

审计结果：

```text
total=77
unique audit_id=77
HTTP mcp.manage=21
HTTP mcp.tool.call=10
Kernel plugin.mcp_tool_called=20
chain_ok=true
```

每次 Tool 调用会出现两条 Kernel 层 `plugin.mcp_tool_called`：一条来自 MCPAdapter
执行审计，一条来自 Router/Kernel 的 principal/action 审计；另有独立 HTTP
`mcp.tool.call` 请求审计。两层不是同一事件的重复写入，而是执行事实与 HTTP 行为事实
的分离。按 action 聚合时应按 source/metadata 区分。

MCP 进程清理：

```text
pid_alive_after_shutdown=false
matching_mcp_processes_after_shutdown=0
```

### 5.3 Plugin + MCP 混合并发

20 个并发写请求（10 个 Plugin 注册 + 10 个 MCP Tool 调用）：

```text
status=10×201 + 10×200
avg=196.06 ms
p95=269.03 ms
max=270.98 ms
audit_unavailable=0
audit_total=57
unique_audit_id=57
chain_ok=true
```

### 5.4 同一 Plugin 重复启停

同一 Plugin 进行 3 轮：

- 每轮 10 个并发 enable；
- 每轮 10 个并发 disable；
- 每轮均全部 200；
- enable 每轮恰好 1 个 `changed=true`、9 个 `idempotent=true`；
- disable 每轮恰好 1 个 `changed=true`、9 个 `idempotent=true`；
- 状态读取与 Kernel 真实状态一致：`ENABLED` / `DISABLED`；
- HTTP 审计中 `plugin.enable=30`、`plugin.disable=30`；
- 全部 audit_id 唯一，hash chain `ok=true`。

### 5.5 AuditStore 并发/CROSS-PROCESS 回归

- 50 个线程各用独立 AuditStore 写同一文件：50/50 落盘，50 个唯一 audit_id，
  `verify().ok=true`；
- 4 个独立子进程各写 10 条：40/40 落盘，40 个唯一 audit_id，`verify().ok=true`。

### 5.6 非幂等 Tool 不自动重试

MCP 写路径调用 `invoke_tool()` 一次；没有自动重试循环。响应超过 1 MiB 时仍返回
`executed=true`、`execution_status=completed`，避免客户端把“响应过大”误判为“未执行”
并错误重放非幂等工具。

---

## 6. 统一权限矩阵

| Principal scope | Plugin 读 | Plugin 注册/启停 | MCP start/stop | MCP Tool call | 说明 |
|---|---:|---:|---:|---:|---|
| 无 Token | 401 | 401 | 401 | 401 | 认证失败审计 `http.authenticate` |
| 错误 Token | 401 | 401 | 401 | 401 | 恒定时间摘要比较，不泄露 token |
| `api:read` | 403 | 403 | 403 | 403 | 只放行通用非 Plugin GET；不自动获得 Plugin 读或 MCP 管理权 |
| `api:write` | 通用写语义 | 403 | 403 | 403 | 不自动获得 Plugin/MCP 管理权限 |
| `plugin:read` | 允许 | 403 | 403 | 403 | 只能读 Plugin 元数据/状态/health/resolve |
| `plugin:manage` | 需另具 `plugin:read` | 允许 | 403 | 403 | 只管理 Plugin；写权限不隐式授予读权限或 MCP 权限 |
| `plugin:admin` | 预留 | 本轮未开放 | 403 | 403 | 无删除/不可逆管理 API |
| `mcp:manage` | 403 | 403 | 允许 | 403 | 只 start/stop，不自动获得 Tool 调用权限 |
| `mcp:call` | 403 | 403 | 403 | 允许 | 只能调用已授权 Tool |

实测负向用例：

- 无 Token → 401；
- 错误 Token → 401；
- `api:read` 写 Plugin → 403；
- `plugin:read` 写 Plugin → 403；
- `api:write` 写 Plugin/MCP → 403；
- `plugin:manage` 管理 MCP → 403；
- `mcp:manage` 注册 Plugin / 调用 Tool → 403；
- `mcp:call` 管理 MCP → 403；
- `plugin:manage` 调用 Tool → 403。

授权拒绝均产生 `http.authorize`、`decision=deny` 审计；认证失败产生
`http.authenticate`、`decision=deny` 审计。测试核验响应与审计文件没有测试 Token、Secret、
manifest/server 脚本绝对路径；服务 stdio 没有测试 Token/Secret。启动横幅仍按既有行为显示
操作者指定的 data root（部署信息，不是 manifest/私钥路径）；MCP 详情接口不返回原始
command/args。

当前 MCP 只读路由沿用通用 `api:read`，没有单独的 `mcp:read` scope；本轮未改动该既有
契约。Plugin 读则使用独立的 `plugin:read`，避免 `api:read` 自动获得插件清单可见性。

---

## 7. 请求审计设计

每个受保护请求的权威事件写入 `<root>/audit/audit_events.json`，字段包括：

- `trace_id` / `request_id`；
- `principal_id` / `actor_id`；
- HTTP method；
- resource/path；
- action；
- decision（allow/deny）；
- result / HTTP status；
- duration_ms；
- timestamp（AuditEvent 自带）；
- failure reason（必要时）；
- Plugin 相关 `plugin_id`（不写 manifest 路径）；
- MCP Tool 参数只写 `arg_keys`、`arg_bytes`、`arg_sha256_16`，不写原始值。

结果语义：

| 情况 | HTTP 结果 | 审计 |
|---|---|---|
| 认证失败 | 401 | `http.authenticate`, deny，记录安全事件 |
| 授权拒绝 | 403 | `http.authorize`, deny，记录安全事件 |
| 业务失败 | 原始业务 4xx/5xx | 请求审计 result=failed，不改变业务错误码 |
| 业务成功但审计落盘失败 | 500 `request audit unavailable` | 记录 logger exception，不伪装成功 |
| 审计失败发生在认证/授权拒绝路径 | 保持 401/403 安全拒绝 | 审计异常记录日志，不升级为成功响应 |
| 未配置认证配置 | 启动失败，或 import-time app 对业务请求 fail-closed | 不默认放行 |

HTTP、Plugin Kernel、MCP 的审计层级保留各自 source/action 语义，没有把 AuditStore 与
EventStore 合并，也没有在本轮建立第二套审计存储。

---

## 8. Root A/B 隔离与真实进程证据

使用两个独立临时 root，各自创建 auth、Plugin Manifest、MCP Plugin：

```text
root A: only.a + mcp.a
root B: only.b + mcp.b
```

实测结果：

```text
register_statuses=[201, 201]
A 可见 Plugin 中不含 only.b
B 可见 Plugin 中不含 only.a
A 启动 B 的 MCP Server -> 404
A 调用 B 的 Tool          -> 404
A enable 自己的 Plugin    -> 200
B registry sha256 before = 5827b0fc...
B registry sha256 after  = 5827b0fc...
root_b_registry_unchanged=true
MCP PIDs during app life=[8, 9]，均 alive=true
shutdown 后 alive=[false, false]
matching_mcp_processes_after_shutdown=0
两个 root 均生成自己的 audit/audit_events.json
```

此外，同一 root 启动第二个 Uvicorn API 进程被 per-root lock 拒绝，返回码 `3`，没有
形成两个进程共同写同一 root 的状态。

---

## 9. Hermes 响应限制集成

Hermes 的 T2-C-04D-M-F 响应限制已由统一 App 的 `MCP_WRITE_ROUTER` 生效：

- `MAX_RESPONSE_BYTES = 1 MiB`；
- Tool 已成功执行但响应超限时返回 HTTP 413；
- 响应包含 `error=response_too_large`、`code=MCP_RESPONSE_TOO_LARGE`、
  `executed=true`、`execution_status=completed`、`response_limited=true`；
- 实测响应体小于 4096 字节，不把 1 MiB 大结果返回给客户端；
- 审计记录 `plugin.mcp_tool_called`，metadata state=`response_too_large`；
- 未修改 Hermes 的 Router/Session Manager/Adapter 文件。

该限制只作用于 HTTP 响应体，不代表 MCP Runtime 内存峰值或协议层消息大小已解决；后者
仍是后续架构工作。

---

## 10. 测试结果

### 10.1 专项集成

```text
HOME=/tmp/t2c04di-home npm_config_cache=/tmp/t2c04di-npm-cache \
  .venv/bin/python -m pytest -q scripts/test_api_integration_acceptance.py

10 passed in 8.85s
```

覆盖：

1. 50 线程 AuditStore 追加；
2. 4 进程 × 10 条 AuditStore 追加；
3. 10 并发 Plugin 注册/启用；
4. 同一 Plugin 3 轮并发启停；
5. 10 并发 MCP start/call/stop；
6. Plugin + MCP 混合 20 并发；
7. Hermes 1 MiB 响应限制；
8. 认证/授权矩阵与 token/path 泄漏检查；
9. Root A/B 隔离与真实 MCP 进程清理；
10. 第二 Uvicorn 进程 startup lock 拒绝。

### 10.2 API/Plugin/MCP 相关回归

```text
.venv/bin/python -m pytest -q \
  scripts/test_api_integration_acceptance.py \
  scripts/test_api_security.py \
  scripts/test_plugin_api.py \
  scripts/test_plugin_write_api.py \
  scripts/test_mcp_read_api.py \
  scripts/test_mcp_write_api.py \
  scripts/test_mcp_response_limit.py

169 passed, 2 warnings in 27.13s
```

两条 warning 分别为既有 Starlette TestClient 弃用提示和未注册 `slow` marker，不影响
本轮功能验收。

### 10.3 全量 scripts 回归

在隔离 HOME 与可写 npm cache 下：

```text
HOME=/tmp/t2c04di-home npm_config_cache=/tmp/t2c04di-npm-cache \
  .venv/bin/python -m pytest -q scripts

973 passed, 11 warnings in 144.62s (0:02:24)
```

环境说明：

- 容器真实 home 对 npm cache 和部分 smoke 测试写入路径只读；
- 直接使用真实 HOME 时，6 个 `smoke_chain_links` 测试因写入真实 home 下的备份/SQLite
  路径失败；这 6 个测试在可写临时 HOME 下全部通过，属于测试环境隔离问题，不是产品回归；
- 官方 filesystem MCP 相关测试若没有可写 `npm_config_cache` 会报 `EROFS`；使用
  `/tmp/t2c04di-npm-cache` 后通过；
- 为保持 npx 路径预期，隔离 HOME 下提供指回真实 Node 安装的 npx symlink；未改变产品代码。

---

## 11. 生产数据保护证据

全量测试使用 `/tmp` root，且 `HOME=/tmp/t2c04di-home`。真实生产根快照：

```text
prod_before=1795342390 4096 156
prod_after =1795342390 4096 156
prod_audit_before=absent
prod_audit_after =absent
```

三项分别为 mtime、目录 size、深度 2 文件数；前后完全一致。测试没有创建、修改或读取
生产 `~/.factory` 数据，也没有在生产 root 执行 Plugin/MCP 写操作。

---

## 12. 未解决问题与边界

以下问题不是本轮阻断项，但必须保留在事实面：

1. **多进程 API/MCP 仍不支持。** 当前通过 per-root file lock 拒绝同一 root 的第二个
   API 进程，并显式 `workers=1`；没有实现 Runtime Daemon、Redis 或跨进程 Session Store。
2. **AuditStore 仍是 JSON 全量读写。** 并发正确性已修复，但吞吐量与超大审计文件性能
   仍是后续可架构化事项。
3. **非权威 AuditStore 调用仍保留 fail-safe 默认。** HTTP 权威审计使用 `strict=True`；
   Kernel/MCP 内部 best-effort 审计若失败仍可能仅按既有兼容语义处理。若要全系统
   强制审计事务化，需要单独治理各调用方，不能在本轮用一刀切改动掩盖。
4. **MCP 响应限制只封顶 HTTP 响应体。** 1 MiB 之外，MCP Runtime 读取单条大消息的
   内存峰值、Server 侧资源消耗尚未解决。
5. **Tool 调用按 action 聚合会看到两条 Kernel 审计。** 一条是执行事实，一条是
   principal/action 事实；需要用 source/metadata 区分。当前未合并，避免把
   AuditStore 与 EventStore 强行统一。
6. **Plugin 读/写物理上共用一个 Router。** 这是现有实现，不影响能力；若要做四 Router
   物理拆分，应另立装配重构任务。
7. **跨进程审计锁依赖 POSIX `fcntl`。** 当前 Linux 验收通过；无 `fcntl` 的平台只剩
   进程内线程锁，跨进程审计串行化未在本轮验收。

---

## 13. Git 与工作区保护

本轮开始前记录：

```text
HEAD=1b436056e66709e79b815dfd77812e418f4674f8
branch=main
stash=0
dirty/untracked=342（交接记录；接管复核时为 345，差异来自本任务新增测试文件）
```

最终状态在写入本报告后复核：

- 未 commit；
- 未 push；
- 未 reset / clean / stash / checkout / restore；
- 未修改版本号；
- 未删除无关文件；
- 未覆盖 Hermes 的 MCP Router、Session Manager、Adapter 或专项测试；
- 未修改生产 `~/.factory`；
- 所有写测试使用独立 `/tmp` root。

最终 Git 快照：

```text
HEAD=1b436056e66709e79b815dfd77812e418f4674f8
branch=main
stash=0
dirty/untracked=346
```

Git 目标文件状态：

```text
 M apps/api/main.py
 M apps/cli/main.py
 M src/ai_factory_os/services/governance/audit/audit_store.py
?? apps/api/security.py
?? scripts/test_api_integration_acceptance.py
?? docs/audit/AI_FACTORY_OS_T2C04D_INTEGRATION_ACCEPTANCE.md
```

其中 `apps/api/main.py`、`apps/cli/main.py` 和 `apps/api/security.py` 包含此前任务
留下的并行未提交内容；本报告只声明本轮新增/修改的职责范围，不把整个文件历史都归因于
本轮。

---

## 14. 逐项对照验收要求

| 要求 | 证据 | 结果 |
|---|---|---|
| 四个 Router 装配到同一 App | 60 路由、8 Plugin、7 MCP、0 重复 method+path | PASS |
| 同一 App Root/Auth/Principal/Authorization/AuditStore | 统一 middleware + `ApiConfig` + OpenAPI Bearer | PASS |
| 无旁路认证/审计 | 业务 routes 均依赖 principal；HTTP 审计 strict | PASS |
| MCP lifespan shutdown 等待子进程退出 | PID alive=false、进程数 0 | PASS |
| 单进程限制实际启动保护 | 第二 Uvicorn rc=3，per-root lock | PASS |
| AuditStore 并发根因 | 独立实例无锁 RMW + 固定 tmp + fail-safe 吞异常 | PASS |
| 并发审计完整性 | 50 线程 50/50；4 进程 40/40；chain ok | PASS |
| 10 Plugin 并发写 | 10×201 + 10×200，0 audit unavailable | PASS |
| 10 MCP start/call/stop 并发 | 30×200，0 audit unavailable | PASS |
| Plugin/MCP 混合并发 | 20 请求全部成功，审计 57 唯一 | PASS |
| 同一 Plugin 重复启停 | 3 轮 ×10 enable/disable，幂等与状态正确 | PASS |
| 权限隔离矩阵 | 9 个负向用例 401/403，按 scope 放行 | PASS |
| 审计失败不伪装成功 | strict 落盘失败 → 500 + logger exception | PASS |
| Root A/B 隔离 | id 不可见、404、registry hash 不变 | PASS |
| 无生产数据修改 | mtime/size/file count/audit hash 不变 | PASS |
| Hermes 响应限制集成 | 413 + executed=true + 审计 state | PASS |
| 全量回归 | 973 passed | PASS |

---

## 15. 最终结论

**ACCEPTED**

统一 API 的 Router 装配、认证、授权、请求审计、Root 隔离、MCP 生命周期和单进程启动
保护均通过真实 Uvicorn HTTP 验证；AuditStore 并发写入的丢失/覆盖问题已修复，HTTP
权威审计不再静默吞掉落盘失败；全量 `scripts/` 回归 973 项通过，生产 `~/.factory`
无变化。

下一轮若继续推进，应优先处理：多进程 MCP Runtime/Daemon、全量非权威审计调用方的
strict 化治理、以及 HTTP 以外的 MCP Runtime 内存上限；这些均不属于本轮已完成范围。
