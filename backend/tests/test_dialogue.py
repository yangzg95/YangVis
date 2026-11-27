"""对白解析：把「角色名：台词」拆成带说话人的轮次。

严格口径（命中本项目角色才算说话人）与宽松口径（摘前缀给字数/字幕用）分开测：
TTS 合成走严格口径，绝不能把含冒号的旁白切掉一截。
"""
from __future__ import annotations

from app.services.videos.dialogue import (
    NARRATOR_LABELS,
    DialogueTurn,
    parse_dialogue_turns,
    strip_speaker_labels,
)


def test_named_speaker_turn_uses_full_width_and_half_width_colon():
    turns = parse_dialogue_turns(
        "林小夏：你好呀\n陈默: 嗯，我知道了",
        {"林小夏": "zh_female_x", "陈默": "zh_male_y"},
    )

    assert [(t.speaker, t.text) for t in turns] == [
        ("林小夏", "你好呀"),
        ("陈默", "嗯，我知道了"),
    ]


def test_multiple_turns_in_one_shot_keep_order_and_blanks_dropped():
    turns = parse_dialogue_turns(
        "林小夏：走吗？\n\n陈默：等一下。\n林小夏：快点。",
        {"林小夏": "v1", "陈默": "v2"},
    )

    assert [t.speaker for t in turns] == ["林小夏", "陈默", "林小夏"]
    assert [t.text for t in turns] == ["走吗？", "等一下。", "快点。"]


def test_unknown_prefix_is_whole_narration_line_not_a_speaker():
    """认不出的名字不能切：含冒号的旁白要整句保留，严格口径只认本项目角色。"""
    turns = parse_dialogue_turns("注意：这个细节很关键", {"林小夏": "v1"})

    assert len(turns) == 1
    assert turns[0].speaker is None
    assert turns[0].text == "注意：这个细节很关键"


def test_narrator_labels_become_unspoken_turns_without_prefix_text():
    for label in NARRATOR_LABELS:
        turns = parse_dialogue_turns(f"{label}：时间来到第三天", {"林小夏": "v1"})
        assert turns == [DialogueTurn(speaker=None, text="时间来到第三天")]


def test_plain_lines_and_empty_text_are_narration():
    assert parse_dialogue_turns("一句没有前缀的旁白", {"林小夏": "v1"})[0].speaker is None
    assert parse_dialogue_turns("", {"林小夏": "v1"}) == []
    assert parse_dialogue_turns("   \n\t", {}) == []


def test_speaker_with_empty_body_falls_back_to_whole_line():
    """冒号后没有正文时不成立，整行按旁白处理，不制造空台词。"""
    turns = parse_dialogue_turns("林小夏：", {"林小夏": "v1"})

    assert len(turns) == 1
    assert turns[0].speaker is None
    assert turns[0].text == "林小夏："


def test_strip_speaker_labels_is_loose_and_keeps_newline_order():
    text = "林小夏：你好\n旁白：天亮了\n注意：别迟到"
    assert strip_speaker_labels(text) == "你好\n天亮了\n别迟到"


def test_strip_speaker_labels_leaves_plain_text_untouched():
    assert strip_speaker_labels("普通旁白，没有前缀") == "普通旁白，没有前缀"
    assert strip_speaker_labels("") == ""
