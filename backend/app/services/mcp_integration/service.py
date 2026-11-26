"""MCP 工具的核心逻辑：不依赖 MCP SDK，只做 owner 绑定与 VideoService 复用。

拆出这一层的理由与路由层相同：MCP 协议（FastMCP 工具注册、JSON-RPC 信封）
与业务规则是两件事，后者已经全部沉淀在 :class:`VideoService`。这里只负责
开会话、把入参模型翻译成 service 调用、把 ``LookupError``/``ValueError``
收敛成统一的 ``{"ok": False}`` 信封——外部 agent 拿到中文原因就能改参数重试，
不必解析 Python 异常类型。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session, sessionmaker

from app.models.entities import SysUser
from app.services.mcp_integration.schemas import (
    CreateProjectInput,
    SaveStoryboardInput,
    StoryboardShot,
)
from app.services.videos import VideoService

logger = logging.getLogger("yangvis.mcp_integration")

# 回读分镜时只带业务字段：作业状态、指针 id 对外部 agent 写分镜没有用处，
# 少回一层嵌套，tools/call 的 JSON 体积也小。
SHOT_FIELDS = (
    "id",
    "sort_order",
    "duration_s",
    "scene",
    "scene_key",
    "camera",
    "action",
    "dialogue",
    "on_screen_text",
    "image_prompt",
    "video_prompt",
    "gen_mode",
    "material_ids",
)


class McpIntegrationService:
    """以固定 owner 身份读写短视频项目的 MCP 工具后端。

    ``session_factory`` 注入而不是直接 import ``SessionLocal``：测试库与线上库
    各有各的工厂，协议层测试用内存/临时 SQLite 工厂即可，不碰真实数据库。
    """

    def __init__(self, session_factory: sessionmaker, owner_id: int) -> None:
        self._factory = session_factory
        self._owner_id = owner_id

    @classmethod
    def resolve_owner(
        cls, session_factory: sessionmaker, configured_owner: Optional[int]
    ) -> Optional[int]:
        """启动期校验令牌绑定的账号：未配置/不存在/被禁用都返回 None。

        端点挂载只发生一次，配置错误在启动时暴露成「端点不存在」，比每次
        工具调用报 500 更容易定位（与 App 静态令牌端点 404 的降级口径一致）。
        """
        if not configured_owner:
            return None
        with session_factory() as db:
            user = db.get(SysUser, int(configured_owner))
        if user is None or not user.status:
            logger.warning(
                "mcp integration disabled: owner %s missing or disabled", configured_owner
            )
            return None
        return int(user.id)

    def _service(self, db: Session) -> VideoService:
        return VideoService(db, self._owner_id)

    def list_projects(self, keyword: str = "", limit: int = 50) -> Dict[str, Any]:
        keyword = (keyword or "").strip()[:128]
        limit = max(1, min(int(limit or 50), 200))
        with self._factory() as db:
            rows = self._service(db).list_projects(keyword=keyword)[:limit]
            items = [
                {
                    "id": row.id,
                    "title": row.title,
                    "platform": row.platform,
                    "character_ids": list(row.character_ids or []),
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }
                for row in rows
            ]
        return {
            "ok": True,
            "message": f"共 {len(items)} 个项目",
            "data": {"items": items, "total": len(items)},
        }

    def get_storyboard(self, project_id: int) -> Dict[str, Any]:
        with self._factory() as db:
            service = self._service(db)
            try:
                project = service.get_project(int(project_id))
            except LookupError as exc:
                return self._fail(str(exc))
            detail = service.to_detail(project)
            shots = [
                {field: getattr(shot, field) for field in SHOT_FIELDS}
                for shot in detail.shots
            ]
        return {
            "ok": True,
            "message": f"项目 {project_id} 当前 {len(shots)} 镜",
            "data": {
                "project_id": detail.id,
                "title": detail.title,
                "idea": detail.idea,
                "character_ids": list(detail.character_ids or []),
                "shots": shots,
            },
        }

    def save_storyboard(self, payload: SaveStoryboardInput) -> Dict[str, Any]:
        shot_dicts = [shot.model_dump() for shot in payload.shots]
        with self._factory() as db:
            service = self._service(db)
            try:
                # 先确认项目在本账号名下，不存在直接给 404 语义而不是静默建空项目。
                service.get_project(payload.project_id)
                service.save_shots(payload.project_id, shot_dicts)
                saved = service.to_detail(service.get_project(payload.project_id)).shots
            except LookupError as exc:
                return self._fail(str(exc))
            except ValueError as exc:
                return self._fail(str(exc))
            summary = [
                {"id": row.id, "sort_order": row.sort_order, "duration_s": row.duration_s}
                for row in saved
            ]
        logger.info(
            "mcp save_storyboard: owner=%s project=%s shots=%s",
            self._owner_id,
            payload.project_id,
            len(summary),
        )
        return {
            "ok": True,
            "message": f"已整包保存 {len(summary)} 镜，旧镜头不在数组中的已删除",
            "data": {"project_id": payload.project_id, "shots": summary},
        }

    def create_project(self, payload: CreateProjectInput) -> Dict[str, Any]:
        with self._factory() as db:
            service = self._service(db)
            try:
                # MCP 自带分镜入库：不建 workflow_run，避免留下永远 pending 的残档。
                project = service.create_project(
                    title=payload.title,
                    platform=payload.platform,
                    idea=payload.idea,
                    duration_s=payload.duration_s,
                    requirement=None,
                    style=None,
                    params=None,
                    character_ids=[str(item) for item in payload.character_ids],
                    start_run=False,
                )
                shot_summary: List[Dict[str, Any]] = []
                if payload.shots:
                    service.save_shots(
                        project.id, [shot.model_dump() for shot in payload.shots]
                    )
                    shot_summary = [
                        {"id": row.id, "sort_order": row.sort_order, "duration_s": row.duration_s}
                        for row in service.to_detail(project).shots
                    ]
            except ValueError as exc:
                return self._fail(str(exc))
        logger.info(
            "mcp create_project: owner=%s project=%s shots=%s",
            self._owner_id,
            project.id,
            len(shot_summary),
        )
        return {
            "ok": True,
            "message": (
                f"项目已建（id={project.id}），写入 {len(shot_summary)} 镜，"
                "未触发内置脚本生成"
            ),
            "data": {
                "project_id": project.id,
                "title": project.title,
                "character_ids": list(project.character_ids or []),
                "shots": shot_summary,
            },
        }

    @staticmethod
    def _fail(message: str) -> Dict[str, Any]:
        """业务失败信封：HTTP/MCP 调用本身成功，失败原因留给 agent 读后自纠。"""
        return {"ok": False, "message": message, "data": None}


# 便于协议层与测试引用的工具函数类型别名。
SessionFactory = Callable[[], Session]
