from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ElectronicsAttributes(BaseModel):
    """Domain attributes for the electronics module (SPEC.md Section 8.1)."""

    model_config = ConfigDict(extra="allow")

    component_class: str | None = None
    footprint: str | None = None
    manufacturer: str | None = None
    mpn: str | None = None
    package: str | None = None
    voltage: str | None = None
    value: str | None = None
    ic_subgroup: str | None = None
    datasheet_url: str | None = None

    def to_clean_dict(self) -> dict[str, Any]:
        raw = self.model_dump(exclude_none=True)
        return {k: v.strip() if isinstance(v, str) else v for k, v in raw.items() if v != ""}


class DetectedBox(BaseModel):
    """Normalized [0.0 - 1.0] bounding box for a single physical component in a photo."""

    group_index: int = Field(default=1, ge=1)
    label: str = Field(default="Component")
    ymin: float = Field(default=0.0, ge=0.0, le=1.0)
    xmin: float = Field(default=0.0, ge=0.0, le=1.0)
    ymax: float = Field(default=1.0, ge=0.0, le=1.0)
    xmax: float = Field(default=1.0, ge=0.0, le=1.0)
    ocr_text: str | None = None
    package: str | None = None
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)


class LLMCaptureResult(BaseModel):
    """Binding Pydantic contract for AI inference output (SPEC.md Section 7.1).

    `ocr_text` is deliberately placed FIRST so structured-output decoding
    transcribes physical markings before committing to `suggested_name` and `attributes.mpn`.
    """

    model_config = ConfigDict(extra="ignore")

    ocr_text: str | None = Field(default=None)
    suggested_name: str = Field(..., min_length=1)
    description: str = Field(default="")
    category_slug: str | None = Field(default=None)
    category_path: list[str] = Field(default_factory=lambda: ["Electronics"])
    suggested_category_en: str | None = Field(default=None)
    suggested_category_de: str | None = Field(default=None)
    is_new_category: bool = Field(default=False)
    suggested_unit: str = Field(default="pcs")
    detected_quantity: int = Field(default=1, ge=1)
    attributes: dict[str, Any] = Field(default_factory=dict)
    bbox: list[float] | None = Field(default=None)
    boxes: list[DetectedBox] = Field(default_factory=list)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    plugin_type: str = Field(default="electronics")
    fill_level: str | None = Field(default=None)

    @field_validator("category_path", mode="before")
    @classmethod
    def _normalize_category_path(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            parts = [
                p.strip()
                for p in value.replace("›", "/").replace(">", "/").split("/")
                if p.strip()
            ]
            return parts or ["Electronics"]
        if isinstance(value, list):
            parts = [str(p).strip() for p in value if str(p).strip()]
            return parts or ["Electronics"]
        return ["Electronics"]


class TextCaptureRequest(BaseModel):
    """Input payload for Phase 1 Text-LLM electronics capture."""

    prompt_text: str = Field(..., min_length=1, max_length=2000)
    target_language: Literal["en", "de"] = Field(default="en")
    storage_location_id: int | None = None


class LLMComponentStructuredItem(BaseModel):
    """Chain-of-thought ordered structured output item for full-image/multi-component LLM capture."""

    model_config = ConfigDict(extra="ignore")

    ocr_text: str | None = Field(
        default=None,
        description="Full line-by-line IC/part markings; for boards/modules only model/manufacturer/chip/version (no GPIO/power pin labels)",
    )
    component_class: str = Field(default="other")
    suggested_name: str = Field(..., min_length=1)
    description: str = Field(default="")
    category_slug: str | None = Field(default=None)
    category_path: list[str] = Field(default_factory=lambda: ["Electronics"])
    suggested_category_en: str | None = Field(default=None)
    suggested_category_de: str | None = Field(default=None)
    attributes: ElectronicsAttributes = Field(default_factory=ElectronicsAttributes)
    mpn: str | None = None
    manufacturer: str | None = None
    package: str | None = None
    footprint: str | None = None
    value: str | None = None
    voltage: str | None = None
    ic_subgroup: str | None = None
    quantity: int = Field(default=1, ge=1)
    ymin: float = Field(default=0.0, ge=0.0, le=1.0)
    xmin: float = Field(default=0.0, ge=0.0, le=1.0)
    ymax: float = Field(default=1.0, ge=0.0, le=1.0)
    xmax: float = Field(default=1.0, ge=0.0, le=1.0)
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)


class LLMMultiCaptureSchema(BaseModel):
    """Structured output root wrapper for full-scene capture."""

    components: list[LLMComponentStructuredItem] = Field(default_factory=list)


class LLMCropCaptureSchema(BaseModel):
    """Chain-of-thought ordered structured output contract for single-crop re-analysis."""

    model_config = ConfigDict(extra="ignore")

    ocr_text: str = Field(
        default="",
        description="Full line-by-line IC/part markings; for boards/modules only model/manufacturer/chip/version (no GPIO/power pin labels)",
    )
    suggested_name: str = Field(..., min_length=1)
    description: str = Field(default="")
    category_path: list[str] = Field(default_factory=lambda: ["Electronics"])
    attributes: ElectronicsAttributes = Field(default_factory=ElectronicsAttributes)
    category_slug: str | None = Field(default=None)
    suggested_category_en: str | None = Field(default=None)
    suggested_category_de: str | None = Field(default=None)
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)


class CropAnalyzeRequest(BaseModel):
    """Single bounding-box crop AI re-analysis payload for /items/capture/analyze-crop."""

    staged_image_url: str = Field(..., min_length=1, max_length=300)
    x: float = Field(default=0.0, ge=0.0, le=1.0)
    y: float = Field(default=0.0, ge=0.0, le=1.0)
    w: float = Field(default=1.0, gt=0.0, le=1.0)
    h: float = Field(default=1.0, gt=0.0, le=1.0)
    padding: float = Field(default=0.14, ge=0.0, le=0.5)
    rotation_deg: int = Field(default=0)
    prompt_hint: str = Field(default="", max_length=500)
    plugin_type: str = Field(default="electronics", max_length=40)

