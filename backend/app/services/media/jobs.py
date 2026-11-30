"""媒体作业的入队、执行、轮询、取消与清理。

这一层只认 ``media_job``，不认识「镜头」：业务侧（``services/videos``）负责决定提示词
与参数、把作业入队、并把 ``video_shot.image_job_id`` 指向最新那条。状态与产物路径都
只在作业行上，业务行一份都不抄。

作业的 ``request`` 存的是「这次要发什么」的归一形状，里面用 ``rel_path`` 指本地文件：

* ``image``：``{"project_id", "prompt", "size", "images": [rel_path], "watermark"}``
* ``video``：``{"project_id", "prompt", "params": {...}, "images": [{"role", "rel_path"}]}``

base64 内联在发送那一刻才拼出来，不进数据库——否则一条 2K 首帧图要在库里躺 5MB。
视频参考是例外：方舟只收公网 URL，所以它拼的是 ``PUBLIC_MEDIA_BASE_URL`` + ``rel_path``。

**为什么是一个常驻循环而不是 ``BackgroundTasks``**：一条视频要在上游排队几十秒到
几分钟，而且成功之后还必须转存（上游链接 24 小时失效）。请求级后台任务的寿命跟着一次
调用走，进程一重启就没了；这种活必须能在重启后接着干。所以执行体是 lifespan 里的一
个 asyncio 任务，事实源是数据库：

* ``queued`` + ``submitted_at IS NULL`` —— 本地排队，等着占一个并发位子提交；
* 已提交（``submitted_at`` 有值）—— 视频按 ``remote_task_id`` 轮询，图片按「上次进程
  死在同步调用里」重来；
* ``downloading`` —— 已经拿到上游 URL（存在 ``response`` 里），接着转存。

并发位子按 ``(owner, kind)`` 在库里数出来，不在内存里数：密钥是按用户配的、上游额度
也是按账号算的，而进程重启或多开一个 worker 都会让内存计数器跟事实脱节——并发上限恰恰
是那种「错了就多花钱」的东西。位子只约束**提交**，不约束轮询：查询不占上游并发，而且
只有持续查才能发现跑完了。

本进程正在执行的作业 id 记在 :data:`_IN_FLIGHT` 里，只用于减少同进程重复派发；跨 worker
的互斥由 ``claim_until`` 数据库租约保证。进程崩溃后租约到期，其他 worker 可以原子接管。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import SessionLocal
from app.models.entities import MediaJob, ModelConfig, VideoShot
from app.models.schemas import ModelPurpose
from app.services.media import (
    JOB_ACTIVE_STATES,
    JOB_CANCELLED,
    JOB_DOWNLOADING,
    JOB_EXPIRED,
    JOB_FAILED,
    JOB_FINAL_STATES,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    KIND_IMAGE,
    KIND_VIDEO,
    PROVIDER_FACESWAP,
    ROLE_FIRST_FRAME,
    ROLE_LAST_FRAME,
    ROLE_REFERENCE_IMAGE,
    ROLE_REFERENCE_VIDEO,
)
from app.services.media import ark, faceswap, store
from app.services.model_config import default_model_config
from app.services.publish.composer import ffmpeg_exe
from app.timeutil import db_now

logger = logging.getLogger("yangvis.media.jobs")

settings: Settings = get_settings()

# 一条作业最多提交几次（``attempts`` 只在 :func:`_submit` 里加，所以口径是「真发出去
# 过几次」）。只数「可重试」的那类失败（限流、5xx、网络、下载超时）：
# 内容审核与 Model ID 写错重试多少次都是同一个结果，重试只会白烧额度。
MEDIA_MAX_ATTEMPTS = 3
# 一轮 tick 最多推进多少条，防止某个账号堆了几百条时一轮把上游打满。
MEDIA_TICK_BATCH = 24
# 数据库认领租约：覆盖一次上游提交/轮询与产物下载；进程崩溃后由其他 worker 接管。
MEDIA_CLAIM_SECONDS = 15 * 60

_ROLE_BY_NAME = {
    ROLE_FIRST_FRAME: ROLE_FIRST_FRAME,
    ROLE_LAST_FRAME: ROLE_LAST_FRAME,
    ROLE_REFERENCE_IMAGE: ROLE_REFERENCE_IMAGE,
    ROLE_REFERENCE_VIDEO: ROLE_REFERENCE_VIDEO,
}

# 本进程正在执行的作业 id（见模块 docstring）。
_IN_FLIGHT: Set[int] = set()


class MediaJobError(ValueError):
    """业务侧能预见的拒绝（没配模型、作业不在可取消的状态）。路由按 ``code=-1`` 呈现。"""


# ---- 配置解析 ---------------------------------------------------------------


def purpose_of(kind: str) -> ModelPurpose:
    return ModelPurpose.IMAGE if kind == KIND_IMAGE else ModelPurpose.VIDEO


def resolve_media_config(db: Session, owner_id: int, kind: str) -> ModelConfig:
    """按用途取该用户的默认媒体模型，不可用就抛 :class:`MediaJobError`。

    要求 ``last_test_ok``：媒体调用是**真花钱**的，凭证错了要靠上游报错才知道，等于每
    条作业都白烧一次抵扣。设置页的探测是免费的只读请求，先过它再入队。
    """
    purpose = purpose_of(kind)
    label = "图片生成" if kind == KIND_IMAGE else "视频生成"
    config = default_model_config(db, owner_id, purpose)
    if config is None:
        raise MediaJobError(
            f"尚未配置{label}模型：请到「设置 · 模型配置」新增一条用途为 {purpose.value} 的配置"
        )
    if not config.last_test_ok:
        raise MediaJobError(
            f"{label}模型「{config.title}」还没通过连通性测试：请先在设置页测试成功后再渲染"
        )
    return config


def _faceswap_config(
    db: Session, job: MediaJob, *, require_tested: bool = False
) -> Optional[ModelConfig]:
    """优先使用入队时绑定的服务；无绑定兼容执行前取默认配置。"""
    config = (
        db.get(ModelConfig, job.model_config_id)
        if job.model_config_id
        else default_model_config(db, job.owner_id, ModelPurpose.FACE_SWAP)
    )
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        return None
    if config is None or config.owner_id != job.owner_id or config.purpose != ModelPurpose.FACE_SWAP.value:
        _mark_terminal(
            job,
            JOB_FAILED,
            code="NoModelConfig",
            message="换脸作业绑定的服务配置已不存在，请重新发起",
        )
        db.commit()
        return None
    if require_tested and not config.last_test_ok:
        _mark_terminal(
            job,
            JOB_FAILED,
            code="ConfigNotTested",
            message=f"换脸模型「{config.title}」还没通过连通性测试：请先在设置页测试成功后再渲染",
        )
        db.commit()
        return None
    return config


# ---- 入队 -------------------------------------------------------------------


def enqueue(
    db: Session,
    owner_id: int,
    *,
    kind: str,
    biz_type: str,
    biz_id: object,
    request: Dict[str, Any],
    config: Optional[ModelConfig] = None,
    provider: str = "ark",
) -> MediaJob:
    """写一条 ``queued`` 作业，**不发请求**。

    入队与提交分开，是为了让并发限制、幂等重试、重启续跑三件事只有「作业表」这一个
    地方要管。接口返回时作业已经在库里，界面立刻是「排队中」。
    """
    if provider == PROVIDER_FACESWAP and kind != KIND_VIDEO:
        raise MediaJobError("换脸作业必须使用视频类型，以共享现有视频并发位子")
    if provider != PROVIDER_FACESWAP and config is None:
        raise MediaJobError("方舟媒体作业入队时必须提供模型配置")
    model_name = (
        config.model_name if config is not None else str(request.get("model_name") or "").strip()
    )
    if not model_name:
        raise MediaJobError("换脸作业缺少 model_name：请传入模型配置或在 request 中指定")
    job = MediaJob(
        owner_id=owner_id,
        provider=provider,
        kind=kind,
        biz_type=biz_type,
        biz_id=str(biz_id),
        model_config_id=config.id if config is not None else None,
        model_name=model_name,
        status=JOB_QUEUED,
        request=request,
    )
    db.add(job)
    db.flush()
    db.commit()
    logger.info(
        "media job queued: id=%s kind=%s biz=%s/%s model=%s",
        job.id,
        kind,
        biz_type,
        biz_id,
        model_name,
    )
    return job


# ---- 请求拼装 ---------------------------------------------------------------


def _image_transport() -> str:
    return (settings.MEDIA_IMAGE_TRANSPORT or "data_url").strip().lower()


def to_ark_image_url(rel_path: str) -> str:
    """把本地产物变成方舟能吃的 ``image_url``。

    默认读本地文件转 base64：``/uploads`` 在本地磁盘上，未必公网可达（本地开发时根本
    不可达）。``public_url`` 那一档留给把媒体目录挂在自己 CDN/反代后面的部署，省下每图
    几 MB 的请求体。
    """
    if _image_transport() == "public_url":
        base = (settings.PUBLIC_MEDIA_BASE_URL or "").rstrip("/")
        if not base:
            raise MediaJobError("MEDIA_IMAGE_TRANSPORT=public_url 必须同时配 PUBLIC_MEDIA_BASE_URL")
        url = store.resolve_url(rel_path)
        if not url:
            raise MediaJobError(f"参考图路径不合法：{rel_path!r}")
        return f"{base}/{url.lstrip('/')}"
    raw = store.read_blob(rel_path)
    mime, _ext = store.sniff_media(raw)
    return ark.image_data_url(raw, mime)


def to_ark_video_url(rel_path: str) -> str:
    """参考视频只能给公网地址：方舟的 ``video_url`` 不收 base64（只有图片收）。

    所以这一档没有 ``data_url`` 可选，``PUBLIC_MEDIA_BASE_URL`` 是硬前置。没配就当场
    判失败，而不是发一个方舟拉不到的地址过去——那要等异步报错才知道，还白占一个位子。
    """
    base = (settings.PUBLIC_MEDIA_BASE_URL or "").rstrip("/")
    if not base:
        raise MediaJobError(
            "参考视频需要公网地址：请在服务端配置 PUBLIC_MEDIA_BASE_URL（本站对外 origin）"
        )
    url = store.resolve_url(rel_path)
    if not url:
        raise MediaJobError(f"参考视频路径不合法：{rel_path!r}")
    return f"{base}/{url.lstrip('/')}"


def build_video_content(request: Dict[str, Any]) -> List[dict]:
    """把镜头提示词 + 参考素材拼成方舟的 ``content`` 数组。

    ``images`` 这个键同时装图片与视频条目，靠 ``role`` 分流：键名是历史形状，库里
    可能还躺着按它入队的作业，改不得。

    图片条目有两种来源，落库时各留一个键、互斥：``rel_path`` 是本站磁盘上的产物，
    按传输档转 base64 或公网地址；``asset_id`` 是方舟素材库里的虚拟人像，它不在本站
    盘上，拼成 ``asset://<id>`` 原样递过去——含真人面孔的形象图只有这条路进得了
    Seedance（见 :func:`app.services.media.ark.asset_uri`）。
    """
    images: List[Tuple[str, str]] = []
    videos: List[Tuple[str, str]] = []
    for item in request.get("images") or []:
        if not isinstance(item, dict):
            continue
        role = _ROLE_BY_NAME.get(str(item.get("role") or ""))
        rel_path = str(item.get("rel_path") or "")
        asset_id = str(item.get("asset_id") or "").strip()
        if role is None or (not rel_path and not asset_id):
            logger.warning("media job image entry skipped, bad role or reference: %r", item)
            continue
        if asset_id:
            images.append((role, ark.asset_uri(asset_id)))
        elif role == ROLE_REFERENCE_VIDEO:
            videos.append((role, to_ark_video_url(rel_path)))
        else:
            images.append((role, to_ark_image_url(rel_path)))
    return ark.build_video_content(str(request.get("prompt") or ""), images, videos)


def _project_id_of(job: MediaJob) -> int:
    """产物按项目分目录，所以落盘前要知道项目 id。

    取 ``request`` 里业务侧显式写下的那个，而不是解析 ``biz_id``：``biz_id`` 是镜头 id，
    不是项目 id，猜不得。
    """
    value = (job.request or {}).get("project_id")
    try:
        return int(str(value))
    except (TypeError, ValueError):
        raise MediaJobError(f"作业 {job.id} 的 request 里没有 project_id，无法落盘") from None


def _video_params(job: MediaJob) -> Dict[str, Any]:
    """视频任务的参数：业务侧给什么发什么，Model 由配置决定。

    这里不兜默认值是有意的：1.0 系纯文生默认 16:9、2.x 默认 adaptive，分辨率默认档也不
    同。写死一种就是给另一种型号埋雷，所以必须是项目 ``params`` 里显式存下来的那一档。
    """
    params = (job.request or {}).get("params")
    return dict(params) if isinstance(params, dict) else {}


# ---- 状态推进 ---------------------------------------------------------------


def _mark_terminal(job: MediaJob, status: str, *, code: str = "", message: str = "") -> None:
    job.status = status
    job.error_code = code or None
    job.error_msg = message[:512] if message else None
    job.finished_at = db_now()


def _commit_nonterminal(
    db: Session, job: MediaJob, values: Dict[str, Any], *, allow_succeeded: bool = False
) -> bool:
    """原子写入非终态字段；取消或已结束时让迟到响应直接失效。"""
    excluded = set(JOB_FINAL_STATES)
    if allow_succeeded:
        excluded.discard(JOB_SUCCEEDED)
    result = db.execute(
        update(MediaJob)
        .where(MediaJob.id == job.id, MediaJob.status.notin_(tuple(excluded)))
        .values(**values)
    )
    db.commit()
    db.refresh(job)
    return result.rowcount == 1


def _claim_available(now: datetime):
    return or_(MediaJob.claim_until.is_(None), MediaJob.claim_until <= now)


def _claim_job(db: Session, job_id: int) -> Optional[Tuple[MediaJob, datetime]]:
    """用一条条件 UPDATE 认领作业，避免多 worker 同时提交同一条。"""
    now = db_now()
    # MySQL 的 DATETIME 不带小数秒，带微秒写进去会被四舍五入（不是截断）后再读出来；
    # 释放时拿同一份内存值做等值比较就永远不成立，作业被自己的租约锁满 15 分钟。
    # 租约是精度只到秒的墙上时间，落库前就对齐到整秒。
    claim_until = (now + timedelta(seconds=MEDIA_CLAIM_SECONDS)).replace(microsecond=0)
    result = db.execute(
        update(MediaJob)
        .where(
            MediaJob.id == job_id,
            MediaJob.status.notin_(tuple(JOB_FINAL_STATES)),
            _claim_available(now),
        )
        .values(claim_until=claim_until)
    )
    if result.rowcount != 1:
        db.rollback()
        return None
    db.commit()
    return db.get(MediaJob, job_id), claim_until


def _release_claim(db: Session, job_id: int, claim_until: datetime) -> None:
    db.execute(
        update(MediaJob)
        .where(MediaJob.id == job_id, MediaJob.claim_until == claim_until)
        .values(claim_until=None)
    )
    db.commit()


def _begin_submission(db: Session, job: MediaJob) -> bool:
    now = db_now()
    result = db.execute(
        update(MediaJob)
        .where(MediaJob.id == job.id, MediaJob.status.notin_(tuple(JOB_FINAL_STATES)))
        .values(
            submitted_at=now,
            attempts=MediaJob.attempts + 1,
            last_polled_at=now,
        )
    )
    db.commit()
    db.refresh(job)
    return result.rowcount == 1


async def _store_artifact(
    db: Session, job: MediaJob, url: str, *, preserve_cancel: bool = False
) -> None:
    """把上游产物转存到本地磁盘——渲染链上唯一不能省的一步。"""
    max_bytes = (
        settings.MEDIA_VIDEO_MAX_BYTES
        if job.kind == KIND_VIDEO
        else settings.MEDIA_IMAGE_MAX_BYTES
    )
    if preserve_cancel:
        # 轮询/提交结束到真正开始下载之间也可能被用户取消。
        db.refresh(job)
        if job.status == JOB_CANCELLED:
            return
    if not _commit_nonterminal(db, job, {"status": JOB_DOWNLOADING}, allow_succeeded=True):
        return

    raw = await ark.download(url, max_bytes=max_bytes)
    # cancel() 用另一条 session；下载期间提交的取消不能被子协程再写成成功。
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        return
    blob = store.store_blob(_project_id_of(job), raw)
    now = db_now()
    elapsed_ms = (
        int((now - job.submitted_at).total_seconds() * 1000)
        if job.submitted_at is not None
        else job.elapsed_ms
    )
    stored = _commit_nonterminal(
        db,
        job,
        {
            "rel_path": blob.rel_path,
            "mime": blob.mime,
            "file_size": blob.size,
            "status": JOB_SUCCEEDED,
            "error_code": None,
            "error_msg": None,
            "elapsed_ms": elapsed_ms,
            "finished_at": now,
        },
        allow_succeeded=True,
    )
    if not stored:
        store.delete_blob(blob.rel_path)
        return
    logger.info(
        "media job stored: id=%s kind=%s mime=%s bytes=%s -> %s",
        job.id,
        job.kind,
        blob.mime,
        blob.size,
        blob.rel_path,
    )


async def _store_last_frame(db: Session, job: MediaJob, url: str) -> bool:
    """转存视频任务随片返回的尾帧，写进 ``last_frame_rel_path``。

    尾帧是链式渲染的衔接帧，与视频同生共死：同一个项目目录、同一套随机命名，
    删项目时跟着目录树一起走。返回 ``False`` 表示上游没给或转存失败——普通作业
    这不算失败，只有链式下游等它的时候才在依赖门里判死。
    """
    if not url:
        return False
    try:
        raw = await ark.download(url, max_bytes=settings.MEDIA_IMAGE_MAX_BYTES)
        blob = store.store_blob(_project_id_of(job), raw)
    except Exception as exc:  # noqa: BLE001 - 尾帧失败不该把已经成功的视频打成失败
        logger.warning("last frame store failed for job %s: %s", job.id, exc)
        return False
    job.last_frame_rel_path = blob.rel_path
    db.commit()
    logger.info("last frame stored: job=%s -> %s", job.id, blob.rel_path)
    return True


def _on_failure(db: Session, job: MediaJob, exc: Exception) -> None:
    """按 ``retriable`` 分流：可重试的回队列排队子，不可重试的直接判死。"""
    if job.status == JOB_CANCELLED:
        return
    ark_error = exc if isinstance(exc, ark.ArkError) else None
    faceswap_error = exc if isinstance(exc, faceswap.FaceSwapError) else None
    provider_error = ark_error or faceswap_error
    retriable = bool(provider_error and provider_error.retriable)
    code = provider_error.code if provider_error else type(exc).__name__
    message = str(exc)

    if retriable and job.attempts < MEDIA_MAX_ATTEMPTS:
        # 换脸任务已有 remote_task_id 时，续跑只能查原任务或重下原产物。擦掉
        # submitted_at 会让下一轮重新 submit，即使业务侧幂等键不变也可能重复扣费。
        keep_submission = (
            job.provider == PROVIDER_FACESWAP
            and job.submitted_at is not None
            and bool(job.remote_task_id)
        )
        if keep_submission:
            job.status = (
                JOB_DOWNLOADING if job.status == JOB_DOWNLOADING else JOB_RUNNING
            )
        else:
            job.status = JOB_QUEUED
            job.submitted_at = None
        job.error_code = code
        job.error_msg = message[:512]
        job.last_polled_at = None
        db.commit()
        logger.warning(
            "media job %s requeued after a retriable error (attempt %s): %s",
            job.id,
            job.attempts,
            message[:200],
        )
        return

    if retriable:
        # 上游那句「稍后自动重试」此刻已经不再成立：预算用完了就得把「不再重试」说清楚，
        # 否则界面上留一条判死的作业配一句「稍后自动重试」，用户只能干等。
        message = f"{message}（已试 {job.attempts} 次仍失败，不再自动重试）"
    _mark_terminal(job, JOB_FAILED, code=code, message=message)
    db.commit()
    logger.warning(
        "media job failed: id=%s kind=%s code=%s error=%s", job.id, job.kind, code, message[:200]
    )


async def _submit(db: Session, job: MediaJob, config: ModelConfig) -> None:
    """把一条未提交的作业交给上游。"""
    if not _begin_submission(db, job):
        return

    if job.kind == KIND_IMAGE:
        request = job.request or {}
        images = [
            to_ark_image_url(str(path))
            for path in (request.get("images") or [])
            if str(path or "").strip()
        ]
        result = await ark.generate_image(
            config,
            prompt=str(request.get("prompt") or ""),
            size=str(request.get("size") or "2K"),
            images=images,
            watermark=bool(request.get("watermark")),
        )
        if not _commit_nonterminal(
            db,
            job,
            {
                "status": JOB_RUNNING,
                "response": {"url": result.url, "size": result.size},
                "usage": result.usage,
            },
        ):
            return
        await _store_artifact(db, job, result.url)
        return

    await _inject_chain_frame(db, job)
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        return
    submission = await ark.submit_video(
        config, content=build_video_content(job.request or {}), params=_video_params(job)
    )
    db.execute(
        update(MediaJob).where(MediaJob.id == job.id).values(remote_task_id=submission.task_id)
    )
    db.commit()
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        try:
            await ark.cancel_video_task(config, submission.task_id)
        except Exception as exc:  # noqa: BLE001 - 本地已取消，上游失败只记录
            logger.warning("ark cancel after late submit failed: job=%s error=%s", job.id, exc)
        return
    _commit_nonterminal(db, job, {"status": JOB_RUNNING})


async def _poll(db: Session, job: MediaJob, config: ModelConfig) -> None:
    """查一次视频任务状态，并按上游给的结果往下推。"""
    state = await ark.get_video_task(config, str(job.remote_task_id))
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        return
    # 方舟任务刚创建的几秒内 GET 回来仍可能是 "queued"（上游排队中）。这个词与
    # 本地 JOB_QUEUED 字面相同、语义却不同：本地一旦把已提交作业写成 queued，它会
    # 同时落进两个选择器的缝隙——待提交只要 submitted_at IS NULL、待轮询只要
    # running/downloading——从此没有任何 tick 再碰它，直到 48 小时 stale 判死。
    # 已提交的作业在本地只允许 running/downloading 与终态，上游排队就映射成 running。
    values: Dict[str, Any] = {
        "last_polled_at": db_now(),
        "status": JOB_RUNNING if state.status == JOB_QUEUED else (state.status or job.status),
        "usage": state.usage or job.usage,
        "response": _trim(state.raw),
    }
    if state.status in (JOB_FAILED, JOB_EXPIRED):
        values.update(
            error_code=state.error_code,
            error_msg=(state.error_message or "上游未给出原因")[:512],
            finished_at=db_now(),
        )
        if _commit_nonterminal(db, job, values):
            logger.warning(
                "media job failed upstream: id=%s code=%s error=%s",
                job.id,
                state.error_code,
                state.error_message,
            )
        return
    if not _commit_nonterminal(db, job, values):
        return

    if state.status == JOB_SUCCEEDED:
        if not state.video_url:
            _mark_terminal(job, JOB_FAILED, code="NoVideoUrl", message="上游报成功但没给视频地址")
            db.commit()
            return
        await _store_artifact(db, job, state.video_url)
        # 尾帧与视频同一次 tick 转存：上游 URL 同样 24 小时失效，不能留到下游
        # 真要衔接时才回来取。失败不影响视频本身的成功态（函数内部已兜异常）。
        if state.last_frame_url:
            await _store_last_frame(db, job, state.last_frame_url)


def _faceswap_remote_key(task_id: str) -> str:
    # 供应商 task id 长度不受本站控制；唯一索引列仍保持 64 字符，完整 id 存 response。
    return f"{PROVIDER_FACESWAP}:{hashlib.sha256(task_id.encode()).hexdigest()[:55]}"


def _faceswap_task_id(job: MediaJob) -> str:
    """调用上游只用裸 task id；哈希键绝不能回退成任务 id。"""
    response = job.response if isinstance(job.response, dict) else {}
    task_id = str(response.get("task_id") or "")
    if task_id:
        return task_id
    value = str(job.remote_task_id or "")
    prefix = f"{PROVIDER_FACESWAP}:"
    if value.startswith(prefix):
        legacy_id = value[len(prefix) :]
        if len(legacy_id) == 55 and all(char in "0123456789abcdef" for char in legacy_id):
            raise MediaJobError("换脸作业缺少完整上游任务 id，请重新发起")
        return legacy_id
    return value


def _record_faceswap_state(db: Session, job: MediaJob, state: faceswap.FaceSwapTask) -> bool:
    """写入一次上游快照；成功但缺产物地址也在此判死。"""
    values: Dict[str, Any] = {
        "last_polled_at": db_now(),
        "remote_task_id": _faceswap_remote_key(state.task_id),
        "response": _trim(
            {**state.raw, "task_id": state.task_id, "output_url": state.output_url},
            url_limit=8192,
        ),
    }
    if state.status == JOB_SUCCEEDED and not state.output_url:
        values.update(
            status=JOB_FAILED,
            error_code="NoOutputUrl",
            error_msg="换脸服务报成功但没给产物地址",
            finished_at=db_now(),
        )
    elif state.status in (JOB_FAILED, JOB_EXPIRED, JOB_CANCELLED):
        values.update(
            status=state.status,
            error_code=state.error_code
            or ("UpstreamCancelled" if state.status == JOB_CANCELLED else ""),
            error_msg=(
                state.error_message
                or ("上游任务已取消" if state.status == JOB_CANCELLED else "上游未给出原因")
            )[:512],
            finished_at=db_now(),
        )
    elif state.status == JOB_SUCCEEDED:
        values["status"] = JOB_SUCCEEDED
    else:
        # 与方舟一样，上游 queued 不能落回本地 queued，否则会重新提交。
        values["status"] = JOB_RUNNING
    return _commit_nonterminal(db, job, values)


def _prepare_volcengine_asset(
    project_id: int, rel_path: str, *, kind: str, duration_s: Optional[float]
) -> Optional[str]:
    if not store.is_safe_rel_path(rel_path):
        raise faceswap.FaceSwapError("换脸素材路径不合法", code="BadMediaPath")
    source = store.settings.upload_media_path / rel_path
    if not source.is_file():
        raise faceswap.FaceSwapError("换脸素材文件已丢失", code="MissingMedia")
    if kind == "target" and Path(rel_path).suffix.lower() in (".jpg", ".jpeg", ".png"):
        return rel_path

    directory = store.settings.upload_media_path / "videos" / str(project_id)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".faceswap-", dir=directory) as temp:
            extension = ".mp4" if kind == "source" else ".png"
            output = Path(temp) / f"input{extension}"
            scale = (
                "scale=w='if(gte(iw,ih),max(2,trunc(min(1920,iw)/2)*2),-2)':"
                "h='if(gte(iw,ih),-2,max(2,trunc(min(1920,ih)/2)*2))'"
            )
            command = [ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            if kind == "source":
                command += ["-ss", "0", "-i", str(source), "-map", "0:v:0", "-map", "0:a?"]
                if duration_s is not None and duration_s > 0:
                    command += ["-t", f"{duration_s:.3f}"]
                command += [
                    "-vf", scale,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", str(output),
                ]
            else:
                command += [
                    "-i", str(source), "-map", "0:v:0", "-frames:v", "1",
                    "-vf", scale, str(output),
                ]
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=180, check=False
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise faceswap.FaceSwapError(
                    f"火山换脸素材预处理失败：{exc}", code="PreprocessFailed"
                ) from exc
            if result.returncode != 0:
                raise faceswap.FaceSwapError(
                    f"火山换脸素材预处理失败：{result.stderr[-300:]}",
                    code="PreprocessFailed",
                )
            return store.store_file(project_id, output).rel_path
    except faceswap.FaceSwapError:
        raise
    except Exception as exc:
        raise faceswap.FaceSwapError(
            f"火山换脸素材预处理失败：{str(exc)[:300]}", code="PreprocessFailed"
        ) from exc


def _delete_volcengine_derived_assets(
    request: Dict[str, Any], source_rel: str = "", target_rel: str = ""
) -> None:
    for original_key, prepared_key, fallback in (
        ("source_rel_path", "volc_source_rel_path", source_rel),
        ("target_rel_path", "volc_target_rel_path", target_rel),
    ):
        original = str(request.get(original_key) or "")
        prepared = str(fallback or request.get(prepared_key) or "")
        if prepared and prepared != original and store.is_safe_rel_path(prepared):
            store.delete_blob(prepared)


async def _prepare_volcengine_inputs(
    db: Session, job: MediaJob
) -> Optional[Tuple[str, str]]:
    request = dict(job.request or {})
    project_id = int(request.get("project_id") or 0)
    base = (settings.PUBLIC_MEDIA_BASE_URL or "").strip().rstrip("/")
    if not base or project_id <= 0:
        raise faceswap.FaceSwapError(
            "火山换脸需要公网媒体地址与项目素材", code="MissingPublicMediaUrl"
        )

    source_rel = str(request.get("volc_source_rel_path") or "")
    target_rel = str(request.get("volc_target_rel_path") or "")
    created: List[str] = []
    try:
        if (
            not store.is_safe_rel_path(source_rel)
            or not (store.settings.upload_media_path / source_rel).is_file()
        ):
            original = str(request.get("source_rel_path") or "")
            source_rel = await asyncio.to_thread(
                _prepare_volcengine_asset,
                project_id,
                original,
                kind="source",
                duration_s=request.get("duration_s") if request.get("preview") else None,
            ) or ""
            if source_rel and source_rel != original:
                created.append(source_rel)
        if (
            not store.is_safe_rel_path(target_rel)
            or not (store.settings.upload_media_path / target_rel).is_file()
        ):
            original = str(request.get("target_rel_path") or "")
            target_rel = await asyncio.to_thread(
                _prepare_volcengine_asset,
                project_id,
                original,
                kind="target",
                duration_s=None,
            ) or ""
            if target_rel and target_rel != original:
                created.append(target_rel)
        if not source_rel or not target_rel:
            raise faceswap.FaceSwapError("火山换脸素材预处理没有生成文件", code="PreprocessFailed")
    except Exception:
        for rel_path in created:
            store.delete_blob(rel_path)
        raise

    db.refresh(job)
    if job.status == JOB_CANCELLED:
        _delete_volcengine_derived_assets(request, source_rel, target_rel)
        return None
    source_url = f"{base}/{store.resolve_url(source_rel).lstrip('/')}"
    target_url = f"{base}/{store.resolve_url(target_rel).lstrip('/')}"
    request.update(
        volc_source_rel_path=source_rel,
        volc_target_rel_path=target_rel,
        source_url=source_url,
        target_url=target_url,
    )
    db.execute(update(MediaJob).where(MediaJob.id == job.id).values(request=request))
    db.commit()
    db.refresh(job)
    return source_url, target_url


async def _submit_faceswap(db: Session, job: MediaJob, config: ModelConfig) -> None:
    request = dict(job.request or {})
    # 先提交幂等事实与尝试次数；网络超时后重发仍携带业务侧同一个幂等键。
    if not _begin_submission(db, job):
        return

    source_url = str(request.get("source_url") or "")
    target_url = str(request.get("target_url") or "")
    if faceswap.is_volcengine(config):
        prepared = await _prepare_volcengine_inputs(db, job)
        if prepared is None:
            return
        source_url, target_url = prepared
        request = dict(job.request or {})
        db.refresh(job)
        if job.status == JOB_CANCELLED:
            _delete_volcengine_derived_assets(request)
            return

    state = await faceswap.submit(
        config,
        model=job.model_name or config.model_name,
        source_url=source_url,
        target_url=target_url,
        start_s=request.get("start_s", 0.0),
        duration_s=request.get("duration_s"),
        strength=request.get("strength", 0.8),
        idempotency_key=str(request.get("idempotency_key") or ""),
    )
    # 先持久化完整 task id；若提交期间已取消，立刻补发上游取消，避免孤儿计费任务。
    db.execute(
        update(MediaJob)
        .where(MediaJob.id == job.id)
        .values(
            remote_task_id=_faceswap_remote_key(state.task_id),
            response=_trim(
                {**state.raw, "task_id": state.task_id, "output_url": state.output_url},
                url_limit=8192,
            ),
        )
    )
    db.commit()
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        try:
            await faceswap.cancel(config, state.task_id)
        except Exception as exc:  # noqa: BLE001 - 本地已取消，上游失败只记录
            logger.warning("faceswap cancel after late submit failed: job=%s error=%s", job.id, exc)
        logger.warning("faceswap job %s cancelled during submit: remote=%s", job.id, state.task_id)
        return

    if not _record_faceswap_state(db, job, state):
        return
    if job.status == JOB_SUCCEEDED:
        await _store_artifact(db, job, state.output_url, preserve_cancel=True)


async def _poll_faceswap(db: Session, job: MediaJob, config: ModelConfig) -> None:
    # 结束配置查询的读事务，HTTP 等待后的 refresh 才能看见另一条 session 的取消。
    db.commit()
    state = await faceswap.poll(config, _faceswap_task_id(job))
    db.refresh(job)
    if job.status == JOB_CANCELLED:
        return
    if not _record_faceswap_state(db, job, state):
        return
    if job.status == JOB_SUCCEEDED:
        await _store_artifact(db, job, state.output_url, preserve_cancel=True)


async def _advance_faceswap(db: Session, job: MediaJob) -> None:
    """在 ``_config_for`` 之前按 provider 分流，换脸作业不触碰方舟提交/轮询。"""
    config = _faceswap_config(
        db, job, require_tested=job.status == JOB_QUEUED and job.submitted_at is None
    )
    if config is None:
        return
    if job.status == JOB_DOWNLOADING:
        await _resume_download(db, job)
    elif job.status == JOB_QUEUED:
        if job.submitted_at is not None and job.remote_task_id:
            if not _commit_nonterminal(db, job, {"status": JOB_RUNNING}):
                return
            await _poll_faceswap(db, job, config)
        else:
            await _submit_faceswap(db, job, config)
    elif job.status == JOB_RUNNING:
        await _poll_faceswap(db, job, config)


async def _resume_download(db: Session, job: MediaJob) -> None:
    """从 ``response`` 里把上游 URL 捞出来接着存。"""
    body = job.response or {}
    url = str(body.get("url") or body.get("video_url") or body.get("output_url") or "")
    if not url:
        _mark_terminal(
            job,
            JOB_FAILED,
            code="UrlLost",
            message="产物地址在上游响应里找不到了，请重新渲染",
        )
        db.commit()
        return
    await _store_artifact(
        db, job, url, preserve_cancel=job.provider == PROVIDER_FACESWAP
    )


def _trim(body: Dict[str, Any], *, url_limit: int = 1024) -> Dict[str, Any]:
    """原始响应按字段截断后入库：留结构、砍长度。

    方舟任务体里是 URL、状态、用量，值都很短；真撑爆 JSON 列的是以后可能加的长字段，
    而那类值对排障没有意义。
    """
    trimmed: Dict[str, Any] = {}
    for key, value in (body or {}).items():
        if isinstance(value, str):
            if key == "task_id":
                trimmed[key] = value
            else:
                limit = url_limit if key in ("url", "video_url", "output_url") else 1024
                trimmed[key] = value[:limit]
        elif isinstance(value, (dict, list, int, float, bool)) or value is None:
            trimmed[key] = value
        else:
            trimmed[key] = str(value)[:1024]
    return trimmed


# ---- 一轮 tick --------------------------------------------------------------


def _due_poll_ids(db: Session) -> List[int]:
    """到点该重查的上游视频任务。"""
    due_before = db_now() - timedelta(seconds=settings.MEDIA_POLL_INTERVAL)
    now = db_now()
    return [
        int(job_id)
        for job_id in db.execute(
            select(MediaJob.id)
            .where(MediaJob.kind == KIND_VIDEO)
            .where(_claim_available(now))
            .where(
                or_(
                    MediaJob.status.in_((JOB_RUNNING, JOB_DOWNLOADING)),
                    # 自愈：被旧版本上游 queued 回声打回排队态的遗留行（见 _poll）。
                    # 三个条件同时满足才是「已提交但掉队」的作业；真排队的作业
                    # submitted_at 为空，绝不能从这条路走——那会变成重复提交、重复扣费。
                    and_(
                        MediaJob.status == JOB_QUEUED,
                        MediaJob.submitted_at.is_not(None),
                        MediaJob.remote_task_id.is_not(None),
                    ),
                )
            )
            .where(MediaJob.submitted_at.is_not(None))
            .where(
                or_(MediaJob.last_polled_at.is_(None), MediaJob.last_polled_at < due_before)
            )
            .order_by(MediaJob.last_polled_at.is_(None).desc(), MediaJob.id)
            .limit(MEDIA_TICK_BATCH)
        ).scalars().all()
    ]


def _due_download_ids(db: Session) -> List[int]:
    """拿到 URL 却没存下来的（进程死在转存中途，或轮询刚置成这个状态）。"""
    now = db_now()
    return [
        int(job_id)
        for job_id in db.execute(
            select(MediaJob.id)
            .where(MediaJob.status == JOB_DOWNLOADING)
            .where(MediaJob.submitted_at.is_not(None))
            .where(_claim_available(now))
            .order_by(MediaJob.id)
            .limit(MEDIA_TICK_BATCH)
        ).scalars().all()
    ]


def _due_image_ids(db: Session) -> List[int]:
    """图片作业里「上个进程死在同步调用里」的那一种遗留。

    图片没有外部任务 id，``running`` 且已提交只可能是崩在中途——本进程里那次调用要么
    已经返回、要么此刻正在 :data:`_IN_FLIGHT` 里，而后者在下面会被滤掉。待提交的队头
    不在这里取，它和视频走同一条并发口子（见 :func:`_due_submit_ids`）。
    """
    now = db_now()
    return [
        int(job_id)
        for job_id in db.execute(
            select(MediaJob.id)
            .where(MediaJob.kind == KIND_IMAGE)
            .where(MediaJob.status == JOB_RUNNING)
            .where(MediaJob.submitted_at.is_not(None))
            .where(_claim_available(now))
            .order_by(MediaJob.id)
            .limit(MEDIA_TICK_BATCH)
        ).scalars().all()
    ]


def _slot_counts(db: Session) -> Dict[Tuple[int, str], int]:
    """每个 ``(owner, kind)`` 现在占着几个上游位子。"""
    rows = db.execute(
        select(MediaJob.owner_id, MediaJob.kind, func.count(MediaJob.id))
        .where(MediaJob.status.in_(tuple(JOB_ACTIVE_STATES)))
        .group_by(MediaJob.owner_id, MediaJob.kind)
    ).all()
    return {(int(owner), str(kind)): int(count) for owner, kind, count in rows}


def _limits() -> Dict[str, int]:
    return {KIND_VIDEO: settings.VIDEO_MAX_INFLIGHT, KIND_IMAGE: settings.IMAGE_MAX_INFLIGHT}


def _due_submit_ids(db: Session) -> List[int]:
    """两类作业共用的提交口子：每个 ``(owner, kind)`` 只取够位子的队头。

    图片也必须走这里——它没有外部任务、看起来「一条同步调用而已」，但账号级的并发
    额度是**图片和视频一起数**的。以前只有视频受约束，一次「全片重渲」十几个镜头会把
    图片同步调用一次性打出去，撞回一堆 429，而 429 又让作业回队列重排，等于自己
    把自己堵死。
    """
    occupied = _slot_counts(db)
    limits = _limits()
    picked: List[int] = []
    groups = db.execute(
        select(MediaJob.owner_id, MediaJob.kind)
        .where(MediaJob.status == JOB_QUEUED)
        .where(MediaJob.submitted_at.is_(None))
        .group_by(MediaJob.owner_id, MediaJob.kind)
        .order_by(MediaJob.owner_id, MediaJob.kind)
    ).all()
    for owner, kind in groups:
        available = limits.get(kind, 1) - occupied.get((int(owner), kind), 0)
        if available <= 0:
            continue
        ids = db.execute(
            select(MediaJob.id)
            .where(MediaJob.owner_id == owner)
            .where(MediaJob.kind == kind)
            .where(MediaJob.status == JOB_QUEUED)
            .where(MediaJob.submitted_at.is_(None))
            .order_by(MediaJob.id)
            .limit(min(available, MEDIA_TICK_BATCH))
        ).scalars().all()
        picked.extend(int(job_id) for job_id in ids)
    return picked


# ---- 尾帧链式渲染 ------------------------------------------------------------

# 链式作业在 request 里的形状：
# ``{"chain": {"enabled": True, "prev_job_id": 123, "prev_shot_order": 2,
# "injected": False}}``。prev_job_id 是入队时快照的上一镜**视频作业 id**，
# 之后上镜重做不影响本次衔接（与 publish_job 的 sources 快照同一哲学）。
CHAIN_KEY = "chain"


def _chain_spec(job: MediaJob) -> Optional[Dict[str, Any]]:
    if job.kind != KIND_VIDEO:
        return None
    chain = (job.request or {}).get(CHAIN_KEY)
    return chain if isinstance(chain, dict) and chain.get("enabled") else None


def _apply_chain_gate(db: Session, submit_ids: List[int]) -> List[int]:
    """从待提交名单里滤掉链式未就绪的作业，上游已死的当场判死。

    三种结局：上游成功且尾帧落盘 → 放行；上游还在跑/尾帧还在转存 → 安静留在
    队列（不占位子、不耗 attempts，下一轮 tick 再看）；上游失败/取消/过期或作业
    行消失 → 本作业判终态失败，错误里点名镜号，让人按顺序重渲。
    """
    if not submit_ids:
        return []
    rows = db.scalars(select(MediaJob).where(MediaJob.id.in_(submit_ids))).all()
    ready: List[int] = []
    for job in rows:
        chain = _chain_spec(job)
        if chain is None:
            ready.append(job.id)
            continue
        prev = db.get(MediaJob, int(chain.get("prev_job_id") or 0))
        shot_order = chain.get("prev_shot_order")
        if prev is None or prev.owner_id != job.owner_id:
            _mark_terminal(
                job,
                JOB_FAILED,
                code="ChainPrevMissing",
                message=f"链式渲染的上游作业（第 {shot_order} 镜）已不存在，请重新渲染这一镜",
            )
            db.commit()
            continue
        if prev.status in JOB_FINAL_STATES and prev.status != JOB_SUCCEEDED:
            _mark_terminal(
                job,
                JOB_FAILED,
                code="ChainBroken",
                message=(
                    f"链式渲染中断：第 {shot_order} 镜的片段未成功（{prev.status}），"
                    "请先重渲该镜，再重试后面的镜头"
                ),
            )
            db.commit()
            continue
        if prev.status != JOB_SUCCEEDED or not prev.last_frame_rel_path:
            # 上游在途，或视频成功了尾帧还在下载：这一轮不提交也不报错。
            logger.info("chain job %s waiting for prev job %s", job.id, prev.id)
            continue
        ready.append(job.id)
    return ready


async def _inject_chain_frame(db: Session, job: MediaJob) -> None:
    """提交前把上一镜尾帧换成本作业的首帧输入。

    替换结果持久化进 ``request.images`` 并打 ``injected`` 标记：media_job.request
    的职责就是「这次实际发了什么」，重启续跑时也不能把同一替换做两遍。原首帧引用
    被覆盖是刻意的——链式模式下首帧的唯一合法来源就是上镜尾帧。
    """
    chain = _chain_spec(job)
    if chain is None or chain.get("injected"):
        return
    prev = db.get(MediaJob, int(chain.get("prev_job_id") or 0))
    if (
        prev is None
        or prev.owner_id != job.owner_id
        or prev.status != JOB_SUCCEEDED
        or not prev.last_frame_rel_path
    ):
        # gate 已挡过一轮，走到这里是竞态或尾帧被清：判死比重试安全，重试只会再撞一次。
        raise MediaJobError(
            f"第 {chain.get('prev_shot_order')} 镜的尾帧不可用，无法衔接，请重新渲染上一镜"
        )
    request = dict(job.request or {})
    request["images"] = [
        {"role": ROLE_FIRST_FRAME, "rel_path": prev.last_frame_rel_path}
    ]
    chain = dict(chain)
    chain["injected"] = True
    request[CHAIN_KEY] = chain
    job.request = request
    db.commit()
    logger.info(
        "chain frame injected: job=%s prev_job=%s frame=%s",
        job.id,
        prev.id,
        prev.last_frame_rel_path,
    )


def _expire_stale(db: Session, now: datetime) -> int:
    """老到上游大概已经不收查询的作业，本地判死并让出并发位子。"""
    cutoff = now - timedelta(seconds=settings.MEDIA_JOB_STALE_SECONDS)
    ids = [
        int(job_id)
        for job_id in db.execute(
            select(MediaJob.id)
            .where(MediaJob.created_at < cutoff)
            .where(MediaJob.status.notin_(tuple(JOB_FINAL_STATES)))
            .order_by(MediaJob.id)
            .limit(MEDIA_TICK_BATCH)
        ).scalars().all()
    ]
    if not ids:
        return 0
    hours = settings.MEDIA_JOB_STALE_SECONDS // 3600
    db.execute(
        update(MediaJob)
        .where(MediaJob.id.in_(ids))
        .values(
            status=JOB_EXPIRED,
            error_code="StaleJob",
            error_msg=f"超过 {hours} 小时仍未拿到结果，本地判死；如仍需要请重新渲染",
            finished_at=now,
        )
    )
    db.commit()
    logger.warning("expired %s media job(s) that outlived the upstream window", len(ids))
    return len(ids)


async def _advance(job_id: int) -> None:
    """推进一条作业，一条一个 session。

    ``Session`` 不是并发安全的，而一轮里会 ``gather`` 多条——与
    ``services/workflows/exec.py`` 里并行组「一步一 session」同一处理。
    """
    db = SessionLocal()
    claim_until: Optional[datetime] = None
    try:
        claimed = _claim_job(db, job_id)
        if claimed is None:
            return
        job, claim_until = claimed
        if job.status == JOB_CANCELLED:
            return
        if job.provider == PROVIDER_FACESWAP:
            await _advance_faceswap(db, job)
            return
        config = _config_for(db, job)
        db.refresh(job)
        if job.status == JOB_CANCELLED:
            return
        if config is None:
            _mark_terminal(
                job,
                JOB_FAILED,
                code="NoModelConfig",
                message=f"模型配置 {job.model_config_id} 已被删除，请重新渲染",
            )
            db.commit()
            return

        if job.status == JOB_DOWNLOADING:
            await _resume_download(db, job)
        elif job.kind == KIND_IMAGE and job.status == JOB_QUEUED:
            await _submit(db, job, config)
        elif job.kind == KIND_IMAGE and job.status == JOB_RUNNING:
            # 上个进程死在同步调用中途：没有外部任务可接，重来一次。
            job.submitted_at = None
            db.commit()
            await _submit(db, job, config)
        elif job.kind == KIND_VIDEO and job.status == JOB_QUEUED:
            if job.submitted_at is not None and job.remote_task_id:
                # 掉队的已提交作业（_due_poll_ids 的自愈分支捞回来的）：归位到
                # running 后接着轮询，绝不能走 _submit——方舟任务已经建过、钱已扣。
                logger.warning(
                    "media job self-healed from orphaned queued state: id=%s remote=%s",
                    job.id,
                    job.remote_task_id,
                )
                if not _commit_nonterminal(db, job, {"status": JOB_RUNNING}):
                    return
                await _poll(db, job, config)
            else:
                await _submit(db, job, config)
        elif job.kind == KIND_VIDEO and job.status == JOB_RUNNING:
            await _poll(db, job, config)
    except Exception as exc:  # noqa: BLE001 - 单条作业的失败不能拖垮整个循环
        db.rollback()
        fresh = db.get(MediaJob, job_id)
        if fresh is None:
            logger.error("media job vanished mid-flight: id=%s error=%s", job_id, exc, exc_info=True)
            return
        try:
            _on_failure(db, fresh, exc)
        except Exception:  # noqa: BLE001 - 连失败都写不进去就是数据库本身的问题
            logger.exception("media job failure could not be persisted: id=%s", job_id)
    finally:
        if claim_until is not None:
            try:
                _release_claim(db, job_id, claim_until)
            except Exception:  # noqa: BLE001 - 租约到期后会自行接管
                db.rollback()
                logger.exception("media job claim release failed: id=%s", job_id)
        db.close()
        _IN_FLIGHT.discard(job_id)


def _config_for(db: Session, job: MediaJob) -> Optional[ModelConfig]:
    """按作业记下的配置 id 取凭证。

    取的是 id 而不是「当前默认」：默认位随时会换，一条已经花了钱的作业要用当时那一份
    跑完，否则用户改配置会把进行中的渲染指到另一个模型上去。
    """
    if job.model_config_id is None:
        return None
    return db.get(ModelConfig, job.model_config_id)


async def run_tick() -> int:
    """扫一遍作业表并推进它够得着的每一条，返回本轮派发的条数。

    先判死超龄的（让出位子），再取遗留图片、待提交（图片与视频共用同一套位子算法）、
    待轮询任务、待转存。几批的状态条件互不重叠，所以可以并发跑；唯一要滤的是本进程已
    经在跑的那几条。
    """
    db = SessionLocal()
    try:
        _expire_stale(db, db_now())
        images = _due_image_ids(db)
        submits = _apply_chain_gate(db, _due_submit_ids(db))
        polls = _due_poll_ids(db)
        downloads = _due_download_ids(db)
    finally:
        db.close()

    ids = [
        job_id
        for job_id in dict.fromkeys([*images, *submits, *polls, *downloads])
        if job_id not in _IN_FLIGHT
    ][:MEDIA_TICK_BATCH]
    if not ids:
        return 0

    _IN_FLIGHT.update(ids)
    results = await asyncio.gather(*[_advance(job_id) for job_id in ids], return_exceptions=True)
    for job_id, result in zip(ids, results):
        if isinstance(result, BaseException):
            # _advance 自己兜异常；走到这里说明兜异常的过程中又炸了（比如数据库断了）。
            _IN_FLIGHT.discard(job_id)
            logger.error("media advance escaped its own handler: id=%s error=%s", job_id, result)
    return len(ids)


# ---- 常驻循环 ---------------------------------------------------------------

_LOOP_TASK: Optional[asyncio.Task] = None
_LOOP_STOP: Optional[asyncio.Event] = None


async def _loop() -> None:
    logger.info(
        "media job loop started: video_inflight=%s image_inflight=%s poll=%.1fs",
        settings.VIDEO_MAX_INFLIGHT,
        settings.IMAGE_MAX_INFLIGHT,
        settings.MEDIA_POLL_INTERVAL,
    )
    assert _LOOP_STOP is not None
    while not _LOOP_STOP.is_set():
        handled = 0
        try:
            handled = await run_tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 循环不能因为一轮失败就退出
            logger.exception("media job loop tick failed")
        # 空转时歇得久一点：没有作业时这个循环的唯一成本就是每次 tick 的几条查询。
        idle = settings.MEDIA_LOOP_IDLE if handled else settings.MEDIA_LOOP_IDLE * 4
        try:
            await asyncio.wait_for(_LOOP_STOP.wait(), timeout=idle)
        except asyncio.TimeoutError:
            pass
    logger.info("media job loop stopped")


def start_loop() -> None:
    """在 lifespan 里调用：起常驻循环。重复调用是幂等的。"""
    global _LOOP_TASK, _LOOP_STOP
    if _LOOP_TASK is not None and not _LOOP_TASK.done():
        return
    _LOOP_STOP = asyncio.Event()
    _LOOP_TASK = asyncio.create_task(_loop())
    # asyncio 只弱引用任务，不留强引用它可能在跑完前被回收（同 app/background.py 的理由）。
    _LOOP_REFS.add(_LOOP_TASK)
    _LOOP_TASK.add_done_callback(_LOOP_REFS.discard)


_LOOP_REFS: Set[asyncio.Task] = set()


async def stop_loop() -> None:
    """关停：先置停止位再等收尾。等不到就取消——作业状态都在库里，下个进程接着跑。"""
    global _LOOP_TASK, _LOOP_STOP
    if _LOOP_STOP is not None:
        _LOOP_STOP.set()
    task = _LOOP_TASK
    _LOOP_TASK = None
    if task is None:
        return
    try:
        await asyncio.wait_for(task, timeout=5.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()


# ---- 取消与清理 -------------------------------------------------------------


async def cancel(db: Session, owner_id: int, job_id: int) -> MediaJob:
    """取消一条作业。

    没提交的只改本地状态；已提交且还在上游排队的要跟着发 DELETE，否则上游会照常把
    这条跑完并计费。已经完成的不给取消——那个动作要删产物，语义是「重做」，界面上
    应该走重做而不是取消。
    """
    job = db.get(MediaJob, job_id)
    if job is None or job.owner_id != owner_id:
        # 别人的作业与不存在同样处理：按 id 试探不出这张表里有哪些行。
        raise LookupError("作业不存在")
    if job.status == JOB_SUCCEEDED:
        raise MediaJobError("该渲染已经完成，请直接重做而不是取消")
    if job.status in (JOB_CANCELLED, JOB_EXPIRED, JOB_FAILED):
        return job

    if job.provider == PROVIDER_FACESWAP:
        if job.remote_task_id and job.status in (JOB_QUEUED, JOB_RUNNING):
            config = (
                db.get(ModelConfig, job.model_config_id)
                if job.model_config_id
                else default_model_config(db, job.owner_id, ModelPurpose.FACE_SWAP)
            )
            if config is not None and config.owner_id == job.owner_id and config.purpose == ModelPurpose.FACE_SWAP.value:
                try:
                    await faceswap.cancel(config, _faceswap_task_id(job))
                except Exception as exc:  # noqa: BLE001 - 上游取消失败不改变本地取消事实
                    logger.warning(
                        "upstream faceswap cancel failed, cancelling locally anyway: job=%s error=%s",
                        job.id,
                        exc,
                    )
    elif job.kind == KIND_VIDEO and job.remote_task_id and job.status in (JOB_QUEUED, JOB_RUNNING):
        config = _config_for(db, job)
        if config is not None:
            try:
                await ark.cancel_video_task(config, str(job.remote_task_id))
            except Exception as exc:  # noqa: BLE001 - 上游取消失败不改变本地已经放弃这个事实
                logger.warning("upstream cancel failed, cancelling locally anyway: job=%s error=%s", job.id, exc)

    _mark_terminal(job, JOB_CANCELLED, message="用户取消")
    db.commit()
    logger.info("media job cancelled: id=%s kind=%s", job.id, job.kind)
    return job


def prune_jobs(keep_days: Optional[int] = None) -> int:
    """删掉「既太老、又不是任何镜头当前指针」的失败/取消/判死记录（它们没有产物）。

    带产物的成功作业**不在清理范围内**：那一行可能就是镜头现在指着的那一份，删它等于
    删用户的成片。产物目录的清理跟着项目删除走（``store.delete_project_dir``）；按龄
    清文件要等界面上有了「历史渲染挑一版」才做得对——在那之前删文件就是删作品。
    """
    days = keep_days if keep_days is not None else settings.VIDEO_RETENTION_DAYS
    db = SessionLocal()
    try:
        cutoff = db_now() - timedelta(days=days)
        ids = [
            int(job_id)
            for job_id in db.execute(
                select(MediaJob.id)
                .where(MediaJob.created_at < cutoff)
                .where(MediaJob.status.in_((JOB_FAILED, JOB_CANCELLED, JOB_EXPIRED)))
                .where(MediaJob.rel_path.is_(None))
            ).scalars().all()
        ]
        if not ids:
            return 0
        wanted = set(ids)
        # 镜头指着的失败也要留下：那是这个镜头「为什么是红的」的唯一解释。
        referenced = set(
            db.execute(
                select(VideoShot.image_job_id).where(VideoShot.image_job_id.in_(wanted))
            ).scalars().all()
        ) | set(
            db.execute(
                select(VideoShot.video_job_id).where(VideoShot.video_job_id.in_(wanted))
            ).scalars().all()
        )
        doomed = [job_id for job_id in ids if job_id not in referenced]
        if not doomed:
            return 0
        db.execute(delete(MediaJob).where(MediaJob.id.in_(doomed)))
        db.commit()
        logger.info("pruned %s media job row(s) older than %s day(s)", len(doomed), days)
        return len(doomed)
    finally:
        db.close()


# ---- 读侧 -------------------------------------------------------------------


def jobs_by_ids(db: Session, owner_id: int, job_ids: List[int]) -> Dict[int, MediaJob]:
    """工作台一次取回多条作业（详情接口按镜头批量读，避免 N+1）。"""
    ids = [job_id for job_id in job_ids if job_id]
    if not ids:
        return {}
    rows = db.execute(
        select(MediaJob).where(MediaJob.owner_id == owner_id, MediaJob.id.in_(ids))
    ).scalars().all()
    return {job.id: job for job in rows}
