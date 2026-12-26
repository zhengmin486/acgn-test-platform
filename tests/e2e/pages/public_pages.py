"""公共内容浏览页 Page Object（作品列表、详情页）。"""

from __future__ import annotations

from playwright.sync_api import Locator

from tests.e2e.pages.base_page import BasePage


class ContentsPage(BasePage):
    def open(self) -> None:
        self.goto("/contents")

    @property
    def content_links(self) -> Locator:
        return self.page.locator('a[href^="/contents/"]').filter(
            has_not=self.page.locator('[href="/contents"]')
        )


class DetailPage(BasePage):
    def open(self, content_id: int) -> None:
        self.goto(f"/contents/{content_id}")

    @property
    def heading(self) -> Locator:
        return self.page.locator("h1").first
