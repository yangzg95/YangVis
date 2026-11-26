"""一次性运维：初始化《老贾打工记 - 抢功篇》项目与 6 镜分镜。

产品行为约束：``POST /office/videos`` 建项目即自动后台触发
video-script-generation 工作流（两阶段对话调用，无跳过参数），跑完会把
模型产物落到 brief/script/shots。本脚本 therefore 分四步：

1. POST 建项目（带三角色 character_ids，脚本生成即含角色档案）；
2. 轮询 ``script_run.status`` 到终态（succeeded/failed），避开后台任务
   与本脚本的写入竞态——它先跑完，我们再覆盖；
3. PUT 项目，用本文件内嵌的人工版创作卡 / 口播 / 发布包覆盖；
4. PUT shots 整包替换为内嵌的 6 镜分镜，回读校验镜头数与红线词。

分镜按内置 video-briefer / video-storyboarder 的 JSON 契约撰写：每镜
4-15 秒、台词约 4.5 字/秒、scene_key 同场景相邻完全相同、人物锚点跨镜
原样复用、旁白叙事故全员双唇闭合、无工牌/品牌/画幅参数。

用法（在 backend 目录下）::

    $env:PYTHONPATH='.'
    ..\\.venv\\Scripts\\python.exe scripts\\seed_laojia_project.py --dry-run
    ..\\.venv\\Scripts\\python.exe scripts\\seed_laojia_project.py
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any, Dict, List

import httpx

from app.security import create_access_token

DEFAULT_BASE_URL = "https://yangvis.nanwa.xyz/api"
OWNER_ID = 1
API_TIMEOUT = 30.0
# 工作流两阶段对话调用，留宽一点；每 5 秒探一次。
SCRIPT_RUN_TIMEOUT_S = 240.0
POLL_INTERVAL_S = 5.0

TITLE = "老贾打工记 - 抢功篇"
IDEA = (
    "老贾 有一个同期入职的同事老林，老林已经升到小组长， "
    "老林和老贾交谈偷想法，私下和大组长田总输出，最后开会人前显贵"
)
# 线上人物库 id：老贾=1，老林=2，田总=3。
CHARACTER_IDS = ["1", "2", "3"]
# 红线词：覆盖后任何镜头文本都不许出现（工牌已在角色图上移除，提示词
# 再写它就是图文打架且可能重新触发隐私审核）。
FORBIDDEN = ("工牌", "胸牌", "姓名牌")

# ---- 人物锚点：首次出场写全，之后同段原样复用，一个字不改 -------------
ANCHOR_LAOLIN = (
    "26岁男性，高瘦精干，精致偏分黑色短发，半框眼镜，白色长袖衬衫外搭"
    "藏青色修身马甲，黑色西裤，黑色锃亮尖头皮鞋"
)
ANCHOR_LAOJIA = (
    "27岁男性，清瘦、微驼背，利落黑色短发，黑框眼镜，深灰色带领素面短袖"
    "Polo衫，卡其色休闲裤，白色低帮帆布鞋"
)
ANCHOR_TIAN = (
    "32岁男性，微胖挺肚、中等身高，发胶梳得油亮的后翻黑发，修身浅蓝色"
    "衬衫领口敞开不系扣，米色休闲西裤，黑色尖头皮鞋，手腕戴金属表带腕表"
)

BRIEF: Dict[str, Any] = {
    "hook_type": "冲突",
    "hook": "同期入职，他升组长你还在改 bug？",
    "audience": "入职一两年的大公司执行层打工人，尤其是经历过功劳被抢的人",
    "goal": "引导观众在评论区讲自己被抢功的经历，并关注追更系列",
    "structure": ["开场钩子", "套话偷想法", "私下汇报", "领导拍板", "会上显贵", "评论关注"],
    "duration_s": 30,
    "risk_notes": (
        "角色与公司均虚构，不出现真实人名、公司名与品牌标识；画面不出现工牌、"
        "姓名牌等证件元素，避免隐私审核拦截"
    ),
}

NARRATION = (
    "同期进公司，人家升了组长，我还在改第三版 bug。"
    "老林凑来问新项目思路，我没多想，全说了。"
    "转头他就进了田总办公室，方案换了个署名。"
    "田总听得连连点头，当场拍板让他牵头做。"
    "复盘会上他站在投影前，接受全组的掌声。"
    "你身边有这种同事吗？评论区说说，关注追更。"
)

PUBLISH = {
    "title_candidates": ["同期入职他升组长，我的方案成了他的"],
    "tags": ["职场", "打工人", "抢功", "职场日常", "老贾打工记"],
    "cover_prompt": (
        "开放办公区里，穿藏青马甲的年轻男性站着职业假笑、周围人在鼓掌，"
        "穿深灰 Polo 衫的男性坐在工位上神情平静，冷暖对比光线，写实风格，"
        "主体居中偏上，浅景深"
    ),
}

SHOTS: List[Dict[str, Any]] = [
    {
        "idx": 1,
        "duration_s": 5,
        "scene": "早晨的开放办公区，灰色隔断工位排开，同事低头敲键盘，老林站在老贾工位旁。",
        "scene_key": "开放办公区",
        "camera": "35mm 中景，镜头从工位隔断后缓慢右移，露出两人半身。",
        "action": "老贾弓背盯屏幕敲键盘，老林站在一旁双手抱胸低头看他的屏幕，嘴角挂着职业假笑。",
        "dialogue": "同期进公司，人家升了组长，我还在改第三版 bug。",
        "on_screen_text": "同期不同命",
        "image_prompt": (
            f"{ANCHOR_LAOJIA}。{ANCHOR_LAOLIN}。早晨开放办公区，老贾坐在工位弓背盯着亮起的"
            "屏幕敲键盘，老林站在他身侧双手抱胸低头看屏幕，职业假笑。灰色隔断工位与低头"
            "工作的同事为背景，百叶窗透进冷白晨光。人物位于画面中线偏上，底部三分之一留空"
            "作字幕安全区，35mm 中景，浅景深，冷色调。"
        ),
        "video_prompt": (
            "老贾手指持续敲键盘、眼睛不离开屏幕，老林抱着胳膊微微侧头，嘴角保持假笑；"
            "镜头从工位隔断后缓慢右移约半步，停在两人半身中景；最后一帧老林抬起下巴站直，"
            "老贾仍低头敲键。人物不说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
    {
        "idx": 2,
        "duration_s": 5,
        "scene": "同一开放办公区，老林拉过椅子凑近老贾，手臂搭上他的椅背。",
        "scene_key": "开放办公区",
        "camera": "中近景，镜头缓慢推近至两人侧脸同框。",
        "action": "老林热情比划着提问，老贾扶了扶黑框眼镜，对着屏幕认真讲解。",
        "dialogue": "老林凑来问新项目思路，我没多想，全说了。",
        "on_screen_text": "套路开始",
        "image_prompt": (
            f"{ANCHOR_LAOJIA}。{ANCHOR_LAOLIN}。开放办公区工位旁，老林拉椅子紧挨老贾坐下、"
            "身体前倾一手搭椅背，笑容热情；老贾扶着黑框眼镜面向屏幕认真讲解，手指指向屏幕"
            "上的流程图。周围工位虚化，冷白晨光。人物位于画面中线偏上，底部三分之一留空作"
            "字幕安全区，35mm 中近景，浅景深，冷暖混合色调。"
        ),
        "video_prompt": (
            "老林抬手比划两下后点头，老贾伸手指向屏幕又收回；镜头缓慢前推至两人侧脸同框；"
            "结束老林拍了拍老贾椅背起身，老贾还看着屏幕。人物不说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
    {
        "idx": 3,
        "duration_s": 5,
        "scene": "田总办公室，投影幕亮着图表，老林站在办公桌侧边，田总坐主位后靠。",
        "scene_key": "田总办公室",
        "camera": "中景，镜头从老林身后缓慢左推至两人半身。",
        "action": "老林拿翻页笔指向投影曲线侧身讲解，田总身体后靠，手指轻敲桌面。",
        "dialogue": "转头他就进了田总办公室，方案换了个署名。",
        "on_screen_text": "偷想法",
        "image_prompt": (
            f"{ANCHOR_LAOLIN}。{ANCHOR_TIAN}。田总办公室内，老林侧身站在办公桌边，手握翻页"
            "笔指向投影幕上的上升曲线，脸朝屏幕半侧；田总坐主位身体后靠，手指在桌面轻敲。"
            "暖白顶灯与屏幕冷光混合，背景文件柜与百叶窗虚化。人物位于画面中线偏上，底部"
            "三分之一留空作字幕安全区，35mm 中景，浅景深。"
        ),
        "video_prompt": (
            "老林按动翻页笔、屏幕图表切换，他伸手指向曲线；田总手指在桌面轻敲两下、身体"
            "微微前倾；镜头从老林身后缓慢左推至两人半身；结束老林手停在屏幕上，田总点头。"
            "人物不说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
    {
        "idx": 4,
        "duration_s": 5,
        "scene": "同一间办公室，投影幕和文件柜虚在背景里，田总坐在主位前倾。",
        "scene_key": "田总办公室",
        "camera": "近景，镜头缓慢推至田总面部。",
        "action": "田总抬手用食指朝老林方向点两下，连连点头，身体前倾。",
        "dialogue": "田总听得连连点头，当场拍板让他牵头做。",
        "on_screen_text": "当场拍板",
        "image_prompt": (
            f"{ANCHOR_TIAN}。田总坐在办公室主位，身体前倾，右手食指朝画外点出，嘴角上扬、"
            "双唇闭合，手腕金属表带腕表反光。背景虚化的办公桌、文件夹与亮着的投影幕。"
            "暖白顶灯从右上方打下，脸侧有柔和阴影。人物位于画面中线偏上，底部三分之一"
            "留空作字幕安全区，35mm 近景，浅景深，暖色调。"
        ),
        "video_prompt": (
            "田总抬手用食指朝画外点两下，随后连连点头、身体再前倾一分；镜头缓慢推至面部"
            "近景；结束他手指停在半空，嘴角上扬定格。人物不说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
    {
        "idx": 5,
        "duration_s": 5,
        "scene": "会议室，投影幕亮着，长桌上有水杯和文件，全组围坐，老林站在幕前。",
        "scene_key": "公司会议室",
        "camera": "中景，镜头沿长桌缓慢横移，扫过鼓掌的同事落到站立的老林。",
        "action": "老林站在投影前接受掌声，田总坐主位带头鼓掌，老贾在长桌末端低头合上笔记本。",
        "dialogue": "复盘会上他站在投影前，接受全组的掌声。",
        "on_screen_text": "人前显贵",
        "image_prompt": (
            f"{ANCHOR_LAOLIN}。{ANCHOR_TIAN}。{ANCHOR_LAOJIA}。明亮会议室，老林站在投影幕前"
            "职业假笑，田总在主位带头抬手鼓掌，长桌末端老贾低头合上笔记本、表情平静。"
            "投影冷光与顶灯暖光混合，长桌上的水杯文件虚化。人物位于画面中线偏上，底部"
            "三分之一留空作字幕安全区，35mm 中景，浅景深。"
        ),
        "video_prompt": (
            "同事们抬手鼓掌，老林微笑欠身致意，田总点头鼓掌；老贾默默合本、手指停在封面"
            "上；镜头沿长桌缓慢横移半圈落到老林身上；结束老林站直双手交叠身前。人物不"
            "说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
    {
        "idx": 6,
        "duration_s": 5,
        "scene": "傍晚老贾工位，键盘和便签散在桌上，屏幕亮着代码，老贾从屏幕前抬头。",
        "scene_key": "老贾工位",
        "camera": "中景，镜头从屏幕侧缓慢拉远至老贾半身。",
        "action": "老贾慢慢抬头，摘下黑框眼镜按了按鼻梁又戴回去，看向画面外。",
        "dialogue": "你身边有这种同事吗？评论区说说，关注追更。",
        "on_screen_text": "你的老林",
        "image_prompt": (
            f"{ANCHOR_LAOJIA}。傍晚工位，老贾坐在屏幕前抬头看向画面外，右手捏着黑框眼镜"
            "边缘，眼神疲惫平静、双唇抿紧。桌上键盘与散落便签，屏幕亮着代码，窗外淡青"
            "暮色与屏幕冷光混合。人物位于画面中线偏上，底部三分之一留空作字幕安全区，"
            "35mm 中景，浅景深，冷暖混合色调。"
        ),
        "video_prompt": (
            "老贾慢慢抬头，摘下眼镜用拇指按了按鼻梁又戴回去；镜头从屏幕侧缓慢拉远至半身；"
            "结束他看向画面外，嘴唇抿紧，屏幕代码微光映在脸上。人物不说话，嘴唇保持闭合。"
        ),
        "gen_mode": "first_frame",
    },
]


class SeedError(RuntimeError):
    """脚本自身的可预期失败，消息直接打印给运维看。"""


def _unwrap(response: httpx.Response) -> Dict[str, Any]:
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


def _wait_script_run(client: httpx.Client, project_id: int) -> str:
    """轮询内置工作流到终态，返回最终状态；失败也放行（随后整包覆盖）。"""
    deadline = time.monotonic() + SCRIPT_RUN_TIMEOUT_S
    last = "unknown"
    while time.monotonic() < deadline:
        detail = _unwrap(client.get(f"office/videos/{project_id}"))
        run = detail.get("script_run") or {}
        last = run.get("status") or "unknown"
        if last in ("succeeded", "failed"):
            return last
        time.sleep(POLL_INTERVAL_S)
    raise SeedError(f"等待工作流终态超时（{SCRIPT_RUN_TIMEOUT_S:.0f}s），最后状态={last}")


def _validate_shots(shots: List[Dict[str, Any]]) -> None:
    """落库前的本地自检：时长、配速、红线词、scene_key 形状与锚点复用。"""
    total = 0
    for shot in shots:
        total += shot["duration_s"]
        if not 4 <= shot["duration_s"] <= 15:
            raise SeedError(f"镜 {shot['idx']} 时长越界：{shot['duration_s']}")
        dialogue = shot["dialogue"]
        chars = len([ch for ch in dialogue if not ch.isspace()])
        low, high = shot["duration_s"] * 3.5, shot["duration_s"] * 4.8
        if not low <= chars <= high:
            raise SeedError(f"镜 {shot['idx']} 台词 {chars} 字超出配速区间 {low:.0f}-{high:.0f}")
        for word in FORBIDDEN:
            if word in str(shot):
                raise SeedError(f"镜 {shot['idx']} 含红线词 {word!r}")
        if not 4 <= len(shot["scene_key"]) <= 12:
            raise SeedError(f"镜 {shot['idx']} scene_key 长度不合规：{shot['scene_key']!r}")
    if total != BRIEF["duration_s"]:
        raise SeedError(f"镜头总时长 {total}s 与创作卡 {BRIEF['duration_s']}s 不一致")


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化老贾打工记·抢功篇项目与分镜")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="线上 API 前缀")
    parser.add_argument("--dry-run", action="store_true", help="只做本地自检，不建项目")
    args = parser.parse_args()

    _validate_shots(SHOTS)
    print(f"[check] 本地自检通过：{len(SHOTS)} 镜 / 共 {BRIEF['duration_s']} 秒，红线词零命中")

    if args.dry_run:
        for shot in SHOTS:
            print(
                f"  镜{shot['idx']} {shot['scene_key']} {shot['duration_s']}s "
                f"花字={shot['on_screen_text']} 台词={len(shot['dialogue'])}字"
            )
        print("[dry-run] 未建项目、未写库")
        return

    token = create_access_token(user_id=OWNER_ID, username="admin", is_admin=True)
    headers = {"Authorization": f"Bearer {token}"}
    base = args.base_url.rstrip("/") + "/"

    with httpx.Client(
        base_url=base, headers=headers, timeout=API_TIMEOUT, trust_env=False
    ) as client:
        me = _unwrap(client.get("auth/me"))
        print(f"[auth] 线上身份验证通过：{me.get('username')} (id={me.get('user_id')})")

        created = _unwrap(
            client.post(
                "office/videos",
                json={
                    "title": TITLE,
                    "platform": "douyin",
                    "idea": IDEA,
                    "duration_s": BRIEF["duration_s"],
                    "character_ids": CHARACTER_IDS,
                },
            )
        )
        project_id = created["id"]
        print(f"[create] 项目已建 id={project_id}《{TITLE}》，内置工作流已自动触发，等待终态...")

        status = _wait_script_run(client, project_id)
        print(f"[workflow] 内置工作流终态：{status}（接下来用人工版整包覆盖）")

        _unwrap(
            client.put(
                f"office/videos/{project_id}",
                json={
                    "title": TITLE,
                    "idea": IDEA,
                    "brief": BRIEF,
                    "script": NARRATION,
                    "publish": PUBLISH,
                    "character_ids": CHARACTER_IDS,
                },
            )
        )
        print("[project] 创作卡 / 口播 / 发布包已覆盖")

        payload = {"shots": [{k: v for k, v in shot.items() if k != "idx"} for shot in SHOTS]}
        saved = _unwrap(client.put(f"office/videos/{project_id}/shots", json=payload))
        saved_shots = saved.get("shots") or []
        if len(saved_shots) != len(SHOTS):
            raise SeedError(f"回读镜头数 {len(saved_shots)} != 预期 {len(SHOTS)}")
        for row in saved_shots:
            for word in FORBIDDEN:
                if word in str(row):
                    raise SeedError(f"回读镜 {row.get('sort_order')} 仍含红线词 {word!r}")
        print(f"[shots] 已回写 {len(saved_shots)} 镜并回读校验通过")
        print(f"[done] 工作台打开项目 {project_id} 即可渲首帧；角色组={CHARACTER_IDS}")


if __name__ == "__main__":
    try:
        main()
    except SeedError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
