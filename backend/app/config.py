"""通过 pydantic-settings 管理应用配置。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """从环境变量 / .env 文件加载的运行时配置。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 应用
    APP_NAME: str = "yangvis"
    PORT: int = 18099
    # yangvis.* 日志级别。排障时改 DEBUG 重启即可，不用动代码。
    LOG_LEVEL: str = "INFO"

    # 数据库
    DB_HOST: str = "localhost"
    DB_PORT: int = 3306
    DB_USER: str = "root"
    DB_PASSWORD: str = "password"
    DB_NAME: str = "noetix_tool"

    # Qdrant
    QDRANT_HOST: str = "localhost"
    QDRANT_PORT: int = 6333
    QDRANT_TIMEOUT: float = 20.0

    # 知识库入库相关限制。
    KB_MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MB
    KB_EMBED_BATCH_SIZE: int = 16
    # 余弦分数低于该阈值的命中结果会在拼 prompt 之前被丢弃。
    # 基于弱相关的文本作答，比什么都不说更糟糕。
    KB_SCORE_THRESHOLD: float = 0.3

    # 知识库 · 代码仓库同步。
    # 本地浅克隆根目录：{owner_id}/{repo_id}/{work,id_key,known_hosts}。
    # 里面会短暂出现解密后的私钥，按 0700 创建，不与静态目录共享。
    KB_REPO_DATA_DIR: str = "data/repos"
    # 单次同步收录的受跟踪文件数上限，超出的部分跳过并计入同步报告。
    KB_REPO_MAX_FILES: int = 20000
    # 单个源文件大小上限（字节），生成文件/数据文件靠它和超长行嗅探一起挡掉。
    KB_REPO_MAX_FILE_BYTES: int = 300_000
    # clone/fetch 一条子进程的超时；整次同步的总超时。
    KB_REPO_CLONE_TIMEOUT: float = 300.0
    KB_REPO_SYNC_TIMEOUT: float = 1800.0
    # 工作区体积告警阈值（字节）：同步后实测体积超过它就在同步报告里置告警位，
    # 只提示不阻断（Git 协议无法在 clone 前询问体积）。默认 2 GB。
    KB_REPO_WORKTREE_WARN_BYTES: int = 2 * 1024 * 1024 * 1024
    # 可选主机后缀白名单（逗号分隔，空=不限），SSH 与 http(s) 同等生效。
    KB_REPO_HOST_ALLOWLIST: str = ""

    # 对话附件：单条消息最多几个、单个文件多大、文档抽取后留多少字符。
    # 文本上限同时是 prompt 预算的闸门；回放时还会再按整轮总预算裁剪。
    CHAT_MAX_ATTACHMENTS: int = 6
    CHAT_MAX_ATTACHMENT_BYTES: int = 10 * 1024 * 1024  # 10 MB
    CHAT_MAX_IMAGE_BYTES: int = 5 * 1024 * 1024  # 5 MB，base64 后还有约 1/3 膨胀
    CHAT_ATTACHMENT_MAX_CHARS: int = 60_000

    # 认证（自建；见 docs/智能客服-RAG-设计方案.md §7）
    #
    # AUTH_JWT_SECRET 故意不给可用的默认值：值为空时 create_app() 会在启动阶段
    # 立刻失败。一旦提供默认值，它迟早会在某个环境里被原样留下，那时任何人都能
    # 自行签发管理员 token。
    AUTH_JWT_SECRET: str = ""
    AUTH_JWT_ALGORITHM: str = "HS256"
    AUTH_TOKEN_TTL: int = 43200  # 秒，12 小时

    # 登录安全：图形验证码 + 防爆破锁定。验证码是用 ENCRYPTION_KEY 加密的
    # 无状态令牌（services/captcha.py），失败计数在进程内存
    # （services/login_guard.py 有多 worker 下额度放大的说明），都不落库。
    AUTH_CAPTCHA_TTL: int = 300  # 验证码有效秒数
    AUTH_CAPTCHA_LENGTH: int = 4
    # 同一「账号 + IP」在该时间窗内失败达到上限即锁定相同时长。
    AUTH_LOGIN_MAX_FAILURES: int = 5
    AUTH_LOGIN_LOCK_SECONDS: int = 600
    # 同一 IP 在一个窗口内的失败总上限：挡「锁了一个账号就换下一个」的喷洒。
    AUTH_LOGIN_IP_MAX_FAILURES: int = 30

    # 可选的初始管理员，仅在 sys_user 表为空时使用。
    BOOTSTRAP_ADMIN_USERNAME: str = ""
    BOOTSTRAP_ADMIN_PASSWORD: str = ""

    # 用于保护已存储的模型 API key 的 Fernet 密钥。规则与 JWT secret 相同：
    # 不设默认值，因为一旦它被悄悄轮换，所有已存储的 key 都将无法解密。
    ENCRYPTION_KEY: str = ""

    # 调用用户自行配置的模型服务商时的出站请求设置。
    MODEL_HTTP_TIMEOUT: float = 30.0
    # 流式对话单独放宽：这里的超时是「两个字节之间」的间隔上限（httpx read
    # timeout），而推理模型憋思维链、长工具调用后重新起笔，都可能几十秒不吐
    # 字；用连通性测试那档 30 秒会把正常的慢回答误判成超时。连通性测试与
    # embeddings 仍走 MODEL_HTTP_TIMEOUT。
    CHAT_MODEL_TIMEOUT: float = 180.0

    # AI 网关（对外统一密钥 → 多个上游厂商的 OpenAI 兼容转发）。
    #
    # 读超时给得很宽：流式回答的总时长取决于上游模型，几十秒很正常，而 httpx 的
    # read timeout 是「两个字节之间」的间隔上限，不是整条流的总时长。
    AI_GATEWAY_CONNECT_TIMEOUT: float = 10.0
    AI_GATEWAY_READ_TIMEOUT: float = 300.0
    # 是否把请求/响应正文写进 ai_call_log。关掉后只剩 token、耗时、状态码这些
    # 元数据——正文里可能包含调用方的业务数据，部署者按需取舍。
    AI_GATEWAY_LOG_PAYLOAD: bool = True
    # 单个正文字段的入库字符上限，超出截断并打上标记。
    AI_GATEWAY_LOG_MAX_CHARS: int = 8000
    # 同一次调用最多尝试几个上游通道（优先级故障转移）。1 表示不转移。
    AI_GATEWAY_MAX_ATTEMPTS: int = 3
    # 对外公布的站点 origin，例如 https://ai.nanwa.xyz——网关单独挂一个域名时，
    # 管理页显示的接入地址要以它为准，而不是管理员当前访问控制台用的那个域名。
    # 留空则按管理请求自己的 origin 推导（前后端同源部署时的默认情况）。
    AI_GATEWAY_PUBLIC_ORIGIN: str = ""

    # Auto 模型（对外保留名 ``auto``）：按请求特征 + 路由上定义的标签从候选池里选。
    # 规则能定出「必须能看图、必须会调工具」，但定不出「这是道数学题还是句寒暄」；
    # 后者问一次上游模型做分类。关掉它就只按规则与优先级选，不产生这次额外请求。
    AI_GATEWAY_AUTO_LLM: bool = True
    # 分类那一次请求的读超时。它在用户请求的关键路径上，宁可退化成「按优先级选」
    # 也不能把整次调用拖住，所以比转发本身窄得多。
    AI_GATEWAY_AUTO_CLASSIFY_TIMEOUT: float = 8.0
    # 喂给分类器的正文上限（取最后一条用户消息）。判断任务类型不需要全文。
    AI_GATEWAY_AUTO_CLASSIFY_CHARS: int = 1200

    # 智能运维
    OPS_SSH_TIMEOUT: float = 15.0
    OPS_CMD_TIMEOUT: float = 20.0
    # AI 运维助手的单条命令超时。du/find 这类盘点命令在大磁盘上动辄几分钟，
    # 用交互通道的 20 秒会被误杀；120 秒也不够（一次全盘 du 就超），放宽到 5 分钟。
    # 它只作用于 AI 通道，交互终端不受影响。
    OPS_AGENT_CMD_TIMEOUT: float = 300.0
    # 单次命令回传给模型的输出上限。终端里人看多少都行，但把几 MB 的日志塞进
    # 上下文既烧钱又会把有用的信息挤掉。
    OPS_OUTPUT_LIMIT: int = 8192
    OPS_SQL_ROW_LIMIT: int = 200
    # 「导出全部」的单次行数上限。导出本身是分批取的，内存按一批计，这个上限
    # 守的是耗时和落盘大小；超了直接拒，让用户先加筛选条件而不是悄悄给个半截文件。
    OPS_EXPORT_MAX_ROWS: int = 200000
    # 「一键备份」的整库行数上限。备份逐表数过行数才开始写文件，超了直接拒——
    # 半截文件的杀伤力在于它看起来是完整的。结构备份不受这个上限约束。
    OPS_BACKUP_MAX_ROWS: int = 1000000
    # 备份存进百度网盘时的字节上限。网盘上传吃的是整份 bytes，按 4MB 切片、
    # 每片一次 60 秒超时的 HTTP 请求，所以这个上限守的是服务端内存与上传时长。
    OPS_BACKUP_MAX_BYTES: int = 64 * 1024 * 1024
    # 「还原备份 / 导入 SQL」的字节上限。脚本要先整份读进来才能拆句（拆分器和
    # 安全网关共用同一把扫描器，切不成流式），这个上限守的是服务端内存；超了
    # 明确拒绝，让用户拆文件按表还原，而不是跑到一半 OOM。
    OPS_RESTORE_MAX_BYTES: int = 64 * 1024 * 1024
    # 还原会话的单句超时。备份文件里一条多行 INSERT 可能几十万行，按交互通道
    # 的 20 秒会「客户端先松手、服务端还在写」——那是最坏的一种假失败。
    # 它同时是这条会话的 socket 读写超时与 MAX_EXECUTION_TIME。
    OPS_RESTORE_TIMEOUT: float = 300.0
    # WebSocket 入场票的有效期。它只需要活到握手完成，给 60 秒已经很宽裕。
    OPS_WS_TICKET_TTL: int = 60
    # 浏览器断开后，终端会话在服务端继续存活的秒数。超时内重连（刷新页面、
    # 网络抖动、空闲掉线）能接回原来的 shell 并回放画面；0 表示断线即销毁。
    OPS_TERMINAL_TTL: int = 1800
    # SSH keepalive 间隔（秒）。空闲长连接会被 NAT/防火墙或 sshd 的
    # ClientAlive 策略掐断（表现为 WinError 10054），定期发心跳保活；0 关闭。
    OPS_SSH_KEEPALIVE: int = 25
    # AI 提议写操作后等待用户点确认的时间。超时按「未批准」处理。180 秒太紧：
    # 卡片上那段「影响范围」常常要读要想要，还要去确认目标对不对，读着读着就
    # 超时了，只能让 AI 重新提议一遍。放宽到 15 分钟。
    OPS_CONFIRM_TIMEOUT: float = 900.0
    # SFTP 远程文件浏览器。上传按块流式读入（Starlette 对超 1MB 的 multipart
    # 自动落临时盘），这个上限是边传边计数的字节上限，不再是内存上限；
    # 单请求内存占用约为 OPS_SFTP_CHUNK_SIZE × OPS_SFTP_PIPELINE_REQUESTS。
    # 500MB 也是网关的放行口径（nginx 侧 client_max_body_size 要略大于它，
    # multipart 信封本身还要占一点），改这里记得同步网关。
    OPS_SFTP_MAX_UPLOAD_BYTES: int = 500 * 1024 * 1024
    # 单次列目录的条目上限，超出截断并标记 truncated，防止巨型目录拖垮面板。
    OPS_SFTP_LIST_LIMIT: int = 2000
    # 上传/下载流式传输的块大小。不得调大：OpenSSH 收到超过 256KB 的单条
    # SFTP 消息会直接断开连接（写路径靠 asyncssh 按服务端 write_len 自动再
    # 切分兜底）。
    OPS_SFTP_CHUNK_SIZE: int = 256 * 1024
    # SFTP 读写窗口内的并发请求数。和 CHUNK_SIZE 一起决定单条传输的内存上界
    # （默认 8 × 256KB = 2MB），也决定高延迟链路下的吞吐。
    OPS_SFTP_PIPELINE_REQUESTS: int = 8
    # 打开 SFTP 会话的等待上限。SSH 建连那一步自有 OPS_SSH_TIMEOUT 兜底，但这
    # 一步没有：对端会话数打满（OpenSSH 的 MaxSessions）时新通道请求会被静默
    # 丢弃，没有超时就是一次「点一下转圈转到天荒地老」。
    OPS_SFTP_OP_TIMEOUT: float = 30.0
    # 上传/下载的停顿看门狗：连续这么久没有新字节进出，判定这条传输已经死了。
    # 掐的是「不动」，慢但在动的长传输不受影响——大文件本来就该跑几十分钟。
    OPS_SFTP_STALL_TIMEOUT: float = 60.0

    # 智能办公 · 百度网盘（xpan 开放平台）。三项任一为空白 = 网盘功能未启用，
    # 前端会隐藏绑定入口。AppKey/SecretKey 在开放平台控制台申请；APP_NAME 是
    # 控制台里的应用目录名，用户的文件只能落在网盘 /apps/<APP_NAME>/ 之下。
    BAIDU_NETDISK_APP_KEY: str = ""
    BAIDU_NETDISK_SECRET_KEY: str = ""
    BAIDU_NETDISK_APP_NAME: str = ""
    # oob = 用户在授权页手动复制授权码回来粘贴，不需要公网回调地址。
    BAIDU_NETDISK_REDIRECT_URI: str = "oob"

    # 联网搜索：博查 Bocha（https://open.bochaai.com），供对话的 web_search
    # 本地工具使用。留空 = 该工具返回「未启用」提示而不是报错（与网盘工具同口径）。
    BOCHA_API_KEY: str = ""
    BOCHA_SEARCH_URL: str = "https://api.bochaai.com/v1/web-search"
    BOCHA_TIMEOUT: float = 20.0
    # 每次返回的结果条数。它同时是模型上下文预算的闸门，摘要会整段进 prompt。
    BOCHA_RESULT_COUNT: int = 8

    # 网页读取（fetch_webpage 本地工具）：服务端代抓公网网页/PDF。超时给得比
    # 博查略宽，慢站点也能读；字节上限守内存，超出直接拒而不是悄悄截断正文。
    WEB_FETCH_TIMEOUT: float = 25.0
    WEB_FETCH_MAX_BYTES: int = 5 * 1024 * 1024

    # 移动 App（yangvis-app）拉取历史通知的静态访问令牌。App 不走带验证码的
    # 登录流，靠这个长期令牌做 Bearer 鉴权；留空 = /app 消息端点直接回 404，
    # 不对外暴露功能存在。轮换只需改环境变量后重启，不涉及数据库。
    NOTIFY_APP_TOKEN: str = ""
    # 专用端点的归属范围。必须与令牌同时配置，绝不允许一个静态令牌读取全站通知。
    NOTIFY_APP_OWNER_ID: int | None = None

    # 智能办公 · 幻灯片
    # 用户上传媒体的本地磁盘目录，留空则用 <backend>/uploads。Docker 部署必须
    # 把它挂成卷——镜像里的 /app 是构建产物，重建即丢。
    UPLOAD_MEDIA_DIR: str = ""
    # 对外暴露的路径前缀，实际静态挂载在 main.py 里注册。图片 URL 不带鉴权：
    # 放映文档里的 <img> 是浏览器自己发的请求，带不上 Authorization 头。文件名
    # 用随机 id，靠「猜不到」而不是「拦得住」，不放心的部署应把它挂在自己的
    # 反向鉴权层后面，或改走数据库存 data URI 的路子。
    UPLOAD_MEDIA_URL: str = "/uploads"
    SLIDE_MAX_IMAGE_BYTES: int = 5 * 1024 * 1024
    SLIDE_MAX_IMAGES_PER_DECK: int = 24
    # 喂给模型的材料全文上限。幻灯片只要骨架，比简历留得少。
    SLIDE_MAX_SOURCE_CHARS: int = 16000

    # 智能应用 · 短视频（火山方舟 Ark 图片 / 视频生成）
    # 在途作业上限。方舟个人版账号级最大并发是 3，这里默认压到 2：留出 1 个位子
    # 给控制台上手工发的一次重试，也避免一次「全片重渲」把配额吃满之后，同账号其
    # 他请求只能在方舟那边排队到超时。真正兜底的是上游 429 —— 作业会退回 queued
    # 下一轮再试，而不是失败。
    # 图片同一档：那 3 个位子是账号级共享的，不是「视频 3 + 图片 3」。一期只渲首帧
    # （视频那一档还没有入口），两类不会真的抢；等视频接上时要把它改成两类合起来的
    # 一个总预算，而不是各数各的 2（那等于 4，超出账号上限还会一直撞 429）。
    VIDEO_MAX_INFLIGHT: int = 2
    IMAGE_MAX_INFLIGHT: int = 2
    # 视频是异步任务，靠轮询取结果。间隔按「一条 5 秒 720p 大约半分钟出片」定的：
    # 再密也不会更快，只会白烧请求数配额。
    MEDIA_POLL_INTERVAL: float = 5.0
    MEDIA_LOOP_IDLE: float = 2.0
    # 本进程是否担当媒体作业的执行者。共享同一个库的多台机器只能有一个「是」：作业表
    # 没有跨进程认领（``_IN_FLIGHT`` 只挡得住本进程），于是谁先扫到 queued 谁就去调
    # 方舟，并把产物写进**自己**的磁盘——另一台按同一行 ``rel_path`` 只能 404，而同
    # 一条作业被两边各跑一次就是同一次渲染扣两遍钱。开发机连着线上库时设成 false。
    MEDIA_JOB_LOOP_ENABLED: bool = True
    # 单条作业的最长寿命。方舟的 execution_expires_after 默认 172800 秒（48 小时），
    # 超过这个时间还没拿到终态就本地判死，免得一条卡住的作业永久占着并发位子。
    MEDIA_JOB_STALE_SECONDS: int = 48 * 3600
    MEDIA_HTTP_TIMEOUT: float = 60.0
    MEDIA_DOWNLOAD_TIMEOUT: float = 180.0
    # 转存上限。方舟侧的限制是图 <30MB、视频输入 <200MB，输出视频按 4K/30 秒也远
    # 不到这个数；超出说明 URL 被换成了别的东西，直接判失败而不是往盘里灌。
    MEDIA_IMAGE_MAX_BYTES: int = 30 * 1024 * 1024
    MEDIA_VIDEO_MAX_BYTES: int = 200 * 1024 * 1024
    # 首帧 / 参考图怎么交给方舟：``data_url`` 读本地文件转 base64 内联进请求体，
    # ``public_url`` 拼 PUBLIC_MEDIA_BASE_URL 出公网地址。默认前者——uploads/ 目录
    # 本来就不带鉴权，而且本地开发时它对手上的服务器根本不可达。
    MEDIA_IMAGE_TRANSPORT: str = "data_url"
    PUBLIC_MEDIA_BASE_URL: str = ""
    # 一个项目的镜头数上限：既是内存闸门，也是成本闸门（一镜一个视频任务）。
    VIDEO_MAX_SHOTS: int = 12
    # 素材库：单条素材落盘前的大小闸门，与一个账号的条数上限。生产那台机器盘很紧，
    # 而视频素材比图片更容易把一个目录撑满，所以宁可拒绝也别写半个文件。
    MATERIAL_MAX_IMAGE_BYTES: int = 10 * 1024 * 1024
    MATERIAL_MAX_VIDEO_BYTES: int = 50 * 1024 * 1024
    MATERIAL_MAX_PER_OWNER: int = 200
    # 删除后的撤销窗口（秒）：这段时间里行与文件都还在，只是不再出现在列表里；
    # 过期由列表请求顺手清理（懒清理，不引入后台任务）。
    MATERIAL_TRASH_TTL_SECONDS: int = 600
    # 人物库：一个账号能建多少个角色，以及一条短视频最多选几个角色进项目角色组。
    # 角色形象图会并进每镜的参考图请求（总预算 4 张），项目角色组再大只会互相干扰。
    CHARACTER_MAX_PER_OWNER: int = 50
    CHARACTER_MAX_PER_PROJECT: int = 3
    # 角色删除回收期：与素材同一套软删语义，窗口内可撤销，过期才真删行与形象图。
    CHARACTER_TRASH_TTL_SECONDS: int = 600
    # 单条提示词长度上限。方舟的硬限制是中文 500 字 / 英文 1000 词，模型给的
    # 分镜提示词经常压线，超长在入队前截断并留痕，别让整个批量被一条 400 打断。
    VIDEO_MAX_PROMPT_CHARS: int = 480
    # 产物保留天数，与 workflow_run 的 30 天同一口径：视频比幻灯片更吃盘。
    VIDEO_RETENTION_DAYS: int = 30
    # -- 成片拼接的观感参数（只作用于合成层，不改任何渲染作业） ------------------
    # 镜头边界的淡入淡出总时长：切换点前一半淡到黑、后一半从黑起来，0 = 硬切。
    # 交叉溶解要用 xfade，那是 FFmpeg 4.3 才有的滤镜，而线上 imageio-ffmpeg 0.5.1
    # 自带的是 4.2.2，所以这里只用 fade；代价是镜头边界不能再走 `-c copy` 流拷贝，
    # 整段要重编码（30 秒 720p 在低配机上几秒到几十秒）。
    VIDEO_TRANSITION_S: float = 0.3
    # 每镜从开头到结尾的递进比例（0.05 = 结尾比开头大 5%）。图生视频的镜头后半段
    # 常常趋近静止，实测 30 秒片子里有 82% 的帧几乎不动，这一档保证「没有连续两帧
    # 完全一样」；0 = 不在合成层加运动。0.05 配两倍内部分辨率实测近重复帧从 9 帧降到 1 帧。
    VIDEO_MOTION_ZOOM: float = 0.05
    # 台词比所属镜头的画面起点提前这么多秒入轨（J-cut）：声音先跨过切点，镜头边界
    # 就不会被读成「幻灯片翻页」。第一句不提前，所以只有它的槽位尾部让出这一档。
    VIDEO_AUDIO_LEAD_S: float = 0.2
    # 重编码时统一拉到的帧率：混过型号或素材时各片段帧率不一致，concat 滤镜要求
    # CFR 相同。fps 滤镜只补帧/丢帧，不动时间轴，配音槽位不受影响。
    VIDEO_COMPOSE_FPS: int = 24
    # 每条 ffmpeg 子进程的最长秒数（拼接、混音、封装各自计时）。低配机器或片段
    # 参数不一致触发重编码时可能超过 5 分钟；保留 30 分钟上限，避免正常重编码被误杀。
    PUBLISH_COMPOSE_TIMEOUT: float = 1800.0

    # 智能应用 · 短视频 · TTS 配音（方舟 OpenAI 兼容 /audio/speech）
    # 单句合成的 HTTP 超时。一次合成按镜头逐句调用，每句都是独立的短请求，
    # 不沿用 MEDIA_HTTP_TIMEOUT 之外的长档。
    TTS_HTTP_TIMEOUT: float = 60.0
    # 项目参数没指定音色时用的默认音色 ID。留空且项目也没填 = 入队时直接拒绝，
    # 不猜一个音色名写死在代码里——各家 TTS 模型的音色字表随型号不同。
    TTS_DEFAULT_VOICE: str = ""
    # 单句音频落盘前的大小闸门：一句十几秒的 mp3 通常不到百 KB，超 10MB 说明
    # 返回的不是语音（错误页/别的文件），判失败比灌进 ffmpeg 再报玄学错诚实。
    TTS_AUDIO_MAX_BYTES: int = 10 * 1024 * 1024
    # 台词比镜头槽位长时，最多加速到几倍。atempo 单级支持 0.5-2.0，这里压在 1.6：
    # 再快机器味盖过人声，不如明确失败让人删台词或加长镜头。
    TTS_MAX_ATEMPO: float = 1.6
    # 配音轨统一重采样到这个采样率再编码 AAC，避免各句 mp3 采样率不一致。
    TTS_SAMPLE_RATE: int = 44100
    # 同一镜里多轮角色对白之间的停顿（秒）：给对话留出换气口，不然两句人声首尾
    # 粘在一起像抢答。只作用于一镜多轮的拼接，单句镜头不受影响。
    TTS_TURN_GAP_S: float = 0.22

    # MCP 集成端点（把短视频分镜的读写能力暴露给外部 AI agent）。
    # 留空 = 不挂载 MCP server，/api/mcp-integration 路径整体不存在，默认关闭；
    # 配置后外部 agent 凭「Authorization: Bearer <token>」连接 streamable-http 端点。
    # 生成：python -c "import secrets; print(secrets.token_urlsafe(32))"
    MCP_SERVER_TOKEN: str = ""
    # 该令牌绑定的账号 id：MCP 工具一律以这个 owner 身份读写，与 NOTIFY_APP_TOKEN
    # 同一静态令牌模式。留空或账号不存在/被禁用时端点拒绝服务。
    MCP_SERVER_OWNER_ID: int | None = None
    # DNS rebinding 防护的 Host 白名单，逗号分隔，支持「域名:*」通配端口
    # （如 yangvis.nanwa.xyz:*）。留空时只放行本机回环（localhost/127.0.0.1/[::1]）；
    # 经域名或反代暴露时必须把对外 Host 显式加进来，否则 MCP 客户端会收到 421。
    MCP_SERVER_ALLOWED_HOSTS: str = ""

    # 智能应用 · 创作（写小说 / 写文章）
    # 一个账号能建多少部作品，以及一部作品最多多少个正文块（小说章节 / 文章段落）。
    WRITING_MAX_WORKS_PER_OWNER: int = 100
    WRITING_MAX_PARTS_PER_WORK: int = 200
    # 大纲节点总数上限（卷 + 章 / 段落一起算），既是内存闸门也防模型失控输出。
    WRITING_OUTLINE_MAX_NODES: int = 120
    # 灵感/主题原文的入库上限。
    WRITING_BRIEF_MAX_CHARS: int = 20000
    # 单章/单段目标字数上限，防生成请求把 token 预算撑爆；正文入库的硬闸门另设一个。
    WRITING_PART_TARGET_MAX_WORDS: int = 6000
    WRITING_PART_CONTENT_MAX_CHARS: int = 30000
    # 喂给模型的上下文窗口闸门（M3 章节生成用），M1 先登记常量。
    WRITING_CONTEXT_MAX_CHARS: int = 12000

    @property
    def database_url(self) -> str:
        # 凭据做 percent-encode：密码里若包含 '@'、'/' 或 ':'，否则会被解析成
        # host 的一部分，报出来的是让人摸不着头脑的 DNS 失败而不是认证错误。
        user = quote_plus(self.DB_USER)
        password = quote_plus(self.DB_PASSWORD)
        return (
            f"mysql+pymysql://{user}:{password}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}?charset=utf8mb4"
        )

    @property
    def upload_media_path(self) -> Path:
        """用户上传媒体的落盘目录（绝对路径，可能不存在，由写入方 mkdir）。

        默认按代码位置而不是 cwd 解析：Gunicorn 与本地脚本的工作目录并不一致，
        按 cwd 会把同一批图片写成两个互不可见的目录。
        """
        configured = self.UPLOAD_MEDIA_DIR.strip()
        if configured:
            return Path(configured).expanduser().resolve()
        return Path(__file__).resolve().parent.parent / "uploads"


@lru_cache
def get_settings() -> Settings:
    return Settings()
