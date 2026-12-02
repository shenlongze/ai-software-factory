# AI Factory OS 全仓库冗余审计独立复核

> 复核日期：2026-11-22
> 复核者：Codex
> 性质：只读独立复核；未修改代码、测试、配置、生产数据或既有报告
> 复核基线：branch `main` / HEAD `1b436056e66709e79b815dfd77812e418f4674f8` / stash 0
> 工作区基线：267 modified-or-deleted + 88 untracked = 355 项
> 被复核报告：
> - `docs/audit/AI_FACTORY_OS_REPOSITORY_REDUNDANCY_AUDIT.md`
> - `docs/audit/AI_FACTORY_OS_REDUNDANCY_REGISTER.md`

---

## 0. 结论摘要

本轮不以目录名、类名或报告自述作为结论依据，而按「真实构造者 → 持久化路径 → 读写方法 → 生产调用者」逐项追踪。结论如下。

| ID | 原始主张 | 独立结论 | 复核风险 | 处置方向 |
|---|---|---|---|---|
| RD-001 | 两个 MCP Manager 方法无调用者、无测试 | PARTIALLY_CONFIRMED | P2 | 无生产调用者，但测试直接调用；不得直接删除 |
| RD-002 | 三处探活重复 | CONFIRMED | P3 | 可抽公共探测内核，保留三种返回语义 |
| RD-003 | 15 个 store 完全重复原子写 | PARTIALLY_CONFIRMED | P2 | 只确认原子写模式重复，不是 15 个同构 Store |
| RD-004 | 10 个空壳目录 | CONFIRMED | P3 | 可清理，但先查动态导入/打包；原报告数量表述自相矛盾 |
| RD-005 | `plugins/` 与 `infrastructure/plugins/` 两套注册事实源 | PARTIALLY_CONFIRMED | P1 | 不是两个 Kernel；存在独立 Agent/Skill 持久事实，需先定领域边界 |
| RD-006 | Selector 已不在业务路径 | REJECTED（精确主张） | P2 | `CostAwareSelector` 仍活跃；只能文档化/渐进迁出 |
| RD-007 | 生产代码已无旧名 import，桥可退役 | REJECTED | P2；删除风险高 | AST 实测 156 处旧名 import；当前桥是运行依赖 |
| RD-008 | `_factory_*_pkg_dir()` 恒返回 `True` | CONFIRMED | P3 | 可低风险清理；先处理 `exec.cli` 别名依赖 |
| RD-009 | 两个 `CapabilityRegistry` 同名不同物 | CONFIRMED | P3 | 仅改名，不合并 |
| RD-010 | 两个 `project_adoption.py` 实际是分层 | CONFIRMED | P3 | 保留分层，去掉对 `exec` 别名的隐式依赖 |
| RD-011 | Project 双表示/重复事实源 | PARTIALLY_CONFIRMED | P2 | 只有一个活跃可变事实源；另有 dormant ProjectSpaceStore 设计冲突 |
| RD-012 | MCP Client/Adapter/SessionManager 必须保留 | CONFIRMED | KEEP | 不动 |
| RD-013 | ExecutionService/Runner/Dispatcher 必须保留 | CONFIRMED | KEEP | 不动 |
| RD-014 | CLI `json.dumps` 是 stdout，不是写盘 | CONFIRMED | KEEP | 结论成立，原报告描述略不完整 |
| RD-015 | 两个 ApprovalStore 同文件双写，P0 | REJECTED（P0 双写主张） | P2（遗留重复）；另有 P1 审批契约缺陷 | Governance 为审批记录权威；Execution 只保留引用/兼容读取 |

**总判断**：原报告发现了一批真实的结构冗余和维护风险，但三项重点问题中：

1. **RD-015 的“同一文件双写、静默覆盖、P0”不成立**：两个 Store 实际落在不同目录，且 Execution 写入方法没有生产调用者。
2. **RD-005 的“两套插件注册表、P0”证据不足**：Kernel 与领域目录不是两个平行 Kernel；但 Agent/Skill 确有独立持久事实，需明确治理引用关系。
3. **RD-011 的“多个可修改 Project 事实源”不成立**：`org/projects.json` 仍是唯一活跃可变事实源；`contracts` 是 DTO，`ProjectDefinition` 是配置投影，`ProjectSpaceStore` 目前是未接线设计。

同时发现原报告遗漏的一项高风险相邻缺陷：**Governance 新审批使用小写 `approved`，而 Release/Rollback/Artifact Apply 三处消费者只比较大写 `APPROVED`**，合法审批可能被当作未批准。

---

## 1. 复核方法

本轮执行的是只读静态调用链复核：

- 使用 `rg` 查找类/函数定义、构造点、方法调用、持久化路径。
- 使用 `sed` 读取真实实现与上下文。
- 使用 `find`、`du` 核对空壳目录和 Store 数量。
- 使用只读 Python AST 解析器统计 `compat_aliases.py` 中的旧名 import；不导入项目模块，不执行项目代码。
- 未运行测试、CLI、HTTP API、安装/卸载或任何会写文件的命令。
- 未读取或修改生产 `~/.factory`。

判定语义：

- **CONFIRMED**：原报告核心事实和影响判断均成立。
- **PARTIALLY_CONFIRMED**：存在真实重复/重叠，但路径、影响、严重度或结论表述不准确。
- **REJECTED**：按当前代码，原报告的关键因果或“生产不可用/同文件双写”等主张不成立。
- **INCONCLUSIVE**：仅靠当前静态代码无法证明，例如仓库外动态 import。

---

## 2. 三个重点问题的架构裁决建议

### 2.1 RD-015：审批双写

#### 真实路径

Governance 版：

- `src/ai_factory_os/services/governance/store.py:75` `ApprovalStore`
- `:78` `_filename = "approvals.json"`
- `:79` `_section = "approvals"`
- `:86-89` `__init__` 保存传入目录，文件为 `<dir>/approvals.json`
- `:106-111` `_write()` 为整文件原子替换
- `:113-118` `save()` 读整库、改一条、写整库

它的真实构造点均传 `<root>/governance`：

- `apps/cli/main.py:2658`：`ApprovalStore(ctx.root / "governance")`
- `src/ai_factory_os/services/governance/gates.py:56-57`
- `src/ai_factory_os/bootstrap/wiring.py:64-65`
- `src/ai_factory_os/services/execution/kernel/cli.py:543`
- `src/ai_factory_os/services/delivery/release_service.py:248-250`
- `src/ai_factory_os/services/operations/rollback_service.py:32-35`

Execution 版：

- `src/ai_factory_os/services/execution/kernel/store.py:239-244` `ApprovalStore(_SectionStore)`
- `:259` 由 `ExecStore(exec_dir)` 构造
- `src/ai_factory_os/services/execution/kernel/cli.py:80-81` 固定传入 `<root>/exec`
- `execution/kernel/store.py:69-77` 除 `<root>/exec/approvals.json` 外，还会合并 `<root>/projects/*/exec/approvals.json`
- `:320` `ExecStore.save_approval()`
- `:323` `ExecStore.get_approval()`
- `:326` `ExecStore.list_approvals()`

因此两者不是同一路径：

- Governance：`<root>/governance/approvals.json`
- Execution：`<root>/exec/approvals.json`，另有项目分片读取

#### 是否存在真实双写

不存在当前生产双写证据：

- 全仓 `save_approval(` 只命中 `execution/kernel/store.py:320` 的方法定义，没有调用者。
- `ExecStore.get_approval()` 的唯一非测试调用是 `apps/cli/main.py:2687`，属于审批通过后的旧执行事件兼容读取；读不到时静默跳过。
- `execution/kernel/cli.py:454` 仅 `list_approvals()` 做状态展示。
- Governance 的创建、决定、应用链路均在 `governance/service.py`，写入 `<root>/governance/approvals.json`。

结论：原报告把“相同文件名 + 相同 section”直接推断为“同一份业务事实”，遗漏了构造目录这一关键事实。当前是**重复且基本未使用的兼容类**，不是活跃双写。

#### 仍存在的真实风险

1. **潜在误用**：`ExecStore.save_approval()` 仍是公开方法；未来若有人调用，会形成第二个审批持久入口。
2. **模型漂移**：
   - Governance `ApprovalRecord` 有 `subject_type`、`subject_id`、`artifact_ids`、`requested_by`、`history`，见 `governance/store.py:22-50`。
   - Execution `ApprovalRecord` 没有这些字段，见 `services/execution/types.py:259-282`。
   - 两边不是同一个类，语义已分叉。
3. **审批决策大小写契约不一致（原报告遗漏）**：
   - Governance 创建 `pending`，决定映射为小写 `approved/rejected`：`governance/rules.py:42-46`、`governance/service.py:115-137`。
   - `governance/gates.py:44-53` 知道新旧数据混合，显式 `lower()` 归一化。
   - 但以下消费者只比较大写：
     - `services/delivery/release_service.py:254`
     - `services/organization/artifact_lifecycle.py:460`
     - `services/operations/rollback_service.py:314`
   - 新创建的 Governance 审批记录为 `approved`，这三处会判定失败。该问题独立于 RD-015，优先级应为 P1。

#### 其他 Approval 文件不是同一事实

- `<root>/org/approvals.json`：`organization/approval.py:181-189`，持久化 `ApprovalGate`，服务组织工作流门禁。
- `<root>/product/approvals.json`：`work/product/store.py:49`、`:172-205`，分 `gates/requests/decisions`，服务产品门禁。

这两者是不同业务事实，不应因为文件名相同就合并进 Governance ApprovalStore。

#### 架构裁决建议

- **Governance 是人工审批决定及其审计历史的唯一权威持久入口。**
- Execution 不拥有第二套 Approval CRUD；执行域只保存 `approval_id` 引用、执行请求与证据关联。
- 现有 `execution/kernel/store.py::ApprovalStore` 应视为兼容遗留：先冻结、标注 deprecated、禁止新增写调用者；确认无外部 import 后删除或改为只读适配器。
- `org/approval.py` 与 `product/store.py` 的审批保持领域事实，统一到公共审批契约/策略语义，而不是合并同一物理文件。
- 在任何清理前，先单独修复 `decision` 大小写归一化，不能把它混入 Store 删除任务。

---

### 2.2 RD-005：插件治理边界

#### Kernel 的真实权威范围

`src/ai_factory_os/infrastructure/plugins/kernel.py`：

- `:30-34` `PLUGIN_TYPES` 包含 `agent/skill/tool/mcp/...`
- `:37-44` 统一生命周期 `DISCOVERED → REGISTERED → ENABLED/DISABLED → RETIRED`
- `:86-100` 持久化到 `<root>/ops/plugins/plugins.json`
- `:295-329` `register_plugin`
- `:331-346` `unregister_plugin`
- `:398-411` `get/list` 只读
- `:414-431` `plugin_status` 做生命周期迁移和 Plugin 审计
- `:433-442` `plugin_health`
- `:476-498` `resolve_plugin` 做确定性解析

Kernel 同时承担：

- 插件治理记录与状态。
- Manifest 扫描注册，`kernel.py:241-292`。
- Provider/Executor 内置插件与执行器注册。
- Plugin 审计事件。

#### 领域侧真实注册表

1. **AgentRegistry 是持久领域事实**
   - `plugins/agents/registry.py:37` `AgentRegistry`
   - `plugins/agents/store.py:115-120` 持久化 `<root>/agents/agents.json`
   - `plugins/agents/types.py:22-50` Agent 生命周期为 `AVAILABLE/WORKING/OFFLINE`，含 `current_task`
   - 生产装配点包括 `apps/cli/commands.py:446,458,534,545,577,1978,2152,2296,2349,4299`
   - 执行编排也使用：`services/execution/orchestration/pipeline.py:56`、`services/work/assignment/allocator.py:31-32`、`workflows/engine.py:35` 等。

2. **持久 Skill 目录是另一个领域事实**
   - `plugins/agents/registry.py:189` `SkillRegistry`（持久目录）
   - `plugins/agents/store.py:122-125` 持久化 `<root>/skills/skills.json`
   - CLI 通过 `apps/cli/commands.py:605,616` 使用。

3. **运行期 ToolRegistry 不是持久身份源**
   - `plugins/tools/tool.py:225` `ToolRegistry`
   - `:238` 仅内存字典 `self._tools`
   - 全仓没有生产构造 `ToolRegistry(...)`；仅作为 MCP Tool 组合/执行运行期容器被类型引用。
   - 因此它不是“第二套插件持久注册表”。

4. **旧 MCPRegistry 未被使用**
   - `plugins/mcp/client.py:523` `MCPRegistry`
   - 除自身模块定义/导出外，全仓无构造点。
   - 真正生产链路是 `MCPSessionManager → MCPAdapter → StdioMCPClient`，不是 `MCPRegistry`。

5. **还有同名但不同语义的内存 SkillRegistry**
   - `plugins/skills/skill.py:167` `SkillRegistry`，纯内存、绑定 ToolRegistry、负责技能到工具权限链。
   - 没有发现生产构造点；不能与 `plugins/agents/registry.py::SkillRegistry` 混为一谈。
   - 原报告没有明确区分“持久 Skill 目录”和“内存 Skill 执行组合”。

#### 是否存在第二套插件身份/生命周期

- 对**同一插件包身份**：没有证据表明 `plugins/` 与 `infrastructure/plugins/` 同时写同一个身份记录、状态文件或权限事实。
- 对**专业领域对象**：Agent 与 Skill 确实各自维护持久身份和状态，且没有自动映射到 Kernel 记录。
- `plugins/` 对 `infrastructure/plugins/` 基本无依赖；反向存在依赖，例如 `mcp_installer.py` 使用 `plugins/mcp/client.py` 的 `StdioMCPClient`。这是实现复用，不是双 Kernel。

结论：原报告“两个平行注册表”的命名不准确；但“Agent/Skill 专业身份尚未纳入统一治理引用”是真实的治理缺口。不能仅凭目录不同判 P0。

#### 合理关系建议

- Kernel 管**插件包/治理对象**：安装、注册、启用、禁用、权限、策略、生命周期、审计。
- 领域 Store 管**专业业务事实**：Agent 的工作状态与当前任务、Skill 目录的领域属性、MCP Server 的安装与运行配置。
- 若某 Agent/Skill/MCP 同时是插件包，Kernel 记录必须通过 `plugin_id ↔ domain_id` 明确引用；不得让两边各自成为同一身份的**可独立修改状态源**。
- 若某对象只是系统内部领域实体，不应为了统一外观强行塞入 Kernel。
- 清理顺序必须先做身份映射表与状态所有权裁决，再做 Registry 迁移。

---

### 2.3 RD-011：Project 双重表示

#### 活跃事实源

- `services/organization/projects.py:260` `Project` 持久实体。
- `:476-479` `ProjectSection`，文件 `projects.json`。
- `:516-537` `ProjectStore`，`save_project()` 写 `<root>/org/projects.json`。
- `:699-803` `ProjectLifecycle` 负责创建、流转、删除并调用 `ProjectStore`。
- ADR 已明确：`docs/adr/0039-core-domain-contracts-and-ssot.md:69` 与 `:378` 指向 `org/projects.py:260` 和 `org/projects.json`。

#### 其他表示的真实性质

1. `contracts/work/__init__.py:26-36` `Project`
   - frozen dataclass，无 Store，无持久化。
   - 唯一直接使用点：`plugins/factories/software/template.py:11,59`。
   - 属于对外/插件边界 DTO，不是可变事实源。

2. `contracts/organization/__init__.py:10,31` `Company/Role`
   - 同样为契约 DTO。
   - `Role` 仅见 `plugins/factories/software/roles.py:7` 使用；未发现持久化。

3. `infrastructure/storage/types.py:34` `ProjectDefinition`
   - 注释明确“声明式，只读视图层”，来自 `project.yaml`。
   - 是工作区配置投影，不是组织域 Project 实体。

4. `services/organization/space.py:57` `ProjectSpaceStore`（原报告遗漏）
   - `:9-11` 注释声称 `workspace/projects/{slug}/project.json` 为“Project 记录信源”。
   - `:171-186` 有 `save_project/load_project`，可写另一份 `project.json`。
   - 但全仓未发现 `ProjectSpaceStore(...)`、`ensure_space(...)`、`migrate_legacy(...)` 的生产构造/调用；当前未接线。
   - 因此今天不存在第二活跃写入口，但它是一个明确的架构设计冲突，必须防止未来接入。

#### 架构裁决建议

- **唯一活跃可变 Project 事实源：`services/organization/projects.py::Project` + `<root>/org/projects.json`。**
- `contracts.work.Project` 明确定位为 DTO/投影，不得持久化，不得作为 Store 写入类型。
- `ProjectDefinition` 是 `project.yaml` 的只读工作区视图，不是组织 Project 事实。
- `ProjectSpaceStore` 在架构裁决前保持未接线；若要启用，`project.json` 只能作为派生镜像，且必须由 ProjectStore 单一写入路径同步，不能独立修改。
- 不迁移数据；先补文档和静态守卫，禁止新增 `ProjectSpaceStore` 写调用者。

---

## 3. RD-001 至 RD-014 逐项复核

### RD-001 — PARTIALLY_CONFIRMED（P2）

证据：

- `infrastructure/plugins/mcp_session_manager.py:355` `list_tools`
- `:451` `call_tool`
- 两者都会在未启动时调用 `start_server()`，属于“自动启动”兼容语义。
- `:310` `peek_tools` 和 `:383` `invoke_tool` 是后来拆出的只读/不自动启动路径。
- 生产代码未发现 `SessionManager.list_tools/call_tool` 调用者；CLI `apps/cli/main.py:4901` 命中的是静态工具目录 `R.list_tools`，不是 SessionManager。
- 但测试直接调用：
  - `scripts/test_mcp_session_manager.py:162-163,323,377,388`

因此“生产无调用者”成立，“无测试直接调用”不成立。它们仍可能是被测试保护的兼容 API，直接 DELETE 会破坏现有测试契约和外部脚本兼容性。

建议：先标 deprecated 或保留薄包装；若要删除，先迁移测试到 `peek_tools/invoke_tool` 并给出替代迁移说明。

### RD-002 — CONFIRMED（P3）

三处均有独立探测编排：

- `infrastructure/plugins/mcp_installer.py:621-655` `_probe_payload`：安装证据，返回初始化/工具数/工具摘要。
- `infrastructure/plugins/mcp_runtime.py:375-395` `probe_server`：诊断探活，返回 connected/pid/tools。
- `infrastructure/plugins/mcp_runtime.py:252-271` `MCPAdapter.health`：已存在会话的健康查询，返回 `OK/NOT_STARTED/PROCESS_EXITED/UNHEALTHY`。

三者都最终使用 `StdioMCPClient`，但生命周期和返回契约不同。确认是“探测流程重复”，不是三个可互相替换的业务实现。

建议：抽取内部 `probe_once(client) -> (initialized, tools, error)`，上层保持原返回形状；必须在 MCP 专项回归后进行。

### RD-003 — PARTIALLY_CONFIRMED（P2）

实测 `src` 下共 15 个 `store.py`：

- `infrastructure/events/store.py`
- `infrastructure/llm/providers/store.py`
- `infrastructure/storage/store.py`
- `plugins/agents/store.py`
- `services/execution/kernel/store.py`
- `services/execution/runtime/store.py`
- `services/execution/store.py`
- `services/governance/store.py`
- `services/learning/store.py`
- `services/metrics/store.py`
- `services/organization/store.py`
- `services/work/assignment/store.py`
- `services/work/product/store.py`
- `services/work/store.py`
- `services/work/workflows/store.py`

其中 14 个含 `os.replace(` 原子写；`infrastructure/events/store.py` 是 SQLite，不属同一模式。

但语义明显不同：

- `organization/store.py` 有 section store 与 file lock（`:65-187`）。
- `execution/kernel/store.py` 有公共库 + `projects/*/exec/*.json` 分片合并（`:69-180`）。
- `work/product/store.py` 是多文件、多 section。
- `plugins/agents/store.py` 是单文件 id→模型，无文件锁。
- `execution/runtime/store.py` 使用 tempfile/回读校验等独立策略。

确认：原子写模板重复；不确认：15 个 Store 是“完全重复实现”。风险是维护成本，不是当前数据不一致。

### RD-004 — CONFIRMED（P3，含原报告计数错误）

实测空壳目录 10 个：

- `infrastructure/messaging` 0 字节
- `infrastructure/sandbox` 0 字节
- `plugins/connectors` 0
- `plugins/controllers/browser` 0
- `plugins/controllers/computer` 0
- `plugins/healers` 0
- `plugins/models` 0
- `plugins/notifiers` 96
- `plugins/storages` 71
- `plugins/triggers` 98

口径说明：按顶级子域是 7 个（`controllers` 内含 `browser/computer` 两个叶目录）；按叶目录清单是 8 个 plugins 空壳。原报告正文用“7 个子域”、清单列 8 个叶目录、建议写“7+2”，三个口径混用；无论按哪种口径，都应把 `controllers` 及其两个空子目录作为一个整体处理，不能删子目录却留下空父目录。

未发现对这些模块名的动态导入；仍应在删除前检查打包配置与外部插件约定。风险低。

### RD-006 — REJECTED（精确主张）；PARTIALLY_CONFIRMED（职责重叠，P2）

原报告称“业务路径已收敛、已弃用”。实际：

- `ProviderSelector` 不是完全死类：`CostAwareSelector.__init__` 仍在 `infrastructure/llm/providers/selector.py:265` 构造它，作为配置优先链的一部分。
- `apps/cli/commands.py:1658-1698` 的 `_resolve_provider_selection` 也直接构造 `ProviderSelector`；该函数当前未发现调用者，但不能据此判定 `ProviderSelector` 整体未接线。
- `CostAwareSelector` 仍被真实使用：
  - `apps/cli/commands.py:1455` `factory provider recommend`
  - `apps/cli/commands.py:3616` product generator 装配
  - `apps/cli/dashboard/collector.py:701` dashboard 推荐
  - `services/work/product/generation.py:539-598` 无 Router 时的兼容回退
- `LLMRouter` 在 `infrastructure/llm/providers/router.py:250`，是执行路由权威，但 Selector 仍承担推荐/兼容回退。

因此只有 `_resolve_provider_selection` 这段直接入口未接线；“Selector 体系整体不在业务路径”不成立。`ProviderSelector` 通过 `CostAwareSelector` 仍被间接使用，不得按原建议直接废弃。

建议：保留；文档明确 `LLMRouter=执行路由权威`、`CostAwareSelector=推荐/兼容选择`；只有迁移推荐界面后，才可评估 ProviderSelector 删除。

### RD-007 — REJECTED（P2；删除风险高）

`compat_aliases.py` 包含 37 个前缀、25 个重命名、3 个点分规则（`:26`、`:77`、`:109`）。只读 AST 扫描 `src/apps/scripts` 得到：

- 156 处旧名 import
- 27 个文件
- 52 个旧模块名
- 分布：src 49、apps 93、scripts 14

高密度文件：

- `apps/cli/commands.py` 67 处
- `apps/cli/main.py` 15 处
- `apps/cli/dashboard/collector.py` 10 处
- `services/work/product/generation.py` 7 处
- `services/execution/orchestration/pipeline.py` 5 处

代表调用：

- `apps/cli/commands.py` 使用 `providers.*`、`product.*`、`exec.*` 等。
- `services/work/product/generation.py:35-36` 使用 `providers.types`、`providers.usage`。
- `services/organization/project_adoption.py:194` 使用 `import exec.project_adoption`。
- `apps/cli/commands.py:4538` `_open_exec_cli` 使用 `import exec.cli`。

原报告的“生产代码已无任何旧名 import”被实测否定。别名桥不是可删除遗留，而是当前运行依赖。

建议：保留桥；先逐域迁移 import，再执行独立回归；在迁移完成前禁止删除、禁止把旧名 import 当作死代码。

### RD-008 — CONFIRMED（P3）

- `apps/cli/commands.py:4436-4442` `_factory_org_pkg_dir()` 返回 `True`。
- `:4455-4456` 将其 `str()` 后插入 `sys.path`，即插入 `"True"`。
- `:4516-4522` 同类 `_factory_exec_pkg_dir()`。
- `:4535-4536` 同样插入。
- 但 `_open_exec_cli()` 仍在 `:4538` `import exec.cli`，依赖 RD-007 的别名桥。

确认是迁移断头；清理函数本身低风险，但必须先把 `exec.cli` 改为真实包路径，否则删函数不等于去掉别名依赖。

### RD-009 — CONFIRMED（P3）

- `services/execution/kernel/capability.py:169` `CapabilityRegistry`：模型能力注册表。
- `services/organization/capabilities.py:649` `CapabilityRegistry`：Factory Capability Pool，技能目录。
- 调用者：
  - 模型版：`execution/kernel/benchmark/runner.py:946-948`
  - 组织版：`organization/project_detail.py:349,364`

确认纯命名冲突，不合并。建议按原报告改名，但应在一次独立改名提交中完成。

### RD-010 — CONFIRMED（P3）

- 组织侧：`services/organization/project_adoption.py:187-196` `_load_exec_adoption()` 通过 `import exec.project_adoption` 懒加载分析能力；`:243` `ProjectAdoption` 负责注册、持久化、快照。
- 执行侧：`services/execution/kernel/project_adoption.py:238,256,437,527,663,895` 提供语言/框架/Build/Test/Baseline 真实分析。
- 调用者：
  - 执行侧：`apps/cli/commands.py:2732-2735`
  - 组织侧：`apps/cli/commands.py:4919,5414`、`organization/cli.py:498`
  - 测试：`scripts/test_p076_build_test_command.py:23-24`

确认是合理分层。问题只在同名和非法别名依赖；建议显式 import，不合并。

### RD-011 — PARTIALLY_CONFIRMED（P2）

详见第 2.3 节。确认多重类型表示；不确认多个活跃可变事实源。`ProjectSpaceStore` 是原报告遗漏的 dormant 设计冲突。

### RD-012 — CONFIRMED / KEEP

- `plugins/mcp/client.py:143` `StdioMCPClient`，`:199` 是 MCP 域唯一 `subprocess.Popen`。
- `infrastructure/plugins/mcp_runtime.py:121` `MCPAdapter`，负责运行会话、权限、工具调用。
- `infrastructure/plugins/mcp_session_manager.py:104` `MCPSessionManager`，负责跨请求会话、锁、状态。

三层职责清楚，不能以“文件多”为由合并。`MCPRegistry` 是未使用遗留，与这三层不是同一职责。

### RD-013 — CONFIRMED / KEEP

- `services/execution/service.py:26` `ExecutionService`
- `:42` 构造 `ExecutionDispatcher`
- `:43` 构造 `ExecutionRunner`
- `services/execution/runner.py:78` `ExecutionRunner`
- `services/execution/dispatcher.py:44` `ExecutionDispatcher`

是组合关系，不是三个平行实现。KEEP。

### RD-014 — CONFIRMED / KEEP（描述需修正）

- `apps/cli/main.py` 有 11 处 `json.dumps`；逐条均为打印、字符串拼接或 PRD 文本生成，不是直接持久化。
- `apps/api/main.py` 未发现 `write_text/open(...,'w')/json.dump` 直接写盘。
- 但 `apps/cli/commands.py:4829` 确有 `_write_env_key()` 写 `<root>/.env`，属于合理的显式配置写入，不是业务数据重复写盘。
- `apps/api/mcp_write.py:188,227,256` 的 `json.dumps` 用于哈希/大小/响应编码，不是持久化。

结论成立：CLI/API 在业务持久化层没有形成两套写盘实现。原报告只查 `main.py`，表述应限定为“主入口无直接写盘”，不能扩写成整个 API/CLI 目录绝对零写盘。

### RD-015 — REJECTED（P0 双写主张）；PARTIALLY_CONFIRMED（遗留重复）

详见第 2.1 节。结论：

- 不同目录，不是同一文件。
- `ExecStore.save_approval()` 无生产调用者，不存在当前双写。
- 两个 `ApprovalRecord` 字段已漂移，存在潜在误用风险。
- 另发现独立的审批状态大小写缺陷，P1，须单独修复。
- Governance 应作为审批记录唯一权威；Execution 改为引用/兼容读取，不得形成第二 CRUD。

---

## 4. 原报告遗漏或错误

### 4.1 关键错误

1. **RD-015 路径推断错误**：报告只比较 `_filename/_section`，没有核对 `__init__` 实参；Governance 在 `<root>/governance`，Execution 在 `<root>/exec`，不可能写同一文件。
2. **RD-015 “两者都活跃 22/21 处引用”不能证明双写**：引用包含定义、类型、读取和测试；Execution 写方法无调用者。
3. **RD-001 “无测试直接调用”错误**：`scripts/test_mcp_session_manager.py` 直接调用 `list_tools/call_tool`。
4. **RD-006 “业务路径已收敛”错误**：`CostAwareSelector` 仍服务推荐、Dashboard、产品生成兼容回退。
5. **RD-007 “生产代码无旧名 import”错误**：AST 实测 156 处。
6. **RD-005 “两套平行注册表”表述过强**：没有两个 Kernel；Agent/Skill 是领域持久事实，Tool 是内存运行期组合，旧 MCPRegistry 未接线。
7. **RD-011 遗漏 `ProjectSpaceStore` 与 `ProjectDefinition`**，也未引用 ADR-0039 已明确的 Project SSOT。
8. **RD-003 “15 个 store 完全重复”过强**：一是 SQLite 例外，二是分片、锁、section、单实体等语义不同。

### 4.2 重要遗漏

9. **审批 decision 大小写不一致**：新 Governance 记录小写，三个消费者只认大写。这是比“未使用 Store 双写”更现实的审批阻断风险。
10. **多个 `approvals.json` 分属不同领域**：`governance/`、`org/`、`product/` 和潜在 `exec/` 必须按事实语义区分，不能只按文件名归类。
11. **未区分持久 Registry 与内存 Registry**：Agent 持久、Skill 目录持久、Tool 内存、MCPRegistry 未接线；原报告没有按持久化/生命周期分类。
12. **工作区基线过期**：原报告写 267 modified + 85 untracked；复核时是 267 + 88 = 355。
13. **RD-004 数量矛盾**：正文 7 个 plugins 顶级子域、清单 8 个空 plugins 叶目录、建议删除 7+2，三者口径不一致；应按“顶级子域”或“叶目录”统一计数。
14. **RD-014 范围过宽**：`main.py` 无直接写盘成立，但 `commands.py` 会有显式 `.env` 写入；应限定结论范围。

---

## 5. 风险分级与依据

| 风险 | 项目 | 依据 |
|---|---|---|
| P1 | 审批状态大小写不一致 | 新审批为 `approved`，Release/Rollback/Artifact Apply 只比较 `APPROVED`，会拒绝合法审批 |
| P1 | RD-005 领域身份与 Kernel 无显式映射 | Agent/Skill 有独立持久身份和状态，Kernel 另有插件记录；若都声称治理同一对象，会出现状态所有权不清 |
| P2 | RD-015 遗留 Execution ApprovalStore | 当前无写调用者，但公开 CRUD 和旧读取分支仍存在，后续易误用 |
| P2 | RD-011 dormant ProjectSpaceStore | 注释声称另一 Project 信源，且具备写方法；当前未接线，未来接入会形成双写风险 |
| P2 | RD-007 别名桥 | 156 处真实依赖；当前删除会导致 import 失败，但桥本身是长期迁移债 |
| P2 | RD-006 Selector 职责重叠 | 执行路由已收敛到 LLMRouter，但推荐/回退路径仍活跃，删除会破坏命令与兼容链 |
| P2 | RD-003 原子写重复 | 多 Store 各自维护临时写/替换，修复或安全策略可能漏改，当前行为大体一致 |
| P2 | RD-001 自动启动兼容方法 | 无生产调用者，但测试保护且含进程启动语义，误删破坏契约 |
| P3 | RD-002 / RD-004 / RD-008 / RD-009 / RD-010 | 重复探测、空壳、死分支、命名冲突、动态分层文档化；低运行风险 |
| KEEP | RD-012 / RD-013 / RD-014 | 职责分层且已有真实链路，不应合并或删除 |

风险定义：

- P0：已在生产链造成数据破坏/安全越权，或当前必然产生错误业务结果。
- P1：高概率导致治理/审批/生命周期错误，或阻塞关键闭环。
- P2：潜在数据或维护风险，需约束新增调用/逐步迁移。
- P3：命名、空壳、文档、重复实现等清理项。

---

## 6. 推荐清理顺序与不可直接删除部分

### 清理前必须先做的独立修复

1. **审批契约归一化**：对 Governance decision 做统一 normalize；所有消费者不得直接比较原始字符串。此修复不涉及 Store 合并，也不迁移数据。
2. **建立身份映射说明**：列清 Agent/Skill/MCP/Provider 中哪些是插件包、哪些是领域对象、状态由谁写。没有这张表，不做 RD-005 迁移。
3. **建立 Project 事实声明**：在代码或 ADR 中明确 `org/projects.json` 是唯一活跃事实源，`ProjectSpaceStore` 暂不接线。没有裁决，不做 RD-011 接入。

### 建议批次

| 批次 | 内容 | 依赖 | 风险 |
|---|---|---|---|
| B0 | RD-015 相邻的 decision 大小写归一化；补审批消费者回归 | 无 | P1，但改动面小 |
| B1 | RD-008 清理 `"True"` sys.path；RD-009 纯改名；RD-010 显式 import；RD-004 空壳清理 | 无；RD-008 需先替换 `exec.cli` import | 低 |
| B2 | RD-001 标注 deprecated/迁移测试；RD-002 探测内核抽取；RD-006 文档纠偏 | B1 后；MCP 专项优先 | 低到中 |
| B3 | RD-003 抽公共原子写 helper | B1/B2 后，逐 Store 迁移 | 中 |
| B4 | RD-015 删除未使用 Execution 写 CRUD，保留只读兼容或引用 | B0 完成；确认无外部 import | 中 |
| B5 | RD-005 Agent/Skill/MCP 与 Kernel 的身份映射与状态所有权 | 架构裁决先行 | 高 |
| B6 | RD-011 文档/静态守卫/ProjectSpaceStore 去留 | 架构裁决先行 | 高 |

### 不可直接删除 / 不可合并

- `infrastructure/plugins/kernel.py`：插件治理权威。
- `plugins/mcp/client.py::StdioMCPClient`：MCP 协议与进程唯一实现。
- `infrastructure/plugins/mcp_runtime.py::MCPAdapter`、`mcp_session_manager.py::MCPSessionManager`：运行会话治理。
- `services/execution/service.py`、`runner.py`、`dispatcher.py`：组合/编排/调度三层。
- `compat_aliases.py`：当前有 156 处真实 import 依赖，迁移完成前不得删除。
- `CostAwareSelector`：仍有真实推荐/兼容路径。
- `services/organization/projects.py::ProjectStore/ProjectLifecycle`：当前 Project 唯一活跃写入链。
- `plugins/agents/registry.py::AgentRegistry` 与持久 `SkillRegistry`：有真实 CLI/执行调用，不能按“插件目录”名义直接删除。
- `ProjectSpaceStore`：当前虽未接线，但具备写方法；只能隔离/文档化，不能在未裁决时启用或直接删除迁移语义。

---

## 7. 本轮只读检查与保护结果

### 已执行检查

- Git：`git rev-parse --abbrev-ref HEAD`、`git rev-parse HEAD`、`git stash list`、`git status --porcelain`。
- 代码：`rg`、`sed`、`find`、`du` 追踪定义、构造点、调用者、持久化路径。
- 别名统计：只读 AST 解析 `compat_aliases.py`，扫描 `src/apps/scripts`，未导入业务模块。
- 报告核对：读取两份 Hermes 报告，不修改其内容。

### 保护结果

- HEAD 未变：`1b436056e66709e79b815dfd77812e418f4674f8`
- branch 未变：`main`
- stash 未变：0
- 未执行 `git reset/clean/checkout/restore/stash/commit/push`
- 未执行任何 CLI 或 HTTP 写操作
- 未访问、创建或修改生产 `~/.factory`
- 未运行测试（避免测试夹具或默认 root 产生副作用）
- 未修改任何代码、配置、测试、既有审计报告、Hermes 问题台账
- 唯一新增文件：本报告
- 复核后工作区：267 modified-or-deleted + 89 untracked = 356 项；增量仅为本报告（`?? docs/audit/AI_FACTORY_OS_CODEX_REDUNDANCY_REVIEW.md`）

### 限制

- 本复核基于当前工作区代码和静态调用链；没有执行运行时端到端测试。
- 仓库外脚本、用户自定义插件、动态 `importlib` 调用不受静态扫描覆盖；相关结论仅限仓库内证据。
- 未查生产 `~/.factory` 的真实审批数据，因此不对生产是否存在历史 `exec/approvals.json` 数据作断言。

---

## 8. 最终裁决

| 重点项 | 裁决 |
|---|---|
| RD-015 审批双写 | **REJECTED**：不是同一文件、无活跃双写、非 P0；保留“未使用兼容类 + 模型漂移”作为 P2 遗留 |
| RD-005 插件治理 | **PARTIALLY_CONFIRMED**：不是两套 Kernel；存在独立 Agent/Skill 持久事实和治理引用缺失，需先裁决，不能直接按 P0 合并 |
| RD-011 Project 双表示 | **PARTIALLY_CONFIRMED**：存在多个类型/投影，但只有一个活跃可变事实源；`ProjectSpaceStore` 是未接线风险点 |

**总体裁决：PARTIALLY_ACCEPTED。**

原报告适合作为清理候选清单，不应按现有 P0 结论直接实施 RD-005、RD-011、RD-015。应先处理审批契约缺陷，再按低风险项分批清理；所有涉及 Kernel、Project 事实和别名桥的动作必须先有架构裁决或完整迁移证据。
