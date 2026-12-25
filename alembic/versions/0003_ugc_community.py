"""UGC 社区与个人空间公开隐私：评价、统一评论、点赞、举报表，以及隐私与站内评分列。

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26

包含：
- 新表 content_reviews（短评/长评）、ugc_comments（作品/资讯/评价统一两层评论）、
  ugc_votes（有用/点赞）、ugc_reports（举报队列）；
- users 新增 profile_public / show_bio_public / show_collections_public /
  show_reviews_public 四个隐私开关（NOT NULL DEFAULT 1）与 muted_until（发言禁言截止）；
- contents 新增 ugc_score / ugc_score_count（站内社区评分聚合，与 Bangumi rating 分开）。

全部 DDL 做表/列存在性判断：历史库若已由 init_db 的 ensure_ugc_columns 预补列也能正常接入。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_TABLES = ("ugc_reports", "ugc_votes", "ugc_comments", "content_reviews")

_USER_COLUMNS = (
    ("profile_public", sa.Boolean(), "1"),
    ("show_bio_public", sa.Boolean(), "1"),
    ("show_collections_public", sa.Boolean(), "1"),
    ("show_reviews_public", sa.Boolean(), "1"),
    ("muted_until", sa.DateTime(), None),
)
_CONTENT_COLUMNS = (
    ("ugc_score", sa.Float(), None),
    ("ugc_score_count", sa.Integer(), "0"),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "content_reviews" not in tables:
        op.create_table(
            "content_reviews",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("content_id", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("title", sa.String(120), nullable=True),
            sa.Column("score", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(20), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("like_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("reply_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column(
                "moderation_status",
                sa.String(20),
                server_default="published",
                nullable=False,
            ),
            sa.Column("moderation_note", sa.String(500), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "user_id", "content_id", "kind", name="uq_content_reviews_user_content_kind"
            ),
        )
    if "ugc_comments" not in tables:
        op.create_table(
            "ugc_comments",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("target_type", sa.String(10), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("parent_id", sa.Integer(), nullable=True),
            sa.Column("reply_to_user_id", sa.Integer(), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("status", sa.String(20), server_default="published", nullable=False),
            sa.Column("moderation_note", sa.String(500), nullable=True),
            sa.Column("like_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("client_request_id", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "user_id", "client_request_id", name="uq_ugc_comments_user_client_req"
            ),
        )
    if "ugc_votes" not in tables:
        op.create_table(
            "ugc_votes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("target_type", sa.String(20), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "user_id", "target_type", "target_id", name="uq_ugc_votes_user_target"
            ),
        )
    if "ugc_reports" not in tables:
        op.create_table(
            "ugc_reports",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("reporter_id", sa.Integer(), nullable=False),
            sa.Column("target_type", sa.String(20), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(500), nullable=False),
            sa.Column("status", sa.String(20), server_default="pending", nullable=False),
            sa.Column("handled_by", sa.Integer(), nullable=True),
            sa.Column("handled_at", sa.DateTime(), nullable=True),
            sa.Column("handle_note", sa.String(500), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "reporter_id", "target_type", "target_id", name="uq_ugc_reports_reporter_target"
            ),
        )

    index_specs = (
        ("ix_content_reviews_list", "content_reviews", ["content_id", "kind", "moderation_status", "id"]),
        ("ix_content_reviews_user_created", "content_reviews", ["user_id", "created_at"]),
        ("ix_content_reviews_moderation", "content_reviews", ["moderation_status", "created_at"]),
        ("ix_ugc_comments_target_root", "ugc_comments", ["target_type", "target_id", "parent_id", "status"]),
        ("ix_ugc_comments_parent", "ugc_comments", ["parent_id", "id"]),
        ("ix_ugc_comments_user_created", "ugc_comments", ["user_id", "created_at"]),
        ("ix_ugc_comments_status_created", "ugc_comments", ["status", "created_at"]),
        ("ix_ugc_votes_target", "ugc_votes", ["target_type", "target_id"]),
        ("ix_ugc_votes_user_created", "ugc_votes", ["user_id", "created_at"]),
        ("ix_ugc_reports_status_created", "ugc_reports", ["status", "created_at"]),
        ("ix_ugc_reports_target", "ugc_reports", ["target_type", "target_id"]),
    )
    for name, table_name, cols in index_specs:
        op.create_index(name, table_name, cols, if_not_exists=True)

    # 重新 inspect 刷新表清单，并容忍极简历史库只有部分表的情况（缺表跳过不硬改）。
    tables = set(sa.inspect(bind).get_table_names())
    if "users" in tables:
        user_existing = {c["name"] for c in sa.inspect(bind).get_columns("users")}
        for name, col_type, default in _USER_COLUMNS:
            if name not in user_existing:
                op.add_column(
                    "users",
                    sa.Column(
                        name, col_type,
                        nullable=default is None,
                        server_default=default,
                    ),
                )
    if "contents" in tables:
        content_existing = {c["name"] for c in sa.inspect(bind).get_columns("contents")}
        for name, col_type, default in _CONTENT_COLUMNS:
            if name not in content_existing:
                op.add_column(
                    "contents",
                    sa.Column(
                        name, col_type,
                        nullable=default is None,
                        server_default=default,
                    ),
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table_name in _NEW_TABLES:
        if table_name in tables:
            op.drop_table(table_name)

    if "users" in tables:
        user_existing = {c["name"] for c in inspector.get_columns("users")}
        with op.batch_alter_table("users") as batch:
            for name, _, _ in reversed(_USER_COLUMNS):
                if name in user_existing:
                    batch.drop_column(name)
    if "contents" in tables:
        content_existing = {c["name"] for c in inspector.get_columns("contents")}
        with op.batch_alter_table("contents") as batch:
            for name, _, _ in reversed(_CONTENT_COLUMNS):
                if name in content_existing:
                    batch.drop_column(name)
