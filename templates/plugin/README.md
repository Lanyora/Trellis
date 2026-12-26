# Trellis plugin template

A minimal, runnable standard-package plugin. It provides the
`example.template` service and `GET /api/template/greet?name=...`, and it imports
only `trellis.sdk` plus Pydantic for the configuration model.

## Copy it

1. Copy this directory to `<workspace>/plugins/<your_plugin>/` (or keep it in your own
   project and point `PluginHarness` at it). If you keep the bundled `tests/`
   inside that directory, use a valid Python identifier as the directory name
   (for example `my_plugin`) so pytest can import the package when the plugin
   uses relative imports.
2. Rename every coupled identifier together:
   - `PLUGIN.id` / `PLUGIN.name` (the plugin id);
   - `PLUGIN.provides` and the matching `ctx.provide("example.template", ...)`
     service key;
   - `ROUTE` and the route registered in `apply`;
   - the test's expected plugin id, service key, route and greeting (the bundled
     test reads `PLUGIN.id`, `PLUGIN.provides[0]` and `ROUTE` from this source,
     so keep those constants authoritative);
   - the README title/examples if you publish them.
3. Keep `Config` deriving from `PluginConfig` (`extra="forbid"` is inherited).
4. Keep `requires_launcher` aligned with `docs/plugin-sdk.md`; for the current
   0.1 line use `~=0.1.0`.
5. Write registrations in `apply` (service, routes, events). Long work belongs in
   `ctx.jobs`; do not block `apply` and do not register routes from job threads.
6. Run the test after renaming: `python -m pytest templates/plugin` (or the
   copied test path).

## Run its test

From the repository root:

```bash
python -m pytest templates/plugin
```

The root suite configures `testpaths = ["tests"]`, so template tests are **not**
collected by the repository-wide run; they are run explicitly with the command
above. Plugin authors can also copy the test into their own project, where
`trellis` is installed as a dependency.

The bundled test is intentionally a **generic contract test** that stays valid
after you copy and customize this plugin. The repository-root
`tests/test_plugin_template.py` owns the separate copy/rename/package-relative-
import meta-check against a temporary copy; it never rewrites this template or
your customized plugin.
