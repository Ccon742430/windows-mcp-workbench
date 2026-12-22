# Windows MCP Workbench

这是基于 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP/tree/a3d8e0160fd61d8f1002988333fd11c5ad71a639) 独立维护的衍生版。它让模型可以先定位某个窗口中的控件，再决定下一步。已知的短动作可以按帧执行，简单画面判断也可在本机完成。

[English](README.md) · [调用示例](EXAMPLES.md) · [版本差异](CHANGES.md) · [风险说明](SECURITY.md)

## 先试三个观察工具

使用 Windows 10 或 11 和 Python 3.14。在解压后的目录里用 PowerShell 新建独立环境。本项目沿用上游的 `windows_mcp` 导入名，两个版本请分开安装。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\windows-mcp-workbench.exe serve --help
(Resolve-Path .\.venv\Scripts\windows-mcp-workbench.exe).Path
```

把最后一行输出的绝对路径填到 MCP 客户端的命令栏，启动参数依次填 `serve`、`--transport`、`stdio`、`--tools`、`ControlStatus,ListWindows,Find`。需要 JSON 格式时可参照 [英文说明](README.md)。让客户端启动服务，确认只显示这三个工具。先在没有敏感内容的桌面上试用。

1. 用 `ListWindows` 加 `{"tabs":false}` 列出窗口。窗口标题也可能包含私人信息。
2. 确认窗口后，用 `Find` 在指定窗口中查按钮等控件。它支持名称、控件类型和自动化编号。默认只返回精简结果，显式传入 `compact=false` 才会额外查询普通控件的值。
3. 偶发输入占用时，可用一次 `ControlStatus` 加 `{"timeout":12}` 等待状态变化。用户主动接管后，需要等用户明确交还。不要按倒计时自动重试。

## 按任务增加能力

| 需求 | 需要额外启用的工具 | 使用边界 |
| --- | --- | --- |
| 操作指定控件 | Element | 先核对窗口、对象和当前状态 |
| 把一组已知步骤一次交给本机 | Batch 和每一步实际调用的工具 | 在首次失败处停止，前面步骤可能已生效 |
| 按时间控制组合键、拖动或滚动 | InputSequence | 1 至 64 帧，每帧至少 8 毫秒，设定总时长最多 5 秒 |
| 观察局部颜色、变化或图案 | Screenshot 和 VisualLoop | 先安装视觉依赖。默认 observe 只观察，act 另需 InputSequence 和目标窗口句柄 |

安装视觉依赖可用 `.\.venv\Scripts\python.exe -m pip install ".[vision]"`。坐标使用桌面物理像素，矩形不含右边缘和下边缘。目标失焦、用户接管或执行中断时，先检查现场，避免重复操作。

配置文件默认位于 `~/.windows-mcp-workbench/config.toml`，也会读取 `WINDOWS_MCP_*` 环境变量。未配置工具列表时只启用三个观察工具。**仅使用排除名单会从全部工具中扣除所列项**，可能同时启用命令行、文件读写、注册表和键鼠控制。建议明确列出允许的工具。

控制提示和接管机制有响应延迟。桌面操作可能产生实际后果，工具返回的内容可能被客户端发给模型。请只在授权设备上使用，保持本地连接，按需最小化读取范围。完整权属见 [MIT](LICENSE.md)、[Apache 2.0](LICENSE-APACHE-2.0) 与[第三方说明](THIRD_PARTY_NOTICES.md)。
