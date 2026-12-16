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
        assert {"bio", "avatar_type", "avatar_value", "theme_preference"}.issubset(cols.keys())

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
            "SELECT username, bio, avatar_type, avatar_value, theme_preference FROM users WHERE id = 7"
        ).fetchone()
        assert row == ("legacy_maker", None, "initials", None, None)

    command.downgrade(cfg_existing, "0013_add_location_hierarchy_type")
    with sqlite3.connect(existing_db) as conn:
        cols_after_down = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert "bio" not in cols_after_down
        assert "avatar_type" not in cols_after_down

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
        for preset in AvatarService.list_presets():
            assert f'data-preset-id="{preset.id}"' in prof_page.text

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
