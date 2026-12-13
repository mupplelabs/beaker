from __future__ import annotations

from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import Role, User

_password_hasher = PasswordHasher()

DEFAULT_ROLES: dict[str, dict[str, object]] = {
    "guest": {
        "description": "Unauthenticated kiosk base role (read & locate only)",
        "permissions": ["item:read", "hardware:trigger"],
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
            "item:lend",
            "project:use",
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
            "item:lend",
            "project:use",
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


@dataclass
class CurrentUserContext:
    user: User
    role: Role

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
        norm = (plugin_type or "").strip().lower()
        return norm in {str(p).strip().lower() for p in allowed}


class AuthService:
    """Authentication, Argon2id hashing, and role/user bootstrap service."""

    @staticmethod
    def hash_secret(plain_secret: str) -> str:
        return _password_hasher.hash(plain_secret)

    @staticmethod
    def verify_secret(secret_hash: str | None, plain_secret: str) -> bool:
        if not secret_hash:
            return False
        try:
            return _password_hasher.verify(secret_hash, plain_secret)
        except VerifyMismatchError:
            return False

    @classmethod
    async def bootstrap_defaults(cls, session: AsyncSession) -> CurrentUserContext:
        """Ensure default roles and the system admin user exist."""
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
            else:
                existing_role = roles_by_name[name]
                merged_perms = list(dict.fromkeys([*(existing_role.permissions or []), *expected_perms]))
                if merged_perms != (existing_role.permissions or []):
                    existing_role.permissions = merged_perms
                    changed = True

        if changed:
            await session.flush()

        admin_role = roles_by_name["admin"]
        assert admin_role.id is not None

        stmt = select(User).where(User.username == "system")
        system_user = (await session.execute(stmt)).scalar_one_or_none()
        if system_user is None:
            settings = get_settings()
            system_user = User(
                username="system",
                display_name="Workshop Admin",
                role_id=admin_role.id,
                password_hash=cls.hash_secret(settings.admin_initial_password),
                is_active=True,
            )
            session.add(system_user)
            changed = True

        if changed:
            await session.commit()
            await session.refresh(system_user)
            await session.refresh(admin_role)

        return CurrentUserContext(user=system_user, role=admin_role)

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
            if row is not None:
                return CurrentUserContext(user=row[0], role=row[1])
            return await cls.bootstrap_defaults(session)

        # Auth-ready lookup for Phase 2+ session cookie while keeping Phase 1 clean
        username = request.cookies.get("beaker_user") if request else None
        if username:
            stmt = (
                select(User, Role)
                .join(Role, User.role_id == Role.id)
                .where(User.username == username, User.is_active.is_(True))
            )
            row = (await session.execute(stmt)).first()
            if row is not None:
                return CurrentUserContext(user=row[0], role=row[1])

        guest_stmt = select(Role).where(Role.name == "guest")
        guest_role = (await session.execute(guest_stmt)).scalar_one_or_none()
        if guest_role is None:
            await cls.bootstrap_defaults(session)
            guest_role = (await session.execute(guest_stmt)).scalar_one()
        guest_user = User(
            id=0,
            username="guest",
            display_name="Guest Kiosk",
            role_id=guest_role.id or 0,
            is_active=True,
        )
        return CurrentUserContext(user=guest_user, role=guest_role)


async def get_current_user(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> CurrentUserContext:
    return await AuthService.resolve_current_user(session=session, request=request)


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
