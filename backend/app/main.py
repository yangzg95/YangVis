"""yangvis 的 FastAPI 应用入口。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from app.bootstrap import (
    bootstrap_admin,
    create_tables,
    migrate_schema,
    prune_app_messages,
    prune_notify_logs,
    prune_workflow_runs,
    reset_stale_jobs,
    seed_agents,
    seed_workflows,
    validate_local_tools,
    validate_settings,
    verify_clock_agreement,
)
from app.config import get_settings
from app.errors import BusinessError
from app.models.schemas import APIResponse
from app.routers import (
    agents,
    ai_gateway,
    ai_gateway_openai,
    app_messages,
    auth,
    characters,
    chat,
    dashboard,
    devtools,
    interview,
    jobs,
    knowledge,
    materials,
    mcp,
    memory,
    netdisk,
    note,
    notify,
    ops,
    ops_files,
    resume,
    resume_builder,
    settings as settings_router,
    slides,
    tools,
    users,
    videos,
    workflows,
    writing,
)
from app.services.media import jobs as media_jobs
from app.services.notify.app_stream import app_stream
from app.services.notify.hooks import bind_notify_loop, unbind_notify_loop
from app.services.publish.runner import reset_stale_on_startup as reset_stale_publish_jobs

logger = logging.getLogger("yangvis")

settings = get_settings()

_log_level = getattr(logging, settings.LOG_LEVEL.upper(), None)
if not isinstance(_log_level, int):
    # 配置写错（比如 "inf"）不至于让服务起不来，回退 INFO。
    _log_level = logging.INFO
logging.basicConfig(level=_log_level, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# FastMCP 的 streamable-http session manager 只在子应用 lifespan 里创建 task
# group，而 Starlette 的 Mount 不会执行子应用 lifespan；由父应用代为进入，
# 否则所有通过鉴权的 MCP 请求都会 500（Task group is not initialized）。
# 真正的子应用在下方 build_mcp_app() 之后赋值，这里按调用时解析。
_mcp_sub_app = None


@contextlib.asynccontextmanager
async def _mcp_lifespan() -> AsyncIterator[None]:
    if _mcp_sub_app is None:
        yield
        return
    async with _mcp_sub_app.router.lifespan_context(_mcp_sub_app):
        yield


# 启动与关停挂在 lifespan 上；`@app.on_event` 是 FastAPI 已经弃用的旧写法。
# 这个函数必须定义在 FastAPI(...) 之前——lifespan 是构造参数，不是装饰器。
@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    notify_loop = asyncio.get_running_loop()
    bind_notify_loop(notify_loop)
    # 每步单独记失败：裸 traceback 看不出死在哪一步。
    for step_name, step in (
        ("validate_settings", lambda: validate_settings(settings)),
        ("create_tables", create_tables),
        # 应用侧与 MySQL 侧两套时钟一旦错开，同一行的时间列会自相矛盾且没人报错，
        # 所以建完表立刻实测一次（只喊 ERROR，不因时区问题拒启）。
        ("verify_clock_agreement", verify_clock_agreement),
        ("migrate_schema", migrate_schema),
        # 迁移之后校验本地工具注册表：坏工具名/重名/docstring 不合规启动即失败。
        ("validate_local_tools", validate_local_tools),
        ("bootstrap_admin", lambda: bootstrap_admin(settings)),
        ("seed_agents", seed_agents),
        ("seed_workflows", seed_workflows),
        ("reset_stale_jobs", reset_stale_jobs),
        # 成片合成跑在请求级后台任务里，重启会把中途的 publish_job 丢下：
        # 在这儿收成明确的失败，否则它会永久占着「该项目正在合成」的位子。
        ("reset_stale_publish_jobs", reset_stale_publish_jobs),
        # 清理放在收尾之后：遗留的 running 先变成失败，才谈得上按窗口删。
        ("prune_workflow_runs", prune_workflow_runs),
        # 通知发送留痕的清理：与上面两个没有顺序依赖，纯归类放最后。
        ("prune_notify_logs", prune_notify_logs),
        ("prune_app_messages", prune_app_messages),
        # 媒体作业留痕清理：只删没产物的失败/取消/判死记录。带产物的成功作业不在这儿
        # 动——那一行可能就是某个镜头现在的成片，按龄清文件要等界面上有「历史渲染挑
        # 一版」才做得对。
        ("prune_media_jobs", media_jobs.prune_jobs),
    ):
        try:
            step()
        except Exception:
            logger.error("startup step %s failed", step_name, exc_info=True)
            raise
    # 媒体作业循环。它必须是常驻任务而不是请求级后台任务：一条视频在上游要排队几十
    # 秒到几分钟，而且拿到结果后还必须转存（上游链接 24 小时失效），BackgroundTasks
    # 那种「跟着一次调用活」的寿命撑不住，进程一重启就没人接着轮了。
    if settings.MEDIA_JOB_LOOP_ENABLED:
        media_jobs.start_loop()
    else:
        # 关掉之后这一台只是「不再认领」，界面照样能入队；作业留给还开着循环的那台跑。
        logger.warning(
            "media job loop disabled by MEDIA_JOB_LOOP_ENABLED=false: "
            "this process will not claim any media job"
        )
    logger.info("yangvis backend started on port %s", settings.PORT)
    try:
        async with _mcp_lifespan():
            yield
    finally:
        unbind_notify_loop(notify_loop)
        app_stream.close_all()
        # 先停循环再收工：正在下载的作业由下个进程按库里的状态接着推。
        await media_jobs.stop_loop()
        logger.info("yangvis backend shutting down")


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    description="yangvis backend API",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

# CORS 放开，方便本地开发时 SPA 直接调用后端 API。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---- 响应压缩与缓存 -------------------------------------------------------

_ASSETS_CACHE = "public, max-age=31536000, immutable"
_UPLOADS_CACHE = "public, max-age=86400"
_STATIC_CACHE = "public, max-age=3600"
_NO_STORE = "no-store"


class SseAwareGZipMiddleware(GZipMiddleware):
    """SSE 不能走 gzip。

    Starlette 的 GZipResponder 会把首段响应攒到 minimum_size 才吐，流式事件
    因此被压成「连上了但一直不出字」。浏览器 EventSource 与 OpenAI 兼容 SDK
    拉流时都会带 ``Accept: text/event-stream``，前端 fetch 也显式带了该头，
    所以按请求头放过流式响应，其余 JSON/JS/CSS/HTML 照常压缩。
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            accept = Headers(scope=scope).get("accept", "")
            if "text/event-stream" in accept:
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


class CacheControlMiddleware:
    """按路径补齐 Cache-Control。

    不往每个 FileResponse 里逐条写：SPA 回退、StaticFiles 挂载、上传目录是三种
    不同出口，中间件一层能全覆盖，以后新增出口也不会漏。接口响应一律不打缓存头，
    避免带用户数据的 GET 被浏览器缓存下来。
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def send_with_cache_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "cache-control" not in headers:
                    value = _cache_control(
                        path,
                        headers.get("content-type", ""),
                        message.get("status", 200),
                    )
                    if value:
                        headers["cache-control"] = value
            await send(message)

        await self.app(scope, receive, send_with_cache_headers)


def _cache_control(path: str, content_type: str, status: int) -> str | None:
    # 接口（含 OpenAI 兼容端点和 SSE）不缓存；SSE 已带 no-cache 语义的头，这里不掺和。
    if path.startswith(f"{API_PREFIX}/") or path.startswith("/v1/"):
        return None
    # index.html 与 SPA 回退必须每次回源：发版后旧 HTML 会去找已被替换的 hash 资源。
    if content_type.startswith("text/html"):
        return _NO_STORE
    # 4xx/5xx 一律不给强缓存：发版后旧的 hash 资源被删，谁撞上这个 404 都不能
    # 跟着缓存一年，否则以后每次都要等到清缓存才能恢复。
    if status >= 400:
        return None
    # Vite 产物文件名带 hash，内容变了文件名必变，可以放心永久缓存。
    if path.startswith("/assets/"):
        return _ASSETS_CACHE
    # 幻灯片配图文件名是随机 id，一天缓存足够，避免用户重新上传后仍看旧图。
    if path.startswith(settings.UPLOAD_MEDIA_URL):
        return _UPLOADS_CACHE
    if path.startswith("/static/"):
        return _STATIC_CACHE
    return None


# 谁后加谁在外层：缓存头要在压缩前写好，压缩在最内层只处理业务响应。
app.add_middleware(SseAwareGZipMiddleware, minimum_size=1024)
app.add_middleware(CacheControlMiddleware)


# ---- 路由 ---------------------------------------------------------------

API_PREFIX = "/api"
app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(knowledge.router, prefix=API_PREFIX)
app.include_router(settings_router.router, prefix=API_PREFIX)
app.include_router(users.router, prefix=API_PREFIX)
app.include_router(agents.router, prefix=API_PREFIX)
app.include_router(workflows.router, prefix=API_PREFIX)
app.include_router(chat.router, prefix=API_PREFIX)
app.include_router(dashboard.router, prefix=API_PREFIX)
app.include_router(memory.router, prefix=API_PREFIX)
app.include_router(ops.router, prefix=API_PREFIX)
app.include_router(ops_files.router, prefix=API_PREFIX)
app.include_router(resume.router, prefix=API_PREFIX)
app.include_router(resume_builder.router, prefix=API_PREFIX)
app.include_router(interview.router, prefix=API_PREFIX)
app.include_router(jobs.router, prefix=API_PREFIX)
app.include_router(note.router, prefix=API_PREFIX)
app.include_router(notify.router, prefix=API_PREFIX)
# App 静态令牌端点：自带 /app/v1 前缀，仍挂在统一的 /api 之下。
app.include_router(app_messages.router, prefix=API_PREFIX)
app.include_router(slides.router, prefix=API_PREFIX)
app.include_router(videos.router, prefix=API_PREFIX)
app.include_router(writing.router, prefix=API_PREFIX)
# 人物库紧跟短视频：项目角色组只被短视频的脚本与渲染引用。
app.include_router(characters.router, prefix=API_PREFIX)
# 素材库紧跟短视频：库里这批素材目前只被镜头引用，注册顺序也就是它们的阅读顺序。
app.include_router(materials.router, prefix=API_PREFIX)
app.include_router(netdisk.router, prefix=API_PREFIX)
app.include_router(mcp.router, prefix=API_PREFIX)
app.include_router(tools.router, prefix=API_PREFIX)
app.include_router(ai_gateway.router, prefix=API_PREFIX)
app.include_router(devtools.router, prefix=API_PREFIX)
# 对外的 OpenAI 兼容端点挂在站点根的 /v1 下（不带 /api 前缀），调用方填的
# base_url 就是 http://<host>:<port>/v1，与各家 SDK 的默认约定一致。
app.include_router(ai_gateway_openai.router)

# MCP 集成端点：配了 MCP_SERVER_TOKEN 且绑定账号有效才挂载，否则路径整体不存在。
# 子应用内部的 streamable-http 路由是 /mcp，完整端点为 /api/mcp-integration/mcp。
from app.services.mcp_integration import build_mcp_app  # noqa: E402

_mcp_mount = build_mcp_app()
if _mcp_mount is not None:
    _mcp_asgi, _mcp_sub_app = _mcp_mount
    app.mount(f"{API_PREFIX}/mcp-integration", _mcp_asgi, name="mcp-integration")
    logger.info("mcp integration mounted at %s/mcp", f"{API_PREFIX}/mcp-integration")


# ---- 错误处理 --------------------------------------------------------

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """把 HTTP 错误也套进统一响应结构里返回。

    SPA 的 axios 拦截器是按响应体里的 ``code`` 判断的，如果直接吐 FastAPI 原生
    的错误格式（``{"detail": ...}``），401 就会绕过拦截逻辑，页面也就不会跳转到
    登录页。
    """
    # 5xx 是服务端问题的信号；4xx 是客户端问题，留 debug 给排障。
    if exc.status_code >= 500:
        logger.warning(
            "http %s on %s %s: %s", exc.status_code, request.method, request.url.path, exc.detail
        )
    else:
        logger.debug(
            "http %s on %s %s: %s", exc.status_code, request.method, request.url.path, exc.detail
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=APIResponse(code=exc.status_code, message=str(exc.detail)).model_dump(),
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(BusinessError)
async def business_error_handler(request: Request, exc: BusinessError) -> JSONResponse:
    """业务拒绝统一按 HTTP 200 返回，靠响应体里的非零 code 表达失败。

    刻意保持 200：SPA 只在成功响应里读这层结构，而这些 code（比如「尚未配置
    embedding 模型」）驱动的是一套引导用户去配置的流程，而不是弹一个笼统的
    错误提示。
    """
    # 业务拒绝是用户可见的正常分支，不值得 warning；但排障时要能看见是哪条。
    logger.debug(
        "business error %s on %s %s: %s", exc.code, request.method, request.url.path, exc.msg
    )
    return JSONResponse(
        status_code=200,
        content=APIResponse(code=exc.code, message=exc.msg).model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """请求体校验失败也套统一信封（FastAPI 默认吐 ``{"detail": [...]}``，会绕过
    SPA 拦截器，和上面 HTTPException 处理器要解决的问题一样）。"""
    logger.debug(
        "request validation failed on %s %s: %s",
        request.method,
        request.url.path,
        exc.errors()[0] if exc.errors() else exc,
    )
    return JSONResponse(
        status_code=422,
        content=APIResponse(code=422, message="请求参数不合法").model_dump(),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """未捕获异常的最后一道网：带请求上下文记堆栈，回 500 统一信封。

    没有它的话堆栈只落在 uvicorn.error 里，和具体哪个请求对不上。
    """
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content=APIResponse(code=500, message="服务器内部错误").model_dump(),
    )


# ---- 健康检查 ----------------------------------------------------------------

@app.get(f"{API_PREFIX}/health", tags=["health"])
async def health_check() -> JSONResponse:
    return JSONResponse(
        content={
            "status": "ok",
            "app": settings.APP_NAME,
            "version": "1.0.0",
        }
    )


# ---- 静态文件（前端构建产物）-----------------------------------------

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
ASSETS_DIR = STATIC_DIR / "assets"

# 确保目录存在；assets 目录缺失不应导致服务崩溃。
STATIC_DIR.mkdir(parents=True, exist_ok=True)

if ASSETS_DIR.exists():
    app.mount(
        "/assets",
        StaticFiles(directory=str(ASSETS_DIR), check_dir=False),
        name="assets",
    )

# 其他顶层静态文件（favicon、manifest 等）挂载在 /static 下。
if STATIC_DIR.exists():
    app.mount(
        "/static",
        StaticFiles(directory=str(STATIC_DIR), check_dir=False),
        name="static",
    )

# ---- 用户上传的图片 ----------------------------------------------------
#
# 幻灯片配图落在服务器本地磁盘，并由这一条挂载对外提供 —— 放映文档里的
# <img> 是浏览器自己发的请求，带不上 Authorization 头，所以这里必须是直连的
# 静态路径。文件名是随机 id（见 services/slides/store.py），不可猜即不可得。
#
# 目录单独于 STATIC_DIR：后者是前端构建产物，重建镜像即覆盖，用户资产不能
# 活在那里面。Docker 部署要把这个目录挂成卷。
UPLOAD_DIR = settings.upload_media_path
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount(
    settings.UPLOAD_MEDIA_URL,
    StaticFiles(directory=str(UPLOAD_DIR), check_dir=False),
    name="uploads",
)


# ---- SPA 回退路由 ----------------------------------------------------------

INDEX_FILE = STATIC_DIR / "index.html"


@app.get("/", include_in_schema=False)
async def spa_root() -> FileResponse:
    if INDEX_FILE.exists():
        return FileResponse(str(INDEX_FILE))
    return FileResponse(str(_placeholder()), media_type="text/html")


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str) -> Response:
    # 不覆盖 API 或静态资源路由。
    if full_path.startswith("api/"):
        # 接口路径没命中路由时只能回统一信封：SPA 拦截器按响应体里的 ``code`` 判
        # 失败，一套 index.html 顶着 HTTP 200 回去，前端会把整段 HTML 当数据用，
        # 取到的字段全是 undefined，页面直接崩在渲染里。
        logger.warning("unmatched api path: %s", full_path)
        return JSONResponse(
            status_code=404,
            content=APIResponse(code=404, message="接口不存在").model_dump(),
        )
    if full_path.startswith("assets/") or full_path.startswith("static/"):
        return FileResponse(str(_placeholder()), media_type="text/html")
    # 顶层静态文件（favicon.svg、robots.txt 等）原样返回，其余路径回退到 SPA。
    # resolve + is_relative_to 防 '..' 路径穿越出 STATIC_DIR。
    candidate = (STATIC_DIR / full_path).resolve()
    if candidate.is_file() and candidate.is_relative_to(STATIC_DIR.resolve()):
        return FileResponse(str(candidate))
    if INDEX_FILE.exists():
        return FileResponse(str(INDEX_FILE))
    return FileResponse(str(_placeholder()), media_type="text/html")


def _placeholder() -> Path:
    """前端尚未构建时返回的兜底 HTML。"""
    placeholder = STATIC_DIR / "index.html"
    if not placeholder.exists():
        placeholder.parent.mkdir(parents=True, exist_ok=True)
        placeholder.write_text(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>yangvis</title></head><body>"
            "<h1>yangvis is starting...</h1>"
            "<p>Frontend bundle not found. Run <code>npm run build</code> "
            "in <code>frontend/</code> and rebuild the image.</p>"
            "<p>API docs: <a href='/api/docs'>/api/docs</a></p>"
            "</body></html>",
            encoding="utf-8",
        )
    return placeholder
