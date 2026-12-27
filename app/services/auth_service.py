from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any, Literal
from urllib.parse import quote, urlencode

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, Response, status
import httpx
import pyotp
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import PasswordResetToken, Role, User, utcnow
from app.services.qr_service import QrService
from app.services.settings_service import EffectiveOIDCConfig, SettingsService

_password_hasher = PasswordHasher()

SESSION_COOKIE_NAME = "beaker_session"
LEGACY_USER_COOKIE_NAME = "beaker_user"
FLASH_COOKIE_NAME = "beaker_flash"
OIDC_STATE_COOKIE_NAME = "beaker_oidc_state"
OIDC_STATE_TTL_SECONDS = 600
DESKTOP_SESSION_TTL_SECONDS = 12 * 3600

_GUEST_GUARD_EXEMPT_EXACT: frozenset[str] = frozenset(
    {
        "/login",
        "/auth/login",
        "/auth/login/mfa",
        "/auth/pin",
        "/auth/rfid",
        "/auth/oidc/login",
        "/auth/oidc/callback",
        "/reset-password",
        "/logout",
        "/auth/logout",
        "/setup",
        "/auth/setup",
        "/api/health",
        "/api/auth/me",
        "/api/auth/login",
        "/api/auth/pin",
        "/api/auth/rfid",
        "/api/auth/logout",
        "/api/auth/setup",
    }
)
_GUEST_GUARD_EXEMPT_PREFIXES: tuple[str, ...] = (
    "/static/",
    "/custom-themes/",
    "/lang/",
    "/api/locale/",
    "/api/integrations/kicad/",
)

PIN_PATTERN = re.compile(r"^\d{4,6}$")
RFID_PATTERN = re.compile(r"^[A-Z0-9]{4,128}$")
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
PIN_RATE_LIMIT_MAX_ATTEMPTS = 5
PIN_RATE_LIMIT_WINDOW_SECONDS = 60
RFID_RATE_LIMIT_MAX_ATTEMPTS = 5
RFID_RATE_LIMIT_WINDOW_SECONDS = 60

ALL_PERMISSIONS: tuple[str, ...] = (
    "item:read",
    "hardware:trigger",
    "stock:adjust",
    "item:create",
    "item:update",
    "item:delete",
    "item:restore",
    "item:purge",
    "item:lend",
    "project:use",
    "project:read",
    "project:read_public",
    "wiki:read",
    "wiki:write",
    "wiki:manage_categories",
    "location:manage",
    "ai:approve_category",
    "restock:manage",
    "hardware:configure",
    "dataset:contribute",
    "user:manage",
    "role:manage",
    "system:admin",
)

DEFAULT_ROLES: dict[str, dict[str, object]] = {
    "guest": {
        "description": "Unauthenticated kiosk base role (read & locate only)",
        "permissions": ["item:read", "hardware:trigger", "wiki:read"],
    },
    "member": {
        "description": "Workshop member (stock adjustments, item capture, BOM use)",
        "permissions": [
            "item:read",
            "hardware:trigger",
            "stock:adjust",
            "item:create",
            "item:update",
            "item:lend",
            "project:use",
            "wiki:read",
            "wiki:write",
            "wiki:manage_categories",
        ],
    },
    "maintainer": {
        "description": "Area maintainer (locations, categories, restock, LED config, dataset contribution)",
        "permissions": [
            "item:read",
            "hardware:trigger",
            "stock:adjust",
            "item:create",
            "item:update",
            "item:delete",
            "item:restore",
            "item:lend",
            "project:use",
            "wiki:read",
            "wiki:write",
            "wiki:manage_categories",
            "location:manage",
            "ai:approve_category",
            "restock:manage",
            "hardware:configure",
            "dataset:contribute",
        ],
    },
    "admin": {
        "description": "System administrator with full workshop and backup privileges",
        "permissions": [
            "item:read",
            "hardware:trigger",
            "stock:adjust",
            "item:create",
            "item:update",
            "item:delete",
            "item:restore",
            "item:purge",
            "item:lend",
            "project:use",
            "wiki:read",
            "wiki:write",
            "wiki:manage_categories",
            "location:manage",
            "ai:approve_category",
            "restock:manage",
            "hardware:configure",
            "dataset:contribute",
            "user:manage",
            "role:manage",
            "system:admin",
        ],
    },
}

# Sliding-window rate-limit store: client_key -> list of failure timestamps (epoch seconds)
_pin_failure_timestamps: dict[str, list[float]] = {}
_rfid_failure_timestamps: dict[str, list[float]] = {}
_oidc_transport_override: httpx.AsyncBaseTransport | None = None


def set_oidc_transport_override(transport: httpx.AsyncBaseTransport | None) -> None:
    """Override HTTP transport for OIDC discovery/token/userinfo requests in offline tests."""
    global _oidc_transport_override
    _oidc_transport_override = transport


def get_oidc_transport_override() -> httpx.AsyncBaseTransport | None:
    return _oidc_transport_override


class AuthError(ValueError):
    """Base authentication / RBAC management error."""


class InvalidCredentialsError(AuthError):
    """Raised when username/password, kiosk PIN, or RFID badge verification fails."""

    def __init__(
        self,
        message: str = "Invalid credentials.",
        *,
        attempts_remaining: int | None = None,
        fallback_to_pin: bool = False,
    ) -> None:
        super().__init__(message)
        self.attempts_remaining = attempts_remaining
        self.fallback_to_pin = fallback_to_pin


class PINRateLimitError(AuthError):
    """Raised when a terminal/IP exceeds 5 failed PIN attempts within 60 seconds."""

    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.fallback_to_pin = False
        super().__init__(
            f"Too many failed PIN attempts. Try again in {self.retry_after_seconds}s."
        )


class RFIDRateLimitError(PINRateLimitError):
    """Raised when a terminal/IP exceeds 5 failed RFID/NFC badge scans within 60 seconds."""

    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.fallback_to_pin = True
        AuthError.__init__(
            self,
            f"Too many failed badge scans. Locked for {self.retry_after_seconds}s — please use your Kiosk PIN.",
        )


class RFIDDisabledError(AuthError):
    """Raised when Kiosk RFID/NFC badge login is attempted while disabled in system settings."""

    def __init__(self, message: str = "Kiosk RFID/NFC badge login is disabled — please use your Kiosk PIN.") -> None:
        self.fallback_to_pin = True
        super().__init__(message)


class OIDCError(AuthError):
    """Raised when OIDC configuration, discovery, state verification, or token exchange fails."""


class SetupAlreadyCompletedError(AuthError):
    """Raised when the one-time first-run setup wizard is invoked after an admin exists."""


class AuthRedirectException(Exception):
    """Raised by auth dependencies when an unauthenticated or unauthorized HTML request must redirect."""

    def __init__(
        self,
        url: str,
        *,
        status_code: int = status.HTTP_303_SEE_OTHER,
        hx_redirect: bool = False,
        flash_payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(url)
        self.url = url
        self.status_code = status_code
        self.hx_redirect = hx_redirect
        self.flash_payload = flash_payload


def normalize_plugin_domain(plugin_type: str | None) -> str:
    norm = (plugin_type or "electronics").strip().lower()
    if norm == "filaments":
        return "filament"
    if norm == "fastener":
        return "fasteners"
    return norm or "electronics"


@dataclass
class CurrentUserContext:
    user: User
    role: Role
    auth_method: Literal["disabled", "password", "pin", "rfid", "oidc", "guest", "test_cookie"] = "guest"
    kiosk_session: bool = False
    idle_timeout_seconds: int | None = None
    guest_allowed: bool = True

    @property
    def id(self) -> int:
        assert self.user.id is not None
        return self.user.id

    @property
    def username(self) -> str:
        return self.user.username

    @property
    def display_name(self) -> str:
        return self.user.display_name

    @property
    def locale(self) -> str | None:
        return self.user.locale

    @property
    def is_authenticated(self) -> bool:
        if self.auth_method == "disabled":
            return True
        return bool((self.user.id or 0) > 0 and self.user.username != "guest")

    def has_permission(self, permission: str) -> bool:
        perms = set(self.role.permissions or [])
        return "system:admin" in perms or permission in perms

    def has_any_permission(self, *permissions: str) -> bool:
        return any(self.has_permission(p) for p in permissions)

    def can_access_plugin(self, plugin_type: str) -> bool:
        if self.has_permission("system:admin"):
            return True
        allowed = self.role.allowed_plugin_types
        if not allowed:
            return True
        norm = normalize_plugin_domain(plugin_type)
        return norm in {normalize_plugin_domain(str(p)) for p in allowed if str(p).strip()}


class AuthService:
    """Authentication, Argon2id hashing, signed session, PIN rate-limit, and RBAC CRUD service."""

    @staticmethod
    def _now() -> float:
        return time.time()

    @staticmethod
    def hash_secret(plain_secret: str) -> str:
        return _password_hasher.hash(plain_secret)

    @staticmethod
    def verify_secret(secret_hash: str | None, plain_secret: str) -> bool:
        if not secret_hash or not plain_secret:
            return False
        try:
            return _password_hasher.verify(secret_hash, plain_secret)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    @staticmethod
    def validate_pin_format(pin: str) -> str:
        clean = (pin or "").strip()
        if not PIN_PATTERN.fullmatch(clean):
            raise AuthError("Kiosk PIN must be 4 to 6 digits (0-9).")
        return clean

    @staticmethod
    def validate_username(username: str) -> str:
        clean = (username or "").strip()
        if not USERNAME_PATTERN.fullmatch(clean) or clean.lower() == "guest":
            raise AuthError(
                "Username must be 2–64 characters (letters, digits, '.', '_', '-') and cannot be 'guest'."
            )
        return clean

    @staticmethod
    def validate_password(password: str) -> str:
        if not password or len(password) < 6:
            raise AuthError("Password must be at least 6 characters long.")
        return password

    @staticmethod
    def canonicalize_rfid_uid(raw_uid: str | None) -> str:
        text = (raw_uid or "").strip()
        if not text:
            return ""
        # Normalize common hex prefixes, colons, hyphens, spaces, dots, and underscores (Postel's Law)
        if text.lower().startswith("0x") and len(text) > 4:
            text = text[2:]
        cleaned = re.sub(r"[\s:\-_.]", "", text).upper()
        return cleaned

    @classmethod
    def validate_rfid_uid(cls, raw_uid: str | None) -> str:
        clean = cls.canonicalize_rfid_uid(raw_uid)
        if not RFID_PATTERN.fullmatch(clean):
            raise AuthError(
                "RFID/NFC badge UID must be 4 to 128 alphanumeric/hex characters (e.g. 04A29F11CC)."
            )
        return clean

    @classmethod
    def reset_rate_limits(cls) -> None:
        _pin_failure_timestamps.clear()
        _rfid_failure_timestamps.clear()

    @staticmethod
    def resolve_client_key(request: Request | None) -> str:
        if request is None:
            return "local"
        term_hdr = (request.headers.get("X-Terminal-ID") or "").strip()
        if term_hdr:
            return f"term:{term_hdr[:64]}"
        term_cookie = (request.cookies.get("beaker_terminal_id") or "").strip()
        if term_cookie:
            return f"term:{term_cookie[:64]}"
        xff = (request.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
        if xff:
            return f"ip:{xff}"
        host = request.client.host if request.client and request.client.host else "unknown"
        return f"ip:{host}"

    @classmethod
    def _sign_bytes(cls, raw_b64: str) -> str:
        secret = (get_settings().secret_key or "beaker-dev-secret-change-me").encode("utf-8")
        return hmac.new(secret, raw_b64.encode("ascii"), hashlib.sha256).hexdigest()

    @classmethod
    def create_session_token(
        cls,
        username: str,
        *,
        auth_method: Literal["password", "pin", "rfid", "oidc"] = "password",
        kiosk_session: bool = False,
        now_ts: float | None = None,
    ) -> str:
        ts = float(now_ts if now_ts is not None else cls._now())
        payload = {
            "u": username,
            "m": auth_method,
            "k": bool(kiosk_session or auth_method in ("pin", "rfid")),
            "iat": round(ts, 3),
            "last": round(ts, 3),
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = cls._sign_bytes(b64)
        return f"{b64}.{sig}"

    @classmethod
    def verify_session_token(
        cls,
        token: str | None,
        *,
        idle_timeout_seconds: int,
        force_kiosk_timeout: bool = False,
        desktop_ttl_seconds: int = DESKTOP_SESSION_TTL_SECONDS,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.rsplit(".", 1)
        if not b64 or not sig:
            return None
        expected_sig = cls._sign_bytes(b64)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            username = str(data.get("u") or "").strip()
            last_ts = float(data.get("last") or 0.0)
            method = str(data.get("m") or "password")
            is_kiosk = bool(data.get("k")) or method in ("pin", "rfid") or force_kiosk_timeout
        except Exception:
            return None

        if not username or last_ts <= 0:
            return None

        now = float(now_ts if now_ts is not None else cls._now())
        max_idle = max(10, int(idle_timeout_seconds)) if is_kiosk else max(60, int(desktop_ttl_seconds))
        elapsed = now - last_ts
        if elapsed > max_idle:
            return None

        norm_method: Literal["password", "pin", "rfid", "oidc"] = (
            method if method in ("password", "pin", "rfid", "oidc") else "password"  # type: ignore[assignment]
        )
        return {
            "username": username,
            "auth_method": norm_method,
            "kiosk_session": is_kiosk,
            "max_idle": max_idle,
            "remaining": max(1, int(round(max_idle - elapsed))),
        }

    @classmethod
    def set_session_cookie(
        cls,
        response: Response,
        *,
        username: str,
        auth_method: Literal["password", "pin", "rfid", "oidc"] = "password",
        kiosk_session: bool = False,
    ) -> str:
        token = cls.create_session_token(
            username,
            auth_method=auth_method,
            kiosk_session=kiosk_session,
        )
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return token

    @classmethod
    def clear_session_cookies(cls, response: Response) -> None:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(key=LEGACY_USER_COOKIE_NAME, path="/")

    @classmethod
    def encode_flash_cookie(cls, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = cls._sign_bytes(b64)
        return f"{b64}.{sig}"

    @classmethod
    def decode_flash_cookie(cls, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.rsplit(".", 1)
        if not b64 or not sig:
            return None
        if not hmac.compare_digest(sig, cls._sign_bytes(b64)):
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @classmethod
    def set_flash_cookie(cls, response: Response, payload: dict[str, Any]) -> None:
        response.set_cookie(
            key=FLASH_COOKIE_NAME,
            value=cls.encode_flash_cookie(payload),
            max_age=30,
            httponly=True,
            samesite="lax",
            path="/",
        )

    @classmethod
    async def ensure_default_roles(
        cls,
        session: AsyncSession,
        *,
        merge_builtin_permissions: bool = False,
    ) -> dict[str, Role]:
        roles_by_name: dict[str, Role] = {}
        existing_roles = (await session.execute(select(Role))).scalars().all()
        for r in existing_roles:
            roles_by_name[r.name] = r

        changed = False
        for name, meta in DEFAULT_ROLES.items():
            expected_perms = list(meta["permissions"])  # type: ignore[arg-type]
            if name not in roles_by_name:
                role = Role(
                    name=name,
                    description=str(meta["description"]),
                    permissions=expected_perms,
                )
                session.add(role)
                roles_by_name[name] = role
                changed = True
            elif merge_builtin_permissions or name == "admin":
                existing_role = roles_by_name[name]
                required = (
                    expected_perms
                    if merge_builtin_permissions
                    else ["user:manage", "role:manage", "system:admin"]
                )
                merged_perms = list(
                    dict.fromkeys([*(existing_role.permissions or []), *required])
                )
                if merged_perms != (existing_role.permissions or []):
                    existing_role.permissions = merged_perms
                    changed = True

        if changed:
            await session.flush()
        return roles_by_name

    @classmethod
    async def bootstrap_defaults(cls, session: AsyncSession) -> CurrentUserContext:
        """Ensure default roles and the system admin user exist (Home-Lab mode & test fixtures)."""
        roles_by_name = await cls.ensure_default_roles(session, merge_builtin_permissions=True)
        admin_role = roles_by_name["admin"]
        assert admin_role.id is not None

        stmt = select(User).where(User.username == "system")
        system_user = (await session.execute(stmt)).scalar_one_or_none()
        if system_user is None:
            settings = get_settings()
            init_pw = settings.admin_initial_password or "changeme"
            system_user = User(
                username="system",
                display_name="Workshop Admin",
                locale=None,
                role_id=admin_role.id,
                password_hash=cls.hash_secret(init_pw),
                is_active=True,
            )
            session.add(system_user)
        elif not system_user.is_active:
            system_user.is_active = True

        await session.commit()
        await session.refresh(system_user)
        await session.refresh(admin_role)
        return CurrentUserContext(
            user=system_user,
            role=admin_role,
            auth_method="disabled" if get_settings().auth_mode == "disabled" else "password",
        )

    @classmethod
    async def count_active_admins(
        cls,
        session: AsyncSession,
        *,
        exclude_user_id: int | None = None,
    ) -> int:
        rows = (
            await session.execute(
                select(User, Role)
                .join(Role, User.role_id == Role.id)
                .where(User.is_active.is_(True))
            )
        ).all()
        count = 0
        for u, r in rows:
            if exclude_user_id is not None and u.id == exclude_user_id:
                continue
            perms = set(r.permissions or [])
            if r.name == "admin" or "system:admin" in perms:
                count += 1
        return count

    @classmethod
    async def needs_initial_setup(cls, session: AsyncSession) -> bool:
        settings = get_settings()
        if settings.auth_mode != "local":
            return False
        return (await cls.count_active_admins(session)) == 0

    @classmethod
    async def bootstrap_startup(cls, session: AsyncSession) -> None:
        """
        Application lifespan bootstrap:
        - AUTH_MODE=disabled: ensures roles + default 'system' admin user.
        - AUTH_MODE=local: ensures default roles; if no active admin exists (or only 'system'
          exists while ADMIN_INITIAL_USER is explicitly configured), creates the initial admin
          from ADMIN_INITIAL_USER + ADMIN_INITIAL_PASSWORD when both are provided in .env.
          Otherwise leaves setup to the one-time browser wizard at /setup.
        """
        settings = get_settings()
        if settings.auth_mode == "disabled":
            await cls.bootstrap_defaults(session)
            return

        roles_by_name = await cls.ensure_default_roles(session, merge_builtin_permissions=False)
        admin_role = roles_by_name["admin"]
        assert admin_role.id is not None

        init_user = (settings.admin_initial_user or "").strip()
        init_pw = settings.admin_initial_password or ""

        # Deactivate the Home-Lab placeholder 'system' account when auth is enabled
        # so switching from AUTH_MODE=disabled to AUTH_MODE=local neither blocks /setup
        # nor leaves a default 'system' admin login active.
        if init_user.lower() != "system":
            system_user = (
                await session.execute(select(User).where(User.username == "system"))
            ).scalar_one_or_none()
            if system_user is not None and system_user.is_active:
                system_user.is_active = False
                await session.flush()

        active_admins = await cls.count_active_admins(session)

        if init_user and init_pw and active_admins == 0:
            existing = (
                await session.execute(
                    select(User).where(func.lower(User.username) == init_user.lower())
                )
            ).scalar_one_or_none()
            if existing is None:
                created = User(
                    username=init_user,
                    display_name=init_user if init_user != init_user.lower() else init_user.title(),
                    locale=None,
                    role_id=admin_role.id,
                    password_hash=cls.hash_secret(init_pw),
                    is_active=True,
                )
                session.add(created)

        await session.commit()

    @classmethod
    async def complete_initial_setup(
        cls,
        session: AsyncSession,
        *,
        username: str,
        display_name: str,
        password: str,
        kiosk_pin: str | None = None,
        email: str | None = None,
        locale: str | None = None,
    ) -> CurrentUserContext:
        if get_settings().auth_mode != "local":
            raise SetupAlreadyCompletedError("First-run wizard is only active in AUTH_MODE=local.")
        if not await cls.needs_initial_setup(session):
            raise SetupAlreadyCompletedError("Initial administrator setup has already been completed.")

        roles_by_name = await cls.ensure_default_roles(session)
        admin_role = roles_by_name["admin"]
        assert admin_role.id is not None

        user = await cls.create_user(
            session,
            username=username,
            display_name=display_name or username,
            role_id=admin_role.id,
            password=password,
            kiosk_pin=kiosk_pin if (kiosk_pin and kiosk_pin.strip()) else None,
            email=email,
            locale=locale,
            is_active=True,
        )
        return CurrentUserContext(user=user, role=admin_role, auth_method="password")

    @classmethod
    async def authenticate_password(
        cls,
        session: AsyncSession,
        *,
        username: str,
        password: str,
        kiosk_session: bool = False,
    ) -> CurrentUserContext:
        clean_user = (username or "").strip()
        if not clean_user or not password:
            raise InvalidCredentialsError("Please enter both username and password.")
        row = (
            await session.execute(
                select(User, Role)
                .join(Role, User.role_id == Role.id)
                .where(func.lower(User.username) == clean_user.lower())
            )
        ).first()
        if row is None:
            raise InvalidCredentialsError("Invalid username or password.")
        user, role = row[0], row[1]
        if not user.is_active:
            raise InvalidCredentialsError("This user account has been deactivated.")
        if not cls.verify_secret(user.password_hash, password):
            raise InvalidCredentialsError("Invalid username or password.")
        return CurrentUserContext(
            user=user,
            role=role,
            auth_method="password",
            kiosk_session=kiosk_session,
        )

    @classmethod
    def _prune_and_check_pin_rate_limit(cls, client_key: str, now_ts: float) -> list[float]:
        cutoff = now_ts - PIN_RATE_LIMIT_WINDOW_SECONDS
        history = [ts for ts in _pin_failure_timestamps.get(client_key, []) if ts > cutoff]
        if history:
            _pin_failure_timestamps[client_key] = history
        else:
            _pin_failure_timestamps.pop(client_key, None)

        if len(history) >= PIN_RATE_LIMIT_MAX_ATTEMPTS:
            oldest = min(history)
            retry_after = max(1, int(round((oldest + PIN_RATE_LIMIT_WINDOW_SECONDS) - now_ts)))
            raise PINRateLimitError(retry_after_seconds=retry_after)
        return history

    @classmethod
    async def authenticate_kiosk_pin(
        cls,
        session: AsyncSession,
        *,
        pin: str,
        client_key: str,
        username: str | None = None,
        now_ts: float | None = None,
    ) -> CurrentUserContext:
        now = float(now_ts if now_ts is not None else cls._now())
        history = cls._prune_and_check_pin_rate_limit(client_key, now)

        clean_pin = (pin or "").strip()
        if not PIN_PATTERN.fullmatch(clean_pin):
            history.append(now)
            _pin_failure_timestamps[client_key] = history
            rem = max(0, PIN_RATE_LIMIT_MAX_ATTEMPTS - len(history))
            raise InvalidCredentialsError(
                "Kiosk PIN must be 4 to 6 digits.",
                attempts_remaining=rem,
            )

        stmt = (
            select(User, Role)
            .join(Role, User.role_id == Role.id)
            .where(User.is_active.is_(True), User.kiosk_pin_hash.is_not(None))
        )
        candidates = list((await session.execute(stmt)).all())
        if username and username.strip():
            pref = username.strip().lower()
            candidates.sort(key=lambda pair: 0 if pair[0].username.lower() == pref else 1)

        matched: tuple[User, Role] | None = None
        for user, role in candidates:
            if username and username.strip() and user.username.lower() != username.strip().lower():
                continue
            if cls.verify_secret(user.kiosk_pin_hash, clean_pin):
                matched = (user, role)
                break

        if matched is None:
            history.append(now)
            _pin_failure_timestamps[client_key] = history
            rem = max(0, PIN_RATE_LIMIT_MAX_ATTEMPTS - len(history))
            raise InvalidCredentialsError(
                "Invalid kiosk PIN.",
                attempts_remaining=rem,
            )

        _pin_failure_timestamps.pop(client_key, None)
        kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
        return CurrentUserContext(
            user=matched[0],
            role=matched[1],
            auth_method="pin",
            kiosk_session=True,
            idle_timeout_seconds=kiosk_cfg.kiosk_auto_logout_seconds,
        )

    @classmethod
    async def ensure_unique_active_pin(
        cls,
        session: AsyncSession,
        plain_pin: str,
        *,
        exclude_user_id: int | None = None,
    ) -> None:
        rows = (
            await session.execute(
                select(User).where(User.is_active.is_(True), User.kiosk_pin_hash.is_not(None))
            )
        ).scalars().all()
        for existing in rows:
            if exclude_user_id is not None and existing.id == exclude_user_id:
                continue
            if cls.verify_secret(existing.kiosk_pin_hash, plain_pin):
                raise AuthError(
                    "This Kiosk PIN is already assigned to another active workshop user."
                )

    @classmethod
    def _prune_and_check_rfid_rate_limit(cls, client_key: str, now_ts: float) -> list[float]:
        cutoff = now_ts - RFID_RATE_LIMIT_WINDOW_SECONDS
        history = [ts for ts in _rfid_failure_timestamps.get(client_key, []) if ts > cutoff]
        if history:
            _rfid_failure_timestamps[client_key] = history
        else:
            _rfid_failure_timestamps.pop(client_key, None)

        if len(history) >= RFID_RATE_LIMIT_MAX_ATTEMPTS:
            oldest = min(history)
            retry_after = max(1, int(round((oldest + RFID_RATE_LIMIT_WINDOW_SECONDS) - now_ts)))
            raise RFIDRateLimitError(retry_after_seconds=retry_after)
        return history

    @classmethod
    async def ensure_unique_rfid_uid(
        cls,
        session: AsyncSession,
        raw_uid: str,
        *,
        exclude_user_id: int | None = None,
    ) -> str:
        clean_uid = cls.validate_rfid_uid(raw_uid)
        rows = (
            await session.execute(select(User).where(User.rfid_uid.is_not(None)))
        ).scalars().all()
        for existing in rows:
            if exclude_user_id is not None and existing.id == exclude_user_id:
                continue
            if cls.canonicalize_rfid_uid(existing.rfid_uid) == clean_uid:
                raise AuthError(
                    f"RFID/NFC badge UID '{clean_uid}' is already linked to another workshop user."
                )
        return clean_uid

    @classmethod
    async def authenticate_kiosk_rfid(
        cls,
        session: AsyncSession,
        *,
        rfid_uid: str,
        client_key: str,
        now_ts: float | None = None,
    ) -> CurrentUserContext:
        kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
        if not kiosk_cfg.kiosk_rfid_enabled:
            raise RFIDDisabledError()

        now = float(now_ts if now_ts is not None else cls._now())
        history = cls._prune_and_check_rfid_rate_limit(client_key, now)

        clean_uid = cls.canonicalize_rfid_uid(rfid_uid)
        if not RFID_PATTERN.fullmatch(clean_uid):
            history.append(now)
            _rfid_failure_timestamps[client_key] = history
            rem = max(0, RFID_RATE_LIMIT_MAX_ATTEMPTS - len(history))
            raise InvalidCredentialsError(
                "Invalid RFID/NFC badge UID — please enter your Kiosk PIN.",
                attempts_remaining=rem,
                fallback_to_pin=True,
            )

        stmt = (
            select(User, Role)
            .join(Role, User.role_id == Role.id)
            .where(User.is_active.is_(True), User.rfid_uid.is_not(None))
        )
        candidates = list((await session.execute(stmt)).all())
        matched: tuple[User, Role] | None = None
        for user, role in candidates:
            if hmac.compare_digest(cls.canonicalize_rfid_uid(user.rfid_uid), clean_uid):
                matched = (user, role)
                break

        if matched is None:
            history.append(now)
            _rfid_failure_timestamps[client_key] = history
            rem = max(0, RFID_RATE_LIMIT_MAX_ATTEMPTS - len(history))
            raise InvalidCredentialsError(
                "Badge not recognized — please enter your Kiosk PIN.",
                attempts_remaining=rem,
                fallback_to_pin=True,
            )

        _rfid_failure_timestamps.pop(client_key, None)
        return CurrentUserContext(
            user=matched[0],
            role=matched[1],
            auth_method="rfid",
            kiosk_session=True,
            idle_timeout_seconds=kiosk_cfg.kiosk_auto_logout_seconds,
        )

    @classmethod
    async def list_users_with_roles(cls, session: AsyncSession) -> list[tuple[User, Role]]:
        await cls.ensure_default_roles(session)
        rows = (
            await session.execute(
                select(User, Role)
                .join(Role, User.role_id == Role.id)
                .order_by(User.is_active.desc(), User.username.asc())
            )
        ).all()
        return [(r[0], r[1]) for r in rows]

    @classmethod
    async def list_roles_with_counts(cls, session: AsyncSession) -> list[tuple[Role, int]]:
        await cls.ensure_default_roles(session)
        roles = (await session.execute(select(Role).order_by(Role.id.asc()))).scalars().all()
        counts_raw = (
            await session.execute(
                select(User.role_id, func.count(User.id)).group_by(User.role_id)
            )
        ).all()
        counts_map = {int(rid): int(cnt) for rid, cnt in counts_raw if rid is not None}
        return [(role, counts_map.get(role.id or 0, 0)) for role in roles]

    @classmethod
    async def create_user(
        cls,
        session: AsyncSession,
        *,
        username: str,
        display_name: str,
        role_id: int,
        password: str | None = None,
        kiosk_pin: str | None = None,
        rfid_uid: str | None = None,
        oidc_subject: str | None = None,
        email: str | None = None,
        locale: str | None = None,
        is_active: bool = True,
    ) -> User:
        clean_username = cls.validate_username(username)
        dup = (
            await session.execute(
                select(User).where(func.lower(User.username) == clean_username.lower())
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise AuthError(f"Username '{clean_username}' is already taken.")

        role = await session.get(Role, role_id)
        if role is None:
            raise AuthError(f"Role #{role_id} does not exist.")

        pw_hash: str | None = None
        if password is not None and password != "":
            cls.validate_password(password)
            pw_hash = cls.hash_secret(password)

        pin_hash: str | None = None
        if kiosk_pin is not None and kiosk_pin.strip() != "":
            clean_pin = cls.validate_pin_format(kiosk_pin)
            if is_active:
                await cls.ensure_unique_active_pin(session, clean_pin)
            pin_hash = cls.hash_secret(clean_pin)

        clean_rfid: str | None = None
        if rfid_uid is not None and rfid_uid.strip() != "":
            clean_rfid = await cls.ensure_unique_rfid_uid(session, rfid_uid)

        clean_disp = (display_name or "").strip() or clean_username
        clean_email = (email or "").strip() or None
        norm_locale = (locale or "").strip().lower()
        eff_locale = norm_locale if norm_locale in ("en", "de") else None

        user = User(
            username=clean_username,
            display_name=clean_disp,
            email=clean_email,
            locale=eff_locale,
            password_hash=pw_hash,
            kiosk_pin_hash=pin_hash,
            rfid_uid=clean_rfid,
            oidc_subject=(oidc_subject or "").strip() or None,
            role_id=role_id,
            is_active=bool(is_active),
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user

    @classmethod
    async def update_user(
        cls,
        session: AsyncSession,
        user_id: int,
        *,
        actor_user_id: int | None = None,
        display_name: str | None = None,
        email: str | None = None,
        locale: str | None = None,
        role_id: int | None = None,
        is_active: bool | None = None,
        new_password: str | None = None,
        new_kiosk_pin: str | None = None,
        clear_kiosk_pin: bool = False,
        new_rfid_uid: str | None = None,
        clear_rfid_uid: bool = False,
    ) -> User:
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError(f"User #{user_id} not found.")

        current_role = await session.get(Role, user.role_id)
        target_role = current_role
        if role_id is not None and role_id != user.role_id:
            target_role = await session.get(Role, role_id)
            if target_role is None:
                raise AuthError(f"Role #{role_id} does not exist.")

        was_admin = bool(
            current_role
            and (current_role.name == "admin" or "system:admin" in (current_role.permissions or []))
        )
        will_be_active = user.is_active if is_active is None else bool(is_active)
        will_be_admin = bool(
            target_role
            and (target_role.name == "admin" or "system:admin" in (target_role.permissions or []))
        )

        if actor_user_id is not None and user.id == actor_user_id and not will_be_active:
            raise AuthError("You cannot deactivate your own active account.")

        if was_admin and user.is_active and (not will_be_active or not will_be_admin):
            other_admins = await cls.count_active_admins(session, exclude_user_id=user.id)
            if other_admins == 0:
                raise AuthError("At least one active administrator account must remain.")

        if display_name is not None and display_name.strip():
            user.display_name = display_name.strip()
        if email is not None:
            user.email = email.strip() or None
        if locale is not None:
            norm_loc = locale.strip().lower()
            user.locale = norm_loc if norm_loc in ("en", "de") else None
        if target_role is not None and target_role.id is not None:
            user.role_id = target_role.id
        if is_active is not None:
            user.is_active = bool(is_active)

        if new_password is not None and new_password != "":
            cls.validate_password(new_password)
            user.password_hash = cls.hash_secret(new_password)

        if clear_kiosk_pin:
            user.kiosk_pin_hash = None
        elif new_kiosk_pin is not None and new_kiosk_pin.strip() != "":
            clean_pin = cls.validate_pin_format(new_kiosk_pin)
            if user.is_active:
                await cls.ensure_unique_active_pin(session, clean_pin, exclude_user_id=user.id)
            user.kiosk_pin_hash = cls.hash_secret(clean_pin)

        if clear_rfid_uid:
            user.rfid_uid = None
        elif new_rfid_uid is not None and new_rfid_uid.strip() != "":
            user.rfid_uid = await cls.ensure_unique_rfid_uid(
                session,
                new_rfid_uid,
                exclude_user_id=user.id,
            )

        await session.commit()
        await session.refresh(user)
        return user

    @classmethod
    async def persist_user_locale(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        locale: str,
    ) -> None:
        """Persist explicit language selection on authenticated database users."""
        norm = (locale or "").strip().lower()
        if norm not in ("en", "de"):
            return
        user_id = current_user.user.id or 0
        if user_id <= 0 or current_user.username == "guest":
            return
        if current_user.auth_method == "disabled" and current_user.user.locale is None:
            return
        db_user = await session.get(User, user_id)
        if db_user is None:
            return
        if db_user.locale != norm:
            db_user.locale = norm
            await session.commit()
            await session.refresh(db_user)
        current_user.user.locale = norm

    @classmethod
    async def create_role(
        cls,
        session: AsyncSession,
        *,
        name: str,
        description: str = "",
        permissions: list[str] | None = None,
        allowed_plugin_types: list[str] | None = None,
    ) -> Role:
        clean_name = re.sub(r"[^a-z0-9_-]", "_", (name or "").strip().lower()).strip("_")
        if len(clean_name) < 2:
            raise AuthError("Role name must be at least 2 alphanumeric characters.")
        existing = (
            await session.execute(select(Role).where(func.lower(Role.name) == clean_name))
        ).scalar_one_or_none()
        if existing is not None:
            raise AuthError(f"Role '{clean_name}' already exists.")

        valid_perms = [p for p in dict.fromkeys(permissions or []) if p in ALL_PERMISSIONS]
        if "item:read" not in valid_perms:
            valid_perms.insert(0, "item:read")

        clean_plugins = cls._normalize_allowed_plugins(allowed_plugin_types)
        role = Role(
            name=clean_name,
            description=(description or "").strip(),
            permissions=valid_perms,
            allowed_plugin_types=clean_plugins,
        )
        session.add(role)
        await session.commit()
        await session.refresh(role)
        return role

    @staticmethod
    def _normalize_allowed_plugins(allowed_plugin_types: list[str] | None) -> list[str] | None:
        if not allowed_plugin_types:
            return None
        cleaned = list(
            dict.fromkeys(
                normalize_plugin_domain(p)
                for p in allowed_plugin_types
                if str(p or "").strip() and str(p or "").strip().lower() not in ("all", "*")
            )
        )
        return cleaned or None

    @classmethod
    async def update_role(
        cls,
        session: AsyncSession,
        role_id: int,
        *,
        description: str | None = None,
        permissions: list[str] | None = None,
        allowed_plugin_types: list[str] | None = None,
        update_allowed_plugins: bool = True,
    ) -> Role:
        role = await session.get(Role, role_id)
        if role is None:
            raise AuthError(f"Role #{role_id} not found.")

        if description is not None:
            role.description = description.strip()

        if permissions is not None:
            valid_perms = [p for p in dict.fromkeys(permissions) if p in ALL_PERMISSIONS]
            if role.name == "admin":
                for mandatory in ("item:read", "user:manage", "role:manage", "system:admin"):
                    if mandatory not in valid_perms:
                        valid_perms.append(mandatory)
            role.permissions = valid_perms

        if update_allowed_plugins:
            role.allowed_plugin_types = (
                None if role.name == "admin" else cls._normalize_allowed_plugins(allowed_plugin_types)
            )

        await session.commit()
        await session.refresh(role)
        return role

    # ------------------------------------------------------------------ OIDC / OAuth2

    @staticmethod
    def _build_oidc_http_client(timeout: float = 10.0) -> httpx.AsyncClient:
        override = get_oidc_transport_override()
        if override is not None:
            return httpx.AsyncClient(transport=override, timeout=timeout)
        return httpx.AsyncClient(timeout=timeout)

    @classmethod
    async def discover_oidc_endpoints(cls, oidc_cfg: EffectiveOIDCConfig) -> dict[str, str]:
        issuer = (oidc_cfg.issuer_url or "").strip().rstrip("/")
        if not issuer or not oidc_cfg.client_id.strip():
            raise OIDCError(
                "OIDC is not configured yet (OIDC_ISSUER_URL and OIDC_CLIENT_ID are required)."
            )
        discovery_url = (
            issuer
            if issuer.endswith("/.well-known/openid-configuration")
            else f"{issuer}/.well-known/openid-configuration"
        )
        async with cls._build_oidc_http_client() as client:
            try:
                resp = await client.get(discovery_url, headers={"Accept": "application/json"})
            except httpx.HTTPError as exc:
                raise OIDCError(f"Failed to contact OIDC provider discovery endpoint: {exc}") from exc

            if resp.status_code == 404 and "github.com" in issuer.lower():
                return {
                    "authorization_endpoint": "https://github.com/login/oauth/authorize",
                    "token_endpoint": "https://github.com/login/oauth/access_token",
                    "userinfo_endpoint": "https://api.github.com/user",
                }
            if resp.status_code != 200:
                raise OIDCError(
                    f"OIDC discovery returned HTTP {resp.status_code} at {discovery_url}."
                )
            try:
                doc = resp.json()
            except ValueError as exc:
                raise OIDCError("OIDC discovery endpoint did not return valid JSON.") from exc

        auth_ep = str(doc.get("authorization_endpoint") or "").strip()
        token_ep = str(doc.get("token_endpoint") or "").strip()
        userinfo_ep = str(doc.get("userinfo_endpoint") or "").strip()
        if not auth_ep or not token_ep:
            raise OIDCError(
                "OIDC discovery metadata is missing 'authorization_endpoint' or 'token_endpoint'."
            )
        return {
            "authorization_endpoint": auth_ep,
            "token_endpoint": token_ep,
            "userinfo_endpoint": userinfo_ep,
        }

    @classmethod
    def encode_oidc_state_cookie(cls, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"{b64}.{cls._sign_bytes(b64)}"

    @classmethod
    def decode_oidc_state_cookie(
        cls,
        token: str | None,
        *,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.rsplit(".", 1)
        if not b64 or not sig or not hmac.compare_digest(sig, cls._sign_bytes(b64)):
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            iat = float(data.get("iat") or 0.0)
        except Exception:
            return None
        now = float(now_ts if now_ts is not None else cls._now())
        if iat <= 0 or (now - iat) > OIDC_STATE_TTL_SECONDS:
            return None
        return data

    @classmethod
    async def build_oidc_login_redirect(
        cls,
        session: AsyncSession,
        *,
        redirect_uri: str,
        next_url: str = "/",
        now_ts: float | None = None,
    ) -> tuple[str, str]:
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        endpoints = await cls.discover_oidc_endpoints(oidc_cfg)
        eff_redirect_uri = (oidc_cfg.redirect_uri or redirect_uri).strip()
        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        challenge_digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(challenge_digest).decode("ascii").rstrip("=")

        ts = float(now_ts if now_ts is not None else cls._now())
        state_cookie = cls.encode_oidc_state_cookie(
            {
                "s": state,
                "cv": code_verifier,
                "next": next_url or "/",
                "ru": eff_redirect_uri,
                "iat": round(ts, 3),
            }
        )
        params = {
            "response_type": "code",
            "client_id": oidc_cfg.client_id,
            "redirect_uri": eff_redirect_uri,
            "scope": oidc_cfg.scopes or "openid profile email",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in endpoints["authorization_endpoint"] else "?"
        authorize_url = f"{endpoints['authorization_endpoint']}{sep}{urlencode(params)}"
        return authorize_url, state_cookie

    @staticmethod
    def decode_jwt_payload_claims(jwt_token: str) -> dict[str, Any]:
        parts = (jwt_token or "").strip().split(".")
        if len(parts) < 2:
            return {}
        payload_b64 = parts[1]
        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            return decoded if isinstance(decoded, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def extract_oidc_claim_values(claims: dict[str, Any], claim_path: str) -> list[str]:
        clean_path = (claim_path or "").strip()
        if not clean_path or not isinstance(claims, dict):
            return []
        node: Any = claims
        if clean_path in node:
            node = node[clean_path]
        else:
            for segment in clean_path.split("."):
                if isinstance(node, dict) and segment in node:
                    node = node[segment]
                else:
                    return []
        raw_items: list[str] = []
        if isinstance(node, list):
            for entry in node:
                if isinstance(entry, (str, int)):
                    val = str(entry).strip()
                    if val:
                        raw_items.append(val)
        elif isinstance(node, str):
            for tok in re.split(r"[,;\s]+", node.strip()):
                if tok.strip():
                    raw_items.append(tok.strip())
        return raw_items

    @classmethod
    def resolve_oidc_role_name(
        cls,
        claims: dict[str, Any],
        *,
        role_claim: str,
        role_map: dict[str, str],
        default_role: str = "member",
        available_roles: set[str] | None = None,
    ) -> str:
        fallback = (default_role or "member").strip().lower()
        if available_roles and fallback not in available_roles:
            fallback = "member" if "member" in available_roles else next(iter(available_roles))
        if not role_map:
            return fallback

        claim_values = cls.extract_oidc_claim_values(claims, role_claim)
        if not claim_values:
            return fallback

        lower_map = {k.lower(): v.lower() for k, v in role_map.items()}
        rank = {"admin": 40, "maintainer": 30, "member": 20, "guest": 0}
        matched_roles: list[str] = []
        for cv in claim_values:
            mapped = role_map.get(cv) or lower_map.get(cv.lower())
            if mapped:
                norm_role = mapped.strip().lower()
                if not available_roles or norm_role in available_roles:
                    matched_roles.append(norm_role)

        if not matched_roles:
            return fallback
        matched_roles.sort(key=lambda r: rank.get(r, 25), reverse=True)
        return matched_roles[0]

    @staticmethod
    def _sanitize_oidc_username(claims: dict[str, Any], sub: str) -> str:
        candidates = [
            claims.get("preferred_username"),
            claims.get("login"),
            claims.get("nickname"),
            str(claims.get("email") or "").split("@", 1)[0],
            f"oidc_{hashlib.sha256(sub.encode('utf-8')).hexdigest()[:10]}",
        ]
        for cand in candidates:
            raw = str(cand or "").strip()
            if not raw:
                continue
            cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")[:56]
            if len(cleaned) >= 2 and cleaned.lower() not in ("guest", "system"):
                return cleaned
        return f"oidc_{hashlib.sha256(sub.encode('utf-8')).hexdigest()[:10]}"

    @classmethod
    async def authenticate_or_provision_oidc_user(
        cls,
        session: AsyncSession,
        *,
        claims: dict[str, Any],
        oidc_cfg: EffectiveOIDCConfig,
        kiosk_session: bool = False,
    ) -> CurrentUserContext:
        sub_raw = claims.get("sub") if claims.get("sub") is not None else claims.get("id")
        sub = str(sub_raw or "").strip()
        if not sub:
            raise OIDCError("OIDC provider response is missing required subject ('sub') claim.")

        roles_by_name = await cls.ensure_default_roles(session)
        all_roles = (await session.execute(select(Role))).scalars().all()
        for r in all_roles:
            roles_by_name[r.name.lower()] = r

        target_role_name = cls.resolve_oidc_role_name(
            claims,
            role_claim=oidc_cfg.role_claim,
            role_map=oidc_cfg.role_map,
            default_role=oidc_cfg.default_role,
            available_roles=set(roles_by_name.keys()),
        )
        target_role = roles_by_name.get(target_role_name) or roles_by_name["member"]
        assert target_role.id is not None

        email = str(claims.get("email") or "").strip() or None
        display_name = (
            str(claims.get("name") or claims.get("display_name") or "").strip() or None
        )
        base_username = cls._sanitize_oidc_username(claims, sub)

        # 1. Match by oidc_subject
        user = (
            await session.execute(select(User).where(User.oidc_subject == sub))
        ).scalar_one_or_none()

        # 2. Match by verified email (if not already bound to a different OIDC subject)
        if user is None and email:
            by_email = (
                await session.execute(
                    select(User).where(func.lower(User.email) == email.lower())
                )
            ).scalars().first()
            if by_email is not None and not by_email.oidc_subject:
                user = by_email

        # 3. Match by exact username if unbound to another OIDC subject
        if user is None:
            by_uname = (
                await session.execute(
                    select(User).where(func.lower(User.username) == base_username.lower())
                )
            ).scalar_one_or_none()
            if by_uname is not None and not by_uname.oidc_subject and by_uname.username != "system":
                user = by_uname

        if user is not None:
            if not user.is_active:
                raise InvalidCredentialsError("This user account has been deactivated.")
            if not user.oidc_subject:
                user.oidc_subject = sub
            if email and not user.email:
                user.email = email
            if display_name and (not user.display_name or user.display_name == user.username):
                user.display_name = display_name[:120]
            if oidc_cfg.role_map and user.role_id != target_role.id:
                current_role = await session.get(Role, user.role_id)
                was_admin = bool(
                    current_role
                    and (
                        current_role.name == "admin"
                        or "system:admin" in (current_role.permissions or [])
                    )
                )
                will_be_admin = bool(
                    target_role.name == "admin" or "system:admin" in (target_role.permissions or [])
                )
                if not was_admin or will_be_admin or (
                    await cls.count_active_admins(session, exclude_user_id=user.id) > 0
                ):
                    user.role_id = target_role.id
            await session.commit()
            await session.refresh(user)
            final_role = await session.get(Role, user.role_id) or target_role
        else:
            candidate_uname = base_username
            suffix = 2
            while (
                await session.execute(
                    select(User.id).where(func.lower(User.username) == candidate_uname.lower())
                )
            ).first() is not None:
                candidate_uname = f"{base_username[:50]}_{suffix}"
                suffix += 1
            user = await cls.create_user(
                session,
                username=candidate_uname,
                display_name=(display_name or candidate_uname)[:120],
                role_id=target_role.id,
                email=email,
                oidc_subject=sub,
                is_active=True,
            )
            final_role = target_role

        return CurrentUserContext(
            user=user,
            role=final_role,
            auth_method="oidc",
            kiosk_session=kiosk_session,
        )

    @classmethod
    async def complete_oidc_callback(
        cls,
        session: AsyncSession,
        *,
        code: str,
        state: str,
        state_cookie: str | None,
        redirect_uri: str,
        kiosk_session: bool = False,
        now_ts: float | None = None,
    ) -> tuple[CurrentUserContext, str]:
        clean_code = (code or "").strip()
        clean_state = (state or "").strip()
        if not clean_code or not clean_state:
            raise OIDCError("Missing authorization 'code' or 'state' parameter in OIDC callback.")

        cookie_data = cls.decode_oidc_state_cookie(state_cookie, now_ts=now_ts)
        if cookie_data is None:
            raise OIDCError("OIDC login state expired or is invalid. Please try signing in again.")

        expected_state = str(cookie_data.get("s") or "")
        if not expected_state or not hmac.compare_digest(expected_state, clean_state):
            raise OIDCError("OIDC CSRF state mismatch.")

        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        endpoints = await cls.discover_oidc_endpoints(oidc_cfg)
        eff_redirect_uri = str(cookie_data.get("ru") or oidc_cfg.redirect_uri or redirect_uri).strip()
        code_verifier = str(cookie_data.get("cv") or "").strip()
        next_url = str(cookie_data.get("next") or "/").strip() or "/"

        token_form: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": clean_code,
            "redirect_uri": eff_redirect_uri,
            "client_id": oidc_cfg.client_id,
        }
        if oidc_cfg.client_secret:
            token_form["client_secret"] = oidc_cfg.client_secret
        if code_verifier:
            token_form["code_verifier"] = code_verifier

        async with cls._build_oidc_http_client() as client:
            try:
                tok_resp = await client.post(
                    endpoints["token_endpoint"],
                    data=token_form,
                    headers={"Accept": "application/json"},
                )
            except httpx.HTTPError as exc:
                raise OIDCError(f"OIDC token exchange request failed: {exc}") from exc

            if tok_resp.status_code != 200:
                raise OIDCError(f"OIDC token exchange failed with HTTP {tok_resp.status_code}.")
            try:
                tok_json = tok_resp.json()
            except ValueError as exc:
                raise OIDCError("OIDC token endpoint did not return valid JSON.") from exc

            if tok_json.get("error"):
                desc = tok_json.get("error_description") or tok_json.get("error")
                raise OIDCError(f"OIDC token error: {desc}")

            claims: dict[str, Any] = {}
            raw_id_token = str(tok_json.get("id_token") or "").strip()
            if raw_id_token:
                claims.update(cls.decode_jwt_payload_claims(raw_id_token))

            access_token = str(tok_json.get("access_token") or "").strip()
            userinfo_ep = endpoints.get("userinfo_endpoint") or ""
            if userinfo_ep and access_token:
                try:
                    ui_resp = await client.get(
                        userinfo_ep,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Accept": "application/json",
                        },
                    )
                    if ui_resp.status_code == 200:
                        ui_json = ui_resp.json()
                        if isinstance(ui_json, dict):
                            claims.update(ui_json)
                except (httpx.HTTPError, ValueError):
                    if not claims:
                        raise OIDCError("Failed to fetch OIDC userinfo claims.")

        if not claims:
            raise OIDCError("OIDC provider returned neither an id_token nor userinfo claims.")

        ctx = await cls.authenticate_or_provision_oidc_user(
            session,
            claims=claims,
            oidc_cfg=oidc_cfg,
            kiosk_session=kiosk_session,
        )
        return ctx, next_url

    # ------------------------------------------------------------------
    # TOTP MFA & Password Reset Tokens
    # ------------------------------------------------------------------

    @staticmethod
    def generate_totp_secret() -> str:
        return pyotp.random_base32()

    @staticmethod
    def build_totp_uri(secret: str, username: str, issuer: str = "BEAKER") -> str:
        return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=issuer)

    @staticmethod
    def generate_totp_qr_data_uri(uri: str) -> str:
        svg_str = QrService.generate_svg(uri, box_size=6, border=2)
        b64 = base64.b64encode(svg_str.encode("utf-8")).decode("ascii")
        return f"data:image/svg+xml;base64,{b64}"

    @staticmethod
    def verify_totp_code(secret: str | None, code: str) -> bool:
        if not secret:
            return False
        clean = re.sub(r"[\s-]+", "", (code or "").strip())
        if not clean.isdigit() or len(clean) != 6:
            return False
        try:
            return bool(pyotp.TOTP(secret).verify(clean, valid_window=1))
        except Exception:
            return False

    @staticmethod
    def normalize_recovery_code(raw: str) -> str:
        return re.sub(r"[^A-Za-z0-9]", "", (raw or "").strip()).upper()

    @staticmethod
    def generate_recovery_codes(count: int = 8) -> list[str]:
        codes: list[str] = []
        for _ in range(count):
            raw = secrets.token_hex(4).upper()
            codes.append(f"{raw[:4]}-{raw[4:]}")
        return codes

    @classmethod
    def _encode_signed_payload(cls, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = cls._sign_bytes(b64)
        return f"{b64}.{sig}"

    @classmethod
    def _decode_signed_payload(cls, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.rsplit(".", 1)
        if not b64 or not sig or not hmac.compare_digest(sig, cls._sign_bytes(b64)):
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            exp = float(data.get("exp") or 0.0)
            if exp and cls._now() > exp:
                return None
            return data
        except Exception:
            return None

    @classmethod
    def create_mfa_setup_token(cls, user_id: int, secret: str, ttl_seconds: int = 900) -> str:
        return cls._encode_signed_payload(
            {
                "kind": "mfa_setup",
                "uid": int(user_id),
                "s": secret,
                "exp": round(cls._now() + ttl_seconds, 3),
            }
        )

    @classmethod
    def verify_mfa_setup_token(cls, token: str | None, user_id: int) -> str | None:
        data = cls._decode_signed_payload(token)
        if not data or data.get("kind") != "mfa_setup":
            return None
        if int(data.get("uid") or -1) != int(user_id):
            return None
        secret = str(data.get("s") or "").strip()
        return secret or None

    @classmethod
    def create_mfa_challenge_token(
        cls,
        *,
        user_id: int,
        username: str,
        kiosk_session: bool,
        next_url: str,
        ttl_seconds: int = 600,
    ) -> str:
        return cls._encode_signed_payload(
            {
                "kind": "mfa_login",
                "uid": int(user_id),
                "u": username,
                "k": bool(kiosk_session),
                "next": next_url or "/",
                "exp": round(cls._now() + ttl_seconds, 3),
            }
        )

    @classmethod
    def verify_mfa_challenge_token(cls, token: str | None) -> dict[str, Any] | None:
        data = cls._decode_signed_payload(token)
        if not data or data.get("kind") != "mfa_login":
            return None
        if not data.get("uid") or not data.get("u"):
            return None
        return data

    @classmethod
    async def enable_user_mfa(
        cls,
        session: AsyncSession,
        *,
        user: User,
        secret: str,
        code: str,
    ) -> list[str]:
        if not cls.verify_totp_code(secret, code):
            raise InvalidCredentialsError("Invalid 6-digit verification code.")
        recovery_codes = cls.generate_recovery_codes(8)
        hashed_codes = [cls.hash_secret(cls.normalize_recovery_code(c)) for c in recovery_codes]
        user.totp_secret = secret
        user.mfa_enabled = True
        user.mfa_recovery_codes_json = hashed_codes
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return recovery_codes

    @classmethod
    async def disable_user_mfa(
        cls,
        session: AsyncSession,
        *,
        user: User,
        current_password: str | None = None,
        require_password: bool = True,
    ) -> None:
        if require_password and user.password_hash:
            if not current_password or not cls.verify_secret(user.password_hash, current_password):
                raise InvalidCredentialsError("Current password is incorrect.")
        user.totp_secret = None
        user.mfa_enabled = False
        user.mfa_recovery_codes_json = None
        session.add(user)
        await session.commit()
        await session.refresh(user)

    @classmethod
    async def verify_login_mfa(
        cls,
        session: AsyncSession,
        *,
        user: User,
        code: str,
    ) -> bool:
        if not user.mfa_enabled or not user.totp_secret:
            return True
        if cls.verify_totp_code(user.totp_secret, code):
            return True
        norm = cls.normalize_recovery_code(code)
        if not norm or not user.mfa_recovery_codes_json:
            return False
        hashes = list(user.mfa_recovery_codes_json)
        for idx, hashed in enumerate(hashes):
            if cls.verify_secret(hashed, norm):
                remaining = hashes[:idx] + hashes[idx + 1 :]
                user.mfa_recovery_codes_json = remaining
                session.add(user)
                await session.commit()
                await session.refresh(user)
                return True
        return False

    @staticmethod
    def hash_reset_token(raw_token: str) -> str:
        return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()

    @classmethod
    async def create_password_reset_token(
        cls,
        session: AsyncSession,
        *,
        user_id: int,
        ttl_hours: int = 24,
    ) -> tuple[PasswordResetToken, str]:
        user = await session.get(User, user_id)
        if user is None:
            raise AuthError(f"User #{user_id} not found.")
        raw_token = secrets.token_urlsafe(32)
        now = utcnow()
        token_row = PasswordResetToken(
            user_id=user.id,
            token_hash=cls.hash_reset_token(raw_token),
            expires_at=now + timedelta(hours=ttl_hours),
            created_at=now,
        )
        session.add(token_row)
        await session.commit()
        await session.refresh(token_row)
        return token_row, raw_token

    @classmethod
    async def validate_password_reset_token(
        cls,
        session: AsyncSession,
        raw_token: str,
    ) -> tuple[PasswordResetToken, User] | None:
        cleaned = (raw_token or "").strip()
        if not cleaned:
            return None
        token_hash = cls.hash_reset_token(cleaned)
        row = (
            await session.execute(
                select(PasswordResetToken, User)
                .join(User, PasswordResetToken.user_id == User.id)
                .where(PasswordResetToken.token_hash == token_hash)
            )
        ).first()
        if row is None:
            return None
        token_row, user = row[0], row[1]
        if token_row.used_at is not None:
            return None
        expires_at = token_row.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= utcnow():
            return None
        if not user.is_active:
            return None
        return token_row, user

    @classmethod
    async def consume_password_reset_token(
        cls,
        session: AsyncSession,
        *,
        raw_token: str,
        new_password: str,
    ) -> User:
        validated = await cls.validate_password_reset_token(session, raw_token)
        if validated is None:
            raise InvalidCredentialsError("Invalid, expired, or already used password reset token.")
        token_row, user = validated
        cls.validate_password(new_password)
        user.password_hash = cls.hash_secret(new_password)
        token_row.used_at = utcnow()
        session.add(user)
        session.add(token_row)
        await session.commit()
        await session.refresh(user)
        return user

    @classmethod
    async def resolve_current_user(
        cls,
        session: AsyncSession,
        request: Request | None = None,
    ) -> CurrentUserContext:
        settings = get_settings()
        if settings.auth_mode == "disabled":
            stmt = (
                select(User, Role)
                .join(Role, User.role_id == Role.id)
                .where(User.username == "system")
            )
            row = (await session.execute(stmt)).first()
            if row is not None and row[0].is_active:
                return CurrentUserContext(user=row[0], role=row[1], auth_method="disabled")
            return await cls.bootstrap_defaults(session)

        kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
        kiosk_qp = (request.query_params.get("kiosk", "") if request else "").strip().lower()
        force_kiosk_timeout = bool(
            kiosk_cfg.kiosk_force_touch_mode or kiosk_qp in ("1", "true", "yes", "on")
        )

        # 1. Primary cryptographically signed session cookie (with sliding inactivity timeout)
        raw_session = request.cookies.get(SESSION_COOKIE_NAME) if request else None
        if raw_session:
            verified = cls.verify_session_token(
                raw_session,
                idle_timeout_seconds=kiosk_cfg.kiosk_auto_logout_seconds,
                force_kiosk_timeout=force_kiosk_timeout,
            )
            if verified is not None:
                stmt = (
                    select(User, Role)
                    .join(Role, User.role_id == Role.id)
                    .where(User.username == verified["username"], User.is_active.is_(True))
                )
                row = (await session.execute(stmt)).first()
                if row is not None:
                    if request is not None:
                        request.state.beaker_refreshed_session_token = cls.create_session_token(
                            row[0].username,
                            auth_method=verified["auth_method"],
                            kiosk_session=verified["kiosk_session"],
                        )
                    return CurrentUserContext(
                        user=row[0],
                        role=row[1],
                        auth_method=verified["auth_method"],
                        kiosk_session=verified["kiosk_session"],
                        idle_timeout_seconds=(
                            kiosk_cfg.kiosk_auto_logout_seconds
                            if verified["kiosk_session"]
                            else None
                        ),
                        guest_allowed=kiosk_cfg.auth_allow_guest,
                    )
            if request is not None:
                request.state.beaker_clear_session_cookie = True

        # 2. Test-suite compatibility cookie (only accepted on 'testserver' when no signed session exists)
        if (
            request is not None
            and not raw_session
            and (request.url.hostname or "") == "testserver"
            and request.headers.get("X-Enforce-Signed-Session") != "1"
        ):
            legacy_username = request.cookies.get(LEGACY_USER_COOKIE_NAME)
            if legacy_username:
                stmt = (
                    select(User, Role)
                    .join(Role, User.role_id == Role.id)
                    .where(User.username == legacy_username, User.is_active.is_(True))
                )
                row = (await session.execute(stmt)).first()
                if row is not None:
                    return CurrentUserContext(
                        user=row[0],
                        role=row[1],
                        auth_method="test_cookie",
                        guest_allowed=kiosk_cfg.auth_allow_guest,
                    )

        guest_stmt = select(Role).where(Role.name == "guest")
        guest_role = (await session.execute(guest_stmt)).scalar_one_or_none()
        if guest_role is None:
            roles_map = await cls.ensure_default_roles(session)
            await session.commit()
            guest_role = roles_map["guest"]
        guest_user = User(
            id=0,
            username="guest",
            display_name="Guest Kiosk",
            role_id=guest_role.id or 0,
            is_active=True,
        )
        return CurrentUserContext(
            user=guest_user,
            role=guest_role,
            auth_method="guest",
            guest_allowed=kiosk_cfg.auth_allow_guest,
        )


async def enforce_plugin_write_access(
    session: AsyncSession,
    current_user: CurrentUserContext,
    plugin_type: str | None,
) -> str:
    """
    Verify both:
    1) Domain plugin is enabled in SystemSetting (Plugin Manager).
    2) Current user's Role.allowed_plugin_types permits writing to this domain.
    """
    norm = normalize_plugin_domain(plugin_type)
    if not await SettingsService.is_plugin_enabled(session, norm):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Domain plugin '{norm}' is disabled",
        )
    if not current_user.can_access_plugin(norm):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing required permission: plugin:{norm}",
        )
    return norm


async def get_current_user(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> CurrentUserContext:
    ctx = await AuthService.resolve_current_user(session=session, request=request)
    if not ctx.is_authenticated and not ctx.guest_allowed:
        path = request.url.path or "/"
        if path not in _GUEST_GUARD_EXEMPT_EXACT and not path.startswith(_GUEST_GUARD_EXEMPT_PREFIXES):
            next_target = f"{path}?{request.url.query}" if request.url.query else path
            login_url = f"/login?next={quote(next_target, safe='/')}"
            accept = (request.headers.get("accept") or "").lower()
            if path.startswith("/api/") or "application/json" in accept:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required",
                )
            if request.headers.get("HX-Request") == "true":
                raise AuthRedirectException(
                    login_url,
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    hx_redirect=True,
                )
            raise AuthRedirectException(login_url, status_code=status.HTTP_303_SEE_OTHER)
    return ctx


def require_permission(permission: str):
    async def _guard(current_user: CurrentUserContext = Depends(get_current_user)) -> CurrentUserContext:
        if not current_user.has_permission(permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission: {permission}",
            )
        return current_user

    return _guard


def require_any_permission(*permissions: str):
    async def _guard(current_user: CurrentUserContext = Depends(get_current_user)) -> CurrentUserContext:
        if not current_user.has_any_permission(*permissions):
            joined = ", ".join(permissions)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission (one of: {joined})",
            )
        return current_user

    return _guard
