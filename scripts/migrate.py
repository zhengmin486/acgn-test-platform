"""显式数据库迁移命令：升级结构、查看当前版本、检查是否已是最新。

用法示例（在仓库根目录执行）：
    # 迁移到最新版本（空库自动建表；历史老库先补历史列再接入 Alembic；已接入库直接 upgrade head）
    python scripts/migrate.py upgrade
    # 指定另一个数据库 URL 迁移（例如本地迁移线上 MySQL，先确认已做备份）
    python scripts/migrate.py upgrade --database-url "mysql+pymysql://user:pass@host/db?charset=utf8mb4"
    # 查看当前库记录的版本与最新脚本版本
    python scripts/migrate.py current
    # 部署流水线门禁检查：不在最新版本返回退出码 1
    python scripts/migrate.py check

生产库执行 upgrade 前请先用 mysqldump（或 scripts/backup_db.py 备份 SQLite）备份数据。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# 直接运行本脚本时把项目根加入 sys.path；同时支持 python -m scripts.migrate。
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings
from app.database import build_engine
from app.db_migrate import (
    current_revision,
    ensure_schema_migrated,
    head_revision,
    run_migrations,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="数据库结构迁移工具（Alembic）")
    sub = parser.add_subparsers(dest="command")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--database-url",
        default=None,
        help="目标数据库连接串；默认取 .env / 环境变量 DATABASE_URL",
    )

    p_upgrade = sub.add_parser("upgrade", parents=[common], help="迁移数据库到最新版本")
    p_upgrade.add_argument(
        "--lock-timeout",
        type=float,
        default=120.0,
        help="等待其他进程释放迁移锁的最长秒数（默认 120）",
    )
    sub.add_parser("current", parents=[common], help="显示当前版本与最新版本")
    sub.add_parser("check", parents=[common], help="校验数据库是否已在最新版本")

    # 不带子命令时默认执行 upgrade，兼容有人直接 python scripts/migrate.py。
    args = parser.parse_args(argv)
    action = args.command or "upgrade"
    if args.command is None:
        # 无子命令时补齐公共参数的默认值。
        args.database_url = None
        args.lock_timeout = 120.0

    db_url = args.database_url or settings.database_url
    # SQLite 给足 busy_timeout：迁移期间若线上/本地服务仍在跑读请求，不会立刻报 database is locked。
    engine = build_engine(db_url, busy_timeout=30.0) if db_url.startswith("sqlite") else build_engine(db_url)
    try:
        if action == "upgrade":
            final = run_migrations(engine, lock_timeout=args.lock_timeout)
            print(f"迁移完成：当前版本 {final}（最新脚本版本 {head_revision()}）")
            return 0
        if action == "current":
            cur = current_revision(engine)
            head = head_revision()
            print(f"当前数据库版本：{cur or '未接入 Alembic'}")
            print(f"最新脚本版本：  {head}")
            return 0
        if action == "check":
            try:
                ensure_schema_migrated(engine)
            except RuntimeError as exc:
                print(f"检查未通过：{exc}", file=sys.stderr)
                return 1
            print(f"检查通过：数据库已在最新版本 {current_revision(engine)}")
            return 0
    finally:
        engine.dispose()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
