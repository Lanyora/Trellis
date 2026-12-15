"""``PluginHarness``: isolated host assembly for plugin contract tests."""

from __future__ import annotations

import contextlib
import shutil
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from trellis import __version__
from trellis.kernel.errors import PluginMetaError, UnknownEntityError
from trellis.kernel.jobs import JobInfo, JobState
from trellis.kernel.plugin import validate_plugin_id
from trellis.services.http import DefaultHttpHost
from trellis.services.plugins import DefaultPluginManager, PluginRecord, PluginState
from trellis.services.webui import DefaultWebUIHost

from ._http import HttpClient
from ._kernel import Kernel, build_kernel

__all__ = ["PluginHarness"]

_INDEX_HTML = (
    "<!doctype html>\n"
    '<html lang="en"><head><meta charset="utf-8">'
    "<title>Trellis test UI</title></head>"
    '<body><div id="test-ui"></div></body></html>\n'
)


class PluginHarness:
    """A small isolated Trellis host for one plugin's contract tests.

    The harness owns a temporary home (configuration, plugin directory, data
    and cache), optionally a real loopback ``DefaultHttpHost`` and a real
    ``DefaultWebUIHost``.  Plugins are copied from their source tree and loaded
    through the normal loader path, so lifecycle, jobs and cleanup run exactly
    as they do in the launcher.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        launcher_version: str | None = None,
        http: bool = False,
        webui: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.launcher_version = launcher_version or __version__
        self._http_enabled = bool(http)
        self._webui_enabled = bool(webui)
        self._closed = False
        self._close_lock = threading.Lock()

        self._kernel: Kernel = build_kernel(
            self.root,
            launcher_version=self.launcher_version,
            with_paths=True,
            plugin_dir=self.root / "plugins",
            builtin_modules=(),
            entry_points=(),
            required_ids=(),
        )
        self._ctx = self._kernel.ctx
        self._loader = self._kernel.loader
        self._manager = self._kernel.manager

        self.http: DefaultHttpHost | None = None
        self.http_url: str | None = None
        self.client: HttpClient | None = None
        self.webui: DefaultWebUIHost | None = None

        if self._http_enabled:
            host = DefaultHttpHost(self._ctx, port=0)
            self._ctx.provide_kernel("http", host)
            self.http = host
            self.http_url = host.base_url
            self.client = HttpClient(host.port)

        if self._webui_enabled:
            web_root = self.root / "webui-root"
            web_root.mkdir(parents=True, exist_ok=True)
            (web_root / "index.html").write_text(_INDEX_HTML, encoding="utf-8")
            ui_host = DefaultWebUIHost(
                self._ctx,
                plugin_id="harness",
                name="Trellis test UI",
                version=self.launcher_version,
                web_root=web_root,
            )
            self._ctx.provide("webui", ui_host)
            if self.http is not None:
                # The harness UI owns its own routes; plugin route tests should
                # avoid registering the same paths (or pass ``webui=False``).
                ui_host.mount(self.http.router_for("harness-webui"))
            self.webui = ui_host

    # ── lifecycle ────────────────────────────────────────────────────────

    def __enter__(self) -> PluginHarness:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        """Stop HTTP, dispose plugins, close the manager/context; idempotent."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if self.http is not None:
            with contextlib.suppress(Exception):
                self.http.stop(timeout=3.0)
        with contextlib.suppress(Exception):
            self._loader.dispose_all()
        if self.webui is not None:
            with contextlib.suppress(Exception):
                self.webui.close()
        with contextlib.suppress(Exception):
            self._manager.close()
        with contextlib.suppress(Exception):
            self._ctx.close(timeout=3.0)

    # ── plugin loading ───────────────────────────────────────────────────

    def load(
        self,
        path: Path | str,
        *,
        plugin_id: str | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> PluginRecord:
        """Load one plugin source into the isolated home.

        **All** plugins already installed in the harness are re-discovered and
        re-applied (the loader has no incremental single-entry API), so use
        :meth:`load_many` when several plugins must be mounted once together.
        ``config`` is written to the temporary USER configuration layer
        (``<root>/data/launcher.local.yml``), never injected as a snapshot.
        ``plugin_id`` names the installed copy; for a successfully resolved
        plugin it must match the declared ``PLUGIN.id``.  A plugin whose import
        or metadata resolution fails returns a failed record with the loader's
        real error instead of an id-mismatch error.
        """
        if self._closed:
            raise RuntimeError("PluginHarness is closed")
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"plugin path does not exist: {source}")
        if plugin_id is not None:
            validate_plugin_id(plugin_id)
        configs = (
            {plugin_id: config}
            if plugin_id is not None and config is not None
            else None
        )
        single_config = config if plugin_id is None else None
        records = self._load_batch(
            [(source, plugin_id)],
            configs=configs,
            single_config=single_config,
        )
        return next(iter(records.values()))

    def load_many(
        self,
        sources: Iterable[Path | str] | Mapping[str, Path | str],
        *,
        configs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, PluginRecord]:
        """Install and load several plugin sources in one loader pass.

        ``sources`` may be an iterable of paths, or a mapping of expected
        plugin id -> path.  All sources are copied into the isolated home
        first; exactly one ``discover``/configuration/``apply_all`` pass then
        mounts them together.  Use this for multi-plugin tests (service
        overrides, dependency order, shared cleanup) so one plugin's ``apply``
        runs once and its service object stays stable.

        ``configs`` is keyed by the declared plugin id (the id in ``PLUGIN``)
        and is written to the temporary USER configuration layer before
        ``apply_all``.  Duplicate install destinations/declared ids, missing
        config ids and id mismatches raise :class:`PluginMetaError`; a plugin
        whose import or metadata resolution fails is returned as a failed
        record with the real loader error.
        """
        if self._closed:
            raise RuntimeError("PluginHarness is closed")
        if isinstance(sources, Mapping):
            items: list[tuple[Path, str | None]] = []
            for expected_id, raw_path in sources.items():
                validate_plugin_id(expected_id)
                items.append((Path(raw_path), expected_id))
        else:
            items = [(Path(raw_path), None) for raw_path in sources]
        if not items:
            raise ValueError("load_many() requires at least one plugin source")
        return self._load_batch(items, configs=configs)

    def _load_batch(
        self,
        items: list[tuple[Path, str | None]],
        *,
        configs: Mapping[str, Mapping[str, Any]] | None = None,
        single_config: Mapping[str, Any] | None = None,
    ) -> dict[str, PluginRecord]:
        installed = self._install_many(items)
        entries = self._loader.discover()
        resolved: list[tuple[Path, Path, str | None, Any]] = []
        for source, expected_id, destination in installed:
            entry = self._entry_for_destination(entries, destination)
            if entry is None:
                if self._looks_discoverable(destination):
                    raise PluginMetaError(
                        f"plugin at {source} was not discovered after install: "
                        "another installed source likely declares the same "
                        f"PLUGIN.id ({destination.name}); loader entries are "
                        "keyed by the declared id"
                    )
                raise PluginMetaError(
                    f"plugin at {source} was not discovered under "
                    f"{self.root / 'plugins'}; use a .py/.pyz file or a directory "
                    "with __init__.py/plugin.yml"
                )
            error = self._loader.error(entry.id)
            if expected_id is not None and error is None and entry.id != expected_id:
                raise PluginMetaError(
                    f"plugin at {source} declares id {entry.id!r}, "
                    f"but plugin_id={expected_id!r} was requested"
                )
            resolved.append((source, destination, expected_id, entry))

        if configs:
            resolved_ids = {
                entry.id
                for _source, _destination, _expected, entry in resolved
                if self._loader.error(entry.id) is None
            }
            failed_expected = {
                expected
                for _source, _destination, expected, entry in resolved
                if expected is not None and self._loader.error(entry.id) is not None
            }
            target_configs: dict[str, Mapping[str, Any]] = {}
            for plugin_id, config in configs.items():
                if plugin_id in resolved_ids:
                    target_configs[plugin_id] = config
                elif plugin_id in failed_expected:
                    # The source did not resolve, so its declared id is unknown;
                    # return the real failure instead of raising config errors.
                    continue
                else:
                    raise PluginMetaError(
                        f"configs key {plugin_id!r} does not match any declared "
                        "plugin id in this load_many() batch"
                    )
            for plugin_id, config in target_configs.items():
                self._kernel.config.set_plugin(plugin_id, dict(config))

        if single_config is not None:
            entry = resolved[0][3]
            if self._loader.error(entry.id) is None:
                self._kernel.config.set_plugin(entry.id, dict(single_config))

        self._loader.apply_all()
        return {entry.id: self._manager.get(entry.id) for _, _, _, entry in resolved}

    def wait(
        self,
        plugin_id: str,
        state: str | PluginState = "active",
        timeout: float = 5.0,
    ) -> PluginRecord:
        """Poll until the plugin reaches ``state`` or the deadline expires."""
        target = state.value if isinstance(state, PluginState) else str(state)
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            record = self._manager.get(plugin_id)
            if record.state.value == target:
                return record
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"plugin {plugin_id!r} did not reach state {target!r} within "
                    f"{timeout}s (current: {record.state.value})"
                )
            time.sleep(min(0.01, remaining))

    def get(self, plugin_id: str) -> PluginRecord:
        return self._manager.get(plugin_id)

    def service(self, key: str) -> Any | None:
        return self._ctx.get(key)

    def jobs(self, plugin_id: str) -> list[JobInfo]:
        return [
            job
            for job in self._ctx.job_registry.snapshot()
            if job.plugin_id == plugin_id
        ]

    @property
    def manager(self) -> DefaultPluginManager:
        return self._manager

    def assert_clean(self, plugin_id: str, timeout: float = 3.0) -> None:
        """Wait until the plugin has no active state, services, jobs or threads."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        problem = ""
        while True:
            try:
                record: PluginRecord | None = self._manager.get(plugin_id)
            except UnknownEntityError:
                record = None
            state_problem = ""
            if record is not None and record.state in (
                PluginState.ACTIVE,
                PluginState.OVERRIDDEN,
            ):
                state_problem = f"state={record.state.value}"

            residual_services: list[str] = []
            for key, service_record in self._ctx.services().items():
                if service_record.winner == plugin_id or any(
                    candidate.plugin_id == plugin_id
                    for candidate in service_record.candidates
                ):
                    residual_services.append(key)

            active_jobs = [
                job
                for job in self._ctx.job_registry.snapshot()
                if job.plugin_id == plugin_id
                and job.state in (JobState.QUEUED, JobState.RUNNING)
            ]
            thread_prefix = f"trellis-job-{plugin_id}"
            lingering = [
                thread.name
                for thread in threading.enumerate()
                if thread.name == thread_prefix
                or thread.name.startswith(thread_prefix + "-")
            ]

            problems: list[str] = []
            if state_problem:
                problems.append(state_problem)
            if residual_services:
                problems.append(f"services={sorted(residual_services)}")
            if active_jobs:
                problems.append(f"jobs={[job.id for job in active_jobs]}")
            if lingering:
                problems.append(f"threads={lingering}")
            if not problems:
                return
            problem = ", ".join(problems)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"plugin {plugin_id!r} is not clean after {timeout}s: {problem}"
                )
            time.sleep(min(0.01, remaining))

    # ── internals ────────────────────────────────────────────────────────

    def _install_many(
        self, items: list[tuple[Path, str | None]]
    ) -> list[tuple[Path, str | None, Path]]:
        plugins_dir = (self.root / "plugins").resolve()
        planned: list[tuple[Path, str | None, Path]] = []
        sources_by_destination: dict[Path, Path] = {}
        for source, expected_id in items:
            if not source.exists():
                raise FileNotFoundError(f"plugin path does not exist: {source}")
            if expected_id is not None:
                # Validate BEFORE using the id in any filesystem path.
                validate_plugin_id(expected_id)
            destination = self._destination_for(source, expected_id, plugins_dir)
            previous = sources_by_destination.get(destination)
            if previous is not None:
                raise PluginMetaError(
                    "multiple plugin sources map to the same isolated destination "
                    f"{destination}: {previous} and {source}; pass a mapping of "
                    "distinct plugin ids or rename one source"
                )
            sources_by_destination[destination] = source
            planned.append((source, expected_id, destination))

        plugins_dir.mkdir(parents=True, exist_ok=True)
        for source, _expected_id, destination in planned:
            if source.resolve() == destination:
                continue
            if destination.exists():
                if destination.is_dir():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            if source.is_dir():
                shutil.copytree(
                    source,
                    destination,
                    ignore=shutil.ignore_patterns(
                        "__pycache__", "*.pyc", ".pytest_cache"
                    ),
                )
            else:
                shutil.copy2(source, destination)
        return planned

    def _destination_for(
        self, source: Path, expected_id: str | None, plugins_dir: Path
    ) -> Path:
        if expected_id is not None:
            base = expected_id.replace(".", "_")
            if source.is_dir():
                name = base
            else:
                suffix = source.suffix if source.suffix in (".py", ".pyz") else ".py"
                name = f"{base}{suffix}"
        else:
            name = source.name
        if not name or name in (".", ".."):
            raise PluginMetaError(
                f"plugin source {source} has no usable install name"
            )
        destination = (plugins_dir / name).resolve()
        try:
            destination.relative_to(plugins_dir)
        except ValueError as exc:
            raise PluginMetaError(
                f"plugin install destination escapes the isolated plugins directory: "
                f"{destination}"
            ) from exc
        if destination == plugins_dir:
            raise PluginMetaError(
                f"plugin source {source} would install over the plugins directory"
            )
        return destination

    def _entry_for_destination(self, entries: list[Any], destination: Path) -> Any | None:
        target = destination.resolve()
        for entry in entries:
            if Path(str(entry.module)).resolve() == target:
                return entry
        return None

    def _looks_discoverable(self, destination: Path) -> bool:
        name = destination.name
        if name.startswith(("_", ".")) or name == "__pycache__":
            return False
        if destination.is_file():
            return destination.suffix in (".py", ".pyz")
        if destination.is_dir():
            return (destination / "__init__.py").is_file() or (
                destination / "plugin.yml"
            ).is_file()
        return False
