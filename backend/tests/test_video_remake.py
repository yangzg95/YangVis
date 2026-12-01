from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.videos import remake


@pytest.mark.parametrize(
    ("total_s", "limit_s", "expected"),
    [
        (12, 15, [12]),
        (16, 15, [8, 8]),
        (16, 30, [16]),
        (31, 30, [16, 15]),
        (45, 15, [15, 15, 15]),
        (60, 30, [30, 30]),
    ],
)
def test_plan_template_segments_is_balanced(total_s, limit_s, expected):
    segments = remake.plan_template_segments(total_s, limit_s)

    assert [item["duration_s"] for item in segments] == expected
    assert segments[0]["start_s"] == 0
    assert [item["start_s"] for item in segments] == [
        sum(expected[:index]) for index in range(len(expected))
    ]
    assert sum(expected) == total_s
    assert min(expected) >= 4
    assert max(expected) <= limit_s


@pytest.mark.parametrize("total_s", [0, 3, 61, 120])
def test_plan_template_segments_rejects_unsupported_total(total_s):
    with pytest.raises(ValueError):
        remake.plan_template_segments(total_s, 30)


def test_cut_template_segment_reencodes_exact_window(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        Path(command[-1]).write_bytes(b"segment")
        return SimpleNamespace(returncode=0, stderr="")

    def fake_store(project_id, path):
        assert project_id == 7
        assert Path(path).read_bytes() == b"segment"
        return SimpleNamespace(rel_path="videos/7/segment.mp4")

    monkeypatch.setattr(remake, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(remake.subprocess, "run", fake_run)
    monkeypatch.setattr(remake.store, "store_file", fake_store)

    result = remake.cut_template_segment(7, source, start_s=16, duration_s=15)

    assert result == "videos/7/segment.mp4"
    command = calls[0]
    assert command[command.index("-ss") + 1] == "16"
    assert command[command.index("-t") + 1] == "15"
    assert command[command.index("-i") + 1] == str(source)
    assert command[command.index("-c:v") + 1] == "libx264"
    assert "-an" in command
    assert "0:a?" not in command
    assert "-c:a" not in command


def test_cut_template_segment_reports_ffmpeg_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(remake, "ffmpeg_exe", lambda: "/bin/ffmpeg")
    monkeypatch.setattr(
        remake.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr="bad video"),
    )

    with pytest.raises(ValueError, match="bad video"):
        remake.cut_template_segment(7, tmp_path / "bad.mp4", start_s=0, duration_s=15)
