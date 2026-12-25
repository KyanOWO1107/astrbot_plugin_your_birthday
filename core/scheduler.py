"""Background scheduler for daily birthday wishes and non-blocking periodic sync."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from .config import PluginConfig
from .onebot_sync import OneBotBirthdaySyncer
from .rules import resolve_trigger_window_date
from .storage import BirthdayStorage
from .wisher import BirthdayWisher


class BirthdayScheduler:
    """Lightweight asyncio loop that coordinates daily wishes and background sync."""

    def __init__(
        self,
        *,
        config: PluginConfig,
        storage: BirthdayStorage,
        syncer: OneBotBirthdaySyncer,
        wisher: BirthdayWisher,
        logger: Any,
        tick_seconds: float = 30.0,
    ):
        self.config = config
        self.storage = storage
        self.syncer = syncer
        self.wisher = wisher
        self.logger = logger
        self.tick_seconds = max(5.0, float(tick_seconds))
        self._task: asyncio.Task[None] | None = None
        self._bg_sync_task: asyncio.Task[Any] | None = None
        self._stop_event = asyncio.Event()
        self._started_at: int = 0
        self._last_tick_at: int = 0
        self._last_logged_window_date: str = ""

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def get_status(self) -> dict[str, Any]:
        last_run = self.storage.get_meta("last_scheduler_run")
        return {
            "running": self.is_running(),
            "started_at": self._started_at,
            "last_tick_at": self._last_tick_at,
            "bg_sync_running": self._bg_sync_task is not None and not self._bg_sync_task.done(),
            "last_run": last_run if isinstance(last_run, dict) else None,
        }

    def start(self) -> None:
        if self.is_running():
            return
        self._stop_event.clear()
        self._started_at = int(time.time())
        self._task = asyncio.create_task(self._run_loop(), name="your_birthday_scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._bg_sync_task, self._task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._bg_sync_task = None
        self._task = None

    def _dispatch_background_sync(self) -> bool:
        """Spawn sync_all in a detached task so slow/stalled OneBot sync never blocks daily wishes."""
        if self.syncer.state.running:
            return False
        if self._bg_sync_task is not None and not self._bg_sync_task.done():
            return False

        async def _runner() -> None:
            try:
                await self.syncer.sync_all(force=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning(f"[your_birthday] 后台增量同步生日资料异常: {exc}")

        self._bg_sync_task = asyncio.create_task(_runner(), name="your_birthday_bg_sync")
        return True

    async def tick_once(self, now_dt: datetime | None = None) -> dict[str, Any]:
        """Run one scheduler evaluation step (also convenient for unit testing)."""
        dt = now_dt or datetime.now(self.config.tzinfo)
        now_ts = int(dt.timestamp())
        self._last_tick_at = now_ts
        result: dict[str, Any] = {"wish_triggered": False, "sync_triggered": False}

        # 1. Daily auto wish FIRST (never blocked by background sync)
        window_date = resolve_trigger_window_date(dt, self.config)
        if self.config.enable_auto_wish and window_date is not None:
            result["wish_triggered"] = True
            wish_dt = dt
            if window_date != dt.date():
                # Midnight rollover window: evaluate against target wish_date while keeping real now_ts
                wish_dt = dt.replace(year=window_date.year, month=window_date.month, day=window_date.day)
            try:
                summary = await self.wisher.run_daily_wishes(now_dt=wish_dt, activity_now_ts=now_ts)
                result["wish_summary"] = summary
                sent_users = int(summary.get("sent_users", 0) or 0)
                skipped = summary.get("skipped") or []
                errors = summary.get("errors") or []
                wish_date_str = str(summary.get("wish_date") or window_date.isoformat())

                # Persist latest meaningful run diagnostics
                should_record_meta = (
                    sent_users > 0
                    or bool(errors)
                    or self._last_logged_window_date != wish_date_str
                )
                if should_record_meta:
                    self.storage.set_meta(
                        "last_scheduler_run",
                        {
                            "at": now_ts,
                            "wish_date": wish_date_str,
                            "sent_groups": summary.get("sent_groups", 0),
                            "sent_privates": summary.get("sent_privates", 0),
                            "sent_users": sent_users,
                            "skipped_count": len(skipped),
                            "skipped_preview": [
                                f"{s.get('display_name')}({s.get('reason_text')})" for s in skipped[:8]
                            ],
                            "errors": errors[:5],
                        },
                    )

                if sent_users > 0:
                    self.logger.info(
                        f"[your_birthday] 今日({wish_date_str})生日祝福已发送："
                        f"{summary['sent_groups']} 个群、{summary['sent_privates']} 位私聊好友"
                        f"（共 {sent_users} 人次）"
                    )
                    self._last_logged_window_date = wish_date_str
                elif self._last_logged_window_date != wish_date_str:
                    self._last_logged_window_date = wish_date_str
                    skip_desc = "、".join(
                        f"{s.get('display_name')}:{s.get('reason_text')}" for s in skipped[:5]
                    )
                    self.logger.info(
                        f"[your_birthday] 今日({wish_date_str})定时检查完成：待发送 0 条"
                        + (f"，跳过 {len(skipped)} 位寿星（{skip_desc}）" if skipped else "，无今日寿星")
                        + (f"，异常：{'；'.join(errors[:3])}" if errors else "")
                    )
            except Exception as exc:
                self.logger.error(f"[your_birthday] 执行自动生日祝福任务失败: {exc}")

        # 2. Detached background incremental sync (never sends chat messages, never blocks wishes)
        if self.config.enable_auto_sync and not self.syncer.state.running:
            last_sync_at = int(self.storage.get_meta("last_sync_at", 0) or 0)
            interval_sec = self.config.sync_interval_hours * 3600
            if last_sync_at == 0 or (now_ts - last_sync_at) >= interval_sec:
                if self._dispatch_background_sync():
                    result["sync_triggered"] = True

        return result

    async def _run_loop(self) -> None:
        # Short startup grace delay so OneBot platform adapters finish connecting.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error(f"[your_birthday] 生日调度器循环异常: {exc}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_seconds)
                return
            except asyncio.TimeoutError:
                continue
