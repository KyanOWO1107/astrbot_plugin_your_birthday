"""AstrBot plugin entry point for astrbot_plugin_your_birthday."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .core.config import PluginConfig
from .core.onebot_sync import OneBotBirthdaySyncer, discover_onebot_platforms
from .core.rules import (
    days_until_next_birthday,
    extract_effective_birthday,
    format_birthday_text,
    get_zodiac_sign,
    is_within_trigger_window,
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
            wisher=self.wisher,
            scheduler=self.scheduler,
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
                card = str(row.get("card") or "").strip()
                nick = str(row.get("remark") or row.get("nickname") or row.get("user_nickname") or "").strip()
                if gid and card and nick and card != nick:
                    name = f"{card}（QQ:{nick}）"
                else:
                    name = card or nick or uid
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
                card = str(row.get("card") or "").strip()
                nick = str(row.get("remark") or row.get("nickname") or row.get("user_nickname") or "").strip()
                if gid and card and nick and card != nick:
                    name = f"{card}（QQ:{nick}）"
                else:
                    name = card or nick or uid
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
            f"已开始{'强制' if force else '增量'}同步 OneBot 生日资料，可在 AstrBot WebUI「你的生日」查看实时进度。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @birthday_group.command("trigger")
    async def cmd_trigger(self, event: AstrMessageEvent, mode: str = ""):
        """管理员手动触发今日生日祝福：支持 /birthday trigger [preview|force]。"""
        flag = str(mode or "").strip().lower()
        dry_run = flag in {"preview", "dry", "test"}
        force = flag in {"force", "resend"}

        summary = await self.wisher.run_daily_wishes(
            dry_run=dry_run,
            force=force,
            trigger_source="manual",
        )
        items = summary.get("items") or []
        skipped = summary.get("skipped") or []
        errors = summary.get("errors") or []

        if not items and not errors:
            hint = "（如今天已发送过，可附加 force 强制重发）" if not force else ""
            lines = [f"今日（{summary['wish_date']}）暂无待发送的符合条件寿星{hint}。"]
            if skipped:
                lines.append(f"今日已识别但被规则跳过 {len(skipped)} 条：")
                for s in skipped[:10]:
                    ch = f"群 {s['target_name']}" if s["channel_type"] == "group" else "私聊"
                    lines.append(f"• {s['display_name']}（{ch}）：{s['reason_text']}")
                if len(skipped) > 10:
                    lines.append(f"... 其余 {len(skipped) - 10} 条已省略")
            yield event.plain_result("\n".join(lines))
            return

        action_label = "【预览模式·未实际发送】" if dry_run else "【手动触发完成】"
        lines = [
            f"{action_label} {summary['wish_date']}：群聊 {summary['sent_groups']} 条、私聊 {summary['sent_privates']} 条（共 {summary['sent_users']} 人次）"
        ]
        for item in items[:10]:
            ch = f"群 {item['target_name']}" if item["channel_type"] == "group" else f"私聊 {item['target_name']}"
            names = "、".join(item.get("names") or [])
            preview_txt = str(item.get("message") or "").replace("\n", " ")
            if len(preview_txt) > 90:
                preview_txt = preview_txt[:90] + "…"
            lines.append(f"• [{item['mode']}] {ch}（{names}）：{preview_txt}")
        if len(items) > 10:
            lines.append(f"... 其余 {len(items) - 10} 条已省略")
        if skipped:
            lines.append(f"跳过 {len(skipped)} 条今日寿星：")
            for s in skipped[:6]:
                ch = f"群 {s['target_name']}" if s["channel_type"] == "group" else "私聊"
                lines.append(f"  - {s['display_name']}（{ch}）：{s['reason_text']}")
        if errors:
            lines.append("异常：" + "；".join(errors[:5]))
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @birthday_group.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        """管理员诊断调度器心跳、平台实例、今日拦截原因与最近发送记录。"""
        dt = datetime.now(self.plugin_config.tzinfo)
        now_ts = int(dt.timestamp())
        sched = self.scheduler.get_status()
        platforms = discover_onebot_platforms(self.context, self.plugin_config.platform_id)
        pids = [pid for pid, _ in platforms]

        in_win = is_within_trigger_window(dt, self.plugin_config)
        group_batches, private_targets, skipped = self.wisher.collect_today_targets(
            today=dt.date(),
            now_ts=now_ts,
            active_platform_ids=set(pids) if pids else None,
            force=False,
        )

        def _fmt_ts(ts: int | None) -> str:
            if not ts:
                return "暂无"
            return datetime.fromtimestamp(int(ts), tz=self.plugin_config.tzinfo).strftime("%Y-%m-%d %H:%M:%S")

        lines = [
            f"【生日插件运行诊断】({dt.strftime('%Y-%m-%d %H:%M:%S')} {self.plugin_config.timezone_name})",
            f"• 调度器：{'运行中' if sched['running'] else '未运行'}｜最近心跳：{_fmt_ts(sched.get('last_tick_at'))}",
            f"• 自动祝福：{'开启' if self.plugin_config.enable_auto_wish else '关闭'}｜时间：{self.plugin_config.wish_time}（窗口 {self.plugin_config.trigger_window_minutes} 分钟，当前{'在窗口内' if in_win else '未到/已过窗口'}）",
            f"• 失败提醒：{'开启' if self.plugin_config.notify_admin_on_failure else '关闭'}｜通知管理员：{', '.join(self.wisher.resolve_admin_qq_targets()) or '无'}",
            f"• 在线 OneBot 实例：{', '.join(pids) if pids else '无'}",
            f"• 今日实时匹配：群聊待发 {len(group_batches)} 条、私聊待发 {len(private_targets)} 条、跳过 {len(skipped)} 条",
        ]
        if skipped:
            for s in skipped[:6]:
                ch = f"群 {s['target_name']}" if s["channel_type"] == "group" else "私聊"
                lines.append(f"  - 跳过 {s['display_name']}（{ch}）：{s['reason_text']}")

        last_run = sched.get("last_run")
        if isinstance(last_run, dict):
            lines.append(
                f"• 最近定时执行：{_fmt_ts(last_run.get('at'))}（目标日 {last_run.get('wish_date')}，"
                f"发送 {last_run.get('sent_users', 0)} 人次，跳过 {last_run.get('skipped_count', 0)} 条）"
            )
            if last_run.get("errors"):
                lines.append("  - 最近异常：" + "；".join(last_run["errors"][:3]))
        else:
            lines.append("• 最近定时执行：尚未触发过定时窗口")

        logs = self.storage.list_recent_wish_logs(limit=5)
        if logs:
            lines.append("• 最近祝福记录：")
            for log in logs:
                preview = str(log.get("message_preview") or "").replace("\n", " ").strip()
                if len(preview) > 36:
                    preview = preview[:36] + "…"
                preview_part = f"｜{preview}" if preview else ""
                lines.append(
                    f"  - {log['wish_date']} [{log['channel_type']}:{log['target_id']}] "
                    f"QQ {log['user_id']} ({log['mode']}/{log['status']}){preview_part}"
                )
        else:
            lines.append("• 最近祝福记录：暂无")

        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @birthday_group.command("wish")
    async def cmd_wish(
        self,
        event: AstrMessageEvent,
        user_id: str = "",
        arg2: str = "",
        arg3: str = "",
    ):
        """管理员向指定 QQ 号手动发送或预览生日祝福：/birthday wish <QQ号> [group|private|群号] [preview]。"""
        uid = str(user_id or "").strip()
        if not uid:
            yield event.plain_result("用法：/birthday wish <QQ号> [group|private|群号] [preview]")
            return

        tokens = [str(x or "").strip().lower() for x in (arg2, arg3) if str(x or "").strip()]
        dry_run = any(t in {"preview", "dry", "test"} for t in tokens)
        channel = "auto"
        group_id = ""

        for t in tokens:
            if t in {"preview", "dry", "test"}:
                continue
            if t in {"private", "friend", "pm"}:
                channel = "private"
            elif t == "group":
                channel = "group"
                group_id = str(event.get_group_id() or "").strip()
            elif t.isdigit():
                channel = "group"
                group_id = t

        if channel == "auto":
            current_gid = str(event.get_group_id() or "").strip()
            if current_gid:
                channel = "group"
                group_id = current_gid

        res = await self.wisher.send_manual_wish_to_user(
            uid,
            channel=channel,
            group_id=group_id,
            dry_run=dry_run,
        )
        if not res.get("ok"):
            yield event.plain_result(f"手动祝福失败：{res.get('error', '未知错误')}")
            return

        ch_desc = f"群 {res['target_name']}({res['target_id']})" if res["channel_type"] == "group" else f"私聊 {res['display_name']}({uid})"
        prefix = "【祝福预览·未发送】" if dry_run else "【已手动发送祝福】"
        yield event.plain_result(f"{prefix} 目标：{ch_desc}（{res['mode']}）\n{res['message']}")
