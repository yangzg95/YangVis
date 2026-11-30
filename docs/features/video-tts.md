# 短视频 TTS 配音（方舟 /audio/speech + ffmpeg 时间轴混音）

成片合成时可选叠一条 TTS 配音轨：按每一镜的「台词」逐句语音合成，按镜头时间轴摆位、
混成一条 AAC 封进成片。本文描述的是 `generate_audio=False` 的外部 TTS 链路：视频片段静音，
人声只有 TTS 一个来源。若使用模型原生音视频，请见 [video-native-audio.md](video-native-audio.md)；
原生声音与 TTS 在成片入队时互斥，不会叠成两条人声。

整体仍是这个项目一贯的分工：**AI 只生成素材，程序负责装配**。LLM 写台词、方舟 TTS
出语音、ffmpeg 负责所有拼接，没有任何一个模型端到端产成片。

```
分镜 dialogue（可含「角色名：台词」多轮对白）
   └─ services/videos/dialogue.py 按项目角色组拆轮次（认不出的前缀整行按旁白保留）
   └─ TTS 客户端按 base_url 自动选协议（同步，统一产出 mp3 bytes）
         ├─ openspeech 套餐：X-Api-Key + X-Api-Resource-Id，JSON 行流 base64 分块
         └─ OpenAI 兼容：Bearer + /audio/speech，直接回音频二进制
         └─ 临时目录 line_00_00.mp3、line_00_01.mp3 …（按「镜_轮」命名）
   一镜多轮 ─anullsrc 轮间静音→concat 重编码→ slot_00.mp3（单轮镜头不重编码）
片段（静音）─concat→ silent.mp4
各镜音频 ─atempo（基准语速 + 超限兜底，取大）→apad/atrim（补齐/截到镜头槽位）─┐
无台词空镜 ─anullsrc/atrim（等长静音）──────────────────────────────────────────┴→concat（按时间轴串拼）→ voiceover.m4a
silent.mp4 + voiceover.m4a ─流拷贝封装→ final.mp4
```

## 两种 TTS 协议

`tts.py` 按 `model_config.base_url` 自动分流，配置页没有协议开关：

| | openspeech 套餐协议（Agent Plan 个人版语音模型） | OpenAI 兼容协议 |
| --- | --- | --- |
| 模型地址 | `https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional`（完整地址，系统直接 POST，不再拼路径） | 填到版本号层（如 `…/api/v3`），系统拼 `/audio/speech` |
| 鉴权 | 请求头 `X-Api-Key`（套餐专属 API Key）+ `X-Api-Resource-Id: seed-tts-2.0` | `Authorization: Bearer <key>` |
| 请求体 | `{"req_params": {"text", "speaker", "audio_params": {"format":"mp3","sample_rate":24000}}}`，**无 model 字段** | `{"model", "input", "voice", "response_format", "speed"}` |
| 响应 | 逐行 JSON 流：`code=0` 带 base64 音频块，`code=20000000` 结束，其余非零即业务错误 | 成功直接回音频二进制；JSON 响应一律按错误处理 |
| 音色字段 | `speaker`（如 `zh_female_vv_uranus_bigtts`） | `voice` |

套餐协议是火山官方文档（`agent-plan-personal-voice-model`）规定的用法：该端点**就是设计给
Agent Plan 专属 Key 走 HTTP 调用的**，费用从套餐 AFP 额度抵扣（可开超额后付费），不受设置页
「套餐 key 不能外调」那条限制——那条针对对话模型。`request_extra` 可覆盖 `resource_id`
与 `sample_rate`，默认 `seed-tts-2.0` / 24000。

## 角色对话配音（每个角色一个音色）

配音不再只有「一个声音念到底」：人物库的每个角色可以配一个专属音色 ID（`video_character.voice_id`，
零 DDL 补列，空串 = 用项目统一音色），分镜台词按说话人拆轮次、各用各的音色。

- **说话人约定写在台词文本里，镜头表不加列**：`dialogue` 每行写成 `角色名：台词`
  （全角/半角冒号都认），同一镜多人对话就每行一轮；不带前缀的行按旁白处理，
  显式 `旁白：`/`解说：` 也会摘掉标签。解析在独立模块 `services/videos/dialogue.py`，
  **严格口径**只认项目角色组里的名字——`注意：这个细节很关键` 这种含冒号的旁白会整行
  保留，绝不切掉一截；`strip_speaker_labels` 是宽松口径，只给字数估算与字幕导出用。
- **音色路由发生在入队快照**：`_tts_snapshot` 用 `_cast_voice_map`（角色名 → 音色，
  没配的角色值为空串但仍占键）把每镜拆成 `turns: [{speaker, text, voice}]`；
  runner 逐轮调 TTS，角色轮用专属音色，空串与旁白退项目 `tts_voice` /
  `TTS_DEFAULT_VOICE`。旧快照只有 `text` 时包成单轮旁白，升级前后在跑的作业不炸。
- **一镜多轮先并成一条槽位音频**：`composer.concat_turns` 把各轮 mp3 用
  `anullsrc` 造 `TTS_TURN_GAP_S`（默认 0.22 秒）静音、concat 滤镜重编码成
  `slot_NN.mp3`；单轮镜头不做二次重编码。合成器的时间轴算法仍只认「一镜一个音频」，
  槽位、J-cut、atempo 兜底全部不动。
- **脚本自动产出对话体**：项目选了角色后，`_characters_note` 给分镜师追加对白规则
  （前缀写法、旁白少用、说话镜头要写开口动作），配了音色的角色还会提示「多用短句交锋」；
  分镜师提示词同步收紧了节奏与口型两条规则。
- **字幕不带角色名**：台词 SRT 与口播字数估算走 `stripSpeakerLabels`，
  `林小夏：` 不会念出来也不会出现在字幕里。

## 节奏控制（两档，分别解决「慢」的两个来源）

成片「节奏慢」其实是两件事，对应两个独立开关：

1. **静帧尾巴（主因）**：槽位比台词长出一大截，后半段只剩静音＋静帧。模型分镜落库时
   `fit_duration_s` 从「只抬不压」改成**双向收口**——念不完抬时长、台词稀疏就压到
   「自然口播（4.5 字/秒）× 1.12 呼吸余量」，夹在 4-15 秒硬区间；分镜师提示词改为
   优先 4-8 秒短镜、台词下限从 ×3.5 提到 ×4。工作台手改的镜头只走 4-15 夹取，不被二次收口。
2. **语速**：渲染参数新增 `tts_speed`（0.95 舒缓 / 1.0 标准 / 1.1 明快 / 1.2 急促），
   入队快照带 `speed`，合成时每句先按它 atempo；台词超槽位的兜底加速与它**取大不相乘**，
   失败线仍按槽位倍率对 `TTS_MAX_ATEMPO` 单独判，开快语速不会放松「念不完即失败」。

## 用户可见行为

- **模型与集成**：新增第五种用途「语音」（`model_config.purpose = tts`），按模型地址
  自动识别 openspeech 套餐协议或 OpenAI 兼容协议（见上表）。连通性测试没有免费只读
  接口可用，改为真合成一句两字短音频（`测试`），密钥、资源、默认音色一次验全，
  提示语注明会产生极少量计费；成功消息里会标明实际走了哪种协议。
- **工作台 → 全片 → 渲染参数**：「TTS 配音」开关、音色 ID 输入框与四档「配音语速」
  （0.95/1.0/1.1/1.2，默认标准）。音色留空时退到服务端环境变量 `TTS_DEFAULT_VOICE`；
  两者都空，发起合成时后端明确拒绝而不是猜一个音色。开关打开但语音模型未测通时，
  页面在开关下方直接出配置引导，合成按钮同步置灰；开关下方同时说明角色对白的音色路由规则。
- **合成成片**：入队时把每镜的对白轮次（说话人/文本/音色）、每镜起点/槽位、统一音色、
  语速与模型信息快照进 `publish_job.request.tts`，之后改分镜不影响这次作业。无台词的镜头
  不进快照，时间轴上它就是一段静音；一镜多轮在 runner 里先拼成一条槽位音频再进时间轴。
- **台词太长怎么办**：合成后逐句探测时长，配音比镜头槽位长则按倍率 `atempo` 加速，
  项目配的基准语速与这个兜底倍率取大；倍率超过 `TTS_MAX_ATEMPO`（默认 1.6）直接判
  作业失败，报错点出是第几镜、配音多长、槽位多长，让人删台词或加长镜头——不产出
  加速怪声，也不悄悄截断句子。无台词镜头不合成语音，但会在时间轴里保留等长静音段，
  不会让后面的台词提前。
- **台词太短会压镜长**：脚本步出分镜时按「中文口播约 4.5 字/秒」双向收口，落库前
  `fit_duration_s` 再兜一道：念不完就抬（封顶 `SHOT_MAX_S`），台词撑不起模型给的
  长槽位就压到自然口播 × 1.12（不低于 `SHOT_MIN_S`）。台词欠配的镜位后半段是
  静音＋静帧，是成片「卡住」的主要来源，比加速怪声更常见。说话人前缀不计入口播字数。
- **合成进度**：发布作业卡片显示当前阶段、百分比、TTS 已完成/总句数和现场说明。
  TTS 按真实完成句数推进；FFmpeg 按 `-progress` 的 `out_time_us` 计算当前阶段已处理时长。
  进度写进 `publish_job.request.progress`，复用详情接口的 5 秒轮询，不新增数据库列。
- **编辑期试听与时长预检**：打开 TTS 开关后，每镜「台词」下出现「试听首句」按钮——
  多轮对白只试听第一句，命中项目角色就用该角色的专属音色，旁白与未配音色的角色用
  项目音色（留空走 `TTS_DEFAULT_VOICE`），真合成一段 mp3 就地播放。人物库建档弹窗里
  每个角色的音色输入框旁也有试听（固定念「你好，我是<角色名>」）。试听是真计费
  调用，只由按钮显式触发；同一按钮承担播放/停止，切镜头或离开页面自动停。台词框
  下方同时给三档预估提示（按每秒约 4.5 个非空白字符、并折进基准语速估算，前缀不计数）：
  放得下 / 需要自动加速 / 超出 1.6 倍上限必然失败，把成片阶段才暴露的问题提前到写
  台词这一刻。预估值只是编辑期提示，真实时长仍以合成后探测为准。
- 不开配音时链路与上线前完全一致：`request` 里不带 `tts` 键，产物无音轨，既有的直拼/
  重编码两档行为一个字没动。SRT/ASS 字幕导出不受影响，仍按「屏幕文字」走独立文件。

## 关键取舍

### 为什么逐镜合成，而不是把整条 narration 一次合成

分镜表上每镜有自己的 `dialogue` 与固定槽位（`start_s` / `duration_s`），逐句合成让
每句话天然归属一个镜头：定位用镜头起点，超时长用镜头槽位判定，哪句出问题报错能点到
镜号。整条 narration 一次合成拿不到逐句时间戳（方舟该接口不回 word boundary），
只能再做一次强制对齐，多一个模型依赖还多一层漂移源。代价是 N 次 HTTP 调用——单句
都是几秒返回的短请求，而一个项目最多 12 镜，发布作业本来就是分钟级的后台任务。

### 为什么台词快照在入队，模型配置却在运行时解析

`request.tts.lines` 与 `request.sources` 同一口径：合成进行中用户改台词不该改变这次
作业拼什么。模型配置相反，只快照 id/name 留痕，运行时重新解析用途 `tts` 的默认项并
要求 `last_test_ok`——配置被删或密钥失效时让作业明确失败，而不是拿历史 id 调一条
已经不可用的密钥，或静默退回无声片。

### 为什么配音放在视频拼接之后，而不是并进 concat

concat demuxer 拼的是同参数片段，音频塞进去会让「同编码直拼」这条秒级常态路径失效。
三段式（无声拼接 → 混音 → 封装）下视频流只编/拷一次，最后一步是纯 remux（`-c copy`），
失败时还能从中间片 `silent.mp4` / `voiceover.m4a` 分清是拼接还是混音的锅。

### 为什么按镜头槽位 concat，不用 adelay + amix

线上 `imageio-ffmpeg` 自带的是 FFmpeg 4.2.2。该版本在多个 `adelay` 输入上使用
`amix=duration=longest` 时会一直等待 EOF：哪怕只有 7 句、成片总共 30 秒，也会无
stderr 输出地卡到 1800 秒超时。改成 `duration=first` 虽能结束，却会在第一句输入
结束时停止混音，把后面的台词全部丢掉，也不能用。

现在的做法是每句先按需 `atempo`，再用 `apad + atrim` 补齐/截到自己的镜头槽位；
无台词镜头按 `start_s` 的间隔插入 `anullsrc + atrim` 静音段，最后用音频 `concat`
按真实时间轴串拼。槽位之间本来连续，因此不需要绝对起点延迟；每个输入都在自己的
槽位边界结束，也不会出现等待其他输入 EOF 的死锁。实测同一组 7 句/30 秒输入在新
滤镜下约 0.64 秒完成，输出时长仍为 30 秒；带 4 秒无台词空镜的 12 秒时间轴也已
验证静音段位置与总时长。

### 配音为什么比画面提前进画（J-cut）

画面切到下一镜、声音才起，是成片最「PPT」的节奏。`build_voiceover` 把除第一句外的
每句整体提前 `VIDEO_AUDIO_LEAD_S`（默认 0.2 秒）：该句的槽位仍按原长度补齐，只是起点
前移，切点因此落在下一句语音内部，观众先听见再看见。第一句不动——它前面没有画面可
提前，但槽位尾部同步扣掉同一份提前量，免得整条音轨被 `apad` 拉长出一段尾静音。
扣量后槽位不足 0.5 秒时按 0.5 秒兜底，宁可不提前也不要截断句子。

### 多轮对白为什么先并成一条槽位音频，而不是让时间轴认轮次

合成器的时间轴算法（槽位、J-cut、静音 gap、atempo 兜底）全部建立在「一个镜头一个
音频文件」上。让 `build_voiceover` 直接认轮次，要把槽位切分、停顿、起点重叠全部改成
两级结构，回归面覆盖整条混音链路。现在的做法是在 runner 里用一次额外的 ffmpeg
（`concat_turns`，anullsrc 轮间静音 + concat 滤镜重编码 mp3）把多轮并成一条，单轮镜头
则原样透传、不多一次重编码——合成器一个字没动，轮次复杂度全部关在 TTS 阶段。

### 基准语速为什么和兜底加速取大、而不是相乘

`tts_speed` 是用户主动选的创作偏好，atempo 兜底是「台词塞不进槽位」的安全阀。相乘会
让 1.2 倍语速下的实际超速线变成 1.92 倍，机器味明显却没有任何提示；取大则失败判定永远
只看槽位倍率本身（`TTS_MAX_ATEMPO` 1.6），基准语速只决定放得下时念多快，两条语义互不
放松。代价是开快语速不会让原本会失败的镜头变得能过——这正是想要的：念不完就该改台词
或加长镜头，而不是悄悄产出怪声。

### 进度为什么不用假动画

TTS 的分子是已成功落盘的句数，分母是快照里的非空台词数；FFmpeg 的分子是
`out_time_us`，分母是当前阶段对应的成片/音轨时长。阶段之间按固定区间换算成
0–100%，所以百分比表示“当前阶段的真实处理量”，不是整片剩余时间预测。秒级完成
的直拼可能直接从阶段起点跳到终点，这是真实情况，不用定时器补一段假进度。

## 实现结构

| 位置 | 职责 |
| --- | --- |
| `backend/app/services/videos/dialogue.py` | `parse_dialogue_turns`（严格口径：只认项目角色组名字与显式旁白条目，认不出的前缀整行保留）、`strip_speaker_labels`（宽松摘前缀，给字数估算与字幕用）、`DialogueTurn` |
| `backend/app/services/media/tts.py` | 双协议 TTS 客户端：`_is_plan_endpoint` 按 base_url 分流；套餐分支处理 X-Api-Key/X-Api-Resource-Id 头、`req_params` 请求体与 JSON 行流（base64 分块拼回、终止码 20000000）；OpenAI 分支处理 Bearer 鉴权与二进制/JSON 双态响应；中文错误翻译与大小闸门。逐轮调用，音色由 runner 按轮次传入 |
| `backend/app/services/publish/composer.py` | `VoiceoverLine/VoiceoverPlan`（plan 带 `speed` 基准语速）、`probe_duration`（无 ffprobe，从 `ffmpeg -i` stderr 解析时长）、`concat_turns`（一镜多轮：anullsrc 轮间静音 + concat 重编码成槽位 mp3）、`build_voiceover`（基准 atempo 与超槽位兜底取大→逐槽位 apad/atrim→按 start_s 插入无台词静音段→音频 concat，避开 FFmpeg 4.2.2 的 amix EOF 卡死）、`mux_voiceover`（流拷贝封装）；`-progress` 解析 `out_time_us` 给上层回报真实阶段进度；无配音走原 `_concat_silent` |
| `backend/app/services/publish/runner.py` | `_synthesize_voiceover`：读快照（兼容旧 `text` 单句形状）、运行时解析 TTS 默认配置、逐**轮**合成落 `line_NN_MM.mp3`、多轮调 `concat_turns` 并成槽位音频、构造带 `speed` 的时间轴计划；进度分母按轮次（TTS 调用数）计 |
| `backend/app/services/videos/service.py` | `_tts_snapshot`：入队门槛（配置存在/已测通/音色非空/至少一句台词）、`_cast_voice_map`（角色名→音色）与按轮次的 `request.tts` 快照（含 `speed`，脏值夹回 0.9-1.3）；`_characters_note` 追加对白写法约定；`_publish_out` 只把进度白名单字段暴露给详情接口 |
| `backend/app/services/videos/normalize.py` | `fit_duration_s` 双向收口（念不完抬、稀疏压到自然口播 ×1.12）；`spoken_char_count` 先摘说话人前缀再数字数 |
| `backend/app/routers/videos.py` | `POST /office/videos/tts-preview`：单句试听，复用发布作业的准入口径（默认 TTS 配置存在且已测通、音色非空），成功直接回 `audio/mpeg` 二进制，失败仍走统一信封 JSON；人物库音色试听复用同一端点 |
| `backend/app/routers/characters.py` 与 `services/characters/service.py` | 角色 `voice_id` 的 multipart 建档/PUT 改档（空串解绑）与 `CharacterOut` 输出 |
| `backend/app/routers/settings.py` | tts 用途的探测分支与 `/settings/models/status` 的 `tts` 就绪位（不参与短视频页面准入，只在工作台开关处提示） |
| `backend/app/models/schemas.py` | `ModelPurpose.TTS`、`VideoParams.tts_enabled/tts_voice/tts_speed`、`CharacterOut.voice_id`/`CharacterUpdateIn.voice_id`、`ReadinessStatus.tts`、`PublishJobProgress` |
| `backend/app/models/entities.py` + `bootstrap.py` | `VideoCharacter.voice_id VARCHAR(128) DEFAULT ''`；旧库幂等补列，存量角色空串 = 走项目统一音色 |
| `backend/app/config.py` | `TTS_HTTP_TIMEOUT` / `TTS_DEFAULT_VOICE` / `TTS_AUDIO_MAX_BYTES` / `TTS_MAX_ATEMPO` / `TTS_SAMPLE_RATE` / `TTS_TURN_GAP_S` |
| `frontend/src/views/Settings.vue` | 用途「语音」的筛选、表单、型号提示与 request_extra 透传入口 |
| `frontend/src/views/VideoWorkbench.vue` | 配音开关、音色输入、四档语速、角色对白路由提示、未就绪告警与合成按钮前置门槛、首句试听（按角色选音色，blob 播放）、台词时长三档预检（折进语速、前缀不计数）、发布作业阶段进度条 |
| `frontend/src/components/videos/CharactersPanel.vue` | 角色专属音色输入与试听（复用 tts-preview，念「你好，我是<角色名>」） |
| `frontend/src/utils/videoSubtitles.ts` | `dialogueTurns`/`stripSpeakerLabels`（与后端同约定的前端镜像）、台词 SRT 剥离说话人前缀 |
| `frontend/src/api/{settings,videos,characters}.ts` | `ModelPurpose` / `ReadinessStatus.tts` / `VideoParams.tts_speed` / `Character.voice_id` |

DDL 只有一处：`video_character.voice_id`（VARCHAR(128) NOT NULL DEFAULT ''），
`bootstrap.migrate_schema` 对旧库幂等补列，存量角色读到空串即「走项目统一音色」。
`model_config.purpose`、`video_project.params`（`tts_speed` 新值）与 TTS 快照的
`turns` 结构本来就是 VARCHAR/JSON，不需要迁移；旧发布作业快照只有 `text` 时
runner 包成单轮旁白，升级前后在跑的作业不会炸。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `TTS_DEFAULT_VOICE` | 空 | 项目未指定音色时的兜底音色 ID；与项目字段都空时入队被拒 |
| `TTS_HTTP_TIMEOUT` | 60 | 单句合成的 HTTP 超时（秒） |
| `TTS_AUDIO_MAX_BYTES` | 10 MB | 单句音频落盘前闸门，超出判失败（防把错误页当音频存盘） |
| `TTS_MAX_ATEMPO` | 1.6 | 台词超槽位时的最大加速倍率，超出即作业失败（基准语速不放松这条线） |
| `TTS_SAMPLE_RATE` | 44100 | 配音轨统一重采样率，避免各句 mp3 采样率不一致 |
| `TTS_TURN_GAP_S` | 0.22 | 同一镜多轮角色对白之间的停顿秒数；单轮镜头不产生静音拼接 |

## 测试

- `backend/tests/test_dialogue.py`：全角/半角冒号识别、一镜多轮保序与空行丢弃、
  认不出的前缀整行保留（严格口径不切台词）、显式旁白条目摘标签、空正文回退整行、
  `strip_speaker_labels` 的宽松口径与换行顺序。
- `backend/tests/test_videos.py`：`fit_duration_s` 双向收口（稀疏压短/念不完抬长/
  空镜不动/硬区间夹取）、说话人前缀不计字数、`_characters_note` 的对白规则与
  `_cast_voice_map`（未配音色角色值为空串仍占键）、归一化与旧用例契约。
- `backend/tests/test_publish_compose.py`：快照按轮次映射角色音色（含旁白摘标签、
  未知前缀整行保留）、`tts_speed` 快照与脏值夹取、runner 逐轮按音色合成并只对多轮
  调一次 `concat_turns`、旧 `text` 快照兼容、未配音色角色退项目音色、基准 atempo
  与兜底倍率取大且失败线不放松、`concat_turns` 的 anullsrc 间隙与滤镜形状。
- `backend/tests/test_characters.py`：`voice_id` 建档/改档/空串解绑/128 字截断、
  multipart 与 PUT 的 HTTP 信封、旧库补列迁移幂等。
- `frontend/src/utils/videoSubtitles.test.ts`：`dialogueTurns`/`stripSpeakerLabels`
  与台词 SRT 剥离角色名。
- `backend/tests/test_media_tts.py`（MockTransport，不出网）：OpenAI 分支的请求体形状、
  `request_extra` 合并且显式参数优先、空文本/空音色/坏格式前置拒绝、各 HTTP 状态码的
  错误翻译、200 包 JSON 视为错误、空音频与超限闸门；openspeech 套餐分支的端点识别、
  X-Api-Key/X-Api-Resource-Id 请求头与 `req_params` 形状（无 model）、base64 分块拼接到
  终止码、业务错误码行、HTTP 401、无终止码断流的容忍、探测消息标明协议。
- `backend/tests/test_publish_compose.py` 新增：入队四道门（无配置/未测通/无音色/
  全空台词）、服务端默认音色兜底、快照只保留有台词的镜头且起点按时间轴累加、runner
  逐句合成并构造计划、配置入队后被删则作业失败、TTS 异常落作业行；合成器侧覆盖
  Duration 解析、放得下不加速、超限按倍率加速、超上限失败、逐槽位 concat 且不再出现
  `amix=duration=longest`、无台词空镜按 `start_s` 插入静音段、三段式六次 ffmpeg 调用的
  形状与流拷贝封装；进度侧覆盖
  `out_time_us` 解析、阶段百分比区间、TTS 句数、失败保留现场与终态 100%。
- 既有无声链路的测试全部保留原断言（`voiceover is None`、回退档 `-an`），保证开关
  关闭时行为零变化。
- `test_videos.py` 的 `tts_preview` 用例：成功回 mp3 二进制且文本/音色透传、
  项目音色留空时退到 `TTS_DEFAULT_VOICE`、无配置/未测通/无音色三道前置门各自 400、
  空白文本拒绝与 `TtsError` 的中文翻译。
