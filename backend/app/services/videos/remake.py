"""模板直接重制的本地时间分段；不经过对话模型，也不产生可编辑剧情节拍。"""
from __future__ import annotations

import math
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List

from app.services.media import store
from app.services.publish.composer import ffmpeg_exe

DIRECT_TEMPLATE_MAX_S = 60


def plan_template_segments(total_s: int, segment_limit_s: int) -> List[Dict[str, int]]:
    """用最少段数均分整数时间轴，避免末段掉到模型最短时长以下。"""
    if total_s < 4:
        raise ValueError("直接重制模板至少 4 秒，请先补足视频")
    if total_s > DIRECT_TEMPLATE_MAX_S:
        raise ValueError(
            f"直接重制首版最长支持 {DIRECT_TEMPLATE_MAX_S} 秒，请先截短模板"
        )
    if segment_limit_s < 4:
        raise ValueError("视频模型的参考视频时长上限配置不合法")
    count = max(1, math.ceil(total_s / segment_limit_s))
    base, remainder = divmod(total_s, count)
    durations = [base + (1 if index < remainder else 0) for index in range(count)]
    if min(durations) < 4 or max(durations) > segment_limit_s:
        raise ValueError("模板时长无法切成合法的视频任务，请先截成更规则的片段")
    segments: List[Dict[str, int]] = []
    cursor = 0
    for duration in durations:
        segments.append({"start_s": cursor, "duration_s": duration})
        cursor += duration
    return segments


def cut_template_segment(
    project_id: int, source: Path, *, start_s: int, duration_s: int
) -> str:
    """重编码出一条边界准确的 MP4，再移入该项目自己的媒体目录。"""
    with tempfile.TemporaryDirectory(prefix="yangvis-remake-") as directory:
        output = Path(directory) / "segment.mp4"
        try:
            result = subprocess.run(
                [
                    ffmpeg_exe(),
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    str(start_s),
                    "-i",
                    str(source),
                    "-t",
                    str(duration_s),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    str(output),
                ],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"模板自动分段失败：{exc}") from exc
        if result.returncode != 0 or not output.is_file():
            detail = (result.stderr or "").strip()[-300:]
            raise ValueError(f"模板自动分段失败：{detail or '未生成有效片段'}")
        try:
            return store.store_file(project_id, output).rel_path
        except ValueError as exc:
            raise ValueError(f"模板分段保存失败：{exc}") from exc
