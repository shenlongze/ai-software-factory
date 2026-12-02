# AI Factory OS 冗余问题台账

> 审计日期：2026-11-22 · 只读审计，未修改任何代码
> 基线：HEAD `1b436056` · branch `main` · stash 0 · 267 modified + 85 untracked

## 分类代号

`A` 完全重复 · `B` 职责重叠 · `C` 重复事实源 · `D` 重复入口 · `E` 历史遗留 · `F` 死代码 · `G` 命名冲突 · `H` 空壳结构 · `I` 必要分层（不清理）

## 建议代号

`KEEP` `RENAME` `MERGE` `MIGRATE` `DEPRECATE` `DELETE` `REFACTOR` `DOCUMENT`

---

## 台账总览

| ID | 领域 | 分类 | 简称 | 建议 | 优先级 |
|---|---|---|---|---|---|
| RD-001 | MCP | F | SessionManager 双套调工具/列工具方法 | DELETE | P1 |
| RD-002 | MCP | B | 探活逻辑三处各写一遍 | MERGE | P1 |
| RD-003 | Storage | A | 15 个 store.py 各自实现原子写 | REFACTOR | P2 |
| RD-004 | Plugin | H | 10 个空壳目录 | DELETE | P1 |
| RD-005 | Plugin | C | `plugins/` 与 `infrastructure/plugins/` 两套命名空间 | MIGRATE | P0 |
| RD-006 | LLM | E | ProviderSelector / CostAwareSelector 与 LLMRouter 并存 | DEPRECATE | P2 |
| RD-007 | Compatibility | E | compat_aliases 65 条别名，消费方已全迁 | DEPRECATE | P2 |
| RD-008 | Organization | F | `_factory_org_pkg_dir()` 恒返回 True | DELETE | P2 |
| RD-009 | Organization | G | 两个 `CapabilityRegistry` 同名不同物 | RENAME | P1 |
| RD-010 | Project | B | 两个 `project_adoption.py` | DOCUMENT | P1 |
| RD-011 | Contracts | C | `Project`/`Company`/`Role` 在 contracts 与 services 双定义 | DOCUMENT | P1 |
| RD-012 | MCP | I | Client/Adapter/SessionManager 三层 | KEEP | — |
| RD-013 | Execution | I | ExecutionService / ExecutionRunner / Dispatcher 分工 | KEEP | — |
| RD-014 | CLI | I | CLI `json.dumps` 是 stdout 输出非写盘 | KEEP | — |
| RD-015 | Governance | **C** | 两个 `ApprovalStore` 读写同一文件 | MERGE | **P0** |

---

## RD-001 · MCPSessionManager 双套调用方法

**领域**：MCP
**分类**：F 死代码
**文件**：`src/ai_factory_os/infrastructure/plugins/mcp_session_manager.py`

| 方法 | 行 | 是否启动进程 | 外部生产调用者 |
|---|---|---|---|
| `call_tool` | 451 | ✅ 会自启 | **0** |
| `list_tools` | 355 | ✅ 会自启 | **0** |
| `invoke_tool` | 383 | ❌ 不自启 | `apps/api/mcp_write.py:386` |
| `peek_tools` | 310 | ❌ 只读 | `apps/api/mcp_read.py:246` |

**证据**：
```
grep -rn "\.call_tool(" src/ apps/ --include=*.py | grep -v "client.py\|mcp_runtime.py"
→ 仅命中 mcp_session_manager.py 自身 440、466 行（内部自引用）

grep -rn "\.invoke_tool(" → apps/api/mcp_write.py:386（唯一，真实使用）
grep -rn "\.peek_tools(" → apps/api/mcp_read.py:246（唯一，真实使用）
```

**职责**：`call_tool` / `list_tools` 是 T2-C-04D 前为 CLI 保留的"要调用就自动拉起"语义。
实测 CLI 从未调用过这两个方法；HTTP 层必须用不自启版本，故新增 `invoke_tool` / `peek_tools`。

**外部兼容契约**：无。CLI 不使用，无插件调用，无测试直接调用（测试走 `invoke_tool`）。

**权威实现**：`invoke_tool`（不自启，安全）+ `peek_tools`（纯只读）。

**建议**：`DELETE`（约 70 行）
**风险**：低。唯一风险是外部脚本直接调用——已确认无。
**验收**：删除后 `test_mcp_session_manager.py` 29 项 + `test_mcp_write_api.py` 41 项仍全绿。

---

## RD-002 · 探活逻辑三处重复实现

**领域**：MCP
**分类**：B 职责重叠
**文件**：
- `mcp_installer.py:594` `_probe_payload()`
- `mcp_runtime.py:375` `probe_server()`
- `mcp_runtime.py:252` `MCPAdapter.health()`

**证据**：三者都是"起进程 → initialize → tools/list → 关"，差别仅在返回结构。
```
grep -n "StdioMCPClient(" src/ai_factory_os/infrastructure/plugins/*.py
installer:605  runtime:190  runtime:372   ← 三处各自构造客户端
```

**职责差异**：
| 实现 | 返回 | 用途 |
|---|---|---|
| `_probe_payload` | `{initialized, tool_count, tools}` | 安装证据 |
| `probe_server` | 同上 + `ok/error` | 命令行探活 |
| `MCPAdapter.health` | `{health, alive, tools}` | 运行时健康 |

**权威实现**：无统一者。三种返回形状不同，但底层流程高度重复（约 80 行）。

**建议**：`MERGE` —— 抽一个 `_probe_once(client) -> (initialized, tools)`，
三个上层各自包装返回形状。
**风险**：中。改的是已验收模块，需重跑 MCP 全部专项（29+41+24+15+17=126 项）。
**验收**：MCP 五项专项全绿 + 真实 filesystem 端到端。

---

## RD-003 · 15 个 store.py 各自实现原子写

**领域**：Storage
**分类**：A 完全重复
**文件**：`find src -name store.py`（15 个）

**证据**：原子写（`tmp + os.replace`）在所有 store 里各写一遍：
```
4 处：workflows/store.py  product/store.py  learning/store.py
      execution/store.py  execution/runtime/store.py  llm/providers/store.py
3 处：organization/store.py  metrics/store.py  execution/kernel/store.py
      plugins/agents/store.py  infrastructure/storage/store.py
```

**已有统一基础设施**：`infrastructure/storage/entity_store.py`（177 行）
提供 `_write_list()` / `_save()` 原子写，但**只有 4 个模块在用**：
```
execution/kernel/store.py:81,84,101
conversation/binding.py:33
organization/artifact_lifecycle.py:150,154
```

**判断**：不是所有 store 都该合并 —— 它们存储的实体不同（runtime / workflow / model / agent）。
但**原子写这一层**是纯重复，应该共用。

**建议**：`REFACTOR` —— 抽 `infrastructure/storage/atomic.py`
（`write_json_atomic` / `read_json`），各 store 改调用。
**风险**：中高。15 个文件，涉及全部域的持久化。必须逐个改、逐个验证。
**验收**：全量测试 + 每个域至少一次真实读写。

---

## RD-004 · 10 个空壳目录

**领域**：Plugin / Infrastructure
**分类**：H 空壳结构
**证据**（精确判据：只有 `__init__.py` 且 <200 字节）：

```
0 字节  infrastructure/messaging
0 字节  infrastructure/sandbox
0 字节  plugins/models
0 字节  plugins/connectors
0 字节  plugins/healers
0 字节  plugins/controllers/browser
0 字节  plugins/controllers/computer
98 字节 plugins/triggers
96 字节 plugins/notifiers
71 字节 plugins/storages
```

**影响**：目录结构暗示有 7 类插件能力（connectors / healers / notifiers /
storages / triggers / models / controllers），实际**零实现**。
这与 P-084「空目录暗示能力存在」是同一问题。

**建议**：`DELETE` 7 个 plugins 空目录 + `infrastructure/messaging`、`sandbox`；
若要保留作占位，必须在 README 明确标注「预留，未实现」。
**风险**：低。需先确认无动态 import（`importlib` 按名加载会失败）。
**验收**：`grep -rn "plugins.connectors\|plugins.healers"` 无命中。

---

## RD-005 · plugins/ 与 infrastructure/plugins/ 两套命名空间

**领域**：Plugin
**分类**：C 重复事实源（P-077，确认仍存在）
**文件**：
- `src/ai_factory_os/plugins/`（43 文件）
- `src/ai_factory_os/infrastructure/plugins/`（5 文件）

**证据**：两套之间**零注册关系**：
```
grep -rn "infrastructure.plugins import" src/ai_factory_os/plugins/ --include=*.py
→ 空（无任何引用）
```

**两套各自的真实内容**：
```
plugins/agents      10 文件 / 4447 行   ← 有实质
plugins/factories    7 文件 /  512 行
plugins/tools        7 文件 / 1250 行
plugins/skills       2 文件 /  630 行
plugins/mcp          1 文件 /  673 行   ← StdioMCPClient，被 infrastructure/plugins 复用
其余 7 个子域        0 文件            ← 空壳

infrastructure/plugins/
  kernel.py            Plugin Kernel（唯一治理入口）
  mcp_runtime.py       MCPAdapter
  mcp_session_manager.py
  mcp_installer.py
```

**关系真相**：`infrastructure/plugins/*` **依赖** `plugins/mcp/client.py`
（`StdioMCPClient`），但 `plugins/` 不知道 `infrastructure/plugins/` 存在。
是**单向依赖 + 无注册**，不是两个平行注册表。

**权威实现判定**：
- 插件治理：`infrastructure/plugins/kernel.py`（唯一）
- Agent/Skill/Tool 定义：`plugins/`（内容在，但未纳入 Kernel 注册）
- MCP 协议：`plugins/mcp/client.py`（唯一）

**建议**：`MIGRATE` —— 把 `plugins/agents|tools|skills` 的注册接入 `kernel`，
`plugins/` 退化为"实现库"而非"第二注册表"。
**风险**：高。涉及 Plugin 治理架构，需架构裁决先行。
**验收**：`kernel.list_plugins()` 能列出 agents/tools/skills；现有 52 项 Kernel 测试不退化。

**依赖裁决**：本项必须等「Plugin 治理边界」架构裁决后才能动。

---

## RD-006 · ProviderSelector / CostAwareSelector 与 LLMRouter 并存

**领域**：LLM
**分类**：E 历史遗留
**文件**：`infrastructure/llm/providers/selector.py`
- `ProviderSelector:55`
- `CostAwareSelector:224`
- `router.py:250` `LLMRouter`（现行权威）

**证据**：代码引用（排除注释）：`ProviderSelector` 14 处、`CostAwareSelector` 32 处、
`LLMRouter` 19 处。

但**业务路径已收敛**（R-01 ACCEPTED）：`workflow run --auto`、`product generate`
均已改走 `LLMRouter.route()`。`_resolve_provider_selection` 仅 2 处代码引用。

**为何不删**：用户已明确裁决「保留未删」。

**建议**：`DEPRECATE` —— 在三个类 docstring 顶部标注「非生产路径，由 LLMRouter 取代」，
禁止新增调用者。
**风险**：低（仅加注释）。
**验收**：`grep` 确认无新增业务引用。

---

## RD-007 · compat_aliases 别名桥

**领域**：Compatibility
**分类**：E 历史遗留
**文件**：`src/ai_factory_os/compat_aliases.py`

**规模**：`ALIAS_PREFIXES` 37 + `ALIAS_RENAMES` 25 + `ALIAS_DOTTED` 3 = **65 条**

**证据**：生产代码**已无任何旧名 import**：
```
for old in tasks events agents git ... factory_console factory_core ...; do
  grep -rn "^from $old\.\|^import $old" src/ apps/ --include=*.py | grep -v compat_aliases
done
→ 全部为空
```

仍在安装：`src/ai_factory_os/__init__.py:7`、`apps/cli/_aliases.py:17`、
`scripts/check_imports.py:66`

**判断**：这是绞杀者模式的过渡层。消费方已 100% 迁完，桥本身是**遗留**。
但它是"安全网"—— 外部脚本或动态 import 可能仍在使用。

**建议**：`DEPRECATE` —— 保留但标注，并在 CI 加守卫：
「禁止新增旧名 import」。观察一个发布周期后删除。
**风险**：低到中。删除会让任何遗漏的旧名 import 立刻失败（这其实是好事）。
**验收**：`scripts/check_imports.py` 通过；全量测试通过。

---

## RD-008 · `_factory_org_pkg_dir()` 恒返回 True

**领域**：Organization / CLI
**分类**：F 死代码
**文件**：`apps/cli/commands.py:4436`

```python
def _factory_org_pkg_dir() -> Any:
    return True
```

**问题**：函数名返回 `pkg_dir`，实际返回 `True`。
调用方 `_open_org_cli()` 用它做：
```python
pkg_dir = _factory_org_pkg_dir()
if pkg_dir is None: return None
if str(pkg_dir) not in sys.path:
    sys.path.insert(0, str(pkg_dir))     # ← 插入字符串 "True"
```
**`sys.path` 里被塞进 `"True"`** —— 无意义路径污染。

同一模式还有一个 `_factory_exec_pkg_dir()`（4516 行）。

**建议**：`DELETE` 这两个函数，调用方直接 import（路径已不需要）。
**风险**：低。`sys.path` 多一个 `"True"` 不影响解析（目录不存在被忽略），
删除是纯收益。
**验收**：`factory org --help`、`factory exec --help` 正常；`sys.path` 无 `"True"`。

---

## RD-009 · 两个 `CapabilityRegistry`

**领域**：Execution / Organization
**分类**：G 命名冲突（**不是重复实现**）
**文件**：
- `services/execution/kernel/capability.py:169`（579 行）
- `services/organization/capabilities.py:649`（1557 行）

**语义对比**：
| | execution 版 | organization 版 |
|---|---|---|
| docstring | 「模型能力注册表 (T5.4 §2)」 | 「Factory Capability Pool 注册表 (S10-012)」 |
| 存什么 | 模型能力标签 | 技能池（skills/ 目录） |
| 信源 | JSON 单文件 | `<root>/workspace/capabilities/skills/{id}.json` |

**判断**：**完全不同的东西，只是撞名**。不该合并。
任务原则「Industry 不属于 Capability」也印证了能力是多义的。

**建议**：`RENAME`
- `execution/kernel/capability.py::CapabilityRegistry` → `ModelCapabilityRegistry`
- `organization/capabilities.py::CapabilityRegistry` → `SkillCapabilityPool`

**风险**：中。需同步改所有 import（execution 版 5 处、organization 版 3 处）。
**验收**：全量测试通过。

---

## RD-010 · 两个 `project_adoption.py`

**领域**：Project
**分类**：B 职责重叠（实为**分层**，需文档化）
**文件**：
- `services/execution/kernel/project_adoption.py`（1050 行）
- `services/organization/project_adoption.py`（584 行）

**证据**：organization 版通过 `_load_exec_adoption()` 委托：
```python
def _load_exec_adoption() -> Any | None:
    try:
        import exec.project_adoption          # ← 经 compat_aliases 映射
        return exec.project_adoption
    except ImportError:
        return None
```
`exec` → `ai_factory_os.services.execution.kernel`（compat_aliases:55）

**职责**：
| | 职责 |
|---|---|
| execution 版 | 真实分析能力：语言/框架/构建命令/测试命令检测（`repo_intelligence` 配套） |
| organization 版 | 持久化 + 契约形状（`ProjectAdoptionStore` / `BaselineRecord` / 不可用载荷） |

**调用者**：
```
execution 版 → apps/cli/commands.py:2732,2735；organization/project_detail.py:144
organization 版 → apps/cli/commands.py:4919,5414；organization/cli.py:51
scripts/test_p076_build_test_command.py:23,24（两者都用 —— 交叉验证）
```

**判断**：**是合理分层**（分析能力 vs 持久化），但**同名字 + 依赖非法别名 `exec`** 是隐患。

**建议**：`DOCUMENT` + 把 `import exec.project_adoption`
改为 `from ai_factory_os.services.execution.kernel import project_adoption`
（去掉对别名桥的依赖）。
**风险**：低（改 import）。

---

## RD-011 · Project / Company / Role 在 contracts 与 services 双定义

**领域**：Contracts
**分类**：C 重复事实源（**需裁决**）
**文件**：
```
contracts/work/__init__.py:27        class Project
contracts/organization/__init__.py   class Company:10  class Role:31
services/organization/projects.py:260 class Project(_OrgModel)
services/organization/types.py        class Company:68  class Role:98
```

**证据对比**：
```python
# contracts/work 版（纯契约，frozen dataclass）
class Project:
    id, company_id, name, goal, acceptance, deadline, status

# services 版（持久化实体，Pydantic）
class Project(_OrgModel):
    id, ... + repo_path, language, framework, build_command,
    test_command, project_type, analysis_ref, baseline_ref,
    snapshot_ref, slug, draft, discovery, bindings, metadata
```

**使用**：
```
contracts 总引用 44 处
contracts.work.Project → plugins/factories/software/template.py:11（唯一）
```

**判断**：`contracts` 是**对外契约层**（稳定、精简），`services` 是**持久化实体**
（字段多、可演进）。设计上合理，但 `Project` 同名且字段不同，
调用方极易拿错。

**权威实现**：按用途——对外契约用 contracts，OS 内部事实用 services。
**但哪个是 Project 的 SSOT？未在代码中声明。**

**建议**：`DOCUMENT`（必须先裁决）
在 `contracts/work/__init__.py` 顶部明确：
「本类是对外契约投影，不是持久化事实源；OS 内 Project 事实在
`services/organization/projects.py`」。

**依赖裁决**：**Project 是否允许两个表示** —— 需架构裁决。

---

## RD-012 · MCP 三层（必要分层）

**领域**：MCP
**分类**：I 必要分层 · **建议 KEEP**

| 层 | 文件 | 行数 | 唯一职责 |
|---|---|---|---|
| 协议 | `plugins/mcp/client.py` | 673 | JSON-RPC over stdio，**唯一开进程的地方** |
| 适配 | `infrastructure/plugins/mcp_runtime.py` | 406 | 权限门禁 + 插件绑定 |
| 会话 | `infrastructure/plugins/mcp_session_manager.py` | 549 | 跨请求复用 + 锁 + 状态机 |

**证据**：`subprocess.Popen` 在 MCP 域只出现在 `client.py:199` 一处。
三层职责无交叉，删任何一层都会破坏已验收的 126 项 MCP 测试。

**建议**：`KEEP`。仅处理 RD-001 / RD-002。

---

## RD-013 · Execution 三个入口（必要分层）

**分类**：I 必要分层 · **建议 KEEP**

| 类 | 文件 | 职责 |
|---|---|---|
| `ExecutionService:26` | service.py | 组合根（store + registry + adapters） |
| `ExecutionRunner:78` | runner.py | 生命周期编排（状态/事件/持久化） |
| `ExecutionDispatcher` | dispatcher.py | 分批与运行时选择 |

**证据**：`ExecutionService` 持有 `ExecutionRunner`（`self.runner`），
`ExecutionRunner` 持有 `dispatcher` —— 是**组合关系**，不是替代关系。

---

## RD-014 · CLI `json.dumps` 是 stdout 输出（非冗余）

**分类**：I 必要分层 · **建议 KEEP**

**证据**：`grep -nE "\.write_text\(|json\.dump" apps/cli/main.py` 命中 11 处，
逐条核实**全部是 `print(json.dumps(...))`** —— 终端输出，不是写盘。

CLI 真实写盘：仅 `commands.py` 1 处（合理）。

**附带确认**：`apps/api/main.py` 直接写盘 **0 次** —— API 确实委托服务层，
CLI/API 业务分裂的担忧在写盘层面**不成立**。

---

## RD-015 · 两个 `ApprovalStore` 读写同一个文件 ★

**领域**：Governance / Execution
**分类**：**C 重复事实源**（最严重）
**文件**：
- `services/governance/store.py:75` `ApprovalStore`
- `services/execution/kernel/store.py:239` `ApprovalStore(_SectionStore)`

**证据 —— 两者指向完全相同的持久化位置**：

```python
# governance/store.py:75
class ApprovalStore:
    """审批记录持久化（approvals.json）。"""
    _filename = "approvals.json"
    _section = "approvals"
    def __init__(self, exec_dir): self._dir = Path(exec_dir)

# execution/kernel/store.py:239
class ApprovalStore(_SectionStore[ApprovalRecord]):
    """ApprovalRecord 持久化 (approvals.json)。"""
    _filename = "approvals.json"
    _section = "approvals"
```

**同一文件名 + 同一 section + 同一目录语义 ⇒ 同一份业务事实。**

**两者都活跃**（代码引用）：governance 版 22 处、kernel 版 21 处。

**数据结构**：都是 `{"approvals": {"<id>": {...record...}}}` —— 格式兼容，
因此**不会立刻报错**，但存在：

1. **并发覆盖**：两个 Store 各自 `_read_all()` → 改 → `_write()`，
   无跨 Store 锁 ⇒ 后写者覆盖先写者。
2. **格式漂移**：`ApprovalRecord` 在两边是**不同类**
   （governance 是 `@dataclass`，kernel 是 `_OrgModel` Pydantic），
   新增字段只加一边 ⇒ 另一边读到的记录缺字段。
3. **校验差异**：kernel 版经 `_OrgModel` 校验，governance 版不校验。

**权威实现**：无。**这是本仓库最严重的结构性冗余。**

**建议**：`MERGE` —— 保留一个（建议 governance 版，因为它已是独立域门面），
另一个改为委托或删除。
**风险**：**高**。审批是治理关键路径，改错会导致审批记录丢失。
**前置**：必须先确认 `approvals.json` 当前真实写入方是谁（需查生产数据，本轮只读不查生产）。
**验收**：
- 审批创建/列表/决定三条链路端到端
- 两处写入同一个文件后读取一致
- 并发写不丢记录

---

## 更新：依赖关系

```
RD-015 (ApprovalStore 双写)
   └─ 需架构裁决「审批事实归 Governance 还是 Execution」
```

## 更新：建议分批

| 批次 | 内容 | 风险 |
|---|---|---|
| B2 追加 | RD-015 归属裁决（先裁后改） | **高** |

## 依赖关系（清理顺序约束）

```
RD-005 (Plugin 命名空间)
   └─ 依赖架构裁决「Plugin 治理边界」
       └─ RD-001 / RD-002 可在其之前做（同属 MCP，互不冲突）

RD-011 (Project 双定义)
   └─ 依赖架构裁决「Project 是否允许契约+实体两份」

RD-003 (store 原子写)
   └─ 无外部依赖，但改动面大，应放在 RD-001/004 之后

RD-009 (CapabilityRegistry 改名)
   └─ 无依赖，可独立做

RD-006 / RD-007 (历史遗留)
   └─ 只需 DOCUMENT / DEPRECATE，随时可做
```

## 建议分批

| 批次 | 内容 | 风险 | 前置 |
|---|---|---|---|
| **B1** | RD-004 空壳目录删除 + RD-001 死方法删除 + RD-008 假函数删除 | 低 | 无 |
| **B2** | RD-009 改名 + RD-006/RD-007 标注 + RD-010/RD-011 文档补齐 | 低中 | 无 |
| **B3** | RD-002 探活合并 | 中 | B1 完成 |
| **B4** | RD-003 store 原子写抽取 | 中高 | B1-B3 完成 |
| **B5** | RD-005 插件命名空间整合 | **高** | **架构裁决** |

## 尚未能确认

| 项 | 原因 |
|---|---|
| `plugins/agents` 是否被生产使用 | 需查 CLI 实际装配点，本阶段未逐一追踪 |
| `contracts` 44 处引用的真实必要性 | 需逐条看是否只是类型标注 |
| 15 个 store 是否都活跃 | 未逐个查调用者 |
| 部分 `events.py`（如 organization 1075 行）内部结构 | 未展开 |
| 老版 `factory-console` 是否还有独立产物 | 仓库内已无该目录，但打包配置未查 |
