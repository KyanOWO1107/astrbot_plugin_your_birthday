"""AstrBot plugin entry point for astrbot_plugin_your_birthday."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .core.config import PluginConfig
from .core.onebot_sync import OneBotBirthdaySyncer
from .core.rules import (
    days_until_next_birthday,
    extract_effective_birthday,
    format_birthday_text,
    get_zodiac_sign,
)
from .core.scheduler import BirthdayScheduler
from .core.storage import BirthdayStorage
from .core.web_api import BirthdayWebAPI
from .core.wisher import BirthdayWisher


class YourBirthdayPlugin(Star):
    """OneBot birthday collector, smart wish scheduler, and AstrBot WebUI calendar."""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.raw_config = config
        self.plugin_config = PluginConfig(config)

        data_dir: Path = StarTools.get_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        self.storage = BirthdayStorage(data_dir / "birthday.db")

        self.syncer = OneBotBirthdaySyncer(
            context=context,
            config=self.plugin_config,
            storage=self.storage,
            logger=logger,
        )
        self.wisher = BirthdayWisher(
            context=context,
            config=self.plugin_config,
            storage=self.storage,
            logger=logger,
        )
        self.scheduler = BirthdayScheduler(
            config=self.plugin_config,
            storage=self.storage,
            syncer=self.syncer,
            wisher=self.wisher,
            logger=logger,
        )
        self.web_api = BirthdayWebAPI(
            context=context,
            config=self.plugin_config,
            storage=self.storage,
            syncer=self.syncer,
            logger=logger,
        )
        self.web_api.register_routes()

    async def initialize(self) -> None:
        self.scheduler.start()
        logger.info(
            f"[your_birthday] 插件已就绪（自动祝福={'开启' if self.plugin_config.enable_auto_wish else '关闭'}，"
            f"每日时间={self.plugin_config.wish_time} {self.plugin_config.timezone_name}）"
        )

    async def terminate(self) -> None:
        await self.scheduler.stop()
        self.storage.close()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_any_message(self, event: AstrMessageEvent):
        """Passively record user activity timestamps for OneBot (aiocqhttp) sessions."""
        try:
            if event.get_platform_name() != "aiocqhttp":
                return
            uid = str(event.get_sender_id() or "").strip()
            if not uid:
                return
            pid = str(event.get_platform_id() or "aiocqhttp").strip()
            gid = str(event.get_group_id() or "").strip()
            nickname = str(event.get_sender_name() or "").strip()
            card = ""
            raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if isinstance(raw_msg, dict):
                sender = raw_msg.get("sender")
                if isinstance(sender, dict):
                    card = str(sender.get("card") or "").strip()
                    if not nickname:
                        nickname = str(sender.get("nickname") or "").strip()
            self.storage.record_activity(
                platform_id=pid,
                user_id=uid,
                group_id=gid,
                nickname=nickname,
                card=card,
            )
        except Exception as exc:
            logger.debug(f"[your_birthday] 记录活跃度时忽略异常: {exc}")

    @filter.command_group("birthday")
    def birthday_group(self):
        """生日祝福与日历指令组。"""

    @birthday_group.command("today")
    async def cmd_today(self, event: AstrMessageEvent):
        """查看今天过生日的群友或好友。"""
        dt = datetime.now(self.plugin_config.tzinfo)
        today = dt.date()
        gid = str(event.get_group_id() or "").strip()
        leap_policy = self.plugin_config.leap_day_policy

        rows = self.storage.list_group_members(gid) if gid else self.storage.list_friends()
        hits: list[str] = []
        seen: set[str] = set()
        for row in rows:
            uid = str(row["user_id"])
            if uid in seen:
                continue
            bday = extract_effective_birthday(row)
            if bday is None:
                continue
            if days_until_next_birthday(bday.month, bday.day, today, leap_policy) == 0:
                seen.add(uid)
                name = str(row.get("card") or row.get("remark") or row.get("nickname") or row.get("user_nickname") or uid)
                zodiac = get_zodiac_sign(bday.month, bday.day)
                hits.append(f"🎂 {name}（{format_birthday_text(bday.month, bday.day, bday.year)} · {zodiac}）")

        if not hits:
            scope = "本群" if gid else "已同步好友中"
            yield event.plain_result(f"今天（{today.isoformat()}）{scope}暂无寿星记录。可在 AstrBot WebUI「生日日历」中查看或同步资料。")
            return
        yield event.plain_result(f"今日寿星（{today.isoformat()}）：\n" + "\n".join(hits))

    @birthday_group.command("upcoming")
    async def cmd_upcoming(self, event: AstrMessageEvent, days: int = 14):
        """查看未来 N 天内即将过生日的人（默认 14 天）。"""
        days = max(1, min(int(days or 14), 365))
        dt = datetime.now(self.plugin_config.tzinfo)
        today = dt.date()
        gid = str(event.get_group_id() or "").strip()
        leap_policy = self.plugin_config.leap_day_policy

        rows = self.storage.list_group_members(gid) if gid else self.storage.list_friends()
        items: list[tuple[int, str]] = []
        seen: set[str] = set()
        for row in rows:
            uid = str(row["user_id"])
            if uid in seen:
                continue
            bday = extract_effective_birthday(row)
            if bday is None:
                continue
            d = days_until_next_birthday(bday.month, bday.day, today, leap_policy)
            if d is not None and 0 <= d <= days:
                seen.add(uid)
                name = str(row.get("card") or row.get("remark") or row.get("nickname") or row.get("user_nickname") or uid)
                tag = "今天！" if d == 0 else f"{d}天后"
                items.append((d, f"• {tag}｜{name}（{bday.month}月{bday.day}日）"))

        items.sort(key=lambda pair: (pair[0], pair[1]))
        if not items:
            yield event.plain_result(f"未来 {days} 天内暂无已记录的生日。")
            return
        lines = [line for _, line in items[:25]]
        yield event.plain_result(f"未来 {days} 天生日倒计时：\n" + "\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @birthday_group.command("sync")
    async def cmd_sync(self, event: AstrMessageEvent, mode: str = ""):
        """管理员手动触发 OneBot 生日资料同步，传入 force 可强制无视缓存。"""
        force = mode.strip().lower() == "force"
        if self.syncer.state.running:
            yield event.plain_result(f"同步正在进行中：{self.syncer.state.message}")
            return
        asyncio.create_task(self.syncer.sync_all(force=force), name="your_birthday_cmd_sync")
        yield event.plain_result(
            f"已开始{'强制' if force else '增量'}同步 OneBot 生日资料，可在 AstrBot WebUI「生日日历」查看实时进度。"
        )
