# AI Factory OS — Foundation P0 安装与基础生命周期盘点

> 日期：2026-11-23 · **只读审计**（未修改任何代码/配置/数据）
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：Install / Initialize / Startup / Environment Check / Diagnose / Repair / Uninstall
> 不含：版本升级、备份恢复、Schema Migration、Rollback、MCP Installer 重构

---

## 结论摘要

| 能力 | 状态 | 一句话 |
|---|---|---|
| **Install** | IMPLEMENTED / 未验证 | Bash 脚本，无 CLI/API 入口，无测试 |
| **Initialize** | IMPLEMENTED / TESTED(弱) | `factory init` 只建 5 个目录 + 事件库 |
| **Startup** | IMPLEMENTED / 未验证 | `start --serve` 前台阻塞，**无 stop** |
| **Environment Check** | **缺失** | `doctor` 只查 LLM provider，不是环境体检 |
| **Diagnose** | **缺失** | 无半安装检测、无完整性校验 |
| **Repair** | **缺失** | 无任何修复能力 |
| **Uninstall** | **完全缺失** | **无任何卸载入口** |

**P0 阻断问题 4 项**，其中"无卸载能力"和"无环境体检"最严重。

---

# A. 当前安装架构

## A.1 安装入口（两套，互相独立）

| 入口 | 路径 | 面向 | 状态 |
|---|---|---|---|
| `scripts/install.sh` | 162 行 | 最终用户 | 构建 wheel → venv → pip → 验证 |
| `scripts/setup.sh` | 99 行 | 开发环境 | editable install (`pip install -e .`) |

**这是真正的重复实现**：两个脚本都创建 venv、都装包、都跑 init 冒烟，
但目标不同（wheel 分发 vs 可编辑开发），**不应简单合并**，但缺少明确边界说明。

### install.sh 实际流程（`scripts/install.sh`）

```
[1/6] Python 检查        L48-64    ≥3.12，找不到则退出
[2/6] 准备 wheel          L66-85    源码构建 / --wheel 指定
[3/6] 创建 venv + 安装     L87-96    $HOME/factory-venv 默认；已存在则"复用(升级安装)"
[4/6] 验证                L98-100   factory --version
[5/6] PATH 提示           L102-114  只打印提示，**不自动改 .bashrc**
[6/6] init/deploy         L116-153  仅 --init/--deploy 时执行
```

**关键事实**：
- 默认安装目录 `$HOME/factory-venv`（L19）
- 已存在 venv 时**直接复用**，不清理旧包（L89-90）—— 升级语义隐含
- **不写 `.bashrc`**，只打印提示（L109-113）→ 用户需手动配置
- `rm -rf` 只用于 `TMP_WHEEL_DIR`（L96），**不碰用户数据** ✓

### ⚠️ 版本号不一致（P1）

```
scripts/install.sh:42   VERSION="1.1.15"
pyproject.toml:7        version = "1.4.0"
```

安装横幅显示 `v1.1.15`，与实际安装的 1.4.0 不符。
**仅影响显示，不影响功能**，但会误导用户判断安装版本。

## A.2 依赖安装

| 依赖 | 谁装 | 方式 |
|---|---|---|
| Python 包 | `pip install <wheel>` | install.sh L95 |
| venv | `python -m venv` | L92 |
| uvicorn | **不装**，运行时才检查 | `start --serve` L1621 抛 CliError |
| Node/npm | **不装**（仅 MCP 安装器按需） | — |
| Git | **不检查** | — |

**缺口**：uvicorn 是 `start --serve` 的硬依赖，但 install.sh 不保证它被安装。
若 wheel 的依赖声明里没有 uvicorn，安装"成功"后服务起不来。

## A.3 数据路径

| 路径 | 内容 | 谁创建 |
|---|---|---|
| `$HOME/factory-venv/` | 程序文件 | install.sh |
| `~/.factory/`（默认）或 `--root` | 用户数据 | `factory init` |

`~/.factory` 实测结构（172 文件 / 2.3 MB）：

```
agents/ conversations/ events/ evidence/ org/ projects/
providers/ runtimes/ skills/ tasks/ traces/ verifications/ workflows/
factory.db
models.json (+2 个 .bak)
providers.json (+1 个 .bak)
```

---

# B. 生命周期能力矩阵

| 能力 | CLI | API | 内部服务 | 测试证据 | 真实验证 | 状态 |
|---|---|---|---|---|---|---|
| **Install** | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | IMPLEMENTED（仅 bash） |
| **Initialize** | ✅ `factory init` | ❌ 无 | `cmd_init` / `ensure_dirs` | ⚠️ 仅 smoke 间接 | ❌ 无 | IMPLEMENTED / TESTED(弱) |
| **Startup** | ✅ `start --serve` | — | `uvicorn.run()` | ❌ 无 | ⚠️ install.sh 内嵌 | IMPLEMENTED / 无 stop |
| **Environment Check** | ⚠️ `doctor`（仅 provider） | ❌ 无 | `cmd_provider_doctor` | ❌ 无 | ❌ 无 | **部分 / 名不副实** |
| **Diagnose** | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | **缺失** |
| **Repair** | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | **缺失** |
| **Uninstall** | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | ❌ 无 | **完全缺失** |

### 逐项证据

#### Initialize — `apps/cli/commands.py:166-180`

```python
def cmd_init(ctx: FactoryContext) -> dict:
    ctx.ensure_dirs()                      # ← 全部实际工作
    dirs = [d.name for d in ctx.subdirs()]
    with ctx.logger_scope() as logger:
        ev = logger.record(EventType.SYSTEM_INIT, ...)
    return {"ok": True, "root": ..., "db": ..., "dirs": ..., "event_seq": ev.seq}
```

`ensure_dirs()`（`apps/cli/context.py:71-75`）：`mkdir(parents=True, exist_ok=True)`，
**幂等** ✓。

`_SUBDIRS = ("tasks","agents","skills","workflows","events")`（context.py:31）
—— **只建 5 个目录**。

**不创建**：org / company / identity / provider / agent / plugin / knowledge / project。

即：`factory init` 之后，`~/.factory` 是一个**空骨架**，
真正可用还需 `provider add` 等其他命令。这与"初始化工厂"的字面语义有落差。

★ `factory init --non-interactive`（install.sh L129 使用）**参数被完全忽略** ——
`args.command == "init"` 分支（main.py:1609）直接调 `cmd_init(ctx)`，不看任何参数。

#### Startup — `apps/cli/main.py:1617-1636`

```python
if getattr(args, "serve", False):
    application = _create_api_application(ctx)
    uvicorn.run(application, host=..., port=..., workers=1)
    return 0
return run_shell(ctx.root)
```

- **前台阻塞**，无 daemon 模式
- 无 pidfile、无 `stop` 命令、无 `status` 服务态
- install.sh 用 `&` 后台起 + `kill $SERVE_PID`（L134, L149）—— **脚本层面的临时方案**

#### Environment Check — `apps/cli/commands.py:4839`

`cmd_provider_doctor` 的 checks 只包含：
- 配置文件可读
- 至少一个 enabled provider
- api_key_ref 解析

**不检查**：目录完整性、factory.db 可读写、Python/Node/npm/Git、半安装状态、
磁盘空间、权限。

`scripts/setup.sh --check` 是**开发环境**检查（venv / console script / examples），
且 `check()` 函数在 L40 就调用 `say`，而 `say` 在 L30 才定义 —— **顺序 bug**
（bash 函数需先定义后调用，实际会 `command not found`）。

#### Uninstall — 完全不存在

```
grep '"uninstall"' apps/cli/main.py  →  仅 mcp 子命令（L263）
```

顶层命令全集（实测 53 个）中**没有 uninstall**。
`scripts/install.sh` 也无对照的卸载脚本。

---

# C. 数据保护矩阵

| 数据类别 | 实例 | 位置 | Install | Init | Repair | Uninstall |
|---|---|---|---|---|---|---|
| **程序文件** | venv、site-packages | `$HOME/factory-venv` | 创建 | — | — | ❌ 无能力 |
| **用户配置** | providers.json、models.json、.env | `~/.factory` | 不碰 ✓ | 不碰 ✓ | — | ❌ 无能力 |
| **企业数据** | org/、projects/ | `~/.factory` | 不碰 ✓ | **不创建** | — | ❌ 无能力 |
| **运行数据** | factory.db、traces/、runtimes/ | `~/.factory` | 不碰 ✓ | 建 db ✓ | — | ❌ 无能力 |
| **审计数据** | events/、audit/ | `~/.factory` | 不碰 ✓ | 建 events/ ✓ | — | ❌ 无能力 |
| **外部共享** | npm 包、系统 Python | 全局 | 不碰 ✓ | — | — | ❌ 无能力 |

## C.1 现有脚本的数据安全性（好消息）

```
install.sh  rm -rf  →  仅 $TMP_WHEEL_DIR（L96）
setup.sh    rmtree  →  仅 $SMOKE_ROOT mktemp（L93, L97）
```

两个脚本都**不会误删用户数据**。这是当前架构的正面事实，应保留。

## C.2 根本问题

**没有卸载能力，所以"数据保护矩阵"的 Uninstall 列全是空的。**

这意味着当前用户卸载 AI Factory OS 的唯一方式是手工 `rm -rf ~/factory-venv`，
且**很容易连带误删 `~/.factory`**（两者都在 `$HOME` 下，命名相似）。

这恰恰是任务强调的 **"Uninstall ≠ Delete Factory Root"** 的反面 ——
现状是**两者都没有工具支撑**，完全靠用户自觉。

---

# D. 生产风险清单

## P0（阻断生产使用）

### P0-1 — 无任何卸载能力

- **证据**：顶层命令 53 个，无 `uninstall`；`scripts/` 无卸载脚本
- **影响**：用户无法安全移除程序；误操作易连带删除业务数据
- **复现**：`factory uninstall` → `invalid choice`
- **建议**：新增 `factory uninstall [--purge-data] [--dry-run]`，
  默认只删程序保留数据，删数据必须二次确认 + 审计

### P0-2 — 无环境诊断与完整性检查

- **证据**：`doctor` 仅查 LLM provider（commands.py:4839+）
- **影响**：venv 损坏、factory.db 损坏、依赖缺失均无法被发现；
  用户只能看到底层异常栈
- **复现**：删除 `~/.factory/factory.db` 后运行 `factory status` → 底层报错，
  无"数据被破坏，建议 X"的指引
- **建议**：`factory doctor` 扩展为环境体检（见 E 节），
  provider 检查保留为其中一个 section

### P0-3 — 无 Repair，且 Diagnose 与 Reset 未区分

- **证据**：无 repair/reset 命令
- **影响**：半安装状态（venv 存在但包缺失、目录在但 db 损坏）无法恢复，
  用户唯一出路是全部重来
- **建议**：先有 Diagnose 才谈 Repair；Repair 必须白名单化 + 备份 + 审计

### P0-4 — Startup 无生命周期管理

- **证据**：`uvicorn.run()` 前台阻塞（main.py:1628）；无 stop/pidfile/daemon
- **影响**：多实例冲突、无法优雅停止、install.sh 的 `kill $SERVE_PID` 是脆弱方案
- **建议**：`factory start --serve --daemon` + `factory stop` + pidfile，
  或明确声明"只支持前台运行 + 外部进程管理器"

## P1（影响可用性/可维护性）

### P1-1 — 两套安装入口，边界未声明

- **证据**：`install.sh`（wheel）+ `setup.sh`（editable）
- **影响**：用户不知该用哪个；两者行为不同（PATH 处理、frontend 安装）
- **建议**：保留两者（合理分层），但补 README 边界说明 + 在 `--help` 中互指

### P1-2 — 安装版本号与实际不符

- **证据**：`install.sh:42 VERSION="1.1.15"` vs `pyproject.toml:7 version = "1.4.0"`
- **影响**：误导；且每次发版需手工同步第四处
- **建议**：install.sh 从 `pyproject.toml` 读取，或直接 `factory --version`

### P1-3 — factory init 语义过窄

- **证据**：只建 5 个目录（context.py:31）
- **影响**：用户以为"初始化工厂"= 可用，实际还需 provider add 等
- **建议**：文档明确"init = 目录骨架"；或增加 `--full` 做完整初始化

### P1-4 — `init --non-interactive` 参数无效

- **证据**：main.py:1609 直接 `cmd_init(ctx)`，忽略所有参数
- **影响**：install.sh 传了该参数但无效果（不报错，静默忽略）
- **建议**：实现该参数或被移除，不要"接受但忽略"

### ~~P1-5 — uvicorn 未被 install.sh 保证~~ → **已撤回（核实为不成立）**

- **初判**：install.sh 只 `pip install <wheel>`，可能没装 uvicorn
- **核实**：`pyproject.toml:19-20` 显式声明 `fastapi>=0.110`、`uvicorn>=0.29`
  ⇒ 作为传递依赖会被 pip 装入
- **结论**：**不是问题**。保留此条以记录核实过程，避免后人重复怀疑。

### P1-6 — `setup.sh` 有函数定义顺序 bug（真实）

- **证据**（实测行号）：
  ```
  L25  warn "需要 Python 3.12+ ..."      ← 使用
  L32  say() { ... }                      ← 定义
  L33  warn() { ... }                     ← 定义
  ```
- **影响**：当 Python < 3.12 时不走正常 warn，而是
  `setup.sh: line 25: warn: command not found`，随后 `exit 1`
  —— 用户看到的是脚本报错而非"请安装 Python 3.12+"的指引
- **触发条件**：仅在 Python 版本不足时触发（正常环境不会走到）
- **建议**：把 `say`/`warn` 定义提到 L25 之前

## P2（改善项）

### P2-1 — 模块级 `~/.factory` 硬编码 8+ 处

```
src/.../execution/execution_records.py:36
src/.../execution/kernel/cli.py:58
src/.../governance/audit/audit_store.py:43
src/.../organization/cli.py:60
src/.../work/change/service.py:59
src/.../work/change/changeflow/triggers.py:53
src/.../infrastructure/git/service.py:47
src/.../infrastructure/config/provider.py:48
```

均**在 import 时求值**（`Path.home() / ".factory"`），无法被 `--root` 覆盖。

**是否真的绕过 root**：经核查，`AuditStore(workspace=...)` 等接受显式参数，
`DEFAULT_*` 仅在两者都缺时才生效（audit_store.py:138-143）。
即**兜底默认**而非主动绕过 —— 但仍是 root 隔离的薄弱点。

- **建议**：改为惰性求值 + 缺失时抛错而非静默落 `~/.factory`

### P2-2 — 无操作 ID / trace_id / actor 的生命周期审计

- **证据**：`cmd_init` 只发 `SYSTEM_INIT` 事件，无 actor、无操作 ID
- **影响**：无法追溯"谁在何时初始化了哪个 root"
- **建议**：沿用 RC-03 已建立的 `AuditContext` 契约

### P2-3 — 无并发控制

- **证据**：install.sh 无锁；`ensure_dirs` 靠 `exist_ok=True` 兜底
- **影响**：两个安装同时跑可能交错
- **建议**：install 加 lock 文件

---

# E. 统一生命周期架构建议

## E.1 是否需要统一 Lifecycle Manager？

**需要，但范围要克制。**

现状核实：
```
grep "class.*LifecycleManager" src/ apps/  →  空
```

**确实没有**统一生命周期管理器。各能力散落：
- Install → bash 脚本
- Init → `cmd_init`（CLI 层）
- Startup → main.py 内联 uvicorn.run
- Doctor → `cmd_provider_doctor`（且只管 provider）

## E.2 建议架构

```
┌─────────────────────────────────────────────┐
│  CLI (apps/cli)        API (apps/api)       │
│  factory doctor/init   最小只读端点           │
│  factory repair/uninstall                    │
└──────────────┬──────────────────────────────┘
               │ 统一委托，不各自实现
┌──────────────▼──────────────────────────────┐
│  services/foundation/lifecycle.py (新增)     │
│  ┌────────────────────────────────────────┐ │
│  │ check()      Diagnose（只读）           │ │
│  │ initialize() 幂等建骨架                 │ │
│  │ repair()     白名单修复 + 备份 + 审计    │ │
│  │ uninstall()  默认保留数据 + 预览 + 确认  │ │
│  └────────────────────────────────────────┘ │
│  统一返回 {status, checks[], actions[],     │
│            audit:{audited,reason}}           │
└──────────────┬──────────────────────────────┘
               │ 作用于
┌──────────────▼──────────────────────────────┐
│  Factory Root (~/.factory 或 --root)         │
└─────────────────────────────────────────────┘
```

### 与各方的边界

| 对象 | 关系 |
|---|---|
| **CLI** | 唯一用户入口；调用 Lifecycle 服务，**不直接操作文件** |
| **API** | 先提供只读 `GET /api/v1/foundation/diagnose`；写能力后续评估 |
| **Installer (bash)** | 保留为**引导层**（venv/包安装），装完后调用 `factory doctor` 验证；不重写为 Python |
| **Factory Root** | 唯一数据权威，Lifecycle 只读写它，不另建 |
| **MCP Installer** | **不合并**。MCP 是"在一个 Root 内安装某个 Server"，与"安装 Factory 本身"是不同层 |

### 三个必须明确的语义区分

| 操作 | 是否改数据 | 是否需要授权 |
|---|---|---|
| **Diagnose**（check） | ❌ 只读 | 否 |
| **Repair** | ✅ 改，但白名单 + 备份 | 是 |
| **Reset** | ✅✅ 删除数据 | 强授权 + 明确输入 |

**当前三者都没有实现，也就谈不混淆。但未来实现时必须从一开始就分开命名**
（`factory doctor` / `factory repair` / `factory reset`，不得合并为 `--fix`）。

## E.3 不建议做的事

1. **不要把 MCP Installer 并入通用安装器** —— 层次不同
2. **不要用 Python 重写 install.sh** —— venv 自身引导用 bash 更稳
3. **不要让 `doctor` 自动修复** —— 违反 Diagnose/Repair 分离
4. **不要新建第二套 Root 概念** —— 继续用 `--root`

---

# F. 下一阶段实施任务

## F-1：`factory doctor` 扩展为真实环境体检

| 项 | 内容 |
|---|---|
| **目标** | 检测目录/db/依赖/配置完整性，输出结构化 `checks[]` |
| **文件** | `apps/cli/commands.py`（doctor 分支）、新增 `src/ai_factory_os/services/foundation/diagnose.py` |
| **前置** | 无（可立即做） |
| **验收** | 注入"db 损坏""目录缺失""uvicorn 未装"，doctor 均能定位并给建议 |
| **验证方法** | 隔离 Root + monkeypatch 破坏各组件 |
| **冲突风险** | 低。`commands.py` 有 Codex 改动，需先核对 |

## F-2：`factory uninstall`（默认保留数据）

| 项 | 内容 |
|---|---|
| **目标** | 程序卸载，默认**不碰** `~/.factory` |
| **文件** | `apps/cli/main.py`（新命令）、`services/foundation/uninstall.py` |
| **前置** | F-1（先能诊断再谈卸载） |
| **验收** | `--dry-run` 列出将删项；真实卸载后 `~/.factory` SHA 不变 |
| **验证方法** | 隔离 venv 目录 + 隔离 Root，比对数据哈希 |
| **冲突风险** | 中。`main.py` 是 Codex 活跃文件 |

## F-3：`factory repair`（白名单 + 备份）

| 项 | 内容 |
|---|---|
| **目标** | 只修明确白名单项（重建缺失目录、重建空 db） |
| **文件** | `services/foundation/repair.py` |
| **前置** | F-1（必须先能识别问题） |
| **验收** | 每项修复前自动备份、修复后自动验证、写审计 |
| **验证方法** | 破坏 → repair → 验证恢复；确认用户业务表未被清空 |
| **冲突风险** | 低（新模块） |

## F-4：服务生命周期（start/stop/status）

| 项 | 内容 |
|---|---|
| **目标** | pidfile + daemon + `factory stop` |
| **文件** | `apps/cli/main.py`、`services/foundation/service.py` |
| **前置** | 无 |
| **验收** | start 后 stop 能真实终止进程；重复 stop 幂等 |
| **验证方法** | 隔离端口 + `ps` 验证进程数 |
| **冲突风险** | **高**。`main.py:1617-1636` 是 Codex 可能改动的区域 |

## F-5：install.sh 版本号与依赖校验

| 项 | 内容 |
|---|---|
| **目标** | 版本从 pyproject 读取；显式验证 uvicorn |
| **文件** | `scripts/install.sh` |
| **前置** | 无 |
| **验收** | 横幅版本 == `factory --version`；无 uvicorn 时安装即报错 |
| **验证方法** | 隔离 venv 下跑 install.sh |
| **冲突风险** | 低 |

**建议顺序**：F-5（低风险快赢）→ F-1（诊断是地基）→ F-2 / F-3 → F-4（风险最高最后做）

---

# G. 最终结论

## 1. 当前安装与基础生命周期已经具备什么？

- **安装**：一套可用的 bash 脚本（wheel 分发）+ 一套开发用脚本（editable）
- **初始化**：`factory init` 幂等创建 5 个目录 + 事件库
- **启动**：`factory start --serve` 前台跑 uvicorn
- **配置体检**：`doctor` 能查 LLM provider 是否可用

## 2. 哪些能力真正经过生产级验证？

**严格说：零项达到 PRODUCTION_VERIFIED。**

- `install.sh` 在 `--deploy` 路径有健康检查（L137-148），但那是脚本内联，无测试
- `factory init` 幂等性有代码保证（`exist_ok=True`），但**无专门测试**
- 其余能力无测试、无隔离验证

对比：MCP Installer（`mcp_installer.py`，1567 行）有完整测试与实测，
但它是**领域级**能力，不能证明 Factory 自身安装可用。

## 3. 哪些是 P0 阻断问题？

| # | 问题 |
|---|---|
| P0-1 | 无任何卸载能力 |
| P0-2 | 无环境诊断（doctor 名不副实） |
| P0-3 | 无 Repair，且 Diagnose/Repair/Reset 未区分（因为都还没有） |
| P0-4 | Startup 无生命周期管理（无 stop/daemon/pidfile） |

## 4. 哪些可以复用，哪些存在重复实现？

**可复用**：
- `FactoryContext` / `--root` 契约（干净、参数化、幂等）
- `AuditContext`（RC-03 刚建立，可直接用于生命周期审计）
- MCP Installer 的失败保护模式（备份、只删自有文件）—— 作为**参考**而非复用

**重复实现**：
- `install.sh` vs `setup.sh`（合理分层，但缺边界声明）
- `doctor`（CLI）vs `setup.sh --check`（dev）—— 目标不同但都叫"检查"，易混淆

**不存在重复**：
- 没有两套 Root 概念 ✓
- 没有两套 init 实现 ✓（只有 `cmd_init` 一处）

## 5. 下一步最小实施范围？

**F-5 + F-1**：先修版本号（10 分钟），再做环境诊断（这是所有其他能力的地基）。

没有 Diagnose，Repair 无从下手；没有 Repair，Uninstall 不敢做。

---

## 附：本轮保护声明

| 项 | 状态 |
|---|---|
| 修改源码 | ❌ 未改 |
| 修改配置/数据 | ❌ 未改 |
| 执行真实安装/卸载/初始化 | ❌ 未执行 |
| 修改 Git 工作区 | ❌ 未改（HEAD `1b436056` 未变，stash 0） |
| commit/push/reset/clean/stash | ❌ 未执行 |
| 读取 `~/.factory` | ✅ **只读**（`ls` / `du` / `find -type f`） |
| 生产数据变更 | ❌ 无 |

**所有结论均来自源码只读检查，标注了文件路径与行号。**
需要真实操作的项已标注为 UNVERIFIED，见下。

## 附：UNVERIFIED 项

| 项 | 原因 | 建议验证方案 |
|---|---|---|
| install.sh 真实安装 | 只读约束，不能真装 | 隔离 venv + 隔离 HOME 跑 `--dir /tmp/x` |
| init 失败是否留半成品 | 需真实破坏 | 隔离 Root + 只读父目录 |
| start --serve 真实启动 | 会起进程 | 隔离端口 + 用完即 kill |
| 卸载缺失的影响面 | 无卸载可测 | 只能静态判断 |

---

**本轮只读审计完成。等待用户决定后续实施。**
