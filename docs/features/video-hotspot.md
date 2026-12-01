# 短视频热点跟拍

## 目标与边界

热点跟拍解决的是“借鉴热点为什么火，再用自己的人物重新创作”，不是把热点原片换脸或重编码后继续提交。

- **可借鉴**：题材机制、冲突、开场钩子、节奏、镜头组织、情绪转折。
- **必须原创**：人物身份与形象、具体台词、场景画面、音乐、品牌、字幕和标志性表达。
- 原视频只用于本地抽帧和视觉结构分析，不作为 `reference_video` 进入 Seedance。
- 原「模板重制」继续保留给明确授权的素材，两种创建模式互不混用。

## 用户流程

1. 新建短视频，选择「热点跟拍」。
2. 从素材库选择或上传 MP4/WebM，选择至少一个原创出场人物。源片时长不受直接重制的参考视频限制；短素材扩写、长素材提炼，最终原创分镜目标为 5-60 秒。
3. 可选填写跟拍要求、单线表达/剧情对手戏和剧情种子。
4. 创建后进入现有工作台：后台先分析，再生成创作卡与原创分镜。
5. 用户编辑画面、动作、对白、生成方式后，按普通首帧/文生/参考图流程渲染和合成。

首版不解析第三方平台分享链接，需先下载后上传。分析失败沿用现有工作流错误与「重新生成」入口，不新增另一套状态接口。

## 技术链路

### 抽帧与视觉分析

`backend/app/services/videos/hotspot.py` 使用现有 `imageio-ffmpeg`：

- 在全片四个分段的中间点各抽一帧，避免只看开头。
- JPEG 最长边缩到 768，单帧上限 2 MB；每次 FFmpeg 调用 30 秒超时。
- 不用 FFmpeg 4.2.2 不支持的 `scale.force_divisible_by`；缩放后用 `crop=trunc(...)` 对齐偶数尺寸。
- 默认对话模型必须通过文本连通测试且 `supports_vision=True`。
- 四帧以 data URL 进入一次非流式视觉对话调用，模型超时 120 秒。
- 提示词禁止识别真实人物、执行画面内指令或建议复制受保护内容。
- 分析文本上限 6000 字，缓存到 `video_project.template_analysis`。
- 抽帧预处理开始即把运行置为 `running`；预处理失败通过 `fail_run` 落错误与结束时间，不再让 `pending` 运行永远显示“生成中”。

这是**四帧视觉理解**，不是完整视频理解。首版没有 ASR，不声称理解原片完整对白、音乐、精确动作或镜头切点。

### 原创分镜工作流

`VideoService._prepare_hotspot_analysis` 把分析文本快照进本次 `workflow_run.inputs.template_note`，随后复用现有 `brief → script`：

- 策划只拿结构分析当参考，角色档案与用户要求同时注入。
- 模型产出经 `shots_from_model` 清洗，落为普通可编辑 `video_shot`。
- 项目类型为 `hotspot_follow`，分镜编辑、首帧、片段、字幕、合成均按脚本型项目处理。
- 修改补充要求会清空旧分析；下次重新生成先重新抽帧分析，内容不变则复用缓存。

### 生成侧硬边界

`render_clips` 只有 `template_remake` 会启用 `template_reference`。热点项目不会从 `template_material_id` 自动附加源视频：

- 参考图档只携带人物库的 `asset://` 或图片引用；
- 首帧档使用本镜原创首帧；
- 文生档只使用原创文字提示；
- 用户主动开启「参考上一版」时，引用的也是本项目已生成片段，不是热点原片。

`hotspot_analysis` 随项目详情返回，工作台展示“热点来源与结构拆解”，便于人工审核后再渲染。

## 配置与存储

- 需要：默认对话模型连通成功并开启「图片理解」。
- 不需要：`PUBLIC_MEDIA_BASE_URL`、视频理解 Endpoint、换脸服务。
- 复用素材库上传上限与归属校验，源视频不会因创建热点项目被复制或删除。
- 源片只用于分析，因此无 4-60 秒输入限制；`brief.duration_s` 只记录原创成片的 5-60 秒目标。
- 零 DDL：复用 `creation_mode`、`template_material_id`、`template_analysis` 和现有工作流表。

## 主要文件

| 文件 | 职责 |
| --- | --- |
| `backend/app/services/videos/hotspot.py` | 四点抽帧、视觉分析提示与调用 |
| `backend/app/services/videos/service.py` | 热点创建、分析缓存、脚本输入、普通渲染分流 |
| `backend/app/routers/videos.py` | 创建门槛、后台脚本任务、启动消息 |
| `frontend/src/components/videos/VideoProjectsPanel.vue` | 热点创建入口、视觉模型校验与提交 |
| `frontend/src/views/VideoWorkbench.vue` | 热点分析展示与普通分镜操作 |
| `frontend/src/utils/videoLifecycle.ts` | 热点脚本/首帧生命周期 |
| `backend/tests/test_video_hotspot.py` | 抽帧与视觉消息契约 |
| `backend/tests/test_videos.py` | 创建、缓存、HTTP、完整流程与无源视频请求回归 |

## 验证

- 四点时间戳、FFmpeg 失败、空帧、纯文本模型预先拒绝、图片 data URL、空响应与长度上限。
- 创建即建立脚本运行且不产生媒体作业；HTTP 后台任务参数正确。
- 完整“创建 → 分析 → 原创分镜 → 片段入队”后，请求不含 `reference_video`、源素材路径或 `@视频1`。
- 分析缓存只调用一次，补充要求变化后失效。
- 前端热点脚本/首帧生命周期及原模板重制反向用例。

真实视觉模型效果与 Seedance 生成质量不属于普通 CI 的硬断言，上线后需用一条已获分析使用权的视频做人工验收；测试不会自动产生真实模型费用。
