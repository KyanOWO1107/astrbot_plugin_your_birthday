"""Birthday wish generation (fixed templates & AstrBot LLM) and OneBot delivery."""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from .config import PluginConfig, normalize_id_list
from .onebot_sync import call_onebot_action, discover_onebot_platforms
from .rules import (
    check_activity_pass,
    compute_friend_last_active,
    compute_group_member_last_active,
    compute_turning_age,
    extract_effective_birthday,
    format_birthday_text,
    get_zodiac_sign,
    is_birthday_on_date,
    is_group_allowed,
    is_private_allowed,
    is_system_qq_account,
    is_user_globally_blocked,
    is_virtual_friend_account,
)
from .storage import BirthdayStorage


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass
class BirthdayTarget:
    platform_id: str
    user_id: str
    display_name: str
    nickname: str
    card: str
    group_id: str
    group_name: str
    birth_year: int
    birth_month: int
    birth_day: int
    turning_age: int | None
    zodiac: str
    last_active_ts: int
    activity_reason: str


def build_single_context(target: BirthdayTarget, *, is_group: bool) -> dict[str, Any]:
    age_str = str(target.turning_age) if target.turning_age else ""
    age_hint = f"{target.turning_age}岁啦！" if target.turning_age else ""
    zodiac_hint = f"，{target.zodiac}" if target.zodiac else ""
    scene_desc = f"QQ群「{target.group_name or target.group_id}」的群聊祝福" if is_group else "QQ好友私聊祝福"
    return {
        "display_name": target.display_name,
        "nickname": target.nickname or target.display_name,
        "card": target.card or target.display_name,
        "user_id": target.user_id,
        "age": age_str,
        "age_hint": age_hint,
        "zodiac": target.zodiac,
        "zodiac_hint": zodiac_hint,
        "birthday_text": format_birthday_text(target.birth_month, target.birth_day, target.birth_year),
        "group_name": target.group_name or target.group_id,
        "scene_desc": scene_desc,
    }


def build_group_multi_context(targets: list[BirthdayTarget]) -> dict[str, Any]:
    group_name = targets[0].group_name or targets[0].group_id if targets else ""
    names = [t.display_name for t in targets]
    if len(names) <= 2:
        names_list = "、".join(names)
    else:
        names_list = "、".join(names[:-1]) + f" 和 {names[-1]}"
    details: list[str] = []
    for t in targets:
        extra: list[str] = []
        if t.turning_age:
            extra.append(f"{t.turning_age}岁")
        if t.zodiac:
            extra.append(t.zodiac)
        suffix = f"（{'，'.join(extra)}）" if extra else ""
        details.append(f"{t.display_name}{suffix}")
    return {
        "group_name": group_name,
        "count": len(targets),
        "names_list": names_list,
        "members_summary": "；".join(details),
    }


def build_onebot_text_message(text: str, *, at_user_id: str = "") -> list[dict[str, Any]]:
    """Build standard OneBot v11 message segment array matching AstrBot's AiocqhttpMessageEvent."""
    if at_user_id:
        return [
            {"type": "at", "data": {"qq": str(at_user_id)}},
            {"type": "text", "data": {"text": " " + text}},
        ]
    return [{"type": "text", "data": {"text": text}}]


def _format_inactive_reason(last_active_ts: int, now_ts: int, active_days: int) -> str:
    if last_active_ts <= 0:
        return f"近期未活跃（暂无发言/互动记录，阈值 {active_days} 天）"
    days_ago = max(0, (now_ts - last_active_ts) // 86400)
    return f"近期未活跃（上次活跃约 {days_ago} 天前，阈值 {active_days} 天）"


class BirthdayWisher:
    """Selects eligible birthday targets, generates messages, and sends via OneBot."""

    def __init__(
        self,
        context: Any,
        config: PluginConfig,
        storage: BirthdayStorage,
        logger: Any,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ):
        self.context = context
        self.config = config
        self.storage = storage
        self.logger = logger
        self._sleep = sleep_fn
        self._rng = rng or random.Random()

    def render_fixed_single(self, target: BirthdayTarget, *, is_group: bool) -> str:
        tpl = self._rng.choice(self.config.fixed_templates_single)
        ctx = build_single_context(target, is_group=is_group)
        return tpl.format_map(_SafeFormatDict(ctx)).strip()

    def render_fixed_group_multi(self, targets: list[BirthdayTarget]) -> str:
        tpl = self._rng.choice(self.config.fixed_templates_group_multi)
        ctx = build_group_multi_context(targets)
        return tpl.format_map(_SafeFormatDict(ctx)).strip()

    async def _call_llm(self, user_prompt: str) -> str:
        provider_id = self.config.llm_provider_id
        system_prompt = self.config.llm_system_prompt

        # Resolve default provider if none explicitly selected
        if not provider_id and callable(getattr(self.context, "get_using_provider", None)):
            try:
                default_provider = self.context.get_using_provider()
                if default_provider is not None and callable(getattr(default_provider, "meta", None)):
                    provider_id = str(getattr(default_provider.meta(), "id", "") or "").strip()
            except Exception:
                provider_id = ""

        # Preferred AstrBot v4 modern API: context.llm_generate(...)
        llm_generate = getattr(self.context, "llm_generate", None)
        if callable(llm_generate) and provider_id:
            resp = await llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
            )
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if text:
                return text

        # Fallback: direct provider instance text_chat
        provider = None
        if provider_id and callable(getattr(self.context, "get_provider_by_id", None)):
            provider = self.context.get_provider_by_id(provider_id)
        if provider is None and callable(getattr(self.context, "get_using_provider", None)):
            provider = self.context.get_using_provider()

        if provider is not None and callable(getattr(provider, "text_chat", None)):
            resp = await provider.text_chat(prompt=user_prompt, system_prompt=system_prompt)
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if text:
                return text

        raise RuntimeError("未找到可用的 LLM Provider 或模型返回为空")

    async def generate_single_message(self, target: BirthdayTarget, *, is_group: bool) -> tuple[str, str]:
        """Return (message_text, actual_mode)."""
        if self.config.wish_mode == "llm":
            ctx = build_single_context(target, is_group=is_group)
            prompt = self.config.llm_user_prompt_single.format_map(_SafeFormatDict(ctx))
            try:
                text = await self._call_llm(prompt)
                return text, "llm"
            except Exception as exc:
                self.logger.warning(f"LLM 生成单人生日祝福失败 (user={target.user_id}): {exc}")
                if not self.config.llm_fallback_to_fixed:
                    raise
        return self.render_fixed_single(target, is_group=is_group), "fixed"

    async def generate_group_multi_message(self, targets: list[BirthdayTarget]) -> tuple[str, str]:
        """Return (merged_message_text, actual_mode) for multiple birthday users in one group."""
        if self.config.wish_mode == "llm":
            ctx = build_group_multi_context(targets)
            prompt = self.config.llm_user_prompt_group_multi.format_map(_SafeFormatDict(ctx))
            try:
                text = await self._call_llm(prompt)
                return text, "llm"
            except Exception as exc:
                self.logger.warning(f"LLM 生成群聊合并生日祝福失败 (group={targets[0].group_id}): {exc}")
                if not self.config.llm_fallback_to_fixed:
                    raise
        return self.render_fixed_group_multi(targets), "fixed"

    def collect_today_targets(
        self,
        *,
        today: date,
        now_ts: int,
        active_platform_ids: set[str] | None = None,
        force: bool = False,
    ) -> tuple[dict[tuple[str, str], list[BirthdayTarget]], list[BirthdayTarget], list[dict[str, Any]]]:
        """Collect eligible (group_batches, private_targets, skipped_diagnostics) for `today`."""
        wish_date = today.isoformat()
        leap_policy = self.config.leap_day_policy
        fallback_pid = next(iter(active_platform_ids)) if active_platform_ids and len(active_platform_ids) == 1 else ""

        # Precompute max group last_sent_time per user for friend activity calculation
        all_group_members = self.storage.list_group_members()
        user_max_group_ts: dict[str, int] = {}
        for row in all_group_members:
            uid = row["user_id"]
            ts = compute_group_member_last_active(row.get("last_sent_time", 0), row.get("local_last_active", 0))
            if ts > user_max_group_ts.get(uid, 0):
                user_max_group_ts[uid] = ts

        skipped: list[dict[str, Any]] = []
        group_batches: dict[tuple[str, str], list[BirthdayTarget]] = {}

        for row in all_group_members:
            if is_system_qq_account(str(row.get("user_id", ""))):
                continue
            bday = extract_effective_birthday(row)
            if bday is None or not is_birthday_on_date(bday.month, bday.day, today, leap_policy):
                continue

            pid = str(row["platform_id"])
            gid = str(row["group_id"])
            uid = str(row["user_id"])
            card = str(row.get("card") or "").strip()
            nickname = str(row.get("nickname") or row.get("user_nickname") or "").strip()
            display_name = card or nickname or uid
            group_name = str(row.get("group_name") or gid)

            def _skip_group(code: str, reason_text: str) -> None:
                skipped.append(
                    {
                        "channel_type": "group",
                        "target_id": gid,
                        "target_name": group_name,
                        "user_id": uid,
                        "display_name": display_name,
                        "reason": code,
                        "reason_text": reason_text,
                    }
                )

            if not self.config.enable_group_wish:
                _skip_group("group_wish_disabled", "群聊祝福开关未开启")
                continue

            effective_pid = pid
            if active_platform_ids is not None and pid not in active_platform_ids:
                if fallback_pid:
                    effective_pid = fallback_pid
                else:
                    _skip_group("platform_offline", f"平台实例 {pid} 未在线")
                    continue

            if not is_group_allowed(gid, self.config):
                _skip_group("group_not_allowed", f"群 {group_name} 不在当前群聊名单允许范围内")
                continue
            if is_user_globally_blocked(uid, self.config):
                _skip_group("user_blacklisted", "在全局用户黑名单中")
                continue

            last_active = compute_group_member_last_active(
                row.get("last_sent_time", 0), row.get("local_last_active", 0)
            )
            ok, reason = check_activity_pass(uid, last_active, now_ts, self.config)
            if not ok:
                _skip_group("inactive", _format_inactive_reason(last_active, now_ts, self.config.active_days))
                continue

            if not force and (
                self.storage.has_wished(
                    platform_id=effective_pid,
                    wish_date=wish_date,
                    channel_type="group",
                    target_id=gid,
                    user_id=uid,
                )
                or (
                    effective_pid != pid
                    and self.storage.has_wished(
                        platform_id=pid,
                        wish_date=wish_date,
                        channel_type="group",
                        target_id=gid,
                        user_id=uid,
                    )
                )
            ):
                _skip_group("already_wished", "今日已发送过群祝福")
                continue

            group_batches.setdefault((effective_pid, gid), []).append(
                BirthdayTarget(
                    platform_id=effective_pid,
                    user_id=uid,
                    display_name=display_name,
                    nickname=nickname or display_name,
                    card=card,
                    group_id=gid,
                    group_name=group_name,
                    birth_year=bday.year,
                    birth_month=bday.month,
                    birth_day=bday.day,
                    turning_age=compute_turning_age(bday.year, today),
                    zodiac=get_zodiac_sign(bday.month, bday.day),
                    last_active_ts=last_active,
                    activity_reason=reason,
                )
            )

        private_targets: list[BirthdayTarget] = []
        for row in self.storage.list_friends():
            if is_virtual_friend_account(
                str(row.get("user_id", "")),
                str(row.get("nickname") or row.get("user_nickname") or ""),
                str(row.get("remark") or ""),
            ):
                continue
            bday = extract_effective_birthday(row)
            if bday is None or not is_birthday_on_date(bday.month, bday.day, today, leap_policy):
                continue

            pid = str(row["platform_id"])
            uid = str(row["user_id"])
            remark = str(row.get("remark") or "").strip()
            nickname = str(row.get("nickname") or row.get("user_nickname") or "").strip()
            display_name = remark or nickname or uid

            def _skip_private(code: str, reason_text: str) -> None:
                skipped.append(
                    {
                        "channel_type": "private",
                        "target_id": uid,
                        "target_name": display_name,
                        "user_id": uid,
                        "display_name": display_name,
                        "reason": code,
                        "reason_text": reason_text,
                    }
                )

            if not self.config.enable_private_wish:
                _skip_private("private_wish_disabled", "私聊祝福开关未开启")
                continue

            effective_pid = pid
            if active_platform_ids is not None and pid not in active_platform_ids:
                if fallback_pid:
                    effective_pid = fallback_pid
                else:
                    _skip_private("platform_offline", f"平台实例 {pid} 未在线")
                    continue

            if not is_private_allowed(uid, self.config):
                _skip_private("private_not_allowed", "不在私聊好友允许名单中或已被拉黑")
                continue

            last_active = compute_friend_last_active(
                row.get("last_private_active", 0),
                row.get("last_any_active", 0),
                user_max_group_ts.get(uid, 0),
            )
            ok, reason = check_activity_pass(uid, last_active, now_ts, self.config)
            if not ok:
                _skip_private("inactive", _format_inactive_reason(last_active, now_ts, self.config.active_days))
                continue

            if not force and (
                self.storage.has_wished(
                    platform_id=effective_pid,
                    wish_date=wish_date,
                    channel_type="private",
                    target_id=uid,
                    user_id=uid,
                )
                or (
                    effective_pid != pid
                    and self.storage.has_wished(
                        platform_id=pid,
                        wish_date=wish_date,
                        channel_type="private",
                        target_id=uid,
                        user_id=uid,
                    )
                )
            ):
                _skip_private("already_wished", "今日已发送过私聊祝福")
                continue

            private_targets.append(
                BirthdayTarget(
                    platform_id=effective_pid,
                    user_id=uid,
                    display_name=display_name,
                    nickname=nickname or display_name,
                    card="",
                    group_id="",
                    group_name="",
                    birth_year=bday.year,
                    birth_month=bday.month,
                    birth_day=bday.day,
                    turning_age=compute_turning_age(bday.year, today),
                    zodiac=get_zodiac_sign(bday.month, bday.day),
                    last_active_ts=last_active,
                    activity_reason=reason,
                )
            )

        return group_batches, private_targets, skipped

    def resolve_admin_qq_targets(self) -> list[str]:
        """Resolve deduplicated numeric QQ IDs of admins to receive failure alerts."""
        candidates: list[str] = []
        if self.config.use_bot_admins:
            get_cfg = getattr(self.context, "get_config", None)
            if callable(get_cfg):
                try:
                    bot_cfg = get_cfg()
                    if hasattr(bot_cfg, "get"):
                        candidates.extend(normalize_id_list(bot_cfg.get("admins_id", [])))
                except Exception as exc:
                    self.logger.debug(f"[your_birthday] 读取 AstrBot 全局 admins_id 失败: {exc}")
        candidates.extend(self.config.admin_qq_list)
        seen: set[str] = set()
        result: list[str] = []
        for uid in candidates:
            if uid.isdigit() and uid not in seen:
                seen.add(uid)
                result.append(uid)
        return result

    async def notify_admins_on_failure(
        self,
        *,
        errors: list[str],
        wish_date: str,
        platform_map: dict[str, Any],
        trigger_source: str = "auto",
        exclude_private_uids: set[str] | None = None,
    ) -> list[str]:
        """Send a consolidated private failure alert to configured admins (with auto-dedup)."""
        if not self.config.notify_admin_on_failure or not errors or not platform_map:
            return []

        admins = self.resolve_admin_qq_targets()
        excluded = exclude_private_uids or set()
        admins = [uid for uid in admins if uid not in excluded]
        if not admins:
            return []

        # Deduplicate repeated alerts within the same day for the exact same error set during auto scheduler ticks
        sig = hashlib.sha1(f"{wish_date}|{'|'.join(sorted(errors))}".encode("utf-8")).hexdigest()[:16]
        if trigger_source == "auto":
            last_alert = self.storage.get_meta("last_failure_alert")
            if isinstance(last_alert, dict) and last_alert.get("wish_date") == wish_date and last_alert.get("sig") == sig:
                return []

        source_label = "定时自动祝福" if trigger_source == "auto" else "手动触发祝福"
        lines = [
            f"⚠️【生日祝福发送失败提醒】({wish_date} · {source_label})",
            f"本次共有 {len(errors)} 条发送失败：",
        ]
        for err in errors[:6]:
            lines.append(f"• {err}")
        if len(errors) > 6:
            lines.append(f"... 其余 {len(errors) - 6} 条失败请查看后台日志")
        lines.append("可在聊天中发送 /birthday status 查看详细诊断状态。")
        alert_text = "\n".join(lines)

        client = next(iter(platform_map.values()))
        notified: list[str] = []
        for admin_uid in admins:
            try:
                await call_onebot_action(
                    client,
                    "send_private_msg",
                    user_id=int(admin_uid),
                    message=build_onebot_text_message(alert_text),
                )
                notified.append(admin_uid)
            except Exception as exc:
                self.logger.warning(f"[your_birthday] 发送失败提醒给管理员 {admin_uid} 失败: {exc}")

        if notified and trigger_source == "auto":
            self.storage.set_meta(
                "last_failure_alert",
                {"wish_date": wish_date, "sig": sig, "at": int(time.time()), "admins": notified},
            )
        return notified

    async def run_daily_wishes(
        self,
        *,
        now_dt: datetime | None = None,
        activity_now_ts: int | None = None,
        dry_run: bool = False,
        force: bool = False,
        trigger_source: str = "auto",
        notify_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Find and deliver (or preview when dry_run=True) all eligible birthday wishes for today."""
        dt = now_dt or datetime.now(self.config.tzinfo)
        today = dt.date()
        now_ts = int(activity_now_ts if activity_now_ts is not None else dt.timestamp())
        wish_date = today.isoformat()

        platforms = discover_onebot_platforms(self.context, self.config.platform_id)
        platform_map = {pid: client for pid, client in platforms}
        if not platform_map and not dry_run:
            return {
                "wish_date": wish_date,
                "dry_run": dry_run,
                "force": force,
                "sent_groups": 0,
                "sent_privates": 0,
                "sent_users": 0,
                "items": [],
                "skipped": [],
                "errors": ["无在线 OneBot 平台实例"],
                "notified_admins": [],
            }

        active_ids = set(platform_map.keys()) if platform_map else None
        group_batches, private_targets, skipped = self.collect_today_targets(
            today=today,
            now_ts=now_ts,
            active_platform_ids=active_ids,
            force=force,
        )

        sent_groups = 0
        sent_privates = 0
        sent_users = 0
        items: list[dict[str, Any]] = []
        errors: list[str] = []
        failed_private_uids: set[str] = set()
        interval = self.config.send_interval_seconds
        sent_any = False

        # 1. Group wishes (multiple birthday members in one group -> 1 merged message without @)
        for (pid, gid), targets in group_batches.items():
            targets.sort(key=lambda t: t.user_id)
            try:
                if len(targets) == 1:
                    text, mode = await self.generate_single_message(targets[0], is_group=True)
                    payload_msg = build_onebot_text_message(
                        text,
                        at_user_id=targets[0].user_id if self.config.group_at_single_user else "",
                    )
                else:
                    # Multi-person birthday in the same group: always 1 merged message, never individual @
                    text, mode = await self.generate_group_multi_message(targets)
                    payload_msg = build_onebot_text_message(text)

                if not dry_run:
                    if sent_any and interval > 0:
                        await self._sleep(interval)
                    client = platform_map[pid]
                    await call_onebot_action(
                        client,
                        "send_group_msg",
                        group_id=int(gid) if gid.isdigit() else gid,
                        message=payload_msg,
                    )
                    for t in targets:
                        self.storage.record_wish(
                            platform_id=pid,
                            wish_date=wish_date,
                            channel_type="group",
                            target_id=gid,
                            user_id=t.user_id,
                            mode=mode,
                            message_preview=text,
                            status="sent",
                            now_ts=now_ts,
                        )
                sent_any = True
                sent_groups += 1
                sent_users += len(targets)
                items.append(
                    {
                        "channel_type": "group",
                        "target_id": gid,
                        "target_name": targets[0].group_name or gid,
                        "user_ids": [t.user_id for t in targets],
                        "names": [t.display_name for t in targets],
                        "mode": mode,
                        "message": text,
                    }
                )
            except Exception as exc:
                err = f"发送群 {gid} 生日祝福失败: {exc}"
                self.logger.error(err)
                errors.append(err)

        # 2. Private friend wishes
        for target in private_targets:
            try:
                text, mode = await self.generate_single_message(target, is_group=False)
                if not dry_run:
                    if sent_any and interval > 0:
                        await self._sleep(interval)
                    client = platform_map[target.platform_id]
                    await call_onebot_action(
                        client,
                        "send_private_msg",
                        user_id=int(target.user_id) if target.user_id.isdigit() else target.user_id,
                        message=build_onebot_text_message(text),
                    )
                    self.storage.record_wish(
                        platform_id=target.platform_id,
                        wish_date=wish_date,
                        channel_type="private",
                        target_id=target.user_id,
                        user_id=target.user_id,
                        mode=mode,
                        message_preview=text,
                        status="sent",
                        now_ts=now_ts,
                    )
                sent_any = True
                sent_privates += 1
                sent_users += 1
                items.append(
                    {
                        "channel_type": "private",
                        "target_id": target.user_id,
                        "target_name": target.display_name,
                        "user_ids": [target.user_id],
                        "names": [target.display_name],
                        "mode": mode,
                        "message": text,
                    }
                )
            except Exception as exc:
                err = f"发送私聊好友 {target.user_id} 生日祝福失败: {exc}"
                self.logger.error(err)
                errors.append(err)
                failed_private_uids.add(str(target.user_id))

        notified_admins: list[str] = []
        if not dry_run and notify_on_failure and errors:
            notified_admins = await self.notify_admins_on_failure(
                errors=errors,
                wish_date=wish_date,
                platform_map=platform_map,
                trigger_source=trigger_source,
                exclude_private_uids=failed_private_uids,
            )

        return {
            "wish_date": wish_date,
            "dry_run": dry_run,
            "force": force,
            "sent_groups": sent_groups,
            "sent_privates": sent_privates,
            "sent_users": sent_users,
            "items": items,
            "skipped": skipped,
            "errors": errors,
            "notified_admins": notified_admins,
        }

    async def send_manual_wish_to_user(
        self,
        user_id: str,
        *,
        channel: str = "auto",
        group_id: str = "",
        dry_run: bool = False,
        now_dt: datetime | None = None,
        notify_on_failure: bool = True,
    ) -> dict[str, Any]:
        """Manually generate and optionally deliver a birthday wish for a specific user."""
        uid = str(user_id or "").strip()
        if not uid:
            return {"ok": False, "error": "缺少目标 QQ 号 (user_id)"}

        dt = now_dt or datetime.now(self.config.tzinfo)
        today = dt.date()
        now_ts = int(dt.timestamp())
        wish_date = today.isoformat()

        platforms = discover_onebot_platforms(self.context, self.config.platform_id)
        platform_map = {pid: client for pid, client in platforms}
        if not platform_map and not dry_run:
            return {"ok": False, "error": "无在线 OneBot 平台实例"}

        user_row = self.storage.get_user(uid) or {"user_id": uid}
        friends_for_user = [f for f in self.storage.list_friends() if str(f["user_id"]) == uid]
        members_for_user = [m for m in self.storage.list_group_members() if str(m["user_id"]) == uid]

        req_channel = str(channel or "auto").strip().lower()
        req_gid = str(group_id or "").strip()

        if req_channel == "auto":
            if req_gid:
                req_channel = "group"
            elif friends_for_user:
                req_channel = "private"
            elif members_for_user:
                req_channel = "group"
                req_gid = str(members_for_user[0]["group_id"])
            else:
                req_channel = "private"

        if req_channel not in {"group", "private"}:
            return {"ok": False, "error": f"不支持的发送渠道: {req_channel}"}

        is_group = req_channel == "group"
        chosen_member = None
        chosen_friend = friends_for_user[0] if friends_for_user else None

        if is_group:
            if not req_gid:
                if members_for_user:
                    req_gid = str(members_for_user[0]["group_id"])
                else:
                    return {"ok": False, "error": "群聊手动祝福需要指定群号 (group_id)"}
            chosen_member = next((m for m in members_for_user if str(m["group_id"]) == req_gid), None)

        # Pick platform_id matching the relation or first online platform
        candidate_pid = ""
        if is_group and chosen_member:
            candidate_pid = str(chosen_member["platform_id"])
        elif not is_group and chosen_friend:
            candidate_pid = str(chosen_friend["platform_id"])

        if candidate_pid and (dry_run or candidate_pid in platform_map):
            pid = candidate_pid
        elif platform_map:
            pid = next(iter(platform_map.keys()))
        else:
            pid = candidate_pid or "aiocqhttp"

        bday = extract_effective_birthday(user_row)
        b_year = bday.year if bday else 0
        b_month = bday.month if bday else today.month
        b_day = bday.day if bday else today.day

        card = str((chosen_member or {}).get("card") or "").strip()
        remark = str((chosen_friend or {}).get("remark") or "").strip()
        nickname = str(
            (chosen_member or {}).get("nickname")
            or (chosen_friend or {}).get("nickname")
            or user_row.get("nickname")
            or ""
        ).strip()
        display_name = (card or nickname or uid) if is_group else (remark or nickname or uid)
        group_name = str((chosen_member or {}).get("group_name") or req_gid) if is_group else ""

        target = BirthdayTarget(
            platform_id=pid,
            user_id=uid,
            display_name=display_name,
            nickname=nickname or display_name,
            card=card,
            group_id=req_gid if is_group else "",
            group_name=group_name,
            birth_year=b_year,
            birth_month=b_month,
            birth_day=b_day,
            turning_age=compute_turning_age(b_year, today),
            zodiac=get_zodiac_sign(b_month, b_day) if bday else "",
            last_active_ts=0,
            activity_reason="manual",
        )

        text, mode = await self.generate_single_message(target, is_group=is_group)

        if not dry_run:
            client = platform_map.get(pid)
            if client is None:
                return {"ok": False, "error": f"平台实例 {pid} 未在线"}
            try:
                if is_group:
                    payload_msg = build_onebot_text_message(
                        text,
                        at_user_id=uid if self.config.group_at_single_user else "",
                    )
                    await call_onebot_action(
                        client,
                        "send_group_msg",
                        group_id=int(req_gid) if req_gid.isdigit() else req_gid,
                        message=payload_msg,
                    )
                else:
                    await call_onebot_action(
                        client,
                        "send_private_msg",
                        user_id=int(uid) if uid.isdigit() else uid,
                        message=build_onebot_text_message(text),
                    )
            except Exception as exc:
                err = (
                    f"定向发送群 {req_gid} 祝福给 {display_name}({uid}) 失败: {exc}"
                    if is_group
                    else f"定向发送私聊祝福给 {display_name}({uid}) 失败: {exc}"
                )
                self.logger.error(err)
                if notify_on_failure:
                    await self.notify_admins_on_failure(
                        errors=[err],
                        wish_date=wish_date,
                        platform_map=platform_map,
                        trigger_source="manual",
                        exclude_private_uids=set() if is_group else {uid},
                    )
                return {"ok": False, "error": err}
            self.storage.record_wish(
                platform_id=pid,
                wish_date=wish_date,
                channel_type="group" if is_group else "private",
                target_id=req_gid if is_group else uid,
                user_id=uid,
                mode=mode,
                message_preview=text,
                status="manual",
                now_ts=now_ts,
            )

        return {
            "ok": True,
            "dry_run": dry_run,
            "sent": not dry_run,
            "channel_type": "group" if is_group else "private",
            "target_id": req_gid if is_group else uid,
            "target_name": group_name if is_group else display_name,
            "user_id": uid,
            "display_name": display_name,
            "mode": mode,
            "message": text,
        }
