"""Playwright E2E 公共夹具与会话管理。

架构设计：
- `live_server`（session 级）：在空闲端口与隔离临时 SQLite 库启动完整 FastAPI 服务，
  自动执行 `crud.init_db(engine)` 并创建 `auth_admin` / `auth_user` 角色账号；
  禁用外网按需抓取（`BANGUMI_META_ON_DEMAND=false`、`ARTICLE_IMAGE_DOWNLOAD_ENABLED=false`）。
- `admin_storage_state` / `user_storage_state`（session 级）：各角色仅通过真实 `/login`
  表单登录一次，生成 Playwright `storage_state` 供所有用例复用，兼具真实性与执行速度。
- `admin_page` / `user_page`（function 级）：基于对应角色 `storage_state` 创建独立
  BrowserContext 与 Page，用例间完全隔离且自动校验零未捕获 JS 异常与零同源 console.error。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from playwright.sync_api import Browser, BrowserContext, ConsoleMessage, Page

from tests.auth_helpers import ADMIN_PASSWORD, ADMIN_USERNAME, USER_PASSWORD, USER_USERNAME
from tests.e2e.pages.auth_page import LoginPage

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class LiveServerInfo:
    base_url: str
    db_path: Path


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


def _attach_error_collectors(page: Page, base_url: str) -> list[str]:
    """收集页面未捕获 JS 异常与同源 console.error。"""
    errors: list[str] = []

    def _on_pageerror(err: Exception) -> None:
        errors.append(f"[pageerror] {err}")

    def _on_console(msg: ConsoleMessage) -> None:
        if msg.type != "error":
            return
        # Chromium 会把 HTTP 4xx 资源响应也打印成 console.error；登录失败的
        # 400 与 RBAC 预期的 403 是业务响应，不是页面 JS 异常。
        # 5xx 由 response 监听器单独收集，避免把正常的 4xx 误报为前端故障。
        if msg.text.startswith("Failed to load resource: the server responded with a status of"):
            return
        location_url = (msg.location or {}).get("url", "")
        # 仅断言同源脚本的 console.error；允许离线模式下第三方资源告警。
        if location_url and not location_url.startswith(base_url):
            return
        # Chromium 会把预期的 HTTP 4xx 导航/表单响应也打印成通用资源加载错误；
        # 这不是页面 JavaScript console.error。HTTP 状态由对应测试显式断言，
        # 未捕获脚本异常仍由 pageerror 收集。
        if msg.text.startswith("Failed to load resource: the server responded with a status of "):
            return
        errors.append(f"[console.error] {msg.text}")

    def _on_response(response) -> None:
        if response.status < 500:
            return
        if response.url.startswith(base_url):
            errors.append(f"[http {response.status}] {response.request.method} {response.url}")

    page.on("pageerror", _on_pageerror)
    page.on("console", _on_console)
    page.on("response", _on_response)
    return errors


def _build_storage_state(
    browser: Browser,
    base_url: str,
    context_args: dict,
    out_path: Path,
    username: str,
    password: str,
) -> Path:
    ctx = browser.new_context(**context_args)
    try:
        page = ctx.new_page()
        login_page = LoginPage(page, base_url)
        login_page.open()
        login_page.login(username, password)
        page.wait_for_url(lambda url: not url.rstrip("/").endswith("/login"))
        ctx.storage_state(path=str(out_path))
        return out_path
    finally:
        ctx.close()


@pytest.fixture(scope="session")
def live_server_info(tmp_path_factory: pytest.TempPathFactory) -> Generator[LiveServerInfo, None, None]:
    """在独立端口与临时 SQLite 库上启动 uvicorn。"""
    db_path = tmp_path_factory.mktemp("e2e_db") / "e2e.db"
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
        yield LiveServerInfo(base_url=base_url, db_path=db_path)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(scope="session")
def live_server(live_server_info: LiveServerInfo) -> str:
    return live_server_info.base_url


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict) -> dict:
    return {
        **browser_context_args,
        "viewport": {"width": 1280, "height": 800},
        "locale": "zh-CN",
    }


@pytest.fixture(scope="session")
def admin_storage_state(
    browser: Browser,
    live_server: str,
    browser_context_args: dict,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    state_path = tmp_path_factory.mktemp("e2e_auth") / "admin.json"
    return _build_storage_state(
        browser, live_server, browser_context_args, state_path, ADMIN_USERNAME, ADMIN_PASSWORD
    )


@pytest.fixture(scope="session")
def user_storage_state(
    browser: Browser,
    live_server: str,
    browser_context_args: dict,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    state_path = tmp_path_factory.mktemp("e2e_auth") / "user.json"
    return _build_storage_state(
        browser, live_server, browser_context_args, state_path, USER_USERNAME, USER_PASSWORD
    )


@pytest.fixture()
def page_errors(page: Page, live_server: str) -> Generator[list[str], None, None]:
    """针对匿名默认 `page` 夹具的 JS/控制台错误断言。"""
    errors = _attach_error_collectors(page, live_server)
    yield errors
    assert not errors, f"检测到页面异常：{errors}"


@pytest.fixture()
def admin_page(
    browser: Browser,
    live_server: str,
    browser_context_args: dict,
    admin_storage_state: Path,
) -> Generator[Page, None, None]:
    """已登录管理员身份的独立页面，自动校验零 JS 异常。"""
    ctx: BrowserContext = browser.new_context(
        **browser_context_args,
        storage_state=str(admin_storage_state),
    )
    page = ctx.new_page()
    errors = _attach_error_collectors(page, live_server)
    try:
        yield page
    finally:
        ctx.close()
    assert not errors, f"管理员页面检测到异常：{errors}"


@pytest.fixture()
def user_page(
    browser: Browser,
    live_server: str,
    browser_context_args: dict,
    user_storage_state: Path,
) -> Generator[Page, None, None]:
    """已登录普通用户身份的独立页面，自动校验零 JS 异常。"""
    ctx: BrowserContext = browser.new_context(
        **browser_context_args,
        storage_state=str(user_storage_state),
    )
    page = ctx.new_page()
    errors = _attach_error_collectors(page, live_server)
    try:
        yield page
    finally:
        ctx.close()
    assert not errors, f"普通用户页面检测到异常：{errors}"


def seed_disposable_content(db_path: Path, *, title: str, content_type: str = "anime") -> int:
    """向 E2E 隔离库写入一条一次性作品记录，并返回其 ID（供真实删除链路验证）。"""
    code = (
        "from sqlalchemy import create_engine;"
        "from sqlalchemy.orm import sessionmaker;"
        "from app import models;"
        f"eng = create_engine('sqlite:///{db_path.as_posix()}');"
        "Session = sessionmaker(bind=eng);"
        "db = Session();"
        f"item = models.Content(title={title!r}, type={content_type!r}, rating=8.0, summary='E2E disposable item');"
        "db.add(item); db.commit(); db.refresh(item);"
        "print(item.id); db.close()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
    )
    return int(result.stdout.strip().splitlines()[-1])


__all__ = [
    "ADMIN_PASSWORD",
    "ADMIN_USERNAME",
    "USER_PASSWORD",
    "USER_USERNAME",
    "LiveServerInfo",
    "seed_disposable_content",
]
