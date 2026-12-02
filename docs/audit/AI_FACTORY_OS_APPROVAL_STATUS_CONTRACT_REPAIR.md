# AI Factory OS — Approval Status Contract Repair

日期：2026-11-22  
任务：P1 Approval Status Contract Consistency 修复  
仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`  
结论：**ACCEPTED**

## 1. 结论摘要

原问题成立，并确认了同链路中的第二个阻断：

1. Governance 持久化使用小写 `pending/approved/rejected`，但 Release、Rollback、Artifact Apply 只接受大写 `APPROVED`。真实审批会被三个下游门禁错误拒绝。
2. `check_governance()` 返回的审批投影只有 `ApprovalRecord.id`，Release/Rollback 却读取 `approval_id`，合法审批会在 Gate 阶段直接触发 `KeyError`。
3. `ApprovalGate.check()`、`apply()`、`list()` 也使用原始字符串精确比较；历史大写 `PENDING/REJECTED` 可能落入非预期的 ALLOW 分支，形成 fail-open 风险。
4. Control Tower 只统计大写 `PENDING`，会漏计 Governance 实际写入的小写 `pending`。

本轮以现有权威契约 `ai_factory_os.contracts.governance.GateState` 为唯一状态枚举，完成最小修复，并新增真实函数路径测试。没有创建第二套审批状态枚举、Registry、存储或状态机。

## 2. 修改前缺陷复现

使用隔离临时 Root 创建 `ProductionRun`、Evaluation、Artifact 和 Governance 审批记录，并执行真实 Release 路径。修复前第一次运行在：

```text
release_service.check()
→ check_governance() 返回 approval={"id": "APR-REPRO", ...}
→ release_service.py: rel["approval_ids"] = [approval["approval_id"]]
→ KeyError: 'approval_id'
```

这证明即使审批存在，Release 也无法完成审批投影。静态对比同时确认三个下游旧判断均为：

```python
ap_.get("decision") == "APPROVED"
```

而 Governance `ApprovalGate.decide()` 写入的是规范化小写值 `approved`。因此修复投影字段后，下一层仍会把合法审批拒绝。

修复后同一真实路径返回：

```text
gate_allowed= True approval_id= APR-REPRO
execute_failed= False
state= RELEASED
```

## 3. 唯一状态契约

权威定义位置：`src/ai_factory_os/contracts/governance/__init__.py`

- `GateState.PENDING = "pending"`
- `GateState.APPROVED = "approved"`
- `GateState.REJECTED = "rejected"`
- `normalize_gate_state(value)`：仅接受上述三个已知值的大小写变体；空值、未知值、`expired`、`revoked`、`denied`、非字符串均返回 `None`。
- `is_approved_gate_state(value)`：只有明确解析为 `GateState.APPROVED` 才返回 `True`。
- `is_pending_gate_state(value)` / `is_rejected_gate_state(value)`：统一给其他消费者使用。

大小写兼容规则是“先归一化，再检查有限枚举成员”，不是无条件 `.upper()` 或 `.lower()` 后直接放行。非法字符串不会被转换为合法状态。

Governance 命令别名仍位于 `services/governance/rules.py`：`approve/approved → approved`，`reject/rejected/deny → rejected`；非法命令返回 `None`。

## 4. 状态流转与门禁表

| 持久化状态 | 合法别名 | 是否终态 | `ApprovalGate.decide` | `ApprovalGate.apply` | Release/Rollback/Artifact Apply 门禁 |
|---|---|---:|---|---|---|
| `pending` | `PENDING` | 否 | 允许转 approved/rejected | 拒绝 | 拒绝，要求人工审批 |
| `approved` | `APPROVED` | 是 | 拒绝二次决定 | 允许 | 允许，且仍需其他业务条件 |
| `rejected` | `REJECTED` | 是 | 拒绝二次决定 | 拒绝 | 拒绝 |
| `expired` | 仅大小写变体 | 非法/非批准 | 拒绝 | 拒绝 | 拒绝 |
| `revoked` | 仅大小写变体 | 非法/非批准 | 拒绝 | 拒绝 | 拒绝 |
| `denied` | 仅大小写变体 | 非法/非批准 | 拒绝 | 拒绝 | 拒绝 |
| 缺失/空值/未知/非法类型 | 无 | 非法 | 拒绝 | 拒绝 | 拒绝 |

说明：Artifact Lifecycle 自身的 `state`（`GENERATED → APPROVED → APPLIED`）是制品生命周期状态，不是 Governance `decision`。本轮保留其大写领域语义，只修复它对 Governance `decision` 的读取。

## 5. 真实调用链与修复点

### 5.1 Governance 写入与读取

路径：

```text
ApprovalGate.request()
→ ApprovalRecord.decision = "pending"
→ ApprovalGate.decide()
→ normalize_decision()
→ ApprovalRecord.decision = "approved" | "rejected"
→ ApprovalStore.save()
```

修复：

- `services/governance/service.py`
  - `check()` 使用 `normalize_gate_state()`；大写历史 PENDING/REJECTED 不再落入 ALLOW。
  - `decide()` 接受历史大写 PENDING，但新写入始终为小写规范值。
  - `apply()` 使用 `is_approved_gate_state()`。
  - `list(status=...)` 按规范化状态过滤，非法过滤值返回空集合。
- `services/governance/rules.py`
  - 命令别名映射到 `GateState` 的规范值。
- `services/governance/gates.py`
  - 使用 `is_approved_gate_state()` 选择审批。
  - 审批投影增加 `approval_id`，与 Release/Rollback 契约一致；原 `id` 保留。

### 5.2 Release

路径：

```text
release_service.create()
→ release_service.check()
→ check_governance(action="release")
→ release_service.execute()
→ ApprovalStore.get()
→ governance decision
→ artifact_lifecycle.apply_artifact()
```

修复前：`release_service.py` 读取 `approval["approval_id"]` 时 KeyError；后续判断只接受字符串 `"APPROVED"`。  
修复后：Gate 投影提供 `approval_id`；下游通过 `is_approved_gate_state()` 判断。

### 5.3 Rollback

路径：

```text
rollback_service.create()
→ rollback_service.check()
→ check_governance(action="release")
→ rollback_service.execute()
→ get_approval()
→ governance decision
→ artifact_lifecycle.apply_artifact()
```

修复前：同样存在 Gate 投影 KeyError，并在 `execute()` 只接受 `"APPROVED"`。  
修复后：复用同一 Gate 投影和统一状态判断。

### 5.4 Artifact Apply

路径：

```text
artifact_lifecycle.apply_artifact()
→ get_approval hook (bootstrap.wiring)
→ ApprovalStore.get()
→ governance decision
→ _transition(...APPLIED..., approval)
```

修复前：只接受 `"APPROVED"`，导致 Governance 的 `"approved"` 被判为无有效审批。  
修复后：使用 `is_approved_gate_state()`；非批准状态最终由 Approval Gate 拒绝，Artifact 不会进入 `APPLIED`。

### 5.5 Control Tower 投影

`services/metrics/control_tower.py` 的待办审批统计改用 `is_pending_gate_state()`，同时统计小写规范值与历史大写 `PENDING`，排除未知状态。

## 6. 修改文件

| 文件 | 修改原因 |
|---|---|
| `src/ai_factory_os/contracts/governance/__init__.py` | 在现有权威 `GateState` 上增加统一归一化与 fail-closed 判断 |
| `src/ai_factory_os/services/governance/rules.py` | 命令别名映射到规范状态值，去掉重复字符串字面量 |
| `src/ai_factory_os/services/governance/service.py` | Gate check/decide/apply/list 全部使用统一状态契约 |
| `src/ai_factory_os/services/governance/gates.py` | 统一审批选择；修复审批投影 `approval_id` 契约 |
| `src/ai_factory_os/services/delivery/release_service.py` | Release 门禁改用统一状态判断 |
| `src/ai_factory_os/services/operations/rollback_service.py` | Rollback 门禁改用统一状态判断 |
| `src/ai_factory_os/services/organization/artifact_lifecycle.py` | Artifact Apply 的 Governance decision 改用统一判断 |
| `src/ai_factory_os/services/metrics/control_tower.py` | Governance pending 投影支持规范小写及历史大写 |
| `scripts/test_approval_status_contract.py` | 新增状态契约、Governance 和三条业务门禁回归测试 |

以上运行时代码文件中已有其他 Agent 的未提交修改。本次只做增量 patch，没有替换整文件、回滚或格式化无关代码。

## 7. 测试结果

### 7.1 专项测试

```text
.venv/bin/python -m pytest -q scripts/test_approval_status_contract.py
93 passed
```

覆盖：

- `approved` / `APPROVED` / 前后空白的合法兼容。
- `pending`、`rejected`、`expired`、`revoked`、`denied`、未知值、空值、`None`、非法类型均不得被判为批准。
- 历史大写 PENDING/REJECTED 的 Gate 行为。
- Governance `check/decide/apply/list` 状态语义。
- `check_governance()` 的小写/大写 approved 与 `approval_id` 投影。
- Release 小写/大写 approved 正向路径，以及 13 种非批准/缺失状态负向路径。
- Rollback 小写/大写 approved 正向路径，以及非批准状态负向路径。
- Artifact Apply 小写/大写 approved 正向路径，以及非批准/缺失 decision 的 fail-closed 行为。
- Control Tower 同时识别 `pending` 和 `PENDING`，排除 `expired`。

### 7.2 相关回归

```text
.venv/bin/python -m pytest -q \
  scripts/test_approval_status_contract.py \
  scripts/test_verdict_status_mapping.py \
  scripts/test_execution_closure_regressions.py \
  scripts/test_project_show_truth.py
137 passed
```

### 7.3 全量 `scripts` 回归

```text
.venv/bin/python -m pytest -q scripts
1088 passed, 7 failed, 12 warnings in 477.45s
```

如实列明 7 个失败：

| 失败测试 | 与本轮关系 |
|---|---|
| `smoke_chain_links.py::test_status_project_scope` | 与本轮修改模块无调用关系；单独运行同样失败，失败点为 `status --project` 空转 |
| `smoke_chain_links.py::test_cli_chat` | 与本轮修改模块无调用关系；`/status` 命令未执行 |
| `smoke_chain_links.py::test_output_readability` | 与本轮修改模块无调用关系；status 表格输出缺失 |
| `smoke_chain_links.py::test_dashboard_authority` | 与本轮修改模块无调用关系；项目数字段缺失 |
| `smoke_chain_links.py::test_console_domains` | 与本轮修改模块无调用关系；console 域命令总体失败 |
| `smoke_chain_links.py::test_cli_shell` | 与本轮修改模块无调用关系；交互式 CLI 未执行命令 |
| `test_mcp_response_limit.py::test_official_filesystem_server` | 与本轮修改模块无调用关系；官方 filesystem MCP small file call 返回 409，单独运行同样失败 |

全量测试没有报告任何 Approval Status 专项或三门禁测试失败。上述 7 项未在本轮修改范围内，也没有通过修改断言、跳过测试或降低安全门槛处理。

### 7.4 静态检查

```text
.venv/bin/ruff check scripts/test_approval_status_contract.py
All checks passed!

.venv/bin/python -m compileall -q <changed modules/test>
compile-ok
```

对相关运行时代码执行 Ruff 时仅剩原文件既有规则告警（另有 8 项 `S110/FURB162/PLW1510`），新引入的审批状态代码没有新增 Ruff 告警。

## 8. 安全负向测试

- 未知、空、缺失、`None`、非字符串：`normalize_gate_state()` 返回 `None`，不批准。
- `expired/EXPIRED`、`revoked/REVOKED`、`denied/DENIED`：不批准；Release、Rollback、Artifact Apply 均不通过。
- 历史大写 `PENDING`：Governance Gate 返回 APPROVAL，不会 ALLOW；`ApprovalGate.apply()` 拒绝。
- 历史大写 `REJECTED`：Governance Gate 返回 DENY。
- 只有大小写差异的已知合法状态可兼容；任意未知字符串不能靠大小写转换变成 approved。
- Artifact Apply 在审批读取失败或缺失 decision 时抛出 `ArtifactError`，Artifact 保持 `APPROVED`，不会进入 `APPLIED`。

## 9. 生产数据与 Git 保护

### 9.1 生产 Root

全量测试前后只读检查：

```text
prod_before=1795348391 4096
prod_after=1795348391 4096
~/.factory/governance/approvals.json = absent
```

所有写入型测试均使用 pytest `tmp_path` 或 `/tmp` 临时 Root；没有执行生产 CLI/API 写操作，没有迁移或修改生产审批数据。

### 9.2 Git 基线

```text
branch: main
HEAD: 1b436056e66709e79b815dfd77812e418f4674f8
stash: 0
```

开始调查时工作区已有 356 个 modified/untracked 条目；交付时记录为 360 条。本任务新增文件为 `scripts/test_approval_status_contract.py` 与本报告，其余并行变化保持原状。本轮未执行：

- `git commit` / `git push`
- `git reset` / `git clean`
- `git stash`
- `git checkout` / `git restore`

目标文件开始时已存在其他 Agent 的未提交修改；本次只增量修改审批状态相关行，没有覆盖 Hermes 文件、MCP 文件、Plugin Kernel 或冗余审计报告。

## 10. 未解决问题与边界

1. `ApprovalRecord` 当前没有持久化 `expires_at` 字段。`check_governance()` 对已有该属性的记录继续执行过期判断；`expired` 作为非批准状态在门禁中 fail-closed。本轮没有扩大为过期策略模型重构。
2. Artifact Lifecycle 的大写 `state` 仍是独立制品生命周期契约，本轮未将其与 Governance `decision` 合并。
3. Product Approval 与 Organization Approval 是独立领域契约，本轮未改写其业务语义。
4. 全量回归中的 7 个既有/并行失败未修复，按任务边界如实保留。
5. 本轮未开始 RD-005、RD-011 或其他冗余清理。

## 11. 最终裁决

**ACCEPTED**

原始 Approval Status 大小写不一致已确认并修复；同时修复了同链路中发现的审批投影字段缺口和 Governance 历史大写状态的 fail-open 风险。专项契约测试、三条业务门禁测试以及相关回归均通过。全量测试中的 7 个失败与本轮调用链无直接关系，已如实记录，未通过放宽测试或安全策略处理。
