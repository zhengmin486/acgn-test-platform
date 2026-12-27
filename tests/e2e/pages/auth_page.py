"""登录页 Page Object。"""

from __future__ import annotations

from playwright.sync_api import Locator

from tests.e2e.pages.base_page import BasePage


class LoginPage(BasePage):
    def open(self) -> None:
        self.goto("/login")

    @property
    def username_input(self) -> Locator:
        return self.page.locator("#login-username")

    @property
    def password_input(self) -> Locator:
        return self.page.locator("#login-password")

    @property
    def reveal_button(self) -> Locator:
        return self.page.locator('[data-auth-reveal="login-password"]')

    @property
    def submit_button(self) -> Locator:
        return self.page.locator("button.auth-submit[type='submit']")

    @property
    def error_alert(self) -> Locator:
        return self.page.locator(".alert.alert-danger")

    def toggle_password_visibility(self) -> None:
        self.reveal_button.click()

    def login(self, username: str, password: str) -> None:
        self.username_input.fill(username)
        self.password_input.fill(password)
        self.submit_button.click()
