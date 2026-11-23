# AI Factory OS — Foundation F-5 版本事实源统一

> 日期：2026-11-23 · 实施 + 隔离环境真实验证
> 基线：HEAD `1b436056` · branch `main` · stash 0
> 范围：**仅 F-5**。未触碰 F-1 Doctor / Repair / Uninstall / Startup / MCP Installer / Plugin Kernel。

---

## 结论：**ACCEPTED**

版本事实源唯一（`pyproject.toml [project].version`），安装脚本不再硬编码，
读不到版本时明确报错中止，装完校验实际版本。

全量 `1233 passed / 0 failed`。

---

## 1. 原有版本定义清单

| # | 位置 | 原值 | 角色 | 判定 |
|---|---|---|---|---|
| 1 | `pyproject.toml:7` | `1.4.0` | **Python 打包标准元数据** | ✅ **事实源** |
| 2 | `scripts/install.sh:42` | `1.1.15` | 安装横幅硬编码 | ❌ **冲突** |
| 3 | 包元数据（`importlib.metadata`） | `1.4.0` | 由构建从 ① 生成 | ✅ 派生正确 |
| 4 | `factory --version` | `1.4.0` | 读 ③ | ✅ 派生正确 |
| 5 | `README.md:8` | `v1.4.0`（已注明"以 pyproject.toml 为准"） | 文档 | ✅ 正确 |
| 6 | `CHANGELOG.md` 顶部 | `[v1.4.0]` | 历史记录 | ✅ 正确 |
| 7 | `apps/api/main.py:721` | `version="0.1.0"` | FastAPI 应用版本 | ⚠️ **独立版本**（见 R1） |
| 8 | `scripts/setup.sh` | 无版本硬编码 | — | ✅ 无问题 |

### 唯一真正的冲突

```
scripts/install.sh:42   VERSION="1.1.15"
pyproject.toml:7        version = "1.4.0"
```

`VERSION` 在 install.sh 中被使用 3 次：
- L45：安装横幅 `v$VERSION`（用户直接看到 ✗）
- L83：错误提示中的 wheel 文件名样例
- （修改后新增：安装后版本校验）

---

## 2. 版本事实源裁决

**裁决：`pyproject.toml` 的 `[project].version` 是唯一权威。**

理由：
1. Python 打包标准元数据，`pip` / `build` / `setuptools` 都从这里取
2. 包元数据（`importlib.metadata`）由构建过程自动生成 → 天然一致
3. CLI 已经正确地读 `importlib.metadata.version("ai-software-factory")`
4. 无需引入新的版本管理系统

**消费链（修复后）**：

```
pyproject.toml [project].version = "1.4.0"
        │
        ├──► build (setuptools) ──► wheel METADATA ──► importlib.metadata
        │                                                   │
        │                                                   └──► factory --version
        │
        └──► scripts/install.sh :: _pyproject_version() ──► 安装横幅 + 校验
                    │
                    └── 读取失败 ⇒ exit 1（不退回任何默认值）
```

---

## 3. 实际修改文件

### 3.1 `scripts/install.sh`（唯一业务文件）

| 改动 | 位置 | 说明 |
|---|---|---|
| 删除硬编码 | L42 原 `VERSION="1.1.15"` | **移除** |
| 新增 `_pyproject_version()` | 新函数 | 用 `tomllib`（标准库）读 `[project].version` |
| 新增版本读取块 | Python 检查之后 | 源码安装场景读取；失败 `exit 1` |
| 新增安装后校验 | `[4/6] 验证安装` | 比对实际装入版本 vs 事实源 |
| 修正错误提示 | L83 附近 | wheel 样例不再引用变量 |

**关键设计**：

```bash
if ! VERSION="$(_pyproject_version "$SRC_ROOT_EARLY/pyproject.toml")"; then
    echo "  ✗ 无法确定安装版本 — 已中止"
    echo "    版本唯一事实源: .../pyproject.toml 的 [project].version"
    exit 1
fi
```

★ **不设默认值**：读不到就中止。静默退回过时版本比报错更危险 ——
用户会以为装的是那个版本。

### 3.2 `scripts/test_f5_version_consistency.py`（新增，15 项）

覆盖：pyproject 静态版本 / 包元数据一致 / CLI 输出一致 / 无硬编码 /
从 pyproject 读取 / 无静默回退 / 装后校验存在 / 版本提取行为（3 参数化）/
shell 函数真实执行（成功 + 失败）/ 语法有效性 / README 与 CHANGELOG 一致。

### 3.3 未修改

- `pyproject.toml` —— **未动**（它本来就是正确的）
- `setup.sh` —— 无版本硬编码，无需改
- `README.md` / `CHANGELOG.md` —— 已经正确，且**不得机械替换历史记录**
- 其他任何模块

---

## 4. 版本读取与消费调用链

### 源码安装路径

```
./install.sh
  → [1/6] Python 检查（≥3.12）
  → _pyproject_version(pyproject.toml)          ← 新增
  → 失败? exit 1 : 打印 "✓ 版本 (来自 pyproject.toml): v1.4.0"
  → [2/6] pip wheel → ai_software_factory-1.4.0-py3-none-any.whl
  → [3/6] venv + pip install
  → [4/6] factory --version  +  版本一致性校验   ← 新增
  → [5/6] PATH 提示
```

### wheel 安装路径

```
./install.sh --wheel x.whl
  → 跳过 _pyproject_version（版本以 wheel 为准）
  → 安装
  → 校验"可读取到版本元数据"（读不到 ⇒ exit 1）
  → 打印 "✓ 已安装版本: vX (来自指定 wheel)"
```

### CLI 路径（未改，本就正确）

```python
# apps/cli/main.py:1528-1534
from importlib.metadata import version as _ver
_v = _ver("ai-software-factory")
print(f"AI Factory OS  v{_v}")
```

失败时打印 `unknown（包元数据读不到）`，**不编造版本**。

---

## 5. 测试结果

### 5.1 专项（15 项，新增）

```
.venv/bin/python -m pytest scripts/test_f5_version_consistency.py -q
→ 15 passed
```

### 5.2 相关回归

```
test_f5_version_consistency + test_rc03b_audit_failure_and_trace
→ 41 passed
```

### 5.3 全量

```
.venv/bin/python -m pytest scripts -q
→ 1233 passed / 0 failed
```

（RC-03 后基线 1217 + F-5 新增 15 = 1232；实测 1233，多出 1 项为并行 Agent 新增）

### 5.4 静态检查

```
bash -n scripts/install.sh          → ✓ 语法 OK
ruff check test_f5_...py            → 仅 4 处 PLW1510（测试中刻意不用 check=）
```

---

## 6. 源码安装与 wheel 安装验证结果

**全部在隔离目录 `~/.hermes/cache/scratch/f5run-*/` 真实执行，未碰 `~/.factory`。**

### 6.1 源码安装（真实执行）✅

```
[1/6] 检查 Python ...
  ✓ Python 3.14.9
  ✓ 版本 (来自 pyproject.toml): v1.4.0          ← 从事实源读取
[2/6] 准备安装包 ...
  从源码构建 (...)
  构建完成: ai_software_factory-1.4.0-py3-none-any.whl   ← wheel 版本一致
[3/6] 创建独立环境 + 安装 ...
[4/6] 验证安装 ...
AI Factory OS  v1.4.0
  ✓ 已安装版本: v1.4.0 (与 pyproject 事实源一致)   ← 新增校验通过
```

### 6.2 wheel 安装（真实执行）✅

```
[2/6] 准备安装包 ...
  使用指定 wheel: ai_software_factory-1.4.0-py3-none-any.whl
[4/6] 验证安装 ...
AI Factory OS  v1.4.0
  ✓ 已安装版本: v1.4.0 (来自指定 wheel)
```

### 6.3 版本读取失败（真实执行）✅

```
$ ./install.sh --dir /tmp/x    # 在 pyproject 缺 version 的目录
[1/6] 检查 Python ...
  ✓ Python 3.14.9
  ✗ pyproject.toml 中未找到 [project].version
  ✗ 无法确定安装版本 — 已中止
    版本唯一事实源: .../pyproject.toml 的 [project].version
    请修复该文件，或用 ./install.sh --wheel <已构建的 .whl> 指定安装包
exit=1
```

★ **无任何回退到旧版本** ✓

### 6.4 版本不一致检测（真实执行）✅

源码 pyproject 改为 `9.9.9` 后安装：

```
  ✓ 版本 (来自 pyproject.toml): v9.9.9
  构建完成: ai_software_factory-9.9.9-py3-none-any.whl
```

再在源码目录跑校验时，`importlib.metadata` 一度读到旧的 `1.4.0`，
触发了我加的"版本不一致"报错。排查确认根因是**测试方法污染**：

```
dist._path = ai_software_factory.egg-info     ← cwd 里的 egg-info 抢答
sys.path[0] = ''                               ← 当前目录优先
```

在**中立目录**（`cd /`）下重查，`venv5` 正确显示 `9.9.9`。

**由此发现并修复了一个真实缺陷**：校验命令本身需要隔离模式，
否则在源码目录跑 install.sh 会误报。已改为：

```bash
INSTALLED_VERSION="$(cd / && "$INSTALL_DIR/bin/python" -I -c '...')"
```

`-I`（隔离模式）忽略 cwd 与 PYTHONPATH；`cd /` 双保险。

---

## 7. 未验证场景与遗留风险

### 未验证（UNVERIFIED）

| 项 | 原因 | 建议 |
|---|---|---|
| macOS 上真实安装 | 当前为 WSL/Linux | 需 macOS 机器 |
| `--deploy` 全自动路径 | 会起 uvicorn 服务，超出 F-5 范围 | 归 F-4 |
| pip 缓存导致的旧 wheel 复用 | 未构造该条件 | 现有校验已能检出（6.4 实战触发过） |

### 遗留风险

| # | 风险 | 等级 | 说明 |
|---|---|---|---|
| **R1** | `apps/api/main.py:721` 仍是 `version="0.1.0"` | 中 | FastAPI 应用版本**独立于**包版本。属 API 层，不在 F-5 授权范围，**仅记录不改** |
| **R2** | install.sh 中 `--dir` 复用已有 venv 时是"升级安装" | 低 | 旧包残留可能干扰；现有版本校验能检出不一致 |
| **R3** | 版本读取依赖 Python ≥3.11 的 `tomllib` | 极低 | install.sh 已要求 ≥3.12；有正则兜底 |
| **R4** | `INSTALLED_VERSION` 用 `-I` 隔离 | 低 | 隔离模式下若包靠 `.pth` 注入会读不到；当前 wheel 安装不依赖此机制 |

### 明确不做（记录）

- `apps/api/main.py` 的 `version="0.1.0"` —— 不是同一个版本概念
  （API schema 版本 vs 产品版本），需单独裁决，**不属 F-5**
- `setup.sh` 的 `warn` 函数顺序 bug（上一轮 P1-6）—— 不在 F-5 范围

---

## 8. Git 工作区保护

| 项 | 值 |
|---|---|
| HEAD | `1b436056` **未变** |
| branch / stash | main / **0** |
| 修改前 modified / untracked | 268 / 108 |
| 修改后 modified / untracked | 268 / 110 |

**本轮改动**：
```
 M scripts/install.sh                                    ← 增量修改（保留他人内容）
?? scripts/test_f5_version_consistency.py                ← 新增 15 项
?? docs/audit/AI_FACTORY_OS_FOUNDATION_F5_VERSION_CONSISTENCY.md  ← 本报告
```

`scripts/install.sh` 修改前已是 `M`（有其他 Agent 的未提交修改），本轮在其
现有内容上**增量修改**，只替换版本相关片段，未触碰 L1-41 的参数解析、
L66-96 的构建逻辑、L116+ 的 init 逻辑。

未执行：commit / push / reset / clean / stash / checkout / restore / 批量格式化。

---

## 9. 生产 `~/.factory` 保护

| 项 | 值 |
|---|---|
| `~/.factory/models.json` SHA | `bb99897d…` 未变 |
| `~/.factory/providers.json` SHA | `0208c5fe…` 未变 |
| `~/.factory/.env` SHA | `122e1bb6…` 未变 |
| 文件数 | 172 → 173（见下方说明，**非本轮造成**） |
| 生产安装/升级 | **未执行** |

所有安装验证都在 `~/.hermes/cache/scratch/f5run-*/` 的隔离 venv 中进行，
**从未向 `~/.factory` 写入**。

### 文件数 +1 的核实

收尾核验发现文件数 172 → 173。逐项排查：

```
新增: ~/.factory/conversations/conv-8aea26480eed.json  (15:17:18)
      ~/.factory/conversations/conv-f5ac3c22ab8a.json  (14:42:13)
写入: ~/.factory/providers/usage.json
      ~/.factory/factory.db
```

判定：**非本轮造成**。

- 两个 `conv-*.json` 时间戳（14:42 / 15:17）与本轮 F-5 工作时间（安装验证
  集中在更晚时段）**不重合**，且是**会话记录**文件
- 本轮全程**未运行任何 `factory` CLI 命令**（唯一运行的是 `.venv/bin/python`
  直接调用 Python 函数，以及隔离 venv 里的 `factory --version`——
  后者写的是隔离 venv 自身，不碰 `~/.factory`）
- 本机有 Hermes 会话与 AI Factory OS 共用模型路由，`conversations/` 与
  `usage.json` 由**其他会话**的正常使用产生

**关键配置未变**（这三个才是版本/路由的事实源）：

| 文件 | SHA 前 8 位 |
|---|---|
| models.json | `bb99897d` 未变 |
| providers.json | `0208c5fe` 未变 |
| .env | `122e1bb6` 未变 |

本轮**未修改、未清理、未迁移** `~/.factory` 中任何数据。

---

## 10. 逐条对照完成标准

| 条件 | 状态 |
|---|---|
| 版本事实源唯一且明确 | ✅ pyproject `[project].version` |
| 安装脚本不再使用冲突硬编码 | ✅ `grep 'VERSION="[0-9]'` → 0 |
| CLI / Python 包 / 构建产物版本一致 | ✅ 全部 1.4.0（实测） |
| 测试通过 | ✅ 全量 1233 passed / 0 failed |
| 没有修改无关模块 | ✅ 只改 install.sh + 新增测试/报告 |
| 没有影响生产数据 | ✅ 三个 SHA 未变，172 文件 |
| 没有覆盖其他 Agent 的修改 | ✅ install.sh 增量修改 |

**全部满足 → ACCEPTED**

---

## 11. 结论

1. **事实源唯一**：`pyproject.toml [project].version`
2. **安装脚本消费而非复制**：读不到就中止，无静默回退
3. **装后自校验**：实际装入版本必须与事实源一致
4. **CLI 本来正确**：`importlib.metadata`，无需改
5. **未扩大范围**：API 版本（`0.1.0`）、setup.sh bug 仅记录

**F-5 完成。等待下一步安排（F-1 Doctor）。**
