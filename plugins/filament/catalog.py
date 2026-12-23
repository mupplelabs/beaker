from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import (
    DEFAULT_OPENFILAMENTDB_BASE_URL,
    SettingsService,
)
from plugins.filament.schema import normalize_hex, normalize_material

DEFAULT_SPOOLMAN_DATA_DIR = Path(__file__).parent / "data" / "spoolman"
_FILAMENTS_FILENAME = "filaments.json"
_MATERIALS_FILENAME = "materials.json"

_CATALOG_FIELDS = (
    "id",
    "manufacturer",
    "name",
    "material",
    "density",
    "weight",
    "diameter",
    "spool_weight",
    "color_hex",
    "color_hexes",
    "multi_color_direction",
    "extruder_temp",
    "bed_temp",
    "finish",
    "pattern",
    "translucent",
    "glow",
)


@dataclass(slots=True)
class OpenFilamentCatalogSyncResult:
    ok: bool
    filament_count: int = 0
    material_count: int = 0
    synced_at: str = ""
    error: str = ""


# In-memory cache keyed by resolved data_dir path.
# Value: (filaments_list, materials_by_upper_name, raw_materials_list)
_MEMORY_CACHE: dict[Path, tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]] = {}


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    """Write JSON payload atomically using a temporary file in the same directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_records(payload: Any, *, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
        # Some SpoolmanDB variants map key -> object
        if all(isinstance(v, dict) for v in payload.values()):
            out: list[dict[str, Any]] = []
            for k, v in payload.items():
                row = dict(v)
                row.setdefault("material", k)
                out.append(row)
            return out
    return []


def _to_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _clean_hex_bare(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = normalize_hex(raw)
    return norm.lstrip("#") if norm else None


def map_catalog_entry_to_attributes(entry: dict[str, Any]) -> dict[str, Any]:
    """Map a Spoolman-catalog filament entry into BEAKER filament attributes."""
    raw_id = str(entry.get("id") or "").strip()
    catalog_id = (
        raw_id if raw_id.startswith("ofd_") else f"ofd_{raw_id}"
    ) if raw_id else None

    raw_hex = entry.get("color_hex")
    hexes = entry.get("color_hexes") if isinstance(entry.get("color_hexes"), list) else []
    chosen_hex = normalize_hex(raw_hex) if raw_hex else None
    if not chosen_hex and hexes:
        chosen_hex = normalize_hex(str(hexes[0]))

    raw_mat = str(entry.get("material") or "").strip()
    norm_mat = normalize_material(raw_mat) or (raw_mat or None)

    extruder_temp = _to_int_or_none(entry.get("extruder_temp"))
    bed_temp = _to_int_or_none(entry.get("bed_temp"))
    spool_weight = _to_float_or_none(entry.get("spool_weight"))
    weight = _to_float_or_none(entry.get("weight"))
    diameter = _to_float_or_none(entry.get("diameter"))

    attrs: dict[str, Any] = {
        "brand": str(entry.get("manufacturer") or "").strip() or None,
        "material": norm_mat,
        "color_name": str(entry.get("name") or "").strip() or None,
        "color_hex": chosen_hex,
        "diameter_mm": diameter,
        "tare_weight_g": spool_weight,
        "nominal_weight_g": weight,
        "net_weight_g": weight,
        "temp_nozzle": str(extruder_temp) if extruder_temp is not None else None,
        "temp_bed": str(bed_temp) if bed_temp is not None else None,
        "catalog_id": catalog_id,
        "finish": str(entry.get("finish") or "").strip() or None,
        "pattern": str(entry.get("pattern") or "").strip() or None,
        "translucent": bool(entry["translucent"]) if entry.get("translucent") is not None else None,
        "glow": bool(entry["glow"]) if entry.get("glow") is not None else None,
    }
    return {k: v for k, v in attrs.items() if v is not None}


class OpenFilamentDbCatalogService:
    """Offline-capable Open Filament Database Spoolman External Catalog service."""

    def __init__(
        self,
        base_url: str = DEFAULT_OPENFILAMENTDB_BASE_URL,
        *,
        data_dir: Path | None = None,
        timeout_s: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_OPENFILAMENTDB_BASE_URL).strip().rstrip("/")
        self.data_dir = (data_dir or DEFAULT_SPOOLMAN_DATA_DIR).resolve()
        self.timeout_s = timeout_s
        self._http_client = http_client

    @property
    def filaments_path(self) -> Path:
        return self.data_dir / _FILAMENTS_FILENAME

    @property
    def materials_path(self) -> Path:
        return self.data_dir / _MATERIALS_FILENAME

    @classmethod
    def invalidate_cache(cls, data_dir: Path | None = None) -> None:
        if data_dir is None:
            _MEMORY_CACHE.clear()
        else:
            _MEMORY_CACHE.pop(data_dir.resolve(), None)

    def _load_cached(
        self,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
        cached = _MEMORY_CACHE.get(self.data_dir)
        if cached is not None:
            return cached

        filaments: list[dict[str, Any]] = []
        raw_materials: list[dict[str, Any]] = []
        materials_by_name: dict[str, dict[str, Any]] = {}

        if self.materials_path.is_file():
            try:
                raw_mat_payload = json.loads(self.materials_path.read_text(encoding="utf-8"))
                raw_materials = _extract_records(raw_mat_payload, keys=("materials", "items"))
                for mat in raw_materials:
                    key = str(mat.get("material") or mat.get("name") or "").strip().upper()
                    if key:
                        materials_by_name[key] = mat
            except Exception:
                raw_materials = []
                materials_by_name = {}

        if self.filaments_path.is_file():
            try:
                raw_fil_payload = json.loads(self.filaments_path.read_text(encoding="utf-8"))
                raw_filaments = _extract_records(raw_fil_payload, keys=("filaments", "items"))
                for item in raw_filaments:
                    filaments.append(self._normalize_catalog_item(item, materials_by_name))
            except Exception:
                filaments = []

        bundle = (filaments, materials_by_name, raw_materials)
        _MEMORY_CACHE[self.data_dir] = bundle
        return bundle

    @staticmethod
    def _normalize_catalog_item(
        raw: dict[str, Any],
        materials_by_name: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        mat_name = str(raw.get("material") or "").strip()
        mat_fallback = materials_by_name.get(mat_name.upper(), {}) if mat_name else {}

        extruder_temp = _to_int_or_none(raw.get("extruder_temp"))
        if extruder_temp is None:
            extruder_temp = _to_int_or_none(mat_fallback.get("extruder_temp"))

        bed_temp = _to_int_or_none(raw.get("bed_temp"))
        if bed_temp is None:
            bed_temp = _to_int_or_none(mat_fallback.get("bed_temp"))

        density = _to_float_or_none(raw.get("density"))
        if density is None:
            density = _to_float_or_none(mat_fallback.get("density"))

        raw_hexes = raw.get("color_hexes")
        color_hexes: list[str] | None = None
        if isinstance(raw_hexes, list):
            cleaned = [c for c in (_clean_hex_bare(x) for x in raw_hexes) if c]
            color_hexes = cleaned or None

        color_hex = _clean_hex_bare(raw.get("color_hex"))

        out: dict[str, Any] = {
            "id": str(raw.get("id") or "").strip(),
            "manufacturer": str(raw.get("manufacturer") or "").strip(),
            "name": str(raw.get("name") or "").strip(),
            "material": mat_name,
            "density": density,
            "weight": _to_float_or_none(raw.get("weight")),
            "diameter": _to_float_or_none(raw.get("diameter")),
            "spool_weight": _to_float_or_none(raw.get("spool_weight")),
            "color_hex": color_hex,
            "color_hexes": color_hexes,
            "multi_color_direction": (
                str(raw.get("multi_color_direction")).strip()
                if raw.get("multi_color_direction")
                else None
            ),
            "extruder_temp": extruder_temp,
            "bed_temp": bed_temp,
            "finish": str(raw.get("finish")).strip() if raw.get("finish") else None,
            "pattern": str(raw.get("pattern")).strip() if raw.get("pattern") else None,
            "translucent": (
                bool(raw["translucent"]) if raw.get("translucent") is not None else None
            ),
            "glow": bool(raw["glow"]) if raw.get("glow") is not None else None,
        }
        return {k: out[k] for k in _CATALOG_FIELDS}

    async def _fetch_json(self, url: str) -> Any:
        if self._http_client is not None:
            resp = await self._http_client.get(url)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=self.timeout_s, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    async def sync_all(
        self,
        session: AsyncSession,
        *,
        user_id: int | None = None,
    ) -> OpenFilamentCatalogSyncResult:
        """Download filaments.json + materials.json, store atomically, and update SystemSetting."""
        try:
            filaments_payload = await self._fetch_json(f"{self.base_url}/{_FILAMENTS_FILENAME}")
            materials_payload = await self._fetch_json(f"{self.base_url}/{_MATERIALS_FILENAME}")
        except Exception as exc:
            return OpenFilamentCatalogSyncResult(ok=False, error=str(exc) or "Download failed")

        filaments = _extract_records(filaments_payload, keys=("filaments", "items"))
        materials = _extract_records(materials_payload, keys=("materials", "items"))

        try:
            _atomic_write_json(self.filaments_path, filaments_payload)
            _atomic_write_json(self.materials_path, materials_payload)
        except Exception as exc:
            return OpenFilamentCatalogSyncResult(ok=False, error=str(exc) or "Failed to write catalog")

        self.invalidate_cache(self.data_dir)
        synced_at = datetime.now(timezone.utc).isoformat()
        await SettingsService.save_filament_sync_metadata(
            session,
            version="spoolman",
            synced_at=synced_at,
            entry_count=len(filaments),
            material_count=len(materials),
            user_id=user_id,
        )
        return OpenFilamentCatalogSyncResult(
            ok=True,
            filament_count=len(filaments),
            material_count=len(materials),
            synced_at=synced_at,
        )

    def get_counts(self) -> tuple[int, int]:
        filaments, _, materials = self._load_cached()
        return len(filaments), len(materials)

    def list_manufacturers(self, q: str = "", limit: int = 100) -> list[dict[str, Any]]:
        filaments, _, _ = self._load_cached()
        counts: dict[str, int] = {}
        for item in filaments:
            mfr = item.get("manufacturer") or ""
            if mfr:
                counts[mfr] = counts.get(mfr, 0) + 1

        q_low = (q or "").strip().lower()
        results = [
            {"name": mfr, "count": cnt}
            for mfr, cnt in sorted(counts.items(), key=lambda kv: kv[0].lower())
            if not q_low or q_low in mfr.lower()
        ]
        return results[: max(1, min(limit, 500))]

    def search(
        self,
        *,
        manufacturer: str = "",
        material: str = "",
        q: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        filaments, _, _ = self._load_cached()
        if not filaments:
            return []

        mfr_low = (manufacturer or "").strip().lower()
        mat_low = (material or "").strip().lower()
        tokens = [tok for tok in (q or "").strip().lower().split() if tok]
        cap = max(1, min(limit, 200))

        matches: list[dict[str, Any]] = []
        for item in filaments:
            if mfr_low and (item.get("manufacturer") or "").lower() != mfr_low:
                continue
            if mat_low and (item.get("material") or "").lower() != mat_low:
                continue
            if tokens:
                haystack = " ".join(
                    str(item.get(k) or "")
                    for k in ("manufacturer", "name", "material", "finish", "pattern")
                ).lower()
                if not all(tok in haystack for tok in tokens):
                    continue
            matches.append(item)
            if len(matches) >= cap:
                break
        return matches
