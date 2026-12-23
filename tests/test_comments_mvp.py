from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.comments import (
    CommentActor,
    DELETED_BODY_PLACEHOLDER,
    SQLiteCommentStore,
    SlidingWindowRateLimiter,
    create_comments_router,
)


def _make_app(
    *,
    enabled: bool = True,
    require_moderation: bool = False,
    max_requests: int = 5,
    actor: CommentActor | None = None,
) -> tuple[TestClient, SQLiteCommentStore, dict[str, CommentActor]]:
    store = SQLiteCommentStore(":memory:")
    state = {"actor": actor or CommentActor(user_id=1, username="alice", is_admin=False)}
    app = FastAPI()
    limiter = SlidingWindowRateLimiter(max_requests=max_requests, window_seconds=60)
    router = create_comments_router(
        store=store,
        get_current_user=lambda: state["actor"],
        is_enabled=lambda: enabled,
        require_moderation=require_moderation,
        rate_limiter=limiter,
    )
    app.include_router(router)
    return TestClient(app), store, state


def test_disabled_flag_returns_empty_read_and_403_write():
    client, store, _ = _make_app(enabled=False)
    try:
        res_get = client.get("/api/comments", params={"target_type": "content", "target_id": 1})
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
        store.close()


def test_create_reply_and_two_level_cap():
    client, store, _ = _make_app()
    try:
        root = client.post(
            "/api/comments",
            json={"target_type": "content", "target_id": 42, "body": "  第一集作画很稳  "},
        )
        assert root.status_code == 201
        root_data = root.json()
        assert root_data["body"] == "第一集作画很稳"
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
        reply_data = reply.json()
        assert reply_data["parent_id"] == root_data["id"]

        # Third-level reply must be rejected.
        nested = client.post(
            "/api/comments",
            json={
                "target_type": "content",
                "target_id": 42,
                "parent_id": reply_data["id"],
                "body": "楼中楼再嵌套",
            },
        )
        assert nested.status_code == 400
        assert nested.json()["detail"] == "reply_depth_exceeded"

        listed = client.get("/api/comments", params={"target_type": "content", "target_id": 42})
        assert listed.status_code == 200
        payload = listed.json()
        assert payload["total"] == 1
        assert len(payload["items"][0]["replies"]) == 1
    finally:
        store.close()


def test_parent_target_mismatch_rejected():
    client, store, _ = _make_app()
    try:
        root = client.post(
            "/api/comments",
            json={"target_type": "content", "target_id": 10, "body": "作品评论"},
        ).json()
        bad = client.post(
            "/api/comments",
            json={
                "target_type": "article",
                "target_id": 10,
                "parent_id": root["id"],
                "body": "跨类型回复",
            },
        )
        assert bad.status_code == 400
        assert bad.json()["detail"] == "parent_target_mismatch"
    finally:
        store.close()


def test_empty_after_strip_and_idempotency():
    client, store, _ = _make_app()
    try:
        empty = client.post(
            "/api/comments",
            json={"target_type": "article", "target_id": 5, "body": "   "},
        )
        assert empty.status_code == 422

        first = client.post(
            "/api/comments",
            json={
                "target_type": "article",
                "target_id": 5,
                "body": "只入库一次",
                "client_request_id": "req-001",
            },
        )
        second = client.post(
            "/api/comments",
            json={
                "target_type": "article",
                "target_id": 5,
                "body": "重复提交",
                "client_request_id": "req-001",
            },
        )
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
    finally:
        store.close()


def test_rate_limit_and_soft_delete_permissions():
    client, store, state = _make_app(max_requests=2)
    try:
        r1 = client.post("/api/comments", json={"target_type": "content", "target_id": 7, "body": "1"})
        r2 = client.post("/api/comments", json={"target_type": "content", "target_id": 7, "body": "2"})
        r3 = client.post("/api/comments", json={"target_type": "content", "target_id": 7, "body": "3"})
        assert r1.status_code == 201
        assert r2.status_code == 201
        assert r3.status_code == 429
        assert r3.json()["detail"] == "comment_rate_limited"

        comment_id = r1.json()["id"]
        # Another non-admin user cannot delete alice's comment.
        state["actor"] = CommentActor(user_id=2, username="bob", is_admin=False)
        denied = client.delete(f"/api/comments/{comment_id}")
        assert denied.status_code == 403

        # Author soft-deletes -> body masked.
        state["actor"] = CommentActor(user_id=1, username="alice", is_admin=False)
        deleted = client.delete(f"/api/comments/{comment_id}")
        assert deleted.status_code == 200
        assert deleted.json()["status"] == "deleted"
        assert deleted.json()["body"] == DELETED_BODY_PLACEHOLDER
    finally:
        store.close()


def test_moderation_mode_hides_pending_from_public():
    client, store, state = _make_app(require_moderation=True)
    try:
        created = client.post(
            "/api/comments",
            json={"target_type": "content", "target_id": 9, "body": "待审评论"},
        )
        assert created.status_code == 201
        cid = created.json()["id"]
        assert created.json()["status"] == "pending"

        public_list = client.get("/api/comments", params={"target_type": "content", "target_id": 9})
        assert public_list.json()["total"] == 0

        # Non-admin cannot approve.
        deny = client.patch(f"/api/comments/{cid}/status", json={"status": "published"})
        assert deny.status_code == 403

        # Admin approves -> visible to public.
        state["actor"] = CommentActor(user_id=99, username="admin", is_admin=True)
        approve = client.patch(f"/api/comments/{cid}/status", json={"status": "published"})
        assert approve.status_code == 200

        after_list = client.get("/api/comments", params={"target_type": "content", "target_id": 9})
        assert after_list.json()["total"] == 1
    finally:
        store.close()
