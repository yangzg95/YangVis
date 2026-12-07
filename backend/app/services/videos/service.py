"""智能应用 · 短视频：项目存取、脚本触发与首帧/片段渲染入队。

数据访问按单个用户隔离（与 :class:`ResumeService`、:class:`SlideService` 同一
约定）：所有查询都经过 :meth:`VideoService._scope`，handler 不直接接触 session。

**两阶段、两套事实源**——这是这个功能唯一需要记住的架构，也是它和幻灯片最不像的地方：

* 脚本阶段（想法 → 创作卡 → 分镜）是几十秒量级的一次模型调用，走工作流引擎，
  进度在认领本项目的那条 ``workflow_run`` 上，界面上的 ``status`` / ``error_msg``
  由 :func:`subject_state` 从它翻译出来；
* 渲染阶段（镜头 → 首帧图）是**分钟级的外部异步任务**，走 ``media_job``，状态与
  产物路径都只在作业行上，由 :mod:`app.services.media.jobs` 的常驻循环推进。

于是 ``video_project`` 和 ``video_shot`` 两行都没有状态列：镜头行只留一个指向
最近一次作业的指针，封面连指针都不留（按 ``biz_type`` + ``biz_id`` 查最新那条
成功的作业）。想加一列 status 的冲动在这里一定是错的——那就有第三份事实源要同步，
而重启时它们必然给出三个答案。

渲染阶段有三个入队口：``render_frames``（首帧图）、``render_clips``（视频片段）、
``render_cover``（封面图）。首帧档的片段吃本镜首帧产物；模板重制会把项目模板直接挂成
参考视频，重做普通片段时也可选上一版成片（``reference_previous``）。两种视频参考都要
``PUBLIC_MEDIA_BASE_URL``，且都不能与首帧混用。
``first_last_frame`` 那一档还没开——尾帧要另起一条产物链路，入队时当场拒绝。
"""
from __future__ import annotations

import copy
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import Select, and_, delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.entities import (
    MaterialAsset,
    MediaJob,
    ModelConfig,
    PublishJob,
    VideoProject,
    VideoShot,
    WorkflowRun,
    WorkflowRunStep,
)
from app.models.schemas import (
    MediaCapacityItem,
    MediaJobOut,
    ModelPurpose,
    PublishJobOut,
    PublishJobProgress,
    VideoBrief,
    VideoDramaCheckup,
    VideoFaceSwapInfo,
    VideoFaceSwapOptions,
    VideoParams,
    VideoProjectDetail,
    VideoProjectItem,
    VideoPublish,
    VideoScriptCheckup,
    VideoScriptRunOut,
    VideoScriptStepOut,
    VideoShotOut,
    VideoStageProgress,
    VideoStyle,
)
from app.services.agent_run import model_error_text, require_chat_model
from app.services.characters.service import CharacterService
from app.services.media import (
    BIZ_VIDEO_COVER,
    BIZ_VIDEO_SHOT,
    JOB_ACTIVE_STATES,
    JOB_CANCELLED,
    JOB_EXPIRED,
    JOB_FAILED,
    JOB_FINAL_STATES,
    JOB_SUCCEEDED,
    KIND_IMAGE,
    KIND_VIDEO,
    MODE_FIRST_FRAME,
    MODE_FIRST_LAST_FRAME,
    MODE_REFERENCE,
    ROLE_FIRST_FRAME,
    ROLE_REFERENCE_IMAGE,
    ROLE_REFERENCE_VIDEO,
    VIDEO_GEN_MODES,
)
from app.services.media import jobs as media_jobs
from app.services.media import ark, faceswap, store
from app.services.materials import KIND_IMAGE as MATERIAL_IMAGE
from app.services.materials.service import MaterialService
from app.services.materials.store import store_material
from app.services.model_config import default_model_config
from app.services.publish import (
    CHANNEL_MANUAL,
    PUBLISH_ACTIVE_STATES,
    PUBLISH_QUEUED,
)
from app.services.videos.dialogue import parse_dialogue_turns
from app.services.videos.research import discover_search_tool, research_topic
from app.services.videos.normalize import (
    checkup_from_model,
    clamp_shot_duration,
    drama_checkup,
    drama_story_error,
    normalize_brief,
    normalize_scene_key,
    SHOT_MAX_S,
    shots_from_model,
    text_of,
)
from app.services.videos.hotspot import ANALYSIS_VERSION, analyze_hotspot
from app.services.videos.probe import probe_video_duration
from app.services.videos.remake import cut_template_segment, plan_template_segments
from app.services.workflows.builtin import finish_builtin_step, start_builtin
from app.services.workflows.defs import WorkflowService
from app.services.workflows.runs import (
    fail_run,
    latest_run,
    latest_runs,
    running_subjects,
    subject_state,
)
from app.services.workflows import (
    RUN_PENDING,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    STEP_PENDING,
    STEP_SUCCEEDED,
    SUBJECT_UPLOADED,
    SUBJECT_VIDEO_PROJECT,
)
from app.timeutil import db_now

logger = logging.getLogger("yangvis.videos")

# LIKE 通配符转义，与素材库/笔记同一张表：用户搜的 % 与 _ 是普通字符。
_LIKE_ESCAPE = str.maketrans({"/": "//", "%": "/%", "_": "/_"})

settings = get_settings()

# 脚本那条内置流程，以及它两步的 key：产物分别落在这里的两个 JSON 列上。
WORKFLOW_SCRIPT = "video-script-generation"
STEP_BRIEF = "brief"
STEP_SCRIPT = "script"

# 镜头时长的落地区间统一走 normalize.clamp_shot_duration：那一层按台词长度重算时长
# 用的是同一把尺子，两处各写一份迟早会漂。

# 平台只影响人设里的节奏与时长偏好，不写死任何平台规则；这里是给策划师的那句话。
PLATFORM_LABELS = {
    "douyin": "抖音（竖屏，前 3 秒定生死，节奏快）",
    "kuaishou": "快手（竖屏，老铁式直给，人物要亲切）",
    "other": "通用短视频（竖屏）",
}

# 「参考上一版」拼在运动提示词**最前面**：方舟的示例都显式引用素材编号，只挂素材不
# 引用，模型可能直接忽略它；放前面还能保证它不被 480 字上限截掉。
#
# 措辞刻意避开「修改/替换/去掉」与「延长/续写」：挂了参考视频后，2.0 系会按提示词意图
# 把任务判成参考生视频/视频编辑/视频延长三类之一，后两类要求 ratio=adaptive、
# duration=-1，与这里按镜传的 9:16 + 镜头秒数冲突（异步报错）。能显式锁定子任务的
# omni_reference_task_type 只有 2.5 支持，2.0 系传不得，所以只能靠措辞落在「参考」那类。
REFERENCE_PREVIOUS_HINT = "参考@视频1的主体形象、画面风格与运镜节奏，按以下描述重新生成一段视频："
TEMPLATE_REFERENCE_HINT = (
    "模板重制：参考@视频1的画面风格、镜头语言与节奏，按以下要求重新生成原创视频，"
    "不要复制原片字幕、品牌标识或受保护内容："
)

# Seedance 2.5 型号识别：方舟接入点 ID 形如 doubao-seedance-2-5-251015（系列名里的
# 点在 ID 里写成连字符），也兼容直接填 doubao-seedance-2.5 系列名的配置。
# 2.5 起首帧/首尾帧生视频的输出画幅由首帧图决定，请求里带显式 ratio 会被上游
# 400 InvalidParameter.TaskTypeConstraint 拒掉（原话：the output ratio follows
# the first-frame image），这一档只能发 adaptive。
_SEEDANCE_25_TOKENS = ("seedance-2-5", "seedance-2.5", "seedance2.5", "seedance2-5")


def _is_seedance_25(model_name: str) -> bool:
    name = (model_name or "").lower()
    return any(token in name for token in _SEEDANCE_25_TOKENS)


def _clamp_prompt(text: str) -> str:
    """提示词按方舟的字数限制截断。

    在**写入时**截而不是发送时截：用户在工作台里看到的就该是实际喂给模型的那段，
    不然改了半天看不见变化，而模型收到的一直是前 480 字。
    """
    limit = settings.VIDEO_MAX_PROMPT_CHARS
    clean = (text or "").strip()
    return clean if len(clean) <= limit else clean[:limit]


def _shot_nums(orders: Sequence[int]) -> str:
    return "、".join(str(num) for num in orders)


def _ready_rel_path(job: Optional[MediaJob]) -> str:
    """产物真的可用时的 ``rel_path``，否则空串。

    认「succeeded 且有 rel_path」而不是只认状态：转存是作业的最后一步，一条报了成功
    却没落下文件的行喂给上游只会换来一次「参考图路径不合法」。
    """
    if job is None or job.status != JOB_SUCCEEDED or not job.rel_path:
        return ""
    return str(job.rel_path)


# 一条作业带得走的参考图总数上限：方舟的 reference_image 到 4 张左右开始互相干扰，
# 与镜头素材 material_ids 的上限（schema 上的 max_length=4）同口径。项目角色组的
# 形象图与镜头自己挑的素材合并后共用这份预算，角色图在前——人脸/穿搭一致性优先。
MAX_REFERENCE_IMAGES = 4


def _merge_reference_images(*groups: Sequence[str]) -> List[str]:
    """按入参顺序合并几组参考图引用：保序去重，截断到参考图预算。

    引用有两种形状——本站磁盘上的 ``rel_path`` 与方舟素材库的 ``asset://<id>``——它们
    在这一层都只是字符串，去重与预算同一把尺子；分别的只有最后拼请求体时读不读盘。

    截断而不是报错：素材是用户逐镜挑的、角色是项目级选的，两边都合法，只是合计
    超了预算。静默丢图会让人以为素材没生效，所以截断要打日志、界面也要写明预算。
    """
    merged: List[str] = []
    for group in groups:
        for path in group:
            if path and path not in merged:
                merged.append(path)
    if len(merged) > MAX_REFERENCE_IMAGES:
        logger.info(
            "reference images truncated to %s: had %s", MAX_REFERENCE_IMAGES, len(merged)
        )
        return merged[:MAX_REFERENCE_IMAGES]
    return merged


def _video_reference_entry(ref: str) -> Dict[str, str]:
    """一条参考图引用 → 作业请求体里的那个条目。

    素材库引用不能落成 ``rel_path``：作业层会照着它去读盘，读不到就判「参考图路径
    不合法」，而这张图本来就在方舟那边。两个键互斥，谁有值走谁。
    """
    if ark.is_asset_uri(ref):
        return {"role": ROLE_REFERENCE_IMAGE, "asset_id": ref[len(ark.ASSET_URI_PREFIX) :]}
    return {"role": ROLE_REFERENCE_IMAGE, "rel_path": ref}


def _style_note(style: Dict[str, Any]) -> str:
    parts = [
        f"{label}：{value}"
        for label, value in (
            ("画面风格", (style or {}).get("visual_style")),
            ("人物设定", (style or {}).get("persona")),
            ("色调", (style or {}).get("palette")),
        )
        if str(value or "").strip()
    ]
    return f"全片风格（每一镜的提示词都要贴住它）：{'；'.join(parts)}\n\n" if parts else ""


def _hotspot_analysis_current(project: VideoProject) -> bool:
    return project.creation_mode == "hotspot_follow" and bool(
        str(project.template_analysis or "").strip()
    ) and int(
        (project.params or {}).get("hotspot_analysis_version") or 0
    ) == ANALYSIS_VERSION


def _project_long_take(project: VideoProject) -> bool:
    """项目是否按长段多镜组织：通用 ``long_take`` 与热点遗留的 ``hotspot_long_take``
    任一为真即可。长段的时长上限、清洗口径与提示词段落都只认这一个判断。"""
    params = project.params or {}
    return bool(params.get("long_take")) or bool(params.get("hotspot_long_take"))


# 长段模式给分镜师的专项指令：普通项目与热点项目共用同一段，热点只在前面另附
# 抽帧分析与原创边界。改时间轴口径时两处一起生效，别再各写一份。
_LONG_TAKE_NOTE = (
    "长段多镜模式（覆盖通用逐镜规则）：shots 数组是生成任务列表，不是剪辑镜头列表。"
    "成片不超过30秒时只输出1条shot；31-60秒最多输出2条、时长均衡，绝不能拆成十几个任务。"
    "每条shot的duration_s允许4-30秒，保持你设定的时间，不要按短对白压缩。"
    "在该shot的video_prompt内用0-...秒时间轴写3-6个内部镜头，写清每次切镜、连续主体动作、"
    "明确可见的镜头位移和每段台词；动作贯穿全段，除结尾0.3秒外禁止静止、定格或照片式画面。"
    "image_prompt仍填写整段起始画面，供后备首帧使用。\n\n"
)


def _long_take_note(project: VideoProject) -> str:
    return _LONG_TAKE_NOTE if _project_long_take(project) else ""


# 联网资料的包装段：告诉策划师这些文字的身份（事实参考而非台词素材），
# 避免把搜索词、结果编号、网址直接写进对白与画面提示词。
def _research_note(text: str) -> str:
    return (
        "联网资料（来自搜索类 MCP 的实时结果，作为策划的事实参考：资料里没有的"
        "信息不要编造；不要把搜索词、结果编号、网址写进台词、narration 或画面"
        "提示词；选题需要时用不点名的通用表达）：\n"
        f"{text}\n\n"
    )


def _hotspot_note(project: VideoProject) -> str:
    if not _hotspot_analysis_current(project):
        return ""
    analysis = str(project.template_analysis or "").strip()
    return (
        "热点跟拍模式：以下结论来自热点视频的本地抽帧视觉理解，不是原视频引用。"
        "只借鉴题材机制、冲突、节奏与镜头组织，按本项目角色和用户要求重新创作。"
        "不得识别或复刻真实人物、具体作品角色、品牌、原台词、音乐、字幕和标志性画面；"
        "不要把源视频写进任何镜头素材引用，也不要承诺逐镜或逐帧还原。\n\n"
        f"热点结构分析（仅作为原创策划参考）：\n{analysis}\n\n"
    )


def _script_inputs(
    project: VideoProject, brief_note: str = "", characters_note: str = ""
) -> Dict[str, str]:
    """把一行项目整理成那条流程声明的输入变量。

    「有风格才附风格」这类条件拼装留在代码里，模板只做替换（与幻灯片同一约定）；
    目标时长并进平台那一段，因为它们合起来就是「这条片子要发在哪、多长」。

    ``brief_note`` 只在创作卡被人改过时才有内容：把命题带进这一轮，才让「先改
    钩子再重新生成」真的按人定下来的方向切镜，而不是被模型再随机定一遍。
    ``characters_note`` 是项目角色组的档案段落，没选角色时是空串，模板整段不渲染。

    键名必须与流程声明的一字不差：多一个少一个都在 ``create_run`` 那里当场报错，
    这是有意的——拼错的变量名静默消失，喂给模型的就是一段缺料的分镜。
    """
    brief = project.brief or {}
    target = brief.get("duration_s") if isinstance(brief.get("duration_s"), int) else None
    duration_note = f"\n成片目标时长：{target} 秒" if target else ""
    if brief.get("mode") == "drama":
        story = brief.get("story") or {}
        brief_note = (
            "剧情模式（必须围绕人物目标、冲突、转折与结果推进，不要写单人独白）：\n"
            f"剧情种子：{json.dumps(story, ensure_ascii=False, sort_keys=True)}\n\n"
            f"{brief_note}"
        )
    return {
        "idea": project.idea or "",
        "platform_note": f"发布平台：{PLATFORM_LABELS.get(project.platform, project.platform)}"
        f"{duration_note}\n\n",
        "style_note": _style_note(project.style or {}),
        "characters_note": characters_note,
        "requirement_note": (
            f"用户的补充要求：{project.requirement}\n\n" if project.requirement else ""
        ),
        "brief_note": brief_note,
        # 热点跟拍只注入抽帧结构分析；直接模板重制不进入这条脚本工作流。
        "template_note": _hotspot_note(project),
        # 长段模式的专项指令：普通项目与热点项目共用，空串时模板整段不渲染。
        "long_take_note": _long_take_note(project),
        # 联网资料在 run_script 预处理后回写进 run.inputs，建运行时还没搜，给空串。
        "research_note": "",
        "max_shots": str(settings.VIDEO_MAX_SHOTS),
    }


# 创作卡里由人决定的字段。与上一轮策划产物不同，就说明这张卡是用户拍板的，
# 重新生成时必须作为前提带进去；duration_s 除外——它另走一条独立参数。
_BRIEF_FIELD_LABELS = {
    "mode": "内容模式",
    "story": "剧情设定",
    "hook_type": "钩子类型",
    "hook": "开头钩子",
    "audience": "受众",
    "goal": "目标",
    "structure": "段落顺序",
    "risk_notes": "风险提示",
}


def _brief_value(value: Any) -> Any:
    """比对用的归一：空串与缺省视为同一值，段落列表按去空格后的元组比。"""
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value or "").strip()


class VideoService:
    """针对单个用户的短视频项目做存取、脚本触发与首帧入队。"""

    def __init__(self, db: Session, owner_id: int) -> None:
        self._db = db
        self._owner_id = owner_id

    @property
    def owner_id(self) -> int:
        return self._owner_id

    def _scope(self, stmt: Select) -> Select:
        return stmt.where(VideoProject.owner_id == self._owner_id)

    def _materials(self) -> MaterialService:
        """素材库那层的入口：引用的校验、渲染时读哪条素材的什么类型，都在它那里。

        不复用同一个实例是故意的——``MaterialService`` 只是 ``(db, owner)`` 的一对绑定，
        构造没有成本，而共享实例会让「谁改了这批 session」变得说不清。
        """
        return MaterialService(self._db, self._owner_id)

    def _characters(self) -> CharacterService:
        """人物库那层的入口：角色组的校验、档案段落与形象图路径都从它取。"""
        return CharacterService(self._db, self._owner_id)

    def _normalize_character_ids(self, raw: Any) -> List[str]:
        """项目角色组的写入侧归一：去重保序，只留本账号仍存在的 id，截到配置上限。

        与 ``save_shots`` 校验素材引用同一口径：别人的 id、已删除的 id、模型编出来的
        id 一律丢掉，留着它要到渲染那一刻才以「参考图路径不合法」炸出来。
        """
        ids: List[str] = []
        for item in raw or []:
            text = str(item)
            if text and text not in ids:
                ids.append(text)
        if not ids:
            return []
        known = self._characters().characters_for(ids)
        return [item for item in ids if item in known][: settings.CHARACTER_MAX_PER_PROJECT]

    def _characters_note(self, project: VideoProject) -> str:
        """把项目角色组渲染成给策划师/分镜师的角色段落；一个可用角色都没有就空串。

        档案字段空着的整行不渲染；形象图不进这段（图走渲染时的参考图注入），这里
        只负责让模型知道「是谁、穿什么、长什么样」。角色组存在时追加对白写法约定：
        片子按角色对话推进，台词带「角色名：」前缀，配音侧据此给每个角色换专属音色。
        """
        ids = [str(item) for item in (project.character_ids or [])]
        if not ids:
            return ""
        cast = self._characters().characters_for(ids)
        lines = [
            "本片角色（人物设定必须沿用，不得新造主角；相关镜头的画面提示词要写出"
            "角色名与衣着/外形特色，保证跨镜头是同一个人）："
        ]
        index = 0
        voiced = 0
        for ref in ids:
            row = cast.get(ref)
            if row is None:
                continue
            index += 1
            lines.append(f"{index}. {row.name}")
            if row.persona:
                lines.append(f"   人设：{row.persona}")
            if row.outfit:
                lines.append(f"   衣着：{row.outfit}")
            if row.features:
                lines.append(f"   外形特色：{row.features}")
            if row.voice_id:
                voiced += 1
        if index == 0:
            return ""
        names = "、".join(cast[ref].name for ref in ids if ref in cast)
        lines.extend(
            [
                "对白规则（这条片子用角色对话推进，不要写一个声音念到底的统一旁白）：",
                f"1. 角色开口的台词，dialogue 每行以「角色名：」开头，角色名必须与上面"
                f"的名字逐字一致（{names}）；同一镜里多人对话就每行一轮，不要塞进同一行。",
                "2. 不带前缀的 dialogue 行按旁白处理，只在转场、空镜或必要的串场时少量使用，"
                "没有真人说话的镜头 dialogue 照旧留空字符串。",
                "3. 角色说话的镜头，video_prompt 要写出该角色正在说话（开口、表情与手势），"
                "不要写嘴唇闭合；dialogue 留空的镜头仍按老规则写明人物不说话、双唇闭合。",
            ]
        )
        if voiced:
            lines.append(
                f"4. 已有 {voiced} 个角色配置了专属音色，对话感可以更足：多用短句交锋，"
                "避免大段单人独白；同一个角色的说话方式要贴住他的人设。"
            )
        # 与 _cast_fully_assetized 同口径内联判定（cast 已在手，不再多查一次库）：
        # 只有整组都能走素材引用时才告诉模型标 reference，缺一个就让它守首帧档。
        if len(cast) == len(ids) and all(
            str(row.asset_id or "").strip() for row in cast.values()
        ):
            lines.append(
                "生成方式约定：本片角色均已配置方舟虚拟人像素材（视频模型可直接引用、"
                "无需出首帧），角色出场的镜头 gen_mode 一律填 reference；没有角色出场的"
                "纯空镜/字卡镜头按第 8 条规则自行选择。"
            )
            lines.append(
                "人物一致性硬约束：参考图/人像素材是脸型、五官、发型和配饰基准，上方档案是"
                "外形与衣着的唯一文字基准，不得再编一套冲突的短袖、包或配饰。眼镜、帽子、"
                "首饰等必须在每个出场段原样保留：参考图有眼镜就明确写‘全程佩戴，不得摘下"
                "或消失’，没有就写‘全程不戴眼镜’；服装和包全程不得更换。"
            )
        return "\n".join(lines) + "\n\n"

    def _cast_voice_map(self, project: VideoProject) -> Dict[str, str]:
        """项目角色组的 ``{角色名: 音色 ID}``；没配音色的角色值为空串，仍占映射键。

        快照靠键是否存在判断「这是不是本项目角色」，音色空串留给 runner 退项目默认；
        重名角色按角色组顺序先到先得（界面建档时已对重名二次确认）。
        """
        ids = [str(item) for item in (project.character_ids or [])]
        if not ids:
            return {}
        cast = self._characters().characters_for(ids)
        voices: Dict[str, str] = {}
        for ref in ids:
            row = cast.get(ref)
            if row is not None and row.name not in voices:
                voices[row.name] = (row.voice_id or "").strip()
        return voices

    def _character_portraits(self, project: VideoProject) -> List[str]:
        """项目角色组里仍存在的形象图 rel_path，按角色组顺序；缺失 id 自然跳过。

        首帧作业只认这一份：图生图收真人参考图没问题，把素材 id 换进去反而会让首帧
        画不出这张脸。
        """
        ids = [str(item) for item in (project.character_ids or [])]
        if not ids:
            return []
        cast = self._characters().characters_for(ids)
        return [cast[ref].rel_path for ref in ids if ref in cast and cast[ref].rel_path]

    def _character_references(self, project: VideoProject) -> List[str]:
        """片段作业的角色参考：配了虚拟人像素材的角色出 ``asset://<id>``，其余出形象图。

        Seedance 拒收含真人面孔的输入图片（``InputImageSensitiveContentDetected``），
        过审的素材库人像那条路是唯一入口；两类引用在这一层都是「一张参考图」，合并、
        去重与预算都按同一串处理，不需要分支。
        """
        ids = [str(item) for item in (project.character_ids or [])]
        if not ids:
            return []
        cast = self._characters().characters_for(ids)
        refs: List[str] = []
        for ref in ids:
            row = cast.get(ref)
            if row is None:
                continue
            refs.append(ark.asset_uri(row.asset_id) if row.asset_id else str(row.rel_path or ""))
        return [item for item in refs if item]

    def _cast_fully_assetized(self, project: VideoProject) -> bool:
        """角色组非空、没有缺失角色、且每个角色都配了方舟人像素材 ID。

        与 :meth:`_default_gen_mode`、角色段落里的档位指引同一份判定，三处口径
        必须一致：任何一个角色没配上素材，参考图档就有镜头要回退发本地真人图，
        不能宣称「整组都能走素材」。
        """
        ids = [str(item) for item in (project.character_ids or [])]
        if not ids:
            return False
        cast = self._characters().characters_for(ids)
        if len(cast) != len(ids):
            return False
        return all(str(row.asset_id or "").strip() for row in cast.values())

    def _default_gen_mode(self, project: VideoProject) -> str:
        """新镜头没显式带生成方式时的项目级默认。

        角色组全员配了人像素材时默认参考图档：这条链路只发 ``asset://`` 引用、
        不发本地真人形象图，绕开 Seedance 的真人脸审核。其余情况（没选角色、
        角色被删、任一角色没配素材）一律回首帧档——参考图档没有可用参考图会在
        渲染时整批被拒，默认值必须保证新镜头落下来就能渲。
        """
        return MODE_REFERENCE if self._cast_fully_assetized(project) else MODE_FIRST_FRAME

    def _shot_duration_limit(self, project: VideoProject) -> int:
        return 30 if _project_long_take(project) else SHOT_MAX_S

    # -- 模型门槛 -------------------------------------------------------------

    def require_chat_config(self) -> ModelConfig:
        """脚本阶段的门槛：得先有一份验证过的默认对话模型（与简历、幻灯片同一约定）。"""
        return require_chat_model(self._db, self._owner_id)

    def require_vision_chat_config(self) -> ModelConfig:
        config = self.require_chat_config()
        if not config.supports_vision:
            raise ValueError(
                f"对话模型「{config.title}」未开启图片理解，无法拆解热点视频；"
                "请到「系统设置 → 模型管理」勾选「图片理解」"
            )
        return config

    def require_image_config(self) -> ModelConfig:
        """渲染阶段的门槛：媒体配置要求**已经通过探测**，理由见 :func:`resolve_media_config`。"""
        return media_jobs.resolve_media_config(self._db, self._owner_id, KIND_IMAGE)

    def require_video_config(self) -> ModelConfig:
        """片段渲染的门槛：用途 ``video`` 的那一条，同样要求已通过探测。"""
        return media_jobs.resolve_media_config(self._db, self._owner_id, KIND_VIDEO)

    def require_face_swap_config(self) -> ModelConfig:
        config = default_model_config(self._db, self._owner_id, ModelPurpose.FACE_SWAP)
        if config is None:
            raise ValueError("尚未配置换脸服务：请到「模型与集成」新增用途为「换脸」的配置")
        if not config.last_test_ok:
            raise ValueError("换脸服务还没通过连通性测试，请先在设置页测试成功")
        return config

    def _template_asset(self, material_id: Optional[int]) -> MaterialAsset:
        if not material_id:
            raise ValueError("请选择一条模板视频")
        try:
            asset = self._materials().get_asset(material_id)
        except LookupError as exc:
            raise ValueError("模板视频不存在或已被删除，请重新选择") from exc
        if asset.kind != "video":
            raise ValueError("模板必须是视频素材")
        if not asset.rel_path or not (settings.upload_media_path / asset.rel_path).is_file():
            raise ValueError("模板视频文件已丢失，请重新上传")
        return asset

    @staticmethod
    def _template_segment_limit(config: ModelConfig) -> int:
        # 2.5 文档写 30 秒，上游实际错误边界曾出现 30.2；按整数上限留余量。
        return 30 if _is_seedance_25(config.model_name) else SHOT_MAX_S

    def _template_reference_paths(
        self,
        project: VideoProject,
        rows: Sequence[VideoShot],
        picked: Sequence[VideoShot],
        template: MaterialAsset,
        config: ModelConfig,
    ) -> Dict[int, str]:
        """按创建时规划的时间段切出无声参考片段，并缓存项目级派生文件。"""
        limit = self._template_segment_limit(config)
        source = settings.upload_media_path / str(template.rel_path)
        duration = probe_video_duration(source)
        if len(rows) == 1 and duration > limit:
            raise ValueError(
                f"模板实际约 {duration} 秒，超过当前单段 {limit} 秒参考视频上限；"
                "请用当前版本重新创建项目以自动分段，本次未提交计费任务"
            )

        if any(row.duration_s > limit for row in rows):
            raise ValueError(
                f"当前视频型号每段最多参考 {limit} 秒，现有分段不再适用；"
                "请切回原型号或重新创建项目"
            )
        params = dict(project.params or {})
        cached = dict(params.get("template_segments") or {})
        changed = False
        if not params.get("template_segments_no_audio"):
            # 旧缓存保留了原片音轨。清掉整份索引再按需重切，不能只重渲一镜就把其余
            # 未处理的旧片段也标成无声。旧文件留作历史作业凭证，随项目删除一起清理。
            changed = bool(cached)
            cached = {}
        for row in picked:
            key = str(row.sort_order)
            rel_path = str(cached.get(key) or "")
            belongs = rel_path.startswith(f"videos/{project.id}/")
            if belongs and store.is_safe_rel_path(rel_path) and (
                settings.upload_media_path / rel_path
            ).is_file():
                continue
            rel_path = cut_template_segment(
                project.id,
                source,
                start_s=int(row.start_s),
                duration_s=int(row.duration_s),
            )
            cached[key] = rel_path
            changed = True
        if changed:
            params["template_segments"] = cached
            params["template_segments_no_audio"] = True
            project.params = params
            self._db.commit()
        return {
            row.id: str(cached.get(str(row.sort_order)) or template.rel_path)
            for row in picked
        }

    def _public_media_url(self, rel_path: str) -> str:
        base = (settings.PUBLIC_MEDIA_BASE_URL or "").strip().rstrip("/")
        if not base:
            raise ValueError(
                "模板重制、原片换脸与「参考上一版」都需要公网地址："
                "请先配置 PUBLIC_MEDIA_BASE_URL（本站对外 origin）"
            )
        url = store.resolve_url(rel_path)
        if not url:
            raise ValueError("媒体路径不合法，无法生成公网地址")
        return f"{base}/{url.lstrip('/')}"

    # -- 项目 -----------------------------------------------------------------

    # 列表排序白名单：键 → ORM 排序表达式，非法值一律回落默认，不拼字符串进 SQL。
    _LIST_ORDERS = {
        "updated_desc": lambda: (VideoProject.updated_at.desc(), VideoProject.id.desc()),
        "updated_asc": lambda: (VideoProject.updated_at.asc(), VideoProject.id.asc()),
        "created_desc": lambda: (VideoProject.id.desc(),),
        "created_asc": lambda: (VideoProject.id.asc(),),
    }

    def list_projects(
        self, keyword: Optional[str] = None, order: str = "updated_desc"
    ) -> List[VideoProject]:
        """账号下的项目列表，可选标题模糊搜与白名单排序。

        默认按最近更新倒序：列表是工作台入口，刚渲过/改过的项目该排在最前。
        ``%``/``_`` 按普通字符转义，搜索词只进参数位、不碰 SQL 拼接。
        """
        stmt = self._scope(select(VideoProject))
        term = (keyword or "").strip().translate(_LIKE_ESCAPE)
        if term:
            stmt = stmt.where(VideoProject.title.ilike(f"%{term}%", escape="/"))
        order_expr = self._LIST_ORDERS.get(order, self._LIST_ORDERS["updated_desc"])()
        stmt = stmt.order_by(*order_expr)
        return list(self._db.scalars(stmt).all())

    def get_project(self, project_id: int) -> VideoProject:
        project = self._db.scalar(
            self._scope(select(VideoProject).where(VideoProject.id == project_id))
        )
        if project is None:
            raise LookupError("短视频项目不存在")
        return project

    def shots_of(self, project_id: int) -> List[VideoShot]:
        return list(
            self._db.scalars(
                select(VideoShot)
                .where(VideoShot.owner_id == self._owner_id, VideoShot.project_id == project_id)
                .order_by(VideoShot.sort_order, VideoShot.id)
            ).all()
        )

    def create_project(
        self,
        *,
        title: Optional[str],
        platform: str,
        idea: str,
        duration_s: Optional[int],
        requirement: Optional[str],
        style: Optional[Dict[str, Any]],
        params: Optional[Dict[str, Any]],
        character_ids: Optional[List[str]] = None,
        mode: str = "standard",
        story: Optional[Dict[str, Any]] = None,
        creation_mode: str = "idea",
        template_material_id: Optional[int] = None,
        face_swap: Optional[Dict[str, Any]] = None,
        start_run: bool = True,
    ) -> VideoProject:
        """落项目行；换脸项目同时建立原片单镜并自动提交 3 秒试换。"""
        if creation_mode not in ("idea", "hotspot_follow", "template_remake", "face_swap"):
            raise ValueError("未知的短视频创建模式")
        clean_idea = (idea or "").strip()
        clean_requirement = (requirement or "").strip()
        if creation_mode == "idea" and not clean_idea:
            raise ValueError("请先写下这条短视频的想法")
        if creation_mode == "template_remake" and not clean_requirement:
            raise ValueError("请写清模板里要保留什么、改变什么")

        template: Optional[MaterialAsset] = None
        normalized_cast = self._normalize_character_ids(character_ids)
        face_options: Optional[VideoFaceSwapOptions] = None
        source_duration = 0
        template_plan: List[Dict[str, int]] = []
        if creation_mode in ("hotspot_follow", "template_remake", "face_swap"):
            template = self._template_asset(template_material_id)
        if creation_mode == "hotspot_follow":
            if not normalized_cast:
                raise ValueError("热点跟拍至少选择一个原创出场人物")
            if start_run:
                self.require_vision_chat_config()
            source_duration = probe_video_duration(
                settings.upload_media_path / str(template.rel_path)
            )
            if source_duration < 1:
                raise ValueError("无法读取热点视频时长，请重新上传完整素材")
            # 热点原片只抽帧分析，不受直接重制的参考视频时长限制；源片很短就扩写，
            # 很长就提炼。这里只约束最终原创分镜的目标时长（VideoBrief 为 5-60 秒）。
            source_duration = max(5, min(source_duration, 60))
            clean_idea = clean_idea or (
                "参考热点视频的题材机制、冲突与节奏，用所选人物创作一条原创短片；"
                "源视频文件名只用于标识，不代表剧情主题"
            )
        if creation_mode == "template_remake":
            if not normalized_cast:
                raise ValueError("请选择要出镜或换入的目标人物")
            clean_idea = clean_idea or f"参考「{template.name}」直接重制短视频"
            video_config = (
                self.require_video_config()
                if start_run
                else default_model_config(self._db, self._owner_id, ModelPurpose.VIDEO)
            )
            source_duration = probe_video_duration(
                settings.upload_media_path / str(template.rel_path)
            )
            segment_limit = (
                self._template_segment_limit(video_config)
                if video_config is not None
                else SHOT_MAX_S
            )
            template_plan = plan_template_segments(source_duration, segment_limit)
            source_duration = sum(item["duration_s"] for item in template_plan)
            if start_run:
                self._public_media_url(str(template.rel_path))
        if creation_mode == "face_swap":
            self.require_face_swap_config()
            self._public_media_url(str(template.rel_path))
            face_options = VideoFaceSwapOptions(**(face_swap or {}))
            if not face_options.consent_confirmed:
                raise ValueError("请确认已获得目标人物本人授权，并拥有模板视频的使用权")
            normalized_cast = self._normalize_character_ids([face_options.character_id])
            target = self._characters().characters_for(normalized_cast).get(face_options.character_id)
            if target is None or target.deleted_at is not None:
                raise ValueError("目标人物不存在或已被删除，请重新选择")
            if not target.rel_path or not (settings.upload_media_path / target.rel_path).is_file():
                raise ValueError("目标人物的形象图已丢失，请先重新上传")
            self._public_media_url(str(target.rel_path))
            source_duration = probe_video_duration(settings.upload_media_path / str(template.rel_path))
            if source_duration > 60:
                raise ValueError("首期原片换脸最长支持 60 秒，请先截短模板视频")
            clean_idea = f"原片换脸：{template.name} → {target.name}"

        brief = (
            VideoBrief(
                mode="drama"
                if creation_mode in ("idea", "hotspot_follow") and mode == "drama"
                else "standard",
                story=story
                if creation_mode in ("idea", "hotspot_follow") and mode == "drama"
                else None,
                duration_s=duration_s or (source_duration if source_duration else 15),
            ).model_dump()
            if mode == "drama" or duration_s or source_duration
            else {}
        )
        brief = normalize_brief(brief, normalized_cast)
        project_params = VideoParams(**(params or {})).model_dump()
        if creation_mode == "hotspot_follow":
            raw_params = params or {}
            project_params["hotspot_long_take"] = bool(
                raw_params.get("hotspot_long_take", True)
            )
            project_params["generate_audio"] = bool(raw_params.get("generate_audio", True))
            project_params["tts_enabled"] = False
            project_params["chain_clips"] = False
        if creation_mode in ("template_remake", "face_swap"):
            project_params.update(tts_enabled=False, chain_clips=False)
        if creation_mode == "face_swap":
            project_params["generate_audio"] = False
        if start_run and project_params.get("web_research"):
            # 创建即跑时提前验证搜索源：别等后台任务起来才发现没有可用 MCP，
            # 给用户留下一个必失败的运行。运行时 research_topic 内还有一道兜底。
            if discover_search_tool(self._db, self._owner_id) is None:
                raise ValueError(
                    "「联网查资料」需要一个已测通的搜索类 MCP 服务：请到"
                    "「模型与集成 → MCP 服务」添加并测试连通，或取消该开关"
                )

        project = VideoProject(
            owner_id=self._owner_id,
            title=(title or "").strip()[:128]
            or ("热点跟拍｜原创短片" if creation_mode == "hotspot_follow" else clean_idea[:24]),
            platform=platform,
            creation_mode=creation_mode,
            template_material_id=template.id if template else None,
            face_swap=face_options.model_dump() | {"source_duration_s": source_duration}
            if face_options
            else None,
            idea=clean_idea,
            requirement=clean_requirement[:512] or None,
            brief=brief,
            script="",
            style=VideoStyle(**(style or {})).model_dump() if style else {},
            params=project_params,
            publish={},
            character_ids=normalized_cast,
        )
        try:
            self._db.add(project)
            self._db.flush()
            shot_ids: List[int] = []
            if creation_mode in ("template_remake", "face_swap"):
                is_template = creation_mode == "template_remake"
                plan = template_plan if is_template else [{"start_s": 0, "duration_s": source_duration}]
                for index, segment in enumerate(plan, start=1):
                    shot = VideoShot(
                        project_id=project.id,
                        owner_id=self._owner_id,
                        sort_order=index if is_template else 0,
                        start_s=segment["start_s"],
                        duration_s=segment["duration_s"],
                        scene=(
                            f"模板直接重制 {index}/{len(plan)}"
                            if is_template and len(plan) > 1
                            else ("模板直接重制" if is_template else "原片换脸")
                        ),
                        scene_key="",
                        camera="参考模板对应时间段" if is_template else "保持原片镜头",
                        action=clean_requirement if is_template else "保持原片动作，仅替换目标人脸",
                        dialogue="",
                        on_screen_text="",
                        image_prompt="",
                        video_prompt=(
                            clean_requirement if is_template else "保持原片动作与镜头，仅替换目标人脸"
                        ),
                        gen_mode=MODE_REFERENCE,
                        material_ids=[] if is_template else [str(template.id)],
                    )
                    self._db.add(shot)
                    self._db.flush()
                    shot_ids.append(shot.id)
            project_id = project.id
            self._db.commit()
            self._db.refresh(project)
        except Exception:
            self._db.rollback()
            raise
        if creation_mode == "face_swap" or (creation_mode == "template_remake" and start_run):
            try:
                if creation_mode == "face_swap":
                    self.render_face_swap(project_id, preview=True)
                else:
                    self.render_clips(project_id, [])
            except Exception:
                # 创建即渲染是一个整体：入队失败不能留下看似可运行、实际缺配置的半项目。
                self._db.rollback()
                self._db.execute(
                    delete(MediaJob).where(
                        MediaJob.owner_id == self._owner_id,
                        MediaJob.biz_type == BIZ_VIDEO_SHOT,
                        MediaJob.biz_id.in_([str(item) for item in shot_ids]),
                    )
                )
                self._db.execute(
                    delete(VideoShot).where(
                        VideoShot.project_id == project_id,
                        VideoShot.owner_id == self._owner_id,
                    )
                )
                self._db.execute(
                    delete(VideoProject).where(
                        VideoProject.id == project_id,
                        VideoProject.owner_id == self._owner_id,
                    )
                )
                self._db.commit()
                store.delete_project_dir(project_id)
                raise
        elif creation_mode in ("idea", "hotspot_follow") and start_run:
            self._start_script_run(project)
        logger.info(
            "video project created: id=%s owner=%s mode=%s title=%r characters=%s",
            project.id,
            self._owner_id,
            creation_mode,
            project.title,
            project.character_ids,
        )
        return project

    def update_project(self, project_id: int, **fields: Any) -> VideoProject:
        """工作台的保存：``None`` 保持原样，给了的按 DTO 形状规范化后落库。"""
        project = self.get_project(project_id)

        if fields.get("title") is not None:
            clean = str(fields["title"]).strip()
            if not clean:
                raise ValueError("项目标题不能为空")
            project.title = clean[:128]
        if fields.get("platform") is not None:
            project.platform = str(fields["platform"])
        if fields.get("idea") is not None:
            clean_idea = str(fields["idea"]).strip()
            if not clean_idea and project.creation_mode in ("idea", "hotspot_follow"):
                raise ValueError("想法不能为空")
            project.idea = clean_idea
        if fields.get("requirement") is not None:
            clean_requirement = str(fields["requirement"]).strip()[:512] or None
            if project.creation_mode == "template_remake" and not clean_requirement:
                raise ValueError("直接重制要求不能为空")
            if (
                project.creation_mode == "hotspot_follow"
                and clean_requirement != project.requirement
            ):
                # 新补充要求必须重新参与视觉分析，不能继续沿用上一条热点的解读。
                project.template_analysis = None
            project.requirement = clean_requirement
        if fields.get("brief") is not None:
            brief = VideoBrief(**fields["brief"]).model_dump()
            if brief.get("mode") == "drama" and isinstance(brief.get("story"), dict):
                # 镜 → 节拍只随镜头整批提交，避免项目先落、镜头失败后留下错配。
                current_story = (project.brief or {}).get("story") or {}
                brief["story"]["shot_beats"] = list(current_story.get("shot_beats") or [])
            project.brief = brief
        if fields.get("script") is not None:
            project.script = str(fields["script"])
        if fields.get("style") is not None:
            project.style = VideoStyle(**fields["style"]).model_dump()
        if fields.get("params") is not None:
            project.params = VideoParams(**fields["params"]).model_dump()
            if project.creation_mode in ("template_remake", "face_swap"):
                project.params.update(tts_enabled=False, chain_clips=False)
            if project.creation_mode == "face_swap":
                project.params["generate_audio"] = False
        if fields.get("publish") is not None:
            project.publish = VideoPublish(**fields["publish"]).model_dump()
        if fields.get("character_ids") is not None:
            if project.creation_mode == "face_swap":
                target_id = str((project.face_swap or {}).get("character_id") or "")
                if set(map(str, fields["character_ids"])) != {target_id}:
                    raise ValueError("原片换脸项目不能更换目标人物，请新建项目")
            # 空列表也是显式语义（清空角色组），所以认 None 而不是 falsy。
            normalized_ids = self._normalize_character_ids(fields["character_ids"])
            if project.creation_mode in ("hotspot_follow", "template_remake") and not normalized_ids:
                raise ValueError("热点跟拍与直接重制至少需要一个目标人物")
            project.character_ids = normalized_ids
        project.brief = normalize_brief(project.brief, project.character_ids)
        if project.creation_mode == "template_remake":
            project.brief["mode"] = "standard"
            project.brief["story"] = None

        self._db.commit()
        self._db.refresh(project)
        logger.info(
            "video project saved: id=%s owner=%s characters=%s",
            project_id,
            self._owner_id,
            project.character_ids,
        )
        return project

    def delete_project(self, project_id: int) -> int:
        """删项目与镜头，把项目 id 交回调用方去清整棵产物目录。

        两道闸门都是必须的：脚本在跑的时候删行，认领它的运行就指向一个不存在的
        对象；作业在跑的时候删，循环下一轮就为一个已经消失的镜头白烧一次额度。
        """
        project = self.get_project(project_id)
        if running_subjects(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, [project.id]):
            raise ValueError("脚本正在生成中，请稍后再删")

        # 作业按 (biz_type, biz_id) 寻址，biz_id 存的是字符串形态的业务 id；
        # 在这儿先把这个项目名下的 id 收齐再比，不去做「整型列 vs 字符串列」的隐式转换。
        biz_ids = [str(project.id)] + [str(row.id) for row in self.shots_of(project_id)]
        active = int(
            self._db.scalar(
                # 「还没结束」= 不是终态，含本地排队的 queued：那种作业一次上游都没发，
                # 删掉项目和镜头之后它照样会被循环捞起来渲染——为一个已经不存在的镜头
                # 烧掉一次额度，而且产物落进一棵已经没有主人的目录里。
                select(func.count(MediaJob.id)).where(
                    MediaJob.owner_id == self._owner_id,
                    MediaJob.biz_id.in_(biz_ids),
                    MediaJob.status.notin_(tuple(JOB_FINAL_STATES)),
                )
            )
            or 0
        )
        if active:
            raise ValueError(f"还有 {active} 个渲染没有结束，请先到工作台取消再删")

        # 合成是本机后台任务，跑到一半删项目会让 ffmpeg 往一棵已经没有主人的目录
        # 里写成片。终态作业不拦：产物本来就在项目目录里，跟着目录树一起清。
        publishing = int(
            self._db.scalar(
                select(func.count(PublishJob.id)).where(
                    PublishJob.owner_id == self._owner_id,
                    PublishJob.project_id == project_id,
                    PublishJob.status.in_(tuple(PUBLISH_ACTIVE_STATES)),
                )
            )
            or 0
        )
        if publishing:
            raise ValueError("成片还在合成中，等它结束再删项目")

        self._db.execute(
            delete(PublishJob).where(
                PublishJob.owner_id == self._owner_id,
                PublishJob.project_id == project_id,
            )
        )
        self._db.execute(
            delete(VideoShot).where(
                VideoShot.owner_id == self._owner_id, VideoShot.project_id == project_id
            )
        )
        self._db.delete(project)
        self._db.commit()
        logger.info(
            "video project deleted: id=%s owner=%s title=%r",
            project_id,
            self._owner_id,
            project.title,
        )
        return project_id

    # -- 脚本阶段 -------------------------------------------------------------

    def _reuse_previous_brief(self, project: VideoProject, run: WorkflowRun) -> int:
        """能复用上一次成功运行的创作卡时，把 brief 步预写成成功并返回续跑起点 1。

        判据是两次运行的**渲染输入快照完全相等**：``run.inputs`` 已含想法、平台、
        风格、角色档案、补充要求、用户确认卡、热点分析与长段开关等全部变量，任何
        一项变化都会让 dict 不等，自然回落完整两步。只认同项目上一次**成功**运行，
        失败/在途/被留存清理删掉的都不算。

        复用步不调模型：不写 prompt/trace/model_config，``elapsed_ms`` 固定 0，
        读侧按「成功且没有 prompt」把它标成 reused。返回 0 表示这次要从头跑。
        """
        # 要的是当前 run 之前最近一次**成功**运行（latest_run 只会返回最新一条，
        # 即当前新 run 自身）；查询口径与资料预填共用同一个 helper。
        previous = self._previous_succeeded_run(project, run)
        if previous is None or (previous.inputs or {}) != (run.inputs or {}):
            return 0
        workflow_service = WorkflowService(self._db, self._owner_id)
        prev_brief = next(
            (
                row
                for row in workflow_service.run_steps(previous.id)
                if row.key == STEP_BRIEF
            ),
            None,
        )
        if (
            prev_brief is None
            or prev_brief.status != STEP_SUCCEEDED
            or prev_brief.parsed is None
        ):
            return 0
        brief_row = next(
            (
                row
                for row in workflow_service.run_steps(run.id)
                if row.key == STEP_BRIEF
            ),
            None,
        )
        if brief_row is None or brief_row.status != STEP_PENDING:
            return 0
        now = db_now()
        brief_row.status = STEP_SUCCEEDED
        # deepcopy：两次运行不该在内存里共享同一个可变 JSON 对象。
        brief_row.parsed = copy.deepcopy(prev_brief.parsed)
        brief_row.output = prev_brief.output
        brief_row.error_msg = None
        brief_row.started_at = now
        brief_row.finished_at = now
        brief_row.elapsed_ms = 0
        self._db.commit()
        logger.info(
            "video brief reused: project=%s run=%s reused_from_run=%s",
            project.id,
            run.id,
            previous.id,
        )
        return 1

    def _start_script_run(self, project: VideoProject, brief_note: str = "") -> WorkflowRun:
        return start_builtin(
            self._db,
            self._owner_id,
            WORKFLOW_SCRIPT,
            # 角色段落在这里现拼：项目角色组可能在两次生成之间被改过，运行输入要
            # 快照当次的档案，而不是引用项目行上随时会变的 id 列表。
            _script_inputs(project, brief_note, self._characters_note(project)),
            subject=(SUBJECT_VIDEO_PROJECT, project.id),
            subject_label=project.title,
        )

    def start_script(
        self,
        project_id: int,
        *,
        requirement: Optional[str] = None,
        duration_s: Optional[int] = None,
    ) -> VideoProject:
        """重新发起一次脚本生成；给了 ``requirement`` 就顺手覆盖当时的补充要求。

        覆盖而不是追加：这条流程每次都是整包重跑，留下一个「上次要求还挂着」的
        状态会让用户看不出这次到底喂了什么。
        """
        project = self.get_project(project_id)
        if project.creation_mode in ("template_remake", "face_swap"):
            raise ValueError("直接重制与原片换脸不使用脚本；请在结果面板修改要求并重渲")
        if (
            project.creation_mode == "hotspot_follow"
            and project.template_analysis
            and not _hotspot_analysis_current(project)
        ):
            project.template_analysis = None
        if requirement is not None:
            clean_requirement = requirement.strip()[:512] or None
            if (
                project.creation_mode == "hotspot_follow"
                and clean_requirement != project.requirement
            ):
                project.template_analysis = None
            project.requirement = clean_requirement
        if project.creation_mode == "hotspot_follow" and not project.template_analysis:
            self.require_vision_chat_config()
        if running_subjects(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, [project.id]):
            raise ValueError("该项目正在生成脚本，请勿重复触发")
        if duration_s:
            merged = dict(project.brief or {})
            merged["duration_s"] = duration_s
            project.brief = merged
        self._db.commit()
        self._db.refresh(project)
        self._start_script_run(project, self._confirmed_brief_note(project))
        return project

    def _confirmed_brief_note(self, project: VideoProject) -> str:
        """用户改过的创作卡 → 一段给策划师的前提。

        与最近一次成功策划的产物逐字段比对：一致说明这张卡是模型给的，重跑时
        仍从零定；不一致才说明是人拍板的，必须带进这一轮。不这样区分，
        「改完钩子直接重新生成」会被模型再随机定一遍，看起来就像白改。
        """
        current = VideoBrief(**normalize_brief(project.brief, project.character_ids))
        run = latest_run(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, project.id)
        produced = self._brief_of_run(run.id, project.character_ids) if run else {}
        lines: List[str] = []
        for key, label in _BRIEF_FIELD_LABELS.items():
            value = getattr(current, key)
            if _brief_value(value) == _brief_value(produced.get(key)):
                continue
            if key == "structure":
                text = " → ".join(item.strip() for item in value if str(item).strip())
            elif key == "story":
                text = json.dumps(value, ensure_ascii=False, sort_keys=True) if value else ""
            else:
                text = str(value or "").strip()
            if text:
                lines.append(f"{label}：{text}")
        if not lines:
            return ""
        return (
            "用户已确认的创作卡（这一版沿用这些选择，可以补细节，但不要推翻）：\n"
            + "\n".join(lines)
            + "\n\n"
        )

    async def _prepare_hotspot_analysis(
        self, project: VideoProject, run: WorkflowRun
    ) -> WorkflowRun:
        """先缓存热点结构分析，再把它快照进本次脚本运行的输入。"""
        if not _hotspot_analysis_current(project):
            config = self.require_vision_chat_config()
            template = self._template_asset(project.template_material_id)
            project.template_analysis = await analyze_hotspot(
                config,
                settings.upload_media_path / str(template.rel_path),
                project.requirement or "",
            )
            params = dict(project.params or {})
            params["hotspot_analysis_version"] = ANALYSIS_VERSION
            project.params = params
            self._db.commit()
            self._db.refresh(project)
        inputs = dict(run.inputs or {})
        inputs["template_note"] = _hotspot_note(project)
        run.inputs = inputs
        self._db.commit()
        self._db.refresh(run)
        return run

    def _previous_succeeded_run(self, project: VideoProject, run: WorkflowRun) -> Optional[WorkflowRun]:
        """本项目在当前运行之前最近一次成功运行；没有则 None。"""
        return self._db.scalars(
            select(WorkflowRun)
            .where(
                WorkflowRun.owner_id == self._owner_id,
                WorkflowRun.subject_kind == SUBJECT_VIDEO_PROJECT,
                WorkflowRun.subject_ref == str(project.id),
                WorkflowRun.id != run.id,
                WorkflowRun.status == RUN_SUCCEEDED,
            )
            .order_by(WorkflowRun.id.desc())
            .limit(1)
        ).first()

    def _prefill_previous_research(
        self, project: VideoProject, run: WorkflowRun
    ) -> WorkflowRun:
        """把上次成功运行的联网资料预填进本次输入，给 brief 复用一个命中机会。

        不预填的话，新运行的 ``research_note`` 建运行时是空串，与旧运行（含资料
        文本）永远不相等，「什么都没改就重新生成」会被迫重新搜索并重跑策划步。
        预填后输入真没变时整条输入快照相等，brief 复用直接命中、搜索也省了。
        """
        previous = self._previous_succeeded_run(project, run)
        cached = ""
        if previous is not None:
            cached = str((previous.inputs or {}).get("research_note") or "")
        if not cached:
            return run
        inputs = dict(run.inputs or {})
        inputs["research_note"] = cached
        run.inputs = inputs
        self._db.commit()
        self._db.refresh(run)
        return run

    async def run_script(
        self, project_id: int, expected_mode: Optional[str] = None
    ) -> None:
        """后台任务体：跑发起时建好的那条运行，把两步产物落到项目与镜头行上。

        失败去处分两层：流程本身跑挂了原因已经在运行行上；镜头一行都没落下来这类
        **后处理**失败用 :func:`fail_run` 把已经成功的运行降级，否则界面上会出现
        一个「已完成」却没有分镜的项目。
        """
        started = time.monotonic()
        project = self.get_project(project_id)
        run = latest_run(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, project.id)
        if run is None:
            logger.error("video project has no run to execute: id=%s", project_id)
            return
        run_mode = expected_mode or str((project.brief or {}).get("mode") or "standard")
        logger.info(
            "video script generation started: id=%s run=%s owner=%s title=%r",
            project_id,
            run.id,
            self._owner_id,
            project.title,
        )
        if run.status == RUN_PENDING:
            # 热点抽帧发生在首个工作流步骤之前，也计入这次运行的真实开始时间。
            run.status = RUN_RUNNING
            run.started_at = db_now()
            self._db.commit()
        try:
            if project.creation_mode == "hotspot_follow":
                run = await self._prepare_hotspot_analysis(project, run)
            if bool((project.params or {}).get("web_research")):
                # 先预填旧资料，让「输入没变」的重新生成有机会命中 brief 复用；
                # 必须排在复用判定之前、热点分析之后（后者可能回写 run.inputs）。
                run = self._prefill_previous_research(project, run)
            # 输入与上次成功运行完全一致时复用创作卡：brief 步预写成功、只跑分镜步，
            # 省一次模型调用。必须排在热点分析与资料预填之后——它们都可能回写 inputs。
            start_group_index = self._reuse_previous_brief(project, run)
            if (
                start_group_index == 0
                and bool((project.params or {}).get("web_research"))
            ):
                # 复用未命中才真正联网：搜索词取想法原文，结果快照进本次运行输入，
                # 与热点分析同构，策划师只面对文本、不直接调工具。
                research = await research_topic(
                    self._db, self._owner_id, project.idea or ""
                )
                inputs = dict(run.inputs or {})
                inputs["research_note"] = _research_note(research)
                run.inputs = inputs
                self._db.commit()
                self._db.refresh(run)
            step = await finish_builtin_step(
                self._db,
                self._owner_id,
                run.id,
                step_key=STEP_SCRIPT,
                start_group_index=start_group_index,
            )
            script = step.parsed or {}
            long_take = _project_long_take(project)
            shots = shots_from_model(
                script.get("shots"),
                max_duration_s=self._shot_duration_limit(project),
                fit_dialogue=not long_take,
            )
            if not shots:
                raise ValueError("模型没有产出任何合法镜头，请重新生成或换个说法")

            self._db.refresh(project)
            current_mode = str((project.brief or {}).get("mode") or "standard")
            if current_mode != run_mode:
                raise ValueError("生成期间内容模式已切换，本轮结果未覆盖项目，请重新生成")

            brief = self._brief_after_run(project, run.id, len(shots))
            if run_mode != "drama":
                # 内容模式是用户在创建/工作台拍板的：单线表达项目里，策划师碰到带人物
                # 冲突的选题偶尔会自作主张输出 mode=drama 与 story。不在这里剥回去，
                # 单角色项目就会被剧情门槛整轮拒掉，用户看到与自己选择矛盾的报错。
                # 模型编的 story 同时丢弃——它引用的角色不在项目角色组里，留着也用不了。
                brief["mode"] = "standard"
                brief["story"] = None
            story_error = drama_story_error(brief, project.character_ids)
            if story_error:
                raise ValueError(story_error)
            project.brief = brief
            project.script = text_of(script.get("narration"), 20000)

            publish = dict(project.publish or {})
            title = text_of(script.get("title"), 128)
            publish["title_candidates"] = [title] if title else []
            publish["tags"] = [
                text_of(tag, 32) for tag in list(script.get("tags") or [])[:8] if tag
            ]
            publish["cover_prompt"] = text_of(script.get("cover_prompt"), 512)
            project.publish = publish

            # 镜头整包替换：脚本重跑出来的是另一套分镜，逐镜对齐既没有依据，
            # 也会让用户以为上一次的首帧还挂在新镜头上。
            self.save_shots(
                project_id,
                shots,
                shot_beats=[str(shot.get("beat_id") or "") for shot in shots]
                if brief.get("mode") == "drama"
                else None,
            )
            logger.info(
                "video script generation finished: id=%s shots=%s elapsed=%.1fs",
                project_id,
                len(shots),
                time.monotonic() - started,
            )
        except Exception as exc:  # noqa: BLE001 - 失败写在运行上，不留到这里抛出
            logger.warning(
                "video script generation failed: id=%s elapsed=%.1fs error=%s",
                project_id,
                time.monotonic() - started,
                exc,
                exc_info=True,
            )
            fail_run(self._db, self._owner_id, run.id, model_error_text(exc))

    def _brief_of_run(
        self, run_id: int, character_ids: Optional[Sequence[str]] = None
    ) -> Dict[str, Any]:
        """读策划那一步的产物。

        只取这一层认识的那几个键（``VideoBrief`` 的字段）：模型多写的东西不进库，
        否则下一次保存时它会以「用户改过的字段」的身份回来。
        """
        row = next(
            (
                item
                for item in WorkflowService(self._db, self._owner_id).run_steps(run_id)
                if item.key == STEP_BRIEF and item.status == STEP_SUCCEEDED
            ),
            None,
        )
        if row is None or not isinstance(row.parsed, dict):
            return {}
        raw = {
            key: value
            for key, value in row.parsed.items()
            if key in VideoBrief.model_fields
        }
        return VideoBrief(**normalize_brief(raw, character_ids)).model_dump()

    def _brief_after_run(
        self, project: VideoProject, run_id: int, shot_count: int
    ) -> Dict[str, Any]:
        merged = dict(project.brief or {})
        produced = self._brief_of_run(run_id, project.character_ids)
        if merged.get("mode") == "drama":
            produced["mode"] = "drama"
            if not produced.get("story"):
                produced["story"] = merged.get("story")
        merged.update(produced)
        return normalize_brief(merged, project.character_ids, shot_count)

    # -- 镜头 -----------------------------------------------------------------

    def save_shots(
        self,
        project_id: int,
        shots: List[Dict[str, Any]],
        shot_beats: Optional[List[str]] = None,
    ) -> VideoProject:
        """整批保存镜头：``id`` 命中就改，没有就建，不在列表里的删。

        ``sort_order`` 与 ``start_s`` 都由这里的数组顺序重算——时间轴上的位置是
        排队的结果，不是一个可以被前端独立维护的事实，两处各写一遍迟早对不上。
        """
        project = self.get_project(project_id)
        if project.creation_mode in ("template_remake", "face_swap"):
            raise ValueError("直接重制与原片换脸都保留固定时间段，不能编辑分镜")
        if len(shots) > settings.VIDEO_MAX_SHOTS:
            raise ValueError(f"一个项目最多 {settings.VIDEO_MAX_SHOTS} 个镜头")
        if shot_beats is None and any("beat_id" in item for item in shots):
            shot_beats = [str(item.get("beat_id") or "") for item in shots]
        if shot_beats is not None and len(shot_beats) != len(shots):
            raise ValueError("节拍映射数量必须与镜头数量一致")

        # 素材引用先在写入侧对一遍库：别人的 id、已经删掉的 id、模型编出来的 id 一律
        # 丢掉。留着它，报错要等到渲染那一刻才在「素材路径不合法」这种地方炸出来。
        known_ids = set(
            self._materials().materials_for(
                [
                    str(ref)
                    for item in shots
                    for ref in (item.get("material_ids") or [])
                ]
            )
        )
        existing = {row.id: row for row in self.shots_of(project_id)}
        wanted: List[VideoShot] = []

        for item in shots:
            shot_id = item.get("id")
            row = existing.get(int(shot_id)) if shot_id else None
            if shot_id and row is None:
                raise ValueError(f"镜头 {shot_id} 不属于这个项目")
            if row is None:
                row = VideoShot(project_id=project.id, owner_id=self._owner_id)
                self._db.add(row)
            row.duration_s = clamp_shot_duration(
                item.get("duration_s") or 5, self._shot_duration_limit(project)
            )
            row.scene = text_of(item.get("scene"), 512) or None
            row.scene_key = normalize_scene_key(item.get("scene_key"))
            row.camera = text_of(item.get("camera"), 256) or None
            row.action = text_of(item.get("action"), 256) or None
            row.dialogue = text_of(item.get("dialogue"), 512) or None
            row.on_screen_text = text_of(item.get("on_screen_text"), 256) or None
            row.image_prompt = _clamp_prompt(str(item.get("image_prompt") or "")) or None
            row.video_prompt = _clamp_prompt(str(item.get("video_prompt") or "")) or None
            row.gen_mode = (
                item.get("gen_mode")
                if item.get("gen_mode") in VIDEO_GEN_MODES
                else self._default_gen_mode(project)
            )
            row.material_ids = [
                str(ref) for ref in (item.get("material_ids") or []) if str(ref) in known_ids
            ]
            wanted.append(row)

        # flush 之后新建行才有 id，这时才谈得上「哪些还活着」。
        self._db.flush()
        cursor = 0
        for index, row in enumerate(wanted, start=1):
            row.sort_order = index
            row.start_s = cursor
            cursor += row.duration_s
        kept = {row.id for row in wanted}
        for stale_id, row in existing.items():
            if stale_id not in kept:
                self._db.delete(row)
        if (project.brief or {}).get("mode") == "drama":
            brief = normalize_brief(project.brief, project.character_ids, len(wanted))
            if shot_beats is not None:
                brief["story"]["shot_beats"] = list(shot_beats)
            project.brief = brief
        self._db.commit()
        logger.info(
            "video shots saved: project=%s owner=%s shots=%s duration=%ss",
            project_id,
            self._owner_id,
            len(wanted),
            cursor,
        )
        return project

    # -- 渲染阶段 -------------------------------------------------------------

    def render_frames(self, project_id: int, shot_ids: Sequence[int]) -> List[MediaJob]:
        """给这些镜头各入队一条首帧作业；``shot_ids`` 空表示全部镜头。

        整批里有一个镜头没写提示词就整条拒掉，而不是跳过它：用户在确认屏上看到
        「这次生成 N 张」，回来只有 N-1 张，那比一次拒绝难查得多。
        """
        project = self.get_project(project_id)
        if project.creation_mode in ("template_remake", "face_swap"):
            raise ValueError("直接重制与原片换脸不使用首帧，请直接渲染视频")
        config = self.require_image_config()
        rows = self.shots_of(project_id)
        wanted_ids = {int(item) for item in shot_ids or ()}
        picked = [row for row in rows if not wanted_ids or row.id in wanted_ids]
        if wanted_ids - {row.id for row in picked}:
            raise ValueError("选中了不属于该项目的镜头")
        if not picked:
            raise ValueError("还没有镜头可以渲染，先生成脚本")
        missing = [row.sort_order for row in picked if not (row.image_prompt or "").strip()]
        if missing:
            raise ValueError(
                f"第 {'、'.join(str(num) for num in missing)} 镜还没有首帧提示词，先补上再渲染"
            )

        params = project.params or {}
        materials = self._materials().materials_for(
            [str(ref) for row in picked for ref in (row.material_ids or [])]
        )
        # 项目角色组的形象图对每镜都生效（跨镜头同一张脸），一次取齐；缺失角色
        # 在 _character_portraits 里已按「id 不存在」跳过。
        cast_paths = self._character_portraits(project)
        created: List[MediaJob] = []
        for row in picked:
            # 只有图片类素材进得了请求体：参考视频要公网可达的地址，而默认那一档
            # 是把本地文件内联成 base64。视频素材在镜头上是一条「已记录、暂未使用」
            # 的引用（片段渲染的参考图档同一取舍）。
            material_paths = [
                materials[ref].rel_path
                for ref in [str(item) for item in (row.material_ids or [])]
                if ref in materials
                and materials[ref].kind == MATERIAL_IMAGE
                and materials[ref].rel_path
            ]
            # 角色图在前、素材在后，合计超预算时保角色：人脸一致性比场景素材优先。
            refs = _merge_reference_images(cast_paths, material_paths)
            job = media_jobs.enqueue(
                self._db,
                self._owner_id,
                kind=KIND_IMAGE,
                biz_type=BIZ_VIDEO_SHOT,
                biz_id=row.id,
                request={
                    "project_id": project.id,
                    "prompt": row.image_prompt,
                    "size": str(params.get("image_size") or "2K"),
                    "images": refs,
                    "watermark": bool(params.get("watermark")),
                },
                config=config,
            )
            row.image_job_id = job.id
            created.append(job)
        self._db.commit()
        logger.info(
            "video frames enqueued: project=%s owner=%s jobs=%s materials=%s characters=%s",
            project.id,
            self._owner_id,
            len(created),
            len(materials),
            len(cast_paths),
        )
        return created

    def _face_swap_jobs(self, project_id: int) -> Dict[str, MediaJob]:
        rows = self.shots_of(project_id)
        if not rows:
            return {}
        jobs = list(
            self._db.scalars(
                select(MediaJob)
                .where(
                    MediaJob.owner_id == self._owner_id,
                    MediaJob.biz_type == BIZ_VIDEO_SHOT,
                    MediaJob.biz_id == str(rows[0].id),
                    MediaJob.provider == "faceswap",
                )
                .order_by(MediaJob.id)
            ).all()
        )
        result: Dict[str, MediaJob] = {}
        for job in jobs:
            key = "preview" if (job.request or {}).get("preview") else "full"
            result[key] = job
        return result

    def render_face_swap(self, project_id: int, *, preview: bool) -> MediaJob:
        """提交 3 秒试换或全片；全片必须先有一份成功的试换结果。"""
        # 同一项目的 active 检查与入队必须串行，避免并发请求各自通过后重复计费。
        project = self._db.scalar(
            self._scope(select(VideoProject).where(VideoProject.id == project_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if project is None:
            raise LookupError("短视频项目不存在")
        if project.creation_mode != "face_swap":
            raise ValueError("这个项目不是原片换脸项目")
        config = self.require_face_swap_config()
        rows = self.shots_of(project_id)
        if len(rows) != 1:
            raise ValueError("换脸项目缺少唯一的原片镜头，请删除项目后重建")
        row = rows[0]
        latest = self._face_swap_jobs(project_id)
        active = [job for job in latest.values() if job.status not in JOB_FINAL_STATES]
        if active:
            raise ValueError("已有换脸作业在运行，请等它结束")
        if latest.get("full") and latest["full"].status == JOB_SUCCEEDED:
            raise ValueError("全片换脸已经完成；如需更换人物，请新建一个项目")
        if not preview:
            previous = latest.get("preview")
            if previous is None or previous.status != JOB_SUCCEEDED or not previous.rel_path:
                raise ValueError("请先完成 3 秒试换并确认效果，再提交全片")

        template = self._template_asset(project.template_material_id)
        options = VideoFaceSwapOptions(**(project.face_swap or {}))
        target = self._characters().characters_for([options.character_id]).get(options.character_id)
        if target is None or target.deleted_at is not None or not target.rel_path:
            raise ValueError("目标人物或形象图已不可用，请重新选择人物并重建项目")
        if not (settings.upload_media_path / target.rel_path).is_file():
            raise ValueError("目标人物的形象图文件已丢失，请重新上传并重建项目")
        duration = min(3, int((project.face_swap or {}).get("source_duration_s") or row.duration_s))
        if not preview:
            duration = int((project.face_swap or {}).get("source_duration_s") or row.duration_s)
        request_body = {
            "project_id": project.id,
            "source_rel_path": template.rel_path,
            "target_rel_path": target.rel_path,
            "source_url": self._public_media_url(str(template.rel_path)),
            "target_url": self._public_media_url(str(target.rel_path)),
            "start_s": 0,
            "duration_s": duration,
            "strength": options.strength,
            "preview": preview,
            "idempotency_key": f"{project.id}-{uuid.uuid4()}",
        }
        job = media_jobs.enqueue(
            self._db,
            self._owner_id,
            kind=KIND_VIDEO,
            provider="faceswap",
            biz_type=BIZ_VIDEO_SHOT,
            biz_id=row.id,
            request=request_body,
            config=config,
        )
        row.video_job_id = job.id
        self._db.commit()
        logger.info("face swap queued: project=%s preview=%s job=%s", project.id, preview, job.id)
        return job

    def render_clips(
        self,
        project_id: int,
        shot_ids: Sequence[int],
        reference_previous: bool = False,
    ) -> List[MediaJob]:
        """给这些镜头各入队一条视频片段作业；``shot_ids`` 空表示全部镜头。

        与 :meth:`render_frames` 同一口径：整批里有一镜不合格就整条拒掉，不跳过它。
        四档不合格一次报全（缺运动提示词、首帧还没渲出来、选了没开的首尾帧、参考图
        档没挑图片素材），免得用户补一条、提交、再撞下一条；开了「参考上一版」再加
        一档：本镜上一版片段还没落盘。

        首帧档喂的是**这一镜已经渲好的首帧产物**，不再重新出图：状态与路径的唯一
        事实源是作业行，所以这里认的是指针指向那条作业真的落盘了没有。

        模板重制把项目模板和最新重制要求直接交给 ``reference_video`` 链路，不经过脚本；
        普通项目的 ``reference_previous`` 则把本镜上一版成片挂成参考视频。两者互斥，
        都不要求首帧已出图：方舟禁止首帧/尾帧与参考素材混用，参考图片仍允许携带。

        ``params.chain_clips``（同场景自动衔接）是逐镜判定而不是整批开关：只有紧邻的
        前一镜与它 ``scene_key`` 一致、且这一镜走首帧档，才把上一镜的尾帧换成本镜的
        首帧输入（见 :func:`chain_source`）。接不上的镜头不报错也不拦批，按自己的
        首帧单独渲——跨场景硬接会把上一个场景的人或物拖进这一镜，比原来的跳切更糟。
        """
        project = self.get_project(project_id)
        if project.creation_mode == "face_swap":
            raise ValueError("原片换脸请使用换脸面板的「3 秒试换 / 生成全片」，不要走分镜渲染")
        config = self.require_video_config()
        template_reference = project.creation_mode == "template_remake"
        if template_reference and reference_previous:
            raise ValueError("模板重制已固定参考模板视频，不能再同时开启「参考上一版」")
        template = (
            self._template_asset(project.template_material_id) if template_reference else None
        )
        if (reference_previous or template_reference) and not (
            settings.PUBLIC_MEDIA_BASE_URL or ""
        ).strip():
            raise ValueError(
                "模板重制与「参考上一版」需要公网地址：方舟的视频参考只收公网 URL，"
                "请先在服务端配置 PUBLIC_MEDIA_BASE_URL（本站对外 origin）"
            )
        if template is not None:
            self._public_media_url(str(template.rel_path))
        rows = self.shots_of(project_id)
        wanted_ids = {int(item) for item in shot_ids or ()}
        picked = [row for row in rows if not wanted_ids or row.id in wanted_ids]
        if wanted_ids - {row.id for row in picked}:
            raise ValueError("选中了不属于该项目的镜头")
        if not picked:
            raise ValueError("还没有镜头可以渲染，先生成脚本")

        frames = self._latest_jobs([row.image_job_id for row in picked])
        clips = (
            self._latest_jobs([row.video_job_id for row in picked])
            if reference_previous
            else {}
        )
        params = project.params or {}
        # 链式与两种参考视频都互斥：参考视频不能再混首帧，尾帧链接在这一档让位。
        chain_on = (
            bool(params.get("chain_clips"))
            and not reference_previous
            and not template_reference
        )
        # 项目全量镜头的序号 → 行：链式找的是叙事意义上的紧邻前镜，不是本次选中集合
        # 里的前一个（只选 3、5 两镜时，镜 5 要接的是镜 4 而不是镜 3）。
        shot_by_order = {row.sort_order: row for row in rows}

        def chain_source(row: VideoShot) -> Optional[VideoShot]:
            """这一镜要接的前镜；返回 ``None`` 就是不接，各渲各的。

            只认「相邻且同场景」：两镜的 ``scene_key`` 都写了、且一字不差，才把上一镜
            的尾帧接过来。标识为空一律不接——宁可不接也不能拿别的场景的尾帧当这一镜的
            首帧，那种把上一个场景拖进来的接缝比硬切更难看；存量项目和用户手填的镜头
            因此保持老行为（各镜用自己的首帧，彼此并发）。非首帧档没有可替换的首帧
            输入，也不接。要整片串起来就把所有镜头写成同一个标识。
            """
            prev = shot_by_order.get(row.sort_order - 1)
            if prev is None or row.gen_mode != MODE_FIRST_FRAME:
                return None
            key = (row.scene_key or "").strip()
            return prev if key and key == (prev.scene_key or "").strip() else None

        # None 也要留在字典里：下面按 sort_order 取，缺键和「取到 None」是两件事。
        chain_targets = (
            {row.sort_order: chain_source(row) for row in picked} if chain_on else {}
        )
        prev_job_ids = [
            prev.video_job_id
            for prev in chain_targets.values()
            if prev is not None and prev.video_job_id
        ]
        prev_jobs = self._latest_jobs(prev_job_ids) if chain_on else {}
        materials = self._materials().materials_for(
            [str(ref) for row in picked for ref in (row.material_ids or [])]
        )
        # 项目角色组的形象图只在「参考图生视频」档进请求体：首帧档喂的是本镜首帧
        # 产物（角色形象已经烤在首帧里，重复挂参考图会撞方舟「首帧禁混参考素材」
        # 的 400），t2v 一档图都不给。配了人像素材的角色在这一档换成 asset 引用。
        cast_paths = self._character_references(project)
        # 逐镜手工素材仍只接图片；模板视频不走 shot.material_ids，而由项目级模板引用
        # 统一附加，与「参考上一版」共用下面的 reference_video 通道。
        refs = {
            row.id: _merge_reference_images(
                cast_paths,
                [
                    materials[ref].rel_path
                    for ref in [str(item) for item in (row.material_ids or [])]
                    if ref in materials
                    and materials[ref].kind == MATERIAL_IMAGE
                    and materials[ref].rel_path
                ],
            )
            for row in picked
        }

        problems: List[str] = []
        long_over_limit = [
            row.sort_order
            for row in picked
            if row.duration_s > SHOT_MAX_S and not _is_seedance_25(config.model_name)
        ]
        if long_over_limit:
            problems.append(
                f"第 {_shot_nums(long_over_limit)} 镜超过 15 秒，长段多镜需要 Seedance 2.5；"
                "请切回 2.5 或把该段改到 15 秒以内"
            )
        unsupported = [
            row.sort_order
            for row in picked
            if row.gen_mode == MODE_FIRST_LAST_FRAME and not template_reference
        ]
        if unsupported:
            problems.append(f"第 {_shot_nums(unsupported)} 镜选了首尾帧生视频，这一档还没开")
        no_prompt = [
            row.sort_order
            for row in picked
            if not str(
                (project.requirement if template_reference else row.video_prompt) or ""
            ).strip()
        ]
        if no_prompt:
            problems.append(f"第 {_shot_nums(no_prompt)} 镜还没有运动提示词")
        no_frame = [
            row.sort_order
            for row in picked
            if row.gen_mode == MODE_FIRST_FRAME
            and not reference_previous
            and not template_reference
            and not _ready_rel_path(frames.get(row.image_job_id))
        ]
        if no_frame:
            problems.append(f"第 {_shot_nums(no_frame)} 镜的首帧还没渲出来")
        no_refs = [
            row.sort_order
            for row in picked
            if row.gen_mode == MODE_REFERENCE
            and not template_reference
            and not refs[row.id]
        ]
        if no_refs:
            problems.append(
                f"第 {_shot_nums(no_refs)} 镜选了参考图生视频，但既没挑图片素材，"
                "出场角色也没配人像素材"
            )
        if reference_previous:
            no_clip = [
                row.sort_order
                for row in picked
                if not _ready_rel_path(clips.get(row.video_job_id))
            ]
            if no_clip:
                problems.append(
                    f"第 {_shot_nums(no_clip)} 镜还没有可参考的上一版片段，先关掉「参考上一版」或把它们渲出来"
                )
        if problems:
            raise ValueError("；".join(problems) + "。先补齐再渲染")

        template_paths = (
            self._template_reference_paths(project, rows, picked, template, config)
            if template is not None
            else {}
        )

        # 衔接对象逐镜现取，而不是入队前一次预算：同一批里前一镜刚建的那条新作业才是
        # 这一镜要接的东西——成片用的是各镜最新成功的片段，接一版已经被这次渲染作废的
        # 画面等于把旧片缝进新片。链式默认开之后「一次渲全片」是主路径，它得自己串起来，
        # 而不是要用户一镜一镜地点（老写法为此整批拒绝，现在改成等与不接）。
        # 前一镜这次接不上（还没渲过、已经判死、或成功但手上没有尾帧的存量作业）就不接：
        # 这一镜用自己的首帧单独渲。衔接是观感增益，不值得为它拒掉或拖死一次渲染。
        chain_plans: Dict[int, Dict[str, Any]] = {}
        jobs_by_order: Dict[int, MediaJob] = {}

        def chain_plan(prev: VideoShot) -> Optional[Dict[str, Any]]:
            prev_job = jobs_by_order.get(prev.sort_order) or prev_jobs.get(prev.video_job_id or 0)
            if prev_job is None:
                return None
            if prev_job.status == JOB_SUCCEEDED:
                # 已经出片的那一版要手上有尾帧才接得过来；存量片段没有尾帧，等也等不出东西。
                if not prev_job.last_frame_rel_path:
                    return None
            elif prev_job.status in JOB_FINAL_STATES:
                return None  # 失败/取消/过期：不接，免得被衔接闸门连带判死。
            return {
                "enabled": True,
                "prev_job_id": prev_job.id,
                "prev_shot_order": prev.sort_order,
                "injected": False,
            }

        created: List[MediaJob] = []
        for row in picked:
            images: List[Dict[str, str]] = []
            # 挂了参考视频就**不能再给首帧**：方舟直接 400（InvalidParameter，原话
            # "first/last frame content cannot be mixed with reference media content"）。
            # 模板或上一版成片本身承载了画面，首帧在这一档是冗余的，所以丢掉它而不是拒绝整批。
            # 参考图档不受影响：图片 + 视频的组合参考是允许的。
            if (
                row.gen_mode == MODE_FIRST_FRAME
                and not reference_previous
                and not template_reference
            ):
                images = [
                    {
                        "role": ROLE_FIRST_FRAME,
                        "rel_path": _ready_rel_path(frames.get(row.image_job_id)),
                    }
                ]
            elif row.gen_mode == MODE_REFERENCE or template_reference:
                # 存量模板镜头可能仍标着 first_frame：只丢首帧，人物参考图必须保留，
                # 否则“换成目标人物”的提示没有任何新人物形象可供模型参考。
                images = [_video_reference_entry(path) for path in refs[row.id]]
            # 普通 t2v 不挂图；直接重制以项目里的最新要求为准，旧镜头提示词不再另行编辑。
            prompt = (
                str(project.requirement or "") if template_reference else row.video_prompt
            )
            if template is not None:
                images.append(
                    {
                        "role": ROLE_REFERENCE_VIDEO,
                        "rel_path": template_paths[row.id],
                    }
                )
                prompt = _clamp_prompt(f"{TEMPLATE_REFERENCE_HINT}{prompt}")
            elif reference_previous:
                images.append(
                    {
                        "role": ROLE_REFERENCE_VIDEO,
                        "rel_path": _ready_rel_path(clips.get(row.video_job_id)),
                    }
                )
                prompt = _clamp_prompt(f"{REFERENCE_PREVIOUS_HINT}{prompt}")
            ratio = str(params.get("ratio") or "9:16")
            # Seedance 2.5 的首帧/首尾帧档画幅跟着首帧图走，显式 ratio 上游直接 400；
            # 参考视频在 2.5 上可能被判成编辑/延长任务，那两类同样只收 adaptive。
            # 2.0 及更早型号、以及纯文生（t2v）维持项目里的显式档位不变。
            frame_driven = (
                row.gen_mode in (MODE_FIRST_FRAME, MODE_FIRST_LAST_FRAME)
                or reference_previous
                or template_reference
            )
            if frame_driven and _is_seedance_25(config.model_name):
                ratio = "adaptive"
            request_body: Dict[str, Any] = {
                "project_id": project.id,
                "prompt": prompt,
                # 键名与方舟请求体同名，作业层原样透传（``jobs._video_params``
                # 不兜默认值）。时长是**本镜**的，不是全片的：一镜一条任务。
                "params": {
                    "ratio": ratio,
                    "resolution": str(params.get("resolution") or "720p"),
                    "duration": int(row.duration_s),
                    "watermark": bool(params.get("watermark")),
                    "generate_audio": bool(params.get("generate_audio")),
                },
                "images": images,
            }
            prev_shot = chain_targets.get(row.sort_order) if chain_on else None
            if prev_shot is not None:
                plan = chain_plan(prev_shot)
                if plan is not None:
                    chain_plans[row.sort_order] = plan
                    # 快照的是**当时**那条前镜作业的 id：上镜之后重做产生新作业，
                    # 不影响这次已经入队的衔接，与 publish_job 的 sources 快照同哲学。
                    request_body["chain"] = plan
            job = media_jobs.enqueue(
                self._db,
                self._owner_id,
                kind=KIND_VIDEO,
                biz_type=BIZ_VIDEO_SHOT,
                biz_id=row.id,
                request=request_body,
                config=config,
            )
            row.video_job_id = job.id
            jobs_by_order[row.sort_order] = job
            created.append(job)
        self._db.commit()
        logger.info(
            "video clips enqueued: project=%s owner=%s jobs=%s chained=%s materials=%s "
            "characters=%s reference_previous=%s template_reference=%s",
            project.id,
            self._owner_id,
            len(created),
            len(chain_plans),
            len(materials),
            len(cast_paths),
            reference_previous,
            template_reference,
        )
        return created

    def render_cover(self, project_id: int) -> MediaJob:
        """单独出一条封面的图片作业。

        封面无镜头行可挂，靠 ``biz_type=video-project-cover`` + 项目 id 寻址；
        界面上要封面时查最新那条成功的，不在项目行上抄一份路径。
        """
        project = self.get_project(project_id)
        config = self.require_image_config()
        prompt = _clamp_prompt(
            str((project.publish or {}).get("cover_prompt") or "")
            or str((project.brief or {}).get("hook") or "")
        )
        if not prompt:
            raise ValueError("还没有封面描述，先生成脚本或在工作台里补一句")
        params = project.params or {}
        return media_jobs.enqueue(
            self._db,
            self._owner_id,
            kind=KIND_IMAGE,
            biz_type=BIZ_VIDEO_COVER,
            biz_id=project.id,
            request={
                "project_id": project.id,
                "prompt": prompt,
                "size": str(params.get("image_size") or "2K"),
                "images": [],
                "watermark": False,
            },
            config=config,
        )

    async def cancel_job(self, project_id: int, job_id: int) -> MediaJob:
        self.get_project(project_id)
        shot_ids = {str(row.id) for row in self.shots_of(project_id)}
        job = self._db.scalar(
            select(MediaJob).where(
                MediaJob.id == job_id,
                MediaJob.owner_id == self._owner_id,
                or_(
                    and_(
                        MediaJob.biz_type == BIZ_VIDEO_SHOT,
                        MediaJob.biz_id.in_(shot_ids),
                    ),
                    and_(
                        MediaJob.biz_type == BIZ_VIDEO_COVER,
                        MediaJob.biz_id == str(project_id),
                    ),
                ),
            )
        )
        if job is None:
            raise LookupError("作业不存在")
        return await media_jobs.cancel(self._db, self._owner_id, job_id)

    def save_frame_to_material(self, project_id: int, shot_id: int) -> MaterialAsset:
        """把这一镜最近一次成功作业的产物**复制**一条进素材库。

        复制而不是移动，两处都是理由：产物路径记在 ``media_job.rel_path`` 上，移动会
        让这一镜的预览当场断掉；而目录归属本来就不同——产物按项目分（删项目 = 删一棵
        目录树），素材按账号分（跨项目复用，删项目不带走人物形象图）。

        名字由服务端按「项目 + 镜头号」生成，不叫调用方传：这一档动作九成是「这张后面
        还要用」，多一个填名框只会把它变成一次要斟酌的输入。镜头号取自镜头行，改名、
        重排之后存的是当时那一镜的号。
        """
        project = self.get_project(project_id)
        row = next((item for item in self.shots_of(project_id) if item.id == shot_id), None)
        if row is None:
            raise ValueError("这一镜不属于该项目")
        job = (
            self._latest_jobs([row.image_job_id]).get(row.image_job_id)
            if row.image_job_id
            else None
        )
        if job is None or job.status != JOB_SUCCEEDED or not job.rel_path:
            raise ValueError("这一镜还没有产物，先渲完再存")

        # 读产物、落素材都是同步 IO，由线程池里的那个 def 端点调用。
        stored = store_material(self._owner_id, store.read_blob(str(job.rel_path)))
        try:
            # 打标分组就是项目名：同一批存进来的首帧在素材库里按它聚成一组，
            # 不用用户再去认哪几张是同一条片子的。名字保持原样，检索两条路都能走。
            asset = self._materials().add(
                stored, f"{project.title}｜第 {row.sort_order} 镜首帧", tag=project.title
            )
        except ValueError:
            # 条数闸门拦下时文件已经在盘上了，留着就是没有任何一行数据库指向它的孤儿。
            store.delete_blob(stored.rel_path)
            raise
        logger.info(
            "video frame copied to materials: owner=%s project=%s shot=%s job=%s asset=%s bytes=%d",
            self._owner_id,
            project.id,
            row.id,
            job.id,
            asset.id,
            asset.size,
        )
        return asset

    def save_clip_to_material(self, project_id: int, shot_id: int) -> MaterialAsset:
        """把这一镜最近一次成功的**视频片段**复制一条进素材库。

        与 :meth:`save_frame_to_material` 同一套复制语义：产物按项目分、素材按账号分，
        复制而不是移动，删项目不带走库里那条；名字与分组标签都由服务端按项目/镜号定。
        存进来的是视频类素材（``kind=video``），这一期只记录引用、不参与渲染——和直接
        上传的视频素材同一口径。
        """
        project = self.get_project(project_id)
        row = next((item for item in self.shots_of(project_id) if item.id == shot_id), None)
        if row is None:
            raise ValueError("这一镜不属于该项目")
        job = (
            self._latest_jobs([row.video_job_id]).get(row.video_job_id)
            if row.video_job_id
            else None
        )
        if job is None or job.status != JOB_SUCCEEDED or not job.rel_path:
            raise ValueError("这一镜还没有成功的视频片段，先渲完再存")

        stored = store_material(self._owner_id, store.read_blob(str(job.rel_path)))
        try:
            asset = self._materials().add(
                stored, f"{project.title}｜第 {row.sort_order} 镜片段", tag=project.title
            )
        except ValueError:
            store.delete_blob(stored.rel_path)
            raise
        logger.info(
            "video clip copied to materials: owner=%s project=%s shot=%s job=%s asset=%s bytes=%d",
            self._owner_id,
            project.id,
            row.id,
            job.id,
            asset.id,
            asset.size,
        )
        return asset

    # -- 发布（成片合成 + 手动发布包） -----------------------------------------

    def compose_publish(self, project_id: int, allow_missing: bool = False) -> PublishJob:
        """入队一条成片合成作业：把各镜最近一次成功片段按镜头顺序拼成一个 MP4。

        与渲染入队同一口径——整批里有一镜没有可用片段就整条拒掉，并一次报全缺的
        是哪几镜，而不是拼到一半才发现少一段。片段文件还要在盘上：作业行报成功但
        文件被手工清掉时，发 ffmpeg 只会换来看不懂的 No such file。

        ``allow_missing`` 打开时出草稿片：跳过缺片段的镜头，只把已就绪的片段拼起来，
        跳过的镜号快照进 ``request.skipped_shots``；TTS 起点按保留镜头重新累加，
        否则配音还按全片时间轴定位会整体错位。一条成功片段都没有时仍拒绝。
        """
        project = self.get_project(project_id)
        rows = self.shots_of(project_id)
        if not rows:
            raise ValueError("还没有镜头可以合成，先生成脚本")

        active = int(
            self._db.scalar(
                select(func.count(PublishJob.id)).where(
                    PublishJob.owner_id == self._owner_id,
                    PublishJob.project_id == project_id,
                    PublishJob.status.in_(tuple(PUBLISH_ACTIVE_STATES)),
                )
            )
            or 0
        )
        if active:
            raise ValueError("这个项目已有成片合成在进行，等它结束再发起")

        clip_jobs = self._latest_jobs([row.video_job_id for row in rows])
        if project.creation_mode == "face_swap":
            if allow_missing:
                raise ValueError("原片换脸只能合成完整全片，不能跳过镜头出草稿")
            current_job = clip_jobs.get(rows[0].video_job_id)
            if current_job is not None and (current_job.request or {}).get("preview"):
                raise ValueError("当前结果是 3 秒试换片段，请确认效果并生成全片后再合成")
        missing: List[int] = []
        included: List[VideoShot] = []
        sources: List[str] = []
        for row in rows:
            rel_path = _ready_rel_path(clip_jobs.get(row.video_job_id))
            if not rel_path or not (settings.upload_media_path / rel_path).is_file():
                missing.append(row.sort_order)
                continue
            included.append(row)
            sources.append(rel_path)
        if missing and not allow_missing:
            raise ValueError(
                f"第 {_shot_nums(missing)} 镜还没有可用的视频片段，先把片段渲完再合成；"
                "或选「合成草稿片」先跳过这几镜出一版"
            )
        if not sources:
            raise ValueError("还没有任何成功的视频片段，先渲出至少一镜再合成")

        # 草稿片跳过了镜头：保留镜头在拼接片里的起点要按新顺序重新累加，
        # TTS 仍按库里的全片 start_s 定位就会整体错位。
        is_draft = allow_missing and bool(missing)
        start_offsets: Optional[Dict[int, float]] = None
        if is_draft:
            start_offsets = {}
            cursor = 0.0
            for row in included:
                start_offsets[row.id] = cursor
                cursor += float(row.duration_s or 0)

        cover = self._cover_jobs([project_id]).get(str(project_id))
        publish = project.publish or {}
        candidates = list(publish.get("title_candidates") or [])
        # 原生音视频与后叠 TTS 是两种人声来源。旧链路会剥掉模型音轨，二者同时开
        # 看似只有 TTS；保留原声后若还叠加就会成为双重人声，所以在入队前明确拒绝。
        native_audio = project.creation_mode != "face_swap" and bool(
            (project.params or {}).get("generate_audio")
        )
        if native_audio and (project.params or {}).get("tts_enabled"):
            raise ValueError("「片段自带音频」与「TTS 配音」只能选一种，请关闭其中一项再合成")
        # 配音门槛放在片段闸门之后：先保证「有片可拼」，再谈声音配置。
        tts_snapshot = self._tts_snapshot(
            project, included if is_draft else rows, start_offsets
        )
        request: Dict[str, Any] = {
            "sources": sources,
            "title": str(candidates[0] if candidates else project.title),
            "tags": [str(tag) for tag in (publish.get("tags") or [])][:8],
            "cover": cover.rel_path if cover else "",
        }
        if native_audio:
            # 与 sources 同属入队快照：runner 据此保留片段自己的音轨，不回查项目开关。
            request["native_audio"] = True
        if is_draft:
            # 留痕：这条成片少了哪几镜，回头排查对得上号。
            request["skipped_shots"] = missing
        if tts_snapshot:
            # 不开配音时 request 里干脆不带这个键，runner 按缺失即无声处理。
            request["tts"] = tts_snapshot
        if project.creation_mode == "face_swap":
            template = self._template_asset(project.template_material_id)
            request["preserve_audio"] = True
            request["source_rel_path"] = str(template.rel_path)
        job = PublishJob(
            owner_id=self._owner_id,
            project_id=project_id,
            platform=project.platform,
            channel=CHANNEL_MANUAL,
            status=PUBLISH_QUEUED,
            # 快照而不是指针：之后重渲片段、改文案都不影响这次合成要拼什么、
            # 发布包里带哪版标题——与 media_job.request 同一个理由。
            request=request,
        )
        self._db.add(job)
        self._db.commit()
        self._db.refresh(job)
        logger.info(
            "publish job enqueued: id=%s owner=%s project=%s clips=%s",
            job.id,
            self._owner_id,
            project_id,
            len(sources),
        )
        return job

    def _tts_snapshot(
        self,
        project: VideoProject,
        rows: List[VideoShot],
        start_offsets: Optional[Dict[int, float]] = None,
    ) -> Optional[Dict[str, Any]]:
        """配音开启时组装入队快照；关闭返回 ``None``（作业请求里不带 tts 键）。

        与 ``sources`` 同一取舍：台词、起点、槽位在这里快照写死，合成进行中改分镜
        不影响这次作业。模型配置只快照 id/name 留痕，运行时由 runner 重新解析默认项。

        ``start_offsets`` 给的是 ``{镜头 id: 新起点秒}``：草稿片跳过部分镜头后，保留
        镜头在拼接片里的位置变了，不能再用库里按全片累加的 ``row.start_s``，由调用方
        按保留序列重新累加传进来；为 ``None`` 时走完整片的原始起点。
        """
        params = project.params or {}
        if project.creation_mode == "face_swap" or not params.get("tts_enabled"):
            return None

        config = default_model_config(self._db, self._owner_id, ModelPurpose.TTS)
        if config is None:
            raise ValueError(
                "已开启 TTS 配音，但还没有配置用途为「语音」的默认模型，"
                "先到「模型与集成」添加 TTS 配置"
            )
        if not config.last_test_ok:
            raise ValueError("语音模型还没通过连通性测试，先在「模型与集成」里测通再合成")

        voice = (params.get("tts_voice") or "").strip() or settings.TTS_DEFAULT_VOICE.strip()
        if not voice:
            raise ValueError(
                "没有可用的音色 ID：在渲染参数里填一个，或在服务端配置 TTS_DEFAULT_VOICE"
            )

        # 角色名 → 专属音色：台词按「角色名：…」拆轮次，命中角色的轮次用他自己的
        # 音色（空串留到 runner 退项目默认），认不出前缀的整行按旁白走默认音色。
        voice_map = self._cast_voice_map(project)
        lines: List[Dict[str, Any]] = []
        for row in rows:
            raw_dialogue = (row.dialogue or "").strip()
            if not raw_dialogue:
                continue
            turns = [
                {
                    "speaker": turn.speaker,
                    "text": turn.text,
                    "voice": (
                        voice_map.get(turn.speaker, "") if turn.speaker is not None else ""
                    ),
                }
                for turn in parse_dialogue_turns(raw_dialogue, voice_map)
            ]
            if not turns:
                continue
            lines.append(
                {
                    "sort_order": row.sort_order,
                    "start_s": (
                        start_offsets[row.id]
                        if start_offsets is not None and row.id in start_offsets
                        else row.start_s
                    ),
                    "duration_s": row.duration_s,
                    "turns": turns,
                }
            )
        if not lines:
            raise ValueError("已开启 TTS 配音，但参与合成的镜头台词都是空的：先在分镜里写台词")

        try:
            speed = float(params.get("tts_speed") or 1.0)
        except (TypeError, ValueError):
            speed = 1.0
        # 与 VideoParams 的 ge/le 同口径，脏数据夹回区间而不是让作业带怪倍率进 ffmpeg。
        speed = min(1.3, max(0.9, speed))

        return {
            "enabled": True,
            "voice": voice,
            "speed": speed,
            "model_config_id": config.id,
            "model_name": config.model_name,
            "lines": lines,
        }

    def latest_publish_job(self, project_id: int) -> Optional[PublishJob]:
        """项目最近一次发布作业（任何状态）；历史都留在表里。"""
        return self._latest_publish_jobs([project_id]).get(project_id)

    def capacity(self) -> List[MediaCapacityItem]:
        """这个账号现在各类作业占着几个位子、还能塞几个——渲染前那屏确认要用它。"""
        occupied = {
            str(kind): int(count)
            for kind, count in self._db.execute(
                select(MediaJob.kind, func.count(MediaJob.id))
                .where(
                    MediaJob.owner_id == self._owner_id,
                    MediaJob.status.in_(tuple(JOB_ACTIVE_STATES)),
                )
                .group_by(MediaJob.kind)
            ).all()
        }
        limits = {
            KIND_IMAGE: settings.IMAGE_MAX_INFLIGHT,
            KIND_VIDEO: settings.VIDEO_MAX_INFLIGHT,
        }
        return [
            MediaCapacityItem(
                kind=kind, inflight=occupied.get(kind, 0), limit=limits.get(kind, 0)
            )
            for kind in (KIND_IMAGE, KIND_VIDEO)
        ]

    # -- 序列化 ---------------------------------------------------------------

    def _latest_jobs(self, job_ids: Sequence[Optional[int]]) -> Dict[int, MediaJob]:
        return media_jobs.jobs_by_ids(
            self._db, self._owner_id, [int(item) for item in job_ids if item]
        )

    def _cover_jobs(self, project_ids: Sequence[int]) -> Dict[str, MediaJob]:
        """每个项目的最新一条成功封面作业。

        按 id 正序扫一遍取最后一条，而不是在 SQL 里 ``max(id)`` 再回表：一次列表
        也就几十条作业，多写一遍子查询换不到什么，而这里的形状要跟
        :func:`latest_runs` 一样只查一次。
        """
        if not project_ids:
            return {}
        rows = self._db.scalars(
            select(MediaJob)
            .where(
                MediaJob.owner_id == self._owner_id,
                MediaJob.biz_type == BIZ_VIDEO_COVER,
                MediaJob.biz_id.in_([str(item) for item in project_ids]),
                MediaJob.status == JOB_SUCCEEDED,
                MediaJob.rel_path.is_not(None),
            )
            .order_by(MediaJob.id)
        ).all()
        return {str(job.biz_id): job for job in rows}

    def _production_stats(
        self, project_ids: Sequence[int]
    ) -> Dict[int, tuple[tuple[int, int], VideoStageProgress, VideoStageProgress]]:
        """一次取回当前镜头及其最新作业，镜头数、时长和两阶段进度共用这份事实。"""
        if not project_ids:
            return {}
        rows = list(
            self._db.scalars(
                select(VideoShot).where(
                    VideoShot.owner_id == self._owner_id,
                    VideoShot.project_id.in_(project_ids),
                )
            ).all()
        )
        jobs = self._latest_jobs(
            [row.image_job_id for row in rows] + [row.video_job_id for row in rows]
        )
        grouped: Dict[int, List[VideoShot]] = {project_id: [] for project_id in project_ids}
        for row in rows:
            grouped[row.project_id].append(row)
        return {
            project_id: (
                (len(items), sum(item.duration_s for item in items)),
                _stage_progress(items, jobs, KIND_IMAGE),
                _stage_progress(items, jobs, KIND_VIDEO),
            )
            for project_id, items in grouped.items()
        }

    def _latest_publish_jobs(self, project_ids: Sequence[int]) -> Dict[int, PublishJob]:
        """每个项目只留最近一次发布作业，列表与详情使用同一口径。"""
        if not project_ids:
            return {}
        rows = self._db.scalars(
            select(PublishJob)
            .where(
                PublishJob.owner_id == self._owner_id,
                PublishJob.project_id.in_(project_ids),
            )
            .order_by(PublishJob.id)
        ).all()
        return {job.project_id: job for job in rows}

    def _item_of(
        self,
        project: VideoProject,
        run: Optional[WorkflowRun],
        stats: tuple[int, int],
        cover: Optional[MediaJob],
        frames: VideoStageProgress,
        clips: VideoStageProgress,
        publish: Optional[PublishJob],
    ) -> VideoProjectItem:
        # idle 用 uploaded：项目一创建就带着一条脚本运行，走到「没有运行又没有镜头」
        # 的只剩运行记录被清掉那一种存量行。
        status, error_msg = subject_state(
            run, has_product=bool(stats[0]), idle=SUBJECT_UPLOADED
        )
        return VideoProjectItem(
            id=project.id,
            title=project.title,
            platform=project.platform,
            creation_mode=project.creation_mode or "idea",
            status=status,
            error_msg=error_msg,
            shot_count=stats[0],
            duration_s=stats[1],
            cover_url=store.resolve_url(cover.rel_path or "") if cover else "",
            frames=frames,
            clips=clips,
            publish_job=_publish_out(publish),
            created_at=project.created_at,
            updated_at=project.updated_at,
        )

    def to_item(self, project: VideoProject) -> VideoProjectItem:
        stats, frames, clips = self._production_stats([project.id]).get(
            project.id, ((0, 0), VideoStageProgress(), VideoStageProgress())
        )
        return self._item_of(
            project,
            latest_run(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, project.id),
            stats,
            self._cover_jobs([project.id]).get(str(project.id)),
            frames,
            clips,
            self.latest_publish_job(project.id),
        )

    def to_items(self, projects: List[VideoProject]) -> List[VideoProjectItem]:
        ids = [project.id for project in projects]
        runs = latest_runs(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, ids)
        production = self._production_stats(ids)
        covers = self._cover_jobs(ids)
        publishes = self._latest_publish_jobs(ids)
        items = []
        for project in projects:
            stats, frames, clips = production.get(
                project.id, ((0, 0), VideoStageProgress(), VideoStageProgress())
            )
            items.append(
                self._item_of(
                    project,
                    runs.get(str(project.id)),
                    stats,
                    covers.get(str(project.id)),
                    frames,
                    clips,
                    publishes.get(project.id),
                )
            )
        return items

    def to_detail(self, project: VideoProject) -> VideoProjectDetail:
        rows = self.shots_of(project.id)
        jobs = self._latest_jobs(
            [row.image_job_id for row in rows] + [row.video_job_id for row in rows]
        )
        cover = self._cover_jobs([project.id]).get(str(project.id))
        run = latest_run(self._db, self._owner_id, SUBJECT_VIDEO_PROJECT, project.id)
        base = self._item_of(
            project,
            run,
            (len(rows), sum(row.duration_s for row in rows)),
            cover,
            _stage_progress(rows, jobs, KIND_IMAGE),
            _stage_progress(rows, jobs, KIND_VIDEO),
            self.latest_publish_job(project.id),
        )
        stored = {
            key: value
            for key, value in (project.brief or {}).items()
            if key in VideoBrief.model_fields
        }
        stored = normalize_brief(stored, project.character_ids, len(rows))
        brief = VideoBrief(**stored)
        style = {
            key: value
            for key, value in (project.style or {}).items()
            if key in VideoStyle.model_fields
        }
        params = {
            key: value
            for key, value in (project.params or {}).items()
            if key in VideoParams.model_fields
        }
        publish = {
            key: value
            for key, value in (project.publish or {}).items()
            if key in VideoPublish.model_fields
        }
        template_url = ""
        template_name = ""
        if project.template_material_id:
            template = self._materials().materials_for([str(project.template_material_id)]).get(
                str(project.template_material_id)
            )
            if template is not None and template.deleted_at is None and template.rel_path:
                template_url = store.resolve_url(template.rel_path)
                template_name = template.name
        face_jobs = self._face_swap_jobs(project.id) if project.creation_mode == "face_swap" else {}
        face_info = None
        if project.face_swap:
            bound_job = face_jobs.get("full") or face_jobs.get("preview")
            face_config = (
                self._db.get(ModelConfig, bound_job.model_config_id)
                if bound_job is not None and bound_job.model_config_id
                else default_model_config(self._db, self._owner_id, ModelPurpose.FACE_SWAP)
            )
            if face_config is not None and face_config.owner_id != self._owner_id:
                face_config = None
            face_info = VideoFaceSwapInfo(
                **project.face_swap,
                provider=faceswap.protocol_name(face_config) if face_config else "generic",
                preview_job=_job_out(face_jobs.get("preview")),
                full_job=_job_out(face_jobs.get("full")),
            )
        return VideoProjectDetail(
            **base.model_dump(),
            idea=project.idea or "",
            requirement=project.requirement or "",
            brief=brief,
            script=project.script or "",
            style=VideoStyle(**style),
            params=VideoParams(**params),
            publish=VideoPublish(**publish),
            # 旧库补列前读到 NULL，按空角色组兜底；已删除角色的残留 id 原样带出，
            # 前端按「人物已删除」占位，下一次保存经 _normalize_character_ids 清掉。
            character_ids=[str(item) for item in (project.character_ids or [])],
            template_material_id=project.template_material_id,
            template_url=template_url,
            template_name=template_name,
            hotspot_analysis=(
                str(project.template_analysis or "")
                if project.creation_mode == "hotspot_follow"
                else ""
            ),
            face_swap=face_info,
            drama_checkup=self._drama_checkup(project, rows, brief),
            shots=[
                VideoShotOut(
                    id=row.id,
                    sort_order=row.sort_order,
                    start_s=row.start_s,
                    duration_s=row.duration_s,
                    scene=row.scene or "",
                    scene_key=row.scene_key or "",
                    camera=row.camera or "",
                    action=row.action or "",
                    dialogue=row.dialogue or "",
                    on_screen_text=row.on_screen_text or "",
                    image_prompt=row.image_prompt or "",
                    video_prompt=row.video_prompt or "",
                    gen_mode=row.gen_mode,
                    material_ids=[str(item) for item in (row.material_ids or [])],
                    image_job=_job_out(jobs.get(row.image_job_id)) if row.image_job_id else None,
                    video_job=_job_out(jobs.get(row.video_job_id)) if row.video_job_id else None,
                )
                for row in rows
            ],
            script_run=self._script_run_out(run, project),
        )

    def _drama_checkup(
        self, project: VideoProject, rows: Sequence[VideoShot], brief: VideoBrief
    ) -> VideoDramaCheckup:
        if brief.mode != "drama":
            return VideoDramaCheckup()
        cast = self._characters().characters_for(
            [str(item) for item in (project.character_ids or [])]
        )
        names = {str(key): row.name for key, row in cast.items()}
        shot_rows = [
            {
                "dialogue": row.dialogue or "",
                "action": row.action or "",
                "scene": row.scene or "",
            }
            for row in rows
        ]
        return VideoDramaCheckup(
            **drama_checkup(
                brief.model_dump(),
                shot_rows,
                [str(item) for item in (project.character_ids or [])],
                names,
            )
        )

    def _script_run_out(
        self, run: Optional[WorkflowRun], project: VideoProject
    ) -> Optional[VideoScriptRunOut]:
        """把脚本运行翻译成工作台要的两步现场：谁在跑、各自跑了多久。

        网关日志一次调用一行，这条流程有两行；只报其中一行会让人以为整个生成
        就是那几十秒。整条的墙上时间取运行行上的 ``elapsed_ms``，不是各步相加。
        """
        if run is None:
            return None
        rows = WorkflowService(self._db, self._owner_id).run_steps(run.id)
        return VideoScriptRunOut(
            id=run.id,
            status=run.status,
            elapsed_ms=run.elapsed_ms,
            started_at=run.started_at,
            steps=[
                VideoScriptStepOut(
                    key=row.key,
                    status=row.status,
                    elapsed_ms=row.elapsed_ms,
                    started_at=row.started_at,
                    finished_at=row.finished_at,
                    # 真实执行的步骤在调模型前必写 prompt；复用步没调模型，prompt 为空。
                    reused=row.status == STEP_SUCCEEDED and not row.prompt,
                )
                for row in rows
            ],
            checkup=self._script_checkup(run, rows, project),
        )

    def _script_checkup(
        self,
        run: WorkflowRun,
        rows: Sequence[WorkflowRunStep],
        project: VideoProject,
    ) -> Optional[VideoScriptCheckup]:
        """从运行步骤的原始产物现算体检报告。

        只认成功的运行：后处理失败（一镜都没落库）时 run 会被降级成 failed，
        那时报告与实际镜头对不上，不如不给。目标时长取创作卡那一步的原值，
        不经过 ``VideoBrief`` 的夹取，报告说的是「模型本来定了多少」。
        """
        if run.status != RUN_SUCCEEDED:
            return None
        by_key = {row.key: row for row in rows}
        script_row = by_key.get(STEP_SCRIPT)
        if script_row is None or not isinstance(script_row.parsed, dict):
            return None
        target_s = None
        brief_row = by_key.get(STEP_BRIEF)
        if brief_row is not None and isinstance(brief_row.parsed, dict):
            value = brief_row.parsed.get("duration_s")
            if isinstance(value, int) and not isinstance(value, bool):
                target_s = value
        cast_ids = [str(item) for item in (project.character_ids or [])]
        shot_rows = shots_from_model(script_row.parsed.get("shots"))
        brief = self._brief_after_run(project, run.id, len(shot_rows))
        drama_issues: List[Dict[str, Any]] = []
        if brief.get("mode") == "drama":
            cast = self._characters().characters_for(cast_ids)
            drama_issues = drama_checkup(
                brief,
                shot_rows,
                cast_ids,
                {str(key): row.name for key, row in cast.items()},
            )["issues"]
        return VideoScriptCheckup(
            **checkup_from_model(
                script_row.parsed,
                target_s,
                max_duration_s=self._shot_duration_limit(project),
                fit_dialogue=not _project_long_take(project),
            ),
            drama_issues=drama_issues,
        )


def _stage_progress(
    rows: Sequence[VideoShot], jobs: Dict[int, MediaJob], kind: str
) -> VideoStageProgress:
    """只数镜头当前指向的作业；重做前的历史行不再代表这条片子的现状。"""
    progress = VideoStageProgress(total=len(rows))
    for row in rows:
        job_id = row.image_job_id if kind == KIND_IMAGE else row.video_job_id
        job = jobs.get(job_id) if job_id else None
        if job is None:
            continue
        if job.status == JOB_SUCCEEDED:
            progress.succeeded += 1
        elif job.status == JOB_FAILED:
            progress.failed += 1
        elif job.status == JOB_CANCELLED:
            progress.cancelled += 1
        elif job.status == JOB_EXPIRED:
            progress.expired += 1
        elif job.status not in JOB_FINAL_STATES:
            # queued 也算活动：它还在本地等待提交，列表需要继续轮询。
            progress.active += 1
    return progress


def _job_out(job: Optional[MediaJob]) -> Optional[MediaJobOut]:
    """作业行的对外视图：产物只给本站地址，上游那条 24 小时链接不出门。"""
    if job is None:
        return None
    chain = (job.request or {}).get("chain") if job.kind == KIND_VIDEO else None
    chain_wait_shot = None
    if (
        isinstance(chain, dict)
        and chain.get("enabled")
        and job.status not in JOB_FINAL_STATES
    ):
        # 只有还在等的作业才透出：成功/失败后这个数字没有意义，错误原因走 error_msg。
        chain_wait_shot = chain.get("prev_shot_order")
    return MediaJobOut(
        id=job.id,
        kind=job.kind,
        status=job.status,
        model_name=job.model_name,
        url=store.resolve_url(job.rel_path or "") if job.rel_path else "",
        mime=job.mime,
        file_size=job.file_size,
        error_msg=job.error_msg,
        elapsed_ms=job.elapsed_ms,
        chain_wait_shot=chain_wait_shot,
        created_at=job.created_at,
        finished_at=job.finished_at,
    )


def _publish_out(job: Optional[PublishJob]) -> Optional[PublishJobOut]:
    """发布作业的对外视图：成片地址同样只给站内的，rel_path 不出门。"""
    if job is None:
        return None
    raw_progress = (job.request or {}).get("progress")
    progress = (
        PublishJobProgress.model_validate(raw_progress)
        if isinstance(raw_progress, dict)
        else None
    )
    return PublishJobOut(
        id=job.id,
        platform=job.platform,
        channel=job.channel,
        status=job.status,
        url=store.resolve_url(job.rel_path or "") if job.rel_path else "",
        file_size=job.file_size,
        error_msg=job.error_msg,
        elapsed_ms=job.elapsed_ms,
        created_at=job.created_at,
        finished_at=job.finished_at,
        progress=progress,
    )
