"""``scripts/verify.py`` is the one-command local acceptance gate.

These tests pin the gate's composition and its failure semantics without running
the real tools: missing tools must be reported and must make the command fail.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

VERIFY_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify.py"


def _load_verify() -> ModuleType:
    spec = importlib.util.spec_from_file_location("trellis_verify_script", VERIFY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _completed(command: tuple[str, ...], returncode: int) -> subprocess.CompletedProcess[Any]:
    return subprocess.CompletedProcess(command, returncode)


def test_collect_checks_covers_every_gate() -> None:
    verify = _load_verify()
    checks = verify.collect_checks(
        python="python",
        node="node",
        installed={"pytest", "ruff", "mypy"},
        js_files=(Path("src/a.js"), Path("src/b.mjs")),
    )

    assert [check.name for check in checks] == ["pytest", "ruff", "mypy", "js-syntax"]
    assert all(check.missing is None for check in checks)
    assert checks[0].commands == (("python", "-m", "pytest"),)
    assert checks[1].commands == (("python", "-m", "ruff", "check", "src", "tests", "scripts"),)
    assert checks[2].commands == (("python", "-m", "mypy"),)
    assert checks[3].commands == (
        ("node", "--check", "src/a.js"),
        ("node", "--check", "src/b.mjs"),
    )


def test_missing_tools_are_reported_and_never_treated_as_pass(capsys: Any) -> None:
    verify = _load_verify()
    calls: list[tuple[str, ...]] = []

    def runner(command: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[Any]:
        calls.append(command)
        return _completed(command, 0)

    checks = verify.collect_checks(
        python="python",
        node=None,
        installed=set(),
        js_files=(Path("src/a.js"),),
    )
    checks.append(verify.Check("other", (("python", "-m", "other"),)))

    assert verify.run_checks(checks, runner=runner) == 1
    assert calls == [("python", "-m", "other")]
    output = capsys.readouterr().out
    assert "pytest: MISSING" in output
    assert "ruff: MISSING" in output
    assert "mypy: MISSING" in output
    assert "js-syntax: MISSING" in output
    assert "other: PASS" in output
    assert "Verification passed" not in output


def test_a_failing_command_returns_nonzero(capsys: Any) -> None:
    verify = _load_verify()
    calls: list[tuple[str, ...]] = []

    def runner(command: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[Any]:
        calls.append(command)
        return _completed(command, 7)

    checks = [verify.Check("pytest", (("python", "-m", "pytest"),))]

    assert verify.run_checks(checks, runner=runner) == 1
    assert calls == [("python", "-m", "pytest")]
    output = capsys.readouterr().out
    assert "pytest: FAILED (exit 7)" in output
    assert "Verification passed" not in output


def test_success_is_reported_only_when_every_command_returns_zero(capsys: Any) -> None:
    verify = _load_verify()

    def runner(command: tuple[str, ...], *, cwd: Path) -> subprocess.CompletedProcess[Any]:
        return _completed(command, 0)

    checks = [
        verify.Check("pytest", (("python", "-m", "pytest"),)),
        verify.Check("ruff", (("python", "-m", "ruff", "check"),)),
    ]

    assert verify.run_checks(checks, runner=runner) == 0
    output = capsys.readouterr().out
    assert "pytest: PASS" in output
    assert "ruff: PASS" in output
    assert "Verification passed: all checks ran." in output
