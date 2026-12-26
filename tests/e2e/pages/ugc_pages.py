"""UGC 评价、评论区组件与后台审核中心 Page Object（覆盖 _content_ugc.html、_comments_block.html 与 /manage/ugc）。"""

from __future__ import annotations

from playwright.sync_api import Locator

from tests.e2e.pages.base_page import BasePage


class ContentUgcSection(BasePage):
    """作品详情页社区评价区块（`section.ugc-reviews#reviews`）。"""

    @property
    def root(self) -> Locator:
        return self.page.locator("section.ugc-reviews#reviews")

    @property
    def maintenance_banner(self) -> Locator:
        return self.root.get_by_text("社区评价维护中")

    @property
    def short_review_form(self) -> Locator:
        return self.root.locator('form:has(input[name="kind"][value="short"])')

    @property
    def short_score_select(self) -> Locator:
        return self.root.locator("#ugc-short-score")

    @property
    def short_body_input(self) -> Locator:
        return self.short_review_form.locator('textarea[name="body"]')

    @property
    def short_submit_button(self) -> Locator:
        return self.short_review_form.locator('button[type="submit"]')

    @property
    def long_review_form(self) -> Locator:
        return self.root.locator('form:has(input[name="kind"][value="long"])')

    @property
    def alerts(self) -> Locator:
        return self.root.locator(".alert")

    def is_enabled(self) -> bool:
        return self.maintenance_banner.count() == 0

    def post_short_review(self, *, body: str, score: str = "") -> None:
        if score:
            self.short_score_select.select_option(score)
        self.short_body_input.fill(body)
        self.short_submit_button.click()
        self.page.wait_for_load_state("domcontentloaded")


class CommentsSection(BasePage):
    """可复用评论区组件（`section.ugc-comments#{anchor}`，覆盖 _comments_block.html）。"""

    def __init__(self, page, base_url: str, *, anchor: str = "comments") -> None:
        super().__init__(page, base_url)
        self.anchor = anchor

    @property
    def root(self) -> Locator:
        return self.page.locator(f"section.ugc-comments#{self.anchor}")

    @property
    def new_comment_input(self) -> Locator:
        return self.root.locator(f"textarea#comment-body-{self.anchor}")

    @property
    def new_comment_submit(self) -> Locator:
        return self.root.get_by_role("button", name="发表评论")

    @property
    def comments(self) -> Locator:
        return self.root.locator(".ugc-comment")

    @property
    def replies(self) -> Locator:
        return self.root.locator(".ugc-comment--reply")

    @property
    def alerts(self) -> Locator:
        return self.root.locator(".alert")

    def comment_containing(self, text: str) -> Locator:
        return self.root.locator(".ugc-comment", has_text=text).first

    def post_comment(self, body: str) -> None:
        self.new_comment_input.fill(body)
        self.new_comment_submit.click()
        self.page.wait_for_load_state("domcontentloaded")

    def reply_to(self, comment_locator: Locator, body: str) -> None:
        comment_locator.locator("details.ugc-inline-details summary", has_text="回复").first.click()
        comment_locator.locator('details.ugc-inline-details[open] textarea[name="body"]').fill(body)
        comment_locator.locator('details.ugc-inline-details[open] button', has_text="发表回复").click()
        self.page.wait_for_load_state("domcontentloaded")

    def toggle_like(self, comment_locator: Locator) -> None:
        comment_locator.locator(".ugc-action-btn").first.click()
        self.page.wait_for_load_state("domcontentloaded")

    def delete_comment(self, comment_locator: Locator) -> None:
        comment_locator.locator('form[action$="/delete"] button[type="submit"]').first.click()
        self.confirm_action()
        self.page.wait_for_load_state("domcontentloaded")


class UgcAdminPage(BasePage):
    """后台 UGC 审核中心 Page Object（/manage/ugc）。"""

    TABS = (
        "pending_reviews",
        "pending_comments",
        "reports",
        "hidden_reviews",
        "hidden_comments",
    )

    def open(self, *, tab: str = "pending_reviews") -> None:
        self.goto(f"/manage/ugc?tab={tab}")

    @property
    def tab_chips(self) -> Locator:
        return self.page.locator(".tag-filter a.tag-chip")

    @property
    def success_alert(self) -> Locator:
        return self.page.locator(".alert.alert-success")

    @property
    def danger_alert(self) -> Locator:
        return self.page.locator(".alert.alert-danger")

    def comment_moderation_form_containing(self, text: str) -> Locator:
        return self.page.locator(
            'tr, .card',
            has=self.page.locator('form[action^="/manage/ugc/comments/"][action$="/moderate"]'),
            has_text=text,
        ).locator('form[action^="/manage/ugc/comments/"][action$="/moderate"]').first

    def moderate_comment(self, text: str, action: str, *, note: str = "") -> None:
        form = self.comment_moderation_form_containing(text)
        if note:
            form.locator('input[name="note"]').fill(note)
        form.locator(f'button[name="action"][value="{action}"]').click()
        self.page.wait_for_load_state("domcontentloaded")
