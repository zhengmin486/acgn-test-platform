"""个人空间优化：浏览记录暂停开关列 + 收藏/浏览记录/资讯收藏复合索引。

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-26

- users.pause_view_history：BOOLEAN NOT NULL DEFAULT 0，打开详情页时不再写入浏览记录；
- content_favorites (user_id, favorited, created_at)：默认收藏列表计数与排序；
- content_view_history (user_id, viewed_at)：浏览记录倒序分页；
- article_favorites (user_id, created_at)：资讯收藏倒序分页。

列与索引均做存在性判断，兼容已手工补过列的库；downgrade 按反向清理。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("ix_content_favorites_user_active_created", "content_favorites", ["user_id", "favorited", "created_at"]),
    ("ix_content_view_history_user_viewed", "content_view_history", ["user_id", "viewed_at"]),
    ("ix_article_favorites_user_created", "article_favorites", ["user_id", "created_at"]),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "pause_view_history" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "pause_view_history",
                    sa.Boolean(),
                    nullable=False,
                    server_default="0",
                ),
            )

    for name, table_name, cols in _INDEXES:
        if table_name in tables:
            op.create_index(name, table_name, cols, if_not_exists=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for name, table_name, _cols in reversed(_INDEXES):
        if table_name not in tables:
            continue
        existing_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
        if name in existing_indexes:
            op.drop_index(name, table_name=table_name)

    if "users" in tables:
        user_cols = {c["name"] for c in sa.inspect(bind).get_columns("users")}
        if "pause_view_history" in user_cols:
            with op.batch_alter_table("users") as batch:
                batch.drop_column("pause_view_history")
