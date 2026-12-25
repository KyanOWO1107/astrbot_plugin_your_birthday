"""OneBot v11 (aiocqhttp) adapter discovery and rate-limited birthday profile sync."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable

from .config import PluginConfig
from .rules import (
    is_system_qq_account,
    is_user_globally_blocked,
    is_virtual_friend_account,
    should_sync_friend_profile,
    should_sync_group_members,
)
from .storage import BirthdayStorage


@dataclass
class SyncState:
    running: bool = False
    phase: str = "idle"
    message: str = "尚未同步"
    started_at: int = 0
    finished_at: int = 0
    platforms_total: int = 0
    groups_discovered: int = 0
    groups_synced: int = 0
    friends_discovered: int = 0
    profiles_total: int = 0
    profiles_done: int = 0
    profiles_skipped_cached: int = 0
    profiles_failed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["progress_pct"] = (
            round(self.profiles_done * 100 / self.profiles_total, 1)
            if self.profiles_total > 0
            else (100.0 if not self.running and self.finished_at > 0 else 0.0)
        )
        return data


def parse_birthday_from_stranger_info(info: dict[str, Any]) -> tuple[int, int, int]:
    """Parse (year, month, day) from SnowLuma / NapCat / LLOneBot get_stranger_info payload."""
    if not isinstance(info, dict):
        return 0, 0, 0

    def _to_int(val: Any) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    year = _to_int(info.get("birthday_year"))
    month = _to_int(info.get("birthday_month"))
    day = _to_int(info.get("birthday_day"))
    if month and day:
        return (year if year >= 1900 else 0), month, day

    # Fallback: some OneBot implementations expose a nested dict or ISO string under "birthday"
    bday = info.get("birthday")
    if isinstance(bday, dict):
        year = _to_int(bday.get("year"))
        month = _to_int(bday.get("month"))
        day = _to_int(bday.get("day"))
        if month and day:
            return (year if year >= 1900 else 0), month, day
    elif isinstance(bday, str):
        m = re.match(r"^\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*$", bday)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return (y if y >= 1900 else 0), mo, d
        m2 = re.match(r"^\s*(\d{1,2})[-/.](\d{1,2})\s*$", bday)
        if m2:
            return 0, int(m2.group(1)), int(m2.group(2))

    return 0, 0, 0


async def call_onebot_action(client: Any, action: str, *, timeout: float = 25.0, **params: Any) -> Any:
    """Invoke a OneBot v11 action across aiocqhttp client variants with timeout protection."""
    api = getattr(client, "api", None)
    if api is not None and callable(getattr(api, "call_action", None)):
        coro = api.call_action(action, **params)
    elif callable(getattr(client, "call_action", None)):
        coro = client.call_action(action, **params)
    else:
        raise RuntimeError("OneBot client does not expose call_action")

    if timeout and timeout > 0:
        res = await asyncio.wait_for(coro, timeout=timeout)
    else:
        res = await coro

    # Validate & unwrap standard OneBot envelope if returned raw
    if isinstance(res, dict) and ("retcode" in res or "status" in res):
        status = str(res.get("status", "") or "").lower()
        retcode = res.get("retcode")
        if status == "failed" or (retcode is not None and retcode != 0):
            err_msg = res.get("wording") or res.get("message") or res.get("msg") or str(res)
            raise RuntimeError(f"OneBot {action} 失败 (status={status or 'unknown'}, retcode={retcode}): {err_msg}")
        if "data" in res:
            return res["data"]
    return res


def discover_onebot_platforms(context: Any, configured_platform_id: str = "") -> list[tuple[str, Any]]:
    """Find active aiocqhttp / OneBot v11 platform adapters from AstrBot Context."""
    found: list[tuple[str, Any]] = []
    seen_ids: set[str] = set()

    def _try_add(inst: Any) -> None:
        if inst is None:
            return
        meta = inst.meta() if callable(getattr(inst, "meta", None)) else getattr(inst, "metadata", None)
        pname = str(getattr(meta, "name", "") or "").lower()
        pid = str(getattr(meta, "id", "") or pname or id(inst))
        if configured_platform_id and pid != configured_platform_id:
            return
        if pid in seen_ids:
            return
        client = inst.get_client() if callable(getattr(inst, "get_client", None)) else getattr(inst, "bot", None)
        if client is None:
            return
        is_onebot = (
            pname in {"aiocqhttp", "onebot", "onebot_v11", "qq_onebot"}
            or hasattr(client, "call_action")
            or hasattr(getattr(client, "api", None), "call_action")
        )
        if is_onebot:
            seen_ids.add(pid)
            found.append((pid, client))

    if configured_platform_id and callable(getattr(context, "get_platform_inst", None)):
        try:
            _try_add(context.get_platform_inst(configured_platform_id))
        except Exception:
            pass

    pm = getattr(context, "platform_manager", None)
    if pm is not None:
        insts = pm.get_insts() if callable(getattr(pm, "get_insts", None)) else getattr(pm, "platform_insts", [])
        for inst in insts or []:
            _try_add(inst)

    return found


class OneBotBirthdaySyncer:
    """Rate-limited, whitelist-aware OneBot birthday profile synchronizer."""

    def __init__(
        self,
        context: Any,
        config: PluginConfig,
        storage: BirthdayStorage,
        logger: Any,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.context = context
        self.config = config
        self.storage = storage
        self.logger = logger
        self._sleep = sleep_fn
        self._lock = asyncio.Lock()
        self.state = SyncState()

        last_summary = self.storage.get_meta("last_sync_summary")
        if isinstance(last_summary, dict):
            for key, value in last_summary.items():
                if hasattr(self.state, key) and key != "running":
                    setattr(self.state, key, value)

    def get_status(self) -> dict[str, Any]:
        return self.state.to_dict()

    async def sync_all(self, *, force: bool = False, scope_group_id: str = "") -> dict[str, Any]:
        """Synchronize friends, groups, members, and birthday profiles.

        - Always fetches lightweight group_list & friend_list so WebUI can pick allow/block lists.
        - Respects whitelist on sync: in whitelist mode, only fetches members for whitelisted groups
          and profiles for whitelisted friends/group members.
        """
        if self._lock.locked():
            return {"started": False, "reason": "already_running", "status": self.get_status()}

        async with self._lock:
            now_ts = int(time.time())
            self.state = SyncState(
                running=True,
                phase="discovering",
                message="正在发现 OneBot 平台实例...",
                started_at=now_ts,
            )

            platforms = discover_onebot_platforms(self.context, self.config.platform_id)
            self.state.platforms_total = len(platforms)
            if not platforms:
                self.state.running = False
                self.state.phase = "error"
                self.state.finished_at = int(time.time())
                self.state.message = "未找到在线的 OneBot (aiocqhttp) 平台实例"
                self.state.errors.append(self.state.message)
                return {"started": True, "status": self.get_status()}

            # Map user_id -> client so we query each unique user_id at most once per sync.
            candidate_users: dict[str, Any] = {}

            for pid, client in platforms:
                # 1. Lightweight friend list
                if not scope_group_id:
                    self.state.phase = "friends"
                    self.state.message = f"[{pid}] 正在获取好友列表..."
                    try:
                        friends_raw = await call_onebot_action(client, "get_friend_list")
                        friends_all = friends_raw if isinstance(friends_raw, list) else []
                        friends = [
                            item
                            for item in friends_all
                            if isinstance(item, dict)
                            and not is_virtual_friend_account(
                                str(item.get("user_id", "")),
                                str(item.get("nickname", "") or ""),
                                str(item.get("remark", "") or ""),
                            )
                        ]
                        self.storage.replace_friends(pid, friends, now_ts=now_ts)
                        self.state.friends_discovered += len(friends)
                        for item in friends:
                            uid = str(item.get("user_id", "")).strip()
                            if uid and should_sync_friend_profile(uid, self.config):
                                candidate_users.setdefault(uid, client)
                    except Exception as exc:
                        err = f"[{pid}] 获取好友列表失败: {exc}"
                        self.logger.warning(err)
                        self.state.errors.append(err)

                # 2. Lightweight group list
                self.state.phase = "groups"
                self.state.message = f"[{pid}] 正在获取群列表..."
                groups: list[dict[str, Any]] = []
                try:
                    groups_raw = await call_onebot_action(client, "get_group_list")
                    groups = groups_raw if isinstance(groups_raw, list) else []
                    self.storage.replace_groups(pid, groups, now_ts=now_ts)
                    self.state.groups_discovered += len(groups)
                except Exception as exc:
                    err = f"[{pid}] 获取群列表失败: {exc}"
                    self.logger.warning(err)
                    self.state.errors.append(err)

                # 3. Group members (whitelist-filtered unless explicit scope_group_id)
                self.state.phase = "group_members"
                for group in groups:
                    gid = str(group.get("group_id", "")).strip()
                    if not gid:
                        continue
                    if scope_group_id and gid != scope_group_id:
                        continue
                    if not scope_group_id and not should_sync_group_members(gid, self.config):
                        continue
                    gname = str(group.get("group_name", "") or gid)
                    self.state.message = f"[{pid}] 正在同步群成员: {gname} ({gid})"
                    try:
                        members_raw = await call_onebot_action(
                            client, "get_group_member_list", group_id=int(gid) if gid.isdigit() else gid
                        )
                        members = [
                            m
                            for m in (members_raw if isinstance(members_raw, list) else [])
                            if isinstance(m, dict) and not is_system_qq_account(str(m.get("user_id", "")))
                        ]
                        self.storage.replace_group_members(pid, gid, members, now_ts=now_ts)
                        self.state.groups_synced += 1
                        for member in members:
                            uid = str(member.get("user_id", "")).strip()
                            if uid and not is_user_globally_blocked(uid, self.config):
                                candidate_users.setdefault(uid, client)
                    except Exception as exc:
                        err = f"[{pid}] 获取群 {gid} 成员失败: {exc}"
                        self.logger.warning(err)
                        self.state.errors.append(err)

            # 4. Filter by profile cache TTL unless force=True
            all_uids = list(candidate_users.keys())
            cache_seconds = self.config.profile_cache_days * 86400
            sync_times = self.storage.get_profile_sync_times(all_uids)

            to_fetch: list[tuple[str, Any]] = []
            for uid in all_uids:
                last_sync = sync_times.get(uid, 0)
                if not force and cache_seconds > 0 and last_sync > 0 and (now_ts - last_sync) < cache_seconds:
                    self.state.profiles_skipped_cached += 1
                    continue
                to_fetch.append((uid, candidate_users[uid]))

            self.state.phase = "profiles"
            self.state.profiles_total = len(to_fetch)
            delay_sec = self.config.request_delay_ms / 1000.0

            for idx, (uid, client) in enumerate(to_fetch, start=1):
                self.state.message = f"正在拉取生日资料 ({idx}/{len(to_fetch)})..."
                try:
                    info = await call_onebot_action(
                        client,
                        "get_stranger_info",
                        user_id=int(uid) if uid.isdigit() else uid,
                        no_cache=bool(force),
                    )
                    if isinstance(info, dict):
                        by, bm, bd = parse_birthday_from_stranger_info(info)
                        self.storage.update_user_profile(
                            uid,
                            nickname=str(info.get("nickname", "") or "").strip(),
                            sex=str(info.get("sex", "unknown") or "unknown").strip(),
                            long_nick=str(info.get("long_nick", "") or "").strip(),
                            age=int(info.get("age", 0) or 0),
                            birthday_year=by,
                            birthday_month=bm,
                            birthday_day=bd,
                        )
                except Exception as exc:
                    self.state.profiles_failed += 1
                    if len(self.state.errors) < 20:
                        self.state.errors.append(f"查询用户 {uid} 资料失败: {exc}")
                finally:
                    self.state.profiles_done = idx

                if delay_sec > 0 and idx < len(to_fetch):
                    await self._sleep(delay_sec)

            self.state.running = False
            self.state.phase = "done"
            self.state.finished_at = int(time.time())
            self.state.message = (
                f"同步完成：发现 {self.state.friends_discovered} 位好友、{self.state.groups_discovered} 个群"
                f"（已同步成员 {self.state.groups_synced} 个群），拉取资料 {self.state.profiles_done} 人"
                f"（缓存跳过 {self.state.profiles_skipped_cached} 人）"
            )
            self.storage.set_meta("last_sync_at", self.state.finished_at)
            self.storage.set_meta("last_sync_summary", self.state.to_dict())
            return {"started": True, "status": self.get_status()}

    async def refresh_single_user(self, user_id: str) -> dict[str, Any]:
        """Force-refresh a single user's OneBot profile on demand."""
        uid = str(user_id).strip()
        platforms = discover_onebot_platforms(self.context, self.config.platform_id)
        if not platforms:
            return {"ok": False, "error": "未找到在线的 OneBot 平台实例"}

        last_err = ""
        for _, client in platforms:
            try:
                info = await call_onebot_action(
                    client,
                    "get_stranger_info",
                    user_id=int(uid) if uid.isdigit() else uid,
                    no_cache=True,
                )
                if isinstance(info, dict):
                    by, bm, bd = parse_birthday_from_stranger_info(info)
                    self.storage.update_user_profile(
                        uid,
                        nickname=str(info.get("nickname", "") or "").strip(),
                        sex=str(info.get("sex", "unknown") or "unknown").strip(),
                        long_nick=str(info.get("long_nick", "") or "").strip(),
                        age=int(info.get("age", 0) or 0),
                        birthday_year=by,
                        birthday_month=bm,
                        birthday_day=bd,
                    )
                    return {"ok": True, "user": self.storage.get_user(uid)}
            except Exception as exc:
                last_err = str(exc)

        return {"ok": False, "error": last_err or "查询用户资料失败"}
