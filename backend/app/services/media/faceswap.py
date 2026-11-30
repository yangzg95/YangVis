"""通用换脸服务与火山 AI MediaKit 的异步协议客户端。

通用协议使用 ``/v1/swap``、``/v1/tasks/{id}``、逐任务 cancel 与 ``/v1/health``。
火山 AI MediaKit 使用 ``/api/v1/tools/face-swap-video``、``/api/v1/tasks/{id}``
与批量 ``/api/v1/tasks/terminate``，按 Base URL 自动分流。凭证和地址均来自
``ModelConfig``；本模块不负责作业重试或产物转存。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

from app.crypto import decrypt
from app.models.entities import ModelConfig
from app.services.media import (
    JOB_CANCELLED,
    JOB_EXPIRED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
)

logger = logging.getLogger("yangvis.media.faceswap")

SWAP_PATH = "/v1/swap"
TASKS_PATH = "/v1/tasks"
HEALTH_PATH = "/v1/health"
DEFAULT_TIMEOUT = 60.0

VOLC_HOST = "mediakit.cn-beijing.volces.com"
VOLC_API_PREFIX = "/api/v1"
VOLC_SWAP_PATH = "/tools/face-swap-video"
VOLC_TASKS_PATH = "/tasks"
VOLC_TERMINATE_PATH = "/tasks/terminate"
VOLC_PROBE_TASK_ID = "yangvis-connectivity-probe-00000000"

_STATUS_ALIASES = {
    "queued": JOB_QUEUED,
    "pending": JOB_QUEUED,
    "running": JOB_RUNNING,
    "processing": JOB_RUNNING,
    "succeeded": JOB_SUCCEEDED,
    "success": JOB_SUCCEEDED,
    "completed": JOB_SUCCEEDED,
    "done": JOB_SUCCEEDED,
    "failed": JOB_FAILED,
    "error": JOB_FAILED,
    "cancelled": JOB_CANCELLED,
    "canceled": JOB_CANCELLED,
    "expired": JOB_EXPIRED,
}


class FaceSwapError(ValueError):
    """换脸服务拒绝请求、响应异常或网络失败。

    ``retriable`` 由作业层决定是否重排：限流、上游 5xx、网络错误与超时可重试，
    其余 4xx 与原样返回的业务错误不可重试。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int = 0,
        retriable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retriable = retriable


@dataclass(frozen=True)
class FaceSwapTask:
    task_id: str
    status: str
    output_url: str = ""
    error_code: str = ""
    error_message: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


def normalize_status(value: Any) -> str:
    """把常见上游别名归一到 ``media_job`` 的状态词表。"""
    status = str(value or "").strip().lower()
    try:
        return _STATUS_ALIASES[status]
    except KeyError:
        raise FaceSwapError(
            f"换脸服务返回未知任务状态：{value!r}", code="BadResponse"
        ) from None


def _headers(config: ModelConfig) -> Dict[str, str]:
    api_key = decrypt(config.api_key_enc) if config.api_key_enc else ""
    if not api_key:
        raise FaceSwapError(
            "该模型配置没有 api_key：换脸服务必须带密钥", code="NoApiKey", status_code=401
        )
    return {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}


def _url(config: ModelConfig, path: str) -> str:
    return f"{(config.base_url or '').rstrip('/')}{path}"


def is_volcengine(config: ModelConfig) -> bool:
    try:
        parsed = urlparse((config.base_url or "").strip())
        return parsed.hostname == VOLC_HOST and parsed.path.rstrip("/") == VOLC_API_PREFIX
    except ValueError:
        return False


def protocol_name(config: ModelConfig) -> str:
    return "volcengine" if is_volcengine(config) else "generic"


def _raise_volc_business_error(body: dict, status_code: int = 200) -> None:
    if body.get("success") is not False:
        return
    error = body.get("error")
    if not isinstance(error, dict):
        error = {}
    code = str(error.get("code") or body.get("code") or "UpstreamError")
    message = str(error.get("message") or body.get("message") or "上游没有给出原因")
    param = str(error.get("param") or "")
    detail = f"（{param}）" if param else ""
    retriable = status_code == 429 or status_code >= 500
    if retriable:
        text = f"火山换脸服务暂时不可用（{status_code} {code}）：{message[:300]}"
    else:
        text = f"火山换脸调用失败（{status_code} {code}）：{message[:300]}{detail}"
    raise FaceSwapError(
        text, code=code, status_code=status_code, retriable=retriable
    )


def _error_detail(response: httpx.Response) -> Tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        body = None
    code = message = ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "")
            message = str(error.get("message") or "")
        elif error is not None:
            message = str(error)
        code = code or str(body.get("code") or body.get("error_code") or "")
        message = message or str(body.get("message") or "")
    if not (code or message):
        message = response.text[:300]
    return code, message


def _describe_error(response: httpx.Response) -> FaceSwapError:
    code, message = _error_detail(response)
    status = response.status_code
    detail = f"：{message[:300]}" if message else ""
    if status == 429:
        text = f"换脸服务限流，稍后自动重试（{code or status}）{detail}"
        retriable = True
    elif status >= 500:
        text = f"换脸服务异常（{status}），稍后自动重试{detail}"
        retriable = True
    else:
        text = f"换脸服务调用失败（{status} {code or 'HTTPError'}）{detail or '：上游没有给出原因'}"
        retriable = False
    return FaceSwapError(
        text, code=code or f"HTTP{status}", status_code=status, retriable=retriable
    )


async def _request_json(
    config: ModelConfig,
    method: str,
    path: str,
    *,
    payload: Optional[dict] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method, _url(config, path), headers=_headers(config), json=payload
            )
    except httpx.TimeoutException as exc:
        raise FaceSwapError(
            f"换脸服务响应超时（{timeout:.0f}s）：{exc}",
            code="Timeout",
            retriable=True,
        ) from exc
    except httpx.HTTPError as exc:
        raise FaceSwapError(
            f"无法连接换脸服务：{exc}", code="NetworkError", retriable=True
        ) from exc

    if response.status_code >= 300:
        raise _describe_error(response)
    try:
        body = response.json()
    except ValueError as exc:
        raise FaceSwapError(
            f"换脸服务返回的不是 JSON：{response.text[:200]!r}", code="BadResponse"
        ) from exc
    if not isinstance(body, dict):
        raise FaceSwapError("换脸服务返回的 JSON 顶层不是对象", code="BadResponse")
    return body


def _task_from_body(body: dict, *, fallback_id: str = "", require_id: bool = False) -> FaceSwapTask:
    task_id = str(body.get("task_id") or body.get("id") or fallback_id or "")
    if require_id and not task_id:
        raise FaceSwapError("创建换脸任务没有返回 task_id", code="BadResponse")
    error = body.get("error")
    if isinstance(error, dict):
        error_code = str(error.get("code") or "")
        error_message = str(error.get("message") or "")
    else:
        error_code = str(body.get("error_code") or "")
        error_message = str(error or "")
    result = body.get("result")
    result = result if isinstance(result, dict) else {}
    return FaceSwapTask(
        task_id=task_id,
        status=normalize_status(body.get("status") or JOB_QUEUED),
        output_url=str(body.get("output_url") or result.get("video_url") or ""),
        error_code=error_code,
        error_message=error_message,
        raw=body,
    )


def _volc_submit_payload(
    *, source_url: str, target_url: str, idempotency_key: str
) -> dict:
    payload = {
        "video_url": source_url,
        "face_mappings": [{"target_face_url": target_url}],
    }
    if idempotency_key:
        if len(idempotency_key) > 64 or any(
            not 0x20 <= ord(char) <= 0x7E for char in idempotency_key
        ):
            raise FaceSwapError(
                "火山幂等键 client_token 最多 64 个可打印 ASCII 字符",
                code="BadClientToken",
            )
        payload["client_token"] = idempotency_key
    return payload


async def submit(
    config: ModelConfig,
    *,
    model: str,
    source_url: str,
    target_url: str,
    start_s: float = 0.0,
    duration_s: Optional[float] = None,
    strength: float = 0.8,
    idempotency_key: str = "",
) -> FaceSwapTask:
    """创建换脸任务；幂等键由业务侧提供并原样透传。"""
    if is_volcengine(config):
        body = await _request_json(
            config,
            "POST",
            VOLC_SWAP_PATH,
            payload=_volc_submit_payload(
                source_url=source_url,
                target_url=target_url,
                idempotency_key=idempotency_key,
            ),
        )
        _raise_volc_business_error(body)
        task = _task_from_body(body, require_id=True)
        logger.info("volcengine faceswap task created: id=%s", task.task_id)
        return task

    payload = {
        "model": model,
        "source_url": source_url,
        "target_url": target_url,
        "start_s": start_s,
        "duration_s": duration_s,
        "strength": strength,
        "idempotency_key": idempotency_key,
    }
    body = await _request_json(config, "POST", SWAP_PATH, payload=payload)
    task = _task_from_body(body, require_id=True)
    logger.info("faceswap task created: id=%s model=%s", task.task_id, model)
    return task


async def poll(config: ModelConfig, task_id: str) -> FaceSwapTask:
    """查询一次换脸任务。"""
    prefix = VOLC_TASKS_PATH if is_volcengine(config) else TASKS_PATH
    body = await _request_json(config, "GET", f"{prefix}/{quote(task_id, safe='')}")
    if is_volcengine(config):
        _raise_volc_business_error(body)
    return _task_from_body(body, fallback_id=task_id)


async def cancel(config: ModelConfig, task_id: str) -> None:
    """请求上游取消任务；本地是否取消仍由作业层决定。"""
    if is_volcengine(config):
        body = await _request_json(
            config,
            "POST",
            VOLC_TERMINATE_PATH,
            payload={"task_ids": [task_id]},
        )
        _raise_volc_business_error(body)
        result = body.get("result")
        result = result if isinstance(result, dict) else {}
        failed = result.get("terminate_failed_tasks") or []
        if failed:
            item = failed[0] if isinstance(failed[0], dict) else {}
            error = item.get("error")
            error = error if isinstance(error, dict) else {}
            code = str(error.get("code") or item.get("code") or "TerminateFailed")
            message = str(
                error.get("message") or item.get("message") or item.get("reason") or "上游拒绝取消"
            )
            raise FaceSwapError(
                f"火山换脸取消失败（{code}）：{message[:300]}", code=code
            )
        logger.info("volcengine faceswap task cancelled: id=%s", task_id)
        return

    await _request_json(
        config, "POST", f"{TASKS_PATH}/{quote(task_id, safe='')}/cancel", payload={}
    )
    logger.info("faceswap task cancelled: id=%s", task_id)


async def probe(config: ModelConfig) -> Tuple[bool, str]:
    """只读探测，不创建换脸任务、不产生计费。"""
    if is_volcengine(config):
        try:
            await _request_json(
                config, "GET", f"{VOLC_TASKS_PATH}/{VOLC_PROBE_TASK_ID}", timeout=10.0
            )
        except FaceSwapError as exc:
            lowered = exc.__str__().lower()
            if exc.code == "InvalidParameter" and "task" in lowered and any(
                token in lowered for token in ("not found", "not exist", "不存在")
            ):
                return True, (
                    "火山 AI MediaKit 地址与鉴权通过（只读探测，不产生换脸计费）；"
                    "模型效果、素材格式与计费权限请以 3 秒试换为准"
                )
            logger.warning("volcengine faceswap probe failed for config %s: %s", config.id, exc)
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 - 探测失败只反馈给设置页
            logger.warning("volcengine faceswap probe errored for config %s: %s", config.id, exc)
            return False, f"调用失败：{str(exc)[:200]}"
        return False, "火山只读探测意外查到了任务，请检查探测任务 ID"

    try:
        await _request_json(config, "GET", HEALTH_PATH, timeout=10.0)
    except FaceSwapError as exc:
        logger.warning("faceswap probe failed for config %s: %s", config.id, exc)
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 - 探测失败只反馈给设置页
        logger.warning("faceswap probe errored for config %s: %s", config.id, exc)
        return False, f"调用失败：{str(exc)[:200]}"
    return True, "连接成功（换脸服务健康检查通过）"
