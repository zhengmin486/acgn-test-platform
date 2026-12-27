"""测试平台加固专项（0005）：响应体断言、超时看门狗、异步批次与精选用例覆盖。"""

import time

from alembic.config import Config
from sqlalchemy import inspect, text
from test_batches import _create, batch_env  # noqa: F401 —— pytest fixture

from alembic import command
from app import case_assertions, case_discovery, crud, db_migrate, runner
from app.config import settings


def test_assertion_operators_and_normalization():
    """断言三元组校验与五种操作符：JSON 字段 + HTML 全文包含。"""
    payload = '{"items": [{"id": 7, "name": "星海", "score": 8.5, "ok": true}], "total": 1}'
    assert case_assertions.evaluate(payload, "items.0.id", "exists", "")[0] is True
    assert case_assertions.evaluate(payload, "items.9.id", "exists", "")[0] is False
    assert case_assertions.evaluate(payload, "items", "not_empty", "")[0] is True
    assert case_assertions.evaluate(payload, "items.0.name", "equals", "星海")[0] is True
    assert case_assertions.evaluate(payload, "items.0.id", "equals", "7")[0] is True
    assert case_assertions.evaluate(payload, "items.0.id", "equals", "8")[0] is False
    assert case_assertions.evaluate(payload, "items.0.name", "contains", "星")[0] is True
    assert case_assertions.evaluate(payload, "items.0.score", "gte", "8")[0] is True
    assert case_assertions.evaluate(payload, "items.0.score", "gte", "9")[0] is False
    assert case_assertions.evaluate(payload, "items.0.ok", "equals", "true")[0] is True

    # HTML 全文包含：field 为空、op=contains
    assert case_assertions.evaluate("<div>space-stats</div>", None, "contains", "space-stats")[0] is True
    assert case_assertions.evaluate("<div>space-stats</div>", None, "contains", "nope")[0] is False

    assert case_assertions.normalize_assertion("", "", "") == (None, None, None, None)
    assert case_assertions.normalize_assertion("", "contains", "文本")[3] is None
    assert case_assertions.normalize_assertion("items", "badop", "")[3] is not None
    assert case_assertions.normalize_assertion("items", "equals", "")[3] is not None


def test_case_create_validates_assertion(batch_env):  # noqa: F811
    """API 创建用例时断言三元组由 TestCaseCreate 统一校验。"""
    client = batch_env.client
    resp = _create(client, assert_field="items", assert_op="not_empty")
    assert resp.status_code == 201
    assert resp.json()["assert_field"] == "items"
    assert resp.json()["assert_op"] == "not_empty"

    bad = _create(client, assert_field="items", assert_op="equals", assert_value="")
    assert bad.status_code == 422


def test_assertion_failure_recorded_with_excerpt(batch_env, monkeypatch):  # noqa: F811
    """响应体断言失败判 fail、带 ERR_ASSERT 前缀与摘录，不误判为通过。"""
    client = batch_env.client
    _create(client, name="健康检查断言", assert_field="status", assert_op="equals", assert_value="unexpected")
    resp = client.post("/api/batches")
    assert resp.status_code == 201
    assert resp.json()["failed"] == 1
    db = batch_env.session_factory()
    try:
        run = db.query(runner.ExecutionRecord).first()
        assert run.passed is False
        assert runner.ERR_ASSERT in run.error
        assert "ok" in (run.response_excerpt or "")
    finally:
        db.close()


def test_assertion_pass_when_status_and_body_match(batch_env):  # noqa: F811
    """状态码与断言都通过时，批次通过率 100%。"""
    client = batch_env.client
    _create(client, name="健康检查通过", assert_field="status", assert_op="equals", assert_value="ok")
    body = client.post("/api/batches").json()
    assert body["passed"] == 1 and body["failed"] == 0


def test_timeout_watchdog_fails_without_killing_batch(batch_env, monkeypatch):  # noqa: F811
    """单条执行超时记失败并继续，整批不卡死。"""
    monkeypatch.setattr(settings, "testcase_exec_timeout_seconds", 1)
    real_send = runner._send_request

    def slow_send(case, request_path, identity, token):
        if request_path == "/api/health":
            time.sleep(2.5)
        return real_send(case, request_path, identity, token)

    monkeypatch.setattr(runner, "_send_request", slow_send)
    client = batch_env.client
    _create(client, name="超时用例", path="/api/health")
    _create(client, name="正常用例", path="/api/contents")
    body = client.post("/api/batches").json()
    assert body["total"] == 2 and body["failed"] == 1 and body["passed"] == 1
    db = batch_env.session_factory()
    try:
        errs = [r.error or "" for r in db.query(runner.ExecutionRecord).all()]
        assert any(runner.ERR_TIMEOUT in e for e in errs)
    finally:
        db.close()


def test_async_batch_status_and_concurrency(batch_env, monkeypatch):  # noqa: F811
    """异步批次立即返回、可轮询进度，重复触发返回 409，完成后状态 finished。"""
    monkeypatch.setattr(settings, "testcase_async_batch", True)
    monkeypatch.setattr(settings, "testcase_alert_email", "")
    client = batch_env.client
    _create(client)

    resp = client.post("/api/batches/async")
    assert resp.status_code == 202
    payload = resp.json()
    assert payload["status"] == "running"
    batch_id = payload["batch_id"]

    # 立即再触发应被拒（进程内锁或 running 门禁）
    second = client.post("/api/batches/async")
    assert second.status_code == 409

    deadline = time.time() + 10
    status = None
    while time.time() < deadline:
        status = client.get(f"/api/batches/{batch_id}/status").json()
        if status["status"] != "running":
            break
        time.sleep(0.1)
    assert status is not None and status["status"] == "finished"
    assert status["executed_so_far"] == 1
    assert client.get(f"/batches/{batch_id}").status_code == 200
    assert client.get("/batches").status_code == 200


def test_failed_async_batch_sends_alert_once(batch_env, monkeypatch):  # noqa: F811
    """失败批次触发一次告警并置 alert_sent，不重复发送。"""
    from app import mailer

    calls = []
    monkeypatch.setattr(mailer, "send_test_batch_alert", lambda summary: calls.append(summary) or (True, "ok"))
    client = batch_env.client
    _create(client, expected_status=404)  # /api/health 实际 200 → 失败
    resp = client.post("/api/batches/async")
    batch_id = resp.json()["batch_id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        status = client.get(f"/api/batches/{batch_id}/status").json()
        if status["status"] != "running":
            break
        time.sleep(0.1)
    assert status["status"] == "finished" and status["failed"] == 1
    assert len(calls) == 1
    assert calls[0]["failed_examples"]


def test_curated_and_anomaly_plans_and_generate_page(batch_env):  # noqa: F811
    """精选用例与异常用例可预览、勾选落库，生成页与用例页正常渲染。"""
    client = batch_env.client
    page = client.get("/testcases/generate")
    assert page.status_code == 200
    assert "精选用例候选" in page.text
    assert "异常用例候选" in page.text

    db = batch_env.session_factory()
    try:
        curated = case_discovery.build_curated_plan(db)
        assert curated["add"]
        keys = [case_discovery._curated_key(i) for i in curated["add"][:3]]
        summary = case_discovery.apply_curated_plan(db, keys)
        assert summary["added"] == 3
        cases = crud.list_cases(db)
        assert any(c.assert_op for c in cases)

        anomaly = case_discovery.build_anomaly_plan(db)
        akey = case_discovery._anomaly_key(anomaly["add"][0])
        assert case_discovery.apply_anomaly_plan(db, [akey])["added"] == 1
    finally:
        db.close()


def test_0005_migration_columns_and_legacy_status(tmp_path):
    """0005 在 ORM 全量表上降级回 0004 再升回：列正确往返，历史批次默认 finished。"""
    from app.database import build_engine

    engine = build_engine(f"sqlite:///{tmp_path / 'tp0005.db'}")
    try:
        crud.init_db(engine)
        cfg = Config("alembic.ini")
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.stamp(cfg, "0005")
            command.downgrade(cfg, "0004")
        cols_0004 = {c["name"] for c in inspect(engine).get_columns("test_batches")}
        assert "status" not in cols_0004
        assert db_migrate.run_migrations(engine) == db_migrate.head_revision()
        cols = {c["name"] for c in inspect(engine).get_columns("test_batches")}
        assert {"status", "error", "alert_sent"} <= cols
        with engine.connect() as conn:
            assert conn.execute(text("select status from test_batches limit 1")).scalar() in (None, "finished")
        case_cols = {c["name"] for c in inspect(engine).get_columns("test_cases")}
        assert {"assert_field", "assert_op", "assert_value"} <= case_cols
        run_cols = {c["name"] for c in inspect(engine).get_columns("test_runs")}
        assert "response_excerpt" in run_cols
    finally:
        engine.dispose()
