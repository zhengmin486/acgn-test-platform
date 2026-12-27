"""UGC 社区评价、评论区互动与后台审核中心 E2E 测试。"""

from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import LiveServerInfo, seed_disposable_content
from tests.e2e.pages import CommentsSection, ContentUgcSection, DetailPage, UgcAdminPage


def test_content_short_review_and_score_flow(
    user_page: Page,
    live_server: str,
    live_server_info: LiveServerInfo,
) -> None:
    content_id = seed_disposable_content(
        live_server_info.db_path,
        title=f"E2E短评作品-{uuid.uuid4().hex[:8]}",
    )
    review_body = f"E2E 短评内容验证 {uuid.uuid4().hex[:8]}"

    detail = DetailPage(user_page, live_server)
    detail.open(content_id)

    ugc = ContentUgcSection(user_page, live_server)
    if not ugc.is_enabled():
        pytest.skip("当前环境未开启社区评价功能（ugc_enabled=false）")

    ugc.post_short_review(body=review_body, score="9")
    expect(ugc.alerts.first).to_be_visible()
    alert_text = ugc.alerts.first.inner_text()
    assert any(
        hint in alert_text for hint in ("评价已发布", "评价已提交", "审核通过后对外公开")
    ), f"未预期的评价提示：{alert_text}"

    user_page.reload()
    expect(ugc.root).to_contain_text(review_body)


def test_comment_post_reply_and_delete_flow(
    user_page: Page,
    admin_page: Page,
    live_server: str,
    live_server_info: LiveServerInfo,
) -> None:
    content_id = seed_disposable_content(
        live_server_info.db_path,
        title=f"E2E评论作品-{uuid.uuid4().hex[:8]}",
    )
    root_text = f"E2E 根评论 {uuid.uuid4().hex[:8]}"
    reply_text = f"E2E 管理员回复 {uuid.uuid4().hex[:8]}"

    detail = DetailPage(user_page, live_server)
    detail.open(content_id)

    comments = CommentsSection(user_page, live_server, anchor="comments")
    if comments.root.count() == 0 or comments.new_comment_input.count() == 0:
        pytest.skip("当前详情页未开启或未渲染评论区输入表单")

    comments.post_comment(root_text)
    expect(comments.alerts.first).to_be_visible()
    alert_text = comments.alerts.first.inner_text()

    if "审核通过后对外公开" in alert_text:
        ugc_admin = UgcAdminPage(admin_page, live_server)
        ugc_admin.open(tab="pending_comments")
        ugc_admin.moderate_comment(root_text, "approve", note="E2E 审核通过")
        expect(ugc_admin.success_alert).to_be_visible()

    admin_detail = DetailPage(admin_page, live_server)
    admin_detail.open(content_id)
    admin_comments = CommentsSection(admin_page, live_server, anchor="comments")
    target = admin_comments.comment_containing(root_text)
    expect(target).to_be_visible()

    admin_comments.reply_to(target, reply_text)
    expect(admin_comments.replies.filter(has_text=reply_text).first).to_be_visible()

    detail.open(content_id)
    user_target = comments.comment_containing(root_text)
    expect(user_target).to_be_visible()
    comments.delete_comment(user_target)
    expect(comments.root).to_contain_text("已删除")


@pytest.mark.parametrize("tab", UgcAdminPage.TABS)
def test_ugc_admin_tabs_render_cleanly(
    admin_page: Page,
    live_server: str,
    tab: str,
) -> None:
    ugc_admin = UgcAdminPage(admin_page, live_server)
    ugc_admin.open(tab=tab)
    expect(ugc_admin.tab_chips.first).to_be_visible()
    expect(admin_page.locator("h1").first).to_be_visible()
