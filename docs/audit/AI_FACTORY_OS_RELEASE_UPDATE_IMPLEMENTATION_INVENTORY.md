# AI Factory OS — Foundation P1 Release & Update Management 代码现状盘点

> 任务性质：**只读盘点**。本轮不修改任何业务代码、配置、测试或既有报告，不执行安装/卸载/升级/迁移，不访问或修改生产 `~/.factory`，不执行任何 Git 写操作。
>
> 调查基线：
> - 仓库：`/home/shenl/projects/AI_factory_OS/ai-software-factory`
> - 分支：`main`
> - HEAD：`955b238420c81bce46d36e9561f4c5e5e4957845`（与 `origin/main` 同点）
> - 工作区：初始 330 个变更条目（大量属于其他并行 Agent），暂存区为空，stash 为 0
> - 本报告目标文件：本轮创建前**不存在**
>
> 状态词表（全文统一）：
>
> | 状态 | 含义 |
> |---|---|
> | `IMPLEMENTED` | 存在真实实现，且能从真实入口到达 |
> | `PARTIALLY_IMPLEMENTED` | 有部分真实实现，但关键环节缺失或语义不一致 |
> | `DECLARED_ONLY` | 只有声明、注册表条目、文档或预留字段，没有真实实现 |
> | `MISSING` | 不存在 |
> | `UNKNOWN` | 现有证据不足以判断 |

---

## 0. 调查范围与方法

本轮回答一个问题：**当前 AI Factory OS 距离完整的版本发布、更新、升级、迁移和回滚体系，还缺少什么？**

调查覆盖六个面：版本管理、构建与发布、安装与升级、运行时生命周期、数据与配置迁移、CLI/API 入口。

方法约束：

- 以**当前工作区代码**为事实源，不以文档、注册表 `status` 字段或 Git 历史代替实现证据。
- 区分**内部 Python API**、**HTTP API** 和 **CLI**；三者不可互相顶替。
- 区分**产品发布（OS 包）**、**业务 Release（制品放行）**、**执行恢复（Run checkpoint）**、**备份恢复（数据快照）**、**包卸载（移除）**、**进程重启（Lifecycle）**——这些概念不可互换。
- “代码存在 ≠ 能力可用”；“测试通过 ≠ 生产可用”；“`pip install -U` ≠ 完整升级系统”。

---

## 1. 现状总表

### 1.1 版本管理

| 能力 | 状态 | 证据 |
|---|---|---|
| 产品版本唯一事实源 `pyproject.toml` | `IMPLEMENTED` | `pyproject.toml:7` `version = "1.4.0"` |
| CLI `-v/--version/version` | `IMPLEMENTED` | `apps/cli/main.py:1604-1614`，读 `importlib.metadata.version("ai-software-factory")` |
| 安装包元数据版本 | `IMPLEMENTED` | `egg-info/PKG-INFO` 与已安装 dist-info 均为 `1.4.0` |
| API 产品版本暴露（HTTP 端点） | `MISSING` | `apps/api/main.py:919` FastAPI `version="0.1.0"` 硬编码；无版本端点 |
| 版本 bump 自动化 | `PARTIALLY_IMPLEMENTED` | `scripts/bump_version.sh` 只改 `pyproject.toml` + `CHANGELOG.md` + `docs/FEATURES.md`，不更新 `README.md`；使用不可移植的 `sed -i ''` |
| 版本一致性校验 | `PARTIALLY_IMPLEMENTED` | `scripts/smoke_chain_links.py:4005-4061` 校验多处版本并防倒退，但不在 CI 阻塞执行，也不校验 bump 脚本本身 |
| 次要/遗留版本常量 | `PARTIALLY_IMPLEMENTED` | `apps/cli/__init__.py:4` `__version__ = "0.2.0"`（无真实调用者）；`apps/desktop/src-tauri/Cargo.toml:3` `0.1.0`（独立组件版本） |

### 1.2 构建与发布

| 能力 | 状态 | 证据 |
|---|---|---|
| wheel/sdist 构建 | `IMPLEMENTED` | `scripts/check_wheel.sh:48-53`；`scripts/install.sh:125-136` |
| 干净环境安装 + 真命令验证 | `PARTIALLY_IMPLEMENTED` | `scripts/check_wheel.sh:55-78` 构建→干净 venv→安装→跑命令→起服务探 `/`、`/status`、`/api/trees`；但 `:69` 默认 `FACTORY_ROOT=$HOME/.factory`，未隔离时直接触碰生产根 |
| CI（lint/import/smoke） | `PARTIALLY_IMPLEMENTED` | `.github/workflows/ci.yml:1-47`，仅 push main / PR 触发；无 pytest、无 wheel 构建、无干净安装、无发布 |
| 自动化发布工作流（PyPI / GitHub Release） | `MISSING` | `.github/workflows/` 仅有 `ci.yml`；`docs/release.md:33-37` 仅为人工 `git tag` + `gh release create` 步骤 |
| 制品存储 / Release Manifest | `MISSING` | 无相关脚本或工作流 |
| 校验和 / 签名 | `MISSING` | 未发现 sha256 manifest、GPG、sigstore、cosign |
| 发布渠道（stable/beta） | `MISSING` | 无渠道定义或渠道化制品 |
| 发布门禁 `release_gate` | `DECLARED_ONLY` | `src/ai_factory_os/plugins/tools/registry.py:107` 标记 `implemented`，引用的 `factory eval --gate` 命令不存在 |
| Git tag 与版本对齐 | `PARTIALLY_IMPLEMENTED` | 仓库有 79 个 `v*` tag，最新 `v1.3.50`；产品版本 `1.4.0` 无对应 `v1.4.0` tag |

### 1.3 安装与升级

| 能力 | 状态 | 证据 |
|---|---|---|
| 基础 wheel/源码安装 | `IMPLEMENTED` | `scripts/install.sh:130-151`；`pyproject.toml:24-31,52-63` |
| 安装后版本一致性校验 | `IMPLEMENTED` | `scripts/install.sh:154-179`，隔离模式读 `importlib.metadata` 并与事实源比对 |
| `factory update` | `PARTIALLY_IMPLEMENTED` | `apps/cli/main.py:2852-2942`：`git pull --ff-only` + `pip install -e .`；无锁、无备份、无健康校验、无回滚；失败仅打印告警，仍输出“更新完成” |
| `factory update --check` | `PARTIALLY_IMPLEMENTED` | 仅本地版本 + 本地 `git status`，不拉取远端、不比较远端版本；调用入口会 `ctx.ensure_dirs()` 创建目录，**并非目录只读** |
| 升级编排（staging / 原子切换） | `MISSING` | 无 staging 安装、无原子环境切换 |
| 安装/升级锁与并发保护 | `MISSING` | `scripts/install.sh` 与 `factory update` 均无锁 |
| 升级前备份与失败回滚 | `MISSING` | 未与 `services/operations/backup.py` 集成 |
| 系统级 `update` HTTP API | `MISSING` | 未发现 `/api/system/update` 或等价路由（旧文档所述接口为历史陈述） |

### 1.4 运行时生命周期（Foundation 复用评估）

| 能力 | 状态 | 证据 |
|---|---|---|
| Doctor | `IMPLEMENTED` | `src/ai_factory_os/services/foundation/diagnose.py`；测试 `scripts/test_f1_factory_doctor.py`（36 项） |
| Repair | `PARTIALLY_IMPLEMENTED` | `services/foundation/repair.py:189-192` 仅注册 `CreateDirAction`（`create_missing_dir`）；不做迁移/升级/回滚 |
| Uninstall（包移除） | `IMPLEMENTED` | `services/foundation/uninstall.py`，基于 pip `RECORD`/`INSTALLER`/dist-info；保留数据根与共享依赖 |
| Lifecycle（API 进程启停/重启） | `IMPLEMENTED` | `services/foundation/lifecycle.py`；状态机含 STOPPED/STARTING/RUNNING/UNHEALTHY/STOPPING/FAILED/UNKNOWN；`restart()` 为 Stop→Verify→Start（`:606-629`） |
| Lifecycle 作为升级编排基础 | `PARTIALLY_IMPLEMENTED` | 可复用做“停—换—启”与健康校验，但仅管理 Factory API 进程，不含升级事务、备份、版本切换 |

### 1.5 数据与配置迁移

| 能力 | 状态 | 证据 |
|---|---|---|
| 中央迁移框架 | `MISSING` | 未发现 migration registry / runner / `PRAGMA user_version` |
| SQLite schema 迁移 | `MISSING` | `infrastructure/events/store.py:25-54` 仅 `CREATE TABLE IF NOT EXISTS` |
| 局部索引自愈/重建 | `PARTIALLY_IMPLEMENTED` | `services/learning/history_search.py:30,104-126`（`_SCHEMA_VERSION=3`）；`infrastructure/retrieval/knowledge_store.py:80,431-439`（版本不符返回空索引，不迁移） |
| 配置 schema 版本约束 | `PARTIALLY_IMPLEMENTED` | `infrastructure/storage/config.py:41-45` 有 `version` 字段，无强制校验/迁移 |
| 旧项目目录惰性迁移 | `PARTIALLY_IMPLEMENTED` | `services/organization/space.py:261-274` `migrate_legacy`，仅补目录镜像且幂等 |
| 契约 schema 版本 | `PARTIALLY_IMPLEMENTED` | `services/organization/artifact_contract.py:23,64-85`，`schema_version` 缺省时静默补默认值 |
| Plugin/Agent/Runtime 版本兼容迁移 | `MISSING` | `infrastructure/plugins/mcp_installer.py:806-809` 仅记录 `schema_version: 1`，无迁移器 |

### 1.6 回滚与恢复

| 能力 | 状态 | 证据 |
|---|---|---|
| 数据备份 / 清单 / 恢复（CLI） | `IMPLEMENTED` | `services/operations/backup.py:47-150`；CLI `apps/cli/domains/operations.py:44-56`，dispatch `apps/cli/main.py:5091-5119` |
| 备份恢复 HTTP API | `MISSING` | 未发现对应路由 |
| 备份恢复专项测试 | `UNKNOWN` | 未定位到直接测试；未做全量检索结论 |
| 业务 Release（制品放行）服务 | `IMPLEMENTED`（内部 Python API） | `services/delivery/release_service.py:111-354` |
| 业务 Rollback 服务 | `IMPLEMENTED`（内部 Python API） | `services/operations/rollback_service.py`（`create`/`_transition`/`_validate_target` 等） |
| 业务 Release/Rollback 的 CLI/API | `MISSING` | 未发现 CLI 命令或 HTTP 路由 |
| OS 包级回滚 / 版本切换 | `MISSING` | 无版本目录、无切换器 |
| 升级失败回滚 | `MISSING` | 未与备份或 Lifecycle 组合 |

### 1.7 CLI / API 对等

| 能力 | CLI | HTTP API | 状态 |
|---|---|---|---|
| 版本查询 | `-v/--version` ✅ | ❌ | API `MISSING` |
| update check | `factory update --check` ✅（仅本地） | ❌ | `PARTIALLY_IMPLEMENTED` |
| update 执行 | `factory update` ✅（无安全护栏） | ❌ | `PARTIALLY_IMPLEMENTED` |
| upgrade（OS 包） | ❌ | ❌ | `MISSING` |
| migration plan/execute | ❌ | ❌ | `MISSING` |
| rollback（OS 包） | ❌ | ❌ | `MISSING` |
| release 查询（业务） | ❌ | ❌ | `MISSING` |
| backup / restore | `factory backup` ✅ | ❌ | `IMPLEMENTED`（CLI only） |
| Doctor / Repair / Uninstall / Lifecycle | ✅ | ✅ | `IMPLEMENTED` / `PARTIALLY_IMPLEMENTED` |

> 注意：`factory mcp install/update/uninstall` 是 **MCP Server 包生命周期**，不是 OS 产品升级；不得作为发布管理证据。

---

## 2. 版本管理现状

### 2.1 权威事实源

- `pyproject.toml:5-7`：`[project] version = "1.4.0"`，是产品版本事实源。
- `pyproject.toml:24-31`：console script `factory = "apps.cli.main:main"`。
- `pyproject.toml:37-63`：自动包发现 + `apps.api` 的 `*.html` package-data（`index.html`、`status.html` 打不进 wheel 会 500，历史事故点）。

### 2.2 CLI 版本路径

- `apps/cli/main.py:1604-1614`：拦截 `-v/-V/--v/version/-version`，打印 `AI Factory OS  v{版本}`；读 `importlib.metadata.version("ai-software-factory")`，失败输出 `unknown（包元数据读不到）`，不编造。
- `apps/cli/main.py:2812-2820`：`_pkg_version()` 供 `update` 展示，读 `legacy_paths.REPO_ROOT/pyproject.toml`，失败回退 `"dev"`。
- `src/ai_factory_os/infrastructure/legacy_paths.py:16-27`：向上查找 `pyproject.toml` + `src/` 确定仓库根。

### 2.3 不一致与隐患

1. **两套读版本路径**：CLI `--version` 读安装元数据；`update` 读工作区 `pyproject.toml`。在 editable 安装且仓库有未提交版本改动时，两者可能不同。
2. **API 版本硬编码**：`apps/api/main.py:919` FastAPI `version="0.1.0"`，既非产品版本也非动态读取。
3. **遗留常量**：`apps/cli/__init__.py:4` `0.2.0`（无真实调用者，属死常量）。
4. **组件版本**：`apps/desktop/src-tauri/Cargo.toml:3` `0.1.0`；内部包 `infrastructure/process/__init__.py:20`、`services/execution/kernel/__init__.py:27` 亦为 `0.1.0`。这些是组件/内部版本，不应被误认为产品 SSOT。
5. **bump 脚本与发版文档不一致**：`scripts/bump_version.sh:14-31` 改 `pyproject.toml`、`CHANGELOG.md`、`docs/FEATURES.md`；`docs/release.md:6-14` 要求 `pyproject.toml`、`README.md`、`CHANGELOG.md`。二者互相矛盾，且脚本 `sed -i ''` 为 BSD 语法，GNU/Linux 下会失败。
6. **tag 滞后**：最新 tag `v1.3.50`，产品已 `1.4.0`，HEAD 未打 tag。

### 2.4 版本一致性校验

`scripts/smoke_chain_links.py:4005-4061` 校验多处版本一致并防倒退，但：

- CI 未将其作为阻塞门禁；
- 未覆盖 `bump_version.sh` 本身；
- 未覆盖 API 硬编码版本、`apps/cli/__init__.py` 死常量。

**结论**：版本事实源单一，但“读取路径、bump 自动化、API 暴露、tag 对齐、CI 校验”均未闭环。

---

## 3. 构建和发布现状

### 3.1 已存在

- `scripts/check_wheel.sh:48-53`：构建 wheel。
- `:55-64`：干净 venv 安装并运行 `factory -v`。
- `:66-78`：从安装产物运行 `project list`、`status`、`console activity`、`kanban`，起 `factory serve` 探 `/`、`/status`、`/api/trees` 必须 200。
- `scripts/install.sh:125-136`：源码构建 wheel 或使用 `--wheel`。
- `.github/workflows/ci.yml:24-47`：安装 dev 依赖、`ruff`（`|| true` 不阻塞）、`check_imports.py`、CLI smoke。

### 3.2 关键缺口

| 缺口 | 证据 | 风险 |
|---|---|---|
| CI 无 pytest | `ci.yml` 注释说明 `tests/` 已删，未接入 `scripts/test_*.py` | 回归只能靠本地人工 |
| CI 无 wheel 构建/安装 | `ci.yml` 仅 editable 安装 | 打包病无法在 CI 拦截（历史上 v1.3.1、v1.3.9 均属此类） |
| 无自动发布 | 仅 `ci.yml` | 发版完全人工 |
| 无制品/校验和/签名 | 未发现 | 无法验证制品来源与完整性 |
| 无发布渠道/Manifest | 未发现 | 无法做 stable/beta 灰度或回滚到指定制品 |
| `check_wheel.sh` 默认生产根 | `:69` `FACTORY_ROOT="${FACTORY_ROOT:-$HOME/.factory}"` | 未隔离运行会读写生产数据 |
| `deploy_e2e.sh` 过时 | `scripts/deploy_e2e.sh:12-51` 引用 `init --force`、`start backend`、`/health`、`/ready`、`/version` | 当前路由枚举无这些端点，脚本不能作为有效发布证据 |

### 3.3 结论

**构建能力存在（脚本级），发布体系不存在。** 当前是“人工构建 + 人工安装 + 人工 tag/release 命令”的作坊流程，没有可重复、可验证、可回滚的发布流水线。

---

## 4. 安装和升级现状

### 4.1 安装

`scripts/install.sh` 真实流程：

1. `:19` 默认 `INSTALL_DIR=$HOME/factory-venv`。
2. `:43-80` 源码安装时从 `pyproject.toml` 读版本，构建 wheel 或使用 `--wheel`。
3. `:146-151` 已存在 venv 则复用（“升级安装”），否则新建；`pip install --upgrade pip`；`pip install "$WHEEL_PATH"`。
4. `:154-179` 隔离模式读取安装元数据并与事实源比对，不一致则退出。
5. `:195-231` 可选 `init` 或 `start --serve` + `/api/health` 探测。

已具备：真实安装、版本校验、基本验证。

缺失：

- **无安装锁 / 升级锁**，并发执行会互相踩踏；
- **无 staging + 原子切换**，`pip install` 中途失败可能留下半更新环境；
- **无升级前备份**；
- **无失败回滚**；
- **无健康校验后的自动回退**；
- `~/factory-venv` 当前仍是旧版本（不属于本任务处理范围，但会影响“安装环境版本”证据解读）。

### 4.2 升级（`factory update`）

`apps/cli/main.py:2852-2942` 真实行为：

- `--check`：打印 `_pkg_version()` + 本地 `git -C REPO_ROOT status --porcelain`；**不 fetch、不比较远端**。
- 无参：`git pull --ff-only` → `pip install -e .`；任一步失败只记录 `*_error` 并打印告警，最后仍输出“更新完成”。
- `<module>`：仅接受 `core/console/exec/org`，并说明为“设计预留”，实际随整体更新。

关键问题：

1. **无锁**：并发 update 可同时 `git pull` 与 `pip install`。
2. **无备份/无回滚**。
3. **无健康校验**（不调用 Doctor / Lifecycle status）。
4. **失败被弱化**：非零退出码不改变最终“更新完成”语义，也没有非零退出码返回。
5. **只支持 editable git 工作区**：对 wheel 安装用户不成立。
6. `--check` 并非目录只读：CLI 入口 `ctx.ensure_dirs()` 会在 root 下创建标准目录。

### 4.3 结论

| 能力 | 状态 |
|---|---|
| 首次安装 | `IMPLEMENTED` |
| 版本校验安装 | `IMPLEMENTED` |
| 升级流程 | `PARTIALLY_IMPLEMENTED` |
| 升级安全（锁/备份/原子/回滚/健康） | `MISSING` |
| 发布级升级（从制品升级，非 git 工作区） | `MISSING` |

---

## 5. 数据与配置迁移现状

### 5.1 现有局部版本机制

| 位置 | 机制 | 行为 |
|---|---|---|
| `infrastructure/events/store.py:25-54` | `CREATE TABLE IF NOT EXISTS events (...)` | 只建表，无 `user_version`、无迁移 |
| `services/learning/history_search.py:30,104-126` | `_SCHEMA_VERSION = 3`，`meta` 表记录 | 版本不符或 FTS 缺失时**重建索引自愈**（局部） |
| `infrastructure/retrieval/knowledge_store.py:80,431-439` | `_INDEX_VERSION = 1` | 版本不符返回空索引，**不迁移** |
| `services/organization/artifact_contract.py:23,64-85` | `CONTRACT_SCHEMA_VERSION = 1` | 读取时 `setdefault` 补默认版本 |
| `infrastructure/plugins/mcp_installer.py:806-809` | 安装记录 `schema_version: 1` | 仅记录，无迁移器 |
| `infrastructure/storage/config.py:41-45` | YAML `version: "1.0.0"` | 有字段，无强制/迁移 |
| `services/organization/space.py:261-274` | `migrate_legacy()` | 旧项目目录镜像回填，幂等，局部 |

### 5.2 缺口

- **无统一迁移注册表/执行器**：无法回答“当前数据是哪个版本、需要哪些步骤”。
- **无迁移计划（plan）与执行（execute）分离**：无法 dry-run。
- **无迁移审计与证据**：迁移过程不可追溯。
- **无 Plugin/Agent/Runtime 版本兼容矩阵**：升级后旧插件/旧 Agent Profile 行为未知。
- **无配置迁移**：配置文件字段演进无迁移路径。
- **无备份—迁移—校验—回滚事务**：迁移失败只能人工处理。

### 5.3 结论

**存在若干局部、自愈式的版本兼容逻辑，但不存在产品级数据/配置迁移体系。**

---

## 6. 回滚与恢复现状

### 6.1 已存在但语义不同

| 服务 | 真实语义 | CLI | HTTP API | 测试 |
|---|---|---|---|---|
| `services/operations/backup.py` | 数据目录 tar.gz 备份 / 清单 / 文件级恢复 | ✅ `factory backup create/list/restore` | ❌ | `UNKNOWN`（未定位到直接测试） |
| `services/delivery/release_service.py` | **业务制品 Release**（PENDING→…→RELEASED/FAILED） | ❌ | ❌ | 间接（`scripts/test_approval_status_contract.py` 覆盖门禁） |
| `services/operations/rollback_service.py` | **业务制品 Release 回滚**（基于 release 证据 + Artifact Lifecycle） | ❌ | ❌ | 间接（同上） |
| Foundation Uninstall | **包移除**，保留数据根 | ✅ | ✅ | `scripts/test_f3_factory_uninstall.py`（41 项） |
| Foundation Lifecycle restart | **进程重启** | ✅ | ✅ | `scripts/test_f4_startup_lifecycle.py` |
| `factory recover` / `checkpoint` | 执行域恢复（任务/Run 级） | ✅ | 未确认 | 未在本轮深入 |

### 6.2 明确缺失

- **OS 包级回滚**：没有“恢复到上一版本 wheel / 上一代码版本”的能力。
- **升级失败自动回滚**：没有把备份 + 版本切换 + 健康校验串起来的事务。
- **版本切换器**：没有多版本共存目录或指针切换。
- **回滚演练/证据**：无回滚演练脚本或验收标准。

### 6.3 结论

**“备份恢复”“业务制品回滚”“包卸载”“进程重启”都存在，但不能拼成“OS 升级回滚”。** 必须显式区分，避免用局部能力冒充发布回滚。

---

## 7. CLI/API 入口与调用链

### 7.1 CLI

顶层命令（实测 parser）：`agent, approval, arch, backup, chain, change, checkpoint, console, conversation, create, dashboard, demo, discover, doctor, evd, event, exec, execution, git, help, history, init, intelligence, kanban, knowledge, llm, mcp, memory, metrics, model, org, plugin, product, project, provider, recover, repair, restart, run, run-status, runtime, serve, skill, start, status, stop, task, tasktree, tool, understand, uninstall, update, validate, verification, workflow, workspace`。

**不存在**顶层 `upgrade`、`migrate`、`migration`、`rollback`、`release`。

关键调用链：

- 版本：`apps/cli/main.py:1604-1614` → `importlib.metadata.version`。
- update：`apps/cli/main.py:626`（分发）→ `apps/cli/domains/platform.py:49-56`（parser）→ `_dispatch_update`（`apps/cli/main.py:2852-2942`）→ `git pull` + `pip install -e .`。
- backup：`apps/cli/domains/operations.py:44-56`（parser）→ `apps/cli/main.py:5091-5119`（dispatch）→ `services/operations/backup.py`。
- Doctor/Repair/Uninstall/Lifecycle：CLI → `services/foundation/*`（统一服务），详见第 8 节。

### 7.2 HTTP API（当前实际路由枚举）

Foundation：

- `GET /api/foundation/diagnose`
- `GET /api/foundation/repair/actions`
- `GET/POST /api/foundation/repair/plan`
- `POST /api/foundation/repair/execute`
- `GET /api/foundation/uninstall/info`
- `GET /api/foundation/uninstall/plan`
- `POST /api/foundation/uninstall/execute`
- `GET /api/foundation/service/status`
- `POST /api/foundation/service/start|stop|restart`

Plugin：

- `GET/POST /api/v1/plugins`
- `GET /api/v1/plugins/{plugin_id}`
- `GET /api/v1/plugins/{plugin_id}/status|health`
- `POST /api/v1/plugins/{plugin_id}/enable|disable`
- `POST /api/v1/plugins/resolve`

MCP：

- `GET/POST /api/v1/mcp/installations`
- `GET/DELETE /api/v1/mcp/installations/{plugin_id}`
- `POST /api/v1/mcp/installations/{plugin_id}/update`
- `GET /api/v1/mcp/servers`
- `GET /api/v1/mcp/servers/{server_id}`
- `POST /api/v1/mcp/servers/{server_id}/start|stop`
- `GET /api/v1/mcp/servers/{server_id}/status|tools`
- `POST /api/v1/mcp/servers/{server_id}/tools/{tool_name}/call`

其他：`/api/health`、`/status`、`/api/trees`、chat、LLM/provider/model、conversations、evidence、verifications。

### 7.3 API 明确缺失

- 产品版本端点（如 `GET /api/v1/system/version`）
- update check / update plan / upgrade
- migration plan / migration execute
- OS rollback
- release 查询（业务 Release 的 HTTP 暴露）
- backup / restore API

旧文档中出现的 `/api/system/update`、`/version`、`/health`、`/ready`、`/api/monitor`、`/api/board/audit` 在当前路由枚举中**不存在**，应视为历史陈述，不得作为现状证据。

### 7.4 CLI/API 对等结论

- Foundation 域：CLI 与 API 均可用，且调用同一服务（Doctor/Repair/Uninstall/Lifecycle）。
- 发布/升级/迁移/回滚：CLI 仅 `update`（部分）与 `backup`；API 基本为空。
- **不存在“API First，CLI/API 同步交付”的发布管理面。**

---

## 8. 可复用现有服务

### 8.1 Doctor（可复用为升级前后检查）

- `services/foundation/diagnose.py`，检查 F1-01～F1-07：安装版本、root、配置、SQLite/JSON 存储、外部 git/node/npm、服务状态、Plugin/MCP 注册。
- 测试：`scripts/test_f1_factory_doctor.py`（36 项，含只读与脱敏）。
- 限制：不比较源码与安装版本；工具缺失时可能 `SKIPPED`。
- 结论：可直接作为**升级前基线**与**升级后校验**的检查器，但不能替代迁移。

### 8.2 Repair（可复用为“修复缺失目录”，不能当迁移）

- `services/foundation/repair.py:189-192` 仅注册 `CreateDirAction`。
- `factory repair status` 明确声明不承担 Reset / Uninstall / Upgrade / Migration / Rollback。
- 测试：`scripts/test_f2_factory_repair.py`（32 项）。
- 结论：可复用其 plan/execute 框架，但当前无迁移 action。

### 8.3 Uninstall（可复用为“旧版本移除”）

- `services/foundation/uninstall.py`：以 pip `RECORD`/`INSTALLER`/`top_level.txt`/dist-info 为安装事实，保留 Factory Root 数据，避免删除共享依赖。
- 测试：`scripts/test_f3_factory_uninstall.py`（41 项）。
- 结论：可作为“升级后清理旧包”或“回滚到未安装态”的基础，但不是版本切换。

### 8.4 Lifecycle（可复用为升级编排的停/启/验证）

- `services/foundation/lifecycle.py`：仅管理 Factory API 进程；身份校验 `pid + starttime + cmdline 特征 + root`（`:94-180`）；状态机 7 态；`restart()` Stop→Verify→Start（`:606-629`）。
- 测试：`scripts/test_f4_startup_lifecycle.py`，覆盖初始停止、只读 status、完整生命周期、重复 start、restart、陈旧 PID、外来进程/PID 复用、错误 root、端口冲突、多 root 隔离、stop 后无孤儿。
- 结论：可作为升级事务的**执行器**，但升级事务本身（版本、备份、迁移、回滚）仍需新建。

### 8.5 Backup（可复用为升级前快照）

- `services/operations/backup.py:47-150`，tar.gz 备份、清单、文件级恢复。
- 未与升级流程集成。
- 结论：可直接作为升级前快照与回滚数据源，但需补事务语义与测试。

### 8.6 业务 Release/Rollback（不可复用为 OS 发布）

- `services/delivery/release_service.py`、`services/operations/rollback_service.py` 是**业务制品放行/回滚**，与 OS 包发布无关。
- 结论：不得混用；只能在概念命名上借鉴“状态机 + 证据 + 门禁”的设计。

---

## 9. 缺失能力及风险

### 9.1 缺失能力清单

| # | 缺失能力 | 风险等级 | 依据 |
|---|---|---|---|
| G1 | 自动化构建/测试/安装/发布流水线 | P1 | CI 无 pytest、无 wheel、无 publish |
| G2 | Release Manifest + 校验和 + 签名 + 渠道 | P1 | 无制品治理，无法验证来源完整性与可追溯性 |
| G3 | 版本 bump 自动化与三处/多处同步一致 | P1 | `bump_version.sh` 与 `docs/release.md` 冲突；脚本不可移植 |
| G4 | API 产品版本与发布信息端点 | P1 | `apps/api/main.py:919` 硬编码 `0.1.0`；无端点 |
| G5 | 安全升级编排（锁/备份/原子切换/健康/回滚） | P0 | `factory update` 无任何护栏；并发可破坏环境 |
| G6 | 安装/升级并发锁 | P1 | `install.sh`、`update` 均无锁 |
| G7 | 统一迁移框架（plan/execute/审计） | P0 | 无中央迁移；数据格式演进无路径 |
| G8 | Plugin/Agent/Runtime 版本兼容矩阵 | P1 | 无兼容性校验与迁移 |
| G9 | 升级前自动备份 + 失败回滚 | P0 | 备份服务未接入升级 |
| G10 | OS 包级回滚 / 版本切换 | P0 | 不存在 |
| G11 | CLI/API 对等（update/migration/rollback/release） | P1 | API 基本为空 |
| G12 | 发布 tag 与产品版本对齐 | P2 | `1.4.0` 无 `v1.4.0` tag |
| G13 | 升级演练与验收脚本 | P1 | `deploy_e2e.sh` 过时，不能作为有效证据 |
| G14 | 发布门禁真实实现（`factory eval --gate`） | P1 | registry 标 `implemented` 但命令不存在（`DECLARED_ONLY`） |

### 9.2 复合风险

1. **“更新完成”语义不可信**：`update` 在 git/pip 失败时仍打印“更新完成”，属于失败伪装成功。
2. **生产根被误触**：`check_wheel.sh` 默认 `$HOME/.factory`，未隔离运行会污染生产。
3. **数据演进无回退**：迁移框架缺失 + 无升级前备份，任何格式变更都可能不可逆。
4. **发布不可复现**：人工 tag/release + 无制品清单，无法证明“线上跑的是哪个制品”。
5. **API 无法驱动发布**：Web/Desktop/Mobile/External Agents 无发布管理入口，违背 API First。

---

## 10. 可直接进入实施的任务清单

> 以下为**实施候选**，按依赖排序。本轮仅盘点，不实施。

### P0（阻断生产级发布/升级）

| 任务 | 内容 | 依赖 | 验收 |
|---|---|---|---|
| T-REL-01 升级事务骨架 | 新增 `upgrade` 服务：lock → 备份 → staging 安装 → 健康校验 → 切换 → 失败回滚 | Backup、Lifecycle、Doctor | 隔离 root 中完成一次真实升级；失败注入后可回滚 |
| T-REL-02 安装/升级锁 | 跨进程文件锁，覆盖 `install.sh` 与 `factory update` | T-REL-01 | 并发 10 次升级无损坏、无死锁 |
| T-REL-03 统一迁移框架 | `schema_version` 注册表 + `migration plan/execute` + 审计 | 备份 | 各存储版本可枚举；dry-run 与真实执行一致 |
| T-REL-04 OS 包级回滚 | 版本目录/制品切换器 + 回滚 CLI/API | T-REL-01 | 升级后回滚到上一版本并健康 |
| T-REL-05 `factory update` 安全化 | 返回真实退出码；失败不得输出“完成”；接入 T-REL-01 | T-REL-01 | 失败注入测试：退出码非零、无“完成”文案 |

### P1（发布链路与 API 对等）

| 任务 | 内容 | 依赖 | 验收 |
|---|---|---|---|
| T-REL-06 CI 补全 | pytest 门禁、wheel 构建、干净安装、`check_wheel.sh`（隔离 root） | — | CI 全绿且失败可阻塞 |
| T-REL-07 发布流水线 | tag → 构建 → 校验和 → Release Manifest → GitHub Release（可选 PyPI） | T-REL-06 | 一次真实预发布产出可验证制品 |
| T-REL-08 制品治理 | sha256 manifest、签名、stable/beta 渠道 | T-REL-07 | 制品可校验、可追溯、可指定渠道 |
| T-REL-09 版本单源化 | 修 `bump_version.sh`（跨平台、同步 README）、去死常量、API 动态版本 | — | bump 后三处一致；CI 校验通过 |
| T-REL-10 版本/更新 API | `GET /api/v1/system/version`、`GET /api/v1/system/update/check`、`GET /api/v1/system/update/plan` | T-REL-05 | 认证/授权/审计齐全；CLI/API 结果一致 |
| T-REL-11 迁移 API | `GET/POST /api/v1/system/migration/plan|execute` | T-REL-03 | 与 CLI 共用服务；审计完整 |
| T-REL-12 回滚 API | `POST /api/v1/system/rollback` | T-REL-04 | 与 CLI 共用服务；审计完整 |
| T-REL-13 兼容性矩阵 | Plugin/Agent/Runtime 版本兼容声明与校验 | T-REL-03 | 不兼容时 fail-closed 并给出证据 |
| T-REL-14 发布门禁落地 | 实现 `factory eval --gate` 或修正 registry 状态 | T-REL-06 | 门禁可执行；registry 不再虚标 |

### P2（治理与长期）

| 任务 | 内容 | 验收 |
|---|---|---|
| T-REL-15 tag 对齐 | 为 `1.4.0` 打 `v1.4.0`（需人工批准） | tag 与产品版本一致 |
| T-REL-16 备份服务测试与 API | 补备份/恢复专项测试；按需暴露 API | 恢复演练通过 |
| T-REL-17 发布演练脚本 | 替换过时的 `deploy_e2e.sh` | 一键演练：构建→安装→升级→回滚 |
| T-REL-18 废弃文档清理 | 删除/标注旧接口陈述（`/version`、`/ready` 等） | 文档与路由一致 |

### 实施顺序建议

`T-REL-06 → T-REL-09 → T-REL-01 → T-REL-02 → T-REL-03 → T-REL-04/05 → T-REL-07/08 → T-REL-10/11/12/13 → 其余`

即：**先让 CI 与版本可信 → 再建升级事务 → 再建迁移 → 再建回滚 → 最后暴露 API 与发布流水线**。

---

## 11. 关键结论

1. **当前真正可用的发布相关能力**：版本读取（CLI）、wheel 构建/干净安装验证脚本、基础安装、`factory update`（受限）、备份/恢复（CLI）、Foundation Doctor/Repair/Uninstall/Lifecycle。
2. **CLI 有但 API 没有**：`update`、`backup`、版本查询。
3. **存在但 API/CLI 均未暴露**：业务 Release/Rollback 服务。
4. **完全缺失**：自动化发布流水线、制品治理、安全升级事务、安装/升级锁、统一迁移框架、OS 包级回滚、迁移/回滚/发布 API。
5. **最大风险**：升级失败被伪装成功、数据格式演进不可逆、生产根被测试脚本误触、发布制品不可追溯。

**回答任务问题**：AI Factory OS 已具备“单机脚本级安装 + 局部数据备份 + 进程生命周期管理”，但距离“可重复、可验证、可回滚、CLI/API 对等的版本发布与升级体系”仍差**一整套发布工程**，核心是升级事务、迁移框架、制品治理与 API 对等四件事。

---

## 12. 证据与保护核对

### 12.1 本轮实际执行（只读）

- `git rev-parse` / `git status --porcelain` / `git stash list` / `git diff --cached` / `git tag`
- 源码/脚本/配置读取（`sed`、`rg`、`cat`）
- 在隔离 `/tmp` root 下执行 `factory update --check`（仅一次，验证其非只读行为）
- 在隔离 `/tmp` root 下构建 app 并枚举路由
- 运行 `scripts/test_f5_version_consistency.py`（15 passed）
- 运行 `scripts/test_foundation_api_cli_integration.py`（9 passed）

### 12.2 未执行

- 未运行 `scripts/install.sh`、`scripts/check_wheel.sh`、`scripts/deploy_e2e.sh`
- 未执行安装、卸载、升级、迁移
- 未访问或修改 `~/.factory`
- 未执行 `git add/commit/push/reset/clean/stash/checkout/restore`
- 未修改任何业务代码、配置、测试或既有报告

### 12.3 工作区保护

- 仅新增本报告文件。
- 其他 Agent 的未提交修改保持原样。
- 生产 `~/.factory` 未被读写（所有验证使用隔离 root）。

### 12.4 已知证据局限

- `scripts/test_f5_version_consistency.py`、`scripts/test_foundation_api_cli_integration.py` 的通过不能代表发布/升级链路可用。
- 备份/恢复服务未定位到直接测试，标 `UNKNOWN`。
- `factory recover` / `checkpoint` 未深入追踪，标 `UNKNOWN`（不在本轮核心范围）。
- 路由枚举基于当前工作区代码构建，其他 Agent 的未提交修改可能影响后续结果。
