# AI Factory OS — T1 核心能力现状收敛基线

> 生成日期：2026-11-22 · 版本 v1.4.0
> 性质：**现状收敛 + 实施准备**。除本文档外未修改任何代码。
> 铁律：`IMPLEMENTED`（有实现证据）≠ `VERIFIED`（有真实验证证据）。

---

## 1. 当前基线与保护状态

| 项 | 值 |
|---|---|
| Git HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| 工作区 | modified **266** · untracked **45** · 合计 **311**（+本文档） |
| stash | **0** |
| 版本 | `1.4.0`（pyproject / README / CHANGELOG 三处同步） |
| 生产数据根 | `~/.factory` |
| 安装环境 | `~/factory-venv` 1.4.0 · 项目 `.venv` 1.4.0 |

**本轮未执行**：git reset / clean / stash / checkout / commit / push；未修改任何源码；未改生产配置。

### ⚠ 本轮发生并已恢复的一处生产副作用

调查 Plugin 时执行了 `factory plugin list`，该命令内部调用 `bootstrap()`，
在 `~/.factory/ops/plugins/` **创建了 plugins.json + manifests/ 目录**
（4 条内置插件记录，纯 bootstrap 生成、无用户数据）。

**已删除恢复**（`rm -rf ~/.factory/ops`），恢复到操作前"目录不存在"状态。
**教训已记录**：`plugin list` / `plugin status` **写盘**，所有 plugin 操作必须在隔离 root 中进行。

---

## 2. 继承的既有成果（不重复审计）

| 项 | 状态 | 证据 |
|---|---|---|
| R-01 六层统一路由 | **VERIFIED · ACCEPTED** | `LLMRouter.route()` 返回 `RouteDecision`；policy `L1-L6/2.0`；六入口收敛；请求捕获证明 |
| DeepSeek 生产费率 | **VERIFIED · ACCEPTED** | `~/.factory/models.json` SHA `bb99897d`；flash 0.0003/0.0012，v4-pro 0.00132/0.00396 |
| P-075 Provider 执行适配 | **VERIFIED · ACCEPTED** | `adapters/direct.py`；DeepSeek 真实 API 调用产出 ART-004（30.2s）；Hermes argv `-m a-second` |
| Capability Contract | **VERIFIED**（可实施部分） | `capability_contract.py`；`factory model vocabulary` → `illegal 0 / pending 2` |
| `analysis` 语义 | **CONTRACT_BLOCKED** | 待所有者裁决 A/B/C |

### 与现有台账的冲突记录

无裁决冲突。上轮 F4-② 报告称"research 被阻断"，本轮复核 `ProductGenerationContractError` 仍在，**与代码一致**。

---

## 3. Plugin Manager 能力矩阵

**核心事实**：Plugin 内核在 `src/ai_factory_os/infrastructure/plugins/kernel.py`（**369 行**），
持久化在 `<root>/ops/plugins/*.json`，有审计、有状态机、有真实执行器。

| 能力 | 状态 | 实现位置 | 调用者 | 持久化 | CLI | 测试 | 运行证据 |
|---|---|---|---|---|---|---|---|
| **Plugin Registry** | **IMPLEMENTED** | `kernel.py:268 list_plugins` | `apps/cli/main.py:2701` | `ops/plugins/plugins.json` | `factory plugin list` | ⚠ 无专项 | ⚠ 仅 bootstrap 4 条 |
| **Plugin Manifest** | **IMPLEMENTED** | `kernel.py:169 scan_manifests` | `main.py:2721` | `ops/plugins/manifests/*.json` | `plugin list` 前自动扫 | ⚠ 无专项 | **未验证**（生产无 manifests/） |
| **Plugin Discovery** | **IMPLEMENTED** | `scan_manifests`（DISCOVERED→REGISTERED） | 同上 | 同上 | 自动 | ⚠ 无专项 | **未验证** |
| **Plugin Resolver** | **IMPLEMENTED** | `kernel.py:338 resolve_plugin` | `main.py:2711` | 只读 | `plugin resolve` | ⚠ 无专项 | **未验证** |
| **Plugin Manager** | **IMPLEMENTED** | `kernel.py:219 register_plugin` / `246 unregister_plugin` | CLI | 同上 | ⚠ **CLI 无 register/unregister 子命令** | ⚠ 无专项 | **未验证** |
| **Plugin Runtime** | **IMPLEMENTED** | `kernel.py:314 execute_plugin` + `309 register_executor` | 无生产调用者 | — | ❌ 无 | ⚠ 无专项 | **未验证** |
| **Plugin Lifecycle** | **IMPLEMENTED** | `kernel.py:126 _next_state` + `276 plugin_status` | `main.py` | history 字段 | `plugin enable/disable` | ⚠ 无专项 | **未验证** |
| **Plugin Dependency** | **IMPLEMENTED** | `dependencies` 字段 + `295 plugin_health` | `plugin health` | 记录内 | `plugin health` | ⚠ 无专项 | **未验证** |
| **Plugin Configuration** | **PARTIAL** | `configuration_schema` 字段（仅存储） | — | 记录内 | ❌ 无 | ❌ 无 | **未验证** |
| **Plugin Permission** | **PARTIAL** | `permissions` 字段（仅存储，**无任何校验**） | — | 记录内 | ❌ 无 | ❌ 无 | **未验证** |
| **Plugin Governance** | **NOT_IMPLEMENTED** | 无审批/配额/隔离机制 | — | — | ❌ | ❌ | — |
| **Plugin Audit** | **IMPLEMENTED** | `kernel.py:106 _audit`（`PLUGIN_STATUS_CHANGED`） | 状态变更时 | `ops/` events | 间接 | ⚠ 无专项 | **未验证** |

### 竞争实现检查

⚠ **存在两套 Plugin 命名空间**：

1. `src/ai_factory_os/plugins/`（43 个 .py）—— factories / tools / agents / skills / mcp / controllers / healers / notifiers / storages / triggers / connectors，**不是 kernel 的插件**，是能力模块包。
2. `src/ai_factory_os/infrastructure/plugins/kernel.py` —— 真正的 Plugin 治理内核。

**两者无注册关系**：`plugins/tools/registry.py`、`plugins/agents/registry.py` 等各自维护注册表，
**未接入 kernel**。这是"Everything is a Plugin"落地的**最大结构缺口**。

### 内置插件是硬编码

```python
BUILTIN_PROVIDER_PLUGINS = {          # kernel.py:44
  "provider.deepseek", "provider.ollama",
  "provider.anthropic", "executor.codex"
}
```
`bootstrap()`（kernel.py:138）把它们写入磁盘。
⇒ `scan_manifests()` 的注释自己承认：「原来插件注册表**硬编码在代码里**…加一个插件必须改核心代码 ⇒
"一切插件"只是口号」。**动态发现仍未验证**。

### 测试覆盖：**缺失**

```
grep -rln "plugins.kernel" scripts/  →  只有 smoke_chain_links.py
专项测试文件：0
```

**结论：Plugin Manager = IMPLEMENTED（代码完整），但不是 VERIFIED（零专项测试、零真实发现验证）。**

---

## 4. 专业能力插件类型矩阵

| 类型 | 是否纳入 kernel 治理 | 独立注册表 | 状态 |
|---|---|---|---|
| Provider | ✅ `provider.*` | `providers.json` + kernel | **IMPLEMENTED** |
| Model | ❌ | `models.json` | **NOT_IMPLEMENTED**（无 plugin 记录） |
| Runtime | ❌ | `BUILTIN_ADAPTERS`（echo/hermes） | **PARTIAL** |
| Agent | ❌ | `plugins/agents/registry.py` | **PARTIAL**（未入 kernel） |
| Skill | ❌ | `plugins/skills/loader.py` | **PARTIAL**（未入 kernel） |
| MCP | ❌ | `plugins/mcp/client.py` | **PARTIAL**（未入 kernel） |
| Tool | ❌ | `plugins/tools/registry.py` | **PARTIAL**（未入 kernel） |
| Service | ❌ | **无** | **NOT_IMPLEMENTED** |
| Integration | ❌ | `plugins/connectors/` | **NOT_IMPLEMENTED** |
| Evaluator | ❌ | **无** | **NOT_IMPLEMENTED** |
| Knowledge | ❌ | `services/` 内 | **NOT_IMPLEMENTED**（无 plugin 记录） |
| Workflow | ❌ | `services/` 内 | **NOT_IMPLEMENTED**（无 plugin 记录） |

**Service Definition / Provider / Consumer 边界**：**不存在**。
无 Service 概念实体，无 provider/consumer 契约。

**核心判断**：目前只有 **Provider** 真正纳入统一 plugin 治理。
其余 11 类各自为政，"统一治理"仍是目标而非现状。

---

## 5. Project Management / Auto Import 能力矩阵

**重要修正**：上一轮曾判断 `create project` 只是登记。**本轮实测证明该判断错误** ——
它确实执行完整仓库分析。

隔离 root 实测（TypeScript 项目）：

```
factory --root <iso> create project --name "TS探针" --repo-path <tsrepo>
→ analysis_ref = PA-8c58b470
→ baseline_ref = BL-0f050565
→ snapshot_ref = CS-f532a5d6
```

| 能力 | 状态 | 证据 |
|---|---|---|
| Project SSOT | **VERIFIED** | `services/organization/projects.py`；`~/.factory/org/projects.json`（生产 2 条） |
| Company 关联 | **VERIFIED** | `org/companies.json`；`--company` 参数 |
| Repository 关联 | **VERIFIED** | `repo_path` 字段，实测写入绝对值路径 |
| Project 创建登记 | **VERIFIED** | `_dispatch_create` → `cmd_project_register` |
| 项目读取/更新 | **IMPLEMENTED** | `projects.py` CRUD |
| **技术栈识别** | **VERIFIED** | 实测 `language=javascript`、`framework=express`（从 package.json + tsconfig 推断） |
| **项目结构理解** | **VERIFIED** | `structure=[{path:'(root)',responsibility:'业务模块'},{path:'src',...}]` |
| **Git 状态分析** | **UNKNOWN** | 未找到 git status/branch 分析代码；`repo_intelligence` 侧重文件级 |
| **依赖识别** | **PARTIAL** | `dependencies={edge_count:0,file_count:3,languages:[json,typescript]}` — 文件级 import，非包管理器依赖树 |
| **Build/Test 命令识别** | **PARTIAL** | 检测出 `build_method="node_package (npm install)"`，但 **`build_command` 未生成** ⇒ baseline 报 `unavailable` |
| 项目档案持久化 | **VERIFIED** | `org/project_analyses.json` / `project_baselines.json` / `context_snapshots.json` |
| 与 Work/Task 关联 | **UNKNOWN** | 未见 project→tasktree 外键 |
| 与 Agent/Execution 关联 | **PARTIAL** | `context_snapshots` 供 context assembly；`repo_intelligence` 被 `kernel/context.py` 消费 |

### 可复用的强资产

```
repo_intelligence.py    1,049 行   L1-L7 全量仓库分析（模块/依赖/调用图/测试映射/架构摘要）
project_adoption.py       592 行   分析+基线+快照三件套
organization/project_adoption.py  532 行  持久化 Store
```

### 已发现的真实缺陷

**缺陷：`build_command` 从未生成**

```
analysis.build_method = "node_package (npm install)"
baseline.build.status = "unavailable"
baseline.build.output_head = "baseline failed: 'NoneType' object ..."
```

检测出构建方式却没转成可执行命令 ⇒ `run_baseline` 收到空串 ⇒ 报 `'NoneType' object is not callable`。
**这是 fail-safe**（记为 unavailable，未伪造 PASS），但意味着**项目基线永远不可用**。

---

## 6. OS 执行闭环矩阵

`Project → Work → Task → Agent → Plugin → Execution → Verification → Evidence → Delivery`

| 环节 | 唯一事实权威 | 持久化 | 真实调用链 | 状态 |
|---|---|---|---|---|
| Project | `org/projects.json` | ✅ | `cmd_project_register` | **VERIFIED** |
| Work | `services/work/product/` | ✅ | `ProductGenerator` | **VERIFIED**（DeepSeek 真实生成 ART-004） |
| Task | TaskTree（`tasktrees/`） | ✅ 代码 | `scheduler_pump` | **PARTIAL**（生产 0 棵树） |
| Agent | `plugins/agents/` | ✅ 代码 | `factory agent assign` | **PARTIAL**（生产 0 个） |
| Plugin | `ops/plugins/plugins.json` | ✅ | `plugin_*` | **IMPLEMENTED**（未 VERIFIED） |
| Execution | `executions/` | ✅ | `kernel/cli.py exec run` | **VERIFIED**（闭环实验 EXR-001 done/exit 0） |
| **Verification** | `verifications/ver-*` | ✅ | **`create_verification`** | **VERIFIED**（生产 1 条） |
| Evidence | `evidence/EVD-*` | ✅ | `create_verification` 每检查一条 | **VERIFIED**（生产 9 条） |
| Delivery | `services/delivery/` | ✅ 代码 | 弱 | **PARTIAL** |
| Audit | `events` 表 | ✅ | 各域写入 | **VERIFIED**（2,137 条） |

### Verification 写入入口：**已解决**

```
factory verification {list,get,create,trace,plan}
```

`create_verification`（`verification_service.py:390`）是**唯一业务入口**，四重校验：

1. `plan_id` 的树存在且 `task_id` 是真实节点
2. `execution_id` 的真实执行存在
3. 执行 ↔ Task 指向同一棵树
4. `artifact_ids` 全部存在且属于该执行

**`completed ≠ verified`** 语义已实现（`trace` 只读投影，不回写 Task）。

### 状态转换规则

Plugin 有显式状态机（`_next_state` + `PL_TRANSITIONS`，非法迁移抛错）。
Task / Execution 有状态但分散在 `scheduler_pump`，**未见集中状态机定义** → **PARTIAL**。

---

## 7. Agent / Runtime 能力矩阵

### Runtime

| 项 | 值 |
|---|---|
| 注册表 | `BUILTIN_ADAPTERS` = `{echo, hermes}` |
| CLI | `factory runtime {add,list,test,catalog}` |
| 生产数据 | **0 个**注册 Runtime |
| 状态 | **PARTIAL**（2 个 adapter，echo 是占位） |

### Agent

| Agent 类型 | 接入方式 | 状态 |
|---|---|---|
| Factory 原生（pm/architect/developer/tester/uxui） | `plugins/agents/` 角色定义 | **PARTIAL**（代码有，生产 0） |
| **Hermes** | `HermesRuntimeAdapter`（subprocess）+ `HermesProviderAdapter` | **VERIFIED**（argv 捕获 `-m a-second`） |
| Codex | `plugins/factories/` 提及 + kernel `executor.codex` 插件记录 | **PARTIAL**（无真实执行证据） |
| Claude Code | 无 | **NOT_IMPLEMENTED** |
| OpenClaw | 无 | **NOT_IMPLEMENTED** |
| 外部 Harness | `services/execution/external/` | **UNKNOWN** |

**权限模型**：`permissions` 字段仅存储，**无任何校验逻辑** → **NOT_IMPLEMENTED**。
**调度**：`factory agent assign`（按步骤匹配或显式）→ **IMPLEMENTED**，生产 0 次调用。

---

## 8. 与现有问题台账的关联

| 编号 | 描述 | 本轮复核状态 |
|---|---|---|
| MU-CORE-04 | Workforce 历史问题 | **保留**（未复核，不在本轮范围） |
| MU-CORE-05 | Project SSOT 历史问题 | **保留**；本轮确认 Project SSOT 实际可用 |
| P-055 / P-068 | `gateway.complete()` 缺 `extra_body` | **未关闭**（本轮未动） |
| P-056 | 两条 LLM 调用栈统一 | **未关闭** |
| P-071 | 默认 Provider 展示混用 | **未关闭**（未复核） |
| P-072 | Provider 禁用未失败关闭 | **部分修复**（P-075 补了 `resolve_direct_provider` 的 enabled 校验） |
| `analysis` | Capability 契约冲突 | **CONTRACT_BLOCKED** |
| **新发现 P-076** | **`build_command` 从未生成 ⇒ 项目基线永久 unavailable** | **本轮发现** |
| **新发现 P-077** | **`plugins/` 43 文件与 `plugins/kernel` 无注册关系，两套命名空间** | **本轮发现** |
| **新发现 P-078** | **Plugin 专项测试为 0** | **本轮发现** |
| **新发现 P-079** | **`plugin list/status` 有写盘副作用（bootstrap）** | **本轮发现** |

---

## 9. 未解决的阻断问题

| # | 问题 | 影响 | 阻断级别 |
|---|---|---|---|
| 1 | **P-076** `build_command` 不生成 | 所有项目基线 = unavailable；无法判断项目"健康" | **高** |
| 2 | **P-077** Plugin 两套命名空间 | "Everything is a Plugin" 无法落地；12 类中 11 类游离 | **高** |
| 3 | **P-078** Plugin 零测试 | 任何 plugin 改动无回归保护 | **中** |
| 4 | **P-079** `plugin list` 写盘 | 只读命令有副作用，违反最小惊讶 | **中** |
| 5 | `analysis` Capability 冲突 | research 产物无法生成 | **中**（等裁决） |
| 6 | 生产 0 Agent / 0 Skill / 0 TaskTree | 闭环能力无法在真实项目上验证 | **中** |
| 7 | Git 状态分析缺失 | 无法判断未提交改动对项目的影响 | **低** |

---

## 10. 唯一推荐的下一项实施任务

### **T2：Plugin Manifest 动态治理最小闭环（P-077 + P-078 + P-079 + P-076）**

**为什么是这一项**

1. **直接推动产品可用性**：Plugin 是"Everything is a Plugin"的基座。目前 12 类中只有 Provider 真正纳入，
   而 kernel 的自身设计意图（`scan_manifests` 的注释）就是解决这个问题 —— **代码已写好，只是从未验证**。
2. **复用已有实现，零新建**：只用 `kernel.py` 现有 369 行；不新建 registry / 生命周期 / 审计。
3. **不创造竞争事实权威**：让 `plugins/tools`、`plugins/agents` 等**投影进 kernel**，而不是复制一份。
4. **为 Project Management Plugin 铺路**：Project Management 将以 manifest 形式接入，
   验证动态发现 = 验证 Project Plugin 能否落地。
5. **顺带修 P-076**：Project Plugin 的第一个 job 就是"补全 build/test 命令"，天然覆盖基线缺陷。

**明确代码范围**

| 文件 | 改动 |
|---|---|
| `infrastructure/plugins/kernel.py` | `scan_manifests` 增加返回值明细；`list_plugins` 增加 `ensure_bootstrap: bool = True`（只读路径可跳过写盘） |
| `apps/cli/main.py` | `plugin list/status` 传 `ensure_bootstrap=False`（修 P-079） |
| `scripts/test_plugin_kernel.py`（新） | 覆盖 discovery / lifecycle / resolve / health / 非法迁移 / 只读不写盘 |
| `scripts/plugin_manifests/`（新样例） | 3 个真实 manifest：`project-management`、`knowledge`、`evaluator` |

**隔离验证方式**

```
root = mktemp -d
1. 投放 manifest → plugin list 必须发现 3 个新插件
2. plugin list 两次 → 文件 mtime 不变（P-079 修复证明）
3. plugin disable → 非法迁移抛错；合法迁移记 audit
4. resolve_plugin(required_capability) → 命中正确插件
5. 全量 pytest 无回归
```

**可观察的成功标准**

- [ ] 投放 manifest 后 `plugin list` 出现新插件（**动态发现首次真实验证**）
- [ ] `plugin list` 不再产生 `ops/plugins/` 目录（P-079 关闭）
- [ ] 新增 plugin 专项测试 ≥ 20 项，全绿
- [ ] 全量测试 ≥ 691 passed（671 + 20）
- [ ] 生产 `~/.factory` SHA 三项未变
- [ ] 三个新 manifest 是**真实插件**，不是占位

**不做什么**

- 不改 kernel 的持久化格式
- 不迁移 `plugins/` 43 个文件（那是下一阶段）
- 不新建 Plugin Registry
- 不动 R-01 路由 / Provider / Capability Contract

---

## 11. 验收标准（T1 本轮）

- [x] 基线记录完整（HEAD / 分支 / 工作区 / stash / 版本 / 数据根）
- [x] 继承既有成果，不重复审计已关闭项
- [x] Plugin Manager 12 项逐项核实（含实现文件、调用者、持久化、CLI、测试、运行证据）
- [x] 12 类专业插件类型矩阵
- [x] Project Management / Auto Import 矩阵（**实测推翻上一轮错误判断**）
- [x] OS 闭环 10 环节矩阵
- [x] Agent / Runtime 矩阵（区分 6 类 Agent）
- [x] 每项标注 IMPLEMENTED / VERIFIED / PARTIAL / NOT_IMPLEMENTED / UNKNOWN
- [x] 与台账关联，新增 4 个问题编号（P-076 ~ P-079）
- [x] 给出唯一推荐的下一项任务

**未做**：未修改任何代码；未伪造任何 PASS。

---

## 附录：本轮隔离 root 证据

```
/home/shenl/.hermes/cache/scratch/t1/
  root/       隔离数据根（org/ 下 4 个 json，均由本实验生成）
  tsrepo/     测试仓库（package.json + tsconfig.json + src/index.ts）
```

隔离有效性确认：项目记录写入 `t1/root/org/projects.json`，
与生产 `~/.factory/org/projects.json`（2 条）完全分离。
