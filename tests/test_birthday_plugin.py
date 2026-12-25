"""Unit tests for astrbot_plugin_your_birthday core modules."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from core.config import PluginConfig
from core.onebot_sync import OneBotBirthdaySyncer, parse_birthday_from_stranger_info
from core.rules import (
    compute_turning_age,
    days_until_next_birthday,
    extract_effective_birthday,
    get_zodiac_sign,
    is_birthday_on_date,
    is_virtual_friend_account,
    is_within_trigger_window,
)
from core.scheduler import BirthdayScheduler
from core.storage import BirthdayStorage
from core.web_api import BirthdayWebAPI, build_dashboard_overview
from core.wisher import BirthdayWisher


class FakeAstrBotConfig(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class FakeOneBotClient:
    def __init__(self, *, friends=None, groups=None, group_members=None, profiles=None):
        self.friends = friends or []
        self.groups = groups or []
        self.group_members = group_members or {}
        self.profiles = profiles or {}
        self.calls: list[tuple[str, dict]] = []
        self.api = self

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action == "get_friend_list":
            return list(self.friends)
        if action == "get_group_list":
            return list(self.groups)
        if action == "get_group_member_list":
            gid = str(params["group_id"])
            return list(self.group_members.get(gid, []))
        if action == "get_stranger_info":
            uid = str(params["user_id"])
            return dict(self.profiles.get(uid, {"user_id": int(uid), "nickname": f"User{uid}"}))
        if action in {"send_group_msg", "send_private_msg"}:
            return {"message_id": len(self.calls)}
        raise ValueError(f"Unexpected action: {action}")


class FakePlatformInst:
    def __init__(self, pid: str, client: FakeOneBotClient, name: str = "aiocqhttp"):
        self._meta = SimpleNamespace(id=pid, name=name)
        self._client = client

    def meta(self):
        return self._meta

    def get_client(self):
        return self._client


class FakeContext:
    def __init__(self, platforms: list[FakePlatformInst], llm_fn=None, admins_id=None):
        self._platforms = {p.meta().id: p for p in platforms}
        self.platform_manager = SimpleNamespace(get_insts=lambda: list(self._platforms.values()))
        self._llm_fn = llm_fn
        self._bot_config = {"admins_id": list(admins_id) if admins_id is not None else ["astrbot"]}
        self.registered_routes: list[tuple[str, list[str]]] = []

    def get_config(self):
        return self._bot_config

    def get_platform_inst(self, pid: str):
        return self._platforms.get(pid)

    async def llm_generate(self, *, chat_provider_id: str, prompt: str, system_prompt: str = ""):
        if self._llm_fn is None:
            raise RuntimeError("LLM disabled in test")
        text = await self._llm_fn(chat_provider_id=chat_provider_id, prompt=prompt, system_prompt=system_prompt)
        return SimpleNamespace(completion_text=text)

    def register_web_api(self, route: str, handler, methods: list[str], desc: str = ""):
        self.registered_routes.append((route, methods))


class StubLogger:
    """Lightweight logger test double."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def debug(self, msg: object, *args, **kwargs) -> None:
        self.records.append(("debug", str(msg)))

    def info(self, msg: object, *args, **kwargs) -> None:
        self.records.append(("info", str(msg)))

    def warning(self, msg: object, *args, **kwargs) -> None:
        self.records.append(("warning", str(msg)))

    def error(self, msg: object, *args, **kwargs) -> None:
        self.records.append(("error", str(msg)))


async def _no_sleep(_seconds: float) -> None:
    return None


class TestBirthdayPlugin(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "birthday.db"
        self.storage = BirthdayStorage(self.db_path)
        self.logger = StubLogger()

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_schema_and_safe_defaults(self):
        schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertFalse(schema["enable_auto_wish"]["default"])
        self.assertEqual(schema["channels"]["items"]["group_list_mode"]["default"], "whitelist")
        self.assertEqual(schema["channels"]["items"]["private_list_mode"]["default"], "whitelist")
        self.assertFalse(schema["channels"]["items"]["group_at_single_user"]["default"])
        self.assertEqual(schema["wish_content"]["items"]["llm_provider_id"]["_special"], "select_provider")

        # Verify metadata.yaml declares AstrBot version requirement, OneBot platform, and logo.png exists
        root_dir = Path(__file__).resolve().parent.parent
        meta_text = (root_dir / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("astrbot_version:", meta_text)
        self.assertIn("support_platforms:", meta_text)
        self.assertIn("- aiocqhttp", meta_text)
        self.assertTrue((root_dir / "logo.png").is_file())

        cfg = PluginConfig(FakeAstrBotConfig())
        self.assertFalse(cfg.enable_auto_wish)
        self.assertEqual(cfg.group_list_mode, "whitelist")
        self.assertEqual(cfg.private_list_mode, "whitelist")
        self.assertTrue(cfg.respect_whitelist_on_sync)
        self.assertFalse(cfg.group_at_single_user)

    def test_rules_leap_day_zodiac_and_manual_override(self):
        # Feb 29 handling in non-leap year 2026
        self.assertTrue(is_birthday_on_date(2, 29, date(2026, 2, 28), "feb_28"))
        self.assertFalse(is_birthday_on_date(2, 29, date(2026, 3, 1), "feb_28"))
        self.assertTrue(is_birthday_on_date(2, 29, date(2026, 3, 1), "mar_01"))
        self.assertFalse(is_birthday_on_date(2, 29, date(2026, 2, 28), "skip"))
        self.assertTrue(is_birthday_on_date(2, 29, date(2028, 2, 29), "skip"))

        self.assertEqual(days_until_next_birthday(12, 21, date(2026, 12, 21)), 0)
        self.assertEqual(days_until_next_birthday(1, 5, date(2026, 12, 21)), 15)
        self.assertEqual(compute_turning_age(2000, date(2026, 12, 21)), 26)
        self.assertIsNone(compute_turning_age(0, date(2026, 12, 21)))
        self.assertEqual(get_zodiac_sign(12, 21), "射手座")
        self.assertEqual(get_zodiac_sign(12, 25), "摩羯座")

        # Manual override wins and survives OneBot profile sync
        self.storage.update_user_profile("1001", nickname="Alice", birthday_year=2000, birthday_month=5, birthday_day=1)
        self.storage.set_manual_birthday("1001", year=0, month=12, day=21, note="手动更正")
        self.storage.update_user_profile("1001", nickname="AliceNew", birthday_year=2000, birthday_month=5, birthday_day=2)
        user = self.storage.get_user("1001")
        bday = extract_effective_birthday(user)
        self.assertIsNotNone(bday)
        self.assertEqual((bday.source, bday.year, bday.month, bday.day), ("manual", 0, 12, 21))

        # Parse SnowLuma & fallback birthday formats
        self.assertEqual(
            parse_birthday_from_stranger_info({"birthday_year": 0, "birthday_month": 6, "birthday_day": 15}),
            (0, 6, 15),
        )
        self.assertEqual(
            parse_birthday_from_stranger_info({"birthday": "1999-08-09"}),
            (1999, 8, 9),
        )

    async def test_whitelist_scoped_sync_and_cache(self):
        client = FakeOneBotClient(
            friends=[
                {"user_id": 1001, "nickname": "FriendAllowed", "remark": "挚友"},
                {"user_id": 1002, "nickname": "FriendNotWhitelisted", "remark": ""},
            ],
            groups=[
                {"group_id": 2001, "group_name": "白名单群", "member_count": 2},
                {"group_id": 2002, "group_name": "无关群", "member_count": 50},
            ],
            group_members={
                "2001": [
                    {"user_id": 1001, "nickname": "FriendAllowed", "card": "小A", "last_sent_time": 1797800000},
                    {"user_id": 1003, "nickname": "GroupMate", "card": "小C", "last_sent_time": 1797800000},
                ],
                "2002": [
                    {"user_id": 9999, "nickname": "ShouldNotSync", "card": "", "last_sent_time": 1797800000},
                ],
            },
            profiles={
                "1001": {"user_id": 1001, "nickname": "FriendAllowed", "birthday_year": 2000, "birthday_month": 12, "birthday_day": 21},
                "1003": {"user_id": 1003, "nickname": "GroupMate", "birthday_year": 0, "birthday_month": 12, "birthday_day": 21},
            },
        )
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "channels": {
                        "group_list_mode": "whitelist",
                        "group_whitelist": ["2001"],
                        "private_list_mode": "whitelist",
                        "private_whitelist": ["1001"],
                    },
                    "sync": {
                        "respect_whitelist_on_sync": True,
                        "profile_cache_days": 7,
                        "request_delay_ms": 0,
                    },
                }
            )
        )
        syncer = OneBotBirthdaySyncer(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        res = await syncer.sync_all(force=False)
        self.assertTrue(res["started"])

        # Both groups discovered for WebUI, but only whitelisted group 2001 had members fetched
        self.assertEqual(len(self.storage.list_groups()), 2)
        member_calls = [str(p["group_id"]) for act, p in client.calls if act == "get_group_member_list"]
        self.assertEqual(member_calls, ["2001"])

        # Only 1001 (whitelisted friend & group member) and 1003 (whitelisted group member) fetched; 1002 & 9999 skipped
        profile_calls = sorted(str(p["user_id"]) for act, p in client.calls if act == "get_stranger_info")
        self.assertEqual(profile_calls, ["1001", "1003"])

        # Second incremental sync skips cached profiles
        client.calls.clear()
        await syncer.sync_all(force=False)
        profile_calls_2 = [act for act, _ in client.calls if act == "get_stranger_info"]
        self.assertEqual(profile_calls_2, [])
        self.assertEqual(syncer.state.profiles_skipped_cached, 2)

    async def test_group_multi_merged_no_at_activity_and_idempotency(self):
        now_dt = datetime(2026, 12, 21, 9, 5, tzinfo=PluginConfig(FakeAstrBotConfig()).tzinfo)
        now_ts = int(now_dt.timestamp())
        recent_ts = now_ts - 3 * 86400
        old_ts = now_ts - 90 * 86400

        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "enable_auto_wish": True,
                    "schedule": {"wish_time": "09:00", "trigger_window_minutes": 30, "send_interval_seconds": 0},
                    "channels": {
                        "enable_group_wish": True,
                        "group_list_mode": "whitelist",
                        "group_whitelist": ["2001"],
                        "enable_private_wish": True,
                        "private_list_mode": "whitelist",
                        "private_whitelist": ["1001"],
                        "user_whitelist": ["1003"],  # bypasses inactivity
                        "user_blacklist": ["1005"],  # blocked everywhere
                    },
                    "activity": {
                        "enable_activity_filter": True,
                        "active_days": 30,
                        "whitelist_bypass_activity": True,
                    },
                    "wish_content": {"mode": "fixed"},
                }
            )
        )

        # Seed storage
        self.storage.replace_groups("qq_main", [{"group_id": 2001, "group_name": "技术交流群", "member_count": 4}], now_ts)
        self.storage.replace_group_members(
            "qq_main",
            "2001",
            [
                {"user_id": 1001, "nickname": "Alice", "card": "阿丽丝", "last_sent_time": recent_ts},
                {"user_id": 1003, "nickname": "Carol", "card": "卡罗尔", "last_sent_time": old_ts},  # whitelisted -> pass
                {"user_id": 1004, "nickname": "Ghost", "card": "潜水员", "last_sent_time": old_ts},  # inactive -> skip
                {"user_id": 1005, "nickname": "OtherBot", "card": "机器人", "last_sent_time": recent_ts},  # blacklisted -> skip
            ],
            now_ts,
        )
        self.storage.replace_friends("qq_main", [{"user_id": 1001, "nickname": "Alice", "remark": "小丽"}], now_ts)
        for uid in ["1001", "1003", "1004", "1005"]:
            self.storage.update_user_profile(uid, birthday_year=2000, birthday_month=12, birthday_day=21, now_ts=now_ts)

        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        summary = await wisher.run_daily_wishes(now_dt=now_dt)

        # Group 2001 has 2 eligible birthday users (1001 + 1003) -> 1 merged message, NO @
        # Private has 1 eligible friend (1001, active via shared group) -> 1 private message
        self.assertEqual(summary["sent_groups"], 1)
        self.assertEqual(summary["sent_privates"], 1)
        self.assertEqual(summary["sent_users"], 3)

        group_msgs = [p for act, p in client.calls if act == "send_group_msg"]
        self.assertEqual(len(group_msgs), 1)
        # Standard OneBot v11 text segment array, merged message with NO @ segment
        self.assertIsInstance(group_msgs[0]["message"], list)
        self.assertTrue(all(seg["type"] == "text" for seg in group_msgs[0]["message"]))
        merged_text = "".join(seg["data"]["text"] for seg in group_msgs[0]["message"])
        self.assertIn("阿丽丝", merged_text)
        self.assertIn("卡罗尔", merged_text)
        self.assertNotIn("潜水员", merged_text)
        self.assertNotIn("机器人", merged_text)
        # Skipped diagnostics clearly capture why Ghost & OtherBot were filtered
        skipped_by_uid = {s["user_id"]: s["reason"] for s in summary["skipped"]}
        self.assertEqual(skipped_by_uid.get("1004"), "inactive")
        self.assertEqual(skipped_by_uid.get("1005"), "user_blacklisted")

        priv_msgs = [p for act, p in client.calls if act == "send_private_msg"]
        self.assertEqual(len(priv_msgs), 1)
        self.assertEqual(priv_msgs[0]["user_id"], 1001)

        # Re-running on same day sends 0 duplicate messages
        client.calls.clear()
        summary2 = await wisher.run_daily_wishes(now_dt=now_dt)
        self.assertEqual(summary2["sent_users"], 0)
        self.assertEqual(client.calls, [])

    async def test_llm_provider_selection_and_fallback(self):
        now_dt = datetime(2026, 12, 21, 9, 0, tzinfo=PluginConfig(FakeAstrBotConfig()).tzinfo)
        now_ts = int(now_dt.timestamp())
        captured_provider: list[str] = []

        async def fake_llm(*, chat_provider_id: str, prompt: str, system_prompt: str):
            captured_provider.append(chat_provider_id)
            return "LLM定制祝福：生日快乐呀！"

        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("qq_main", client)], llm_fn=fake_llm)
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "enable_auto_wish": True,
                    "channels": {"enable_group_wish": False, "enable_private_wish": True, "private_list_mode": "whitelist", "private_whitelist": ["1001"]},
                    "activity": {"enable_activity_filter": False},
                    "wish_content": {"mode": "llm", "llm_provider_id": "my_custom_openai", "llm_fallback_to_fixed": True},
                }
            )
        )
        self.storage.replace_friends("qq_main", [{"user_id": 1001, "nickname": "Bob", "remark": "鲍勃"}], now_ts)
        self.storage.update_user_profile("1001", birthday_month=12, birthday_day=21, now_ts=now_ts)

        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        res = await wisher.run_daily_wishes(now_dt=now_dt)
        self.assertEqual(res["sent_privates"], 1)
        self.assertEqual(captured_provider, ["my_custom_openai"])
        self.assertEqual(client.calls[0][1]["message"], [{"type": "text", "data": {"text": "LLM定制祝福：生日快乐呀！"}}])

        # Fallback to fixed template when LLM raises
        async def broken_llm(**_kwargs):
            raise RuntimeError("provider timeout")

        ctx2 = FakeContext([FakePlatformInst("qq_main", client)], llm_fn=broken_llm)
        wisher2 = BirthdayWisher(ctx2, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        client.calls.clear()
        res2 = await wisher2.run_daily_wishes(now_dt=datetime(2027, 12, 21, 9, 0, tzinfo=cfg.tzinfo))
        self.assertEqual(res2["sent_privates"], 1)
        self.assertIn("鲍勃", client.calls[0][1]["message"][0]["data"]["text"])

    async def test_scheduler_respects_auto_wish_switch_and_window(self):
        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        raw_cfg = FakeAstrBotConfig(
            {
                "enable_auto_wish": False,
                "schedule": {"wish_time": "09:00", "trigger_window_minutes": 30},
                "sync": {"enable_auto_sync": False},
            }
        )
        cfg = PluginConfig(raw_cfg)
        syncer = OneBotBirthdaySyncer(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        scheduler = BirthdayScheduler(config=cfg, storage=self.storage, syncer=syncer, wisher=wisher, logger=self.logger)

        # Disabled by default -> never triggers even inside window
        in_window = datetime(2026, 12, 21, 9, 10, tzinfo=cfg.tzinfo)
        self.assertTrue(is_within_trigger_window(in_window, cfg))
        r1 = await scheduler.tick_once(now_dt=in_window)
        self.assertFalse(r1["wish_triggered"])

        # Enabled but outside trigger window (11:00) -> does not misfire
        cfg.set_enable_auto_wish(True)
        out_window = datetime(2026, 12, 21, 11, 0, tzinfo=cfg.tzinfo)
        self.assertFalse(is_within_trigger_window(out_window, cfg))
        r2 = await scheduler.tick_once(now_dt=out_window)
        self.assertFalse(r2["wish_triggered"])

        # Enabled and inside window -> triggers and records last_scheduler_run diagnostics
        r3 = await scheduler.tick_once(now_dt=in_window)
        self.assertTrue(r3["wish_triggered"])
        self.assertIsNotNone(scheduler.get_status()["last_run"])

        # Midnight rollover window (wish_time=23:50, window=30m -> 00:10 next day still triggers)
        cfg_mid = PluginConfig(
            FakeAstrBotConfig(
                {
                    "enable_auto_wish": True,
                    "schedule": {"wish_time": "23：50", "trigger_window_minutes": 30},
                }
            )
        )
        self.assertEqual(cfg_mid.wish_time, "23:50")
        self.assertTrue(is_within_trigger_window(datetime(2026, 12, 22, 0, 10, tzinfo=cfg_mid.tzinfo), cfg_mid))

    async def test_single_platform_id_fallback_and_nonblocking_sync(self):
        # Data stored under old platform_id 'old_qq', but currently online adapter is 'new_qq'
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "enable_auto_wish": True,
                    "schedule": {"wish_time": "09:30", "trigger_window_minutes": 30, "send_interval_seconds": 0},
                    "channels": {"enable_group_wish": True, "group_list_mode": "whitelist", "group_whitelist": ["2001"]},
                    "activity": {"enable_activity_filter": True, "active_days": 10},
                }
            )
        )
        now_dt = datetime(2026, 12, 25, 9, 35, tzinfo=cfg.tzinfo)
        now_ts = int(now_dt.timestamp())
        self.storage.replace_groups("old_qq", [{"group_id": 2001, "group_name": "测试群", "member_count": 1}], now_ts)
        self.storage.replace_group_members(
            "old_qq",
            "2001",
            [{"user_id": 3014215221, "nickname": "Mikan_Aki", "card": "Mikan_Aki", "last_sent_time": now_ts - 86400}],
            now_ts,
        )
        self.storage.update_user_profile("3014215221", birthday_year=2003, birthday_month=12, birthday_day=25, now_ts=now_ts)

        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("new_qq", client)])
        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        summary = await wisher.run_daily_wishes(now_dt=now_dt)
        self.assertEqual(summary["sent_groups"], 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], "send_group_msg")

        # Soft OneBot failure envelope (status=failed / retcode!=0) MUST raise and NOT record wish_logs
        class SoftFailClient(FakeOneBotClient):
            async def call_action(self, action: str, **params):
                self.calls.append((action, params))
                return {"status": "failed", "retcode": 1200, "msg": "group send blocked", "data": None}

        fail_client = SoftFailClient()
        fail_ctx = FakeContext([FakePlatformInst("new_qq", fail_client)])
        fail_wisher = BirthdayWisher(fail_ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        res_fail = await fail_wisher.run_daily_wishes(
            now_dt=datetime(2027, 12, 25, 9, 35, tzinfo=cfg.tzinfo),
            activity_now_ts=now_ts,
        )
        self.assertEqual(res_fail["sent_groups"], 0)
        self.assertEqual(len(res_fail["errors"]), 1)
        self.assertIn("group send blocked", res_fail["errors"][0])
        self.assertFalse(
            self.storage.has_wished(
                platform_id="new_qq",
                wish_date="2027-12-25",
                channel_type="group",
                target_id="2001",
                user_id="3014215221",
            )
        )

    async def test_failure_notification_to_admins_and_dedup(self):
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "enable_auto_wish": True,
                    "schedule": {"wish_time": "09:30", "trigger_window_minutes": 30, "send_interval_seconds": 0},
                    "channels": {"enable_group_wish": True, "group_list_mode": "whitelist", "group_whitelist": ["2001"]},
                    "activity": {"enable_activity_filter": False},
                    "notifications": {
                        "notify_admin_on_failure": True,
                        "use_bot_admins": True,
                        "admin_qq_list": ["888888", "3511344816"],
                    },
                }
            )
        )
        self.assertTrue(cfg.notify_admin_on_failure)
        self.assertTrue(cfg.use_bot_admins)

        now_dt = datetime(2026, 12, 26, 9, 35, tzinfo=cfg.tzinfo)
        now_ts = int(now_dt.timestamp())
        self.storage.replace_groups("qq_main", [{"group_id": 2001, "group_name": "测试群", "member_count": 1}], now_ts)
        self.storage.replace_group_members(
            "qq_main",
            "2001",
            [{"user_id": 1001, "nickname": "Alice", "card": "阿丽丝", "last_sent_time": now_ts}],
            now_ts,
        )
        self.storage.update_user_profile("1001", birthday_month=12, birthday_day=26, now_ts=now_ts)

        class GroupFailClient(FakeOneBotClient):
            async def call_action(self, action: str, **params):
                self.calls.append((action, params))
                if action == "send_group_msg":
                    return {"status": "failed", "retcode": 1200, "msg": "muted in group", "data": None}
                return {"message_id": len(self.calls)}

        client = GroupFailClient()
        # Bot global admins include non-numeric "astrbot" + numeric QQ "3511344816" (duplicates with custom list)
        ctx = FakeContext([FakePlatformInst("qq_main", client)], admins_id=["astrbot", "3511344816"])
        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        self.assertEqual(wisher.resolve_admin_qq_targets(), ["3511344816", "888888"])

        res1 = await wisher.run_daily_wishes(now_dt=now_dt, trigger_source="auto")
        self.assertEqual(res1["sent_groups"], 0)
        self.assertEqual(res1["notified_admins"], ["3511344816", "888888"])
        priv_alerts = [p for act, p in client.calls if act == "send_private_msg"]
        self.assertEqual([p["user_id"] for p in priv_alerts], [3511344816, 888888])
        self.assertIn("muted in group", priv_alerts[0]["message"][0]["data"]["text"])

        # Same auto error on same day is deduplicated (no spam)
        client.calls.clear()
        res2 = await wisher.run_daily_wishes(now_dt=now_dt, trigger_source="auto")
        self.assertEqual(res2["notified_admins"], [])
        self.assertEqual([act for act, _ in client.calls if act == "send_private_msg"], [])

        # Disabled switch sends no alerts even on manual trigger
        cfg_off = PluginConfig(
            FakeAstrBotConfig(
                {
                    "channels": {"enable_group_wish": True, "group_list_mode": "whitelist", "group_whitelist": ["2001"]},
                    "activity": {"enable_activity_filter": False},
                    "notifications": {"notify_admin_on_failure": False},
                }
            )
        )
        client.calls.clear()
        wisher_off = BirthdayWisher(ctx, cfg_off, self.storage, self.logger, sleep_fn=_no_sleep)
        res3 = await wisher_off.run_daily_wishes(now_dt=now_dt, trigger_source="manual")
        self.assertEqual(res3["notified_admins"], [])
        self.assertEqual([act for act, _ in client.calls if act == "send_private_msg"], [])

    async def test_web_api_overview_manual_birthday_and_list_toggle(self):
        raw_cfg = FakeAstrBotConfig()
        cfg = PluginConfig(raw_cfg)
        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        syncer = OneBotBirthdaySyncer(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        api = BirthdayWebAPI(context=ctx, config=cfg, storage=self.storage, syncer=syncer, logger=self.logger)
        api.register_routes()
        self.assertGreaterEqual(len(ctx.registered_routes), 7)

        # Invalid date rejected with AstrBot standard error envelope
        bad = await api.handle_user_birthday({"user_id": "1001", "month": 2, "day": 30})
        self.assertEqual(bad["status_code"], 400)
        self.assertEqual(bad["body"]["status"], "error")

        # Valid manual birthday saved
        ok = await api.handle_user_birthday({"user_id": "1001", "year": 2001, "month": 12, "day": 21, "note": "朋友告知"})
        self.assertEqual(ok["body"]["status"], "ok")
        self.assertTrue(ok["body"]["data"]["saved"])
        self.storage.replace_friends("qq_main", [{"user_id": "1001", "nickname": "Alice", "remark": "小A"}])

        # List toggle persists and enforces whitelist/blacklist mutual exclusion
        t1 = await api.handle_lists_toggle({"list_key": "group_whitelist", "target_id": "2001", "present": True})
        self.assertEqual(t1["body"]["data"]["items"], ["2001"])
        t2 = await api.handle_lists_toggle({"list_key": "group_blacklist", "target_id": "2001", "present": True})
        self.assertEqual(t2["body"]["data"]["items"], ["2001"])
        self.assertEqual(cfg.group_whitelist, [])
        self.assertGreaterEqual(raw_cfg.save_count, 2)

        # Bridge SDK script MUST precede app.js in index.html so AstrBot rewrites it in place
        html_path = Path(__file__).resolve().parent.parent / "views" / "birthday-dashboard" / "index.html"
        html_text = html_path.read_text(encoding="utf-8")
        bridge_pos = html_text.find('/api/plugin/page/bridge-sdk.js')
        app_pos = html_text.find('./app.js')
        self.assertGreater(bridge_pos, 0)
        self.assertLess(bridge_pos, app_pos)

        # Overview reflects today birthday and month counts
        ov = build_dashboard_overview(
            config=cfg,
            storage=self.storage,
            sync_status=syncer.get_status(),
            now_dt=datetime(2026, 12, 21, 9, 0, tzinfo=cfg.tzinfo),
        )
        self.assertEqual(ov["stats"]["today_count"], 1)
        self.assertEqual(ov["month_counts"][11], 1)
        self.assertEqual(ov["today_birthdays"][0]["display_name"], "小A")

    async def test_manual_trigger_and_single_user_wish(self):
        raw_cfg = FakeAstrBotConfig(
            {
                "enable_auto_wish": False,  # Even when auto wish is OFF, manual trigger works
                "schedule": {"send_interval_seconds": 0},
                "channels": {
                    "enable_group_wish": True,
                    "group_list_mode": "whitelist",
                    "group_whitelist": ["2001"],
                    "enable_private_wish": False,
                },
                "activity": {"enable_activity_filter": False},
                "wish_content": {"mode": "fixed"},
            }
        )
        cfg = PluginConfig(raw_cfg)
        now_dt = datetime.now(cfg.tzinfo)
        today = now_dt.date()
        now_ts = int(now_dt.timestamp())

        client = FakeOneBotClient()
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        syncer = OneBotBirthdaySyncer(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        wisher = BirthdayWisher(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        api = BirthdayWebAPI(
            context=ctx,
            config=cfg,
            storage=self.storage,
            syncer=syncer,
            wisher=wisher,
            logger=self.logger,
        )
        api.register_routes()
        self.assertGreaterEqual(len(ctx.registered_routes), 9)

        self.storage.replace_groups("qq_main", [{"group_id": 2001, "group_name": "测试群", "member_count": 2}], now_ts)
        self.storage.replace_group_members(
            "qq_main",
            "2001",
            [
                {"user_id": 1001, "nickname": "Alice", "card": "小爱", "last_sent_time": now_ts},
                {"user_id": 1002, "nickname": "Bob", "card": "小博", "last_sent_time": now_ts},
            ],
            now_ts,
        )
        self.storage.replace_friends("qq_main", [{"user_id": 1002, "nickname": "Bob", "remark": "阿博"}], now_ts)
        self.storage.update_user_profile("1001", birthday_month=today.month, birthday_day=today.day, now_ts=now_ts)

        # 1. Dry-run preview does not send messages or write logs
        prev = await api.handle_wish_trigger({"dry_run": True, "force": False})
        self.assertEqual(prev["body"]["status"], "ok")
        self.assertTrue(prev["body"]["data"]["dry_run"])
        self.assertEqual(prev["body"]["data"]["sent_groups"], 1)
        self.assertEqual(len(prev["body"]["data"]["items"]), 1)
        self.assertEqual(client.calls, [])

        # 2. Real manual trigger sends once and records wish log
        sent = await api.handle_wish_trigger({"dry_run": False, "force": False})
        self.assertEqual(sent["body"]["data"]["sent_groups"], 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], "send_group_msg")

        # 3. Second non-force trigger skips already wished today
        sent2 = await api.handle_wish_trigger({"dry_run": False, "force": False})
        self.assertEqual(sent2["body"]["data"]["sent_groups"], 0)
        self.assertEqual(len(client.calls), 1)

        # 4. Force trigger resends ignoring today's dedup log
        forced = await api.handle_wish_trigger({"dry_run": False, "force": True})
        self.assertEqual(forced["body"]["data"]["sent_groups"], 1)
        self.assertEqual(len(client.calls), 2)

        # 5. Manual wish to a specific user (even without stored birthday) - preview then send
        u_prev = await api.handle_wish_user({"user_id": "1002", "channel": "private", "dry_run": True})
        self.assertEqual(u_prev["body"]["status"], "ok")
        self.assertTrue(u_prev["body"]["data"]["dry_run"])
        self.assertIn("阿博", u_prev["body"]["data"]["message"])
        self.assertEqual(len(client.calls), 2)

        u_send = await api.handle_wish_user({"user_id": "1002", "channel": "private", "dry_run": False})
        self.assertEqual(u_send["body"]["status"], "ok")
        self.assertTrue(u_send["body"]["data"]["sent"])
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(client.calls[-1][0], "send_private_msg")
        self.assertEqual(client.calls[-1][1]["user_id"], 1002)

    async def test_virtual_device_friends_filtered_and_group_card_exposed(self):
        # NTQQ virtual dataline devices (0x7E000001..0x7E000003) are filtered
        self.assertTrue(is_virtual_friend_account("2113929217", "我的电脑"))
        self.assertTrue(is_virtual_friend_account("2113929218", "我的手机"))
        self.assertTrue(is_virtual_friend_account("2113929219", "我的Pad"))
        self.assertTrue(is_virtual_friend_account("2854196310", "Q群管家"))
        # Real user who happens to share that numeric QQ ID with a real nickname is NOT blocked
        self.assertFalse(is_virtual_friend_account("2113929217", "普通群友"))

        client = FakeOneBotClient(
            friends=[
                {"user_id": 2113929217, "nickname": "我的电脑", "remark": ""},
                {"user_id": 2113929218, "nickname": "我的手机", "remark": ""},
                {"user_id": 2113929219, "nickname": "我的Pad", "remark": ""},
                {"user_id": 1001, "nickname": "RealFriend", "remark": "好朋友"},
            ],
            groups=[{"group_id": 2001, "group_name": "测试群", "member_count": 2}],
            group_members={
                "2001": [
                    {"user_id": 1001, "nickname": "RealFriend", "card": "群里的昵称", "last_sent_time": 1798200000},
                    {"user_id": 2854196310, "nickname": "Q群管家", "card": "", "last_sent_time": 1798200000},
                ]
            },
            profiles={"1001": {"user_id": 1001, "nickname": "RealFriend", "birthday_month": 5, "birthday_day": 1}},
        )
        ctx = FakeContext([FakePlatformInst("qq_main", client)])
        cfg = PluginConfig(
            FakeAstrBotConfig(
                {
                    "channels": {
                        "group_list_mode": "whitelist",
                        "group_whitelist": ["2001"],
                        "private_list_mode": "all",
                    },
                    "sync": {"request_delay_ms": 0},
                }
            )
        )
        syncer = OneBotBirthdaySyncer(ctx, cfg, self.storage, self.logger, sleep_fn=_no_sleep)
        await syncer.sync_all(force=False)

        # Virtual devices never queried via get_stranger_info and never stored in friends
        queried_uids = [str(p["user_id"]) for act, p in client.calls if act == "get_stranger_info"]
        self.assertEqual(queried_uids, ["1001"])
        self.assertEqual([f["user_id"] for f in self.storage.list_friends()], ["1001"])

        # Even if legacy virtual friends existed in DB, overview filters them out and exposes group card
        self.storage.replace_friends(
            "qq_main",
            [
                {"user_id": 2113929217, "nickname": "我的电脑", "remark": ""},
                {"user_id": 1001, "nickname": "RealFriend", "remark": "好朋友"},
            ],
        )
        ov = build_dashboard_overview(
            config=cfg,
            storage=self.storage,
            sync_status=syncer.get_status(),
            now_dt=datetime(2026, 12, 26, 9, 0, tzinfo=cfg.tzinfo),
        )
        self.assertEqual([c["user_id"] for c in ov["contacts"]], ["1001"])
        c0 = ov["contacts"][0]
        self.assertEqual(c0["nickname"], "RealFriend")
        self.assertEqual(c0["card"], "群里的昵称")
        self.assertEqual(c0["groups"][0]["card"], "群里的昵称")


if __name__ == "__main__":
    unittest.main()
