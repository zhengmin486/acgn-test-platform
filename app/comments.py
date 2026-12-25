"""Standalone UGC comment MVP module for acgn-test-platform.

Designed as a zero-coupling, drop-in FastAPI router with:
- Feature flag gate (default OFF -> instant rollback without dropping data)
- Two-level reply cap (root -> reply only, no deep recursive trees)
- Soft delete (masked body, preserves thread integrity)
- Moderation status support (published / pending / hidden / deleted)
- Per-user sliding-window rate limit
- Optional client_request_id idempotency key (prevents double-submit)

Host integration helpers (``comment_actor_from_request`` and
``optional_comment_actor_from_request``) adapt ``request.state.current_user``
populated by ``app.auth.load_current_user``.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Deque, Dict, List, Literal, Optional, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

TargetType = Literal["content", "article"]
CommentStatus = Literal["published", "pending", "hidden", "deleted"]

MAX_BODY_LENGTH = 1000
DELETED_BODY_PLACEHOLDER = "[已删除]"


@dataclass(frozen=True)
class CommentActor:
    """Minimal authenticated user representation injected by the host app."""

    user_id: int
    username: str
    is_admin: bool = False


def _map_current_user(user: object) -> CommentActor:
    return CommentActor(
        user_id=int(getattr(user, "id")),
        username=str(getattr(user, "username")),
        is_admin=bool(getattr(user, "is_staff", False)),
    )


def optional_comment_actor_from_request(request: Request) -> Optional[CommentActor]:
    """Read ``CurrentUser | None`` populated by app-level ``load_current_user``."""

    user = getattr(request.state, "current_user", None)
    if user is None:
        return None
    return _map_current_user(user)


def comment_actor_from_request(request: Request) -> CommentActor:
    """Require an authenticated user from ``request.state.current_user``."""

    actor = optional_comment_actor_from_request(request)
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="login_required",
        )
    return actor


@dataclass(frozen=True)
class CommentRecord:
    id: int
    target_type: str
    target_id: int
    user_id: int
    username: str
    parent_id: Optional[int]
    body: str
    status: str
    created_at: str
    updated_at: str
    client_request_id: Optional[str] = None


class CommentCreateRequest(BaseModel):
    target_type: TargetType
    target_id: int = Field(..., gt=0)
    body: str = Field(..., min_length=1, max_length=MAX_BODY_LENGTH)
    parent_id: Optional[int] = Field(default=None, gt=0)
    client_request_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


class CommentModerationRequest(BaseModel):
    status: Literal["published", "pending", "hidden", "deleted"]


class CommentOut(BaseModel):
    id: int
    target_type: TargetType
    target_id: int
    user_id: int
    username: str
    parent_id: Optional[int]
    body: str
    status: CommentStatus
    created_at: str
    updated_at: str
    replies: List["CommentOut"] = Field(default_factory=list)


class CommentListResponse(BaseModel):
    target_type: TargetType
    target_id: int
    total: int
    limit: int
    offset: int
    items: List[CommentOut]


CommentOut.update_forward_refs() if hasattr(CommentOut, "update_forward_refs") else CommentOut.model_rebuild()


class CommentStore(Protocol):
    """Storage interface so the host app can plug in SQLAlchemy or SQLite."""

    def get_by_id(self, comment_id: int) -> Optional[CommentRecord]: ...

    def get_by_request_id(self, user_id: int, client_request_id: str) -> Optional[CommentRecord]: ...

    def create(
        self,
        *,
        target_type: str,
        target_id: int,
        user_id: int,
        username: str,
        parent_id: Optional[int],
        body: str,
        initial_status: str,
        client_request_id: Optional[str],
    ) -> CommentRecord: ...

    def list_roots(
        self,
        *,
        target_type: str,
        target_id: int,
        limit: int,
        offset: int,
        include_hidden: bool,
    ) -> tuple[int, List[CommentRecord]]: ...

    def list_replies(
        self,
        *,
        parent_ids: List[int],
        include_hidden: bool,
    ) -> List[CommentRecord]: ...

    def update_status(self, comment_id: int, new_status: str) -> Optional[CommentRecord]: ...


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SQLiteCommentStore:
    """Thread-safe SQLite store used by tests and standalone MVP deployments."""

    def __init__(self, db_path: str = ":memory:") -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ugc_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_type TEXT NOT NULL CHECK (target_type IN ('content', 'article')),
                    target_id INTEGER NOT NULL CHECK (target_id > 0),
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL,
                    parent_id INTEGER NULL REFERENCES ugc_comments(id),
                    body TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('published', 'pending', 'hidden', 'deleted')),
                    client_request_id TEXT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (user_id, client_request_id)
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ugc_comments_target_root
                ON ugc_comments (target_type, target_id, parent_id, created_at)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_ugc_comments_parent
                ON ugc_comments (parent_id, created_at)
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> CommentRecord:
        return CommentRecord(
            id=int(row["id"]),
            target_type=str(row["target_type"]),
            target_id=int(row["target_id"]),
            user_id=int(row["user_id"]),
            username=str(row["username"]),
            parent_id=int(row["parent_id"]) if row["parent_id"] is not None else None,
            body=str(row["body"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            client_request_id=row["client_request_id"],
        )

    def get_by_id(self, comment_id: int) -> Optional[CommentRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ugc_comments WHERE id = ?",
                (comment_id,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def get_by_request_id(self, user_id: int, client_request_id: str) -> Optional[CommentRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ugc_comments WHERE user_id = ? AND client_request_id = ?",
                (user_id, client_request_id),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def create(
        self,
        *,
        target_type: str,
        target_id: int,
        user_id: int,
        username: str,
        parent_id: Optional[int],
        body: str,
        initial_status: str,
        client_request_id: Optional[str],
    ) -> CommentRecord:
        now = _utc_now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO ugc_comments (
                    target_type, target_id, user_id, username, parent_id,
                    body, status, client_request_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_type,
                    target_id,
                    user_id,
                    username,
                    parent_id,
                    body,
                    initial_status,
                    client_request_id,
                    now,
                    now,
                ),
            )
            comment_id = int(cur.lastrowid)
        record = self.get_by_id(comment_id)
        assert record is not None
        return record

    def list_roots(
        self,
        *,
        target_type: str,
        target_id: int,
        limit: int,
        offset: int,
        include_hidden: bool,
    ) -> tuple[int, List[CommentRecord]]:
        statuses = ("published", "pending", "hidden", "deleted") if include_hidden else ("published", "deleted")
        placeholders = ",".join("?" for _ in statuses)
        params: list[object] = [target_type, target_id, *statuses]
        with self._lock:
            total = int(
                self._conn.execute(
                    f"""
                    SELECT COUNT(*) FROM ugc_comments
                    WHERE target_type = ? AND target_id = ? AND parent_id IS NULL
                      AND status IN ({placeholders})
                    """,
                    params,
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"""
                SELECT * FROM ugc_comments
                WHERE target_type = ? AND target_id = ? AND parent_id IS NULL
                  AND status IN ({placeholders})
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return total, [self._row_to_record(r) for r in rows]

    def list_replies(
        self,
        *,
        parent_ids: List[int],
        include_hidden: bool,
    ) -> List[CommentRecord]:
        if not parent_ids:
            return []
        statuses = ("published", "pending", "hidden", "deleted") if include_hidden else ("published", "deleted")
        id_placeholders = ",".join("?" for _ in parent_ids)
        status_placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM ugc_comments
                WHERE parent_id IN ({id_placeholders})
                  AND status IN ({status_placeholders})
                ORDER BY id ASC
                """,
                [*parent_ids, *statuses],
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def update_status(self, comment_id: int, new_status: str) -> Optional[CommentRecord]:
        now = _utc_now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE ugc_comments SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, comment_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_by_id(comment_id)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SlidingWindowRateLimiter:
    """In-memory per-user rate limiter for MVP single-process deployments."""

    def __init__(self, max_requests: int = 5, window_seconds: int = 60, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock
        self._buckets: Dict[int, Deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, user_id: int) -> bool:
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.setdefault(user_id, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                return False
            bucket.append(now)
            return True


def _serialize(record: CommentRecord, replies: Optional[List[CommentOut]] = None) -> CommentOut:
    body = DELETED_BODY_PLACEHOLDER if record.status == "deleted" else record.body
    return CommentOut(
        id=record.id,
        target_type=record.target_type,  # type: ignore[arg-type]
        target_id=record.target_id,
        user_id=record.user_id,
        username=record.username,
        parent_id=record.parent_id,
        body=body,
        status=record.status,  # type: ignore[arg-type]
        created_at=record.created_at,
        updated_at=record.updated_at,
        replies=replies or [],
    )


def create_comments_router(
    *,
    store: CommentStore,
    get_current_user: Callable[..., CommentActor],
    get_optional_user: Optional[Callable[..., Optional[CommentActor]]] = None,
    is_enabled: Callable[[], bool] = lambda: False,
    require_moderation: bool = False,
    rate_limiter: Optional[SlidingWindowRateLimiter] = None,
    prefix: str = "/api/comments",
) -> APIRouter:
    """Build a FastAPI router for two-level UGC comments.

    ``is_enabled`` defaults to ``False`` (fail-closed) so public writes cannot
    be accidentally exposed before moderation and compliance checks are ready.
    """

    router = APIRouter(prefix=prefix, tags=["comments"])
    limiter = rate_limiter or SlidingWindowRateLimiter()

    def _default_optional_user() -> Optional[CommentActor]:
        return None

    optional_user_dep = get_optional_user if get_optional_user is not None else _default_optional_user

    def _ensure_enabled() -> None:
        if not is_enabled():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="comments_disabled",
            )

    @router.get("", response_model=CommentListResponse)
    def list_comments(
        target_type: TargetType = Query(...),
        target_id: int = Query(..., gt=0),
        limit: int = Query(20, ge=1, le=50),
        offset: int = Query(0, ge=0),
        include_hidden: bool = Query(False),
        actor: Optional[CommentActor] = Depends(optional_user_dep),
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
        # Non-admin callers never see hidden/pending items via query param.
        allow_hidden = bool(include_hidden and actor is not None and actor.is_admin)

        total, roots = store.list_roots(
            target_type=target_type,
            target_id=target_id,
            limit=limit,
            offset=offset,
            include_hidden=allow_hidden,
        )
        replies_raw = store.list_replies(
            parent_ids=[r.id for r in roots],
            include_hidden=allow_hidden,
        )
        grouped: Dict[int, List[CommentOut]] = {}
        for reply in replies_raw:
            if reply.parent_id is None:
                continue
            grouped.setdefault(reply.parent_id, []).append(_serialize(reply))

        items = [_serialize(root, grouped.get(root.id, [])) for root in roots]
        return CommentListResponse(
            target_type=target_type,
            target_id=target_id,
            total=total,
            limit=limit,
            offset=offset,
            items=items,
        )

    @router.post("", response_model=CommentOut, status_code=status.HTTP_201_CREATED)
    def create_comment(
        payload: CommentCreateRequest,
        actor: CommentActor = Depends(get_current_user),
    ) -> CommentOut:
        _ensure_enabled()

        cleaned_body = payload.body.strip()
        if not cleaned_body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="comment_body_empty",
            )

        if payload.client_request_id:
            existing = store.get_by_request_id(actor.user_id, payload.client_request_id)
            if existing is not None:
                return _serialize(existing)

        if not limiter.allow(actor.user_id):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="comment_rate_limited",
            )

        if payload.parent_id is not None:
            parent = store.get_by_id(payload.parent_id)
            if parent is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="parent_comment_not_found",
                )
            if parent.target_type != payload.target_type or parent.target_id != payload.target_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="parent_target_mismatch",
                )
            if parent.parent_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="reply_depth_exceeded",
                )
            if parent.status != "published":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="parent_not_replyable",
                )

        initial_status = "pending" if (require_moderation and not actor.is_admin) else "published"
        created = store.create(
            target_type=payload.target_type,
            target_id=payload.target_id,
            user_id=actor.user_id,
            username=actor.username,
            parent_id=payload.parent_id,
            body=cleaned_body,
            initial_status=initial_status,
            client_request_id=payload.client_request_id,
        )
        return _serialize(created)

    @router.delete("/{comment_id}", response_model=CommentOut)
    def delete_comment(
        comment_id: int,
        actor: CommentActor = Depends(get_current_user),
    ) -> CommentOut:
        _ensure_enabled()
        existing = store.get_by_id(comment_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="comment_not_found",
            )
        if existing.user_id != actor.user_id and not actor.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="comment_forbidden",
            )
        updated = store.update_status(comment_id, "deleted")
        assert updated is not None
        return _serialize(updated)

    @router.patch("/{comment_id}/status", response_model=CommentOut)
    def moderate_comment(
        comment_id: int,
        payload: CommentModerationRequest,
        actor: CommentActor = Depends(get_current_user),
    ) -> CommentOut:
        if not actor.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="admin_required",
            )
        updated = store.update_status(comment_id, payload.status)
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="comment_not_found",
            )
        return _serialize(updated)

    return router
