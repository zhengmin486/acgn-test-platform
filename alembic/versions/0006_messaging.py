"""站内消息与一对一私信：通知、会话、私信消息、私信黑名单表及用户消息偏好列。

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-31

包含：
- 新表 notifications（站内通知）、private_conversations（一对一私信会话，带已读/清空游标）、
  private_messages（私信消息，含撤回/隐藏状态与幂等键）、message_blocks（私信黑名单）；
- users 新增 message_policy（everyone / replied / none，默认 everyone）、
  notify_reply / notify_vote（通知开关，默认开启）。

全部 DDL 做表/列存在性判断，downgrade 按反向清理。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_TABLES = (
    "private_messages",
    "private_conversations",
    "notifications",
    "message_blocks",
)

_USER_COLUMNS = (
    ("message_policy", sa.String(20), "everyone"),
    ("notify_reply", sa.Boolean(), "1"),
    ("notify_vote", sa.Boolean(), "1"),
)

_INDEX_SPECS = (
    ("ix_notifications_user_read", "notifications", ["user_id", "is_read", "id"]),
    (
        "ix_notifications_dedupe",
        "notifications",
        ["user_id", "kind", "object_type", "object_id"],
    ),
    ("ix_notifications_user_created", "notifications", ["user_id", "created_at"]),
    ("ix_private_conversations_low_last", "private_conversations", ["user_low_id", "last_message_id"]),
    ("ix_private_conversations_high_last", "private_conversations", ["user_high_id", "last_message_id"]),
    ("ix_private_messages_conv_id", "private_messages", ["conversation_id", "id"]),
    ("ix_private_messages_sender_created", "private_messages", ["sender_id", "created_at"]),
    ("ix_message_blocks_blocked", "message_blocks", ["blocked_id", "id"]),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "notifications" not in tables:
        op.create_table(
            "notifications",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("actor_id", sa.Integer(), nullable=True),
            sa.Column("kind", sa.String(30), nullable=False),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("body", sa.String(500), server_default="", nullable=False),
            sa.Column("link_url", sa.String(500), server_default="", nullable=False),
            sa.Column("object_type", sa.String(30), server_default="", nullable=False),
            sa.Column("object_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("is_read", sa.Boolean(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    if "private_conversations" not in tables:
        op.create_table(
            "private_conversations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_low_id", sa.Integer(), nullable=False),
            sa.Column("user_high_id", sa.Integer(), nullable=False),
            sa.Column("last_message_id", sa.Integer(), nullable=True),
            sa.Column("last_message_at", sa.DateTime(), nullable=True),
            sa.Column("last_sender_id", sa.Integer(), nullable=True),
            sa.Column("low_last_read_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("high_last_read_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("low_cleared_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("high_cleared_id", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "user_low_id", "user_high_id", name="uq_private_conversations_pair"
            ),
        )
    if "private_messages" not in tables:
        op.create_table(
            "private_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("conversation_id", sa.Integer(), nullable=False),
            sa.Column("sender_id", sa.Integer(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("status", sa.String(20), server_default="normal", nullable=False),
            sa.Column("moderation_note", sa.String(500), nullable=True),
            sa.Column("client_request_id", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "sender_id", "client_request_id", name="uq_private_messages_sender_client_req"
            ),
        )
    if "message_blocks" not in tables:
        op.create_table(
            "message_blocks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("blocker_id", sa.Integer(), nullable=False),
            sa.Column("blocked_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "blocker_id", "blocked_id", name="uq_message_blocks_pair"
            ),
        )

    # MySQL 不支持 CREATE INDEX IF NOT EXISTS（0003 的写法在 MySQL 8 会报 1064）；
    # 这里改为先查现有索引名再创建，SQLite / MySQL 都安全且可重复执行。
    for name, table_name, cols in _INDEX_SPECS:
        existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name)}
        if name not in existing_indexes:
            op.create_index(name, table_name, cols)

    tables = set(sa.inspect(bind).get_table_names())
    if "users" in tables:
        user_existing = {c["name"] for c in sa.inspect(bind).get_columns("users")}
        for name, col_type, default in _USER_COLUMNS:
            if name not in user_existing:
                op.add_column(
                    "users",
                    sa.Column(name, col_type, nullable=False, server_default=default),
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table_name in _NEW_TABLES:
        if table_name in tables:
            op.drop_table(table_name)

    if "users" in tables:
        user_existing = {c["name"] for c in sa.inspect(bind).get_columns("users")}
        with op.batch_alter_table("users") as batch:
            for name, _, _ in reversed(_USER_COLUMNS):
                if name in user_existing:
                    batch.drop_column(name)
