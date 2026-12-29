"""Alembic 迁移环境：支持 sqlite(aiosqlite) / postgres(asyncpg) 等异步驱动。"""
from __future__ import annotations

import asyncio
import os

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from revgate_core.config import ensure_data_dir
from revgate_core.models import Base

config = context.config
target_metadata = Base.metadata

DEFAULT_URL = "sqlite+aiosqlite:///./data/revgate.db"


def _url() -> str:
    # 优先级：程序设置(init) > 环境变量(CLI/容器) > 默认值
    return (
        config.get_main_option("sqlalchemy.url")
        or os.environ.get("REVGATE_DATABASE_URL")
        or DEFAULT_URL
    )


def run_migrations_offline() -> None:
    url = _url()
    ensure_data_dir(url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,  # sqlite 改列需要 batch 模式，保持统一
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    url = _url()
    ensure_data_dir(url)
    connectable = async_engine_from_config(
        {"sqlalchemy.url": url},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()