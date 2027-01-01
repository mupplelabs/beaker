"""Bambu Lab AMS / RFID Spool & Print Consumption Integration (#17).

Opt-in (`BAMBU_ENABLED=false` default), runtime-configurable in `/admin` (`SystemSetting`:
`bambu.enabled`, `bambu.host`, `bambu.port`, `bambu.serial`, `bambu.access_code`, `bambu.tls`).

Features:
- Parses Bambu Lab MQTT `device/<serial>/report` payloads (AMS Slots 1–4, material, color,
  RFID UID, remaining %, and print job completion states).
- Matches detected spools against `Item(plugin_type="filament")` by `rfid_uid` first, falling
  back to normalized `material` + `color_hex` / `color_name` tag metadata.
- Automatically deducts estimated filament consumption from the item's net remaining weight
  (recording a `StockTransaction` with `TransactionReason.USAGE`).
- Stores a compact AMS Slot 1–4 status snapshot for the Filament Dashboard Widget and `/admin`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session_factory
from app.models import Item, ItemStock, RestockStatus, TransactionReason, User
from app.models.entities import utcnow
from app.services.filament_service import FilamentService
from app.services.integrations._bambu_ftps import (
    SlicedJobData,
    fetch_and_parse_sliced_job,
)
from app.services.integrations._mqtt import MqttTransportError, mqtt_poll_single_report
from app.services.integrations.home_assistant_service import HomeAssistantService
from app.services.inventory_service import InventoryService
from app.services.settings_service import SettingsService
from plugins.filament.bambu_profiles import resolve_tray_info
from plugins.filament.schema import (
    _strip_bambu_brand_prefix,
    apply_consumption,
    format_ams_material_display,
    lookup_bambu_filament_color,
    normalize_hex,
    normalize_material,
    parse_tray_metadata,
    suggest_third_party_metadata,
)

logger = logging.getLogger(__name__)

BAMBU_MQTT_TIMEOUT_SECONDS = 3.0
DEFAULT_SPOOL_CAPACITY_G = 1000.0
MIN_DEDUCTION_THRESHOLD_G = 1.0

MqttPollerFn = Callable[..., Awaitable[str]]
FtpsFetcherFn = Callable[..., Awaitable[SlicedJobData]]


def _clean_rfid_uid(raw: Any) -> str:
    clean = re.sub(r"[^0-9A-Fa-f]", "", str(raw or "")).upper()
    if not clean or set(clean) == {"0"} or len(clean) < 4:
        return ""
    return clean


def _opt_int(raw: Any, *, positive_only: bool = False) -> int | None:
    if raw in (None, ""):
        return None
    try:
        val = int(float(raw))
        if positive_only and val <= 0:
            return None
        return val
    except (TypeError, ValueError):
        return None


def _opt_float(raw: Any, *, positive_only: bool = False) -> float | None:
    if raw in (None, ""):
        return None
    try:
        val = float(raw)
        if positive_only and val <= 0:
            return None
        return val
    except (TypeError, ValueError):
        return None


@dataclass
class AmsSlotStatus:
    slot: int  # 1..4
    ams_id: int = 0
    tray_id: int = 0
    empty: bool = True
    has_rfid: bool = False
    rfid_uid: str = ""
    material: str = ""
    material_label: str = ""
    tray_info_idx: str = ""
    tray_uuid: str = ""
    tray_id_name: str = ""
    color_hex: str = ""
    color_name: str = ""
    color_is_fallback: bool = False
    vendor: str = ""
    diameter_mm: float | None = None
    nominal_weight_g: float | None = None
    total_len_mm: float | None = None
    remain_pct: int | None = None
    spool_capacity_g: float = DEFAULT_SPOOL_CAPACITY_G
    estimated_remaining_g: float | None = None
    used_g: float | None = None
    nozzle_temp_min: int | None = None
    nozzle_temp_max: int | None = None
    bed_temp: int | None = None
    drying_temp: int | None = None
    drying_time: int | None = None
    temp_nozzle: str = ""
    temp_bed: str = ""
    suggested_vendor: str = ""
    suggested_material_label: str = ""
    suggested_color_name: str = ""
    matched_item_id: int | None = None
    matched_item_code: str = ""
    matched_item_name: str = ""
    current_net_g: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_metadata_dict(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "has_rfid": self.has_rfid,
            "color_is_fallback": self.color_is_fallback,
            "ams_id": self.ams_id,
        }
        for key in (
            "tray_info_idx",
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
            "suggested_vendor",
            "suggested_material_label",
            "suggested_color_name",
        ):
            val = getattr(self, key)
            if val not in (None, ""):
                meta[key] = val
        return meta

    @property
    def display_material(self) -> str:
        return format_ams_material_display(
            vendor=self.vendor,
            material_label=self.material_label,
            material=self.material,
        )


@dataclass
class AmsStatusSnapshot:
    serial: str = ""
    gcode_state: str = "IDLE"
    active_slot: int | None = None
    job_id: str = ""
    job_used_g: float | None = None
    subtask_name: str = ""
    gcode_file: str = ""
    mc_percent: int | None = None
    layer_num: int | None = None
    ams_mapping: list[int] = field(default_factory=list)
    slots: list[AmsSlotStatus] = field(default_factory=list)
    deductions: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "gcode_state": self.gcode_state,
            "active_slot": self.active_slot,
            "job_id": self.job_id,
            "job_used_g": self.job_used_g,
            "subtask_name": self.subtask_name,
            "gcode_file": self.gcode_file,
            "mc_percent": self.mc_percent,
            "layer_num": self.layer_num,
            "ams_mapping": list(self.ams_mapping),
            "slots": [s.to_dict() for s in self.slots],
            "deductions": list(self.deductions),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AmsStatusSnapshot":
        raw_slots = raw.get("slots") if isinstance(raw.get("slots"), list) else []
        slots: list[AmsSlotStatus] = []
        for s in raw_slots:
            if not isinstance(s, dict):
                continue
            try:
                slots.append(
                    AmsSlotStatus(
                        slot=int(s.get("slot", 1)),
                        ams_id=int(s.get("ams_id", 0)),
                        tray_id=int(s.get("tray_id", 0)),
                        empty=bool(s.get("empty", False)),
                        has_rfid=bool(s.get("has_rfid", bool(s.get("rfid_uid")))),
                        rfid_uid=str(s.get("rfid_uid") or ""),
                        material=str(s.get("material") or ""),
                        material_label=str(s.get("material_label") or s.get("sub_brand") or ""),
                        tray_info_idx=str(s.get("tray_info_idx") or ""),
                        tray_uuid=str(s.get("tray_uuid") or ""),
                        tray_id_name=str(s.get("tray_id_name") or ""),
                        color_hex=str(s.get("color_hex") or ""),
                        color_name=str(s.get("color_name") or ""),
                        color_is_fallback=bool(s.get("color_is_fallback", False)),
                        vendor=str(s.get("vendor") or ""),
                        diameter_mm=_opt_float(s.get("diameter_mm")),
                        nominal_weight_g=_opt_float(s.get("nominal_weight_g")),
                        total_len_mm=_opt_float(s.get("total_len_mm")),
                        remain_pct=(
                            max(0, min(100, int(s["remain_pct"])))
                            if s.get("remain_pct") is not None
                            else None
                        ),
                        spool_capacity_g=max(
                            0.0,
                            float(s.get("spool_capacity_g") or DEFAULT_SPOOL_CAPACITY_G),
                        ),
                        estimated_remaining_g=(
                            max(0.0, float(s["estimated_remaining_g"]))
                            if s.get("estimated_remaining_g") is not None
                            else None
                        ),
                        used_g=float(s["used_g"]) if s.get("used_g") is not None else None,
                        nozzle_temp_min=_opt_int(s.get("nozzle_temp_min")),
                        nozzle_temp_max=_opt_int(s.get("nozzle_temp_max")),
                        bed_temp=_opt_int(s.get("bed_temp")),
                        drying_temp=_opt_int(s.get("drying_temp")),
                        drying_time=_opt_int(s.get("drying_time")),
                        temp_nozzle=str(s.get("temp_nozzle") or ""),
                        temp_bed=str(s.get("temp_bed") or ""),
                        suggested_vendor=str(s.get("suggested_vendor") or ""),
                        suggested_material_label=str(s.get("suggested_material_label") or ""),
                        suggested_color_name=str(s.get("suggested_color_name") or ""),
                        matched_item_id=(
                            int(s["matched_item_id"])
                            if s.get("matched_item_id") is not None
                            else None
                        ),
                        matched_item_code=str(s.get("matched_item_code") or ""),
                        matched_item_name=str(s.get("matched_item_name") or ""),
                        current_net_g=(
                            max(0.0, float(s["current_net_g"]))
                            if s.get("current_net_g") is not None
                            else None
                        ),
                    )
                )
            except (TypeError, ValueError):
                continue
        return cls(
            serial=str(raw.get("serial") or ""),
            gcode_state=str(raw.get("gcode_state") or "IDLE"),
            active_slot=int(raw["active_slot"]) if raw.get("active_slot") is not None else None,
            job_id=str(raw.get("job_id") or ""),
            job_used_g=float(raw["job_used_g"]) if raw.get("job_used_g") is not None else None,
            subtask_name=str(raw.get("subtask_name") or ""),
            gcode_file=str(raw.get("gcode_file") or ""),
            mc_percent=_opt_int(raw.get("mc_percent")),
            layer_num=_opt_int(raw.get("layer_num")),
            ams_mapping=[
                int(x)
                for x in (raw.get("ams_mapping") or [])
                if isinstance(x, (int, float, str))
            ]
            if isinstance(raw.get("ams_mapping"), list)
            else [],
            slots=slots,
            deductions=list(raw.get("deductions") or []),
            updated_at=str(raw.get("updated_at") or ""),
        )


class BambuService:
    """Bambu Lab AMS spool synchronization, consumption deduction, and optional MQTT polling."""

    _mqtt_poller_override: MqttPollerFn | None = None
    _ftps_fetcher_override: FtpsFetcherFn | None = None
    _listener_task: asyncio.Task[None] | None = None
    _stop_event: asyncio.Event | None = None
    _wake_event: asyncio.Event | None = None

    @classmethod
    def set_test_overrides(
        cls,
        *,
        mqtt_poller: MqttPollerFn | None = None,
        ftps_fetcher: FtpsFetcherFn | None = None,
    ) -> None:
        cls._mqtt_poller_override = mqtt_poller
        cls._ftps_fetcher_override = ftps_fetcher

    @staticmethod
    def parse_ams_report(
        payload: str | bytes | dict[str, Any],
        *,
        serial: str = "",
        locale: str = "en",
    ) -> AmsStatusSnapshot:
        """Parse a Bambu Lab MQTT `print` report or simplified AMS JSON event into Slots 1–4."""
        if isinstance(payload, (str, bytes)):
            text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
            data = json.loads(text)
        elif isinstance(payload, dict):
            data = payload
        else:
            raise ValueError("Invalid Bambu Lab payload")

        root = data.get("print") if isinstance(data.get("print"), dict) else data
        gcode_state = str(root.get("gcode_state") or data.get("gcode_state") or "IDLE").upper()
        job_id = str(
            root.get("subtask_id")
            or root.get("job_id")
            or root.get("task_id")
            or data.get("job_id")
            or ""
        ).strip()
        subtask_name = str(
            root.get("subtask_name") or data.get("subtask_name") or ""
        ).strip()
        gcode_file = str(
            root.get("gcode_file")
            or root.get("file")
            or data.get("gcode_file")
            or ""
        ).strip()
        mc_percent = _opt_int(
            root.get("mc_percent")
            if root.get("mc_percent") is not None
            else data.get("mc_percent")
        )
        layer_num = _opt_int(
            root.get("layer_num")
            if root.get("layer_num") is not None
            else data.get("layer_num")
        )

        raw_job_used = (
            root.get("filament_used_g")
            if root.get("filament_used_g") is not None
            else (
                root.get("used_weight_g")
                if root.get("used_weight_g") is not None
                else data.get("used_weight_g")
            )
        )
        job_used_g: float | None = None
        if raw_job_used is not None:
            try:
                val = float(raw_job_used)
                if val > 0:
                    job_used_g = round(val, 1)
            except (TypeError, ValueError):
                job_used_g = None

        ams_block = root.get("ams")
        tray_now_raw = None
        raw_trays_by_unit: dict[int, dict[int, tuple[int, dict[str, Any]]]] = {}

        if isinstance(ams_block, dict):
            tray_now_raw = ams_block.get("tray_now", root.get("tray_tar"))
            ams_units = ams_block.get("ams") if isinstance(ams_block.get("ams"), list) else []
            for unit in ams_units:
                if not isinstance(unit, dict):
                    continue
                try:
                    ams_id = int(unit.get("id", 0))
                except (TypeError, ValueError):
                    ams_id = 0
                if ams_id < 0:
                    continue
                unit_trays = raw_trays_by_unit.setdefault(ams_id, {})
                for tray in unit.get("tray") or []:
                    if not isinstance(tray, dict):
                        continue
                    try:
                        tray_id = int(tray.get("id", 0))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= tray_id <= 3:
                        unit_trays[tray_id + 1] = (tray_id, tray)
        elif isinstance(ams_block, list):
            for idx, tray in enumerate(ams_block[:4]):
                if isinstance(tray, dict):
                    slot_num = int(tray.get("slot") or (idx + 1))
                    if 1 <= slot_num <= 4:
                        raw_trays_by_unit.setdefault(0, {})[slot_num] = (slot_num - 1, tray)

        if not raw_trays_by_unit and isinstance(root.get("slots"), list):
            for idx, tray in enumerate(root["slots"]):
                if isinstance(tray, dict):
                    ams_id = int(tray.get("ams_id", 0) or 0)
                    slot_num = int(tray.get("slot") or ((idx % 4) + 1))
                    if 1 <= slot_num <= 4:
                        raw_trays_by_unit.setdefault(ams_id, {})[slot_num] = (slot_num - 1, tray)

        if tray_now_raw is None:
            tray_now_raw = root.get("active_slot")
            active_slot: int | None = None
            if tray_now_raw is not None:
                try:
                    s_int = int(tray_now_raw)
                    active_slot = s_int if 1 <= s_int <= 4 else None
                except (TypeError, ValueError):
                    active_slot = None
        else:
            active_slot = None
            try:
                t_int = int(tray_now_raw)
                if 0 <= t_int <= 3:
                    active_slot = t_int + 1
            except (TypeError, ValueError):
                active_slot = None

        slots: list[AmsSlotStatus] = []
        unit_ids = sorted(raw_trays_by_unit.keys()) if raw_trays_by_unit else [0]
        for ams_id in unit_ids:
            unit_trays = raw_trays_by_unit.get(ams_id, {})
            for slot_num in range(1, 5):
                if slot_num not in unit_trays:
                    slots.append(
                        AmsSlotStatus(
                            slot=slot_num,
                            ams_id=ams_id,
                            tray_id=slot_num - 1,
                            empty=True,
                        )
                    )
                    continue
                tray_id, tray = unit_trays[slot_num]
                uid = _clean_rfid_uid(
                    tray.get("tag_uid") or tray.get("tray_uid") or tray.get("rfid_uid")
                )
                has_rfid = bool(uid)
                raw_type = str(tray.get("tray_type") or tray.get("material") or "").strip()
                mat = normalize_material(raw_type) or raw_type.upper()
                raw_sub_brand = str(
                    tray.get("tray_sub_brands")
                    or tray.get("material_label")
                    or tray.get("sub_brand")
                    or ""
                ).strip()
                tray_info_idx = str(tray.get("tray_info_idx") or "").strip()
                hx = normalize_hex(str(tray.get("tray_color") or tray.get("color_hex") or "")) or ""
                raw_vendor = str(tray.get("vendor") or tray.get("brand") or "").strip()
                explicit_color_name = str(tray.get("color_name") or "").strip()

                remain_pct: int | None = None
                raw_rem = tray.get("remain") if "remain" in tray else tray.get("remain_pct")
                if raw_rem is not None:
                    try:
                        r_int = int(float(raw_rem))
                        if 0 <= r_int <= 100:
                            remain_pct = r_int
                    except (TypeError, ValueError):
                        remain_pct = None

                slot_used_g: float | None = None
                if tray.get("used_g") is not None:
                    try:
                        u_val = float(tray["used_g"])
                        if u_val > 0:
                            slot_used_g = round(u_val, 1)
                    except (TypeError, ValueError):
                        slot_used_g = None

                tray_uuid = ""
                tray_id_name = ""
                diameter_mm: float | None = None
                nominal_weight_g: float | None = None
                total_len_mm: float | None = None
                nozzle_temp_min: int | None = None
                nozzle_temp_max: int | None = None
                bed_temp: int | None = None
                drying_temp: int | None = None
                drying_time: int | None = None
                temp_nozzle = ""
                temp_bed = ""
                color_is_fallback = False
                suggested_vendor = ""
                suggested_material_label = ""
                suggested_color_name = ""
                capacity_g = DEFAULT_SPOOL_CAPACITY_G

                if has_rfid:
                    vendor = raw_vendor or "Bambu Lab"
                    mat_label = _strip_bambu_brand_prefix(raw_sub_brand) or raw_sub_brand or mat
                    if explicit_color_name:
                        c_name = explicit_color_name
                        color_is_fallback = False
                    else:
                        c_name, matched_catalog = lookup_bambu_filament_color(
                            material=mat,
                            sub_brand=raw_sub_brand or mat_label,
                            color_hex=hx,
                            locale=locale,
                        )
                        color_is_fallback = not matched_catalog and bool(hx)

                    tray_uuid = str(tray.get("tray_uuid") or "").strip()
                    tray_id_name = str(tray.get("tray_id_name") or "").strip()
                    diameter_mm = _opt_float(tray.get("tray_diameter"), positive_only=True)
                    nominal_weight_g = _opt_float(
                        tray.get("tray_weight") or tray.get("spool_capacity_g"),
                        positive_only=True,
                    )
                    if nominal_weight_g is not None and 50.0 <= nominal_weight_g <= 10000.0:
                        capacity_g = nominal_weight_g
                    total_len_mm = _opt_float(tray.get("total_len"), positive_only=True)
                    nozzle_temp_min = _opt_int(tray.get("nozzle_temp_min"), positive_only=True)
                    nozzle_temp_max = _opt_int(tray.get("nozzle_temp_max"), positive_only=True)
                    bed_temp = _opt_int(tray.get("bed_temp"), positive_only=True)
                    drying_temp = _opt_int(tray.get("drying_temp"), positive_only=True)
                    drying_time = _opt_int(tray.get("drying_time"), positive_only=True)
                    temp_nozzle = (
                        f"{nozzle_temp_min}-{nozzle_temp_max}"
                        if (nozzle_temp_min and nozzle_temp_max)
                        else str(tray.get("temp_nozzle") or "")
                    )
                    temp_bed = str(bed_temp) if bed_temp else str(tray.get("temp_bed") or "").strip()
                else:
                    vendor, mat_label = parse_tray_metadata(
                        raw_sub_brand=raw_sub_brand,
                        raw_material=mat,
                        raw_vendor=raw_vendor,
                        tray_info_idx=None,
                    )
                    c_name = explicit_color_name
                    suggestions = suggest_third_party_metadata(
                        tray_info_idx=tray_info_idx,
                        material=mat,
                        sub_brand=raw_sub_brand,
                        color_hex=hx,
                    )
                    suggested_vendor = suggestions["suggested_brand"]
                    suggested_material_label = suggestions["suggested_material_label"]
                    suggested_color_name = suggestions["suggested_color_name"]

                est_rem_g = (
                    max(0.0, float(round(capacity_g * (remain_pct / 100.0))))
                    if (remain_pct is not None and (has_rfid or nominal_weight_g is not None))
                    else None
                )

                is_empty = not bool(uid or mat or hx)
                slots.append(
                    AmsSlotStatus(
                        slot=slot_num,
                        ams_id=ams_id,
                        tray_id=tray_id,
                        empty=is_empty,
                        has_rfid=has_rfid,
                        rfid_uid=uid,
                        material=mat,
                        material_label=mat_label,
                        tray_info_idx=tray_info_idx,
                        tray_uuid=tray_uuid,
                        tray_id_name=tray_id_name,
                        color_hex=hx,
                        color_name=c_name,
                        color_is_fallback=color_is_fallback,
                        vendor=vendor,
                        diameter_mm=diameter_mm,
                        nominal_weight_g=nominal_weight_g,
                        total_len_mm=total_len_mm,
                        remain_pct=remain_pct,
                        spool_capacity_g=capacity_g,
                        estimated_remaining_g=est_rem_g,
                        used_g=slot_used_g,
                        nozzle_temp_min=nozzle_temp_min,
                        nozzle_temp_max=nozzle_temp_max,
                        bed_temp=bed_temp,
                        drying_temp=drying_temp,
                        drying_time=drying_time,
                        temp_nozzle=temp_nozzle,
                        temp_bed=temp_bed,
                        suggested_vendor=suggested_vendor,
                        suggested_material_label=suggested_material_label,
                        suggested_color_name=suggested_color_name,
                    )
                )

        raw_mapping = root.get("ams_mapping")
        if raw_mapping is None and isinstance(ams_block, dict):
            raw_mapping = ams_block.get("ams_mapping")
        if raw_mapping is None:
            raw_mapping = root.get("ams_mapping2")
        ams_mapping: list[int] = []
        if isinstance(raw_mapping, list):
            for entry in raw_mapping:
                parsed = _opt_int(entry)
                if parsed is not None:
                    ams_mapping.append(parsed)

        return AmsStatusSnapshot(
            serial=str(data.get("serial") or root.get("serial") or serial or ""),
            gcode_state=gcode_state,
            active_slot=active_slot,
            job_id=job_id,
            job_used_g=job_used_g,
            subtask_name=subtask_name,
            gcode_file=gcode_file,
            mc_percent=mc_percent,
            layer_num=layer_num,
            ams_mapping=ams_mapping,
            slots=slots,
            updated_at=utcnow().isoformat(),
        )

    @staticmethod
    def match_spool_to_item(
        slot: AmsSlotStatus,
        candidates: list[tuple[Item, float]],
    ) -> tuple[Item, float] | None:
        """Match an AMS tray to a `filament` Item by `rfid_uid` first, then `material` + color metadata."""
        if slot.empty:
            return None

        if slot.rfid_uid:
            for item, net_g in candidates:
                item_uid = _clean_rfid_uid((item.attributes or {}).get("rfid_uid"))
                if item_uid and item_uid == slot.rfid_uid:
                    return (item, net_g)

        slot_mat = normalize_material(slot.material) or slot.material.strip().upper()
        slot_hex = normalize_hex(slot.color_hex) or ""
        slot_cname = slot.color_name.strip().lower()
        if not slot_mat:
            return None

        meta_matches: list[tuple[Item, float]] = []
        for item, net_g in candidates:
            attrs = item.attributes or {}
            item_mat = normalize_material(attrs.get("material")) or str(
                attrs.get("material") or ""
            ).strip().upper()
            if item_mat != slot_mat:
                continue
            item_hex = normalize_hex(attrs.get("color_hex")) or ""
            item_cname = str(attrs.get("color_name") or "").strip().lower()
            if slot_hex and item_hex and slot_hex == item_hex:
                meta_matches.append((item, net_g))
            elif slot_cname and item_cname and (
                slot_cname == item_cname or slot_cname in item_cname or item_cname in slot_cname
            ):
                meta_matches.append((item, net_g))
            elif not slot_hex and not slot_cname:
                meta_matches.append((item, net_g))

        if not meta_matches:
            return None
        meta_matches.sort(key=lambda pair: (0 if pair[1] > 0 else 1, pair[0].id or 0))
        return meta_matches[0]

    @staticmethod
    async def _resolve_actor_user_id(session: AsyncSession, preferred_id: int | None) -> int:
        if preferred_id and preferred_id > 0:
            return preferred_id
        user = (
            await session.execute(
                select(User).where(User.is_active == True).order_by(User.id.asc())  # noqa: E712
            )
        ).scalars().first()
        return int(user.id) if (user and user.id) else 1

    @staticmethod
    async def _current_item_net(session: AsyncSession, item: Item) -> tuple[float, int | None]:
        stocks = list(
            (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id)
                )
            ).scalars()
        )
        if stocks:
            return float(stocks[0].quantity or 0.0), stocks[0].storage_location_id
        return float(item.unassigned_quantity or 0.0), None

    @classmethod
    async def _consume_bambu_filament(
        cls,
        session: AsyncSession,
        item: Item,
        *,
        grams: float,
        slot_num: int,
        user_id: int,
        job_id: str = "",
    ) -> float:
        """Deduct `grams` from `item` stock & `net_weight_g`, recording a `StockTransaction`."""
        current, loc_id = await cls._current_item_net(session, item)
        new_net = apply_consumption(current, grams)
        actual_delta = round(new_net - current, 1)
        if actual_delta >= 0:
            return current

        note_suffix = f" [job {job_id}]" if job_id else ""
        tx_note = f"Bambu AMS Slot {slot_num} ({actual_delta:g} g){note_suffix}"[:255]

        if loc_id is not None:
            await InventoryService.adjust_stock(
                session,
                item_id=int(item.id),  # type: ignore[arg-type]
                storage_location_id=loc_id,
                user_id=user_id,
                delta=actual_delta,
                reason=TransactionReason.USAGE,
                note=tx_note,
            )
        else:
            await InventoryService.adjust_unassigned_stock(
                session,
                item_id=int(item.id),  # type: ignore[arg-type]
                delta=actual_delta,
            )

        await session.refresh(item)
        attrs = dict(item.attributes or {})
        attrs["net_weight_g"] = new_net
        tare = attrs.get("tare_weight_g")
        if tare not in (None, ""):
            try:
                attrs["gross_weight_g"] = round(new_net + float(tare), 1)
            except (TypeError, ValueError):
                pass
        item.attributes = attrs
        if new_net <= float(item.min_quantity or 0.0) and item.restock_status == RestockStatus.OK:
            item.restock_status = RestockStatus.NEEDED
            HomeAssistantService.schedule_event(
                "low_stock",
                {
                    "item_id": item.id,
                    "item_code": item.code or "",
                    "item_name": item.name,
                    "quantity": new_net,
                    "min_quantity": item.min_quantity,
                    "unit": item.unit,
                },
            )
        item.updated_at = utcnow()
        session.add(item)
        await session.commit()
        return new_net

    @staticmethod
    def _effective_job_id(snapshot: AmsStatusSnapshot) -> str:
        if snapshot.job_id:
            return snapshot.job_id
        if snapshot.subtask_name or snapshot.gcode_file:
            return f"{snapshot.subtask_name}:{snapshot.gcode_file}".strip(":")
        return ""

    @staticmethod
    def _job_cache_key(printer_id: str, snapshot: AmsStatusSnapshot) -> str:
        eff_id = BambuService._effective_job_id(snapshot)
        return f"{printer_id}:{eff_id}" if eff_id else ""

    @classmethod
    async def _resolve_ftps_credentials(
        cls, session: AsyncSession, printer_id: str, cfg: Any
    ) -> tuple[str, str]:
        printers = await SettingsService.list_bambu_printers(session)
        for p in printers:
            if printer_id in (p.serial_number, p.printer_id):
                return (p.host or "").strip(), p.access_code or ""
        return (cfg.host or "").strip(), cfg.access_code or ""

    @staticmethod
    def _find_slot_for_sliced_filament(
        snapshot: AmsStatusSnapshot,
        fil: Any,
    ) -> AmsSlotStatus | None:
        # 1) Primary: explicit ams_mapping (0-based slicer index -> physical tray 0..15)
        idx = int(fil.filament_id) - 1
        if 0 <= idx < len(snapshot.ams_mapping):
            mapped_tray = snapshot.ams_mapping[idx]
            if mapped_tray >= 0 and mapped_tray < 250:
                target_ams_id = mapped_tray // 4
                target_slot_num = (mapped_tray % 4) + 1
                for s in snapshot.slots:
                    if not s.empty and s.ams_id == target_ams_id and s.slot == target_slot_num:
                        return s

        # 2) Fallback: match by normalized color_hex + material
        fil_hex = normalize_hex(fil.color_hex) or ""
        fil_mat = normalize_material(fil.material) or str(fil.material or "").upper()
        for s in snapshot.slots:
            if s.empty:
                continue
            s_hex = normalize_hex(s.color_hex) or ""
            s_mat = normalize_material(s.material) or str(s.material or "").upper()
            if fil_hex and s_hex == fil_hex and (not fil_mat or s_mat == fil_mat):
                return s
        return None

    @classmethod
    def _apply_sliced_job_to_slots(
        cls,
        snapshot: AmsStatusSnapshot,
        sliced_job: SlicedJobData,
        *,
        deduct_on_failed: bool,
        include_rfid_spools: bool = False,
    ) -> None:
        is_finished = snapshot.gcode_state in ("FINISH", "FINISHED", "COMPLETED")
        is_failed = snapshot.gcode_state in ("FAILED", "CANCELLED")
        if not is_finished and not (is_failed and deduct_on_failed):
            return

        single_filament = len(sliced_job.filaments) == 1
        for fil in sliced_job.filaments:
            slot = cls._find_slot_for_sliced_filament(snapshot, fil)
            if slot is None and single_filament and snapshot.active_slot is not None:
                slot = next(
                    (
                        s
                        for s in snapshot.slots
                        if not s.empty and s.slot == snapshot.active_slot
                    ),
                    None,
                )
            if slot is None or slot.used_g is not None:
                continue
            if slot.has_rfid and not include_rfid_spools:
                continue

            grams: float | None = None
            if is_finished:
                grams = fil.used_g
            elif is_failed:
                if snapshot.layer_num is not None:
                    grams = sliced_job.grams_at_layer(fil.filament_id, snapshot.layer_num)
                if grams is None and snapshot.mc_percent is not None and snapshot.mc_percent > 0:
                    grams = round(fil.used_g * (snapshot.mc_percent / 100.0), 1)

            if grams is not None and grams >= MIN_DEDUCTION_THRESHOLD_G:
                slot.used_g = round(grams, 1)
                logger.info(
                    "Bambu FTPS %s (%s): mapped filament %s -> AMS slot %s (%.1fg)",
                    snapshot.gcode_state,
                    snapshot.job_id or snapshot.subtask_name,
                    fil.filament_id,
                    slot.slot,
                    slot.used_g,
                )

    @classmethod
    async def process_event(
        cls,
        session: AsyncSession,
        payload: str | bytes | dict[str, Any],
        *,
        actor_user_id: int | None = None,
        force_enabled: bool = False,
        debounce_seconds: float | None = None,
        locale: str = "en",
        printer_serial: str | None = None,
    ) -> AmsStatusSnapshot:
        """Parse an AMS report, match spools, sync AMS locations/queue, deduct consumption, and persist snapshot."""
        from app.services.integrations.ams_sync_service import AmsSyncService

        cfg = await SettingsService.get_effective_bambu_config(session)
        if not cfg.enabled and not force_enabled:
            raise RuntimeError("Bambu Lab integration is disabled")

        fallback_serial = (printer_serial or "").strip() or cfg.serial
        snapshot = cls.parse_ams_report(payload, serial=fallback_serial, locale=locale)
        user_id = await cls._resolve_actor_user_id(session, actor_user_id)
        printer_id = snapshot.serial or fallback_serial or "default"

        rows = await SettingsService.get_all_db_rows(session)
        processed_jobs: list[str] = []
        if "bambu.processed_jobs" in rows and isinstance(
            rows["bambu.processed_jobs"].value_json, list
        ):
            processed_jobs = [str(j) for j in rows["bambu.processed_jobs"].value_json if j]

        sliced_job_cache: dict[str, Any] = {}
        if "bambu.sliced_job_cache" in rows and isinstance(
            rows["bambu.sliced_job_cache"].value_json, dict
        ):
            sliced_job_cache = dict(rows["bambu.sliced_job_cache"].value_json)

        all_states: dict[str, Any] = {}
        if "bambu.last_ams_states" in rows and isinstance(
            rows["bambu.last_ams_states"].value_json, dict
        ):
            all_states = dict(rows["bambu.last_ams_states"].value_json)

        previous_snapshot: AmsStatusSnapshot | None = None
        if isinstance(all_states.get(printer_id), dict):
            previous_snapshot = AmsStatusSnapshot.from_dict(all_states[printer_id])
        elif "bambu.last_ams_state" in rows and isinstance(
            rows["bambu.last_ams_state"].value_json, dict
        ):
            cand_prev = AmsStatusSnapshot.from_dict(rows["bambu.last_ams_state"].value_json)
            if not cand_prev.serial or cand_prev.serial == printer_id:
                previous_snapshot = cand_prev
        prev_slots_by_num = (
            {(s.ams_id, s.slot): s for s in previous_snapshot.slots} if previous_snapshot else {}
        )

        slot_mappings = await AmsSyncService.get_slot_mappings(session)

        filament_items = list(
            (
                await session.execute(
                    select(Item)
                    .where(Item.plugin_type == "filament", Item.deleted_at.is_(None))
                    .order_by(Item.id.asc())
                )
            )
            .scalars()
            .all()
        )
        candidates: list[tuple[Item, float]] = []
        candidates_by_id: dict[int, tuple[Item, float]] = {}
        for it in filament_items:
            net_g, _ = await cls._current_item_net(session, it)
            candidates.append((it, net_g))
            if it.id is not None:
                candidates_by_id[it.id] = (it, net_g)

        effective_job_id = cls._effective_job_id(snapshot)
        job_already_done = bool(effective_job_id and effective_job_id in processed_jobs)
        cache_key = cls._job_cache_key(printer_id, snapshot)
        sliced_cache_dirty = False

        if (
            cfg.ftps_gcode_tracking_enabled
            and cache_key
            and not job_already_done
            and snapshot.gcode_state
            in ("RUNNING", "PREPARE", "FINISH", "FINISHED", "COMPLETED", "FAILED", "CANCELLED")
        ):
            if cache_key not in sliced_job_cache and (
                snapshot.gcode_file or snapshot.subtask_name or cls._ftps_fetcher_override is not None
            ):
                ftps_host, ftps_code = await cls._resolve_ftps_credentials(
                    session, printer_id, cfg
                )
                if (ftps_host and ftps_code) or cls._ftps_fetcher_override is not None:
                    fetcher = cls._ftps_fetcher_override or fetch_and_parse_sliced_job
                    try:
                        sliced_job = await fetcher(
                            host=ftps_host,
                            access_code=ftps_code,
                            gcode_file=snapshot.gcode_file,
                            subtask_name=snapshot.subtask_name,
                            job_id=effective_job_id,
                            port=cfg.ftps_port,
                        )
                        sliced_job_cache[cache_key] = sliced_job.to_dict()
                        # Keep only the most recent 10 cached jobs
                        if len(sliced_job_cache) > 10:
                            for old_k in list(sliced_job_cache.keys())[:-10]:
                                sliced_job_cache.pop(old_k, None)
                        sliced_cache_dirty = True
                        logger.info(
                            "Bambu FTPS cached .gcode.3mf for %s (%s): file=%s filaments=%s",
                            printer_id,
                            cache_key,
                            sliced_job.file_path,
                            [(f.filament_id, f.material, f.used_g) for f in sliced_job.filaments],
                        )
                    except Exception as exc:
                        logger.warning(
                            "Bambu FTPS .gcode.3mf fetch skipped for %s (%s): %s",
                            printer_id,
                            cache_key,
                            exc,
                        )

            if cache_key in sliced_job_cache and isinstance(sliced_job_cache[cache_key], dict):
                cls._apply_sliced_job_to_slots(
                    snapshot,
                    SlicedJobData.from_dict(sliced_job_cache[cache_key]),
                    deduct_on_failed=cfg.deduct_on_failed,
                    include_rfid_spools=cfg.ftps_include_rfid_spools,
                )

        deducted_item_ids: set[int] = set()
        active_matched_ids: set[int] = set()

        ensured_ams_ids: set[int] = set()
        for slot in snapshot.slots:
            if slot.ams_id not in ensured_ams_ids:
                await AmsSyncService.ensure_ams_unit_locations(
                    session, printer_id=printer_id, ams_id=slot.ams_id
                )
                ensured_ams_ids.add(slot.ams_id)

            prev_slot = prev_slots_by_num.get((slot.ams_id, slot.slot))
            prev_sig = AmsSyncService._slot_signature(prev_slot) if prev_slot else None
            curr_sig = AmsSyncService._slot_signature(slot)
            debounced = AmsSyncService.is_debounced(
                printer_id=printer_id,
                slot_index=slot.slot + (slot.ams_id * 10),
                signature=curr_sig,
                prev_signature=prev_sig,
                debounce_seconds=debounce_seconds,
            )

            if slot.empty:
                await AmsSyncService.clear_slot_mapping(
                    session,
                    printer_id=printer_id,
                    slot_index=slot.slot,
                    ams_id=slot.ams_id,
                    user_id=user_id,
                )
                continue

            matched = cls.match_spool_to_item(slot, candidates)
            if matched is None:
                mapped_id = AmsSyncService.resolve_mapped_item_id(
                    slot_mappings,
                    printer_id=printer_id,
                    slot_index=slot.slot,
                    ams_id=slot.ams_id,
                    rfid_uid=slot.rfid_uid,
                    slot_signature=curr_sig,
                    prev_signature=prev_sig,
                )
                if mapped_id is not None and mapped_id in candidates_by_id:
                    matched = candidates_by_id[mapped_id]
                else:
                    await AmsSyncService.clear_slot_mapping(
                        session,
                        printer_id=printer_id,
                        slot_index=slot.slot,
                        ams_id=slot.ams_id,
                        user_id=user_id,
                    )

            if matched is None:
                unknown_consumed = 0.0
                if slot.used_g and slot.used_g > 0 and not job_already_done:
                    unknown_consumed = slot.used_g
                elif (
                    snapshot.job_used_g
                    and snapshot.job_used_g > 0
                    and snapshot.gcode_state in ("FINISH", "FINISHED", "COMPLETED")
                    and (snapshot.active_slot == slot.slot or snapshot.active_slot is None)
                    and not job_already_done
                ):
                    unknown_consumed = snapshot.job_used_g

                if not debounced or unknown_consumed >= MIN_DEDUCTION_THRESHOLD_G:
                    _entry, created_item = await AmsSyncService.handle_unknown_spool(
                        session,
                        printer_id=printer_id,
                        slot_index=slot.slot,
                        rfid_uid=slot.rfid_uid,
                        material=slot.material,
                        material_label=slot.material_label,
                        color_hex=slot.color_hex,
                        color_name=slot.color_name,
                        vendor=slot.vendor,
                        spool_capacity_g=slot.estimated_remaining_g
                        if (slot.has_rfid and slot.estimated_remaining_g is not None)
                        else slot.spool_capacity_g,
                        consumed_g=unknown_consumed,
                        mode=cfg.unknown_spool_mode,
                        user_id=user_id,
                        metadata=slot.to_metadata_dict(),
                        locale=locale,
                    )
                    if created_item is not None and created_item.id is not None:
                        net_g, _ = await cls._current_item_net(session, created_item)
                        slot.matched_item_id = created_item.id
                        slot.matched_item_code = created_item.code or f"ITM-{created_item.id}"
                        slot.matched_item_name = created_item.name
                        slot.current_net_g = net_g
                        active_matched_ids.add(created_item.id)
                        candidates.append((created_item, net_g))
                        candidates_by_id[created_item.id] = (created_item, net_g)
                continue

            item, current_net = matched
            assert item.id is not None
            active_matched_ids.add(item.id)
            slot.matched_item_id = item.id
            slot.matched_item_code = item.code or f"ITM-{item.id}"
            slot.matched_item_name = item.name
            slot.current_net_g = current_net

            await AmsSyncService.move_spool_to_ams_slot(
                session,
                item,
                printer_id=printer_id,
                slot_index=slot.slot,
                ams_id=slot.ams_id,
            )

            consumed_g = 0.0
            # 1) Explicit per-slot or print-job completion weight deduction
            if slot.used_g and slot.used_g > 0 and not job_already_done:
                consumed_g = slot.used_g
            elif (
                snapshot.job_used_g
                and snapshot.job_used_g > 0
                and snapshot.gcode_state in ("FINISH", "FINISHED", "COMPLETED")
                and (snapshot.active_slot == slot.slot or snapshot.active_slot is None)
                and not job_already_done
                and not deducted_item_ids
            ):
                consumed_g = snapshot.job_used_g
            # 2) AMS RFID remain-% delta deduction against current net weight
            #    (disabled when FTPS opt-in for RFID spools is active to avoid double deduction)
            elif (
                not (cfg.ftps_gcode_tracking_enabled and cfg.ftps_include_rfid_spools)
                and slot.estimated_remaining_g is not None
                and item.id not in deducted_item_ids
                and (current_net - slot.estimated_remaining_g) >= MIN_DEDUCTION_THRESHOLD_G
            ):
                consumed_g = round(current_net - slot.estimated_remaining_g, 1)

            if consumed_g >= MIN_DEDUCTION_THRESHOLD_G:
                new_net = await cls._consume_bambu_filament(
                    session,
                    item,
                    grams=consumed_g,
                    slot_num=slot.slot,
                    user_id=user_id,
                    job_id=snapshot.job_id,
                )
                slot.current_net_g = new_net
                deducted_item_ids.add(item.id)
                candidates = [
                    (cand_it, new_net if cand_it.id == item.id else cand_net)
                    for cand_it, cand_net in candidates
                ]
                candidates_by_id[item.id] = (item, new_net)
                snapshot.deductions.append(
                    {
                        "slot": slot.slot,
                        "item_id": item.id,
                        "item_name": item.name,
                        "consumed_g": round(consumed_g, 1),
                        "remaining_net_g": new_net,
                    }
                )

        # Resolve any pending spool_removed events for spools currently present in AMS
        for matched_id in active_matched_ids:
            await AmsSyncService.resolve_pending_removed_events(session, item_id=matched_id)

        # Restore any spool that was in a slot previously and is no longer matched in any slot
        for prev_slot in prev_slots_by_num.values():
            if prev_slot.matched_item_id and prev_slot.matched_item_id not in active_matched_ids:
                prev_pair = candidates_by_id.get(prev_slot.matched_item_id)
                if prev_pair is not None:
                    prev_item = prev_pair[0]
                    raw_prev_loc = (prev_item.attributes or {}).get("ams_prev_location_id")
                    prev_loc_id = int(raw_prev_loc) if raw_prev_loc is not None else None
                    await AmsSyncService.restore_spool_from_ams(session, prev_item)
                    await AmsSyncService.handle_removed_spool(
                        session,
                        item=prev_item,
                        printer_id=printer_id,
                        slot_index=prev_slot.slot,
                        ams_id=prev_slot.ams_id,
                        prev_location_id=prev_loc_id,
                    )

        snap_dict = snapshot.to_dict()
        all_states[printer_id] = snap_dict
        updates: dict[str, Any] = {
            "bambu.last_ams_state": snap_dict,
            "bambu.last_ams_states": all_states,
        }
        if effective_job_id and snapshot.deductions and not job_already_done:
            processed_jobs.append(effective_job_id)
            updates["bambu.processed_jobs"] = processed_jobs[-50:]
        if sliced_cache_dirty:
            updates["bambu.sliced_job_cache"] = sliced_job_cache

        await SettingsService.update_many(session, updates, user_id=actor_user_id)
        return snapshot

    @classmethod
    async def mark_slot_matched_in_snapshot(
        cls,
        session: AsyncSession,
        *,
        slot_index: int,
        item: Item,
        rfid_uid: str | None = None,
        printer_id: str | None = None,
        ams_id: int | None = None,
        actor_user_id: int | None = None,
    ) -> None:
        """Stage `bambu.last_ams_state(s)` update in the active transaction so slot shows matched item."""
        rows = await SettingsService.get_all_db_rows(session)

        def _patch_raw(raw: dict[str, Any]) -> dict[str, Any] | None:
            slots = raw.get("slots")
            if not isinstance(slots, list):
                return None
            updated = False
            new_slots: list[Any] = []
            for s in slots:
                if not isinstance(s, dict):
                    new_slots.append(s)
                    continue
                ams_ok = ams_id is None or int(s.get("ams_id", 0) or 0) == int(ams_id)
                match_slot = s.get("slot") == slot_index and ams_ok
                match_rfid = bool(rfid_uid and s.get("rfid_uid") == rfid_uid)
                if match_slot or match_rfid:
                    s_copy = dict(s)
                    s_copy["matched_item_id"] = item.id
                    s_copy["matched_item_name"] = item.name
                    new_slots.append(s_copy)
                    updated = True
                else:
                    new_slots.append(s)
            if not updated:
                return None
            new_raw = dict(raw)
            new_raw["slots"] = new_slots
            return new_raw

        if "bambu.last_ams_state" in rows and isinstance(rows["bambu.last_ams_state"].value_json, dict):
            raw = rows["bambu.last_ams_state"].value_json
            if not printer_id or (raw.get("serial") or "default") == printer_id:
                patched = _patch_raw(raw)
                if patched is not None:
                    await SettingsService.set_setting(
                        session,
                        key="bambu.last_ams_state",
                        value=patched,
                        user_id=actor_user_id,
                    )

        if "bambu.last_ams_states" in rows and isinstance(rows["bambu.last_ams_states"].value_json, dict):
            all_states = dict(rows["bambu.last_ams_states"].value_json)
            states_changed = False
            for pid, raw in list(all_states.items()):
                if printer_id and pid != printer_id:
                    continue
                if isinstance(raw, dict):
                    patched = _patch_raw(raw)
                    if patched is not None:
                        all_states[pid] = patched
                        states_changed = True
            if states_changed:
                await SettingsService.set_setting(
                    session,
                    key="bambu.last_ams_states",
                    value=all_states,
                    user_id=actor_user_id,
                )

    @classmethod
    async def get_last_ams_snapshot(
        cls,
        session: AsyncSession,
        *,
        include_when_disabled: bool = False,
    ) -> AmsStatusSnapshot | None:
        cfg = await SettingsService.get_effective_bambu_config(session)
        if not cfg.enabled and not include_when_disabled:
            return None
        rows = await SettingsService.get_all_db_rows(session)
        if "bambu.last_ams_state" not in rows:
            return None
        raw = rows["bambu.last_ams_state"].value_json
        if not isinstance(raw, dict):
            return None
        return AmsStatusSnapshot.from_dict(raw)

    @classmethod
    async def get_all_ams_snapshots(
        cls,
        session: AsyncSession,
        *,
        include_when_disabled: bool = False,
    ) -> list[AmsStatusSnapshot]:
        """Return all persisted printer AMS snapshots (multi-printer + single-printer fallback)."""
        cfg = await SettingsService.get_effective_bambu_config(session)
        if not cfg.enabled and not include_when_disabled:
            return []
        rows = await SettingsService.get_all_db_rows(session)
        snapshots_by_printer: dict[str, AmsStatusSnapshot] = {}

        if "bambu.last_ams_states" in rows and isinstance(
            rows["bambu.last_ams_states"].value_json, dict
        ):
            for pid, raw in rows["bambu.last_ams_states"].value_json.items():
                if isinstance(raw, dict):
                    snap = AmsStatusSnapshot.from_dict(raw)
                    key = snap.serial or str(pid) or "default"
                    snapshots_by_printer[key] = snap

        if "bambu.last_ams_state" in rows and isinstance(
            rows["bambu.last_ams_state"].value_json, dict
        ):
            snap = AmsStatusSnapshot.from_dict(rows["bambu.last_ams_state"].value_json)
            key = snap.serial or cfg.serial or "default"
            if key not in snapshots_by_printer:
                snapshots_by_printer[key] = snap

        return list(snapshots_by_printer.values())

    @staticmethod
    def _format_synced_hhmm(updated_at: str) -> str:
        raw = (updated_at or "").strip()
        if not raw:
            return "—"
        if "T" in raw and len(raw) >= 16:
            return raw.split("T", 1)[1][:5]
        if " " in raw and len(raw) >= 16:
            return raw.split(" ", 1)[1][:5]
        return raw[:5]

    @staticmethod
    def _shorten_serial(serial: str) -> str:
        clean = (serial or "").strip()
        if not clean or len(clean) <= 10:
            return clean
        return f"{clean[:4]}…{clean[-4:]}"

    @staticmethod
    def resolve_tray_display_fields(
        *,
        matched_item_name: str = "",
        tray_info_idx: str = "",
        material_label: str = "",
        material: str = "",
        vendor: str = "",
        suggested_vendor: str = "",
        has_rfid: bool = False,
    ) -> dict[str, str]:
        """Resolve display name & vendor using BBL profile cache and strict Manual fallback."""
        cached = resolve_tray_info(tray_info_idx) if tray_info_idx else None
        cached_profile = str((cached or {}).get("profile_name") or "").strip()
        cached_vendor = str((cached or {}).get("vendor") or "").strip()

        clean_vendor = (vendor or "").strip()
        clean_sug_vendor = (suggested_vendor or "").strip()
        if has_rfid:
            display_vendor = cached_vendor or clean_vendor or "Bambu Lab"
        else:
            if cached_vendor:
                display_vendor = cached_vendor
            elif clean_vendor:
                display_vendor = clean_vendor
            elif clean_sug_vendor and clean_sug_vendor.lower() != "bambu lab":
                display_vendor = clean_sug_vendor
            else:
                display_vendor = "Unknown"

        clean_matched = (matched_item_name or "").strip()
        clean_sub = (material_label or "").strip()
        clean_mat = (material or "").strip()
        fallback_name = (
            format_ams_material_display(
                vendor=clean_vendor,
                material_label=clean_sub,
                material=clean_mat,
            )
            if (clean_sub or clean_mat)
            else "Unknown"
        )
        display_name = clean_matched or cached_profile or fallback_name

        return {
            "display_name": display_name,
            "display_vendor": display_vendor,
            "cached_vendor": cached_vendor,
            "cached_profile_name": cached_profile,
        }

    @classmethod
    def build_manual_capture_url(
        cls,
        *,
        tray_info_idx: str = "",
        material: str = "",
        color_hex: str = "",
        printer_id: str = "",
        slot_index: int | None = None,
        ams_id: int = 0,
        queue_id: int | None = None,
    ) -> str:
        """Build prefilled `/items/capture?domain=filament&...` URL for a Manual AMS spool."""
        cached = resolve_tray_info(tray_info_idx) if tray_info_idx else None
        brand = str((cached or {}).get("vendor") or "").strip()
        name = str((cached or {}).get("profile_name") or "").strip()
        mat = normalize_material(material) or (material or "").strip().upper()
        hx = normalize_hex(color_hex) or ""

        params: list[tuple[str, str]] = [("domain", "filament")]
        if brand:
            params.append(("brand", brand))
        if name:
            params.append(("name", name))
        if mat:
            params.append(("material", mat))
        if hx:
            params.append(("color_hex", hx))
        if (printer_id or "").strip():
            params.append(("ams_printer_id", printer_id.strip()))
        if slot_index is not None:
            params.append(("ams_slot_index", str(int(slot_index))))
        if ams_id:
            params.append(("ams_ams_id", str(int(ams_id))))
        if queue_id is not None:
            params.append(("ams_queue_id", str(int(queue_id))))
        return f"/items/capture?{urlencode(params)}"

    @classmethod
    def build_ams_units_view(
        cls,
        snapshots: list[AmsStatusSnapshot],
        pending_events: list[Any],
        *,
        printer_names: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Group printer snapshots into per-AMS-unit view dicts and sorted printer IDs."""
        units: list[dict[str, Any]] = []
        printers: list[str] = []

        for snap in snapshots:
            printer_id = snap.serial or "default"
            if printer_id not in printers:
                printers.append(printer_id)

            slots_by_ams: dict[int, list[AmsSlotStatus]] = {}
            for s in snap.slots:
                slots_by_ams.setdefault(int(s.ams_id or 0), []).append(s)
            if not slots_by_ams:
                slots_by_ams[0] = []

            for ams_id in sorted(slots_by_ams.keys()):
                unit_slots = sorted(slots_by_ams[ams_id], key=lambda x: x.slot)
                letter = chr(65 + ams_id) if 0 <= ams_id < 26 else str(ams_id)
                safe_pid = re.sub(r"[^A-Za-z0-9_-]", "_", printer_id)
                unit_key = f"{safe_pid}_ams_{ams_id}"

                slot_event_map: dict[int, Any] = {}
                slot_display_map: dict[int, dict[str, str]] = {}
                unknown_count = 0
                mini_dots: list[dict[str, Any]] = []

                for slot in unit_slots:
                    resolved = cls.resolve_tray_display_fields(
                        matched_item_name=slot.matched_item_name if slot.matched_item_id else "",
                        tray_info_idx=slot.tray_info_idx,
                        material_label=slot.material_label,
                        material=slot.material,
                        vendor=slot.vendor,
                        suggested_vendor=slot.suggested_vendor,
                        has_rfid=bool(slot.rfid_uid),
                    )
                    mini_dots.append(
                        {
                            "slot": slot.slot,
                            "empty": slot.empty,
                            "color_hex": slot.color_hex or "",
                            "label": slot.color_name or resolved["display_name"] or f"Slot {slot.slot}",
                        }
                    )
                    matched_evt = None
                    if not slot.empty and not slot.matched_item_id:
                        unknown_count += 1
                        for evt in pending_events:
                            evt_pid = evt.last_printer_id or evt.printer_id or "default"
                            rfid_match = bool(slot.rfid_uid and evt.rfid_uid == slot.rfid_uid)
                            no_rfid_match = (
                                (not slot.rfid_uid)
                                and (not evt.rfid_uid)
                                and (evt_pid == printer_id or not snap.serial)
                                and ((evt.material or "") == (slot.material or ""))
                                and ((evt.color_hex or "") == (slot.color_hex or ""))
                                and ((evt.vendor or "") == (slot.vendor or ""))
                            )
                            if rfid_match or no_rfid_match:
                                slot_event_map[slot.slot] = evt
                                matched_evt = evt
                                break
                    if not slot.empty and not slot.rfid_uid:
                        resolved["manual_capture_url"] = cls.build_manual_capture_url(
                            tray_info_idx=slot.tray_info_idx,
                            material=slot.material,
                            color_hex=slot.color_hex,
                            printer_id=printer_id,
                            slot_index=slot.slot,
                            ams_id=ams_id,
                            queue_id=matched_evt.id if matched_evt is not None else None,
                        )
                    slot_display_map[slot.slot] = resolved

                raw_serial = (snap.serial or "").strip()
                friendly_name = (
                    (printer_names or {}).get(printer_id)
                    or (printer_names or {}).get("default")
                    or ""
                ).strip()
                short_serial = cls._shorten_serial(raw_serial)
                printer_label = friendly_name or short_serial or "Printer"
                printer_title = (
                    f"{friendly_name} · {raw_serial}"
                    if (friendly_name and raw_serial)
                    else (raw_serial or friendly_name or "Printer")
                )

                units.append(
                    {
                        "unit_key": unit_key,
                        "printer_id": printer_id,
                        "printer_serial": raw_serial,
                        "printer_label": printer_label,
                        "printer_title": printer_title,
                        "ams_id": ams_id,
                        "ams_label": f"AMS-{letter}",
                        "slot_prefix": letter,
                        "gcode_state": snap.gcode_state or "IDLE",
                        "updated_at": snap.updated_at or "",
                        "synced_hhmm": cls._format_synced_hhmm(snap.updated_at or ""),
                        "slots": unit_slots,
                        "unknown_count": unknown_count,
                        "mini_dots": mini_dots,
                        "slot_event_map": slot_event_map,
                        "slot_display": slot_display_map,
                    }
                )

        return units, printers

    @classmethod
    def build_ams_queue_rows(
        cls,
        snapshots: list[AmsStatusSnapshot],
        pending_events: list[Any],
        *,
        printer_names: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Build Queue tab rows with live inserted (`eingelegt`) vs unloaded (`entnommen`) status."""
        active_slots: list[tuple[str, AmsSlotStatus]] = []
        for snap in snapshots:
            pid = snap.serial or "default"
            for s in snap.slots:
                if not s.empty:
                    active_slots.append((pid, s))

        rows: list[dict[str, Any]] = []
        for evt in pending_events:
            meta = evt.metadata_json or {}
            evt_pid = evt.last_printer_id or evt.printer_id or "default"
            evt_ams_id = int(meta.get("ams_id", 0) or 0)
            ams_letter = chr(65 + evt_ams_id) if 0 <= evt_ams_id < 26 else str(evt_ams_id)
            slot_num = evt.last_slot_index or evt.slot_index
            is_removed_evt = getattr(evt, "event_type", "unknown_spool") == "spool_removed"
            is_inserted = False
            matched_detail_key = ""
            if not is_removed_evt:
                for slot_pid, slot in active_slots:
                    rfid_match = bool(slot.rfid_uid and evt.rfid_uid == slot.rfid_uid)
                    no_rfid_match = (
                        (not slot.rfid_uid)
                        and (not evt.rfid_uid)
                        and (evt_pid == slot_pid or slot_pid == "default" or evt_pid == "default")
                        and ((evt.material or "") == (slot.material or ""))
                        and ((evt.color_hex or "") == (slot.color_hex or ""))
                        and ((evt.vendor or "") == (slot.vendor or ""))
                    )
                    if rfid_match or no_rfid_match:
                        is_inserted = True
                        safe_slot_pid = re.sub(r"[^A-Za-z0-9_-]", "_", slot_pid)
                        matched_detail_key = f"{safe_slot_pid}_ams_{int(slot.ams_id or 0)}:{slot.slot}"
                        break

            raw_serial = "" if evt_pid == "default" else str(evt_pid).strip()
            friendly_name = (
                (printer_names or {}).get(evt_pid)
                or (printer_names or {}).get("default")
                or ""
            ).strip()
            short_serial = cls._shorten_serial(raw_serial)
            printer_label = friendly_name or short_serial or "Printer"
            printer_title = (
                f"{friendly_name} · {raw_serial}"
                if (friendly_name and raw_serial)
                else (raw_serial or friendly_name or "Printer")
            )

            resolved = cls.resolve_tray_display_fields(
                matched_item_name=str(meta.get("item_name") or "") if is_removed_evt else "",
                tray_info_idx=str(meta.get("tray_info_idx") or ""),
                material_label=evt.material_label or "",
                material=evt.material or "",
                vendor=evt.vendor or "",
                suggested_vendor=str(meta.get("suggested_vendor") or ""),
                has_rfid=bool(evt.rfid_uid),
            )
            manual_capture_url = (
                ""
                if (evt.rfid_uid or is_removed_evt)
                else cls.build_manual_capture_url(
                    tray_info_idx=str(meta.get("tray_info_idx") or ""),
                    material=evt.material or "",
                    color_hex=evt.color_hex or "",
                    printer_id=evt_pid,
                    slot_index=slot_num,
                    ams_id=evt_ams_id,
                    queue_id=evt.id,
                )
            )
            rows.append(
                {
                    "event": evt,
                    "event_type": getattr(evt, "event_type", "unknown_spool"),
                    "matched_item_id": evt.matched_item_id,
                    "suggested_location_id": meta.get("suggested_location_id"),
                    "default_storage_location_id": meta.get("default_storage_location_id"),
                    "printer_id": evt_pid,
                    "printer_label": printer_label,
                    "printer_title": printer_title,
                    "ams_id": evt_ams_id,
                    "ams_label": f"AMS-{ams_letter}",
                    "slot_num": slot_num,
                    "slot_code": f"{ams_letter}{slot_num}",
                    "is_inserted": is_inserted,
                    "status_label": "eingelegt" if is_inserted else "entnommen",
                    "detail_key": matched_detail_key if is_inserted else f"queue:{evt.id}",
                    "display_name": resolved["display_name"],
                    "display_vendor": resolved["display_vendor"],
                    "manual_capture_url": manual_capture_url,
                }
            )
        return rows

    @classmethod
    async def poll_single_printer(
        cls,
        session: AsyncSession,
        printer: Any,
        *,
        actor_user_id: int | None = None,
        force: bool = False,
        timeout: float | None = None,
    ) -> AmsStatusSnapshot:
        """Poll a single BambuPrinter record over MQTT, updating its status/error timestamps."""
        if not printer.enabled and not force:
            raise MqttTransportError(f"Printer '{printer.name}' is disabled")
        host = (printer.host or "").strip()
        serial = (printer.serial_number or "").strip()
        if not host or not serial:
            raise MqttTransportError(f"Printer '{printer.name}' requires host and serial number")

        poller = cls._mqtt_poller_override or mqtt_poll_single_report
        pushall_req = json.dumps(
            {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}
        )
        effective_timeout = float(timeout) if timeout is not None else BAMBU_MQTT_TIMEOUT_SECONDS
        try:
            raw_report = await poller(
                host=host,
                port=int(printer.port or 8883),
                subscribe_topic=f"device/{serial}/report",
                request_topic=f"device/{serial}/request",
                request_payload=pushall_req,
                username="bblp",
                password=printer.access_code or "",
                use_tls=bool(printer.tls),
                timeout=effective_timeout,
            )
            snapshot = await cls.process_event(
                session,
                raw_report,
                actor_user_id=actor_user_id,
                force_enabled=True,
                printer_serial=serial,
            )
        except Exception as exc:
            printer.last_status = "error"
            printer.last_error = str(exc)[:500]
            printer.updated_at = utcnow()
            session.add(printer)
            await session.commit()
            raise

        now = utcnow()
        printer.last_synced_at = now
        printer.last_status = "ok"
        printer.last_error = None
        printer.updated_at = now
        session.add(printer)
        await session.commit()
        return snapshot

    @classmethod
    async def poll_printer_once(
        cls,
        session: AsyncSession,
        *,
        printer_id: str | int | None = None,
        actor_user_id: int | None = None,
        force: bool = False,
        timeout: float | None = None,
    ) -> AmsStatusSnapshot:
        """Connect to a configured Bambu Lab MQTT broker (`bblp`), request `pushall`, and sync AMS."""
        if printer_id is not None:
            printer = await SettingsService.get_bambu_printer(session, printer_id)
            if printer is None:
                raise MqttTransportError("Bambu Lab printer not found")
            return await cls.poll_single_printer(
                session,
                printer,
                actor_user_id=actor_user_id,
                force=force,
                timeout=timeout,
            )

        printers = await SettingsService.list_bambu_printers(session)
        if printers:
            candidates = [p for p in printers if p.enabled] if not force else printers
            if not candidates:
                raise MqttTransportError("Bambu Lab integration is disabled")
            return await cls.poll_single_printer(
                session,
                candidates[0],
                actor_user_id=actor_user_id,
                force=force,
                timeout=timeout,
            )

        cfg = await SettingsService.get_effective_bambu_config(session)
        if not cfg.enabled and not force:
            raise MqttTransportError("Bambu Lab integration is disabled")
        if not cfg.is_configured:
            raise MqttTransportError("Bambu Lab host and printer serial are required")

        poller = cls._mqtt_poller_override or mqtt_poll_single_report
        pushall_req = json.dumps(
            {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}
        )
        effective_timeout = float(timeout) if timeout is not None else BAMBU_MQTT_TIMEOUT_SECONDS
        raw_report = await poller(
            host=cfg.host,
            port=cfg.port,
            subscribe_topic=f"device/{cfg.serial}/report",
            request_topic=f"device/{cfg.serial}/request",
            request_payload=pushall_req,
            username="bblp",
            password=cfg.access_code,
            use_tls=cfg.tls,
            timeout=effective_timeout,
        )
        return await cls.process_event(
            session,
            raw_report,
            actor_user_id=actor_user_id,
            force_enabled=force,
        )

    @classmethod
    def notify_poll_settings_changed(cls) -> None:
        """Wake the background poller so interval or printer-enablement changes apply immediately."""
        if cls._wake_event is not None:
            cls._wake_event.set()

    @classmethod
    def start_background_listener(cls, poll_interval_seconds: float | None = None) -> asyncio.Task[None]:
        if cls._listener_task is not None and not cls._listener_task.done():
            return cls._listener_task
        cls._stop_event = asyncio.Event()
        cls._wake_event = asyncio.Event()
        cls._listener_task = asyncio.create_task(cls._listener_loop(poll_interval_seconds))
        return cls._listener_task

    @classmethod
    async def stop_background_listener(cls) -> None:
        if cls._stop_event is not None:
            cls._stop_event.set()
        if cls._wake_event is not None:
            cls._wake_event.set()
        if cls._listener_task is not None:
            cls._listener_task.cancel()
            try:
                await cls._listener_task
            except (asyncio.CancelledError, Exception):
                pass
            cls._listener_task = None

    @classmethod
    async def _listener_loop(cls, interval_override: float | None = None) -> None:
        from app.services.integrations.ams_sync_service import AmsSyncService

        assert cls._stop_event is not None
        while not cls._stop_event.is_set():
            interval = 60.0
            try:
                if interval_override is not None:
                    interval = max(15.0, float(interval_override))
                else:
                    factory = get_session_factory()
                    async with factory() as session:
                        interval = float(await SettingsService.get_bambu_poll_interval_seconds(session))
            except asyncio.CancelledError:
                break
            except Exception:
                interval = 60.0

            stop_task = asyncio.create_task(cls._stop_event.wait())
            wake_task = (
                asyncio.create_task(cls._wake_event.wait())
                if cls._wake_event is not None
                else None
            )
            wait_tasks = [stop_task] + ([wake_task] if wake_task is not None else [])
            try:
                done, pending = await asyncio.wait(
                    wait_tasks,
                    timeout=max(15.0, interval),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if stop_task in done or cls._stop_event.is_set():
                    break
                if wake_task is not None and wake_task in done:
                    cls._wake_event.clear()
                    continue
            except asyncio.CancelledError:
                for task in wait_tasks:
                    task.cancel()
                break

            try:
                factory = get_session_factory()
                async with factory() as session:
                    await AmsSyncService.poll_all_printers(session)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Bambu background poll skipped/failed (non-blocking): %s", exc)
