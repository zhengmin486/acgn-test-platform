# Playwright E2E 自动化测试

本目录采用 **Page Object Model (POM)** 分层结构，独立于常规 `pytest` 单测/接口测试，覆盖真实浏览器下的 JS 交互、Cookie 会话、RBAC 权限、核心投稿审核流、UGC 社区互动、后台容错降级与多端响应式布局。

## 目录结构

- `conftest.py`：session 级隔离服务 `live_server`、角色 `storage_state` 复用（`admin_page` / `user_page`）、自动 `pageerror` 与同源 `console.error` 断言、一次性数据播种辅助 `seed_disposable_content`。
- `pages/`：Page Object 层：
  - `base_page.py`：`BasePage`（导航栏、搜索、登出、站内 `#app-confirm-modal` 确认弹窗封装）
  - `auth_page.py`：`LoginPage`
  - `admin_contents_page.py`：`AdminContentsPage`
  - `public_pages.py`：`ContentsPage`、`DetailPage`
  - `submission_pages.py`：`SubmissionFormPage`、`SubmissionDetailPage`、`AdminSubmissionsPage`
  - `ugc_pages.py`：`ContentUgcSection`、`CommentsSection`、`UgcAdminPage`
- `test_auth_and_rbac.py`：密码显隐切换、错误密码提示、普通用户/管理员菜单与路由 RBAC、退出登录清理会话。
- `test_admin_contents_crud.py`：后台多选、半选态（`indeterminate`）、全选/取消全选、关键词+类型筛选以及真实确认弹窗 → AJAX 无刷新删除 → 刷新校验落库。
- `test_public_browsing.py`：公共核心页零 JS 错误渲染、桌面端全局搜索 → 作品详情跳转、移动端（390×844）搜索面板交互。
- `test_submission_workflow.py`：用户投稿（`/submit`）→ 管理员单条通过（校验入库 `/contents`）与驳回留痕 → 多选批量驳回表单同步验证（`#bulk-reject`）。
- `test_ugc_comments_and_moderation.py`：作品短评与打分、评论发布/管理员回复两级线程/删除（兼容审核开关开启与关闭两种模式）、`/manage/ugc` 全 5 个审核 Tab 渲染校验。
- `test_resilience_and_responsive.py`：`admin_table.js` 遭遇 HTTP 500 时的容错降级验证，以及核心公共页与后台页在手机（390×844）和平板（768×1024）视口下的横向溢出断言。

## 本地运行

`playwright` 与 `pytest-playwright` 已包含在仓库根目录 `requirements.txt` 中：

```bash
playwright install chromium
pytest tests/e2e -q
```

失败时保留截图与 Trace：

```bash
pytest tests/e2e -q --screenshot=only-on-failure --tracing=retain-on-failure --output=test-results/e2e
```
