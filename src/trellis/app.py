"""Composite root: assemble the kernel, load plugins and own the process lifecycle.

Contract: ``docs/architecture.md`` §8 (startup sequence), §9 (shutdown sequence),
§10 (startup failure matrix), §11 (cross-platform), §12 (logging) and
``docs/http-api.md`` §9.1 (``/api/health``).

The app module is the *only* place that knows the order in which the microkernel
is composed. Everything it assembles lives behind a ``ctx`` service key:

1. resolve the **home** directory (``~/.yora/trellis`` by default), the saved
   first-run choice, and the portable flag (:mod:`.runtime`);
2. compose the four configuration layers (defaults → profile → user → CLI);
3. grab the single-instance lock — an already running instance is a *handoff*,
   not a failure (open its URL, exit 0);
4. ``Context()`` + kernel services ``config`` → ``plugins`` → ``http``;
5. discover (builtin → entry points → ``<home>/plugins`` → ``insert``) and
   apply every plugin, respecting the startup failure matrix;
6. write ``runtime/port.txt`` / ``runtime/instance.json``, flip readiness and
   emit ``app/ready``;
7. block until a shutdown request, then: ``app/stopping`` → drain the reload
   queue → ``http.stop()`` → dispose plugins in reverse order → drop
   ``instance.json``.

Exit codes (``architecture.md`` §10): ``0`` ok / ``2`` config error / ``3`` plugin
error / ``4`` bind failure / ``5`` unusable home directory.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import signal
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import __version__, first_run
from .kernel.context import Context
from .kernel.errors import ConfigError, TrellisError
from .kernel.loader import Loader
from .runtime import (
    PORTABLE_UNWRITABLE_WARNING,
    DataDirectoryError,
    RuntimePaths,
    SingleInstanceLock,
    clear_instance_state,
    configure_logging,
    configure_stdio,
    release_logging,
    resolve_paths,
    wait_for_instance,
    write_runtime_state,
)
from .services.config import (
    DefaultConfigService,
    bundled_defaults_path,
    cli_layer_from_argv,
)
from .services.http import DefaultHttpHost
from .services.paths import DefaultPathsService
from .services.plugins import DefaultPluginManager
from .services.workbenches import WorkbenchService, mount_workbench_api

__all__ = [
    "EXIT_BIND",
    "EXIT_CONFIG",
    "EXIT_DATA",
    "EXIT_OK",
    "EXIT_PLUGIN",
    "Launcher",
    "Options",
    "StartupError",
    "bootstrap",
    "build_config",
    "format_config_dump",
    "format_config_schema",
    "parse_argv",
    "resolve_options_paths",
    "run",
]

logger = logging.getLogger("trellis.app")

#: Exit codes (``architecture.md`` §10).
EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_PLUGIN = 3
EXIT_BIND = 4
EXIT_DATA = 5

#: CORE routes an overriding UI must provide (``docs/http-api.md`` §1.8/§10.7).
#: The Trellis base only requires the page itself: capability routes such as
#: ``/api/items`` belong to integration packages (Trellis-work) and are checked
#: by their own plugins, never hard-coded here.
REQUIRED_UI_ROUTES: tuple[tuple[str, str], ...] = (("GET", "/"),)

#: How long a required plugin may stay ``waiting`` before it is reported
#: (``architecture.md`` §10: "not a failure", but it must not stay silent).
WAITING_GRACE_SECONDS = 5.0

#: Repair hints printed next to a failed plugin (``architecture.md`` §10).
_FIX_HINTS: dict[str, str] = {
    "plugin_import": (
        "确认模块可导入（安装依赖或修正 insert.module / <data_dir>/plugins 的路径），"
        "或在 launcher.local.yml 的 disabled 列表里暂时移除该插件"
    ),
    "plugin_meta": "修正 PLUGIN 声明（id / version / platforms / provides），重启后再验证",
    "plugin_apply": "查看日志 `launcher.log` 中的堆栈；修复 apply() 后重启，或禁用该插件",
    "config_invalid": (
        "修正 plugins.<id> 的配置字段（--dump-config 可查看合成后的配置树），"
        "或删除 launcher.local.yml 中该插件的键回落默认值"
    ),
    "incompatible": "升级启动器或安装与当前 requires_launcher 匹配的插件版本",
    "dependency_cycle": "检查插件的 inject 声明，去掉循环依赖",
    "service_mismatch": "插件提供的服务实例不符合 ctx-contracts 协议，修正实现类型",
    "reserved_service": "插件不得提供内核保留键 config / plugins / http / paths",
}


# ── options ─────────────────────────────────────────────────────────────────


@dataclass
class Options:
    """Parsed command line (``docs/plugin-api.md`` § "CLI 与入口")."""

    argv: tuple[str, ...] = ()
    port: int | None = None
    home: str | None = None
    data_dir: str | None = None
    portable: bool | None = None
    sets: tuple[str, ...] = ()
    no_browser: bool = False
    verbose: bool = False
    version: bool = False
    dump_config: bool = False
    dump_config_schema: bool = False
    strict: bool = False
    quiet: bool = False
    install_signals: bool = True
    app_dir: str | None = None


def build_parser() -> argparse.ArgumentParser:
    """The ``trellis`` command line (help/version are handled by :func:`run`)."""
    parser = argparse.ArgumentParser(
        prog="trellis",
        description="Trellis — 本地应用微核底座（回环 HTTP + 浏览器或原生窗口）",
        add_help=True,
    )
    parser.add_argument("--port", type=int, default=None, metavar="N", help="基准端口（默认 47600）")
    parser.add_argument(
        "--home",
        default=None,
        metavar="PATH",
        help="数据目录（默认 ~/.yora/trellis；也可用 YORA_HOME 指定）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        metavar="PATH",
        help="向后兼容别名：等同 --home",
    )
    parser.add_argument(
        "--portable",
        dest="portable",
        action="store_true",
        default=None,
        help="便携模式：数据落在程序同目录 data/ 下",
    )
    parser.add_argument(
        "--no-portable", dest="portable", action="store_false", help="强制关闭便携模式"
    )
    parser.add_argument(
        "--set",
        dest="sets",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="覆盖任意配置项（可重复），例如 --set server.port=47700",
    )
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--verbose", action="store_true", help="DEBUG 日志")
    parser.add_argument("--version", action="store_true", help="打印版本并退出")
    parser.add_argument("--dump-config", action="store_true", help="打印四层合成后的配置树并退出")
    parser.add_argument(
        "--dump-config-schema", action="store_true", help="打印配置 JSON Schema 并退出"
    )
    parser.add_argument(
        "--strict", action="store_true", help="disposer 失败也视为错误（非零退出码）"
    )
    parser.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    return parser


def parse_argv(argv: Sequence[str] | None = None) -> Options:
    """Parse ``argv`` into :class:`Options` (``SystemExit`` only for ``--help``)."""
    raw = list(sys.argv[1:] if argv is None else argv)
    namespace = build_parser().parse_args(raw)
    return Options(
        argv=tuple(raw),
        port=namespace.port,
        home=namespace.home,
        data_dir=namespace.data_dir,
        portable=namespace.portable,
        sets=tuple(namespace.sets or ()),
        no_browser=bool(namespace.no_browser),
        verbose=bool(namespace.verbose),
        version=bool(namespace.version),
        dump_config=bool(namespace.dump_config),
        dump_config_schema=bool(namespace.dump_config_schema),
        strict=bool(namespace.strict),
        quiet=bool(namespace.quiet),
    )


# ── configuration ───────────────────────────────────────────────────────────


def _defaults_document() -> dict[str, Any]:
    """Best-effort read of the bundled defaults (for the pre-config data.dir)."""
    path = bundled_defaults_path()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        logger.debug("bundled defaults could not be read: %s", path, exc_info=True)
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _cli_sections(options: Options) -> dict[str, Any]:
    """The CLI configuration layer (``--set`` / ``--port`` / ``--portable`` / …).

    ``--set`` is parsed by :func:`cli_layer_from_argv` straight from argv; entries
    carried only on a programmatically built :class:`Options` are appended so tests
    and embedding behave exactly like the command line.
    """
    argv = list(options.argv)
    present = {argv[index + 1] for index, token in enumerate(argv[:-1]) if token == "--set"}
    for item in options.sets:
        if item not in present:
            argv.extend(["--set", item])
            present.add(item)
    layer = cli_layer_from_argv(argv)
    if options.port is not None:
        layer.setdefault("server", {})["port"] = int(options.port)
    if options.portable is not None:
        layer.setdefault("data", {})["portable"] = bool(options.portable)
    if options.home:
        layer.setdefault("data", {})["home"] = str(options.home)
    if options.data_dir:
        layer.setdefault("data", {})["dir"] = str(options.data_dir)
    if options.verbose:
        layer.setdefault("logging", {})["level"] = "debug"
    return layer


def resolve_options_paths(
    options: Options,
    *,
    home_chooser: Callable[[Path], Path | None] | None = None,
) -> RuntimePaths:
    """Resolve the home/cache directories for ``options`` (``architecture.md`` §11.1).

    Precedence: CLI ``--home`` → CLI ``--data-dir`` (alias) → ``--set data.home`` /
    ``data.dir`` → ``data.home`` / ``data.dir`` in the bundled defaults → the
    ``YORA_HOME`` / ``TRELLIS_HOME`` environment variables → portable mode → the
    saved first-run choice → ``home_chooser(default)`` (when supplied) → default
    ``~/.yora/trellis``. The ``home_layer`` marker recorded in ``details`` tells
    ``--dump-config`` which layer supplied the winning value.
    """
    defaults = _defaults_document()
    defaults_data = defaults.get("data") if isinstance(defaults.get("data"), Mapping) else {}
    defaults_data = defaults_data or {}
    cli = _cli_sections(options)
    cli_data = cli.get("data") if isinstance(cli.get("data"), Mapping) else {}
    cli_data = cli_data or {}

    # Explicit values, highest first. ``home`` and ``dir`` are the same knob;
    # ``--home`` wins when both are given on the command line.
    candidates: list[tuple[Any, str, str]] = [
        (options.home, "cli", "cli"),
        (cli_data.get("home"), "cli", "cli"),
        (options.data_dir, "cli", "cli"),
        (cli_data.get("dir"), "cli", "cli"),
        (defaults_data.get("home"), "defaults", "config"),
        (defaults_data.get("dir"), "defaults", "config"),
    ]
    explicit: Any = None
    source: str | None = None
    layer: str | None = None
    for value, owner, resolved_source in candidates:
        if value is not None and str(value).strip():
            explicit, layer, source = value, owner, resolved_source
            break

    portable: bool | None = options.portable
    if portable is None:
        portable = cli_data.get("portable")
    if portable is None:
        portable = defaults_data.get("portable")

    paths = resolve_paths(
        explicit_home=explicit,
        explicit_source=source,
        portable=portable,
        app_dir=options.app_dir,
        home_chooser=home_chooser,
    )
    details = dict(paths.details)
    details["home_layer"] = layer if explicit is not None else None
    return replace(paths, details=details)


def build_config(paths: RuntimePaths, options: Options) -> DefaultConfigService:
    """Compose the four configuration layers for ``paths`` (``architecture.md`` §7)."""
    cli = _cli_sections(options)
    data_section = cli.setdefault("data", {})
    # The resolved home is the truth the process actually uses; recording it in the
    # CLI layer keeps ``--dump-config`` honest about where state lives. ``dir`` stays
    # in sync as the documented backward-compatible alias of ``home``.
    data_section["home"] = str(paths.home_dir)
    data_section["dir"] = str(paths.home_dir)
    data_section["portable"] = paths.portable
    return DefaultConfigService(
        paths.data_dir,
        paths.cache_dir,
        cli=cli,
        launcher_version=__version__,
    )


# ── dumps ───────────────────────────────────────────────────────────────────


def format_config_dump(config: DefaultConfigService, paths: RuntimePaths | None = None) -> str:
    """``--dump-config``: stable, diffable tree annotated with layer + path."""
    dump = config.dump()
    document: dict[str, Any] = {
        "$comment": "Trellis — composed configuration (four layers, patch semantics "
        "per docs/architecture.md §7)",
        "schema_version": dump.schema_version,
    }
    if paths is not None:
        document["home"] = {
            "path": str(paths.home_dir),
            "source": paths.home_source,
            "config_layer": paths.details.get("home_layer"),
            "plugin_data_dir": str(paths.plugin_data_dir),
            "cache_dir": str(paths.cache_dir),
            "portable": paths.portable,
            "warnings": list(paths.warnings),
            "data_dir": str(paths.data_dir),
        }
    document["sources"] = [
        {
            "layer": source.layer.value,
            "path": source.path,
            "exists": bool(source.exists),
        }
        for source in dump.sources
    ]
    document["plugin_origin"] = {
        key: dump.plugin_origin[key].value for key in sorted(dump.plugin_origin)
    }
    document["values"] = dump.values
    header = (
        "# Trellis configuration dump\n"
        "# layers (lowest first): defaults -> profile -> user -> cli\n"
        "# plugins.<id> is replaced as a whole by the highest layer that defines it\n"
    )
    return header + str(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False, default_flow_style=False)
    )


def format_config_schema(
    config: DefaultConfigService,
    paths: RuntimePaths,
    *,
    loader: Loader | None = None,
) -> str:
    """``--dump-config-schema``: top-level schema + every discoverable plugin's."""
    own_context = loader is None
    ctx: Context | None = None
    if loader is None:
        ctx = Context(
            data_dir=paths.data_dir,
            cache_dir=paths.cache_dir,
            launcher_version=__version__,
        )
        ctx.provide_kernel("config", config)
        loader = Loader(ctx, launcher_version=__version__, plugin_dir=paths.plugins_dir)
    try:
        entries = loader.discover()
        plugins: dict[str, Any] = {}
        errors: list[dict[str, Any]] = []
        for entry in entries:
            if not loader.prepare(entry.id):
                info = loader.error(entry.id) or {}
                errors.append(
                    {
                        "plugin_id": entry.id,
                        "code": info.get("code", "plugin_import"),
                        "message": info.get("message", "could not resolve the plugin definition"),
                    }
                )
                continue
            if loader.config_model(entry.id) is None:
                continue
            try:
                plugins[entry.id] = config.schema(entry.id)
            except TrellisError as exc:
                errors.append(
                    {"plugin_id": entry.id, "code": exc.code, "message": str(exc)}
                )
        document = {
            "$comment": "Trellis — configuration JSON Schema (top level + per plugin)",
            "version": __version__,
            "top_level": config.schema(None),
            "plugins": {key: plugins[key] for key in sorted(plugins)},
            "errors": errors,
        }
        return json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    finally:
        if own_context and ctx is not None:
            with contextlib.suppress(Exception):
                ctx.close()


# ── startup errors ──────────────────────────────────────────────────────────


class StartupError(RuntimeError):
    """A startup failure carrying the documented exit code and human diagnostics."""

    def __init__(self, exit_code: int, headline: str, lines: Sequence[str] = ()) -> None:
        super().__init__(headline)
        self.exit_code = int(exit_code)
        self.headline = headline
        self.lines = list(lines)

    def render(self) -> str:
        return "\n".join([self.headline, *self.lines])


# ── the launcher ────────────────────────────────────────────────────────────


@dataclass
class Launcher:
    """One launcher process, assembled and torn down in the documented order."""

    options: Options
    paths: RuntimePaths
    config: DefaultConfigService
    lock: SingleInstanceLock | None = None
    ctx: Context | None = None
    loader: Loader | None = None
    manager: DefaultPluginManager | None = None
    workbenches: WorkbenchService | None = None
    http: DefaultHttpHost | None = None
    _workbench_api: Callable[[], None] | None = field(default=None, repr=False)
    exit_code: int = EXIT_OK
    _stop_requested: threading.Event = field(default_factory=threading.Event, repr=False)
    _stop_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _stopped: bool = False
    _signal_state: dict[int, Any] = field(default_factory=dict, repr=False)

    # ── introspection ────────────────────────────────────────────────────
    @property
    def url(self) -> str:
        if self.http is None:
            return ""
        return f"{self.http.base_url}/"

    @property
    def port(self) -> int | None:
        return None if self.http is None else int(self.http.port)

    @property
    def started(self) -> bool:
        return self.http is not None and not self._stopped

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested.is_set()

    # ── startup (``architecture.md`` §8) ─────────────────────────────────
    def start(self) -> Launcher:
        """Assemble everything and start serving. Raises :class:`StartupError`."""
        self.paths.ensure_layout()
        try:
            effective = self.config.effective()
        except ConfigError as exc:
            raise StartupError(
                EXIT_CONFIG,
                "启动失败：配置错误（startup aborted: invalid configuration）",
                [f"  cause: {exc}"],
            ) from exc
        server = effective.server
        ctx = Context(
            data_dir=self.paths.data_dir,
            cache_dir=self.paths.cache_dir,
            launcher_version=__version__,
        )
        self.ctx = ctx
        ctx.provide_kernel("config", self.config)
        # Opening / revealing a local path is a kernel capability (0.7.0): the HTTP
        # surface ``POST /api/shell/open`` is restricted to the documented enum keys,
        # while plugins may call ``ctx.require("paths").open_path(...)`` with any path.
        ctx.provide_kernel(
            "paths",
            DefaultPathsService(
                home_dir=self.paths.home_dir,
                data_dir=self.paths.data_dir,
                plugins_dir=self.paths.plugins_dir,
                plugin_data_dir=self.paths.plugin_data_dir,
                config_file=self.paths.user_file,
                log_file=self.paths.log_file,
            ),
        )
        self._expose_runtime_warnings()
        logger.info(
            "boot version=%s home=%s source=%s cache_dir=%s portable=%s warnings=%s",
            __version__,
            self.paths.home_dir,
            self.paths.home_source,
            self.paths.cache_dir,
            self.paths.portable,
            list(self.paths.warnings),
        )

        loader = Loader(ctx, launcher_version=__version__, plugin_dir=self.paths.plugins_dir)
        self.loader = loader
        self.manager = DefaultPluginManager(ctx, loader, launcher_version=__version__)
        ctx.provide_kernel("plugins", self.manager)
        # Workbench priority overrides must be visible to the loader's ordering
        # and service elections during the startup discover/apply pass, so the
        # service (and its persisted state file) is assembled before HTTP and
        # before plugins are discovered.
        self.workbenches = WorkbenchService(
            ctx,
            loader=loader,
            manager=self.manager,
            home_dir=self.paths.home_dir,
        )

        try:
            http_host = DefaultHttpHost(
                ctx,
                host=server.host,
                port=int(server.port),
                port_scan_limit=int(server.port_scan_limit),
                token=server.token,
                ready=False,
                portable=self.paths.portable,
            )
        except OSError as exc:
            raise StartupError(
                EXIT_BIND,
                "启动失败：HTTP 端口绑定失败（startup aborted: could not bind the HTTP port）",
                [
                    f"  host: {server.host}",
                    f"  port: {server.port} .. {int(server.port) + int(server.port_scan_limit) - 1}",
                    f"  cause: {exc}",
                    "  fix: 关闭占用该端口的进程，或用 --port / --set server.port=... 指定其它基准端口",
                ],
            ) from exc
        ctx.provide_kernel("http", http_host)
        self.http = http_host
        # Kernel/admin surface (baseui reaches it over HTTP; no plugin SDK key).
        self._workbench_api = mount_workbench_api(
            self.workbenches, http_host.router_for("kernel")
        )

        ctx.on("app/stop/request", self._on_stop_request)

        entries = loader.discover()
        logger.debug("plugins.discovered count=%d", len(entries))
        loader.apply_all()
        self._settle_waiting()
        self._report_optional_failures()
        self._enforce_required()
        self._check_ui_contract()

        write_runtime_state(
            self.paths,
            port=http_host.port,
            version=__version__,
            token=server.token,
            pid=None,
        )
        http_host.set_ready(True)
        ctx.emit("app/ready", {"port": http_host.port, "version": __version__})
        self._install_signal_handlers()
        logger.info(
            "app.ready port=%d url=%s plugins=%s",
            http_host.port,
            self.url,
            self._mounted_ids(),
        )
        return self

    # ── waiting ----------------------------------------------------------
    def wait(self, timeout: float | None = None) -> bool:
        """Block until a shutdown request; ``True`` when one arrived.

        Before blocking, give a plugin the chance to own the main thread
        (``app/main_loop``, a ``bail`` event): that is how the optional ``shell``
        plugin runs a real native-window loop without asyncio. When nothing claims
        it — or the claim fails — the launcher opens the browser tab and simply
        waits for a stop request.
        """
        ctx = self.ctx
        claimed: Any = None
        if ctx is not None and ctx.has_listeners("app/main_loop"):
            try:
                claimed = ctx.bail("app/main_loop", self)
            except Exception:
                logger.exception("app/main_loop listener failed")
                claimed = None
        if claimed is not None:
            if not self._stop_requested.is_set():
                self.request_stop("main_loop_finished")
            return True
        self._maybe_open_browser()
        return self._stop_requested.wait(timeout)

    def request_stop(self, reason: str = "programmatic") -> None:
        """Ask the process to shut down (tray exit, window close, signal, tests)."""
        if not self._stop_requested.is_set():
            logger.info("app.stop_requested reason=%s", reason)
        self._stop_requested.set()

    # ── shutdown (``architecture.md`` §9) ────────────────────────────────
    def stop(self) -> int:
        """Tear everything down in order; idempotent. Returns the exit code."""
        with self._stop_lock:
            if self._stopped:
                return self.exit_code
            self._stopped = True

        exit_code = EXIT_OK
        ctx = self.ctx
        logger.info("shutdown.start port=%s", self.port)
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.emit("app/stopping", {})
        if self.http is not None:
            with contextlib.suppress(Exception):
                self.http.set_ready(False)
        # 1. stop accepting reload work, then drain what is in flight.
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.reload_queue.drain(timeout=3.0)
        # 2. remove the workbench admin routes, then stop the transport
        #    (in-flight requests get up to 3s).
        if self._workbench_api is not None:
            with contextlib.suppress(Exception):
                self._workbench_api()
            self._workbench_api = None
        if self.http is not None:
            with contextlib.suppress(Exception):
                self.http.stop(timeout=3.0)
        # 3. dispose plugins in reverse load order.
        if self.loader is not None:
            try:
                report = self.loader.dispose_all()
            except Exception:
                logger.exception("plugin disposal failed")
            else:
                if report.errors:
                    for error in report.errors:
                        logger.warning(
                            "plugin.dispose owner=%s message=%s", error.owner, error.message
                        )
                    if self.options.strict:
                        exit_code = EXIT_PLUGIN
        # 4. drop the instance state file, then the kernel.
        with contextlib.suppress(Exception):
            clear_instance_state(self.paths)
        if self.manager is not None:
            with contextlib.suppress(Exception):
                self.manager.close()
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.close(timeout=3.0)
        self._restore_signal_handlers()
        if self.lock is not None:
            self.lock.release()
        self.exit_code = exit_code
        logger.info("shutdown port=%s exit=%s", self.port, exit_code)
        return exit_code

    # ── ``run`` ──────────────────────────────────────────────────────────
    def run(self, *, on_ready: Callable[[Launcher], None] | None = None) -> int:
        """``start`` → block → ``stop``; converts startup failures into exit codes."""
        try:
            self.start()
        except StartupError as exc:
            self._print(exc.lines, headline=exc.headline)
            logger.error("startup.failed exit=%d %s", exc.exit_code, exc.headline)
            self.stop()
            self.exit_code = exc.exit_code
            return exc.exit_code
        except Exception:
            logger.exception("startup.failed (unexpected)")
            self._print(
                [
                    "启动失败：未预期的异常，详见 stderr / launcher.log",
                    "startup aborted: unexpected exception (see the log for the traceback)",
                ]
            )
            self.stop()
            self.exit_code = EXIT_PLUGIN
            return EXIT_PLUGIN

        if on_ready is not None:
            try:
                on_ready(self)
            except Exception:
                logger.exception("on_ready hook failed")
        self.wait()
        return self.stop()

    # ── internals: startup diagnostics ───────────────────────────────────
    def _expose_runtime_warnings(self) -> None:
        ctx = self.ctx
        assert ctx is not None
        for code in self.paths.warnings:
            if code == PORTABLE_UNWRITABLE_WARNING:
                message = (
                    "portable mode requested but "
                    f"{self.paths.portable_candidate or self.paths.app_dir / 'data'} is not "
                    f"writable; data fell back to the default home {self.paths.home_dir}"
                )
                ctx.add_diagnostic(
                    "app",
                    code,
                    message,
                    level="warning",
                    details={
                        "portable_dir": str(self.paths.portable_candidate or ""),
                        "fallback_home": str(self.paths.home_dir),
                        "fallback_data_dir": str(self.paths.data_dir),
                    },
                )
            else:
                ctx.add_diagnostic("app", code, f"runtime warning: {code}", level="warning")

    def _settle_waiting(self) -> None:
        """Give required ``waiting`` plugins up to 5s, then report them (not fatal)."""
        loader = self.loader
        ctx = self.ctx
        assert loader is not None and ctx is not None

        def waiting() -> list[str]:
            return [pid for pid in loader.plugin_ids() if loader.state(pid) == "waiting"]

        pending = waiting()
        if not pending:
            return
        loader.refresh_waiting()
        pending = waiting()
        required = [pid for pid in pending if loader.required(pid)]
        deadline = time.monotonic() + WAITING_GRACE_SECONDS
        while required and time.monotonic() < deadline:
            threading.Event().wait(0.05)
            loader.refresh_waiting()
            pending = waiting()
            required = [pid for pid in pending if loader.required(pid)]
        for plugin_id in pending:
            missing = ", ".join(loader.waiting_for(plugin_id)) or "unknown"
            ctx.add_diagnostic(
                plugin_id,
                "dependency_timeout",
                f"plugin is still waiting for {missing}",
                level="warning",
                details={"waiting_for": list(loader.waiting_for(plugin_id))},
            )
            logger.warning("plugin.waiting id=%s missing=%s", plugin_id, missing)

    def _report_optional_failures(self) -> None:
        loader = self.loader
        assert loader is not None
        lines: list[str] = []
        for plugin_id in loader.plugin_ids():
            if loader.state(plugin_id) != "failed" or loader.required(plugin_id):
                continue
            info = loader.error(plugin_id) or {}
            lines.append(
                f"  {_plugin_label(loader, plugin_id)} — "
                f"{info.get('code', 'plugin_error')}: {info.get('message', '')}"
            )
        if lines:
            self._print(
                lines,
                headline="警告：可选插件加载失败，已跳过（warnings: optional plugin(s) failed）",
            )

    def _required_failures(self) -> list[tuple[str, dict[str, Any]]]:
        loader = self.loader
        assert loader is not None
        failures: list[tuple[str, dict[str, Any]]] = []
        for plugin_id in loader.plugin_ids():
            if loader.state(plugin_id) != "failed":
                continue
            if not loader.required(plugin_id):
                continue
            failures.append((plugin_id, dict(loader.error(plugin_id) or {})))
        return failures

    def _enforce_required(self) -> None:
        """Startup failure matrix: a failed *required* plugin aborts the boot."""
        failures = self._required_failures()
        if not failures:
            return
        exit_code = EXIT_PLUGIN
        lines = [
            "  id@version / 根因 / 修复建议",
        ]
        for plugin_id, info in failures:
            code = str(info.get("code", "plugin_error"))
            lines.append(f"  {_plugin_label(self.loader, plugin_id)}")
            lines.append(f"    cause: {code}: {info.get('message', '')}")
            lines.append(f"    fix:   {_FIX_HINTS.get(code, '查看 launcher.log 并修正该插件或禁用之')}")
            if code == "config_invalid":
                exit_code = EXIT_CONFIG
        raise StartupError(
            exit_code,
            "启动失败：必需插件不可用（startup aborted: a required plugin failed）",
            lines,
        )

    def _check_ui_contract(self) -> None:
        """An overriding UI must serve the CORE routes (``http-api.md`` §1.8/§10.7)."""
        ctx = self.ctx
        http_host = self.http
        if ctx is None or http_host is None:
            return
        record = ctx.service_record("webui")
        winner = record.winner if record is not None else None
        routes = {(method, path) for method, path, _owner in http_host.routes()}
        missing = [f"{method} {path}" for method, path in REQUIRED_UI_ROUTES if (method, path) not in routes]
        if missing:
            message = (
                f"the active webui ({winner or 'none'}) does not serve the CORE route(s): "
                + ", ".join(missing)
            )
            ctx.add_diagnostic(
                winner or "app",
                "ui_contract_incomplete",
                message,
                level="warning",
                details={"missing": missing, "winner": winner},
            )
            logger.warning("ui.contract.incomplete winner=%s missing=%s", winner, missing)

    def _mounted_ids(self) -> list[str]:
        loader = self.loader
        if loader is None:
            return []
        return [pid for pid in loader.plugin_ids() if loader.is_mounted(pid)]

    # ── internals: events, signals, browser ──────────────────────────────
    def _on_stop_request(self, payload: Any = None) -> None:
        reason = "unknown"
        if isinstance(payload, Mapping):
            reason = str(payload.get("reason") or payload.get("source") or "unknown")
        self.request_stop(f"event:{reason}")

    def _install_signal_handlers(self) -> None:
        """``SIGINT`` / ``SIGTERM`` → ordered shutdown (main thread only)."""
        if not self.options.install_signals:
            return
        if threading.current_thread() is not threading.main_thread():
            logger.debug("signal handlers skipped (not the main thread)")
            return
        for name in ("SIGINT", "SIGTERM"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                previous = signal.getsignal(signum)
                signal.signal(signum, self._handle_signal)
            except (ValueError, OSError):  # pragma: no cover - non-main thread / restricted
                logger.debug("signal handler for %s could not be installed", name, exc_info=True)
                continue
            self._signal_state[int(signum)] = previous

    def _restore_signal_handlers(self) -> None:
        state, self._signal_state = dict(self._signal_state), {}
        for signum, previous in state.items():
            with contextlib.suppress(Exception):
                signal.signal(signum, previous)

    def _handle_signal(self, signum: int, frame: Any = None) -> None:
        name = getattr(signal.Signals(signum), "name", str(signum))
        logger.info("app.signal name=%s", name)
        self.request_stop(f"signal:{name}")

    def _maybe_open_browser(self) -> None:
        if self.options.no_browser:
            return
        open_launcher_url(self.url)

    # ── internals: output ────────────────────────────────────────────────
    def _print(self, lines: Sequence[str], *, headline: str | None = None) -> None:
        if self.options.quiet:
            return
        for line in ([headline] if headline else []) + list(lines):
            print(line, flush=True)


# ── browser handoff ─────────────────────────────────────────────────────────


def open_launcher_url(url: str) -> bool:
    """Open ``url`` in the user's browser (never raises)."""
    if not url:
        return False
    try:
        opened = webbrowser.open(url)
    except Exception:
        logger.debug("webbrowser.open failed url=%s", url, exc_info=True)
        return False
    logger.info("browser.open url=%s opened=%s", url, opened)
    return bool(opened)


def _handoff_to_running_instance(paths: RuntimePaths, options: Options) -> int:
    """A launcher already owns this data directory: open its page and exit 0."""
    state = wait_for_instance(paths, attempts=3, delay=0.2)
    if state is None:
        logger.warning("instance.handoff without instance.json data_dir=%s", paths.data_dir)
        if not options.quiet:
            print(
                "Trellis 已在运行，但未能读取 runtime/instance.json 中的端口；"
                "请手动打开已运行实例的页面（端口见 runtime/port.txt）。",
                flush=True,
            )
        return EXIT_OK
    url = f"http://127.0.0.1:{state.port}/"
    logger.info("instance.handoff pid=%s port=%d url=%s", state.pid, state.port, url)
    if not options.quiet:
        print(
            f"Trellis 已在运行（pid={state.pid}），复用端口 {state.port}：{url}",
            flush=True,
        )
    if not options.no_browser:
        open_launcher_url(url)
    return EXIT_OK


# ── public entry points ─────────────────────────────────────────────────────


def bootstrap(options: Options) -> Launcher:
    """Resolve paths and compose the configuration without starting anything."""
    paths = resolve_options_paths(options)
    config = build_config(paths, options)
    return Launcher(options=options, paths=paths, config=config)


def run(argv: Sequence[str] | None = None, *, on_ready: Callable[[Launcher], None] | None = None) -> int:
    """Full process lifecycle: parse → configure → lock → serve → stop.

    ``on_ready`` is invoked once the launcher is serving (embedding/tests); it is
    the documented hook for "request a stop once healthy".
    """
    try:
        options = parse_argv(argv)
    except SystemExit as exc:  # --help / argparse usage error
        return int(exc.code or EXIT_OK)

    configure_stdio()
    if options.version:
        print(f"trellis {__version__} (python {sys.version.split()[0]})", flush=True)
        return EXIT_OK

    home_chooser: Callable[[Path], Path | None] | None = None
    if (
        not options.dump_config
        and not options.dump_config_schema
        and first_run.prompt_is_allowed()
    ):
        home_chooser = first_run.ask_home_directory

    try:
        paths = resolve_options_paths(options, home_chooser=home_chooser)
    except DataDirectoryError as exc:
        message = [
            "启动失败：Home 目录不可用（home directory unavailable）",
            f"  cause: {exc}",
            "  fix:   用 --home 指定可写目录（或设置 YORA_HOME），或修复该目录的权限",
        ]
        for line in message:
            print(line, flush=True)
        logger.error("startup.failed exit=%d home=%s", EXIT_DATA, exc.details)
        return EXIT_DATA

    configure_logging(
        paths,
        level="debug" if options.verbose else "info",
        verbose=options.verbose,
    )
    try:
        return _run_configured(options, paths, on_ready=on_ready)
    finally:
        release_logging()


def _run_configured(
    options: Options,
    paths: RuntimePaths,
    *,
    on_ready: Callable[[Launcher], None] | None = None,
) -> int:
    """Everything after the bootstrap logging is in place (``run`` owns teardown)."""
    try:
        config = build_config(paths, options)
        effective = config.effective()
    except ConfigError as exc:
        _print_config_error(exc, paths)
        return EXIT_CONFIG
    except TrellisError as exc:
        _print_config_error(exc, paths)
        return EXIT_CONFIG

    configure_logging(
        paths,
        level=effective.logging.level,
        verbose=options.verbose,
        file=effective.logging.file,
    )

    if options.dump_config:
        print(format_config_dump(config, paths), end="", flush=True)
        return EXIT_OK
    if options.dump_config_schema:
        print(format_config_schema(config, paths), end="", flush=True)
        return EXIT_OK

    lock = SingleInstanceLock(paths.data_dir)
    if not lock.acquire():
        return _handoff_to_running_instance(paths, options)
    try:
        launcher = Launcher(options=options, paths=paths, config=config, lock=lock)
        return launcher.run(on_ready=on_ready)
    finally:
        lock.release()


def _plugin_label(loader: Loader | None, plugin_id: str) -> str:
    """``id@version`` for diagnostics (just ``id`` when the module never imported)."""
    meta = loader.meta(plugin_id) if loader is not None else None
    version = getattr(meta, "version", None) if meta is not None else None
    return f"{plugin_id}@{version}" if version else plugin_id


def _print_config_error(exc: BaseException, paths: RuntimePaths) -> None:
    details = getattr(exc, "details", None) or {}
    logger.error("config.invalid error=%s details=%s", exc, details)
    lines = [
        "启动失败：配置错误（startup aborted: invalid configuration）",
        f"  cause: {getattr(exc, 'code', 'config_invalid')}: {exc}",
    ]
    layer = details.get("layer") if isinstance(details, Mapping) else None
    path = details.get("path") if isinstance(details, Mapping) else None
    pointer = details.get("pointer") if isinstance(details, Mapping) else None
    if layer:
        lines.append(f"  layer: {layer}")
    if path:
        lines.append(f"  file:  {path}")
    if pointer:
        lines.append(f"  at:    {pointer}")
    lines.append(f"  home:  {paths.home_dir} ({paths.home_source})")
    lines.append(
        "  fix:   修正该文件后重启；--dump-config 可打印四层合成结果（若各层可解析）"
    )
    for line in lines:
        print(line, flush=True)
