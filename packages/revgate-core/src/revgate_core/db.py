"""异步数据库封装（SQLAlchemy 2.0 + Alembic 迁移）。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .config import ensure_data_dir

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


class Database:
    def __init__(self, url: str):
        ensure_data_dir(url)
        self.url = url
        self.engine = create_async_engine(url, future=True)
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    def alembic_config(self) -> AlembicConfig:
        cfg = AlembicConfig()
        cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
        cfg.set_main_option("sqlalchemy.url", self.url)
        return cfg

    async def init(self) -> None:
        """把库结构升级到最新迁移版本（首次启动即建表）。

        注意：Alembic 的 async env.py 内部会自己起事件循环，所以放到工作线程里跑，
        避免和当前事件循环冲突。
        """
        await asyncio.to_thread(command.upgrade, self.alembic_config(), "head")

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as s:
            yield s

    async def dispose(self) -> None:
        await self.engine.dispose()