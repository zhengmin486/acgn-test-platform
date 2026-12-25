"""投稿工作流（方案 3）新增结构：申请基线/清空字段/理由/来源/标签/封面/已读时间，作品人工字段保护。

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26

所有列均可空，历史数据不回填、不改语义。
加列前按数据库实际列名做存在性检查：历史库首次接入 Alembic 时可能已经通过
ensure_legacy_schema_guards 补过这些列，幂等判断保证不会重复 ADD COLUMN。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SUBMISSION_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("base_snapshot", sa.JSON()),
    ("clear_fields", sa.JSON()),
    ("reason", sa.String(length=500)),
    ("source_url", sa.String(length=500)),
    ("tags", sa.JSON()),
    ("cover_image_url", sa.String(length=500)),
    ("user_read_at", sa.DateTime()),
)
_CONTENT_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("manual_fields", sa.JSON()),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    missing_tables = {"content_submissions", "contents"} - tables
    if missing_tables:
        raise RuntimeError(
            f"数据库缺少表 {sorted(missing_tables)}，不能裸跑增量迁移。"
            "全新空库请执行 python scripts/migrate.py upgrade（先建表再登记版本）。"
        )

    sub_existing = {col["name"] for col in inspector.get_columns("content_submissions")}
    for name, col_type in _SUBMISSION_COLUMNS:
        if name not in sub_existing:
            op.add_column("content_submissions", sa.Column(name, col_type, nullable=True))

    content_existing = {col["name"] for col in inspector.get_columns("contents")}
    for name, col_type in _CONTENT_COLUMNS:
        if name not in content_existing:
            op.add_column("contents", sa.Column(name, col_type, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    sub_existing = {col["name"] for col in inspector.get_columns("content_submissions")}
    content_existing = {col["name"] for col in inspector.get_columns("contents")}

    # SQLite 旧版本的 DROP COLUMN 需要走 batch 模式重建表；MySQL 直接 ALTER 即可。
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("content_submissions") as batch:
            for name, _ in reversed(_SUBMISSION_COLUMNS):
                if name in sub_existing:
                    batch.drop_column(name)
        with op.batch_alter_table("contents") as batch:
            for name, _ in reversed(_CONTENT_COLUMNS):
                if name in content_existing:
                    batch.drop_column(name)
        return

    for name, _ in reversed(_SUBMISSION_COLUMNS):
        if name in sub_existing:
            op.drop_column("content_submissions", name)
    for name, _ in reversed(_CONTENT_COLUMNS):
        if name in content_existing:
            op.drop_column("contents", name)
