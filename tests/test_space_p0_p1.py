"""个人空间 P0 + P1 效率增强专项测试。

覆盖：搜索/排序/紧凑视图/批量操作/统计卡/我的评价二级筛选/浏览记录分组与暂停开关/
公开主页分页越界与作者链接隐私/Alembic 0004 迁移。
全部使用独立临时 SQLite + TestClient，不访问网络。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from alembic.config import Config
from auth_helpers import USER_USERNAME, create_accounts, login, login_as_user
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from test_ugc_community import (
    OTHER_PASSWORD,
    OTHER_USERNAME,
    _add_contents,
    _uid,
)

from alembic import command
from app import crud, db_migrate, ugc
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import (
    Article,
    Content,
    ContentFavorite,
    ContentReview,
    ContentViewHistory,
    User,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """独立临时 SQLite + TestClient（与 UGC 专项测试同一套账号与种子口径）。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'space.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker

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
        old = datetime.now() - timedelta(days=10)
        db.execute(
            User.__table__.update().where(User.username != "fresh_user").values(created_at=old)
        )
        db.commit()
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
        engine.dispose()


def _favorite_ids(sf, uid: int) -> set[int]:
    db = sf()
    try:
        return set(
            db.scalars(
                select(ContentFavorite.content_id).where(
                    ContentFavorite.user_id == uid, ContentFavorite.favorited.is_(True)
                )
            )
        )
    finally:
        db.close()


def _review_rows(sf, uid: int) -> list[ContentReview]:
    db = sf()
    try:
        return list(db.scalars(select(ContentReview).where(ContentReview.user_id == uid)))
    finally:
        db.close()


def test_space_renders_all_tabs_and_filters(env):
    login_as_user(env.client)
    urls = [
        "/me",
        "/me?tab=favorites&q=test&sort=rating&view=compact&page_size=5",
        "/me?tab=favorites&sort=title&marked=1",
        "/me?tab=reviews&rkind=short&rstatus=pending&q=abc&sort=hot",
        "/me?tab=history&q=abc&htype=anime",
        "/me?tab=articles",
        "/me?tab=submissions",
        "/me?tab=unknown&page=99",
    ]
    for url in urls:
        resp = env.client.get(url)
        assert resp.status_code == 200, url
        assert "space-stats" in resp.text
    # 统计带可点击，批量复选框用 form 属性关联外部表单
    cid = _add_contents(env.session_factory, 1)[0]
    env.client.post(f"/contents/{cid}/favorite", data={"next": "/me"})
    resp = env.client.get("/me")
    assert "space-stat-link" in resp.text
    assert "space-batch-form" in resp.text
    assert 'form="space-batch-form"' in resp.text


def test_favorites_search_and_sort(env):
    login_as_user(env.client)
    ids = _add_contents(env.session_factory, 3, title_prefix="星海")
    db = env.session_factory()
    try:
        db.execute(
            Content.__table__.update().where(Content.id == ids[1]).values(title="银河铁道")
        )
        db.execute(
            Content.__table__.update().where(Content.id == ids[2]).values(rating=9.8)
        )
        db.commit()
    finally:
        db.close()
    for cid in ids:
        assert env.client.post(f"/contents/{cid}/favorite", data={"next": "/me"}).status_code == 303

    resp = env.client.get("/me?tab=favorites&q=星海")
    assert resp.status_code == 200
    assert "星海0" in resp.text and "星海2" in resp.text
    assert "银河铁道" not in resp.text

    # 按评分倒序：ids[2] 排第一
    resp = env.client.get("/me?tab=favorites&sort=rating")
    titles = resp.text
    assert titles.index("星海2") < titles.index("星海0")

    # 按标题升序
    resp = env.client.get("/me?tab=favorites&sort=title")
    assert resp.status_code == 200


def test_batch_favorite_operations_preserve_context(env):
    login_as_user(env.client)
    ids = _add_contents(env.session_factory, 4)
    for cid in ids:
        assert env.client.post(f"/contents/{cid}/favorite", data={"next": "/me"}).status_code == 303
    uid = _uid(env.session_factory, USER_USERNAME)
    return_to = "/me?tab=favorites&q=测试&sort=rating&view=compact&page_size=5"

    # 批量标注
    resp = env.client.post(
        "/me/favorites/batch",
        data={
            "action": "mark",
            "status": "seen",
            "content_ids": [str(ids[0]), str(ids[1])],
            "return_to": return_to,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert "batch_ok=mark%3A2" in loc
    assert "q=%E6%B5%8B%E8%AF%95" in loc
    assert "view=compact" in loc and "page_size=5" in loc
    db = env.session_factory()
    try:
        statuses = {
            r.content_id: r.status
            for r in db.scalars(
                select(ContentFavorite).where(ContentFavorite.user_id == uid)
            )
        }
    finally:
        db.close()
    assert statuses[ids[0]] == "seen" and statuses[ids[1]] == "seen"

    # 批量清除标注
    resp = env.client.post(
        "/me/favorites/batch",
        data={"action": "unmark", "content_ids": [str(ids[0])], "return_to": return_to},
    )
    assert "batch_ok=unmark%3A1" in resp.headers["location"]
    assert _favorite_ids(env.session_factory, uid) == set(ids)

    # 批量移出收藏（标注保留）
    resp = env.client.post(
        "/me/favorites/batch",
        data={"action": "remove", "content_ids": [str(ids[2]), str(ids[3])], "return_to": return_to},
    )
    assert "batch_ok=remove%3A2" in resp.headers["location"]
    assert _favorite_ids(env.session_factory, uid) == set(ids[:2])

    # 空选择 / 非法动作返回错误提示
    bad = env.client.post("/me/favorites/batch", data={"action": "mark", "status": "seen"})
    assert "batch_err=empty_selection" in bad.headers["location"]
    bad = env.client.post(
        "/me/favorites/batch",
        data={"action": "mark", "status": "nope", "content_ids": [str(ids[0])]},
    )
    assert "batch_err=invalid_status" in bad.headers["location"]


def test_remove_and_clear_favorites_preserve_filters(env):
    login_as_user(env.client)
    ids = _add_contents(env.session_factory, 3, title_prefix="星海")
    for cid in ids:
        assert env.client.post(f"/contents/{cid}/favorite", data={"next": "/me"}).status_code == 303
    return_to = "/me?tab=favorites&type=anime&status=seen&sort=rating&view=compact&page_size=5&page=2"

    resp = env.client.post(
        f"/me/favorites/{ids[0]}/remove", data={"return_to": return_to}
    )
    loc = resp.headers["location"]
    assert "fav_removed=1" in loc
    assert "sort=rating" in loc and "view=compact" in loc and "page=2" in loc

    # 清空按关键词范围：只清标题含「星海」的收藏
    resp = env.client.post(
        "/me/favorites/clear", data={"return_to": "/me?tab=favorites&q=%E6%98%9F%E6%B5%B7"}
    )
    assert "fav_cleared=2" in resp.headers["location"]
    uid = _uid(env.session_factory, USER_USERNAME)
    assert _favorite_ids(env.session_factory, uid) == set()


def test_my_reviews_filter_banner_and_delete_keeps_page(env):
    login_as_user(env.client)
    ids = _add_contents(env.session_factory, 3, title_prefix="作品")
    uid = _uid(env.session_factory, USER_USERNAME)
    db = env.session_factory()
    try:
        for i, cid in enumerate(ids):
            db.add(
                ContentReview(
                    user_id=uid,
                    content_id=cid,
                    kind="short",
                    title=f"标题{i}",
                    body=f"正文{i}",
                    moderation_status=("published", "pending", "hidden")[i],
                    moderation_note=("审核中" if i == 1 else "已被隐藏"),
                )
            )
        db.commit()
    finally:
        db.close()

    # 审核状态提醒条
    resp = env.client.get("/me?tab=reviews")
    assert "1 条审核中" in resp.text and "1 条已被隐藏" in resp.text
    assert "rstatus=pending" in resp.text

    # 二级筛选
    resp = env.client.get("/me?tab=reviews&rstatus=pending")
    assert "标题1" in resp.text and "标题0" not in resp.text
    resp = env.client.get("/me?tab=reviews&q=正文2")
    assert "标题2" in resp.text and "标题0" not in resp.text
    resp = env.client.get("/me?tab=reviews&sort=rating")
    assert resp.status_code == 200

    # 删除表单回跳保留筛选与页码
    row = _review_rows(env.session_factory, uid)[0]
    resp = env.client.get("/me?tab=reviews&rstatus=pending&page=3")
    assert "value=\"/me?tab=reviews&amp;rstatus=pending&amp;page=3\"" in resp.text
    assert env.client.post(f"/reviews/{row.id}/delete", data={"next": "/me?tab=reviews&rstatus=pending&page=3"}).status_code == 303


def test_muted_banner(env):
    login_as_user(env.client)
    uid = _uid(env.session_factory, USER_USERNAME)
    db = env.session_factory()
    try:
        user = db.get(User, uid)
        user.muted_until = datetime.now() + timedelta(days=3)
        db.commit()
    finally:
        db.close()
    resp = env.client.get("/me")
    assert "发言禁言至" in resp.text


def test_history_grouping_search_and_pause(env):
    login_as_user(env.client)
    ids = _add_contents(env.session_factory, 3, title_prefix="浏览")
    uid = _uid(env.session_factory, USER_USERNAME)
    db = env.session_factory()
    try:
        db.execute(
            Content.__table__.update().where(Content.id == ids[0]).values(type="game")
        )
        now = datetime.now()
        for idx, cid in enumerate(ids):
            db.add(
                ContentViewHistory(
                    user_id=uid,
                    content_id=cid,
                    viewed_at=now - timedelta(days=idx),
                )
            )
        db.commit()
    finally:
        db.close()

    resp = env.client.get("/me?tab=history")
    assert resp.status_code == 200
    assert "space-history-group" in resp.text
    assert "暂停记录浏览历史" in resp.text

    # 类型筛选 + 搜索
    resp = env.client.get("/me?tab=history&htype=game")
    assert "浏览0" in resp.text and "浏览1" not in resp.text
    resp = env.client.get("/me?tab=history&q=浏览2")
    assert "浏览2" in resp.text and "浏览0" not in resp.text

    # 打开暂停开关后详情页不再写入新浏览记录
    resp = env.client.post(
        "/me/pause-view-history",
        data={"paused": "1", "return_to": "/me?tab=history"},
    )
    assert resp.status_code == 303
    assert "pause_history=on" in resp.headers["location"]
    assert env.client.get("/me?tab=history").text.count("恢复记录浏览历史") >= 1

    before = env.client.get("/me?tab=history").text.count("space-history-group")
    extra = _add_contents(env.session_factory, 1, title_prefix="新看")[0]
    assert env.client.get(f"/contents/{extra}").status_code == 200
    db = env.session_factory()
    try:
        exists = db.scalar(
            select(ContentViewHistory.id).where(
                ContentViewHistory.user_id == uid,
                ContentViewHistory.content_id == extra,
            )
        )
    finally:
        db.close()
    assert exists is None
    assert before >= 1

    # 关闭暂停后恢复正常记录
    env.client.post("/me/pause-view-history", data={"paused": "0"})
    assert env.client.get(f"/contents/{extra}").status_code == 200
    db = env.session_factory()
    try:
        exists = db.scalar(
            select(ContentViewHistory.id).where(
                ContentViewHistory.user_id == uid,
                ContentViewHistory.content_id == extra,
            )
        )
    finally:
        db.close()
    assert exists is not None


def test_public_profile_page_clamp_author_link_and_404(env):
    login_as_user(env.client)
    uid = _uid(env.session_factory, USER_USERNAME)
    ids = _add_contents(env.session_factory, 12, title_prefix="收藏")
    db = env.session_factory()
    try:
        acc = db.get(User, uid)
        acc.profile_public = True
        acc.show_reviews_public = True
        acc.show_collections_public = True
        for cid in ids:
            db.add(ContentFavorite(user_id=uid, content_id=cid, favorited=True))
        db.add(
            ContentReview(
                user_id=uid,
                content_id=ids[0],
                kind="short",
                title="公开短评",
                body="公开正文",
                moderation_status="published",
            )
        )
        db.commit()
    finally:
        db.close()

    # 收藏分页越界校正到最后一页（12 条 / 每页 10 -> 第 2 页，按 id 倒序取最早两条）
    resp = env.client.get(f"/users/{USER_USERNAME}?tab=collections&page=99")
    assert resp.status_code == 200
    assert "第 2/2 页" in resp.text
    assert "收藏0" in resp.text

    # 公开主页评价卡展示作者名，而非「已注销用户」
    resp = env.client.get(f"/users/{USER_USERNAME}")
    assert resp.status_code == 200
    assert "已注销用户" not in resp.text

    # 关掉公开主页：本人仍可预览，他人看到友好 404
    db = env.session_factory()
    try:
        db.get(User, uid).profile_public = False
        db.commit()
    finally:
        db.close()
    assert env.client.get(f"/users/{USER_USERNAME}").status_code == 200
    env.client.get("/logout")
    login(env.client, OTHER_USERNAME, OTHER_PASSWORD)
    resp = env.client.get(f"/users/{USER_USERNAME}")
    assert resp.status_code == 404
    assert "未开放公开主页" in resp.text


def test_author_link_hidden_when_profile_closed(env):
    login_as_user(env.client)
    uid = _uid(env.session_factory, USER_USERNAME)
    cid = _add_contents(env.session_factory, 1)[0]
    db = env.session_factory()
    try:
        db.get(User, uid).profile_public = False
        db.add(
            ContentReview(
                user_id=uid,
                content_id=cid,
                kind="short",
                title="标题",
                body="正文",
                moderation_status="published",
            )
        )
        db.add(
            ugc.ContentComment(
                user_id=uid,
                target_type="content",
                target_id=cid,
                parent_id=None,
                body="评论正文",
                status="published",
            )
        )
        db.commit()
    finally:
        db.close()

    resp = env.client.get(f"/contents/{cid}")
    assert resp.status_code == 200
    assert f'href="/users/{USER_USERNAME}"' not in resp.text
    assert USER_USERNAME in resp.text


def test_alembic_0004_indexes_and_pause_column(tmp_path):
    db_path = tmp_path / "mig.db"
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(engine)
        # 从头升级到 head（0004）
        db_migrate.run_migrations(engine)
        insp = inspect(engine)
        cols = {c["name"] for c in insp.get_columns("users")}
        assert "pause_view_history" in cols
        for table in ("content_favorites", "content_view_history", "article_favorites"):
            names = {idx["name"] for idx in insp.get_indexes(table)}
            assert any(name.startswith("ix_") for name in names)
        assert db_migrate.head_revision() == "0004"

        # 降级 0003 后重升，验证可逆
        cfg = Config("alembic.ini")
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0003")
        insp = inspect(engine)
        assert "pause_view_history" not in {c["name"] for c in insp.get_columns("users")}
        db_migrate.run_migrations(engine)
        assert "pause_view_history" in {
            c["name"] for c in inspect(engine).get_columns("users")
        }
    finally:
        engine.dispose()
