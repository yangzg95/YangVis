"""一次性运维：重生成老林三视图，去掉触发方舟隐私审核的工牌。

背景：首版老林形象图胸口别着工牌，方舟内容审核把胸牌/工牌判为
``InputImageSensitiveContentDetected.PrivacyInformation``，首帧作业在参考图
环节被拒。本脚本：

1. 用「无工牌/胸牌/徽章、服装无文字标识」的补充描述重新文生一张三视图（**真计费**）；
2. 新图本地留备份后，走 ``PUT /office/characters/{id}/portrait`` 换形象图
   （旧图由接口 best-effort 清理，rel_path 指向新文件）；
3. ``PUT`` 文字档案，把 outfit 里「工牌端正别在胸口最显眼处」整句删掉，
   免得分镜师再把工牌写进画面提示词与新图打架。

鉴权与网络约定同 seed_video_characters.py：本地 .env 密钥签 JWT、
``trust_env=False`` 绕过 Git Bash 残留代理。

用法（在 backend 目录下）::

    $env:PYTHONPATH='.'
    ..\\.venv\\Scripts\\python.exe scripts\\fix_laolin_badge.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\fix_laolin_badge.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict

import httpx

from app.security import create_access_token
from app.services.characters.prompts import build_turnaround_prompt

DEFAULT_BASE_URL = "https://yangvis.nanwa.xyz/api"
OWNER_ID = 1
CHARACTER_NAME = "老林"
IMAGE_TIMEOUT = 180.0
API_TIMEOUT = 30.0

BACKUP_DIR = Path(__file__).resolve().parent.parent / "data" / "character-seed"

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}

# outfit 去掉工牌分句；其余档案与 seed 脚本保持一致。
NEW_OUTFIT = "一丝不苟的白色长袖衬衫，藏青色修身马甲，黑色西裤，黑色锃亮尖头皮鞋。"
PERSONA = (
    "26岁，与老贾同期入职的同组同事，心机卷王型反派。话术型选手，表面热情"
    "好为人师，习惯用前辈口吻压人；实则踩着同事向上爬，抢功甩锅一把好手。"
    "说话语速快、手势多。"
)
FEATURES = "26岁男性，高瘦精干；半框眼镜，精致偏分短发，职业假笑，眼神精明。"
# 显式补充要求进文生图描述，钉死所有可能被审核判成隐私信息的随身物件。
NO_BADGE = (
    "补充要求：不佩戴工牌、胸牌、徽章、挂绳、贴纸或任何随身证件，"
    "服装上无文字、无品牌 logo、无标识图案，双手自然下垂不持任何物品。"
)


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
    parser = argparse.ArgumentParser(description="重生成老林无工牌三视图并换图")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="线上 API 前缀")
    parser.add_argument("--dry-run", action="store_true", help="只验身份与角色，不生图不写库")
    args = parser.parse_args()

    token = create_access_token(user_id=OWNER_ID, username="admin", is_admin=True)
    headers = {"Authorization": f"Bearer {token}"}
    base = args.base_url.rstrip("/") + "/"

    description = (
        f"角色：{CHARACTER_NAME}；身份人设：{PERSONA}；"
        f"衣着：{NEW_OUTFIT}；外形特色：{FEATURES}。{NO_BADGE}"
    )
    prompt = build_turnaround_prompt(description)

    with httpx.Client(
        base_url=base, headers=headers, timeout=API_TIMEOUT, trust_env=False
    ) as client:
        me = _unwrap(client.get("auth/me"))
        print(f"[auth] 线上身份验证通过：{me.get('username')} (id={me.get('user_id')})")

        items = _unwrap(client.get("office/characters", params={"limit": 200}))["items"]
        target = next((row for row in items if row["name"] == CHARACTER_NAME), None)
        if target is None:
            raise FixError(f"线上人物库找不到角色：{CHARACTER_NAME}")
        print(f"[find] {CHARACTER_NAME} id={target['id']} 当前图片 {target['url']}")
        print(f"[plan] 新 outfit：{NEW_OUTFIT}")
        print(f"[plan] 生图提示词：\n{prompt}\n")

        if args.dry_run:
            print("[dry-run] 未生图、未换图、未改档")
            return

        print("[image] 无工牌三视图生成中（同步等待，可能需要数十秒）...")
        preview = client.post(
            "office/characters/portrait-preview",
            data={"prompt": prompt},
            timeout=IMAGE_TIMEOUT,
        )
        if preview.status_code >= 400:
            try:
                detail = preview.json().get("detail", preview.text[:500])
            except ValueError:
                detail = preview.text[:500]
            raise FixError(f"生图失败 HTTP {preview.status_code}: {detail}")
        raw = preview.content
        mime = preview.headers.get("content-type", "").split(";")[0].strip()
        ext = _MIME_EXT.get(mime)
        if ext is None:
            raise FixError(f"返回了非图片内容：content-type={mime!r}")

        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        backup = BACKUP_DIR / f"{CHARACTER_NAME}-nobadge{ext}"
        backup.write_bytes(raw)
        print(f"[image] 新三视图已生成 {mime} {len(raw)} 字节，本地备份 {backup}")

        replaced = _unwrap(
            client.put(
                f"office/characters/{target['id']}/portrait",
                files={"file": (f"{CHARACTER_NAME}-nobadge{ext}", raw, mime)},
            )
        )
        print(f"[portrait] 形象图已更换：{replaced['url']} thumb={replaced['thumb_url']}")

        updated = _unwrap(
            client.put(
                f"office/characters/{target['id']}",
                json={"outfit": NEW_OUTFIT},
            )
        )
        print(f"[update] outfit 已更新为：{updated['outfit']}")
        print("[done] 现在可以重渲之前失败的首帧作业，片段与其他设置不受影响")


if __name__ == "__main__":
    try:
        main()
    except FixError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
