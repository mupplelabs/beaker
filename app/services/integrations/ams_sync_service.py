"""Bambu Lab AMS slot mapping, event deduplication/upsert, and virtual location sync (#28, #17)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AmsEventQueue,
    Category,
    Item,
    ItemStock,
    LocationHierarchyType,
    LocationType,
    RestockStatus,
    StorageLocation,
    TransactionReason,
)
from app.models.entities import utcnow
from app.services.filament_service import FilamentService
from app.services.inventory_service import InventoryService
from app.services.settings_service import SettingsService
from plugins.filament.schema import (
    apply_consumption,
    format_ams_material_display,
    is_generic_color_fallback,
    lookup_bambu_filament_color,
    normalize_hex,
    normalize_material,
    resolve_color_name,
)

logger = logging.getLogger(__name__)

AMS_DEBOUNCE_SECONDS = 15.0
DEFAULT_INITIAL_SPOOL_G = 1000.0


def _clean_uid(raw: Any) -> str:
    clean = re.sub(r"[^0-9A-Fa-f]", "", str(raw or "")).upper()
    if not clean or set(clean) == {"0"} or len(clean) < 4:
        return ""
    return clean


def _norm_opt(val: str | None, *, upper: bool = False) -> str | None:
    s = (val or "").strip()
    if not s:
        return None
    return s.upper() if upper else s


class AmsSyncService:
    """Handles AMS virtual storage locations, slot mappings, debounce, and AmsEventQueue upserts."""

    debounce_seconds: float = AMS_DEBOUNCE_SECONDS
    _last_slot_events: dict[tuple[str, int], tuple[str, float]] = {}

    @classmethod
    def reset_debounce_cache(cls) -> None:
        cls._last_slot_events.clear()

    @staticmethod
    def _slot_signature(slot: Any) -> str:
        if getattr(slot, "empty", True):
            return "1||||"
        uid = _clean_uid(getattr(slot, "rfid_uid", ""))
        mat = normalize_material(getattr(slot, "material", "")) or str(
            getattr(slot, "material", "") or ""
        ).strip().upper()
        hx = normalize_hex(getattr(slot, "color_hex", "")) or ""
        vendor = str(getattr(slot, "vendor", "") or "").strip().lower()
        return f"0|{uid}|{mat}|{hx}|{vendor}"

    @classmethod
    def is_debounced(
        cls,
        *,
        printer_id: str,
        slot_index: int,
        signature: str,
        prev_signature: str | None,
        debounce_seconds: float | None = None,
    ) -> bool:
        window = cls.debounce_seconds if debounce_seconds is None else max(0.0, float(debounce_seconds))
        key = (printer_id or "default", int(slot_index))
        now_mono = time.monotonic()
        cached = cls._last_slot_events.get(key)
        if cached is not None:
            last_sig, last_ts = cached
            if last_sig == signature and (now_mono - last_ts) < window:
                return True
        elif prev_signature is not None and prev_signature == signature:
            cls._last_slot_events[key] = (signature, now_mono)
            return True
        cls._last_slot_events[key] = (signature, now_mono)
        return False

    # ------------------------------------------------------------------ Virtual AMS Locations
    @staticmethod
    def _ams_unit_slug(printer_id: str, ams_id: int = 0) -> str:
        clean_pid = (printer_id or "default").strip() or "default"
        slug = re.sub(r"[^a-z0-9-]+", "-", clean_pid.lower()).strip("-") or "default"
        slug = slug[:36].rstrip("-") or "default"
        ams_idx = max(0, int(ams_id or 0))
        if ams_idx > 0:
            return f"bambu-ams-{slug}-ams-{ams_idx}"
        return f"bambu-ams-{slug}"

    @staticmethod
    def _ams_unit_name(printer_label: str, ams_id: int = 0) -> str:
        clean_label = (printer_label or "default").strip() or "default"
        ams_idx = max(0, int(ams_id or 0))
        letter = chr(65 + ams_idx) if 0 <= ams_idx < 26 else str(ams_idx)
        if clean_label == "default":
            return "Bambu AMS" if ams_idx == 0 else f"Bambu AMS-{letter}"
        return (
            f"Bambu AMS ({clean_label})"
            if ams_idx == 0
            else f"Bambu AMS ({clean_label} · AMS-{letter})"
        )

    @classmethod
    async def sync_printer_location_names(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        serial_number: str,
        display_name: str,
    ) -> int:
        """Update only StorageLocation.name on virtual AMS unit containers when nickname changes.

        Never alters StorageLocation.id, StorageLocation.code, QR codes, or linked spools/events.
        """
        candidates = {c.strip() for c in (printer_id, serial_number) if c and c.strip()}
        if not candidates:
            return 0
        slug_prefixes = {
            f"bambu-ams-{re.sub(r'[^a-z0-9-]+', '-', c.lower()).strip('-')[:36].rstrip('-') or 'default'}"
            for c in candidates
        }
        locs = (
            await session.execute(
                select(StorageLocation).where(StorageLocation.code.like("bambu-ams-%"))
            )
        ).scalars().all()
        updated = 0
        for loc in locs:
            hw = loc.hardware_config if isinstance(loc.hardware_config, dict) else {}
            if hw.get("kind") != "bambu_ams_unit":
                continue
            hw_pid = str(hw.get("printer_id") or "").strip()
            code = str(loc.code or "")
            matches_code = any(
                code == prefix or code.startswith(f"{prefix}-ams-")
                for prefix in slug_prefixes
            )
            if hw_pid not in candidates and not matches_code:
                continue
            ams_idx = max(0, int(hw.get("ams_id", 0) or 0))
            next_name = cls._ams_unit_name(display_name, ams_id=ams_idx)
            if loc.name != next_name:
                loc.name = next_name
                session.add(loc)
                updated += 1
        if updated:
            await session.flush()
        return updated

    @classmethod
    async def ensure_ams_unit_locations(
        cls,
        session: AsyncSession,
        printer_id: str,
        *,
        ams_id: int = 0,
        slot_count: int = 4,
    ) -> tuple[StorageLocation, dict[int, StorageLocation]]:
        clean_pid = (printer_id or "default").strip() or "default"
        ams_idx = max(0, int(ams_id or 0))
        ams_code = cls._ams_unit_slug(clean_pid, ams_idx)
        display_label = clean_pid
        if clean_pid != "default":
            from app.services.settings_service import SettingsService

            display_label = await SettingsService.get_printer_display_name(session, clean_pid)
        ams_name = cls._ams_unit_name(display_label, ams_idx)

        ams_parent = (
            await session.execute(
                select(StorageLocation).where(StorageLocation.code == ams_code)
            )
        ).scalar_one_or_none()
        if ams_parent is None:
            ams_parent = StorageLocation(
                name=ams_name,
                code=ams_code,
                description=f"Virtual container for {ams_name}",
                location_type=LocationType.STANDARD,
                hierarchy_type=LocationHierarchyType.CABINET,
                custom_type_label="AMS",
                hardware_config={
                    "kind": "bambu_ams_unit",
                    "printer_id": clean_pid,
                    "ams_id": ams_idx,
                },
            )
            session.add(ams_parent)
            await session.flush()
        elif ams_parent.name != ams_name:
            ams_parent.name = ams_name
            session.add(ams_parent)
            await session.flush()

        slots_by_index: dict[int, StorageLocation] = {}
        total_slots = max(4, int(slot_count))
        for idx in range(1, total_slots + 1):
            slot_code = f"{ams_code}-slot-{idx}"
            slot_name = f"AMS Slot {idx}"
            slot_loc = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == slot_code)
                )
            ).scalar_one_or_none()

            if slot_loc is None and ams_idx == 0:
                legacy_code = f"bambu-ams-slot-{idx}"
                legacy_name = f"Bambu AMS Slot {idx}"
                legacy_loc = (
                    await session.execute(
                        select(StorageLocation)
                        .where(
                            (StorageLocation.code == legacy_code)
                            | (
                                (StorageLocation.name == legacy_name)
                                & StorageLocation.parent_id.is_(None)
                            )
                        )
                        .order_by(StorageLocation.id.asc())
                    )
                ).scalars().first()
                if legacy_loc is not None and legacy_loc.parent_id is None:
                    legacy_loc.parent_id = ams_parent.id
                    legacy_loc.code = slot_code
                    if legacy_loc.name == legacy_name:
                        legacy_loc.name = slot_name
                    legacy_loc.hierarchy_type = LocationHierarchyType.BIN
                    legacy_loc.custom_type_label = "AMS Slot"
                    legacy_loc.hardware_config = {
                        "kind": "bambu_ams_slot",
                        "printer_id": clean_pid,
                        "ams_id": ams_idx,
                        "slot_index": idx,
                    }
                    session.add(legacy_loc)
                    slot_loc = legacy_loc

            if slot_loc is None:
                slot_loc = StorageLocation(
                    parent_id=ams_parent.id,
                    name=slot_name,
                    code=slot_code,
                    description=f"Virtual location for {ams_name} Slot {idx}",
                    location_type=LocationType.STANDARD,
                    hierarchy_type=LocationHierarchyType.BIN,
                    custom_type_label="AMS Slot",
                    hardware_config={
                        "kind": "bambu_ams_slot",
                        "printer_id": clean_pid,
                        "ams_id": ams_idx,
                        "slot_index": idx,
                    },
                )
                session.add(slot_loc)
            elif slot_loc.parent_id is None:
                slot_loc.parent_id = ams_parent.id
                session.add(slot_loc)

            slots_by_index[idx] = slot_loc

        await session.flush()
        return ams_parent, slots_by_index

    @classmethod
    async def ensure_ams_slot_location(
        cls,
        session: AsyncSession,
        printer_id: str,
        slot_index: int,
        *,
        ams_id: int = 0,
    ) -> StorageLocation:
        idx = max(1, int(slot_index))
        _, slots_by_index = await cls.ensure_ams_unit_locations(
            session,
            printer_id,
            ams_id=ams_id,
            slot_count=max(4, idx),
        )
        return slots_by_index[idx]

    @classmethod
    async def move_spool_to_ams_slot(
        cls,
        session: AsyncSession,
        item: Item,
        *,
        printer_id: str,
        slot_index: int,
        ams_id: int = 0,
    ) -> StorageLocation:
        ams_loc = await cls.ensure_ams_slot_location(
            session, printer_id, slot_index, ams_id=ams_id
        )
        assert ams_loc.id is not None
        assert item.id is not None

        stocks = list(
            (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id.asc())
                )
            ).scalars()
        )
        attrs = dict(item.attributes or {})

        if stocks:
            primary = stocks[0]
            if primary.storage_location_id != ams_loc.id:
                if "ams_prev_location_id" not in attrs:
                    attrs["ams_prev_location_id"] = primary.storage_location_id
                target_stock = next(
                    (s for s in stocks if s.storage_location_id == ams_loc.id), None
                )
                if target_stock is not None:
                    target_stock.quantity = float(target_stock.quantity or 0.0) + float(
                        primary.quantity or 0.0
                    )
                    target_stock.updated_at = utcnow()
                    session.add(target_stock)
                    await session.delete(primary)
                else:
                    primary.storage_location_id = ams_loc.id
                    primary.updated_at = utcnow()
                    session.add(primary)
        else:
            if "ams_prev_location_id" not in attrs:
                attrs["ams_prev_location_id"] = None
            qty = float(item.unassigned_quantity or attrs.get("net_weight_g") or 0.0)
            stock = ItemStock(
                item_id=item.id,
                storage_location_id=ams_loc.id,
                quantity=qty,
            )
            item.unassigned_quantity = 0.0
            session.add(stock)

        attrs["ams_slot"] = int(slot_index)
        attrs["ams_id"] = int(ams_id or 0)
        attrs["ams_printer_id"] = printer_id or "default"
        attrs["ams_location_id"] = ams_loc.id
        item.attributes = attrs
        item.updated_at = utcnow()
        session.add(item)
        await session.flush()
        return ams_loc

    @classmethod
    async def restore_spool_from_ams(cls, session: AsyncSession, item: Item) -> None:
        assert item.id is not None
        attrs = dict(item.attributes or {})
        ams_loc_id = attrs.get("ams_location_id")
        prev_loc_id = attrs.get("ams_prev_location_id")

        stocks = list(
            (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id.asc())
                )
            ).scalars()
        )
        ams_stock = next((s for s in stocks if s.storage_location_id == ams_loc_id), None)
        if ams_stock is not None:
            dest_loc = (
                await session.get(StorageLocation, int(prev_loc_id))
                if prev_loc_id is not None
                else None
            )
            if dest_loc is not None and dest_loc.id is not None:
                existing_dest = next(
                    (s for s in stocks if s.storage_location_id == dest_loc.id), None
                )
                if existing_dest is not None and existing_dest.id != ams_stock.id:
                    existing_dest.quantity = float(existing_dest.quantity or 0.0) + float(
                        ams_stock.quantity or 0.0
                    )
                    existing_dest.updated_at = utcnow()
                    session.add(existing_dest)
                    await session.delete(ams_stock)
                else:
                    ams_stock.storage_location_id = dest_loc.id
                    ams_stock.updated_at = utcnow()
                    session.add(ams_stock)
            else:
                item.unassigned_quantity = float(item.unassigned_quantity or 0.0) + float(
                    ams_stock.quantity or 0.0
                )
                await session.delete(ams_stock)

        for key in ("ams_slot", "ams_id", "ams_printer_id", "ams_location_id", "ams_prev_location_id"):
            attrs.pop(key, None)
        item.attributes = attrs
        item.updated_at = utcnow()
        session.add(item)
        await session.flush()

    # ------------------------------------------------------------------ Manual Slot Mappings
    @staticmethod
    def build_slot_signature(
        *,
        rfid_uid: str | None = None,
        material: str | None = None,
        color_hex: str | None = None,
        vendor: str | None = None,
    ) -> str:
        uid = _clean_uid(rfid_uid)
        mat = normalize_material(material) or str(material or "").strip().upper()
        hx = normalize_hex(color_hex) or ""
        vnd = str(vendor or "").strip().lower()
        return f"0|{uid}|{mat}|{hx}|{vnd}"

    @staticmethod
    def _slot_mapping_keys(
        printer_id: str,
        slot_index: int,
        ams_id: int = 0,
    ) -> tuple[str, list[str]]:
        pid = printer_id or "default"
        ams_i = int(ams_id or 0)
        slot_i = int(slot_index)
        primary = f"{pid}:{ams_i}:{slot_i}"
        candidates = [primary]
        if ams_i == 0:
            candidates.append(f"{pid}:{slot_i}")
        if pid != "default":
            candidates.append(f"default:{ams_i}:{slot_i}")
            if ams_i == 0:
                candidates.append(f"default:{slot_i}")
        return primary, candidates

    @staticmethod
    async def get_slot_mappings(session: AsyncSession) -> dict[str, dict[str, Any]]:
        rows = await SettingsService.get_all_db_rows(session)
        if "bambu.slot_mappings" not in rows:
            return {}
        raw = rows["bambu.slot_mappings"].value_json
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                try:
                    item_id = int(v.get("item_id"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                out[str(k)] = {
                    "item_id": item_id,
                    "signature": str(v.get("signature") or ""),
                }
            else:
                try:
                    out[str(k)] = {"item_id": int(v), "signature": ""}
                except (TypeError, ValueError):
                    continue
        return out

    @classmethod
    async def set_slot_mapping(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        slot_index: int,
        item_id: int,
        ams_id: int = 0,
        signature: str | None = None,
        user_id: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        mappings = await cls.get_slot_mappings(session)
        primary, _ = cls._slot_mapping_keys(printer_id, slot_index, ams_id)
        if int(ams_id or 0) == 0:
            mappings.pop(f"{printer_id or 'default'}:{int(slot_index)}", None)
        mappings[primary] = {
            "item_id": int(item_id),
            "signature": str(signature or ""),
        }
        await SettingsService.update_many(session, {"bambu.slot_mappings": mappings}, user_id=user_id)
        return mappings

    @classmethod
    async def clear_slot_mapping(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        slot_index: int,
        ams_id: int = 0,
        user_id: int | None = None,
    ) -> bool:
        mappings = await cls.get_slot_mappings(session)
        primary, _ = cls._slot_mapping_keys(printer_id, slot_index, ams_id)
        removed = mappings.pop(primary, None) is not None
        if int(ams_id or 0) == 0:
            if mappings.pop(f"{printer_id or 'default'}:{int(slot_index)}", None) is not None:
                removed = True
        if removed:
            await SettingsService.update_many(
                session, {"bambu.slot_mappings": mappings}, user_id=user_id
            )
        return removed

    @classmethod
    def resolve_mapped_item_id(
        cls,
        mappings: dict[str, Any],
        *,
        printer_id: str,
        slot_index: int,
        ams_id: int = 0,
        rfid_uid: str | None = None,
        slot_signature: str | None = None,
        prev_signature: str | None = None,
    ) -> int | None:
        if _clean_uid(rfid_uid):
            return None
        _, candidates = cls._slot_mapping_keys(printer_id, slot_index, ams_id)
        entry: Any = None
        for key in candidates:
            if key in mappings:
                entry = mappings[key]
                break
        if entry is None:
            return None
        if isinstance(entry, dict):
            try:
                item_id = int(entry.get("item_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            stored_sig = str(entry.get("signature") or "")
        else:
            try:
                item_id = int(entry)
            except (TypeError, ValueError):
                return None
            stored_sig = ""

        if stored_sig and slot_signature is not None and stored_sig != slot_signature:
            return None
        if (
            not stored_sig
            and prev_signature is not None
            and slot_signature is not None
            and prev_signature != slot_signature
        ):
            return None
        return item_id

    # ------------------------------------------------------------------ Unknown Spool Queue / Auto-Create
    @classmethod
    async def _find_pending_queue_entry(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        rfid_uid: str | None,
        material: str | None,
        color_hex: str | None,
        vendor: str | None,
    ) -> AmsEventQueue | None:
        if rfid_uid:
            stmt = (
                select(AmsEventQueue)
                .where(
                    AmsEventQueue.status == "pending",
                    AmsEventQueue.rfid_uid == rfid_uid,
                )
                .order_by(AmsEventQueue.id.asc())
            )
            return (await session.execute(stmt)).scalars().first()

        stmt = (
            select(AmsEventQueue)
            .where(
                AmsEventQueue.status == "pending",
                AmsEventQueue.printer_id == printer_id,
                AmsEventQueue.rfid_uid.is_(None),
                AmsEventQueue.material == material,
                AmsEventQueue.color_hex == color_hex,
                AmsEventQueue.vendor == vendor,
            )
            .order_by(AmsEventQueue.id.asc())
        )
        return (await session.execute(stmt)).scalars().first()

    @staticmethod
    async def _resolve_filament_category_id(
        session: AsyncSession, material: str | None
    ) -> int | None:
        """Resolve the default Filament category (material-specific sub-category or root)."""
        cats = list(
            (
                await session.execute(
                    select(Category).where(Category.plugin_type == "filament")
                )
            )
            .scalars()
            .all()
        )
        if not cats:
            return None
        by_slug = {(c.slug or "").strip().lower(): c.id for c in cats if c.id is not None}
        mat = (material or "").strip().upper()
        slug_candidates: list[str] = []
        if mat == "PLA" or mat.startswith("PLA"):
            slug_candidates.append("filament.pla")
        elif mat == "PETG" or mat.startswith("PETG"):
            slug_candidates.append("filament.petg")
        elif mat in ("ABS", "ASA") or mat.startswith(("ABS", "ASA")):
            slug_candidates.append("filament.abs_asa")
        elif mat == "TPU" or mat.startswith("TPU"):
            slug_candidates.append("filament.tpu")
        elif mat in ("PA", "PC", "PAHT", "NYLON") or mat.startswith(("PA", "PC")):
            slug_candidates.append("filament.engineering")
        slug_candidates.append("filament")
        for slug in slug_candidates:
            if slug in by_slug:
                return by_slug[slug]
        return cats[0].id

    @classmethod
    async def _create_filament_item_for_slot(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        slot_index: int,
        rfid_uid: str | None,
        material: str | None,
        color_hex: str | None,
        color_name: str | None,
        vendor: str | None,
        initial_weight_g: float,
        consumed_g: float,
        user_id: int,
        auto_created: bool,
        material_label: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Item:
        meta = dict(metadata or {})
        ams_loc = await cls.ensure_ams_slot_location(
            session, printer_id, slot_index, ams_id=int(meta.get("ams_id", 0) or 0)
        )
        assert ams_loc.id is not None
        mat_base = material or "Filament"
        resolved_color = (color_name or "").strip() or (
            (color_hex or "") if rfid_uid else ""
        )
        display_mat = format_ams_material_display(
            vendor=vendor,
            material_label=material_label,
            material=mat_base,
        )
        color_label = resolved_color or color_hex or ""
        name = f"{display_mat} {color_label}".strip() or f"AMS {mat_base} (Slot {slot_index})"

        start_g = max(0.0, round(float(initial_weight_g), 1))
        nominal_w = meta.get("nominal_weight_g")
        cap_g = (
            float(nominal_w)
            if nominal_w not in (None, "")
            else (
                float(meta["spool_capacity_g"])
                if meta.get("spool_capacity_g") not in (None, "")
                else start_g
            )
        )
        attrs: dict[str, Any] = {
            "material": mat_base,
            "net_weight_g": start_g,
            "spool_capacity_g": cap_g,
            "ams_slot": int(slot_index),
            "ams_id": int(meta.get("ams_id", 0) or 0),
            "ams_printer_id": printer_id or "default",
            "ams_location_id": ams_loc.id,
            "weight_confirmed": bool(rfid_uid or meta.get("weight_confirmed")),
        }
        if meta.get("spool_weight_g") not in (None, ""):
            attrs["spool_weight_g"] = float(meta["spool_weight_g"])
        elif cap_g > 0:
            attrs["spool_weight_g"] = cap_g
        if meta.get("tare_weight_g") not in (None, ""):
            attrs["tare_weight_g"] = float(meta["tare_weight_g"])
        if meta.get("gross_weight_g") not in (None, ""):
            attrs["gross_weight_g"] = float(meta["gross_weight_g"])
        elif "tare_weight_g" in attrs:
            attrs["gross_weight_g"] = round(start_g + float(attrs["tare_weight_g"]), 1)
        if material_label:
            attrs["material_label"] = material_label
            attrs["sub_brand"] = material_label
        if color_hex:
            attrs["color_hex"] = color_hex
        if resolved_color:
            attrs["color_name"] = resolved_color
        if vendor:
            attrs["vendor"] = vendor
            attrs["brand"] = vendor
        if rfid_uid:
            attrs["rfid_uid"] = rfid_uid
        for key in (
            "tray_uuid",
            "tray_id_name",
            "diameter_mm",
            "nominal_weight_g",
            "total_len_mm",
            "remain_pct",
            "nozzle_temp_min",
            "nozzle_temp_max",
            "bed_temp",
            "drying_temp",
            "drying_time",
        ):
            if meta.get(key) not in (None, ""):
                attrs[key] = meta[key]
        if meta.get("drying_temp") not in (None, ""):
            attrs["drying_temp_c"] = int(meta["drying_temp"])
        elif meta.get("drying_temp_c") not in (None, ""):
            attrs["drying_temp_c"] = int(meta["drying_temp_c"])
        if meta.get("drying_time") not in (None, ""):
            attrs["drying_time_h"] = int(meta["drying_time"])
        elif meta.get("drying_time_h") not in (None, ""):
            attrs["drying_time_h"] = int(meta["drying_time_h"])
        if meta.get("nozzle_temp_min") and meta.get("nozzle_temp_max"):
            attrs["temp_nozzle"] = f"{meta['nozzle_temp_min']}-{meta['nozzle_temp_max']}"
        elif meta.get("temp_nozzle"):
            attrs["temp_nozzle"] = str(meta["temp_nozzle"])
        if meta.get("bed_temp") and int(meta["bed_temp"]) > 0:
            attrs["temp_bed"] = str(meta["bed_temp"])
        elif meta.get("temp_bed"):
            attrs["temp_bed"] = str(meta["temp_bed"])
        if auto_created:
            attrs["needs_weight"] = True
            attrs["unverified"] = True
            attrs["tags"] = ["needs_weight", "unverified"]

        category_id = await cls._resolve_filament_category_id(session, mat_base)

        item = await InventoryService.create_item(
            session,
            name=name[:200],
            plugin_type="filament",
            category_id=category_id,
            unit="g",
            initial_quantity=start_g,
            min_quantity=200.0,
            storage_location_id=ams_loc.id,
            attributes=attrs,
            user_id=user_id,
        )
        assert item.id is not None

        if consumed_g > 0:
            await FilamentService.consume(
                session,
                item_id=item.id,
                grams=float(consumed_g),
                user_id=user_id,
                note=f"Bambu AMS Slot {slot_index} accumulated usage",
            )
            await session.refresh(item)

        return item

    @classmethod
    async def handle_unknown_spool(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        slot_index: int,
        rfid_uid: str,
        material: str,
        color_hex: str,
        color_name: str,
        vendor: str,
        spool_capacity_g: float,
        consumed_g: float,
        mode: str,
        user_id: int,
        material_label: str = "",
        metadata: dict[str, Any] | None = None,
        locale: str = "en",
    ) -> tuple[AmsEventQueue, Item | None]:
        now = utcnow()
        clean_uid = _clean_uid(rfid_uid) or None
        clean_mat = _norm_opt(normalize_material(material) or material, upper=True)
        clean_mat_label = _norm_opt(material_label)
        clean_hex = _norm_opt(normalize_hex(color_hex) or color_hex, upper=True)
        clean_color_name = _norm_opt(color_name) or (clean_hex if clean_uid else None)
        clean_vendor = _norm_opt(vendor)
        meta_payload = dict(metadata) if metadata else None

        if clean_uid and clean_hex and (
            not clean_color_name
            or is_generic_color_fallback(clean_color_name, clean_hex)
            or bool((meta_payload or {}).get("color_is_fallback"))
        ):
            looked_up_name, matched_catalog = lookup_bambu_filament_color(
                material=clean_mat,
                sub_brand=clean_mat_label,
                color_hex=clean_hex,
                locale=locale,
            )
            if matched_catalog and looked_up_name:
                clean_color_name = looked_up_name
                if meta_payload is None:
                    meta_payload = {}
                meta_payload["color_is_fallback"] = False
                if not clean_vendor:
                    clean_vendor = "Bambu Lab"

        if mode == "auto_create" and clean_uid:
            item = await cls._create_filament_item_for_slot(
                session,
                printer_id=printer_id,
                slot_index=slot_index,
                rfid_uid=clean_uid,
                material=clean_mat,
                material_label=clean_mat_label,
                color_hex=clean_hex,
                color_name=clean_color_name,
                vendor=clean_vendor,
                initial_weight_g=spool_capacity_g or DEFAULT_INITIAL_SPOOL_G,
                consumed_g=consumed_g,
                user_id=user_id,
                auto_created=True,
                metadata=meta_payload,
            )
            entry = AmsEventQueue(
                printer_id=printer_id or "default",
                slot_index=int(slot_index),
                last_printer_id=printer_id or "default",
                last_slot_index=int(slot_index),
                rfid_uid=clean_uid,
                material=clean_mat,
                material_label=clean_mat_label,
                color_hex=clean_hex,
                color_name=clean_color_name,
                vendor=clean_vendor,
                event_type="unknown_spool",
                status="auto_created",
                matched_item_id=item.id,
                seen_count=1,
                first_seen_at=now,
                last_seen_at=now,
                created_at=now,
                accumulated_consumed_g=round(float(consumed_g or 0.0), 1),
                metadata_json=meta_payload,
            )
            session.add(entry)
            await session.flush()
            return entry, item

        # review_queue mode (or non-RFID third-party spool: never auto-create)
        existing = await cls._find_pending_queue_entry(
            session,
            printer_id=printer_id or "default",
            rfid_uid=clean_uid,
            material=clean_mat,
            color_hex=clean_hex,
            vendor=clean_vendor,
        )
        if existing is not None:
            existing.seen_count = int(existing.seen_count or 1) + 1
            existing.last_seen_at = now
            existing.last_printer_id = printer_id or "default"
            existing.last_slot_index = int(slot_index)
            existing_meta = dict(existing.metadata_json or {})
            new_is_fallback = bool((meta_payload or {}).get("color_is_fallback", False))
            user_set_color = bool(existing_meta.get("color_name_user_set"))
            if not user_set_color and not clean_uid:
                user_set_color = (
                    bool(existing.color_name)
                    and not bool(existing_meta.get("color_is_fallback"))
                    and not is_generic_color_fallback(existing.color_name, existing.color_hex)
                )
            if clean_mat and (not existing.material or clean_uid):
                existing.material = clean_mat
            if clean_mat_label and (
                not existing.material_label
                or (clean_uid and not existing_meta.get("material_label_user_set"))
            ):
                existing.material_label = clean_mat_label
            if clean_hex and (not existing.color_hex or clean_uid):
                existing.color_hex = clean_hex
            if clean_color_name and not user_set_color:
                if (
                    not existing.color_name
                    or not new_is_fallback
                    or is_generic_color_fallback(existing.color_name, existing.color_hex)
                ):
                    existing.color_name = clean_color_name
            if clean_vendor and (
                not existing.vendor
                or (clean_uid and not existing_meta.get("vendor_user_set"))
            ):
                existing.vendor = clean_vendor
            if meta_payload:
                existing_meta.update(meta_payload)
                existing.metadata_json = existing_meta
            if consumed_g > 0:
                existing.accumulated_consumed_g = round(
                    float(existing.accumulated_consumed_g or 0.0) + float(consumed_g), 1
                )
            session.add(existing)
            await session.flush()
            return existing, None

        entry = AmsEventQueue(
            printer_id=printer_id or "default",
            slot_index=int(slot_index),
            last_printer_id=printer_id or "default",
            last_slot_index=int(slot_index),
            rfid_uid=clean_uid,
            material=clean_mat,
            material_label=clean_mat_label,
            color_hex=clean_hex,
            color_name=clean_color_name,
            vendor=clean_vendor,
            event_type="unknown_spool",
            status="pending",
            matched_item_id=None,
            seen_count=1,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            accumulated_consumed_g=round(float(consumed_g or 0.0), 1),
            metadata_json=meta_payload,
        )
        session.add(entry)
        await session.flush()
        try:
            from app.services.notifications import NotificationService

            spool_desc = " ".join(
                part
                for part in (
                    clean_vendor or "",
                    clean_mat_label or clean_mat or "",
                    clean_color_name or clean_hex or "",
                )
                if part
            ).strip() or "Unknown Spool"
            NotificationService.schedule_event(
                "ams_unknown_spool",
                f"AMS: Unknown spool detected ({spool_desc})",
                f"Printer {entry.printer_id} slot {entry.slot_index + 1} detected an unmatched spool: {spool_desc}.",
                payload={
                    "printer_id": entry.printer_id,
                    "slot_index": entry.slot_index,
                    "rfid_uid": clean_uid or "",
                    "material": clean_mat or "",
                    "color_hex": clean_hex or "",
                    "vendor": clean_vendor or "",
                },
            )
        except Exception:
            pass
        return entry, None

    # ------------------------------------------------------------------ Queue Actions & Queries
    @staticmethod
    async def list_pending_events(session: AsyncSession, limit: int = 50) -> list[AmsEventQueue]:
        stmt = (
            select(AmsEventQueue)
            .where(AmsEventQueue.status == "pending")
            .order_by(AmsEventQueue.last_seen_at.desc(), AmsEventQueue.id.desc())
            .limit(limit)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def list_filament_spools(session: AsyncSession, limit: int = 200) -> list[Item]:
        stmt = (
            select(Item)
            .where(Item.plugin_type == "filament", Item.deleted_at.is_(None))
            .order_by(Item.name.asc())
            .limit(limit)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def count_pending_events(session: AsyncSession) -> int:
        stmt = select(func.count()).select_from(AmsEventQueue).where(AmsEventQueue.status == "pending")
        return int((await session.execute(stmt)).scalar_one() or 0)

    @classmethod
    async def create_spool_from_event(
        cls,
        session: AsyncSession,
        *,
        event_id: int,
        user_id: int,
        initial_weight_g: float | None = None,
        name_override: str | None = None,
        color_name_override: str | None = None,
        vendor_override: str | None = None,
        material_label_override: str | None = None,
    ) -> Item:
        entry = await session.get(AmsEventQueue, event_id)
        if entry is None:
            raise ValueError("AMS queue event not found")
        if entry.status == "processed" and entry.matched_item_id:
            existing = await session.get(Item, entry.matched_item_id)
            if existing is not None and existing.deleted_at is None:
                return existing

        slot_idx = int(entry.last_slot_index or entry.slot_index or 1)
        printer_id = entry.last_printer_id or entry.printer_id or "default"
        consumed = float(entry.accumulated_consumed_g or 0.0)
        meta = dict(entry.metadata_json or {})

        if initial_weight_g is not None:
            resolved_weight = max(0.0, float(initial_weight_g))
        elif meta.get("nominal_weight_g") and meta.get("remain_pct") is not None:
            resolved_weight = float(
                round(float(meta["nominal_weight_g"]) * float(meta["remain_pct"]) / 100.0)
            )
        else:
            resolved_weight = DEFAULT_INITIAL_SPOOL_G

        eff_color_name = (color_name_override or "").strip() or entry.color_name
        eff_vendor = (vendor_override or "").strip() or entry.vendor
        eff_mat_label = (material_label_override or "").strip() or entry.material_label

        item = await cls._create_filament_item_for_slot(
            session,
            printer_id=printer_id,
            slot_index=slot_idx,
            rfid_uid=entry.rfid_uid,
            material=entry.material,
            material_label=eff_mat_label,
            color_hex=entry.color_hex,
            color_name=eff_color_name,
            vendor=eff_vendor,
            initial_weight_g=resolved_weight,
            consumed_g=consumed,
            user_id=user_id,
            auto_created=False,
            metadata=meta or None,
        )
        from app.services.integrations.bambu_service import BambuService

        if name_override and name_override.strip():
            item.name = name_override.strip()[:200]
            session.add(item)

        entry.status = "processed"
        entry.matched_item_id = item.id
        session.add(entry)
        await cls.resolve_pending_removed_events(session, item_id=int(item.id))  # type: ignore[arg-type]
        # Also mark any duplicate pending queue entries for the same RFID or slot as processed
        pending_dupes = (
            await session.execute(
                select(AmsEventQueue).where(
                    AmsEventQueue.status == "pending",
                    AmsEventQueue.id != entry.id,
                )
            )
        ).scalars().all()
        for dupe in pending_dupes:
            dupe_slot = int(dupe.last_slot_index or dupe.slot_index or 0)
            if (entry.rfid_uid and dupe.rfid_uid == entry.rfid_uid) or (
                not entry.rfid_uid and not dupe.rfid_uid and dupe_slot == slot_idx
            ):
                dupe.status = "processed"
                dupe.matched_item_id = item.id
                session.add(dupe)
        await cls.set_slot_mapping(
            session,
            printer_id=printer_id,
            slot_index=slot_idx,
            item_id=int(item.id),  # type: ignore[arg-type]
            ams_id=int(meta.get("ams_id", 0) or 0),
            signature=cls.build_slot_signature(
                rfid_uid=entry.rfid_uid,
                material=entry.material,
                color_hex=entry.color_hex,
                vendor=eff_vendor,
            ),
            user_id=user_id,
        )
        await cls.resolve_pending_removed_events(session, item_id=int(item.id))  # type: ignore[arg-type]
        await BambuService.mark_slot_matched_in_snapshot(
            session,
            slot_index=slot_idx,
            item=item,
            rfid_uid=entry.rfid_uid,
            printer_id=printer_id,
            ams_id=int(meta.get("ams_id", 0) or 0),
            actor_user_id=user_id,
        )
        await session.commit()
        return item

    @classmethod
    async def link_spool_to_event(
        cls,
        session: AsyncSession,
        *,
        event_id: int,
        item_id: int,
        user_id: int,
    ) -> Item:
        entry = await session.get(AmsEventQueue, event_id)
        if entry is None:
            raise ValueError("AMS queue event not found")
        if entry.status == "processed" and entry.matched_item_id:
            existing = await session.get(Item, entry.matched_item_id)
            if existing is not None and existing.deleted_at is None:
                return existing
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "filament" or item.deleted_at is not None:
            raise ValueError("Filament item not found")

        slot_idx = int(entry.last_slot_index or entry.slot_index or 1)
        printer_id = entry.last_printer_id or entry.printer_id or "default"

        if entry.rfid_uid:
            attrs = dict(item.attributes or {})
            if not attrs.get("rfid_uid"):
                attrs["rfid_uid"] = entry.rfid_uid
                item.attributes = attrs
                session.add(item)

        meta = dict(entry.metadata_json or {})
        await cls.move_spool_to_ams_slot(
            session,
            item,
            printer_id=printer_id,
            slot_index=slot_idx,
            ams_id=int(meta.get("ams_id", 0) or 0),
        )
        from app.services.integrations.bambu_service import BambuService

        if float(entry.accumulated_consumed_g or 0.0) > 0:
            await FilamentService.consume(
                session,
                item_id=int(item.id),  # type: ignore[arg-type]
                grams=float(entry.accumulated_consumed_g),
                user_id=user_id,
                note=f"Bambu AMS Slot {slot_idx} accumulated usage",
            )

        entry.status = "processed"
        entry.matched_item_id = item.id
        session.add(entry)
        await cls.resolve_pending_removed_events(session, item_id=int(item.id))  # type: ignore[arg-type]
        await cls.set_slot_mapping(
            session,
            printer_id=printer_id,
            slot_index=slot_idx,
            item_id=int(item.id),  # type: ignore[arg-type]
            ams_id=int(meta.get("ams_id", 0) or 0),
            signature=cls.build_slot_signature(
                rfid_uid=entry.rfid_uid,
                material=entry.material,
                color_hex=entry.color_hex,
                vendor=entry.vendor,
            ),
            user_id=user_id,
        )
        await cls.resolve_pending_removed_events(session, item_id=int(item.id))  # type: ignore[arg-type]
        await BambuService.mark_slot_matched_in_snapshot(
            session,
            slot_index=slot_idx,
            item=item,
            rfid_uid=entry.rfid_uid,
            printer_id=printer_id,
            ams_id=int(meta.get("ams_id", 0) or 0),
            actor_user_id=user_id,
        )
        await session.commit()
        return item

    @classmethod
    async def ignore_event(cls, session: AsyncSession, *, event_id: int) -> AmsEventQueue:
        entry = await session.get(AmsEventQueue, event_id)
        if entry is None:
            raise ValueError("AMS queue event not found")
        if entry.status == "processed" and entry.matched_item_id:
            existing = await session.get(Item, entry.matched_item_id)
            if existing is not None and existing.deleted_at is None:
                return existing
        entry.status = "ignored"
        session.add(entry)
        await session.commit()
        return entry

    @classmethod
    async def handle_removed_spool(
        cls,
        session: AsyncSession,
        *,
        item: Item,
        printer_id: str,
        slot_index: int,
        ams_id: int = 0,
        prev_location_id: int | None = None,
    ) -> AmsEventQueue:
        assert item.id is not None
        now = utcnow()
        attrs = dict(item.attributes or {})
        raw_default_loc = attrs.get("default_storage_location_id")
        default_loc_id: int | None = None
        if raw_default_loc is not None:
            try:
                default_loc_id = int(raw_default_loc)
            except (TypeError, ValueError):
                default_loc_id = None
        suggested_loc_id = default_loc_id if default_loc_id is not None else prev_location_id
        if suggested_loc_id is None:
            bambu_cfg = await SettingsService.get_effective_bambu_config(session)
            suggested_loc_id = bambu_cfg.default_storage_location_id
        clean_uid = _clean_uid(attrs.get("rfid_uid")) or None

        meta_payload: dict[str, Any] = {
            "ams_id": int(ams_id or 0),
            "item_name": item.name,
            "item_code": item.code or f"ITM-{item.id}",
            "suggested_location_id": suggested_loc_id,
            "ams_prev_location_id": prev_location_id,
            "default_storage_location_id": default_loc_id,
        }

        existing = (
            await session.execute(
                select(AmsEventQueue)
                .where(
                    AmsEventQueue.status == "pending",
                    AmsEventQueue.event_type == "spool_removed",
                    AmsEventQueue.matched_item_id == item.id,
                )
                .order_by(AmsEventQueue.id.asc())
            )
        ).scalars().first()
        if existing is not None:
            existing.last_printer_id = printer_id or "default"
            existing.last_slot_index = int(slot_index)
            existing.last_seen_at = now
            existing.seen_count = int(existing.seen_count or 1) + 1
            existing_meta = dict(existing.metadata_json or {})
            existing_meta.update(meta_payload)
            existing.metadata_json = existing_meta
            session.add(existing)
            await session.flush()
            return existing

        entry = AmsEventQueue(
            printer_id=printer_id or "default",
            slot_index=int(slot_index),
            last_printer_id=printer_id or "default",
            last_slot_index=int(slot_index),
            rfid_uid=clean_uid,
            material=_norm_opt(attrs.get("material"), upper=True),
            material_label=_norm_opt(attrs.get("material_label") or attrs.get("sub_brand")),
            color_hex=_norm_opt(attrs.get("color_hex"), upper=True),
            color_name=_norm_opt(attrs.get("color_name")),
            vendor=_norm_opt(attrs.get("brand")),
            event_type="spool_removed",
            status="pending",
            matched_item_id=item.id,
            seen_count=1,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            accumulated_consumed_g=0.0,
            metadata_json=meta_payload,
        )
        session.add(entry)
        await session.flush()
        return entry

    @staticmethod
    async def resolve_pending_removed_events(
        session: AsyncSession,
        *,
        item_id: int,
    ) -> int:
        pending = (
            await session.execute(
                select(AmsEventQueue).where(
                    AmsEventQueue.status == "pending",
                    AmsEventQueue.event_type == "spool_removed",
                    AmsEventQueue.matched_item_id == int(item_id),
                )
            )
        ).scalars().all()
        for evt in pending:
            evt.status = "processed"
            session.add(evt)
        return len(pending)

    @staticmethod
    async def list_relocate_locations(session: AsyncSession) -> list[StorageLocation]:
        stmt = (
            select(StorageLocation)
            .where(
                or_(
                    StorageLocation.code.is_(None),
                    ~StorageLocation.code.like("bambu-ams-%"),
                )
            )
            .order_by(StorageLocation.name.asc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def relocate_removed_spool(
        cls,
        session: AsyncSession,
        *,
        event_id: int,
        storage_location_id: int,
        user_id: int,
        save_as_default: bool = False,
    ) -> Item:
        entry = await session.get(AmsEventQueue, event_id)
        if entry is None:
            raise ValueError("AMS queue event not found")
        if entry.event_type != "spool_removed" or not entry.matched_item_id:
            raise ValueError("AMS queue event is not a removed spool")

        item = await session.get(Item, entry.matched_item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError("Filament item not found")

        loc = await session.get(StorageLocation, int(storage_location_id))
        if loc is None:
            raise ValueError("Storage location not found")
        assert loc.id is not None
        assert item.id is not None

        stocks = list(
            (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id.asc())
                )
            ).scalars()
        )
        target_stock = next((s for s in stocks if s.storage_location_id == loc.id), None)
        unassigned = float(item.unassigned_quantity or 0.0)

        if target_stock is not None:
            for s in stocks:
                if s.id != target_stock.id:
                    target_stock.quantity = float(target_stock.quantity or 0.0) + float(
                        s.quantity or 0.0
                    )
                    await session.delete(s)
            if unassigned > 0:
                target_stock.quantity = float(target_stock.quantity or 0.0) + unassigned
                item.unassigned_quantity = 0.0
            target_stock.updated_at = utcnow()
            session.add(target_stock)
        elif stocks:
            primary = stocks[0]
            for s in stocks[1:]:
                primary.quantity = float(primary.quantity or 0.0) + float(s.quantity or 0.0)
                await session.delete(s)
            if unassigned > 0:
                primary.quantity = float(primary.quantity or 0.0) + unassigned
                item.unassigned_quantity = 0.0
            primary.storage_location_id = loc.id
            primary.updated_at = utcnow()
            session.add(primary)
        else:
            qty = unassigned if unassigned > 0 else float((item.attributes or {}).get("net_weight_g") or 0.0)
            item.unassigned_quantity = 0.0
            session.add(
                ItemStock(
                    item_id=item.id,
                    storage_location_id=loc.id,
                    quantity=qty,
                )
            )

        if save_as_default:
            attrs = dict(item.attributes or {})
            attrs["default_storage_location_id"] = loc.id
            item.attributes = attrs
        item.updated_at = utcnow()
        session.add(item)

        entry.status = "processed"
        meta = dict(entry.metadata_json or {})
        meta["relocated_location_id"] = loc.id
        entry.metadata_json = meta
        session.add(entry)
        await session.commit()
        return item

    @classmethod
    async def link_slot_to_item(
        cls,
        session: AsyncSession,
        *,
        printer_id: str,
        slot_index: int,
        item_id: int,
        user_id: int,
        rfid_uid: str | None = None,
        ams_id: int | None = None,
    ) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "filament" or item.deleted_at is not None:
            raise ValueError("Filament item not found")
        clean_uid = _clean_uid(rfid_uid)
        if clean_uid:
            attrs = dict(item.attributes or {})
            if not attrs.get("rfid_uid"):
                attrs["rfid_uid"] = clean_uid
                item.attributes = attrs
                session.add(item)
        await cls.move_spool_to_ams_slot(
            session,
            item,
            printer_id=printer_id or "default",
            slot_index=slot_index,
            ams_id=int(ams_id or 0),
        )
        from app.services.integrations.bambu_service import BambuService

        item_attrs = item.attributes or {}
        await cls.set_slot_mapping(
            session,
            printer_id=printer_id or "default",
            slot_index=slot_index,
            item_id=int(item.id),  # type: ignore[arg-type]
            ams_id=int(ams_id or 0),
            signature=cls.build_slot_signature(
                rfid_uid=clean_uid or item_attrs.get("rfid_uid"),
                material=item_attrs.get("material"),
                color_hex=item_attrs.get("color_hex"),
                vendor=item_attrs.get("brand"),
            ),
            user_id=user_id,
        )
        await cls.resolve_pending_removed_events(session, item_id=int(item.id))  # type: ignore[arg-type]
        await BambuService.mark_slot_matched_in_snapshot(
            session,
            slot_index=slot_index,
            item=item,
            rfid_uid=clean_uid or None,
            printer_id=printer_id or "default",
            ams_id=ams_id,
            actor_user_id=user_id,
        )
        await session.commit()
        return item

    @classmethod
    async def poll_all_printers(
        cls,
        session: AsyncSession,
        *,
        actor_user_id: int | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Poll all enabled Bambu Lab printers sequentially with per-printer error isolation."""
        from app.services.integrations.bambu_service import BambuService

        printers = await SettingsService.list_bambu_printers(session)
        results: list[dict[str, Any]] = []
        for printer in printers:
            if not printer.enabled:
                continue
            try:
                await BambuService.poll_single_printer(
                    session,
                    printer,
                    actor_user_id=actor_user_id,
                    force=True,
                    timeout=timeout,
                )
                results.append(
                    {
                        "printer_id": printer.printer_id,
                        "name": printer.name,
                        "ok": True,
                        "status": printer.last_status or "ok",
                        "error": None,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "printer_id": printer.printer_id,
                        "name": printer.name,
                        "ok": False,
                        "status": printer.last_status or "error",
                        "error": str(exc)[:500],
                    }
                )
        return results
