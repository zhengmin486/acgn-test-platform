"""站内消息与一对一私信领域层：通知中心、会话/私信、黑名单、防骚扰与管理员公告。

放在独立模块而不继续塞进 crud.py，与 app/ugc.py 同一思路：
- 写规则集中一处：表单页（app/messaging_pages.py）、UGC 事件（app/ugc.py）、
  投稿审核（app/crud.decide_content_submission）与后台公告（app/site_admin_pages.py）
  复用同一套去重、权限和隐私判断；
- 通知与主操作同事务落库：领域函数只 ``db.add`` / ``db.flush``，由调用方统一 ``commit``，
  避免「评论发出去了但通知写一半」或「评论回滚了通知却留下」；
- 弱关联 + 显式索引：不建跨表外键，孤儿对象在渲染层兜底降级显示。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Article,
    Content,
    ContentComment,
    ContentReview,
    MessageBlock,
    Notification,
    PrivateConversation,
    PrivateMessage,
    User,
)

logger = logging.getLogger(__name__)

# ---------- 常量与枚举 ----------

KIND_COMMENT_REPLY = "comment_reply"
KIND_VOTE = "vote"
KIND_REVIEW_APPROVED = "review_approved"
KIND_REVIEW_HIDDEN = "review_hidden"
KIND_REVIEW_DELETED = "review_deleted"
KIND_COMMENT_APPROVED = "comment_approved"
KIND_COMMENT_HIDDEN = "comment_hidden"
KIND_COMMENT_DELETED = "comment_deleted"
KIND_SUBMISSION_APPROVED = "submission_approved"
KIND_SUBMISSION_REJECTED = "submission_rejected"
KIND_MESSAGE_MODERATED = "message_moderated"
KIND_MUTED = "muted"
KIND_SYSTEM = "system"
KIND_PRIVATE_MESSAGE = "private_message"

# 通知列表筛选桶：键 -> (SQL kind 集合或 None 表示全部, 仅未读标记)
NOTIFICATION_FILTERS = {
    "all": (None, False),
    "unread": (None, True),
    "reply": ((KIND_COMMENT_REPLY,), False),
    "vote": ((KIND_VOTE,), False),
    "system": (
        (
            KIND_REVIEW_APPROVED,
            KIND_REVIEW_HIDDEN,
            KIND_REVIEW_DELETED,
            KIND_COMMENT_APPROVED,
            KIND_COMMENT_HIDDEN,
            KIND_COMMENT_DELETED,
            KIND_SUBMISSION_APPROVED,
            KIND_SUBMISSION_REJECTED,
            KIND_MESSAGE_MODERATED,
            KIND_MUTED,
            KIND_SYSTEM,
        ),
        False,
    ),
}

MESSAGE_POLICY_EVERYONE = "everyone"
MESSAGE_POLICY_REPLIED = "replied"
MESSAGE_POLICY_NONE = "none"
MESSAGE_POLICIES = (MESSAGE_POLICY_EVERYONE, MESSAGE_POLICY_REPLIED, MESSAGE_POLICY_NONE)
MESSAGE_POLICY_LABELS = {
    MESSAGE_POLICY_EVERYONE: "所有人可发（陌生人未获回复前限 1 条）",
    MESSAGE_POLICY_REPLIED: "仅我回复过的人可发",
    MESSAGE_POLICY_NONE: "关闭私信（所有人不可发）",
}
MESSAGE_POLICY_HINTS = {
    MESSAGE_POLICY_EVERYONE: "其他登录用户可给你发第一条私信，但在你回复之前对方最多只能发 1 条。",
    MESSAGE_POLICY_REPLIED: "只有你在这个会话里回复过的人才能继续给你发私信；陌生人和未回复对象都发不进来。",
    MESSAGE_POLICY_NONE: "关闭后任何人都不能给你发私信（已有会话也会锁定输入框）；通知中心不受影响。",
}

PM_STATUS_NORMAL = "normal"
PM_STATUS_HIDDEN = "hidden"
PM_STATUS_DELETED = "deleted"
PM_STATUS_LABELS = {
    PM_STATUS_NORMAL: "正常",
    PM_STATUS_HIDDEN: "已被隐藏",
    PM_STATUS_DELETED: "已删除",
}
WITHDRAW_NOTE = "withdrawn"
WITHDRAW_WINDOW_HOURS = 24

MAX_PRIVATE_MESSAGE_BODY = 2000
MAX_NOTIFICATION_TITLE = 120
MAX_NOTIFICATION_BODY = 500
MESSAGE_PER_MINUTE_LIMIT = 20
MESSAGE_PER_HOUR_LIMIT = 100
NEW_CONVERSATION_PER_DAY_LIMIT = 20

_EXCERPT_WHITESPACE_RE = re.compile(r"\s+")


def _excerpt(text: str, limit: int = 140) -> str:
    compact = _EXCERPT_WHITESPACE_RE.sub(" ", (text or "").strip())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _safe_internal_url(raw: str, fallback: str = "/messages") -> str:
    value = (raw or "").strip()
    if not value.startswith("/") or value.startswith("//"):
        return fallback
    return value[:500]


def _match_words(text: str, words: tuple[str, ...]) -> bool:
    lower = (text or "").lower()
    return any(w.lower() in lower for w in words if w)


# ---------- 未读统计（导航角标与轮询接口共用） ----------


def count_unread_notifications(db: Session, user_id: int) -> int:
    if not user_id:
        return 0
    return (
        db.scalar(
            select(func.count()).select_from(Notification).where(
                Notification.user_id == user_id,
                Notification.is_read.is_(False),
            )
        )
        or 0
    )


def _viewer_is_low(conv: PrivateConversation, viewer_id: int) -> bool:
    return conv.user_low_id == viewer_id


def _read_cursor(conv: PrivateConversation, viewer_id: int) -> int:
    return conv.low_last_read_id if _viewer_is_low(conv, viewer_id) else conv.high_last_read_id


def _cleared_cursor(conv: PrivateConversation, viewer_id: int) -> int:
    return conv.low_cleared_id if _viewer_is_low(conv, viewer_id) else conv.high_cleared_id


def _set_read_cursor(conv: PrivateConversation, viewer_id: int, value: int) -> None:
    if _viewer_is_low(conv, viewer_id):
        conv.low_last_read_id = value
    else:
        conv.high_last_read_id = value


def _set_cleared_cursor(conv: PrivateConversation, viewer_id: int, value: int) -> None:
    if _viewer_is_low(conv, viewer_id):
        conv.low_cleared_id = value
    else:
        conv.high_cleared_id = value


def peer_id_for(conv: PrivateConversation, viewer_id: int) -> int:
    return conv.user_high_id if _viewer_is_low(conv, viewer_id) else conv.user_low_id


def _conv_unread_count(db: Session, conv: PrivateConversation, viewer_id: int) -> int:
    read_after = _read_cursor(conv, viewer_id)
    floor = max(read_after, _cleared_cursor(conv, viewer_id))
    return (
        db.scalar(
            select(func.count()).select_from(PrivateMessage).where(
                PrivateMessage.conversation_id == conv.id,
                PrivateMessage.sender_id != viewer_id,
                PrivateMessage.id > floor,
                PrivateMessage.status != PM_STATUS_DELETED,
            )
        )
        or 0
    )


def count_unread_private_messages(db: Session, user_id: int) -> int:
    """未读私信条数（已清空历史里被删掉的不计，撤回占位不计入新未读）。

    先用 SQL 筛出「确实有未读」的会话，只对这几行会话逐会话 COUNT，不全表拉内存。
    """
    if not user_id:
        return 0
    # 两条扁平聚合 COUNT（low 成员身份 / high 成员身份各一条），无 N+1、不实例化会话 ORM。
    low_count = db.scalar(
        select(func.count(PrivateMessage.id))
        .join(PrivateConversation, PrivateMessage.conversation_id == PrivateConversation.id)
        .where(
            PrivateConversation.user_low_id == user_id,
            PrivateMessage.sender_id != user_id,
            PrivateMessage.status != PM_STATUS_DELETED,
            PrivateMessage.id > PrivateConversation.low_last_read_id,
            PrivateMessage.id > PrivateConversation.low_cleared_id,
        )
    ) or 0
    high_count = db.scalar(
        select(func.count(PrivateMessage.id))
        .join(PrivateConversation, PrivateMessage.conversation_id == PrivateConversation.id)
        .where(
            PrivateConversation.user_high_id == user_id,
            PrivateMessage.sender_id != user_id,
            PrivateMessage.status != PM_STATUS_DELETED,
            PrivateMessage.id > PrivateConversation.high_last_read_id,
            PrivateMessage.id > PrivateConversation.high_cleared_id,
        )
    ) or 0
    return int(low_count) + int(high_count)


def unread_summary(db: Session, user_id: int) -> dict[str, int]:
    notifications = count_unread_notifications(db, user_id)
    messages = count_unread_private_messages(db, user_id)
    return {
        "notifications": notifications,
        "messages": messages,
        "total": notifications + messages,
    }


# ---------- 通知写入与事件规则 ----------


def add_notification(
    db: Session,
    *,
    user_id: int,
    kind: str,
    title: str,
    actor_id: int | None = None,
    body: str = "",
    link_url: str = "",
    object_type: str = "",
    object_id: int = 0,
    dedupe: bool = False,
) -> Notification | None:
    """追加一条通知到当前事务（不自行 commit）。

    - 自己触发的不发给自己；
    - dedupe=True 时按 (user_id, kind, object_type, object_id, actor_id) 判重。
    """
    if not user_id or (actor_id and actor_id == user_id):
        return None
    if dedupe:
        stmt = select(Notification.id).where(
            Notification.user_id == user_id,
            Notification.kind == kind,
            Notification.object_type == object_type,
            Notification.object_id == object_id,
        )
        if actor_id:
            stmt = stmt.where(Notification.actor_id == actor_id)
        if db.scalar(stmt.limit(1)) is not None:
            return None
    recipient = db.get(User, user_id)
    if recipient is None:
        return None
    if kind == KIND_COMMENT_REPLY and not recipient.notify_reply:
        return None
    if kind == KIND_VOTE and not recipient.notify_vote:
        return None

    row = Notification(
        user_id=user_id,
        actor_id=actor_id or None,
        kind=kind,
        title=title[:MAX_NOTIFICATION_TITLE],
        body=_excerpt(body, MAX_NOTIFICATION_BODY),
        link_url=_safe_internal_url(link_url, "/messages"),
        object_type=object_type,
        object_id=object_id or 0,
        is_read=False,
        created_at=datetime.now(),
    )
    db.add(row)
    return row


def _comment_anchor_url(row: ContentComment) -> str:
    if row.target_type == "content":
        return f"/contents/{row.target_id}#comment-{row.id}"
    if row.target_type == "article":
        return f"/articles/{row.target_id}#comment-{row.id}"
    if row.target_type == "review":
        return f"/reviews/{row.target_id}#comment-{row.id}"
    return "/messages"


def _comment_board_url(row: ContentComment) -> str:
    if row.target_type == "content":
        return f"/contents/{row.target_id}#comments"
    if row.target_type == "article":
        return f"/articles/{row.target_id}#comments"
    if row.target_type == "review":
        return f"/reviews/{row.target_id}#replies"
    return "/me"


def _comment_place_label(db: Session, row: ContentComment) -> str:
    if row.target_type == "content":
        obj = db.get(Content, row.target_id)
        return f"作品「{obj.title if obj else row.target_id}」"
    if row.target_type == "article":
        obj = db.get(Article, row.target_id)
        return f"资讯「{obj.title if obj else row.target_id}」"
    review = db.get(ContentReview, row.target_id)
    return "你的评价" if review else "评价"


def notify_comment_event(db: Session, row: ContentComment, actor: User) -> None:
    """评论/回复公开后触发通知：回复通知被回复人，评价下的主楼通知评价作者。

    待审核（pending）评论不调用本函数；后台放行时再调用（内部 dedupe 防重）。
    """
    if row.status != "published":
        return
    recipient_id: int | None = None
    title = ""
    if row.parent_id is not None:
        parent = db.get(ContentComment, row.parent_id)
        recipient_id = row.reply_to_user_id or (parent.user_id if parent else None)
        title = f"{actor.username} 回复了你的评论"
    elif row.target_type == "review":
        review = db.get(ContentReview, row.target_id)
        recipient_id = review.user_id if review else None
        title = f"{actor.username} 评论了你的评价"

    if not recipient_id or recipient_id == actor.id:
        return
    place = _comment_place_label(db, row)
    body_text = f"{place} · {row.body}" if place != "你的评价" else row.body
    add_notification(
        db,
        user_id=recipient_id,
        kind=KIND_COMMENT_REPLY,
        actor_id=actor.id,
        title=title,
        body=body_text,
        link_url=_comment_anchor_url(row),
        object_type="comment",
        object_id=row.id,
        dedupe=True,
    )


def notify_vote_event(
    db: Session, actor: User, *, target_type: str, target: ContentReview | ContentComment, liked: bool
) -> None:
    """点赞通知：同一用户对同一目标最多留一条点赞通知；取消点赞清掉未读提醒。"""
    owner_id = target.user_id
    link = f"/reviews/{target.id}" if target_type == "review" else _comment_anchor_url(target)
    if not liked:
        db.execute(
            delete(Notification).where(
                Notification.user_id == owner_id,
                Notification.kind == KIND_VOTE,
                Notification.actor_id == actor.id,
                Notification.object_type == target_type,
                Notification.object_id == target.id,
                Notification.is_read.is_(False),
            )
        )
        return
    label = "给你的评价点了赞" if target_type == "review" else "给你的评论点了赞"
    add_notification(
        db,
        user_id=owner_id,
        kind=KIND_VOTE,
        actor_id=actor.id,
        title=f"{actor.username} {label}",
        body=target.body,
        link_url=link,
        object_type=target_type,
        object_id=target.id,
        dedupe=True,
    )


def notify_review_moderation(
    db: Session,
    review: ContentReview,
    *,
    action: str,
    note: str = "",
    link_override: str | None = None,
) -> None:
    labels = {
        "approve": (KIND_REVIEW_APPROVED, "你的评价已通过审核，现已公开"),
        "hide": (KIND_REVIEW_HIDDEN, "你的评价因不符合社区规范已被隐藏"),
        "delete": (KIND_REVIEW_DELETED, "你的评价已被管理员删除"),
    }
    found = labels.get(action)
    if not found:
        return
    kind, title = found
    link = link_override or (
        "/me?tab=reviews" if action == "delete" else f"/reviews/{review.id}"
    )
    detail = note or (f"原因：{review.moderation_note}" if review.moderation_note else "")
    body = f"{detail}（原内容：{review.body}）" if detail else review.body
    add_notification(
        db,
        user_id=review.user_id,
        kind=kind,
        title=title,
        body=body,
        link_url=link,
        object_type="review_mod",
        object_id=review.id,
        dedupe=(action == "approve"),
    )


def notify_comment_moderation(
    db: Session, row: ContentComment, *, action: str, note: str = ""
) -> None:
    labels = {
        "approve": (KIND_COMMENT_APPROVED, "你的评论已通过审核，现已公开"),
        "hide": (KIND_COMMENT_HIDDEN, "你的评论因不符合社区规范已被隐藏"),
        "delete": (KIND_COMMENT_DELETED, "你的评论已被管理员删除"),
    }
    found = labels.get(action)
    if not found:
        return
    kind, title = found
    detail = note or (f"原因：{row.moderation_note}" if row.moderation_note else "")
    body = f"{detail}（原内容：{row.body}）" if detail else row.body
    link = _comment_anchor_url(row) if action == "approve" else _comment_board_url(row)
    add_notification(
        db,
        user_id=row.user_id,
        kind=kind,
        title=title,
        body=body,
        link_url=link,
        object_type="comment_mod",
        object_id=row.id,
        dedupe=(action == "approve"),
    )


def notify_message_moderation(
    db: Session, row: PrivateMessage, *, action: str, note: str = ""
) -> None:
    title = "你的一条私信因被举报违规已被隐藏" if action == "hide" else "你的一条私信因被举报违规已被删除"
    body = note or "请遵守社区规范，友善交流"
    add_notification(
        db,
        user_id=row.sender_id,
        kind=KIND_MESSAGE_MODERATED,
        title=title,
        body=body,
        link_url="/messages?tab=direct",
        object_type="private_message",
        object_id=row.id,
    )


def notify_user_muted(db: Session, user: User) -> None:
    from app import ugc  # 局部导入避免模块环

    label = ugc.mute_label(user)
    add_notification(
        db,
        user_id=user.id,
        kind=KIND_MUTED,
        title=f"你的账号已被禁言（{label}）",
        body=f"{label}，期间暂时无法发布评价、评论或发送私信。如有疑问可在解禁后联系管理员。",
        link_url="/me",
        object_type="mute",
        object_id=user.id,
    )


def notify_submission_decided(db: Session, row, *, approve: bool, note: str = "") -> None:
    kind = KIND_SUBMISSION_APPROVED if approve else KIND_SUBMISSION_REJECTED
    status_text = "已通过审核" if approve else "未通过审核（已被驳回）"
    body = note or ("感谢补充，已写入作品库。" if approve else "可点进详情查看具体原因。")
    add_notification(
        db,
        user_id=row.user_id,
        kind=kind,
        title=f"你的作品申请「{row.title}」{status_text}",
        body=body,
        link_url=f"/submissions/{row.id}",
        object_type="submission",
        object_id=row.id,
        dedupe=True,
    )


# ---------- 通知查询与已读 ----------


def list_notifications(
    db: Session, user_id: int, *, filter_key: str = "all", page: int = 1, page_size: int = 20
) -> tuple[int, int, int, list[dict]]:
    """返回 (筛选后总数, 当前页码, 总页数, 带 actor 字典的列表)。"""
    kinds, only_unread = NOTIFICATION_FILTERS.get(filter_key, NOTIFICATION_FILTERS["all"])
    filter_key = filter_key if filter_key in NOTIFICATION_FILTERS else "all"
    conditions = [Notification.user_id == user_id]
    if kinds is not None:
        conditions.append(Notification.kind.in_(kinds))
    if only_unread:
        conditions.append(Notification.is_read.is_(False))

    total = db.scalar(select(func.count()).select_from(Notification).where(*conditions)) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    rows = list(
        db.scalars(
            select(Notification)
            .where(*conditions)
            .order_by(Notification.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    actor_ids = list({r.actor_id for r in rows if r.actor_id})
    actors = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(actor_ids))).all()}
        if actor_ids
        else {}
    )
    items = [{"notification": r, "actor": actors.get(r.actor_id)} for r in rows]
    return total, page, total_pages, items


def open_notification(db: Session, notification_id: int, user_id: int) -> str:
    """把本人某条通知标已读并返回其跳转地址（不存在或非本人返回空串）。"""
    row = db.get(Notification, notification_id)
    if row is None or row.user_id != user_id:
        return ""
    if not row.is_read:
        row.is_read = True
        db.commit()
    return _safe_internal_url(row.link_url, "/messages")


def mark_all_notifications_read(db: Session, user_id: int) -> int:
    result = db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.is_read.is_(False))
        .values(is_read=True)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return int(result.rowcount or 0)


# ---------- 黑名单 ----------


def is_blocked_between(db: Session, uid_a: int, uid_b: int) -> bool:
    if not uid_a or not uid_b:
        return False
    return (
        db.scalar(
            select(MessageBlock.id)
            .where(
                or_(
                    and_(MessageBlock.blocker_id == uid_a, MessageBlock.blocked_id == uid_b),
                    and_(MessageBlock.blocker_id == uid_b, MessageBlock.blocked_id == uid_a),
                )
            )
            .limit(1)
        )
        is not None
    )


def is_blocked_by_me(db: Session, blocker_id: int, target_id: int) -> bool:
    return (
        db.scalar(
            select(MessageBlock.id).where(
                MessageBlock.blocker_id == blocker_id,
                MessageBlock.blocked_id == target_id,
            )
        )
        is not None
    )


def block_user(db: Session, blocker: User, target: User) -> bool:
    if target is None or target.id == blocker.id:
        raise ValueError("不能拉黑自己或空用户")
    if is_blocked_by_me(db, blocker.id, target.id):
        return False
    db.add(MessageBlock(blocker_id=blocker.id, blocked_id=target.id, created_at=datetime.now()))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return True


def unblock_user(db: Session, blocker_id: int, target_id: int) -> bool:
    result = db.execute(
        delete(MessageBlock).where(
            MessageBlock.blocker_id == blocker_id,
            MessageBlock.blocked_id == target_id,
        )
    )
    db.commit()
    return (result.rowcount or 0) > 0


def list_blocked_users(db: Session, blocker_id: int) -> list[dict]:
    rows = list(
        db.scalars(
            select(MessageBlock)
            .where(MessageBlock.blocker_id == blocker_id)
            .order_by(MessageBlock.id.desc())
        ).all()
    )
    user_ids = [r.blocked_id for r in rows]
    users = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )
    return [{"block": r, "user": users.get(r.blocked_id)} for r in rows]


# ---------- 私信会话与消息 ----------


def find_conversation(db: Session, uid_a: int, uid_b: int) -> PrivateConversation | None:
    low, high = (uid_a, uid_b) if uid_a < uid_b else (uid_b, uid_a)
    return db.scalar(
        select(PrivateConversation).where(
            PrivateConversation.user_low_id == low,
            PrivateConversation.user_high_id == high,
        )
    )


def get_participant_conversation(
    db: Session, conversation_id: int, viewer_id: int
) -> PrivateConversation | None:
    conv = db.get(PrivateConversation, conversation_id)
    if conv is None or viewer_id not in (conv.user_low_id, conv.user_high_id):
        return None
    return conv


def _recipient_has_spoken(db: Session, conv: PrivateConversation | None, recipient_id: int) -> bool:
    if conv is None:
        return False
    return (
        db.scalar(
            select(PrivateMessage.id)
            .where(
                PrivateMessage.conversation_id == conv.id,
                PrivateMessage.sender_id == recipient_id,
            )
            .limit(1)
        )
        is not None
    )


def check_message_permission(
    db: Session, sender: User, recipient: User | None, conv: PrivateConversation | None = None
) -> tuple[bool, str]:
    """能否发私信（发信前校验与会话页输入框状态共用同一套规则）。"""
    from app import ugc  # 局部导入避免模块环

    if not settings.private_messages_enabled:
        return False, "私信功能已临时关闭，请稍后再试"
    if recipient is None:
        return False, "对方账号不存在"
    if recipient.id == sender.id:
        return False, "不能给自己发私信"
    if ugc._is_muted(sender):
        return False, f"{ugc.mute_label(sender)}，暂时无法发送私信"
    if is_blocked_between(db, sender.id, recipient.id):
        return False, "你们之间存在拉黑关系，暂时无法互发私信"
    if recipient.message_policy == MESSAGE_POLICY_NONE:
        return False, "对方已关闭私信功能"

    is_staff = ugc.is_staff_user(sender)
    if _recipient_has_spoken(db, conv, recipient.id):
        # 对方曾在本会话发过言：双方已是可对话关系，不受陌生人条数与 replied 档限制。
        return True, ""

    # 对方尚未在本会话发过言：视为陌生人阶段。
    if recipient.message_policy == MESSAGE_POLICY_REPLIED and not is_staff:
        return False, "对方设置了「仅我回复过的人可发」，请先与对方互动或等待对方主动联系"
    if not is_staff:
        sent_count = db.scalar(
            select(func.count()).select_from(PrivateMessage).where(
                PrivateMessage.conversation_id == conv.id,
                PrivateMessage.sender_id == sender.id,
            )
        ) if conv is not None else 0
        if (sent_count or 0) >= 1:
            return False, "对方回复你之前，最多只能发送 1 条私信"
    return True, ""


def _count_sender_since(db: Session, sender_id: int, seconds: int) -> int:
    cutoff = datetime.now() - timedelta(seconds=seconds)
    return (
        db.scalar(
            select(func.count()).select_from(PrivateMessage).where(
                PrivateMessage.sender_id == sender_id,
                PrivateMessage.created_at >= cutoff,
            )
        )
        or 0
    )


def _locked_conversation(db: Session, conv_id: int) -> PrivateConversation | None:
    """按主键锁会话行（MySQL 走 SELECT ... FOR UPDATE，SQLite 方言自动忽略锁子句）。"""
    return db.scalar(
        select(PrivateConversation)
        .where(PrivateConversation.id == conv_id)
        .with_for_update()
    )


def _find_or_create_conversation(
    db: Session, sender_id: int, recipient_id: int, *, enforce_new_limit: bool = True
) -> PrivateConversation:
    conv = find_conversation(db, sender_id, recipient_id)
    if conv is not None:
        return conv

    if enforce_new_limit:
        day_ago = datetime.now() - timedelta(hours=24)
        started = (
            db.scalar(
                select(func.count()).select_from(PrivateConversation).where(
                    PrivateConversation.created_by == sender_id,
                    PrivateConversation.created_at >= day_ago,
                )
            )
            or 0
        )
        if started >= NEW_CONVERSATION_PER_DAY_LIMIT:
            raise ValueError(
                f"24 小时内最多发起 {NEW_CONVERSATION_PER_DAY_LIMIT} 个新会话，请稍后再试"
            )

    low, high = sorted((sender_id, recipient_id))
    try:
        with db.begin_nested():
            conv = PrivateConversation(
                user_low_id=low,
                user_high_id=high,
                created_by=sender_id,
                created_at=datetime.now(),
            )
            db.add(conv)
            db.flush()
        return conv
    except IntegrityError:
        conv = find_conversation(db, sender_id, recipient_id)
        if conv is not None:
            return conv
        raise


def _notify_private_message(db: Session, conv: PrivateConversation, sender: User, msg: PrivateMessage) -> None:
    recipient_id = peer_id_for(conv, sender.id)
    title = f"{sender.username} 给你发来私信"
    body = _excerpt(msg.body, MAX_NOTIFICATION_BODY)
    link = f"/messages/c/{conv.id}"
    now = datetime.now()
    existing = db.scalar(
        select(Notification)
        .where(
            Notification.user_id == recipient_id,
            Notification.kind == KIND_PRIVATE_MESSAGE,
            Notification.object_type == "conversation",
            Notification.object_id == conv.id,
            Notification.actor_id == sender.id,
            Notification.is_read.is_(False),
        )
        .order_by(Notification.id.desc())
        .limit(1)
    )
    if existing is not None:
        existing.title = title[:MAX_NOTIFICATION_TITLE]
        existing.body = body
        existing.link_url = link
        existing.created_at = now
        return
    add_notification(
        db,
        user_id=recipient_id,
        kind=KIND_PRIVATE_MESSAGE,
        actor_id=sender.id,
        title=title,
        body=body,
        link_url=link,
        object_type="conversation",
        object_id=conv.id,
    )


def send_private_message(
    db: Session,
    sender: User,
    recipient: User,
    *,
    body: str,
    client_request_id: str | None = None,
) -> tuple[PrivateConversation, PrivateMessage, bool]:
    """发送一条私信；返回 (会话, 消息行, 是否新建)。失败抛 ValueError。"""
    from app import ugc

    cleaned = (body or "").strip()
    if not cleaned:
        raise ValueError("私信内容不能为空")
    if len(cleaned) > MAX_PRIVATE_MESSAGE_BODY:
        raise ValueError(f"私信不能超过 {MAX_PRIVATE_MESSAGE_BODY} 字")
    req_id = (client_request_id or "").strip() or None
    if req_id and len(req_id) > 64:
        raise ValueError("client_request_id 过长")

    if req_id:
        existing = db.scalar(
            select(PrivateMessage).where(
                PrivateMessage.sender_id == sender.id,
                PrivateMessage.client_request_id == req_id,
            )
        )
        if existing is not None:
            conv = get_participant_conversation(db, existing.conversation_id, sender.id)
            return conv, existing, False

    # 先锁已有会话行再查权限/限流：同一发信人的并发请求在 MySQL 上串行进入校验，
    # 不会同时通过「陌生人只发 1 条」或频率窗口检查（SQLite 忽略 FOR UPDATE，行为保持一致）。
    conv = find_conversation(db, sender.id, recipient.id) if recipient is not None else None
    if conv is not None:
        conv = _locked_conversation(db, conv.id)
    ok, reason = check_message_permission(db, sender, recipient, conv)
    if not ok:
        raise ValueError(reason)

    if not ugc.is_staff_user(sender):
        if _count_sender_since(db, sender.id, 60) >= MESSAGE_PER_MINUTE_LIMIT:
            raise ValueError(f"发送太频繁了（每分钟最多 {MESSAGE_PER_MINUTE_LIMIT} 条），请稍后再试")
        if _count_sender_since(db, sender.id, 3600) >= MESSAGE_PER_HOUR_LIMIT:
            raise ValueError(f"发送太频繁了（每小时最多 {MESSAGE_PER_HOUR_LIMIT} 条），请稍后再试")

    if not ugc.is_staff_user(sender) and (
        _match_words(cleaned, ugc.load_block_words()) or _match_words(cleaned, ugc.load_review_words())
    ):
        raise ValueError("私信包含不适宜发送的词汇，请修改后再发送")

    had_conversation = conv is not None
    conv = _find_or_create_conversation(db, sender.id, recipient.id)
    locked = _locked_conversation(db, conv.id)
    if locked is not None:
        conv = locked
    if not had_conversation:
        # 若刚才并发另一请求已抢先建会话，本请求此时看到的是对方写入后的会话：复核首信限制。
        ok_after, reason_after = check_message_permission(db, sender, recipient, conv)
        if not ok_after:
            db.rollback()
            raise ValueError(reason_after)

    now = datetime.now()
    row = PrivateMessage(
        conversation_id=conv.id,
        sender_id=sender.id,
        body=cleaned,
        status=PM_STATUS_NORMAL,
        client_request_id=req_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
        # last_message_id 只前进不回退，防并发窗口下旧快照覆盖新消息预览与游标。
        conv.last_message_id = max(conv.last_message_id or 0, row.id)
        conv.last_message_at = now
        conv.last_sender_id = sender.id
        _set_read_cursor(conv, sender.id, row.id)
        _notify_private_message(db, conv, sender, row)
        db.commit()
    except IntegrityError:
        db.rollback()
        if req_id:
            existing = db.scalar(
                select(PrivateMessage).where(
                    PrivateMessage.sender_id == sender.id,
                    PrivateMessage.client_request_id == req_id,
                )
            )
            if existing is not None:
                found_conv = get_participant_conversation(db, existing.conversation_id, sender.id)
                return found_conv, existing, False
        raise
    db.refresh(row)
    return conv, row, True


def message_display_body(row: PrivateMessage) -> str:
    """前端/模板统一展示口径：隐藏、撤回、删除都不直接暴露原文。"""
    if row.status == PM_STATUS_NORMAL:
        return row.body
    if row.status == PM_STATUS_HIDDEN:
        return "[该私信已被管理员隐藏]"
    if row.moderation_note == WITHDRAW_NOTE:
        return "撤回了一条消息"
    return "[该私信已删除]"


def decorate_message(row: PrivateMessage, *, viewer_id: int, users_map: dict[int, User]) -> dict:
    sender = users_map.get(row.sender_id)
    is_mine = row.sender_id == viewer_id
    can_withdraw = (
        is_mine
        and row.status == PM_STATUS_NORMAL
        and row.created_at >= datetime.now() - timedelta(hours=WITHDRAW_WINDOW_HOURS)
    )
    return {
        "id": row.id,
        "sender_id": row.sender_id,
        "is_mine": is_mine,
        "username": sender.username if sender else f"用户#{row.sender_id}",
        "avatar_url": sender.avatar_url if sender else None,
        "body_display": message_display_body(row),
        "is_plain": row.status == PM_STATUS_NORMAL,
        "status": row.status,
        "is_withdrawn": row.status == PM_STATUS_DELETED and row.moderation_note == WITHDRAW_NOTE,
        "can_withdraw": can_withdraw,
        "can_report": (not is_mine and row.status == PM_STATUS_NORMAL),
        "created_at": row.created_at,
    }


def serialize_message(row: PrivateMessage, *, viewer_id: int, users_map: dict[int, User]) -> dict:
    item = decorate_message(row, viewer_id=viewer_id, users_map=users_map)
    return {
        "id": item["id"],
        "sender_id": item["sender_id"],
        "is_mine": item["is_mine"],
        "username": item["username"],
        "body_display": item["body_display"],
        "is_plain": item["is_plain"],
        "is_withdrawn": item["is_withdrawn"],
        "can_withdraw": item["can_withdraw"],
        "can_report": item["can_report"],
        "created_at": item["created_at"].strftime("%Y-%m-%d %H:%M"),
    }


def refresh_pm_notification_body(db: Session, conv_id: int) -> None:
    """把该会话未读的「新私信」通知摘要刷新为最后一条消息当前的展示口径（撤回/隐藏不留原文）。"""
    conv = db.get(PrivateConversation, conv_id)
    if conv is None or not conv.last_message_id:
        return
    last_msg = db.get(PrivateMessage, conv.last_message_id)
    preview = _excerpt(message_display_body(last_msg), MAX_NOTIFICATION_BODY) if last_msg else ""
    db.execute(
        update(Notification)
        .where(
            Notification.kind == KIND_PRIVATE_MESSAGE,
            Notification.object_type == "conversation",
            Notification.object_id == conv.id,
            Notification.is_read.is_(False),
        )
        .values(body=preview)
        .execution_options(synchronize_session=False)
    )


def withdraw_private_message(db: Session, message_id: int, user: User) -> int:
    """撤回本人 24 小时内的私信；返回所属会话 id。"""
    row = db.get(PrivateMessage, message_id)
    if row is None or row.sender_id != user.id:
        raise ValueError("只能撤回自己发送的私信")
    if row.status != PM_STATUS_NORMAL:
        raise ValueError("该消息已被处置或撤回")
    if row.created_at < datetime.now() - timedelta(hours=WITHDRAW_WINDOW_HOURS):
        raise ValueError(f"超过 {WITHDRAW_WINDOW_HOURS} 小时的消息不能撤回")
    row.status = PM_STATUS_DELETED
    row.moderation_note = WITHDRAW_NOTE
    row.updated_at = datetime.now()
    db.flush()
    refresh_pm_notification_body(db, row.conversation_id)
    db.commit()
    return row.conversation_id


def mark_conversation_read(db: Session, conv: PrivateConversation, viewer_id: int) -> None:
    last_id = conv.last_message_id or 0
    if _read_cursor(conv, viewer_id) < last_id:
        _set_read_cursor(conv, viewer_id, last_id)
    db.execute(
        update(Notification)
        .where(
            Notification.user_id == viewer_id,
            Notification.kind == KIND_PRIVATE_MESSAGE,
            Notification.object_type == "conversation",
            Notification.object_id == conv.id,
            Notification.is_read.is_(False),
        )
        .values(is_read=True)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def clear_conversation_for_me(db: Session, conv: PrivateConversation, viewer_id: int) -> None:
    """仅清空本人视角：推进已读与清空游标，不动对方历史。"""
    last_id = conv.last_message_id or 0
    _set_cleared_cursor(conv, viewer_id, last_id)
    if _read_cursor(conv, viewer_id) < last_id:
        _set_read_cursor(conv, viewer_id, last_id)
    db.commit()


def list_conversation_messages(
    db: Session,
    conv: PrivateConversation,
    viewer_id: int,
    *,
    page: int | None = None,
    page_size: int = 40,
    after_id: int = 0,
) -> tuple[int, int, int, list[dict]]:
    """拉取会话可见消息（升序）。page=None 默认最后一页（最新一屏）。"""
    cleared = _cleared_cursor(conv, viewer_id)
    floor = max(cleared, after_id)
    conditions = [
        PrivateMessage.conversation_id == conv.id,
        PrivateMessage.id > floor,
    ]
    total = (
        db.scalar(select(func.count()).select_from(PrivateMessage).where(*conditions)) or 0
    )
    total_pages = max(1, (total + page_size - 1) // page_size)
    if after_id:
        # 增量轮询不做分页截断（单次上限 200 条），页码恒为 1。
        rows = list(
            db.scalars(
                select(PrivateMessage)
                .where(*conditions)
                .order_by(PrivateMessage.id.asc())
                .limit(200)
            ).all()
        )
        page = 1
    else:
        page = max(1, min(page or total_pages, total_pages))
        rows = list(
            db.scalars(
                select(PrivateMessage)
                .where(*conditions)
                .order_by(PrivateMessage.id.asc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        )
    user_ids = list({r.sender_id for r in rows})
    users_map = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )
    items = [decorate_message(r, viewer_id=viewer_id, users_map=users_map) for r in rows]
    return total, page, total_pages, items


def list_conversations(
    db: Session, viewer_id: int, *, page: int = 1, page_size: int = 20
) -> tuple[int, int, int, list[dict]]:
    """会话收件箱：按最后一条消息倒序，已清空且无新消息的会话不显示。"""
    visible_cond = or_(
        and_(
            PrivateConversation.user_low_id == viewer_id,
            PrivateConversation.last_message_id > PrivateConversation.low_cleared_id,
        ),
        and_(
            PrivateConversation.user_high_id == viewer_id,
            PrivateConversation.last_message_id > PrivateConversation.high_cleared_id,
        ),
    )
    total = db.scalar(select(func.count()).select_from(PrivateConversation).where(visible_cond)) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    page_convs = list(
        db.scalars(
            select(PrivateConversation)
            .where(visible_cond)
            .order_by(PrivateConversation.last_message_id.desc(), PrivateConversation.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )

    peer_ids = [peer_id_for(c, viewer_id) for c in page_convs]
    users_map = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(peer_ids))).all()}
        if peer_ids
        else {}
    )
    last_ids = [c.last_message_id for c in page_convs if c.last_message_id]
    last_msgs = (
        {m.id: m for m in db.scalars(select(PrivateMessage).where(PrivateMessage.id.in_(last_ids))).all()}
        if last_ids
        else {}
    )

    items = []
    for conv in page_convs:
        pid = peer_id_for(conv, viewer_id)
        peer = users_map.get(pid)
        last_msg = last_msgs.get(conv.last_message_id) if conv.last_message_id else None
        preview = ""
        if last_msg is not None:
            text = message_display_body(last_msg)
            preview = f"我：{text}" if last_msg.sender_id == viewer_id and last_msg.status == PM_STATUS_NORMAL else text
            preview = _excerpt(preview, 90)
        i_blocked = is_blocked_by_me(db, viewer_id, pid)
        items.append(
            {
                "conversation": conv,
                "peer": peer,
                "peer_id": pid,
                "peer_username": peer.username if peer else f"用户#{pid}",
                "peer_avatar": peer.avatar_url if peer else None,
                "last_preview": preview,
                "last_at": conv.last_message_at or conv.created_at,
                "unread_count": _conv_unread_count(db, conv, viewer_id),
                "i_blocked": i_blocked,
            }
        )
    return total, page, total_pages, items


def sync_conversation_after(
    db: Session, conv: PrivateConversation, viewer_id: int, after_id: int
) -> dict:
    """轮询增量同步：返回 after_id 之后的新消息，并把游标推进到最新。"""
    _, _, _, items = list_conversation_messages(db, conv, viewer_id, after_id=after_id)
    max_seen = max([after_id, conv.last_message_id or 0] + [it["id"] for it in items])
    if _read_cursor(conv, viewer_id) < max_seen:
        _set_read_cursor(conv, viewer_id, max_seen)
    db.execute(
        update(Notification)
        .where(
            Notification.user_id == viewer_id,
            Notification.kind == KIND_PRIVATE_MESSAGE,
            Notification.object_type == "conversation",
            Notification.object_id == conv.id,
            Notification.is_read.is_(False),
        )
        .values(is_read=True)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    peer_id = peer_id_for(conv, viewer_id)
    user_ids = list({m["sender_id"] for m in items} | {viewer_id, peer_id})
    users_map = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )
    row_ids = [m["id"] for m in items]
    rows = (
        list(db.scalars(select(PrivateMessage).where(PrivateMessage.id.in_(row_ids))).all())
        if row_ids
        else []
    )
    serialized = sorted(
        (serialize_message(r, viewer_id=viewer_id, users_map=users_map) for r in rows),
        key=lambda r: r["id"],
    )
    viewer = users_map.get(viewer_id)
    peer = users_map.get(peer_id)
    can_send = bool(viewer and peer and check_message_permission(db, viewer, peer, conv)[0])
    # 同时回传最近 20 条消息的展示状态：对方撤回或被管理员隐藏时，已打开的聊天页 20s 内同步替换原文。
    recent_rows = list(
        db.scalars(
            select(PrivateMessage)
            .where(
                PrivateMessage.conversation_id == conv.id,
                PrivateMessage.id > _cleared_cursor(conv, viewer_id),
            )
            .order_by(PrivateMessage.id.desc())
            .limit(20)
        ).all()
    )
    recent = [
        {
            "id": r.id,
            "body_display": message_display_body(r),
            "is_plain": r.status == PM_STATUS_NORMAL,
        }
        for r in reversed(recent_rows)
    ]
    return {
        "messages": serialized,
        "recent": recent,
        "last_id": max([after_id] + [m["id"] for m in serialized]),
        "can_send": can_send,
        "unread": unread_summary(db, viewer_id),
    }


# ---------- 管理员系统通知 ----------


def send_system_notification(
    db: Session,
    admin: User,
    *,
    title: str,
    body: str,
    link_url: str = "",
    usernames: list[str] | None = None,
    all_users: bool = False,
) -> tuple[int, list[str], list[str]]:
    """发系统通知：返回 (成功送达人数, 未找到的用户名列表, 错误列表)。

    单发与群发都走同一条插入路径；all_users 分批 flush，避免一次攒几万 ORM 对象。
    """
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    clean_link = (link_url or "").strip()
    if not clean_title or len(clean_title) > MAX_NOTIFICATION_TITLE:
        return 0, [], [f"标题不能为空且不超过 {MAX_NOTIFICATION_TITLE} 字"]
    if not clean_body or len(clean_body) > MAX_NOTIFICATION_BODY:
        return 0, [], [f"正文不能为空且不超过 {MAX_NOTIFICATION_BODY} 字"]
    if len(clean_link) > 500:
        return 0, [], ["跳转链接不能超过 500 字"]
    if clean_link and (
        not clean_link.startswith("/") or clean_link.startswith("//")
    ):
        return 0, [], ["跳转链接必须是站内相对路径（如 /contents/1），留空则跳到消息中心"]
    if not clean_link:
        clean_link = "/messages?tab=notifications"

    now = datetime.now()
    count = 0
    missing: list[str] = []
    if all_users:
        # 走 Core 批量 INSERT 分批落库，不在 ORM identity map 里堆积全体用户的 Notification 对象。
        from sqlalchemy import insert as sa_insert

        last_uid = 0
        while True:
            batch_ids = list(
                db.scalars(
                    select(User.id)
                    .where(User.id > last_uid)
                    .order_by(User.id.asc())
                    .limit(500)
                ).all()
            )
            if not batch_ids:
                break
            db.execute(
                sa_insert(Notification),
                [
                    {
                        "user_id": uid,
                        "actor_id": admin.id,
                        "kind": KIND_SYSTEM,
                        "title": clean_title,
                        "body": _excerpt(clean_body, MAX_NOTIFICATION_BODY),
                        "link_url": clean_link,
                        "object_type": "system",
                        "object_id": 0,
                        "is_read": False,
                        "created_at": now,
                    }
                    for uid in batch_ids
                ],
            )
            last_uid = batch_ids[-1]
            count += len(batch_ids)
        db.commit()
        return count, [], []

    names = list(dict.fromkeys(name.strip() for name in (usernames or []) if name.strip()))
    if not names:
        return 0, [], ["请填写接收人用户名，或勾选发送给全体用户"]
    if len(names) > 100:
        return 0, [], ["单次指定用户最多 100 人；更多用户请勾选全体发送"]

    users = {
        u.username: u
        for u in db.scalars(select(User).where(User.username.in_(names))).all()
    }
    for name in names:
        user = users.get(name)
        if user is None:
            missing.append(name)
            continue
        db.add(
            Notification(
                user_id=user.id,
                actor_id=admin.id,
                kind=KIND_SYSTEM,
                title=clean_title,
                body=_excerpt(clean_body, MAX_NOTIFICATION_BODY),
                link_url=clean_link,
                object_type="system",
                object_id=0,
                is_read=False,
                created_at=now,
            )
        )
        count += 1
    db.commit()
    return count, missing, []


def list_recent_system_notifications(
    db: Session, *, limit: int = 50
) -> list[dict]:
    rows = list(
        db.scalars(
            select(Notification)
            .where(Notification.kind == KIND_SYSTEM)
            .order_by(Notification.id.desc())
            .limit(limit)
        ).all()
    )
    user_ids = list({r.user_id for r in rows} | {r.actor_id for r in rows if r.actor_id})
    users_map = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )
    return [
        {
            "notification": r,
            "recipient_username": (
                users_map[r.user_id].username if r.user_id in users_map else f"用户#{r.user_id}"
            ),
            "sender_username": (
                users_map[r.actor_id].username if r.actor_id in users_map else "系统"
            ),
        }
        for r in rows
    ]


__all__ = [
    "KIND_COMMENT_APPROVED",
    "KIND_COMMENT_DELETED",
    "KIND_COMMENT_HIDDEN",
    "KIND_COMMENT_REPLY",
    "KIND_MESSAGE_MODERATED",
    "KIND_MUTED",
    "KIND_PRIVATE_MESSAGE",
    "KIND_REVIEW_APPROVED",
    "KIND_REVIEW_DELETED",
    "KIND_REVIEW_HIDDEN",
    "KIND_SUBMISSION_APPROVED",
    "KIND_SUBMISSION_REJECTED",
    "KIND_SYSTEM",
    "KIND_VOTE",
    "MAX_NOTIFICATION_BODY",
    "MAX_NOTIFICATION_TITLE",
    "MAX_PRIVATE_MESSAGE_BODY",
    "MESSAGE_POLICIES",
    "MESSAGE_POLICY_EVERYONE",
    "MESSAGE_POLICY_HINTS",
    "MESSAGE_POLICY_LABELS",
    "MESSAGE_POLICY_NONE",
    "MESSAGE_POLICY_REPLIED",
    "NOTIFICATION_FILTERS",
    "PM_STATUS_DELETED",
    "PM_STATUS_HIDDEN",
    "PM_STATUS_LABELS",
    "PM_STATUS_NORMAL",
    "WITHDRAW_WINDOW_HOURS",
    "add_notification",
    "block_user",
    "check_message_permission",
    "clear_conversation_for_me",
    "count_unread_notifications",
    "count_unread_private_messages",
    "decorate_message",
    "find_conversation",
    "get_participant_conversation",
    "is_blocked_between",
    "is_blocked_by_me",
    "list_blocked_users",
    "list_conversation_messages",
    "list_conversations",
    "list_notifications",
    "list_recent_system_notifications",
    "mark_all_notifications_read",
    "mark_conversation_read",
    "message_display_body",
    "notify_comment_event",
    "notify_comment_moderation",
    "notify_message_moderation",
    "notify_review_moderation",
    "notify_submission_decided",
    "notify_user_muted",
    "notify_vote_event",
    "open_notification",
    "peer_id_for",
    "refresh_pm_notification_body",
    "send_private_message",
    "send_system_notification",
    "serialize_message",
    "sync_conversation_after",
    "unblock_user",
    "unread_summary",
    "withdraw_private_message",
]
