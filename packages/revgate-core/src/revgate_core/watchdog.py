"""渠道心跳巡检：定时 test()，连续失败达到阈值自动摘除（healthy=False）。"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from .config import AppConfig
from .db import Database
from .models import Channel, utcnow
from .service import GatewayService

log = logging.getLogger("revgate.watchdog")


class Watchdog:
    def __init__(self, db: Database, config: AppConfig, service: GatewayService):
        self.db = db
        self.config = config
        self.service = service

    async def check_channel(self, channel_id: int) -> tuple[bool, str]:
        """对单个渠道执行一次 test() 并回写状态。"""
        async with self.db.session() as s:
            channel = await s.get(Channel, channel_id)
            if channel is None:
                return False, "channel not found"

        ok, message = False, ""
        try:
            adapter = self.service.build_adapter(channel)
            ok, message = await asyncio.wait_for(
                adapter.test(), timeout=self.config.watchdog.timeout
            )
        except asyncio.TimeoutError:
            ok, message = False, "test timeout"
        except Exception as e:  # noqa: BLE001
            ok, message = False, f"{e.__class__.__name__}: {e}"

        fail_limit = max(1, self.config.watchdog.fail_limit)
        async with self.db.session() as s:
            ch = await s.get(Channel, channel_id)
            if ch is not None:
                ch.last_test_at = utcnow()
                if ok:
                    ch.healthy = True
                    ch.fail_count = 0
                    ch.last_error = None
                else:
                    ch.fail_count = (ch.fail_count or 0) + 1
                    ch.last_error = (message or "test failed")[:2000]
                    if ch.fail_count >= fail_limit:
                        ch.healthy = False
                await s.commit()
        return ok, message

    async def run_once(self) -> list[tuple[int, bool, str]]:
        async with self.db.session() as s:
            ids = (await s.execute(select(Channel.id).where(Channel.enabled == True))).scalars().all()  # noqa: E712
        results = []
        for cid in ids:
            ok, msg = await self.check_channel(cid)
            results.append((cid, ok, msg))
        return results

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        interval = max(1, self.config.watchdog.interval)
        log.info("watchdog started, interval=%ss timeout=%ss", interval, self.config.watchdog.timeout)
        while True:
            stop_event = stop or asyncio.Event()
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001
                log.exception("watchdog run_once 失败")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                return  # 收到停止信号
            except asyncio.TimeoutError:
                continue