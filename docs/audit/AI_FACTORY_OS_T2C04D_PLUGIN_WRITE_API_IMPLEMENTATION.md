# AI Factory OS — T2-C-04D-P Plugin 受控写 HTTP API 实施报告

> 日期：2026-11-22 · 版本 v1.4.0（未修改版本号）
> 仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`
> 性质：**实际实施 + 真实 HTTP 测试**。未修改 Plugin Kernel、MCP Client/Adapter、
> MCP Session Manager、`plugins/mcp/` 或 Hermes 的 MCP Write Router / 专项测试。

## 结论：**ACCEPTED**

Plugin 受控写 HTTP API 已交付注册、启用、禁用三条写路径，并完整复用 T2-C-04A 的
Bearer 认证、Principal、deny-by-default 授权、app 实例级 root 和 HTTP 请求审计。

- 写操作只通过 Plugin Kernel 的公开函数完成，没有直接改写 Registry 文件。
- `plugin:read`、`api:read`、`plugin:admin` 和 `mcp:manage` 均不会隐式获得
  `plugin:manage`。
- 注册只接受当前 root 的 `ops/plugins/manifests/` 下的已校验 metadata-only manifest。
- 注册、启用、禁用都有真实 HTTP 测试、Kernel 状态回读和请求审计。
- Plugin Read API、MCP Read/Write API、Plugin Kernel 和 CLI Plugin 命令回归通过。

本轮未开放注销、删除、retire、配置更新或 Plugin 执行接口。

---

## 1. 实际 HTTP 路由

| 能力 | 方法 | 路径 | 权限 | 成功状态 |
|---|---|---|---|---|
| 注册 Plugin | `POST` | `/api/v1/plugins` | `plugin:manage` | `201` 新建 / `200` 幂等 |
| 启用 Plugin | `POST` | `/api/v1/plugins/{plugin_id}/enable` | `plugin:manage` | `200` |
| 禁用 Plugin | `POST` | `/api/v1/plugins/{plugin_id}/disable` | `plugin:manage` | `200` |

注册请求体：

```json
{"manifest_path": "demo.json"}
```

`manifest_path` 是相对于：

```text
<app-root>/ops/plugins/manifests/
```

的 manifest 文件名或子路径，不是任意绝对路径，也不是内联 manifest。

注册响应包含：

```json
{
  "created": true,
  "idempotent": false,
  "plugin": {"plugin_id": "demo.plugin", "status": "REGISTERED"}
}
```

启用/禁用响应包含 `plugin_id`、`changed`、`idempotent`、`status` 以及脱敏后的
真实 Kernel 记录。重复启用/禁用返回 `changed=false`、`idempotent=true`，但不写 Registry。

已有只读路由保持不变：

- `GET /api/v1/plugins`
- `GET /api/v1/plugins/{plugin_id}`
- `GET /api/v1/plugins/{plugin_id}/status`
- `GET /api/v1/plugins/{plugin_id}/health`
- `POST /api/v1/plugins/resolve`（只解析，不执行）

主入口同时装配 Hermes 导出的：

- `apps.api.mcp_read.MCP_READ_ROUTER`
- `apps.api.mcp_write.MCP_WRITE_ROUTER`

OpenAPI 测试确认 Plugin 三条写路由和 MCP 三条写路由均已真实装配，并声明
`FactoryBearer` security。

## 2. 完整真实调用链

### 注册

```text
HTTP POST /api/v1/plugins
  -> apps.api.security.security_middleware
       -> Bearer 认证 -> Principal
       -> authorization_rule -> plugin:manage / plugin.register / high_risk=true
       -> trace_context(request_id)
  -> apps.api.plugins.plugin_router
       -> require_principal_for_route()
       -> current_api_config().root
       -> apps.api.plugin_manifests.load_manifest(root, manifest_path)
            -> 路径约束 / symlink 检查 / regular-file 检查 / 大小限制
            -> JSON 对象 + 字段 allowlist + 类型与依赖字段校验
       -> 每-root RLock 串行化写操作
       -> K.get_plugin(root, plugin_id)
       -> K.register_plugin(root, ..., configuration={})
       -> K.get_plugin(root, plugin_id) 回读验证
  -> JSON 响应
  -> HttpAuditor.write() -> AuditStore(<root>/audit/audit_events.json)
```

### 启用 / 禁用

```text
HTTP POST /api/v1/plugins/{plugin_id}/enable|disable
  -> security_middleware: Bearer + plugin:manage
  -> apps.api.plugins.plugin_router
       -> per-root RLock
       -> K.get_plugin(root, plugin_id)
       -> enable: type / dependencies 前置检查
       -> K.plugin_status(root, plugin_id, target=ENABLED|DISABLED, actor=principal_id)
       -> K.get_plugin(root, plugin_id) 回读验证目标状态
  -> JSON 响应
  -> HttpAuditor.write()
```

Router 没有包装 CLI subprocess，没有扫描 manifests，没有执行 Plugin，也没有直接
`json.dump` 或修改 `<root>/ops/plugins/plugins.json`。

## 3. Kernel 数据来源与状态转换

| 操作 | Kernel 权威入口 | 说明 |
|---|---|---|
| 注册 | `K.register_plugin(...)` | Kernel 校验 type、检查 ID 冲突、原子 `_save`、写 Kernel 事件 |
| 查询/回读 | `K.get_plugin(...)` | 只读合并视图；不落盘 |
| 启用/禁用 | `K.plugin_status(...)` | Kernel 状态机、历史记录、原子保存、Kernel 事件 |
| 依赖读取 | `K.get_plugin(...)` | HTTP 层在启用前检查依赖存在且为 `ENABLED` |

使用的 Kernel 状态：

```text
DISCOVERED -> REGISTERED -> ENABLED / DISABLED
ENABLED <-> DISABLED
RETIRED 为终止状态
```

HTTP 层不复制状态机，只使用 Kernel 的 `PLUGIN_TYPES` 和 `PL_STATES` 做输入/兼容性检查。

启用前额外执行最小生命周期保护：

- Plugin 必须已注册（否则 `404 plugin_not_found`）；
- type 必须是 Kernel 支持的 type（否则 `409 plugin_type_incompatible`）；
- 所有依赖必须存在且为 `ENABLED`（否则 `409 plugin_dependencies_not_ready`）；
- 无变化时返回幂等结果，不调用 Kernel 写函数；
- 有变化时以 `K.get_plugin()` 回读目标状态，不把“提交成功”当“状态成功”。

禁用只执行生命周期 `-> DISABLED`，不会删除 Registry 记录。

## 4. Principal 与权限 Scope

复用现有 `apps.api.security` 机制，没有第二套 Token、Principal 或权限数据库。

```text
plugin:read   查看 Plugin 元数据、状态、health、resolve
plugin:manage 注册、启用、禁用 Plugin
plugin:admin  预留高风险管理操作；本轮没有开放相应写接口
```

独立 scope 边界：

| Principal 权限 | Plugin 写 | 说明 |
|---|---|---|
| `api:read` | `403` | 通用读取权限不隐含 Plugin 管理 |
| `plugin:read` | `403` | 只读身份不能写 |
| `plugin:manage` | 允许 | 可执行本轮三条写路径 |
| `plugin:admin` | 不隐含 `plugin:manage` | 风险分离；未开放 admin 操作 |
| `mcp:manage` | `403` | MCP 管理不等于 Plugin 管理 |
| 其他任意 scope | `403` | deny-by-default |

MCP 写 API 使用自己的 `mcp:manage` / `mcp:call`，不会继承 `plugin:manage`。
Plugin Read API 仍要求 `plugin:read`；只有 `plugin:manage` 的客户端如需读取状态，
必须额外获得 `plugin:read`。这是刻意的最小权限设计。

认证失败均为 `401`，授权失败均为 `403`。OpenAPI 正确声明 Bearer 认证。

## 5. 注册安全边界

### 路径限制

`apps/api/plugin_manifests.py` 落实以下规则：

- 只接受位于 `<root>/ops/plugins/manifests/` 下的相对路径；
- 拒绝绝对路径、空组件、`.`、`..`、反斜杠、Windows 盘符和 URI；
- 拒绝路径长度超过 1024 字符；
- 对 path 的每个组成部分执行 `lstat`，拒绝 symlink；
- 最终文件使用 `O_NOFOLLOW` 打开；
- 使用 `Path.resolve()` + `is_relative_to()` 再次确认没有逃出 manifest root/app root；
- 拒绝非 regular file；
- 最大 1 MiB，拒绝无效 UTF-8、无效 JSON 和非 object JSON。

### Manifest 内容限制

只允许以下字段：

```text
plugin_id, name, version, type, vendor, description,
capabilities, dependencies, permissions, configuration_schema, configuration
```

未知字段一律拒绝。`plugin_id` 必须匹配受限字符集，`type` 必须属于 Kernel 支持类型。

安全约束：

- `permissions` 中的 `self_elevate` 被拒绝；
- 本轮拒绝任何非空 `configuration`，因此 HTTP 注册不能注入
  `command`、`args`、`env`、token、私有路径或其他运行配置；
- 不执行 manifest 中任何指令，不调用 `execute_plugin`，不启动 Runtime；
- 注册后通过 Kernel 回读并逐字段比对；失败时若记录仍为 `REGISTERED`，尝试
  `K.unregister_plugin()` 回滚，不保留目标 Plugin 的半注册状态；
- 失败原因使用安全错误码，不返回绝对路径、原始 secret 或配置值。

### ID 语义

- 已存在完全相同 manifest：`200`、`created=false`、`idempotent=true`，Registry 不变；
- 已存在同 ID 但内容不同：`409 plugin_already_exists`，不覆盖原记录；
- Kernel 报 ID 冲突：映射为 `409 plugin_already_exists`；
- 注册成功但回读校验失败：`500 plugin_registration_verification_failed` 并尝试回滚。

注意：本轮刻意只支持 metadata-only 注册。没有 `configuration` 入口意味着需要
`command`/`args`/`allowed_dirs` 的 MCP runtime Plugin 不能通过本接口配置运行参数；
这属于安全边界，不是遗漏的 REST 方法。

## 6. 生命周期与副作用状态

| 场景 | 结果 |
|---|---|
| 未注册 Plugin 启用 | `404 plugin_not_found` |
| 已注册 Plugin 启用 | `200`，回读为 `ENABLED` |
| 重复启用 | `200`，`changed=false`，不写 Registry |
| 已启用 Plugin 禁用 | `200`，回读为 `DISABLED` |
| 重复禁用 | `200`，`changed=false`，不写 Registry |
| 依赖不存在/未启用 | `409 plugin_dependencies_not_ready`，状态不变 |
| 非法 type | `409 plugin_type_incompatible`，状态不变 |
| Agent/Skill 写 API | 未开放 |

安全测试将 `K.execute_plugin` 替换为捕获器，确认注册、启用、禁用都不会执行 Plugin。
HTTP 层没有调用 `scan_manifests`、`bootstrap`、Runtime 启动或 MCP Server start。

## 7. 请求审计

每个受保护 HTTP 请求由 T2-C-04A 的 `HttpAuditor` 写入现有权威
`AuditStore(<root>/audit/audit_events.json)`，没有新建第二套 AuditStore/EventStore。

HTTP 写请求的 action：

| 请求 | action |
|---|---|
| 注册成功/幂等/失败 | `plugin.register` |
| 启用成功/幂等/失败 | `plugin.enable` |
| 禁用成功/幂等/失败 | `plugin.disable` |
| 认证失败 | `http.authenticate` |
| 授权拒绝 | `http.authorize` |

实际审计字段包括：

```text
trace_id / request_id, actor_id, http_method, resource, action,
decision, decision_reason, result/status, http_status, timestamp,
permission, high_risk, plugin_id,
created / idempotent / changed / status（按操作）
```

审计语义：

- 缺少/错误 Token：`401`，写 `http.authenticate` 拒绝事件；
- 无 `plugin:manage`：`403`，写 `http.authorize` 拒绝事件，metadata 带所需权限；
- 业务 404/409/422/500：请求已通过认证/授权，审计记 `decision=allow`、
  `status=failed` 和明确 `decision_reason`；
- 审计写入失败或无法回读确认：成功业务响应被替换为
  `500 request audit unavailable`，不会伪装成功；异常写日志，不静默吞掉。

实测隔离 flow 的 HTTP 审计包含 `plugin.register`、`plugin.enable`、`plugin.disable`，
principal 为 `evidence-manager`，权限为 `plugin:manage`，写操作均带真实 `plugin_id`。
Kernel 自身的 Plugin 事件（如 `plugin.plugin_registered`）是独立的领域事件；
本轮没有合并两种存储，也未把 Kernel best-effort 审计说成 HTTP 权威审计。

## 8. 真实 HTTP 测试结果

专项测试：`scripts/test_plugin_write_api.py`

```text
42 passed, 1 warning
```

警告仅为现有 Starlette/TestClient 的 httpx 弃用提示，没有功能失败。

29 项验收映射：

| # | 验收项 | 结果 |
|---|---|---|
| 1 | 无 Token -> 401 | PASS（三条写路由） |
| 2 | 错误 Token -> 401 | PASS（三条写路由） |
| 3 | 只有 `api:read` -> 403 | PASS |
| 4 | 只有 `plugin:read` -> 403 | PASS（注册、启用、禁用） |
| 5 | `plugin:manage` -> 执行 | PASS |
| 6 | 其他 Principal -> 403 | PASS（admin / mcp / unknown scope） |
| 7 | 合法 Manifest 注册成功 | PASS |
| 8 | 重复注册幂等 | PASS（Registry digest/history 不变） |
| 9 | 不存在 Manifest 拒绝 | PASS |
| 10 | 非法 Manifest 拒绝 | PASS（JSON/字段/type） |
| 11 | 路径穿越拒绝 | PASS |
| 12 | 符号链接逃逸拒绝 | PASS |
| 13 | ID 冲突明确结果 | PASS（内容冲突 409） |
| 14 | 注册不启动 Plugin | PASS（execute 捕获器未被调用） |
| 15 | 未注册 Plugin 不能启用 | PASS（404） |
| 16 | 已注册 Plugin 启用成功 | PASS（真实 ENABLED） |
| 17 | 重复启用正确 | PASS（幂等，不写盘） |
| 18 | 禁用成功 | PASS（真实 DISABLED） |
| 19 | 重复禁用正确 | PASS（幂等，不写盘） |
| 20 | 禁用不删除 Registry 数据 | PASS |
| 21 | 状态与 Kernel 一致 | PASS（HTTP 回读） |
| 22 | 每次写操作有审计 | PASS |
| 23 | 授权拒绝有安全审计 | PASS |
| 24 | 审计失败不伪装成功 | PASS（500） |
| 25 | 响应不泄露 Token/Secret/env/路径 | PASS |
| 26 | Root A/B 隔离 | PASS |
| 27 | 原 Plugin Read API 正常 | PASS |
| 28 | 原 MCP Read API 正常 | PASS |
| 29 | CLI Plugin 命令正常 | PASS |

额外覆盖：注册校验失败回滚（含回读为 `None` 时仍删除刚写入的 `REGISTERED` 记录）、
oversized manifest、unknown field、`self_elevate`、
依赖未就绪、非法现有 type、admin-only `/retire` 不向 manage 开放、OpenAPI Bearer，
以及 Plugin/MCP Write Router 在主入口的共同装配。

## 9. 回归与发布守卫

最终组合回归（真实执行）：

```text
scripts/test_plugin_write_api.py                    42 passed
scripts/test_plugin_api.py                          17 passed
scripts/test_api_security.py                        20 passed
scripts/test_plugin_kernel.py                       52 passed
scripts/test_mcp_plugin_integration.py              32 passed
scripts/test_mcp_session_manager.py                 29 passed
scripts/test_mcp_read_api.py                        24 passed
scripts/test_mcp_write_api.py                       41 passed
scripts/smoke_chain_links.py::test_release_chain       PASS
scripts/smoke_chain_links.py::test_traceability        PASS
scripts/smoke_chain_links.py::test_packaging_data      PASS
------------------------------------------------------------
合计                                                 260 passed, 0 failed
```

Python 编译检查通过：

```text
py_compile apps/api/main.py apps/api/security.py apps/api/plugins.py
           apps/api/plugin_manifests.py scripts/test_plugin_write_api.py  PASS
```

## 10. Root 隔离与生产数据保护

所有 Plugin 写测试使用 pytest `tmp_path` / 独立临时 root，显式注入测试 Token，
不会访问生产 `~/.factory`。

Root A/B 测试在各自 root 注册不同 Plugin，并确认 A 看不到 B、B 看不到 A。
API 的 root 来自 `current_api_config().root`，不来自可被请求修改的模块全局变量。

生产目录快照证据（最终组合回归前后）：

```text
prod_before=1795341333 4096 155
prod_after =1795341333 4096 155
prod_audit=absent
```

`mtime`、目录大小和两层文件数完全未变；生产 root 中没有生成审计文件。

独立证据 flow 还确认：

- 无 Token 注册：`401`；
- `plugin:manage` 注册：`201`；
- 相同 manifest 再注册：`200`，Registry digest 不变；
- 启用：`200`，真实状态 `ENABLED`；
- 只有 `plugin:manage` 读取 status：`403`，证明读/写 scope 分离；
- 禁用：`200`，真实状态 `DISABLED`，Registry 记录仍存在。

## 11. CLI 回归

真实 HTTP 注册后，使用隔离 root 运行：

```text
.venv/bin/factory --root <tmp-root> --json plugin list
.venv/bin/factory --root <tmp-root> plugin enable evidence.plugin
.venv/bin/factory --root <tmp-root> plugin status evidence.plugin
.venv/bin/factory --root <tmp-root> plugin disable evidence.plugin
```

四条命令均返回 `0`；最终 Kernel 记录为 `DISABLED`。专项 pytest 也覆盖
`plugin list/enable/status/disable`，确认 HTTP 写 API 没有改变 CLI 的 root 语义或
直接操作 Registry 的行为。

## 12. 修改文件清单

| 文件 | 状态 | 本轮内容 |
|---|---|---|
| `apps/api/plugins.py` | 新增（T2-C-04C 起未跟踪） | 在现有只读 Router 上增加注册、启用、禁用；per-root 写锁、回读验证、幂等与安全错误码 |
| `apps/api/plugin_manifests.py` | 新增 | 受限 manifest 路径解析、symlink/大小/格式/字段校验，metadata-only 注册约束 |
| `apps/api/security.py` | 新增（T2-C-04A 起未跟踪） | 增加 `plugin:manage` / `plugin:admin` / MCP scope 常量；Plugin/MCP 写路由授权规则；安全审计 metadata |
| `apps/api/main.py` | 修改 | 装配 `plugin_router`、`MCP_READ_ROUTER`、`MCP_WRITE_ROUTER`；保留 app 实例级 root 与安全中间件 |
| `scripts/test_plugin_write_api.py` | 新增 | 42 项真实 FastAPI TestClient 专项测试 |
| `docs/audit/AI_FACTORY_OS_T2C04D_PLUGIN_WRITE_API_IMPLEMENTATION.md` | 新增 | 本报告 |

明确未修改：

- `apps/api/mcp_write.py`（Hermes）
- `scripts/test_mcp_write_api.py`（Hermes）
- MCP Session Manager / Adapter / Runtime
- `src/ai_factory_os/infrastructure/plugins/` / Plugin Kernel
- 版本号

## 13. 未完成问题与后续依赖

1. **未开放注销/删除/retire/配置更新 API。** 本轮没有成熟的应用服务与不可逆操作保护，
   不为了 REST 完整性而虚构能力。`plugin:admin` 已预留但本轮没有 admin 路由。
2. **注册为 metadata-only。** 非空 `configuration` 被拒绝，避免 HTTP 注入 command/env/
   secret/私有路径。需要运行参数配置的 Plugin 必须先设计独立的受控配置服务和审计契约。
3. **禁用只执行 Plugin 生命周期。** 对外部 Runtime/MCP Session 的停止联动属于
   Session Manager/生命周期集成范围；本轮严格不修改 Hermes 文件，也不声称禁用会停止
   已存在的外部进程。
4. **Kernel 审计是 best-effort。** HTTP `AuditStore` 是请求级权威审计；两者未合并。
5. **写锁是进程内 per-root RLock。** 当前单 API 进程模型覆盖并发；多进程 API 的跨进程
   互斥需要后续统一文件锁/事务边界，不在本轮扩展。
6. `plugin:manage` 不隐含 `plugin:read`。需要“写后读”的客户端必须显式同时获得两项权限。

## 14. Git 与生产保护证据

任务开始时（续接已完成的局部实施）观察到：

```text
HEAD:       1b436056e66709e79b815dfd77812e418f4674f8
branch:     main
stash:      0
dirty:      341
```

目标的当前状态：

```text
 M apps/api/main.py
?? apps/api/mcp_write.py              # Hermes，未修改
?? apps/api/plugin_manifests.py       # 本轮
?? apps/api/plugins.py                # T2-C-04C 起 / 本轮扩展
?? apps/api/security.py               # T2-C-04A 起 / 本轮扩展 scope
?? docs/audit/AI_FACTORY_OS_T2C04D_PLUGIN_WRITE_API_IMPLEMENTATION.md  # 本报告
?? scripts/test_mcp_write_api.py      # Hermes，未修改
?? scripts/test_plugin_write_api.py   # 本轮
```

报告写入后工作区 dirty/untracked 总数为 `342`（相对开始时多出的 1 项即本报告）；
HEAD、branch 和 stash 数均未变化。

未执行 commit / push / reset / clean / stash / checkout / restore；未修改生产
`~/.factory`；未在生产 root 执行注册、启用或禁用；未修改版本号；未清理无关文件。
其他 Agent 的 MCP 文件和未提交修改保持原状。

**最终判定：ACCEPTED。**
