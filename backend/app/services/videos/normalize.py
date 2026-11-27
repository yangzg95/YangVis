"""分镜模型输出的清洗：把 JSON 里那一堆形状不受控的东西变成镜头行认得的字段。

为什么单独成模块而不是塞在 service 里：这一层的规则全是「模型可能怎么不守规矩」
——时长写成 "5秒"、shots 不是数组、提示词是一整段没有切分。这些与项目的存取无关，
改它的理由（模型换了一族、输出契约加一个字段）也不一样。

这里**不做**的是补内容：某一镜缺 image_prompt 就留空，由渲染入队那一步整批拒绝
（见 :meth:`VideoService.render_frames`），而不是替模型编一句。编出来的提示词
会烧掉一次额度，还把「模型没写」这件事藏进了产物里。
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional

from app.services.videos.dialogue import strip_speaker_labels

# 一镜最多这么多条：模型给超了是它没数过镜数，留着后面的镜头既挤掉前面的排序，
# 又让用户以为分镜就是这么多。
MAX_SHOTS_FROM_MODEL = 40

# 镜头时长的落地区间，取自方舟 2.0 系的 duration 窗口。seedance 2.5 能到 30 秒，
# 按低的那一档约束总不会错：模型多给了就裁，用户在工作台里手动加宽就行。
# 落在这里而不是 service 里：下面按台词长度重算时长用的是同一个上限，两处一份数。
SHOT_MIN_S = 4
SHOT_MAX_S = 15

# 中文口播语速（字/秒），与分镜师提示词里那条换算同一口径。
DIALOGUE_CPS = 4.5
# 配音可接受的提速上限：自然时长除以它就是这一镜最少要多少秒。这一档比合成侧的
# 闸门（``settings.TTS_MAX_ATEMPO``，现值 1.6）紧：那边是「还能听」的下限，
# 这里是「还像人说话」的下限，落库时按后者留余量，用户在工作台里再改宽是他的事。
VOICE_MAX_TEMPO = 1.3
# 目标槽位相对自然口播时长留的余量：台词说完后只留这一档呼吸口，压掉长篇静帧尾巴。
# 成片「节奏慢」的主要来源不是语速，而是槽位比台词长出一大截、后半段静音＋静帧。
DIALOGUE_SLOT_HEADROOM = 1.12

# 标点不占发音时间，但按字符数算语速时它们会被当成字，所以先摘掉。
_NON_SPEECH_RE = re.compile(r"[\s,.;:!?'\"，。、；：！？「」『』“”‘’（）()【】《》\-—~·]")

# 场景标识里的空白没有语义：模型偶尔写出「办公室 工位」（多空格）或全角空格，
# 而链式衔接是逐字相等比较，一个空格之差就接不上尾帧。
_WHITESPACE_RE = re.compile(r"\s+")


def spoken_char_count(text: str) -> int:
    """这一句真要念出来的字数：空白与标点不算，说话人前缀（``林小夏：``）也不算。"""
    return len(_NON_SPEECH_RE.sub("", strip_speaker_labels(text)))


def fit_duration_s(dialogue: str, duration_s: int) -> int:
    """按台词把镜头时长双向收口到口播节奏，落进 4-15 秒的硬区间。

    分镜师给的字数与秒数经常对不上（它不会数自己的字），两个方向都在这里修掉：

    * 台词念不完（槽位比自然口播时长短到要超速）就**抬**到最低可接受秒数，不然合成
      侧要么把人声加速到听感上限之外、要么直接失败——那是用户点「成片」之后才炸的错；
    * 台词撑不起模型给的长槽位就**压**到自然口播时长加一档呼吸余量：成片「节奏慢」
      的主因就是这类镜头后半段的静音＋静帧，留白不该默认留十几秒。

    只作用于模型产出的落库环节；工作台手改的镜头只走 ``clamp_shot_duration``，
    用户亲手定的秒数不被代码剪。无台词的纯空镜原样返回，4-8 秒是提示词侧的约定。
    """
    chars = spoken_char_count(dialogue)
    if not chars:
        return duration_s
    natural_s = chars / DIALOGUE_CPS
    minimum_s = math.ceil(natural_s / VOICE_MAX_TEMPO)
    target_s = math.ceil(natural_s * DIALOGUE_SLOT_HEADROOM)
    # 先保底能念完（抬），再向口播时长收口（压），最后夹进生成端硬区间。
    fitted = min(max(int(duration_s), minimum_s), target_s)
    return max(SHOT_MIN_S, min(SHOT_MAX_S, fitted))


def clamp_shot_duration(seconds: Any) -> int:
    """落库的最终时长区间：与 ``VideoService.save_shots`` 同一把尺子。

    体检报告要按落库后的值说话，不能只算 ``fit_duration_s``——模型给一镜 20 秒
    且没有台词时，台词换算不抬时长，但落库仍会被夹到 15。
    """
    return max(SHOT_MIN_S, min(SHOT_MAX_S, int(seconds)))


def text_of(value: Any, limit: int) -> str:
    """把任意值收成一段字符串：``None`` 变空串，数字转字符串，最后按列宽裁。

    模型的字段值经常是 ``None``、数字、或者一段带首尾空行的文本；直接进 ORM 的
    String 列会撞上 MySQL 的「Data too long」那类错，而那时报错点在写入侧，
    跟真正写坏的字段已经隔了好几步。
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return value.strip()[:limit]


def normalize_scene_key(value: Any) -> str:
    """场景标识归一：裁到列宽后，把所有连续空白（含全角空格、换行）折成一个半角空格。

    链式衔接只认逐字相等的字符串，模型在第 2 镜把「办公室工位」写成「办公室 工位」
    就会静默失去尾帧衔接；空白不带语义，落库前统一折叠比提示词里叮嘱更可靠。
    """
    return _WHITESPACE_RE.sub(" ", text_of(value, 64)).strip()


def _duration_of(value: Any) -> int:
    """时长取整数秒：``"5秒"``、``5.0``、``"5"`` 都要能落下来。"""
    if isinstance(value, bool):
        return 5
    if isinstance(value, (int, float)):
        return int(value)
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return int(digits) if digits else 5


def _raw_shot_items(raw: Any) -> List[Any]:
    """取出模型产物里的镜头数组，套了一层 ``{"shots": {...}}`` 就解开。

    不认识的非数组形状（模型把分镜写成 markdown 表格）一律返回空列表，让调用方
    按「一镜都没有」处理——那是一次明确的失败，比拿半截结构往下走强。
    """
    if isinstance(raw, dict):
        raw = raw.get("shots")
    if not isinstance(raw, list):
        return []
    return list(raw[:MAX_SHOTS_FROM_MODEL])


def _shot_from_item(item: Any) -> Optional[Dict[str, Any]]:
    """一行原始镜头 → 落库字典；不是对象或没有首帧提示词就返回 ``None``。

    一镜只有画面没有提示词，等于这一镜无法渲染；这种行留着就是列表里一个永远
    点不亮的格子，所以在这里就丢掉，也不替模型编一句。
    """
    if not isinstance(item, dict):
        return None
    image_prompt = text_of(item.get("image_prompt"), 1024)
    if not image_prompt:
        return None
    dialogue = text_of(item.get("dialogue"), 512)
    return {
        "duration_s": fit_duration_s(dialogue, _duration_of(item.get("duration_s"))),
        "scene": text_of(item.get("scene"), 512),
        # 场景标识：链式衔接靠它判断相邻两镜是不是同一个场景。
        "scene_key": normalize_scene_key(item.get("scene_key")),
        "camera": text_of(item.get("camera"), 256),
        "action": text_of(item.get("action"), 256),
        "dialogue": dialogue,
        "on_screen_text": text_of(item.get("on_screen_text"), 256),
        "image_prompt": image_prompt,
        "video_prompt": text_of(item.get("video_prompt"), 1024),
        "gen_mode": text_of(item.get("gen_mode"), 24),
    }


def shots_from_model(raw: Any) -> List[Dict[str, Any]]:
    """把 ``shots`` 数组变成 :class:`VideoShotIn` 收得下的字典列表。"""
    shots: List[Dict[str, Any]] = []
    for item in _raw_shot_items(raw):
        shot = _shot_from_item(item)
        if shot is not None:
            shots.append(shot)
    return shots


def checkup_from_model(raw_script: Any, target_s: Optional[int]) -> Dict[str, Any]:
    """从分镜步的**原始产物**推一份落库体检（纯函数，读侧按运行快照现算，不另存）。

    报告三件清洗层替模型做的决定：分镜合计与创作卡总时长差多少、哪些镜的时长被
    自动抬过或夹过、模型给的哪几镜因缺首帧提示词被丢。``idx`` 按落库后的序号
    （被丢掉的行不占号），与工作台镜号、``save_shots`` 的 ``sort_order`` 同口径。
    """
    adjusted: List[Dict[str, int]] = []
    total_s = 0
    dropped = 0
    order = 0
    for item in _raw_shot_items(raw_script):
        if not isinstance(item, dict):
            dropped += 1
            continue
        image_prompt = text_of(item.get("image_prompt"), 1024)
        if not image_prompt:
            dropped += 1
            continue
        order += 1
        dialogue = text_of(item.get("dialogue"), 512)
        raw_seconds = _duration_of(item.get("duration_s"))
        # 与落库路径同一套换算：先按台词抬时长，再夹进 4-15 的硬区间。
        landed = clamp_shot_duration(fit_duration_s(dialogue, raw_seconds))
        total_s += landed
        if landed != raw_seconds:
            adjusted.append({"idx": order, "raw_s": raw_seconds, "duration_s": landed})
    return {
        "target_s": target_s,
        "total_s": total_s,
        "delta_s": None if target_s is None else total_s - target_s,
        "adjusted": adjusted,
        "dropped_shots": dropped,
    }
