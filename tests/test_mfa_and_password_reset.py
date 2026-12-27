from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import re

from httpx import ASGITransport, AsyncClient
import pyotp
import pytest
from sqlalchemy import select

from app.cli import build_parser, cmd_disable_mfa, cmd_reset_password
from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import PasswordResetToken, User, utcnow
from app.services import SESSION_COOKIE_NAME, AuthService, InventoryService


@pytest.fixture(autouse=True)
def _clear_pin_limits():
    AuthService.reset_rate_limits()
    yield
    AuthService.reset_rate_limits()


async def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    admin_user: str = "admin",
    admin_password: str = "AdminPass123!",
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_mfa_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("SECRET_KEY", "mfa-test-hmac-secret-key")
    monkeypatch.setenv("ADMIN_INITIAL_USER", admin_user)
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", admin_password)
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_startup(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    return app, factory


async def test_totp_mfa_setup_login_recovery_and_kiosk_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory = await _make_env(tmp_path, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Login as admin and set a kiosk PIN on the user
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "AdminPass123!", "next": "/profile"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303
            assert SESSION_COOKIE_NAME in client.cookies

            pin_resp = await client.post(
                "/profile/pin",
                data={"kiosk_pin": "2468"},
                headers={"HX-Request": "true"},
            )
            assert pin_resp.status_code == 200

            # 2. Start 2FA setup on /profile/mfa/setup
            setup_resp = await client.post("/profile/mfa/setup", headers={"HX-Request": "true"})
            assert setup_resp.status_code == 200
            assert "data:image/svg+xml;base64," in setup_resp.text

            token_match = re.search(r'name="setup_token"\s+value="([^"]+)"', setup_resp.text)
            secret_match = re.search(r'data-testid="profile-mfa-secret"[^>]*>([A-Z2-7]+)<', setup_resp.text)
            assert token_match and secret_match
            setup_token = token_match.group(1)
            secret = secret_match.group(1)

            # 3. Invalid 6-digit code fails
            bad_enable = await client.post(
                "/profile/mfa/enable",
                data={"setup_token": setup_token, "totp_code": "000000"},
                headers={"HX-Request": "true"},
            )
            assert bad_enable.status_code == 200
            assert "profile-mfa-error" in bad_enable.text

            # 4. Valid TOTP code activates 2FA and returns 8 recovery codes
            valid_code = pyotp.TOTP(secret).now()
            ok_enable = await client.post(
                "/profile/mfa/enable",
                data={"setup_token": setup_token, "totp_code": valid_code},
                headers={"HX-Request": "true"},
            )
            assert ok_enable.status_code == 200
            assert "profile-mfa-recovery-codes" in ok_enable.text
            recovery_codes = re.findall(r">([0-9A-F]{4}-[0-9A-F]{4})</code>", ok_enable.text)
            assert len(recovery_codes) == 8

            # Logout
            await client.post("/auth/logout", follow_redirects=False)
            assert not client.cookies.get(SESSION_COOKIE_NAME)

            # 5. Password login now stops at MFA step (no session cookie yet)
            pw_step = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "AdminPass123!", "next": "/"},
                follow_redirects=False,
            )
            assert pw_step.status_code == 200
            assert not client.cookies.get(SESSION_COOKIE_NAME)
            mfa_token_match = re.search(r'name="mfa_token"\s+value="([^"]+)"', pw_step.text)
            assert mfa_token_match
            mfa_token = mfa_token_match.group(1)

            # 6. Invalid MFA code rejected
            bad_mfa = await client.post(
                "/auth/login/mfa",
                data={"mfa_token": mfa_token, "mfa_code": "000000"},
                follow_redirects=False,
            )
            assert bad_mfa.status_code == 401
            assert not client.cookies.get(SESSION_COOKIE_NAME)

            # 7. Valid TOTP code completes login
            ok_mfa = await client.post(
                "/auth/login/mfa",
                data={"mfa_token": mfa_token, "mfa_code": pyotp.TOTP(secret).now()},
                follow_redirects=False,
            )
            assert ok_mfa.status_code == 303
            assert client.cookies.get(SESSION_COOKIE_NAME)

            # Logout and test recovery code single-use invalidation
            await client.post("/auth/logout", follow_redirects=False)
            pw_step2 = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "AdminPass123!", "next": "/"},
                follow_redirects=False,
            )
            mfa_token2 = re.search(r'name="mfa_token"\s+value="([^"]+)"', pw_step2.text).group(1)
            rc_first = recovery_codes[0]

            rc_ok = await client.post(
                "/auth/login/mfa",
                data={"mfa_token": mfa_token2, "mfa_code": rc_first},
                follow_redirects=False,
            )
            assert rc_ok.status_code == 303
            assert client.cookies.get(SESSION_COOKIE_NAME)

            # Reusing the same recovery code must fail
            await client.post("/auth/logout", follow_redirects=False)
            pw_step3 = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "AdminPass123!", "next": "/"},
                follow_redirects=False,
            )
            mfa_token3 = re.search(r'name="mfa_token"\s+value="([^"]+)"', pw_step3.text).group(1)
            rc_reuse = await client.post(
                "/auth/login/mfa",
                data={"mfa_token": mfa_token3, "mfa_code": rc_first},
                follow_redirects=False,
            )
            assert rc_reuse.status_code == 401

            # 8. Kiosk PIN login remains unaffected by MFA
            pin_login = await client.post(
                "/auth/pin",
                data={"pin": "2468", "next": "/"},
                follow_redirects=False,
            )
            assert pin_login.status_code == 303
            assert client.cookies.get(SESSION_COOKIE_NAME)

            # 9. Disable MFA requires current password
            bad_disable = await client.post(
                "/profile/mfa/disable",
                data={"current_password": "WrongPassword!"},
                headers={"HX-Request": "true"},
            )
            assert bad_disable.status_code == 200
            assert "profile-mfa-error" in bad_disable.text

            ok_disable = await client.post(
                "/profile/mfa/disable",
                data={"current_password": "AdminPass123!"},
                headers={"HX-Request": "true"},
            )
            assert ok_disable.status_code == 200
            assert "profile-mfa-saved" in ok_disable.text

        async with factory() as session:
            user = (await session.execute(select(User).where(User.username == "admin"))).scalar_one()
            assert user.mfa_enabled is False
            assert user.totp_secret is None
            assert user.mfa_recovery_codes_json is None
    finally:
        await dispose_engine()


async def test_admin_reset_link_password_reset_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory = await _make_env(tmp_path, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # Login as admin
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "AdminPass123!"},
                follow_redirects=False,
            )
            assert login_resp.status_code == 303

            # Create a second user
            async with factory() as session:
                admin_user = (await session.execute(select(User).where(User.username == "admin"))).scalar_one()
                bob = await AuthService.create_user(
                    session,
                    username="bob",
                    display_name="Bob Maker",
                    role_id=admin_user.role_id,
                    password="OldPassword1!",
                )
                bob_id = bob.id

            # Admin generates one-time reset link via HTMX endpoint
            reset_link_resp = await client.post(
                f"/admin/users/{bob_id}/reset-link",
                headers={"HX-Request": "true"},
            )
            assert reset_link_resp.status_code == 200
            url_match = re.search(r"/reset-password\?token=([A-Za-z0-9_-]+)", reset_link_resp.text)
            assert url_match
            raw_token = url_match.group(1)

            # Log out admin
            await client.post("/auth/logout", follow_redirects=False)

            # GET /reset-password renders form
            get_reset = await client.get(f"/reset-password?token={raw_token}")
            assert get_reset.status_code == 200
            assert "reset-password-form" in get_reset.text

            # Mismatched passwords -> 400
            mismatch = await client.post(
                "/reset-password",
                data={"token": raw_token, "new_password": "NewPassword9!", "confirm_password": "OtherPassword9!"},
            )
            assert mismatch.status_code == 400

            # Valid password reset -> 200 + marks token used
            ok_reset = await client.post(
                "/reset-password",
                data={"token": raw_token, "new_password": "NewPassword9!", "confirm_password": "NewPassword9!"},
            )
            assert ok_reset.status_code == 200
            assert "reset-password-success" in ok_reset.text

            # Reusing used token -> 400
            reuse_reset = await client.post(
                "/reset-password",
                data={"token": raw_token, "new_password": "AnotherPassword9!", "confirm_password": "AnotherPassword9!"},
            )
            assert reuse_reset.status_code == 400

            # Bob can log in with the new password
            bob_login = await client.post(
                "/auth/login",
                data={"username": "bob", "password": "NewPassword9!"},
                follow_redirects=False,
            )
            assert bob_login.status_code == 303

            # Expired token is rejected
            async with factory() as session:
                tok_row, expired_raw = await AuthService.create_password_reset_token(
                    session,
                    user_id=bob_id,
                    ttl_hours=24,
                )
                tok_row.expires_at = utcnow() - timedelta(minutes=5)
                session.add(tok_row)
                await session.commit()

            exp_get = await client.get(f"/reset-password?token={expired_raw}")
            assert exp_get.status_code == 200
            assert "reset-password-invalid" in exp_get.text

            exp_post = await client.post(
                "/reset-password",
                data={"token": expired_raw, "new_password": "ExpiredTry9!", "confirm_password": "ExpiredTry9!"},
            )
            assert exp_post.status_code == 400

        # CLI emergency reset-password & disable-mfa
        async with factory() as session:
            bob = (await session.execute(select(User).where(User.username == "bob"))).scalar_one()
            bob.mfa_enabled = True
            bob.totp_secret = pyotp.random_base32()
            session.add(bob)
            await session.commit()

        parsed_mfa = build_parser().parse_args(["disable-mfa", "bob"])
        assert parsed_mfa.command == "disable-mfa"
        assert await cmd_disable_mfa("bob") == 0

        parsed_reset = build_parser().parse_args(["reset-password", "bob", "--password", "CliResetPass1!"])
        assert parsed_reset.command == "reset-password"
        assert await cmd_reset_password("bob", "CliResetPass1!") == 0

        async with factory() as session:
            bob = (await session.execute(select(User).where(User.username == "bob"))).scalar_one()
            assert bob.mfa_enabled is False
            assert bob.totp_secret is None
            assert AuthService.verify_secret(bob.password_hash, "CliResetPass1!")
    finally:
        await dispose_engine()
