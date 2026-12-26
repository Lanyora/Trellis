# 工作插件教程：网络请求、5 秒超时、后台任务与卸载清理

> 对应示例：[examples/plugins/fetch/](../examples/plugins/fetch/)；可复制骨架：[templates/plugin/](../templates/plugin/)；稳定导入面与测试工具见 [plugin-sdk.md](plugin-sdk.md)。本教程中的完整文件与仓库测试都能在当前仓库测试环境中运行；节选代码块均标注了对应源文件。`trellis.sdk` 与 `trellis.testing` 随 wheel 发布；`examples/`、`templates/`、`docs/` 只存在于源码仓库，不随 wheel 分发。

## 1. 先从一个能加载的插件开始

标准目录插件只需要一个 `__init__.py`（或 `plugin.yml` + 入口），导出 `PLUGIN`、`Config`、`apply`。下面是模板的**完整文件**（与 `templates/plugin/__init__.py` 一致）：

```python
"""Copyable Trellis plugin skeleton.

This is a standard-package plugin: copy the whole directory, rename the id and
route, and keep plugin code importing only ``trellis.sdk`` plus the standard
library or your own declared dependencies.
"""

from __future__ import annotations

from pydantic import Field

from trellis.sdk import (
    HttpRequest,
    HttpResponse,
    PluginConfig,
    PluginContext,
    PluginMeta,
    json_response,
)

__all__ = ["PLUGIN", "ROUTE", "Config", "Greeter", "apply"]

#: The HTTP endpoint; the template test reads this constant so renaming it in
#: one place keeps both the plugin and its contract test in sync.
ROUTE = "/api/template/greet"


class Config(PluginConfig):
    """Configuration model: ``PluginConfig`` already forbids unknown keys."""

    greeting: str = Field(
        default="hello",
        title="Greeting",
        description="Word used at the start of every reply",
    )


PLUGIN = PluginMeta(
    id="example.template",
    name="Plugin template",
    version="0.1.0",
    description="A copyable plugin skeleton with a service and one HTTP route",
    author="Your Name",
    icon="plugin",
    requires_launcher="~=0.1.0",
    provides=("example.template",),
    inject=("http",),
    priority=0,
)


class Greeter:
    """A tiny service value; replace it with your plugin's public behavior."""

    def __init__(self, greeting: str) -> None:
        self.greeting = greeting

    def greet(self, name: str) -> str:
        return f"{self.greeting}, {name}!"


def apply(ctx: PluginContext, config: Config) -> None:
    """Register the service and its HTTP endpoint on the plugin's own lane."""
    service = Greeter(config.greeting)
    ctx.provide("example.template", service, priority=PLUGIN.priority)
    router = ctx.require("http").router_for(ctx.plugin_id)

    def handle(request: HttpRequest) -> HttpResponse:
        name = request.query_one("name", "Trellis") or "Trellis"
        return json_response({"message": service.greet(name)})

    router.route("GET", ROUTE, handle)
```

要点：

- 插件代码只从 `trellis.sdk` 和标准库/声明过的依赖导入；不要 `import trellis.kernel.*` 或 `trellis.services.*`。
- `Config` 继承 `PluginConfig`，未知字段自动被拒绝。
- `requires_launcher` 按当前 0.1 兼容线写 `~=0.1.0`。
- 路由通过注入的 `http` 服务 `router_for(ctx.plugin_id)` 注册。**没有 `ctx.http.mount()`**，也不要从任务线程里注册路由。
- `ctx.on(...)` 已经自动归属当前插件激活，直接写 `ctx.on("...", callback)` 即可；不要再包 `ctx.effect(lambda: ctx.on(...))`。

试跑模板（在仓库根目录）：

```bash
python -m pytest templates/plugin
```

模板自带测试用 `PluginHarness` 真实加载插件并请求其路由，是可复制保留的通用契约测试。根测试集 `testpaths = ["tests"]`，所以模板测试不会被全量运行重复收集；根测试 `tests/test_plugin_tutorial.py` 也覆盖了模板能加载，而 `tests/test_plugin_template.py` 在临时副本上单独验证“复制、改名、服务键/路由修改、加入包内相对导入”的流程（不会改动仓库模板，也不会改写用户定制后的模板测试）。

## 2. 示例插件：真实 HTTP + 受管后台任务

`examples/plugins/fetch/__init__.py` 是一个完整示例。下面按讲解顺序引用其中的**节选**（完整文件以仓库源文件为准）。它的配置把 URL 和超时暴露给用户：

```python
# 节选，完整文件见 examples/plugins/fetch/__init__.py
class Config(PluginConfig):
    url: str = Field(default="https://example.invalid/data", title="URL")
    timeout_s: float = Field(default=5.0, gt=0, le=60, title="Timeout (seconds)")
```

默认 **5 秒**；测试传入 `{"timeout_s": 0.2}` 即可缩短，不需要等 5 秒。

### 2.1 为什么网络请求不能放在 `apply`

`apply` 运行在插件的生命周期执行道上。在里面同步做网络请求会卡住该插件的启用/重载：

- 同一插件的写操作会被拒绝（`plugin_write_busy`）；
- 其他插件虽然有自己的执行道，但启动/状态会变得不可预期；
- 卸载时没有受管的取消点。

所以 `apply` 只负责注册服务/路由，然后立即返回（节选，完整文件见 `examples/plugins/fetch/__init__.py`）：

```python
# 节选，完整文件见 examples/plugins/fetch/__init__.py
def apply(ctx: PluginContext, config: Config) -> None:
    service = FetchService()
    ctx.provide("fetch", service, priority=PLUGIN.priority)
    router = ctx.require("http").router_for(ctx.plugin_id)
    router.route("GET", "/api/fetch/status", handle_status)
    router.route("POST", "/api/fetch/run", handle_start)
```

`handle_start` 里调用 `ctx.jobs.submit("fetch", fetch, timeout=config.timeout_s)`，返回一个 `Job`。HTTP 请求只负责触发，真正的下载在插件的受管工作池里。

### 2.2 在任务里做真实网络请求并观察取消

节选（完整文件见 `examples/plugins/fetch/__init__.py`）：

```python
# 节选，完整文件见 examples/plugins/fetch/__init__.py
def fetch(job: Job) -> dict[str, object]:
    job.checkpoint()
    request = urllib.request.Request(config.url)
    with urllib.request.urlopen(request, timeout=config.timeout_s) as response:
        status = getattr(response, "status", None) or response.getcode()
        chunks: list[bytes] = []
        while True:
            job.checkpoint()          # 取消/超时在这里协作式抛出
            chunk = response.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    ...
    return {"status": status, "bytes": ...}
```

两层超时的分工：

- `urllib.request.urlopen(..., timeout=config.timeout_s)` 负责阻塞 socket 的单次读写超时；
- `ctx.jobs.submit(..., timeout=config.timeout_s)` 负责整个任务的执行预算（从 worker 真正开始执行时计时），并让 `job.checkpoint()`/`job.sleep()` 在到期后抛 `JobTimeoutError`。

默认都为 5 秒；测试可把 `timeout_s` 设为 `0.2` 验证短超时路径。任务线程可以更新服务状态（像 `FetchService` 那样加锁），但**不能**调用 `ctx.provide/on/effect/adopt`，也不能注册路由。

**协作取消的边界**：`job.cancel()`/插件卸载只会设置取消请求。如果任务正阻塞在 `urlopen`/socket `read` 中，取消不会打断这个阻塞调用；`checkpoint()` 只有在控制返回任务函数后才会生效。因此：

- 必须为 socket 设置合理的 `timeout`（示例默认 5 秒，测试用更短值），不要依赖取消去打断无超时的 I/O；
- 不能断言“卸载瞬间线程必退”。loader 关闭激活时只等待协作 worker 约 2 秒（`DEFAULT_CLOSE_TIMEOUT_S`）；仍未返回的守护线程会记录残留告警，Python 无法强杀；
- 运行任务时用 `job.wait(timeout)` / 轮询到截止时间；测试不要因一次取消就假设线程立即消失。

### 2.3 任务状态与 HTTP 端点

- `POST /api/fetch/run` 启动任务并返回 `202` + `JobInfo` 快照；
- `GET /api/fetch/status` 返回服务快照和最近一次任务；
- 测试客户端可以直接访问这两个路由（非 GET 自动带 `X-Trellis-Client`）。

示例的服务还保存了 `last_job` 句柄，契约测试用它验证任务确实被取消。业务插件也可以只通过 `ctx.jobs.list()/get()` 查询。

## 3. 卸载清理：服务、路由、任务、线程

加载时：

1. `ctx.provide("fetch", ...)` 把服务注册进当前激活的 EffectStack；
2. `router_for(...).route(...)` 把路由注册到该插件的路由表并归属当前激活；
3. `ctx.jobs.submit(...)` 的池绑定当前激活代次。

禁用/卸载时 loader 先关闭激活代次：取消 queued/running 任务并等待协作 worker（最多约 2 秒）；随后回卷插件注册：路由撤销、服务提供者移除。对于遵守 token 且未被阻塞在无超时 I/O 里的任务，finally 后的结果应当是：

- `harness.service("fetch") is None`；
- `harness.http.routes()` 中没有 `owner == "example.fetch"` 的路由；
- 旧 `Job` 句柄的最终状态是 `CANCELLED`（`cancel_reason` 为 `"plugin_unloaded"` 或 `"user"`）；
- 没有 `trellis-job-example.fetch-*` 线程。

任务函数不观察 token，或阻塞在 `urlopen`/socket `read` 里时，Python 无法强杀线程；此时可能暂时仍能看到守护线程和 `jobs_lingering` 告警。所以示例在每次 `read` 前调用 `job.checkpoint()`，并始终设置 socket timeout；测试用短 `timeout_s`，并可轮询确认清理，而不是假设取消瞬间线程必退。

## 4. 写契约测试

### 4.1 用 `PluginHarness` 真实加载

节选（完整可运行测试见 `tests/test_plugin_tutorial.py`）：

```python
# 节选，完整可运行测试见 tests/test_plugin_tutorial.py
from pathlib import Path
from trellis.testing import PluginHarness

PLUGIN = Path(__file__).resolve().parents[1] / "examples" / "plugins" / "fetch"

with PluginHarness(tmp_path / "workspace", http=True) as harness:
    harness.load(PLUGIN, plugin_id="example.fetch", config={"url": url})
    harness.wait("example.fetch")
    started = harness.client.post("/api/fetch/run").json
    ...
```

`load(..., config=...)` 把配置写入临时工作空间的 USER 配置层，再走正常的 discover/apply；`launcher_version` 默认是 `trellis.__version__`，因此 `requires_launcher` 的门控也会真实执行。`wait` 轮询到目标状态，`assert_clean` 验证卸载后的服务/任务/线程残留。

**多插件与覆盖链**：`load()` 与 `load_many()` 都会重新发现并应用隔离工作空间中**所有**已安装插件（生产 Loader 是整批 discover/apply，没有增量单插件入口）。因此不要在测试里先 `load(A)` 再 `load(B)` 来期望 A 的服务对象保持不变；需要多个插件同时挂载时，用一次批量装载：

```python
# 节选，完整测试见 tests/test_testing_kit.py::test_harness_load_many_keeps_instances_and_override_chain
records = harness.load_many(
    {"acme.a": path_a, "acme.b": path_b},
    configs={"acme.a": {"label": "configured"}},
)
assert records["acme.a"].state.value == "active"
assert records["acme.b"].state.value == "overridden"
chain = harness.manager.override_chain("shared")
```

`load_many(sources, *, configs=None)` 支持路径序列或“期望插件 id -> 路径”的映射；`configs` 以声明 id 为键。它先把所有源安装到隔离工作空间，再执行一次 discover/配置/`apply_all`，因此 A、B 的 `apply` 各执行一次、服务对象身份稳定，覆盖链与优先级也按真实选举产生。重复的安装目标/声明 id、未知配置 id 或 id 不匹配会抛 `PluginMetaError`；导入失败则作为失败记录返回真实 loader 错误，返回字典的键是该 loader 实际 entry id（导入失败通常是 fallback id，不一定是映射传入的 expected id）。

注意校验时序：安装目标重名在复制前拒绝；声明 id 重复、未知配置 id、expected id 不匹配等校验在安装并 `discover()` 之后进行，因此失败时先前 active 插件可能已被卸载，且已复制的源副本可能仍留在 `<root>/plugins/`。批量测试应使用一次性隔离 harness，或在失败后整批重新装载。

测试本地 HTTP 服务时，用 loopback 地址（`127.0.0.1` 随机端口）；`PluginHarness` 自身不发起外网请求，但**不阻止被测插件联网**，因此仓库测试仍应配置 loopback 和短超时。超时测试用很短的 `timeout_s`，并轮询任务终态到截止时间（不要裸 `sleep` 赌线程先后）。

### 4.2 一个最小 fixture

```python
import pytest
from trellis.testing import PluginHarness

@pytest.fixture
def harness(tmp_path):
    with PluginHarness(tmp_path / "workspace", http=True) as h:
        yield h
```

### 4.3 覆盖哪些行为

仓库中的 [`tests/test_plugin_tutorial.py`](../tests/test_plugin_tutorial.py) 用真实 loopback HTTP 服务覆盖：

- 成功拉取，并断言默认 `timeout_s == 5.0`；
- 短超时/HTTP 失败，任务进入 `timed_out` 或 `failed` 而不是成功；
- 触发任务后通过 `Job` 句柄取消，状态变为 `cancelled`；
- 禁用后服务/路由/任务/线程清理，`assert_clean` 通过；
- 模板插件能加载并服务其路由。

运行：

```bash
python -m pytest tests/test_plugin_tutorial.py
```

多插件一次批量装载与优先级覆盖链（A 的 `apply` 只执行一次，B 重新加载后 A 的服务对象身份不变）在 [`tests/test_testing_kit.py`](../tests/test_testing_kit.py) 的 `test_harness_load_many_keeps_instances_and_override_chain` 中；该文件还覆盖 harness 的配置层、HTTP/CSRF、版本不兼容、生命周期、并发任务、短超时、WebUI 和关闭幂等。`tests/test_plugin_template.py` 在临时副本上验证模板复制/改名/服务键与路由修改/包内相对导入；`tests/test_sdk_surface.py` 锁定 `trellis.sdk.__all__` 与错误/枚举契约。

## 5. 常见错误清单

- 在 `apply` 里直接 `urlopen`，而不是 `ctx.jobs.submit`；
- 用裸 `threading.Thread` / `Timer` 做后台任务而不登记 disposer；
- 在任务线程里 `ctx.provide(...)`/`router.route(...)`（需要时用 `ctx.jobs.run_on_lane(short_callback)`）；
- 使用不存在的 `ctx.http.mount()`，而不是 `ctx.require("http").router_for(ctx.plugin_id)`；
- 重复登记监听：`ctx.effect(lambda: ctx.on(...))`；
- 用 `>=0.1.0` 表达当前兼容线（新插件应用 `~=0.1.0`）；
- 多插件测试连续 `load(A)`/`load(B)` 而不用一次 `load_many([...])`，导致 A 被重新发现/应用；
- 假设取消会打断阻塞的 `urlopen`/socket `read`，或卸载后线程一定瞬间消失；
- 测试中用 `sleep` 等任务结束，而不是 `wait` / 轮询 / `Event`；或超时测试等满 5 秒默认值。
