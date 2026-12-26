"""认证、密码显隐与角色导航跳转冒烟测试（Playwright）。"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.e2e.conftest import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    USER_PASSWORD,
    USER_USERNAME,
    login_via_ui,
)


def test_login_password_reveal_and_role_redirect(
    page: Page,
    live_server: str,
    page_errors: list[str],
) -> None:
    # 1. 验证登录页内联 JS 的密码显示/隐藏切换
    page.goto(f"{live_server}/login")
    pwd_input = page.locator("#login-password")
    reveal_btn = page.locator('[data-auth-reveal="login-password"]')

    expect(pwd_input).to_have_attribute("type", "password")
    expect(reveal_btn).to_have_attribute("aria-pressed", "false")

    reveal_btn.click()
    expect(pwd_input).to_have_attribute("type", "text")
    expect(reveal_btn).to_have_attribute("aria-pressed", "true")
    expect(reveal_btn).to_have_text("隐藏")

    reveal_btn.click()
    expect(pwd_input).to_have_attribute("type", "password")
    expect(reveal_btn).to_have_attribute("aria-pressed", "false")

    # 2. 普通用户登录：可见用户菜单，不可见管理入口，直访 /manage 返回 403
    login_via_ui(page, live_server, USER_USERNAME, USER_PASSWORD)
    user_toggle = page.locator("#user-menu-toggle")
    expect(user_toggle).to_be_visible()
    expect(user_toggle).to_contain_text(USER_USERNAME)

    user_toggle.click()
    expect(page.locator('.dropdown-menu a[href="/manage"]')).to_have_count(0)

    forbidden_resp = page.goto(f"{live_server}/manage")
    assert forbidden_resp is not None and forbidden_resp.status == 403

    # 3. 退出登录后再以管理员登录：可见管理入口并可进入 /manage/contents
    page.locator("#user-menu-toggle").click()
    page.locator('.dropdown-menu a[href="/logout"]').click()
    expect(page.locator('a[href="/login"]').first).to_be_visible()

    login_via_ui(page, live_server, ADMIN_USERNAME, ADMIN_PASSWORD)
    page.locator("#user-menu-toggle").click()
    manage_link = page.locator('.dropdown-menu a[href="/manage"]')
    expect(manage_link).to_be_visible()
    manage_link.click()

    admin_contents_resp = page.goto(f"{live_server}/manage/contents")
    assert admin_contents_resp is not None and admin_contents_resp.status == 200
    expect(page.locator("[data-admin-scope]")).to_be_visible()
