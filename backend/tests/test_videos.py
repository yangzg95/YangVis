"""短视频的服务层：分镜清洗、镜头时间轴、首帧与片段入队、删除闸门与序列化。

脚本那条两步流程（模型调用 → 创作卡 + 分镜）在 ``test_workflow_flows.py`` 里测；这里
接在它后面——从「分镜已经落进 ``video_shot``」开始，那一段不碰服务商：``render_frames``
只往 ``media_job`` 写一行 ``queued``，真正的 HTTP 在 ``test_media_ark.py`` 与
``test_media_jobs.py``。产物目录一律指到 pytest 的临时目录，不碰真实部署的 uploads/。

断言的重点始终是**唯一事实源**：状态与产物路径只在作业行上，镜头行只有一个指针，
项目行连指针都不留（封面按 ``biz_type`` + ``biz_id`` 查最新那条成功的）。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.crypto import encrypt
from app.database import Base, get_db
from app.deps import require_user
from app.main import app
from app.models.entities import (
    MaterialAsset,
    McpServer,
    MediaJob,
    ModelConfig,
    PublishJob,
    VideoCharacter,
    VideoProject,
    VideoShot,
    Workflow,
    WorkflowRun,
    WorkflowRunStep,
)
from app.models.schemas import CurrentUser, MediaJobOut, ModelPurpose, VideoScriptStepOut
from app.services.media import (
    BIZ_VIDEO_COVER,
    BIZ_VIDEO_SHOT,
    JOB_CANCELLED,
    JOB_DOWNLOADING,
    JOB_EXPIRED,
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    KIND_IMAGE,
    KIND_VIDEO,
    MODE_FIRST_FRAME,
    MODE_FIRST_LAST_FRAME,
    MODE_REFERENCE,
    MODE_T2V,
    ROLE_FIRST_FRAME,
    ROLE_REFERENCE_IMAGE,
    ROLE_REFERENCE_VIDEO,
)
from app.services.characters import service as character_service
from app.services.characters import store as character_store
from app.services.characters.service import CharacterService
from app.services.characters.store import store_character_image
from app.services.media import store as media_store
from app.services.media.tts import TtsError
from app.services.materials import KIND_IMAGE as MATERIAL_IMAGE
from app.services.materials import KIND_VIDEO as MATERIAL_VIDEO
from app.services.materials import service as material_service
from app.services.materials import store as material_store
from app.services.materials.store import store_material
from app.services.materials.service import MaterialService
from app.services.videos.normalize import (
    MAX_SHOTS_FROM_MODEL,
    SHOT_MAX_S,
    checkup_from_model,
    drama_checkup,
    drama_story_error,
    normalize_brief,
    normalize_story,
    shots_from_model,
    text_of,
)
from app.services.videos import service as video_service
from app.services.videos.service import VideoService, _script_inputs
from app.services.workflows import (
    RUN_FAILED,
    RUN_PENDING,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    STEP_RUNNING,
    STEP_SUCCEEDED,
    SUBJECT_ANALYZING,
    SUBJECT_ERROR,
    SUBJECT_READY,
    SUBJECT_VIDEO_PROJECT,
)
from app.services.workflows.builtin import seed_builtin_workflows
from app.services.workflows.defs import WorkflowService

settings = get_settings()
OWNER = 1
OTHER = 2

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 32
WEBM = b"\x1a\x45\xdf\xa3\x01\x00\x00\x00\x00\x00\x00\x1f" + b"0" * 32
NOT_MEDIA = b"<html><script>alert(1)</script></html>"


@pytest.fixture()
def engine(tmp_path):
    # 文件库：与 flows 测试同一理由——引擎里的步骤自开 session，共享一条连接的内存库
    # 会让它们互相看不见对方写的行。
    db_engine = create_engine(
        f"sqlite:///{tmp_path / 'videos.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=db_engine)
    try:
        yield db_engine
    finally:
        db_engine.dispose()


@pytest.fixture(autouse=True)
def media_dir(tmp_path, monkeypatch):
    """把产物目录与 URL 前缀指到临时目录：断言 cover_url 时不碰真实上传盘。

    素材库落盘用的是它自己模块里那份 settings，所以两个模块都要指过来——镜头引用
    素材时，`render_frames` 会真的按 rel_path 读文件。
    """
    fake = SimpleNamespace(
        upload_media_path=tmp_path,
        UPLOAD_MEDIA_URL="/uploads",
        MATERIAL_MAX_IMAGE_BYTES=settings.MATERIAL_MAX_IMAGE_BYTES,
        MATERIAL_MAX_VIDEO_BYTES=settings.MATERIAL_MAX_VIDEO_BYTES,
        CHARACTER_MAX_PER_OWNER=settings.CHARACTER_MAX_PER_OWNER,
        CHARACTER_TRASH_TTL_SECONDS=settings.CHARACTER_TRASH_TTL_SECONDS,
    )
    monkeypatch.setattr(media_store, "settings", fake)
    monkeypatch.setattr(material_store, "settings", fake)
    # 人物库的形象图与配额闸门各读自己模块的 settings，要指到同一份临时盘配置。
    monkeypatch.setattr(character_store, "settings", fake)
    monkeypatch.setattr(character_service, "settings", fake)
    # 视频服务模块直接读 settings.upload_media_path 做产物存在性检查（链式衔接、
    # 成片合成）。它是 Settings 上的 property、实例没有 setter，所以在类上换一个
    # 临时 property：只重定向落盘目录，其余配置仍走真实 settings，monkeypatch 自动还原。
    monkeypatch.setattr(
        type(settings), "upload_media_path", property(lambda self: tmp_path)
    )
    return tmp_path


@pytest.fixture()
def db(engine, monkeypatch):
    maker = sessionmaker(bind=engine, future=True)
    session = maker()
    # 内置流程要 seed：create_project 一落行就认领一条运行，那是它状态的唯一来源。
    seed_builtin_workflows(session)
    session.add(
        ModelConfig(
            owner_id=OWNER,
            purpose=ModelPurpose.CHAT.value,
            title="测试对话模型",
            model_name="unit-test",
            base_url="http://localhost:1/v1",
            is_default=True,
            last_test_ok=True,
        )
    )
    session.commit()
    monkeypatch.setattr("app.database.SessionLocal", maker)
    try:
        yield session
    finally:
        session.close()


def _service(db, owner_id: int = OWNER) -> VideoService:
    return VideoService(db, owner_id)


@pytest.fixture()
def client(db):
    """按 OWNER 身份发请求的 TestClient。

    不进上下文管理器，所以 lifespan 不跑：启动自检那几步要连真库，这里的表已经由
    ``Base.metadata.create_all`` 建好了（与 ``test_materials.py`` 同一姿势）。
    """
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=OWNER, username="u1")
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _image_model(db, owner_id: int = OWNER, *, tested: bool = True) -> ModelConfig:
    config = ModelConfig(
        owner_id=owner_id,
        purpose=ModelPurpose.IMAGE.value,
        title="测试图片模型",
        model_name="doubao-seedream-5-0-pro-260128",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        api_key_enc=encrypt("sk-unit-test"),
        is_default=True,
        last_test_ok=tested,
    )
    db.add(config)
    db.commit()
    return config


def _video_model(
    db,
    owner_id: int = OWNER,
    *,
    tested: bool = True,
    model_name: str = "doubao-seedance-2-0-260128",
) -> ModelConfig:
    config = ModelConfig(
        owner_id=owner_id,
        purpose=ModelPurpose.VIDEO.value,
        title="测试视频模型",
        model_name=model_name,
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        api_key_enc=encrypt("sk-unit-test"),
        is_default=True,
        last_test_ok=tested,
    )
    db.add(config)
    db.commit()
    return config


# Seedance 2.5 接入点 ID 的典型形状（型号段的点在 ID 里是连字符）。
SEEDANCE_25 = "doubao-seedance-2-5-251015"


def _project(db, **overrides) -> VideoProject:
    fields = {
        "title": "季度复盘三步",
        "platform": "douyin",
        "idea": "教普通打工人三步做出老板看得懂的季度复盘",
        "duration_s": None,
        "requirement": None,
        "style": None,
        "params": None,
    }
    fields.update(overrides)
    return _service(db).create_project(**fields)


def _shot(overrides: dict) -> dict:
    """一条够渲染的分镜：只有 image_prompt 是渲染的硬依赖。"""
    row = {
        "duration_s": 5,
        "scene": "办公室工位",
        # 同一场景的默认值：链式衔接认这个标识，测试里要造「换了场景」就单独覆盖它。
        "scene_key": "办公室工位",
        "camera": "推镜",
        "action": "主角抬头",
        "dialogue": "季度复盘不是写文档",
        "on_screen_text": "三步",
        "image_prompt": "竖屏，年轻职员坐在工位上抬头看镜头，暖光",
        "video_prompt": "镜头缓慢推近，人物眨眼",
        "gen_mode": MODE_FIRST_FRAME,
        "material_ids": [],
    }
    row.update(overrides)
    return row


def _material(db, name: str = "主角形象.png", raw: bytes = PNG, owner_id: int = OWNER):
    """素材库里的一条真实素材：走落盘与登记，而不是手搓一行数据库记录。

    库是账号级的，所以创建者要与项目 owner 一致才是「本账号的素材」；传 OTHER 就是
    专门造一条越界的引用，看镜头那边认不认。
    """
    return MaterialService(db, owner_id).add(store_material(owner_id, raw), name)


def _character(
    db,
    name: str = "林小夏",
    owner_id: int = OWNER,
    asset_id: str = "",
    voice_id: str = "",
):
    """人物库里的一个真实角色：走形象图落盘与建档，而不是手搓数据库行。"""
    stored = store_character_image(owner_id, PNG)
    return CharacterService(db, owner_id).create(
        name=name,
        persona="28 岁互联网运营，语速快",
        outfit="米白色西装外套、牛仔裤",
        features="齐肩短发、圆框眼镜",
        stored=stored,
        asset_id=asset_id,
        voice_id=voice_id,
    )


def _shots(db, project_id: int, count: int = 2) -> list[VideoShot]:
    service = _service(db)
    service.save_shots(project_id, [_shot({}) for _ in range(count)])
    return service.shots_of(project_id)


def _rendered(db, project_id: int, count: int = 2) -> tuple[list[VideoShot], list[MediaJob]]:
    """渲好的镜头：作业行标成功、产物真的写进临时盘，``rel_path`` 与那个文件一致。

    ``render_frames`` 只管入队，落盘是常驻循环（作业执行器）干的事，所以「这一镜出片了」
    在测试里要自己把两半都造出来。
    """
    service = _service(db)
    _image_model(db)
    rows = _shots(db, project_id, count)
    jobs = service.render_frames(project_id, [])
    for job in jobs:
        stored = media_store.store_blob(project_id, PNG)
        job.status = JOB_SUCCEEDED
        job.rel_path = stored.rel_path
        job.mime = stored.mime
        job.file_size = stored.size
    db.commit()
    return rows, jobs


# ---- 创建与字段规范化 --------------------------------------------------------


def test_create_project_lands_a_run_and_default_params(db):
    project = _project(db, title=None, style={"visual_style": "胶片质感"}, duration_s=30)

    # 没起名字就从想法里掐一段：列表页得说得出这是哪个片子。
    assert project.title == "教普通打工人三步做出老板看得懂的季度复盘"[:24]
    assert project.params["generate_audio"] is False, "一期不做口播，方舟的默认开必须显式关掉"
    assert project.params["ratio"] == "9:16", "竖屏是产品前提，不能交给上游的 adaptive"
    assert project.brief["duration_s"] == 30, "用户指定过的时长要活到脚本步里"

    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_kind == SUBJECT_VIDEO_PROJECT))
    assert (run.subject_ref, run.status) == (str(project.id), RUN_PENDING)
    assert run.subject_label == project.title


def test_create_project_requires_an_idea(db):
    with pytest.raises(ValueError):
        _service(db).create_project(
            title="只有名字", platform="douyin", idea="   ", duration_s=None,
            requirement=None, style=None, params=None,
        )


def test_create_project_drama_mode_keeps_seed_and_cast(db):
    first = _character(db, "林小夏")
    second = _character(db, "周航")
    project = _service(db).create_project(
        title="对手戏",
        platform="douyin",
        idea="两个同事争项目主导权",
        duration_s=20,
        requirement=None,
        style=None,
        params=None,
        character_ids=[str(first.id), str(second.id), "404"],
        mode="drama",
        story={"conflict": {"party_ids": [str(first.id), str(second.id)], "stake": "主导权"}},
        start_run=False,
    )

    assert project.brief["mode"] == "drama"
    assert project.brief["duration_s"] == 20
    assert project.brief["story"]["conflict"]["party_ids"] == [str(first.id), str(second.id)]
    assert project.character_ids == [str(first.id), str(second.id)]


def test_update_project_keeps_untouched_fields(db):
    project = _project(db, requirement="别出现真人 logo")
    service = _service(db)

    service.update_project(
        project.id, title="改了标题", params={"ratio": "9:16", "fps": 30, "not_a_param": 1}
    )
    db.refresh(project)

    assert project.title == "改了标题"
    assert project.requirement == "别出现真人 logo", "没给的那一栏不该被清掉"
    # 声明之外的键（模型多写的、前端旧版本带来的）落不进来。
    assert "not_a_param" not in project.params
    assert project.params["ratio"] == "9:16"
    assert project.params["resolution"] == "720p", "没给的档位回到默认，而不是留下脏键"

    with pytest.raises(ValueError):
        service.update_project(project.id, title="   ")


def test_script_inputs_are_exactly_the_declared_variables(db):
    """键名与流程声明一字不差：多一个键在 ``create_run`` 那里就是「未知的输入变量」。"""
    project = _project(db)
    workflow = db.scalar(select(Workflow).where(Workflow.slug == "video-script-generation"))
    declared = {item["name"] for item in workflow.input_schema}

    assert set(_script_inputs(project)) == declared


def test_script_inputs_only_attach_the_sections_that_exist(db):
    project = _project(
        db,
        duration_s=30,
        requirement="结尾要一句口号",
        style={"visual_style": "手绘", "persona": "", "palette": "橙黑"},
    )
    inputs = _script_inputs(_service(db).get_project(project.id))
    assert "快手" not in inputs["platform_note"]
    assert "抖音（竖屏" in inputs["platform_note"]
    assert "成片目标时长：30 秒" in inputs["platform_note"]
    assert "手绘" in inputs["style_note"] and "人物设定" not in inputs["style_note"]
    assert "结尾要一句口号" in inputs["requirement_note"]
    assert inputs["max_shots"] == str(settings.VIDEO_MAX_SHOTS)

    plain = _script_inputs(_project(db))
    assert plain["style_note"] == "" and plain["requirement_note"] == ""
    # 键名要跟内置流程声明一致，多一个少一个都在 create_run 那里当场报错。
    assert set(plain) == {
        "idea",
        "platform_note",
        "style_note",
        "characters_note",
        "requirement_note",
        "brief_note",
        "template_note",
        "long_take_note",
        "research_note",
        "max_shots",
    }
    assert plain["template_note"] == ""
    assert plain["long_take_note"] == "", "没开长段的项目不该带长段指令"
    assert plain["research_note"] == "", "建运行时还没联网，资料段必须是空串"
    assert plain["brief_note"] == "", "没改过的创作卡不该被当成用户前提带进去"
    assert plain["characters_note"] == "", "没选角色的项目不该带出角色段落"


def test_confirmed_brief_note_carries_the_card_the_user_edited(db):
    """创作卡被人改过时，重新生成要把这张卡带进策划那一步。"""
    project = _project(db)
    service = _service(db)
    # 直接改项目上的卡，等价于工作台里编辑并保存。
    service.update_project(
        project.id,
        brief={
            "hook_type": "反差",
            "hook": "月薪 3000 和 30000 的区别",
            "structure": ["开场", "对比", "收束"],
        },
    )

    note = service._confirmed_brief_note(service.get_project(project.id))

    assert "钩子类型：反差" in note
    assert "开头钩子：月薪 3000 和 30000 的区别" in note
    assert "段落顺序：开场 → 对比 → 收束" in note
    assert _script_inputs(service.get_project(project.id), note)["brief_note"] == note


# ---- 模型输出的清洗 ----------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [(None, ""), (5, "5"), ("  abc  ", "abc"), ("超长文本一段", "超长文本一")],
)
def test_text_of_stringifies_and_trims(value, expected):
    assert text_of(value, 5) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (5, 5),
        (5.9, 5),
        ("5", 5),
        ("5秒", 5),
        ("约 12 秒", 12),
        ("", 5),
        (True, 5),
        (None, 5),
    ],
)
def test_duration_of_accepts_how_models_write_seconds(raw, expected):
    assert shots_from_model([{"image_prompt": "p", "duration_s": raw}])[0]["duration_s"] == expected


def test_shots_from_model_drops_unusable_rows():
    """非数组 = 一次明确的失败；没有 image_prompt 的那一镜渲染不了，也不替它编。"""
    assert shots_from_model("一、开场\n二、正文") == []
    assert shots_from_model({"shots": [{"image_prompt": "有"}]})[0]["image_prompt"] == "有"
    assert shots_from_model([{"scene": "只有画面描述"}, "不是对象", {"image_prompt": "  "}]) == []


def test_shots_from_model_caps_the_shot_count():
    rows = [{"image_prompt": f"镜头{i}"} for i in range(MAX_SHOTS_FROM_MODEL + 10)]
    assert len(shots_from_model(rows)) == MAX_SHOTS_FROM_MODEL


def test_shots_from_model_never_carries_material_ids():
    """素材引用是人在工作台挑的，不是模型编的：库按账号而非按项目归，模型没有依据。

    所以这一层直接把那个键丢掉——留着一个编出来的 id，报错要等到渲染那一刻才在
    「素材不存在」这种地方炸出来。
    """
    shot = shots_from_model([{"image_prompt": "p", "ref_asset_ids": ["编的1", "编的2"]}])[0]
    assert "ref_asset_ids" not in shot and "material_ids" not in shot


def test_shots_from_model_grows_the_slot_for_long_dialogue():
    """台词念不完就加长这一镜：槽位不够是点「成片」之后才炸的错，这里先补掉。

    口径是 4.5 字/秒、最多提速 1.3 倍：25 字自然要 5.6 秒，压到 1.3 倍也要 4.3 秒，
    所以 4 秒的槽位抬到 5 秒。
    """
    shots = shots_from_model([{"image_prompt": "p", "duration_s": 4, "dialogue": "一" * 25}])
    assert shots[0]["duration_s"] == 5


def test_shots_from_model_fits_slots_two_way_and_never_past_the_window():
    """台词撑不起长槽位就压短，念不完就抬长，两头都不出生成端的 4-15 区间。

    8 字台词自然口播约 1.8 秒、加呼吸余量目标 3 秒，8 秒槽位压到下限 4 秒；
    200 字念不完，抬到 15 秒顶格；无台词空镜不参与换算，原样保留。
    """
    shots = shots_from_model(
        [
            {"image_prompt": "a", "duration_s": 8, "dialogue": "这句话说得很短"},
            {"image_prompt": "b", "duration_s": 4, "dialogue": "长" * 200},
            {"image_prompt": "c", "duration_s": 6, "dialogue": ""},
        ]
    )

    assert [shot["duration_s"] for shot in shots] == [4, SHOT_MAX_S, 6]


def test_shots_from_model_compresses_sparse_dialogue_to_speech_fit_slot():
    """台词稀疏的长镜压到自然口播 + 呼吸余量，压掉成片里的静帧尾巴。"""
    # 18 字：自然 4.0 秒，目标 ceil(4.0*1.12)=5 秒，10 秒槽位压到 5。
    shot = shots_from_model(
        [{"image_prompt": "p", "duration_s": 10, "dialogue": "今天我们来聊聊季度复盘到底应该怎么做"}]
    )[0]
    assert shot["duration_s"] == 5


def test_shots_from_model_still_grows_slot_when_dialogue_overflows():
    """压短不放松念不完的下限：25 字在 4 秒槽里要超速，仍抬到 5 秒。"""
    shots = shots_from_model(
        [{"image_prompt": "p", "duration_s": 4, "dialogue": "一" * 25}]
    )
    assert shots[0]["duration_s"] == 5


def test_shots_from_model_ignores_speaker_label_when_counting_speech():
    """「林小夏：」是说话人前缀不是发音内容，不能把槽位撑大。"""
    shots = shots_from_model(
        [{"image_prompt": "p", "duration_s": 8, "dialogue": "林小夏：今天天气真不错啊"}]
    )
    # 去掉前缀与冒号剩 9 个发音字，目标槽位 3 秒，夹到 4 秒下限。
    assert shots[0]["duration_s"] == 4


def test_shots_from_model_does_not_count_punctuation_as_speech():
    """标点不占发音时间：整句只数汉字，否则一句多逗号的台词会被算成更长。"""
    shots = shots_from_model(
        [{"image_prompt": "p", "duration_s": 4, "dialogue": "，。、；：！？" * 6}]
    )

    assert shots[0]["duration_s"] == 4


def test_shots_from_model_carries_the_scene_key_for_chaining():
    """场景标识是衔接的唯一依据：模型写了就要带下去，超过列宽裁掉而不是丢。"""
    assert shots_from_model([{"image_prompt": "p"}])[0]["scene_key"] == ""
    shot = shots_from_model([{"image_prompt": "p", "scene_key": "办公室工位" * 20}])[0]
    assert len(shot["scene_key"]) == 64


def test_shots_from_model_folds_whitespace_inside_the_scene_key():
    """多空格、全角空格与换行都折成单个半角空格：链式衔接是逐字比较，不能靠模型自觉。"""
    shot = shots_from_model(
        [{"image_prompt": "p", "scene_key": " 办公室　工位 \n"}]
    )[0]
    assert shot["scene_key"] == "办公室 工位"


def test_checkup_reports_delta_adjustments_and_drops():
    raw = {
        "shots": [
            {"image_prompt": "a", "duration_s": 5},
            {"image_prompt": "b", "duration_s": 4, "dialogue": "一" * 25},
            {"scene": "没有首帧提示词，丢掉"},
            "不是对象",
        ]
    }
    report = checkup_from_model(raw, target_s=10)

    assert report["total_s"] == 10
    assert report["delta_s"] == 0
    assert report["dropped_shots"] == 2
    # idx 按落库后的序号：被丢掉的行不占号，所以调时长的是第 2 镜。
    assert report["adjusted"] == [{"idx": 2, "raw_s": 4, "duration_s": 5}]


def test_checkup_without_target_skips_delta_and_clamps_oversized_shots():
    """没给创作卡时长就没有差值；模型给 20 秒无台词，落库夹到 15，体检按落库值说话。"""
    report = checkup_from_model([{"image_prompt": "a", "duration_s": 20}], target_s=None)

    assert report == {
        "target_s": None,
        "total_s": 15,
        "delta_s": None,
        "adjusted": [{"idx": 1, "raw_s": 20, "duration_s": 15}],
        "dropped_shots": 0,
    }


def test_checkup_handles_non_list_shots():
    report = checkup_from_model({"shots": "一、开场\n二、正文"}, target_s=15)

    assert report["total_s"] == 0
    assert report["dropped_shots"] == 0
    assert report["delta_s"] == -15


def test_normalize_story_filters_cast_and_aligns_shot_beats():
    story = normalize_story(
        {
            "logline": "x" * 600,
            "relationships": ["同事", " ", "旧识"],
            "conflict": {"party_ids": ["1", "2", "404"], "stake": "主导权"},
            "cast_goals": [
                {"character_id": "1", "want": "证明自己", "obstacle": "被抢功"},
                {"character_id": "404", "want": "不该出现"},
            ],
            "beats": [
                {"id": "b1", "title": "方案被否", "party_ids": ["1", "2"], "duration_s": 99},
                {"id": "b1", "title": "重复 id 会被重排", "party_ids": ["2"]},
            ],
            "shot_beats": ["b1", "missing", "b2", "b1"],
        },
        character_ids=["1", "2"],
        shot_count=3,
    )

    assert len(story["logline"]) == 512
    assert story["relationships"] == ["同事", "旧识"]
    assert story["conflict"]["party_ids"] == ["1", "2"]
    assert [goal["character_id"] for goal in story["cast_goals"]] == ["1"]
    assert [beat["id"] for beat in story["beats"]] == ["b1", "b2"]
    assert story["beats"][0]["duration_s"] == 60
    assert story["shot_beats"] == ["b1", "", "b2"]


def test_normalize_story_preserves_blank_beat_positions():
    story = normalize_story(
        {
            "beats": [{"id": "b1"}, {"id": "b2"}],
            "shot_beats": ["", "b2"],
        },
        character_ids=["1", "2"],
        shot_count=2,
    )

    assert story["shot_beats"] == ["", "b2"]


def test_normalize_story_repairs_colliding_beat_ids_uniquely():
    story = normalize_story({"beats": [{"id": "b2"}, {"id": "b2"}, {"id": "b1"}]})

    assert [beat["id"] for beat in story["beats"]] == ["b2", "b3", "b1"]


def test_drama_story_error_only_applies_to_drama_mode():
    standard = normalize_brief({"mode": "standard", "story": None})
    drama = normalize_brief(
        {"mode": "drama", "story": {"conflict": {"party_ids": ["1"]}, "beats": []}},
        ["1", "2"],
    )

    assert drama_story_error(standard, ["1", "2"]) is None
    assert "两个不同" in drama_story_error(drama, ["1", "2"])


def test_drama_checkup_flags_missing_opponent_and_progression():
    brief = normalize_brief(
        {
            "mode": "drama",
            "story": {
                "conflict": {"party_ids": ["1", "2"], "stake": "主导权"},
                "beats": [
                    {"id": "b1", "title": "各自准备", "outcome": ""},
                    {"id": "b2", "title": "没有镜头", "outcome": "合作"},
                ],
                "shot_beats": ["b1", "b1"],
            },
        },
        ["1", "2"],
    )
    shots = [
        {"dialogue": "林小夏：我先做方案。", "action": "林小夏打开电脑"},
        {"dialogue": "旁白：时间一点点过去。", "action": "空镜"},
    ]

    report = drama_checkup(
        brief,
        shots,
        ["1", "2"],
        {"1": "林小夏", "2": "周航"},
    )
    codes = {issue["code"] for issue in report["issues"]}

    assert "no_opponent_scene" in codes
    assert "single_party_dialogue" in codes
    assert "no_progression" in codes
    assert "unmapped_beat" in codes


def test_drama_checkup_accepts_real_opponent_scene():
    brief = normalize_brief(
        {
            "mode": "drama",
            "story": {
                "conflict": {"party_ids": ["1", "2"], "stake": "主导权"},
                "beats": [
                    {"id": "b1", "title": "争主导权", "turn": "甲方改需求", "outcome": "合作"},
                    {"id": "b2", "title": "一起交付", "outcome": "成功"},
                ],
                "shot_beats": ["b1", "b2"],
            },
        },
        ["1", "2"],
    )
    shots = [
        {"dialogue": "林小夏：按我的方案来。\n周航：先听甲方的新需求。", "action": "两人争方案"},
        {"dialogue": "林小夏：一起改。\n周航：来得及。", "action": "两人合作"},
    ]

    report = drama_checkup(
        brief,
        shots,
        ["1", "2"],
        {"1": "林小夏", "2": "周航"},
    )

    assert report == {"issues": []}


def test_drama_checkup_accepts_opponent_scene_across_adjacent_shots():
    brief = normalize_brief(
        {
            "mode": "drama",
            "story": {
                "conflict": {"party_ids": ["1", "2"], "stake": "主导权"},
                "beats": [
                    {"id": "b1", "title": "争主导权", "turn": "甲方改需求", "outcome": "结盟"},
                    {"id": "b2", "title": "一起交付", "outcome": "成功"},
                ],
                "shot_beats": ["b1", "b1", "b2"],
            },
        },
        ["1", "2"],
    )
    shots = [
        {"dialogue": "林小夏：按我的方案来。", "action": "林小夏推开方案"},
        {"dialogue": "周航：先听甲方的新需求。", "action": "周航把需求稿拍在桌上"},
        {"dialogue": "林小夏：一起改。\n周航：来得及。", "action": "两人合作"},
    ]

    report = drama_checkup(
        brief,
        shots,
        ["1", "2"],
        {"1": "林小夏", "2": "周航"},
    )

    assert report == {"issues": []}


# ---- 整批保存镜头 ------------------------------------------------------------


def test_save_shots_recomputes_order_and_timeline(db):
    project = _project(db)
    service = _service(db)

    service.save_shots(
        project.id,
        [_shot({"duration_s": 5}), _shot({"duration_s": 20}), _shot({"duration_s": 4})],
    )
    db.expire_all()
    rows = service.shots_of(project.id)

    assert [row.sort_order for row in rows] == [1, 2, 3]
    # 超出 2.0 系窗口的时长夹到 15：总时长算错比少给几秒更难被发现。
    assert [row.duration_s for row in rows] == [5, 15, 4]
    assert [row.start_s for row in rows] == [0, 5, 20]


def test_save_shots_keeps_the_scene_key_and_detail_carries_it_back(db):
    """标识是衔接的唯一依据，所以要存得下、也回得来：工作台改一次就要能看见。"""
    project = _project(db)
    service = _service(db)
    service.save_shots(
        project.id,
        [_shot({"scene_key": "办公室工位"}), _shot({"scene_key": "楼下街道"})],
    )

    rows = service.shots_of(project.id)
    assert [row.scene_key for row in rows] == ["办公室工位", "楼下街道"]
    detail = service.to_detail(service.get_project(project.id))
    assert [shot.scene_key for shot in detail.shots] == ["办公室工位", "楼下街道"]


def test_save_shots_persists_drama_beat_mapping(db):
    first = _character(db, "林小夏")
    second = _character(db, "周航")
    project = _project(db, character_ids=[str(first.id), str(second.id)])
    service = _service(db)
    service.update_project(
        project.id,
        brief={
            "mode": "drama",
            "duration_s": 15,
            "story": {
                "conflict": {"party_ids": [str(first.id), str(second.id)], "stake": "主导权"},
                "beats": [
                    {"id": "b1", "title": "争执", "outcome": "结盟"},
                    {"id": "b2", "title": "合作", "outcome": "交付"},
                ],
            },
        },
    )
    service.save_shots(
        project.id,
        [
            _shot({"dialogue": "林小夏：听我的。\n周航：先分工。"}),
            _shot({"dialogue": "林小夏：一起做。\n周航：现在交付。"}),
        ],
        shot_beats=["b1", "b2"],
    )

    detail = service.to_detail(service.get_project(project.id))
    assert detail.brief.mode == "drama"
    assert detail.brief.story.shot_beats == ["b1", "b2"]
    assert detail.drama_checkup.issues == []

    service.save_shots(
        project.id,
        [_shot({"scene": "争执"}), _shot({"scene": "合作"})],
        shot_beats=["", "b2"],
    )
    detail = service.to_detail(service.get_project(project.id))
    assert detail.brief.story.shot_beats == ["", "b2"]


def test_project_save_does_not_partially_update_beat_mapping(db):
    project = _project(db, mode="drama", story={
        "beats": [{"id": "b1", "title": "争执"}, {"id": "b2", "title": "合作"}],
        "shot_beats": ["b1", "b2"],
    })
    service = _service(db)
    service.save_shots(project.id, [_shot({}), _shot({})], shot_beats=["b1", "b2"])

    service.update_project(project.id, brief={
        "mode": "drama",
        "story": {
            "beats": [{"id": "b1", "title": "争执"}, {"id": "b2", "title": "合作"}],
            "shot_beats": ["", "b2"],
        },
    })

    detail = service.to_detail(service.get_project(project.id))
    assert detail.brief.story.shot_beats == ["b1", "b2"]


def test_save_shots_rejects_mismatched_beat_mapping(db):
    project = _project(db)
    with pytest.raises(ValueError, match="节拍映射数量"):
        _service(db).save_shots(project.id, [_shot({})], shot_beats=[])


def test_save_shots_reorders_beat_mapping_with_shots(db):
    first = _character(db, "林小夏")
    second = _character(db, "周航")
    project = _project(db, character_ids=[str(first.id), str(second.id)])
    service = _service(db)
    service.update_project(
        project.id,
        brief={
            "mode": "drama",
            "story": {
                "conflict": {"party_ids": [str(first.id), str(second.id)]},
                "beats": [
                    {"id": "b1", "title": "争执", "outcome": "结盟"},
                    {"id": "b2", "title": "合作", "outcome": "交付"},
                ],
            },
        },
    )
    service.save_shots(
        project.id,
        [_shot({"scene": "争执"}), _shot({"scene": "合作"})],
        shot_beats=["b1", "b2"],
    )
    saved = service.shots_of(project.id)
    service.save_shots(
        project.id,
        [
            _shot({"id": saved[1].id, "scene": "合作"}),
            _shot({"id": saved[0].id, "scene": "争执"}),
        ],
        shot_beats=["b2", "b1"],
    )

    detail = service.to_detail(service.get_project(project.id))
    assert [shot.scene for shot in detail.shots] == ["合作", "争执"]
    assert detail.brief.story.shot_beats == ["b2", "b1"]


def test_save_shots_clamps_prompts_to_the_ark_limit(db):
    """写入时就截：用户在工作台看到的必须就是实际喂给模型的那段。"""
    project = _project(db)
    service = _service(db)
    service.save_shots(project.id, [_shot({"image_prompt": "字" * (settings.VIDEO_MAX_PROMPT_CHARS + 50)})])

    row = service.shots_of(project.id)[0]
    assert len(row.image_prompt) == settings.VIDEO_MAX_PROMPT_CHARS


def test_save_shots_drops_material_ids_not_in_the_library(db):
    """写入时就对一遍库：别人的 id、已删的 id、手打的 id 一律不留。

    留着它们，报错要等到渲染那一刻才在「素材路径不合法」这种地方炸出来——而那时
    作业行已经入队，用户看到的是「排队中」变成了「失败」。
    """
    project = _project(db)
    service = _service(db)
    mine = _material(db)
    theirs = _material(db, owner_id=OTHER)

    service.save_shots(
        project.id,
        [_shot({"material_ids": [mine.id, theirs.id, "不存在的那条"]})],
    )
    db.expire_all()

    assert service.shots_of(project.id)[0].material_ids == [str(mine.id)]


def test_save_shots_replaces_the_whole_batch(db):
    """数组是全集：没出现的行删掉，出现过的按 id 改——与幻灯片整包保存同一语义。"""
    project = _project(db)
    service = _service(db)
    service.save_shots(project.id, [_shot({}), _shot({})])
    first = service.shots_of(project.id)[0].id

    service.save_shots(project.id, [_shot({"id": first, "scene": "改过的场景"})])
    db.expire_all()
    rows = service.shots_of(project.id)

    assert [row.id for row in rows] == [first]
    assert rows[0].scene == "改过的场景"
    assert rows[0].sort_order == 1


def test_save_shots_rejects_foreign_shot_id_and_oversize_batch(db):
    project = _project(db)
    other = _project(db, idea="另一个项目")
    service = _service(db)
    foreign = _shots(db, other.id, 1)[0].id

    with pytest.raises(ValueError, match="不属于这个项目"):
        service.save_shots(project.id, [_shot({"id": foreign})])

    with pytest.raises(ValueError, match="最多"):
        service.save_shots(
            project.id, [_shot({}) for _ in range(settings.VIDEO_MAX_SHOTS + 1)]
        )


def test_save_shots_defaults_the_gen_mode(db):
    project = _project(db)
    service = _service(db)
    service.save_shots(
        project.id, [_shot({"gen_mode": MODE_T2V}), _shot({"gen_mode": "文生视频"})]
    )
    db.expire_all()

    modes = [row.gen_mode for row in service.shots_of(project.id)]
    assert modes == [MODE_T2V, MODE_FIRST_FRAME], "白名单外的值回落到默认档而不是进库"


def test_smart_default_gen_mode_when_all_cast_assetized(db):
    first = _character(db, "老贾", asset_id="asset-20260720211757-qnrdr")
    second = _character(db, "老林", asset_id="asset-20260720211800-abcde")
    project = _project(db, character_ids=[str(first.id), str(second.id)])
    service = _service(db)

    # 空串模拟模型没输出 gen_mode：整组配满素材时智能默认 reference；
    # 显式选择（t2v）是用户/模型的明确决定，智能默认不得覆盖。
    service.save_shots(project.id, [_shot({"gen_mode": ""}), _shot({"gen_mode": MODE_T2V})])
    modes = [row.gen_mode for row in service.shots_of(project.id)]
    assert modes == [MODE_REFERENCE, MODE_T2V]


def test_smart_default_gen_mode_falls_back_when_asset_not_fully_configured(db):
    with_asset = _character(db, "老贾", asset_id="asset-20260720211757-qnrdr")
    plain = _character(db, "老林")
    project = _project(db, character_ids=[str(with_asset.id), str(plain.id)])
    service = _service(db)

    # 只配了一个角色：参考图档会有镜头缺参考，保守回首帧档。
    service.save_shots(project.id, [_shot({"gen_mode": ""})])
    assert service.shots_of(project.id)[0].gen_mode == MODE_FIRST_FRAME

    # 角色组混入已不存在的残留 id（归一化的漏网场景）：同样不允许默认参考图档。
    project.character_ids = [str(with_asset.id), "999999"]
    db.commit()
    service.save_shots(project.id, [_shot({"gen_mode": ""})])
    assert service.shots_of(project.id)[0].gen_mode == MODE_FIRST_FRAME


# ---- 首帧入队 --------------------------------------------------------------


def test_render_frames_enqueues_one_queued_job_per_shot(db):
    project = _project(db, params={"image_size": "4K", "watermark": True})
    service = _service(db)
    _image_model(db)
    image = _material(db)
    service.save_shots(project.id, [_shot({}), _shot({"material_ids": [str(image.id)]})])
    rows = service.shots_of(project.id)

    jobs = service.render_frames(project.id, [])

    assert len(jobs) == len(rows) == 2
    assert all(job.status == JOB_QUEUED for job in jobs)
    assert [job.biz_type for job in jobs] == [BIZ_VIDEO_SHOT, BIZ_VIDEO_SHOT]
    assert [job.biz_id for job in jobs] == [str(row.id) for row in rows]
    assert [row.image_job_id for row in service.shots_of(project.id)] == [job.id for job in jobs]
    assert jobs[0].model_name == "doubao-seedream-5-0-pro-260128"

    first, second = (job.request for job in jobs)
    assert first["project_id"] == project.id
    assert first["prompt"] == rows[0].image_prompt
    assert first["size"] == "4K" and first["watermark"] is True
    # 素材进库的是 rel_path，base64 到发送那一刻才拼。
    assert first["images"] == [] and second["images"] == [image.rel_path]


def test_render_frames_sends_image_materials_and_records_video_ones(db):
    """视频素材这一期只是被记住，进不了请求体：参考视频要公网可达的地址，而渲染只到首帧。

    所以断言分两半——镜头上两条 id 都在（用户挑的没丢），作业里只有图片那条。
    """
    project = _project(db)
    service = _service(db)
    _image_model(db)
    image = _material(db, "主角形象.png", PNG)
    clip = _material(db, "主角走位.mp4", MP4)

    service.save_shots(project.id, [_shot({"material_ids": [str(image.id), str(clip.id)]})])

    request = service.render_frames(project.id, [])[0].request
    assert request["images"] == [image.rel_path]
    assert service.shots_of(project.id)[0].material_ids == [str(image.id), str(clip.id)]


def test_render_frames_can_target_selected_shots(db):
    project = _project(db)
    service = _service(db)
    _image_model(db)
    rows = _shots(db, project.id, 3)

    jobs = service.render_frames(project.id, [rows[1].id])

    assert [job.biz_id for job in jobs] == [str(rows[1].id)]
    with pytest.raises(ValueError, match="不属于该项目"):
        service.render_frames(project.id, [rows[0].id + 9999])


def test_render_frames_rejects_the_batch_when_a_prompt_is_missing(db):
    """整批拒绝而不是跳过：确认屏上写着 N 张，回来只有 N-1 张最难查。"""
    project = _project(db)
    service = _service(db)
    _image_model(db)
    service.save_shots(project.id, [_shot({}), _shot({"image_prompt": "  "})])

    with pytest.raises(ValueError, match="第 2 镜还没有首帧提示词"):
        service.render_frames(project.id, [])
    assert db.scalar(select(MediaJob.id)) is None


def test_render_frames_needs_a_tested_image_model(db):
    """门槛在取镜头之前：没通过探测就入队，只会留下一批白烧额度的排队作业。"""
    project = _project(db)
    service = _service(db)
    _shots(db, project.id, 1)

    with pytest.raises(ValueError, match="尚未配置图片生成模型"):
        service.render_frames(project.id, [])
    assert db.scalar(select(MediaJob.id)) is None

    _image_model(db, tested=False)
    with pytest.raises(ValueError, match="连通性测试"):
        service.render_frames(project.id, [])
    assert db.scalar(select(MediaJob.id)) is None


def test_render_frames_without_any_shot(db):
    project = _project(db)
    service = _service(db)
    _image_model(db)

    with pytest.raises(ValueError, match="先生成脚本"):
        service.render_frames(project.id, [])


def test_render_cover_addresses_the_project_without_a_pointer(db):
    project = _project(db)
    service = _service(db)
    _image_model(db)
    service.update_project(project.id, publish={"cover_prompt": "封面：三步清单压在画面右侧"})

    job = service.render_cover(project.id)

    assert (job.biz_type, job.biz_id) == (BIZ_VIDEO_COVER, str(project.id))
    assert job.request["prompt"] == "封面：三步清单压在画面右侧"
    assert job.request["images"] == [] and job.request["watermark"] is False


def test_render_cover_falls_back_to_the_hook(db):
    """没有封面描述时退回钩子；两者都空就拒掉，不发一条必然失败的作业。"""
    project = _project(db)
    service = _service(db)
    _image_model(db)
    service.update_project(project.id, brief={"hook": "三步，十分钟，讲完一个季度"})

    assert service.render_cover(project.id).request["prompt"] == "三步，十分钟，讲完一个季度"

    empty = _project(db, idea="另一个想法")
    with pytest.raises(ValueError, match="还没有封面描述"):
        _service(db).render_cover(empty.id)


def test_cancel_a_job_that_belongs_to_the_project(db):
    project = _project(db)
    service = _service(db)
    _image_model(db)
    _shots(db, project.id, 1)
    job = service.render_frames(project.id, [])[0]

    cancelled = asyncio.run(service.cancel_job(project.id, job.id))
    db.expire_all()

    assert cancelled.status == JOB_CANCELLED
    assert service.shots_of(project.id)[0].image_job_id == job.id, "取消不改指针"


def test_cancel_job_rejects_a_job_from_another_project(db):
    project = _project(db)
    other = _project(db, idea="另一个项目")
    service = _service(db)
    _image_model(db)
    _shots(db, other.id, 1)
    job = service.render_frames(other.id, [])[0]

    with pytest.raises(LookupError, match="作业不存在"):
        asyncio.run(service.cancel_job(project.id, job.id))

    db.refresh(job)
    assert job.status == JOB_QUEUED


# ---- 片段入队 --------------------------------------------------------------


def test_render_clips_feeds_the_ready_first_frame(db):
    """首帧档吃的是已经落盘的那张图；参数按**本镜**时长发，一镜一条任务。"""
    project = _project(db, params={"resolution": "1080p", "watermark": True})
    service = _service(db)
    rows, frames = _rendered(db, project.id, 2)
    # 两镜不同时长：片段时长取的是镜头行，不是项目级的成片时长。
    service.save_shots(
        project.id,
        [_shot({"id": rows[0].id, "duration_s": 5}), _shot({"id": rows[1].id, "duration_s": 9})],
    )
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert len(jobs) == 2
    assert all(job.kind == KIND_VIDEO and job.status == JOB_QUEUED for job in jobs)
    assert [job.biz_type for job in jobs] == [BIZ_VIDEO_SHOT, BIZ_VIDEO_SHOT]
    assert [job.biz_id for job in jobs] == [str(row.id) for row in rows]
    assert jobs[0].model_name == "doubao-seedance-2-0-260128"
    fresh = service.shots_of(project.id)
    assert [row.video_job_id for row in fresh] == [job.id for job in jobs]
    assert [row.image_job_id for row in fresh] == [job.id for job in frames], "首帧指针不该被动"

    first, second = (job.request for job in jobs)
    assert first["project_id"] == project.id
    assert first["prompt"] == rows[0].video_prompt
    assert first["images"] == [{"role": ROLE_FIRST_FRAME, "rel_path": frames[0].rel_path}]
    assert first["params"] == {
        "ratio": "9:16",
        "resolution": "1080p",
        "duration": 5,
        "watermark": True,
        "generate_audio": False,
    }
    assert second["params"]["duration"] == 9
    assert "fps" not in first["params"], "方舟没有 fps 这个键，发过去就是白烧一次 400"


def test_render_clips_t2v_sends_no_image(db):
    """纯文生一张图都不给，也不要求先渲首帧——给了图它就变成图生视频了。"""
    project = _project(db)
    service = _service(db)
    _video_model(db)
    service.save_shots(project.id, [_shot({"gen_mode": MODE_T2V})])

    request = service.render_clips(project.id, [])[0].request

    assert request["images"] == []
    assert request["prompt"] == "镜头缓慢推近，人物眨眼"


def test_seedance_25_detection_covers_id_and_series_spellings():
    """接入点 ID 用连字符、系列名用点，两种写法都要认得；2.0 与其他型号不能误判。"""
    assert video_service._is_seedance_25("doubao-seedance-2-5-251015")
    assert video_service._is_seedance_25("doubao-seedance-2.5")
    assert video_service._is_seedance_25("SEEDANCE-2-5-PRO")
    assert not video_service._is_seedance_25("doubao-seedance-2-0-fast-250115")
    assert not video_service._is_seedance_25("doubao-seedance-1-0-pro-250528")
    assert not video_service._is_seedance_25("")


def test_render_clips_seedance_25_first_frame_forces_adaptive_ratio(db):
    """2.5 首帧档显式 ratio 会被上游 400（TaskTypeConstraint）：画幅跟首帧，只能发 adaptive。"""
    project = _project(db, params={"ratio": "9:16", "resolution": "1080p"})
    service = _service(db)
    rows, frames = _rendered(db, project.id, 1)
    _video_model(db, model_name=SEEDANCE_25)

    request = service.render_clips(project.id, [])[0].request

    assert request["images"] == [{"role": ROLE_FIRST_FRAME, "rel_path": frames[0].rel_path}]
    assert request["params"]["ratio"] == "adaptive"
    # 只改画幅口径，其余参数原样：分辨率、本镜时长、音频开关都不受影响。
    assert request["params"]["resolution"] == "1080p"
    assert request["params"]["duration"] == rows[0].duration_s
    assert request["params"]["generate_audio"] is False


def test_render_clips_seedance_25_t2v_keeps_the_explicit_ratio(db):
    """纯文生没有首帧可跟，2.5 仍按项目的显式画幅发，不能一刀切 adaptive。"""
    project = _project(db, params={"ratio": "9:16"})
    service = _service(db)
    _video_model(db, model_name=SEEDANCE_25)
    service.save_shots(project.id, [_shot({"gen_mode": MODE_T2V})])

    request = service.render_clips(project.id, [])[0].request

    assert request["params"]["ratio"] == "9:16"
    assert request["images"] == []


def test_render_clips_seedance_20_first_frame_keeps_the_explicit_ratio(db):
    """老型号的既有行为不能被 2.5 的适配带偏：2.0 首帧档仍吃显式 9:16。"""
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db)  # 默认就是 doubao-seedance-2-0

    request = service.render_clips(project.id, [])[0].request

    assert request["params"]["ratio"] == "9:16"


def test_render_clips_seedance_25_reference_previous_uses_adaptive(db, monkeypatch):
    """2.5 上「参考上一版」可能被判成编辑/延长任务，那两类同样只收 adaptive。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db, model_name=SEEDANCE_25)
    previous = _stored_clip(db, service, project.id)

    request = service.render_clips(project.id, [], reference_previous=True)[0].request

    assert request["images"] == [
        {"role": ROLE_REFERENCE_VIDEO, "rel_path": previous.rel_path},
    ]
    assert request["params"]["ratio"] == "adaptive"


# ---- 尾帧链式渲染 ------------------------------------------------------------


def _clip_with_last_frame(db, project_id: int, shot: VideoShot) -> MediaJob:
    """给镜头挂一条带尾帧产物的成功视频作业（两个文件都真的落在临时盘上）。"""
    video_stored = media_store.store_blob(project_id, MP4)
    frame_stored = media_store.store_blob(project_id, PNG)
    job = MediaJob(
        owner_id=OWNER,
        provider="ark",
        kind=KIND_VIDEO,
        biz_type=BIZ_VIDEO_SHOT,
        biz_id=str(shot.id),
        model_name="doubao-seedance-2-0-260128",
        status=JOB_SUCCEEDED,
        request={},
        rel_path=video_stored.rel_path,
        mime=video_stored.mime,
        file_size=video_stored.size,
        last_frame_rel_path=frame_stored.rel_path,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    shot.video_job_id = job.id
    db.commit()
    return job


def _chain_project(db, **project_overrides):
    params = {"chain_clips": True}
    params.update(project_overrides.pop("params", {}))
    return _project(db, params=params, **project_overrides)


def test_chain_links_each_shot_to_the_clip_made_before_it_in_the_same_batch(db):
    """一次渲全片：每一镜接的是同一批里前一镜刚建的那条作业，不是它上一次的老产物。

    成片用的就是各镜最新成功的片段。接前一镜的旧产物等于把一个已经被这次渲染作废的
    画面缝进新片；接新作业则由执行器等它出片，再注入尾帧。
    """
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 3)  # 首帧全部就绪，片段作业另行挂
    first_old = _clip_with_last_frame(db, project.id, rows[0])
    _clip_with_last_frame(db, project.id, rows[1])
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert "chain" not in jobs[0].request, "项目第一镜是链头，用自己的首帧定调"
    chain_2 = jobs[1].request["chain"]
    chain_3 = jobs[2].request["chain"]
    assert chain_2["enabled"] and chain_2["injected"] is False
    assert chain_2["prev_job_id"] == jobs[0].id and chain_2["prev_shot_order"] == 1
    assert chain_3["prev_job_id"] == jobs[1].id and chain_3["prev_shot_order"] == 2
    assert first_old.status == JOB_SUCCEEDED, "上一版产物还在，只是这次不接它"
    # 入队阶段不替换 images：尾帧注入发生在作业执行的提交前。
    assert jobs[1].request["images"][0]["role"] == ROLE_FIRST_FRAME


def test_chain_only_links_adjacent_shots_of_the_same_scene(db):
    """同场景才链：场景标识换了地方就各自渲各自的。

    把上一个场景的尾帧当这一镜的首帧，画面里会拖进不属于这里的人或物，那种接缝比
    硬切更难看——这正是这一条改成按标识判定的原因。
    """
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 3)
    service.save_shots(
        project.id,
        [
            _shot({"id": rows[0].id, "scene_key": "办公室工位"}),
            _shot({"id": rows[1].id, "scene_key": "办公室工位"}),
            _shot({"id": rows[2].id, "scene_key": "楼下街道"}),
        ],
    )
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert jobs[1].request["chain"]["prev_shot_order"] == 1, "同场景的两镜接上"
    assert "chain" not in jobs[2].request, "镜 3 换了场景，不接镜 2 的尾帧"


def test_chain_skips_shots_without_a_scene_key(db):
    """标识没写 = 场景关系未知，一律不接：存量项目和用户手填的镜头保持老行为。"""
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    service.save_shots(
        project.id, [_shot({"id": rows[0].id, "scene_key": ""}), _shot({"id": rows[1].id, "scene_key": ""})]
    )
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert all("chain" not in job.request for job in jobs)


def test_chain_skips_a_previous_clip_that_has_no_last_frame(db):
    """前一镜是「成功但没有尾帧」的存量片段：不接，也不把它当成还在跑而干等。"""
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    # 只有普通成功片段、没有尾帧：老数据正是这个形状。
    stored = media_store.store_blob(project.id, MP4)
    job = MediaJob(
        owner_id=OWNER, provider="ark", kind=KIND_VIDEO, biz_type=BIZ_VIDEO_SHOT,
        biz_id=str(rows[0].id), model_name="m", status=JOB_SUCCEEDED, request={},
        rel_path=stored.rel_path, mime=stored.mime, file_size=stored.size,
    )
    db.add(job)
    db.commit()
    rows[0].video_job_id = job.id
    db.commit()
    _video_model(db)

    jobs = service.render_clips(project.id, [rows[1].id])

    assert len(jobs) == 1, "接不上就自己渲，不再整批拒绝"
    assert "chain" not in jobs[0].request


def test_chain_skips_a_previous_shot_that_already_failed(db):
    """前一镜这次注定没有产物（失败/取消/过期）：不接，免得被衔接闸门判成连带失败。"""
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    failed = _clip_with_last_frame(db, project.id, rows[0])
    failed.status = JOB_FAILED
    db.commit()
    _video_model(db)

    jobs = service.render_clips(project.id, [rows[1].id])

    assert "chain" not in jobs[0].request


def test_chain_skips_shots_that_cannot_take_a_frame(db):
    """非首帧档接不上：t2v 与参考图档没有可替换的首帧输入，跳过它而不拦整批。"""
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    _clip_with_last_frame(db, project.id, rows[0])
    service.save_shots(
        project.id,
        [_shot({"id": rows[0].id}), _shot({"id": rows[1].id, "gen_mode": MODE_T2V})],
    )
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert len(jobs) == 2
    assert "chain" not in jobs[1].request


def test_chain_off_writes_no_chain_block(db):
    """显式关掉开关：入队形状与链式上线前一字不差。"""
    project = _project(db, params={"chain_clips": False})
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    _video_model(db)

    jobs = service.render_clips(project.id, [])

    assert all("chain" not in job.request for job in jobs)


def test_params_default_links_the_same_scene(db):
    """默认就是「同场景自动衔接」：接不接由分镜师写的标识决定，用户不用再拨开关。"""
    assert _project(db).params["chain_clips"] is True


def test_chain_yields_to_reference_previous(db, monkeypatch):
    """两个开关同时存在时，显式重做动作优先：走参考视频，不写 chain 块。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _chain_project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db)
    previous = _stored_clip(db, service, project.id)

    request = service.render_clips(project.id, [], reference_previous=True)[0].request

    assert "chain" not in request
    assert request["images"] == [
        {"role": ROLE_REFERENCE_VIDEO, "rel_path": previous.rel_path},
    ]


def test_chain_partial_render_follows_the_project_order(db):
    """只渲镜 3：它接的是项目里的镜 2，而不是选中集合里的链头镜 3 自己。"""
    project = _chain_project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 3)
    prev_second = _clip_with_last_frame(db, project.id, rows[1])  # 镜 2 已出片
    _video_model(db)

    jobs = service.render_clips(project.id, [rows[2].id])

    assert len(jobs) == 1
    chain = jobs[0].request["chain"]
    assert chain["prev_shot_order"] == 2 and chain["prev_job_id"] == prev_second.id


def test_render_clips_reference_sends_image_materials_only(db):
    """参考图档与首帧同一取舍：视频素材要公网地址，进不了 base64 那一档。"""
    project = _project(db)
    service = _service(db)
    _video_model(db)
    image = _material(db, "主角形象.png", PNG)
    clip = _material(db, "主角走位.mp4", MP4)
    service.save_shots(
        project.id,
        [_shot({"gen_mode": MODE_REFERENCE, "material_ids": [str(image.id), str(clip.id)]})],
    )

    request = service.render_clips(project.id, [])[0].request

    assert request["images"] == [{"role": ROLE_REFERENCE_IMAGE, "rel_path": image.rel_path}]
    assert service.shots_of(project.id)[0].material_ids == [str(image.id), str(clip.id)]


def _stored_clip(db, service, project_id: int) -> MediaJob:
    """先渲一版并让它真的落盘：「参考上一版」要的就是这份产物（与 ``_rendered`` 同一姿势）。"""
    job = service.render_clips(project_id, [])[0]
    stored = media_store.store_blob(project_id, MP4)
    job.status = JOB_SUCCEEDED
    job.rel_path = stored.rel_path
    job.mime = stored.mime
    job.file_size = stored.size
    db.commit()
    return job


def test_render_clips_can_reference_the_previous_clip(db, monkeypatch):
    """重做时把上一版成片挂成参考视频：沿用形象与运镜，而不是重掷一次骰子。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 1)
    _video_model(db)
    previous = _stored_clip(db, service, project.id)

    job = service.render_clips(project.id, [], reference_previous=True)[0]

    # 首帧**不能**跟着一起发：方舟对首帧/尾帧与参考素材混用直接回 400
    # （InvalidParameter: first/last frame content cannot be mixed with reference
    # media content）。上一版成片已经承载了画面，这一档只发它。
    assert job.request["images"] == [
        {"role": ROLE_REFERENCE_VIDEO, "rel_path": previous.rel_path},
    ]
    assert "@视频1" in job.request["prompt"], "只挂素材不引用，模型可能直接忽略它"
    assert job.request["prompt"].endswith(rows[0].video_prompt)
    # 纯「参考生视频」任务对 ratio/duration 无特殊限制，仍按本镜发；能显式锁定子任务
    # 的 omni_reference_task_type 只有 2.5 支持，2.0 系传不得。
    assert job.request["params"]["ratio"] == "9:16"
    assert "omni_reference_task_type" not in job.request["params"]
    assert service.shots_of(project.id)[0].video_job_id == job.id


def test_render_clips_reference_previous_keeps_reference_images(db, monkeypatch):
    """参考图档的图片素材留着：图片 + 视频的组合参考是允许的，只有首帧/尾帧不行。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    _video_model(db)
    image = _material(db, "主角形象.png", PNG)
    service.save_shots(
        project.id,
        [_shot({"gen_mode": MODE_REFERENCE, "material_ids": [str(image.id)]})],
    )
    previous = _stored_clip(db, service, project.id)

    request = service.render_clips(project.id, [], reference_previous=True)[0].request

    assert request["images"] == [
        {"role": ROLE_REFERENCE_IMAGE, "rel_path": image.rel_path},
        {"role": ROLE_REFERENCE_VIDEO, "rel_path": previous.rel_path},
    ]


def test_render_clips_reference_previous_does_not_need_a_frame(db, monkeypatch):
    """首帧既然不发，「首帧还没出图」那一档就不该再拦着重做。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    _video_model(db)
    rows = _shots(db, project.id, 1)
    assert rows[0].gen_mode == MODE_FIRST_FRAME and rows[0].image_job_id is None
    stored = media_store.store_blob(project.id, MP4)
    previous = MediaJob(
        owner_id=OWNER,
        kind=KIND_VIDEO,
        biz_type=BIZ_VIDEO_SHOT,
        biz_id=str(rows[0].id),
        model_name="doubao-seedance-2-0-260128",
        status=JOB_SUCCEEDED,
        rel_path=stored.rel_path,
        request={"project_id": project.id},
    )
    db.add(previous)
    db.flush()
    rows[0].video_job_id = previous.id
    db.commit()

    job = service.render_clips(project.id, [], reference_previous=True)[0]

    assert job.request["images"] == [
        {"role": ROLE_REFERENCE_VIDEO, "rel_path": stored.rel_path},
    ]
    # 同一个镜头关掉开关就仍然被首帧那一档拦住：开关只改这一档，不是把门槛拆了。
    with pytest.raises(ValueError, match="首帧还没渲出来"):
        service.render_clips(project.id, [])


def test_render_clips_reference_previous_needs_a_stored_clip(db, monkeypatch):
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db)

    with pytest.raises(ValueError, match="还没有可参考的上一版片段"):
        service.render_clips(project.id, [], reference_previous=True)


def test_render_clips_reference_previous_needs_a_public_base(db, monkeypatch):
    """方舟的视频参考只收公网 URL：没配基址就入队前拒掉，别等异步报错才发现。"""
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "")
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db)

    with pytest.raises(ValueError, match="PUBLIC_MEDIA_BASE_URL"):
        service.render_clips(project.id, [], reference_previous=True)


def test_reference_previous_hint_survives_the_prompt_clamp(db, monkeypatch):
    """引用句拼在最前面：480 字上限截掉的是运动提示词的尾巴，不是那句引用。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 1)
    _video_model(db)
    service.save_shots(project.id, [_shot({"id": rows[0].id, "video_prompt": "推" * 600})])
    _stored_clip(db, service, project.id)

    prompt = service.render_clips(project.id, [], reference_previous=True)[0].request["prompt"]

    assert len(prompt) == settings.VIDEO_MAX_PROMPT_CHARS
    assert "@视频1" in prompt


def test_render_clips_reports_every_problem_in_one_rejection(db):
    """四档不合格一次报全：补一条、提交、再撞下一条是最难用的拒绝方式。"""
    project = _project(db)
    service = _service(db)
    _image_model(db)
    _video_model(db)
    service.save_shots(
        project.id,
        [
            _shot({"video_prompt": "  "}),
            _shot({}),
            _shot({"gen_mode": MODE_FIRST_LAST_FRAME}),
            _shot({"gen_mode": MODE_REFERENCE}),
        ],
    )
    rows = service.shots_of(project.id)
    # 第 2 镜故意不渲首帧，其余三镜的首帧都落盘，好让四档问题各归各的镜号。
    frames = service.render_frames(project.id, [rows[0].id, rows[2].id, rows[3].id])
    for job in frames:
        job.status = JOB_SUCCEEDED
        job.rel_path = media_store.store_blob(project.id, PNG).rel_path
    db.commit()

    with pytest.raises(ValueError) as exc:
        service.render_clips(project.id, [])

    message = str(exc.value)
    assert "第 1 镜还没有运动提示词" in message
    assert "第 2 镜的首帧还没渲出来" in message
    assert "第 3 镜选了首尾帧生视频" in message
    assert "第 4 镜选了参考图生视频" in message
    assert db.scalar(select(MediaJob.id).where(MediaJob.kind == KIND_VIDEO)) is None


def test_render_clips_needs_a_stored_frame_not_just_a_succeeded_row(db):
    """报了成功却没落盘的那种行（转存死在中途）喂不上去，入队前就要拦住。"""
    project = _project(db)
    service = _service(db)
    _image_model(db)
    _video_model(db)
    _shots(db, project.id, 1)
    frame = service.render_frames(project.id, [])[0]
    frame.status = JOB_SUCCEEDED
    db.commit()

    with pytest.raises(ValueError, match="首帧还没渲出来"):
        service.render_clips(project.id, [])


def test_render_clips_needs_a_tested_video_model(db):
    """图片模型通过探测顶不了视频这一档：purpose 是两条配置。"""
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)

    with pytest.raises(ValueError, match="尚未配置视频生成模型"):
        service.render_clips(project.id, [])
    assert db.scalar(select(MediaJob.id).where(MediaJob.kind == KIND_VIDEO)) is None

    _video_model(db, tested=False)
    with pytest.raises(ValueError, match="连通性测试"):
        service.render_clips(project.id, [])
    assert db.scalar(select(MediaJob.id).where(MediaJob.kind == KIND_VIDEO)) is None


def test_render_clips_can_target_selected_shots(db):
    project = _project(db)
    service = _service(db)
    rows, _frames = _rendered(db, project.id, 3)
    _video_model(db)

    jobs = service.render_clips(project.id, [rows[1].id])

    assert [job.biz_id for job in jobs] == [str(rows[1].id)]
    assert [row.video_job_id for row in service.shots_of(project.id)] == [None, jobs[0].id, None]
    with pytest.raises(ValueError, match="不属于该项目"):
        service.render_clips(project.id, [rows[0].id + 9999])

    empty = _project(db, idea="另一个想法")
    with pytest.raises(ValueError, match="先生成脚本"):
        service.render_clips(empty.id, [])


def test_clips_http_enqueues_and_returns_both_jobs(client, db):
    project = _project(db)
    _rendered(db, project.id, 1)
    _video_model(db)

    body = client.post(f"/api/office/videos/{project.id}/clips", json={"shot_ids": []}).json()

    assert body["code"] == 0 and "已开始渲染片段" in body["message"]
    shot = body["data"]["shots"][0]
    assert shot["image_job"]["status"] == JOB_SUCCEEDED
    assert shot["video_job"]["status"] == JOB_QUEUED
    assert shot["video_job"]["kind"] == KIND_VIDEO
    assert shot["video_job"]["url"] == "", "还没出片就没有地址"
    assert client.post("/api/office/videos/999999/clips", json={"shot_ids": []}).status_code == 404


def test_clips_http_rejects_a_shot_without_a_frame(client, db):
    project = _project(db)
    _image_model(db)
    _video_model(db)
    _shots(db, project.id, 1)

    body = client.post(f"/api/office/videos/{project.id}/clips", json={"shot_ids": []}).json()

    assert body["code"] == -1 and "首帧还没渲出来" in body["message"]


def test_clips_http_passes_reference_previous(client, db, monkeypatch):
    """开关要真的从正文走到服务层：路由漏传一个参数，服务层的用例是看不出来的。"""
    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    project = _project(db)
    service = _service(db)
    _rendered(db, project.id, 1)
    _video_model(db)
    _stored_clip(db, service, project.id)

    body = client.post(
        f"/api/office/videos/{project.id}/clips",
        json={"shot_ids": [], "reference_previous": True},
    ).json()

    assert body["code"] == 0
    latest = db.scalar(
        select(MediaJob).where(MediaJob.kind == KIND_VIDEO).order_by(MediaJob.id.desc())
    )
    assert [item["role"] for item in latest.request["images"]] == [ROLE_REFERENCE_VIDEO]


def test_capacity_reports_whether_reference_video_is_usable(client, db, monkeypatch):
    """界面上那个勾选框据此禁用：没配公网基址时勾了也发不出去。"""
    url = "/api/office/videos/capacity"
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "")
    assert client.get(url).json()["data"]["video_reference_ready"] is False

    monkeypatch.setattr(
        video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://yangvis.example.com"
    )
    assert client.get(url).json()["data"]["video_reference_ready"] is True


# ---- 人物库：角色组、档案段落与形象图注入 ------------------------------------


def test_project_character_ids_keep_only_known_owned_ids(db):
    """写入侧归一：别人的、已删除的、编出来的 id 一律丢，保序并截到项目上限。"""
    first = _character(db, "林小夏")
    second = _character(db, "老周")
    foreign = _character(db, "别人的角色", owner_id=OTHER)

    project = _project(
        db,
        character_ids=[str(first.id), "999999", str(foreign.id), str(second.id)],
    )
    assert project.character_ids == [str(first.id), str(second.id)]

    # 角色进回收站（软删）：撤销窗口内 id 仍是「已知」，保存不会提前抹掉引用，
    # 这样撤销恢复后项目角色组完全无损——与素材回收期同一口径。
    character_service = CharacterService(db, OWNER)
    character_service.remove(second.id)
    service = _service(db)
    saved = service.update_project(project.id, character_ids=project.character_ids)
    assert saved.character_ids == [str(first.id), str(second.id)]

    # 过了撤销窗口被懒清理真删后，下一次保存才把残留 id 自然清掉。
    db.get(VideoCharacter, second.id).deleted_at = datetime(2000, 1, 1)
    db.commit()
    character_service.purge_expired()
    saved = service.update_project(project.id, character_ids=project.character_ids)
    assert saved.character_ids == [str(first.id)]

    # 空列表是显式清空；None（没带字段）保持原样。
    assert service.update_project(project.id, character_ids=[]).character_ids == []
    assert service.update_project(project.id, title="换个标题").character_ids == []


def test_project_character_ids_are_capped_per_project(db):
    characters = [_character(db, f"角色 {index}") for index in range(4)]
    project = _project(db, character_ids=[str(row.id) for row in characters])
    # 项目角色组上限在 config（默认 3）：入参可以更宽，落库只留前三个。
    assert project.character_ids == [str(row.id) for row in characters[:3]]


def test_script_inputs_carry_character_profiles(db):
    character = _character(db, "林小夏")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)

    note = service._characters_note(service.get_project(project.id))
    assert "林小夏" in note
    assert "人设：28 岁互联网运营，语速快" in note
    assert "衣着：米白色西装外套、牛仔裤" in note
    assert "外形特色：齐肩短发、圆框眼镜" in note
    # 角色组存在就带对白写法约定：前缀、旁白、说话镜头三条都在。
    assert "角色名：" in note and "旁白" in note and "正在说话" in note

    inputs = _script_inputs(service.get_project(project.id), "", note)
    assert inputs["characters_note"] == note
    # 没选角色的项目：键还在（流程声明要求闭合），值是空串，模板整段不渲染。
    plain = _project(db)
    assert _service(db)._characters_note(plain) == ""


def test_characters_note_announces_reference_default_only_when_fully_assetized(db):
    assetized = _character(db, "老贾", asset_id="asset-20260720211757-qnrdr")
    plain = _character(db, "老林")
    service = _service(db)

    full_note = service._characters_note(
        service.get_project(_project(db, character_ids=[str(assetized.id)]).id)
    )
    assert "gen_mode 一律填 reference" in full_note

    # 只配了一个角色时不给这条约定：模型若照着标 reference，缺素材的镜头会被整批拒。
    mixed = _project(db, character_ids=[str(assetized.id), str(plain.id)])
    mixed_note = service._characters_note(service.get_project(mixed.id))
    assert "gen_mode 一律填 reference" not in mixed_note


def test_characters_note_mentions_voiced_cast_and_voice_map_resolves(db):
    voiced = _character(db, "林小夏", voice_id="zh_female_x")
    mute = _character(db, "老周")
    project = _project(db, character_ids=[str(voiced.id), str(mute.id)])
    service = _service(db)

    note = service._characters_note(service.get_project(project.id))
    assert "1 个角色配置了专属音色" in note

    voice_map = service._cast_voice_map(service.get_project(project.id))
    # 没配音色的角色也占键（值为空串）：快照靠键存在判断是不是本项目角色。
    assert voice_map == {"林小夏": "zh_female_x", "老周": ""}


def test_characters_note_without_voices_skips_voiced_line(db):
    character = _character(db, "林小夏")
    project = _project(db, character_ids=[str(character.id)])
    note = _service(db)._characters_note(_service(db).get_project(project.id))
    assert "专属音色" not in note


def test_render_frames_injects_character_portraits_before_materials(db):
    """每镜的参考图 = 项目角色组形象图（在前）+ 本镜图片素材，角色缺失时自然跳过。"""
    character = _character(db, "林小夏")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    _image_model(db)
    image = _material(db)
    service.save_shots(project.id, [_shot({"material_ids": [str(image.id)]})])

    request = service.render_frames(project.id, [])[0].request
    assert request["images"] == [character.rel_path, image.rel_path]

    # 角色进回收站（软删）：撤销窗口内形象图仍注入，撤销才能无损恢复。
    character_service = CharacterService(db, OWNER)
    character_service.remove(character.id)
    request = service.render_frames(project.id, [])[0].request
    assert request["images"] == [character.rel_path, image.rel_path]

    # 过了撤销窗口真删后同一项目再渲：残留 id 被跳过，只剩素材，渲染不炸。
    db.get(VideoCharacter, character.id).deleted_at = datetime(2000, 1, 1)
    db.commit()
    character_service.purge_expired()
    request = service.render_frames(project.id, [])[0].request
    assert request["images"] == [image.rel_path]


def test_render_frames_caps_merged_references_at_the_budget(db):
    """角色图 + 素材合计超预算时保角色：截断到 MAX_REFERENCE_IMAGES，不去碰用户的素材行。"""
    cast = [_character(db, f"角色 {index}") for index in range(2)]
    materials = [_material(db, f"素材 {index}.png") for index in range(3)]
    project = _project(db, character_ids=[str(row.id) for row in cast])
    service = _service(db)
    _image_model(db)
    service.save_shots(
        project.id,
        [_shot({"material_ids": [str(row.id) for row in materials]})],
    )

    request = service.render_frames(project.id, [])[0].request
    assert len(request["images"]) == video_service.MAX_REFERENCE_IMAGES == 4
    # 角色图两张排在最前，素材按顺序补到预算用完。
    assert request["images"][:2] == [row.rel_path for row in cast]
    assert request["images"][2:] == [row.rel_path for row in materials[:2]]
    # 镜头上的引用原样保留：截断只发生在入队快照里。
    assert service.shots_of(project.id)[0].material_ids == [str(row.id) for row in materials]


def test_render_clips_reference_mode_uses_character_portraits(db):
    """参考图生视频：角色形象图与图片素材一起挂 reference_image，角色在前。"""
    character = _character(db, "林小夏")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    _video_model(db)
    image = _material(db)
    service.save_shots(
        project.id,
        [_shot({"gen_mode": MODE_REFERENCE, "material_ids": [str(image.id)]})],
    )

    request = service.render_clips(project.id, [])[0].request
    assert request["images"] == [
        {"role": ROLE_REFERENCE_IMAGE, "rel_path": character.rel_path},
        {"role": ROLE_REFERENCE_IMAGE, "rel_path": image.rel_path},
    ]


def test_render_clips_reference_mode_uses_character_asset_id(db):
    """角色配了人像素材：参考图挂 ``asset_id``，不再挂形象图。

    视频模型拒收含真人面孔的输入图片，素材库那条路是唯一能进请求体的；这条引用不在
    本站磁盘上，所以落的是 ``asset_id`` 键而不是 ``rel_path``。
    """
    character = _character(db, "老林", asset_id="asset-20260720211757-qnrdr")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    _video_model(db)
    image = _material(db)
    service.save_shots(
        project.id,
        [_shot({"gen_mode": MODE_REFERENCE, "material_ids": [str(image.id)]})],
    )

    request = service.render_clips(project.id, [])[0].request
    assert request["images"] == [
        {"role": ROLE_REFERENCE_IMAGE, "asset_id": "asset-20260720211757-qnrdr"},
        {"role": ROLE_REFERENCE_IMAGE, "rel_path": image.rel_path},
    ]

    # 只有素材、一镜素材都没挑：也算有了参考图，不该被整批拒掉。
    service.save_shots(project.id, [_shot({"gen_mode": MODE_REFERENCE, "material_ids": []})])
    request = service.render_clips(project.id, [])[0].request
    assert request["images"] == [
        {"role": ROLE_REFERENCE_IMAGE, "asset_id": "asset-20260720211757-qnrdr"}
    ]


def test_character_asset_id_stays_out_of_frame_jobs_and_first_frame_mode(db):
    """素材 id 只换片段档的参考图：首帧作业仍用形象图，首帧档也绝不混参考素材。"""
    character = _character(db, "老林", asset_id="asset-20260720211757-qnrdr")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    _image_model(db)
    service.save_shots(project.id, [_shot({})])

    frames = service.render_frames(project.id, [])
    assert frames[0].request["images"] == [character.rel_path], "图生图收真人参考图，不必换素材"

    for job in frames:
        job.status = JOB_SUCCEEDED
        job.rel_path = media_store.store_blob(project.id, PNG).rel_path
    db.commit()
    _video_model(db)

    request = service.render_clips(project.id, [])[0].request
    assert request["images"] == [
        {"role": ROLE_FIRST_FRAME, "rel_path": job.rel_path}
    ], "首帧档喂的还是首帧产物，素材 id 不往里插"


def test_render_clips_first_frame_mode_never_mixes_portraits(db):
    """首帧档只喂本镜首帧产物：角色形象已烤在首帧里，混挂参考图会撞方舟 400。"""
    character = _character(db, "林小夏")
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    _image_model(db)
    service.save_shots(project.id, [_shot({})])
    frames = service.render_frames(project.id, [])
    for job in frames:
        job.status = JOB_SUCCEEDED
        job.rel_path = media_store.store_blob(project.id, PNG).rel_path
    db.commit()
    _video_model(db)

    request = service.render_clips(project.id, [])[0].request
    assert [item["role"] for item in request["images"]] == [ROLE_FIRST_FRAME]
    assert character.rel_path not in [item["rel_path"] for item in request["images"]]


# ---- 产物存为素材 ------------------------------------------------------------


def test_save_frame_copies_the_artifact_into_the_library(db, tmp_path):
    """复制，不是移动，也不是引用：产物与素材是两份独立文件。"""
    project = _project(db)
    service = _service(db)
    rows, jobs = _rendered(db, project.id, 2)
    artifact = tmp_path / jobs[0].rel_path

    asset = service.save_frame_to_material(project.id, rows[0].id)

    assert (asset.owner_id, asset.kind, asset.size) == (OWNER, MATERIAL_IMAGE, len(PNG))
    # 名字由服务端按「项目 + 镜头号」给：界面上没有一个填名框，库里也就说得出这是哪一张。
    assert asset.name == "季度复盘三步｜第 1 镜首帧"
    # 打标分组就是项目名：同一批存进来的首帧在素材库里按它聚成一组，不用用户再认。
    assert asset.tag == "季度复盘三步"
    assert asset.rel_path.startswith(f"materials/{OWNER}/")
    assert (tmp_path / asset.rel_path).read_bytes() == PNG
    # 作业行一个字段都没改：这一镜的预览照旧指向产物，重做也不受影响。
    assert artifact.exists() and artifact.read_bytes() == PNG
    db.expire_all()
    assert db.get(MediaJob, jobs[0].id).rel_path == jobs[0].rel_path
    assert rows[0].material_ids in ([], None), "存进库不等于这一镜开始引用它"


def test_the_copy_outlives_the_project(db, tmp_path):
    """素材按账号分目录正是为了这一条：选题删了， reusable 的那张图还在。"""
    project = _project(db)
    service = _service(db)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    run.status = "succeeded"
    db.commit()
    rows, jobs = _rendered(db, project.id)
    asset = service.save_frame_to_material(project.id, rows[0].id)
    artifact, material_file = tmp_path / jobs[0].rel_path, tmp_path / asset.rel_path

    service.delete_project(project.id)
    media_store.delete_project_dir(project.id)  # 删整棵产物目录是路由那一步

    assert not artifact.exists()
    assert material_file.exists()
    assert MaterialService(db, OWNER).get_asset(asset.id).rel_path == asset.rel_path


def test_save_clip_copies_the_video_artifact_into_the_library(db, tmp_path):
    """片段存素材：复制成视频类素材，名字/分组由服务端定，产物本身不动。"""
    project = _project(db)
    service = _service(db)
    rows = _shots(db, project.id, 1)
    job = _clip_with_last_frame(db, project.id, rows[0])
    artifact = tmp_path / job.rel_path

    asset = service.save_clip_to_material(project.id, rows[0].id)

    assert (asset.owner_id, asset.kind) == (OWNER, MATERIAL_VIDEO)
    assert asset.name == "季度复盘三步｜第 1 镜片段"
    assert asset.tag == "季度复盘三步"
    assert asset.rel_path.startswith(f"materials/{OWNER}/")
    assert (tmp_path / asset.rel_path).read_bytes() == MP4
    # 复制不是移动：这一镜的片段产物照旧在，作业行也没改。
    assert artifact.exists()
    db.expire_all()
    assert db.get(MediaJob, job.id).rel_path == job.rel_path


def test_save_clip_refuses_a_shot_without_a_succeeded_clip(db):
    project = _project(db)
    service = _service(db)
    row = _shots(db, project.id, 1)[0]
    with pytest.raises(ValueError, match="视频片段"):
        service.save_clip_to_material(project.id, row.id)


def test_save_frame_refuses_a_shot_that_has_no_artifact(db, tmp_path):
    project = _project(db)
    service = _service(db)
    _image_model(db)
    row = _shots(db, project.id, 1)[0]
    job = service.render_frames(project.id, [])[0]

    with pytest.raises(ValueError, match="还没有产物"):
        service.save_frame_to_material(project.id, row.id)

    # 成功却读不出文件：转存那一步挂掉时状态先落定、文件没落，界面只能给一条明确失败。
    job.status = JOB_SUCCEEDED
    job.rel_path = f"videos/{project.id}/0000000000000000.png"
    db.commit()
    with pytest.raises(ValueError, match="读不出来"):
        service.save_frame_to_material(project.id, row.id)
    assert db.scalar(select(func.count(MaterialAsset.id))) == 0
    assert not (tmp_path / "materials").exists(), "拒绝要发生在建目录之前"


def test_save_frame_only_accepts_a_shot_of_that_project(db):
    first = _project(db)
    second = _project(db, idea="另一个想法")
    rows, _ = _rendered(db, first.id)

    with pytest.raises(ValueError, match="不属于该项目"):
        _service(db).save_frame_to_material(second.id, rows[0].id)
    # 越界的项目读作不存在，与打错 id 同一种答复。
    with pytest.raises(LookupError, match="短视频项目不存在"):
        _service(db, OTHER).save_frame_to_material(first.id, rows[0].id)


def test_save_frame_leaves_no_orphan_when_the_library_is_full(db, tmp_path, monkeypatch):
    """库满这条拒绝来自 ``add``，而文件是这里刚写下去的，所以得由这里清掉。"""
    monkeypatch.setattr(
        material_service,
        "settings",
        SimpleNamespace(
            upload_media_path=tmp_path,
            UPLOAD_MEDIA_URL="/uploads",
            MATERIAL_MAX_IMAGE_BYTES=settings.MATERIAL_MAX_IMAGE_BYTES,
            MATERIAL_MAX_VIDEO_BYTES=settings.MATERIAL_MAX_VIDEO_BYTES,
            MATERIAL_MAX_PER_OWNER=1,
        ),
    )
    project = _project(db)
    service = _service(db)
    rows, _ = _rendered(db, project.id, 2)
    service.save_frame_to_material(project.id, rows[0].id)

    with pytest.raises(ValueError, match="最多存 1 条"):
        service.save_frame_to_material(project.id, rows[1].id)

    assert db.scalar(select(func.count(MaterialAsset.id))) == 1
    kept = [path.name for path in (tmp_path / "materials" / str(OWNER)).iterdir()]
    assert len(kept) == 1


# ---- HTTP 层（产物存为素材）---------------------------------------------------


def test_save_frame_http_shows_up_in_the_library(client, db):
    """存完在素材库接口上就看得见：工作台的挑选框读的是那一条接口。"""
    project = _project(db)
    rows, jobs = _rendered(db, project.id)

    body = client.post(
        f"/api/office/videos/{project.id}/shots/{rows[0].id}/to-material"
    ).json()

    assert body["code"] == 0 and body["message"] == "已存进素材库"
    assert body["data"]["shots"][0]["image_job"]["status"] == JOB_SUCCEEDED
    listed = client.get("/api/office/materials").json()["data"]
    assert listed["total"] == 1
    assert listed["items"][0]["name"] == "季度复盘三步｜第 1 镜首帧"
    asset = db.scalar(select(MaterialAsset))
    assert listed["items"][0]["url"] == f"/uploads/{asset.rel_path}"
    assert asset.rel_path != jobs[0].rel_path, "库里那份是另一份文件，不是产物本身"


def test_save_frame_http_rejects_a_shot_still_in_the_queue(client, db):
    project = _project(db)
    _image_model(db)
    row = _shots(db, project.id, 1)[0]

    body = client.post(
        f"/api/office/videos/{project.id}/shots/{row.id}/to-material"
    ).json()

    assert body["code"] == -1 and "还没有产物" in body["message"]
    assert client.post("/api/office/videos/999999/shots/1/to-material").status_code == 404


# ---- 删除闸门 --------------------------------------------------------------


def test_delete_is_blocked_while_the_script_runs(db):
    project = _project(db)
    with pytest.raises(ValueError, match="脚本正在生成"):
        _service(db).delete_project(project.id)


def test_delete_blocks_every_job_that_is_not_terminal(db):
    """queued 也挡：那种作业一次上游都没发，删完项目再让它被循环捞起来就是白烧。"""
    project = _project(db)
    service = _service(db)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    run.status = "succeeded"
    db.commit()

    _image_model(db)
    _shots(db, project.id, 1)
    job = service.render_frames(project.id, [])[0]
    assert job.status == JOB_QUEUED
    with pytest.raises(ValueError, match="还有 1 个渲染没有结束"):
        service.delete_project(project.id)

    job.status = JOB_CANCELLED
    db.commit()
    assert service.delete_project(project.id) == project.id
    assert service.shots_of(project.id) == []
    assert db.scalar(select(VideoProject.id)) is None


def test_delete_counts_the_jobs_hanging_off_shots(db):
    """挡删除的不只是项目自己那条封面作业：镜头指针的首帧同样算「没结束」。"""
    project = _project(db)
    service = _service(db)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    run.status = "succeeded"
    db.commit()
    shot = _shots(db, project.id, 1)[0]
    db.add(
        MediaJob(
            owner_id=OWNER,
            kind=KIND_IMAGE,
            biz_type=BIZ_VIDEO_SHOT,
            biz_id=str(shot.id),
            model_name="m",
            status=JOB_RUNNING,
            request={"project_id": project.id},
        )
    )
    db.commit()

    with pytest.raises(ValueError, match="渲染没有结束"):
        service.delete_project(project.id)

    # 判死（超龄）是终态：循环不会再碰它，删除不该被一条已经死了的作业永久卡住。
    db.query(MediaJob).update({"status": JOB_EXPIRED})
    db.commit()
    assert service.delete_project(project.id) == project.id


def test_other_users_cannot_reach_a_project(db):
    project = _project(db)
    stranger = VideoService(db, OTHER)

    with pytest.raises(LookupError):
        stranger.get_project(project.id)
    with pytest.raises(LookupError):
        stranger.save_shots(project.id, [_shot({})])
    assert stranger.list_projects() == []


def test_list_projects_filters_by_title_and_orders(db):
    first = _project(db, title="季度复盘教学")
    _project(db, title="年终总结模板")
    third = _project(db, title="复盘怎么做")
    service = _service(db)

    # 标题模糊：命中两个，按创建倒序（id 倒序）排。
    hits = service.list_projects(keyword="复盘", order="created_desc")
    assert [row.id for row in hits] == [third.id, first.id]
    # 搜不到时是空列表而不是报错。
    assert service.list_projects(keyword="不存在的选题") == []
    # 创建正序就是 id 正序。
    assert [row.id for row in service.list_projects(order="created_asc")] == [
        first.id,
        first.id + 1,
        third.id,
    ]
    # 非法排序键回落默认序，不抛异常。
    assert len(service.list_projects(order="DROP TABLE")) == 3
    # % 与 _ 是普通字符：转义后不该匹配到任何标题。
    assert service.list_projects(keyword="%") == []
    assert service.list_projects(keyword="_") == []


def test_list_projects_http_accepts_q_and_order(client, db):
    _project(db, title="alpha 片头")
    _project(db, title="beta 片头")

    body = client.get(
        "/api/office/videos", params={"q": "alpha", "order": "created_asc"}
    ).json()
    assert body["code"] == 0
    assert [item["title"] for item in body["data"]["items"]] == ["alpha 片头"]
    assert body["data"]["total"] == 1

    # 不带参数仍是全量、默认排序，老调用方不受影响。
    assert client.get("/api/office/videos").json()["data"]["total"] == 2


# ---- 并发现状与序列化 ------------------------------------------------------


def test_capacity_counts_active_jobs_per_kind(db):
    project = _project(db)
    for kind, status in (
        (KIND_IMAGE, JOB_QUEUED),
        (KIND_IMAGE, JOB_RUNNING),
        (KIND_IMAGE, JOB_SUCCEEDED),
        (KIND_VIDEO, JOB_RUNNING),
        (KIND_VIDEO, JOB_CANCELLED),
    ):
        db.add(
            MediaJob(
                owner_id=OWNER, kind=kind, biz_type=BIZ_VIDEO_SHOT, biz_id="1",
                model_name="m", status=status, request={},
            )
        )
    db.commit()

    items = {item.kind: item for item in _service(db).capacity()}

    assert [item.kind for item in _service(db).capacity()] == [KIND_IMAGE, KIND_VIDEO]
    assert (items[KIND_IMAGE].inflight, items[KIND_IMAGE].limit) == (1, settings.IMAGE_MAX_INFLIGHT)
    assert (items[KIND_VIDEO].inflight, items[KIND_VIDEO].limit) == (1, settings.VIDEO_MAX_INFLIGHT)


def test_item_status_comes_from_the_run_and_the_shots(db):
    project = _project(db)
    service = _service(db)
    assert service.to_item(project).status == SUBJECT_ANALYZING

    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    run.status = "succeeded"
    run.error_msg = None
    db.commit()
    db.expire_all()

    empty = service.to_item(service.get_project(project.id))
    assert empty.status == SUBJECT_ERROR, "运行成功却一镜都没有，不能报「已完成」"
    assert empty.shot_count == 0 and empty.duration_s == 0

    _shots(db, project.id, 2)
    db.expire_all()
    done = service.to_item(service.get_project(project.id))
    assert (done.status, done.shot_count, done.duration_s) == (SUBJECT_READY, 2, 10)


def test_items_carry_shot_count_and_local_cover(db):
    project = _project(db)
    service = _service(db)
    _shots(db, project.id, 1)
    db.add(
        MediaJob(
            owner_id=OWNER, kind=KIND_IMAGE, biz_type=BIZ_VIDEO_COVER, biz_id=str(project.id),
            model_name="m", status=JOB_SUCCEEDED, request={},
            rel_path="videos/1/abc123def4567890.png",
        )
    )
    db.add(
        MediaJob(
            owner_id=OWNER, kind=KIND_IMAGE, biz_type=BIZ_VIDEO_COVER, biz_id=str(project.id),
            model_name="m", status=JOB_FAILED, request={}, rel_path=None,
        )
    )
    db.commit()

    items = service.to_items(service.list_projects())

    assert len(items) == 1
    assert items[0].cover_url == "/uploads/videos/1/abc123def4567890.png"


def test_items_summarize_current_render_jobs_and_latest_publish(db):
    project = _project(db)
    rows = _shots(db, project.id, 8)

    def put_job(shot, kind, status, *, current=True, owner_id=OWNER):
        job = MediaJob(
            owner_id=owner_id,
            kind=kind,
            biz_type=BIZ_VIDEO_SHOT,
            biz_id=str(shot.id),
            model_name="m",
            status=status,
            request={},
        )
        db.add(job)
        db.flush()
        if current:
            if kind == KIND_IMAGE:
                shot.image_job_id = job.id
            else:
                shot.video_job_id = job.id
        return job

    # 重做前的失败历史不算当前进度；当前指针指向的成功作业才算一镜完成。
    put_job(rows[0], KIND_IMAGE, JOB_FAILED, current=False)
    put_job(rows[0], KIND_IMAGE, JOB_SUCCEEDED)
    for row, status in zip(
        rows[1:7],
        [JOB_QUEUED, JOB_RUNNING, JOB_DOWNLOADING, JOB_FAILED, JOB_CANCELLED, JOB_EXPIRED],
    ):
        put_job(row, KIND_IMAGE, status)
    # 第 8 镜没有首帧作业，留在待渲染数里。

    put_job(rows[0], KIND_VIDEO, JOB_SUCCEEDED)
    put_job(rows[1], KIND_VIDEO, JOB_QUEUED)
    put_job(rows[2], KIND_VIDEO, JOB_CANCELLED)
    db.add_all(
        [
            PublishJob(
                owner_id=OWNER,
                project_id=project.id,
                platform="douyin",
                channel="manual",
                status="failed",
                error_msg="旧合成失败",
                request={},
            ),
            PublishJob(
                owner_id=OWNER,
                project_id=project.id,
                platform="douyin",
                channel="manual",
                status="succeeded",
                request={},
                rel_path=f"videos/{project.id}/abc123def4567890.mp4",
                mime="video/mp4",
                file_size=123,
            ),
            # id 最新但不属于当前账号，不能盖住本项目自己的最近作业。
            PublishJob(
                owner_id=OTHER,
                project_id=project.id,
                platform="douyin",
                channel="manual",
                status="failed",
                error_msg="其他账号的作业",
                request={},
            ),
        ]
    )
    db.commit()

    item = _service(db).to_items(_service(db).list_projects())[0]

    assert item.frames.model_dump() == {
        "total": 8,
        "succeeded": 1,
        "active": 3,
        "failed": 1,
        "cancelled": 1,
        "expired": 1,
    }
    assert item.clips.model_dump() == {
        "total": 8,
        "succeeded": 1,
        "active": 1,
        "failed": 0,
        "cancelled": 1,
        "expired": 0,
    }
    assert item.publish_job.status == "succeeded"
    assert item.publish_job.url == f"/uploads/videos/{project.id}/abc123def4567890.mp4"
    assert item.publish_job.file_size == 123
    detail = _service(db).to_detail(_service(db).get_project(project.id))
    assert detail.frames == item.frames
    assert detail.clips == item.clips
    assert detail.publish_job.id == item.publish_job.id


def test_detail_serializes_jobs_without_the_upstream_url(db):
    """界面上的地址只能是本站的 rel_path 拼出来的：上游那条 24 小时链接不出门。

    首帧与片段两条作业一起带回来，各认各的产物。
    """
    project = _project(db)
    service = _service(db)
    _image_model(db)
    _shots(db, project.id, 1)
    job = service.render_frames(project.id, [])[0]
    job.status = JOB_SUCCEEDED
    job.rel_path = f"videos/{project.id}/abc123def4567890.png"
    job.mime = "image/png"
    job.file_size = len(PNG)
    job.response = {"url": "https://ark.example.com/gone-in-24h.png"}
    db.commit()

    detail = service.to_detail(service.get_project(project.id))

    assert detail.shots[0].image_job.status == JOB_SUCCEEDED
    assert detail.shots[0].image_job.url == f"/uploads/videos/{project.id}/abc123def4567890.png"
    assert "ark.example.com" not in detail.model_dump_json()
    # 作业的原始响应与 rel_path 都不对外：界面上要的只有拼好的站内地址。
    assert not {"response", "rel_path", "request"} & set(MediaJobOut.model_fields)
    assert detail.params.generate_audio is False
    assert detail.shots[0].gen_mode == MODE_FIRST_FRAME

    _video_model(db)
    clip = service.render_clips(project.id, [])[0]
    clip.status = JOB_SUCCEEDED
    clip.rel_path = f"videos/{project.id}/abc123def4567891.mp4"
    clip.mime = "video/mp4"
    clip.response = {"video_url": "https://ark.example.com/gone-in-24h.mp4"}
    db.commit()

    detail = service.to_detail(service.get_project(project.id))

    assert detail.shots[0].video_job.kind == KIND_VIDEO
    assert detail.shots[0].video_job.url == f"/uploads/videos/{project.id}/abc123def4567891.mp4"
    assert detail.shots[0].image_job.url.endswith(".png"), "两类作业各带各的产物"
    assert "ark.example.com" not in detail.model_dump_json()


# ---- 脚本生成现场 ------------------------------------------------------------


def _script_run(db, project: VideoProject) -> tuple[WorkflowRun, list[WorkflowRunStep]]:
    """认领本项目的那条运行与它的步骤行（创建项目时就建齐了，都是 pending）。"""
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    steps = list(
        db.scalars(
            select(WorkflowRunStep)
            .where(WorkflowRunStep.run_id == run.id)
            .order_by(WorkflowRunStep.sort_order)
        ).all()
    )
    return run, steps


def test_detail_carries_the_script_run_breakdown(db):
    """两步各自的耗时都要在详情里。

    这条流程是「创作卡 → 分镜」两次模型调用，AI 网关的日志按调用分行：只报其中
    一行，用户会以为整个生成就是那几十秒，而前面那一步可能已经跑了几分钟。
    """
    project = _project(db)
    service = _service(db)
    run, steps = _script_run(db, project)
    assert [row.key for row in steps] == ["brief", "script"]

    started = datetime(2026, 11, 14, 23, 14, 14)
    run.status = RUN_RUNNING
    run.started_at = started
    steps[0].status = STEP_SUCCEEDED
    steps[0].started_at = started
    steps[0].finished_at = started + timedelta(seconds=247)
    steps[0].elapsed_ms = 247300
    steps[1].status = STEP_RUNNING
    steps[1].started_at = started + timedelta(seconds=247)
    db.commit()
    db.expire_all()

    detail = service.to_detail(service.get_project(project.id))

    assert detail.script_run.id == run.id
    assert detail.script_run.status == RUN_RUNNING
    assert [(row.key, row.status, row.elapsed_ms) for row in detail.script_run.steps] == [
        ("brief", STEP_SUCCEEDED, 247300),
        ("script", STEP_RUNNING, None),
    ]
    assert detail.script_run.steps[1].started_at is not None, "在跑的那步靠它算「已跑多久」"
    # 现场只报状态与耗时：prompt、产物、轨迹留在运行详情页，不跟着轮询来回搬。
    assert not {"prompt", "output", "parsed", "trace"} & set(VideoScriptStepOut.model_fields)

    run.status = RUN_SUCCEEDED
    run.elapsed_ms = 312500
    steps[1].status = STEP_SUCCEEDED
    steps[1].elapsed_ms = 65100
    db.commit()
    db.expire_all()

    done = service.to_detail(service.get_project(project.id)).script_run

    assert done.elapsed_ms == 312500, "合计取运行行的墙上时间，不是把各步相加"
    assert [row.elapsed_ms for row in done.steps] == [247300, 65100]


def test_detail_carries_the_script_checkup(db):
    """体检读侧现算：成功运行带报告，目标时长取创作卡原值、差值按落库时长算。"""
    project = _project(db)
    service = _service(db)
    run, steps = _script_run(db, project)
    run.status = RUN_SUCCEEDED
    steps[0].status = STEP_SUCCEEDED
    steps[0].parsed = {"duration_s": 12}
    steps[1].status = STEP_SUCCEEDED
    steps[1].parsed = {
        "shots": [
            {"image_prompt": "a", "duration_s": 5},
            {"image_prompt": "b", "duration_s": 5},
        ]
    }
    db.commit()
    db.expire_all()

    checkup = service.to_detail(service.get_project(project.id)).script_run.checkup

    assert checkup is not None
    assert checkup.target_s == 12
    assert checkup.total_s == 10
    assert checkup.delta_s == -2
    assert checkup.adjusted == []
    assert checkup.dropped_shots == 0


def test_detail_hides_checkup_until_the_run_succeeds(db):
    """在跑的运行清洗尚未落库：这时给报告是半截事实，不如不给。"""
    project = _project(db)
    service = _service(db)
    run, steps = _script_run(db, project)
    run.status = RUN_RUNNING
    steps[0].status = STEP_SUCCEEDED
    steps[0].parsed = {"duration_s": 12}
    steps[1].status = STEP_RUNNING
    db.commit()
    db.expire_all()

    assert service.to_detail(service.get_project(project.id)).script_run.checkup is None


def test_detail_script_run_is_none_after_the_runs_are_pruned(db):
    """运行记录会被留存清理删掉，项目还在：详情照常给，只是没有现场可报。"""
    project = _project(db)
    run, steps = _script_run(db, project)
    for row in steps:
        db.delete(row)
    db.delete(run)
    db.commit()
    db.expire_all()

    detail = _service(db).to_detail(_service(db).get_project(project.id))

    assert detail.script_run is None


def test_detail_http_carries_the_script_run(client, db):
    project = _project(db)

    body = client.get(f"/api/office/videos/{project.id}").json()

    assert body["code"] == 0
    assert body["data"]["script_run"]["status"] == RUN_PENDING
    assert [row["key"] for row in body["data"]["script_run"]["steps"]] == ["brief", "script"]


# ---- TTS 单句试听 ------------------------------------------------------------


def _tts_model(db, *, tested: bool = True) -> ModelConfig:
    config = ModelConfig(
        owner_id=OWNER,
        purpose=ModelPurpose.TTS.value,
        title="测试语音模型",
        model_name="tts-unit-test",
        base_url="http://localhost:1/api/v3",
        api_key_enc=encrypt("sk-tts"),
        is_default=True,
        last_test_ok=tested,
    )
    db.add(config)
    db.commit()
    return config


def test_tts_preview_returns_audio_bytes(client, db, monkeypatch):
    """试听成功直接回 mp3 二进制：文本与音色按调用值透传给 TTS 客户端。"""
    _tts_model(db)
    captured = {}

    async def fake_synthesize(config, *, text, voice, **kwargs):
        captured.update(text=text, voice=voice)
        return b"ID3fake-mp3"

    monkeypatch.setattr("app.services.media.tts.synthesize", fake_synthesize)

    response = client.post(
        "/api/office/videos/tts-preview",
        json={"text": " 今天天气不错 ", "voice": "zh_female_1"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.content == b"ID3fake-mp3"
    # 路由在入口 strip，客户端拿到的不该带首尾空白。
    assert captured == {"text": "今天天气不错", "voice": "zh_female_1"}


def test_tts_preview_falls_back_to_server_default_voice(client, db, monkeypatch):
    """项目没填音色时退到 TTS_DEFAULT_VOICE，与发布作业同一兜底口径。"""
    _tts_model(db)
    captured = {}

    async def fake_synthesize(config, *, text, voice, **kwargs):
        captured["voice"] = voice
        return b"mp3"

    monkeypatch.setattr("app.services.media.tts.synthesize", fake_synthesize)
    monkeypatch.setattr("app.routers.videos.settings.TTS_DEFAULT_VOICE", "zh_server_default")

    response = client.post("/api/office/videos/tts-preview", json={"text": "兜底音色"})
    assert response.status_code == 200
    assert captured["voice"] == "zh_server_default"


def test_tts_preview_is_rejected_without_a_usable_config(client, db, monkeypatch):
    """三道前置门：没配置、没测通、没音色，各自给明确的中文原因而不是静默失败。"""
    monkeypatch.setattr("app.routers.videos.settings.TTS_DEFAULT_VOICE", "")

    response = client.post(
        "/api/office/videos/tts-preview", json={"text": "还没配模型", "voice": "v1"}
    )
    assert response.status_code == 400
    assert "语音" in response.json()["message"]

    _tts_model(db, tested=False)
    response = client.post(
        "/api/office/videos/tts-preview", json={"text": "模型没测通", "voice": "v1"}
    )
    assert response.status_code == 400
    assert "连通性测试" in response.json()["message"]

    db.query(ModelConfig).delete()
    db.commit()
    _tts_model(db)
    response = client.post(
        "/api/office/videos/tts-preview", json={"text": "没有音色", "voice": "  "}
    )
    assert response.status_code == 400
    assert "音色" in response.json()["message"]


def test_tts_preview_rejects_blank_text_and_translates_tts_errors(client, db, monkeypatch):
    """空白文本当场拒；TTS 客户端的业务错误原样翻译成 400 人话。"""
    _tts_model(db)

    response = client.post(
        "/api/office/videos/tts-preview", json={"text": "   ", "voice": "v1"}
    )
    assert response.status_code == 400
    assert response.json()["message"] == "试听文本为空"

    async def broken(config, *, text, voice, **kwargs):
        raise TtsError("音色 ID 不被该模型接受（BadVoice）")

    monkeypatch.setattr("app.services.media.tts.synthesize", broken)
    response = client.post(
        "/api/office/videos/tts-preview", json={"text": "坏音色", "voice": "bad"}
    )
    assert response.status_code == 400
    assert "BadVoice" in response.json()["message"]


def test_business_rows_still_carry_no_status_column(db):
    """状态只在运行行与作业行上：这两张表一长出 status 就有了第三份事实源。"""
    for model in (VideoProject, VideoShot):
        columns = {column.name for column in model.__table__.columns}
        assert not {"status", "error_msg"} & columns, model.__tablename__
    assert not {"rel_path", "image_url"} & {column.name for column in VideoShot.__table__.columns}


# ---- 模板重制与原片换脸 ------------------------------------------------------


def _video_material(db, name: str = "模板.mp4", *, owner_id: int = OWNER):
    return MaterialService(db, owner_id).add(store_material(owner_id, MP4), name)


def _face_swap_model(db, *, tested: bool = True) -> ModelConfig:
    config = ModelConfig(
        owner_id=OWNER,
        purpose=ModelPurpose.FACE_SWAP.value,
        title="测试换脸服务",
        model_name="face-model",
        base_url="https://swap.example.com",
        api_key_enc=encrypt("sk-face-test"),
        is_default=True,
        last_test_ok=tested,
    )
    db.add(config)
    db.commit()
    return config


def _template_project(
    db, template, character, monkeypatch, *, source_duration: float = 12, **overrides
):
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: source_duration)
    fields = {
        "title": "模板重制",
        "platform": "douyin",
        "idea": "",
        "duration_s": 15,
        "requirement": "保留开场节奏，换成办公室场景",
        "style": None,
        "params": None,
        "character_ids": [str(character.id)],
        "creation_mode": "template_remake",
        "template_material_id": template.id,
        "start_run": False,
    }
    fields.update(overrides)
    return _service(db).create_project(**fields)


def _hotspot_project(
    db,
    template,
    character,
    monkeypatch,
    *,
    start_run=False,
    vision=True,
    source_duration=12,
    **overrides,
):
    config = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.CHAT.value))
    config.supports_vision = vision
    db.commit()
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: source_duration)
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "")
    fields = {
        "title": None,
        "platform": "douyin",
        "idea": "",
        "duration_s": None,
        "requirement": "保留冲突节奏，改成原创办公室剧情",
        "style": None,
        "params": None,
        "character_ids": [str(character.id)],
        "creation_mode": "hotspot_follow",
        "template_material_id": template.id,
        "mode": "standard",
        "start_run": start_run,
    }
    fields.update(overrides)
    return _service(db).create_project(**fields)


def test_hotspot_creation_requires_vision_and_creates_no_media_job(db, monkeypatch):
    template = _video_material(db, "热点.mp4")
    character = _character(db, asset_id="asset-20260720211757-qnrdr")

    with pytest.raises(ValueError, match="图片理解"):
        _hotspot_project(db, template, character, monkeypatch, start_run=True, vision=False)
    assert db.scalar(select(func.count(VideoProject.id))) == 0

    project = _hotspot_project(db, template, character, monkeypatch, start_run=True)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    assert project.creation_mode == "hotspot_follow"
    assert project.template_material_id == template.id
    assert "源视频文件名只用于标识" in project.idea
    assert template.name not in project.idea
    assert project.title == "热点跟拍｜原创短片"
    assert project.brief["duration_s"] == 12
    assert run is not None and run.status == RUN_PENDING
    assert _service(db).shots_of(project.id) == []
    assert db.scalar(select(func.count(MediaJob.id))) == 0
    assert _service(db).to_item(project).status == SUBJECT_ANALYZING


def test_hotspot_long_take_preserves_explicit_30s_duration():
    raw = [
        _shot(
            {
                "duration_s": 30,
                "dialogue": "luke：这个瓜怎么挑？",
                "video_prompt": "0-5秒跟拍入场；5-15秒连续挑瓜；15-25秒双人交锋；25-30秒推近收尾",
            }
        )
    ]

    shots = shots_from_model(raw, max_duration_s=30, fit_dialogue=False)
    report = checkup_from_model(
        raw, target_s=30, max_duration_s=30, fit_dialogue=False
    )
    assert shots[0]["duration_s"] == 30
    assert report["total_s"] == 30 and report["adjusted"] == []


def test_hotspot_long_take_renders_one_30s_job(db, monkeypatch):
    character = _character(db, asset_id="asset-20260720211757-qnrdr")
    project = _hotspot_project(
        db, _video_material(db), character, monkeypatch, start_run=False
    )
    service = _service(db)
    assert project.params["hotspot_long_take"] is True
    service.save_shots(
        project.id,
        [_shot({"duration_s": 30, "gen_mode": MODE_REFERENCE})],
    )
    _video_model(db, model_name=SEEDANCE_25)

    jobs = service.render_clips(project.id, [])
    assert len(jobs) == 1
    assert jobs[0].request["params"]["duration"] == 30
    assert jobs[0].request["params"]["generate_audio"] is True


def test_hotspot_long_take_rejects_over_15s_on_other_models(db, monkeypatch):
    project = _hotspot_project(
        db,
        _video_material(db),
        _character(db, asset_id="asset-20260720211757-qnrdr"),
        monkeypatch,
        start_run=False,
    )
    service = _service(db)
    service.save_shots(
        project.id,
        [_shot({"duration_s": 30, "gen_mode": MODE_REFERENCE})],
    )
    _video_model(db, model_name="doubao-seedance-2-0-260128")

    with pytest.raises(ValueError, match="长段多镜需要 Seedance 2.5"):
        service.render_clips(project.id, [])
    assert db.scalar(select(func.count(MediaJob.id))) == 0


# ---- 普通项目的通用长段多镜 ---------------------------------------------------


def test_long_take_note_only_attached_when_enabled(db):
    plain = _script_inputs(_project(db))
    assert plain["long_take_note"] == ""

    project = _project(db, params={"long_take": True})
    note = _script_inputs(_service(db).get_project(project.id))["long_take_note"]
    assert "长段多镜模式" in note and "时间轴" in note


def test_idea_long_take_saves_and_renders_one_30s_job(db):
    project = _project(db, params={"long_take": True})
    service = _service(db)
    assert project.params["long_take"] is True
    # 文生档不依赖首帧产物，专注验证长段时长能落库并入队。
    service.save_shots(project.id, [_shot({"duration_s": 30, "gen_mode": MODE_T2V})])
    assert service.shots_of(project.id)[0].duration_s == 30
    _video_model(db, model_name=SEEDANCE_25)

    jobs = service.render_clips(project.id, [])
    assert len(jobs) == 1
    assert jobs[0].request["params"]["duration"] == 30


def test_idea_long_take_rejects_over_15s_on_other_models(db):
    project = _project(db, params={"long_take": True})
    service = _service(db)
    service.save_shots(project.id, [_shot({"duration_s": 30, "gen_mode": MODE_T2V})])
    _video_model(db, model_name="doubao-seedance-2-0-260128")

    with pytest.raises(ValueError, match="长段多镜需要 Seedance 2.5"):
        service.render_clips(project.id, [])
    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_idea_long_take_keeps_explicit_duration_in_script_run(db, monkeypatch):
    """长段项目跑 run_script 时不按短对白压缩：30 秒镜头配短台词仍保留 30 秒。"""
    project = _project(db, params={"long_take": True})
    service = _service(db)

    async def finish(_db, owner_id, run_id, *, step_key, start_group_index=0):
        return SimpleNamespace(
            parsed={
                "title": "少镜长段测试",
                "narration": "一段话",
                "tags": ["测试"],
                "cover_prompt": "封面",
                "shots": [
                    _shot(
                        {
                            "duration_s": 30,
                            "dialogue": "这句台词很短",
                            "video_prompt": "0-10秒推近；10-20秒环绕；20-30秒拉远收尾",
                        }
                    )
                ],
            }
        )

    monkeypatch.setattr(video_service, "finish_builtin_step", finish)
    asyncio.run(service.run_script(project.id))

    rows = service.shots_of(project.id)
    assert len(rows) == 1
    assert rows[0].duration_s == 30


# ---- 内容模式由用户拍板，策划师无权自行升级 ----------------------------------


def test_standard_run_pins_mode_when_briefer_self_elects_drama(db, monkeypatch):
    """单线表达项目：策划师把带冲突的选题自行输出成 mode=drama 时，落库仍钉回 standard。"""
    character = _character(db)
    project = _project(db, character_ids=[str(character.id)])
    service = _service(db)
    run, steps = _script_run(db, project)
    steps[0].status = STEP_SUCCEEDED
    steps[0].parsed = {
        "mode": "drama",
        "duration_s": 15,
        "story": {
            "logline": "员工与老板争论方案",
            "conflict": {"party_ids": [str(character.id)], "stake": "方案主导权"},
            "beats": [{"id": "b1", "title": "争执", "outcome": "妥协"}],
        },
    }
    db.commit()

    async def finish(_db, owner_id, run_id, *, step_key, start_group_index=0):
        return SimpleNamespace(
            parsed={
                "title": "方案之争",
                "narration": "一段口播",
                "tags": ["职场"],
                "cover_prompt": "办公室封面",
                "shots": [_shot({})],
            }
        )

    monkeypatch.setattr(video_service, "finish_builtin_step", finish)
    asyncio.run(service.run_script(project.id))

    db.refresh(project)
    assert project.brief["mode"] == "standard"
    assert project.brief["story"] is None
    assert len(service.shots_of(project.id)) == 1
    assert db.get(WorkflowRun, run.id).error_msg is None


def test_drama_run_still_rejects_a_single_conflict_party(db, monkeypatch):
    """剧情模式的门槛不被放松：冲突方不足两个时整轮失败，提示去补齐角色。"""
    character = _character(db)
    project = _project(
        db,
        mode="drama",
        character_ids=[str(character.id)],
        story={
            "logline": "员工与老板争论方案",
            "conflict": {"party_ids": [str(character.id)], "stake": "方案主导权"},
            "beats": [{"id": "b1", "title": "争执", "outcome": "妥协"}],
        },
    )
    service = _service(db)
    run, steps = _script_run(db, project)
    steps[0].status = STEP_SUCCEEDED
    steps[0].parsed = {
        "mode": "drama",
        "duration_s": 15,
        "story": {
            "conflict": {"party_ids": [str(character.id)]},
            "beats": [{"id": "b1", "title": "争执", "outcome": "妥协"}],
        },
    }
    db.commit()

    async def finish(_db, owner_id, run_id, *, step_key, start_group_index=0):
        return SimpleNamespace(parsed={"shots": [_shot({})]})

    monkeypatch.setattr(video_service, "finish_builtin_step", finish)
    asyncio.run(service.run_script(project.id))

    db.refresh(run)
    assert run.status == RUN_FAILED
    assert "两个不同的冲突角色" in (run.error_msg or "")
    assert service.shots_of(project.id) == []


# ---- 创作卡复用：输入不变时第二次生成跳过策划步 ------------------------------


def _settled_successful_run(db, project: VideoProject, *, brief_parsed: dict) -> WorkflowRun:
    """把项目当前那条 pending 运行手动落成一次成功的两步运行（不调模型）。"""
    run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.subject_ref == str(project.id))
        .order_by(WorkflowRun.id.desc())
    )
    steps = list(
        db.scalars(
            select(WorkflowRunStep)
            .where(WorkflowRunStep.run_id == run.id)
            .order_by(WorkflowRunStep.sort_order)
        ).all()
    )
    brief_step, script_step = steps
    brief_step.status = STEP_SUCCEEDED
    brief_step.parsed = brief_parsed
    brief_step.output = json.dumps(brief_parsed, ensure_ascii=False)
    # 真实执行的步骤必写 prompt：复用判定的读侧标识就靠它与复用步区分。
    brief_step.prompt = "创作卡渲染 prompt"
    brief_step.elapsed_ms = 3200
    script_step.status = STEP_SUCCEEDED
    script_step.parsed = {"shots": []}
    script_step.prompt = "分镜渲染 prompt"
    script_step.elapsed_ms = 5100
    run.status = RUN_SUCCEEDED
    run.elapsed_ms = 8300
    db.commit()
    return run


def _patch_finish_capturing_start_group(monkeypatch) -> dict:
    captured: dict = {}

    async def finish(_db, owner_id, run_id, *, step_key, start_group_index=0):
        captured["start_group_index"] = start_group_index
        return SimpleNamespace(
            parsed={
                "title": "少镜长段测试",
                "narration": "一段话",
                "tags": ["测试"],
                "cover_prompt": "封面",
                "shots": [_shot({})],
            }
        )

    monkeypatch.setattr(video_service, "finish_builtin_step", finish)
    return captured


def test_script_run_reuses_brief_when_inputs_unchanged(db, monkeypatch):
    project = _project(db)
    service = _service(db)
    brief_parsed = {"mode": "standard", "duration_s": 15, "hook": "先抛结论"}
    first_run = _settled_successful_run(db, project, brief_parsed=brief_parsed)

    service.start_script(project.id)
    new_run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.subject_ref == str(project.id))
        .order_by(WorkflowRun.id.desc())
    )
    assert new_run.id != first_run.id
    captured = _patch_finish_capturing_start_group(monkeypatch)

    asyncio.run(service.run_script(project.id))

    # 续跑从分镜组开始，策划步没有调模型。
    assert captured["start_group_index"] == 1
    brief_row = next(
        row
        for row in WorkflowService(db, OWNER).run_steps(new_run.id)
        if row.key == "brief"
    )
    assert brief_row.status == STEP_SUCCEEDED
    assert brief_row.prompt is None and brief_row.trace is None
    assert brief_row.elapsed_ms == 0
    assert brief_row.parsed == brief_parsed
    assert len(service.shots_of(project.id)) == 1
    detail = service.to_detail(service.get_project(project.id))
    brief_out = next(step for step in detail.script_run.steps if step.key == "brief")
    script_out = next(step for step in detail.script_run.steps if step.key == "script")
    assert brief_out.reused is True
    assert script_out.reused is False


def test_script_run_reruns_brief_when_inputs_changed(db, monkeypatch):
    project = _project(db)
    service = _service(db)
    _settled_successful_run(
        db, project, brief_parsed={"mode": "standard", "duration_s": 15}
    )

    # 补充要求变化会改变运行输入快照，必须重新走完整两步。
    service.start_script(project.id, requirement="结尾要一句口号")
    captured = _patch_finish_capturing_start_group(monkeypatch)
    asyncio.run(service.run_script(project.id))

    assert captured["start_group_index"] == 0
    new_run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.subject_ref == str(project.id))
        .order_by(WorkflowRun.id.desc())
    )
    brief_row = next(
        row for row in WorkflowService(db, OWNER).run_steps(new_run.id) if row.key == "brief"
    )
    # 打桩的 finish 不会真跑步骤：从头跑时策划步保持 pending，证明没被预写复用。
    assert brief_row.status == "pending"


def test_script_run_does_not_reuse_brief_after_failed_run(db, monkeypatch):
    project = _project(db)
    service = _service(db)
    failed_run, _ = _script_run(db, project)
    failed_run.status = RUN_FAILED
    failed_run.error_msg = "模型没有产出任何合法镜头"
    db.commit()

    service.start_script(project.id)
    captured = _patch_finish_capturing_start_group(monkeypatch)
    asyncio.run(service.run_script(project.id))

    assert captured["start_group_index"] == 0


# ---- 联网查资料：搜索 MCP 预处理与创作卡复用的配合 ----------------------------


def _search_mcp_server(db, owner_id: int = OWNER) -> McpServer:
    server = McpServer(
        owner_id=owner_id,
        name="千帆搜索",
        transport="streamable_http",
        url="http://localhost:1/mcp",
        enabled=True,
        last_test_ok=True,
        tools_snapshot=[
            {
                "name": "webSearch",
                "description": "联网搜索网页",
                "input_schema": {"properties": {"query": {"type": "string"}}},
            }
        ],
    )
    db.add(server)
    db.commit()
    return server


def test_create_project_with_web_research_requires_search_mcp(db):
    with pytest.raises(ValueError, match="MCP"):
        _project(db, params={"web_research": True})

    _search_mcp_server(db)
    project = _project(db, params={"web_research": True}, start_run=False)
    assert project.params["web_research"] is True


def test_web_research_injects_search_results_into_run_inputs(db, monkeypatch):
    _search_mcp_server(db)
    project = _project(db, params={"web_research": True}, start_run=False)
    service = _service(db)
    service.start_script(project.id)
    searches: list[str] = []

    async def fake_research(sdb, owner_id, query):
        searches.append(query)
        return "热点背景：某事件三天内登顶热搜"

    monkeypatch.setattr(video_service, "research_topic", fake_research)
    captured = _patch_finish_capturing_start_group(monkeypatch)

    asyncio.run(service.run_script(project.id))

    assert searches == [project.idea]
    assert captured["start_group_index"] == 0
    run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.subject_ref == str(project.id))
        .order_by(WorkflowRun.id.desc())
    )
    note = run.inputs["research_note"]
    assert "热点背景" in note and "联网资料" in note


def test_web_research_disabled_makes_no_search_call(db, monkeypatch):
    _search_mcp_server(db)
    project = _project(db, start_run=False)
    service = _service(db)
    service.start_script(project.id)

    async def fake_research(sdb, owner_id, query):
        raise AssertionError("没开联网就不该调搜索")

    monkeypatch.setattr(video_service, "research_topic", fake_research)
    _patch_finish_capturing_start_group(monkeypatch)

    asyncio.run(service.run_script(project.id))

    run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.subject_ref == str(project.id))
        .order_by(WorkflowRun.id.desc())
    )
    assert run.inputs["research_note"] == ""


def test_web_research_skips_search_when_brief_is_reused(db, monkeypatch):
    _search_mcp_server(db)
    # 与 test_script_run_reuses_brief_when_inputs_unchanged 同构：创建即建首个 run
    # （brief_note 固定空串），不手改创作卡，两次运行除 research_note 外输入天然一致。
    project = _project(db, params={"web_research": True})
    service = _service(db)

    # 第一次运行：把创建时建的 run 手工落成成功（brief 步带 parsed），补上联网资料。
    first_run = _settled_successful_run(
        db, project, brief_parsed={"mode": "standard", "duration_s": 15, "hook": "先抛结论"}
    )
    first_run.inputs = {
        **first_run.inputs,
        "research_note": video_service._research_note("同一份热点资料"),
    }
    db.commit()

    # 第二次运行：输入没变，预填资料后 brief 复用应命中，搜索一次都不能再调。
    service.start_script(project.id)
    calls = []

    async def unreachable_research(sdb, owner_id, query):
        calls.append(query)
        return "不该被调用"

    monkeypatch.setattr(video_service, "research_topic", unreachable_research)
    captured = _patch_finish_capturing_start_group(monkeypatch)
    asyncio.run(service.run_script(project.id))

    assert calls == []
    assert captured["start_group_index"] == 1


def test_web_research_failure_fails_the_run_without_shots(db, monkeypatch):
    _search_mcp_server(db)
    project = _project(db, params={"web_research": True}, start_run=False)
    service = _service(db)
    service.start_script(project.id)

    async def broken_research(sdb, owner_id, query):
        raise ValueError("联网搜索调用失败（MCP 服务「千帆搜索」）：连接被拒绝")

    monkeypatch.setattr(video_service, "research_topic", broken_research)
    run, _ = _script_run(db, project)

    asyncio.run(service.run_script(project.id))

    db.refresh(run)
    assert run.status == RUN_FAILED
    assert "联网搜索" in (run.error_msg or "")
    assert service.shots_of(project.id) == []


def test_hotspot_custom_context_is_the_script_topic(db, monkeypatch):
    context = "参考华强买瓜的热点结构，保留挑瓜质疑，人物和台词全部原创"
    project = _hotspot_project(
        db,
        _video_material(db),
        _character(db),
        monkeypatch,
        start_run=True,
        idea=context,
    )
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))

    assert project.idea == context
    assert run.inputs["idea"] == context


@pytest.mark.parametrize(
    ("source_duration", "target_duration"),
    [(1, 5), (4, 5), (12, 12), (95, 60), (600, 60)],
)
def test_hotspot_source_duration_is_not_direct_reference_limit(
    db, monkeypatch, source_duration, target_duration
):
    project = _hotspot_project(
        db,
        _video_material(db),
        _character(db),
        monkeypatch,
        start_run=False,
        source_duration=source_duration,
    )

    assert project.brief["duration_s"] == target_duration
    assert project.template_material_id is not None
    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_hotspot_workflow_creates_editable_shots_without_source_video(db, monkeypatch):
    template = _video_material(db, "热点.mp4")
    character = _character(db, asset_id="asset-20260720211757-qnrdr")
    project = _hotspot_project(db, template, character, monkeypatch, start_run=True)
    service = _service(db)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    calls = []

    async def analyze(config, path, requirement):
        calls.append(requirement)
        return "开场快速抛冲突，中段两次升级，结尾用动作回收。"

    async def finish(_db, owner_id, run_id, *, step_key, start_group_index=0):
        assert step_key == "script"
        return SimpleNamespace(
            parsed={
                "title": "原创办公室交锋",
                "narration": "两位同事围绕临时需求展开对手戏。",
                "tags": ["原创剧情"],
                "cover_prompt": "办公室双人近景",
                "shots": [_shot({"gen_mode": MODE_REFERENCE})],
            }
        )

    monkeypatch.setattr(video_service, "analyze_hotspot", analyze)
    monkeypatch.setattr(video_service, "finish_builtin_step", finish)
    asyncio.run(service.run_script(project.id))

    rows = service.shots_of(project.id)
    assert len(rows) == 1
    assert project.template_analysis.startswith("开场快速抛冲突")
    assert calls == ["保留冲突节奏，改成原创办公室剧情"]
    assert project.template_analysis in run.inputs["template_note"]
    # 长段指令已从 template_note 抽到与普通项目共用的 long_take_note。
    assert "长段多镜模式" in run.inputs["long_take_note"]
    detail = service.to_detail(project)
    assert detail.hotspot_analysis == project.template_analysis
    assert detail.template_url.endswith(template.rel_path)

    _video_model(db)
    job = service.render_clips(project.id, [])[0]
    assert job.request["images"] == [
        {"role": ROLE_REFERENCE_IMAGE, "asset_id": character.asset_id}
    ]
    assert all(item.get("role") != ROLE_REFERENCE_VIDEO for item in job.request["images"])
    assert all(item.get("rel_path") != template.rel_path for item in job.request["images"])
    assert "@视频1" not in job.request["prompt"]


def test_hotspot_analysis_is_cached_and_invalidated_by_new_requirement(db, monkeypatch):
    template = _video_material(db)
    character = _character(db)
    project = _hotspot_project(db, template, character, monkeypatch, start_run=True)
    service = _service(db)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    calls = []

    async def analyze(config, path, requirement):
        calls.append(requirement)
        return "热点结构分析"

    monkeypatch.setattr(video_service, "analyze_hotspot", analyze)
    asyncio.run(service._prepare_hotspot_analysis(project, run))
    asyncio.run(service._prepare_hotspot_analysis(project, run))

    assert len(calls) == 1
    assert project.template_analysis == "热点结构分析"
    assert run.inputs["template_note"].endswith("热点结构分析\n\n")

    service.update_project(project.id, requirement="改成菜市场原创对手戏")
    db.refresh(project)
    assert project.template_analysis is None


def test_hotspot_start_script_invalidates_changed_requirement(db, monkeypatch):
    project = _hotspot_project(
        db, _video_material(db), _character(db), monkeypatch, start_run=False
    )
    project.template_analysis = "旧分析"
    db.commit()

    _service(db).start_script(project.id, requirement="保留三拍节奏，换成校园")
    db.refresh(project)
    assert project.template_analysis is None
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    assert run is not None


def test_hotspot_legacy_analysis_cache_is_refreshed(db, monkeypatch):
    project = _hotspot_project(
        db, _video_material(db), _character(db), monkeypatch, start_run=False
    )
    project.template_analysis = "旧四帧分析"
    db.commit()

    _service(db).start_script(project.id)
    db.refresh(project)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))
    assert project.template_analysis is None
    assert run.inputs["template_note"] == ""


def test_hotspot_http_create_queues_script_task(client, db, monkeypatch):
    config = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.CHAT.value))
    config.supports_vision = True
    db.commit()
    template = _video_material(db, "热点.mp4")
    character = _character(db)
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: 12)
    calls = []

    async def fake_script_task(owner_id, project_id, expected_mode):
        calls.append((owner_id, project_id, expected_mode))

    monkeypatch.setattr("app.routers.videos._script_task", fake_script_task)

    response = client.post(
        "/api/office/videos",
        json={
            "title": "热点原创跟拍",
            "platform": "douyin",
            "creation_mode": "hotspot_follow",
            "idea": "",
            "template_material_id": template.id,
            "character_ids": [str(character.id)],
            "requirement": "保留快节奏，写原创对白",
            "mode": "standard",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0 and body["message"] == "已开始拆解热点并生成原创分镜"
    project_id = body["data"]["id"]
    assert body["data"]["creation_mode"] == "hotspot_follow"
    assert calls == [(OWNER, project_id, "standard")]
    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_hotspot_preprocess_failure_finishes_pending_run(db, monkeypatch):
    project = _hotspot_project(
        db,
        _video_material(db),
        _character(db),
        monkeypatch,
        start_run=True,
    )
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id)))

    async def broken_analysis(config, path, requirement):
        raise ValueError("热点视频抽帧失败：Option not found")

    monkeypatch.setattr(video_service, "analyze_hotspot", broken_analysis)
    asyncio.run(_service(db).run_script(project.id))
    db.refresh(run)

    assert run.status == RUN_FAILED
    assert "Option not found" in run.error_msg
    assert run.started_at is not None and run.finished_at is not None
    assert run.elapsed_ms is not None
    item = _service(db).to_item(project)
    assert item.status == SUBJECT_ERROR and "Option not found" in item.error_msg


def _face_project(db, template, character, monkeypatch, *, duration: int = 12, **overrides):
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: duration)
    fields = {
        "title": "原片换脸",
        "platform": "douyin",
        "idea": "",
        "duration_s": None,
        "requirement": None,
        "style": None,
        "params": {"tts_enabled": True, "generate_audio": True, "chain_clips": True},
        "creation_mode": "face_swap",
        "template_material_id": template.id,
        "face_swap": {
            "character_id": str(character.id),
            "consent_confirmed": True,
            "strength": 0.65,
        },
    }
    fields.update(overrides)
    return _service(db).create_project(**fields)


def _succeed_job(db, job: MediaJob) -> None:
    stored = media_store.store_blob(int((job.request or {}).get("project_id") or 1), MP4)
    job.status = JOB_SUCCEEDED
    job.rel_path = stored.rel_path
    job.mime = stored.mime
    job.file_size = stored.size
    db.commit()


def _fake_template_cut(monkeypatch) -> None:
    monkeypatch.setattr(
        video_service,
        "cut_template_segment",
        lambda project_id, _source, **_: media_store.store_blob(project_id, MP4).rel_path,
    )


def test_template_project_requires_owned_video_and_supported_duration(db, monkeypatch):
    character = _character(db)
    foreign = _video_material(db, owner_id=OTHER)
    image = _material(db)

    with pytest.raises(ValueError, match="不存在"):
        _template_project(db, foreign, character, monkeypatch)
    with pytest.raises(ValueError, match="模板必须是视频"):
        _template_project(db, image, character, monkeypatch)
    with pytest.raises(ValueError, match="最长支持 60 秒"):
        _template_project(db, _video_material(db), character, monkeypatch, source_duration=61)
    with pytest.raises(ValueError, match="至少 4 秒"):
        _template_project(db, _video_material(db), character, monkeypatch, source_duration=3)

    project = _template_project(db, _video_material(db), character, monkeypatch)
    assert project.creation_mode == "template_remake"
    assert project.template_analysis is None
    assert project.script == ""


def test_template_direct_creation_queues_video_without_script(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _fake_template_cut(monkeypatch)
    _video_model(db)
    template = _video_material(db)
    character = _character(db, asset_id="asset-20260720211757-qnrdr")

    project = _template_project(db, template, character, monkeypatch, start_run=True)
    rows = _service(db).shots_of(project.id)

    assert len(rows) == 1
    assert rows[0].duration_s == 12
    assert rows[0].gen_mode == MODE_REFERENCE
    assert project.brief["mode"] == "standard"
    assert db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id))) is None
    job = db.get(MediaJob, rows[0].video_job_id)
    assert job.status == JOB_QUEUED
    assert job.request["images"][0] == {
        "role": ROLE_REFERENCE_IMAGE,
        "asset_id": character.asset_id,
    }
    reference = job.request["images"][1]
    assert reference["role"] == ROLE_REFERENCE_VIDEO
    assert reference["rel_path"].startswith(f"videos/{project.id}/")
    assert reference["rel_path"] != template.rel_path
    assert "保留开场节奏，换成办公室场景" in job.request["prompt"]


def test_template_direct_render_uses_latest_requirement_and_keeps_character(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _fake_template_cut(monkeypatch)
    template = _video_material(db)
    character = _character(db, asset_id="asset-20260720211757-qnrdr")
    project = _template_project(db, template, character, monkeypatch)
    _video_model(db)
    service = _service(db)
    shot = service.shots_of(project.id)[0]

    job = service.render_clips(project.id, [shot.id])[0]
    assert job.request["prompt"].startswith(video_service.TEMPLATE_REFERENCE_HINT)
    assert "@视频1" in job.request["prompt"]
    assert job.request["params"]["ratio"] == "9:16"

    service.update_project(project.id, requirement="保留冲突转折，换成夜间家中")
    # 存量首帧标记也不影响直接重制：只忽略首帧，目标人物参考图仍保留。
    shot.gen_mode = MODE_FIRST_FRAME
    shot.image_job_id = None
    db.commit()
    latest = service.render_clips(project.id, [shot.id])[0]
    assert latest.request["images"] == job.request["images"]
    assert "保留冲突转折，换成夜间家中" in latest.request["prompt"]
    assert "保留开场节奏" not in latest.request["prompt"]


def test_template_video_is_sufficient_without_character_images(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _fake_template_cut(monkeypatch)
    template = _video_material(db)
    character = _character(db)
    project = _template_project(db, template, character, monkeypatch)
    character.rel_path = ""
    db.commit()
    _video_model(db)
    service = _service(db)
    shot = service.shots_of(project.id)[0]

    job = service.render_clips(project.id, [shot.id])[0]

    assert len(job.request["images"]) == 1
    reference = job.request["images"][0]
    assert reference["role"] == ROLE_REFERENCE_VIDEO
    assert reference["rel_path"].startswith(f"videos/{project.id}/")
    assert reference["rel_path"] != template.rel_path


def test_template_long_video_automatically_segments_and_reuses_cache(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _video_model(db, model_name=SEEDANCE_25)
    template = _video_material(db)
    character = _character(db)
    project = _template_project(db, template, character, monkeypatch, source_duration=31)
    service = _service(db)
    rows = service.shots_of(project.id)
    calls = []

    def cut(project_id, source, *, start_s, duration_s):
        calls.append((project_id, source, start_s, duration_s))
        return media_store.store_blob(project_id, MP4).rel_path

    monkeypatch.setattr(video_service, "cut_template_segment", cut)

    first = service.render_clips(project.id, [])
    second = service.render_clips(project.id, [])

    assert [(row.start_s, row.duration_s) for row in rows] == [(0, 16), (16, 15)]
    assert [(call[2], call[3]) for call in calls] == [(0, 16), (16, 15)]
    assert len(calls) == 2, "重渲必须复用项目目录里的切段，不能重复跑 FFmpeg"
    assert len(first) == len(second) == 2
    first_paths = [job.request["images"][-1]["rel_path"] for job in first]
    second_paths = [job.request["images"][-1]["rel_path"] for job in second]
    assert first_paths == second_paths
    assert all(path != template.rel_path for path in first_paths)
    assert [job.request["params"]["duration"] for job in first] == [16, 15]
    db.refresh(project)
    assert project.params["template_segments"] == {
        "1": first_paths[0],
        "2": first_paths[1],
    }
    assert project.params["template_segments_no_audio"] is True

    params = dict(project.params)
    params["generate_audio"] = True
    service.update_project(project.id, params=params)
    db.refresh(project)
    assert project.params["template_segments"]["1"] == first_paths[0]
    for job in second:
        _succeed_job(db, job)
    publish = service.compose_publish(project.id)
    assert publish.request["sources"] == [job.rel_path for job in second]
    assert publish.request["native_audio"] is True


def test_template_legacy_cached_segments_are_recut_without_audio(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _video_model(db, model_name=SEEDANCE_25)
    template = _video_material(db)
    project = _template_project(
        db, template, _character(db), monkeypatch, source_duration=31
    )
    service = _service(db)
    rows = service.shots_of(project.id)
    old_first = media_store.store_blob(project.id, MP4).rel_path
    old_second = media_store.store_blob(project.id, MP4).rel_path
    project.params = {
        **(project.params or {}),
        "template_segments": {"1": old_first, "2": old_second},
        "template_segments_no_audio": False,
    }
    db.commit()
    calls = []

    def cut(project_id, source, *, start_s, duration_s):
        calls.append((start_s, duration_s))
        return media_store.store_blob(project_id, MP4).rel_path

    monkeypatch.setattr(video_service, "cut_template_segment", cut)

    service.render_clips(project.id, [rows[1].id])
    db.refresh(project)
    assert calls == [(16, 15)]
    assert set(project.params["template_segments"]) == {"2"}
    assert project.params["template_segments_no_audio"] is True

    service.render_clips(project.id, [rows[0].id])
    assert calls == [(16, 15), (0, 16)], "未选中的旧带音轨片段不能被误标为无声"


def test_template_long_creation_failure_cleans_segment_files(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _video_model(db, model_name=SEEDANCE_25)
    template = _video_material(db)
    character = _character(db)

    def cut(project_id, source, *, start_s, duration_s):
        return media_store.store_blob(project_id, MP4).rel_path

    def fail_enqueue(*args, **kwargs):
        raise RuntimeError("入队失败")

    monkeypatch.setattr(video_service, "cut_template_segment", cut)
    monkeypatch.setattr(video_service.media_jobs, "enqueue", fail_enqueue)

    with pytest.raises(RuntimeError, match="入队失败"):
        _template_project(
            db, template, character, monkeypatch, source_duration=31, start_run=True
        )

    assert db.scalar(select(func.count(VideoProject.id))) == 0
    assert db.scalar(select(func.count(VideoShot.id))) == 0
    assert db.scalar(select(func.count(MediaJob.id))) == 0
    videos_dir = settings.upload_media_path / "videos"
    leftover = list(videos_dir.glob("*")) if videos_dir.exists() else []
    assert leftover == []


def test_template_reference_uses_adaptive_ratio_for_seedance_25(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _fake_template_cut(monkeypatch)
    project = _template_project(db, _video_material(db), _character(db), monkeypatch)
    _video_model(db, model_name=SEEDANCE_25)
    service = _service(db)
    shot = service.shots_of(project.id)[0]

    job = service.render_clips(project.id, [shot.id])[0]

    assert job.request["params"]["ratio"] == "adaptive"


def test_template_render_requires_public_base_before_enqueue(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "")
    project = _template_project(db, _video_material(db), _character(db), monkeypatch)
    _video_model(db)
    service = _service(db)
    shot = service.shots_of(project.id)[0]

    with pytest.raises(ValueError, match="PUBLIC_MEDIA_BASE_URL"):
        service.render_clips(project.id, [shot.id])

    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_template_render_rejects_oversized_legacy_reference(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    project = _template_project(db, _video_material(db), _character(db), monkeypatch)
    _video_model(db, model_name=SEEDANCE_25)
    service = _service(db)
    shot = service.shots_of(project.id)[0]
    # 模拟改造前已经创建的项目：创建时 12 秒，真实模板在渲染前探测为 31 秒。
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: 31)

    with pytest.raises(ValueError, match="30 秒参考视频上限"):
        service.render_clips(project.id, [shot.id])

    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_template_project_rejects_reference_previous_clip(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    project = _template_project(db, _video_material(db), _character(db), monkeypatch)
    service = _service(db)
    _video_model(db)
    shot = service.shots_of(project.id)[0]

    with pytest.raises(ValueError, match="不能再同时开启"):
        service.render_clips(project.id, [shot.id], reference_previous=True)

    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_template_direct_rejects_script_frames_and_shot_editing(db, monkeypatch):
    project = _template_project(db, _video_material(db), _character(db), monkeypatch)
    service = _service(db)
    shot = service.shots_of(project.id)[0]

    with pytest.raises(ValueError, match="不使用脚本"):
        service.start_script(project.id)
    with pytest.raises(ValueError, match="不能编辑分镜"):
        service.save_shots(project.id, [_shot({})])
    with pytest.raises(ValueError, match="不使用首帧"):
        service.render_frames(project.id, [shot.id])


def test_face_project_autoqueues_preview_without_script_or_tts(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _face_swap_model(db)
    template = _video_material(db)
    character = _character(db)
    project = _face_project(db, template, character, monkeypatch)

    rows = _service(db).shots_of(project.id)
    assert len(rows) == 1 and rows[0].duration_s == 12
    assert project.character_ids == [str(character.id)]
    assert project.params["tts_enabled"] is False
    assert project.params["generate_audio"] is False
    assert project.params["chain_clips"] is False
    assert db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id))) is None

    detail = _service(db).to_detail(project)
    assert detail.template_url == f"/uploads/{template.rel_path}"
    assert detail.face_swap.source_duration_s == 12
    preview = detail.face_swap.preview_job
    assert preview.status == JOB_QUEUED
    assert db.get(MediaJob, preview.id).provider == "faceswap"
    assert rows[0].video_job_id == preview.id
    job = db.get(MediaJob, preview.id)
    assert job.request["duration_s"] == 3
    assert job.request["strength"] == 0.65
    assert job.request["source_url"].startswith("https://media.example.com/uploads/materials/")
    assert job.request["target_url"].startswith("https://media.example.com/uploads/characters/")


def test_face_project_creation_cleans_up_when_preview_enqueue_fails(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _face_swap_model(db)
    template = _video_material(db)
    character = _character(db)

    def fail_enqueue(self, project_id, *, preview):
        raise RuntimeError("入队失败")

    monkeypatch.setattr(video_service.VideoService, "render_face_swap", fail_enqueue)
    with pytest.raises(RuntimeError, match="入队失败"):
        _face_project(db, template, character, monkeypatch)

    assert db.scalar(select(func.count(VideoProject.id))) == 0
    assert db.scalar(select(func.count(VideoShot.id))) == 0
    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_face_project_creation_rolls_back_when_commit_fails(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _face_swap_model(db)
    template = _video_material(db)
    character = _character(db)

    def fail_commit():
        raise RuntimeError("提交失败")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="提交失败"):
        _face_project(db, template, character, monkeypatch)

    assert db.scalar(select(func.count(VideoProject.id))) == 0
    assert db.scalar(select(func.count(VideoShot.id))) == 0
    assert db.scalar(select(func.count(MediaJob.id))) == 0


def test_face_project_requires_consent_config_and_short_source(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    template = _video_material(db)
    character = _character(db)

    with pytest.raises(ValueError, match="尚未配置换脸服务"):
        _face_project(db, template, character, monkeypatch)
    _face_swap_model(db, tested=False)
    with pytest.raises(ValueError, match="连通性测试"):
        _face_project(db, template, character, monkeypatch)
    config = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.FACE_SWAP.value))
    config.last_test_ok = True
    db.commit()

    with pytest.raises(ValueError, match="本人授权"):
        _face_project(
            db,
            template,
            character,
            monkeypatch,
            face_swap={"character_id": str(character.id), "consent_confirmed": False},
        )
    with pytest.raises(ValueError, match="60 秒"):
        _face_project(db, template, character, monkeypatch, duration=61)


def test_face_full_requires_successful_preview_and_preview_cannot_compose(db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _face_swap_model(db)
    template = _video_material(db)
    character = _character(db)
    project = _face_project(db, template, character, monkeypatch)
    service = _service(db)

    with pytest.raises(ValueError, match="已有换脸作业"):
        service.render_face_swap(project.id, preview=False)
    preview = service.to_detail(project).face_swap.preview_job
    db.get(MediaJob, preview.id).status = JOB_CANCELLED
    db.commit()
    with pytest.raises(ValueError, match="先完成 3 秒试换"):
        service.render_face_swap(project.id, preview=False)
    with pytest.raises(ValueError, match="3 秒试换"):
        service.compose_publish(project.id)

    _succeed_job(db, db.get(MediaJob, preview.id))
    full = service.render_face_swap(project.id, preview=False)
    assert full.request["duration_s"] == 12 and full.request["preview"] is False
    assert full.id != preview.id

    _succeed_job(db, full)
    service.update_project(project.id, params={"tts_enabled": True, "generate_audio": True, "chain_clips": True})
    service.shots_of(project.id)[0].dialogue = "旧数据里残留的台词"
    db.commit()
    publish = service.compose_publish(project.id)
    assert project.params["tts_enabled"] is False
    assert publish.request["preserve_audio"] is True
    assert publish.request["source_rel_path"] == template.rel_path
    assert publish.request["sources"] == [full.rel_path]
    assert "tts" not in publish.request
    detail = service.to_detail(project)
    assert detail.face_swap.preview_job.status == JOB_SUCCEEDED
    assert detail.face_swap.full_job.status == JOB_SUCCEEDED


def test_face_http_render_rejects_duplicate_and_returns_latest_jobs(client, db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    _face_swap_model(db)
    template = _video_material(db)
    character = _character(db)
    project = _face_project(db, template, character, monkeypatch)

    response = client.post(f"/api/office/videos/{project.id}/face-swap", json={"preview": True})
    assert response.status_code == 200
    assert "已有换脸作业" in response.json()["message"]

    detail = client.get(f"/api/office/videos/{project.id}").json()["data"]
    assert detail["creation_mode"] == "face_swap"
    assert detail["face_swap"]["preview_job"]["status"] == "queued"
def test_template_http_create_skips_chat_and_queues_direct(client, db, monkeypatch):
    monkeypatch.setattr(video_service.settings, "PUBLIC_MEDIA_BASE_URL", "https://media.example.com")
    monkeypatch.setattr(video_service, "probe_video_duration", lambda path: 12)
    _fake_template_cut(monkeypatch)
    _video_model(db)
    template = _video_material(db)
    character = _character(db)
    chat = db.scalar(select(ModelConfig).where(ModelConfig.purpose == ModelPurpose.CHAT.value))
    db.delete(chat)
    db.commit()

    response = client.post(
        "/api/office/videos",
        json={
            "title": "直接重制 HTTP",
            "platform": "douyin",
            "creation_mode": "template_remake",
            "idea": "",
            "template_material_id": template.id,
            "character_ids": [str(character.id)],
            "requirement": "保留冲突和节奏，换成家中场景",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0 and body["message"] == "已开始直接重制"
    project = db.get(VideoProject, body["data"]["id"])
    assert db.scalar(select(WorkflowRun).where(WorkflowRun.subject_ref == str(project.id))) is None
    shot = _service(db).shots_of(project.id)[0]
    assert db.get(MediaJob, shot.video_job_id).status == JOB_QUEUED

