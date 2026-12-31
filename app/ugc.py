"""UGC 社区领域层：作品评价（短评/长评）、统一评论、点赞/有用、举报与分级审核。

放在独立模块而不继续塞进 crud.py：这里既有跨表业务规则（分数聚合、楼结构、审核状态机），
又有风控策略（敏感词、外链、新账号先审后发、时间窗限流、禁言），集中一处保证：
1. JSON API（app/comments.py）、页面表单（app/ugc_pages.py）与后台处置（app/ugc_admin_pages.py）
   走的是同一套校验与状态流转；
2. 站内评分只写 contents.ugc_score / ugc_score_count，绝不触碰 Bangumi 外部评分 rating。

表关系沿用项目「弱关联 + 显式索引」惯例：关系表不建跨表级联外键，删除与孤儿清理由本模块显式完成。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app import crud, messaging
from app.config import settings
from app.models import (
    Article,
    Content,
    ContentComment,
    ContentReview,
    Notification,
    PrivateConversation,
    PrivateMessage,
    UgcReport,
    UgcVote,
    User,
)

logger = logging.getLogger(__name__)

# ---------- 常量与枚举 ----------

REVIEW_KIND_SHORT = "short"
REVIEW_KIND_LONG = "long"
REVIEW_KINDS = (REVIEW_KIND_SHORT, REVIEW_KIND_LONG)
REVIEW_KIND_LABELS = {REVIEW_KIND_SHORT: "短评", REVIEW_KIND_LONG: "长评"}

REVIEW_STATUS_PUBLISHED = "published"
REVIEW_STATUS_PENDING = "pending"
REVIEW_STATUS_HIDDEN = "hidden"
REVIEW_MODERATION_LABELS = {
    REVIEW_STATUS_PUBLISHED: "已公开",
    REVIEW_STATUS_PENDING: "审核中",
    REVIEW_STATUS_HIDDEN: "已被隐藏",
}

COMMENT_TARGET_TYPES = ("content", "article", "review")
COMMENT_STATUS_PUBLISHED = "published"
COMMENT_STATUS_PENDING = "pending"
COMMENT_STATUS_HIDDEN = "hidden"
COMMENT_STATUS_DELETED = "deleted"
COMMENT_STATUSES = (
    COMMENT_STATUS_PUBLISHED,
    COMMENT_STATUS_PENDING,
    COMMENT_STATUS_HIDDEN,
    COMMENT_STATUS_DELETED,
)
COMMENT_STATUS_LABELS = {
    COMMENT_STATUS_PUBLISHED: "已公开",
    COMMENT_STATUS_PENDING: "审核中",
    COMMENT_STATUS_HIDDEN: "已隐藏",
    COMMENT_STATUS_DELETED: "已删除",
}
DELETED_BODY_PLACEHOLDER = "[已删除]"

MAX_SHORT_BODY = 1000
MIN_LONG_BODY = 20
MAX_LONG_BODY = 20000
MAX_REVIEW_TITLE = 120
MIN_SCORE = 1
MAX_SCORE = 10
MAX_COMMENT_BODY = 1000
MAX_NOTE_LENGTH = 500

# 数据库时间窗频率上限（跨进程有效）：与投稿防刷同一思路，不用单进程内存计数。
REVIEW_PER_HOUR_LIMIT = 10
COMMENT_PER_MINUTE_LIMIT = 5
COMMENT_PER_HOUR_LIMIT = 30
VOTE_PER_MINUTE_LIMIT = 30
REPORT_PER_HOUR_LIMIT = 10
DUPLICATE_WINDOW_HOURS = 24

PERMANENT_MUTE_UNTIL = datetime(9999, 12, 31)

REPORT_PRESET_REASONS = {
    "spam": "广告或垃圾引流",
    "abuse": "人身攻击或引战",
    "spoiler": "剧透未标注",
    "nsfw": "色情或低俗内容",
    "other": "其他违规内容",
}
REPORT_STATUS_LABELS = {
    "pending": "待处理",
    "resolved": "已处置",
    "dismissed": "已驳回",
}

PUBLIC_PROFILE_TABS = ("overview", "reviews", "collections")

_EXTERNAL_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_WORD_SPLIT_RE = re.compile(r"[,，;；\n]+")

# 复核词表文件缓存：{(绝对路径): (mtime, 词元组)}，mtime 变了自动重读，支持改词表不重启。
_words_file_cache: dict[str, tuple[float, tuple[str, ...]]] = {}


# ---------- 基础工具 ----------


def is_ugc_enabled() -> bool:
    """UGC 评价与评论总开关。"""
    return bool(settings.ugc_comments_enabled)


def is_staff_user(user: User | None) -> bool:
    return user is not None and crud.has_role(user.role, crud.ROLE_ADMIN)


def _is_muted(user: User, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    return user.muted_until is not None and user.muted_until > now


def mute_label(user: User) -> str:
    if user.muted_until is None:
        return ""
    if user.muted_until >= datetime(9999, 12, 30):
        return "已被永久禁言"
    return f"发言禁言至 {user.muted_until.strftime('%Y-%m-%d %H:%M')}"


def active_mute_label(user: User) -> str:
    """仅当禁言仍生效时返回提示文案，否则为空（供个人空间提醒条用）。"""
    return mute_label(user) if _is_muted(user) else ""


def _ensure_can_publish(user: User) -> None:
    if not is_ugc_enabled():
        raise ValueError("社区功能已临时关闭，请稍后再试")
    if _is_muted(user):
        label = mute_label(user)
        raise ValueError(f"{label}，暂时无法发布评价或评论")


def _split_words(raw: str) -> list[str]:
    return [part.strip() for part in _WORD_SPLIT_RE.split(raw or "") if part.strip()]


def _words_from_file() -> tuple[str, ...]:
    raw_path = (settings.ugc_sensitive_words_file or "").strip()
    if not raw_path:
        return ()
    path = Path(raw_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[1] / path
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ()
    cached = _words_file_cache.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        logger.warning("读取 UGC 敏感词文件失败：%s", path)
        return ()
    words = tuple(
        sorted({line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")})
    )
    _words_file_cache[key] = (mtime, words)
    return words


def load_review_words() -> tuple[str, ...]:
    """需人工复核的词表（.env 配置 + 文件合并去重）。"""
    merged = dict.fromkeys((*_split_words(settings.ugc_sensitive_words), *_words_from_file()))
    return tuple(merged.keys())


def load_block_words() -> tuple[str, ...]:
    return tuple(dict.fromkeys(_split_words(settings.ugc_block_words)))


def _match_words(text: str, words: tuple[str, ...]) -> list[str]:
    lower = text.lower()
    return [w for w in words if w.lower() in lower]


def evaluate_text_moderation(user: User, *texts: str, is_staff: bool = False) -> tuple[str, str]:
    """分级审核策略：返回 (初始状态, moderation_note)。

    - 硬拦截词表命中：直接抛 ValueError 拒发（不入库）；
    - 复核词表命中：按配置转 pending 人工复核或直接拒发；
    - 含外部链接、新注册用户（注册不足阈值小时）或邮箱未验证账号：先审后发（pending）；
    - 其余正常内容：先发后审（published）。管理员/站长自审直发。
    """
    if is_staff or is_staff_user(user):
        return REVIEW_STATUS_PUBLISHED, ""
    combined = "\n".join(t for t in texts if t)
    if _match_words(combined, load_block_words()):
        raise ValueError("内容包含不适宜发布的词汇，请修改后再提交")

    review_hits = _match_words(combined, load_review_words())
    if review_hits:
        if (settings.ugc_sensitive_word_action or "review").strip().lower() == "block":
            raise ValueError("内容包含不适宜发布的词汇，请修改后再提交")
        return REVIEW_STATUS_PENDING, "命中敏感词，已转入人工复核"

    if _EXTERNAL_URL_RE.search(combined):
        return REVIEW_STATUS_PENDING, "内容包含外部链接，需人工审核后公开"

    now = datetime.now()
    if user.created_at and now - user.created_at < timedelta(
        hours=max(0, int(settings.ugc_new_user_review_hours))
    ):
        return REVIEW_STATUS_PENDING, "新注册账号内容需先审核后公开"
    if user.email and not user.email_verified:
        return REVIEW_STATUS_PENDING, "邮箱未验证账号内容需先审核后公开"

    return REVIEW_STATUS_PUBLISHED, ""


def _parse_score(raw) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"评分必须是 {MIN_SCORE}–{MAX_SCORE} 的整数") from None
    if not MIN_SCORE <= value <= MAX_SCORE:
        raise ValueError(f"评分需在 {MIN_SCORE}–{MAX_SCORE} 分之间")
    return value


# ---------- 频率限制（数据库时间窗计数） ----------


def _count_user_rows_since(
    db: Session, model, ts_col, user_id: int, seconds: float, user_col=None
) -> int:
    col = user_col if user_col is not None else model.user_id
    cutoff = datetime.now() - timedelta(seconds=seconds)
    return (
        db.scalar(
            select(func.count())
            .select_from(model)
            .where(col == user_id, ts_col >= cutoff)
        )
        or 0
    )


def enforce_review_rate_limit(db: Session, user_id: int) -> None:
    count = _count_user_rows_since(
        db, ContentReview, ContentReview.created_at, user_id, 3600
    )
    if count >= REVIEW_PER_HOUR_LIMIT:
        raise ValueError(f"发表评价太频繁：每小时最多新发 {REVIEW_PER_HOUR_LIMIT} 篇")


def enforce_comment_rate_limit(db: Session, user_id: int) -> None:
    if _count_user_rows_since(
        db, ContentComment, ContentComment.created_at, user_id, 60
    ) >= COMMENT_PER_MINUTE_LIMIT:
        raise ValueError(f"评论太频繁：每分钟最多发 {COMMENT_PER_MINUTE_LIMIT} 条，请稍后再试")
    if _count_user_rows_since(
        db, ContentComment, ContentComment.created_at, user_id, 3600
    ) >= COMMENT_PER_HOUR_LIMIT:
        raise ValueError(f"评论太频繁：每小时最多发 {COMMENT_PER_HOUR_LIMIT} 条，请稍后再试")


def enforce_vote_rate_limit(db: Session, user_id: int) -> None:
    if _count_user_rows_since(
        db, UgcVote, UgcVote.created_at, user_id, 60
    ) >= VOTE_PER_MINUTE_LIMIT:
        raise ValueError("点赞操作太频繁，请稍后再试")


def enforce_report_rate_limit(db: Session, reporter_id: int) -> None:
    if _count_user_rows_since(
        db, UgcReport, UgcReport.created_at, reporter_id, 3600,
        user_col=UgcReport.reporter_id,
    ) >= REPORT_PER_HOUR_LIMIT:
        raise ValueError("举报提交太频繁，请稍后再试")


# ---------- 聚合维护 ----------


def recompute_content_ugc_score(db: Session, content_id: int) -> None:
    """重算作品的站内评分均值与打分人数（仅已发布且 score 非空的评价）。"""
    avg_val, total = db.execute(
        select(func.avg(ContentReview.score), func.count(ContentReview.id)).where(
            ContentReview.content_id == content_id,
            ContentReview.moderation_status == REVIEW_STATUS_PUBLISHED,
            ContentReview.score.is_not(None),
        )
    ).one()
    db.execute(
        update(Content)
        .where(Content.id == content_id)
        .values(
            ugc_score=round(float(avg_val), 2) if avg_val is not None else None,
            ugc_score_count=int(total or 0),
        )
        .execution_options(synchronize_session=False)
    )


def recompute_review_reply_count(db: Session, review_id: int) -> None:
    """重算某条评价下的已发布评论总数（含楼内回复）。"""
    count = (
        db.scalar(
            select(func.count())
            .select_from(ContentComment)
            .where(
                ContentComment.target_type == "review",
                ContentComment.target_id == review_id,
                ContentComment.status == COMMENT_STATUS_PUBLISHED,
            )
        )
        or 0
    )
    db.execute(
        update(ContentReview)
        .where(ContentReview.id == review_id)
        .values(reply_count=count)
        .execution_options(synchronize_session=False)
    )


def _recount_comment_like_count(db: Session, comment_id: int) -> int:
    count = (
        db.scalar(
            select(func.count())
            .select_from(UgcVote)
            .where(UgcVote.target_type == "comment", UgcVote.target_id == comment_id)
        )
        or 0
    )
    db.execute(
        update(ContentComment)
        .where(ContentComment.id == comment_id)
        .values(like_count=count)
        .execution_options(synchronize_session=False)
    )
    return count


# ---------- 评价（短评 / 长评） ----------


def _validate_review_fields(
    kind: str, title: str, body: str
) -> tuple[str, str | None, str]:
    if kind not in REVIEW_KINDS:
        raise ValueError("评价类型不合法")
    body = (body or "").strip()
    title = (title or "").strip()
    if kind == REVIEW_KIND_SHORT:
        if not 1 <= len(body) <= MAX_SHORT_BODY:
            raise ValueError(f"短评长度需在 1–{MAX_SHORT_BODY} 字之间")
        return kind, None, body
    if not 1 <= len(title) <= MAX_REVIEW_TITLE:
        raise ValueError(f"长评标题长度需在 1–{MAX_REVIEW_TITLE} 字之间")
    if not MIN_LONG_BODY <= len(body) <= MAX_LONG_BODY:
        raise ValueError(f"长评正文长度需在 {MIN_LONG_BODY}–{MAX_LONG_BODY} 字之间")
    return kind, title, body


def upsert_review(
    db: Session,
    user: User,
    content_id: int,
    *,
    kind: str,
    title: str = "",
    score=None,
    body: str,
) -> tuple[ContentReview, bool]:
    """发表或编辑本人对某作品的短评 / 长评；返回 (评价行, 是否新建)。

    - 每人每作品每种类型仅一篇，重复提交更新原行并重跑分级审核；
    - 曾被管理员隐藏（hidden）的评价，作者修改后一律转 pending 人工复核，
      防止「被隐藏后改几个字直接公开」绕过处置。
    """
    _ensure_can_publish(user)
    if db.get(Content, content_id) is None:
        raise ValueError("目标作品不存在")
    score_val = _parse_score(score)
    kind, clean_title, clean_body = _validate_review_fields(kind, title, body)

    existing = db.scalar(
        select(ContentReview).where(
            ContentReview.user_id == user.id,
            ContentReview.content_id == content_id,
            ContentReview.kind == kind,
        )
    )
    if existing is None:
        enforce_review_rate_limit(db, user.id)

    # 复制粘贴刷屏拦截：24 小时内同账号相同正文的评价（排除本篇自身）
    dup_stmt = select(ContentReview.id).where(
        ContentReview.user_id == user.id,
        ContentReview.body == clean_body,
        ContentReview.created_at >= datetime.now() - timedelta(hours=DUPLICATE_WINDOW_HOURS),
    )
    if existing is not None:
        dup_stmt = dup_stmt.where(ContentReview.id != existing.id)
    if db.scalar(dup_stmt.limit(1)) is not None:
        raise ValueError(f"{DUPLICATE_WINDOW_HOURS} 小时内不能重复发布完全相同的评价内容")

    new_status, mod_note = evaluate_text_moderation(user, clean_title, clean_body)
    if (
        existing is not None
        and existing.moderation_status == REVIEW_STATUS_HIDDEN
        and not is_staff_user(user)
    ):
        # 曾被管理员隐藏的内容不允许编辑后直接公开，必须回到人工复核队列
        new_status = REVIEW_STATUS_PENDING
        mod_note = mod_note or "曾被管理员隐藏的内容修改后需人工复核"

    now = datetime.now()
    watch_status = crud.get_content_status(db, user.id, content_id)
    is_new = existing is None
    if is_new:
        review = ContentReview(
            user_id=user.id,
            content_id=content_id,
            kind=kind,
            title=clean_title,
            score=score_val,
            status=watch_status,
            body=clean_body,
            moderation_status=new_status,
            moderation_note=mod_note or None,
            created_at=now,
            updated_at=now,
        )
        db.add(review)
    else:
        review = existing
        review.title = clean_title
        review.score = score_val
        review.body = clean_body
        review.status = watch_status
        review.moderation_status = new_status
        review.moderation_note = mod_note or None
        review.updated_at = now

    try:
        db.flush()
        recompute_content_ugc_score(db, content_id)
        db.commit()
    except IntegrityError:
        # 并发双击首次提交撞唯一约束：回滚后改走更新已有行
        db.rollback()
        if not is_new:
            raise
        review = db.scalar(
            select(ContentReview).where(
                ContentReview.user_id == user.id,
                ContentReview.content_id == content_id,
                ContentReview.kind == kind,
            )
        )
        if review is None:
            raise
        review.title = clean_title
        review.score = score_val
        review.body = clean_body
        review.status = watch_status
        review.moderation_status = new_status
        review.moderation_note = mod_note or None
        review.updated_at = datetime.now()
        recompute_content_ugc_score(db, content_id)
        db.commit()

    db.refresh(review)
    return review, is_new


def get_my_reviews_for_content(
    db: Session, user_id: int, content_id: int
) -> dict[str, ContentReview]:
    rows = db.scalars(
        select(ContentReview).where(
            ContentReview.user_id == user_id,
            ContentReview.content_id == content_id,
        )
    ).all()
    return {row.kind: row for row in rows}


REVIEW_SORT_VALUES = ("hot", "recent", "rating")


def _review_order_by(sort: str):
    if sort == "recent":
        return (ContentReview.created_at.desc(), ContentReview.id.desc())
    if sort == "rating":
        return (
            ContentReview.score.desc(),
            ContentReview.like_count.desc(),
            ContentReview.id.desc(),
        )
    return (ContentReview.like_count.desc(), ContentReview.id.desc())


def list_reviews_for_content(
    db: Session,
    content_id: int,
    *,
    kind: str = REVIEW_KIND_SHORT,
    sort: str = "hot",
    viewer_id: int | None = None,
    page: int = 1,
    page_size: int = 10,
    q: str | None = None,
) -> tuple[int, int, list[dict]]:
    """作品下的公开评价列表：返回 (总数, 实际页码, [{review, user, liked}])。

    q 非空时按标题/正文模糊搜索；sort 取值见 REVIEW_SORT_VALUES。
    """
    kind = kind if kind in REVIEW_KINDS else REVIEW_KIND_SHORT
    base = select(ContentReview).where(
        ContentReview.content_id == content_id,
        ContentReview.kind == kind,
        ContentReview.moderation_status == REVIEW_STATUS_PUBLISHED,
    )
    if q and q.strip():
        pattern = crud._like_pattern(q.strip())
        base = base.where(
            or_(
                ContentReview.title.ilike(pattern, escape="\\"),
                ContentReview.body.ilike(pattern, escape="\\"),
            )
        )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))

    rows = list(
        db.scalars(
            base.order_by(*_review_order_by(sort))
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    users_map = _users_by_id(db, [r.user_id for r in rows])
    liked_ids = liked_target_ids(db, viewer_id, "review", [r.id for r in rows])
    items = [
        {"review": r, "user": users_map.get(r.user_id), "liked": r.id in liked_ids}
        for r in rows
    ]
    return total, page, items


def get_review_detail(
    db: Session, review_id: int, *, viewer_id: int | None = None, is_admin: bool = False
) -> dict | None:
    row = db.get(ContentReview, review_id)
    if row is None:
        return None
    if (
        row.moderation_status != REVIEW_STATUS_PUBLISHED
        and viewer_id != row.user_id
        and not is_admin
    ):
        return None
    content = db.get(Content, row.content_id)
    author = db.get(User, row.user_id)
    liked_ids = liked_target_ids(db, viewer_id, "review", [row.id])
    return {
        "review": row,
        "content": content,
        "user": author,
        "liked": row.id in liked_ids,
    }


def count_user_reviews(db: Session, user_id: int) -> int:
    """某用户全部评价数（含待审/隐藏，个人空间 Tab 徽标；内连接作品与列表口径一致）。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ContentReview)
            .join(Content, Content.id == ContentReview.content_id)
            .where(ContentReview.user_id == user_id)
        )
        or 0
    )


def count_user_reviews_by_status(db: Session, user_id: int) -> dict[str, int]:
    """某用户各审核状态评价数（含待审/隐藏），供个人空间提醒条显示「待审核 / 已隐藏」数量。"""
    rows = db.execute(
        select(ContentReview.moderation_status, func.count())
        .select_from(ContentReview)
        .join(Content, Content.id == ContentReview.content_id)
        .where(ContentReview.user_id == user_id)
        .group_by(ContentReview.moderation_status)
    ).all()
    counts = {status: 0 for status in (REVIEW_STATUS_PUBLISHED, REVIEW_STATUS_PENDING, REVIEW_STATUS_HIDDEN)}
    for status, count in rows:
        counts[status] = count
    return counts


USER_REVIEW_SORT_VALUES = ("recent", "rating", "hot")


def list_user_reviews(
    db: Session,
    user_id: int,
    *,
    public_only: bool = False,
    page: int = 1,
    page_size: int = 10,
    q: str | None = None,
    kind: str | None = None,
    moderation_status: str | None = None,
    sort: str = "recent",
) -> tuple[int, int, list[dict]]:
    """某用户的评价分页（内连接作品）：个人空间与公开主页共用，public_only 只取已公开。

    支持标题/正文/作品标题搜索 q、kind（短评/长评）、moderation_status 与排序；
    public_only 时强制限制为 published，忽略 moderation_status 参数。
    """
    stmt = (
        select(ContentReview, Content)
        .join(Content, Content.id == ContentReview.content_id)
        .where(ContentReview.user_id == user_id)
    )
    if public_only:
        stmt = stmt.where(ContentReview.moderation_status == REVIEW_STATUS_PUBLISHED)
    elif moderation_status in (REVIEW_STATUS_PUBLISHED, REVIEW_STATUS_PENDING, REVIEW_STATUS_HIDDEN):
        stmt = stmt.where(ContentReview.moderation_status == moderation_status)
    if kind in REVIEW_KINDS:
        stmt = stmt.where(ContentReview.kind == kind)
    if q and q.strip():
        pattern = crud._like_pattern(q.strip())
        stmt = stmt.where(
            or_(
                ContentReview.title.ilike(pattern, escape="\\"),
                ContentReview.body.ilike(pattern, escape="\\"),
                Content.title.ilike(pattern, escape="\\"),
            )
        )
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.scalar(count_stmt) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    if sort == "rating":
        order = (ContentReview.score.desc(), ContentReview.id.desc())
    elif sort == "hot":
        order = (ContentReview.like_count.desc(), ContentReview.id.desc())
    else:
        order = (ContentReview.created_at.desc(), ContentReview.id.desc())
    rows = db.execute(
        stmt.order_by(*order)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return total, page, [
        {"review": r, "content": c} for r, c in rows
    ]


def _delete_review_rows(db: Session, review: ContentReview) -> None:
    """删除评价及其名下评论、相关点赞，并把未结举报一并结清（不 commit）。"""
    rid, cid = review.id, review.content_id
    comment_ids = list(
        db.scalars(
            select(ContentComment.id).where(
                ContentComment.target_type == "review",
                ContentComment.target_id == rid,
            )
        ).all()
    )
    if comment_ids:
        db.execute(
            UgcVote.__table__.delete().where(
                UgcVote.target_type == "comment", UgcVote.target_id.in_(comment_ids)
            )
        )
        db.execute(
            ContentComment.__table__.delete().where(ContentComment.id.in_(comment_ids))
        )
        db.execute(
            Notification.__table__.delete().where(
                Notification.object_type == "comment",
                Notification.object_id.in_(comment_ids),
            )
        )
    db.execute(
        UgcVote.__table__.delete().where(
            UgcVote.target_type == "review", UgcVote.target_id == rid
        )
    )
    db.execute(
        Notification.__table__.delete().where(
            Notification.object_type == "review",
            Notification.object_id == rid,
        )
    )
    # 举报单保留留档但结清待处理项，避免删内容后举报队列悬空
    report_pairs: list[tuple[str, list[int]]] = [("review", [rid])]
    if comment_ids:
        report_pairs.append(("comment", comment_ids))
    for target_type, target_ids in report_pairs:
        db.execute(
            update(UgcReport)
            .where(
                UgcReport.target_type == target_type,
                UgcReport.target_id.in_(target_ids),
                UgcReport.status == "pending",
            )
            .values(
                status="resolved",
                handled_at=datetime.now(),
                handle_note="目标内容已被删除",
            )
            .execution_options(synchronize_session=False)
        )
    db.delete(review)
    recompute_content_ugc_score(db, cid)


def delete_review_record(db: Session, review_id: int, actor_user: User) -> int:
    """删除评价（本人或管理员）：物理删除并清理关联数据，返回所属作品 id。"""
    review = db.get(ContentReview, review_id)
    if review is None:
        raise ValueError("评价不存在或已被删除")
    if review.user_id != actor_user.id and not is_staff_user(actor_user):
        raise ValueError("只能删除自己的评价")
    cid = review.content_id
    _delete_review_rows(db, review)
    db.commit()
    return cid


def cleanup_orphan_reviews(db: Session, user_id: int) -> int:
    """清理某用户在已删除作品上的孤儿评价（个人空间访问时惰性回收），返回清理数。

    先只读 EXISTS 探测，无孤儿时不开启写事务，避免每次打开 /me 都产生多余写入。
    """
    has_orphan = (
        db.scalar(
            select(ContentReview.id)
            .where(
                ContentReview.user_id == user_id,
                ContentReview.content_id.not_in(select(Content.id)),
            )
            .limit(1)
        )
        is not None
    )
    if not has_orphan:
        return 0
    rows = list(
        db.scalars(
            select(ContentReview).where(
                ContentReview.user_id == user_id,
                ContentReview.content_id.not_in(select(Content.id)),
            )
        ).all()
    )
    for row in rows:
        _delete_review_rows(db, row)
    if rows:
        db.commit()
    return len(rows)


# ---------- 评论（作品 / 资讯 / 评价共用两层结构） ----------


def _ensure_comment_target_available(db: Session, target_type: str, target_id: int) -> None:
    if target_type == "content":
        if db.get(Content, target_id) is None:
            raise ValueError("目标作品不存在或已删除")
    elif target_type == "article":
        if db.get(Article, target_id) is None:
            raise ValueError("目标资讯不存在或已删除")
    elif target_type == "review":
        review = db.get(ContentReview, target_id)
        if review is None or review.moderation_status != REVIEW_STATUS_PUBLISHED:
            raise ValueError("目标评价不存在或当前不可评论")
    else:
        raise ValueError("不支持的评论对象类型")


def create_comment_record(
    db: Session,
    user: User,
    *,
    target_type: str,
    target_id: int,
    body: str,
    parent_id: int | None = None,
    reply_to_user_id: int | None = None,
    client_request_id: str | None = None,
    force_pending: bool = False,
) -> tuple[ContentComment, bool]:
    """发表评论或楼内回复；返回 (评论行, 是否新建)。

    保留远端评论 MVP 约束：最多两层、禁止跨目标回复、client_request_id 幂等重放。
    """
    _ensure_can_publish(user)
    if target_type not in COMMENT_TARGET_TYPES:
        raise ValueError("不支持的评论对象类型")
    cleaned = (body or "").strip()
    if not cleaned:
        raise ValueError("评论内容不能为空")
    if len(cleaned) > MAX_COMMENT_BODY:
        raise ValueError(f"评论不能超过 {MAX_COMMENT_BODY} 字")

    req_id = (client_request_id or "").strip() or None
    if req_id and len(req_id) > 64:
        raise ValueError("client_request_id 过长")
    if req_id:
        existing = db.scalar(
            select(ContentComment).where(
                ContentComment.user_id == user.id,
                ContentComment.client_request_id == req_id,
            )
        )
        if existing is not None:
            return existing, False

    clean_reply_to: int | None = None
    if parent_id is not None:
        parent = db.get(ContentComment, parent_id)
        if parent is None or parent.status != COMMENT_STATUS_PUBLISHED:
            raise ValueError("要回复的评论不存在或已不可回复")
        if parent.target_type != target_type or parent.target_id != target_id:
            raise ValueError("不能跨目标回复评论")
        if parent.parent_id is not None:
            raise ValueError("最多支持两层楼中楼，请回复到主楼")
        # reply_to_user_id 可来自表单隐藏字段：必须确为主楼作者或楼内回复作者，
        # 否则置空回落到主楼作者，防止伪造该字段向任意用户刷「回复了你」通知。
        clean_reply_to = reply_to_user_id
        if clean_reply_to is not None and clean_reply_to != parent.user_id:
            in_floor = db.scalar(
                select(ContentComment.id)
                .where(
                    ContentComment.parent_id == parent.id,
                    ContentComment.user_id == clean_reply_to,
                    ContentComment.status != COMMENT_STATUS_DELETED,
                )
                .limit(1)
            )
            if in_floor is None:
                clean_reply_to = None

    # 目标存在性在限流前校验，避免给不存在对象刷无效行
    _ensure_comment_target_available(db, target_type, target_id)
    enforce_comment_rate_limit(db, user.id)

    new_status, mod_note = evaluate_text_moderation(user, cleaned)
    if force_pending and not is_staff_user(user):
        new_status = COMMENT_STATUS_PENDING
        mod_note = "评论已提交，审核通过后公开"
    now = datetime.now()
    row = ContentComment(
        target_type=target_type,
        target_id=target_id,
        user_id=user.id,
        parent_id=parent_id,
        reply_to_user_id=clean_reply_to if parent_id is not None else None,
        body=cleaned,
        status=new_status,
        moderation_note=mod_note or None,
        client_request_id=req_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
        if target_type == "review" and new_status == COMMENT_STATUS_PUBLISHED:
            recompute_review_reply_count(db, target_id)
        if new_status == COMMENT_STATUS_PUBLISHED:
            messaging.notify_comment_event(db, row, user)
        db.commit()
    except IntegrityError:
        db.rollback()
        if req_id:
            existing = db.scalar(
                select(ContentComment).where(
                    ContentComment.user_id == user.id,
                    ContentComment.client_request_id == req_id,
                )
            )
            if existing is not None:
                return existing, False
        raise
    db.refresh(row)
    return row, True


def _visible_root_condition(viewer_id: int | None, is_admin: bool, root_model):
    """主楼可见性：已发布可见；本人额外看到自己的待审主楼；管理员看全部非删状态；
    已删除主楼仅在仍有未删回复时保留 [已删除] 占位。"""
    child = aliased(ContentComment)
    has_live_reply = (
        select(child.id)
        .where(child.parent_id == root_model.id, child.status != COMMENT_STATUS_DELETED)
        .correlate(root_model)
        .exists()
    )
    visible_non_deleted = (
        ContentComment.status == COMMENT_STATUS_PUBLISHED
    )
    if viewer_id is not None:
        visible_non_deleted = or_(
            visible_non_deleted,
            and_(
                root_model.status == COMMENT_STATUS_PENDING,
                root_model.user_id == viewer_id,
            ),
        )
    if is_admin:
        visible_non_deleted = or_(
            visible_non_deleted,
            root_model.status.in_((COMMENT_STATUS_PENDING, COMMENT_STATUS_HIDDEN)),
        )
    return or_(
        visible_non_deleted,
        and_(root_model.status == COMMENT_STATUS_DELETED, has_live_reply),
    )


def _comment_status_visible_cond(viewer_id: int | None, is_admin: bool):
    if is_admin:
        return ContentComment.status != COMMENT_STATUS_DELETED
    cond = ContentComment.status == COMMENT_STATUS_PUBLISHED
    if viewer_id is not None:
        cond = or_(
            cond,
            (ContentComment.status == COMMENT_STATUS_PENDING)
            & (ContentComment.user_id == viewer_id),
        )
    return cond


def _comment_card(
    row: ContentComment,
    users_map: dict[int, User],
    liked_ids: set[int],
    replies: list[dict] | None = None,
) -> dict:
    is_deleted = row.status == COMMENT_STATUS_DELETED
    author = users_map.get(row.user_id)
    reply_to_user = (
        users_map.get(row.reply_to_user_id) if row.reply_to_user_id is not None else None
    )
    return {
        "comment": row,
        "user": author,
        "user_profile_public": bool(author.profile_public) if author is not None else False,
        "body_display": DELETED_BODY_PLACEHOLDER if is_deleted else row.body,
        "reply_to_name": reply_to_user.username if reply_to_user is not None else "",
        "liked": row.id in liked_ids,
        "replies": replies if replies is not None else [],
    }


def list_comment_tree(
    db: Session,
    target_type: str,
    target_id: int,
    *,
    viewer_id: int | None = None,
    is_admin: bool = False,
    page: int = 1,
    page_size: int = 20,
    replies_per_root: int = 100,
) -> tuple[int, int, list[dict]]:
    """分页读取主楼 + 每楼下回复（批量 IN 预取作者与点赞状态，无 N+1）。"""
    if target_type not in COMMENT_TARGET_TYPES:
        return 0, 1, []

    base = select(ContentComment).where(
        ContentComment.target_type == target_type,
        ContentComment.target_id == target_id,
        ContentComment.parent_id.is_(None),
        _visible_root_condition(viewer_id, is_admin, ContentComment),
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    roots = list(
        db.scalars(
            base.order_by(ContentComment.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )

    replies_raw: list[ContentComment] = []
    if roots:
        root_ids = [r.id for r in roots]
        replies_raw = list(
            db.scalars(
                select(ContentComment)
                .where(
                    ContentComment.parent_id.in_(root_ids),
                    or_(
                        _comment_status_visible_cond(viewer_id, is_admin),
                        ContentComment.status == COMMENT_STATUS_DELETED,
                    ),
                )
                .order_by(ContentComment.id.asc())
            ).all()
        )
        # 每楼最多展示前 replies_per_root 条回复，避免单楼万条回复撑爆页面
        grouped: dict[int, list[ContentComment]] = {}
        for rep in replies_raw:
            if rep.parent_id is not None:
                grouped.setdefault(rep.parent_id, []).append(rep)
        replies_raw = []
        for rid in root_ids:
            bucket = grouped.get(rid, [])[:replies_per_root]
            replies_raw.extend(bucket)

    all_users = [r.user_id for r in roots] + [r.user_id for r in replies_raw]
    all_users += [
        r.reply_to_user_id for r in replies_raw if r.reply_to_user_id is not None
    ]
    users_map = _users_by_id(db, all_users)
    ids_for_votes = [r.id for r in roots] + [r.id for r in replies_raw]
    liked_ids = liked_target_ids(db, viewer_id, "comment", ids_for_votes)

    reply_groups: dict[int, list[dict]] = {}
    for rep in replies_raw:
        reply_groups.setdefault(rep.parent_id, []).append(
            _comment_card(rep, users_map, liked_ids)
        )
    items = [
        _comment_card(root, users_map, liked_ids, reply_groups.get(root.id, []))
        for root in roots
    ]
    return total, page, items


def count_public_comments(db: Session, target_type: str, target_id: int) -> int:
    """公开可见的非删除评论总数（含回复），用于详情页入口角标。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ContentComment)
            .where(
                ContentComment.target_type == target_type,
                ContentComment.target_id == target_id,
                ContentComment.status == COMMENT_STATUS_PUBLISHED,
            )
        )
        or 0
    )


def soft_delete_comment_record(db: Session, comment_id: int, actor_user: User) -> ContentComment:
    """软删除评论（本人或管理员）；已删除时幂等返回。"""
    row = db.get(ContentComment, comment_id)
    if row is None:
        raise ValueError("评论不存在")
    if row.user_id != actor_user.id and not is_staff_user(actor_user):
        raise ValueError("只能删除自己的评论")
    if row.status != COMMENT_STATUS_DELETED:
        row.status = COMMENT_STATUS_DELETED
        row.updated_at = datetime.now()
        if row.target_type == "review":
            recompute_review_reply_count(db, row.target_id)
        db.execute(
            Notification.__table__.delete().where(
                Notification.object_type == "comment",
                Notification.object_id == row.id,
            )
        )
        db.commit()
    return row


# ---------- 点赞 / 有用 ----------


def liked_target_ids(
    db: Session, user_id: int | None, target_type: str, target_ids: list[int]
) -> set[int]:
    if not user_id or not target_ids:
        return set()
    return set(
        db.scalars(
            select(UgcVote.target_id).where(
                UgcVote.user_id == user_id,
                UgcVote.target_type == target_type,
                UgcVote.target_id.in_(target_ids),
            )
        ).all()
    )


def toggle_vote_record(
    db: Session, user: User, *, target_type: str, target_id: int
) -> tuple[bool, int]:
    """切换点赞状态，返回 (是否已赞, 当前总赞数)。禁止给自己内容刷赞。"""
    if not is_ugc_enabled():
        raise ValueError("社区功能已临时关闭")
    if target_type == "review":
        target = db.get(ContentReview, target_id)
        is_public = target is not None and target.moderation_status == REVIEW_STATUS_PUBLISHED
    elif target_type == "comment":
        target = db.get(ContentComment, target_id)
        is_public = target is not None and target.status == COMMENT_STATUS_PUBLISHED
    else:
        raise ValueError("不支持的点赞对象")

    if target is None or not is_public:
        raise ValueError("目标内容不存在或未公开，无法点赞")
    if target.user_id == user.id:
        raise ValueError("不能给自己的评价或评论点赞")
    enforce_vote_rate_limit(db, user.id)

    existing = db.scalar(
        select(UgcVote).where(
            UgcVote.user_id == user.id,
            UgcVote.target_type == target_type,
            UgcVote.target_id == target_id,
        )
    )
    liked = existing is None
    if existing is not None:
        db.delete(existing)
    else:
        db.add(
            UgcVote(
                user_id=user.id, target_type=target_type, target_id=target_id,
                created_at=datetime.now(),
            )
        )

    try:
        db.flush()
        if target_type == "review":
            count = (
                db.scalar(
                    select(func.count())
                    .select_from(UgcVote)
                    .where(UgcVote.target_type == "review", UgcVote.target_id == target_id)
                )
                or 0
            )
            db.execute(
                update(ContentReview)
                .where(ContentReview.id == target_id)
                .values(like_count=count)
                .execution_options(synchronize_session=False)
            )
        else:
            count = _recount_comment_like_count(db, target_id)
        messaging.notify_vote_event(db, user, target_type=target_type, target=target, liked=liked)
        db.commit()
    except IntegrityError:
        db.rollback()
        # 并发同时点赞撞唯一键：按当前真实投票状态对齐一次
        now_exists = db.scalar(
            select(UgcVote.id).where(
                UgcVote.user_id == user.id,
                UgcVote.target_type == target_type,
                UgcVote.target_id == target_id,
            )
        ) is not None
        return now_exists, _read_like_count(db, target_type, target_id)

    return liked, _read_like_count(db, target_type, target_id)


def _read_like_count(db: Session, target_type: str, target_id: int) -> int:
    model = ContentReview if target_type == "review" else ContentComment
    return int(db.scalar(select(model.like_count).where(model.id == target_id)) or 0)


# ---------- 举报与后台处置 ----------


def normalize_report_reason(raw: str) -> str:
    reason = (raw or "").strip()
    if reason in REPORT_PRESET_REASONS:
        return REPORT_PRESET_REASONS[reason]
    if not reason:
        raise ValueError("请选择或填写举报理由")
    if len(reason) > MAX_NOTE_LENGTH:
        raise ValueError(f"举报说明不能超过 {MAX_NOTE_LENGTH} 字")
    return reason


def _get_reportable_target(
    db: Session, target_type: str, target_id: int, *, viewer_id: int | None = None
):
    if target_type == "review":
        row = db.get(ContentReview, target_id)
        ok = row is not None and row.moderation_status == REVIEW_STATUS_PUBLISHED
        error = "只能举报公开可见的内容"
    elif target_type == "comment":
        row = db.get(ContentComment, target_id)
        ok = row is not None and row.status == COMMENT_STATUS_PUBLISHED
        error = "只能举报公开可见的内容"
    elif target_type == "private_message":
        row = db.get(PrivateMessage, target_id)
        ok = row is not None and row.status == messaging.PM_STATUS_NORMAL
        if row is not None and ok and viewer_id:
            conv = db.get(PrivateConversation, row.conversation_id)
            ok = conv is not None and viewer_id in (conv.user_low_id, conv.user_high_id)
        else:
            ok = False
        error = "只能举报自己会话中收到的正常私信"
    else:
        raise ValueError("不支持的举报对象类型")
    if row is None or not ok:
        raise ValueError(error)
    return row


def create_report_record(
    db: Session, reporter: User, *, target_type: str, target_id: int, reason: str
) -> UgcReport:
    clean_reason = normalize_report_reason(reason)
    target = _get_reportable_target(db, target_type, target_id, viewer_id=reporter.id)
    target_owner_id = target.sender_id if target_type == "private_message" else target.user_id
    if target_owner_id == reporter.id:
        raise ValueError("不能举报自己的内容")
    exists = db.scalar(
        select(UgcReport.id).where(
            UgcReport.reporter_id == reporter.id,
            UgcReport.target_type == target_type,
            UgcReport.target_id == target_id,
        )
    )
    if exists is not None:
        raise ValueError("你已经举报过该内容，请等待管理员处理")
    enforce_report_rate_limit(db, reporter.id)

    report = UgcReport(
        reporter_id=reporter.id,
        target_type=target_type,
        target_id=target_id,
        reason=clean_reason,
        status="pending",
        created_at=datetime.now(),
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return report


def apply_mute_to_user(db: Session, user_id: int, mute_days: int) -> None:
    """对某用户设置禁言（mute_days = -1 永久，>0 天数，<=0 不操作）；同时落禁言通知（由调用方 commit）。"""
    user = db.get(User, user_id)
    if user is None or mute_days == 0:
        return
    now = datetime.now()
    changed = False
    if mute_days < 0:
        if user.muted_until != PERMANENT_MUTE_UNTIL:
            user.muted_until = PERMANENT_MUTE_UNTIL
            changed = True
    else:
        until = now + timedelta(days=mute_days)
        if user.muted_until is None or user.muted_until < until:
            user.muted_until = until
            changed = True
    if changed:
        messaging.notify_user_muted(db, user)


def _resolve_pending_reports(
    db: Session, target_type: str, target_id: int, admin_id: int, note: str
) -> None:
    db.execute(
        update(UgcReport)
        .where(
            UgcReport.target_type == target_type,
            UgcReport.target_id == target_id,
            UgcReport.status == "pending",
        )
        .values(
            status="resolved",
            handled_by=admin_id,
            handled_at=datetime.now(),
            handle_note=(note or "目标内容已处置")[:MAX_NOTE_LENGTH],
        )
        .execution_options(synchronize_session=False)
    )


def moderate_review_record(
    db: Session,
    review_id: int,
    *,
    action: str,
    admin_user: User,
    note: str = "",
    mute_days: int = 0,
) -> None:
    """管理员处置单条评价：action = approve / hide / delete。"""
    review = db.get(ContentReview, review_id)
    if review is None:
        raise ValueError("评价不存在或已被删除")
    note = (note or "").strip()[:MAX_NOTE_LENGTH]
    author_id = review.user_id
    previous_status = review.moderation_status
    if action == "approve":
        review.moderation_status = REVIEW_STATUS_PUBLISHED
        review.moderation_note = None
        review.updated_at = datetime.now()
        recompute_content_ugc_score(db, review.content_id)
        _resolve_pending_reports(db, "review", review.id, admin_user.id, note or "审核通过已公开")
        if previous_status != REVIEW_STATUS_PUBLISHED:
            messaging.notify_review_moderation(db, review, action="approve", note=note)
    elif action == "hide":
        review.moderation_status = REVIEW_STATUS_HIDDEN
        review.moderation_note = note or "内容违反社区规范，已被管理员隐藏"
        review.updated_at = datetime.now()
        recompute_content_ugc_score(db, review.content_id)
        _resolve_pending_reports(db, "review", review.id, admin_user.id, note or "内容已隐藏")
        db.execute(
            Notification.__table__.delete().where(
                Notification.object_type == "review",
                Notification.object_id == review.id,
            )
        )
        if previous_status != REVIEW_STATUS_HIDDEN:
            messaging.notify_review_moderation(db, review, action="hide", note=note)
    elif action == "delete":
        if previous_status != "deleted":
            messaging.notify_review_moderation(db, review, action="delete", note=note)
        _delete_review_rows(db, review)
    else:
        raise ValueError("不支持的评价处置动作")

    if mute_days:
        apply_mute_to_user(db, author_id, mute_days)
    db.commit()


def moderate_comment_record(
    db: Session,
    comment_id: int,
    *,
    action: str,
    admin_user: User,
    note: str = "",
    mute_days: int = 0,
) -> None:
    """管理员处置评论：action = approve / hide / delete（软删除）。"""
    row = db.get(ContentComment, comment_id)
    if row is None:
        raise ValueError("评论不存在")
    note = (note or "").strip()[:MAX_NOTE_LENGTH]
    author_id = row.user_id
    previous_status = row.status
    if action == "approve":
        if row.status == COMMENT_STATUS_DELETED:
            raise ValueError("已删除的评论不能直接放行，请恢复为已公开")
        row.status = COMMENT_STATUS_PUBLISHED
        row.moderation_note = None
        row.updated_at = datetime.now()
        _resolve_pending_reports(db, "comment", row.id, admin_user.id, note or "评论已放行")
        if previous_status != COMMENT_STATUS_PUBLISHED:
            messaging.notify_comment_moderation(db, row, action="approve", note=note)
            author = db.get(User, row.user_id)
            if author is not None:
                messaging.notify_comment_event(db, row, author)
    elif action == "hide":
        row.status = COMMENT_STATUS_HIDDEN
        row.moderation_note = note or "评论违反社区规范，已被隐藏"
        row.updated_at = datetime.now()
        _resolve_pending_reports(db, "comment", row.id, admin_user.id, note or "评论已隐藏")
        db.execute(
            Notification.__table__.delete().where(
                Notification.object_type == "comment",
                Notification.object_id == row.id,
            )
        )
        if previous_status != COMMENT_STATUS_HIDDEN:
            messaging.notify_comment_moderation(db, row, action="hide", note=note)
    elif action == "delete":
        row.status = COMMENT_STATUS_DELETED
        row.moderation_note = note or "评论已被管理员删除"
        row.updated_at = datetime.now()
        _resolve_pending_reports(db, "comment", row.id, admin_user.id, note or "评论已删除")
        db.execute(
            Notification.__table__.delete().where(
                Notification.object_type == "comment",
                Notification.object_id == row.id,
            )
        )
        if previous_status != COMMENT_STATUS_DELETED:
            messaging.notify_comment_moderation(db, row, action="delete", note=note)
    elif action == "pending":
        row.status = COMMENT_STATUS_PENDING
        row.moderation_note = note or "转人工复核"
        row.updated_at = datetime.now()
    else:
        raise ValueError("不支持的评论处置动作")

    if row.target_type == "review":
        recompute_review_reply_count(db, row.target_id)
    if mute_days and author_id:
        apply_mute_to_user(db, author_id, mute_days)
    db.commit()


def handle_report_record(
    db: Session,
    report_id: int,
    *,
    action: str,
    admin_user: User,
    note: str = "",
    mute_days: int = 0,
) -> None:
    """处理举报单：action = delete / hide / dismiss。"""
    report = db.get(UgcReport, report_id)
    if report is None:
        raise ValueError("举报记录不存在")
    if report.status != "pending":
        raise ValueError("该举报已被处理，请勿重复操作")

    note = (note or "").strip()[:MAX_NOTE_LENGTH]
    now = datetime.now()
    if action == "dismiss":
        report.status = "dismissed"
        report.handle_note = note or "经核实不违规，保留展示"
    elif action in ("delete", "hide"):
        report.status = "resolved"
        report.handle_note = note or ("目标内容已删除" if action == "delete" else "目标内容已隐藏")
        # 直接改目标状态（目标可能已被删除：容忍不存在，只结单）
        if report.target_type == "review":
            review = db.get(ContentReview, report.target_id)
            if review is not None:
                if action == "delete":
                    author_id = review.user_id
                    messaging.notify_review_moderation(db, review, action="delete", note=note)
                    _delete_review_rows(db, review)
                    if mute_days:
                        apply_mute_to_user(db, author_id, mute_days)
                else:
                    review.moderation_status = REVIEW_STATUS_HIDDEN
                    review.moderation_note = note or "被举报核实违规，已隐藏"
                    review.updated_at = now
                    recompute_content_ugc_score(db, review.content_id)
                    db.execute(
                        Notification.__table__.delete().where(
                            Notification.object_type == "review",
                            Notification.object_id == review.id,
                        )
                    )
                    messaging.notify_review_moderation(db, review, action="hide", note=note)
                    if mute_days:
                        apply_mute_to_user(db, review.user_id, mute_days)
        elif report.target_type == "comment":
            comment = db.get(ContentComment, report.target_id)
            if comment is not None:
                comment.status = (
                    COMMENT_STATUS_DELETED if action == "delete" else COMMENT_STATUS_HIDDEN
                )
                comment.moderation_note = note or "被举报核实违规已处置"
                comment.updated_at = now
                if comment.target_type == "review":
                    recompute_review_reply_count(db, comment.target_id)
                db.execute(
                    Notification.__table__.delete().where(
                        Notification.object_type == "comment",
                        Notification.object_id == comment.id,
                    )
                )
                messaging.notify_comment_moderation(
                    db, comment, action="delete" if action == "delete" else "hide", note=note
                )
                if mute_days:
                    apply_mute_to_user(db, comment.user_id, mute_days)
        elif report.target_type == "private_message":
            pm = db.get(PrivateMessage, report.target_id)
            if pm is not None:
                pm.status = messaging.PM_STATUS_DELETED if action == "delete" else messaging.PM_STATUS_HIDDEN
                pm.moderation_note = note or "被举报核实违规已处置"
                pm.updated_at = now
                db.flush()
                messaging.refresh_pm_notification_body(db, pm.conversation_id)
                messaging.notify_message_moderation(db, pm, action=action, note=note)
                if mute_days:
                    apply_mute_to_user(db, pm.sender_id, mute_days)
    else:
        raise ValueError("不支持的举报处理动作")

    report.handled_by = admin_user.id
    report.handled_at = now
    db.commit()


# ---------- 后台队列查询 ----------


def count_ugc_admin_badges(db: Session) -> dict[str, int]:
    """后台导航角标：待审评价数、待审评论数、待处理举报数。"""
    pending_reviews = db.scalar(
        select(func.count()).select_from(ContentReview).where(
            ContentReview.moderation_status == REVIEW_STATUS_PENDING
        )
    ) or 0
    pending_comments = db.scalar(
        select(func.count()).select_from(ContentComment).where(
            ContentComment.status == COMMENT_STATUS_PENDING
        )
    ) or 0
    pending_reports = db.scalar(
        select(func.count()).select_from(UgcReport).where(UgcReport.status == "pending")
    ) or 0
    return {
        "reviews": pending_reviews,
        "comments": pending_comments,
        "reports": pending_reports,
        "total": pending_reviews + pending_comments + pending_reports,
    }


def list_moderation_reviews(
    db: Session, moderation_status: str, page: int = 1, page_size: int = 20
) -> tuple[int, int, list[dict]]:
    stmt = select(ContentReview).where(ContentReview.moderation_status == moderation_status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    rows = list(
        db.scalars(
            stmt.order_by(ContentReview.created_at.asc(), ContentReview.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    users_map = _users_by_id(db, [r.user_id for r in rows])
    content_ids = list({r.content_id for r in rows})
    contents_map = {
        c.id: c
        for c in db.scalars(select(Content).where(Content.id.in_(content_ids))).all()
    } if content_ids else {}
    return total, page, [
        {"review": r, "user": users_map.get(r.user_id), "content": contents_map.get(r.content_id)}
        for r in rows
    ]


def list_moderation_comments(
    db: Session, status: str, page: int = 1, page_size: int = 20
) -> tuple[int, int, list[dict]]:
    stmt = select(ContentComment).where(ContentComment.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    rows = list(
        db.scalars(
            stmt.order_by(ContentComment.created_at.asc(), ContentComment.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    users_map = _users_by_id(db, [r.user_id for r in rows])
    return total, page, [
        {"comment": c, "user": users_map.get(c.user_id)} for c in rows
    ]


def list_reports_queue(
    db: Session, status: str, page: int = 1, page_size: int = 20
) -> tuple[int, int, list[dict]]:
    stmt = select(UgcReport).where(UgcReport.status == status)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    rows = list(
        db.scalars(
            stmt.order_by(UgcReport.created_at.asc(), UgcReport.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    users_map = _users_by_id(
        db, [r.reporter_id for r in rows]
    )
    items = []
    for rep in rows:
        target_summary = ""
        target_author: User | None = None
        target_state = ""
        target_context: list[str] = []
        target_kind_label = "评价"
        if rep.target_type == "review":
            obj = db.get(ContentReview, rep.target_id)
            if obj is not None:
                target_summary = f"{'【' + (obj.title or '') + '】' if obj.title else ''}{obj.body[:240]}"
                target_state = obj.moderation_status
                target_author = db.get(User, obj.user_id)
        elif rep.target_type == "comment":
            obj = db.get(ContentComment, rep.target_id)
            if obj is not None:
                target_summary = obj.body[:240]
                target_state = obj.status
                target_author = db.get(User, obj.user_id)
                target_kind_label = "评论"
        else:  # private_message：只在后台队列展示被举报消息及前后各 2 条上下文，不开放私聊页给非成员
            target_kind_label = "私信"
            obj = db.get(PrivateMessage, rep.target_id)
            if obj is not None:
                target_summary = obj.body[:240]
                target_state = obj.status
                target_author = db.get(User, obj.sender_id)
                conv = db.get(PrivateConversation, obj.conversation_id)
                # 同会话内精确取前 2 条 + 被举报本条 + 后 2 条，不被穿插在别会话里的全局 id 挤占窗口。
                before_rows = list(
                    db.scalars(
                        select(PrivateMessage)
                        .where(
                            PrivateMessage.conversation_id == obj.conversation_id,
                            PrivateMessage.id < obj.id,
                        )
                        .order_by(PrivateMessage.id.desc())
                        .limit(2)
                    ).all()
                )
                after_rows = list(
                    db.scalars(
                        select(PrivateMessage)
                        .where(
                            PrivateMessage.conversation_id == obj.conversation_id,
                            PrivateMessage.id > obj.id,
                        )
                        .order_by(PrivateMessage.id.asc())
                        .limit(2)
                    ).all()
                )
                nearby = list(reversed(before_rows)) + [obj] + after_rows
                nearby_ids = {m.sender_id for m in nearby} | (
                    {conv.user_low_id, conv.user_high_id} if conv else set()
                )
                nearby_users = (
                    {u.id: u for u in db.scalars(select(User).where(User.id.in_(nearby_ids))).all()}
                    if nearby_ids
                    else {}
                )
                peer_id = None
                if conv:
                    peer_id = (
                        conv.user_high_id if rep.reporter_id == conv.user_low_id else conv.user_low_id
                    )
                for m in nearby:
                    name = nearby_users[m.sender_id].username if m.sender_id in nearby_users else str(m.sender_id)
                    mark = "【被举报】" if m.id == obj.id else ""
                    target_context.append(f"{mark}{name}：{messaging.message_display_body(m)[:120]}")
                if conv and peer_id:
                    peer = db.get(User, peer_id)
                    reporter_row = users_map.get(rep.reporter_id)
                    reporter_name = reporter_row.username if reporter_row else str(rep.reporter_id)
                    target_context.insert(0, f"会话双方：{reporter_name} / {peer.username if peer else peer_id}")
        items.append(
            {
                "report": rep,
                "reporter": users_map.get(rep.reporter_id),
                "target_summary": target_summary or "（目标内容已不存在）",
                "target_state": target_state,
                "target_author": target_author,
                "target_kind_label": target_kind_label,
                "target_context": target_context,
            }
        )
    return total, page, items


# ---------- 公开个人主页与详情页上下文组装 ----------


def _users_by_id(db: Session, ids: list[int]) -> dict[int, User]:
    unique = list({uid for uid in ids if uid})
    if not unique:
        return {}
    return {u.id: u for u in db.scalars(select(User).where(User.id.in_(unique))).all()}


def get_user_by_username(db: Session, username: str) -> User | None:
    return db.scalar(select(User).where(User.username == username))


def build_public_profile_data(
    db: Session,
    profile_user: User,
    *,
    tab: str,
    page: int,
    page_size: int = 10,
    viewer_id: int | None = None,
) -> dict:
    """公开主页上下文：只产出白名单字段字典，不向外传完整 User ORM。

    性别 / 生日 / 所在地 / 邮箱 / 手机 / 浏览记录 / LLM Key 在这里根本不进 context，
    从数据流源头杜绝误渲染泄露；三个子项开关与总开关在路由层和此处双重把关。
    """
    tab = tab if tab in PUBLIC_PROFILE_TABS else "overview"
    public_bio = (profile_user.bio or "").strip() if profile_user.show_bio_public else ""
    show_collections = bool(profile_user.show_collections_public)
    show_reviews = bool(profile_user.show_reviews_public)
    if tab == "collections" and not show_collections:
        tab = "overview"
    if tab == "reviews" and not show_reviews:
        tab = "overview"

    liked_ids: set[int] = set()
    # 只暴露主页主人自己的公开身份字段，绝不把 User ORM 塞进评价卡片上下文
    public_author = {
        "username": profile_user.username,
        "avatar_url": profile_user.avatar_url,
        "profile_public": bool(profile_user.profile_public),
    }

    def _decorate_reviews(rows: list[dict]) -> list[dict]:
        out = []
        for item in rows:
            row = dict(item)
            row["user"] = public_author
            row["liked"] = row["review"].id in liked_ids
            out.append(row)
        return out

    fav_count = crud.count_favorites(db, profile_user.id) if show_collections else 0
    reviews_count, _, _ = (
        list_user_reviews(db, profile_user.id, public_only=True, page=1, page_size=1)
        if show_reviews
        else (0, 1, [])
    )
    # 分页总数先算一遍，供越界页码校正（收藏走 crud.list_favorites，不自带 clamp）
    if tab == "reviews" and show_reviews:
        active_total = reviews_count
    elif tab == "collections" and show_collections:
        active_total = fav_count
    else:
        active_total = 0
    total_pages = max(1, (active_total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages)) if tab != "overview" else 1

    overview_reviews: list[dict] = []
    overview_favorites: list = []
    reviews_list: list[dict] = []
    reviews_total = 0
    collections_list: list = []
    collections_total = 0
    fav_status_map: dict = {}
    status_labels = crud.CONTENT_STATUS_LABELS

    if tab == "overview":
        if show_reviews:
            _, _, rows = list_user_reviews(
                db, profile_user.id, public_only=True, page=1, page_size=5
            )
            liked_ids = liked_target_ids(
                db, viewer_id, "review", [r["review"].id for r in rows]
            )
            overview_reviews = _decorate_reviews(rows)
        if show_collections:
            _, overview_favorites = crud.list_favorites(
                db, profile_user.id, page=1, page_size=8
            )
            fav_status_map = crud.get_content_statuses(
                db, profile_user.id, [f.id for f in overview_favorites]
            )
    elif tab == "reviews" and show_reviews:
        reviews_total, page, rows = list_user_reviews(
            db, profile_user.id, public_only=True, page=page, page_size=page_size
        )
        liked_ids = liked_target_ids(
            db, viewer_id, "review", [r["review"].id for r in rows]
        )
        reviews_list = _decorate_reviews(rows)
    elif tab == "collections" and show_collections:
        collections_total, collections_list = crud.list_favorites(
            db, profile_user.id, page=page, page_size=page_size
        )
        fav_status_map = crud.get_content_statuses(
            db, profile_user.id, [f.id for f in collections_list]
        )
        total_pages = max(1, (collections_total + page_size - 1) // page_size)
        active_total = collections_total
        page = max(1, min(page, total_pages))

    return {
        "profile": {
            "username": profile_user.username,
            "avatar_url": profile_user.avatar_url,
            "bio": public_bio,
            "created_at": profile_user.created_at,
            "role_label": crud.ROLE_LABELS.get(profile_user.role, profile_user.role),
            "is_staff": is_staff_user(profile_user),
        },
        "profile_tab": tab,
        "profile_is_public": bool(profile_user.profile_public),
        "vote_action": "/ugc/vote",
        "report_action": "/ugc/report",
        "report_presets": REPORT_PRESET_REASONS,
        "show_bio_public": bool(profile_user.show_bio_public),
        "show_collections_public": show_collections,
        "show_reviews_public": show_reviews,
        "public_bio": public_bio,
        "public_fav_count": fav_count,
        "public_reviews_count": reviews_count,
        "overview_reviews": overview_reviews,
        "overview_favorites": overview_favorites,
        "reviews_list": reviews_list,
        "reviews_total": reviews_total,
        "collections_list": collections_list,
        "collections_total": collections_total,
        "fav_status_map": fav_status_map,
        "status_labels": status_labels,
        "review_kind_labels": REVIEW_KIND_LABELS,
        "review_mod_labels": REVIEW_MODERATION_LABELS,
        "page": page,
        "total_pages": total_pages,
        "active_total": active_total,
    }


def build_comments_context(
    db: Session,
    target_type: str,
    target_id: int,
    viewer: User | None,
    *,
    page: int = 1,
    page_size: int = 20,
    page_base: str = "/?",
    title: str = "讨论区",
    anchor: str = "comments",
) -> dict:
    """评论区块模板上下文（作品讨论区 / 资讯评论区 / 评价回复区共用）。"""
    enabled = is_ugc_enabled()
    if enabled:
        total, real_page, items = list_comment_tree(
            db,
            target_type,
            target_id,
            viewer_id=viewer.id if viewer else None,
            is_admin=is_staff_user(viewer),
            page=page,
            page_size=page_size,
        )
    else:
        total, real_page, items = 0, 1, []
    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "ugc_enabled": enabled,
        "comment_target_type": target_type,
        "comment_target_id": target_id,
        "comment_items": items,
        "comment_total": total,
        "comment_page": real_page,
        "comment_total_pages": total_pages,
        "comment_page_base": page_base,
        "comment_title": title,
        "comment_anchor": anchor,
        "comment_action": "/comments",
        "vote_action": "/ugc/vote",
        "report_action": "/ugc/report",
        "report_presets": REPORT_PRESET_REASONS,
        "viewer_is_muted": mute_label(viewer) if viewer else "",
        "is_staff_viewer": is_staff_user(viewer),
    }


def build_content_ugc_context(
    db: Session,
    content_id: int,
    viewer: User | None,
    *,
    ugc_kind: str = REVIEW_KIND_SHORT,
    ugc_sort: str = "hot",
    ugc_page: int = 1,
    comment_page: int = 1,
    page_size: int = 10,
    comment_page_size: int = 20,
) -> dict:
    """作品详情页社区区块上下文：评分聚合、短/长评列表、讨论区评论、我的评价。"""
    ugc_kind = ugc_kind if ugc_kind in REVIEW_KINDS else REVIEW_KIND_SHORT
    ugc_sort = ugc_sort if ugc_sort in ("hot", "new") else "hot"
    enabled = is_ugc_enabled()

    short_total = (
        db.scalar(
            select(func.count()).select_from(ContentReview).where(
                ContentReview.content_id == content_id,
                ContentReview.kind == REVIEW_KIND_SHORT,
                ContentReview.moderation_status == REVIEW_STATUS_PUBLISHED,
            )
        )
        or 0
    )
    long_total = (
        db.scalar(
            select(func.count()).select_from(ContentReview).where(
                ContentReview.content_id == content_id,
                ContentReview.kind == REVIEW_KIND_LONG,
                ContentReview.moderation_status == REVIEW_STATUS_PUBLISHED,
            )
        )
        or 0
    )

    total, real_page, items = list_reviews_for_content(
        db,
        content_id,
        kind=ugc_kind,
        sort=ugc_sort,
        viewer_id=viewer.id if viewer else None,
        page=ugc_page,
        page_size=page_size,
    )
    total_pages = max(1, (total + page_size - 1) // page_size)

    viewer_user = viewer
    my_reviews = (
        get_my_reviews_for_content(db, viewer_user.id, content_id) if viewer_user else {}
    )
    is_admin = is_staff_user(viewer_user)
    ctx = {
        "ugc_enabled": enabled,
        "ugc_kind": ugc_kind,
        "ugc_sort": ugc_sort,
        "ugc_page": real_page,
        "ugc_total_pages": total_pages,
        "ugc_total": total,
        "ugc_short_count": short_total,
        "ugc_long_count": long_total,
        "ugc_reviews": items,
        "ugc_my_short": my_reviews.get(REVIEW_KIND_SHORT),
        "ugc_my_long": my_reviews.get(REVIEW_KIND_LONG),
        "ugc_kind_labels": REVIEW_KIND_LABELS,
        "ugc_mod_labels": REVIEW_MODERATION_LABELS,
        "ugc_max_short": MAX_SHORT_BODY,
        "ugc_max_long": MAX_LONG_BODY,
        "ugc_max_title": MAX_REVIEW_TITLE,
        "ugc_score_min": MIN_SCORE,
        "ugc_score_max": MAX_SCORE,
        "ugc_max_comment": MAX_COMMENT_BODY,
        "content_comment_count": (
            count_public_comments(db, "content", content_id) if enabled else 0
        ),
        "is_staff_viewer": is_admin,
    }
    ctx.update(
        build_comments_context(
            db,
            "content",
            content_id,
            viewer_user,
            page=comment_page,
            page_size=comment_page_size,
            page_base=f"/contents/{content_id}?",
            title="作品讨论区",
            anchor="comments",
        )
    )
    return ctx
