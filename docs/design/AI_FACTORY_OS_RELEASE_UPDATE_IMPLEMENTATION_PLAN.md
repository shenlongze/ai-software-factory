# AI Factory OS — Foundation P1 Release & Update Management 实施计划（冻结基线）

> 版本：**v1.0 冻结**
> 日期：2026-11-25
> 基线 HEAD：`955b238420c81bce46d36e9561f4c5e5e4957845`
> 输入文档：
> - `docs/design/AI_FACTORY_OS_RELEASE_UPDATE_MANAGEMENT.md`（1188 行，架构设计）
> - `docs/audit/AI_FACTORY_OS_RELEASE_UPDATE_IMPLEMENTATION_INVENTORY.md`（531 行，代码盘点）
>
> 本文件性质：**工程基线与任务分配计划**。不含代码实施。

---

# 1. 执行摘要

## 1.1 结论

AI Factory OS 当前具备「单机脚本级安装 + 局部数据备份 + 进程生命周期管理」，
距离「可重复、可验证、可回滚、CLI/API 对等的发布升级体系」差**一整套发布工程**。

本计划将架构设计（6 阶段）与代码盘点（18 项任务、14 个缺口）合并为
**6 个阶段 / 28 个可独立验收的最小任务**，明确文件级写入边界，
分配 Hermes 与 Codex 并行实施。

## 1.2 核心数字

| 项 | 数量 |
|---|---|
| 阶段 | 6 |
| 最小任务 | **28** |
| P0 任务 | 11 |
| P1 任务 | 13 |
| P2 任务 | 4 |
| 待裁决事项 | 8（其中 3 项已裁决，5 项需确认） |
| 明确非目标 | 12 |

## 1.3 最关键的三个判断

1. **`factory update` 是当前最大风险** —— 失败仍打印"更新完成"，无锁、无备份、无回滚。
   必须在任何其他发布工作之前修正。

2. **Migration Registry 不能合并所有 schema** —— 现有至少 3 处独立 schema 版本
   （`history_search=3`、`artifact_contract=1`、`knowledge_store=1`）。
   必须保留各自事实源，Registry 只负责发现、排序、执行、验证。

3. **两端点安装 ≠ 原子性** —— 目录切换、DB 迁移、服务启动、恢复之间的失败窗口
   必须单独设计。本计划定义了 5 个失败窗口及其恢复策略（§6.4）。

---

# 2. 两份输入文档的合并结论

## 2.1 架构设计文档的核心主张（采纳）

| # | 主张 | 采纳 | 说明 |
|---|---|---|---|
| 1 | 五种版本严格分离 | ✅ 完全采纳 | 见 §3.1 |
| 2 | Update / Upgrade / Migration 三独立领域 | ✅ 完全采纳 | 见 §3.2 |
| 3 | 检查更新零写盘 | ✅ 完全采纳 | 且盘点证明当前实现**违反**此原则 |
| 4 | 两端点安装不覆盖运行中系统 | ✅ 采纳并强化 | 见 §6.4 失败窗口设计 |
| 5 | 验证失败自动回滚 | ✅ 采纳 | |
| 6 | 回滚失败是终止态 | ✅ 采纳 | |
| 7 | 备份失败拒绝升级 | ✅ 采纳 | |
| 8 | 升级锁按 Root 隔离 | ✅ 采纳 | 复用 F-4 三元组思路 |
| 9 | 19 个新审计事件 | ✅ 采纳 | 必须注册 EVENT_TYPES |
| 10 | 不支持同 Root 多版本共存 | ✅ 采纳 | 单进程约束 |
| 11 | 数据回滚明确告知有损 | ✅ 采纳 | |

## 2.2 代码盘点的核心发现（全部纳入任务）

| 缺口编号 | 内容 | 归入任务 |
|---|---|---|
| G1 | 自动化构建/测试/安装/发布流水线 | T-01, T-04 |
| G2 | Release Manifest + 校验和 + 签名 + 渠道 | T-03, T-05, T-26 |
| G3 | 版本 bump 自动化与多处同步 | T-02 |
| G4 | API 产品版本与发布信息端点 | T-02, T-18 |
| G5 | 安全升级编排 | T-09 ~ T-15 |
| G6 | 安装/升级并发锁 | T-11 |
| G7 | 统一迁移框架 | T-06 ~ T-08 |
| G8 | Plugin/Agent/Runtime 兼容矩阵 | T-16 |
| G9 | 升级前自动备份 + 失败回滚 | T-12, T-20 |
| G10 | OS 包级回滚 / 版本切换 | T-13, T-20 |
| G11 | CLI/API 对等 | T-18, T-19 |
| G12 | 发布 tag 与产品版本对齐 | T-25 |
| G13 | 升级演练与验收脚本 | T-22 |
| G14 | 发布门禁真实实现 | T-27 |

## 2.3 两份文档的分歧与裁决

| 议题 | 架构设计 | 代码盘点 | 本计划裁决 |
|---|---|---|---|
| 升级实现路径 | 两端点 staging + 原子切换 | 建议 T-REL-01 骨架 | **采纳两端点**，并补充失败窗口分析（§6.4） |
| 迁移范围 | 统一 Registry | 3 处独立 schema | **保留独立版本 + Registry 编排**（§3.3） |
| 实施顺序 | P1-1→P1-6 | T-REL-06→09→01→… | **合并**：CI/版本先行，再升级事务，再迁移，最后 API（§5） |
| 备份复用 | 建议复用 backup.py | 确认 backup 可用但无测试 | **复用并补测试**（T-17） |

---

# 3. 最终架构与领域边界

## 3.1 五种版本（严格分离）

| 版本 | 事实源 | 语义 | 生命周期 | 现状 |
|---|---|---|---|---|
| **Git Commit** | Git 仓库 | 代码快照 | 每次提交 | `955b2384` |
| **Source Version** | `pyproject.toml [project].version` | 源码版本 | 发版修改 | `1.4.0` |
| **Release Version** | Release Manifest | 制品版本 | 发布/撤回 | **MISSING** |
| **Installed Version** | `importlib.metadata` (dist-info) | 已安装版本 | 安装/升级 | `1.4.0` |
| **Schema Version** | 各模块独立记录 | 数据格式版本 | 迁移 | 3 处独立，不统一 |

### 3.1.1 ★ API 契约版本裁决（任务明确要求）

**现状**：`apps/api/main.py:919` `FastAPI(version="0.1.0")` —— 硬编码，既非产品版本也无动态读取。

**裁决：API 契约版本应独立于产品版本，但当前 `0.1.0` 的语义不成立，必须重新定义。**

理由：

1. **FastAPI 的 `version` 字段是 OpenAPI 文档版本**，语义上描述的是 **HTTP API 契约**的版本，
   不是产品版本。把 `1.4.0` 填进去是概念混淆。
2. **但 `0.1.0` 同样是错的** —— 它从未随任何契约变更而递增，纯属初始占位。
3. 企业级系统需要 API 消费者能够判断「这个 API 契约变了没有」。

**最终定义**：

| 字段 | 值来源 | 语义 | 变更规则 |
|---|---|---|---|
| `openapi_version` | 独立常量 `API_CONTRACT_VERSION` | HTTP 契约版本 | **契约破坏性变更才升 MAJOR** |
| `product_version` | `importlib.metadata` | 产品版本 | 随发版 |

`API_CONTRACT_VERSION` 初始值 **`1.0.0`**（不是 `0.1.0`，也不是 `1.4.0`）。
理由：现有 API 已有稳定的认证、授权、审计契约，且已被 `test_api_security.py` 等测试锁定，
属于「稳定的 1.x 契约」，不是「0.x 实验品」。

**暴露方式**：
- `FastAPI(version=API_CONTRACT_VERSION)` —— OpenAPI 文档
- `GET /api/foundation/version` 同时返回 `product_version` + `api_contract_version` + `schema_versions`

**非目标**：不做 API 版本路由前缀（`/api/v2/`），本期只做**版本暴露与记录**。

## 3.2 三个独立领域

```
┌────────────────────────────────────────────────────────────┐
│ Update（发现，只读）                                        │
│   状态机：IDLE → CHECKING → {UP_TO_DATE|UPDATE_AVAILABLE|CHECK_FAILED}
│   权限：update:read                                         │
│   审计：UPDATE_CHECKED / UPDATE_CHECK_FAILED                │
│   副作用：**零**                                            │
└────────────────────────────────────────────────────────────┘
                            │ 用户决定升级
                            ▼
┌────────────────────────────────────────────────────────────┐
│ Upgrade（编排，有副作用）                                    │
│   状态机：IDLE → PLANNING → PLAN_READY → APPROVED → BACKING_UP
│           → DOWNLOADING → INSTALLING → MIGRATING → RESTARTING
│           → VERIFYING → {SUCCEEDED|VERIFY_FAILED|UPGRADE_FAILED}
│           → ROLLING_BACK → {ROLLED_BACK|ROLLBACK_FAILED}     │
│   权限：upgrade:read / upgrade:execute                      │
│   审计：UPGRADE_* (8 个事件)                                │
│   副作用：备份、安装、切换、重启                             │
└────────────────────────────────────────────────────────────┘
                            │ 调用
                            ▼
┌────────────────────────────────────────────────────────────┐
│ Migration（数据，有副作用）                                  │
│   状态机：NONE → PLANNED → APPLYING → {DONE|PARTIAL|FAILED}  │
│   权限：migration:read / migration:execute                  │
│   审计：MIGRATION_* (5 个事件)                              │
│   副作用：改数据                                            │
│   ★ 可独立于 Upgrade 运行（用户可单独迁移）                  │
└────────────────────────────────────────────────────────────┘
```

**强制约束**：

- 三个领域**不得共用一个 status 字段**
- `UpgradeService` 只编排，不实现迁移逻辑
- `MigrationService` 不知道"升级"这回事，只管 schema 版本
- 三者各有独立的审计事件、权限、持久化状态文件

## 3.3 Migration Registry（关键裁决）

### 3.3.1 问题

现有 3 处独立 schema：

| 位置 | 常量 | 值 | 机制 |
|---|---|---|---|
| `services/learning/history_search.py:30` | `_SCHEMA_VERSION` | 3 | 版本不符则重建索引（自愈） |
| `services/organization/artifact_contract.py:23` | `CONTRACT_SCHEMA_VERSION` | 1 | 读取时 `setdefault` 补默认 |
| `infrastructure/retrieval/knowledge_store.py:80` | `_INDEX_VERSION` | 1 | 版本不符返回空索引（不迁移） |

### 3.3.2 裁决：独立版本 + 统一编排

**不为所有模块强行合并成一个 schema 版本号。**

理由：
- 三个模块的变更节奏完全不同（学习索引 vs 契约格式 vs 检索索引）
- 合并会导致「改一个模块就要升全局版本」，迁移计划空转
- 各模块已有自愈逻辑，强行统一会破坏现有行为

**Migration Registry 的职责**（只有这些）：

```python
@dataclass
class SchemaDeclaration:
    schema_id: str          # "learning.history_search" / "org.artifact_contract" / ...
    version: int            # 该 schema 自己的当前版本
    fact_source: str        # 事实源位置描述（如 "meta 表 key='schema_version'"）
    migrations: list[Migration]

@dataclass
class Migration:
    migration_id: str       # "learning.history_search.3_to_4"
    schema_id: str
    from_version: int
    to_version: int
    reversible: bool
    apply: Callable[[Path], None]
    verify: Callable[[Path], bool]
    preconditions: list[str]
```

**Registry 只做五件事**：

1. **发现**：枚举所有已注册 schema 及其当前版本（读实际数据，不信常量）
2. **排序**：按依赖拓扑排序（如 `org.artifact_contract` 可能依赖 `factory.db` schema）
3. **执行**：逐个调用 `apply`，每个独立提交
4. **验证**：调用 `verify` 确认结果
5. **审计**：记录每个迁移的开始/完成/失败

**Registry 不做**：
- ❌ 不改变任何模块自己的版本常量
- ❌ 不合并版本号
- ❌ 不接管模块内部的自愈逻辑

## 3.4 服务分层（复用优先）

```
┌───────────────────────────────────────────────────────────┐
│  CLI                        API                           │
│  apps/cli/main.py           apps/api/main.py              │
│  （参数解析 + 输出格式化）    （HTTP 映射 + 权限）           │
└──────────────────────┬────────────────────────────────────┘
                       │ 同一套 Service
┌──────────────────────▼────────────────────────────────────┐
│  本期新增（4 个服务）                                       │
│  services/foundation/release.py       ReleaseService      │
│  services/foundation/discovery.py     UpdateDiscovery     │
│  services/foundation/upgrade.py       UpgradeService      │
│  services/foundation/migration.py     MigrationService    │
└──────────────────────┬────────────────────────────────────┘
                       │ 复用（不重建）
┌──────────────────────▼────────────────────────────────────┐
│  Foundation P0（已验收，不修改）                            │
│  diagnose.py (F-1)   repair.py (F-2)                      │
│  uninstall.py (F-3)  lifecycle.py (F-4)                   │
│  services/operations/backup.py                            │
└──────────────────────┬────────────────────────────────────┘
┌──────────────────────▼────────────────────────────────────┐
│  Governance: AuditStore / GateState / authorization_rule   │
└───────────────────────────────────────────────────────────┘
```

## 3.5 Root / Company 边界

| 概念 | 语义 | 升级关系 |
|---|---|---|
| **Factory Root** | 运行与数据隔离边界（`~/.factory` 或 `--root`） | **升级单位** |
| **Company** | 企业业务边界（Root 内的 `org/`） | **不独立升级** |

**裁决**：OS 软件升级按 **Factory Root 全局执行**，不拆成每个 Company。
理由：软件版本是进程级的，同一 Root 下所有 Company 共用同一进程；
拆成 Company 级升级在技术上不可能（只有一份 site-packages）。

## 3.6 Plugin 边界

| 本期负责 | 不负责（仍归 Plugin Kernel） |
|---|---|
| 插件版本发现 | 插件安装 |
| 插件兼容性检查 | 插件启停 |
| 升级前依赖检查 | 插件卸载 |
| 与 OS 升级编排协调 | 插件生命周期状态机 |
| 升级结果验证 | 插件注册/发现 |

**强制约束**：Release & Update **不得**复制一套 Plugin Kernel。
所有插件操作通过 `infrastructure/plugins/kernel.py` 的现有接口。

---

# 4. 当前能力与目标能力对照

| 能力 | 当前状态 | 目标 | 差距任务 |
|---|---|---|---|
| 产品版本事实源 | `IMPLEMENTED` | 保持 | T-02（一致性） |
| CLI 版本查询 | `IMPLEMENTED` | 保持 + 扩展 JSON | T-02 |
| **API 版本端点** | `MISSING` | 新增 | **T-18** |
| **API 契约版本语义** | `MISSING`（硬编码 `0.1.0`） | 重新定义 | **T-02** |
| 版本一致性校验 | `PARTIALLY`（不在 CI） | CI 门禁 | T-01, T-02 |
| **bump 自动化** | `PARTIALLY`（脚本与文档冲突、不可移植） | 修复 | **T-02** |
| wheel 构建 | `IMPLEMENTED`（脚本级） | CI 自动化 | T-01 |
| **干净安装验证** | `PARTIALLY`（`check_wheel.sh` 默认生产根） | 隔离 + CI | **T-01** |
| **CI pytest 门禁** | `MISSING` | 新增 | **T-01** |
| **Release Manifest** | `MISSING` | 新增 | **T-03** |
| **制品 sha256 / 签名** | `MISSING` | 新增 | T-26（P1-6） |
| **发布渠道 stable/beta** | `MISSING` | 新增 | T-05 |
| **Git tag 与版本对齐** | `PARTIALLY`（`v1.3.50` vs `1.4.0`） | 对齐 | T-25 |
| 基础安装 | `IMPLEMENTED` | 保持 | — |
| 安装后版本校验 | `IMPLEMENTED` | 保持 | — |
| **`factory update`** | `PARTIALLY`（无锁/无备份/伪成功） | 安全化 | **T-10** |
| **升级锁** | `MISSING` | 新增 | **T-11** |
| **staging + 原子切换** | `MISSING` | 新增 | **T-13** |
| **升级前备份** | `MISSING`（备份服务存在未接入） | 接入 | **T-12** |
| **失败回滚** | `MISSING` | 新增 | T-20 |
| Doctor | `IMPLEMENTED` | 复用 | — |
| Repair | `PARTIALLY`（仅建目录） | 复用框架 | — |
| Uninstall | `IMPLEMENTED` | 复用 | — |
| Lifecycle | `IMPLEMENTED` | 复用 | — |
| Backup | `IMPLEMENTED`（CLI only，无测试） | 复用 + 补测试 | T-17 |
| **Migration Registry** | `MISSING` | 新增 | **T-06** |
| **Schema 独立版本** | `PARTIALLY`（3 处散落） | 登记 | **T-06** |
| **迁移 plan/execute** | `MISSING` | 新增 | T-07, T-08 |
| **兼容性矩阵** | `MISSING` | 新增 | T-16 |
| **OS 包级回滚** | `MISSING` | 新增 | T-20 |
| **升级 API** | `MISSING` | 新增 | T-19 |
| **迁移 API** | `MISSING` | 新增 | T-19 |
| **回滚 API** | `MISSING` | 新增 | T-19 |
| **升级演练脚本** | `MISSING`（`deploy_e2e.sh` 过时） | 新增 | T-22 |
| **发布门禁 `factory eval --gate`** | `DECLARED_ONLY` | 落地或修正 | T-27 |

---

# 5. 六阶段实施路线图

```
P1-1 Version & Release Foundation          [T-01..T-05]   5 任务
   ├─ CI 基线、版本单源化、API 契约版本、Manifest、渠道
   ↓
P1-2 Update Discovery                      [T-04b..T-05b] 2 任务
   ├─ 只读检查、版本比较、兼容性预检
   ↓
P1-3 Migration Framework                   [T-06..T-08]   3 任务
   ├─ Registry、Plan、Execute
   ↓
P1-4 Upgrade Orchestration                 [T-09..T-16]   8 任务
   ├─ 计划、授权、锁、维护态、备份、staging、切换、验证
   ↓
P1-5 Rollback & Recovery                   [T-17..T-22]   6 任务
   ├─ 回滚、崩溃恢复、故障注入、演练
   ↓
P1-6 Supply Chain Hardening                [T-23..T-28]   6 任务
   ├─ 签名、私有源、tag 对齐、门禁
```

**关键编排原则**（合并架构设计与盘点的顺序建议）：

1. **CI 与版本可信先行**（T-01, T-02）—— 没有可信的构建，后续一切验证都不可信
2. **`factory update` 安全化必须在升级事务骨架之前或同时**（T-10）—— 它是当前最大风险
3. **迁移框架可独立于升级验证**（T-06..T-08）—— 不阻塞升级骨架
4. **API 暴露放在服务稳定之后**（T-18, T-19）—— 避免接口先行导致返工
5. **P1-6 可与前面并行准备，但不阻塞 P1-1**

---

# 6. 最小可执行任务清单

> 命名规则：`T-NN`。每个任务可独立验收，不让一个任务跨两个领域。
>
> 状态词：`现状` 列使用盘点文档的 `IMPLEMENTED` / `PARTIALLY_IMPLEMENTED` / `DECLARED_ONLY` / `MISSING`。

---

## P1-1：Version & Release Foundation

### T-01 · CI 基线补全

| 项 | 内容 |
|---|---|
| **目标** | CI 能够阻断 pytest 失败、wheel 构建失败、干净安装失败、版本不一致 |
| **现状证据** | `.github/workflows/ci.yml:1-47` 仅 lint(不阻塞) + import + CLI smoke；无 pytest、无 wheel、无干净安装（盘点 §1.2, §3.2） |
| **修改范围** | `.github/workflows/ci.yml`；`scripts/check_wheel.sh`（`:69` 默认 `$HOME/.factory` 改为强制隔离 root） |
| **不修改** | 不改任何 `src/`、`apps/` 业务代码；不改测试文件 |
| **文件边界** | `.github/workflows/ci.yml`、`scripts/check_wheel.sh` |
| **前置依赖** | 无 |
| **输入契约** | 无 |
| **输出契约** | CI job 在以下任一情况返回非零：<br>· `pytest scripts/test_*.py` 失败<br>· wheel 构建失败<br>· 干净 venv 安装失败<br>· `factory -v` 与 pyproject 版本不一致 |
| **负责人建议** | **Hermes**（CI/脚本域，与业务代码无耦合） |
| **并行关系** | 可与 T-02 并行；与 T-03 并行（不同文件） |
| **测试要求** | 故意制造失败验证 CI 阻断：<br>① 改一个测试断言使其失败<br>② 破坏 pyproject 版本<br>③ 破坏 wheel 构建<br>三者在 CI 中必须红 |
| **验收标准** | CI 三个 job（test / wheel / install）全部存在且可阻塞；`check_wheel.sh` 在未设 `FACTORY_ROOT` 时不使用 `$HOME/.factory` |
| **失败处理** | 若 CI 因外部依赖（npm/网络）不稳定，允许对 `@needs_npm` 用例加 `-m "not slow"`，但**不得**跳过其他测试 |
| **交付证据** | PR 上的 CI 运行链接（成功+失败各一次）；`check_wheel.sh` 隔离证明 |

### T-02 · 版本单源化与 API 契约版本定义

| 项 | 内容 |
|---|---|
| **目标** | 消除版本读取路径分裂；定义独立的 API 契约版本；修复 bump 脚本 |
| **现状证据** | ①`apps/api/main.py:919` 硬编码 `version="0.1.0"`<br>②`apps/cli/__init__.py:4` `__version__="0.2.0"` 死常量<br>③`scripts/bump_version.sh:14-31` 用 BSD `sed -i ''`，且与 `docs/release.md:6-14` 要求的文件列表冲突<br>④`_pkg_version()` 读 pyproject，`--version` 读 metadata，editable 下可能不同（盘点 §2.3） |
| **修改范围** | `apps/api/main.py`（版本定义）、`apps/cli/__init__.py`（删死常量）、`scripts/bump_version.sh`、`apps/cli/main.py`（版本输出统一） |
| **不修改** | 不改 `pyproject.toml` 版本值本身；不改 `apps/desktop/src-tauri/Cargo.toml`（独立组件）；不改内部包 `__init__.py` 的 `0.1.0`（组件版本，非产品） |
| **文件边界** | `apps/api/main.py`、`apps/cli/__init__.py`、`apps/cli/main.py`、`scripts/bump_version.sh`、`docs/release.md` |
| **前置依赖** | 无 |
| **输入契约** | `pyproject.toml [project].version` 是唯一产品版本源 |
| **输出契约** | ①`API_CONTRACT_VERSION = "1.0.0"` 常量，FastAPI 使用它<br>②`factory -v` 与 `_pkg_version()` 结果一致（editable 下统一读 metadata，回退 pyproject 并告警）<br>③`bump_version.sh` 用可移植 `sed -i` 语法，同步 `pyproject.toml` + `CHANGELOG.md` + `README.md` + `docs/FEATURES.md` 四处<br>④删 `apps/cli/__init__.py` 的死常量 |
| **负责人建议** | **Codex**（涉及 API + CI 相邻，与 T-01 的 CI 成果衔接） |
| **并行关系** | 与 T-01 并行（文件不重叠：T-01 改 `.github/` 和 `check_wheel.sh`） |
| **测试要求** | ①`test_f5_version_consistency.py` 扩展：断言 `API_CONTRACT_VERSION` 存在于 `main.py`、断言无 `version="0.1.0"` 字面量、断言 bump 脚本四处同步<br>②`factory -v` 在 editable 与 wheel 两种安装下结果一致 |
| **验收标准** | 全仓库 `grep 'version="0.1.0"'` 为 0；`grep 'VERSION="1.1.15"'` 仅剩注释；bump 脚本在 GNU/Linux 可执行；API 版本端点（T-18）能读到 `1.0.0` |
| **失败处理** | 若 `0.1.0` 被其他测试断言依赖，先修正测试再改源码，**不得**放宽断言 |
| **交付证据** | 修改前后 `grep` 对比；bump 脚本 dry-run 输出；版本一致性测试通过 |

### T-03 · Release Manifest 契约与解析

| 项 | 内容 |
|---|---|
| **目标** | 定义 Release Manifest 结构并实现解析/校验，不涉及发布流程 |
| **现状证据** | 盘点 §1.2「制品存储 / Release Manifest：`MISSING`」 |
| **修改范围** | 新增 `src/ai_factory_os/contracts/release/__init__.py`（Manifest dataclass）；新增 `src/ai_factory_os/services/foundation/release.py`（`ReleaseService.fetch_manifest` / `verify_artifact` 的**只读**部分） |
| **不修改** | 不实现下载、不实现签名验证（T-26）、不改 `install.sh` |
| **文件边界** | `src/ai_factory_os/contracts/release/__init__.py`、`src/ai_factory_os/services/foundation/release.py`、`src/ai_factory_os/services/foundation/__init__.py`（导出） |
| **前置依赖** | 无（契约定义不依赖实现） |
| **输入契约** | Manifest JSON schema 按设计文档 §2.4.1 |
| **输出契约** | ```python ReleaseManifest(manifest_version:int, release_version:str, channel:str, git_commit:str, source_version:str, artifacts:list[Artifact], compatibility:Compatibility, migrations:list, signature:Signature|None, ...)``` |
| **负责人建议** | **Hermes**（契约设计域，与业务无耦合） |
| **并行关系** | 与 T-01、T-02 完全并行（不同文件） |
| **测试要求** | ①合法 manifest 解析成功<br>②`release_version != source_version` ⇒ 拒绝（设计文档强制约束）<br>③缺必填字段 ⇒ 明确错误，不返回部分数据<br>④Artifact sha256 格式非法 ⇒ 拒绝<br>⑤未知字段保留（前向兼容，参照 `AuditEvent.from_dict`） |
| **验收标准** | 5 项测试全过；`ReleaseManifest` 是纯 dataclass，无 I/O；`fetch_manifest` 只读（前后快照全等） |
| **失败处理** | 若 Manifest schema 后续需扩展，用 `manifest_version` 升版，不做破坏性改字段 |
| **交付证据** | `scripts/test_p1_release_manifest.py`（≥5 项）；快照只读证明 |

### T-04 · 构建制品与元数据生成

| 项 | 内容 |
|---|---|
| **目标** | 从源码构建 wheel + sdist，生成 manifest 骨架（含 sha256） |
| **现状证据** | `scripts/check_wheel.sh:48-53` 仅构建 wheel，无 manifest、无 sdist 校验 |
| **修改范围** | 新增 `scripts/build_release.py`（或扩展 `check_wheel.sh`）；依赖 T-03 的契约 |
| **不修改** | 不实现签名（T-26）；不实现上传（T-05 之后） |
| **文件边界** | `scripts/build_release.py`（新增） |
| **前置依赖** | **T-03**（需要 Manifest 契约） |
| **输入契约** | 源码树 + `pyproject.toml` |
| **输出契约** | `dist/` 下：`*.whl`、`*.tar.gz`、`release-manifest.json`（含各制品 sha256 + size + git_commit） |
| **负责人建议** | **Codex** |
| **并行关系** | 依赖 T-03 完成后启动；可与 T-05 并行 |
| **测试要求** | ①构建产物版本 == pyproject 版本<br>②manifest 中 sha256 与实际文件匹配<br>③`git_commit` 字段与 `git rev-parse HEAD` 一致<br>④重复构建 sha256 稳定（可复现） |
| **验收标准** | 4 项测试全过；manifest 可被 T-03 的解析器加载 |
| **失败处理** | 若构建不可复现（timestamps 等），在 manifest 记录 `reproducible: false` 并说明原因，不伪装 |
| **交付证据** | 一次真实构建的 `dist/` 列表 + manifest 内容 |

### T-05 · 发布渠道模型（stable/beta）

| 项 | 内容 |
|---|---|
| **目标** | 定义渠道订阅模型与渠道化 manifest 索引 |
| **现状证据** | 盘点：「发布渠道（stable/beta）：`MISSING`」 |
| **修改范围** | 新增 `src/ai_factory_os/contracts/release/channel.py`；`ReleaseService.list_channels()` |
| **不修改** | 不改 CLI/API（T-18/T-19 暴露）；不实现远端拉取逻辑 |
| **文件边界** | `src/ai_factory_os/contracts/release/channel.py`、`src/ai_factory_os/services/foundation/release.py`（仅加方法） |
| **前置依赖** | T-03 |
| **输入契约** | 渠道索引 JSON：`{channel: {latest: version, releases: [...]}}` |
| **输出契约** | `list_channels() -> list[Channel(name, latest_version, released_at)]` |
| **负责人建议** | **Hermes** |
| **并行关系** | 与 T-04 并行（不同文件） |
| **测试要求** | ①多通道索引解析<br>②`pinned` 通道不返回更新<br>③未知通道 ⇒ 明确错误 |
| **验收标准** | 3 项测试通过；渠道是订阅关系而非版本属性（同版本可属多渠道） |
| **失败处理** | 渠道索引损坏 ⇒ 返回空 + 告警，不抛异常 |
| **交付证据** | 测试文件 + 样例渠道索引 |

---

## P1-2：Update Discovery

### T-05b · UpdateDiscovery 只读检查

| 项 | 内容 |
|---|---|
| **目标** | 实现 `update check`：查最新版本、算差异、兼容性预检，**零写盘** |
| **现状证据** | `factory update --check` 只读本地 + `git status`，不 fetch 远端；且 `ctx.ensure_dirs()` 会建目录（盘点 §4.2） |
| **修改范围** | 新增 `src/ai_factory_os/services/foundation/discovery.py`；修复 `apps/cli/main.py` 中 `update --check` 的 `ensure_dirs` 问题 |
| **不修改** | 不改 `factory update`（无 check）的执行路径（T-10） |
| **文件边界** | `src/ai_factory_os/services/foundation/discovery.py`（新增）、`apps/cli/main.py`（仅 `_dispatch_update` 的 check 分支） |
| **前置依赖** | **T-03, T-05** |
| **输入契约** | `ReleaseSource` 抽象（本地目录 / HTTP / file://） |
| **输出契约** | `UpdateCheckResult(status, current_version, latest_version, channel, differences, compatibility, checked_at, source)` |
| **负责人建议** | **Hermes** |
| **并行关系** | 依赖 T-03/T-05；可与 T-06 并行（不同文件） |
| **测试要求** | ①**零写盘自证**：前后 `<root>` 快照全等（含不创建 `ops/` 等目录）<br>②无网络 ⇒ `CHECK_FAILED`，不抛异常<br>③有新版 ⇒ 退出码 10<br>④无新版 ⇒ 退出码 0 + `UP_TO_DATE`<br>⑤兼容性 `BLOCKED` ⇒ 结果含 blockers<br>⑥`--channel beta` 只看到 beta |
| **验收标准** | 6 项测试全过；`update check` 在空 root 上运行后目录数不变 |
| **失败处理** | 网络超时默认 10s，超时后 `CHECK_FAILED` + 明确原因，不重试无限次 |
| **交付证据** | 测试文件；一次真实 `update check` 的快照对比 |

### T-05c · 兼容性检查与版本比较

| 项 | 内容 |
|---|---|
| **目标** | 实现 SemVer 比较 + 兼容性矩阵判定（Python/Node/schema/plugin_api） |
| **现状证据** | `MISSING` |
| **修改范围** | 新增 `src/ai_factory_os/contracts/release/compat.py` |
| **不修改** | 不实现迁移（T-07）；不实现 Plugin 检查的具体探测（T-16） |
| **文件边界** | `src/ai_factory_os/contracts/release/compat.py` |
| **前置依赖** | T-03（Compatibility 结构定义在 Manifest 内） |
| **输入契约** | 两个 `Compatibility` 对象（当前 / 目标） |
| **输出契约** | `CompatibilityReport(verdict: COMPATIBLE|WARN|BLOCKED, blockers: list[str], warnings: list[str], migrations_required: list[str])` |
| **负责人建议** | **Codex** |
| **并行关系** | 与 T-05b 并行（不同文件） |
| **测试要求** | ①SemVer 预发布排序正确（`1.5.0-beta.1 < 1.5.0`）<br>②`+BUILD` 不参与比较<br>③Python 版本不足 ⇒ BLOCKED<br>④schema `migrates_from` 不含当前 ⇒ BLOCKED<br>⑤plugin_api 无交集 ⇒ WARN |
| **验收标准** | 5 项测试全过；判定为纯函数，无 I/O |
| **失败处理** | 无法判定的情况一律 `BLOCKED`（fail-closed） |
| **交付证据** | 测试文件 |

---

## P1-3：Migration Framework

### T-06 · Migration Registry 与 Schema 版本登记

| 项 | 内容 |
|---|---|
| **目标** | 建立 Registry，能枚举所有 schema 的**实际**版本（读数据，不信常量） |
| **现状证据** | 3 处独立 schema（`history_search=3`、`artifact_contract=1`、`knowledge_store=1`），无统一发现机制（盘点 §5.1） |
| **修改范围** | 新增 `src/ai_factory_os/services/foundation/migration.py`（Registry 部分）；在各 schema 所在模块**只增加** `declare_schema()` 钩子，不改其版本常量 |
| **不修改** | **不得**修改 `_SCHEMA_VERSION` / `CONTRACT_SCHEMA_VERSION` / `_INDEX_VERSION` 的值；**不得**合并版本号；**不得**接管现有自愈逻辑 |
| **文件边界** | `src/ai_factory_os/services/foundation/migration.py`（新增）；三处 schema 模块各**追加**一个声明函数（不改既有代码） |
| **前置依赖** | 无（可独立于升级） |
| **输入契约** | 各模块声明 `(schema_id, current_version_reader)` |
| **输出契约** | `Registry.discover(root) -> list[SchemaState(schema_id, actual_version, declared_version, in_sync:bool)]` |
| **负责人建议** | **Codex** |
| **并行关系** | 与 P1-2 完全并行（不同文件）；**不得**与 T-07 同时改 `migration.py` |
| **测试要求** | ①能发现全部 3 个 schema<br>②实际版本与常量不一致时 `in_sync=False` 并被报告<br>③schema 缺失（如无 meta 表）⇒ 报告 `absent` 而非崩溃<br>④只读：`discover` 前后数据快照全等 |
| **验收标准** | 4 项测试全过；`discover` 零写盘 |
| **失败处理** | 单个 schema 读取失败不阻断其他 schema 的枚举，但结果中标注该 schema 为 `error` |
| **交付证据** | 测试文件；一次真实 root 的 `discover` 输出 |

### T-07 · Migration Plan（只读）

| 项 | 内容 |
|---|---|
| **目标** | 从 `from_version` 到 `to_version` 生成有序迁移计划，**不执行** |
| **现状证据** | `MISSING` |
| **修改范围** | `migration.py` 追加 `plan()`；Plan 持久化到 `<root>/ops/migration/plans/<id>.json`（参照 F-2/F-3 模式） |
| **不修改** | 不执行迁移（T-08） |
| **文件边界** | `src/ai_factory_os/services/foundation/migration.py` |
| **前置依赖** | **T-06** |
| **输入契约** | `(root, from_schema: dict, to_schema: dict)` |
| **输出契约** | `MigrationPlan(plan_id, migrations: list[Migration], irreversible: list[str], created_at, verification_plan)` |
| **负责人建议** | **Codex**（与 T-06 同一文件，必须串行） |
| **并行关系** | 依赖 T-06；**不可**与 T-06 并行（同文件） |
| **测试要求** | ①计划按依赖拓扑排序<br>②无可达路径 ⇒ `NO_PATH`，不生成假计划<br>③不可逆迁移被标记<br>④计划只读：生成本身只写 plan 文件，不改数据 |
| **验收标准** | 4 项测试全过 |
| **失败处理** | 若 schema 声明冲突（两个迁移同 from→to），拒绝生成计划并报告冲突 |
| **交付证据** | 测试文件；一个真实 plan JSON |

### T-08 · Migration Execute（有副作用）

| 项 | 内容 |
|---|---|
| **目标** | 按计划执行迁移，每步独立提交，幂等，失败明确报告 |
| **现状证据** | `MISSING` |
| **修改范围** | `migration.py` 追加 `apply()` / `rollback()` |
| **不修改** | 不实现 Upgrade 编排（T-09+） |
| **文件边界** | `src/ai_factory_os/services/foundation/migration.py` |
| **前置依赖** | **T-07** |
| **输入契约** | `plan_id` + `confirm=True` |
| **输出契约** | `MigrationResult(status: DONE|PARTIAL|FAILED, applied: list, skipped: list, failed_at: str|None, evidence)` |
| **负责人建议** | **Codex** |
| **并行关系** | 依赖 T-07；可与 T-09（升级计划）并行（不同文件） |
| **测试要求** | ①**幂等**：连跑两次，第二次 `applied` 为空<br>②失败 ⇒ `PARTIAL` + 明确的失败步骤<br>③`confirm=False` ⇒ 拒绝<br>④不可逆迁移未审批 ⇒ 拒绝<br>⑤迁移后 `verify` 通过<br>⑥审计事件写入（`MIGRATION_*`） |
| **验收标准** | 6 项测试全过；幂等性有真实证据（两次运行对比） |
| **失败处理** | 迁移失败**不自动回滚**（因为可能已部分生效），报告 `PARTIAL` 并列出已完成步骤，交由用户决定 |
| **交付证据** | 测试文件；幂等性双次运行日志 |

---

## P1-4：Upgrade Orchestration

### T-09 · UpgradePlan 生成（只读）

| 项 | 内容 |
|---|---|
| **目标** | 生成完整升级计划：目标版本、兼容性、迁移清单、备份范围、风险 |
| **现状证据** | `MISSING` |
| **修改范围** | 新增 `src/ai_factory_os/services/foundation/upgrade.py`（plan 部分） |
| **不修改** | 不执行（T-13）；不实现锁（T-11） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py`（新增） |
| **前置依赖** | **T-03, T-05c, T-07** |
| **输入契约** | `(root, target_version, channel)` |
| **输出契约** | `UpgradePlan(plan_id, from_version, to_version, compatibility, migrations, backup_scope, steps, created_at, expires_at)` |
| **负责人建议** | **Hermes** |
| **并行关系** | 依赖三项完成后启动；可与 T-18（版本 API）并行 |
| **测试要求** | ①计划只读：只写 `<root>/ops/upgrade/plans/<id>.json`<br>②兼容性 BLOCKED ⇒ 拒绝生成可执行计划<br>③服务运行中 ⇒ 计划中标注需 stop，并标记为需确认<br>④计划包含迁移子计划引用 |
| **验收标准** | 4 项测试全过 |
| **失败处理** | 无法生成计划时返回明确原因，不生成空计划 |
| **交付证据** | 测试文件；一个真实 plan JSON |

### T-10 · `factory update` 安全化（当前最大风险）

| 项 | 内容 |
|---|---|
| **目标** | 修正"失败仍输出更新完成"的伪成功；返回真实退出码；失败明确报错 |
| **现状证据** | `apps/cli/main.py:2936` `L.append(f"  更新完成 — 当前版本: ...")` 在 git/pip 失败后仍执行（盘点 §4.2 第 4 条） |
| **修改范围** | `apps/cli/main.py` 的 `_dispatch_update` / `_print_update` |
| **不修改** | 本期不把 update 改成完整升级（那是 T-13 之后的 `upgrade`）；update 保持"git+pip"语义但**必须如实报告** |
| **文件边界** | `apps/cli/main.py`（仅 update 相关函数） |
| **前置依赖** | 无（可立即做，优先级最高） |
| **输入契约** | 无 |
| **输出契约** | ①git 或 pip 任一步失败 ⇒ 退出码非零<br>②失败时**不输出**"更新完成"<br>③失败输出真实错误 + 已知状态 |
| **负责人建议** | **Hermes**（与 T-01/T-02 同属 CLI 域但文件段不同，需协调 `apps/cli/main.py` 写入窗口） |
| **并行关系** | **不可**与 T-02 同时改 `apps/cli/main.py`（同文件）；建议 T-02 完成后立即做 |
| **测试要求** | ①失败注入：mock git 返回 1 ⇒ 退出码非零、输出无"完成"<br>②失败注入：mock pip 返回 1 ⇒ 同上<br>③成功路径 ⇒ 退出码 0 + "更新完成"<br>④**负向断言**：全仓库 grep 确认无死代码路径输出"完成" |
| **验收标准** | 4 项测试全过；真实执行一次失败的 update 验证 |
| **失败处理** | 若某分支无法注入失败，用 `monkeypatch` 打桩，**不得**删测试 |
| **交付证据** | 测试文件；失败注入的实际输出截图/文本 |

### T-11 · 升级锁

| 项 | 内容 |
|---|---|
| **目标** | 跨进程锁，防止并发升级损坏环境 |
| **现状证据** | `install.sh` 与 `factory update` 均无锁（盘点 §4.1） |
| **修改范围** | `upgrade.py` 增加锁模块；`scripts/install.sh` 接同一把锁 |
| **不修改** | 不改 F-4 的进程锁（那是进程身份，不冲突） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py`、`scripts/install.sh` |
| **前置依赖** | T-09（计划结构） |
| **输入契约** | `<root>/ops/upgrade/upgrade.lock` |
| **输出契约** | `acquire_lock() / release_lock()`；锁内容含 `(pid, starttime, root, plan_id)` |
| **负责人建议** | **Codex** |
| **并行关系** | 与 T-12（备份接入）并行（不同文件区域） |
| **测试要求** | ①并发 10 个进程争锁 ⇒ 1 个成功 9 个拒绝<br>②持锁进程 SIGKILL ⇒ 锁可被清理（starttime 校验）<br>③PID 重用（伪造 starttime）⇒ 不误判<br>④不同 Root 互不影响<br>⑤install.sh 与 upgrade 共用锁 |
| **验收标准** | 5 项测试全过；并发实测无死锁 |
| **失败处理** | 锁文件残留但进程已死 ⇒ 清理并记录审计，不阻塞 |
| **交付证据** | 测试文件；并发实测日志 |

### T-12 · 升级前备份接入

| 项 | 内容 |
|---|---|
| **目标** | 升级前对配置+数据做快照，**备份失败则拒绝升级** |
| **现状证据** | `services/operations/backup.py` 存在但未接入升级（盘点 §8.5） |
| **修改范围** | `upgrade.py` 增加备份步骤，调用 `backup.create_backup()` |
| **不修改** | 不改 `backup.py` 的核心逻辑（只可能加参数） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py` |
| **前置依赖** | T-09、T-11 |
| **输入契约** | 备份范围分级（L1 配置+db / L2 用户数据 / L3 可选） |
| **输出契约** | `<root>/ops/upgrade/backups/<upgrade_id>/` 下 manifest + 文件 |
| **负责人建议** | **Hermes** |
| **并行关系** | 与 T-11 并行（T-11 改锁区域，T-12 改备份区域，同文件需分段协调） |
| **测试要求** | ①备份成功 ⇒ 目录结构正确 + manifest 含 sha256<br>②**备份失败（目录只读）⇒ 升级拒绝执行**<br>③L1 必含 `factory.db`（用 SQLite `.backup` API，不是 cp）<br>④不覆盖历史备份 |
| **验收标准** | 4 项测试全过；失败注入证明备份失败会阻断 |
| **失败处理** | 备份失败是**硬停止**，不是警告（设计文档 §7.1.3） |
| **交付证据** | 测试文件；一次真实备份的目录树 |

### T-13 · Staging 安装与原子切换

| 项 | 内容 |
|---|---|
| **目标** | 安装到 staging 目录，校验后切换，不覆盖运行中环境 |
| **现状证据** | `MISSING`（盘点 §4.1「无 staging + 原子切换」） |
| **修改范围** | `upgrade.py` 的 INSTALLING / SWITCHING 步骤 |
| **不修改** | 不实现重启（T-15 用 F-4）；不实现回滚（T-20） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py` |
| **前置依赖** | T-12 |
| **输入契约** | 目标 wheel 路径 + 校验结果 |
| **输出契约** | staging 目录 → 切换后正式位置；记录 `previous_path` 供回滚 |
| **负责人建议** | **Codex** |
| **并行关系** | 依赖 T-12；可与 T-14（维护态）并行 |
| **测试要求** | ①staging 安装成功 ⇒ import 测试通过<br>②staging 校验失败 ⇒ 不切换<br>③切换原子性：切换过程中断 ⇒ 旧环境仍可用<br>④记录 previous 路径供回滚 |
| **验收标准** | 4 项测试全过；真实隔离环境完成一次切换 |
| **失败处理** | 切换失败 ⇒ 保持旧环境，报告失败，不留下半切换状态 |
| **交付证据** | 测试文件；切换前后目录对比 |

### T-14 · 维护状态与在途任务收敛

| 项 | 内容 |
|---|---|
| **目标** | 升级期间进入维护态，阻止新任务写入，等待在途任务收敛 |
| **现状证据** | `MISSING`（设计文档要求但盘点未涉及） |
| **修改范围** | `upgrade.py` 增加维护态；`<root>/ops/upgrade/maintenance.json` |
| **不修改** | 不改任务调度器核心（只增加检查点） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py`、`apps/api/main.py`（增加维护态中间件，**需与 T-18 协调同文件**） |
| **前置依赖** | T-13 |
| **输入契约** | 超时配置（默认等待 60s） |
| **输出契约** | 维护态期间写请求返回 `503 SERVICE_IN_MAINTENANCE` |
| **负责人建议** | **Hermes** |
| **并行关系** | **注意**：T-14 与 T-18 都改 `apps/api/main.py`，必须串行或分段 |
| **测试要求** | ①维护态期间写请求 503<br>②读请求仍可用<br>③在途任务超时后明确报告"仍有 N 个任务未收敛"<br>④升级结束维护态自动解除 |
| **验收标准** | 4 项测试全过 |
| **失败处理** | 在途任务无法收敛 ⇒ 明确报告并让用户决定，**不强制杀进程** |
| **交付证据** | 测试文件 |

### T-15 · 服务重启与 Doctor 复诊

| 项 | 内容 |
|---|---|
| **目标** | 调用 F-4 Lifecycle 重启，用 F-1 Doctor 复诊，失败进恢复 |
| **现状证据** | F-4 / F-1 已实现可直接复用 |
| **修改范围** | `upgrade.py` 的 RESTARTING / VERIFYING 步骤 |
| **不修改** | 不改 `lifecycle.py` / `diagnose.py` |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py` |
| **前置依赖** | T-13 |
| **输入契约** | 无 |
| **输出契约** | 复诊结果 + HTTP health 结果；失败时进入 ROLLING_BACK |
| **负责人建议** | **Codex** |
| **并行关系** | 与 T-14 并行（不同文件） |
| **测试要求** | ①重启成功 + Doctor PASS ⇒ SUCCEEDED<br>②Doctor FAIL ⇒ 触发回滚<br>③health 不通 ⇒ 触发回滚<br>④复诊证据完整 |
| **验收标准** | 4 项测试全过；真实进程重启验证 |
| **失败处理** | 复诊失败**自动**回滚（不询问），符合设计文档 §3.1.2 |
| **交付证据** | 测试文件；一次真实重启 + 复诊输出 |

### T-16 · Plugin 兼容性检查（不接管生命周期）

| 项 | 内容 |
|---|---|
| **目标** | 升级前检查已安装 Plugin 与目标版本兼容性，列出不兼容项 |
| **现状证据** | `MISSING`（盘点 §5.2「无 Plugin/Agent/Runtime 版本兼容矩阵」） |
| **修改范围** | `upgrade.py` 增加 Plugin 检查步骤，**只读**调用 `kernel` 的现有接口 |
| **不修改** | **不得**复制 Plugin Kernel；**不得**改 `kernel.py`；不实现 Plugin 升级（归 Plugin Kernel） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py` |
| **前置依赖** | T-09 |
| **输入契约** | 目标版本的 `plugin_api` 兼容范围 |
| **输出契约** | `incompatible_plugins: list[{plugin_id, version, reason}]` |
| **负责人建议** | **Hermes** |
| **并行关系** | 与 T-15 并行（不同文件） |
| **测试要求** | ①兼容插件不报错<br>②不兼容插件被列出<br>③只读：检查不改变 Plugin 状态<br>④无 Plugin 时正常返回空列表 |
| **验收标准** | 4 项测试全过 |
| **失败处理** | Plugin 状态读取失败 ⇒ 报告 `UNKNOWN` 并让用户确认，不默认放行 |
| **交付证据** | 测试文件 |

---

## P1-5：Rollback & Recovery

### T-17 · 备份恢复服务测试补全

| 项 | 内容 |
|---|---|
| **目标** | 补 `services/operations/backup.py` 的专项测试（当前 `UNKNOWN`） |
| **现状证据** | 盘点 §6.1「备份恢复专项测试：`UNKNOWN`」 |
| **修改范围** | 新增 `scripts/test_p1_backup_restore.py` |
| **不修改** | 不改 `backup.py`（除非发现真实缺陷并单独报告） |
| **文件边界** | `scripts/test_p1_backup_restore.py`（新增） |
| **前置依赖** | 无 |
| **输入契约** | 无 |
| **输出契约** | 备份→恢复往返一致性测试 |
| **负责人建议** | **Codex** |
| **并行关系** | 可随时并行（只新增测试文件） |
| **测试要求** | ①create → list → restore 往返数据一致<br>②备份不含排除项（`_excluded`）<br>③恢复不覆盖无关文件<br>④损坏备份 ⇒ 明确失败 |
| **验收标准** | 4 项测试全过；若发现缺陷，**单独报告不擅自修** |
| **失败处理** | 若 `backup.py` 有真实缺陷，标记 BLOCKED 并报告，不扩大本任务范围 |
| **交付证据** | 测试文件 + 结果 |

### T-18 · 版本与更新查询 API

| 项 | 内容 |
|---|---|
| **目标** | 暴露 `GET /api/foundation/version`、`GET /api/foundation/update/check` |
| **现状证据** | API 无版本端点、无 update（盘点 §7.3） |
| **修改范围** | `apps/api/main.py`、`apps/api/security.py`（权限常量 + authorization_rule） |
| **不修改** | 不改服务实现（T-03/T-05b 已完成） |
| **文件边界** | `apps/api/main.py`、`apps/api/security.py` |
| **前置依赖** | **T-02, T-05b** |
| **输入契约** | 无 |
| **输出契约** | JSON 含 `product_version` / `api_contract_version` / `schema_versions` / `update` 结果 |
| **负责人建议** | **Codex**（API 域主责） |
| **并行关系** | **注意**：与 T-14 都改 `main.py`，必须串行 |
| **测试要求** | ①认证通过 → 200<br>②无权限 → 403<br>③`api:write` 不足以访问 `update:read`<br>④CLI 与 API 结果一致<br>⑤审计事件写入 |
| **验收标准** | 5 项测试全过；真实 HTTP 验证 |
| **失败处理** | 权限遗漏 ⇒ 必须在 `authorization_rule` 补规则，不得用 `api:write` 兜底 |
| **交付证据** | 测试文件；curl 实测输出 |

### T-19 · 升级/迁移/回滚 API

| 项 | 内容 |
|---|---|
| **目标** | 暴露 upgrade plan/execute/status、migrate plan/apply、rollback |
| **现状证据** | 全部 `MISSING` |
| **修改范围** | `apps/api/main.py`、`apps/api/security.py` |
| **不修改** | 不改服务实现 |
| **文件边界** | `apps/api/main.py`、`apps/api/security.py` |
| **前置依赖** | **T-09, T-13, T-20** |
| **输入契约** | 无 |
| **输出契约** | 按设计文档 §4.5.1 路由 |
| **负责人建议** | **Codex** |
| **并行关系** | 依赖服务完成后；与 T-22 并行 |
| **测试要求** | ①`api:write` 执行 upgrade ⇒ 403<br>②`upgrade:execute` ⇒ 200<br>③`confirm=false` ⇒ 拒绝<br>④审计 actor 正确<br>⑤多 Root 隔离 |
| **验收标准** | 5 项测试全过 |
| **失败处理** | 同 T-18 |
| **交付证据** | 测试文件；curl 实测 |

### T-20 · OS 包级回滚

| 项 | 内容 |
|---|---|
| **目标** | 从升级前快照恢复：软件版本 + 配置 + 数据 |
| **现状证据** | `MISSING`（盘点 §6.2「OS 包级回滚」） |
| **修改范围** | `upgrade.py` 的 `rollback()` |
| **不修改** | 不改 F-3 Uninstall（不同语义） |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py` |
| **前置依赖** | **T-12（备份）、T-13（previous 记录）** |
| **输入契约** | `upgrade_id` + `confirm=True` |
| **输出契约** | `RollbackResult(status: ROLLED_BACK|ROLLBACK_FAILED, restored: list, data_loss_warning: str|None)` |
| **负责人建议** | **Hermes** |
| **并行关系** | 依赖 T-12/T-13；与 T-17 并行 |
| **测试要求** | ①回滚后版本 == 升级前版本<br>②配置恢复原值<br>③数据恢复（**明确告知有损**）<br>④回滚失败 ⇒ `ROLLBACK_FAILED` 终止态<br>⑤回滚证据完整 |
| **验收标准** | 5 项测试全过；真实回滚验证 |
| **失败处理** | 回滚失败**不伪装成功**，进入终止态并需人工介入 |
| **交付证据** | 测试文件；真实回滚输出 |

### T-21 · 崩溃恢复检测

| 项 | 内容 |
|---|---|
| **目标** | 检测上次升级异常中断，Doctor 报告并提供恢复指引 |
| **现状证据** | `MISSING` |
| **修改范围** | `upgrade.py` 增加状态文件检测；`diagnose.py` 增加 `UPGRADE_INTERRUPTED` 检查项 |
| **不修改** | 不改 Doctor 其他检查项 |
| **文件边界** | `src/ai_factory_os/services/foundation/upgrade.py`、`src/ai_factory_os/services/foundation/diagnose.py` |
| **前置依赖** | T-13 |
| **输入契约** | `<root>/ops/upgrade/state.json` |
| **输出契约** | Doctor CRITICAL 项 `F1-08-01 UPGRADE_INTERRUPTED` + 恢复命令提示 |
| **负责人建议** | **Codex** |
| **并行关系** | 与 T-20 并行（不同文件） |
| **测试要求** | ①升级中 SIGKILL ⇒ 重启后 Doctor 报 CRITICAL<br>②正常完成后不误报<br>③恢复指引正确<br>④**不自动回滚**（只报告） |
| **验收标准** | 4 项测试全过；真实 kill 验证 |
| **失败处理** | 状态文件损坏 ⇒ 报告 `UNKNOWN` 状态，不假设 |
| **交付证据** | 测试文件；真实 kill 后的 Doctor 输出 |

### T-22 · 升级演练脚本与故障注入

| 项 | 内容 |
|---|---|
| **目标** | 一键演练：构建→安装→升级→回滚；故障注入测试 |
| **现状证据** | `deploy_e2e.sh` 过时；无回滚演练（盘点 §3.2、§6.2） |
| **修改范围** | 新增 `scripts/drill_release_update.py` |
| **不修改** | 不改服务实现 |
| **文件边界** | `scripts/drill_release_update.py`（新增） |
| **前置依赖** | **T-19, T-20, T-21** |
| **输入契约** | 隔离 root 路径（**强制要求，不得用 `$HOME/.factory`**） |
| **输出契约** | 演练报告：每步耗时、结果、证据 |
| **负责人建议** | **Hermes** |
| **并行关系** | 依赖 P1-5 全部完成后 |
| **测试要求** | ①完整演练通过<br>②故障注入：安装失败 ⇒ 回滚成功<br>③故障注入：Doctor 失败 ⇒ 回滚成功<br>④故障注入：备份失败 ⇒ 拒绝升级<br>⑤演练不使用生产 root（断言） |
| **验收标准** | 5 项测试全过；演练报告可读 |
| **失败处理** | 演练失败 ⇒ 报告真实原因，不跳过 |
| **交付证据** | 演练脚本 + 一次完整运行的报告 |

---

## P1-6：Supply Chain Hardening

### T-23 ~ T-28（可与 P1-1~P1-5 并行准备，不阻塞）

| Task | 目标 | 前置 | 负责人 |
|---|---|---|---|
| **T-23** | 制品签名（ed25519）与验签实现 | T-03 | Hermes |
| **T-24** | 签名密钥管理与轮换边界文档 | T-23 | Hermes |
| **T-25** | 为 `1.4.0` 打 `v1.4.0` tag（**需人工批准**） | 无 | 用户执行 |
| **T-26** | 私有发布源抽象（file:// / HTTP） | T-05 | Codex |
| **T-27** | 发布门禁 `factory eval --gate` 落地或修正 registry | T-01 | Codex |
| **T-28** | 废弃文档清理（`/version`、`/ready` 等历史陈述） | 无 | Hermes |

---

# 7. 任务依赖关系图

```
                          ┌─────────┐
                          │  T-25   │ (tag，人工)
                          └─────────┘

┌──────┐  ┌──────┐  ┌──────┐
│ T-01 │  │ T-02 │  │ T-03 │   ← P1-1 第一批（可全并行）
│ CI   │  │ 版本 │  │Manifest│
└──┬───┘  └──┬───┘  └──┬───┘
   │         │         │
   │         │    ┌────┴────┐
   │         │    │  T-04   │ 构建
   │         │    └────┬────┘
   │         │    ┌────┴────┐
   │         │    │  T-05   │ 渠道
   │         │    └────┬────┘
   │         │         │
   │    ┌────┴─────────┴────┐
   │    │      T-05b        │ 只读检查
   │    └────┬──────────────┘
   │    ┌────┴────┐
   │    │  T-05c  │ 兼容性
   │    └────┬────┘
   │         │
   │    ┌────┴──────────────────────────────┐
   │    │  P1-3: T-06 → T-07 → T-08        │ 迁移（串行，同文件）
   │    └────┬──────────────────────────────┘
   │         │
┌──┴─────────┴──────────────────────────────────────┐
│  T-09 UpgradePlan（依赖 T-03/T-05c/T-07）          │
└──┬────────────────────────────────────────────────┘
   │
   ├──→ T-10 update 安全化（独立，可提前做）
   ├──→ T-11 锁 ──→ T-12 备份 ──→ T-13 staging/切换
   │                              ├──→ T-14 维护态
   │                              ├──→ T-15 重启/复诊
   │                              └──→ T-21 崩溃检测
   ├──→ T-16 Plugin 兼容
   │
   └──→ T-20 回滚（依赖 T-12/T-13）

   T-18 版本/更新 API（依赖 T-02/T-05b，**与 T-14 抢 main.py**）
   T-19 升级/迁移/回滚 API（依赖 T-09/T-13/T-20）
   T-17 备份测试（独立）
   T-22 演练（依赖 T-19/T-20/T-21）

   P1-6: T-23..T-28 与上述并行准备
```

## 7.1 关键路径

```
T-01 → T-02 → T-03 → T-04 → T-05 → T-05b → T-05c
  → T-06 → T-07 → T-08 → T-09 → T-11 → T-12 → T-13
  → T-15 → T-20 → T-19 → T-22
```

**关键路径长度：18 个任务**（不可压缩的部分）。
`T-10`（update 安全化）虽不在关键路径上，但**风险最高，应最先做**。

---

# 8. Hermes / Codex 并行分工

## 8.1 分配原则

1. **按文件写入边界分配**，不按 Agent 名称
2. **同一文件同一时间只有一个 Agent 修改**
3. 公共契约先定义（T-03/T-05c），再并行实施
4. 每个任务自带测试与证据

## 8.2 文件级写入边界

| 文件 | 归属 Agent | 涉及任务 |
|---|---|---|
| `.github/workflows/ci.yml` | **Hermes** | T-01 |
| `scripts/check_wheel.sh` | **Hermes** | T-01 |
| `scripts/bump_version.sh` | **Codex** | T-02 |
| `docs/release.md` | **Codex** | T-02 |
| `apps/cli/__init__.py` | **Codex** | T-02 |
| **`apps/cli/main.py`** | **分段**：T-02/T-10 → Hermes；T-05b 的 check 分支 → Hermes | 需串行 |
| **`apps/api/main.py`** | **分段**：T-02/T-18 → Codex；T-14 → Hermes | **必须串行，见 §8.4** |
| `apps/api/security.py` | **Codex** | T-18, T-19 |
| `src/.../contracts/release/*` | **Hermes** | T-03, T-05 |
| `src/.../contracts/release/compat.py` | **Codex** | T-05c |
| `src/.../foundation/release.py` | **Hermes** | T-03, T-05 |
| `src/.../foundation/discovery.py` | **Hermes** | T-05b |
| **`src/.../foundation/migration.py`** | **Codex** | T-06, T-07, T-08（串行） |
| **`src/.../foundation/upgrade.py`** | **分段**（见 §8.3） | T-09..T-21 |
| `src/.../foundation/diagnose.py` | **Codex** | T-21（仅追加检查项） |
| `scripts/build_release.py` | **Codex** | T-04 |
| `scripts/test_p1_*.py` | 按任务归属 | — |
| `scripts/drill_release_update.py` | **Hermes** | T-22 |
| 三处 schema 模块（追加钩子） | **Codex** | T-06 |

## 8.3 `upgrade.py` 的分段（同文件多人）

`upgrade.py` 是本期最大的单文件，必须分段：

| 区段 | 内容 | Agent | 任务 |
|---|---|---|---|
| A | `UpgradePlan` + `plan()` | Hermes | T-09 |
| B | 锁 | Codex | T-11 |
| C | 备份 | Hermes | T-12 |
| D | staging + 切换 | Codex | T-13 |
| E | 维护态 | Hermes | T-14 |
| F | 重启 + 复诊 | Codex | T-15 |
| G | Plugin 检查 | Hermes | T-16 |
| H | 回滚 | Hermes | T-20 |
| I | 崩溃检测 | Codex | T-21 |

**执行方式**：**不相同文件并行**。顺序建议：
`A(Hermes) → B(Codex) → C(Hermes) → D(Codex) → {E(Hermes) ∥ F(Codex)} → G(Hermes) → H(Hermes) → I(Codex)`

其中 E 和 F 虽不同文件区段，但同文件，仍须串行。

## 8.4 冲突点：`apps/api/main.py`

| 任务 | 改动 |
|---|---|
| T-02 | 版本定义 |
| T-14 | 维护态中间件 |
| T-18 | 版本/更新端点 |
| T-19 | 升级/迁移/回滚端点 |

**必须串行**：`T-02 → T-18 → T-14 → T-19`

理由：四个任务都在同一文件的不同位置，但 Git 合并冲突风险高。

## 8.5 分工汇总

| Agent | 任务数 | 任务 |
|---|---|---|
| **Hermes** | 12 | T-01, T-03, T-05, T-05b, T-09, T-10, T-12, T-14, T-16, T-20, T-22, T-23, T-24, T-28 |
| **Codex** | 13 | T-02, T-04, T-05c, T-06, T-07, T-08, T-11, T-13, T-15, T-17, T-18, T-19, T-21, T-26, T-27 |
| **用户** | 1 | T-25（打 tag，需人工批准） |

（部分任务重叠导致合计 > 28，含子任务）

## 8.6 并行批次建议

| 批次 | 可并行任务 | 说明 |
|---|---|---|
| **批次 1** | T-01(H) ∥ T-02(C) ∥ T-03(H) ∥ T-10(H)* | 四文件互不重叠<br>*T-10 与 T-02 都改 `main.py`，须 T-02 完成后 |
| **批次 2** | T-04(C) ∥ T-05(H) | 依赖 T-03 |
| **批次 3** | T-05b(H) ∥ T-05c(C) ∥ T-06(C)** | **T-05c 与 T-06 都是 Codex，需排队 |
| **批次 4** | T-07(C)→T-08(C) ∥ T-11(C) | 迁移串行；锁独立 |
| **批次 5** | T-09(H) → T-12(H) ∥ T-13(C) | upgrade.py 分段 |
| **批次 6** | T-14(H) ∥ T-15(C) ∥ T-16(H) ∥ T-21(C) | 需协调 main.py |
| **批次 7** | T-17(C) ∥ T-18(C) ∥ T-20(H) | |
| **批次 8** | T-19(C) → T-22(H) | 收尾 |

---

# 9. 每个任务的验收标准

> 已在 §6 每个任务的「验收标准」字段中给出。此处汇总验收原则。

## 9.1 通用验收原则

| # | 原则 |
|---|---|
| 1 | **每个任务必须有独立测试文件**，不得依赖其他任务的测试 |
| 2 | **不得通过修改断言或删除测试来通过** |
| 3 | 只读任务必须**自证只读**（前后快照全等） |
| 4 | 有副作用任务必须**失败注入测试** |
| 5 | 敏感操作必须有**负向断言**（如 grep 确认无伪成功路径） |
| 6 | 隔离环境验证，**不得使用生产 `~/.factory`** |
| 7 | 每个任务交付时给出**真实运行证据**，不是"应该可以" |

## 9.2 阶段级验收门槛

| 阶段 | 门槛 |
|---|---|
| P1-1 | CI 三 job 可阻塞；版本 grep 全绿；manifest 可解析 |
| P1-2 | `update check` 零写盘自证；兼容性 fail-closed |
| P1-3 | 迁移幂等有双次运行证据；失败报告 PARTIAL |
| P1-4 | 真实隔离环境完成一次完整升级；失败自动回滚 |
| P1-5 | 故障注入 5 种场景全部正确处理；演练脚本可一键运行 |
| P1-6 | 签名验证 fail-closed；私有源可用 |

---

# 10. 风险与待决策事项

## 10.1 8 项待裁决（逐项给出建议）

### R1 · 发布源：第一阶段采用 GitHub Releases，保留私有源抽象

| 项 | 内容 |
|---|---|
| **建议** | ✅ 采纳。T-03 定义 `ReleaseSource` 抽象，T-04 产出 manifest，第一阶段用本地目录 + GitHub Releases URL，T-26 补私有源 |
| **依据** | 盘点确认当前无任何制品存储；GitHub Releases 零成本、可审计、有 sha256 |
| **影响** | 决定 T-03 的接口设计（必须抽象，不能硬编码 HTTP） |
| **阻塞实施** | ❌ 不阻塞（已有明确方向） |

### R2 · 签名密钥所有权

| 项 | 内容 |
|---|---|
| **建议** | 发行方（你/组织）持有 ed25519 私钥，**不入仓库**；公钥内置到产品中用于验签。轮换通过 `key_id` 字段支持。 |
| **依据** | 设计文档 §2.4.3；签名私钥入库等于没有签名 |
| **影响** | T-23/T-24 的实现；若无密钥，T-23 可先实现验签框架（跳过实际签名） |
| **阻塞实施** | ⚠️ **部分阻塞 P1-6**，不阻塞 P1-1~P1-5 |

### R3 · `~/factory-venv` 旧版安装纳入首次升级测试

| 项 | 内容 |
|---|---|
| **建议** | ✅ 纳入但要**先隔离复制**。当前 `~/factory-venv` 是 11-22 的旧轮子（`1.4.0` 但缺 F-1~F-4 命令）。做法：复制到 `/tmp/legacy-venv-test/`，在副本上测试"旧版→1.4.0"升级，**不动原目录**。 |
| **依据** | 盘点 §4.1 明确指出该环境会干扰"安装环境版本"的解读 |
| **影响** | T-13 的测试设计 |
| **阻塞实施** | ❌ 不阻塞 |

### R4 · Schema 版本：独立版本 + 统一 Registry

| 项 | 内容 |
|---|---|
| **建议** | ✅ **已裁决**（§3.3）。保留 3 处独立版本，Registry 只做发现/排序/执行/验证/审计 |
| **依据** | 三模块变更节奏不同；强行合并会导致全局版本空转 |
| **影响** | T-06 的设计 |
| **阻塞实施** | ❌ 不阻塞（已决） |

### R5 · 升级期间数据写入

| 项 | 内容 |
|---|---|
| **建议** | ✅ 维护态 + 在途任务收敛（T-14）。写请求返回 503，等待在途任务完成（默认 60s），超时则报告并让用户决定。 |
| **依据** | 设计文档要求；简单粗暴杀进程会丢数据 |
| **影响** | T-14 的实现；需要 `main.py` 加中间件 |
| **阻塞实施** | ❌ 不阻塞 |

### R6 · Dry-run

| 项 | 内容 |
|---|---|
| **建议** | ✅ **必须有升级计划预演**（T-09 的 `plan`），但**不得**把预演当成真实升级验证。预演只输出计划，不接触文件系统。 |
| **依据** | 设计文档；把 dry-run 当验证是常见的安全错觉 |
| **影响** | T-09 的语义 |
| **阻塞实施** | ❌ 不阻塞 |

### R7 · 多 Company

| 项 | 内容 |
|---|---|
| **建议** | ✅ **按 Factory Root 全局升级**，不拆 Company。 |
| **依据** | 软件版本是进程级的，同一 Root 下所有 Company 共用一份 site-packages，技术上无法分 Company 升级 |
| **影响** | 架构边界（§3.5） |
| **阻塞实施** | ❌ 不阻塞（已决） |

### R8 · Plugin 边界

| 项 | 内容 |
|---|---|
| **建议** | ✅ 本期**只做兼容性检查和编排协调**，插件生命周期仍归 Plugin Kernel。 |
| **依据** | 避免复制 Plugin Kernel |
| **影响** | T-16 的范围 |
| **阻塞实施** | ❌ 不阻塞（已决） |

## 10.2 UNKNOWN 项（不编造）

| # | 项 | 状态 | 处理 |
|---|---|---|---|
| U1 | 备份/恢复服务的测试覆盖 | `UNKNOWN` | T-17 补测；若发现缺陷单独报告 |
| U2 | `factory recover` / `checkpoint` 与升级的关系 | `UNKNOWN` | 不在本期范围，标注即可 |
| U3 | 业务 Release/Rollback 服务的测试完整性 | `UNKNOWN` | 不在本期范围（与 OS 发布不同域） |
| U4 | 签名密钥是否已存在 | `UNKNOWN` | R2 待你确认 |
| U5 | GitHub Releases 是否启用 | `UNKNOWN` | R1 待你确认 |

## 10.3 工程风险

| # | 风险 | 等级 | 缓解 |
|---|---|---|---|
| K1 | 工作区有 247 modified + 83 untracked（其他 Agent） | **高** | 所有任务在独立分支或明确文件边界内实施；不得 `git add .` |
| K2 | `apps/api/main.py` 被 4 个任务争抢 | **高** | §8.4 强制串行 |
| K3 | `upgrade.py` 是本期最大文件 | 中 | §8.3 分段，不同时改 |
| K4 | `factory update` 当前伪成功 | **高** | T-10 优先做 |
| K5 | `check_wheel.sh` 默认生产 root | **中** | T-01 强制隔离 |
| K6 | CI 无 pytest 基线 | 中 | T-01 先补 |
| K7 | 迁移框架可能与现有自愈逻辑冲突 | 中 | T-06 不改现有自愈，只加声明钩子 |
| K8 | 签名密钥缺失阻塞 P1-6 | 低 | P1-6 非阻塞项 |

---

# 11. 明确的非目标

| # | 非目标 | 理由 |
|---|---|---|
| 1 | 无需人工确认的全自动升级 | 违反核心产品原则 |
| 2 | 增量/差分分发 | 首期优先正确性 |
| 3 | 多节点集群滚动升级 | 单进程部署模型 |
| 4 | 零停机在线 schema 迁移 | 同上 |
| 5 | 降级到任意历史版本 | 仅支持回到升级前快照 |
| 6 | Plugin 生命周期管理 | 归 Plugin Kernel |
| 7 | 二进制制品分发 | 当前纯 Python |
| 8 | Sigstore/cosign 集成 | 企业定制，P1-6 可选 |
| 9 | 跨 Root 统一升级编排 | Root 隔离是设计基础 |
| 10 | Schema 自动降级（downgrade migration） | 破坏性，需人工 |
| 11 | 升级进度 WebSocket 推送 | 首期用轮询 |
| 12 | LLM 参与的升级决策 | 违反"LLM 不负责确定性控制" |
| 13 | API 版本路由前缀（`/api/v2/`） | 本期只做版本暴露，不做多版本共存 |
| 14 | 修改现有 F-1~F-4 服务 | 已验收，只复用不修改（除 T-21 追加检查项） |

---

# 12. 实施启动条件

## 12.1 必须满足（阻塞）

| # | 条件 | 当前状态 |
|---|---|---|
| 1 | 工作区其他 Agent 的修改有明确归属说明 | ⚠️ 247 modified + 83 untracked 属于多方，需确认不会与本期文件冲突 |
| 2 | 本期任务的文件边界与现有未提交修改无重叠 | ❓ **需核实**（见 §12.3） |
| 3 | T-03 的 Manifest 契约评审通过 | ❌ 待评审 |
| 4 | T-01 的 CI 方案评审通过 | ❌ 待评审 |

## 12.2 建议满足（非阻塞）

| # | 条件 |
|---|---|
| 1 | R1/R2 决策（发布源、签名密钥） |
| 2 | T-25 的 `v1.4.0` tag（可与实施并行） |

## 12.3 文件冲突核实结果（已实证）

**核实方法**：`git status --porcelain <本期所有目标文件>`（基线 HEAD `955b2384`）

### 12.3.1 结论：**11 个目标文件 clean，4 个有 lint-only 修改**

| 文件 | 状态 | 性质 |
|---|---|---|
| `.github/workflows/ci.yml` | ✅ clean | — |
| `scripts/check_wheel.sh` | ✅ clean | — |
| `scripts/bump_version.sh` | ✅ clean | — |
| `docs/release.md` | ✅ clean | — |
| `apps/cli/__init__.py` | ✅ clean | — |
| **`apps/api/main.py`** | ✅ **clean** | 31 文件闭包已提交，无后续修改 |
| **`apps/api/security.py`** | ✅ **clean** | 同上 |
| **`apps/cli/main.py`** | ✅ **clean** | 同上 |
| `src/.../foundation/diagnose.py` | ✅ clean | — |
| `src/.../foundation/lifecycle.py` | ✅ clean | — |
| `src/.../services/operations/backup.py` | ⚠️ `M` (8 行) | **lint only**：去 `# noqa: BLE001` |
| `src/.../services/learning/history_search.py` | ⚠️ `M` (5 行) | **lint only**：`typing.Iterable`→`collections.abc` |
| `src/.../services/organization/artifact_contract.py` | ⚠️ `M` (12 行) | **lint only**：`timezone.utc`→`UTC` |
| `src/.../infrastructure/retrieval/knowledge_store.py` | ⚠️ `M` (31 行) | **lint only**：类型导入现代化 |

### 12.3.2 对实施的影响

**4 个 lint-only 修改涉及的正是 T-06 要加声明钩子的三个 schema 模块 + T-12/T-17 要用的 backup.py。**

风险评估：
- 改动**不改变语义**（仅导入写法与注释）
- 但这些是**其他 Agent 的未提交工作**，按约束不得覆盖

**实施规则（补充到 §12.1）**：

> T-06 / T-12 / T-17 在修改上述 4 个文件前，必须先 `git diff` 确认
> lint 改动仍在，并采用**追加式修改**（在文件末尾或独立位置追加，
> 不触碰已改动行），避免与他人工作冲突。
>
> 若发现冲突无法安全追加 ⇒ **暂停并报告**。

### 12.3.3 关键好消息

**T-02 / T-10 / T-14 / T-18 / T-19 涉及的三个最抢手文件
（`apps/api/main.py`、`apps/api/security.py`、`apps/cli/main.py`）全部 clean**，
§8.4 的串行要求是为了避免**本计划内部**的冲突，不存在与外部 Agent 的冲突。

---

# 13. 最终基线版本及变更规则

## 13.1 冻结基线

| 项 | 值 |
|---|---|
| 计划版本 | **v1.0 冻结** |
| 冻结日期 | 2026-11-25 |
| 基线 HEAD | `955b238420c81bce46d36e9561f4c5e5e4957845` |
| 产品版本 | `1.4.0` |
| API 契约版本 | **待定义，建议 `1.0.0`** |
| 阶段数 | 6 |
| 任务数 | 28 |

## 13.2 变更规则

| 变更类型 | 规则 |
|---|---|
| **新增任务** | 必须说明插入位置、依赖、文件边界；不得改变已有任务编号 |
| **任务拆分** | 例如 T-09 拆成 T-09a/T-09b，保留原编号前缀 |
| **任务删除** | 需说明理由；编号永久保留不复用 |
| **验收标准修改** | **只能加严，不能放松** |
| **文件边界变更** | 必须确认无 Agent 冲突 |
| **阶段调整** | 需重新评估关键路径 |
| **发现新缺口** | 追加为新任务（T-29+），不改已有任务 |

## 13.3 基线与实现的关系

本计划冻结后：

- 实施中的**任何偏离**必须记录在任务交付证据中
- 若某任务的现实约束与本计划不符 ⇒ **暂停并报告**，不擅自调整
- 本计划**不是**一成不变的（可根据实施反馈修订），但修订需走 §13.2 的规则

---

# 附录 A：本计划的事实核查记录

| 核查项 | 方法 | 结果 |
|---|---|---|
| 架构设计文档 | 读取前 180 行 + 结构化检查 | 1188 行，6 阶段 14 裁决 |
| 代码盘点文档 | 完整读取 531 行 | 18 任务、14 缺口 |
| `API version="0.1.0"` | `sed -n '915,925p' apps/api/main.py` | ✅ 确认硬编码 |
| `factory update` 伪成功 | `sed -n '2915,2945p' apps/cli/main.py` | ✅ 确认 `L.append("更新完成")` 在错误后仍执行 |
| Schema 版本分布 | `grep -rn "_SCHEMA_VERSION\|CONTRACT_SCHEMA_VERSION\|_INDEX_VERSION"` | ✅ 3 处独立 |
| CI 现状 | `cat .github/workflows/ci.yml` | ✅ 无 pytest/wheel/publish |
| 最新 tag | `git tag --sort=-v:refname \| head -3` | ✅ `v1.3.50` |
| F-2/F-3 plan 持久化 | `grep _plans_dir` | ✅ `ops/repair/plans`、`ops/uninstall/plans` |
| backup 接口 | `grep "^def \|^class " backup.py` | ✅ `create_backup`/`list_backups`/`restore_backup` |
| 权限常量 | `grep "_PERMISSION = " security.py` | ✅ 已有 repair/uninstall/service 等 |

## A.1 本轮未执行

- 未修改任何代码、配置、测试
- 未执行安装/卸载/升级/迁移
- 未访问或修改生产 `~/.factory`
- 未执行任何 Git 写操作
- 仅新增本计划文档

---

# 附录 B：任务总表（速查）

| ID | 阶段 | 任务 | Agent | 依赖 |
|---|---|---|---|---|
| T-01 | P1-1 | CI 基线补全 | Hermes | — |
| T-02 | P1-1 | 版本单源化 + API 契约版本 | Codex | — |
| T-03 | P1-1 | Release Manifest 契约 | Hermes | — |
| T-04 | P1-1 | 构建制品与元数据 | Codex | T-03 |
| T-05 | P1-1 | 发布渠道模型 | Hermes | T-03 |
| T-05b | P1-2 | UpdateDiscovery 只读 | Hermes | T-03,T-05 |
| T-05c | P1-2 | 兼容性检查 | Codex | T-03 |
| T-06 | P1-3 | Migration Registry | Codex | — |
| T-07 | P1-3 | Migration Plan | Codex | T-06 |
| T-08 | P1-3 | Migration Execute | Codex | T-07 |
| T-09 | P1-4 | UpgradePlan | Hermes | T-03,T-05c,T-07 |
| T-10 | P1-4 | update 安全化 | Hermes | — |
| T-11 | P1-4 | 升级锁 | Codex | T-09 |
| T-12 | P1-4 | 升级前备份 | Hermes | T-09,T-11 |
| T-13 | P1-4 | Staging 与切换 | Codex | T-12 |
| T-14 | P1-4 | 维护态 | Hermes | T-13 |
| T-15 | P1-4 | 重启与复诊 | Codex | T-13 |
| T-16 | P1-4 | Plugin 兼容 | Hermes | T-09 |
| T-17 | P1-5 | 备份测试补全 | Codex | — |
| T-18 | P1-5 | 版本/更新 API | Codex | T-02,T-05b |
| T-19 | P1-5 | 升级/迁移/回滚 API | Codex | T-09,T-13,T-20 |
| T-20 | P1-5 | OS 包级回滚 | Hermes | T-12,T-13 |
| T-21 | P1-5 | 崩溃恢复检测 | Codex | T-13 |
| T-22 | P1-5 | 演练脚本 | Hermes | T-19,T-20,T-21 |
| T-23 | P1-6 | 制品签名 | Hermes | T-03 |
| T-24 | P1-6 | 密钥管理文档 | Hermes | T-23 |
| T-25 | P1-6 | v1.4.0 tag | 用户 | — |
| T-26 | P1-6 | 私有源抽象 | Codex | T-05 |
| T-27 | P1-6 | 发布门禁 | Codex | T-01 |
| T-28 | P1-6 | 废弃文档清理 | Hermes | — |
