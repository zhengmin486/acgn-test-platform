"""数据库迁移（Alembic）与启动引导测试：全部使用独立临时 SQLite，不触碰本地开发库。

覆盖：
- 全新空库：create_all 建全表 + stamp head，不写入任何种子数据（迁移与播种分离）；
- 历史老库（有业务表、无 alembic_version、缺历史列与投稿新列）：补历史列兜底、保留旧数据；
- 已提前补过新列但未登记 Alembic 的库（旧版 init_db 的产物，如 local_dev.db 现状）：平滑 stamp + upgrade；
- 已接入 Alembic 的库：只走 upgrade head，绝不回退 stamp；降级到 0001 后能正常升回 0002；
- DB_AUTO_MIGRATE=false 的版本门禁与显式迁移命令（scripts/migrate.py）；
- SQLite 跨进程迁移文件锁的互斥性。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.orm import sessionmaker

from alembic import command
from app import db_migrate
from app.config import settings
from app.database import Base, build_engine
from app.models import Content, User
from scripts import migrate as migrate_script

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def make_engine():
    engines = []

    def _make(path: Path):
        engine = build_engine(f"sqlite:///{path}")
        engines.append(engine)
        return engine

    yield _make
    for engine in engines:
        engine.dispose()


def _columns(engine, table: str) -> set[str]:
    return {col["name"] for col in inspect(engine).get_columns(table)}


class TestRunMigrations:
    def test_fresh_empty_db_creates_schema_without_seeding(self, tmp_path, make_engine):
        engine = make_engine(tmp_path / "fresh.db")
        rev = db_migrate.run_migrations(engine)

        assert rev == db_migrate.head_revision()
        tables = set(inspect(engine).get_table_names())
        # 42 张业务表 + alembic_version
        assert len(tables) == len(Base.metadata.tables) + 1
        assert "alembic_version" in tables
        assert {
            "base_snapshot", "clear_fields", "reason", "source_url",
            "tags", "cover_image_url", "user_read_at",
        } <= _columns(engine, "content_submissions")
        assert "manual_fields" in _columns(engine, "contents")

        # 迁移只管结构，不应顺手写假数据
        session_factory = sessionmaker(bind=engine)
        with session_factory() as db:
            assert db.query(Content).count() == 0

        # 再跑一次幂等
        assert db_migrate.run_migrations(engine) == rev

    def test_legacy_db_backfills_historical_columns_and_keeps_rows(self, tmp_path, make_engine):
        engine = make_engine(tmp_path / "legacy.db")
        with engine.begin() as conn:
            # 模拟一个很早的历史库：只有最基础的 contents / content_submissions 列
            conn.execute(text(
                "CREATE TABLE contents (id INTEGER PRIMARY KEY, title VARCHAR(255), "
                "type VARCHAR(20), summary TEXT, rating FLOAT)"
            ))
            conn.execute(text(
                "INSERT INTO contents (id, title, type, summary, rating) "
                "VALUES (1, '老作品', 'anime', '旧简介', 8.5)"
            ))
            conn.execute(text(
                "CREATE TABLE content_submissions (id INTEGER PRIMARY KEY, "
                "kind VARCHAR(10), title VARCHAR(255), status VARCHAR(20))"
            ))
            conn.execute(text(
                "INSERT INTO content_submissions (id, kind, title, status) "
                "VALUES (7, 'update', '老作品', 'pending')"
            ))

        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()

        # 历史兜底链补的列与本次新列都在
        assert "image_url" in _columns(engine, "contents")
        assert "year" in _columns(engine, "contents")
        assert {"year", "media", "base_snapshot", "reason"} <= _columns(engine, "content_submissions")

        with engine.connect() as conn:
            row = conn.execute(text("SELECT title, summary, manual_fields FROM contents WHERE id=1")).fetchone()
            sub_status = conn.execute(text("SELECT status FROM content_submissions WHERE id=7")).scalar()
        assert row == ("老作品", "旧简介", None)
        assert sub_status == "pending"
        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()

    def test_already_ensured_db_without_version_stamps_cleanly(self, tmp_path, make_engine):
        """模拟 local_dev.db 现状：列已提前由 init_db 补齐，但没有 alembic_version。"""
        engine = make_engine(tmp_path / "ensured.db")
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(bind=engine)
        with session_factory() as db:
            db.add(Content(
                title="已有作品", type="anime", summary="保留简介", rating=8.0,
                episodes=12, manual_fields=["episodes"],
            ))
            db.commit()

        assert db_migrate.current_revision(engine) is None
        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
        assert db_migrate.current_revision(engine) == db_migrate.head_revision()

        with session_factory() as db:
            content = db.query(Content).one()
            assert content.episodes == 12
            assert content.manual_fields == ["episodes"]

    def test_onboarded_db_upgrades_without_stamp_rollback(
        self, tmp_path, make_engine, monkeypatch
    ):
        engine = make_engine(tmp_path / "onboarded.db")
        db_migrate.run_migrations(engine)

        # 把版本记录停在 0001（模拟已接入 Alembic、还有一个增量待执行）
        cfg = db_migrate._alembic_config()
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.stamp(cfg, "0001")
            if conn.in_transaction():
                conn.commit()

        calls: list[str] = []
        original_stamp = command.stamp

        def _spy_stamp(*args, **kwargs):
            calls.append("stamp")
            return original_stamp(*args, **kwargs)

        monkeypatch.setattr(db_migrate.command, "stamp", _spy_stamp)
        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
        assert calls == []  # 已接入库绝不能重新 stamp

    def test_downgrade_0001_and_reupgrade_keeps_data(self, tmp_path, make_engine):
        engine = make_engine(tmp_path / "down.db")
        db_migrate.run_migrations(engine)
        session_factory = sessionmaker(bind=engine)
        with session_factory() as db:
            db.add(Content(title="数据行", type="novel", summary="正文", rating=7.0))
            db.commit()

        cfg = db_migrate._alembic_config()
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0001")
            if conn.in_transaction():
                conn.commit()

        assert "base_snapshot" not in _columns(engine, "content_submissions")
        assert "manual_fields" not in _columns(engine, "contents")
        assert db_migrate.current_revision(engine) == "0001"

        # 回到 0001 后走 run_migrations，upgrade 分支把 0002 重新应用回来
        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
        assert "base_snapshot" in _columns(engine, "content_submissions")
        assert "manual_fields" in _columns(engine, "contents")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT summary FROM contents")).scalar() == "正文"


class TestStartupGateAndScript:
    def test_auto_migrate_false_blocks_unmigrated_db_without_touching_it(
        self, tmp_path, make_engine, monkeypatch
    ):
        engine = make_engine(tmp_path / "gated.db")
        Base.metadata.create_all(engine)
        monkeypatch.setattr(settings, "db_auto_migrate", False)

        with pytest.raises(RuntimeError, match="scripts/migrate.py"):
            db_migrate.bootstrap_startup(engine)
        assert db_migrate.current_revision(engine) is None

        # 显式迁移完成后，关闭自动迁移也能正常启动并做空表播种
        monkeypatch.setattr(settings, "seed_demo_data", True)
        db_migrate.run_migrations(engine)
        db_migrate.bootstrap_startup(engine)
        session_factory = sessionmaker(bind=engine)
        with session_factory() as db:
            assert db.query(Content).count() > 0
            assert db.query(User).count() >= 2

    def test_bootstrap_startup_seeds_and_is_idempotent(self, tmp_path, make_engine, monkeypatch):
        engine = make_engine(tmp_path / "boot.db")
        monkeypatch.setattr(settings, "db_auto_migrate", True)
        monkeypatch.setattr(settings, "seed_demo_data", False)

        assert db_migrate.bootstrap_startup(engine) == 0
        session_factory = sessionmaker(bind=engine)
        with session_factory() as db:
            # seed_demo_data=false 不写演示作品，但初始账号照常建立
            assert db.query(Content).count() == 0
            assert db.query(User).count() >= 2
        assert db_migrate.bootstrap_startup(engine) == 0
        assert db_migrate.current_revision(engine) == db_migrate.head_revision()

    def test_migrate_script_upgrade_current_check(self, tmp_path):
        db_url = f"sqlite:///{tmp_path / 'cli.db'}"
        # 空库尚未迁移时 check 退出码为 1
        assert migrate_script.main(["check", "--database-url", db_url]) == 1
        assert migrate_script.main(["current", "--database-url", db_url]) == 0
        assert migrate_script.main(["upgrade", "--database-url", db_url]) == 0
        assert migrate_script.main(["check", "--database-url", db_url]) == 0

        # 不带 --database-url 时默认读 settings.database_url（这里 monkeypatch 环境等价验证）
        engine = build_engine(db_url)
        try:
            assert db_migrate.current_revision(engine) == db_migrate.head_revision()
        finally:
            engine.dispose()


class TestMigrationLock:
    def test_sqlite_file_lock_blocks_other_process(self, tmp_path, make_engine):
        db_file = tmp_path / "locked.db"
        engine = make_engine(db_file)
        holder = db_migrate.migration_lock(engine, timeout=2.0)
        holder.__enter__()
        try:
            # 另起一个独立 Python 进程尝试抢锁，超时参数 0.5s，应当失败退出
            code = (
                "from app.database import build_engine\n"
                "from app.db_migrate import migration_lock\n"
                f"e = build_engine(r'sqlite:///{db_file.as_posix()}')\n"
                "with migration_lock(e, timeout=0.5):\n"
                "    pass\n"
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            assert proc.returncode != 0
            assert "迁移锁超时" in proc.stderr
        finally:
            holder.__exit__(None, None, None)

        # 释放锁之后新进程就能正常拿到锁并跑迁移
        db_url = f"sqlite:///{db_file.as_posix()}"
        assert migrate_script.main(["upgrade", "--database-url", db_url]) == 0


def test_0003_upgrade_and_downgrade_on_orm_schema(tmp_path, make_engine):
    """已接入 Alembic 的库从 head 降级回 0002 再升回最新：0003 的新表与新列正确往返。"""
    from alembic import command

    engine = make_engine(tmp_path / "ugc_0003.db")
    db_migrate.run_migrations(engine)
    assert "ugc_comments" in inspect(engine).get_table_names()
    assert "profile_public" in _columns(engine, "users")

    cfg = db_migrate._alembic_config()
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0002")
        if conn.in_transaction():
            conn.commit()

    assert "ugc_comments" not in inspect(engine).get_table_names()
    assert "content_reviews" not in inspect(engine).get_table_names()
    assert "profile_public" not in _columns(engine, "users")
    assert "ugc_score" not in _columns(engine, "contents")
    assert db_migrate.current_revision(engine) == "0002"

    assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
    assert "ugc_comments" in inspect(engine).get_table_names()
    assert "profile_public" in _columns(engine, "users")
    assert "ugc_score" in _columns(engine, "contents")


def test_0006_messaging_upgrade_and_downgrade_roundtrip(tmp_path, make_engine):
    """消息与私信四张新表及 users 三个偏好列随 0006 正确降级与恢复。"""
    from alembic import command

    engine = make_engine(tmp_path / "messaging_0006.db")
    db_migrate.run_migrations(engine)
    new_tables = {"notifications", "private_conversations", "private_messages", "message_blocks"}
    assert new_tables <= set(inspect(engine).get_table_names())
    assert {"message_policy", "notify_reply", "notify_vote"} <= _columns(engine, "users")

    cfg = db_migrate._alembic_config()
    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0005")
        if conn.in_transaction():
            conn.commit()

    assert new_tables.isdisjoint(inspect(engine).get_table_names())
    assert "message_policy" not in _columns(engine, "users")
    assert "notify_reply" not in _columns(engine, "users")
    assert db_migrate.current_revision(engine) == "0005"

    assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
    assert new_tables <= set(inspect(engine).get_table_names())
    assert "created_by" in _columns(engine, "private_conversations")
    assert {"message_policy", "notify_reply", "notify_vote"} <= _columns(engine, "users")
