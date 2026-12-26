"""公共页面基类：导航栏、用户菜单、桌面/移动端搜索与登出动作。"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, Response


class BasePage:
    def __init__(self, page: Page, base_url: str) -> None:
        self.page = page
        self.base_url = base_url.rstrip("/")

    @property
    def navbar(self) -> Locator:
        return self.page.locator("nav.site-navbar")

    @property
    def user_menu_toggle(self) -> Locator:
        return self.page.locator("#user-menu-toggle")

    @property
    def login_link(self) -> Locator:
        return self.page.locator('a[href="/login"]').first

    @property
    def desktop_search_input(self) -> Locator:
        return self.page.locator("#nav-q")

    @property
    def desktop_search_type(self) -> Locator:
        return self.page.locator("#nav-type")

    @property
    def mobile_search_toggle(self) -> Locator:
        return self.page.locator(".nav-search-toggle")

    @property
    def mobile_search_panel(self) -> Locator:
        return self.page.locator("#navSearchPanel")

    @property
    def mobile_search_input(self) -> Locator:
        return self.page.locator("#nav-q-m")

    def goto(self, path: str) -> Response | None:
        return self.page.goto(f"{self.base_url}{path}")

    def open_user_menu(self) -> Locator:
        self.user_menu_toggle.click()
        return self.page.locator(".dropdown-menu")

    def logout(self) -> None:
        menu = self.open_user_menu()
        menu.locator('a[href="/logout"]').click()

    def search_desktop(self, keyword: str, content_type: str = "") -> None:
        if content_type:
            self.desktop_search_type.select_option(content_type)
        self.desktop_search_input.fill(keyword)
        self.desktop_search_input.press("Enter")
        self.page.wait_for_url(lambda url: "/contents" in url)

    def search_mobile(self, keyword: str) -> None:
        self.mobile_search_toggle.click()
        self.mobile_search_panel.wait_for(state="visible")
        self.mobile_search_input.fill(keyword)
        self.mobile_search_input.press("Enter")
        self.page.wait_for_url(lambda url: "/contents" in url)
