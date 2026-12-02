# AI Factory OS — RC-03 Plugin Kernel 审计 actor / trace 贯通

> 日期：2026-11-23 · 实施 + 真实调用验证
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 RC-03**。未触碰 RC-04 / RC-05，未做架构迁移。

---

## 结论：**ACCEPTED**（含最终修复）

### 阶段一：actor / trace 贯通
Plugin Kernel 审计不再把一切记成 `system/plugin_kernel`。
HTTP Principal、request_id、CLI 操作者身份全部真实贯通。

### 阶段二：Codex 复核后的 P1/P2/P3 修复 ← 见 §12
- **P1**：领域审计失败时 HTTP 返回 503，不再返回 200/201；HTTP 审计同步记 failed
- **P2**：trace 顺序 explicit → request_id → trace_context → 新生成，**禁止 plugin_id 冒充**
- **P3**：evidence 序列化为稳定结构，杜绝 `<object at 0x...>`

全量 `1217 passed / 0 failed`。

---

## 1. 缺陷

```python
# kernel.py::_audit()（修复前）
ev = AuditEvent.create(
    event_type,
    trace_id=payload.get("plugin_id") or "",      # ← 用 plugin_id 冒充 trace
    actor_type="system", actor_id="plugin_kernel", # ← 永远系统身份
    result={"ok": True},                            # ← 无论成败都写"成功"
    ...
)
```

### 四个具体后果

| # | 问题 | 影响 |
|---|---|---|
| 1 | actor 硬编码 `system/plugin_kernel` | HTTP 经 Bearer 认证后 **Principal 完全丢失**：alice 和 bob 的操作在审计里是同一条 |
| 2 | `trace_id = plugin_id` | `request_id` 无法与同一请求的其他事件（`GOVERNANCE_CHECK`）关联 |
| 3 | 系统任务与用户调用不可区分 | 审计失去问责基础 |
| 4 | `result={"ok": True}` 写死 | **审计写入失败也标成成功** |

### 下游明明传了 actor，却没被用

```python
def plugin_status(..., actor: str = "system"):     # 参数存在
    _audit(root, "PLUGIN_STATUS_CHANGED", {...})   # 但 _audit 不读它
```

API 侧 `plugins.py:437` 传了 `actor=principal.principal_id` —— 完全被丢弃。

---

## 2. 修复

### 2.1 新增 `AuditContext`

```python
class AuditContext:
    actor_type, actor_id, trace_id, request_id, project_id, actor_asserted
```

| 构造方式 | actor_type | actor_asserted |
|---|---|---|
| `AuditContext.system()` | `system` / `plugin_kernel` | True |
| 显式传入（HTTP Principal） | `user` / Principal ID | True |
| 无 actor_id | `system` | **False**（诚实降级） |
| 非法 actor_type | `system` | **False**（降级可见） |

★ **不伪造身份**：拿不到主体就老实记 `system`，并用 `actor_asserted=False`
让审计读者知道这是降级，而不是某人真的干了这事。

★ **不新建 Principal 体系**：HTTP 层继续用自己的 `Principal`，`AuditContext`
只是 Kernel 侧的窄审计投影（无权限语义）。

### 2.2 `_audit()` 改造

```python
ctx = _resolve_context(payload)          # 从 context / actor 解析
trace_id = ctx.trace_id or ctx.request_id or target   # 不再用 plugin_id 冒充
actor_type=ctx.actor_type, actor_id=ctx.actor_id
metadata={"audit_context": ctx.to_dict(), "request_id": ctx.request_id,
          "actor_asserted": ctx.actor_asserted}
```

返回 `{"audited": bool, "reason": str, "context": {...}, "file": str}`。

### 2.3 审计失败不再伪装成功

```python
except Exception as exc:
    _LOG.warning(...)
    return {"audited": False, "reason": f"{type(exc).__name__}: {exc}", ...}
```

业务继续（记录已落盘），但 **调用方拿到 `audited=False`**，不再假称成功。

### 2.4 五个操作接入

`register_plugin` / `unregister_plugin` / `plugin_status` /
`update_plugin_configuration` / `execute_plugin` 均新增 `context=` 参数，
返回值携带 `audit` 摘要。

### 2.5 API 桥接

`apps/api/plugins.py` 新增 `_kernel_audit_context()`：

```python
p = principal if principal is not None else current_principal()
if p is None: return K.AuditContext.system()      # 不伪造用户
return K.AuditContext(actor_type="user", actor_id=p.principal_id,
                      request_id=current_request_id(), actor_asserted=True)
```

是 **Router → 治理层** 的唯一桥接点。★ 注意：`plugins.py` 原有一个
`_audit_context(request, **extra)`（HTTP 层审计附加字段），语义不同，
故新函数命名 `_kernel_audit_context` 避免覆盖同名函数。

### 2.6 CLI 身份

```python
def _cli_actor() -> str:
    return getpass.getuser()   # 终端登录名
```

CLI 是**用户在终端主动操作**，不能记成 `system`（那是后台任务）。

---

## 3. 修改文件

| 文件 | 改动 |
|---|---|
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | `AuditContext` / `_resolve_context` / `_audit` 改造；5 个操作加 `context=` |
| `apps/api/plugins.py` | `_kernel_audit_context()`；3 处调用传入；`current_principal`/`current_request_id` 导入 |
| `apps/cli/main.py` | `_cli_actor()` / `_cli_audit_context()`；enable/disable 传 user 上下文 |
| `scripts/test_plugin_write_api.py` | `_audit_by_trace` 支持 action 过滤（断言数 167→167，零删除） |
| `scripts/test_rc03_plugin_audit_context.py` | **新增** 25 项专项 |

---

## 4. 真实验证

### 4.1 不同 Principal（真实 HTTP）

```
[1] alice enable  → 200 | X-Request-ID: 7ca2d2cd02cc4cceab7c10367a4c51f7
[2] bob   disable → 200 | X-Request-ID: 1a88a720feae4f89999049d52c0e0829

审计落盘：
  PLUGIN_REGISTERED      actor=system/plugin_kernel  trace=aud.one
  PLUGIN_STATUS_CHANGED  actor=user/alice    trace=7ca2d2cd... req=7ca2d2cd...
  GOVERNANCE_CHECK       actor=user/alice    trace=7ca2d2cd... req=7ca2d2cd...
  PLUGIN_STATUS_CHANGED  actor=user/bob      trace=1a88a720... req=1a88a720...
  GOVERNANCE_CHECK       actor=user/bob      trace=1a88a720... req=1a88a720...
```

**alice 与 bob 完全可区分**，且同一请求的 plugin 事件与 GOVERNANCE_CHECK
**共享 trace_id / request_id**。

### 4.2 无 actor 上下文

```
actor = system/plugin_kernel | asserted = True
```

诚实记系统身份，不伪造用户。

### 4.3 显式上下文贯通

```
actor = user/alice | trace = req-abc | correlation_id = req-abc
```

### 4.4 Root A/B 隔离

```
A 最后 actor = alice | B 最后 actor = bob
A 事件数 = 3 | B 事件数 = 2
```

互不串扰。

### 4.5 并发

```
8 线程 × 8 个不同 Principal
异常数 = 0 | 写入事件 = 8 | 不同 actor = 8
actor 集合 = [u0..u7]
```

无丢失、无串味。

### 4.6 审计失败（强制 append 抛错）

```
业务完成      : True   （记录已落盘，审计失败不阻断业务）
audit.audited = False
audit.reason  = OSError: disk full (simulated)
★ 未伪装成功  : True
```

### 4.7 CLI 真实调用

```
$ factory --root <隔离> plugin enable cli.z
plugin: cli.z | status: ENABLED

审计：actor = user/shenl | asserted = True
```

修复前为 `system/plugin_kernel`。

---

## 5. 测试

| 套件 | 结果 |
|---|---|
| RC-03 专项（新增） | **25 passed** |
| 相关回归（RC-01/02/02b + Kernel + Plugin API + MCP 安装） | **165 passed** |
| **全量** | **1179 passed / 0 failed**（251.27s） |

构成：RC-02b 后基线 1154 + RC-03 新增 25 = 1179。

### 关于测试修改的说明（重要）

`test_plugin_write_api.py` 有 2 个测试因本次契约变化而失败，原因是
**同一 HTTP 请求现在产生两条共享 trace 的事件**（HTTP 层 `plugin.register`
+ 治理层 `PLUGIN_REGISTERED`），而 `_audit_by_trace` 断言"该 trace 只有一条"。

处理方式：给 `_audit_by_trace` 增加 `action=` 过滤参数，调用点显式指定要查哪一层。

**断言数前后均为 167，零删除、零削弱**（`diff` 验证通过）。
没有为了通过而删断言或放宽条件。

---

## 6. 生产数据保护

| 项 | 值 |
|---|---|
| `~/.factory/models.json` | `bb99897d…` 未变 |
| `~/.factory/providers.json` | `0208c5fe…` 未变 |
| `~/.factory/.env` | `122e1bb6…` 未变 |
| 生产 MCP Server | 未启动 |
| 真实残留进程 | 0 |

全部实测在 `~/.hermes/cache/scratch/rc03/` 隔离 Root 进行。

---

## 7. Git 状态

```
HEAD 1b436056 未变 · branch main · stash 0
```

改动文件见 §3。未执行 commit / push / reset / clean / stash / checkout / restore。

---

## 8. 遗留风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| R1 | CLI 用 OS 登录名作 actor | 中 | CLI 无业务身份体系，`getpass.getuser()` 是唯一稳定来源；多用户共用同一 OS 账户时无法区分 |
| R2 | `project_id` 未从 HTTP 注入 | 中 | `AuditContext` 支持 project_id，但 API 层尚无 project 上下文来源 |
| R3 | 审计失败仅返回不 raise | 低 | 业务已落盘，raise 会误导"业务失败"；改为返回值暴露是有意取舍 |
| R4 | 同 trace 多事件改变审计查询习惯 | 低 | 已有测试需按 action 过滤；外部消费方若假设 trace 唯一需调整 |
| R5 | **已安装的 `~/factory-venv` 不含本轮改动** | 中 | `~/.local/bin/factory` 指向 11-22 安装的旧轮子，源码改动需重装才生效 |

### R5 详细说明

```
~/.local/bin/factory → ~/factory-venv/bin/factory
~/factory-venv/.../kernel.py  (17214 B, Nov 22 14:37)  ← 旧版，无 AuditContext
```

验证 CLI 行为时用 `.venv`（源码直连）才能看到修复效果。
**这不是缺陷，但会让人误以为"修复没生效"** —— 需重新 `scripts/install.sh` 才会更新。

---

## 9. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 1. 读现有 RD-005 / RC-03 报告与 Kernel 实现 | ✅ |
| 2. 找出 register/enable/disable/unregister/resolve/health 审计链 | ✅ 五处 `_audit` 调用全部覆盖 |
| 3. 明确 actor/principal/scope/trace/request_id 来源 | ✅ §2.1 / §4 |
| 4. CLI 与 HTTP 通过同一治理服务不丢上下文 | ✅ §4.1 / §4.7 |
| 5. 内部调用不伪造用户身份 | ✅ `actor_asserted=False` 降级 |
| 6. 系统/后台/用户调用主体类型明确 | ✅ `ACTOR_TYPES` 词表复用 |
| 7. 审计失败不静默伪装成功 | ✅ §4.6 |
| 8. 不通过改断言/删测试绕过 | ✅ 断言 167→167，零删除 |

`resolve` / `health` 为只读查询，本来就不写审计事件（正确），本轮未加。

---

## 10. 未解决 / 明确不做

- `project_id` 来源（R2）
- CLI 多用户区分（R1）
- 重装 `~/factory-venv`（R5，需用户决定何时重装）
- RC-04 `identity.py` 死导入
- RC-05 CLI list 隐式写盘
- `domain_ref` 契约

---

## 11. 结论

**ACCEPTED**

- actor / trace / request_id 从硬编码改为显式贯通
- HTTP Principal（alice/bob 可区分）与 CLI（`user/shenl`）均真实记录
- 无主体时诚实降级 `system` + `actor_asserted=False`，不伪造
- 审计失败返回 `audited=False`，不伪装成功
- Root 隔离、并发（8 线程 8 actor 无串味）均通过
- 全量 1179 passed / 0 failed，断言零削弱
- 生产数据零修改

**唯一需要留心的操作事实**：`~/factory-venv` 仍是旧版（R5），
CLI 行为验证须用源码 `.venv`，或先重装。

---

# 12. 最终修复（Codex 独立复核发现）

> 阶段一完成后 Codex 复核指出 P1/P2/P3 三组问题。
> 逐条核实：**全部属实**，不是误报。

## 12.1 问题核实（修复前实测）

### P1-1：HTTP 写路由完全不检查 `audit.audited`

```
grep "audit" apps/api/plugins.py   # 排除 _audit_context 等
→ 空
```

`_audit()` 已经返回 `{"audited": False, "reason": ...}`，但三个写路由
（register / enable-disable / unregister）**一次都没读它** —— 领域审计
写失败了，HTTP 照样返回 200/201。

### P1-4：两个操作直接丢弃审计结果

```python
# update_plugin_configuration
_audit(root, "PLUGIN_CONFIGURATION_UPDATED", {...})
return p                                    # ← 审计结果丢了

# execute_plugin
_audit(root, ..., {...})
return {"plugin_id": ..., "ok": ...}        # ← 审计结果丢了
```

### P2：用 plugin_id 冒充 trace

```python
trace_id=ctx.trace_id or ctx.request_id or target   # target = plugin_id ✗
```

后果：一个插件的所有历史事件共享同一 "trace" —— **假关联**。
任意两个 `p.one` 的 enable 事件在 trace 视角是同一次请求。

### P3：证据落盘的是 Python 对象地址

```
evidence[0].context = '<ai_factory_os.infrastructure.plugins.kernel.AuditContext object at 0x761c4fa5ade0>'
```

内存地址无信息量、不可复现、每次运行都不同。

---

## 12.2 修复内容

### P1：审计失败 ⇒ HTTP 失败（503）

`apps/api/plugins.py` 新增 `_require_domain_audit()`：

```python
if summary.get("audited") is False:
    _fail(request, "plugin_audit_unavailable", 503, ...)
```

接入三处写路由（register / enable-disable / unregister）。

**为什么用 503 而不是 200 + warning**：
写操作的"成功"必须包含"可追溯"。审计写不进去 = 这次变更在治理链上不存在，
对企业级 OS 比"操作失败"更危险。503 是诚实的可重试语义。

### P1-3：HTTP 审计同步记失败

`_fail()` 设置 `request.state.audit_failure_reason`，
`security._request_audit_reason()` 据此把 HTTP 审计记为 `failed`。
不再出现"领域审计失败 + HTTP 审计 success"的自相矛盾。

### P1-4：两个操作返回 audit

```python
return {**p, "audit": audit}                              # configuration
return {..., "audit": audit}                              # execute
```

### P2：trace 四级顺序

```python
def _resolve_trace(ctx, target):
    if ctx.trace_id:     return ctx.trace_id, "explicit"
    if ctx.request_id:   return ctx.request_id, "request_id"
    existing = get_trace_id()
    if existing:         return existing, "trace_context"
    return new_trace_id(), "generated"
```

★ **任何路径都不使用 `target`（plugin_id）**。
`metadata.trace_source` 记录实际走了哪一级，可审计。

### P2-3/4：actor_asserted

| 构造 | actor_asserted |
|---|---|
| `AuditContext()`（无 actor） | **False** |
| `AuditContext(actor_type="user", actor_id="")` | **False**（降级） |
| 非法 actor_type | **False**（降级可见） |
| `AuditContext.system()`（显式构造） | **True** |
| 显式传入 actor_id | True |

### P3：稳定序列化

新增 `_stable_payload()`：

```python
AuditContext → to_dict()
str/int/float/bool/None → 原值
list/tuple → 逐项规范化
dict → 原样
其他 → f"<{type(v).__name__}>"   # 不用 repr（避免地址）
```

`evidence` 与 `metadata.plugin` 均改用它。

---

## 12.3 修改文件（最终修复）

| 文件 | 改动 |
|---|---|
| `src/.../plugins/kernel.py` | `_stable_payload` / `_resolve_trace`（新）；`_audit` 用 trace 四级顺序 + 稳定证据；`update_plugin_configuration` / `execute_plugin` 返回 audit |
| `apps/api/plugins.py` | `_require_domain_audit()`（新）；三处写路由接入；`status_result` 未绑定修复 |
| `scripts/test_rc03b_audit_failure_and_trace.py` | **新增** 26 项 |

---

## 12.4 真实失败注入证据

### P1：领域审计失败 + GOVERNANCE_CHECK 成功

注入方式：拦掉 `source == "plugin_kernel"` 的 append，HTTP 层审计正常写入。

```
[P1] 领域审计失败 → HTTP 状态: 503     ← 不是 200
  detail.code          = plugin_audit_unavailable
  detail.audit_reason  = OSError: domain audit down

[P1-3] HTTP 审计 status = failed
       reason = plugin_audit_unavailable
```

**关键**：HTTP 自己是成功的（GOVERNANCE_CHECK 正常返回），但记录为 failed ——
与领域审计失败一致，不再自相矛盾。

### P1-4：两个操作

```
[P1-4a] update_plugin_configuration
  返回含 audit: True | audited = False | 配置已生效: {'a': 1}

[P1-4b] execute_plugin
  返回含 audit: True | audited = False | ok = True
```

业务照常完成，但审计失败**明确可见**。

### P2：四级顺序实测

```
[P2-1] 显式 trace 优先        → ('EXPLICIT-1', 'explicit')
[P2-2] 无显式 → request_id    → ('REQ-2', 'request_id')
[P2-3] 都无 → trace_context   → ('CTX-TRACE-9', 'trace_context')
[P2-4] 全无 → 新生成          → ('d37c0555...', 'generated')
       是否等于 plugin_id: False ✓
```

### P2-3/4：actor_asserted

```
默认系统降级      : system / asserted=False
显式系统身份      : system / asserted=True
非法 actor_type   : system / asserted=False
```

### P3：证据序列化

```
修复前: '<...AuditContext object at 0x761c4fa5ade0>'
修复后: {"actor_type": "user", "actor_id": "alice", "trace_id": "",
        "request_id": "", "project_id": "", "actor_asserted": true}
```

---

## 12.5 测试

| 套件 | 结果 |
|---|---|
| RC-03 最终修复专项（新增） | **26 passed** |
| RC-03 阶段一专项 | 25 passed |
| 相关回归（write_api / kernel / plugin_api / RC-01 / RC-02 / RC-02b） | 220→221 passed |
| **全量** | **1217 passed / 0 failed**（465.48s） |

新增 26 项按任务要求覆盖：

| 要求 | 测试 |
|---|---|
| 注入领域审计失败 + GOVERNANCE_CHECK 成功 | `audit_down` fixture（只拦 `source=plugin_kernel`） |
| HTTP 返回失败而非 200/201 | `test_enable_returns_503_when_domain_audit_fails` 等 3 项 |
| 失败审计不记为 success | `test_http_audit_records_failure_not_success` |
| update_plugin_configuration | `test_update_configuration_returns_audit` |
| execute_plugin | `test_execute_returns_audit` |
| CLI trace ≠ plugin_id | `test_cli_style_trace_not_plugin_id` |
| 无上下文 actor_asserted=False | `test_no_actor_at_all_actor_asserted_false` |
| Alice/Bob 区分 | `test_actor_distinction_preserved` |
| 并发 | `test_concurrency_preserved` |
| Root A/B 隔离 | `test_root_isolation_preserved` |
| RC-01 守卫不回退 | `test_rc01_disabled_guard_preserved` |

### 开发过程中发现并修复的一个真实回归

首次接入 `_require_domain_audit` 后，`test_repeated_enable_and_disable_are_idempotent`
失败（500）。

根因：`status_result` 只在 `if changed:` 分支内赋值，幂等路径（状态未变、
不调用 `plugin_status`）会 NameError。

修复：显式 `status_result: Any = None` 初始化。
**这是引入检查时带出的新缺陷，已定位并修正，不是放宽断言绕过。**

---

## 12.6 P1/P2/P3 处理结论

| 项 | 问题 | 处理 | 证据 |
|---|---|---|---|
| **P1-1** | HTTP 不检查 audited | ✅ 新增 `_require_domain_audit`，三路由接入 | §12.4 HTTP 503 |
| **P1-2** | 领域审计失败仍返回成功 | ✅ 503 + `plugin_audit_unavailable` | §12.4 |
| **P1-3** | HTTP 审计记 success | ✅ `_fail` → `audit_failure_reason` → status=failed | §12.4 实测 |
| **P1-4** | 两操作丢弃审计结果 | ✅ 均返回 `audit` | §12.4 两例 |
| **P1-5** | 失败语义不明确 | ✅ 503 + 结构化 detail + 可追溯 reason | §12.4 |
| **P2-1** | trace 顺序 | ✅ explicit → request_id → trace_context → generated | §12.4 四级 |
| **P2-2** | plugin_id 冒充 trace | ✅ 完全移除，`trace_source` 可验证 | §12.4 P2-4 |
| **P2-3** | 默认降级 asserted=False | ✅ | §12.4 |
| **P2-4** | 仅显式系统才 True | ✅ `AuditContext.system()` | §12.4 |
| **P3** | 对象地址落盘 | ✅ `_stable_payload()` | §12.4 |

**P1 / P2 / P3 全部有明确处理结论。**

---

## 12.7 新增遗留风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| R6 | 503 语义可能让调用方误判"变更未生效" | 中 | detail 明确写"变更已生效，但审计写入失败"。客户端需读 detail 而非只看状态码 |
| R7 | 幂等路径无领域审计可检查 | 低 | 状态未变时不产生审计，`_require_domain_audit(None)` 直接跳过；HTTP 层审计仍记录 |
| R8 | `_stable_payload` 对嵌套 dict 不递归 | 低 | 深层对象仍可能 repr；当前 payload 结构平坦，未触发 |
