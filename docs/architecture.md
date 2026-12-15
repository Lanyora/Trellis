# 架构契约

> 本文件是实现前的**唯一架构依据**。任何实现与本文冲突，以实现为准之前必须先改本文。
> 相关文档：[plugin-api.md](plugin-api.md)（插件规范 / 覆盖机制）、[ctx-contracts.md](ctx-contracts.md)（服务签名）、[http-api.md](http-api.md)（路由契约）。

## 1. 目标与非目标

**目标**：Windows + macOS 单二进制可分发的启动器 / 启动页。启动即用（毫秒级 HTTP 就绪），本地目录/快捷方式/网址/脚本聚合为可搜索网格，支持主题、浏览器选择、图标缓存、托盘、可选原生窗口，并通过插件架构允许第三方整体替换 UI。

**非目标**：不做通用文件管理器、不做进程守护、不内嵌 Node/webpack/前端构建链、不引入 `asyncio` 事件循环、不做多用户/远程访问（仅回环）。

**不可协商的不变量**（违反即视为架构腐化）：

| # | 不变量 |
|---|---|
| I1 | 内核不含任何业务逻辑。扫描、图标、托盘、UI 全部是插件。 |
| I2 | 插件之间**只通过 `ctx` 服务键**耦合，禁止 `import` 另一个插件的实现模块。 |
| I3 | 任何注册都返回 `Disposer`；卸载时逆序回卷，必须验证"dispose 后消失"。 |
| I4 | 配置**整段替换，不深合并**（见 §7）。 |
| I5 | 所有对外字符串（HTTP、日志、配置）统一 UTF-8；路径只用 `pathlib`/`os.path` API 处理。 |
| I6 | 运行时无线程外的裸回调：插件不得留下未注册清理的线程/定时器/句柄。 |

## 2. 分层总览

```
┌──────────────────────────────────────────────────────────────────────┐
│ L5 可选桌面壳    shell 插件（pywebview：Win=WebView2 / macOS=WKWebView）│
├──────────────────────────────────────────────────────────────────────┤
│ L4 宿主          HTTP 服务（ThreadingHTTPServer + Router）  ·  tray 插件 │
├──────────────────────────────────────────────────────────────────────┤
│ L3 UI 层         baseui 插件 → ctx.webui（priority 0，可被整体覆盖）     │
│                  widgets / settings panels / themes 资源                │
├──────────────────────────────────────────────────────────────────────┤
│ L2 能力插件层    folders · shortcuts · tray · 第三方插件                │
├──────────────────────────────────────────────────────────────────────┤
│ L1 核心插件服务  items · scanner · icons · browsers · opener ·          │
│                  tools.search · themes · baseui                         │
├──────────────────────────────────────────────────────────────────────┤
│ L0 微内核        Context · EffectStack · Events · Jobs · Loader · Errors│
│                  （内核保留服务：config / plugins / http / paths）       │
└──────────────────────────────────────────────────────────────────────┘
```

依赖方向严格向下：L3/L2 可调用 L1 服务，L1 只能用 L0 与内核保留服务。**L1 不得 import L2/L3**。

### 2.1 插件 SDK 与测试工具

- `src/trellis/sdk/`：面向插件作者的**纯重导出面**，不复制实现；内核/服务内部模块和 `Default*`
  实现类不在此导出（契约见 [plugin-sdk.md](plugin-sdk.md)）。
- `src/trellis/testing/`：运行期契约测试工具（`PluginHarness`、`HttpClient`、`HttpResult`），
  不依赖 pytest；内部 `_kernel` 复用真实 Context/Config/Loader/Manager 的装配逻辑，
  `tests/support.py::make_kernel` 只是它的薄包装。
- `examples/plugins/fetch/` 与 `templates/plugin/`：可加载示例与可复制骨架，插件代码只依赖
  `trellis.sdk`/标准库；教程见 [plugin-tutorial.md](plugin-tutorial.md)。

## 3. 微内核

`src/trellis/kernel/` 提供微内核实现，公开签名必须与 [ctx-contracts.md §1](ctx-contracts.md) 一致。
T1b 起除原有 Context/Effect/Events/Loader/PluginMeta 外，还包含不可变 `Publication`、每插件 `PluginLane`
与传给 `apply()` 的 `PluginContext` 支撑模块。

### 3.1 Context —— 服务仓库

- 服务以**点号键**登记：`webui`、`tools.search`、`themes`。
- 键命名：`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$`。`ctx.<key>` 只是访问器写法，注册表内部存裸键。
- `ctx.get(key)` 未就绪返回 `None`；`ctx.require(key)` 未就绪抛 `ServiceUnavailableError`，并做 `isinstance` 契约校验，不匹配抛 `ServiceMismatchError`。
- Context 同时是事件总线（`on` / `off` / `emit` / `waterfall` / `serial` / `bail` / `parallel`）与 effect 作用域（`effect(setup)`）。
- **T1b 控制面**：`Context` 持有唯一的非重入短锁 `ControlLock` 与当前不可变 `Publication`（Loader 公共状态 +
  服务 provider/选举结果）；读取先取一份快照，不再一次 API 拼多个时刻的字段。`PluginContext` 显式携带
  plugin id 与激活代次：读可来自任意线程，`provide/on/off/effect/adopt` 只能在该插件执行道的当前代次调用。

**服务选举（exclusive 语义）**：一个键同时只解析到一个服务实例。

1. 候选集 = 所有已登记且状态不为 `disabled` / `failed` 的提供者。
2. 排序键：`(priority DESC, load_order ASC)` → 首位胜出。
3. 平局（priority 相同）→ **先加载者胜**，并对后来的提供者记录 `ambiguous_priority` 警告诊断。**不要依赖平局**：需要覆盖就显式声明更大的 `priority`。
4. 落败者**仍然保持挂载**（`apply()` 已执行、disposer 保留），状态为 `overridden`，仅不可解析。
5. 任何变更（启用/禁用/新增/移除）后**重新选举**，不重新挂载——因此禁用胜出者可瞬时回退到次位，无需重启。
6. 覆盖链永久可查：`ctx.plugins.override_chain(key)`。

**内核保留键**：`config`、`plugins`、`http`、`paths`。由 app 引导装配，`owner="kernel"`、`priority=KERNEL_PRIORITY`。插件尝试提供保留键 → `ReservedServiceError`（不是"被覆盖"）。`paths` 是 0.7.0 起收编的"打开/定位本地路径"能力：Python 层对任意路径开放，HTTP 层（`POST /api/shell/open`）只接受枚举键。

### 3.2 EffectStack —— 可逆注册

`Disposer = Callable[[], None]`。`EffectStack.add(d)` 后 `dispose()` 按 LIFO 回卷，满足：

- **幂等**：重复 `dispose()` 无副作用。
- **错误隔离**：某个 disposer 抛异常不影响后续 disposer，全部错误聚合为 `DisposeReport` 并记录日志。
- **关闭态拒绝**：`dispose()` 之后的 `add()` 抛 `EffectClosedError`（防止卸载过程中泄漏注册）。

### 3.3 Events —— 五种派发模式

| 模式 | 是否等待 | 顺序 | 返回值 | 用途 |
|---|---|---|---|---|
| `emit` | 否 | 注册序 | 无 | 通知（`items/changed`） |
| `waterfall` | 否 | 注册序，收 `next` | 有 | **运行时覆盖点**：不调 `next()` 即短路接管 |
| `serial` | 是 | 注册序 | 有 | 关停、落盘等需要定序的串行工作 |
| `bail` | 否 | 注册序，首个非 `None` 即停 | 有 | 策略裁决（如"谁来处理这个 URL"） |
| `parallel` | 是 | 并发 | 无 | 预取（图标批量抓取） |

`waterfall` 监听器签名为 `(value, next) -> value`；`prepend=True` 可插入队首。派发模式是事件的公开契约，写进 §13 的事件表。

### 3.4 Loader —— 发现与生命周期

条目模型（与 DSH 对齐，减少认知成本）：

```python
@dataclass(frozen=True, slots=True)
class PluginEntry:
    id: str                 # "core.items" / "baseui" / "acme.darkui"
    module: str             # import 路径或文件路径
    config: dict[str, Any]  # 整段替换后的配置
    group: str | None       # 预留：分组禁用
    disabled: bool          # 显式禁用
    source: Literal["builtin", "entry_point", "directory", "insert"]
```

Loader 负责：发现 → 读取 `PluginMeta` → 平台/版本门控 → 依 `inject` 拓扑排序 → 调 `apply` → 记录状态。对外只暴露 `ctx.plugins` 的只读投影与 Operation 接口（[plugin-api.md §9](plugin-api.md)）。写操作执行期间，公开状态真实显示 `applying` / `reloading`，不再把瞬态折叠为 `active`；执行结束或失败后回到实际最终状态（`plugin-api.md §5`）。

### 3.5 Errors —— 异常分类

```
TrellisError
├─ ConfigError(ConfigInvalidError, ConfigVersionError)
├─ PluginError(PluginMetaError, PluginImportError, PluginApplyError,
│              IncompatibleError, PluginRequiredError, ServiceMismatchError,
│              ReservedServiceError, ActivationScopeError, ActivationClosedError)
├─ ServiceUnavailableError / CapabilityUnavailableError
└─ HttpError（映射到 HTTP 状态码，见 http-api.md §2）
```

## 4. 借鉴 DSH 的原则（落地对照）

| DSH 原则 | 本项目落地 | 违规判定 |
|---|---|---|
| 无特权内核 | 内核只保留微内核基础设施（Context/Effect/Events/Lanes/Jobs/Loader 等），不含业务服务；L1 服务实现全部在 `services/`，并以插件壳挂载 | 内核里出现 `open()` 扫目录、`subprocess` 拉起 |
| Service Key 寻址 + `inject` | 插件声明 `inject=("items","scanner")`，由 Loader 拓扑排序；未满足 → `waiting` | 插件 `from trellis.services.icons import ...` |
| 注册即可逆副作用 | `ctx.effect()` / 服务 `register_*` 返回 `Disposer` | 注册后无 disposer；测试未验证卸载 |
| 分层 + Patch 整段替换 | `defaults → profile → user → cli`，按插件 id 整段替换 | 出现递归 dict 合并 |
| 能力缝 Provider 模式 | `icons`/`browsers`/`opener`/`scanner` 都是"定义 + 默认实现 + 消费者"三段；`scanner.register_source()` 允许 `shortcuts` 挂载源 | `scanner` 内部硬编码 `.lnk` 解析 |
| 启动失败矩阵 | 见 §10：required 停启动，optional 告警继续 | 某个第三方插件异常导致白屏 |
| 只读 inventory | `GET /api/plugins` 是快照投影，不缓存第二份真相 | 维护一份与 Loader 平行的状态表 |
| 配置 Contract = Schema | 每插件 `Config` 必为 pydantic 模型，可导出 JSON Schema | `apply` 里手工 `config.get("x", 0)` 校验 |
| 独占 provider 建议 | UI 覆盖必须显式 `priority`；平局告警而非静默 | 两个 UI 插件都 priority=0 且互相不知情 |
| 有界单队列 + 每插件执行道 | `reload_queue` 只承载短小内核任务；插件生命周期/控制事件按其 owner 走每插件 `PluginLane`（同插件串行、不同插件并行） | 用一把全局锁包住所有插件的 `apply()`；固定大小全局工作池被卡死插件耗尽 |
| 受管后台工作 | 插件后台任务走 `ctx.jobs` 的每插件有界工作池；取消/超时协作式；激活卸载自动取消 | 在 `apply()` 里做长耗时网络；用裸线程承载后台工作且不登记清理 |

## 5. 服务清单与默认拥有者

键的完整签名在 [ctx-contracts.md](ctx-contracts.md)。此处只定归属与保留关系。

> ⚠️ 下表中 `items` / `scanner` / `icons` / `browsers` / `opener` / `tools.search` 六行
> **底座不提供**——它们属于整合包，底座里既没有这些服务实现，也没有 `core.*` 插件。
> 底座实际装配的是四个内核保留键 + `themes`（`core.themes`）+ `webui`（`baseui`）。

| 键 | 类型 | 拥有者（默认插件） | priority | 可覆盖 |
|---|---|---|---|---|
| `config` | 内核保留 | kernel | `KERNEL_PRIORITY` | ❌ |
| `plugins` | 内核保留 | kernel | `KERNEL_PRIORITY` | ❌ |
| `http` | 内核保留 | kernel | `KERNEL_PRIORITY` | ❌ |
| `paths` | 内核保留（打开/定位路径） | kernel | `KERNEL_PRIORITY` | ❌ |
| `items` | 独占 | `core.items` | 0 | ✅ |
| `scanner` | 独占 + 源注册 | `core.scanner` | 0 | ✅ |
| `icons` | 独占 | `core.icons` | 0 | ✅ |
| `browsers` | 独占 | `core.browsers` | 0 | ✅ |
| `opener` | 独占 | `core.opener` | 0 | ✅ |
| `tools.search` | 独占（点号键示范） | `core.search` | 0 | ✅ |
| `themes` | 独占 + 主题注册 | `core.themes` | 0 | ✅ |
| `webui` | 独占 | `baseui` | 0 | ✅（主要覆盖点） |

**priority 约定**：内核 `1_000_000`；内置 `0`；第三方扩展 `100–999`；整体替换 UI/主题等产品级覆盖 `1000+`。合法范围 `-10_000..999_999`。

**底座内置插件 id**：`baseui` `core.themes` `tray` `shell`（后两个可选）。
`core.items` `core.scanner` `core.icons` `core.browsers` `core.opener` `core.search` `folders` `shortcuts`
属于整合包，底座不发布它们。
核心服务实现放 `services/`，插件壳放 `plugins/<id>/`（**标准包**：`__init__.py` + 资源/数据模块，
baseui 0.8.0 起），只做 `ctx.provide` + 委派，不含业务逻辑。服务实现默认「一个 `ctx` 键一个模块」；
`http` / `webui` 因为各自承担多条关注点改为**包**（`services/http/`、`services/webui/`），对内核与插件
仍只暴露模块级同名符号——`from trellis.services.http import json_response` 这类写法不变。内置的四个包是 `plugins/baseui/`、
`plugins/core_themes/`（含 `palettes.py` 调色板数据）、`plugins/shell/`、`plugins/tray/`；
目录插件（`<home>/plugins`）同样接受 `.py` 文件与标准包目录两种形态。

## 6. UI 与客户端

- 默认 UI 静态资源：`src/trellis/plugins/baseui/web/`，属于 `baseui` 插件包，纯 HTML/CSS/ES Module，**免构建**，随 wheel 分发。`baseui` 解析自己的包资源并显式传给 `DefaultWebUIHost(web_root=...)`；内核不保留默认 UI 资源的隐式兜底。
- `baseui` 插件在 `apply()` 里：`ctx.require("http").mount(router)` + `ctx.provide("webui", host, priority=0)`。
- 前端扩展（视图 / 设置分区 / chrome / 资源根 / 能力位 / 品牌）由插件在 `apply()` 内通过
  `ctx.webui.register_*()` 登记，随 bootstrap 的 `contributions` / `settings_sections` / `chrome` /
  `branding` 下发（`docs/ctx-contracts.md` §5.2）。`baseui` 0.7.0 起内置「系统」视图与默认品牌也走
  这条路径，壳不再内置视图列表（`contrib/builtin.js` 已删除）；`plugins.baseui.show_system` 与
  `plugins.baseui.brand` 分别是它们的入口。系统视图读取 `GET /api/health`、`/api/plugins`、
  `/api/jobs`（T2 后台任务快照）等只读接口。
- `WebUIHost` 必须实现核心三件事：`mount(router)`、`index_html()`、`static(path)`；`capabilities` 声明是否支持扩展能力。
- **局部扩展**（不覆盖 UI 也能扩展）：`register_widget(Widget)` 工作站卡片/小组件槽位、`register_setting_panel(SettingPanel)` 设置面板。第三方 UI 若声明不支持的 capability，调用方需捕获 `CapabilityUnavailableError` 并降级。
- **整体覆盖**：另一个插件以 `priority > 0` 提供 `webui` → 胜出者接管全部路由；`baseui` 变为 `overridden`，其 widget/panel 注册不再可达。这是**有意为之**的替换语义，前端契约以 [http-api.md](http-api.md) 为准，覆盖者必须实现同一套路由（或至少实现 `/`、`/api/items`、`/api/open`、`/api/icon/{id}`、`/api/health`）。
- **T1b 事件过渡**：`service/elect` 等控制事件改为投递到监听者所有者的执行道，`baseui` 的异步监听可能晚于新 UI 的 `apply()`。为保持运行期替换 UI 不撞路由，`webui` 服务的新胜出者在提交后会等待旧胜出者执行道处理完当前事件（上限 5 秒）；这是兼容桥，T1c 改为提交时贡献表后应移除。
- **搜索框边界**（baseui 0.8.1）：`plugins/baseui/web/index.html` 保留 `#search-form` / 引擎切换 / 侧栏搜索入口 DOM，作为整合包 `chrome: search` 的挂载容器；底座不提供 `tools.search`，`DefaultWebUIHost` 按 `_CAPABILITY_SERVICES` 从 bootstrap 的 `capabilities` 中剔除 `search`，壳据此隐藏搜索表单、快捷键提示与侧栏入口。只有整合包提供 `tools.search` 服务并注册 search chrome 模块后，搜索 UI 才可见并具备行为；底座不做纯网页搜索降级。
- 主题：`ctx.themes` 管 CSS 变量与当前主题，UI 只消费 `GET /api/theme.css`，不硬编码调色板。
  该路由由 `core.themes` 插件挂载（baseui 0.8.0）；调色板数据只有一份
  （`plugins/core_themes/palettes.py`），`services/webui/`（包）里不再保留 fallback 副本。baseui 也不再
  有自己的 `theme`/`mode` 配置：bootstrap 顶层 `theme`/`mode` 每次请求读 `ctx.themes`（旧键兼容但忽略）。
- **背景层与内容置顶层**（baseui 0.7.0）：壳里 `.bg-layer` 是固定定位、`z-index:0`、`aria-hidden`
  的绘制层，只消费 `<html>` 上的 `--trellis-bg-image/-opacity/-blur/-position`；内容层 `#app` 在
  `z-index:1`。外壳表面（侧栏 / 内容区 / 顶部栏）用半透明底色透出背景，**对话框与弹层保持不透明**
  （可读性优先）。没有 `--trellis-bg-image` 时该层不绘制任何东西，视觉与 0.6.0 完全一致。
  背景有两个来源（用户导入 > 主题自带），存储 / 校验 / 路由契约见 `ctx-contracts.md` §5.3 与
  `http-api.md` §8.5。
- 用户导入的背景图落在 `<home>/plugin-data/baseui/backgrounds/`（内容寻址、启动 prune），由 `baseui`
  自己的三条路由提供，随它赢得 `webui` 选举挂载、失位释放——第三方 UI 覆盖时不会继承这层存储接口。
- **视图级配色**（baseui 0.8.0）：视图贡献可带 `theme` / `palette` / `scope`（`ctx-contracts.md` §5.2.1）。
  壳把解析出的 token 写进按作用域分的 `<style>` 槽——`scope:"main"`（默认）落到 `#shell-main`，
  `scope:"page"` 落到 `:root`；没有配色的视图清空槽位回到页面主题。`.shell` 列本身保持透明、
  内容面画在 `#shell-main` 上，`base.css` 在 `#shell-main` 上重新派生 `--nx-content-bg` /
  `--nx-hairline` / `--nx-tint*`，这样视图配色只换 token 就能改变内容区表面，而侧栏与内容标题栏
  继续用页面级主题。主题 CSS 每个 `(theme, mode)` 只取一次，切主题时用 `If-None-Match` 重验（304），
  切换视图从不重载 `<link id="theme-stylesheet">`。

## 7. 配置分层与 Patch 语义

配置文件（YAML，UTF-8，`newline="\n"`）：

| 层 | 位置 | 谁写 | 优先级 |
|---|---|---|---|
| `defaults` | `data/launcher.default.yml` + 各插件 `Config` 字段默认值 | 打包内置 | 最低 |
| `profile` | `<home>/launcher.yml` | 用户手工 / 首次运行生成 | 中 |
| `user` | `<home>/launcher.local.yml` | UI 与 HTTP API 写入 | 高 |
| `cli` | `--set a.b=c`、`--port`、`--home`、`--portable` | 进程启动参数 | 最高 |

文档顶层结构：

```yaml
schema_version: 1
server:
  host: 127.0.0.1
  port: 47600
  port_scan_limit: 100
  token: null
data:
  home: null         # null = ~/.yora/trellis（--home / YORA_HOME 优先）
  dir: null          # home 的向后兼容别名（老配置照旧生效）
  portable: null     # null = 自动检测（exe 同目录 portable.flag）
logging:
  level: info
disabled: []         # 禁用插件 id 列表
insert: []           # 额外插件条目 [{id, module, config}]
plugins:             # 每个插件 id → 该插件的**完整**配置对象
  baseui:
    theme: yora.lastlight
  folders:
    roots: []
```

**Patch 规则（必须逐字实现）**：

1. 后层对 `plugins.<id>` 的处理是**整段替换**：一旦后层出现该键，前层的整个对象作废。要保留的字段必须重述。
2. 后层未出现的键保持前层值；标量用后层覆盖。
3. `disabled`：后层**并集**累加（禁用是安全方向，不做覆盖）。
4. `insert`：后层**追加**，同 id 后者替换前者。
5. `server.port`、`data.home` / `data.dir`、`logging.level` 属顶层字段，按标量覆盖。
6. 任何一层解析失败 → `ConfigInvalidError`，启动中止并打印来源文件与 JSON Pointer。

读取与写入必须原子：临时文件 + `os.replace`；写入前 `pydantic` 校验（`extra="forbid"`）；`schema_version` 不匹配 → `ConfigVersionError`（不做隐式迁移，M0 只支持 1）。

## 8. 启动序列

1. `sys.stdout/stderr.reconfigure(encoding="utf-8", errors="replace")`（CJK 标题在 GBK 控制台不再崩）。
2. 解析 argv；`--help` / `--version` / `--dump-config` / `--dump-config-schema` 提前返回。
3. 解析 Home 目录（§11.1）与便携模式。
4. 载入四层配置并校验；合并为 `EffectiveConfig`。
5. 获取单实例锁（§11.3）。**已被占用** → 读 `runtime/instance.json` 的端口，`webbrowser.open(url)`，退出码 0（不启动第二个服务）。
6. `Context()`；装配内核保留服务 `config`、`plugins`、`http`。
7. 发现插件条目（builtin → entry points → `<home>/plugins`（单文件 + 标准目录）→ `insert`）；平台/版本门控；`disabled` 过滤。
8. 按 `inject` 拓扑排序并逐个 `apply`（每个 `apply` 在所属插件的执行道上运行，启动阶段仍按拓扑顺序等待完成；未满足依赖 → `waiting`；异常 → `failed`，见 §10）。
9. 绑定 HTTP 端口（§11.4），写 `runtime/port.txt` 与 `runtime/instance.json`。
10. 若 `tray` 插件 active → 托盘在 `apply` 内自启；若 `shell` 插件 active → 它用 `app/main_loop`（bail）在**主线程**接管原生窗口循环；否则合成根在 `wait()` 里 `webbrowser.open`（窗口接管成功则跳过浏览器标签）。
11. `emit("app/ready")`，进入阻塞等待（主线程 `join` 工作线程；收到关停信号则走 §9）。

> 实现注记：`DefaultHttpHost` 在构造时即完成端口绑定与路由表初始化，因此第 6 步装配 `http` 时就已监听（`baseui` 的 `inject=("http",)` 依赖这一点）；第 9 步的**落盘**（`port.txt` / `instance.json`）在全部插件激活之后执行，避免失败启动留下"半活"的实例记录。
> 工作台控制面也在第 6 步装配：`<home>/workbench-state.yml` 的 priority override 在发现/`apply_all`
> 之前载入 `Context`（影响首次选举与启动 `apply_all` 的 Loader 排序；运行时 enable/reload 不重排
> `load_order`），`/api/workbenches*` 作为 kernel 管理路由挂载；
> 详见 [workbenches.md](workbenches.md)。

**就绪判定**：HTTP `/api/health` 返回 200 即视为可交互。UI 不得依赖启动顺序猜测服务可用性——一律读接口。

## 9. 关闭序列

触发：托盘"退出"、`SIGINT`/`SIGTERM`、`--stop`、原生窗口关闭。托盘与原生窗口统一通过 `emit("app/stop/request", {reason})` 请求关停，由合成根转成有序关停。

1. `emit("app/stopping")`。
2. 停 watcher / 定时器（`reload_queue` 停止接收新任务并排空）。
3. 先移除 `/api/workbenches*` 管理路由，再 `http.stop()`：停止接受新连接，等待进行中请求（上限 3s）。
4. Loader 逆序 dispose 全部插件（每个插件在自己的执行道上 dispose；先关闭该激活的 job scope
   并取消排队/运行中的任务，再按 `EffectStack` LIFO 回卷；等待协作 worker 退场上限 2 秒，执行道忙
   的插件记录后跳过，不拖住其他插件）。
5. 配置若有未落盘变更 → 原子写回。
6. 删除 `runtime/instance.json`，释放单实例锁。
7. 退出码 0；任何 disposer 失败记 `DisposeReport` 但不改退出码（除非 `--strict`）。

## 10. 启动失败策略矩阵

`required` 判定：底座内置的 `baseui` 与 `core.themes` 为必需；`tray`/`shell` 与第三方插件为可选。可由配置 `plugins.<id>.required` 覆盖（仅允许把可选改必需）。整合包里的插件自带自己的 `required` 声明，底座不替它硬编码。

| 失败形态 | 必需插件（启动） | 可选插件（启动） | 运行期重载 |
|---|---|---|---|
| 配置文件缺失/不可解析/schema 版本不符 | 停启动，退出码 2 | — | 保留运行中配置，拒绝该次变更并报错 |
| 插件模块 import 失败 | 停启动，退出码 3 | 告警，`failed`，继续 | 报错，保留成功兄弟，修正后可激活 |
| `PluginMeta` 校验失败（id/版本/平台） | 停启动，退出码 3 | 告警，`failed` | 拒绝该条目 |
| `requires_launcher` 不满足 | 停启动，退出码 3 | 告警，`failed`，原因 `incompatible` | 拒绝 |
| `platforms` 不含本机 | 跳过（不算失败） | 跳过，状态 `disabled`，原因 `unsupported_platform` | 同左 |
| `Config` 校验失败 | 停启动，退出码 2 | 告警，该插件 `failed` | 新配置不生效，保留旧实例 |
| `apply()` 抛异常 | 停启动，退出码 3 | 告警，`failed`，回卷其 disposer | 报错；新实例不保留（先撤后装），仅 import/定义准备失败保留旧实例；成功兄弟不受影响 |
| `inject` 服务不可用 | 等待（`waiting`），不视为失败；超时 5s 后告警 | 同左（不阻塞启动） | 依赖出现后自动激活 |
| HTTP 端口绑定失败 | 停启动，退出码 4 | — | 重试一次，失败则保留进程无监听并报错 |
| 单实例锁被占用 | 非失败：转交既有实例并退出 0 | — | — |
| 插件线程内未捕获异常 | 记录 `failed` 并回卷该插件 | 记录，继续 | 记录，不回卷其它插件 |

退出码：`0` 正常 / `2` 配置错误 / `3` 插件错误 / `4` 网络绑定失败 / `5` Home 目录不可用。
启动失败必须打印**聚合诊断**：每个失败插件一行 `id@version` + 一行根因 + 提示修复动作；`--dump-config` 可用时应同时给出合成后的配置树。

## 11. 跨平台设计（Windows + macOS）

### 11.1 Home 目录与便携模式

所有状态收口到**一个自包含 Home 目录**（对标 `~/.dsh`，默认 **`~/.yora/trellis`**），跨平台一致：

```text
<home>/                      # 默认 ~/.yora/trellis
├─ launcher.yml              # profile 配置
├─ launcher.local.yml        # user 配置（UI / HTTP API 写入）
├─ plugins/                  # 外挂插件：单文件 .py/.pyz 与标准目录插件 <dir>/
├─ workbenches/              # 工作台预设 *.yml（一文件一预设；id == 文件名 stem）
├─ workbench-state.yml       # 工作台 effective priority override 表（仅此数据）
├─ plugin-data/              # 插件私有数据 <plugin_id>/（ctx.plugin_data_dir()）
├─ cache/
│  └─ icons/                 # 图标缓存 + index.json
├─ runtime/
│  ├─ port.txt
│  ├─ instance.json
│  └─ instance.lock
└─ logs/
   └─ launcher.log
```

**解析优先级（从高到低）**：

1. CLI：`--home PATH`（`--data-dir PATH` 是等价别名；两者同时给出时 `--home` 生效），以及 `--set data.home=…`；
2. 配置层：`data.home`（新键）/ `data.dir`（兼容别名）；
3. 环境变量 `YORA_HOME`，回退 `TRELLIS_HOME`（仅非空值生效）；
4. **便携模式**：`--portable` 或 exe/包同目录存在 `portable.flag` → 全部数据落 `<app_dir>/data`（缓存 `<app_dir>/data/cache`）；
5. 首次启动时保存的选择：`~/.yora/trellis-location.txt`（单行绝对路径）；
6. 默认 Home：`~/.yora/trellis`。

> 注：profile/user 两层配置本身就在 Home 里，因此其中的 `data.home` 不能把进程搬到别处（先有家才有配置）；实际生效的是 CLI、内置 defaults 与 `--set`。

- **首次启动询问**：没有显式 Home（CLI/环境变量/配置/便携）、也没有已保存选择时，GUI 启动会弹出目录选择框，默认打开 `~/.yora/trellis`；取消也使用默认目录，选择结果写入 `~/.yora/trellis-location.txt`，后续启动不再询问。非交互/自动化场景不弹窗；`TRELLIS_NO_HOME_PROMPT=1` 可显式禁用。`--dump-config*` 只读命令不触发询问。
- 旧数据**不自动迁移**：升级前位于 `~/.yora` 的内容保持原样，不会被新默认目录读取；用户可以在首次选择时手动指向旧目录。
- 便携目录**不可写**（macOS `.app` 内部、Program Files）→ 回退到已保存选择或默认 Home `~/.yora/trellis`，写一条 `portable_dir_unwritable` 诊断并在 `/api/health.warnings` 暴露；不得静默失败。
- 旧版平台目录（`%APPDATA%\Trellis\Launcher`、`~/Library/Application Support/Trellis/Launcher` 等）不再是默认值；`runtime.platform_dirs()` 仅保留给迁移工具。
- 多实例天然隔离：不同 `--home` 落到不同 `instance_key()`，可同时运行 `--home ~/.yora-work` 与 `--home ~/.yora-game`。
- 托盘菜单提供「打开数据目录」，调用 `ctx.paths` 打开当前 Home（无论默认、`--home` 还是首次选择得到的路径）。

### 11.2 路径与编码

- 全项目只用 `pathlib.Path`；配置文件读写显式 `encoding="utf-8"`。
- JSON 序列化一律 `ensure_ascii=False`，HTTP `charset=utf-8`。
- 路径可能含 CJK（本仓库路径即含中文）；**禁止**把路径拼进 shell 字符串，统一 `subprocess` 列表参数形式。
- Windows 长路径（>260）：调用 `os.path.abspath` 后如超限，加 `\\?\` 前缀（`pathlib` 不自动处理）；读取失败时降级跳过并在 `ScanResult.errors` 记录，不中断整体扫描。

### 11.3 单实例锁

- Windows：`ctypes` 调 `CreateMutexW(None, True, r"Global\Trellis-<hash8>")`；`GetLastError() == ERROR_ALREADY_EXISTS(183)` → 已有实例。句柄常驻，进程退出由 OS 释放。
- macOS：`fcntl.flock(fd, LOCK_EX | LOCK_NB)` 于 `<home>/runtime/instance.lock`；失败 → 已有实例。锁文件保留（不删），内容为 `instance.json` 的镜像。
- `<hash8>` = `sha256(Home 目录绝对路径)` 前 8 位，保证便携版、安装版与不同 `--home` 之间互不干扰。
- 已有实例时读取 `runtime/instance.json`：`{pid, port, started_at, token, version}`；端口读不到（竞态）→ 重试 3 次 × 200ms → 仍失败则打印既有 pid 并退出 0。

### 11.4 端口策略

- 基准 `47600`，`server.port_scan_limit`（默认 100）内顺序探测，绑定 `127.0.0.1` 而非 `0.0.0.0`。
- 绑定成功即写 `runtime/port.txt`（纯数字，无换行）与 `runtime/instance.json`。
- 二次启动以 `instance.json` 为准（**不是**配置文件里的端口），避免"打开的是别人的页面"（原 C# 实现踩过的坑）。
- 端口被占但锁可用（残留进程）→ 继续向后探测，不视为失败。

### 11.5 图标与打开方式

> 注：本节涉及的 `ctx.icons` / `ctx.browsers` / `ctx.opener` 属于整合包服务，底座不提供；
> 内容保留作为整合包契约参考。

- `ctx.icons` 归一化所有来源为 PNG（最大边 256），落 `<home>/cache/icons/<icon_id>.png`，`icon_id` = `sha256(source_key)` 前 16 位；前端只认 `/api/icon/{icon_id}`。
- Windows：`Shell32.ExtractIconExW` / `SHGetFileInfoW`（`ctypes`）；macOS：`.app` 读 `Contents/Resources/*.icns`，其它走 `sips -s format png`。
- 打开方式：`ctx.opener` 是唯一出口——URL 经 `ctx.browsers` 解析目标浏览器，其余走系统默认（Windows `os.startfile`、macOS `open`）。
- 托盘不可用（缺 `pystray` / macOS 权限）→ 降级为无托盘 + 浏览器标签，**不是启动失败**。

### 11.6 线程模型（T1b 起）

- **不使用 asyncio**（保证 3.10 兼容、降低插件作者门槛）。HTTP 用 `ThreadingHTTPServer`（每请求一线程）。
- **每插件执行道**：每个插件（以及内核 `app`）有一个惰性创建的守护线程 `PluginLane`。该插件的生命周期
  命令、disposer 与控制事件监听器都在这个线程上按 FIFO 执行；同插件严格串行，不同插件并行。不使用固定大小
  的全局工作池，避免多个卡死插件再次制造全局耦合。
- **生命周期接纳**：同一插件同一时刻只允许一个已接受但未完成的写命令。接纳等待最多约 2 秒；等不到就在
  入队前返回 `503 plugin_write_busy`，本次不落盘、不改状态，也不会稍后执行。命令一旦被接受，不因调用者超时
  而取消。Python 无法强杀线程；卡住的 `apply()` 只占住该插件自己的执行道。
- **busy 可观测性（T3）**：执行道快照记录被接纳的生命周期命令（插件 id、动作，并以接纳时间作为
  占道开始时间），不从配置推断。`503` 的 `details` 同时给出被拒绝的请求和执行道占道者 `holder`；`holder` 包含
  插件 id、动作、`started_at`（UTC）和该插件当时的公开 `state`（通常为 `applying` / `reloading`）。
  插件列表/详情与 `plugin/state` 事件公开真实 `applying` / `reloading`；结束或失败后回到实际最终状态。
  这些细节只含标识、动作、时间和状态，不含配置值、凭据或 traceback。
- **控制面短锁与快照**：一个非重入 `ControlLock` 只保护内核元数据、服务/选举记录、控制订阅、意图与
  `Publication` 构造；插件代码、disposer、导入、I/O、事件监听器都不在锁内执行。读侧（`ctx.get/require`、
  `services`、`Loader`、`PluginManager.list/get`）先取一份不可变 `Publication`。`ConfigService` 用自己的
  提交锁串行化文件写入并做 CAS；`EffectStack` 是独立叶锁，disposer 在锁外调用。
- **控制事件**：`service/elect`、`plugin/state`、`config/changed` 是事实通知，不是同步扩展点。提交事务先完成
  发布，再按 owner 执行道异步投递（同订阅者按提交序号 FIFO）；生产者不等待监听器。每个订阅者邮箱有界，长期
  卡住时丢弃最旧未执行事件并记 `W-CONTROL-EVENTS-DROPPED`；权威状态始终查接口，不能把漏掉事件当插件消失。
  `waterfall` / `serial` / `bail` / `parallel` 等需要结果的事件保持原有同步语义。
- **旧锁移除**：`DefaultPluginManager._write_lock` 不再存在。`503 plugin_write_busy` 只表示“**该插件自己**的
  写操作当前忙，且本次未执行”，不再因另一个插件的 `apply()` 卡住而全局拒绝。
- **受管后台任务（T2）**：插件用 `ctx.jobs.submit(name, fn, timeout=...)` 提交后台工作。每个激活代次
  有自己的守护工作池（默认 2 worker + 32 排队），与执行道、`reload_queue` 分开；任务线程可以读服务，
  但不能直接注册/注销。需要由任务结果发布注册时，用 `ctx.jobs.run_on_lane(short_callback)` 回到该插件
  执行道。超时/取消写入协作 token，`fn` 必须通过 `checkpoint()`/`sleep()` 观察；Python 不能强杀线程。
  激活卸载会取消排队/运行任务、等待协作 worker 最多 2 秒，旧代次提交得到 `ActivationClosedError`。
  因此插件不需要、也不应再起裸线程/`Timer`；仍会残留的 daemon worker 会记 `plugin.jobs_lingering`，
  这不是隔离或任意副作用清理的保证（进程隔离留给 T7）。
- 另：`items` 注册表与图标缓存索引属于整合包，底座不提供；`reload_queue` 仍保留给网络/扫描等短小内核任务，
  **不要**把 5 秒级插件工作放进 `reload_queue`（用 `ctx.jobs`）。

> **已知边界（T1c 暂缓，2026-12-15 人工确认）**：`apply()` 期间的 service、事件订阅、route、
> asset、WebUI 贡献仍即时注册；失败会回卷，但其他插件可能短暂看到半成品。卡死的 `apply()` /
> 激活不能由 UI 安全放弃或由内核强杀，只能等待或重启。routes/assets/WebUI 贡献尚未进入
> Publication，运行期替换 `webui` 仍保留最长 5 秒的旧执行道等待兼容桥。T1b 解决的是跨插件
> 写/事件隔离，不等同于完整激活事务；如需在挂死激活时强行恢复，当前需重启进程。

## 12. 日志与可观测性

- `logging` 统一 `trellis.*` 命名空间；默认 `INFO`，`--verbose` 开 `DEBUG`。
- 文件日志 `<home>/logs/launcher.log`，`RotatingFileHandler`（2 MB × 3）。
- 关键事件结构化（key=value，一行一条）：`boot`、`plugin.state`、`service.elect`、`scan.done`、`http.listen`、`shutdown`。
- `--dump-config`：打印四层合成后的完整配置树，每段标注来源层与文件路径（供排障，格式稳定可 diff）；顶部 `home:` 段给出 `path` / `source`（`cli` / `config` / `env` / `portable` / `default_home`）/ `config_layer`。
- `--dump-config-schema`：打印 JSON Schema（顶层 + 各插件 `Config`）。
- `GET /api/health` 是外部唯一健康探针（[http-api.md §9](http-api.md)）。

## 13. 事件目录（`emit` 语义，供监听者使用）

| 事件 | 负载 | 时机 |
|---|---|---|
| `app/ready` | `{port, version}` | HTTP 已监听、插件已激活 |
| `app/stopping` | `{}` | 关停入口 |
| `app/stop/request` | `{reason}` | 托盘"退出"/原生窗口关闭请求关停（由合成根转为 `app/stopping`） |
| `app/main_loop` | **bail** | `(app) -> bool \| None`：首个返回非 `None` 的插件接管主线程循环（`shell` 用它跑 pywebview）；返回 `None` 表示放弃，合成根回退到 `webbrowser.open` + 事件等待 |
| `plugin/state` | `{plugin_id, state, error?}` | 任意状态迁移；`state` 包含公开瞬态 `applying` / `reloading` |
| `service/elect` | `{key, winner, previous, candidates}` | 每次选举 |
| `items/changed` | `{added, removed, changed, reason}` | 扫描合并完成后 |
| `config/changed` | `{plugin_id, layer, restart_required}` | 配置落盘后 |
| `theme/changed` | `{theme_id, mode}` | 激活主题变化 |
| `scan/started` / `scan/finished` | `{reason}` / `{result}` | 扫描生命周期 |

需要拦截/改写的场景用 `waterfall`（目前仅保留 `open/request` 一个运行时覆盖点：`(OpenRequest, next) -> OpenResult`，用于"打开前改写目标"插件）。

> T1b：`plugin/state`、`service/elect`、`config/changed` 是**控制事件**——提交后按 owner 执行道异步投递，
> 不再保证 `emit(...)` 返回时监听器已执行；其他 `emit` 事件保持原有调用线程同步语义。订阅者长期卡住时
> 控制事件邮箱有界丢弃并记诊断；需要确定性等待时使用状态查询或执行道空闲屏障，不要 `sleep` 赌时序。

## 14. 打包与分发

- PyInstaller（`--onedir` 为默认；macOS 必须 `--onedir` + `.app` + `codesign`/notarize）。
- 产物必须自带 baseui 的 `web` 资源（`plugins/baseui/web`）与 `data`（`--add-data`）；baseui 在 `sys._MEIPASS` 下解析自己的包资源，内核不参与默认 UI 资源定位——**禁止**用 `__file__` 相对路径猜资源位置。
- 各平台原生构建；不交叉编译。
- 版本号唯一来源：`pyproject.toml` 的 `project.version` → `trellis.__version__` 由构建注入或同源读取，`--version` 与 `/api/health.version` 必须一致。

## 15. 里程碑边界

| 里程碑 | 内容 | 完成判定 |
|---|---|---|
| **M0** | 内核 + `config`/`plugins`/`http` + `items`/`scanner`/`icons`/`browsers`/`opener`/`themes`/`tools.search` + `baseui` + `folders` + `shortcuts` + 全部 HTTP 路由 | Windows 双击启动、网格可用、目录增删 2s 内刷新 |
| **M1** | 托盘、便携模式、`--dump-config`、失败矩阵全绿、PyInstaller 双平台产物 | 两端产物可启动、单实例与端口回退正确 |
| **M2** | 插件覆盖链 UI、widget/panel 生态、`shell`（pywebview）、能力缝插件（第三方 `icons`/`opener`） | 覆盖安装第三方 UI 后路由契约不破 |

**实现顺序建议**：kernel → config → plugins → http → items/scanner → icons → browsers/opener → themes → search → baseui → folders/shortcuts → tray/shell。
