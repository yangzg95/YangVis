from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.services.videos import hotspot


def test_extract_hotspot_frames_samples_whole_video(tmp_path, monkeypatch):
    source = tmp_path / "hotspot.mp4"
    source.write_bytes(b"video")
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(f"frame-{len(commands)}".encode())
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(hotspot, "probe_video_duration", lambda path: 12)
    monkeypatch.setattr(hotspot, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(hotspot.subprocess, "run", fake_run)

    frames = hotspot.extract_hotspot_frames(source)

    assert [frame.image for frame in frames] == [
        f"frame-{index}".encode() for index in range(1, 9)
    ]
    assert [frame.timestamp_s for frame in frames] == [
        0.75,
        2.25,
        3.75,
        5.25,
        6.75,
        8.25,
        9.75,
        11.25,
    ]
    assert [float(command[command.index("-ss") + 1]) for command in commands] == [
        frame.timestamp_s for frame in frames
    ]
    assert all(command[command.index("-i") + 1] == str(source) for command in commands)
    for command in commands:
        frame_filter = command[command.index("-vf") + 1]
        assert "force_divisible_by" not in frame_filter
        assert "crop=trunc(iw/2)*2:trunc(ih/2)*2" in frame_filter


def test_extract_hotspot_frames_reports_ffmpeg_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(hotspot, "probe_video_duration", lambda path: 10)
    monkeypatch.setattr(hotspot, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(
        hotspot.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr="invalid video"),
    )

    with pytest.raises(ValueError, match="invalid video"):
        hotspot.extract_hotspot_frames(tmp_path / "bad.mp4")


def test_extract_hotspot_frames_rejects_empty_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(hotspot, "probe_video_duration", lambda path: 10)
    monkeypatch.setattr(hotspot, "ffmpeg_exe", lambda: "/bin/ffmpeg")

    def fake_run(command, **kwargs):
        Path(command[-1]).write_bytes(b"")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(hotspot.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="抽帧结果为空"):
        hotspot.extract_hotspot_frames(tmp_path / "empty.mp4")


def test_analyze_hotspot_sends_only_frames_as_data_urls(monkeypatch, tmp_path):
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

    monkeypatch.setattr(
        hotspot,
        "extract_hotspot_frames",
        lambda path: [
            hotspot.HotspotFrame(timestamp_s=1.25, image=b"jpeg-1"),
            hotspot.HotspotFrame(timestamp_s=4.5, image=b"jpeg-2"),
        ],
    )
    monkeypatch.setattr(hotspot, "build_chat_model", build)

    analysis = asyncio.run(
        hotspot.analyze_hotspot(config, tmp_path / "video.mp4", " 换成办公室 ")
    )

    assert analysis == "开场抛冲突，中段推进，结尾回收。"
    assert len(calls) == 1
    assert isinstance(calls[0][0], SystemMessage)
    assert "不要识别或猜测真实人物身份" in calls[0][0].content
    human = calls[0][1]
    assert isinstance(human, HumanMessage)
    assert "换成办公室" in human.content[0]["text"]
    assert human.content[1] == {"type": "text", "text": "第 1 帧｜原片时间 00:01.250"}
    assert human.content[2]["image_url"]["url"] == (
        "data:image/jpeg;base64," + base64.b64encode(b"jpeg-1").decode("ascii")
    )
    assert human.content[3] == {"type": "text", "text": "第 2 帧｜原片时间 00:04.500"}
    assert len(human.content) == 5
    assert all(item["type"] != "video_url" for item in human.content)


def test_analyze_hotspot_requires_vision_before_extracting(monkeypatch, tmp_path):
    config = SimpleNamespace(title="纯文本模型", supports_vision=False)
    monkeypatch.setattr(
        hotspot,
        "extract_hotspot_frames",
        lambda path: pytest.fail("纯文本模型不应先抽帧"),
    )
    with pytest.raises(ValueError, match="图片理解"):
        asyncio.run(hotspot.analyze_hotspot(config, tmp_path / "video.mp4", ""))


def test_analyze_hotspot_rejects_empty_response(monkeypatch, tmp_path):
    config = SimpleNamespace(title="视觉模型", model_name="vision", supports_vision=True)

    class Model:
        async def ainvoke(self, messages):
            return SimpleNamespace(content="  ")

    monkeypatch.setattr(
        hotspot,
        "extract_hotspot_frames",
        lambda path: [hotspot.HotspotFrame(timestamp_s=1.0, image=b"jpeg")],
    )
    monkeypatch.setattr(hotspot, "build_chat_model", lambda *args, **kwargs: Model())
    with pytest.raises(ValueError, match="没有返回热点结构分析"):
        asyncio.run(hotspot.analyze_hotspot(config, tmp_path / "video.mp4", ""))


def test_analyze_hotspot_truncates_cached_analysis(monkeypatch, tmp_path):
    config = SimpleNamespace(title="视觉模型", model_name="vision", supports_vision=True)

    class Model:
        async def ainvoke(self, messages):
            return SimpleNamespace(content="长" * (hotspot.MAX_ANALYSIS_CHARS + 10))

    monkeypatch.setattr(
        hotspot,
        "extract_hotspot_frames",
        lambda path: [hotspot.HotspotFrame(timestamp_s=1.0, image=b"jpeg")],
    )
    monkeypatch.setattr(hotspot, "build_chat_model", lambda *args, **kwargs: Model())
    analysis = asyncio.run(hotspot.analyze_hotspot(config, tmp_path / "video.mp4", ""))
    assert len(analysis) == hotspot.MAX_ANALYSIS_CHARS
