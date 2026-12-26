"""Page Object Model (POM) 封装层。"""

from tests.e2e.pages.admin_contents_page import AdminContentsPage
from tests.e2e.pages.auth_page import LoginPage
from tests.e2e.pages.base_page import BasePage
from tests.e2e.pages.public_pages import ContentsPage, DetailPage

__all__ = [
    "AdminContentsPage",
    "BasePage",
    "ContentsPage",
    "DetailPage",
    "LoginPage",
]
