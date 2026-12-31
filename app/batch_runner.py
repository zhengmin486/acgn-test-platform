"""批次异步调度器：把整批执行放到后台线程，HTTP 立即返回批次号。

设计约束：
- 单进程内串行：一个 ``threading.Lock`` + 共享单线程池，避免同一进程并发点两次
  跑出两个重叠批次（重叠批次会互相污染 TestClient 的 session cookie 与统计）。
- 跨进程防重：数据库里若存在未收尾的 ``status='running'`` 批次，直接拒绝新批次；
  超过 ``testcase_stale_batch_minutes`` 的残留批次视为上次进程异常退出，标 failed 后接管。
- worker 用调用方 ``db.get_bind()`` 构造独立会话：既不在请求结束后复用已关闭的
  session，又能自动跟随测试里 get_db 覆盖到的临时库，不误写本地库。
- 失败告警是可选运维能力，任何异常都只记日志，绝不影响批次状态收尾。
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import mailer, runner
from app.config import settings
from app.models import ExecutionBatch, ExecutionRecord

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="acgn-batch")
_lock = threading.Lock()


class BatchAlreadyRunning(RuntimeError):
    """已有批次正在执行，拒绝重复触发。"""


def active_batch(db: Session) -> ExecutionBatch | None:
    """取当前仍处于 running 的批次（若有）。"""
    return db.scalar(
        select(ExecutionBatch)
        .where(ExecutionBatch.status == "running")
        .order_by(ExecutionBatch.id.desc())
        .limit(1)
    )


def _reclaim_stale(db: Session, batch: ExecutionBatch) -> None:
    """把疑似进程异常退出的残留 running 批次收尾为 failed。"""
    threshold = datetime.now() - timedelta(minutes=max(1, settings.testcase_stale_batch_minutes))
    if batch.started_at and batch.started_at < threshold:
        batch.status = "failed"
        batch.error = "批次疑似因进程重启中断，已由新批次接管"
        batch.finished_at = datetime.now()
        db.commit()
        logger.warning("回收残留 running 批次 #%s", batch.id)


def start_batch_async(db: Session, case_ids: list[int] | None = None) -> ExecutionBatch:
    """创建 running 批次并投递后台执行，立即返回批次对象。

    抢不到进程内锁或库里已有 running 批次时抛 ``BatchAlreadyRunning``。
    ``case_ids`` 传入时只跑该子集（勾选执行），None 为全部启用用例。
    """
    if not _lock.acquire(blocking=False):
        raise BatchAlreadyRunning("已有批次正在执行，请等待完成后再试")

    try:
        existing = active_batch(db)
        if existing is not None:
            _reclaim_stale(db, existing)
            existing = active_batch(db)
        if existing is not None:
            raise BatchAlreadyRunning(f"批次 #{existing.id} 仍在执行，请等待完成后再试")

        batch = ExecutionBatch(started_at=datetime.now(), status="running")
        db.add(batch)
        db.commit()
        db.refresh(batch)
        bind = db.get_bind()
        factory = sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)

        try:
            _executor.submit(_worker, batch.id, factory, list(case_ids) if case_ids is not None else None)
        except Exception:
            batch.status = "failed"
            batch.error = "后台执行调度失败"
            batch.finished_at = datetime.now()
            db.commit()
            raise
        return batch
    except Exception:
        _lock.release()
        raise


def _alert_summary(db: Session, batch: ExecutionBatch) -> dict:
    """拼装告警摘要：基础统计 + 前几条失败样例。"""
    examples = list(
        db.scalars(
            select(ExecutionRecord)
            .where(ExecutionRecord.batch_id == batch.id, ExecutionRecord.passed.is_(False))
            .order_by(ExecutionRecord.id)
            .limit(10)
        )
    )
    pass_rate = None
    if batch.case_set:
        from app.models import batch_pass_rate

        pass_rate = batch_pass_rate(batch)
    return {
        "batch_id": batch.id,
        "status": batch.status,
        "total": batch.total,
        "passed": batch.passed,
        "failed": batch.failed,
        "pass_rate": pass_rate,
        "started_at": batch.started_at.isoformat(sep=" ", timespec="seconds") if batch.started_at else "",
        "finished_at": batch.finished_at.isoformat(sep=" ", timespec="seconds") if batch.finished_at else "",
        "error": batch.error,
        "failed_examples": [f"{r.case_name}：{r.error or '失败'}" for r in examples],
    }


def _worker(batch_id: int, factory: sessionmaker, case_ids: list[int] | None = None) -> None:
    """后台线程入口：执行批次、收尾状态机、按需告警，最后释放锁。"""
    db: Session = factory()
    try:
        batch = db.get(ExecutionBatch, batch_id)
        if batch is None:
            logger.error("异步批次 #%s 不存在，跳过执行", batch_id)
            return
        try:
            runner.run_batch(db, batch=batch, case_ids=case_ids)
        except Exception as exc:  # 批次级兜底，必须收尾状态机
            logger.exception("异步批次 #%s 执行异常", batch_id)
            db.rollback()
            batch = db.get(ExecutionBatch, batch_id)
            if batch is not None:
                batch.status = "failed"
                batch.error = f"{type(exc).__name__}: {exc}"[:500]
                batch.finished_at = datetime.now()
                db.commit()

        # 失败或异常批次发一次告警；告警失败只记日志。
        batch = db.get(ExecutionBatch, batch_id)
        if batch is not None and (batch.failed > 0 or batch.status == "failed") and not batch.alert_sent:
            try:
                ok, msg = mailer.send_test_batch_alert(_alert_summary(db, batch))
                batch.alert_sent = True
                db.commit()
                logger.info("批次 #%s 告警结果：%s（%s）", batch_id, ok, msg)
            except Exception:
                logger.exception("批次 #%s 告警发送异常（不影响批次结果）", batch_id)
    finally:
        db.close()
        _lock.release()


def batch_status(db: Session, batch_id: int) -> dict | None:
    """供页面轮询的批次进度；返回 None 表示批次不存在。"""
    batch = db.get(ExecutionBatch, batch_id)
    if batch is None:
        return None
    executed = db.scalar(
        select(func.count()).select_from(ExecutionRecord).where(ExecutionRecord.batch_id == batch_id)
    ) or 0
    return {
        "id": batch.id,
        "status": batch.status,
        "total": batch.total,
        "passed": batch.passed,
        "failed": batch.failed,
        "executed_so_far": executed,
        "finished_at": batch.finished_at.isoformat(sep=" ", timespec="seconds") if batch.finished_at else None,
        "error": batch.error,
    }
