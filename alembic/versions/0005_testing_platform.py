"""测试平台加固：异步批次状态机、断言能力与执行摘录。

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-26

- test_batches.status：批次状态 queued/running/finished/failed，历史批次默认 finished；
- test_batches.error：批次级异常摘要；
- test_batches.alert_sent：失败告警是否已发送，避免重复告警；
- test_cases.assert_field / assert_op / assert_value：响应体断言三元组，NULL 表示只比状态码；
- test_runs.response_excerpt：断言取到的实际值摘要，便于排错。

列均做存在性判断，兼容已手工补过列的库；downgrade 按反向清理。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_COLUMNS = (
    ("test_batches", "status", sa.String(20), False, "finished"),
    ("test_batches", "error", sa.Text(), True, None),
    ("test_batches", "alert_sent", sa.Boolean(), False, "0"),
    ("test_cases", "assert_field", sa.String(120), True, None),
    ("test_cases", "assert_op", sa.String(20), True, None),
    ("test_cases", "assert_value", sa.String(200), True, None),
    ("test_runs", "response_excerpt", sa.Text(), True, None),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table_name, col_name, col_type, nullable, default in _ADD_COLUMNS:
        if table_name not in tables:
            continue
        cols = {c["name"] for c in inspector.get_columns(table_name)}
        if col_name not in cols:
            op.add_column(
                table_name,
                sa.Column(col_name, col_type, nullable=nullable, server_default=default),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table_name, col_name, _type, _nullable, _default in reversed(_ADD_COLUMNS):
        if table_name not in tables:
            continue
        cols = {c["name"] for c in sa.inspect(bind).get_columns(table_name)}
        if col_name in cols:
            with op.batch_alter_table(table_name) as batch:
                batch.drop_column(col_name)
