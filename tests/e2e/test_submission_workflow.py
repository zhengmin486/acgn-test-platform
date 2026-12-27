"""作品投稿与管理员审核完整业务流 E2E 测试。

覆盖：
1. 普通用户通过 `/submit` 提交新作品 → 跳至 `/me?tab=submissions&submitted=create` 提取申请 ID →
   查看 `/submissions/{id}` 待审核态 → 管理员审核通过 → 出现在 `/contents`。
2. 普通用户提交漫画作品（`comic`）→ 管理员填写驳回原因驳回 → 列表流转至 `rejected` 且详情页可见驳回说明。
3. 后台批量驳回表单 JS 同步验证：多选后提交 `#bulk-reject` 会动态同步选中 ID。
"""

from __future__ import annotations

import uuid

from playwright.sync_api import Page, expect

from tests.e2e.pages import (
    AdminSubmissionsPage,
    ContentsPage,
    SubmissionDetailPage,
    SubmissionFormPage,
)


def _unique_title(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_user_submit_then_admin_approve_appears_in_contents(
    user_page: Page,
    admin_page: Page,
    live_server: str,
) -> None:
    title = _unique_title("E2E投稿通过")
    form_page = SubmissionFormPage(user_page, live_server)
    form_page.open()
    submission_id = form_page.submit_new_work(
        title=title,
        summary="E2E 自动化验证：投稿 → 审核通过 → 公共列表检索。",
        content_type="anime",
        year="2026",
        media="TV",
        episodes="12",
        reason="E2E 流程测试数据",
        tags="E2E测试",
    )
    assert submission_id is not None, f"提交后未在 /me?tab=submissions 找到申请链接，当前 URL：{user_page.url}"
    expect(user_page.locator(".alert.alert-success")).to_contain_text("新增作品申请已提交")

    user_detail = SubmissionDetailPage(user_page, live_server)
    user_detail.open(submission_id)
    expect(user_detail.heading).to_contain_text(f"作品申请 #{submission_id}")
    expect(user_page.locator(".badge", has_text="待审核").first).to_be_visible()

    admin_list = AdminSubmissionsPage(admin_page, live_server)
    admin_list.open(status="pending")
    expect(admin_list.detail_link_by_id(submission_id)).to_be_visible()
    admin_list.detail_link_by_id(submission_id).click()

    admin_detail = SubmissionDetailPage(admin_page, live_server)
    admin_detail.approve(note="E2E 审核通过")
    expect(admin_detail.success_alert).to_contain_text("本次新处理 1 条作品申请")
    admin_list.open(status="approved")
    expect(admin_list.detail_link_by_id(submission_id)).to_be_visible()

    contents_page = ContentsPage(user_page, live_server)
    contents_page.open()
    contents_page.search_desktop(title)
    expect(user_page.locator("body")).to_contain_text(title)


def test_user_submit_then_admin_reject_with_note(
    user_page: Page,
    admin_page: Page,
    live_server: str,
) -> None:
    title = _unique_title("E2E投稿驳回")
    reject_note = f"资料不完整-{uuid.uuid4().hex[:6]}"

    form_page = SubmissionFormPage(user_page, live_server)
    form_page.open()
    submission_id = form_page.submit_new_work(
        title=title,
        summary="E2E 自动化验证：管理员驳回并留存审核说明。",
        content_type="comic",
    )
    assert submission_id is not None, f"提交后未在 /me?tab=submissions 找到申请链接，当前 URL：{user_page.url}"

    admin_list = AdminSubmissionsPage(admin_page, live_server)
    admin_list.open(status="pending")
    expect(admin_list.detail_link_by_id(submission_id)).to_be_visible()
    admin_list.reject_single(submission_id, note=reject_note)
    expect(admin_list.success_alert).to_be_visible()

    admin_list.open(status="rejected")
    expect(admin_list.detail_link_by_id(submission_id)).to_be_visible()

    user_detail = SubmissionDetailPage(user_page, live_server)
    user_detail.open(submission_id)
    expect(user_page.get_by_text(reject_note)).to_be_visible()


def test_bulk_reject_syncs_selected_ids(
    user_page: Page,
    admin_page: Page,
    live_server: str,
) -> None:
    form_page = SubmissionFormPage(user_page, live_server)
    submission_ids: list[int] = []
    for index in (1, 2):
        form_page.open()
        sid = form_page.submit_new_work(
            title=_unique_title(f"E2E批量驳回{index}"),
            summary="用于验证 #bulk-reject 多选隐藏域同步。",
            content_type="novel",
        )
        assert sid is not None, f"第 {index} 条投稿未在 /me?tab=submissions 找到申请链接，URL：{user_page.url}"
        submission_ids.append(sid)

    admin_list = AdminSubmissionsPage(admin_page, live_server)
    admin_list.open(status="pending")
    for sid in submission_ids:
        cb = admin_list.checkbox_by_submission_id(sid)
        expect(cb).to_be_visible()
        cb.check()

    expect(admin_list.bulk_reject_button).to_be_enabled()
    admin_list.bulk_reject_note.fill("E2E 批量驳回同步验证")
    admin_list.bulk_reject_button.click()
    admin_list.confirm_action()
    admin_page.wait_for_load_state("domcontentloaded")
    expect(admin_list.success_alert).to_be_visible()
    expect(admin_list.success_alert).to_contain_text("本次新处理 2 条作品申请")

    admin_list.open(status="rejected")
    for sid in submission_ids:
        expect(admin_list.detail_link_by_id(sid)).to_be_visible()
