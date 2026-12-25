"""SQLite persistence layer for users, friends, groups, activity, and wish logs."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class BirthdayStorage:
    """Thread-safe SQLite storage for birthday profiles, relations, and logs."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    nickname TEXT DEFAULT '',
                    sex TEXT DEFAULT 'unknown',
                    long_nick TEXT DEFAULT '',
                    age INTEGER DEFAULT 0,
                    birthday_year INTEGER DEFAULT 0,
                    birthday_month INTEGER DEFAULT 0,
                    birthday_day INTEGER DEFAULT 0,
                    manual_year INTEGER DEFAULT 0,
                    manual_month INTEGER DEFAULT 0,
                    manual_day INTEGER DEFAULT 0,
                    manual_note TEXT DEFAULT '',
                    last_profile_sync INTEGER DEFAULT 0,
                    last_private_active INTEGER DEFAULT 0,
                    last_any_active INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS friends (
                    platform_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    nickname TEXT DEFAULT '',
                    remark TEXT DEFAULT '',
                    updated_at INTEGER DEFAULT 0,
                    PRIMARY KEY (platform_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS groups (
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    group_name TEXT DEFAULT '',
                    member_count INTEGER DEFAULT 0,
                    max_member_count INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0,
                    PRIMARY KEY (platform_id, group_id)
                );

                CREATE TABLE IF NOT EXISTS group_members (
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    nickname TEXT DEFAULT '',
                    card TEXT DEFAULT '',
                    role TEXT DEFAULT 'member',
                    last_sent_time INTEGER DEFAULT 0,
                    local_last_active INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0,
                    PRIMARY KEY (platform_id, group_id, user_id)
                );

                CREATE INDEX IF NOT EXISTS idx_group_members_user
                    ON group_members (user_id);

                CREATE TABLE IF NOT EXISTS wish_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform_id TEXT NOT NULL,
                    wish_date TEXT NOT NULL,
                    channel_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    mode TEXT DEFAULT 'fixed',
                    message_preview TEXT DEFAULT '',
                    status TEXT DEFAULT 'sent',
                    created_at INTEGER NOT NULL,
                    UNIQUE(platform_id, wish_date, channel_type, target_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT DEFAULT ''
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- Meta ----
    def set_meta(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, encoded),
            )
            self._conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            return default

    # ---- Users & Profiles ----
    def _ensure_user_stub(self, cur: sqlite3.Cursor, user_id: str, nickname: str, now_ts: int) -> None:
        cur.execute(
            """
            INSERT INTO users(user_id, nickname, updated_at)
            VALUES(?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE users.nickname END,
                updated_at = excluded.updated_at
            """,
            (user_id, nickname or "", now_ts),
        )

    def update_user_profile(
        self,
        user_id: str,
        *,
        nickname: str = "",
        sex: str = "unknown",
        long_nick: str = "",
        age: int = 0,
        birthday_year: int = 0,
        birthday_month: int = 0,
        birthday_day: int = 0,
        now_ts: int | None = None,
    ) -> None:
        """Update OneBot profile fields without ever touching manual birthday overrides."""
        ts = int(now_ts if now_ts is not None else time.time())
        uid = str(user_id).strip()
        if not uid:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO users(
                    user_id, nickname, sex, long_nick, age,
                    birthday_year, birthday_month, birthday_day,
                    last_profile_sync, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE users.nickname END,
                    sex = CASE WHEN excluded.sex != '' THEN excluded.sex ELSE users.sex END,
                    long_nick = excluded.long_nick,
                    age = CASE WHEN excluded.age > 0 THEN excluded.age ELSE users.age END,
                    birthday_year = excluded.birthday_year,
                    birthday_month = excluded.birthday_month,
                    birthday_day = excluded.birthday_day,
                    last_profile_sync = excluded.last_profile_sync,
                    updated_at = excluded.updated_at
                """,
                (
                    uid,
                    nickname or "",
                    sex or "unknown",
                    long_nick or "",
                    int(age or 0),
                    int(birthday_year or 0),
                    int(birthday_month or 0),
                    int(birthday_day or 0),
                    ts,
                    ts,
                ),
            )
            self._conn.commit()

    def set_manual_birthday(
        self,
        user_id: str,
        *,
        month: int,
        day: int,
        year: int = 0,
        note: str = "",
        now_ts: int | None = None,
    ) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        uid = str(user_id).strip()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO users(user_id, manual_year, manual_month, manual_day, manual_note, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    manual_year = excluded.manual_year,
                    manual_month = excluded.manual_month,
                    manual_day = excluded.manual_day,
                    manual_note = excluded.manual_note,
                    updated_at = excluded.updated_at
                """,
                (uid, int(year or 0), int(month), int(day), note or "", ts),
            )
            self._conn.commit()

    def clear_manual_birthday(self, user_id: str, now_ts: int | None = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        uid = str(user_id).strip()
        with self._lock:
            self._conn.execute(
                """
                UPDATE users
                SET manual_year = 0, manual_month = 0, manual_day = 0, manual_note = '', updated_at = ?
                WHERE user_id = ?
                """,
                (ts, uid),
            )
            self._conn.commit()

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (str(user_id),)).fetchone()
        return dict(row) if row else None

    def get_profile_sync_times(self, user_ids: list[str]) -> dict[str, int]:
        if not user_ids:
            return {}
        result: dict[str, int] = {}
        with self._lock:
            chunk_size = 400
            for idx in range(0, len(user_ids), chunk_size):
                chunk = user_ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT user_id, last_profile_sync FROM users WHERE user_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    result[row["user_id"]] = int(row["last_profile_sync"] or 0)
        return result

    # ---- Friends & Groups ----
    def replace_friends(self, platform_id: str, friends: list[dict[str, Any]], now_ts: int | None = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            cur = self._conn.cursor()
            seen_ids: set[str] = set()
            for item in friends:
                uid = str(item.get("user_id", "")).strip()
                if not uid:
                    continue
                seen_ids.add(uid)
                nickname = str(item.get("nickname", "") or "").strip()
                remark = str(item.get("remark", "") or "").strip()
                cur.execute(
                    """
                    INSERT INTO friends(platform_id, user_id, nickname, remark, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(platform_id, user_id) DO UPDATE SET
                        nickname = excluded.nickname,
                        remark = excluded.remark,
                        updated_at = excluded.updated_at
                    """,
                    (platform_id, uid, nickname, remark, ts),
                )
                self._ensure_user_stub(cur, uid, nickname, ts)

            if seen_ids:
                placeholders = ",".join("?" for _ in seen_ids)
                cur.execute(
                    f"DELETE FROM friends WHERE platform_id = ? AND user_id NOT IN ({placeholders})",
                    [platform_id, *seen_ids],
                )
            else:
                cur.execute("DELETE FROM friends WHERE platform_id = ?", (platform_id,))
            self._conn.commit()

    def replace_groups(self, platform_id: str, groups: list[dict[str, Any]], now_ts: int | None = None) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            cur = self._conn.cursor()
            seen_ids: set[str] = set()
            for item in groups:
                gid = str(item.get("group_id", "")).strip()
                if not gid:
                    continue
                seen_ids.add(gid)
                group_name = str(item.get("group_name", "") or "").strip()
                member_count = int(item.get("member_count", 0) or 0)
                max_member_count = int(item.get("max_member_count", 0) or 0)
                cur.execute(
                    """
                    INSERT INTO groups(platform_id, group_id, group_name, member_count, max_member_count, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform_id, group_id) DO UPDATE SET
                        group_name = excluded.group_name,
                        member_count = excluded.member_count,
                        max_member_count = excluded.max_member_count,
                        updated_at = excluded.updated_at
                    """,
                    (platform_id, gid, group_name, member_count, max_member_count, ts),
                )

            if seen_ids:
                placeholders = ",".join("?" for _ in seen_ids)
                cur.execute(
                    f"DELETE FROM groups WHERE platform_id = ? AND group_id NOT IN ({placeholders})",
                    [platform_id, *seen_ids],
                )
                cur.execute(
                    f"DELETE FROM group_members WHERE platform_id = ? AND group_id NOT IN ({placeholders})",
                    [platform_id, *seen_ids],
                )
            else:
                cur.execute("DELETE FROM groups WHERE platform_id = ?", (platform_id,))
                cur.execute("DELETE FROM group_members WHERE platform_id = ?", (platform_id,))
            self._conn.commit()

    def replace_group_members(
        self,
        platform_id: str,
        group_id: str,
        members: list[dict[str, Any]],
        now_ts: int | None = None,
    ) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        gid = str(group_id).strip()
        with self._lock:
            cur = self._conn.cursor()
            seen_ids: set[str] = set()
            for item in members:
                uid = str(item.get("user_id", "")).strip()
                if not uid:
                    continue
                seen_ids.add(uid)
                nickname = str(item.get("nickname", "") or "").strip()
                card = str(item.get("card") or item.get("group_card") or "").strip()
                role = str(item.get("role", "member") or "member").strip()
                last_sent_time = int(item.get("last_sent_time", 0) or 0)
                cur.execute(
                    """
                    INSERT INTO group_members(
                        platform_id, group_id, user_id, nickname, card, role,
                        last_sent_time, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform_id, group_id, user_id) DO UPDATE SET
                        nickname = excluded.nickname,
                        card = excluded.card,
                        role = excluded.role,
                        last_sent_time = MAX(group_members.last_sent_time, excluded.last_sent_time),
                        updated_at = excluded.updated_at
                    """,
                    (platform_id, gid, uid, nickname, card, role, last_sent_time, ts),
                )
                self._ensure_user_stub(cur, uid, nickname, ts)

            if seen_ids:
                placeholders = ",".join("?" for _ in seen_ids)
                cur.execute(
                    f"DELETE FROM group_members WHERE platform_id = ? AND group_id = ? AND user_id NOT IN ({placeholders})",
                    [platform_id, gid, *seen_ids],
                )
            else:
                cur.execute(
                    "DELETE FROM group_members WHERE platform_id = ? AND group_id = ?",
                    (platform_id, gid),
                )
            self._conn.commit()

    # ---- Activity Tracking ----
    def record_activity(
        self,
        *,
        platform_id: str,
        user_id: str,
        group_id: str = "",
        nickname: str = "",
        card: str = "",
        ts: int | None = None,
    ) -> None:
        now_ts = int(ts if ts is not None else time.time())
        uid = str(user_id).strip()
        gid = str(group_id or "").strip()
        if not uid:
            return
        with self._lock:
            cur = self._conn.cursor()
            if gid:
                cur.execute(
                    """
                    INSERT INTO users(user_id, nickname, last_any_active, updated_at)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE users.nickname END,
                        last_any_active = MAX(users.last_any_active, excluded.last_any_active),
                        updated_at = excluded.updated_at
                    """,
                    (uid, nickname or "", now_ts, now_ts),
                )
                cur.execute(
                    """
                    INSERT INTO group_members(
                        platform_id, group_id, user_id, nickname, card,
                        last_sent_time, local_last_active, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform_id, group_id, user_id) DO UPDATE SET
                        nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE group_members.nickname END,
                        card = CASE WHEN excluded.card != '' THEN excluded.card ELSE group_members.card END,
                        local_last_active = MAX(group_members.local_last_active, excluded.local_last_active),
                        updated_at = excluded.updated_at
                    """,
                    (platform_id, gid, uid, nickname or "", card or "", now_ts, now_ts, now_ts),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO users(user_id, nickname, last_private_active, last_any_active, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE users.nickname END,
                        last_private_active = MAX(users.last_private_active, excluded.last_private_active),
                        last_any_active = MAX(users.last_any_active, excluded.last_any_active),
                        updated_at = excluded.updated_at
                    """,
                    (uid, nickname or "", now_ts, now_ts, now_ts),
                )
            self._conn.commit()

    # ---- Wish Logs ----
    def has_wished(
        self,
        *,
        platform_id: str,
        wish_date: str,
        channel_type: str,
        target_id: str,
        user_id: str,
    ) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM wish_logs
                WHERE platform_id = ? AND wish_date = ? AND channel_type = ? AND target_id = ? AND user_id = ?
                LIMIT 1
                """,
                (platform_id, wish_date, channel_type, str(target_id), str(user_id)),
            ).fetchone()
        return row is not None

    def record_wish(
        self,
        *,
        platform_id: str,
        wish_date: str,
        channel_type: str,
        target_id: str,
        user_id: str,
        mode: str,
        message_preview: str,
        status: str = "sent",
        now_ts: int | None = None,
    ) -> None:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO wish_logs(
                    platform_id, wish_date, channel_type, target_id, user_id,
                    mode, message_preview, status, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform_id, wish_date, channel_type, target_id, user_id) DO UPDATE SET
                    mode = excluded.mode,
                    message_preview = excluded.message_preview,
                    status = excluded.status,
                    created_at = excluded.created_at
                """,
                (
                    platform_id,
                    wish_date,
                    channel_type,
                    str(target_id),
                    str(user_id),
                    mode,
                    (message_preview or "")[:240],
                    status,
                    ts,
                ),
            )
            self._conn.commit()

    def list_recent_wish_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM wish_logs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- Queries ----
    def list_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT g.*,
                       (SELECT COUNT(*) FROM group_members gm
                        WHERE gm.platform_id = g.platform_id AND gm.group_id = g.group_id) AS synced_member_count
                FROM groups g
                ORDER BY g.group_name COLLATE NOCASE ASC, g.group_id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_friends(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT f.*,
                       u.nickname AS user_nickname,
                       u.sex, u.long_nick, u.age,
                       u.birthday_year, u.birthday_month, u.birthday_day,
                       u.manual_year, u.manual_month, u.manual_day, u.manual_note,
                       u.last_profile_sync, u.last_private_active, u.last_any_active
                FROM friends f
                LEFT JOIN users u ON u.user_id = f.user_id
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_group_members(self, group_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if group_id:
                rows = self._conn.execute(
                    """
                    SELECT gm.*,
                           g.group_name,
                           u.nickname AS user_nickname,
                           u.sex, u.long_nick, u.age,
                           u.birthday_year, u.birthday_month, u.birthday_day,
                           u.manual_year, u.manual_month, u.manual_day, u.manual_note,
                           u.last_profile_sync, u.last_private_active, u.last_any_active
                    FROM group_members gm
                    LEFT JOIN groups g ON g.platform_id = gm.platform_id AND g.group_id = gm.group_id
                    LEFT JOIN users u ON u.user_id = gm.user_id
                    WHERE gm.group_id = ?
                    """,
                    (str(group_id),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT gm.*,
                           g.group_name,
                           u.nickname AS user_nickname,
                           u.sex, u.long_nick, u.age,
                           u.birthday_year, u.birthday_month, u.birthday_day,
                           u.manual_year, u.manual_month, u.manual_day, u.manual_note,
                           u.last_profile_sync, u.last_private_active, u.last_any_active
                    FROM group_members gm
                    LEFT JOIN groups g ON g.platform_id = gm.platform_id AND g.group_id = gm.group_id
                    LEFT JOIN users u ON u.user_id = gm.user_id
                    """
                ).fetchall()
        return [dict(r) for r in rows]

    def list_all_users_map(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users").fetchall()
        return {row["user_id"]: dict(row) for row in rows}
