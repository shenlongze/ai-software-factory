# AI Factory OS — 测试环境安全边界专项检查

> 日期：2026-11-25 · **只读检查**（未修改任何代码/测试）
> 范围：`scripts/` 下 54 个测试文件的真实环境操作风险

---

## 结论：**ACCEPTED**

未发现会破坏真实开发环境、真实用户目录或仓库共享路径的**已确认风险**。

发现 **3 项潜在风险**，其中 **P1 已于 2026-11-25 修复**（新增前后快照断言，
F-3 43 passed），P2/P3 仍为潜在风险。
另有 **1 项已修复的历史事故**（本轮之前已修复并验证）。

> **2026-11-25 更新**：P1（dry_run 真实环境保护）已修复，见 §8。

---

## 检查方法与覆盖

| 检查项 | 命令/方法 |
|---|---|
| 删除类操作 | `shutil.rmtree` / `unlink` / `rmdir` / `os.remove` 全文扫描 |
| 危险路径 | `Path.home()` / `.factory` / `site-packages` / `expanduser` |
| 子进程副作用 | `pip install` / `venv` / `install.sh` / 真实 CLI |
| 环境隔离 | `os.environ.copy()` / `monkeypatch.setenv` / `HOME` |
| 共享可变目录 | `scope="session"/"module"` fixture / 固定 `/tmp` 路径 |
| 覆盖写入 | `write_text` / `write_bytes` / `mkdir` 目标分析 |

**扫描结果汇总**：

```
测试文件           54
删除类操作          7  （6 处直接指向 tmp_path，1 处指向 fixture 内 tmp_path/root）
真实 .venv 引用     7  （全部只读或仅作 python 解释器）
硬编码 /home/shenl 13  （全部为字符串判定测试输入，不执行）
conftest.py         0  （无全局 fixture）
scope=session       0
scope=module        1  （wheel_path，已加跨进程锁）
```

---

# 第一部分：已确认存在的风险

**无。**

---

# 第二部分：潜在风险（依赖业务层正确性）

## P1 · `test_f3_factory_uninstall.py` — 真实 `.venv` 上的 dry_run

> **状态：✅ 已于 2026-11-25 修复**。修复详情见 §8。以下为原始发现记录。

| 项 | 内容 |
|---|---|
| **文件行号** | `scripts/test_f3_factory_uninstall.py:356-370`（修复前行号） |
| **操作** | `detect_installation()` 无参调用 ⇒ 读 `sys.executable`（pytest 所在真实 `.venv`）；随后 `UninstallService(root, python=inst.python)` 并 `execute(pid, confirm=True, dry_run=True)` |
| **目标路径** | `inst.python` = `/home/shenl/projects/AI_factory_OS/ai-software-factory/.venv/bin/python` |
| **是否可能影响真实环境** | **仅当业务层 dry_run 实现有缺陷时** —— 若 dry_run 未在删除前返回，会真实卸载开发环境的包 |
| **风险等级** | **中**（修复前）→ **已消除**（修复后） |
| **证据** | 见下方 §2.1 |
| **修复** | 见 §8：新增 `_venv_snapshot` / `_assert_env_unchanged`，执行前后比对 |

### 2.1 证据

测试代码（L356-370）：

```python
def test_dry_run_deletes_nothing(tmp_path: Path) -> None:
    inst = detect_installation()          # ← 读真实 .venv
    assert inst is not None
    root = tmp_path / "_f3_dry"
    ...
    svc = UninstallService(root, python=inst.python)   # ← 真实 .venv 的 python
    pid = svc.plan().plan_id
    res = svc.execute(pid, confirm=True, dry_run=True)  # ← dry_run
    assert res["status"] == "UNINSTALL_SKIPPED"
    assert res["deleted"] == []
```

业务层实现（`src/.../uninstall.py`，`execute()` 内）：

```python
if dry_run:
    return {"status": UNINSTALL_SKIPPED,
            "reason": "dry_run：未删除任何文件", ...}
```

**当前实现是安全的**：`dry_run` 分支在删除逻辑**之前** return。
但测试**没有验证 `.venv` 本身未被改动**，只验证返回值。
若未来有人重构 `execute()` 把 dry_run 判断移到删除之后，测试依然会通过，
而开发环境会被真实卸载。

**同类模式还有 3 处**（L325-333 `confirm=False`、L344-352 只 plan、
L240/256/275 只 plan）—— 均为只读，但共享"用真实 `.venv` 做被测对象"的结构。

---

## P2 · `test_mcp_installer_verification.py` — 真实 npm 网络安装

| 项 | 内容 |
|---|---|
| **文件行号** | `scripts/test_mcp_installer_verification.py:260-268` 等多个 `@needs_npm` 用例 |
| **操作** | 通过 `install_mcp_server()` 真实执行 `npx -y @modelcontextprotocol/server-filesystem@2.4.0`，下载 npm 包并启动进程 |
| **目标路径** | 安装目录 `root/install_dir`（tmp_path，安全）；npm 缓存 `root/ops/mcp/npm-cache`（root 内，安全） |
| **是否可能影响真实环境** | **低** —— 路径均隔离；但会真实联网、下载包、占用磁盘与网络 |
| **风险等级** | **低** |
| **证据** | 见 §2.2 |
| **建议修复** | 已有 `@needs_npm` 守卫；建议补充 `@pytest.mark.slow` 并在 CI 默认跳过 |

### 2.2 证据

`src/ai_factory_os/infrastructure/plugins/mcp_installer.py:486`：

```python
"npm_config_cache": str(cache),          # cache = root / NPM_CACHE_REL
```

`NPM_CACHE_REL = Path("ops") / "mcp" / "npm-cache"`（L50）—— 指向 **root 内**，
不写 `~/.npm`。

测试 L262 的反向断言也是只读：

```python
cache_before = Path.home() / ".npm"
existed = cache_before.exists()
...
assert cache_before.exists(), "共享 npm 缓存被删除了"
```

⇒ npm 缓存隔离正确，**不污染用户目录**。剩余风险仅为"联网 + 耗时"。

---

## P3 · `test_f3_factory_uninstall.py::wheel_path` — 共享仓库 `build/` 目录

| 项 | 内容 |
|---|---|
| **文件行号** | `scripts/test_f3_factory_uninstall.py:86-118` |
| **操作** | `pip wheel <REPO_ROOT>` ⇒ setuptools 在**仓库根**写 `build/lib`、`build/bdist.*` |
| **目标路径** | `/home/shenl/projects/AI_factory_OS/ai-software-factory/build/` |
| **是否可能影响真实环境** | **低** —— 只写 `build/`（构建中间产物，git 忽略），不碰源码 |
| **风险等级** | **低** |
| **证据** | 见 §2.3 |
| **建议修复** | 已通过跨进程文件锁串行化（本轮前修复）；可选改进：用 `--config-settings` 或临时 `TMPDIR` 重定向 build 目录 |

### 2.3 证据

fixture 注释（L91-97）：

```
`pip wheel <REPO_ROOT>` 会让 setuptools 在**仓库根**写中间产物
（build/lib + build/bdist.*）。多个 pytest 进程同时构建时互相覆盖这些文件
⇒ 构建报错 ...
```

实测该目录存在：`build/bdist.linux-x86_64`、`build/lib`。

**影响面**：仅构建中间产物，不修改 `src/`、不修改 git 跟踪文件。
已加 `fcntl.flock` 跨进程锁（`_wheel_build_lock`）串行化。

---

# 第三部分：已通过隔离机制保护的安全操作

## S1 · F-3 的 4 处 `shutil.rmtree`

| 行号 | 目标 | 证明 |
|---|---|---|
| 252 | `tmp_path / "_f3_plan_root"` | `root = tmp_path / "_f3_plan_root"`（L242） |
| 271 | `tmp_path / "_f3_cat_root"` | `root = tmp_path / "_f3_cat_root"`（L258） |
| 289 | `tmp_path / "_f3_pres"` | `root = tmp_path / "_f3_pres"`（L277） |
| 370 | `tmp_path / "_f3_dry"` | `root = tmp_path / "_f3_dry"`（L358） |

**全部在 pytest `tmp_path` 下，`finally` 清理自己的临时目录。**

## S2 · F-1 的 2 处删除

| 行号 | 目标 | 证明 |
|---|---|---|
| `test_f1_factory_doctor.py:282` | `root / "factory.db"` | `root = _healthy_root(tmp_path)` ⇒ `tmp/root` |
| `test_f1_factory_doctor.py:289` | `root / ("tasks"/"agents"/"skills")` | 同上 |

用于构造 `no_db` / `missing_dirs` 故障场景，**目标是 tmp_path 内伪造的 Root**。

## S3 · `test_mcp_installation.py:472` 的 unlink

```python
root = fake["root"]              # fixture: tmp_path / "root"
audit_file = root / "audit" / "audit_events.json"
audit_file.unlink()
audit_file.mkdir()
```

fixture 定义（L124-135）：`root = tmp_path / "root"`。**隔离正确。**

## S4 · 真实 `.venv/bin/factory` 的调用

| 文件 | 行号 | 是否安全 |
|---|---|---|
| `test_foundation_api_cli_integration.py` | 112 | ✅ `--root` 指向 tmp_path；`env` 清除 `FACTORY_ROOT` 等变量 |
| `test_mcp_installation.py` | 509/539/550 | ✅ `--root` 指向 `fake["root"]`；`npm_config_cache` 重定向 |

两者都通过 `--root` 明确隔离，**不写生产 `~/.factory`**。

## S5 · `~/.factory` 防护（多重）

| 文件 | 行号 | 机制 |
|---|---|---|
| `test_api_security.py` | 411-425 | `monkeypatch.setattr(Path, "home", ...)` 让 `Path.home()` **抛异常**，证明 API 不会回退到生产根 |
| `test_p054_default_provider_ssot.py` | 268-279 | 前后 `providers.json` SHA 比对，断言不变 |
| `test_verification_service.py` | 333-334 | 对比 `~/.factory` verification 数量 |
| `test_plugin_kernel.py` | 482 | 断言 `tmp_path` 不含 `shenl/.factory` |

**这些是主动防护，而非风险。**

## S6 · F-4 进程清理（已修）

`test_f4_startup_lifecycle.py:97-106`：

```python
# 清理：只通过**受身份校验保护**的 stop()，绝不对裸 PID 下手。
#   ★ 曾经这里写的是 `os.kill(st.pid, 9)` —— ...
try:
    s.stop(timeout=8)
```

**不再有裸 `os.kill`。** 全部经 `verify_identity` 四元组校验。

## S7 · `install.sh` 未被执行

`test_f5_version_consistency.py:136-166` 只 `source` 提取 `_pyproject_version()`
函数体，**不执行 install.sh 主体**：

```bash
source <(sed -n "/^_pyproject_version()/,/^}}/p" "${INSTALL_SH}")
```

另有一项 `bash -n install.sh` 仅语法检查。**安全。**

## S8 · 无 conftest.py、无 session fixture

- 全仓库 0 个 `conftest.py`
- 0 个 `scope="session"` fixture
- 仅 1 个 `scope="module"`（`wheel_path`，已加跨进程锁）

⇒ **不存在跨测试文件的共享可变状态。**

---

# 第四部分：已修复的历史事故（本轮之前）

## H1 · 测试删除真实 `.venv` 的包（已修复）

| 项 | 内容 |
|---|---|
| **原代码** | `root = Path(inst.install_root).parent / "_f3_dry"`（4 处） |
| **实际目标** | `install_root` = `.../ai-software-factory/.venv` ⇒ `.parent` = **项目根** |
| **实测后果** | **`.venv/lib/python3.14/site-packages/ai_factory_os` 被删除**（已实测触发，已用 `pip install -e .` 恢复） |
| **当前状态** | ✅ 已修复为 `tmp_path / "_f3_*"`（L242/258/277/358） |
| **风险等级** | 原 **高**，现 **无** |

这条是本轮检查中唯一在历史上真实发生过破坏的记录，已修复并有测试守护。

---

# 第五部分：检查覆盖的负面结论（确认无风险）

| 类别 | 结论 |
|---|---|
| 硬编码 `/home/shenl/*` 路径 | 13 处，**全部在我的进程识别测试中作为字符串输入**，不执行、不访问文件系统 |
| `Path.home()` 使用 | 3 处：2 处只读断言（npm cache 存在性）、1 处主动抛异常防护 |
| 覆盖写入 `write_text` | 全部目标为 `tmp_path` 或其子目录 |
| `sqlite3.connect` | 仅 1 处（F-1），目标 `tmp/root/factory.db` |
| `os.environ.copy()` | 2 处，均随后用 `--root` 显式隔离 |
| 真实 `pip install` | 仅 F-3，目标为 tmp_path 内新建的隔离 venv |
| 真实 npm 安装 | 见 P2，路径隔离，仅联网副作用 |
| `setup.sh` | **无任何测试调用** |
| 生产 `~/.factory` | 无任何测试写入（多处主动防护） |

---

# 第六部分：风险等级汇总

| 编号 | 描述 | 等级 | 状态 |
|---|---|---|---|
| P1 | F-3 在真实 `.venv` 上跑 dry_run，仅靠业务层契约保证不删 | 中 | ✅ **已修复（2026-11-25）** |
| P2 | `@needs_npm` 用例真实联网下载 npm 包 | **低** | 潜在 |
| P3 | `pip wheel` 写仓库根 `build/` | **低** | 已有锁保护 |
| H1 | 曾删除真实 `.venv` 的包 | 高 → **无** | **已修复** |
| S1-S8 | 各类隔离与主动防护 | — | 安全 |

---

# 第七部分：建议（不执行）

按优先级：

1. **P1（中）**：给 `test_dry_run_deletes_nothing` 增加前后快照断言 ——
   记录 `.venv` `site-packages` 的包列表，断言 dry_run 后完全一致。
   这样 dry_run 契约被真正测住，而非依赖返回值。

2. **P2（低）**：给 `@needs_npm` 用例补 `@pytest.mark.slow`，
   CI 默认 `-m "not slow"` 跳过。

3. **P3（低）**：可选 —— `pip wheel` 加 `--config-settings=--build-option=--build-base=<tmp>`，
   避免写仓库 `build/`。当前锁已足够。

---

# 第八部分：检查边界声明

- 本轮**未修改任何代码或测试**
- 未执行任何可能破坏真实环境的测试（P1 相关测试**未运行**，仅静态分析）
- 未访问、未修改生产 `~/.factory`
- 未修改 Codex 或其他 Agent 的文件
- 未执行任何 Git 操作

---

## 最终结论：**ACCEPTED**

54 个测试文件中：

- **0 项已确认风险**（不存在会破坏真实环境的现存代码路径）
- **3 项潜在风险**（P1 中等 / P2、P3 低），均已标注并给出修复建议
- **1 项历史事故已修复**（H1，删除真实 `.venv` 包）
- **8 类隔离机制到位**（tmp_path 全覆盖、`--root` 显式隔离、`~/.factory` 多重防护、无共享 fixture、无裸 kill、install.sh 不执行）

测试环境的整体隔离设计是健全的。P1 是唯一值得优先处理的项 ——
它把正确性押在业务层 `dry_run` 分支的实现顺序上，而测试本身没有独立验证。

---

# 第八部分：P1 修复记录（2026-11-25）

## 8.1 修复目标

把「dry_run 不删真实环境」从**依赖业务层实现顺序**改为**测试独立验证**。
不再只断言返回值，而是对真实 `.venv` 建立执行前后快照并断言完全一致。

## 8.2 新增的两个 helper

位置：`scripts/test_f3_factory_uninstall.py`（`_root_snapshot` 之后）

### `_venv_snapshot(inst) -> dict[str, tuple[str, int]]`

只读快照，返回 `路径键 → (sha256, size)`。覆盖范围**限定在本产品自己安装的东西**：

| 类别 | 键前缀 | 说明 |
|---|---|---|
| pip 权威记录 | `RECORD:<dist-info>` | 本产品 RECORD 文件本身 |
| RECORD 列出的每个文件 | `FILE:<rel-path>` | wheel 形态含 `ai_factory_os/**`、`apps/**`；editable 形态含 `.pth` / `finder.py` / `bin/factory` |
| dist-info 元数据 | `FILE:<dist-info>/<name>` | INSTALLER/METADATA/WHEEL/direct_url/entry_points/top_level/licenses |
| site-packages 顶层 | `TOP:<name>` | `ai_factory_os`、`ai_software_factory*`、`apps`、`__editable__*` |
| CLI 入口 | `BIN:factory` | `<venv>/bin/factory` |
| 源码外部引用 | `SRC:<path>` | editable 的 finder 指向仓库源码，只记存在性不读内容 |

**关键设计**：

- **按 RECORD 枚举**，不写死文件名单 ⇒ wheel / editable 两种安装形态都自动覆盖，
  新增安装文件也会被纳入，不会因产品演进失效。
- **限定本产品** ⇒ 不因第三方包（fastapi/pytest/...）被改动而误报，
  也不去读几百个包和 115MB 的 python 二进制（实测从 3771 条 / 数百 MB 降到 20 条 / 2ms）。
- **只读**：仅 `is_dir` / `is_file` / `stat` / `read_bytes`，不创建、不修改、不删除。
- **不吞错**：读失败记为 `<error:...>`、缺失记为 `<missing>`，都会成为不一致信号。

### `_assert_env_unchanged(before, after, label)`

比对三类差异并全部打印：`消失` / `新增` / `内容改变`。任一非空即失败。

## 8.3 加保护断言的测试

| 测试 | 原断言 | 新增保护 |
|---|---|---|
| `test_dry_run_deletes_nothing` | `UNINSTALL_SKIPPED` / `deleted==[]` / `would_delete` 非空 | 执行前后 `_venv_snapshot` 全等；且前置断言快照非空、含 `RECORD:` 与 `FILE:` |
| `test_execute_requires_confirm` | `PLAN_REJECTED` / reason 含"确认" | 拒绝后真实环境全等 |

两处均增加前置条件断言（`site_packages` 是目录、`dist_info` 存在），
防止"拿不到真实环境时保护静默失效"。

## 8.4 新增 5 项自检测试（证明保护不是空壳）

如果 `_venv_snapshot` / `_assert_env_unchanged` 是"永远一致"的空实现，
上面的保护就是假的。因此在**字典副本**上人工构造差异来证明它真的能检出：

| 测试 | 验证点 | 结果 |
|---|---|---|
| `test_env_snapshot_covers_product_installation` | 快照确实含 `RECORD:` / `FILE:` / `METADATA` / `BIN:factory` | ✅ |
| `test_env_snapshot_detects_deletion` | 删一个条目 ⇒ 抛 `AssertionError("消失…")` | ✅ |
| `test_env_snapshot_detects_modification` | 改一个 hash ⇒ 抛 `AssertionError("内容改变…")` | ✅ |
| `test_env_snapshot_detects_addition` | 加一个条目 ⇒ 抛 `AssertionError("新增…")` | ✅ |
| `test_env_snapshot_is_idempotent_and_readonly` | 连续两次快照完全相等（证明无副作用） | ✅ |

## 8.5 实测结果

```
$ .venv/bin/python -m pytest scripts/test_f3_factory_uninstall.py -q
43 passed in 51.70s
```

- 修复前：38 passed
- 新增 5 项自检 → **43 passed / 0 failed**
- 原有断言**全部保留**，未放宽、未跳过

环境完整性复查：

```
.venv/bin/python -c "import ai_factory_os"   → ✓ OK
dist-info 目录                                  → ✓ 完好
~/.factory/models.json                          → bb99897d（未变）
~/.factory/providers.json                       → 0208c5fe（未变）
```

## 8.6 未修改的内容

| 项 | 状态 |
|---|---|
| `src/.../uninstall.py` 业务实现 | ✅ 未修改 |
| `apps/api/*`、`apps/cli/*`（Codex 负责） | ✅ 未修改 |
| 生产 `~/.factory` | ✅ 未触碰 |
| Git 操作 | ✅ 未执行（未 add/commit/push/reset/clean/checkout/restore/stash） |
| 其他无关测试 | ✅ 未扩大改动范围 |

**唯一改动文件**：`scripts/test_f3_factory_uninstall.py`

## 8.7 顺带说明：当前开发环境是 editable 安装

检查时发现 `.venv` 当前为 **editable 安装**（`method: editable`，
`ai_factory_os` 实体在 `src/` 而非 site-packages），
这源于此前修复 H1 事故时的 `pip install -e .` 恢复操作。

快照设计已同时兼容两种形态：
- editable：覆盖 `.pth` / `finder.py` / `bin/factory`，源码目录记为外部引用
- wheel：覆盖 `ai_factory_os/**`、`apps/**` 实体目录

因此后续若恢复为 wheel 安装，保护断言依然有效。
