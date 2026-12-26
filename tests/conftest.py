"""Shared test fixtures.

Sandbox notes (Windows workspace-write policy):

* the platform temp directory is not writable, so ``tempfile`` is redirected into
  ``tmp/pytest`` (git-ignored);
* directories created with mode ``0o700`` (what ``tempfile``/``pytest`` do) are
  not writable by the sandbox, therefore ``tmp_path`` / ``tmp_path_factory`` are
  replaced by workspace-safe implementations;
* the workspace denies *recursive* deletes, so temp directories are removed
  bottom-up instead of via ``shutil.rmtree``.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import Kernel, PluginFactory, make_kernel

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
_TEST_TEMP_ROOT = WORKSPACE_ROOT / "tmp" / "pytest"


def _prune(path: Path) -> None:
    """Delete a directory bottom-up (recursive deletes are denied by the sandbox)."""
    if not path.exists():
        return
    try:
        children = sorted(path.rglob("*"), key=lambda item: len(item.parts), reverse=True)
    except OSError:  # pragma: no cover - unreadable leftovers
        return
    for child in children:
        try:
            if child.is_dir() and not child.is_symlink():
                child.rmdir()
            else:
                child.unlink()
        except OSError:  # pragma: no cover - leftover held open
            pass
    with contextlib.suppress(OSError):
        path.rmdir()


try:
    _TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(_TEST_TEMP_ROOT)
    for _stale in list(_TEST_TEMP_ROOT.glob("session-*")) + list(_TEST_TEMP_ROOT.glob("basetemp-*")):
        _prune(_stale)
except OSError:  # pragma: no cover - fall back to the platform default
    pass


def _slug(value: str) -> str:
    cleaned = "".join(char if char.isalnum() else "_" for char in value)
    return cleaned.strip("_")[:48] or "case"


class WorkspaceTempPathFactory:
    """A ``tmp_path_factory`` replacement that never creates ``0o700`` directories."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._counter = 0
        root.mkdir(parents=True, exist_ok=True)

    def mktemp(self, basename: str, numbered: bool = True) -> Path:
        self._counter += 1
        name = f"{basename}{self._counter}" if numbered else basename
        path = self._root / name
        path.mkdir(parents=True, exist_ok=False)
        return path

    def getbasetemp(self) -> Path:
        return self._root


@pytest.fixture(scope="session")
def tmp_path_factory() -> Any:
    root = _TEST_TEMP_ROOT / f"session-{os.getpid()}"
    factory = WorkspaceTempPathFactory(root)
    try:
        yield factory
    finally:
        _prune(root)


@pytest.fixture
def tmp_path(tmp_path_factory: WorkspaceTempPathFactory, request: pytest.FixtureRequest) -> Any:
    path = tmp_path_factory.mktemp(_slug(request.node.name))
    try:
        yield path
    finally:
        _prune(path)


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """A writable scratch directory (kept inside the workspace)."""
    target = tmp_path / "work"
    target.mkdir(parents=True, exist_ok=True)
    return target


@pytest.fixture
def plugin_factory(tmp_path: Path) -> PluginFactory:
    """Factory that materialises importable plugin modules for the loader."""
    return PluginFactory(tmp_path / "plugin-src")


@pytest.fixture
def kernel(tmp_path: Path) -> Any:
    """A freshly assembled kernel (Context + config + plugins + loader)."""
    assembled = make_kernel(tmp_path / "kernel")
    try:
        yield assembled
    finally:
        assembled.close()


@pytest.fixture
def kernel_factory() -> Any:
    """Build several kernels and close them automatically at teardown."""
    created: list[Kernel] = []

    def factory(directory: Path, **kwargs: Any) -> Kernel:
        assembled = make_kernel(directory, **kwargs)
        created.append(assembled)
        return assembled

    try:
        yield factory
    finally:
        for assembled in reversed(created):
            assembled.close()
