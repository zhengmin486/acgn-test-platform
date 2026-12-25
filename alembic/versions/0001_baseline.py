"""Alembic 接入前的历史结构基线（仅作版本标记）。

Revision ID: 0001
Revises:
Create Date: 2026-12-26

为什么是空迁移而不是一堆建表 DDL：
- 接入 Alembic 之前，历史库靠 crud.ensure_legacy_schema_guards（create_all + 29 个
  幂等 ensure_*）演进，且不同部署时间的库结构不完全一致；
- 全新空库由 app.db_migrate.run_migrations 先执行 Base.metadata.create_all 建好当前
  全部表结构，再直接 stamp 到最新版本，不会依赖本基线建表；
- 历史库首次接入时先跑 ensure_legacy_schema_guards 补齐全部历史列/索引，再 stamp
  到 0001，随后 upgrade head 走增量迁移（带存在性判断，兼容已提前补过列的库）。

因此本版本故意保持 no-op，不要在全新空库上跳过 scripts/migrate.py 直接裸跑 upgrade。
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """基线标记，无 DDL。"""


def downgrade() -> None:
    """基线标记不可单独回退（回退到未纳入迁移管理的状态需人工确认）。"""
