from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "BEAKER"
    app_version: str = "0.1.0"

    # Core & Database (local ./data/beaker.db default, /data/beaker.db in Docker)
    data_dir: Path = Field(default=Path("./data"), alias="DATA_DIR")
    database_url: str | None = Field(default=None, alias="DATABASE_URL")
    default_locale: Literal["en", "de"] = Field(default="en", alias="DEFAULT_LOCALE")
    tz: str = Field(default="", alias="TZ")

    # Auth & Kiosk (disabled | local | oidc)
    auth_mode: Literal["disabled", "local", "oidc"] = Field(default="disabled", alias="AUTH_MODE")
    secret_key: str = Field(default="beaker-dev-secret-change-me", alias="SECRET_KEY")
    admin_initial_user: str = Field(default="", alias="ADMIN_INITIAL_USER")
    admin_initial_password: str = Field(default="", alias="ADMIN_INITIAL_PASSWORD")
    kiosk_auto_logout_seconds: int = Field(default=60, alias="KIOSK_AUTO_LOGOUT_SECONDS")
    kiosk_rfid_enabled: bool = Field(default=False, alias="KIOSK_RFID_ENABLED")

    # Optional OpenID Connect / OAuth2 (Sprint 3D, #29) — runtime-overridable via /admin
    oidc_issuer_url: str = Field(default="", alias="OIDC_ISSUER_URL")
    oidc_client_id: str = Field(default="", alias="OIDC_CLIENT_ID")
    oidc_client_secret: str = Field(default="", alias="OIDC_CLIENT_SECRET")
    oidc_scopes: str = Field(default="openid profile email", alias="OIDC_SCOPES")
    oidc_role_claim: str = Field(default="groups", alias="OIDC_ROLE_CLAIM")
    oidc_role_map_json: str = Field(default="", alias="OIDC_ROLE_MAP_JSON")
    oidc_redirect_uri: str = Field(default="", alias="OIDC_REDIRECT_URI")

    # KiCad v8/v9 HTTP Library API (Sprint 3D, #16) — runtime-overridable via /admin
    kicad_httplib_token: str = Field(default="", alias="KICAD_HTTPLIB_TOKEN")

    # Dual-Mode AI Inference (openai_compatible | gemini | anthropic)
    llm_provider: Literal["openai_compatible", "gemini", "anthropic"] = Field(
        default="openai_compatible",
        alias="LLM_PROVIDER",
    )
    llm_base_url: str = Field(default="http://localhost:1234/v1", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="not-needed", alias="LLM_API_KEY")
    llm_model: str = Field(default="qwen2.5-14b-instruct", alias="LLM_MODEL")
    llm_timeout_seconds: float = Field(default=30.0, alias="LLM_TIMEOUT_SECONDS")
    llm_verify_ssl: bool = Field(default=True, alias="LLM_VERIFY_SSL")

    # Optional PartLens Coupling (Mandatory Zero-Dependency Default: false)
    partlens_enabled: bool = Field(default=False, alias="PARTLENS_ENABLED")
    partlens_api_url: str = Field(default="http://partlens:8000", alias="PARTLENS_API_URL")
    partlens_api_key: str = Field(default="", alias="PARTLENS_API_KEY")
    partlens_verify_ssl: bool = Field(default=True, alias="PARTLENS_VERIFY_SSL")

    # Distributors & Procurement (Sprint 3C, #18 / #31) — runtime-overridable via /admin
    digikey_client_id: str = Field(default="", alias="DIGIKEY_CLIENT_ID")
    digikey_client_secret: str = Field(default="", alias="DIGIKEY_CLIENT_SECRET")
    mouser_api_key: str = Field(default="", alias="MOUSER_API_KEY")
    tme_api_token: str = Field(default="", alias="TME_API_TOKEN")
    tme_api_secret: str = Field(default="", alias="TME_API_SECRET")
    shop_country: str = Field(default="DE", alias="SHOP_COUNTRY")
    shop_currency: str = Field(default="EUR", alias="SHOP_CURRENCY")
    preferred_shops: str = Field(default="", alias="PREFERRED_SHOPS")
    datasheet_auto_cache: bool = Field(default=False, alias="DATASHEET_AUTO_CACHE")
    datasheet_max_mb: int = Field(default=25, alias="DATASHEET_MAX_MB")
    datasheet_language_policy: Literal["prefer_en", "en_only"] = Field(
        default="prefer_en", alias="DATASHEET_LANGUAGE_POLICY"
    )
    price_search_backend: Literal["links", "searxng"] = Field(default="links", alias="PRICE_SEARCH_BACKEND")
    searxng_url: str = Field(default="", alias="SEARXNG_URL")
    distributor_timeout_seconds: float = Field(default=10.0, alias="DISTRIBUTOR_TIMEOUT_SECONDS")

    # Hardware & Smart-Home Integrations (Sprint 3E, #17) — opt-in, disabled by default
    bambu_enabled: bool = Field(default=False, alias="BAMBU_ENABLED")
    bambu_host: str = Field(default="", alias="BAMBU_HOST")
    bambu_port: int = Field(default=8883, alias="BAMBU_PORT")
    bambu_serial: str = Field(default="", alias="BAMBU_SERIAL")
    bambu_access_code: str = Field(default="", alias="BAMBU_ACCESS_CODE")
    bambu_tls: bool = Field(default=True, alias="BAMBU_TLS")

    ha_enabled: bool = Field(default=False, alias="HA_ENABLED")
    ha_mqtt_host: str = Field(default="", alias="HA_MQTT_HOST")
    ha_mqtt_port: int = Field(default=1883, alias="HA_MQTT_PORT")
    ha_mqtt_username: str = Field(default="", alias="HA_MQTT_USERNAME")
    ha_mqtt_password: str = Field(default="", alias="HA_MQTT_PASSWORD")
    ha_topic_prefix: str = Field(default="beaker", alias="HA_TOPIC_PREFIX")
    ha_discovery_prefix: str = Field(default="homeassistant", alias="HA_DISCOVERY_PREFIX")
    ha_webhook_url: str = Field(default="", alias="HA_WEBHOOK_URL")
    ha_webhook_secret: str = Field(default="", alias="HA_WEBHOOK_SECRET")

    # Workshop Assistant (Sprint 3E, #36) — offline-first, web search disabled by default
    web_search_enabled: bool = Field(default=False, alias="WEB_SEARCH_ENABLED")

    # Literature ISBN Lookup (Google Books optional API key) — runtime-overridable via /admin
    google_books_api_key: str = Field(default="", alias="GOOGLE_BOOKS_API_KEY")

    # Local plugin & asset paths
    allow_plugin_lookup_scripts: bool = Field(default=False, alias="ALLOW_PLUGIN_LOOKUP_SCRIPTS")
    allow_unsafe_plugin_upload: bool = Field(default=False, alias="ALLOW_UNSAFE_PLUGIN_UPLOAD")
    max_plugin_upload_mb: int = Field(default=10, alias="MAX_PLUGIN_UPLOAD_MB")
    repo_root: Path = Field(default_factory=lambda: Path(__file__).resolve().parent.parent)

    @model_validator(mode="after")
    def _resolve_database_url(self) -> "Settings":
        if not self.database_url:
            db_file = (self.data_dir / "beaker.db").resolve()
            self.database_url = f"sqlite+aiosqlite:///{db_file}"
        return self

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / "projects"

    @property
    def avatars_dir(self) -> Path:
        return self.data_dir / "avatars"

    @property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def datasheets_dir(self) -> Path:
        return self.data_dir / "attachments" / "datasheets"

    @property
    def literature_dir(self) -> Path:
        return self.data_dir / "literature"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def custom_themes_dir(self) -> Path:
        return self.data_dir / "custom_themes"

    @property
    def custom_theme_assets_dir(self) -> Path:
        return self.data_dir / "custom_themes" / "assets"

    @property
    def plugins_dir(self) -> Path:
        return self.repo_root / "plugins"

    @property
    def custom_plugins_dir(self) -> Path:
        return self.data_dir / "custom_plugins"

    @property
    def custom_tools_dir(self) -> Path:
        return self.data_dir / "custom_tools"

    @property
    def custom_distributors_dir(self) -> Path:
        return self.data_dir / "custom_distributors"

    @property
    def custom_widgets_dir(self) -> Path:
        return self.data_dir / "custom_widgets"

    @property
    def wiki_dir(self) -> Path:
        return self.data_dir / "wiki"

    @property
    def docs_dir(self) -> Path:
        return self.repo_root / "docs"

    @property
    def branding_dir(self) -> Path:
        return self.repo_root / "app" / "static" / "branding"

    @property
    def locales_dir(self) -> Path:
        return self.repo_root / "app" / "locales"

    @property
    def footprints_dir(self) -> Path:
        return self.repo_root / "plugins" / "electronics" / "data" / "footprints"

    @property
    def sqlite_file_path(self) -> Path | None:
        if self.database_url and self.database_url.startswith("sqlite"):
            raw = self.database_url.split(":///", 1)[-1]
            return Path(raw)
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()
