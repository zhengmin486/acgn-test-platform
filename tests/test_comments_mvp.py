"""UGC 评论模块测试：主库 ORM 存储 + JSON API（/api/comments）。

由原远端独立 SQLiteCommentStore 测试迁移而来：存储改为主库 SQLAlchemy CommentStore 后，
用临时 SQLite 全量模型建表 + 真实 users / contents / articles 行测试，覆盖原 MVP 全部场景，
并补充主库目标存在性校验与「本人可见自己待审评论、他人不可见」的权限口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import ugc
from app.comments import (
    DELETED_BODY_PLACEHOLDER,
    SQLAlchemyCommentStore,
    comment_actor_from_request,
    create_comments_router,
    optional_comment_actor_from_request,
)
from app.config import settings
from app.database import Base, build_engine
from app.models import Article, Content, User


@dataclass(frozen=True)
class _FakeCurrentUser:
    id: int
    username: str
    is_staff: bool


@pytest.fixture
def comment_env(tmp_path, monkeypatch):
    engine = build_engine(f"sqlite:///{tmp_path / 'comments.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(settings, "ugc_comments_enabled", True)
    old_time = datetime.now() - timedelta(days=10)

    with factory() as db:
        db.add_all([
            User(
                id=1, username="alice", password_hash="x", role="user",
                email_verified=True, created_at=old_time,
            ),
            User(
                id=2, username="bob", password_hash="x", role="user",
                email_verified=True, created_at=old_time,
            ),
            User(
                id=99, username="admin", password_hash="x", role="admin",
                email_verified=True, created_at=old_time,
            ),
            Content(id=1, title="作品一", type="anime", summary="s", rating=8.0),
            Content(id=7, title="作品七", type="anime", summary="s", rating=7.5),
            Content(id=10, title="作品十", type="anime", summary="s", rating=8.2),
            Content(id=12, title="作品十二", type="anime", summary="s", rating=8.1),
            Content(id=42, title="作品四二", type="game", summary="s", rating=7.9),
            Article(
                id=5, title="资讯五", summary="摘要", body="正文",
                original_url="https://example.com/a5", source="测试源",
                published_at=old_time,
            ),
        ])
        db.commit()

    state: dict[str, _FakeCurrentUser | None] = {
        "user": _FakeCurrentUser(id=1, username="alice", is_staff=False)
    }
    app = FastAPI()

    @app.middleware("http")
    async def _inject_user(request, call_next):
        request.state.current_user = state["user"]
        return await call_next(request)

    store = SQLAlchemyCommentStore(factory)
    router = create_comments_router(
        store=store,
        get_current_user=comment_actor_from_request,
        get_optional_user=optional_comment_actor_from_request,
        is_enabled=lambda: settings.ugc_comments_enabled,
        require_moderation=False,
    )
    app.include_router(router)
    client = TestClient(app)
    yield client, factory, state, store
    client.close()
    engine.dispose()


def test_disabled_flag_returns_empty_read_and_403_write(comment_env):
    client, _, _, _ = comment_env
    settings.ugc_comments_enabled = False
    try:
        res_get = client.get(
            "/api/comments", params={"target_type": "content", "target_id": 1}
        )
        assert res_get.status_code == 200
        assert res_get.json()["total"] == 0
        assert res_get.json()["items"] == []

        res_post = client.post(
            "/api/comments",
            json={"target_type": "content", "target_id": 1, "body": "你好"},
        )
        assert res_post.status_code == 403
        assert res_post.json()["detail"] == "comments_disabled"
    finally:
        settings.ugc_comments_enabled = True


def test_create_reply_and_two_level_cap(comment_env):
    client, _, _, _ = comment_env
    root = client.post(
        "/api/comments",
        json={"target_type": "content", "target_id": 42, "body": "  第一集作画很稳  "},
    )
    assert root.status_code == 201
    root_data = root.json()
    assert root_data["body"] == "第一集作画很稳"
    assert root_data["status"] == "published"
    assert root_data["parent_id"] is None

    reply = client.post(
        "/api/comments",
        json={
            "target_type": "content",
            "target_id": 42,
            "parent_id": root_data["id"],
            "body": "同意",
        },
    )
    assert reply.status_code == 201
    assert reply.json()["parent_id"] == root_data["id"]

    nested = client.post(
        "/api/comments",
        json={
            "target_type": "content",
            "target_id": 42,
            "parent_id": reply.json()["id"],
            "body": "楼中楼再嵌套",
        },
    )
    assert nested.status_code == 400
    assert "两层" in nested.json()["detail"]

    listed = client.get(
        "/api/comments", params={"target_type": "content", "target_id": 42}
    )
    payload = listed.json()
    assert payload["total"] == 1
    assert len(payload["items"][0]["replies"]) == 1


def test_parent_target_mismatch_and_missing_target_rejected(comment_env):
    client, _, _, _ = comment_env
    root = client.post(
        "/api/comments",
        json={"target_type": "content", "target_id": 10, "body": "作品评论"},
    ).json()
    bad = client.post(
        "/api/comments",
        json={
            "target_type": "article",
            "target_id": 5,
            "parent_id": root["id"],
            "body": "跨类型回复",
        },
    )
    assert bad.status_code == 400
    assert "跨目标" in bad.json()["detail"]

    missing = client.post(
        "/api/comments",
        json={"target_type": "content", "target_id": 99999, "body": "不存在作品的评论"},
    )
    assert missing.status_code == 400


def test_empty_after_strip_and_idempotency(comment_env):
    client, _, _, _ = comment_env
    empty = client.post(
        "/api/comments",
        json={"target_type": "article", "target_id": 5, "body": "   "},
    )
    assert empty.status_code == 422

    payload = {
        "target_type": "article",
        "target_id": 5,
        "body": "只入库一次",
        "client_request_id": "req-001",
    }
    first = client.post("/api/comments", json=payload)
    second = client.post("/api/comments", json=payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] == second.json()["id"]

    listed = client.get(
        "/api/comments", params={"target_type": "article", "target_id": 5}
    )
    assert listed.json()["total"] == 1


def test_rate_limit_and_soft_delete_permissions(comment_env, monkeypatch):
    client, _, state, _ = comment_env
    monkeypatch.setattr(ugc, "COMMENT_PER_MINUTE_LIMIT", 2)
    r1 = client.post(
        "/api/comments", json={"target_type": "content", "target_id": 7, "body": "1"}
    )
    r2 = client.post(
        "/api/comments", json={"target_type": "content", "target_id": 7, "body": "2"}
    )
    r3 = client.post(
        "/api/comments", json={"target_type": "content", "target_id": 7, "body": "3"}
    )
    assert r1.status_code == 201 and r2.status_code == 201
    assert r3.status_code == 429

    comment_id = r1.json()["id"]
    state["user"] = _FakeCurrentUser(id=2, username="bob", is_staff=False)
    denied = client.delete(f"/api/comments/{comment_id}")
    assert denied.status_code == 403

    state["user"] = _FakeCurrentUser(id=1, username="alice", is_staff=False)
    deleted = client.delete(f"/api/comments/{comment_id}")
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "deleted"
    assert deleted.json()["body"] == DELETED_BODY_PLACEHOLDER


def test_graded_moderation_and_admin_approve(comment_env):
    client, _, state, _ = comment_env
    created = client.post(
        "/api/comments",
        json={"target_type": "content", "target_id": 12, "body": "看这个 https://spam.example.com"},
    )
    assert created.status_code == 201
    cid = created.json()["id"]
    assert created.json()["status"] == "pending"

    # 未登录外部视角与其他普通用户均不可见待审评论
    state["user"] = None
    anon = client.get("/api/comments", params={"target_type": "content", "target_id": 12})
    state["user"] = _FakeCurrentUser(id=2, username="bob", is_staff=False)
    other = client.get("/api/comments", params={"target_type": "content", "target_id": 12})
    assert anon.json()["total"] == 0
    assert other.json()["total"] == 0

    # 本人能看到自己的待审评论，但不能自审放行
    state["user"] = _FakeCurrentUser(id=1, username="alice", is_staff=False)
    mine = client.get(
        "/api/comments",
        params={"target_type": "content", "target_id": 12, "include_hidden": "true"},
    )
    assert mine.json()["total"] == 1
    assert mine.json()["items"][0]["status"] == "pending"
    deny = client.patch(f"/api/comments/{cid}/status", json={"status": "published"})
    assert deny.status_code == 403

    state["user"] = _FakeCurrentUser(id=99, username="admin", is_staff=True)
    approve = client.patch(f"/api/comments/{cid}/status", json={"status": "published"})
    assert approve.status_code == 200

    state["user"] = None
    public_list = client.get(
        "/api/comments", params={"target_type": "content", "target_id": 12}
    )
    assert public_list.json()["total"] == 1
