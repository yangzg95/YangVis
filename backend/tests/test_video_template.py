from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.services.videos import template


def test_extract_template_frames_samples_whole_video(tmp_path, monkeypatch):
    source = tmp_path / "template.mp4"
    source.write_bytes(b"video")
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(f"frame-{len(commands)}".encode())
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(template, "probe_video_duration", lambda path: 12)
    monkeypatch.setattr(template, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(template.subprocess, "run", fake_run)

    frames = template.extract_template_frames(source)

    assert frames == [f"frame-{index}".encode() for index in range(1, 5)]
    assert [float(command[command.index("-ss") + 1]) for command in commands] == [
        1.5,
        4.5,
        7.5,
        10.5,
    ]
    assert all("-update" in command and command[-1].endswith(".jpg") for command in commands)
    assert all(command[command.index("-i") + 1] == str(source) for command in commands)


def test_extract_template_frames_reports_ffmpeg_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(template, "probe_video_duration", lambda path: 10)
    monkeypatch.setattr(template, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(
        template.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr="invalid video"),
    )

    with pytest.raises(ValueError, match="invalid video"):
        template.extract_template_frames(tmp_path / "bad.mp4")


def test_extract_template_frames_rejects_empty_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(template, "probe_video_duration", lambda path: 10)
    monkeypatch.setattr(template, "ffmpeg_exe", lambda: "/bin/ffmpeg")

    def fake_run(command, **kwargs):
        Path(command[-1]).write_bytes(b"")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(template.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="抽帧结果为空"):
        template.extract_template_frames(tmp_path / "empty.mp4")


def test_analyze_template_sends_frames_as_data_urls(monkeypatch, tmp_path):
    config = SimpleNamespace(title="视觉模型", model_name="vision", supports_vision=True)
    calls = []

    class Model:
        async def ainvoke(self, messages):
            calls.append(messages)
            return SimpleNamespace(content="开场抛冲突，中段推进，结尾回收。")

    def build(config_arg, **kwargs):
        assert config_arg is config
        assert kwargs == {"temperature": None, "timeout": 120}
        return Model()

    monkeypatch.setattr(template, "extract_template_frames", lambda path: [b"jpeg-1", b"jpeg-2"])
    monkeypatch.setattr(template, "build_chat_model", build)

    analysis = asyncio.run(template.analyze_template(config, tmp_path / "video.mp4", " 换人物 "))

    assert analysis == "开场抛冲突，中段推进，结尾回收。"
    assert len(calls) == 1
    assert isinstance(calls[0][0], SystemMessage)
    human = calls[0][1]
    assert isinstance(human, HumanMessage)
    assert "换人物" in human.content[0]["text"]
    assert human.content[1]["image_url"]["url"] == (
        "data:image/jpeg;base64," + base64.b64encode(b"jpeg-1").decode("ascii")
    )
    assert len(human.content) == 3


def test_analyze_template_requires_vision_before_extracting(monkeypatch, tmp_path):
    config = SimpleNamespace(title="纯文本模型", supports_vision=False)
    monkeypatch.setattr(
        template,
        "extract_template_frames",
        lambda path: pytest.fail("纯文本模型不应先抽帧"),
    )
    with pytest.raises(ValueError, match="图片理解"):
        asyncio.run(template.analyze_template(config, tmp_path / "video.mp4", ""))


def test_analyze_template_rejects_empty_response(monkeypatch, tmp_path):
    config = SimpleNamespace(title="视觉模型", model_name="vision", supports_vision=True)

    class Model:
        async def ainvoke(self, messages):
            return SimpleNamespace(content="  ")

    monkeypatch.setattr(template, "extract_template_frames", lambda path: [b"jpeg"])
    monkeypatch.setattr(template, "build_chat_model", lambda *args, **kwargs: Model())
    with pytest.raises(ValueError, match="没有返回模板分析"):
        asyncio.run(template.analyze_template(config, tmp_path / "video.mp4", ""))


def test_analyze_template_truncates_cached_analysis(monkeypatch, tmp_path):
    config = SimpleNamespace(title="视觉模型", model_name="vision", supports_vision=True)

    class Model:
        async def ainvoke(self, messages):
            return SimpleNamespace(content="长" * (template.MAX_ANALYSIS_CHARS + 10))

    monkeypatch.setattr(template, "extract_template_frames", lambda path: [b"jpeg"])
    monkeypatch.setattr(template, "build_chat_model", lambda *args, **kwargs: Model())
    analysis = asyncio.run(template.analyze_template(config, tmp_path / "video.mp4", ""))
    assert len(analysis) == template.MAX_ANALYSIS_CHARS
