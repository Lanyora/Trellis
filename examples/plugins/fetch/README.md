# Fetch example plugin

A complete, loadable standard-package plugin that demonstrates the `trellis.sdk`
author surface. Copy `examples/plugins/fetch/` into `<workspace>/plugins/fetch/` (or
load it with `PluginHarness`) to try it.

- `Config.url` is fetched with `urllib.request`; `Config.timeout_s` defaults to
  **5 seconds** and can be shortened in tests.
- The network request runs in a managed `ctx.jobs` task, never in `apply`.
- The job calls `job.checkpoint()` between chunks, so cancellation and unload
  are cooperative. Cancellation cannot interrupt a blocked `urlopen`/socket
  `read`; the socket timeout bounds that wait, and checkpoint takes effect only
  when control returns to the job function.
- `GET /api/fetch/status` returns the service snapshot and latest job;
  `POST /api/fetch/run` starts a fetch and returns the job snapshot.
- Service and routes are owned by the activation and are removed when the
  plugin is disabled or unloaded. Jobs are cancelled cooperatively; unload waits
  about two seconds for workers, so a task blocked in I/O with a long socket
  timeout may leave a daemon thread temporarily and cannot be promised to exit
  instantly.

Contract coverage lives in `tests/test_plugin_tutorial.py`; the walkthrough is
`docs/plugin-tutorial.md`.
