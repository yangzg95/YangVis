"""FastMCP 工厂：把短视频分镜能力注册成 4 个 MCP 工具并挂静态 Bearer 鉴权。

工具函数刻意用**扁平参数**而不是整个 pydantic 模型：FastMCP 对模型参数会
多包一层 ``{"payload": {...}}``，外部 agent 容易漏包；扁平签名生成的 input
schema 顶层就是业务字段，pydantic 校验仍按注解逐元素生效。

传输选 stateless + json_response：线上单 worker 部署，无 session 亲和问题，
服务重启也不会让客户端手里的 Mcp-Session-Id 失效；简单请求-响应工具不需要
SSE 长连接，纯 JSON 响应对各类 MCP 客户端兼容性最好。
"""
from __future__ import annotations

import logging
from typing import List, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from app.config import Settings, get_settings
from app.database import SessionLocal
from app.services.mcp_integration.middleware import StaticBearerAuth
from app.services.mcp_integration.schemas import (
    CreateProjectInput,
    SaveStoryboardInput,
    StoryboardShot,
)
from app.services.mcp_integration.service import McpIntegrationService

logger = logging.getLogger("yangvis.mcp_integration")

SERVER_NAME = "yangvis-video"

# 白名单为空时的安全默认：只放行本机回环（带端口通配与不带端口各一份）。
# MCP 1.30 默认开启 DNS rebinding 防护且 allowed_hosts 空即全拒，不给默认值
# 的话反代后面的合法 Host（yangvis.nanwa.xyz）与本地调试地址都会吃 421。
_LOOPBACK_HOSTS = [
    "localhost",
    "localhost:*",
    "127.0.0.1",
    "127.0.0.1:*",
    "[::1]",
    "[::1]:*",
]


def _allowed_hosts(settings: Settings) -> list[str]:
    configured = [item.strip() for item in settings.MCP_SERVER_ALLOWED_HOSTS.split(",") if item.strip()]
    # 回环始终保留：配置项是「追加对外域名」而不是替换本地调试通道。
    return list(dict.fromkeys([*configured, *_LOOPBACK_HOSTS]))


_INSTRUCTIONS = """\
yangvis 短视频分镜工具集，所有工具以服务端绑定的固定账号身份操作。
分镜硬契约：单镜 4-15 秒；中文口播约 4.5 字/秒，dialogue 字数≈duration_s×4.5；
同一角色跨镜的 image_prompt 人物锚点原样复用；scene_key 相邻同场景必须完全相同；
提示词里不写画幅参数，不出现工牌、姓名牌、品牌 logo；无台词镜头在 video_prompt
写明「人物不说话，嘴唇保持闭合」。save_storyboard 是整包替换，旧镜头不在数组里
即删除，调用前可先 get_storyboard 回读。"""


def build_mcp_app(
    settings: Optional[Settings] = None,
) -> Optional[tuple[StaticBearerAuth, Starlette]]:
    """按配置构建 MCP ASGI 应用；未启用或绑定账号无效时返回 ``None``（不挂载）。

    返回 ``(对外 ASGI 应用, FastMCP 子应用)``：StreamableHTTP 的 session
    manager 只在子应用自己的 lifespan 里创建 task group，而 Starlette 的
    ``Mount`` 不会执行子应用 lifespan，必须由父应用代为进入，否则每个请求
    都会抛 ``RuntimeError: Task group is not initialized`` 并变成 500。
    """
    settings = settings or get_settings()
    token = settings.MCP_SERVER_TOKEN.strip()
    if not token:
        # 默认关闭：没有显式配令牌就不该存在一个裸奔的写入端点。
        return None

    owner_id = McpIntegrationService.resolve_owner(
        SessionLocal, settings.MCP_SERVER_OWNER_ID
    )
    if owner_id is None:
        logger.warning("mcp integration not mounted: MCP_SERVER_OWNER_ID invalid")
        return None

    backend = McpIntegrationService(SessionLocal, owner_id)
    hosts = _allowed_hosts(settings)
    mcp = FastMCP(
        SERVER_NAME,
        instructions=_INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        # MCP 1.30 默认开 DNS rebinding 防护、白名单空即全拒；回环常驻，
        # 对外 Host 走 MCP_SERVER_ALLOWED_HOSTS 追加。
        transport_security=TransportSecuritySettings(allowed_hosts=hosts),
    )
    logger.info("mcp integration allowed hosts: %s", hosts)

    @mcp.tool()
    def list_video_projects(keyword: str = "", limit: int = 50) -> dict:
        """列出本账号的短视频项目（id、标题、平台、角色组），用于查 project_id。

        Args:
            keyword: 标题模糊搜索关键词，留空返回全部。
            limit: 最多返回条数，1-200，默认 50。
        """
        return backend.list_projects(keyword=keyword, limit=limit)

    @mcp.tool()
    def get_storyboard(project_id: int) -> dict:
        """读取一个项目的完整分镜（含每镜两套提示词与场景标识），改稿前先回读。

        Args:
            project_id: 短视频项目 id。
        """
        return backend.get_storyboard(int(project_id))

    @mcp.tool()
    def save_storyboard(project_id: int, shots: List[StoryboardShot]) -> dict:
        """整包保存分镜到指定项目：数组即全量镜头，不在数组里的旧镜头会被删除，
        时间轴按数组顺序重算。只写分镜文本，不触发任何模型调用。

        Args:
            project_id: 目标短视频项目 id（先用 list_video_projects 查）。
            shots: 完整分镜，1-12 镜，按播放顺序排列。
        """
        return backend.save_storyboard(
            SaveStoryboardInput(project_id=int(project_id), shots=list(shots))
        )

    @mcp.tool()
    def create_video_project(
        idea: str,
        title: Optional[str] = None,
        platform: str = "douyin",
        duration_s: Optional[int] = None,
        character_ids: Optional[List[str]] = None,
        shots: Optional[List[StoryboardShot]] = None,
    ) -> dict:
        """新建短视频项目，可选随项目直接整包写入分镜。带 shots 时不触发内置脚本
        生成工作流、不产生对话模型计费；不带则只建空项目，页面上仍可手动生成脚本。

        Args:
            idea: 一句话想法/选题。
            title: 项目标题，留空从 idea 掐前 24 字。
            platform: 发布平台，douyin / kuaishou / other 之一。
            duration_s: 成片目标总时长，5-60 秒。
            character_ids: 项目角色组的人物库 id（字符串），最多 3 个。
            shots: 可选完整分镜，给了就随项目一起写入。
        """
        return backend.create_project(
            CreateProjectInput(
                idea=idea,
                title=title,
                platform=platform,  # type: ignore[arg-type]
                duration_s=duration_s,
                character_ids=list(character_ids or []),
                shots=list(shots) if shots is not None else None,
            )
        )

    sub_app = mcp.streamable_http_app()
    return StaticBearerAuth(sub_app, token), sub_app
