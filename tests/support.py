"""Test support helpers: generated plugins, kernel assembly and the app client.

Kept out of ``conftest.py`` so test modules can import them explicitly
(``from support import make_kernel``) without depending on pytest internals.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from trellis.testing._kernel import Kernel, build_kernel

CSRF_HEADER = "X-Trellis-Client"

#: Deterministic gates used by concurrency tests: generated plugins import this
#: module and wait on the named Event inside ``apply`` / a listener.
PLUGIN_GATES: dict[str, threading.Event] = {}
PLUGIN_GATE_ENTERED: dict[str, threading.Event] = {}
#: Shared observation sink for generated plugins (threads, order, errors).
PLUGIN_OBSERVATIONS: dict[str, Any] = {}

PLUGIN_TEMPLATE = '''\
"""Generated test plugin."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from trellis.kernel.plugin import PluginMeta


class Service:
    """A minimal service instance used to prove election semantics."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Service({{self.name!r}})"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = "{label}"
{config_fields}

PLUGIN = PluginMeta(
    id="{plugin_id}",
    name="{plugin_id}",
    version="{version}",
    description="generated test plugin",
    author="tests",
    icon={icon},
    requires_launcher="{requires_launcher}",
    provides={provides},
    inject={inject},
    priority={priority},
    platforms={platforms},
)


def apply(ctx, config):
    service = Service("{plugin_id}")
{apply_body}
'''


class PluginFactory:
    """Writes importable plugin modules into a temporary directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self._counter = 0

    def __call__(
        self,
        plugin_id: str,
        *,
        key: str | None = None,
        provides: tuple[str, ...] | None = None,
        inject: tuple[str, ...] = (),
        priority: int = 0,
        version: str = "1.0.0",
        requires_launcher: str = ">=0.0.0",
        platforms: tuple[str, ...] = (),
        label: str | None = None,
        icon: str | None = None,
        config_fields: str = "",
        apply_body: str | None = None,
        filename: str | None = None,
        apply_gate: str | None = None,
    ) -> Path:
        self._counter += 1
        service_key = key if key is not None else (plugin_id.split(".")[-1] or "demo")
        declared = provides if provides is not None else ((service_key,) if key != "" else ())
        if apply_body is None:
            apply_body = (
                f'    return ctx.provide("{service_key}", service, priority=PLUGIN.priority)'
                if declared
                else "    return None"
            )
        if apply_gate is not None:
            apply_body = (
                "    import support as _test_support\n"
                f"    _gate = _test_support.PLUGIN_GATES.get({apply_gate!r})\n"
                "    if _gate is not None:\n"
                f"        _entered = _test_support.PLUGIN_GATE_ENTERED.get({apply_gate!r})\n"
                "        if _entered is not None:\n"
                "            _entered.set()\n"
                "        _gate.wait(30)\n"
                + apply_body
            )
        default_label = label if label is not None else plugin_id
        body = PLUGIN_TEMPLATE.format(
            plugin_id=plugin_id,
            label=default_label,
            icon=repr(icon),
            config_fields=config_fields,
            version=version,
            requires_launcher=requires_launcher,
            provides="(" + ", ".join(f'"{item}"' for item in declared) + ("," if declared else "") + ")",
            inject="(" + ", ".join(f'"{item}"' for item in inject) + ("," if inject else "") + ")",
            priority=priority,
            platforms="("
            + ", ".join(f'"{item}"' for item in platforms)
            + ("," if platforms else "")
            + ")",
            apply_body=apply_body,
        )
        name = filename or plugin_id.replace(".", "_") + f"_{self._counter}.py"
        path = self.directory / name
        path.write_text(body, encoding="utf-8")
        return path


def make_kernel(
    directory: Path,
    *,
    plugins: list[tuple[str, Path]] | None = None,
    cli: dict[str, Any] | None = None,
    launcher_version: str = "0.1.0",
) -> Kernel:
    """Assemble a real kernel: Context + config + plugins manager + loader.

    Thin compatibility wrapper around :mod:`trellis.testing._kernel`; the
    product package never imports this test module.
    """
    return build_kernel(
        directory,
        plugins=plugins,
        cli=cli,
        launcher_version=launcher_version,
    )


# ── app / HTTP client helpers (end-to-end tests) ────────────────────────────


@dataclass
class HttpResult:
    """One HTTP response with the projections the contract tests need."""

    status: int
    headers: dict[str, str]
    body: bytes = b""

    @property
    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def code(self) -> str:
        return self.json["error"]["code"]


class AppClient:
    """Minimal loopback client (``http.client``: no proxy, no keep-alive)."""

    def __init__(self, port: int, *, host: str = "127.0.0.1", timeout: float = 20.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = timeout

    def request(
        self,
        path: str,
        method: str = "GET",
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        csrf: bool = True,
        json_body: bool = True,
    ) -> HttpResult:
        sent = dict(headers or {})
        payload: bytes | None = None
        if body is not None:
            if json_body:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                sent.setdefault("Content-Type", "application/json")
            else:
                payload = str(body).encode("utf-8")
        if csrf and method.upper() not in ("GET", "HEAD"):
            sent.setdefault(CSRF_HEADER, "webui")
        connection = HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(method, path, body=payload, headers=sent)
            raw = connection.getresponse()
            return HttpResult(
                status=raw.status,
                headers={key.lower(): value for key, value in raw.getheaders()},
                body=raw.read(),
            )
        finally:
            connection.close()

    def get(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request(path, "GET", **kwargs)

    def post(self, path: str, body: Any = None, **kwargs: Any) -> HttpResult:
        return self.request(path, "POST", body={} if body is None else body, **kwargs)

    def put(self, path: str, body: Any = None, **kwargs: Any) -> HttpResult:
        return self.request(path, "PUT", body={} if body is None else body, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request(path, "DELETE", **kwargs)


def app_options(
    directory: Path | str,
    *,
    extra: tuple[str, ...] = (),
    port: int = 0,
    no_browser: bool = True,
) -> Any:
    """Parse a launcher command line that is safe inside the test sandbox."""
    from trellis import app

    argv = ["--workspace", str(directory), "--port", str(port)]
    if no_browser:
        argv.append("--no-browser")
    argv.extend(extra)
    options = app.parse_argv(argv)
    options.install_signals = False
    return options


def boot_app(
    directory: Path | str,
    *,
    extra: tuple[str, ...] = (),
    port: int = 0,
    no_browser: bool = True,
) -> Any:
    """Boot a fully composed launcher (``app.Launcher``) against ``directory``."""
    from trellis import app

    launcher = app.bootstrap(app_options(directory, extra=extra, port=port, no_browser=no_browser))
    launcher.start()
    return launcher

