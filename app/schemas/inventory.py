from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.models import (
    FillLevel,
    ItemPreviewMode,
    LocationHierarchyType,
    LocationType,
    RestockStatus,
    TransactionReason,
)


class VisualBBoxPayload(BaseModel):
    x: float = Field(..., ge=0.0, lt=1.0)
    y: float = Field(..., ge=0.0, lt=1.0)
    w: float = Field(..., gt=0.0, le=1.0)
    h: float = Field(..., gt=0.0, le=1.0)


class LocationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    parent_id: int | None = None
    description: str | None = None
    location_type: LocationType = LocationType.STANDARD
    hierarchy_type: LocationHierarchyType | None = None
    custom_type_label: str | None = Field(default=None, max_length=64)
    visual_bbox: VisualBBoxPayload | None = None


class LocationUpdate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    parent_id: int | None = None
    description: str | None = None
    location_type: LocationType | None = None
    hierarchy_type: LocationHierarchyType | None = None
    custom_type_label: str | None = Field(default=None, max_length=64)
    visual_bbox: VisualBBoxPayload | None = None
    clear_visual_bbox: bool = False


class LocationGridGenerateRequest(BaseModel):
    rows: int = Field(..., ge=1, le=20)
    cols: int = Field(..., ge=1, le=24)
    naming_style: str = Field(default="alpha", max_length=24)
    prefix: str | None = Field(default=None, max_length=60)
    child_hierarchy_type: LocationHierarchyType | None = None
    gap: float = Field(default=0.015, ge=0.0, le=0.1)


class CabinetBBoxBatchItem(BaseModel):
    child_id: int | None = None
    name: str | None = Field(default=None, max_length=120)
    hierarchy_type: LocationHierarchyType | None = None
    custom_type_label: str | None = Field(default=None, max_length=64)
    visual_bbox: VisualBBoxPayload | None = None


class CabinetBBoxBatchRequest(BaseModel):
    items: list[CabinetBBoxBatchItem] = Field(default_factory=list, max_length=400)
    clear_unlisted: bool = False


class CollectionAnnotationRequest(BaseModel):
    x: float = Field(..., ge=0.0, le=1.0)
    y: float = Field(..., ge=0.0, le=1.0)
    w: float = Field(..., gt=0.0, le=1.0)
    h: float = Field(..., gt=0.0, le=1.0)
    item_id: int
    label: str | None = Field(default=None, max_length=160)


class CategoryCreate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    name_en: str | None = Field(default=None, max_length=120)
    name_de: str | None = Field(default=None, max_length=120)
    slug: str | None = Field(default=None, max_length=160)
    parent_id: int | None = None
    plugin_type: str = "electronics"


class ItemCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    plugin_type: str = "electronics"
    category_id: int | None = None
    category_slug: str | None = None
    category_path: list[str] | None = None
    suggested_category_en: str | None = None
    suggested_category_de: str | None = None
    approve_new_category: bool = True
    unit: str = "pcs"
    min_quantity: float = Field(default=0.0, ge=0.0)
    storage_location_id: int | None = None
    initial_quantity: float = Field(default=1.0, ge=0.0)
    fill_level: FillLevel | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    staged_image_url: str | None = None
    crop_image_path: str | None = None
    preview_mode: ItemPreviewMode = ItemPreviewMode.FOOTPRINT
    bbox: list[float] | None = None
    ocr_text: str | None = None
    contribute_to_partlens: bool = True


class ItemUpdateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    category_id: int | None = None
    category_slug: str | None = None
    category_path: list[str] | None = None
    suggested_category_en: str | None = None
    suggested_category_de: str | None = None
    approve_new_category: bool = True
    unit: str = "pcs"
    min_quantity: float = Field(default=0.0, ge=0.0)
    attributes: dict[str, Any] = Field(default_factory=dict)
    preview_mode: ItemPreviewMode | None = None


class StockAdjustRequest(BaseModel):
    storage_location_id: int
    delta: float = 0.0
    set_quantity: float | None = Field(default=None, ge=0.0)
    fill_level: FillLevel | None = None
    reason: TransactionReason = TransactionReason.USAGE
    note: str | None = None


class RestockUpdateRequest(BaseModel):
    restock_status: RestockStatus
    restock_note: str | None = None


class RestockReceiveRequest(BaseModel):
    quantity: float = Field(..., gt=0.0)
    storage_location_id: int | None = None
    note: str | None = None


class CsvMappingConfirmRequest(BaseModel):
    token: str
    mapping: dict[str, str]
    default_location_id: int | None = None
