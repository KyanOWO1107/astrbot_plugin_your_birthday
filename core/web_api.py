"""AstrBot Plugin Page backend Web API handlers and dashboard view-model builder."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from .config import PluginConfig
from .onebot_sync import OneBotBirthdaySyncer
from .rules import (
    check_activity_pass,
    compute_friend_last_active,
    compute_group_member_last_active,
    compute_turning_age,
    days_until_next_birthday,
    extract_effective_birthday,
    format_birthday_text,
    get_zodiac_sign,
    is_group_allowed,
    is_private_allowed,
    is_system_qq_account,
    is_user_globally_blocked,
    is_user_globally_whitelisted,
    is_valid_month_day,
    is_virtual_friend_account,
    next_birthday_date,
)
from .storage import BirthdayStorage
from .wisher import BirthdayWisher


PLUGIN_NAME = "astrbot_plugin_your_birthday"

try:
    from astrbot.api.web import error_response, json_response, request as web_request
except Exception:  # pragma: no cover - local unit-test fallback without astrbot installed
    def json_response(
        data: Any = None,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {"status_code": status_code, "body": {} if data is None else data}

    def error_response(
        message: str,
        *,
        status_code: int = 400,
        data: Any = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return json_response(
            {"status": "error", "message": message, "data": data},
            status_code=status_code,
            headers=headers,
        )

    web_request = None


def _ok_response(data: Any = None):
    """Return AstrBot's standard plugin Web API success envelope."""
    return json_response({"status": "ok", "data": data})


def _err_response(message: str, status_code: int = 400):
    """Return AstrBot's standard plugin Web API error envelope."""
    return error_response(message, status_code=status_code)


def build_dashboard_overview(
    *,
    config: PluginConfig,
    storage: BirthdayStorage,
    sync_status: dict[str, Any],
    scheduler_status: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the complete payload consumed by the embedded AstrBot WebUI."""
    dt = now_dt or datetime.now(config.tzinfo)
    today = dt.date()
    now_ts = int(dt.timestamp())
    leap_policy = config.leap_day_policy

    groups_raw = storage.list_groups()
    friends_raw = [
        f
        for f in storage.list_friends()
        if not is_virtual_friend_account(
            str(f.get("user_id", "")),
            str(f.get("nickname") or f.get("user_nickname") or ""),
            str(f.get("remark") or ""),
        )
    ]
    members_raw = [
        m for m in storage.list_group_members() if not is_system_qq_account(str(m.get("user_id", "")))
    ]
    users_map = storage.list_all_users_map()

    group_whitelist = set(config.group_whitelist)
    group_blacklist = set(config.group_blacklist)
    private_whitelist = set(config.private_whitelist)
    private_blacklist = set(config.private_blacklist)
    user_whitelist = set(config.user_whitelist)
    user_blacklist = set(config.user_blacklist)

    groups_list: list[dict[str, Any]] = []
    group_name_map: dict[str, str] = {}
    for g in groups_raw:
        gid = str(g["group_id"])
        gname = str(g.get("group_name") or gid)
        group_name_map[gid] = gname
        groups_list.append(
            {
                "platform_id": str(g["platform_id"]),
                "group_id": gid,
                "group_name": gname,
                "member_count": int(g.get("member_count") or 0),
                "synced_member_count": int(g.get("synced_member_count") or 0),
                "in_whitelist": gid in group_whitelist,
                "in_blacklist": gid in group_blacklist,
                "allowed": is_group_allowed(gid, config),
            }
        )

    # Aggregate unique contacts across friends & group members
    contacts_acc: dict[str, dict[str, Any]] = {}

    def _ensure_contact(uid: str) -> dict[str, Any]:
        if uid not in contacts_acc:
            u = users_map.get(uid, {})
            contacts_acc[uid] = {
                "user_id": uid,
                "nickname": str(u.get("nickname") or ""),
                "remark": "",
                "sex": str(u.get("sex") or "unknown"),
                "long_nick": str(u.get("long_nick") or ""),
                "is_friend": False,
                "groups": [],
                "group_ids": [],
                "max_group_last_active": 0,
                "user_row": u,
            }
        return contacts_acc[uid]

    for f in friends_raw:
        uid = str(f["user_id"])
        entry = _ensure_contact(uid)
        entry["is_friend"] = True
        if f.get("remark"):
            entry["remark"] = str(f["remark"])
        if f.get("nickname") and not entry["nickname"]:
            entry["nickname"] = str(f["nickname"])

    for m in members_raw:
        uid = str(m["user_id"])
        gid = str(m["group_id"])
        entry = _ensure_contact(uid)
        if m.get("nickname") and not entry["nickname"]:
            entry["nickname"] = str(m["nickname"])
        g_last_active = compute_group_member_last_active(
            m.get("last_sent_time", 0), m.get("local_last_active", 0)
        )
        if g_last_active > entry["max_group_last_active"]:
            entry["max_group_last_active"] = g_last_active
        if gid not in entry["group_ids"]:
            entry["group_ids"].append(gid)
            entry["groups"].append(
                {
                    "group_id": gid,
                    "group_name": str(m.get("group_name") or group_name_map.get(gid, gid)),
                    "card": str(m.get("card") or ""),
                    "role": str(m.get("role") or "member"),
                    "last_active": g_last_active,
                    "group_allowed": is_group_allowed(gid, config),
                }
            )

    contacts_out: list[dict[str, Any]] = []
    month_counts = [0] * 12
    today_birthdays: list[dict[str, Any]] = []
    upcoming_7_count = 0
    upcoming_30_count = 0
    with_birthday_count = 0
    active_count = 0

    for uid, entry in contacts_acc.items():
        u = entry["user_row"]
        bday = extract_effective_birthday(u)

        # Pick best display name and expose primary group card explicitly for UI
        first_card = next((g["card"] for g in entry["groups"] if g.get("card")), "")
        display_name = entry["remark"] or first_card or entry["nickname"] or uid

        last_active = compute_friend_last_active(
            u.get("last_private_active", 0),
            u.get("last_any_active", 0),
            entry["max_group_last_active"],
        )
        active_ok, active_reason = check_activity_pass(uid, last_active, now_ts, config)
        if active_ok:
            active_count += 1

        days_until = None
        next_date_str = ""
        turning_age = None
        zodiac = ""
        birthday_text = ""
        b_year = 0
        b_month = 0
        b_day = 0
        b_source = ""

        if bday is not None:
            with_birthday_count += 1
            b_year, b_month, b_day, b_source = bday.year, bday.month, bday.day, bday.source
            month_counts[b_month - 1] += 1
            nxt = next_birthday_date(b_month, b_day, today, leap_policy)
            days_until = days_until_next_birthday(b_month, b_day, today, leap_policy)
            if nxt is not None:
                next_date_str = nxt.isoformat()
                turning_age = compute_turning_age(b_year, nxt)
            zodiac = get_zodiac_sign(b_month, b_day)
            birthday_text = format_birthday_text(b_month, b_day, b_year)
            if days_until is not None:
                if days_until == 0:
                    pass
                if 1 <= days_until <= 7:
                    upcoming_7_count += 1
                if 1 <= days_until <= 30:
                    upcoming_30_count += 1

        # Compute whether this user would receive a wish under current rules
        blocked = is_user_globally_blocked(uid, config)
        whitelisted = is_user_globally_whitelisted(uid, config)
        eligible_group = (
            config.enable_group_wish
            and not blocked
            and any(g["group_allowed"] for g in entry["groups"])
        )
        eligible_private = config.enable_private_wish and entry["is_friend"] and is_private_allowed(uid, config)

        item = {
            "user_id": uid,
            "display_name": display_name,
            "nickname": entry["nickname"],
            "card": first_card,
            "remark": entry["remark"],
            "sex": entry["sex"],
            "long_nick": entry["long_nick"],
            "avatar_url": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100",
            "is_friend": entry["is_friend"],
            "groups": entry["groups"],
            "group_ids": entry["group_ids"],
            "has_birthday": bday is not None,
            "birthday_year": b_year,
            "birthday_month": b_month,
            "birthday_day": b_day,
            "birthday_source": b_source,
            "birthday_text": birthday_text,
            "onebot_birthday": {
                "year": int(u.get("birthday_year") or 0),
                "month": int(u.get("birthday_month") or 0),
                "day": int(u.get("birthday_day") or 0),
            },
            "manual_birthday": {
                "year": int(u.get("manual_year") or 0),
                "month": int(u.get("manual_month") or 0),
                "day": int(u.get("manual_day") or 0),
                "note": str(u.get("manual_note") or ""),
            },
            "days_until": days_until,
            "next_birthday_date": next_date_str,
            "turning_age": turning_age,
            "zodiac": zodiac,
            "last_active": last_active,
            "is_active": active_ok,
            "active_reason": active_reason,
            "last_profile_sync": int(u.get("last_profile_sync") or 0),
            "in_user_whitelist": whitelisted,
            "in_user_blacklist": blocked,
            "in_private_whitelist": uid in private_whitelist,
            "in_private_blacklist": uid in private_blacklist,
            "will_wish_group": bool(bday and eligible_group and active_ok),
            "will_wish_private": bool(bday and eligible_private and active_ok),
        }
        contacts_out.append(item)
        if days_until == 0:
            today_birthdays.append(item)

    # Sort contacts: upcoming birthdays first (0, 1, 2...), then contacts without birthday by recent activity
    contacts_out.sort(
        key=lambda c: (
            0 if c["days_until"] is not None else 1,
            c["days_until"] if c["days_until"] is not None else 9999,
            -c["last_active"],
            c["display_name"].lower(),
        )
    )
    today_birthdays.sort(key=lambda c: c["display_name"].lower())

    return {
        "today": today.isoformat(),
        "now_ts": now_ts,
        "stats": {
            "total_contacts": len(contacts_out),
            "friends_count": len(friends_raw),
            "groups_count": len(groups_list),
            "with_birthday": with_birthday_count,
            "missing_birthday": len(contacts_out) - with_birthday_count,
            "coverage_pct": round(with_birthday_count * 100 / len(contacts_out), 1) if contacts_out else 0.0,
            "today_count": len(today_birthdays),
            "upcoming_7_count": upcoming_7_count,
            "upcoming_30_count": upcoming_30_count,
            "active_count": active_count,
        },
        "month_counts": month_counts,
        "today_birthdays": today_birthdays,
        "groups": groups_list,
        "contacts": contacts_out,
        "recent_logs": storage.list_recent_wish_logs(limit=20),
        "config": config.summary_dict(),
        "sync": sync_status,
        "scheduler": scheduler_status or {"running": False, "last_tick_at": 0, "last_run": storage.get_meta("last_scheduler_run")},
    }


class BirthdayWebAPI:
    """Registers and handles AstrBot plugin Web API endpoints."""

    def __init__(
        self,
        *,
        context: Any,
        config: PluginConfig,
        storage: BirthdayStorage,
        syncer: OneBotBirthdaySyncer,
        logger: Any,
        wisher: BirthdayWisher | None = None,
        scheduler: Any = None,
    ):
        self.context = context
        self.config = config
        self.storage = storage
        self.syncer = syncer
        self.wisher = wisher
        self.scheduler = scheduler
        self.logger = logger
        self._bg_sync_task: asyncio.Task[Any] | None = None

    def register_routes(self) -> None:
        reg = getattr(self.context, "register_web_api", None)
        if not callable(reg):
            self.logger.warning("当前 AstrBot Context 未提供 register_web_api，跳过内嵌 WebUI 接口注册。")
            return

        routes = [
            (f"/{PLUGIN_NAME}/overview", self.route_overview, ["GET"], "Get birthday dashboard overview"),
            (f"/{PLUGIN_NAME}/sync/status", self.route_sync_status, ["GET"], "Get OneBot sync status"),
            (f"/{PLUGIN_NAME}/sync/start", self.route_sync_start, ["POST"], "Trigger OneBot birthday sync"),
            (f"/{PLUGIN_NAME}/user/refresh", self.route_user_refresh, ["POST"], "Refresh a single user's profile"),
            (f"/{PLUGIN_NAME}/user/birthday", self.route_user_birthday, ["POST"], "Set or clear manual birthday"),
            (f"/{PLUGIN_NAME}/lists/toggle", self.route_lists_toggle, ["POST"], "Toggle whitelist/blacklist membership"),
            (f"/{PLUGIN_NAME}/settings/auto_wish", self.route_auto_wish_toggle, ["POST"], "Toggle auto wish master switch"),
            (f"/{PLUGIN_NAME}/wish/trigger", self.route_wish_trigger, ["POST"], "Manually trigger or preview today's birthday wishes"),
            (f"/{PLUGIN_NAME}/wish/user", self.route_wish_user, ["POST"], "Manually send or preview a birthday wish for one user"),
        ]
        for path, handler, methods, desc in routes:
            reg(path, handler, methods, desc)

    async def route_overview(self):
        return await self.handle_overview()

    async def route_sync_status(self):
        return await self.handle_sync_status()

    async def route_sync_start(self):
        return await self.handle_sync_start()

    async def route_user_refresh(self):
        return await self.handle_user_refresh()

    async def route_user_birthday(self):
        return await self.handle_user_birthday()

    async def route_lists_toggle(self):
        return await self.handle_lists_toggle()

    async def route_auto_wish_toggle(self):
        return await self.handle_auto_wish_toggle()

    async def route_wish_trigger(self):
        return await self.handle_wish_trigger()

    async def route_wish_user(self):
        return await self.handle_wish_user()

    async def _read_json(self) -> dict[str, Any]:
        if web_request is None:
            return {}
        try:
            data = await web_request.json(default={})
        except TypeError:
            data = await web_request.json()
        return data if isinstance(data, dict) else {}

    async def handle_overview(self):
        sched_status = self.scheduler.get_status() if self.scheduler is not None else None
        payload = build_dashboard_overview(
            config=self.config,
            storage=self.storage,
            sync_status=self.syncer.get_status(),
            scheduler_status=sched_status,
        )
        return _ok_response(payload)

    async def handle_sync_status(self):
        return _ok_response(self.syncer.get_status())

    async def handle_sync_start(self, payload: dict[str, Any] | None = None):
        body = payload if payload is not None else await self._read_json()
        force = bool(body.get("force", False))
        group_id = str(body.get("group_id", "") or "").strip()

        if self.syncer.state.running:
            return _ok_response({"started": False, "sync": self.syncer.get_status()})

        self._bg_sync_task = asyncio.create_task(
            self.syncer.sync_all(force=force, scope_group_id=group_id),
            name="your_birthday_manual_sync",
        )
        # Let sync_all acquire lock and initialize state immediately
        await asyncio.sleep(0)
        return _ok_response({"started": True, "sync": self.syncer.get_status()})

    async def handle_user_refresh(self, payload: dict[str, Any] | None = None):
        body = payload if payload is not None else await self._read_json()
        uid = str(body.get("user_id", "") or "").strip()
        if not uid:
            return _err_response("缺少 user_id", status_code=400)
        res = await self.syncer.refresh_single_user(uid)
        if not res.get("ok"):
            return _err_response(str(res.get("error") or "刷新用户资料失败"), status_code=400)
        return _ok_response({"user": res.get("user")})

    async def handle_user_birthday(self, payload: dict[str, Any] | None = None):
        body = payload if payload is not None else await self._read_json()
        uid = str(body.get("user_id", "") or "").strip()
        if not uid:
            return _err_response("缺少 user_id", status_code=400)

        if bool(body.get("clear", False)):
            self.storage.clear_manual_birthday(uid)
            return _ok_response({"cleared": True})

        try:
            month = int(body.get("month", 0))
            day = int(body.get("day", 0))
            year = int(body.get("year", 0) or 0)
        except (TypeError, ValueError):
            return _err_response("生日日期格式不正确", status_code=400)

        if not is_valid_month_day(month, day):
            return _err_response("无效的月份或日期", status_code=400)
        if year != 0 and not (1900 <= year <= 2100):
            return _err_response("年份需留空(0)或位于 1900~2100 之间", status_code=400)

        note = str(body.get("note", "") or "").strip()[:120]
        self.storage.set_manual_birthday(uid, year=year, month=month, day=day, note=note)
        return _ok_response({"saved": True})

    async def handle_lists_toggle(self, payload: dict[str, Any] | None = None):
        body = payload if payload is not None else await self._read_json()
        list_key = str(body.get("list_key", "") or "").strip()
        target_id = str(body.get("target_id", "") or "").strip()
        present = bool(body.get("present", True))
        try:
            updated = self.config.update_list_membership(list_key, target_id, present)
        except ValueError as exc:
            return _err_response(str(exc), status_code=400)
        return _ok_response({"list_key": list_key, "items": updated, "config": self.config.summary_dict()})

    async def handle_auto_wish_toggle(self, payload: dict[str, Any] | None = None):
        body = payload if payload is not None else await self._read_json()
        enabled = bool(body.get("enabled", False))
        self.config.set_enable_auto_wish(enabled)
        return _ok_response({"enable_auto_wish": self.config.enable_auto_wish})

    async def handle_wish_trigger(self, payload: dict[str, Any] | None = None):
        if self.wisher is None:
            return _err_response("祝福服务未初始化", status_code=500)
        body = payload if payload is not None else await self._read_json()
        dry_run = bool(body.get("dry_run", False))
        force = bool(body.get("force", False))
        try:
            summary = await self.wisher.run_daily_wishes(
                dry_run=dry_run,
                force=force,
                trigger_source="manual",
            )
        except Exception as exc:
            return _err_response(f"触发今日祝福失败: {exc}", status_code=500)
        return _ok_response(summary)

    async def handle_wish_user(self, payload: dict[str, Any] | None = None):
        if self.wisher is None:
            return _err_response("祝福服务未初始化", status_code=500)
        body = payload if payload is not None else await self._read_json()
        uid = str(body.get("user_id", "") or "").strip()
        channel = str(body.get("channel", "auto") or "auto").strip().lower()
        group_id = str(body.get("group_id", "") or "").strip()
        dry_run = bool(body.get("dry_run", False))
        try:
            res = await self.wisher.send_manual_wish_to_user(
                uid,
                channel=channel,
                group_id=group_id,
                dry_run=dry_run,
            )
        except Exception as exc:
            return _err_response(f"发送定向祝福失败: {exc}", status_code=500)
        if not res.get("ok"):
            return _err_response(str(res.get("error") or "发送定向祝福失败"), status_code=400)
        return _ok_response(res)
