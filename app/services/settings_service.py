from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import SystemSetting, utcnow
from app.services.footprint_service import get_footprint_service
from app.services.plugin_service import get_plugin_loader_service
from app.services.theme_service import get_theme_loader_service

SECRET_MASK = "••••••••"

LLMProviderName = Literal["openai_compatible", "gemini", "anthropic"]
LLM_PROVIDERS: tuple[LLMProviderName, ...] = ("openai_compatible", "gemini", "anthropic")

DEFAULT_PROVIDER_MODELS: dict[LLMProviderName, str] = {
    "openai_compatible": "qwen2.5-14b-instruct",
    "gemini": "gemini-2.5-flash",
    "anthropic": "claude-3-5-sonnet-latest",
}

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

SECRET_SETTING_KEYS = frozenset(
    {
        "llm.api_key",
        "llm.openai_compatible.api_key",
        "llm.gemini.api_key",
        "llm.anthropic.api_key",
        "partlens.api_key",
        "distributors.digikey_client_id",
        "distributors.digikey_client_secret",
        "distributors.mouser_api_key",
        "distributors.tme_api_token",
        "distributors.tme_api_secret",
        "oidc.client_secret",
        "OIDC_CLIENT_SECRET",
        "kicad.api_token",
        "KICAD_HTTPLIB_TOKEN",
    }
)

ALLOWED_RUNTIME_KEYS = frozenset(
    {
        "llm.provider",
        "llm.base_url",
        "llm.model",
        "llm.api_key",
        "llm.openai_compatible.base_url",
        "llm.openai_compatible.model",
        "llm.openai_compatible.api_key",
        "llm.gemini.model",
        "llm.gemini.api_key",
        "llm.anthropic.model",
        "llm.anthropic.api_key",
        "capture.auto_llm_on_empty_prescan",
        "label.default_format",
        "kiosk.default_theme",
        "kiosk.default_locale",
        "kiosk.auto_logout_seconds",
        "kiosk.force_touch_mode",
        "kiosk.rfid_enabled",
        "auth.allow_guest",
        "appearance.error_banner_style",
        "hardware.transport",
        "hardware.default_host",
        "hardware.mqtt_host",
        "hardware.mqtt_port",
        "hardware.mqtt_topic",
        "hardware.default_color",
        "hardware.auto_off_seconds",
        "partlens.enabled",
        "partlens.api_url",
        "partlens.api_key",
        "plugins.states",
        "plugins.disabled",
        "dashboard.default_layout",
        "wiki_sync_interval_seconds",
        "wiki.sync_interval_seconds",
        "distributors.digikey_client_id",
        "distributors.digikey_client_secret",
        "distributors.mouser_api_key",
        "distributors.tme_api_token",
        "distributors.tme_api_secret",
        "distributors.shop_country",
        "distributors.shop_currency",
        "distributors.preferred_shops",
        "distributors.auto_cache_datasheets",
        "distributors.datasheet_language_policy",
        "distributors.price_search_backend",
        "distributors.searxng_url",
        "DISTRIBUTOR_STATES_JSON",
        "CUSTOM_SHOP_LINKS_JSON",
        "oidc.issuer_url",
        "oidc.client_id",
        "oidc.client_secret",
        "oidc.scopes",
        "oidc.role_claim",
        "oidc.role_map_json",
        "oidc.redirect_uri",
        "oidc.default_role",
        "OIDC_ISSUER_URL",
        "OIDC_CLIENT_ID",
        "OIDC_CLIENT_SECRET",
        "OIDC_SCOPES",
        "OIDC_ROLE_CLAIM",
        "OIDC_ROLE_MAP_JSON",
        "OIDC_REDIRECT_URI",
        "kicad.enabled",
        "kicad.api_token",
        "kicad.library_name",
        "KICAD_HTTPLIB_TOKEN",
    }
)


class ImmutableSettingError(ValueError):
    """Raised when attempting to override an infrastructure .env-only key at runtime."""


@dataclass
class ProviderLLMProfile:
    provider: LLMProviderName
    base_url: str
    model: str
    has_saved_model: bool
    api_key: str
    has_secret_key: bool
    masked_api_key: str


@dataclass
class EffectiveLLMConfig:
    provider: LLMProviderName
    base_url: str
    model: str
    api_key: str
    has_secret_key: bool
    masked_api_key: str
    timeout_seconds: float
    auto_llm_on_empty_prescan: bool = True


@dataclass
class EffectiveKioskConfig:
    label_default_format: Literal["62x29mm", "a4"]
    kiosk_default_theme: str
    kiosk_default_locale: Literal["en", "de"]
    kiosk_auto_logout_seconds: int
    kiosk_force_touch_mode: bool = False
    kiosk_rfid_enabled: bool = False
    auth_allow_guest: bool = True
    error_banner_style: Literal["standard", "guru"] = "guru"
    wiki_sync_interval_seconds: int = 60


@dataclass
class EffectivePartLensConfig:
    enabled: bool
    api_url: str
    api_key: str
    has_secret_key: bool
    masked_api_key: str


@dataclass
class EffectiveOIDCConfig:
    issuer_url: str
    client_id: str
    client_secret: str
    has_client_secret: bool
    masked_client_secret: str
    scopes: str
    role_claim: str
    role_map_json: str
    role_map: dict[str, str]
    redirect_uri: str
    default_role: str = "member"

    @property
    def is_configured(self) -> bool:
        return bool(self.issuer_url.strip() and self.client_id.strip())


@dataclass
class EffectiveKiCadConfig:
    enabled: bool
    library_name: str
    api_token: str
    has_api_token: bool
    masked_api_token: str


def _sanitize_database_url(url: str | None) -> str:
    if not url:
        return ""
    return re.sub(r"(://[^:/@]+:)([^@]+)(@)", rf"\1{SECRET_MASK}\3", url)


def _is_legacy_model_compatible(provider: LLMProviderName, model_id: str) -> bool:
    low = (model_id or "").strip().lower()
    if not low:
        return False
    if provider == "gemini":
        return low.startswith("gemini") or low.startswith("gemma") or "gemini" in low
    if provider == "anthropic":
        return low.startswith("claude") or "claude" in low
    return True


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
            if re.fullmatch(r"plugin\.[a-z0-9_-]+\.enabled", clean):
                return clean
            if re.fullmatch(r"distributor\.[a-z0-9_-]+\.enabled", clean):
                return clean
            if re.fullmatch(r"distributors\.[a-z0-9_-]+", clean):
                return clean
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
        wiki_interval_touched = False
        for k, v in updates.items():
            eff_key = "wiki_sync_interval_seconds" if k == "wiki.sync_interval_seconds" else k
            eff_val = v
            if eff_key == "wiki_sync_interval_seconds":
                try:
                    eff_val = max(0, min(86400, int(v)))
                except (TypeError, ValueError) as exc:
                    raise ValueError("wiki_sync_interval_seconds must be an integer >= 0.") from exc
                wiki_interval_touched = True
            await cls.set_setting(session, key=eff_key, value=eff_val, user_id=user_id)
        await session.commit()
        if wiki_interval_touched:
            from app.services.wiki_service import WikiIndexService

            WikiIndexService.notify_watcher_config_changed()

    @classmethod
    def _resolve_active_provider(cls, rows: dict[str, SystemSetting]) -> LLMProviderName:
        env = get_settings()
        raw_provider = str(
            rows["llm.provider"].value_json if "llm.provider" in rows else env.llm_provider
        ).strip()
        if raw_provider in LLM_PROVIDERS:
            return raw_provider  # type: ignore[return-value]
        return "openai_compatible"

    @classmethod
    def _build_profile_from_rows(
        cls,
        rows: dict[str, SystemSetting],
        provider: LLMProviderName,
    ) -> ProviderLLMProfile:
        env = get_settings()
        active_prov = cls._resolve_active_provider(rows)

        # Base URL (relevant for openai_compatible, preserved cleanly across switches)
        if "llm.openai_compatible.base_url" in rows and rows["llm.openai_compatible.base_url"].value_json:
            base_url = str(rows["llm.openai_compatible.base_url"].value_json).strip()
        elif "llm.base_url" in rows and rows["llm.base_url"].value_json:
            base_url = str(rows["llm.base_url"].value_json).strip()
        else:
            base_url = env.llm_base_url.strip()
        base_url = base_url or "http://localhost:1234/v1"

        # Per-provider saved model with clean migration fallback
        prov_model_key = f"llm.{provider}.model"
        has_saved_model = False
        model = ""
        if prov_model_key in rows and str(rows[prov_model_key].value_json or "").strip():
            model = str(rows[prov_model_key].value_json).strip()
            has_saved_model = True
        elif active_prov == provider and "llm.model" in rows and str(rows["llm.model"].value_json or "").strip():
            legacy_model = str(rows["llm.model"].value_json).strip()
            if _is_legacy_model_compatible(provider, legacy_model):
                model = legacy_model
                has_saved_model = True

        if not model:
            if provider == "openai_compatible":
                model = (env.llm_model or DEFAULT_PROVIDER_MODELS["openai_compatible"]).strip()
            else:
                model = DEFAULT_PROVIDER_MODELS[provider]

        # Per-provider API key (with seamless fallback to legacy llm.api_key if active_prov matches)
        prov_secret_key = f"llm.{provider}.api_key"
        if prov_secret_key in rows and rows[prov_secret_key].value_json is not None:
            api_key = str(rows[prov_secret_key].value_json)
        elif active_prov == provider and "llm.api_key" in rows and rows["llm.api_key"].value_json is not None:
            api_key = str(rows["llm.api_key"].value_json)
        elif env.llm_provider == provider:
            api_key = env.llm_api_key
        else:
            api_key = ""

        has_real_secret = bool(api_key and api_key.strip() and api_key.strip() != "not-needed")
        return ProviderLLMProfile(
            provider=provider,
            base_url=base_url,
            model=model,
            has_saved_model=has_saved_model,
            api_key=api_key,
            has_secret_key=has_real_secret,
            masked_api_key=SECRET_MASK if has_real_secret else "",
        )

    @classmethod
    async def get_provider_profile(
        cls,
        session: AsyncSession,
        provider: LLMProviderName,
    ) -> ProviderLLMProfile:
        rows = await cls.get_all_db_rows(session)
        prov: LLMProviderName = provider if provider in LLM_PROVIDERS else "openai_compatible"
        return cls._build_profile_from_rows(rows, prov)

    @classmethod
    async def get_all_llm_profiles_public(cls, session: AsyncSession) -> dict[str, dict[str, Any]]:
        rows = await cls.get_all_db_rows(session)
        out: dict[str, dict[str, Any]] = {}
        for prov in LLM_PROVIDERS:
            prof = cls._build_profile_from_rows(rows, prov)
            out[prov] = {
                "provider": prof.provider,
                "base_url": prof.base_url,
                "model": prof.model,
                "has_saved_model": prof.has_saved_model,
                "has_secret_key": prof.has_secret_key,
                "masked_api_key": prof.masked_api_key,
            }
        return out

    @classmethod
    async def save_llm_provider_settings(
        cls,
        session: AsyncSession,
        *,
        provider: str,
        base_url: str,
        model: str,
        api_key: str | None = None,
        clear_api_key: bool = False,
        auto_llm_on_empty_prescan: bool | None = None,
        user_id: int | None = None,
    ) -> EffectiveLLMConfig:
        prov: LLMProviderName = (
            provider  # type: ignore[assignment]
            if provider in LLM_PROVIDERS
            else "openai_compatible"
        )
        rows = await cls.get_all_db_rows(session)
        existing_prof = cls._build_profile_from_rows(rows, prov)

        clean_model = (model or "").strip() or existing_prof.model or DEFAULT_PROVIDER_MODELS[prov]
        clean_base_url = (base_url or "").strip() or existing_prof.base_url or "http://localhost:1234/v1"

        updates: dict[str, Any] = {
            "llm.provider": prov,
            f"llm.{prov}.model": clean_model,
            "llm.model": clean_model,
        }
        if prov == "openai_compatible":
            updates["llm.openai_compatible.base_url"] = clean_base_url
            updates["llm.base_url"] = clean_base_url

        if clear_api_key:
            updates[f"llm.{prov}.api_key"] = ""
            updates["llm.api_key"] = ""
        elif api_key is not None and api_key.strip() != "":
            submitted = api_key.strip()
            if submitted == SECRET_MASK:
                # Preserve existing secret for this provider and sync active llm.api_key
                if existing_prof.has_secret_key:
                    updates[f"llm.{prov}.api_key"] = existing_prof.api_key
                    updates["llm.api_key"] = existing_prof.api_key
            else:
                updates[f"llm.{prov}.api_key"] = submitted
                updates["llm.api_key"] = submitted
        else:
            # Keep provider's stored secret if any, and sync active llm.api_key
            if existing_prof.has_secret_key:
                updates[f"llm.{prov}.api_key"] = existing_prof.api_key
                updates["llm.api_key"] = existing_prof.api_key
            else:
                updates["llm.api_key"] = "not-needed" if prov == "openai_compatible" else ""

        if auto_llm_on_empty_prescan is not None:
            updates["capture.auto_llm_on_empty_prescan"] = bool(auto_llm_on_empty_prescan)

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_llm_config(session)

    @classmethod
    async def get_effective_llm_config(cls, session: AsyncSession) -> EffectiveLLMConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)
        provider = cls._resolve_active_provider(rows)
        prof = cls._build_profile_from_rows(rows, provider)
        auto_raw = (
            rows["capture.auto_llm_on_empty_prescan"].value_json
            if "capture.auto_llm_on_empty_prescan" in rows
            else True
        )
        auto_llm = (
            auto_raw
            if isinstance(auto_raw, bool)
            else str(auto_raw).strip().lower() not in ("false", "0", "no", "off")
        )
        return EffectiveLLMConfig(
            provider=provider,
            base_url=prof.base_url,
            model=prof.model,
            api_key=prof.api_key,
            has_secret_key=prof.has_secret_key,
            masked_api_key=prof.masked_api_key,
            timeout_seconds=env.llm_timeout_seconds,
            auto_llm_on_empty_prescan=bool(auto_llm),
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
            else "system"
        ).strip().lower()
        theme = get_theme_loader_service().normalize_theme_choice(theme_raw, fallback="system")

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

        force_raw = (
            rows["kiosk.force_touch_mode"].value_json
            if "kiosk.force_touch_mode" in rows
            else False
        )
        force_touch = (
            force_raw
            if isinstance(force_raw, bool)
            else str(force_raw).strip().lower() in ("true", "1", "yes", "on")
        )

        rfid_raw = (
            rows["kiosk.rfid_enabled"].value_json
            if "kiosk.rfid_enabled" in rows
            else env.kiosk_rfid_enabled
        )
        kiosk_rfid_enabled = (
            rfid_raw
            if isinstance(rfid_raw, bool)
            else str(rfid_raw).strip().lower() in ("true", "1", "yes", "on")
        )

        allow_guest_raw = (
            rows["auth.allow_guest"].value_json
            if "auth.allow_guest" in rows
            else True
        )
        auth_allow_guest = (
            allow_guest_raw
            if isinstance(allow_guest_raw, bool)
            else str(allow_guest_raw).strip().lower() not in ("false", "0", "no", "off")
        )

        err_style_raw = str(
            rows["appearance.error_banner_style"].value_json
            if "appearance.error_banner_style" in rows
            else "guru"
        ).strip().lower()
        error_banner_style: Literal["standard", "guru"] = (
            "standard"
            if err_style_raw in ("standard", "false", "0", "off", "no")
            else "guru"
        )

        wiki_sync_raw = (
            rows["wiki_sync_interval_seconds"].value_json
            if "wiki_sync_interval_seconds" in rows
            else (
                rows["wiki.sync_interval_seconds"].value_json
                if "wiki.sync_interval_seconds" in rows
                else 60
            )
        )
        try:
            wiki_sync_sec = max(0, min(86400, int(wiki_sync_raw)))
        except (TypeError, ValueError):
            wiki_sync_sec = 60

        return EffectiveKioskConfig(
            label_default_format=label_fmt,
            kiosk_default_theme=theme,
            kiosk_default_locale=locale,
            kiosk_auto_logout_seconds=max(10, logout_sec),
            kiosk_force_touch_mode=bool(force_touch),
            kiosk_rfid_enabled=bool(kiosk_rfid_enabled),
            auth_allow_guest=bool(auth_allow_guest),
            error_banner_style=error_banner_style,
            wiki_sync_interval_seconds=wiki_sync_sec,
        )

    @classmethod
    async def get_wiki_sync_interval_seconds(cls, session: AsyncSession) -> int:
        row = await session.get(SystemSetting, "wiki_sync_interval_seconds")
        if row is None:
            row = await session.get(SystemSetting, "wiki.sync_interval_seconds")
        if row is None:
            return 60
        try:
            return max(0, min(86400, int(row.value_json)))
        except (TypeError, ValueError):
            return 60

    @classmethod
    async def get_effective_partlens_config(cls, session: AsyncSession) -> EffectivePartLensConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)

        if "partlens.enabled" in rows:
            en_raw = rows["partlens.enabled"].value_json
            enabled = (
                en_raw
                if isinstance(en_raw, bool)
                else str(en_raw).strip().lower() in ("true", "1", "yes", "on")
            )
        else:
            enabled = bool(env.partlens_enabled)

        if "partlens.api_url" in rows and str(rows["partlens.api_url"].value_json or "").strip():
            api_url = str(rows["partlens.api_url"].value_json).strip()
        else:
            api_url = (env.partlens_api_url or "http://partlens:8000").strip()

        if "partlens.api_key" in rows and rows["partlens.api_key"].value_json is not None:
            api_key = str(rows["partlens.api_key"].value_json)
        else:
            api_key = env.partlens_api_key or ""

        has_secret = bool(api_key and api_key.strip())
        return EffectivePartLensConfig(
            enabled=bool(enabled),
            api_url=api_url or "http://partlens:8000",
            api_key=api_key,
            has_secret_key=has_secret,
            masked_api_key=SECRET_MASK if has_secret else "",
        )

    @classmethod
    async def save_partlens_settings(
        cls,
        session: AsyncSession,
        *,
        enabled: bool,
        api_url: str,
        api_key: str | None = None,
        clear_api_key: bool = False,
        user_id: int | None = None,
    ) -> EffectivePartLensConfig:
        existing = await cls.get_effective_partlens_config(session)
        clean_url = (api_url or "").strip() or existing.api_url or "http://partlens:8000"
        updates: dict[str, Any] = {
            "partlens.enabled": bool(enabled),
            "partlens.api_url": clean_url,
        }
        if clear_api_key:
            updates["partlens.api_key"] = ""
        elif api_key is not None and api_key.strip() != "":
            submitted = api_key.strip()
            if submitted == SECRET_MASK:
                if existing.has_secret_key:
                    updates["partlens.api_key"] = existing.api_key
            else:
                updates["partlens.api_key"] = submitted
        elif existing.has_secret_key:
            updates["partlens.api_key"] = existing.api_key

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_partlens_config(session)

    @staticmethod
    def _pick_setting_str(rows: dict[str, SystemSetting], keys: tuple[str, ...], fallback: str = "") -> str:
        for k in keys:
            if k in rows and rows[k].value_json is not None:
                val = rows[k].value_json
                if isinstance(val, dict):
                    return json.dumps(val, ensure_ascii=False)
                return str(val).strip()
        return (fallback or "").strip()

    @staticmethod
    def parse_oidc_role_map(raw: str | dict[str, Any] | None) -> dict[str, str]:
        if isinstance(raw, dict):
            return {
                str(k).strip(): str(v).strip().lower()
                for k, v in raw.items()
                if str(k).strip() and str(v).strip()
            }
        text = str(raw or "").strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid OIDC_ROLE_MAP_JSON: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("OIDC_ROLE_MAP_JSON must be a JSON object mapping group names to role names.")
        return {
            str(k).strip(): str(v).strip().lower()
            for k, v in parsed.items()
            if str(k).strip() and str(v).strip()
        }

    @classmethod
    async def get_effective_oidc_config(cls, session: AsyncSession) -> EffectiveOIDCConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)
        issuer_url = cls._pick_setting_str(rows, ("oidc.issuer_url", "OIDC_ISSUER_URL"), env.oidc_issuer_url)
        client_id = cls._pick_setting_str(rows, ("oidc.client_id", "OIDC_CLIENT_ID"), env.oidc_client_id)
        client_secret = cls._pick_setting_str(
            rows, ("oidc.client_secret", "OIDC_CLIENT_SECRET"), env.oidc_client_secret
        )
        scopes = (
            cls._pick_setting_str(rows, ("oidc.scopes", "OIDC_SCOPES"), env.oidc_scopes)
            or "openid profile email"
        )
        role_claim = cls._pick_setting_str(rows, ("oidc.role_claim", "OIDC_ROLE_CLAIM"), env.oidc_role_claim) or "groups"
        role_map_raw = cls._pick_setting_str(
            rows, ("oidc.role_map_json", "OIDC_ROLE_MAP_JSON"), env.oidc_role_map_json
        )
        redirect_uri = cls._pick_setting_str(
            rows, ("oidc.redirect_uri", "OIDC_REDIRECT_URI"), env.oidc_redirect_uri
        )
        default_role = cls._pick_setting_str(rows, ("oidc.default_role",), "member").lower() or "member"
        try:
            role_map = cls.parse_oidc_role_map(role_map_raw)
        except ValueError:
            role_map = {}
        has_secret = bool(client_secret)
        return EffectiveOIDCConfig(
            issuer_url=issuer_url.rstrip("/"),
            client_id=client_id,
            client_secret=client_secret,
            has_client_secret=has_secret,
            masked_client_secret=SECRET_MASK if has_secret else "",
            scopes=scopes,
            role_claim=role_claim,
            role_map_json=role_map_raw,
            role_map=role_map,
            redirect_uri=redirect_uri,
            default_role=default_role,
        )

    @classmethod
    async def save_oidc_settings(
        cls,
        session: AsyncSession,
        *,
        issuer_url: str,
        client_id: str,
        client_secret: str | None = None,
        clear_client_secret: bool = False,
        scopes: str = "openid profile email",
        role_claim: str = "groups",
        role_map_json: str = "",
        redirect_uri: str = "",
        default_role: str = "member",
        user_id: int | None = None,
    ) -> EffectiveOIDCConfig:
        existing = await cls.get_effective_oidc_config(session)
        clean_map_raw = (role_map_json or "").strip()
        if clean_map_raw:
            parsed_map = cls.parse_oidc_role_map(clean_map_raw)
            clean_map_raw = json.dumps(parsed_map, ensure_ascii=False)

        updates: dict[str, Any] = {
            "oidc.issuer_url": (issuer_url or "").strip().rstrip("/"),
            "oidc.client_id": (client_id or "").strip(),
            "oidc.scopes": (scopes or "").strip() or "openid profile email",
            "oidc.role_claim": (role_claim or "").strip() or "groups",
            "oidc.role_map_json": clean_map_raw,
            "oidc.redirect_uri": (redirect_uri or "").strip(),
            "oidc.default_role": (default_role or "").strip().lower() or "member",
        }
        if clear_client_secret:
            updates["oidc.client_secret"] = ""
        elif client_secret is not None and client_secret.strip() != "":
            submitted = client_secret.strip()
            if submitted == SECRET_MASK:
                if existing.has_client_secret:
                    updates["oidc.client_secret"] = existing.client_secret
            else:
                updates["oidc.client_secret"] = submitted
        elif existing.has_client_secret:
            updates["oidc.client_secret"] = existing.client_secret

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_oidc_config(session)

    @classmethod
    async def get_effective_kicad_config(cls, session: AsyncSession) -> EffectiveKiCadConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)
        if "kicad.enabled" in rows:
            en_raw = rows["kicad.enabled"].value_json
            enabled = (
                en_raw
                if isinstance(en_raw, bool)
                else str(en_raw).strip().lower() not in ("false", "0", "no", "off")
            )
        else:
            enabled = True
        library_name = (
            cls._pick_setting_str(rows, ("kicad.library_name",), "BEAKER Workshop Inventory")
            or "BEAKER Workshop Inventory"
        )
        api_token = cls._pick_setting_str(
            rows, ("kicad.api_token", "KICAD_HTTPLIB_TOKEN"), env.kicad_httplib_token
        )
        has_tok = bool(api_token)
        return EffectiveKiCadConfig(
            enabled=bool(enabled),
            library_name=library_name[:120],
            api_token=api_token,
            has_api_token=has_tok,
            masked_api_token=SECRET_MASK if has_tok else "",
        )

    @classmethod
    async def save_kicad_settings(
        cls,
        session: AsyncSession,
        *,
        enabled: bool = True,
        library_name: str = "BEAKER Workshop Inventory",
        api_token: str | None = None,
        clear_api_token: bool = False,
        generate_new_token: bool = False,
        user_id: int | None = None,
    ) -> EffectiveKiCadConfig:
        existing = await cls.get_effective_kicad_config(session)
        updates: dict[str, Any] = {
            "kicad.enabled": bool(enabled),
            "kicad.library_name": (library_name or "").strip()[:120] or "BEAKER Workshop Inventory",
        }
        if generate_new_token:
            updates["kicad.api_token"] = f"bkr_kicad_{secrets.token_urlsafe(24)}"
        elif clear_api_token:
            updates["kicad.api_token"] = ""
        elif api_token is not None and api_token.strip() != "":
            submitted = api_token.strip()
            if submitted == SECRET_MASK:
                if existing.has_api_token:
                    updates["kicad.api_token"] = existing.api_token
            else:
                updates["kicad.api_token"] = submitted
        elif existing.has_api_token:
            updates["kicad.api_token"] = existing.api_token

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_kicad_config(session)

    @classmethod
    async def get_plugin_states(cls, session: AsyncSession) -> dict[str, bool]:
        rows = await cls.get_all_db_rows(session)
        discovered = [p.name for p in get_plugin_loader_service().list_plugins()]
        states: dict[str, bool] = {name: True for name in discovered}

        if "plugins.disabled" in rows and isinstance(rows["plugins.disabled"].value_json, list):
            for dom in rows["plugins.disabled"].value_json:
                norm = str(dom or "").strip().lower()
                if norm:
                    states[norm] = False

        if "plugins.states" in rows and isinstance(rows["plugins.states"].value_json, dict):
            for dom, flag in rows["plugins.states"].value_json.items():
                norm = str(dom or "").strip().lower()
                if norm:
                    states[norm] = (
                        flag
                        if isinstance(flag, bool)
                        else str(flag).strip().lower() not in ("false", "0", "no", "off")
                    )

        for key, row in rows.items():
            if key.startswith("plugin.") and key.endswith(".enabled"):
                dom = key.removeprefix("plugin.").removesuffix(".enabled").strip().lower()
                if dom:
                    raw_val = row.value_json
                    states[dom] = (
                        raw_val
                        if isinstance(raw_val, bool)
                        else str(raw_val).strip().lower() not in ("false", "0", "no", "off")
                    )

        return states

    @classmethod
    async def is_plugin_enabled(cls, session: AsyncSession, domain: str) -> bool:
        norm = (domain or "").strip().lower()
        if not norm:
            return True
        states = await cls.get_plugin_states(session)
        return states.get(norm, True)

    @classmethod
    async def set_plugin_enabled(
        cls,
        session: AsyncSession,
        *,
        domain: str,
        enabled: bool,
        user_id: int | None = None,
    ) -> dict[str, bool]:
        norm = (domain or "").strip().lower()
        if not norm:
            raise ValueError("Plugin domain must not be empty.")
        loader = get_plugin_loader_service()
        if loader.get_plugin(norm) is None:
            raise ValueError(f"Unknown domain plugin '{norm}'.")
        states = await cls.get_plugin_states(session)
        states[norm] = bool(enabled)
        disabled_list = sorted(k for k, v in states.items() if not v)
        await cls.update_many(
            session,
            {
                "plugins.states": states,
                "plugins.disabled": disabled_list,
                f"plugin.{norm}.enabled": bool(enabled),
            },
            user_id=user_id,
        )
        return await cls.get_plugin_states(session)

    @classmethod
    async def get_public_admin_snapshot(cls, session: AsyncSession) -> dict[str, Any]:
        llm = await cls.get_effective_llm_config(session)
        kiosk = await cls.get_effective_kiosk_config(session)
        partlens = await cls.get_effective_partlens_config(session)
        oidc = await cls.get_effective_oidc_config(session)
        kicad = await cls.get_effective_kicad_config(session)
        plugin_states = await cls.get_plugin_states(session)
        profiles = await cls.get_all_llm_profiles_public(session)
        theme_loader = get_theme_loader_service()
        return {
            "runtime": {
                "llm.provider": llm.provider,
                "llm.base_url": llm.base_url,
                "llm.model": llm.model,
                "llm.api_key": llm.masked_api_key,
                "llm.has_api_key": llm.has_secret_key,
                "capture.auto_llm_on_empty_prescan": llm.auto_llm_on_empty_prescan,
                "label.default_format": kiosk.label_default_format,
                "kiosk.default_theme": kiosk.kiosk_default_theme,
                "kiosk.default_locale": kiosk.kiosk_default_locale,
                "kiosk.auto_logout_seconds": kiosk.kiosk_auto_logout_seconds,
                "kiosk.force_touch_mode": kiosk.kiosk_force_touch_mode,
                "kiosk.rfid_enabled": kiosk.kiosk_rfid_enabled,
                "auth.allow_guest": kiosk.auth_allow_guest,
                "wiki_sync_interval_seconds": kiosk.wiki_sync_interval_seconds,
                "appearance.error_banner_style": kiosk.error_banner_style,
                "appearance.guru_meditation_enabled": kiosk.error_banner_style == "guru",
                "partlens.enabled": partlens.enabled,
                "partlens.api_url": partlens.api_url,
                "partlens.api_key": partlens.masked_api_key,
                "partlens.has_api_key": partlens.has_secret_key,
                "oidc.issuer_url": oidc.issuer_url,
                "oidc.client_id": oidc.client_id,
                "oidc.client_secret": oidc.masked_client_secret,
                "oidc.has_client_secret": oidc.has_client_secret,
                "oidc.scopes": oidc.scopes,
                "oidc.role_claim": oidc.role_claim,
                "oidc.role_map_json": oidc.role_map_json,
                "oidc.default_role": oidc.default_role,
                "kicad.enabled": kicad.enabled,
                "kicad.library_name": kicad.library_name,
                "kicad.api_token": kicad.masked_api_token,
                "kicad.has_api_token": kicad.has_api_token,
                "plugins.states": plugin_states,
            },
            "themes": {
                "builtin": [t.to_dict() for t in theme_loader.builtin_themes()],
                "custom": [t.to_dict() for t in theme_loader.get_custom_themes()],
            },
            "llm_profiles": profiles,
            "readonly_env": cls.get_readonly_env_info(),
        }

    @staticmethod
    def get_readonly_env_info() -> dict[str, Any]:
        env = get_settings()
        fp_service = get_footprint_service()
        theme_loader = get_theme_loader_service()
        is_default_secret = env.secret_key in ("", "beaker-dev-secret-change-me", "changeme")
        return {
            "AUTH_MODE": env.auth_mode,
            "DATABASE_URL": _sanitize_database_url(env.database_url),
            "DATA_DIR": str(env.data_dir),
            "CUSTOM_THEMES_DIR": str(env.custom_themes_dir),
            "SECRET_KEY": f"{SECRET_MASK} (default)" if is_default_secret else SECRET_MASK,
            "PARTLENS_ENABLED": env.partlens_enabled,
            "footprints_indexed": fp_service.total_count,
            "footprints_with_graphics": fp_service.image_count,
            "custom_themes_loaded": len(theme_loader.get_custom_themes()),
        }
