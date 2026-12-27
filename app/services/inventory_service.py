from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AmsEventQueue,
    AuditLog,
    Category,
    FillLevel,
    Item,
    ItemEvent,
    ItemPreviewMode,
    ItemStock,
    LocationHierarchyType,
    LocationType,
    PartLensExportQueue,
    PcbAnalysis,
    ProjectBomItem,
    RestockStatus,
    StockTransaction,
    StorageLocation,
    TransactionReason,
    User,
    utcnow,
)
from app.schemas.llm import ElectronicsAttributes
from app.services.category_resolver_service import CategoryResolverService
from app.services.item_event_service import ItemEventService
from app.services.plugin_service import get_plugin_loader_service
from app.services.qr_service import QrService


class LocationHasStockError(ValueError):
    """Raised when attempting to delete a StorageLocation that still holds ItemStock entries or sub-locations."""

    def __init__(
        self,
        location_id: int,
        location_name: str,
        stock_count: int,
        total_quantity: float,
        child_count: int = 0,
        descendant_stock_count: int = 0,
    ) -> None:
        self.location_id = location_id
        self.location_name = location_name
        self.stock_count = stock_count
        self.total_quantity = total_quantity
        self.child_count = child_count
        self.descendant_stock_count = descendant_stock_count
        reasons: list[str] = []
        if stock_count > 0:
            reasons.append(f"{stock_count} item stock record(s) ({total_quantity:g} total units)")
        if child_count > 0:
            reasons.append(f"{child_count} sub-location(s)")
        detail_str = " and ".join(reasons) if reasons else "active dependencies"
        super().__init__(
            f"Location '{location_name}' still holds {detail_str}. Confirm deletion to proceed safely."
        )


@dataclass
class ParsedSearchQuery:
    raw: str = ""
    free_terms: list[str] = field(default_factory=list)
    class_filters: list[str] = field(default_factory=list)
    type_filters: list[str] = field(default_factory=list)
    loc_ids: list[int] = field(default_factory=list)
    loc_terms: list[str] = field(default_factory=list)
    rating_min: float | None = None
    rating_unrated: bool = False


_DOMAIN_TYPE_ALIASES: dict[str, str] = {
    "electronics": "electronics",
    "electronic": "electronics",
    "elec": "electronics",
    "elektronik": "electronics",
    "filament": "filament",
    "filaments": "filament",
    "spool": "filament",
    "fasteners": "fasteners",
    "fastener": "fasteners",
    "hardware": "fasteners",
    "eisenwaren": "fasteners",
    "literature": "literature",
    "book": "literature",
    "books": "literature",
    "literatur": "literature",
}

_CLASS_SYNONYMS: dict[str, tuple[str, ...]] = {
    "ic": (
        "integrated circuit",
        "integrierte schaltkreise",
        "logic ic",
        "logik-ic",
        "op-amp",
        "timer",
        "dip-",
        "soic-",
        "ssop-",
        "tssop-",
        "qfp-",
        "qfn-",
        "ne555",
        "lm358",
        "cd40",
        "74hc",
        "sn74",
        "mc14",
    ),
    "mcu": (
        "microcontroller",
        "mikrocontroller",
        "mcu",
        "esp32",
        "stm32",
        "atmega",
        "attiny",
        "rp2040",
    ),
    "board": (
        "board",
        "devkit",
        "arduino",
        "nodemcu",
        "breakout",
        "raspberry",
        "module",
        "modul",
        "esp32-wroom",
    ),
    "module": (
        "board",
        "devkit",
        "arduino",
        "nodemcu",
        "breakout",
        "module",
        "modul",
    ),
    "resistor": (
        "resistor",
        "widerstand",
        "widerstände",
        "resistor_smd",
        "resistor_tht",
        "kohm",
        "kω",
        "ohm",
    ),
    "capacitor": (
        "capacitor",
        "kondensator",
        "capacitor_smd",
        "capacitor_tht",
        "mlcc",
        "elko",
    ),
    "transistor": (
        "transistor",
        "mosfet",
        "bjt",
        "sot-23",
        "to-220",
        "to-92",
    ),
    "diode": ("diode", "dioden", "1n4", "schottky", "zener"),
    "led": ("led", "leds", "leuchtdiode"),
    "connector": ("connector", "steckverbinder", "pinheader", "header", "jst", "terminal"),
    "inductor": ("inductor", "spule", "drossel", "ferrite"),
    "relay": ("relay", "relais"),
    "switch": ("switch", "taster", "schalter", "button"),
    "display": ("display", "oled", "lcd", "tft", "segment"),
}


@dataclass
class StockRowView:
    stock: ItemStock
    item: Item
    location: StorageLocation
    location_breadcrumb: str
    category_path: str
    total_quantity: float


@dataclass
class ItemSummaryView:
    item: Item
    category_path: str
    total_quantity: float
    stocks: list[tuple[ItemStock, StorageLocation, str]]
    is_low_stock: bool
    unassigned_quantity: float = 0.0

    @property
    def primary_fill_level(self) -> FillLevel | None:
        if self.stocks:
            for st, _, _ in self.stocks:
                if st.fill_level is not None:
                    return st.fill_level
            return self.stocks[0][0].fill_level
        raw_attr_fill = str((self.item.attributes or {}).get("fill_level") or "").strip().upper()
        if raw_attr_fill in ("FULL", "MEDIUM", "LOW", "EMPTY"):
            return FillLevel(raw_attr_fill)
        return None

    @property
    def footprint_image_url(self) -> str | None:
        from app.services.footprint_service import get_footprint_service

        attrs = self.item.attributes or {}
        fp_query = attrs.get("footprint") or attrs.get("package")
        if not fp_query:
            return None
        resolved = get_footprint_service().resolve_one(str(fp_query))
        return str(resolved["image_url"]) if (resolved and resolved.get("image_url")) else None

    @property
    def effective_thumb_url(self) -> str | None:
        mode = self.item.preview_mode or ItemPreviewMode.FOOTPRINT
        fp_url = self.footprint_image_url
        crop_url = self.item.crop_image_path
        full_url = self.item.image_path

        if mode == ItemPreviewMode.CROP:
            return crop_url or full_url or fp_url
        if mode == ItemPreviewMode.UPLOAD:
            return full_url or crop_url or fp_url
        return fp_url or crop_url or full_url

    @property
    def thumb_is_footprint(self) -> bool:
        chosen = (self.effective_thumb_url or "").strip().lower()
        if not chosen:
            return False
        return chosen.endswith(".svg") or "/api/footprints/image" in chosen


@dataclass
class CategoryStatView:
    category: Category
    path_str: str
    item_count: int
    child_count: int
    path_en_str: str = ""
    path_de_str: str = ""
    display_name: str = ""
    missing_translation: bool = False
    missing_lang: str | None = None


class InventoryService:
    """Core repository/service layer for locations, categories, items, and stock."""

    # ------------------------------------------------------------------
    # Storage Locations
    # ------------------------------------------------------------------
    @staticmethod
    async def list_locations(session: AsyncSession) -> list[StorageLocation]:
        stmt = select(StorageLocation).order_by(StorageLocation.name, StorageLocation.id)
        all_locs = list((await session.execute(stmt)).scalars().all())
        if len(all_locs) <= 1:
            return all_locs

        def _natural_name_key(loc: StorageLocation) -> tuple[Any, ...]:
            parts = re.split(r"(\d+)", (loc.name or "").strip().lower())
            key_parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)
            return (key_parts, loc.id or 0)

        by_id = {loc.id: loc for loc in all_locs if loc.id is not None}
        children_map: dict[int, list[StorageLocation]] = {}
        for loc in all_locs:
            if loc.parent_id is not None and loc.parent_id in by_id and loc.parent_id != loc.id:
                children_map.setdefault(loc.parent_id, []).append(loc)

        ordered: list[StorageLocation] = []
        visited: set[int] = set()

        def _dfs(node: StorageLocation) -> None:
            if node.id is None or node.id in visited:
                return
            visited.add(node.id)
            ordered.append(node)
            for child in sorted(children_map.get(node.id, []), key=_natural_name_key):
                _dfs(child)

        roots = [
            loc
            for loc in all_locs
            if loc.parent_id is None or loc.parent_id not in by_id or loc.parent_id == loc.id
        ]
        for root in sorted(roots, key=_natural_name_key):
            _dfs(root)
        for loc in sorted(all_locs, key=_natural_name_key):
            if loc.id is not None and loc.id not in visited:
                _dfs(loc)
        return ordered

    @staticmethod
    async def get_location(session: AsyncSession, location_id: int) -> StorageLocation | None:
        return await session.get(StorageLocation, location_id)

    @staticmethod
    async def get_location_by_code(session: AsyncSession, code: str) -> StorageLocation | None:
        stmt = select(StorageLocation).where(func.upper(StorageLocation.code) == code.strip().upper())
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def build_location_breadcrumbs(cls, session: AsyncSession) -> dict[int, str]:
        locs = await cls.list_locations(session)
        by_id = {loc.id: loc for loc in locs if loc.id is not None}
        crumbs: dict[int, str] = {}
        for loc_id in by_id:
            parts: list[str] = []
            visited: set[int] = set()
            curr = by_id.get(loc_id)
            while curr is not None and curr.id is not None and curr.id not in visited:
                visited.add(curr.id)
                parts.append(curr.name)
                curr = by_id.get(curr.parent_id) if curr.parent_id else None
            crumbs[loc_id] = " › ".join(reversed(parts))
        return crumbs

    @classmethod
    def resolve_location_spotlight(
        cls,
        by_id: dict[int, StorageLocation],
        loc: StorageLocation | None,
        *,
        item_id: int | None = None,
    ) -> dict[str, Any] | None:
        if loc is None or loc.id is None:
            return None

        if loc.visual_bbox and loc.parent_id is not None:
            parent = by_id.get(loc.parent_id)
            if parent is not None and parent.image_path:
                try:
                    bbox = cls.normalize_visual_bbox(loc.visual_bbox)
                except ValueError:
                    bbox = None
                if bbox is not None:
                    hw = loc.hardware_config or {}
                    p_hw = parent.hardware_config or {}
                    return {
                        "location_id": loc.id,
                        "location_name": loc.name,
                        "location_code": loc.code or f"BKR:LOC:{loc.id}",
                        "parent_id": parent.id,
                        "parent_name": parent.name,
                        "parent_code": parent.code or f"BKR:LOC:{parent.id}",
                        "image_path": parent.image_path,
                        "bbox": bbox,
                        "led_color": hw.get("color") or p_hw.get("color") or "#00e5ff",
                        "pbl_mapped": bool(hw.get("box") or hw.get("leds")),
                    }

        if item_id is not None and loc.image_path and loc.collection_annotations:
            for ann in loc.collection_annotations:
                if int(ann.get("item_id") or 0) == int(item_id):
                    try:
                        bbox = cls.normalize_visual_bbox(ann)
                    except ValueError:
                        bbox = None
                    if bbox is not None:
                        hw = loc.hardware_config or {}
                        return {
                            "location_id": loc.id,
                            "location_name": str(ann.get("label") or loc.name),
                            "location_code": loc.code or f"BKR:LOC:{loc.id}",
                            "parent_id": loc.id,
                            "parent_name": loc.name,
                            "parent_code": loc.code or f"BKR:LOC:{loc.id}",
                            "image_path": loc.image_path,
                            "bbox": bbox,
                            "led_color": hw.get("color") or "#00e5ff",
                            "pbl_mapped": bool(hw.get("box") or hw.get("leds")),
                        }
        return None

    @staticmethod
    def normalize_visual_bbox(raw_bbox: dict[str, Any] | Any | None) -> dict[str, float] | None:
        if raw_bbox is None:
            return None
        if hasattr(raw_bbox, "model_dump"):
            data = raw_bbox.model_dump()
        elif isinstance(raw_bbox, dict):
            data = raw_bbox
        else:
            raise ValueError("visual_bbox must be a JSON object with x, y, w, h.")

        try:
            x = float(data["x"])
            y = float(data["y"])
            w = float(data["w"])
            h = float(data["h"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("visual_bbox requires numeric x, y, w, h coordinates.") from exc

        if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0):
            raise ValueError("visual_bbox x and y must be between 0.0 and < 1.0.")
        if not (0.0 < w <= 1.0 and 0.0 < h <= 1.0):
            raise ValueError("visual_bbox w and h must be within (0.0, 1.0].")

        clamped_w = min(w, 1.0 - x)
        clamped_h = min(h, 1.0 - y)
        if clamped_w < 0.004 or clamped_h < 0.004:
            raise ValueError("visual_bbox region is too small (minimum 0.4% width and height).")

        return {
            "x": round(x, 4),
            "y": round(y, 4),
            "w": round(clamped_w, 4),
            "h": round(clamped_h, 4),
        }

    @staticmethod
    def coerce_hierarchy_type(value: LocationHierarchyType | str | None) -> LocationHierarchyType | None:
        if value is None:
            return None
        if isinstance(value, LocationHierarchyType):
            return value
        clean = str(value).strip().lower()
        if not clean:
            return None
        try:
            return LocationHierarchyType(clean)
        except ValueError as exc:
            valid = ", ".join(m.value for m in LocationHierarchyType)
            raise ValueError(f"Invalid hierarchy_type '{value}'. Expected one of: {valid}.") from exc

    @staticmethod
    def normalize_custom_type_label(value: str | None) -> str | None:
        if value is None:
            return None
        clean = str(value).strip()
        return clean[:64] if clean else None

    @classmethod
    def _infer_hierarchy_type(
        cls,
        name: str,
        parent: StorageLocation | None,
        location_type: LocationType | None,
    ) -> LocationHierarchyType:
        if location_type == LocationType.COLLECTION:
            return LocationHierarchyType.COLLECTION

        low = (name or "").strip().lower()
        words = set(re.findall(r"[a-z0-9äöüß]+", low))
        room_kw = {"room", "raum", "werkstatt", "workshop", "labor", "lab", "keller", "basement", "garage", "office", "büro"}
        shelf_kw = {"shelf", "rack", "regal", "ebene", "boden"}
        drawer_kw = {"drawer", "schublade", "auszug"}
        coll_kw = {"collection", "sortiment", "sortimentskasten", "organizer", "assortment"}
        comp_kw = {"compartment", "fach", "unterteilung", "divider", "slot"}
        bin_kw = {"bin", "box", "kiste", "behälter", "gridfinity", "tray", "einsatz"}

        if parent is None:
            if words & room_kw:
                return LocationHierarchyType.ROOM
            if words & coll_kw:
                return LocationHierarchyType.COLLECTION
            if words & shelf_kw:
                return LocationHierarchyType.SHELF
            return LocationHierarchyType.CABINET

        p_ht = cls.coerce_hierarchy_type(parent.hierarchy_type) or LocationHierarchyType.CABINET
        if p_ht == LocationHierarchyType.ROOM:
            if words & coll_kw:
                return LocationHierarchyType.COLLECTION
            if words & shelf_kw:
                return LocationHierarchyType.SHELF
            if words & drawer_kw:
                return LocationHierarchyType.DRAWER
            if words & comp_kw:
                return LocationHierarchyType.COMPARTMENT
            if words & bin_kw:
                return LocationHierarchyType.BIN
            return LocationHierarchyType.CABINET

        if p_ht in (LocationHierarchyType.CABINET, LocationHierarchyType.SHELF):
            if words & coll_kw:
                return LocationHierarchyType.COLLECTION
            if words & drawer_kw:
                return LocationHierarchyType.DRAWER
            if words & comp_kw:
                return LocationHierarchyType.COMPARTMENT
            return LocationHierarchyType.BIN

        if p_ht in (
            LocationHierarchyType.DRAWER,
            LocationHierarchyType.BIN,
            LocationHierarchyType.COMPARTMENT,
            LocationHierarchyType.COLLECTION,
        ):
            if words & coll_kw:
                return LocationHierarchyType.COLLECTION
            if words & bin_kw:
                return LocationHierarchyType.BIN
            if words & drawer_kw:
                return LocationHierarchyType.DRAWER
            return LocationHierarchyType.COMPARTMENT if p_ht != LocationHierarchyType.COLLECTION else LocationHierarchyType.BIN

        return LocationHierarchyType.BIN

    @classmethod
    def _validate_single_parent_pair(
        cls,
        child_ht: LocationHierarchyType,
        parent: StorageLocation | None,
        *,
        parent_effective_parent_id: int | None = None,
    ) -> None:
        # Hierarchy depth and location types are decoupled: every type may be placed at any level.
        return None

    @classmethod
    async def create_location(
        cls,
        session: AsyncSession,
        name: str,
        parent_id: int | None = None,
        description: str | None = None,
        image_path: str | None = None,
        location_type: LocationType = LocationType.STANDARD,
        hierarchy_type: LocationHierarchyType | str | None = None,
        custom_type_label: str | None = None,
        visual_bbox: dict[str, Any] | Any | None = None,
    ) -> StorageLocation:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Location name must not be empty.")

        eff_parent_id = parent_id or None
        parent_obj: StorageLocation | None = None
        if eff_parent_id is not None:
            parent_obj = await session.get(StorageLocation, eff_parent_id)
            if parent_obj is None:
                raise ValueError(f"Parent location {eff_parent_id} not found.")

        explicit_ht = cls.coerce_hierarchy_type(hierarchy_type)
        eff_loc_type = location_type or LocationType.STANDARD
        if explicit_ht is not None:
            resolved_ht = explicit_ht
        else:
            resolved_ht = cls._infer_hierarchy_type(clean_name, parent_obj, eff_loc_type)

        cls._validate_single_parent_pair(resolved_ht, parent_obj)

        if resolved_ht == LocationHierarchyType.COLLECTION:
            eff_loc_type = LocationType.COLLECTION
        elif eff_loc_type == LocationType.COLLECTION and explicit_ht is None:
            resolved_ht = LocationHierarchyType.COLLECTION

        norm_bbox = cls.normalize_visual_bbox(visual_bbox)
        if norm_bbox is not None and eff_parent_id is None:
            raise ValueError("visual_bbox requires a parent container location.")

        loc = StorageLocation(
            name=clean_name,
            parent_id=eff_parent_id,
            description=description.strip() if description and description.strip() else None,
            image_path=image_path,
            location_type=eff_loc_type,
            hierarchy_type=resolved_ht,
            custom_type_label=cls.normalize_custom_type_label(custom_type_label),
            visual_bbox=norm_bbox,
        )
        session.add(loc)
        await session.flush()
        assert loc.id is not None
        loc.code = QrService.format_location_code(loc.id)
        await session.commit()
        await session.refresh(loc)
        return loc

    @classmethod
    async def get_descendant_location_ids(cls, session: AsyncSession, location_id: int) -> set[int]:
        locs = await cls.list_locations(session)
        children_map: dict[int, list[int]] = {}
        for loc in locs:
            if loc.id is not None and loc.parent_id is not None:
                children_map.setdefault(loc.parent_id, []).append(loc.id)
        descendants: set[int] = set()
        stack = list(children_map.get(location_id, []))
        while stack:
            cid = stack.pop()
            if cid not in descendants:
                descendants.add(cid)
                stack.extend(children_map.get(cid, []))
        return descendants

    @classmethod
    async def update_location(
        cls,
        session: AsyncSession,
        location_id: int,
        *,
        name: str,
        parent_id: int | None = None,
        description: str | None = None,
        image_path: str | None = None,
        clear_image: bool = False,
        location_type: LocationType | None = None,
        hierarchy_type: LocationHierarchyType | str | None = None,
        custom_type_label: str | None = None,
        visual_bbox: dict[str, Any] | Any | None = None,
        clear_visual_bbox: bool = False,
    ) -> StorageLocation:
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found.")
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Location name must not be empty.")

        eff_parent = parent_id or None
        parent_obj: StorageLocation | None = None
        if eff_parent is not None:
            if eff_parent == location_id:
                raise ValueError("A storage location cannot be its own parent.")
            parent_obj = await session.get(StorageLocation, eff_parent)
            if parent_obj is None:
                raise ValueError(f"Parent location {eff_parent} not found.")
            descendants = await cls.get_descendant_location_ids(session, location_id)
            if eff_parent in descendants:
                raise ValueError("Cannot move a storage location inside one of its own sub-locations.")

        explicit_ht = cls.coerce_hierarchy_type(hierarchy_type)
        cur_ht = cls.coerce_hierarchy_type(loc.hierarchy_type) or LocationHierarchyType.CABINET
        if explicit_ht is not None:
            resolved_ht = explicit_ht
        elif location_type == LocationType.COLLECTION:
            resolved_ht = LocationHierarchyType.COLLECTION
        elif location_type == LocationType.STANDARD and cur_ht == LocationHierarchyType.COLLECTION:
            resolved_ht = cls._infer_hierarchy_type(clean_name, parent_obj, LocationType.STANDARD)
        else:
            resolved_ht = cur_ht

        cls._validate_single_parent_pair(resolved_ht, parent_obj)

        old_parent_id = loc.parent_id
        loc.name = clean_name
        loc.parent_id = eff_parent
        loc.description = description.strip() if description and description.strip() else None
        loc.hierarchy_type = resolved_ht
        if custom_type_label is not None:
            loc.custom_type_label = cls.normalize_custom_type_label(custom_type_label)

        if resolved_ht == LocationHierarchyType.COLLECTION:
            loc.location_type = LocationType.COLLECTION
        elif explicit_ht is not None and explicit_ht != LocationHierarchyType.COLLECTION:
            loc.location_type = LocationType.STANDARD
        elif location_type is not None:
            loc.location_type = location_type

        if clear_visual_bbox or eff_parent is None:
            loc.visual_bbox = None
        elif visual_bbox is not None:
            loc.visual_bbox = cls.normalize_visual_bbox(visual_bbox)
        elif old_parent_id != eff_parent:
            # Parent container changed -> clear stale bounding box referencing the previous parent's photo
            loc.visual_bbox = None

        if clear_image:
            loc.image_path = None
        elif image_path:
            loc.image_path = image_path

        await session.commit()
        await session.refresh(loc)
        return loc

    @classmethod
    async def update_location_visual_bbox(
        cls,
        session: AsyncSession,
        location_id: int,
        visual_bbox: dict[str, Any] | Any | None,
    ) -> StorageLocation:
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found.")
        if visual_bbox is None:
            loc.visual_bbox = None
        else:
            if loc.parent_id is None:
                raise ValueError("Cannot assign visual_bbox to a top-level location without a parent photo.")
            loc.visual_bbox = cls.normalize_visual_bbox(visual_bbox)
        await session.commit()
        await session.refresh(loc)
        return loc

    @classmethod
    async def batch_update_cabinet_bboxes(
        cls,
        session: AsyncSession,
        parent_id: int,
        items: list[dict[str, Any] | Any],
        *,
        clear_unlisted: bool = False,
    ) -> dict[str, Any]:
        parent = await session.get(StorageLocation, parent_id)
        if parent is None:
            raise ValueError(f"StorageLocation {parent_id} not found.")

        p_ht = cls.coerce_hierarchy_type(parent.hierarchy_type) or LocationHierarchyType.CABINET
        existing_rows = list(
            (
                await session.execute(
                    select(StorageLocation)
                    .where(StorageLocation.parent_id == parent_id)
                    .order_by(StorageLocation.name, StorageLocation.id)
                )
            )
            .scalars()
            .all()
        )
        children_by_id: dict[int, StorageLocation] = {
            int(ch.id): ch for ch in existing_rows if ch.id is not None
        }

        seen_mapped_ids: set[int] = set()
        explicit_ids: set[int] = set()
        created_children: list[StorageLocation] = []
        updated_count = 0
        unlinked_count = 0

        if p_ht == LocationHierarchyType.ROOM:
            default_child_ht = LocationHierarchyType.CABINET
        elif p_ht == LocationHierarchyType.CABINET:
            default_child_ht = LocationHierarchyType.DRAWER
        elif p_ht in (
            LocationHierarchyType.DRAWER,
            LocationHierarchyType.BIN,
            LocationHierarchyType.COMPARTMENT,
        ):
            default_child_ht = LocationHierarchyType.COMPARTMENT
        else:
            default_child_ht = LocationHierarchyType.BIN

        for entry in items:
            data = entry.model_dump() if hasattr(entry, "model_dump") else dict(entry)
            raw_cid = data.get("child_id")
            raw_name = data.get("name")
            raw_ht = data.get("hierarchy_type")
            raw_custom_lbl = data.get("custom_type_label")
            raw_bbox = data.get("visual_bbox")
            norm_bbox = cls.normalize_visual_bbox(raw_bbox) if raw_bbox is not None else None

            if raw_cid is not None:
                cid = int(raw_cid)
                child = children_by_id.get(cid)
                if child is None:
                    raise ValueError(
                        f"Child location {cid} does not belong to container {parent_id}."
                    )
                if norm_bbox is not None:
                    if cid in seen_mapped_ids:
                        raise ValueError(
                            f"Duplicate visual_bbox assignment for child location {cid}."
                        )
                    seen_mapped_ids.add(cid)
                explicit_ids.add(cid)

                changed = False
                if raw_name is not None:
                    clean_name = str(raw_name).strip()
                    if not clean_name:
                        raise ValueError("Compartment name must not be empty.")
                    if child.name != clean_name[:120]:
                        child.name = clean_name[:120]
                        changed = True

                if raw_ht is not None:
                    coerced_ht = cls.coerce_hierarchy_type(raw_ht)
                    if coerced_ht is not None and coerced_ht != child.hierarchy_type:
                        cls._validate_single_parent_pair(coerced_ht, parent)
                        child.hierarchy_type = coerced_ht
                        if coerced_ht == LocationHierarchyType.COLLECTION:
                            child.location_type = LocationType.COLLECTION
                        changed = True

                prev_bbox = child.visual_bbox
                if norm_bbox is None:
                    if prev_bbox is not None:
                        child.visual_bbox = None
                        unlinked_count += 1
                elif prev_bbox != norm_bbox:
                    child.visual_bbox = norm_bbox
                    changed = True

                if changed:
                    updated_count += 1
            else:
                if norm_bbox is None:
                    raise ValueError("New compartment entry requires a visual_bbox.")
                clean_name = str(raw_name or "").strip()
                if not clean_name:
                    raise ValueError("New compartment entry requires a non-empty name.")
                resolved_ht = cls.coerce_hierarchy_type(raw_ht) or default_child_ht
                cls._validate_single_parent_pair(resolved_ht, parent)
                loc_type = (
                    LocationType.COLLECTION
                    if resolved_ht == LocationHierarchyType.COLLECTION
                    else LocationType.STANDARD
                )
                new_child = StorageLocation(
                    name=clean_name[:120],
                    parent_id=parent_id,
                    location_type=loc_type,
                    hierarchy_type=resolved_ht,
                    custom_type_label=cls.normalize_custom_type_label(raw_custom_lbl),
                    visual_bbox=norm_bbox,
                )
                session.add(new_child)
                await session.flush()
                assert new_child.id is not None
                new_child.code = QrService.format_location_code(new_child.id)
                created_children.append(new_child)

        if clear_unlisted:
            for cid, child in children_by_id.items():
                if cid not in explicit_ids and child.visual_bbox is not None:
                    child.visual_bbox = None
                    unlinked_count += 1

        await session.commit()
        all_children = list(
            (
                await session.execute(
                    select(StorageLocation)
                    .where(StorageLocation.parent_id == parent_id)
                    .order_by(StorageLocation.name, StorageLocation.id)
                )
            )
            .scalars()
            .all()
        )
        return {
            "created_count": len(created_children),
            "updated_count": updated_count,
            "unlinked_count": unlinked_count,
            "children": all_children,
        }

    @classmethod
    async def generate_location_grid(
        cls,
        session: AsyncSession,
        parent_id: int,
        *,
        rows: int,
        cols: int,
        naming_style: str = "alpha",
        prefix: str | None = None,
        child_hierarchy_type: LocationHierarchyType | str | None = None,
        gap: float = 0.015,
        locale: str = "en",
    ) -> list[StorageLocation]:
        parent = await session.get(StorageLocation, parent_id)
        if parent is None:
            raise ValueError(f"StorageLocation {parent_id} not found.")
        if rows < 1 or rows > 20 or cols < 1 or cols > 24:
            raise ValueError("Grid dimensions must be between 1×1 and 20×24.")

        p_ht = cls.coerce_hierarchy_type(parent.hierarchy_type) or LocationHierarchyType.CABINET
        explicit_child_ht = cls.coerce_hierarchy_type(child_hierarchy_type)
        if explicit_child_ht is not None:
            resolved_child_ht = explicit_child_ht
        elif p_ht in (
            LocationHierarchyType.DRAWER,
            LocationHierarchyType.BIN,
            LocationHierarchyType.COMPARTMENT,
        ):
            resolved_child_ht = LocationHierarchyType.COMPARTMENT
        else:
            resolved_child_ht = LocationHierarchyType.BIN

        cls._validate_single_parent_pair(resolved_child_ht, parent)

        clean_prefix = (prefix or "").strip()
        default_word = "Fach" if (locale or "en").lower().startswith("de") else "Bin"
        style = (naming_style or "alpha").strip().lower()

        margin = min(0.02, 0.14 / max(rows, cols))
        gap_x = min(max(0.0, float(gap)), 0.36 / max(1, cols - 1)) if cols > 1 else 0.0
        gap_y = min(max(0.0, float(gap)), 0.36 / max(1, rows - 1)) if rows > 1 else 0.0
        cell_w = (1.0 - 2.0 * margin - (cols - 1) * gap_x) / cols
        cell_h = (1.0 - 2.0 * margin - (rows - 1) * gap_y) / rows

        created: list[StorageLocation] = []
        seq = 0
        for r in range(rows):
            row_letter = chr(ord("A") + r) if r < 26 else f"R{r + 1}"
            for c in range(cols):
                seq += 1
                if style == "numeric":
                    base_label = f"{clean_prefix or default_word} {seq}"
                elif style == "grid":
                    coord = f"R{r + 1}-C{c + 1}"
                    base_label = f"{clean_prefix} {coord}".strip() if clean_prefix else coord
                else:
                    coord = f"{row_letter}{c + 1}"
                    base_label = f"{clean_prefix} {coord}".strip() if clean_prefix else f"{default_word} {coord}"

                bbox = cls.normalize_visual_bbox(
                    {
                        "x": margin + c * (cell_w + gap_x),
                        "y": margin + r * (cell_h + gap_y),
                        "w": cell_w,
                        "h": cell_h,
                    }
                )
                child = StorageLocation(
                    name=base_label[:120],
                    parent_id=parent_id,
                    location_type=LocationType.STANDARD,
                    hierarchy_type=resolved_child_ht,
                    visual_bbox=bbox,
                )
                session.add(child)
                await session.flush()
                assert child.id is not None
                child.code = QrService.format_location_code(child.id)
                created.append(child)

        await session.commit()
        for ch in created:
            await session.refresh(ch)
        return created

    @classmethod
    async def add_collection_annotation(
        cls,
        session: AsyncSession,
        location_id: int,
        *,
        x: float,
        y: float,
        w: float,
        h: float,
        item_id: int,
        label: str | None = None,
    ) -> dict[str, Any]:
        import uuid as _uuid
        from app.services.image_service import ImageService

        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found.")
        item = await session.get(Item, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found.")

        loc.location_type = LocationType.COLLECTION

        st_stmt = select(ItemStock).where(
            ItemStock.item_id == item_id,
            ItemStock.storage_location_id == location_id,
        )
        existing_stock = (await session.execute(st_stmt)).scalar_one_or_none()
        if existing_stock is None:
            session.add(
                ItemStock(
                    item_id=item_id,
                    storage_location_id=location_id,
                    quantity=max(1.0, float(item.unassigned_quantity or 1.0)),
                )
            )
            if (item.unassigned_quantity or 0.0) > 0.0:
                item.unassigned_quantity = 0.0

        if loc.image_path:
            cropped_url = ImageService.save_cropped_preview(
                loc.image_path,
                x=x,
                y=y,
                w=w,
                h=h,
            )
            if cropped_url:
                item.crop_image_path = cropped_url

        ann = {
            "id": _uuid.uuid4().hex[:12],
            "x": round(max(0.0, min(0.99, float(x))), 4),
            "y": round(max(0.0, min(0.99, float(y))), 4),
            "w": round(max(0.01, min(1.0, float(w))), 4),
            "h": round(max(0.01, min(1.0, float(h))), 4),
            "item_id": item_id,
            "label": (label or "").strip() or item.name,
            "code": item.code or f"ITM-{item_id}",
        }
        updated_list = list(loc.collection_annotations or [])
        updated_list.append(ann)
        loc.collection_annotations = updated_list
        await session.commit()
        await session.refresh(loc)
        return ann

    @classmethod
    async def remove_collection_annotation(
        cls,
        session: AsyncSession,
        location_id: int,
        annotation_id: str,
    ) -> list[dict[str, Any]]:
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found.")
        before = list(loc.collection_annotations or [])
        after = [a for a in before if str(a.get("id")) != str(annotation_id)]
        loc.collection_annotations = after
        await session.commit()
        await session.refresh(loc)
        return after

    @classmethod
    async def delete_location(
        cls,
        session: AsyncSession,
        location_id: int,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found.")

        stocks = list(
            (
                await session.execute(
                    select(ItemStock).where(ItemStock.storage_location_id == location_id)
                )
            )
            .scalars()
            .all()
        )
        children = list(
            (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.parent_id == location_id)
                )
            )
            .scalars()
            .all()
        )
        active_stocks = [s for s in stocks if (s.quantity or 0.0) > 0.0]
        total_qty = sum(float(s.quantity or 0.0) for s in stocks)

        descendant_ids = await cls.get_descendant_location_ids(session, location_id)
        descendant_stock_count = 0
        if descendant_ids:
            desc_cnt_row = (
                await session.execute(
                    select(func.count(ItemStock.id)).where(
                        ItemStock.storage_location_id.in_(descendant_ids)
                    )
                )
            ).scalar_one_or_none()
            descendant_stock_count = int(desc_cnt_row or 0)

        if (active_stocks or stocks or children) and not force:
            raise LocationHasStockError(
                location_id=location_id,
                location_name=loc.name,
                stock_count=len(stocks),
                total_quantity=total_qty,
                child_count=len(children),
                descendant_stock_count=descendant_stock_count,
            )

        affected_item_ids = {s.item_id for s in stocks}
        # Reparent direct child locations so sub-bins are preserved rather than orphaned
        for child in children:
            child.parent_id = loc.parent_id
            child.visual_bbox = None

        await session.execute(
            delete(StockTransaction).where(StockTransaction.storage_location_id == location_id)
        )
        await session.execute(
            delete(ItemStock).where(ItemStock.storage_location_id == location_id)
        )
        await session.flush()

        for item_id in affected_item_ids:
            item_obj = await session.get(Item, item_id)
            if item_obj is not None:
                await cls.recalculate_restock_flag(session, item_obj)

        deleted_code = loc.code or f"BKR:LOC:{location_id}"
        deleted_name = loc.name
        await session.delete(loc)
        await session.commit()
        return {
            "deleted_id": location_id,
            "code": deleted_code,
            "name": deleted_name,
            "removed_stock_rows": len(stocks),
            "reparented_children": len(children),
        }

    @classmethod
    async def get_or_create_location_path(
        cls,
        session: AsyncSession,
        path_text: str,
    ) -> StorageLocation | None:
        parts = [
            p.strip()
            for p in path_text.replace("›", ">").replace("/", ">").split(">")
            if p.strip()
        ]
        if not parts:
            return None
        parent_id: int | None = None
        current: StorageLocation | None = None
        for part in parts:
            stmt = select(StorageLocation).where(
                func.lower(StorageLocation.name) == part.lower(),
                StorageLocation.parent_id == parent_id
                if parent_id is not None
                else StorageLocation.parent_id.is_(None),
            )
            found = (await session.execute(stmt)).scalar_one_or_none()
            if found is None:
                parent_obj = await session.get(StorageLocation, parent_id) if parent_id is not None else None
                inferred_ht = cls._infer_hierarchy_type(part, parent_obj, LocationType.STANDARD)
                found = StorageLocation(name=part, parent_id=parent_id, hierarchy_type=inferred_ht)
                session.add(found)
                await session.flush()
                assert found.id is not None
                found.code = QrService.format_location_code(found.id)
            current = found
            parent_id = found.id
        return current

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------
    @staticmethod
    async def list_categories(session: AsyncSession, plugin_type: str | None = None) -> list[Category]:
        stmt = select(Category)
        if plugin_type and plugin_type.strip():
            norm_plugin = plugin_type.strip().lower()
            stmt = stmt.where(func.lower(Category.plugin_type) == norm_plugin)
        stmt = stmt.order_by(Category.parent_id.is_not(None), Category.name_en, Category.slug)
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def build_category_paths(
        cls,
        session: AsyncSession,
        *,
        locale: str = "en",
        plugin_type: str | None = None,
    ) -> dict[int, list[str]]:
        cats = await cls.list_categories(session, plugin_type=plugin_type)
        by_id = {c.id: c for c in cats if c.id is not None}
        paths: dict[int, list[str]] = {}
        for cat_id in by_id:
            parts: list[str] = []
            visited: set[int] = set()
            curr = by_id.get(cat_id)
            while curr is not None and curr.id is not None and curr.id not in visited:
                visited.add(curr.id)
                parts.append(curr.display_name(locale))
                curr = by_id.get(curr.parent_id) if curr.parent_id else None
            paths[cat_id] = list(reversed(parts))
        return paths

    @classmethod
    async def resolve_category_chain(
        cls,
        session: AsyncSession,
        category_id: int | None,
        *,
        locale: str = "en",
    ) -> list[dict[str, Any]]:
        if category_id is None:
            return []
        cats = await cls.list_categories(session)
        by_id = {c.id: c for c in cats if c.id is not None}
        chain: list[dict[str, Any]] = []
        visited: set[int] = set()
        curr = by_id.get(category_id)
        while curr is not None and curr.id is not None and curr.id not in visited:
            visited.add(curr.id)
            chain.append(
                {
                    "id": curr.id,
                    "slug": curr.slug,
                    "name": curr.display_name(locale),
                    "name_en": curr.name_en,
                    "name_de": curr.name_de,
                    "plugin_type": curr.plugin_type or "electronics",
                }
            )
            curr = by_id.get(curr.parent_id) if curr.parent_id else None
        chain.reverse()
        return chain

    @classmethod
    async def get_descendant_category_ids(cls, session: AsyncSession, category_id: int) -> set[int]:
        cats = await cls.list_categories(session)
        children_map: dict[int, list[int]] = {}
        for c in cats:
            if c.id is not None and c.parent_id is not None:
                children_map.setdefault(c.parent_id, []).append(c.id)
        descendants: set[int] = set()
        stack = list(children_map.get(category_id, []))
        while stack:
            cid = stack.pop()
            if cid not in descendants:
                descendants.add(cid)
                stack.extend(children_map.get(cid, []))
        return descendants

    @classmethod
    async def category_path_exists(
        cls,
        session: AsyncSession,
        path_parts: list[str],
        *,
        category_slug: str | None = None,
        plugin_type: str = "electronics",
    ) -> int | None:
        clean = [p.strip() for p in path_parts if p and p.strip()]
        if not clean and not category_slug:
            return None
        cats = await cls.list_categories(session, plugin_type=plugin_type)
        resolution = CategoryResolverService.resolve_llm_category(
            cats,
            category_slug=category_slug,
            category_path=clean,
            plugin_type=plugin_type,
        )
        if not resolution.is_new_category and resolution.matched_category is not None:
            return resolution.matched_category.id
        return None

    @classmethod
    async def ensure_category_path(
        cls,
        session: AsyncSession,
        path_parts: list[str],
        plugin_type: str = "electronics",
        *,
        category_slug: str | None = None,
        suggested_category_en: str | None = None,
        suggested_category_de: str | None = None,
        strict_hierarchy: bool = False,
    ) -> Category | None:
        clean = [p.strip() for p in path_parts if p and p.strip()]
        if not clean:
            return None

        norm_plugin = (plugin_type or "electronics").strip().lower()
        all_cats = await cls.list_categories(session)
        cats = [
            c
            for c in all_cats
            if (c.plugin_type or "electronics").strip().lower() == norm_plugin
        ]
        if not strict_hierarchy:
            resolution = CategoryResolverService.resolve_llm_category(
                cats,
                category_slug=category_slug,
                category_path=clean,
                suggested_category_en=suggested_category_en,
                suggested_category_de=suggested_category_de,
                plugin_type=norm_plugin,
            )
            if not resolution.is_new_category and resolution.matched_category is not None:
                return resolution.matched_category

        taken_slugs = {c.slug.strip().lower() for c in all_cats if c.slug and c.slug.strip()}
        parent_cat: Category | None = None
        current: Category | None = None

        for idx, part in enumerate(clean):
            parent_id = parent_cat.id if parent_cat is not None else None
            part_vars = CategoryResolverService.expand_norm_variants(part)
            siblings = [
                c
                for c in cats
                if c.parent_id == parent_id
                and (c.plugin_type or "electronics").strip().lower() == norm_plugin
            ]

            found: Category | None = None
            for sib in siblings:
                prim_vars = (
                    CategoryResolverService.expand_norm_variants(sib.name_en)
                    | CategoryResolverService.expand_norm_variants(sib.name_de)
                )
                if part_vars & prim_vars:
                    found = sib
                    break
            if found is None and not strict_hierarchy:
                for sib in siblings:
                    if part_vars & CategoryResolverService.category_match_variants(sib):
                        found = sib
                        break

            is_leaf = idx == len(clean) - 1
            if found is None:
                eff_en = ""
                eff_de: str | None = None

                if is_leaf and (suggested_category_en or suggested_category_de):
                    s_en = (suggested_category_en or "").strip()
                    s_de = (suggested_category_de or "").strip()
                    # Only apply AI bilingual labels if the user did not manually replace the leaf with an unrelated name
                    hint_vars = (
                        CategoryResolverService.expand_norm_variants(s_en)
                        | CategoryResolverService.expand_norm_variants(s_de)
                    )
                    if not hint_vars or (part_vars & hint_vars):
                        eff_en = s_en
                        eff_de = s_de or None

                if not eff_en and not eff_de:
                    detected = CategoryResolverService.detect_label_language(part)
                    if detected == "both":
                        eff_en = part
                        eff_de = part
                    elif detected == "de":
                        eff_en = ""
                        eff_de = part
                    else:
                        eff_en = part
                        eff_de = None

                desired_slug = (
                    category_slug.strip().lower()
                    if (is_leaf and category_slug and category_slug.strip())
                    else CategoryResolverService.build_slug(
                        parent_cat.slug if parent_cat is not None else None,
                        eff_en or eff_de or part,
                        plugin_type=plugin_type,
                    )
                )
                unique_slug = CategoryResolverService.make_unique_slug(desired_slug, taken_slugs)
                found = Category(
                    parent_id=parent_id,
                    slug=unique_slug,
                    plugin_type=plugin_type,
                    name_en=eff_en,
                    name_de=eff_de,
                    aliases=[],
                    is_system=False,
                )
                session.add(found)
                await session.flush()
                cats.append(found)
            elif is_leaf and (suggested_category_en or suggested_category_de):
                if not (found.name_en or "").strip() and suggested_category_en and suggested_category_en.strip():
                    found.name_en = suggested_category_en.strip()
                if not (found.name_de or "").strip() and suggested_category_de and suggested_category_de.strip():
                    found.name_de = suggested_category_de.strip()

            current = found
            parent_cat = found
        return current

    @classmethod
    async def list_categories_with_stats(
        cls,
        session: AsyncSession,
        *,
        locale: str = "en",
    ) -> list[CategoryStatView]:
        cats = await cls.list_categories(session)
        paths_loc = await cls.build_category_paths(session, locale=locale)
        paths_en = await cls.build_category_paths(session, locale="en")
        paths_de = await cls.build_category_paths(session, locale="de")
        item_counts_rows = (
            await session.execute(
                select(Item.category_id, func.count(Item.id))
                .where(Item.deleted_at.is_(None), Item.category_id.is_not(None))
                .group_by(Item.category_id)
            )
        ).all()
        item_counts = {int(cid): int(cnt) for cid, cnt in item_counts_rows if cid is not None}

        child_counts: dict[int, int] = {}
        for c in cats:
            if c.parent_id is not None:
                child_counts[c.parent_id] = child_counts.get(c.parent_id, 0) + 1

        views: list[CategoryStatView] = []
        for c in cats:
            if c.id is None:
                continue
            has_en = bool((c.name_en or "").strip())
            has_de = bool((c.name_de or "").strip())
            missing_lang: str | None = None
            if not has_en:
                missing_lang = "en"
            elif not has_de:
                missing_lang = "de"
            views.append(
                CategoryStatView(
                    category=c,
                    path_str=" › ".join(paths_loc.get(c.id, [c.display_name(locale)])),
                    path_en_str=" › ".join(paths_en.get(c.id, [c.display_name("en")])),
                    path_de_str=" › ".join(paths_de.get(c.id, [c.display_name("de")])),
                    display_name=c.display_name(locale),
                    missing_translation=not (has_en and has_de),
                    missing_lang=missing_lang,
                    item_count=item_counts.get(c.id, 0),
                    child_count=child_counts.get(c.id, 0),
                )
            )
        views.sort(key=lambda v: v.path_str.lower())
        return views

    @classmethod
    async def rename_category(
        cls,
        session: AsyncSession,
        *,
        category_id: int,
        new_name: str | None = None,
        name_en: str | None = None,
        name_de: str | None = None,
    ) -> Category:
        cat = await session.get(Category, category_id)
        if cat is None:
            raise ValueError(f"Category {category_id} not found.")

        bilingual_mode = name_en is not None or name_de is not None
        if bilingual_mode:
            clean_en = (name_en if name_en is not None else cat.name_en or "").strip()
            clean_de_raw = (name_de if name_de is not None else cat.name_de or "").strip()
            clean_de: str | None = clean_de_raw or None
            if not clean_en and not clean_de:
                raise ValueError("Category name must not be empty.")
        else:
            clean_legacy = (new_name or "").strip()
            if not clean_legacy:
                raise ValueError("Category name must not be empty.")
            clean_en = clean_legacy
            clean_de = cat.name_de
            if clean_de and clean_de == cat.name_en:
                clean_de = None

        siblings = list(
            (
                await session.execute(
                    select(Category).where(
                        Category.id != category_id,
                        Category.parent_id == cat.parent_id
                        if cat.parent_id is not None
                        else Category.parent_id.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for sib in siblings:
            if clean_en and sib.name_en and sib.name_en.strip().lower() == clean_en.lower():
                raise ValueError(
                    f"Another sibling category named '{clean_en}' already exists; use Merge instead."
                )
            if clean_de and sib.name_de and sib.name_de.strip().lower() == clean_de.lower():
                raise ValueError(
                    f"Another sibling category named '{clean_de}' already exists; use Merge instead."
                )

        cat.name_en = clean_en
        cat.name_de = clean_de
        if not cat.is_system:
            all_cats = await cls.list_categories(session)
            parent_cat = next((c for c in all_cats if c.id == cat.parent_id), None)
            taken = {c.slug.strip().lower() for c in all_cats if c.id != cat.id and c.slug}
            desired = CategoryResolverService.build_slug(
                parent_cat.slug if parent_cat else None,
                clean_en or clean_de or cat.slug,
                plugin_type=cat.plugin_type or "electronics",
            )
            cat.slug = CategoryResolverService.make_unique_slug(desired, taken)

        await session.commit()
        await session.refresh(cat)
        return cat

    @classmethod
    async def move_category(
        cls,
        session: AsyncSession,
        *,
        category_id: int,
        new_parent_id: int | None,
    ) -> Category:
        cat = await session.get(Category, category_id)
        if cat is None:
            raise ValueError(f"Category {category_id} not found.")

        parent_cat: Category | None = None
        if new_parent_id is not None:
            if new_parent_id == category_id:
                raise ValueError("A category cannot be moved inside itself.")
            parent_cat = await session.get(Category, new_parent_id)
            if parent_cat is None:
                raise ValueError(f"Parent category {new_parent_id} not found.")
            descendants = await cls.get_descendant_category_ids(session, category_id)
            if new_parent_id in descendants:
                raise ValueError("Cannot move a category under one of its own descendants.")

        siblings = list(
            (
                await session.execute(
                    select(Category).where(
                        Category.id != category_id,
                        Category.parent_id == new_parent_id
                        if new_parent_id is not None
                        else Category.parent_id.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        cat_label_en = (cat.name_en or "").strip().lower()
        cat_label_de = (cat.name_de or "").strip().lower()
        for sib in siblings:
            if (cat_label_en and (sib.name_en or "").strip().lower() == cat_label_en) or (
                cat_label_de and (sib.name_de or "").strip().lower() == cat_label_de
            ):
                raise ValueError(
                    f"Target parent already has a category named '{cat.display_name('en')}'; use Merge instead."
                )

        cat.parent_id = new_parent_id
        if not cat.is_system:
            all_cats = await cls.list_categories(session)
            taken = {c.slug.strip().lower() for c in all_cats if c.id != cat.id and c.slug}
            desired = CategoryResolverService.build_slug(
                parent_cat.slug if parent_cat else None,
                cat.name_en or cat.name_de or cat.slug,
                plugin_type=cat.plugin_type or "electronics",
            )
            cat.slug = CategoryResolverService.make_unique_slug(desired, taken)

        await session.commit()
        await session.refresh(cat)
        return cat

    @classmethod
    async def merge_categories(
        cls,
        session: AsyncSession,
        *,
        source_category_id: int,
        target_category_id: int,
    ) -> dict[str, int]:
        if source_category_id == target_category_id:
            raise ValueError("Source and target categories must be different.")

        source = await session.get(Category, source_category_id)
        target = await session.get(Category, target_category_id)
        if source is None or target is None:
            raise ValueError("Source or target category not found.")

        # Prevent cycle: target cannot be a descendant of source
        curr: Category | None = target
        visited: set[int] = set()
        while curr is not None and curr.parent_id is not None and curr.id not in visited:
            if curr.id is not None:
                visited.add(curr.id)
            if curr.parent_id == source_category_id:
                raise ValueError("Cannot merge a parent category into one of its own descendants.")
            curr = await session.get(Category, curr.parent_id)

        return await cls._merge_category_nodes(session, source, target, commit=True)

    @classmethod
    async def _merge_category_nodes(
        cls,
        session: AsyncSession,
        source: Category,
        target: Category,
        *,
        commit: bool = True,
    ) -> dict[str, int]:
        assert source.id is not None and target.id is not None

        if not (target.name_en or "").strip() and (source.name_en or "").strip():
            target.name_en = source.name_en.strip()
        if not (target.name_de or "").strip() and (source.name_de or "").strip():
            target.name_de = source.name_de.strip()

        extra_aliases = [
            lbl.strip()
            for lbl in [source.name_en or "", source.name_de or "", *(source.aliases or [])]
            if lbl and lbl.strip() and lbl.strip() not in (target.name_en, target.name_de)
        ]
        target.aliases = list(dict.fromkeys([*(target.aliases or []), *extra_aliases]))

        items = list(
            (await session.execute(select(Item).where(Item.category_id == source.id))).scalars().all()
        )
        for it in items:
            it.category_id = target.id
            it.updated_at = utcnow()
        moved_items = len(items)

        children = list(
            (await session.execute(select(Category).where(Category.parent_id == source.id)))
            .scalars()
            .all()
        )
        target_children = list(
            (
                await session.execute(
                    select(Category).where(
                        Category.parent_id == target.id,
                        Category.id != source.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        reparented = 0
        for child in children:
            child_en = (child.name_en or "").strip().lower()
            child_de = (child.name_de or "").strip().lower()
            clash = next(
                (
                    tc
                    for tc in target_children
                    if tc.id != child.id
                    and (
                        (child_en and (tc.name_en or "").strip().lower() == child_en)
                        or (child_de and (tc.name_de or "").strip().lower() == child_de)
                    )
                ),
                None,
            )
            if clash is not None:
                sub = await cls._merge_category_nodes(session, child, clash, commit=False)
                moved_items += sub["moved_items"]
                reparented += sub["reparented_children"]
            else:
                child.parent_id = target.id
                reparented += 1

        await session.flush()
        await session.delete(source)
        if commit:
            await session.commit()
        return {
            "moved_items": moved_items,
            "reparented_children": reparented,
            "target_category_id": target.id,
        }

    # ------------------------------------------------------------------
    # Items & Multi-Location Stock
    # ------------------------------------------------------------------
    @staticmethod
    async def _validate_category_domain(
        session: AsyncSession,
        *,
        plugin_type: str,
        category_id: int | None = None,
        category_slug: str | None = None,
    ) -> None:
        norm_plugin = (plugin_type or "electronics").strip().lower()
        if category_id is not None:
            cat = await session.get(Category, category_id)
            if cat is None:
                raise ValueError(f"Category {category_id} not found.")
            cat_domain = (cat.plugin_type or "electronics").strip().lower()
            if cat_domain != norm_plugin:
                raise ValueError(
                    f"Category '{cat.slug}' belongs to domain '{cat_domain}', not '{norm_plugin}'."
                )
        if category_slug and category_slug.strip():
            slug_cat = (
                await session.execute(
                    select(Category).where(func.lower(Category.slug) == category_slug.strip().lower())
                )
            ).scalar_one_or_none()
            if slug_cat is not None:
                cat_domain = (slug_cat.plugin_type or "electronics").strip().lower()
                if cat_domain != norm_plugin:
                    raise ValueError(
                        f"Category '{slug_cat.slug}' belongs to domain '{cat_domain}', not '{norm_plugin}'."
                    )

    @classmethod
    async def create_item(
        cls,
        session: AsyncSession,
        *,
        name: str,
        user_id: int,
        plugin_type: str = "electronics",
        description: str | None = None,
        category_id: int | None = None,
        category_slug: str | None = None,
        category_path: list[str] | None = None,
        suggested_category_en: str | None = None,
        suggested_category_de: str | None = None,
        allow_create_category: bool = True,
        unit: str = "pcs",
        min_quantity: float = 0.0,
        storage_location_id: int | None = None,
        initial_quantity: float = 0.0,
        fill_level: FillLevel | None = None,
        attributes: dict[str, Any] | None = None,
        image_path: str | None = None,
        crop_image_path: str | None = None,
        preview_mode: ItemPreviewMode = ItemPreviewMode.FOOTPRINT,
    ) -> Item:
        await cls._validate_category_domain(
            session,
            plugin_type=plugin_type,
            category_id=category_id,
            category_slug=category_slug,
        )
        resolved_cat_id = category_id
        if resolved_cat_id is None and (category_path or category_slug):
            existing_id = await cls.category_path_exists(
                session,
                category_path or [],
                category_slug=category_slug,
                plugin_type=plugin_type,
            )
            if existing_id is not None:
                resolved_cat_id = existing_id
            elif allow_create_category and category_path:
                cat = await cls.ensure_category_path(
                    session,
                    category_path,
                    plugin_type=plugin_type,
                    category_slug=category_slug,
                    suggested_category_en=suggested_category_en,
                    suggested_category_de=suggested_category_de,
                )
                resolved_cat_id = cat.id if cat else None

        clean_attrs: dict[str, Any] = {}
        if attributes:
            if plugin_type == "electronics":
                clean_attrs = ElectronicsAttributes.model_validate(attributes).to_clean_dict()
            else:
                clean_attrs = {k: v for k, v in attributes.items() if v not in (None, "")}
        if fill_level is not None and storage_location_id is None:
            clean_attrs["fill_level"] = fill_level.value

        qty = max(0.0, float(initial_quantity or 0.0))
        item = Item(
            plugin_type=plugin_type,
            name=name.strip(),
            description=description.strip() if description else None,
            category_id=resolved_cat_id,
            unit=(unit or "pcs").strip(),
            min_quantity=max(0.0, float(min_quantity or 0.0)),
            unassigned_quantity=qty if storage_location_id is None else 0.0,
            attributes=clean_attrs,
            image_path=image_path,
            crop_image_path=crop_image_path,
            preview_mode=preview_mode or ItemPreviewMode.FOOTPRINT,
            created_by_user_id=user_id if user_id > 0 else None,
        )
        session.add(item)
        await session.flush()
        assert item.id is not None
        item.code = QrService.format_item_code(item.id)

        initial_tx: StockTransaction | None = None
        if storage_location_id is not None:
            stock = ItemStock(
                item_id=item.id,
                storage_location_id=storage_location_id,
                quantity=qty,
                fill_level=fill_level,
            )
            session.add(stock)
            if qty != 0.0:
                initial_tx = StockTransaction(
                    item_id=item.id,
                    storage_location_id=storage_location_id,
                    user_id=user_id,
                    delta=qty,
                    reason=TransactionReason.INVENTORY,
                    note="Initial stock",
                )
                session.add(initial_tx)

        await session.flush()
        created_details: dict[str, Any] = {"code": item.code, "plugin_type": plugin_type}
        if initial_tx is not None and initial_tx.id is not None:
            created_details["tx_id"] = initial_tx.id
            created_details["initial_quantity"] = qty
        await ItemEventService.record_event(
            session,
            item_id=item.id,
            event_type="created",
            summary=f"Created {item.name} ({item.code})",
            actor_user_id=user_id if user_id > 0 else None,
            details=created_details,
        )
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def update_item(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        name: str,
        description: str | None = None,
        category_id: int | None = None,
        category_slug: str | None = None,
        category_path: list[str] | None = None,
        suggested_category_en: str | None = None,
        suggested_category_de: str | None = None,
        allow_create_category: bool = True,
        unit: str = "pcs",
        min_quantity: float = 0.0,
        attributes: dict[str, Any] | None = None,
        image_path: str | None = None,
        crop_image_path: str | None = None,
        preview_mode: ItemPreviewMode | None = None,
    ) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found.")
        await cls._validate_category_domain(
            session,
            plugin_type=item.plugin_type or "electronics",
            category_id=category_id,
            category_slug=category_slug,
        )
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Component name must not be empty.")

        resolved_cat_id = category_id
        if resolved_cat_id is None and (category_path is not None or category_slug):
            clean_parts = [p.strip() for p in (category_path or []) if p and p.strip()]
            if clean_parts or category_slug:
                existing_id = await cls.category_path_exists(
                    session,
                    clean_parts,
                    category_slug=category_slug,
                    plugin_type=item.plugin_type or "electronics",
                )
                if existing_id is not None:
                    resolved_cat_id = existing_id
                elif allow_create_category and clean_parts:
                    cat = await cls.ensure_category_path(
                        session,
                        clean_parts,
                        plugin_type=item.plugin_type or "electronics",
                        category_slug=category_slug,
                        suggested_category_en=suggested_category_en,
                        suggested_category_de=suggested_category_de,
                    )
                    resolved_cat_id = cat.id if cat else item.category_id
                else:
                    resolved_cat_id = item.category_id
            else:
                resolved_cat_id = None

        item.name = clean_name
        item.description = description.strip() if description and description.strip() else None
        if category_id is not None or category_path is not None:
            item.category_id = resolved_cat_id
        item.unit = (unit or item.unit or "pcs").strip()
        item.min_quantity = max(0.0, float(min_quantity or 0.0))

        if attributes is not None:
            merged_attrs = dict(item.attributes or {})
            merged_attrs.update(attributes)
            if (item.plugin_type or "electronics") == "electronics":
                item.attributes = ElectronicsAttributes.model_validate(merged_attrs).to_clean_dict()
            else:
                item.attributes = {k: v for k, v in merged_attrs.items() if v not in (None, "")}

        if image_path:
            item.image_path = image_path
        if crop_image_path:
            item.crop_image_path = crop_image_path
        if preview_mode is not None:
            item.preview_mode = preview_mode
        item.updated_at = utcnow()

        await session.flush()
        await ItemEventService.record_event(
            session,
            item_id=item.id,
            event_type="updated",
            summary=f"Updated {item.name}",
            details={"name": item.name},
        )
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def set_item_preview_mode(
        cls,
        session: AsyncSession,
        item_id: int,
        preview_mode: ItemPreviewMode,
    ) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found.")
        item.preview_mode = preview_mode
        item.updated_at = utcnow()
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def get_item_delete_impact(
        cls,
        session: AsyncSession,
        item_id: int,
    ) -> dict[str, Any]:
        """Return stock total and active BOM reference count before deleting an item."""
        item = await session.get(Item, item_id)
        if item is None:
            return {"total_stock": 0.0, "bom_count": 0}
        stock_sum = (
            await session.execute(
                select(func.coalesce(func.sum(ItemStock.quantity), 0.0)).where(
                    ItemStock.item_id == item_id
                )
            )
        ).scalar_one()
        total_stock = float(stock_sum or 0.0) + max(0.0, float(item.unassigned_quantity or 0.0))
        bom_count = int(
            (
                await session.execute(
                    select(func.count(ProjectBomItem.id)).where(
                        ProjectBomItem.item_id == item_id
                    )
                )
            ).scalar_one()
            or 0
        )
        return {"total_stock": total_stock, "bom_count": bom_count}

    @classmethod
    async def _build_item_snapshot(
        cls,
        session: AsyncSession,
        item: Item,
    ) -> dict[str, Any]:
        stocks = (
            await session.execute(
                select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id.asc())
            )
        ).scalars().all()
        bom_count = int(
            (
                await session.execute(
                    select(func.count(ProjectBomItem.id)).where(
                        ProjectBomItem.item_id == item.id
                    )
                )
            ).scalar_one()
            or 0
        )
        return {
            "id": item.id,
            "code": item.code,
            "name": item.name,
            "plugin_type": item.plugin_type,
            "description": item.description,
            "category_id": item.category_id,
            "unit": item.unit,
            "min_quantity": item.min_quantity,
            "unassigned_quantity": item.unassigned_quantity,
            "attributes": dict(item.attributes or {}),
            "image_path": item.image_path,
            "crop_image_path": item.crop_image_path,
            "attachments": list(item.attachments or []),
            "deleted_at": item.deleted_at.isoformat() if item.deleted_at else None,
            "deleted_by_user_id": item.deleted_by_user_id,
            "bom_count": bom_count,
            "stocks": [
                {
                    "storage_location_id": st.storage_location_id,
                    "quantity": st.quantity,
                    "fill_level": st.fill_level.value if st.fill_level else None,
                }
                for st in stocks
            ],
        }

    @staticmethod
    async def _cleanup_item_files(
        session: AsyncSession,
        file_urls: list[str],
    ) -> list[str]:
        """Unlink upload/attachment files on disk when no other DB entity references them."""
        from app.config import get_settings
        from app.services.image_service import ImageService

        removed: list[str] = []
        attachments_root = get_settings().attachments_dir.resolve()

        for raw_url in dict.fromkeys(u for u in file_urls if isinstance(u, str) and u.strip()):
            url = raw_url.strip()
            still_referenced = False
            if url.startswith("/uploads/"):
                item_ref = (
                    await session.execute(
                        select(Item.id).where(
                            or_(Item.image_path == url, Item.crop_image_path == url)
                        )
                    )
                ).first()
                loc_ref = (
                    await session.execute(
                        select(StorageLocation.id).where(StorageLocation.image_path == url)
                    )
                ).first()
                still_referenced = item_ref is not None or loc_ref is not None
                if not still_referenced:
                    path = ImageService.resolve_upload_url(url)
                    if path is not None and path.is_file():
                        path.unlink(missing_ok=True)
                        removed.append(url)
            elif url.startswith("/attachments/"):
                rel = url.removeprefix("/attachments/").strip()
                if rel:
                    candidate = (attachments_root / rel).resolve()
                    if candidate.is_relative_to(attachments_root) and candidate.is_file():
                        candidate.unlink(missing_ok=True)
                        removed.append(url)
        return removed

    @classmethod
    async def soft_delete_item(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        user_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Soft-delete an item and record a `soft_delete` AuditLog entry."""
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found.")
        assert item.id is not None
        snapshot = await cls._build_item_snapshot(session, item)
        code = item.code or f"BKR:ITEM:{item_id}"
        name = item.name
        item.deleted_at = utcnow()
        item.deleted_by_user_id = user_id
        item.updated_at = utcnow()
        audit = AuditLog(
            entity_type="item",
            entity_id=item.id,
            entity_label=f"{code} — {name}"[:255],
            plugin_type=item.plugin_type,
            action="soft_delete",
            user_id=user_id,
            snapshot_json=snapshot,
            reason=(reason or "").strip() or None,
        )
        session.add(audit)
        await session.commit()
        await session.refresh(item)
        return {"deleted_id": item_id, "code": code, "name": name, "soft_deleted": True}

    @classmethod
    async def restore_item(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        user_id: int | None = None,
        reason: str | None = None,
    ) -> Item:
        """Restore a soft-deleted item and record a `restore` AuditLog entry."""
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is None:
            raise ValueError(f"Deleted item {item_id} not found.")
        assert item.id is not None
        snapshot = await cls._build_item_snapshot(session, item)
        code = item.code or f"BKR:ITEM:{item_id}"
        item.deleted_at = None
        item.deleted_by_user_id = None
        item.updated_at = utcnow()
        audit = AuditLog(
            entity_type="item",
            entity_id=item.id,
            entity_label=f"{code} — {item.name}"[:255],
            plugin_type=item.plugin_type,
            action="restore",
            user_id=user_id,
            snapshot_json=snapshot,
            reason=(reason or "").strip() or None,
        )
        session.add(audit)
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def purge_item(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        user_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Permanently delete a soft-deleted item, its dependent rows and files, and log `hard_delete`."""
        item = await session.get(Item, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found.")
        if item.deleted_at is None:
            raise ValueError(f"Item {item_id} must be soft-deleted before purging.")
        assert item.id is not None
        snapshot = await cls._build_item_snapshot(session, item)
        code = item.code or f"BKR:ITEM:{item_id}"
        name = item.name
        plugin_type = item.plugin_type
        file_urls: list[str] = []
        if item.image_path:
            file_urls.append(item.image_path)
        if item.crop_image_path:
            file_urls.append(item.crop_image_path)
        for att in item.attachments or []:
            if isinstance(att, str) and att:
                file_urls.append(att)

        await cls._delete_item_dependents(session, item_id)
        await session.flush()
        await session.delete(item)
        audit = AuditLog(
            entity_type="item",
            entity_id=item_id,
            entity_label=f"{code} — {name}"[:255],
            plugin_type=plugin_type,
            action="hard_delete",
            user_id=user_id,
            snapshot_json=snapshot,
            reason=(reason or "").strip() or None,
        )
        session.add(audit)
        await session.commit()
        removed_files = await cls._cleanup_item_files(session, file_urls)
        return {
            "purged_id": item_id,
            "code": code,
            "name": name,
            "removed_files": removed_files,
        }

    @classmethod
    async def _delete_item_dependents(cls, session: AsyncSession, item_id: int) -> None:
        """Delete or unlink all dependent rows referencing `items.id` before hard-deleting an item."""
        await session.execute(delete(ItemEvent).where(ItemEvent.item_id == item_id))
        await session.execute(delete(StockTransaction).where(StockTransaction.item_id == item_id))
        await session.execute(delete(ItemStock).where(ItemStock.item_id == item_id))
        await session.execute(delete(ProjectBomItem).where(ProjectBomItem.item_id == item_id))
        await session.execute(delete(PartLensExportQueue).where(PartLensExportQueue.item_id == item_id))
        await session.execute(
            update(AmsEventQueue)
            .where(AmsEventQueue.matched_item_id == item_id)
            .values(matched_item_id=None)
        )
        await session.execute(
            update(PcbAnalysis)
            .where(PcbAnalysis.item_id == item_id)
            .values(item_id=None)
        )

    @classmethod
    async def bulk_restore_items(
        cls,
        session: AsyncSession,
        item_ids: list[int],
        *,
        user_id: int | None = None,
        allowed_plugins: set[str] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Restore multiple soft-deleted items and record one `restore` AuditLog entry per item."""
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in item_ids:
            try:
                iid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if iid > 0 and iid not in seen:
                seen.add(iid)
                unique_ids.append(iid)

        restored_ids: list[int] = []
        skipped_ids: list[int] = []
        norm_reason = (reason or "").strip() or None
        now = utcnow()

        for iid in unique_ids:
            item = await session.get(Item, iid)
            if item is None or item.deleted_at is None:
                skipped_ids.append(iid)
                continue
            norm_plugin = (item.plugin_type or "electronics").strip().lower()
            if allowed_plugins is not None and norm_plugin not in allowed_plugins:
                skipped_ids.append(iid)
                continue
            assert item.id is not None
            snapshot = await cls._build_item_snapshot(session, item)
            code = item.code or f"BKR:ITEM:{iid}"
            item.deleted_at = None
            item.deleted_by_user_id = None
            item.updated_at = now
            session.add(
                AuditLog(
                    entity_type="item",
                    entity_id=item.id,
                    entity_label=f"{code} — {item.name}"[:255],
                    plugin_type=item.plugin_type,
                    action="restore",
                    user_id=user_id,
                    snapshot_json=snapshot,
                    reason=norm_reason,
                )
            )
            restored_ids.append(item.id)

        if restored_ids:
            await session.commit()

        return {
            "restored_count": len(restored_ids),
            "skipped_count": len(skipped_ids),
            "restored_ids": restored_ids,
            "skipped_ids": skipped_ids,
        }

    @classmethod
    async def bulk_purge_items(
        cls,
        session: AsyncSession,
        item_ids: list[int],
        *,
        user_id: int | None = None,
        allowed_plugins: set[str] | None = None,
        force: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Permanently delete multiple soft-deleted items, their files, and log `hard_delete`."""
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in item_ids:
            try:
                iid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if iid > 0 and iid not in seen:
                seen.add(iid)
                unique_ids.append(iid)

        bom_counts: dict[int, int] = {}
        if unique_ids and not force:
            for iid, cnt in (
                await session.execute(
                    select(ProjectBomItem.item_id, func.count(ProjectBomItem.id))
                    .where(ProjectBomItem.item_id.in_(unique_ids))
                    .group_by(ProjectBomItem.item_id)
                )
            ).all():
                bom_counts[int(iid)] = int(cnt or 0)

        purged_ids: list[int] = []
        skipped_ids: list[int] = []
        bom_blocked_ids: list[int] = []
        all_file_urls: list[str] = []
        norm_reason = (reason or "").strip() or None

        for iid in unique_ids:
            item = await session.get(Item, iid)
            if item is None or item.deleted_at is None:
                skipped_ids.append(iid)
                continue
            norm_plugin = (item.plugin_type or "electronics").strip().lower()
            if allowed_plugins is not None and norm_plugin not in allowed_plugins:
                skipped_ids.append(iid)
                continue
            if not force and bom_counts.get(iid, 0) > 0:
                skipped_ids.append(iid)
                bom_blocked_ids.append(iid)
                continue

            assert item.id is not None
            snapshot = await cls._build_item_snapshot(session, item)
            code = item.code or f"BKR:ITEM:{iid}"
            name = item.name
            plugin_type = item.plugin_type
            if item.image_path:
                all_file_urls.append(item.image_path)
            if item.crop_image_path:
                all_file_urls.append(item.crop_image_path)
            for att in item.attachments or []:
                if isinstance(att, str) and att:
                    all_file_urls.append(att)

            await cls._delete_item_dependents(session, iid)
            await session.flush()
            await session.delete(item)
            session.add(
                AuditLog(
                    entity_type="item",
                    entity_id=iid,
                    entity_label=f"{code} — {name}"[:255],
                    plugin_type=plugin_type,
                    action="hard_delete",
                    user_id=user_id,
                    snapshot_json=snapshot,
                    reason=norm_reason,
                )
            )
            purged_ids.append(iid)

        removed_files: list[str] = []
        if purged_ids:
            await session.commit()
            removed_files = await cls._cleanup_item_files(session, all_file_urls)

        return {
            "purged_count": len(purged_ids),
            "skipped_count": len(skipped_ids),
            "bom_blocked_count": len(bom_blocked_ids),
            "purged_ids": purged_ids,
            "skipped_ids": skipped_ids,
            "bom_blocked_ids": bom_blocked_ids,
            "removed_files": removed_files,
        }

    @classmethod
    async def delete_item(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        user_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await cls.soft_delete_item(session, item_id, user_id=user_id, reason=reason)

    @classmethod
    async def list_deleted_items(
        cls,
        session: AsyncSession,
        *,
        plugin_type: str | None = None,
        allowed_plugins: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        stmt = (
            select(Item, User)
            .outerjoin(User, Item.deleted_by_user_id == User.id)
            .where(Item.deleted_at.is_not(None))
            .order_by(Item.deleted_at.desc(), Item.id.desc())
        )
        if plugin_type and plugin_type.strip().lower() not in ("", "all"):
            norm = plugin_type.strip().lower()
            stmt = stmt.where(func.lower(Item.plugin_type) == norm)

        rows = (await session.execute(stmt)).all()
        item_ids = [item.id for item, _ in rows if item.id is not None]
        stock_totals: dict[int, float] = {}
        bom_counts: dict[int, int] = {}
        if item_ids:
            for iid, qty in (
                await session.execute(
                    select(ItemStock.item_id, func.coalesce(func.sum(ItemStock.quantity), 0.0))
                    .where(ItemStock.item_id.in_(item_ids))
                    .group_by(ItemStock.item_id)
                )
            ).all():
                stock_totals[int(iid)] = float(qty or 0.0)
            for iid, cnt in (
                await session.execute(
                    select(ProjectBomItem.item_id, func.count(ProjectBomItem.id))
                    .where(ProjectBomItem.item_id.in_(item_ids))
                    .group_by(ProjectBomItem.item_id)
                )
            ).all():
                bom_counts[int(iid)] = int(cnt or 0)

        out: list[dict[str, Any]] = []
        for item, del_user in rows:
            assert item.id is not None
            norm_p = (item.plugin_type or "electronics").strip().lower()
            if allowed_plugins is not None and norm_p not in allowed_plugins:
                continue
            total_stock = stock_totals.get(item.id, 0.0) + max(0.0, float(item.unassigned_quantity or 0.0))
            out.append(
                {
                    "id": item.id,
                    "code": item.code or f"BKR:ITEM:{item.id}",
                    "name": item.name,
                    "plugin_type": norm_p,
                    "unit": item.unit,
                    "total_stock": total_stock,
                    "bom_count": bom_counts.get(item.id, 0),
                    "deleted_at": item.deleted_at,
                    "deleted_by_username": del_user.username if del_user else None,
                    "deleted_by_display": del_user.display_name if del_user else None,
                }
            )
        return out

    @classmethod
    async def list_audit_logs(
        cls,
        session: AsyncSession,
        *,
        plugin_type: str | None = None,
        action: str | None = None,
        allowed_plugins: set[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        stmt = (
            select(AuditLog, User)
            .outerjoin(User, AuditLog.user_id == User.id)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(max(1, min(limit, 500)))
        )
        if plugin_type and plugin_type.strip().lower() not in ("", "all"):
            stmt = stmt.where(func.lower(AuditLog.plugin_type) == plugin_type.strip().lower())
        if action and action.strip().lower() not in ("", "all"):
            stmt = stmt.where(AuditLog.action == action.strip().lower())

        rows = (await session.execute(stmt)).all()
        out: list[dict[str, Any]] = []
        for log, actor in rows:
            norm_p = (log.plugin_type or "electronics").strip().lower()
            if allowed_plugins is not None and norm_p not in allowed_plugins:
                continue
            out.append(
                {
                    "id": log.id,
                    "entity_type": log.entity_type,
                    "entity_id": log.entity_id,
                    "entity_label": log.entity_label,
                    "plugin_type": norm_p,
                    "action": log.action,
                    "user_id": log.user_id,
                    "username": actor.username if actor else None,
                    "user_display": actor.display_name if actor else None,
                    "reason": log.reason,
                    "snapshot_json": log.snapshot_json,
                    "created_at": log.created_at,
                }
            )
        return out

    @classmethod
    async def adjust_stock(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        storage_location_id: int,
        user_id: int,
        delta: float = 0.0,
        set_quantity: float | None = None,
        fill_level: FillLevel | None = None,
        reason: TransactionReason = TransactionReason.USAGE,
        note: str | None = None,
    ) -> ItemStock:
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found")
        location = await session.get(StorageLocation, storage_location_id)
        if location is None:
            raise ValueError(f"StorageLocation {storage_location_id} not found")

        stmt = select(ItemStock).where(
            ItemStock.item_id == item_id,
            ItemStock.storage_location_id == storage_location_id,
        )
        stock = (await session.execute(stmt)).scalar_one_or_none()
        was_new_location = stock is None
        old_qty = stock.quantity if stock is not None else 0.0
        if stock is None:
            stock = ItemStock(
                item_id=item_id,
                storage_location_id=storage_location_id,
                quantity=0.0,
            )
            session.add(stock)
            await session.flush()

        if set_quantity is not None:
            new_qty = max(0.0, float(set_quantity))
            effective_delta = new_qty - old_qty
        else:
            new_qty = max(0.0, old_qty + float(delta))
            effective_delta = new_qty - old_qty

        unassigned_qty = max(0.0, float(item.unassigned_quantity or 0.0))
        if was_new_location and effective_delta > 0.0 and unassigned_qty > 0.0:
            transferred = min(unassigned_qty, effective_delta)
            item.unassigned_quantity = max(0.0, unassigned_qty - transferred)

        stock.quantity = new_qty
        if fill_level is not None:
            stock.fill_level = fill_level
        stock.updated_at = utcnow()
        item.updated_at = utcnow()

        tx: StockTransaction | None = None
        if effective_delta != 0.0 or fill_level is not None:
            tx = StockTransaction(
                item_id=item_id,
                storage_location_id=storage_location_id,
                user_id=user_id,
                delta=effective_delta,
                reason=reason,
                note=note,
            )
            session.add(tx)

        await session.flush()
        if tx is not None:
            delta_str = f"{'+' if effective_delta > 0 else ''}{effective_delta:g}"
            ev_summary = f"{location.name} · {reason.value} ({delta_str} {item.unit})"
            if note:
                ev_summary = f"{ev_summary} — {note}"
            await ItemEventService.record_event(
                session,
                item_id=item_id,
                event_type="stock",
                summary=ev_summary,
                actor_user_id=user_id,
                details={
                    "tx_id": tx.id,
                    "location": location.name,
                    "delta": effective_delta,
                    "unit": item.unit,
                    "reason": reason.value,
                    "note": note,
                },
            )
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(stock)
        return stock

    @classmethod
    async def adjust_unassigned_stock(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        delta: float = 0.0,
        set_quantity: float | None = None,
    ) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found")
        old_qty = max(0.0, float(item.unassigned_quantity or 0.0))
        if set_quantity is not None:
            new_qty = max(0.0, float(set_quantity))
        else:
            new_qty = max(0.0, old_qty + float(delta))
        item.unassigned_quantity = new_qty
        item.updated_at = utcnow()
        await session.flush()
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(item)
        return item

    @staticmethod
    async def recalculate_restock_flag(session: AsyncSession, item: Item) -> None:
        assert item.id is not None
        stmt = select(ItemStock).where(ItemStock.item_id == item.id)
        stocks = list((await session.execute(stmt)).scalars().all())
        unassigned_qty = max(0.0, float(item.unassigned_quantity or 0.0))
        total_qty = sum(s.quantity for s in stocks) + unassigned_qty
        attr_fill = str((item.attributes or {}).get("fill_level") or "").strip().upper()
        has_low_fill = any(s.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for s in stocks) or (
            not stocks and attr_fill in ("LOW", "EMPTY")
        )
        below_min = item.min_quantity > 0 and total_qty <= item.min_quantity
        zero_with_stock_row = bool(stocks) and total_qty <= 0 and item.min_quantity >= 0

        if has_low_fill or below_min or (zero_with_stock_row and item.min_quantity > 0):
            if item.restock_status == RestockStatus.OK:
                item.restock_status = RestockStatus.NEEDED
                try:
                    from app.services.integrations.home_assistant_service import HomeAssistantService
                    from app.services.settings_service import SettingsService

                    ha_cfg = await SettingsService.get_effective_ha_config(session)
                    HomeAssistantService.schedule_event_from_cfg(
                        ha_cfg,
                        "low_stock",
                        {
                            "item_id": item.id,
                            "item_code": item.code or "",
                            "item_name": item.name,
                            "plugin_type": item.plugin_type,
                            "quantity": total_qty,
                            "min_quantity": item.min_quantity,
                            "unit": item.unit,
                            "restock_status": item.restock_status.value,
                        },
                    )
                except Exception:
                    pass
                try:
                    from app.services.notifications import NotificationService

                    NotificationService.schedule_event(
                        "low_stock",
                        f"Low stock: {item.name}",
                        f"{item.name} is at {total_qty:g} {item.unit} (min: {item.min_quantity:g} {item.unit}).",
                        payload={
                            "item_id": item.id,
                            "item_code": item.code or "",
                            "item_name": item.name,
                            "quantity": total_qty,
                            "min_quantity": item.min_quantity,
                            "unit": item.unit,
                        },
                    )
                except Exception:
                    pass
        else:
            if item.restock_status == RestockStatus.NEEDED and not has_low_fill and total_qty > item.min_quantity:
                item.restock_status = RestockStatus.OK

    @classmethod
    async def get_item_summary(
        cls,
        session: AsyncSession,
        item_id: int,
        *,
        locale: str = "en",
        include_deleted: bool = False,
    ) -> ItemSummaryView | None:
        item = await session.get(Item, item_id)
        if item is None or (not include_deleted and item.deleted_at is not None):
            return None
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session, locale=locale)
        stmt = (
            select(ItemStock, StorageLocation)
            .join(StorageLocation, ItemStock.storage_location_id == StorageLocation.id)
            .where(ItemStock.item_id == item_id)
            .order_by(StorageLocation.name)
        )
        rows = (await session.execute(stmt)).all()
        stocks = [
            (st, loc, loc_crumbs.get(loc.id or 0, loc.name))
            for st, loc in rows
        ]
        unassigned_qty = max(0.0, float(item.unassigned_quantity or 0.0))
        total_qty = sum(st.quantity for st, _, _ in stocks) + unassigned_qty
        attr_fill = str((item.attributes or {}).get("fill_level") or "").strip().upper()
        has_low_fill = any(st.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for st, _, _ in stocks) or (
            not stocks and attr_fill in ("LOW", "EMPTY")
        )
        is_low = (
            item.restock_status in (RestockStatus.NEEDED, RestockStatus.ORDERED)
            or (item.min_quantity > 0 and total_qty <= item.min_quantity)
            or has_low_fill
        )
        cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else "—"
        return ItemSummaryView(
            item=item,
            category_path=cat_str,
            total_quantity=total_qty,
            stocks=stocks,
            is_low_stock=is_low,
            unassigned_quantity=unassigned_qty,
        )

    @staticmethod
    def parse_search_query(raw_query: str) -> ParsedSearchQuery:
        """Parse inline Omni-Search prefixes (class:ic, type:filament, loc:42) + free text."""
        parsed = ParsedSearchQuery(raw=raw_query or "")
        if not raw_query or not raw_query.strip():
            return parsed

        for token in raw_query.strip().split():
            if ":" in token and not token.upper().startswith("BKR:"):
                prefix, val = token.split(":", 1)
                p_low = prefix.strip().lower()
                v_clean = val.strip()
                if not v_clean:
                    continue
                v_low = v_clean.lower()
                if p_low == "class":
                    parsed.class_filters.append(v_low)
                    continue
                if p_low in ("type", "domain"):
                    mapped = _DOMAIN_TYPE_ALIASES.get(v_low, v_low)
                    parsed.type_filters.append(mapped)
                    continue
                if p_low in ("loc", "bin", "location"):
                    cleaned_loc = re.sub(r"^bkr:loc:", "", v_low, flags=re.IGNORECASE)
                    if cleaned_loc.isdigit():
                        parsed.loc_ids.append(int(cleaned_loc))
                    else:
                        parsed.loc_terms.append(v_low)
                    continue
                if p_low == "rating":
                    if v_low in ("unrated", "none", "0"):
                        parsed.rating_unrated = True
                        parsed.rating_min = None
                        continue
                    m_rat = re.fullmatch(r"(?:>=)?(\d+(?:[.,]\d+)?)\+?", v_low)
                    if m_rat:
                        try:
                            parsed.rating_min = float(m_rat.group(1).replace(",", "."))
                            parsed.rating_unrated = False
                            continue
                        except ValueError:
                            pass
            parsed.free_terms.append(token.lower())
        return parsed

    @staticmethod
    def _matches_class_filter(
        item: Item,
        cat_str: str,
        class_token: str,
        *,
        cat_slug: str = "",
    ) -> bool:
        attrs = item.attributes or {}
        item_plugin = (item.plugin_type or "electronics").strip().lower()
        slug_low = (cat_slug or "").strip().lower()

        if item_plugin == "filament":
            mat = str(attrs.get("material") or "").strip().lower()
            mat_label = str(attrs.get("material_label") or "").strip().lower()
            if mat:
                mat_tokens = re.split(r"[\s/+,_-]+", f"{mat} {mat_label}")
                return class_token in mat_tokens or mat.startswith(class_token)
            if slug_low == f"filament.{class_token}":
                return True
            if class_token in ("abs", "asa") and slug_low == "filament.abs_asa":
                return True
            if class_token in ("pa", "pc") and slug_low == "filament.engineering":
                return True
            return class_token in (cat_str or "").lower()

        if item_plugin == "fasteners":
            if re.fullmatch(r"m\d+(?:\.\d+)?", class_token):
                thread_val = str(attrs.get("thread") or "").strip().lower()
                hay = f"{thread_val} {item.name or ''}".lower()
                return bool(
                    re.search(
                        rf"(?<![a-z0-9]){re.escape(class_token)}(?![0-9.])",
                        hay,
                    )
                )
            fastener_slug_map = {
                "screws_bolts": "fasteners.screws_bolts",
                "nuts": "fasteners.nuts",
                "washers": "fasteners.washers",
                "standoffs_spacers": "fasteners.standoffs_spacers",
                "inserts_rivets": "fasteners.inserts_rivets",
            }
            target_slug = fastener_slug_map.get(class_token)
            if target_slug and (
                slug_low == target_slug or slug_low.startswith(target_slug + ".")
            ):
                return True
            fastener_terms = {
                "screws_bolts": ("screw", "bolt", "schraube", "bolzen"),
                "nuts": ("nut", "mutter", "muttern"),
                "washers": ("washer", "shim", "unterlegscheibe", "federring", "scheibe"),
                "standoffs_spacers": ("standoff", "spacer", "abstandsbolzen", "distanz"),
                "inserts_rivets": ("insert", "rivet", "gewindeeinsatz", "niet"),
            }.get(class_token, (class_token,))
            blob = f"{item.name or ''} {item.description or ''} {cat_str or ''}".lower()
            return any(t in blob for t in fastener_terms)

        if item_plugin == "literature":
            if class_token == "on_shelf":
                return item.lent_to_user_id is None
            if class_token == "lent_out":
                return item.lent_to_user_id is not None
            lit_slug_map = {
                "technical": "literature.technical",
                "science": "literature.science",
                "music": "literature.music",
                "maker": "literature.technical.maker",
                "non_fiction": "literature.non_fiction",
                "fiction": "literature.fiction",
            }
            target_slug = lit_slug_map.get(class_token)
            if target_slug:
                if slug_low == target_slug or slug_low.startswith(target_slug + "."):
                    return True
                if slug_low:
                    return False
            lit_terms = {
                "technical": ("technical", "engineering", "fachbuch", "technik"),
                "science": ("science", "wissenschaft"),
                "music": ("music", "audio", "musik"),
                "maker": ("maker", "diy"),
                "non_fiction": ("non-fiction", "non_fiction", "sachbuch"),
                "fiction": ("fiction & novels", "belletristik", "roman"),
            }.get(class_token, (class_token,))
            blob = f"{cat_str or ''} {item.name or ''}".lower()
            return any(t in blob for t in lit_terms)

        if item_plugin != "electronics":
            from app.services.plugin_service import get_plugin_loader_service

            plugin_loader = get_plugin_loader_service()
            match_rule = plugin_loader.get_quick_filter_pill_match(
                item_plugin,
                class_token,
            )
            if match_rule is not None:
                if match_rule.lending_status == "on_shelf":
                    return item.lent_to_user_id is None
                if match_rule.lending_status == "lent_out":
                    return item.lent_to_user_id is not None
                if match_rule.category_slug:
                    return slug_low == match_rule.category_slug or slug_low.startswith(
                        match_rule.category_slug + "."
                    )
                if match_rule.attribute:
                    raw_val = attrs.get(match_rule.attribute)
                    if raw_val is None:
                        return False
                    target_val = (
                        match_rule.value
                        if match_rule.value is not None
                        else class_token
                    ).strip().lower()
                    if isinstance(raw_val, list):
                        norm_items = [str(v).strip().lower() for v in raw_val if v is not None]
                        if match_rule.mode == "exact":
                            return target_val in norm_items
                        if match_rule.mode == "contains":
                            return any(target_val in v for v in norm_items)
                        if match_rule.mode == "regex":
                            return any(re.search(target_val, v) for v in norm_items)
                        return any(
                            v == target_val or target_val in re.split(r"[\s/+,_-]+", v)
                            for v in norm_items
                        )
                    val_low = str(raw_val).strip().lower()
                    if match_rule.mode == "exact":
                        return val_low == target_val
                    if match_rule.mode == "contains":
                        return target_val in val_low
                    if match_rule.mode == "regex":
                        return bool(re.search(target_val, val_low))
                    tokens = re.split(r"[\s/+,_-]+", val_low)
                    return val_low == target_val or target_val in tokens

            plugin = plugin_loader.get_plugin(item_plugin)
            if plugin and plugin.quick_filters.dynamic_attribute:
                raw_dyn = attrs.get(plugin.quick_filters.dynamic_attribute)
                if raw_dyn is None:
                    return False
                val_low = str(raw_dyn).strip().lower()
                tokens = re.split(r"[\s/+,_-]+", val_low)
                return val_low == class_token or class_token in tokens

        explicit_cls = str(attrs.get("component_class") or "").strip().lower()
        subgroup = str(attrs.get("ic_subgroup") or "").strip().lower()
        if explicit_cls == class_token or subgroup == class_token:
            return True
        if class_token in ("logic", "analog", "mcu", "special") and subgroup == class_token:
            return True

        blob = " ".join(
            [
                item.name or "",
                item.description or "",
                cat_str or "",
                explicit_cls,
                subgroup,
                str(attrs.get("package") or ""),
                str(attrs.get("footprint") or ""),
                str(attrs.get("mpn") or ""),
                str(attrs.get("value") or ""),
            ]
        ).lower()
        synonyms = _CLASS_SYNONYMS.get(class_token)
        if synonyms:
            return any(syn in blob for syn in synonyms)
        return class_token in blob

    @classmethod
    async def search_items(
        cls,
        session: AsyncSession,
        query: str = "",
        category_id: int | None = None,
        location_id: int | None = None,
        plugin_type: str | None = None,
        class_filter: str | None = None,
        color_group: str | None = None,
        *,
        locale: str = "en",
    ) -> list[ItemSummaryView]:
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session, locale=locale)
        cat_paths_en = await cls.build_category_paths(session, locale="en")
        cat_paths_de = await cls.build_category_paths(session, locale="de")
        all_cats = await cls.list_categories(session)
        cat_search_blobs: dict[int, str] = {}
        cat_slugs: dict[int, str] = {}
        for c in all_cats:
            if c.id is not None:
                cat_slugs[c.id] = c.slug or ""
                cat_search_blobs[c.id] = " ".join(
                    [
                        " ".join(cat_paths_en.get(c.id, [])),
                        " ".join(cat_paths_de.get(c.id, [])),
                        c.slug or "",
                        " ".join(str(a) for a in (c.aliases or [])),
                    ]
                )
        parsed_q = cls.parse_search_query(query)

        items_stmt = (
            select(Item)
            .where(Item.deleted_at.is_(None))
            .order_by(Item.updated_at.desc(), Item.id.desc())
        )
        if category_id is not None:
            subtree_ids = {category_id} | await cls.get_descendant_category_ids(session, category_id)
            items_stmt = items_stmt.where(Item.category_id.in_(subtree_ids))
        if plugin_type and plugin_type.strip().lower() not in ("", "all"):
            norm_plugin = _DOMAIN_TYPE_ALIASES.get(
                plugin_type.strip().lower(),
                plugin_type.strip().lower(),
            )
            items_stmt = items_stmt.where(func.lower(Item.plugin_type) == norm_plugin)
        all_items = list((await session.execute(items_stmt)).scalars().all())

        stocks_stmt = select(ItemStock, StorageLocation).join(
            StorageLocation, ItemStock.storage_location_id == StorageLocation.id
        )
        all_stocks = (await session.execute(stocks_stmt)).all()
        stocks_by_item: dict[int, list[tuple[ItemStock, StorageLocation, str]]] = {}
        for st, loc in all_stocks:
            stocks_by_item.setdefault(st.item_id, []).append(
                (st, loc, loc_crumbs.get(loc.id or 0, loc.name))
            )

        eff_class_filters = list(parsed_q.class_filters)
        if class_filter and class_filter.strip().lower() not in ("", "all"):
            eff_class_filters.append(class_filter.strip().lower())
        norm_color_group = (color_group or "").strip().lower()
        if norm_color_group in ("", "all"):
            norm_color_group = ""

        if norm_color_group or (plugin_type and plugin_type.strip().lower() == "filament"):
            from plugins.filament.color_groups import (
                classify_color_group,
                get_color_group_search_terms,
            )
            from plugins.filament.schema import normalize_hex
        else:
            classify_color_group = None  # type: ignore[assignment]
            get_color_group_search_terms = None  # type: ignore[assignment]
            normalize_hex = None  # type: ignore[assignment]

        location_subtree_ids: set[int] | None = None
        if location_id is not None:
            location_subtree_ids = {location_id} | await cls.get_descendant_location_ids(
                session, location_id
            )

        results: list[ItemSummaryView] = []
        for item in all_items:
            assert item.id is not None
            item_plugin = (item.plugin_type or "electronics").lower()
            if parsed_q.type_filters and item_plugin not in parsed_q.type_filters:
                continue

            item_stocks = stocks_by_item.get(item.id, [])
            if location_subtree_ids is not None and not any(
                loc.id in location_subtree_ids for _, loc, _ in item_stocks
            ):
                continue
            if parsed_q.loc_ids and not any(
                loc.id in parsed_q.loc_ids for _, loc, _ in item_stocks
            ):
                continue

            cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else ""
            cat_slug = cat_slugs.get(item.category_id or 0, "")
            cat_bilingual_blob = cat_search_blobs.get(item.category_id or 0, cat_str)
            locs_blob = " ".join(
                f"{loc.name} {loc.code or ''} bkr:loc:{loc.id} {crumb}"
                for _, loc, crumb in item_stocks
            ).lower()
            if parsed_q.loc_terms and not all(lt in locs_blob for lt in parsed_q.loc_terms):
                continue

            if eff_class_filters and not all(
                cls._matches_class_filter(
                    item,
                    cat_bilingual_blob,
                    cf,
                    cat_slug=cat_slug,
                )
                for cf in eff_class_filters
            ):
                continue

            attrs = item.attributes or {}
            item_color_group: str | None = None
            if item_plugin == "filament":
                if classify_color_group is None:
                    from plugins.filament.color_groups import (
                        classify_color_group,
                        get_color_group_search_terms,
                    )
                    from plugins.filament.schema import normalize_hex
                item_color_group = classify_color_group(
                    attrs.get("color_hex"),
                    attrs.get("color_name"),
                )
            if norm_color_group and (item_plugin != "filament" or item_color_group != norm_color_group):
                continue

            if parsed_q.free_terms:
                plugin_loader = get_plugin_loader_service()
                non_searchable_keys = plugin_loader.get_non_searchable_attribute_keys(item_plugin)
                attr_normalizers = plugin_loader.get_attribute_search_normalizers(item_plugin)
                searchable_parts: list[str] = []
                extra_terms: list[str] = []
                for k, v in attrs.items():
                    if k in non_searchable_keys:
                        continue
                    v_str = (
                        " ".join(str(x) for x in v)
                        if isinstance(v, (list, tuple))
                        else str(v)
                    )
                    searchable_parts.append(v_str)
                    norm_mode = attr_normalizers.get(k)
                    if norm_mode == "strip_hyphens" and v_str.strip():
                        extra_terms.append(re.sub(r"[-\s]", "", v_str.strip()))
                    elif norm_mode == "compact_whitespace" and v_str.strip():
                        extra_terms.append(re.sub(r"\s+", "", v_str.strip()))
                attrs_blob = " ".join(searchable_parts)
                if item_plugin == "filament":
                    ams_slot_val = attrs.get("ams_slot")
                    if ams_slot_val is not None and str(ams_slot_val).strip():
                        s_val = str(ams_slot_val).strip()
                        extra_terms.append(f"slot {s_val} ams-{s_val} ams {s_val}")
                    raw_hex = str(attrs.get("color_hex") or "").strip()
                    if raw_hex:
                        stripped_hex = raw_hex.lstrip("#")
                        extra_terms.extend([raw_hex, stripped_hex, f"#{stripped_hex}"])
                        norm_h = normalize_hex(raw_hex) if normalize_hex else None
                        if norm_h:
                            extra_terms.extend([norm_h, norm_h.lstrip("#")])
                    if item_color_group and get_color_group_search_terms:
                        extra_terms.extend(get_color_group_search_terms(item_color_group))
                elif item_plugin == "fasteners":
                    th = str(attrs.get("thread") or "").strip()
                    ln = str(attrs.get("length") or "").strip()
                    if ln:
                        ln_compact = re.sub(r"\s+", "", ln)
                        extra_terms.append(ln_compact)
                        if th:
                            ln_num = re.sub(r"mm$", "", ln_compact, flags=re.IGNORECASE)
                            extra_terms.append(f"{th}x{ln_num} {th}x{ln_compact}")
                elif item_plugin == "literature":
                    isbn_val = str(attrs.get("isbn") or "").strip()
                    if isbn_val:
                        extra_terms.append(re.sub(r"[-\s]", "", isbn_val))

                haystack = " ".join(
                    [
                        item.name,
                        item.code or "",
                        item.description or "",
                        cat_str,
                        cat_bilingual_blob,
                        attrs_blob,
                        locs_blob,
                        *extra_terms,
                    ]
                ).lower()
                if not all(term in haystack for term in parsed_q.free_terms):
                    continue

            unassigned_qty = max(0.0, float(item.unassigned_quantity or 0.0))
            total_qty = sum(st.quantity for st, _, _ in item_stocks) + unassigned_qty
            attr_fill = str((item.attributes or {}).get("fill_level") or "").strip().upper()
            has_low_fill = any(
                st.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for st, _, _ in item_stocks
            ) or (not item_stocks and attr_fill in ("LOW", "EMPTY"))
            is_low = (
                item.restock_status in (RestockStatus.NEEDED, RestockStatus.ORDERED)
                or (item.min_quantity > 0 and total_qty <= item.min_quantity)
                or has_low_fill
            )
            results.append(
                ItemSummaryView(
                    item=item,
                    category_path=cat_str or "—",
                    total_quantity=total_qty,
                    stocks=item_stocks,
                    is_low_stock=is_low,
                    unassigned_quantity=unassigned_qty,
                )
            )
        return results

    @staticmethod
    def matches_status_filter(
        summary: ItemSummaryView,
        status_cfg: dict[str, Any],
    ) -> bool:
        """Evaluate the domain-configured status toggle against an ItemSummaryView."""
        mode = str(status_cfg.get("mode") or "low_stock").strip().lower()
        if mode == "hidden":
            return True
        if mode == "borrowed":
            return summary.item.lent_to_user_id is not None
        if mode == "attribute":
            attr_key = str(status_cfg.get("attribute") or "").strip()
            if not attr_key:
                return True
            raw_val = (summary.item.attributes or {}).get(attr_key)
            expected = status_cfg.get("value")
            if expected is not None:
                return str(raw_val or "").strip().lower() == str(expected).strip().lower()
            if isinstance(raw_val, bool):
                return raw_val
            return bool(raw_val is not None and str(raw_val).strip())
        return summary.is_low_stock

    @staticmethod
    def filter_and_sort_summaries(
        items: list[ItemSummaryView],
        *,
        sort_by: str = "updated_desc",
        min_rating: str = "",
        ratings_map: dict[int, dict[str, Any]] | None = None,
    ) -> list[ItemSummaryView]:
        """Apply optional rating filtering and domain-aware sorting to item summaries."""
        filtered = list(items)
        rmap = ratings_map or {}
        clean_rating = (min_rating or "").strip().lower()
        if clean_rating == "unrated":
            filtered = [
                s for s in filtered
                if (rmap.get(s.item.id or -1, {}).get("count") or 0) == 0
            ]
        elif clean_rating:
            try:
                threshold = float(clean_rating)
            except ValueError:
                threshold = None
            if threshold is not None:
                filtered = [
                    s for s in filtered
                    if (
                        (rmap.get(s.item.id or -1, {}).get("avg") is not None)
                        and float(rmap[s.item.id]["avg"]) >= threshold
                    )
                ]

        clean_sort = (sort_by or "updated_desc").strip().lower()
        if clean_sort == "name_asc":
            filtered.sort(key=lambda s: (s.item.name or "").lower())
        elif clean_sort == "name_desc":
            filtered.sort(key=lambda s: (s.item.name or "").lower(), reverse=True)
        elif clean_sort == "quantity_asc":
            filtered.sort(key=lambda s: (s.total_quantity, (s.item.name or "").lower()))
        elif clean_sort == "quantity_desc":
            filtered.sort(key=lambda s: (-s.total_quantity, (s.item.name or "").lower()))
        elif clean_sort == "rating_desc":
            def _rat_desc_key(s: ItemSummaryView) -> tuple[int, float, int]:
                info = rmap.get(s.item.id or -1, {})
                avg = info.get("avg")
                cnt = int(info.get("count") or 0)
                if avg is None or cnt <= 0:
                    return (1, 0.0, 0)
                return (0, -float(avg), -cnt)

            filtered.sort(key=_rat_desc_key)
        elif clean_sort == "rating_asc":
            def _rat_asc_key(s: ItemSummaryView) -> tuple[int, float, int]:
                info = rmap.get(s.item.id or -1, {})
                avg = info.get("avg")
                cnt = int(info.get("count") or 0)
                if avg is None or cnt <= 0:
                    return (1, 0.0, 0)
                return (0, float(avg), -cnt)

            filtered.sort(key=_rat_asc_key)

        return filtered

    @classmethod
    async def get_location_stocks(
        cls,
        session: AsyncSession,
        location_id: int,
        *,
        locale: str = "en",
        include_descendants: bool = False,
    ) -> list[StockRowView]:
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session, locale=locale)
        target_loc = await session.get(StorageLocation, location_id)
        target_loc_ids = [location_id]
        if include_descendants:
            desc_ids = await cls.get_descendant_location_ids(session, location_id)
            if desc_ids:
                target_loc_ids.extend(sorted(desc_ids))
        elif target_loc is not None and (
            target_loc.location_type == LocationType.COLLECTION
            or target_loc.hierarchy_type == LocationHierarchyType.COLLECTION
        ):
            child_ids_stmt = select(StorageLocation.id).where(StorageLocation.parent_id == location_id)
            child_ids = [int(cid) for cid in (await session.execute(child_ids_stmt)).scalars().all() if cid is not None]
            if child_ids:
                target_loc_ids.extend(child_ids)

        stmt = (
            select(ItemStock, Item, StorageLocation)
            .join(Item, ItemStock.item_id == Item.id)
            .join(StorageLocation, ItemStock.storage_location_id == StorageLocation.id)
            .where(Item.deleted_at.is_(None), ItemStock.storage_location_id.in_(target_loc_ids))
            .order_by(StorageLocation.id, Item.name)
        )
        rows = (await session.execute(stmt)).all()

        totals_stmt = (
            select(ItemStock.item_id, func.sum(ItemStock.quantity))
            .join(Item, ItemStock.item_id == Item.id)
            .where(Item.deleted_at.is_(None))
            .group_by(ItemStock.item_id)
        )
        totals = dict((await session.execute(totals_stmt)).all())

        out: list[StockRowView] = []
        for st, item, loc in rows:
            cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else "—"
            out.append(
                StockRowView(
                    stock=st,
                    item=item,
                    location=loc,
                    location_breadcrumb=loc_crumbs.get(loc.id or 0, loc.name),
                    category_path=cat_str,
                    total_quantity=float(totals.get(item.id, st.quantity) or 0.0)
                    + max(0.0, float(item.unassigned_quantity or 0.0)),
                )
            )
        return out

    @staticmethod
    async def list_recent_transactions(
        session: AsyncSession,
        limit: int = 12,
        item_id: int | None = None,
        location_id: int | None = None,
    ) -> list[tuple[StockTransaction, Item, StorageLocation, User]]:
        stmt = (
            select(StockTransaction, Item, StorageLocation, User)
            .join(Item, StockTransaction.item_id == Item.id)
            .join(StorageLocation, StockTransaction.storage_location_id == StorageLocation.id)
            .join(User, StockTransaction.user_id == User.id)
            .where(Item.deleted_at.is_(None))
            .order_by(StockTransaction.timestamp.desc(), StockTransaction.id.desc())
            .limit(limit)
        )
        if item_id is not None:
            stmt = stmt.where(StockTransaction.item_id == item_id)
        if location_id is not None:
            stmt = stmt.where(StockTransaction.storage_location_id == location_id)
        return list((await session.execute(stmt)).all())

    @classmethod
    async def bootstrap_starter_taxonomy(cls, session: AsyncSession) -> None:
        """Idempotently seed bilingual starter categories from `plugins/*/categories.yaml` (`is_system=True`)."""
        await CategoryResolverService.seed_all_plugins(session)
