# 自动化验证

本地一键入口（T0 保护网）：

```bash
python scripts/verify.py
```

命令从仓库根目录运行，依次执行四道门：

1. `python -m pytest`
2. `python -m ruff check src tests scripts`
3. `python -m mypy`
4. 对所有 `src/**/*.js` 与 `src/**/*.mjs` 逐个执行 `node --check`

任一项失败，或任何工具缺失，命令都会返回非零。缺失工具会以 `MISSING` 明确打印；
不会把没有运行的检查写成 `PASS`。已经可用的检查仍会继续运行，方便一次看全问题。
脚本只负责检查，不安装工具，也不改文件。

开发工具缓存统一落在被 Git 忽略的 `tmp/` 下（ruff 的 `tmp/.ruff_cache`、mypy 的
`tmp/.mypy_cache`、coverage 的 `tmp/.coverage`）；pytest 的缓存提供器通过 `addopts` 中的
`-p no:cacheprovider` 关闭，不再生成 `.pytest_cache` 或根目录的 `pytest-cache-files-*`。
这些是本机可丢弃的缓存；仓库根目录不再生成 `.pytest_cache` / `.mypy_cache` / `.ruff_cache`。

## 准备环境

```bash
python -m pip install -e ".[dev]"     # pytest、ruff、mypy
```

另外安装 Node.js（语法检查与前端测试；运行时仍然零构建）。开发与验证使用 Python 3.10 / 3.12
和 Node 24；`pyproject.toml` 声明的最低 Python 版本是 3.10。前端测试工具是开发依赖，
清单在 `package.json` 与 `package-lock.json`。

T0 本地实测：Python 3.12.10、pytest 9.2.0、ruff 0.17.7、mypy 2.4.1、Node 24.22.1；
完整命令结果为 pytest **353 passed / 1 skipped**、ruff 通过、mypy 检查 45 个源文件
通过、19 个 JS 文件语法通过。那次 skip 是测试环境不允许创建 symlink，不是产品失败。
工具版本没有被精确锁定，`pip install -e ".[dev]"` 会安装依赖声明允许的当前版本；
上游工具新增规则时以本地验证输出为准。

T1b 本地实测（2026-12-15，同一命令与工具）：pytest **365 passed / 1 skipped**、ruff 通过、
mypy 检查 48 个源文件通过、19 个 JS 文件语法通过；skip 仍是 symlink 权限用例。
T1b 并发测试只使用 `threading.Event` / `Barrier` 与带截止时间的 join/等待，不使用 `sleep`
赌时序。

T2 本地实测（2026-12-15，同一命令与工具）：pytest **370 passed / 1 skipped**、ruff 通过、
mypy 检查 49 个源文件通过、19 个 JS 文件语法通过；skip 仍是 symlink 权限用例。T2 的隔离/取消
测试使用 Event、带截止时间的 join 与任务状态等待；超时用例使用短真实 deadline 验证协作超时，
不使用 `sleep` 赌线程先后。

T3 本地实测（2026-12-15，同一命令与工具）：pytest **371 passed / 1 skipped**、ruff 通过、
mypy 检查 49 个源文件通过、19 个 JS 文件语法通过（全量门禁约 88.66s）；skip 仍是 symlink 权限用例。
T3 的 busy/状态测试在启动完成后再武装 Event 门，使用带截止时间的线程 join 与执行道/任务状态等待，
不使用 `sleep` 赌线程先后。baseui 的动作到文案分支已实现并通过 JS 语法门禁；真实浏览器点击验收由
下文 T4b 的 busy toast 用例覆盖。

T4a 本地实测（2026-12-15，同一命令与工具）：pytest **373 passed / 1 skipped**、ruff 通过、
mypy 检查 49 个源文件通过、19 个 JS 文件语法通过（全量门禁约 88.34s）；skip 仍是 symlink 权限用例。
默认 UI 资源已归 `baseui` 插件包，`tests/test_packaging.py` 覆盖 baseui 自己的源码、wheel 资源目录
和 PyInstaller `sys._MEIPASS` 三种解析路径；测试不实际构建 wheel / PyInstaller 产物。

T4b 本地实测（2026-12-15，Windows，Python 3.12.10，Node 24.22.1，Playwright Chromium
160.0.8195.19）：Python 全量门禁由固定验收子 Agent 执行一次，pytest **373 passed / 1 skipped**
（89.15s）、ruff 通过、mypy 检查 49 个源文件通过、19 个 JS 文件语法通过、退出码 0；Node 单测
**21 passed**；`npm test` 的 Playwright E2E **5 passed**（约 8.3s）；`npm ci` 干净安装通过。
固定验收子 Agent 的受限会话无法派生 Playwright worker（`spawn EPERM`，0 个 E2E 用例执行），
E2E 在具备浏览器/进程权限的本地环境中运行通过。

## 插件 SDK 与契约测试（T5）

T5 新增稳定导入面 `trellis.sdk`、不依赖 pytest 的测试工具 `trellis.testing`
（`PluginHarness` / `HttpClient` / `HttpResult`）、示例插件 `examples/plugins/fetch/`、
模板 `templates/plugin/` 与教程 [plugin-tutorial.md](plugin-tutorial.md)。新增/相关定向测试：

```bash
python -m pytest tests/test_sdk_surface.py tests/test_testing_kit.py tests/test_plugin_tutorial.py \
  tests/test_plugin_template.py tests/test_kernel.py tests/test_jobs.py tests/test_plugin_isolation.py \
  tests/test_loader_override.py tests/test_webui.py tests/test_packaging.py
python -m pytest templates/plugin
```

覆盖要点：

- `tests/test_sdk_surface.py`：`trellis.sdk.__all__` 精确集合、每个导出与规范来源是同一对象、内部对象未泄漏、协议签名引用的 DTO/错误均导出、`PluginConfig` 拒绝未知字段、公开枚举/错误层级；
- `tests/test_testing_kit.py`：harness 的加载/激活、配置写入临时 USER 层、服务可见、回环 HTTP/CSRF、版本不兼容/apply 失败、导入失败真实错误、非法插件 id 拒绝、禁用-启用-重载、`load_many` 批量加载与覆盖链/服务身份、并发后台任务、短超时、`assert_clean`、WebUI 宿主与关闭后线程停止；
- `tests/test_plugin_tutorial.py`：真实加载 `examples/plugins/fetch/`，用本地 loopback HTTP 验证成功拉取、默认 5 秒超时、短超时/失败、协作取消、禁用后服务/路由/任务/线程清理，以及模板可加载；
- `templates/plugin`：模板自带的通用契约测试（从插件源码读取 `PLUGIN.id`/服务键/`ROUTE`），根测试集因 `testpaths = ["tests"]` 不会重复收集，需显式运行；用户复制改名后仍保留该测试即可；
- `tests/test_plugin_template.py`：仓库根测试，在临时副本上验证模板复制、改名、服务键/路由修改和包内相对导入，不改动仓库模板，也不把 meta-test 放进模板目录。

harness 的 HTTP 只绑定 `127.0.0.1` 随机端口，插件/配置/Home 都在临时目录；测试用例使用 loopback，
测试工具自身不发起外网请求（但不阻止被测插件联网）。超时用例使用缩短后的配置（不会等满默认 5 秒），
并发/时序使用轮询、`Event` 与带截止时间的等待。`docs/plugin-sdk.md` 记录 SDK 导入面、测试工具 API、
0.x 兼容线与弃用策略；模板/示例/文档只存在于源码仓库，不随 wheel 分发。

T5 定向实测（2026-12-15，Windows，Python 3.12.10）：上面第一个命令的 10 个测试文件
**234 passed / 1 skipped**（skip 仍是既有 symlink 权限用例），`templates/plugin` **1 passed**；
针对改动的 ruff（`src/trellis/sdk`、`src/trellis/testing`、`src/trellis/kernel/plugin.py`、
`tests/support.py`、新增测试、示例与模板）通过，mypy（SDK/testing/plugin）通过。未运行全量
`scripts/verify.py`。

## 工作台预设（T6 后端/控制面）

T6 后端新增 `src/trellis/services/workbenches.py`、清单/状态文件支持、`/api/workbenches*` 路由和
[workbenches.md](workbenches.md)；T5 的 `trellis.sdk` 导出面保持不变。定向测试命令：

```bash
python -m pytest tests/test_workbenches.py tests/test_workbench_http.py \
  tests/test_loader_override.py tests/test_plugin_write_busy.py tests/test_http_core.py \
  tests/test_directory_plugins.py tests/test_sdk_surface.py tests/test_testing_kit.py \
  tests/test_config.py tests/test_config_concurrency.py
```

覆盖要点：

- `tests/test_workbenches.py`：坏文件/坏 YAML/重复键/重复 id/id mismatch 隔离；完整集合停用未列 optional、
  required 隐含且不可停用；缺 provider 的 `required_by`/`candidates` 与零改动预检；必需服务顶优先级
  平局；多个可区分 provider 正常选举；拓扑启停顺序与配置应用；priority override 的选举/记录/持久化/
  切换清除/单插件多服务共享；Loader 在启动状态覆盖下的排序；配置/优先级/启停失败的 best-effort 回滚、
  回滚失败不再伪装成功；回滚 reload 抛出 busy/`TrellisError`/其他异常时记录 rollback error 且不丢失原错误；
  `kernel`/`app` 保留 owner 的 priority override 在 Context、清单与状态文件三处都被拒绝；DEFAULTS/
  PROFILE/CLI 低层禁用不可被 USER/工作台重新启用；insert `disabled` 与 required 保护；服务级单飞锁
  busy；webui 胜者变化 `reload_required`；
- `tests/test_workbench_http.py`：`GET /api/workbenches`（坏文件隔离、不泄露配置值）、`GET` 详情、
  `POST apply` 成功/预检失败、未知 id 404、非法 id/请求体 400、缺 CSRF 403、启动时被 USER 禁用的插件
  可被工作台重新启用、损坏 `workbench-state.yml` 时应用仍启动并可成功 apply、并发 apply 的 503
  `plugin_write_busy` 与 holder 细节、并发配置修改触发的 409 `config_conflict` 与 rollback/changes；
- 既有相关回归：Loader 排序/门控、插件写 busy/覆盖链、HTTP 核心与 `/api/plugins`、目录插件、SDK 与
  测试工具、配置与并发 CAS。这些测试只使用 Event/条件等待与短 deadline，不使用 sleep 赌线程时序；
  回滚测试用真实 `PluginManager`/`ConfigService`/`Loader` 写路径与可控失败插件。

T6 定向实测（2026-12-15，Windows，Python 3.12.10，pytest 9.2.0）：上述 10 个测试文件
**191 passed**；针对改动文件运行 ruff 通过，mypy 检查 55 个源文件通过。未运行全量
`scripts/verify.py` 或全量 pytest（按 T6 分工只跑相关门禁）。
工作台回滚是 best-effort：不承诺外部副作用、卡住执行道线程、T1c 半挂载/先撤后装的旧实例复活或跨资源
强原子性；这些边界与状态文件损坏行为在 [workbenches.md](workbenches.md) 与测试中明确记录。

## 工作台设置界面（T6 baseui 前端）

入口为设置 →「插件与版本」→「工作台」。前端只通过 `/api/workbenches*` 读取预设并执行
一次 `POST .../apply`；实现位于 `src/trellis/plugins/baseui/web/js/settings/sections/workbenches.js`
（由 `plugins.js` 作为子标签页接入，`api.js` 提供封装，`settings.css` 复用现有卡片/徽标/note 样式）。
列表/卡片展示标题、描述、valid 与 issues；缺 provider 时显式展示 service/required_by/candidates，
无效项按钮禁用；`state_issues` 以警告条展示。失败内联展示 error.code/message、issues 与
`rollback.attempted/complete/errors`；409 提示刷新，503 复用 `explainWriteBusy`，`reload_required`
提示正在刷新并刷新页面（旧页面不显示最终成功）。

定向验证（2026-12-15，Windows，Node 24.22.1，Playwright Chromium）：

- `npm run test:unit`：35 passed（含工作台列表/空态、无效项与缺失 provider 明细、字符串
  `required_by`、列表加载失败与重试、按钮/节级 busy 禁用、apply 单次 POST 与成功后列表/插件页
  刷新、预检/执行失败与回滚、409、未执行与“中途 503 已回滚”两类 503、失败且
  `reload_required` 时刷新页面、慢标签页请求不覆盖当前内容）；
- `npx playwright test`：8 passed（含 3 个 workbench E2E：无效项展示、两套有效预设一键切换并
  改变 `/api/plugins` 状态、可用但 apply 失败的预设展示具体错误码/回滚信息并验证回滚后插件启停
  状态恢复）。工作台 E2E 使用独立 worker-scoped 的 `workbenchServer` fixture 与临时 Home，预设
  文件由 `tests/frontend/e2e/fixtures.mjs` 的 `WORKBENCH_FILES` 写入，不影响基础 baseui spec 的
  共享服务器；fixture 启动失败分支也清理临时 Home。
- 测试期间使用仓库 `tmp/ms-playwright` 与 `tmp/npm-cache`（`PLAYWRIGHT_BROWSERS_PATH` /
  `npm_config_cache`），未依赖系统 Home 或外网业务服务。

## 前端自动化（T4b）

前端测试由 Node 24 运行，不引入运行时构建步骤：

```bash
npm ci
npx playwright install chromium     # 首次运行浏览器 E2E 前安装浏览器
npm test
```

`npm test` 依次运行：

1. `npm run test:unit` — `node --test` + jsdom：
   - `api.js` 的请求头/CSRF/CAS、错误 envelope、`network_error`、`isConflict`/`isWriteBusy`、
     `explainWriteBusy` 与 `explainError` 分支；
   - `contract.js` 的座位声明/注册/投影、disposer、`whenSeat`、teardown 与冻结 façade；
   - `contrib.js` 的版本握手、缺失/失败模块错误卡、`apply` 失败回滚、成功装载与错误卡重试；
   - 插件设置分区的状态标签/排序、唯一 `webui` 提供者锁定、toggle 的 `disabled_revision` CAS
     与 busy 提示；工作台标签页的列表/空态、无效项与缺失 provider 明细、按钮禁用与 busy、
     一键 apply（单次 POST）、成功刷新、预检/执行失败与回滚、409/503、`reload_required`。
2. `npm run test:e2e` — Playwright（Chromium）：
   - 每个 worker 启动自己的 Python 启动器与临时 Home，目录插件作为测试夹具；
   - 覆盖首页加载、系统视图挂载与后台任务渲染、设置四个分区的挂载、插件配置保存、插件启停、
     主题与模式切换、贡献失败卡片、失败插件卡片，以及“503 `plugin_write_busy` → 具体 busy toast”；
   - 工作台 spec 使用独立的 `workbenchServer` fixture 与临时 Home：fixture 写入两套可用预设、
     一个缺 provider 的无效预设和一个 apply 失败示例，验证列表/无效项、两套预设一键切换并实际
     改变 `/api/plugins` 启用状态，以及失败内联错误/回滚信息。

Node 单测使用 `--test-isolation=none` 以避免测试运行器再派生进程（在本仓库受限制的本地
沙箱中也能运行）。`tests/frontend/e2e/fixtures.mjs` 通过文件描述符
写启动器日志，测试结束删除临时 Home。Playwright E2E 需要启动沙箱外的工作进程与浏览器；
在禁止派生进程的环境里会在 worker 启动阶段报 `spawn EPERM`（这是环境限制，不是断言失败），
应在正常权限的本地环境运行。

## 仍需人工或后续任务覆盖

- **浏览器自动化边界**：T4b 覆盖关键回归路径；视觉观感、复杂拖拽、真实浏览器扩展/宿主
  差异、桌面尺寸下的视觉检查仍需人工点检。Playwright 使用无头 Chromium，不替代真实桌面观感。
- **原生桌面能力**：托盘、原生窗口、系统打开/定位、单实例交互以及真实 Windows /
  macOS 桌面环境中的行为，不能由当前的无头检查完整覆盖。
- **打包与实际启动**：现有测试验证的是打包约定与 baseui 资源解析分支，不构建 wheel /
  PyInstaller 产物，也不启动冻结程序；产物级验证仍待后续任务和人工验收。
- **可选依赖**：本地验证只安装核心依赖和开发工具，不安装 `.[all]`。pytest 中因缺少
  可选平台能力或环境权限而跳过的用例会在总结里列出，但不会让命令失败。

## 与人工验收的分工

自动门禁负责“代码和契约没有明显回归”；人工验收负责真实浏览器观感、真实桌面
交互、安装/升级体验和最终发布判断。T4b 的前端自动化落地后，这份人工清单仍不能省略。
