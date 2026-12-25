"""UGC 评论 JSON API（基于主库 SQLAlchemy 存储，与页面评论共用领域规则）。

历史说明：远端评论 MVP 曾使用独立的 ``data/comments.db``（裸 sqlite3 连接、自建表、
仅支持 SQLite）。现已迁入主库 ``ugc_comments`` ORM 表（Alembic 0003 建表），统一：
- 复用主库会话工厂开短会话，不再单独维护进程内常驻连接与跨线程写锁；
- 数据纳入主库备份（scripts/backup_db.py），兼容 SQLite 与目标生产 MySQL；
- 创建/审核与 HTML 评论区共用 app.ugc 领域规则（分级审核、禁言、数据库时间窗限流）。

接口契约与远端 MVP 保持一致：
- GET    /api/comments?target_type=&target_id=&limit=&offset=&include_hidden=
- POST   /api/comments（201 创建；带 client_request_id 重放返回原记录）
- DELETE /api/comments/{id}（软删除，正文对外显示 [已删除]）
- PATCH  /api/comments/{id}/status（仅管理员）
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app import crud, ugc
from app.auth import CurrentUser
from app.models import ContentComment, User

MAX_BODY_LENGTH = ugc.MAX_COMMENT_BODY
DELETED_BODY_PLACEHOLDER = ugc.DELETED_BODY_PLACEHOLDER


@dataclass(frozen=True)
class CommentActor:
    """登录用户快照：由 request.state.current_user 适配而来。"""

    user_id: int
    username: str
    is_admin: bool = False


def _map_current_user(user: CurrentUser) -> CommentActor:
    return CommentActor(
        user_id=int(user.id),
        username=str(user.username),
        is_admin=bool(user.is_staff),
    )


def optional_comment_actor_from_request(request: Request) -> CommentActor | None:
    user = getattr(request.state, "current_user", None)
    if user is None:
        return None
    return _map_current_user(user)


def comment_actor_from_request(request: Request) -> CommentActor:
    actor = optional_comment_actor_from_request(request)
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="login_required"
        )
    return actor


@dataclass(frozen=True)
class CommentRecord:
    id: int
    target_type: str
    target_id: int
    user_id: int
    username: str
    parent_id: int | None
    body: str
    status: str
    created_at: str
    updated_at: str
    client_request_id: str | None = None


class CommentCreateRequest(BaseModel):
    target_type: str = Field(..., max_length=20)
    target_id: int = Field(..., gt=0)
    body: str = Field(..., min_length=1, max_length=MAX_BODY_LENGTH)
    parent_id: int | None = Field(default=None, gt=0)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=64)


class CommentModerationRequest(BaseModel):
    status: str


class CommentOut(BaseModel):
    id: int
    target_type: str
    target_id: int
    user_id: int
    username: str
    parent_id: int | None
    body: str
    status: str
    created_at: str
    updated_at: str
    replies: list["CommentOut"] = Field(default_factory=list)


class CommentListResponse(BaseModel):
    target_type: str
    target_id: int
    total: int
    limit: int
    offset: int
    items: list[CommentOut]


CommentOut.model_rebuild()


def _iso(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds") if value is not None else ""


def _row_to_record(row: ContentComment, username: str) -> CommentRecord:
    return CommentRecord(
        id=row.id,
        target_type=row.target_type,
        target_id=row.target_id,
        user_id=row.user_id,
        username=username,
        parent_id=row.parent_id,
        body=row.body,
        status=row.status,
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
        client_request_id=row.client_request_id,
    )


class SQLAlchemyCommentStore:
    """主库评论仓储：每次通过 session_factory 开短会话，天然线程安全、随连接池回收。"""

    def __init__(self, session_factory: sessionmaker) -> None:
        self._session_factory = session_factory

    def session(self) -> Session:
        return self._session_factory()

    def get_by_id(self, comment_id: int) -> CommentRecord | None:
        with self._session_factory() as db:
            row = db.get(ContentComment, comment_id)
            if row is None:
                return None
            author = db.get(User, row.user_id)
            username = author.username if author is not None else f"用户{row.user_id}"
            return _row_to_record(row, username)

    def get_by_request_id(
        self, user_id: int, client_request_id: str
    ) -> CommentRecord | None:
        with self._session_factory() as db:
            row = db.scalar(
                select(ContentComment).where(
                    ContentComment.user_id == user_id,
                    ContentComment.client_request_id == client_request_id,
                )
            )
            if row is None:
                return None
            author = db.get(User, row.user_id)
            username = author.username if author is not None else f"用户{row.user_id}"
            return _row_to_record(row, username)


def _record_to_out(rec: CommentRecord) -> CommentOut:
    body = (
        DELETED_BODY_PLACEHOLDER
        if rec.status == ugc.COMMENT_STATUS_DELETED
        else rec.body
    )
    return CommentOut(
        id=rec.id,
        target_type=rec.target_type,
        target_id=rec.target_id,
        user_id=rec.user_id,
        username=rec.username,
        parent_id=rec.parent_id,
        body=body,
        status=rec.status,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


def _card_to_out(card: dict) -> CommentOut:
    row: ContentComment = card["comment"]
    author = card["user"]
    base = _record_to_out(
        _row_to_record(row, author.username if author else f"用户{row.user_id}")
    )
    return base.model_copy(
        update={
            "body": card["body_display"],
            "replies": [_card_to_out(r) for r in card["replies"]],
        }
    )


def _http_status_for_domain_error(exc: ValueError) -> int:
    text = str(exc)
    if "频繁" in text or "太快" in text:
        return status.HTTP_429_TOO_MANY_REQUESTS
    if "禁言" in text or "临时关闭" in text:
        return status.HTTP_403_FORBIDDEN
    return status.HTTP_400_BAD_REQUEST


def create_comments_router(
    *,
    store: SQLAlchemyCommentStore,
    get_current_user: Callable[..., CommentActor],
    get_optional_user: Callable[..., CommentActor | None] | None = None,
    is_enabled: Callable[[], bool] = lambda: True,
    require_moderation: bool = False,
    prefix: str = "/api/comments",
) -> APIRouter:
    """构建评论 JSON 路由。

    - ``is_enabled`` 同时门控读列表（关闭返回空列表）与写入（403 comments_disabled）；
    - ``require_moderation=True`` 强制非管理员评论先审后发（兼容旧参数）；
      默认 False 走 app.ugc 的「分级审核 + 先发后审」策略。
    """
    router = APIRouter(prefix=prefix, tags=["comments"])

    def _default_optional_user() -> CommentActor | None:
        return None

    optional_user_dep = (
        get_optional_user if get_optional_user is not None else _default_optional_user
    )
    CurrentActorDep = Annotated[CommentActor, Depends(get_current_user)]
    OptionalActorDep = Annotated[CommentActor | None, Depends(optional_user_dep)]

    def _ensure_enabled() -> None:
        if not is_enabled():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="comments_disabled"
            )

    @router.get("", response_model=CommentListResponse)
    def list_comments(
        actor: OptionalActorDep,
        target_type: str = Query(...),
        target_id: int = Query(..., gt=0),
        limit: int = Query(20, ge=1, le=50),
        offset: int = Query(0, ge=0),
        include_hidden: bool = Query(False),
    ) -> CommentListResponse:
        if not is_enabled():
            return CommentListResponse(
                target_type=target_type,
                target_id=target_id,
                total=0,
                limit=limit,
                offset=offset,
                items=[],
            )
        is_admin_view = bool(include_hidden and actor is not None and actor.is_admin)
        page = offset // limit + 1
        with store.session() as db:
            total, _, items = ugc.list_comment_tree(
                db,
                target_type,
                target_id,
                viewer_id=actor.user_id if actor else None,
                is_admin=is_admin_view,
                page=page,
                page_size=limit,
            )
        return CommentListResponse(
            target_type=target_type,
            target_id=target_id,
            total=total,
            limit=limit,
            offset=(page - 1) * limit,
            items=[_card_to_out(c) for c in items],
        )

    @router.post("", response_model=CommentOut, status_code=status.HTTP_201_CREATED)
    def create_comment(
        payload: CommentCreateRequest,
        actor: CurrentActorDep,
    ) -> CommentOut:
        _ensure_enabled()
        if not payload.body.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="comment_body_empty",
            )
        with store.session() as db:
            user = db.get(User, actor.user_id)
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="login_required"
                )
            try:
                row, _ = ugc.create_comment_record(
                    db,
                    user,
                    target_type=payload.target_type,
                    target_id=payload.target_id,
                    body=payload.body,
                    parent_id=payload.parent_id,
                    client_request_id=payload.client_request_id,
                    force_pending=require_moderation,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=_http_status_for_domain_error(exc), detail=str(exc)
                ) from None
            rec = _row_to_record(row, user.username)
        return _record_to_out(rec)

    @router.delete("/{comment_id}", response_model=CommentOut)
    def delete_comment(
        comment_id: int,
        actor: CurrentActorDep,
    ) -> CommentOut:
        _ensure_enabled()
        with store.session() as db:
            row = db.get(ContentComment, comment_id)
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="comment_not_found"
                )
            user = db.get(User, actor.user_id)
            is_staff = actor.is_admin or (
                user is not None and crud.has_role(user.role, crud.ROLE_ADMIN)
            )
            if row.user_id != actor.user_id and not is_staff:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="comment_forbidden"
                )
            row.status = ugc.COMMENT_STATUS_DELETED
            row.updated_at = datetime.now()
            if row.target_type == "review":
                ugc.recompute_review_reply_count(db, row.target_id)
            db.commit()
            rec = _row_to_record(row, user.username if user else actor.username)
        return _record_to_out(rec)

    @router.patch("/{comment_id}/status", response_model=CommentOut)
    def moderate_comment(
        comment_id: int,
        payload: CommentModerationRequest,
        actor: CurrentActorDep,
    ) -> CommentOut:
        if not actor.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="admin_required"
            )
        action_map = {
            ugc.COMMENT_STATUS_PUBLISHED: "approve",
            ugc.COMMENT_STATUS_PENDING: "pending",
            ugc.COMMENT_STATUS_HIDDEN: "hide",
            ugc.COMMENT_STATUS_DELETED: "delete",
        }
        action = action_map.get(payload.status)
        if action is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="invalid_status"
            )
        with store.session() as db:
            admin_user = db.get(User, actor.user_id)
            if admin_user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED, detail="login_required"
                )
            try:
                ugc.moderate_comment_record(
                    db,
                    comment_id,
                    action=action,
                    admin_user=admin_user,
                    note="API 审核",
                )
            except ValueError as exc:
                code = (
                    status.HTTP_404_NOT_FOUND
                    if "不存在" in str(exc)
                    else status.HTTP_400_BAD_REQUEST
                )
                raise HTTPException(status_code=code, detail=str(exc)) from None
            row = db.get(ContentComment, comment_id)
            author = db.get(User, row.user_id) if row else None
            rec = (
                _row_to_record(row, author.username if author else "")
                if row is not None
                else None
            )
        assert rec is not None
        return _record_to_out(rec)

    return router
