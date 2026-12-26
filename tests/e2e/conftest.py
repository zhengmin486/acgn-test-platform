"""Playwright E2E 公共夹具：启动隔离临时 SQLite 库的 uvicorn 进程并提供登录辅助。

说明：
- 仅在 `tests/e2e/` 目录下生效；常规 `pytest --ignore=tests/e2e -q` 不需要安装浏览器。
- 数据库与外网请求均已隔离（`BANGUMI_META_ON_DEMAND=false`、
  `ARTICLE_IMAGE_DOWNLOAD_ENABLED=false`），不会污染本地 `data/*.db`。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from playwright.sync_api import Page

from tests.auth_helpers import ADMIN_PASSWORD, ADMIN_USERNAME, USER_PASSWORD, USER_USERNAME

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_server(url: str, *, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return
        except (URLError, OSError) as exc:
            last_err = exc
        time.sleep(0.2)
    raise RuntimeError(f"E2E 服务启动超时：{url}（最后错误：{last_err}）")


@pytest.fixture(scope="session")
def live_server(tmp_path_factory: pytest.TempPathFactory) -> Generator[str, None, None]:
    """在独立端口和临时 SQLite 库上启动完整 FastAPI 应用。"""
    db_path = tmp_path_factory.mktemp("e2e") / "e2e.db"
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"

    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "BANGUMI_META_ON_DEMAND": "false",
            "ARTICLE_IMAGE_DOWNLOAD_ENABLED": "false",
            "PYTHONUNBUFFERED": "1",
        }
    )

    # 先在独立子进程中建表并写入 auth_admin / auth_user 账号，避免与当前进程 engine 混淆。
    seed_code = (
        "from app import crud;"
        "from app.database import SessionLocal, engine;"
        "from tests.auth_helpers import create_accounts;"
        "crud.init_db(engine);"
        "create_accounts(SessionLocal, admin=True, user=True)"
    )
    subprocess.run(
        [sys.executable, "-c", seed_code],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        try:
            _wait_for_server(f"{base_url}/login")
        except RuntimeError:
            if proc.poll() is not None and proc.stdout is not None:
                output = proc.stdout.read()
                raise RuntimeError(f"uvicorn 提前退出，输出：\n{output}")
            raise
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict) -> dict:
    """统一桌面视口与中文区域设置。"""
    return {
        **browser_context_args,
        "viewport": {"width": 1280, "height": 800},
        "locale": "zh-CN",
    }


@pytest.fixture()
def page_errors(page: Page) -> Generator[list[str], None, None]:
    """收集页面未捕获 JS 异常，用例结束时断言为零。"""
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    yield errors
    assert not errors, f"检测到未捕获 JS 异常：{errors}"


def login_via_ui(page: Page, base_url: str, username: str, password: str) -> None:
    """通过真实登录表单提交并等待离开 /login。"""
    page.goto(f"{base_url}/login")
    page.locator("#login-username").fill(username)
    page.locator("#login-password").fill(password)
    page.locator("button.auth-submit[type='submit']").click()
    page.wait_for_url(lambda url: not url.rstrip("/").endswith("/login"))


__all__ = [
    "ADMIN_PASSWORD",
    "ADMIN_USERNAME",
    "USER_PASSWORD",
    "USER_USERNAME",
    "login_via_ui",
]
