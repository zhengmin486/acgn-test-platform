"""用户头像：上传 / 替换 / 恢复默认 / 校验 / 页面展示。

覆盖：
- 游客上传跳登录；
- 合法图片：落盘为 512×512 WebP（保留透明通道、EXIF 转正）、写 users.avatar_url、页面与导航渲染 <img>；
- 替换头像：旧文件被删除，只保留新文件；
- 校验：非图片、超大文件都拒绝且不落库；
- 恢复默认：清空字段并删除文件；
- 老库补列：ensure_user_profile_columns 补 avatar_url。

图片全部用 Pillow 现场生成，不依赖外部素材与网络。
"""

import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageOps
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import crud, media
from app.config import settings
from app.database import Base, get_db
from app.main import app
from auth_helpers import USER_USERNAME, create_accounts, login_as_user


def _png(size=(300, 200), color=(200, 40, 60)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def avatar_env(tmp_path, monkeypatch):
    """独立临时库 + 临时头像目录（不碰 app/static/avatars）。"""
    monkeypatch.setattr(settings, "avatar_storage_dir", str(tmp_path / "avatars"))

    engine = create_engine(
        f"sqlite:///{tmp_path / 'avatar.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = factory()
    try:
        crud.seed_if_empty(db)
    finally:
        db.close()
    create_accounts(factory)

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app, follow_redirects=False)
    login_as_user(client)
    try:
        yield SimpleNamespace(
            client=client, factory=factory, root=tmp_path / "avatars"
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


def _account(factory):
    db = factory()
    try:
        return crud.get_user_by_username(db, USER_USERNAME)
    finally:
        db.close()


def _upload(env, data: bytes, filename: str = "me.png"):
    return env.client.post(
        "/me/avatar",
        files={"file": (filename, data, "image/png")},
        follow_redirects=False,
    )


class TestUpload:
    def test_guest_redirected(self, avatar_env):
        client = TestClient(app, follow_redirects=False)
        resp = client.post(
            "/me/avatar",
            files={"file": ("me.png", _png(), "image/png")},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=")

    def test_upload_saves_square_webp(self, avatar_env):
        resp = _upload(avatar_env, _png())
        assert resp.status_code == 303
        assert "avatar=ok" in resp.headers["location"]

        account = _account(avatar_env.factory)
        assert account.avatar_url.startswith("/avatars/avatar_u")
        assert account.avatar_url.endswith(".webp")

        path = avatar_env.root / account.avatar_url.rpartition("/")[2]
        assert path.is_file()
        with Image.open(path) as image:
            assert image.size == (512, 512)
            assert image.format == "WEBP"

    def test_page_and_nav_render_image(self, avatar_env):
        _upload(avatar_env, _png())
        page = avatar_env.client.get("/me")
        assert 'class="space-avatar space-avatar-img"' in page.text
        assert 'class="navbar-avatar"' in page.text
        assert "恢复默认" in page.text

    def test_replace_removes_old_file(self, avatar_env):
        _upload(avatar_env, _png(color=(10, 20, 30)))
        first = _account(avatar_env.factory).avatar_url
        _upload(avatar_env, _png(color=(200, 200, 10)))
        second = _account(avatar_env.factory).avatar_url

        assert first != second
        assert not (avatar_env.root / first.rpartition("/")[2]).exists()
        assert (avatar_env.root / second.rpartition("/")[2]).is_file()

    def test_rejects_non_image(self, avatar_env):
        resp = _upload(avatar_env, b"not an image at all")
        assert "avatar_err=not_image" in resp.headers["location"]
        assert _account(avatar_env.factory).avatar_url is None

    def test_rejects_oversize(self, avatar_env, monkeypatch):
        monkeypatch.setattr(settings, "avatar_upload_max_bytes", 100)
        resp = _upload(avatar_env, _png(size=(400, 400)))
        assert "avatar_err=too_big" in resp.headers["location"]
        assert _account(avatar_env.factory).avatar_url is None

    def test_default_limit_relaxed_to_10mb(self):
        assert settings.avatar_upload_max_bytes == 10 * 1024 * 1024

    def test_oversize_page_message_uses_configured_limit(self, avatar_env, monkeypatch):
        monkeypatch.setattr(settings, "avatar_upload_max_bytes", 3 * 1024 * 1024)
        resp = _upload(avatar_env, b"x" * (3 * 1024 * 1024 + 10))
        assert "avatar_err=too_big" in resp.headers["location"]
        page = avatar_env.client.get(resp.headers["location"])
        assert page.status_code == 200
        assert "3 MB" in page.text and "头像不能超过 2 MB" not in page.text

    def test_transparent_png_keeps_alpha_channel(self, avatar_env):
        buf = io.BytesIO()
        img = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
        # 中间画一块不透明红色，四角保持全透明
        for x in range(180, 420):
            for y in range(180, 420):
                img.putpixel((x, y), (220, 30, 40, 255))
        img.save(buf, "PNG")

        resp = _upload(avatar_env, buf.getvalue())
        assert "avatar=ok" in resp.headers["location"]
        account = _account(avatar_env.factory)
        path = avatar_env.root / account.avatar_url.rpartition("/")[2]
        with Image.open(path) as saved:
            rgba = saved.convert("RGBA")
            assert rgba.getpixel((10, 10))[3] == 0
            center = rgba.getpixel((256, 256))
            assert center[3] == 255 and center[0] > 200

    def test_exif_orientation_applied_before_crop(self, avatar_env):
        # 1200x600 图：左红右蓝，EXIF Orientation=6（显示时应旋转 90°，旋转后上下分布）
        base = Image.new("RGB", (1200, 600), (220, 30, 30))
        for x in range(600, 1200):
            for y in range(0, 600, 2):
                for dy in range(2):
                    base.putpixel((x, y + dy), (30, 30, 220))
        exif = Image.Exif()
        exif[274] = 6
        buf = io.BytesIO()
        base.save(buf, "JPEG", exif=exif, quality=95)

        resp = _upload(avatar_env, buf.getvalue())
        assert "avatar=ok" in resp.headers["location"]
        account = _account(avatar_env.factory)
        path = avatar_env.root / account.avatar_url.rpartition("/")[2]
        # 用 Pillow 自身的转正结果做参照，不手猜旋转方向
        with Image.open(io.BytesIO(buf.getvalue())) as raw:
            ref = ImageOps.exif_transpose(raw).convert("RGB")
        side = min(ref.width, ref.height)
        ref_sq = ref.crop(((ref.width - side) // 2, (ref.height - side) // 2,
                           (ref.width - side) // 2 + side, (ref.height - side) // 2 + side)).resize((512, 512))
        er = ref_sq.getpixel((120, 120))[0] - ref_sq.getpixel((120, 120))[2]
        ar_saved = Image.open(path).convert("RGB").getpixel((120, 120))
        sr = ar_saved[0] - ar_saved[2]
        assert abs(sr - er) < 30  # 方向若没转正，红蓝差会差几百

    def test_avif_and_bmp_upload_supported(self, avatar_env):
        for fmt, ext in (("AVIF", "avif"), ("BMP", "bmp")):
            buf = io.BytesIO()
            Image.new("RGB", (320, 480), (40, 120, 200)).save(buf, fmt)
            resp = avatar_env.client.post(
                "/me/avatar",
                files={"file": (f"me.{ext}", buf.getvalue(), f"image/{ext}")},
                follow_redirects=False,
            )
            assert "avatar=ok" in resp.headers["location"], f"{fmt} 应可上传"
            account = _account(avatar_env.factory)
            path = avatar_env.root / account.avatar_url.rpartition("/")[2]
            with Image.open(path) as saved:
                assert saved.size == (512, 512) and saved.format == "WEBP"

    def test_fake_bmp_header_rejected_by_decode(self, avatar_env):
        resp = _upload(avatar_env, b"BM" + b"\x00" * 200)
        assert "avatar_err=corrupt" in resp.headers["location"]
        assert _account(avatar_env.factory).avatar_url is None

    def test_pixel_limit_guard(self, avatar_env, monkeypatch):
        monkeypatch.setattr(settings, "avatar_max_pixels", 1000)
        resp = _upload(avatar_env, _png(size=(200, 200)))
        assert "avatar_err=pixel_limit" in resp.headers["location"]
        assert _account(avatar_env.factory).avatar_url is None
        page = avatar_env.client.get(resp.headers["location"])
        assert "分辨率过大" in page.text

    def test_space_page_wires_crop_modal_and_accepts_wide_formats(self, avatar_env):
        html = avatar_env.client.get("/me").text
        assert 'id="avatar-crop-modal"' in html
        assert 'src="/static/avatar_crop.js' in html
        assert 'href="/static/avatar_crop.css' in html
        assert 'accept="image/*,.heic,.heif"' in html
        assert 'onchange="this.form.submit()"' not in html

        js = avatar_env.client.get("/static/avatar_crop.js")
        assert js.status_code == 200 and "toBlob" in js.text


class TestDelete:
    def test_reset_removes_file(self, avatar_env):
        _upload(avatar_env, _png())
        url = _account(avatar_env.factory).avatar_url
        path = avatar_env.root / url.rpartition("/")[2]
        assert path.is_file()

        resp = avatar_env.client.post("/me/avatar/delete", follow_redirects=False)
        assert "avatar=removed" in resp.headers["location"]
        assert _account(avatar_env.factory).avatar_url is None
        assert not path.exists()

    def test_reset_without_avatar_is_fine(self, avatar_env):
        resp = avatar_env.client.post("/me/avatar/delete", follow_redirects=False)
        assert "avatar=removed" in resp.headers["location"]


class TestColumns:
    def test_legacy_users_table_gets_avatar_column(self, tmp_path):
        engine = create_engine(f"sqlite:///{tmp_path / 'legacy_users.db'}")
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "CREATE TABLE users (id INTEGER PRIMARY KEY,"
                        " username VARCHAR(50) NOT NULL)"
                    )
                )
            added = crud.ensure_user_profile_columns(engine)
            assert "avatar_url" in added
            assert crud.ensure_user_profile_columns(engine) == []
        finally:
            engine.dispose()


def test_remove_avatar_file_ignores_foreign_urls():
    assert media.remove_avatar_file(None) is False
    assert media.remove_avatar_file("https://example.com/x.webp") is False
    assert media.remove_avatar_file("/covers/cover_1.jpg") is False
    assert media.remove_avatar_file("/avatars/../secret.webp") is False
