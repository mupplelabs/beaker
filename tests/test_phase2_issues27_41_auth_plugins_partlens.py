from __future__ import annotations

from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import ExportStatus, PartLensExportQueue, Role, User
from app.services import SECRET_MASK, SESSION_COOKIE_NAME, AuthService, InventoryService


def _make_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (120, 90), (30, 120, 200))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _clear_pin_limits():
    AuthService.reset_rate_limits()
    yield
    AuthService.reset_rate_limits()


async def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    admin_user: str = "",
    admin_password: str = "",
    auto_logout_seconds: int = 60,
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase2_auth.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("SECRET_KEY", "phase2-test-hmac-secret-key")
    monkeypatch.setenv("ADMIN_INITIAL_USER", admin_user)
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", admin_password)
    monkeypatch.setenv("KIOSK_AUTO_LOGOUT_SECONDS", str(auto_logout_seconds))
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0.2")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_startup(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    return app, factory, data_dir


async def test_auth_disabled_mode_stays_zero_friction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _factory, _data_dir = await _make_env(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            dash = await client.get("/")
            assert dash.status_code == 200
            assert "Home-Lab Mode" in dash.text

            # /setup and /login redirect cleanly to / when AUTH_MODE=disabled
            assert (await client.get("/setup", follow_redirects=False)).status_code == 303
            assert (await client.get("/login", follow_redirects=False)).status_code == 303

            me = (await client.get("/api/auth/me")).json()
            assert me["auth_mode"] == "disabled"
            assert me["is_authenticated"] is True
            assert me["user"]["username"] == "system"
            assert me["user"]["role"] == "admin"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_first_run_bootstrap_from_env_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="board_admin",
        admin_password="BoardSecretPassword99",
    )
    try:
        async with factory() as session:
            admin = (
                await session.execute(select(User).where(User.username == "board_admin"))
            ).scalar_one()
            assert admin.password_hash is not None
            assert admin.password_hash.startswith("$argon2id$")
            assert AuthService.verify_secret(admin.password_hash, "BoardSecretPassword99")

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # Setup wizard is locked because initial admin already exists
            assert (await client.get("/setup", follow_redirects=False)).status_code == 303
            assert (
                await client.post(
                    "/setup",
                    data={"username": "hacker", "password": "hackerpassword"},
                )
            ).status_code == 403

            # Unauthenticated visitor resolves to guest
            me_guest = (await client.get("/api/auth/me")).json()
            assert me_guest["user"]["role"] == "guest"
            assert me_guest["is_authenticated"] is False

            # Web login succeeds with bootstrapped credentials
            login_resp = await client.post(
                "/auth/login",
                data={"username": "board_admin", "password": "BoardSecretPassword99", "next": "/admin"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303
            assert login_resp.headers["location"] == "/admin"
            assert SESSION_COOKIE_NAME in client.cookies

            admin_page = await client.get("/admin")
            assert admin_page.status_code == 200
            assert 'id="admin-tab-users"' in admin_page.text
            assert 'id="admin-tab-roles"' not in admin_page.text
            assert 'id="admin-subtab-users"' in admin_page.text
            assert 'id="admin-subtab-roles"' in admin_page.text
            assert 'id="admin-tab-plugins"' in admin_page.text
            assert 'id="admin-tab-partlens"' in admin_page.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_first_run_browser_setup_wizard_one_time_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="",
        admin_password="",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. All HTML pages redirect to /setup while no admin exists; API returns 503; /api/health stays 200
            root_redir = await client.get("/", follow_redirects=False)
            assert root_redir.status_code == 303
            assert root_redir.headers["location"] == "/setup"

            api_blocked = await client.get("/api/items")
            assert api_blocked.status_code == 503
            assert api_blocked.json()["setup_required"] is True

            health = await client.get("/api/health")
            assert health.status_code == 200

            wizard_html = await client.get("/setup")
            assert wizard_html.status_code == 200
            assert 'data-testid="first-run-setup-wizard"' in wizard_html.text

            # 2. Validation error keeps typed username & display_name intact
            bad_pin = await client.post(
                "/setup",
                data={
                    "username": "maker_founder",
                    "display_name": "Founder Admin",
                    "email": "founder@lab.local",
                    "password": "StrongPassword123",
                    "kiosk_pin": "12ab",
                },
            )
            assert bad_pin.status_code == 400
            assert "maker_founder" in bad_pin.text
            assert "Founder Admin" in bad_pin.text

            # 3. Valid wizard submission creates Argon2id password + PIN, signs in, and locks /setup permanently
            ok_setup = await client.post(
                "/setup",
                data={
                    "username": "maker_founder",
                    "display_name": "Founder Admin",
                    "email": "founder@lab.local",
                    "password": "StrongPassword123",
                    "kiosk_pin": "4826",
                },
                follow_redirects=False,
            )
            assert ok_setup.status_code == 303
            assert ok_setup.headers["location"] == "/"
            assert SESSION_COOKIE_NAME in client.cookies

            async with factory() as session:
                created = (
                    await session.execute(select(User).where(User.username == "maker_founder"))
                ).scalar_one()
                assert created.password_hash and created.password_hash.startswith("$argon2id$")
                assert created.kiosk_pin_hash and created.kiosk_pin_hash.startswith("$argon2id$")
                assert "4826" not in created.kiosk_pin_hash
                assert created.locale is None

            me_after = (await client.get("/api/auth/me")).json()
            assert me_after["user"]["username"] == "maker_founder"
            assert me_after["user"]["role"] == "admin"

            # Re-posting to /setup or /api/auth/setup is strictly forbidden (403)
            assert (
                await client.post(
                    "/setup",
                    data={"username": "second_admin", "password": "AnotherPassword123"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/auth/setup",
                    json={"username": "second_admin", "password": "AnotherPassword123"},
                )
            ).status_code == 403
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_switching_from_disabled_to_local_mode_triggers_setup_wizard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Start in Home-Lab mode (AUTH_MODE=disabled), which creates the placeholder 'system' admin
    app_disabled, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="disabled",
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_disabled),
            base_url="http://localhost",
        ) as client:
            me = (await client.get("/api/auth/me")).json()
            assert me["user"]["username"] == "system"

        # 2. Restart in AUTH_MODE=local without ADMIN_INITIAL_USER / ADMIN_INITIAL_PASSWORD
        monkeypatch.setenv("AUTH_MODE", "local")
        monkeypatch.setenv("ADMIN_INITIAL_USER", "")
        monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "")
        get_settings.cache_clear()

        async with factory() as session:
            await AuthService.bootstrap_startup(session)

        app_local = create_app()
        async with AsyncClient(
            transport=ASGITransport(app=app_local),
            base_url="http://localhost",
        ) as client:
            # Must redirect to /setup rather than letting placeholder 'system' block the wizard
            root_redir = await client.get("/", follow_redirects=False)
            assert root_redir.status_code == 303
            assert root_redir.headers["location"] == "/setup"

            login_redir = await client.get("/login", follow_redirects=False)
            assert login_redir.status_code == 303
            assert login_redir.headers["location"] == "/setup"

            # Completing /setup creates the real 'admin' account and signs in
            ok_setup = await client.post(
                "/setup",
                data={
                    "username": "admin",
                    "display_name": "Workshop Admin",
                    "password": "StrongAdminPassword123",
                },
                follow_redirects=False,
            )
            assert ok_setup.status_code == 303
            assert ok_setup.headers["location"] == "/"

            me_local = (await client.get("/api/auth/me")).json()
            assert me_local["user"]["username"] == "admin"
            assert me_local["user"]["role"] == "admin"

            # Logout and verify /login renders valid HTML x-data (no unescaped double quotes truncating Alpine state)
            await client.post("/auth/logout", follow_redirects=False)
            login_page = await client.get("/login?next=/")
            assert login_page.status_code == 200

            from html.parser import HTMLParser

            captured_xdata: list[str] = []

            class _LoginXDataParser(HTMLParser):
                def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                    attr_map = dict(attrs)
                    if attr_map.get("data-testid") == "local-login-view":
                        captured_xdata.append(attr_map.get("x-data") or "")

            parser = _LoginXDataParser()
            parser.feed(login_page.text)
            assert captured_xdata == ['kioskPinPadInline("password", "", "/")']

            # Navigating to /login?next=/login normalizes next to '/' instead of looping back to /login
            loop_login = await client.post(
                "/auth/login",
                data={
                    "username": "admin",
                    "password": "StrongAdminPassword123",
                    "next": "/login",
                },
                follow_redirects=False,
            )
            assert loop_login.status_code == 303
            assert loop_login.headers["location"] == "/"

            # Placeholder 'system' account remains deactivated and cannot log in with default password
            bad_sys_login = await client.post(
                "/api/auth/login",
                json={"username": "system", "password": "changeme"},
            )
            assert bad_sys_login.status_code == 401

        # 3. Switching back to AUTH_MODE=disabled cleanly re-activates 'system'
        monkeypatch.setenv("AUTH_MODE", "disabled")
        get_settings.cache_clear()
        async with factory() as session:
            await AuthService.bootstrap_startup(session)
            sys_user = (
                await session.execute(select(User).where(User.username == "system"))
            ).scalar_one()
            assert sys_user.is_active is True
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_kiosk_pin_pad_user_switching_rate_limiting_and_auto_logout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="lab_admin",
        admin_password="AdminPassword123",
        auto_logout_seconds=60,
    )
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(AuthService, "_now", staticmethod(lambda: clock["now"]))

    try:
        async with factory() as session:
            roles = {
                r.name: r for r in (await session.execute(select(Role))).scalars().all()
            }
            alice = await AuthService.create_user(
                session,
                username="alice_pin",
                display_name="Alice Bench",
                role_id=roles["member"].id,
                password="AlicePassword123",
                kiosk_pin="1357",
            )
            bob = await AuthService.create_user(
                session,
                username="bob_pin",
                display_name="Bob Maintainer",
                role_id=roles["maintainer"].id,
                password="BobPassword123",
                kiosk_pin="246809",
            )
            assert alice.id and bob.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Forged cookies cannot escalate privileges on real hosts
            client.cookies.set("beaker_user", "lab_admin")
            client.cookies.set(SESSION_COOKIE_NAME, "eyJ1IjoibGFiX2FkbWluIn0.invalidhmac")
            forged_me = (await client.get("/api/auth/me")).json()
            assert forged_me["user"]["role"] == "guest"
            client.cookies.clear()

            # 2. Rate limiting: 5 failed PIN attempts on terminal-1 -> 401, 6th attempt -> 429
            term1_headers = {"X-Terminal-ID": "workbench-terminal-1"}
            for expected_rem in (4, 3, 2, 1, 0):
                wrong = await client.post(
                    "/api/auth/pin",
                    json={"pin": "9999"},
                    headers=term1_headers,
                )
                assert wrong.status_code == 401
                assert wrong.json()["attempts_remaining"] == expected_rem

            # 6th attempt within 60s returns 429 Too Many Requests (even if correct PIN is submitted!)
            blocked = await client.post(
                "/api/auth/pin",
                json={"pin": "1357"},
                headers=term1_headers,
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["Retry-After"]) > 0
            assert blocked.json()["retry_after_seconds"] > 0

            # Separate terminal (workbench-terminal-2) is NOT rate-limited
            term2_ok = await client.post(
                "/api/auth/pin",
                json={"pin": "1357"},
                headers={"X-Terminal-ID": "workbench-terminal-2"},
            )
            assert term2_ok.status_code == 200
            assert term2_ok.json()["username"] == "alice_pin"

            # Fast user switching directly from Alice (4-digit PIN) -> Bob (6-digit PIN) without logout step!
            switch_bob = await client.post(
                "/api/auth/pin",
                json={"pin": "246809"},
                headers={"X-Terminal-ID": "workbench-terminal-2"},
            )
            assert switch_bob.status_code == 200
            assert switch_bob.json()["username"] == "bob_pin"
            assert switch_bob.json()["role"] == "maintainer"

            # 3. Sliding inactivity window: active at +40s -> extends window; idle for >60s -> reverts to guest!
            clock["now"] += 40.0
            me_active = (await client.get("/api/auth/me")).json()
            assert me_active["user"]["username"] == "bob_pin"
            assert me_active["kiosk_session"] is True

            # Advance another 35s (<60s since the +40s activity) -> still signed in as bob_pin!
            clock["now"] += 35.0
            me_still_active = (await client.get("/api/auth/me")).json()
            assert me_still_active["user"]["username"] == "bob_pin"

            # Advance 61s with ZERO requests -> automatic fallback to 'guest'!
            clock["now"] += 61.0
            me_expired = (await client.get("/api/auth/me")).json()
            assert me_expired["user"]["username"] == "guest"
            assert me_expired["user"]["role"] == "guest"
            assert me_expired["is_authenticated"] is False

            # Also terminal-1's 60s PIN rate-limit window has now expired -> Alice can unlock terminal-1!
            unblocked = await client.post(
                "/api/auth/pin",
                json={"pin": "1357"},
                headers=term1_headers,
            )
            assert unblocked.status_code == 200
            assert unblocked.json()["username"] == "alice_pin"

            # Explicit logout reverts immediately to guest
            await client.post("/auth/logout", follow_redirects=False)
            assert (await client.get("/api/auth/me")).json()["user"]["role"] == "guest"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_admin_users_roles_allowed_plugin_types_and_plugin_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="root_admin",
        admin_password="RootAdminPassword1",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            await client.post(
                "/api/auth/login",
                json={"username": "root_admin", "password": "RootAdminPassword1"},
            )

            # 1. Create custom role restricted strictly to 'fasteners' write operations
            role_resp = await client.post(
                "/api/admin/roles",
                json={
                    "name": "fasteners_only",
                    "description": "Mechanical fasteners specialist",
                    "permissions": ["item:read", "item:create", "item:update", "stock:adjust"],
                    "allowed_plugin_types": ["fasteners"],
                },
            )
            assert role_resp.status_code == 201
            fastener_role_id = role_resp.json()["id"]

            # Built-in admin role cannot strip its own system:admin permission
            roles_list = (await client.get("/api/admin/roles")).json()["roles"]
            admin_role_id = next(r["id"] for r in roles_list if r["name"] == "admin")
            upd_admin_role = await client.put(
                f"/api/admin/roles/{admin_role_id}",
                json={"permissions": ["item:read"]},
            )
            assert upd_admin_role.status_code == 200
            assert "system:admin" in upd_admin_role.json()["permissions"]

            # 2. Create user via HTMX /admin/users/create with role=fasteners_only + PIN
            htmx_create_user = await client.post(
                "/admin/users/create",
                data={
                    "username": "screw_sam",
                    "display_name": "Sam Fasteners",
                    "role_id": str(fastener_role_id),
                    "password": "SamPassword123",
                    "kiosk_pin": "7788",
                },
                headers={"HX-Request": "true"},
            )
            assert htmx_create_user.status_code == 200
            assert "@screw_sam" in htmx_create_user.text
            assert 'id="admin-plugin-manager-card"' not in htmx_create_user.text

            # Duplicate PIN on another active user is rejected cleanly
            dup_pin = await client.post(
                "/api/admin/users",
                json={
                    "username": "other_maker",
                    "display_name": "Other Maker",
                    "role_id": fastener_role_id,
                    "password": "OtherPassword123",
                    "kiosk_pin": "7788",
                },
            )
            assert dup_pin.status_code == 400
            assert "PIN" in dup_pin.json()["detail"]

            users_data = (await client.get("/api/admin/users")).json()
            sam_id = next(u["id"] for u in users_data if u["username"] == "screw_sam")
            admin_uid = next(u["id"] for u in users_data if u["username"] == "root_admin")

            # Self-deactivation of current admin is blocked
            self_deact = await client.post(f"/api/admin/users/{admin_uid}/toggle-active")
            assert self_deact.status_code == 400

            # Seed one electronics item as admin so we can verify Sam cannot mutate it
            loc_id = (await client.post("/api/locations", json={"name": "Drawer E1"})).json()["id"]
            elec_item_id = (
                await client.post(
                    "/api/items",
                    json={
                        "name": "STM32G031",
                        "plugin_type": "electronics",
                        "storage_location_id": loc_id,
                        "initial_quantity": 5,
                    },
                )
            ).json()["id"]

            # 3. Switch to Sam via Kiosk PIN 7788 and verify allowed_plugin_types enforcement!
            pin_sam = await client.post("/api/auth/pin", json={"pin": "7788"})
            assert pin_sam.status_code == 200
            assert pin_sam.json()["username"] == "screw_sam"

            # Sam CAN create and adjust stock on 'fasteners' items
            fast_create = await client.post(
                "/api/items",
                json={
                    "name": "ISO 4762 M3x12",
                    "plugin_type": "fasteners",
                    "storage_location_id": loc_id,
                    "initial_quantity": 50,
                },
            )
            assert fast_create.status_code == 201
            fast_item_id = fast_create.json()["id"]

            fast_stock = await client.post(
                f"/api/items/{fast_item_id}/stock",
                json={"storage_location_id": loc_id, "delta": -5},
            )
            assert fast_stock.status_code == 200

            # Sam CANNOT create, capture, update, or adjust stock on 'electronics' items -> 403!
            assert (
                await client.post(
                    "/api/items",
                    json={"name": "Blocked Resistor", "plugin_type": "electronics"},
                )
            ).status_code == 403
            assert (
                await client.get("/items/capture?domain=electronics")
            ).status_code == 403
            assert (
                await client.put(f"/api/items/{elec_item_id}", json={"name": "Tampered MCU"})
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/items/{elec_item_id}/stock",
                    json={"storage_location_id": loc_id, "delta": -1},
                )
            ).status_code == 403

            # Default GET /items/capture auto-selects Sam's permitted 'fasteners' domain!
            cap_sam = await client.get("/items/capture")
            assert cap_sam.status_code == 200

            # 4. Log back in as root_admin: test Plugin Manager disable/enable & user deactivation
            await client.post(
                "/api/auth/login",
                json={"username": "root_admin", "password": "RootAdminPassword1"},
            )
            plugins_before = (await client.get("/api/admin/plugins")).json()
            assert {p["name"] for p in plugins_before} >= {"electronics", "fasteners"}

            plugins_tab_page = await client.get("/admin?tab=plugins")
            assert plugins_tab_page.status_code == 200
            assert 'id="admin-tab-plugins"' in plugins_tab_page.text
            assert 'id="admin-pane-plugins"' in plugins_tab_page.text

            # Reload plugins via HTMX form inside dedicated Plugins tab
            reload_plugins_resp = await client.post(
                "/admin/plugins/reload",
                headers={"HX-Request": "true"},
            )
            assert reload_plugins_resp.status_code == 200
            assert 'id="admin-plugin-manager-card"' in reload_plugins_resp.text

            # Disable 'fasteners' plugin via HTMX form
            disable_fast = await client.post(
                "/admin/plugins/fasteners/toggle",
                data={"enabled": "false"},
                headers={"HX-Request": "true"},
            )
            assert disable_fast.status_code == 200
            assert 'hx-target="#admin-pane-plugins"' in disable_fast.text
            assert 'data-plugin-row="fasteners" data-plugin-enabled="false"' in disable_fast.text

            # Creating new fasteners items or running fasteners workbench tools is now blocked even for admin
            assert (
                await client.post(
                    "/api/items",
                    json={"name": "M4 Nut Disabled", "plugin_type": "fasteners"},
                )
            ).status_code == 403
            tools_active = (await client.get("/api/tools")).json()
            assert "fasteners" not in {p["name"] for p in tools_active["plugins"]}
            assert all(t["domain"] != "fasteners" for t in tools_active["tools"])

            # Re-enable 'fasteners' plugin via JSON API
            enable_fast = await client.post(
                "/api/admin/plugins/fasteners/toggle",
                json={"enabled": True},
            )
            assert enable_fast.status_code == 200
            assert enable_fast.json()["enabled"] is True
            assert (
                await client.post(
                    "/api/items",
                    json={"name": "M4 Nut Re-Enabled", "plugin_type": "fasteners"},
                )
            ).status_code == 201

            # Deactivate Sam -> Sam's PIN and password login are immediately rejected
            deact_sam = await client.post(f"/api/admin/users/{sam_id}/toggle-active")
            assert deact_sam.status_code == 200
            assert deact_sam.json()["is_active"] is False

            await client.post("/api/auth/logout")
            assert (await client.post("/api/auth/pin", json={"pin": "7788"})).status_code == 401
            assert (
                await client.post(
                    "/api/auth/login",
                    json={"username": "screw_sam", "password": "SamPassword123"},
                )
            ).status_code == 401
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_partlens_admin_settings_connection_test_rbac_scoping_and_retry_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="pl_admin",
        admin_password="AdminPassword123",
    )
    try:
        async with factory() as session:
            roles = {
                r.name: r for r in (await session.execute(select(Role))).scalars().all()
            }
            await AuthService.create_user(
                session,
                username="maint_maya",
                display_name="Maya Maintainer",
                role_id=roles["maintainer"].id,
                password="MayaPassword123",
            )
            await AuthService.create_user(
                session,
                username="maint_otto",
                display_name="Otto Maintainer",
                role_id=roles["maintainer"].id,
                password="OttoPassword123",
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Admin enables PARTLENS_ENABLED at runtime via SystemSetting with masked API key
            await client.post(
                "/api/auth/login",
                json={"username": "pl_admin", "password": "AdminPassword123"},
            )
            save_pl = await client.post(
                "/admin/settings/partlens",
                data={
                    "partlens_enabled": "true",
                    "partlens_api_url": "http://partlens.local:8090",
                    "partlens_api_key": "pl-live-secret-999",
                },
                headers={"HX-Request": "true"},
            )
            assert save_pl.status_code == 200
            assert "pl-live-secret-999" not in save_pl.text
            assert SECRET_MASK in save_pl.text

            # Re-saving with SECRET_MASK preserves the real bearer token for Connection Test!
            await client.post(
                "/api/admin/settings/partlens",
                json={
                    "enabled": True,
                    "api_url": "http://partlens.local:8090",
                    "api_key": SECRET_MASK,
                },
            )

            seen_auth: dict[str, str] = {}

            async def _fake_health_ok(endpoint: str, *, headers: dict[str, str], verify: bool = True) -> httpx.Response:
                seen_auth["endpoint"] = endpoint
                seen_auth["auth"] = headers.get("Authorization", "")
                return httpx.Response(200, json={"status": "ok"})

            with patch.object(PartLensSyncService_cls(), "_get_health", side_effect=_fake_health_ok):
                test_res = await client.post(
                    "/api/admin/partlens/test",
                    json={"api_url": "http://partlens.local:8090", "api_key": SECRET_MASK},
                )
                assert test_res.status_code == 200
                assert test_res.json()["ok"] is True
                assert seen_auth["auth"] == "Bearer pl-live-secret-999"

                htmx_test = await client.post(
                    "/admin/partlens/test",
                    data={"partlens_api_url": "http://partlens.local:8090", "partlens_api_key": SECRET_MASK},
                )
                assert htmx_test.status_code == 200
                assert 'data-testid="partlens-test-ok"' in htmx_test.text

            # 2. Both Maya and Otto capture items with contribute_to_partlens=True while PartLens is offline -> queued as PENDING
            jpeg_bytes = _make_jpeg_bytes()

            async def _create_queued_sample(username: str, password: str, part_name: str) -> int:
                await client.post("/api/auth/login", json={"username": username, "password": password})
                cap = await client.post(
                    "/api/ai/capture-multimodal",
                    data={"prompt_text": part_name},
                    files={"image": ("sample.jpg", jpeg_bytes, "image/jpeg")},
                )
                assert cap.status_code == 200
                staged_url = cap.json()["staged_image_url"]
                with patch(
                    "app.services.partlens_sync_service.PartLensSyncService._post_sample",
                    side_effect=httpx.ConnectError("PartLens offline"),
                ):
                    created = await client.post(
                        "/api/items",
                        json={
                            "name": part_name,
                            "plugin_type": "electronics",
                            "staged_image_url": staged_url,
                            "contribute_to_partlens": True,
                        },
                    )
                assert created.status_code == 201
                return int(created.json()["id"])

            maya_item_id = await _create_queued_sample("maint_maya", "MayaPassword123", "Maya_LM358")
            otto_item_id = await _create_queued_sample("maint_otto", "OttoPassword123", "Otto_TL072")

            # 3. Logged in as Otto (maintainer): sees ONLY Otto_TL072 (own contribution), NOT Maya_LM358!
            otto_admin = await client.get("/admin?tab=partlens")
            assert otto_admin.status_code == 200
            assert "Otto_TL072" in otto_admin.text
            assert "Maya_LM358" not in otto_admin.text

            otto_status = (await client.get("/api/admin/partlens")).json()
            assert otto_status["queue"]["scope"] == "own"
            assert otto_status["queue"]["counts"] == {"pending": 1, "sent": 0, "failed": 0, "total": 1}

            # Otto runs Retry while PartLens returns HTTP 503 -> ONLY Otto's entry transitions to FAILED (retry_count=2)
            with patch(
                "app.services.partlens_sync_service.PartLensSyncService._post_sample",
                return_value=httpx.Response(503, text="Unavailable"),
            ):
                retry_fail = await client.post("/api/admin/partlens/retry")
                assert retry_fail.status_code == 200
                assert retry_fail.json()["attempted"] == 1
                assert retry_fail.json()["failed"] == 1
                assert retry_fail.json()["queue"]["counts"]["failed"] == 1

            async with factory() as session:
                maya_q = (
                    await session.execute(
                        select(PartLensExportQueue).where(PartLensExportQueue.item_id == maya_item_id)
                    )
                ).scalar_one()
                otto_q = (
                    await session.execute(
                        select(PartLensExportQueue).where(PartLensExportQueue.item_id == otto_item_id)
                    )
                ).scalar_one()
                assert maya_q.status == ExportStatus.PENDING
                assert otto_q.status == ExportStatus.FAILED
                assert otto_q.retry_count == 2

            # 4. Admin sees ALL entries (Maya PENDING + Otto FAILED) and retries all to SENT when PartLens returns 200!
            await client.post(
                "/api/auth/login",
                json={"username": "pl_admin", "password": "AdminPassword123"},
            )
            adm_status = (await client.get("/api/admin/partlens")).json()
            assert adm_status["queue"]["scope"] == "all"
            assert adm_status["queue"]["counts"] == {"pending": 1, "sent": 0, "failed": 1, "total": 2}

            with patch(
                "app.services.partlens_sync_service.PartLensSyncService._post_sample",
                return_value=httpx.Response(200, json={"status": "ingested"}),
            ):
                htmx_retry_ok = await client.post(
                    "/admin/partlens/retry",
                    headers={"HX-Request": "true"},
                )
                assert htmx_retry_ok.status_code == 200
                assert 'data-testid="partlens-retry-banner"' in htmx_retry_ok.text
                assert "Maya_LM358" in htmx_retry_ok.text
                assert "Otto_TL072" in htmx_retry_ok.text

            adm_after = (await client.get("/api/admin/partlens")).json()
            assert adm_after["queue"]["counts"] == {"pending": 0, "sent": 2, "failed": 0, "total": 2}
    finally:
        await dispose_engine()
        get_settings.cache_clear()


def PartLensSyncService_cls():
    from app.services.partlens_sync_service import PartLensSyncService

    return PartLensSyncService


async def test_admin_users_and_roles_subtabs_modals_and_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="split_admin",
        admin_password="AdminPassword123",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            await client.post(
                "/api/auth/login",
                json={"username": "split_admin", "password": "AdminPassword123"},
            )

            # 1. Combined sidebar entry 'Nutzer & Rollen' + horizontal sub-tabs + on-demand modals
            client.cookies.set("beaker_locale", "de")
            users_tab_de = await client.get("/admin?tab=users")
            assert users_tab_de.status_code == 200
            assert 'id="admin-tab-users"' in users_tab_de.text
            assert 'id="admin-tab-roles"' not in users_tab_de.text
            assert "Nutzer &amp; Rollen" in users_tab_de.text
            assert 'data-testid="admin-users-subtablist"' in users_tab_de.text
            assert 'id="admin-subtab-users"' in users_tab_de.text
            assert 'id="admin-subtab-roles"' in users_tab_de.text
            assert "Nutzer &amp; Kiosk-PINs" in users_tab_de.text
            assert "Rollen &amp; Berechtigungen" in users_tab_de.text
            assert "admin-inline-create-box" not in users_tab_de.text
            assert 'data-testid="open-create-user-modal-btn"' in users_tab_de.text
            assert 'data-testid="admin-create-user-modal"' in users_tab_de.text
            assert 'data-testid="open-create-role-modal-btn"' in users_tab_de.text
            assert 'data-testid="admin-create-role-modal"' in users_tab_de.text
            assert "Neuer Nutzer" in users_tab_de.text
            assert "Nutzer anlegen" in users_tab_de.text
            assert "Neue Rolle" in users_tab_de.text
            assert "Rolle anlegen" in users_tab_de.text

            # Compact single-line hairline user cards + collapsed role accordions + grouped permissions
            assert "admin-user-inline-form" not in users_tab_de.text
            assert "admin-user-meta-cols" in users_tab_de.text
            assert "admin-status-inline" in users_tab_de.text
            assert "admin-pin-inline" in users_tab_de.text
            assert "admin-self-pill" in users_tab_de.text
            assert "admin-user-toggle-btn" in users_tab_de.text
            assert 'data-testid="user-role-pill-split_admin"' in users_tab_de.text
            assert 'data-testid="edit-user-btn-split_admin"' in users_tab_de.text
            assert 'data-testid="admin-user-edit-panel-split_admin"' in users_tab_de.text
            assert "Bearbeiten" in users_tab_de.text

            for built_in_role in ("guest", "member", "maintainer", "admin"):
                assert f'data-testid="role-accordion-trigger-{built_in_role}"' in users_tab_de.text
                assert f'data-testid="admin-role-panel-{built_in_role}"' in users_tab_de.text
                assert f'data-testid="role-perm-count-{built_in_role}"' in users_tab_de.text
            assert 'aria-expanded="false"' in users_tab_de.text
            for grp_key in ("inventory", "locations_hw", "projects_ai", "users_system"):
                assert f'data-perm-group="{grp_key}"' in users_tab_de.text
            assert "Bestand &amp; Bauteile" in users_tab_de.text
            assert "Lagerorte &amp; Hardware" in users_tab_de.text
            assert "Projekte &amp; KI" in users_tab_de.text
            assert "Nutzer &amp; System" in users_tab_de.text

            client.cookies.set("beaker_locale", "en")
            users_tab_en = await client.get("/admin?tab=users&sub=roles")
            assert users_tab_en.status_code == 200
            assert "Inventory &amp; Stock" in users_tab_en.text
            assert "Locations &amp; Hardware" in users_tab_en.text
            assert "Projects &amp; AI" in users_tab_en.text
            assert "Users &amp; System" in users_tab_en.text
            client.cookies.set("beaker_locale", "de")

            # Both ?tab=users&sub=roles and ?tab=roles activate the Roles sub-tab
            for roles_url in ("/admin?tab=users&sub=roles", "/admin?tab=roles"):
                roles_sub_de = await client.get(roles_url)
                assert roles_sub_de.status_code == 200
                assert "adminTabs(&quot;users&quot;" in roles_sub_de.text or 'adminTabs("users"' in roles_sub_de.text
                assert '&quot;roles&quot;' in roles_sub_de.text or '"roles"' in roles_sub_de.text

            # 2. Create delegated roles: one with ONLY user:manage, one with ONLY role:manage
            user_mgr_role = await client.post(
                "/api/admin/roles",
                json={
                    "name": "user_manager_only",
                    "description": "Manages users and PINs only",
                    "permissions": ["item:read", "user:manage"],
                },
            )
            assert user_mgr_role.status_code == 201
            user_mgr_role_id = user_mgr_role.json()["id"]

            role_mgr_role = await client.post(
                "/api/admin/roles",
                json={
                    "name": "role_manager_only",
                    "description": "Manages RBAC roles only",
                    "permissions": ["item:read", "role:manage"],
                },
            )
            assert role_mgr_role.status_code == 201
            role_mgr_role_id = role_mgr_role.json()["id"]

            assert (
                await client.post(
                    "/api/admin/users",
                    json={
                        "username": "uma_users",
                        "display_name": "Uma UserMgr",
                        "role_id": user_mgr_role_id,
                        "password": "UmaPassword123",
                    },
                )
            ).status_code == 201
            assert (
                await client.post(
                    "/api/admin/users",
                    json={
                        "username": "ralf_roles",
                        "display_name": "Ralf RoleMgr",
                        "role_id": role_mgr_role_id,
                        "password": "RalfPassword123",
                    },
                )
            ).status_code == 201

            # 3. User with ONLY user:manage sees sidebar 'Nutzer & Rollen' + ONLY sub-tab 'Nutzer & Kiosk-PINs'
            await client.post(
                "/api/auth/login",
                json={"username": "uma_users", "password": "UmaPassword123"},
            )
            uma_admin = await client.get("/admin?tab=users")
            assert uma_admin.status_code == 200
            assert 'id="admin-tab-users"' in uma_admin.text
            assert 'id="admin-subtab-users"' in uma_admin.text
            assert 'id="admin-subpanel-users"' in uma_admin.text
            assert 'id="admin-subtab-roles"' not in uma_admin.text
            assert 'id="admin-subpanel-roles"' not in uma_admin.text

            # Standard form POST redirects directly back to /admin?tab=users
            post_user_redir = await client.post(
                "/admin/users/create",
                data={
                    "username": "bench_ben",
                    "display_name": "Ben Bench",
                    "role_id": str(user_mgr_role_id),
                    "password": "BenPassword123",
                    "kiosk_pin": "4321",
                },
                follow_redirects=False,
            )
            assert post_user_redir.status_code == 303
            assert post_user_redir.headers["location"] == "/admin?tab=users&saved=user_created"

            # Role creation is forbidden for user:manage-only account
            assert (
                await client.post(
                    "/admin/roles/create",
                    data={"name": "blocked_role", "permissions": ["item:read"]},
                    follow_redirects=False,
                )
            ).status_code == 403

            # 4. User with ONLY role:manage sees sidebar 'Nutzer & Rollen' + ONLY sub-tab 'Rollen & Berechtigungen'
            await client.post(
                "/api/auth/login",
                json={"username": "ralf_roles", "password": "RalfPassword123"},
            )
            ralf_admin = await client.get("/admin?tab=users")
            assert ralf_admin.status_code == 200
            assert 'id="admin-tab-users"' in ralf_admin.text
            assert 'id="admin-subtab-roles"' in ralf_admin.text
            assert 'id="admin-subpanel-roles"' in ralf_admin.text
            assert 'id="admin-subtab-users"' not in ralf_admin.text
            assert 'id="admin-subpanel-users"' not in ralf_admin.text

            # Standard form POST redirects directly to /admin?tab=users&sub=roles
            post_role_redir = await client.post(
                "/admin/roles/create",
                data={
                    "name": "filament_curator",
                    "description": "3D printing filament lead",
                    "permissions": ["item:read", "item:create"],
                    "allowed_plugin_types": ["filament"],
                },
                follow_redirects=False,
            )
            assert post_role_redir.status_code == 303
            assert post_role_redir.headers["location"] == "/admin?tab=users&sub=roles&saved=role_saved"

            # HTMX role creation returns roles partial immediately
            htmx_role_create = await client.post(
                "/admin/roles/create",
                data={
                    "name": "literature_curator",
                    "description": "Library curator",
                    "permissions": ["item:read"],
                    "allowed_plugin_types": ["literature"],
                },
                headers={"HX-Request": "true"},
            )
            assert htmx_role_create.status_code == 200
            assert "literature_curator" in htmx_role_create.text
            assert 'id="admin-users-card"' not in htmx_role_create.text

            # Duplicate role error keeps sub=roles and create_modal=role on redirect
            dup_role_redir = await client.post(
                "/admin/roles/create",
                data={"name": "literature_curator", "permissions": ["item:read"]},
                follow_redirects=False,
            )
            assert dup_role_redir.status_code == 303
            assert dup_role_redir.headers["location"].startswith(
                "/admin?tab=users&sub=roles&create_modal=role&error="
            )

            # User creation is forbidden for role:manage-only account
            assert (
                await client.post(
                    "/admin/users/create",
                    data={
                        "username": "blocked_user",
                        "role_id": str(role_mgr_role_id),
                        "password": "BlockedPassword123",
                    },
                    follow_redirects=False,
                )
            ).status_code == 403

            # 5. Verify form update endpoints for user edit panel (PIN enroll + clear) and role accordion save
            await client.post(
                "/api/auth/login",
                json={"username": "split_admin", "password": "AdminPassword123"},
            )
            all_users = (await client.get("/api/admin/users")).json()
            uma_id = next(u["id"] for u in all_users if u["username"] == "uma_users")
            upd_uma_pin = await client.post(
                f"/admin/users/{uma_id}/update",
                data={"role_id": str(role_mgr_role_id), "kiosk_pin": "6543"},
                headers={"HX-Request": "true"},
            )
            assert upd_uma_pin.status_code == 200
            assert 'name="clear_kiosk_pin"' in upd_uma_pin.text

            # Duplicate PIN error on HTMX user update re-opens that user's edit panel
            dup_pin_htmx = await client.post(
                f"/admin/users/{uma_id}/update",
                data={"role_id": str(role_mgr_role_id), "kiosk_pin": "4321"},
                headers={"HX-Request": "true"},
            )
            assert dup_pin_htmx.status_code == 200
            assert f"adminUsersModal(false, {uma_id})" in dup_pin_htmx.text

            # Clear Uma's PIN via update form
            clr_uma_pin = await client.post(
                f"/admin/users/{uma_id}/update",
                data={"role_id": str(user_mgr_role_id), "clear_kiosk_pin": "true"},
                headers={"HX-Request": "true"},
            )
            assert clr_uma_pin.status_code == 200

            all_roles = (await client.get("/api/admin/roles")).json()["roles"]
            lit_role_id = next(r["id"] for r in all_roles if r["name"] == "literature_curator")
            upd_lit_role = await client.post(
                f"/admin/roles/{lit_role_id}/update",
                data={
                    "description": "Workshop library & datasheet curator",
                    "permissions": ["item:read", "item:create", "item:update"],
                    "allowed_plugin_types": ["literature"],
                },
                headers={"HX-Request": "true"},
            )
            assert upd_lit_role.status_code == 200
            assert "Workshop library &amp; datasheet curator" in upd_lit_role.text
            assert "3 Berechtigungen" in upd_lit_role.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_logout_from_admin_with_guest_mode_enabled_vs_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="logout_admin",
        admin_password="LogoutAdminPassword1",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Default auth.allow_guest == true: logging out from /admin redirects to / (never back to /admin)
            await client.post(
                "/auth/login",
                data={"username": "logout_admin", "password": "LogoutAdminPassword1", "next": "/admin"},
            )
            admin_html = (await client.get("/admin", headers={"Accept": "text/html"})).text
            assert 'id="dropdown-pin-switch-btn"' not in admin_html
            assert 'id="dropdown-logout-btn"' in admin_html
            assert 'action="/auth/logout"' in admin_html
            assert 'id="kiosk-allow-guest"' in admin_html

            logout_guest_allowed = await client.post(
                "/auth/logout?next=/admin",
                headers={"Referer": "http://localhost/admin", "Accept": "text/html"},
                follow_redirects=False,
            )
            assert logout_guest_allowed.status_code == 303
            assert logout_guest_allowed.headers["location"] == "/"

            dash_as_guest = await client.get("/", headers={"Accept": "text/html"})
            assert dash_as_guest.status_code == 200
            assert 'id="dropdown-pin-switch-btn"' not in dash_as_guest.text
            assert 'id="dropdown-login-link"' in dash_as_guest.text

            # 2. Disable auth.allow_guest via /admin General & Kiosk settings form
            await client.post(
                "/auth/login",
                data={"username": "logout_admin", "password": "LogoutAdminPassword1", "next": "/admin"},
            )
            save_no_guest = await client.post(
                "/admin/settings/kiosk",
                data={
                    "label_default_format": "62x29mm",
                    "kiosk_default_locale": "de",
                    "kiosk_auto_logout_seconds": "60",
                    "auth_allow_guest_present": "1",
                    # checkbox 'auth_allow_guest' omitted -> false
                },
                headers={"HX-Request": "true"},
            )
            assert save_no_guest.status_code == 200
            assert "Gast-Zugriff erlauben (Kiosk-Lesemodus)" in save_no_guest.text

            snapshot = (await client.get("/api/admin/settings")).json()
            assert snapshot["runtime"]["auth.allow_guest"] is False

            # Logout from /admin now redirects directly to /login (both POST /logout and GET /logout)
            logout_no_guest = await client.post(
                "/logout",
                headers={"Referer": "http://localhost/admin", "Accept": "text/html"},
                follow_redirects=False,
            )
            assert logout_no_guest.status_code == 303
            assert logout_no_guest.headers["location"] == "/login"

            get_logout_no_guest = await client.get("/logout", follow_redirects=False)
            assert get_logout_no_guest.status_code == 303
            assert get_logout_no_guest.headers["location"] == "/login"

            # Unauthenticated access to protected HTML pages redirects to /login?next=<path> (no guest fallback)
            root_redir = await client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
            assert root_redir.status_code == 303
            assert root_redir.headers["location"] == "/login?next=/"

            admin_redir = await client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
            assert admin_redir.status_code == 303
            assert admin_redir.headers["location"] == "/login?next=/admin"

            me_unauth = (await client.get("/api/auth/me")).json()
            assert me_unauth["guest_allowed"] is False
            assert me_unauth["is_authenticated"] is False
            assert me_unauth["user"] is None

            api_unauth = await client.get("/api/items")
            assert api_unauth.status_code == 401

            login_ok = await client.get("/login?next=/admin", headers={"Accept": "text/html"})
            assert login_ok.status_code == 200
            assert 'data-testid="local-login-view"' in login_ok.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_kiosk_key_icon_visibility_and_account_button_countdown_placement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. AUTH_MODE=disabled: key icon is never rendered
    app_disabled, _f_dis, _d_dis = await _make_env(tmp_path / "dis", monkeypatch, auth_mode="disabled")
    try:
        async with AsyncClient(transport=ASGITransport(app=app_disabled), base_url="http://localhost") as client:
            dis_html = (await client.get("/?kiosk=1")).text
            assert 'id="topbar-pin-switch-btn"' not in dis_html
            assert 'id="dropdown-pin-switch-btn"' not in dis_html
    finally:
        await dispose_engine()
        get_settings.cache_clear()

    # 2. AUTH_MODE=local: Desktop hides key icon; ?kiosk=1, force_touch_mode, and <1024px CSS show it
    app, factory, _data_dir = await _make_env(
        tmp_path / "loc",
        monkeypatch,
        auth_mode="local",
        admin_user="kiosk_admin",
        admin_password="KioskAdminPassword1",
        auto_logout_seconds=45,
    )
    try:
        async with factory() as session:
            roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
            await AuthService.create_user(
                session,
                username="pin_lena",
                display_name="Lena Lab",
                role_id=roles["member"].id,
                password="LenaPassword123",
                kiosk_pin="5678",
            )

        css = (get_settings().repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
        assert ".app-topbar .topbar-kiosk-pin-btn {\n  display: none;\n}" in css
        assert "body.kiosk-mode .app-topbar .topbar-kiosk-pin-btn {\n  display: inline-flex;\n}" in css
        assert "@media (max-width: 1023.98px)" in css

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            desktop_html = (await client.get("/")).text
            assert 'class="kiosk-mode"' not in desktop_html
            assert 'id="topbar-pin-switch-btn"' in desktop_html
            assert 'class="btn btn-icon-compact topbar-icon-btn topbar-kiosk-pin-btn"' in desktop_html
            assert 'data-kiosk-active="false"' in desktop_html
            assert 'id="dropdown-pin-switch-btn"' not in desktop_html

            kiosk_qp_html = (await client.get("/?kiosk=1")).text
            assert 'class="kiosk-mode"' in kiosk_qp_html
            assert 'data-kiosk-active="true"' in kiosk_qp_html

            # Enable SystemSetting kiosk.force_touch_mode -> active on Desktop without ?kiosk=1
            await client.post(
                "/api/auth/login",
                json={"username": "kiosk_admin", "password": "KioskAdminPassword1"},
            )
            await client.post(
                "/api/admin/settings/kiosk",
                json={
                    "label_default_format": "62x29mm",
                    "kiosk_default_theme": "system",
                    "kiosk_default_locale": "en",
                    "kiosk_auto_logout_seconds": 12,
                    "kiosk_force_touch_mode": True,
                    "auth_allow_guest": True,
                },
            )
            forced_html = (await client.get("/")).text
            assert 'class="kiosk-mode"' in forced_html
            assert 'data-kiosk-active="true"' in forced_html

            # Switch to PIN session (Lena Lab) -> countdown is inside #topbar-user-menu-btn, with <15s warning accent
            await client.post("/api/auth/pin", json={"pin": "5678"})
            pin_html = (await client.get("/")).text
            btn_start = pin_html.index('id="topbar-user-menu-btn"')
            dropdown_start = pin_html.index('id="topbar-user-dropdown"')
            user_btn_segment = pin_html[btn_start:dropdown_start]

            assert "topbar-user-kiosk-pill" in user_btn_segment
            assert "is-idle-warning" in user_btn_segment
            assert "Lena Lab" in user_btn_segment
            assert 'id="topbar-idle-countdown"' in user_btn_segment
            assert "12s" in user_btn_segment
            # Ensure no standalone countdown pill exists outside #topbar-user-menu-btn
            assert pin_html.count('id="topbar-idle-countdown"') == 1
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_html_redirect_with_flash_toast_instead_of_raw_json_403_on_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="guard_admin",
        admin_password="GuardAdminPassword1",
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Guest HTML browser request to /admin redirects 303 -> / with signed flash cookie
            admin_try = await client.get(
                "/admin",
                headers={"Accept": "text/html,application/xhtml+xml"},
                follow_redirects=False,
            )
            assert admin_try.status_code == 303
            assert admin_try.headers["location"] == "/"
            assert "Missing required permission" not in admin_try.text

            # 2. Following redirect renders Dashboard with toast notification inside #beaker-toast-region
            dash_after = await client.get("/", headers={"Accept": "text/html"})
            assert dash_after.status_code == 200
            assert 'data-testid="beaker-error-toast"' in dash_after.text
            assert 'data-flash-toast="true"' in dash_after.text
            assert "/admin" in dash_after.text

            # 3. Flash cookie is one-time: subsequent reload of / no longer repeats the error toast
            dash_reload = await client.get("/", headers={"Accept": "text/html"})
            assert dash_reload.status_code == 200
            assert 'data-flash-toast="true"' not in dash_reload.text

            # 4. Programmatic JSON / HTMX requests to /admin continue to receive structured 403 JSON
            json_try = await client.get("/admin", headers={"Accept": "application/json"})
            assert json_try.status_code == 403
            assert "Missing required permission" in json_try.json()["detail"]
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_authenticated_admin_locale_switch_persists_user_locale_and_default_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _data_dir = await _make_env(
        tmp_path,
        monkeypatch,
        auth_mode="local",
        admin_user="admin",
        admin_password="AdminPassword123",
    )
    try:
        # 1. Seeded initial admin starts with locale = None and follows global default locale
        async with factory() as session:
            admin_row = (
                await session.execute(select(User).where(User.username == "admin"))
            ).scalar_one()
            assert admin_row.locale is None
            member_role = (
                await session.execute(select(Role).where(Role.name == "member"))
            ).scalar_one()
            member_role_id = member_role.id
            assert member_role_id is not None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            login_resp = await client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "AdminPassword123"},
            )
            assert login_resp.status_code == 200

            # Newly created users via POST /api/admin/users and POST /admin/users/create default to locale = None
            created_api = await client.post(
                "/api/admin/users",
                json={
                    "username": "new_member_api",
                    "display_name": "New Member API",
                    "role_id": member_role_id,
                    "password": "MemberPassword123",
                },
            )
            assert created_api.status_code == 201
            assert created_api.json()["locale"] is None

            created_form = await client.post(
                "/admin/users/create",
                data={
                    "username": "new_member_form",
                    "display_name": "New Member Form",
                    "role_id": str(member_role_id),
                    "password": "MemberPassword123",
                },
                follow_redirects=False,
            )
            assert created_form.status_code == 303

            async with factory() as session:
                form_user = (
                    await session.execute(select(User).where(User.username == "new_member_form"))
                ).scalar_one()
                assert form_user.locale is None

            # 2. Without User.locale or beaker_locale cookie, global SystemSetting / DEFAULT_LOCALE fallback applies
            dash_default_en = await client.get("/")
            assert dash_default_en.status_code == 200
            assert 'lang="en"' in dash_default_en.text

            save_kiosk_de = await client.post(
                "/api/admin/settings/kiosk",
                json={
                    "label_default_format": "62x29mm",
                    "kiosk_default_theme": "system",
                    "kiosk_default_locale": "de",
                    "kiosk_auto_logout_seconds": 60,
                    "kiosk_force_touch_mode": False,
                    "auth_allow_guest": True,
                },
            )
            assert save_kiosk_de.status_code == 200

            dash_fallback_de = await client.get("/")
            assert dash_fallback_de.status_code == 200
            assert 'lang="de"' in dash_fallback_de.text
            assert "Werkstatt-Inventar" in dash_fallback_de.text

            # 3. Reproduce bug scenario: logged-in admin has User.locale = "en" in DB
            async with factory() as session:
                admin_row = (
                    await session.execute(select(User).where(User.username == "admin"))
                ).scalar_one()
                admin_row.locale = "en"
                await session.commit()

            dash_forced_en = await client.get("/")
            assert dash_forced_en.status_code == 200
            assert 'lang="en"' in dash_forced_en.text

            # Switch language via dropdown endpoint GET /lang/de -> updates cookie AND admin.locale in DB
            switch_de = await client.get("/lang/de?next=/", follow_redirects=False)
            assert switch_de.status_code == 303
            assert switch_de.headers["location"] == "/"
            assert client.cookies.get("beaker_locale") == "de"

            async with factory() as session:
                admin_after_de = (
                    await session.execute(select(User).where(User.username == "admin"))
                ).scalar_one()
                assert admin_after_de.locale == "de"

            next_html_de = await client.get("/")
            assert next_html_de.status_code == 200
            assert 'lang="de"' in next_html_de.text
            assert "Werkstatt-Inventar" in next_html_de.text

            # Also verify POST /api/locale/en persists User.locale == "en" and switches HTML back to English
            api_switch_en = await client.post("/api/locale/en")
            assert api_switch_en.status_code == 200
            assert api_switch_en.json()["locale"] == "en"
            assert client.cookies.get("beaker_locale") == "en"

            async with factory() as session:
                admin_after_en = (
                    await session.execute(select(User).where(User.username == "admin"))
                ).scalar_one()
                assert admin_after_en.locale == "en"

            next_html_en = await client.get("/")
            assert next_html_en.status_code == 200
            assert 'lang="en"' in next_html_en.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()
