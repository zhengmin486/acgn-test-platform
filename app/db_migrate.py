"""数据库结构迁移与启动引导：Alembic 版本管理 + 跨进程迁移锁。

三种库状态的首次 / 后续迁移路径（由 run_migrations 自动识别）：
1. 全新空库（除 alembic_version 外无任何表）：按当前 Base.metadata create_all 建全表，
   直接 stamp 到 head —— 当前模型已包含最新全部列，无需重放历史增量；
2. 历史老库（有业务表、无 alembic_version 版本记录）：
   - 先执行 crud.ensure_legacy_schema_guards 把历史 ensure_* 列/索引/回填补齐；
   - 再 stamp 到基线 0001，随后 upgrade head；
   - 增量迁移本身带列存在性判断，因此像 local_dev.db 这样「已被旧 init_db 提前补过
     投稿新列、但还没登记过 Alembic 版本」的库也能平滑接入，不会重复加列；
3. 已接入 Alembic 的库（alembic_version 有版本记录）：绝不回退 stamp，直接 upgrade head。

并发安全：
- MySQL 用数据库级命名锁 GET_LOCK（按连接串去密码后哈希命名，跨机器、跨 worker 互斥）；
- SQLite 用数据库文件旁的 .migrate.lock 文件锁（进程崩溃由操作系统自动释放句柄锁）。
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command
from app import crud
from app.config import settings
from app.database import Base

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_DIR = PROJECT_ROOT / "alembic"
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"

# Alembic 接入前的历史结构基线版本号（见 alembic/versions/0001_baseline.py）。
BASELINE_REVISION = "0001"
DEFAULT_LOCK_TIMEOUT = 60.0


def _alembic_config() -> Config:
    cfg = Config(str(ALEMBIC_INI))
    # 写绝对路径，保证服务从非项目根目录启动时也能正确定位迁移脚本。
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("version_locations", str(ALEMBIC_DIR / "versions"))
    return cfg


def _state(engine: Engine) -> tuple[str | None, list[str]]:
    """在独立短连接里读取 (当前 Alembic 版本, 业务表列表)，返回前关闭连接、结束事务。"""
    with engine.connect() as conn:
        tables = [t for t in inspect(conn).get_table_names() if t != "alembic_version"]
        current = MigrationContext.configure(connection=conn).get_current_revision()
    return current, tables


def current_revision(engine: Engine) -> str | None:
    """返回数据库当前记录的 Alembic 版本；未接入或版本表为空时返回 None。"""
    return _state(engine)[0]


def head_revision() -> str:
    """返回迁移脚本目录中的最新版本号（不访问数据库）。"""
    return ScriptDirectory.from_config(_alembic_config()).get_current_head()


@contextlib.contextmanager
def _posix_file_lock(fd: int, timeout: float, label: str) -> Iterator[None]:
    import fcntl

    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"等待数据库迁移锁超时（{label}）") from None
            time.sleep(0.2)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _windows_file_lock(fd: int, timeout: float, label: str) -> Iterator[None]:
    import msvcrt

    deadline = time.monotonic() + timeout
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"等待数据库迁移锁超时（{label}）") from None
            time.sleep(0.2)
    try:
        yield
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def _sqlite_file_lock(lock_path: Path, timeout: float) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 锁文件保留不删除：删文件会让等待中的旧句柄与新打开的文件不再是同一把锁。
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        if os.name == "nt":
            with _windows_file_lock(fd, timeout, str(lock_path)):
                yield
        else:
            with _posix_file_lock(fd, timeout, str(lock_path)):
                yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _mysql_named_lock(engine: Engine, timeout: float) -> Iterator[None]:
    # GET_LOCK 是 MySQL 实例级锁，由持有它的这条独立连接一直拿着；
    # 迁移本身走 Alembic 自己的连接也能被这把锁保护住其他进程的并发迁移。
    lock_key = hashlib.sha1(
        engine.url.render_as_string(hide_password=True).encode("utf-8")
    ).hexdigest()[:24]
    name = f"acgn_mig_{lock_key}"
    with engine.connect() as lock_conn:
        got = lock_conn.execute(
            text("SELECT GET_LOCK(:name, :timeout)"),
            {"name": name, "timeout": max(1, int(timeout))},
        ).scalar()
        if got != 1:
            raise RuntimeError(f"等待 MySQL 迁移命名锁超时：{name}")
        try:
            yield
        finally:
            lock_conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})


@contextlib.contextmanager
def migration_lock(engine: Engine, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """按数据库类型选择跨进程迁移锁。"""
    url = make_url(engine.url)
    backend = url.get_backend_name()
    if backend == "mysql":
        with _mysql_named_lock(engine, timeout):
            yield
        return

    db_name = url.database or ""
    # 内存 SQLite 只在当前进程当前连接内存在，不涉及跨进程文件库竞争。
    if backend == "sqlite" and (not db_name or db_name == ":memory:" or "mode=memory" in db_name):
        yield
        return

    path_hint = db_name if backend == "sqlite" else hashlib.sha1(
        engine.url.render_as_string(hide_password=True).encode("utf-8")
    ).hexdigest()[:16]
    lock_path = Path(f"{Path(path_hint).resolve()}.migrate.lock")
    with _sqlite_file_lock(lock_path, timeout):
        yield


def run_migrations(engine: Engine, *, lock_timeout: float = DEFAULT_LOCK_TIMEOUT) -> str:
    """把数据库迁移到最新 Alembic 版本（自动处理空库建表与老库基线接入），返回最终版本。"""
    with migration_lock(engine, timeout=lock_timeout):
        # 放在锁内重新读状态：避免排队期间别的进程已经完成建表/迁移，导致重复 stamp。
        current, app_tables = _state(engine)
        cfg = _alembic_config()

        if current is not None:
            logger.info("数据库当前迁移版本 %s，执行 alembic upgrade head", current)
            with engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                if conn.in_transaction():
                    conn.commit()
        elif not app_tables:
            # 全新空库：当前 models 已包含所有历史与最新列，直接建表后 stamp head。
            Base.metadata.create_all(bind=engine)
            with engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.stamp(cfg, "head")
                if conn.in_transaction():
                    conn.commit()
        else:
            # 历史库首次接入：先跑旧兜底链补齐全部历史列（使用独立事务，外层不留打开的连接）。
            added = crud.ensure_legacy_schema_guards(engine)
            if added:
                logger.info("历史库首次接入：补入历史缺失列/索引 %s", ", ".join(added))
            with engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.stamp(cfg, BASELINE_REVISION)
                command.upgrade(cfg, "head")
                if conn.in_transaction():
                    conn.commit()

        final = current_revision(engine)
        expected = head_revision()
        if final != expected:
            raise RuntimeError(f"迁移完成后版本校验不一致：当前 {final}，期望 {expected}")
        return final


def ensure_schema_migrated(engine: Engine) -> None:
    """DB_AUTO_MIGRATE=false 时的启动门禁：版本不在 head 就拒绝启动并给出明确操作指引。"""
    current, _ = _state(engine)
    expected = head_revision()
    if current != expected:
        shown = current or "未接入 Alembic"
        raise RuntimeError(
            f"数据库结构版本不是最新（当前：{shown}，最新：{expected}）。"
            "请先执行 `python scripts/migrate.py upgrade` 完成迁移后再启动服务，"
            "或确认环境变量 DB_AUTO_MIGRATE=true。"
        )


def bootstrap_startup(engine: Engine) -> int:
    """服务启动入口：先做结构迁移/版本校验，再做空表初始播种，返回内容播种行数。

    把迁移与播种拆成两步：结构变更失败时直接抛错，不会在结构不全的库里写种子数据。
    """
    if settings.db_auto_migrate:
        run_migrations(engine)
    else:
        ensure_schema_migrated(engine)
    return crud.seed_initial_data(engine)
