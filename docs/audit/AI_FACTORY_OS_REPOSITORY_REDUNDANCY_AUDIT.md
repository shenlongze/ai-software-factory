# AI Factory OS 全仓库冗余审计与结构整合（第一阶段）

> 审计日期：2026-11-22 · **只读审计，未修改任何代码**
> 基线：HEAD `1b436056e66709e79b815dfd77812e418f4674f8` · branch `main` · stash 0
> 工作区：267 modified + 85 untracked（仅用于建立基线，未改变）
> 配套台账：`docs/audit/AI_FACTORY_OS_REDUNDANCY_REGISTER.md`（RD-001 ~ RD-015）

---

## 结论摘要

**15 项发现**：P0 级 2 项（RD-005 插件命名空间、RD-015 审批双写）、
P1 级 5 项、P2 级 6 项、必要分层 2 项（不清理）。

**最重要的三个事实**：

1. **`ApprovalStore` 有两份实现，读写同一个 `approvals.json`，格式兼容但类型不同**
   —— 不会立刻报错，但会静默覆盖与字段漂移。这是最危险的一项。
2. **`plugins/` 与 `infrastructure/plugins/` 确无注册关系**（P-077 仍成立），
   但真相是「单向依赖 + 无注册」，不是两个平行注册表。
3. **CLI/API 业务分裂的担忧在写盘层面不成立**：`apps/api/main.py` 直接写盘 0 次，
   CLI 的 `json.dumps` 全是 stdout 输出。

---

## 1. 仓库整体模块地图

```
src/ai_factory_os/
├── core/              10 文件        ← 最小内核
├── contracts/         17 文件 / 44 处引用   ← 对外契约层（frozen dataclass）
├── bootstrap/          6 文件
├── infrastructure/    85 文件
│   ├── llm/           33 文件 / 9,786 行   ← Provider/Model 路由
│   ├── process/       11 文件 / 1,631 行
│   ├── storage/        7 文件 /   859 行
│   ├── retrieval/      7 文件 / 1,522 行
│   ├── git/            6 文件 / 1,033 行
│   ├── plugins/        5 文件 / 3,044 行   ← Plugin Kernel + MCP 三层
│   ├── events/         5 文件 / 1,191 行
│   ├── locking/ context/ config/
│   └── sandbox/ messaging  ← ★ 空壳（RD-004）
├── plugins/           43 文件
│   ├── agents/        10 文件 / 4,447 行   ← 有实质
│   ├── factories/      7 文件 /   512 行
│   ├── tools/          7 文件 / 1,250 行
│   ├── skills/         2 文件 /   630 行
│   ├── mcp/            1 文件 /   673 行   ← StdioMCPClient（唯一协议实现）
│   └── 其余 7 子域     0 文件              ← ★ 空壳（RD-004）
└── services/         225 文件
    ├── execution/     75 文件 / 24,125 行  ← 最大域
    ├── work/          50 文件 / 12,533 行
    ├── organization/  24 文件 / 13,686 行
    ├── conversation/  18 文件 /  4,621 行
    ├── governance/    15 文件 /  2,899 行
    ├── validation/    13 文件 /  2,687 行
    ├── metrics/ learning/ operations/ delivery/ resource/

apps/
├── api/     827+ 行 → 53 个 HTTP 路由
├── cli/  13,214 行（main 7,609 + commands 5,605）
├── web/ desktop/ mobile/
```

**规模**：426 个 py 文件（工作区）/ 434（已跟踪）。
`services/` 占 225 文件（53%），`execution` 单域占 24,125 行（约 26%）。

---

## 2. 核心业务领域与模块职责映射

| 业务概念 | 权威定义位置 | 状态 |
|---|---|---|
| **Company** | `services/organization/types.py:68` | ✅ 在 |
| **Department** | `services/organization/types.py:89` | ✅ 在 |
| **Role** | `services/organization/types.py:98` | ✅ 在 |
| **Employee** | `services/organization/types.py:127` | ✅ 在 |
| **Authority** | `services/organization/types.py:158` | ✅ 在 |
| **Project** | `services/organization/projects.py:260` | ⚠ 双定义（RD-011） |
| **Industry** | 有定义，未归入 Capability | ✅ 符合原则 |
| **TaskNode** | `contracts/work` + work 域 | ✅ 在 |
| **NodeRun** | `execution/node_runtime.py::get_node_run()` | ⚠ 是 dict + 函数，无独立类 |
| **Capability** | 两处同名（RD-009） | ⚠ 命名冲突 |
| **Verification** | `services/validation/verification_service.py` | ⚠ 无 Verification 实体类，只有服务 |
| **Evidence** | 在 | ✅ |

**核心业务概念未丢失**。有 3 处需要留意（Project 双定义、Capability 同名、NodeRun 无实体类）。

《Industry 不属于 Capability》原则**成立**：Industry 定义独立，未混入能力词表。

---

## 3. 主要调用链（实测）

### 3.1 MCP 闭环（已验证）
```
CLI / HTTP
  ↓
apps/api/mcp_{read,write,install}.py        ← 12 个路由
  ↓  get_manager(root)
MCPSessionManager                            ← 会话/锁/状态机
  ↓
MCPAdapter                                   ← 权限门禁
  ↓
StdioMCPClient                               ← ★ 唯一开进程处（client.py:199）
  ↓
npx / 已安装的 dist/index.js
```

**验证**：`subprocess.Popen` 在 MCP 域仅 `client.py:199` 一处 ⇒ 无第二套进程管理。

### 3.2 LLM 路由（已验证）
```
业务入口 → LLMRouter.route() → RouteDecision → ProviderAdapter → HTTP/subprocess
```
`ProviderSelector` / `CostAwareSelector` 仍在文件里，但业务路径已不走（RD-006）。

### 3.3 Execution（分层成立）
```
ExecutionService（组合根）
  ├── owns → ExecutionRunner（生命周期编排）
  │             └── owns → ExecutionDispatcher（分批/选运行时）
  └── owns → RuntimeStore / RuntimeRegistry
```
是**组合关系**，非重复（RD-013）。

### 3.4 Project 接入（两层分工）
```
CLI create project
  ↓
organization/project_adoption.py  ← 持久化 + 契约形状
  ↓  _load_exec_adoption()（经 compat_aliases 的 exec 别名）
execution/kernel/project_adoption.py  ← 真实分析（语言/框架/构建命令）
```
是**合理分层**，但依赖非法别名 `exec`（RD-010）。

---

## 4. 完全重复实现清单

| ID | 位置 | 重复内容 | 规模 |
|---|---|---|---|
| RD-003 | 15 个 `store.py` | 原子写 `tmp + os.replace` | 各 2-4 处 |
| RD-002 | 3 处探活 | initialize → tools/list → 关 | ~80 行 |
| RD-015 | 2 个 `ApprovalStore` | 同一 `approvals.json` 读写 | 2 套完整 CRUD |

---

## 5. 职责重叠清单

| ID | 位置 | 重叠点 |
|---|---|---|
| RD-002 | installer / runtime / health | 探活流程 |
| RD-010 | 两个 `project_adoption.py` | 同名字、同 docstring `S9-004`，实为分层 |

---

## 6. 重复事实源清单 ★

| ID | 事实 | 重复位置 | 严重度 |
|---|---|---|---|
| **RD-015** | **审批记录** | governance + execution/kernel 各写 `approvals.json` | **P0** |
| RD-005 | 插件注册 | `plugins/` 与 `infrastructure/plugins/` | P0 |
| RD-011 | Project/Company/Role | `contracts/` 与 `services/` 各定义 | P1 |

### RD-015 为什么最危险

```python
governance/store.py:75          execution/kernel/store.py:239
  _filename = "approvals.json"    _filename = "approvals.json"
  _section  = "approvals"         _section  = "approvals"
  @dataclass ApprovalRecord       _OrgModel ApprovalRecord
```

- 文件路径相同、section 相同 ⇒ **同一份业务事实**
- 但 `ApprovalRecord` 是**两个不同的类**（dataclass vs Pydantic）
- 两边各自 `_read_all() → 改 → _write()`，**无跨 Store 锁**
- 后果：静默覆盖 + 字段漂移（一边加字段，另一边读到缺字段）

**两者都活跃**（22 / 21 处引用），不是死代码。

---

## 7. 历史遗留与死代码清单

| ID | 内容 | 规模 | 判定依据 |
|---|---|---|---|
| RD-001 | `MCPSessionManager.call_tool` / `list_tools` | ~70 行 | 外部调用者 0 |
| RD-006 | `ProviderSelector` / `CostAwareSelector` | 2 个类 | 业务路径已弃用（用户已裁决保留） |
| RD-007 | `compat_aliases` 65 条别名 | 整文件 | 生产代码 0 处旧名 import |
| RD-008 | `_factory_org_pkg_dir()` 恒返回 `True` | 2 个函数 | 引号污染 `sys.path` |

### RD-008 的荒谬细节

```python
def _factory_org_pkg_dir() -> Any:
    return True          # ← 名叫 pkg_dir，返回 True

# 调用方：
pkg_dir = _factory_org_pkg_dir()
sys.path.insert(0, str(pkg_dir))     # ← 插入字符串 "True"
```

`sys.path` 里被塞进 `"True"`。不致命（目录不存在被忽略），但暴露了迁移留下的断头。

---

## 8. 命名冲突与空壳结构清单

### 命名冲突（G）

| ID | 同名 | 语义 | 建议 |
|---|---|---|---|
| RD-009 | `CapabilityRegistry` ×2 | 模型能力 vs 技能池 | RENAME |
| RD-010 | `project_adoption.py` ×2 | 分析 vs 持久化 | DOCUMENT |
| RD-011 | `Project`/`Company`/`Role` ×2 | 契约 vs 实体 | DOCUMENT |

### 空壳结构（H）—— 精确判据：只有 `__init__.py` 且 <200 字节

```
0 字节   infrastructure/messaging
0 字节   infrastructure/sandbox
0 字节   plugins/models
0 字节   plugins/connectors
0 字节   plugins/healers
0 字节   plugins/controllers/browser
0 字节   plugins/controllers/computer
98 字节  plugins/triggers
96 字节  plugins/notifiers
71 字节  plugins/storages
```

共 **10 个**。`plugins/` 下 7 个子域零实现，却让目录结构暗示有 7 类插件能力。

---

## 9. 必须保留的合理分层（I）

| ID | 结构 | 为什么不能合并 |
|---|---|---|
| RD-012 | `StdioMCPClient` / `MCPAdapter` / `MCPSessionManager` | 协议 / 权限 / 会话，三层职责零交叉，删任一破坏 126 项已验证测试 |
| RD-013 | `ExecutionService` / `ExecutionRunner` / `Dispatcher` | 组合根 / 编排 / 调度，是持有关系 |
| RD-014 | CLI 的 `json.dumps` | 全是 `print(json.dumps(...))`，终端输出非写盘 |

**特别澄清**：`apps/api/main.py` 直接写盘 **0 次**，
`apps/cli/commands.py` 仅 1 次。CLI/API 业务分裂的担忧在持久化层**不成立**。

---

## 10. 每项问题的证据与处理建议

详见台账 `AI_FACTORY_OS_REDUNDANCY_REGISTER.md`，每项含：
问题 ID / 领域 / 分类 / 文件位置 / 类或函数名 / 职责 / 生产调用者 /
CLI-API-Runtime 调用路径 / 外部契约 / 权威实现 / 重复证据 /
影响 / 建议 / 风险 / 验收。

摘要：

| ID | 建议 | 风险 |
|---|---|---|
| RD-001 | DELETE | 低 |
| RD-002 | MERGE | 中 |
| RD-003 | REFACTOR | 中高 |
| RD-004 | DELETE | 低 |
| RD-005 | MIGRATE | **高**（需裁决） |
| RD-006 | DEPRECATE | 低 |
| RD-007 | DEPRECATE | 低中 |
| RD-008 | DELETE | 低 |
| RD-009 | RENAME | 中 |
| RD-010 | DOCUMENT | 低 |
| RD-011 | DOCUMENT | 低（先裁决） |
| RD-012 | KEEP | — |
| RD-013 | KEEP | — |
| RD-014 | KEEP | — |
| RD-015 | MERGE | **高**（需裁决） |

---

## 11. 清理依赖关系

```
需要架构裁决先行：
  ├── RD-005  ── Plugin 治理边界（agents/tools/skills 是否纳入 Kernel）
  ├── RD-011  ── Project 是否允许契约投影 + 持久化实体两份
  └── RD-015  ── 审批事实归 Governance 还是 Execution

无依赖，可立即执行：
  ├── RD-001（MCP 死方法）
  ├── RD-004（空壳目录）
  ├── RD-006 / RD-007（标注）
  ├── RD-008（假函数）
  └── RD-009（改名）

有内部顺序：
  RD-001 + RD-004  →  RD-002（探活合并，需 MCP 模块干净）
                       →  RD-003（store 抽取，改动面最大，最后做）
```

---

## 12. 建议分批执行顺序

| 批次 | 内容 | 风险 | 前置 | 预计改动 |
|---|---|---|---|---|
| **B1** | RD-001 死方法 + RD-004 空壳 + RD-008 假函数 | 低 | 无 | ~80 行 + 10 目录 |
| **B2** | RD-009 改名 + RD-006/RD-007 标注 + RD-010/RD-011 文档 | 低中 | 无 | ~20 处 import + 4 处 docstring |
| **B3** | RD-002 探活合并 | 中 | B1 | ~80 行 |
| **B4** | RD-015 审批合并 | **高** | **架构裁决** | 2 套 CRUD → 1 套 |
| **B5** | RD-003 store 原子写抽取 | 中高 | B1-B3 | 15 文件 |
| **B6** | RD-005 插件命名空间整合 | **高** | **架构裁决** | 43 文件 |

**建议**：B1 + B2 可以合并为一次提交（都是低风险清理），
B4 与 B6 必须等裁决，B5 放最后（改动面最大且收益最间接）。

---

## 13. 清理风险与验收标准

### 通用验收门槛

| 门槛 | 标准 |
|---|---|
| 全量测试 | 当前 **998 passed / 1 failed**（失败项是 Codex 测试的版本参数问题，与冗余无关）。清理后**不得新增失败** |
| MCP 专项 | 126 项（29+41+24+15+17）全绿 |
| 架构守卫 | `scripts/check_architecture.py` + `check_imports.py` 通过 |
| 生产数据 | 任何清理不得触碰 `~/.factory` |

### 各批次专项验收

| 批次 | 验收 |
|---|---|
| B1 | `grep` 确认被删符号零引用；MCP 126 项绿；`sys.path` 无 `"True"` |
| B2 | 改名后全量测试通过；docstring 明确 SSOT 声明 |
| B3 | 三处探活返回形状不变；真实 filesystem 端到端 |
| B4 | **审批创建/列表/决定端到端；两处写入后读取一致；并发写不丢记录** |
| B5 | 15 个 store 各自真实读写一次；全量绿 |
| B6 | `kernel.list_plugins()` 能列出 agents/tools/skills；52 项 Kernel 测试不退化 |

### 最高风险项

**RD-015 / RD-005 / B4 / B6** —— 涉及治理关键路径与插件架构，
必须在架构裁决后执行，且需要真实数据（非隔离 root）的兼容性验证。

---

## 14. 尚未能够确认的事项

| # | 项 | 原因 | 建议下一步 |
|---|---|---|---|
| 1 | `approvals.json` 生产环境真实写入方是谁 | 本轮只读，未查 `~/.factory` | 需专门诊断（只读查生产） |
| 2 | `plugins/agents` 是否在 CLI 装配点真正生效 | 已见 8 处引用，未追踪运行时装配 | 追 `apps/cli/commands.py:76-83` 实际使用 |
| 3 | `contracts` 44 处引用是否都必要 | 未逐条看是类型标注还是真实构造 | 抽 10 条样本核查 |
| 4 | 15 个 store 的实际读写频率 | 只统计了类引用数 | 需埋点或查生产数据 |
| 5 | 老版 `factory-console` 是否还有独立发布产物 | 仓库内已无该目录，打包配置未查 | 查 `pyproject.toml` / `setup.cfg` |
| 6 | `organization/events.py`（1,075 行）内部结构 | 未展开（本次按域统计） | 单独审计 |
| 7 | `plugins/factories/software/template.py` 用 `contracts.work.Project` 是否造成语义割裂 | 仅 1 处引用，未判性质 | 需架构视角判断 |

---

## 15. 最终验收问答

### Q1：仓库目前有多少套重复实现？

**3 套完全重复实现**（A 类）：RD-003（store 原子写）、RD-002（探活）、RD-015（审批 CRUD）。

**2 套重复事实源**（C 类，更严重）：RD-015（审批）、RD-005（插件注册）。

加上职责重叠（B）3 项、历史遗留（E）2 项、死代码（F）3 项、
命名冲突（G）3 项、空壳（H）1 类 10 个目录 ——
**共 15 项问题，其中 5 项属于"结构级"而非"代码级"。**

### Q2：哪些领域存在最严重的结构性冗余？

1. **Governance/Execution 交界** —— `ApprovalStore` 双写同一文件（RD-015）
2. **Plugin 体系** —— `plugins/` 与 `infrastructure/plugins/` 无注册关系（RD-005）
3. **Persistence 层** —— 15 个 store 各写一遍原子写（RD-003）

按危害排序：**RD-015 > RD-005 > RD-003**。
RD-015 危险因为它是**静默**的（格式兼容不报错）；
RD-005 明显但影响面大；RD-003 是重复但行为一致，只是维护成本。

### Q3：哪些是重复代码，哪些是重复架构？

**重复代码**（删了就完事）：
- RD-001 死方法、RD-002 探活、RD-003 原子写、RD-008 假函数

**重复架构**（改了要动决策）：
- RD-005 插件两套命名空间
- RD-015 审批两套读写
- RD-011 Project 双表示
- RD-007 别名桥（迁移过渡层）

**关键区分**：重复代码改坏只是一处 bug；重复架构改坏是**数据不一致**。

### Q4：哪些模块必须保留？

| 模块 | 理由 |
|---|---|
| `plugins/mcp/client.py` | MCP 协议唯一实现，唯一开进程处 |
| `infrastructure/plugins/kernel.py` | Plugin 唯一治理入口 |
| `infrastructure/llm/providers/router.py` | 唯一生产路由权威（R-01 ACCEPTED） |
| `services/execution/{service,runner,dispatcher}.py` | 组合/编排/调度分层 |
| `services/organization/types.py` | 核心业务概念（Company/Dept/Role/Employee） |
| `contracts/` | 对外契约层，44 处引用 |
| `apps/api/security.py` | 统一认证授权审计 |

### Q5：哪些模块应合并、迁移、改名或废弃？

| 动作 | 项 |
|---|---|
| **MERGE** | RD-002 探活、RD-015 审批 |
| **MIGRATE** | RD-005 插件注册接入 Kernel |
| **RENAME** | RD-009 `CapabilityRegistry` ×2 |
| **DEPRECATE** | RD-006 选择器、RD-007 别名桥 |
| **DELETE** | RD-001、RD-004、RD-008 |
| **REFACTOR** | RD-003 store 原子写 |
| **DOCUMENT** | RD-010、RD-011 |

### Q6：哪些问题依赖其他架构裁决？

**3 项必须裁决先行**：

1. **RD-005** —— Plugin 治理边界：`plugins/agents|tools|skills` 是否必须经 Kernel 注册？
2. **RD-011** —— Project 是否允许"契约投影 + 持久化实体"两份表示？
3. **RD-015** —— 审批事实归 Governance 还是 Execution？

这三项都不是技术问题，是**架构权属问题**。

### Q7：推荐怎样分批清理？

**两次低风险清理（B1+B2）+ 两次裁决后清理（B4+B6）+ 一次大重构（B5）**

```
立即做：  B1 死代码/空壳/假函数  →  B2 改名+标注+文档
等裁决：  B4 审批合并            B6 插件整合
最后做：  B5 store 原子写抽取
```

理由：B1/B2 收益立现且风险可控；B4/B6 需要你先定权属；
B5 改动 15 个文件但行为一致，收益（少写 15 遍原子写）最间接，放最后。

### Q8：清理后预期的模块职责与依赖关系？

```
core/           最小内核，无外部依赖
    ↓
contracts/      对外契约（frozen），只被展示层与 plugins 引用
    ↓
infrastructure/ 技术能力（llm/plugins/storage/events/git）
                 ※ plugins 的 kernel 是唯一注册入口
    ↓
plugins/        能力实现（agents/tools/skills/mcp）
                 ※ 经 kernel 注册，不再是第二注册表
    ↓
services/       业务域（organization/work/execution/governance/...）
                 ※ 同一事实只有一个 Store
    ↓
apps/           api / cli / web / desktop / mobile
                 ※ 全部委托 services，零业务重复
```

**关键变化**：
- 同一业务事实**只有一个 Store**（消除 RD-015、RD-003 重复）
- `plugins/` **经 Kernel 注册**（消除 RD-005）
- `contracts/` 明确定位为**契约投影**而非事实源（消除 RD-011 歧义）
- 别名桥退场（RD-007）

---

## 16. 本阶段边界声明

本阶段**只读**：

- ✅ 创建 2 份文档（本报告 + 台账）
- ❌ 未修改任何代码
- ❌ 未删除任何文件或目录
- ❌ 未格式化、未自动修复、未迁移
- ❌ 未 commit / push / reset / clean / stash / checkout / restore
- ❌ 未触碰生产 `~/.factory`
- ❌ 未运行写生产的诊断命令
- ❌ 未以文件修改时间判断归属
- ❌ 未把未提交文件当作无效文件

**等待人工架构裁决，不执行任何代码清理。**
