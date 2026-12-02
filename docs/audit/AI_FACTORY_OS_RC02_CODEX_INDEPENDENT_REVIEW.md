# AI Factory OS — RC-02 Codex 最终候选独立复核

**检查时间**：2026-11-23T02:55:45+08:00（初始基线）至 2026-11-23T03:00:36+08:00（最终候选复核）  
**复核人**：Codex  
**模式**：严格只读；仅新增本报告  
**当前结论**：**PARTIALLY_ACCEPTED（第二阶段：静态投影已修复，并发仍可产生混合快照）**

> 本文件保留第一阶段（§1-§10）的历史证据，并追加第二阶段复核（§11-§17）。
> 最终裁决以 §17 为准。

> Hermes 于 `2026-11-23 02:59:27 +08:00` 发布
> `AI_FACTORY_OS_RC02_PLUGIN_HEALTH_TRUTHFULNESS.md`，其中自我结论为 ACCEPTED。
> 该报告发布后，`kernel.py` 与两个专项测试文件的内容哈希均未再变化。
> 本报告据此把 `02:59:47` 的代码快照作为最终候选进行独立复核，但不接受仅凭
> Hermes 报告或测试通过得出的 ACCEPTED 结论。

## 1. 基线与文件保护

| 项目 | 检查结果 |
|---|---|
| 分支 | `main` |
| HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| stash | `0` |
| 工作区条目 | `367`（初始快照） |
| 生产数据根 | `~/.factory`：mtime `2026-11-23 02:54:36 +08:00`，size `4096` |
| 目标报告 | 复核开始时不存在 |
| Hermes 报告 | `2026-11-23 02:59:27 +08:00` 新增，size `10034`，自我结论为 `ACCEPTED` |

Hermes 目标文件快照：

| 文件 | Git 状态 | mtime | size | SHA-256 |
|---|---|---:|---:|---|
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | `M` | `2026-11-23 02:53:26 +08:00` | `26908` | `e238407e4b68f891b06034e7cc972c0a7ecbdb2278c13893c665309a6759b9f7` |
| `scripts/test_plugin_kernel.py` | `??` | `2026-11-23 02:53:39 +08:00` | `21112` | `23261b89ff9e76ae01f7f757f5d51348165f21ce0ec58289e133ea324779ede3` |
| `scripts/test_rc02_plugin_health_truthfulness.py` | `??` | `2026-11-23 02:53:58 +08:00` | `8686` | `ccf17f4044201a48a858d3fe0e1b2b2f4fcf722007e9a2799e0dad235cd94324` |

注意：`kernel.py` 的未提交 diff 同时包含 RC-02 之前的 P-079/P-080/T2-B-03 等工作区改动。
因此不能把该文件全部 diff 都归因于 Hermes 或 RC-02。本报告只裁决 RC-02 相关健康语义。

## 2. 原始缺陷与修复前基线

RC-02 定义为：`plugin_health` 对 `agent/skill/tool/model` 无条件返回 `OK`。

HEAD 中修复前函数位于 `src/ai_factory_os/infrastructure/plugins/kernel.py`（历史版本）：

```python
executor_ok = plugin_id in PROVIDER_EXECUTORS or p["type"] in (
    "agent", "skill", "tool", "model"
)
health = "OK" if executor_ok else "NO_EXECUTOR"
```

从 HEAD 提取旧实现并对四种类型分别注册后实测：

```text
agent  status=REGISTERED health=OK
skill  status=REGISTERED health=OK
tool   status=REGISTERED health=OK
model  status=REGISTERED health=OK
```

**裁决：RC-02 原始缺陷 CONFIRMED。** 类型名被当成健康事实，REGISTERED、无执行器也返回 OK。

## 3. 当前 Kernel 快照的修复情况

当前 `plugin_health()`（`src/ai_factory_os/infrastructure/plugins/kernel.py:433-523`）
已移除“类型名即健康”的判断，拆为四个维度：

- 生命周期：`status` / `lifecycle_state` / `enabled`
- 执行能力：`executor`
- 依赖：`dependencies_ok` / `missing_dependencies`
- 综合健康：`health` / `reason`

当前判定顺序：

1. 依赖缺失 → `DEPENDENCY_MISSING`
2. `FAILED` → `FAILED`
3. 未启用（REGISTERED/DISABLED 等）→ `NOT_RUNNING`
4. 已启用且有真实执行器 → `OK`
5. 已启用但无执行器 → `NOT_SUPPORTED`

隔离 Root 实测结果：

| 场景 | status | executor | health |
|---|---|---|---|
| REGISTERED agent/skill/tool/model | `REGISTERED` | `NONE` | `NOT_RUNNING` |
| ENABLED 且无执行器 | `ENABLED` | `NONE` | `NOT_SUPPORTED` |
| ENABLED 且有执行器 | `ENABLED` | `REGISTERED` | `OK` |
| DISABLED | `DISABLED` | `NONE` | `NOT_RUNNING` |
| 依赖缺失 | 任意已注册状态 | 任意 | `DEPENDENCY_MISSING` |

**裁决：Kernel 函数层面的 RC-02 核心修复成立。**

补充观察：`FAILED` 并不在 `PL_STATES`（`kernel.py:36-44`）中，正常生命周期转换不能产生该状态；
专项测试通过直接改写 `plugins.json` 注入 `FAILED`。这属于健康契约与生命周期状态机的边界问题，
不否定已修复的假阳性，但最终实现需要明确 `FAILED` 是否为合法持久状态。

## 4. 真实 HTTP 端到端契约矩阵

使用隔离 `/tmp` Root、真实 Bearer Token 和 FastAPI `TestClient` 请求以下四个只读入口：

- `GET /api/v1/plugins`
- `GET /api/v1/plugins/{id}`
- `GET /api/v1/plugins/{id}/status`
- `GET /api/v1/plugins/{id}/health`

结果：

| 场景 | list health | detail health | status health | `/health` health | `/health` executor |
|---|---|---|---|---|---|
| REGISTERED agent | `OK` | `OK` | `OK` | `NOT_RUNNING` | `NONE` |
| ENABLED tool，无执行器 | `OK` | `OK` | `OK` | `NOT_SUPPORTED` | `NONE` |
| ENABLED provider，有执行器 | `OK` | `OK` | `OK` | `OK` | `REGISTERED` |
| DISABLED mcp | `OK` | `OK` | `OK` | `NOT_RUNNING` | `NONE` |

**关键独立发现：RC-02 在 HTTP 读入口尚未端到端收口。**

同一插件、同一时刻：

- `/health` 已返回真实的 `NOT_RUNNING` / `NOT_SUPPORTED`；
- list/detail/status 仍返回持久化字段中的 `OK`；
- REGISTERED、DISABLED、ENABLED-无执行器三种场景均存在明显假阳性。

调用链根因：

1. 内置插件构造仍写入 `"health": "OK"`：`kernel.py:165-177`，尤其 `:174`。
2. 新注册插件仍写入 `"health": "OK"`：`kernel.py:315-327`，尤其 `:321`。
3. `plugin_status()` 只更新生命周期和历史，不重新计算/清理 `health`：`kernel.py:414-430`。
4. API list 使用 `_plugin_summary()`，直接返回注册表字段：`apps/api/plugins.py:207-228`，尤其 `:226`；
   list 路由在 `:241-251`。
5. API detail 同样使用 `_plugin_summary()`：`apps/api/plugins.py:538-551`。
6. API status 直接返回 `record.get("health")`：`apps/api/plugins.py:490-512`，尤其 `:505`。
7. 只有 `/health` 真正调用修正后的 `K.plugin_health()`：`apps/api/plugins.py:515-535`。

因此，当前实现不是“所有健康判断都错误”，而是**Kernel 真实健康查询正确，但其他公开投影继续暴露旧的持久化假事实**。

这与 Hermes 报告的判断直接冲突。Hermes 报告明确写明
“`apps/api/plugins.py`（API 层本就原样透传，无需改）”；独立 HTTP 实测表明，
正是这层原样透传把持久化的 `health=OK` 暴露给了调用方。

## 5. CLI 复核

隔离 Root 实测：

```text
$ factory --root <tmp-root> plugin health rc02.cli
plugin: rc02.cli | health: NOT_RUNNING | deps_ok: True
```

调用链为 `apps/cli/main.py:2843-2855`，`plugin health` 直接调用修正后的 Kernel 函数，结果正确。
CLI 的 `plugin status` 只输出生命周期状态，不额外输出 `health`；未发现该 CLI 子命令的同类假阳性。

## 6. 测试结果与覆盖缺口

执行命令：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q \
  -p no:cacheprovider --basetemp=<独立 /tmp 目录> \
  scripts/test_rc02_plugin_health_truthfulness.py \
  scripts/test_plugin_kernel.py \
  scripts/test_plugin_api.py
```

结果：

```text
95 passed, 1 warning in 2.84s
```

只读性实测：连续 5 次 `plugin_health()` 后，注册表 SHA-256、mtime 和文件集合均未变化。

但存在明确覆盖缺口：

- `scripts/test_rc02_plugin_health_truthfulness.py` 只测试 Kernel 函数，不测试 API list/detail/status 投影。
- `scripts/test_plugin_api.py:297-322` 测试 DISABLED 的 status，但没有断言 `health` 字段内容。
- `scripts/test_plugin_write_api.py:816-817` 只断言 `/health` 的 `status == REGISTERED`，没有断言 `health`。
- 现有 HTTP 测试因此无法发现“`/health` 为 NOT_RUNNING，list/detail/status 仍为 OK”的契约分裂。

本轮未运行全量测试；本轮结论不以全量测试通过为依据。

## 7. 独立裁决

### CONFIRMED

- RC-02 原始缺陷成立：旧 `plugin_health()` 对 `agent/skill/tool/model` 无条件返回 OK。
- 当前 Kernel `plugin_health()` 已移除该假阳性。
- 当前 `/api/v1/plugins/{id}/health` 和 CLI `plugin health` 已返回真实健康结论。
- health 查询本身没有写注册表或创建文件。

### 未完成 / 待修复

- list/detail/status 仍暴露持久化 `health=OK`，与 `/health` 契约冲突。
- 注册与内置初始化仍在持久化假健康值。
- 生命周期迁移不更新该字段，导致 DISABLED 插件也显示 OK。
- HTTP 测试没有覆盖跨入口健康一致性。

### 结论

当前快照只能判定为 **PARTIALLY_ACCEPTED**：
核心 Kernel 假阳性已修复，但 RC-02 的公开 API 健康事实仍未统一。
因此不接受 Hermes 的最终 ACCEPTED 结论，也不能把现有 `/health` 修复视为端到端完成。

## 8. 建议的最小收口方向（本轮未实施）

1. 明确持久化 `health` 字段的最终语义：删除、降级为历史快照，或明确标注为非权威。
2. list/detail/status 不得把持久化 `health` 当成当前健康事实；应与 `/health` 使用同一契约，
   或返回显式 `UNKNOWN` / `NOT_PROBED` 并指向 `/health`。
3. 增加真实 HTTP 契约测试，覆盖 REGISTERED、DISABLED、ENABLED-无执行器、ENABLED-有执行器，
   并断言四个入口不会对同一插件给出互相矛盾的健康结论。
4. 明确 `FAILED` 是否为合法生命周期状态；若是，应纳入状态转换规则；否则健康契约不应宣称其可由正常生命周期产生。

## 9. 只读与生产保护记录

- 未修改任何代码、测试、配置、既有审计报告或问题台账。
- 未修改 Hermes 的目标文件。
- 未写入或修改生产 `~/.factory`；所有功能验证均使用独立 `/tmp` Root。
- 未执行 `commit`、`push`、`reset`、`clean`、`checkout`、`restore`、`stash`。
- 未执行 `ruff --fix`、自动迁移或代码生成。
- 测试使用 `PYTHONDONTWRITEBYTECODE=1`、`-p no:cacheprovider` 和独立 `--basetemp`。
- 本轮 Codex 自身仅新增本报告。并行工作的 Hermes 在复核期间另外新增了
  `docs/audit/AI_FACTORY_OS_RC02_PLUGIN_HEALTH_TRUTHFULNESS.md`。
- 工作区条目从初始 `367` 变为 `369`：`+1` 为 Hermes 报告，`+1` 为本报告；
  Hermes 的三个代码/测试文件哈希与初始快照一致。

## 10. 第一阶段残余复核条件（已由第二阶段取代）

1. HEAD、stash、三个 Hermes 目标文件 SHA-256 已在 Hermes 报告发布后重新核对，均未变化。
2. 已确认 Hermes **没有**统一 list/detail/status 与 `/health` 的健康契约。
3. 已重新执行真实 HTTP 四入口矩阵和 95 项相关测试。
4. 已确认新增专项测试只捕获 Kernel 单函数假阳性，没有捕获跨入口假阳性。
5. 若 Hermes 或后续修复再次修改目标代码，本报告结论失效，必须重新复核。

---

# 第二阶段：API 实时健康投影复核

## 11. 第二阶段代码快照

复核时间：`2026-11-23T03:07:10+08:00` 至 `2026-11-23T03:13:18+08:00`  
此阶段 Hermes 新增 API 健康投影修复和专项测试。

| 文件 | 状态 | mtime | size | SHA-256 |
|---|---|---|---:|---|
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | `M` | `2026-11-23 03:07:27 +08:00` | `28027` | `b27e4084da15d97a78a15b91e80d5da6d5488f1339af5a4e3737deb9e597a235` |
| `apps/api/plugins.py` | `??` | `2026-11-23 03:07:41 +08:00` | `21463` | `ea1fd442d37f00408689954481a66ecb7291a889d27c697725c9135cc16192fc` |
| `scripts/test_rc02b_health_api_consistency.py` | `??` | `2026-11-23 03:09:33 +08:00` | `8675` | `88269bfb0e71a9053cc79dfe5f348accbebcfd9f751bd332efba8561bb768e73` |
| `scripts/test_rc02_plugin_health_truthfulness.py` | `??` | `2026-11-23 02:53:58 +08:00` | `8686` | `ccf17f4044201a48a858d3fe0e1b2b2f4fcf722007e9a2799e0dad235cd94324` |
| `scripts/test_plugin_api.py` | `??` | `2026-11-22 17:40:43 +08:00` | `21474` | `4be90e25675d9da6338ab219de202ea62b959cca82f9202ea4d2a95bcc9ada34` |
| `scripts/test_plugin_write_api.py` | `??` | `2026-11-22 18:02:49 +08:00` | `32192` | `dc39ac50f906634f67d4b5ef03b2cbdcc9a55575cd82871e9eed16ea1b1d96da` |

Hermes 的代码在 `03:07:41` 后保持稳定；以上哈希在最终测试前后一致。

## 12. Hermes 修复方案

实际改动分为三部分：

1. Kernel 不再持久化 health 快照：
   - 内置记录构造：`kernel.py:165-179`
   - 新插件注册：`kernel.py:317-331`
2. 新增统一实时投影：`kernel.py:436-452`
   - `plugin_health_projection(root, record)` 调用 `plugin_health(root, plugin_id)`
   - 不再读取 `record["health"]`
3. API list/detail/status 改用实时投影：
   - `_plugin_summary()`：`apps/api/plugins.py:207-240`
   - status：`apps/api/plugins.py:503-531`
   - `/health` 继续直接调用 `K.plugin_health()`：`apps/api/plugins.py:534-554`

该方向正确：所有公开入口的 `health` 字段已不再读取持久化假值。

## 13. 持久化 health 与实时 health 的字段契约

建议作为最终契约：

| 字段 | 权威性 | 含义 |
|---|---|---|
| `health` | **唯一健康事实** | 当前请求时刻由 Kernel 实时计算 |
| `status` / `lifecycle_state` / `enabled` | 生命周期事实 | 必须与 `health` 来自同一读取快照 |
| `health_source` | 来源标识 | list/detail/status 当前为 `plugin_kernel_live` |
| `health_reason` | 解释 | list/detail/status 的实时原因 |
| `/health.reason` | 解释 | `/health` 的实时原因；与 `health_reason` 内容相同但字段名不同 |
| `persisted_health_stale` | 非权威诊断值 | 仅用于显示历史注册表残留，不参与任何判定 |

当前健康值域保持第一阶段契约：

```text
OK / NOT_RUNNING / NOT_SUPPORTED / DEPENDENCY_MISSING / FAILED
```

未知、缺失、非法状态不得推导为 OK。

## 14. 最小复现：修复前后的真实 HTTP 对比

### 14.1 修复前

隔离 Root 中注册一个 REGISTERED agent，持久化记录由旧实现写入 `health=OK`：

```text
persisted_health = OK
GET /api/v1/plugins              -> status=REGISTERED health=OK
GET /api/v1/plugins/rc02.repro   -> status=REGISTERED health=OK
GET /api/v1/plugins/.../status   -> status=REGISTERED health=OK
GET /api/v1/plugins/.../health   -> status=REGISTERED health=NOT_RUNNING executor=NONE
```

最小复现成立。

### 14.2 修复后静态状态矩阵

隔离 Root、真实 Bearer Token、真实 TestClient HTTP：

| 场景 | list | detail | status | health |
|---|---|---|---|---|
| 新 REGISTERED agent | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` |
| 旧记录 `health=OK` + REGISTERED | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` |
| ENABLED tool，无执行器 | `NOT_SUPPORTED` | `NOT_SUPPORTED` | `NOT_SUPPORTED` | `NOT_SUPPORTED` |
| ENABLED provider，有执行器 | `OK` | `OK` | `OK` | `OK` |
| DISABLED mcp | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` | `NOT_RUNNING` |
| ENABLED tool，缺依赖 | `DEPENDENCY_MISSING` | `DEPENDENCY_MISSING` | `DEPENDENCY_MISSING` | `DEPENDENCY_MISSING` |

旧 `health=OK` 在四个入口中均被实时 `NOT_RUNNING` 覆盖；`persisted_health_stale` 仍显示 `OK` 仅作诊断。

所有 GET 请求完成后注册表 SHA-256 不变：`registry_unchanged=true`。

## 15. 真实并发测试：发现未收口的状态混合

使用真实 HTTP list，另一线程通过 Kernel 连续切换同一 agent 的 `ENABLED/DISABLED`：

- 状态切换不使用 API 写入口，但 HTTP list 读取链路、认证、投影和响应均为真实实现。
- 最终稳定代码上执行 200 次 list 读取，复现：

```json
{
  "status": "ENABLED",
  "health": "NOT_RUNNING",
  "expected": "NOT_SUPPORTED"
}
```

更早的 300 次压力运行还观察到反向组合：

```text
status=DISABLED  health=NOT_SUPPORTED
status=ENABLED   health=NOT_RUNNING
```

根因不是持久化 health 回归，而是当前实现混用了两个快照：

- `_plugin_summary()` 的 `status` 来自调用前的 `record`（`apps/api/plugins.py:214,226-232`）；
- `health` 来自随后重新读盘的 `K.plugin_health_projection()`（同文件 `:215,234`）；
- `plugin_status()` 同样存在该窗口（`apps/api/plugins.py:509-521`）。

并发启停恰好发生在两次读取之间时，同一响应会同时携带旧 lifecycle 和新 health。
这违反“生命周期与健康必须来自同一事实快照”的契约。

## 16. 测试、CLI、旧数据与防篡改检查

### 16.1 测试

最终稳定快照执行：

```text
test_rc02_plugin_health_truthfulness.py
test_rc02b_health_api_consistency.py
test_plugin_kernel.py
test_plugin_api.py
test_plugin_write_api.py
→ 150 passed, 1 warning
```

Hermes 新增的 13 项专项测试覆盖静态四入口、旧 `health=OK`、新记录不持久化 health、只读性和 404；
但没有并发竞态用例，因此无法捕获 §15 的混合快照。

### 16.2 CLI

隔离 Root + 隔离 `HOME` 实测：

```text
$ factory plugin health legacy.cli
plugin: legacy.cli | health: NOT_RUNNING | deps_ok: True

$ factory plugin health enabled.cli
plugin: enabled.cli | health: NOT_SUPPORTED | deps_ok: True

$ factory plugin status legacy.cli
plugin: legacy.cli | status: REGISTERED
```

CLI `health` 与 HTTP 实时 health 一致；CLI `status` 和 `list` 不输出 `health` 字段，因此没有额外的健康投影分叉。
CLI 运行前后注册表 SHA-256 不变。

### 16.3 旧持久化 health

手工构造 `status=REGISTERED, health=OK` 的历史注册表记录：

- list/detail/status/health 全部返回 `NOT_RUNNING`；
- `persisted_health_stale=OK` 仅出现在 list/detail/status 的诊断字段；
- `/health` 不读取持久化 health；
- 读取没有改写旧记录。

**旧 `health=OK` 已不能覆盖实时 `NOT_RUNNING`。**

### 16.4 是否通过篡改持久化数据制造通过

- 生产代码中已无注册时写入 `health=OK` 的路径。
- 新注册记录和内置记录均不再包含 `health` 键。
- 测试中唯一写 `health=OK` 的位置是 `scripts/test_rc02b_health_api_consistency.py:154-191`，
  用于在隔离 Root 中模拟历史数据，并验证其被实时值覆盖；这不是为了让实现“通过”。
- 未发现实现通过修改持久化状态来伪造 `NOT_RUNNING` / `NOT_SUPPORTED`。

## 17. 最终裁决

### 已通过

- 原有持久化 `health=OK` 覆盖实时值的问题已修复。
- 静态状态下 list/detail/status/health 四入口健康值一致。
- CLI `plugin health` 与 HTTP health 一致。
- 旧历史记录不会被读取时改写。
- 150 项相关测试通过。
- 代码只读投影未引发注册表写入。

### 阻断 ACCEPTED 的问题

1. **并发一致性未修复**：真实 HTTP list 已复现 `status=ENABLED + health=NOT_RUNNING`
   和反向混合快照。status 与 health 来自不同读取时刻。
2. **缺少竞态回归测试**：新增 13 项测试不能捕获该问题。
3. **字段名不完全统一**：list/detail/status 使用 `health_reason`，`/health` 使用 `reason`；
   内容相同但 schema 不一致，属于非阻断的契约瑕疵。

### 最终结论

**PARTIALLY_ACCEPTED**

静态健康投影和旧持久化数据覆盖问题已正确修复，但并发请求下仍可能返回自相矛盾的 lifecycle/health，
因此不能接受 ACCEPTED。最小收口方式是让 `status`、`lifecycle_state`、`enabled`、`health`
全部取自同一个实时投影快照，并增加确定性的并发混合快照回归测试；随后需重新执行本报告 §14-§16 的验证。

## 18. 生产与 Git 保护补充

- HEAD 仍为 `1b436056e66709e79b815dfd77812e418f4674f8`，stash 为 `0`。
- 工作区条目由第二阶段开始时的 `369` 变为 `370`，新增项为 Hermes 的
  `scripts/test_rc02b_health_api_consistency.py`；本报告仅更新自身。
- Codex 未修改 Hermes 的代码、测试或报告。
- 所有 API 测试使用独立 `/tmp` Root；CLI 测试同时使用独立 `HOME`。
- 受控重跑 150 项测试前后，`~/.factory` 目录 mtime、大小及全量元数据指纹均未变化。
- 并行窗口内 `~/.factory` 曾在 `03:10:03` 出现外部写入（conversation、usage、factory.db）；
  本轮所有 Codex 命令均显式使用 `/tmp` Root/`HOME`，无法将其归因于本次受控验证。该外部并行写入仍应作为环境观察记录。
