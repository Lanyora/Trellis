"""Trellis — cross-platform microkernel application base.

Public surface is intentionally tiny: everything else is a plugin reached through
``ctx`` service keys (see ``docs/ctx-contracts.md``).
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
