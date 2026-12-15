# 工作台预设（T6 控制面）

> 状态：后端/控制面与 baseui 界面入口均已实现。契约以本文件与
> [http-api.md](http-api.md) §7.4 为准。

工作台是**应用/内核控制面**能力，不是插件服务，也不在 `trellis.sdk` 导出面里：
内核不新增 `ctx.workbenches`，不修改 `PluginContext`、服务保留键或 WebUI 贡献协议。
baseui 等调用方只通过 HTTP `/api/workbenches*` 使用它。

实现位置：

- `src/trellis/services/workbenches.py`：清单解析/校验、批量应用、优先级覆盖、回滚与 HTTP 路由挂载；
- `src/trellis/kernel/context.py`：受现有 `ControlLock` 保护的 effective priority 覆盖表；
- `src/trellis/kernel/loader.py`：`apply_all` 排序使用 effective priority（运行时 enable/reload 不重排
  `load_order`）；配置层禁用不再烘进不可变 entry；
- `src/trellis/app.py`：在 discover/apply 之前加载状态，在 kernel 路由挂工作台 API；
- `src/trellis/plugins/baseui/web/js/settings/sections/workbenches.js`：baseui 设置窗口的
  「工作台」标签页（列表/详情/一键切换/错误与回滚展示）。

## 1. 文件与目录

- 预设：`<home>/workbenches/*.yml`，**一个文件一个预设**；`id` 必须与文件名 stem 完全一致。
- 没有目录或没有预设是合法启动状态，列表为空。
- 单个文件不可读、YAML 坏、schema 不合法或 id 不一致只让该项 `valid=false`，不影响其他项和应用启动。
- 状态：`<home>/workbench-state.yml`，只保存 effective priority override 表（不写 active preset、
  不写 launcher 的 `plugins.<id>`，也不与插件 Config 或配置 revision 混用）。

## 2. 清单格式（严格 Pydantic，`extra=forbid`，`schema_version: 1`）

```yaml
schema_version: 1
id: coding                    # 必须等于文件名 stem（coding.yml）
title: 编码
description: 可选说明
plugins:
  enable: [acme.workspace, acme.search]
  config:
    acme.search: {endpoint: "http://127.0.0.1:9000"}
  priority:
    acme.workspace: 900
services:
  required: [webui, tools.search]
```

- `plugins` 与 `services` 都可省略（空集合）；`title` 必填；未知字段是畸形清单。
- YAML 重复映射键会被拒绝（`duplicate_key`），不会被静默覆盖。
- `plugins.enable` 是**可选插件的完整期望集合**；没有 `disable` 字段，也没有自动 provider pin。
- required 插件（`DEFAULT_REQUIRED_IDS` 或配置 `plugins.<id>.required: true`）隐式属于期望集合，
  始终启用且不会被工作台停用；required 插件的配置/优先级键不需要再写进 `enable`。
- 所有期望启用的插件都必须已经安装/发现；不自动拉入 provider。所有 provider 都必须显式出现在
  `enable` 中（required 插件例外）。
- `plugins.config.<id>` 按现有 `plugins.<id>` 语义**整段替换**（未提交字段回落该插件 `Config` 默认值）；
  key 必须在期望集合内。清单未列出的插件配置保持原样。配置键在应用前用插件 `Config` 模型预检。
- `plugins.priority.<id>` 是该插件**所有** `provide` 的 effective priority override；key 必须在期望
  集合内（`kernel`/`app` 等内核保留 owner 不是插件，拒绝覆盖），值为 `-10_000..999_999`，
  `1_000_000`（内核保留）及非法类型/范围被拒绝。状态文件中的同名 key 同样拒绝。
- priority 是**完整覆盖表语义**：每次成功 apply 后当前 override 集合等于本预设的 `priority` 表；
  未列出的插件回到其 `PLUGIN.priority` 声明默认值，切换工作台不会残留上一个工作台的 override。
- 单插件多服务共享同一个 override：一个插件 `provide("a", ...)` 与 `provide("b", ...)` 都使用该插件的
  effective priority；不支持“单插件内按服务分别覆盖”。
- `services.required` 只做预检/最终约束，不自动启用提供者。每个插件 `inject` 的服务也必须由期望集合
  中的提供者满足（内核保留键由内核提供）；缺失时预检失败且零改动。
- 多个 provider 且 effective priority 可区分是允许的，按现有选举规则（priority DESC、load_order ASC）。
  **必需服务的顶优先级平局视为缺陷**（`required_service_tie`）。
- 不硬编码任何业务预设或业务插件名；required 集合来自 Loader/配置。

### 2.1 状态文件

```yaml
schema_version: 1
priority:
  acme.workspace: 900
```

成功 apply 后原子写入；失败时不写。文件损坏、类型非法或 `schema_version` 不匹配时，启动**不会失败**：
整份 override 忽略为空表、写 `workbench_state_invalid` 诊断，并在 `GET /api/workbenches` 的
`state_issues` 暴露。下一次成功 apply 会用新的完整 priority 表覆盖该文件。

启动顺序保证状态在 `discover`/`apply_all` 之前载入 `Context`，因此首次服务选举、`apply_all` 的
Loader 排序和插件 `provide` 都看到 effective priority。运行时 `enable`/`reload` 不重排 `load_order`；
工作台的批量切换按自身依赖顺序执行，并以 reload 让新覆盖进入选举。

## 3. 预检问题码（稳定）

| code | 含义 / 典型 details |
|---|---|
| `invalid_manifest` | YAML/schema 失败；`details.errors` 含 loc/msg/type，不含配置值 |
| `duplicate_key` | YAML 映射出现重复键 |
| `id_mismatch` | 清单 `id` 与文件名 stem 不一致；`declared_id` / `expected_id` |
| `duplicate_plugin_id` | `plugins.enable` 中重复插件 id |
| `duplicate_service_id` | `services.required` 中重复服务键 |
| `unknown_plugin` | 插件未安装/未发现；`plugin_id` / `field` |
| `plugin_not_enabled` | config/priority key 不在期望启用集合；`plugin_id` |
| `invalid_priority` | 非 int、越界或内核保留值；`plugin_id` / `priority`（或 `reason=kernel_reserved`） |
| `missing_provider` | 缺提供者；`service` / `required_by`（字符串数组，元素为需要该服务的插件 id 或 `"services.required"`）/ `candidates`（已知安装的候选提供者 id 数组） |
| `required_service_tie` | 必需服务顶优先级平局；`service` / `priority` / `providers` / `required_by`（字符串数组，元素语义同 `missing_provider`） |
| `dependency_cycle` | 期望集合的 `inject` 依赖成环；`plugins` |
| `config_invalid` | 清单配置未通过插件 `Config` 模型；`plugin_id` / `pointer` / `errors`（不含配置值） |
| `plugin_unavailable` | 发现但 import/`PLUGIN` 失败；`plugin_id` / `cause` / `message` |
| `plugin_disabled_by_layer` | 被 entry 或 DEFAULTS/PROFILE/CLI 禁用，无法由 USER 启用；`layers` |
| `unsupported_platform` / `incompatible` | 平台或 `requires_launcher` 门控不满足 |
| `file_unreadable` | 预设文件读取失败；`file` |

列表只返回 `id / title / description / valid / issues`，**不返回 config 值**（顶层额外返回
`priority_overrides`、`state_issues`、`launcher_version`）。

## 4. 应用顺序与失败回滚

应用持有**服务级单飞锁**；第二个并发 apply 立即得到 `503 plugin_write_busy`（`details.scope=
"workbench"`、`operation="apply"`、`preset_id`、`holder`），不会排队或稍后执行。单插件仍受原有
`PluginManager` 每插件执行道与 `PluginWriteBusyError` 语义约束。

通过预检后：

1. 快照 enabled/disabled、配置原文（含配置 revision）、priority override 表、服务胜者；
2. 设置新的 effective priority override 表（新增插件在 enable 前即生效）；
3. 按 `inject`/`provides` 拓扑顺序处理期望集合（provider → consumer）：禁用插件先写配置再启用，
   已挂载插件用 `set_config` 或 `reload` 让配置/优先级生效；等待中的依赖先由 provider 激活；
4. 按反向拓扑停用未被选中的 optional 插件（consumer → provider）；
5. 若停用旧 provider 导致消费者看到的胜者变化，reload 受影响的期望插件，避免持有旧服务引用；
6. 有截止时间地等待 active/overridden、未选中 optional 为 disabled、required 服务有胜者；超时或
   `failed`/`waiting`/`disabled` 都算失败；
7. 成功后原子写入状态文件。`reload_required=true` 目前表示 `webui` 胜者发生变化
   （`reload_reasons=["webui_winner_changed"]`），baseui 应提示/触发页面刷新。

执行过程中任何 `PluginManager` 写失败、结果不符合预期或最终校验失败都会进入**最佳努力回滚**：

- 恢复 priority override 表；
- 对本次写过的配置按 revision 做 CAS 恢复（发现更新的并发值就跳过并报告 `config_conflict`）；
- 恢复 enabled/disabled（重启用 provider 顺序、重禁用 consumer 顺序；disabled 列表使用滚动 revision）；
- 对仍挂载且受配置/优先级/挂载状态影响的插件 reload；
- 校验 enabled 与挂载状态是否真的回到快照。

回滚结果明确区分 `attempted` / `complete` / `errors[{step,code,message,plugin_id,details}]`。
**回滚失败、并发冲突、补偿时 busy 或最终状态不一致都不会伪装成成功**（`complete=false`）。
`ConfigConflictError` 走 `409` 错误信封（details 附带 rollback/changes）；`PluginWriteBusyError`
走 `503` 错误信封（若发生在中途，details 附带 rollback）。其余预检/执行失败返回 HTTP 200 +
`applied=false` + `error`（与插件 `ChangeResult` 一致），由 UI 展示 `error.details.issues`。

### 4.1 不承诺的边界

- 不承诺撤销插件 `apply()` 产生的外部副作用（网络、文件、子进程），也不强杀卡住的执行道线程；
- T1c 的“半挂载暂存/可放弃激活”仍暂缓：reload 是 break-before-make，apply 失败后旧实例不复活，
  工作台只能尝试用原配置重新 reload；
- 跨插件/跨资源不是强原子事务，也没有全局写锁：并发用户写可能让本次 apply/回滚得到
  `config_conflict`、`plugin_write_busy` 或 `rollback.complete=false`；
- 不保证回滚能恢复原本处于 `failed`/`waiting` 的插件的精确瞬态；状态不一致会被如实报告；
- 不实现预设编辑/创建、active pointer、漂移检测或插件版本锁定（T7）。

## 5. HTTP API

所有写端点经过现有 HTTP host 的 loopback/Origin/CSRF（`X-Trellis-Client`）和 JSON 守卫。未知 id →
`404 unknown_workbench`；非法 id/体 → `400 invalid_request`；`409 config_conflict`；忙 → `503
plugin_write_busy`。

### 5.1 `GET /api/workbenches`

```json
{
  "workbenches": [{
    "id": "coding",
    "title": "编码",
    "description": "",
    "valid": false,
    "issues": [{"code": "missing_provider", "message": "…",
      "details": {"service": "tools.search", "required_by": ["services.required"], "candidates": []}}]
  }],
  "priority_overrides": {"acme.workspace": 900},
  "state_issues": [],
  "launcher_version": "0.1.0"
}
```

### 5.2 `GET /api/workbenches/{id}`

返回单个 `WorkbenchSummary`（上表 `workbenches[]` 元素）；未知 id → `404 unknown_workbench`。

### 5.3 `POST /api/workbenches/{id}/apply`

请求体必须省略、为空对象 `{}`，其他字段 → `400 invalid_request`。

响应 200（无论成功还是普通失败都返回同一形状，用 `applied`/`success` 判断）：

```json
{
  "id": "coding",
  "applied": true,
  "success": true,
  "error": null,
  "rollback": {"attempted": false, "complete": true, "errors": []},
  "changes": {
    "enabled": ["acme.workspace"], "disabled": ["acme.search"],
    "configured": ["acme.search"], "reloaded": ["acme.workspace"],
    "priority": [{"plugin_id": "acme.workspace", "previous": null, "current": 900}]
  },
  "warnings": [],
  "reload_required": false,
  "reload_reasons": []
}
```

- 预检失败：`error.code="workbench_invalid"`，`error.details.issues` 为上面的 issue 列表，零改动，
  `rollback.attempted=false`。
- 执行失败：`error` 为具体错误（如 `plugin_apply`），`rollback.complete` 与 `errors` 表示是否真的
  恢复完成。
- 回滚失败时 `rollback.complete=false`，错误里带 step/plugin_id/code/message；不返回 `applied=true`。
- `changes` 记录本次正向已执行的步骤（即使随后被回滚），供 UI 解释。

## 6. baseui 界面入口

入口：设置窗口 →「插件与版本」→「工作台」子标签页
（`web/js/settings/sections/workbenches.js`）。不新增顶层视图、WebUI 槽位或 SDK 协议；
列表/卡片完全来自 `GET /api/workbenches`，不硬编码任何预设或插件名。

- 每个卡片展示 `title`、`id`、`description`、`valid`（可用/不可用）和 `issues`；无效项展示
  issue code/message 以及 `missing_provider` 的 `service` / `required_by` / `candidates`，
  切换按钮禁用。`state_issues`（例如 `workbench-state.yml` 损坏）在列表上方以
  `note note--warn` 警告展示，不影响其他项。
- 有效预设点「切换到此工作台」直接发一次 `POST /api/workbenches/{id}/apply`（空 `{}`），
  不需要逐个开关插件，也没有必经的二次确认；不把选择写入 localStorage。应用期间所有工作台
  切换按钮统一禁用（当前按钮显示「应用中…」），避免另一张卡片并发发起请求。
- 成功：重新读取列表、调用 `refreshShell()`，toast 提示成功并展示 `changes` 摘要；切回
  「插件」标签页会重新读取 `/api/plugins`。后端不保存 active preset/active pointer，界面也
  不伪造“当前工作台”选中态。若 `reload_required=true`（当前为
  `webui_winner_changed`），旧页面不显示最终成功，改为提示「正在刷新界面」并刷新页面，
  由新页面按实际状态重新加载。
- 预检/执行失败（HTTP 200 + `applied=false`）：在列表上方内联展示 `error.code`、
  `error.message`、`error.details.issues`，以及 `rollback.attempted` / `complete` /
  `errors` 和已执行的 `changes`；随后刷新工作台列表与插件状态。若失败结果同时
  `reload_required=true`（例如回滚不完整但 webui 胜者已变），同样提示「正在刷新界面」并
  刷新页面，不能只处理成功分支。
- `409 config_conflict`：内联展示错误与回滚信息并提示「已在别处修改」，刷新列表，不自动重放。
- `503 plugin_write_busy`：区分两类——
  - `details.rollback` 与 `details.changes` 都不存在：请求在开始前被工作台单飞锁或执行道拒绝，
    没有执行；复用 `explainWriteBusy` 在 toast 中说明占道的工作台/插件，列表保持原样。
  - 两者至少存在一个：apply 已在执行中遇到 lane busy，后端已尝试回滚并返回 rollback/changes。
    UI 不得显示「本次请求未执行」，而是保留 busy/holder 信息并走与失败相同的内联错误、
    `rollback.attempted/complete/errors`、`changes` 展示，同时刷新工作台列表与插件状态。
- 其他 HTTP/网络错误：内联错误 + toast；失败分支都按 `error.code` 判断，不匹配 message 文本。
