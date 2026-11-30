"""模型配置的存取，按单个用户隔离。

所有查询都要经过 :meth:`ModelConfigService._scope` 或 :func:`default_model_config`，
这样 handler 就不会因为漏写一个过滤条件而误读到别人的配置。
"""
from __future__ import annotations

import logging
from typing import List, Optional

from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session

from app.crypto import DecryptionError, decrypt, encrypt, is_masked, mask
from app.models.entities import ChatConversation, ModelConfig, WorkflowStep
from app.models.schemas import (
    ModelConfigCreate,
    ModelConfigItem,
    ModelConfigUpdate,
    ModelPurpose,
)
from app.timeutil import db_now

logger = logging.getLogger("yangvis.model_config")

# 各家控制台上的「复制接入地址」经常给的是能直接跑通一次调用的完整 URL，接口路径
# 也在里面。拼请求时那一段是系统自己加的，多带一份就是 ``…/v3/chat/completions/chat/completions``，
# 上游只回一个看不出原因的 404。保存时把这一截去掉，让库里存的始终是「到版本号那一层」。
# 顺序有讲究：更长的必须排在前面，否则 ``/chat/completions`` 会先被 ``/completions``
# 命中，剩下一个说不清是什么的 ``…/v3/chat``。
_ENDPOINT_SUFFIXES = (
    "/chat/completions",
    "/contents/generations/tasks",
    "/tools/face-swap-video",
    "/images/generations",
    "/audio/speech",
    "/v1/swap",
    "/embeddings",
    "/responses",
    "/completions",
)


def normalize_base_url(raw: str) -> str:
    """去空白与尾斜杠、补上缺失的协议、去掉误粘的接口路径。

    协议只补 ``https://``：绝大多数上游是公网 HTTPS，本地裸 HTTP 的服务（vLLM、
    Ollama）还得由人自己写清楚，猜成 https 反而更难懂。
    """
    value = (raw or "").strip().rstrip("/")
    if value and "://" not in value:
        value = f"https://{value}"
    for suffix in _ENDPOINT_SUFFIXES:
        if value.endswith(suffix):
            return value[: -len(suffix)].rstrip("/")
    return value


def default_model_config(
    db: Session, owner_id: int, purpose: ModelPurpose
) -> Optional[ModelConfig]:
    """某个用途的默认配置，没有则 None。

    「能不能拿来用」是调用方的事：对话要 `last_test_ok`，embedding 还要
    `vector_size`，各处门的口径不一样，所以这里只负责查。
    """
    return db.scalar(
        select(ModelConfig).where(
            ModelConfig.owner_id == owner_id,
            ModelConfig.purpose == purpose.value,
            ModelConfig.is_default.is_(True),
        )
    )


class ModelConfigService:
    """针对单个用户的模型配置做增删改查。"""

    def __init__(self, db: Session, owner_id: int) -> None:
        self._db = db
        self._owner_id = owner_id

    # -- 内部方法 -----------------------------------------------------------

    def _scope(self, stmt: Select) -> Select:
        """把查询限定在当前 owner 上。所有读操作都必须经过这里。"""
        return stmt.where(ModelConfig.owner_id == self._owner_id)

    def _get_or_none(self, config_id: int) -> Optional[ModelConfig]:
        return self._db.scalar(self._scope(select(ModelConfig).where(ModelConfig.id == config_id)))

    # -- 查询 ---------------------------------------------------------------

    def list(self, purpose: Optional[ModelPurpose] = None) -> List[ModelConfig]:
        stmt = self._scope(select(ModelConfig))
        if purpose is not None:
            stmt = stmt.where(ModelConfig.purpose == purpose.value)
        stmt = stmt.order_by(ModelConfig.is_default.desc(), ModelConfig.id.desc())
        return list(self._db.scalars(stmt).all())

    def get(self, config_id: int) -> ModelConfig:
        config = self._get_or_none(config_id)
        if config is None:
            # 返回 404 而不是 403：告诉调用方「这行记录存在，只是属于别人」，
            # 本身就是一点信息泄露。
            raise LookupError("模型配置不存在")
        return config

    def get_default(self, purpose: ModelPurpose) -> Optional[ModelConfig]:
        return default_model_config(self._db, self._owner_id, purpose)

    # -- 变更操作 -----------------------------------------------------------

    def create(self, payload: ModelConfigCreate) -> ModelConfig:
        config = ModelConfig(
            owner_id=self._owner_id,
            purpose=payload.purpose.value,
            title=payload.title,
            model_name=payload.model_name,
            base_url=normalize_base_url(payload.base_url),
            api_key_enc=encrypt(payload.api_key),
            remark=payload.remark,
            reasoning_mode=payload.reasoning_mode.value,
            request_extra=payload.request_extra,
            temperature=payload.temperature,
            supports_vision=payload.supports_vision,
            is_default=False,
        )
        self._db.add(config)
        self._db.flush()

        # 某一类下的第一份配置自动成为默认，这样新账号不用多点一次就能用。
        if self.get_default(payload.purpose) is None:
            config.is_default = True

        self._db.commit()
        self._db.refresh(config)
        logger.info(
            "owner %s created model config %s (%s, %s, default=%s)",
            self._owner_id,
            config.id,
            config.purpose,
            config.model_name,
            config.is_default,
        )
        return config

    def update(self, config_id: int, payload: ModelConfigUpdate) -> ModelConfig:
        config = self.get(config_id)
        data = payload.model_dump(exclude_unset=True)

        for field in ("title", "model_name", "remark"):
            if field in data and data[field] is not None:
                setattr(config, field, data[field])

        if data.get("purpose") is not None:
            config.purpose = data["purpose"].value

        # 这两项不参与「为空就不动」那套：前端每次都整份表单提交，
        # request_extra 传 null 就是「清空」，不能当成「没改」。
        if data.get("reasoning_mode") is not None:
            config.reasoning_mode = data["reasoning_mode"].value
        request_extra_changed = False
        if "request_extra" in data:
            new_extra = data["request_extra"] or None
            request_extra_changed = new_extra != config.request_extra
            config.request_extra = new_extra

        # temperature 同理：前端显式传 null 表示「清空回不指定」，不是「没改」。
        if "temperature" in data:
            config.temperature = data["temperature"]

        # 能力声明不是凭据：改了它不影响已经验证过的连通性。
        if data.get("supports_vision") is not None:
            config.supports_vision = bool(data["supports_vision"])

        # 换了凭据、或换了要塞进请求体的私有参数，都可能让上游当场报错，
        # 而探测走的正是同一个客户端，所以两者一样处理。
        invalidates_last_test = False
        if data.get("base_url"):
            new_url = normalize_base_url(data["base_url"])
            invalidates_last_test = invalidates_last_test or new_url != config.base_url
            config.base_url = new_url

        # api_key 为空或者是打码后的值，都表示「别动它」。要是把掩码原样写
        # 回去，那么有人只改了个标题，一把能用的 key 就当场被抹掉了，而且
        # 直到下一次调用才会暴露出来。
        api_key = data.get("api_key")
        if api_key is not None and api_key != "" and not is_masked(api_key):
            config.api_key_enc = encrypt(api_key)
            invalidates_last_test = True

        invalidates_last_test = invalidates_last_test or request_extra_changed

        if invalidates_last_test:
            # 之前那次测试通过，已经不能说明任何问题了。
            config.last_test_ok = False
            config.last_test_error = None
            config.vector_size = None
            if config.is_default:
                config.is_default = False
                logger.info("config %s lost default status after a credential change", config.id)

        self._db.commit()
        self._db.refresh(config)
        logger.info(
            "owner %s updated model config %s (invalidates_last_test=%s)",
            self._owner_id,
            config.id,
            invalidates_last_test,
        )
        return config

    def delete(self, config_id: int) -> None:
        config = self.get(config_id)
        was_default = config.is_default
        purpose = ModelPurpose(config.purpose)

        # 配置删了，引用它的行不会跟着消失：会话与个人工作流步骤各留一个
        # ``model_config_id``，之后按 id 去取配置就撞 LookupError——主链路把它变成
        # 404，后台收尾任务里那个异常则没人接。清空等于退回「跟随默认配置」，
        # 正是删掉这份配置之后该有的行为。不补 owner 过滤也安全：写入路径都校验过
        # 配置属于本人，别人的行指不过来。``workflow_run_step`` 不跟着清——那一列记的
        # 是「这一步当时实际用了哪份」，是留痕。
        for row_type in (ChatConversation, WorkflowStep):
            self._db.execute(
                update(row_type)
                .where(row_type.model_config_id == config_id)
                .values(model_config_id=None)
            )

        self._db.delete(config)
        self._db.flush()

        # 顶上另一份验证过的配置，免得删掉之后这个功能悄无声息地不可用了。
        if was_default:
            replacement = self._db.scalar(
                self._scope(select(ModelConfig))
                .where(
                    ModelConfig.purpose == purpose.value,
                    ModelConfig.last_test_ok.is_(True),
                )
                .order_by(ModelConfig.id.desc())
            )
            if replacement is not None:
                replacement.is_default = True

        self._db.commit()
        logger.info(
            "owner %s deleted model config %s (%s, was_default=%s, replacement=%s)",
            self._owner_id,
            config_id,
            purpose.value,
            was_default,
            replacement.id if was_default and replacement is not None else None,
        )

    def set_default(self, config_id: int) -> ModelConfig:
        config = self.get(config_id)

        # 要求先通过测试，就把「我的助手坏了」这种事，提前变成配置阶段
        # 一条明确的报错。
        if not config.last_test_ok:
            raise ValueError("请先通过连通性测试，再设为默认")

        for other in self.list(ModelPurpose(config.purpose)):
            other.is_default = other.id == config.id

        self._db.commit()
        self._db.refresh(config)
        # embedding 默认切换意味着既有索引和新模型可能不一致，审计意义单独标注。
        if config.purpose == ModelPurpose.EMBEDDING.value:
            logger.info(
                "owner %s switched the default embedding model to config %s "
                "(existing index may need a rebuild)",
                self._owner_id,
                config.id,
            )
        else:
            logger.info(
                "owner %s set model config %s as the default for %s",
                self._owner_id,
                config.id,
                config.purpose,
            )
        return config

    def record_test_result(
        self,
        config: ModelConfig,
        *,
        ok: bool,
        message: str,
        vector_size: Optional[int] = None,
    ) -> None:
        config.last_tested_at = db_now()
        config.last_test_ok = ok
        config.last_test_error = None if ok else message[:512]
        if vector_size is not None:
            config.vector_size = vector_size
        self._db.commit()
        # 失败原因 providers 里已经记过 warning，这里只留状态变更。
        logger.info("model config %s connectivity test: ok=%s", config.id, ok)

    # -- 序列化 -------------------------------------------------------------

    def to_item(self, config: ModelConfig) -> ModelConfigItem:
        """转成 API 返回的结构，同时把凭证打码。"""
        try:
            api_key = mask(decrypt(config.api_key_enc))
            key_error = None
        except DecryptionError as exc:
            # 同 ops：解密失败意味着密钥轮换或数据损坏，必须留痕。
            logger.warning("failed to decrypt the api key of model config %s", config.id)
            api_key = ""
            key_error = str(exc)

        return ModelConfigItem(
            id=config.id,
            purpose=ModelPurpose(config.purpose),
            title=config.title,
            model_name=config.model_name,
            base_url=config.base_url,
            api_key=api_key,
            api_key_error=key_error,
            remark=config.remark,
            is_default=config.is_default,
            vector_size=config.vector_size,
            reasoning_mode=config.reasoning_mode or "auto",
            request_extra=config.request_extra,
            temperature=config.temperature,
            supports_vision=config.supports_vision,
            last_tested_at=config.last_tested_at,
            last_test_ok=config.last_test_ok,
            last_test_error=config.last_test_error,
            created_at=config.created_at,
            updated_at=config.updated_at,
        )
