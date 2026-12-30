"""channel.model_mapping：客户端模型名 → 上游模型名映射（v0.4）

Revision ID: 0002_model_mapping
Revises: 0001_baseline
Create Date: 2026-12-30
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_model_mapping"
down_revision: str | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("channels") as batch:
        batch.add_column(sa.Column("model_mapping", sa.Text(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("channels") as batch:
        batch.drop_column("model_mapping")
