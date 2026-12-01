"""SQLAlchemy ORM 实体定义。

覆盖自建认证（P0）、模型配置与智能体（P1）以及知识库（P2）。聊天相关的表
随 P3 一起落地。
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

# SQLite 没有自增的 BIGINT，所以在 SQLite 上退回用 INTEGER；
# MySQL 上仍然是 BIGINT AUTO_INCREMENT。
_PK = BigInteger().with_variant(Integer, "sqlite")

# MySQL 的 TEXT 上限只有 64 KB，单个上传的文档很容易就超过这个大小。
_LONG_TEXT = Text().with_variant(MEDIUMTEXT, "mysql")


class SysUser(Base):
    """本地账号。用于替代上游平台的身份体系（见 §7.1）。"""

    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    nickname: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 运维写通行证：能对共享台账资产产生变更（AI 写确认、PTY、文件写、控制台
    # 写语句）的开关。闸门判定是 is_admin or ops_write（管理员是天然超集）。
    ops_write: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<SysUser id={self.id} username={self.username!r}>"


class ModelConfig(Base):
    """某个用户连接某个模型服务商所需的信息。

    按用户隔离（``owner_id``），并按 ``purpose`` 拆分，这样聊天模型和 embedding
    模型可以各自独立配置。
    """

    __tablename__ = "model_config"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)

    # Fernet 加密后的密文；任何 API 响应里都不会暴露。
    api_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary(1024), nullable=True)

    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 通过实际探测服务商测出来的，而不是写死：Qdrant collection 会按这个维度
    # 创建，一旦建好就没法再改。
    vector_size: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # 记录保存的这套凭据是否真的验证通过过。
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_test_error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 思维链怎么处理：``auto``＝上游发了才展示；``on``＝额外把 ``request_extra`` 并进
    # 请求体再展示；``off``＝解析层直接丢掉，连客户端都不装 reasoning 分支。各家
    # 「开启思考」的参数名不一样（enable_thinking / thinking.type / reasoning_effort），
    # 所以 ``request_extra`` 只留一个透传口由配置的人自己填，代码不猜厂商。
    reasoning_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="auto"
    )
    request_extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # 采样温度：0-100 整数，调用时 /100 传给模型。这里是「模型硬约束」——某些
    # 服务商（Kimi 的某些模型只接受 1）只能在模型这一层规定，设了值就盖过所有智能体。
    # NULL 表示模型不设限，由智能体的温度决定。embedding 模型不用这个字段。
    temperature: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # 是否接受图片输入。由配置的人按服务商文档声明，不做自动探测：把图片发给
    # 纯文本模型会被上游整条拒绝，而失败发生在用户已经按下发送之后。
    supports_vision: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ModelConfig id={self.id} owner={self.owner_id} purpose={self.purpose!r}>"


class Agent(Base):
    """可供选择的助手人设。

    内置智能体以 ``owner_id = 0`` 预置，所有人都能看到但谁都改不了；用户自建的
    智能体则挂在真实的 owner 上。
    """

    __tablename__ = "agent"
    __table_args__ = (UniqueConstraint("owner_id", "slug", name="uk_owner_slug"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, default=0)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)

    # 回答是否必须基于从知识库里检索到的 chunk。
    use_knowledge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # 是否给主对话挂运维只读工具（服务器只读命令 / 数据库只读查询）。
    # 写操作不在此列：写确认要同进程等用户点按钮，SSE 通道做不到，
    # 所以这里只读是硬约束（见 services/chat_ops.py）。
    use_ops: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 是否在回答时注入该用户的长期记忆（user_memory），并在回答后从对话里
    # 提取新记忆。记忆属于用户而不属于智能体，这里只是「这个人设要不要用」。
    use_memory: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 是否出现在主对话的智能体选择器里。功能自带的人设（运维专家、简历分析这类
    # 由对应模块在后台调用的）不在对话里展示，但停用它们不影响后台调用。
    chat_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # 采样温度：0-100 整数，调用时 /100 传给模型；NULL 表示「跟随模型配置」。
    # 这是智能体偏好——模型配置里设了温度时以模型为准（见 resolve_temperature()）。
    temperature: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Agent id={self.id} slug={self.slug!r} builtin={self.is_builtin}>"


class AgentVersion(Base):
    """智能体配置的一个不可变版本快照。

    人设每次被保存（或内置智能体随代码升级改变）就**追加**一行，永不改写：
    工作流每一步开跑时绑定当时的版本号（见 ``workflow_run_step.agent_version``），
    历史运行永远对得上当时的 ``system_prompt`` 与温度，不被后来的编辑追着改。

    ``snapshot`` 是自足的：智能体被删除后版本行仍然保留（与评测的 Rubric 快照
    同一取舍），旧运行的现场照样能打开当时的人设。
    """

    __tablename__ = "agent_version"
    __table_args__ = (UniqueConstraint("agent_id", "version", name="uk_agent_version_no"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    # 冗余 owner：内置为 0；读取版本列表时按人收敛，不必先 join agent 表。
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    agent_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 该智能体名下单调递增的版本号，从 1 开始。
    version: Mapped[int] = mapped_column(Integer, nullable=False)

    # {"name","description","system_prompt","temperature","use_knowledge",
    #  "use_ops","use_memory","chat_visible"}：影响模型输出的人设字段全在这里；
    # enabled / sort_order 只是展示开关，不入快照、不因此产生新版本。
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AgentVersion agent={self.agent_id} v{self.version}>"


class KbProject(Base):
    """知识库顶层：项目 → 类型 → 文档。

    项目是聊天时选择知识库的边界：用户先选项目，然后才能选该项目下的知识类型。
    这样两个项目里可以有相同名字的类型，但文档永远不会互相串。
    """

    __tablename__ = "kb_project"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uk_project_owner_name"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KbProject id={self.id} owner={self.owner_id} name={self.name!r}>"


class KnowledgeType(Base):
    """用户定义的知识分类，属于某个项目，用来对文档分组。"""

    __tablename__ = "knowledge_type"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 默认给 0 是为了让这个列在已有表上新增时不需要重写整张表；
    # bootstrap.migrate_schema() 会把每一行补上真实的 project_id，补完之后
    # 0 不会再出现。
    project_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("idx_type_owner_project", "owner_id", "project_id"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KnowledgeType id={self.id} owner={self.owner_id} name={self.name!r}>"


class KbDocument(Base):
    """上传的文档及其提取出的文本。

    ``content`` 有意持久保留而不是索引完就丢：切换 embedding 模型时需要全量
    重新索引，如果没有在手的文本数据，唯一的办法就是让用户重新上传所有文档。
    """

    __tablename__ = "kb_document"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 给未来的全组织知识库预留的；现在不产生任何成本，而且能保证改动只局限在
    # service 层。
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="private")

    type_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 512 是给代码仓库里的深包路径留的：Java 包路径 + 长类名经常超过 255。
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)

    # upload（上传文档）| repo（代码仓库同步的源文件）。老行由迁移 DEFAULT 归类。
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="upload")
    # 仓库文件非空；上传文档恒 NULL。
    repo_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # Git blob SHA（40 位 sha1；列留 64 兼容将来 sha256 仓库），增量同步的对账依据。
    blob_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 按扩展名归一的语言标识（py/ts/java…），代码切片与展示用。
    language: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # pending（待处理）| indexing（索引中）| ready（就绪）| error（出错）
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("idx_doc_owner_type", "owner_id", "type_id"),
        Index("idx_doc_owner_repo", "owner_id", "repo_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KbDocument id={self.id} owner={self.owner_id} status={self.status!r}>"


class KbChunk(Base):
    """文档的一个切片，在 Qdrant 里对应一个 point。"""

    __tablename__ = "kb_chunk"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    doc_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Qdrant point id（UUID 字符串），存下来是为了能单独从向量库里删除某个
    # chunk，不需要重新扫描整个 collection。
    point_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 代码分片的源码定位（1-based，含端点）；散文分片恒为 NULL。
    line_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 所属符号，如 KnowledgeService.index_document；散文分片恒 NULL。
    symbol: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("idx_chunk_owner_doc", "owner_id", "doc_id"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KbChunk id={self.id} doc={self.doc_id} seq={self.seq}>"


class KbIndexState(Base):
    """记录用户当前的 Qdrant collection 是用哪个 embedding 模型创建的。

    Qdrant collection 在创建时固定了向量维度。更糟的是，用一个*不一样但维度
    相同*的模型去查，不会报任何错——cosine 分数照算，但结果全是噪声。这一行
    就是用来发现这种不匹配的。
    """

    __tablename__ = "kb_index_state"

    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    collection_name: Mapped[str] = mapped_column(String(64), nullable=False)
    embed_model_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # base_url + model_name 的指纹；每次搜索前会拿它做比对。
    embed_model_sig: Mapped[str] = mapped_column(String(256), nullable=False, default="")

    vector_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    doc_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # uninitialized（未初始化）| indexing（索引中）| ready（就绪）
    # | rebuilding（重建中）| error（出错）
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uninitialized")
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KbIndexState owner={self.owner_id} status={self.status!r}>"


class KbRepo(Base):
    """接入知识库的一个 Git 仓库，与一个知识类型 1:1 绑定。

    同步就是把远端某个 commit 下的受跟踪源码文件物化成一批 ``KbDocument``
    （``source='repo'``），之后的切片、embedding、检索全部走文档的既有链路。
    SSH deploy 私钥以 Fernet 密文存储，主机公钥按 TOFU 钉死在本行。
    """

    __tablename__ = "kb_repo"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # 1:1：删类型即删仓库；一个类型不允许混放上传文档与仓库文件。
    type_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)

    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # ssh_key（每仓库独立 deploy key）| http_token（http(s) + 个人访问令牌）
    # | none（匿名 http(s)）。
    auth_type: Mapped[str] = mapped_column(String(16), nullable=False, default="ssh_key")
    # 规范化后的地址，永不包含凭据。
    remote_url: Mapped[str] = mapped_column(String(512), nullable=False)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # OpenSSH PEM 私钥的 Fernet 密文；任何 API 都不回读。
    private_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary(8192), nullable=True)
    # http_token 认证的个人访问令牌（Fernet 密文）；传输时经 git credential
    # store 文件注入，不进 URL、argv 与日志，任何 API 都不回读。
    http_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary(2048), nullable=True)
    # 令牌配套用户名：多数平台任意非空即可（默认 x-access-token），Gitee 等
    # 个别平台要求真实用户名，故允许用户显式给。不是秘密。
    http_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 公钥不是秘密，详情页可随时查看/复制（供用户去 Git 服务登记 deploy key）。
    public_key: Mapped[str | None] = mapped_column(Text, nullable=True)

    # TOFU：known_hosts 格式的一行（可能多行，rsa/ed25519 各一），与给人看的
    # SHA256 指纹；指纹变化时同步失败，必须经 retrust 显式更新。
    known_hosts: Mapped[str | None] = mapped_column(Text, nullable=True)
    host_fingerprint: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # 用户自定义排除 glob，换行分隔；与内置默认排除取并集。
    exclude_globs: Mapped[str | None] = mapped_column(Text, nullable=True)

    # pending | syncing | ready | error
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)
    head_commit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # {added, changed, removed, skipped, indexed_chunks, duration_ms, commit?}
    last_sync_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("idx_repo_owner", "owner_id"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<KbRepo id={self.id} owner={self.owner_id} name={self.name!r}>"


class ChatConversation(Base):
    """用户与某个智能体之间的一轮会话线程。"""

    __tablename__ = "chat_conversation"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="新会话")

    # 当前使用的智能体。保持可空，这样删掉一个智能体不会把会话历史一起带走。
    agent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # 检索范围，持久化下来是为了重新打开会话时能还原出当初回答所依据的那个
    # 项目和那批知识类型。
    project_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # 一组 knowledge_type id；为 null 表示「该项目下的全部类型」。
    type_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 本次会话选用的对话模型配置；为 null 表示跟随「设置」里的默认对话模型。
    model_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # 会话级记住的可选工具：本地工具 key（services/tools 注册）与挂载的
    # mcp_server.id 列表；NULL/空数组都表示未选。与 workflow.mcp_server_ids 同义。
    local_tool_keys: Mapped[list | None] = mapped_column(JSON, nullable=True)
    mcp_server_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 绑定的运维目标（server | database + ops_server/ops_database 的 id）。
    # 为 null 表示普通对话；有值表示这是从运维页发起的问答会话，工具箱绑定到
    # 这一个目标上，且不出现在主对话的会话列表里。
    ops_target_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ops_target_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ChatConversation id={self.id} owner={self.owner_id}>"


class ChatMessage(Base):
    """单条消息。助手消息会带上生成这条回答所引用的来源。"""

    __tablename__ = "chat_message"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)

    # [{doc_id, chunk_id, filename, score}] —— 回答里 [1][2] 这些编号标记指向的
    # 内容。存下来是为了重新打开会话时依然能看到每段回答的出处。
    citations: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # [{type, detail}] 按到达顺序记录的整条回答流：文字、执行命令、思考过程。
    # content 只存纯文字，历史回放时若这里有时间线，就按它重建交错的步骤与
    # 解说；老消息没这列（为 None）时退回只渲染 content。
    timeline: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("idx_msg_conv", "conversation_id", "id"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ChatMessage id={self.id} conv={self.conversation_id} role={self.role!r}>"


class ChatAttachment(Base):
    """一条消息附带的上传文件或图片。

    上传与发送分两步：``/chat/attachments`` 先落一行（``message_id`` 为空），
    发送时由消息落库流程把它绑到刚创建的 user 消息上。文档在服务端抽取成文本
    存在 ``text`` 里，原文不入库；图片落盘并由 ``/uploads`` 静态提供，URL 靠
    随机文件名保证不可猜（与幻灯片配图同一套约定）。
    """

    __tablename__ = "chat_attachment"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    conversation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # image | file。图片走多模态 image_url，文件只喂抽取出来的文本。
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 图片在媒体目录下的相对路径；文件附件没有原文件，恒为 NULL。
    rel_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 文档抽取出的文本（图片为 NULL）。入库时已按字符上限截断，回放时还会再
    # 按总预算二次裁剪。
    text: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("idx_attachment_message", "message_id"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ChatAttachment id={self.id} kind={self.kind!r} msg={self.message_id}>"


class ChatSummary(Base):
    """一个会话「最近几轮之前」那部分历史的滚动摘要，兼作手动压缩的落点。

    回放窗口（services/chat/service.py 的 HISTORY_TURNS）之外的消息对模型不可见，
    摘要就是它们留在上下文里的唯一形式。摘要是*全量重算*出来的——默认不存
    「摘要到第几条消息」的 checkpoint，历史消息被手动改写后下一次重算自然吸收，
    任何 worker 也都能随时重算。

    例外是用户手动压缩：``cut_message_id`` 记录锚点（该 id 及之前的消息永不
    回放，回放窗口从它之后起算），锚点只前移不后退。``instruction`` 存用户
    压缩时给的额外要求（如「保留具体路径与未决错误」），自动重算沿用它。
    """

    __tablename__ = "chat_summary"

    # 一个会话至多一行摘要，主键即 conversation_id。
    conversation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)

    # 手动压缩锚点：NULL 表示这行是自动滚动摘要，回放边界按 HISTORY_TURNS 现算；
    # 非 NULL 时该 id 及之前的消息只以摘要形式存在于上下文。
    cut_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 用户发起压缩时给的额外摘要要求；NULL/空表示没有。长度对齐前端文本框。
    instruction: Mapped[str | None] = mapped_column(String(500), nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ChatSummary conv={self.conversation_id} chars={len(self.summary)}>"


class UserMemory(Base):
    """一条关于用户的长期记忆，跨会话生效。

    由后台任务从对话里提取（用户也可在设置页手动增删改），回答时注入到
    开了 ``use_memory`` 的智能体的 system prompt 里。一条记忆就是一句话，
    刻意不做结构化分类：分类体系的维护成本远超它对注入效果的贡献。
    """

    __tablename__ = "user_memory"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    content: Mapped[str] = mapped_column(String(512), nullable=False)

    # 提取出这条记忆的会话，仅用于溯源；会话删除后置空语义靠不删记忆体现——
    # 记忆属于用户，不随产生它的会话一起消失。
    source_conversation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<UserMemory id={self.id} owner={self.owner_id}>"


class OpsServer(Base):
    """一台可被运维的服务器及其 SSH 凭据。"""

    __tablename__ = "ops_server"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uk_server_owner_name"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=22)
    username: Mapped[str] = mapped_column(String(64), nullable=False)

    # password（口令）| key（私钥）
    auth_type: Mapped[str] = mapped_column(String(16), nullable=False, default="password")

    # 三个凭据字段都是 Fernet 密文，任何 API 响应里都只出现掩码。
    password_enc: Mapped[bytes | None] = mapped_column(LargeBinary(2048), nullable=True)
    private_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary(8192), nullable=True)
    passphrase_enc: Mapped[bytes | None] = mapped_column(LargeBinary(1024), nullable=True)

    # 首次连接时记下的主机公钥指纹（TOFU）。之后每次连接都比对它：
    # 用 known_hosts=None 等于关掉中间人防护，而绝大多数用户并没有现成的
    # known_hosts 可用，TOFU 是这两者之间唯一站得住的折中。
    host_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_check_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_check_error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OpsServer id={self.id} owner={self.owner_id} host={self.host!r}>"


class McpServer(Base):
    """一个可挂载到工作流上的 MCP（Model Context Protocol）服务。

    ``transport`` 决定连接方式：
    - ``stdio``：在本机起子进程，``command`` / ``args`` 定位可执行文件，
      ``env_enc`` 里的 JSON 是追加给子进程的环境变量；
    - ``sse`` / ``streamable_http``：连远端服务，``url`` 是端点，
      ``headers_enc`` 里的 JSON 是请求头（Authorization 走这里）。

    env / headers 只有 Fernet 密文落库，接口里只回逐值掩码。stdio 配置等同
    授权以后端进程权限执行命令，所以 MCP 是纯个人资产（没有 owner_id=0 的
    内置项），与模型配置同一套隔离口径。
    """

    __tablename__ = "mcp_server"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uk_mcp_owner_name"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)

    # stdio | sse | streamable_http
    transport: Mapped[str] = mapped_column(String(16), nullable=False)

    # sse / streamable_http 的服务端点。
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # stdio 的启动命令与参数（args 为 list[str]）。
    command: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    args: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 两个密钥袋：Fernet 加密的 JSON 对象。
    env_enc: Mapped[bytes | None] = mapped_column(LargeBinary(8192), nullable=True)
    headers_enc: Mapped[bytes | None] = mapped_column(LargeBinary(8192), nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_msg: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # 最近一次连通测试发现的工具快照：[{name, description, input_schema}]，
    # 随 last_test_* 一起作废/刷新。
    tools_snapshot: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<McpServer id={self.id} owner={self.owner_id} transport={self.transport!r}>"


class OpsDatabase(Base):
    """一个可被查询的数据库实例。

    默认只读；``writable`` 打开后控制台（人手敲的那条通道）可以写，
    AI 通道始终是只读的，与这个开关无关。
    """

    __tablename__ = "ops_database"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uk_database_owner_name"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)

    # mysql（含 MariaDB）| redis
    db_type: Mapped[str] = mapped_column(String(16), nullable=False, default="mysql")

    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=3306)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    password_enc: Mapped[bytes | None] = mapped_column(LargeBinary(2048), nullable=True)

    # MySQL 是库名，Redis 是编号（"0"）。类型不同但语义都是「默认落在哪」。
    db_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # 控制台写开关：False 时所有通道只读；True 时手敲通道可写（DML/DDL），
    # 元数据浏览和 AI 通道不受影响。
    writable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 台账共享的展示色（Navicat 式整行底色，树节点和页签头一起染），#rrggbb；None 不染。
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)

    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_check_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_check_error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OpsDatabase id={self.id} owner={self.owner_id} type={self.db_type!r}>"


class OpsSqlFavorite(Base):
    """用户收藏的一条 SQL / Redis 命令。

    ``database_id`` 为空表示「通用收藏」，在任何连接的查询页里都能用；
    绑定了连接的收藏只在该连接下出现。内容本身不做只读校验——收藏只是
    一段文本，真正的安全边界仍在执行时的只读网关。
    """

    __tablename__ = "ops_sql_favorite"
    __table_args__ = (Index("idx_favorite_owner_db", "owner_id", "database_id"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 收藏绑定的连接；None 表示所有连接通用的收藏。
    database_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    title: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OpsSqlFavorite id={self.id} owner={self.owner_id} title={self.title!r}>"


class OpsAuditLog(Base):
    """运维操作留痕。

    这张表是「AI 可以操作服务器」这件事的凭证：AI 到底跑过什么、哪些是用户
    点头之后才跑的，事后必须查得到。没有它，安全边界就只是一句口头承诺。
    """

    __tablename__ = "ops_audit_log"
    __table_args__ = (Index("idx_audit_owner_time", "owner_id", "created_at"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # server | database
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # user（用户在终端里手敲）| ai（模型通过工具发起）
    actor: Mapped[str] = mapped_column(String(16), nullable=False, default="user")

    command: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)

    # readonly（白名单内直接执行）| write（连接开了写开关的手敲控制台执行）
    # | confirmed（用户确认后执行）| rejected（用户拒绝）
    # | forbidden（判定为危险，直接挡下）
    # | manual（人在 PTY 终端里手敲的；success 只表示「已送达」，拿不到退出码）
    verdict: Mapped[str] = mapped_column(String(16), nullable=False, default="readonly")

    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 关联的待确认项（ops_pending_action.id）；手动执行与只读执行为 null。
    # 输出不在这里重复存——确认通道的执行结果在 ops_pending_action.result。
    pending_action_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OpsAuditLog id={self.id} actor={self.actor!r} verdict={self.verdict!r}>"


class OpsPendingAction(Base):
    """AI 提议的一条待用户确认的运维写命令。

    写确认走两阶段落库而不是在请求里干等：propose 时落一行 pending 并把回答
    正常收尾，用户点确认后由 confirm 请求自己执行并把结果写回本行。这样确认
    与执行永远发生在同一个 worker 上，gunicorn 多进程也就不再是问题；而且
    刷新页面后待确认卡片还能从表里恢复——内存方案在 WS 断开时全丢。
    """

    __tablename__ = "ops_pending_action"
    __table_args__ = (
        Index("idx_action_conv", "conversation_id", "id"),
        Index("idx_action_owner_status", "owner_id", "status"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 触发该提议的那条 assistant 消息；propose 发生在流式回答中途，只能等回答
    # 落库后回填，所以可空。历史回放靠它把确认卡片挂到对应气泡下面。
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # server | database（本期只有 server 的写命令走确认）
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    command: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)
    # AI 给用户看的中文理由：为什么要执行这条命令。
    reason: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # pending --确认--> approved --执行完--> executed | failed
    # pending --拒绝--> rejected；pending 超过确认时限未应答，读取时惰性
    # 视为 expired（启动时也会把进程重启遗留的 pending 物化成 expired）。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    # 执行输出（截断后）：续答要把结果喂回模型，历史回放要展示，都从这里取。
    result: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    exit_status: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<OpsPendingAction id={self.id} status={self.status!r}>"


class Resume(Base):
    """一份上传的简历及其 AI 分析结果。

    ``content`` 持久保留提取出的全文：重新分析和简历对比都要用到原文，
    如果只存上传时的临时文件，每次分析都得重新解析一遍 PDF/DOCX。

    「分析跑到哪了、成功还是失败」不在这一行上：那是 ``workflow_run`` 的事
    （``subject_kind='resume'`` 关联过来），接口返回的 ``status`` 由最近一次运行
    翻译而成。这里只存**产物**——报告与改进意见是业务数据，要能导出、要长期留着，
    而运行记录是执行现场。
    """

    __tablename__ = "resume"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)

    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)

    # 原文件在用户百度网盘里的位置。NULL 表示未同步——用户没绑定网盘，
    # 或上传时同步失败（同步失败不阻塞简历保存）。
    netdisk_fs_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    netdisk_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # markdown 分析报告与结构化改进意见，分开存是为了让「改进意见」能单独
    # 用列表样式呈现，而不是埋在报告正文里。
    report: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    suggestions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Resume id={self.id} owner={self.owner_id} title={self.title!r}>"


class ResumeComparison(Base):
    """一次多简历对比的结果。

    ``resume_ids`` 只是当时的快照：之后删掉某份简历，这份历史对比报告
    依然成立、可以回看。

    进度与失败原因同 :class:`Resume`：只在 ``workflow_run`` 上（``subject_kind``
    为 ``resume-comparison``），这里只存报告正文。
    """

    __tablename__ = "resume_comparison"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str | None] = mapped_column(String(128), nullable=True)
    resume_ids: Mapped[list] = mapped_column(JSON, nullable=False)

    report: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ResumeComparison id={self.id} owner={self.owner_id} resumes={len(self.resume_ids)}>"


class ResumeToolkitTask(Base):
    """一次「求职助手」生成任务（简历优化 / 匹配审计 / 面试准备等 7 类）。

    ``inputs`` 是提交时的入参快照：简历来源存的是 id 与标题，原文不进快照——
    原文体量大且生成时已经直接喂给模型了，历史记录只需要能看懂「当时用了哪份」。

    进度与失败原因同 :class:`Resume`：只在 ``workflow_run`` 上（``subject_kind``
    为 ``resume-toolkit``），这里只存报告正文。
    """

    __tablename__ = "resume_toolkit_task"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # optimize | career-match | jd-match | interview-prep | portfolio-plan |
    # salary-negotiation（合法值见 services/resume.py 的 TOOLKIT_KINDS）
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)

    report: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ResumeToolkitTask id={self.id} owner={self.owner_id} kind={self.kind!r}>"


class ResumeDoc(Base):
    """一份在线编辑的简历（简历工作台）。

    与 :class:`Resume`（上传 PDF/Word 做 AI 分析的那条线）是两个域：这条线
    的简历由用户在页面上逐模块搭建，整份结构以一个 JSON 文档存着——模块
    （个人信息 / 工作 / 项目 / 教育 / 技能）的顺序也在文档里。条目量级是几条
    到十几条、没有跨文档检索条目的需求，拆子表只会带来 join 与级联，同
    :class:`InterviewRecord` 的 questions 一个取舍。

    富文本字段存的是经过白名单消毒的 HTML 片段（消毒在 service 层做）。
    """

    __tablename__ = "resume_doc"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(128), nullable=False)
    doc: Mapped[dict] = mapped_column(JSON, nullable=False)

    # 「保存到简历」同步过去的 resume 行 id（弱关联，不加外键：简历库那侧
    # 被删后这里自然失效，下次同步按缺失重新建一行）。NULL=还没同步过。
    resume_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ResumeDoc id={self.id} owner={self.owner_id} title={self.title!r}>"


class InterviewRecord(Base):
    """一场面试的记录及其问题清单。

    ``questions`` 是整个 JSON 子列表而不是子表：一场面试的题目量级是几十条，
    没有跨记录检索题目的需求，独立子表只会带来 join 和级联的复杂度。每题带一
    个服务端生成的 ``qid``，题目级的增删改和 AI 参考答案回写都按 qid 寻址，
    不依赖数组下标——下标在「删题的同时另一题正在生成答案」时会发生漂移。

    每题只存 ``ref_answer``（参考答案正文）。生成进度与失败原因在
    ``workflow_run`` 上（``subject_kind`` 为 ``interview-question``、
    ``subject_ref`` 为 qid），序列化时按题的最近一次运行翻译成 ``ref_status`` /
    ``ref_error``——以前 JSON 里的 ``ref_status`` 与运行记录各写一份状态，
    一次生成两个事实源，重启时两边还要各自收尾。
    """

    __tablename__ = "interview_record"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    company: Mapped[str] = mapped_column(String(128), nullable=False)
    position: Mapped[str] = mapped_column(String(128), nullable=False)
    interview_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 一面/二面/HR面 之类，自由文本：各公司的轮次叫法没有标准可枚举。
    round: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # pending（待定）| passed（通过）| failed（未通过）| offer（已 offer）
    result: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # 整场面试的复盘备注。
    notes: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    # [{qid, question, my_answer, note, ref_answer}]
    questions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<InterviewRecord id={self.id} owner={self.owner_id} company={self.company!r}>"


class SlideDeck(Base):
    """一份幻灯片：材料快照 + 结构化页面 + 渲染出的 HTML。

    ``slides`` 是唯一事实源，页面级增删改按服务端发放的 ``sid`` 寻址（与
    :class:`InterviewRecord` 的 ``qid`` 同一约定，数组下标在并发增删时会漂移）。

    ``html`` 是每次写入时由 ``services/slides/html.py`` 从 slides 确定性重渲染
    的自包含文档：预览、放映、导出三个入口都只读这一份，不会出现「看到的和
    下载的不是同一套渲染」；因此它派生自 slides，永远不单独接受写。

    ``source_text`` / ``assets`` 是生成当时的材料快照——文档抽取出的纯文本进
    ``source_text``，重新生成只读这份快照。配图则落在服务器本地磁盘
    （``services/slides/store.py``），这里只存相对路径与对外 URL，所以数据库不
    跟着图片一起膨胀，网页上的图片也能直接用 ``<img>`` 浏览。

    生成进度与失败原因在 ``workflow_run`` 上（``subject_kind`` 为 ``slide-deck``），
    与 :class:`Resume` 同一取舍：这一行只存产物。
    """

    __tablename__ = "slide_deck"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 用户对这次生成的要求（受众、页数、风格），会一并喂给模型。
    requirement: Mapped[str | None] = mapped_column(String(512), nullable=True)

    source_text: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    # [{id, name, mime, size, rel_path, url}]，图片文件在服务器本地磁盘上，
    # rel_path 是相对 UPLOAD_MEDIA_DIR 的路径，url 是浏览器可直接访问的路径。
    assets: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # {preset, ratio, accent}，合法值见 services/slides/html.py 的白名单。
    theme: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # [{sid, layout, title, subtitle, bullets, asset_id, notes}]
    slides: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    html: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<SlideDeck id={self.id} owner={self.owner_id} title={self.title!r}>"


class MaterialAsset(Base):
    """素材库里的一条图片/视频素材，按账号归属，跨项目复用。

    为什么单独一张表而不是继续塞在 ``video_project.assets`` 那个 JSON 数组里：
    项目内的数组只能被本项目看见，人物形象、片头 logo 这类要反复用的素材每换
    一个项目就得重传一次；而「谁在用这条素材」是跨行的反查（删素材要解掉引用
    它的镜头），JSON 里做这个只能全表扫。

    与 ``media_job`` 的产物同一存储取舍：文件在服务器本地磁盘，库里只存
    ``rel_path``，URL 由 ``services/materials/store.py`` 现拼——拼不出就是文件没了。
    """

    __tablename__ = "material_asset"
    __table_args__ = (Index("idx_material_owner_kind", "owner_id", "kind"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # image | video：取值见 services/materials 的 KIND_*，由文件头魔数判定，
    # 不信任客户端报的 Content-Type。
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # 分组标签（打标分组）：从短视频存进来的首帧自动打上项目名，其余由用户在素材库改。
    # 空串一律归一成 NULL，界面上「没打标」与「打了标」是两种分组，不存在第三态。
    tag: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mime: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    rel_path: Mapped[str] = mapped_column(String(512), nullable=False)
    # 软删除：删除先进回收期，窗口内可原样恢复；过期由 service 懒清理（删行、
    # 解掉镜头引用、删文件）。所有读路径、计数与上传闸门都只看 ``IS NULL`` 的行，
    # 所以删掉一条素材等于立刻腾出一个名额。
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<MaterialAsset id={self.id} owner={self.owner_id} kind={self.kind!r}>"


class VideoCharacter(Base):
    """人物库里的一个角色：文字档案（人设/衣着/特色）+ 一张专属形象图。

    与 :class:`MaterialAsset` 的分工：素材是无结构的图/视频文件，角色是**带档案的
    人物**。档案在脚本生成时喂给策划师与分镜师（``video_project.character_ids``
    认领角色组，服务层把档案拼成提示词段落）；形象图在渲染时作为参考图注入首帧与
    参考图作业，保住跨镜头的人脸与衣着一致性。

    文件存储与素材同一取舍：形象图在服务器本地磁盘的 ``characters/<owner_id>/``
    树下，库里只存 ``rel_path``，URL 由 ``services/characters/store.py`` 现拼。
    角色按账号归属、跨项目复用，删项目不碰它；删除先进回收期（``deleted_at``），
    窗口内可撤销，过期才真删行与形象图；项目里残留的 id 由视频侧在读取/渲染时
    按「已不存在」跳过，与素材丢失同一降级口径。
    """

    __tablename__ = "video_character"
    __table_args__ = (Index("idx_character_owner", "owner_id"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 人设：身份、性格、背景、说话方式。空串 = 用户没填，拼提示词时整行不渲染。
    persona: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    # 衣着：固定穿搭，渲染一致性主要靠它和形象图。
    outfit: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    # 外形特色：发型、体型、标志物等一眼能认出的视觉特征。
    features: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    # 火山方舟「虚拟人像」素材 id（形如 ``asset-20260720211757-qnrdr``，只存裸 id，
    # ``asset://`` 前缀由渲染侧现拼）。Seedance 拒收含真人面孔的输入图，这类过审的
    # 人像素材是唯一的替代通道；空串 = 没有素材，渲染仍走形象图。
    asset_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    # 角色专属音色 ID（TTS 的 voice/speaker）：对白里该角色的台词按这个音色合成，
    # 空串 = 没配，退回项目渲染参数里的统一音色。各家 TTS 音色字表不同，不做枚举。
    voice_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    mime: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    rel_path: Mapped[str] = mapped_column(String(512), nullable=False)
    # 软删除：删除先进回收期，窗口内可原样恢复；过期由懒清理真删行与形象图。
    # 所有读路径、计数与建档闸门只看 IS NULL 的行，删掉一个角色立刻腾名额。
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<VideoCharacter id={self.id} owner={self.owner_id} name={self.name!r}>"


class VideoProject(Base):
    """一个短视频项目：想法 + 创作卡 + 口播稿 + 渲染参数快照。

    与 :class:`SlideDeck` 同一取舍——这一行只存产物，不放 status。两阶段的进度
    各有唯一事实源：脚本阶段在认领它的 ``workflow_run``（``subject_kind`` 为
    ``video-project``），渲染阶段在各镜头指向的 ``media_job``。

    ``brief`` / ``script`` 是模型产出、用户可改的文本；镜头单独成行
    （:class:`VideoShot`）而不是塞进 JSON 数组，因为每一镜都要挂自己的作业、
    自己的重做和自己的排序，JSON 里做这些会退化成整包读写。

    ``params`` 是发起渲染时抄下来的参数（画幅、分辨率、时长、型号、水印）：
    模型配置随时可改，一条跑了几分钟的作业要当场说得出自己是按哪一档出的。

    封面也不在这一行上：它是 ``biz_type = video-project-cover`` 的那条作业，
    产物路径从作业行读——存一份副本就会和作业漂移。
    """

    __tablename__ = "video_project"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(128), nullable=False)
    # douyin / kuaishou / other：只影响人设里的节奏与时长偏好，不写死任何平台规则。
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="douyin")
    # 用户给的那句话（想法、素材、卖点），是脚本流程的输入。
    idea: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    # 用户对这条片子的补充要求（想强调什么、别出现什么）：重新生成脚本时还要按它跑，
    # 所以它得存下来，不能只当一次的输入。
    requirement: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 创作卡：{hook, audience, structure, goal, duration_s, ...}，脚本步的产物。
    brief: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 完整口播/剧情文本（纯文本，供人通读和手改；分镜是它的切分）。
    script: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    # {visual_style, persona, palette}——风格约束，逐镜提示词都要贴它。
    style: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 发布用：{title_candidates: [], tags: [], cover_prompt}
    publish: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 项目角色组：video_character.id 的字符串形式，上限见 config.CHARACTER_MAX_PER_PROJECT。
    # 档案在脚本生成时拼进提示词，形象图在渲染时并进每镜的参考图请求。旧库补列前读到
    # NULL，服务层一律按空角色组处理。
    character_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # idea | hotspot_follow | template_remake | face_swap；存量项目补列后一律按 idea 处理。
    creation_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="idea")
    # 模板重制的参考视频，或热点跟拍仅用于抽帧分析的源视频。
    template_material_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 热点跟拍的抽帧结构分析文本缓存；直接模板重制不使用。
    template_analysis: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    face_swap: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<VideoProject id={self.id} owner={self.owner_id} title={self.title!r}>"


class VideoShot(Base):
    """一个镜头：脚本切出来的画面/运动提示词，外加指向最近一次图与视频的指针。

    ``image_prompt`` 与 ``video_prompt`` 分开写是这套流程的关键：前者喂文生图出
    首帧（决定"长什么样"），后者只描述运动和镜头（决定"怎么动"）。把两件事塞进
    一条提示词，出来的画面既不稳也不好复盘。

    这一行**没有任何状态列**，也没有产物路径：``image_job_id`` / ``video_job_id``
    指向最近一次 :class:`MediaJob`，状态和落盘路径都从那一行读。历史渲染不丢——
    ``media_job`` 按 ``biz_type`` + ``biz_id`` 能列出这个镜头跑过的全部作业。
    """

    __tablename__ = "video_shot"
    __table_args__ = (Index("idx_shot_project", "project_id", "sort_order"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # 冗余一份归属：作业入队、列表过滤都要按 owner 拦一道，不必处处先 join 项目。
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 在成片时间线上的位置（秒）：脚本步算出来，手改镜头时长时跟着重算。
    start_s: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_s: Mapped[int] = mapped_column(Integer, nullable=False, default=5)

    # 给人看的四行：画面、运镜、动作、台词/字幕。
    scene: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 场景标识（分镜师写的「办公室工位」这种短名词）：链式衔接只认它，用来判断相邻
    # 两镜是不是同一个场景。空串是没写——老数据与用户手填的镜头都落在这一档。
    scene_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    camera: Mapped[str | None] = mapped_column(String(256), nullable=True)
    action: Mapped[str | None] = mapped_column(String(256), nullable=True)
    dialogue: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 屏幕字（花字/关键词），渲染时叠在预览上，也是导出 SRT 的来源。
    on_screen_text: Mapped[str | None] = mapped_column(String(256), nullable=True)

    image_prompt: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    video_prompt: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # t2v | first_frame | first_last_frame | reference（取值见 services/media 的
    # MODE_VIDEO_GEN）。first_frame 需要一张首帧，reference 吃镜头引用的素材。
    gen_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="first_frame")
    # 本镜引用的素材 id 列表（material_asset.id 的字符串形式，最多 4 条）。图片类
    # 素材会真的进模型当参考，视频类本期只记录引用——上游吃参考视频要公网地址，
    # 而这一期的渲染只到首帧。
    material_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    image_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<VideoShot id={self.id} project={self.project_id} order={self.sort_order}>"


class MediaJob(Base):
    """一次媒体生成作业：上游异步任务的本地镜像，也是渲染进度的唯一事实源。

    为什么单独一张表而不塞进 ``workflow_run_step``：方舟的视频任务要排队几十分钟
    量级、有自己的外部 id、可以取消、可以按 id 重查，而且一个项目是**几十条并发**
    的作业。运行那一层的模型是「一条运行 = 一个进程活到结束」，套不上。

    ``submitted_at`` 是不是空表示「有没有提交给上游」——这个区分不能用
    ``remote_task_id`` 做：图片接口压根没有任务 id，那一列对图片永远是空。进程重启
    后，已提交未终态的作业按 ``remote_task_id`` 继续查（视频），图片那种同步调用则
    重来一次。``reset_stale_runs`` 那套「重启即判死」在这里不适用——上游还在跑呢。

    ``request`` 存的是这次作业**要发什么**的归一形状（提示词 + 参数 + 参考图指向哪个
    本地文件），两种形状的注释在 ``services/media/jobs.py`` 顶部。base64 内联在发送
    那一刻才拼出来、不进数据库，否则一张 2K 首帧图要在库里躺 5MB。渲染出来不对，
    这一列就是说得出当时喂了什么的地方——与 ``workflow_run_step.prompt`` 同一个理由。
    """

    __tablename__ = "media_job"
    __table_args__ = (
        # 上游任务 id 全局唯一，重启后按它续轮询才不会撞车。MySQL 允许多个 NULL，
        # 所以「尚未提交」的行不受这条约束影响。
        UniqueConstraint("remote_task_id", name="uk_media_remote_task"),
        Index("idx_media_claim", "status", "last_polled_at"),
        Index("idx_media_biz", "biz_type", "biz_id"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="ark")
    # video | image（见 services/media 的 KIND_*）。
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # 为哪个业务对象跑的：video-shot / video-project-cover，寻址方式与
    # workflow_run.subject_* 一致（id 一律转字符串存）。
    biz_type: Mapped[str] = mapped_column(String(32), nullable=False)
    biz_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # 用了哪份模型配置（历史留痕，删掉配置不回填空——与 workflow_run_step 同一取舍）。
    model_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    remote_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # queued | running | downloading | succeeded | failed | cancelled | expired
    # 前六个与方舟的任务状态同名同义；downloading 是本地的（已拿到 URL 正在转存）。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)

    request: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 最后一次查询到的原始响应，截断后存：排障时唯一能看到上游真说了什么的地方。
    response: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # 产物**必须**转存到本地磁盘：方舟返回的 video_url 24 小时后失效，任务本身
    # 7 天后就查不到了。rel_path 是相对 UPLOAD_MEDIA_DIR 的路径，url 给浏览器用。
    rel_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 视频任务成功时上游随片返回的**尾帧**转存路径（链式渲染的衔接帧）。图片作业
    # 与未返回尾帧的型号恒为 NULL；与 rel_path 同一目录约定，删项目时跟着目录树清掉。
    last_frame_rel_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claim_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    elapsed_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<MediaJob id={self.id} kind={self.kind!r} status={self.status!r}>"


class NetdiskAccount(Base):
    """一个用户绑定的百度网盘账号（一人一绑）。

    两个 token 都是 Fernet 密文，与 :class:`ModelConfig` 的 api_key 同一约定：
    任何 API 响应里都不会出现 token 本体。
    """

    __tablename__ = "netdisk_account"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True, index=True)

    baidu_uid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    baidu_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    access_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary(2048), nullable=True)
    refresh_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary(2048), nullable=True)
    # access_token 的到期时刻（naive UTC）；临期时用 refresh_token 自动换新。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<NetdiskAccount owner={self.owner_id} baidu={self.baidu_name!r}>"


class AiChannel(Base):
    """AI 网关的一个上游厂商通道。

    与 :class:`ModelConfig` 的区别在于归属：模型配置是「某个用户自己的助手用哪
    家」，通道是平台级的共享资产，由管理员维护，对外通过统一密钥暴露。
    """

    __tablename__ = "ai_channel"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)

    # Fernet 密文，与 model_config.api_key_enc 同一约定：接口只回掩码。
    api_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary(1024), nullable=True)

    # 目前只有 openai（OpenAI 兼容 HTTP 协议）。留一列而不是写死，是为了让
    # 「同一个网关后面挂不同协议的上游」这件事将来只需要加分支，不需要改表。
    protocol: Mapped[str] = mapped_column(String(16), nullable=False, default="openai")

    # 该通道能提供的上游模型名，仅用于路由配置时的候选提示，不参与转发判定
    # （判定只看 ai_model_route）。
    models: Mapped[list | None] = mapped_column(JSON, nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_test_error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AiChannel id={self.id} name={self.name!r} enabled={self.enabled}>"


class AiModelRoute(Base):
    """一条「对外模型名 → 某通道上的某上游模型」映射。

    同一个对外模型名可以有多条映射：按 ``priority`` 升序依次尝试，上游连不上或
    明确拒绝时自动转移到下一条，这就是网关的故障转移能力。

    ``expires_at`` / ``token_quota`` 是每条映射各自的有效期与 token 额度（通常对应
    这个通道账号自己的期限与配额），留空即不限制；到期或超额的映射和停用一样被
    跳过，同名的其他映射继续接管。

    ``auto_eligible`` 为真的映射还额外服务一个保留名 ``auto``：它不进
    ``model_name`` 的精确匹配，而是由 Auto 按 ``auto_tags`` 这份「对模型的定义」
    从候选池里筛出来（见 :mod:`app.services.ai_gateway.auto`）。
    """

    __tablename__ = "ai_model_route"
    __table_args__ = (
        UniqueConstraint("model_name", "channel_id", name="uk_route_model_channel"),
        Index("idx_route_model", "model_name", "priority"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)

    # 调用方在请求里写的 model。
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 实际发给上游的 model；留空表示与对外名一致。
    upstream_model: Mapped[str | None] = mapped_column(String(128), nullable=True)

    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 有效期截止时刻（本地 naive，与 created_at 同一口径）；NULL 表示长期有效。
    # 过期的路由和停用一样在候选解析时被跳过，同名还有别的通道时故障转移照常。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 这条路由的 token 总额度与已用量，按上游回报的 total_tokens 在每次调用后累加。
    # token_quota 为 NULL 不限制；token_used >= token_quota 后该路由不参与路由。
    token_quota: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    token_used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    # 打开后这条映射进入 ``model="auto"`` 的候选池；关着就只有点名它的请求会打到。
    auto_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 「对这个模型的定义」：硬性能力（chat/embedding/vision/tools）与擅长的任务类型
    # （reasoning/code/writing/translation/general）。Auto 靠它决定能不能接、该不该接，
    # 词表见 app/services/ai_gateway/auto.py；auto_eligible 为假时这两列没人读。
    auto_tags: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AiModelRoute model={self.model_name!r} channel={self.channel_id}>"


class AiApiKey(Base):
    """对外签发的一把统一密钥。

    只存 SHA-256 摘要：网关密钥是给外部系统用的长期凭据，落库明文等于把数据库
    泄露升级成对外接口泄露。``key_prefix`` 是明文的前若干位，仅用于在列表里认
    出是哪把钥匙，明文本身只在创建那一刻返回一次。
    """

    __tablename__ = "ai_api_key"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)

    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False, default="")

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    remark: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 调用次数与最近一次调用时间，由代理写日志时顺带回填。
    call_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AiApiKey id={self.id} name={self.name!r} enabled={self.enabled}>"


class AiCallLog(Base):
    """一次网关调用的监控与审计记录。

    一张表同时承担两件事：监控要的指标（token、耗时、首字延迟、状态码）和审计
    要的内容（谁用哪把钥匙、打了什么、上游答了什么）。后者按
    ``AI_GATEWAY_LOG_MAX_CHARS`` 截断，正文里可能是调用方的业务数据，能不能存
    由 ``AI_GATEWAY_LOG_PAYLOAD`` 决定。

    名字类字段（``key_name`` / ``channel_name``）是写入时的快照：密钥和通道都
    会被删，历史必须还能读懂。
    """

    __tablename__ = "ai_call_log"
    __table_args__ = (
        Index("idx_call_created", "created_at"),
        Index("idx_call_key_created", "key_id", "created_at"),
        Index("idx_call_channel_created", "channel_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)

    # 一次客户端调用一个 id；故障转移换通道时 id 不变，尝试轨迹进 attempts。
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    key_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # chat/completions | embeddings | models
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stream: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    channel_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    upstream_model: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Auto 那次的决策快照：{required, task, source, resolved_model}。点名具体模型
    # 时为空。没有它，日志里只看得到一堆 "auto"，没法回答「到底分给了谁、为什么」。
    auto_route: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # 转移失败的尝试：[{channel_id, channel_name, status_code, error, latency_ms}]
    attempts: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 回给调用方的 HTTP 状态码；上游全部不可用时是 502/503。
    status_code: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 上游报的命中缓存的 prompt token 数，命中率是它 ÷ prompt_tokens。上游没报缓存
    # 时为 null——和「报了 0 命中」是两回事，前者不支持缓存，后者是支持但没命中。
    cached_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 流式首字延迟；非流式为 null。
    first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_body: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    response_body: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AiCallLog id={self.id} model={self.model!r} status={self.status_code}>"


class Workflow(Base):
    """一条可配置的智能体流水线。

    内置工作流以 ``owner_id = 0`` 预置，随代码 seed（与 ``agent`` 同一套规则：
    所有人可见、不可直接改、可复制后调整）。

    ``input_schema`` 声明这条流程接受哪些变量（``name`` / ``label`` /
    ``required``）：变量取值由调用方给，步骤模板只做 ``{{name}}`` 替换。条件段落
    与领域数据解析留在代码里，不塞进模板——否则就得为模板发明一门小语言。
    """

    __tablename__ = "workflow"
    __table_args__ = (UniqueConstraint("owner_id", "slug", name="uk_workflow_owner_slug"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True, default=0)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # [{"name": "resume_content", "label": "简历全文", "required": true}, ...]
    input_schema: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 挂载的 MCP 服务 id 列表，如 [3, 7]：运行时对该流程**所有**步骤生效，
    # 每一步的模型都能调用这些服务暴露的工具。内置工作流恒为空。
    mcp_server_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)

    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Workflow id={self.id} slug={self.slug!r} builtin={self.is_builtin}>"


class WorkflowStep(Base):
    """工作流的一个步骤：一次智能体调用。

    ``group_key`` 相同的步骤属于同一个并行组，组内并发执行、全部结束后才进下一组；
    组与组之间按 ``sort_order`` 顺序执行。单步流程就是「一步一组的例外情况」，
    不需要为此区分两种执行模式。

    ``output_var`` 有值时，本步的输出会以该名字进上下文，供后续步骤的模板引用；
    留空表示只是个中间步骤。
    """

    __tablename__ = "workflow_step"
    __table_args__ = (UniqueConstraint("workflow_id", "key", name="uk_workflow_step_key"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    workflow_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 步骤标识：运行历史、单步重跑与日志都靠它定位，创建后不轻易改名。
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    group_key: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 人设来自 agent.slug（能力与输出格式在 agent 上），不复制一份进模板。
    agent_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_tpl: Mapped[str] = mapped_column(Text, nullable=False)

    # markdown（原样收下）| json（按契约解析，解析失败即步骤失败）
    output_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="markdown")
    # output_kind=json 时要求的顶层字段，例如 ["report", "suggestions"]。
    output_keys: Mapped[list | None] = mapped_column(JSON, nullable=True)

    output_var: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 按步骤覆盖模型配置；NULL 表示用调用者的默认对话模型。
    # 只对个人工作流有意义：model_config 是按 owner 隔离的，内置步骤里
    # 写死某个用户的配置 id 对其他人毫无意义。
    model_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # 节点级挂载的 MCP 服务 id 列表，如 [3, 7]：仅本步生效，与
    # ``workflow.mcp_server_ids``（全流程所有步骤生效）取并集。
    # 同一服务两边都挂只连接一次。内置步骤恒为空。
    mcp_server_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # 可选步骤失败不拖垮整条流程（例如「附一段配图建议」这类锦上添花的步骤）。
    optional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WorkflowStep id={self.id} workflow={self.workflow_id} key={self.key!r}>"


class WorkflowRun(Base):
    """一次工作流执行。

    ``inputs`` 是发起时的变量快照，之后即使来源数据（简历、材料）被删，这次运行
    的现场仍然可回看——与 ``resume_toolkit_task.inputs`` 同一个取舍。

    ``subject_kind`` / ``subject_ref`` 让一次运行认领一个业务对象：简历、对比、
    求职助手任务、幻灯片 deck、面试题的 ``qid`` 都同样寻址。**业务行的状态就是它
    最近一次运行的状态**，两边不再各写一份（以前 ``resume.status`` 与 ``run.status``
    并存，重启时两套收尾逻辑互不知情）。

    ``subject_label`` 是发起时快照下来的业务对象名字：运行列表要能说出「这次是给
    哪份简历跑的」。它存快照而不是去 join 业务表，一来面试题的题干在 JSON 数组里
    （按 qid 反查得扫遍整张表），二来对象删了以后历史还得看得懂——与 ``inputs``
    同一个取舍。
    """

    __tablename__ = "workflow_run"
    __table_args__ = (Index("idx_run_subject", "owner_id", "subject_kind", "subject_ref"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    workflow_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # 定义可能被改名或删除，历史列表要能看懂当时跑的是哪条。
    workflow_slug: Mapped[str] = mapped_column(String(64), nullable=False)

    # 这次运行是为哪个业务对象跑的（合法值见 services/workflows.py 的 SUBJECT_*）。
    # 在「工作流」页面上手动跑一次是 NULL——那次运行不属于任何业务对象。
    subject_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 业务对象的主键：整数 id 转字符串存，面试题用它的 qid。用字符串而不是
    # BIGINT，是为了让「一张表上的行」和「JSON 子列表里的一项」同一套寻址。
    subject_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 发起时抄下来的对象名字（简历标题 / deck 标题 / 「公司 · 岗位 · 题干」）。
    # 超长在 create_run 里统一截断，调用方不用各写一份。
    subject_label: Mapped[str | None] = mapped_column(String(128), nullable=True)

    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)

    # pending（已建未跑）| running（执行中）| succeeded | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)

    elapsed_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WorkflowRun id={self.id} workflow={self.workflow_slug!r} status={self.status!r}>"


class WorkflowRunStep(Base):
    """一次运行中单个步骤的现场。

    这一层是过去完全没有的东西：先前每个后台任务只在业务行上留一个
    ``status``/``report``，跑完就说不清「模型当时收到的是哪段 prompt」。
    存下渲染后的 prompt 与原始输出，单步失败才能既看得见原因、又能重跑。

    并行组的步骤会并发写入，每个步骤用自己的 session（见
    ``services/workflows/exec.py`` 的 ``execute_run``）。
    """

    __tablename__ = "workflow_run_step"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    # 冗余 owner：读取快照时要能直接按用户收敛，不必先 join run。
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    run_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    key: Mapped[str] = mapped_column(String(64), nullable=False)
    group_key: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # pending | running | succeeded | failed | skipped
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    prompt: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    output: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    # output_kind=json 时解析出的对象；markdown 步骤为 NULL。
    parsed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 步骤内部的执行轨迹（与 chat_message.timeline 同构的统一 trace 节点）：
    # 每次模型往返、每个工具调用的开始/结束与耗时。run_agent 黑盒时代这里是
    # NULL；功能上线后的步骤按实际发生记录，老行回放时界面不显示执行过程区。
    trace: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # 这次实际用的模型配置，排查「为什么这一步慢/为什么换了模型」的第一手线索。
    model_config_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # 开跑时绑定的人设：agent_id + 版本号。历史运行回看时按它取当时的 system_prompt，
    # 而不是取智能体的当前值。slug 可能被删后重建复用，所以连 id 一起存。
    # 功能上线前的老运行两列都是 NULL：那批现场没有版本可对，界面不显示版本标。
    agent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    agent_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    elapsed_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WorkflowRunStep id={self.id} run={self.run_id} key={self.key!r} status={self.status!r}>"


class WorkflowEvalRubric(Base):
    """运行对比用的评分细则：2–6 条有序标准，可在多次对比之间复用。

    评测保存时把标准**冻结成快照**写进 ``workflow_evaluation.rubric_snapshot``：
    细则以后改名、增减标准甚至被删除，都不改写已经保存的评测——历史分数对着的
    永远是当时那把尺子。
    """

    __tablename__ = "workflow_eval_rubric"
    __table_args__ = (
        UniqueConstraint("owner_id", "name", name="uk_eval_rubric_owner_name"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # [{"name": "信息完整度", "description": "..."}]，2–6 条，顺序即打分表上的顺序。
    criteria: Mapped[list] = mapped_column(JSON, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WorkflowEvalRubric id={self.id} name={self.name!r}>"


class WorkflowEvaluation(Base):
    """一次 A/B 双运行对比评测。

    两次运行必须属于**同一条工作流**，步骤才能按 key 逐条对齐；``run_a`` 是基准
    （旧版/对照），``run_b`` 是候选，``diff`` 按 ``avg_b - avg_a`` 记，方向由
    保存时的选择决定——所以 (run_a, run_b) 反着选是另一次评测，不做归并。

    同一对运行、同一把尺子重复提交按**更新**处理：同一份证据改了主意，不该长出
    两行分数。被评测引用的运行在留存清理里硬豁免（见 ``runs.prune_runs``）——
    删了证据，留下的分数就没法复核了。
    """

    __tablename__ = "workflow_evaluation"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "run_a_id",
            "run_b_id",
            "rubric_id",
            name="uk_eval_pair_rubric",
        ),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    workflow_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # 细则可能被删，行照样留着：rubric_name 读侧取不到就给 None，打分对着的
    # 标准以 rubric_snapshot 为准。与工作流定义/运行现场同一个取舍。
    rubric_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rubric_snapshot: Mapped[list] = mapped_column(JSON, nullable=False)

    run_a_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    run_b_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    # [{"index": 0, "score_a": 3, "score_b": 5}]，index 对齐快照下标，分数 1–5。
    scores: Mapped[list] = mapped_column(JSON, nullable=False)

    # 非加权均分，保存时算好落库，读侧不用各自再算一遍。
    avg_a: Mapped[float] = mapped_column(Float, nullable=False)
    avg_b: Mapped[float] = mapped_column(Float, nullable=False)

    # 评测者独立写下的总体结论（哪版好、为什么），不由分数替人决定。
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WorkflowEvaluation id={self.id} run_a={self.run_a_id} run_b={self.run_b_id}>"


class JobPosting(Base):
    """当前用户从外部招聘站点缓存的一条岗位。"""

    __tablename__ = "job_posting"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "source", "external_id", name="uk_job_posting_owner_source_external"
        ),
        Index("idx_job_posting_owner_published", "owner_id", "published_at"),
        Index("idx_job_posting_owner_seen", "owner_id", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="boss")
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    company: Mapped[str] = mapped_column(String(200), nullable=False)
    city: Mapped[str] = mapped_column(String(32), nullable=False)
    district: Mapped[str | None] = mapped_column(String(64), nullable=True)
    salary_text: Mapped[str] = mapped_column(String(64), nullable=False)
    salary_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    salary_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    experience: Mapped[str | None] = mapped_column(String(32), nullable=True)
    education: Mapped[str | None] = mapped_column(String(32), nullable=True)
    skills: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    recruiter: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # 只保存来源明确标注的岗位发布时间；招聘者活跃时间不能写入这里。
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    apply_url: Mapped[str] = mapped_column(String(512), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<JobPosting id={self.id} title={self.title!r} company={self.company!r}>"


class Note(Base):
    """求职笔记本里的一条笔记（「简历」页的独立记录本，与面试记录同一性质）。

    正文按 markdown 纯文本存，前端编辑/预览切换，渲染在前端做（html:false 的
    markdown-it 基座）。没有标签、分本子之类的结构：一个人求职期间的笔记量级
    几十到几百条，标题/正文关键词搜索已经够用，不提前建复杂度。
    """

    __tablename__ = "job_note"

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Note id={self.id} title={self.title!r}>"


class NotifyChannel(Base):
    """一个 Webhook 机器人通知渠道（飞书 / 企微 / 钉钉 / 自定义）。

    webhook_url 与加签 secret 都是 Fernet 密文，API 响应里只出现掩码——与
    ``ops_server`` 的凭据字段同一套语义（见 :mod:`app.crypto`）。

    ``events`` 存订阅的事件 key 列表（合法值见 ``services/notify`` 的
    ``EVENTS``）。通知是尽力而为的旁路：发送失败只落 ``notify_log``，绝不
    影响触发它的主流程。
    """

    __tablename__ = "notify_channel"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uk_notify_owner_name"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)

    # feishu | wecom | dingtalk | generic。数据库中的其他旧 kind 仅归档保留，
    # 查询与分发使用 WEBHOOK_KINDS 白名单，不再进入当前发送链路。
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    webhook_url_enc: Mapped[bytes] = mapped_column(LargeBinary(2048), nullable=False)
    # 钉钉加签 / 飞书签名的密钥；非加签渠道为空。密文存储。
    secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary(1024), nullable=True)

    # 订阅的事件 key 列表，如 ["workflow.failed", "ops.pending"]。
    events: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # 连通测试结果，随「测试」按钮刷新（与 model_config.last_test_* 同一模式）。
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(String(256), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<NotifyChannel id={self.id} kind={self.kind!r} enabled={self.enabled}>"


class NotifyLog(Base):
    """一次通知发送的留痕。

    成功与失败都写：失败渠道在「最近发送记录」里要看得见，否则「为什么没收到」
    只能靠翻服务端日志。``channel_name`` 是删除渠道后历史仍可读的快照——与
    ``workflow_run.workflow_slug`` 同一个取舍。
    """

    __tablename__ = "notify_log"
    __table_args__ = (Index("idx_notify_log_owner_time", "owner_id", "created_at"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel_name: Mapped[str] = mapped_column(String(64), nullable=False)

    # 事件 key（NotifyChannel.events 里同名合法值）。
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    # 通知正文快照。webhook 渠道以前只发不留，移动 App 的历史消息要靠它回放；
    # 由 bootstrap.migrate_schema 对旧库补列，新库随 create_all 直接建。
    body: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # sent | failed
    status: Mapped[str] = mapped_column(String(8), nullable=False)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    elapsed_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<NotifyLog id={self.id} event={self.event!r} status={self.status!r}>"


class AppMessage(Base):
    """移动 App 的一条通知消息，与外部渠道发送审计分开保存。"""

    __tablename__ = "app_message"
    __table_args__ = (Index("idx_app_message_owner_id", "owner_id", "id"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    body: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), index=True
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AppMessage id={self.id} owner_id={self.owner_id} event={self.event!r}>"


class PublishJob(Base):
    """一次「成片合成 + 发布包」作业。

    与 :class:`MediaJob` 的分工：媒体作业对接火山方舟，执行体是 lifespan 里的常驻
    循环；发布作业是**本机活**（ffmpeg 拼接各镜已经落盘的片段），一次后台任务几秒
    到几分钟就结束，所以走 ``BackgroundTasks`` 而不是再挂一个循环。它仍然单独成行
    而不是在项目上加状态列，理由和媒体作业一样——状态与产物路径只在作业行上，项目
    行不抄第二份，重做也留下历史。

    ``request`` 存发起那一刻的归一形状：``sources`` 是按镜头顺序排好的片段
    ``rel_path`` 快照（之后重渲片段不会改这次合成要拼什么），外加标题/标签/封面快照。
    合成产物落盘规则与媒体产物完全一致（``videos/<项目 id>/<随机 id>.mp4``），
    删项目时跟着目录树一起清掉。

    ``channel`` 现在只有 ``manual``（手动发布包：合成完由人拿去创作者平台上传）；
    列先留着，以后接开放平台 API / 浏览器自动化时同一张表加通道，不需要迁移。
    """

    __tablename__ = "publish_job"
    __table_args__ = (
        Index("idx_publish_project", "project_id", "id"),
        Index("idx_publish_owner_status", "owner_id", "status"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # 与 video_project.platform 同一词表（douyin / kuaishou / other），发起时抄过来。
    platform: Mapped[str] = mapped_column(String(16), nullable=False, default="douyin")
    # manual | open_api | browser，后两个是预留通道，目前只会写 manual。
    channel: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    # queued | running | succeeded | failed（取值见 services/publish 词表）。
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    error_msg: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # {"sources": [rel_path...], "title": str, "tags": [...], "cover": rel_path | ""}
    request: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # 合成产物。与 media_job 同一约定：只存相对路径，URL 由 store 现拼。
    rel_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    elapsed_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<PublishJob id={self.id} project={self.project_id} status={self.status!r}>"


class WritingWork(Base):
    """创作模块的一部小说或一篇文章（``kind`` 区分）。

    与 :class:`SlideDeck` 同一取舍：这一行只存产物，不放 status。M2 起大纲与正文
    的生成进度都在认领它的 ``workflow_run`` 上（``subject_kind`` 为 writing-work /
    writing-part），界面状态由 ``subject_state`` 翻译，重启收尾只有运行表一处。

    ``outline`` 是大纲树的唯一事实源：小说是「卷 → 章」两级（也允许章直接挂顶层），
    文章是扁平的段落列表；叶子节点的 ``cid`` 与 :class:`WritingPart` 一行对齐。
    ``params`` / ``meta`` 都是 JSON：前者装按 kind 清洗过的创作参数，后者装标题候选
    这类副产物，模型产出的新副产物不用每次都迁库。
    """

    __tablename__ = "writing_work"
    __table_args__ = (Index("idx_writing_work_owner_kind", "owner_id", "kind"),)

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # novel | article：取值见 services/writing 的 KIND_*，服务端白名单校验。
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    # 用户的灵感/主题原文，是后续 AI 生成的输入快照（同 slide_deck.source_text 的角色）。
    brief: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    # 补充要求：重新生成时还要按它跑，所以得存下来而不是只当一次的输入。
    requirement: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 小说：{genre, style, tone, viewpoint, lead, worldview, word_target}
    # 文章：{article_type, platform, audience, tone, viewpoint, core_points, word_target}
    # 合法键见 services/writing/outline.py 的白名单，未知键入库前丢弃。
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # [{cid, kind, title, synopsis, target_words, children?}]，cid 服务端发放。
    outline: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # 副产物：{title_candidates: [], tags: []}，M2 大纲生成开始写入。
    meta: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WritingWork id={self.id} owner={self.owner_id} kind={self.kind!r}>"


class WritingPart(Base):
    """作品里一个可独立编辑/生成的正文块：小说的章节、文章的段落。

    与大纲叶子节点按 ``cid`` 1:1 对齐（卷这种分组节点没有对应行）。寻址用 cid 而不是
    数组下标，与幻灯片的 sid、面试题的 qid 同一个理由：增删和拖拽排序时下标会漂移。
    正文统一是 markdown 纯文本；``word_count`` 在服务端统计，不信前端报数。
    """

    __tablename__ = "writing_part"
    __table_args__ = (
        UniqueConstraint("work_id", "cid", name="uk_writing_part_cid"),
        Index("idx_writing_part_work", "owner_id", "work_id", "sort_order"),
    )

    id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    work_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # p + uuid4().hex[:16]，与 slides 的 sid 同形；由大纲清洗层统一发放。
    cid: Mapped[str] = mapped_column(String(32), nullable=False)
    # 叶子在大纲展平后的序号，拖拽排序落这里，列表读它就不用递归 JSON。
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<WritingPart id={self.id} work={self.work_id} cid={self.cid!r}>"
