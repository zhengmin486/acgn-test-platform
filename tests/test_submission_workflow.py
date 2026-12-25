"""作品申请 / 资料修改社区共建流程：增量补丁、冲突选边、清空语义、封面上传、撤回重提、防刷与 Bangumi 联动。

外部请求（Bangumi 拉取与远端封面下载）一律 monkeypatch 掉，不访问真实网络；
数据库与封面目录都用 tmp_path 隔离。
"""

import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import bangumi_meta, crud, media
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Content, ContentSubmission
from auth_helpers import (
    create_accounts,
    login,
    login_as_admin,
    login_as_user,
)


def _png_bytes(color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (6, 8), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'workflow.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
    db = TestingSession()
    try:
        crud.seed_if_empty(db)
        content = crud.get_content(db, 1)
        content.year = 2021
        content.media = "TV"
        content.episodes = 12
        content.source_material = "漫画原作"
        content.summary = "原始简介"
        db.commit()
    finally:
        db.close()
    create_accounts(TestingSession)
    db = TestingSession()
    try:
        crud.create_user(
            db, username="other_user", password="other-pass-123", role=crud.ROLE_USER
        )
    finally:
        db.close()

    cover_dir = tmp_path / "covers"
    monkeypatch.setattr(settings, "cover_storage_dir", str(cover_dir), raising=False)
    # 测试不触发后台容量巡检扫描真实目录。
    monkeypatch.setattr("app.submission_pages.maybe_enforce_storage_caps", lambda: None)

    def override_get_db():
        session = TestingSession()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield SimpleNamespace(
            client=TestClient(app, follow_redirects=False),
            session_factory=TestingSession,
            cover_dir=cover_dir,
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


def _get_row(sf, submission_id: int) -> ContentSubmission:
    db = sf()
    try:
        return crud.get_content_submission(db, submission_id)
    finally:
        db.close()


def _pending(sf):
    db = sf()
    try:
        return crud.list_content_submissions(
            db, status=crud.SUBMISSION_STATUS_PENDING
        )[1]
    finally:
        db.close()


class TestIncrementalPatchAndConflicts:
    def test_unchanged_fields_not_overwritten_by_stale_snapshot(self, env):
        """提交后别人改了简介，通过只改了年份的申请不会把简介回滚。"""
        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": "原始简介", "year": "2024"},
        )
        assert resp.status_code == 303
        sub_id = _pending(env.session_factory)[0].id

        # 审核期间管理员 / 导入链路改了简介和话数
        db = env.session_factory()
        try:
            c = crud.get_content(db, 1)
            c.summary = "审核期间别人改的新简介"
            c.episodes = 13
            db.commit()
        finally:
            db.close()

        login_as_admin(env.client)
        resp = env.client.post(f"/manage/submissions/{sub_id}/approve")
        assert "decided=ok" in resp.headers["location"]

        db = env.session_factory()
        try:
            c = crud.get_content(db, 1)
            assert c.year == 2024
            assert c.summary == "审核期间别人改的新简介"
            assert c.episodes == 13
        finally:
            db.close()

    def test_conflict_blocks_quick_approve_and_detail_choice_applies(self, env):
        """同字段并发冲突：列表快速通过拦截；详情页可选保留线上或采用提案。"""
        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": "用户提案简介", "year": "2024"},
        )
        sub_id = _pending(env.session_factory)[0].id

        db = env.session_factory()
        try:
            c = crud.get_content(db, 1)
            c.summary = "管理员中途改的简介"
            db.commit()
        finally:
            db.close()

        login_as_admin(env.client)
        list_quick = env.client.post(
            f"/manage/submissions/{sub_id}/approve",
            data={"return_status": "pending"},
        )
        assert "decided=error" in list_quick.headers["location"]
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_PENDING

        detail = env.client.get(f"/submissions/{sub_id}")
        assert detail.status_code == 200
        assert 'name="resolution__summary"' in detail.text
        assert "管理员中途改的简介" in detail.text

        # 选「保留当前线上简介」，但年份修改仍要应用
        keep = env.client.post(
            f"/manage/submissions/{sub_id}/approve",
            data={"origin": "detail", "resolution__summary": "current"},
        )
        assert keep.status_code == 303
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_APPROVED

        db = env.session_factory()
        try:
            c = crud.get_content(db, 1)
            assert c.summary == "管理员中途改的简介"
            assert c.year == 2024
            assert "summary" not in (c.manual_fields or [])
        finally:
            db.close()

    def test_conflict_choice_proposal_wins(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": "用户提案简介"},
        )
        sub_id = _pending(env.session_factory)[0].id
        db = env.session_factory()
        try:
            crud.get_content(db, 1).summary = "中途简介"
            db.commit()
        finally:
            db.close()

        login_as_admin(env.client)
        env.client.post(
            f"/manage/submissions/{sub_id}/approve",
            data={"origin": "detail", "resolution__summary": "proposal"},
        )
        db = env.session_factory()
        try:
            assert crud.get_content(db, 1).summary == "用户提案简介"
        finally:
            db.close()


class TestDiffAccuracy:
    def test_summary_diff_after_80_chars_detected_and_full_text_shown(self, env):
        old_summary = "前" * 120 + "旧结尾"
        new_summary = "前" * 120 + "新结尾"
        db = env.session_factory()
        try:
            crud.get_content(db, 1).summary = old_summary
            db.commit()
        finally:
            db.close()

        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": new_summary},
        )
        sub_id = _pending(env.session_factory)[0].id

        db = env.session_factory()
        try:
            diff = {
                d["field"]: d
                for d in crud.submission_diff(
                    crud.get_content_submission(db, sub_id), crud.get_content(db, 1)
                )
            }
            assert diff["summary"]["changed"] is True
        finally:
            db.close()

        login_as_admin(env.client)
        detail = env.client.get(f"/submissions/{sub_id}")
        assert "新结尾" in detail.text
        assert "旧结尾" in detail.text


class TestDuplicateGuards:
    def test_duplicate_pending_create_title_rejected_at_submit(self, env):
        login_as_user(env.client)
        r1 = env.client.post(
            "/submit",
            data={"title": "同名新番", "type": "anime", "summary": "简介甲"},
        )
        assert r1.status_code == 303
        login_as_user(env.client)
        login_as_admin(env.client)  # 换管理员也提同样名字
        r2 = env.client.post(
            "/submit",
            data={"title": "同名新番", "type": "anime", "summary": "简介乙"},
        )
        assert r2.status_code == 400
        assert "正在审核中" in r2.text

    def test_approve_create_blocked_if_title_appears_during_review(self, env):
        """提交新增后、审核前 Bangumi 导入了同名作品：审核不能落出第二条。"""
        login_as_user(env.client)
        env.client.post(
            "/submit", data={"title": "撞名测试作", "type": "anime", "summary": "简介"}
        )
        sub_id = _pending(env.session_factory)[0].id

        db = env.session_factory()
        try:
            db.add(Content(title="撞名测试作", type="anime", summary="外部导入", rating=8.0))
            db.commit()
        finally:
            db.close()

        login_as_admin(env.client)
        resp = env.client.post(
            f"/manage/submissions/{sub_id}/approve",
            data={"origin": "detail"},
        )
        assert "decided=error" in resp.headers["location"]
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_PENDING
        db = env.session_factory()
        try:
            count = db.scalar(
                select(func.count()).select_from(Content).where(Content.title == "撞名测试作")
            )
            assert count == 1
        finally:
            db.close()

    def test_update_rename_to_other_work_title_rejected(self, env):
        db = env.session_factory()
        try:
            other = Content(title="别的作品", type="anime", summary="简介", rating=7.0)
            db.add(other)
            db.commit()
        finally:
            db.close()

        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/edit",
            data={"title": "别的作品", "type": "anime", "summary": "新简介"},
        )
        assert resp.status_code == 400
        assert "已有同名作品" in resp.text


class TestOptionalClearSemantics:
    def test_clear_checkbox_sets_field_to_none_on_approve(self, env):
        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/edit",
            data={
                "title": "星海航线",
                "type": "anime",
                "summary": "原始简介",
                "media": "",
                "clear_media": "1",
            },
        )
        assert resp.status_code == 303
        row = _pending(env.session_factory)[0]
        assert row.media is None
        assert row.clear_fields == ["media"]

        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{row.id}/approve")
        db = env.session_factory()
        try:
            c = crud.get_content(db, 1)
            assert c.media is None
            assert "media" in (c.manual_fields or [])
            # 没动的年份保留
            assert c.year == 2021
        finally:
            db.close()

    def test_value_and_clear_together_rejected_400(self, env):
        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/edit",
            data={
                "title": "星海航线",
                "type": "anime",
                "summary": "原始简介",
                "media": "剧场版",
                "clear_media": "1",
            },
        )
        assert resp.status_code == 400
        assert "二选一" in resp.text
        assert _pending(env.session_factory) == []

    def test_edit_form_optional_inputs_blank_with_current_placeholder(self, env):
        login_as_user(env.client)
        html = env.client.get("/contents/1/edit").text
        # 年份不再预填 2021，而是空值 + placeholder 显示当前值
        assert 'id="sub-year" name="year" type="number"' in html
        assert 'value="2021"' not in html
        assert "当前：2021" in html


class TestWithdrawResubmitAndSpace:
    def test_success_banner_and_unread_result_banner(self, env):
        login_as_user(env.client)
        resp = env.client.post(
            "/submit", data={"title": "新作品展示", "type": "anime", "summary": "简介"}
        )
        page = env.client.get(resp.headers["location"])
        assert "新增作品申请已提交" in page.text
        assert ">评分</th>" not in page.text

        sub_id = _pending(env.session_factory)[0].id
        login_as_admin(env.client)
        env.client.post(
            f"/manage/submissions/{sub_id}/reject", data={"note": "资料不足"}
        )

        # 用户在其他 Tab 也能看到未读结果角标
        login_as_user(env.client)
        fav = env.client.get("/me?tab=favorites")
        assert "条新结果" in fav.text
        # 打开作品申请 Tab 看到说明并标记已读
        tab = env.client.get("/me?tab=submissions")
        assert "出了新的审核结果" in tab.text
        assert "资料不足" in tab.text
        again = env.client.get("/me?tab=favorites")
        assert "条新结果" not in again.text

    def test_withdraw_and_resubmit_from_copy_and_ownership(self, env):
        login_as_user(env.client)
        env.client.post(
            "/submit",
            data={"title": "撤回测试作", "type": "anime", "summary": "初稿简介", "reason": "理由A", "tags": "科幻, 原创"},
        )
        sub_id = _pending(env.session_factory)[0].id

        # 别人不能撤回你的申请
        login_as_admin(env.client)  # staff 但不是该单 owner 时走本人撤回接口也应拒绝
        env.client.post(f"/me/submissions/{sub_id}/withdraw")
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_PENDING

        login_as_user(env.client)
        w = env.client.post(f"/me/submissions/{sub_id}/withdraw")
        assert w.status_code == 303
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_WITHDRAWN

        # 基于原稿预填
        form_page = env.client.get(f"/submit?from_id={sub_id}")
        assert form_page.status_code == 200
        assert "正在基于第" in form_page.text
        assert "初稿简介" in form_page.text
        assert "理由A" in form_page.text

        # 重提生成新记录，旧记录保留 withdrawn
        r2 = env.client.post(
            "/submit",
            data={"title": "撤回测试作（修订）", "type": "anime", "summary": "二稿简介"},
        )
        assert r2.status_code == 303
        assert _get_row(env.session_factory, sub_id).status == crud.SUBMISSION_STATUS_WITHDRAWN
        assert len(_pending(env.session_factory)) == 1

        # 状态筛选
        filtered = env.client.get("/me?tab=submissions&sub_status=withdrawn")
        assert "撤回测试作</a>" in filtered.text or "撤回测试作" in filtered.text

    def test_detail_page_permissions(self, env):
        login_as_user(env.client)
        env.client.post(
            "/submit", data={"title": "权限测试作", "type": "anime", "summary": "简介"}
        )
        sub_id = _pending(env.session_factory)[0].id
        assert env.client.get(f"/submissions/{sub_id}").status_code == 200

        login(env.client, "other_user", "other-pass-123")
        assert env.client.get(f"/submissions/{sub_id}").status_code == 404

        login_as_admin(env.client)
        detail = env.client.get(f"/submissions/{sub_id}")
        assert detail.status_code == 200
        assert "审核处理" in detail.text


class TestAntiSpamAndMetadataFields:
    def test_identical_pending_payload_rejected(self, env):
        login_as_user(env.client)
        payload = {"title": "重复单测试", "type": "anime", "summary": "同一份简介"}
        assert env.client.post("/submit", data=payload).status_code == 303
        dup = env.client.post("/submit", data=payload)
        assert dup.status_code == 400
        assert "完全相同" in dup.text

    def test_hourly_limit_and_pending_cap(self, env, monkeypatch):
        monkeypatch.setattr(crud, "SUBMISSION_RATE_LIMIT", 2)
        login_as_user(env.client)
        assert env.client.post("/submit", data={"title": "频限A", "type": "anime", "summary": "a"}).status_code == 303
        assert env.client.post("/submit", data={"title": "频限B", "type": "anime", "summary": "b"}).status_code == 303
        third = env.client.post("/submit", data={"title": "频限C", "type": "anime", "summary": "c"})
        assert third.status_code == 400
        assert "提交太频繁" in third.text

    def test_source_url_scheme_validation(self, env):
        login_as_user(env.client)
        bad = env.client.post(
            "/submit",
            data={"title": "坏链接", "type": "anime", "summary": "简介", "source_url": "javascript:alert(1)"},
        )
        assert bad.status_code == 400
        assert "http://" in bad.text

        ok = env.client.post(
            "/submit",
            data={"title": "好链接", "type": "anime", "summary": "简介", "source_url": "https://bgm.tv/subject/12345"},
        )
        assert ok.status_code == 303
        row = _pending(env.session_factory)[0]
        assert crud.parse_bangumi_subject_id(row.source_url) == 12345

        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{row.id}/approve")
        detail = env.client.get(f"/submissions/{row.id}")
        assert 'value="12345"' in detail.text

    def test_tag_suggestion_merge_and_replace(self, env):
        db = env.session_factory()
        try:
            crud.replace_content_tags(db, 1, ["治愈", "日常"])
        finally:
            db.close()

        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": "原始简介", "tags": "科幻, 日常"},
        )
        sub_id = _pending(env.session_factory)[0].id

        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{sub_id}/approve", data={"tag_mode": "merge"})
        db = env.session_factory()
        try:
            tags = crud.list_content_tags(db, 1)
            assert "治愈" in tags and "日常" in tags and "科幻" in tags
        finally:
            db.close()

        env.client.post(
            "/contents/1/edit",
            data={"title": "星海航线", "type": "anime", "summary": "原始简介", "tags": "悬疑"},
        )
        sub2 = _pending(env.session_factory)[0].id
        env.client.post(f"/manage/submissions/{sub2}/approve", data={"tag_mode": "replace"})
        db = env.session_factory()
        try:
            assert crud.list_content_tags(db, 1) == ["悬疑"]
        finally:
            db.close()


class TestCoverProposalAndAdminFlow:
    def test_cover_upload_approve_keeps_file_and_reject_removes_it(self, env):
        login_as_user(env.client)
        # 第一份：通过审核，封面落到新作品上且文件保留
        r1 = env.client.post(
            "/submit",
            data={"title": "封面通过作", "type": "anime", "summary": "简介"},
            files={"cover": ("c.png", _png_bytes("blue"), "image/png")},
        )
        assert r1.status_code == 303
        row1 = _pending(env.session_factory)[0]
        assert row1.cover_image_url.startswith("/covers/")
        cover_file1 = env.cover_dir / row1.cover_image_url.rpartition("/")[2]
        assert cover_file1.exists()

        # 待审封面在容量清理免死名单里
        db = env.session_factory()
        try:
            assert cover_file1.name in crud.list_cover_reference_names(db)
        finally:
            db.close()

        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{row1.id}/approve")
        row1_after = _get_row(env.session_factory, row1.id)
        assert row1_after.applied_content_id is not None
        db = env.session_factory()
        try:
            assert crud.get_content(db, row1_after.applied_content_id).image_url == row1.cover_image_url
        finally:
            db.close()
        assert cover_file1.exists()

        # 第二份：被驳回，暂存封面删除且字段清空
        login_as_user(env.client)
        r2 = env.client.post(
            "/submit",
            data={"title": "封面驳回作", "type": "anime", "summary": "简介"},
            files={"cover": ("c.png", _png_bytes("green"), "image/png")},
        )
        assert r2.status_code == 303
        row2 = _pending(env.session_factory)[0]
        cover_file2 = env.cover_dir / row2.cover_image_url.rpartition("/")[2]
        assert cover_file2.exists()

        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{row2.id}/reject", data={"note": "不用这张"})
        row2_after = _get_row(env.session_factory, row2.id)
        assert row2_after.cover_image_url is None
        assert not cover_file2.exists()

    def test_validation_failure_removes_staged_cover(self, env):
        login_as_user(env.client)
        resp = env.client.post(
            "/submit",
            data={"title": "  ", "type": "anime", "summary": "简介"},  # 空标题触发 400
            files={"cover": ("c.png", _png_bytes(), "image/png")},
        )
        assert resp.status_code == 400
        assert not env.cover_dir.exists() or list(env.cover_dir.glob("*.png")) == []

    def test_deleted_target_disabled_in_list_and_cannot_approve(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={"title": "目标要删", "type": "anime", "summary": "新简介"},
        )
        sub_id = _pending(env.session_factory)[0].id
        db = env.session_factory()
        try:
            db.delete(crud.get_content(db, 1))
            db.commit()
        finally:
            db.close()

        login_as_admin(env.client)
        html = env.client.get("/manage/submissions?status=pending").text
        assert "目标已删除，无法通过" in html
        assert f'value="{sub_id}"' not in html.split("</thead>")[1].split("cell-actions")[0]

        detail = env.client.get(f"/submissions/{sub_id}")
        assert "目标已删除，无法通过" in detail.text

    def test_list_approve_stays_on_queue_and_detail_approve_jumps_next(self, env):
        login_as_user(env.client)
        for t in ("队列甲", "队列乙"):
            env.client.post("/submit", data={"title": t, "type": "anime", "summary": "简介"})
        ids = [r.id for r in _pending(env.session_factory)]
        ids.sort()

        login_as_admin(env.client)
        # 列表快速通过带 return_status，回到 pending 队列
        r1 = env.client.post(
            f"/manage/submissions/{ids[0]}/approve",
            data={"return_status": "pending", "return_page": "1"},
        )
        assert "status=pending" in r1.headers["location"]
        assert "decided=ok" in r1.headers["location"]

        # 详情页通过最后一条，队列空了回到 pending 列表并带 done=1
        r2 = env.client.post(
            f"/manage/submissions/{ids[1]}/approve",
            data={"origin": "detail"},
        )
        assert "done=1" in r2.headers["location"]


class TestBangumiProtectionAndBinding:
    def test_manual_fields_not_overwritten_by_sync_content_meta(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/edit",
            data={
                "title": "星海航线",
                "type": "anime",
                "summary": "原始简介",
                "media": "剧场版",
                "episodes": "1",
            },
        )
        sub_id = _pending(env.session_factory)[0].id
        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{sub_id}/approve")

        db = env.session_factory()
        try:
            content = crud.get_content(db, 1)
            assert content.media == "剧场版"
            fake_raw = {
                "subject": {
                    "id": 999,
                    "name": "Star",
                    "type": 2,
                    "platform": "TV",
                    "eps": 12,
                    "date": "2021-01-01",
                    "summary": "bangumi summary",
                    "infobox": [],
                },
                "characters": [],
                "persons": [],
            }
            bangumi_meta.sync_content_meta(db, content, payload=fake_raw)
            assert content.media == "剧场版"
            assert content.episodes == 1
        finally:
            db.close()

    def test_bind_bangumi_route_enriches_without_overwriting_manual_fields(
        self, env, monkeypatch
    ):
        login_as_user(env.client)
        env.client.post(
            "/submit",
            data={"title": "待补全作品", "type": "anime", "summary": "人工写的简介", "episodes": "13", "tags": "科幻"},
        )
        sub_id = _pending(env.session_factory)[0].id
        login_as_admin(env.client)
        env.client.post(f"/manage/submissions/{sub_id}/approve")
        applied_id = _get_row(env.session_factory, sub_id).applied_content_id

        fake_raw = {
            "subject": {
                "id": 400602,
                "name": "Original Name",
                "name_cn": "待补全作品",
                "type": 2,
                "platform": "TV",
                "eps": 24,
                "date": "2022-04-01",
                "summary": "Bangumi 原文",
                "rating": {"score": 8.4, "total": 320, "rank": 50},
                "images": {"large": "https://lain.bgm.tv/pic/cover/l/fake.jpg"},
                "tags": [{"name": "机战", "count": 100}, {"name": "TV", "count": 500}],
            },
            "characters": [],
            "persons": [],
        }
        monkeypatch.setattr(
            bangumi_meta, "fetch_subject_meta", lambda bid, **kw: fake_raw
        )
        monkeypatch.setattr(media, "fetch_cover_on_demand", lambda c: None)

        resp = env.client.post(
            f"/manage/submissions/{sub_id}/bind-bangumi",
            data={"bangumi_id": "https://bgm.tv/subject/400602"},
        )
        assert resp.status_code == 303
        assert "bound=ok" in resp.headers["location"]

        db = env.session_factory()
        try:
            c = crud.get_content(db, applied_id)
            assert c.bangumi_id == 400602
            assert c.rating == 8.4
            assert c.rating_count == 320
            assert c.summary == "人工写的简介"
            assert c.episodes == 13  # manual_fields 保护，不被源站 24 覆盖
            assert c.title_original == "Original Name"
            tags = crud.list_content_tags(db, c.id)
            assert "科幻" in tags and "机战" in tags
        finally:
            db.close()

    def test_bind_bangumi_rejects_duplicate_id_on_other_content(
        self, env, monkeypatch
    ):
        db = env.session_factory()
        try:
            c1 = crud.get_content(db, 1)
            c1.bangumi_id = 12345
            other = Content(title="待绑定", type="anime", summary="简介", rating=0.0)
            db.add(other)
            db.commit()
            other_id = other.id
        finally:
            db.close()

        _, err = crud.bind_content_bangumi(db, other_id, "12345", fetcher=lambda bid: {})
        assert err is not None and "已绑定在作品" in err
