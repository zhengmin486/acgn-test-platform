"""公共内容浏览、搜索链路与桌面/移动端布局 E2E 测试。"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.pages import BasePage, ContentsPage, DetailPage


@pytest.mark.parametrize(
    "path",
    ["/", "/contents", "/articles", "/schedule", "/creators", "/persona"],
)
def test_public_pages_render_cleanly_on_desktop(
    page: Page,
    live_server: str,
    page_errors: list[str],
    path: str,
) -> None:
    base = BasePage(page, live_server)
    resp = base.goto(path)
    assert resp is not None and resp.status == 200
    expect(base.navbar).to_be_visible()


def test_desktop_search_and_navigate_to_detail(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    contents = ContentsPage(page, live_server)
    contents.open()

    # 验证导航搜索表单提交到 /contents
    contents.search_desktop("动画")
    expect(contents.navbar).to_be_visible()

    # 回到全量列表，点击第一部作品进入详情页
    contents.open()
    first_link = contents.content_links.first
    assert first_link.count() > 0, "播种数据为空，缺少可点击的作品详情链接"
    href = first_link.get_attribute("href")
    assert href is not None and href.startswith("/contents/")

    first_link.click()
    page.wait_for_url(lambda url: "/contents/" in url)
    detail = DetailPage(page, live_server)
    expect(detail.heading).to_be_visible()


def test_mobile_search_panel_flow(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    base = BasePage(page, live_server)
    base.goto("/")

    expect(base.mobile_search_toggle).to_be_visible()
    base.search_mobile("动画")
    expect(base.navbar).to_be_visible()
