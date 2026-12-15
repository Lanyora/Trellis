# `ctx` 服务契约

> 本文件是**唯一签名来源**。实现必须逐字符合；实现中如需偏离，先改本文件。
> 上层约束见 [architecture.md](architecture.md)，插件作者视角见 [plugin-api.md](plugin-api.md)，HTTP 映射见 [http-api.md](http-api.md)。

> ⚠️ **§7–§12 描述的服务底座并不提供。** `items` / `scanner` / `icons` / `browsers` /
> `opener` / `tools.search` 属于整合包，不在 `trellis` 里；这些章节保留作为整合包重做时的
> 参考，**不是当前实现契约**。底座实际提供的键只有六个：`config` / `plugins` / `paths` /
> `http`（内核保留）与 `webui` / `themes`（由 `baseui` / `core.themes` 提供）。
> §14 索引里这六行的“默认拥有者”同样已失效。

## 0. 通用约定

### 0.1 键命名

- 服务键为裸点号路径：`webui`、`items`、`tools.search`。`ctx.<key>` 仅为文档/代码可读性写法。
- 正则：`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$`，长度 ≤ 64。
- 插件 id 同规则（`core.items`、`baseui`、`acme.darkui`）。
- 键一旦发布即稳定；新增语义用新键（`tools.search` 而不是往 `tools` 里塞）。

### 0.2 类型位置

| 内容 | 位置 |
|---|---|
| 内核（Context/EffectStack/Events/Loader/Errors） | `trellis/kernel/*.py` |
| 协议 + Pydantic 模型 + 默认实现 | `trellis/services/<name>.py`（一键一模块） |
| 插件壳（`PLUGIN` + `apply`） | `trellis/plugins/<name>.py` |

插件**允许** import 协议与模型（`services.<name>` 中的 `Protocol` / `BaseModel` 子类），**禁止**实例化或调用默认实现类内部方法。

### 0.3 Python 3.10 兼容（`requires-python = ">=3.10"`）

- 枚举写 `class X(str, Enum)`，**不用** `StrEnum`（3.11+）。
- 时间用 `datetime.now(timezone.utc)`，**不用** `datetime.UTC`（3.11+）。
- **不用** `asyncio.TaskGroup` / `except*` / `typing.Self`（3.11+）。
- 全部模块加 `from __future__ import annotations`；`X | None` 在 3.10 原生可用。
- 不读 TOML（`tomllib` 是 3.11+）；运行期只读 YAML/JSON。
- HTTP 与后台工作**一律线程**，不引入 asyncio。

### 0.4 Protocol 与类型化取用

协议均为 `@runtime_checkable`，`ctx.require(key)` 会用 `SERVICE_PROTOCOLS[key]` 做 `isinstance` 校验（抓契约漂移）。

```python
# kernel/context.py
ServiceKey = str

SERVICE_PROTOCOLS: dict[ServiceKey, type] = {
    "config": ConfigService,      # 内核保留
    "plugins": PluginManager,     # 内核保留
    "http": HttpHost,             # 内核保留
    "paths": PathsService,        # 内核保留（0.7.0 起）
    "webui": WebUIHost,           # baseui
    "themes": ThemeService,       # core.themes
}
# items / scanner / icons / browsers / opener / tools.search 不在此内置映射里；
# 整合包插件导入时通过 register_service_protocol() 注册它们自己的协议。

class Context:
    def get(self, key: ServiceKey) -> Any | None: ...
    # 6 个底座键各有 @typing.overload，按字面量键返回对应协议类型：
    #   require("webui") -> WebUIHost        require("themes") -> ThemeService
    #   require("config") -> ConfigService   require("plugins") -> PluginManager
    #   require("http") -> HttpHost          require("paths") -> PathsService
    # 未注册协议的键不做 isinstance 校验，按 Any 处理。
    def require(self, key: Literal["webui"]) -> WebUIHost: ...
    def require(self, key: Literal["paths"]) -> PathsService: ...
    def provide(self, key: ServiceKey, service: object, *, priority: int = 0) -> Disposer: ...
    def effect(self, setup: Callable[[], Disposer | None]) -> Disposer: ...
```

`get` / `require` / `provide` 的完整语义见 §1。

### 0.5 时间、ID 与序列化

- 所有对外时间为 **ISO-8601 UTC 字符串**（`2026-12-12T04:06:56Z`）。
- 所有 ID 为 `[a-z0-9][a-z0-9._-]{0,127}`；`item.id` / `icon_id` 为内容哈希（见 §8/§9）。
- JSON 一律 `ensure_ascii=False`；Pydantic 模型用 `model_dump(mode="json")` 出网。

### 0.6 线程安全等级

每个服务方法标注：
- **T**（thread-safe）：可从任意线程调用。
- **L**（生命周期/执行道）：插件的注册、注销与生命周期工作只能在所属插件的 `PluginLane`（或该插件 `apply`）内调用；T1b 起不再通过 `ctx.reload_queue` 串行化插件生命周期。

HTTP 层默认在请求线程调用 T 方法。需要落到某插件执行道的写操作由 `ctx.plugins` 投递并等待结果（拒绝时是 503，本次未执行）。

T1b 线程规则：插件收到的 `PluginContext` 读方法（`get/require/services` 等）可从任意线程调用并读取一份不可变 Publication；`provide/on/off/effect/adopt` 只能在该插件执行道的当前激活代次调用，否则抛 `ActivationScopeError`（错线程）或 `ActivationClosedError`（旧代次/已卸载）。`service/elect`、`plugin/state`、`config/changed` 是异步控制事件，见 §1.3。T2 的受管任务在独立工作线程运行（见 §1.5）；需要在这些线程里做注册变更时，必须用 `ctx.jobs.run_on_lane(...)` 投回该插件执行道。

### 0.7 错误

```python
# kernel/errors.py
class TrellisError(Exception):
    code: str = "internal_error"
    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None: ...

LauncherError = TrellisError   # 旧名兼容别名；刻意不发 DeprecationWarning

class ConfigError(TrellisError): ...
class ConfigInvalidError(ConfigError): ...      # code="config_invalid"，details.pointer
class ConfigVersionError(ConfigError): ...      # code="config_version"

class PluginError(TrellisError): ...
class PluginMetaError(PluginError): ...         # code="plugin_meta"
class PluginImportError(PluginError): ...       # code="plugin_import"
class PluginApplyError(PluginError): ...        # code="plugin_apply"
class IncompatibleError(PluginError): ...       # code="incompatible"
class PluginRequiredError(PluginError): ...     # code="plugin_required"（唯一 webui 提供者不可停用）
class PluginWriteBusyError(PluginError): ...    # code="plugin_write_busy"（该插件执行道接纳超时，本次未执行；details 含请求与 holder）
class ReservedServiceError(PluginError): ...    # code="reserved_service"
class ServiceMismatchError(PluginError): ...    # code="service_mismatch"
class ActivationScopeError(PluginError): ...    # code="activation_scope"（在插件执行道之外注册/注销）
class ActivationClosedError(PluginError): ...   # code="activation_closed"（旧代次或已卸载上下文）

class JobError(TrellisError): ...
class JobCancelledError(JobError): ...          # code="job_cancelled"（排队/用户/卸载取消）
class JobTimeoutError(JobError): ...            # code="job_timeout"（执行预算耗尽）
class JobQueueFullError(JobError): ...          # code="job_queue_full"（该插件队列已满）

class ServiceUnavailableError(TrellisError): ...        # code="service_unavailable"
class CapabilityUnavailableError(TrellisError): ...     # code="capability_unavailable"
class UnknownEntityError(TrellisError): ...             # code="not_found"
class InvalidRequestError(TrellisError): ...            # code="invalid_request"
class OpenFailedError(TrellisError): ...                # code="open_failed"
class MissingParamError(TrellisError): ...              # code="missing_param", details={"param": key}
class HttpError(TrellisError):
    def __init__(self, status: int, code: str, message: str, *, details: ... = None) -> None: ...
```

HTTP 映射表在 [http-api.md §1.4](http-api.md)。

---

## 1. 内核：Context / EffectStack / Events

### 1.1 `Context`

```python
class Context:
    # ── 服务 ────────────────────────────────────────────────
    def get(self, key: ServiceKey) -> Any | None:
        """返回当前胜出者，未就绪返回 None。T"""

    def require(self, key: ServiceKey) -> Any:
        """返回胜出者；未就绪 → ServiceUnavailableError；isinstance 不符 → ServiceMismatchError。T"""

    def provide(self, key: ServiceKey, service: object, *, priority: int = 0) -> Disposer:
        """登记提供者并触发该键选举。内核保留键 → ReservedServiceError。
        同插件同键重复登记 → PluginError。T"""

    def services(self) -> Mapping[ServiceKey, ServiceRecord]:
        """只读快照：{key: ServiceRecord}。T"""

    # ── 事件 ────────────────────────────────────────────────
    def on(self, event: str, callback: Callable[..., Any], *, prepend: bool = False) -> Disposer:
        """订阅；返回取消订阅的 disposer。T"""

    def emit(self, event: str, payload: Any = None) -> None: ...
    def waterfall(self, event: str, value: T, *args: Any) -> T: ...
    def serial(self, event: str, value: T, *args: Any) -> T: ...
    def bail(self, event: str, *args: Any) -> Any | None: ...
    def parallel(self, event: str, *args: Any, timeout: float | None = None) -> None: ...

    # ── effect / 生命周期 ───────────────────────────────────
    def effect(self, setup: Callable[[], Disposer | None]) -> Disposer:
        """立即执行 setup，把返回的 disposer 归属当前插件 EffectStack。T"""

    @property
    def plugin_id(self) -> str | None:
        """当前 apply 期间的插件 id；非 apply 期为 None。"""

    @property
    def data_dir(self) -> Path: ...
    @property
    def home_dir(self) -> Path:
        """自包含 Home 根目录（默认 ``~/.yora/trellis``）；与 ``data_dir`` 同值（别名）。"""
    def plugin_data_dir(self, plugin_id: str | None = None) -> Path:
        """``<home>/plugin-data/<plugin_id>/``，自动创建（``apply`` 内省略 id）。
        非法 id（含 ``..`` / 路径分隔符）→ ``PluginMetaError``；``apply`` 外省略 id → ``PluginError``。"""
    @property
    def cache_dir(self) -> Path: ...
    @property
    def reload_queue(self) -> ReloadQueue: ...
    # 内核保留服务，恒可用：
    @property
    def config(self) -> ConfigService: ...
    @property
    def plugins(self) -> PluginManager: ...
    @property
    def http(self) -> HttpHost: ...
    @property
    def paths(self) -> PathsService: ...
```

```python
class ServiceRecord(BaseModel):
    key: str
    winner: str | None            # plugin id
    candidates: list[ServiceCandidate]

class ServiceCandidate(BaseModel):
    plugin_id: str
    priority: int
    load_order: int
    state: Literal["active", "overridden"]
```

**内核保留键**：`{"config", "plugins", "http", "paths"}`，`owner="kernel"`，`priority=KERNEL_PRIORITY=1_000_000`。

#### 1.1.1 `PluginContext`（T1b，传给 `apply()`）

```python
class PluginContext:
    plugin_id: str
    generation: int
    # 与 Context 同名同参的读访问：get/require/services/service_record/elections/
    # has_listeners/plugin_data_dir/data_dir/home_dir/cache_dir，以及 config/plugins/
    # http/paths/webui/themes 属性。均可在任意线程读取（返回 Publication 快照）。
    def provide(self, key: str, service: object, *, priority: int = 0) -> Disposer: ...
    def on(self, event: str, callback: Callable[..., Any], *, prepend: bool = False) -> Disposer: ...
    def off(self, event: str, callback: Callable[..., Any]) -> None: ...
    def effect(self, setup: Callable[[], Disposer | None]) -> Disposer: ...
    def adopt(self, disposer: Disposer) -> Disposer: ...
    def emit(self, event: str, payload: Any = None) -> None: ...
    # waterfall/serial/bail/parallel 同 Context；emit 的控制事件异步，其余同步。
    @property
    def jobs(self) -> PluginJobs: ...      # T2 受管后台任务，见 §1.5
```

- `apply(ctx, config)` 收到的 `ctx` 是这个门面；公开方法名与旧 `Context` 兼容，`if isinstance(ctx, Context)` 或访问 `ctx.events` 的内部实现不在兼容承诺内。
- 注册/注销类写方法验证三件事：调用线程是该插件的 `PluginLane` 工作线程、该插件有打开的激活、代次等于上下文携带的 `generation`。失败分别是 `ActivationScopeError` / `ActivationClosedError`。
- 内核服务（`http`、`webui` 等的注册方法）仍可能以内部路由作用域把注册归属到当前插件，但插件传入的 `PluginContext` 才是所有权依据；插件不能通过它冒用别的插件 id。
- 绑定实现是 `kernel/plugin_context.py`；`Context` 继续作为内核/服务内部门面与旧测试兼容入口，不作为插件授权来源。

### 1.2 `EffectStack`

```python
Disposer = Callable[[], None]

class DisposeReport(BaseModel):
    errors: list[DisposeError]      # {owner, message, traceback}

class EffectStack:
    def add(self, disposer: Disposer) -> Disposer: ...
    def extend(self, disposers: Iterable[Disposer]) -> None: ...
    def dispose(self) -> DisposeReport:
        """LIFO 回卷；幂等；错误隔离；之后的 add 抛 EffectClosedError。"""
    @property
    def disposed(self) -> bool: ...
```

### 1.3 Events

```python
Listener = Callable[..., Any]
WaterfallListener = Callable[[T, Callable[[T], T]], T]

class EventRegistry:
    def on(self, event: str, listener: Listener, *, prepend: bool = False) -> Disposer: ...
    def off(self, event: str, listener: Listener) -> None: ...
    def emit(self, event: str, payload: Any = None) -> None: ...
    def waterfall(self, event: str, value: T, *args: Any) -> T: ...
    def serial(self, event: str, value: T, *args: Any) -> T: ...
    def bail(self, event: str, *args: Any) -> Any | None: ...
    def parallel(self, event: str, *args: Any, timeout: float | None = None) -> None: ...
    def has_listeners(self, event: str) -> bool: ...
```

规则：监听器异常**不得**中断其它监听器（逐个 try/except + `logger.exception`）；`waterfall` 中监听器抛异常 → 记录并跳过该监听器，值原样传给下一个。

`parallel` 的 `timeout`（秒）约束**整次扇出**；超时记 warning 并返回，但 Python 无法强杀线程——仍在运行的监听器会继续在守护工作线程中执行，调用方与进程退出不被其拖住。

**控制事件（T1b）**：`plugin/state`、`service/elect`、`config/changed` 不由调用线程同步执行监听器。内核提交事务完成 Publication 替换后，把每个监听器按其 owner 投递到该插件的执行道；同一订阅者按控制序号 FIFO，同一事件内按注册顺序（`prepend` 置前）。生产者不等待监听器；监听器卡住只占住它自己的执行道。订阅者邮箱有界，溢出时丢弃最旧未执行事件并记 `W-CONTROL-EVENTS-DROPPED`；注销/卸载使已排队但未执行的回调跳过。控制事件是尽最大努力的通知，权威状态查询是 `ctx.get` / `ctx.plugins`。

### 1.4 `ReloadQueue`

```python
class ReloadQueue:
    def submit(self, fn: Callable[[], R], *, name: str = "job") -> Future[R]:
        """投递到唯一工作线程；返回 concurrent.futures.Future。T"""
    def submit_later(self, fn: Callable[[], R], delay: float, *, name: str = "") -> Disposer: ...
    def drain(self, timeout: float = 3.0) -> None:
        """停止接收新任务并等待在途任务（关停用）。"""
```

### 1.5 `ctx.jobs` — 受管后台任务（T2）

`ctx.jobs` 不是服务键，不参与选举，也不能被插件覆盖。每个插件的激活代次拿到一个绑定
`plugin_id + generation` 的 `PluginJobs` 门面。完整实现是 `kernel/jobs.py`。

```python
class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

class JobErrorInfo(BaseModel):
    code: str
    message: str

class JobInfo(BaseModel):
    id: str
    plugin_id: str
    name: str
    state: JobState
    created_at: str
    started_at: str | None
    finished_at: str | None
    timeout_s: float | None
    cancel_requested: bool
    cancel_reason: Literal["user", "timeout", "plugin_unloaded"] | None
    error: JobErrorInfo | None

class PluginJobs:
    @property
    def plugin_id(self) -> str: ...
    @property
    def generation(self) -> int: ...
    def submit(self, name: str, fn: Callable[[Job], Any], *, timeout: float | None = None) -> Job: ...
    def list(self) -> list[JobInfo]: ...
    def get(self, job_id: str) -> JobInfo | None: ...
    def cancel(self, job_id: str) -> bool: ...
    def counts(self) -> dict[str, int]: ...       # 六种状态都有键
    def run_on_lane(self, fn: Callable[[], Any], *, name: str = "job-callback") -> Any: ...

class Job:
    id: str
    plugin_id: str
    name: str
    timeout_s: float | None
    @property
    def state(self) -> JobState: ...
    @property
    def info(self) -> JobInfo: ...
    @property
    def cancelled(self) -> bool: ...
    @property
    def remaining(self) -> float | None: ...
    @property
    def result(self) -> Any: ...                 # 仅 SUCCEEDED 可用，否则抛 JobError
    def checkpoint(self) -> None: ...             # 取消失效时抛 JobCancelledError/JobTimeoutError
    def sleep(self, seconds: float) -> None: ...  # 可被取消/超时唤醒
    def cancel(self) -> bool: ...
    def wait(self, timeout: float | None = None) -> JobInfo: ...
```

**执行模型（T2）**

- `submit()` 立即返回；`fn(job)` 在该插件自己的守护工作池里执行。每个插件默认最多 **2 个并发 worker**
  + **32 个排队**（已运行的不计队列），队列满时在接纳前抛 `JobQueueFullError`，不会稍后偷偷执行。
  不同插件的工作池互相独立，也与 `PluginLane`、`ReloadQueue` 独立；一个慢任务不占执行道，
  不阻塞其他插件的写/控制事件，也不阻塞 5 秒级网络任务不该塞的 `reload_queue`。
- 任务线程不在插件执行道上。它可以读取 `PluginContext` 与 `ctx.*` 服务；`provide/on/off/effect/adopt`
  仍是执行道专属，任务线程直接调用会得到 `ActivationScopeError`。任务也不会绕过代次；需要注册
  变更的短回调可用 `ctx.jobs.run_on_lane(fn, name=...)` 投回该插件的执行道（走与生命周期命令相同的
  约 2 秒接纳预算；代次已关闭或接纳超时会抛错）。长耗时工作不要放在这个回调里，应继续留在 job。
- **超时**是执行预算，从 worker 真正开始执行时计时，排队时间不计入。到点后由定时器请求
  `cancel_reason="timeout"`；函数必须在 `checkpoint()` / `sleep()`（或自己的边界）观察取消并退出。
- **取消**是协作式的。队列中的任务被取消时立即变为 `CANCELLED`，`fn` 永远不会执行；运行中的
  任务只设置 `cancel_requested` 和取消事件，最终状态等函数返回/抛出后才确定。Python 不能强杀
  线程；若函数无视 token，任务会在状态上保持 `RUNNING`（`cancel_requested=true`），其迟到的返回值
  会被丢弃。
- `close_activation`（apply 失败、禁用、卸载、重载）会使该代次的 job scope 失效：排队任务立即取消，
  运行任务收到 `cancel_reason="plugin_unloaded"`，等待最多 2 秒让协作 worker 退场。仍不返回的
  daemon 线程会计入 `plugin.jobs_lingering` 警告；这不是强杀，也不是安全边界（T7）。
  旧代次/已关闭的 `ctx.jobs.submit()` 抛 `ActivationClosedError`；旧 `Job` 句柄仍可读取最终
  `JobInfo`，但 `PluginJobs.list()/get()/cancel()` 不再看到该作用域。
- 每个代次最多保留最近 **100 个已结束任务**（活跃任务始终保留）；`JobInfo` 不包含返回值，
  HTTP 也不暴露结果。`Job.result` 仅在 `SUCCEEDED` 时返回函数结果，否则抛 `JobError`。
- 错误投影：任务函数抛出 `TrellisError` 时保留其 `code`，其他异常记为 `job_failed`；取消/超时
  分别为 `job_cancelled` / `job_timeout`。异常写日志，`JobInfo.error` 只含 `code` 与 `message`，
  不含 traceback 或 secret。`Job.wait()` 在给的等待时间到期时返回当前快照（可能仍是运行态），
  调用方应检查 `state`。
- `name` 会经 `GET /api/jobs` 出现在 baseui 系统视图；不要把 token、路径隐私或用户数据放进任务名。

---

## 2. `ctx.config` — 分层配置

```python
class ConfigLayer(str, Enum):
    DEFAULTS = "defaults"
    PROFILE = "profile"      # <home>/launcher.yml
    USER = "user"            # <home>/launcher.local.yml
    CLI = "cli"              # --set / --port / --home / --portable

class ConfigSource(BaseModel):
    layer: ConfigLayer
    path: str | None          # CLI 层为 None
    exists: bool

class ConfigDump(BaseModel):
    schema_version: int
    sources: list[ConfigSource]
    values: dict[str, Any]                 # 合成后的顶层文档
    plugin_origin: dict[str, ConfigLayer]  # 每个插件配置最终来自哪层

class ConfigChange(BaseModel):
    plugin_id: str | None
    layer: ConfigLayer
    applied: bool
    restart_required: bool
    saved_path: str | None
    warnings: list[str]

class ConfigService(Protocol):
    schema_version: int
    data_dir: Path
    cache_dir: Path

    def effective(self) -> EffectiveConfig:
        """合成后的强类型配置（含 server / data / logging / disabled / insert）。L"""

    def plugin(self, plugin_id: str) -> dict[str, Any]:
        """该插件当前生效配置（原始 dict，已被其 Config 校验过）。T"""

    def revision(self, plugin_id: str) -> str:
        """该插件生效配置的内容版本（只读 CAS token）。T"""

    def disabled_revision(self) -> str:
        """生效 disabled 并集的内容版本（只读 CAS token）。T"""

    def layer_of(self, plugin_id: str) -> ConfigLayer:
        """该插件配置最终来自哪一层。T"""

    def set_plugin(self, plugin_id: str, config: Mapping[str, Any], *, save: bool = True) -> ConfigChange:
        """整段替换并校验、原子落盘到 USER 层。改后由 ctx.plugins 负责重载该插件。L"""

    def reset_plugin(self, plugin_id: str) -> ConfigChange:
        """移除 USER 与 PROFILE 层的该插件键，回落 DEFAULTS。L"""

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> ConfigChange:
        """改 USER 层 disabled 集合（并集语义的反向操作）。L"""

    def dump(self) -> ConfigDump: ...
    def schema(self, plugin_id: str | None = None) -> dict[str, Any]:
        """plugin_id=None → 顶层 JSON Schema；否则该插件 Config 的 JSON Schema。T"""

    def reload(self) -> ConfigChange:
        """重新读取 PROFILE/USER 文件；失败保留旧值并抛 ConfigInvalidError。L"""

    def path_of(self, layer: ConfigLayer) -> Path: ...

class EffectiveConfig(BaseModel):
    schema_version: int = 1
    server: ServerConfig
    data: DataConfig
    logging: LoggingConfig
    disabled: list[str] = []
    insert: list[InsertEntry] = []
```

```python
class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = "127.0.0.1"
    port: int = Field(47600, json_schema_extra={"restart_required": True})
    port_scan_limit: int = Field(100, json_schema_extra={"restart_required": True})
    token: str | None = Field(None, repr=False, json_schema_extra={"restart_required": True})

class DataConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    home: str | None = Field(None, json_schema_extra={"restart_required": True})   # 默认 ~/.yora/trellis
    dir: str | None = Field(None, json_schema_extra={"restart_required": True})    # home 的兼容别名
    portable: bool | None = Field(None, json_schema_extra={"restart_required": True})

class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: Literal["debug", "info", "warning", "error"] = Field(
        "info", json_schema_extra={"restart_required": True}
    )
    file: bool = True

class InsertEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    module: str
    config: dict[str, Any] = {}
```

**Patch 规则**见 [architecture.md §7](architecture.md)：后层对 `plugins.<id>` 整段替换；`disabled` 取并集；`insert` 追加同 id 替换；顶层标量覆盖。

---

## 3. `ctx.plugins` — 插件与版本管理

### 3.1 枚举与记录

```python
class PluginState(str, Enum):
    ACTIVE = "active"
    OVERRIDDEN = "overridden"
    DISABLED = "disabled"
    FAILED = "failed"
    WAITING = "waiting"
    APPLYING = "applying"       # 初次启用/激活的 apply 正在执行（公开瞬态）
    RELOADING = "reloading"     # reload / set_config 的重新应用正在执行（公开瞬态）

class Diagnostic(BaseModel):
    code: str                 # "W-AMBIGUOUS-PRIORITY" / "ui_contract_incomplete" / ...
    level: Literal["info", "warning", "error"]
    message: str
    details: dict[str, Any] = {}

class PluginErrorInfo(BaseModel):
    code: str                 # plugin_import / plugin_apply / plugin_meta / incompatible / ...
    message: str
    traceback: str | None

class PluginRecord(BaseModel):
    id: str
    name: str
    version: str                       # SemVer
    description: str
    author: str
    priority: int
    provides: list[str]                # 声明值
    inject: list[str]                  # 声明值
    platforms: list[str]               # 空 = 全平台
    requires_launcher: str
    version_compatible: bool
    state: PluginState
    enabled: bool                       # 是否在启动集合中（disabled 的逆）
    required: bool                      # 必需插件（见 failure matrix）
    source: Literal["builtin", "entry_point", "directory", "insert"]
    module: str
    load_order: int
    error: PluginErrorInfo | None
    overrides: list[str]               # 本插件覆盖掉的插件 id
    overridden_by: str | None          # 摘要：若被覆盖，胜者 id
    overridden_keys: list[str]         # 逐键事实：本插件落败的键
    winning_keys: list[str]            # 逐键事实：本插件胜出的键
    config: dict[str, Any]             # 当前生效配置（JSON-safe）
    config_schema: dict[str, Any]      # JSON Schema 2020-12
    config_layer: ConfigLayer          # config 最终来源层
    diagnostics: list[Diagnostic]
    capabilities: list[str]            # 若提供 webui：其 capabilities

class OverrideEntry(BaseModel):
    key: str
    plugin_id: str
    priority: int
    load_order: int
    state: Literal["active", "overridden"]
    overridden_by: str | None
    since: str                          # ISO-8601 UTC
    reason: Literal["initial", "higher_priority", "tie_first_loaded",
                    "winner_disabled", "winner_failed"]

class CompatibilityReport(BaseModel):
    plugin_id: str
    plugin_version: str
    launcher_version: str
    requires_launcher: str
    compatible: bool
    code: Literal["ok", "incompatible", "invalid_specifier"]
    reasons: list[str]

class ChangeResult(BaseModel):
    plugin_id: str
    applied: bool
    state: PluginState
    restart_required: bool
    restart_reason: Literal["no_hot_reload", "field_restart_required", "code_changed"] | None
    saved_path: str | None
    warnings: list[str]
    overrides: list[str]               # 本次变更引发的覆盖关系变化（胜者 id 列表）
    error: PluginErrorInfo | None = None

class ServicesSnapshot(BaseModel):
    services: dict[str, ServiceRecord]   # key -> 见 §1.1
```

### 3.2 `PluginManager`

```python
class PluginManager(Protocol):
    launcher_version: str

    def list(self) -> list[PluginRecord]:
        """全部已知插件（含 failed/disabled），按 load_order 升序。T"""

    def get(self, plugin_id: str) -> PluginRecord:
        """未知 id → UnknownEntityError。T"""

    def services(self) -> ServicesSnapshot: ...

    def enable(self, plugin_id: str) -> ChangeResult: ...
    def disable(self, plugin_id: str) -> ChangeResult: ...

    def set_config(self, plugin_id: str, config: Mapping[str, Any]) -> ChangeResult:
        """整段替换（不是 merge）；校验失败 → ConfigInvalidError，不落盘不生效。
        在目标插件执行道运行并等待结果。"""

    def reload(self, plugin_id: str) -> ChangeResult:
        """重新 import + apply（版本升级后用）。在目标插件执行道运行并等待结果。"""

    def check_compatibility(self, plugin_id: str, version: str | None = None) -> CompatibilityReport: ...

    def override_chain(self, key: str) -> list[OverrideEntry]:
        """按 (priority DESC, load_order ASC) 排序的完整候选链，含胜者。T"""

    def override_chains(self) -> dict[str, list[OverrideEntry]]: ...

    def counts(self) -> dict[str, int]:
        """各公开状态的插件数量（``/api/plugins`` 与健康快照使用）。T"""
```

**行为约束**
- 每次 `enable`/`disable`/`set_config`/`reload` 都是目标插件执行道上的一个生命周期命令：同一插件串行，不同插件并行。本插件已有未完成写命令时，新请求最多等待约 2 秒，之后抛 `PluginWriteBusyError`，**本次未执行且不会稍后执行**；这不再是跨插件全局锁。`details` 含被拒绝请求的 `plugin_id` / `operation` / `timeout_seconds`，以及执行道占道者 `holder`（`plugin_id` / `operation` / `started_at` / `state`）；`state` 为该插件当时的公开状态（可能是 `applying` / `reloading`），不含配置值或凭据。
- 写操作执行期间，`PluginRecord.state`、插件列表/详情与 `plugin/state` 事件真实公开 `applying` / `reloading`；执行结束或失败后回到实际最终状态，不再把瞬态折叠成 `active`。
- `enable`/`disable`/`set_config` 都是**事务性**：失败则配置与运行态均回滚，`ChangeResult.applied=false` + `error`。配置补偿写使用 CAS，不能覆盖并发产生的更新 revision。
- 三者的持久化统一委托 `ctx.config`（写 USER 层），Loader 只负责挂载/卸载/选举；**禁止**在 `PluginManager` 内另写一套配置文件读写。
- `PluginManager` 自身维护的唯一状态是"覆盖链的 `since` / `reason`"，其余一切（状态、顺序、配置）都从不可变 Publication、Loader 与 `ctx.config` 读取，不缓存第二份真相。
- `list`/`get`/`services`/`counts` 先取一份 Publication，单次调用内不混用不同瞬间的状态；其他插件的慢 `apply()`/监听器不会阻塞这些读取。
- 禁用胜出者 → 重新选举，次位**无重启**变 `active`，`ChangeResult.overrides` 报出新的胜者。
- 禁用唯一启用的 `webui` 提供者仍抛 `PluginRequiredError`。并发撤销在 `ControlLock` 内按“当前提供者 + 未完成撤销 intent”校验并登记，操作结束释放。
- `restart_required` 仅在两种情况下为 true：该插件配置含 `restart_required` 字段，或插件代码文件 mtime 变化（`code_changed`）。
- 重载是先撤后装：import/定义准备失败保留旧实例；新 `apply()` 失败不复活旧实例，插件为 `failed`。

---

## 4. `ctx.http` — 传输宿主（内核保留）

```python
@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: Mapping[str, str]
    body: bytes
    peer: str
    path_params: Mapping[str, str] = field(default_factory=dict)   # {name} 路由的解析结果
    @property
    def json(self) -> Any: ...            # 解析失败 → InvalidRequestError
    def query_one(self, name: str, default: str | None = None) -> str | None: ...
    def header(self, name: str, default: str | None = None) -> str | None: ...

@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int = 200
    body: bytes = b""
    media_type: str = "application/json; charset=utf-8"
    headers: Mapping[str, str] = field(default_factory=dict)

Handler = Callable[[HttpRequest], HttpResponse]

class Router(Protocol):
    owner: str

    def route(self, method: str, path: str, handler: Handler,
              *, match: Literal["exact", "prefix"] = "exact") -> Disposer:
        """path 支持 {name} 占位，解析结果放入 request.path_params。
        同 owner 同 method+path 重复 → PluginError（路由冲突立即失败）。T"""

    def fallback(self, handler: Handler) -> Disposer:
        """未命中任何命名路由时调用；全局只允许一个 fallback。T"""

class HttpHost(Protocol):
    host: str
    port: int
    base_url: str                          # "http://127.0.0.1:47601"

    def router_for(self, owner: str) -> Router:
        """取得按 owner 隔离的路由表；owner 卸载时其路由自动释放。T"""

    def route_count(self) -> int: ...
    def stop(self, *, timeout: float = 3.0) -> None: ...
```

`ctx.http.router_for(ctx.plugin_id or "app")` 是唯一挂载方式；**禁止**自行 `HTTPServer`。

响应辅助函数（`services/http/responses.py`，经 `trellis.services.http` 门面重导出）：

```python
def json_response(data: Any, status: int = 200, headers: Mapping[str, str] | None = None) -> HttpResponse
def text_response(text: str, status: int = 200, media_type: str = "text/plain; charset=utf-8") -> HttpResponse
def bytes_response(data: bytes, media_type: str, status: int = 200) -> HttpResponse
def error_response(code: str, message: str, status: int = 400, details: Any = None) -> HttpResponse
def redirect(location: str, status: int = 302) -> HttpResponse
```

---

## 5. `ctx.webui` — UI 宿主

可被更高 `priority` 的插件整体覆盖。Kernel/服务对它只有三个核心要求：渲染首页、挂载路由、读静态资源。

```python
class WebUICapability(str, Enum):
    WIDGETS = "widgets"
    SETTINGS = "settings"
    THEMES = "themes"
    SEARCH = "search"

class WebUIHost(Protocol):
    plugin_id: str
    name: str
    version: str
    capabilities: frozenset[str]           # WebUICapability 值集合

    def mount(self, router: Router) -> Disposer:
        """把自身路由挂到 http 宿主（通常即 CORE 路由集）。apply 内调用一次。"""

    def index_html(self) -> str:
        """首页 HTML（GET / 的响应体）。T"""

    def static(self, path: str) -> tuple[bytes, str] | None:
        """相对路径 → (内容, media_type)；未命中 None（由路由层 404）。T"""

    # ── 局部扩展能力（capabilities 含 widgets/settings 时才可实现）──
    def register_widget(self, widget: Widget) -> Disposer:
        """注册到工作站槽位。不支持 → CapabilityUnavailableError。T"""

    def register_setting_panel(self, panel: SettingPanel) -> Disposer:
        """注册设置面板。不支持 → CapabilityUnavailableError。T"""

    def widgets(self) -> list[Widget]:
        """按 (slot, order, id) 排序的快照。T"""

    def setting_panels(self) -> list[SettingPanel]: ...

    # ── 服务端登记面（baseui 0.6.0+；语义见 §5.2）──
    def declare_capability(self, name: str) -> None: ...

    def register_view(self, contribution: Mapping[str, Any]) -> Disposer: ...
    def views(self) -> list[dict[str, Any]]: ...

    def register_settings_section(self, section: Mapping[str, Any]) -> Disposer: ...
    def settings_sections(self) -> list[dict[str, Any]]: ...

    def register_asset_root(self, plugin_id: str, directory: Path | str) -> Disposer: ...

    def register_chrome(self, name: str, spec: Mapping[str, Any]) -> Disposer: ...
    def chrome(self) -> dict[str, dict[str, Any]]: ...

    # ── 品牌身份（baseui 0.7.0；栈式：后者胜、释放回退；见 §5.2）──
    def register_branding(self, spec: Mapping[str, Any]) -> Disposer: ...
    def branding(self) -> dict[str, Any] | None: ...
```

```python
SlotKey = Literal[
    "workspace.cards",      # 启动网格中的卡片（最常见）
    "workspace.top",        # 网格上方条带（搜索框/活动）
    "sidebar.bottom",
]

class Widget(BaseModel):
    id: str
    title: str
    slot: SlotKey = "workspace.cards"
    order: int = 0
    icon: IconRef | None = None
    html: str | None = None            # 内联 HTML 片段（已转义上下文由 UI 决定）
    es_module: str | None = None       # 相对 URL 的 ES 模块，导出 mount(el, ctx)
    api: str | None = None             # 该 widget 的数据端点（相对 /api）
    props: dict[str, Any] = {}
    refresh_ms: int | None = None       # 建议轮询间隔；None = 不轮询

class SettingPanel(BaseModel):
    id: str
    title: str
    order: int = 0
    description: str = ""
    form_schema: dict[str, Any] | None = None    # 表单 JSON Schema（由插件 Config 导出）
    values: dict[str, Any] = {}                  # 当前值（GET /api/webui/settings 返回）
    api: str | None = None                       # 提交端点（PUT），None = 只读面板
    html: str | None = None
    es_module: str | None = None
```

约束：同一 `widget.id` 重复注册 → 后者胜并记 `Diagnostic(widget_duplicate)`；`slot` 必须是 `SlotKey` 之一；`es_module` 必须是同源相对路径（禁止 `http(s)://` 外链，避免 CSP 漏洞）。

设置扩展由 `GET /api/webui/settings` 的 `SettingPanel` 承载，**不属于 widget 槽位**（`services/webui/contract.py`
的 `SLOT_KEYS` 与本节 `SlotKey` 一致；0.2.0 起已删除旧的设置槽位名）。

### 5.1 UI 扩展协议（UI_API = 1，baseui 0.2.0+）

> **范围**：本节描述 baseui 插件默认前端（`src/trellis/plugins/baseui/web/`）的**前端内部扩展协议**，**不是 HTTP 端点**。贡献模块是同源 ES
> module，由壳（`js/app.js`）在浏览器内加载；座位表与门面在 `js/contract.js`，加载器在
> `js/contrib.js`。`GET /api/webui/contributions` 清单端点**尚不存在**；贡献清单随
> `GET /` 的 bootstrap payload（`contributions`）下发，**壳不内置任何视图**——内置「系统」视图也由
> `baseui` 插件在服务端经 `ctx.webui.register_view()` 登记（baseui 0.7.0，见 §5.2）。

#### 5.1.1 版本握手

贡献模块必须导出**数字** `UI_API`（壳侧常量 `contract.js::UI_API = 1`）。加载器要求
`typeof module.UI_API === "number"` 且有限，并且 `Math.floor(UI_API) === UI_API_ROOT`（`UI_API_ROOT = 1`）。
不满足时抛 `contrib_ui_api_missing` / `contrib_ui_api_mismatch` 并**拒绝加载**，不做"尽力兼容"（INV-10）。

#### 5.1.2 座位表（`SEATS`）

壳在加载任何贡献之前，用 `app.js::declareSeats()` 一次性 `declare` 全部 5 个座位；贡献只能向
**已声明**的座位注册，未声明注册抛 `seat_not_declared`（INV-1）。

| 座位 | kind | 状态与规则 |
| :--- | :--- | :--- |
| `nav` | list | 由 `main` 视图**投影**：`main` 注册项 `nav !== false` 时自动出现在导航。**禁止直接注册**，`register("nav", …)` 抛 `projected_seat`（INV-8） |
| `main` | keyed | 内容页，同一时刻一个激活项；`id` 兼作 URL hash 键（已实现 `#/view/<id>` 深链，未知 hash 回落到首个视图并 toast） |
| `board` | list | **预留**：壳已声明、贡献可注册，0.5.0 不投影、不渲染 |
| `sidebar` | list | **预留**：同上（`#slot-sidebar-bottom` 只服务 **widget** 槽位，与本座位无关） |
| `status` | list | **预留**：同上 |

#### 5.1.3 注册项字段（对齐 `contract.js::normalizeEntry`）

| 字段 | 类型 | 规则 |
| :--- | :--- | :--- |
| `id` | string | 必填；trim 后非空；长度 ≤ 128；**跨座位全局唯一**。重复注册抛 `duplicate_entry` 并点名当前占用者 |
| `title` | string | 可省略，缺省回落为 `id` |
| `subtitle` | string | 可省略；壳在 `main` 的内容 header 里渲染一行副标题（baseui 0.3.0+） |
| `order` | number | 可省略，非有限数按 `0`；快照按 `(order, id)` 升序 |
| `icon` | string | 可省略；壳的导航投影据此选用内联图标（无匹配则用默认图标） |
| `nav` | boolean | 仅对 `main` 生效：`false` 表示该视图不做导航投影；其他座位恒为 `false` |
| `mount` | function | `mount(root, props)`，与 `es_module` **二选一**；返回函数视为该视图的 cleanup |
| `es_module` | string | 与 `mount` **二选一**；同源 URL。`main` 激活时壳动态 `import()` 并调用模块导出的 `mount(root, props)`；模块可选导出 `unmount()` |
| `unmount` | function | 可省略；壳在视图切换/拆卸时调用 |
| `styles` | string[] | 可省略；同源样式表 URL，视图挂载时注入 `<head>`（`data-contrib-style=<id>`）、卸载时移除 |

`register(seatId, spec)` 返回**幂等 disposer**——重复调用无副作用，是贡献注销的唯一手段（INV-3）。
注册项在注册时被规范化并 `Object.freeze`，`mount`/`es_module` 都缺省时抛 `invalid_entry`。

#### 5.1.4 门面 `createUiFacade`

壳把**冻结**的 `ui` 门面交给贡献模块的 `apply(ui)`（`contract.js::createUiFacade`）：

| 成员 | 说明 |
| :--- | :--- |
| `uiApi` | 数字 `UI_API` |
| `host` | 冻结的 `{id, version}`（内置壳为 `id="baseui"`、`version` = 启动页版本） |
| `seats` | 冻结的 `SEATS` 副本 |
| `register(seatId, spec)` | 见 5.1.3，返回幂等 disposer |
| `whenSeat(seatId, callback)` | 座位已声明则**立即**执行 `callback(seat)`，否则挂起；返回取消函数（回调返回的函数在注册表 teardown 时自动执行） |
| `entriesOf(seatId)` | 该座位的只读快照（`(order, id)` 排序） |
| `subscribe(seatId, listener)` | 订阅该座位的注册/注销事件；返回 `off()` |
| `declarationOf(seatId)` | 该座位的声明记录 `{seatId, kind, ownerId}`；未声明为 `null` |
| `navigate(viewId)` | 请求壳切换到某个 `main` 视图；目标不存在时返回 `false` |

门面**不含** `declare` 与 `teardown`（INV-1/INV-4）；壳**不 import 任何贡献实现**——贡献只经
bootstrap `contributions` 清单加载（baseui 0.7.0 起内置视图也走同一清单），内容页永远不会出现在
`app.js` 的 import 图里。

#### 5.1.5 加载与隔离（`contrib.js`）

1. **同源校验**：`new URL(raw, location.origin)` 之后，origin 必须等于页面 origin，否则抛
   `contrib_cross_origin`。因此跨域 `http(s)://`、`//host/path`、`javascript:`、`data:` 全部被拒绝；
   `es_module` 与 `styles` 走同一函数 `sameOriginUrl()`。
2. **动态 `import()`**：5s 超时（`contrib_timeout`）；模块导入失败为 `contrib_import_failed`。
3. **握手**：见 5.1.1；随后模块必须导出 `apply(ui)`，否则 `contrib_apply_missing`。
4. **贡献级 effect 台账**：`apply(ui)` 执行期间，本次贡献对 `register`/`whenSeat` 的调用都被记入
   该贡献的 `scopedDisposers`；`apply` 半途抛错时**逆序回滚**已做的注册、移除已注入的样式表，
   绝不泄漏半截注册。`apply` 返回的函数与样式移除合并为本贡献的 disposer。
5. **失败隔离**：每个贡献独立 `try/catch`。失败时 `loadContributions()` 记入 `failed[]`，并在
   `#shell-audit` 渲染错误卡（贡献 id + phase + code + 消息 + 重试按钮）；壳与其它贡献继续工作，
   不会白屏。重试成功会派发 `trellis:contributions-changed`。
6. **样式**：无论贡献清单级 `styles`（加载器注入）还是 `main` 注册项级 `styles`（壳在视图挂载时注入），
   都只接受同源 URL，并以 `<link rel="stylesheet">` 注入 `<head>`；对应卸载/回滚路径移除。
7. **拆卸**：`teardownContributions()` 按加载的**逆序**调用每个贡献的 disposer；壳在 `beforeunload`
   里还会 `registry.teardown()`（逆序执行注册项 `unmount`、`nav` 反投影与注入 disposer）。

#### 5.1.6 不变量（INV）摘要

| 编号 | 不变量 | 实现落点 |
| :--- | :--- | :--- |
| INV-1 | 座位声明只归壳；贡献只能向已声明座位注册 | `app.js::declareSeats` → `SeatRegistry.declare`（重复声明 `seat_already_declared`） |
| INV-2 | 注册项 `id` 全局唯一；重复即 fail-loud 并点名占用者，绝不"后者静默胜" | `SeatRegistry.register` / `_findEntryById`（`duplicate_entry`） |
| INV-3 | 每个 `register` 返回幂等 disposer；拆卸逆序 | `register` 返回带 `disposed` 标志的闭包；`teardown` / `teardownContributions` 逆序 |
| INV-4 | 贡献只收冻结门面；门面不含生命周期（无 `declare`/`teardown`） | `createUiFacade` |
| INV-7 | 启动审计：有视图但激活视图不可解析时渲染诊断横幅，绝不白屏；**视图为空是合法配置**（壳渲染空状态，贡献加载失败由加载器渲染错误卡） | `app.js::reportAudit` / `renderAudit` / `renderMainEmpty`（`contract.js` 头注释把同一条编为 INV-9） |
| INV-8 | `nav` 投影：导航只能来自 `main` 视图，从结构上消除"有导航无内容" | `SeatRegistry.register` 的 `projected_seat` 护栏 + `_projectNav` / `_unprojectNav` |
| INV-10 | `UI_API` 主版本不匹配拒绝加载，绝不猜测兼容 | `contrib.js::loadOne` 握手（`contrib_ui_api_mismatch`） |

> 编号沿用实现内注释：`contract.js` 顶部过渡契约给出 INV-1/2/3/4/9/10，`app.js` 把启动审计记作
> INV-7、hash 深链记作 INV-11；`nav` 投影在 `register` 内未单列编号，本节沿用任务书编号 INV-8。

#### 5.1.7 演进

| 版本 | 扩展协议/壳的变化 |
| :--- | :--- |
| `0.2.0` | `contract.js` 座位注册表 + `contrib.js` 加载器 + `UI_API = 1` 握手；`nav` 由 `main` 投影 |
| `0.3.0` | 壳层与内容 header；`main` 注册项新增可选 `subtitle`；hash 深链 `#/view/<id>` |
| `0.4.0` | 独立设置窗口七分区（走既有 HTTP 端点，不改本协议） |
| `0.5.0` | CAS 消费、设置窗口/样式模块化、侧栏偏好；本协议**无破坏性变更**，仅文档收口 |
| `0.6.0` | 服务端登记面：`register_view` / `register_settings_section` / `register_chrome` / `register_asset_root` / `declare_capability`，随 bootstrap 下发（见 §5.2） |
| `0.7.0` | 内置「系统」视图改由 `baseui` 服务端登记（随 `contributions`），壳删除静态视图列表 `contrib/builtin.js`；`plugins.baseui.show_system` 关闭即不登记；新增 `register_branding`（bootstrap `branding`） |
| `0.8.0` | 视图级配色：`register_view` 新增可选 `theme` / `palette` / `scope`（随 `contributions` 下发，壳把 token 画进作用域 `<style>` 槽，见 §5.2 末）；本协议**无破坏性变更** |

### 5.2 服务端登记面（baseui 0.6.0+，0.7.0 补齐视图与品牌）

前端扩展清单不是壳内静态写死的，而是插件在 `apply()` 里向 `ctx.webui` 登记、随 bootstrap payload
下发。登记与插件生命周期绑定：`register_*` 返回幂等 disposer，`apply()` 所在的插件 effect 栈会接管
它，插件被禁用/重载时清单同步消失。

| 方法 | 作用 | bootstrap 字段 |
| :--- | :--- | :--- |
| `register_view(contribution)` | 声明一个视图贡献：`id` + 同源 `es_module`（必填），加上 `title` / `order` / `nav` / `icon` 清单元数据；可选 `theme` / `palette` / `scope` 声明**视图级配色**（见本节末）；壳按 `(order, id)` 依次加载模块，模块在 `apply(ui)` 里 `register("main", …)` 登记真正的座位项与导航投影（§5.1.3） | `contributions`（按 `(order, id)` 排序；视图项恒带 `theme` / `palette` / `scope`，默认 `null` / `null` / `"main"`） |
| `register_settings_section(section)` | 设置窗口的一个分区；壳在打开设置时动态 `import(es_module)` | `settings_sections`（按 `(order, id)`） |
| `register_chrome(name, {es_module})` | 壳容器 + 插件行为模块（当前唯一槽位 `search`） | `chrome`（`name → spec`） |
| `register_asset_root(plugin_id, directory)` | 把目录挂到 `/assets/plugins/<plugin_id>/…`（同源、防穿越） | — |
| `declare_capability(name)` | 追加一个能力位；`bootstrap()` 仍按 provider 是否在位过滤 | `capabilities` |
| `register_branding(spec)` | 壳的品牌身份：`name`（必填）、`version_label`、`mark`（同源图片，同时用作 favicon）、`title_template`（`{view}` / `{name}` 占位） | `branding`（`{…}` 或 `null`） |

约束：

- `id` / `plugin_id` 匹配 `[A-Za-z0-9._:-]{1,128}`；`es_module` 必须是以 `/` 开头的同源相对路径
  （禁止 `http(s)://` 外链）；
- 同一 `id` 重复登记 → **后者胜**，并记 `Diagnostic`（`view_duplicate` /
  `settings_section_duplicate` / `widget_duplicate` / `setting_panel_duplicate`）；
- 旧 disposer 不会误删后来登记的同名项（按对象身份比对）；
- `branding` 是**栈**而不是"后者覆盖前者"：最新登记生效，释放后回退到上一次登记（无登记时
  `branding: null`），这样整合包可以临时覆盖 `baseui` 的默认品牌。`mark` 走与 `es_module` 相同的
  同源校验；`version_label` 省略时由壳解析为 `v<宿主 version>`；`title_template` 缺省
  `"{view} · {name}"`。四个字段都是**文本**，控制字符/换行与超长值被拒绝（品牌是文案，不是 HTML）。

`baseui` 是这套登记面的第一个消费者：`plugins.baseui.show_system`（默认 `true`）打开时，它在
`apply()` 里注册内置「系统」视图贡献（`id="system"`、`order=20`、
`es_module="/assets/contrib/views/system.js"`）。关闭后不登记，模块不会被加载，导航项与内容页同时
消失（壳渲染"没有可进入的视图"空状态）；第三方 UI 覆盖 `webui` 时，内置视图属于 `baseui` 的宿主
实例，不随覆盖者出现。

`plugins.baseui.brand` 提供品牌默认值（`name="Trellis"`、`version_label=null`、`mark=null`、
`title_template="{view} · {name}"`）。客户端渲染：侧栏名称、名称后的版本标签、`mark` 图片（替换
内置图标）、`<link rel="icon">`（替换内置 favicon）、以及按模板拼出的 `document.title`；宿主未登记
`branding` 时回落到内置品牌，行为与 0.6.0 一致。

> 贡献清单只决定**加载哪些模块**；`title` / `subtitle` / `nav` / `icon` 等座位项字段仍由模块在
> `apply(ui)` 里的 `register("main", …)` 决定。内置 `system.js` 自己登记 `nav: true`、`icon:
> "monitor"`、`order: 20`，与贡献清单保持一致（清单里的同名字段用于排序与 manifest）。

#### 5.2.1 视图级配色（baseui 0.8.0）

视图可以带一套只在它激活时生效的配色。声明式，**没有回调钩子**：壳只认下面三个字段，
`register_view` 校验形状后原样放进 bootstrap 的对应 `contributions` 项。

| 字段 | 类型 | 默认 | 语义 |
| :--- | :--- | :--- | :--- |
| `theme` | `string \| null` | `null` | 借用一个已注册主题的 **token**：壳取 `/api/theme.css?theme=<id>&mode=<light\|dark>` 里第一段 `:root{…}` 的声明。只借变量，**不搬**主题自带的装饰 CSS / 背景图 / `@import` |
| `palette` | `{ "*" \| "light" \| "dark": { "--name": "value" } } \| null` | `null` | 内联覆盖；按 `*` → 当前具体模式（`auto` 先由 `prefers-color-scheme` 解析成 light/dark）的顺序合并到 `theme` 的 token 之上。不需要注册主题 |
| `scope` | `"main" \| "page"` | `"main"` | `main` = 只作用于 `#shell-main`（侧栏与内容标题栏保持页面级主题）；`page` = 作用于 `:root`（整页，含侧栏/标题栏，弹层也跟随） |

语义与约束：

- **A-B-C 直接切换**：每个视图激活时算出「自己的 token 集合」，写进该作用域的 `<style>` 槽；
  没有 `theme` 也没有 `palette` 的视图 → 两个槽都清空 → 回到页面级主题。不做过渡动画，切换即换。
- **样式只取一次**：同一 `(theme, mode)` 的 token 在一个会话内只拉一次；壳把结果缓存在内存，
  再切回同一主题/模式时**不发请求**、不重载样式表（`<link id="theme-stylesheet">` 不参与视图配色）。
  导航项悬停/聚焦时会预取，首次进入通常已命中缓存。
- **失效**：`theme/changed`（切主题/改模式）时缓存标脏，下一次使用时带 `If-None-Match` 条件请求；
  内容没变就只花一个 304。模式变化会成为新的缓存键（`mode` 是键的一部分）。
- **作用域内派生**：`main` 作用域额外重新派生内容面 token（`--nx-content-bg` / `--nx-hairline` /
  `--nx-tint*`，见 `plugins/baseui/web/css/base.css`），否则这些在 `:root` 已解析的派生值不会跟随视图配色。
- **安全**：`palette` 的变量名必须形如 `--trellis-*`，值拒绝 `{ } < > ; \`、换行与 `/*`（它会进 CSS
  声明块，不能留注入或截断的口子）；客户端仍会再过滤一遍，因为 bootstrap 可能来自第三方宿主。
  `theme` 引用不存在的 id **不是错误**：服务端回落到 `default` 主题的 token，视图照样可用。
- **设置窗口不受影响**：`main` 作用域只碰 `#shell-main` 子树，设置窗口在 `#app` 之外，始终用页面主题。
- 契约测试：`tests/test_webui.py`（passthrough / 校验 / 设置分区不带这三字段 / 主题 CSS 分段）。
  冒烟：`tmp/accept-t10`（四个视图分别用 theme、inline palette、page scope、无配色）。

### 5.3 背景存储与导入（baseui 0.7.0）

背景**不是**一个新的 `ctx` 服务：它是「主题 manifest 的一个可选字段」+「`baseui` 插件自己的 HTTP 路由
+ 客户端 CSS 变量」三件事的组合。这样做是为了让覆盖 `webui` 的第三方 UI 可以选择完全不支持背景，
而不会因为内核多出一个服务键被迫实现。

**两个来源，客户端优先级：用户导入 > 主题自带 > 无。**

| 来源 | 声明处 | 生效方式 |
| :--- | :--- | :--- |
| 主题自带 | `ThemeManifest.background`（同源图片路径，如 `/assets/favicon.png`） | `ThemeService.css()` 末尾追加 `:root{--trellis-bg-image:url("…")}`，跟随当前主题 |
| 用户导入 | `plugins.baseui.background.image`（`<16hex>.<ext>` 内容寻址 id） | 客户端把 `url(...)` 写进 `<html>` 的内联 `--trellis-bg-image`，覆盖主题值；`null` 时移除内联覆盖 → 回退主题 |

两者的**不透明度 / 模糊 / 位置**共用 `plugins.baseui.background` 的三个字段（`opacity` 0–1、`blur`
0–40px、`position` ∈ center/top/bottom）：它们作用于「当前生效的那张图」，与来源无关。bootstrap
`prefs.background` 是这三个字段 + `url`（`/api/baseui/backgrounds/<id>` 或 `null`）的快照，见
[http-api.md §3.1](http-api.md)。

**客户端渲染契约**（`plugins/baseui/web/css/base.css` + `js/app.js::applyBackground()`）：

- 变量族挂在 `<html>`：`--trellis-bg-image`（CSS `url()` 或空）、`--trellis-bg-opacity`、
  `--trellis-bg-blur`、`--trellis-bg-position`；
- 壳里有一个固定定位、`z-index:0`、`aria-hidden` 的背景层 `.bg-layer`，尺寸 `100%` 并
  `transform: scale(1.03)`（遮住模糊时的边缘透明），只消费上述变量；
- 内容层（`#app`）在 `z-index:1`；外壳表面（侧栏 / 内容区 / 顶部栏）改为半透明以透出背景，
  **对话框 / 弹层保持不透明**（可读性优先）；
- 没有 `--trellis-bg-image` 时 `.bg-layer` 不绘制任何东西，行为与 0.6.0 一致；
- `prefers-reduced-motion` 下不加过渡动画。

**存储契约**（由 `baseui` 提供，路由见 [http-api.md §8.5](http-api.md)）：

- 目录 `<home>/plugin-data/baseui/backgrounds/`；文件名为 `sha256(bytes)[:16]` + 规范化扩展名
  （`.png` / `.jpg` / `.webp`），内容寻址 → 同字节只存一份；
- `ThemeManifest.background` 校验（`_validate_background`）：必须是同源相对路径，**禁止** `://`、
  以 `//` 开头、引号 / 反斜杠 / 尖括号 / 控制字符——它最终会被拼进 CSS `url("…")`，不能给注入留口子；
- 导入上限：解码后 768 KiB（HTTP body 上限 1 MiB，见 §4）；客户端负责先缩放/压缩；
- 启动 `prune` 只保留配置引用的那一张；替换顺序必须是「先保存新配置（CAS），再删旧图」；
- 路由随 `baseui` 赢得 `webui` 选举挂载、失位释放（与 §5.2 的登记面同生命周期），
  因此第三方 UI 覆盖时这些端点 404，不会继承一个"孤儿"存储接口。

---

## 6. `ctx.themes` — 皮肤管理

```python
class ThemeMode(str, Enum):
    LIGHT = "light"
    DARK = "dark"
    AUTO = "auto"

class ThemeManifest(BaseModel):
    id: str
    name: str
    version: str = "1.0.0"
    author: str = ""
    modes: list[ThemeMode] = [ThemeMode.LIGHT, ThemeMode.DARK]   # 该主题支持的模式
    variables: dict[str, dict[str, str]] = {}   # {"light": {"--paper": "..."}} 或 {"*": {...}}
    css: str | None = None            # 追加 CSS 文本
    url: str | None = None            # 或外部同源样式表相对路径
    preview: str | None = None        # 预览图 URL（/api/icon/{id} 或相对路径）
    background: str | None = None     # 可选同源背景图（baseui 0.7.0），见 §5.3

class ThemeRecord(BaseModel):
    manifest: ThemeManifest
    source: Literal["builtin", "plugin", "user_dir"]
    exists: bool
    is_active: bool

class ThemeService(Protocol):
    def register(self, manifest: ThemeManifest) -> Disposer: ...
    def list(self) -> list[ThemeRecord]: ...
    def get(self, theme_id: str) -> ThemeRecord: ...           # 未知 → UnknownEntityError
    def active(self) -> str:
        """当前主题 id；损坏或缺失时回落 'default'。T"""

    def mode(self) -> ThemeMode:
        """当前模式偏好（默认 auto）。T"""

    def set_active(self, theme_id: str, *, mode: ThemeMode | None = None) -> None:
        """持久化到 USER 层配置（`plugins.core.themes.active` / `.mode`）。L"""

    def css(self, *, mode: ThemeMode | None = None, theme_id: str | None = None) -> str:
        """渲染为 CSS 文本：`:root{...}` + 主题追加 CSS。
        mode=None 时按当前偏好；auto 由前端 prefers-color-scheme 决定，
        此时返回 `@media (prefers-color-scheme: dark){...}` 双段结构。
        manifest.background 非空时在末尾追加 `:root{--trellis-bg-image:url("…")}`（§5.3）。T"""
```

**内置主题**：`default`（必须存在，暖色纸感 + `prefers-color-scheme` 双段），可选 `yora.lastlight`。CSS 变量命名约定：`--trellis-*` 前缀（`--trellis-paper`、`--trellis-ink`、`--trellis-gold`、`--trellis-radius`…），UI 只消费这些变量。

**内置皮肤的归属（baseui 0.8.0）**：`services/themes.py` 是通用的注册表 / 渲染器，**不再内置任何调色板**。
两套内置 manifest 的数据在 `plugins/core_themes/palettes.py`（单一来源），由 `core.themes` 插件在
`apply()` 里通过 `DefaultThemeService(..., builtins=builtin_themes())` 交给注册表（这些条目的
`source="builtin"`）。不传 `builtins` 的裸实例是**空注册表**：`list() == []`、`css() == ""`——
这取代了旧版 `services/webui.py` 里那份会漂移的默认调色板副本。`DEFAULT_THEME_ID` 仍是「未知 id 回落」
的目标，但仅当该皮肤确实被注册过；没有任何皮肤时渲染空样式表而不是凭空造一个。

`background` 在 `GET /api/themes`（[http-api.md §8.1](http-api.md)）的每个主题记录里原样出现（`null` 表示
该主题没有自带背景）。主题目录（`theme.json`）与插件 `register_theme(...)` 走同一个
`ThemeManifest`，因此校验一致：违反同源/字符规则的 manifest 在登记时就报错，不会等到渲染 CSS 才炸。

---

## 7. `ctx.items` — 条目注册表（权威数据源）

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class ItemKind(str, Enum):
    URL = "url"          # target = 网址
    SCRIPT = "script"    # target = 脚本路径，args 为参数
    APP = "app"          # target = 可执行/\.app 路径
    FILE = "file"        # target = 文件/目录路径
    COMMAND = "command"  # target = 完整命令行（受 shell 语义约束，仅本地扫描产生）

class LaunchItem(BaseModel):
    id: str                        # 稳定内容哈希：sha256(kind|target|source)[:16]
    kind: ItemKind
    title: str
    subtitle: str | None = None
    target: str                    # url / path / command line
    args: list[str] = []
    cwd: str | None = None
    source: str                    # source_id（"folders" / "shortcuts" / "manual:<id>"）
    root: str | None = None        # 来源扫描根
    icon: IconRef | None = None
    tags: list[str] = []
    order: int = 0                 # 同 source 内排序提示
    mtime: float | None = None     # 用于热刷新增量
    meta: dict[str, Any] = {}      # kind 专属信息（如 {"sn": "..."}）

class ItemQuery(BaseModel):
    text: str | None = None
    kinds: list[ItemKind] = []
    sources: list[str] = []
    tags: list[str] = []
    limit: int = 200
    offset: int = 0

class ItemSnapshot(BaseModel):
    items: list[LaunchItem]
    scanned_at: str | None
    count: int
    sources: list[str]
    generation: int                # 每次 replace_source 递增

class ItemRegistry(Protocol):
    def snapshot(self) -> ItemSnapshot:
        """不可变快照（构造新对象后原子换引用）。T"""

    def search(self, query: ItemQuery) -> list[LaunchItem]: ...
    def get(self, item_id: str) -> LaunchItem | None: ...

    def replace_source(self, source_id: str, items: Sequence[LaunchItem]) -> ItemDelta:
        """整体替换某来源的条目（扫描合并的唯一入口），返回差异并 emit items/changed。L"""

    def remove_source(self, source_id: str) -> ItemDelta: ...
    def sources(self) -> list[str]: ...

class ItemDelta(BaseModel):
    added: list[str]
    removed: list[str]
    changed: list[str]
    total: int
    generation: int
```

约束：`id` 必须由 `kind|target|source` 派生（同一目标不同来源是不同条目）；`replace_source` 是**唯一**写入路径（禁止逐条 add/remove，避免中间态可见）。

---

## 8. `ctx.scanner` — 扫描与热刷新

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class ScanRoot(BaseModel):
    path: str                       # 绝对路径或 ~ 展开前原样；服务侧展开
    label: str | None = None
    kinds: list[ItemKind] = []      # 空 = 该源支持的默认集合
    depth: int = 1                  # 1 = 只看该目录；<0 = 无限
    enabled: bool = True
    follow_symlinks: bool = False
    extra: dict[str, Any] = {}      # 源私有选项

class ScanError(BaseModel):
    root: str
    message: str
    code: Literal["not_found", "permission_denied", "too_long", "invalid", "source_error"]

class ScanResult(BaseModel):
    started_at: str
    finished_at: str
    duration_ms: int
    reason: str
    roots: int
    added: int
    changed: int
    removed: int
    total: int
    errors: list[ScanError]

class ScanStatus(BaseModel):
    last: ScanResult | None
    watching: bool
    watcher: Literal["watchdog", "poll", "off"]
    pending: int

class ItemSource(Protocol):
    source_id: str                  # "folders" / "shortcuts"
    kinds: list[ItemKind]           # 该源负责的 kind

    def scan(self, roots: Sequence[ScanRoot]) -> Iterable[LaunchItem]:
        """同步扫描；由 ScannerService 在队列线程调用。单个根失败须降级并记 ScanError，
        不得抛出中断整体扫描。"""

class ScannerService(Protocol):
    def register_source(self, source: ItemSource) -> Disposer:
        """能力缝：folders / shortcuts / 第三方都从此接入。T"""

    def roots(self) -> list[ScanRoot]: ...
    def set_roots(self, roots: Sequence[ScanRoot]) -> None:
        """持久化到 USER 层 plugins.<owner>.roots，并触发一次扫描。L"""

    def scan(self, *, reason: str = "manual", roots: Sequence[ScanRoot] | None = None) -> ScanResult:
        """roots 非 None → 临时根集（不持久化，供预览）。L"""

    def status(self) -> ScanStatus: ...

    def set_watching(self, enabled: bool) -> None:
        """优先 watchdog；缺失或失败回落 2s 去抖轮询（watcher='poll'）。L"""
```

约束：
- 扫描**必须**通过 `ctx.items.replace_source(source_id, items)` 落库。
- 单个源抛异常 → 该源记 `source_error`，其它源照常；**不**清空既有条目。
- 热刷新去抖 800ms～2s（可配 `plugins.<owner>.debounce_ms`），且**不**在 `apply` 内同步扫描。

---

## 9. `ctx.icons` — 图标解析与缓存

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class IconSourceKind(str, Enum):
    URL = "url"              # 网址 → favicon
    PATH = "path"            # 本地文件 / .app / exe
    BUILTIN = "builtin"      # 内置占位或包内资源
    CACHE = "cache"          # 已在缓存中

class IconRequest(BaseModel):
    kind: IconSourceKind
    target: str                 # 网址或绝对路径
    title: str | None = None    # 用于生成字母占位

class IconRef(BaseModel):
    icon_id: str
    url: str                     # "/api/icon/{icon_id}"
    source: Literal["cache", "url", "path", "builtin", "placeholder", "letter"]
    media_type: str = "image/png"

class IconBinary(BaseModel):
    data: bytes
    media_type: str
    etag: str
    max_age: int = 604800        # 秒

class IconCacheStats(BaseModel):
    entries: int
    bytes: int
    hits: int
    misses: int
    failures: int

class IconService(Protocol):
    def resolve(self, request: IconRequest) -> IconRef:
        """解析（必要时抓取/提取）并登记缓存。失败**不抛**：返回 placeholder/letter。
        T，但抓取在队列线程完成；缓存命中原线程返回。"""

    def get(self, icon_id: str) -> IconBinary | None:
        """读缓存；未知 → None（HTTP 404 + 占位）。T"""

    def prefetch(self, requests: Sequence[IconRequest]) -> None:
        """批量预取，去重、限并发 4、单请求超时 5s。L"""

    def default_ref(self) -> IconRef: ...
    def clear(self) -> None: ...
    def stats(self) -> IconCacheStats: ...
```

规则：
- `icon_id = sha256(f"{source}:{normalized_target}")[:16]`，缓存文件 `<cache_dir>/icons/<icon_id>.png`，索引 `<cache_dir>/icons/index.json`。
- 网址 favicon：`httpx` 取 `https://<host>/favicon.ico`，失败再试 `<origin>/favicon.png`；**只允许 http/https**，禁止跟随到内网地址（SSRF 防护：解析域名为 IP 后拒绝取值落在 RFC1918/loopback/link-local 的地址）。单文件上限 256 KB，超限丢弃。
- 本地：Windows `ExtractIconExW`（`.exe/.lnk/.dll`）或 `SHGetFileInfoW`；macOS `.app` 读 `.icns`，其它 `sips`。归一化为最大边 256 的 PNG（有 `Pillow` 用 Pillow，否则内置最小 PNG 编码器只处理 32×32/256×256 原图）。
- 全失败 → `letter` 占位（首字符 + 由 `title` 哈希决定的稳定色相），**不抛异常**。

---

## 10. `ctx.browsers` — 浏览器探测与选择

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class BrowserFamily(str, Enum):
    CHROMIUM = "chromium"
    FIREFOX = "firefox"
    SAFARI = "safari"
    OTHER = "other"

class BrowserInfo(BaseModel):
    id: str                      # "edge" / "chrome" / "safari" / "custom:<hash8>"
    name: str
    family: BrowserFamily
    executable: str
    version: str | None = None
    is_default: bool = False      # 系统默认
    is_custom: bool = False       # 用户添加的便携版
    profile_dir: str | None = None

class BrowserService(Protocol):
    def list(self, *, refresh: bool = False) -> list[BrowserInfo]:
        """本机已安装（含自定义）。refresh=True 重扫磁盘。T（结果缓存 10 分钟）"""

    def system_default(self) -> BrowserInfo | None: ...
    def launcher_default(self) -> str:
        """启动器专属默认：浏览器 id 或 "system"。T"""

    def set_launcher_default(self, browser_id: str) -> None:
        """持久化到 USER 层；"system" 表示跟随系统。L"""

    def add_custom(self, executable: str, *, name: str | None = None) -> BrowserInfo:
        """添加便携版 Chrome/Chromium 等；重复路径返回既有记录。L"""

    def remove_custom(self, browser_id: str) -> None: ...

    def resolve_target(self) -> BrowserInfo | None:
        """启动器默认（非 system）→ 该浏览器；否则系统默认。T"""
```

探测来源：
- Windows：注册表 `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{msedge,chrome,firefox}.exe` + `SOFTWARE\Clients\StartMenuInternet` 子键；系统默认读 `HKCU\...\UrlAssociations\http\UserChoice\ProgId`。
- macOS：`/Applications` 与 `~/Applications` 扫描 `*.app`（`Contents/MacOS/*`），系统默认读 `LSCopyDefaultHandlerForURLScheme` 或 `defaults read com.apple.LaunchServices` 的 `https` 处理程序。
- 任何探测异常 → 记录诊断，返回已收集到的部分结果，**不抛**。

---

## 11. `ctx.opener` — 统一启动执行器

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class OpenRequest(BaseModel):
    kind: ItemKind
    target: str
    args: list[str] = []
    cwd: str | None = None
    item_id: str | None = None
    new_window: bool = False
    source: str | None = None

class OpenResult(BaseModel):
    ok: bool
    kind: ItemKind
    launched: str                 # 实际被执行的目标（浏览器路径 / 程序 / URL）
    browser_id: str | None = None
    pid: int | None = None
    error: str | None = None

class OpenerService(Protocol):
    def open(self, request: OpenRequest) -> OpenResult:
        """经 waterfall('open/request') 预处理后执行。失败返回 ok=False，不抛。L"""

    def open_item(self, item_id: str) -> OpenResult:
        """从 ctx.items 取条目后 open；未知 id → UnknownEntityError。T"""
```

执行规则：
- `kind=url`：目标浏览器 = `ctx.browsers.resolve_target()`；`new_window` 为真则追加该浏览器的新窗口参数（Chromium `--new-window`），否则直接以 URL 为参数启动。**不**用 `webbrowser` 模块（无法保证浏览器选择）。
- `kind=script`：按后缀分派（`.py` → `sys.executable`；`.ps1` → `powershell -File`；`.cmd/.bat` → `cmd /c`；`.sh` → `/bin/sh`；其余按 `app` 处理）。
- `kind=app` / `file`：Windows `os.startfile`（macOS `open -a` 或 `open`）。
- `kind=command`：**仅**允许来自本地扫描的条目；参数以列表形式传入，不经 shell（禁止 `shell=True`）。
- 所有启动均为 `subprocess.Popen`（列表参数、`close_fds=True`、不继承 stdout），记录 `pid`。
- 目标不存在 → `ok=False, error="target_missing"`（HTTP 404）。

---

## 12. `ctx.tools.search` — 搜索引擎与深链

> ⚠️ 底座不提供此服务（属整合包），本节仅作重做参考，见文首说明。

```python
class SearchKind(str, Enum):
    WEB = "web"            # 外网搜索引擎，模板含 {q}
    INTERNAL = "internal"  # 内网深链模板，含若干 {param}

class SearchParam(BaseModel):
    key: str                        # 模板占位名，如 "sn"
    label: str                      # 前端弹窗字段标题
    placeholder: str | None = None
    required: bool = True
    default: str | None = None
    pattern: str | None = None      # 正则（前端 + 后端双向校验）
    secret: bool = False            # 前端用 password 输入
    multiline: bool = False

class SearchEngine(BaseModel):
    id: str
    name: str
    kind: SearchKind
    template: str                   # "https://www.bing.com/search?q={q}"
    params: list[SearchParam] = []  # INTERNAL 必填非空；WEB 通常为空
    keywords: list[str] = []        # 触发前缀，如 ["bing", "b"]
    icon: IconRef | None = None
    order: int = 0
    enabled: bool = True
    origin: Literal["builtin", "user"] = "builtin"
    description: str = ""

class SearchEngineInput(BaseModel):
    """POST /api/search/engines 的请求体；id 存在即 upsert。"""
    id: str | None = None
    name: str
    kind: SearchKind
    template: str
    params: list[SearchParam] = []
    keywords: list[str] = []
    order: int = 0
    enabled: bool = True
    description: str = ""

class SearchService(Protocol):
    def engines(self, *, kind: SearchKind | None = None, include_disabled: bool = False) -> list[SearchEngine]:
        """按 (order, name) 排序。T"""

    def get(self, engine_id: str) -> SearchEngine: ...              # 未知 → UnknownEntityError

    def upsert(self, engine: SearchEngineInput) -> SearchEngine:
        """新增或整段替换；用户引擎落 USER 层配置，内置引擎不可删只能禁用。L"""

    def remove(self, engine_id: str) -> None:
        """仅允许删除 origin=user。内置 → InvalidRequestError。L"""

    def build(self, engine_id: str, values: Mapping[str, str]) -> str:
        """模板替换为最终 URL。T

        规则：
        1. 占位语法 {name}；WEB 引擎必须有 {q}，取 values["q"]。
        2. 值统一 urllib.parse.quote(value, safe="") 后替换（防止注入）。
        3. 缺必填参数 → MissingParamError(details={'param': key})。
        4. pattern 不匹配 → InvalidRequestError。
        5. 模板中出现未声明的占位符 → InvalidRequestError。
        6. 结果 URL 必须 http/https，否则 InvalidRequestError。
        """

    def launch(self, engine_id: str, values: Mapping[str, str]) -> OpenResult:
        """build() 后交给 ctx.opener.open(kind=url)。L"""
```

**内置引擎**（M0）：`bing`、`google`、`baidu`、`duckduckgo`（WEB）；内置深链示例（INTERNAL，默认禁用，需用户填 host）：
`{"id":"intranet.sn","name":"内网 SN 查单","template":"http://{host}/ssss?sn={sn}","params":[{"key":"host","label":"内网域名"},{"key":"sn","label":"SN"}]}`。

---

## 13. `ctx.paths` — 路径打开与定位

> 内核保留键（0.7.0 引入）。打开目录/文件属于底座**稳定能力**：任何 UI 都需要"打开文件夹"按钮，
> 任何整合包都需要在资源管理器里定位一个启动项。因此它由内核装配（`owner="kernel"`），不由插件提供。

```python
class PathKey(str, Enum):
    HOME_DIR = "home_dir"
    DATA_DIR = "data_dir"
    PLUGINS_DIR = "plugins_dir"
    PLUGIN_DATA_DIR = "plugin_data_dir"
    CONFIG_FILE = "config_file"          # USER 层 launcher.local.yml
    LOG_FILE = "log_file"                # <home>/logs/launcher.log

class OpenAction(str, Enum):
    OPEN = "open"                        # 用系统默认程序打开
    REVEAL = "reveal"                    # 在所属文件夹中定位（Windows 会选中该项）

@runtime_checkable
class PathsService(Protocol):
    def resolve(self, key: PathKey | str) -> Path:
        """枚举键 → 绝对路径；未知键 → InvalidRequestError。T"""

    def open_path(self, path: str | os.PathLike[str]) -> None:
        """用系统默认程序打开任意路径（目录或文件）。T"""

    def reveal_path(self, path: str | os.PathLike[str]) -> None:
        """在所属文件夹中定位任意路径。T"""
```

语义：

- **Python 层不设限**：`open_path` / `reveal_path` 接受任意路径；插件已经知道具体目标时直接用，
  不必绕枚举（整合包的 opener 就是这样消费它的）。
- **HTTP 层只接受枚举**：`POST /api/shell/open`（[http-api.md §9.3](http-api.md)）的 `key` 只能是
  `PathKey` 之一；浏览器无法通过该端点打开任意本地文件。
- `home_dir` 与 `data_dir` 同值（Home 即数据目录）；`plugins_dir` = `<home>/plugins`，
  `plugin_data_dir` = `<home>/plugin-data`（其下才是逐插件目录）。
- 目标不存在 → `OpenFailedError`（`details.code="target_missing"`，HTTP 404 `target_missing`）。
- 无桌面会话（无 `xdg-open`、服务化 Windows、无文件管理器）→ `CapabilityUnavailableError`
  （HTTP 500 `capability_unavailable`）；**不向调用方抛裸 `OSError`**，UI 只需展示错误提示。
- 平台分派：Windows `os.startfile` / `explorer.exe /select, <path>`；macOS `open` / `open -R`；
  Linux `xdg-open`（没有可移植的"定位到某一项"，退化为打开所属文件夹）。
- 线程安全：**T**（无状态，HTTP 请求线程可并发调用）。
- 实现：`services/paths.py::DefaultPathsService`，由 `app.Launcher.start()` 在加载插件前装配。

---

## 14. 索引

### 14.1 键 → 协议 → 拥有者

> ⚠️ 下表中 `items` / `scanner` / `icons` / `browsers` / `opener` / `tools.search` 六行
> **底座不提供**（见文首说明）；它们的“默认拥有者”是整合包的插件 id，底座里不存在这些插件。
> 底座实际装配的只有前四行（内核保留）与 `webui` / `themes` 两行。

| 键 | 协议 | 默认拥有者 | 内核保留 |
|---|---|---|---|
| `config` | `ConfigService` | kernel | ✅ |
| `plugins` | `PluginManager` | kernel | ✅ |
| `http` | `HttpHost` | kernel | ✅ |
| `paths` | `PathsService` | kernel | ✅ |
| `webui` | `WebUIHost` | `baseui` | ❌ |
| `themes` | `ThemeService` | `core.themes` | ❌ |
| `items` | `ItemRegistry` | `core.items` | ❌ |
| `scanner` | `ScannerService` | `core.scanner` | ❌ |
| `icons` | `IconService` | `core.icons` | ❌ |
| `browsers` | `BrowserService` | `core.browsers` | ❌ |
| `opener` | `OpenerService` | `core.opener` | ❌ |
| `tools.search` | `SearchService` | `core.search` | ❌ |

### 14.2 依赖关系（`inject` 建议）

> ⚠️ 底座实际装配的只有 `baseui` / `core.themes` / `tray` / `shell` 四个插件，
> 其中 `baseui` 的 `inject` 是 `("http", "themes")`（见 `plugins/baseui/__init__.py`）。
> 下面代码块里其余各行属于整合包，底座里没有这些插件。

```text
baseui      → webui;       inject: http, themes
core.themes → themes;      inject: (none)
tray        → (none);      inject: (none)          # 可选
shell       → (none);      inject: http            # 可选
# 内核保留键 config / plugins / http / paths 恒可用，不需要 inject

# —— 以下属整合包，底座不提供（见文首说明）——
core.items   → items
core.scanner → scanner;    inject: items
core.icons   → icons
core.browsers→ browsers
core.opener  → opener;     inject: browsers, items
core.search  → tools.search; inject: opener, icons
folders      → (source);   inject: scanner
shortcuts    → (source);   inject: scanner
```

### 14.3 事件（payload 类型）

| 事件 | 模式 | Payload |
|---|---|---|
| `app/ready` | emit | `{port:int, version:str}` |
| `app/stopping` | emit | `{}` |
| `app/stop/request` | emit | `{reason:str}` |
| `app/main_loop` | **bail** | `(app) -> bool | None`（首个非 `None` 接管主线程） |
| `plugin/state` | emit* | `{plugin_id, state, error?}` |
| `service/elect` | emit* | `ServiceRecord` |
| `items/changed` | emit | `ItemDelta` |
| `config/changed` | emit* | `{plugin_id, layer, restart_required}` |
| `theme/changed` | emit | `{theme_id, mode}` |
| `scan/started` | emit | `{reason}` |
| `scan/finished` | emit | `ScanResult` |
| `open/request` | **waterfall** | `(OpenRequest, next) -> OpenResult` |
| `icon/before_fetch` | bail | `(IconRequest) -> bytes | None`（外部提供图标字节） |

`emit*` = T1b 控制事件：提交后按 owner 执行道异步投递（同一订阅者 FIFO），可能因有界邮箱溢出丢弃最旧通知；其余 `emit` 保持同步。控制事件不能替代状态查询；`config/changed` 只在配置与运行结果最终确定后发出。`plugin/state` 的 `state` 取全部公开 `PluginState` 值，包括 `applying` / `reloading`。
