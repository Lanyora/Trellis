#!/usr/bin/env python3
"""Run every local verification gate for Trellis.

Usage (from the repository root)::

    python scripts/verify.py

Checks are run in a fixed order: pytest, ruff, mypy, then ``node --check`` on
every ``.js`` / ``.mjs`` file under ``src/``. A missing tool is reported as a
failed check; it is never silently skipped. The process exits non-zero when any
check fails or cannot run.
"""

from __future__ import annotations

import importlib.util
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

_PYTHON_MODULES = ("pytest", "ruff", "mypy")
_DEV_HINT = 'run: python -m pip install -e ".[dev]"'
_NODE_HINT = "install Node.js and make sure `node` is on PATH"


@dataclass(frozen=True)
class Check:
    """One named gate, composed of one or more commands."""

    name: str
    commands: tuple[tuple[str, ...], ...]
    missing: str | None = None


def javascript_files() -> tuple[Path, ...]:
    """Every JS source under ``src/`` as a path relative to the repository root."""
    source_root = ROOT / "src"
    found = [*source_root.rglob("*.js"), *source_root.rglob("*.mjs")]
    relative = (path.relative_to(ROOT) for path in found)
    return tuple(sorted(relative, key=lambda path: path.as_posix()))


def collect_checks(
    *,
    python: str,
    node: str | None,
    installed: set[str],
    js_files: Sequence[Path],
) -> list[Check]:
    """Build the four checks, marking tools that are unavailable as missing."""

    def python_check(name: str, *arguments: str) -> Check:
        missing = None if name in installed else f"Python module {name!r} is missing; {_DEV_HINT}"
        return Check(name, ((python, "-m", name, *arguments),), missing)

    checks = [
        python_check("pytest"),
        python_check("ruff", "check", "src", "tests", "scripts"),
        python_check("mypy"),
    ]
    if node is None:
        checks.append(Check("js-syntax", (), f"`node` is missing; {_NODE_HINT}"))
    elif not js_files:
        checks.append(Check("js-syntax", (), "no .js/.mjs files found under src/"))
    else:
        commands = tuple((node, "--check", path.as_posix()) for path in js_files)
        checks.append(Check("js-syntax", commands))
    return checks


def run_checks(
    checks: Sequence[Check],
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> int:
    """Run all checks, print a clear status for each, and return the exit code."""
    failures: list[str] = []
    for position, check in enumerate(checks, start=1):
        prefix = f"[{position}/{len(checks)}] {check.name}"
        if check.missing is not None:
            print(f"{prefix}: MISSING - {check.missing}", flush=True)
            failures.append(check.name)
            continue
        print(f"{prefix}: running", flush=True)
        for command in check.commands:
            print(f"  $ {shlex.join(command)}", flush=True)
            result = runner(command, cwd=ROOT)
            if result.returncode != 0:
                print(f"{prefix}: FAILED (exit {result.returncode})", flush=True)
                failures.append(check.name)
                break
        else:
            print(f"{prefix}: PASS", flush=True)

    print(flush=True)
    if failures:
        print(f"Verification failed: {', '.join(failures)}", flush=True)
        return 1
    print("Verification passed: all checks ran.", flush=True)
    return 0


def main() -> int:
    installed = {
        name for name in _PYTHON_MODULES if importlib.util.find_spec(name) is not None
    }
    checks = collect_checks(
        python=sys.executable,
        node=shutil.which("node"),
        installed=installed,
        js_files=javascript_files(),
    )
    return run_checks(checks)


if __name__ == "__main__":
    sys.exit(main())
