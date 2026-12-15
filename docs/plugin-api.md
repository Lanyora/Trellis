# 插件 API 与覆盖机制契约

> 服务签名以 [ctx-contracts.md](ctx-contracts.md) 为准；架构约束以 [architecture.md](architecture.md) 为准。本文定义**插件作者必须遵守的形态**与**覆盖（Override）/ 版本治理规则**。

## 1. 插件是什么

一个插件 = **一个 import 目标**，导出三样东西：

| 导出名 | 必需 | 类型 |
|---|---|---|
| `PLUGIN` | ✅ | `PluginMeta` |
| `Config` | ✅ | `type[pydantic.BaseModel]` 子类 |
| `apply` | ✅ | `Callable[[PluginContext, BaseModel], None \| Disposer]` |

也支持类形态（等价，便于带状态实现）：

```python
class MyPlugin:
    PLUGIN: ClassVar[PluginMeta] = PluginMeta(...)
    Config: ClassVar[type[BaseModel]] = MyConfig
    def apply(self, ctx: PluginContext, config: MyConfig) -> None | Disposer: ...
```

**不得同时混用两种形态**，也不得提供 `default`/`__all__` 之外的隐式入口——Loader 只按上表查找，找不到即 `PluginMetaError`。

最小合法插件：

```python
# plugins/hello.py
from __future__ import annotations

from trellis.sdk import PluginConfig, PluginContext, PluginMeta


class Config(PluginConfig):
    greeting: str = "hi"


PLUGIN = PluginMeta(
    id="hello",
    name="Hello",
    version="1.0.0",
    description="示例插件",
    author="Lanyora",
    requires_launcher="~=0.1.0",
    provides=(),
    inject=(),
    priority=100,
    platforms=(),
)


def apply(ctx: PluginContext, config: Config) -> None:
    # ctx.on() 返回的 disposer 会自动归属当前插件激活，不要再包 ctx.effect()。
    ctx.on("app/ready", lambda: print(config.greeting))
```

导入面、契约测试工具和兼容/弃用策略见 [plugin-sdk.md](plugin-sdk.md)，完整示例教程见 [plugin-tutorial.md](plugin-tutorial.md)。

## 1.1 单文件还是标准包

上面两种形态都成立，导入目标可以是**单个 `.py` 文件**，也可以是带 `__init__.py` 的**标准包目录**——
Loader 用同一套 `PLUGIN` / `Config` / `apply` 查找逻辑处理两者（`kernel/loader.py` 的 directory 发现
对 `<home>/plugins` 同样接受 `.py`、`.pyz` 与包目录）。内置插件从 baseui 0.8.0 起统一为标准包：

```
src/trellis/plugins/
  baseui/          __init__.py   （插件元数据 + apply + 页面/背景路由）
  core_themes/     __init__.py   （只是接线）
                   palettes.py   （内置皮肤数据 —— 唯一来源）
  shell/           __init__.py
  tray/            __init__.py
```

包形态的约定：

- `__init__.py` 只放插件元数据与 `apply()` 的接线；实现细节拆到同包子模块（数据、路由、存储），
  **数据模块必须是叶子**（不 import 服务实现），避免包 `__init__` 与服务之间形成 import 环；
- 包内**只读**数据（调色板、manifest、模板）随包分发；可写状态仍然只能进
  `ctx.plugin_data_dir()`（§4 禁止清单）；
- 前端资产有两种发布方式：默认 UI 的资源归 `baseui` 插件包，
  `plugins/baseui/assets.py::web_root()` 在源码树、wheel 安装包和 PyInstaller `sys._MEIPASS`
  三种形态下解析 `plugins/baseui/web`，再显式传给 `DefaultWebUIHost(web_root=...)`；内核不
  保留默认 UI 资源的隐式兜底。插件自己的静态文件用
  `ctx.webui.register_asset_root(plugin_id, directory)` 挂到 `/assets/plugins/<id>/…`；
- **配置键只能加不能删**：废弃字段要在 `Config` 里「接受但忽略」并记一条 warning（`baseui` 0.8.0
  对旧 `theme`/`mode` 就是这么做的），否则旧 `launcher.local.yml` 会因 `extra="forbid"` 启动失败。

## 2. `PluginMeta` 字段

| 字段 | 类型 | 默认 | 校验 / 语义 |
|---|---|---|---|
| `id` | `str` | — | 唯一稳定标识。正则 `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$`，长度 ≤ 64。**发布后不可改**（配置与禁用列表按 id 索引）。内置用 `core.*`，产品级 UI 覆盖建议 `<vendor>.<name>` |
| `name` | `str` | — | 展示名，可含 CJK，长度 1–64 |
| `version` | `str` | — | **SemVer 2.0.0** 正式版：`MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]`。拒绝 `0.1`、`v1.0.0` |
| `description` | `str` | `""` | ≤ 280 字符 |
| `author` | `str` | `""` | ≤ 128 字符 |
| `icon` | `str \| None` | `None` | 可选身份图标（baseui 0.8.1）：同源图片路径（以 `/` 开头，如 `/assets/plugins/acme/icon.svg`，配合 `register_asset_root`）或内置图标名（`palette` / `layout` / `window` / `tray` / `plugin`）。拒绝外链、`//`、反斜杠与空白；缺省时设置面板显示名称首字 |
| `requires_launcher` | `str` | `">=0.0.0"` | PEP 440 版本说明符。不匹配 → `incompatible`，见 §7 |
| `provides` | `tuple[str, ...]` | `()` | 将要登记的 `ctx` 键。必须是 `provides ⊆ services registered in apply` 的**声明式承诺**（用于选举前预判，实际以注册为准） |
| `inject` | `tuple[str, ...]` | `()` | 必需依赖的 `ctx` 键。全部可用才会 `apply`；否则 `waiting` |
| `priority` | `int` | `0` | 服务选举权重的**声明默认值**，范围 `-10_000..999_999`。越大越优先；`1_000_000` 保留给内核，插件声明即 `PluginMetaError`。控制面（工作台）可提供 effective priority 覆盖，详见 §7.1 与 [workbenches.md](workbenches.md) |
| `platforms` | `tuple[str, ...]` | `()` | 空 = 全平台。取值仅 `"windows"` / `"darwin"` / `"linux"`（`sys.platform` 起始匹配；macOS 即 `darwin`）。不含本机 → `disabled` + `unsupported_platform`，**不算失败** |

校验失败一律 `PluginMetaError`，消息含 `plugin id + 字段 + 期望`，不允许部分加载。

## 3. `Config` 模型要求

1. 必须是 `pydantic.BaseModel` 子类，`model_config = ConfigDict(extra="forbid")`（未知字段视为用户错误，直接失败而非静默忽略）。
2. 必须有 `title`（用于 UI 表单）与逐字段 `Field(description=...)`——设置面板据此渲染。
3. 所有字段必须可 JSON 序列化；禁止 `Path`、`datetime`、自定义类（用 `str` + 文档约定）。
4. 每个字段可加 `json_schema_extra={"restart_required": True}` 表示不可热改（见 §8）。
5. 内存敏感字段（token）用 `Field(repr=False)`，并在 `dump()` 时脱敏为 `"***"`。

## 4. `apply()` 契约

`apply(ctx, config)` 是**唯一**的挂载入口。传入的 `ctx` 是 `PluginContext` 门面（方法名与既有 `Context` 兼容，显式携带 plugin id 与激活代次）；语意与约束：

**必须做**
- 通过 `ctx.provide(key, service, priority=PLUGIN.priority)` 登记自己提供的服务；`PluginContext` 会自动把 `ctx.provide`/`ctx.on`/`ctx.effect`/`ctx.adopt` 产生的注册归属到当前插件的 EffectStack，所以 `apply` **返回 `None` 即可**（`ctx.provide` 的 disposer 不需要再包一层）；只有需要额外自定义清理时才返回一个 `Disposer`。对于只返回 disposer、但不自动归属的服务注册（例如 `ctx.require("webui").register_widget(...)` 等），要用 `ctx.effect(lambda: host.register_widget(...))` 或 `ctx.adopt(disposer)` 显式归属，卸载才会清理。
- 通过 `ctx.require("x")` 取依赖（`inject` 已保证可用）。
- 订阅事件用 `ctx.on(...)`，它返回 `Disposer`，同样自动归属。
- 长耗时初始化（扫目录、抓图标、网络请求）**不得**在 `apply` 内同步阻塞；用 `ctx.jobs.submit()`（见 §4.1）交给受管后台任务。写路径的 `503 plugin_write_busy` 只表示该插件自己的写操作仍忙：最多等待约 2 秒，超时则本次未执行；不会中断已经进入的 `apply()`，底座也不负责取消卡住的插件代码。
- 插件自己的持久状态写 `ctx.plugin_data_dir()`（即 `<home>/plugin-data/<plugin_id>/`，目录自动创建）。

**T1b 线程与事件规则**
- 读（`get` / `require` / `services` / `plugin_data_dir` 等）可在任意线程调用，读取一份不可变快照。
- `provide` / `on` / `off` / `effect` / `adopt` 等注册、注销写操作**只能在该插件执行道的当前激活代次**上调用。从插件自己起的裸线程或 job 线程调用会得到 `ActivationScopeError`；卸载后旧上下文迟到调用会得到 `ActivationClosedError`。需要从后台任务动态注册时，用 `ctx.jobs.run_on_lane(fn, name=...)` 把**短回调**投回该插件执行道（T2）；长耗时工作仍留在 job 线程。
- `plugin/state`、`service/elect`、`config/changed` 是异步控制事件：`ctx.emit(...)` 或写接口返回时，其他插件的监听器**可能尚未执行**。需要确定性等待时用状态查询（`ctx.get` / `ctx.plugins.get`）或执行道空闲屏障，不要用 `sleep` 赌时序。状态查询是权威；控制事件邮箱有界，极端卡顿时可能丢最旧通知并记 `W-CONTROL-EVENTS-DROPPED`。
- `waterfall` / `serial` / `bail` / `parallel` 仍会按契约同步等待（插件需要返回值），慢监听器会拖慢它自己的调用者；控制事件不会拖慢写请求的生产者。

**禁止**
- ❌ `import` 其它插件的实现模块、`from trellis.services.x import RealThing`。只能依赖 `ctx` 键 + 协议类型（`TYPE_CHECKING` 下 import 协议即可）。
- ❌ 模块级可变全局状态 / 单例（DSH 同款禁令：共享状态必须挂在服务实例上）。
- ❌ 起裸线程/`Timer`/文件句柄而不注册 disposer；后台工作用 `ctx.jobs`，由内核随激活清理。
- ❌ 在裸线程或 job 线程里直接 `ctx.provide/on/off/effect/adopt`；必须用 `ctx.jobs.run_on_lane(...)` 投递回所属插件执行道（T2）。
- ❌ 在 `apply` 里 `sys.exit` / `os._exit` / 抛 `SystemExit`（Loader 视为 `PluginApplyError`，但会污染退出语义）。
- ❌ 写自己的包目录（只读分发）；可写位置只有 Home（`ctx.home_dir` / `ctx.config.data_dir`）与插件私有目录（`ctx.plugin_data_dir()`）。
- ❌ 假设 `apply` 只会被调用一次：重载会先 dispose 再 apply，必须可重入。

**返回值**：`None` 或一个 `Disposer`；两者都合法。通过 `ctx.provide/on/effect/adopt` 归属的注册在成功 `apply` 后可返回 `None`；只返回 disposer 的前述服务注册需先用 `ctx.effect`/`ctx.adopt` 显式归属。若返回闭包，它只用于自定义清理：Loader 会在插件卸载时**先**调用它，**再**回卷 EffectStack。

**重载语义（T1b 记录）**：先撤后装。只有新定义在 import/`PLUGIN` 准备阶段失败才保留运行中的旧实例；如果新实例的 `apply()` 抛异常，插件变为 `failed`，不会复活旧实例（避免同一插件同时运行两个实例）。

**T1c 暂缓的已知边界**：T1c（半挂载暂存/原子提交、可放弃激活）当前维持暂缓。`apply()` 期间的
service、事件订阅、route、asset、WebUI 贡献仍即时注册，失败会回卷，但其他插件可能短暂看到
半成品；卡死的 `apply()` / 激活不能被 UI 放弃或由内核强制终止，只能等待或重启进程。T1b 的
跨插件写/事件隔离已实现，但不等于完整激活事务；routes/assets/WebUI 贡献也未进入 Publication。

> 插件私有文件 + 同源读取的完整范例：`baseui` 的导入背景（`<home>/plugin-data/baseui/backgrounds/`，
> 内容寻址落盘 + 自己注册三条路由 + 启动 `prune`），契约见 `ctx-contracts.md` §5.3 与
> `http-api.md` §8.5。这类文件的路径解析必须在根目录内 `resolve()` 后比对父目录，不能直接拼字符串。

### 4.1 后台任务 `ctx.jobs`（T2）

受管后台任务在**该插件自己的守护工作池**里运行，和生命周期执行道、`reload_queue` 分开。它用来承载
网络请求、扫描、整理等可能超过 5 秒的工作；`apply()` 只负责注册和启动。任务函数必须观察 `Job`
token，因为 Python 不能强杀线程。

```python
# plugins/fetch.py
from __future__ import annotations

import urllib.request

from trellis.sdk import PluginConfig, PluginMeta


class Config(PluginConfig):
    url: str = "https://example.invalid/data"


PLUGIN = PluginMeta(
    id="acme.fetch",
    name="Fetch",
    version="1.0.0",
    description="5 秒网络超时示例",
    author="Acme",
    requires_launcher="~=0.1.0",
    inject=(),
    priority=100,
)


def apply(ctx, config: Config):
    def fetch(job):
        request = urllib.request.Request(config.url)
        chunks: list[bytes] = []
        # 网络层 timeout 负责 socket 阻塞；job 预算负责协作式中断。
        with urllib.request.urlopen(request, timeout=5) as response:
            while True:
                job.checkpoint()
                chunk = response.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        # 也可以用 ctx.plugin_data_dir() 落盘或更新服务状态；不要在任务里改注册表。
        return b"".join(chunks)

    # 立即返回；5 秒工作不会进入 apply()，也不会占用 reload_queue。
    # 返回的结果只在 Job.result 中保留，不进入 HTTP / baseui 展示。
    ctx.jobs.submit("fetch", fetch, timeout=5.0)
```

- 同一个插件默认最多 2 个并发 worker、32 个排队；队列满时 `submit()` 立即抛 `JobQueueFullError`。
  不同插件的池、执行道和 `reload_queue` 互不阻塞；一个慢任务只消耗所属插件的工作资源。
- 任务线程可以读 `ctx` 服务，但不能 `provide/on/off/effect/adopt`。需要由后台结果发布注册时，
  用 `ctx.jobs.run_on_lane(short_callback)` 投回该插件执行道；回调必须短，不能在里面等待长任务。
- 取消/超时是协作式的：`job.checkpoint()` 和 `job.sleep()` 会在请求后抛 `JobCancelledError` /
  `JobTimeoutError`。`job.cancel()` 只设置请求，不会抢占正在执行的函数；忽略 token 的任务会保持
  `running + cancel_requested`，迟到的结果被丢弃。超时从真正开始执行时计时，排队时间不计入。
- 激活卸载/重载/`apply` 失败会取消该代次的所有任务；排队任务永远不会再执行。内核等待协作 worker
  最多 2 秒，仍不返回的守护线程只能记录告警，不能强杀；因此任务函数必须定期 `checkpoint()`。
- 查询使用 `ctx.jobs.list()/get()/counts()`，或保留 `submit()` 返回的 `Job` 句柄：
  `job.info`、`job.wait()`、`job.cancel()`、`job.result`（仅成功时可读）。状态与错误字段见
  [ctx-contracts.md §1.5](ctx-contracts.md)。`job.name` 会进入系统视图，不要包含 secret。

## 5. 生命周期状态机

```
                    ┌─────────── disabled ◄── toggle(enable=False) ──┐
                    │               (从任意状态进入)                  │
 discovered ──► gated ──► waiting ──(依赖就绪)──► applying ──► active │
                    │        │                        │             │
                    │        └──(版本/平台不符)──► failed ◄─(抛异常)─┘
                    │                                 ▲
                    └──(import 失败)──────────────────┘

active / overridden ──(reload 或 set_config)──► reloading ──(成功)──► active / overridden
active ──(更高 priority 的同键提供者出现)──► overridden
overridden ──(胜出者消失/禁用)──► active            （重新选举，不重新挂载）
```

对外暴露 7 个状态：`active` / `overridden` / `disabled` / `failed` / `waiting` / `applying` /
`reloading`。`discovered` 与 `gated` 仍是内部状态。`applying` / `reloading` 是写操作执行期间
会真实出现在插件列表、详情和 `plugin/state` 事件中的公开瞬态；操作结束或失败后回到实际最终状态。

| 状态 | 含义 | 可解析其服务 | `apply` 可被再次调用 |
|---|---|---|---|
| `active` | 已挂载且赢得其全部 `provides` 键 | ✅ | 重载时 |
| `overridden` | 已挂载，但至少一个键被更强提供者胜出 | ❌（该键） | 重载时 |
| `disabled` | 显式禁用或平台不符 | ❌ | 启用后需要 |
| `failed` | import/meta/config/apply 失败，或版本不兼容 | ❌ | 修正后重载 |
| `waiting` | `inject` 未满足 | ❌ | 依赖出现时 |
| `applying` | 初次启用/激活正在执行 `apply`，最终结果未定 | ⚠️ 仅 `apply` 内已即时注册的键；失败会回卷（T1c 前不保证不可见） | 否（同插件执行道忙） |
| `reloading` | `reload` / `set_config` 正在先撤后装 | ⚠️ 旧实例已撤下；新注册按当前实现可能即时可见（T1c 前） | 否（同插件执行道忙） |

规则：
- 一个插件提供多键时，**逐键选举**；状态取"最差"（任一键被覆盖即 `overridden`，但未覆盖的键仍可解析）。`PluginRecord.state` 是摘要，`overrode`/`overridden_by` 是逐键事实。
- `overridden` 的插件**保持挂载**，其注册依然生效（事件监听、widget 注册等仍然工作），只是服务键不可解析。这是有意的：UI 覆盖者接管页面，但原 UI 的主题注册仍可复用。
- `applying` / `reloading` 结束时回到同一套最终状态：成功为 `active` / `overridden`（按选举结果），失败为 `failed`；仅 import/定义准备失败的 reload 会保留旧实例并回到 `active`。单次写操作期间不要依赖 `plugin/state` 事件数量，始终以 `ctx.plugins.get/list` 的当前投影为准。
- 禁用/失败会 dispose 该插件：其 `provides` 键重新选举，`inject` 依赖它的插件回落为 `waiting`。
- **UI 提供者保护**（baseui 0.8.1）：**唯一启用的 `webui` 提供者不可停用**——`enable()` / `disable()` /
  `toggle()` 一致抛 `plugin_required`（HTTP `409`）。替换 UI 的插件以更高 priority 覆盖后，两者都启用，
  才允许停用旧 UI。手改配置文件绕过不在防护范围内。

## 6. 发现、加载与顺序

**发现来源**（依次，同 id 后者覆盖前者，并记 `source`）：

1. `builtin`：`trellis.plugins` 包内模块（内置插件）。
2. `entry_point`：安装的 dist 暴露的 `trellis.plugins` group（第三方分发）。
3. `directory`：`<home>/plugins/` 下由用户投放的条目（**不安装**）：
   - 单文件：`<name>.py` / `<name>.pyz`；
   - **标准目录插件**：`<home>/plugins/<dir>/`（`__init__.py` 或 `plugin.yml` 存在即可；以 `_` / `.` 开头与 `__pycache__` 被跳过）。
4. `insert`：配置 `insert:` 显式条目（最高，可覆盖同 id 的任意来源）。

**标准目录插件格式**：

```text
<home>/plugins/acme_pkg/
├─ plugin.yml        # 可选：id / entry / name / version / description / author
├─ __init__.py       # 默认入口（或 plugin.yml 的 entry 指向的模块）
├─ helper.py         # 包内相对导入 from .helper import x 正常工作
└─ assets/           # 可选：静态资源，发布到 /plugin-assets/<plugin_id>/…
   └─ widget.js
```

- 目录以**私有包名**导入（`_trellis_plugin_pkg_<hash>`，`__path__` 指向该目录），因此多个插件可以有同名 `helper.py` 而互不冲突，`from .sub import x` 稳定可用；重载会先清理该包的所有子模块。
- `plugin.yml` 允许的键：`id`（若同时存在 `PLUGIN.id` 必须一致，否则 `plugin_meta` 失败）、`entry`（`main.py` 或 `plugin:MyPlugin`，默认 `__init__.py`）与描述性覆盖 `name` / `version` / `description` / `author`；未知键直接报错（不静默忽略）。
- 行为字段（`provides` / `inject` / `priority` / `platforms` / `requires_launcher`）**只能**写在 `PLUGIN` 里——单一事实来源。
- `entry: plugin:MyPlugin` 支持类形态插件；类必须导出 `PLUGIN` / `Config` / `apply`，并以无参构造实例化。
- `assets/` 下的文件通过 `GET /plugin-assets/<plugin_id>/<path>` 暴露（同源、无 `..`/符号链接逃逸、支持 `?v=<hash>` 长缓存）；插件卸载时自动下线。单文件插件不提供 assets 目录。
- 无 `__init__.py` 但 `plugin.yml` 指定了 `entry` 时，会构造命名空间包再导入入口模块。

**加载顺序算法**（确定性，可复现）：

1. 先做门控：`disabled` 列表、`platforms`、`requires_launcher`、`PluginMeta` 校验。失败者进 `failed`/`disabled`，不参与排序。
2. 以 `inject` 建依赖图（键 → 该键的所有可能提供者）。**环依赖** → 涉及的全部插件 `failed`，原因 `dependency_cycle`，并打印环路径。
3. 拓扑排序；同一层内按 `(-effective_priority, id)` 升序（priority 大者先加载，同 priority 按 id 字典序）。
4. 逐个 `apply`：启动阶段按上述确定性顺序等待完成，但每个 `apply` 都在其所属插件的执行道上运行；某插件 `apply` 失败时，**依赖它的**插件置 `waiting`（原因 `dependency_failed`），不级联失败其它分支。
5. 每次 `apply` 后重新选举受影响键并发出 `service/elect`；该事件是投递给 owner 执行道的异步控制通知（T1b），不代表调用线程会同步等待监听器。

**load_order** 是上述排序的整数下标，进入 `PluginRecord`，也是选举平局时的裁决依据。

## 7. 版本管理与覆盖（Override）机制

### 7.1 覆盖判定

同一 `ctx` 键有多个提供者时，按 [architecture.md §3.1](architecture.md) 选举：

```
候选 = 所有已登记提供者（排除 disabled / failed）
排序 = (priority DESC, load_order ASC)
胜者 = 排序首位；其余标记 overridden，记录 overridden_by = 胜者 id
平局 priority → 先加载者胜 + 诊断 W-AMBIGUOUS-PRIORITY
```

**覆盖链记录**（永久可查，供 UI 与排障）：

```python
class OverrideEntry(BaseModel):
    key: str                 # "webui"
    plugin_id: str
    priority: int
    load_order: int
    state: Literal["active", "overridden"]
    overridden_by: str | None
    since: str               # ISO-8601 UTC 首次进入该状态的时刻
    reason: Literal["higher_priority", "tie_first_loaded", "winner_disabled", "winner_failed", "initial"]
```

`ctx.plugins.override_chain("webui")` 返回按 `(priority DESC, load_order ASC)` 排好的完整候选链，含胜者。链**不因重选而丢失历史**：`since` 记录状态进入时刻，`reason` 说明为什么。

**effective priority（工作台覆盖）**：`PLUGIN.priority` 只是声明默认值。应用控制面可以通过
`<home>/workbench-state.yml`（由工作台预设的 `plugins.priority` 写入）为一个插件安装 effective
priority 覆盖；该覆盖同时用于：

- 该插件**所有** `ctx.provide(...)` 候选的选举/排序（一个插件提供多个服务键时共享同一覆盖，
  不支持按服务键单独覆盖）；
- Loader 的 `apply_all` 拓扑排序（启动加载，以及以后再次 `apply_all` 时尚未挂载的条目）。运行时
  `enable` / `reload` **不会**重新计算 `load_order`；新 effective priority 只影响后续 `provide`
  的选举与记录显示，需要重排时由启动/重新 `apply_all` 决定；
- `ctx.plugins.get/list` 的 `PluginRecord.priority`、`override_chain` 与选举诊断中显示的 priority。

`kernel` / `app` 等非插件 owner（内核保留 owner）不可被 priority override 覆盖；状态文件和预设清单
会拒绝这类 key。

未设置覆盖时行为与旧版完全相同（`PLUGIN.priority` 即 effective）。覆盖变化不会自动改写已经注册的
旧候选，必须 reload 受影响插件（工作台 apply 在切换/移除覆盖时会 reload）；因此插件作者仍应只把
`PLUGIN.priority` 当作默认声明，不要假设运行时 priority 永远是字面值。覆写表属于控制面，不在
`trellis.sdk` 或 `PluginContext` 暴露。

### 7.2 覆盖的三种典型用法

| 场景 | 做法 | 结果 |
|---|---|---|
| **整体替换 UI** | 新插件 `provides=("webui",)`、`priority=1000`，`inject=("items","scanner","icons","themes","browsers","opener","tools.search","http")`，自己用 `ctx.require("http").router_for(ctx.plugin_id).route(...)` 实现同一套路由 | `baseui` → `overridden`；新 UI 接管 `/` 与全部 `/api/*`；`baseui` 的 widget 注册不可达 |
| **局部扩展（推荐）** | 插件 `inject=("webui",)`，`priority=0`，在 `apply` 里向 `ctx.require("webui")` 登记：`register_view(...)`（视图）、`register_settings_section(...)`（设置分区）、`register_widget(...)`（工作站卡片）、`register_branding(...)`（品牌，栈式：后者胜、释放回退）、`register_chrome(...)`（壳容器行为）、`declare_capability(...)` | 不改动 UI 本体；登记随 bootstrap `contributions`/`settings_sections`/`chrome`/`branding` 下发，dispose 即消失；UI 被覆盖时须捕获 `CapabilityUnavailableError` 降级（契约见 [ctx-contracts.md §5.2](ctx-contracts.md)） |
| **替换单一能力** | 如自带图标引擎：`provides=("icons",)`、`priority=200` | `core.icons` → `overridden`；`opener`/`baseui` 无需改动，仍通过 `ctx.require("icons")` 解析到新实现 |

**覆盖的硬约束**：
- 覆盖 `webui` 必须实现 [http-api.md](http-api.md) 中标注 **CORE** 的路由（`GET /`、`GET /api/items`、`GET /api/icon/{id}`、`POST /api/open`、`GET /api/health`），否则前端契约破裂。启动时 Loader 会探测这些路由并写 `ui_contract_incomplete` 诊断（`/api/health.warnings` 可见）。
- 覆盖 `webui` 必须**先** `ctx.provide("webui", host, priority=…)`，**再**挂载自己的路由：胜出那一刻 `baseui` 会释放自己的路由表；反过来先挂载会与仍在位的 `baseui` 撞上同一 `method+path`，插件随即 `failed`。T1b 中该释放由 owner 执行道异步完成；内核为 `webui` 新胜出者短暂等待旧胜出者执行道排队事件（上限 5 秒）作为兼容桥，T1c 改为提交时贡献表后移除。
- 覆盖一个键的插件必须 `inject` 该键的**下游**依赖，而不是反过来——避免环形依赖。
- 平局覆盖（同 priority）视为**配置缺陷**，UI 的插件页用黄色提示"优先级冲突"。

### 7.3 版本兼容检查

```python
class CompatibilityReport(BaseModel):
    plugin_id: str
    plugin_version: str
    launcher_version: str
    requires_launcher: str
    compatible: bool
    reasons: list[str]        # 人类可读
    code: Literal["ok", "incompatible", "invalid_specifier"]
```

- 判定用 `packaging.specifiers.SpecifierSet`（**新增依赖 `packaging>=23`**，属 stdlib 之外的唯一新增；若需严格零新增，可内置一个只支持 `>=, <=, ==, ~=, !=` 的最小解析器——**M0 优先内置实现**，`packaging` 作为实现细节而非契约依赖）。
- 不兼容：插件**不加载**，状态 `failed`、`code="incompatible"`；`inject` 它的插件转 `waiting`。
- 升级：`ctx.plugins.reload(id)` 重新发现并加载新版本；若 `requires_launcher` 不满足 → 保持旧版本运行并报 `incompatible`（不静默降级）。
- 版本号只用于展示与兼容判定，**不做**优先级依据（优先级来自声明默认或控制面 effective 覆盖）。

## 8. 配置读写与重载

- `ctx.plugins.set_config(id, {**full**})` 与 `PUT /api/plugins/{id}/config` 都是**整段替换**：缺字段回落该字段默认值（pydantic），不是"保留旧值"。前端必须提交完整对象（先 GET 再改再 PUT）。
- 流程（T1b 起）：校验（`Config` 模型）→ 写 `launcher.local.yml`（原子）→ 重新 `apply`（先 dispose 再 apply）→ 运行结果最终确定后发出 `config/changed`。如果重载失败，配置按 CAS 回滚且不发“成功变更”通知；并发写入的新值优先，旧快照回滚不会盲覆盖它。
- `config/changed` 是投递给 owner 执行道的异步控制通知，写接口返回不保证监听器已执行。
- **无法热改**：字段 `json_schema_extra.restart_required=True`（内核保留项 `server.*`、`data.*`、`logging.level`）→ 落盘但返回 `restart_required: true`，`ChangeResult.applied=false`，UI 提示重启。
- 校验失败：`ConfigInvalidError` + JSON Pointer，**不落盘、不改运行配置**。

## 9. `ctx.plugins` 接口（PluginManager）

完整签名见 [ctx-contracts.md §3](ctx-contracts.md)。此处固化**语义**：

| 方法 | 语义 |
|---|---|
| `list()` | 返回全部已知插件的一份快照（含 `failed`/`disabled`）；不含内核保留服务 |
| `get(id)` | 单条快照，未知 id → `KeyError`（HTTP 层映射 404） |
| `enable(id)` / `disable(id)` | 改 `launcher.local.yml` 的 `disabled` 集合并重载该插件；返回 `ChangeResult` |
| `set_config(id, config)` | 整段替换（§8） |
| `reload(id)` | 重新 import + apply；用于版本升级后 |
| `check_compatibility(id, version=None)` | 返回 `CompatibilityReport`，不改变任何状态 |
| `override_chain(key)` | 见 §7.1 |
| `services()` | 返回 `{key: {owner, candidates: [...], winner}}`，即 `GET /api/plugins` 的 `services` 字段来源 |

T1b 起：每次 `enable` / `disable` / `set_config` / `reload` 都在目标插件自己的执行道上执行，同插件严格串行、不同插件并行；等待接纳约 2 秒，超时抛出 `PluginWriteBusyError`（HTTP `503 plugin_write_busy`），本次不执行也不会稍后执行。该错误的 `details` 同时含被拒绝请求与当前占道者 `holder`（插件 id、动作、UTC 开始时间、当时的公开状态）；`holder` 来自执行道只读快照，不含配置值或凭据。`list()`/`get()`/`services()`/`override_chain()` 只读取不可变 Publication 的一致投影，不受其他插件卡住的 `apply()` 影响。禁用最后一个启用的 `webui` 提供者仍需相同 `plugin_required` 保护；并发撤销通过控制事务中的 intent 串行校验。

`PluginRecord`（`list()` 元素）字段表见 [ctx-contracts.md §3.2](ctx-contracts.md)，必须逐字实现；`config` 为**当前生效值**，`config_schema` 为 JSON Schema 2020-12。

## 10. 写一个能力缝插件（示例：自定义图标引擎）

```python
# 集成包中的能力缝插件示例（icons 协议由整合包自己拥有）
from __future__ import annotations

from trellis.sdk import PluginConfig, PluginMeta


class Config(PluginConfig):
    size: int = 256


PLUGIN = PluginMeta(
    id="acme.icons",
    name="Acme 图标引擎",
    version="1.2.0",
    description="以更高分辨率渲染本地图标",
    author="Acme",
    requires_launcher="~=0.1.0",
    provides=("icons",),
    inject=(),
    priority=200,          # > 0 → 覆盖 core.icons
    platforms=("windows", "darwin"),
)


def apply(ctx, config: Config):
    class AcmeIcons:   # 实现集成包定义的 icons 协议
        ...

    return ctx.provide("icons", AcmeIcons(config.size), priority=PLUGIN.priority)
```

> 本仓库不提供 `icons` 服务、协议或实现模块（`trellis.services.icons` 不存在）；该能力由整合包按自己的协议定义和注册。插件作者只需通过 `ctx` 键登记能力；上面的例子保留为“提供同键实现”的形态示意。

## 11. 测试要求（合并前必须全绿）

可用 [`trellis.testing.PluginHarness`](plugin-sdk.md) 与 [`HttpClient`](plugin-sdk.md) 在临时 Home 中运行下列契约测试；模板测试是 `templates/plugin/tests/test_plugin.py`，完整教程见 [plugin-tutorial.md](plugin-tutorial.md)。

1. **卸载即消失**：`apply` 后注册的服务/W 监听/widget，在 dispose 后全部不可见、无残留线程（`threading.enumerate()` 对比）。
2. **覆盖链**：两个插件提供同键，断言胜者、`overridden` 状态、`override_chain` 的 `reason`，再禁用胜出者断言**无重启回退**。
3. **状态机**：`waiting → active`（补上依赖提供者）、`active → failed`（apply 抛异常）、`disabled` 平台不符；写操作执行期间 `applying` / `reloading` 可见，结束后回到实际最终状态。
4. **配置替换**：后层整段替换（前层字段消失）、`restart_required` 判定、非法配置不落盘。
5. **确定性加载**：同 priority 下的 `load_order` 稳定（同一集合重复启动顺序一致）。
6. **契约一致**：`provides` 与实际 `provide` 调用一致；`inject` 与实际 `require` 一致（不一致记 `W-DECLARED-MISMATCH`）。

## 12. 禁止清单（评审直接打回）

- 插件模块顶层做 I/O、起线程、读环境变量决定行为（应在 `apply` 内、基于 `config`）。
- 用 `ctx.get("x")` 探测后 `assert` 强转（应 `ctx.require` 让契约校验报错）。
- 自行实现 HTTP 路由而绕过 `ctx.require("http").router_for(ctx.plugin_id)`（会导致端口/鉴权/日志不一致）。
- 在 `Config` 里放 `dict[str, Any]` 当作"扩展字段"逃逸校验（违反 I4 与 §3.5）。
- 静默吞异常（`except Exception: pass`）；必须 `logger.exception` 或转成 `failed`。
- 依赖 `pytest` 之外的运行时第三方包而不写进插件 README 的 "Requires" 段。
