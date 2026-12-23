from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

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
        "bambu.access_code",
        "BAMBU_ACCESS_CODE",
        "ha.mqtt_password",
        "HA_MQTT_PASSWORD",
        "ha.webhook_secret",
        "HA_WEBHOOK_SECRET",
        "literature.google_books_api_key",
        "GOOGLE_BOOKS_API_KEY",
    }
)

ALLOWED_RUNTIME_KEYS = frozenset(
    {
        "llm.provider",
        "llm.base_url",
        "llm.model",
        "llm.api_key",
        "llm.verify_ssl",
        "LLM_VERIFY_SSL",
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
        "literature.google_books_api_key",
        "GOOGLE_BOOKS_API_KEY",
        "literature.preferred_provider",
        "literature.merge_fallback",
        "literature.web_fallback",
        "literature.web_fallback_order",
        "filament.openfilamentdb_enabled",
        "filament.openfilamentdb_base_url",
        "filament.openfilamentdb_last_version",
        "filament.openfilamentdb_last_synced_at",
        "filament.openfilamentdb_entry_count",
        "filament.openfilamentdb_material_count",
        "bambu.enabled",
        "bambu.host",
        "bambu.port",
        "bambu.serial",
        "bambu.printer_name",
        "bambu.access_code",
        "bambu.tls",
        "bambu.unknown_spool_mode",
        "bambu.slot_mappings",
        "bambu.last_ams_state",
        "bambu.last_ams_states",
        "bambu.processed_jobs",
        "BAMBU_ENABLED",
        "BAMBU_HOST",
        "BAMBU_PORT",
        "BAMBU_SERIAL",
        "BAMBU_ACCESS_CODE",
        "ha.enabled",
        "ha.mqtt_host",
        "ha.mqtt_port",
        "ha.mqtt_username",
        "ha.mqtt_password",
        "ha.topic_prefix",
        "ha.discovery_prefix",
        "ha.webhook_url",
        "ha.webhook_secret",
        "ha.notify_low_stock",
        "ha.notify_pick_by_light",
        "HA_ENABLED",
        "HA_MQTT_HOST",
        "HA_MQTT_PORT",
        "HA_MQTT_USERNAME",
        "HA_MQTT_PASSWORD",
        "HA_TOPIC_PREFIX",
        "HA_DISCOVERY_PREFIX",
        "HA_WEBHOOK_URL",
        "HA_WEBHOOK_SECRET",
        "assistant.web_search_enabled",
        "assistant.searxng_url",
        "WEB_SEARCH_ENABLED",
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


def normalize_llm_base_url(
    raw_url: str | None,
    fallback: str = "http://localhost:1234/v1",
) -> str:
    """Normalize an OpenAI-compatible base URL without rewriting http:// to https:// or allowing relative paths."""
    fb = (fallback or "http://localhost:1234/v1").strip().rstrip("/")
    if not fb or fb.startswith("/"):
        fb = "http://localhost:1234/v1"
    raw = (raw_url or "").strip()
    if not raw or raw.startswith("/"):
        return fb
    if not re.match(r"^https?://", raw, flags=re.IGNORECASE):
        raw = f"http://{raw}"
    return raw.rstrip("/")


def resolve_llm_ssl_verify(verify_ssl: bool, url: str | None = None) -> bool:
    """Return the effective httpx `verify` boolean (`False` when disabled or for plain http:// / loopback)."""
    if not verify_ssl:
        return False
    if url:
        parsed = urlsplit(url.strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if scheme == "http":
            return False
        if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal"):
            return False
    return True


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
    verify_ssl: bool = True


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
    verify_ssl: bool = True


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


@dataclass
class EffectiveBambuConfig:
    enabled: bool
    host: str
    port: int
    serial: str
    access_code: str
    has_access_code: bool
    masked_access_code: str
    tls: bool
    unknown_spool_mode: str = "review_queue"
    printer_name: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.host.strip() and self.serial.strip())


@dataclass
class EffectiveHomeAssistantConfig:
    enabled: bool
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str
    mqtt_password: str
    has_mqtt_password: bool
    masked_mqtt_password: str
    topic_prefix: str
    discovery_prefix: str
    webhook_url: str
    webhook_secret: str
    has_webhook_secret: bool
    masked_webhook_secret: str
    notify_low_stock: bool
    notify_pick_by_light: bool

    @property
    def has_mqtt(self) -> bool:
        return bool(self.mqtt_host.strip())

    @property
    def has_webhook(self) -> bool:
        return bool(self.webhook_url.strip())


@dataclass
class EffectiveAssistantConfig:
    web_search_enabled: bool
    searxng_url: str

    @property
    def can_web_search(self) -> bool:
        return bool(self.web_search_enabled and self.searxng_url.strip())


@dataclass
class EffectiveLiteratureConfig:
    google_books_api_key: str
    has_google_books_api_key: bool
    masked_google_books_api_key: str
    preferred_provider: Literal["openlibrary", "google_books", "dnb"]
    merge_fallback: bool
    web_fallback: Literal["auto", "always", "disabled"] = "auto"
    web_fallback_order: list[str] = field(default_factory=list)


DEFAULT_OPENFILAMENTDB_BASE_URL = "https://api.openfilamentdatabase.org/spoolman"


@dataclass
class EffectiveFilamentConfig:
    openfilamentdb_enabled: bool
    openfilamentdb_base_url: str
    openfilamentdb_last_version: str = ""
    openfilamentdb_last_synced_at: str = ""
    openfilamentdb_entry_count: int = 0
    openfilamentdb_material_count: int = 0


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
        env_base = normalize_llm_base_url(env.llm_base_url, fallback="http://localhost:1234/v1")
        if "llm.openai_compatible.base_url" in rows and rows["llm.openai_compatible.base_url"].value_json:
            base_url = normalize_llm_base_url(str(rows["llm.openai_compatible.base_url"].value_json), fallback=env_base)
        elif "llm.base_url" in rows and rows["llm.base_url"].value_json:
            base_url = normalize_llm_base_url(str(rows["llm.base_url"].value_json), fallback=env_base)
        else:
            base_url = env_base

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
        verify_ssl: bool | None = None,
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
        clean_base_url = normalize_llm_base_url(
            base_url,
            fallback=existing_prof.base_url or "http://localhost:1234/v1",
        )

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
        if verify_ssl is not None:
            updates["llm.verify_ssl"] = bool(verify_ssl)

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
        if "llm.verify_ssl" in rows:
            verify_raw = rows["llm.verify_ssl"].value_json
        elif "LLM_VERIFY_SSL" in rows:
            verify_raw = rows["LLM_VERIFY_SSL"].value_json
        else:
            verify_raw = env.llm_verify_ssl
        verify_ssl = (
            verify_raw
            if isinstance(verify_raw, bool)
            else str(verify_raw).strip().lower() not in ("false", "0", "no", "off")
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
            verify_ssl=bool(verify_ssl),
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
            verify_ssl=bool(getattr(env, "partlens_verify_ssl", True)),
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
    async def get_effective_literature_config(cls, session: AsyncSession) -> EffectiveLiteratureConfig:
        env = get_settings()
        rows = await cls.get_all_db_rows(session)
        api_key = cls._pick_setting_str(
            rows, ("literature.google_books_api_key", "GOOGLE_BOOKS_API_KEY"), env.google_books_api_key
        )
        has_key = bool(api_key)
        raw_pref = cls._pick_setting_str(rows, ("literature.preferred_provider",), "").strip().lower()
        if raw_pref in ("openlibrary", "google_books", "dnb"):
            preferred_provider: Literal["openlibrary", "google_books", "dnb"] = raw_pref  # type: ignore[assignment]
        else:
            preferred_provider = "google_books" if has_key else "openlibrary"

        if "literature.merge_fallback" in rows:
            merge_fallback = cls._coerce_bool(rows["literature.merge_fallback"].value_json, default=True)
        else:
            merge_fallback = True

        raw_web_fb = cls._pick_setting_str(rows, ("literature.web_fallback",), "auto").strip().lower()
        if raw_web_fb in ("auto", "always", "disabled"):
            web_fallback: Literal["auto", "always", "disabled"] = raw_web_fb  # type: ignore[assignment]
        else:
            web_fallback = "auto"

        raw_order = rows["literature.web_fallback_order"].value_json if "literature.web_fallback_order" in rows else None
        web_fallback_order = cls._normalize_web_fallback_order(raw_order)

        return EffectiveLiteratureConfig(
            google_books_api_key=api_key,
            has_google_books_api_key=has_key,
            masked_google_books_api_key=SECRET_MASK if has_key else "",
            preferred_provider=preferred_provider,
            merge_fallback=merge_fallback,
            web_fallback=web_fallback,
            web_fallback_order=web_fallback_order,
        )

    @staticmethod
    def _normalize_web_fallback_order(raw: Any) -> list[str]:
        if raw is None or raw == "":
            return []
        items: list[str]
        if isinstance(raw, (list, tuple)):
            items = [str(x).strip().lower() for x in raw]
        elif isinstance(raw, str):
            s = raw.strip()
            if s.startswith("["):
                try:
                    parsed = json.loads(s)
                    items = [str(x).strip().lower() for x in parsed] if isinstance(parsed, list) else []
                except ValueError:
                    items = [part.strip().lower() for part in s.split(",")]
            else:
                items = [part.strip().lower() for part in s.split(",")]
        else:
            return []
        allowed = ("isbn.de",)
        result: list[str] = []
        for item in items:
            if item in allowed and item not in result:
                result.append(item)
        return result

    @classmethod
    async def save_literature_settings(
        cls,
        session: AsyncSession,
        *,
        preferred_provider: str | None = None,
        merge_fallback: bool = True,
        web_fallback: str | None = None,
        web_fallback_order: list[str] | str | None = None,
        google_books_api_key: str | None = None,
        clear_google_books_api_key: bool = False,
        user_id: int | None = None,
    ) -> EffectiveLiteratureConfig:
        existing = await cls.get_effective_literature_config(session)
        updates: dict[str, Any] = {
            "literature.merge_fallback": bool(merge_fallback),
        }
        if web_fallback is not None:
            wb = web_fallback.strip().lower()
            updates["literature.web_fallback"] = wb if wb in ("auto", "always", "disabled") else "auto"
        if web_fallback_order is not None:
            updates["literature.web_fallback_order"] = cls._normalize_web_fallback_order(web_fallback_order)
        if clear_google_books_api_key:
            new_key = ""
        elif google_books_api_key is not None and google_books_api_key.strip() != "":
            submitted = google_books_api_key.strip()
            if submitted == SECRET_MASK:
                new_key = existing.google_books_api_key if existing.has_google_books_api_key else ""
            else:
                new_key = submitted
        elif existing.has_google_books_api_key:
            new_key = existing.google_books_api_key
        else:
            new_key = ""

        updates["literature.google_books_api_key"] = new_key

        pref = (preferred_provider or "").strip().lower()
        if pref not in ("openlibrary", "google_books", "dnb"):
            pref = "google_books" if new_key else "openlibrary"
        updates["literature.preferred_provider"] = pref

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_literature_config(session)

    @staticmethod
    def _normalize_openfilamentdb_base_url(raw: str | None) -> str:
        clean = (raw or "").strip().rstrip("/")
        if not clean:
            return DEFAULT_OPENFILAMENTDB_BASE_URL
        if not clean.startswith(("http://", "https://")):
            return DEFAULT_OPENFILAMENTDB_BASE_URL
        return clean

    @classmethod
    async def get_effective_filament_config(cls, session: AsyncSession) -> EffectiveFilamentConfig:
        rows = await cls.get_all_db_rows(session)
        enabled = (
            cls._coerce_bool(rows["filament.openfilamentdb_enabled"].value_json, default=False)
            if "filament.openfilamentdb_enabled" in rows
            else False
        )
        base_url = cls._normalize_openfilamentdb_base_url(
            cls._pick_setting_str(
                rows, ("filament.openfilamentdb_base_url",), DEFAULT_OPENFILAMENTDB_BASE_URL
            )
        )
        last_version = cls._pick_setting_str(rows, ("filament.openfilamentdb_last_version",), "")
        last_synced_at = cls._pick_setting_str(rows, ("filament.openfilamentdb_last_synced_at",), "")
        raw_count = (
            rows["filament.openfilamentdb_entry_count"].value_json
            if "filament.openfilamentdb_entry_count" in rows
            else 0
        )
        try:
            entry_count = max(0, int(raw_count or 0))
        except (TypeError, ValueError):
            entry_count = 0
        raw_mat_count = (
            rows["filament.openfilamentdb_material_count"].value_json
            if "filament.openfilamentdb_material_count" in rows
            else 0
        )
        try:
            material_count = max(0, int(raw_mat_count or 0))
        except (TypeError, ValueError):
            material_count = 0
        return EffectiveFilamentConfig(
            openfilamentdb_enabled=enabled,
            openfilamentdb_base_url=base_url,
            openfilamentdb_last_version=last_version,
            openfilamentdb_last_synced_at=last_synced_at,
            openfilamentdb_entry_count=entry_count,
            openfilamentdb_material_count=material_count,
        )

    @classmethod
    async def save_filament_settings(
        cls,
        session: AsyncSession,
        *,
        openfilamentdb_enabled: bool = False,
        openfilamentdb_base_url: str | None = None,
        user_id: int | None = None,
    ) -> EffectiveFilamentConfig:
        updates: dict[str, Any] = {
            "filament.openfilamentdb_enabled": bool(openfilamentdb_enabled),
            "filament.openfilamentdb_base_url": cls._normalize_openfilamentdb_base_url(
                openfilamentdb_base_url
            ),
        }
        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_filament_config(session)

    @classmethod
    async def save_filament_sync_metadata(
        cls,
        session: AsyncSession,
        *,
        version: str,
        synced_at: str,
        entry_count: int,
        material_count: int | None = None,
        user_id: int | None = None,
    ) -> EffectiveFilamentConfig:
        updates: dict[str, Any] = {
            "filament.openfilamentdb_last_version": (version or "").strip(),
            "filament.openfilamentdb_last_synced_at": (synced_at or "").strip(),
            "filament.openfilamentdb_entry_count": max(0, int(entry_count)),
        }
        if material_count is not None:
            updates["filament.openfilamentdb_material_count"] = max(0, int(material_count))
        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_filament_config(session)

    @staticmethod
    def _coerce_bool(raw: Any, default: bool = False) -> bool:
        if raw is None:
            return default
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "on")

    @classmethod
    async def get_effective_bambu_config(cls, session: AsyncSession) -> EffectiveBambuConfig:
        rows = await cls.get_all_db_rows(session)
        env = get_settings()

        raw_en = rows["bambu.enabled"].value_json if "bambu.enabled" in rows else (
            rows["BAMBU_ENABLED"].value_json if "BAMBU_ENABLED" in rows else env.bambu_enabled
        )
        raw_tls = rows["bambu.tls"].value_json if "bambu.tls" in rows else env.bambu_tls
        host = cls._pick_setting_str(rows, ("bambu.host", "BAMBU_HOST"), env.bambu_host)
        serial = cls._pick_setting_str(rows, ("bambu.serial", "BAMBU_SERIAL"), env.bambu_serial)
        printer_name = cls._pick_setting_str(rows, ("bambu.printer_name", "BAMBU_PRINTER_NAME"), "")
        access_code = cls._pick_setting_str(
            rows, ("bambu.access_code", "BAMBU_ACCESS_CODE"), env.bambu_access_code
        )
        raw_port = (
            rows["bambu.port"].value_json
            if "bambu.port" in rows
            else (rows["BAMBU_PORT"].value_json if "BAMBU_PORT" in rows else env.bambu_port)
        )
        try:
            port = max(1, min(65535, int(raw_port)))
        except (TypeError, ValueError):
            port = 8883
        has_code = bool(access_code)
        raw_mode = (
            rows["bambu.unknown_spool_mode"].value_json
            if "bambu.unknown_spool_mode" in rows
            else "review_queue"
        )
        unknown_spool_mode = (
            "auto_create" if str(raw_mode or "").strip().lower() == "auto_create" else "review_queue"
        )
        return EffectiveBambuConfig(
            enabled=cls._coerce_bool(raw_en, env.bambu_enabled),
            host=host.strip(),
            port=port,
            serial=serial.strip(),
            access_code=access_code,
            has_access_code=has_code,
            masked_access_code=SECRET_MASK if has_code else "",
            tls=cls._coerce_bool(raw_tls, env.bambu_tls),
            unknown_spool_mode=unknown_spool_mode,
            printer_name=printer_name.strip(),
        )

    @classmethod
    async def save_bambu_settings(
        cls,
        session: AsyncSession,
        *,
        enabled: bool = False,
        host: str = "",
        port: int = 8883,
        serial: str = "",
        access_code: str | None = None,
        clear_access_code: bool = False,
        tls: bool = True,
        unknown_spool_mode: str | None = None,
        printer_name: str | None = None,
        user_id: int | None = None,
    ) -> EffectiveBambuConfig:
        existing = await cls.get_effective_bambu_config(session)
        try:
            clean_port = max(1, min(65535, int(port or 8883)))
        except (TypeError, ValueError):
            clean_port = 8883
        resolved_mode = (
            ("auto_create" if str(unknown_spool_mode).strip().lower() == "auto_create" else "review_queue")
            if unknown_spool_mode is not None
            else existing.unknown_spool_mode
        )
        updates: dict[str, Any] = {
            "bambu.enabled": bool(enabled),
            "bambu.host": (host or "").strip()[:180],
            "bambu.port": clean_port,
            "bambu.serial": (serial or "").strip()[:80],
            "bambu.printer_name": (printer_name if printer_name is not None else existing.printer_name).strip()[:80],
            "bambu.tls": bool(tls),
            "bambu.unknown_spool_mode": resolved_mode,
        }
        if clear_access_code:
            updates["bambu.access_code"] = ""
        elif access_code is not None and access_code.strip() != "":
            submitted = access_code.strip()
            if submitted == SECRET_MASK:
                if existing.has_access_code:
                    updates["bambu.access_code"] = existing.access_code
            else:
                updates["bambu.access_code"] = submitted
        elif existing.has_access_code:
            updates["bambu.access_code"] = existing.access_code

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_bambu_config(session)

    @classmethod
    async def get_effective_ha_config(cls, session: AsyncSession) -> EffectiveHomeAssistantConfig:
        rows = await cls.get_all_db_rows(session)
        env = get_settings()

        raw_en = rows["ha.enabled"].value_json if "ha.enabled" in rows else (
            rows["HA_ENABLED"].value_json if "HA_ENABLED" in rows else env.ha_enabled
        )
        mqtt_host = cls._pick_setting_str(rows, ("ha.mqtt_host", "HA_MQTT_HOST"), env.ha_mqtt_host)
        raw_port = (
            rows["ha.mqtt_port"].value_json
            if "ha.mqtt_port" in rows
            else (rows["HA_MQTT_PORT"].value_json if "HA_MQTT_PORT" in rows else env.ha_mqtt_port)
        )
        try:
            mqtt_port = max(1, min(65535, int(raw_port)))
        except (TypeError, ValueError):
            mqtt_port = 1883
        mqtt_user = cls._pick_setting_str(
            rows, ("ha.mqtt_username", "HA_MQTT_USERNAME"), env.ha_mqtt_username
        )
        mqtt_pw = cls._pick_setting_str(
            rows, ("ha.mqtt_password", "HA_MQTT_PASSWORD"), env.ha_mqtt_password
        )
        topic_prefix = (
            cls._pick_setting_str(
                rows, ("ha.topic_prefix", "HA_TOPIC_PREFIX"), env.ha_topic_prefix
            ).strip("/")
            or "beaker"
        )
        discovery_prefix = (
            cls._pick_setting_str(
                rows, ("ha.discovery_prefix", "HA_DISCOVERY_PREFIX"), env.ha_discovery_prefix
            ).strip("/")
            or "homeassistant"
        )
        webhook_url = cls._pick_setting_str(
            rows, ("ha.webhook_url", "HA_WEBHOOK_URL"), env.ha_webhook_url
        )
        webhook_secret = cls._pick_setting_str(
            rows, ("ha.webhook_secret", "HA_WEBHOOK_SECRET"), env.ha_webhook_secret
        )
        notify_low = (
            cls._coerce_bool(rows["ha.notify_low_stock"].value_json, True)
            if "ha.notify_low_stock" in rows
            else True
        )
        notify_pbl = (
            cls._coerce_bool(rows["ha.notify_pick_by_light"].value_json, True)
            if "ha.notify_pick_by_light" in rows
            else True
        )
        return EffectiveHomeAssistantConfig(
            enabled=cls._coerce_bool(raw_en, env.ha_enabled),
            mqtt_host=mqtt_host.strip(),
            mqtt_port=mqtt_port,
            mqtt_username=mqtt_user.strip(),
            mqtt_password=mqtt_pw,
            has_mqtt_password=bool(mqtt_pw),
            masked_mqtt_password=SECRET_MASK if mqtt_pw else "",
            topic_prefix=topic_prefix,
            discovery_prefix=discovery_prefix,
            webhook_url=webhook_url.strip(),
            webhook_secret=webhook_secret,
            has_webhook_secret=bool(webhook_secret),
            masked_webhook_secret=SECRET_MASK if webhook_secret else "",
            notify_low_stock=notify_low,
            notify_pick_by_light=notify_pbl,
        )

    @classmethod
    async def save_ha_settings(
        cls,
        session: AsyncSession,
        *,
        enabled: bool = False,
        mqtt_host: str = "",
        mqtt_port: int = 1883,
        mqtt_username: str = "",
        mqtt_password: str | None = None,
        clear_mqtt_password: bool = False,
        topic_prefix: str = "beaker",
        discovery_prefix: str = "homeassistant",
        webhook_url: str = "",
        webhook_secret: str | None = None,
        clear_webhook_secret: bool = False,
        notify_low_stock: bool = True,
        notify_pick_by_light: bool = True,
        user_id: int | None = None,
    ) -> EffectiveHomeAssistantConfig:
        existing = await cls.get_effective_ha_config(session)
        try:
            clean_port = max(1, min(65535, int(mqtt_port or 1883)))
        except (TypeError, ValueError):
            clean_port = 1883
        updates: dict[str, Any] = {
            "ha.enabled": bool(enabled),
            "ha.mqtt_host": (mqtt_host or "").strip()[:180],
            "ha.mqtt_port": clean_port,
            "ha.mqtt_username": (mqtt_username or "").strip()[:120],
            "ha.topic_prefix": (topic_prefix or "").strip().strip("/")[:80] or "beaker",
            "ha.discovery_prefix": (discovery_prefix or "").strip().strip("/")[:80] or "homeassistant",
            "ha.webhook_url": (webhook_url or "").strip()[:512],
            "ha.notify_low_stock": bool(notify_low_stock),
            "ha.notify_pick_by_light": bool(notify_pick_by_light),
        }
        if clear_mqtt_password:
            updates["ha.mqtt_password"] = ""
        elif mqtt_password is not None and mqtt_password.strip() != "":
            submitted = mqtt_password.strip()
            if submitted == SECRET_MASK:
                if existing.has_mqtt_password:
                    updates["ha.mqtt_password"] = existing.mqtt_password
            else:
                updates["ha.mqtt_password"] = submitted
        elif existing.has_mqtt_password:
            updates["ha.mqtt_password"] = existing.mqtt_password

        if clear_webhook_secret:
            updates["ha.webhook_secret"] = ""
        elif webhook_secret is not None and webhook_secret.strip() != "":
            submitted = webhook_secret.strip()
            if submitted == SECRET_MASK:
                if existing.has_webhook_secret:
                    updates["ha.webhook_secret"] = existing.webhook_secret
            else:
                updates["ha.webhook_secret"] = submitted
        elif existing.has_webhook_secret:
            updates["ha.webhook_secret"] = existing.webhook_secret

        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_ha_config(session)

    @classmethod
    async def get_effective_assistant_config(cls, session: AsyncSession) -> EffectiveAssistantConfig:
        rows = await cls.get_all_db_rows(session)
        env = get_settings()
        raw_en = (
            rows["assistant.web_search_enabled"].value_json
            if "assistant.web_search_enabled" in rows
            else (
                rows["WEB_SEARCH_ENABLED"].value_json
                if "WEB_SEARCH_ENABLED" in rows
                else env.web_search_enabled
            )
        )
        searxng_url = cls._pick_setting_str(
            rows,
            ("assistant.searxng_url", "distributors.searxng_url"),
            env.searxng_url,
        )
        return EffectiveAssistantConfig(
            web_search_enabled=cls._coerce_bool(raw_en, env.web_search_enabled),
            searxng_url=searxng_url.strip().rstrip("/"),
        )

    @classmethod
    async def save_assistant_settings(
        cls,
        session: AsyncSession,
        *,
        web_search_enabled: bool = False,
        searxng_url: str | None = None,
        user_id: int | None = None,
    ) -> EffectiveAssistantConfig:
        updates: dict[str, Any] = {
            "assistant.web_search_enabled": bool(web_search_enabled),
        }
        if searxng_url is not None:
            updates["assistant.searxng_url"] = searxng_url.strip().rstrip("/")[:300]
        await cls.update_many(session, updates, user_id=user_id)
        return await cls.get_effective_assistant_config(session)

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
        literature = await cls.get_effective_literature_config(session)
        bambu = await cls.get_effective_bambu_config(session)
        ha = await cls.get_effective_ha_config(session)
        assistant = await cls.get_effective_assistant_config(session)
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
                "llm.verify_ssl": llm.verify_ssl,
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
                "literature.preferred_provider": literature.preferred_provider,
                "literature.merge_fallback": literature.merge_fallback,
                "literature.web_fallback": literature.web_fallback,
                "literature.web_fallback_order": literature.web_fallback_order,
                "literature.google_books_api_key": literature.masked_google_books_api_key,
                "literature.has_google_books_api_key": literature.has_google_books_api_key,
                "kicad.has_api_token": kicad.has_api_token,
                "bambu.enabled": bambu.enabled,
                "bambu.host": bambu.host,
                "bambu.port": bambu.port,
                "bambu.serial": bambu.serial,
                "bambu.printer_name": bambu.printer_name,
                "bambu.access_code": bambu.masked_access_code,
                "bambu.has_access_code": bambu.has_access_code,
                "bambu.tls": bambu.tls,
                "bambu.unknown_spool_mode": bambu.unknown_spool_mode,
                "ha.enabled": ha.enabled,
                "ha.mqtt_host": ha.mqtt_host,
                "ha.mqtt_port": ha.mqtt_port,
                "ha.mqtt_username": ha.mqtt_username,
                "ha.mqtt_password": ha.masked_mqtt_password,
                "ha.has_mqtt_password": ha.has_mqtt_password,
                "ha.topic_prefix": ha.topic_prefix,
                "ha.discovery_prefix": ha.discovery_prefix,
                "ha.webhook_url": ha.webhook_url,
                "ha.webhook_secret": ha.masked_webhook_secret,
                "ha.has_webhook_secret": ha.has_webhook_secret,
                "assistant.web_search_enabled": assistant.web_search_enabled,
                "assistant.searxng_url": assistant.searxng_url,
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
