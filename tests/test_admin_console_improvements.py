"""管理后台优化（2026-12-31）回归测试：

- 批次通过率光杆 % 修复与桌面汉堡隐藏
- 内容管理 / 站点设置总览导航与待办角标
- 作品列表运营筛选 / 排序 / 页码回退
- 站长后台直改作品（manual_fields 保护 + approved 备查、不占待审与防刷）
- 角色管理搜索筛选与下拉改角色
- 测试平台路径前缀筛选、批量启停与勾选子集批量执行
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models import (
    Article,
    Base,
    Content,
    ContentSubmission,
    ExecutionBatch,
    ExecutionRecord,
    TestCase,
    User,
)
from app import crud
from tests.auth_helpers import create_accounts, login_as_admin, login_as_user


@pytest.fixture
def env(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'console.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    testing_session = sessionmaker(bind=engine, expire_on_commit=False)
    create_accounts(testing_session, admin=True, user=True)
    with testing_session() as db:
        db.add_all([
            Content(title="魔法少女小圆", type="anime", summary="简介甲", rating=8.5,
                    rating_count=100, image_url="/covers/a.jpg", bangumi_id=101),
            Content(title="孤独摇滚", type="anime", summary="简介乙", rating=0.0,
                    rating_count=None, image_url=None, bangumi_id=None),
            Content(title="测试轻小说", type="novel", summary="简介丙", rating=7.2,
                    rating_count=20, image_url="/covers/b.jpg", bangumi_id=102),
        ])
        db.commit()

    def override_get_db():
        db = testing_session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    admin = TestClient(app)
    login_as_admin(admin)
    user = TestClient(app)
    login_as_user(user)
    guest = TestClient(app)
    with testing_session() as db:
        crud.create_user(db, username="console_owner", password="owner-pass-123", role="owner")
    owner = TestClient(app)
    login_resp = owner.post("/login", data={"username": "console_owner", "password": "owner-pass-123"})
    assert login_resp.status_code in (200, 303)
    try:
        yield SimpleNamespace(
            admin=admin, owner=owner, user=user, guest=guest,
            session_factory=testing_session,
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------- 批次通过率与桌面壳 ----------


def test_batches_page_renders_real_pass_rate(env):
    with env.session_factory() as db:
        db.add(ExecutionBatch(total=4, passed=3, failed=1, case_set=None))
        db.commit()
    body = env.admin.get("/batches").text
    assert "75.0%" in body
    assert 'class="rate-bar"' in body
    assert "> %</td>" not in body


def test_testcases_toggler_wrapped_for_desktop_hide(env):
    body = env.admin.get("/testcases").text
    assert 'class="d-lg-none"' in body
    idx_wrap = body.index('class="d-lg-none"')
    idx_btn = body.index('class="navbar-toggler nav-burger"', idx_wrap)
    assert idx_btn - idx_wrap < 120


# ---------- 总览导航与角标 ----------


def test_overview_todo_and_navigation(env):
    with env.session_factory() as db:
        uid = db.scalar(select(User.id).where(User.username != "admin").limit(1))
        db.add(ContentSubmission(
            user_id=uid, kind="create", title="待审新作", content_type="anime",
            summary="提案简介", rating=0.0, status="pending",
        ))
        db.commit()

    body = env.admin.get("/manage").text
    assert "<h1" in body and "内容管理</h1>" in body
    assert "subnav-group" in body and 'href="/manage/sync/runs"' in body
    # 总览待办卡片展示作品待审数 1（导航里也同步出现角标）
    assert 'todo-num text-danger">1<' in body
    assert 'badge text-bg-danger ms-1">1</span>' in body

    admin_home = env.admin.get("/admin").text
    assert "data-subnav" in admin_home and 'href="/admin"' in admin_home


# ---------- 作品筛选与排序 ----------


def test_contents_ops_filter_sort_and_page_clamp(env):
    no_cover = env.admin.get("/manage/contents?ops=no_cover").text
    assert "孤独摇滚" in no_cover and "魔法少女小圆" not in no_cover
    assert "1 条作品" in no_cover or ">1</span> 条作品" in no_cover

    no_bgm = env.admin.get("/manage/contents?ops=no_bangumi").text
    assert "孤独摇滚" in no_bgm and "测试轻小说" not in no_bgm

    newest = env.admin.get("/manage/contents?sort=newest").text
    assert newest.index("测试轻小说") < newest.index("魔法少女小圆")

    # 页码远超末页时自动收回第 1 页而不是给空白页
    clamped = env.admin.get("/manage/contents?page=999")
    assert clamped.status_code == 200
    assert "魔法少女小圆" in clamped.text


# ---------- 后台直改作品 ----------


def _first_content_id(env, title="魔法少女小圆") -> int:
    with env.session_factory() as db:
        return db.scalar(select(Content.id).where(Content.title == title))


def test_admin_direct_edit_applies_immediately_and_records_audit(env):
    cid = _first_content_id(env)
    resp = env.admin.post(
        f"/manage/contents/{cid}/edit",
        data={
            "title": "魔法少女小圆（修正版）",
            "type": "anime",
            "summary": "后台直接修正后的简介",
            "year": "2011",
            "media": "TV",
            "episodes": "",  # 显式清空话数
            "source_material": "原创",
            "tags": "魔法少女, 致郁",
            "reason": "核对源站话数有误",
            "next_action": "stay",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/manage/contents/{cid}/edit?saved=1"

    with env.session_factory() as db:
        c = db.get(Content, cid)
        assert c.title == "魔法少女小圆（修正版）"
        assert c.summary == "后台直接修正后的简介"
        assert c.year == 2011 and c.media == "TV" and c.episodes is None
        assert set(c.manual_fields or []) >= {"year", "media", "episodes", "source_material"}
        # 评分未被手改
        assert c.rating == 8.5
        # 备查记录直接是 approved，不进入待审队列
        pending = db.scalar(select(func.count()).select_from(ContentSubmission)
                            .where(ContentSubmission.status == "pending")) or 0
        assert pending == 0
        audit = db.scalar(select(ContentSubmission).where(
            ContentSubmission.applied_content_id == cid))
        assert audit is not None and audit.status == "approved"
        assert audit.review_note == "后台直接修改（免审生效）"
        assert audit.user_read_at is not None
        assert audit.base_snapshot["title"] == "魔法少女小圆"

    # 标签已替换
    tags = crud_tags(env, cid)
    assert set(tags) == {"魔法少女", "致郁"}

    # 编辑页打开能看到保存成功提示与新值
    page = env.admin.get(resp.headers["location"])
    assert page.status_code == 200
    assert "已保存并立即生效" in page.text and "魔法少女小圆（修正版）" in page.text


def crud_tags(env, cid) -> list[str]:
    from app import crud
    with env.session_factory() as db:
        return crud.list_content_tags(db, cid)


def test_admin_direct_edit_rejects_duplicate_title_and_non_staff(env):
    cid = _first_content_id(env, "孤独摇滚")
    other_title = "魔法少女小圆"
    resp = env.admin.post(
        f"/manage/contents/{cid}/edit",
        data={"title": other_title, "type": "anime", "summary": "简介", "next_action": "stay"},
    )
    assert resp.status_code == 400
    assert "同名" in resp.text
    with env.session_factory() as db:
        assert db.get(Content, cid).title == "孤独摇滚"

    # 普通用户与游客都不能走后台直改
    denied = env.user.post(
        f"/manage/contents/{cid}/edit",
        data={"title": "越权改", "type": "anime", "summary": "x"},
    )
    assert denied.status_code == 403
    assert env.guest.get(f"/manage/contents/{cid}/edit", follow_redirects=False).status_code == 303


# ---------- 角色管理 ----------


def test_roles_search_filter_and_single_form_update(env):
    with env.session_factory() as db:
        target = db.scalar(select(User).where(User.role == "user").limit(1))
        target_id = target.id

    page = env.owner.get("/admin/roles?role=admin").text
    assert "调整角色" in page and "<select" in page
    assert env.owner.get("/admin/roles?q=no-such-user-xyz").status_code == 200
    assert "没有符合条件的账号" in env.owner.get("/admin/roles?q=no-such-user-xyz").text

    resp = env.owner.post(
        f"/admin/roles/{target_id}",
        data={"role": "admin"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with env.session_factory() as db:
        assert db.get(User, target_id).role == "admin"


# ---------- 测试平台批量执行与启停 ----------


def test_testcases_prefix_filter_batch_toggle_and_selected_run(env, monkeypatch):
    admin = env.admin
    admin.post("/api/testcases", json={
        "name": "健康检查A", "method": "GET", "path": "/api/health",
        "expected_status": 200, "enabled": True,
    })
    admin.post("/api/testcases", json={
        "name": "内容接口B", "method": "GET", "path": "/api/contents",
        "expected_status": 200, "enabled": True,
    })
    with env.session_factory() as db:
        pending_case = TestCase(
            name="待确认接口C", method="GET", path="/api/health",
            expected_status=200, enabled=False, case_status="pending_review",
        )
        db.add(pending_case)
        db.commit()
        cases = list(db.scalars(select(TestCase).order_by(TestCase.id)))
        ids = [c.id for c in cases]
        pending_id = pending_case.id

    # 路径前缀筛选
    filtered = admin.get("/testcases?path_prefix=/api/health").text
    assert "健康检查A" in filtered and "待确认接口C" in filtered
    assert "内容接口B" not in filtered

    # 批量停用全部启用用例
    resp = admin.post(
        "/testcases/batch-toggle",
        data={"ids": ids, "enabled_action": "disable"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with env.session_factory() as db:
        assert all(not db.get(TestCase, i).enabled for i in ids)

    # 批量启用：跳过待确认那条
    resp = admin.post(
        "/testcases/batch-toggle",
        data={"ids": ids, "enabled_action": "enable"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with env.session_factory() as db:
        assert db.get(TestCase, ids[0]).enabled is True
        assert db.get(TestCase, ids[1]).enabled is True
        assert db.get(TestCase, pending_id).enabled is False

    # 勾选子集执行（同步执行分支，进程内真实请求）
    monkeypatch.setattr(settings, "testcase_async_batch", False)
    resp = admin.post(
        "/testcases/batch-execute",
        data={"ids": [ids[0]]},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/batches/")
    with env.session_factory() as db:
        batch = db.scalar(select(ExecutionBatch).order_by(ExecutionBatch.id.desc()).limit(1))
        runs = list(db.scalars(select(ExecutionRecord).where(ExecutionRecord.batch_id == batch.id)))
        assert len(runs) == 1 and runs[0].case_id == ids[0]

    # 只勾选停用/待确认用例时不建空批次
    before = None
    with env.session_factory() as db:
        before = db.scalar(select(func.count()).select_from(ExecutionBatch))
    resp = admin.post(
        "/testcases/batch-execute",
        data={"ids": [pending_id]},
        follow_redirects=False,
    )
    assert resp.status_code == 303 and "error=" in resp.headers["location"]
    with env.session_factory() as db:
        after = db.scalar(select(func.count()).select_from(ExecutionBatch))
        assert after == before


# ---------- 重复函数定义合并：count_articles / mark_email_verified ----------


def test_count_articles_default_published_vs_admin_all(env):
    from datetime import datetime

    from app import crud

    with env.session_factory() as db:
        db.add_all([
            Article(title="已发布资讯A", summary="s1", body="b1", is_published=True),
            Article(title="已发布资讯B", summary="s2", body="b2", is_published=True),
            Article(title="未发布草稿C", summary="s3", body="b3", is_published=False),
        ])
        db.commit()

    with env.session_factory() as db:
        assert crud.count_articles(db) == 2
        assert crud.count_articles(db, published_only=False) == 3

    # 内容管理总览显示含未发布的全部资讯数（3）
    overview = env.admin.get("/manage").text
    assert 'stat-inline">3<' in overview


def test_mark_email_verified_single_definition_works(env):
    from app import crud

    with env.session_factory() as db:
        u = db.scalar(select(User).where(User.role == "user").limit(1))
        u.email_verified = False
        u.email_verified_at = None
        db.commit()
        crud.mark_email_verified(db, u)
        assert u.email_verified is True and u.email_verified_at is not None
