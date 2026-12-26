"""Page Object Model (POM) 封装层。"""

from tests.e2e.pages.admin_contents_page import AdminContentsPage
from tests.e2e.pages.auth_page import LoginPage
from tests.e2e.pages.base_page import BasePage
from tests.e2e.pages.public_pages import ContentsPage, DetailPage
from tests.e2e.pages.submission_pages import (
    AdminSubmissionsPage,
    SubmissionDetailPage,
    SubmissionFormPage,
)
from tests.e2e.pages.ugc_pages import CommentsSection, ContentUgcSection, UgcAdminPage

__all__ = [
    "AdminContentsPage",
    "AdminSubmissionsPage",
    "BasePage",
    "CommentsSection",
    "ContentUgcSection",
    "ContentsPage",
    "DetailPage",
    "LoginPage",
    "SubmissionDetailPage",
    "SubmissionFormPage",
    "UgcAdminPage",
]
