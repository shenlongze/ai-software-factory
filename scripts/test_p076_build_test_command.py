"""P-076 回归测试 — Build/Test 命令识别、生成与 Baseline 空命令处理。

守的边界:
- 命令只来自项目真实配置 (package.json scripts / 清单文件), 不补固定默认命令;
- 区分 configured / not_required / not_configured / missing_config / unrecognized;
- 空命令 (含 None) 永不传给执行器, 也不伪装成 passed;
- 注册链路把识别出的命令写回 Project, 并交给 run_baseline 真执行;
- Python 语法兜底与显式命令等既有行为不回归。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ai_factory_os.services.execution.kernel import project_adoption as PA
from ai_factory_os.services.organization.project_adoption import (
    ProjectAdoption,
)
from ai_factory_os.services.organization.projects import ProjectStore


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def _package(root: Path, data: dict | None = None, *, raw: str | None = None) -> None:
    text = raw if raw is not None else json.dumps(data or {}, ensure_ascii=False)
    (root / "package.json").write_text(text, encoding="utf-8")


def _fake_npm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text("#!/bin/sh\nprintf 'fake npm %s\\n' \"$*\"\nexit 0\n", encoding="utf-8")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


def _adoption(tmp_path: Path) -> ProjectAdoption:
    return ProjectAdoption(ProjectStore(tmp_path / "root" / "org"))


# ------------------------------------------------------------------ 识别/生成


def test_npm_build_script_generates_command(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"build": "tsc -p ."}})

    detected = PA.detect_build_command(root, "javascript")
    assert detected["status"] == PA.COMMAND_CONFIGURED
    assert detected["command"] == "npm run build"
    assert detected["source"] == "package.json#scripts.build"

    analysis = PA.analyze_project(root)
    assert analysis["build_command"] == "npm run build"
    assert analysis["build_command_status"] == PA.COMMAND_CONFIGURED


def test_npm_without_build_script_is_not_required(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"start": "node index.js"}})

    detected = PA.detect_build_command(root, "javascript")
    assert detected["status"] == PA.COMMAND_NOT_REQUIRED
    assert detected["command"] == ""
    assert "no build script" in detected["reason"]


def test_typescript_without_build_script_is_missing_config(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"devDependencies": {"typescript": "^5"}})
    (root / "tsconfig.json").write_text("{}", encoding="utf-8")

    detected = PA.detect_build_command(root, "typescript")
    assert detected["status"] == PA.COMMAND_CONFIG_MISSING
    assert detected["command"] == ""
    assert "tsconfig.json" in detected["reason"]


def test_npm_test_script_generates_command(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"test": "vitest run"}})

    detected = PA.detect_test_command(root, "javascript")
    assert detected["status"] == PA.COMMAND_CONFIGURED
    assert detected["command"] == "npm test"
    assert detected["source"] == "package.json#scripts.test"


def test_npm_without_test_script_is_not_configured(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"build": "tsc -p ."}})

    detected = PA.detect_test_command(root, "javascript")
    assert detected["status"] == PA.COMMAND_NOT_CONFIGURED
    assert detected["command"] == ""


def test_npm_default_placeholder_test_is_not_configured(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(
        root,
        {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}},
    )

    detected = PA.detect_test_command(root, "javascript")
    assert detected["status"] == PA.COMMAND_NOT_CONFIGURED
    assert detected["command"] == ""


def test_invalid_package_json_is_missing_config_not_crash(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, raw="{not valid json")

    build = PA.detect_build_command(root, "javascript")
    test = PA.detect_test_command(root, "javascript")
    assert build["status"] == PA.COMMAND_CONFIG_MISSING
    assert test["status"] == PA.COMMAND_CONFIG_MISSING
    assert build["command"] == test["command"] == ""


def test_unknown_project_is_unrecognized(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "notes.txt").write_text("no manifest", encoding="utf-8")

    assert PA.detect_build_command(root)["status"] == PA.COMMAND_UNRECOGNIZED
    assert PA.detect_test_command(root)["status"] == PA.COMMAND_UNRECOGNIZED


def test_go_and_rust_manifests_still_recognized(tmp_path: Path) -> None:
    go = _repo(tmp_path, "go")
    (go / "go.mod").write_text("module example.com/x\\n", encoding="utf-8")
    assert PA.detect_build_command(go, "go")["command"] == "go build ./..."

    rust = _repo(tmp_path, "rust")
    (rust / "Cargo.toml").write_text("[package]\\nname = \"x\"\\n", encoding="utf-8")
    assert PA.detect_build_command(rust, "rust")["command"] == "cargo build"


def test_python_tests_generate_pytest_command(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text(
        "import pytest" + chr(10) + chr(10)
        + "def test_ok():" + chr(10) + "    assert True" + chr(10),
        encoding="utf-8",
    )
    detected = PA.detect_test_command(root, "python")
    assert detected["status"] == PA.COMMAND_CONFIGURED
    assert detected["command"] == "python -m pytest"


# ------------------------------------------------------------------ 执行安全


def test_empty_command_never_reaches_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)

    def _boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("empty command must not reach subprocess.run")

    monkeypatch.setattr(PA.subprocess, "run", _boom)
    result = PA._run_command("   ", root, timeout=1, max_output=50)
    assert result["status"] == "unavailable"
    assert result["command"] == ""
    assert "empty command" in result["output_head"]


def test_run_baseline_none_commands_do_not_crash(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    result = PA.run_baseline(root, build_command=None, test_command=None, language="javascript")
    assert result["build"]["status"] == "unavailable"
    assert result["test"]["status"] == "unavailable"
    assert result["build"]["command"] == result["test"]["command"] == ""


def test_run_baseline_uses_detected_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"build": "tsc -p .", "test": "vitest run"}})
    _fake_npm(tmp_path, monkeypatch)

    result = PA.run_baseline(
        root,
        language="javascript",
        build_detection=PA.detect_build_command(root, "javascript"),
        test_detection=PA.detect_test_command(root, "javascript"),
    )
    assert result["build"]["status"] == "passed"
    assert result["build"]["command"] == "npm run build"
    assert result["test"]["status"] == "passed"
    assert result["test"]["command"] == "npm test"


def test_explicit_shell_command_runs(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    result = PA.run_baseline(
        root, build_command="printf a && printf b", language="javascript"
    )
    assert result["build"]["status"] == "passed"
    assert result["build"]["output_head"] == "ab"


def test_non_executable_command_returns_unavailable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    script = root / "run.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o644)

    result = PA.run_baseline(root, build_command="./run.sh", language="javascript")
    assert result["build"]["status"] == "unavailable"
    assert "not executable" in result["build"]["output_head"]


def test_python_syntax_fallback_still_works(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "main.py").write_text(
        "def f():" + chr(10) + "    return 1" + chr(10), encoding="utf-8"
    )
    result = PA.run_baseline(root, language="python")
    assert result["build"]["status"] == "passed"
    assert result["build"]["command"] == "syntax_check(python)"


# ------------------------------------------------------------------ 注册链路


def test_register_generates_and_executes_real_npm_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"build": "tsc -p .", "test": "vitest run"}})
    _fake_npm(tmp_path, monkeypatch)

    adoption = _adoption(tmp_path)
    project = adoption.register(
        root, name="probe", build_command=None, test_command=None
    )
    assert project.build_command == "npm run build"
    assert project.test_command == "npm test"

    baseline = adoption.get_baseline(project.baseline_ref)
    assert baseline is not None
    assert baseline.payload["build"]["status"] == "passed"
    assert baseline.payload["build"]["command"] == "npm run build"
    assert baseline.payload["test"]["status"] == "passed"
    assert baseline.payload["test"]["command"] == "npm test"


def test_register_without_build_test_scripts_distinguishes_statuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"start": "node index.js"}})

    adoption = _adoption(tmp_path)
    project = adoption.register(root, name="plain-js")
    assert project.build_command == ""
    assert project.test_command == ""

    baseline = adoption.get_baseline(project.baseline_ref)
    assert baseline is not None
    assert baseline.payload["build"]["status"] == PA.COMMAND_NOT_REQUIRED
    assert baseline.payload["test"]["status"] == PA.COMMAND_NOT_CONFIGURED


def test_explicit_commands_override_detection(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, {"scripts": {"build": "tsc -p ."}})

    adoption = _adoption(tmp_path)
    project = adoption.register(
        root,
        name="explicit",
        build_command="python -c \"print('build')\"",
        test_command="python -c \"print('test')\"",
    )
    assert project.build_command == "python -c \"print('build')\""
    assert project.test_command == "python -c \"print('test')\""

    baseline = adoption.get_baseline(project.baseline_ref)
    assert baseline is not None
    assert baseline.payload["build"]["status"] == "passed"
    assert baseline.payload["test"]["status"] == "passed"


def test_register_invalid_package_json_does_not_crash(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _package(root, raw="{not valid json")

    adoption = _adoption(tmp_path)
    project = adoption.register(root, name="broken-package")
    assert project.build_command == ""
    assert project.test_command == ""

    baseline = adoption.get_baseline(project.baseline_ref)
    assert baseline is not None
    assert baseline.payload["build"]["status"] == PA.COMMAND_CONFIG_MISSING
    assert baseline.payload["test"]["status"] == PA.COMMAND_CONFIG_MISSING
