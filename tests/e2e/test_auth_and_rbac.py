"""认证、错误反馈与 RBAC 角色权限 E2E 测试。"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.e2e.conftest import USER_PASSWORD, USER_USERNAME
from tests.e2e.pages import BasePage, LoginPage


def test_password_reveal_toggle(page: Page, live_server: str, page_errors: list[str]) -> None:
    login_page = LoginPage(page, live_server)
    login_page.open()

    expect(login_page.password_input).to_have_attribute("type", "password")
    expect(login_page.reveal_button).to_have_attribute("aria-pressed", "false")

    login_page.toggle_password_visibility()
    expect(login_page.password_input).to_have_attribute("type", "text")
    expect(login_page.reveal_button).to_have_attribute("aria-pressed", "true")
    expect(login_page.reveal_button).to_have_text("隐藏")

    login_page.toggle_password_visibility()
    expect(login_page.password_input).to_have_attribute("type", "password")
    expect(login_page.reveal_button).to_have_attribute("aria-pressed", "false")


def test_invalid_credentials_stay_on_login_with_error(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    login_page = LoginPage(page, live_server)
    login_page.open()
    login_page.login(USER_USERNAME, "definitely-wrong-password")

    expect(login_page.error_alert).to_be_visible()
    assert "/login" in page.url


def test_regular_user_cannot_access_staff_routes(user_page: Page, live_server: str) -> None:
    base = BasePage(user_page, live_server)
    base.goto("/")
    expect(base.user_menu_toggle).to_contain_text(USER_USERNAME)

    menu = base.open_user_menu()
    expect(menu.locator('a[href="/manage"]')).to_have_count(0)
    expect(menu.locator('a[href="/admin"]')).to_have_count(0)
    expect(menu.locator('a[href="/testcases"]')).to_have_count(0)

    for path in ("/manage", "/manage/contents", "/admin", "/testcases"):
        resp = base.goto(path)
        assert resp is not None and resp.status == 403, f"普通用户访问 {path} 应返回 403"


def test_admin_can_access_staff_routes(admin_page: Page, live_server: str) -> None:
    base = BasePage(admin_page, live_server)
    base.goto("/")
    menu = base.open_user_menu()
    expect(menu.locator('a[href="/manage"]')).to_be_visible()
    expect(menu.locator('a[href="/admin"]')).to_be_visible()
    expect(menu.locator('a[href="/testcases"]')).to_be_visible()

    for path in ("/manage", "/manage/contents", "/admin", "/testcases"):
        resp = base.goto(path)
        assert resp is not None and resp.status == 200, f"管理员访问 {path} 应返回 200"


def test_logout_clears_session(page: Page, live_server: str, page_errors: list[str]) -> None:
    login_page = LoginPage(page, live_server)
    login_page.open()
    login_page.login(USER_USERNAME, USER_PASSWORD)
    page.wait_for_url(lambda url: not url.rstrip("/").endswith("/login"))

    expect(login_page.user_menu_toggle).to_be_visible()
    login_page.logout()
    expect(login_page.login_link).to_be_visible()

    resp = login_page.goto("/me")
    assert resp is not None and "/login" in page.url
