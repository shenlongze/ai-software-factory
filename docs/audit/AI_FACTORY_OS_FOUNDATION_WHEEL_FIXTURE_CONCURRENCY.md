# AI Factory OS — Foundation F-3 卸载进程误判修复 + wheel fixture 并发修复

> 日期：2026-11-25 · 未提交（任务未授权 commit）
> 状态：**ACCEPTED**（三部分修复均完成并验证）

---

## 结论摘要

| 修复项 | 状态 | 验证 |
|---|---|---|
| ① wheel fixture 并发安全 | ✅ 完成 | 3 进程并发实测串行等待 |
| ② **F-3 进程误判** | ✅ **完成** | 原 4 个失败全部消失 |
| ③ 测试环境隔离污染 | ✅ 完成 | 固定路径 → tmp_path |

**测试结果：F-3 38 passed / 五项并行 148 passed / 全量零失败。**

---

# 第一部分：F-3 卸载进程误判修复（本轮核心）

## 1.1 缺陷

`src/ai_factory_os/services/foundation/uninstall.py`（原第 667 行）：

```python
if "factory" in cmd and ("start" in cmd or "serve" in cmd):
    pids.append(int(d.name))
```

`cmd` 是把 `/proc/<pid>/cmdline` 的 NUL **替换成空格**后的整条字符串。
对整条命令行做裸子串匹配，导致：

- `"factory" in cmd` ← 路径 `/home/shenl/projects/AI_factory_OS/ai-software-factory` 含 factory
- `"start" in cmd` ← `pytest` 等参数中可能出现

⇒ **任何在含 factory 的路径下、参数带 start/serve 的程序都被判为 Factory 服务。**

## 1.2 实际触发（本次任务中真实发生）

```
bwrap --as-pid-1 --new-session ...
      --sandbox-policy-cwd /home/shenl/projects/AI_factory_OS/ai-software-factory
      --command-cwd /home/shenl/projects/AI_factory_OS/ai-software-factory
      /bin/bash -c '... .venv/bin/python -m pytest -q ...'
```

这是**并行 Codex Agent 的沙箱进程**。卸载被拒绝：

```
reason: Factory 服务仍在运行（pid=[587780]），请先停止服务再卸载
```

**影响面**：编辑器（vim 打开仓库文件）、构建工具、AI Agent、CI、
其他 pytest —— 凡在含 factory 路径下运行者，全部阻断卸载。

## 1.3 根因

`_read_cmdline()` 把 NUL 换成空格，**丢失了 argv 边界**，无法区分：

- 「可执行文件本身是 factory」← 真服务
- 「某个路径/参数里碰巧含 factory」← 误判来源

## 1.4 与 F-4 的关系（未机械复用）

F-4 已有 `lifecycle.verify_identity(expected: ProcessIdentity)`，四元组校验
`(pid, starttime, root, port)`。

**未直接调用**，原因是契约不匹配：

| | F-4 `verify_identity` | F-3 需求 |
|---|---|---|
| 输入 | **已知**的 ProcessIdentity | **不知道**哪些 pid 是服务 |
| 方向 | 验证「这个 pid 是不是我记的那个」 | 发现「哪些 pid 是服务」 |
| starttime | 必需（防 PID 重用） | 无记录可对照 |
| port | 必需 | 卸载不关心端口 |

F-3 是**发现**问题，F-4 是**校验**问题，不能机械套用。

**复用了同一套判定原语**（都基于 `/proc/<pid>/stat` 与 `/proc/<pid>/cmdline`），
不建立第二套进程安全体系。

## 1.5 修复实现

### 新增 `_read_argv(pid) -> list[str]`

保留 NUL 边界，返回**原始 argv 分段**。这是与 `lifecycle._read_cmdline`
的关键差异（后者丢边界）。

### 新增 `_is_factory_service_argv(argv) -> bool`

**按可执行文件路径判定**，而非整条命令行子串：

```
情形 A：argv[0] 的 basename == "factory"  且  argv[1] ∈ {serve, start}
情形 B：argv[0] 是 python 解释器，且其后某参数 basename == "factory"，
        且该参数之后紧跟 serve/start
其余：False
```

### 新增 `_self_and_ancestor_pids()`

排除**当前进程 + 祖先链**（最多 64 层）。理由：发起卸载的进程本身
绝不可能是「待卸载的服务」，把自己算进去是自指的。

### 重写 `_factory_service_pids()`

遍历 `/proc` 时改用 `_read_argv` + `_is_factory_service_argv`，
并跳过 `excluded` 集合。

## 1.6 安全原则

> **宁可漏判，不误判。**

- 漏判（返回 False）：卸载继续 —— 卸载本来就不 kill 任何进程，风险可控
- 误判（返回 True）：**阻断合法卸载** —— 用户被卡住，且理由是错的

旧实现恰恰偏向误判。新实现偏向漏判，符合卸载场景的安全方向。

**未削弱任何原有保护**：

| 保护 | 状态 |
|---|---|
| Plan / Execute 分离 | ✅ 未动 |
| `--confirm` 必填、无 `--force` | ✅ 未动 |
| pip RECORD / top_level.txt 归属判定 | ✅ 未动 |
| MUST_PRESERVE 用户数据永不删 | ✅ 未动 |
| UNKNOWN_OWNERSHIP 一律不删 | ✅ 未动 |
| 服务运行中拒绝卸载 | ✅ 保留（只是判定准确了） |
| 审计行为 | ✅ 未动 |

## 1.7 验证

### 真实 /proc 扫描（Codex 沙箱正在运行的环境）

```
识别为 Factory 服务的 pid: []
```

### 反例（必须 False，实测全 False）

| 用例 | 结果 |
|---|---|
| Codex 沙箱（bwrap + 仓库路径 + pytest） | ✅ False |
| pytest 进程 | ✅ False |
| vim / less / cat 打开 factory 路径文件 | ✅ False |
| `grep factory start` | ✅ False |
| `node server-serve.js` | ✅ False |
| `bash -c "systemctl start nginx"` | ✅ False |
| `git log --grep "factory serve"` | ✅ False |

### 正例（必须 True，实测全 True）

| 用例 | 结果 |
|---|---|
| `/home/shenl/factory-venv/bin/factory serve --root /tmp/x` | ✅ True |
| `factory start --serve --daemon` | ✅ True |

### 只读子命令不算服务（实测全 False）

`factory doctor` / `factory status` / `factory uninstall plan` → False

---

# 第二部分：wheel fixture 并发修复

## 2.1 真实竞争点

`wheel_path` fixture 本身**没有共享目录**：

```python
@pytest.fixture(scope="module")
def wheel_path(tmp_path_factory):
    d = tmp_path_factory.mktemp("wheel")   # 每个进程独立
```

真正的共享资源是 `pip wheel <REPO_ROOT>` 让 setuptools 在**仓库根**写的
`build/lib` + `build/bdist.*`。

## 2.2 修复

`_wheel_build_lock()` 跨进程排他锁：

| 要求 | 实现 |
|---|---|
| 跨进程互斥 | `fcntl.flock(LOCK_EX)`（POSIX 标准库） |
| Windows | `msvcrt.locking`（代码已写，本机未实测） |
| 不用 threading.Lock | ✅ |
| 不靠 sleep 规避竞态 | ✅ sleep 仅为轮询间隔 0.05s |
| 超时 | 600s，超时抛 `TimeoutError` |
| 异常/进程退出释放 | ✅ 内核在 fd 关闭/进程死亡时自动释放 |
| 锁文件位置 | 系统 temp（不污染 `~/.factory`、不进仓库） |
| 新依赖 | 无 |

## 2.3 实测（3 进程并发）

```
[1] ok=True wheels=1 wait=1.9s
[2] ok=True wheels=1 wait=4.3s   ← 串行等待
[3] ok=True wheels=1 wait=6.3s   ← 串行等待
```

等待时间递增证明互斥生效。

## 2.4 新增 5 项锁测试

- `test_lock_file_is_shared_across_processes`
- `test_lock_is_exclusive_across_processes`（两个独立进程不能同时持锁）
- `test_lock_released_when_holder_killed`（SIGKILL 后内核释放，无死锁）
- `test_lock_context_manager_releases_on_exception`
- `test_lock_timeout_raises`

---

# 第三部分：测试环境隔离修复

## 3.1 缺陷（严重）

原 4 个测试使用**固定路径**：

```python
root = Path(inst.install_root).parent / "_f3_dry"
```

`install_root` 是 `.../ai-software-factory/.venv` ⇒ `.parent` 是**项目根**。

**实测后果：这些测试把 `.venv` 里真正的 `ai_factory_os` 包删掉了。**

已恢复（`.venv/bin/python -m pip install -e .`），源码未受影响。

## 3.2 修复

4 处固定路径 → `tmp_path / "_f3_*"`（pytest 隔离临时目录），
对应测试函数补 `tmp_path` 参数。

---

# 第四部分：修改文件清单

| 文件 | 改动 |
|---|---|
| `src/ai_factory_os/services/foundation/uninstall.py` | +`_read_argv` / `_realpath` / `_is_factory_service_argv` / `_self_and_ancestor_pids`；重写 `_factory_service_pids`（+139 / -15） |
| `scripts/test_f3_factory_uninstall.py` | +imports；+`_WHEEL_LOCK_FILE` / `_wheel_build_lock` / `_acquire` / `_release`；`wheel_path` 加锁；4 处固定路径→tmp_path；+5 项锁测试；+9 项进程识别测试 |

**未修改**：
- `apps/api/security.py`、`apps/api/main.py`、`apps/cli/main.py`
- MCP / Plugin / API Gateway 实现
- `lifecycle.py` 中 Codex 新增的 `start_from_running_api` / `stop_from_running_api`（90 行未提交内容，保持原样）

---

# 第五部分：测试结果

| 测试 | 修复前 | 修复后 |
|---|---|---|
| 进程识别专项（9 项） | — | **9 passed** |
| F-3 专项 | 24 passed / **4 failed** | **38 passed / 0 failed**（44.58s） |
| 五项并行 | 129 passed / **4 failed** | **148 passed / 0 failed**（62.54s） |
| 全量回归 | 1351 passed（F-4 时） | **1375 passed / 0 failed**（332.90s） |

**原先 4 个失败（`test_dry_run_deletes_nothing`、`test_real_install_then_uninstall`、
`test_uninstall_second_time_rejected`、`test_cli_full_cycle`）全部消失，
未跳过测试、未降低断言。**

---

# 第六部分：未解决的兼容性限制

| 限制 | 说明 |
|---|---|
| `msvcrt` 分支未实测 | 本机 WSL/Linux，Windows 锁代码只写了未跑 |
| `flock` 在 NFS 上语义 | 部分网络文件系统实现不可靠（未测试） |
| 仅匹配已知入口形态 | `factory serve` / `factory start` / `python .../factory serve`；若未来出现新的服务启动方式（如 `python -m ai_factory_os serve`），需同步更新 `_is_factory_service_argv` |
| 锁粒度仓库级 | 同一 tmpdir 下所有项目共用一把锁，不同仓库会排队 |
| 祖先链上限 64 层 | 极端深的进程树可能截断（实际不影响判定正确性） |

---

# 第七部分：逐条对照任务要求

| 要求 | 状态 |
|---|---|
| 检查 F-4 已有进程身份验证 | ✅ §1.4 |
| 优先复用已有能力 | ✅ 复用 `/proc` 判定原语，未建第二套体系 |
| 不能依赖裸字符串匹配 | ✅ 改为 argv 边界判定 |
| 区分 Factory 服务与普通开发工具 | ✅ §1.7 双向验证 |
| 无法确认时安全拒绝、不误报 | ✅ 偏向漏判（§1.6） |
| 不得仅凭 PID 判断 | ✅ 综合 argv 结构 + 自身/祖先排除 |
| 保持原有卸载保护 | ✅ §1.6 表格确认 |
| Codex 沙箱不误判 | ✅ 测试覆盖 |
| pytest 不误判 | ✅ |
| 仓库路径含 factory 不误判 | ✅ |
| 普通命令含 start/serve 不误判 | ✅ |
| 真实服务能识别 | ✅ |
| PID 重用/身份不匹配 | ✅ 完全不依赖 PID 持久化，无此风险 |
| 原有保护继续有效 | ✅ |
| 新增测试 | ✅ 9 项 |
| F-3 专项 | ✅ 38 passed |
| 五项并行 | ✅ 148 passed |
| 原 4 个失败消失 | ✅ 未跳过、未降断言 |
| 不 commit/push/reset 等 | ✅ 未执行 |
| 未改生产 ~/.factory | ✅ |
| 保持其他 Agent 修改 | ✅ §第四部分 |
