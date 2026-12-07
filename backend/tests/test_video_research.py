"""联网资料预处理：搜索类 MCP 的自动发现、调用与失败收敛。

模型与 MCP 连接全部打桩——这里验证的是「按快照找工具、把 CallToolResult
投影变成策划师读得懂的文本、各类失败给出可操作提示」，不产生真实网络调用。
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.entities import McpServer
from app.services.videos import research as research_module
from app.services.videos.research import (
    MAX_RESEARCH_CHARS,
    _extract_text,
    discover_search_tool,
    research_topic,
)

OWNER = 1
OTHER = 2


@pytest.fixture()
def engine(tmp_path):
    db_engine = create_engine(
        f"sqlite:///{tmp_path / 'research.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=db_engine)
    try:
        yield db_engine
    finally:
        db_engine.dispose()


@pytest.fixture()
def db(engine):
    maker = sessionmaker(bind=engine, future=True)
    session = maker()
    try:
        yield session
    finally:
        session.close()


def _server(
    db,
    *,
    owner_id: int = OWNER,
    name: str = "千帆搜索",
    enabled: bool = True,
    tested: bool = True,
    snapshot: list | None = None,
) -> McpServer:
    server = McpServer(
        owner_id=owner_id,
        name=name,
        transport="streamable_http",
        url="http://localhost:1/mcp",
        enabled=enabled,
        last_test_ok=tested,
        tools_snapshot=snapshot,
    )
    db.add(server)
    db.commit()
    return server


_SEARCH_SNAPSHOT = [
    {
        "name": "webSearch",
        "description": "联网搜索网页，返回标题与摘要",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }
]


# ---- 搜索源发现 -------------------------------------------------------------


def test_discover_finds_search_tool_from_snapshot(db):
    _server(db, snapshot=_SEARCH_SNAPSHOT)

    target = discover_search_tool(db, OWNER)

    assert target is not None
    assert target.tool_name == "webSearch"
    assert target.query_arg == "query"


def test_discover_matches_chinese_description(db):
    _server(
        db,
        name="内部工具集",
        snapshot=[{"name": "lookup", "description": "网页搜索与资讯检索", "input_schema": {}}],
    )

    target = discover_search_tool(db, OWNER)

    assert target is not None
    assert target.tool_name == "lookup"


def test_discover_reads_query_arg_from_schema(db):
    _server(
        db,
        snapshot=[
            {
                "name": "web_search",
                "description": "search the web",
                "input_schema": {"properties": {"q": {"type": "string"}}},
            }
        ],
    )

    target = discover_search_tool(db, OWNER)

    assert target is not None
    assert target.query_arg == "q"


def test_discover_skips_untested_disabled_and_empty_snapshot(db):
    _server(db, name="没测过", tested=False, snapshot=_SEARCH_SNAPSHOT)
    _server(db, name="停用了", enabled=False, snapshot=_SEARCH_SNAPSHOT)
    _server(db, name="空快照", tested=True, snapshot=[])

    assert discover_search_tool(db, OWNER) is None


def test_discover_ignores_non_search_tools(db):
    _server(
        db,
        snapshot=[
            {"name": "get_time", "description": "返回当前时间", "input_schema": {}}
        ],
    )

    assert discover_search_tool(db, OWNER) is None


def test_discover_is_owner_scoped(db):
    _server(db, owner_id=OTHER, snapshot=_SEARCH_SNAPSHOT)

    assert discover_search_tool(db, OWNER) is None


def test_discover_prefers_earliest_server(db):
    first = _server(db, name="先配的搜索", snapshot=_SEARCH_SNAPSHOT)
    _server(
        db,
        name="后配的搜索",
        snapshot=[
            {"name": "another_search", "description": "search", "input_schema": {}}
        ],
    )

    target = discover_search_tool(db, OWNER)

    assert target is not None
    assert target.server.id == first.id


# ---- 调用与结果投影 ----------------------------------------------------------


def test_extract_text_joins_text_blocks_only():
    result = {
        "is_error": False,
        "content": [
            {"type": "text", "text": "第一条结果"},
            {"type": "image", "data": "..."},
            {"type": "text", "text": "第二条结果"},
        ],
    }

    assert _extract_text(result) == "第一条结果\n\n第二条结果"


def test_research_topic_calls_mcp_with_query_and_returns_text(db, monkeypatch):
    _server(db, snapshot=_SEARCH_SNAPSHOT)
    calls = []

    async def fake_call(server, tool_name, arguments):
        calls.append((server.name, tool_name, arguments))
        return {
            "is_error": False,
            "content": [{"type": "text", "text": "热点背景资料正文"}],
            "structured_content": None,
        }

    monkeypatch.setattr(research_module, "call_server_tool", fake_call)

    text = asyncio.run(research_topic(db, OWNER, "  华强买瓜热点结构  "))

    assert text == "热点背景资料正文"
    assert calls == [("千帆搜索", "webSearch", {"query": "华强买瓜热点结构"})]


def test_research_topic_truncates_overlong_result(db, monkeypatch):
    _server(db, snapshot=_SEARCH_SNAPSHOT)

    async def fake_call(server, tool_name, arguments):
        return {"is_error": False, "content": [{"type": "text", "text": "字" * 7000}]}

    monkeypatch.setattr(research_module, "call_server_tool", fake_call)

    text = asyncio.run(research_topic(db, OWNER, "超长结果"))

    assert len(text) == MAX_RESEARCH_CHARS


def test_research_topic_rejects_empty_query(db):
    with pytest.raises(ValueError, match="想法"):
        asyncio.run(research_topic(db, OWNER, "   "))


def test_research_topic_without_search_server_has_actionable_error(db):
    with pytest.raises(ValueError, match="MCP"):
        asyncio.run(research_topic(db, OWNER, "随便搜点什么"))


def test_research_topic_turns_is_error_into_value_error(db, monkeypatch):
    _server(db, snapshot=_SEARCH_SNAPSHOT)

    async def fake_call(server, tool_name, arguments):
        return {"is_error": True, "content": [{"type": "text", "text": "配额超限"}]}

    monkeypatch.setattr(research_module, "call_server_tool", fake_call)

    with pytest.raises(ValueError, match="返回了错误"):
        asyncio.run(research_topic(db, OWNER, "查询"))


def test_research_topic_rejects_empty_text_result(db, monkeypatch):
    _server(db, snapshot=_SEARCH_SNAPSHOT)

    async def fake_call(server, tool_name, arguments):
        return {"is_error": False, "content": [{"type": "image", "data": "..."}]}

    monkeypatch.setattr(research_module, "call_server_tool", fake_call)

    with pytest.raises(ValueError, match="没有返回可用文本"):
        asyncio.run(research_topic(db, OWNER, "查询"))


def test_research_topic_wraps_connection_failure(db, monkeypatch):
    _server(db, snapshot=_SEARCH_SNAPSHOT)

    async def fake_call(server, tool_name, arguments):
        raise RuntimeError("连接被拒绝")

    monkeypatch.setattr(research_module, "call_server_tool", fake_call)

    with pytest.raises(ValueError, match="调用失败"):
        asyncio.run(research_topic(db, OWNER, "查询"))
