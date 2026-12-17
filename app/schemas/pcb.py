from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


SilkscreenMarkerKind = Literal[
    "pin",
    "power",
    "test_point",
    "revision",
    "jumper",
    "label",
]

VALID_SILKSCREEN_KINDS: tuple[str, ...] = (
    "pin",
    "power",
    "test_point",
    "revision",
    "jumper",
    "label",
)


def _clamp01(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, round(num, 4)))


def normalize_silkscreen_kind(raw: Any, label: str = "") -> SilkscreenMarkerKind:
    norm = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if norm in VALID_SILKSCREEN_KINDS:
        return norm  # type: ignore[return-value]
    up = (label or "").strip().upper()
    if any(tok in up for tok in ("GND", "3V3", "3.3V", "5V", "VCC", "VDD", "VIN", "VBAT")):
        return "power"
    if up.startswith("TP") or "TEST" in up:
        return "test_point"
    if "REV" in up or up.startswith("V1") or up.startswith("V2") or up.startswith("V3"):
        return "revision"
    if up.startswith(("JP", "J1", "J2", "BOOT", "RST", "EN")):
        return "pin"
    return "label"


DiagnosticStatus = Literal["untested", "ok", "warning", "fault"]
VALID_DIAGNOSTIC_STATUSES: tuple[str, ...] = ("untested", "ok", "warning", "fault")

BoxAnnotationKind = Literal["component", "test_point", "marker"]
VALID_BOX_KINDS: tuple[str, ...] = ("component", "test_point", "marker")


def normalize_diagnostic_status(raw: Any) -> DiagnosticStatus:
    norm = str(raw or "").strip().lower()
    if norm == "warn":
        return "warning"
    if norm in VALID_DIAGNOSTIC_STATUSES:
        return norm  # type: ignore[return-value]
    return "untested"


def normalize_box_kind(raw: Any, designator: str = "") -> BoxAnnotationKind:
    norm = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if norm in ("testpoint", "test_point", "tp", "probe"):
        return "test_point"
    if norm in ("marker", "manual", "note"):
        return "marker"
    if norm in VALID_BOX_KINDS:
        return norm  # type: ignore[return-value]
    up_des = (designator or "").strip().upper()
    if up_des.startswith("TP") or up_des.endswith(" PAD"):
        return "test_point"
    return "component"


class PcbNormalizedBox(BaseModel):
    """Normalized [0.0..1.0] bounding box on the PCB photo."""

    model_config = ConfigDict(extra="ignore")

    xmin: float = Field(default=0.1, ge=0.0, le=1.0)
    ymin: float = Field(default=0.1, ge=0.0, le=1.0)
    xmax: float = Field(default=0.3, ge=0.0, le=1.0)
    ymax: float = Field(default=0.3, ge=0.0, le=1.0)

    def normalized_dict(self) -> dict[str, float]:
        x0 = _clamp01(self.xmin, 0.1)
        y0 = _clamp01(self.ymin, 0.1)
        x1 = _clamp01(self.xmax, min(1.0, x0 + 0.06))
        y1 = _clamp01(self.ymax, min(1.0, y0 + 0.06))
        if x1 <= x0 + 0.003:
            x1 = min(1.0, x0 + 0.025)
            if x1 <= x0 + 0.003:
                x0 = max(0.0, x1 - 0.025)
        if y1 <= y0 + 0.003:
            y1 = min(1.0, y0 + 0.025)
            if y1 <= y0 + 0.003:
                y0 = max(0.0, y1 - 0.025)
        return {
            "xmin": round(x0, 4),
            "ymin": round(y0, 4),
            "xmax": round(x1, 4),
            "ymax": round(y1, 4),
        }


class PcbVisionComponentItem(BaseModel):
    """Chain-of-thought ordered Structured Output item for onboard PCB components."""

    model_config = ConfigDict(extra="ignore")

    ocr_text: str = Field(default="")
    designator: str = Field(default="U1")
    part_name: str = Field(default="Component")
    mpn: str | None = None
    package: str = Field(default="")
    value: str | None = None
    role: str = Field(default="Onboard Component")
    component_class: str = Field(default="ic")
    ymin: float = Field(default=0.1)
    xmin: float = Field(default=0.1)
    ymax: float = Field(default=0.25)
    xmax: float = Field(default=0.25)
    confidence: float = Field(default=0.9)


class PcbVisionSilkscreenItem(BaseModel):
    """Structured Output item for PCB silkscreen / pinout / test-point / revision markings."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., min_length=1)
    kind: str = Field(default="pin")
    ymin: float = Field(default=0.1)
    xmin: float = Field(default=0.1)
    ymax: float = Field(default=0.16)
    xmax: float = Field(default=0.18)

    @field_validator("label", mode="before")
    @classmethod
    def _strip_label(cls, val: Any) -> str:
        return str(val or "").strip()[:64] or "MARK"


class PcbVisionAnalysisSchema(BaseModel):
    """Pydantic Structured Output root contract for Vision-LLM PCB inspection."""

    model_config = ConfigDict(extra="ignore")

    board_title: str = Field(default="Custom PCB Assembly")
    board_revision: str | None = None
    board_summary: str = Field(default="")
    components: list[PcbVisionComponentItem] = Field(default_factory=list)
    silkscreen_markers: list[PcbVisionSilkscreenItem] = Field(default_factory=list)


class PcbTracePoint(BaseModel):
    model_config = ConfigDict(extra="ignore")

    x: float = Field(default=0.5, ge=0.0, le=1.0)
    y: float = Field(default=0.5, ge=0.0, le=1.0)
    pin_label: str = Field(default="", max_length=64)


class PcbTraceOverlay(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(default="trace-1", max_length=64)
    net_label: str = Field(default="NET_1", max_length=120)
    color: str = Field(default="#22d3ee", max_length=24)
    points: list[PcbTracePoint] = Field(default_factory=list)
    notes: str = Field(default="", max_length=500)
    visible: bool = Field(default=True)


class PcbAnalysisSaveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="Untitled PCB Analysis", max_length=200)
    board_revision: str | None = Field(default=None, max_length=80)
    board_summary: str | None = Field(default=None, max_length=2000)
    project_id: int | None = None
    item_id: int | None = None
    image_path: str | None = Field(default=None, max_length=512)
    components: list[dict[str, Any]] = Field(default_factory=list)
    silkscreen_markers: list[dict[str, Any]] = Field(default_factory=list)
    trace_overlays: list[PcbTraceOverlay] = Field(default_factory=list)
    notes_md: str | None = Field(default=None, max_length=20000)
    analysis_source: str = Field(default="vision_llm", max_length=32)
    viewport_state: dict[str, Any] | None = None


class PcbRoiRect(BaseModel):
    """Normalized [0.0..1.0] viewport region-of-interest on the full PCB image."""

    model_config = ConfigDict(extra="ignore")

    x: float = Field(default=0.0, ge=0.0, le=1.0)
    y: float = Field(default=0.0, ge=0.0, le=1.0)
    w: float = Field(default=1.0, gt=0.0, le=1.0)
    h: float = Field(default=1.0, gt=0.0, le=1.0)

    def normalized_roi(self) -> dict[str, float]:
        rx = _clamp01(self.x, 0.0)
        ry = _clamp01(self.y, 0.0)
        rx = min(rx, 0.96)
        ry = min(ry, 0.96)
        rw = max(0.04, min(1.0 - rx, _clamp01(self.w, 0.5)))
        rh = max(0.04, min(1.0 - ry, _clamp01(self.h, 0.5)))
        return {
            "x": round(rx, 4),
            "y": round(ry, 4),
            "w": round(rw, 4),
            "h": round(rh, 4),
        }


class PcbRegionAnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    analysis_id: int | None = None
    image_path: str | None = Field(default=None, max_length=512)
    image_data_url: str | None = None
    crop_data_url: str | None = None
    roi: PcbRoiRect = Field(default_factory=PcbRoiRect)
    board_query: str = Field(default="", max_length=500)
    existing_components: list[dict[str, Any]] | None = None
    existing_silkscreen_markers: list[dict[str, Any]] | None = None


class PcbSessionViewportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    analysis_id: int | None = None
    viewport_state: dict[str, Any] = Field(default_factory=dict)


class PcbAddToInventoryRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    analysis_id: int | None = None
    component_id: str | None = None
    part_name: str = Field(..., min_length=1, max_length=200)
    mpn: str | None = Field(default=None, max_length=120)
    package: str | None = Field(default=None, max_length=120)
    value: str | None = Field(default=None, max_length=120)
    role: str | None = Field(default=None, max_length=500)
    ocr_text: str | None = Field(default=None, max_length=500)
    image_path: str | None = Field(default=None, max_length=512)
    bbox: dict[str, float] | None = None
    quantity: float = Field(default=1.0, ge=0.0)
    storage_location_id: int | None = None


class PcbAddToBomRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    project_id: int
    item_id: int | None = None
    create_if_missing: bool = Field(default=True)
    part_name: str = Field(default="", max_length=200)
    mpn: str | None = Field(default=None, max_length=120)
    package: str | None = Field(default=None, max_length=120)
    value: str | None = Field(default=None, max_length=120)
    designator: str = Field(default="", max_length=80)
    required_quantity: float = Field(default=1.0, gt=0.0)


class PcbCsvExportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="PCB_Analysis", max_length=200)
    board_revision: str | None = None
    components: list[dict[str, Any]] = Field(default_factory=list)
