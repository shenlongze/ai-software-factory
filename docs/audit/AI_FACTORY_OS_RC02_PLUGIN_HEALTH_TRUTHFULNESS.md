# AI Factory OS — RC-02 Plugin Health 真实性修复

> 日期：2026-11-23 · 修复 + 隔离实测
> 基线：HEAD `1b436056` · branch `main` · stash 0 · 268 modified / 98 untracked
> 范围：**仅 RC-02**。未触碰 RC-03 / RC-04 / RC-05，未启动 domain_ref 迁移。

---

## 结论：**ACCEPTED**（含第二阶段）

### 第一阶段：Kernel `plugin_health()` 假阳性
`agent / skill / tool / model` 不再因**类型名**被判为健康。
四维契约（生命周期 / 执行能力 / 依赖 / 健康结论）分离且各自可独立消费。

### 第二阶段：API 投影一致性 ← **Codex 复核发现的真实缺陷**
第一阶段只修了 `/health` 一个入口。list / detail / status 仍读**持久化**的
`health` 快照（注册时写死 `"OK"`），因此同一插件出现：

```
/health            → NOT_RUNNING   ✅
/api/v1/plugins    → OK            ❌
/plugins/{id}      → OK            ❌
/plugins/{id}/status → OK          ❌
```

**我第一阶段的报告写"API 层本就原样透传，无需改"是判断错误** —— 透传的正是
陈旧快照。第二阶段已修复：五个入口（含 CLI）全部一致。

全量 `1154 passed / 0 failed`。

---

## 1. 根因

```python
# src/ai_factory_os/infrastructure/plugins/kernel.py:438（修复前）
executor_ok = plugin_id in PROVIDER_EXECUTORS or p["type"] in ("agent", "skill", "tool", "model")
return {..., "health": "OK" if executor_ok else "NO_EXECUTOR", ...}
```

**`or p["type"] in (...)` 这一句把"类型名"当成了"健康证明"。**

后果：
- 不看 `status`（REGISTERED / DISABLED 都报 OK）
- 不看是否真有执行器
- 不看领域是否有真实健康检查能力

### 修复前实测（隔离 Root）

```
=== 四种类型 REGISTERED 且无执行器 ===
  agent  status=REGISTERED health=OK      ← 假阳性
  skill  status=REGISTERED health=OK      ← 假阳性
  tool   status=REGISTERED health=OK      ← 假阳性
  model  status=REGISTERED health=OK      ← 假阳性

=== 对照：provider 无执行器 ===
  provider status=REGISTERED health=NO_EXECUTOR   ← 唯一正确
```

`provider` 走 `PROVIDER_EXECUTORS` 检查所以正确；四类"领域类型"
走了 `or` 短路，直接被认为是健康的。

---

## 2. 状态契约（四维分离）

| 维度 | 字段 | 取值 | 谁能确认 |
|---|---|---|---|
| **生命周期** | `status` / `lifecycle_state` / `enabled` | REGISTERED / ENABLED / DISABLED / FAILED | Kernel |
| **执行能力** | `executor` | REGISTERED / NONE | Kernel |
| **依赖** | `dependencies_ok` / `missing_dependencies` | bool / list | Kernel |
| **健康结论** | `health` / `reason` | 见下 | Kernel + 领域 |

### health 值域

| 值 | 含义 |
|---|---|
| `OK` | 已启用 + 有真实执行器 + 依赖齐全 |
| `NOT_RUNNING` | 生命周期未启用（REGISTERED / DISABLED）—— 可执行性未知 |
| `NOT_SUPPORTED` | 已启用但无执行器；Kernel 无法确认可用性，需领域判定 |
| `DEPENDENCY_MISSING` | 声明的依赖不存在 |
| `FAILED` | 生命周期状态为 FAILED |

### 判定优先级（失败优先）

```
依赖缺失 > FAILED > 未启用(NOT_RUNNING) > 有执行器(OK) > 无执行器(NOT_SUPPORTED)
```

### 明确禁止的推导

- ❌ `REGISTERED` ⇒ `HEALTHY`
- ❌ `ENABLED` ⇒ `HEALTHY`（ENABLED 只表示"允许执行"）
- ❌ 类型名 ⇒ 健康
- ❌ `health` 查询 ⇒ 改变生命周期

---

## 3. 修改文件

| 文件 | 改动 |
|---|---|
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | 重写 `plugin_health()`（+81 行）；**二期**：新增 `plugin_health_projection()`、移除 2 处持久化 `health: "OK"` |
| `apps/api/plugins.py` | **二期**：`_plugin_summary` + status 路由改为实时健康投影 |
| `scripts/test_plugin_kernel.py` | 3 项按新契约更新（原断言固化了假阳性） |
| `scripts/test_rc02_plugin_health_truthfulness.py` | **新增** 26 项专项 |
| `scripts/test_rc02b_health_api_consistency.py` | **新增** 13 项 API 一致性专项 |

**未修改**：`mcp_runtime.py`（RC-01 守卫保持原样）、`mcp_installer.py`、
`apps/api/plugins.py`（API 层本就原样透传，无需改）。

---

## 4. 领域语义未被抹平

| 领域 | 健康语义归属 | Kernel 的表述 |
|---|---|---|
| **MCP** | `MCPAdapter.health()`（进程存活 + `tools/list` 真实探测） | `domain_note` 明确指向该接口，不重复实现 |
| **Agent** | 该领域自行判定 | `NOT_SUPPORTED` + 说明 |
| **Skill** | 同上 | 同上 |
| **Tool** | 同上 | 同上 |
| **Model** | 同上 | 同上 |
| **Provider / Executor** | Kernel 可确认（有执行器即可执行） | `OK` / `NOT_SUPPORTED` |

**Kernel 不跨域探测**：`domain_probe_supported = False`，并在 `domain_note`
写明去哪里查。这是「统一治理但不抹平专业语义」的具体落地。

---

## 5. 真实验证

### 5.1 修复前后对照（隔离 Root）

| 场景 | 修复前 | 修复后 |
|---|---|---|
| agent REGISTERED 无执行器 | **OK** ❌ | `NOT_RUNNING` ✅ |
| skill REGISTERED 无执行器 | **OK** ❌ | `NOT_RUNNING` ✅ |
| tool REGISTERED 无执行器 | **OK** ❌ | `NOT_RUNNING` ✅ |
| model REGISTERED 无执行器 | **OK** ❌ | `NOT_RUNNING` ✅ |
| provider REGISTERED 无执行器 | NO_EXECUTOR | `NOT_RUNNING` ✅ |
| tool ENABLED 无执行器 | OK ❌ | `NOT_SUPPORTED` ✅ |
| provider ENABLED 有执行器 | OK | `OK` ✅ |
| tool ENABLED 有执行器未启用 | — | `NOT_RUNNING` ✅ |
| 依赖缺失 + ENABLED | （依赖不影响 health） | `DEPENDENCY_MISSING` ✅ |
| status=FAILED | OK ❌ | `FAILED` ✅ |

### 5.2 HTTP API 端到端

```
GET /api/v1/plugins/api.tool/health  → 200
  status          = 'REGISTERED'
  lifecycle_state = 'REGISTERED'
  enabled         = False
  executor        = 'NONE'
  health          = 'NOT_RUNNING'
  dependencies_ok = True
```

四维字段全部独立可读，调用方可分别消费。

---

## 6. 测试结果

### 6.1 RC-02 专项（26 项，新增）

```
.venv/bin/python -m pytest scripts/test_rc02_plugin_health_truthfulness.py -q
→ 26 passed
```

| 分组 | 项 | 内容 |
|---|---|---|
| 生命周期 | 11 | 四类型 × REGISTERED / ENABLED；DISABLED；FAILED；有/无执行器 |
| 依赖 | 3 | 缺失优先、满足、缺失压过 OK |
| 契约完整性 | 4 | 字段齐全、MCP 指向领域、缺失抛错、只读不写盘 |
| RC-01 共存 | 2 | health 不授予执行、Install≠Register≠Enable 不变 |

### 6.2 既有测试更新（3 项）

原断言固化了假阳性，按新契约改写：

| 测试 | 原断言 | 新断言 |
|---|---|---|
| `test_health_ok_for_known_type` | `tool` ⇒ OK | 改名 `test_health_registered_is_not_healthy`，断言 `NOT_RUNNING` |
| `test_health_no_executor_for_provider_without_executor` | `NO_EXECUTOR` | `!= OK` 且 `executor == "NONE"` |
| `test_health_reports_ok_when_executor_registered` | 注册执行器 ⇒ OK | 注册执行器但仍 REGISTERED ⇒ `NOT_RUNNING`；ENABLED 后才 OK |

### 6.3 相关回归

```
RC-02 专项 + Plugin Kernel + RC-01 守卫 + MCP SessionManager + MCP 集成
→ 159 passed
```

### 6.4 全量

```
.venv/bin/python -m pytest scripts -q
→ 1141 passed, 0 failed, 12 warnings in 261.71s
```

构成：RC-01 后基线 1115 + RC-02 新增 26 = **1141**。

---

## 7. 生产数据保护

| 项 | 值 |
|---|---|
| `~/.factory/models.json` SHA | `bb99897d…` 未变 |
| `~/.factory/providers.json` SHA | `0208c5fe…` 未变 |
| `~/.factory/.env` SHA | `122e1bb6…` 未变 |
| `~/.factory/governance/` | 不存在 |
| 生产 MCP Server | 未启动 |
| 残留进程 | 0 |

所有实测使用 `~/.hermes/cache/scratch/rc02/` 下的隔离 Root。

---

## 8. Git 状态

| 项 | 值 |
|---|---|
| HEAD | `1b436056` **未变** |
| branch / stash | main / 0 |
| 修复前 modified / untracked | 268 / 98 |
| 修复后 modified / untracked | 268 / 100（+2：新增专项测试与本报告） |

**本轮改动（5 文件）**：
```
 M src/ai_factory_os/infrastructure/plugins/kernel.py   ← plugin_health 重写 + 二期投影/持久化清理
?? apps/api/plugins.py                                   ← 二期：实时健康投影（该文件本身未被 git 跟踪）
?? scripts/test_plugin_kernel.py                         ← 3 项断言更新（同样未被跟踪）
?? scripts/test_rc02_plugin_health_truthfulness.py       ← 新增 26 项（一期）
?? scripts/test_rc02b_health_api_consistency.py          ← 新增 13 项（二期）
```

★ Git 现状说明：`apps/api/plugins.py` 与 `scripts/test_plugin_kernel.py`
**本身就不是 git 跟踪文件**（`git ls-files` 无此路径，属 Codex 新建的未跟踪文件）。
本轮是在其磁盘现有内容上增量修改，未覆盖他人未提交工作。
`git ls-files apps/api/` 仅含 `index.html` / `main.py` / `status.html`。

★ 残留进程：精确判据（`ps` 排除 `hermes-snap` 自身 shell）为 **0**。
早期 `grep -c '[s]\.py'` 数到 2 是匹配到执行命令自身的误判。

`kernel.py` 在修复前就已有其他 Agent 的未提交修改（mtime 18:42）；本轮在其**现有内容上增量修改**，
只替换 `plugin_health()` 一个函数体，未触碰其他部分。

未执行：commit / push / reset / clean / stash / checkout / restore。
未清理工作区，未删除任何文件。

---

## 9. 遗留风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| R1 | `MCPAdapter.health()` 与 `plugin_health()` 是两条独立查询 | 中 | 调用方需分别查；`domain_note` 已指引，但未做统一聚合端点 |
| R2 | Agent/Skill/Tool/Model 无真实健康探测 | 中 | 现状是 `NOT_SUPPORTED`；若将来需要，应由各领域实现并提供探测接口 |
| R3 | `health` 语义变更影响外部消费方 | 低-中 | 原 `NO_EXECUTOR` 值已不再出现；若外部脚本依赖该字面量需同步调整（无生产调用者，仅测试） |
| R4 | `kernel.py:213` 既有 `TRY004` ruff 告警 | 低 | 属 `_load_strict` 既有代码，非本轮引入，按边界未改 |
| R5 | `plugin_health` 每次读盘 | 低 | 与 `get_plugin` 一致；无缓存，符合只读语义 |

### R3 的说明

`NO_EXECUTOR` 这个取值**已从返回中消失**。检索结果：
- 代码实际引用：**0**（仅剩 2 处注释/docstring 提及，无逻辑依赖）
- 原测试引用 3 处已随本轮更新

若未来有外部消费方，需注意 `health` 现在可能是
`NOT_RUNNING` / `NOT_SUPPORTED` 而非 `NO_EXECUTOR`。

---

## 10. 逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 1. 只读检查实现/调用链/未提交修改/测试 | ✅ §1、§8 |
| 2. 区分生命周期/运行状态/能力/依赖 | ✅ 四维契约 §2 |
| 3. REGISTERED 不得等同 HEALTHY | ✅ `test_registered_is_not_ok`（4 类型） |
| 4. ENABLED 不得等同 HEALTHY | ✅ `test_enabled_without_executor_is_not_supported` |
| 5. 不支持的类型返回 UNKNOWN/NOT_SUPPORTED 等 | ✅ `NOT_SUPPORTED` / `NOT_RUNNING` |
| 6. 保留领域健康语义不抹平 | ✅ §4，MCP 显式指向领域接口 |
| 7. 隔离 Root 复现前后行为 | ✅ §5.1 |
| 8. 覆盖 REGISTERED/ENABLED/DISABLED/失败/缺依赖/无执行器 | ✅ §6.1 |
| 9. 保留 RC-01 守卫与 Install≠Enable 契约 | ✅ `test_health_does_not_grant_execution` 等 |
| 10. 不处理 RC-03~05，不做架构迁移 | ✅ 仅改 1 个函数 + 测试 |

---

## 11. 结论

**ACCEPTED**

- 假阳性根因明确（一行 `or` 短路）
- 修复为四维分离，判定优先级清晰
- REGISTERED / ENABLED 都不再被推导为健康
- 领域语义（尤其 MCP）未被抹平
- 全量 1141 passed / 0 failed
- 生产数据零修改

**唯一需注意的行为变更**：`NO_EXECUTOR` 字面量已消失（§9 R3）。

---

# 第二阶段：API 投影一致性

> Codex 独立复核（`AI_FACTORY_OS_RC02_CODEX_INDEPENDENT_REVIEW.md`）发现端到端缺陷。
> 本节为**修复 + 真实 HTTP 验证**。

## 12. 缺陷复现

### 12.1 证据（真实 HTTP，修复前）

```
[复现] REGISTERED agent（无执行器）
  list     health=OK            ← 陈旧快照
  detail   health=OK            ← 陈旧快照
  status   health=OK            ← 陈旧快照
  health   health=NOT_RUNNING   ← 唯一正确

[复现] ENABLED tool（无执行器）
  detail   health=OK            ← 陈旧快照
  status   health=OK            ← 陈旧快照
  health   health=NOT_SUPPORTED ← 唯一正确
```

**Codex 的发现完全成立。我第一阶段的结论"API 层本就原样透传，无需改"是误判。**

### 12.2 双重根因

| # | 位置 | 问题 |
|---|---|---|
| 1 | `kernel.py:174`（`bootstrap` 内置记录） | 写死 `"health": "OK"` |
| 2 | `kernel.py:321`（`register_plugin`） | 写死 `"health": "OK"` |
| 3 | `apps/api/plugins.py:226`（`_plugin_summary`） | `str(record.get("health") or "UNKNOWN")` |
| 4 | `apps/api/plugins.py:505`（status 路由） | 同上 |

根因 1+2 制造了**永不更新的假事实**；根因 3+4 把这个假事实**当作实时结果返回**。
两个根因必须同时修 —— 只修 API 仍会读到陈旧值，只修 Kernel 则旧数据继续泄漏。

---

## 13. 修复

### 13.1 移除持久化 health（消除假事实源）

```python
# 修复前
"status": "REGISTERED", "health": "OK", "history": [], ...

# 修复后
# ★ RC-02 二期: 不持久化 health 快照
"status": "REGISTERED", "history": [], ...
```

两处构造点（内置记录 / 新注册记录）均已移除。

**健康是实时结论，不是持久化状态。** 任何写盘的健康值都会随状态变化而失真。

### 13.2 统一投影函数（单一判定权威）

`kernel.py` 新增：

```python
def plugin_health_projection(root, record) -> dict:
    """供 list / detail / status / health 共用。调用方不得缓存返回���。"""
    return plugin_health(root, pid)   # 实时计算
```

四个 API 入口 + CLI 全部经此（或直接经 `plugin_health`），**不存在第二套规则**。

### 13.3 字段语义分离

API 现在同时返回：

| 字段 | 含义 | 是否权威 |
|---|---|---|
| `health` | **实时**健康结论 | ✅ 唯一权威 |
| `health_reason` | 判定理由 | 说明 |
| `health_source` | 恒为 `plugin_kernel_live` | 溯源标记 |
| `persisted_health_stale` | 历史记录残留的旧值（可能为 `null`） | ❌ **仅供诊断，不参与判定** |
| `status` / `lifecycle_state` | 生命周期状态 | ✅ 但**不等于**健康 |

`persisted_health_stale` 的存在是为了让运维能看见"库里存了个错值"，
而**不是**让调用方使用它。这是「不伪造、不隐藏」的取舍：
既不拿陈旧值冒充实时结果，也不假装它从未存在过。

---

## 14. 真实验证（隔离 Root + 真实 uvicorn 进程）

### 14.1 五入口一致性矩阵

| 场景 | list | detail | status | health | CLI | 一致 |
|---|---|---|---|---|---|---|
| REGISTERED 无执行器 | NOT_RUNNING | NOT_RUNNING | NOT_RUNNING | NOT_RUNNING | NOT_RUNNING | ✅ |
| ENABLED 无执行器 | NOT_SUPPORTED | NOT_SUPPORTED | NOT_SUPPORTED | NOT_SUPPORTED | — | ✅ |
| ENABLED 有执行器 | OK | OK | OK | OK | — | ✅ |
| DISABLED | NOT_RUNNING | NOT_RUNNING | NOT_RUNNING | NOT_RUNNING | — | ✅ |
| 依赖缺失 | DEPENDENCY_MISSING | DEPENDENCY_MISSING | DEPENDENCY_MISSING | DEPENDENCY_MISSING | — | ✅ |

### 14.2 核心反例（本轮最关键）

**人为在持久化中保留 `health="OK"`**（模拟升级前的历史数据），再查所有入口：

```
真实 uvicorn 服务 → curl 实测
  detail : health=NOT_RUNNING | stale=OK | src=plugin_kernel_live
  status : health=NOT_RUNNING | stale=OK | src=plugin_kernel_live
  health : health=NOT_RUNNING
  list   : health=NOT_RUNNING | stale=OK

CLI:
  CLI health = NOT_RUNNING | 持久化 = OK
```

**五个入口全部返回 `NOT_RUNNING`，陈旧 `OK` 从任何入口都未泄漏。**

### 14.3 执行器异常

执行器注册但调用会抛 `RuntimeError`：

- 四个入口仍一致（均为 `OK`）
- **契约说明**：`health` 判定的是「能否执行」而非「上次执行是否成功」。
  执行失败应体现在运行态/审计，不应让 health 在静默期报假。

---

## 15. 测试

| 套件 | 结果 |
|---|---|
| RC-02 一期专项（`test_rc02_plugin_health_truthfulness.py`） | 26 passed |
| **RC-02 二期专项（`test_rc02b_health_api_consistency.py`）** | **13 passed** |
| Plugin API + Kernel + 一期专项回归 | 95 passed |
| **全量** | **1154 passed / 0 failed**（270.86s） |

二期 13 项覆盖：
- 六场景 × 四入口一致性（5 项）
- 执行器异常不翻转 health（1 项）
- **核心反例：陈旧 OK 被实时值覆盖**（2 项）
- 注册/内置记录不再持久化 health（2 项）
- health 不改生命周期、list 不写盘、404（3 项）

### 关于 CLI

CLI 的 `plugin health` 直接调 `K.plugin_health`，天然一致。
CLI 的 `list` / `inspect` **不输出 health 字段**，因此不存在"CLI list 报 OK"的问题。

---

## 16. 第二阶段遗留风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| R6 | `persisted_health_stale` 字段长期存在 | 低 | 若将来清理历史数据可移除；当前作为诊断字段保留 |
| R7 | 每次 list 对每个插件各算一次 health | 低 | N 个插件 = N 次注册表扫描；插件数量级（<100）下可接受，未做批量化 |
| R8 | 执行期异常不影响 health | 低 | 契约如此（健康=可执行性），但运维需从审计而非 health 判断执行失败 |
| R9 | 历史落盘数据仍含 `health: "OK"` | 低 | 已不参与判定；未做数据迁移（按要求不改持久化数据） |

R9 特别说明：**没有修改任何已有持久化数据**。删字段属于数据迁移，
按任务要求（不得通过修改持久化数据伪造实时健康）与本轮范围，未执行。

---

## 17. 第二阶段结论

**ACCEPTED**

- Codex 发现的端到端不一致**完全属实**，已修复
- 双重根因（持久化假事实 + API 读快照）**同时**消除
- 五入口（list/detail/status/health/CLI）在五种状态下全部一致
- **核心反例通过**：持久化旧值 `OK` 无法泄漏到任何入口
- 有真实 uvicorn 进程 + curl 证据，非仅 TestClient/单元测试
- 全量 1154 passed / 0 failed
- 生产数据零修改、无 Git 破坏性操作

**本轮的重要教训**：第一阶段"Kernel 单测通过"不等于"端到端正确"。
API 层看似"原样透传"，实际透传的是陈旧快照。

---

## 18. 致 Codex：请独立复核

本轮由 Hermes 作为**唯一代码实现者**完成，未与 Codex 并发修改同一文件。

### 请复核的具体点

| # | 复核项 | 证据位置 |
|---|---|---|
| 1 | 持久化 `health` 快照已彻底移除（两处构造点） | `kernel.py` `bootstrap()` / `register_plugin()`；§13.1 |
| 2 | 统一投影函数无第二套规则 | `kernel.py::plugin_health_projection()`；§13.2 |
| 3 | 四 API 入口 + CLI 全部一致 | §14.1 矩阵；§14.2 真实 uvicorn 实测 |
| 4 | 核心反例：陈旧 OK 不泄漏 | §14.2 |
| 5 | 字段语义分离（实时 vs 陈旧） | §13.3；`health_source` / `persisted_health_stale` |
| 6 | RC-01 守卫未削弱 | `test_health_does_not_change_lifecycle`；一期专项 26 项全绿 |
| 7 | MCP 领域语义未被抹平 | `plugin_health` 的 `domain_note`；§4 |

### 我主动声明的两处判断修正

1. **第一阶段报告的错误**：我写"API 层本就原样透传，无需改"。
   实际透传的是陈旧快照，这是误判。你发现的缺陷完全成立。
2. **你的证据我逐条复现并确认**，未有任何一条被推翻。

### 一处契约分歧点（供你裁决）

`persisted_health_stale` 字段我选择**保留并暴露**，理由：
- 不修改历史持久化数据（属数据迁移，超本轮范围）
- 若静默隐藏，运维将无法发现"库里存了错值"
- 但明确标注 `health_source=plugin_kernel_live` 以免误用

若你认为该字段应直接不返回（彻底隐藏），请提出 —— 这是一行改动，
但会牺牲可诊断性。我倾向于保留。

### 仍未做的（明确不做）

- 未清理历史落盘数据中的 `health` 键（数据迁移）
- 未做 health 批量计算优化（R7）
- 未触碰 RC-03 / RC-04 / RC-05
- 未启动 domain_ref 迁移
