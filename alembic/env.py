"""Alembic 环境入口：统一从 settings.database_url 或调用方注入的连接取库连接。

两种用法：
1. 应用内 / scripts/migrate.py 通过 app.db_migrate 调用：传入 config.attributes["connection"]，
   直接复用外层 Engine 的连接与锁，不另建连接池；
2. 命令行直接跑 `alembic current` / `alembic history` 等只读或已接入库操作：
   回退用 settings.database_url 自建引擎（空库首次建库请走 scripts/migrate.py upgrade，
   因为 0001 是历史基线标记，本身不负责给全新空库建表）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from sqlalchemy import Connection, Engine

from alembic import context

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 导入全部模型注册到 Base.metadata（本项目的 ORM 模型集中在 app/models.py）。
import app.models  # noqa: F401
from app.config import settings
from app.database import Base, build_engine

config = context.config


def _configure(connection: Connection) -> None:
    dialect_name = connection.dialect.name
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_type=True,
        # SQLite 的 ALTER 能力受限，未来涉及改列/删列时由 batch 模式自动重建表。
        render_as_batch=(dialect_name == "sqlite"),
        transactional_ddl=(dialect_name == "sqlite"),
    )


def run_migrations_offline() -> None:
    url = settings.database_url
    context.configure(
        url=url,
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    external_conn = config.attributes.get("connection")
    if external_conn is not None:
        _configure(external_conn)
        with context.begin_transaction():
            context.run_migrations()
        return

    url = config.attributes.get("database_url") or settings.database_url
    engine: Engine = build_engine(url)
    try:
        with engine.connect() as connection:
            _configure(connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
