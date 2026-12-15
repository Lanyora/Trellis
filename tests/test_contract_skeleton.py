"""Contract tests: the repository skeleton must stay consistent with docs/.

These assertions are cheap and keep every implementation sub-agent honest about
where the single source of truth lives.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

CONTRACT_DOCS = [
    "architecture.md",
    "plugin-api.md",
    "ctx-contracts.md",
    "http-api.md",
]


@pytest.mark.parametrize("name", CONTRACT_DOCS)
def test_contract_doc_exists(name: str) -> None:
    doc = ROOT / "docs" / name
    assert doc.is_file(), f"missing contract document: docs/{name}"
    assert doc.stat().st_size > 1000, f"docs/{name} looks like a stub"


def test_package_is_importable() -> None:
    import trellis

    assert trellis.__version__


def test_pyproject_declares_entry_point_and_package() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'trellis = "trellis.__main__:main"' in text
    assert 'requires-python = ">=3.10"' in text
    assert "pydantic>=2.10" in text
    assert "PyYAML>=6.0" in text
    assert "httpx>=0.27" in text
