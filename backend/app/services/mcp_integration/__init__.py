"""把短视频分镜能力暴露给外部 AI agent 的 MCP 集成端点。

与 :mod:`app.services.mcp`（yangvis 作为 MCP **客户端**去连外部工具服务）
方向相反：本包把 yangvis 自己的 VideoService 包成一个 streamable-http
MCP server，外部 agent（Claude Code、Cursor 等）凭静态 Bearer 令牌连接后，
可以直接把生成好的分镜整包存进库里，不必再走页面手工粘贴。

模块分工：

* :mod:`app.services.mcp_integration.schemas` —— MCP 工具的入参模型，
  Field 描述就是给外部 agent 的分镜契约；
* :mod:`app.services.mcp_integration.service` —— 不依赖 MCP SDK 的核心
  逻辑（会话工厂 + owner 绑定 + VideoService 复用），测试直接测它；
* :mod:`app.services.mcp_integration.middleware` —— 静态 Bearer 鉴权的
  纯 ASGI 中间件；
* :mod:`app.services.mcp_integration.server` —— FastMCP 工厂与工具薄封装。
"""
from __future__ import annotations

from app.services.mcp_integration.server import build_mcp_app

__all__ = ["build_mcp_app"]
