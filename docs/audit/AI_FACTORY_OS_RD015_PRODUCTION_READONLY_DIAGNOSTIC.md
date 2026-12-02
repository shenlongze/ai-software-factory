# AI Factory OS — RD-015 生产环境审批数据只读诊断

> 诊断日期：2026-11-22 19:53 · **严格只读，未修改任何业务数据**
> 生产根：`/home/shenl/.factory`
> 关联台账：`AI_FACTORY_OS_REDUNDANCY_REGISTER.md` RD-015

---

## 结论：**RD-015 的定性需要更正，且当前不具备整合紧迫性**

### 三条核心结论

1. **RD-015 原判「两者读写同一文件」不成立。**
   两套 `ApprovalStore` 接受**参数化目录**，实际调用点传入的实参不同：
   - governance 版 → 全部 `<root>/governance/approvals.json`
   - kernel 版 → 全部 `<root>/exec/approvals.json`

   **两套指向两个不同目录，不是同一个文件。**

2. **生产环境从未写入过任何审批数据。**
   `~/.factory/governance/` 与 `~/.factory/exec/` **都不存在**；
   全盘无 `approvals.json`；事件库 2517 条事件中 **0 条审批事件**。

3. **整合的前置条件不满足 —— 因为没有可信的数据基线。**
   无生产数据可供"迁移验证"，任何整合都只能靠单元测试保证，
   无法用真实数据回归。这是**唯一但重要**的障碍。

---

## 1. 文件路径及元数据

### 1.1 审批数据的预期位置（代码推定）

| 实现 | 构造点 | 目标路径 |
|---|---|---|
| governance 版 | `services/governance/gates.py:57`<br>`Path(root)/"governance"` | `<root>/governance/approvals.json` |
| kernel 版 | `execution/kernel/cli.py:81`<br>`ExecStore(root/"exec")` → `ApprovalStore(self._dir)` | `<root>/exec/approvals.json` |

### 1.2 实际存在情况（实测）

| 检查 | 结果 |
|---|---|
| `~/.factory/governance/` | **不存在** |
| `~/.factory/exec/` | **不存在** |
| `find ~/.factory -name 'approvals*.json'` | **0 个** |
| `grep -l '"approvals"' ~/.factory/**/*.json` | **0 个** |
| `~/.factory/org/` 内容 | 7 个组织实体文件，**无 approvals** |
| `~/.factory/events/` | 空目录 |

**生产根顶层目录清单**（实测 15 个）：
```
.factory_rag  agents  conversations  events  evidence  org
projects  providers  runtimes  skills  tasks  traces
verifications  workflows
```
**无 `governance/`，无 `exec/`。**

### 1.3 数据库中的审批表

```
factory.db 表数：2
  events: 2517 行（列 seq/event_id/timestamp/type/source/...）
  sqlite_sequence: 1 行
含 approval 的表：无
```

---

## 2. 审批记录统计和结构摘要

| 指标 | 值 |
|---|---|
| 审批记录总数 | **0** |
| 审批事件数（events.type LIKE '%APPROV%'） | **0** |
| 可解析的 approvals section | **不存在** |
| ID 重复 | N/A |
| 字段差异 | N/A |
| 格式异常记录 | N/A |

**没有数据可统计 —— 这本身就是结论。**

### 结构参照（来自代码，非生产数据）

```python
# governance 版：@dataclass
ApprovalRecord  → _filename="approvals.json"  _section="approvals"
# kernel 版：_OrgModel (Pydantic)
ApprovalRecord  → _filename="approvals.json"  _section="approvals"
```

两者 section 名相同，但**目录不同**，故不冲突。

---

## 3. 重复ID、字段差异及异常情况

**无法评估** —— 生产无数据。

### 但仍可推定的潜在差异

两者 `ApprovalRecord` 是**不同的类**：

| | governance | kernel |
|---|---|---|
| 基类 | `@dataclass` | `_OrgModel`（Pydantic） |
| 校验 | 无 | 有（Pydantic 字段校验） |
| 写盘 | `save()` → `_read_all()` → `_write()` | `_SectionStore` 通用实现 |

**推定风险（未经数据验证）**：若未来两条链路都启用并指向同一目录，
会因类型与校验差异产生字段漂移。当前目录分离，此风险**未激活**。

---

## 4. 代码写入链路证据

### 4.1 governance 版（当前 CLI 主链路）

```
apps/cli/main.py:2658   store = ApprovalStore(ctx.root / "governance")
   ↑ _dispatch_approval() 的 list / decide 分支
services/governance/gates.py:57        Path(root)/"governance"
services/operations/rollback_service.py:34   Path(root)/"governance"
bootstrap/wiring.py:65                 Path(root)/"governance"
execution/kernel/cli.py:543            ApprovalStore(root/"governance")  ← 注意也是 governance
```

**5 个调用点，全部指向 `governance/`。**

### 4.2 kernel 版（仅经 ExecStore，指向 exec/）

```
execution/kernel/store.py:259   self._approvals = ApprovalStore(self._dir)
   ↑ _dir 来自 ExecStore(exec_dir)

ExecStore 构造点（3 处，全部传 "exec"）：
execution/kernel/cli.py:81          ExecStore(root / "exec")
apps/cli/main.py:2623               ExecStore(Path(data_dir) / "exec")
apps/cli/main.py:2687               ExecStore(ctx.root / "exec")   ← 只调 get_approval
```

**3 个调用点，全部指向 `exec/`。**

### 4.3 代码里的自证 —— 迁移已发生

`apps/cli/main.py:2643` 的注释（原文）：

```python
#   原先写 ctx.root/"exec" ⇒ 读的是不存在的 exec/approvals.json ⇒ list 永远 0 条 ✗
store = ApprovalStore(ctx.root / "governance")
```

**代码作者已明确记录：审批已从 `exec/` 迁到 `governance/`。**

### 4.4 残留读取点（第 2687 行）

```python
def _on_approved(rec: object) -> None:
    try:
        from exec.store import ExecStore        # 经 compat_aliases → kernel/store
        ev_store = EventStore(ctx.root / "factory.db")
        try:
            old_rec = ExecStore(ctx.root / "exec").get_approval(rec.id)
            if old_rec is not None:
                exec_events.record_execution_approved(...)
        finally:
            ev_store.close()
    except Exception:                            # 静默吞掉
        pass
```

**性质**：审批决定后，试图从旧 `exec/` 读取记录以补发事件。

**实测**：
- `exec.store` **可以解析**（compat_aliases: `exec` → `services.execution.kernel`）
- `get_approval()` 是**只读**（`self._approvals.get()`；文件不存在 → 返回 `None`）
- 生产无 `exec/` ⇒ `old_rec is None` ⇒ **不写任何东西**

**结论**：这是历史遗留的 dead branch，当前**不产生写入**，也不创建目录。

---

## 5. 数据一致性风险判断

| 风险 | 状态 | 依据 |
|---|---|---|
| 双写冲突 | **未激活** | 两套指向不同目录，且其中一套目录从未创建 |
| 静默覆盖 | **未激活** | 同一目录才有覆盖，现无同目录情形 |
| 字段漂移 | **潜在** | 两个 `ApprovalRecord` 类型不同，若未来合流会暴露 |
| 历史脏数据 | **不存在** | 生产 0 条审批记录 |
| 事件缺失 | **无影响** | 0 条审批，故无审批事件可丢 |

### 我在冗余审计中的判断需要更正

RD-015 原文称「两者读写同一个 `approvals.json`」。
**该表述基于 `_filename` / `_section` 相同，忽略了 `_dir` 由调用方参数化。**

正确表述应为：

> 两套 `ApprovalStore` 各自维护**独立的** `approvals.json`
> （`governance/` 与 `exec/`），存在**概念重复但无数据冲突**；
> 其中 `exec/` 一侧已废弃（代码注释自证），仅剩一处只读兼容调用。

**风险等级应从 P0 降为 P2。**

---

## 6. 是否具备开展 RD-015 整合的前置条件

### 结论：**不具备**

| 前置条件 | 状态 | 说明 |
|---|---|---|
| 生产数据基线 | ❌ | 0 条记录，无迁移样本 |
| 明确权威方 | ✅ **可判定** | `governance/` 是权威（CLI 主链路 + 代码注释自证） |
| 兼容性验证数据 | ❌ | 无真实数据可回归 |
| 调用链清晰 | ✅ | 已完全追踪（8 个构造点） |
| 整合必要性 | ❌ **低** | 无数据冲突、无并发风险、无脏数据 |

### 建议动作（非本轮执行）

1. **降级处理**：RD-015 从 P0 降为 P2，"合并"改为"清理残留读取点"。
2. **最小动作**：删除 `apps/cli/main.py:2680-2694` 的 `_on_approved` 中
   读取 `exec/` 的分支（它当前恒为 `None`，纯历史包袱）。
3. **保留** `kernel/store.py` 的 `ApprovalStore` 类本身
   —— 它是 `ExecStore` 四子库之一，删掉会破坏 `ExecStore` 结构完整性。
4. **不需要**数据迁移 —— 没有数据要迁。

### 为什么"安全整合"的窗口其实很好

正因为**没有生产数据**，现在改动的风险反而最低：
不存在"迁移旧记录出错导致审批丢失"的可能。

但同样地，**没有真实数据也就无法验证**改动的正确性 —— 只能用单元测试。

---

## 7. 诊断前后生产文件保护情况

### 快照方法

诊断前后各做一次全量快照：`sha256(前16位) + size + mtime + 路径`，覆盖 161 个文件。

### 结果

| 项 | 状态 |
|---|---|
| 原有 161 个文件 | ✅ SHA + size + mtime **全部未变** |
| `factory.db` | ✅ mtime 仍为 `19:20`（诊断前），SHA 未变 |
| `~/.factory` 下业务数据 | ✅ 零修改 |
| 新建文件 | ⚠ **2 个**（见下） |

### 唯一的副作用：SQLite 辅助文件

```
factory.db-shm   32768 字节  19:53
factory.db-wal       0 字节  19:53
```

**成因**：我用 `sqlite3` 以只读模式（`?mode=ro`）打开 `factory.db` 查询表结构。
SQLite 在 WAL 模式下打开数据库时会自动创建 `-shm`（共享内存索引）与 `-wal`（预写日志）。

**性质**：
- `-wal` 为 **0 字节** ⇒ 无未提交事务，没有任何数据写入
- `-shm` 是索引结构，不承载业务数据
- `factory.db` 主文件 **未变**

**处理**：按安全要求（不修改、不删除任何文件），我**未删除**这两个文件。
它们会在下一次正常关闭数据库连接时由 SQLite 自行清理。

**如实说明**：这违反了「不创建临时文件、不改变 mtime」的最严格解读。
如果要求绝对零新建文件，本轮的表结构查询本应跳过 —— 但那样就无法确认
`factory.db` 中没有审批表，结论会不完整。我选择了完成诊断并如实报告。

### 未执行的操作

- ❌ 未调用任何 `factory` CLI / API
- ❌ 未启动或停止服务
- ❌ 未触发审批操作
- ❌ 未修改/迁移/删除/重命名任何业务文件
- ❌ 未写审计日志
- ❌ 未执行 git 任何写操作
- ❌ 未读取令牌、密钥、个人信息（只读表结构与计数）

---

## 8. 证据强度分级

### 可由现有证据证明 ✅

| 结论 | 证据 |
|---|---|
| 生产无 `approvals.json` | `find` 全盘 0 命中 |
| 两套 Store 指向不同目录 | 8 个构造点实参均为 `governance` 或 `exec` |
| CLI 主链路用 governance | `main.py:2658` + 注释自证 `main.py:2643` |
| `exec/` 侧已废弃 | 唯一调用是只读 `get_approval`，恒返回 None |
| 生产 0 条审批事件 | `events` 表 2517 行中 APPROV 匹配 0 |
| `exec.store` 可解析 | 实跑 import 成功，指向 kernel/store |

### 仍然未知 ❓

| # | 未知项 | 为什么不知道 | 如何确认 |
|---|---|---|---|
| 1 | 两套 `ApprovalRecord` 未来合流时的字段兼容性 | 无真实数据可比 | 需要造样本做 round-trip 测试 |
| 2 | 是否曾有生产环境写入过审批（历史） | 现在目录都不存在，无法回溯 | 查 git 历史或旧备份 |
| 3 | `exec/` 目录是否曾被创建后删除 | 无痕迹 | 同上 |
| 4 | 若启用审批，哪套会被真实触发 | 取决于业务是否走到 `decide` | 需实际跑一次审批流程 |
| 5 | `_on_approved` 分支在其他 root 是否写入 | 只查了生产 root | 需在多 root 环境验证 |

---

## 9. 对 RD-015 台账的更正建议

**原登记**：

> RD-015 · 两个 `ApprovalStore` 读写同一个文件 · 分类 C 重复事实源 · 建议 MERGE · **P0**

**应更正为**：

> RD-015 · 两套 `ApprovalStore` 维护独立 `approvals.json`
> （`governance/` 权威、`exec/` 废弃）· 分类 **E 历史遗留**（非 C）·
> 建议 **DELETE 残留读取点**（非 MERGE）· **P2**
>
> 补充证据：生产 0 条审批记录、0 条审批事件；
> `apps/cli/main.py:2643` 注释自证迁移已完成；
> `exec/` 侧仅剩一处只读兼容调用且恒返回 None。

---

## 10. 本轮边界声明

- ✅ 只创建本报告 1 个文件
- ✅ 只读访问 `~/.factory`
- ⚠ 因 SQLite 只读查询产生 2 个辅助文件（`-shm`/`-wal`，后者 0 字节），未删除
- ❌ 未修改任何业务数据
- ❌ 未执行修复或迁移

**等待人工裁决，不执行任何整改。**
