# Trellis · Python 微核底座

Trellis 是一个轻量的 Python 微核（microkernel）底座：内核很小，能力由插件一块块搭起来。

内核只负责启动、配置、加载插件和少量宿主服务，具体功能交给插件。每个插件只做一件事，并说明自己做什么、提供什么、依赖谁；缺了前置就等待，前置齐了再接上。你可以让 AI 按插件编写和工作，像叠积木一样组合能力，不需要理解程序内部拆了多少包、包之间怎么调用。

用插件而不是普通 Python 包来划分功能，不是为了更复杂，而是因为插件能把用途和关系写明：这块积木做什么、是谁的前置。

底座本身不内置业务；具体业务由下游整合包以插件形式提供。

## 插件能做什么

- **加功能**：一个网络请求工具、一项后台任务、一套自己的接口，都可以做成插件。
- **加界面**：往默认界面加主视图、设置分区或卡片，不用修改 UI 本体。
- **换能力**：整体替换默认 UI，或替换另一个插件提供的能力。
- **作为前置**：插件声明自己提供什么，别的插件声明依赖它；缺了就等待，齐了就接上。
- **放心启停**：每个插件可以单独配置、启用、停用、重载；停用或重载时，它注册的服务、接口、界面和后台任务一并收回。

内置的 `baseui` 是系统自带的基础 UI 插件，提供默认界面。它可以在不改 UI 本体的情况下被扩展，也可以被另一个 UI 插件整体覆写。详见 [docs/baseui.md](docs/baseui.md)。

## 安装与运行

需要 Python 3.10+。不指定 `--workspace` 时，默认工作空间是 `~/.yora/trellis`；启动不再询问目录（`--workspace` / `YORA_WORKSPACE` 仍可手动覆盖，旧版保存的 `~/.yora/trellis-location.txt` 仍兼容读取）。

```bash
# 基础依赖：只用浏览器界面
pip install -e .
# 需要原生窗口 / 托盘时再装可选依赖
pip install -e ".[desktop,tray]"

python -m trellis --port 47890
```

默认使用浏览器标签页。启用 pywebview 原生窗口：

```bash
python -m trellis --port 47890 --set plugins.shell.enabled=true
```

也可以在设置里打开“启用”后重启（不在命令行带 `--set`）。关闭原生窗口只会隐藏到托盘；托盘“打开启动页”唤回窗口，托盘“退出”或 macOS Cmd+Q 才结束进程。

## 文档

- [架构契约](docs/architecture.md)
- [基础 UI 插件 baseui](docs/baseui.md)
- [插件 API 与覆写机制](docs/plugin-api.md)
- [插件 SDK 与契约测试](docs/plugin-sdk.md)
- [插件教程](docs/plugin-tutorial.md)
- [`ctx` 服务契约](docs/ctx-contracts.md)
- [HTTP API 契约](docs/http-api.md)
- [工作台预设](docs/workbenches.md)
- [自动化验证](docs/verification.md)

## 许可

MIT。
