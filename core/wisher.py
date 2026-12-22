"""Birthday wish generation (fixed templates & AstrBot LLM) and OneBot delivery."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from .config import PluginConfig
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
    is_user_globally_blocked,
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
    ) -> tuple[dict[tuple[str, str], list[BirthdayTarget]], list[BirthdayTarget]]:
        """Collect eligible (group_batches, private_targets) for `today`."""
        wish_date = today.isoformat()
        leap_policy = self.config.leap_day_policy

        # Precompute max group last_sent_time per user for friend activity calculation
        all_group_members = self.storage.list_group_members()
        user_max_group_ts: dict[str, int] = {}
        for row in all_group_members:
            uid = row["user_id"]
            ts = compute_group_member_last_active(row.get("last_sent_time", 0), row.get("local_last_active", 0))
            if ts > user_max_group_ts.get(uid, 0):
                user_max_group_ts[uid] = ts

        group_batches: dict[tuple[str, str], list[BirthdayTarget]] = {}
        if self.config.enable_group_wish:
            for row in all_group_members:
                pid = str(row["platform_id"])
                if active_platform_ids is not None and pid not in active_platform_ids:
                    continue
                gid = str(row["group_id"])
                uid = str(row["user_id"])
                if not is_group_allowed(gid, self.config):
                    continue
                if is_user_globally_blocked(uid, self.config):
                    continue
                bday = extract_effective_birthday(row)
                if bday is None or not is_birthday_on_date(bday.month, bday.day, today, leap_policy):
                    continue
                last_active = compute_group_member_last_active(
                    row.get("last_sent_time", 0), row.get("local_last_active", 0)
                )
                ok, reason = check_activity_pass(uid, last_active, now_ts, self.config)
                if not ok:
                    continue
                if not force and self.storage.has_wished(
                    platform_id=pid,
                    wish_date=wish_date,
                    channel_type="group",
                    target_id=gid,
                    user_id=uid,
                ):
                    continue

                card = str(row.get("card") or "").strip()
                nickname = str(row.get("nickname") or row.get("user_nickname") or "").strip()
                display_name = card or nickname or uid
                group_batches.setdefault((pid, gid), []).append(
                    BirthdayTarget(
                        platform_id=pid,
                        user_id=uid,
                        display_name=display_name,
                        nickname=nickname or display_name,
                        card=card,
                        group_id=gid,
                        group_name=str(row.get("group_name") or gid),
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
        if self.config.enable_private_wish:
            for row in self.storage.list_friends():
                pid = str(row["platform_id"])
                if active_platform_ids is not None and pid not in active_platform_ids:
                    continue
                uid = str(row["user_id"])
                if not is_private_allowed(uid, self.config):
                    continue
                bday = extract_effective_birthday(row)
                if bday is None or not is_birthday_on_date(bday.month, bday.day, today, leap_policy):
                    continue
                last_active = compute_friend_last_active(
                    row.get("last_private_active", 0),
                    row.get("last_any_active", 0),
                    user_max_group_ts.get(uid, 0),
                )
                ok, reason = check_activity_pass(uid, last_active, now_ts, self.config)
                if not ok:
                    continue
                if not force and self.storage.has_wished(
                    platform_id=pid,
                    wish_date=wish_date,
                    channel_type="private",
                    target_id=uid,
                    user_id=uid,
                ):
                    continue

                remark = str(row.get("remark") or "").strip()
                nickname = str(row.get("nickname") or row.get("user_nickname") or "").strip()
                display_name = remark or nickname or uid
                private_targets.append(
                    BirthdayTarget(
                        platform_id=pid,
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

        return group_batches, private_targets

    async def run_daily_wishes(
        self,
        *,
        now_dt: datetime | None = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Find and deliver (or preview when dry_run=True) all eligible birthday wishes for today."""
        dt = now_dt or datetime.now(self.config.tzinfo)
        today = dt.date()
        now_ts = int(dt.timestamp())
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
                "errors": ["无在线 OneBot 平台实例"],
            }

        active_ids = set(platform_map.keys()) if platform_map else None
        group_batches, private_targets = self.collect_today_targets(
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
        interval = self.config.send_interval_seconds
        sent_any = False

        # 1. Group wishes (multiple birthday members in one group -> 1 merged message without @)
        for (pid, gid), targets in group_batches.items():
            targets.sort(key=lambda t: t.user_id)
            try:
                if len(targets) == 1:
                    text, mode = await self.generate_single_message(targets[0], is_group=True)
                    if self.config.group_at_single_user:
                        payload_msg: Any = [
                            {"type": "at", "data": {"qq": targets[0].user_id}},
                            {"type": "text", "data": {"text": " " + text}},
                        ]
                    else:
                        payload_msg = text
                else:
                    # Multi-person birthday in the same group: always 1 merged message, never individual @
                    text, mode = await self.generate_group_multi_message(targets)
                    payload_msg = text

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
                        message=text,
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

        return {
            "wish_date": wish_date,
            "dry_run": dry_run,
            "force": force,
            "sent_groups": sent_groups,
            "sent_privates": sent_privates,
            "sent_users": sent_users,
            "items": items,
            "errors": errors,
        }

    async def send_manual_wish_to_user(
        self,
        user_id: str,
        *,
        channel: str = "auto",
        group_id: str = "",
        dry_run: bool = False,
        now_dt: datetime | None = None,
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
            if is_group:
                if self.config.group_at_single_user:
                    payload_msg: Any = [
                        {"type": "at", "data": {"qq": uid}},
                        {"type": "text", "data": {"text": " " + text}},
                    ]
                else:
                    payload_msg = text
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
                    message=text,
                )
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
