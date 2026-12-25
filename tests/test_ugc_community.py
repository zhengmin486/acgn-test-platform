"""UGC 社区与个人空间治理专项测试：评价、评论、点赞、举报、分级审核、公开主页与空间修复。

全部使用独立临时 SQLite + TestClient 覆盖真实页面/表单路由，不访问网络。
测试账号默认注册时间调早以绕开「新注册账号先审后发」，需要验证该策略时单独创建新账号。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import quote, unquote

import pytest
from auth_helpers import create_accounts, login, login_as_admin, login_as_user
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import crud, ugc
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import (
    Article,
    Content,
    ContentComment,
    ContentFavorite,
    ContentReview,
    ContentViewHistory,
    UgcReport,
    User,
)

OTHER_USERNAME = "other_user"
OTHER_PASSWORD = "other-pass-123"
FRESH_USERNAME = "fresh_user"
FRESH_PASSWORD = "fresh-pass-123"


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'ugc.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
    db = TestingSession()
    try:
        crud.seed_if_empty(db)
        content = crud.get_content(db, 1)
        content.year = 2021
        content.summary = "原始简介"
        db.add(
            Article(
                id=1,
                title="资讯一号",
                summary="摘要",
                body="正文内容",
                original_url="https://example.com/news/1",
                source="测试源",
                published_at=datetime.now() - timedelta(days=1),
            )
        )
        db.commit()
    finally:
        db.close()
    create_accounts(TestingSession)
    db = TestingSession()
    try:
        crud.create_user(db, username=OTHER_USERNAME, password=OTHER_PASSWORD, role=crud.ROLE_USER)
        # 除 fresh_user 外，测试账号注册时间调早 10 天，避免默认触发新账号先审后发
        old = datetime.now() - timedelta(days=10)
        db.execute(
            User.__table__.update().where(User.username != FRESH_USERNAME).values(created_at=old)
        )
        db.commit()
        crud.create_user(db, username=FRESH_USERNAME, password=FRESH_PASSWORD, role=crud.ROLE_USER)
    finally:
        db.close()

    monkeypatch.setattr(settings, "ugc_comments_enabled", True)
    monkeypatch.setattr(settings, "ugc_sensitive_words", "")
    monkeypatch.setattr(settings, "ugc_block_words", "")
    monkeypatch.setattr(settings, "ugc_sensitive_words_file", "")
    monkeypatch.setattr(settings, "ugc_sensitive_word_action", "review")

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
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


def _anon_client() -> TestClient:
    return TestClient(app, follow_redirects=False)


def _uid(sf, username: str) -> int:
    db = sf()
    try:
        return db.scalar(select(User.id).where(User.username == username))
    finally:
        db.close()


def _add_contents(sf, count: int, *, title_prefix: str = "测试作品") -> list[int]:
    db = sf()
    ids = []
    try:
        for i in range(count):
            row = Content(
                title=f"{title_prefix}{i}", type="anime", summary="简介", rating=7.0
            )
            db.add(row)
            db.flush()
            ids.append(row.id)
        db.commit()
        return ids
    finally:
        db.close()


class TestSpaceGovernance:
    def test_orphan_rows_cleaned_and_counts_consistent(self, env):
        login_as_user(env.client)
        uid = _uid(env.session_factory, "auth_user")
        extra_ids = _add_contents(env.session_factory, 2, title_prefix="将被删除")
        db = env.session_factory()
        try:
            for cid in extra_ids:
                crud.add_favorite(db, uid, cid)
                crud.record_content_view(db, uid, cid)
            db.commit()
        finally:
            db.close()
        # 模拟作品被管理员删除（弱关联关系行仍残留）
        db = env.session_factory()
        try:
            db.execute(Content.__table__.delete().where(Content.id.in_(extra_ids)))
            db.commit()
            assert db.scalar(select(func.count()).select_from(ContentFavorite)) == 2
        finally:
            db.close()

        page = env.client.get("/me?tab=favorites")
        assert page.status_code == 200
        assert "将被删除" not in page.text
        assert "共 0 条收藏" not in page.text  # 有种子收藏？auth_user 本身无收藏，应显示空态
        assert "还没有收藏任何作品" in page.text

        db = env.session_factory()
        try:
            assert crud.count_favorites(db, uid) == 0
            assert crud.count_view_history(db, uid) == 0
            assert db.scalar(select(func.count()).select_from(ContentFavorite)) == 0
            assert db.scalar(select(func.count()).select_from(ContentViewHistory)) == 0
        finally:
            db.close()

    def test_marked_view_finds_unfavorited_marked_content(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/status", data={"status": "seen", "next": "/contents/1"}
        )
        # 取消收藏后，标注保留但普通收藏列表看不到
        env.client.post("/contents/1/favorite", data={"next": "/contents/1"})
        plain = env.client.get("/me?tab=favorites")
        assert "星海航线" not in plain.text
        assert "标注找回" in plain.text

        marked = env.client.get("/me?tab=favorites&marked=1")
        assert marked.status_code == 200
        assert "星海航线" in marked.text
        assert "未在收藏夹" in marked.text
        assert "重新收藏" in marked.text
        assert "共 1 条标注作品" in marked.text

    def test_clear_favorites_scoped_by_status(self, env):
        login_as_user(env.client)
        env.client.post("/contents/1/status", data={"status": "seen", "next": "/contents/1"})
        env.client.post("/contents/2/status", data={"status": "want", "next": "/contents/2"})
        resp = env.client.post(
            "/me/favorites/clear", data={"st": "want"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/me?tab=favorites&fav_cleared=1&status=want"
        uid = _uid(env.session_factory, "auth_user")
        db = env.session_factory()
        try:
            assert crud.is_favorite(db, uid, 1) is True  # seen 不受影响
            assert crud.is_favorite(db, uid, 2) is False  # want 被清出收藏夹
            assert crud.get_content_status(db, uid, 2) == "want"  # 标注保留
        finally:
            db.close()

    def test_page_out_of_range_clamped_and_remove_preserves_page(self, env):
        login_as_user(env.client)
        ids = _add_contents(env.session_factory, 11, title_prefix="分页收藏")
        uid = _uid(env.session_factory, "auth_user")
        db = env.session_factory()
        try:
            for cid in ids:
                crud.add_favorite(db, uid, cid)
        finally:
            db.close()

        page = env.client.get("/me?tab=favorites&page=99")
        assert page.status_code == 200
        assert "第 2/2 页" in page.text
        assert "第 99/" not in page.text

        resp = env.client.post(
            f"/me/favorites/{ids[-1]}/remove", data={"page": "2"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert "page=2" in resp.headers["location"]

    def test_space_shows_own_bio(self, env):
        login_as_user(env.client)
        db = env.session_factory()
        try:
            account = db.scalar(select(User).where(User.username == "auth_user"))
            account.bio = "这是我的个人简介"
            db.commit()
        finally:
            db.close()
        page = env.client.get("/me")
        assert "这是我的个人简介" in page.text


class TestPrivacyAndPublicProfile:
    def test_privacy_page_and_switch_saves(self, env):
        login_as_user(env.client)
        page = env.client.get("/settings/privacy")
        assert page.status_code == 200
        assert "允许别人访问我的公开主页" in page.text

        resp = env.client.post(
            "/settings/privacy", data={"show_bio_public": "1"}
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/settings/privacy?msg=saved"
        db = env.session_factory()
        try:
            account = db.scalar(select(User).where(User.username == "auth_user"))
            assert account.profile_public is False
            assert account.show_bio_public is True
            assert account.show_collections_public is False
            assert account.show_reviews_public is False
        finally:
            db.close()

    def test_public_profile_whitelist_and_privacy_switches(self, env):
        login_as_user(env.client)
        db = env.session_factory()
        try:
            account = db.scalar(select(User).where(User.username == "auth_user"))
            account.bio = "公开简介内容"
            account.gender = "male"
            account.location = "秘密城市"
            account.birthday = datetime(1995, 5, 1).date()
            account.email = "secret@example.com"
            account.phone = "13800138000"
            account.email_verified = True
            db.commit()
        finally:
            db.close()
        env.client.post("/contents/1/favorite", data={"next": "/contents/1"})
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "8", "body": "公开短评内容"},
        )
        env.client.post(
            "/contents/2/status", data={"status": "want", "next": "/contents/2"}
        )
        # 浏览记录永不公开
        env.client.get("/contents/3")

        anon = _anon_client()
        profile = anon.get("/users/auth_user")
        assert profile.status_code == 200
        assert "公开简介内容" in profile.text
        assert "星海航线" in profile.text
        assert "公开短评内容" in profile.text
        # 永不公开的敏感字段与浏览记录
        assert "秘密城市" not in profile.text
        assert "secret@example.com" not in profile.text
        assert "13800138000" not in profile.text
        assert "1995" not in profile.text
        assert "浏览记录" not in profile.text
        assert "迷宫回响" not in profile.text  # 只有浏览记录，没收藏

        # 关闭简介 / 收藏 / 评价三个分项
        login_as_user(env.client)
        env.client.post(
            "/settings/privacy",
            data={"profile_public": "1"},
        )
        profile2 = anon.get("/users/auth_user")
        assert profile2.status_code == 200
        assert "公开简介内容" not in profile2.text
        assert "星海航线" not in profile2.text
        assert "公开短评内容" not in profile2.text
        assert "对方未公开收藏与评价" in profile2.text

        # 总开关关闭：陌生人 404，本人仍能预览
        env.client.post("/settings/privacy", data={})
        assert anon.get("/users/auth_user").status_code == 404
        self_view = env.client.get("/users/auth_user")
        assert self_view.status_code == 200
        assert "本人预览视角" in self_view.text

    def test_unknown_user_profile_404(self, env):
        anon = _anon_client()
        assert anon.get("/users/no_such_user").status_code == 404


class TestReviews:
    def test_short_review_score_aggregation_and_ugc_rating_isolated(self, env):
        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "8", "body": "第一集很稳"},
        )
        assert resp.status_code == 303
        assert "review_created=1" in resp.headers["location"]

        db = env.session_factory()
        try:
            content = db.get(Content, 1)
            assert content.ugc_score == 8.0
            assert content.ugc_score_count == 1
            # Bangumi 外部评分字段不被站内评价改动
            assert content.rating == 8.7
            assert content.rating_count is None
        finally:
            db.close()

        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "6", "body": "我觉得一般"},
        )
        db = env.session_factory()
        try:
            content = db.get(Content, 1)
            assert content.ugc_score == 7.0
            assert content.ugc_score_count == 2
        finally:
            db.close()

        # 同一用户重复提交是更新不是新增
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "10", "body": "改主意了，非常喜欢"},
        )
        db = env.session_factory()
        try:
            rows = db.scalars(select(ContentReview)).all()
            assert len(rows) == 2
            assert db.get(Content, 1).ugc_score == 8.0
        finally:
            db.close()

        page = env.client.get("/contents/1")
        assert "社区评价" in page.text
        assert "站内评分" in page.text
        assert "改主意了，非常喜欢" in page.text
        assert "我觉得一般" in page.text

    def test_long_review_validation_and_detail_page(self, env):
        login_as_user(env.client)
        # 正文太短被拒
        bad = env.client.post(
            "/contents/1/reviews",
            data={"kind": "long", "title": "标题", "body": "太短"},
        )
        assert bad.status_code == 303
        assert "review_err=" in bad.headers["location"]
        assert "长评正文长度" in unquote(bad.headers["location"])

        ok = env.client.post(
            "/contents/1/reviews",
            data={
                "kind": "long",
                "title": "长篇观后感",
                "score": "9",
                "body": "这是一篇足够长的长评正文，详细聊聊人物塑造与叙事节奏。",
            },
        )
        assert "review_created=1" in ok.headers["location"]
        page = env.client.get("/contents/1?ugc_kind=long")
        assert "长篇观后感" in page.text
        assert "长评" in page.text

        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        detail = env.client.get(f"/reviews/{review_id}")
        assert detail.status_code == 200
        assert "长篇观后感" in detail.text
        assert "详细聊聊人物塑造与叙事节奏" in detail.text

    def test_pending_review_visibility_and_hidden_edit_cannot_bypass(self, env):
        # 含外链的新评价进入 pending
        login_as_user(env.client)
        resp = env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "body": "看这里 https://spam.example.com"},
        )
        assert "review_pending=1" in resp.headers["location"]

        anon = _anon_client()
        assert "看这里" not in anon.get("/contents/1").text
        # 作者本人空间「我的评价」与详情页可见审核中
        space = env.client.get("/me?tab=reviews")
        assert "审核中" in space.text
        assert "审核说明" in space.text

        # 管理员将其隐藏
        login_as_admin(env.client)
        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        env.client.post(
            f"/manage/ugc/reviews/{review_id}/moderate",
            data={"action": "hide", "note": "外链违规"},
        )
        # 作者修改后只能回到 pending，不能直接公开
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "body": "去掉链接后的正常评价内容"},
        )
        db = env.session_factory()
        try:
            row = db.get(ContentReview, review_id)
            assert row.moderation_status == "pending"
            assert row.moderation_note
        finally:
            db.close()

    def test_review_delete_cascades_and_recomputes_score(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "8", "body": "会被删除的短评"},
        )
        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        # 另一用户评论并点赞
        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        env.client.post(
            "/comments",
            data={"target_type": "review", "target_id": str(review_id), "body": "同意"},
        )
        env.client.post(
            "/ugc/vote", data={"target_type": "review", "target_id": str(review_id)}
        )
        # 别人不能删除
        denied = env.client.post(f"/reviews/{review_id}/delete")
        assert "review_err=" in denied.headers["location"]

        login_as_user(env.client)
        deleted = env.client.post(f"/reviews/{review_id}/delete")
        assert "review_deleted=1" in deleted.headers["location"]
        db = env.session_factory()
        try:
            assert db.get(ContentReview, review_id) is None
            assert db.scalar(select(func.count()).select_from(ContentComment)) == 0
            content = db.get(Content, 1)
            assert content.ugc_score is None
            assert content.ugc_score_count == 0
        finally:
            db.close()

    def test_review_rate_limit_duplicate_and_mute(self, env, monkeypatch):
        login_as_user(env.client)
        monkeypatch.setattr(ugc, "REVIEW_PER_HOUR_LIMIT", 2)
        env.client.post("/contents/1/reviews", data={"kind": "short", "body": "评价一"})
        env.client.post("/contents/2/reviews", data={"kind": "short", "body": "评价二"})
        third = env.client.post(
            "/contents/3/reviews", data={"kind": "short", "body": "评价三"}
        )
        assert "review_err=" in third.headers["location"]
        assert quote("发表评价太频繁") in third.headers["location"]

        # 复制粘贴相同正文拦截
        monkeypatch.setattr(ugc, "REVIEW_PER_HOUR_LIMIT", 100)
        dup = env.client.post(
            "/contents/4/reviews", data={"kind": "short", "body": "评价一"}
        )
        assert "重复发布完全相同" in unquote(dup.headers["location"])

        # 禁言拦截
        db = env.session_factory()
        try:
            account = db.scalar(select(User).where(User.username == "auth_user"))
            account.muted_until = datetime.now() + timedelta(days=1)
            db.commit()
        finally:
            db.close()
        muted = env.client.post(
            "/contents/5/reviews", data={"kind": "short", "body": "禁言期间发评价"}
        )
        assert "禁言" in unquote(muted.headers["location"])


class TestCommentsVotesModeration:
    def test_content_article_review_comments_and_two_level_cap(self, env):
        login_as_user(env.client)
        # 作品讨论区
        r1 = env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "作品主楼评论"},
        )
        assert "comment_created=1" in r1.headers["location"]
        db = env.session_factory()
        try:
            root_id = db.scalar(select(ContentComment.id))
        finally:
            db.close()
        r2 = env.client.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": "1",
                "parent_id": str(root_id),
                "body": "楼内回复",
            },
        )
        assert "comment_created=1" in r2.headers["location"]
        db = env.session_factory()
        try:
            reply_id = db.scalar(
                select(ContentComment.id).where(ContentComment.parent_id == root_id)
            )
        finally:
            db.close()
        # 三层被拒绝
        r3 = env.client.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": "1",
                "parent_id": str(reply_id),
                "body": "三层回复",
            },
        )
        assert "comment_err=" in r3.headers["location"]
        assert quote("两层") in r3.headers["location"]

        detail = env.client.get("/contents/1")
        assert "作品讨论区" in detail.text
        assert "作品主楼评论" in detail.text
        assert "楼内回复" in detail.text

        # 资讯讨论区
        art = env.client.post(
            "/comments",
            data={"target_type": "article", "target_id": "1", "body": "资讯评论"},
        )
        assert "comment_created=1" in art.headers["location"]
        art_page = env.client.get("/articles/1")
        assert "资讯评论" in art_page.text

        # 评价回复区
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "8", "body": "带回复的评价"},
        )
        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        rep = env.client.post(
            "/comments",
            data={"target_type": "review", "target_id": str(review_id), "body": "评价下的回复"},
        )
        assert "comment_created=1" in rep.headers["location"]
        db = env.session_factory()
        try:
            assert db.get(ContentReview, review_id).reply_count == 1
        finally:
            db.close()
        review_page = env.client.get(f"/reviews/{review_id}")
        assert "评价下的回复" in review_page.text

    def test_soft_delete_permissions_and_placeholder(self, env):
        login_as_user(env.client)
        env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "我要删掉它"},
        )
        db = env.session_factory()
        try:
            root_id = db.scalar(select(ContentComment.id))
        finally:
            db.close()
        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        env.client.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": "1",
                "parent_id": str(root_id),
                "body": "保留的回复",
            },
        )
        denied = env.client.post(f"/comments/{root_id}/delete")
        assert "comment_err=" in denied.headers["location"]

        login_as_user(env.client)
        ok = env.client.post(f"/comments/{root_id}/delete")
        assert "comment_deleted=1" in ok.headers["location"]
        page = env.client.get("/contents/1")
        assert "[已删除]" in page.text
        assert "保留的回复" in page.text
        assert "我要删掉它" not in page.text

    def test_votes_toggle_self_vote_denied(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "body": "给我点有用"},
        )
        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        # 不能给自己点有用
        self_vote = env.client.post(
            "/ugc/vote", data={"target_type": "review", "target_id": str(review_id)}
        )
        assert "vote_err=" in self_vote.headers["location"]

        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        voted = env.client.post(
            "/ugc/vote", data={"target_type": "review", "target_id": str(review_id)}
        )
        assert "vote=1" in voted.headers["location"]
        db = env.session_factory()
        try:
            assert db.get(ContentReview, review_id).like_count == 1
        finally:
            db.close()
        unvoted = env.client.post(
            "/ugc/vote", data={"target_type": "review", "target_id": str(review_id)}
        )
        assert "vote=0" in unvoted.headers["location"]
        db = env.session_factory()
        try:
            assert db.get(ContentReview, review_id).like_count == 0
        finally:
            db.close()

    def test_graded_moderation_links_new_user_sensitive_and_block(self, env):
        # 外链 -> pending
        login_as_user(env.client)
        link = env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "外链 https://a.example.com"},
        )
        assert "comment_pending=1" in link.headers["location"]

        # 新注册账号普通内容 -> pending
        login(env.client, FRESH_USERNAME, FRESH_PASSWORD)
        fresh = env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "新人的普通评论"},
        )
        assert "comment_pending=1" in fresh.headers["location"]

        # 敏感词复核 -> pending；硬拦截词 -> 拒发不入库
        login_as_user(env.client)
        env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "这里有测试敏感词哦"},
        )
        db = env.session_factory()
        try:
            total_before = db.scalar(select(func.count()).select_from(ContentComment))
        finally:
            db.close()

        settings.ugc_sensitive_words = "测试敏感词"
        sens = env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "这里有测试敏感词哦"},
        )
        assert "comment_pending=1" in sens.headers["location"]

        settings.ugc_block_words = "绝对禁止词"
        blocked = env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "包含绝对禁止词的内容"},
        )
        assert "comment_err=" in blocked.headers["location"]
        assert quote("不适宜发布") in blocked.headers["location"]
        db = env.session_factory()
        try:
            # 硬拦截不入库：比之前只多了一条敏感词 pending
            total_after = db.scalar(select(func.count()).select_from(ContentComment))
            assert total_after == total_before + 1
        finally:
            db.close()

    def test_comment_rate_limit(self, env, monkeypatch):
        login_as_user(env.client)
        monkeypatch.setattr(ugc, "COMMENT_PER_MINUTE_LIMIT", 2)
        env.client.post("/comments", data={"target_type": "content", "target_id": "1", "body": "1"})
        env.client.post("/comments", data={"target_type": "content", "target_id": "1", "body": "2"})
        third = env.client.post(
            "/comments", data={"target_type": "content", "target_id": "1", "body": "3"}
        )
        assert "comment_err=" in third.headers["location"]
        assert quote("太频繁") in third.headers["location"]

    def test_switch_off_hides_forms_and_rejects_writes(self, env):
        settings.ugc_comments_enabled = False
        login_as_user(env.client)
        page = env.client.get("/contents/1")
        assert "维护中" in page.text
        resp = env.client.post(
            "/comments", data={"target_type": "content", "target_id": "1", "body": "关闭时发评论"}
        )
        assert "comment_err=" in resp.headers["location"]


class TestReportsAndAdminModeration:
    def test_report_flow_and_admin_handling(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "body": "可被举报的评价"},
        )
        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        # 不能举报自己
        self_rep = env.client.post(
            "/ugc/report",
            data={"target_type": "review", "target_id": str(review_id), "reason": "spam"},
        )
        assert "report_err=" in self_rep.headers["location"]

        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        ok = env.client.post(
            "/ugc/report",
            data={"target_type": "review", "target_id": str(review_id), "reason": "spam"},
        )
        assert "report_ok=1" in ok.headers["location"]
        dup = env.client.post(
            "/ugc/report",
            data={"target_type": "review", "target_id": str(review_id), "reason": "abuse"},
        )
        assert "report_err=" in dup.headers["location"]

        # 非管理员不能进审核后台
        denied = env.client.get("/manage/ugc")
        assert denied.status_code == 403
        anon = _anon_client()
        assert anon.get("/manage/ugc").status_code == 303

        # 管理员看到举报队列并隐藏内容 + 禁言作者
        login_as_admin(env.client)
        queue = env.client.get("/manage/ugc?tab=reports")
        assert queue.status_code == 200
        assert "广告或垃圾引流" in queue.text
        assert "可被举报的评价" in queue.text

        db = env.session_factory()
        try:
            report_id = db.scalar(select(UgcReport.id))
        finally:
            db.close()
        handled = env.client.post(
            f"/manage/ugc/reports/{report_id}/handle",
            data={"action": "hide", "note": "广告处理", "mute_days": "7"},
        )
        assert handled.status_code == 303
        assert "done=" in handled.headers["location"]

        db = env.session_factory()
        try:
            report = db.get(UgcReport, report_id)
            assert report.status == "resolved"
            assert db.get(ContentReview, review_id).moderation_status == "hidden"
            author = db.scalar(select(User).where(User.username == "auth_user"))
            assert author.muted_until is not None and author.muted_until > datetime.now()
        finally:
            db.close()

        # 被隐藏评价对外不可见，但出现在后台已隐藏队列且可恢复
        assert "可被举报的评价" not in _anon_client().get("/contents/1").text
        hidden_queue = env.client.get("/manage/ugc?tab=hidden_reviews")
        assert "可被举报的评价" in hidden_queue.text
        restored = env.client.post(
            f"/manage/ugc/reviews/{review_id}/moderate", data={"action": "approve"}
        )
        assert "done=" in restored.headers["location"]
        assert "可被举报的评价" in _anon_client().get("/contents/1").text

    def test_admin_moderates_pending_comment_and_dismiss_report(self, env):
        login_as_user(env.client)
        env.client.post(
            "/comments",
            data={"target_type": "content", "target_id": "1", "body": "待审评论内容"},
        )
        db = env.session_factory()
        try:
            comment = db.scalar(select(ContentComment))
            comment.status = "pending"
            db.commit()
            comment_id = comment.id
        finally:
            db.close()
        # 普通用户看不到别人待审评论
        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        assert "待审评论内容" not in env.client.get("/contents/1").text

        login_as_admin(env.client)
        queue = env.client.get("/manage/ugc?tab=pending_comments")
        assert "待审评论内容" in queue.text
        env.client.post(
            f"/manage/ugc/comments/{comment_id}/moderate", data={"action": "approve"}
        )
        assert "待审评论内容" in _anon_client().get("/contents/1").text

        # 举报后驳回：内容保持公开，举报状态 dismissed
        login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
        env.client.post(
            "/ugc/report",
            data={"target_type": "comment", "target_id": str(comment_id), "reason": "abuse"},
        )
        db = env.session_factory()
        try:
            report_id = db.scalar(select(UgcReport.id))
        finally:
            db.close()
        login_as_admin(env.client)
        env.client.post(
            f"/manage/ugc/reports/{report_id}/handle", data={"action": "dismiss", "note": "不违规"}
        )
        db = env.session_factory()
        try:
            assert db.get(UgcReport, report_id).status == "dismissed"
            assert db.get(ContentComment, comment_id).status == "published"
        finally:
            db.close()

    def test_space_reviews_tab_lists_and_deletes(self, env):
        login_as_user(env.client)
        env.client.post(
            "/contents/1/reviews",
            data={"kind": "short", "score": "9", "body": "空间里能看到"},
        )
        page = env.client.get("/me?tab=reviews")
        assert page.status_code == 200
        assert "空间里能看到" in page.text
        assert "9 / 10 分" in page.text
        assert "已公开" in page.text

        db = env.session_factory()
        try:
            review_id = db.scalar(select(ContentReview.id))
        finally:
            db.close()
        resp = env.client.post(
            f"/reviews/{review_id}/delete", data={"next": "/me?tab=reviews"}
        )
        assert "review_deleted=1" in resp.headers["location"]
        after = env.client.get("/me?tab=reviews")
        assert "空间里能看到" not in after.text
        assert "还没有发表过评价" in after.text
