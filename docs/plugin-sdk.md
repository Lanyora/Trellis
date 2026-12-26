# 插件 SDK 与契约测试

> 面向插件作者。`docs/plugin-api.md` 说明插件形态、生命周期与覆盖机制；本文定义**稳定导入面**、**契约测试工具**和**版本兼容/弃用策略**。教程见 [plugin-tutorial.md](plugin-tutorial.md)，示例见 `examples/plugins/fetch/`，可复制骨架见 `templates/plugin/`。
>
> **发布范围**：`trellis.sdk` 与 `trellis.testing` 位于 `src/trellis/`，随 wheel 发布；`examples/`、`templates/`、`docs/` 只存在于源码仓库，不随 wheel 分发。

## 1. 稳定导入面

插件代码只应依赖两个入口：

```python
from trellis.sdk import ...       # 运行时 API
from trellis.testing import ...   # 仅测试代码使用
```

`trellis.sdk` 是**纯重新导出面**：下面每个名字都与内核/服务包中的定义是同一个对象，没有第二份实现。`trellis.sdk.__all__` 就是完整的稳定集合：

- 插件形态与配置：`PluginMeta`、`PluginConfig`、`PluginContext`、`Disposer`
- 受管后台任务：`PluginJobs`、`Job`、`JobState`、`JobInfo`、`JobErrorInfo`
- HTTP：`HttpHost`、`HttpRequest`、`HttpResponse`、`Router`、`Handler`、`json_response`、`text_response`、`bytes_response`、`error_envelope`、`error_response`、`redirect`
- WebUI：`WebUIHost`、`Widget`、`SettingPanel`、`SlotKey`、`WebUICapability`、`IconRef`
- 服务与插件管理：`ConfigService`、`PluginManager`、`PluginRecord`、`PluginState`、`ChangeResult`、`PathsService`、`ThemeService`
- 配置 DTO（`ConfigService` / `PluginRecord` 公开签名使用）：`ConfigChange`、`ConfigConflictError`、`ConfigDump`、`ConfigLayer`、`ConfigSource`、`DataConfig`、`EffectiveConfig`、`InsertEntry`、`LoggingConfig`、`ServerConfig`
- 插件索引 DTO：`CompatibilityReport`、`Diagnostic`、`OverrideEntry`、`PluginErrorInfo`、`ServicesSnapshot`、`ServiceRecord`、`ServiceCandidate`
- 主题与路径 DTO/枚举：`ThemeManifest`、`ThemeMode`、`ThemeRecord`、`PathKey`、`OpenAction`
- 错误：`TrellisError`、`ConfigError`、`ConfigInvalidError`、`ConfigVersionError`、`PluginError`、`PluginMetaError`、`PluginImportError`、`PluginApplyError`、`PluginRequiredError`、`IncompatibleError`、`PluginWriteBusyError`、`ReservedServiceError`、`ServiceMismatchError`、`ServiceUnavailableError`、`CapabilityUnavailableError`、`UnknownEntityError`、`InvalidRequestError`、`MissingParamError`、`OpenFailedError`、`EffectClosedError`、`HttpError`、`JobError`、`JobCancelledError`、`JobTimeoutError`、`JobQueueFullError`、`ActivationScopeError`、`ActivationClosedError`

`trellis.sdk` 的协议/门面签名引用的公开 DTO 与错误类型都在上述导出集合内，插件作者不需要为了一个返回类型再导入 `trellis.kernel.*` / `trellis.services.*`。`PluginConfig` 是 `pydantic.BaseModel` 的子类，默认 `extra="forbid"`；插件的 `Config` 应继承它。`PluginMeta` 的字段、插件的 `PLUGIN` / `Config` / `apply` 形态（含类形态）仍是 Loader 的鸭子类型契约，**没有**额外的运行期插件基类。

### 1.1 哪些是保证，哪些不是

**稳定保证**：

- `trellis.sdk` 导出的名字、对象身份与上述语义；
- `trellis.testing` 的 `PluginHarness`、`HttpClient`、`HttpResult`；
- 插件形态：Loader 按 `PLUGIN`、`Config`、`apply`（或单个带这三个属性的类）解析；
- 文档中列出的 `ctx` 服务键及其协议方法。

**不保证（实现细节，不要从插件导入）**：

- `trellis.kernel.*`、`trellis.services.*`、`trellis.plugins.*` 的具体模块路径和私有符号；
- `Context`、`Loader`、`EffectStack`、`JobHub`、`ReloadQueue`、`Default*` 实现类；
- `build_*` / `validate_*` / `resolve_plugin_definition`、`mount_*`、内部常量；
- `trellis.testing` 的 `_kernel` / `_harness` / `_http` 内部模块；
- 错误别名 `LauncherError`（兼容旧名，不在 SDK 导出中）；
- `PluginContext.reload_queue` 等历史/内部访问器：属性可能仍在，但不属于插件 SDK 的稳定类型承诺，插件生命周期不应再使用它（`ctx.jobs`/`ctx.plugins` 才是稳定入口）。

插件通过 `ctx` 键 + 协议使用其他能力，不要 `import` 其他插件或服务的实现类。确需使用类型做静态检查时，在 `TYPE_CHECKING` 下导入协议，或从 `trellis.sdk` 取公开类型。

### 1.2 路由与后台任务的正确用法

- 路由在 `apply` 内通过注入的 `http` 服务注册：

  ```python
  router = ctx.require("http").router_for(ctx.plugin_id)
  router.route("GET", "/api/example/ping", handler)
  ```

  **没有** `ctx.http.mount()` 这个 API；`router_for(...).route(...)` 返回的 disposer 会归属当前插件激活，卸载即撤销。
- 长耗时工作（网络、扫描、整理）放进 `ctx.jobs.submit(...)`；`apply` 只做注册和启动。任务函数要观察 `Job` token（`job.checkpoint()` / `job.sleep()`），否则卸载/超时无法协作退出。**协作取消不能中断阻塞中的 `urlopen`/socket `read`**：`checkpoint()` 只在控制返回任务函数后生效，所以必须设置合理的 socket `timeout`；卸载只会等待协作 worker 约 2 秒，不能断言卸载瞬间线程必退。测试用短超时，并用 `Job.wait(timeout)`/轮询确认状态。
- 任务线程不能调用 `ctx.provide` / `ctx.on` / `ctx.effect` / `ctx.adopt`；需要动态注册时用 `ctx.jobs.run_on_lane(short_callback)`。更简单的是像示例那样在 `apply` 里注册好路由，任务线程只更新服务状态。
- 不要在 `apply` 里同步做网络请求，不要用裸线程/`Timer` 承载后台工作。`ctx.on(...)` 返回的 disposer 已经自动归属当前激活，**不要**再包一层 `ctx.effect(lambda: ctx.on(...))`（会重复登记）。

## 2. 契约测试工具 `trellis.testing`

`trellis.testing` 不依赖 pytest，也不会注册 pytest 插件入口；普通脚本和 pytest 都能用。测试工具**自身不发起外网请求**：harness 的 HTTP 只绑定回环地址，工作空间、插件目录、配置和端口都隔离。它**不阻止被测插件联网**，因此仓库测试仍应使用 loopback 服务和短超时，避免外部网络依赖。

### 2.1 `PluginHarness`

```python
PluginHarness(root, *, launcher_version=None, http=False, webui=False)
```

- `root`：隔离的临时工作空间；配置写在 `<root>/data/launcher.local.yml`，插件复制到 `<root>/plugins/`。
- `launcher_version`：默认 `trellis.__version__`，用于真实走 `requires_launcher` 校验。
- `http=True`：在回环地址的随机端口（`port=0`）启动真实 `DefaultHttpHost`，暴露 `http`、`http_url`、`client`。
- `webui=True`：装配真实 `DefaultWebUIHost`（临时 `web_root`，`index.html` 由工具生成），暴露 `webui`。它同时提供 `webui` 服务；若测试插件本身要提供 `webui`，请用 `webui=False` 或显式提高 priority。

公开 API：

| 成员 | 行为 |
|---|---|
| `load(path, *, plugin_id=None, config=None) -> PluginRecord` | 复制单个目录/文件到隔离工作空间，走正常 discover → 配置 USER 层 → apply 流程；**会重新发现/应用所有已安装插件**（即使本次只传一个源）；`config` **写入临时用户配置层**而不是快照注入；`plugin_id` 可命名安装副本并校验 `PLUGIN.id`（非法 id 在拼路径前被拒绝；导入失败返回带真实 `plugin_import`/`plugin_meta` 错误的失败记录） |
| `load_many(sources, *, configs=None) -> dict[str, PluginRecord]` | 批量装载：`sources` 是路径序列或“期望插件 id -> 路径”映射；先把所有源安装到隔离工作空间，再执行**一次** discover/配置/`apply_all`；`configs` 以声明 id 为键；重复安装目标/声明 id、未知配置 id 或 id 不匹配抛 `PluginMetaError`；导入失败返回失败记录。多插件测试/覆盖链用它，避免 A 被后续加载重新应用 |
| `wait(plugin_id, state="active", timeout=5.0) -> PluginRecord` | 轮询到目标状态；超时抛 `TimeoutError` |
| `get(plugin_id) -> PluginRecord` | 当前插件记录 |
| `service(key) -> Any \| None` | 当前选举胜出的服务 |
| `jobs(plugin_id) -> list[JobInfo]` | 当前激活的任务快照 |
| `manager` | 真实 `PluginManager`（enable/disable/reload/set_config） |
| `assert_clean(plugin_id, timeout=3.0)` | 轮询验证：不再是 `active`/`overridden`、服务无该插件残留、无 queued/running 任务、无 `trellis-job-<plugin_id>` 线程 |
| `close()` | 幂等关闭；顺序为 `http.stop` → loader dispose → `webui.close` → manager close → ctx close |

支持 `with PluginHarness(...) as harness:`。

**多插件保真说明**：生产 Loader 的入口是整批 `discover`/`apply_all`，没有公开的增量单插件入口，测试工具不伪造这条路径。因此 `load()` 和 `load_many()` 都会重新发现并应用隔离工作空间中全部已安装插件；先 `load(A)` 再 `load(B)` 会重新创建 A 的实例，这是有意披露的行为。需要多个插件同时存在时，用一次 `load_many([a, b])`（或映射）装载，再断言服务对象身份、优先级和覆盖链；此时 A、B 各 `apply` 一次，后续对 B 的 `set_config`/重载不会重新创建 A。上面的 `assert_clean`、`jobs`、`service` 都按当前激活投影，不依赖旧句柄。

**`load_many` 的失败与副作用**：

- 导入/元数据解析失败的插件无法提供声明的 id，返回字典中以 loader 的实际 entry id（通常是按安装文件名生成的 fallback id）为键，**不一定等于**传入映射里的 expected id；对应值是带真实 `plugin_import`/`plugin_meta` 错误的失败 `PluginRecord`。
- 安装目标重名/escaped path 在复制前检查，不会改动插件目录；但声明 id 重复、`configs` id 不存在、映射 expected id 与已解析 `PLUGIN.id` 不匹配等校验发生在“安装 + discover”之后（因为必须知道声明 id 才能校验）。校验失败前 `discover()` 可能已经卸载了先前 active 的插件，且源副本可能已保留在 `<root>/plugins/`；因此批量测试应使用一次性隔离 harness，或在失败后重新 `load_many` 整批需要的源。
- 要获得确定的多插件实例身份，始终在一次 `load_many` 中装载整批插件；不要把 `load()` 当作增量添加。

### 2.2 `HttpClient` / `HttpResult`

`HttpClient(target, *, host="127.0.0.1", timeout=20.0)` 提供 `request/get/post/put/delete`；`target` 可以是端口号或 `http://host:port` 形式的 base URL。非 GET/HEAD 请求自动带 `X-Trellis-Client: webui`，匹配内核 CSRF 守卫。`HttpResult` 有 `status`、`headers`、`body`，以及 `json`、`text`、`code` 便捷属性。`PluginHarness(..., http=True)` 的 `client` 已经按真实端口构造。

### 2.3 最小 pytest 用法

工具本身不注册 fixture；三行即可自备：

```python
import pytest
from trellis.testing import PluginHarness

@pytest.fixture
def harness(tmp_path):
    with PluginHarness(tmp_path / "workspace", http=True) as h:
        yield h
```

更完整的写法与来源：

- `tests/test_testing_kit.py`：覆盖 harness 的加载/激活、配置传递、服务可见、HTTP/CSRF、版本不兼容/apply 失败、导入失败真实错误、非法插件 id 拒绝、启用/停用/重载、多插件批量装载与覆盖链、并发后台任务、短超时、清理断言、WebUI 和关闭幂等；
- `tests/test_plugin_tutorial.py`：真实加载 `examples/plugins/fetch/`，覆盖成功拉取、默认 5 秒超时、短超时/HTTP 失败、协作取消、禁用后清理，以及模板能加载；
- `templates/plugin/tests/test_plugin.py`：模板自带的可复制通用契约测试（只加载本模板并断言服务/路由；用户改名后保留它即可）；
- `tests/test_plugin_template.py`：仓库根测试，在临时副本上验证模板复制、改名、服务键/路由修改与包内相对导入（不会改动仓库模板或用户定制后的模板测试）；
- 多插件覆盖链用 `load_many([...])` 一次装载两个提供者，再断言优先级/`overridden`/`override_chain` 与 A 的服务对象身份（见 `test_harness_load_many_keeps_instances_and_override_chain`）；
- 超时测试用很短的 `Config` 值（例如 `0.1` 秒），不要等满默认 5 秒；
- 并发/时序用 `Event`、轮询到截止时间或 `Job.wait(timeout)`，不要用裸 `sleep` 赌线程先后。

当前仓库可直接运行的例子：

```bash
python -m pytest tests/test_sdk_surface.py tests/test_testing_kit.py tests/test_plugin_tutorial.py tests/test_plugin_template.py
python -m pytest templates/plugin        # 模板自带的通用契约测试；根测试集不会自动收集它
```

`docs/plugin-api.md` §10 要求的“卸载即消失”“覆盖链”“状态机”“配置替换”等测试，都可以用 `PluginHarness` 加临时插件源（或仓库示例）完成。

## 3. 版本兼容与弃用策略

SDK 版本**跟随 `trellis.__version__`**，不单独编号。

- **0.x 阶段**：每个 **MINOR** 是一条兼容线；同一兼容线内（补丁版本）不破坏公开 API。破坏性变更只能发生在 MINOR 升级，并必须提供迁移说明。
- **1.0 及以后**：遵循 SemVer；MAJOR 才允许破坏性变更。
- `requires_launcher` 写清兼容线：当前 0.1 线示例使用 `~=0.1.0`（等价于 `>=0.1.0,<0.2.0`），比 `>=0.1.0` 更准确地表达“同一条 0.x MINOR 兼容线”。新插件请按此写；仓库内置插件目前仍使用 `>=0.1.0`，后续任务再统一评估，不在本文静默改动。
- 公开 API 弃用必须通过 `DeprecationWarning`（`warnings.warn(..., DeprecationWarning, stacklevel=2)`），至少保留**一个 MINOR 过渡**：例如在 0.2 宣布弃用，0.3 仍可导入/调用，最早在 0.4 移除。弃用说明要写在 `docs/plugin-sdk.md`（或对应契约文档）并给出旧用法→新用法的迁移步骤；不要静默删除。
- 上述弃用流程适用于 `trellis.sdk` / `trellis.testing` 的公开 API。内核历史兼容别名 `LauncherError = TrellisError` 刻意不发出 `DeprecationWarning`（且不在 SDK 导出中），以免既有测试因警告过滤器失败；它不属于本 SDK 的公开弃用承诺，后续若提升为公开 API 再按本节处理。
- 错误码、枚举值和 `ctx` 服务键同样是契约；重命名按破坏性变更处理。

## 4. 从模板开始

1. 复制 `templates/plugin/` 到 `<workspace>/plugins/<your_plugin>/` 或自己的项目；
2. 同步改 `PLUGIN.id` / `name` / `provides`、对应的 `ctx.provide` 服务键、`ROUTE` 路由路径和模板测试期望值（模板测试从源码读取 `PLUGIN.id`、`PLUGIN.provides[0]`、`ROUTE`，但仍需同步 greeting 等行为断言），保持只从 `trellis.sdk` 和标准库/已声明依赖导入；
3. 保留 `Config(PluginConfig)`，未知配置键由 `extra="forbid"` 拒绝；
4. 按 `~=0.1.0` 写 `requires_launcher`，用 `python -m pytest` 跑模板测试；
5. 需要网络/后台任务时参照 `examples/plugins/fetch/` 与 [plugin-tutorial.md](plugin-tutorial.md)。
