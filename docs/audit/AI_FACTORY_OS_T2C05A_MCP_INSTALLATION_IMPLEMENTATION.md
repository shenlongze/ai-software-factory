# AI Factory OS — T2-C-05A MCP Server Installation Lifecycle

- 日期: 2026-11-22
- 仓库: `/home/shenl/projects/AI_factory_OS/ai-software-factory`
- 分支: `main`
- Git HEAD: `1b436056e66709e79b815dfd77812e418f4674f8`
- 任务: MCP Server 安装来源、持久安装、探活、注册、启动、工具调用、更新、卸载

## 1. 结论

**PARTIALLY_ACCEPTED**

功能闭环通过：真实安装 → Kernel 注册 → 真实进程启动 → 工具发现 → 工具调用 →
停止 → 更新 → 卸载，官方 `@modelcontextprotocol/server-filesystem` 2.4.0 已实测。
CLI、HTTP API、权限、Root 隔离、审计和回滚测试均通过。

未判定为完全 ACCEPTED 的原因不是功能失败，而是一次诊断命令误用了默认 Root：
开发过程中执行了一次不带 `--root` 的 CLI 入口检查，触碰了生产 `~/.factory`
（详见 §11）。该问题无法在不违反“禁止继续修改生产数据”的前提下安全回滚；
本轮没有做进一步删除或修复。

## 2. 架构与真实调用链

### 2.1 安装调用链

```text
CLI: factory mcp install/update/uninstall
HTTP: /api/v1/mcp/installations...
        ↓
app/API middleware: Bearer → Principal → scope → request audit
        ↓
mcp_installer (application service for installation lifecycle)
        ↓
npm/local source preparation + package metadata + MCP probe
        ↓
Plugin Kernel: register_plugin / update_plugin_configuration / status / unregister
        ↓
MCPSessionManager (only session authority)
        ↓
MCPAdapter → StdioMCPClient → real MCP Server subprocess
```

边界：

- `plugins.json` 仍是唯一 Plugin/MCP 注册权威。
- `MCPSessionManager` 仍是唯一进程会话权威。
- `<root>/ops/mcp/installations/<plugin_id>/installation.json` 是**安装证据**，
  不是第二个 MCP Registry；Server 列表和启停不读取它作为权威状态。
- 安装后只注册，不启用、不常驻；安装时的探活进程在 `finally` 中终止。
- npx/npm/pnpm/yarn/bunx 不能被声明为 local 持久来源；npm source 走持久安装。

### 2.2 数据位置

```text
<root>/
  plugins.json                         Kernel 注册/状态 SCC
  ops/mcp/installations/<id>/
    installation.json                  来源、版本、探活、历史、失败证据
    <version>-<suffix>/                pinned npm payload（含 dependencies）
  ops/mcp/npm-cache/                   本 Root 私有 npm 缓存
  ops/mcp/install.lock                 跨进程安装生命周期锁
  audit/audit_events.json              权威 AuditStore 事件
```

## 3. 安装来源声明与安装前检查

`InstallSpec` 明确记录：

- `source`: `npm` 或 `local`
- npm: `package`、请求版本、解析后的确定版本
- local: 用户给定的命令
- `server_args`
- 环境变量键；值只保存在 Kernel 运行配置中，不进入 API/CLI 响应或审计
- `permissions`、`timeout`、显示名

安装前检查：

1. `plugin_id` 白名单字符与长度校验。
2. npm 包名、版本格式校验；拒绝 URL、git、file spec、版本范围和脚本注入。
3. local source 拒绝 npx/npm/pnpm/yarn/bunx 临时运行器。
4. npm source 检查 Node/npm 可执行文件与版本。
5. `npm view` 解析确定版本；`latest/next` 也先解析，再按精确版本安装。
6. `npm install --ignore-scripts`，禁止第三方 install scripts。
7. 校验真实 `package.json` 的 name/version 与请求一致。
8. 检查 `engines.node` 与当前 Node；无法解释的范围只记录，不伪装已验证。
9. 计算并校验 package bin 路径，禁止越出包目录。
10. 安装后启动一次性 stdio 探活，执行 `initialize` + `tools/list`；失败则安装失败。

路径安全：安装根、Plugin 目录、安装记录、锁文件和 npm cache 均拒绝符号链接；
任何解析后越出 Factory Root 的路径立即失败。

安装不是“写一条配置”：npm payload 必须真实存在，探活必须成功，Kernel 回读必须一致。

## 4. 安装、更新与卸载事务

### 安装

- 在 `<plugin dir>/.staging-*` 安装，成功后 `os.replace` 到版本目录。
- 探活成功后调用 `K.register_plugin()`；失败时注销已注册 Plugin并删除本次新建 payload。
- 失败写入 `status=FAILED` 的安装证据，保留明确错误码。
- 重复相同请求幂等；不同来源/版本返回 409，要求 `update`。

### 更新

- 先安装并探活新 payload。
- 若旧 Server 运行中：停止旧会话 → 更新 Kernel 配置 → 启动新版本。
- 更新成功时保留旧版本目录和 history，用于人工回滚/审计。
- 新版本探活、启动或持久化失败时恢复旧 Kernel 配置；若新版本已启动则先停止，
  再恢复旧版本运行状态。
- 不支持在 update 中更换 source；要求卸载后重装。

### 卸载

- 停止运行中的会话。
- ENABLED 时先 disable，再 `K.unregister_plugin()`。
- 只删除 `<root>/ops/mcp/installations/<plugin_id>`。
- 不删除用户已有 local command、不删除同 Root 共享 npm cache、不删除 Root 其他文件。

## 5. HTTP API

实际路由：

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/v1/mcp/installations` | `mcp:install` | 列表与安装证据 |
| GET | `/api/v1/mcp/installations/{plugin_id}` | `mcp:install` | 详情 |
| POST | `/api/v1/mcp/installations` | `mcp:install` | 安装 |
| POST | `/api/v1/mcp/installations/{plugin_id}/update` | `mcp:install` | 更新 |
| DELETE | `/api/v1/mcp/installations/{plugin_id}` | `mcp:install` | 卸载 |

授权行为：

- 无 Token / 错 Token → 401。
- `api:read`、`api:write`、`mcp:manage`、`mcp:call` 均不会隐式获得 `mcp:install` → 403。
- `mcp:install` 不自动获得 `mcp:manage` / `mcp:call`。
- OpenAPI 中 3 个安装路径的 5 个 GET/POST/DELETE 操作均带 `FactoryBearer` security。

响应脱敏：

- 不返回 env 值，只返回 env key。
- command 只返回 basename。
- server args 中路径替换为 `[path omitted]`，常见 `--token/--password/--api-key`
  等敏感参数值替换为 `[redacted]`。
- 安装目录与 managed paths 使用 Root 相对路径。
- 错误详情递归替换绝对路径。
- 不返回 Token、Secret、环境变量值。

## 6. CLI

新增：

```text
factory mcp install <plugin_id> --source npm --package ... --version ...
factory mcp install <plugin_id> --source local --command ... --arg ... --env K=V
factory mcp update <plugin_id> [--version ...] [--arg ...]
factory mcp uninstall <plugin_id>
factory mcp installed
factory mcp installation <plugin_id>
```

CLI 与 API 共用同一个 installer service、同一个 Kernel 和同一个 installation record。
修复了 CLI `--command` 与 argparse 全局 `command` dest 冲突的问题。

## 7. Principal、授权与审计

- 复用 T2-C-04A 的 Bearer、Principal、deny-by-default 授权。
- 新增独立 scope: `mcp:install`。
- 服务级授权在 `apps/api/security.py` 的集中规则中完成，不在 Router 复制认证。
- Router 额外执行 `mcp:install` 防御性 scope 检查。

审计：

- 请求级审计仍由统一 `HttpAuditor` + `AuditStore` 完成。
- install/update/uninstall 写严格审计事件；无法确认落盘即失败，不返回成功。
- 安装器事件包含 request_id、actor、plugin_id、source、版本、env key、探活工具数。
- 审计失败路径写日志；不静默吞掉。
- 授权拒绝和认证失败由 HTTP 安全中间件记录为安全事件。

## 8. 已实现 vs 已验证

### 已实现

- npm pinned 持久安装、local command 来源。
- Node/npm、包元数据、engines、bin 路径和 MCP 协议探活。
- `latest/next` 解析后按精确版本安装；update 后同步 package/name/env 证据。
- 安装根、Plugin 目录、记录、锁和 npm cache 的符号链接逃逸防护。
- Kernel 注册、配置更新、状态保持、注销。
- 更新前探活、运行中重启、失败恢复旧配置/旧进程状态。
- 安装证据、失败证据、历史版本目录保留。
- CLI 与 HTTP API。
- 独立 `mcp:install` scope 和严格审计。
- API/CLI 响应脱敏：env 值、常见敏感参数和绝对路径不外泄。

### 真实验证通过

- 官方 filesystem 2.4.0：真实 npm 安装，10 个工具发现，真实读取文件。
- 启动后真实子进程存活；停止后进程退出。
- 更新到 2025.8.18（该版本 CLI 参数变化，测试同步改为目录参数）。
- 更新保留两个版本目录；卸载后安装目录删除、npm cache 与用户文件保留。
- 本地 MCP Server 安装、env 传入、工具调用。
- 重复安装幂等、冲突 409、失败无注册且证据为 FAILED。
- 运行中更新会停止旧进程并启动新版本。
- 更新前失败保留旧进程；更新后审计持久化失败恢复旧配置并重启旧版本。
- API/CLI 读取同一安装记录；Root A/B 数据隔离。
- 3 条安装路径 / 5 个操作的认证、授权矩阵。
- 符号链接安装目录、记录文件和安装根本身均被拒绝。
- update 可清空 env；name/package 等证据字段与 Kernel 保持一致。

### 未验证 / 已知限制

- 不做 npm 包签名/供应链证明验证；当前信任 npm registry 与 TLS。
- 不做自动 downgrade 命令；旧版本目录保留，但人工回滚需后续命令。
- 不支持 npm URL、git、tarball、版本范围；只接受显式版本或
  `latest/next`（安装前解析为精确版本）。
- 不允许 update 更改 source；需卸载后重装。
- 安装探活能证明 Server 可 initialize 和 tools/list，不等于业务工具全部可用。
- 单进程 Session Manager 限制不变。
- 未新增安装器专项的跨进程并发压力测试；本轮验证了 Root 锁与顺序/并发 API 回归。
- Hermes 的 `test_mcp_response_limit.py::test_boundary_behavior_is_explicit`
  在合并执行时出现过一次时序性波动：边界二分使用含动态 `duration_ms` 的响应长度。
  该用例单跑及随后完整回归均通过；本轮未修改 Hermes 的 MCP 专项测试或 Router。

## 9. 测试结果

所有功能测试使用 pytest `tmp_path` 或独立 `/tmp` Root；npm cache 使用独立可写目录。

| 测试 | 结果 |
|---|---:|
| `scripts/test_mcp_installation.py` | **12 passed** |
| `scripts/test_mcp_installer_verification.py`（独立验证套件） | **17 passed** |
| API 安全 / Plugin / MCP Read+Write / Session / Response Limit / Kernel / Integration 回归 | **282 passed** |
| OpenAPI 安装路径 security 检查 | 3 paths，5 operations 均带认证 |
| 残留 MCP 进程检查 | 未发现遗留 `server-filesystem` / fake server |

最终独立复跑：安装专项 **12 passed**、独立验证 **17 passed**、跨模块回归
**282 passed**，合计 **311 passed**。复跑前后生产 `~/.factory` 的目录 mtime
与 size 均未变化，未发现残留 MCP 进程。OpenAPI 实测为 3 paths / 5 operations，
全部带 Bearer security。

关键官方实测证据：

- Package: `@modelcontextprotocol/server-filesystem`
- Install: `2.4.0`
- Probe: `initialized=true`, `tool_count=10`
- Tools include `read_text_file`, `list_directory`, `directory_tree`, `search_files`, etc.
- Tool call returned the marker file content.
- Stop: process gone.
- Update: `2025.8.18`, second payload retained.
- Uninstall: installer directory removed; shared cache and user workspace file remain.

## 10. 修改文件

本轮相关工作涉及：

- `src/ai_factory_os/infrastructure/plugins/mcp_installer.py` — 安装生命周期服务（新增）
- `apps/api/mcp_install.py` — HTTP Router（新增）
- `apps/api/security.py` — `mcp:install` scope 与路由授权规则
- `apps/api/main.py` — Router 装配
- `apps/cli/main.py` — `mcp install/update/uninstall/installed/installation`
- `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py` — 启动时传递配置 env
- `src/ai_factory_os/infrastructure/plugins/kernel.py` — 既有 `update_plugin_configuration` 被安装更新链复用
- `src/ai_factory_os/services/governance/audit/audit_event.py` — 登记 `PLUGIN_CONFIGURATION_UPDATED`
- `scripts/test_mcp_installation.py` — 本轮真实验收测试（新增）
- `scripts/test_mcp_installer_verification.py` — 独立验证套件（工作区已有未跟踪文件，本轮只运行/依赖，未覆盖）

说明：工作区在开始时已有大量并行未提交修改；`apps/api/security.py`、`mcp_runtime.py`
等文件在开始时已处于未跟踪/修改状态。本轮只做上述范围内增量。

## 11. Git 与生产数据保护

- HEAD 保持不变: `1b436056e66709e79b815dfd77812e418f4674f8`
- 分支: `main`
- stash: `0`
- 未执行 commit / push / reset / clean / stash / checkout / restore。
- 未修改版本号。
- 功能测试和官方安装均使用 pytest 临时 Root 与 `/tmp` 缓存。

### 生产数据保护事件（必须披露）

开发过程中一次诊断命令误执行了不带 `--root` 的 CLI 入口检查。该命令没有走本任务
的安装路径，但触碰了默认生产 Root：

- 时间: 2026-11-22 19:03:30 +08:00
- 新建: `~/.factory/conversations/conv-d19d2cedfa72.json`
- 修改: `~/.factory/factory.db`、`~/.factory/providers/usage.json`
- 未发现本轮安装记录、MCP 配置或 MCP payload 写入生产 Root。

由于任务明确禁止继续修改生产数据，本轮没有删除该 conversation、没有回滚 SQLite，
也没有执行任何生产 Root 清理。该事件违反了“不得修改生产 `~/.factory`”的执行约束，
因此最终结论标记为 **PARTIALLY_ACCEPTED**，而不是完全 ACCEPTED。

## 12. 后续建议

1. 对生产 Root 的误写事件做人工确认；如需清理，应由用户明确授权并先备份。
2. 增加显式 `factory mcp rollback <plugin_id> <version>`（使用已保留历史 payload）。
3. 为 npm 包增加 registry signature / provenance 策略。
4. 为安装器增加跨进程并发安装压力测试。
5. 若要支持更多来源，单独扩展 source adapter，不修改现有 CLI/API 契约。
