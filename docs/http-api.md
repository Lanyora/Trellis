# HTTP API 契约

> 本地回环 HTTP 服务是**唯一**对外接口：内置 `baseui`、任何覆盖 `ctx.webui` 的第三方 UI、`shell`（原生窗口）与外部脚本都只通过它交互。
> 服务签名见 [ctx-contracts.md](ctx-contracts.md)，路由挂载方式见 [ctx-contracts.md §4](ctx-contracts.md)。

## 1. 通用

### 1.1 基址

```
http://127.0.0.1:{port}          # port 从 47600 起探测，见 architecture.md §11.4
```

- 实现**必须**只在回环地址监听；不得监听 `0.0.0.0`。
- 实际端口以进程写的 `runtime/port.txt` / `runtime/instance.json` 为准，**不是**配置文件里的值。
- 所有路径区分大小写，末尾斜杠视为不同路径（`/api/items` ≠ `/api/items/`）。不接受尾斜杠的端点必须 404，不做隐式重定向。

### 1.2 媒体类型

| 用途 | `Content-Type` |
|---|---|
| 全部 JSON | `application/json; charset=utf-8` |
| 首页 | `text/html; charset=utf-8` |
| 主题样式 | `text/css; charset=utf-8` |
| 静态 JS | `text/javascript; charset=utf-8` |
| 图标 | `image/png`（或实际类型） |
| SSE | `text/event-stream; charset=utf-8` |

请求体只接受 JSON：`Content-Type` 必须是 `application/json`（允许带 charset），否则 `415`。

### 1.3 统一响应信封

**成功**：直接返回资源对象，不额外包一层。列表型端点返回具名集合 + 元信息：

```json
{ "items": [], "count": 0, "generation": 7, "scanned_at": "2026-12-12T04:06:56Z" }
```

**失败**：统一错误信封（所有 4xx/5xx）：

```json
{
  "error": {
    "code": "invalid_request",
    "message": "kinds must contain only known ItemKind values",
    "details": { "field": "kinds", "value": ["exe"] },
    "request_id": "9f2c1a4e"
  }
}
```

- `code` 稳定可编程判断；`message` 面向人（英文，UI 负责本地化）；`details` 可选；`request_id` 必带（与日志关联）。
- **禁止**在错误体里回显堆栈；堆栈只进日志。

### 1.4 状态码

| 码 | 语义 |
|---|---|
| `200` | 成功（含"操作已接受但需重启"，看 `restart_required`） |
| `204` | 删除成功，无响应体 |
| `400` | `invalid_request` / `config_invalid` / `missing_param` |
| `403` | `forbidden`（CSRF / token 校验失败） |
| `404` | `not_found` / `unknown_item` / `unknown_icon` / `unknown_engine` / `unknown_plugin` / `target_missing` |
| `405` | 方法不允许（响应带 `Allow` 头） |
| `409` | `conflict`（重复路由、内置引擎不可删、正在扫描中不允许嵌套扫描） |
| `415` | 媒体类型不支持 |
| `422` | `service_mismatch` / `incompatible` |
| `500` | `internal_error` / `service_unavailable` / `capability_unavailable` |
| `502` | `upstream_failed`（favicon 抓取、浏览器探测等外部依赖失败） |
| `503` | `plugin_write_busy`（**该插件**的写操作仍在进行，本次未执行）/ `not_ready`（服务尚未就绪；`/api/health` 除外） |

`403`（`forbidden`）、`405`、`413`（`payload_too_large`）、`415`（`unsupported_media_type`）由**路由/守卫层直接产出**，不建模为业务异常；除此之外的错误一律由 `TrellisError` 子类映射而来。

**错误码 → HTTP 状态映射**（`HttpError` 之外的异常由路由层按此表转换）：

| 异常 | code | status |
|---|---|---|
| `InvalidRequestError` | `invalid_request` | 400 |
| `ConfigInvalidError` | `config_invalid` | 400 |
| `MissingParamError` | `missing_param` | 400 |
| `UnknownEntityError`（按上下文细化 code） | `not_found` | 404 |
| `OpenFailedError`（目标不存在） | `target_missing` | 404 |
| `ServiceUnavailableError` | `service_unavailable` | 500 |
| `CapabilityUnavailableError` | `capability_unavailable` | 500 |
| `ServiceMismatchError` | `service_mismatch` | 422 |
| `IncompatibleError` | `incompatible` | 422 |
| `PluginWriteBusyError` | `plugin_write_busy` | 503 |
| 其它 `TrellisError` | 各自的 `code` | 500 |
| 未捕获异常 | `internal_error` | 500 |

### 1.5 安全（回环仍需防护）

1. **CSRF**：所有非 `GET`/`HEAD` 请求必须带自定义头 `X-Trellis-Client: webui`（或任意非空值）。浏览器跨站表单无法设置该头，故可阻断"任意网页 POST 到本地端口"。
2. **Origin**：若带 `Origin` 头，其 host 必须是 `127.0.0.1`/`localhost`/`::1` 且端口匹配，否则 `403 forbidden`。
3. **Host**：若带 `Host` 头，必须解析为回环地址（防 DNS rebinding）。
4. **Token（可选）**：`server.token` 非空时，所有请求必须带 `X-Trellis-Token: <token>`，否则 `403`。`GET /` 除外（首页需要 bootstrap token，通过 §3.1 的 bootstrap payload 注入）。
5. **CSP**：首页响应带
   `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'`
   —— 因此 `Widget.es_module` / 主题 `url` 必须是同源相对路径。
6. 请求体上限 **16 MiB**，超限 `413 payload_too_large`；响应体上限由各端点自述。
   （baseui 0.8.1 从 1 MiB 上调：导入背景图允许 ≤10 MiB 的原始文件，base64 后约 13.4 MiB。
   服务端在拒绝超大 body 后会**先读完再丢弃**（有界），这样浏览器能真正读到 413 而不是把
   连接重置当成网络错误。）

### 1.6 缓存策略

| 资源 | 头 |
|---|---|
| `/`、`/api/*` | `Cache-Control: no-store` |
| `/assets/<name>?v=<hash>` | `Cache-Control: public, max-age=31536000, immutable` |
| `/api/icon/{icon_id}` | `Cache-Control: public, max-age=604800` + 强 `ETag` + `304` 支持 |
| `/api/theme.css` | `Cache-Control: no-cache` + `ETag` |

### 1.7 路由匹配优先级

`exact` 全表精确匹配 → `prefix` 最长前缀 → 全局 fallback（无则 404）。命名路由不得重复（同 method+path 重复注册 → 启动即失败，不静默覆盖）。

### 1.8 挂载方式

```python
# baseui 的 apply 内
router = ctx.require("http").router_for(PLUGIN.id)
router.route("GET", "/api/theme.css", handle_theme_css)
router.route("GET", "/api/icon/{icon_id}", handle_icon)   # path_params["icon_id"]
router.fallback(handle_static)                            # 静态资源 + 404 收口
```

第三方 UI 覆盖 `webui` 时必须实现下表中标 **CORE** 的 4 条：`GET /`、`GET /api/items`、`GET /api/icon/{icon_id}`、`POST /api/open`（`GET /api/health` 由内核路由提供，不可覆盖）。

---

## 2. 路由索引

`CORE` = 覆盖 UI 必须实现；`K` = 内核提供，任何 UI 不可覆盖。

| # | Method | Path | 说明 | |
|---|---|---|---|---|
| 1 | `GET` | `/` | 首页 HTML | CORE |
| 2 | `GET` | `/assets/{path}` | baseui 静态资源 | |
| 3 | `GET` | `/favicon.ico` | 站点图标 | |
| 3b | `GET` | `/plugin-assets/{plugin_id}/{path}` | 目录插件静态资源（内核提供） | K |
| 4 | `GET` | `/api/theme.css` | 当前主题样式（`core.themes` 提供） | |
| 5 | `GET` | `/api/items` | 条目列表 | CORE |
| 6 | `POST` | `/api/scan` | 触发扫描 / 预览根集 | |
| 7 | `POST` | `/api/open` | 打开条目 | CORE |
| 8 | `GET` | `/api/icon/{icon_id}` | 图标二进制 | CORE |
| 9 | `GET` | `/api/search/engines` | 引擎列表 | |
| 10 | `POST` | `/api/search/engines` | 新增或整段替换引擎 | |
| 11 | `DELETE` | `/api/search/engines/{id}` | 删除用户引擎 | |
| 12 | `POST` | `/api/search/launch` | 拼接 URL 并打开 | |
| 13 | `GET` | `/api/browsers` | 浏览器列表与默认值 | |
| 14 | `PUT` | `/api/browsers/default` | 设置启动器默认浏览器 | |
| 15 | `GET` | `/api/folders` | 扫描根目录 | |
| 16 | `PUT` | `/api/folders` | 替换扫描根目录 | |
| 17 | `GET` | `/api/plugins` | 插件清单 + 服务选举 | |
| 18 | `POST` | `/api/plugins/{id}/toggle` | 启用/禁用插件 | |
| 19 | `PUT` | `/api/plugins/{id}/config` | 整段替换插件配置 | |
| 20 | `GET` | `/api/themes` | 主题列表 | |
| 21 | `PUT` | `/api/themes/active` | 切换主题/模式 | |
| 22 | `GET` | `/api/webui/widgets` | widget 槽位与内容 | |
| 23 | `GET` | `/api/webui/settings` | 设置面板 | |
| 24 | `GET` | `/api/health` | 健康与运行态 | K |
| 24b | `GET` | `/api/jobs` | 受管后台任务快照（T2） | K |
| 25 | `GET` | `/api/events` | SSE 实时事件（可选，M2） | |
| 26 | `POST` | `/api/shell/open` | 打开/定位已知目录（仅枚举键） | K |
| 27 | `POST` | `/api/baseui/backgrounds` | 导入背景图（base64 → 内容寻址存储） | |
| 28 | `GET` | `/api/baseui/backgrounds/{background_id}` | 读取已导入背景图 | |
| 29 | `DELETE` | `/api/baseui/backgrounds/{background_id}` | 删除已导入背景图 | |
| 30 | `GET` | `/api/workbenches` | 工作台预设列表/校验问题 | K |
| 30b | `GET` | `/api/workbenches/{id}` | 单个工作台预设摘要 | K |
| 31 | `POST` | `/api/workbenches/{id}/apply` | 批量切换工作台（配置/启停/优先级） | K |

> 27–29 由 **baseui 插件**提供（`plugins/baseui.py`），不是 CORE：随 baseui 赢得 `webui` 选举一起挂载 /
> 释放（§1.8），覆盖 `webui` 的第三方 UI 不继承这几条路由。契约见 §8.5 与
> [ctx-contracts.md §5.3](ctx-contracts.md)。

---

## 3. 静态页面与主题资源

### 3.1 `GET /` — 首页

- **响应**：`200 text/html; charset=utf-8`，body = `ctx.webui.index_html()`。
- **要求**：HTML 必须注入 bootstrap payload。默认形式是**惰性 JSON 数据岛**——`<script type="application/json">` 不会被执行，因此不受 §1.5 的 `script-src 'self'` 限制（可执行的内联脚本会被 CSP 拦截并在控制台报错）：

```html
<script type="application/json" id="trellis-boot-json">{"version":"0.1.0","port":47601,"token":null,"theme":"default","mode":"auto","capabilities":["search","settings","themes","widgets"],"prefs":{"density":"comfortable","background":{"url":null,"opacity":0.35,"blur":0,"position":"center"}},"branding":{"name":"Trellis","version_label":"v0.1.0","mark":null,"title_template":"{view} · {name}"},"contributions":[{"id":"system","title":"系统","order":20,"nav":true,"icon":null,"es_module":"/assets/contrib/views/system.js"}],"settings_sections":[],"chrome":{}}</script>
```

  `index_html()` 把内置首页的 `__TRELLIS_BOOT_JSON__` 占位符替换成该 payload；自定义 `index.html` 未带占位符时，把同样的数据岛注入 `</head>` 之前。客户端 `js/boot.js` 读取 `#trellis-boot-json`；若页面另外提供了可执行的 `window.__TRELLIS_BOOT__`（旧版内联脚本或第三方宿主），它仍然被识别并优先于数据岛——这是向后兼容路径，新页面不需要它。

`token` 为 `server.token` 原值（未配置为 `null`）；前端后续请求带 `X-Trellis-Token`。
顶层 `theme` / `mode` 是**当前生效**的主题 id 与模式偏好，每次 `/` 请求直接读 `ctx.themes`
（baseui 0.8.0 起不再来自 baseui 自己的配置；见 §8.2 的副作用说明）。
`capabilities` 与 `prefs` 是 **additive** 字段（baseui 0.2.0 起），
旧客户端可以整体忽略：`capabilities` 是宿主声明的能力集合（`WebUICapability` 值，按字典序排序，
缺失时前端按四项能力放行以免误隐藏）；`prefs.density` 仅 `"compact"` 生效，其余值一律回落
`"comfortable"`（`js/boot.js::density()`）。

`branding` 也是 **additive** 字段（baseui 0.7.0，契约见 `ctx-contracts.md` §5.2）：
`{"name", "version_label", "mark", "title_template"}` 或 `null`。客户端据此渲染侧栏品牌名/版本标签、
品牌图标（同时替换 `<link rel="icon">`）与 `document.title`；`null` 或字段缺失时回落到内置品牌
（`js/app.js::brandSpec()`）。`mark` 为同源图片路径；`version_label` 在宿主侧解析，客户端不拼接。

`prefs.background` 也是 **additive** 字段（baseui 0.7.0，契约见 `ctx-contracts.md` §5.3）：

```json
{"density":"comfortable","background":{"url":"/api/baseui/backgrounds/<id>","opacity":0.35,"blur":0,"position":"center"}}
```

`url` 为 `null` 表示「跟随当前主题」（主题 manifest 可自带背景，见 §8.1）；`opacity` 是 `0–1`、`blur`
是 `0–40` 像素、`position` ∈ `"center" | "top" | "bottom"`。客户端把这三项一律渲染为 `<html>` 上的
`--trellis-bg-opacity/-blur/-position`，`background` 整体缺失时按 `{url:null, opacity:0.35, blur:0,
position:"center"}` 处理（旧宿主不提供该字段也不会出问题）。

`contributions` / `settings_sections` / `chrome` 同样是 **additive** 字段（baseui 0.6.0 起，契约见
`ctx-contracts.md` §5.2）：分别对应 `register_view(...)`（视图 ES 模块清单，按 `(order, id)` 排序）、
`register_settings_section(...)`（设置窗口分区）与 `register_chrome(...)`（壳容器 + 行为模块）。字段缺失
或为空数组时前端退化为「没有视图 / 没有扩展分区 / 没有 chrome 行为」；**baseui 0.7.0 起内置「系统」
视图也在这份清单里**（`plugins.baseui.show_system=false` 即不出现，壳不再有静态视图列表）。

baseui 0.8.0 起，`contributions` 的**视图项**还恒带三个字段
（`{"theme": null, "palette": null, "scope": "main"}` 是没有任何配色的形状）：

| 字段 | 说明 |
|---|---|
| `theme` | 要借用的主题 id；壳用 `/api/theme.css?theme=<id>&mode=<light\|dark>` 的 `:root{…}` token 段（只借变量，不搬装饰 CSS），一次会话只取一次 |
| `palette` | 内联覆盖 `{"*" \| "light" \| "dark": {"--name": "value"}}`，合并顺序 `*` → 当前模式 |
| `scope` | `"main"`（默认，只作用于 `#shell-main`）或 `"page"`（`:root`，整页） |

客户端据这三项在视图切换时把一个 `<style>` 槽写进对应作用域，无配色视图清空槽位回到页面主题
（A-B-C）。语义、校验与缓存失效见 `ctx-contracts.md` §5.2.1；`settings_sections` 项不带这三个字段。
- **头**：`Cache-Control: no-store`、CSP（§1.5）。
- **错误**：`webui` 服务不可用 → `500 service_unavailable`。

### 3.2 `GET /assets/{path}` — 静态资源

- **响应**：按扩展名给 `media_type`；内容来自 `ctx.webui.static(path)`。
- **缓存**：URL 必须带 `?v=<contenthash>` 才给 `immutable`；无 `v` 参数给 `no-cache`。
- **安全**：`path` 规范化后必须仍在当前 `ctx.webui` 的 `web_root` 内（默认 baseui 为 `plugins/baseui/web`；拒绝 `..`、绝对路径、符号链接逃逸）→ 否则 `400 invalid_request`。
- **错误**：未命中 → `404 not_found`（纯文本，不打 HTML）。

### 3.3 `GET /favicon.ico`

- 有内置图标 → `200`，媒体类型按实际资源（内置 `favicon.png` 即 `image/png`，`.ico` 为 `image/x-icon`；查找顺序 `.ico` → `.png` → `.svg`）；无 → `204`（不 404，避免浏览器噪音）。

### 3.4 `GET /api/theme.css` — 主题样式

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `mode` | `light` \| `dark` \| `auto` | 当前偏好 | 指定模式渲染 |
| `theme` | `string` | 当前激活 | 指定主题 id |

- **响应**：`200 text/css; charset=utf-8`，body = `ctx.themes.css(mode=..., theme_id=...)`。
- **提供者**：该路由由 `core.themes` 插件挂载（baseui 0.8.0）。`baseui` 只在**没有**主题服务被挂载时
  兜底注册同一路径、返回空样式表——它不再自带任何调色板副本（单一来源：
  `plugins/core_themes/palettes.py`）。
- `mode=auto` 返回含 `@media (prefers-color-scheme: dark)` 的双段样式。
- **错误**：未知 `theme` → `404 unknown_theme`（或回落 default，实现必须择一并在 §10 记录；**默认行为：回落 default**）。

```css
/* 响应体形状（节选） */
:root{--trellis-paper:rgba(255,250,242,.72);--trellis-ink:#201610;/* … */}
@media (prefers-color-scheme: dark){:root{--trellis-paper:rgba(22,28,34,.66);/* … */}}
/* 主题追加 CSS 追加在此之后 */
```

### 3.5 `GET /plugin-assets/{plugin_id}/{path}` — 目录插件静态资源

内核路由（任何 UI 覆盖都不可移除），发布 `<home>/plugins/<dir>/assets/` 下的文件：

- **权限**：只服务 `source="directory"` 且已成功 `apply` 的插件；插件卸载/禁用即下线（`404`）。
- **响应**：媒体类型按后缀（`.js` → `text/javascript; charset=utf-8`，`.css` → `text/css; charset=utf-8`，图片/字体按常规；未知 → `application/octet-stream`），带 `X-Content-Type-Options: nosniff`。
- **缓存**：URL 带 `?v=<hash>` → `public, max-age=31536000, immutable`；无 `v` → `no-cache`。
- **安全**：`path` 分段解码后拒绝 `..`、绝对路径、盘符/反斜杠与 NUL；最终路径 `resolve()` 后必须仍在插件 `assets/` 内（符号链接逃逸同样 400）。
- **错误**：路径穿越 → `400 invalid_request`；插件无 assets 或未注册 → `404 unknown_plugin_asset`；文件不存在 → `404 not_found`（纯文本，不打 HTML）。
- **用途**：目录插件注册 `Widget(es_module="/plugin-assets/<plugin_id>/widget.js")` 时可直接被 baseui 加载（同源，满足 CSP `script-src 'self'`）。

---

## 4. 条目与图标

### 4.1 `GET /api/items` — 条目列表

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `q` | `string` | — | 标题/副标题/标签/target 的子串匹配（大小写不敏感） |
| `kind` | `string` 可重复 | 全部 | `url`\|`script`\|`app`\|`file`\|`command` |
| `source` | `string` 可重复 | 全部 | `folders`\|`shortcuts`\|… |
| `tag` | `string` 可重复 | — | 标签全集匹配（AND） |
| `limit` | `int` 1..1000 | `200` | |
| `offset` | `int` ≥0 | `0` | |

**响应 200**：

```json
{
  "items": [{
    "id": "a1b2c3d4e5f60718",
    "kind": "url",
    "title": "内网 SN 查单",
    "subtitle": "http://…/ssss?sn=",
    "target": "http://10.0.0.5/ssss?sn={sn}",
    "args": [],
    "cwd": null,
    "source": "folders",
    "root": "D:\\APP\\URL",
    "icon": {"icon_id":"9f8e7d6c5b4a3210","url":"/api/icon/9f8e7d6c5b4a3210","source":"cache","media_type":"image/png"},
    "tags": [],
    "order": 0,
    "mtime": 1765440012.5,
    "meta": {}
  }],
  "count": 1,
  "generation": 7,
  "scanned_at": "2026-12-12T04:06:56Z",
  "sources": ["folders", "shortcuts"]
}
```

- 排序：`(source_order, order, title)`，稳定。
- `count` 是**过滤后**总数（不受 `limit` 影响），供分页。
- **错误**：非法 `kind` → `400 invalid_request`。

### 4.2 `POST /api/scan` — 触发扫描

**请求体**（全部可选）：

```json
{ "reason": "manual", "roots": [ { "path": "D:\\APP\\Path", "kinds": [], "depth": 1,
  "enabled": true, "follow_symlinks": false, "label": null, "extra": {} } ] }
```

- 无 `roots`：对当前持久化根集执行一次扫描（`reason` 默认 `manual`）。
- 有 `roots`：**预览**语义——用该根集扫描但**不持久化**（持久化走 `PUT /api/folders`）。
- 并发保护：已有扫描在途 → `409 conflict`（code `scan_in_progress`）。

**响应 200**（`ScanResult`）：

```json
{ "started_at":"…","finished_at":"…","duration_ms":412,"reason":"manual","roots":3,
  "added":2,"changed":1,"removed":0,"total":57,
  "errors":[{"root":"D:\\APP\\URL","message":"permission denied","code":"permission_denied"}] }
```

- `200` 即使有部分 `errors`（部分失败不算请求失败）。全部根失败 → 仍 `200`，但 `errors` 非空且 `total` 不变。
- **副作用**：完成后 `emit("scan/finished")` 与 `items/changed`；`generation` 递增。

### 4.3 `POST /api/open` — 打开条目

**请求体**（二选一，同时给则 `400`）：

```json
{ "item_id": "a1b2c3d4e5f60718" }
```
```json
{ "kind": "url", "target": "https://example.com", "args": [], "cwd": null,
  "new_window": false, "source": "manual" }
```

**响应 200**（`OpenResult`）：

```json
{ "ok": true, "kind": "url", "launched": "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  "browser_id": "edge", "pid": 12345, "error": null }
```

- `ok=false` 时仍 `200`（业务结果），`error` 为机器可读原因；**仅**当目标不存在时给 `404 target_missing`。
- 覆盖点：服务端 `waterfall("open/request")` 可改写 `OpenRequest`；被短路则直接返回该结果。
- **副作用**：无（不写配置）；可记录最近使用（若启用 `recent` 功能，属 M2）。

### 4.4 `GET /api/icon/{icon_id}` — 图标

- `icon_id`：`^[a-f0-9]{16}$`，不匹配 → `400 invalid_request`。
- **响应 200**：`image/png` 二进制，带 `ETag: "<icon_id>"` 与 `Cache-Control: public, max-age=604800`。
- 条件请求：`If-None-Match` 与当前 `ETag` 相同 → `304`（无 body）。
- 未命中缓存 → `404 unknown_icon`（前端自行回退到内置占位；**不要**在此端点内触发抓取，抓取由 `ctx.icons.prefetch` 完成，避免请求阻塞）。

---

## 5. 搜索引擎与深链

### 5.1 `GET /api/search/engines` — 引擎列表

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `kind` | `web` \| `internal` | 全部 | 过滤 |
| `include_disabled` | `bool` | `false` | |

**响应 200**：

```json
{ "engines": [{
    "id":"bing","name":"Bing","kind":"web",
    "template":"https://www.bing.com/search?q={q}",
    "params":[], "keywords":["bing","b"], "icon":null,
    "order":10,"enabled":true,"origin":"builtin","description":""
  }], "count": 1 }
```

`params` 是**前端弹窗的依据**：非空即表示该引擎需要用户输入这些字段后才能跳转。

### 5.2 `POST /api/search/engines` — 新增 / 整段替换

**请求体**（`SearchEngineInput`）：`id` 缺省 → 新增（服务端按 `slug(name)` 生成，冲突追加 `-2`）；`id` 存在 → **整段替换**（未提供的字段回落默认值，不是保留旧值）。

```json
{ "id":"intranet.sn","name":"内网 SN 查单","kind":"internal",
  "template":"http://{host}/ssss?sn={sn}",
  "params":[{"key":"host","label":"内网域名","required":true},
            {"key":"sn","label":"SN","required":true,"pattern":"^[A-Z0-9]{6,}$"}],
  "keywords":["sn"], "order":20, "enabled":true, "description":"查单深链" }
```

**响应 200**：返回落库后的完整 `SearchEngine`（含服务端分配的 `id`、`origin="user"`）。

- 校验：`kind=web` 时模板必须含 `{q}`；`kind=internal` 时 `params` 非空且模板占位符 ⊆ `params[].key ∪ {host 等已声明}`；模板 URL 必须是 `http/https`。违规 → `400 invalid_request` / `missing_param`。
- 内置引擎可被"替换"，但 `origin` 保持 `builtin`，且 `enabled=false` 可达（禁用）。删除内置 → `409 conflict`。
- **副作用**：写 `USER` 层配置 `plugins.core.search.engines`。

### 5.3 `DELETE /api/search/engines/{id}` — 删除用户引擎

- **响应**：`204`，无 body。
- `origin=builtin` → `409 conflict`（code `builtin_engine_immutable`，提示改用 `enabled=false`）。
- 未知 id → `404 unknown_engine`。

### 5.4 `POST /api/search/launch` — 拼接并打开

**请求体**：

```json
{ "engine_id": "intranet.sn", "values": { "host": "10.0.0.5", "sn": "AB12CD" } }
```

**响应 200**：`OpenResult` + 解析出的最终 URL：

```json
{ "ok": true, "kind": "url", "launched": "http://10.0.0.5/ssss?sn=AB12CD",
  "browser_id": "edge", "pid": 12347, "error": null,
  "url": "http://10.0.0.5/ssss?sn=AB12CD" }
```

- 校验顺序：引擎存在（404）→ 必填参数齐全（400 `missing_param`，`details.param`）→ `pattern` 匹配（400 `invalid_request`）→ URL 合法（400 `invalid_request`）。
- 值替换一律 URL 编码（`quote(safe="")`）；**禁止**直接字符串拼接。

---

## 6. 浏览器与扫描目录

### 6.1 `GET /api/browsers`

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `refresh` | `bool` | `false` | 强制重扫磁盘（默认缓存 10 分钟） |

**响应 200**：

```json
{
  "browsers": [
    {"id":"edge","name":"Microsoft Edge","family":"chromium",
     "executable":"C:\\…\\msedge.exe","version":"142.0.0.0",
     "is_default":true,"is_custom":false,"profile_dir":null}
  ],
  "system_default": "edge",
  "launcher_default": "system",
  "effective": "edge"
}
```

- `launcher_default` ∈ `"system"` ∪ `browsers[].id`；`effective` = 解析后的实际浏览器 id（可能为 `null`：系统无默认且未设置）。

### 6.2 `PUT /api/browsers/default` — 设置启动器默认

**请求体**（三选一）：

```json
{ "browser_id": "system" }
```
```json
{ "browser_id": "chrome" }
```
```json
{ "executable": "D:\\YoraH\\GoogleChromePortable\\chrome.exe", "name": "便携 Chrome" }
```

- 给 `executable`：先 `ctx.browsers.add_custom()`（重复路径返回既有 id），再设为默认。
- **响应 200**：同 §6.1 的响应体（设置后的最新快照）。
- **错误**：`executable` 不存在或不可执行 → `400 invalid_request`（`details.reason="not_executable"`）；未知 `browser_id` → `404`。
- **副作用**：写 `USER` 层 `plugins.core.browsers.launcher_default`。

### 6.3 `GET /api/folders` — 扫描根目录

**响应 200**：

```json
{ "roots": [{"path":"D:\\Desktop","label":null,"kinds":[],"depth":1,
             "enabled":true,"follow_symlinks":false,"extra":{}}],
  "roots_source": "user",
  "scan": {"watching": true, "watcher": "watchdog",
           "last": {"finished_at":"…","total":57,"duration_ms":412,"errors":[]}} }
```

- 目录不存在时**照常返回**（`enabled` 可为 true），但在 `scan.last.errors` 里可见 `not_found`。
- `roots_source` ∈ `defaults|profile|user|cli`：该配置最终来源层。

### 6.4 `PUT /api/folders` — 替换扫描根目录

**请求体**（**整段替换**，不是追加）：

```json
{ "roots": [{"path":"D:\\Desktop","kinds":["app","file"],"depth":1,"enabled":true}] }
```

- **响应 200**：`{ "roots": [...], "scan": <ScanResult> }` —— 写入并**同步完成一次扫描**后返回（扫描耗时超过 8s 则返回 `202` + `scan.pending=true`，前端改为轮询 `GET /api/items` 的 `generation` 变化或 `/api/health`）。
- 校验：`path` 非空；`depth` ∈ `-1..8`；`kinds` 全为合法枚举；重复 path 去重（保留首个）。
- **错误**：`400 invalid_request`（`details.field` 指出首个非法项）。
- **副作用**：写 `USER` 层 `plugins.folders.roots`；`emit("scan/started")` / `items/changed`；目录监听自动重启。

---

## 7. 插件与版本管理

### 7.1 `GET /api/plugins` — 插件清单

**响应 200**：

```json
{
  "launcher_version": "0.1.0",
  "plugins": [{
    "id":"baseui","name":"基础 UI","version":"0.8.1","description":"内置启动页",
    "author":"Lanyora","icon":"layout","priority":0,
    "provides":["webui"],"inject":["http","items","scanner","icons","themes","browsers","opener","tools.search"],
    "platforms":[],"requires_launcher":">=0.1.0","version_compatible":true,
    "state":"active","enabled":true,"required":true,"source":"builtin","module":"trellis.plugins.baseui",
    "load_order":9,
    "error":null,"overrides":[],"overridden_by":null,
    "overridden_keys":[],"winning_keys":["webui"],
    "config":{"density":"comfortable","show_system":true,"show_widgets":true,"grid_columns":0},
    "config_schema":{"type":"object","properties":{/*…*/},"additionalProperties":false},
    "config_layer":"user",
    "config_revision":"a1b2c3d4e5f60718",
    "diagnostics":[{"code":"W-AMBIGUOUS-PRIORITY","level":"warning","message":"…","details":{}}],
    "capabilities":["widgets","settings","themes","search"]
  }],
  "services": {
    "webui": {"key":"webui","winner":"baseui","candidates":[
      {"plugin_id":"baseui","priority":0,"load_order":9,"state":"active"},
      {"plugin_id":"acme.darkui","priority":1000,"load_order":12,"state":"overridden"}
    ]}
  },
  "counts": {"active":9,"overridden":1,"disabled":0,"failed":0,"waiting":0,
             "applying":0,"reloading":0},
  "disabled_revision": "9f8e7d6c5b4a3928"
}
```

- 排序：`load_order` 升序。
- `state` 严格取 7 值：`active` / `overridden` / `disabled` / `failed` / `waiting` /
  `applying` / `reloading`。`applying` 表示初次启用/激活的 `apply` 正在执行；`reloading`
  表示重载或保存配置触发的重新应用正在执行。二者是真实的瞬态，执行结束或失败后回到实际最终状态；
  插件列表、详情与 `plugin/state` 事件使用同一组状态值。
- `overrides` = 本插件覆盖掉的插件 id；`overridden_by` = 摘要胜者；`overridden_keys` / `winning_keys` 是逐键事实。
- `config` 是**当前生效值**（已脱敏 secret 字段为 `"***"`）。
- `config_revision` 是**只读内容版本**（生效 `plugins.<id>` 的 16 位内容哈希），用于写入 CAS：
  作为 `PUT /api/plugins/{id}/config` 的 `expected_revision`；内容不可读时为 `""`。
- `disabled_revision` 是**只读内容版本**（生效 `disabled` 并集排序后的 16 位内容哈希），
  用于 `POST /api/plugins/{id}/toggle` 的 `expected_revision`。
- 该端点是**只读快照**，不缓存：一次请求取一份不可变 Publication（Loader 公共状态 + 服务/选举），不受另一个插件卡住的 `apply()` 影响。

### 7.2 `POST /api/plugins/{id}/toggle` — 启用/禁用

**请求体**：

```json
{ "enabled": false }
```

可选乐观并发控制：`{ "enabled": false, "expected_revision": "9f8e7d6c5b4a3928" }`
（`expected_revision` 取自 `GET /api/plugins` 顶层 `disabled_revision`；**省略时行为与旧版完全一致**）。

**响应 200**（`ChangeResult`）：

```json
{ "plugin_id":"acme.darkui","applied":true,"state":"disabled",
  "restart_required":false,"restart_reason":null,
  "saved_path":"C:\\Users\\…\\Launcher\\launcher.local.yml",
  "warnings":[], "overrides":["baseui"], "error":null }
```

- 禁用胜出者 → `overrides` 报出新的胜者（上例：禁用 `acme.darkui` 后 `baseui` 重获 `webui`），**无需重启**。
- **`409 plugin_required`**（baseui 0.8.1）：**唯一启用的 `webui` 提供者不可停用**。停用它会让 `/`
  变成 `404`、窗口再无入口，只能改配置文件恢复。`details`：`plugin_id` / `reason`（`only_ui_provider`）/
  `hint`。替换 UI 的插件以更高 `priority` 覆盖后（两个提供者都启用），才允许停用旧 UI；本规则对
  `enable()` / `disable()` / `toggle()` 三条路径一致生效。
- 禁用必需插件（非 UI）：允许，但响应 `warnings` 追加 `"required plugin disabled"`，且状态可能使对应功能
  不可用（前端负责二次确认）。
- `400`：缺 `enabled`、`expected_revision` 不是字符串；未知 id → `404 unknown_plugin`；事务失败 → `200` + `applied=false` + `error`。
- **`409 config_conflict`**：传入的 `expected_revision` 与当前 `disabled_revision` 不一致（另一个请求先改了禁用集合）。
  错误信封 `details` 含 `plugin_id` / `expected_revision` / `current_revision`；本次**不落盘、不生效**，
  前端应重新 `GET /api/plugins` 后重试。
- **`503 plugin_write_busy`**：**该插件自己**的另一个写操作（保存配置、开关或重载）仍未结束，等待执行道
  接纳超过约 2 秒（同插件串行，不同插件互不阻塞）。本次**未落盘、未生效，也不会在稍后自动执行**；
  `details` 含被拒绝请求与当前占道者：

  ```json
  {
    "plugin_id": "acme.demo",
    "operation": "disable",
    "timeout_seconds": 2.0,
    "holder": {
      "plugin_id": "acme.demo",
      "operation": "set_config",
      "started_at": "2026-12-15T04:00:00Z",
      "state": "reloading"
    }
  }
  ```

  `plugin_id` / `operation` 是被拒绝的请求（`operation` 例如 `enable` / `disable` / `set_config` /
  `reload`）；`holder` 来自该插件执行道的只读快照，`operation` 为占用生命周期槽位的动作，
  `started_at` 为该动作被接纳并开始占用执行道的 UTC 时间，`state` 是同一时刻 `PluginRecord.state`
  的公开值（写操作执行中通常为 `applying` / `reloading`）。`details` 不含配置值、凭据或 traceback。
  前端应提示具体占道动作（如“插件 X 正在应用配置，请稍候”），不要自动重试；不会中断那个正在执行的操作。
- **校验顺序**：请求形状/类型（`400`）→ 未知插件（`404`）→ 最后 CAS（`409`）；
  因此"过期 revision + 未知插件"返回 `404` 而不是 `409`。

### 7.3 `PUT /api/plugins/{id}/config` — 整段替换配置

**请求体**：

```json
{ "config": { "density": "compact" } }
```

可选乐观并发控制：`{ "config": {...}, "expected_revision": "a1b2c3d4e5f60718" }`
（`expected_revision` 取自 `GET /api/plugins` 该记录的 `config_revision`；**省略时行为与旧版完全一致**，
即 last-write-wins）。

- **整段替换**：未提交的字段回落该插件 `Config` 的字段默认值（前端应 `GET /api/plugins` 取当前值 → 合并 → 提交完整对象）。
- **响应 200**（`ChangeResult`）：`restart_required=true` 时 `applied=false`、`restart_reason="field_restart_required"`，配置**已落盘**但未生效。
- **错误**：
  - `400 config_invalid`，`details.pointer` 指向 JSON Pointer（如 `/mode`）；**不落盘、不生效**。
  - **`409 config_conflict`**：传入的 `expected_revision` 与当前 `config_revision` 不一致（另一个请求先改了该插件配置）。
    错误信封 `details` 含 `plugin_id` / `expected_revision` / `current_revision`；本次**不落盘、不生效**，
    前端应重新 `GET /api/plugins` 后重试。
  - **`503 plugin_write_busy`**：**该插件自己**的另一个写操作仍未结束，等待执行道接纳超过约 2 秒。本次
    **未落盘、未生效，也不会在稍后自动执行**；`details` 与 §7.2 相同：被拒绝请求的 `plugin_id` /
    `operation` / `timeout_seconds`，以及执行道占道者 `holder`（`plugin_id` / `operation` /
    `started_at` / `state`）。此端点被拒绝的请求动作通常为 `set_config`；可稍后重试，不要自动重试。
  - **校验顺序**：请求形状/类型（`400`）→ 未知插件（`404`）→ 版本不兼容（`422`）→
    `config` 模型校验（`400 config_invalid`）→ 最后 CAS（`409`）。因此"过期 revision + 非法配置"
    返回 `400` 而不是 `409`（两者都不落盘）。
  - `422 incompatible`：插件版本 → 运行器不兼容。
  - `404 unknown_plugin`。
- **副作用**：写 `USER` 层 → 重载该插件（先 dispose 再 apply）→ 运行结果最终确定后发出 `config/changed`。
  重载失败时按 CAS 回滚配置且不发成功变更通知；`config/changed` 是异步控制事件，写接口返回不保证监听器已执行。

### 7.4 工作台 `/api/workbenches*`（内核管理面）

完整语义、清单格式、预检问题码和回滚边界见 [workbenches.md](workbenches.md)；这里只列 HTTP 形状。

- `GET /api/workbenches` → 200：
  `{"workbenches":[{"id","title","description","valid","issues":[{"code","message","details"}]}],
  "priority_overrides":{...},"state_issues":[...],"launcher_version":"..."}`。
  列表不返回配置值；单个坏预设只让该项 `valid=false`，不影响其他项。
- `GET /api/workbenches/{id}` → 200：单个 `WorkbenchSummary`；未知 id → `404 unknown_workbench`。
- `POST /api/workbenches/{id}/apply`，请求体省略或 `{}`；其他字段/非对象 → `400 invalid_request`。
  响应 200：

  ```json
  {
    "id": "coding", "applied": true, "success": true, "error": null,
    "rollback": {"attempted": false, "complete": true, "errors": []},
    "changes": {"enabled": [...], "disabled": [...], "configured": [...],
                "reloaded": [...],
                "priority": [{"plugin_id": "acme.workspace", "previous": null, "current": 900}]},
    "warnings": [], "reload_required": false, "reload_reasons": []
  }
  ```

  - 预检失败：200 + `applied=false` + `error.code="workbench_invalid"` +
    `error.details.issues`；零改动，`rollback.attempted=false`。
  - 执行失败：200 + `applied=false` + 具体 `error`；`rollback.complete`/`errors` 如实报告是否真的回滚。
  - `reload_required=true`（当前为 `webui` 胜者变化）时 UI 应刷新。
  - 未知 id → `404 unknown_workbench`；非法 id/体 → `400`；`409 config_conflict` 错误信封附
    `rollback`/`changes`；`503 plugin_write_busy`（工作台单飞锁或每插件执行道忙，`details` 保留
    `scope`/`operation`/`preset_id`/`holder` 及可能的 `rollback`）。

---

## 8. 主题与 UI 扩展槽

### 8.1 `GET /api/themes`

**响应 200**：

```json
{ "active": "default", "mode": "auto",
  "themes": [{
    "id":"default","name":"默认 · 暖纸","version":"0.1.0","author":"Lanyora",
    "modes":["light","dark"], "source":"builtin", "exists":true, "is_active":true,
    "preview": null, "background": null
  }] }
```

`background` 是 baseui 0.7.0 的 **additive** 字段：主题可选自带一张同源背景图（如
`"/assets/favicon.png"`，校验见 `ctx-contracts.md` §5.3），客户端用「用户导入 > 主题自带 > 无」的优先级
渲染；`null` 表示该主题没有自带背景。旧客户端忽略该字段即可。

### 8.2 `PUT /api/themes/active` — 切换

**请求体**：

```json
{ "theme_id": "yora.lastlight", "mode": "dark" }
```

- `mode` 可选；省略则保持当前模式偏好。
- **响应 200**：同 §8.1 的响应体（切换后快照）。
- **错误**：未知 `theme_id` → `404 unknown_theme`；`mode` 非法 → `400`；主题不支持该模式 → `400 invalid_request`（`details.supported`）。
- **副作用**：写 `USER` 层 `plugins.core.themes.active` / `.mode`；`emit("theme/changed")`。
  baseui 0.8.0 起主题只有这一个来源：它不再有自己的 `theme`/`mode` 配置，bootstrap 的顶层
  `theme`/`mode` 每次请求读 `ctx.themes`。旧的 `plugins.baseui.theme` / `plugins.baseui.mode`
  键仍被接受（避免旧 `launcher.local.yml` 启动失败）但值被忽略，首次加载记一条 warning。

### 8.3 `GET /api/webui/widgets` — widget 槽位

**响应 200**：

```json
{
  "capabilities": ["widgets","settings","themes","search"],
  "supported": true,
  "slots": ["workspace.cards","workspace.top","sidebar.bottom"],
  "widgets": [{
    "id":"acme.clock","title":"时钟","slot":"workspace.cards","order":100,
    "icon":null,"html":"<div class=\"clock\"></div>","es_module":"/assets/plugins/acme-clock.js",
    "api":"/api/plugins/acme.clock/now","props":{},"refresh_ms":1000
  }]
}
```

- 当前 `webui` 不声明 `widgets` capability → `supported=false`、`widgets=[]`、`200`（**不**报 500，前端据此隐藏槽位）。
- 排序：`(slot, order, id)`。
- `settings.panels` **不是** widget 槽位：设置扩展由 `GET /api/webui/settings` 的 `panels` 提供（§8.4），不属于 widget 槽位。

### 8.4 `GET /api/webui/settings` — 设置面板

**响应 200**：

```json
{ "supported": true, "panels": [{
    "id":"acme.settings","title":"Acme","order":100,"description":"…",
    "form_schema": {"type":"object","properties":{"enabled":{"type":"boolean"}}},
    "values": {"enabled": true},
    "api": "/api/plugins/acme/settings",
    "html": null, "es_module": null
  }] }
```

- `values` 是**当前生效值**；提交由面板自述的 `api` 端点处理（插件自己的路由，必须走 `ctx.http.router_for`）。

### 8.5 `/api/baseui/backgrounds` — 背景图导入与读取（baseui 提供，非 CORE）

外观设置里的「导入本地图片」走这里：浏览器端先把图片在 canvas 里缩到 ≤1920px 并压成 JPEG/PNG/WebP，
再把 base64 传给服务端；服务端按**内容寻址**落盘到 `<home>/plugin-data/baseui/backgrounds/<sha256前16位>.<ext>`，
同一份字节重复上传不重复写盘。这三条路由与 baseui 的页面路由同生命周期挂载（baseui 赢得 `webui`
选举时才存在），因此第三方 UI 不会继承。

#### 8.5.1 `POST /api/baseui/backgrounds` — 导入

**请求体**（`Content-Type: application/json`，必须带 `X-Trellis-Client`）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `content_type` | `string` | ✅ | `image/png` / `image/jpeg` / `image/webp`（大小写、`;charset=` 后缀自动归一） |
| `data` | `string` | ✅ | 上述请求体的 base64（标准字母表，带填充） |

**响应 201**：

```json
{ "id": "3f9c1a2b7d4e5061.png",
  "url": "/api/baseui/backgrounds/3f9c1a2b7d4e5061.png",
  "bytes": 419648, "content_type": "image/png" }
```

- `id` 唯一标识一份**字节内容**；同字节再传返回同一个 `id`（`deleted:true` 之前可重复使用）。
- **上限**：解码后 **10 MiB**（`BACKGROUND_MAX_BYTES`，baseui 0.8.1 起；此前 768 KiB）。
  §1 的 16 MiB 请求体上限正好容纳 10 MiB 文件 base64（~13.4 MiB）。客户端策略：文件 ≤10 MiB 且
  已是 PNG/JPEG/WebP 时**按原始字节上传**（不重压、不掉画质）；>10 MiB 才 canvas 降采样到 ≤1920px
  JPEG。超限时把 `details.max_bytes` 展示出来。
- **错误**：非法类型 / `data` 非 base64 / 空数据 / 超限 → `400 invalid_request`
  （`details.field` 指向 `content_type` 或 `data`；类型错误时 `details.allowed` 列出可用类型）；
  body 超过 16 MiB → `413 payload_too_large`（`details.limit`）；
  缺 CSRF 头 → `403 forbidden`；`GET` → `405 method_not_allowed`。
- **副作用**：写盘（原子替换：先写 `.<id>.tmp` 再 `os.replace`）；**不**改配置。引用关系由客户端随后
  通过 `PUT /api/plugins/baseui/config`（§7.3）写进 `background.image`。

#### 8.5.2 `GET /api/baseui/backgrounds/{background_id}` — 读取

- **响应**：`200`，媒体类型按扩展名（`.png` / `.jpg` / `.webp`）。
- **头**：`Cache-Control: public, max-age=31536000, immutable`（id 即内容哈希，天然不可变）。
- **错误**：`background_id` 不符 `^[0-9a-f]{16}\.(png|jpg|webp)$` → `400 invalid_request`；合法但不
  存在 → `404 not_found`（纯文本，不打 HTML）。

#### 8.5.3 `DELETE /api/baseui/backgrounds/{background_id}` — 删除

**响应 200**：`{ "id": "...", "deleted": true }`；文件已不在时 `deleted:false`（幂等，不报 404）。

- 非法 id → `400 invalid_request`；缺 CSRF 头 → `403 forbidden`。
- **生命周期**：baseui 启动时会 `prune`（删掉除「当前配置引用的那一张」以外的所有文件）；客户端替换背景
  成功后也应删旧图，避免 `plugin-data` 里堆积孤儿文件。**删除正在被配置引用的图会让 `/` 的背景变成
  404**——顺序必须是「先保存新配置，再删旧图」。

---

## 9. 系统状态

### 9.1 `GET /api/health` — 健康（内核提供，不可覆盖）

**响应 200**：

```json
{
  "status": "ok",
  "version": "0.1.0",
  "pid": 12345,
  "port": 47601,
  "uptime_s": 312,
  "readiness": {"http": true, "plugins": "settled"},
  "home_dir": "C:\\Users\\…\\.yora\\trellis",
  "data_dir": "C:\\Users\\…\\.yora\\trellis",
  "plugins_dir": "C:\\Users\\…\\.yora\\trellis\\plugins",
  "plugin_data_dir": "C:\\Users\\…\\.yora\\trellis\\plugin-data",
  "portable": false,
  "theme": "default",
  "counts": {"items": 57, "plugins":{"active":9,"overridden":1,"disabled":0,"failed":0,"waiting":0}},
  "scan": {"watching": true, "watcher": "watchdog", "last_finished_at": "2026-12-12T04:06:56Z"},
  "warnings": ["portable_dir_unwritable"]
}
```

- `home_dir` 是自包含 Home（默认 `~/.yora/trellis`）；`data_dir` 保留为**同值的兼容字段**（老客户端不受影响）；`plugins_dir` / `plugin_data_dir` 供 UI 的系统信息页展示。

- 永远 `200`（进程活着且能响应即为健康）；`status` ∈ `ok`（存在 `failed` 插件时为 `degraded`）。
- 启动完成前返回 `503 not_ready` + `{"status":"starting"}`；其它写端点还可能在该插件自己的写操作仍忙时返回 `503 plugin_write_busy`。
- 供外部脚本与 `shell` 探活；不得包含任何 secret。

### 9.2 `GET /api/events` — SSE 实时事件（可选，M2）

- 响应：`200 text/event-stream`，`Cache-Control: no-store`，`Connection: keep-alive`。
- 事件名与 payload 同 [ctx-contracts.md §14.3](ctx-contracts.md)，仅转发以下白名单：`items/changed`、`scan/started`、`scan/finished`、`theme/changed`、`plugin/state`、`service/elect`。
- 每 15s 发送注释行 `: ping` 保活；客户端断开即释放订阅。
- 未实现时该路由 404，前端必须（也必须能）用 2s 轮询 `/api/items` 降级——**轮询是基线，SSE 是优化**。

### 9.3 `POST /api/shell/open` — 打开 / 定位已知目录（内核提供，不可覆盖）

打开或定位 Home、数据目录、插件目录等**已知位置**。只接受枚举键，**不接受任意路径**：浏览器拿不到
"打开任意本地文件"的能力；插件若已知道具体目标，走 `ctx.require("paths")`（[ctx-contracts.md §13](ctx-contracts.md)）。

**请求体**：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `key` | `string` | ✅ | `home_dir` / `data_dir` / `plugins_dir` / `plugin_data_dir` / `config_file` / `log_file` |
| `action` | `"open"` \| `"reveal"` | ❌（默认 `open`） | `open` = 用系统默认程序打开；`reveal` = 在所属文件夹中定位（Windows 会选中该项） |

```json
{ "key": "plugin_data_dir", "action": "reveal" }
```

**响应 200**：

```json
{ "ok": true, "key": "plugin_data_dir", "action": "reveal", "path": "C:\\Users\\…\\.yora\\trellis\\plugin-data" }
```

- 目标不存在（典型：`config_file` 在首次保存配置前不存在）→ `404 target_missing`。
- 无桌面会话 / 文件管理器不可用 → `500 capability_unavailable`（客户端只做错误提示，不重试）。
- `key` 缺失 → `400 missing_param`；`key` 不在枚举内或 `action` 非法 → `400 invalid_request`
  （`details.allowed` 列出合法值）；未带 CSRF 头 → `403 forbidden`；`GET` → `405 method_not_allowed`。
- 桌面调用成功即返回 `200`；不等待外部程序退出。Windows `os.startfile` / `explorer /select,`，
  macOS `open` / `open -R`，Linux `xdg-open`。

### 9.4 `GET /api/jobs` — 受管后台任务快照（T2，内核提供，不可覆盖）

只读列出**当前挂载的插件激活**的受管任务（含最近已结束的记录）。数据来自 `ctx.job_registry`，
不阻塞任何任务的执行；任务名会出现在响应中，插件不得把 secret 放进 `name`。

**响应 200**：

```json
{
  "jobs": [
    {
      "id": "job-3",
      "plugin_id": "acme.fetch",
      "name": "fetch",
      "state": "running",
      "created_at": "2026-12-15T04:00:00Z",
      "started_at": "2026-12-15T04:00:00Z",
      "finished_at": null,
      "timeout_s": 5.0,
      "cancel_requested": false,
      "cancel_reason": null,
      "error": null
    }
  ],
  "counts": {
    "queued": 0,
    "running": 1,
    "succeeded": 0,
    "failed": 0,
    "cancelled": 0,
    "timed_out": 0
  }
}
```

- `state` 为 `queued` / `running` / `succeeded` / `failed` / `cancelled` / `timed_out`；
  `cancel_reason` 为 `user` / `timeout` / `plugin_unloaded` 或 `null`。完整语义与取消/超时边界见
  [ctx-contracts.md §1.5](ctx-contracts.md)。
- 每个插件激活保留最近最多 100 个已结束任务，活跃任务不裁剪；任务返回值不进入 HTTP。
  `error` 只含 `{code, message}`，不含 traceback。旧激活关闭后其作用域不再出现在列表中。
- 插件禁用/重载或内核关闭会取消并移除对应任务；`GET /api/jobs` 本身不触发取消或写操作。
- baseui 的“系统”视图读取此接口显示最小任务状态；第三方 UI 可忽略它，不影响插件 API。

---

## 10. UI 实现者备注

1. **前端状态来源唯一**：条目只读 `/api/items`，主题只读 `/api/theme.css`，不猜服务、不缓存跨会话数据。
2. **写操作必须带 `X-Trellis-Client`**，且 `Content-Type: application/json`。
3. **提交插件配置前先 GET**：配置是整段替换，缺字段会被默认值覆盖。
4. **错误展示**：按 `error.code` 分支，不要匹配 `message` 文本。
5. **降级路径**：`/api/webui/widgets` 的 `supported=false`、`/api/events` 404、`/api/theme.css` 404 都必须能正常运行。
6. **不要**在 UI 侧实现扫描、端口探测、单实例判断——那是内核的事。
7. **界面文案不承载技术细节**（baseui 0.7.0）：路径、CAS / revision、契约名称等只出现在本文件与
   `ctx-contracts.md`；UI 只留一句话人话说明，失败态才展示 `error.code` 作为排障入口。
8. 覆盖 `webui` 的插件必须实现 §2 中 4 条 CORE 路由 + `GET /`，并在 `apply` 时通过 `ctx.http.router_for(PLUGIN.id)` 挂载；启动器会校验并在缺失时记 `ui_contract_incomplete` 诊断（不阻塞启动，但 `/api/health.warnings` 可见）。

---

## 11. 变更记录约定

- 新增/修改路由必须在同一次提交内更新本文件与 `docs/architecture.md` 的事件表。
- 路由一旦发布视为兼容契约：破坏性变更需新路径版本（`/api/v2/...`）或新字段，不得改变既有字段语义。
- 每个端点在 `tests/test_http_contract.py` 有一条契约测试（状态码 + 关键字段存在性 + 错误码）。
