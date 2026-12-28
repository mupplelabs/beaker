from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from sqlalchemy import Column, Enum as SAEnum, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.user import PasswordResetToken, User


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(value: datetime | str | None) -> str:
    """Return an unambiguous ISO-8601 UTC string ending with 'Z' (or '' if None)."""
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ""
        try:
            normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            value = datetime.fromisoformat(normalized)
        except ValueError:
            return raw
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


class RestockStatus(str, Enum):
    OK = "OK"
    NEEDED = "NEEDED"
    ORDERED = "ORDERED"


class FillLevel(str, Enum):
    FULL = "FULL"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    EMPTY = "EMPTY"


class TransactionReason(str, Enum):
    USAGE = "usage"
    RESTOCK = "restock"
    INVENTORY = "inventory"
    PROJECT_CHECKOUT = "project_checkout"


class ProjectStatus(str, Enum):
    PLANNING = "planning"
    ACTIVE = "active"
    COMPLETED = "completed"


class ProjectTaskStatus(str, Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class ProjectTaskPriority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ExportStatus(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class LocationType(str, Enum):
    STANDARD = "STANDARD"
    COLLECTION = "COLLECTION"


class LocationHierarchyType(str, Enum):
    ROOM = "room"
    CABINET = "cabinet"
    SHELF = "shelf"
    DRAWER = "drawer"
    BIN = "bin"
    COMPARTMENT = "compartment"
    COLLECTION = "collection"


class ItemPreviewMode(str, Enum):
    FOOTPRINT = "FOOTPRINT"
    CROP = "CROP"
    UPLOAD = "UPLOAD"


class WikiPageType(str, Enum):
    GENERAL = "general"
    CIRCUIT_NOTE = "circuit_note"
    REPAIR_LOG = "repair_log"
    GUIDE = "guide"
    REFERENCE = "reference"


class WikiTargetType(str, Enum):
    WIKI = "wiki"
    ITEM = "item"
    PROJECT = "project"
    LOCATION = "location"


class Role(SQLModel, table=True):
    __tablename__ = "roles"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True, max_length=64)
    description: str = Field(default="", max_length=255)
    permissions: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    allowed_plugin_types: list[str] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )


class StorageLocation(SQLModel, table=True):
    __tablename__ = "storage_locations"

    id: int | None = Field(default=None, primary_key=True)
    parent_id: int | None = Field(default=None, foreign_key="storage_locations.id", index=True)
    name: str = Field(index=True, max_length=120)
    code: str | None = Field(default=None, unique=True, index=True, max_length=64)
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    image_path: str | None = Field(default=None, max_length=512)
    location_type: LocationType = Field(default=LocationType.STANDARD, index=True)
    hierarchy_type: LocationHierarchyType = Field(
        default=LocationHierarchyType.CABINET,
        sa_column=Column(
            SAEnum(
                LocationHierarchyType,
                values_callable=lambda enum_cls: [member.value for member in enum_cls],
                native_enum=False,
                length=24,
            ),
            nullable=False,
            index=True,
            default=LocationHierarchyType.CABINET,
        ),
    )
    custom_type_label: str | None = Field(default=None, max_length=64)
    collection_annotations: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    visual_bbox: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    hardware_config: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    created_at: datetime = Field(default_factory=utcnow)


class Category(SQLModel, table=True):
    __tablename__ = "categories"

    id: int | None = Field(default=None, primary_key=True)
    parent_id: int | None = Field(default=None, foreign_key="categories.id", index=True)
    slug: str = Field(index=True, unique=True, max_length=160)
    plugin_type: str = Field(default="electronics", index=True, max_length=64)
    name_en: str = Field(default="", index=True, max_length=120)
    name_de: str | None = Field(default=None, max_length=120)
    aliases: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    is_system: bool = Field(default=False)

    def display_name(self, locale: str = "en") -> str:
        norm = (locale or "en").strip().lower()
        en = (self.name_en or "").strip()
        de = (self.name_de or "").strip()
        if norm.startswith("de"):
            return de or en
        return en or de

    @property
    def name(self) -> str:
        return self.display_name("en")

    @property
    def has_missing_translation(self) -> bool:
        return not bool((self.name_en or "").strip() and (self.name_de or "").strip())


class Item(SQLModel, table=True):
    __tablename__ = "items"

    id: int | None = Field(default=None, primary_key=True)
    plugin_type: str = Field(default="electronics", index=True, max_length=64)
    code: str | None = Field(default=None, unique=True, index=True, max_length=64)
    name: str = Field(index=True, max_length=200)
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    category_id: int | None = Field(default=None, foreign_key="categories.id", index=True)
    unit: str = Field(default="pcs", max_length=24)
    min_quantity: float = Field(default=0.0)
    unassigned_quantity: float = Field(default=0.0)
    restock_status: RestockStatus = Field(default=RestockStatus.OK, index=True)
    restock_note: str | None = Field(default=None, max_length=512)
    attributes: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    image_path: str | None = Field(default=None, max_length=512)
    crop_image_path: str | None = Field(default=None, max_length=512)
    preview_mode: ItemPreviewMode = Field(default=ItemPreviewMode.FOOTPRINT)
    attachments: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    lent_to_user_id: int | None = Field(default=None, foreign_key="users.id")
    deleted_at: datetime | None = Field(default=None, index=True)
    deleted_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ItemStock(SQLModel, table=True):
    __tablename__ = "item_stocks"
    __table_args__ = (
        UniqueConstraint("item_id", "storage_location_id", name="uq_item_location_stock"),
    )

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    storage_location_id: int = Field(foreign_key="storage_locations.id", index=True)
    quantity: float = Field(default=0.0)
    fill_level: FillLevel | None = Field(default=None)
    updated_at: datetime = Field(default_factory=utcnow)


class StockTransaction(SQLModel, table=True):
    __tablename__ = "stock_transactions"

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    storage_location_id: int = Field(foreign_key="storage_locations.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    delta: float = Field(default=0.0)
    reason: TransactionReason = Field(default=TransactionReason.USAGE)
    note: str | None = Field(default=None, max_length=255)
    timestamp: datetime = Field(default_factory=utcnow, index=True)


class Project(SQLModel, table=True):
    __tablename__ = "projects"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, max_length=160)
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owner_user_id: int = Field(foreign_key="users.id", index=True)
    visibility: str = Field(default="private", max_length=16, index=True)
    status: ProjectStatus = Field(default=ProjectStatus.PLANNING)
    created_at: datetime = Field(default_factory=utcnow)


class ProjectCollaborator(SQLModel, table=True):
    __tablename__ = "project_collaborators"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_project_collaborator"),
    )

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    role: str = Field(default="editor", max_length=32)
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def access_level(self) -> Literal["editor", "viewer"]:
        return "viewer" if (self.role or "").strip().lower() == "viewer" else "editor"


class ProjectBomItem(SQLModel, table=True):
    __tablename__ = "project_bom_items"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    required_quantity: float = Field(default=1.0)
    notes: str | None = Field(default=None, max_length=255)


class PartLensExportQueue(SQLModel, table=True):
    __tablename__ = "partlens_export_queue"

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    image_path: str | None = Field(default=None, max_length=512)
    payload_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    status: ExportStatus = Field(default=ExportStatus.PENDING, index=True)
    retry_count: int = Field(default=0)
    created_at: datetime = Field(default_factory=utcnow)


class AmsEventQueue(SQLModel, table=True):
    __tablename__ = "ams_event_queue"

    id: int | None = Field(default=None, primary_key=True)
    printer_id: str = Field(index=True, max_length=120)
    slot_index: int = Field(index=True)
    last_printer_id: str | None = Field(default=None, max_length=120)
    last_slot_index: int | None = Field(default=None)
    rfid_uid: str | None = Field(default=None, index=True, max_length=120)
    material: str | None = Field(default=None, max_length=80)
    material_label: str | None = Field(default=None, max_length=160)
    color_hex: str | None = Field(default=None, max_length=32)
    color_name: str | None = Field(default=None, max_length=120)
    vendor: str | None = Field(default=None, max_length=120)
    event_type: str = Field(default="unknown_spool", index=True, max_length=32)
    status: str = Field(default="pending", index=True, max_length=32)
    matched_item_id: int | None = Field(default=None, foreign_key="items.id", index=True)
    seen_count: int = Field(default=1)
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow, index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    accumulated_consumed_g: float = Field(default=0.0)
    metadata_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))


class SystemSetting(SQLModel, table=True):
    __tablename__ = "system_settings"

    key: str = Field(primary_key=True, max_length=120)
    value_json: Any = Field(sa_column=Column(JSON, nullable=False))
    is_secret: bool = Field(default=False)
    updated_by_user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    updated_at: datetime = Field(default_factory=utcnow)


class AiUsageLog(SQLModel, table=True):
    __tablename__ = "ai_usage_logs"

    id: int | None = Field(default=None, primary_key=True)
    job_id: str | None = Field(default=None, index=True, max_length=64)
    provider: str = Field(index=True, max_length=64)
    model: str = Field(max_length=160)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    duration_ms: int = Field(default=0)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class WikiCategory(SQLModel, table=True):
    __tablename__ = "wiki_categories"

    slug: str = Field(primary_key=True, max_length=64)
    name_de: str = Field(max_length=120)
    name_en: str = Field(max_length=120)
    is_system: bool = Field(default=False)
    sort_order: int = Field(default=100, index=True)
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id", index=True)

    def display_name(self, locale: str = "en") -> str:
        norm = (locale or "en").strip().lower()
        de = (self.name_de or "").strip()
        en = (self.name_en or "").strip()
        if norm.startswith("de"):
            return de or en or self.slug
        return en or de or self.slug


class WikiPage(SQLModel, table=True):
    __tablename__ = "wiki_pages"

    slug: str = Field(primary_key=True, max_length=160)
    title: str = Field(index=True, max_length=240)
    page_type: str = Field(default=WikiPageType.GENERAL.value, index=True, max_length=64)
    owner_user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    visibility: str = Field(default="public", max_length=16, index=True)
    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    linked_item_ids: list[int] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    linked_project_ids: list[int] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    linked_location_ids: list[int] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    sources: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    file_mtime_ns: int = Field(default=0)
    is_stale: bool = Field(default=False, index=True)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class WikiCollaborator(SQLModel, table=True):
    __tablename__ = "wiki_collaborators"
    __table_args__ = (
        UniqueConstraint("wiki_page_id", "user_id", name="uq_wiki_collaborator"),
    )

    id: int | None = Field(default=None, primary_key=True)
    wiki_page_id: str = Field(foreign_key="wiki_pages.slug", index=True, max_length=160)
    user_id: int = Field(foreign_key="users.id", index=True)
    access_level: str = Field(default="editor", max_length=16)
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def normalized_access_level(self) -> Literal["editor", "viewer"]:
        return "viewer" if (self.access_level or "").strip().lower() == "viewer" else "editor"


class WikiLink(SQLModel, table=True):
    __tablename__ = "wiki_links"

    id: int | None = Field(default=None, primary_key=True)
    source_slug: str = Field(foreign_key="wiki_pages.slug", index=True, max_length=160)
    target_type: str = Field(index=True, max_length=24)
    target_id: str = Field(index=True, max_length=160)


class PcbAnalysis(SQLModel, table=True):
    __tablename__ = "pcb_analyses"

    id: int | None = Field(default=None, primary_key=True)
    title: str = Field(default="Untitled PCB Analysis", index=True, max_length=200)
    board_revision: str | None = Field(default=None, max_length=80)
    board_summary: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owner_user_id: int = Field(foreign_key="users.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="projects.id", index=True)
    item_id: int | None = Field(default=None, foreign_key="items.id", index=True)
    image_path: str | None = Field(default=None, max_length=512)
    components_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    silkscreen_markers_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    trace_overlays_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    notes_md: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    analysis_source: str = Field(default="vision_llm", max_length=32)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)


class ProjectAsset(SQLModel, table=True):
    __tablename__ = "project_assets"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    asset_kind: str = Field(default="file", index=True, max_length=32)
    title: str = Field(max_length=200)
    caption: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    filename: str = Field(max_length=255)
    stored_rel_path: str = Field(max_length=512)
    mime_type: str = Field(default="application/octet-stream", max_length=120)
    size_bytes: int = Field(default=0)
    is_pinned: bool = Field(default=False, index=True)
    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    sort_order: int = Field(default=100, index=True)
    uploaded_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectLink(SQLModel, table=True):
    __tablename__ = "project_links"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    title: str = Field(max_length=200)
    url: str = Field(max_length=1024)
    category: str = Field(default="reference", index=True, max_length=32)
    description: str | None = Field(default=None, max_length=500)
    pcb_analysis_id: int | None = Field(default=None, foreign_key="pcb_analyses.id", index=True)
    is_pinned: bool = Field(default=False, index=True)
    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    sort_order: int = Field(default=100, index=True)
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow)


class ProjectMoodboardNote(SQLModel, table=True):
    __tablename__ = "project_moodboard_notes"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    note_kind: str = Field(default="sticky_note", index=True, max_length=32)
    title: str = Field(default="", max_length=200)
    body: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    swatches_json: list[dict[str, str]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    tags: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    is_pinned: bool = Field(default=False, index=True)
    sort_order: int = Field(default=100, index=True)
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectSnapshot(SQLModel, table=True):
    __tablename__ = "project_snapshots"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    version_tag: str = Field(max_length=64, index=True)
    notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    bom_snapshot_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    assets_snapshot_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectTask(SQLModel, table=True):
    __tablename__ = "project_tasks"

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="projects.id", index=True)
    bom_item_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("project_bom_items.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    title: str = Field(max_length=200)
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    status: ProjectTaskStatus = Field(default=ProjectTaskStatus.TODO, index=True)
    priority: ProjectTaskPriority = Field(default=ProjectTaskPriority.MEDIUM, index=True)
    milestone: str | None = Field(default=None, max_length=120, index=True)
    due_date: datetime | None = Field(default=None, index=True)
    assignee_user_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    sort_order: int = Field(default=100, index=True)
    created_by_user_id: int | None = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=utcnow, index=True)
    completed_at: datetime | None = Field(default=None, index=True)
    overdue_notified_at: datetime | None = Field(default=None)


class AssistantThread(SQLModel, table=True):
    __tablename__ = "assistant_threads"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
    )
    title: str = Field(default="Neuer Chat", max_length=120)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class AssistantMessage(SQLModel, table=True):
    __tablename__ = "assistant_messages"

    id: int | None = Field(default=None, primary_key=True)
    thread_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("assistant_threads.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
    )
    user_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
    )
    role: str = Field(max_length=24, index=True)
    content: str = Field(default="", sa_column=Column(Text, nullable=False))
    tool_calls_json: dict[str, Any] | list[Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    created_at: datetime = Field(default_factory=utcnow, index=True)


class AuditLog(SQLModel, table=True):
    __tablename__ = "audit_logs"

    id: int | None = Field(default=None, primary_key=True)
    entity_type: str = Field(default="item", max_length=64, index=True)
    entity_id: int = Field(index=True)
    entity_label: str = Field(default="", max_length=255)
    plugin_type: str | None = Field(default=None, max_length=64, index=True)
    action: str = Field(max_length=32, index=True)
    user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    snapshot_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    reason: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, index=True)


class FilamentCatalogCache(SQLModel, table=True):
    """Local SQLite cache for Open Filament Database EAN/spool records."""

    __tablename__ = "filament_catalog_cache"

    id: int | None = Field(default=None, primary_key=True)
    ean: str = Field(max_length=32, unique=True, index=True)
    source: str = Field(default="openfilamentdb", max_length=32, index=True)
    brand: str | None = Field(default=None, max_length=120, index=True)
    material: str | None = Field(default=None, max_length=32, index=True)
    color_name: str | None = Field(default=None, max_length=120)
    color_hex: str | None = Field(default=None, max_length=16)
    diameter_mm: float | None = Field(default=None)
    tare_weight_g: float | None = Field(default=None)
    net_weight_g: float | None = Field(default=None)
    temp_nozzle: str | None = Field(default=None, max_length=32)
    temp_bed: str | None = Field(default=None, max_length=32)
    dataset_version: str | None = Field(default=None, max_length=64, index=True)
    dataset_generated_at: str | None = Field(default=None, max_length=64)
    raw_json: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class McpServer(SQLModel, table=True):
    """Configured remote MCP server (streamable_http or sse only; no stdio)."""

    __tablename__ = "mcp_servers"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=120)
    slug: str = Field(max_length=80, unique=True, index=True)
    enabled: bool = Field(default=True, index=True)
    transport: str = Field(default="streamable_http", max_length=32)
    url: str = Field(max_length=500)
    verify_ssl: bool = Field(default=True)
    headers_json: dict[str, str] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    require_confirmation: bool = Field(default=True)
    min_permission: str = Field(default="item:read", max_length=64)
    cached_tools_json: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    last_status: str = Field(default="disabled", max_length=32)
    last_error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    last_checked_at: datetime | None = Field(default=None)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class BambuPrinter(SQLModel, table=True):
    """Configured Bambu Lab printer for sequential AMS/RFID polling (#28, #17)."""

    __tablename__ = "bambu_printers"

    id: int | None = Field(default=None, primary_key=True)
    printer_id: str = Field(max_length=80, unique=True, index=True)
    name: str = Field(max_length=120)
    nickname: str | None = Field(default=None, max_length=120)
    host: str = Field(max_length=180)
    port: int = Field(default=8883)
    tls: bool = Field(default=True)
    serial_number: str = Field(max_length=80, index=True)
    access_code: str = Field(default="", max_length=128)
    enabled: bool = Field(default=True, index=True)
    last_synced_at: datetime | None = Field(default=None)
    last_status: str | None = Field(default=None, max_length=32)
    last_error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class ItemRating(SQLModel, table=True):
    """Per-user community rating for an inventory item (#63)."""

    __tablename__ = "item_ratings"
    __table_args__ = (
        UniqueConstraint("item_id", "user_id", name="uq_item_ratings_item_user"),
    )

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    score: int = Field(ge=1, le=10)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class ItemEvent(SQLModel, table=True):
    """Generic lifecycle / timeline event for an inventory item (#67)."""

    __tablename__ = "item_events"

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="items.id", index=True)
    actor_user_id: int | None = Field(default=None, foreign_key="users.id", index=True)
    event_type: str = Field(max_length=32, index=True)
    summary: str = Field(max_length=255)
    details: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    created_at: datetime = Field(default_factory=utcnow, index=True)
