"""HTTP contract tests for the kernel-owned ``POST /api/shell/open`` route.

Covers ``docs/http-api.md`` §9.3: CSRF guard, enum-only keys, action validation and
the ``target_missing`` / ``capability_unavailable`` error mapping. The launcher is
fully composed (``boot_app``) so the route is exercised through the real kernel
service assembly; desktop calls are monkeypatched and never executed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from support import AppClient, boot_app
from trellis.services import paths as paths_module
from trellis.services.paths import PATH_KEYS


@pytest.fixture
def shell_app(tmp_path: Path, monkeypatch: Any) -> Any:
    """A booted launcher with a recording (never executing) desktop seam."""
    recorded: list[list[str]] = []

    def startfile(path: str) -> None:
        recorded.append(["startfile", path])

    def spawn(argv: list[str]) -> None:
        recorded.append(list(argv))

    monkeypatch.setattr(paths_module, "_os_startfile", startfile)
    monkeypatch.setattr(paths_module, "_default_spawn", spawn)
    home = tmp_path / "home"
    launcher = boot_app(home)
    client = AppClient(launcher.port)
    try:
        yield client, recorded, home
    finally:
        launcher.stop()


# ── happy paths ────────────────────────────────────────────────────────────


def test_open_home_dir(shell_app: Any) -> None:
    client, recorded, home = shell_app
    response = client.post("/api/shell/open", {"key": "home_dir"})
    assert response.status == 200
    payload = response.json
    assert payload == {
        "ok": True,
        "key": "home_dir",
        "action": "open",
        "path": str(home),
    }
    assert recorded, "the desktop seam must be called"
    assert str(home) in recorded[-1]


def test_reveal_home_dir(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    response = client.post("/api/shell/open", {"key": "home_dir", "action": "reveal"})
    assert response.status == 200
    assert response.json["action"] == "reveal"
    assert recorded


def test_open_action_is_case_and_space_insensitive(shell_app: Any) -> None:
    client, _recorded, _home = shell_app
    response = client.post("/api/shell/open", {"key": "home_dir", "action": " OPEN "})
    assert response.status == 200
    assert response.json["action"] == "open"


# ── validation (400) ───────────────────────────────────────────────────────


def test_missing_key_is_400(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    response = client.post("/api/shell/open", {})
    assert response.status == 400
    assert response.code == "missing_param"
    assert response.json["error"]["details"]["param"] == "key"
    assert recorded == []


def test_unknown_key_is_400_and_enumerates_allowed(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    response = client.post("/api/shell/open", {"key": "C:\\Windows\\System32\\cmd.exe"})
    assert response.status == 400
    assert response.code == "invalid_request"
    assert response.json["error"]["details"]["allowed"] == list(PATH_KEYS)
    assert recorded == [], "an arbitrary path must never reach the desktop seam"


def test_unknown_action_is_400(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    response = client.post("/api/shell/open", {"key": "home_dir", "action": "delete"})
    assert response.status == 400
    assert response.code == "invalid_request"
    assert response.json["error"]["details"]["field"] == "action"
    assert recorded == []


def test_non_object_body_is_400(shell_app: Any) -> None:
    client, _recorded, _home = shell_app
    response = client.post("/api/shell/open", ["home_dir"])
    assert response.status == 400
    assert response.code == "invalid_request"


# ── guards ─────────────────────────────────────────────────────────────────


def test_post_requires_csrf_header(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    response = client.request(
        "/api/shell/open", "POST", body={"key": "home_dir"}, csrf=False
    )
    assert response.status == 403
    assert response.code == "forbidden"
    assert recorded == []


def test_get_is_405(shell_app: Any) -> None:
    client, _recorded, _home = shell_app
    response = client.get("/api/shell/open")
    assert response.status == 405
    assert response.code == "method_not_allowed"
    assert "POST" in response.headers["allow"]


# ── error mapping ──────────────────────────────────────────────────────────


def test_missing_target_is_404(shell_app: Any) -> None:
    client, recorded, _home = shell_app
    # ``launcher.local.yml`` is only written after the first UI change.
    response = client.post("/api/shell/open", {"key": "config_file"})
    assert response.status == 404
    assert response.code == "target_missing"
    assert recorded == []
