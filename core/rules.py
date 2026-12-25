"""Birthday date calculations, zodiac signs, allow/block lists, and activity rules."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .config import PluginConfig


ZODIAC_RANGES: list[tuple[int, int, str]] = [
    (1, 20, "摩羯座"),
    (2, 19, "水瓶座"),
    (3, 21, "双鱼座"),
    (4, 20, "白羊座"),
    (5, 21, "金牛座"),
    (6, 22, "双子座"),
    (7, 23, "巨蟹座"),
    (8, 23, "狮子座"),
    (9, 23, "处女座"),
    (10, 24, "天秤座"),
    (11, 23, "天蝎座"),
    (12, 22, "射手座"),
    (12, 32, "摩羯座"),
]

# NTQQ / OneBot virtual dataline device UINs (0x7E000001..0x7E00000F) and built-in system accounts
VIRTUAL_DATALINE_UIN_MIN = 0x7E000001  # 2113929217 (我的电脑)
VIRTUAL_DATALINE_UIN_MAX = 0x7E00000F  # 2113929231
VIRTUAL_DATALINE_NAMES = frozenset(
    {
        "我的电脑",
        "我的手机",
        "我的pad",
        "我的平板",
        "我的ipad",
        "我的android",
        "我的iphone",
        "我的mac",
        "文件传输助手",
        "my computer",
        "my phone",
        "my pad",
        "my ipad",
    }
)
SYSTEM_ACCOUNT_UINS = frozenset(
    {
        "10000",       # QQ 系统消息
        "1000000",     # QQ 系统号
        "66600000",    # 旧版数据线 / 文件传输助手
        "2854196310",  # Q 群管家
    }
)


def is_system_qq_account(user_id: str) -> bool:
    """Return True for built-in non-human QQ system accounts (e.g. Q群管家)."""
    uid = str(user_id or "").strip()
    return not uid or uid in SYSTEM_ACCOUNT_UINS


def is_virtual_friend_account(user_id: str, nickname: str = "", remark: str = "") -> bool:
    """Return True if a friend-list entry is an NTQQ virtual device session or system account.

    Dataline UINs (0x7E000001..0x7E00000F) overlap with real 10-digit QQ numbers, so we require
    BOTH the virtual UIN range AND a known device-session name to avoid false positives on real users.
    """
    uid = str(user_id or "").strip()
    if is_system_qq_account(uid):
        return True
    if uid.isdigit():
        num = int(uid)
        if VIRTUAL_DATALINE_UIN_MIN <= num <= VIRTUAL_DATALINE_UIN_MAX:
            names = {
                str(nickname or "").strip().lower(),
                str(remark or "").strip().lower(),
            }
            if names & VIRTUAL_DATALINE_NAMES:
                return True
    return False


@dataclass(frozen=True)
class EffectiveBirthday:
    year: int
    month: int
    day: int
    source: str  # "manual" | "onebot"


def is_valid_month_day(month: int, day: int) -> bool:
    if not (1 <= month <= 12):
        return False
    # Allow Feb 29 regardless of year.
    max_day = calendar.monthrange(2024, month)[1]
    return 1 <= day <= max_day


def extract_effective_birthday(record: dict[str, Any]) -> EffectiveBirthday | None:
    """Return manual override birthday if present and valid, else OneBot birthday."""
    m_month = int(record.get("manual_month") or 0)
    m_day = int(record.get("manual_day") or 0)
    m_year = int(record.get("manual_year") or 0)
    if is_valid_month_day(m_month, m_day):
        return EffectiveBirthday(year=m_year if m_year >= 1900 else 0, month=m_month, day=m_day, source="manual")

    b_month = int(record.get("birthday_month") or 0)
    b_day = int(record.get("birthday_day") or 0)
    b_year = int(record.get("birthday_year") or 0)
    if is_valid_month_day(b_month, b_day):
        return EffectiveBirthday(year=b_year if b_year >= 1900 else 0, month=b_month, day=b_day, source="onebot")

    return None


def resolve_birthday_for_year(month: int, day: int, year: int, leap_day_policy: str = "feb_28") -> date | None:
    """Resolve (month, day) into a concrete date in `year`, applying leap-day rules."""
    if not is_valid_month_day(month, day):
        return None
    if month == 2 and day == 29 and not calendar.isleap(year):
        if leap_day_policy == "mar_01":
            return date(year, 3, 1)
        if leap_day_policy == "skip":
            return None
        return date(year, 2, 28)
    return date(year, month, day)


def is_birthday_on_date(month: int, day: int, target_date: date, leap_day_policy: str = "feb_28") -> bool:
    resolved = resolve_birthday_for_year(month, day, target_date.year, leap_day_policy)
    return resolved == target_date


def next_birthday_date(month: int, day: int, today: date, leap_day_policy: str = "feb_28") -> date | None:
    """Find the next occurrence of a birthday on or after `today`."""
    if not is_valid_month_day(month, day):
        return None
    for offset in range(0, 9):
        candidate = resolve_birthday_for_year(month, day, today.year + offset, leap_day_policy)
        if candidate is not None and candidate >= today:
            return candidate
    return None


def days_until_next_birthday(month: int, day: int, today: date, leap_day_policy: str = "feb_28") -> int | None:
    nxt = next_birthday_date(month, day, today, leap_day_policy)
    if nxt is None:
        return None
    return (nxt - today).days


def compute_turning_age(birth_year: int, target_date: date) -> int | None:
    """Compute turning age on target_date if a realistic birth_year is provided."""
    if not birth_year or birth_year < 1900 or birth_year > target_date.year:
        return None
    age = target_date.year - birth_year
    return age if 1 <= age <= 130 else None


def get_zodiac_sign(month: int, day: int) -> str:
    if not is_valid_month_day(month, day):
        return ""
    for m, cutoff, name in ZODIAC_RANGES:
        if (month, day) < (m, cutoff):
            return name
    return "摩羯座"


def format_birthday_text(month: int, day: int, year: int = 0) -> str:
    if not is_valid_month_day(month, day):
        return ""
    if year and year >= 1900:
        return f"{year}年{month}月{day}日"
    return f"{month}月{day}日"


# ---- Allow / Block List Rules ----
def is_user_globally_blocked(user_id: str, config: PluginConfig) -> bool:
    return str(user_id).strip() in set(config.user_blacklist)


def is_user_globally_whitelisted(user_id: str, config: PluginConfig) -> bool:
    return str(user_id).strip() in set(config.user_whitelist)


def is_group_allowed(group_id: str, config: PluginConfig) -> bool:
    gid = str(group_id).strip()
    mode = config.group_list_mode
    if mode == "whitelist":
        return gid in set(config.group_whitelist)
    if mode == "blacklist":
        return gid not in set(config.group_blacklist)
    return True


def is_private_allowed(user_id: str, config: PluginConfig) -> bool:
    uid = str(user_id).strip()
    if is_user_globally_blocked(uid, config):
        return False
    mode = config.private_list_mode
    if mode == "whitelist":
        return uid in set(config.private_whitelist) or uid in set(config.user_whitelist)
    if mode == "blacklist":
        return uid not in set(config.private_blacklist)
    return True


def should_sync_group_members(group_id: str, config: PluginConfig) -> bool:
    """Decide whether to fetch group_member_list & member profiles for a group."""
    gid = str(group_id).strip()
    if not config.respect_whitelist_on_sync:
        return True
    mode = config.group_list_mode
    if mode == "whitelist":
        return gid in set(config.group_whitelist)
    if mode == "blacklist":
        return gid not in set(config.group_blacklist)
    return True


def should_sync_friend_profile(user_id: str, config: PluginConfig) -> bool:
    """Decide whether to fetch get_stranger_info for a friend."""
    uid = str(user_id).strip()
    if is_user_globally_blocked(uid, config):
        return False
    if not config.respect_whitelist_on_sync:
        return True
    mode = config.private_list_mode
    if mode == "whitelist":
        return uid in set(config.private_whitelist) or uid in set(config.user_whitelist)
    if mode == "blacklist":
        return uid not in set(config.private_blacklist)
    return True


# ---- Activity Rules ----
def normalize_unix_ts(ts: Any) -> int:
    """Normalize unix timestamp to seconds (handles millisecond timestamps)."""
    try:
        val = int(ts or 0)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    if val > 10_000_000_000:
        return val // 1000
    return val


def compute_group_member_last_active(last_sent_time: int, local_last_active: int) -> int:
    return max(normalize_unix_ts(last_sent_time), normalize_unix_ts(local_last_active))


def compute_friend_last_active(
    last_private_active: int,
    last_any_active: int,
    max_group_last_sent_time: int,
) -> int:
    return max(
        normalize_unix_ts(last_private_active),
        normalize_unix_ts(last_any_active),
        normalize_unix_ts(max_group_last_sent_time),
    )


def is_recently_active(last_active_ts: int, now_ts: int, active_days: int) -> bool:
    ts = normalize_unix_ts(last_active_ts)
    if ts <= 0:
        return False
    threshold = now_ts - max(1, int(active_days)) * 86400
    return ts >= threshold


def check_activity_pass(user_id: str, last_active_ts: int, now_ts: int, config: PluginConfig) -> tuple[bool, str]:
    if not config.enable_activity_filter:
        return True, "activity_filter_off"
    if config.whitelist_bypass_activity and is_user_globally_whitelisted(user_id, config):
        return True, "whitelist_bypass"
    if is_recently_active(last_active_ts, now_ts, config.active_days):
        return True, "recently_active"
    return False, "inactive"


def resolve_trigger_window_date(now_dt: datetime, config: PluginConfig) -> date | None:
    """Return the wish date if now_dt falls inside the daily trigger window (supports midnight rollover)."""
    target_hour, target_minute = config.wish_time_tuple
    window_minutes = config.trigger_window_minutes

    today_target = now_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    delta_today = (now_dt - today_target).total_seconds()
    if delta_today >= 0:
        if window_minutes <= 0 or delta_today <= window_minutes * 60:
            return now_dt.date()

    # Handle trigger windows crossing midnight (e.g. wish_time=23:50, window=30m, now=00:10)
    if window_minutes > 0:
        yesterday_target = today_target - timedelta(days=1)
        delta_yesterday = (now_dt - yesterday_target).total_seconds()
        if 0 <= delta_yesterday <= window_minutes * 60:
            return yesterday_target.date()

    return None


def is_within_trigger_window(now_dt: datetime, config: PluginConfig) -> bool:
    """Return True if now_dt is inside the configured trigger window."""
    return resolve_trigger_window_date(now_dt, config) is not None
