from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LLMSettingsUpdateRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    base_url: str = Field(default="http://localhost:1234/v1", max_length=512)
    model: str = Field(..., min_length=1, max_length=200)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    verify_ssl: bool | None = None


class LLMConnectionTestRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    verify_ssl: bool | None = None


class LLMModelsQueryRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    base_url: str | None = None
    api_key: str | None = None
    preferred_model: str | None = None
    verify_ssl: bool | None = None


class KioskSettingsUpdateRequest(BaseModel):
    label_default_format: Literal["62x29mm", "a4"] = "62x29mm"
    kiosk_default_theme: str = Field(default="system", min_length=1, max_length=120)
    kiosk_default_locale: Literal["en", "de"] = "en"
    kiosk_auto_logout_seconds: int = Field(default=60, ge=10, le=86400)
    kiosk_force_touch_mode: bool = False
    kiosk_rfid_enabled: bool | None = None
    auth_allow_guest: bool | None = None
    wiki_sync_interval_seconds: int | None = Field(default=None, ge=0, le=86400)
    system_timezone: str | None = Field(default=None, max_length=64)


class AppearanceSettingsUpdateRequest(BaseModel):
    kiosk_default_theme: str | None = Field(default=None, min_length=1, max_length=120)
    guru_meditation_enabled: bool | None = None
    error_banner_style: Literal["standard", "guru"] | None = None


class CustomThemeSaveRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=120)
    base: Literal["light", "dark"] = "dark"
    tokens: dict[str, str] = Field(default_factory=dict)
    app_logo: str | None = Field(default=None, max_length=256)
    favicon: str | None = Field(default=None, max_length=256)
    apple_touch_icon: str | None = Field(default=None, max_length=256)
    error_style: Literal["standard", "guru"] = "standard"


class GenericSettingsUpdateRequest(BaseModel):
    settings: dict[str, Any]


class CategoryRenameRequest(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    name_en: str | None = Field(default=None, max_length=120)
    name_de: str | None = Field(default=None, max_length=120)


class CategoryMergeRequest(BaseModel):
    source_category_id: int
    target_category_id: int


class CategoryMoveRequest(BaseModel):
    category_id: int
    new_parent_id: int | None = None


class SystemSettingItemSchema(BaseModel):
    key: str
    value: Any
    is_secret: bool = False
    updated_at: str | None = None


class DomainInventoryStatSchema(BaseModel):
    domain: str
    display_name: str
    items_count: int = 0
    stock_units: float = 0.0
    low_stock_count: int = 0


class WorkshopStatisticsResponse(BaseModel):
    app: str = "BEAKER"
    version: str
    total_items: int
    total_stock_units: float
    unassigned_units: float
    total_locations: int
    total_categories: int
    low_stock_items: int
    restock_needed_items: int
    footprints_indexed: int
    footprints_with_graphics: int
    custom_footprints_count: int
    plugins_loaded: int
    tools_loaded: int
    ai_requests_total: int = 0
    ai_tokens_total: int = 0
    by_domain: list[DomainInventoryStatSchema] = Field(default_factory=list)


class AuthSetupRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(default="", max_length=120)
    password: str = Field(..., min_length=6, max_length=256)
    kiosk_pin: str | None = Field(default=None, max_length=16)
    email: str | None = Field(default=None, max_length=255)
    locale: Literal["en", "de"] | None = None


class AuthLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    kiosk_session: bool = False


class AuthKioskPinRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=16)
    username: str | None = Field(default=None, max_length=64)


class AuthKioskRfidRequest(BaseModel):
    rfid_uid: str = Field(..., min_length=1, max_length=128)


class AdminUserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(default="", max_length=120)
    email: str | None = Field(default=None, max_length=255)
    locale: Literal["en", "de"] | None = None
    role_id: int
    password: str | None = Field(default=None, max_length=256)
    kiosk_pin: str | None = Field(default=None, max_length=16)
    rfid_uid: str | None = Field(default=None, max_length=128)
    is_active: bool = True


class AdminUserUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=255)
    locale: str | None = Field(default=None, max_length=8)
    role_id: int | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, max_length=256)
    kiosk_pin: str | None = Field(default=None, max_length=16)
    clear_kiosk_pin: bool = False
    rfid_uid: str | None = Field(default=None, max_length=128)
    clear_rfid_uid: bool = False


class OIDCSettingsUpdateRequest(BaseModel):
    issuer_url: str = Field(default="", max_length=512)
    client_id: str = Field(default="", max_length=256)
    client_secret: str | None = Field(default=None, max_length=512)
    clear_client_secret: bool = False
    scopes: str = Field(default="openid profile email", max_length=256)
    role_claim: str = Field(default="groups", max_length=128)
    role_map_json: str = Field(default="", max_length=4096)
    redirect_uri: str = Field(default="", max_length=512)
    default_role: str = Field(default="member", max_length=64)


class KiCadSettingsUpdateRequest(BaseModel):
    enabled: bool = True
    library_name: str = Field(default="BEAKER Workshop Inventory", max_length=120)
    api_token: str | None = Field(default=None, max_length=256)
    clear_api_token: bool = False
    generate_new_token: bool = False


class AdminRoleCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=64)
    description: str = Field(default="", max_length=255)
    permissions: list[str] = Field(default_factory=list)
    allowed_plugin_types: list[str] | None = None


class AdminRoleUpdateRequest(BaseModel):
    description: str | None = Field(default=None, max_length=255)
    permissions: list[str] | None = None
    allowed_plugin_types: list[str] | None = None


class PluginToggleRequest(BaseModel):
    enabled: bool


class PartLensSettingsUpdateRequest(BaseModel):
    enabled: bool = False
    api_url: str = Field(default="http://partlens:8000", max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False


class PartLensConnectionTestRequest(BaseModel):
    api_url: str | None = None
    api_key: str | None = None


class PartLensRetryRequest(BaseModel):
    entry_id: int | None = None
