"""个人空间页面路由：用户信息 / 作品收藏 / 我的评价 / 浏览记录 / 资讯收藏 / 作品申请。

边界与约定：
- 整个模块只要求登录（不限制角色）：路由级挂 ``require_login_page``，
  未登录抛 ``LoginRequired``，由异常处理器 303 跳 ``/login?next=...``，
  普通用户与管理员一视同仁；``_current_account`` 只负责取账号 ORM 对象；
- 收藏、浏览记录、评价与标注全部按 ``user_id`` 查询，只归属当前登录账号，不做任何跨账号展示；
- **收藏与标注同一行**：标注会自动把作品加入收藏；取消收藏只移出名单、不动标注，
  因此收藏 Tab 是主列表；另提供 ``?marked=1`` 找回「已标注但未收藏」的作品，
  避免详情页显示已标注却在空间里找不到；
- 写操作统一 PRG：303 跳回 ``/me``（或来源详情页）并用查询参数回显结果，
  保留当前 Tab / 筛选 / 页码；避免刷新重复提交；
- 页面布局沿用内容平台（base_content.html），个人空间是内容平台的登录用户功能；
- **资料编辑不在这里**：简介 / 性别 / 生日 / 所在地 / 邮箱 / 手机 / 隐私开关都在账号设置
  （/settings/profile、/settings/security、/settings/privacy，见 app/account_pages.py）。
  公开主页是独立的 /users/<username>（见 app/ugc_pages.py）。
"""

from typing import Annotated
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from app import crud, media, ugc
from app.auth import LoginRequired, require_login_page, safe_next_url, safe_return_url
from app.business_pages import CONTENT_TYPE_LABELS
from app.config import settings
from app.page_common import (
    DbSession,
    maybe_enforce_storage_caps,
    render_missing,
    templates,
)

# 路由级守卫：整个个人空间只要求登录（不限制角色）。
# 未登录 -> LoginRequired -> 303 跳 /login?next=...；普通用户与管理员一视同仁。
router = APIRouter(tags=["pages"], dependencies=[Depends(require_login_page)])

# 个人空间各列表共用分页大小（收藏卡片 / 评价 / 浏览记录）。
SPACE_PAGE_SIZE = 10

# Tab 取值：非法值回退到收藏（与首页「宽容忽略」风格一致）。
# 顺序：作品收藏 → 我的评价 → 浏览记录 → 资讯收藏 → 作品申请。
# 「我的评价」包含短评与长评（含审核中/被隐藏的本人评价，带原因回显）。
SPACE_TABS = ("favorites", "reviews", "history", "articles", "submissions")

# 收藏分类展示名：动画用 ACGN 圈惯用的「追番」，其余直接用类型名，
# 避免「追漫 / 追书 / 追游」这类生造词。作为「作品收藏」内的二级筛选展示。
FAVORITE_CATEGORY_LABELS = {
    "anime": "追番",
    "comic": "漫画",
    "game": "游戏",
    "novel": "轻小说",
}

# 收藏 Tab 的状态筛选取值：三个标注值 + 「未标注」（status 列为空）。
STATUS_FILTER_VALUES = (*crud.CONTENT_STATUS_LABELS, crud.STATUS_FILTER_UNMARKED)

# P0+P1 展示与筛选白名单：紧凑视图、每页条数、我的评价二级筛选。
SPACE_VIEW_VALUES = ("card", "compact")
SPACE_PAGE_SIZE_VALUES = (5, 10, 20, 50)
USER_REVIEW_STATUS_VALUES = (
    ugc.REVIEW_STATUS_PUBLISHED,
    ugc.REVIEW_STATUS_PENDING,
    ugc.REVIEW_STATUS_HIDDEN,
)
BATCH_FAVORITE_ACTIONS = ("mark", "unmark", "remove")
BATCH_FAVORITE_LIMIT = 100


def _current_account(request: Request, db: DbSession):
    """取当前登录账号的 ORM 对象。

    登录状态由路由级 ``require_login_page`` 保证；这里只处理
    「会话有效但账号已被删除」的残余情况——同样按未登录处理。
    """
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        raise LoginRequired(next_url=request.url.path)
    account = crud.get_user(db, current_user.id)
    if account is None:
        raise LoginRequired(next_url=request.url.path)
    return account


def _append_query(url: str, key: str, value: str) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{key}={value}"


@router.get("/me", response_class=HTMLResponse)
def space_page(
    request: Request,
    db: DbSession,
    tab: str = Query(default="favorites", max_length=20),
    content_type: str | None = Query(default=None, alias="type", max_length=20),
    status: str | None = Query(default=None, max_length=20),
    sub_status: str | None = Query(default=None, max_length=20),
    marked: bool = Query(default=False),
    q: str = Query(default="", max_length=80),
    sort: str = Query(default="", max_length=20),
    rkind: str = Query(default="", max_length=20),
    rstatus: str = Query(default="", max_length=20),
    htype: str = Query(default="", max_length=20),
    view: str = Query(default="card", max_length=20),
    page_size: int = Query(default=SPACE_PAGE_SIZE, ge=1, le=100),
    page: int = Query(default=1, ge=1),
):
    """个人空间：用户信息 + 收藏 / 我的评价 / 浏览记录 / 资讯收藏 / 作品申请（Tab + 分页）。

    - 收藏 Tab 支持两级筛选：``?type=`` 按内容类型（追番 / 漫画 / 游戏 / 轻小说）、
      ``?status=`` 按标注（看过 / 未看 / 想看，``unmarked`` 为未标注）；
    - ``?marked=1`` 切到「含未收藏的标注」找回视图：列出所有有标注的作品（不再要求
      仍在收藏名单里），让取消收藏后保留的标注在空间里找得到；
    - P1 效率增强：``?q=`` 标题/正文搜索，``?sort=`` 排序，``?rkind=`` / ``?rstatus=``
      我的评价二级筛选，``?htype=`` 浏览记录类型筛选，``?view=compact`` 紧凑视图，
      ``?page_size=`` 每页条数；全部走白名单校验，增删改操作回跳保留当前筛选上下文；
    - 页码越界自动校正到最后一页并重查列表，避免出现「第 99/1 页」的空白页；
    - 每次访问惰性回收当前用户在已删除作品/资讯上的孤儿关系行，保证计数与列表口径一致。
    """
    account = _current_account(request, db)
    if tab not in SPACE_TABS:
        tab = "favorites"

    q = q.strip()[:80]
    if content_type is not None:
        content_type = content_type.strip().lower() or None
        if content_type not in FAVORITE_CATEGORY_LABELS:
            content_type = None
    if status is not None:
        status = status.strip().lower() or None
        if status not in STATUS_FILTER_VALUES:
            status = None
    if sub_status not in crud.SUBMISSION_STATUSES:
        sub_status = None

    sort = sort.strip().lower()
    if tab == "favorites":
        sort = sort if sort in crud.FAVORITE_SORT_VALUES else "recent"
    elif tab == "reviews":
        sort = sort if sort in ugc.USER_REVIEW_SORT_VALUES else "recent"
    else:
        sort = "recent"
    review_kind = (
        rkind.strip().lower() if rkind.strip().lower() in ugc.REVIEW_KINDS else None
    )
    review_status = (
        rstatus.strip().lower()
        if rstatus.strip().lower() in USER_REVIEW_STATUS_VALUES
        else None
    )
    history_type = (
        htype.strip().lower()
        if htype.strip().lower() in FAVORITE_CATEGORY_LABELS
        else None
    )
    compact_view = view.strip().lower() == "compact"
    if page_size not in SPACE_PAGE_SIZE_VALUES:
        page_size = SPACE_PAGE_SIZE

    # 惰性回收孤儿关系行：已删作品/资讯的关系行列表内连接看不到，留着会让计数虚高、
    # 用户想删又点不到。只在个人空间访问时清理当前账号自己的行。
    crud.cleanup_orphan_user_relations(db, account.id)

    def _load_favorites(page_no: int):
        if marked:
            filter_status = status if status in crud.CONTENT_STATUS_LABELS else None
            total, rows = crud.list_marked_contents(
                db,
                account.id,
                page=page_no,
                page_size=page_size,
                content_type=content_type,
                status=filter_status,
                keyword=q or None,
                sort=sort,
            )
        else:
            total, rows = crud.list_favorites(
                db,
                account.id,
                page=page_no,
                page_size=page_size,
                content_type=content_type,
                status=status,
                keyword=q or None,
                sort=sort,
            )
        return total, rows

    favorites_total, favorites = (0, [])
    history_total, history = (0, [])
    articles_total, article_favorites = (0, [])
    reviews_total, my_reviews = (0, [])
    submissions_total, submissions = (0, [])
    target_contents: dict = {}
    sub_status_counts: dict = {}
    unread_results = 0
    submissions_unread = crud.count_unread_reviewed_submissions(db, account.id)

    def _load_active(page_no: int) -> int:
        nonlocal favorites_total, favorites, history_total, history
        nonlocal articles_total, article_favorites, reviews_total, my_reviews
        nonlocal submissions_total, submissions
        nonlocal target_contents, sub_status_counts, unread_results, submissions_unread
        if tab == "favorites":
            favorites_total, favorites = _load_favorites(page_no)
            return favorites_total
        if tab == "reviews":
            reviews_total, _, my_reviews = ugc.list_user_reviews(
                db,
                account.id,
                public_only=False,
                page=page_no,
                page_size=page_size,
                q=q or None,
                kind=review_kind,
                moderation_status=review_status,
                sort=sort,
            )
            return reviews_total
        if tab == "history":
            history_total, history = crud.list_view_history(
                db,
                account.id,
                page=page_no,
                page_size=page_size,
                keyword=q or None,
                content_type=history_type,
            )
            return history_total
        if tab == "articles":
            articles_total, article_favorites = crud.list_article_favorites(
                db, account.id, page=page_no, page_size=page_size
            )
            return articles_total
        # submissions
        submissions_total, submissions = crud.list_content_submissions(
            db,
            user_id=account.id,
            status=sub_status,
            page=page_no,
            page_size=page_size,
        )
        unread_results = submissions_unread
        # 只把本页实际展示出来的已审结行标为已读：筛选「待审核」时不会把没看到的驳回单清掉。
        crud.mark_reviewed_submissions_read(db, account.id, [s.id for s in submissions])
        submissions_unread = crud.count_unread_reviewed_submissions(db, account.id)
        target_contents = {
            item.id: item
            for item in crud.get_contents_by_ids(
                db,
                [
                    s.content_id
                    for s in submissions
                    if s.kind == crud.SUBMISSION_KIND_UPDATE and s.content_id is not None
                ],
            )
        }
        sub_status_counts = {
            st: crud.count_content_submissions(db, user_id=account.id, status=st)
            for st in crud.SUBMISSION_STATUSES
        }
        sub_status_counts["all"] = crud.count_content_submissions(db, user_id=account.id)
        return submissions_total

    # 浏览记录 / 资讯收藏 / 我的评价 / 作品申请不带作品收藏的 type/status 筛选
    if tab in ("history", "articles", "reviews", "submissions"):
        content_type = None
        status = None

    active_total = _load_active(page)
    total_pages = max(1, (active_total + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
        active_total = _load_active(page)

    def space_url(target_tab: str | None = None, *, page_no: int | None = None, **overrides) -> str:
        """生成保留当前筛选上下文的 /me 链接（模板 Tab / 排序 / 分页 / 回跳共用）。"""
        params: dict[str, str] = {}
        target = target_tab or tab
        params["tab"] = target
        if target == "favorites":
            if content_type:
                params["type"] = content_type
            if status:
                params["status"] = status
            if marked:
                params["marked"] = "1"
            if q:
                params["q"] = q
            if sort and sort != "recent":
                params["sort"] = sort
        elif target == "reviews":
            if q:
                params["q"] = q
            if review_kind:
                params["rkind"] = review_kind
            if review_status:
                params["rstatus"] = review_status
            if sort and sort != "recent":
                params["sort"] = sort
        elif target == "history":
            if q:
                params["q"] = q
            if history_type:
                params["htype"] = history_type
        if compact_view:
            params["view"] = "compact"
        if page_size != SPACE_PAGE_SIZE:
            params["page_size"] = str(page_size)
        if page_no is not None and page_no > 1:
            params["page"] = str(page_no)
        for key, value in overrides.items():
            if value is None or value == "":
                params.pop(key, None)
            else:
                params[key] = str(value)
        return "/me?" + urlencode(params) if params else "/me"

    favorite_ids = [item.id for item in favorites]
    favorites_count = crud.count_favorites(db, account.id)
    status_counts = crud.content_status_counts(db, account.id)
    unmarked_count = max(0, favorites_count - sum(status_counts.values()))
    marked_count = crud.count_marked_contents(db, account.id)
    marked_favorites_ids = (
        crud.get_favorited_content_ids(db, account.id, favorite_ids) if marked else set()
    )
    review_status_counts = ugc.count_user_reviews_by_status(db, account.id)
    space_current_url = request.url.path + (
        f"?{request.url.query}" if request.url.query else ""
    )

    return templates.TemplateResponse(
        request=request,
        name="space.html",
        context={
            "account": account,
            "avatar_max_bytes": settings.avatar_upload_max_bytes,
            "avatar_max_mb": round(settings.avatar_upload_max_bytes / (1024 * 1024), 2),
            "bio": (account.bio or "").strip(),
            "tab": tab,
            "page": page,
            "total_pages": total_pages,
            "page_size": page_size,
            "page_size_values": SPACE_PAGE_SIZE_VALUES,
            "q": q,
            "sort": sort,
            "favorite_sort_values": crud.FAVORITE_SORT_VALUES,
            "user_review_sort_values": ugc.USER_REVIEW_SORT_VALUES,
            "review_kind": review_kind,
            "review_status": review_status,
            "review_status_values": USER_REVIEW_STATUS_VALUES,
            "history_type": history_type,
            "compact_view": compact_view,
            "space_url": space_url,
            "space_current_url": space_current_url,
            "batch_action": "/me/favorites/batch",
            "pause_history_action": "/me/pause-view-history",
            "pause_view_history": bool(account.pause_view_history),
            "type_labels": CONTENT_TYPE_LABELS,
            "role_labels": crud.ROLE_LABELS,
            "content_type": content_type,
            "favorite_type_labels": FAVORITE_CATEGORY_LABELS,
            "favorite_type_counts": crud.favorite_type_counts(db, account.id),
            "favorites": favorites,
            "favorites_total": favorites_total,
            "favorites_count": favorites_count,
            "fav_statuses": crud.get_content_statuses(db, account.id, favorite_ids),
            "marked": marked,
            "marked_count": marked_count,
            "marked_favorites_ids": marked_favorites_ids,
            "history": history,
            "history_total": history_total,
            "history_count": crud.count_view_history(db, account.id),
            "article_favorites": article_favorites,
            "articles_total": articles_total,
            "articles_count": crud.count_article_favorites(db, account.id),
            "my_reviews": my_reviews,
            "reviews_total": reviews_total,
            "reviews_count": ugc.count_user_reviews(db, account.id),
            "review_status_counts": review_status_counts,
            "active_mute_label": ugc.active_mute_label(account),
            "review_kind_labels": ugc.REVIEW_KIND_LABELS,
            "review_mod_labels": ugc.REVIEW_MODERATION_LABELS,
            "status": status,
            "status_labels": crud.CONTENT_STATUS_LABELS,
            "status_filter_unmarked": crud.STATUS_FILTER_UNMARKED,
            "status_counts": status_counts,
            "unmarked_count": unmarked_count,
            "submissions": submissions,
            "submissions_total": submissions_total,
            "submissions_count": crud.count_content_submissions(
                db, user_id=account.id
            ),
            "submission_status_labels": crud.SUBMISSION_STATUS_LABELS,
            "submission_kind_labels": crud.SUBMISSION_KIND_LABELS,
            "sub_status": sub_status,
            "sub_status_counts": sub_status_counts,
            "sub_status_values": crud.SUBMISSION_STATUSES,
            "target_contents": target_contents,
            "unread_results": unread_results,
            "submissions_unread": submissions_unread,
        },
    )


@router.post("/me/avatar")
async def upload_avatar(
    request: Request,
    db: DbSession,
    file: Annotated[UploadFile | None, File()] = None,
    return_to: str = Form(default=""),
):
    """上传 / 替换头像：前端已裁剪压缩的小图直接接收，直传原图由服务端裁方缩到 512 WebP；回跳保留来源。"""
    account = _current_account(request, db)
    target = safe_return_url(return_to, "/me")
    if file is None or not file.filename:
        return RedirectResponse(_append_query(target, "avatar_err", "empty"), status_code=303)

    # 多读 1KB 用于判断「是否超限」，避免把超大文件整个读进内存；
    # 读完即关，释放 multipart 落盘的临时文件。
    try:
        data = await file.read(settings.avatar_upload_max_bytes + 1024)
    finally:
        await file.close()
    try:
        new_url = media.save_avatar(data, account.id)
    except media.UploadError as exc:
        return RedirectResponse(
            _append_query(target, "avatar_err", exc.code), status_code=303
        )

    old_url = account.avatar_url
    account.avatar_url = new_url
    db.commit()
    media.remove_avatar_file(old_url)
    maybe_enforce_storage_caps()
    return RedirectResponse(_append_query(target, "avatar", "ok"), status_code=303)


@router.post("/me/avatar/delete")
def delete_avatar(
    request: Request, db: DbSession, return_to: str = Form(default="")
):
    """恢复默认头像（渐变 + 用户名首字），并删除已上传的文件；回跳保留来源 Tab/页码。"""
    account = _current_account(request, db)
    target = safe_return_url(return_to, "/me")
    old_url = account.avatar_url
    account.avatar_url = None
    db.commit()
    media.remove_avatar_file(old_url)
    return RedirectResponse(_append_query(target, "avatar", "removed"), status_code=303)


@router.post("/contents/{content_id}/favorite")
def toggle_favorite(
    request: Request,
    content_id: int,
    db: DbSession,
    next: str = Form(default=""),
):
    """详情页收藏 / 取消收藏（切换）；作品不存在走统一 404。"""
    account = _current_account(request, db)
    if crud.get_content(db, content_id) is None:
        return render_missing(request, "内容", content_id)
    if crud.is_favorite(db, account.id, content_id):
        crud.remove_favorite(db, account.id, content_id)
        result = "removed"
    else:
        crud.add_favorite(db, account.id, content_id)
        result = "added"
    # next 经 safe_next_url 校验（只允许站内相对路径），拼 fav 回参后 303 回跳。
    target = safe_next_url(next) or f"/contents/{content_id}"
    separator = "&" if "?" in target else "?"
    return RedirectResponse(f"{target}{separator}fav={result}", status_code=303)


@router.post("/contents/{content_id}/status")
def set_status(
    request: Request,
    content_id: int,
    db: DbSession,
    status: str = Form(default=""),
    next: str = Form(default=""),
):
    """写作品标注（看过 / 未看 / 想看）：同一作品重复标注为更新，**并自动收藏**。

    详情页与个人空间收藏列表共用；非法标注不抛 500，回跳来源页用
    ``?status_err=1`` 回显。
    """
    account = _current_account(request, db)
    if crud.get_content(db, content_id) is None:
        return render_missing(request, "内容", content_id)
    value = status.strip().lower()
    target = safe_next_url(next) if next else f"/contents/{content_id}"
    separator = "&" if "?" in target else "?"
    try:
        crud.set_content_status(db, account.id, content_id, value)
    except ValueError:
        # 回显用独立参数，避免与收藏 Tab 的 status 筛选参数冲突。
        return RedirectResponse(f"{target}{separator}status_err=1", status_code=303)
    return RedirectResponse(f"{target}{separator}status_ok=1", status_code=303)


@router.post("/contents/{content_id}/status/clear")
def clear_status(
    request: Request,
    content_id: int,
    db: DbSession,
    next: str = Form(default=""),
):
    """清除标注：收藏不受影响（作品留在名单里）；作品不存在走统一 404。"""
    account = _current_account(request, db)
    if crud.get_content(db, content_id) is None:
        return render_missing(request, "内容", content_id)
    target = safe_next_url(next) if next else f"/contents/{content_id}"
    separator = "&" if "?" in target else "?"
    crud.clear_content_status(db, account.id, content_id)
    return RedirectResponse(f"{target}{separator}status_cleared=1", status_code=303)


def _favorite_redirect(
    *,
    return_to: str = "",
    cat: str = "",
    st: str = "",
    marked: str = "",
    q: str = "",
    sort: str = "",
    view: str = "",
    page_size: int = SPACE_PAGE_SIZE,
    page: int = 1,
    extra: dict[str, str] | None = None,
) -> str:
    """写操作回跳地址：优先信任经校验的 return_to（保留全套筛选/排序/视图/页码），
    否则从表单字段重建白名单参数，避免任意外链与参数污染。"""
    params: dict[str, str] = {"tab": "favorites", **(extra or {})}
    if return_to.strip():
        target = safe_return_url(return_to, "/me?tab=favorites")
        # 只沿用 return_to 上的白名单筛选参数，不复用其路径（写操作固定回 /me）
        if "?" in target:
            allowed = {
                "type", "status", "marked", "q", "sort", "view", "page_size", "page",
            }
            for key, value in parse_qsl(target.split("?", 1)[1], keep_blank_values=False):
                if key in allowed and value:
                    params[key] = value
    else:
        category = cat.strip().lower()
        status_filter = st.strip().lower()
        if category in FAVORITE_CATEGORY_LABELS:
            params["type"] = category
        if status_filter in STATUS_FILTER_VALUES:
            params["status"] = status_filter
        if marked.strip().lower() in ("1", "true", "yes"):
            params["marked"] = "1"
        if q.strip():
            params["q"] = q.strip()[:80]
        if sort.strip().lower() in crud.FAVORITE_SORT_VALUES and sort.strip().lower() != "recent":
            params["sort"] = sort.strip().lower()
        if view.strip().lower() == "compact":
            params["view"] = "compact"
        if page_size in SPACE_PAGE_SIZE_VALUES and page_size != SPACE_PAGE_SIZE:
            params["page_size"] = str(page_size)
        if page > 1:
            params["page"] = str(page)
    return "/me?" + urlencode(params) if params else "/me"


@router.post("/me/favorites/{content_id}/remove")
def remove_favorite(
    request: Request,
    content_id: int,
    db: DbSession,
    cat: str = Form(default=""),
    st: str = Form(default=""),
    marked: str = Form(default=""),
    q: str = Form(default=""),
    sort: str = Form(default=""),
    view: str = Form(default=""),
    page_size: int = Form(default=SPACE_PAGE_SIZE),
    page: int = Form(default=1),
    return_to: str = Form(default=""),
):
    """个人空间内取消单条收藏；PRG 回收藏 Tab（保留分类、状态、找回视图、搜索排序与页码）。

    只把作品移出名单，标注保留（见 crud.remove_favorite）。
    """
    account = _current_account(request, db)
    crud.remove_favorite(db, account.id, content_id)
    # 取消收藏不动标注：标注还在就在回显里说明一句，避免用户以为标注没了。
    mark_kept = crud.get_content_status(db, account.id, content_id) is not None
    extra = {"fav_removed": "1"}
    if mark_kept:
        extra["mark"] = "kept"
    target = _favorite_redirect(
        return_to=return_to,
        cat=cat,
        st=st,
        marked=marked,
        q=q,
        sort=sort,
        view=view,
        page_size=page_size,
        page=page,
        extra=extra,
    )
    return RedirectResponse(target, status_code=303)


@router.post("/me/favorites/clear")
def clear_favorites(
    request: Request,
    db: DbSession,
    cat: str = Form(default=""),
    st: str = Form(default=""),
    q: str = Form(default=""),
    return_to: str = Form(default=""),
):
    """清空收藏；带已知分类/标注/关键词筛选时只清空当前筛选范围，回显删除行数。"""
    account = _current_account(request, db)
    category = cat.strip().lower()
    target_type = category if category in FAVORITE_CATEGORY_LABELS else None
    status_filter = st.strip().lower()
    target_status = status_filter if status_filter in STATUS_FILTER_VALUES else None
    keyword = q.strip()[:80] or None
    # 有 return_to 时以其筛选参数为准，确保「清空当前搜索结果」与可见范围一致
    if return_to.strip():
        target = safe_return_url(return_to, "/me?tab=favorites")
        query = dict(parse_qsl(target.split("?", 1)[-1])) if "?" in target else {}
        cat_val = query.get("type", "").strip().lower()
        target_type = cat_val if cat_val in FAVORITE_CATEGORY_LABELS else None
        st_val = query.get("status", "").strip().lower()
        target_status = st_val if st_val in STATUS_FILTER_VALUES else None
        keyword = query.get("q", "").strip()[:80] or None
    removed = crud.clear_favorites(
        db,
        account.id,
        content_type=target_type,
        status=target_status,
        keyword=keyword,
    )
    params = {"tab": "favorites", "fav_cleared": str(removed)}
    for key, value in (
        ("type", target_type),
        ("status", target_status),
        ("q", keyword),
    ):
        if value:
            params[key] = value
    return RedirectResponse("/me?" + urlencode(params), status_code=303)


@router.post("/me/favorites/batch")
def batch_favorite_action(
    request: Request,
    db: DbSession,
    action: str = Form(default=""),
    status: str = Form(default=""),
    content_ids: Annotated[list[int] | None, Form()] = None,
    return_to: str = Form(default=""),
):
    """批量标注 / 清除标注 / 移出收藏：服务端表单，无 JS 也可用。

    选择数上限 BATCH_FAVORITE_LIMIT，全部按当前账号隔离，PRG 回跳保留筛选上下文。
    """
    account = _current_account(request, db)
    action = action.strip().lower()
    ids = list(dict.fromkeys(content_ids or []))[:BATCH_FAVORITE_LIMIT]
    extra: dict[str, str] = {}
    if action not in BATCH_FAVORITE_ACTIONS:
        extra["batch_err"] = "unknown_action"
    elif not ids:
        extra["batch_err"] = "empty_selection"
    else:
        try:
            if action == "mark":
                changed = crud.batch_set_content_status(db, account.id, ids, status.strip().lower())
            elif action == "unmark":
                changed = crud.batch_clear_content_status(db, account.id, ids)
            else:
                changed = crud.batch_remove_favorites(db, account.id, ids)
            extra["batch_ok"] = f"{action}:{changed}"
        except ValueError:
            extra["batch_err"] = "invalid_status"
    target = _favorite_redirect(return_to=return_to, extra=extra)
    return RedirectResponse(target, status_code=303)


@router.post("/me/pause-view-history")
def set_pause_view_history(
    request: Request,
    db: DbSession,
    paused: str = Form(default="0"),
    return_to: str = Form(default=""),
):
    """浏览记录暂停开关：打开后作品详情页不再写入新的浏览记录（归档旧记录不受影响）。"""
    account = _current_account(request, db)
    account.pause_view_history = paused.strip().lower() in ("1", "true", "yes", "on")
    db.commit()
    target = safe_return_url(return_to, "/me?tab=history")
    separator = "&" if "?" in target else "?"
    state = "on" if account.pause_view_history else "off"
    return RedirectResponse(f"{target}{separator}pause_history={state}", status_code=303)


@router.post("/me/article-favorites/{article_id}/remove")
def remove_article_favorite(
    request: Request,
    article_id: int,
    db: DbSession,
    page: int = Form(default=1),
    return_to: str = Form(default=""),
):
    """资讯收藏 Tab 内取消单条；PRG 回本 Tab（保留页码与视图上下文）。"""
    account = _current_account(request, db)
    crud.remove_article_favorite(db, account.id, article_id)
    suffix = f"&page={page}" if page > 1 else ""
    target = safe_return_url(return_to, f"/me?tab=articles{suffix}")
    separator = "&" if "?" in target else "?"
    return RedirectResponse(f"{target}{separator}fav_removed=1", status_code=303)


@router.post("/me/article-favorites/clear")
def clear_article_favorites(request: Request, db: DbSession):
    """清空资讯收藏；回显清除条数（与作品收藏的清空一致）。"""
    account = _current_account(request, db)
    removed = crud.clear_article_favorites(db, account.id)
    return RedirectResponse(f"/me?tab=articles&fav_cleared={removed}", status_code=303)


@router.post("/me/history/{content_id}/remove")
def remove_history_item(
    request: Request,
    content_id: int,
    db: DbSession,
    page: int = Form(default=1),
    return_to: str = Form(default=""),
):
    """删除单条浏览记录；PRG 回浏览记录 Tab（保留页码与筛选）。"""
    account = _current_account(request, db)
    crud.remove_view_history(db, account.id, content_id)
    suffix = f"&page={page}" if page > 1 else ""
    target = safe_return_url(return_to, f"/me?tab=history{suffix}")
    separator = "&" if "?" in target else "?"
    return RedirectResponse(
        f"{target}{separator}history_removed=1", status_code=303
    )


@router.post("/me/history/clear")
def clear_history(request: Request, db: DbSession):
    """清空全部浏览记录；回显删除行数。"""
    account = _current_account(request, db)
    removed = crud.clear_view_history(db, account.id)
    return RedirectResponse(f"/me?tab=history&history_cleared={removed}", status_code=303)
