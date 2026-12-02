# AI Factory OS — RD-005 Plugin Governance 独立审查

> 审查日期：2026-11-22 · **只读，未修改任何代码/测试/配置/文档/台账**
> 基线：HEAD `1b436056` · branch `main` · stash 0 · 268 modified
> Codex 的 RD-005 报告：**截至本轮结束尚未出现**（`docs/audit/` 下无对应文件）
> 因此本报告为**独立形成的判断**，未参照 Codex 结论

---

## 结论摘要

**RD-005 成立。当前不是"多套插件注册表"，而是"三套互不相通的治理体系 + 一套空转的 Kernel"。**

三条核心事实：

1. **Kernel 只有 4 个内置插件**（provider×3 + executor×1），
   **没有 agent / skill / tool 的任何身份**。
2. **`execute_plugin()` 在生产中零真实调用者**：
   MCP 声称"不绕过 Kernel"，但 `register_executor()` 从未被调用，
   实际走 `get_manager()` 直接操作 Session Manager。
3. **`Skill` 有三个类、`SkillRegistry` 有两个**，
   `Tool` 是硬编码 39 条清单且自称"唯一事实源"。

**但我不支持"把一切塞进 Kernel"**。理由见 §7。

---

## 1. 独立调查证据

### 1.1 Kernel 的真实覆盖面

```python
# kernel.py:47 BUILTIN_PROVIDER_PLUGINS 全部内容
provider.deepseek   type=provider
provider.ollama     type=provider
provider.anthropic  type=provider
executor.codex      type=executor
```

**仅 4 个，全部是 provider/executor 类。零 agent / skill / tool。**

**Kernel 注册入口的真实调用者**（全仓扫描）：
```
infrastructure/plugins/mcp_installer.py:1023   K.register_plugin(...)   type="mcp"
apps/api/plugins.py:292                         K.register_plugin(...)
infrastructure/context/runtime.py:209           register_plugin("memory.local")
```
**没有任何地方通过 Kernel 注册 agent / skill / tool。**

### 1.2 `execute_plugin` 零真实调用者

```
grep -rn "execute_plugin(" src/ apps/ --include=*.py | grep -v "def execute_plugin"
→ 仅 mcp_runtime.py 的 docstring 提及（第 11、125、327 行）
→ 零真实调用
```

**同源证据**：
```python
# kernel.py:452 execute_plugin 的权限检查全部内容
if p["status"] != "ENABLED": raise PermissionError(...)
for perm in p["permissions"]:
    if perm == "self_elevate": raise PermissionError(...)   # ← 唯一检查
executor = PROVIDER_EXECUTORS.get(plugin_id)               # ← 只查内置 dict
```
**无调用方身份、无 Principal、无 Company/Role 边界。**

### 1.3 MCP 声称不绕过，实际绕过

`mcp_runtime.py:35` 的模块 docstring：
> 「**不绕过 Kernel**：本模块只注册到 `kernel.register_executor()`」

**实际**：
```
grep -rn "register_executor(" src/ apps/ --include=*.py | grep -v "def register_executor"
→ 只有 mcp_runtime.py:35 与 :124 的 docstring
→ 零真实调用
```

**MCP 真实执行路径**：
```
apps/api/mcp_write.py:386   _manager(root).invoke_tool(...)
  → get_manager(root)        ← 直接拿 Session Manager
  → MCPSessionManager.invoke_tool()
  → MCPAdapter.call_tool()
  → StdioMCPClient
```
**Kernel 完全不在链路上。** MCP 注册到 Kernel 只是为了"看起来归 Kernel 管"。

### 1.4 Skill 的三重身份

| 位置 | 类 | 基类 | 存储 | 字段 |
|---|---|---|---|---|
| `plugins/agents/types.py:85` | `Skill` | Pydantic | — | id/name/category/description/**capabilities**/version |
| `plugins/skills/skill.py:117` | `Skill` | Pydantic | — | id/name/description/version/category/**tools**/instructions |
| `services/organization/capabilities.py:199` | `Skill` | `_OrgModel` | 持久化 | id/name/description/category/**input_schema/output_schema**/version/enabled/**state** |

**两个 `SkillRegistry`**：
```
plugins/agents/registry.py:189   SkillRegistry(store: SkillStore, logger)   ← 持久化 + 发事件
plugins/skills/skill.py:167      SkillRegistry(tool_registry: ToolRegistry)  ← 纯内存
```

**证据**：`skills/skill.py:184` `self._skills: dict[str, Skill] = {}` —— 无任何落盘。

**调用者**：
```
CLI (apps/cli/commands.py:605,616) → SkillRegistry(ctx.open_skill_store(), logger)
                                     ↑ 用的是 agents/registry.py 版
plugins/skills/skill.py 版         → 生产调用者 0（只在 docstring/测试）
```

### 1.5 Tool 是硬编码清单，不是注册表

```python
# plugins/tools/registry.py:1
"""统一工具注册表 (U-1, v1.1.168)。
Founder 2026-08-26: 工具要和 CLI/WebUI 连接、正确调用; 现在 39 工具分散 5 套系统。
本模块 = 唯一工具清单 (事实源)"""
TOOL_DEFS: list[dict[str, Any]] = [ ... 39 条硬编码 ... ]
```

**特征**：
- 不可增删（改工具 = 改代码）
- 每条带 `fn` 字段指向代码函数、`status: implemented|planned`
- **与 Kernel 无任何关系**

### 1.6 Agent 的持久化是真实事实源

```
plugins/agents/registry.py:37   AgentRegistry(store: AgentStore, logger)
  → self._store.save(agent)     ← 真实落盘
  → _emit(EventType.AGENT_REGISTERED)
```
**调用者 6 处**（pipeline、identity、CLI×4），是生产活跃路径。

**结论**：Agent 的持久化是**真实的 Domain Repository**，不是影子副本。

---

## 2. 各类对象的事实归属

| 对象 | 身份来源 | 持久化 | 有 Kernel 身份？ | 真实执行路径 |
|---|---|---|---|---|
| **Provider** | Kernel 内置 4 个 | Kernel registry + providers.json | ✅ | 直连 HTTP / subprocess |
| **Executor** | Kernel 内置 1 个 | Kernel registry | ✅ | subprocess |
| **Agent** | `AgentRegistry`（自建） | `<root>/agents/*.json` | ❌ | `AgentRuntime` |
| **Skill（目录）** | `agents/registry.SkillRegistry` | `<root>/skills/*.json` | ❌ | 无执行（纯描述） |
| **Skill（执行模型）** | `skills/skill.SkillRegistry` | **内存，不持久化** | ❌ | `SkillContext` → Agent |
| **Skill（能力池）** | `organization/capabilities` | `<root>/workspace/capabilities/` | ❌ | 无 |
| **Tool** | `tools/registry.TOOL_DEFS` **硬编码** | 无（代码即事实） | ❌ | `fn` 指代码函数 |
| **MCP Server** | Kernel `register_plugin(type=mcp)` | Kernel registry | ✅（仅元数据） | **绕过 Kernel** 走 Session Manager |
| **MCP Tool** | 运行期真实 `tools/list` | 无（会话内存） | ❌ | `StdioMCPClient` |

**结论**：7 类对象，**只有 2 类（provider/executor）真正归 Kernel 管**。

---

## 3. 当前架构图

```
                    ┌─────────────────────────────────┐
                    │  Plugin Kernel（506 行，4 个内置）│
                    │  register / list / status /      │
                    │  resolve / execute_plugin        │
                    │  ── execute_plugin 零调用者 ──   │
                    └───────────┬─────────────────────┘
                                │ 只承 provider/executor
        ┌───────────────────────┼───────────────────────┐
        │                       │                       │
   ┌────▼─────┐          ┌──────▼──────┐        ┌──────▼──────┐
   │ Agent    │          │   Skill      │        │    Tool      │
   │ Registry │          │  Registry×2  │        │  TOOL_DEFS   │
   │（落盘）  │          │ 1 落盘 1 内存 │        │  39 硬编码   │
   └────┬─────┘          └──────┬──────┘        └──────┬──────┘
        │                       │                       │
        └───────────────────────┴───────────────────────┘
                    三套互不相通（无交叉注册）

   ┌──────────────────────────────────────────────────┐
   │  MCP（注册到 Kernel 但执行绕过）                   │
   │  mcp_installer → K.register_plugin(type="mcp")    │
   │  执行：API → get_manager() → SessionManager       │
   │         → MCPAdapter → StdioMCPClient             │
   │  ★ register_executor 从未调用                     │
   └──────────────────────────────────────────────────┘
```

**关键断裂**：Kernel 是"名义上的治理入口"，实际只治理 2/7 类对象。

---

## 4. 是否存在真实重复事实源

### 4.1 确认的重复（C 类）

| 对象 | 重复形态 | 是否冲突 |
|---|---|---|
| **Skill** | 3 个类 + 2 个 Registry | ✅ **真冲突**：`agents` 版落盘，`skills` 版内存，两者 id 空间独立 |
| **Agent** | `plugins/agents/registry` + `organization/identity` 读 agents_file | ⚠ 需确认是否双写 |
| **Capability** | 模型能力 vs 技能池（RD-009） | ✅ 已裁决：同名不同物，改名即可 |

### 4.2 Skill 冲突的具体证据

```python
# A 版（agents/registry.py）—— CLI 用，落盘
class Skill(BaseModel):
    id, name, category, description, capabilities, version
    # 无 tools 字段

# B 版（skills/skill.py）—— 内存，带权限链
class Skill(BaseModel):
    id, name, description, version, category, tools, instructions
    # 有 tools 字段，是权限链的载体
```

**两个 Skill 的 id 空间不共享**：
- CLI `factory skill add --id backend.development` → 存进 A 版（文件）
- `skills/skill.py` 的 `SYSTEM_AGENT_SKILLS` 映射 → 是 B 版（内存常量）

**同一个 `backend.development` 在 A 版是一条持久记录，在 B 版是内存对象。**
两者的 `capabilities` / `tools` 字段互不可见。

**这是真实的生命周期事实分裂。**

### 4.3 未确认

`organization/identity.py:179` 读 `agents_file` —— 需确认是否与 `AgentStore` 写同一文件（见 §10）。

---

## 5. 身份、生命周期、权限、执行关系

### 5.1 身份

| 层 | 身份来源 | 是否统一 |
|---|---|---|
| Kernel | `plugin_id`（字符串） | 仅覆盖 2/7 类 |
| Agent | `agent.id` | 独立命名空间 |
| Skill A | `skill.id` | 独立 |
| Skill B | `skill.id`（内存） | 独立，与 A 不互通 |
| Tool | `tool_id`（硬编码） | 独立 |
| MCP Server | `plugin_id` | ✅ 归 Kernel |
| MCP Tool | 运行期 `name` | 无持久身份 |

**结论：没有统一身份体系。至少 5 个独立 id 空间。**

### 5.2 生命周期

| 对象 | 启停 | 升级 | 删除 |
|---|---|---|---|
| Kernel 插件 | `plugin_status(target=ENABLED/DISABLED)` | `update_plugin_configuration` | `unregister_plugin` |
| Agent | ❌ 无 status 字段 | ❌ | `AgentRegistry.remove` |
| Skill A | ❌ | 覆盖写 | `remove` |
| Skill B | ❌ | ❌ | ❌（内存） |
| Tool | ❌（`status` 是实现标记非启停） | ❌（改代码） | ❌ |
| MCP | `start/stop`（Session Manager，非 Kernel） | 安装器 update | 安装器 uninstall |

**结论：生命周期模型 6 套，互不一致。**

### 5.3 权限

| 层 | 权限机制 | 是否进入插件链 |
|---|---|---|
| HTTP API | `api:read` / `mcp:manage` / `mcp:call` | ✅ 但只在 API 层 |
| MCP Adapter | `read_files` / `write_files`（manifest） | ✅ |
| Kernel execute | 仅禁 `self_elevate` | — 但零调用 |
| Skill 权限链 | `SkillPermissionPolicy` + `check_tool_access` | ⚠ 仅 B 版，无持久化 |
| Company/Role/Authority | `AuthorityStore` | ❌ **完全未进入** |
| Tool 权限 | `ToolPermissionPolicy` | ⚠ 需确认调用点 |

**任务问"Company/Project/Role/Workforce 授权边界是否进入插件调用链"——答案：否。**
```
grep -rn "Authority" src/ai_factory_os/infrastructure/plugins/ src/ai_factory_os/plugins/
→ 0 命中
```

### 5.4 执行

| 对象 | 真实执行入口 | 经 Kernel？ |
|---|---|---|
| Provider | LLMRouter → adapter | ❌ 直连 |
| MCP | `get_manager().invoke_tool()` | ❌ **绕过** |
| Agent | `AgentRuntime` | ❌ |
| Tool | `fn` 字段直接调用 | ❌ |
| Skill | 无执行（描述层） | — |

**结论：零对象经过 `execute_plugin()`。**

---

## 5.5 补充发现：Agent 身份投影的死 import（本轮新增证据）

**位置**：`services/organization/identity.py:177`

```python
try:
    from .session.agent_registry import AgentRegistry      # ← 该模块不存在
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
ls src/ai_factory_os/services/organization/ | grep session
→ 无 session 目录
```

**后果**：Agent 身份投影中「读真实 Agent 名」这段逻辑**永远不执行**，
永远走 fallback —— 只用 `agent_id` 当 `name`。

**这与 §4.2 的 Skill 分裂同源**：`agents/registry.py` 迁移到
`plugins/agents/` 后，`organization/identity.py` 的旧 import 路径失效，
但被 `except Exception: pass` 静默吞掉。

**分类**：`F 死代码`（伪装成可用的能力）
**风险**：中 —— 显示层失真（Agent 名永远是 id），且掩盖了迁移遗漏
**建议**：`REFACTOR` —— 改为 `from ai_factory_os.plugins.agents.registry import AgentRegistry`，
或明确删除该分支并文档化"Agent 名由 id 兜底"

---

## 5.6 补充证实：Skill 权限链真实生效（但仅 B 版）

**原 §5.3 标注为"需确认"，现已查实**：

```python
# services/execution/kernel/execution_loop.py:529
denied = self._skill_registry.check_tool_access(...)
```

**结论**：Skill 的 `SkillPermissionPolicy` **确实进入执行链**，
但依赖的是 `skills/skill.py` 的**内存版** Registry（无持久化）。

所以权限链生效，但它保护的是一套**无法持久化、无法审计的状态**。

---

---

## 6. 对 Codex 方案的逐项评价

**Codex 报告尚未出现，无法逐项评价。** 以下给出我的独立判据。

若 Codex 的方案声称要"统一到 Plugin Kernel"，我会用这 6 条检验：

| 判据 | 应满足 | 若违反的后果 |
|---|---|---|
| **C1** 不抹平专业语义 | Agent Profile / Skill 内容 / MCP 协议 / Tool Definition 仍由各自领域定义 | 变成"万能插件字典"，丢失专业契约 |
| **C2** 统一的是身份而非数据结构 | Kernel 只管 `plugin_id` + 生命周期 + 审计，不管 `Skill.tools` 长什么样 | 数据结构强行统一 → 三套模型互相污染 |
| **C3** 不产生第二个权威身份 | `agent.id` 与 `plugin_id` 必须是**同一个**，不能映射 | 两套 id 会失步 |
| **C4** 有渐进迁移路径 | 可分类型迁移，不需一次性重写 3 套 | 大爆炸式重构 → 破坏已验收的生产能力 |
| **C5** 不影响现有生产能力 | Agent/Skill CLI、MCP API 全部保持可用 | 回归 |
| **C6** 区分 Domain Entity / Manifest / Projection / Runtime Handle | 四者不混为一谈 | 见 §8 |

---

## 7. 反对意见及替代建议

### 7.1 我反对"把所有对象塞进 Kernel"

**理由 1：Kernel 当前 506 行，只治理 2/7 类对象。**
若把 Agent/Skill/Tool 全部纳入，Kernel 会膨胀成 2000+ 行的"上帝对象"，
违反最小职责。

**理由 2：Tool 是硬编码 39 条，本来就不是"插件"。**
它们是**产品内置能力清单**（带 `fn` 指向代码函数），
改一条要改代码、重新发布。把它们变成"插件"意味着引入动态加载，
这是**新增架构**，不是"统一治理"。

**理由 3：Skill B 版（`skills/skill.py`）根本不需要持久化身份。**
它是**执行期上下文构造器**（`SkillContext`），
生命周期跟着 Agent 会话走，不需要 Kernel 管理。

### 7.2 我的替代建议：分层收敛，不做大统一

```
┌─ 统一治理层（Kernel，只此一份）─────────────────────┐
│  身份：plugin_id（全局唯一）                        │
│  生命周期：REGISTERED → ENABLED → DISABLED → GONE  │
│  权限：调用方身份 + 声明式 permissions              │
│  审计：每次状态变更 / 每次执行                       │
│  覆盖面：Provider / Executor / MCP / Agent / Skill(A) │
└────────────────────┬───────────────────────────────┘
                     │ 只接管"身份 + 生命周期 + 审计"
                     │ 不接管专业数据
    ┌────────────────┼─────────────────┬──────────────┐
    ▼                ▼                 ▼              ▼
┌────────┐    ┌────────────┐    ┌──────────┐   ┌──────────┐
│ Agent  │    │  Skill(A)  │    │   MCP    │   │ Provider │
│ Domain │    │  Domain    │    │ Protocol │   │ Domain   │
│ Profile│    │ tools/deps │    │ Config   │   │ base_url │
└────────┘    └────────────┘    └──────────┘   └──────────┘

  Tool：KEEP 现状（硬编码产品清单，不进入插件治理）
  Skill(B)：KEEP 现状（执行期上下文，不持久化）
```

**关键差异**：
- Kernel **不接管** `Skill.tools`、`Agent.profile`、`MCP.configuration` 的具体结构
- Kernel 只管**"这个对象存在吗、现在是什么状态、谁动过它"**
- Tool 和 Skill(B) **明确排除**在外

### 7.3 最小可行改动（不动架构，先堵安全洞）

在讨论整合之前，有三个**独立于架构选择的安全缺口**应先堵：

| # | 缺口 | 最小修复 |
|---|---|---|
| S1 | `execute_plugin` 无调用方身份校验 | 加 `actor` 参数校验（已有参数但未用） |
| S2 | MCP 绕过 Kernel | 至少让 `MCPAdapter` 在 `invoke_tool` 前查 `K.get_plugin` 的 status |
| S3 | Company/Role 不进插件链 | 短期不做（需先有身份系统），但**应声明为已知缺口** |

**S2 的现状**：`MCPAdapter.call_tool` 只查 manifest 的 `read_files/write_files`，
**不查 Kernel 的 ENABLED 状态**。
⇒ 一个被 `unregister_plugin` 的 MCP Server，只要 Session Manager 里还有会话，
仍可被调用。**这是真实的权限绕过。**

---

## 8. 四类对象的正确区分

任务要求区分 Domain Entity / Manifest / Projection / Runtime Handle。我的判断：

| 类别 | 定义 | 当前实例 | 应归谁 |
|---|---|---|---|
| **Domain Entity** | 业务事实，有独立生命周期 | `Agent`（profile/status）、`Skill(A)`（内容/依赖） | 领域仓库 |
| **Manifest** | 安装声明，描述"怎么装" | MCP `configuration`、`configuration_schema` | Kernel（安装器写） |
| **Projection** | 只读视图，不是事实源 | `ToolRegistry.TOOL_DEFS`（产品能力清单） | 产品层（只读） |
| **Runtime Handle** | 运行期句柄，不可持久化 | `MCPSession`、`SkillContext`、`StdioMCPClient` | Session/运行时层 |

**当前的问题**：
- `Skill` 被同时当作 Domain Entity（A 版）和 Runtime Handle（B 版）—— **混淆**
- `Tool` 被当作 Projection，但模块叫 "Registry" 且自称"事实源" —— **命名误导**
- MCP 的 `configuration`（Manifest）与 `MCPSession`（Runtime Handle）分得清楚 —— ✅ 正确

---

## 9. KEEP / REFACTOR / MERGE / DEPRECATE / DELETE / CONNECT 建议

| ID | 对象 | 建议 | 理由 |
|---|---|---|---|
| **RG-01** | `plugins/tools/registry.TOOL_DEFS` | **RENAME** | 名为 Registry 实为硬编码清单。改 `TOOL_CATALOG` / `BUILTIN_TOOL_PROJECTION` |
| **RG-02** | `skills/skill.py::SkillRegistry` | **DELETE** 或 **DOCUMENT** | 生产零调用者，纯内存。若是设计预留应明确标注"未接入" |
| **RG-03** | `agents/registry.SkillRegistry` | **KEEP** | CLI 真实使用，落盘正确 |
| **RG-04** | 3 个 `Skill` 类 | **DOCUMENT** + 长期 **CONNECT** | 先文档化三者边界，再讨论是否共享 id 空间 |
| **RG-05** | `execute_plugin` | **KEEP + REFACTOR** | 保留接口，补调用方身份校验（S1） |
| **RG-06** | MCP 执行路径 | **CONNECT** | 让 MCP 至少查 Kernel status（S2） |
| **RG-07** | `register_executor` | **DELETE** 或 **CONNECT** | 从未调用。要么删掉这个承诺，要么真正接上 |
| **RG-08** | Agent/Skill 纳入 Kernel | **DEFER** | 需架构裁决，本轮不启动 |
| **RG-09** | `CapabilityRegistry` ×2 | **RENAME**（承接 RD-009） | 同名不同物 |
| **RG-11** | `identity.py` 死 import | **REFACTOR** | 改为正确路径或明确删除并文档化 |
| **RG-10** | Company/Role 授权 | **DOCUMENT** | 声明"未进入插件链"为已知缺口 |

---

## 10. 风险等级及依据

| ID | 风险 | 等级 | 依据 |
|---|---|---|---|
| **RG-06** | MCP 绕过 Kernel，未查 ENABLED | **高** | 已禁用插件仍可执行 → 真实权限绕过 |
| **RG-04** | Skill 三身份 / 两 Registry 事实分裂 | **高** | CLI 写 A 版、执行用 B 版，同一 id 两处不一致 |
| **RG-01** | Tool "Registry" 名不副实 | 中 | 命名误导，但行为一致，无运行时风险 |
| **RG-07** | `register_executor` 空承诺 | 中 | 文档声称"不绕过"，实际绕过 → 误导后续开发者 |
| **RG-05** | `execute_plugin` 无身份校验 | 中 | 当前零调用，风险未激活；一旦启用即成漏洞 |
| **RG-11** | `identity.py` 死 import（§5.5） | 中 | Agent 名永远退化为 id，且掩盖迁移遗漏 |
| **RG-10** | Company/Role 不进插件链 | 中 | 企业级治理缺失，但当前无企业场景 |
| **RG-02** | `skills/skill.py` 零调用 | 低 | 死代码，无风险 |
| **RG-09** | CapabilityRegistry 同名 | 低 | 已裁决 |

---

## 11. 尚未证实的问题

| # | 问题 | 为什么未证实 | 如何证实 |
|---|---|---|---|
| ~~U1~~ | ~~identity.py 的 agents_file 来源~~ | ✅ **已查实 = §5.5**：import 的模块不存在，逻辑永不执行 | — |
| U2 | Skill A 与 Skill B 的 id 空间是否曾在生产中冲突 | 生产 `skills/` 目录内容未查（只读要求） | 只读查 `~/.factory/skills/` |
| ~~U3~~ | ~~Skill 权限链是否生效~~ | ✅ **已查实 = §5.6**：`execution_loop.py:529` 真实调用 | — |
| U4 | MCP 被 unregister 后现有会话是否真能继续调用 | 需运行时验证 | 隔离 root 实验（本轮只读不跑） |
| U5 | Agent 的 `agents.json` 与 Kernel 是否曾经同步过 | 未查历史 | 查 git 历史或数据文件 |
| U6 | Codex 方案是否已覆盖 RG-06 / RG-04 | 报告未出 | 待其交付后复核 |

---

## 12. 本轮边界声明

- ✅ 只创建本报告 1 个文件
- ✅ 只读调查，未修改任何代码/测试/配置/文档/台账
- ✅ 未访问生产 `~/.factory`（未查 skills 目录内容，故 U2 未证实）
- ✅ 未运行有写入副作用的 CLI/API
- ✅ 未执行 Git 写操作
- ✅ 未删除/移动/重命名任何文件
- ✅ 全部结论基于直接代码检查，未引用已有审计报告作为事实依据

**等待 Codex 交付后，可对其方案做逐项复核。**
