"""启动检查与一次性的初始化工作。"""
from __future__ import annotations

import logging

from cryptography.fernet import Fernet
from sqlalchemy import func, inspect, select, text

from app.config import Settings
from app.database import Base, SessionLocal, engine
from app.models.entities import KbProject, KnowledgeType, SysUser
from app.security import hash_password
from app.services.agents import seed_builtin_agents
from app.services.knowledge import reset_stale_indexing
from app.services.knowledge.repo_sync import (
    gc_orphan_repo_dirs,
    reset_stale_repo_syncs,
)
from app.services.notify import app_inbox
from app.services.notify import dispatch as notify_dispatch
from app.services.tools import validate_registry as validate_local_tool_registry
from app.services.ops.actions import reset_stale_ops_actions
from app.services.workflows.builtin import seed_builtin_workflows
from app.services.workflows.runs import prune_runs, reset_stale_runs
from app.timeutil import db_now

logger = logging.getLogger("yangvis.bootstrap")

# HS256 见 RFC 7518 §3.2；低于该长度 PyJWT 会告警，而这个告警是有道理的。
MIN_SECRET_LENGTH = 32

# 与修改密码相关 schema 中强制的下限保持一致。
MIN_PASSWORD_LENGTH = 8


class ConfigurationError(RuntimeError):
    """进程配置有误，不得对外提供服务。"""


def validate_settings(settings: Settings) -> None:
    """认证配置不安全时拒绝启动。

    默认的签名密钥会让任何人都能签发管理员 token，而一个「能跑起来」的默认值，
    恰恰是最容易一路留到生产环境的那类东西。所以宁可大声地失败。
    """
    secret = settings.AUTH_JWT_SECRET
    if not secret:
        raise ConfigurationError(
            "AUTH_JWT_SECRET is not set. Generate one with "
            "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"` "
            "and set it in the environment."
        )
    if len(secret.encode("utf-8")) < MIN_SECRET_LENGTH:
        raise ConfigurationError(
            f"AUTH_JWT_SECRET is too short ({len(secret)} chars); "
            f"use at least {MIN_SECRET_LENGTH} bytes."
        )
    if settings.AUTH_TOKEN_TTL <= 0:
        raise ConfigurationError("AUTH_TOKEN_TTL must be a positive number of seconds.")

    # 与 JWT secret 相同的理由，加上一点它自己的：轮换这个密钥会让所有已存储的
    # api_key 无法解密，因此必须由用户主动设置，而不是靠默认值凭空产生。
    if not settings.ENCRYPTION_KEY:
        raise ConfigurationError(
            "ENCRYPTION_KEY is not set. Generate one with "
            "`python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"` and set it in the environment."
        )
    try:
        Fernet(settings.ENCRYPTION_KEY.encode("utf-8"))
    except (ValueError, TypeError) as exc:
        raise ConfigurationError(
            "ENCRYPTION_KEY is not a valid Fernet key (expected 32 url-safe base64 bytes)."
        ) from exc

    # 放在这里检查而不是放在 bootstrap_admin() 里，是为了让有问题的取值在任何表
    # 被创建之前就中止进程。中途失败会留下一个半初始化的数据库，而它看上去就像
    # 应用已经成功跑起来一样。
    password = settings.BOOTSTRAP_ADMIN_PASSWORD
    if password and len(password) < MIN_PASSWORD_LENGTH:
        raise ConfigurationError(
            f"BOOTSTRAP_ADMIN_PASSWORD is too short "
            f"({len(password)} chars); use at least {MIN_PASSWORD_LENGTH}."
        )


def create_tables() -> None:
    """创建所有缺失的表。

    在 schema 只增不删的阶段够用了。任何涉及改写已有列的操作都需要真正的迁移；
    ``docs/schema.sql`` 是这份 DDL 的可审阅版本。
    """
    Base.metadata.create_all(bind=engine)
    logger.info("database schema verified")


# 两侧墙钟的容差。正常情况只差这条 SQL 与 ``db_now()`` 之间的执行间隔，秒级；
# 给到 60 秒是为了不把偶发的慢启动读成时区配错。
CLOCK_MAX_SKEW_SECONDS = 60


def verify_clock_agreement() -> None:
    """实测 MySQL 的 ``NOW()`` 与 :func:`app.timeutil.db_now` 是否同一口径。

    ``db_now`` 固定写 +08，而同一行的 ``created_at`` / ``updated_at`` 由数据库自己的
    时区给（``--default-time-zone`` 或容器 ``TZ``）。这个差值只能启动时实测：写在
    配置文件里的时区说明，一定是某次改完之后没跟着改的那份。线上曾因基础镜像升
    Debian 13 让 ``TZ=PRC`` 静默失效而两套时钟并存四个月，就是因为没人比对过。

    偏差只报 ERROR 不 raise：偏 8 小时坏的是时间列的观感，拒启坏的是整站在部署
    那一刻不可用。SQLite（测试库）没有 ``NOW()``，按 ``migrate_schema`` 里同样的
    方言判断跳过。
    """
    if engine.dialect.name != "mysql":
        return
    with engine.connect() as conn:
        mysql_now = conn.exec_driver_sql("SELECT NOW()").scalar()
    app_now = db_now()
    skew = abs((mysql_now - app_now).total_seconds())
    if skew > CLOCK_MAX_SKEW_SECONDS:
        logger.error(
            "clock mismatch: db_now()=%s but MySQL NOW()=%s (skew %.0fs > %ss)——同一行的"
            "时间列会自相矛盾。要么数据库时区不是 +08（--default-time-zone / 容器 TZ），"
            "要么 app.timeutil.BEIJING_TZ 的口径已经和这套部署不符。",
            app_now,
            mysql_now,
            skew,
            CLOCK_MAX_SKEW_SECONDS,
        )
        return
    logger.info("clock agreement verified: db_now()=%s mysql_now()=%s", app_now, mysql_now)


# 在「项目」这个概念出现之前创建的知识类型最终会落到这里。
DEFAULT_PROJECT_NAME = "默认项目"

# 状态列退役之后留在库里的孤儿列。进度与失败原因现在只在 ``workflow_run`` 上，
# 业务行的 ``status`` / ``error_msg`` 再没有读者，但也没有人能给它们赋值——
# ``create_all`` 建出来的是 NOT NULL 且**没有 DB 默认值**（ORM 的 ``default=``
# 只作用于 Python 侧），插入一旦不再提及它们就会直接报错，所以只能删。
# 面试记录不在这张表里：它的 ref_status / ref_error 长在 questions JSON 内部，
# 旧键只是不再被读写，不需要 DDL。
RETIRED_STATUS_COLUMNS = {
    "resume": ("status", "error_msg"),
    "resume_comparison": ("status", "error_msg"),
    "resume_toolkit_task": ("status", "error_msg"),
    "slide_deck": ("status", "error_msg"),
}


def migrate_schema() -> None:
    """补上 ``create_all`` 无法添加的列，删掉退役的列，然后回填数据。

    ``create_all`` 只会创建缺失的*表*；已存在的表上新增一列，它是看不见的。
    这些 ALTER 语句被写成可以在每次启动时安全重复执行：每一条都先查询当前的列做
    判断，回填也只会动那些仍然保留占位值的行。

    删列同样先看当前有没有这一列，所以重复执行是空操作；它是这里唯一的破坏性动作，
    范围锁在 :data:`RETIRED_STATUS_COLUMNS` 那份清单与
    :func:`_retire_project_assets` 里的两条旧参考图列上。
    """
    # 近二十张表要逐张确认列是否存在。每次 inspect(engine) 都会重新拉表名再拉列，
    # 启动时的元数据查询因此翻倍；同一次迁移内结构稳定（新增列都只查一次），
    # 所以复用同一个 Inspector 并缓存结果。
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    columns_cache: dict[str, list[dict]] = {}

    def columns_of(table: str) -> list[dict]:
        if table not in columns_cache:
            columns_cache[table] = inspector.get_columns(table) if table in tables else []
        return columns_cache[table]

    def column_names(table: str) -> set[str]:
        return {column["name"] for column in columns_of(table)}

    type_columns = column_names("knowledge_type")
    if type_columns and "project_id" not in type_columns:
        # 用 DEFAULT 0 是为了让 ALTER 在已有数据的表上也能成功；下面的回填会把
        # 每一个 0 替换成真实的项目。
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE knowledge_type "
                    "ADD COLUMN project_id BIGINT NOT NULL DEFAULT 0"
                )
            )
        logger.info("added knowledge_type.project_id")

    # 知识库代码仓库：kb_document/kb_chunk 加列（kb_repo 由 create_all 建）。
    kb_doc_columns = column_names("kb_document")
    if kb_doc_columns:
        for column, ddl in (
            ("source", "ADD COLUMN source VARCHAR(16) NOT NULL DEFAULT 'upload'"),
            ("repo_id", "ADD COLUMN repo_id BIGINT NULL"),
            ("blob_hash", "ADD COLUMN blob_hash VARCHAR(64) NULL"),
            ("language", "ADD COLUMN language VARCHAR(32) NULL"),
        ):
            if column in kb_doc_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE kb_document {ddl}"))
            logger.info("added kb_document.%s", column)
        # 深包路径的源码文件名经常超过 255；SQLite 不强制长度，只需 MySQL 放宽。
        if engine.dialect.name == "mysql":
            filename_col = next(
                (col for col in columns_of("kb_document") if col["name"] == "filename"),
                None,
            )
            if filename_col is not None and getattr(filename_col["type"], "length", 0) < 512:
                with engine.begin() as conn:
                    conn.execute(
                        text("ALTER TABLE kb_document MODIFY filename VARCHAR(512) NOT NULL")
                    )
                logger.info("widened kb_document.filename to VARCHAR(512)")

    # kb_repo 首版由 create_all 建；P1 的 http(s) 令牌认证补两列。
    kb_repo_columns = column_names("kb_repo")
    if kb_repo_columns:
        for column, ddl in (
            ("http_token_enc", "ADD COLUMN http_token_enc BLOB NULL"),
            ("http_username", "ADD COLUMN http_username VARCHAR(128) NULL"),
        ):
            if column in kb_repo_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE kb_repo {ddl}"))
            logger.info("added kb_repo.%s", column)

    kb_chunk_columns = column_names("kb_chunk")
    if kb_chunk_columns:
        for column, ddl in (
            ("line_start", "ADD COLUMN line_start INT NULL"),
            ("line_end", "ADD COLUMN line_end INT NULL"),
            ("symbol", "ADD COLUMN symbol VARCHAR(255) NULL"),
        ):
            if column in kb_chunk_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE kb_chunk {ddl}"))
            logger.info("added kb_chunk.%s", column)

    conversation_columns = column_names("chat_conversation")
    if conversation_columns:
        for column, ddl in (
            ("project_id", "ADD COLUMN project_id BIGINT NULL"),
            ("type_ids", "ADD COLUMN type_ids JSON NULL"),
            ("model_config_id", "ADD COLUMN model_config_id BIGINT NULL"),
            ("ops_target_type", "ADD COLUMN ops_target_type VARCHAR(16) NULL"),
            ("ops_target_id", "ADD COLUMN ops_target_id BIGINT NULL"),
            ("local_tool_keys", "ADD COLUMN local_tool_keys JSON NULL"),
            ("mcp_server_ids", "ADD COLUMN mcp_server_ids JSON NULL"),
        ):
            if column in conversation_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE chat_conversation {ddl}"))
            logger.info("added chat_conversation.%s", column)

    message_columns = column_names("chat_message")
    if message_columns and "timeline" not in message_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE chat_message ADD COLUMN timeline JSON NULL"))
        logger.info("added chat_message.timeline")

    # 手动对话压缩：锚点消息 id 与用户给的压缩要求；chat_summary 表由 create_all 建。
    summary_columns = column_names("chat_summary")
    if summary_columns:
        for column, ddl in (
            ("cut_message_id", "ADD COLUMN cut_message_id BIGINT NULL"),
            ("instruction", "ADD COLUMN instruction VARCHAR(500) NULL"),
        ):
            if column in summary_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE chat_summary {ddl}"))
            logger.info("added chat_summary.%s", column)

    model_config_columns = column_names("model_config")
    if model_config_columns:
        for column, ddl in (
            ("reasoning_mode", "ADD COLUMN reasoning_mode VARCHAR(16) NOT NULL DEFAULT 'auto'"),
            ("request_extra", "ADD COLUMN request_extra JSON NULL"),
            ("temperature", "ADD COLUMN temperature INT NULL"),
            ("supports_vision", "ADD COLUMN supports_vision BOOLEAN NOT NULL DEFAULT 0"),
        ):
            if column in model_config_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE model_config {ddl}"))
            logger.info("added model_config.%s", column)

    database_columns = column_names("ops_database")
    if database_columns:
        for column, ddl in (
            ("writable", "ADD COLUMN writable TINYINT(1) NOT NULL DEFAULT 0"),
            ("color", "ADD COLUMN color VARCHAR(16) NULL"),
        ):
            if column in database_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE ops_database {ddl}"))
            logger.info("added ops_database.%s", column)

    user_columns = column_names("sys_user")
    if user_columns and "ops_write" not in user_columns:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE sys_user "
                    "ADD COLUMN ops_write TINYINT(1) NOT NULL DEFAULT 0"
                )
            )
            # grandfather：存量用户在旧模型下本来就什么都能做，全部置 1 保持
            # 现状；新建账号由 users.py 显式赋值。回填与 ALTER 同分支，只在
            # 列刚新增的这一次启动里执行，天然幂等。
            conn.execute(text("UPDATE sys_user SET ops_write = 1"))
        logger.info("added sys_user.ops_write and backfilled existing users")

    audit_columns = column_names("ops_audit_log")
    if audit_columns and "pending_action_id" not in audit_columns:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE ops_audit_log ADD COLUMN pending_action_id BIGINT NULL")
            )
        logger.info("added ops_audit_log.pending_action_id")

    agent_columns = column_names("agent")
    if agent_columns:
        for column, ddl in (
            ("use_ops", "ADD COLUMN use_ops TINYINT(1) NOT NULL DEFAULT 0"),
            ("chat_visible", "ADD COLUMN chat_visible TINYINT(1) NOT NULL DEFAULT 1"),
            ("use_memory", "ADD COLUMN use_memory TINYINT(1) NOT NULL DEFAULT 0"),
        ):
            if column in agent_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE agent {ddl}"))
            logger.info("added agent.%s", column)

        # agent.temperature 从 NOT NULL DEFAULT 30 改为 nullable，让智能体能表达
        # 「跟随模型配置」。先检测当前 nullability，只在 NOT NULL 时执行 MODIFY，保证幂等。
        agent_cols_meta = {c["name"]: c for c in columns_of("agent")}
        temp_col = agent_cols_meta.get("temperature")
        if temp_col and not temp_col["nullable"]:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE agent MODIFY temperature INT NULL DEFAULT NULL")
                )
            logger.info("modified agent.temperature to nullable")

    resume_columns = column_names("resume")
    if resume_columns:
        for column, ddl in (
            ("netdisk_fs_id", "ADD COLUMN netdisk_fs_id BIGINT NULL"),
            ("netdisk_path", "ADD COLUMN netdisk_path VARCHAR(512) NULL"),
        ):
            if column in resume_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE resume {ddl}"))
            logger.info("added resume.%s", column)

    # 在线简历「保存到简历」：记录同步到 resume 表的那一行。
    resume_doc_columns = column_names("resume_doc")
    if resume_doc_columns and "resume_id" not in resume_doc_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE resume_doc ADD COLUMN resume_id BIGINT NULL"))
        logger.info("added resume_doc.resume_id")

    # 运行认领业务对象：状态从 workflow_run 翻译出来。
    run_columns = column_names("workflow_run")
    if run_columns:
        for column, ddl in (
            ("subject_kind", "ADD COLUMN subject_kind VARCHAR(32) NULL"),
            ("subject_ref", "ADD COLUMN subject_ref VARCHAR(64) NULL"),
            ("subject_label", "ADD COLUMN subject_label VARCHAR(128) NULL"),
        ):
            if column in run_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE workflow_run {ddl}"))
            logger.info("added workflow_run.%s", column)
        if "idx_run_subject" not in {i["name"] for i in inspector.get_indexes("workflow_run")}:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE INDEX idx_run_subject ON workflow_run "
                        "(owner_id, subject_kind, subject_ref)"
                    )
                )
            logger.info("added workflow_run.idx_run_subject")

    # 工作流挂载的 MCP 服务 id 列表（mcp_server 新表由 create_all 建立）。
    workflow_columns = column_names("workflow")
    if workflow_columns and "mcp_server_ids" not in workflow_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE workflow ADD COLUMN mcp_server_ids JSON NULL"))
        logger.info("added workflow.mcp_server_ids")

    # 步骤行绑定开跑时的人设版本（agent_version 新表由 create_all 建立）。
    run_step_columns = column_names("workflow_run_step")
    if run_step_columns:
        for column, ddl in (
            ("agent_id", "ADD COLUMN agent_id BIGINT NULL"),
            ("agent_version", "ADD COLUMN agent_version INT NULL"),
            ("trace", "ADD COLUMN trace JSON NULL"),
        ):
            if column in run_step_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE workflow_run_step {ddl}"))
            logger.info("added workflow_run_step.%s", column)

    # 节点级 MCP 挂载：仅对所属步骤生效，与 workflow.mcp_server_ids 取并集。
    step_columns = column_names("workflow_step")
    if step_columns and "mcp_server_ids" not in step_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE workflow_step ADD COLUMN mcp_server_ids JSON NULL"))
        logger.info("added workflow_step.mcp_server_ids")

    # MCP 连通测试发现的工具快照，随 last_test_* 展示/作废。
    mcp_columns = column_names("mcp_server")
    if mcp_columns and "tools_snapshot" not in mcp_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE mcp_server ADD COLUMN tools_snapshot JSON NULL"))
        logger.info("added mcp_server.tools_snapshot")

    # Auto 模型：路由上的「对模型的定义」与日志上的决策快照。
    # 路由级有效期与 token 额度：留空即不限制，token_used 随调用日志累加。
    route_columns = column_names("ai_model_route")
    if route_columns:
        for column, ddl in (
            ("auto_eligible", "ADD COLUMN auto_eligible TINYINT(1) NOT NULL DEFAULT 0"),
            ("auto_tags", "ADD COLUMN auto_tags JSON NULL"),
            ("expires_at", "ADD COLUMN expires_at DATETIME NULL"),
            ("token_quota", "ADD COLUMN token_quota BIGINT NULL"),
            ("token_used", "ADD COLUMN token_used BIGINT NOT NULL DEFAULT 0"),
        ):
            if column in route_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE ai_model_route {ddl}"))
            logger.info("added ai_model_route.%s", column)

    call_log_columns = column_names("ai_call_log")
    if call_log_columns:
        for column, ddl in (
            ("auto_route", "ADD COLUMN auto_route JSON NULL"),
            ("cached_tokens", "ADD COLUMN cached_tokens INT NULL"),
        ):
            if column in call_log_columns:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE ai_call_log {ddl}"))
            logger.info("added ai_call_log.%s", column)

    # notify_log 补正文快照：移动 App 的历史消息要回放通知正文。新库随
    # create_all 已带此列，这里只给已存在的旧库补。
    notify_log_columns = column_names("notify_log")
    if notify_log_columns and "body" not in notify_log_columns:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE notify_log ADD COLUMN body VARCHAR(1024) NULL")
            )
        logger.info("added notify_log.body")

    # 素材库补打标分组列：从短视频存进来的首帧自动打上项目名，列表按标签分组展示。
    # 新库随 create_all 已带此列，这里只给已存在的旧库补。
    material_columns = column_names("material_asset")
    if material_columns and "tag" not in material_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE material_asset ADD COLUMN tag VARCHAR(128) NULL"))
        logger.info("added material_asset.tag")

    # 回收期列：删除改成「打上 deleted_at，窗口内可撤销」，过期才真删。
    # NULL 表示正常可见，旧库补上后所有存量行都是 NULL，行为与删除功能上线前一致。
    if material_columns and "deleted_at" not in material_columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE material_asset ADD COLUMN deleted_at DATETIME NULL"))
        logger.info("added material_asset.deleted_at")

    for table, retired in RETIRED_STATUS_COLUMNS.items():
        existing = column_names(table)
        for column in retired:
            if column not in existing:
                continue
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
            logger.info("dropped retired column %s.%s", table, column)

    _retire_project_assets(column_names)

    _backfill_default_projects()


def _retire_project_assets(column_names) -> None:
    """删掉「项目内参考图」留下的两列，并给镜头行补上素材引用列。

    只改形状、不搬数据：存量项目里没有一条参考图，而旧 asset id 指向的正是那种
    「跟着项目一起删」的文件——换算进素材库只会在工作台上留下点不开的引用。
    ``video_shot`` 是已存在的老表，``create_all`` 看不见它的新列，所以在这儿补一次。

    JSON 列不给 DB 默认值（MySQL 的 JSON 默认值要 8.0.13 以上的表达式默认值才写得出来），
    存量行读到的是 NULL，服务层一律按「没引用任何素材」处理。
    """
    shot_cols = column_names("video_shot")
    if shot_cols and "material_ids" not in shot_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_shot ADD COLUMN material_ids JSON NULL"))
        logger.info("added video_shot.material_ids")
    if shot_cols and "ref_asset_ids" in shot_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_shot DROP COLUMN ref_asset_ids"))
        logger.info("dropped video_shot.ref_asset_ids")
    # 场景标识：链式衔接用它判断相邻两镜是不是同一个场景。存量行留空串（= 没写标识，
    # 那一镜不参与衔接），新库随 create_all 已带这一列。
    if shot_cols and "scene_key" not in shot_cols:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE video_shot ADD COLUMN scene_key VARCHAR(64) NOT NULL DEFAULT ''")
            )
        logger.info("added video_shot.scene_key")

    project_cols = column_names("video_project")
    if project_cols and "assets" in project_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_project DROP COLUMN assets"))
        logger.info("dropped video_project.assets")

    # 人物库：项目角色组（video_character.id 的字符串列表）。新库随 create_all
    # 已带此列，旧库在这儿补；JSON 不给 DB 默认值，存量行读到 NULL，服务层按空
    # 角色组（[]）处理。video_character 表本身由 create_all 建，不在这儿补。
    if project_cols and "character_ids" not in project_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_project ADD COLUMN character_ids JSON NULL"))
        logger.info("added video_project.character_ids")

    if project_cols and "creation_mode" not in project_cols:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE video_project ADD COLUMN creation_mode "
                    "VARCHAR(32) NOT NULL DEFAULT 'idea'"
                )
            )
        logger.info("added video_project.creation_mode")
    if project_cols and "template_material_id" not in project_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_project ADD COLUMN template_material_id BIGINT NULL"))
        logger.info("added video_project.template_material_id")
    if project_cols and "template_analysis" not in project_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_project ADD COLUMN template_analysis LONGTEXT NULL"))
        logger.info("added video_project.template_analysis")
    if project_cols and "face_swap" not in project_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_project ADD COLUMN face_swap JSON NULL"))
        logger.info("added video_project.face_swap")

    # 人物库软删除：角色删除先进回收期，旧库在这儿补 deleted_at；
    # 存量行读到 NULL，服务层一律按正常角色处理，行为与上线前一致。
    character_cols = column_names("video_character")
    if character_cols and "deleted_at" not in character_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_character ADD COLUMN deleted_at DATETIME NULL"))
        logger.info("added video_character.deleted_at")
    # 方舟虚拟人像素材 id：存量角色没有素材，读到空串，渲染仍走形象图。
    # 用 DEFAULT '' 而不是 NULL，是为了让「没填」与「列刚加上」在下游是同一个值。
    if character_cols and "asset_id" not in character_cols:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE video_character "
                    "ADD COLUMN asset_id VARCHAR(128) NOT NULL DEFAULT ''"
                )
            )
        logger.info("added video_character.asset_id")
    # 角色专属音色：存量角色没有音色，读到空串，配音退回项目统一音色，行为与升级前一致。
    if character_cols and "voice_id" not in character_cols:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE video_character "
                    "ADD COLUMN voice_id VARCHAR(128) NOT NULL DEFAULT ''"
                )
            )
        logger.info("added video_character.voice_id")

    # 尾帧链式渲染：视频作业成功时转存上游返回的 last_frame_url，供下一镜当首帧。
    media_cols = column_names("media_job")
    if media_cols and "last_frame_rel_path" not in media_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE media_job ADD COLUMN last_frame_rel_path VARCHAR(512) NULL"))
        logger.info("added media_job.last_frame_rel_path")
    if media_cols and "claim_until" not in media_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE media_job ADD COLUMN claim_until DATETIME NULL"))
        logger.info("added media_job.claim_until")


def _backfill_default_projects() -> None:
    """给每一个没有归属的知识类型找一个项目安放。

    按 owner 各建一个项目，而不是共用一个：项目就是检索边界，而一个跨用户的边界
    正好会造成其他地方处处按 owner 收敛所要防止的那种泄漏。
    """
    with SessionLocal() as db:
        owner_ids = db.scalars(
            select(KnowledgeType.owner_id)
            .where(KnowledgeType.project_id == 0)
            .distinct()
        ).all()
        if not owner_ids:
            return

        for owner_id in owner_ids:
            project = db.scalar(
                select(KbProject).where(
                    KbProject.owner_id == owner_id,
                    KbProject.name == DEFAULT_PROJECT_NAME,
                )
            )
            if project is None:
                project = KbProject(
                    owner_id=owner_id,
                    name=DEFAULT_PROJECT_NAME,
                    description="迁移时自动创建，用于存放已有的知识类型",
                )
                db.add(project)
                db.flush()

            db.query(KnowledgeType).filter(
                KnowledgeType.owner_id == owner_id,
                KnowledgeType.project_id == 0,
            ).update({KnowledgeType.project_id: project.id})

        db.commit()
        logger.info("backfilled knowledge types into default projects for %d owner(s)", len(owner_ids))


def validate_local_tools() -> None:
    """发现代码注册的本地工具并完成校验。

    工具以代码为唯一事实源（services/tools/builtins/），启动时扫一遍：
    重名、保留名冲突、非法命名、缺注解、docstring 不合规直接拒绝启动，
    而不是等到对话里勾选时才暴露。
    """
    count = validate_local_tool_registry()
    logger.info("validated %d local tool(s)", count)


def seed_agents() -> None:
    """安装内置智能体（幂等）。"""
    with SessionLocal() as db:
        seed_builtin_agents(db)
        # 版本功能上线前就存在的用户智能体没有任何快照：按当前值补 v1，
        # 让之后的运行总有版本可绑。内置的已在 seed 里对账过，这里再扫是幂等空转。
        from app.models.entities import Agent
        from app.services.agent_versions import ensure_versions

        agents = list(db.scalars(select(Agent)).all())
        added = ensure_versions(db, agents)
        if added:
            logger.info("backfilled v1 snapshot for %d legacy agent(s)", added)


def seed_workflows() -> None:
    """安装内置工作流定义（幂等）。

    和内置智能体同一条管线：人设在 agent 上，「哪几步、每步喂什么模板」在工作流
    上，两者都在启动时就地刷新，改了代码重启即生效。
    """
    with SessionLocal() as db:
        seed_builtin_workflows(db)


def reset_stale_jobs() -> None:
    """把上一个进程中途遗留下来的任务收尾。

    后台任务与待确认项都活在 Gunicorn worker 内部，因此一次重启会悄悄把它们
    丢掉：文档永远停在 ``indexing`` 状态，待确认命令永远等不到回答。在启动时
    把这些情况转成明确的终态，至少能让它们暴露出来并且可以重试。

    简历、面试题、幻灯片这些 AI 生成任务以前各自在业务行上留一份「生成中」，
    也就各自要有一份收尾；它们的状态现在长在 ``workflow_run`` 上，统一交给
    :func:`reset_stale_runs`。
    """
    with SessionLocal() as db:
        reset_stale_indexing(db)
        # 仓库同步任务与文档索引同一个单 worker 口径，重启同样需要把卡在
        # syncing 的仓库行收成可重试的 error。
        reset_stale_repo_syncs(db)
        # 进程重启同样会丢下「等用户确认」的运维写命令——发起它们的 SSE 流
        # 已经断了，统一物化为 expired。
        reset_stale_ops_actions(db)
        # 工作流跑在请求进程里，重启会把它连同正在执行的步骤一起丢掉。
        reset_stale_runs(db)
        # 删类型/项目路径只删了台账行，本地 clone 目录在这里统一收尸。
        gc_orphan_repo_dirs(db)


def prune_workflow_runs() -> None:
    """清掉过了保留窗口的运行记录（启动时一次，全站口径）。

    放在 ``reset_stale_jobs`` 之后：那条把上个进程遗留的 ``running`` 收成了失败，
    先收尾再清理，否则它们会作为「还在跑」被一直留着。
    """
    with SessionLocal() as db:
        prune_runs(db)


def prune_notify_logs() -> None:
    """清掉过了保留窗口的通知发送记录（启动时一次，全站口径）。

    只动 ``notify_log``（发送留痕），渠道配置不受影响；与收尾步骤没有
    顺序依赖——被清掉的只是日志，不是状态本身，放最后纯粹是归类。
    """
    notify_dispatch.prune_notify_logs()


def prune_app_messages() -> None:
    """清掉超过 App 收件箱保留窗口的消息，不影响 webhook 审计日志。"""
    app_inbox.prune_app_messages()


def bootstrap_admin(settings: Settings) -> None:
    """在 ``sys_user`` 为空时创建第一个管理员。

    除非两项凭据都已配置，否则跳过；这里故意不留任何兜底账号，因为一个内置的
    默认密码和没有密码是一回事。
    """
    username = settings.BOOTSTRAP_ADMIN_USERNAME.strip()
    password = settings.BOOTSTRAP_ADMIN_PASSWORD

    with SessionLocal() as db:
        user_count = db.scalar(select(func.count()).select_from(SysUser)) or 0
        if user_count:
            return

        if not username or not password:
            logger.warning(
                "sys_user is empty and BOOTSTRAP_ADMIN_USERNAME / "
                "BOOTSTRAP_ADMIN_PASSWORD are not set - nobody can log in. "
                "Set both and restart to create the first administrator."
            )
            return

        db.add(
            SysUser(
                username=username,
                password_hash=hash_password(password),
                nickname=username,
                status=True,
                is_admin=True,
            )
        )
        db.commit()
        logger.info("bootstrapped initial administrator %r", username)
