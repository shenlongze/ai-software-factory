#!/usr/bin/env bash
# Clean-environment "really install, really run" check.
#
# Founder's rule: before any release, install the built artifact in a CLEAN env and run it.
# (editable installs hide packaging bugs -- v1.3.1 empty shell, v1.3.2/v1.3.9 missing
#  data file / index.html, both found only by this kind of check.)
#
# Usage: bash scripts/check_wheel.sh [port]
# Any failing check => exit code non-zero => do NOT release.
set -u
PORT="${1:-8096}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d /tmp/checkwheel.XXXXXX)"
PIDFILE="$WORK/serve.pid"
FAIL=0
say() { printf '  %s\n' "$*"; }
ok()  { printf '  [OK] %s\n' "$*"; }
bad() { printf '  [FAIL] %s\n' "$*"; FAIL=1; }

cleanup() {
    if [ -f "$PIDFILE" ]; then
        P="$(cat "$PIDFILE" 2>/dev/null || true)"
        if [ -n "${P:-}" ]; then
            kill "$P" 2>/dev/null || true        # exact PID only -- never kill by pattern
            for _ in 1 2 3 4 5; do               # ★ 等它真退出（最多 5s）✓
                kill -0 "$P" 2>/dev/null || break
                sleep 1
            done
            if kill -0 "$P" 2>/dev/null; then
                kill -9 "$P" 2>/dev/null || true  # 还不退 ⇒ 强杀（仍是精确 PID ✓）
                sleep 1
            fi
            if kill -0 "$P" 2>/dev/null; then
                bad "service DID NOT stop (PID $P) -- 会留孤儿 ✗"
            else
                say "stopped service (exact PID $P, verified ✓)"
            fi
        fi
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

cd "$REPO" || exit 1
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { bad "no $PY (build the repo .venv first)"; exit 1; }

say "1) build wheel"
"$PY" -m pip wheel . -w "$WORK" --no-deps -q || { bad "wheel build failed"; exit 1; }
WHL="$(ls "$WORK"/*.whl 2>/dev/null | head -1)"
if [ -z "$WHL" ]; then bad "no wheel produced"; exit 1; fi
ok "wheel: $(basename "$WHL")"

say "2) install into a clean venv (no repo path involved)"
"$PY" -m venv "$WORK/venv" || { bad "venv creation failed"; exit 1; }
"$WORK/venv/bin/pip" install -q "$WHL" || { bad "install failed"; exit 1; }
ok "installed: $(cd /tmp && "$WORK/venv/bin/factory" -v | head -1)"

say "3) run real commands from the installed artifact"
# ★ 2026-11-25 (T-01 安全收尾)：这里原先**没有 --root**，4 个命令直接读默认
#   root（$HOME/.factory）—— 实测会打开生产 factory.db。必须显式隔离。
CMD_ROOT="$WORK/root"
mkdir -p "$CMD_ROOT"
for C in "project list" "status" "console activity --limit 2" "kanban --limit 1"; do
    if (cd /tmp && FACTORY_ROOT="$CMD_ROOT" \
        "$WORK/venv/bin/factory" --root "$CMD_ROOT" $C >/dev/null 2>&1); then
        ok "factory $C"
    else
        bad "factory $C failed"
    fi
done

say "4) start service and probe two endpoints (/ must be 200 -- catches unpackaged data files)"
# ★ 2026-11-25 (T-01): 原先默认 FACTORY_ROOT=$HOME/.factory —— 未隔离运行时
#   会直接读写**生产数据根**（建库、写审计、动 projects）。CI 与本地验证都不得碰生产。
#
# ★ 关键实测（T-01）：`FACTORY_ROOT` 环境变量**不被采纳** —— 设了它之后
#   `factory status` 仍显示 $HOME/.factory。唯一生效的隔离入口是全局 `--root`。
#   因此这里改用 `--root` 传参，并额外用 FACTORY_ROOT 作双保险（对支持它的子命令生效）。
PROD_ROOT="${HOME}/.factory"
if [ -n "${FACTORY_ROOT:-}" ]; then
    if [ "$(cd "$FACTORY_ROOT" 2>/dev/null && pwd -P || echo "$FACTORY_ROOT")" = \
         "$(cd "$PROD_ROOT" 2>/dev/null && pwd -P || echo "$PROD_ROOT")" ]; then
        bad "FACTORY_ROOT 指向生产根 ($FACTORY_ROOT) -- 拒绝在 check_wheel 中使用生产数据"
        exit 1
    fi
    ISOLATED_ROOT="$FACTORY_ROOT"
else
    ISOLATED_ROOT="$WORK/root"
fi
mkdir -p "$ISOLATED_ROOT"
say "isolated root (--root) = $ISOLATED_ROOT"

# ★ 2026-11-25 (T-01 安全收尾) 探活认证
#
# `/`、`/status`、`/api/trees` 都挂在 protected_router 上，未带 Bearer token 一律 401。
# 原脚本期望 200 却从不带 token —— 它以前"能过"只因默认 root 指向生产
# （那里有既有认证配置）。隔离后必须显式配置认证。
#
# 安全要求（用户裁决）：
#   · 不用时间戳等可预测形式
#   · 用 CSPRNG 生成高熵 token，每次执行重新生成
#   · 仅在隔离测试进程生命周期内有效，不持久化、不写入日志
#   · 保持真实 Bearer 认证 —— 不关闭认证、不绕过授权
#   · 不额外创建 api/auth.json（现有实现提供 FACTORY_API_TOKEN 环境变量方式）
#
# 生成方式：Python secrets（CSPRNG）。失败则退回 /dev/urandom，两者都不可用则中止。
PROBE_TOKEN="$("$PY" - <<'PYTOKEN' 2>/dev/null
import secrets
# 48 字节 → 96 个十六进制字符，远超 MIN_TOKEN_LENGTH(32)，熵足够
print(secrets.token_hex(48))
PYTOKEN
)"
if [ -z "${PROBE_TOKEN:-}" ] && [ -r /dev/urandom ]; then
    PROBE_TOKEN="$(od -An -tx1 -N48 /dev/urandom | tr -d ' \n')"
fi
if [ -z "${PROBE_TOKEN:-}" ]; then
    bad "无法用 CSPRNG 生成探活 token —— 拒绝在无认证情况下做探活"
    exit 1
fi
# ★ 只报告长度与来源，**绝不输出 token 本身**（防泄漏到 CI 日志/终端历史）
say "probe auth: ephemeral Bearer token generated (len=${#PROBE_TOKEN}, CSPRNG, not logged)"

(cd /tmp && exec env \
    FACTORY_ROOT="$ISOLATED_ROOT" \
    FACTORY_API_TOKEN="$PROBE_TOKEN" \
    FACTORY_API_PRINCIPAL_ID="checkwheel-probe" \
    FACTORY_API_PERMISSIONS="api:read" \
    "$WORK/venv/bin/factory" --root "$ISOLATED_ROOT" serve --port "$PORT" \
        >"$WORK/serve.log" 2>&1) &
echo $! > "$PIDFILE"
# ★ 2026-11-25 (T-01)：固定 sleep 7 在新环境首次启动时不够（要建库/建目录/绑端口）。
#   改为**轮询等待端口就绪**，最多 30s，避免依赖固定睡眠时间猜启动速度。
READY=0
for _ in $(seq 1 30); do
    if grep -q "API 已启动\|Uvicorn running\|Application startup complete" "$WORK/serve.log" 2>/dev/null; then
        READY=1
        break
    fi
    sleep 1
done
if [ "$READY" != 1 ]; then
    bad "服务 30s 内未就绪，日志尾部："
    tail -20 "$WORK/serve.log" 2>/dev/null | sed 's/^/      /'
fi
for P in "/" "/status" "/api/trees"; do
    # ★ 修 (T-01)：原写法 `$(curl ... -w '%{http_code}' || echo 000)` 在连接失败时
    #   会得到 "000"+"000"="000000"（curl 自己已输出 000，`|| echo` 又追加一个），
    #   导致错误信息失真。这里只在 curl 返回空时才补 000。
    CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
            -H "Authorization: Bearer $PROBE_TOKEN" \
            "http://127.0.0.1:$PORT$P" 2>/dev/null)"
    [ -n "$CODE" ] || CODE="000"
    if [ "$CODE" = "200" ]; then ok "$P -> HTTP 200"; else bad "$P -> HTTP $CODE (expected 200)"; fi
done

# ★ 2026-11-25 (T-01 安全收尾)：负向验证 —— 认证必须真实生效。
#   如果这里拿到 200，说明认证被绕过/未启用，属于**安全缺陷**，必须报红。
say "4b) negative auth checks (must be rejected)"
for SPEC in "no-token:" "wrong-token:invalid-token-$(printf 'x%.0s' $(seq 1 40))"; do
    LABEL="${SPEC%%:*}"
    TOKEN_VAL="${SPEC#*:}"
    if [ -n "$TOKEN_VAL" ]; then
        NCODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
                 -H "Authorization: Bearer $TOKEN_VAL" \
                 "http://127.0.0.1:$PORT/" 2>/dev/null)"
    else
        NCODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
                 "http://127.0.0.1:$PORT/" 2>/dev/null)"
    fi
    [ -n "$NCODE" ] || NCODE="000"
    if [ "$NCODE" = "401" ]; then
        ok "$LABEL -> HTTP 401 (correctly rejected)"
    else
        bad "$LABEL -> HTTP $NCODE (expected 401 -- 认证可能被绕过！)"
    fi
done

if [ "$FAIL" = 0 ]; then
    say "clean-env install+run: ALL PASS"
    exit 0
fi
say "clean-env install+run: FAILURES ABOVE -- do not release"
exit 1
