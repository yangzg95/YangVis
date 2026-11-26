"""一次性运维：把职场短剧的三个角色录入线上人物库（老林 / 老贾 / 田总）。

背景：人物库建档强制带形象图（``video_character.rel_path`` 非空），本脚本走与
界面完全相同的线上接口完成两件事——

1. 老贾已存在：``PUT`` 更新文字档案，形象图与项目引用原样不动；
2. 老林 / 田总不存在：先调 ``/portrait-preview`` 用默认图片模型同步生成三视图
   （**真计费**，每角色一次图片调用），二进制在本地留一份备份后，再走 multipart
   建档接口落库落盘。

为什么调线上而不是直连共享库：开发机与线上共用 MySQL，但 ``uploads`` 磁盘各自
独立——直写库会让 ``rel_path`` 指向线上不存在的文件，界面显示「形象图已丢失」。
走线上接口保证图落在线上磁盘、缩略图当场生成。鉴权用本地 ``.env`` 的
``AUTH_JWT_SECRET`` 签 JWT（与线上同一密钥才有效，第一步 /auth/me 会先验证）。

用法（在 backend 目录下）::

    $env:PYTHONPATH='.'
    ..\\.venv\\Scripts\\python.exe scripts\\seed_video_characters.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\seed_video_characters.py

幂等：老林 / 田总已存在则跳过（不重复生图、不重复建档）；老贾每次都更新文字。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from app.security import create_access_token
from app.services.characters.prompts import build_turnaround_prompt

DEFAULT_BASE_URL = "https://yangvis.nanwa.xyz/api"
OWNER_ID = 1

# 生图同步调用可能要等几十秒，给宽一点；普通接口 30 秒足够。
IMAGE_TIMEOUT = 180.0
API_TIMEOUT = 30.0

# 生成图的本地备份目录（仅方便人工验收，线上落盘以接口返回为准）。
BACKUP_DIR = Path(__file__).resolve().parent.parent / "data" / "character-seed"

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}

# 文案与人物库三段字段对齐：persona=人设，outfit=衣着，features=外形特色。
CHARACTERS: list[Dict[str, Any]] = [
    {
        "name": "老贾",
        "mode": "update",
        "persona": (
            "27岁，技术宅型正派，沉默的技术大牛，代码写得比话多，能打字绝不开口。"
            "不争不抢只埋头干活，被抢功也不辩解。"
        ),
        "outfit": "深灰色带领素面短袖 Polo 衫，卡其色休闲裤，白色低帮帆布鞋。",
        "features": (
            "27岁男性，清瘦、微驼背；利落短发，黑框眼镜，手指修长、指节有敲键盘的"
            "薄茧，说话低头躲眼神。"
        ),
    },
    {
        "name": "老林",
        "mode": "create",
        "persona": (
            "26岁，与老贾同期入职的同组同事，心机卷王型反派。话术型选手，表面热情"
            "好为人师，习惯用前辈口吻压人；实则踩着同事向上爬，抢功甩锅一把好手。"
            "说话语速快、手势多。"
        ),
        "outfit": (
            "一丝不苟的白色长袖衬衫，藏青色修身马甲，黑色西裤，黑色锃亮尖头皮鞋；"
            "工牌端正别在胸口最显眼处。"
        ),
        "features": "26岁男性，高瘦精干；半框眼镜，精致偏分短发，职业假笑，眼神精明。",
    },
    {
        "name": "田总",
        "mode": "create",
        "persona": (
            "32岁，开发组长，爱装逼的 PPT 型管理者。虚荣爱面子、喜欢被捧，分不清"
            "干活的和拍马屁的，被老林忽悠得团团转；开会必坐主位，习惯用手指点人说话。"
        ),
        "outfit": (
            "修身浅蓝色衬衫、领口敞开不系扣，米色休闲西裤，黑色尖头皮鞋；"
            "手腕戴一块高仿名表。"
        ),
        "features": (
            "32岁男性，微胖挺肚、中等身高；发胶把头发梳得油亮后翻，走路习惯背手"
            "装威严；身上常有浓香水味。"
        ),
    },
]


class SeedError(RuntimeError):
    """脚本自身的可预期失败，消息直接打印给运维看。"""


def _unwrap(response: httpx.Response) -> Dict[str, Any]:
    """解析统一响应信封；HTTP 错误与业务 code 非 0 都翻译成 SeedError。"""
    if response.status_code >= 400:
        detail = response.text[:500]
        try:
            detail = response.json().get("detail", detail)
        except ValueError:
            pass
        raise SeedError(f"HTTP {response.status_code}: {detail}")
    body = response.json()
    if body.get("code", 0) != 0:
        raise SeedError(f"业务拒绝 code={body.get('code')} message={body.get('message')}")
    return body.get("data") or {}


def _profile_description(item: Dict[str, Any]) -> str:
    """与前端「填入档案描述」同口径的拼接（全角分号连接）。"""
    parts = [
        f"角色：{item['name']}",
        f"身份人设：{item['persona']}",
        f"衣着：{item['outfit']}",
        f"外形特色：{item['features']}",
    ]
    return "；".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description="录入职场短剧三角色到线上人物库")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="线上 API 前缀")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不生图不写库")
    args = parser.parse_args()

    token = create_access_token(
        user_id=OWNER_ID, username="admin", is_admin=True
    )
    headers = {"Authorization": f"Bearer {token}"}

    # httpx 走标准 urljoin：leading-slash 路径会替换 base 的整个 path，所以 base 带
    # 尾斜杠、请求路径一律不带前导 /，拼出来才是 .../api/office/...。
    # trust_env=False：本机 Git Bash 可能残留指向已关闭代理客户端（127.0.0.1:7897）
    # 的 *_PROXY 环境变量，httpx 默认会读它并死连超时（WinError 10060）；目标站点
    # 直连已验证可达，这里固定忽略环境代理与 netrc（鉴权只走 Bearer 头）。
    base = args.base_url.rstrip("/") + "/"
    with httpx.Client(
        base_url=base, headers=headers, timeout=API_TIMEOUT, trust_env=False
    ) as client:
        # 第一步先验 token：本地 .env 的密钥与线上不一致时立刻停，不做任何写操作。
        me = _unwrap(client.get("auth/me"))
        print(f"[auth] 线上身份验证通过：{me.get('username')} (id={me.get('user_id')})")

        existing = {
            item["name"]: item
            for item in _unwrap(client.get("office/characters", params={"limit": 200}))["items"]
        }
        print(f"[list] 线上人物库现有 {len(existing)} 个角色：{', '.join(existing) or '空'}")

        for item in CHARACTERS:
            name = item["name"]
            current: Optional[Dict[str, Any]] = existing.get(name)

            if item["mode"] == "update":
                if current is None:
                    print(f"[skip] {name} 在线上不存在，无法更新，跳过")
                    continue
                if args.dry_run:
                    print(f"[dry-run] 将更新 {name}(id={current['id']}) 的文字档案，形象图不动")
                    continue
                data = _unwrap(
                    client.put(
                        f"office/characters/{current['id']}",
                        json={
                            "persona": item["persona"],
                            "outfit": item["outfit"],
                            "features": item["features"],
                        },
                    )
                )
                print(f"[update] {name}(id={data['id']}) 文字档案已更新，形象图保留 {data['url']}")
                continue

            if current is not None:
                print(f"[skip] {name}(id={current['id']}) 已存在，不重复生图建档")
                continue

            if args.dry_run:
                print(f"[dry-run] 将为 {name} 生成三视图（1 次计费图片调用）并 multipart 建档")
                continue

            prompt = build_turnaround_prompt(_profile_description(item))
            print(f"[image] {name} 三视图生成中（同步等待，可能需要数十秒）...")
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
                raise SeedError(f"{name} 生图失败 HTTP {preview.status_code}: {detail}")
            raw = preview.content
            mime = preview.headers.get("content-type", "").split(";")[0].strip()
            ext = _MIME_EXT.get(mime)
            if ext is None:
                raise SeedError(f"{name} 生图返回了非图片内容：content-type={mime!r}")

            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            backup = BACKUP_DIR / f"{name}{ext}"
            backup.write_bytes(raw)
            print(f"[image] {name} 三视图已生成 {mime} {len(raw)} 字节，本地备份 {backup}")

            created = _unwrap(
                client.post(
                    "office/characters",
                    data={
                        "name": name,
                        "persona": item["persona"],
                        "outfit": item["outfit"],
                        "features": item["features"],
                    },
                    files={"file": (f"{name}{ext}", raw, mime)},
                )
            )
            print(
                f"[create] {name} 建档完成 id={created['id']} "
                f"url={created['url']} thumb={created['thumb_url']}"
            )

        final_data = _unwrap(
            client.get("office/characters", params={"limit": 200})
        )
        print("\n[done] 线上人物库当前角色：")
        for row in final_data["items"]:
            print(
                f"  id={row['id']} {row['name']} 项目引用={row['project_count']} "
                f"图={'有' if row['url'] else '丢失'}"
            )


if __name__ == "__main__":
    try:
        main()
    except SeedError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
