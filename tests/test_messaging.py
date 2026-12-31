"""站内消息与一对一私信专项测试：通知、私信权限/风控、黑名单、撤回、举报、后台公告与轮询隔离。

全部使用独立临时 SQLite + TestClient 覆盖真实页面/表单路由，不访问网络。
测试账号默认注册时间调早 10 天以绕开新注册先审后发；专门验证 pending 延迟通知时单独造新号或敏感词。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import pytest
from auth_helpers import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    USER_PASSWORD,
    USER_USERNAME,
    create_accounts,
    login,
)
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import crud, messaging, ugc
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import (
    ContentComment,
    Notification,
    PrivateMessage,
    UgcReport,
    User,
)

BOB = "bob_user"
BOB_PW = "bob-pass-123"
CAROL = "carol_user"
CAROL_PW = "carol-pass-123"


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'messaging.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
    db = TestingSession()
    try:
        crud.seed_if_empty(db)
    finally:
        db.close()
    create_accounts(TestingSession)

    db = TestingSession()
    try:
        crud.create_user(db, username=BOB, password=BOB_PW, role=crud.ROLE_USER)
        crud.create_user(db, username=CAROL, password=CAROL_PW, role=crud.ROLE_USER)
        old = datetime.now() - timedelta(days=10)
        db.execute(User.__table__.update().values(created_at=old))
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(settings, "ugc_comments_enabled", True)
    monkeypatch.setattr(settings, "private_messages_enabled", True)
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

    clients: list[TestClient] = []

    def client_for(username: str | None = None) -> TestClient:
        client = TestClient(app, follow_redirects=False)
        clients.append(client)
        if username:
            creds = {
                USER_USERNAME: (USER_USERNAME, USER_PASSWORD),
                ADMIN_USERNAME: (ADMIN_USERNAME, ADMIN_PASSWORD),
                BOB: (BOB, BOB_PW),
                CAROL: (CAROL, CAROL_PW),
            }[username]
            resp = login(client, *creds)
            assert resp.status_code == 303, f"{username} 登录失败：{resp.status_code}"
        return client

    try:
        yield SimpleNamespace(
            session_factory=TestingSession,
            client_for=client_for,
        )
    finally:
        for client in clients:
            client.close()
        app.dependency_overrides.pop(get_db, None)


def _uid(sf, username: str) -> int:
    db = sf()
    try:
        return db.scalar(select(User.id).where(User.username == username))
    finally:
        db.close()


def _notifications(sf, user_id: int, kind: str | None = None) -> list[Notification]:
    db = sf()
    try:
        stmt = select(Notification).where(Notification.user_id == user_id).order_by(Notification.id.asc())
        if kind:
            stmt = stmt.where(Notification.kind == kind)
        return list(db.scalars(stmt).all())
    finally:
        db.close()


def _send_pm(client, username: str, body: str, req_id: str = "") -> object:
    return client.post(
        "/messages/send",
        data={
            "recipient_username": username,
            "body": body,
            "client_request_id": req_id,
        },
    )


class TestAccessAndNavigation:
    def test_guest_redirects_and_json_401(self, env):
        guest = env.client_for()
        resp = guest.get("/messages")
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=/messages")
        r2 = guest.get("/api/messages/unread")
        assert r2.status_code == 401
        assert r2.headers["content-type"].startswith("application/json")
        assert guest.get("/api/messages/conversations/1/sync").status_code == 401

    def test_nav_bell_and_profile_pm_button(self, env):
        alice = env.client_for(USER_USERNAME)
        resp = alice.get("/")
        assert resp.status_code == 200
        assert "navbar-msg-link" in resp.text
        assert 'href="/messages?tab=notifications"' in resp.text

        alice_id = _uid(env.session_factory, USER_USERNAME)
        bob_id = _uid(env.session_factory, BOB)
        db = env.session_factory()
        try:
            messaging.add_notification(
                db, user_id=alice_id, actor_id=bob_id, kind=messaging.KIND_SYSTEM, title="测试未读角标"
            )
            db.commit()
        finally:
            db.close()
        html = alice.get("/").text
        assert "测试未读角标" not in html  # 首页只带未读数，不渲染通知正文
        assert 'class="navbar-msg-badge" data-unread-badge >' in html
        assert 'data-unread-badge hidden' not in html

        # 自己主页无发私信按钮，别人主页有
        own_profile = alice.get(f"/users/{USER_USERNAME}")
        assert f"/messages/with/{USER_USERNAME}" not in own_profile.text
        other_profile = alice.get(f"/users/{BOB}")
        assert f"/messages/with/{BOB}" in other_profile.text


class TestNotifications:
    def test_reply_and_review_comment_notifications(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)

        # Bob 在作品讨论区发一条主楼，Alice 回复 Bob
        r = bob.post("/comments", data={"target_type": "content", "target_id": 1, "body": "Bob 的主楼"})
        assert r.status_code == 303
        db = env.session_factory()
        try:
            root_id = db.scalar(select(ContentComment.id).where(ContentComment.body == "Bob 的主楼"))
        finally:
            db.close()

        resp = alice.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": 1,
                "parent_id": str(root_id),
                "reply_to_user_id": str(bob_id),
                "body": "Alice 回复 Bob 的评论",
            },
        )
        assert resp.status_code == 303
        notes = _notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY)
        assert len(notes) == 1
        assert USER_USERNAME in notes[0].title
        assert notes[0].link_url.endswith(f"#comment-{notes[0].object_id}")

        # 自己回复自己不发通知
        bob.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": 1,
                "parent_id": str(root_id),
                "reply_to_user_id": str(bob_id),
                "body": "Bob 回复自己",
            },
        )
        assert len(_notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY)) == 1

        # Bob 发表一篇评价，Alice 在评价下留言 -> Bob 收到「评论了你的评价」
        db = env.session_factory()
        try:
            reviewer = db.get(User, bob_id)
            review, _ = ugc.upsert_review(db, reviewer, 1, kind=ugc.REVIEW_KIND_SHORT, body="很好看的一部作品，推荐！")
        finally:
            db.close()
        alice.post("/comments", data={"target_type": "review", "target_id": review.id, "body": "同感，配乐很棒"})
        notes = _notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY)
        assert len(notes) == 2
        assert any("评论了你的评价" in n.title for n in notes)

        # 未读计数、点开已读并安全跳转、全部标已读
        unread_json = bob.get("/api/messages/unread").json()
        assert unread_json["notifications"] >= 2
        target_note = notes[0]
        opened = bob.get(f"/messages/notifications/{target_note.id}/open")
        assert opened.status_code == 303
        assert opened.headers["location"].startswith("/contents/1#comment-")
        assert bob.get("/api/messages/unread").json()["notifications"] == unread_json["notifications"] - 1

        bob.post("/messages/notifications/read-all", data={"filter": "all"})
        assert bob.get("/api/messages/unread").json()["notifications"] == 0

    def test_cannot_open_other_users_notification(self, env):
        env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)
        db = env.session_factory()
        try:
            messaging.add_notification(db, user_id=bob_id, kind=messaging.KIND_SYSTEM, title="Bob 专属")
            db.commit()
            nid = db.scalar(select(Notification.id).where(Notification.user_id == bob_id))
        finally:
            db.close()

        carol = env.client_for(CAROL)
        resp = carol.get(f"/messages/notifications/{nid}/open")
        assert resp.status_code == 303
        assert resp.headers["location"] == "/messages"
        db = env.session_factory()
        try:
            assert db.get(Notification, nid).is_read is False
        finally:
            db.close()

    def test_vote_notification_dedupe_and_preference(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)
        db = env.session_factory()
        try:
            review, _ = ugc.upsert_review(db, db.get(User, bob_id), 1, kind=ugc.REVIEW_KIND_SHORT, body="值得一看")
        finally:
            db.close()

        # Alice 点赞 -> 取消（未读通知清除）-> 再赞只留 1 条，取消后反复赞也不刷屏
        alice.post("/ugc/vote", data={"target_type": "review", "target_id": review.id})
        assert len(_notifications(env.session_factory, bob_id, messaging.KIND_VOTE)) == 1
        alice.post("/ugc/vote", data={"target_type": "review", "target_id": review.id})
        assert len(_notifications(env.session_factory, bob_id, messaging.KIND_VOTE)) == 0
        for _ in range(3):
            alice.post("/ugc/vote", data={"target_type": "review", "target_id": review.id})  # 赞
            alice.post("/ugc/vote", data={"target_type": "review", "target_id": review.id})  # 取消
        assert _notifications(env.session_factory, bob_id, messaging.KIND_VOTE) == []

        # 关闭点赞通知开关后，新点赞不产生通知
        db = env.session_factory()
        try:
            bob_orm = db.get(User, bob_id)
            crud.update_user_privacy(
                db, bob_orm,
                profile_public=True, show_bio_public=True, show_collections_public=True,
                show_reviews_public=True, notify_vote=False,
            )
        finally:
            db.close()
        bob.post(f"/reviews/{review.id}/delete", data={})  # 清掉旧赞历史，换新对象验证开关
        db = env.session_factory()
        try:
            review2, _ = ugc.upsert_review(db, db.get(User, bob_id), 1, kind=ugc.REVIEW_KIND_SHORT, body="换内容重发一篇评价")
        finally:
            db.close()
        alice.post("/ugc/vote", data={"target_type": "review", "target_id": review2.id})
        assert _notifications(env.session_factory, bob_id, messaging.KIND_VOTE) == []
        _ = bob

    def test_pending_comment_notifies_only_after_approval(self, env, monkeypatch):
        monkeypatch.setattr(settings, "ugc_sensitive_words", "敏感词测试")
        monkeypatch.setattr(settings, "ugc_sensitive_word_action", "review")
        bob = env.client_for(BOB)
        alice = env.client_for(USER_USERNAME)
        admin = env.client_for(ADMIN_USERNAME)
        bob_id = _uid(env.session_factory, BOB)

        root = bob.post("/comments", data={"target_type": "content", "target_id": 1, "body": "Bob 公开主楼"})
        assert root.status_code == 303
        db = env.session_factory()
        try:
            root_id = db.scalar(select(ContentComment.id).where(ContentComment.body == "Bob 公开主楼"))
        finally:
            db.close()

        r = alice.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": 1,
                "parent_id": str(root_id),
                "reply_to_user_id": str(bob_id),
                "body": "这条包含敏感词测试内容",
            },
        )
        assert r.status_code == 303
        assert "comment_pending=1" in r.headers["location"]
        # 未过审：不给 Bob 发回复提醒，也不给作者发通过提醒
        assert _notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY) == []
        alice_id = _uid(env.session_factory, USER_USERNAME)
        assert _notifications(env.session_factory, alice_id, messaging.KIND_COMMENT_APPROVED) == []

        db = env.session_factory()
        try:
            pending_cid = db.scalar(select(ContentComment.id).where(ContentComment.body.like("%敏感词测试%")))
        finally:
            db.close()
        admin.post(f"/manage/ugc/comments/{pending_cid}/moderate", data={"action": "approve", "note": "已核实"})
        assert len(_notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY)) == 1
        assert len(_notifications(env.session_factory, alice_id, messaging.KIND_COMMENT_APPROVED)) == 1

        # 重复点通过（幂等/状态已公开）不重复发
        admin.post(f"/manage/ugc/comments/{pending_cid}/moderate", data={"action": "approve"})
        assert len(_notifications(env.session_factory, alice_id, messaging.KIND_COMMENT_APPROVED)) == 1

    def test_submission_review_notification_and_link(self, env):
        admin = env.client_for(ADMIN_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)
        admin_id = _uid(env.session_factory, ADMIN_USERNAME)

        db = env.session_factory()
        try:
            sub = crud.submit_content(
                db, bob_id, crud.SUBMISSION_KIND_CREATE, "消息测试专属新番", "anime", "投稿简介正文", enforce_limits=False
            )
            row, err = crud.decide_content_submission(
                db, sub.id, approve=False, reviewer_id=admin_id, note="简介信息不足请补充"
            )
            assert err is None and row.status == "rejected"
        finally:
            db.close()

        notes = _notifications(env.session_factory, bob_id, messaging.KIND_SUBMISSION_REJECTED)
        assert len(notes) == 1
        assert "消息测试专属新番" in notes[0].title
        detail = bob.get(notes[0].link_url)
        assert detail.status_code == 200
        assert "简介信息不足请补充" in detail.text
        _ = admin


class TestPrivateMessages:
    def test_stranger_one_message_limit_and_reply_unlock(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)

        # 第一次陌生人私信成功
        r1 = _send_pm(alice, BOB, "你好，想和你交流一下作品", req_id="req-1")
        assert r1.status_code == 303
        assert r1.headers["location"].startswith("/messages/c/")
        conv_id = int(r1.headers["location"].split("/messages/c/")[1].split("?")[0])

        # 对方未回复前第二条被拒
        r2 = _send_pm(alice, BOB, "第二条骚扰消息", req_id="req-2")
        assert r2.status_code == 303
        assert "msg_err=" in r2.headers["location"]
        assert unquote(urlparse(r2.headers["location"]).query)

        # 幂等键重放：同一 client_request_id 重复提交不新增消息
        replay = _send_pm(alice, BOB, "你好，想和你交流一下作品", req_id="req-1")
        assert replay.status_code == 303
        db = env.session_factory()
        try:
            cnt = db.scalar(select(func.count()).select_from(PrivateMessage).where(PrivateMessage.conversation_id == conv_id))
            assert cnt == 1
        finally:
            db.close()

        # Bob 打开会话：未读私信清零、私信通知已读
        bob_page = bob.get(f"/messages/c/{conv_id}")
        assert bob_page.status_code == 200
        assert "你好，想和你交流一下作品" in bob_page.text
        summary = bob.get("/api/messages/unread").json()
        assert summary["messages"] == 0
        assert summary["notifications"] == 0

        # Bob 回复后 Alice 解除陌生人限 1 条
        bob_reply = _send_pm(bob, USER_USERNAME, "你好呀，可以聊", req_id="req-b1")
        assert bob_reply.status_code == 303
        r3 = _send_pm(alice, BOB, "那太好了，我也喜欢这部", req_id="req-3")
        assert r3.status_code == 303 and "sent=1" in r3.headers["location"]
        db = env.session_factory()
        try:
            cnt = db.scalar(select(func.count()).select_from(PrivateMessage).where(PrivateMessage.conversation_id == conv_id))
            assert cnt == 3
        finally:
            db.close()
        _ = bob_id

    def test_private_message_notification_merge_and_read_cycle(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)

        _send_pm(alice, BOB, "第一条私信")
        # Bob 不开会话，直接回一条，让 Alice 能继续发
        _send_pm(bob, USER_USERNAME, "收到，稍等")
        for i in range(5):
            _send_pm(alice, BOB, f"连续消息第{i + 2}条")

        # Bob 未读期间来自 Alice 的私信通知合并为 1 条，正文更新为最后一条
        pm_notes = _notifications(env.session_factory, bob_id, messaging.KIND_PRIVATE_MESSAGE)
        assert len(pm_notes) == 1
        assert pm_notes[0].is_read is False
        assert "连续消息第6条" in pm_notes[0].body
        # Bob 回复时已把自己的已读游标推过第 1 条，未读为后续 5 条
        assert bob.get("/api/messages/unread").json()["messages"] == 5

        # 打开会话后合并通知标已读；再来新私信新建一条未读通知
        conv_id = _conv_id_between(env, USER_USERNAME, BOB)
        bob.get(f"/messages/c/{conv_id}")
        assert bob.get("/api/messages/unread").json()["messages"] == 0
        _send_pm(alice, BOB, "读完之后的新消息")
        pm_notes = _notifications(env.session_factory, bob_id, messaging.KIND_PRIVATE_MESSAGE)
        assert len(pm_notes) == 2
        unread_pm_notes = [n for n in pm_notes if not n.is_read]
        assert len(unread_pm_notes) == 1

    def test_message_policies_and_admin_bypass(self, env):
        alice = env.client_for(USER_USERNAME)
        admin = env.client_for(ADMIN_USERNAME)

        # 切到「仅我回复过的人可发」
        resp = alice.post(
            "/settings/privacy",
            data={
                "profile_public": "1", "show_bio_public": "1", "show_collections_public": "1",
                "show_reviews_public": "1", "message_settings_present": "1",
                "message_policy": messaging.MESSAGE_POLICY_REPLIED, "notify_reply": "1", "notify_vote": "1",
            },
        )
        assert resp.status_code == 303
        r_bob = _send_pm(env.client_for(BOB), USER_USERNAME, "陌生人私信测试")
        assert "msg_err=" in r_bob.headers["location"]
        # 管理员处理反馈不受 replied 档限制
        r_admin = _send_pm(admin, USER_USERNAME, "管理员回访私信")
        assert "sent=1" in r_admin.headers["location"]

        # 切到「关闭私信」：管理员也发不进
        alice.post(
            "/settings/privacy",
            data={
                "profile_public": "1", "show_bio_public": "1",
                "message_settings_present": "1",
                "message_policy": messaging.MESSAGE_POLICY_NONE,
            },
        )
        r_none = _send_pm(admin, USER_USERNAME, "对方已关闭")
        assert "msg_err=" in r_none.headers["location"]

        # 不带 message_settings_present 的旧隐私表单不会改掉私信档位
        alice.post(
            "/settings/privacy",
            data={"profile_public": "1", "show_bio_public": "1"},
        )
        db = env.session_factory()
        try:
            assert db.scalar(select(User.message_policy).where(User.username == USER_USERNAME)) == messaging.MESSAGE_POLICY_NONE
        finally:
            db.close()

        # 非法档位拒绝且不写入
        bad = alice.post(
            "/settings/privacy",
            data={"message_settings_present": "1", "message_policy": "hacked_policy"},
        )
        assert "msg=policy_invalid" in bad.headers["location"]

    def test_blocklist_bidirectional_and_forms(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        # Alice 通过接口拉黑 Bob
        blk = alice.post(
            "/messages/blocks/block",
            data={"username": BOB, "next": "https://evil.example.com/phish"},
        )
        assert blk.status_code == 303
        assert blk.headers["location"].startswith("/settings/privacy")  # 外部 next 被拦截

        # 双向都不能发：Bob -> Alice 失败，Alice -> Bob 也失败
        assert "msg_err=" in _send_pm(bob, USER_USERNAME, "Bob 发不出").headers["location"]
        assert "msg_err=" in _send_pm(alice, BOB, "Alice 自己也发不出").headers["location"]

        # 解除拉黑后恢复
        ub = alice.post("/messages/blocks/unblock", data={"username": BOB, "next": "/settings/privacy"})
        assert "unblock_ok=1" in ub.headers["location"]
        assert "sent=1" in _send_pm(bob, USER_USERNAME, "解除后第一条").headers["location"]

    def test_withdraw_and_visibility_isolation(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        carol = env.client_for(CAROL)

        _send_pm(alice, BOB, "这条会被撤回的秘密内容")
        db = env.session_factory()
        try:
            msg_id = db.scalar(select(PrivateMessage.id).where(PrivateMessage.body == "这条会被撤回的秘密内容"))
        finally:
            db.close()

        # 非会话成员看会话页 404，轮询接口也 404
        conv_id = _conv_id_between(env, USER_USERNAME, BOB)
        assert carol.get(f"/messages/c/{conv_id}").status_code == 404
        assert carol.get(f"/api/messages/conversations/{conv_id}/sync").status_code == 404

        # Bob 不能撤回 Alice 的消息
        r_bad = bob.post(f"/messages/messages/{msg_id}/withdraw")
        assert "msg_err=" in r_bad.headers["location"]

        r_ok = alice.post(f"/messages/messages/{msg_id}/withdraw")
        assert r_ok.status_code == 303
        html = bob.get(f"/messages/c/{conv_id}").text
        assert "撤回了一条消息" in html
        assert "这条会被撤回的秘密内容" not in html

        # 轮询增量同步只返回 after_id 之后的新消息
        _send_pm(bob, USER_USERNAME, "撤回后的新回复")
        sync = bob.get(f"/api/messages/conversations/{conv_id}/sync?after_id={msg_id}").json()
        assert sync["ok"] is True
        assert [m["body_display"] for m in sync["messages"]] == ["撤回后的新回复"]
        assert sync["unread"]["messages"] == 0

    def test_clear_conversation_only_for_me(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        _send_pm(alice, BOB, "清空前的话")
        conv_id = _conv_id_between(env, USER_USERNAME, BOB)

        r = alice.post(f"/messages/c/{conv_id}/clear")
        assert r.status_code == 303
        # Alice 收件箱不再显示，Bob 仍能看到
        alice_inbox = alice.get("/messages?tab=direct").text
        assert f"/messages/c/{conv_id}" not in alice_inbox
        assert "清空前的话" in bob.get(f"/messages/c/{conv_id}").text

        # Bob 再发新消息后重新出现在 Alice 收件箱，且 Alice 只看到新消息（清空游标生效）
        _send_pm(bob, USER_USERNAME, "清空后的新留言")
        alice_inbox2 = alice.get("/messages?tab=direct").text
        assert f"/messages/c/{conv_id}" in alice_inbox2
        alice_chat = alice.get(f"/messages/c/{conv_id}").text
        assert "清空后的新留言" in alice_chat
        assert "清空前的话" not in alice_chat

    def test_pm_word_filter_and_rate_limit(self, env, monkeypatch):
        alice = env.client_for(USER_USERNAME)
        # 先正常发一条建成会话，Bob 回复解锁陌生人条数后，验证违规词与限流
        _send_pm(alice, BOB, "先正常聊一句")
        bob = env.client_for(BOB)
        _send_pm(bob, USER_USERNAME, "收到，聊吧")
        monkeypatch.setattr(settings, "ugc_block_words", "硬拦截词甲")
        r = _send_pm(alice, BOB, "包含硬拦截词甲的内容")
        assert "msg_err=" in r.headers["location"]
        assert "msg_err=" in unquote(r.headers["location"])

        # 频率限制：达到每分钟上限后拒绝
        db = env.session_factory()
        try:
            alice_orm = db.scalar(select(User).where(User.username == USER_USERNAME))
            conv_id = _conv_id_between(env, USER_USERNAME, BOB)
            now = datetime.now()
            for i in range(messaging.MESSAGE_PER_MINUTE_LIMIT):
                db.add(PrivateMessage(
                    conversation_id=conv_id, sender_id=alice_orm.id, body=f"压测{i}",
                    status="normal", created_at=now, updated_at=now,
                ))
            db.commit()
        finally:
            db.close()
        limited = _send_pm(alice, BOB, "再发一条")
        assert "频繁" in unquote(limited.headers["location"])


class TestPrivateMessageReportsAndAdmin:
    def test_pm_report_context_moderation_and_mute(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        admin = env.client_for(ADMIN_USERNAME)
        alice_id = _uid(env.session_factory, USER_USERNAME)
        bob_id = _uid(env.session_factory, BOB)

        _send_pm(alice, BOB, "第一句正常打招呼")
        _send_pm(bob, USER_USERNAME, "你好，什么事")
        _send_pm(alice, BOB, "被举报的辱骂言论")
        db = env.session_factory()
        try:
            msg_id = db.scalar(select(PrivateMessage.id).where(PrivateMessage.body == "被举报的辱骂言论"))
        finally:
            db.close()
        conv_id = _conv_id_between(env, USER_USERNAME, BOB)

        # 非会话成员不能举报私信；会话接收人可以举报
        carol = env.client_for(CAROL)
        bad_rep = carol.post(
            "/ugc/report",
            data={"target_type": "private_message", "target_id": str(msg_id), "reason": "abuse"},
        )
        assert "report_err=" in bad_rep.headers["location"]

        ok_rep = bob.post(
            "/ugc/report",
            data={
                "target_type": "private_message",
                "target_id": str(msg_id),
                "reason": "abuse",
                "next": f"/messages/c/{conv_id}",
            },
        )
        assert "report_ok=1" in ok_rep.headers["location"]

        # 后台举报队列展示私信标识与上下文
        queue_html = admin.get("/manage/ugc?tab=reports").text
        assert "被举报的辱骂言论" in queue_html
        assert "私信" in queue_html
        assert "会话双方" in queue_html

        db = env.session_factory()
        try:
            rep_id = db.scalar(select(UgcReport.id).where(UgcReport.target_type == "private_message", UgcReport.target_id == msg_id))
        finally:
            db.close()
        handle = admin.post(
            f"/manage/ugc/reports/{rep_id}/handle",
            data={"action": "hide", "note": "核实存在人身攻击", "mute_days": "1"},
        )
        assert handle.status_code == 303

        db = env.session_factory()
        try:
            pm = db.get(PrivateMessage, msg_id)
            assert pm.status == messaging.PM_STATUS_HIDDEN
            rep = db.get(UgcReport, rep_id)
            assert rep.status == "resolved"
        finally:
            db.close()
        assert len(_notifications(env.session_factory, alice_id, messaging.KIND_MESSAGE_MODERATED)) == 1
        assert len(_notifications(env.session_factory, alice_id, messaging.KIND_MUTED)) == 1

        # 被禁言用户发不出私信；对话里也只显示隐藏占位
        muted_send = _send_pm(alice, BOB, "禁言期间再发")
        assert "禁言" in unquote(muted_send.headers["location"])
        bob_html = bob.get(f"/messages/c/{conv_id}").text
        assert "被举报的辱骂言论" not in bob_html
        assert "该私信已被管理员隐藏" in bob_html
        assert _uid(env.session_factory, CAROL) != bob_id  # sanity

    def test_admin_system_notifications_targeted_and_broadcast(self, env):
        alice = env.client_for(USER_USERNAME)
        admin = env.client_for(ADMIN_USERNAME)

        assert alice.get("/admin/notifications").status_code == 403
        assert alice.post("/admin/notifications", data={"title": "x", "body": "y"}).status_code == 403

        # 非站内跳转链接拒绝
        bad_link = admin.post(
            "/admin/notifications",
            data={"title": "标题", "body": "正文", "link_url": "//evil.example.com", "usernames": BOB},
        )
        assert "error=" in bad_link.headers["location"]

        # 定向多人发送，带未找到用户名提示
        ok = admin.post(
            "/admin/notifications",
            data={
                "title": "今晚维护公告",
                "body": "预计 23:30 到 23:45 重启服务",
                "link_url": "/schedule",
                "usernames": f"{BOB}, {CAROL}，not_exist_user",
            },
        )
        assert ok.status_code == 303
        assert "sent=2" in ok.headers["location"]
        assert "not_exist_user" in unquote(ok.headers["location"])
        admin_html = admin.get("/admin/notifications").text
        assert "今晚维护公告" in admin_html and "not_exist_user" not in admin_html

        bob_notes = _notifications(env.session_factory, _uid(env.session_factory, BOB), messaging.KIND_SYSTEM)
        assert len(bob_notes) == 1 and bob_notes[0].link_url == "/schedule"

        # 全体广播
        total_users = env.session_factory().query(User).count()
        broadcast = admin.post(
            "/admin/notifications",
            data={"title": "全站公告", "body": "感谢使用 Otaku", "all_users": "1"},
        )
        assert f"sent={total_users}" in broadcast.headers["location"]
        assert alice.get("/api/messages/unread").json()["notifications"] == 1

    def test_global_ugc_switch_and_pm_switch(self, env, monkeypatch):
        alice = env.client_for(USER_USERNAME)
        monkeypatch.setattr(settings, "private_messages_enabled", False)
        r = _send_pm(alice, BOB, "开关关闭时发送")
        assert "msg_err=" in r.headers["location"]
        # 历史仍可查看（空会话页正常 200）
        page = alice.get(f"/messages/with/{BOB}")
        assert page.status_code == 200 and "私信功能已临时关闭" in page.text


class TestReviewHardeningRegressions:
    def test_spoofed_reply_to_user_id_cannot_spam_arbitrary_user(self, env):
        # Carol 发一条主楼，Alice 回复时篡改 reply_to_user_id 为 Bob（Bob 不在该楼内）
        carol = env.client_for(CAROL)
        alice = env.client_for(USER_USERNAME)
        carol.post("/comments", data={"target_type": "content", "target_id": 1, "body": "Carol 的主楼"})
        bob_id = _uid(env.session_factory, BOB)
        carol_id = _uid(env.session_factory, CAROL)
        db = env.session_factory()
        try:
            root_id = db.scalar(select(ContentComment.id).where(ContentComment.body == "Carol 的主楼"))
        finally:
            db.close()

        alice.post(
            "/comments",
            data={
                "target_type": "content",
                "target_id": 1,
                "parent_id": str(root_id),
                "reply_to_user_id": str(bob_id),  # 伪造指向 Bob
                "body": "真正的回复对象是主楼作者 Carol",
            },
        )
        assert _notifications(env.session_factory, bob_id, messaging.KIND_COMMENT_REPLY) == []
        carol_notes = _notifications(env.session_factory, carol_id, messaging.KIND_COMMENT_REPLY)
        assert len(carol_notes) == 1

    def test_withdraw_cleans_notification_and_sync_recent_updates(self, env):
        alice = env.client_for(USER_USERNAME)
        bob = env.client_for(BOB)
        bob_id = _uid(env.session_factory, BOB)

        _send_pm(alice, BOB, "普通第一句")
        _send_pm(bob, USER_USERNAME, "Bob 先回一句")  # 解锁陌生人条数
        _send_pm(alice, BOB, "最后一条含敏感秘密原文")  # 这是会话最后一条 -> 未读私信通知摘要取自它
        pm_notes = _notifications(env.session_factory, bob_id, messaging.KIND_PRIVATE_MESSAGE)
        assert len(pm_notes) == 1 and "最后一条含敏感秘密原文" in pm_notes[0].body

        db = env.session_factory()
        try:
            last_id = db.scalar(
                select(PrivateMessage.id).where(PrivateMessage.body == "最后一条含敏感秘密原文")
            )
        finally:
            db.close()
        alice.post(f"/messages/messages/{last_id}/withdraw")

        # 未读通知摘要被刷新为撤回占位，不再残留原文
        updated_notes = _notifications(env.session_factory, bob_id, messaging.KIND_PRIVATE_MESSAGE)
        assert "最后一条含敏感秘密原文" not in updated_notes[0].body
        assert "撤回了一条消息" in updated_notes[0].body

        # 轮询返回 recent 状态供已打开页面替换气泡文本
        conv_id = _conv_id_between(env, USER_USERNAME, BOB)
        sync = bob.get(f"/api/messages/conversations/{conv_id}/sync?after_id=0").json()
        recent_map = {m["id"]: m for m in sync["recent"]}
        assert last_id in recent_map
        assert recent_map[last_id]["body_display"] == "撤回了一条消息"
        assert recent_map[last_id]["is_plain"] is False

    def test_system_notification_overlong_link_rejected(self, env):
        admin = env.client_for(ADMIN_USERNAME)
        bob_id = _uid(env.session_factory, BOB)
        r = admin.post(
            "/admin/notifications",
            data={"title": "标题", "body": "正文", "link_url": "/contents/" + "1" * 520, "usernames": BOB},
        )
        assert "error=" in r.headers["location"]
        assert _notifications(env.session_factory, bob_id, messaging.KIND_SYSTEM) == []


def _conv_id_between(env, name_a: str, name_b: str) -> int:
    db = env.session_factory()
    try:
        a = db.scalar(select(User.id).where(User.username == name_a))
        b = db.scalar(select(User.id).where(User.username == name_b))
        conv = messaging.find_conversation(db, a, b)
        assert conv is not None, f"{name_a} 与 {name_b} 之间应存在会话"
        return conv.id
    finally:
        db.close()
