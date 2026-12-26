"""后台管理表格多选与批量按钮联动交互测试（验证 app/static/admin_table.js）。"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.e2e.conftest import ADMIN_PASSWORD, ADMIN_USERNAME, login_via_ui


def test_admin_contents_bulk_selection_state(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    login_via_ui(page, live_server, ADMIN_USERNAME, ADMIN_PASSWORD)
    resp = page.goto(f"{live_server}/manage/contents")
    assert resp is not None and resp.status == 200

    scope = page.locator("[data-admin-scope]")
    row_checks = scope.locator('input[type="checkbox"][data-row-check]')
    row_count = row_checks.count()
    assert row_count > 0, "播种数据为空，无法验证后台表格多选交互"

    sel_count = scope.locator("[data-sel-count]")
    bulk_btn = scope.locator("[data-bulk-submit]")
    select_all = scope.locator("thead [data-select-all]")

    # 初始态：0 选中，批量按钮禁用
    expect(sel_count).to_have_text("0")
    expect(bulk_btn).to_be_disabled()

    # 勾选第 1 行：计数变 1，按钮启用并带（1）
    row_checks.first.check()
    expect(sel_count).to_have_text("1")
    expect(bulk_btn).to_be_enabled()
    expect(bulk_btn).to_contain_text("（1）")

    # 全选本页：计数等于本页行数
    select_all.check()
    expect(sel_count).to_have_text(str(row_count))
    expect(bulk_btn).to_contain_text(f"（{row_count}）")

    # 取消全选：恢复 0 选中并禁用按钮
    select_all.uncheck()
    expect(sel_count).to_have_text("0")
    expect(bulk_btn).to_be_disabled()
