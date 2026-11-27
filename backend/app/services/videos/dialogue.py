"""镜头台词的对白解析：把「角色名：台词」拆成带说话人的轮次。

角色音色不另开表列存进镜头：说话人约定直接写在 ``video_shot.dialogue`` 文本里
（``林小夏：你好``），模型产出、MCP 写入、手工编辑走同一个通道，零 DDL。这一层
只负责把文本拆成轮次、把角色名映射成人物库角色的专属音色；怎么念是 TTS 客户端
与发布作业的事。

两种严格度刻意分开：

* :func:`parse_dialogue_turns` 是**严格**口径：前缀名必须命中本项目角色组（或显式
  旁白条目）才算说话人，认不出的前缀整行按旁白保留——绝不能因为文本里恰好有个
  冒号就把用户的台词切掉一截送进 TTS。
* :func:`strip_speaker_labels` 是**宽松**口径：不认识角色也把 ``xxx：`` 前缀摘掉，
  只给字数估算与字幕导出这种「前缀本来就不该被念出来/显示出来」的场景用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

# 一行的形状：「名字：正文」。名字限 32 字且自身不含冒号，避免把长句的第一个冒号
# 误当说话人分隔；正文为空时不成立，整行仍按旁白处理。
_SPEAKER_RE = re.compile(r"^\s*([^：:]{1,32}?)[：:]\s*(.+?)\s*$")

# 显式旁白条目：模型偶尔会把解说也写成带前缀的行，这些前缀要摘掉、音色走项目默认。
NARRATOR_LABELS = frozenset({"旁白", "解说", "画外音", "叙述者", "旁白音"})


@dataclass(frozen=True)
class DialogueTurn:
    """一轮台词：``speaker`` 为 ``None`` 表示旁白（项目统一音色）。"""

    speaker: Optional[str]
    text: str


def parse_dialogue_turns(
    text: str, named_speakers: Optional[Mapping[str, str]] = None
) -> Sequence[DialogueTurn]:
    """把一段镜头台词拆成轮次。

    ``named_speakers`` 是 ``{角色名: 音色 ID}``：命中的名字产出带说话人的轮次
    （音色可能是空串，表示该角色没配专属音色、运行时退回项目默认）；名字在
    :data:`NARRATOR_LABELS` 里产出旁白轮次；其余行（包括认不出前缀的行）整体
    按旁白处理。空行跳过，空文本返回空列表。
    """
    speakers = named_speakers or {}
    turns: list[DialogueTurn] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _SPEAKER_RE.match(line)
        if match:
            name = match.group(1).strip()
            body = match.group(2).strip()
            if body and name in speakers:
                turns.append(DialogueTurn(speaker=name, text=body))
                continue
            if body and name in NARRATOR_LABELS:
                turns.append(DialogueTurn(speaker=None, text=body))
                continue
        turns.append(DialogueTurn(speaker=None, text=line))
    return turns


def strip_speaker_labels(text: str) -> str:
    """宽松摘掉每行的说话人前缀，返回纯台词文本（行序保留，空行丢掉）。

    用于口播字数估算和字幕导出：这些场景里「林小夏：」本来就不算发音内容。
    TTS 合成不要用它——严格解析在 :func:`parse_dialogue_turns`。
    """
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _SPEAKER_RE.match(line)
        if match and match.group(2).strip():
            lines.append(match.group(2).strip())
        else:
            lines.append(line)
    return "\n".join(lines)
