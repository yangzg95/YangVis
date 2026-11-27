"""MCP 集成端点：静态 Bearer 鉴权、4 个分镜工具与 streamable-http 协议冒烟。

分层与 test_characters.py 同一形状：

* 中间件只认 HTTP 头，不碰库；
* :class:`McpIntegrationService` 钉业务（owner 绑定、整包保存、不建 workflow_run）；
* 协议层用手工 JSON-RPC 打 ASGI 应用，验证 initialize/tools/list/tools/call 全链路，
  不依赖 mcp 客户端的 SSE 长连接处理（本端点开了 stateless + json_response）。
"""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.database import Base
from app.models.entities import SysUser, VideoProject, VideoShot, WorkflowRun
from app.services.mcp_integration.middleware import StaticBearerAuth
from app.services.mcp_integration.schemas import (
    CreateProjectInput,
    SaveStoryboardInput,
    StoryboardShot,
)
from app.services.mcp_integration.server import build_mcp_app
from app.services.mcp_integration.service import McpIntegrationService
from app.services.workflows.builtin import seed_builtin_workflows

settings = get_settings()
OWNER = 1
TOKEN = "test-secret-token"


def _shot(idx: int, *, scene_key: str = "办公室工位", dialogue: str = "") -> StoryboardShot:
    return StoryboardShot(
        duration_s=5,
        scene=f"第 {idx} 镜场景",
        scene_key=scene_key,
        camera="35mm 中景，缓慢右移",
        action="主体抬手示意",
        dialogue=dialogue or "同期进公司，人家升了组长，我还在改第三版 bug。",
        on_screen_text="同期不同命",
        image_prompt="27岁男性，黑框眼镜，深灰 Polo 衫，坐在工位敲键盘，冷白晨光，浅景深。",
        video_prompt="主体手指敲键盘，镜头缓慢右移，结束主体停手看屏幕。人物不说话，嘴唇保持闭合。",
    )


@pytest.fixture()
def maker(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mcp.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, future=True)
    with factory() as db:
        seed_builtin_workflows(db)
        db.add_all(
            [
                SysUser(id=OWNER, username="owner", password_hash="x", status=True),
                SysUser(id=2, username="disabled", password_hash="x", status=False),
            ]
        )
        db.commit()
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture()
def backend(maker):
    return McpIntegrationService(maker, OWNER)


# ---- owner 解析 -------------------------------------------------------------


def test_resolve_owner_variants(maker):
    assert McpIntegrationService.resolve_owner(maker, OWNER) == OWNER
    assert McpIntegrationService.resolve_owner(maker, None) is None
    # 不存在与被禁用都读作不可用。
    assert McpIntegrationService.resolve_owner(maker, 99) is None
    assert McpIntegrationService.resolve_owner(maker, 2) is None


# ---- 业务工具 ---------------------------------------------------------------


def test_create_project_without_workflow_run(backend, maker):
    result = backend.create_project(
        CreateProjectInput(idea="一句话想法", shots=[_shot(1), _shot(2, scene_key="会议室")])
    )
    assert result["ok"] is True
    project_id = result["data"]["project_id"]
    assert len(result["data"]["shots"]) == 2

    with maker() as db:
        project = db.get(VideoProject, project_id)
        assert project is not None
        assert project.title == "一句话想法"
        # start_run=False：不允许留下 pending 的脚本运行残档。
        runs = db.scalars(
            select(WorkflowRun).where(WorkflowRun.subject_ref == str(project_id))
        ).all()
        assert runs == []
        shots = db.scalars(
            select(VideoShot).where(VideoShot.project_id == project_id).order_by(VideoShot.sort_order)
        ).all()
        assert [shot.sort_order for shot in shots] == [1, 2]
        assert shots[0].start_s == 0 and shots[1].start_s == 5


def test_create_project_empty_keeps_no_shots(backend):
    result = backend.create_project(CreateProjectInput(idea="只有想法没有分镜"))
    assert result["ok"] is True
    assert result["data"]["shots"] == []


def test_save_storyboard_replaces_whole_set(backend, maker):
    created = backend.create_project(CreateProjectInput(idea="选题", shots=[_shot(1)]))
    project_id = created["data"]["project_id"]

    replaced = backend.save_storyboard(
        SaveStoryboardInput(
            project_id=project_id,
            shots=[_shot(1), _shot(2, scene_key="会议室"), _shot(3, scene_key="茶水间")],
        )
    )
    assert replaced["ok"] is True
    assert len(replaced["data"]["shots"]) == 3
    with maker() as db:
        rows = db.scalars(
            select(VideoShot).where(VideoShot.project_id == project_id)
        ).all()
        assert len(rows) == 3  # 旧的那一镜被整包替换，不是追加


def test_save_storyboard_without_gen_mode_falls_back_to_smart_default(backend, maker):
    created = backend.create_project(CreateProjectInput(idea="选题"))
    project_id = created["data"]["project_id"]

    saved = backend.save_storyboard(
        SaveStoryboardInput(project_id=project_id, shots=[_shot(1)])
    )
    assert saved["ok"] is True
    with maker() as db:
        shot = db.scalars(
            select(VideoShot).where(VideoShot.project_id == project_id)
        ).first()
        # MCP 未传 gen_mode（schema 默认 None）：无角色项目智能默认回首帧档。
        assert shot is not None and shot.gen_mode == "first_frame"


def test_save_storyboard_unknown_project_is_failed_envelope(backend):
    result = backend.save_storyboard(
        SaveStoryboardInput(project_id=9999, shots=[_shot(1)])
    )
    assert result["ok"] is False
    assert "不存在" in result["message"]


def test_get_and_list_storyboard(backend):
    created = backend.create_project(
        CreateProjectInput(idea="查分镜选题", title="查分镜项目", shots=[_shot(1)])
    )
    project_id = created["data"]["project_id"]

    listing = backend.list_projects(keyword="查分镜")
    assert listing["ok"] is True
    assert listing["data"]["total"] == 1
    assert listing["data"]["items"][0]["id"] == project_id

    detail = backend.get_storyboard(project_id)
    assert detail["ok"] is True
    assert detail["data"]["title"] == "查分镜项目"
    assert len(detail["data"]["shots"]) == 1
    shot = detail["data"]["shots"][0]
    assert shot["scene_key"] == "办公室工位"
    assert "image_prompt" in shot and "video_prompt" in shot

    assert backend.get_storyboard(9999)["ok"] is False


# ---- 鉴权中间件 -------------------------------------------------------------


async def _noop_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_bearer_middleware_rejects_and_passes():
    from starlette.testclient import TestClient

    # TestClient 同步驱动 ASGI，不需要项目引入异步 pytest 插件。
    wrapped = TestClient(StaticBearerAuth(_noop_app, TOKEN))
    # 无令牌与错令牌都是 401。
    assert wrapped.get("/mcp").status_code == 401
    wrong = wrapped.get("/mcp", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    ok = wrapped.get("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and ok.text == "ok"


# ---- 挂载开关与协议冒烟 ------------------------------------------------------


def test_allowed_hosts_keeps_loopback_and_appends_configured():
    from app.services.mcp_integration.server import _allowed_hosts

    empty = SimpleNamespace(MCP_SERVER_ALLOWED_HOSTS="")
    hosts = _allowed_hosts(empty)
    assert "127.0.0.1:*" in hosts and "localhost" in hosts

    configured = SimpleNamespace(
        MCP_SERVER_ALLOWED_HOSTS="yangvis.nanwa.xyz:*, yangvis.nanwa.xyz"
    )
    hosts = _allowed_hosts(configured)
    assert hosts[0] == "yangvis.nanwa.xyz:*"
    assert hosts[1] == "yangvis.nanwa.xyz"
    # 回环不被配置替换掉，本地调试通道始终保留。
    assert "127.0.0.1:*" in hosts
    # 去重：重复配置不产生重复项。
    dup = SimpleNamespace(MCP_SERVER_ALLOWED_HOSTS="localhost,localhost")
    assert _allowed_hosts(dup).count("localhost") == 1


def test_build_app_disabled_without_token():
    fake = SimpleNamespace(MCP_SERVER_TOKEN="", MCP_SERVER_OWNER_ID=OWNER)
    assert build_mcp_app(fake) is None


def test_build_app_disabled_with_bad_owner(monkeypatch, maker):
    fake = SimpleNamespace(MCP_SERVER_TOKEN=TOKEN, MCP_SERVER_OWNER_ID=99)
    monkeypatch.setattr("app.services.mcp_integration.server.SessionLocal", maker)
    assert build_mcp_app(fake) is None


def test_full_protocol_initialize_list_and_call(monkeypatch, maker):
    # build_mcp_app 默认从真实 SessionLocal 取库；指到测试工厂。
    monkeypatch.setattr("app.services.mcp_integration.server.SessionLocal", maker)
    fake_settings = SimpleNamespace(
        MCP_SERVER_TOKEN=TOKEN,
        MCP_SERVER_OWNER_ID=OWNER,
        # TestClient 的默认 Host 是 testserver，显式加进 DNS rebinding 白名单。
        MCP_SERVER_ALLOWED_HOSTS="testserver",
    )
    app = build_mcp_app(fake_settings)
    assert app is not None
    auth_app, _sub_app = app

    from starlette.testclient import TestClient

    # 进 with 让 lifespan 跑起来：streamable-http 的 session manager 要在
    # lifespan 里初始化 task group，裸 TestClient 打 /mcp 会报未初始化。
    with TestClient(auth_app) as client:
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

        def rpc(method: str, params: dict | None = None, call_id: int = 1) -> dict:
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": method,
                    "params": params or {},
                },
            )
            assert resp.status_code == 200, resp.text
            # stateless + json_response：响应体直接是 JSON（或 SSE 包裹的 JSON，取 data 行）。
            if resp.headers.get("content-type", "").startswith("text/event-stream"):
                line = next(line for line in resp.text.splitlines() if line.startswith("data:"))
                return json.loads(line[5:].strip())
            return resp.json()

        init = rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "probe", "version": "0"},
        })
        assert "result" in init and "serverInfo" in init["result"]

        listed = rpc("tools/list", call_id=2)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == {
            "list_video_projects",
            "get_storyboard",
            "save_storyboard",
            "create_video_project",
        }
        # input schema 是扁平顶层字段，不允许出现 payload 嵌套。
        save_tool = next(
            tool for tool in listed["result"]["tools"] if tool["name"] == "save_storyboard"
        )
        assert "project_id" in save_tool["inputSchema"]["properties"]

        called = rpc(
            "tools/call",
            {
                "name": "create_video_project",
                "arguments": {"idea": "协议冒烟选题", "shots": [_shot(1).model_dump()]},
            },
            call_id=3,
        )
        assert "result" in called
        content = called["result"]["content"][0]["text"]
        envelope = json.loads(content)
        assert envelope["ok"] is True
        assert envelope["data"]["project_id"] > 0

        # 无令牌打协议端点必须 401，进不了 JSON-RPC 层。
        denied = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert denied.status_code == 401


def test_mounted_under_parent_app_serves_requests(monkeypatch, maker):
    """线上挂法是 app.mount；Starlette 不跑 Mount 子应用 lifespan，
    父应用必须代为进入，否则请求一律 500（Task group is not initialized）。"""
    monkeypatch.setattr("app.services.mcp_integration.server.SessionLocal", maker)
    fake_settings = SimpleNamespace(
        MCP_SERVER_TOKEN=TOKEN,
        MCP_SERVER_OWNER_ID=OWNER,
        MCP_SERVER_ALLOWED_HOSTS="testserver",
    )
    built = build_mcp_app(fake_settings)
    assert built is not None
    auth_app, sub_app = built

    @contextlib.asynccontextmanager
    async def parent_lifespan(_: FastAPI):
        async with sub_app.router.lifespan_context(sub_app):
            yield

    parent = FastAPI(lifespan=parent_lifespan)
    parent.mount("/api/mcp-integration", auth_app)

    from starlette.testclient import TestClient

    with TestClient(parent) as client:
        resp = client.post(
            "/api/mcp-integration/mcp",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "mount-probe", "version": "0"},
                },
            },
        )
        assert resp.status_code == 200, resp.text
        assert "serverInfo" in resp.json()["result"]
