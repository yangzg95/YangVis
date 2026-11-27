# 人物库（角色档案 + 形象图，接入短视频脚本与渲染）

人物库是账号级的角色管理：每个角色有名字、人设、衣着、外形特色、一张专属形象图，
外加两个可选的外部能力 ID——**方舟虚拟人像素材 ID**（`asset_id`）与**专属音色 ID**
（`voice_id`，TTS 的 voice/speaker）。
短视频通过**项目角色组**（`video_project.character_ids`，上限 3 个）认领角色，在三个
环节复用：

1. **脚本生成**——角色的文字档案拼成提示词段落，喂给内置流程
   `video-script-generation` 的策划师与分镜师两步，创作卡、分镜和台词围绕固定角色展开；
   角色组存在时分镜师还会收到对白写法约定（`角色名：台词` 逐行写、对话优先于统一旁白）；
2. **视频渲染**——角色形象图自动作为参考图注入首帧作业与「参考图生视频」作业，
   保住跨镜头的人脸与衣着一致性；角色配了 `asset_id` 时，片段作业的这一格换成
   `asset://<id>` 素材引用（见下面的「真人面孔与素材库引用」）；
3. **成片配音**——台词以「角色名：…」开头的轮次按该角色的 `voice_id` 合成，
   没配音色的角色与无前缀旁白走项目统一音色（详见 video-tts.md 的「角色对话配音」）。

与素材库（`material_asset`）的分工：素材是无结构的图/视频文件，角色是**带档案的
人物**。两者都是账号级资产、按 `characters/<owner_id>/`、`materials/<owner_id>/`
分目录落盘，删项目都不碰它们；但角色多出文字档案与项目级角色组两层语义。

## 用户可见行为

- **人物库页签（短视频页 `/office/videos?tab=characters`）**：人物库与素材库已并入
  短视频页的页签，旧路径 `/office/characters` 重定向过来；卡片网格展示形象图与三段档案，卡片角标显示
  「N 项目在用」（0 不显示）；新建/编辑共用一个弹窗（图片 + 角色名必填，人设/衣着/
  特色可空，各 512 字；「人像素材 ID」可空，填了必须是方舟的裸 id（`asset-<14 位时间>-<5 位随机>`，
  粘成 `asset://…` 会去掉前缀收下，形状不对当场 400——一个拼不进请求体的 id 活到渲染那一刻
  只会白烧抵扣）。形象图只收图片（PNG/JPEG/GIF/WebP/BMP），视频与识别不出的
  内容在写盘前拒绝。编辑只改文字时不重传图片；换图走独立接口，旧图 best-effort 删除。
  表单还有一个可空的「专属音色 ID」（128 字），旁边带试听按钮：复用短视频 `tts-preview`
  准入口径（默认语音模型已测通、音色非空），真计费、只由按钮显式触发，试听文本是
  「你好，我是<角色名>」；留空 = 该角色的对白走项目统一音色。
- **对话式分镜**：项目选了角色后，脚本生成的分镜台词按「角色名：台词」逐行写，
  同一镜多人对话每行一轮；工作台台词框、MCP `save_storyboard` 与手工编辑走同一套
  前缀约定，落库不加列（详见 video-tts.md）。
- **重名提示**：后端不做名称唯一约束（允许同名），保存时前端对当前库做一次同名检查，
  重名弹二次确认而不是硬拦——人物一多容易撞名，选角色时才需要提醒，不该阻断建档。
- **删除走回收期**：删除确认弹窗先拉引用影响面（哪些短视频项目仍选了它），确认后只写
  `deleted_at` 进回收期，行、形象图与项目引用都原样保留。默认窗口 600 秒
  （`CHARACTER_TRASH_TTL_SECONDS`），过期后懒清理真删行与形象图。工具栏「回收站」带
  角标，抽屉里按剩余秒数倒计时，支持单条与全部恢复；名额满时先恢复更早删除的。
  项目里残留的 id 不逐条改写：回收期内 `characters_for` 仍解析（撤销无损），过期真删后
  在项目保存与渲染时按「id 已不存在」自然跳过，工作台用「人物已删除」虚线 chip 占位。
- **新建短视频弹窗**：可多选出场角色（带头像与名字的下拉，最多 3 个），随项目一起
  创建，脚本生成的第一次运行就带角色档案。
- **工作台 → 全片 → 出场角色**：角色组 chip 支持移除与改选（`CharacterPicker`，
  带搜索）。选择器里带一套**内联简版建档**：名字 + 形象图必填，人设/衣着/特色折叠
  可选，建好就地勾选，不用跳去人物库页签再回来重选；完整档案的维护仍归人物库页签。
  提示文案写明两件事：下一次「重新生成脚本」才带新档案；形象图在渲染时自动注入。
- **渲染注入规则**：首帧作业的参考图 = 角色形象图（在前）+ 该镜图片素材，合计超过
  4 张时保角色、截素材（截断写日志，素材引用同样占预算名额）；片段作业只有「参考图生视频」档注入角色图，
  首帧档只喂本镜首帧产物（角色形象已烤进首帧，混挂参考图会撞方舟
  「首帧禁混参考素材」的 400），纯文生（t2v）不给任何图。

## 关键取舍

### 为什么是项目级角色组，不做每镜勾选

一条片子的角色通常贯穿全片，项目级选择覆盖了「脚本围绕谁写、每张脸长什么样」两个
核心诉求，交互只在创建弹窗与全片 tab 各放一处。每镜勾选需要在镜头表再加一层
关联与一套默认继承逻辑，而分镜师已经能从角色段落里知道哪镜该出现谁；后续真有
多角色分镜的精确控制需求，再在镜头行扩 `character_ids`，项目组作为默认值。

### 为什么删除也走回收期而不是直接硬删

角色形象图会注入所有在产项目的渲染请求，误删一个被多项目引用的角色，影响面比删一条
素材更大。角色库因此与素材库对齐成同一套软删语义：删除只翻转 `deleted_at`，所有读路径、
计数与建档闸门只看 `IS NULL` 的行，删一个角色立刻腾名额；撤销就是把这一列清回去，
回收期内 `characters_for` 仍能解析它，项目角色组与渲染注入完全无损。真删（删行、删图）
推迟到过期懒清理，过期后残留引用的降级口径与素材文件丢失一致（读取/渲染跳过、保存
归一化清掉）。懒清理搭在列表/回收站读取上，不引入后台任务，清理失败只记日志。

### 为什么允许重名，只在前端提示

名称是展示标签而不是引用键——项目角色组存的是数字 id，同名不会造成引用歧义。加唯一
约束反而会挡住「同一角色的不同造型」这类合理场景，所以后端不拦，由前端在保存时给一次
同名确认，把「选角色时可能分不清」的风险显式化，决定权留给用户。

### 音色为什么存在角色上、说话人为什么只写在台词文本里

多角色对话的诉求是「同一个角色在全片所有镜头里声音一致」，音色因此是角色属性而不是
镜头属性：配一次，项目里凡是以该角色名开头的台词轮次都自动用它，新镜头无需再选。
镜头表不增加说话人列——「林小夏：台词」这个前缀同时承担了给模型看的剧本语义和给
TTS 看的路由语义，模型产出、MCP 写入、手工编辑走同一个文本通道，零 DDL；解析放在
独立的 `services/videos/dialogue.py`，严格口径只认项目角色组里的名字，认不出的前缀
整行按旁白保留，绝不会把含冒号的台词切掉一截。角色没配音色时键仍在映射里、值为空串，
合成时退回项目统一音色，所以「建了角色但没配音色」与升级前的行为完全一致。

### 参考图预算为什么是 4 张、角色为什么在前

方舟的 `reference_image` 到 4 张左右开始互相干扰，这与镜头素材 `material_ids` 的
上限同口径，合并后共用一份预算（`MAX_REFERENCE_IMAGES = 4`）。人脸/穿搭一致性是
选角色的首要目的，场景素材可以让步，所以截断时角色图优先保留。

### 真人面孔为什么要单独存一个 asset_id

Seedance 2.5/2.0 系列对输入图片与视频做真人面孔审核，命中就报
`InputImageSensitiveContentDetected.PrivacyInformation`——写实风格的角色形象图与由它
生成的首帧都在拒绝范围内，而这不是重试能解决的问题。官方给的唯一通路是素材库：先在
方舟侧把过审的人像登记成素材（`CreateAsset`，状态 `Active`），请求体里用
`content[].image_url.url = "asset://<id>"` 挂成 `reference_image`。

所以库里存的是**裸 id 而不是 `asset://` 整串**（与形象图存 `rel_path`、URL 现拼同一
取舍：前缀是方舟的入参形状，不是本站的事实），也**不折算成一条素材库条目**——素材库的
行代表本站磁盘上的一个文件，而这个人像文件根本不在本站盘上，硬套只会在删除与容量统计
里多一条永远点不开的记录。

### 为什么只在「参考图生视频」档生效

方舟的三档互斥：`first_frame`/`last_frame` 与 `reference_image` 不能混挂（混了直接
400）。首帧档喂的是本镜首帧产物，那条链路上没有任何位置能放素材引用；所以配了素材 id
的角色要用上它，这一镜得走参考图档。注意首帧图片作业（图生图）同样会拦真人参考图
（2026-11 实测 `InputImageSensitiveContentDetected.PrivacyInformation`，审核有波动，
同一批图可能多数镜头放过、个别镜头被拦），写实真人形象图的稳妥路径仍是素材库 asset。

### 生成方式的智能默认

角色组全员配了人像素材 ID 的项目，新镜头默认落「参考图生视频」档，其余项目默认首帧档
（`VideoService._default_gen_mode` / `_cast_fully_assetized`）：AI 脚本生成靠角色段落
里的「生成方式约定」指示分镜师输出，MCP 与前端新建镜头在字段缺省时回落同一判定，
显式选择的档位不被覆盖。细节见 video-workbench.md 的「生成方式的智能默认」。

## 实现结构

| 位置 | 职责 |
| --- | --- |
| `backend/app/models/entities.py` `VideoCharacter` | 表 `video_character`：name/persona/outfit/features + `asset_id`（方舟虚拟人像素材裸 id，空串=没配）+ `voice_id`（专属音色 ID，空串=走项目统一音色）+ 形象图 rel_path/mime/size；`VideoProject.character_ids` JSON 列存项目角色组 |
| `backend/app/services/characters/store.py` | 形象图落盘（`characters/<owner_id>/<随机 id>.<ext>`，只收图片、魔数判型、320px WebP 缩略图） |
| `backend/app/services/characters/service.py` | `CharacterService`：owner 收敛的列表/搜索/CRUD、配额闸门（只算正常行）、`characters_for` 批量解析（含回收期内行）、`usage`/`project_usage_map` 引用反查、`remove` 软删、`restore_many`/`purge_expired`/`list_trash`/`trash_count` 回收站 |
| `backend/app/services/media/store.py` | 路径守卫 `_ROOTS` 增加 `characters` 根；`resolve_url`/`delete_blob`（连带删缩略图）对新树直接生效 |
| `backend/app/routers/characters.py` | `/office/characters` 一组接口；multipart 建档/换图、列表带项目引用数与回收站角标、`GET /trash` 与 `POST /batch-restore` |
| `backend/app/services/videos/service.py` | `_normalize_character_ids`（写入侧校验）、`_characters_note`（档案段落 + 对白写法约定）、`_cast_voice_map`（角色名→音色，供 TTS 快照按轮次路由）、`_character_portraits`（形象图路径，首帧作业用）、`_character_references`（片段作业用：有 `asset_id` 的出 `asset://<id>`，其余出形象图）、`_merge_reference_images`（预算合并）、`_video_reference_entry`（引用 → 请求体条目，素材落 `asset_id` 键）；接入 create/update、`_start_script_run`、`render_frames`、`render_clips`、`to_detail` |
| `backend/app/services/videos/dialogue.py` | `parse_dialogue_turns`（严格口径：只认项目角色组名字与显式旁白条目，认不出的前缀整行保留）、`strip_speaker_labels`（宽松摘前缀，供字数估算与字幕导出） |
| `backend/app/services/workflows/builtin.py` | `video-script-generation` 新增可选输入 `characters_note`，两步 prompt 都插 `{{characters_note}}`；启动 seed 自动刷新 |
| `backend/app/bootstrap.py` | 旧库幂等补列 `video_project.character_ids JSON NULL`、`video_character.deleted_at DATETIME NULL` 与 `video_character.voice_id VARCHAR(128) NOT NULL DEFAULT ''`；新表随 `create_all` 建 |
| `frontend/src/api/characters.ts` | `charactersApi` 与 `MAX_CHARACTERS_PER_PROJECT`，含 `trash`/`restore` 等人物库接口 |
| `frontend/src/components/videos/CharactersPanel.vue` | 人物库页签：卡片网格与项目引用角标、建档/编辑弹窗（重名二次确认、手工上传形象图、专属音色输入与 `tts-preview` 试听）、回收站抽屉与倒计时 |
| `frontend/src/utils/errors.ts` | `blobErrorMessage()`：blob 错误响应里的 JSON 信封拆信，TTS 试听使用 |
| `frontend/src/components/videos/CharacterPicker.vue` | 项目角色组选择器（多选 3 个、搜索、内联简版建档并自动勾选） |
| `frontend/src/views/Videos.vue`（壳）、`components/videos/VideoProjectsPanel.vue`、`VideoWorkbench.vue` | 三页签合并壳与「片子」页签的创建弹窗、全片 tab 的角色组选择；payload/detail 增加 `character_ids` |

## 接口列表

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/office/characters?q=&limit=&offset=` | 角色列表，`q` 只搜名字；每条带 `project_count`，响应带回收站 `trash_count`/`trash_ttl_seconds` |
| POST | `/office/characters` | multipart 建档：`file` + `name`（必填）+ persona/outfit/features/asset_id/voice_id；非图片、空名或素材 id 形状不对走 `code=-1` 业务拒绝 |
| PUT | `/office/characters/{id}` | 改文字档案，全可选；name 给了不能是空白，`asset_id`/`voice_id` 给空串是显式解绑、素材 id 形状不对为 400，他人/不存在为 404 |
| PUT | `/office/characters/{id}/portrait` | multipart 换形象图，旧图 best-effort 删 |
| POST | `/office/characters/usage` | 批量查引用：每个角色被哪些项目选进角色组 |
| DELETE | `/office/characters/{id}` | 移进回收期，回执带 `references`（仍引用它的项目数，仅提示） |
| GET | `/office/characters/trash` | 回收站一屏：软删行按删除时刻倒序，每条带 `deleted_at` 与 `expires_in_seconds` |
| POST | `/office/characters/batch-restore` | 撤销删除，超额时只放回预算内那批 |

短视频侧没有新增接口：角色组随 `POST/PUT /office/videos` 的 `character_ids` 落库，
详情接口 `GET /office/videos/{id}` 原样带回（含已删除角色的残留 id，由前端占位）。

## 升级行为

- 新库：`Base.metadata.create_all` 直接建 `video_character` 表与
  `video_project.character_ids` 列。
- 旧库：`migrate_schema` 幂等补 `ALTER TABLE video_project ADD COLUMN
  character_ids JSON NULL`、`ALTER TABLE video_character ADD COLUMN deleted_at
  DATETIME NULL` 与 `ALTER TABLE video_character ADD COLUMN voice_id VARCHAR(128)
  NOT NULL DEFAULT ''`；存量行读到 NULL/空串，服务层一律按正常角色/空角色组/
  无专属音色处理，行为与上线前完全一致。
- 内置工作流的输入声明与 prompt 模板随启动 seed 就地刷新：`characters_note` 是
  可选输入，没选角色时恒为空串，模板整段不渲染，历史项目跑出来的脚本与之前等价。
- 配置项：`CHARACTER_MAX_PER_OWNER`（默认 50）、`CHARACTER_MAX_PER_PROJECT`
  （默认 3）、`CHARACTER_TRASH_TTL_SECONDS`（默认 600）；形象图大小闸门复用
  `MATERIAL_MAX_IMAGE_BYTES`（10MB）。

## 测试

- `backend/tests/test_characters.py`（store/service/HTTP 三层）：
  - 落盘：账号树路径形状、路径守卫放行、视频/非媒体/超限/空文件拒绝、缩略图生成；
  - 服务：owner 隔离、CRUD 与搜索、空名拒绝、配额闸门、空串清空 vs None 保留、
    换图删旧文件、`characters_for` 丢未知/他人 id、软删进回收站（行/文件/引用保留）、
    恢复、过期真删行与文件、恢复受配额限制、usage、`voice_id` 建档/改档/空串解绑与
    128 字截断、旧库补 `voice_id` 列的迁移幂等；
  - HTTP：multipart 信封（含 voice_id 表单字段）、非图片/空名业务拒绝、改档/换图/软删/404/usage、
    `GET /trash` 的剩余秒数与 `batch-restore` 整条恢复。
- `backend/tests/test_videos.py` 的角色集成用例：角色组写入归一（未知/他人 id
  丢弃、上限 3、空列表清空）、`_characters_note` 档案段落、首帧注入角色图且角色
  在前、合计超 4 张的截断、参考图档注入而首帧档不混图；软删角色在回收期内仍注入、
  过期真删后渲染自动跳过。
  同文件的 `media_dir` 夹具补了 `video_service.settings.upload_media_path` 的
  property 重定向（链式衔接与成片合成的产物存在性检查需要它）。
