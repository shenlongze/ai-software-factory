# AI Factory OS — Foundation P1：Release & Update Management 架构与实施设计

> 版本：v1.0（设计文档，未实施）
> 日期：2026-11-25
> 状态：**设计待评审**
> 前置：Foundation P0（F-1 Doctor / F-2 Repair / F-3 Uninstall / F-4 Lifecycle / F-5 Version）已 ACCEPTED

---

# 第一部分：产品定义与范围

## 1.1 问题陈述

AI Factory OS 当前只有**版本号**，没有版本管理体系：

| 现状 | 证据 |
|---|---|
| 版本号存在且唯一 | `pyproject.toml [project].version = 1.4.0`（F-5 统一） |
| 版本可查询 | `factory --version` → `AI Factory OS v1.4.0` |
| **无升级能力** | 代码中无 `auto_update` / `self_update` / `check_update` |
| **无迁移能力** | `upgrade_migrate` 工具项 `status: "planned"`，`cli/api/fn` 全为 `None` |
| **无回滚能力** | 各服务明确排除 Upgrade/Rollback |
| 升级只能手工 | 重跑 `scripts/install.sh` |

**核心矛盾**：企业级系统需要可控、可审计、可回退的升级路径，当前只有"重装"。

## 1.2 产品定义

**Release & Update Management 是让 AI Factory OS 能够以可验证、可授权、可回退的方式演进的基础能力。**

它回答五个问题：

1. **当前是什么版本？**（Version）
2. **有没有新版本？**（Discovery）
3. **能不能升？要付出什么代价？**（Compatibility + Plan）
4. **怎么升，升到一半失败怎么办？**（Upgrade + Recovery）
5. **数据/配置/插件怎么跟着变？**（Migration）

## 1.3 范围边界

### 本期范围内

| 能力 | 说明 |
|---|---|
| Version Management | 版本事实源、发布通道、版本关系、兼容矩阵 |
| Release Management | Release Manifest、制品元数据、校验、渠道、撤回 |
| Update Discovery | 检查更新、差异、兼容性预检、离线/私有源 |
| Upgrade Management | 计划、授权、锁、备份、下载校验、安装、重启、健康验证 |
| Migration Management | Schema 版本、配置/数据/插件迁移、注册表、幂等、不可逆处理 |
| Rollback & Recovery | 软件/配置/数据回退、部分失败、崩溃恢复、证据 |

### 明确不在本期范围

| 排除项 | 理由 |
|---|---|
| 自动执行升级（无需人工确认） | 违反「未经授权不得自动升级」原则 |
| 增量/热补丁分发 | 企业级首期优先正确性，非带宽优化 |
| 多节点集群滚动升级 | 当前部署模型是单进程（`--workers 1`） |
| 数据库在线 schema 迁移（零停机） | 需先解决单进程限制 |
| 插件市场的自动上架审核 | 属 Plugin Ecosystem 自治域 |
| 二进制制品（当前为纯 Python wheel） | 无编译产物需分发 |
| 降级到任意历史版本 | 仅支持「回到升级前快照」 |
| 跨大版本破坏性迁移的自动执行 | 必须人工介入 |

## 1.4 与其他域的关系

```
                    ┌─────────────────────────┐
                    │  Release & Update Mgmt  │  ← 本期设计
                    │  （Foundation P1）       │
                    └───────────┬─────────────┘
                                │ 复用，不重建
        ┌───────────────────────┼───────────────────────┐
        │                       │                       │
   ┌────▼─────┐          ┌──────▼──────┐        ┌──────▼──────┐
   │ F-1      │          │ F-3         │        │ F-4         │
   │ Doctor   │          │ Uninstall   │        │ Lifecycle   │
   │ 升级前   │          │ 判定文件    │        │ 重启/停止   │
   │ 诊断     │          │ 归属        │        │ 健康校验    │
   └──────────┘          └─────────────┘        └─────────────┘
        │                       │                       │
   ┌────▼─────┐          ┌──────▼──────┐        ┌──────▼──────┐
   │ F-2      │          │ F-5         │        │ Governance  │
   │ Repair   │          │ 版本事实源  │        │ 审计/审批   │
   │ 升级后   │          │ (唯一权威)  │        │             │
   │ 修复     │          │             │        │             │
   └──────────┘          └─────────────┘        └─────────────┘
```

**关键裁决**：本期**不新建**安装器、不新建生命周期核心、不新建插件治理核心。
全部复用 Foundation P0 已验收的实现。

---

# 第二部分：领域模型

## 2.1 五种版本必须严格区分

这是本设计的**第一性原理**。混为一谈是升级事故的主要来源。

| 版本类型 | 符号 | 事实源 | 变化时机 | 示例 |
|---|---|---|---|---|
| **Git Commit** | `commit_sha` | Git 仓库 | 每次提交 | `955b2384...` |
| **源码版本** | `source_version` | `pyproject.toml [project].version` | 发版时手动 | `1.4.0` |
| **发行版本** | `release_version` | Release Manifest | 发布制品时 | `1.4.0` |
| **已安装版本** | `installed_version` | `importlib.metadata` (dist-info) | 安装/升级时 | `1.4.0` |
| **数据 Schema 版本** | `schema_version` | `~/.factory/` 内的版本记录 | 迁移时 | `1` → `2` |

### 2.1.1 为什么必须分开

**反例（真实发生）**：

- F-5 修复前，`install.sh` 硬编码 `VERSION="1.1.15"`，而 `pyproject.toml` 是 `1.4.0`
  ⇒ **已安装版本**与**源码版本**描述不符，用户看到 1.1.15，实际装的是 1.4.0。
- 当前 HEAD 里 `pyproject.toml` 曾是 `1.3.50`，而已提交的服务代码按 1.4.0 语义工作
  ⇒ **Git commit** 与 **源码版本**不同步。

### 2.1.2 版本派生规则

```
release_version  =  source_version（同一 Release 内必须相等）
installed_version ∈ {release_version} 或 {editable 模式的 source_version}
schema_version   与上述三者独立 —— 数据可以跨多个软件版本不变，也可以一个版本内多次变
```

**强制约束**：

- `ReleaseManifest.release_version` **必须**等于构建该制品的 `pyproject.toml [project].version`
- 构建时若不符 ⇒ **构建失败**（不是警告）
- `installed_version` 与 `release_version` 不等 ⇒ Doctor 报 **FAIL**（不是 WARN）

## 2.2 版本实体

### 2.2.1 语义版本

采用 **SemVer 2.0.0**，但增加**产品级预发布标记**：

```
MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]
```

| 位 | 含义（AI Factory OS 语境） | 举例 |
|---|---|---|
| MAJOR | 破坏性变更：数据 Schema 不兼容、CLI/API 契约破坏、插件 ABI 破坏 | `2.0.0` |
| MINOR | 向后兼容的新能力：新服务域、新 CLI 命令、新 API 路由 | `1.5.0` |
| PATCH | 向后兼容的缺陷修复 | `1.4.1` |
| PRERELEASE | 发布通道标记 | `-beta.1` / `-nightly.20261125` |

**裁决**：`+BUILD` 元数据**不参与**版本比较（SemVer 规定），仅作溯源信息。

### 2.2.2 发布通道

| 通道 | 版本形态 | 稳定性 | 目标用户 | 更新策略 |
|---|---|---|---|---|
| `stable` | `X.Y.Z` | 生产可用 | 全部 | 默认检查，需确认 |
| `beta` | `X.Y.Z-beta.N` | 功能完整，可能有缺陷 | 提前体验 | 需显式订阅 |
| `nightly` | `X.Y.Z-dev.YYYYMMDD` | 每日构建，不稳定 | 开发者 | 需显式订阅 |
| `pinned` | 任意精确版本 | — | 需要冻结的生产环境 | **不检查更新** |

**裁决**：通道是**订阅关系**，不是版本属性。同一版本号可以同时存在于 stable 和 beta（不同制品哈希）。

### 2.2.3 组件版本关系

AI Factory OS 不是单一程序，多个组件的版本必须分别管理：

```
┌─────────────────────────────────────────────────────┐
│  OS 版本（本期设计对象）                              │
│  ai-software-factory 1.4.0                          │
│  ├─ 兼容 schema_version: 1                          │
│  └─ 兼容 plugin_api: 1.x                            │
├─────────────────────────────────────────────────────┤
│  Factory Core（内嵌，与 OS 同版本）                   │
├─────────────────────────────────────────────────────┤
│  Plugin（独立版本，第三方可发布）                     │
│  mcp.filesystem@2.4.0    ← 有自己的 version         │
│  mcp.github@0.3.1                                   │
├─────────────────────────────────────────────────────┤
│  Agent / Skill（用户数据，版本由 manifest 声明）      │
├─────────────────────────────────────────────────────┤
│  Runtime（外部依赖，不随 OS 发布）                    │
│  Node v24.22.1 / Python 3.14 / npm 12.2.1           │
├─────────────────────────────────────────────────────┤
│  Provider / Model（用户配置，非代码版本）             │
│  deepseek-v4-pro / 费率 / 能力                       │
├─────────────────────────────────────────────────────┤
│  Schema（数据格式版本）                              │
│  factory.db schema_version=1                        │
│  artifacts contract_schema_version=1                │
└─────────────────────────────────────────────────────┘
```

**四类不同性质**：

| 类 | 随 OS 升级 | 独立升级 | 说明 |
|---|---|---|---|
| OS / Core | ✅ 同步 | ❌ | 本期主体 |
| Plugin | 可能 | ✅ 独立 | 走 Plugin Kernel 治理，不走 OS 升级 |
| Runtime | ❌ | ✅ 外部 | Doctor 只检查存在性和版本下限 |
| Schema | ✅ 随 OS 迁移 | ❌ | 迁移在 OS 升级内执行 |

## 2.3 版本兼容矩阵

### 2.3.1 矩阵定义

```yaml
# 描述 OS 版本 X 可以操作哪些其他版本的资源
compatibility:
  "1.4.0":
    schema:
      reads:  [1]           # 能读的历史 schema
      writes: 1             # 写出的 schema
      migrates_from: []     # 能自动迁移的来源（本期空，1 是起始版本）
    plugin_api:
      supports: "1.x"
    python:
      min: "3.12"
    node:
      min: "20.0.0"
```

### 2.3.2 兼容性判定规则

升级 `A → B` 时，逐项检查：

| 检查项 | 判定 | 失败后果 |
|---|---|---|
| `B.python.min <= 当前 Python` | 运行环境满足 | **BLOCKED** |
| `B.node.min <= 当前 Node` | 外部依赖满足 | **BLOCKED** |
| `B.schema.migrates_from` 包含 `A.schema` | 数据可迁移 | **BLOCKED**（需人工） |
| `A.plugin_api` 与 `B.plugin_api` 有交集 | 插件可继续用 | **WARN**（需确认插件兼容） |
| `B.release_version == B.source_version` | 制品一致 | **BLOCKED**（制品损坏） |
| 制品 SHA256 匹配 manifest | 供应链完整 | **BLOCKED** |

**fail-closed 原则**：任何 `BLOCKED` ⇒ 整个升级不可执行，**不允许"试试看"**。

## 2.4 Release Manifest

### 2.4.1 结构

```json
{
  "manifest_version": 1,
  "release_version": "1.4.0",
  "channel": "stable",
  "released_at": "2026-11-25T10:00:00Z",
  "git_commit": "955b238420c81bce46d36e9561f4c5e5e4957845",
  "source_version": "1.4.0",

  "artifacts": [
    {
      "name": "ai_software_factory-1.4.0-py3-none-any.whl",
      "kind": "wheel",
      "sha256": "a3f5...",
      "size": 482301,
      "python_requires": ">=3.12"
    }
  ],

  "compatibility": {
    "schema": { "reads": [1], "writes": 1, "migrates_from": [] },
    "plugin_api": { "supports": "1.x" },
    "python": { "min": "3.12" },
    "node": { "min": "20.0.0" }
  },

  "migrations": [],

  "signature": {
    "algorithm": "ed25519",
    "key_id": "factory-release-2026",
    "value": "base64:..."
  },

  "changelog_ref": "CHANGELOG.md#140---2026-11-25",
  "notes": "Foundation P0 收口；Release & Update 设计稿"
}
```

### 2.4.2 Release 与 Git commit 的关系

**裁决**：`git_commit` 是 Release 的**溯源信息**，不是发布标识。

理由：
- 同一 commit 可能构建多个 Release（不同通道、不同构建环境）
- Release 可以撤回，commit 不会消失
- 私有构建可能不对应公开 commit

**约束**：`git_commit` 字段必须记录，用于审计追溯；但**不参与**版本比较或兼容性判断。

### 2.4.3 供应链校验

| 层 | 手段 | 说明 |
|---|---|---|
| L1 完整性 | SHA256 of wheel | 防传输损坏 |
| L2 来源认证 | Manifest 签名（ed25519） | 防伪造 manifest |
| L3 元数据绑定 | Manifest 内含 artifact SHA256 | 防 manifest 与制品替换 |
| L4 可选 | Sigstore / cosign | 企业接入方案，本期不做 |

**fail-closed**：签名验证失败 ⇒ **拒绝升级**，不提供"忽略校验"开关。

### 2.4.4 发布与撤回

| 状态 | 含义 | 用户可见 | 可升级到 |
|---|---|---|---|
| `published` | 正常发布 | ✅ | ✅ |
| `deprecated` | 已废弃（有更好版本） | ✅ 标记 | ✅（附警告） |
| `yanked` | 已撤回（严重缺陷） | ⚠️ 警告 | ❌ 拒绝 |

**撤回 ≠ 删除**：制品永久保留，manifest 标记 `yanked`，已安装用户看到告警并建议升级。

---

# 第三部分：生命周期状态机

## 3.1 五个独立状态机（不得合并）

**核心裁决**：Update、Upgrade、Migration 是**三个独立领域**，各自有自己的状态机。
把它们塞进一个 `status` 字段是设计错误。

### 3.1.1 Update Check 状态机（只读，无副作用）

```
       ┌──────────┐
       │  IDLE    │
       └────┬─────┘
            │ check()
       ┌────▼─────────┐
       │  CHECKING    │
       └────┬─────────┘
       ┌────┴──────────────┬──────────────┐
       │                    │              │
┌──────▼──────┐   ┌─────────▼────┐  ┌────▼──────┐
│  UP_TO_DATE │   │ UPDATE_AVAIL │  │ CHECK_    │
│             │   │  ABLE        │  │ FAILED    │
└─────────────┘   └──────────────┘  └───────────┘
```

**只读保证**：检查更新**不得**创建目录、不得写文件、不得改配置。
（与 F-1 Doctor 的只读契约一致）

### 3.1.2 Upgrade 状态机（有副作用）

```
   ┌──────────┐
   │  IDLE    │
   └────┬─────┘
        │ plan()
   ┌────▼──────────┐
   │  PLANNING     │  ← 读 F-1 Doctor + 兼容性检查，只读
   └────┬──────────┘
        │
   ┌────▼──────────┐
   │ PLAN_READY    │  ← 生成 UpgradePlan，等待授权
   └────┬──────────┘
        │ approve(需 upgrade:execute 权限)
   ┌────▼──────────┐
   │  APPROVED     │
   └────┬──────────┘
        │ preflight()  ← 重新检查前置条件（防计划过期）
   ┌────▼──────────┐
   │  BACKING_UP   │  ← 备份配置 + 数据
   └────┬──────────┘
   ┌────▼──────────┐
   │  DOWNLOADING  │  ← 下载 + SHA256 + 签名校验
   └────┬──────────┘
   ┌────▼──────────┐
   │  INSTALLING   │  ← pip 安装到新目录（不覆盖运行中）
   └────┬──────────┘
   ┌────▼──────────┐
   │  MIGRATING    │  ← 调用 Migration 子状态机
   └────┬──────────┘
   ┌────▼──────────┐
   │  RESTARTING   │  ← 调用 F-4 Lifecycle stop → start
   └────┬──────────┘
   ┌────▼──────────┐
   │  VERIFYING    │  ← F-1 Doctor 复诊 + HTTP health
   └────┬──────────┘
    ┌───┴────┬─────────────┐
┌───▼────┐ ┌─▼──────────┐ ┌▼─────────────┐
│SUCCEED │ │VERIFY_     │ │UPGRADE_      │
│  ED    │ │ FAILED     │ │ FAILED       │
└────────┘ └─┬──────────┘ └┬─────────────┘
             │             │
             └──────┬──────┘
              ┌─────▼────────┐
              │  ROLLING_BACK│
              └─────┬────────┘
          ┌─────────┴─────────┐
    ┌─────▼──────┐    ┌───────▼────────┐
    │ROLLED_BACK │    │ROLLBACK_FAILED │
    │            │    │ ← 需人工介入    │
    └────────────┘    └────────────────┘
```

**关键裁决**：

- `PLAN_READY` **不等于**可以执行 —— 必须显式 `approve`
- `VERIFYING` 失败**自动**触发回滚（不询问，因为系统可能已损坏）
- `ROLLBACK_FAILED` 是**终止态**，必须人工介入，系统进入"已知损坏"状态

### 3.1.3 Migration 状态机（从属但独立记录）

```
  ┌──────────┐
  │  NONE    │
  └────┬─────┘
       │ plan_migrations(from_schema, to_schema)
  ┌────▼──────────┐
  │  PLANNED      │  ← 列出 M1 → M2 → M3，有序
  └────┬──────────┘
       │
  ┌────▼──────────┐
  │  APPLYING     │
  │  (M1 done)    │  ← 每个迁移独立提交
  │  (M2 done)    │
  └────┬──────────┘
   ┌───┴────────┬──────────────┐
┌──▼─────┐ ┌────▼──────┐ ┌─────▼────────┐
│DONE    │ │PARTIAL    │ │FAILED        │
│        │ │  ← 部分完成│ │ ← 需回滚     │
└────────┘ └───────────┘ └──────────────┘
```

**幂等性要求**：每个 Migration 必须可重复执行（检测已应用则跳过）。

## 3.2 升级锁

### 3.2.1 问题

两个进程同时升级同一 Root ⇒ 数据损坏。

### 3.2.2 设计

**锁文件**：`<root>/ops/upgrade/upgrade.lock`

```json
{
  "lock_id": "upl-7f3a...",
  "pid": 12345,
  "starttime": "60379914",
  "root": "/home/user/.factory",
  "plan_id": "upg-9b2c...",
  "acquired_at": "2026-11-25T10:00:00Z",
  "expires_at": "2026-11-25T11:00:00Z"
}
```

**与 F-4 一致的身份校验**：`(pid, starttime, root)` 三元组，不以 PID 单独判断。

**获取失败**：
- 锁存在且身份有效 ⇒ `UPGRADE_LOCKED`，拒绝
- 锁存在但进程已死 ⇒ 清理残留锁，继续（**记录审计**）
- 锁存在但 starttime 不符（PID 重用）⇒ 视为残留，清理

### 3.2.3 锁的作用域

- **按 Root 隔离**：Root A 的升级不影响 Root B
- **不跨 Root 全局锁**：多 Root 可并行升级

---

# 第四部分：服务与 CLI/API 契约

## 4.1 服务分层

```
┌──────────────────────────────────────────────────────────┐
│  CLI (apps/cli/main.py)        API (apps/api/main.py)    │
│  仅做参数解析 + 输出格式化      仅做 HTTP 映射 + 权限      │
└───────────────────────┬──────────────────────────────────┘
                        │ 调用同一套 Service
┌───────────────────────▼──────────────────────────────────┐
│  Foundation Services（本期新增 4 个）                      │
│  ├─ release.py       ReleaseService      制品与 manifest  │
│  ├─ discovery.py     UpdateDiscovery     检查更新（只读） │
│  ├─ upgrade.py       UpgradeService      升级编排         │
│  └─ migration.py     MigrationService    数据迁移         │
└───────────────────────┬──────────────────────────────────┘
                        │ 复用（不重建）
┌───────────────────────▼──────────────────────────────────┐
│  Foundation P0（已验收）                                   │
│  diagnose.py (F-1)  repair.py (F-2)                       │
│  uninstall.py (F-3) lifecycle.py (F-4)                    │
└───────────────────────┬──────────────────────────────────┘
                        │
┌───────────────────────▼──────────────────────────────────┐
│  Governance: AuditStore / Approval / Authorization        │
└──────────────────────────────────────────────────────────┘
```

## 4.2 四个服务的职责（严格不重叠）

| 服务 | 职责 | 副作用 | 可单独调用 |
|---|---|---|---|
| `ReleaseService` | 读取/校验 Release Manifest、制品 sha256、签名验证 | **无** | ✅ |
| `UpdateDiscovery` | 检查有无新版本、算版本差异、兼容性预检 | **无** | ✅ |
| `UpgradeService` | 编排升级全流程，调用 Migration + Lifecycle | **有** | ✅ |
| `MigrationService` | 数据/配置 schema 迁移 | **有** | ✅（独立执行迁移） |

**裁决**：`UpgradeService` **不实现**迁移逻辑，只编排；`MigrationService` **不知道**升级这件事，只管 schema 版本。

## 4.3 核心契约

### 4.3.1 ReleaseService

```python
class ReleaseService:
    def __init__(self, root: Path, *, source: ReleaseSource | None = None): ...

    def fetch_manifest(self, version: str) -> ReleaseManifest:
        """获取指定版本的 manifest。只读（本地缓存或远端）。"""

    def verify_artifact(self, manifest: ReleaseManifest) -> VerificationResult:
        """校验制品 SHA256 + 签名。fail-closed。"""

    def list_channels(self) -> list[Channel]:
        """列出可用通道及其最新版本。"""

    def check_deprecated(self, version: str) -> DeprecationStatus:
        """检查版本是否已 deprecated / yanked。"""
```

### 4.3.2 UpdateDiscovery

```python
class UpdateDiscovery:
    def check(self, *, channel: Channel = "stable") -> UpdateCheckResult:
        """检查更新。**只读**：不建目录、不写文件、不改配置。

        Returns:
            UpdateCheckResult(
                status=UP_TO_DATE | UPDATE_AVAILABLE | CHECK_FAILED,
                current_version="1.4.0",
                latest_version="1.5.0",
                channel="stable",
                differences=VersionDiff(...),
                compatibility=CompatibilityReport(...),
                checked_at=...,
                source="remote|local|cache",
            )
        """
```

**只读性自证**（与 F-1 的 F1-04-03 同一手法）：检查前后对 `<root>` 做文件快照，不一致则报错。

### 4.3.3 UpgradeService

```python
class UpgradeService:
    def plan(self, target_version: str, *, channel: Channel = "stable") -> UpgradePlan:
        """生成升级计划。只读。"""

    def execute(self, plan_id: str, *, confirm: bool = False) -> UpgradeResult:
        """执行升级。必须显式 confirm=True。

        前置条件（任一不满足 ⇒ PLAN_REJECTED）：
          · plan 存在且未过期
          · confirm=True（无 --force 绕过）
          · 升级锁获取成功
          · preflight 重新检查通过（环境未变）
          · 目标版本制品校验通过
        """

    def status(self, upgrade_id: str) -> UpgradeStatus:
        """查询升级进度。只读。"""

    def rollback(self, upgrade_id: str, *, confirm: bool = False) -> RollbackResult:
        """回滚到升级前快照。"""
```

### 4.3.4 MigrationService

```python
class MigrationService:
    def current_schema(self) -> SchemaVersion: ...
    def target_schema(self, for_version: str) -> SchemaVersion: ...
    def plan(self, from_schema: int, to_schema: int) -> list[Migration]: ...
    def apply(self, migrations: list[Migration]) -> MigrationResult:
        """按序应用，每个独立提交，幂等。"""
    def rollback(self, applied: list[Migration]) -> MigrationResult:
        """仅在迁移声明可逆时可用。"""
```

## 4.4 CLI 契约

### 4.4.1 命令清单

```bash
# ---- 版本与检查（只读）----
factory version                      # 当前版本 + 版本来源
factory version --format json        # 机器可读
factory update check                 # 检查更新（只读）
factory update check --channel beta  # 指定通道
factory update check --json          # 机器可读
factory update status                # 通道订阅状态

# ---- 升级（需授权）----
factory upgrade plan                 # 生成计划（只读）
factory upgrade plan --to 1.5.0      # 指定目标
factory upgrade status <upgrade_id>  # 查询进度
factory upgrade execute <plan_id> --confirm   # 执行
factory upgrade rollback <upgrade_id> --confirm  # 回滚

# ---- 迁移（独立入口）----
factory migrate status               # 当前 schema 版本
factory migrate plan --to 2           # 生成迁移计划
factory migrate apply <plan_id> --confirm     # 执行
```

### 4.4.2 退出码约定（与 F-1/F-2 一致）

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 一般错误 |
| 10 | 检查完成但有可用更新（`update check`） |
| 11 | 需要人工介入（迁移不可自动） |
| 12 | 被拒绝（权限/前置条件/锁） |

### 4.4.3 命令域登记

必须在 **两张表** 都登记（参照 F-2 踩过的坑）：

```python
# apps/cli/registry.py
platform: 增加 ("version", "update", "upgrade", "migrate")
API_CLI:  增加 ("update", "upgrade", "migrate")
```

## 4.5 API 契约

### 4.5.1 路由

```
GET  /api/foundation/version                     # service:read
GET  /api/foundation/update/check                # update:read
GET  /api/foundation/update/status               # update:read

GET  /api/foundation/upgrade/plan                # upgrade:read
POST /api/foundation/upgrade/plan                # upgrade:read（生成计划无副作用）
POST /api/foundation/upgrade/execute             # upgrade:execute
GET  /api/foundation/upgrade/status/{id}         # upgrade:read
POST /api/foundation/upgrade/rollback            # upgrade:execute

GET  /api/foundation/migrate/status              # migration:read
POST /api/foundation/migrate/plan                # migration:read
POST /api/foundation/migrate/apply               # migration:execute
```

### 4.5.2 权限常量（需在 `security.py` 增加）

```python
UPDATE_READ_PERMISSION     = "update:read"
UPGRADE_READ_PERMISSION    = "upgrade:read"
UPGRADE_EXECUTE_PERMISSION = "upgrade:execute"
MIGRATION_READ_PERMISSION  = "migration:read"
MIGRATION_EXECUTE_PERMISSION = "migration:execute"
```

**裁决**：`api:write` **不自动获得**任何升级权限。
参照 F-2/F-3 的 `repair:*` / `uninstall:*` 模式，独立 scope。

### 4.5.3 授权规则登记

`authorization_rule()` 需增加：

```python
if value.startswith("/api/foundation/upgrade"):
    if verb == "POST" and value.endswith(("/execute", "/rollback")):
        return UPGRADE_EXECUTE_PERMISSION, "upgrade.execute", True  # high_risk
    return UPGRADE_READ_PERMISSION, "upgrade.read", False
# ... migration 同理
```

`high_risk=True` ⇒ 审计必记录，且不可被宽松策略降级。

## 4.6 与现有服务的协作

| 环节 | 调用 | 说明 |
|---|---|---|
| 升级前诊断 | `Doctor(root).run()` | 确认当前环境健康 |
| 权限/审计 | `AuditStore` / `authorization_rule` | 复用 |
| 文件归属判定 | `detect_installation()` | 确认要升级的是哪个 venv |
| 服务重启 | `LifecycleService.stop/start` | 不自己管进程 |
| 升级后诊断 | `Doctor(root).run()` | 复诊，失败则回滚 |
| 升级后修复 | `RepairService` | 若复诊有小问题可自动修复 |

**裁决**：`UpgradeService` **不直接**操作进程、不直接判定文件归属、不直接执行 SQL 迁移。
全部通过现有服务。

---

# 第五部分：安全与权限模型

## 5.1 权限矩阵

| 操作 | 权限 | high_risk | 需要审批 | 审计事件 |
|---|---|---|---|---|
| `version` | `api:read` | ❌ | ❌ | 不记录 |
| `update check` | `update:read` | ❌ | ❌ | `UPDATE_CHECKED` |
| `update status` | `update:read` | ❌ | ❌ | 不记录 |
| `upgrade plan` | `upgrade:read` | ❌ | ❌ | `UPGRADE_PLANNED` |
| `upgrade execute` | `upgrade:execute` | ✅ | ✅ | `UPGRADE_STARTED` |
| `upgrade rollback` | `upgrade:execute` | ✅ | ✅ | `UPGRADE_ROLLBACK_STARTED` |
| `migrate plan` | `migration:read` | ❌ | ❌ | `MIGRATION_PLANNED` |
| `migrate apply` | `migration:execute` | ✅ | ✅ | `MIGRATION_STARTED` |

## 5.2 审批要求

**裁决**：破坏性操作（`upgrade execute`、`migrate apply`）必须复合确认：

1. **权限**：`upgrade:execute`
2. **显式确认**：`--confirm`（CLI）/ `confirm=true`（API）
3. **审批单**：高风险迁移（声明 `irreversible=true`）额外需要 `ApprovalStore` 的 `APPROVED` 状态

复用 `contracts/governance.GateState`（`pending` / `approved` / `rejected`），
**不新建审批机制**。

## 5.3 审计事件（需注册到 `EVENT_TYPES`）

**关键约束**（来自既有教训）：新增审计事件必须同步登记，否则 `AuditEvent.create()` 抛 `ValueError`。

```python
RELEASE_FETCHED          = "RELEASE_FETCHED"
RELEASE_VERIFIED         = "RELEASE_VERIFIED"
RELEASE_VERIFICATION_FAILED = "RELEASE_VERIFICATION_FAILED"

UPDATE_CHECKED           = "UPDATE_CHECKED"
UPDATE_CHECK_FAILED      = "UPDATE_CHECK_FAILED"

UPGRADE_PLANNED          = "UPGRADE_PLANNED"
UPGRADE_STARTED          = "UPGRADE_STARTED"
UPGRADE_STEP_COMPLETED   = "UPGRADE_STEP_COMPLETED"
UPGRADE_SUCCEEDED        = "UPGRADE_SUCCEEDED"
UPGRADE_FAILED           = "UPGRADE_FAILED"
UPGRADE_ROLLBACK_STARTED = "UPGRADE_ROLLBACK_STARTED"
UPGRADE_ROLLED_BACK      = "UPGRADE_ROLLED_BACK"
UPGRADE_ROLLBACK_FAILED  = "UPGRADE_ROLLBACK_FAILED"

MIGRATION_PLANNED        = "MIGRATION_PLANNED"
MIGRATION_STARTED        = "MIGRATION_STARTED"
MIGRATION_APPLIED        = "MIGRATION_APPLIED"
MIGRATION_FAILED         = "MIGRATION_FAILED"
MIGRATION_ROLLED_BACK    = "MIGRATION_ROLLED_BACK"
```

**共 19 个新事件类型**，必须加入 `EVENT_TYPES` 元组。

## 5.4 审计上下文要求（复用 RC-03 的教训）

`actor` 必须真实：

| 入口 | actor_type | actor_id | actor_asserted |
|---|---|---|---|
| CLI 手动升级 | `user` | `getpass.getuser()` | False |
| API 升级 | `user` | Principal ID | False |
| 系统自动检查 | `system` | `update_scheduler` | **True**（仅 system） |
| 后台迁移 | `system` | `migration_worker` | True |

**禁止**：内部调用伪造用户身份（RC-03 已立法）。

## 5.5 不静默覆盖运行中的系统

**强制检查**（`preflight` 阶段）：

```
若 LifecycleService.status() == RUNNING:
    ⇒ 升级策略必须显式选择：
        a) 停止服务 → 升级 → 重启（推荐，需 --restart 授权）
        b) 拒绝升级（默认）
    不得静默继续安装覆盖正在运行的文件
```

`pip install` 覆盖运行中进程的文件会导致进程行为异常（已加载模块 vs 磁盘文件不一致）。

---

# 第六部分：兼容性模型

## 6.1 三层兼容

| 层 | 内容 | 破坏后果 |
|---|---|---|
| **数据兼容** | `factory.db` schema、JSON 配置文件结构 | 数据丢失/无法读取 |
| **契约兼容** | CLI 命令、API 路由、退出码、JSON 输出结构 | 脚本/集成中断 |
| **生态兼容** | Plugin API、Agent/Skill manifest、Runtime 接口 | 第三方插件失效 |

## 6.2 升级兼容性检查清单

`UpgradePlan.compatibility` 必须包含：

```python
@dataclass
class CompatibilityReport:
    # 运行环境
    python_ok: bool
    python_required: str
    python_actual: str
    node_ok: bool

    # 数据
    schema_compatible: bool
    schema_current: int
    schema_target: int
    migrations_required: list[str]
    irreversible_migrations: list[str]     # ← 需审批

    # 契约
    cli_breaking_changes: list[str]
    api_breaking_changes: list[str]

    # 生态
    plugin_api_compatible: bool
    incompatible_plugins: list[str]        # ← 列出会被破坏的插件

    # 综合
    verdict: str        # COMPATIBLE | WARN | BLOCKED
    blockers: list[str]
```

## 6.3 多版本共存的现实约束

**裁决**：本期**不支持**同一 Root 多版本共存。

理由：
- 单进程部署模型（`--workers 1`）
- `~/.factory` 是单份数据，无法被两个 schema 版本同时写

**但支持**：同一机器**多 Root** 各自不同版本（Root 隔离已由 F-4 保证）。

## 6.4 旧项目/旧业务系统的兼容

| 场景 | 处理 |
|---|---|
| 旧 schema 数据 | 通过 `migrates_from` 声明；不在范围内 ⇒ `BLOCKED`，需人工迁移脚本 |
| 旧配置字段缺失 | 迁移时补默认值，**保留**未知字段（前向兼容，参照 `AuditEvent.from_dict` 的做法） |
| 旧插件 manifest | Plugin Kernel 的 `_load_strict` 负责；不兼容 ⇒ 拒绝加载并报告，不静默跳过 |

---

# 第七部分：失败恢复机制

## 7.1 升级前备份

### 7.1.1 备份范围（分级）

| 级别 | 内容 | 方式 | 恢复优先级 |
|---|---|---|---|
| **L1 必须** | `providers.json` / `models.json` / `.env` | 文件复制 | P0 |
| **L1 必须** | `factory.db` | SQLite `.backup` API（非 cp，防 WAL 不一致） | P0 |
| **L2 推荐** | `org/` / `projects/` / `tasks/` | tar归档 | P1 |
| **L3 可选** | `conversations/` / `events/` | tar归档（大） | P2 |
| **不备份** | `ops/` / 缓存 / 临时 | — | — |

### 7.1.2 备份位置

```
<root>/ops/upgrade/backups/<upgrade_id>/
  ├── manifest.json          # 备份清单 + 校验和
  ├── config/
  │   ├── providers.json
  │   ├── models.json
  │   └── .env
  ├── data/
  │   └── factory.db
  └── userdata.tar.zst       # L2/L3（可选）
```

**不覆盖历史备份**：每次升级新目录，按 `upgrade_id` 隔离。

### 7.1.3 备份失败 ⇒ 拒绝升级

不是警告，是硬停止。无备份不升级。

## 7.2 安装策略：不覆盖运行中的系统

**两端点策略**：

```
1. pip install --target <root>/ops/upgrade/staging/<upgrade_id>/
2. 校验 staging 内容完整（import 测试 + 文件数）
3. F-4 Lifecycle: stop 服务
4. 原子切换：rename staging → 正式位置（或更新 symlink）
5. F-4 Lifecycle: start 服务
6. F-1 Doctor 复诊
```

**为什么不用 `pip install --upgrade` 原地升级**：
- 无法保证原子性
- 失败时已破坏原安装
- 运行中进程会读到不一致的文件

## 7.3 崩溃恢复

### 7.3.1 升级中断的检测

`<root>/ops/upgrade/state.json` 记录：

```json
{
  "upgrade_id": "upg-9b2c...",
  "status": "INSTALLING",
  "started_at": "...",
  "last_completed_step": "BACKING_UP",
  "backup_path": "ops/upgrade/backups/upg-9b2c...",
  "pid": 12345,
  "starttime": "60379914"
}
```

**启动时检测**（因为 `FactoryContext` 初始化时）：

```
若 state.json 存在 且 status 不是 {SUCCEEDED, ROLLED_BACK, FAILED}:
    ⇒ 上次升级异常中断
    ⇒ Doctor 报 CRITICAL: UPGRADE_INTERRUPTED
    ⇒ 提示用户执行 factory upgrade rollback <upgrade_id>
```

**不自动回滚**（因为无法确定中断点），但**明确报告**并给出恢复命令。

### 7.3.2 恢复证据

每次升级/回滚产出：

```json
{
  "upgrade_id": "upg-9b2c...",
  "from_version": "1.4.0",
  "to_version": "1.5.0",
  "result": "ROLLED_BACK",
  "steps": [
    {"step": "BACKING_UP", "status": "OK", "duration_ms": 120},
    {"step": "INSTALLING", "status": "FAILED", "error": "..."},
    {"step": "ROLLBACK", "status": "OK"}
  ],
  "evidence": {
    "doctor_before": {...},
    "doctor_after": {...},
    "backup_manifest_sha256": "...",
    "artifacts": [...]
  },
  "audit_trace_ids": ["...", "..."]
}
```

存入 `<root>/ops/upgrade/history/<upgrade_id>.json`。

## 7.4 回滚分级

| 级别 | 场景 | 操作 |
|---|---|---|
| **软件回滚** | 新版本装好但验证失败 | 切回旧 venv + 恢复配置 |
| **数据回滚** | 迁移破坏数据 | 从备份恢复 db（**数据可能丢失迁移期间的写入**） |
| **配置回滚** | 配置迁移失败 | 恢复备份的配置文件 |
| **插件回滚** | 插件不兼容 | 不自动处理，报告不兼容列表 |

**裁决**：数据回滚是**有损**的。必须明确告知用户"升级期间的写入将丢失"。

---

# 第八部分：分阶段实施计划

## 8.1 阶段划分

```
P1-1  Version & Release Foundation     （基础，无副作用）
  ↓
P1-2  Update Discovery                 （只读能力）
  ↓
P1-3  Migration Framework              （数据层，可独立验证）
  ↓
P1-4  Upgrade Orchestration            （编排，依赖前三者）
  ↓
P1-5  Rollback & Recovery              （兜底）
  ↓
P1-6  Supply Chain Hardening           （签名/私有源，企业向）
```

## 8.2 各阶段详情

### P1-1 Version & Release Foundation

| 项 | 内容 |
|---|---|
| 交付 | `release.py`（ReleaseService）、`VersionInfo` / `ReleaseManifest` 契约、`factory version --json` |
| 不交付 | 不检查更新、不升级、不迁移 |
| 风险 | 低（纯读） |

### P1-2 Update Discovery

| 项 | 内容 |
|---|---|
| 交付 | `discovery.py`、`factory update check`、兼容性预检、只读性自证 |
| 依赖 | P1-1 |
| 风险 | 低（只读），但需处理网络失败/离线 |

### P1-3 Migration Framework

| 项 | 内容 |
|---|---|
| 交付 | `migration.py`、Migration Registry、`factory migrate *`、schemaversion 登记 |
| 依赖 | 无（可独立于升级验证） |
| 风险 | **中高**（写数据） |

### P1-4 Upgrade Orchestration

| 项 | 内容 |
|---|---|
| 交付 | `upgrade.py`、`factory upgrade *`、升级锁、备份、两端点安装、F-4 重启、F-1 复诊 |
| 依赖 | P1-1, P1-2, P1-3 |
| 风险 | **高**（全链路副作用） |

### P1-5 Rollback & Recovery

| 项 | 内容 |
|---|---|
| 交付 | 回滚实现、崩溃恢复检测、恢复证据 |
| 依赖 | P1-4 |
| 风险 | **高** |

### P1-6 Supply Chain Hardening

| 项 | 内容 |
|---|---|
| 交付 | 签名验证、私有发布源、撤回机制 |
| 依赖 | P1-1 |
| 风险 | 中 |

---

# 第九部分：每阶段可验证的验收标准

## P1-1 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | `factory version --json` 输出的 `source_version` == `pyproject.toml` 版本 | 断言相等 |
| 2 | 版本来源唯一，无第二处硬编码 | `grep` 全仓库无 `VERSION="X.Y.Z"` |
| 3 | Manifest 解析失败 ⇒ 明确错误，不返回部分数据 | 注入损坏 JSON |
| 4 | `release_version != source_version` ⇒ 拒绝加载 | 构造不一致 manifest |
| 5 | 只读：读取 manifest 不改 `<root>` 任何文件 | 前后快照比对 |

## P1-2 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | `update check` **零写盘** | 前后快照全等（同 F1-04-03） |
| 2 | 无网络 ⇒ `CHECK_FAILED`，不抛异常 | 断网/假源 |
| 3 | 有新版 ⇒ 退出码 10 | 构造 1.5.0 manifest |
| 4 | 无新版 ⇒ 退出码 0 + `UP_TO_DATE` | 同版本 manifest |
| 5 | 兼容性 `BLOCKED` ⇒ 计划被拒，不生成可执行计划 | 构造 schema 不兼容 |
| 6 | 通道订阅生效：`--channel beta` 只看到 beta | 构造多通道 |

## P1-3 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | 迁移幂等：重复执行不重复应用 | 连跑两次，第二次数 0 |
| 2 | 迁移失败 ⇒ 已应用的不回滚，报告 `PARTIAL` + 列表 | 注入失败步骤 |
| 3 | 不可逆迁移必须显式审批 | 未审批 ⇒ 拒绝 |
| 4 | 用户数据 SHA 在**无迁移**路径下保持不变 | 前后快照 |
| 5 | schema 版本写入正确 | 读 db meta |
| 6 | 只读命令 `migrate status` 不建目录 | 快照 |

## P1-4 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | 真实隔离环境完整升级：1.4.0 → 1.5.0 全流程成功 | 真实 pip + 真实进程 |
| 2 | `confirm=False` ⇒ `PLAN_REJECTED` | API/CLI 双路径 |
| 3 | 权限不足 ⇒ 403（`api:write` 不能升级） | 真实 HTTP |
| 4 | 升级锁：并发升级第二个被拒 | 两进程同时 plan/execute |
| 5 | 服务运行中默认拒绝升级 | 先 start 再 upgrade |
| 6 | 备份失败 ⇒ 不继续 | 构造只读备份目录 |
| 7 | 制品 SHA256 不符 ⇒ 拒绝安装 | 篡改 wheel |
| 8 | 升级后 Doctor 复诊通过 | 真实复诊 |
| 9 | Root A 升级不影响 Root B | 双 Root 隔离 |
| 10 | 升级失败 ⇒ 自动回滚到升级前状态 | 注入安装失败 |

## P1-5 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | 验证失败 ⇒ 自动回滚，服务恢复可用 | 注入 health 失败 |
| 2 | 回滚后版本与升级前一致 | 断言 installed_version |
| 3 | 崩溃恢复：升级中 SIGKILL ⇒ 重启后 Doctor 报 `UPGRADE_INTERRUPTED` | 真实 kill |
| 4 | 回滚失败 ⇒ `ROLLBACK_FAILED`，不伪装成功 | 构造不可恢复 |
| 5 | 恢复证据完整（含 doctor_before/after、trace_ids） | 检查 history json |
| 6 | 数据回滚明确告知有损 | 输出含警告 |

## P1-6 验收

| # | 标准 | 验证方法 |
|---|---|---|
| 1 | 签名错误 ⇒ 拒绝升级 | 篡改签名 |
| 2 | 无签名 ⇒ 按配置策略处理（默认拒绝） | 去掉签名 |
| 3 | `yanked` 版本 ⇒ 拒绝升级到该版本 | 构造 yanked |
| 4 | 私有源可用 | 本地 file:// 源 |

---

# 第十部分：明确不在本期范围的事项

| # | 排除项 | 理由 | 可能归属 |
|---|---|---|---|
| 1 | 无需人工确认的全自动升级 | 违反核心原则 | 永不实现（除非明确产品决策） |
| 2 | 增量/差分分发 | 首期优先正确性 | 后续优化 |
| 3 | 多节点集群滚动升级 | 单进程部署模型限制 | Foundation P2+ |
| 4 | 零停机在线 schema 迁移 | 同上 | Foundation P2+ |
| 5 | 降级到任意历史版本 | 仅支持回到升级前快照 | 不计划 |
| 6 | 插件市场自动审核/上架 | 属 Plugin Ecosystem | Plugin 域 |
| 7 | 二进制制品分发 | 当前纯 Python | 视产品演进 |
| 8 | Sigstore/cosign 集成 | 企业定制项 | P1-6 可选 |
| 9 | 跨 Root 统一升级编排 | Root 隔离是设计基础 | 不计划 |
| 10 | Schema 自动降级（downgrade migration） | 破坏性，需人工 | 不计划 |
| 11 | 升级过程中的实时进度推送（WebSocket） | 首期用轮询 | 后续 |
| 12 | LLM 参与的升级决策 | 违反"LLM 不负责确定性控制" | 永不实现 |

---

# 第十一部分：关键裁决汇总

| # | 裁决 | 理由 |
|---|---|---|
| 1 | **五种版本严格分离**（commit/source/release/installed/schema） | 混用是升级事故主因；已在 F-5 和当前 HEAD 真实暴露 |
| 2 | **Update / Upgrade / Migration 三个独立领域** | 各自状态机、各自权限、各自审计；合并是设计错误 |
| 3 | **检查更新必须零写盘** | 与 F-1 Doctor 只读契约一致 |
| 4 | **升级必须两端点安装，不覆盖运行中系统** | 保证原子性和可回滚 |
| 5 | **验证失败自动回滚，不询问** | 系统可能已损坏，犹豫会扩大损伤 |
| 6 | **回滚失败是终止态，需人工** | 不伪装成功（RC-03 教训） |
| 7 | **备份失败 ⇒ 拒绝升级**（非警告） | 无备份不升级 |
| 8 | **升级锁按 Root 隔离，用三元组身份校验** | 复用 F-4 已验收的 `verify_identity` 思路 |
| 9 | **`api:write` 不自动获得升级权限** | 复用 F-2/F-3 的独立 scope 模式 |
| 10 | **复用 F-1/F-2/F-3/F-4，不新建第二套核心** | 避免架构分裂 |
| 11 | **19 个新审计事件必须注册到 EVENT_TYPES** | 否则 `AuditEvent.create()` 抛 ValueError（已有教训） |
| 12 | **不支持同 Root 多版本共存** | 单进程 + 单份数据的现实约束 |
| 13 | **数据回滚明确告知有损** | 不隐瞒数据丢失 |
| 14 | **本期不实现自动执行升级** | 核心产品原则 |

---

# 第十二部分：待解决问题

| # | 问题 | 影响 | 需要谁决定 |
|---|---|---|---|
| 1 | 发布源如何分发？GitHub Releases / 自建 / 私有 registry？ | 决定 P1-1 的 `ReleaseSource` 实现 | 产品 |
| 2 | 签名密钥如何管理？谁持有？ | 决定 P1-6 是否可行 | 运维/安全 |
| 3 | 当前 `~/factory-venv` 是 11-22 旧轮子，升级体系能否顺带解决历史遗留安装？ | 影响首次升级体验 | 产品 |
| 4 | `schema_version` 目前散落在多处（`history_search._SCHEMA_VERSION=3`、`artifact_contract.CONTRACT_SCHEMA_VERSION=1`），是否需要统一到单一 Root 级版本？ | 影响 P1-3 设计复杂度 | 架构 |
| 5 | 升级期间的用户数据写入如何处理（锁 / 队列 / 直接丢弃）？ | 影响数据安全性 | 架构 |
| 6 | 是否需要"预演升级"（dry-run 完整走一遍但不落盘）？ | 影响用户体验与实现量 | 产品 |
| 7 | 多 Company 场景下，升级是全局还是按 Company？ | 影响 Root 与 Company 的关系模型 | 产品 |
| 8 | Plugin 升级是否纳入本期？还是完全交给 Plugin Kernel？ | 影响批次边界 | 架构 |

---

# 附录 A：与现有代码的对齐检查

| 设计依赖 | 现有实现 | 状态 |
|---|---|---|
| 版本事实源 | `pyproject.toml [project].version` | ✅ F-5 已统一 |
| 安装身份识别 | `uninstall.detect_installation()` | ✅ F-3 |
| 进程身份校验 | `lifecycle.verify_identity()` 四元组 | ✅ F-4 |
| 服务启停 | `LifecycleService.start/stop/restart` | ✅ F-4 |
| 诊断 | `Doctor(root).run()` 21 项 | ✅ F-1 |
| 修复 | `RepairService` | ✅ F-2 |
| 权限 | `security.authorization_rule()` | ✅ 已扩至 5 域 |
| 审计 | `AuditStore` + `EVENT_TYPES` | ✅ RC-03 已贯通 actor/trace |
| 审批 | `contracts/governance.GateState` | ✅ |
| Root 子目录约定 | `context._SUBDIRS` | ✅ |
| CLI 命令域登记 | `registry.py` 两张表 | ✅ F-2 已踩坑并修复 |

**结论**：所有依赖项现有实现完整，本期设计**不引入架构冲突**。

---

# 附录 B：状态词汇表（避免语义混乱）

| 词 | 含义 | 不表示 |
|---|---|---|
| `Update` | 「有新版本可用」这个事实 | 不表示要升级 |
| `Upgrade` | 把软件从 A 换到 B 的动作 | 不表示数据变了 |
| `Migration` | 把数据从 schema X 改成 schema Y | 不表示软件变了 |
| `Rollback` | 回到升级前状态 | 不表示修复了问题 |
| `Release` | 一个可安装的制品 + manifest | 不是一个 Git tag |
| `Channel` | 版本订阅通道 | 不是版本属性 |
