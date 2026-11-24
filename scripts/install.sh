#!/usr/bin/env bash
# ============================================================================
# AI Software Factory — 一键安装/部署脚本 (S10-074)
#
# 用法:
#   ./install.sh                         # 源码目录内运行: 构建 wheel → venv → 安装 → 验证
#   ./install.sh --wheel x.whl           # 指定 wheel 安装
#   ./install.sh --dir ~/factory-venv    # 指定安装目录 (默认 $HOME/factory-venv)
#   ./install.sh --init                  # 安装后自动初始化 (LLM 配置)
#   ./install.sh --provider deepseek     # init 时指定 Provider
#   ./install.sh --deploy                # 安装 + init + start + health 全自动部署
#
# 环境变量:
#   DEEPSEEK_API_KEY / ANTHROPIC_API_KEY / OPENAI_API_KEY — init 时使用 (env 引用, 不落明文)
# ============================================================================
set -euo pipefail

# ---- 参数 ----
INSTALL_DIR="${INSTALL_DIR:-$HOME/factory-venv}"
WHEEL=""
DO_INIT=0
DO_DEPLOY=0
PROVIDER=""
DATA_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --wheel) WHEEL="$2"; shift 2 ;;
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --init) DO_INIT=1; shift ;;
    --deploy) DO_INIT=1; DO_DEPLOY=1; shift ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --help|-h)
      grep '^#' "$0" | head -20 | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "未知参数: $1 (--help 查看用法)"; exit 2 ;;
  esac
done

PYTHON="${PYTHON:-}"

# ---- 版本事实源：pyproject.toml [project].version（唯一权威） ----
# ★ 2026-11-23（F-5）: 原实现硬编码 `VERSION="1.1.15"`，而 pyproject 已是 1.4.0
#   ⇒ 安装横幅与实际安装的包版本长期不符，且发版时要手工同步第四处（易漏）。
#   现在改为**从唯一事实源读取**；读不到就明确报错，**不得**退回任何过时默认值
#   （静默退回会让用户以为装的是那个版本，比报错更危险）。
_pyproject_version() {
  local pp="$1"
  [[ -f "$pp" ]] || return 1
  "$PYTHON" - "$pp" <<'PY'
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11（本脚本要求 >=3.12，仅作兜底）
    tomllib = None

path = sys.argv[1]
try:
    if tomllib is not None:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        ver = (data.get("project") or {}).get("version") or ""
    else:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        m = re.search(r'(?ms)^\[project\].*?^version\s*=\s*"([^"]+)"', text)
        ver = m.group(1) if m else ""
except Exception as exc:  # noqa: BLE001
    sys.stderr.write(f"  ✗ 读取 pyproject.toml 失败: {type(exc).__name__}: {exc}\n")
    sys.exit(1)

if not ver:
    sys.stderr.write("  ✗ pyproject.toml 中未找到 [project].version\n")
    sys.exit(1)
print(ver)
PY
}

echo "══════════════════════════════════════════════"
echo "  AI Software Factory 一键安装"
echo "══════════════════════════════════════════════"

# Python 检查提前到版本读取之前（读 pyproject 需要 Python）

# ---- 0. Python 检查 (自动找 ≥3.12) ----
echo "[1/6] 检查 Python ..."
if [[ -z "$PYTHON" ]]; then
  for cand in python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      PYTHON="$cand"
      break
    fi
  done
fi
[[ -z "$PYTHON" ]] && { echo "  ✗ 未找到 Python — 请先安装 Python ≥3.12 (macOS: brew install python@3.12)"; exit 1; }
if ! $PYTHON -c "import sys; assert sys.version_info >= (3, 12)" 2>/dev/null; then
  echo "  ✗ $PYTHON 版本过低: $($PYTHON --version) — 需要 ≥ 3.12"
  echo "    提示: brew install python@3.12 后重试, 或用 PYTHON=/path/to/python3.12 ./install.sh"
  exit 1
fi
echo "  ✓ $($PYTHON --version)"

# ---- 版本读取（必须在 Python 就绪之后；SRC_ROOT 稍后计算，这里先探测） ----
SCRIPT_DIR_EARLY="$(cd "$(dirname "$0")" && pwd)"
SRC_ROOT_EARLY="$(cd "$SCRIPT_DIR_EARLY/.." && pwd)"

# 只在"源码安装"场景需要版本（--wheel 时以 wheel 自身元数据为准）
if [[ -z "$WHEEL" ]]; then
  if ! VERSION="$(_pyproject_version "$SRC_ROOT_EARLY/pyproject.toml")"; then
    echo ""
    echo "  ✗ 无法确定安装版本 — 已中止"
    echo "    版本唯一事实源: $SRC_ROOT_EARLY/pyproject.toml 的 [project].version"
    echo "    请修复该文件，或用 ./install.sh --wheel <已构建的 .whl> 指定安装包"
    exit 1
  fi
  echo "  ✓ 版本 (来自 pyproject.toml): v$VERSION"
fi

# ---- 1. 准备 wheel ----
echo "[2/6] 准备安装包 ..."
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"   # 脚本在 scripts/ → 仓库根
TMP_WHEEL_DIR=""
if [[ -n "$WHEEL" ]]; then
  WHEEL_PATH="$(cd "$(dirname "$WHEEL")" && pwd)/$(basename "$WHEEL")"
  [[ -f "$WHEEL_PATH" ]] || { echo "  ✗ wheel 不存在: $WHEEL_PATH"; exit 1; }
  echo "  使用指定 wheel: $(basename "$WHEEL_PATH")"
elif [[ -f "$SRC_ROOT/pyproject.toml" ]]; then
  echo "  从源码构建 (${SRC_ROOT}) ..."
  TMP_WHEEL_DIR="$(mktemp -d)"
  "$PYTHON" -m pip wheel "$SRC_ROOT" --no-deps -q -w "$TMP_WHEEL_DIR"
  WHEEL_PATH="$(ls "$TMP_WHEEL_DIR"/*.whl | head -1)"
  echo "  构建完成: $(basename "$WHEEL_PATH")"
else
  echo "  ✗ 未指定 --wheel 且当前目录不是源码仓库"
  echo "    用法: ./install.sh --wheel <ai_software_factory-*.whl>"
  exit 1
fi

# ---- 2. 创建 venv + 安装 ----
echo "[3/6] 创建独立环境 + 安装 ..."
if [[ -x "$INSTALL_DIR/bin/python" ]]; then
  echo "  ⚠️ 已存在 $INSTALL_DIR — 直接复用 (升级安装)"
else
  "$PYTHON" -m venv "$INSTALL_DIR"
fi
"$INSTALL_DIR/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 || true
"$INSTALL_DIR/bin/pip" install --quiet "$WHEEL_PATH"
[[ -n "$TMP_WHEEL_DIR" ]] && rm -rf "$TMP_WHEEL_DIR"

# ---- 3. 验证 ----
echo "[4/6] 验证安装 ..."
"$INSTALL_DIR/bin/factory" --version

# ★ 2026-11-23（F-5）: 校验"实际装入包的版本"与"事实源版本"一致。
#   不一致说明 wheel 与 pyproject 脱节（例如用了旧 wheel）⇒ 明确报错，
#   不静默放过（那正是本次要消灭的问题形态）。
# ★ 用 -I（隔离模式）+ 切到中立目录，避免 cwd 里的 *.egg-info 抢答版本。
#   实测踩到：在源码目录里跑时，cwd 的 ai_software_factory.egg-info 会覆盖
#   已安装 wheel 的 dist-info，读到一个**并非实际装入**的版本（误报不一致）。
INSTALLED_VERSION="$(cd / && "$INSTALL_DIR/bin/python" -I -c \
  'from importlib.metadata import version; print(version("ai-software-factory"))' 2>/dev/null || echo "")"
if [[ -z "$INSTALLED_VERSION" ]]; then
  echo "  ✗ 无法读取已安装包的版本元数据 — 安装可能不完整"
  exit 1
fi
if [[ -z "$WHEEL" && -n "${VERSION:-}" && "$INSTALLED_VERSION" != "$VERSION" ]]; then
  echo "  ✗ 版本不一致: 事实源(pyproject)=$VERSION / 实际装入=$INSTALLED_VERSION"
  echo "    wheel 与源码版本脱节（是否用了缓存的旧 wheel？）"
  exit 1
fi
if [[ -z "$WHEEL" ]]; then
  echo "  ✓ 已安装版本: v$INSTALLED_VERSION (与 pyproject 事实源一致)"
else
  echo "  ✓ 已安装版本: v$INSTALLED_VERSION (来自指定 wheel)"
fi

# ---- 4. PATH 提示 ----
echo "[5/6] PATH 配置提示"
if command -v factory >/dev/null 2>&1; then
  echo "  ✓ factory 已在 PATH 中"
else
  SHELL_RC="$HOME/.zshrc"
  [[ "$(basename "$SHELL")" == "bash" ]] && SHELL_RC="$HOME/.bashrc"
  if ! grep -q "factory-venv/bin" "$SHELL_RC" 2>/dev/null; then
    echo "  ➜ 把 factory 加入 PATH (下次终端生效):"
    echo "      echo 'export PATH=\"$INSTALL_DIR/bin:\$PATH\"' >> $SHELL_RC"
    echo "  ➜ 或本次终端直接使用: $INSTALL_DIR/bin/factory"
  fi
fi

# ---- 5. 初始化 / 部署 ----
if [[ "$DO_INIT" == "1" || "$DO_DEPLOY" == "1" ]]; then
  echo "[6/6] 初始化 ..."
  # ★ P0 修复: 数据根只有一个真入口 = `factory --root <dir>`。
  #   原脚本用 DATA_DIR= 环境变量, 但 factory 不认它 (只有 infra/llm/trace.py 认
  #   FACTORY_DATA_DIR/DATA_DIR, 那是 LLM 留痕单点, 不是数据根) ⇒ 用户以为换了目录,
  #   实际全写进 ~/.factory。现统一成 --root, 且未指定时不传 (用默认 ~/.factory)。
  ROOT_ARGS=()
  [[ -n "$DATA_DIR" ]] && ROOT_ARGS=(--root "$DATA_DIR")
  INIT_ARGS=()
  [[ -n "$PROVIDER" ]] && INIT_ARGS=(--provider "$PROVIDER")
  if [[ "$DO_DEPLOY" == "1" ]]; then
    # 全自动部署: init (非交互) + start --serve + 健康检查
    "$INSTALL_DIR/bin/factory" "${ROOT_ARGS[@]}" init --non-interactive "${INIT_ARGS[@]}" 2>&1 | tail -3 || \
      { echo "  ⚠️ init 失败 (可手动重试: $INSTALL_DIR/bin/factory init)"; }
    PORT="${PORT:-8011}"
    # ★ 真入口是 `start --serve`（原来写的 `start --no-browser` 不存在, argparse 直接报错,
    #   服务从未真正起来）。这里显式 --serve 并带端口。
    "$INSTALL_DIR/bin/factory" "${ROOT_ARGS[@]}" start --serve --no-browser --port "$PORT" >/tmp/factory-serve.log 2>&1 &
    SERVE_PID=$!
    echo "  服务 PID: $SERVE_PID (日志: /tmp/factory-serve.log)"
    H=""
    for _ in $(seq 1 15); do
      # ★ 健康端点是 /api/health（原来是 /health, 永远 404 ⇒ 健康检查形同虚设）
      H=$(curl -s -m 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null) || true
      [[ -n "$H" ]] && break
      sleep 1
    done
    if [[ -n "$H" ]]; then
      echo "  ✓ 健康检查: $H"
    else
      echo "  ✗ 健康检查失败 — 看 /tmp/factory-serve.log（端口 $PORT 是否被占用？）"
    fi
    echo "  ➜ 停止服务: kill $SERVE_PID"
  else
    "$INSTALL_DIR/bin/factory" "${ROOT_ARGS[@]}" init "${INIT_ARGS[@]}" 2>&1 | tail -5
  fi
fi

echo ""
echo "══════════════════════════════════════════════"
echo "  ✅ 安装完成!"
echo "  使用: $INSTALL_DIR/bin/factory"
echo "  快速开始: $INSTALL_DIR/bin/factory    (对话式)"
echo "  自检:     $INSTALL_DIR/bin/factory doctor"
echo "  启动:     $INSTALL_DIR/bin/factory start"
echo "══════════════════════════════════════════════"
