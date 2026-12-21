"""Background scheduler for daily birthday wishes and periodic incremental sync."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from .config import PluginConfig
from .onebot_sync import OneBotBirthdaySyncer
from .rules import is_within_trigger_window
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
        self._stop_event = asyncio.Event()
        self._started_monotonic = 0.0

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._started_monotonic = time.monotonic()
        self._task = asyncio.create_task(self._run_loop(), name="your_birthday_scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def tick_once(self, now_dt: datetime | None = None) -> dict[str, Any]:
        """Run one scheduler evaluation step (also convenient for unit testing)."""
        dt = now_dt or datetime.now(self.config.tzinfo)
        now_ts = int(dt.timestamp())
        result: dict[str, Any] = {"wish_triggered": False, "sync_triggered": False}

        # 1. Background incremental sync (never sends chat messages)
        if self.config.enable_auto_sync and not self.syncer.state.running:
            last_sync_at = int(self.storage.get_meta("last_sync_at", 0) or 0)
            interval_sec = self.config.sync_interval_hours * 3600
            if last_sync_at == 0 or (now_ts - last_sync_at) >= interval_sec:
                result["sync_triggered"] = True
                try:
                    await self.syncer.sync_all(force=False)
                except Exception as exc:
                    self.logger.warning(f"后台增量同步生日资料异常: {exc}")

        # 2. Daily auto wish (strictly gated by enable_auto_wish AND trigger window)
        if self.config.enable_auto_wish and is_within_trigger_window(dt, self.config):
            result["wish_triggered"] = True
            try:
                summary = await self.wisher.run_daily_wishes(now_dt=dt)
                result["wish_summary"] = summary
                if summary.get("sent_users", 0) > 0:
                    self.logger.info(
                        f"今日生日祝福已发送：{summary['sent_groups']} 个群、{summary['sent_privates']} 位私聊好友"
                        f"（共 {summary['sent_users']} 人次）"
                    )
            except Exception as exc:
                self.logger.error(f"执行自动生日祝福任务失败: {exc}")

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
                self.logger.error(f"生日调度器循环异常: {exc}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_seconds)
                return
            except asyncio.TimeoutError:
                continue
