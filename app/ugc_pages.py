"""UGC 社区页面路由：公开个人主页、评价详情、评价/评论/点赞/举报表单提交。

结构分两个 router：
- ``public_router``：免登录可看（/users/<username>、/reviews/<id>），与作品/资讯详情页一致；
- ``router``：写操作，路由级 ``require_login_page``，未登录 303 跳登录页。

所有写操作统一 PRG：303 回 ``next``（经 safe_return_url 校验，只允许站内相对路径，缺失回业务兜底页），
用查询参数回显成功或失败原因；URL 片段（如 #reviews / #comments）在拼接参数时保留。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import crud, ugc
from app.auth import LoginRequired, require_login_page, safe_return_url
from app.page_common import CONTENT_TYPE_LABELS, DbSession, render_missing, templates

# 写操作路由：只要求登录，普通用户与管理员一视同仁。
router = APIRouter(tags=["pages"], dependencies=[Depends(require_login_page)])
# 公开只读路由：未登录可访问（公开主页 / 评价详情）。
public_router = APIRouter(tags=["pages"])

PROFILE_PAGE_SIZE = 10
COMMENT_PAGE_SIZE = 20


def _current_account(request: Request, db: DbSession):
    """取当前登录账号 ORM；会话有效但账号已删按未登录处理。"""
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        raise LoginRequired(next_url=request.url.path)
    account = crud.get_user(db, current_user.id)
    if account is None:
        raise LoginRequired(next_url=request.url.path)
    return account


def _optional_account(request: Request, db: DbSession):
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        return None
    return crud.get_user(db, current_user.id)


def _with_flash(url: str, key: str, value) -> str:
    """在保留 URL 片段（#anchor）的前提下追加查询参数。"""
    base, sep, fragment = url.partition("#")
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}{key}={quote(str(value), safe='')}{sep}{fragment}"


def _parse_optional_int(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text.isdigit():
        return None
    return int(text)


def _comment_default_target_url(target_type: str, target_id: int) -> str:
    if target_type == "content":
        return f"/contents/{target_id}#comments"
    if target_type == "article":
        return f"/articles/{target_id}#comments"
    if target_type == "review":
        return f"/reviews/{target_id}#replies"
    return "/"


# ---------- 公开页面 ----------


@public_router.get("/users/{username}", response_class=HTMLResponse)
def public_profile_page(
    request: Request,
    username: str,
    db: DbSession,
    tab: str = Query(default="overview", max_length=20),
    page: int = Query(default=1, ge=1),
):
    """公开个人主页：只展示白名单字段，隐私开关在 /settings/privacy 控制。"""
    profile_user = ugc.get_user_by_username(db, username)
    if profile_user is None:
        return render_missing(request, "用户", username)
    viewer = _optional_account(request, db)
    is_self = viewer is not None and viewer.id == profile_user.id
    if not profile_user.profile_public and not is_self:
        return render_missing(
            request, "用户", username, reason="该用户未开放公开主页，或主页已被关闭。"
        )

    data = ugc.build_public_profile_data(
        db,
        profile_user,
        tab=tab,
        page=page,
        page_size=PROFILE_PAGE_SIZE,
        viewer_id=viewer.id if viewer else None,
    )
    data.update(
        {
            "is_self": is_self,
            "type_labels": CONTENT_TYPE_LABELS,
            "is_staff_viewer": ugc.is_staff_user(viewer),
            "viewer_id": viewer.id if viewer else None,
        }
    )
    return templates.TemplateResponse(
        request=request, name="public_profile.html", context=data
    )


@public_router.get("/reviews/{review_id}", response_class=HTMLResponse)
def review_detail_page(
    request: Request,
    review_id: int,
    db: DbSession,
    comment_page: int = Query(default=1, ge=1),
):
    """评价详情页：长评全文 / 短评完整内容 + 作者信息 + 该评价下的回复区。"""
    viewer = _optional_account(request, db)
    is_admin = ugc.is_staff_user(viewer)
    detail = ugc.get_review_detail(
        db,
        review_id,
        viewer_id=viewer.id if viewer else None,
        is_admin=is_admin,
    )
    if detail is None:
        return render_missing(request, "评价", review_id)

    context = dict(detail)
    context.update(
        {
            "viewer_id": viewer.id if viewer else None,
            "viewer_is_self": viewer is not None and viewer.id == detail["review"].user_id,
            "is_staff_viewer": is_admin,
            "review_kind_labels": ugc.REVIEW_KIND_LABELS,
            "review_mod_labels": ugc.REVIEW_MODERATION_LABELS,
            "content_type_labels": CONTENT_TYPE_LABELS,
            "status_labels": crud.CONTENT_STATUS_LABELS,
        }
    )
    context.update(
        ugc.build_comments_context(
            db,
            "review",
            review_id,
            viewer,
            page=comment_page,
            page_size=COMMENT_PAGE_SIZE,
            page_base=f"/reviews/{review_id}?",
            title="回复与讨论",
            anchor="replies",
        )
    )
    return templates.TemplateResponse(
        request=request, name="review_detail.html", context=context
    )


# ---------- 写操作（需登录） ----------


@router.post("/contents/{content_id}/reviews")
def submit_review(
    request: Request,
    content_id: int,
    db: DbSession,
    kind: str = Form(default=ugc.REVIEW_KIND_SHORT),
    title: str = Form(default=""),
    score: str = Form(default=""),
    body: str = Form(default=""),
    next: str = Form(default=""),
):
    """发表或编辑本人对作品的短评 / 长评（每人每类型一篇，重复提交即更新）。"""
    account = _current_account(request, db)
    target = safe_return_url(next, f"/contents/{content_id}#reviews")
    if crud.get_content(db, content_id) is None:
        return render_missing(request, "内容", content_id)
    try:
        review, created = ugc.upsert_review(
            db, account, content_id, kind=kind, title=title, score=score, body=body
        )
    except ValueError as exc:
        return RedirectResponse(_with_flash(target, "review_err", exc), status_code=303)
    key = "review_created" if created else "review_updated"
    if review.moderation_status == ugc.REVIEW_STATUS_PENDING:
        return RedirectResponse(_with_flash(target, "review_pending", "1"), status_code=303)
    return RedirectResponse(_with_flash(target, key, "1"), status_code=303)


@router.post("/reviews/{review_id}/delete")
def delete_review(
    request: Request,
    review_id: int,
    db: DbSession,
    next: str = Form(default=""),
):
    """删除本人评价（管理员可删任意评价）；连带清理其下回复与点赞并重算站内评分。"""
    account = _current_account(request, db)
    try:
        content_id = ugc.delete_review_record(db, review_id, account)
    except ValueError as exc:
        target = safe_return_url(next, "/me?tab=reviews")
        return RedirectResponse(_with_flash(target, "review_err", exc), status_code=303)
    target = safe_return_url(next, f"/contents/{content_id}#reviews")
    return RedirectResponse(_with_flash(target, "review_deleted", "1"), status_code=303)


@router.post("/comments")
def submit_comment(
    request: Request,
    db: DbSession,
    target_type: str = Form(default=""),
    target_id: int = Form(...),
    body: str = Form(default=""),
    parent_id: str = Form(default=""),
    reply_to_user_id: str = Form(default=""),
    next: str = Form(default=""),
):
    """发表评论或楼内回复（作品讨论 / 资讯评论 / 评价回复共用）。"""
    account = _current_account(request, db)
    fallback = _comment_default_target_url(target_type, target_id)
    target = safe_return_url(next, fallback)
    try:
        row, created = ugc.create_comment_record(
            db,
            account,
            target_type=target_type,
            target_id=target_id,
            body=body,
            parent_id=_parse_optional_int(parent_id),
            reply_to_user_id=_parse_optional_int(reply_to_user_id),
        )
    except ValueError as exc:
        return RedirectResponse(_with_flash(target, "comment_err", exc), status_code=303)
    if row.status == ugc.COMMENT_STATUS_PENDING:
        return RedirectResponse(_with_flash(target, "comment_pending", "1"), status_code=303)
    key = "comment_created" if created else "comment_ok"
    return RedirectResponse(_with_flash(target, key, "1"), status_code=303)


@router.post("/comments/{comment_id}/delete")
def delete_comment(
    request: Request,
    comment_id: int,
    db: DbSession,
    next: str = Form(default=""),
):
    """软删除评论（本人或管理员）；正文对外显示 [已删除]，保留楼内回复结构。"""
    account = _current_account(request, db)
    target = safe_return_url(next, "/")
    try:
        ugc.soft_delete_comment_record(db, comment_id, account)
    except ValueError as exc:
        return RedirectResponse(_with_flash(target, "comment_err", exc), status_code=303)
    return RedirectResponse(_with_flash(target, "comment_deleted", "1"), status_code=303)


@router.post("/ugc/vote")
def toggle_vote(
    request: Request,
    db: DbSession,
    target_type: str = Form(default=""),
    target_id: int = Form(...),
    next: str = Form(default=""),
):
    """给评价点「有用」或给评论点赞（切换）；不能给自己内容刷赞。"""
    account = _current_account(request, db)
    target = safe_return_url(
        next, f"/reviews/{target_id}" if target_type == "review" else "/"
    )
    try:
        liked, _count = ugc.toggle_vote_record(
            db, account, target_type=target_type, target_id=target_id
        )
    except ValueError as exc:
        return RedirectResponse(_with_flash(target, "vote_err", exc), status_code=303)
    return RedirectResponse(
        _with_flash(target, "vote", "1" if liked else "0"), status_code=303
    )


@router.post("/ugc/report")
def submit_report(
    request: Request,
    db: DbSession,
    target_type: str = Form(default=""),
    target_id: int = Form(...),
    reason: str = Form(default=""),
    next: str = Form(default=""),
):
    """举报公开可见的评价或评论，进入后台人工处置队列。"""
    account = _current_account(request, db)
    target = safe_return_url(next, "/")
    try:
        ugc.create_report_record(
            db, account, target_type=target_type, target_id=target_id, reason=reason
        )
    except ValueError as exc:
        return RedirectResponse(_with_flash(target, "report_err", exc), status_code=303)
    return RedirectResponse(_with_flash(target, "report_ok", "1"), status_code=303)
