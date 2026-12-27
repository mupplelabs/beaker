from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Column, JSON
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True, max_length=64)
    display_name: str = Field(max_length=120)
    email: str | None = Field(default=None, max_length=255)
    locale: str | None = Field(default=None, max_length=8)
    bio: str | None = Field(default=None, max_length=500)
    avatar_type: str = Field(default="initials", max_length=24)
    avatar_value: str | None = Field(default=None, max_length=255)
    avatar_color: str | None = Field(default=None, max_length=16)
    theme_preference: str | None = Field(default=None, max_length=64)
    password_hash: str | None = Field(default=None, max_length=255)
    kiosk_pin_hash: str | None = Field(default=None, max_length=255)
    rfid_uid: str | None = Field(default=None, unique=True, max_length=128)
    oidc_subject: str | None = Field(default=None, unique=True, index=True, max_length=255)
    totp_secret: str | None = Field(default=None, max_length=64)
    mfa_enabled: bool = Field(default=False)
    mfa_recovery_codes_json: list[str] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    role_id: int = Field(foreign_key="roles.id", index=True)
    is_active: bool = Field(default=True)
    dashboard_layout: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    created_at: datetime = Field(default_factory=_utcnow)


class PasswordResetToken(SQLModel, table=True):
    __tablename__ = "password_reset_tokens"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    token_hash: str = Field(index=True, max_length=128)
    expires_at: datetime
    used_at: datetime | None = Field(default=None)
    created_at: datetime = Field(default_factory=_utcnow)
