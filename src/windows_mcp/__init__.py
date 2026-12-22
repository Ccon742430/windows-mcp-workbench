"""Windows MCP Workbench."""

import os

# 在 FastMCP 首次导入前关闭版本查询与跟踪，显式设置的环境变量仍然优先。
os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
os.environ.setdefault("FASTMCP_TELEMETRY_MODE", "off")
