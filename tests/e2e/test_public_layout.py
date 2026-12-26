"""公共页面渲染与移动端搜索面板交互冒烟测试。"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.parametrize("path", ["/", "/contents", "/articles", "/schedule"])
def test_desktop_pages_render_without_js_errors(
    page: Page,
    live_server: str,
    page_errors: list[str],
    path: str,
) -> None:
    resp = page.goto(f"{live_server}{path}")
    assert resp is not None and resp.status == 200
    expect(page.locator("nav.site-navbar")).to_be_visible()


def test_mobile_search_panel_toggle_and_submit(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_server}/")

    toggle = page.locator(".nav-search-toggle")
    expect(toggle).to_be_visible()
    toggle.click()

    panel = page.locator("#navSearchPanel")
    expect(panel).to_be_visible()

    mobile_input = page.locator("#nav-q-m")
    expect(mobile_input).to_be_visible()
    mobile_input.fill("动画")
    mobile_input.press("Enter")

    page.wait_for_url(lambda url: "/contents" in url)
    expect(page.locator("nav.site-navbar")).to_be_visible()
