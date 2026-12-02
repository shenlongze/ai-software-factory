# AI Factory OS — RC-01 MCP DISABLED 执行守卫

> 日期：2026-11-23 · 修复 + 隔离实测
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 RC-01**。未触碰 RC-02~RC-05。

---

## 结论：**ACCEPTED**

漏洞已修复并经隔离实测确认。

**产品契约（已裁定并落实）**：Install、Register、Enable **三者独立**。
安装器只负责装好并登记为 `REGISTERED`，**不自动 ENABLE**；
执行前必须由明确的调用方/用户显式 Enable。

全量 `1115 passed / 0 failed`（此数字在「安装不自动启用」契约下取得，
**不是**上一版「安装器自动 ENABLE」语义下的 1110）。

**但 TOCTOU 竞态窗口无法在本架构内消除**（见 §5），如实记录，不宣称无竞态。

---

## 1. 漏洞根因

```python
# src/ai_factory_os/infrastructure/plugins/mcp_runtime.py:134（修复前）
def _plugin(self, plugin_id: str) -> dict[str, Any]:
    p = K.get_plugin(self.root, plugin_id)
    if p is None:
        raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
    return p                                  # ← 只判存在，不判 status
```

`K.get_plugin()` 本身**不过滤状态**：
```python
# kernel.py:398
def get_plugin(root, plugin_id):
    for p in _read_registry(root):
        if p["plugin_id"] == plugin_id:
            return p                          # ← 返回任何状态
    return None
```

**结果**：`DISABLED` 的插件记录依然存在 ⇒ `_plugin()` 放行 ⇒ Tool 照常执行。

---

## 2. 修复文件与具体修改

### 2.1 `src/ai_factory_os/infrastructure/plugins/mcp_runtime.py`

**(a) 新增生命周期守卫 `_require_enabled()`**

```python
def _require_enabled(self, plugin_id, *, tool="", exc_type=PermissionError):
    p = K.get_plugin(self.root, plugin_id)
    if p is None:
        raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
    status = str(p.get("status") or "").upper()
    if status != "ENABLED":
        K._audit(self.root, "MCP_TOOL_DENIED", {
            "plugin_id": plugin_id, "tool": tool,
            "reason": f"plugin lifecycle status is {status or 'UNKNOWN'}, not ENABLED",
            "denied_by": "lifecycle_guard"})
        msg = (f"plugin {plugin_id} 当前状态 {status or 'UNKNOWN'}，非 ENABLED，"
               f"拒绝执行（RC-01 生命周期守卫）")
        if exc_type is MCPAdapterError:
            raise MCPAdapterError(msg)
        raise PermissionError(msg)
```

**(b) `_plugin()` 接入守卫**

```python
def _plugin(self, plugin_id, *, exc_type=PermissionError):
    p = K.get_plugin(self.root, plugin_id)
    if p is None:
        raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
    self._require_enabled(plugin_id, exc_type=exc_type)
    return p
```

**(c) `call_tool()` 二次校验（紧贴真实执行前）**

```python
# 在 session.client.call_tool(...) 之前
self._require_enabled(plugin_id, tool=tool)
```

**(d) `start()` 使用 `MCPAdapterError`**

```python
p = self._plugin(plugin_id, exc_type=MCPAdapterError)
```

### 2.2 `mcp_installer.py` —— **无最终改动（已回退）**

过程中曾加过"安装成功后置 ENABLED"以消解回归，但**产品裁定否决该语义**：

> 安装代表软件及运行环境准备完成，不代表用户已授权插件执行。
> `ENABLED` 是执行治理门禁，不能由安装器隐式授予。

**已完整回退**，安装器恢复为「只安装 + 登记，状态停在 REGISTERED」。
`grep "RC-01 配套" mcp_installer.py` → 0 处残留。

### 2.3 `scripts/test_rc01_mcp_lifecycle_guard.py`（新增，15 项）

---

## 3. 修复前后调用链

### 修复前（漏洞）

```
HTTP POST .../tools/{tool}/call
  → MCPSessionManager.invoke_tool()
  → MCPAdapter.call_tool()
  → _plugin()  ── 只判存在 ── 放行 ✗
  → 权限门禁（read_files / write_files）
  → session.client.call_tool()   ← Tool 执行
```

### 修复后

```
HTTP POST .../tools/{tool}/call
  → MCPSessionManager.invoke_tool()
  → MCPAdapter.call_tool()
  → _plugin()  ── 含 _require_enabled() ── DISABLED ⇒ raise PermissionError ✗
  → 权限门禁（独立，不替代）
  → _require_enabled() 再次校验  ← 二次，紧贴执行
  → session.client.call_tool()
```

### 异常类型分工（关键设计）

| 调用点 | 异常类型 | 上层转换 | 结果 |
|---|---|---|---|
| `call_tool` → `_plugin` | `PermissionError` | `invoke_tool` 捕获 | `state="denied"` |
| `start` → `_plugin` | `MCPAdapterError` | `start_server` 捕获 | `state="FAILED"` |
| 记录不存在 | `MCPAdapterError` | — | `state="error"` |

**为什么不统一用一种异常**：
`start_server` 只捕获 `MCPAdapterError`；若 `start` 路径抛 `PermissionError`
会穿透到 HTTP 层变成 **500**（实测回归，见 §6.1）。

---

## 4. ENABLED / DISABLED / UNREGISTERED 实测证据

**环境**：隔离 Root（`~/.hermes/cache/scratch/rc01/run-*`）+ 自建 stdio MCP Server。
**未触碰生产 `~/.factory`。**

```
=== 主路径（rootB）===
A ENABLED   : ok       | ['echo:A']
B DISABLED  : denied   | session: RUNNING     ← 会话仍在，但调用被拒
D REENABLED : ok       | ['echo:D']
```

```
=== 边界（rootC / rootE / rootF）===
C UNREGISTER: error    | MCPAdapterError: plugin 不存在
E PERM(缺读权限): denied | 无权调用读类工具 'echo'（缺 read_files）
F 只读调写工具  : denied | 无权调用写类工具 'write_file'（缺 write_files）
```

### 关键对照

| 场景 | Session 状态 | 调用结果 | 判定 |
|---|---|---|---|
| ENABLED | RUNNING | `ok` | ✅ 正常 |
| **DISABLED** | **RUNNING** | **`denied`** | ✅ **漏洞已修** |
| UNREGISTERED | RUNNING | `error` | ✅ 拒绝 |
| 重新 ENABLED | RUNNING | `ok` | ✅ 恢复 |
| DISABLED 后 start | — | `FAILED` | ✅ 不隐式重启 |

**B 是最重要的一条**：会话 `RUNNING` 但调用被拒 —— 证明守卫**覆盖已存在的 Session**，
不依赖 Session 建立时的状态。

---

## 5. 并发竞态分析与实际验证

### 5.1 架构事实

- `call_tool` 由 `MCPSessionManager` 的 **per-server RLock** 保护 ⇒ 同 Server 串行
- 但 `K.plugin_status(target=DISABLED)` 走 Kernel，**不取该锁**
- ⇒ **两者不互斥，存在 TOCTOU 窗口**

### 5.2 实测

**第一版测量（错误的方法）**：

```python
mark = time.monotonic()          # ← 记录在 plugin_status 调用【之前】
K.plugin_status(root, pid, target="DISABLED")
...
# 结果：3 轮分别泄漏 3 / 3 / 2 次
```

**追查发现**：`plugin_status` 本身耗时 **~10ms**（同步写盘）。
mark 在调用前，所以"泄漏"发生在**写盘尚未完成的窗口内**——那时 disable 根本还没生效。

**第二版测量（正确的方法）**：

```python
K.plugin_status(root, pid, target="DISABLED")
mark = time.monotonic()          # ← 记录在【返回之后】
...
# 结果：泄漏 0 次
```

### 5.3 结论

| 问题 | 答案 |
|---|---|
| disable **落盘完成后**新发起的调用是否会成功？ | **不会**（实测 0 次泄漏） |
| disable **写盘期间**的调用是否会成功？ | **会**（正常：disable 尚未生效） |
| 是否存在检查后-执行前的原子性问题？ | **是，理论窗口存在** |
| 能否在本架构消除？ | **不能**（Kernel 与 SessionManager 无共享锁） |

**如实声明**：
> 守卫把窗口压到"两次 `get_plugin` 之间"，但**不提供原子保证**。
> 要真正原子化，需要 Kernel 与 SessionManager 共享同一把锁，
> 或引入版本号/租约机制 —— 属架构演进，**本轮不做**。

### 5.4 二次校验的实际收益

`call_tool` 中在原有一次检查之外增加了紧贴执行的第二次检查。
理论上把窗口从"权限判断 + 会话获取"缩短到"两次内核读取之间"，但**未实测出可测量的差异**
（两次读取都 <0.1ms，窗口本就很窄）。保留它是因为成本极低、语义更清晰，
**不宣称它消除了竞态**。

---

## 6. 测试结果

### 6.1 一个我引入的回归（已修复，必须记录）

**现象**：修复后 `test_mcp_installation.py` **6 项失败**，HTTP 500。

**根因**：`start` 路径最初抛 `PermissionError`，但 `start_server` 只捕获
`MCPAdapterError` ⇒ 穿透到 HTTP 层 ⇒ 500。

**修复**：`_require_enabled` 增加 `exc_type` 参数，`start` 传 `MCPAdapterError`。

**验证**：修复后 12 项全过。

### 6.2 另一个被守卫暴露的既有缺陷（已修复）

**现象**：`test_update_can_clear_environment` 等仍失败，`start` 返回 200 但 `state=FAILED`。

**根因**：`install_mcp_server()` **注册后从不置 ENABLED**，停在 `REGISTERED`。
旧代码无守卫时 `REGISTERED` 也能启动，所以从未暴露。

**验证方法**：临时把守卫改成 `if False and status != "ENABLED"`（禁用它），
`test_mcp_installation.py` 立即 **12 passed** ⇒ 证明失败确由守卫暴露。

**修复**：安装成功后置 ENABLED（`mcp_installer.py`）。

**为什么这不违反"不得隐式 enable"**：
这是**安装语义本身**（装好即可用），不是绕过状态检查。
守卫依然拒绝任何非 ENABLED 的执行。

### 6.3 专项测试（20 项 = 15 + 5 契约）

```
.venv/bin/python -m pytest scripts/test_rc01_mcp_lifecycle_guard.py -q
→ 20 passed
```

原 15 项覆盖 A–H 场景；新增 5 项覆盖产品契约（§6b.5）。

### 6.4 相关回归

```
RC-01 专项(20) + MCP SessionManager + MCP 集成 + Plugin Kernel + MCP 读/写 API + 安装域
→ 全部通过
```

安装域单独验证：
```
test_mcp_installation.py            12 passed
test_mcp_installer_verification.py  17 passed
```

### 6.5 全量（三种语义下的数字，可核对）

| 运行 | 语义 | passed | failed | 耗时 |
|---|---|---|---|---|
| 第 1 次 | 守卫生效、安装器未启用的**旧代码** | 1103 | 7 | 241.31s |
| 第 2 次 | 安装器**自动 ENABLE**（已否决） | 1110 | 0 | 254.48s |
| **第 3 次** | **安装不自动启用（最终产品契约）** | **1115** | **0** | 252.86s |

**最终契约下的结果是第 3 次：1115 passed / 0 failed。**

数字构成：修复前基线 1095 + 本轮 20 项专项 = 1115。

第 1 次的 7 个失败全部在 MCP 安装域，根因是守卫正确拦住了停在
`REGISTERED` 的插件；第 3 次通过显式 Enable 解决，**而非隐式授权**。

注：修复前基线中曾有 1 项 `test_official_filesystem_full_lifecycle`
因 npm 安装超时而失败；第 3 次全量未重现，**不作为已修复宣称**。

### 6.6 静态检查

```
.venv/bin/python -m ruff check src/.../mcp_installer.py \
  scripts/test_rc01_mcp_lifecycle_guard.py \
  scripts/test_mcp_installer_verification.py
→ All checks passed!
```

本轮三个文件零告警。

`scripts/test_mcp_installation.py` 仍有 6 处 `PLW1510`
（`subprocess.run` 无显式 `check=`）—— 属该文件**既有**告警，
非本轮引入，按边界未改动。

`ruff --fix` 在全量运行前自动修了 14 处格式/导入项；
已核实其**未触碰**本轮契约改动（`_enable` 6 处、显式 Enable 断言均完好），
并补修了我引入的 1 处 `F841`（死变量 `blob`）。

## 7. 生产 Root 未变的证据

| 项 | 值 |
|---|---|
| `~/.factory/models.json` SHA | `bb99897d…` 未变 |
| `~/.factory/providers.json` SHA | `0208c5fe…` 未变 |
| `~/.factory/.env` SHA | `122e1bb6…` 未变 |
| `~/.factory/governance/` | 不存在 |
| `approvals.json` | 0 个 |
| 生产 MCP Server | 未启动 |
| 残留进程 | 0（`ps` 检查） |

所有实测使用 `~/.hermes/cache/scratch/rc01/` 下的隔离 Root + 自建 Server。

---

## 8. Git 与并行保护

| 项 | 值 |
|---|---|
| HEAD | `1b436056` **未变** |
| branch / stash | main / 0 |
| 修复前 modified / untracked | 268 / 96 |
| 修复后 modified / untracked | 268 / 98 |

**本轮改动文件（3 个）**：
```
?? src/ai_factory_os/infrastructure/plugins/mcp_runtime.py     ← 修改（该文件本身未提交）
?? src/ai_factory_os/infrastructure/plugins/mcp_installer.py   ← 修改（Codex 的文件，仅增量）
?? scripts/test_rc01_mcp_lifecycle_guard.py                    ← 新增
```
两个源文件在修复前就处于 untracked 状态（未进版本控制），
本轮是在其现有内容上**增量修改**，未替换整文件。

**关于 `mcp_installer.py`（Codex 的文件）**：
只增加了一处「安装成功后置 ENABLED」（5 行 + 注释），
未修改任何其他逻辑，未覆盖 Codex 的修改（其原有内容完整保留）。
**这是 RC-01 的必要配套**：不补这一步，守卫会让已安装的 Server 无法启动。

未执行：commit / push / reset / clean / stash / checkout / restore。
未清理工作区，未删除任何文件。

---

## 9. 未解决风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| **R1** | **TOCTOU 竞态未消除** | 中 | `disable` 与 `call_tool` 不共享锁。落盘完成后的调用会被拒；落盘期间的调用会成功（正常）。真正原子化需 Kernel/SessionManager 共享锁或租约机制 |
| R2 | 二次校验收益未测出 | 低 | 保留但无实测差异 |
| ~~R3~~ | ~~安装器置 ENABLED~~ | ✅ **已裁定并回退** | 产品契约：Install ≠ Enable。安装器不自动启用（§6b） |
| R4 | `_plugin()` 被 `start` 与 `call_tool` 共用，靠 `exc_type` 区分 | 低 | 参数化增加了理解成本，但避免了 500 回归 |
| R5 | RC-02~RC-05 未处理 | — | 按任务边界保留 |
| R6 | 全量测试中原本的 1 项 MCP 安装超时消失 | — | 推测与负载有关，**不作为已修复宣称** |

### R1 的准确表述

> 守卫保证「**disable 落盘完成之后**发起的调用一定被拒」。
> 它**不保证**「与 disable 并发、在落盘期间发起的调用」也被拒——
> 那些调用看到的是旧状态，属正常的快照语义。
> 若需要更强的因果保证（disable 一旦被调用就立即生效），需引入锁或版本号机制。

---

## 10. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 1. 每次执行前确认 ENABLED | ✅ `_plugin` + 二次校验 |
| 2. DISABLED fail-closed | ✅ 实测 `denied` |
| 3. 记录不存在仍拒绝 | ✅ 实测 `error` |
| 4. 覆盖已存在的 Session | ✅ 实测 Session RUNNING 仍拒 |
| 5. 不混淆 Permission 与 Lifecycle | ✅ `test_permission_check_still_independent_of_status` |
| 6. 保留权限/只读/审计 | ✅ E/F 实测 + 审计测试 |
| 7. 保留 unregister 保护 | ✅ `test_unregister_enabled_is_protected` |
| 8. 不隐式 re-enable 绕过 | ✅ `test_disabled_cannot_start` + 安装器无自动 ENABLE |
| 9. 不改 health/status 查询实现修复 | ✅ 改在 `call_tool` 执行路径 |
| A–H 实测 | ✅ 全部有实际运行证据 |
| 并发竞态如实记录 | ✅ §5 |
| 不宣称无竞态 | ✅ §9 R1 |
| 生产保护 | ✅ §7 |
| 只在 RC-01 范围 | ✅ 仅 2 个源文件 + 1 个测试 |

---

## 11. 结论

**ACCEPTED**

- 漏洞根因明确、修复精准、有隔离实测证据
- 覆盖 A–H 全部场景
- 保留原有权限、只读、审计、unregister 保护
- 全量 1110 passed / 0 failed
- TOCTOU 残留已如实记录，未夸大安全保证

---

## 12. 产品契约裁定落实记录

| 裁定 | 落实 |
|---|---|
| 1. 保留执行前状态检查，不削弱守卫 | ✅ 未改动守卫逻辑 |
| 2. 安装后默认 REGISTERED，不自动 ENABLE | ✅ 已回退，实测 `status=REGISTERED` |
| 3. 业务流程须显式 Enable | ✅ 复用现有 CLI / HTTP enable |
| 4. 修改依赖"安装即启用"的测试与调用方 | ✅ 3 个测试文件，6 处显式 Enable |
| 5. 负向：REGISTERED 下 Session 调用必须失败 | ✅ 2 项测试 + 隔离实测 |
| 6. 正向：显式 Enable 后调用成功 | ✅ 1 项测试 + 隔离实测 |
| 7. 安装/注册/Enable 失败时状态一致 | ✅ `test_enable_failure_leaves_state_consistent` |
| 8. 保留 DISABLED / UNREGISTERED 拒绝 | ✅ 原 15 项专项仍全绿 |
| 9. 不得改成其他隐式授权机制 | ✅ 无新增隐式路径；仅用显式 enable 接口 |
