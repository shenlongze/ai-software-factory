# AI Factory OS — T2-A Plugin Kernel 只读安全与专项测试

> 日期：2026-11-22 · 版本 v1.4.0
> 范围：P-078（缺专项测试）+ P-079（只读命令写盘）+ 本轮新发现 P-080（审计从未写入）
> 不在本轮：P-077（动态 Manifest 治理 → T2-B）、P-076（build/test 命令生成）

---

## 1. 执行前保护状态

| 项 | 值 |
|---|---|
| 仓库 | `/home/shenl/projects/AI_factory_OS/ai-software-factory` |
| Git HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| modified | 266 |
| untracked | 46 |
| 合计 | 312 |
| stash | 0 |
| 版本 | 1.4.0 |
| 生产 root | `~/.factory` |
| 生产 `ops/` | **不存在**（T1 已恢复） |

**未执行**：git reset / clean / stash / checkout / restore / commit / push；未改生产配置与生产数据。

---

## 2. 原有代码调用链

### 2.1 Kernel 函数逐项（`infrastructure/plugins/kernel.py`，369 行 → 现 420 行）

| # | 函数 | 职责 | 读 | 改内存 | **写文件** | **写审计** | 依赖 bootstrap | 异常行为 |
|---|---|---|---|---|---|---|---|---|
| 1 | `bootstrap()` | 内置插件落盘 | ✅ | ✅ | ✅ **无条件 `_save`** | ❌ | — | 无 |
| 2 | `list_plugins()` | 列插件 | ✅ | — | ✅ **经 bootstrap** | ❌ | ✅ | 无 |
| 3 | `scan_manifests()` | 扫投放目录并注册 | ✅ | — | ✅ 经 register | ✅ | — | 坏清单收进 errors |
| 4 | `register_plugin()` | 注册 | ✅ | — | ✅ | ✅ | ✅ | `ValueError`（重复/未知 type） |
| 5 | `unregister_plugin()` | 注销 | ✅ | — | ✅ | ✅ | ❌ | `ValueError`（不存在/启用中） |
| 6 | `resolve_plugin()` | 按能力解析 | ✅ | — | ✅ **经 bootstrap** | ❌ | ✅ | 返回 `resolved=False` |
| 7 | `plugin_status()` | 生命周期迁移 | ✅ | — | ✅ | ✅ | ✅ | `ValueError`（非法/未知） |
| 8 | `plugin_health()` | 健康检查 | ✅ | — | ✅ **经 get→bootstrap** | ❌ | ✅（间接） | `ValueError` |
| 9 | `execute_plugin()` | 真实执行 | ✅ | — | ❌ | ✅ | ✅（间接） | `PermissionError` / `ValueError` |
| 10 | `_next_state()` | 状态机 | — | — | ❌ | ❌ | ❌ | `ValueError` |
| 11 | `_audit()` | 写审计 | — | — | ✅ | ✅ | ❌ | ⚠ **`except: pass` 全吞** |
| 12 | `register_executor()` | 注册执行器 | — | ✅ 全局 dict | ❌ | ❌ | ❌ | 无 |

### 2.2 CLI 调用链（`apps/cli/main.py:2691 _dispatch_plugin`）

```
list    → scan_manifests() + list_plugins()      ← 两个都写盘
status  → scan_manifests() + get_plugin()        ← 两个都写盘
health  → plugin_health() → get_plugin()         ← 写盘
resolve → resolve_plugin()                       ← 写盘
enable  → plugin_status()                        ← 写盘（预期）
disable → plugin_status()                        ← 写盘（预期）
inspect → get_plugin()                           ← 写盘
```

---

## 3. 副作用矩阵（修复前实测）

隔离 root `/tmp/factory-t2a-1795332755`，空目录起始：

| 命令 | 预期语义 | 实际写盘 | 实际审计 | 符合预期 |
|---|---|---|---|---|
| `list` | 只读 | **✅ 创建 ops/plugins/plugins.json** | ❌ | **✗ 违规** |
| `status` | 只读 | **✅ 改写 plugins.json（mtime 变）** | ❌ | **✗ 违规** |
| `health` | 只读 | **✅ 改写 plugins.json** | ❌ | **✗ 违规** |
| `resolve` | 只读 | **✅ 改写 plugins.json** | ❌ | **✗ 违规** |
| `inspect` | 只读 | **✅ 改写** | ❌ | **✗ 违规** |
| `enable` | 写操作 | ✅ 写 | **❌ 没写** | **✗ 违规（P-080）** |
| `disable` | 写操作 | ✅ 写 | **❌ 没写** | **✗ 违规（P-080）** |

**实测证据（修复前）**
```
[初始]            plugins.json=False  mtime=None
[list_plugins]    plugins.json=True   mtime=1795332755303844842
[get_plugin]      plugins.json=True   mtime=1795332755306744639   ← 又变了
[resolve_plugin]  plugins.json=True   mtime=1795332755309830133   ← 又变了
```

已有数据时连续 5 次只读：
```
内容不变: True
mtime 不变: False        ← SHA 相同但文件被重写了 5 次
```

---

## 4. P-079 根因

### 根因 1：`bootstrap()` 无条件落盘

```python
def bootstrap(root):
    data = _load(root, "plugins")
    existing = {...}
    for pid, spec in BUILTIN_PROVIDER_PLUGINS.items():
        if pid not in existing:
            data.append(...)
    _save(root, "plugins", data)      # ← 即使没有任何新增，也照写不误
```

而 `list_plugins` / `get_plugin` / `resolve_plugin` / `plugin_health` **全部**开头调 `bootstrap(root)`。
⇒ 每次只读查询 → `_save()` → `mkstemp` + `os.replace` → **文件被原子替换，内容一样但 inode/mtime 全变**。

### 根因 2：`manifest_dir()` 副作用式创建目录

```python
def manifest_dir(root):
    d = Path(root)/"ops"/"plugins"/"manifests"
    d.mkdir(parents=True, exist_ok=True)   # ← 纯查询函数却有副作用
    return d
```

CLI 的 `list` / `status` 分支在查询前调用 `scan_manifests()`，后者立刻 `manifest_dir()`
⇒ **空 root 上跑一次 `plugin list` 就凭空造出 `ops/plugins/manifests/`**。

---

## 5. P-080 根因（本轮新发现）

```python
def _audit(root, event_type, payload):
    try:
        from .audit.audit_event import AuditEvent      # ← 相对导入
        from .audit.audit_store import AuditStore
        ...
    except Exception:
        pass                                            # ← 吞掉一切
```

`infrastructure/plugins/audit/` **不存在**（真实位置是 `services/governance/audit/`）
⇒ 每次都是 `ImportError` ⇒ 被 `except: pass` 静默吞掉
⇒ **Plugin 审计从上线至今一条都没写进过磁盘**。

实测：注册 + 启用后 `audit/audit_events.json` 不存在。这是比 P-079 更严重的问题：
生命周期变更**不可追溯**。

---

## 6. 修复方案

### 6.1 只读 / 写分离（P-079）

**保留原持久化格式**，不新建任何 Store / Registry。

| 新增/修改 | 内容 |
|---|---|
| `_read_registry(root)` **新增** | 只读合并视图：磁盘记录 + 内存内补的内置定义，**绝不落盘** |
| `_load_strict(root, name)` **新增** | 文件不存在 = 空；**内容损坏 = 抛错**（不伪造空结果） |
| `_builtin_record(pid, spec)` **新增** | 内置记录的唯一构造函数（bootstrap 与只读视图共用，避免两份逻辑） |
| `get_plugin` / `list_plugins` / `resolve_plugin` | 改用 `_read_registry`（去掉 `bootstrap`） |
| `manifest_dir()` | **改为纯路径计算，不 mkdir** |
| `ensure_manifest_dir()` **新增** | 显式创建目录（写操作专用） |
| `scan_manifests()` | 目录不存在 ⇒ 返回空结果，不创建 |
| `bootstrap()` / `register_plugin()` / `plugin_status()` | **保留写盘**（这些本来就是写操作） |

### 6.2 审计修复（P-080）

```python
# 修复后
from ai_factory_os.services.governance.audit.audit_event import AuditEvent
from ai_factory_os.services.governance.audit.audit_store import AuditStore
...
except Exception:
    _LOG.warning("plugin kernel: 审计写入失败 (%s)", event_type, exc_info=True)
```

保持失败安全（审计写不了不阻断业务），但**不再静默**。

---

## 7. 代码变更清单

| 文件 | 变更 |
|---|---|
| `src/ai_factory_os/infrastructure/plugins/kernel.py` | 新增 `_read_registry` / `_load_strict` / `_builtin_record` / `ensure_manifest_dir`；`get_plugin` / `list_plugins` / `resolve_plugin` 改只读；`manifest_dir` 去副作用；`scan_manifests` 容忍无目录；`_audit` 修导入路径 + logger |
| `scripts/test_plugin_kernel.py` **新增** | 52 个专项测试 |
| `scripts/smoke_chain_links.py` | 1 行：`manifest_dir` → `ensure_manifest_dir`（既有测试适配新语义） |

**未改**：`src/ai_factory_os/plugins/` 43 文件、Provider / Model / Router / R-01 / Capability Contract、生产配置。

---

## 8. 修复后验证

### 8.1 空 root 只读（场景 1）

```
初始 ops/plugins 存在: False
list 返回 4 个（内置视图）
查询后 ops/plugins 存在: False   ← ✓
全部只读后 ops/plugins 存在: False ← ✓
```

CLI 层同样验证（4 个只读命令全部不创建目录）：
```
after [plugin list]:                     不存在 ✓
after [plugin status provider.deepseek]: 不存在 ✓
after [plugin health provider.deepseek]: 不存在 ✓
after [plugin resolve llm.complete]:     不存在 ✓
```

### 8.2 已有数据只读（场景 2）

```
[基准]   sha=de335930118d mtime=1795332795223529343
[list#1] sha=de335930118d mtime=1795332795223529343
[list#2] sha=de335930118d mtime=1795332795223529343
[list#3] sha=de335930118d mtime=1795332795223529343
[get]    sha=de335930118d mtime=1795332795223529343
[resolve]sha=de335930118d mtime=1795332795223529343

内容不变: True
mtime 不变: True    ← ✓（修复前为 False）
```

### 8.3 生命周期 + 审计（场景 3）

```
register → REGISTERED
enable   → ENABLED
非法迁移 ✓ 非法状态迁移: ENABLED → REGISTERED
状态未变 → ENABLED
resolve  → e2e.demo
审计条数: 2 | 类型: ['PLUGIN_REGISTERED', 'PLUGIN_STATUS_CHANGED']
```

### 8.4 只读不产生审计

```
只读后条数: 2 → 2 （相等 ✓）
mtime 不变: True ✓
```

---

## 9. 专项测试清单（52 个）

| 组 | 用例数 | 覆盖 |
|---|---|---|
| **A. Registry** | 11 | 空 root 不写盘 / 已有数据 / 磁盘优先内置 / 重复注册 / 未知 type / 注销 / 启用中禁注销 / 不存在 / 损坏 JSON / 顶层非数组 / 记录缺 id |
| **B. Manifest** | 7 | 无目录不创建 / 合法注册 / 幂等 / 坏 JSON / 缺必填 / 未知 type / 重复 plugin_id |
| **C. Resolver** | 5 | 按能力 / 未命中 / 类型过滤 / 跳过禁用 / 跳过 self_elevate |
| **D. Lifecycle** | 7 | 合法 / 非法 / 未知状态 / 重复 enable / 非法不改状态 / history 累积 / 不存在 |
| **E. Health** | 6 | OK / NO_EXECUTOR / 注册执行器后 OK / 缺依赖 / 满足依赖 / 不存在 |
| **F. Audit** | 4 | 注册审计 / 状态变更审计 / 字段完整 / **只读不产生审计** |
| **G. Read-only Safety** | 7 | list/get/resolve/health 不建目录 / 重复 list 不变 SHA+mtime / 混合只读不变 / **写操作确实改变 mtime**（反向证明） |
| **H. Isolation + Execute** | 5 | 不碰生产 root / 双 root 隔离 / 未启用禁执行 / 无执行器 / self_elevate 拒绝 |

**结果：52 passed**

---

## 10. 回归

```
修改前基线实测：  671 passed / 0 failed   (T1 记录 671，现场复核一致)
修复中间态：      722 passed / 1 failed   (test_plugin_drop_in 因 manifest_dir 语义变化失败)
  → 原因：既有测试用 manifest_dir() 写入清单，依赖其自动建目录
  → 处理：改为 ensure_manifest_dir()（测试意图不变，适配新语义）
修复最终：        723 passed / 0 failed   (671 + 52)
Ruff（本轮文件）： kernel.py 剩 1 项 TRY004（既有代码，非本轮引入），新测试文件全清
```

**没有删除、跳过或降低任何原有测试。**

---

## 11. 生产保护结果

| 项 | 执行前 | 执行后 | 状态 |
|---|---|---|---|
| Git HEAD | `1b436056` | `1b436056` | 未变 |
| 分支 | main | main | 未变 |
| stash | 0 | 0 | 未变 |
| `models.json` SHA | `bb99897d…` | `bb99897d…` | **未变** |
| `providers.json` SHA | `0208c5fe…` | `0208c5fe…` | **未变** |
| `.env` SHA | `122e1bb6…` | `122e1bb6…` | **未变** |
| 生产 `ops/plugins/` | 不存在 | **不存在** | **未变** |
| 用户未提交工作 | 312 | 314（+2：新测试 + 本报告） | 完整保留 |

**本轮未对生产 root 执行任何 Plugin 命令。** 所有验证在 `/tmp/factory-t2a-*` 隔离目录完成，
且已确证写入落在临时 root（双 root 隔离测试覆盖）。

---

## 12. 未解决问题

| 编号 | 问题 | 状态 |
|---|---|---|
| **P-077** | `plugins/` 43 文件与 kernel 无注册关系，两套命名空间 | **OPEN** → T2-B |
| **P-076** | `build_command` 从未生成 ⇒ 项目基线永久 unavailable | **OPEN** → 独立安排 |
| — | `TRY004`：`register_plugin` 对未知 type 抛 `ValueError`（ruff 建议 `TypeError`） | 既有代码风格，未修（不在本轮范围） |
| — | `execute_plugin` 无生产调用者 | 记录，未处理 |

---

## 13. 问题台账更新

| 编号 | 结论 | 依据 |
|---|---|---|
| **P-078** 缺专项测试 | **CLOSED** | `test_plugin_kernel.py` 52 个有效用例全绿，覆盖 8 组行为 |
| **P-079** 只读写盘 | **CLOSED** | 空 root 不建目录 / 重复查询 SHA+mtime 均不变（CLI 与 kernel 双层验证） |
| **P-080** 审计从未写入 | **CLOSED** | 修正导入路径；注册/启停已真实落盘审计；只读不产生审计 |
| **P-077** | **OPEN** | 转入 T2-B |
| **P-076** | **OPEN** | 独立安排 |

---

## 14. 结论分级

| 项 | 分级 |
|---|---|
| Kernel 调用链查明 | **VERIFIED** |
| 只读命令无写盘副作用 | **VERIFIED**（CLI + kernel 双层实测） |
| 空 root 不创建目录 | **VERIFIED** |
| 已有数据查询不变内容/mtime | **VERIFIED** |
| 生命周期合法/非法转换 | **VERIFIED** |
| 审计行为 | **VERIFIED**（修复后真实落盘） |
| 专项测试 ≥20 有效用例 | **VERIFIED**（52 个） |
| 全量回归 | **VERIFIED**（723 passed / 0 failed） |
| 生产数据无变化 | **VERIFIED** |
| 用户工作区修改保留 | **VERIFIED** |
| P-078 / P-079 / P-080 | **ACCEPTED**（可关闭） |
| P-077 / P-076 | **BLOCKED**（转入后续） |

**未被本轮证明的**：
- `scan_manifests` 的**动态发现**在真实业务场景下可用（本轮只验证机制正确，未做真实插件接入 → T2-B）
- `execute_plugin` 的生产链路（无生产调用者，只有单元级验证）
