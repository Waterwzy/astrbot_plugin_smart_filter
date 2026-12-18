import asyncio
import copy
import datetime
import re
import time
import traceback
import uuid
import secrets

import pendulum

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import request
from astrbot.api.agents import (
    UserMessageSegment,
    TextPart,
    ImageURLPart,
    AudioURLPart,
    SystemMessageSegment,
)

from .core import helper
from .core.context_parser import ContextParser
from .core.manager.api_manager import api_manager
from .core.manager.command_manager import command_manager
from .core.manager.file_manager import file_manager
from .core.manager.notify_manager import NotifyManager

# pyright: reportAttributeAccessIssue=false

SECONDS_PER_DAY = 86400


class SmartFilter(Star):
    """Smart_filter主类"""

    # 初始化与兼容层
    def __init__(self, context: Context, config: AstrBotConfig):
        """同步初始化行为，主要是为了定义自身的各种属性"""
        super().__init__(context)
        self.config = config
        """从AstrBot导入的插件配置"""
        self.ban_list = {}
        """插件核心持久化数据，记录了消息平台；违规记录；封禁信息等"""
        self._sf_lock = asyncio.Lock()
        """smart_filter全局互斥锁，保护ban_list读写和文件安全"""
        self._last_unban_ts: float = 0.0
        """记录上次全量清理过期封禁的时间戳，用于定期触发 unban_all"""
        self._unban_interval: float = 300.0
        """全量清理的最小间隔（秒），默认 5 分钟"""
        self._notify_manager = None
        """违规通知管理器，统一负责违规通知与DEBUG模式消息的发送、重试与落盘恢复"""
        self.skip_config = []
        """跳过消息配置项"""

        # Register Web API for violations page
        self.context.register_web_api(
            "/astrbot_plugin_smart_filter/violations/list",
            self.api_get_violations,
            ["GET"],
            "Get violations list",
        )
        self.context.register_web_api(
            "/astrbot_plugin_smart_filter/violations/ban",
            self.api_ban_users,
            ["POST"],
            "Ban selected users",
        )
        self.context.register_web_api(
            "/astrbot_plugin_smart_filter/violations/clear",
            self.api_clear_violations,
            ["POST"],
            "Clear user violations",
        )
        self.context.register_web_api(
            "/astrbot_plugin_smart_filter/violations/unban",
            self.api_unban_users,
            ["POST"],
            "Unban selected users",
        )

    async def initialize(self):
        """异步的插件初始化方法，当实例化该插件类之后会自动调用该方法。"""
        async with self._sf_lock:
            await file_manager.initialize(StarTools.get_data_dir())
            self.ban_list = await file_manager.read_file()
            await self.handle_update()

        api_manager.initialize(self)
        command_manager.initialize(self)
        # 配置验证
        if self.config["command_config"]["check_disshow_time"] <= 0:
            logger.error("配置参数check_disshow_time不能小于或等于0")
        if self.config["filter_config"]["filter_roles"] < 0:
            logger.error("配置参数filter_roles不能小于0")
        # 兼容层：数据迁移与通知管理器初始化（迁移必须先于通知队列恢复执行）
        async with self._sf_lock:
            if "v2.3.0" not in self.ban_list["data_migrate_tag"]:
                logger.info("正在进行v2.3.0数据更新...")
                for plat, plat_info in self.ban_list["prohibits"].items():
                    for user, pro_list in plat_info.items():
                        for i, pro in enumerate(pro_list):
                            if not isinstance(pro, dict):
                                new_type = {
                                    "word": pro,
                                    "time": pendulum.now().timestamp(),
                                    "show": True,
                                }
                                pro_list[i] = new_type
                self.ban_list["data_migrate_tag"].append("v2.3.0")
                await file_manager.write_file(self.ban_list)
            # 兼容层：v2.6.0起，待通知队列条目统一为{"id", "times", "content"}格式
            if "v2.6.0" not in self.ban_list["data_migrate_tag"]:
                logger.info("正在进行v2.6.0数据迁移...")
                migrated_pending = []
                for item in self.ban_list["pending_notifications"]:
                    if isinstance(item, dict) and "content" in item:
                        # 新格式条目原样保留
                        migrated_pending.append(item)
                        continue
                    if isinstance(item, dict):
                        # 旧格式（v2.6.0及以前）条目为违规信息字典，重新拼装为完整的通知文案
                        migrated_pending.append(
                            {
                                "id": str(uuid.uuid4()),
                                "times": int(item.get("retry_count", 0) or 0),
                                "content": self._format_violation_notify(item),
                            }
                        )
                        continue
                    logger.warning(
                        f"v2.6.0数据迁移：无法识别的待通知条目将被丢弃：{item}"
                    )
                self.ban_list["pending_notifications"] = migrated_pending
                self.ban_list["data_migrate_tag"].append("v2.6.0")
                await file_manager.write_file(self.ban_list)
            # 兼容层：v2.7.0起，违规消息每条都增加唯一ID，并且增加raw字段
            if "v2.7.0" not in self.ban_list["data_migrate_tag"]:
                logger.info("正在进行v2.7.0数据迁移...")
                for item in self.ban_list["prohibits"].values():
                    for p_list in item.values():
                        for p_content in p_list:
                            if p_content.get("id") is None:
                                p_content["id"] = "abpsfpt-" + secrets.token_hex(
                                    nbytes=10
                                )
                            if p_content.get("raw") is None:
                                p_content["raw"] = ""
                self.ban_list["data_migrate_tag"].append("v2.7.0")
                await file_manager.write_file(self.ban_list)
            # 数据清洗层
            if await self.refresh_all_times():
                await file_manager.write_file(self.ban_list)
            # 违规通知与DEBUG模式的发送统一由notify_manager管理（需已配置umo）
            if (
                self.config.get("notify_config", {}).get("enable_notify", False)
                and self.config["notify_config"]["notify_umo"]
            ):
                self._notify_manager = NotifyManager(self)
                restored = await self._notify_manager.resume()
                # 队列已装入内存，清空数据文件中的快照，避免下次初始化重复恢复
                if self.ban_list["pending_notifications"]:
                    self.ban_list["pending_notifications"] = []
                    await file_manager.write_file(self.ban_list)
                if self.config.get("notify_config", {}).get("enable_notify", False):
                    logger.info("[违规通知] 已启用违规通知功能，通知将发送至管理员")
                    logger.info(
                        f"[违规通知] 重试配置：间隔 {self.config['notify_config']['notify_retry_intrvael']}秒，最多重试 {self.config['notify_config']['notify_max_retries']}次"
                    )
                if restored:
                    logger.info(f"[违规通知] 已恢复{restored}条停机时未发送成功的通知")
            else:
                if self.config.get("notify_config", {}).get("enable_notify", False):
                    logger.warning("[违规通知]已启用违规通知功能，但管理员尚未注册")
                else:
                    logger.info("[违规通知] 违规通知功能未启用")
        # 配置转换层
        for content in self.config["filter_config"]["skip_schema"]:
            if content["__template_key"] != "default":
                continue
            if content["match_type"] != "regex":
                self.skip_config.append(
                    {"type": content["match_type"], "content": content["match_content"]}
                )
            else:
                try:
                    con = re.compile(content["match_content"])
                except Exception as e:
                    logger.error(
                        f"SmartFilter编译正则表达式错误。原始字符串{content['match_content']}，错误{e}"
                    )
                    continue
                self.skip_config.append({"type": "regex", "content": con})

    async def handle_update(self):
        """处理配置项的更新行为"""
        for key in list(self.ban_list["prohibits"]):
            if key not in self.config["platform_config"]["available_platforms"]:
                self.ban_list["prohibits"].pop(key, None)
        for key in list(self.ban_list["banners"]):
            if key not in self.config["platform_config"]["available_platforms"]:
                self.ban_list["banners"].pop(key, None)
        for key in list(self.ban_list["white_list"]):
            if key not in self.config["platform_config"]["available_platforms"]:
                self.ban_list["white_list"].pop(key, None)
        for key in self.config["platform_config"]["available_platforms"]:
            if key not in self.ban_list["prohibits"]:
                self.ban_list["prohibits"][key] = {}
            if key not in self.ban_list["banners"]:
                self.ban_list["banners"][key] = {}
            if key not in self.ban_list["white_list"]:
                self.ban_list["white_list"][key] = []
        self.ban_list["available_platforms"] = self.config["platform_config"][
            "available_platforms"
        ]
        await self.handle_white_list_update(self.config)
        await file_manager.write_file(self.ban_list)

    async def handle_white_list_update(self, config: AstrBotConfig):
        """处理白名单的更新行为"""
        for key in self.ban_list["available_platforms"]:
            self.ban_list["white_list"][key] = []
        for user_item in config["platform_config"]["white_list"]:
            if (
                user_item["__template_key"] != "white_list_temp"
                or user_item["platform"] not in self.ban_list["available_platforms"]
            ):
                continue
            self.ban_list["white_list"][user_item["platform"]].append(
                user_item["user_id"]
            )

    # 指令定义层
    @filter.command_group("sf")
    def sf(self):
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("ban")
    async def sf_ban(
        self,
        event: AstrMessageEvent,
        user_id: str,
        times: str,
        plat_name: str | None = None,
    ):
        """按照id封禁某位用户一段时间
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            user_id(str):需要封禁的用户id
            times(str):需要封禁的时间
            plat_name(str|None):封禁的消息平台，默认为None，即当前指令所在的消息平台
        """
        await command_manager.ban(event, user_id, times, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("unban")
    async def sf_unban(
        self, event: AstrMessageEvent, user_id: str, plat_name: str | None = None
    ):
        """按照id手动解封某位用户
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            user_id(str):需要解封禁的用户id
            plat_name(str|None):解封禁的消息平台，默认为None，即当前指令所在的消息平台
        """
        await command_manager.unban(event, user_id, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("bancount")
    async def sf_bancount(
        self,
        event: AstrMessageEvent,
        count: int,
        times: str,
        plat_name: str | None = None,
    ):
        """按照封禁次数自动封禁一批用户一段时间
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            count(int):封禁消息数量阈值
            times(str):需要封禁的时间
            plat_name(str|None):封禁的消息平台，默认为None，即当前指令所在的消息平台
        """
        await command_manager.bancount(event, count, times, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("check")
    async def sf_check(self, event: AstrMessageEvent, plat_name: str | None = None):
        """查看近期用户发送的违规消息内容
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            plat_name(str|None):需要查看的消息平台，默认为None，即插件配置的所有消息平台
        """
        await command_manager.check(event, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("checku")
    async def sf_checku(
        self, event: AstrMessageEvent, user_id: str, plat_name: str | None = None
    ):
        """查看特定用户的所有违规消息
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            user_id(str):用户ID
            plat_name(str|None):查看封禁用户的消息平台，默认为None，即当前指令所在的消息平台
        """
        await command_manager.checku(event, user_id, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("checkban")
    async def sf_checkban(self, event: AstrMessageEvent, plat_name: str | None = None):
        """查看目前正在封禁的用户
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            plat_name(str|None):查看封禁用户的消息平台，默认为None，即插件配置的所有消息平台
        """
        await command_manager.checkban(event, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("clear")
    async def sf_clear(
        self, event: AstrMessageEvent, user_id: str, plat_name: str | None = None
    ):
        """手动清理特定用户的违规记录（默认清理找到的第一个）
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            user_id(str):需要清空记录的用户id
            plat_name(str|None):用户所在的消息平台，默认为None，即当前指令所在的消息平台
            **注意：在id不存在冲突时，无论是否填写plat_name，本插件都可以正确找到用户，如果存在id冲突，不指定消息平台的情况下可能存在条件竞争的bug，请在这种情况下填写消息平台**
        """
        await command_manager.clear(event, user_id, plat_name)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("notify")
    async def sf_notify(self, event: AstrMessageEvent, action: str = "check"):
        """查看或清空待通知的违规消息
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            action(str): 操作类型，"check"查看待通知消息，"clear"清空待通知消息
        """
        await command_manager.notify(event, action)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("checkw")
    async def sf_checkw(self, event: AstrMessageEvent, user: str | None = None):
        """查看所有白名单用户或者检查某位用户是否在白名单内，如果同一用户id在同一个白名单内多次则警告管理员检查配置
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            user(str|None):查询用户的id，无则为查看白名单所有内容
        """
        await command_manager.checkw(event, user)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sf.command("debug")
    async def sf_debug(self, event: AstrMessageEvent, id: str):
        """查看违规消息的原始返回体
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            id(str):违规消息的id
        """
        await command_manager.debug(event, id)

    # 违规消息主动通知相关模块
    def _format_violation_notify(self, violation_info: dict) -> str:
        """将违规信息字典组装为完整的通知文案（与旧版本发送格式保持一致）

        Args:
            violation_info: 违规信息字典，包含字段：
                timestamp(float):违规消息时间戳
                platform(str):违规消息所在平台
                user_id(str):发送违规消息的用户id
                message(str):违规消息内容
                counts(int):该用户累计违规次数
                context_str(str):违规消息的上下文文本
                id(str):该违规消息的唯一辨识符

        Returns:
            str: 组装完成的完整通知消息
        """
        time_str = datetime.datetime.fromtimestamp(
            violation_info.get("timestamp", time.time())
        ).strftime("%Y-%m-%d %H:%M:%S")
        # 限制消息长度，避免过长
        msg_content = violation_info.get("message", "")
        if len(msg_content) > 200:
            msg_content = msg_content[:200] + "..."
        context_str = violation_info.get("context_str", "")
        if len(context_str) > 200:
            context_str = context_str[:200] + "..."
        notify_msg = "【违规消息通知】\n"
        notify_msg += "━━━━━━━━━━━━━━━━\n"
        notify_msg += f"⏰ 时间：{time_str}\n"
        notify_msg += f"📱 平台：{violation_info.get('platform', '')}\n"
        notify_msg += f"👤 用户：{violation_info.get('user_id', '')}\n"
        notify_msg += f"💬 消息：{msg_content}\n"
        notify_msg += f"📊 总计次数：{violation_info.get('counts', 0)}\n"
        if self.config["filter_config"]["filter_roles"]:
            notify_msg += f"📫上下文：{context_str}\n"
        notify_msg += f"🔑 消息ID：{violation_info.get('id', '')}\n"
        notify_msg += "━━━━━━━━━━━━━━━━\n"
        notify_msg += (
            f"💡 查看原始返回体请使用指令 /sf debug {violation_info.get('id', '')}\n 查看详情请使用命令 /sf checku {violation_info.get('user_id', '')}"
            f" {violation_info.get('platform', '')}"
        )
        return notify_msg

    # 辅助函数，包括封禁用户的具体方法，检查输入参数，解封用户，拼接违规字符串
    async def ban_user(
        self, user_id: str, platform: str, times: pendulum.Duration
    ) -> tuple:
        """封禁某位用户一段时间。
        Args:
            user_id(str):封禁的用户id
            platform(str):封禁用户所在的消息平台
            times(pemdulum.Duration):封禁用户时间
        Returns:
            tuple:(status:str,detail:str)
            status:是否封禁成功，成功为'Success',否则为'Fail'
            detail:详细消息，如果status为'Success'返回格式化的解封时间，为'Fail'则返回失败原因(用户正在封禁中)
        """
        if user_id in self.ban_list["banners"][platform]:
            if self.ban_list["banners"][platform][user_id] <= time.time():
                self.ban_list["banners"][platform].pop(user_id)
            else:
                time_str = helper.format_chinese_datetime(
                    datetime.datetime.fromtimestamp(
                        self.ban_list["banners"][platform][user_id]
                    )
                )
                return (
                    "Fail",
                    f"用户正在封禁中，预计解封时间{time_str}，请尝试解封后再试",
                )
        future = pendulum.now() + times
        self.ban_list["banners"][platform][user_id] = future.timestamp()
        return "Success", helper.format_chinese_datetime(future)

    def check_user(
        self,
        plat_name: list,
        times: str | None = None,
    ) -> MessageChain | None:
        """验证指令合法性
        Args:
            plat_name(list):指令涉及的所有消息平台的列表
            times(str|None):如果指令涉及时间，则传入ISO8601字符串，否则传入None
        Returns:
            MessageChain|None
            如果鉴权失败，则返回可以直接发送的消息链；鉴权成功返回None
        """
        for plat in plat_name:
            if plat not in self.ban_list["available_platforms"]:
                chain = MessageChain().message(f"消息平台{plat}不存在，请核实后重试")
                return chain
        if times is not None:
            try:
                ban_time = pendulum.parse(times)
                if not isinstance(ban_time, pendulum.Duration):
                    chain = MessageChain().message(
                        "这不是一个符合ISO8601规范的持续时间，请核实后再试。"
                    )
                    return chain
            except pendulum.parsing.exceptions.ParserError:
                chain = MessageChain().message(
                    "这不是一个符合ISO8601规范的持续时间，请核实后再试。"
                )
                return chain
        return None

    async def unban_all(self):
        """解封到达封禁期限的用户，并且更新违规消息和raw内容的状态
        Returns:
            bool:核心数据是否被更改
        """
        flag = False
        for key_p, item_plat in list(self.ban_list["banners"].items()):
            for key, item in list(item_plat.items()):
                if item <= time.time():
                    self.ban_list["banners"][key_p].pop(key)
                    self.ban_list["prohibits"][key_p].pop(key, None)
                    flag = True
        for key_p, item_plat in self.ban_list["prohibits"].items():
            for user, item in item_plat.items():
                for words in item:
                    if (
                        words["show"]
                        and pendulum.now().timestamp() - words["time"]
                        >= self.config["command_config"]["check_disshow_time"]
                        * SECONDS_PER_DAY
                    ):
                        words["show"] = False
                        flag = True
                    if (
                        words["raw"]
                        and pendulum.now().timestamp() - words["time"]
                        >= self.config["filter_config"]["debug_expire_day"]
                        * SECONDS_PER_DAY
                    ):
                        words["raw"] = ""
                        flag = True
        return flag

    async def refresh_all_times(self):
        """当配置文件改动时，将原本不显示的用户判断修改状态，相反逻辑在unban_all()中实现，这里不重复实现
        Returns:
            flag(bool):是否有数据改动
        """
        flag = False
        for key_p, item_plat in self.ban_list["prohibits"].items():
            for user, item in item_plat.items():
                for words in item:
                    if (
                        not words["show"]
                        and pendulum.now().timestamp() - words["time"]
                        <= self.config["command_config"]["check_disshow_time"]
                        * SECONDS_PER_DAY
                    ):
                        words["show"] = True
                        flag = True
        return flag

    def create_speak_msg(self, getin: str) -> str:
        """创建违规消息的字符串
        Args:
            getin(str):llm或者fallback的回复消息
        Returns:
            str:增加前后缀后的完整回复消息
        """
        return (
            self.config["speak_config"]["speak_start"]
            + getin
            + self.config["speak_config"]["speak_end"]
        )

    # 插件销毁释放资源
    async def terminate(self):
        """插件销毁时的清理钩子，停止通知后台任务并落盘待发送通知"""
        if self._notify_manager is not None:
            await self._notify_manager.stop()
        await file_manager.write_file(self.ban_list, force=True)

    # 主钩子入口，检查用户输入
    @filter.on_llm_request()
    async def check_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """这是一个检查用户输入的函数
        Args:
            event(AstrMessageEvent):AstrBot消息事件
            req(ProviderRequest):AstrBot事件的llm请求详细信息
        """
        sender_id = event.get_sender_id()
        msg_str = event.get_message_str()
        sender_plat = event.platform_meta.name

        # 将所有 ban_list 访问都置于锁保护内，避免竞态条件
        async with self._sf_lock:
            if sender_plat not in self.ban_list["available_platforms"]:
                return
            if (
                event.get_group_id()
                and not self.config["filter_config"]["filter_group"]
            ):
                return

            # 定期全量清理过期封禁（避免字典无限膨胀）
            now = time.time()
            if now - self._last_unban_ts >= self._unban_interval:
                if await self.unban_all():
                    await file_manager.write_file(self.ban_list)
                self._last_unban_ts = now

            # 检查封禁状态
            ban_chain: MessageChain | None = None
            if sender_id in self.ban_list["banners"].get(sender_plat, {}):
                if time.time() >= self.ban_list["banners"][sender_plat][sender_id]:
                    # 封禁已到期，自动解封并清除违规记录
                    self.ban_list["banners"][sender_plat].pop(sender_id)
                    self.ban_list["prohibits"][sender_plat].pop(sender_id, None)
                    await file_manager.write_file(self.ban_list)
                else:
                    ban_ts = self.ban_list["banners"][sender_plat][sender_id]
                    except_time = datetime.datetime.fromtimestamp(ban_ts)
                    ban_chain = MessageChain().message(
                        f"你在被封禁中，具体情况请联系管理员。预计解封时间:{helper.format_chinese_datetime(except_time)}"
                    )
                    event.stop_event()

            # 检查白名单（与封禁检查同在锁内，避免锁外读取竞态）
            in_white_list = sender_id in self.ban_list["white_list"].get(
                sender_plat, []
            )

        if ban_chain is not None:
            await event.send(ban_chain)
            return

        # 处理白名单逻辑
        if in_white_list:
            logger.info(f"用户{sender_id}在白名单内，跳过插件处理逻辑")
            return

        has_current_media = bool(req.image_urls or req.audio_urls)
        if (
            not self.config["filter_config"]["skip_empty_mode"]
            and not msg_str.strip()
            and not has_current_media
        ):
            logger.debug(f"用户{sender_id}的消息为空，跳过审核阶段")
            return

        if helper.is_skip(self.skip_config, msg_str):
            logger.debug(f"用户消息{msg_str}命中跳过规则，跳过审核阶段")
            return

        system_prompt = (
            await self.context.persona_manager.get_persona(
                self.config["filter_config"]["filter_prompt"]
            )
        ).system_prompt
        logger.debug(f"原始请求体：{req.contexts}")
        parser = ContextParser(
            copy.deepcopy(req.contexts),
            self.skip_config,
            self.context.get_config(event.unified_msg_origin),
            event,
            self.context,
            self.config,
        )
        filter_roles = self.config["filter_config"]["filter_roles"]
        context_seg = parser.parse_context(filter_roles) if filter_roles != 0 else []
        logger.debug(f"解析结果：\n{context_seg}")
        current_seg = parser.parse_current(msg_str, req.image_urls, req.audio_urls)
        logger.debug(f"本轮输入解析结果：\n{current_seg}")
        context_str = "".join(
            part.text
            if isinstance(part, TextPart)
            else "[图片]"
            if isinstance(part, ImageURLPart)
            else "[语音]"
            if isinstance(part, AudioURLPart)
            else ""
            for part in context_seg
        ).strip()
        if filter_roles != 0:
            filter_content = UserMessageSegment(
                content=[
                    TextPart(text="用户之前的输入内容：\n"),
                    *context_seg,
                    TextPart(text="\n最近一轮用户输入：\n"),
                    *current_seg,
                ]
            )
        else:
            filter_content = UserMessageSegment(
                content=[TextPart(text="最近一轮用户输入：\n"), *current_seg]
            )
        msg = [
            SystemMessageSegment(content=[TextPart(text=system_prompt)]),
            filter_content,
        ]
        # logger.warning(f"获取personl类：{system_prompt}")
        try:
            filter_res = await self.context.llm_generate(
                chat_provider_id=self.config["filter_config"]["filter_provider"],
                contexts=msg,
            )
            if self.config["filter_config"]["filter_mode"]:
                if (
                    self.config["filter_config"]["filter_allow"]
                    in filter_res.completion_text
                ):
                    return
            else:
                if (
                    self.config["filter_config"]["filter_block"]
                    not in filter_res.completion_text
                ):
                    return
            filter_reasoning_res = str(filter_res.raw_completion) or ""
        except Exception:
            error_msg = traceback.format_exc()
            logger.error(error_msg)
            if self.config["filter_config"]["filter_failclose"]:
                logger.warning("开启fail-close模式，自动阻断审核错误消息传播")
                event.stop_event()
            return

        event.stop_event()
        # 这里就是stage1没通过的消息，换人格了
        # chain = MessageChain().message(f"审核模型拒绝！")
        pro_id = "abpsfpt-" + secrets.token_hex(nbytes=10)
        async with self._sf_lock:
            if (
                sender_plat in self.ban_list["available_platforms"]
                and self.ban_list["prohibits"][sender_plat].get(sender_id, None) is None
            ):
                self.ban_list["prohibits"][sender_plat][sender_id] = []
            self.ban_list["prohibits"][sender_plat][sender_id].append(
                {
                    "id": pro_id,
                    "word": msg_str,
                    "time": pendulum.now().timestamp(),
                    "show": True,
                    "raw": filter_reasoning_res,
                }
            )

            await file_manager.write_file(self.ban_list)

        # 立即发送违规通知给管理员（发送失败由notify_manager自动重试）
        if (
            self.config.get("notify_config", {}).get("enable_notify", False)
            and self._notify_manager is not None
        ):
            notification_item = {
                "timestamp": time.time(),
                "platform": sender_plat,
                "user_id": sender_id,
                "message": msg_str,
                "counts": len(self.ban_list["prohibits"][sender_plat][sender_id]),
                "context_str": context_str,
                "id": pro_id,
            }

            logger.info(f"[违规通知] 检测到违规消息：用户 {sender_id}@{sender_plat}")
            await self._notify_manager.add_notify(
                self._format_violation_notify(notification_item)
            )

        if self.config["speak_config"]["enable_speak"]:
            speak_prompt_str = (
                await self.context.persona_manager.get_persona(
                    self.config["speak_config"]["speak_prompt"]
                )
            ).system_prompt
            speak_seg = parser.parse_current(
                msg_str,
                req.image_urls,
                req.audio_urls,
                provider_id=self.config["speak_config"]["speak_provider"],
            )
            if not speak_seg:
                speak_seg = [TextPart(text=msg_str)]
            msg = [
                SystemMessageSegment(content=[TextPart(text=speak_prompt_str)]),
                UserMessageSegment(content=speak_seg),
            ]
            try:
                speak_res = await self.context.llm_generate(
                    chat_provider_id=self.config["speak_config"]["speak_provider"],
                    contexts=msg,
                )
                speak_str = speak_res.completion_text
            except Exception:
                error_msg = traceback.format_exc()
                logger.error(error_msg)
                speak_str = self.config["speak_config"]["speak_fallback"]
            res_str = self.create_speak_msg(speak_str)
        else:
            logger.info("当前不使用第二个llm生成回复，使用默认回复")
            res_str = self.create_speak_msg(
                self.config["speak_config"]["speak_fallback"]
            )
        chain = MessageChain().message(res_str)
        await event.send(chain)

    # Web API handlers for violations page
    async def api_get_violations(self):
        """Get all violations grouped by platform and user.

        Returns:
            JSON response with violations list.
        """
        return await api_manager.get_violations()

    async def api_ban_users(self):
        """Ban selected users for a specified duration.

        Request body:
            {
                "users": [{"platform": str, "user_id": str}],
                "duration": {"years": int, "months": int, "days": int, "hours": int}
            }

        Returns:
            JSON response with ban results.
        """

        payload = await request.json(default={})
        return await api_manager.ban_users(
            payload.get("users", []), payload.get("duration", {})
        )

    async def api_clear_violations(self):
        """Clear violations for specified users.

        Request body:
            {
                "users": [{"platform": str, "user_id": str}]
            }

        Returns:
            JSON response with clear results.
        """

        payload = await request.json(default={})
        return await api_manager.clear_violations(payload.get("users", []))

    async def api_unban_users(self):
        """Unban specified users.

        Request body:
            {
                "users": [{"platform": str, "user_id": str}]
            }

        Returns:
            JSON response with unban results.
        """

        payload = await request.json(default={})
        return await api_manager.unban_users(payload.get("users", []))
