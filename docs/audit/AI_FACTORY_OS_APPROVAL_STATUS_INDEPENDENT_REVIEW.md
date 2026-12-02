# AI Factory OS — Approval Status 契约独立复核

> 复核日期：2026-11-22 · **只读，未修改任何代码/测试/配置/文档**
> 复核性质：独立调查，**不参与 Codex 的修改**
> 状态：Codex **尚未开始修改**（4 个目标文件 mtime 均为 2026-10-26 01:33:30）

---

## 结论摘要

| 问题 | 判定 |
|---|---|
| **原始问题是否成立** | ✅ **成立，且比描述更严重**：不是"大小写可能不匹配"，而是**三处门禁恒为 False**，合法审批 100% 被拒 |
| **失败方向** | ✅ **fail-closed**（拒绝而非误放行）—— 安全方向正确，但功能完全失效 |
| **影响面** | 3 处审批门禁 + 1 处待办统计 + 1 个枚举类型 |
| **测试覆盖** | ❌ **零覆盖**（`scripts/` 中无任何 `apply_artifact` / rollback approval / release approval 测试） |
| **Codex 方案评价** | 待其提交后复核；本轮给出设计判据 |

---

## 1. 原始问题是否成立

### 1.1 成立，且是确定性失效（不是概率问题）

```python
# 写入侧（唯一写入口）
services/governance/rules.py:74
def normalize_decision(decision: str) -> str | None:
    return _DECISION_MAP.get(str(decision).lower())     # ← 恒小写

_DECISION_MAP = {
    "approve": "approved", "approved": "approved",
    "reject": "rejected", "rejected": "rejected", "deny": "rejected",
}
```

**实测**：
```
'approve'  → 'approved'
'APPROVE'  → 'approved'
'Approved' → 'approved'
'APPROVED' → 'approved'
'approved' → 'approved'
```
**无论输入什么大小写，落盘恒为小写 `"approved"`。**

```python
# 读取侧（三处门禁）
ap_.get("decision") == "APPROVED"      # ← 恒大写
```
**`"approved" == "APPROVED"` → `False`**（实测）

### 1.2 为什么比描述更严重

报告标题说"小写 `approved` 与大写 `APPROVED` **是否确实导致**合法审批被拒绝"。

实测答案是：**不是"可能"，是"必然"**。因为：
- 写入口**只有一个**（`normalize_decision`），恒小写
- 三处门禁**全是**裸大写比较
- 二者 100% 不匹配

**不存在"有时能通过"的情况。**

---

## 2. 完整调用链与证据位置

### 2.1 状态定义层

| 位置 | 类型 | 值 |
|---|---|---|
| `services/governance/store.py:23` | `ApprovalRecord.decision: str` | 默认 `"pending"`（小写） |
| `services/execution/types.py:80` | `ApprovalDecision(str, Enum)` | `PENDING="pending"` `APPROVED="approved"` `REJECTED="rejected"` |
| `services/organization/approval.py:45` | `ApprovalStatus(str, Enum)` | 同上三值 |

**三个定义的值域一致（全小写），但容错能力不同。**

### 2.2 产生（写入口唯一）

```
CLI `factory approval approve|deny <id>`
  ↓
apps/cli/main.py:2658   store = ApprovalStore(ctx.root / "governance")
  ↓
services/governance/service.py:110  decide(approval_id, decision, ...)
  ↓  d = normalize_decision(decision)          ← 小写归一
services/governance/service.py:128  rec.decision = d
  ↓
services/governance/store.py:113    save(rec) → _write(records)
  ↓
<root>/governance/approvals.json   {"approvals": {"AP-x": {"decision": "approved"}}}
```

**唯一写入口，唯一大小写。**

### 2.3 读取层四条路径（**只有一条正确**）

| # | 位置 | 比较方式 | 正确？ |
|---|---|---|---|
| 1 | `services/governance/gates.py:87` | `_norm(r.decision) == _APPROVED`<br>`_norm` = `str(x).strip().lower()` | ✅ **正确** |
| 2 | `services/governance/gates.py:135` | 同上 | ✅ **正确** |
| 3 | `services/operations/rollback_service.py:314` | `ap_.get("decision") == "APPROVED"` | ❌ **恒 False** |
| 4 | `services/delivery/release_service.py:254` | `ap_.get("decision") == "APPROVED"` | ❌ **恒 False** |
| 5 | `services/organization/artifact_lifecycle.py:460` | `ap_.get("decision") == "APPROVED"` | ❌ **恒 False** |
| 6 | `services/metrics/control_tower.py:130` | `a.get("decision") == "PENDING"` | ❌ **恒 False**（统计） |

### 2.4 三处门禁的代码结构完全一致

```python
# rollback_service.py:311-316 / release_service.py:251-256 / artifact_lifecycle.py:457-462
gov_approval = None
if <ids>.get("approval_ids"):
    for aid_ in <ids>["approval_ids"]:
        ap_ = get_approval(root, aid_)          # 或 _gov.get(aid_).to_dict()
        if ap_ and ap_.get("decision") == "APPROVED":     # ← 三处同一行
            gov_approval = {"approval_id": aid_, "state": "APPROVED", ...}
            break
```

**同一段代码被复制了三次，同一处 bug 被复制了三次。**

---

## 3. 状态定义及流转表

### 3.1 值域（三处定义一致）

| 值 | 语义 | 终态 |
|---|---|---|
| `pending` | 待决 | 否 |
| `approved` | 批准 | ✅ 是 |
| `rejected` | 拒绝 | ✅ 是 |

### 3.2 流转表

```
pending ──approve──→ approved
pending ──reject───→ rejected
approved ──→ (终态，不可再流转)
rejected ──→ (终态，不可再流转)
```

**证据**：`organization/approval.py:70` 注释「approved/rejected 不可再流转（APPROVAL_TRANSITIONS 空）」；
`governance/service.py:120` `if rec.decision != "pending": raise 审批已终态`。

### 3.3 大写键在**另一套状态机**里是"状态"而非"审批决定"

⚠ **这是一个容易混淆但实际无害的点**：

```python
# release_service.py / rollback_service.py
ST_PENDING="PENDING"  ST_GATED="GATED"  ST_APPROVED="APPROVED"  ST_RELEASING="RELEASING"
```

这是 **Release / Rollback 对象自身的工作流状态**（大写），
不是 **Approval 记录的 decision**（小写）。两者是不同实体，不应统一。

**若 Codex 的"统一状态契约"把这两者合并，会引入真实风险。** 见 §7。

---

## 4. Codex 修复方案的正确性评价

### 4.1 现状：Codex 尚未开始

四个目标文件 mtime 全部为 `2026-10-26 01:33:30`，**无修改**。
故本轮只能给**设计判据**，不是评价其实现。

### 4.2 设计判据（Codex 的方案应满足以下条件才算正确）

| # | 判据 | 若不满足的后果 |
|---|---|---|
| D1 | 修复必须覆盖**全部 3 处**门禁，不能只改一处 | 漏改的门禁仍恒拒 |
| D2 | 归一化方向必须与**写入口一致**（小写） | 若改成大写归一，需同步改 `normalize_decision` 与所有存量数据 |
| D3 | 必须保留 `_norm()` 的语义（`strip().lower()`） | 仅 `.lower()` 会漏掉空白 |
| D4 | **不得**把 `Approval.decision`（小写）与 `Release.state`（大写）合并 | 跨实体语义污染 |
| D5 | 未知值必须 fail-closed（不可 `default=True`） | 见 §7 |
| D6 | 必须兼容历史数据（若已有大写 `"APPROVED"` 存量） | 旧数据全部失效 |
| D7 | 必须补测试覆盖 3 处门禁的正向路径 | 当前零覆盖是 bug 存活的根因 |

### 4.3 我推荐的修复形态（供比对，非要求照搬）

**最小改动**：三处改为复用 `gates._norm()` 或新增共享函数。

```python
# 建议新增到 services/governance/rules.py（已是归一化逻辑的家）
APPROVED = "approved"
REJECTED = "rejected"
PENDING  = "pending"

def is_approved(decision: Any) -> bool:
    """审批决定判定（唯一权威）。"""
    return str(decision or "").strip().lower() == APPROVED
```

然后三处改为 `if ap_ and is_approved(ap_.get("decision")):`。

**优点**：
- 归一化逻辑只有一处，消除"复制三次 bug"
- 不改数据、不改枚举、不改状态机
- 向后兼容（小写、大写、混合大小写都能读）

**关键**：`gates.py` 的 `_norm` + `_APPROVED` 已经是这个模式，只是没被共享出来。

---

## 5. 正向、负向、边界测试缺口

### 5.1 当前覆盖：**零**

```
grep -rn "apply_artifact\|rollback.*approval\|release.*approval" scripts/test_*.py
→ 0 命中
```

**三处门禁没有任何测试。** 这是 bug 长期存活的直接原因。

### 5.2 需要的测试矩阵

| # | 类型 | 用例 | 当前 |
|---|---|---|---|
| T1 | **正向** | 落盘 `"approved"` → rollback 门禁放行 | ❌ 缺（当前恒拒） |
| T2 | **正向** | 落盘 `"approved"` → release 门禁放行 | ❌ 缺 |
| T3 | **正向** | 落盘 `"approved"` → artifact apply 放行 | ❌ 缺 |
| T4 | **负向** | 落盘 `"pending"` → 三处均拒绝 | ❌ 缺 |
| T5 | **负向** | 落盘 `"rejected"` → 三处均拒绝 | ❌ 缺 |
| T6 | **边界** | 落盘 `"APPROVED"`（历史大写存量）→ 仍放行 | ❌ 缺 |
| T7 | **边界** | 落盘 `" Approved "`（带空白）→ 仍放行 | ❌ 缺 |
| T8 | **边界** | 落盘 `""` / `None` / `"weird"` → fail-closed 拒绝 | ❌ 缺 |
| T9 | **边界** | 多 approval_ids，第一条 pending 第二条 approved → 应放行 | ❌ 缺 |
| T10 | **集成** | 真实 CLI `approval approve` → rollback 真实生效 | ❌ 缺 |
| T11 | **统计** | `control_tower.governance_pending` 能数出真实 pending | ❌ 缺（当前恒 0） |

**T6 特别重要**：若历史上曾用大写写入过（例如老区 data 迁入），
修复必须能读它，否则旧审批全部失效。

### 5.3 一个容易被漏掉的测试点

`artifact_lifecycle.py:463-464` 的 `except Exception: approval = None`：

```python
try:
    ...
    if ap_ and ap_.get("decision") == "APPROVED": ...
except Exception:      # ← 吞掉一切
    approval = None
```

修复后如果这里抛错（如 `get_approval` 未装配），
错误会被静默吞掉，表现为"审批不生效"而非报错。
**测试必须验证异常路径的可见性。**

---

## 6. 其他相关模块受影响情况

### 6.1 直接受影响（同一 bug）

| 模块 | 影响 |
|---|---|
| `services/metrics/control_tower.py:130` | 待办审批数**恒为 0**（比较 `"PENDING"` vs 落盘 `"pending"`） |
| `service.py:163` | `recs = [r for r in recs if r.decision == status]` —— `status` 来源需查，可能是同类问题 |

### 6.2 不受影响（已正确）

| 模块 | 证据 |
|---|---|
| `governance/gates.py` | `_norm()` 归一化，✅ 正确 |
| `governance/service.py:117` | `rec.decision != "pending"` —— 小写比较小写，✅ 正确 |
| `governance/service.py:147` | `rec.decision != "approved"` —— ✅ 正确 |
| `governance/service.py:136` | `if d == "approved"` —— `d` 来自 `normalize_decision`，✅ 正确 |

### 6.3 第三个发现：`ApprovalDecision` 枚举不容错

```python
# services/execution/types.py:285
def _coerce_decision(cls, v):
    return ApprovalDecision(v) if isinstance(v, str) else v   # ← 无 .lower()
```

**实测**：
```
'approved' → APPROVED     ✅
'APPROVED' → ValueError   ❌
'Approved' → ValueError   ❌
'PENDING'  → ValueError   ❌
```

对比 `ApprovalStatus.parse()`：
```
'APPROVED' → APPROVED     ✅
'Approved' → APPROVED     ✅
'weird'    → ValueError   ✅ fail-closed 正确
```

**两个同类枚举，容错行为不一致。** 这是独立的第三处契约分裂。

**影响**：若历史数据或外部 JSON 用大写喂给 `ApprovalDecision`，
会在反序列化时抛 ValueError（不是静默错误，但会中断）。

---

## 7. 修复是否改变业务语义 / 是否存在安全风险

### 7.1 改变业务语义的风险

| 风险 | 评价 |
|---|---|
| 修复后 rollback/release/apply **能真正执行** | ✅ **这是修复目的**，非副作用。但意味着**这些路径第一次真的会被放行**——必须确认下游处理正确 |
| 合流 `Approval.decision` 与 `Release.state` | ❌ **禁止**。两者是不同实体的不同状态机 |
| 归一化方向反转（改写成大写） | ❌ **禁止**。会让全部存量数据失效 |

### 7.2 安全风险四问

**Q1：是否存在绕过审批的风险？**

当前**不存在**（因为恒定拒绝）。修复后需保证：
- 不能因为"归一化失败"而默认放行
- 必须 `if not approval: raise`（`_transition:360` 已有此保护）

**Q2：是否存在默认批准？**

当前无。修复后**必须保持** `_transition` 的硬门禁：
```python
if to_state in APPROVAL_GATES:
    if not approval:
        raise ArtifactError(...)          # ← 必须保留
    if approval.get("state") != "APPROVED":
        raise ArtifactError(...)
```

**Q3：是否存在错误放行？**

修复后，若 `is_approved()` 写成 `return True` 默认值，会灾难性放行。
**这必须由负向测试（T4/T5/T8）锁死。**

**Q4：是否会拒绝合法审批？**

**当前正是如此**（这是被修的 bug）。修复后应消除。

### 7.3 一个必须说清的安全判断

**当前 bug 的方向是 fail-closed（拒绝），不是 fail-open（放行）。**

验证链：
```
裸比较失败 → gov_approval = None
  ↓
apply_artifact(approval=None)
  ↓
_transition(to_state="APPLIED")
  ↓
if to_state in APPROVAL_GATES ("APPLIED","COMMITTED","RELEASED"):
    if not approval: raise ArtifactError   ← ★ 抛错，拒绝
```

**所以：这个 bug 让功能完全不可用，但没有造成"未审批就放行"。**

这是重要的定性差异 —— 紧急程度是"功能故障"，不是"安全漏洞"。

**但修复时必须小心不引入 fail-open**，因为一旦改错方向，
就从"完全不能用"变成"谁都能过"。

---

## 8. 最终结论

### 8.1 原始问题成立性

✅ **成立，且是确定性 100% 失效**，比报告描述更确凿。

### 8.2 问题清单（独立发现）

| ID | 位置 | 问题 | 严重度 |
|---|---|---|---|
| **AS-01** | `rollback_service.py:314` | 裸大写比较 → Rollback 门禁恒拒 | **高**（功能失效） |
| **AS-02** | `release_service.py:254` | 同上 → Release 门禁恒拒 | **高** |
| **AS-03** | `artifact_lifecycle.py:460` | 同上 → Artifact Apply 恒拒 | **高** |
| **AS-04** | `control_tower.py:130` | `== "PENDING"` → 待办统计恒 0 | 中（显示失真） |
| **AS-05** | `execution/types.py:285` | `ApprovalDecision` 无大小写容错 | 中（反序列化中断） |
| **AS-06** | `artifact_lifecycle.py:463` | `except Exception: approval=None` 静默吞错 | 中（掩盖故障） |
| **AS-07** | 全部 3 处门禁 | **零测试覆盖** | **高**（bug 存活根因） |

### 8.3 对 Codex 方案的期望

修复应满足 §4.2 的 7 条判据，核心是：
1. **三处全改**，不能只改一处
2. **归一化统一到一处**（建议复用/抽出 `gates._norm` 模式）
3. **不合并** `Approval.decision` 与 `Release.state` 两套状态机
4. **补正向 + 负向 + 边界测试**（§5.2 的 T1-T11）
5. **保持 fail-closed**

---

## 9. 未解决风险

| # | 风险 | 状态 |
|---|---|---|
| R1 | Codex 修复可能只覆盖部分门禁 | 待其提交后复核 |
| R2 | ~~`service.py:163` 的 `status` 比较未追踪来源~~ | ✅ **已确认 = AS-08**：`cli/main.py:2661` → `ApprovalGate.list(status=args.status)` 直接透传 |
| R3 | 历史数据是否曾以大写写入（迁移记录提到"84 条真实数据"） | **未知**，需查历史 |
| R4 | AS-06 的静默吞错会掩盖修复后的新故障 | 未修 |
| R5 | 修复后三处路径**第一次真的会执行**，下游未被真实验证过 | 需真实端到端测试 |
| R6 | `ApprovalDecision`（AS-05）是否属于本次修复范围 | 需 Codex 明确 |

### 特别提示 R3

`governance/store.py:30` 的注释提到：
> 「这样它那 84 条真实数据能无损迁过来」

如果那 84 条老数据的 `decision` 是**大写**，那么：
- 现在（裸大写比较）：**恰好能读到**（如果它们是大写）
- 修复后（统一小写归一）：**仍能读到**（归一化兼容大小写）

**但若修复改成"统一大写"，则新写入的小写数据会全部失效。**
这是选择归一化方向时最需要小心的地方。

---

## 10. 本轮边界声明

- ✅ 只创建本报告 1 个文件
- ✅ 只读检查，未修改任何代码/测试/配置/文档
- ✅ 未触碰 Codex 正在编辑的文件（其文件 mtime 未变，本轮也未写）
- ✅ 未访问生产 `~/.factory`
- ✅ 未运行有写入副作用的 CLI/API（只用隔离临时 root 做内存验证）
- ✅ 未执行 Git 写操作
- ✅ 用真实调用链核实，未以测试通过代替

**等待 Codex 完成修改后，再做一次只读差异复核。**
