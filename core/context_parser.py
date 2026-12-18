from dataclasses import dataclass, field

from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.api.all import AstrBotConfig, AstrMessageEvent
from astrbot.api.agents import (
    TextPart,
    ImageURLPart,
    AudioURLPart,
)

from . import helper


@dataclass
class ContextParser:
    """SmartFilter上下文解析类
    2.4.0加入，用于上下文的截断和规范化
    """

    context: list[dict]
    """OpenAI格式上下文消息"""
    skip_config: list
    """格式化后的跳过配置"""
    ab_config: AstrBotConfig
    """当前会话的astrbot config"""
    event: AstrMessageEvent
    """当前对话的event对象"""
    plugin_context: Context
    """当前插件的context"""
    plugin_config: AstrBotConfig
    """当前插件的config"""
    spe_msg: list = field(default_factory=list)
    """当前会话可以被模型正常处理的特殊消息类型"""
    provider_ability: list = field(default_factory=list)

    def _get_provider_ability(self, provider_id: str) -> list:
        provider = self.plugin_context.get_provider_by_id(provider_id)
        modalities = (
            provider.provider_config.get("modalities") if provider is not None else None
        )
        # AstrBot treats missing/empty modalities as supporting all modalities.
        return list(modalities) if modalities else []

    def __post_init__(self):
        self.provider_ability = self._get_provider_ability(
            self.plugin_config["filter_config"]["filter_provider"]
        )

    @staticmethod
    def _provider_supports(provider_ability: list, modality: str) -> bool:
        return not provider_ability or modality in provider_ability

    def _normalize_str(
        self,
        content,
        *,
        collect_media: bool = False,
        provider_ability: list | None = None,
    ) -> str:
        if isinstance(content, str):
            return self._remove_astrbot_system_reminder(content)
        ability = (
            self.provider_ability if provider_ability is None else provider_ability
        )
        r_str = ""
        for obj in content:
            if obj["type"] == "image_url":
                if self._provider_supports(ability, "image"):
                    if collect_media:
                        self.spe_msg.append(obj)
                else:
                    r_str += "[图片]"
            elif obj["type"] == "audio_url":
                if self._provider_supports(ability, "audio"):
                    if collect_media:
                        self.spe_msg.append(obj)
                else:
                    r_str += "[语音]"
            elif obj.get("text"):
                r_str += obj["text"]
                r_str = self._remove_astrbot_system_reminder(r_str)
        return r_str

    def _clear_other_calls(self):
        clear_index = []
        for i, obj in enumerate(self.context):
            if obj["role"] != "user":
                clear_index.append(i)
            elif helper.is_skip(
                self.skip_config,
                self._remove_astrbot_system_reminder(
                    self._normalize_str(obj["content"])
                ),
            ):
                clear_index.append(i)
                logger.debug(
                    f"消息{self._remove_astrbot_system_reminder(self._normalize_str(obj['content']))}符合跳过配置，不计入多轮审核。"
                )
        self.context = [
            obj for i, obj in enumerate(self.context) if i not in clear_index
        ]

    def _provider_extra_on(self) -> bool:
        return (
            self.ab_config["provider_settings"]["identifier"]
            or self.ab_config["provider_settings"]["group_name_display"]
            or self.ab_config["provider_settings"]["datetime_system_prompt"]
        )

    def _group_ltm_on(self) -> bool:
        return self.event.get_group() and (
            self.ab_config["provider_ltm_settings"]["group_icl_enable"]
            or self.ab_config["provider_ltm_settings"]["active_reply"]["enable"]
        )

    def _remove_astrbot_system_reminder(
        self, ori_str: str
    ) -> str:  # 去除astrbot的系统提示<system_reminder>
        if not (self._provider_extra_on() or self._group_ltm_on()):
            logger.debug("没有<system_reminder>后缀，不剥离")
            return ori_str
        if ori_str.rfind("<system_reminder>") != -1:
            return ori_str[: ori_str.rfind("<system_reminder>")]
        else:
            return ori_str

    def parse_context(self, role_lenth: int) -> list:
        """将最近的几轮对话整理成一条user消息
        Args:
            role_lenth(int):需要保留的轮数
        Returns:
            message(list):格式化后的消息
        """
        logger.debug(f"context原始内容：\n{self.context}")
        self._clear_other_calls()
        self.context = self.context[max(0, len(self.context) - role_lenth) :]
        self.spe_msg = []
        parsed_str = ""
        for i, context_obj in enumerate(self.context):
            text = self._normalize_str(context_obj["content"], collect_media=True)
            parsed_str += f"\n[Round{i + 1}]{text}"
        content = [TextPart(text=parsed_str.strip())]
        for obj in self.spe_msg:
            if obj["type"] == "image_url":
                content.append(ImageURLPart.model_validate(obj))
            elif obj["type"] == "audio_url":
                content.append(AudioURLPart.model_validate(obj))
        return content

    def parse_current(
        self,
        text: str,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        provider_id: str | None = None,
    ) -> list:
        """Build content parts for the user message currently being reviewed.

        The history in ``contexts`` does not contain the current user turn.
        Only pass media from the current request here, and attach it when the
        target provider supports that modality; otherwise preserve a text
        placeholder so the model still knows media was supplied.
        """
        content_blocks = []
        if text:
            content_blocks.append({"type": "text", "text": text})
        for url in image_urls or []:
            if isinstance(url, str) and url:
                content_blocks.append({"type": "image_url", "image_url": {"url": url}})
        for url in audio_urls or []:
            if isinstance(url, str) and url:
                content_blocks.append({"type": "audio_url", "audio_url": {"url": url}})

        ability = (
            self.provider_ability
            if provider_id is None
            else self._get_provider_ability(provider_id)
        )
        self.spe_msg = []
        normalized_text = self._normalize_str(
            content_blocks, collect_media=True, provider_ability=ability
        )
        content = [TextPart(text=normalized_text)] if normalized_text else []
        for obj in self.spe_msg:
            if obj["type"] == "image_url":
                content.append(ImageURLPart.model_validate(obj))
            elif obj["type"] == "audio_url":
                content.append(AudioURLPart.model_validate(obj))
        return content
