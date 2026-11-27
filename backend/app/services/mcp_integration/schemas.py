"""MCP 工具的入参模型。

Field 上的描述会原样进 MCP ``tools/list`` 的 input schema，外部 agent 不靠
项目文档、只看 schema 就能写出合格分镜——因此分镜契约（时长区间、台词配速、
scene_key 规则、红线词）都写在这里，而不是只写在文档里。
"""
from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

# 与 media.__init__ 的 VIDEO_GEN_MODES 对齐，但 MCP schema 要给外部 agent
# 一个稳定的字面量联合，不依赖内部常量的导入路径。
GenMode = Literal["first_frame", "reference", "t2v"]
# 与 schemas.VideoPlatform 白名单同口径。
Platform = Literal["douyin", "kuaishou", "other"]


class StoryboardShot(BaseModel):
    """一镜分镜，字段与工作台整包保存接口的 VideoShotIn 同口径。"""

    duration_s: int = Field(
        default=5,
        ge=4,
        le=15,
        description="单镜时长整数秒，硬区间 4-15，优先 4-8 秒短镜、别用长镜凑总时长；"
        "中文口播约 4.5 字/秒，dialogue 非空时字数应≈duration_s×4.5（5 秒约 20-22 字），"
        "纯空镜台词留空时 4-6 秒即可。",
    )
    scene: str = Field(
        default="",
        max_length=512,
        description="一句话场景描述：什么地点、什么时间、有哪些人物与陈设。",
    )
    scene_key: str = Field(
        default="",
        max_length=64,
        description="场景标识，4-12 字只写地点本身（如「办公室工位」「会议室长桌」），"
        "不是描述句；相邻镜头同场景必须写完全相同的字符串，链式衔接靠它识别，"
        "一字之差就接不上。",
    )
    camera: str = Field(
        default="",
        max_length=256,
        description="运镜与景别，如「35mm 中景，镜头从隔断后缓慢右移」。",
    )
    action: str = Field(
        default="",
        max_length=256,
        description="主体做了什么（可观测动作），不要把 scene 的场景描述抄进来。",
    )
    dialogue: str = Field(
        default="",
        max_length=512,
        description="这一镜的台词；没有真人说话留空字符串，开 TTS 时该镜就是静音段。"
        "角色对话每行以「角色名：台词」开头（角色名必须与项目角色组里的名字逐字一致），"
        "同一镜多人对话每行一轮；不带前缀的行按旁白处理，「旁白：」前缀也会被识别。",
    )
    on_screen_text: str = Field(
        default="",
        max_length=256,
        description="屏幕花字/关键词，2-8 个字，不要照抄整句 dialogue；没有就留空。",
    )
    image_prompt: str = Field(
        ...,
        max_length=1024,
        description="首帧静帧提示词：人物锚点（年龄/发型/上衣下装鞋/配饰，同一角色"
        "跨镜原样复用同一段）+ 姿态表情 + 环境 + 光线色调 + 构图景别；"
        "不要写画幅/分辨率/9:16 这类参数，不要出现工牌、姓名牌、品牌 logo。",
    )
    video_prompt: str = Field(
        ...,
        max_length=1024,
        description="运动提示词，必须写满三件事：可观测动作、一个镜头位移（推拉摇移"
        "跟环绕，说清方向幅度）、结束状态；不要重复 image_prompt 的画面描述。"
        "dialogue 留空的镜头要显式写「人物不说话，嘴唇保持闭合」。",
    )
    gen_mode: Optional[GenMode] = Field(
        default=None,
        description="生成方式；不传或给 null 时走项目智能默认：角色组全员配了方舟"
        "人像素材则 reference，否则 first_frame。first_frame=先出首帧再驱动；"
        "reference=参考图生视频（角色素材或镜头图片素材至少有一个可用）；t2v=纯文生视频。",
    )
    material_ids: List[str] = Field(
        default_factory=list,
        max_length=4,
        description="本镜引用的素材库 id（字符串），没有就留空数组；角色形象图由"
        "项目角色组自动注入，不在这里传。",
    )


class SaveStoryboardInput(BaseModel):
    """save_storyboard 工具入参：整包替换一个项目的全部分镜。"""

    project_id: int = Field(..., description="目标短视频项目 id，可先用 list_video_projects 查。")
    shots: List[StoryboardShot] = Field(
        ...,
        min_length=1,
        max_length=12,
        description="完整分镜数组，按播放顺序排列；整包保存语义：不在数组里的旧镜头"
        "会被删除，sort_order 与时间轴由数组顺序重算。",
    )


class CreateProjectInput(BaseModel):
    """create_video_project 工具入参：建项目并可选直接写入分镜。"""

    title: Optional[str] = Field(default=None, max_length=128, description="项目标题；留空从 idea 掐前 24 字。")
    idea: str = Field(..., min_length=1, max_length=4000, description="一句话想法/选题。")
    platform: Platform = Field(default="douyin", description="发布平台，默认抖音。")
    duration_s: Optional[int] = Field(
        default=None,
        ge=5,
        le=60,
        description="成片目标总时长（秒）；给了 shots 时建议与各镜 duration_s 之和一致。",
    )
    character_ids: List[str] = Field(
        default_factory=list,
        max_length=10,
        description="项目角色组的人物库 id（字符串），最多 3 个；形象图渲染时自动注入。",
    )
    shots: Optional[List[StoryboardShot]] = Field(
        default=None,
        description="可选分镜；给了就随项目一起整包写入，且不触发内置脚本生成工作流、"
        "不产生对话模型调用；不给则只建空项目。",
    )
