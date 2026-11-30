"""一次性初始化「自然对话」A/B 对照项目：文字群聊版与面对面对话版。

源项目是 ``project 11``。本脚本只复用它的 owner、角色组与渲染基础参数，不修改源项目；
两个新项目都调用 :meth:`VideoService.create_project` 的 ``start_run=False``，因此不会触发
两阶段 LLM 工作流，也不会自动渲染首帧、片段或 TTS。

两版都是 3 镜 × 4 秒：

* A「文字群聊」：人物分别在家看手机、打字和沉默反应，``dialogue`` 全空、TTS 关闭；
  消息写在 ``on_screen_text`` 中，供当前工作台预览/字幕导出及后续聊天 UI 使用。
* B「面对面对话」：同一运维值班室、三人位置固定，双人关系镜头/过肩镜头保留听者；
  前两镜各有两轮短对白，第三镜一句接话后留反应，不做「一句一个单人正面特写」。

当前版本没有逐镜角色参考字段和烧录聊天 UI：这是对照样片的已知边界，不在初始化脚本里
伪造已实现的字段。A 版导出 MP4 前仍需后续覆盖层能力；工作台屏幕文字预览可先校对内容。

用法（在 backend 目录下）::

    $env:PYTHONPATH='.'
    ..\\.venv\\Scripts\\python.exe scripts\\seed_dialogue_comparison.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\seed_dialogue_comparison.py

默认拒绝覆盖同名项目。只有明确要求把本脚本初始化过的项目恢复成这份原稿时，才传
``--refresh``；该选项会整包覆盖同名项目的创作卡、参数与分镜，不碰源项目。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping

from dotenv import load_dotenv

# 与仓库里其他运维脚本不同，这份脚本可直接从仓库根目录用 ``uv run`` 调用；
# 在导入会实例化 Settings 的 app 模块之前，固定加载 backend/.env，而不是依赖调用者 cwd。
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from sqlalchemy import select

from app.database import SessionLocal
from app.models.entities import VideoProject
from app.models.schemas import VideoBrief, VideoShotIn
from app.services.characters.service import CharacterService
from app.services.videos.normalize import spoken_char_count
from app.services.videos.service import VideoService

SOURCE_PROJECT_ID = 11
DURATION_S = 12
SHOT_S = 4
GEN_MODE = "reference"
GROUP_TITLE = "对话对照A·文字群聊"
PERSON_TITLE = "对话对照B·面对面对话"
SEED_MARKER = "dialogue-quality-comparison-v1"
REQUIRED_CHARACTERS = ("老贾", "老林", "田总")
FORBIDDEN = ("阿里云", "微信", "工牌", "胸牌", "姓名牌")

# 沿用原人物库的形象描述。每镜原样复用，避免对照实验又引入换装/换发型变量。
LAOJIA = (
    "27岁男性，清瘦微驼背，利落黑色短发，黑框眼镜，深灰色带领素面短袖Polo衫，"
    "卡其色休闲裤，白色低帮帆布鞋"
)
LAOLIN = (
    "26岁男性，高瘦精干，精致偏分黑色短发，半框眼镜，白色长袖衬衫外搭藏青色修身马甲，"
    "黑色西裤，黑色尖头皮鞋"
)
TIAN = (
    "32岁男性，微胖挺肚，中等身高，后翻黑发，浅蓝色衬衫，米色休闲西裤，"
    "黑色尖头皮鞋，手腕戴金属表带腕表"
)
ALL_ANCHORS = f"{LAOJIA}。{LAOLIN}。{TIAN}。"
NO_READABLE_TEXT = "不生成任何可读文字、聊天气泡、字幕、商标或水印，屏幕只有模糊色光。"
STYLE = {
    "visual_style": "写实都市职场短剧，表演克制，镜头稳定，不使用MV式快速运动或夸张表情",
    "persona": "老贾务实克制，老林积极表现，田总简短拍板；情绪主要通过视线和停顿表达",
    "palette": "低饱和暖灰环境配轻微屏幕冷光，跨镜保持一致",
}

GROUP_ROOM = (
    "深夜家居环境，窗外黑暗，暖色台灯与手机冷光，写实短剧质感；人物位于画面中线偏上，"
    "底部三分之一留空。"
)
PERSON_ROOM = (
    "深夜运维值班室，老贾固定坐画面左侧监控桌前，老林固定站画面中央偏右，"
    "田总固定坐画面右侧；三人左右位置、朝向和视线跨镜连续。背景是三块没有可读文字的"
    "监控屏与柔和顶灯，不出现其他人员、商标或水印。"
)


def _shot(
    *,
    beat_id: str,
    scene: str,
    scene_key: str,
    camera: str,
    action: str,
    dialogue: str,
    on_screen_text: str,
    image_prompt: str,
    video_prompt: str,
) -> Dict[str, Any]:
    return {
        "beat_id": beat_id,
        "duration_s": SHOT_S,
        "scene": scene,
        "scene_key": scene_key,
        "camera": camera,
        "action": action,
        "dialogue": dialogue,
        "on_screen_text": on_screen_text,
        "image_prompt": image_prompt,
        "video_prompt": video_prompt,
        "gen_mode": GEN_MODE,
        "material_ids": [],
    }


GROUP_SHOTS: List[Dict[str, Any]] = [
    _shot(
        beat_id="b1",
        scene="深夜老贾家中书房，他独自坐在书桌前看手机，桌上只有合起的书与台灯。",
        scene_key="老贾家中书房",
        camera="35mm中景，镜头缓慢推近至半身，视线始终落向手机，不切嘴部特写。",
        action="老贾看完升级通知后眉头松开，轻点屏幕并把手机放低，随后安静靠向椅背。",
        dialogue="",
        on_screen_text="系统通知：例行升级完成，服务正常",
        image_prompt=(
            f"{LAOJIA}。{GROUP_ROOM}老贾独自坐在家中书房书桌前，双手拿手机，眉头刚松开，"
            f"双唇自然闭合；桌上只有合起的书与台灯。画面只有老贾，{NO_READABLE_TEXT}"
        ),
        video_prompt=(
            f"{LAOJIA}。老贾低头看手机，眼神从专注转为放松，右手轻点一次屏幕后把手机放低，"
            "再缓慢靠向椅背；镜头轻推至半身，结束在他平静看着手机的姿态。无对白，人物不说话，"
            f"嘴唇保持闭合，没有旁白或任何人声。画面只有老贾，{NO_READABLE_TEXT}"
        ),
    ),
    _shot(
        beat_id="b2",
        scene="深夜老林家中客厅，他独自坐在沙发上，身体前倾，手机停在双手之间。",
        scene_key="老林家中客厅",
        camera="35mm中景侧拍，镜头小幅横移后停住，保留手部打字动作和自然停顿。",
        action="老林迅速打完一条消息，眉毛轻抬、嘴角上扬，随后停手盯住屏幕等回复。",
        dialogue="",
        on_screen_text="老林：我一直盯着，稳定性放心",
        image_prompt=(
            f"{LAOLIN}。{GROUP_ROOM}老林独自坐在家中客厅沙发上，身体前倾，双手握手机，"
            f"嘴角带一点得意但双唇闭合。画面只有老林，{NO_READABLE_TEXT}"
        ),
        video_prompt=(
            f"{LAOLIN}。老林拇指快速点屏幕数次后突然停住，眉毛轻抬、嘴角上扬，再保持看向"
            "屏幕等待回复；镜头从侧面小幅横移半步，结束在他握着手机不动、只听提示音的反应上。"
            f"无对白，人物不说话，嘴唇保持闭合，没有旁白或任何人声。画面只有老林，{NO_READABLE_TEXT}"
        ),
    ),
    _shot(
        beat_id="b3",
        scene="回到老贾家中书房，同一台灯与书桌，老贾仍独自坐在原位置。",
        scene_key="老贾家中书房",
        camera="与第一镜同轴的35mm中景，机位固定，让沉默反应而不是运镜成为重点。",
        action="老贾看到任务指派后停顿半秒，轻敲两下回复，再把手机放到桌上，神情平静。",
        dialogue="",
        on_screen_text="田总：老林来做复盘\n老贾：收到",
        image_prompt=(
            f"{LAOJIA}。{GROUP_ROOM}与第一镜同一书房、同一坐姿和同一台灯方向，老贾独自看着"
            f"手机，表情平静、双唇自然闭合。画面只有老贾，{NO_READABLE_TEXT}"
        ),
        video_prompt=(
            f"{LAOJIA}。老贾看着手机停顿半秒，眼神轻轻移向一侧又回到屏幕，拇指点两下后把"
            "手机平放到桌面；镜头固定，结束在他靠回椅背、没有继续解释的反应上。无对白，人物"
            f"不说话，嘴唇保持闭合，没有旁白或任何人声。画面只有老贾，{NO_READABLE_TEXT}"
        ),
    ),
]

PERSON_SHOTS: List[Dict[str, Any]] = [
    _shot(
        beat_id="b1",
        scene="深夜运维值班室，老贾坐左侧监控桌前，老林站中央偏右，田总坐右侧听着。",
        scene_key="运维值班室",
        camera="35mm眼平中全景三人关系镜头，老贾与老林半身清晰，田总留在右侧，不推嘴部特写。",
        action="老林侧身向老贾简短发问；老贾看过监控屏后转头短答，田总安静听两人说话。",
        dialogue="老林：升级真没影响？\n老贾：嗯，服务正常。",
        on_screen_text="服务正常",
        image_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老林侧身面向老贾，老贾刚转头准备短答，田总看向两人；"
            "三人自然放松，未说话者双唇闭合。35mm眼平中全景，底部三分之一留空。"
        ),
        video_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老林侧头向老贾简短发问后闭口，老贾抬眼看他、轻点一次"
            "头作短答后闭口；田总保持安静倾听，不跟读、不做夸张表情。镜头仅缓慢前推很小幅度，"
            "结束在老林看向老贾、老贾视线回到监控屏的状态。不要切单人特写，未开口者嘴唇闭合。"
        ),
    ),
    _shot(
        beat_id="b2",
        scene="同一运维值班室，从老贾肩后看老林与田总，三人左右位置保持不变。",
        scene_key="运维值班室",
        camera="从老贾左肩后拍过肩双人镜头，老贾肩部在前景，老林居中、田总在右侧。",
        action="老林转向田总抢先接话；田总抬眼看他并点头拍板；老贾留在前景安静听完。",
        dialogue="老林：我一直盯着。\n田总：行，复盘你来做。",
        on_screen_text="复盘交给他",
        image_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老贾左肩虚化在前景，老林从中央偏右转向田总，田总坐在"
            "右侧抬眼回应；老贾只留肩背，其他未说话者双唇闭合。35mm过肩中景，不切嘴部特写。"
        ),
        video_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老林先转向田总短句接话，随即闭口；田总看他、点一次头"
            "并抬手做一次轻微指派动作，短答后闭口；老贾肩背留在前景，安静听完。镜头稳定，结束"
            "在老林接住任务、老贾仍没有插话的状态。未开口者不跟读，不生成额外人物或可读文字。"
        ),
    ),
    _shot(
        beat_id="b3",
        scene="同一运维值班室，从田总一侧看老贾与老林，田总仍在右侧背景。",
        scene_key="运维值班室",
        camera="从田总一侧拍老贾与老林双人中景，田总保留在右侧背景，视线方向承接上一镜。",
        action="老贾把桌上笔记推给老林并平静接话；老林接材料时笑容停一下，随后点头。",
        dialogue="老贾：你来讲，我补充。",
        on_screen_text="你来讲",
        image_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老贾坐在左侧把一本无字笔记推向老林，老林伸手接住，"
            "田总在右侧背景看着两人；老贾神情克制，老林动作有半拍停顿。35mm双人中景，"
            "画面保留听者，不使用单人正面嘴部特写。"
        ),
        video_prompt=(
            f"{ALL_ANCHORS}{PERSON_ROOM}老贾把笔记推到老林手边并简短说一句话，随后闭口；老林"
            "接住材料时笑容停顿半拍，再点头但不说话；田总安静看向两人。镜头稳定，结束在老贾"
            "靠回椅背、老林低头看笔记的反应上。未开口者嘴唇闭合，不生成额外人物或可读文字。"
        ),
    ),
]

GROUP_SCRIPT = (
    "【纯文字群聊，不配人物口播】\n"
    "系统通知：例行升级完成，服务正常\n"
    "老林：我一直盯着，稳定性放心\n"
    "田总：老林来做复盘\n"
    "老贾：收到"
)
PERSON_SCRIPT = "\n".join(shot["dialogue"] for shot in PERSON_SHOTS if shot["dialogue"])

SHOT_FIELDS = (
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


class SeedError(RuntimeError):
    """初始化过程中的可预期失败。"""


def _story(cast: Mapping[str, str], *, in_person: bool) -> Dict[str, Any]:
    location = "同一值班室里的当面接话" if in_person else "深夜群聊里的文字表现"
    return {
        "logline": f"服务升级实际正常，老林却在{location}中抢先把保障功劳揽到自己身上。",
        "relationships": ["老贾负责实际排查，老林擅长表现，田总负责分配复盘任务"],
        "conflict": {
            "party_ids": [cast["老贾"], cast["老林"]],
            "stake": "谁真正确认过服务状态，以及谁应该负责复盘",
            "turn": "老林抢先表现后，田总直接把复盘任务交给他",
            "outcome": "老贾不拆穿，把讲解机会留给老林",
        },
        "cast_goals": [
            {"character_id": cast["老贾"], "want": "确认服务正常并让事实自己说话", "obstacle": "老林抢先包装贡献"},
            {"character_id": cast["老林"], "want": "让田总看到自己的积极性", "obstacle": "实际排查由老贾完成"},
            {"character_id": cast["田总"], "want": "尽快明确复盘负责人", "obstacle": "只看到老林的积极表态"},
        ],
        "beats": [
            {
                "id": "b1",
                "title": "确认正常",
                "goal": "交代服务升级结果",
                "turn": "老林关注表现机会",
                "outcome": "老贾确认服务正常",
                "party_ids": [cast["老贾"], cast["老林"]],
                "duration_s": SHOT_S,
            },
            {
                "id": "b2",
                "title": "抢先表现",
                "goal": "老林把持续保障说成自己的贡献",
                "turn": "田总直接拍板",
                "outcome": "复盘任务交给老林",
                "party_ids": [cast["老林"], cast["田总"]],
                "duration_s": SHOT_S,
            },
            {
                "id": "b3",
                "title": "平静接住",
                "goal": "老贾不拆穿并留下反应",
                "turn": "讲解机会真正落到老林手上",
                "outcome": "老林接材料，老贾不再解释",
                "party_ids": [cast["老贾"], cast["老林"]],
                "duration_s": SHOT_S,
            },
        ],
        "shot_beats": ["b1", "b2", "b3"],
    }


def _brief(cast: Mapping[str, str], *, in_person: bool) -> Dict[str, Any]:
    return {
        "mode": "drama",
        "story": _story(cast, in_person=in_person),
        "hook_type": "冲突",
        "hook": "服务明明没事，为什么汇报的人先有了事？",
        "audience": "熟悉职场汇报与抢功情境的观众",
        "goal": "对照两种对话呈现方式，判断哪一种更像正常交流",
        "structure": ["确认正常", "抢先表现", "任务落地"],
        "duration_s": DURATION_S,
        "risk_notes": "角色与公司均虚构，不出现真实机构、品牌、可读屏幕文字或证件信息",
    }


def _params(source: VideoProject, *, in_person: bool) -> Dict[str, Any]:
    params = dict(source.params or {})
    params.update(
        generate_audio=False,
        chain_clips=False,
        tts_enabled=in_person,
        tts_speed=1.0,
    )
    return params


def _project_data(source: VideoProject, cast: Mapping[str, str], *, in_person: bool) -> Dict[str, Any]:
    mode = "in_person" if in_person else "group_chat"
    title = PERSON_TITLE if in_person else GROUP_TITLE
    shots = PERSON_SHOTS if in_person else GROUP_SHOTS
    return {
        "title": title,
        "platform": source.platform,
        "idea": (
            "同一冲突的自然对话对照样片：服务升级正常，老林抢先表现，田总把复盘交给老林，"
            f"老贾不拆穿。本版采用{mode}。"
        ),
        "duration_s": DURATION_S,
        "requirement": (
            f"{SEED_MARKER}；conversation_mode={mode}；保留人工12秒分镜，"
            "不要按口播字数填满镜头，不要自动发起渲染"
        ),
        "style": dict(source.style or STYLE) or dict(STYLE),
        "params": _params(source, in_person=in_person),
        "character_ids": [cast[name] for name in REQUIRED_CHARACTERS],
        "mode": "drama",
        "story": _story(cast, in_person=in_person),
        "brief": _brief(cast, in_person=in_person),
        "script": PERSON_SCRIPT if in_person else GROUP_SCRIPT,
        "publish": {
            "title_candidates": [title],
            "tags": ["对话实验", "职场短剧", "群聊" if not in_person else "对手戏"],
            "cover_prompt": "写实短剧三人关系画面，人物位置清楚，表情克制，无可读文字",
        },
        "shots": shots,
        "shot_beats": [shot["beat_id"] for shot in shots],
    }


def _validate_static() -> None:
    for in_person, shots in ((False, GROUP_SHOTS), (True, PERSON_SHOTS)):
        label = "B面对面对话" if in_person else "A文字群聊"
        if len(shots) != 3 or sum(shot["duration_s"] for shot in shots) != DURATION_S:
            raise SeedError(f"{label}：镜头数或总时长不符")
        for index, shot in enumerate(shots, start=1):
            VideoShotIn(**{key: shot[key] for key in SHOT_FIELDS})
            if shot["duration_s"] != SHOT_S or shot["gen_mode"] != GEN_MODE:
                raise SeedError(f"{label}镜{index}：时长或生成方式不符")
            if len(str(shot["image_prompt"])) > 1024 or len(str(shot["video_prompt"])) > 1024:
                raise SeedError(f"{label}镜{index}：提示词超过1024字")
            for word in FORBIDDEN:
                if word in str(shot):
                    raise SeedError(f"{label}镜{index}：命中红线词{word!r}")
            chars = spoken_char_count(shot["dialogue"])
            if chars > SHOT_S * 4.2:
                raise SeedError(f"{label}镜{index}：{chars}字对白放不进自然语速槽位")
            if in_person:
                if not shot["dialogue"]:
                    raise SeedError(f"{label}镜{index}：面对面对话版缺少对白")
                if index < 3 and len(shot["dialogue"].splitlines()) < 2:
                    raise SeedError(f"{label}镜{index}：前两镜必须保留同镜多轮对话")
            else:
                if shot["dialogue"] or not shot["on_screen_text"]:
                    raise SeedError(f"{label}镜{index}：群聊版必须无口播且有文字消息")
                if "嘴唇保持闭合" not in shot["video_prompt"]:
                    raise SeedError(f"{label}镜{index}：缺少闭口约束")


def _source_and_cast(db, source_id: int) -> tuple[VideoProject, Dict[str, str]]:
    source = db.get(VideoProject, source_id)
    if source is None:
        raise SeedError(f"源项目 {source_id} 不存在；可用 --source-project-id 指定实际项目")
    raw_ids = [str(item) for item in (source.character_ids or [])]
    rows = CharacterService(db, source.owner_id).characters_for(raw_ids)
    cast: Dict[str, str] = {}
    for character_id in raw_ids:
        row = rows.get(character_id)
        if row is not None and row.name in REQUIRED_CHARACTERS:
            cast[row.name] = character_id
    missing = [name for name in REQUIRED_CHARACTERS if name not in cast]
    if missing:
        raise SeedError(f"源项目角色组缺少：{'、'.join(missing)}")
    unavailable = [
        name for name in REQUIRED_CHARACTERS if not str(rows[cast[name]].asset_id or "").strip()
    ]
    if unavailable:
        raise SeedError(f"以下角色没有方舟人像素材 ID，不能按本对照稿走 reference：{'、'.join(unavailable)}")
    return source, cast


def _save_variant(
    db,
    source: VideoProject,
    cast: Mapping[str, str],
    *,
    in_person: bool,
    refresh: bool,
) -> VideoProject:
    data = _project_data(source, cast, in_person=in_person)
    service = VideoService(db, source.owner_id)
    existing = db.scalar(
        select(VideoProject).where(
            VideoProject.owner_id == source.owner_id,
            VideoProject.title == data["title"],
        )
    )
    if existing is not None and not refresh:
        raise SeedError(f"同名项目已存在 id={existing.id}《{existing.title}》；不覆盖，若确认重置请传 --refresh")
    if existing is not None and SEED_MARKER not in str(existing.requirement or ""):
        raise SeedError(f"同名项目 id={existing.id} 不是本脚本初始化的项目，拒绝 --refresh 覆盖")

    created = existing is None
    project = (
        service.create_project(
            title=data["title"],
            platform=data["platform"],
            idea=data["idea"],
            duration_s=data["duration_s"],
            requirement=data["requirement"],
            style=data["style"],
            params=data["params"],
            character_ids=data["character_ids"],
            mode="drama",
            story=data["story"],
            creation_mode="idea",
            start_run=False,
        )
        if created
        else existing
    )
    try:
        service.update_project(
            project.id,
            title=data["title"],
            idea=data["idea"],
            requirement=data["requirement"],
            brief=data["brief"],
            script=data["script"],
            style=data["style"],
            params=data["params"],
            publish=data["publish"],
            character_ids=data["character_ids"],
        )
        payload = [{key: shot[key] for key in SHOT_FIELDS} for shot in data["shots"]]
        saved = service.save_shots(project.id, payload, shot_beats=data["shot_beats"])
        rows = service.shots_of(project.id)
        if len(rows) != 3 or sum(row.duration_s for row in rows) != DURATION_S:
            raise SeedError(f"项目 {project.id} 回读镜头数或总时长错误")
        return saved
    except Exception:
        # 新建项目在写入分镜失败时不留半截；已有项目已经 commit 的字段无法靠 rollback
        # 回到旧稿，因此 refresh 必须显式传入，并在错误里保留项目 id 供人工检查。
        if created:
            try:
                service.delete_project(project.id)
            except Exception as cleanup_error:  # noqa: BLE001 - 把原错与清理错都暴露
                raise SeedError(f"写入失败且新项目 {project.id} 清理失败：{cleanup_error}") from cleanup_error
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化文字群聊/面对面对话两版12秒对照项目")
    parser.add_argument("--source-project-id", type=int, default=SOURCE_PROJECT_ID)
    parser.add_argument("--dry-run", action="store_true", help="只校验并打印脚本，不连接数据库、不写项目")
    parser.add_argument("--check-source", action="store_true", help="只读回源项目与角色素材，不创建项目")
    parser.add_argument("--refresh", action="store_true", help="显式整包重置本脚本创建过的同名项目")
    args = parser.parse_args()

    _validate_static()
    print(f"[check] 两版静态校验通过：各3镜 / {DURATION_S}秒 / reference")
    for label, shots in (("A文字群聊", GROUP_SHOTS), ("B面对面对话", PERSON_SHOTS)):
        for index, shot in enumerate(shots, start=1):
            dialogue = shot["dialogue"].replace("\n", " / ") or "（无口播）"
            screen = shot["on_screen_text"].replace("\n", " / ")
            print(f"  {label} 镜{index} {shot['duration_s']}s｜{dialogue}｜屏字：{screen}")
    if args.dry_run:
        print("[dry-run] 未连接数据库、未创建项目、未触发模型或渲染")
        return

    with SessionLocal() as db:
        source, cast = _source_and_cast(db, args.source_project_id)
        print(
            f"[source] 项目 {source.id}《{source.title}》owner={source.owner_id} "
            f"角色={cast}；源项目保持不变"
        )
        if args.check_source:
            print("[check-source] 源项目与三个人像素材校验通过；未创建或修改任何项目")
            return
        for in_person in (False, True):
            project = _save_variant(db, source, cast, in_person=in_person, refresh=args.refresh)
            mode = "in_person" if in_person else "group_chat"
            print(
                f"[done] id={project.id}《{project.title}》mode={mode} "
                f"tts={project.params.get('tts_enabled')} shots=3 duration={DURATION_S}s"
            )
        print("[next] 仅初始化完成：未调用LLM、未渲首帧/片段、未合成TTS；请在短视频工作台打开上述项目ID")


if __name__ == "__main__":
    try:
        main()
    except SeedError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
