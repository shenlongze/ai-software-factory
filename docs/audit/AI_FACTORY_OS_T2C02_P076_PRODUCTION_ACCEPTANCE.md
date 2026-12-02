# AI Factory OS — T2-C-02 P-076 生产实测验收

> 日期：2026-11-22 · 版本 v1.4.0
> 性质：**独立实测验收**。未修改 Codex 的任何代码；未 commit/push。
> 结论：**ACCEPTED**

---

## 1. 验收范围

只验收 **P-076：`build_command` 从未生成 ⇒ 项目基线永久 unavailable**。

不涉及 API、Plugin Kernel、MCP、Capability Contract 或其他问题。

---

## 2. 保护状态

| 项 | 执行前 | 执行后 | 状态 |
|---|---|---|---|
| HEAD | `1b436056` | `1b436056` | 未变 |
| branch | main | main | 未变 |
| stash | 0 | 0 | 未变 |
| modified / untracked | 267 / 54 | 267 / 54 | 未变（未产生新修改） |
| `models.json` SHA | `bb99897d…` | `bb99897d…` | **未变** |
| `providers.json` SHA | `0208c5fe…` | `0208c5fe…` | **未变** |
| `.env` SHA | `122e1bb6…` | `122e1bb6…` | **未变** |
| 生产 `ops/` | 不存在 | 不存在 | **未变** |
| 生产 projects 数 | 2 | 2 | **未变** |

**未执行**：git reset / clean / stash / checkout / restore / commit / push。
未触碰生产 `~/.factory`（只读 sha256 校验）。

---

## 3. Codex 修改核查（读取，未修改）

### 3.1 实际改动文件（比任务描述多 2 个）

| 文件 | 状态 | 说明 |
|---|---|---|
| `services/execution/kernel/project_adoption.py` | M | **+520 行**，核心检测逻辑 |
| `services/organization/project_adoption.py` | M | +66 行，写回与 baseline 传参 |
| `services/organization/artifact.py` | M | +12 行 |
| `services/organization/artifact_contract.py` | M | ⚠ **未在任务描述中提及** |
| `services/organization/artifact_lifecycle.py` | M | ⚠ **未在任务描述中提及** |
| `scripts/test_p076_build_test_command.py` | 新增 | 20 项测试 |

> 额外两个文件属同一改动批次（diff 为格式/导入整理），不影响 P-076 语义。

### 3.2 核心实现要点（代码证据）

**五种状态常量**（`project_adoption.py:53-56`）
```python
COMMAND_NOT_REQUIRED     = "not_required"      # 项目声明无需构建
COMMAND_NOT_CONFIGURED   = "not_configured"    # 没有声明测试命令
COMMAND_CONFIG_MISSING   = "missing_config"    # 应有配置缺失/损坏
COMMAND_UNRECOGNIZED     = "unrecognized"      # 无法识别
COMMAND_CONFIGURED       = "configured"        # （第52行）识别成功
```

**Node 检测只认 scripts，不补默认值**（`_detect_node_build:357-389`）
```python
raw = scripts.get("build")
if isinstance(raw, str) and raw.strip():
    return _command_detection(COMMAND_CONFIGURED, "npm run build",
                              source="package.json#scripts.build", ...)
```

**空命令硬防护**（`_run_command:761-773`）
```python
normalized = "" if command is None else str(command).strip()
if not normalized:
    result.update(status="unavailable", output_head="empty command refused")
    return result          # ← 绝不进入 subprocess
```

**测试占位符识别**（`_detect_node_test:404-409`）
```python
if "no test specified" in lowered and "exit 1" in lowered:
    return _command_detection(COMMAND_NOT_CONFIGURED, reason="... npm's default placeholder")
```

**显式命令优先**（`organization/project_adoption.py:300-315`）
```python
explicit_build = "" if build_command is None else str(build_command).strip()
if explicit_build:
    build_detection = {"status": "configured", "command": explicit_build,
                       "source": "explicit build_command", ...}
```

---

## 4. 实测方法

- **隔离 root**：`/tmp/t2c02-<ts>/root`（独立 `org/`、`ops/`、`audit/`）
- **真实 CLI**：`apps.cli.main.main(['--root', <iso>, 'create', 'project', ...])`
- **真实项目**：`/tmp/t2c02-<ts>/src/` 下自建 7 个临时副本（**未操作用户原始项目**）
- **真实执行**：baseline 实际跑 `npm run build` / `npm test`，产物落盘

---

## 5. 验收结果

### 5.1 有 build/test 脚本 → 命令正确识别并**真实执行**

项目 `node-full`（`scripts: {build: "node build.js", test: "node test.js"}`）：

```
analysis.build_command       = 'npm run build'
analysis.build_command_status= configured
analysis.build_command_source= package.json#scripts.build
analysis.test_command        = 'npm test'
analysis.test_command_status = configured

baseline.build = {"command":"npm run build","returncode":0,"status":"passed",
                  "output_head":"build done\nnpm notice run node-full@1.0.0 build"}
baseline.test  = {"command":"npm test","returncode":0,"status":"passed",
                  "passed":3,"failed":0,
                  "output_head":"tests: 3 passed, 0 failed"}
```

**真实产物验证**（不是"命令返回 0"就算过）：
```
$ ls dist/
out.txt
$ cat dist/out.txt
BUILT-OK
```

⇒ build 脚本**真的执行了**，产物真的落盘。

### 5.2 无 build/test 脚本 → 状态正确

| 项目 | 特征 | build_status | test_status |
|---|---|---|---|
| `node-noscripts` | `scripts: {}`，无构建工具 | **not_required** | **not_configured** |
| `node-empty` | `scripts.build: ""`，test 是 npm 占位符 | **missing_config** | **not_configured** |
| `node-broken` | package.json JSON 损坏 | **missing_config** | **missing_config** |
| `node-tsconfig` | 有 tsconfig.json + typescript，无 scripts.build | **missing_config** | **not_configured** |

**reason 文本**（可诊断）：
```
node-noscripts: "package.json declares no build script and no build tooling"
node-empty    : "package.json scripts.build is empty or not a string"
node-broken   : "package.json unreadable: Expecting value: line 1 column 10 (char 9)"
node-tsconfig : "no scripts.build but build tooling is present (tsconfig.json)"
              test: "package.json scripts.test is npm's default placeholder (no tests configured)"
```

**所有 4 个场景 `exit_code = 0`** —— 不崩溃。

### 5.3 显式命令优先

| 项目 | 场景 | `Project.build_command` | `analysis.build_command` | baseline 实际执行 |
|---|---|---|---|---|
| `explicit` | 项目无 build 脚本，显式给命令 | `echo EXPLICIT-BUILD` | `''`（not_required） | `echo EXPLICIT-BUILD` ✓ |
| `override` | 项目有 `npm run build`，显式覆盖 | `echo OVERRIDE-BUILD` | `npm run build`（configured） | `echo OVERRIDE-BUILD` ✓ |

baseline 输出：
```
badcmd 之外：baseline.build.command='echo EXPLICIT-BUILD'  status=passed  out='EXPLICIT-BUILD'
            baseline.build.command='echo OVERRIDE-BUILD'  status=passed  out='OVERRIDE-BUILD'
```

**三层职责清晰**：`Project.*_command` = 生效值，`analysis.*_command` = 检测值，
`baseline.*.command` = 实际执行值。三者都真实落盘。

### 5.4 错误配置 / 空命令 / 命令不存在 → 不崩溃、不伪装成功

| 场景 | 显式命令 | 结果 | 判定 |
|---|---|---|---|
| 命令不存在 | `no-such-binary-xyz --flag` | `status=unavailable`，`output_head="command not found: no-such-binary-xyz"` | ✓ 不崩、不伪装 |
| 命令失败 | `node -e "process.exit(1)"` | `status=failed`，`returncode=1` | ✓ 不伪装 passed |
| 空字符串命令 | `"   "` | `status=not_required`（回落检测），`command=''` | ✓ 未当 configured |
| 损坏 package.json | — | `status=missing_config`，`returncode=null` | ✓ 不崩 |

**关键证据**：所有非执行路径的 `returncode` 都是 `null`、`command` 都是 `''`，
证明**空命令从未进入 subprocess**。

### 5.5 Project 持久化字段与 baseline 一致

`node-full`：
```
analysis.build_command  = 'npm run build'   status=configured
baseline.build.command  = 'npm run build'   status=passed
                                      ↑ 一致 ✓
```

`override`：
```
Project.build_command   = 'echo OVERRIDE-BUILD'
baseline.build.command  = 'echo OVERRIDE-BUILD'   ↑ 一致 ✓
```

### 5.6 其他语言支持未破坏

| 项目 | 结果 |
|---|---|
| Python（`pyproject.toml` + `main.py`） | `build_status=passed`（走 `syntax_check_python` 兜底，`command=None`），`test_status=not_configured` |
| Go（`go.mod` + `main.go`，本机无 go 工具链） | `build_status=unavailable`，不崩溃 |

---

## 6. Codex 测试与全量回归

```
scripts/test_p076_build_test_command.py   20 passed
全量 scripts/                             775 passed / 0 failed   (117.97s)
```

与 T2-B-03 基线（755）对照：**+20 = Codex 新增**，无失败、无跳过。

---

## 7. 泄漏与副作用检查

| 检查项 | 结果 |
|---|---|
| 孤儿进程 | `ps` 全量扫描无 `node build.js` / `node test.js` 残留 ✓ |
| 生产 `~/.factory` | SHA 三项未变，`ops/` 不存在，projects 仍 2 个 ✓ |
| 隔离 root 数据 | 12 个项目全部落在 `/tmp/t2c02-*/root` ✓ |
| 用户原始项目 | 未触碰（全部是自建临时副本）✓ |
| 临时文件 | `/tmp/t2c02-*` 为本次实测产物，已记录待清理 |

**关于 `node-full/dist/`**：这是 baseline **真实执行 `npm run build` 产生**的产物，
不是测试污染——它恰恰证明了命令真的跑了。

---

## 8. 结论

### **ACCEPTED**

**判定依据（逐条对应原问题）**

| P-076 原症状 | 实测结果 |
|---|---|
| `build_method` 识别出但 `build_command` 从未生成 | ✅ `build_command='npm run build'`，`status=configured`，带 `source` |
| baseline 报 `'NoneType' object is not callable` | ✅ 不再出现；无命令时返回结构化状态 |
| 项目基线永久 `unavailable` | ✅ 有脚本→真实执行 passed；无脚本→`not_required`/`not_configured` 精确区分 |

**五态语义全部实测成立**：
```
configured      → node-full（真实执行通过）
not_required    → node-noscripts（无构建需求）
not_configured  → node-noscripts.test / node-empty.test（无测试）
missing_config  → node-broken / node-tsconfig / node-empty.build
unrecognized    → 未实测触发（需无法归类的项目清单，本轮未构造）
```

⚠ **`unrecognized` 状态本轮未在真实项目中触发** —— 代码里有该分支，
但需要"有项目清单但无法归类"的罕见场景。这是**部分未覆盖**，不影响 P-076 核心判定
（该状态是兜底，不是主路径）。

---

## 9. 遗留观察（非阻断）

1. **`override` 场景下 `analysis.test_command` 仍是 `npm test`**（来自检测），
   而 `Project.test_command` 也是 `npm test` —— 这正确，因为 test 未被显式覆盖。
   仅记录：detection 与 explicit 的优先级只体现在 `Project.*_command` 和 baseline。
2. **额外改动 2 个文件**（`artifact_contract.py`、`artifact_lifecycle.py`）未在任务描述中，
   属同一批次；diff 为导入/格式整理，未影响 P-076 行为。
3. **`unrecognized` 无实测样本**（见 §8 注）。

---

## 10. 下一步建议

P-076 可以关闭。**不建议**继续扩展本轮范围。

若要补 `unrecognized` 的覆盖，可构造一个"有 `Makefile` 但无标准脚本、语言也识别不出"的项目做补充验证 ——
但这是边缘场景，优先级低于当前 OPEN 的 P-085（SKILL.md 嵌套解析）和 P-086（并行注册表）。

---

## 附：实测命令可复现

```bash
W=/tmp/t2c02-<ts>
mkdir -p $W/root
# 场景1
cd $W/src/node-full && npm run build   # 产出 dist/out.txt = BUILT-OK

# 登记（真实 CLI）
python -c "import sys;sys.path.insert(0,'.');sys.path.insert(0,'src')
from apps.cli.main import main
main(['--root','$W/root','create','project','--name','node-full',
      '--repo-path','$W/src/node-full','--json'])"

# 验证持久化
python -c "import json;
a=json.load(open('$W/root/org/project_analyses.json'))['project_analyses'];
print(list(a.values())[0]['payload']['build_command'])"
```
