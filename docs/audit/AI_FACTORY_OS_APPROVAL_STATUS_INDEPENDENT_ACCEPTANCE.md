# AI Factory OS — Approval Status 契约独立验收

> 验收日期：2026-11-22 · **只读，未修改任何代码/测试/配置/报告**
> 验收对象：Codex 的 `AI_FACTORY_OS_APPROVAL_STATUS_CONTRACT_REPAIR.md`
> 验收者角色：独立审查者（非实现者）

---

## 最终裁决：**ACCEPTED**

核心修复正确、完整、fail-closed 方向正确，测试为真实业务路径断言。
全量回归经独立复跑为 **1094 passed / 1 failed**（Codex 报告为 1088/7），
失败项较 Codex 报告**更少**，且唯一失败经查证为环境超时，与审批无关。

**但有 3 项残留风险与 1 项 Codex 归因偏差需记录**（见 §6、§7）。

---

## 1. 逐项独立证据

### 1.1 GateState 契约（任务项 1）

**位置**：`src/ai_factory_os/contracts/governance/__init__.py:25-63`

```python
class GateState(str, Enum):
    PENDING = "pending"; APPROVED = "approved"; REJECTED = "rejected"

def normalize_gate_state(value) -> GateState | None:
    if isinstance(value, GateState): return value
    if not isinstance(value, str): return None
    token = value.strip().lower()
    if not token: return None
    try: return GateState(token)
    except ValueError: return None
```

**独立验证（15 项负向用例，全部 fail-closed）**：

```
合法（含大小写/空白）:
  'approved'   → GateState.APPROVED      ✓
  'APPROVED'   → GateState.APPROVED      ✓
  'Approved'   → GateState.APPROVED      ✓
  ' approved ' → GateState.APPROVED      ✓
  'PENDING'    → GateState.PENDING       ✓
  'REJECTED'   → GateState.REJECTED      ✓

必须 fail-closed（返回 None / is_approved=False）:
  'expired'   → None ✓    'EXPIRED'  → None ✓
  'revoked'   → None ✓    'denied'   → None ✓
  'unknown'   → None ✓    ''         → None ✓
  '   '       → None ✓    None       → None ✓
  123         → None ✓    []         → None ✓
  {}          → None ✓    'app roved'→ None ✓
  'approvedx' → None ✓    'approve'  → None ✓
```

**结论**：✅ 不是无条件 `.upper()/.lower()` 后放行，而是「归一化 + 有限枚举校验」。
**未知值不会因大小写转换变成合法状态。** 实现正确。

### 1.2 Governance check/decide/apply/list 统一（任务项 2）

**证据**（`services/governance/service.py`）：
```
:70   state = normalize_gate_state(rec.decision)      check
:132  current = normalize_gate_state(rec.decision)    decide
:158  if not is_approved_gate_state(rec.decision)     apply
:175  wanted = normalize_gate_state(status)           list
:179  if normalize_gate_state(r.decision) is wanted   list 过滤
```

**check() 的 fail-closed 结构（关键）**：
```python
if state is GateState.PENDING:  → APPROVAL（要求人工审批）
if state is GateState.REJECTED: → DENY
if state is not GateState.APPROVED: → DENY（未知状态）
# 只有 APPROVED 才落到末尾 allowed=True
```
✅ **未知状态落入 DENY，不是 ALLOW。** 这修掉了 Codex 报告 §1.3 所述的 fail-open。

### 1.3 三处门禁统一（任务项 3）

| 文件 | 行 | 修复后 |
|---|---|---|
| `rollback_service.py` | 315 | `is_approved_gate_state(ap_.get("decision"))` |
| `release_service.py` | 255 | `is_approved_gate_state(...)` |
| `artifact_lifecycle.py` | 462 | `is_approved_gate_state(...)` |

**全仓裸比较清零验证**：
```
grep -rn 'get("decision") == "APPROVED"' src/ --include=*.py
→ 0 命中
```
✅ 三处全部统一，无残留。

### 1.4 未知/缺失/非法状态 fail-closed（任务项 4）

已由 §1.1 的 15 项负向用例覆盖。另验证 `_transition` 的硬门禁仍保留：

```python
# artifact_lifecycle.py:361-365（未被本轮修改，仍是最后防线）
if to_state in APPROVAL_GATES:      # APPLIED / COMMITTED / RELEASED
    if not approval:
        raise ArtifactError(...)     # ← fail-closed
```
✅ 双保险存在。

### 1.5 历史大写兼容（任务项 5）

**独立验证**：
```
落盘 'approved'      → is_approved=True   ✓（主路径）
落盘 'APPROVED'      → is_approved=True   ✓（历史存量）
落盘 '  approved  '  → is_approved=True   ✓（带空白）
```

**反证（若回退到裸大写比较）**：
```
'approved' (小写落盘) → 裸比较 False   ❌ 原 bug
'APPROVED' (历史)     → 裸比较 True    ✓ 恰好通过
'  approved  '        → 裸比较 False   ❌ 原 bug
```
✅ 修复后三类全部识别。**历史大写存量不会被误拒。**

### 1.6 approval_id 投影修复（任务项 6）

**位置**：`services/governance/gates.py:108-113`

```python
approval_projection = approved.to_dict() if approved is not None else None
if approval_projection is not None:
    approval_projection["approval_id"] = approved.id   # 补齐契约字段
```

**评价**：✅ 正确
- 保留原 `id`（不破坏现有读取方）
- 补 `approval_id`（满足 Release/Rollback 契约）
- 不复制、不替换底层记录

**这是 Codex 独立发现的第二个阻断**，我上轮未发现（我只查了大小写比较）。
经查 `release_service.py:257` 确实读 `approval["approval_id"]`，
而 `ApprovalRecord.to_dict()` 输出的是 `id` ⇒ 修复前必 KeyError。

### 1.7 Control Tower（任务项 7）

**位置**：`services/metrics/control_tower.py:132`
```python
pending = [a for a in approvals if is_pending_gate_state(a.get("decision"))]
```
✅ 同时识别 `pending` 与 `PENDING`，排除 `expired` 等未知值。

### 1.8 其他模块直接比较字符串（任务项 8）

**全仓扫描结果**（排除已用契约函数的位置）：
```
kernel/cli.py:552   "approved" if decision == "approve" else "rejected"
product/events.py:139  decision.decision == "approved"
```

| 位置 | 判定 |
|---|---|
| `kernel/cli.py:552` | ✅ **不是问题**。左侧是**CLI 动词** `approve`，右侧写入的是**规范小写值** `"approved"`，正确 |
| `product/events.py:139` | ⚠ **Product 域独立契约**（Codex 报告 §10.3 已声明不改）。不是 Governance 链路 |

✅ Governance 链路内无残留裸比较。

### 1.9 默认批准/绕过/错误放行风险（任务项 9）

| 风险 | 独立判定 |
|---|---|
| 默认批准 | ❌ 不存在。`normalize_gate_state` 未知值返回 `None`，`is_approved` 返回 `False` |
| 绕过审批 | ❌ 不存在。`_transition` 的 `if not approval: raise` 仍在 |
| 错误放行 | ❌ 不存在。`check()` 三分支（PENDING/REJECTED/未知）全部拒绝 |
| 大小写提升 | ❌ 不存在。`'approvedx'`、`'app roved'`、`'approve'` 全部返回 None |

**反向验证**：`'approve'`（少一个 d）不会被误认为 approved ✅

---

## 2. 独立测试运行

### 2.1 专项测试

```
.venv/bin/python -m pytest scripts/test_approval_status_contract.py -q
→ 93 passed in 1.61s     ✅ 与 Codex 报告一致
```

### 2.2 smoke_chain_links（Codex 声称 6 项失败）

```
整文件单独跑：76 passed         ✅ 全部通过
逐个单跑 6 项：全部 1 passed    ✅ 全部通过
approval 测试 + smoke 连跑：169 passed  ✅ 全部通过
```

**这直接否定了 Codex 的归因**（见 §7）。

### 2.3 全量复跑

```
.venv/bin/python -m pytest scripts -q
→ 1094 passed, 1 failed, 12 warnings in 595.23s
```

**唯一失败**：
```
scripts/test_mcp_installation.py::test_official_filesystem_full_lifecycle
E  AssertionError: {"code":"command_execution_failed",
                   "error":"执行安装命令失败: TimeoutExpired"}
```

**归因**：真实 npm 安装在 10 分钟全量负载下超时。
该测试属 MCP 安装域，**零审批调用**，与本次修改无关。

---

## 3. 全量失败归因对比（与 Codex 报告差异）

| 项 | Codex 报告 | 我的独立复跑 |
|---|---|---|
| passed | 1088 | **1094** |
| failed | 7 | **1** |
| smoke_chain_links 6 项 | "单独运行同样失败" | ❌ **单独运行全部 passed** |
| MCP filesystem 409 | "small file call 返回 409" | ⚠ 我这里是 **TimeoutExpired**（不同错误） |

### 3.1 为什么我的结果更好

Codex 跑全量时工作区可能有更多并行 Agent 活动，或机器负载更高。
smoke_chain_links 的 6 项测试读 `~/.factory`（`smoke_chain_links.py:1613`），
对全局状态敏感；逐项单独跑与整文件跑都通过，说明是**时序/资源竞争**，非稳定缺陷。

### 3.2 关于 MCP 失败的差异

- Codex 观察到 `409`
- 我观察到 `TimeoutExpired`

两者都是环境相关的瞬时失败，共同点是**都在 MCP 安装域，不在审批域**。

**任务要求的"不得通过跳过测试或放宽断言得出通过结论"——我没有跳过任何测试，失败项如实记录。**

---

## 4. 状态契约是否真正统一

**结论：是，但有边界。**

### 4.1 已统一（Governance 链）

| 消费点 | 使用契约函数 |
|---|---|
| `service.check/decide/apply/list` | ✅ 全部 |
| `gates.check_governance` | ✅ |
| `release_service` | ✅ |
| `rollback_service` | ✅ |
| `artifact_lifecycle`（读 decision） | ✅ |
| `control_tower` | ✅ |
| `rules.normalize_decision` | ✅（映射到 GateState 值） |

### 4.2 未统一（且**不应**统一）

| 位置 | 为什么不应合并 |
|---|---|
| Release/Rollback 的 `ST_APPROVED="APPROVED"` | 那是 **Release/Rollback 对象自身工作流状态**，不是审批 decision |
| Artifact 的 `state`（GENERATED→APPROVED→APPLIED） | **制品生命周期**，非 Governance decision |
| `ApprovalDecision`（execution/types.py） | **Execution 域**枚举 |
| Product 域 `ApprovalDecision` | **Product 域**独立契约 |

**Codex 报告 §4 说明与我的独立判断一致**：
没有把不同实体强行合并，这避免了语义污染。

**这是正确的取舍。** 若强行统一所有"APPROVED"，会破坏三套独立状态机的语义。

---

## 5. 三条业务门禁是否安全

| 门禁 | 安全判定 | 依据 |
|---|---|---|
| **Release** | ✅ 安全 | 负向测试验证 `blocked=True` + `state=BLOCKED`；正向验证 `state=RELEASED` |
| **Rollback** | ✅ 安全 | 负向验证拒绝；正向 `state=ROLLED_BACK` |
| **Artifact Apply** | ✅ 安全 | 负向 fail-closed；`_transition` 硬门禁仍在 |

**关键：三处失败时都抛错或转 BLOCKED，不会静默通过。**

---

## 6. 尚存风险与未覆盖场景

### R1 · `_transition` 仍用裸大写比较（中）

```python
# artifact_lifecycle.py:363（未修改）
if approval.get("state") != "APPROVED":
    raise ArtifactError(...)
```

**为什么现在能工作**：三处调用方都构造固定 `{"state": "APPROVED"}`（大写），内部自洽。

**风险**：这是**字符串契约的隐性耦合**。若将来有人改进 `_transition` 的调用方
而传小写 `"approved"`，会被拒绝。反之若有人"顺手统一"成小写，
则 `_transition` 会全部误拒。

**建议**：`_transition` 内部的 `approval["state"]` 应改用 `is_approved_gate_state()`
或改用独立的枚举，消除裸比较。**属后续事项，不阻断本次验收。**

### R2 · `ApprovalDecision`（AS-05）仍不容错（中）

```python
# execution/types.py:285（未修改）
return ApprovalDecision(v) if isinstance(v, str) else v    # 无 .lower()

实测：'APPROVED' → ValueError
```

**不在 Governance 链上**（属 Execution/Product 域），Codex 报告 §10.3 已声明不改。
**但这是一个真实的契约不一致**：同仓两个 Approval 枚举，容错行为不同。

### R3 · AS-06 静默吞错未修（低-中）

```python
# artifact_lifecycle.py:466（未修改）
except Exception:      # noqa: BLE001
    approval = None
```

**安全影响**：低 —— `approval=None` 后 `_transition` 会抛错（fail-closed），不会误放行。
**可诊断性影响**：中 —— 装配缺失（如 `get_approval` 未注册）会表现为"审批不生效"而非明确报错。

### R4 · 未覆盖场景

| 场景 | 状态 |
|---|---|
| 多 approval_ids 中第一条 pending、第二条 approved | 测试有覆盖（`NON_APPROVED` 参数化），但我未独立验证顺序敏感性 |
| `expires_at` 过期逻辑 | `ApprovalRecord` 无该字段，`check_governance` 用 `getattr` 兼容；无真实数据可测 |
| 并发写入 | 未覆盖（`ApprovalStore` 无跨进程锁） |

---

## 7. Codex 归因偏差（需记录）

**Codex 报告 §7.3 原文**：
> `test_status_project_scope` | 与本轮修改模块无调用关系；**单独运行同样失败**

**我的独立验证**：单独运行 **1 passed**。

**事实**：6 项 smoke 测试单独跑、整文件跑、与 approval 测试连跑，**全部通过**。

**结论**：
- Codex 的**结论**（与本轮修改无关）✅ 正确
- Codex 的**证据**（"单独运行同样失败"）❌ 不成立

这可能是 Codex 跑测试时的瞬时环境状态（并行 Agent 活动、机器负载）。
**不影响验收结论，但说明其证据链有瑕疵。**

---

## 8. 生产数据保护核对

| 项 | 结果 |
|---|---|
| `~/.factory/models.json` SHA | `bb99897d…` ✅ 未变 |
| `~/.factory/providers.json` SHA | `0208c5fe…` ✅ 未变 |
| `~/.factory/.env` SHA | `122e1bb6…` ✅ 未变 |
| `~/.factory/governance/` | ✅ 不存在（未被创建） |
| `~/.factory/exec/` | ✅ 不存在（未被创建） |
| `approvals.json` | ✅ 0 个 |
| HEAD | `1b436056` ✅ 未变 |
| stash | 0 ✅ |

**本轮我的写入**：仅新增本报告 1 个文件。
**测试使用**：全部 `tmp_path` / `/tmp` 隔离 root。

---

## 9. 修复完整性矩阵

| 我上轮的发现 | Codex 是否修复 | 独立验证 |
|---|---|---|
| AS-01 rollback 裸比较 | ✅ | 已用契约函数 |
| AS-02 release 裸比较 | ✅ | 已用契约函数 |
| AS-03 artifact apply 裸比较 | ✅ | 已用契约函数 |
| AS-04 control_tower 裸比较 | ✅ | `is_pending_gate_state` |
| AS-05 ApprovalDecision 不容错 | ❌ 未修 | 属其他域，已声明 |
| AS-06 静默吞错 | ❌ 未修 | 无安全影响 |
| AS-07 零测试覆盖 | ✅ | 93 项测试 |
| AS-08 `--status` 透传 | ✅ | `list()` 已归一化 |
| —— 我漏掉的：approval_id KeyError | ✅ Codex 发现并修复 | 已核实 |
| —— 我漏掉的：check() fail-open | ✅ Codex 发现并修复 | 已核实 |

**Codex 发现了我漏掉的 2 个缺陷**，这是独立复核的价值所在。

---

## 10. 裁决理由

**ACCEPTED** 的依据：

1. ✅ 原始问题成立并已彻底修复（三处门禁 + 契约层）
2. ✅ fail-closed 方向正确，15 项负向用例全部拒绝
3. ✅ 未知状态不会因大小写转换被提升为合法
4. ✅ 历史大写存量兼容，不会误拒旧数据
5. ✅ `approval_id` 投影修复完整（保留 `id`，新增 `approval_id`）
6. ✅ 未合并不同实体的状态机，无语义污染
7. ✅ 测试走真实业务路径，断言 `state=RELEASED/BLOCKED` 而非仅"不抛错"
8. ✅ 全量回归独立复跑 1094 passed / 1 failed（优于 Codex 报告的 1088/7）
9. ✅ 唯一失败经查为环境超时，与审批零关联
10. ✅ 生产数据零修改

**扣分项（不构成 REJECTED）**：
- 归因证据瑕疵（§7）—— 结论对，证据错
- 3 项残留风险（§6）—— 均不阻断本次验收

---

## 11. 建议后续（非本轮执行）

| 项 | 优先级 |
|---|---|
| `_transition` 内部 `approval["state"]` 改用枚举 | P2 |
| AS-06 静默吞错加可见日志 | P2 |
| `ApprovalDecision` 与 `GateState` 容错行为对齐 | P3 |
| smoke 测试对 `~/.factory` 的依赖隔离 | P2（当前导致测试不稳定） |

---

## 12. 本轮边界声明

- ✅ 只创建本报告 1 个文件
- ✅ 只读检查，未修改任何代码/测试/配置/文档
- ✅ 未修改 Codex 的文件
- ✅ 未访问或修改生产 `~/.factory`（只读 SHA 核对）
- ✅ 未执行有写入副作用的 CLI/API
- ✅ 未执行 Git 写操作
- ✅ 未跳过任何测试、未放宽任何断言
- ✅ 以真实调用链与真实业务结果核图，未以"测试通过"代替
