"""换脸供应商协议与媒体作业分流：HTTP 形状、重试、取消竞态与产物转存。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.crypto import encrypt
from app.database import Base
from app.models.entities import MediaJob, ModelConfig
from app.models.schemas import ModelPurpose
from app.services.media import (
    BIZ_VIDEO_SHOT,
    JOB_CANCELLED,
    JOB_DOWNLOADING,
    JOB_EXPIRED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    KIND_VIDEO,
    PROVIDER_FACESWAP,
)
from app.services.media import ark, faceswap, jobs
from app.services.media import store as media_store
from app.timeutil import db_now

OWNER = 1
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 32
LONG_URL = "https://cdn.example.com/output.mp4?signature=" + "x" * 3000


class Upstream:
    def __init__(self, monkeypatch) -> None:
        self.requests: list[httpx.Request] = []
        self.responses: dict[tuple[str, str], list] = {}
        self.error: Exception | None = None
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if self.error is not None:
                raise self.error
            queue = self.responses.get((request.method, request.url.path))
            if not queue:
                raise AssertionError(f"unexpected request: {request.method} {request.url}")
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)

        def factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", factory)

    def route(self, method: str, path: str, *responses) -> None:
        self.responses.setdefault((method, path), []).extend(responses)

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


@pytest.fixture()
def config() -> ModelConfig:
    return ModelConfig(
        owner_id=OWNER,
        purpose=ModelPurpose.FACE_SWAP.value,
        title="测试换脸服务",
        model_name="face-model",
        base_url="https://swap.example.com/",
        api_key_enc=encrypt("sk-face-test"),
        is_default=True,
        last_test_ok=True,
    )


@pytest.fixture()
def upstream(monkeypatch) -> Upstream:
    return Upstream(monkeypatch)


def test_submit_path_auth_and_idempotency_payload(config, upstream):
    upstream.route("POST", "/v1/swap", {"task_id": "task-1", "status": "pending"})

    task = asyncio.run(
        faceswap.submit(
            config,
            model="face-model",
            source_url="https://media/source.mp4",
            target_url="https://media/face.png",
            start_s=1.5,
            duration_s=3,
            strength=0.65,
            idempotency_key="business-key",
        )
    )

    assert upstream.body() == {
        "model": "face-model",
        "source_url": "https://media/source.mp4",
        "target_url": "https://media/face.png",
        "start_s": 1.5,
        "duration_s": 3,
        "strength": 0.65,
        "idempotency_key": "business-key",
    }
    assert upstream.requests[0].headers["Authorization"] == "Bearer sk-face-test"
    assert (task.task_id, task.status) == ("task-1", JOB_QUEUED)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("queued", JOB_QUEUED),
        ("pending", JOB_QUEUED),
        ("running", JOB_RUNNING),
        ("processing", JOB_RUNNING),
        ("succeeded", JOB_SUCCEEDED),
        ("completed", JOB_SUCCEEDED),
        ("success", JOB_SUCCEEDED),
        ("failed", JOB_FAILED),
        ("cancelled", JOB_CANCELLED),
        ("canceled", JOB_CANCELLED),
        ("expired", JOB_EXPIRED),
    ],
)
def test_status_aliases(raw, expected):
    assert faceswap.normalize_status(raw) == expected


def test_poll_parses_output_and_error(config, upstream):
    upstream.route(
        "GET",
        "/v1/tasks/task-9",
        {"task_id": "task-9", "status": "completed", "output_url": LONG_URL},
        {
            "task_id": "task-9",
            "status": "failed",
            "error": {"code": "NoFace", "message": "未检测到人脸"},
        },
    )
    task = asyncio.run(faceswap.poll(config, "task-9"))
    assert (task.status, task.output_url) == (JOB_SUCCEEDED, LONG_URL)

    task = asyncio.run(faceswap.poll(config, "task-9"))
    assert (task.error_code, task.error_message) == ("NoFace", "未检测到人脸")


def test_cancel_and_read_only_probe(config, upstream):
    upstream.route("POST", "/v1/tasks/task-9/cancel", {"status": "cancelled"})
    upstream.route("GET", "/v1/health", {"status": "ok"})

    asyncio.run(faceswap.cancel(config, "task-9"))
    ok, message = asyncio.run(faceswap.probe(config))

    assert ok and "健康检查" in message
    assert [(request.method, request.url.path) for request in upstream.requests] == [
        ("POST", "/v1/tasks/task-9/cancel"),
        ("GET", "/v1/health"),
    ]
    assert upstream.body() == {}


@pytest.mark.parametrize(
    "status,retriable", [(429, True), (500, True), (503, True), (400, False), (401, False), (403, False), (404, False)]
)
def test_http_error_classification(config, upstream, status, retriable):
    upstream.route(
        "POST",
        "/v1/swap",
        httpx.Response(status, json={"error": {"code": "UpstreamCode", "message": "detail"}}),
    )
    with pytest.raises(faceswap.FaceSwapError) as caught:
        asyncio.run(
            faceswap.submit(
                config,
                model="m",
                source_url="source",
                target_url="target",
                idempotency_key="same-key",
            )
        )
    assert (caught.value.code, caught.value.retriable, caught.value.status_code) == (
        "UpstreamCode",
        retriable,
        status,
    )
    assert "detail" in str(caught.value)


@pytest.mark.parametrize(
    "exc,code", [(httpx.ConnectError("dns"), "NetworkError"), (httpx.ReadTimeout("slow"), "Timeout")]
)
def test_network_and_timeout_are_retriable(config, upstream, exc, code):
    upstream.error = exc
    with pytest.raises(faceswap.FaceSwapError) as caught:
        asyncio.run(faceswap.poll(config, "task-1"))
    assert (caught.value.code, caught.value.retriable) == (code, True)


def test_unknown_status_and_missing_task_id_are_bad_responses(config, upstream):
    with pytest.raises(faceswap.FaceSwapError, match="未知任务状态"):
        faceswap.normalize_status("mystery")
    upstream.route("POST", "/v1/swap", {"status": "queued"})
    with pytest.raises(faceswap.FaceSwapError, match="task_id"):
        asyncio.run(
            faceswap.submit(config, model="m", source_url="s", target_url="t", idempotency_key="k")
        )


LIMITS = SimpleNamespace(
    IMAGE_MAX_INFLIGHT=1,
    VIDEO_MAX_INFLIGHT=1,
    MEDIA_IMAGE_MAX_BYTES=1024,
    MEDIA_VIDEO_MAX_BYTES=2048,
    MEDIA_POLL_INTERVAL=-1.0,
    MEDIA_LOOP_IDLE=0.01,
    MEDIA_JOB_STALE_SECONDS=48 * 3600,
    MEDIA_IMAGE_TRANSPORT="data_url",
    PUBLIC_MEDIA_BASE_URL="",
    VIDEO_RETENTION_DAYS=30,
)


@pytest.fixture(autouse=True)
def no_leftover_in_flight():
    original = set(jobs._IN_FLIGHT)
    jobs._IN_FLIGHT.clear()
    yield
    jobs._IN_FLIGHT.clear()
    jobs._IN_FLIGHT.update(original)


@pytest.fixture()
def db(engine, monkeypatch, tmp_path, config):
    maker = sessionmaker(bind=engine, future=True)
    session = maker()
    monkeypatch.setattr("app.database.SessionLocal", maker)
    monkeypatch.setattr(jobs, "SessionLocal", maker)
    monkeypatch.setattr(jobs, "settings", LIMITS)
    monkeypatch.setattr(
        media_store,
        "settings",
        SimpleNamespace(upload_media_path=tmp_path, UPLOAD_MEDIA_URL="/uploads"),
    )
    monkeypatch.setattr(media_store, "_IMAGE_MAX_BYTES", 1024)
    monkeypatch.setattr(media_store, "_VIDEO_MAX_BYTES", 2048)
    config.id = None
    session.add(config)
    session.commit()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def engine(tmp_path):
    db_engine = create_engine(
        f"sqlite:///{tmp_path / 'faceswap.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=db_engine)
    try:
        yield db_engine
    finally:
        db_engine.dispose()


class FakeFaceSwap:
    def __init__(self, monkeypatch) -> None:
        self.submits: list[dict] = []
        self.polls: list[str] = []
        self.cancels: list[str] = []
        self.states: list[faceswap.FaceSwapTask] = []
        self.submit_error: Exception | None = None
        self.submit_state: faceswap.FaceSwapTask | None = None
        self.on_submit = None
        self.on_poll = None
        monkeypatch.setattr(faceswap, "submit", self._submit)
        monkeypatch.setattr(faceswap, "poll", self._poll)
        monkeypatch.setattr(faceswap, "cancel", self._cancel)

    async def _submit(self, config, **kwargs):
        self.submits.append({"config": config.id, **kwargs})
        if self.on_submit is not None:
            await self.on_submit()
        if self.submit_error is not None:
            raise self.submit_error
        if self.submit_state is not None:
            return self.submit_state
        return faceswap.FaceSwapTask(
            task_id="shared-task", status=JOB_QUEUED, raw={"task_id": "shared-task", "status": "queued"}
        )

    async def _poll(self, config, task_id):
        self.polls.append(task_id)
        if self.on_poll is not None:
            await self.on_poll()
        if not self.states:
            raise AssertionError("no poll state prepared")
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    async def _cancel(self, config, task_id):
        self.cancels.append(task_id)


@pytest.fixture()
def fake_faceswap(monkeypatch) -> FakeFaceSwap:
    return FakeFaceSwap(monkeypatch)


@pytest.fixture()
def fake_ark(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("faceswap provider must not call Ark generation APIs")

    for name in ("generate_image", "submit_video", "get_video_task", "cancel_video_task"):
        monkeypatch.setattr(ark, name, forbidden)
    state = SimpleNamespace(downloads=[], error=None, bytes=MP4)

    async def download(url, *, max_bytes, timeout=None):
        state.downloads.append(url)
        if state.error is not None:
            raise state.error
        return state.bytes

    monkeypatch.setattr(ark, "download", download)
    return state


def _tick(db) -> int:
    db.rollback()
    handled = asyncio.run(jobs.run_tick())
    db.rollback()
    db.expire_all()
    return handled


def _queued(db, *, biz_id: int = 11, **over) -> MediaJob:
    request = {
        "project_id": 7,
        "model_name": "request-model",
        "source_url": "https://media/source.mp4",
        "target_url": "https://media/face.png",
        "start_s": 1,
        "duration_s": 3,
        "idempotency_key": "stable-business-key",
    }
    request.update(over.pop("request", {}))
    job = jobs.enqueue(
        db,
        OWNER,
        kind=KIND_VIDEO,
        provider=PROVIDER_FACESWAP,
        biz_type=BIZ_VIDEO_SHOT,
        biz_id=biz_id,
        request=request,
    )
    for key, value in over.items():
        setattr(job, key, value)
    db.commit()
    return job


def test_faceswap_submit_poll_download_without_ark_generation(db, fake_faceswap, fake_ark):
    fake_faceswap.states = [
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_RUNNING,
            raw={"task_id": "shared-task", "status": "processing"},
        ),
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_SUCCEEDED,
            output_url=LONG_URL,
            raw={"task_id": "shared-task", "status": "completed", "output_url": LONG_URL},
        ),
    ]
    job = _queued(db)

    assert job.model_config_id is None and job.model_name == "request-model"
    assert _tick(db) == 1
    db.refresh(job)
    assert (job.status, job.remote_task_id, job.attempts) == (
        JOB_RUNNING,
        jobs._faceswap_remote_key("shared-task"),
        1,
    )
    assert job.submitted_at is not None
    assert fake_faceswap.submits[0]["model"] == "request-model"
    assert fake_faceswap.submits[0]["strength"] == 0.8
    assert fake_faceswap.submits[0]["idempotency_key"] == "stable-business-key"

    _tick(db)
    db.refresh(job)
    assert job.status == JOB_RUNNING

    _tick(db)
    db.refresh(job)
    assert job.status == JOB_SUCCEEDED and job.rel_path.endswith(".mp4")
    assert job.response["output_url"] == LONG_URL
    assert fake_ark.downloads == [LONG_URL]
    assert fake_faceswap.polls == ["shared-task", "shared-task"]
    assert len(fake_faceswap.submits) == 1


def test_concurrent_workers_claim_job_once(db, fake_faceswap):
    job = _queued(db)

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_submit():
            entered.set()
            await release.wait()

        fake_faceswap.on_submit = hold_submit
        first = asyncio.create_task(jobs._advance(job.id))
        await entered.wait()
        await jobs._advance(job.id)
        release.set()
        await first

    asyncio.run(run())
    db.refresh(job)
    assert len(fake_faceswap.submits) == 1
    assert job.status == JOB_RUNNING
    assert job.claim_until is None


def test_faceswap_requires_tested_default_config(db, fake_faceswap, fake_ark):
    config = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.FACE_SWAP.value))
    config.last_test_ok = False
    job = _queued(db)
    db.commit()

    _tick(db)
    db.refresh(job)
    assert (job.status, job.error_code) == (JOB_FAILED, "ConfigNotTested")
    assert fake_faceswap.submits == [] and fake_ark.downloads == []


@pytest.mark.parametrize("status", [JOB_RUNNING, JOB_DOWNLOADING])
def test_faceswap_config_retest_does_not_abandon_submitted_job(
    db, fake_faceswap, fake_ark, status
):
    config = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.FACE_SWAP.value))
    task_id = "shared-task"
    response = {"task_id": task_id, "output_url": LONG_URL}
    job = _queued(
        db,
        status=status,
        submitted_at=db_now(),
        remote_task_id=jobs._faceswap_remote_key(task_id),
        response=response,
    )
    fake_faceswap.states = [
        faceswap.FaceSwapTask(
            task_id=task_id,
            status=JOB_RUNNING,
            raw={"task_id": task_id, "status": "running"},
        )
    ]
    config.last_test_ok = False
    db.commit()

    _tick(db)
    db.refresh(job)

    assert job.status != JOB_FAILED and job.error_code != "ConfigNotTested"
    if status == JOB_RUNNING:
        assert fake_faceswap.polls == [task_id]
    else:
        assert job.status == JOB_SUCCEEDED and fake_ark.downloads == [LONG_URL]


def test_faceswap_submit_error_retries_with_same_idempotency_key(db, fake_faceswap, fake_ark):
    job = _queued(db)
    fake_faceswap.submit_error = faceswap.FaceSwapError("network", code="NetworkError", retriable=True)

    _tick(db)
    db.refresh(job)
    assert (job.status, job.submitted_at, job.attempts, job.error_code) == (
        JOB_QUEUED,
        None,
        1,
        "NetworkError",
    )

    fake_faceswap.submit_error = None
    _tick(db)
    db.refresh(job)
    assert job.status == JOB_RUNNING and job.attempts == 2
    assert [call["idempotency_key"] for call in fake_faceswap.submits] == [
        "stable-business-key",
        "stable-business-key",
    ]


def test_faceswap_poll_failure_does_not_download_unconfirmed_output(db, fake_faceswap, fake_ark):
    fake_faceswap.states = [
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_RUNNING,
            output_url=LONG_URL,
            raw={"task_id": "shared-task", "status": "running", "output_url": LONG_URL},
        ),
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_SUCCEEDED,
            output_url=LONG_URL,
            raw={"task_id": "shared-task", "status": "completed", "output_url": LONG_URL},
        ),
    ]
    job = _queued(db)
    _tick(db)

    async def fail_poll():
        raise faceswap.FaceSwapError("network", code="NetworkError", retriable=True)

    fake_faceswap.on_poll = fail_poll
    _tick(db)
    db.refresh(job)
    assert job.status == JOB_RUNNING and job.submitted_at is not None
    assert fake_ark.downloads == []

    fake_faceswap.on_poll = None
    _tick(db)
    db.refresh(job)
    assert job.status == JOB_RUNNING and fake_ark.downloads == []
    _tick(db)
    db.refresh(job)
    assert job.status == JOB_SUCCEEDED
    assert len(fake_faceswap.submits) == 1
    assert fake_ark.downloads == [LONG_URL]


def test_faceswap_uses_config_bound_at_enqueue(db, fake_faceswap, fake_ark):
    original = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.FACE_SWAP.value))
    job = _queued(db, model_config_id=original.id)
    replacement = ModelConfig(
        owner_id=OWNER,
        purpose=ModelPurpose.FACE_SWAP.value,
        title="后来新增的默认服务",
        model_name="replacement-model",
        base_url="https://other.example.com",
        api_key_enc=encrypt("sk-other"),
        is_default=True,
        last_test_ok=True,
    )
    original.is_default = False
    db.add(replacement)
    db.commit()

    _tick(db)

    assert fake_faceswap.submits[0]["config"] == original.id
    assert fake_faceswap.submits[0]["model"] == "request-model"


def test_faceswap_download_retry_never_resubmits_or_repolls(db, fake_faceswap, fake_ark):
    fake_faceswap.states = [
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_SUCCEEDED,
            output_url=LONG_URL,
            raw={"task_id": "shared-task", "status": "completed", "output_url": LONG_URL},
        )
    ]
    job = _queued(db)
    fake_ark.error = ark.ArkError("download timeout", code="DownloadTimeout", retriable=True)

    _tick(db)  # submit
    _tick(db)  # poll + failed download
    db.refresh(job)
    submitted_at = job.submitted_at
    assert (job.status, job.remote_task_id) == (
        JOB_DOWNLOADING,
        jobs._faceswap_remote_key("shared-task"),
    )
    assert job.submitted_at == submitted_at

    fake_ark.error = None
    _tick(db)  # resume download only
    db.refresh(job)
    assert job.status == JOB_SUCCEEDED
    assert job.submitted_at == submitted_at and job.attempts == 1
    assert len(fake_faceswap.submits) == 1 and fake_faceswap.polls == ["shared-task"]
    assert fake_ark.downloads == [LONG_URL, LONG_URL]


def test_faceswap_long_task_id_fits_unique_key_without_losing_upstream_id():
    task_id = "vendor-task-" + "x" * 200
    remote_key = jobs._faceswap_remote_key(task_id)
    job = MediaJob(
        owner_id=1,
        provider="faceswap",
        kind=KIND_VIDEO,
        biz_type=BIZ_VIDEO_SHOT,
        biz_id="1",
        model_name="face-model",
        status=JOB_RUNNING,
        request={},
        response={"task_id": task_id},
        remote_task_id=remote_key,
    )

    assert len(remote_key) == 64
    assert jobs._faceswap_task_id(job) == task_id
    assert jobs._faceswap_remote_key(task_id) == remote_key

    job.response = None
    with pytest.raises(jobs.MediaJobError, match="完整上游任务 id"):
        jobs._faceswap_task_id(job)


def test_faceswap_submit_persists_canonical_long_id_from_id_alias(db, fake_faceswap, fake_ark):
    task_id = "vendor-" + "x" * 1500
    fake_faceswap.submit_state = faceswap.FaceSwapTask(
        task_id=task_id,
        status=JOB_QUEUED,
        raw={"id": task_id, "status": "queued"},
    )
    job = _queued(db)

    _tick(db)
    db.refresh(job)

    assert job.remote_task_id == jobs._faceswap_remote_key(task_id)
    assert job.response["task_id"] == task_id
    assert jobs._faceswap_task_id(job) == task_id


def test_faceswap_cancel_uses_bare_remote_id(db, fake_faceswap, fake_ark):
    job = _queued(db, status=JOB_RUNNING, submitted_at=db_now(), remote_task_id="faceswap:shared-task")

    asyncio.run(jobs.cancel(db, OWNER, job.id))

    assert fake_faceswap.cancels == ["shared-task"]
    db.refresh(job)
    assert job.status == JOB_CANCELLED


@pytest.mark.parametrize("stage", ["submit", "poll", "download"])
def test_cancel_during_faceswap_io_is_not_overwritten(
    db, fake_faceswap, fake_ark, monkeypatch, stage
):
    fake_faceswap.states = [
        faceswap.FaceSwapTask(
            task_id="shared-task",
            status=JOB_SUCCEEDED,
            output_url=LONG_URL,
            raw={"task_id": "shared-task", "status": "completed", "output_url": LONG_URL},
        )
    ]
    job = _queued(db)

    async def cancel_now():
        await jobs.cancel(db, OWNER, job.id)

    if stage == "submit":
        fake_faceswap.on_submit = cancel_now
        _tick(db)
    elif stage == "poll":
        _tick(db)
        fake_faceswap.on_poll = cancel_now
        _tick(db)
    else:
        _tick(db)

        async def cancel_download(url, *, max_bytes, timeout=None):
            fake_ark.downloads.append(url)
            await jobs.cancel(db, OWNER, job.id)
            return MP4

        monkeypatch.setattr(ark, "download", cancel_download)
        _tick(db)

    db.refresh(job)
    assert job.status == JOB_CANCELLED and job.rel_path is None
    if stage == "submit":
        assert fake_faceswap.cancels == ["shared-task"]
        assert job.response["task_id"] == "shared-task"
    if stage == "download":
        assert fake_ark.downloads == [LONG_URL]


def test_faceswap_shares_existing_video_slots(db, fake_faceswap):
    db.add(
        MediaJob(
            owner_id=OWNER,
            provider="ark",
            kind=KIND_VIDEO,
            biz_type=BIZ_VIDEO_SHOT,
            biz_id="other",
            model_name="ark-video",
            status=JOB_RUNNING,
            submitted_at=db_now(),
            remote_task_id="ark-task",
            request={"project_id": 7},
        )
    )
    _queued(db)
    db.commit()

    assert jobs._due_submit_ids(db) == []
    assert fake_faceswap.submits == []
