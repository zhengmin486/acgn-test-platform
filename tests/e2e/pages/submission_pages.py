"""作品投稿与管理员审核流 Page Object（覆盖 /submit、/submissions/{id} 与 /manage/submissions）。"""

from __future__ import annotations

import re

from playwright.sync_api import Locator

from tests.e2e.pages.base_page import BasePage


class SubmissionFormPage(BasePage):
    def open(self) -> None:
        self.goto("/submit")

    @property
    def form(self) -> Locator:
        return self.page.locator('form[action="/submit"]')

    @property
    def title_input(self) -> Locator:
        return self.page.locator("#sub-title")

    @property
    def type_select(self) -> Locator:
        return self.page.locator("#sub-type")

    @property
    def year_input(self) -> Locator:
        return self.page.locator("#sub-year")

    @property
    def media_select(self) -> Locator:
        return self.page.locator("#sub-media")

    @property
    def episodes_input(self) -> Locator:
        return self.page.locator("#sub-episodes")

    @property
    def source_material_select(self) -> Locator:
        return self.page.locator("#sub-source-material")

    @property
    def summary_input(self) -> Locator:
        return self.page.locator("#sub-summary")

    @property
    def reason_input(self) -> Locator:
        return self.page.locator("#sub-reason")

    @property
    def source_url_input(self) -> Locator:
        return self.page.locator("#sub-source-url")

    @property
    def tags_input(self) -> Locator:
        return self.page.locator("#sub-tags")

    @property
    def submit_button(self) -> Locator:
        return self.form.locator('button.btn-primary[type="submit"]')

    @property
    def error_alert(self) -> Locator:
        return self.page.locator(".alert.alert-danger")

    def submit_new_work(
        self,
        *,
        title: str,
        summary: str,
        content_type: str = "anime",
        year: str = "",
        media: str = "",
        episodes: str = "",
        source_material: str = "",
        reason: str = "",
        source_url: str = "",
        tags: str = "",
    ) -> int | None:
        """填写并提交新建作品申请，成功跳转到 `/me?tab=submissions&submitted=create` 后按标题提取申请 ID。"""
        self.title_input.fill(title)
        self.type_select.select_option(content_type)
        if year:
            self.year_input.fill(year)
        if media:
            self.media_select.select_option(media)
        if episodes:
            self.episodes_input.fill(episodes)
        if source_material:
            self.source_material_select.select_option(source_material)
        self.summary_input.fill(summary)
        if reason:
            self.reason_input.fill(reason)
        if source_url:
            self.source_url_input.fill(source_url)
        if tags:
            self.tags_input.fill(tags)
        self.submit_button.click()
        self.page.wait_for_url(lambda url: "/me" in url and "tab=submissions" in url)

        link = self.page.locator('a[href^="/submissions/"]', has_text=title).first
        link.wait_for(state="visible")
        href = link.get_attribute("href") or ""
        match = re.search(r"/submissions/(\d+)", href)
        return int(match.group(1)) if match else None


class SubmissionDetailPage(BasePage):
    def open(self, submission_id: int) -> None:
        self.goto(f"/submissions/{submission_id}")

    @property
    def heading(self) -> Locator:
        return self.page.locator("h1.section-heading")

    @property
    def success_alert(self) -> Locator:
        return self.page.locator(".alert.alert-success")

    @property
    def danger_alert(self) -> Locator:
        return self.page.locator(".alert.alert-danger")

    @property
    def warning_alert(self) -> Locator:
        return self.page.locator(".alert.alert-warning")

    @property
    def applied_content_link(self) -> Locator:
        return self.page.locator('a[href^="/contents/"]').first

    @property
    def approve_form(self) -> Locator:
        return self.page.locator("#detail-approve-form")

    @property
    def approve_note_input(self) -> Locator:
        return self.page.locator("#approve-note")

    @property
    def approve_button(self) -> Locator:
        return self.approve_form.locator('button[type="submit"]')

    @property
    def reject_form(self) -> Locator:
        return self.page.locator('form[action$="/reject"]')

    @property
    def reject_note_input(self) -> Locator:
        return self.reject_form.locator('input[name="note"]')

    @property
    def reject_button(self) -> Locator:
        return self.reject_form.locator('button[type="submit"]')

    def approve(self, *, note: str = "") -> None:
        if note:
            self.approve_note_input.fill(note)
        self.approve_button.click()
        self.confirm_action()
        self.page.wait_for_load_state("domcontentloaded")

    def reject(self, *, note: str = "") -> None:
        if note:
            self.reject_note_input.fill(note)
        self.reject_button.click()
        self.page.wait_for_load_state("domcontentloaded")


class AdminSubmissionsPage(BasePage):
    def open(self, *, status: str = "", kind: str = "") -> None:
        params: list[str] = []
        if status != "":
            params.append(f"status={status}")
        if kind:
            params.append(f"kind={kind}")
        query = f"?{'&'.join(params)}" if params else ""
        self.goto(f"/manage/submissions{query}")

    @property
    def scope(self) -> Locator:
        return self.page.locator("[data-admin-scope]")

    @property
    def status_chips(self) -> Locator:
        return self.page.locator(".tag-filter a.tag-chip")

    @property
    def success_alert(self) -> Locator:
        return self.page.locator(".alert.alert-success")

    @property
    def warning_alert(self) -> Locator:
        return self.page.locator(".alert.alert-warning")

    @property
    def danger_alert(self) -> Locator:
        return self.page.locator(".alert.alert-danger")

    @property
    def bulk_approve_form(self) -> Locator:
        return self.page.locator("#bulk-approve")

    @property
    def bulk_reject_form(self) -> Locator:
        return self.page.locator("#bulk-reject")

    @property
    def bulk_reject_note(self) -> Locator:
        return self.page.locator('input[form="bulk-reject"][name="note"]')

    @property
    def bulk_approve_button(self) -> Locator:
        return self.page.locator('button[form="bulk-approve"][data-bulk-submit]')

    @property
    def bulk_reject_button(self) -> Locator:
        return self.page.locator('button[form="bulk-reject"][data-bulk-submit]')

    def checkbox_by_submission_id(self, submission_id: int) -> Locator:
        return self.scope.locator(
            f'input[data-row-check][form="bulk-approve"][value="{submission_id}"]'
        )

    def approve_form_by_id(self, submission_id: int) -> Locator:
        return self.page.locator(f'form[action="/manage/submissions/{submission_id}/approve"]')

    def reject_form_by_id(self, submission_id: int) -> Locator:
        return self.page.locator(f'form[action="/manage/submissions/{submission_id}/reject"]')

    def detail_link_by_id(self, submission_id: int) -> Locator:
        return self.page.locator(f'a[href="/submissions/{submission_id}"]').first

    def approve_single(self, submission_id: int) -> None:
        self.approve_form_by_id(submission_id).locator('button[type="submit"]').click()
        self.confirm_action()
        self.page.wait_for_load_state("domcontentloaded")

    def reject_single(self, submission_id: int, *, note: str = "") -> None:
        form = self.reject_form_by_id(submission_id)
        if note:
            form.locator('input[name="note"]').fill(note)
        form.locator('button[type="submit"]').click()
        self.page.wait_for_load_state("domcontentloaded")
