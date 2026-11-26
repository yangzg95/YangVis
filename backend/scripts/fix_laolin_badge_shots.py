"""一次性运维：清理 project 8 分镜里残留的「工牌」描述。

背景：老林形象图已换成无工牌版（fix_laolin_badge.py），但换图前生成的分镜
提示词仍写着工牌——参考图无工牌、文字却要求画工牌，模型要么硬画出工牌再撞
方舟 ``PrivacyInformation`` 审核，要么图文打架。本脚本把镜头文本里的工牌
表述清掉，与新形象图对齐。

接口约定：``PUT /office/videos/{id}/shots`` 是整包保存（缺行会被删、
sort_order/start_s 按数组顺序重算），所以先 GET 详情拿全量镜头，只改
action/image_prompt/video_prompt 三个字段的工牌片段，其余字段原样回写。
作业指针（image_job_id/video_job_id）不在入参 schema 里，保存不会动它们。

用法（在 backend 目录下）::

    $env:PYTHONPATH='.'
    ..\\.venv\\Scripts\\python.exe scripts\\fix_laolin_badge_shots.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\fix_laolin_badge_shots.py
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List

import httpx

from app.security import create_access_token

DEFAULT_BASE_URL = "https://yangvis.nanwa.xyz/api"
OWNER_ID = 1
PROJECT_ID = 8
API_TIMEOUT = 30.0

# 有序替换：先长后短，避免短规则先吃掉长句里的字。只匹配工牌相关片段，
# 每个模式都来自换图前那批分镜的实际文案。
REPLACEMENTS = [
    ("老林低头看了一眼胸前工牌，抬手把马甲下摆抚平", "老林抬手把马甲下摆抚平"),
    ("，低头看了一眼胸前工牌", ""),
    ("，工牌端正别在胸口最显眼处", ""),
    ("，工牌正对镜头", ""),
]

# 整包回写时 VideoShotIn 认的字段（sort_order/start_s 与作业指针不在入参里）。
SHOT_FIELDS = (
    "id",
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
TEXT_FIELDS = ("action", "image_prompt", "video_prompt")


class FixError(RuntimeError):
    """脚本自身的可预期失败，消息直接打印给运维看。"""


def _unwrap(response: httpx.Response) -> Dict[str, Any]:
    if response.status_code >= 400:
        detail = response.text[:500]
        try:
            detail = response.json().get("detail", detail)
        except ValueError:
            pass
        raise FixError(f"HTTP {response.status_code}: {detail}")
    body = response.json()
    if body.get("code", 0) != 0:
        raise FixError(f"业务拒绝 code={body.get('code')} message={body.get('message')}")
    return body.get("data") or {}


def main() -> None:
    parser = argparse.ArgumentParser(description="清理 project 8 分镜里的工牌描述")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="线上 API 前缀")
    parser.add_argument("--project-id", type=int, default=PROJECT_ID)
    parser.add_argument("--dry-run", action="store_true", help="只打印替换计划，不回写")
    args = parser.parse_args()

    token = create_access_token(user_id=OWNER_ID, username="admin", is_admin=True)
    headers = {"Authorization": f"Bearer {token}"}
    base = args.base_url.rstrip("/") + "/"

    with httpx.Client(
        base_url=base, headers=headers, timeout=API_TIMEOUT, trust_env=False
    ) as client:
        me = _unwrap(client.get("auth/me"))
        print(f"[auth] 线上身份验证通过：{me.get('username')} (id={me.get('user_id')})")

        detail = _unwrap(client.get(f"office/videos/{args.project_id}"))
        shots: List[Dict[str, Any]] = detail.get("shots") or []
        if not shots:
            raise FixError(f"项目 {args.project_id} 没有镜头，无可修改内容")
        print(f"[find] 项目 {args.project_id}《{detail.get('title')}》共 {len(shots)} 镜")

        changed = 0
        for shot in shots:
            for field in TEXT_FIELDS:
                original = str(shot.get(field) or "")
                text = original
                for old, new in REPLACEMENTS:
                    text = text.replace(old, new)
                if text != original:
                    changed += 1
                    print(f"\n[shot {shot['sort_order']} (id={shot['id']})] {field}:")
                    print(f"  - {original}")
                    print(f"  + {text}")
                    shot[field] = text

        if changed == 0:
            print("\n[done] 没有发现工牌相关文案，无需修改")
            return

        # 安全断言：替换后全项目任何文本字段都不许再出现「工牌」二字，
        # 有漏网的句式就停下来人工看，不带着未知文案回写。
        leftovers = [
            (shot["sort_order"], field, str(shot.get(field) or ""))
            for shot in shots
            for field in TEXT_FIELDS
            if "工牌" in str(shot.get(field) or "")
        ]
        if leftovers:
            print("\n[error] 以下位置仍含「工牌」，替换规则未覆盖，已中止：")
            for order, field, text in leftovers:
                print(f"  shot {order} {field}: {text}")
            raise SystemExit(1)

        payload = {"shots": [{key: shot.get(key) for key in SHOT_FIELDS} for shot in shots]}

        if args.dry_run:
            print(f"\n[dry-run] 共 {changed} 处修改，未回写")
            return

        saved = _unwrap(client.put(f"office/videos/{args.project_id}/shots", json=payload))
        saved_shots = saved.get("shots") or []
        recheck = [
            (row.get("sort_order"), field)
            for row in saved_shots
            for field in TEXT_FIELDS
            if "工牌" in str(row.get(field) or "")
        ]
        if recheck:
            raise FixError(f"回写后仍检出工牌文案：{recheck}")
        print(f"\n[done] 已回写 {len(saved_shots)} 镜、{changed} 处修改，回读校验零工牌残留")
        print("[next] 重渲首帧（shot 1 的旧作业是按旧提示词跑的，也要重渲），片段无需处理")


if __name__ == "__main__":
    try:
        main()
    except FixError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
