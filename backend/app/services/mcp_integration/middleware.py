"""MCP 集成端点的静态 Bearer 鉴权（纯 ASGI 中间件）。

不走 :func:`app.deps.require_user` 的原因：MCP 客户端是程序化 agent，不持有
用户登录态 JWT（12 小时过期，没法写进长期配置），这里与 App 通知令牌
（``NOTIFY_APP_TOKEN``）同一模式——一个写在服务端环境变量里的静态密钥，
绑定到固定 owner 账号。

纯 ASGI 而不是 Starlette ``BaseHTTPMiddleware``：被包的是 FastMCP 自己的
Starlette 子应用，里面有 SSE 流式响应与 lifespan，最小化的内层中间件不引入
额外的请求体包装，对流式传输最安全。
"""
from __future__ import annotations

import json
import secrets
from typing import Any, Awaitable, Callable

from starlette.responses import Response

ASGIApp = Callable[[dict, Callable, Callable], Awaitable[None]]


class StaticBearerAuth:
    """校验 ``Authorization: Bearer <MCP_SERVER_TOKEN>``，不符一律 401。"""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        # 比较走 compare_digest：配置串本来就是高熵随机串，时序侧信道信息量
        # 很低，但该用恒定时间比较的地方就不留捷径。
        self._token = token.encode("utf-8")

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            # lifespan 等非 HTTP 事件直接放行，否则子应用起不来。
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode("latin-1")
        presented = auth[len("Bearer ") :].encode("utf-8") if auth.startswith("Bearer ") else b""

        if not presented or not secrets.compare_digest(presented, self._token):
            await self._reject(scope, receive, send)
            return
        await self._app(scope, receive, send)

    async def _reject(self, scope: dict, receive: Callable, send: Callable) -> None:
        # JSON-RPC 风格的错误体：MCP 客户端与浏览器调试都能直接读出原因。
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32001, "message": "invalid or missing bearer token"},
                "id": None,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        response = Response(
            content=body,
            status_code=401,
            media_type="application/json",
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)
