# AI Factory OS — RD-005 Unified Plugin Governance Architecture

**任务**: RD-005 Unified Plugin Governance Architecture Review  
**日期**: 2026-11-22  
**仓库**: `/home/shenl/projects/AI_factory_OS/ai-software-factory`  
**分支**: `main`  
**调查基线 HEAD**: `1b436056e66709e79b815dfd77812e418f4674f8`  
**最终结论**: **PARTIALLY_ACCEPTED**

---

## 0. 结论摘要

RD-005 原表述中的“两个平行 Plugin Kernel”不成立，独立复核维持
`PARTIALLY_CONFIRMED`：

1. 当前只有一个统一治理核心：`infrastructure/plugins/kernel.py`。  
2. Agent、Skill、MCP、Provider 等领域各自存在专业事实源，但它们不是第二套 Plugin Kernel。  
3. 真实缺口是：**领域事实与统一 Plugin Identity 的引用契约尚未定义并落地**。  
4. 还存在若干与统一治理直接相关的生产风险：
   - Kernel health 对部分插件类型可能产生假阳性；
   - Kernel 审计是 best-effort，且丢失 HTTP Principal/request trace；
   - Provider 的 Kernel 身份与 `providers.json` 实际配置没有同步关系；
   - Agent/Skill 没有统一治理身份引用；
   - Company/Project/tenant scope 没有进入 Plugin 治理模型；
   - CLI 与 HTTP API 对 Plugin 的发现、授权和审计语义不完全一致。

本报告给出目标架构：**Plugin Governance Core 持有治理身份和生命周期；Domain Repository
持有专业事实；Runtime 持有进程/会话/句柄；Projection 只提供只读派生视图。**

本轮只完成调查与架构裁决，不实施迁移，不删除任何组件。

---

## 1. 调查范围与方法

### 1.1 调查范围

本轮追踪了以下真实调用链：

- Plugin Kernel：identity、manifest、registry、resolver、lifecycle、enable/disable、
  permission、audit、execute、dependency、version、install/uninstall。
- Agent：领域模型、Store、Registry、CLI 入口、执行侧读取、调度侧读取、运行期实例。
- Skill：领域 Store、内存运行期 Registry、外部 `SKILL.md` Loader、能力池。
- Tool：静态工具目录、运行期 Tool Registry/Executor、Tool 发现投影、MCP Tool。
- MCP：Server 配置、Kernel 注册、Installer、Session Manager、Adapter、Stdio Client、
  Tool discovery/invocation、生命周期。
- Provider/Model：`providers.json`、`models.json`、管理服务、Kernel 内置身份。
- Runtime、External Executor、Workflow、Service、Integration、Capability Pool。
- HTTP API security/authorization/audit 与 CLI Plugin/MCP 命令。

### 1.2 判定原则

- 不因目录、类名或注释存在就判定能力已成立。
- 不把领域 Store 误判为第二套 Kernel。
- 不把运行期 Handle、Session、Tool 发现结果误判为持久化 Plugin Identity。
- 不把计划中的设计写成已实现能力。
- 不运行会写生产 `~/.factory` 的 CLI/API。
- 不修改代码、测试、配置、既有审计报告或 Hermes 台账。

### 1.3 本轮未做的事

- 未执行 Plugin、MCP、Agent、Skill 的写操作。
- 未启动 MCP Server。
- 未运行测试套件；本报告依据当前工作区代码和已有报告交叉核对。
- 未读取或迁移生产 `~/.factory` 内部数据。
- 未执行任何 Git 写操作。

---

## 2. 当前真实架构与调用链

### 2.1 Plugin Kernel

**核心文件**: `src/ai_factory_os/infrastructure/plugins/kernel.py`

#### 身份与类型

- `PLUGIN_TYPES` 在 `kernel.py:30-34`，包含 `agent/skill/tool/mcp/provider/model/runtime/executor/workflow`
  等类型。
- `PluginRecord` 的实际持久化形态是 `plugins.json` 中的 dict，而非独立 Domain Entity。
- `_file()` 在 `kernel.py:86-87` 确定为 `<root>/ops/plugins/plugins.json`。
- `_read_registry()` 在 `kernel.py:180-199` 把磁盘记录与内置 Provider/Executor 记录合并为只读视图。
- `register_plugin()` 在 `kernel.py:295-328` 执行 `DISCOVERED → REGISTERED`，写盘后调用
  `_audit()`。

#### Registry / Bootstrap

- `bootstrap()` 在 `kernel.py:151-162` 无条件写入内置记录。
- 内置 `provider.deepseek`、`provider.ollama`、`provider.anthropic`、`executor.codex`
  定义在 `kernel.py:47-76`。
- 只读查询使用 `_read_registry()`，因此不会因查询而写盘；这是正确的边界。

#### Manifest / Discovery

- 投放目录是 `<root>/ops/plugins/manifests/*.json`，见 `kernel.py:220-231`。
- `scan_manifests()` 在 `kernel.py:241-292` 扫描并注册清单。
- 该函数由 CLI 的 `factory plugin list/status` 前置调用，见 `apps/cli/main.py:2780-2790`。
- HTTP Plugin Router 明确不扫描 Manifest，见 `apps/api/plugins.py:1-5`、`:241-251`。

这意味着 CLI 的“读命令”可能触发注册写盘，而 HTTP 的列表只读；两者当前不是完全相同的发现语义。

#### Lifecycle

- 状态为 `DISCOVERED → REGISTERED → ENABLED/DISABLED → RETIRED`，见
  `kernel.py:37-44`。
- `_next_state()` 在 `kernel.py:139-146` 拒绝非法迁移。
- `plugin_status()` 在 `kernel.py:414-430` 落盘状态并追加 history。
- `unregister_plugin()` 在 `kernel.py:331-342` 禁止注销 `ENABLED` 插件。

#### Resolver / Dependency / Version

- `resolve_plugin()` 在 `kernel.py:476-496` 只做：
  - capability 匹配；
  - `ENABLED` 状态；
  - 排除 `self_elevate`；
  - 返回第一个匹配项。
- 没有通用版本约束、版本选择、依赖图求解、兼容性矩阵或冲突解释。
- `plugin_lineage()` 在 `kernel.py:499-506` 提供历史读取，不是依赖解析器。

#### Execute

- `execute_plugin()` 在 `kernel.py:452-471` 要求 `ENABLED`，检查 `self_elevate`，
  再从内存 `PROVIDER_EXECUTORS` 查找执行器。
- 该函数没有 Principal、Company、Project、tenant 授权上下文。
- `register_executor()` 在 `kernel.py:447-449` 只登记进程内 callable。

#### Health

`plugin_health()` 在 `kernel.py:433-442`：

```python
executor_ok = plugin_id in PROVIDER_EXECUTORS or p["type"] in (
    "agent", "skill", "tool", "model"
)
```

这意味着 `agent/skill/tool/model` 即使没有真实执行器、没有真实领域实体、没有运行期探测，
也可能返回 `health=OK`。这是**健康事实假阳性**，不能作为生产可用证据。

#### Audit

- `_audit()` 在 `kernel.py:109-136` 写入 Governance `AuditStore`。
- 失败只记录 warning，不阻断业务，见 `kernel.py:135-136`。
- actor 固定为 `plugin_kernel/system`，见 `kernel.py:128`。
- trace_id 使用 `plugin_id`，而非 HTTP request_id。
- `plugin_status()` 接收 `actor`，但传给 `_audit()` 的 payload 不包含 actor，见
  `kernel.py:422-428`。

因此 Kernel 领域审计与 HTTP 请求审计没有统一 actor/trace 关联。

### 2.2 Agent

#### 领域事实

- `Agent` 模型在 `src/ai_factory_os/plugins/agents/types.py:41-83`。
- 字段包含 `id/name/role/description/skills/status/current_task/company_id/department_id`。
- `AgentStatus` 在 `types.py:22-27`，取值为 `AVAILABLE/WORKING/OFFLINE`。
- `AgentStore` 在 `plugins/agents/store.py:114-119`，持久化到 `<agents_dir>/agents.json`。
- `AgentRegistry` 在 `plugins/agents/registry.py:37-175`，负责注册、更新、删除、状态变化。

#### 调用链

- CLI 通过 `ctx.open_agent_store()` 打开 Agent Store，见 `apps/cli/context.py:93-99`。
- CLI 的 Agent 命令在 `apps/cli/commands.py:446, 458, 534, 545, 558, 577` 等位置构造
  `AgentRegistry`。
- 执行侧从 `agents/agents.json` 读取 Agent 的 skills，见
  `services/execution/kernel/cli.py:288-303`。
- 调度侧从 `agents/agents.json` 或 `org/agents.json` 读取成员，见
  `bootstrap/scheduler_wiring.py:172-212`。
- 运行期 `AgentInstance` 在 `services/execution/types.py:88-99`，是执行身份载体，不是持久
  Agent 事实。

#### 裁决

Agent 的独立 Store 是合法 Domain Repository。`AVAILABLE/WORKING/OFFLINE` 是 Agent 工作状态，
不是 Plugin Governance Lifecycle。Kernel 的 `agent` 类型记录目前没有统一的
`domain_ref` 指向 `agents.json` 中的 Agent。

另外，`services/organization/identity.py:168-186` 的 `project_agent()` 试图导入
`.session.agent_registry.AgentRegistry`，但当前工作区不存在该模块；异常被
`except Exception` 吞掉后只按 ID 生成 Identity，Agent 的显示名无法从 Agent Store 读取。
这会使 Agent Identity 投影与 Agent 领域身份脱节。

### 2.3 Skill

至少存在三个不同层次的“Skill”：

#### 持久 Skill 领域实体

- `plugins/agents/types.py:85-111` 定义 `Skill`。
- `plugins/agents/store.py:121-125` 定义 `SkillStore`，持久化到 `<skills_dir>/skills.json`。
- `plugins/agents/registry.py:189-262` 定义领域 `SkillRegistry`。
- CLI 在 `apps/cli/commands.py:605, 616` 使用该 Registry。

#### 运行期 Skill 组合容器

- `plugins/skills/skill.py:117-274` 定义运行期 `Skill`、`SkillContext`、`SkillRegistry`。
- 该 Registry 是纯内存对象，负责 Skill 到 Tool 的权限链和上下文组合。
- `with_system_skills()` 在 `plugins/skills/skill.py:283`，但当前源码未发现生产构造点。
- `check_tool_access()` 等能力存在于该层，不能当作持久 Skill Domain Entity。

#### 外部 `SKILL.md`

- `plugins/skills/loader.py:28-63` 解析 `SKILL.md` frontmatter 和正文。
- `load_external_skills()` 在 `loader.py:98-147` 把技能写入 `skills.json`。
- `_save_skills()` 在 `loader.py:78-95` 明确写扁平 `{skill_id: {...}}` 格式。
- `services/organization/skill_search.py:22-45` 却只读取嵌套 `d["skills"]`。

这是一个已确认的格式不一致风险：Loader 写入后，`skill_search` 可能看不到这些外部 Skill。
该问题不是 RD-005 的“第二个 Kernel”，但会直接破坏统一发现。

#### Capability Pool 中的 Skill

- `services/organization/capabilities.py:649` 定义 `CapabilityRegistry`。
- 其根目录在 `capabilities.py:672-680` 是 `<root>/workspace/capabilities`，各类实体按
  `skills/agents/mcps/workflows/industries/llm-configs` 分目录。
- 只有 `services/organization/project_detail.py:349-366` 明确使用它做展示计数。
- 该调用传入 `root / "org"`，使实际路径可能变成 `<root>/org/workspace/capabilities`，
  与类文档中 `<root>/workspace/capabilities` 的语义存在路径不一致。

因此 CapabilityRegistry 当前更像“展示/能力池适配层”，但尚未证明是统一的权威事实源或
完整管理入口。

### 2.4 Tool

#### 静态工具目录

- `plugins/tools/registry.py:23+` 定义 `TOOL_DEFS`，约 39 个内置工具定义。
- 它是静态目录/命令清单，不是持久 Plugin Identity。
- `plugins/tools/executor.py:63-96` 的 `execute_tool()` 基于该目录做 lookup、权限确认、
  schema 检查和函数执行。

#### 运行期 Tool 容器

- `plugins/tools/tool.py:90-117` 定义运行时 `Tool`。
- `plugins/tools/tool.py:255-289` 有 `ToolRegistry` 和 `with_system_tools()`。
- `plugins/tools/tool.py:295-381` 定义 `ToolExecutor`：Lookup → Enabled → Permission →
  Schema → Handler。
- 当前静态搜索未发现生产代码构造 `ToolExecutor(...)` 或 `with_system_tools()`。

#### Tool 发现投影

- `plugins/tools/discovery.py:36-61` 定义 `ToolInfo`。
- 它扫描本机 AI CLI 与外部 MCP 配置，是只读发现投影，不是持久身份。

#### MCP Tool

MCP 暴露出的 Tool 是 MCP 会话建立后通过 `tools/list` 发现的结果，见
`infrastructure/plugins/mcp_runtime.py:209-218`。它属于运行期发现，不是 MCP Server 的
持久 Plugin Identity。

#### 裁决

Tool 默认应是 **Runtime Handle / Definition**，不是缺省的持久 Plugin Entity。
只有当一个 Tool 需要被独立安装、启停、授权、审计和版本治理时，才应拥有 Plugin Identity，
并由 `domain_ref` / `runtime_ref` 指向其定义或执行器。

### 2.5 MCP

#### Server 身份

- MCP Server 的持久注册事实在 Kernel `plugins.json`，类型为 `mcp`。
- `mcp_installer.py:1-17` 明确声明：不建第二套 MCP Registry、Session Manager 或
  Plugin Manager；安装证据只是证据，不是 Server Registry。
- `install_mcp_server()` 在 `mcp_installer.py:967-1100`：
  - 解析并归一化安装规格；
  - 通过 `_lifecycle_lock()` 串行化安装生命周期；
  - 真实安装 npm/local payload；
  - 通过 `K.register_plugin()` 注册；
  - 回读 Kernel 验证；
  - 写 `<root>/ops/mcp/installations/<plugin_id>/installation.json` 证据。
- 该路径没有启动 Server，见 `mcp_installer.py:969-972`。

#### Installer 证据 vs Registry

- 安装记录包含 source、package、resolved version、managed paths、history、probe evidence。
- `mcp_installer.py:14-17` 明确安装记录不是 server registry。
- `update_mcp_server()` 在 `mcp_installer.py:1122+` 先安装新 payload，再经
  `K.update_plugin_configuration()` 切换配置，并保留回滚信息。
- `uninstall_mcp_server()` 在 `mcp_installer.py:1329-1395` 先停止、禁用、注销，再只删除
  installer 管理的路径。

#### Session / Adapter / Client

- `StdioMCPClient` 在 `plugins/mcp/client.py:143-305` 是真实 JSON-RPC stdio 协议实现，
  也是 MCP 域唯一开子进程处（`client.py:199`）。
- `MCPAdapter` 在 `infrastructure/plugins/mcp_runtime.py:121-310` 从 Kernel 记录读取
  `configuration.command/args/env/timeout`，启动真实进程并持有进程内 `MCPSession`。
- `MCPAdapter.health()` 在 `mcp_runtime.py:252-271` 使用进程存活与 `list_tools` 真实探测。
- `MCPSessionManager` 在 `infrastructure/plugins/mcp_session_manager.py:104-514`：
  - `server_id == plugin_id`；
  - `SessionRecord` 只存在于内存；
  - 每 Server 一把 `RLock`；
  - `list_servers()` 读取 Kernel `type="mcp"` 插件（`mcp_session_manager.py:291-308`）；
  - `invoke_tool()` 默认不自动启动，避免 HTTP 隐式启动外部进程；
  - `shutdown()` 关闭全部会话并清理进程。

#### 旧 `MCPRegistry`

- `plugins/mcp/client.py:523` 定义 `MCPRegistry`。
- 当前源码和 apps/scripts 静态搜索未发现生产构造点。
- 它不是当前生产链路；当前链路是 `MCPSessionManager → MCPAdapter → StdioMCPClient`。
- 不应直接删除；应标记为 `DEPRECATE`，待独立兼容性检查后再处理。

#### 裁决

MCP Server 是持久 Plugin/治理实体；MCP Session 是运行期状态；MCP Tool 是运行期发现投影。
三者不能合并成同一个持久实体，也不能为 MCP 再建一套 Registry。

### 2.6 Provider / Model

#### 运行期权威

- `infrastructure/llm/providers/management.py:4-27` 明确：
  - Provider 运行时配置唯一权威是 `providers.json`；
  - Model 元数据唯一权威是 `models.json`；
  - Secret 只允许 `env:NAME` 引用。
- `_plane()` 和 `_catalog()` 在 `management.py:60-65` 直接绑定这两个文件。
- `provider_list()`、`provider_add()`、`model_list()` 等管理函数均读写这两个文件。

#### Kernel 身份

- Kernel 内置 `provider.deepseek`、`provider.ollama`、`provider.anthropic`，见
  `kernel.py:47-68`。
- 这些是治理/解析元数据，不包含 `providers.json` 的真实运行配置。
- 当前未发现 `management.py` 自动同步到 Kernel `plugins.json` 的调用链。

#### 裁决

不存在第二套运行时 Provider 系统；但存在**身份表达漂移**：Kernel 有一条 Provider 记录，
实际 Provider 配置却在 `providers.json`。统一 Plugin Identity 应通过
`domain_ref = providers.json:<provider_id>` 建立引用，不能复制 API Key、Base URL 等配置。

### 2.7 Runtime / External Executor / Workflow / Service / Integration

#### Runtime

- `RuntimeStatus` 在 `services/execution/runtime/types.py:43-58`：
  `AVAILABLE/DISABLED`。
- `RuntimeInfo` 在 `runtime/types.py:153+`。
- `RuntimeStore` 在 `runtime/store.py:47+`。
- `RuntimeRegistry` 在 `runtime/registry.py:35+`，提供 register/get/list/remove/
  `resolve_runtime_id()`。

Runtime 是执行资源身份与可用状态事实源；Kernel 的 `"runtime"` 类型目前没有发现实际注册
事实。Runtime 不应被改成 PluginRecord 的副本；应由治理记录引用 Runtime 领域 ID。

#### External Executor

- `ExternalExecutorRegistry` 在 `services/execution/external/registry.py:95-152`。
- 存储为 `<data_dir>/external-ais/*.yaml`。
- `ExternalTaskRegistry` 在 `external/task_registry.py:28-68`，存储
  `<data_dir>/exec/external_tasks.json`，是外部任务控制面。
- 它们不是 Plugin Kernel；应在统一治理中通过 `domain_ref` 暴露适配器身份，而不是直接
  把 YAML 文件当成 Kernel Registry。

#### Workflow

至少存在三种不同语义：

1. `services/work/workflows/store.py:39-110` 的 `WorkflowStore`：
   `workflows.json` 同时保存 workflow 定义和 run。
2. `services/work/workflows/engine.py:93+` 的 `WorkflowEngine`：
   生产定义管理 + 运行状态机。
3. `services/organization/workflow.py:214-220` 的 `WorkflowSection`：
   `<root>/org/workflows.json`，是项目/组织 workflow 领域表达。
4. `services/organization/capabilities.py` 中还有 `WorkflowTemplate` 能力模板。

它们语义不同，不能仅因同名 `workflows.json` 就合并。统一治理层只能为可安装/可发现的
Workflow 模板建立 Plugin Identity，运行实例仍归 Workflow Runtime 领域。

#### Service / Integration

当前静态搜索未发现通用 `ServiceRegistry` 或 `IntegrationRegistry`。这不是“实现遗漏的
另一套 Registry”，而是尚未形成通用的 Service/Integration 领域事实层。未来如要纳入插件治理，
应先有领域 Entity/Repository，再由 Kernel 引用。

### 2.8 CLI 与 HTTP API 的当前接线

#### HTTP

- `apps/api/main.py:716-750` 组装一个 FastAPI App。
- 已装配 `plugin_router`、`MCP_READ_ROUTER`、`MCP_WRITE_ROUTER`、`MCP_INSTALL_ROUTER`。
- App 实例级 root 通过 `apps/api/main.py:162-168` 的 `_root()` 从
  `current_api_config().root` 获取，不回退 `~/.factory`。
- 单进程 root 锁在 `main.py:79-132`。
- MCP lifespan shutdown 在 `main.py:135-159`。
- `apps/api/security.py:640-725` 提供统一 Bearer 认证、授权和请求审计。
- `security.py:727-760` 的 HTTP 审计 strict 失败会使请求返回 500。

#### HTTP Plugin 路由

`apps/api/plugins.py`：

- `GET /api/v1/plugins`：`plugins.py:241-251`，Kernel 只读列表。
- `POST /api/v1/plugins`：`plugins.py:254-310`，受控注册。
- `POST /api/v1/plugins/resolve`：只解析，不执行。
- `POST /api/v1/plugins/{id}/enable`：`plugins.py:458-471`。
- `POST /api/v1/plugins/{id}/disable`：`plugins.py:474-487`。
- `GET /api/v1/plugins/{id}/status`：`plugins.py:490-512`。
- `GET /api/v1/plugins/{id}/health`：`plugins.py:515-535`。
- `GET /api/v1/plugins/{id}`：`plugins.py:538-551`。

`plugin_router` 在 `plugins.py:30-33` 带认证依赖；scope 规则在
`security.py:408-455`。HTTP Router 直接调用 Kernel 公共函数，没有 subprocess 包装，
也没有第二套 Plugin Registry。

#### CLI

- `factory plugin` 入口在 `apps/cli/main.py:2752+`。
- CLI `list/status` 先调用 `scan_manifests()`（`main.py:2780-2790`）。
- CLI enable/disable 调用 Kernel `plugin_status()`（`main.py:2813-2825`）。
- CLI 的 actor 通常是 `cli` 或 `system`，没有 HTTP Principal/scope。

#### 差异

1. HTTP list 不扫描 Manifest；CLI list 会扫描并可能注册。
2. CLI 写操作没有 HTTP 级 scope；依赖本机用户权限。
3. CLI 的 Kernel 审计 actor 与 HTTP 的 Principal 没有统一传播。
4. HTTP enable/disable 会做依赖和状态迁移验证；CLI 主要依赖 Kernel 状态机。

这不是“两个业务实现”，但确实是**统一安全与审计语义未收口**。

---

## 3. Agent / Skill / Tool / MCP / Plugin 事实归属矩阵

| 对象 | 权威事实源 | 其他表达/派生 | 当前是否被 Kernel 引用 | 结论 |
|---|---|---|---|---|
| Plugin 治理记录 | `<root>/ops/plugins/plugins.json` + 内置定义 | CLI/HTTP 视图 | 自身 | 唯一治理事实源 |
| Agent 身份与工作状态 | `<root>/agents/agents.json`，`AgentRegistry` | `AgentInstance` 运行身份、组织 Member 适配 | 未发现 `domain_ref` | 保留 Domain Store，补治理引用 |
| Skill 持久目录 | `<root>/skills/skills.json`，`plugins/agents` 中的 `SkillRegistry` | `SKILL.md` Loader、运行期 SkillRegistry | 未发现 `domain_ref` | 保留，修正格式和引用 |
| Skill 运行期组合 | 内存 `plugins/skills/skill.py::SkillRegistry` | `SkillContext`、Tool 权限链 | 不适用 | 运行期状态，非权威持久实体 |
| Skill 文件 | `SKILL.md` + Loader | `skills.json` 投影 | 未发现 | 文件是来源，Loader 产物是领域投影 |
| Tool 目录 | `plugins/tools/registry.py::TOOL_DEFS` | CLI/Agent 工具展示 | 未发现 | 静态目录，不是持久 Plugin Identity |
| Tool 运行期 Handle | `plugins/tools/tool.py::ToolRegistry` / `ToolExecutor` | MCP Tool 发现结果 | 未发现生产构造 | 运行期容器，不是持久身份 |
| MCP Server | Kernel `plugins.json` 中 `type=mcp` 记录 | Installer `installation.json` 证据 | 自身 | Server 是持久 Plugin Entity |
| MCP Session | `MCPSessionManager` 内存 | Adapter `MCPSession` | 不适用 | 运行期状态 |
| MCP Tool | `tools/list` 结果 + Adapter Session | API/CLI 响应 | 不适用 | 运行期发现投影 |
| Provider | `providers.json` | Kernel `provider.*` 元数据 | 未发现自动同步 | 运行时权威在 providers.json |
| Model | `models.json` | Kernel `model` 类型记录（当前未发现注册） | 未发现 | ModelCatalog 权威 |
| Runtime | `RuntimeStore` / `RuntimeRegistry` | Kernel `runtime` 类型（当前无实际事实） | 未发现 | Runtime 领域权威 |
| Workflow 定义/运行 | `services/work/workflows/store.py` | `org/workflows.json` 项目 workflow | 未发现统一引用 | 领域分层，不是同一实体 |
| Workflow 模板 | `CapabilityRegistry` / `WorkflowTemplate` | 能力池展示 | 未发现 | 能力池/模板，不是运行实例 |
| External Executor | `<data_dir>/external-ais/*.yaml` | `ExternalExecutorRegistry` | 未发现 | 领域适配器注册表 |
| 安装证据 | `<root>/ops/mcp/installations/.../installation.json` | CLI/API 展示 | 以 `plugin_id` 关联 | 证据，不是 Registry |
| Identity | `<root>/identity/identities.json` | `profile_ref` 投影 | 未发现 | 统一主体身份，不是 Plugin |

---

## 4. 统一 Plugin Identity 设计

### 4.1 Identity 的归属

目标结构：

```text
PluginRecord
  plugin_id                 # 治理身份，稳定、唯一
  plugin_type               # agent/skill/tool/mcp/provider/model/runtime/...
  manifest_ref              # 可选：来源 Manifest
  domain_ref                # 可选：领域实体引用（不是复制）
  governance_status         # DISCOVERED/REGISTERED/ENABLED/DISABLED/RETIRED
  version                   # 治理版本
  source                    # builtin/manifest/mcp-install/...
  capabilities, dependencies, permissions
  install_evidence_ref      # 可选：安装证据位置
  created_at, updated_at, history
```

### 4.2 `domain_ref` 契约

建议定义逻辑结构（不是本轮代码实现）：

```text
DomainRef
  kind          # agent | skill | mcp_server | provider | model | runtime | workflow
  id            # 领域仓库中的稳定 ID
  repository    # 领域仓库名称/协议版本
  schema_version
```

约束：

1. `domain_ref` 是引用，不复制 Domain Entity 的业务字段。
2. 一个 PluginRecord 最多引用一个主 Domain Entity；关联关系（Company、Project、
   Role、Grant）单独表达。
3. Domain Entity 可以存在而没有 PluginRecord；这表示尚未纳入治理。
4. PluginRecord 可以存在而没有 Domain Entity；这表示只有治理元数据，必须明确标记
   `domain_status=UNRESOLVED`，不能伪造健康。
5. 已有领域 ID 不因增加治理身份而重命名；由 Kernel 记录引用原 ID。

### 4.3 Manifest 与 Domain Entity 的关系

- Manifest 是安装/发现来源，不是 Domain Entity。
- Agent Profile、Skill 内容、MCP Server 配置都不能直接塞入通用 Manifest。
- Manifest 校验通过后，Kernel 建立治理记录；领域适配器再解析/创建 Domain Entity，
  并在成功后写 `domain_ref`。
- 安装失败不得留下“已注册且健康”的半状态。

### 4.4 Lifecycle 分层

统一治理生命周期：

```text
DISCOVERED → REGISTERED → ENABLED ↔ DISABLED → RETIRED
```

领域运行状态：

- Agent：`AVAILABLE / WORKING / OFFLINE`；
- Skill：领域 `enabled` 与版本状态；
- MCP Server：`STOPPED / STARTING / RUNNING / STOPPING / FAILED / PROCESS_EXITED / UNKNOWN`；
- Runtime：`AVAILABLE / DISABLED`。

规则：

- `ENABLED` 只表示治理上允许使用，不表示 Agent 正在工作、MCP 进程正在运行或 Skill 已经可用。
- `AVAILABLE` 不是 Plugin 生命周期状态。
- `RUNNING` 只属于 Runtime/Session，不得写回 Kernel 的 `governance_status`。
- 健康探测结果是 Health fact，不是生命周期状态。

---

## 5. 目标架构

```mermaid
flowchart TB
  subgraph Clients["客户端与入口"]
    CLI["CLI"]
    API["HTTP API /api/v1"]
    WEB["Web / Desktop / Mobile"]
  end

  subgraph Governance["Plugin Governance Core"]
    ID["Plugin Identity / Manifest"]
    REG["Registry / Resolver"]
    LC["Lifecycle Manager"]
    DEP["Dependency / Version / Compatibility"]
    INST["Install / Upgrade / Uninstall"]
    POL["Permission / Policy / Authorization"]
    AUD["Governance Audit"]
    DISC["Projection / Discovery"]
  end

  subgraph Domains["Domain Entity / Repository"]
    AG["Agent Domain\nagents.json"]
    SK["Skill Domain\nskills.json + SKILL.md"]
    MCPS["MCP Server Config\nKernel mcp record"]
    TOOL["Tool Definition Catalog"]
    LLM["Provider / Model\nproviders.json + models.json"]
    RT["Runtime Registry"]
    WF["Workflow Definition / Run"]
    IDENT["Identity / Company / Role"]
  end

  subgraph Runtime["Runtime Adapters"]
    AR["Agent Runtime"]
    SL["Skill Loader / Composition"]
    TE["Tool Executor"]
    MM["MCP Session Manager"]
    MA["MCP Adapter"]
    MC["StdioMCPClient"]
  end

  CLI --> APP["Application Services"]
  API --> APP
  WEB --> API
  APP --> REG
  APP --> POL
  REG --> LC
  REG --> DEP
  REG --> DISC
  INST --> REG
  LC --> AUD
  POL --> AUD
  REG -. "domain_ref" .-> AG
  REG -. "domain_ref" .-> SK
  REG -. "domain_ref" .-> MCPS
  REG -. "domain_ref" .-> TOOL
  REG -. "identity_ref" .-> LLM
  REG -. "identity_ref" .-> RT
  REG -. "identity_ref" .-> WF
  REG -. "identity_ref" .-> IDENT
  AG --> AR
  SK --> SL
  TOOL --> TE
  MCPS --> MM
  MM --> MA
  MA --> MC
  APP --> AR
  APP --> TE
  APP --> MM
```

### 5.1 事实类型图例

| 类型 | 例子 | 是否允许独立持久化 | 是否可被修改 |
|---|---|---:|---:|
| 治理事实 | PluginRecord、治理生命周期、安装证据引用 | 是 | Kernel/治理服务 |
| 领域事实 | Agent、Skill、MCP Server 配置、Provider、Model、Runtime | 是 | 对应 Domain Repository |
| 运行期事实 | MCP Session、进程状态、Tool Handle、AgentInstance | 否（除非明确设计会话持久化） | Runtime |
| 投影 | Kernel list 视图、CLI/HTTP 响应、Tool discovery、Capability 展示 | 否（可缓存） | 只读派生 |

### 5.2 严禁形成的第二事实源

- 不得为 Agent 新建第二套 `agents.json` 之外的“统一 Agent Registry”。
- 不得为 MCP 新建第二套 Server Registry 或 Session Manager。
- 不得把 Tool Runtime Handle 写成持久化 Plugin Identity。
- 不得把 MCP Tool 发现结果写成 MCP Server 的第二份配置。
- 不得把 Provider 的 Secret/Base URL 复制进 Kernel Manifest。
- 不得让 Projection 可反向修改 Domain Entity 或 Kernel 状态。

---

## 6. 对十四项架构问题的明确回答

| # | 问题 | 明确回答 |
|---:|---|---|
| 1 | Plugin Identity 由谁生成和维护？ | Plugin Governance Core 维护治理 `plugin_id` 和统一 Manifest 生命周期；Domain Repository 维护领域 ID。已有领域 ID 不重写，Kernel 只引用。 |
| 2 | Agent、Skill、MCP 是否应有独立 Domain Entity？ | 是。Agent、Skill、MCP Server 都需要独立领域 Entity/Repository，分别表达工作状态、内容/能力、Server 配置与安装来源。 |
| 3 | Plugin Manifest 与领域实体是什么关系？ | Manifest 是治理来源和校验输入；领域实体是业务事实。二者通过 `manifest_ref` 和 `domain_ref` 关联，不互相复制完整数据。 |
| 4 | Kernel 是否应持有所有插件统一注册记录？ | 是，但只持有治理记录、引用、状态和审计关联；不持有 Agent Profile、Skill 正文、Provider Secret、MCP Session 等专业数据。 |
| 5 | Agent/Skill 当前独立持久化保留还是迁移？ | 保留。迁移会破坏现有生产链路；先补 `domain_ref` 和统一 Application Service。 |
| 6 | Tool 是 Plugin、Runtime Handle，还是两者分离？ | 默认是 Runtime Handle/Definition；只有可独立安装、启停、授权、版本治理的 Tool 才拥有 Plugin Identity。 |
| 7 | MCP Server 与 MCP 暴露的 Tool 是两个不同层次吗？ | 是。MCP Server 是持久 Plugin Entity；MCP Tool 是 Session 建立后的运行期发现投影。 |
| 8 | Agent、Skill、MCP 的生命周期分别由谁负责？ | 治理状态由 Kernel；Agent 工作状态由 AgentRegistry；Skill 领域状态由 Skill Domain Repository；MCP 进程状态由 MCPSessionManager/Adapter。 |
| 9 | Kernel 如何引用领域实体而不复制业务数据？ | 使用稳定 `domain_ref`/`identity_ref`，并在 Application Service 中做读取与权限解析；Kernel 只做治理判断。 |
| 10 | 安装、注册、启停、升级、卸载、授权、执行、审计是否形成完整生命周期？ | 目前只对 MCP 形成较完整的安装证据链；Agent/Skill/Provider/Runtime 没有统一安装升级卸载闭环，授权与审计也未贯穿所有路径。 |
| 11 | 是否支持多租户、多 Company、跨 Project 授权和隔离？ | 当前只有单进程/单 Root 隔离；没有统一 Company/Project/tenant scope 进入 PluginRecord、Session 或 Kernel 执行授权。 |
| 12 | 如何与 CLI/API 保持一致？ | 两者必须调用同一 Application Service；HTTP 走 Principal/scope，CLI 走显式 actor/权限适配。当前 Plugin CLI 与 HTTP 在发现、授权、审计上下文上存在差异，需要收口。 |
| 13 | 哪些注册表是事实源、领域仓库、运行期容器或投影？ | 见第 3 节矩阵：PluginRecord 是治理事实；Agent/Skill/MCP/Provider/Model/Runtime 是领域事实；Tool/Session/Discovery 是运行期或投影；旧 MCPRegistry 当前未接线。 |
| 14 | 是否存在权限绕过、身份冲突、生命周期失同步或审计缺失？ | 存在治理风险：Kernel 执行无 Principal/Company/Project，health 可假阳性，审计 actor/trace 不一致，Provider 身份漂移，Agent Identity 投影模块缺失，Skill 格式不一致。 |

---

## 7. 当前问题与风险

| ID | 等级 | 问题 | 证据 | 影响 |
|---|---|---|---|---|
| R-01 | P1 | Domain Entity 与 Plugin Identity 无正式引用 | Kernel 无 `domain_ref`；Agent/Skill/Provider 未见同步 | 统一治理无法证明“这个插件记录就是那个领域实体” |
| R-02 | P1 | Kernel health 假阳性 | `kernel.py:433-442` 对 agent/skill/tool/model 直接可能 OK | 运维可能把“未验证”当成“健康可用” |
| R-03 | P1 | Kernel 审计丢失 actor/request trace | `kernel.py:128-132` actor 固定、trace_id 用 plugin_id | 无法把 HTTP 请求、领域操作和业务审计串起来 |
| R-04 | P1 | Kernel 审计 best-effort | `kernel.py:135-136` 失败只 warning | 合规场景下审计缺失可能被业务成功掩盖 |
| R-05 | P1 | 无 Company/Project/tenant scope | Kernel record/execute/Resolver 中仅有单 root 边界 | 无法表达跨公司、跨项目授权和隔离 |
| R-06 | P1 | Agent Identity 投影读不到 Agent Registry | `services/organization/identity.py:177-182` 导入不存在的 `.session.agent_registry` 并吞异常 | Agent Identity 显示名/引用退化为裸 ID |
| R-07 | P1 | Skill Loader 与 Skill Search 格式不一致 | `loader.py:78-95` 写扁平；`skill_search.py:27-28` 读嵌套 | 外部 Skill 可能写成功但搜索/发现不到 |
| R-08 | P2 | Provider 治理身份与运行配置漂移 | Kernel 内置 provider 记录；`management.py:60-65` 管理 `providers.json` | 无法确认 Kernel Provider 记录对应的真实运行配置 |
| R-09 | P2 | CapabilityRegistry 路径/接线不明确 | `capabilities.py:672-680` 定义 `<root>/workspace`；`project_detail.py:351` 传 `root/org` | 可能读到非预期目录，展示计数与真实能力池不一致 |
| R-10 | P2 | Tool 存在静态目录与运行期容器两套入口 | `plugins/tools/executor.py:63` vs `tool.py:295` | 权限、schema、审计语义可能随入口不同而漂移 |
| R-11 | P2 | Workflow 有多种持久表达 | `work/workflows/store.py:39`；`organization/workflow.py:214`；`capabilities.py` 模板 | 不能直接合并；需明确定义、模板、项目 workflow、run 的边界 |
| R-12 | P2 | CLI/API 发现和审计行为不一致 | CLI `main.py:2780-2790` 扫描；HTTP `plugins.py:241-251` 不扫描；CLI actor 为本地值 | 同一 Plugin 在 CLI 和 API 中可能出现不同状态视图 |
| R-13 | P2 | 通用安装/升级/卸载仅 MCP 有真实闭环 | `mcp_installer.py` 有完整证据链；其他类型无对应 Application Service | 不能宣称所有插件类型具备完整生命周期 |
| R-14 | P3 | 旧 `MCPRegistry` 未接线 | `plugins/mcp/client.py:523`；静态搜索无生产构造 | 死代码/兼容风险，不应直接删除 |

### 7.1 关于原报告 P0 的修正

原报告把 RD-005 定为 P0，并描述为“两个平行 Plugin Kernel”。独立复核认为：

- “两个 Kernel”证据不足；
- 多个领域 Store 的存在是合理分层；
- 但缺少治理引用、统一权限、审计关联和租户 scope 是真实 P1 架构缺口。

因此建议将 RD-005 的总体风险定为 **P1**，并把“删除/合并目录”类动作降级为
“先建立契约、再按依赖迁移”。

---

## 8. KEEP / REFACTOR / MERGE / DEPRECATE / DELETE / CONNECT 清单

### 8.1 KEEP

| 文件/符号 | 实际调用者/事实归属 | 建议 | 验收 |
|---|---|---|---|
| `infrastructure/plugins/kernel.py::PluginRecord/Registry/Lifecycle` | CLI、HTTP Plugin API、MCP Installer | 保留为唯一治理核心 | 所有 Plugin 写操作仍经 Kernel；无第二 Registry |
| `plugins/agents/{types,store,registry}.py` | CLI Agent/Skill、Execution、Scheduler | 保留独立领域事实 | Agent/Skill 现有 CLI/执行回归通过 |
| `plugins/mcp/client.py::StdioMCPClient` | MCPAdapter | 保留唯一 MCP 进程实现 | MCP 真实 start/list/call/stop 回归 |
| `infrastructure/plugins/mcp_session_manager.py` | HTTP/CLI MCP 会话 | 保留唯一 Session Manager | 并发/停止/进程清理测试通过 |
| `infrastructure/plugins/mcp_runtime.py::MCPAdapter` | Session Manager | 保留运行期适配器 | 权限拒绝、Tool 调用审计通过 |
| `infrastructure/plugins/mcp_installer.py` | CLI/API MCP 安装 | 保留安装证据链 | 安装/更新/卸载隔离 Root 验收 |
| `infrastructure/llm/providers/{control_plane,model_catalog,management}.py` | CLI/Provider 管理 | 保留运行时 Provider/Model 权威 | Secret、引用和配置行为不变 |
| `services/execution/runtime/{types,store,registry}.py` | CLI/Execution | 保留 Runtime 领域事实 | Runtime 注册/解析测试通过 |
| `services/work/workflows/{store,engine}.py` | Workflow CLI/执行 | 保留 Workflow 定义/run 领域 | Workflow 状态机回归 |
| `services/organization/workflow.py::WorkflowSection` | 项目 workflow | 保留项目 workflow 语义 | 项目 workflow 回归 |

### 8.2 REFACTOR

| 文件/符号 | 当前问题 | 建议动作 | 风险/依赖 | 验收 |
|---|---|---|---|---|
| `kernel.py::PluginRecord` | 无 `domain_ref`、无 owner/scope | 增加可选引用字段与 schema 版本；不复制领域数据 | 需迁移兼容、历史记录默认空 | 新旧记录均可读；解析行为有测试 |
| `kernel.py::plugin_health` | 类型白名单导致假阳性 | 改为真实 adapter/health probe；未知返回 `UNKNOWN/PROBE_UNAVAILABLE` | 不能启动 Plugin 进行探测 | agent/skill/tool/model 不再无条件 OK |
| `kernel.py::_audit` | actor 固定、trace 不统一、异常吞掉 | 接收 actor/request_id/decision；明确 strict/non-strict 策略 | HTTP 审计 strict 与领域审计需分层 | 请求审计可关联 Kernel 事件 |
| `kernel.py::resolve_plugin` | 只做 capability + enabled | 补依赖、版本范围、冲突解释；保持确定性 | 需先固定版本/依赖 schema | 解析结果可解释、非法状态 fail-closed |
| `plugins/skills/loader.py` 与 `skill_search.py` | 落盘/读取格式不一致 | 统一读写契约，兼容历史两种格式 | 不能丢失既有 Skill | Loader 写入后 skill_search 能读到 |
| `services/organization/identity.py::project_agent` | 导入不存在模块并吞异常 | 改为读取权威 Agent Registry；不可读时明确标记 `profile_unresolved` | 影响 Identity 投影 | Agent 显示名和 `profile_ref` 正确 |
| `services/organization/capabilities.py::CapabilityRegistry` | 路径语义不明确、接线少 | 先统一 root 契约；明确它是能力池/展示层还是领域仓库 | 需确认生产目录实际结构 | 同一 Root 下 list 计数与文件一致 |
| `plugins/tools/tool.py` 与 `plugins/tools/executor.py` | 两套执行入口 | 明确统一执行服务或明确不同用途；不能各自决定权限 | 需先盘点 CLI/Agent 实际入口 | 相同 Tool 在两条路径权限结果一致 |

### 8.3 MERGE

只允许合并“身份引用、授权入口、审计关联、投影视图”，不允许合并领域 Store。

| 合并对象 | 不允许做什么 | 建议 |
|---|---|---|
| Plugin Identity 映射 | 不合并 Agent/Skill/MCP 的业务字段 | 建统一 `domain_ref` 适配层 |
| Principal/Authorization | 不让 Plugin Router、MCP Router 各自实现一套认证 | 统一使用 `apps/api/security.py` |
| Audit 关联 | 不把 AuditStore 与 EventStore 合并 | 用 request_id/actor_id/plugin_id 做关联 |
| Tool 发现投影 | 不把 MCP Tool 写成持久 Tool Entity | 统一只读 Discovery 接口 |

### 8.4 DEPRECATE

| 符号 | 原因 | 处理方式 |
|---|---|---|
| `plugins/mcp/client.py::MCPRegistry` | 当前无生产构造点；真实链路是 Session Manager/Adapter | 标记 deprecated，保留 import/兼容；独立任务确认后删除 |
| `plugins/skills/skill.py` 中未接线的运行期 SkillRegistry | 未发现生产装配点 | 先标记“非生产装配”，不要直接删除 |
| Tool 运行期容器中未被使用的部分 | 未发现生产构造点 | 保留为领域运行期实现，补接线或明确边界 |

### 8.5 DELETE

**本轮不建议直接删除任何符号或文件。**

原因：

- 旧 Registry/内存 Registry 可能被外部脚本或测试间接引用；
- 领域 Store 与运行期容器承担不同语义；
- 当前工作区存在大量并行未提交修改，删除会扩大冲突面；
- 任何删除都应由独立任务完成，先有引用证据、迁移方案和回归测试。

### 8.6 CONNECT

| 领域对象 | 应连接到的统一治理 | 连接方式 | 依赖 |
|---|---|---|---|
| Agent Domain | PluginRecord `type=agent` | `domain_ref={kind:agent,id:<agent_id>}` | Agent Registry 稳定 ID |
| Skill Domain | PluginRecord `type=skill` | `domain_ref={kind:skill,id:<skill_id>}` | Skill Store/Loader 统一格式 |
| MCP Server | PluginRecord `type=mcp` | 已有 Kernel 注册；补标准 domain_ref | Installer/Kernel 契约 |
| Provider | PluginRecord `type=provider` | 引用 `providers.json:<provider_id>` | Provider management 同步/校验 |
| Model | PluginRecord `type=model` | 引用 `models.json:<model_id>` | Model Catalog ID 规则 |
| Runtime | PluginRecord `type=runtime` | 引用 RuntimeRegistry ID | Runtime identity 稳定化 |
| External Executor | PluginRecord `type=executor` | 以 adapter identity 引用 YAML ID | External registry 稳定 ID |
| Workflow Template | PluginRecord `type=workflow` | 引用模板 ID；run 不成为 Plugin | Workflow domain 契约 |

---

## 9. 迁移顺序与依赖

### Phase 0：冻结契约（必须先做）

1. 明确 `plugin_id`、`domain_ref`、`manifest_ref`、`install_evidence_ref` 的字段语义。
2. 明确治理生命周期与领域/运行状态的边界。
3. 明确 Kernel `ENABLED` 不等于 Agent `WORKING` 或 MCP `RUNNING`。
4. 明确 Company/Project scope 不写入 Manifest，而由独立 Binding/Grant 表达。

验收：设计评审通过；新旧记录兼容读取；不改变现有 API 响应。

### Phase 1：Kernel 契约扩展

1. 为 PluginRecord 增加可选 `domain_ref`、`schema_version`。
2. 旧记录缺少这些字段时按 `UNRESOLVED` 处理，不伪造。
3. 增加只读解析/解释 API，先不开放写迁移。

依赖：Phase 0。  
风险：历史 `plugins.json` 无版本字段；迁移必须可逆、幂等、无数据重写。

### Phase 2：MCP Server 正式接入

1. 把 MCP Installer 的 `plugin_id` 与 Kernel 记录作为唯一 Server 身份。
2. Installer 安装证据只引用 Server identity，不成为 Registry。
3. 明确 Session/Tool 是运行期投影。

依赖：Phase 1；MCP 现有验收。  
验收：安装/启动/调用/停止/卸载仍通过现有 MCP 测试；Root A/B 不串数据。

### Phase 3：Agent / Skill 引用接入

1. 为 Agent Registry 记录补稳定 identity 映射，不搬迁 `agents.json`。
2. 为 Skill Store 记录补稳定 identity 映射，不搬迁 `skills.json`。
3. 修正 `SKILL.md` Loader 与 `skill_search` 的格式契约。
4. 修复 Agent Identity 投影对权威 Agent Registry 的读取。

依赖：Phase 1；Agent/Skill CLI 回归。  
验收：Kernel 可列出 Agent/Skill 治理记录，且 domain_ref 能解析到真实领域实体。

### Phase 4：Provider / Model / Runtime / External Executor

1. Provider Kernel 记录引用 `providers.json` 的 provider ID。
2. Model 记录引用 `models.json` 的 model ID。
3. Runtime 记录引用 RuntimeRegistry ID。
4. External Executor 记录引用 external YAML ID。
5. 不在 Kernel 存 Secret 或真实配置值。

依赖：Phase 1；Provider/Runtime 管理服务稳定。  
验收：同一 ID 在领域与 Kernel 中可双向解释；Secret 不出现在 Kernel/HTTP 响应。

### Phase 5：统一权限与审计传播

1. HTTP Principal/scope 传入 Application Service。
2. Kernel 领域审计接收 `actor_id/request_id/action/decision`。
3. 明确 HTTP AuditStore 与领域 EventStore 的边界。
4. 对未明确规则的写入口保持 deny-by-default。

依赖：Phase 1-4 至少完成身份引用，否则审计无法稳定关联 plugin_id。  
验收：认证失败、授权拒绝、业务失败和成功请求均产生正确的审计/安全事件。

### Phase 6：Company / Project / Workforce scope

1. 新增治理层 `PluginBinding` / `PluginGrant` 设计，而不是把 scope 写入 PluginRecord。
2. Company/Project 只绑定引用；领域实体保留自身归属。
3. Runtime session 必须带 scope 标识，禁止跨 Root/Company 复用。

依赖：Identity/Company/Project 领域稳定。  
验收：Root A/B、Company A/B、Project A/B 的列表和执行均不串数据。

### Phase 7：清理与废弃

1. 标记旧 `MCPRegistry`、未接线运行期 Registry 为 deprecated。
2. 增加引用检查和回归测试。
3. 只有在独立任务中证明零生产调用、零测试依赖后，才允许删除。

依赖：所有前序阶段完成。  
验收：删除前必须有迁移记录和可回滚证据。

---

## 10. CLI / API 统一接入方案

### 10.1 调用链目标

```text
CLI / HTTP / Web / Desktop / External Agent
                ↓
Application Service (统一业务入口)
                ↓
Plugin Governance Core (Kernel)
                ↓
Domain Repository / Runtime Adapter
                ↓
AuditStore / EventStore (各自边界)
```

### 10.2 发现语义

当前 CLI `plugin list/status` 会扫描 Manifest 并可能写注册表；HTTP `GET /api/v1/plugins`
不扫描。这是不应长期保留的差异。

建议：

- 读请求只读，不隐式注册；
- 单独提供显式 `factory plugin sync` / `POST /api/v1/plugins/discover`；
- 显式发现动作必须声明 actor、scope、结果和审计；
- 在兼容期，CLI 可保留扫描，但应明确输出“本次注册了哪些插件”，不能把扫描副作用伪装成普通读取。

### 10.3 权限 scope

当前 HTTP 已有：

- `plugin:read`
- `plugin:manage`
- `plugin:admin`
- `mcp:manage`
- `mcp:call`
- `mcp:install`

建议补充但不改变本轮实现：

- `plugin:install`：安装/升级/卸载类通用操作；
- `plugin:bind`：Company/Project 绑定；
- `plugin:execute`：显式执行 Plugin；
- `plugin:audit:read`：读取治理审计。

规则：

- `plugin:read` 不隐含 `plugin:manage`；
- `plugin:manage` 不隐含 `plugin:install` 或 `plugin:execute`；
- `mcp:manage` 不隐含 `mcp:call`；
- `api:write` 不隐含 Plugin/MCP 管理；
- 未知写路由继续 deny-by-default。

### 10.4 CLI actor

CLI 必须显式产生 actor identity；不能默认 `system`。对于本地单用户模式，可以映射到
本机 Identity，但审计必须显示实际 actor，而不是固定字符串。

---

## 11. 多 Company / Project / 权限 / 审计设计

### 11.1 Root 与租户边界

`Factory Root` 是当前的数据根边界，API 已有单进程 root 锁。Root 隔离不能替代 Company
或 Project 授权：

- Root 隔离解决“不同安装/测试环境不串数据”；
- Company/Project scope 解决“同一 OS 内不同业务主体不串权限”；
- 两者都必须存在。

### 11.2 Plugin 身份、Company、Project 的关系

建议拆成三个层次：

1. **Plugin Identity**：Root 内稳定的治理身份。
2. **Domain Ownership**：Agent/Skill/MCP/Provider 等实体自身的公司/部门/项目字段。
3. **Plugin Binding / Grant**：
   - `plugin_id`
   - `company_id` / `project_id`
   - `scope`
   - `actions`（read/execute/manage）
   - `valid_from` / `valid_until`
   - `granted_by`

Binding/Grant 是独立关系事实，不写入 Manifest，不复制 Agent Profile。

### 11.3 专业角色与 Identity

- `services/organization/identity.py` 已建立 `identity/identities.json`，Identity 类型为
  `human|agent`，见 `identity.py:36, 99-105`。
- `Role`/`Employee`/`AgentEntity` 是专业领域对象，不应被合并成 Plugin。
- 专业角色通过 `role_id`、`industry`、`workforce` 引用进入执行/授权链。
- Plugin Manifest 不应持有 Company/Role 的可变业务状态。

### 11.4 Runtime identity

运行期必须有四元组：

```text
identity_id (谁)
plugin_id (使用哪个治理插件)
domain_id (具体领域实体)
scope (company/project/root)
```

Agent Runtime、MCP Session、Tool Executor 都必须能获得该上下文；没有上下文时只能
执行明确安全的本地/系统操作，不能默认跨租户。

### 11.5 Audit / Evidence 边界

- **AuditStore**：安全、治理、HTTP 请求、审批、安装和权限拒绝证据。
- **EventStore**：Agent/Skill/Workflow/Runtime 等领域生命周期事件。
- 两者不合并，但必须共享可关联的 `request_id`、`actor_id`、`plugin_id`、`domain_id`。
- HTTP 审计 strict 失败必须阻止成功响应；Kernel 领域审计若采用 non-strict，
  必须明确记录“审计失败”并产生可观测告警，不能静默。
- 安装/卸载等生产副作用必须使用 strict 审计或明确失败状态。

---

## 12. 尚未证实的内容

1. 本轮未运行测试套件，因此现有测试是否全部通过未由本任务重新证明。
2. 未读取生产 `~/.factory` 内部数据，无法证明生产中存在哪些 Agent、Skill、MCP 或
   CapabilityPool 实体。
3. 静态搜索未发现 `ToolRegistry(...)`、`ToolExecutor(...)`、
   `SkillRegistry(...)`（运行期版本）、`MCPRegistry(...)` 的生产构造，但不能完全排除
   动态导入或外部脚本调用。
4. `CapabilityRegistry` 的实际生产根目录和现有数据分布未验证；其 `<root>/workspace`
   与调用方传入 `root/org` 的路径语义需要后续确认。
5. 当前工作区有大量未提交修改，代码观察是当前工作区快照，不等于任何已发布版本。
6. MCP Installer 的真实安装/卸载能力有既有报告和代码，但本任务未重新执行安装。
7. Agent/Skill 的领域 Store 当前主要按单进程本地 JSON 语义使用；跨进程并发写入风险未被
   本任务实测。
8. Company/Project 授权尚不存在统一事实；本报告给出的是目标设计，不是已实现能力。

---

## 13. 明确架构裁决

### 裁决 1

**Plugin Kernel 是唯一治理核心，不是唯一领域事实源。**

因此不得为了“统一”而合并 Agent/Skill/MCP/Provider 的专业 Store。

### 裁决 2

**每个纳入治理的领域实体必须有稳定 `domain_ref`。**

没有 `domain_ref` 的 PluginRecord 只能被视为“未解析/仅有元数据”，不能返回健康或可执行。

### 裁决 3

**PluginRecord 不复制领域业务数据。**

Agent Profile、Skill 内容、MCP Server 配置、Provider Secret、Model 元数据和 Runtime 状态
继续由各自权威仓库持有。

### 裁决 4

**Tool 默认不是持久 Plugin Identity。**

Tool 是 Definition 或 Runtime Handle；只有独立安装/治理需求成立时才升级为 Plugin Entity。

### 裁决 5

**MCP Server、MCP Session、MCP Tool 分层。**

Server 是治理实体；Session 是进程内运行期状态；Tool 是会话发现投影。

### 裁决 6

**治理生命周期与运行状态分离。**

Kernel `ENABLED` 不能替代 Agent `WORKING`、MCP `RUNNING` 或 Tool `AVAILABLE`。

### 裁决 7

**Company/Project scope 通过独立 Binding/Grant 表达，不写入 Manifest。**

这样才能同时支持同一插件在多 Company/Project 中的不同授权，而不复制领域实体。

### 裁决 8

**统一审计不等于合并 EventStore。**

AuditStore 与 EventStore 各自保持职责边界，通过 request/actor/plugin/domain 关联。

### 最终状态

**PARTIALLY_ACCEPTED**

原因：

- RD-005 的核心问题已定位并形成可执行目标架构；
- “双 Kernel”原结论被否定；
- 但统一 `domain_ref`、Company/Project scope、actor 贯穿、严格审计、Agent/Skill 身份接入
  尚未实现；
- 因此本轮不能判定为全部完成或生产闭环已完成。

---

## 14. 本轮只读检查与保护证据

### 14.1 Git 基线

- 分支：`main`
- HEAD：`1b436056e66709e79b815dfd77812e418f4674f8`
- `git stash list | wc -l`：`0`
- 工作区 `git status --porcelain | wc -l`：`362`
- 目标报告创建前不存在：
  `docs/audit/AI_FACTORY_OS_RD005_PLUGIN_GOVERNANCE_ARCHITECTURE.md`

### 14.2 生产 Root 保护

只读检查基线：

```text
/home/shenl/.factory mtime=1795352244 size=4096
```

本轮：

- 未运行 `factory` 写命令；
- 未启动 API/MCP Server；
- 未读取或修改 `~/.factory` 内部业务数据；
- 未对生产 Root 执行注册、启用、禁用、安装或卸载。

### 14.3 文件保护

- 未修改任何代码、测试或配置；
- 未修改 `docs/audit/AI_FACTORY_OS_REPOSITORY_REDUNDANCY_AUDIT.md`；
- 未修改 `docs/audit/AI_FACTORY_OS_REDUNDANCY_REGISTER.md`；
- 未修改 `docs/audit/AI_FACTORY_OS_CODEX_REDUNDANCY_REVIEW.md`；
- 未触碰 Hermes 的 MCP Router、MCP Adapter、MCP Session Manager 或专项测试；
- 仅新增本报告文件。

### 14.4 Git 操作

未执行：

- `git reset`
- `git clean`
- `git stash`
- `git checkout`
- `git restore`
- `git commit`
- `git push`

---

## 15. 推荐下一步

1. 先批准 `PluginRecord`/`domain_ref` 契约，不在本任务内改代码。
2. 为 Agent、Skill、Provider、Runtime 建立只读身份映射验收用例。
3. 修正 Kernel health 的假阳性语义，健康未知必须显式 `UNKNOWN`/`PROBE_UNAVAILABLE`。
4. 把 HTTP Principal、request_id 和 actor 传入 Application Service 与 Kernel 审计。
5. 独立处理 Skill Loader/Search 格式缺陷。
6. 再评估 Company/Project Binding/Grant 的持久化边界。
7. 完成上述后，另开任务评估旧 `MCPRegistry` 和未接线运行期 Registry 的废弃。

