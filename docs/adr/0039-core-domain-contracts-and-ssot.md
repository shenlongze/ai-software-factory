# ADR-0039：核心领域契约与 SSOT 架构裁决（Architecture Decision Freeze）

> 状态：**待审阅（Proposed）** · 日期：2026-11-21 · 裁决人：项目所有者
> 依据：`AI Factory OS 产品能力审计 — 第一阶段`（只读审计，HEAD `1b436056`）
> 性质：**只读设计裁决**。本 ADR 不实施任何代码改动，只为后续 Sprint 冻结契约。

---

## 一、背景与依据

第一阶段审计基于真实代码、真实调用链与真实生产数据得出主结论：

**当前系统属于「多个局部功能拼接，尚未形成统一 OS」。**

支撑证据（全部可复现）：

| # | 证据 | 位置 | 判定 |
|---|---|---|---|
| E1 | CLI chat 不调用意图层 | `grep -c "interpreter" apps/cli/domains/chat.py` = **0** | 无统一 Intent |
| E2 | 系统提示词强制"只读命令直接跑" | `chat.py:310, 332` | "你好"→`factory status` 的真因 |
| E3 | 执行前不查注册表 | `chat.py:59-62 is_readonly()` 字符串前缀匹配 | 可执行任意编造命令 |
| E4 | sh 审批后原样执行 | `chat.py:454-466` → `subprocess.run(shell=True)` | 审批与执行无 digest 绑定 |
| E5 | Evidence 字段 100% 为空 | `factory.db` 286 条事件，`evidence` 非空 **0** 条 | 无证据链 |
| E6 | 无任何生产链完成事件 | 非 `viewed` 事件仅 9 类，无 task/node/verification/acceptance/release | 完整链路未跑通 |
| E7 | `create_node_run` 零调用者 | `node_runtime.py:129` | NodeRun 未接入 |
| E8 | 3 套 Capability 实现 | `kernel/capability.py:169`、`org/capabilities.py:649`、`providers/capability.py:33` | 无统一身份 |
| E9 | `approvals.json` 不存在 | `~/.factory/org/` 实测 | 审批从未持久化 |
| E10 | 3 个 `Task` 类 | `org/management.py:142`、`work/types.py:40`、`contracts/work:60` | Task SSOT 不明 |

---

## 二、决策总览

| ADR | 决策 | 状态 |
|---|---|---|
| ADR-01 | 领域对象分层归属 | FROZEN |
| ADR-02 | Capability 三分法（定义/绑定/可用性） | FROZEN |
| ADR-03 | Intent → Resolution → Scheduling 三段式 | FROZEN |
| ADR-04 | ExecutionRequest 不可变授权协议 | FROZEN |
| ADR-05 | Task / TaskNode / NodeRun / Execution 四层生命周期 | FROZEN |
| ADR-06 | Verification ≠ 执行成功；Evidence 从第 0 步建立 | FROZEN |
| ADR-07 | 五层职责边界 | FROZEN |
| ADR-08 | SSOT 唯一权威矩阵（含 NONE 项） | FROZEN |

---

## 三、核心领域对象定义表（35 项）

### 3.1 治理域（Core）

| # | 对象 | 独立实体 | 稳定 ID | 独立生命周期 | 持久化事实 | 唯一权威 | 可被 Plugin 替代 | 归属 |
|---|---|---|---|---|---|---|---|---|
| 1 | **Company** | ✅ | `company_id` | ✅ | ❌ 无数据 | **NONE** | ❌ | Core |
| 2 | **Organization** | ❌ 聚合概念 | — | — | — | — | ❌ | Core |
| 3 | **Department** | ✅ | `dept_id` | ✅ | 存于 `Company.departments` | `org/types.py:89` | ❌ | Core |
| 4 | **Employee** | ✅ | `employee_id` | ✅ | ❌ 无数据 | `org/types.py:127` | ❌ | Core |
| 5 | **Identity** | ✅ | `user_id` | ✅ | ⚠️ | `org/identity.py` | ❌ | Core |
| 6 | **Role**（组织职位） | ✅ | `role_id` | ✅ | ⚠️ | `org/types.py:98` | ❌ | Core |
| 7 | **Professional Domain** | ❌ 不存在 | — | — | — | **NONE** | — | Services（待建） |
| 8 | **Professional Role** | ❌ 不存在为独立实体 | — | — | — | **NONE** | — | Services（待建） |
| 9 | **Industry** | ❌ 不存在 | — | — | — | **NONE** | — | Core（待建） |

> **裁决要点**：`plugins/agents/roles.py:47 RoleDefinition` + `ROLE_REGISTRY`（L265）是 **Agent 配置注册表**，不是 Professional Role。二者禁止混同。

### 3.2 工作域

| # | 对象 | 独立实体 | 稳定 ID | 生命周期 | 持久化 | 唯一权威 | 归属 |
|---|---|---|---|---|---|---|---|
| 10 | **Project** | ✅ | `P-xxxxxxxx` | ✅ `lifecycle` | ✅ `org/projects.json` | `org/projects.py:260` | Core（Work Anchor） |
| 11 | **Work** | ✅ 契约 | ❌ 无 ID | ❌ | ❌ | `contracts/work:40` | Core |
| 12 | **Intent** | ❌ 不存在 | — | — | — | **NONE** | Services（待建） |
| 13 | **Resource** | ❌ 不存在 | — | — | — | **NONE** | Core（待建） |

> **裁决要点**：`Project` 是 **OS Work Anchor**，不是目录。当前 `repo_path` 只是其属性之一。

### 3.3 能力域

| # | 对象 | 现状 | 唯一权威 | 归属 |
|---|---|---|---|---|
| 14 | **Capability** | 3 套并行（见 §4） | **NONE** | Services |
| 15 | **Capability Binding** | ✅ `org/capabilities.py:171` | `CapabilityBinding` | Services |
| 16 | **Agent** | ✅ `plugins/agents/` | `ROLE_REGISTRY` | Plugin |
| 17 | **Workforce** | ❌ 不存在 | **NONE** | Services（待建） |
| 18 | **Skill** | ✅ `plugins/agents/skills.py` | — | Plugin |
| 19 | **Tool** | ❌ 无独立实体 | **NONE** | Plugin（待建） |
| 20 | **Plugin** | ✅ `plugins/` | — | Plugin |
| 21 | **Model** | ✅ `kernel/capability.py` | — | Plugin |
| 22 | **Provider** | ✅ `providers.json` | `control_plane.py` | Plugin |
| 23 | **Runtime** | ✅ `runtime/registry.py` | ✅ | Plugin |

### 3.4 生产域（Production Engine）

| # | 对象 | 独立实体 | 稳定 ID | 生命周期 | 持久化 | 唯一权威 | 归属 |
|---|---|---|---|---|---|---|---|
| 24 | **Task** | ⚠️ 3 个类 | ✅ | ✅ | ⚠️ `tasks/` | **NONE** | Production Engine |
| 25 | **TaskNode** | ✅ | `id` + `task_id` | ✅ `status` | ⚠️ | `contracts/work:74` | Production Engine |
| 26 | **Node** | ✅ | `node_id` | ✅ | ✅ `~/.factory/nodes/` | `node_runtime.py:75` | Production Engine |
| 27 | **NodeRun** | ✅ | `run_id` | ✅ | ✅ | `node_runtime.py:129` | Production Engine |
| 28 | **Execution** | ✅ | ✅ | ✅ 六状态 | ✅ | `kernel/execution_loop.py:63` | Production Engine |
| 29 | **Verification** | ✅ | `verification_id` | ✅ | ⚠️ | `validation/verification.py` | Services |
| 30 | **Evidence** | ⚠️ 两处 | `evidence_id` | ❌ | ❌ **0%** | **NONE** | Services |
| 31 | **Acceptance** | ✅ 契约 | ❌ 无 ID | ❌ | ❌ | `contracts/work:19` | Services |
| 32 | **Release** | ✅ | ✅ | ✅ | ⚠️ | `delivery/release_service.py` | Production Engine |
| 33 | **Delivery** | ❌ 不存在为实体 | — | — | — | **NONE** | Production Engine（待建） |

### 3.5 治理服务

| # | 对象 | 现状 | 唯一权威 | 归属 |
|---|---|---|---|---|
| 34 | **Policy** | ❌ 无统一（3 处分散） | **NONE** | Services |
| 35 | **Approval** | ✅ `org/approval.py:92 ApprovalGate` | ✅（CLI 不用） | Services |

---

## 四、Capability 标准模型（ADR-02）

### 4.1 现状三套语义（代码证据）

| 实现 | 真实语义 | 用途 | 是否执行权威 |
|---|---|---|---|
| `kernel/capability.py:169` `CapabilityRegistry` | **模型能力档案**（provider/model + 7 项 0–1 评分） | 选模型 | ❌ |
| `organization/capabilities.py:649` `CapabilityRegistry` | **组织能力池**（6 实体，S10-012） | 组织结构 | ❌ |
| `providers/capability.py:33` `ProviderCapabilityProfile` | **Provider 能力矩阵**（capability→quality） | Provider 匹配 | ❌ |

### 4.2 冻结标准模型

```
CapabilityDefinition  ← 唯一身份 + 契约（Services 层唯一权威）
  ├─ capability_id     (稳定, e.g. "text.answer", "shell.exec", "code.modify")
  ├─ version           (语义化)
  ├─ contract          { input_schema, output_schema, side_effects }
  ├─ capability_kind   (MODEL | ORGANIZATION | TOOL | DOMAIN)
  └─ provided_by       [Agent | Skill | Tool | Plugin | Provider | Model]

CapabilityBinding     ← 绑定（谁能提供）
  └─ { capability_id, provider_ref, binding_kind, priority }

CapabilityAvailability ← 可用性（现在能不能用）
  └─ { installed, enabled, healthy, dependencies_ok, reason_if_not }
```

### 4.3 关键裁决

| 问题 | 裁决 | 理由 |
|---|---|---|
| 谁维护唯一 Capability Identity | Services 层新建 `capability/`，三套旧实现降为 **domain profile** | 语义不同，强行合并丢信息 |
| Contract 权威位置 | `CapabilityDefinition.contract` | 单一位置 |
| Agent/Skill/Tool/Plugin 如何声明 | 通过 `CapabilityBinding`，**不注册 Definition** | 防插件编造能力 |
| Provider 能力映射 | `providers/capability.py` → `MODEL` kind profile | 保留现有语义 |
| 组织专业能力映射 | `organization/capabilities.py` → `ORGANIZATION` kind | 同上 |
| **权限 vs 可用性** | **严格分离**：Availability 答"能不能"，Policy 答"允不允许" | 当前混在 `is_readonly()` 白名单（P0 缺陷） |
| 一能力多 Provider 如何选 | `CapabilityBinding.priority` + `Availability` 过滤 | 确定性 |
| 模型编造工具如何拒绝 | Resolution **先查 Definition**，查不到 → `UNRESOLVED` | E3 修复核心 |
| Registry vs Resolution 边界 | Registry 只存 Definition；Resolution 只读 Registry + Availability + Policy | 职责单一 |

---

## 五、Intent / Resolution / Scheduling 契约（ADR-03）

```python
# ── Intent（Services）──
IntentRequest  = { message, company_id, project_id, work_id, session_id,
                   user_id, constraints, delivery_requirements }
IntentResult   = { intent_id,                # 稳定 ID
                   intent_type,              # CHITCHAT | QUERY | WORK_GOAL
                                             # | EXECUTION_REQUEST | ADMIN
                   goal,                     # 目标描述（自然语言保留）
                   target_resources,         # [Project | Task | Node | ...]
                   constraints,
                   requires_execution: bool,
                   requires_clarification: bool,
                   clarification_reason }

# ── Resolution（Services，只读，不执行）──
ResolutionRequest = { intent: IntentResult, identity, permissions,
                      environment: {installed, enabled, healthy} }
ResolutionResult  = { resolution_id,
                      candidates: [CapabilityDefinition],
                      selected,                  # 唯一 or None
                      dependencies,
                      input_arguments,
                      unavailable_reason,        # NOT_FOUND | NOT_INSTALLED
                                                 # | DISABLED | NO_PERMISSION
                                                 # | DEP_MISSING | UNAVAILABLE
                      unmet_conditions,
                      requires_clarification }

# ── Scheduling（Services）──
ScheduleRequest = { resolution: ResolutionResult, constraints, resource_state,
                    governance_requirements }
ScheduleResult  = { schedule_id, plan_id,
                    tasks: [Task], task_nodes: [TaskNode],
                    dependencies: {node_id: [dep_ids]},
                    decisions: [{node_id, chosen_binding, reason}],
                    execution_order: [node_id] }
```

### 边界裁决

| 边界 | 裁决 |
|---|---|
| Intent 能否执行 | ❌ 绝对不能 |
| Resolution 能否调用工具 | ❌ 绝对不能（只读 Registry） |
| Scheduling 能否执行 | ❌ 只产出计划 |
| 谁驱动执行 | Production Engine（`scheduler_pump.drive`） |
| 寒暄正则能否当 Intent | ❌ **明确禁止**——必须 `CHITCHAT` 类型 + 原因字段 |

---

## 六、Policy / Approval / Execution 协议（ADR-04）

```python
ExecutionRequest = {
  execution_id,              # 稳定
  request_digest,            # ★ sha256(规范化后的全部字段) — 不可变摘要
  initiator: { identity_id, company_id },
  capability: { capability_id, version },
  action,
  arguments,
  target_resources,
  working_directory,
  policy_version,
}

PolicyDecision = { decision_id, request_digest, verdict: ALLOW|DENY|REQUIRE_APPROVAL,
                   matched_rules, policy_version, decided_at }

ApprovalRequest = { approval_id, request_digest, execution_id,
                    expires_at, required_approver_role }

ApprovalDecision = { approval_id, request_digest, decision: APPROVED|REJECTED,
                     approver_identity, decided_at, reason }

ExecutionAuthorization = { authorization_id, execution_id, request_digest,
                           policy_decision_id, approval_decision_id, valid_until }

ExecutionRecord = { record_id, execution_id, request_digest,
                    started_at, finished_at, status,
                    stdout, stderr, exit_code, artifacts, evidence_ids }
```

### 强制不变量

| # | 不变量 |
|---|---|
| I-1 | 执行器**只接受** `ExecutionAuthorization`，不接受裸命令 |
| I-2 | 执行前**必须**重算 `request_digest` 并比对；不一致 → `REJECTED` |
| I-3 | 审批**只绑定** `request_digest`，不绑定命令字符串 |
| I-4 | CLI/UI **无** Policy 和 Approval 真相（当前 `_ask_sh` 违反，P0） |
| I-5 | 全部执行入口（CLI / `run --plan` / `run --task` / Agent / Workflow）走同一 Protocol |

### 现有实现证据

| 项 | 现状 |
|---|---|
| `_ask_sh`（`welcome.py:1078`） | 内联审批，**无 digest**，直接 `subprocess.run` |
| `approval.py:92` `ApprovalGate` | ✅ 有状态机，CLI **不用** |
| `approvals.json` | ❌ **不存在**（从未持久化，E9） |

---

## 七、Task / NodeRun / Execution 生命周期（ADR-05）

### 7.1 四层裁决

| 对象 | 定义 | 数量关系 |
|---|---|---|
| **Task** | 业务目标（WHY + WHAT），有验收标准 | 1 Task → N TaskNode |
| **TaskNode** | 可调度最小单位（依赖图节点），声明 `required_capability_refs` | 1 TaskNode → N NodeRun |
| **Node** | 可复用专业工作单元**模板**（HOW），有输入输出契约 | 被 TaskNode 引用 |
| **NodeRun** | **一次具体执行事实**（唯一 ID、时间、结果） | 1 NodeRun → 1 Execution |

**关键裁决**：
- **Node ≠ NodeRun**（模板 vs 实例）—— 禁止合并
- **NodeRun 不删除**（现状零调用者 → 接入或标 deprecated，**不能删**）
- **Execution 是 NodeRun 的执行细节**，不是同义词

### 7.2 Execution 状态机（沿用现有冻结表）

```
CREATED → RUNNING → WAITING_DECISION → RUNNING
                 ↓  → WAITING_ACTION  → RUNNING
                 ↓  → COMPLETED | FAILED   (终态, 无出口)
```

证据：`kernel/execution_loop.py:76` `_ALLOWED_TRANSITIONS` ✅ 已有并冻结。

### 7.3 NodeRun 状态机（新建）

```
PENDING → RUNNING → SUCCEEDED | FAILED | CANCELLED
        ↓
     WAITING_FOR_USER → RUNNING | CANCELLED
        ↓
     CHECKPOINTED → RUNNING (resume)
```

---

## 八、Verification / Evidence / Acceptance（ADR-06）

### 8.1 核心不变量

| # | 不变量 |
|---|---|
| I-6 | `exit_code == 0` **≠** Task 成功 |
| I-7 | 模型说"已完成" **≠** Task 成功 |
| I-8 | Verification PASS ≠ Acceptance 通过 ≠ Delivery 完成 |

### 8.2 四层递进

```
Execution    → 进程跑完（exit_code）
Verification → 结果符合规则（PASS / FAIL / INCONCLUSIVE / BLOCKED）
Acceptance   → 满足业务标准（人/策略判定，引用 Verification + Evidence）
Delivery     → 已交付到目标（有回执）
```

### 8.3 Evidence 契约

```python
Evidence = {
  evidence_id,
  evidence_type,      # EXECUTION_OUTPUT | VERIFICATION_RESULT | APPROVAL_RECORD
                      # | ARTIFACT | TEST_REPORT | GIT_DIFF | USER_DECISION
  source,
  content_ref,        # 内容或 artifact 引用（不存大文本）
  producer,           # capability_id / agent_id / system
  timestamp,
  lineage: { company_id, project_id, work_id, task_id, node_run_id,
             execution_id, verification_id },
  integrity: { sha256 },
}
```

### 8.4 现有缺口

| 项 | 证据 |
|---|---|
| `events.evidence` 0% 填充 | `factory.db` 286 条全空（E5） |
| `Evidence` 类在 `learning/types.py:151` | **位置错误**（应在生产域） |
| `Acceptance` 无 ID | `contracts/work:19` |

---

## 九、五层边界表（ADR-07）

| 层 | 应拥有 | 当前实况 | 偏差 |
|---|---|---|---|
| **Core** | 身份/Company/Department/Role/Project/Work Anchor/Policy 契约/不变量 | `core/scheduler` 存在；无 Policy | ⚠️ Core 无治理权威 |
| **Services** | Intent/Resolution/Policy/Approval/Scheduling/Verification/Audit/Learning | 除 Intent/Resolution/Policy 外均有 | ⚠️ 缺 3 个核心服务 |
| **Production Engine** | Task/TaskNode/NodeRun/Execution/状态/重试/恢复/Evidence 关联 | `scheduler_pump` ✅；`node_runtime` 孤立 | ⚠️ NodeRun 未接线 |
| **Plugins** | Agent/Skill/Tool/Model/Provider/Runtime/Connector | ✅ 齐全 | ✅ |
| **Projections** | CLI/Web/UI/Dashboard | CLI 承担**意图 + 白名单** | ❌ **越权** |

### 必须迁出的职责

| 职责 | 当前位置 | 目标 |
|---|---|---|
| 执行白名单 | `chat.py:47 READONLY_PREFIXES` | Core/Policy |
| 审批逻辑 | `welcome.py:1078 _ask_sh` | Services/Approval |
| 意图判断 | `chat.py:303 _system_prompt` | Services/Intent |
| 能力清单 | `chat.py:267` 硬编码 | Services/Resolution |

---

## 十、SSOT 总表（ADR-08）

| 领域 | 唯一事实来源 | 维护者 | 读接口 | 写接口 | 当前实现 | 缺口 |
|---|---|---|---|---|---|---|
| Company | **NONE** | — | — | — | `org/types.py:68`（无数据） | 🔴 从未落盘 |
| Organization | **NONE** | — | — | — | 概念聚合 | 🔴 |
| Department | `Company.departments` | org/store | — | — | ✅ 定义 | 🟡 无数据 |
| Identity | `org/identity.py` | — | — | — | ✅ | 🟡 |
| Employee | `org/types.py:127` | — | `EmployeeRegistry` | — | ✅ | 🟡 无数据 |
| Role（组织） | `org/types.py:98` | — | — | — | ✅ | 🟡 |
| Professional Role | **NONE** | — | — | — | ❌ | 🔴 不存在 |
| Project | `org/projects.json` | `ProjectStore` | ✅ | ✅ | ✅ 2 条 | ✅ |
| Work | `contracts/work:40` | — | — | — | ⚠️ 无 ID | 🟡 |
| Capability Identity | **NONE** | — | — | — | 3 套并行 | 🔴 |
| Capability Contract | **NONE** | — | — | — | ❌ | 🔴 |
| Capability Binding | `org/capabilities.py:171` | — | — | — | ✅ | 🟡 |
| Availability | **NONE** | — | — | — | 混在 `is_readonly` | 🔴 |
| Intent | **NONE** | — | — | — | ❌ | 🔴 |
| Policy | **NONE** | — | — | — | 3 处分散 | 🔴 |
| Approval | `org/approval.py:92` | `ApprovalGateStore` | ✅ | ✅ | ✅ 定义 | 🟡 `approvals.json` 不存在 |
| Scheduling | `scheduler_pump.drive` | — | ✅ | — | ✅ plan 路径 | 🟡 task 路径独立 |
| Task | **NONE** | — | — | — | 3 个类 | 🔴 |
| TaskNode | `contracts/work:74` | — | ✅ | — | ✅ 契约 | 🟡 无持久化权威 |
| Node | `node_runtime.py:75` | — | ✅ | ✅ | ✅ | 🟡 |
| NodeRun | `node_runtime.py:129` | — | ✅ | ✅ | ✅ | 🔴 零调用者 |
| Execution | `kernel/execution_loop.py:63` | — | ✅ | ✅ | ✅ 六状态 | ✅ |
| Verification | `validation/verification.py` | — | ✅ | — | ✅ 真实 pytest/ast | 🟡 仅 release 用 |
| Evidence | **NONE** | — | — | — | 0% 填充 | 🔴 |
| Acceptance | `contracts/work:19` | — | — | — | ⚠️ 无 ID | 🟡 |
| Release | `delivery/release_service.py` | — | ✅ | ✅ | ✅ | 🟡 |
| Delivery | **NONE** | — | — | — | ❌ | 🔴 |

**统计：11 项 NONE / 18 项有实现 / 6 项部分。**

---

## 十一、现有代码映射表

| 目标概念 | 现有实现 | 迁移动作 |
|---|---|---|
| CapabilityDefinition | **无** | 🆕 新建 `services/capability/definitions.py` |
| CapabilityBinding | `org/capabilities.py:171` | 适配（改 import） |
| ModelCapability | `kernel/capability.py:89` | 保留，标 `kind=MODEL` |
| ProviderCapability | `providers/capability.py:33` | 保留，标 `kind=PROVIDER` |
| OrgCapability | `org/capabilities.py:649` | **重命名**为 `OrgCapabilityPool`（避免同名） |
| Intent | **无** | 🆕 Services 新建 |
| `interpreter.py` | ✅ 已有寒暄/facts | **复用**为 Intent 的 `CHITCHAT` 分支 |
| Policy | **无** | 🆕 Services 新建 |
| Approval | `org/approval.py:92` | **保留**，CLI 改为调用它 |
| `_ask_sh` | `welcome.py:1078` | 迁入 Approval，CLI 只做 UI |
| `READONLY_PREFIXES` | `chat.py:47` | 迁入 Policy，保留 fallback |
| Task（3 个） | `contracts/work:60` 为契约 | 其余适配 |
| NodeRun | `node_runtime.py:129` | 接入 `scheduler_pump` |
| Evidence | `learning/types.py:151` | **迁到** `services/evidence/` |
| events.evidence | `factory.db` | 开始填充 |

---

## 十二、迁移顺序（唯一推荐，8 步）

| 步 | 内容 | 前提 | 验证 | 回滚 |
|---|---|---|---|---|
| **1** | 冻结本 ADR | 无 | 评审通过 | — |
| **2** | 新建 `services/capability/`（Definition + Registry） | 步 1 | 单测：`unknown capability → UNRESOLVED` | 新模块，删掉即可 |
| **3** | 新建 `services/policy/`（PolicyDecision） | 步 2 | 单测：白名单迁移后行为一致 | 保留 `READONLY_PREFIXES` fallback |
| **4** | `chat.py` 接入 Resolution（只读校验，不拦截） | 步 2-3 | 双跑对比：旧路径 vs 新路径决策一致 | 开关 `USE_CAPABILITY_RESOLUTION` |
| **5** | 新建 `services/intent/`，复用 `interpreter.py` | 步 1 | "你好" → `CHITCHAT`，不触发 RUN | 开关 |
| **6** | ExecutionRequest 不可变授权（迁 `_ask_sh`） | 步 3 | digest 校验；篡改被拒 | 保留旧路径 |
| **7** | Evidence 填充（events.evidence） | 步 6 | 真实任务 evidence 非空 | 新增字段，不影响旧 |
| **8** | NodeRun 接入或 deprecate | 步 6-7 | 二选一有结论 | — |

### 明确不做（本阶段）

- ❌ 不移动文件
- ❌ 不删除旧实现
- ❌ 不统一所有状态机
- ❌ 不做 GitHub / 天气接入
- ❌ 不碰既有 262 项未提交改动

### 风险与缓解

| 风险 | 缓解 |
|---|---|
| 开关双路径导致行为漂移 | 每步双跑对比测试 |
| 未提交改动被破坏 | 每步前 sha256 快照 |
| Resolution 误拦正常查询 | 先"只记录不拦截"，观察后再拦 |

---

## 十三、尚未证实的事项

| 项 | 原因 |
|---|---|
| Company 是否真被业务使用 | `company_id: ''` 全空，无使用证据 |
| `EmployeeRegistry` 是否可达 | 无调用者证据 |
| `approval.py` 能否真实工作 | `approvals.json` 不存在，从未运行 |
| `scheduler_pump.drive` 调度质量 | 需真实跑任务（写数据） |
| NodeRun 接入后的行为 | 零调用者，无运行历史 |
| Verification 在真实任务中的表现 | 仅单元级验证 |
| 3 个 `Task` 类是否语义冲突 | 需逐个读实现 |
| WebUI / Workbench 是否真存在 | 未审计投影层 |

---

## 十四、影响与后续

- **本 ADR 不改变任何运行时行为。**
- 后续 Sprint 必须引用本 ADR 的 Decision ID（ADR-01 ~ ADR-08）与不变量（I-1 ~ I-8）。
- 任何偏离本 ADR 的实现需先提出 ADR 修订，不得以"临时方案"绕过。

---

## 附录：审计基线

```
仓库:      /home/shenl/projects/AI_factory_OS/ai-software-factory
分支:      main
HEAD:      1b436056e66709e79b815dfd77812e418f4674f8
版本:      1.3.50
工作区:    262 项改动（257 修改 + 5 未跟踪）
events:    286
会话:      34
审计日期:   2026-11-21
```
