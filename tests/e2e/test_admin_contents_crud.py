"""后台作品管理完整交互测试（筛选、多选半选态、确认弹窗与真实无刷新删除）。"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.e2e.conftest import LiveServerInfo, seed_disposable_content
from tests.e2e.pages import AdminContentsPage


def test_admin_contents_selection_and_indeterminate_state(
    admin_page: Page,
    live_server: str,
) -> None:
    admin_contents = AdminContentsPage(admin_page, live_server)
    admin_contents.open()

    row_count = admin_contents.row_checkboxes.count()
    assert row_count >= 2, "需要至少 2 条播种数据以验证全选与半选（indeterminate）状态"

    # 初始态：0 选中、按钮禁用
    expect(admin_contents.selected_count).to_have_text("0")
    expect(admin_contents.bulk_delete_button).to_be_disabled()

    # 勾选第 1 行：计数变 1、按钮启用带（1），表头全选进入 indeterminate 半选态
    admin_contents.row_checkboxes.first.check()
    expect(admin_contents.selected_count).to_have_text("1")
    expect(admin_contents.bulk_delete_button).to_be_enabled()
    expect(admin_contents.bulk_delete_button).to_contain_text("（1）")
    assert admin_contents.select_all_desktop.evaluate("el => el.indeterminate") is True

    # 全选本页：计数等于本页行数，不再是半选态
    admin_contents.select_all_desktop.check()
    expect(admin_contents.selected_count).to_have_text(str(row_count))
    expect(admin_contents.bulk_delete_button).to_contain_text(f"（{row_count}）")
    assert admin_contents.select_all_desktop.evaluate("el => el.indeterminate") is False

    # 取消全选：恢复初始态
    admin_contents.select_all_desktop.uncheck()
    expect(admin_contents.selected_count).to_have_text("0")
    expect(admin_contents.bulk_delete_button).to_be_disabled()


def test_admin_contents_filter_and_ajax_delete_end_to_end(
    admin_page: Page,
    live_server_info: LiveServerInfo,
) -> None:
    marker_title = "E2E_DISPOSABLE_DELETE_TARGET"
    content_id = seed_disposable_content(
        live_server_info.db_path,
        title=marker_title,
        content_type="anime",
    )

    admin_contents = AdminContentsPage(admin_page, live_server_info.base_url)
    admin_contents.open()
    admin_contents.filter(keyword=marker_title, content_type="anime")

    target_row = admin_contents.row_by_id(content_id)
    expect(target_row).to_be_visible()
    expect(target_row).to_contain_text(marker_title)

    initial_total = int(admin_contents.total_badge.inner_text())

    # 触发单条删除，接管确认弹窗（兼容 Bootstrap Modal 与原生 dialog）
    admin_page.on("dialog", lambda dialog: dialog.accept())
    target_row.locator('button[type="submit"]').click()

    modal_confirm = admin_page.locator(".modal.show button.btn-danger, .modal.show [data-confirm-accept]")
    if modal_confirm.count() > 0 and modal_confirm.first.is_visible():
        modal_confirm.first.click()

    # 断言 DOM 行被无刷新移除、总数扣减 1
    expect(target_row).to_have_count(0)
    expect(admin_contents.total_badge).to_have_text(str(max(0, initial_total - 1)))

    # 刷新页面确认数据库已真实删除
    admin_page.reload()
    expect(admin_contents.row_by_id(content_id)).to_have_count(0)
