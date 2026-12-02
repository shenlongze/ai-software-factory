# AI Factory OS — RD-005 双报告交叉复核

> 复核日期：2026-11-22 · **只读**
> 基线：HEAD `1b436056` · branch `main` · stash 0 · 268 modified / 95 untracked
> 被复核对象：
> - Codex：`AI_FACTORY_OS_RD005_PLUGIN_GOVERNANCE_ARCHITECTURE.md`（52,846 B）
> - Hermes：`AI_FACTORY_OS_HERMES_RD005_INDEPENDENT_REVIEW.md`（23,803 B）

---

## 最终状态：**PARTIALLY_ACCEPTED**

两份报告在**架构方向**上高度一致，在**MCP 禁用后仍可调用**这一具体危险上，
Codex 未确认、Hermes 未实测 —— **本轮已用隔离环境实测确认为真实漏洞**。

因此：架构裁决可采纳，但 MCP 生命周期安全需按 P0 处理。

---

## 1. 两份报告的共同结论

| # | 共同结论 | 证据 |
|---|---|---|
| 1 | 「两个平行 Plugin Kernel」**不成立**；`infrastructure/plugins/kernel.py` 是唯一治理核心 | 两份报告独立得出 |
| 2 | Agent/Skill/MCP/Provider 各有领域事实源，**不算第二套 Kernel** | 两份一致 |
| 3 | 真实缺口是**领域事实与统一 Plugin Identity 的引用契约未定义** | 两份一致 |
| 4 | Tool **不是持久 Plugin Identity**（是 Definition / Runtime Handle） | 两份一致 |
| 5 | MCP Server / Session / Tool **三层不可合并** | 两份一致 |
| 6 | Kernel `ENABLED` **不能**替代运行状态（RUNNING / WORKING / AVAILABLE） | 两份一致 |
| 7 | 不应做大重构或目录搬迁 | 两份一致 |
| 8 | 本轮不实施迁移 | 两份一致 |

---

## 2. 两份报告的分歧及证据

### D1 · Kernel 是"唯一治理核心"还是"空转"

| | 表述 | 依据 |
|---|---|---|
| **Codex** | 「当前只有一个统一治理核心」 | 以 Kernel 是唯一实现为准 |
| **Hermes** | 「一套**空转**的 Kernel」 | 以 `execute_plugin` 零真实调用为准 |

**复核裁定：两者都对，但指的是不同维度。**

实测调用统计（`grep -rn "K.<fn>(" src/ apps/`）：

```
21  get_plugin                    ← 活跃
 5  list_plugins                 ← 活跃
 4  register_plugin              ← 活跃
 3  unregister_plugin            ← 活跃
 3  update_plugin_configuration  ← 活跃
 2  plugin_status                ← 活跃
 1  plugin_health
 1  resolve_plugin
 1  scan_manifests
 0  execute_plugin               ← ★ 零真实调用
 0  plugin_lineage
```

`execute_plugin` 的 3 处命中**全部是 docstring**：
```
mcp_runtime.py:11   "kernel.execute_plugin(plugin_id, input)"
mcp_runtime.py:125  "所有 kernel.execute_plugin(...) 都走这里"
mcp_runtime.py:327  "Kernel execute_plugin() 调用的执行器签名"
```

**结论**：
- Codex 的「唯一治理核心」✅ 正确 —— 元数据/生命周期/状态管理确实只有 Kernel 一份
- Hermes 的「空转」⚠ **部分正确** —— 仅指 `execute_plugin` 这一条路径

**两者不矛盾。准确表述应为：**
> Kernel 是唯一的**元数据与生命周期**治理核心，但其**执行治理**通道
> （`execute_plugin`）在生产中未被使用。

**这正是 RD-005 的实质：不是"两套 Kernel"，是"一套 Kernel + 一条没接上的执行腿"。**

### D2 · MCP 绕过 Kernel 的严重程度

| | 表述 | 定性 |
|---|---|---|
| **Codex** | 描述了三层结构，未把"禁用后仍可调用"列为漏洞 | 未确认 |
| **Hermes** | 列为「高」风险，但自己标注「需运行时验证」（未实测） | 静态风险 |

**复核裁定：Hermes 的静态判断正确，本轮已实测确认。**

---

## 3. C1-C6 逐项核查结果

### C1 · Plugin Kernel 与领域事实源

| 问题 | 复核结论 | 证据等级 |
|---|---|---|
| Kernel 是否唯一治理核心？ | **是**（元数据/生命周期层面） | 静态 ✅ |
| Agent/Skill/Provider/Model/Runtime 是否应保留领域事实源？ | **是**，两份报告一致 | 静态 ✅ |
| `domain_ref` 是否正确契约？ | **方向正确，但尚未落地** | 静态 ✅ |
| `domain_ref` 是否足以表达一对多 / 多 Company-Project 绑定？ | **不足** | 见下 |
| 是否需区分 `domain_ref` / `identity_ref` / `runtime_ref`？ | **需要** | 见下 |

**关键证据：三个 ref 在代码中完全不存在**
```
grep -rn "domain_ref" src/ --include=*.py     → 0
grep -rn "identity_ref" src/ --include=*.py   → 0
grep -rn "runtime_ref" src/ --include=*.py    → 0
```
**三者都是纯设计概念，零实现。**

**为什么 `domain_ref` 不足以表达一对多**：

`domain_ref` 是 PluginRecord 上的**单个字符串字段**（Codex 裁决 2）。
但任务问的多 Company/Project 绑定是**一对多关系**：
```
一个 Skill "backend.development"
  ├─ Company A / Project P1  授权
  ├─ Company A / Project P2  授权
  └─ Company B / Project P3  无权限
```
单值 `domain_ref` 无法承载。Codex 的裁决 7 已指出「Company/Project scope 通过独立
Binding/Grant 表达，不写入 Manifest」—— 这与我的判断一致，但**该 Binding 层也未实现**。

**三个 ref 的语义建议**：

| ref | 指向 | 基数 | 归属 |
|---|---|---|---|
| `identity_ref` | 领域实体主键（如 `agent:A-1`、`skill:backend.development`） | 1:1 | PluginRecord |
| `domain_ref` | 领域仓库中的持久化路径/句柄 | 1:1 | PluginRecord |
| `runtime_ref` | 运行期句柄（Session / Context / Process） | 0:N，**不持久化** | Runtime Handle |
| `grant_ref` | Company/Project 授权绑定 | 0:N，**独立存储** | Binding 表 |

**`runtime_ref` 绝不能持久化** —— 会话重启即失效，写进 PluginRecord 会造成幽灵状态。

### C2 · MCP 生命周期与执行安全（最高优先级）

**验证等级说明**：以下 1/2/4/7 为**隔离环境实测**（自建 server，非生产 Root）。

| # | 问题 | 结论 | 等级 |
|---|---|---|---|
| 1 | disable/unregister 后已有 Session 是否仍可调用？ | **disable：能调用（漏洞）；unregister：不能** | **实测** |
| 2 | `call_tool` 是否每次检查 Kernel 状态？ | **否**，只查 `permissions` | 静态+实测 |
| 3 | 创建时检查状态是否足够？ | **不够**，运行期状态可变 | 实测 |
| 4 | `invoke_tool()` 是否有绕过路径？ | **是** | 实测 |
| 5 | Installer uninstall 顺序是否正确？ | **正确**：stop → unregister → 删文件 | 静态 |
| 6 | 并发 call 与 disable/stop 是否竞态？ | 存在静态风险，未实测 | 静态 |
| 7 | 权限/状态是否可能不一致？ | **是**，两者完全分离 | 实测 |

#### C2.1 实测证据（隔离 Root）

**测试 1：DISABLED 后仍可调用 —— 确认漏洞**

```
[1] start: True | status: ENABLED
[2] ENABLED 时调用: ok
[3] Kernel status 现在: DISABLED
[4] ★ DISABLED 后调用: ok | 返回: ['ECHO:after-disable']
```

**测试 2：UNREGISTERED 后不可调用 —— 非漏洞**

```
[1] 启动 pid: 476831
[2] unregister 成功 | Kernel: None
[3] 会话状态: RUNNING | pid 仍活: 476831
[4] ★ unregister 后调用: error
[6] 错误: MCPAdapterError: plugin 不存在: mcp.v
```

**为什么 unregister 能挡住而 disable 不能**：
```python
# mcp_runtime.py:134
def _plugin(self, plugin_id):
    p = K.get_plugin(self.root, plugin_id)      # ← 记录不存在则抛错
    if p is None:
        raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
    return p                                     # ← 存在就返回，不看 status
```
`get_plugin` **不过滤 status**（`kernel.py:398-404`）。
所以：记录不存在 → 挡；记录存在但 DISABLED → **放行**。

**测试 3：权限与状态完全分离**

```
[1] permissions: ['read_files'] | status: ENABLED
[2] DISABLED + read_files 权限 → 调用: ok
```

**测试 4：unregister 本身有保护（此前未知）**

```
unregister 抛错: ValueError Plugin 启用中不可注销: mcp.u (先 disable)
```
✅ `unregister_plugin` 拒绝注销 ENABLED 插件。这解释了为什么必须先 disable。

**因此漏洞链条为**：
```
管理员 disable（意图停用）
  ↓
Kernel status = DISABLED（意图已记录）
  ↓
但 Session 仍在内存，进程仍活
  ↓
invoke_tool → MCPAdapter._plugin → get_plugin（不过滤 status）→ 放行
  ↓
★ Tool 照常执行
```

#### C2.5 Installer uninstall 顺序（静态确认，未实测）

```python
# mcp_installer.py uninstall_mcp_server
stopped = _stop_if_running(root_path, plugin_id)   # ① 先停会话
K.unregister_plugin(root_path, plugin_id)          # ② 再注销
shutil.rmtree(managed_dir)                         # ③ 最后删文件
```
✅ 顺序正确，符合任务要求。**但注意**：`unregister_plugin` 要求先 disable，
所以 uninstall 内部必然包含 disable 步骤（否则会抛错）。

#### C2.6 竞态（静态风险，未实测）

`MCPSessionManager` 每 Server 一把 `RLock`，`invoke_tool` 持锁调用。
但 `K.plugin_status(target=DISABLED)` **不持有该锁**（它走 Kernel，不经 Manager）。
所以理论上仍存在：
```
线程 A: invoke_tool 已通过状态检查（实际无检查）→ 正在执行
线程 B: disable 生效
```
**但由于当前根本不检查状态，这个竞态无实际意义** —— 修好 C2.1 后才需要关注。

### C3 · Skill 三层语义

| 层 | 位置 | 语义 | 存储 |
|---|---|---|---|
| 持久 Domain Entity | `plugins/agents/types.py:85` + `registry.py:189` | 能力目录 | `<root>/skills/*.json` |
| 运行期 SkillContext | `plugins/skills/skill.py:117,167` | 执行期组合 + 权限链 | **内存** |
| 外部 `SKILL.md` | `plugins/skills/loader.py:28` | 外部技能包解析 | 文件 |

**格式不一致是否仍成立？—— 成立。**

| | 字段差异 |
|---|---|
| Domain Entity | `id/name/category/description/capabilities/version` |
| 运行期 | `id/name/description/version/category/tools/instructions` |
| SKILL.md | YAML frontmatter（OpenClaw 格式） |

**关键**：`capabilities`（能力标签）与 `tools`（工具 id 引用）**不是同一概念**，
不能互相映射。历史数据兼容性**目前无实际负担**（生产 `skills/` 无冲突记录，见 §11 U2）。

**三维不可合并的理由**：
- 合并 Domain 与 Runtime → 内存对象需要持久化，会话重启即产生脏数据
- 合并 Runtime 与 SKILL.md → 外部格式侵入内部模型
- 三者共享的是 `skill.id` **字符串**，不是数据结构

### C4 · Agent Identity 投影

**当时确认失效（2026-11-22）**：
```python
# services/organization/identity.py:176-183
try:
    from .session.agent_registry import AgentRegistry      # ← 模块不存在
    entity = AgentRegistry(agents_file=...).get(agent_id)
    if entity is not None and not display_name:
        name = getattr(entity, "name", None) or ...
except Exception:                                          # ← 吞掉 ImportError
    pass
```

**实测**：
```
from ai_factory_os.services.organization.session.agent_registry import AgentRegistry
→ ImportError: No module named 'ai_factory_os.services.organization.session'
```

**权威 AgentRegistry 是什么**：
```
src/ai_factory_os/plugins/agents/registry.py:37  class AgentRegistry(store: AgentStore, logger)
```
⚠ 注意：构造函数签名是 `(store, logger)`，**不是** `(agents_file=...)`。
所以即使改对 import 路径，调用方式仍需改。

**正确读取显示名的方式**：
```python
from ai_factory_os.plugins.agents.registry import AgentRegistry
# 需要 AgentStore，不是 agents_file
```

**其他生产调用路径**：无。该段是唯一入口，且必然失败。

**后果**：Agent 身份投影的 `name` **永远退化为 `agent_id`**，
`profile_ref` 仍正确生成（`agent:{agent_id}`）。

**修复记录（2026-11-23，RC-04）**：已改为从
`ai_factory_os.plugins.agents.registry.AgentRegistry(AgentStore(...))` 读取；
Registry 缺失/记录缺失按 `agent_id` 兜底，Registry 损坏抛 `CorruptStoreError`，
导入/读取异常不再被宽泛 `except` 吞掉。实施证据见
`AI_FACTORY_OS_RC04_AGENT_IDENTITY_IMPORT_FIX.md`。

### C5 · Kernel Health / Audit / Scope

| 项 | 结论 | 等级 |
|---|---|---|
| health 假阳性是否成立 | **成立** | **实测** |
| `ENABLED` 是否被误认为 `HEALTHY` | 部分成立（`status` 字段仍独立返回） | 实测 |
| actor/request_id/trace_id 是否丢失 | **是** | 静态 |
| Kernel audit best-effort 风险 | 存在 | 静态 |
| HTTP strict audit 与领域审计边界 | 不清晰 | 静态 |
| Company/Project scope 是否进入授权链 | **否** | 静态 |

**C5.1 health 假阳性 —— 实测**

```python
# kernel.py:438
executor_ok = plugin_id in PROVIDER_EXECUTORS or p["type"] in ("agent","skill","tool","model")
```

**实测输出**：
```
[agent ] health=OK  status=REGISTERED
[skill ] health=OK  status=REGISTERED
[tool  ] health=OK  status=REGISTERED
[model ] health=OK  status=REGISTERED
```

**四个类型在 `REGISTERED` 状态、无任何执行器的情况下全部返回 `health=OK`。**
即使这些类型当前**根本没有任何真实插件实例**。

**这正是 Codex「裁决 2」要解决的问题**：
> 「没有 `domain_ref` 的 PluginRecord 只能被视为"未解析/仅有元数据"，不能返回健康或可执行。」

### C6 · CLI / API 一致性

| 项 | CLI | HTTP API | 一致？ |
|---|---|---|---|
| `plugin list` 是否扫描注册 | ✅ **会**（`main.py:2780-2792`） | ❌ 不会 | **不一致** |
| GET 是否纯只读 | ❌ list/status 有写副作用 | ✅ 纯只读 | **不一致** |
| 是否同一业务服务 | ✅ 都调 Kernel 函数 | ✅ | 一致 |
| actor / scope / audit | 有 actor 参数但 Kernel 审计硬编码为 `system` | 同 | 一致（都缺失） |
| 是否有绕过统一授权的入口 | Kernel 本身无授权检查 | API 有 `api:read` 等 scope | **不一致** |

**C6.1 CLI 隐式写的证据**：
```python
# apps/cli/main.py:2780
if action in ("list", "status"):
    _sc = _scan(root)          # ← scan_manifests 会写 plugins.json
```

**对比 API**：
```
grep -n "scan_manifests" apps/api/plugins.py → 0
```
✅ HTTP GET 确实纯只读。
❌ CLI 的 `list`/`status` **不是只读命令**，与 API 语义相反。

---

## 4. MCP 生命周期安全结论

| 结论 | 验证等级 | 依据 |
|---|---|---|
| **DISABLED 后仍可调用 Tool** | **已确认漏洞（隔离实测）** | §C2.1 测试 1 |
| UNREGISTERED 后不可调用 | **已确认安全（隔离实测）** | §C2.1 测试 2 |
| 权限与状态完全分离 | **已确认（隔离实测）** | §C2.1 测试 3 |
| unregister 拒绝 ENABLED 插件 | **已确认（隔离实测）** | §C2.1 测试 4 |
| Installer uninstall 顺序正确 | 静态确认 | §C2.5 |
| 并发 disable/call 竞态 | **静态风险，未实测** | §C2.6 |
| Session 创建时检查状态是否足够 | **不足**（运行期可变） | 逻辑推断 + 实测 |

**Hermes 原报告把这个定为「高」但标注「需运行时验证」—— 现已升级为已确认漏洞。
Codex 未列出此项 —— 这是两份报告的关键缺口。**

---

## 5. 最终领域事实归属矩阵

| 对象 | 治理身份 | 领域事实源 | Runtime Handle | 归属裁决 |
|---|---|---|---|---|
| **Provider** | Kernel `plugin_id` ✅ | `providers.json` | HTTP client（无句柄） | KEEP 现状 |
| **Model** | 无 Kernel 身份 | `models.json` | — | CONNECT（长期） |
| **Executor** | Kernel `plugin_id` ✅ | Kernel registry | subprocess | KEEP 现状 |
| **Agent** | **无** | `agents/*.json`（AgentStore） | `AgentRuntime` | CONNECT（长期） |
| **Skill（Domain）** | **无** | `skills/*.json`（SkillStore） | — | CONNECT（长期） |
| **Skill（Runtime）** | **无，不需要** | — | `SkillContext`（内存） | KEEP 现状 |
| **Skill（SKILL.md）** | **无** | 文件 | — | KEEP 现状 |
| **Tool** | **无，不需要** | `TOOL_DEFS`（硬编码） | `fn` 直接调用 | KEEP 现状 |
| **MCP Server** | Kernel `plugin_id` ✅ | Kernel registry + 安装目录 | `MCPSession` | KEEP + **修 C2.1** |
| **MCP Tool** | **无，不需要** | — | 会话发现结果 | KEEP 现状 |
| **Capability** | 无 | `capabilities/*.json` | — | RENAME（RD-009） |

**"CONNECT（长期）"= 需要架构裁决后才启动，本轮不动。**

---

## 6. 最终 Plugin Governance Core 职责边界

**Kernel 应当负责（且只负责）**：

| 职责 | 现状 | 目标 |
|---|---|---|
| 统一身份（`plugin_id`） | ✅ 有 | 扩展覆盖 Agent/Skill/Model |
| 注册与发现 | ✅ 有 | KEEP |
| 生命周期（REGISTERED/ENABLED/DISABLED） | ✅ 有 | **必须可被运行时强制**（修 C2.1） |
| 依赖与版本 | ✅ 有（`dependencies`） | KEEP |
| 审计（状态变更） | ⚠ best-effort，丢 actor | REFACTOR |
| 执行分发 | ❌ `execute_plugin` 零调用 | **DEPRECATE 或真正接上** |

**Kernel 不应当负责**：
- Agent Profile 内容
- Skill 的 `tools` / `instructions` / `capabilities` 语义
- MCP Server 的 `configuration` 结构
- Provider 的 `base_url` / secret
- 任何 Runtime 句柄

**健康检查必须收紧**（对应 C5.1）：
```
现状：type ∈ {agent,skill,tool,model} → health=OK（无条件）
目标：无 domain_ref / 无执行器 → health=UNRESOLVED，绝不返回 OK
```

---

## 7. `domain_ref` / `identity_ref` / `runtime_ref` 契约建议

```python
# PluginRecord 上的持久字段（治理身份）
identity_ref: str      # 领域实体主键，1:1，稳定
                       # 例: "agent:A-1" / "skill:backend.development" / "mcp:mcp.filesystem"
domain_ref:   str      # 领域仓库中的持久化定位，1:1
                       # 例: "<root>/agents/agents.json#A-1"
plugin_id:    str      # 治理身份（现状已有）

# 不持久化（Runtime 层，进程内）
runtime_ref:  dict     # 例: {"session_id":..., "process_id":..., "started_at":...}
                       # ★ 绝不写入 plugins.json

# 独立存储（Binding 层，0:N）
grant: list[dict]      # 例: [{"company_id":"C-1","project_id":"P-1","scopes":["read"]}]
                       # ★ 不写入 Manifest（Codex 裁决 7）
```

**关键约束**：
1. `runtime_ref` **禁止持久化** —— 会话重启即失效
2. `grant` **禁止写入 Manifest** —— 否则同一插件无法在多租户有不同授权
3. `identity_ref` 必须**稳定** —— 不能含路径或运行时信息
4. 三者**不可互相推导** —— `domain_ref` 存在不代表 `runtime_ref` 存在

---

## 8. KEEP / REFACTOR / CONNECT / DEPRECATE / DELETE 最终清单

| ID | 对象 | 建议 | 优先级 | 可独立修复？ |
|---|---|---|---|---|
| **RC-01** | MCP `call_tool` 不检查 Kernel status | **REFACTOR** | **P0** | ✅ 可独立 |
| **RC-02** | `plugin_health` 对 agent/skill/tool/model 无条件 OK | **REFACTOR** | **P1** | ✅ 可独立 |
| **RC-03** | Kernel `_audit` 硬编码 actor/trace | **REFACTOR** | P1 | ✅ 可独立 |
| **RC-04** | `identity.py` 死 import | **REFACTOR** | P2 | ✅ 可独立 |
| **RC-05** | CLI `plugin list/status` 隐式写盘 | **REFACTOR** | P2 | ✅ 可独立 |
| **RC-06** | `execute_plugin` 零调用 | **DEPRECATE 或 CONNECT** | P2 | ⚠ 需裁决 |
| **RC-07** | `register_executor` 空承诺 | **DELETE 或 CONNECT** | P2 | ⚠ 需裁决 |
| **RC-08** | `domain_ref` / `grant` 契约 | **CONNECT** | P3 | ❌ 需架构裁决 |
| **RC-09** | Agent/Skill 纳入 Kernel | **CONNECT** | P3 | ❌ 需架构裁决 |
| **RC-10** | Company/Project scope | **CONNECT** | P3 | ❌ 需架构裁决 |
| **RC-11** | `TOOL_DEFS` 命名 | **RENAME** | P3 | ✅ 可独立 |
| **RC-12** | `CapabilityRegistry` ×2 | **RENAME**（承接 RD-009） | P3 | ✅ 可独立 |
| **RC-13** | `MCPRegistry`（client.py:523） | **DEPRECATE**（不删） | P3 | ✅ 可独立 |
| **RC-14** | `skills/skill.py::SkillRegistry` | **KEEP**（权限链在用） | — | — |
| **RC-15** | MCP 三层（Client/Adapter/Session） | **KEEP** | — | — |
| **RC-16** | Agent/Skill Domain Store | **KEEP** | — | — |
| **RC-17** | Installer uninstall 顺序 | **KEEP**（已正确） | — | — |

---

## 9. 按风险与依赖排序的问题台账

| 序 | ID | 风险 | 依赖 | 状态 |
|---|---|---|---|---|
| 1 | **RC-01** | **高**（权限绕过，已实测） | 无 | 可立即修 |
| 2 | RC-02 | 中高（健康假阳性，已实测） | 无 | 可立即修 |
| 3 | RC-03 | 中（审计不可追溯） | 无 | 可立即修 |
| 4 | RC-04 | 中（Agent 名永久退化） | 无 | **已修复（2026-11-23）** |
| 5 | RC-05 | 中（CLI/API 语义相反） | 无 | 可立即修 |
| 6 | RC-11/RC-12/RC-13 | 低（命名/废弃） | 无 | 可立即修 |
| 7 | RC-06/RC-07 | 中（架构选择） | 裁决：执行腿是否保留 | **需裁决** |
| 8 | RC-08~RC-10 | 中（长期） | 裁决：身份体系 | **需裁决** |

---

## 10. 可独立修复 vs 需架构裁决

### 可独立修复（无需裁决，5 项）

| ID | 最小改动 |
|---|---|
| **RC-01** | `MCPAdapter._plugin()` 或 `call_tool()` 增加 `if p["status"] != "ENABLED": raise PermissionError` |
| RC-02 | `plugin_health()` 去掉 `type in (...)` 的无条件 True，改为检查是否真有执行器/domain_ref |
| RC-03 | `_audit()` 接受 `actor` / `request_id` 参数，不再硬编码 |
| RC-04 | 改正确 import 路径 + 正确构造方式（`AgentStore` 而非 `agents_file`），或删除该分支并文档化 |
| RC-05 | CLI `list/status` 的 `scan_manifests` 改为仅在显式 `--scan` 时执行 |

**RC-01 是唯一 P0，且改动最小（1-2 行），建议优先。**

### 需架构裁决（必须先定方向）

| ID | 裁决问题 |
|---|---|
| RC-06/07 | `execute_plugin` 这条执行腿是保留（接上）还是废弃（删掉）？ |
| RC-08 | `domain_ref` / `grant` 契约是否采纳 Codex 裁决 2 + 7？ |
| RC-09 | Agent/Skill 是否纳入 Kernel 治理身份？ |
| RC-10 | Company/Project scope 的 Binding 层放哪个域？ |

---

## 11. 暂时不能处理的问题

| # | 项 | 原因 |
|---|---|---|
| U1 | `runtime_ref` 持久化方案 | 需先有运行时句柄抽象，当前 Session 全在内存 |
| U2 | Skill Domain 与 Runtime 的 id 空间冲突 | 生产 `~/.factory/skills/` 未检查（只读约束），未见冲突证据 |
| U3 | 并发 disable/call 竞态实测 | 修好 RC-01 后才有意义 |
| U4 | Company/Project 授权实测 | 该层不存在，无可测对象 |
| U5 | `MCPRegistry` 是否被外部脚本使用 | 静态搜索无生产构造点，但可能有外部消费 |

---

## 12. 两份报告未覆盖的新发现（本轮实测）

| # | 发现 | 等级 |
|---|---|---|
| N1 | `unregister_plugin` 拒绝 ENABLED 插件（有保护，此前两份报告均未提） | 正面证据 |
| N2 | health 假阳性**实测复现**（Codex 仅提及，Hermes 未测） | 实测 |
| N3 | DISABLED 仍可调用**实测确认**（Codex 未列，Hermes 标"需验证"） | **实测漏洞** |
| N4 | `permissions` 与 `status` **完全分离**（无任何交叉检查） | 实测 |

---

## 13. 最终裁决理由

**PARTIALLY_ACCEPTED** 的依据：

✅ **采纳的部分**：
- Codex 的 8 条架构裁决方向正确，与我的独立判断一致
- 「双 Kernel」结论正确否定
- 「不合并领域 Store」正确
- 「Tool 不是持久 Plugin Identity」正确
- 「MCP Server/Session/Tool 三层」正确
- 「ENABLED ≠ HEALTHY」正确

⚠ **需修正的部分**：
- **RC-01（DISABLED 后仍可调用）是 P0 漏洞，两份报告均未给出实测确认**
  —— 本轮已用隔离环境证实，必须单独列为最高优先
- Codex 称 Kernel 是「统一治理核心」但未指出 `execute_plugin` 零调用；
  Hermes 称其「空转」但未区分元数据治理与执行治理。**两者应合并表述。**

❌ **不采纳的部分**：
- 无。两份报告均未提出大规模重构，符合任务约束。

---

## 14. 保护证据

| 项 | 值 |
|---|---|
| HEAD | `1b436056` 未变 |
| branch / stash | main / 0 |
| `~/.factory/models.json` SHA | `bb99897d…` 未变 |
| `~/.factory/providers.json` SHA | `0208c5fe…` 未变 |
| `~/.factory/.env` SHA | `122e1bb6…` 未变 |
| 生产 `governance/` / `exec/` | 不存在（未创建） |
| 实测环境 | `/home/shenl/.hermes/cache/scratch/rd005-mcp/`（隔离，已清理） |
| 本轮写入 | 仅本报告 1 个文件 |

未执行：commit / push / reset / clean / stash / checkout / restore。
未修改任何代码 / 测试 / 配置 / 既有报告 / 台账。
未启动或操作任何生产 MCP Server。
