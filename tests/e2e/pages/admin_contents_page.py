"""后台作品管理页 Page Object（覆盖 /manage/contents 与 admin_table.js）。"""

from __future__ import annotations

from playwright.sync_api import Locator

from tests.e2e.pages.base_page import BasePage


class AdminContentsPage(BasePage):
    def open(self, *, q: str = "", content_type: str = "") -> None:
        params: list[str] = []
        if q:
            params.append(f"q={q}")
        if content_type:
            params.append(f"type={content_type}")
        query = f"?{'&'.join(params)}" if params else ""
        self.goto(f"/manage/contents{query}")

    @property
    def scope(self) -> Locator:
        return self.page.locator("[data-admin-scope]")

    @property
    def total_badge(self) -> Locator:
        return self.page.locator("[data-admin-total]")

    @property
    def filter_keyword(self) -> Locator:
        return self.page.locator("#q")

    @property
    def filter_type(self) -> Locator:
        return self.page.locator("#type")

    @property
    def filter_submit(self) -> Locator:
        return self.page.locator('form[action="/manage/contents"] button[type="submit"]')

    @property
    def rows(self) -> Locator:
        return self.scope.locator("tbody tr[data-row-id]")

    @property
    def row_checkboxes(self) -> Locator:
        return self.scope.locator('input[type="checkbox"][data-row-check]')

    @property
    def select_all_desktop(self) -> Locator:
        return self.scope.locator("thead [data-select-all]")

    @property
    def selected_count(self) -> Locator:
        return self.scope.locator("[data-sel-count]")

    @property
    def bulk_delete_button(self) -> Locator:
        return self.scope.locator("[data-bulk-submit]")

    def row_by_id(self, content_id: int) -> Locator:
        return self.scope.locator(f'tbody tr[data-row-id="{content_id}"]')

    def filter(self, *, keyword: str = "", content_type: str = "") -> None:
        self.filter_keyword.fill(keyword)
        self.filter_type.select_option(content_type)
        self.filter_submit.click()
        self.page.wait_for_load_state("domcontentloaded")
