"""作品申请页面路由：登录用户提交新增 / 修改提案，查看详情、撤回或基于原稿重提。

边界与约定：
- 路由级 require_login_page：未登录 303 跳 /login?next=...，普通用户与管理员一视同仁；
- 提交只写 content_submissions，不改 contents；审核通过后才落业务数据；
- 修改申请按「基线 + 用户改动」记录变更：客观字段留空表示保持原值，勾选「清空」
  才把字段设为未指定，杜绝把别人刚改的值用旧快照盖回去；
- 评分不在申请范围内：由外部数据源（Bangumi 等）维护，表单不接收评分；
- 写操作统一 PRG：成功 303 跳个人空间「作品申请」Tab，失败回到表单并回显原因；
- 详情页 /submissions/{id} 对「提交人本人」和「staff（管理员 / 站长）」开放，
  其余人一律按 404 处理，不暴露别人的申请内容。
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import UploadFile

from app import crud, media
from app.auth import LoginRequired, require_login_page
from app.business_pages import CONTENT_TYPE_LABELS
from app.config import settings
from app.page_common import (
    DbSession,
    maybe_enforce_storage_caps,
    render_missing,
    templates,
)

router = APIRouter(tags=["pages"], dependencies=[Depends(require_login_page)])

SUBMISSION_REDIRECT = "/me?tab=submissions"

EXTRA_FIELDS = ("year", "media", "episodes", "source_material")


def _current_user(request: Request):
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        raise LoginRequired(next_url=request.url.path)
    return current_user


def _uid(request: Request) -> int:
    return _current_user(request).id


def _is_staff(request: Request) -> bool:
    return bool(getattr(_current_user(request), "is_staff", False))


def _form_values(form=None, content=None, source=None) -> dict:
    """表单初值 / 回填值。

    - 修改作品时四个客观字段默认留空（placeholder 显示当前值），与「留空不改」语义一致；
    - source 为基于历史申请重提：从该申请的提案值恢复全部输入与勾选状态。
    """
    clear_flags = {f"clear_{name}": False for name in EXTRA_FIELDS}
    values = {
        "title": "",
        "type": "anime",
        "summary": "",
        "reason": "",
        "source_url": "",
        "tags": "",
        **{name: "" for name in EXTRA_FIELDS},
        **clear_flags,
    }
    if form is not None:
        values.update(
            {
                "title": str(form.get("title", "")),
                "type": str(form.get("type", "")),
                "summary": str(form.get("summary", "")),
                "reason": str(form.get("reason", "") or ""),
                "source_url": str(form.get("source_url", "") or ""),
                "tags": str(form.get("tags", "") or ""),
            }
        )
        for name in EXTRA_FIELDS:
            values[name] = str(form.get(name, "") or "")
            values[f"clear_{name}"] = form.get(f"clear_{name}") is not None
        return values
    if source is not None:
        values.update(
            {
                "title": source.title,
                "type": source.content_type,
                "summary": source.summary,
                "year": "" if source.year is None else str(source.year),
                "media": source.media or "",
                "episodes": "" if source.episodes is None else str(source.episodes),
                "source_material": source.source_material or "",
                "reason": source.reason or "",
                "source_url": source.source_url or "",
                "tags": ", ".join(source.tags or []),
            }
        )
        clears = set(source.clear_fields or [])
        for name in EXTRA_FIELDS:
            values[f"clear_{name}"] = name in clears
        return values
    if content is not None:
        return {
            **values,
            "title": content.title,
            "type": content.type,
            "summary": content.summary,
        }
    return values


def _render_form(
    request,
    *,
    mode,
    values,
    content_id=None,
    content=None,
    error=None,
    source_submission=None,
    my_pending=None,
):
    return templates.TemplateResponse(
        request=request,
        name="submission_form.html",
        context={
            "mode": mode,
            "values": values,
            "content_id": content_id,
            "content": content,
            "error": error,
            "source_submission": source_submission,
            "my_pending": my_pending or [],
            "type_labels": CONTENT_TYPE_LABELS,
            "media_choices": crud.SUBMISSION_MEDIA_CHOICES,
            "source_material_choices": crud.SUBMISSION_SOURCE_MATERIAL_CHOICES,
            "max_reason": crud.SUBMISSION_MAX_REASON,
            "max_tag_input": crud.SUBMISSION_MAX_TAG_INPUT,
            "tag_max_count": crud.SUBMISSION_TAG_MAX_COUNT,
            "cover_max_mb": max(1, settings.cover_upload_max_bytes // (1024 * 1024)),
        },
        status_code=400 if error else 200,
    )


async def _save_cover_from_form(form, key_hint: int) -> tuple[str | None, str | None]:
    """读取并校验封面文件；返回 (站内封面 URL, 错误信息)。未选择文件返回 (None, None)。

    这里先落盘暂存，随后 crud.submit_content 若因字段或防刷校验抛 ValueError，
    由调用方删除暂存文件，保证校验失败不遗留孤儿图片。
    """
    upload = form.get("cover")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return None, None
    try:
        data = await upload.read(settings.cover_upload_max_bytes + 1024)
    finally:
        await upload.close()
    try:
        return media.save_upload(data, key_hint), None
    except media.UploadError as exc:
        return None, f"封面图片上传失败：{exc}"


async def _handle_form_post(
    request: Request,
    db: DbSession,
    *,
    mode: str,
    content_id: int | None = None,
    content=None,
):
    uid = _uid(request)
    form = await request.form()
    values = _form_values(form)
    clear_fields = [name for name in EXTRA_FIELDS if values[f"clear_{name}"]]

    cover_url, cover_error = await _save_cover_from_form(form, content_id or uid)
    if cover_error:
        values["cover_failed"] = True
        return _render_form(
            request,
            mode=mode,
            values=values,
            content_id=content_id,
            content=content,
            error=cover_error,
        )

    kind = (
        crud.SUBMISSION_KIND_UPDATE if mode == "update" else crud.SUBMISSION_KIND_CREATE
    )
    try:
        crud.submit_content(
            db,
            uid,
            kind,
            values["title"],
            values["type"],
            values["summary"],
            content_id=content_id,
            year=values["year"],
            media=values["media"],
            episodes=values["episodes"],
            source_material=values["source_material"],
            clear_fields=clear_fields,
            reason=values["reason"],
            source_url=values["source_url"],
            tags=values["tags"],
            cover_image_url=cover_url,
        )
    except ValueError as exc:
        # 字段 / 防刷校验没过：把刚才暂存的封面清掉，避免堆积废图。
        if cover_url:
            media.remove_cover_file(cover_url)
        values["cover_failed"] = bool(cover_url)
        return _render_form(
            request,
            mode=mode,
            values=values,
            content_id=content_id,
            content=content,
            error=str(exc),
        )
    if cover_url:
        maybe_enforce_storage_caps()
    return RedirectResponse(f"{SUBMISSION_REDIRECT}&submitted={mode}", status_code=303)


def _owned_source_submission(
    db: DbSession,
    from_id: int | None,
    uid: int,
    *,
    kind: str,
    content_id: int | None = None,
):
    """取「基于某条历史申请重提」的原稿：必须本人所有且类型 / 目标作品对得上。"""
    if from_id is None:
        return None
    row = crud.get_content_submission(db, from_id)
    if row is None or row.user_id != uid or row.kind != kind:
        return None
    if kind == crud.SUBMISSION_KIND_UPDATE and row.content_id != content_id:
        return None
    return row


@router.get("/submit", response_class=HTMLResponse)
def submit_page(request: Request, db: DbSession, from_id: int | None = None):
    """新增作品申请表单；支持 ?from_id=<申请id> 基于本人历史原稿重提。"""
    source = _owned_source_submission(
        db, from_id, _uid(request), kind=crud.SUBMISSION_KIND_CREATE
    )
    return _render_form(
        request,
        mode="create",
        values=_form_values(source=source) if source else _form_values(),
        source_submission=source,
    )


@router.post("/submit", response_class=HTMLResponse)
async def submit_new(request: Request, db: DbSession):
    """提交新增作品申请；校验失败回填表单并给 400。"""
    return await _handle_form_post(request, db, mode="create")


@router.get("/contents/{content_id}/edit", response_class=HTMLResponse)
def edit_page(
    request: Request, content_id: int, db: DbSession, from_id: int | None = None
):
    """修改作品申请表单：标题 / 类型 / 简介预填当前值，客观字段留空表示不改。"""
    content = crud.get_content(db, content_id)
    if content is None:
        return render_missing(request, "内容", content_id)
    uid = _uid(request)
    source = _owned_source_submission(
        db,
        from_id,
        uid,
        kind=crud.SUBMISSION_KIND_UPDATE,
        content_id=content_id,
    )
    _, my_pending = crud.list_content_submissions(
        db,
        user_id=uid,
        status=crud.SUBMISSION_STATUS_PENDING,
        content_id=content_id,
        kind=crud.SUBMISSION_KIND_UPDATE,
        page=1,
        page_size=5,
    )
    return _render_form(
        request,
        mode="update",
        values=_form_values(source=source) if source else _form_values(content=content),
        content_id=content_id,
        content=content,
        source_submission=source,
        my_pending=my_pending,
    )


@router.post("/contents/{content_id}/edit", response_class=HTMLResponse)
async def edit_submit(request: Request, content_id: int, db: DbSession):
    """提交修改作品申请；目标作品不存在走统一 404。"""
    content = crud.get_content(db, content_id)
    if content is None:
        return render_missing(request, "内容", content_id)
    return await _handle_form_post(
        request, db, mode="update", content_id=content_id, content=content
    )


@router.post("/me/submissions/{submission_id}/withdraw")
def withdraw_submission(submission_id: int, request: Request, db: DbSession):
    """撤回本人待审核的申请；撤回后可基于原稿重新编辑再提交。"""
    _, error = crud.withdraw_content_submission(db, submission_id, _uid(request))
    target = "/me?tab=submissions&withdraw=ok" if error is None else "/me?tab=submissions&withdraw_err=1"
    return RedirectResponse(target, status_code=303)


@router.get("/submissions/{submission_id}", response_class=HTMLResponse)
def submission_detail_page(
    request: Request,
    submission_id: int,
    db: DbSession,
    decided: str = "",
    reason: str = "",
    bound: str = "",
    bind_err: str = "",
):
    """申请详情：本人与 staff 可看完整提案、对比与审核结果；staff 在此处理审核。

    修改申请展示「提交时基线 / 当前线上 / 提案值」与冲突项单选，避免管理员只能
    看截断片段盲审；列表页的快速通过遇到冲突也会回到这里确认。
    """
    row = crud.get_content_submission(db, submission_id)
    if row is None:
        return render_missing(request, "作品申请", submission_id)
    uid = _uid(request)
    is_staff = _is_staff(request)
    if row.user_id != uid and not is_staff:
        return render_missing(request, "作品申请", submission_id)

    target = (
        crud.get_content(db, row.content_id)
        if row.kind == crud.SUBMISSION_KIND_UPDATE and row.content_id is not None
        else None
    )
    applied = (
        crud.get_content(db, row.applied_content_id)
        if row.applied_content_id is not None
        else None
    )
    diff = (
        crud.submission_diff(row, target, type_labels=CONTENT_TYPE_LABELS)
        if row.kind == crud.SUBMISSION_KIND_UPDATE
        else []
    )
    conflicts = crud.submission_conflicts(row, target) if row.status == crud.SUBMISSION_STATUS_PENDING else []
    conflict_labels = "、".join(d["label"] for d in diff if d["field"] in conflicts)

    other_pending: list = []
    if row.status == crud.SUBMISSION_STATUS_PENDING and row.kind == crud.SUBMISSION_KIND_UPDATE and row.content_id is not None:
        _, pending_rows = crud.list_content_submissions(
            db,
            status=crud.SUBMISSION_STATUS_PENDING,
            content_id=row.content_id,
            kind=crud.SUBMISSION_KIND_UPDATE,
            page=1,
            page_size=20,
        )
        other_pending = [item for item in pending_rows if item.id != row.id]

    ids_for_names = [row.user_id, row.reviewer_id, *[item.user_id for item in other_pending]]
    usernames = crud.get_usernames_by_ids(db, [i for i in ids_for_names if i])

    # 通过前预检同名：create 撞任何已有作品、update 改名撞「别的」作品时提前提示管理员。
    duplicate_target = None
    if row.kind == crud.SUBMISSION_KIND_CREATE or (
        row.kind == crud.SUBMISSION_KIND_UPDATE
        and target is not None
        and row.title != target.title
    ):
        found = crud.find_content_by_title(db, row.title)
        if found is not None and (target is None or found.id != target.id):
            duplicate_target = found

    return templates.TemplateResponse(
        request=request,
        name="submission_detail.html",
        context={
            "submission": row,
            "target": target,
            "applied": applied,
            "title_duplicate": duplicate_target,
            "bind_target": applied or target,
            "is_staff": is_staff,
            "is_owner": row.user_id == uid,
            "diff": diff,
            "conflicts": conflicts,
            "conflict_labels": conflict_labels,
            "other_pending": other_pending,
            "usernames": usernames,
            "suggest_bangumi_id": crud.parse_bangumi_subject_id(row.source_url),
            "status_labels": crud.SUBMISSION_STATUS_LABELS,
            "kind_labels": crud.SUBMISSION_KIND_LABELS,
            "type_labels": CONTENT_TYPE_LABELS,
            "decided": decided,
            "reason": reason,
            "bound": bound,
            "bind_err": bind_err,
        },
    )
