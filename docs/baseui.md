# baseui · 系统自带的基础 UI 插件

`baseui` 是系统自带的基础 UI 插件（当前版本 0.8.1，前端扩展协议 `UI_API = 1`），负责呈现应用打开后的默认界面，并作为 `ctx.webui` 服务的默认提供者。它只做界面壳，不带业务内容；业务视图、设置分区和工作站卡片由其他插件挂载进来。

`baseui` 与其他插件遵守同一套生命周期和选举规则：可以被局部扩展，也可以被有效优先级更高的 `webui` 提供者整体覆写。不修改底座源码，就可以换一套 UI。

## 它提供什么

- 默认界面：侧栏、主内容区、视图宿主、独立设置窗口，以及内置的“系统”视图
- 品牌与外观：名称、版本标签、标志、窗口标题，以及主题背景和用户导入的背景图
- 扩展挂载点：视图、设置分区、工作站卡片、设置面板和壳层行为
- 默认的 `ctx.webui` 服务：其他插件通过它登记界面扩展，无须改动前端本体

## 局部扩展：往默认界面上加东西

其他插件声明 `inject=("webui",)`，在 `apply()` 里通过 `ctx.require("webui")` 登记，不需要修改 `baseui`：

- `register_asset_root(plugin_id, dir)` → `/assets/plugins/<plugin_id>/…`
- `register_view({id, title, order, nav, es_module, theme, palette, scope})` → 主视图贡献（可选视图级配色）
- `register_settings_section({...})` → 设置窗口里的一个分区
- `register_branding({name, version_label, mark, title_template})` → 侧栏品牌与窗口标题；按栈生效，释放后回退到上一份登记
- `register_widget(...)` / `register_setting_panel(...)` → 工作站卡片与设置面板（宿主声明对应 capability 时可用）
- `register_chrome(name, {es_module})` → 壳层行为（当前支持 `search`）
- `declare_capability(name)` → 能力位（bootstrap 会按提供者是否在位过滤）

相关登记会体现在 `GET /` 的 bootstrap payload 中，新增字段为 `capabilities` / `prefs` / `branding` / `contributions` / `settings_sections` / `chrome`。登记与插件生命周期绑定，停用或重载后同步消失。

## 整体覆写：换成另一套 UI

另一个插件也可以提供 `webui`。当它的有效优先级高于 `baseui` 当前的优先级（默认 `0`）时，它赢得选举，`baseui` 变为 `overridden`；胜出者接管首页与路由，`baseui` 的页面、背景接口和扩展登记随之释放。

整体覆写需要实现 WebUI 的契约（包括首页与核心路由），并遵循先 `ctx.provide("webui", ...)`、再挂载自身路由的顺序；具体约束见 [plugin-api.md](plugin-api.md) 的“覆盖场景”与“覆盖的硬约束”，路由要求见 [http-api.md](http-api.md)。优先级也可以通过工作台预设调整，见 [workbenches.md](workbenches.md)。

局部扩展方在 UI 被替换后，需要处理 `CapabilityUnavailableError` 或做降级。

## 前端扩展协议（UI_API = 1）

前端保持零构建：原生 HTML/CSS/ES Module，严格 `script-src 'self' 'wasm-unsafe-eval'` CSP（仅额外允许同源已加载脚本实例化 WebAssembly，不开放 JS `eval`/`Function`）；bootstrap 走惰性 JSON 数据岛，页面加载无 CSP 报错。

前端贡献是同源 ES module，由壳（`web/js/app.js`）在浏览器中加载。贡献模块必须导出数字 `UI_API` 和 `apply(ui)`；`UI_API` 主版本与壳不一致时直接拒绝加载，不做兼容猜测。壳交给贡献的 `ui` 门面提供 `register`、`whenSeat`、`entriesOf`、`subscribe`、`navigate` 等操作，贡献只能注册到壳已经声明的座位。

完整的座位表、注册项字段、加载与回滚约束以及版本演进以 [ctx-contracts.md](ctx-contracts.md) §5.1 为准；服务端登记面见同文档 §5.2。只是给默认界面增加内容时，优先使用上面的“局部扩展”，不必直接使用前端座位协议。

## 相关文档

- [ctx-contracts.md](ctx-contracts.md) — `ctx.webui` 与完整 UI 扩展契约
- [plugin-api.md](plugin-api.md) — 插件形态、生命周期与覆写机制
- [http-api.md](http-api.md) — HTTP 路由契约（含 bootstrap）
- [architecture.md](architecture.md) — UI 层与整体覆写语义
