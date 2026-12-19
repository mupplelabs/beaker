from __future__ import annotations

from html.parser import HTMLParser
import io
import json
from pathlib import Path
import sqlite3

from alembic import command
from alembic.config import Config as AlembicConfig
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import User
from app.services import (
    AiJobService,
    AuthService,
    AvatarService,
    InventoryService,
    ProjectService,
    WikiIndexService,
    get_i18n_service,
    get_theme_loader_service,
)
from app.services.theme_service import build_custom_theme_css


def _extract_xdata_attributes(html_text: str) -> list[str]:
    found: list[str] = []

    class _XDataParser(HTMLParser):
        def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
            for k, v in attrs:
                if k == "x-data" and v is not None:
                    found.append(v.strip())

    parser = _XDataParser()
    parser.feed(html_text)
    return found


def _make_image_bytes(
    fmt: str = "PNG",
    width: int = 640,
    height: int = 320,
    color: tuple[int, ...] = (37, 99, 235),
) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_i18n_profile_key_parity() -> None:
    repo_root = get_settings().repo_root
    en_data = json.loads((repo_root / "app" / "locales" / "en.json").read_text(encoding="utf-8"))
    de_data = json.loads((repo_root / "app" / "locales" / "de.json").read_text(encoding="utf-8"))

    assert "profile" in en_data and "profile" in de_data
    assert set(en_data["profile"].keys()) == set(de_data["profile"].keys())
    assert en_data["nav"]["profile_settings"] == "Profile & Settings"
    assert de_data["nav"]["profile_settings"] == "Profil & Einstellungen"


def test_alembic_0014_migration_on_existing_and_fresh_sqlite_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    alembic_ini = repo_root / "alembic.ini"

    # 1. Fresh DB -> upgrade head
    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{fresh_db}")
    get_settings.cache_clear()
    cfg_fresh = AlembicConfig(str(alembic_ini))
    command.upgrade(cfg_fresh, "head")

    with sqlite3.connect(fresh_db) as conn:
        cols = {row[1]: row for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert {"bio", "avatar_type", "avatar_value", "avatar_color", "theme_preference"}.issubset(cols.keys())

    # 2. Existing pre-0014 DB with user data -> upgrade head -> downgrade -> upgrade head
    existing_db = tmp_path / "existing_0013.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{existing_db}")
    get_settings.cache_clear()
    cfg_existing = AlembicConfig(str(alembic_ini))
    command.upgrade(cfg_existing, "0013_add_location_hierarchy_type")

    with sqlite3.connect(existing_db) as conn:
        conn.execute("INSERT INTO roles (id, name, description, permissions) VALUES (1, 'member', 'Member', '[]')")
        conn.execute(
            "INSERT INTO users (id, username, display_name, role_id, is_active, created_at) "
            "VALUES (7, 'legacy_maker', 'Legacy Maker', 1, 1, '2026-12-01T10:00:00Z')"
        )
        conn.commit()

    command.upgrade(cfg_existing, "head")
    with sqlite3.connect(existing_db) as conn:
        row = conn.execute(
            "SELECT username, bio, avatar_type, avatar_value, avatar_color, theme_preference FROM users WHERE id = 7"
        ).fetchone()
        assert row == ("legacy_maker", None, "initials", None, None, None)

    command.downgrade(cfg_existing, "0013_add_location_hierarchy_type")
    with sqlite3.connect(existing_db) as conn:
        cols_after_down = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert "bio" not in cols_after_down
        assert "avatar_type" not in cols_after_down
        assert "avatar_color" not in cols_after_down

    command.upgrade(cfg_existing, "head")
    get_settings.cache_clear()


@pytest.fixture()
async def local_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_sprint2f.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("SECRET_KEY", "sprint2f-test-secret-key")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    get_i18n_service().reload()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()

    # Create a custom theme to test custom-theme preference sync
    custom_themes_dir = data_dir / "custom_themes"
    custom_themes_dir.mkdir(parents=True, exist_ok=True)
    (custom_themes_dir / "amber-bench.css").write_text(
        build_custom_theme_css(name="Amber Bench", base="dark"),
        encoding="utf-8",
    )
    get_theme_loader_service().reload_themes()

    session_factory = get_session_factory()
    users: dict[str, int] = {}
    async with session_factory() as session:
        await AuthService.bootstrap_startup(session)
        roles_map = await AuthService.ensure_default_roles(session)
        await session.commit()
        await InventoryService.bootstrap_starter_taxonomy(session)
        await WikiIndexService.seed_system_categories(session)

        admin_u = await AuthService.create_user(
            session,
            username="ada_admin",
            display_name="Ada Lovelace",
            role_id=int(roles_map["admin"].id),
            password="ada-secret-password",
            kiosk_pin="1234",
        )
        member_u = await AuthService.create_user(
            session,
            username="max_maker",
            display_name="Max Maker",
            role_id=int(roles_map["member"].id),
            password="max-initial-password",
        )
        # Set a read-only RFID UID on max_maker to verify display on /profile
        db_max = await session.get(User, member_u.id)
        assert db_max is not None
        db_max.rfid_uid = "04:A2:9F:11:CC"
        await session.commit()

        assert admin_u.id is not None and member_u.id is not None
        users["ada_admin"] = int(admin_u.id)
        users["max_maker"] = int(member_u.id)

    app = create_app()
    yield {"app": app, "users": users, "data_dir": data_dir}

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_profile_rbac_guest_redirect_and_auth_disabled_redirect(
    local_auth_env: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = local_auth_env["app"]
    transport = ASGITransport(app=app)

    # 1. Unauthenticated / guest access in AUTH_MODE=local -> /login?next=/profile
    async with AsyncClient(transport=transport, base_url="http://testserver") as guest_client:
        get_resp = await guest_client.get("/profile", follow_redirects=False)
        assert get_resp.status_code == 303
        assert get_resp.headers["location"] == "/login?next=/profile"

        htmx_resp = await guest_client.post(
            "/profile/identity",
            data={"display_name": "Hacked"},
            headers={"HX-Request": "true"},
            follow_redirects=False,
        )
        assert htmx_resp.status_code == 401
        assert htmx_resp.headers["HX-Redirect"] == "/login?next=/profile"

        # Guest dashboard shows guest outline avatar and NO /profile link in dropdown
        dash = await guest_client.get("/")
        assert dash.status_code == 200
        assert 'data-avatar-type="guest"' in dash.text
        assert 'id="dropdown-profile-link"' not in dash.text

    # 2. AUTH_MODE=disabled -> /profile redirects cleanly to /
    disabled_dir = tmp_path / "disabled_data"
    disabled_db = f"sqlite+aiosqlite:///{disabled_dir / 'disabled.db'}"
    monkeypatch.setenv("DATA_DIR", str(disabled_dir))
    monkeypatch.setenv("DATABASE_URL", disabled_db)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()
    await configure_engine(disabled_db)
    await init_db()
    async with get_session_factory()() as session:
        await AuthService.bootstrap_defaults(session)

    disabled_app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=disabled_app),
        base_url="http://testserver",
    ) as dis_client:
        dis_resp = await dis_client.get("/profile", follow_redirects=False)
        assert dis_resp.status_code == 303
        assert dis_resp.headers["location"] == "/"

        dis_dash = await dis_client.get("/")
        assert dis_dash.status_code == 200
        assert 'id="dropdown-profile-link"' not in dis_dash.text


@pytest.mark.asyncio
async def test_profile_identity_avatar_upload_presets_reset_and_validation(
    local_auth_env: dict[str, object],
) -> None:
    app = local_auth_env["app"]
    users = local_auth_env["users"]  # type: ignore[assignment]
    data_dir: Path = local_auth_env["data_dir"]  # type: ignore[assignment]
    max_uid = users["max_maker"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        login_res = await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )
        assert login_res.status_code == 200

        # 1. Load /profile: initials avatar ("MM"), 8 workshop presets, RFID UID badge, header link, intact x-data
        prof_page = await client.get("/profile")
        assert prof_page.status_code == 200
        xdata_attrs = _extract_xdata_attributes(prof_page.text)
        assert any("activeTab: 'profile'" in xd and "selectTab(tabKey)" in xd for xd in xdata_attrs)
        assert any("bioText: ''" in xd and "previewDataUrl: ''" in xd for xd in xdata_attrs)
        for xd in xdata_attrs:
            assert not xd.startswith("{") or xd.endswith("}"), f"Truncated x-data attribute: {xd!r}"
        assert 'id="dropdown-profile-link"' in prof_page.text
        assert 'href="/profile"' in prof_page.text
        assert 'data-avatar-type="initials"' in prof_page.text
        assert 'data-avatar-initials="MM"' in prof_page.text
        assert "04:A2:9F:11:CC" in prof_page.text
        presets = AvatarService.list_presets()
        assert len(presets) == 9
        assert presets[0].id == "account"
        for preset in presets:
            assert f'data-preset-id="{preset.id}"' in prof_page.text
        assert "PNG, JPEG, WebP (max. 2 MB) or SVG icon (max. 256 KB)" in prof_page.text

        # 2. Update display_name & bio (including quotes) via HTMX (includes OOB header + sidebar swap)
        bio_text = 'Analog "synth" repairs, \'SMD\' hot-air rework & custom KiCad footprints.'
        upd_resp = await client.post(
            "/profile/identity",
            data={"display_name": "Maximilian Bench", "bio": bio_text},
            headers={"HX-Request": "true"},
        )
        assert upd_resp.status_code == 200
        assert "Maximilian Bench" in upd_resp.text
        assert "custom KiCad footprints." in upd_resp.text
        assert 'id="topbar-user-avatar-slot"' in upd_resp.text
        assert 'hx-swap-oob="true"' in upd_resp.text
        reloaded_prof = await client.get("/profile")
        for xd in _extract_xdata_attributes(reloaded_prof.text):
            assert not xd.startswith("{") or xd.endswith("}"), f"Truncated x-data after quote bio: {xd!r}"

        # Bio > 500 chars is rejected cleanly
        too_long_bio = await client.post(
            "/profile/identity",
            data={"display_name": "Maximilian Bench", "bio": "x" * 501},
        )
        assert too_long_bio.status_code == 400
        assert 'data-testid="profile-identity-error"' in too_long_bio.text

        # 3. Upload rectangular 640x320 PNG -> center-cropped & scaled to 256x256 px, served via /avatars/{id}?v=...
        png_bytes = _make_image_bytes("PNG", width=640, height=320, color=(16, 185, 129, 255))
        up_resp = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("bench_portrait.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        assert up_resp.status_code == 200
        assert 'data-avatar-type="upload"' in up_resp.text
        assert f"/avatars/{max_uid}?v=" in up_resp.text

        avatar_files = list((data_dir / "avatars").glob(f"u{max_uid}_*"))
        assert len(avatar_files) == 1
        with Image.open(avatar_files[0]) as saved_img:
            assert saved_img.size == (256, 256)

        serve_resp = await client.get(f"/avatars/{max_uid}?v=bust1")
        assert serve_resp.status_code == 200
        assert serve_resp.headers["content-type"] == "image/png"
        assert "max-age=86400" in serve_resp.headers["cache-control"]
        assert serve_resp.headers["x-content-type-options"] == "nosniff"

        # 4. Reject > 2 MB upload and unsupported SVG upload
        oversize_bytes = b"\x89PNG\r\n\x1a\n" + (b"0" * (2 * 1024 * 1024 + 64))
        oversize_resp = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("huge.png", oversize_bytes, "image/png")},
        )
        assert oversize_resp.status_code == 400
        assert "2 MB" in oversize_resp.text

        svg_attempt = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        svg_resp = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("evil.svg", svg_attempt, "image/svg+xml")},
        )
        assert svg_resp.status_code == 400
        assert 'data-testid="profile-identity-error"' in svg_resp.text

        # 5. Switch to workshop SVG preset ("oscilloscope") -> deletes previous uploaded file from disk
        preset_resp = await client.post(
            "/profile/avatar/preset",
            data={"preset_id": "oscilloscope"},
            headers={"HX-Request": "true"},
        )
        assert preset_resp.status_code == 200
        assert 'data-avatar-type="preset"' in preset_resp.text
        assert 'data-avatar-preset="oscilloscope"' in preset_resp.text
        assert list((data_dir / "avatars").glob(f"u{max_uid}_*")) == []
        assert (await client.get(f"/avatars/{max_uid}")).status_code == 404

        # 6. Reset back to initials monogram ("MB")
        reset_resp = await client.post(
            "/profile/avatar/reset",
            headers={"HX-Request": "true"},
        )
        assert reset_resp.status_code == 200
        assert 'data-avatar-type="initials"' in reset_resp.text
        assert 'data-avatar-initials="MB"' in reset_resp.text


@pytest.mark.asyncio
async def test_profile_password_argon2id_kiosk_pin_and_theme_locale_sync(
    local_auth_env: dict[str, object],
) -> None:
    app = local_auth_env["app"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )

        # 1. Password change validation (wrong current password & mismatch)
        wrong_pw = await client.post(
            "/profile/password",
            data={
                "current_password": "wrong-password",
                "new_password": "new-strong-password",
                "confirm_password": "new-strong-password",
            },
        )
        assert wrong_pw.status_code == 400
        assert "Current password is incorrect" in wrong_pw.text

        mismatch_pw = await client.post(
            "/profile/password",
            data={
                "current_password": "max-initial-password",
                "new_password": "new-strong-password",
                "confirm_password": "different-password",
            },
        )
        assert mismatch_pw.status_code == 400
        assert "do not match" in mismatch_pw.text

        # Valid password update (Argon2id)
        ok_pw = await client.post(
            "/profile/password",
            data={
                "current_password": "max-initial-password",
                "new_password": "max-updated-password-99",
                "confirm_password": "max-updated-password-99",
            },
            headers={"HX-Request": "true"},
        )
        assert ok_pw.status_code == 200
        assert 'data-testid="profile-password-saved"' in ok_pw.text

        # Old password rejected, new password accepted
        old_login = await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )
        assert old_login.status_code == 401
        new_login = await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-updated-password-99"},
        )
        assert new_login.status_code == 200

        # 2. Kiosk PIN: reject invalid format & duplicate PIN ("1234" belongs to ada_admin), accept unique PIN
        bad_pin = await client.post("/profile/pin", data={"kiosk_pin": "12ab"})
        assert bad_pin.status_code == 400

        dup_pin = await client.post("/profile/pin", data={"kiosk_pin": "1234"})
        assert dup_pin.status_code == 400
        assert 'data-testid="profile-pin-error"' in dup_pin.text

        ok_pin = await client.post(
            "/profile/pin",
            data={"kiosk_pin": "7391"},
            headers={"HX-Request": "true"},
        )
        assert ok_pin.status_code == 200
        assert 'data-testid="profile-pin-saved"' in ok_pin.text

        # Sign in via Kiosk PIN -> top-header renders user_avatar + auto-logout countdown pill
        pin_login = await client.post("/api/auth/pin", json={"pin": "7391"})
        assert pin_login.status_code == 200
        kiosk_dash = await client.get("/")
        assert kiosk_dash.status_code == 200
        assert 'id="topbar-idle-countdown"' in kiosk_dash.text
        assert 'id="topbar-user-avatar-slot"' in kiosk_dash.text

        # Delete Kiosk PIN
        del_pin = await client.post("/profile/pin/delete", headers={"HX-Request": "true"})
        assert del_pin.status_code == 200
        assert (await client.post("/api/auth/pin", json={"pin": "7391"})).status_code == 401

        # 3. Theme & Locale preference sync (custom theme "amber-bench" + Deutsch "de")
        pref_resp = await client.post(
            "/profile/preferences",
            data={"theme_preference": "amber-bench", "locale_preference": "de"},
            headers={"HX-Request": "true"},
        )
        assert pref_resp.status_code == 200
        assert "HX-Redirect" in pref_resp.headers
        assert "saved=preferences_updated" in pref_resp.headers["HX-Redirect"]

        de_profile = await client.get("/profile?tab=preferences")
        assert de_profile.status_code == 200
        assert 'lang="de"' in de_profile.text
        assert 'data-theme-mode="amber-bench"' in de_profile.text
        assert 'data-custom-theme="amber-bench"' in de_profile.text
        assert "Persönliche Einstellungen" in de_profile.text

        # Top-bar /lang/en switch synchronizes back to User.locale
        await client.get("/lang/en?next=/profile", follow_redirects=False)
        en_profile = await client.get("/profile?tab=preferences")
        assert 'lang="en"' in en_profile.text
        assert '<option value="en" selected>' in en_profile.text


@pytest.mark.asyncio
async def test_avatar_and_bio_integration_in_wiki_and_projects(
    local_auth_env: dict[str, object],
) -> None:
    app = local_auth_env["app"]
    users = local_auth_env["users"]  # type: ignore[assignment]
    ada_id = users["ada_admin"]
    max_id = users["max_maker"]

    session_factory = get_session_factory()
    async with session_factory() as session:
        ada = await session.get(User, ada_id)
        max_u = await session.get(User, max_id)
        assert ada is not None and max_u is not None
        ada.avatar_type = "preset"
        ada.avatar_value = "soldering_iron"
        ada.bio = "Lead RF engineer & SMD soldering mentor."
        max_u.avatar_type = "preset"
        max_u.avatar_value = "microchip"
        max_u.bio = "FPGA synthesis & logic analyzer specialist."
        await session.commit()

        proj = await ProjectService.create_project(
            session,
            name="Modular Eurorack VCO",
            description="Precision 1V/oct analog oscillator",
            visibility="public",
            owner_user_id=ada_id,
        )
        assert proj.id is not None
        proj_id = int(proj.id)
        await ProjectService.add_collaborator(
            session,
            proj_id,
            user_id=max_id,
            role="editor",
        )

        await WikiIndexService.save_page(
            session,
            title="Eurorack VCO Calibration Guide",
            slug="eurorack-vco-calibration",
            body="Trim RV1 for 1.000V per octave tracking.",
            page_type="guide",
            visibility="public",
            owner_user_id=ada_id,
        )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )

        # 1. LMWiki reader metadata line renders Ada's preset avatar & display name
        wiki_resp = await client.get("/wiki/eurorack-vco-calibration")
        assert wiki_resp.status_code == 200
        assert 'data-testid="wiki-reader-author"' in wiki_resp.text
        assert 'data-avatar-preset="soldering_iron"' in wiki_resp.text
        assert "Ada Lovelace" in wiki_resp.text

        # 2. Projects overview (/projects) renders compact overlapping avatar stack with bio popovers
        proj_list = await client.get("/projects")
        assert proj_list.status_code == 200
        assert f'data-testid="project-avatar-stack-{proj_id}"' in proj_list.text
        assert 'data-avatar-preset="soldering_iron"' in proj_list.text
        assert 'data-avatar-preset="microchip"' in proj_list.text
        assert "Lead RF engineer &amp; SMD soldering mentor." in proj_list.text
        assert "FPGA synthesis &amp; logic analyzer specialist." in proj_list.text

        # 3. Project detail (/projects/{id}) Manage Access list renders avatars + "Wer bin ich" bio
        proj_detail = await client.get(f"/projects/{proj_id}?tab=settings")
        assert proj_detail.status_code == 200
        assert 'data-testid="project-detail-avatar-stack"' in proj_detail.text
        assert 'data-testid="project-owner-access-row"' in proj_detail.text
        assert 'data-collaborator-username="max_maker"' in proj_detail.text
        assert "FPGA synthesis &amp; logic analyzer specialist." in proj_detail.text


@pytest.mark.asyncio
async def test_avatar_validation_never_triggers_guru_meditation_and_root_health_200(
    local_auth_env: dict[str, object],
) -> None:
    import shutil
    import subprocess
    from pathlib import Path

    app = local_auth_env["app"]
    gif_bytes = _make_image_bytes("GIF", width=32, height=32, color=(255, 0, 0, 255))
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"></svg>'
    oversize_png = b"\x89PNG\r\n\x1a\n" + (b"0" * (2 * 1024 * 1024 + 128))
    oversize_gif = gif_bytes + (b"0" * (2 * 1024 * 1024 + 128))

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # GET /api/health returns 200 OK even before login
        health_resp = await client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"

        # Sign in as admin to guarantee guru_meditation_enabled=true, then test as max_maker
        await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin-secret-password"},
        )
        await client.post(
            "/admin/settings/appearance",
            data={"guru_meditation_present": "1", "guru_meditation_enabled": "true"},
            headers={"HX-Request": "true"},
        )
        await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )

        # 1. English validation errors (HTMX & full-page 400): inline alert only, NEVER Guru Meditation
        client.cookies.set("beaker_locale", "en")
        await client.post("/api/locale/en")
        hx_oversize_en = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("huge.png", oversize_png, "image/png")},
            headers={"HX-Request": "true"},
        )
        assert hx_oversize_en.status_code == 200
        assert 'data-testid="profile-identity-error"' in hx_oversize_en.text
        assert "2 MB" in hx_oversize_en.text
        assert "data-error-banner" not in hx_oversize_en.text

        full_invalid_en = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("anim.gif", gif_bytes, "image/gif")},
        )
        assert full_invalid_en.status_code == 400
        assert 'data-testid="profile-identity-error"' in full_invalid_en.text
        assert "Unsupported image format" in full_invalid_en.text
        assert "data-error-banner" not in full_invalid_en.text
        guru_idx = full_invalid_en.text.index('id="guru-meditation-bar"')
        guru_open_tag = full_invalid_en.text[guru_idx : full_invalid_en.text.index(">", guru_idx) + 1]
        assert "hidden" in guru_open_tag

        full_empty_svg_en = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("empty.svg", svg_bytes, "image/svg+xml")},
        )
        assert full_empty_svg_en.status_code == 400
        assert 'data-testid="profile-identity-error"' in full_empty_svg_en.text
        assert "data-error-banner" not in full_empty_svg_en.text

        # 2. German validation errors (GIF, oversize GIF, and > 2 MB PNG): localized DE messages, no Guru Meditation
        client.cookies.set("beaker_locale", "de")
        await client.post("/api/locale/de")
        hx_gif_de = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("anim.gif", gif_bytes, "image/gif")},
            headers={"HX-Request": "true"},
        )
        assert hx_gif_de.status_code == 200
        assert 'data-testid="profile-identity-error"' in hx_gif_de.text
        assert "Nicht unterstütztes Bildformat" in hx_gif_de.text
        assert "data-error-banner" not in hx_gif_de.text

        hx_oversize_gif_de = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("huge_anim.gif", oversize_gif, "image/gif")},
            headers={"HX-Request": "true"},
        )
        assert hx_oversize_gif_de.status_code == 200
        assert "Nicht unterstütztes Bildformat" in hx_oversize_gif_de.text
        assert "data-error-banner" not in hx_oversize_gif_de.text

        full_oversize_de = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("huge.png", oversize_png, "image/png")},
        )
        assert full_oversize_de.status_code == 400
        assert "zu groß (max. 2 MB)" in full_oversize_de.text
        guru_de_idx = full_oversize_de.text.index('id="guru-meditation-bar"')
        guru_de_tag = full_oversize_de.text[guru_de_idx : full_oversize_de.text.index(">", guru_de_idx) + 1]
        assert "hidden" in guru_de_tag

    # 3. Node JS runtime check: strict Guru Meditation triggers & avatar client precheck
    node_bin = shutil.which("node")
    if node_bin:
        repo_root = Path(__file__).resolve().parents[1]
        js_script = """
        const fs = require("fs");
        const crypto = require("crypto");
        const docListeners = {};
        const winListeners = {};
        const codeNode = { textContent: "Guru Meditation #00000000.00000000" };
        const guruBarAttrs = { hidden: "hidden" };
        const guruBar = {
          hidden: true,
          getAttribute: (k) => (k in guruBarAttrs ? guruBarAttrs[k] : null),
          setAttribute: (k, v) => { guruBarAttrs[k] = String(v); },
          removeAttribute: (k) => { delete guruBarAttrs[k]; },
          querySelector: (sel) => (sel === "[data-guru-code-line]" ? codeNode : null),
        };
        const validationBanner = {
          hidden: false,
          style: {},
          getAttribute: (k) => (k === "data-error-banner" ? "system-alert" : null),
        };
        const rootAttrs = { "data-error-style": "guru", "data-theme-mode": "dark" };
        let nextFetchAction = () => Promise.resolve({ status: 422, headers: { get: () => "" } });

        global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
        global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
        global.document = {
          readyState: "complete",
          documentElement: {
            getAttribute: (k) => rootAttrs[k] || null,
            setAttribute: (k, v) => { rootAttrs[k] = String(v); },
            removeAttribute: (k) => { delete rootAttrs[k]; },
          },
          head: { appendChild() {} },
          body: { appendChild() {}, dispatchEvent() {} },
          createElement: () => ({
            style: {},
            classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
            setAttribute() {},
            removeAttribute() {},
            getAttribute: () => null,
            appendChild() {},
            addEventListener() {},
          }),
          querySelector: () => null,
          querySelectorAll: (sel) => (sel === "[data-error-banner]" ? [validationBanner] : []),
          getElementById: (id) => {
            if (id === "guru-meditation-bar") return guruBar;
            if (id === "guru-meditation-code") return codeNode;
            return null;
          },
          addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
          dispatchEvent: (ev) => { (docListeners[ev.type] || []).forEach((fn) => fn(ev)); },
        };
        global.window = {
          crypto: { randomUUID: () => crypto.randomUUID() },
          document: global.document,
          fetch: (...args) => nextFetchAction(...args),
          BEAKER_I18N: {
            profile: {
              error_avatar_empty: "Leer",
              error_avatar_too_large: "Zu groß (max. 2 MB)",
              error_avatar_svg_too_large: "SVG zu groß (max. 256 KB)",
              error_avatar_invalid_format: "Ungültiges Format",
            },
          },
          BEAKER_ERROR_BANNER_STYLE: "guru",
          BEAKER_DEFAULT_THEME: "dark",
          BEAKER_THEMES: {},
          matchMedia: () => ({ matches: true, addEventListener() {} }),
          addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
          dispatchEvent: (ev) => { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
        };
        global.Alpine = { data() {} };

        eval(fs.readFileSync("app/static/js/beaker.js", "utf8"));

        (async () => {
          // A) Non-system banner + HTMX 400/422 + fetch 422 MUST NOT trigger Guru Meditation
          window.syncGuruMeditationBar();
          if (guruBar.hidden !== true) throw new Error("Validation banner must not trigger Guru Meditation");

          global.document.dispatchEvent({ type: "htmx:responseError", detail: { xhr: { status: 400 } } });
          global.document.dispatchEvent({ type: "htmx:responseError", detail: { xhr: { status: 422 } } });
          await window.fetch("/profile/avatar/upload");
          if (guruBar.hidden !== true) throw new Error("400/422 must never trigger Guru Meditation");

          // B) Client avatar precheck blocks > 2 MB and SVG/GIF before submitting
          let submitted = 0;
          const errSpan = { textContent: "" };
          const inlineAlert = {
            hidden: true,
            style: { display: "none" },
            removeAttribute() {},
            querySelector: (sel) => (sel === "[data-profile-error-text]" ? errSpan : null),
          };
          const pane = {
            querySelector: (sel) => (sel === '[data-testid="profile-identity-error"]' ? inlineAlert : null),
            querySelectorAll: () => [],
          };
          const makeInput = (file) => ({
            files: [file],
            value: file.name,
            dataset: {},
            form: { requestSubmit: () => { submitted += 1; } },
            closest: (sel) => (sel === "#profile-pane-identity" ? pane : null),
          });

          const okGif = window.handleProfileAvatarFileChange(makeInput({ name: "bad.gif", type: "image/gif", size: 512 }));
          if (okGif !== false || submitted !== 0 || errSpan.textContent !== "Ungültiges Format") {
            throw new Error("Expected GIF precheck rejection, got: " + errSpan.textContent);
          }
          const okBigSvg = window.handleProfileAvatarFileChange(makeInput({ name: "huge.svg", type: "image/svg+xml", size: 256 * 1024 + 1 }));
          if (okBigSvg !== false || submitted !== 0 || errSpan.textContent !== "SVG zu groß (max. 256 KB)") {
            throw new Error("Expected >256KB SVG precheck rejection, got: " + errSpan.textContent);
          }
          const okBig = window.handleProfileAvatarFileChange(makeInput({ name: "big.png", type: "image/png", size: 2 * 1024 * 1024 + 1 }));
          if (okBig !== false || submitted !== 0 || errSpan.textContent !== "Zu groß (max. 2 MB)") {
            throw new Error("Expected >2MB precheck rejection, got: " + errSpan.textContent);
          }
          if (guruBar.hidden !== true) throw new Error("Client precheck alert must not trigger Guru Meditation");

          const okPng = window.handleProfileAvatarFileChange(makeInput({ name: "ok.png", type: "image/png", size: 4096 }));
          if (okPng !== true || submitted !== 1) throw new Error("Expected valid PNG to submit");
          const okSvg = window.handleProfileAvatarFileChange(makeInput({ name: "ok.svg", type: "image/svg+xml", size: 2048 }));
          if (okSvg !== true || submitted !== 2) throw new Error("Expected valid <=256KB SVG to submit");

          // C) Genuine HTTP 500, network failure, and explicit system-error DO trigger Guru Meditation
          global.document.dispatchEvent({ type: "htmx:responseError", detail: { xhr: { status: 502 } } });
          if (guruBar.hidden !== false) throw new Error("Expected HTTP 502 to trigger Guru Meditation");
          window.clearBeakerSystemError();
          if (guruBar.hidden !== true) throw new Error("Expected clearBeakerSystemError to hide bar");

          nextFetchAction = () => Promise.reject(new TypeError("Failed to fetch"));
          let threw = false;
          try { await window.fetch("/api/items"); } catch (_e) { threw = true; }
          if (!threw || guruBar.hidden !== false) throw new Error("Expected fetch network error to trigger Guru Meditation");
          window.clearBeakerSystemError();

          global.window.dispatchEvent(new global.CustomEvent("system-error", { detail: { reason: "AI provider unreachable" } }));
          if (guruBar.hidden !== false) throw new Error("Expected explicit system-error event to trigger Guru Meditation");

          console.log("AVATAR_GURU_GUARD_OK");
        })().catch((err) => { console.error(err); process.exit(1); });
        """
        proc = subprocess.run(
            [node_bin, "-e", js_script],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Node check failed: {proc.stderr or proc.stdout}"
        assert "AVATAR_GURU_GUARD_OK" in proc.stdout


@pytest.mark.asyncio
async def test_svg_avatar_upload_sanitization_account_preset_and_accent_colors(
    local_auth_env: dict[str, object],
) -> None:
    app = local_auth_env["app"]
    users = local_auth_env["users"]  # type: ignore[assignment]
    data_dir: Path = local_auth_env["data_dir"]  # type: ignore[assignment]
    ada_id = users["ada_admin"]
    max_id = users["max_maker"]

    session_factory = get_session_factory()
    async with session_factory() as session:
        proj = await ProjectService.create_project(
            session,
            name="SVG Accent Bench Supply",
            description="Dual-rail linear bench PSU",
            visibility="public",
            owner_user_id=max_id,
        )
        assert proj.id is not None
        proj_id = int(proj.id)
        await ProjectService.add_collaborator(session, proj_id, user_id=ada_id, role="viewer")
        await WikiIndexService.save_page(
            session,
            title="Bench PSU Ripple Test",
            slug="bench-psu-ripple-test",
            body="Measure RMS ripple under 2A load.",
            page_type="guide",
            visibility="public",
            owner_user_id=max_id,
        )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        login_res = await client.post(
            "/api/auth/login",
            json={"username": "max_maker", "password": "max-initial-password"},
        )
        assert login_res.status_code == 200

        # 1. Select new classic "account" preset (first in Workshop icon presets)
        acc_resp = await client.post(
            "/profile/avatar/preset",
            data={"preset_id": "account"},
            headers={"HX-Request": "true"},
        )
        assert acc_resp.status_code == 200
        assert 'data-avatar-type="preset"' in acc_resp.text
        assert 'data-avatar-preset="account"' in acc_resp.text
        assert 'data-accent-enabled="true"' in acc_resp.text

        # 2. Apply curated Accent Color (#059669 Emerald) -> reflected on /profile, Top-Header OOB, Projects & LMWiki
        color_resp = await client.post(
            "/profile/avatar/color",
            data={"avatar_color": "#059669"},
            headers={"HX-Request": "true"},
        )
        assert color_resp.status_code == 200
        assert 'data-avatar-color="#059669"' in color_resp.text
        assert "--avatar-accent: #059669;" in color_resp.text
        assert 'id="topbar-user-avatar-slot"' in color_resp.text

        # Reject arbitrary unlisted color hex / CSS injection attempt
        bad_color = await client.post(
            "/profile/avatar/color",
            data={"avatar_color": "#123456;background:url(evil)"},
        )
        assert bad_color.status_code == 400
        assert 'data-testid="profile-identity-error"' in bad_color.text

        # 3. Reject malicious SVG uploads (<script> alongside valid path, XXE <!ENTITY>, and >256 KB SVG)
        script_with_path_svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            b'<script>fetch("https://evil.invalid")</script>'
            b'<circle cx="12" cy="12" r="8"/></svg>'
        )
        rej_script = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("trojan.svg", script_with_path_svg, "image/svg+xml")},
        )
        assert rej_script.status_code == 400
        assert 'data-testid="profile-identity-error"' in rej_script.text

        xxe_svg = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0h10"/></svg>'
        )
        rej_xxe = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("xxe.svg", xxe_svg, "image/svg+xml")},
        )
        assert rej_xxe.status_code == 400

        oversize_svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            + (b'<path d="M1 1h2"/>' * 16000)
            + b"</svg>"
        )
        assert len(oversize_svg) > 256 * 1024
        rej_big_svg = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("huge_icon.svg", oversize_svg, "image/svg+xml")},
        )
        assert rej_big_svg.status_code == 400
        assert "256 KB" in rej_big_svg.text

        # 4. Upload dirty SVG containing on* handlers, <foreignObject>, external xlink:href, javascript: link & hardcoded hex stroke
        dirty_svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            b'width="48px" height="48px" onload="alert(1)">'
            b'<foreignObject width="20" height="20"><body xmlns="http://www.w3.org/1999/xhtml">XSS</body></foreignObject>'
            b'<image href="https://evil.invalid/track.png" xlink:href="https://evil.invalid/track.png"/>'
            b'<a href="javascript:alert(2)" xlink:href="javascript:alert(3)">'
            b'<path d="M8 24h32M24 8v32" style="fill:none;stroke:#ff0055;stroke-width:3" onclick="evil()"/>'
            b"</a>"
            b"</svg>"
        )
        ok_svg_resp = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("custom_crosshair.svg", dirty_svg, "image/svg+xml")},
            headers={"HX-Request": "true"},
        )
        assert ok_svg_resp.status_code == 200
        assert 'data-avatar-type="upload_svg"' in ok_svg_resp.text
        assert 'data-avatar-uploaded-svg="true"' in ok_svg_resp.text
        assert "ns0:" not in ok_svg_resp.text
        assert "<path " in ok_svg_resp.text
        assert 'data-avatar-color="#059669"' in ok_svg_resp.text
        assert 'data-accent-enabled="true"' in ok_svg_resp.text

        saved_svgs = list((data_dir / "avatars").glob(f"u{max_id}_*.svg"))
        assert len(saved_svgs) == 1
        stored_svg_text = saved_svgs[0].read_text(encoding="utf-8")
        assert "onload" not in stored_svg_text
        assert "onclick" not in stored_svg_text
        assert "foreignObject" not in stored_svg_text
        assert "javascript:" not in stored_svg_text
        assert "evil.invalid" not in stored_svg_text
        assert "#ff0055" not in stored_svg_text
        assert 'stroke="currentColor"' in stored_svg_text
        assert 'fill="none"' in stored_svg_text
        assert 'viewBox="0 0 48 48"' in stored_svg_text

        # Served /avatars/{id} includes strict CSP sandbox & image/svg+xml
        raw_svg_get = await client.get(f"/avatars/{max_id}?v=svg1")
        assert raw_svg_get.status_code == 200
        assert "image/svg+xml" in raw_svg_get.headers["content-type"]
        assert "sandbox" in raw_svg_get.headers["content-security-policy"]

        # 5. Projects & LMWiki render the uploaded SVG inline with Max's #059669 accent color
        proj_page = await client.get("/projects")
        assert proj_page.status_code == 200
        assert 'data-avatar-type="upload_svg"' in proj_page.text
        assert 'data-avatar-color="#059669"' in proj_page.text

        wiki_page = await client.get("/wiki/bench-psu-ripple-test")
        assert wiki_page.status_code == 200
        assert 'data-avatar-type="upload_svg"' in wiki_page.text
        assert 'data-avatar-color="#059669"' in wiki_page.text

        # 6. Uploading a raster PNG disables accent color swatches & cleans up old .svg file
        png_bytes = _make_image_bytes("PNG", width=200, height=200, color=(37, 99, 235, 255))
        raster_resp = await client.post(
            "/profile/avatar/upload",
            files={"avatar_file": ("photo.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        assert raster_resp.status_code == 200
        assert 'data-avatar-type="upload"' in raster_resp.text
        assert 'data-accent-enabled="false"' in raster_resp.text
        assert list((data_dir / "avatars").glob(f"u{max_id}_*.svg")) == []
        assert len(list((data_dir / "avatars").glob(f"u{max_id}_*.png"))) == 1

        # 7. Resetting ("Remove") removes raster file & falls back to initials; default color resets avatar_color to None
        rem_resp = await client.post("/profile/avatar/reset", headers={"HX-Request": "true"})
        assert rem_resp.status_code == 200
        assert 'data-avatar-type="initials"' in rem_resp.text
        assert list((data_dir / "avatars").glob(f"u{max_id}_*")) == []

        clr_reset = await client.post(
            "/profile/avatar/color",
            data={"avatar_color": "default"},
            headers={"HX-Request": "true"},
        )
        assert clr_reset.status_code == 200
        assert "data-avatar-color=" not in clr_reset.text
