from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import SystemSetting, utcnow
from app.services.footprint_service import get_footprint_service

SECRET_MASK = "••••••••"

IMMUTABLE_ENV_KEYS = frozenset(
    {
        "AUTH_MODE",
        "DATABASE_URL",
        "DATA_DIR",
        "SECRET_KEY",
        "ADMIN_INITIAL_USER",
        "ADMIN_INITIAL_PASSWORD",
        "auth_mode",
        "database_url",
        "data_dir",
        "secret_key",
        "auth.mode",
        "database.url",
        "data.dir",
        "secret.key",
    }
)

SECRET_SETTING_KEYS = frozenset({"llm.api_key", "partlens.api_key"})

ALLOWED_RUNTIME_KEYS = frozenset(
    {
        "llm.provider",
        "llm.base_url",
        "llm.model",
        "llm.api_key",
        "label.default_format",
        "kiosk.default_theme",
        "kiosk.default_locale",
        "kiosk.auto_logout_seconds",
    }
)


class ImmutableSettingError(ValueError):
    """Raised when attempting to override an infrastructure .env-only key at runtime."""


@dataclass
class EffectiveLLMConfig:
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    base_url: str
    model: str
    api_key: str
    has_secret_key: bool
    masked_api_key: str
    timeout_seconds: float


@dataclass
class EffectiveKioskConfig:
    label_default_format: Literal["62x29mm", "a4"]
    kiosk_default_theme: Literal["dark", "light"]
    kiosk_default_locale: Literal["en", "de"]
    kiosk_auto_logout_seconds: int


def _sanitize_database_url(url: str | None) -> str:
    if not url:
        return ""
    # Mask credentials in postgresql://user:password@host/db URLs
    return re.sub(r"(://[^:/@]+:)([^@]+)(@)", rf"\1{SECRET_MASK}\3", url)


class SettingsService:
    """Dynamic runtime configuration stored in SystemSetting overriding .env defaults."""

    @staticmethod
    def validate_mutable_key(key: str) -> str:
        clean = (key or "").strip()
        if not clean:
            raise ValueError("Setting key must not be empty.")
        upper = clean.upper()
        if (
            clean in IMMUTABLE_ENV_KEYS
            or upper in IMMUTABLE_ENV_KEYS
            or upper.startswith("ADMIN_INITIAL_")
            or clean.lower().startswith("admin_initial_")
        ):
            raise ImmutableSettingError(
                f"Setting '{clean}' is controlled exclusively by .env and cannot be modified at runtime."
            )
        if clean not in ALLOWED_RUNTIME_KEYS:
            raise ValueError(f"Unsupported runtime setting key: '{clean}'.")
        return clean

    @staticmethod
    async def get_all_db_rows(session: AsyncSession) -> dict[str, SystemSetting]:
        rows = (await session.execute(select(SystemSetting))).scalars().all()
        return {row.key: row for row in rows}

    @classmethod
    async def set_setting(
        cls,
        session: AsyncSession,
        *,
        key: str,
        value: Any,
        user_id: int | None,
        is_secret: bool | None = None,
    ) -> SystemSetting | None:
        clean_key = cls.validate_mutable_key(key)
        secret_flag = bool(is_secret) if is_secret is not None else (clean_key in SECRET_SETTING_KEYS)

        existing = await session.get(SystemSetting, clean_key)

        # When is_secret=True and the masked placeholder is submitted, keep existing value untouched
        if secret_flag and isinstance(value, str) and value.strip() == SECRET_MASK:
            return existing

        if existing is None:
            row = SystemSetting(
                key=clean_key,
                value_json=value,
                is_secret=secret_flag,
                updated_by_user_id=user_id if (user_id and user_id > 0) else None,
                updated_at=utcnow(),
            )
            session.add(row)
            return row

        existing.value_json = value
        existing.is_secret = secret_flag
        existing.updated_by_user_id = user_id if (user_id and user_id > 0) else None
        existing.updated_at = utcnow()
        return existing

    @classmethod
    async def update_many(
        cls,
        session: AsyncSession,
        updates: dict[str, Any],
        user_id: int | None,
    ) -> None:
        for k, v in updates.items():
            await cls.set_setting(session, key=k, value=v, user_id=user_id)
        await session.commit()

    @classmethod
    async def get_effective_llm_config(cls, session: AsyncSession) -> EffectiveLLMConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)

        raw_provider = str(
            rows["llm.provider"].value_json if "llm.provider" in rows else env.llm_provider
        ).strip()
        provider: Literal["openai_compatible", "gemini", "anthropic"] = (
            raw_provider  # type: ignore[assignment]
            if raw_provider in ("openai_compatible", "gemini", "anthropic")
            else "openai_compatible"
        )

        base_url = str(
            rows["llm.base_url"].value_json if "llm.base_url" in rows else env.llm_base_url
        ).strip()
        model = str(
            rows["llm.model"].value_json if "llm.model" in rows else env.llm_model
        ).strip()

        if "llm.api_key" in rows and rows["llm.api_key"].value_json is not None:
            api_key = str(rows["llm.api_key"].value_json)
        else:
            api_key = env.llm_api_key

        has_real_secret = bool(api_key and api_key.strip() and api_key.strip() != "not-needed")
        return EffectiveLLMConfig(
            provider=provider,
            base_url=base_url or "http://localhost:1234/v1",
            model=model or "qwen2.5-14b-instruct",
            api_key=api_key,
            has_secret_key=has_real_secret,
            masked_api_key=SECRET_MASK if has_real_secret else "",
            timeout_seconds=env.llm_timeout_seconds,
        )

    @classmethod
    async def get_effective_kiosk_config(cls, session: AsyncSession) -> EffectiveKioskConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)

        fmt_raw = str(
            rows["label.default_format"].value_json
            if "label.default_format" in rows
            else "62x29mm"
        ).lower()
        label_fmt: Literal["62x29mm", "a4"] = "a4" if fmt_raw == "a4" else "62x29mm"

        theme_raw = str(
            rows["kiosk.default_theme"].value_json
            if "kiosk.default_theme" in rows
            else "dark"
        ).lower()
        theme: Literal["dark", "light"] = "light" if theme_raw == "light" else "dark"

        loc_raw = str(
            rows["kiosk.default_locale"].value_json
            if "kiosk.default_locale" in rows
            else env.default_locale
        ).lower()
        locale: Literal["en", "de"] = "de" if loc_raw == "de" else "en"

        try:
            logout_sec = int(
                rows["kiosk.auto_logout_seconds"].value_json
                if "kiosk.auto_logout_seconds" in rows
                else env.kiosk_auto_logout_seconds
            )
        except (TypeError, ValueError):
            logout_sec = env.kiosk_auto_logout_seconds

        return EffectiveKioskConfig(
            label_default_format=label_fmt,
            kiosk_default_theme=theme,
            kiosk_default_locale=locale,
            kiosk_auto_logout_seconds=max(10, logout_sec),
        )

    @classmethod
    async def get_public_admin_snapshot(cls, session: AsyncSession) -> dict[str, Any]:
        llm = await cls.get_effective_llm_config(session)
        kiosk = await cls.get_effective_kiosk_config(session)
        return {
            "runtime": {
                "llm.provider": llm.provider,
                "llm.base_url": llm.base_url,
                "llm.model": llm.model,
                "llm.api_key": llm.masked_api_key,
                "llm.has_api_key": llm.has_secret_key,
                "label.default_format": kiosk.label_default_format,
                "kiosk.default_theme": kiosk.kiosk_default_theme,
                "kiosk.default_locale": kiosk.kiosk_default_locale,
                "kiosk.auto_logout_seconds": kiosk.kiosk_auto_logout_seconds,
            },
            "readonly_env": cls.get_readonly_env_info(),
        }

    @staticmethod
    def get_readonly_env_info() -> dict[str, Any]:
        env = get_settings()
        fp_service = get_footprint_service()
        is_default_secret = env.secret_key in ("", "beaker-dev-secret-change-me", "changeme")
        return {
            "AUTH_MODE": env.auth_mode,
            "DATABASE_URL": _sanitize_database_url(env.database_url),
            "DATA_DIR": str(env.data_dir),
            "SECRET_KEY": f"{SECRET_MASK} (default)" if is_default_secret else SECRET_MASK,
            "PARTLENS_ENABLED": env.partlens_enabled,
            "footprints_indexed": fp_service.total_count,
            "footprints_with_graphics": fp_service.image_count,
        }
