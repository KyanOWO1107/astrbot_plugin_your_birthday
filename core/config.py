"""Typed configuration accessor and mutator backed by AstrBotConfig."""

from __future__ import annotations

from datetime import timezone, timedelta
from typing import Any, MutableMapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_FIXED_SINGLE = [
    "🎂 祝 {display_name} 生日快乐！{age_hint}愿新的一岁平安喜乐，万事顺意，每天都有好心情✨",
    "🎉 今天是 {display_name} 的生日！祝你生日快乐，岁岁常欢愉，年年皆胜意🎈",
    "🌟 Happy Birthday to {display_name}！愿你新的一岁所遇皆温柔，所行皆坦途🎂",
]

DEFAULT_FIXED_GROUP_MULTI = [
    "🎂🎉 今天群里一共有 {count} 位寿星过生日！祝 {names_list} 生日快乐，愿大家新的一岁平安顺遂、开心常伴✨",
    "🎈✨ 双倍甚至多倍的快乐！今天是 {names_list} 的生日，祝各位寿星生日快乐，万事胜意🎂",
]

DEFAULT_LLM_SYSTEM_PROMPT = (
    "你是一位温暖、真诚、略带俏皮感的群友/好友，擅长用自然不油腻的中文送上生日祝福。"
    "回复请直接输出祝福正文，不要包含解释、前缀或引号，控制在 80 字以内。"
)

DEFAULT_LLM_USER_SINGLE = (
    "今天是 {display_name} 的生日（{birthday_text}{age_hint}{zodiac_hint}），发送场景：{scene_desc}。"
    "请为 TA 写一段真诚自然的中文生日祝福，不要生硬提及系统或数据库。"
)

DEFAULT_LLM_USER_GROUP_MULTI = (
    "今天群「{group_name}」里有 {count} 位群友同时过生日，分别是：{names_list}（详细：{members_summary}）。"
    "请写一段欢快温暖的群聊合并生日祝福，用一条消息同时向大家送上祝贺，不需要使用 @ 符号，控制在 120 字以内。"
)


def normalize_id_list(raw: Any) -> list[str]:
    """Normalize a list of QQ/group IDs into deduplicated trimmed strings."""
    if raw is None:
        return []
    if isinstance(raw, (str, int)):
        raw_items = [raw]
    elif isinstance(raw, (list, tuple, set)):
        raw_items = list(raw)
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        text = str(item).strip()
        if not text:
            continue
        # Support comma / Chinese comma / newline separated entries pasted into a single field
        for part in text.replace("，", ",").replace("\r", "\n").replace("\n", ",").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def normalize_str_list(raw: Any, fallback: list[str]) -> list[str]:
    """Normalize a list of non-empty strings, falling back when empty."""
    if not isinstance(raw, list):
        return list(fallback)
    items = [str(item).strip() for item in raw if str(item).strip()]
    return items if items else list(fallback)


def parse_hhmm(value: Any, default: tuple[int, int] = (9, 0)) -> tuple[int, int]:
    """Parse HH:MM time string safely (accepting full-width Chinese colon)."""
    text = str(value or "").strip().replace("：", ":")
    parts = text.split(":")
    if len(parts) != 2:
        return default
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return default
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return default


def resolve_timezone(tz_name: str):
    """Resolve an IANA timezone name with graceful fallback on Windows without tzdata."""
    name = (tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name in {"Asia/Shanghai", "Asia/Chongqing", "Asia/Hong_Kong", "Asia/Taipei", "PRC"}:
            return timezone(timedelta(hours=8), name=name)
        if name.upper() == "UTC":
            return timezone.utc
        return timezone(timedelta(hours=8), name="UTC+8")


class PluginConfig:
    """Thin wrapper around AstrBotConfig (or a plain dict in tests)."""

    def __init__(self, raw: MutableMapping[str, Any]):
        self._raw = raw

    def _section(self, name: str) -> MutableMapping[str, Any]:
        section = self._raw.get(name)
        if not isinstance(section, MutableMapping):
            section = {}
            self._raw[name] = section
        return section

    def save(self) -> None:
        save_fn = getattr(self._raw, "save_config", None)
        if callable(save_fn):
            save_fn()

    # ---- Top-level ----
    @property
    def enable_auto_wish(self) -> bool:
        return bool(self._raw.get("enable_auto_wish", False))

    def set_enable_auto_wish(self, enabled: bool) -> None:
        self._raw["enable_auto_wish"] = bool(enabled)
        self.save()

    # ---- Schedule ----
    @property
    def wish_time(self) -> str:
        hour, minute = parse_hhmm(self._section("schedule").get("wish_time", "09:00"))
        return f"{hour:02d}:{minute:02d}"

    @property
    def wish_time_tuple(self) -> tuple[int, int]:
        return parse_hhmm(self._section("schedule").get("wish_time", "09:00"))

    @property
    def timezone_name(self) -> str:
        return str(self._section("schedule").get("timezone", "Asia/Shanghai") or "Asia/Shanghai").strip()

    @property
    def tzinfo(self):
        return resolve_timezone(self.timezone_name)

    @property
    def trigger_window_minutes(self) -> int:
        try:
            val = int(self._section("schedule").get("trigger_window_minutes", 30))
            return max(0, val)
        except (TypeError, ValueError):
            return 30

    @property
    def send_interval_seconds(self) -> float:
        try:
            val = float(self._section("schedule").get("send_interval_seconds", 2.5))
            return max(0.0, val)
        except (TypeError, ValueError):
            return 2.5

    @property
    def leap_day_policy(self) -> str:
        val = str(self._section("schedule").get("leap_day_policy", "feb_28")).strip()
        return val if val in {"feb_28", "mar_01", "skip"} else "feb_28"

    # ---- Channels & Lists ----
    @property
    def enable_group_wish(self) -> bool:
        return bool(self._section("channels").get("enable_group_wish", True))

    @property
    def group_list_mode(self) -> str:
        val = str(self._section("channels").get("group_list_mode", "whitelist")).strip()
        return val if val in {"whitelist", "blacklist", "all"} else "whitelist"

    @property
    def group_whitelist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("group_whitelist", []))

    @property
    def group_blacklist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("group_blacklist", []))

    @property
    def group_at_single_user(self) -> bool:
        return bool(self._section("channels").get("group_at_single_user", False))

    @property
    def enable_private_wish(self) -> bool:
        return bool(self._section("channels").get("enable_private_wish", False))

    @property
    def private_list_mode(self) -> str:
        return str(self._section("channels").get("private_list_mode", "whitelist")).strip() or "whitelist"

    @property
    def private_whitelist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("private_whitelist", []))

    @property
    def private_blacklist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("private_blacklist", []))

    @property
    def user_whitelist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("user_whitelist", []))

    @property
    def user_blacklist(self) -> list[str]:
        return normalize_id_list(self._section("channels").get("user_blacklist", []))

    # ---- Activity ----
    @property
    def enable_activity_filter(self) -> bool:
        return bool(self._section("activity").get("enable_activity_filter", True))

    @property
    def active_days(self) -> int:
        try:
            return max(1, int(self._section("activity").get("active_days", 30)))
        except (TypeError, ValueError):
            return 30

    @property
    def whitelist_bypass_activity(self) -> bool:
        return bool(self._section("activity").get("whitelist_bypass_activity", True))

    # ---- Wish Content ----
    @property
    def wish_mode(self) -> str:
        val = str(self._section("wish_content").get("mode", "fixed")).strip()
        return val if val in {"fixed", "llm"} else "fixed"

    @property
    def llm_provider_id(self) -> str:
        return str(self._section("wish_content").get("llm_provider_id", "") or "").strip()

    @property
    def llm_system_prompt(self) -> str:
        return str(
            self._section("wish_content").get("llm_system_prompt", DEFAULT_LLM_SYSTEM_PROMPT)
            or DEFAULT_LLM_SYSTEM_PROMPT
        )

    @property
    def llm_user_prompt_single(self) -> str:
        return str(
            self._section("wish_content").get("llm_user_prompt_single", DEFAULT_LLM_USER_SINGLE)
            or DEFAULT_LLM_USER_SINGLE
        )

    @property
    def llm_user_prompt_group_multi(self) -> str:
        return str(
            self._section("wish_content").get("llm_user_prompt_group_multi", DEFAULT_LLM_USER_GROUP_MULTI)
            or DEFAULT_LLM_USER_GROUP_MULTI
        )

    @property
    def llm_fallback_to_fixed(self) -> bool:
        return bool(self._section("wish_content").get("llm_fallback_to_fixed", True))

    @property
    def fixed_templates_single(self) -> list[str]:
        return normalize_str_list(
            self._section("wish_content").get("fixed_templates_single"),
            DEFAULT_FIXED_SINGLE,
        )

    @property
    def fixed_templates_group_multi(self) -> list[str]:
        return normalize_str_list(
            self._section("wish_content").get("fixed_templates_group_multi"),
            DEFAULT_FIXED_GROUP_MULTI,
        )

    # ---- Sync ----
    @property
    def platform_id(self) -> str:
        return str(self._section("sync").get("platform_id", "") or "").strip()

    @property
    def respect_whitelist_on_sync(self) -> bool:
        return bool(self._section("sync").get("respect_whitelist_on_sync", True))

    @property
    def enable_auto_sync(self) -> bool:
        return bool(self._section("sync").get("enable_auto_sync", True))

    @property
    def sync_interval_hours(self) -> int:
        try:
            return max(1, int(self._section("sync").get("sync_interval_hours", 24)))
        except (TypeError, ValueError):
            return 24

    @property
    def profile_cache_days(self) -> int:
        try:
            return max(0, int(self._section("sync").get("profile_cache_days", 7)))
        except (TypeError, ValueError):
            return 7

    @property
    def request_delay_ms(self) -> int:
        try:
            return max(0, int(self._section("sync").get("request_delay_ms", 400)))
        except (TypeError, ValueError):
            return 400

    # ---- Notifications ----
    @property
    def notify_admin_on_failure(self) -> bool:
        return bool(self._section("notifications").get("notify_admin_on_failure", True))

    @property
    def use_bot_admins(self) -> bool:
        return bool(self._section("notifications").get("use_bot_admins", True))

    @property
    def admin_qq_list(self) -> list[str]:
        return normalize_id_list(self._section("notifications").get("admin_qq_list", []))

    # ---- Safe mutations for WebUI ----
    def update_list_membership(self, list_key: str, target_id: str, present: bool) -> list[str]:
        """Add or remove an ID in a channels list and persist immediately."""
        allowed_keys = {
            "group_whitelist",
            "group_blacklist",
            "private_whitelist",
            "private_blacklist",
            "user_whitelist",
            "user_blacklist",
        }
        if list_key not in allowed_keys:
            raise ValueError(f"Unsupported list key: {list_key}")
        tid = str(target_id).strip()
        if not tid:
            raise ValueError("Target ID cannot be empty")

        channels = self._section("channels")
        items = normalize_id_list(channels.get(list_key, []))
        if present:
            if tid not in items:
                items.append(tid)
            # Keep opposite list mutually exclusive for the same scope.
            opposite = {
                "group_whitelist": "group_blacklist",
                "group_blacklist": "group_whitelist",
                "private_whitelist": "private_blacklist",
                "private_blacklist": "private_whitelist",
                "user_whitelist": "user_blacklist",
                "user_blacklist": "user_whitelist",
            }[list_key]
            opp_items = [x for x in normalize_id_list(channels.get(opposite, [])) if x != tid]
            channels[opposite] = opp_items
        else:
            items = [x for x in items if x != tid]

        channels[list_key] = items
        self.save()
        return items

    def summary_dict(self) -> dict[str, Any]:
        """Return safe read-only summary for WebUI display."""
        return {
            "enable_auto_wish": self.enable_auto_wish,
            "wish_time": self.wish_time,
            "timezone": self.timezone_name,
            "trigger_window_minutes": self.trigger_window_minutes,
            "leap_day_policy": self.leap_day_policy,
            "enable_group_wish": self.enable_group_wish,
            "group_list_mode": self.group_list_mode,
            "group_whitelist": self.group_whitelist,
            "group_blacklist": self.group_blacklist,
            "group_at_single_user": self.group_at_single_user,
            "enable_private_wish": self.enable_private_wish,
            "private_list_mode": self.private_list_mode,
            "private_whitelist": self.private_whitelist,
            "private_blacklist": self.private_blacklist,
            "user_whitelist": self.user_whitelist,
            "user_blacklist": self.user_blacklist,
            "enable_activity_filter": self.enable_activity_filter,
            "active_days": self.active_days,
            "whitelist_bypass_activity": self.whitelist_bypass_activity,
            "wish_mode": self.wish_mode,
            "llm_provider_id": self.llm_provider_id,
            "respect_whitelist_on_sync": self.respect_whitelist_on_sync,
            "enable_auto_sync": self.enable_auto_sync,
            "sync_interval_hours": self.sync_interval_hours,
            "profile_cache_days": self.profile_cache_days,
            "notify_admin_on_failure": self.notify_admin_on_failure,
            "use_bot_admins": self.use_bot_admins,
            "admin_qq_list": self.admin_qq_list,
        }
