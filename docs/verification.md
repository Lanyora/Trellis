# 自动化验证

本地一键入口（仓库根目录）：

```bash
python scripts/verify.py
```

依次执行四道门：

1. `python -m pytest`
2. `python -m ruff check src tests scripts`
3. `python -m mypy`
4. 对所有 `src/**/*.js` 与 `src/**/*.mjs` 逐个执行 `node --check`

任一项失败，或任何工具缺失，命令都会返回非零。缺失工具会以 `MISSING` 明确打印，
不会把没有运行的检查写成 `PASS`；已经可用的检查仍会继续运行。脚本不安装工具，也不改文件。

开发工具缓存统一落在被 Git 忽略的 `tmp/` 下（ruff 的 `tmp/.ruff_cache`、mypy 的
`tmp/.mypy_cache`、coverage 的 `tmp/.coverage`）；pytest 的缓存提供器通过 `addopts` 中的
`-p no:cacheprovider` 关闭。

## 准备环境

```bash
python -m pip install -e ".[dev]"                  # pytest、ruff、mypy
python -m pip install -e ".[desktop,tray]"   # 真实窗口/托盘验证所需（可选）
```

另外安装 Node.js（语法检查与前端测试；运行时仍然零构建）。`pyproject.toml` 声明的最低版本是
Python 3.10；开发与验证使用 Python 3.12 和 Node 24。前端测试工具是开发依赖，清单位于
`package.json` 与 `package-lock.json`。

## 测试分层

- **Python**：`pytest` 覆盖内核、配置、插件生命周期/隔离、HTTP 安全与路由、WebUI、工作台、
  主题、Shell/Tray 行为、SDK 导出面、测试工具、模板与教程。
- **前端单测**：`npm run test:unit`，使用 `node:test` + jsdom，覆盖请求封装、贡献协议、
  插件配置页与工作台页面。
- **前端 E2E**：`npm run test:e2e`，Playwright + Chromium，每个 worker 启动真实 Python
  应用与临时工作空间；首次运行前执行 `npx playwright install chromium`。
- **打包约定**：`tests/test_packaging.py` 验证 baseui 资源在源码、wheel 与 PyInstaller
  `sys._MEIPASS` 三种形态下的解析分支；不实际构建产物。

`scripts/verify.py` 只包含上面的 Python 门禁与 JS 语法检查，不运行前端测试、模板自带测试、
wheel/PyInstaller 构建或真实桌面交互。按需补充：

```bash
python -m pytest templates/plugin
npm ci
npm test
```

## 常用定向验证

```bash
python -m pytest tests/test_shell_plugin.py tests/test_tray_plugin.py
python -m pytest tests/test_workspace_layout.py tests/test_config.py
python -m pytest tests/test_kernel.py tests/test_loader_override.py tests/test_http_core.py
python -m pytest tests/test_webui.py tests/test_workbench_http.py tests/test_workbenches.py
```

## 环境限制与人工验收

- 受限沙箱可能禁止派生子进程或加载真实 WebView2：Playwright 可能报 `spawn EPERM`，原生窗口
  可能初始化失败。这些是环境限制，应在正常权限的本地桌面环境复验。
- 真实托盘图标、原生窗口关闭到托盘、托盘唤回、macOS Cmd+Q、系统文件管理器打开等桌面行为，
  需要 Windows/macOS 真机点检。
- wheel / PyInstaller 产物启动、真实安装升级体验与视觉观感不在这套自动化里；发布前按需补做。
- 测试工具自身不访问外网；仓库测试使用 loopback 服务与短超时，不依赖外部网络。
