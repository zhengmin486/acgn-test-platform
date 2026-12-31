"""消息中心与一对一私信页面路由。

分两个 router：
- ``router``：HTML 页面与表单，路由级 ``require_login_page``（未登录 303 跳登录并带 next），
  写操作全部 PRG 303 回原页并用查询参数回显结果；
- ``api_router``：轻量轮询 JSON 接口（未登录返回 401 JSON，不返回 HTML 重定向页）。

私信与通知的权限、去重、陌生人首信限制、黑名单与风控集中在 ``app/messaging.py``，
这里只做参数解析、会话归属校验与模板上下文组装。
"""

from __future__ import annotations

import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import crud, messaging, ugc
from app.auth import (
    LoginRequired,
    get_current_user,
    require_login_page,
    safe_return_url,
)
from app.config import settings
from app.models import PrivateMessage
from app.page_common import DbSession, render_missing, templates

router = APIRouter(tags=["pages"], dependencies=[Depends(require_login_page)])
api_router = APIRouter(tags=["messages-api"])

MESSAGE_PAGE_SIZE = 20
CHAT_PAGE_SIZE = 40

MESSAGE_FLASH = {
    "cleared": ("success", "已在我的列表中清空该会话历史，对方仍保留记录；对方再发消息时会重新出现。"),
}

NOTIFICATION_FILTER_LABELS = {
    "all": "全部",
    "unread": "未读",
    "reply": "回复",
    "vote": "点赞",
    "system": "审核·系统",
}


def _current_account(request: Request, db: DbSession):
    current_user = getattr(request.state, "current_user", None)
    if current_user is None:
        raise LoginRequired(next_url=request.url.path)
    account = crud.get_user(db, current_user.id)
    if account is None:
        raise LoginRequired(next_url=request.url.path)
    return account


def _with_flash(url: str, key: str, value) -> str:
    base, sep, fragment = url.partition("#")
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}{key}={quote(str(value), safe='')}{sep}{fragment}"


def _with_message(url: str, level: str, text: str) -> str:
    key = "msg_ok" if level == "ok" else "msg_err"
    return _with_flash(url, key, text)


# ---------- 消息中心（通知 + 私信收件箱） ----------


@router.get("/messages", response_class=HTMLResponse)
def messages_page(
    request: Request,
    db: DbSession,
    tab: str = Query(default="notifications", max_length=20),
    filter: str = Query(default="all", max_length=20),
    page: int = Query(default=1, ge=1),
    msg_ok: str = Query(default="", max_length=200),
    msg_err: str = Query(default="", max_length=200),
    report_ok: str = Query(default="", max_length=10),
    report_err: str = Query(default="", max_length=200),
):
    account = _current_account(request, db)
    if tab not in ("notifications", "direct"):
        tab = "notifications"
    unread = messaging.unread_summary(db, account.id)

    context: dict = {
        "tab": tab,
        "unread": unread,
        "msg_ok": msg_ok,
        "msg_err": msg_err,
        "report_ok": report_ok,
        "report_err": report_err,
        "filter_labels": NOTIFICATION_FILTER_LABELS,
        "notification_filter": filter if filter in messaging.NOTIFICATION_FILTERS else "all",
    }
    if tab == "notifications":
        total, cur_page, total_pages, items = messaging.list_notifications(
            db,
            account.id,
            filter_key=context["notification_filter"],
            page=page,
            page_size=MESSAGE_PAGE_SIZE,
        )
        context.update(
            {
                "items": items,
                "total": total,
                "page": cur_page,
                "total_pages": total_pages,
            }
        )
        return templates.TemplateResponse(request, "messages.html", context)

    total, cur_page, total_pages, items = messaging.list_conversations(
        db, account.id, page=page, page_size=MESSAGE_PAGE_SIZE
    )
    context.update(
        {
            "convs": items,
            "total": total,
            "page": cur_page,
            "total_pages": total_pages,
        }
    )
    return templates.TemplateResponse(request, "messages.html", context)


@router.post("/messages/conversations")
def open_conversation(
    request: Request,
    db: DbSession,
    username: str = Form(default=""),
):
    account = _current_account(request, db)
    clean = (username or "").strip()
    peer = crud.get_user_by_username(db, clean) if clean else None
    if peer is None:
        return RedirectResponse(
            _with_message("/messages?tab=direct", "err", f"找不到用户「{clean or '（空）'}」"),
            status_code=303,
        )
    if peer.id == account.id:
        return RedirectResponse(
            _with_message("/messages?tab=direct", "err", "不能给自己发私信"),
            status_code=303,
        )
    return RedirectResponse(f"/messages/with/{quote(peer.username, safe='')}", status_code=303)


# ---------- 私信会话页 ----------


def _render_chat(
    request: Request,
    db: DbSession,
    account,
    peer,
    conv,
    *,
    page: int | None,
    msg_ok: str = "",
    msg_err: str = "",
):
    if conv is not None:
        messaging.mark_conversation_read(db, conv, account.id)
    total, cur_page, total_pages, messages = messaging.list_conversation_messages(
        db, conv, account.id, page=page, page_size=CHAT_PAGE_SIZE
    ) if conv is not None else (0, 1, 1, [])

    can_send, cannot_reason = messaging.check_message_permission(db, account, peer, conv)
    last_id = max(
        [(conv.last_message_id if conv and conv.last_message_id else 0)]
        + [m["id"] for m in messages]
    )
    peer_username = peer.username if peer else ""
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "peer": peer,
            "peer_username": peer_username,
            "peer_profile_url": f"/users/{quote(peer_username, safe='')}",
            "conv": conv,
            "messages": messages,
            "total": total,
            "page": cur_page,
            "total_pages": total_pages,
            "is_latest_page": cur_page >= total_pages,
            "last_id": last_id,
            "can_send": can_send,
            "cannot_reason": cannot_reason,
            "private_messages_enabled": settings.private_messages_enabled,
            "i_blocked": bool(peer and messaging.is_blocked_by_me(db, account.id, peer.id)),
            "client_request_id": uuid.uuid4().hex,
            "msg_ok": msg_ok or ("已发送。" if request.query_params.get("sent") == "1" else ""),
            "msg_err": msg_err,
            "report_ok": request.query_params.get("report_ok", ""),
            "report_err": request.query_params.get("report_err", ""),
            "report_presets": ugc.REPORT_PRESET_REASONS,
            "withdraw_hours": messaging.WITHDRAW_WINDOW_HOURS,
        },
    )


@router.get("/messages/c/{conversation_id}", response_class=HTMLResponse)
def conversation_by_id_page(
    request: Request,
    conversation_id: int,
    db: DbSession,
    page: int = Query(default=0, ge=0),
):
    account = _current_account(request, db)
    conv = messaging.get_participant_conversation(db, conversation_id, account.id)
    if conv is None:
        return render_missing(request, "私信会话", conversation_id, reason="会话不存在，或你不在该会话成员中。")
    peer = crud.get_user(db, messaging.peer_id_for(conv, account.id))
    return _render_chat(request, db, account, peer, conv, page=page or None)


@router.get("/messages/with/{username}", response_class=HTMLResponse)
def conversation_with_username_page(
    request: Request,
    username: str,
    db: DbSession,
):
    account = _current_account(request, db)
    peer = crud.get_user_by_username(db, username)
    if peer is None:
        return render_missing(request, "用户", username)
    if peer.id == account.id:
        return RedirectResponse(
            _with_message("/messages?tab=direct", "err", "不能给自己发私信"), status_code=303
        )
    conv = messaging.find_conversation(db, account.id, peer.id)
    if conv is not None and conv.last_message_id:
        return RedirectResponse(f"/messages/c/{conv.id}", status_code=303)
    return _render_chat(request, db, account, peer, conv, page=None)


@router.post("/messages/send")
def send_message_form(
    request: Request,
    db: DbSession,
    recipient_username: str = Form(default=""),
    body: str = Form(default=""),
    client_request_id: str = Form(default=""),
):
    account = _current_account(request, db)
    clean_name = (recipient_username or "").strip()
    peer = crud.get_user_by_username(db, clean_name) if clean_name else None
    if peer is None:
        return RedirectResponse(
            _with_message("/messages?tab=direct", "err", "接收人不存在，请重新填写用户名"),
            status_code=303,
        )
    try:
        conv, _row, _created = messaging.send_private_message(
            db,
            account,
            peer,
            body=body,
            client_request_id=client_request_id or None,
        )
    except ValueError as exc:
        conv = messaging.find_conversation(db, account.id, peer.id)
        target = (
            f"/messages/c/{conv.id}" if conv and conv.last_message_id
            else f"/messages/with/{quote(peer.username, safe='')}"
        )
        return RedirectResponse(_with_message(target, "err", str(exc)), status_code=303)
    return RedirectResponse(f"/messages/c/{conv.id}?sent=1", status_code=303)


@router.post("/messages/messages/{message_id}/withdraw")
def withdraw_message_form(
    request: Request,
    message_id: int,
    db: DbSession,
):
    account = _current_account(request, db)
    msg = db.get(PrivateMessage, message_id)
    fallback_conv_id = msg.conversation_id if msg else None
    try:
        conv_id = messaging.withdraw_private_message(db, message_id, account)
    except ValueError as exc:
        fallback = (
            f"/messages/c/{fallback_conv_id}" if fallback_conv_id else "/messages?tab=direct"
        )
        return RedirectResponse(_with_message(fallback, "err", str(exc)), status_code=303)
    return RedirectResponse(f"/messages/c/{conv_id}", status_code=303)


@router.post("/messages/c/{conversation_id}/clear")
def clear_conversation_form(
    request: Request,
    conversation_id: int,
    db: DbSession,
):
    account = _current_account(request, db)
    conv = messaging.get_participant_conversation(db, conversation_id, account.id)
    if conv is None:
        return render_missing(request, "私信会话", conversation_id)
    messaging.clear_conversation_for_me(db, conv, account.id)
    return RedirectResponse(
        _with_message("/messages?tab=direct", "ok", MESSAGE_FLASH["cleared"][1]),
        status_code=303,
    )


# ---------- 拉黑 / 解除拉黑 ----------


@router.post("/messages/blocks/block")
def block_user_form(
    request: Request,
    db: DbSession,
    username: str = Form(default=""),
    next: str = Form(default=""),
):
    account = _current_account(request, db)
    target_url = safe_return_url(next, "/settings/privacy")
    peer = crud.get_user_by_username(db, (username or "").strip())
    if peer is None:
        return RedirectResponse(_with_flash(target_url, "block_err", "要拉黑的用户不存在"), status_code=303)
    try:
        messaging.block_user(db, account, peer)
    except ValueError as exc:
        return RedirectResponse(_with_flash(target_url, "block_err", str(exc)), status_code=303)
    return RedirectResponse(_with_flash(target_url, "block_ok", "1"), status_code=303)


@router.post("/messages/blocks/unblock")
def unblock_user_form(
    request: Request,
    db: DbSession,
    username: str = Form(default=""),
    next: str = Form(default=""),
):
    account = _current_account(request, db)
    target_url = safe_return_url(next, "/settings/privacy")
    peer = crud.get_user_by_username(db, (username or "").strip())
    if peer is not None:
        messaging.unblock_user(db, account.id, peer.id)
    return RedirectResponse(_with_flash(target_url, "unblock_ok", "1"), status_code=303)


# ---------- 通知已读 ----------


@router.get("/messages/notifications/{notification_id}/open")
def open_notification_route(
    notification_id: int,
    request: Request,
    db: DbSession,
):
    account = _current_account(request, db)
    link = messaging.open_notification(db, notification_id, account.id)
    return RedirectResponse(link or "/messages", status_code=303)


@router.post("/messages/notifications/read-all")
def read_all_notifications_route(
    request: Request,
    db: DbSession,
    filter: str = Form(default="all"),
):
    account = _current_account(request, db)
    messaging.mark_all_notifications_read(db, account.id)
    safe_filter = filter if filter in messaging.NOTIFICATION_FILTERS else "all"
    return RedirectResponse(
        _with_message(f"/messages?tab=notifications&filter={safe_filter}", "ok", "已全部标为已读。"),
        status_code=303,
    )


# ---------- 轻量轮询 JSON 接口 ----------


def _api_account(request: Request, db: DbSession):
    current_user = get_current_user(request, db)
    if current_user is None:
        raise HTTPException(status_code=401, detail="需要登录后才能访问消息接口")
    account = crud.get_user(db, current_user.id)
    if account is None:
        raise HTTPException(status_code=401, detail="账号不存在或已注销")
    return account


@api_router.get("/api/messages/unread")
def unread_json(request: Request, db: DbSession):
    account = _api_account(request, db)
    return JSONResponse({"ok": True, **messaging.unread_summary(db, account.id)})


@api_router.get("/api/messages/conversations/{conversation_id}/sync")
def sync_conversation_json(
    conversation_id: int,
    request: Request,
    db: DbSession,
    after_id: int = Query(default=0, ge=0),
):
    account = _api_account(request, db)
    conv = messaging.get_participant_conversation(db, conversation_id, account.id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    data = messaging.sync_conversation_after(db, conv, account.id, after_id)
    return JSONResponse({"ok": True, **data})
