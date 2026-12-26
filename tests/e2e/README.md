# Playwright E2E 自动化测试

本目录采用 **Page Object Model (POM)** 分层结构，独立于常规 `pytest` 单测/接口测试，覆盖真实浏览器下的 JS 交互、Cookie 会话、RBAC 权限、后台表格无刷新删除与桌面/移动端布局。

## 目录结构

- `conftest.py`：session 级隔离服务 `live_server`、角色 `storage_state` 复用（`admin_page` / `user_page`）、自动 `pageerror` 与同源 `console.error` 断言、一次性数据播种辅助 `seed_disposable_content`。
- `pages/`：Page Object 层（`BasePage`、`LoginPage`、`AdminContentsPage`、`ContentsPage`、`DetailPage`）。
- `test_auth_and_rbac.py`：密码显隐切换、错误密码提示、普通用户/管理员菜单与路由 RBAC、退出登录清理会话。
- `test_admin_contents_crud.py`：后台多选、半选态（`indeterminate`）、全选/取消全选、关键词+类型筛选以及真实确认弹窗 → AJAX 无刷新删除 → 刷新校验落库。
- `test_public_browsing.py`：公共核心页零 JS 错误渲染、桌面端全局搜索 → 作品详情跳转、移动端（390×844）搜索面板交互。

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

## CI 集成建议（`.github/workflows/ci.yml`）

将现有 `pytest` job 命令改为 `pytest --ignore=tests/e2e -q`，并新增独立 `e2e` job：

```yaml
  e2e:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    env:
      TZ: Asia/Shanghai
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
          cache: pip
      - run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt
          playwright install --with-deps chromium
      - run: pytest tests/e2e -q --screenshot=only-on-failure --output=test-results/e2e
      - if: failure()
        uses: actions/upload-artifact@v4
        with:
          name: e2e-failure-artifacts
          path: test-results/e2e
          if-no-files-found: ignore
```
