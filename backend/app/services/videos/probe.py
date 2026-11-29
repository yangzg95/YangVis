from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

from app.services.publish.composer import ffmpeg_exe

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def probe_video_duration(path: Path) -> int:
    """读取视频时长并向上取整；原片换脸按这个值建立单镜时间轴。"""
    try:
        result = subprocess.run(
            [ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"读取模板视频时长失败：{exc}") from exc
    match = _DURATION_RE.search(result.stderr or "")
    if match is None:
        raise ValueError("读取不到模板视频时长，请确认文件是有效的 MP4 或 WebM")
    hours, minutes, seconds = match.groups()
    total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return max(1, math.ceil(total))
