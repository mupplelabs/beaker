from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class LLMSettingsUpdateRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    base_url: str = Field(default="http://localhost:1234/v1", max_length=512)
    model: str = Field(..., min_length=1, max_length=200)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False


class LLMConnectionTestRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


class LLMModelsQueryRequest(BaseModel):
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    base_url: str | None = None
    api_key: str | None = None
    preferred_model: str | None = None


class KioskSettingsUpdateRequest(BaseModel):
    label_default_format: Literal["62x29mm", "a4"] = "62x29mm"
    kiosk_default_theme: str = Field(default="system", min_length=1, max_length=120)
    kiosk_default_locale: Literal["en", "de"] = "en"
    kiosk_auto_logout_seconds: int = Field(default=60, ge=10, le=86400)
    kiosk_force_touch_mode: bool = False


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
