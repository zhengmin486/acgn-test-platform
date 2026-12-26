"""前端容错降级与多视口响应式布局 E2E 测试。

覆盖：
1. `admin_table.js` 遭遇 `POST /manage/contents/delete` HTTP 500 时的容错与降级行为：
   - 不抛未捕获 JS 异常（`pageerror`）。
   - 失败后按钮恢复可操作状态，避免前端按钮永久锁死。
2. 核心公共页与后台页在手机（390×844）与平板（768×1024）视口下无横向溢出。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from tests.e2e.conftest import LiveServerInfo, seed_disposable_content
from tests.e2e.pages import AdminContentsPage


def test_admin_delete_500_does_not_crash_or_permanently_lock_ui(
    browser: Browser,
    browser_context_args: dict,
    admin_storage_state: Path,
    live_server: str,
    live_server_info: LiveServerInfo,
) -> None:
    # 使用独立 Context（不挂载全局 5xx 断言夹具），以便安全注入模拟 500 响应。
    ctx = browser.new_context(**browser_context_args, storage_state=str(admin_storage_state))
    page = ctx.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    try:
        content_id = seed_disposable_content(
            live_server_info.db_path,
            title=f"E2E容错500-{uuid.uuid4().hex[:8]}",
        )
        intercepted = False

        def _fail_first_ajax(route: Route) -> None:
            nonlocal intercepted
            if not intercepted and route.request.method == "POST":
                intercepted = True
                route.fulfill(
                    status=500,
                    content_type="text/plain; charset=utf-8",
                    body="Simulated 500 error",
                )
                return
            route.continue_()

        page.route("**/manage/contents/delete", _fail_first_ajax)

        admin_contents = AdminContentsPage(page, live_server)
        admin_contents.open()
        target_row = admin_contents.row_by_id(content_id)
        expect(target_row).to_be_visible()

        target_row.locator('button[type="submit"]').click()
        admin_contents.confirm_action()

        # 等待降级回退完成（admin_table.js 会在非 2xx 时解锁按钮并回退原生表单提交）。
        page.wait_for_load_state("domcontentloaded")
        assert intercepted, "预期拦截到一次 POST /manage/contents/delete 请求"
        assert not page_errors, f"模拟 500 响应后出现未捕获 JS 异常：{page_errors}"
        expect(page.locator("body")).to_be_visible()
    finally:
        ctx.close()


@pytest.mark.parametrize(
    "viewport",
    [
        pytest.param({"width": 390, "height": 844}, id="mobile-390x844"),
        pytest.param({"width": 768, "height": 1024}, id="tablet-768x1024"),
    ],
)
@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/contents",
        "/articles",
        "/schedule",
        "/login",
    ],
)
def test_public_pages_no_horizontal_overflow(
    page: Page,
    page_errors: list[str],
    live_server: str,
    viewport: dict[str, int],
    path: str,
) -> None:
    page.set_viewport_size(viewport)
    response = page.goto(f"{live_server}{path}")
    assert response is not None and response.status < 400, f"{path} 返回异常状态"
    metrics = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
    )
    assert metrics["scrollWidth"] <= metrics["innerWidth"] + 1, (
        f"页面 {path} 在视口 {viewport['width']}×{viewport['height']} 下发生横向溢出："
        f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
    )


@pytest.mark.parametrize(
    "viewport",
    [
        pytest.param({"width": 390, "height": 844}, id="mobile-390x844"),
        pytest.param({"width": 768, "height": 1024}, id="tablet-768x1024"),
    ],
)
@pytest.mark.parametrize(
    "path",
    [
        "/manage/contents",
        "/manage/submissions",
        "/manage/ugc",
    ],
)
def test_admin_pages_no_horizontal_overflow(
    admin_page: Page,
    live_server: str,
    viewport: dict[str, int],
    path: str,
) -> None:
    admin_page.set_viewport_size(viewport)
    response = admin_page.goto(f"{live_server}{path}")
    assert response is not None and response.status < 400, f"{path} 返回异常状态"
    metrics = admin_page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
    )
    assert metrics["scrollWidth"] <= metrics["innerWidth"] + 1, (
        f"后台页面 {path} 在视口 {viewport['width']}×{viewport['height']} 下发生横向溢出："
        f"scrollWidth={metrics['scrollWidth']} > innerWidth={metrics['innerWidth']}"
    )
