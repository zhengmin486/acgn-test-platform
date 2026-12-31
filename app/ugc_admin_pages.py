"""社区内容审核后台（/manage/ugc）：待审队列、举报处理、已隐藏内容恢复与禁言。

挂载方式与 content_admin_pages 一致：main.py 里统一挂 ``Depends(require_admin_page)``，
未登录跳登录页、非管理员 403。所有处置走 app.ugc 领域函数并 PRG 回原 Tab/页码。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import crud, messaging, ugc
from app.page_common import DbSession, templates

router = APIRouter(tags=["pages"])

# 后台社区审核子 Tab（每个 Tab 只对应一张列表，分页参数统一用 page）。
UG_ADMIN_TABS = (
    "pending_reviews",
    "pending_comments",
    "reports",
    "hidden_reviews",
    "hidden_comments",
)
UG_ADMIN_PAGE_SIZE = 20

# 处置表单可选的禁言时长（天）：0 不禁言、-1 永久。
MUTE_OPTIONS = (
    (0, "不追加禁言"),
    (1, "禁言 1 天"),
    (7, "禁言 7 天"),
    (30, "禁言 30 天"),
    (-1, "永久禁言"),
)
MUTE_VALUES = {days for days, _ in MUTE_OPTIONS}


def _admin_account(request: Request, db: DbSession):
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        return None
    return crud.get_user(db, current_user.id)


def _redirect_back(tab: str, page: int, *, done: str = "", err: str = "") -> RedirectResponse:
    tab = tab if tab in UG_ADMIN_TABS else UG_ADMIN_TABS[0]
    url = f"/manage/ugc?tab={tab}&page={max(1, page)}"
    if done:
        url += f"&done={quote(done)}"
    if err:
        url += f"&err={quote(err)}"
    return RedirectResponse(url, status_code=303)


@router.get("/manage/ugc", response_class=HTMLResponse)
def ugc_admin_page(
    request: Request,
    db: DbSession,
    tab: str = Query(default="pending_reviews", max_length=30),
    page: int = Query(default=1, ge=1),
):
    """社区审核中心：待审评价 / 待审评论 / 待处理举报 / 已隐藏评价 / 已隐藏评论。"""
    if tab not in UG_ADMIN_TABS:
        tab = UG_ADMIN_TABS[0]
    badges = ugc.count_ugc_admin_badges(db)

    items: list = []
    total = 0
    if tab == "pending_reviews":
        total, page, items = ugc.list_moderation_reviews(
            db, ugc.REVIEW_STATUS_PENDING, page=page, page_size=UG_ADMIN_PAGE_SIZE
        )
    elif tab == "hidden_reviews":
        total, page, items = ugc.list_moderation_reviews(
            db, ugc.REVIEW_STATUS_HIDDEN, page=page, page_size=UG_ADMIN_PAGE_SIZE
        )
    elif tab == "pending_comments":
        total, page, items = ugc.list_moderation_comments(
            db, ugc.COMMENT_STATUS_PENDING, page=page, page_size=UG_ADMIN_PAGE_SIZE
        )
    elif tab == "hidden_comments":
        total, page, items = ugc.list_moderation_comments(
            db, ugc.COMMENT_STATUS_HIDDEN, page=page, page_size=UG_ADMIN_PAGE_SIZE
        )
    else:  # reports
        total, page, items = ugc.list_reports_queue(
            db, "pending", page=page, page_size=UG_ADMIN_PAGE_SIZE
        )
    total_pages = max(1, (total + UG_ADMIN_PAGE_SIZE - 1) // UG_ADMIN_PAGE_SIZE)

    return templates.TemplateResponse(
        request=request,
        name="ugc_admin.html",
        context={
            "tab": tab,
            "tabs": UG_ADMIN_TABS,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "items": items,
            "badges": badges,
            "mute_options": MUTE_OPTIONS,
            "review_kind_labels": ugc.REVIEW_KIND_LABELS,
            "review_mod_labels": ugc.REVIEW_MODERATION_LABELS,
            "comment_status_labels": ugc.COMMENT_STATUS_LABELS,
            "report_status_labels": ugc.REPORT_STATUS_LABELS,
            "report_presets": ugc.REPORT_PRESET_REASONS,
            "comment_target_labels": {
                "content": "作品讨论",
                "article": "资讯评论",
                "review": "评价回复",
                "private_message": "私信",
            },
            "message_status_labels": messaging.PM_STATUS_LABELS,
            "done": request.query_params.get("done", ""),
            "err": request.query_params.get("err", ""),
        },
    )


def _parse_mute_days(raw: str) -> int:
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return 0
    return days if days in MUTE_VALUES else 0


@router.post("/manage/ugc/reviews/{review_id}/moderate")
def moderate_review(
    request: Request,
    review_id: int,
    db: DbSession,
    action: str = Form(default=""),
    note: str = Form(default=""),
    mute_days: str = Form(default="0"),
    return_tab: str = Form(default="pending_reviews"),
    return_page: int = Form(default=1),
):
    """处置评价：approve 放行 / hide 隐藏 / delete 删除（可附带禁言作者）。"""
    admin = _admin_account(request, db)
    if admin is None:
        return _redirect_back(return_tab, return_page, err="管理员账号不存在")
    try:
        ugc.moderate_review_record(
            db,
            review_id,
            action=action,
            admin_user=admin,
            note=note,
            mute_days=_parse_mute_days(mute_days),
        )
    except ValueError as exc:
        return _redirect_back(return_tab, return_page, err=str(exc))
    labels = {"approve": "评价已放行公开", "hide": "评价已隐藏", "delete": "评价已删除"}
    return _redirect_back(return_tab, return_page, done=labels.get(action, "已处理"))


@router.post("/manage/ugc/comments/{comment_id}/moderate")
def moderate_comment(
    request: Request,
    comment_id: int,
    db: DbSession,
    action: str = Form(default=""),
    note: str = Form(default=""),
    mute_days: str = Form(default="0"),
    return_tab: str = Form(default="pending_comments"),
    return_page: int = Form(default=1),
):
    """处置评论：approve 放行 / hide 隐藏 / delete 软删除（可附带禁言作者）。"""
    admin = _admin_account(request, db)
    if admin is None:
        return _redirect_back(return_tab, return_page, err="管理员账号不存在")
    try:
        ugc.moderate_comment_record(
            db,
            comment_id,
            action=action,
            admin_user=admin,
            note=note,
            mute_days=_parse_mute_days(mute_days),
        )
    except ValueError as exc:
        return _redirect_back(return_tab, return_page, err=str(exc))
    labels = {"approve": "评论已放行公开", "hide": "评论已隐藏", "delete": "评论已删除"}
    return _redirect_back(return_tab, return_page, done=labels.get(action, "已处理"))


@router.post("/manage/ugc/reports/{report_id}/handle")
def handle_report(
    request: Request,
    report_id: int,
    db: DbSession,
    action: str = Form(default=""),
    note: str = Form(default=""),
    mute_days: str = Form(default="0"),
    return_tab: str = Form(default="reports"),
    return_page: int = Form(default=1),
):
    """处理举报：delete 删除目标 / hide 隐藏目标 / dismiss 驳回举报（可附带禁言作者）。"""
    admin = _admin_account(request, db)
    if admin is None:
        return _redirect_back(return_tab, return_page, err="管理员账号不存在")
    try:
        ugc.handle_report_record(
            db,
            report_id,
            action=action,
            admin_user=admin,
            note=note,
            mute_days=_parse_mute_days(mute_days) if action != "dismiss" else 0,
        )
    except ValueError as exc:
        return _redirect_back(return_tab, return_page, err=str(exc))
    labels = {"delete": "已删除被举报内容", "hide": "已隐藏被举报内容", "dismiss": "已驳回举报"}
    return _redirect_back(return_tab, return_page, done=labels.get(action, "已处理"))
