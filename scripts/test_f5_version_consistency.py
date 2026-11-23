"""F-5 专项：版本事实源一致性。

## 缺陷

`scripts/install.sh` 硬编码 `VERSION="1.1.15"`，而 `pyproject.toml` 是 `1.4.0`。
安装横幅与实际安装的包版本长期不符，且发版要手工同步第四处（易漏）。

## 事实源裁决

| 位置 | 角色 | 说明 |
|---|---|---|
| `pyproject.toml [project].version` | **唯一权威** | Python 打包标准元数据 |
| 包元数据 (`importlib.metadata`) | 派生 | 由构建过程从 pyproject 生成 |
| `factory --version` | 派生 | 读 `importlib.metadata.version(...)` |
| `scripts/install.sh` | **消费** | 改为从 pyproject 读取 |

## 契约

1. 安装脚本不得保留与项目版本冲突的硬编码
2. 读取失败必须明确报错，**不得静默退回**过时版本
3. 实际装入版本必须与事实源一致，否则安装失败
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"


def _pyproject_version() -> str:
    """从 pyproject.toml 读 [project].version（用 tomllib，标准库）。"""
    import tomllib

    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    return str(data["project"]["version"])


# ============================================================ A. 版本一致性


def test_pyproject_declares_static_version() -> None:
    """版本必须是静态声明（不是 dynamic），否则安装脚本无法可靠读取。"""
    import tomllib

    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    assert "version" in data["project"], "[project].version 必须静态声明"
    assert "version" not in (data.get("project") or {}).get("dynamic", [])


def test_package_metadata_matches_pyproject() -> None:
    """★ 已安装包的元数据必须等于 pyproject 版本。"""
    from importlib.metadata import version

    assert version("ai-software-factory") == _pyproject_version()


def test_cli_version_output_matches_pyproject() -> None:
    """★ `factory --version` 输出必须与事实源一致。"""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    sys.path.insert(0, str(REPO_ROOT))

    out = subprocess.run(
        [sys.executable, "-c",
         ("import sys; sys.path.insert(0,'src'); sys.path.insert(0,'.');"
          "from apps.cli.main import main; main(['--version'])")],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert f"v{_pyproject_version()}" in out.stdout, out.stdout


# ============================================================ 无硬编码冲突


def test_install_sh_has_no_hardcoded_version() -> None:
    """★ 安装脚本不得再硬编码项目版本号。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    # 形如 VERSION="1.2.3" 的赋值
    bad = re.findall(r'^\s*VERSION="(\d+\.\d+\.\d+)"', text, re.MULTILINE)
    assert not bad, f"install.sh 仍硬编码版本: {bad}"


def test_install_sh_reads_from_pyproject() -> None:
    """安装脚本必须引用 pyproject.toml 作为事实源。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "pyproject.toml" in text
    assert "_pyproject_version" in text, "应通过函数从 pyproject 读取"


def test_install_sh_no_silent_fallback() -> None:
    """★ 读不到版本必须 exit，不得退回默认值。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    # 找到版本读取块，确认包含失败退出
    idx = text.find("_pyproject_version")
    assert idx > 0
    block = text[idx: text.find("# ---- 1. 准备 wheel ----", idx)]
    assert "exit 1" in block, "版本读取失败必须中止安装"


def test_install_sh_verifies_installed_version() -> None:
    """★ 安装后必须校验实际装入版本与事实源一致。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "INSTALLED_VERSION" in text
    assert "importlib.metadata" in text


# ============================================================ 版本读取函数行为


@pytest.mark.parametrize("content,expect_ok", [
    ('[project]\nname = "x"\nversion = "9.9.9"\n', True),
    ('[project]\nname = "x"\n', False),
    ("", False),
])
def test_version_extraction_from_toml(tmp_path: Path, content: str,
                                      expect_ok: bool) -> None:
    """版本提取：有 version 成功，无 version 失败（不返回空串/默认值）。"""
    import tomllib

    data = tomllib.loads(content)          # 空字符串是合法 TOML（空文档）
    ver = (data.get("project") or {}).get("version") or ""
    assert bool(ver) is expect_ok, f"ver={ver!r}"


def test_shell_function_rejects_missing_version(tmp_path: Path) -> None:
    """★ 真实执行 install.sh 的版本函数：无 version 必须非零退出。"""
    bad = tmp_path / "pyproject.toml"
    bad.write_text('[project]\nname = "x"\n', encoding="utf-8")

    script = f'''
source <(sed -n "/^_pyproject_version()/,/^}}/p" "{INSTALL_SH}")
PYTHON={sys.executable}
_pyproject_version "{bad}"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode != 0, f"应失败但返回 0: {out.stdout}"
    assert not out.stdout.strip() or out.stdout.strip() == "", (
        f"失败时不得输出伪版本: {out.stdout!r}")


def test_shell_function_returns_real_version() -> None:
    """★ 真实执行 install.sh 的版本函数：返回与 pyproject 相同的版本。"""
    script = f'''
source <(sed -n "/^_pyproject_version()/,/^}}/p" "{INSTALL_SH}")
PYTHON={sys.executable}
_pyproject_version "{PYPROJECT}"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == _pyproject_version()


def test_install_sh_syntax_valid() -> None:
    """安装脚本语法必须有效。"""
    out = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr


# ============================================================ 文档一致性


def test_readme_version_matches_pyproject() -> None:
    """README 当前版本应与 pyproject 一致（历史版本记录不在此列）。"""
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert _pyproject_version() in text, "README 未提及当前版本"


def test_changelog_top_entry_matches_pyproject() -> None:
    """CHANGELOG 顶部条目应为当前版本（更早的是历史记录，不要求改）。"""
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^## \[v?([\d.]+)\]", text, re.MULTILINE)
    assert m, "CHANGELOG 找不到版本条目"
    assert m.group(1) == _pyproject_version(), (
        f"CHANGELOG 顶部 {m.group(1)} != pyproject {_pyproject_version()}")
