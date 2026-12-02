# AI Factory OS — T2-C-04A 统一 API 安全与数据根基础实施

> 日期：2026-11-22 · 版本：v1.4.0
> 性质：**实施 + 测试**（不是仅方案/审计）
> 范围：API Gateway 安全、Principal、HTTP 请求审计、`factory serve` / `factory start --serve` 数据根注入，以及对应的真实 HTTP 测试。

## 0. 结论先行

本轮四项任务均已完成并通过隔离测试：

1. **数据根隔离修复**：移除 API 模块全局 `_ROOT`，改为 app 实例级配置；两个启动入口共用显式 root 契约。
2. **统一认证与 Principal**：所有非公开 HTTP 路由默认 Bearer Token 认证；健康检查保持匿名且最小化；缺少认证配置 fail-closed。
3. **服务级授权入口**：统一 `authorize()` 规则，未知写操作要求 `api:write`；认证与授权拒绝均进入安全审计。
4. **统一 HTTP 请求审计**：受保护请求写入现有 `AuditStore`，包含 trace/principal/method/path/action/result/timestamp/失败原因；审计无法确认落盘时不静默成功。

验收测试：`20 passed`（`scripts/test_api_security.py`）；相邻既有契约测试 `111 passed`；发布链 smoke `3 passed`。

最终结论：**ACCEPTED**。

遗留的 UI 认证桥接（浏览器无法直接附加 Bearer Header）不在本轮“不改 UI”范围内，列为下一步依赖；不影响本轮 API、认证、授权、审计与数据根验收。

---

## 1. 修改文件清单

| 文件 | 状态 | 本轮作用 |
|---|---|---|
| `apps/api/security.py` | 新增 | Principal、Bearer 凭证加载/校验、授权规则、请求审计、安全中间件、app 级安全安装 |
| `apps/api/main.py` | 修改（任务开始前已有未提交修改） | 路由迁移到 public/protected router；`create_app()` 显式 root；删除全局 `_ROOT`；app 级配置读取；健康检查最小化 |
| `apps/cli/main.py` | 修改（任务开始前已有大量未提交修改） | `factory serve` / `factory start --serve` 共用显式 root app 工厂；移除 `_ROOT` 赋值与 `FACTORY_ROOT` 假注入；增加 serve 局部 `--root` 别名 |
| `scripts/test_api_security.py` | 新增 | 隔离 root + 测试 Token 的真实 HTTP 安全契约测试 |
| `docs/audit/AI_FACTORY_OS_T2C04A_API_SECURITY_IMPLEMENTATION.md` | 新增 | 本报告 |

未修改：

- `src/ai_factory_os/infrastructure/plugins/`
- `src/ai_factory_os/plugins/mcp/`
- Plugin Kernel
- MCP Client / Adapter / Session Manager
- `factory mcp` CLI
- SkillHub / ClawHub 接入

与 Hermes 的 T2-C-04B 文件集没有交集；未覆盖其修改。

---

## 2. 当前架构与真实调用链

### 2.1 启动链

```
factory serve
  -> apps.cli.main._run_serve
  -> _create_api_application(ctx)
  -> apps.api.main.create_app(root=ctx.root)
  -> security.load_api_config(root, ...)
  -> _build_app(config)
  -> install_security(app, config) + 注册 public/protected routes
  -> uvicorn.run(app)

factory start --serve
  -> 同一 _create_api_application(ctx)
  -> 同一 create_app(root=ctx.root)
  -> uvicorn.run(app)
```

两个入口不再分别维护 root 语义，也不在运行时修改模块全局变量。

### 2.2 请求链

```
HTTP request
  -> security_middleware
  -> request_id (X-Request-ID 或生成)
  -> authenticate_header(Authorization, ApiConfig)
  -> authorize(principal, method, path)
  -> set request.state / contextvars
  -> 业务路由
  -> _root() = current_api_config().root
  -> Application Service / Store
  -> HttpAuditor.write(...)
  -> AuditStore(<root>/audit/audit_events.json)
```

`_root()` 不再读模块全局 `_ROOT`；它从当前 app 实例的不可变 `ApiConfig` 读取 root。路由和服务调用最终都落到显式 root。

---

## 3. 数据根修复

### 3.1 修复内容

1. **删除模块全局 `_ROOT`**
   - 原 `Path.home() / ".factory"` 默认已移除。
   - API 模块导入时创建的兼容 `app` 使用 `unconfigured_api_config()`，没有 root、没有凭证；受保护请求明确失败，不会触碰生产 root。

2. **加入 app 工厂**
   - `apps/api/main.py:660` 的 `create_app(root, auth_file=None, environ=None, require_auth=True)` 显式加载配置并构建独立 FastAPI app。
   - `ApiConfig` 为 frozen dataclass，root 与凭证在 app 生命周期内不可变。

3. **CLI 共用启动工厂**
   - `apps/cli/main.py:5399` 的 `_create_api_application(ctx)` 统一创建 app。
   - `factory serve` 与 `factory start --serve` 都调用它，不再出现 `_api._ROOT = Path(ctx.root)`。
   - 移除 `FACTORY_ROOT` 环境变量假注入；它不是本 API 的 root 注入机制。

4. **支持验收中写的局部 root 形式**
   - `factory serve --root <path>` 与 `factory start --serve --root <path>` 现在可用。
   - 局部 `--root` 只对这两个服务命令生效，覆盖全局 `--root`；其他 CLI 命令的全局 root 语义未改。

5. **缺失/无效 root 明确失败**
   - `create_app(root=None)` -> `ApiConfigError("API data root is required")`。
   - root 指向普通文件 -> `ApiConfigError("API data root must be a directory")`。
   - `python -m apps.api.main` 的 `--root` 改为必填，不再默认 `~/.factory`。

### 3.2 root 隔离结果

- root A 的任务树、审计文件只出现在 root A。
- root B 的 `/api/trees` 返回空列表；请求 root A 的 plan 返回 404，不读取 A 的数据。
- `Path.home()` 在隔离测试中被替换为抛错函数，API 健康检查、读取、写优先级均未访问它。

---

## 4. Authentication / Principal 设计

### 4.1 Principal

`apps/api/security.py:93`：

```python
@dataclass(frozen=True)
class Principal:
    principal_id: str
    permissions: frozenset[str]
```

`has_permission()` 支持显式 scope 与 `*`。

### 4.2 Bearer Token 来源与优先级

`load_api_config()` 的优先级：

1. 显式 `auth_file` 参数；
2. `FACTORY_API_AUTH_FILE`；
3. `FACTORY_API_TOKEN` 单 Principal 环境模式；
4. `<root>/api/auth.json`；
5. 未配置时 fail-closed（`require_auth=True`）。

环境模式：

| 环境变量 | 作用 |
|---|---|
| `FACTORY_API_TOKEN` | Bearer Token，最少 32 字符；只在进程内散列 |
| `FACTORY_API_PRINCIPAL_ID` | Principal ID，必填 |
| `FACTORY_API_PERMISSIONS` | 逗号分隔权限；缺省 `api:read` |
| `FACTORY_API_TOKEN_EXPIRES_AT` | 可选 ISO8601 过期时间 |
| `FACTORY_API_AUTH_FILE` | 可选凭证文件路径 |

文件模式（`<root>/api/auth.json`，版本 1）：

```json
{
  "version": 1,
  "principals": [
    {
      "principal_id": "admin",
      "token_sha256": "<64 hex>",
      "permissions": ["api:read", "tasktree:write"],
      "expires_at": "2026-12-31T00:00:00Z"
    }
  ]
}
```

文件要求：

- 只存 token 的 SHA-256 digest，不存明文；
- 必须是普通文件，拒绝 symlink；
- 权限必须为 `0600` 或更严格；
- 最大 1 MiB；
- principal_id / digest 不得重复。

### 4.3 Token 校验

- 环境 Token 读入后立即计算 SHA-256，不保留明文。
- 比较使用 `hmac.compare_digest`；遍历全部凭证，不提前暴露匹配位置。
- 过期 Token 返回 `401 token_expired`；错误的 scheme、缺失、过短、未知 Token 均返回 401。
- Token 不进入日志、错误 `detail` 或审计 metadata。

### 4.4 公开范围与 fail-closed

公开路径仅：

- `/api/health`：返回固定最小结构 `{"ok": true, "service": "factory-api"}`；
- `/openapi.json`、`/docs`、`/docs/oauth2-redirect`、`/redoc`。

其余所有路径默认受保护，包括未知路径、HTML 页面和未来的 `/api/*` 路由。localhost 不构成认证。

缺少认证配置时：

- 默认 `create_app(...)` 直接抛 `ApiConfigError`，服务不启动；
- 兼容导入的 `app` 无 root/凭证，受保护请求返回 503，不默认放行。

### 4.5 OpenAPI

受保护路由通过 `HTTPBearer(auto_error=False, scheme_name="FactoryBearer")` 声明安全要求。实测：

- `components.securitySchemes.FactoryBearer = {"type": "http", "scheme": "bearer"}`；
- `/api/trees` 的 GET 带 `[{"FactoryBearer": []}]`；
- `/api/health` 无 security。

---

## 5. Authorization 设计

### 5.1 统一入口

认证与授权都在 `security_middleware` 中完成；`require_principal_for_route` 作为 OpenAPI 可见的路由依赖，同时也是防止路由被错误挂到公开 router 的第二道保护。

当前规则（`authorization_rule()`）：

| 请求 | 权限 | action | 高风险 |
|---|---|---|---|
| GET / HEAD | `api:read` | `http.read` | 否 |
| POST `/api/verifications` | `verification:write` | `verification.create` | 是 |
| POST `/api/llm*` | `llm:write` | `llm.manage` | 是 |
| POST `/api/trees/{id}/priority` | `tasktree:write` | `tasktree.priority` | 是 |
| POST `/api/chat` | `chat:write` | `chat.turn` | 是 |
| 其他写方法 | `api:write` | `http.write.unknown` | 是 |

未知写入口采用 deny-by-default，不会因为未来新增路由而自动放行。

### 5.2 Principal 上下文

- 请求级 `request.state.principal`；
- `current_principal()` 暴露当前 Principal，供后续 Application Service 获取 actor；
- `current_api_config()` 暴露当前 app 的不可变配置；
- `current_request_id()` 与治理 trace context 同步；
- `POST /api/verifications` 已把认证 Principal ID 作为 `actor` 传给 `verification_service.create_verification`，不再使用请求体里的 actor 代替身份。

本轮没有重构全部 Service，也没有给所有写入口增加新的业务字段；未明确映射的写操作至少受 `api:write` 和 deny-by-default 保护。

---

## 6. Audit 设计

### 6.1 权威存储

复用现有治理审计：

```
AuditStore(file=<root>/audit/audit_events.json)
event_type = GOVERNANCE_CHECK
source = http_api
policy = http_api_security
```

没有合并或改写 `EventStore`；HTTP 请求审计只写明确的 AuditStore 边界。

### 6.2 每条受保护请求的字段

| 字段 | 来源 |
|---|---|
| trace_id / request_id | `X-Request-ID`（合法时）或服务端生成 |
| principal_id / actor_id | 认证 Principal；匿名认证失败为 `anonymous` |
| actor_type | `user`（已认证）或 `system`（安全拒绝） |
| HTTP method | `http_method` metadata |
| path / resource | `resource` metadata |
| action | `http.read` / 领域 action / `http.authenticate` / `http.authorize` |
| result | `success` / `failed` / `denied` |
| timestamp | `AuditEvent.timestamp` |
| failure reason | `decision_reason` |
| status / 权限 / 风险 | `metadata.http_status`、`permission`、`high_risk` |

### 6.3 失败与拒绝策略

- **认证失败**：401（配置缺失为 503）；尽可能写 `http.authenticate` 安全事件。审计失败时记录 error 日志，不改写 401/503 语义。
- **授权拒绝**：403；写 `http.authorize` 安全事件。审计失败时记录 error 日志，不改写 403 语义。
- **业务失败（4xx/5xx）**：已认证且已授权，审计 `decision=allow`、`status=failed`，保存 HTTP 状态与失败原因；不把业务失败伪装成授权拒绝。
- **成功请求但审计无法确认落盘**：返回 `500 request audit unavailable`，不把“业务已执行、审计未留痕”报告为成功。
- **审计异常**：`LOGGER.exception` 明确输出异常，不静默吞掉。

审计写入采用进程内按文件锁 + `AuditStore.append` + 写后 `get()` 确认。跨进程并发写同一 root 的审计仍未做分布式锁，列为后续依赖。

---

## 7. 测试结果

### 7.1 自动化测试

```text
.venv/bin/python -m pytest -q scripts/test_api_security.py
20 passed
```

相邻既有契约测试：

```text
.venv/bin/python -m pytest -q \
  scripts/test_verification_service.py \
  scripts/test_http_check_and_policy.py \
  scripts/test_llm_management.py
111 passed
```

发布链/留痕 smoke：

```text
.venv/bin/python -m pytest -q \
  scripts/smoke_chain_links.py::test_release_chain \
  scripts/smoke_chain_links.py::test_traceability \
  scripts/smoke_chain_links.py::test_packaging_data
3 passed
```

编译与 diff 检查：

```text
.venv/bin/python -m py_compile apps/api/main.py apps/api/security.py \
  apps/cli/main.py scripts/test_api_security.py
git diff --check -- apps/api/main.py apps/cli/main.py
# rc=0
```

### 7.2 验收项对照

| # | 验收项 | 结果与证据 |
|---|---|---|
| 1 | 正确 Token 允许访问有权限接口 | 200；`test_authorized_write...` / 实机 root A `/api/trees` 200 |
| 2 | 缺少 Token -> 401 | 实测 401，`WWW-Authenticate: Bearer`，写认证失败审计 |
| 3 | 错误 Token -> 401 | 实测 401，`invalid_bearer_token`，Token 不出现在日志/审计 |
| 4 | 无权限 Principal -> 403 | 读 Token 写 priority -> 403；只有 `verification:write` 的 Principal 读 -> 403 |
| 5 | 有权限 Principal 正常执行 | `tasktree:write` 写 priority -> 200，树文件 priority=P0 |
| 6 | 写操作成功产生请求审计 | 审计 `tasktree.priority` / allow / success / 200，含 trace_id |
| 7 | 授权拒绝有安全审计 | `http.authorize` / deny / 403，含 permission |
| 8 | 认证失败按策略产生记录 | `http.authenticate` / deny / 401，含 authentication_status |
| 9 | trace_id 关联请求和审计 | 响应 `X-Request-ID` 与审计 `trace_id` / metadata.request_id 一致 |
| 10 | `factory serve --root /tmp/root-a` 只读写 root-a | 实机启动 root A；读 200、写 200；root A 生成审计和树文件 |
| 11 | root-b 看不到 root-a 数据 | root B `/api/trees` -> `{"trees": [], "count": 0}`；请求 A 的 plan -> 404 |
| 12 | 不访问/修改 `~/.factory` | `Path.home()` 抛错测试通过；实机前后生产 root mtime/size 不变；生产 audit 文件不存在 |
| 13 | `factory start --serve` 与 `factory serve` root 行为一致 | 两者均通过 `_create_api_application(ctx)`；实机分别用独立 root 启动并访问成功 |
| 14 | 健康检查不泄露 Token/路径/配置 | 固定 `{"ok":true,"service":"factory-api"}`；测试断言无 root、Token、FACTORY_API 字样 |
| 15 | 关闭/重启无遗留测试资源 | TestClient 关闭后重建 app 正常；无 `.tmp` 文件；实机端口全部释放，临时目录清理 |

### 7.3 实机 Uvicorn 证据

使用两个临时 root、明显测试 Token，真实启动进程：

```text
health=200 {"ok":true,"service":"factory-api"}
missing=401 wrong=401 read=200 write=200
root_b_trees={"trees":[],"count":0}
tree_priority=P0
audit_a_rows=4
trace_row=tasktree.priority allow success 200
ports_open=0
```

额外验证局部 `--root`：

```text
.venv/bin/factory serve --root /tmp/.../root-x --port 19085
read=200 body={"trees":[],"count":0} audit=yes
ports_open=0
```

无认证配置时真实启动失败：

```text
serve_rc=2 start_rc=2
API 安全配置无效, 服务未启动: API authentication is not configured;
provide FACTORY_API_TOKEN or <root>/api/auth.json (0600)
ports_open=0
```

---

## 8. 安全负向测试

已覆盖：

- 缺少 Token、错误 Token、过期 Token -> 401；
- 无 `api:read` 的 Principal -> 403；
- 读 Token 尝试高风险写 -> 403；
- 未知写入口使用 `api:write` deny-by-default -> 403；
- 缺少认证配置时拒绝启动；`require_auth=False` 时所有业务请求仍 503；
- 非 0600 凭证文件 -> 配置错误，不启动；
- Token 不进入审计文件、错误响应或测试捕获日志；
- 凭证文件只含 digest，不含明文；
- 显式 `FACTORY_API_TOKEN` 优先于默认 auth 文件；
- 审计路径不可写时：成功业务请求返回 500 `request audit unavailable`，认证拒绝仍返回 401 且记录 error 日志；
- `Path.home()` 抛错时健康检查、读请求、写请求均正常，证明无 home-root 回退。

---

## 9. 生产数据保护证据

1. 所有自动化测试使用 pytest `tmp_path` 或 `/tmp/t2c04a-*`。
2. 实机启动的两个 root 均为 `/tmp/t2c04a-live-*` 下的独立目录；测试结束删除。
3. 测试端口：19081、19082、19085；结束后 `ss` 检查为 0 个监听。
4. 生产 root 前后快照：

```text
prod_root=/home/shenl/.factory mtime=1795338764 size=4096
prod_root=/home/shenl/.factory mtime=1795338764 size=4096
prod_audit=absent
```

5. 未对 `~/.factory` 执行写操作；未修改生产 root 的配置或数据。
6. 未执行 commit / push / reset / clean / stash / checkout / restore。

---

## 10. 未解决问题与下一步依赖

1. **浏览器 UI 认证桥接**
   - 本轮 HTML 页面 `/`、`/chat`、`/status` 也已受保护；带 Bearer 的客户端可正常获得页面，但浏览器地址栏导航无法直接附加 Authorization Header。
   - UI 改造明确不在本轮范围。下一步需要设计安全的浏览器登录/会话机制（Token 注入、短期会话 Cookie 或反向代理认证），不得把 Token 放入 URL 或页面源码。

2. **审计拒绝路径的存储失败**
   - 成功业务请求审计失败会返回 500；认证/授权拒绝时仍返回 401/403，但审计失败以 error 日志暴露。
   - 若需要“安全拒绝也必须持久化后才能返回”，需要更高可用性的审计存储或本地 spool，属于后续治理任务。

3. **跨进程与高并发审计**
   - 当前锁是进程内锁，`AuditStore` 是 JSON 全量读写；多进程同时写同一 root 的生产级并发未解决。

4. **Token 生命周期**
   - 当前支持环境 Token 与 0600 hash 文件；没有 token rotation、revocation API、审计查询 API 或 Principal 管理数据库。

5. **路由 scope 粒度**
   - 41 条现有路由按读、Verification、LLM、TaskTree、Chat 和未知写入口归类；后续新增 Project/Plugin/MCP/Execution 写 API 时必须在 `authorization_rule()` 中增加明确 scope，不能依赖 `api:write` 作为长期最终规则。

6. **FastAPI 版本兼容**
   - FastAPI 0.162 将 `include_router()` 变为延迟 `_IncludedRouter`；本轮为保持现有 `app.routes` 发布守卫兼容，在 `_build_app()` 中注册具体 APIRoute。升级 FastAPI 时应复测并视情况简化这段兼容代码。

---

## 11. Git HEAD / 工作区变化

| 项 | 值 |
|---|---|
| HEAD（开始） | `1b436056e66709e79b815dfd77812e418f4674f8` |
| HEAD（结束） | `1b436056e66709e79b815dfd77812e418f4674f8`（未变） |
| branch | `main` |
| stash | 0 |
| 工作区（开始） | 327 项未提交变更；`apps/api/main.py`、`apps/cli/main.py` 已在修改态 |
| 工作区（结束） | 330 项未提交变更：保留全部既有修改，新增 `apps/api/security.py`、`scripts/test_api_security.py`、本报告 |
| 本任务目标文件 | `apps/api/main.py`、`apps/api/security.py`、`apps/cli/main.py`、`scripts/test_api_security.py` |
| 禁止操作 | 未执行 commit/push/reset/clean/stash/checkout/restore |

说明：`apps/api/main.py` 与 `apps/cli/main.py` 相对 HEAD 的 diff 包含任务开始前已有的未提交工作，不能全部归因于本轮；本轮只修改了 API factory/安全接线与服务启动段。

---

## 12. 最终结论

**ACCEPTED**

- B2 数据根 P0 已修复：`factory serve` / `factory start --serve` 均使用显式 root，不再可能因 API 模块默认值操作生产 `~/.factory`。
- B1 认证/授权缺口已关闭：所有非公开请求默认认证；高风险写操作有 scope；未知写入口 deny-by-default。
- B3 HTTP 契约测试已建立：真实 TestClient + 真实 Uvicorn 启动 + 负向安全测试 + 审计/root 证据。
- 原有业务服务链保持复用：Verification、LLM 管理、TaskTree、Conversation/Chat 仍调用原 Service，不新增平行业务实现。
