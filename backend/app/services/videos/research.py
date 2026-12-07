"""联网资料预处理：用用户配置的搜索类 MCP 服务，在策划步之前收集实时资料。

与 :mod:`app.services.videos.hotspot` 同一范式：功能侧在工作流开跑前做一次
确定性外部调用，把结果快照进本次 ``workflow_run.inputs``，策划师只面对文本、
不直接碰任何工具。区别是热点分析看视频抽帧，这里看搜索结果文字——它解决
「想法里点了某个热门视频/近期事件，模型只能拿训练旧印象编」的问题。

搜索源不内置：系统不绑定任何搜索厂商，按 MCP 服务连通测试时落下的工具快照
``tools_snapshot`` 自动发现搜索类工具（千帆 web-search-mcp-server 的
``webSearch`` 即命中），没配或没测通就明确报错，不静默假装联网。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.entities import McpServer
from app.services.mcp.tools import call_server_tool

logger = logging.getLogger("yangvis.videos.research")

# 注入创作卡输入的资料上限：与热点分析同一档，再长只会把有用内容挤出上下文。
MAX_RESEARCH_CHARS = 6000
# 搜索词上限取主流搜索 API 的通用窗口，超长截尾而不是让上游拒掉。
MAX_QUERY_CHARS = 128

# 工具名或描述命中其中任一 token 即认定为搜索工具（名字统一小写后比较）。
_SEARCH_TOKENS = ("search", "搜索")
# 搜索词入参名的优先顺序：不同 MCP 的字段名可能不同，按快照 schema 现取。
_QUERY_ARG_CANDIDATES = ("query", "q", "keyword", "keywords", "search_query")


@dataclass(frozen=True)
class SearchTool:
    """一次搜索调用的寻址信息：哪个 MCP 服务的哪个工具。"""

    server: McpServer
    tool_name: str
    query_arg: str


def _query_argument(tool: Dict[str, Any]) -> str:
    """从工具快照的 input_schema 里确定搜索词字段名，取不到就回落 ``query``。"""
    props = ((tool.get("input_schema") or {}).get("properties")) or {}
    if not isinstance(props, dict):
        return "query"
    for candidate in _QUERY_ARG_CANDIDATES:
        if candidate in props:
            return candidate
    return next(iter(props), "query")


def discover_search_tool(db: Session, owner_id: int) -> Optional[SearchTool]:
    """在本人启用且测通的 MCP 服务里，按工具快照找第一个搜索类工具。

    只认 ``last_test_ok=True`` 且带快照的服务：没测过连通的服务运行时大概率
    也连不上，提前排除才能在创建项目时给出可操作的指引。多个候选时取最早
    配置的（id 最小），行为稳定可预期。
    """
    servers = list(
        db.scalars(
            select(McpServer)
            .where(McpServer.owner_id == owner_id, McpServer.enabled.is_(True))
            .order_by(McpServer.id)
        ).all()
    )
    for server in servers:
        if not server.last_test_ok or not isinstance(server.tools_snapshot, list):
            continue
        for tool in server.tools_snapshot:
            if not isinstance(tool, dict):
                continue
            name = str(tool.get("name") or "").lower()
            desc = str(tool.get("description") or "").lower()
            if any(token in name or token in desc for token in _SEARCH_TOKENS):
                return SearchTool(
                    server=server,
                    tool_name=str(tool.get("name") or ""),
                    query_arg=_query_argument(tool),
                )
    return None


def _extract_text(result: Dict[str, Any]) -> str:
    """把 CallToolResult 投影里的文本块拼成一段；非文本块（图片/资源链接）忽略。"""
    parts = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n\n".join(parts)


async def research_topic(db: Session, owner_id: int, query: str) -> str:
    """执行一次联网搜索，返回截长后的资料文本。

    所有失败都收敛成 :class:`ValueError` 中文人话，由 ``run_script`` 的既有
    失败路径落到运行行上——与热点抽帧失败同口径，不留 pending 死运行。
    """
    keyword = (query or "").strip()
    if not keyword:
        raise ValueError("联网查资料需要先填写想法，系统会把想法作为搜索词")
    keyword = keyword[:MAX_QUERY_CHARS]

    target = discover_search_tool(db, owner_id)
    if target is None:
        raise ValueError(
            "没有找到可用的联网搜索服务：请到「模型与集成 → MCP 服务」"
            "添加并测通一个搜索类 MCP（如千帆 web-search-mcp-server），"
            "或关掉本项目的「联网查资料」"
        )

    logger.info(
        "web research via mcp: owner=%s server=%s tool=%s query=%r",
        owner_id,
        target.server.name,
        target.tool_name,
        keyword,
    )
    try:
        result = await call_server_tool(
            target.server, target.tool_name, {target.query_arg: keyword}
        )
    except Exception as exc:  # noqa: BLE001 - 连接/协议错误统一转成可操作提示
        raise ValueError(
            f"联网搜索调用失败（MCP 服务「{target.server.name}」）：{str(exc)[:200]}"
        ) from exc

    if result.get("is_error"):
        raise ValueError(
            f"联网搜索工具返回了错误（MCP 服务「{target.server.name}」），"
            "请在 MCP 服务页查看该工具的测试结果"
        )
    text = _extract_text(result)
    if not text:
        raise ValueError(
            f"联网搜索没有返回可用文本（MCP 服务「{target.server.name}」），"
            "请换个说法或更换搜索服务后重试"
        )
    return text[:MAX_RESEARCH_CHARS]
