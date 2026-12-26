"""Runtime contract-testing helpers for plugin authors.

This package intentionally has no pytest import and registers no pytest plugin:
``PluginHarness``, ``HttpClient`` and ``HttpResult`` work from plain Python and
from pytest (see ``docs/plugin-sdk.md`` for a three-line fixture example).
"""

from __future__ import annotations

from ._harness import PluginHarness
from ._http import HttpClient, HttpResult

__all__ = ["HttpClient", "HttpResult", "PluginHarness"]
