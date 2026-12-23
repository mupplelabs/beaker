"""Filament lookup provider chain with local SQLite cache and Open Filament Database."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import FilamentCatalogCache, utcnow
from app.services.settings_service import SettingsService
from plugins.filament.catalog import (
    OpenFilamentCatalogSyncResult,
    OpenFilamentDbCatalogService,
    map_catalog_entry_to_attributes,
)
from plugins.filament.ofd_sqlite import (
    DEFAULT_OFD_SQLITE_URL,
    FilamentLookupService,
    OfdSqliteStatus,
    OfdSqliteSyncResult,
)
from plugins.filament.schema import (
    DEFAULT_DIAMETER_MM,
    is_valid_ean,
    lookup_ean as lookup_bundled_ean,
    normalize_hex,
    normalize_material,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 4.0


@dataclass
class OpenFilamentSyncResult:
    ok: bool
    version: str = ""
    generated_at: str = ""
    count: int = 0
    error: str | None = None


@dataclass
class NormalizedFilamentEntry:
    ean: str
    brand: str | None = None
    material: str | None = None
    color_name: str | None = None
    color_hex: str | None = None
    diameter_mm: float = DEFAULT_DIAMETER_MM
    tare_weight_g: float | None = None
    net_weight_g: float | None = None
    temp_nozzle: str | None = None
    temp_bed: str | None = None
    raw_json: dict[str, Any] | None = None

    def to_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "ean": self.ean,
            "diameter_mm": self.diameter_mm or DEFAULT_DIAMETER_MM,
        }
        if self.brand:
            attrs["brand"] = self.brand
        if self.material:
            attrs["material"] = self.material
        if self.color_name:
            attrs["color_name"] = self.color_name
        if self.color_hex:
            attrs["color_hex"] = self.color_hex
        if self.tare_weight_g is not None:
            attrs["tare_weight_g"] = self.tare_weight_g
        if self.net_weight_g is not None:
            attrs["net_weight_g"] = self.net_weight_g
        if self.temp_nozzle:
            attrs["temp_nozzle"] = self.temp_nozzle
        if self.temp_bed:
            attrs["temp_bed"] = self.temp_bed
        return attrs


class FilamentLookupProvider(Protocol):
    name: str

    async def lookup(self, session: AsyncSession, ean: str) -> dict[str, Any] | None: ...


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(str(val).replace(",", "."))
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def _format_temp_range(
    direct: Any = None,
    min_val: Any = None,
    max_val: Any = None,
) -> str | None:
    if direct is not None and str(direct).strip():
        if isinstance(direct, (list, tuple)) and len(direct) >= 2:
            lo, hi = _to_float(direct[0]), _to_float(direct[1])
            if lo is not None and hi is not None:
                return f"{int(round(lo))}-{int(round(hi))}"
        if isinstance(direct, dict):
            lo = _to_float(direct.get("min") or direct.get("min_temp"))
            hi = _to_float(direct.get("max") or direct.get("max_temp"))
            if lo is not None and hi is not None:
                return f"{int(round(lo))}-{int(round(hi))}"
        clean = str(direct).strip()
        if clean:
            return clean[:32]
    lo = _to_float(min_val)
    hi = _to_float(max_val)
    if lo is not None and hi is not None:
        lo_i, hi_i = int(round(lo)), int(round(hi))
        return str(lo_i) if lo_i == hi_i else f"{lo_i}-{hi_i}"
    if lo is not None:
        return str(int(round(lo)))
    if hi is not None:
        return str(int(round(hi)))
    return None


def _clean_str(val: Any, max_len: int = 120) -> str | None:
    if isinstance(val, dict):
        val = val.get("name") or val.get("title") or val.get("id")
    if val is None:
        return None
    s = str(val).strip()
    return s[:max_len] if s else None


def _extract_eans(obj: dict[str, Any]) -> list[str]:
    candidates: list[Any] = []
    for key in ("ean", "gtin", "gtin13", "gtin_13", "ean13", "barcode", "upc"):
        if key in obj and obj[key] is not None:
            candidates.append(obj[key])
    for list_key in ("eans", "gtins", "barcodes"):
        val = obj.get(list_key)
        if isinstance(val, (list, tuple)):
            candidates.extend(val)
    out: list[str] = []
    for cand in candidates:
        digits = re.sub(r"\D", "", str(cand or ""))
        if len(digits) in (8, 12, 13) and digits not in out:
            out.append(digits)
    return out


def normalize_openfilament_record(
    raw: dict[str, Any],
    *,
    ean: str | None = None,
    brand_hint: str | None = None,
    material_hint: str | None = None,
    color_name_hint: str | None = None,
    color_hex_hint: str | None = None,
    temp_nozzle_hint: str | None = None,
    temp_bed_hint: str | None = None,
) -> NormalizedFilamentEntry | None:
    """Normalize a single Open Filament Database record to Beaker's FilamentAttributes fields."""
    code = re.sub(r"\D", "", ean or "")
    if not code:
        eans = _extract_eans(raw)
        code = eans[0] if eans else ""
    if not code:
        return None

    brand = _clean_str(
        raw.get("brand") or raw.get("manufacturer") or raw.get("vendor") or brand_hint,
        120,
    )
    raw_mat = (
        raw.get("material")
        or raw.get("type")
        or raw.get("polymer")
        or raw.get("material_type")
        or material_hint
    )
    material = normalize_material(_clean_str(raw_mat, 64))
    color_name = _clean_str(
        raw.get("color_name") or raw.get("color") or raw.get("variant_name") or color_name_hint,
        120,
    )
    color_hex = normalize_hex(
        _clean_str(raw.get("color_hex") or raw.get("hex") or raw.get("color_code") or color_hex_hint, 16)
    )
    diameter = _to_float(raw.get("diameter_mm") or raw.get("diameter")) or DEFAULT_DIAMETER_MM
    tare_weight = _to_float(
        raw.get("tare_weight_g")
        or raw.get("spool_weight_g")
        or raw.get("spool_weight")
        or raw.get("empty_weight_g")
    )
    net_weight = _to_float(
        raw.get("net_weight_g")
        or raw.get("filament_weight_g")
        or raw.get("weight_g")
        or raw.get("weight")
    )
    temp_nozzle = (
        _format_temp_range(
            raw.get("temp_nozzle") or raw.get("nozzle_temp"),
            raw.get("nozzle_temp_min") or raw.get("min_temp") or raw.get("min_print_temp"),
            raw.get("nozzle_temp_max") or raw.get("max_temp") or raw.get("max_print_temp"),
        )
        or temp_nozzle_hint
    )
    temp_bed = (
        _format_temp_range(
            raw.get("temp_bed") or raw.get("bed_temp"),
            raw.get("bed_temp_min") or raw.get("min_bed_temp"),
            raw.get("bed_temp_max") or raw.get("max_bed_temp"),
        )
        or temp_bed_hint
    )

    return NormalizedFilamentEntry(
        ean=code,
        brand=brand,
        material=material,
        color_name=color_name,
        color_hex=color_hex,
        diameter_mm=diameter,
        tare_weight_g=tare_weight,
        net_weight_g=net_weight,
        temp_nozzle=temp_nozzle,
        temp_bed=temp_bed,
        raw_json=raw,
    )


def _iter_dict_or_list(node: Any) -> list[dict[str, Any]]:
    if isinstance(node, list):
        return [x for x in node if isinstance(x, dict)]
    if isinstance(node, dict):
        return [x for x in node.values() if isinstance(x, dict)]
    return []


def parse_openfilamentdb_bundle(payload: Any) -> tuple[str, str, list[NormalizedFilamentEntry]]:
    """Parse an Open Filament Database JSON bundle (hierarchical or flat) into normalized entries."""
    if not isinstance(payload, dict):
        return "", "", []

    version = str(
        payload.get("version")
        or payload.get("dataset_version")
        or payload.get("build")
        or payload.get("tag")
        or ""
    ).strip()
    generated_at = str(
        payload.get("generated_at")
        or payload.get("updated_at")
        or payload.get("timestamp")
        or ""
    ).strip()
    if not version and generated_at:
        date_part = generated_at[:10].replace("-", ".")
        if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", date_part):
            version = f"v{date_part}"

    by_ean: dict[str, NormalizedFilamentEntry] = {}

    def _add(entry: NormalizedFilamentEntry | None) -> None:
        if entry is not None and entry.ean:
            by_ean[entry.ean] = entry

    # 1. Flat dict keyed by EAN (e.g. {"entries": {"400...": {...}}} or {"eans": {...}})
    for map_key in ("entries", "eans"):
        mapping = payload.get(map_key)
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if isinstance(v, dict):
                    _add(normalize_openfilament_record(v, ean=str(k)))

    # 2. Flat list (e.g. {"filaments": [...], "items": [...], "data": [...]})
    for list_key in ("filaments", "items", "data", "spools"):
        for item in _iter_dict_or_list(payload.get(list_key)):
            for code in _extract_eans(item):
                _add(normalize_openfilament_record(item, ean=code))

    # 3. Hierarchical OpenFilamentDatabase tree: brands -> materials -> filaments -> variants -> sizes
    for brand_obj in _iter_dict_or_list(payload.get("brands")):
        b_name = _clean_str(brand_obj.get("name") or brand_obj.get("brand") or brand_obj.get("id"), 120)
        for mat_obj in _iter_dict_or_list(brand_obj.get("materials")):
            m_name = _clean_str(
                mat_obj.get("material") or mat_obj.get("type") or mat_obj.get("name") or mat_obj.get("id"),
                64,
            )
            for fil_obj in _iter_dict_or_list(mat_obj.get("filaments")):
                fil_nozzle = _format_temp_range(
                    fil_obj.get("temp_nozzle") or fil_obj.get("nozzle_temp"),
                    fil_obj.get("nozzle_temp_min") or fil_obj.get("min_temp"),
                    fil_obj.get("nozzle_temp_max") or fil_obj.get("max_temp"),
                )
                fil_bed = _format_temp_range(
                    fil_obj.get("temp_bed") or fil_obj.get("bed_temp"),
                    fil_obj.get("bed_temp_min") or fil_obj.get("min_bed_temp"),
                    fil_obj.get("bed_temp_max") or fil_obj.get("max_bed_temp"),
                )
                for code in _extract_eans(fil_obj):
                    _add(
                        normalize_openfilament_record(
                            fil_obj,
                            ean=code,
                            brand_hint=b_name,
                            material_hint=m_name,
                            temp_nozzle_hint=fil_nozzle,
                            temp_bed_hint=fil_bed,
                        )
                    )
                variants = _iter_dict_or_list(fil_obj.get("variants") or fil_obj.get("colors"))
                for var_obj in variants:
                    v_color = _clean_str(var_obj.get("color_name") or var_obj.get("name") or var_obj.get("color"), 120)
                    v_hex = _clean_str(var_obj.get("color_hex") or var_obj.get("hex"), 16)
                    for code in _extract_eans(var_obj):
                        _add(
                            normalize_openfilament_record(
                                var_obj,
                                ean=code,
                                brand_hint=b_name,
                                material_hint=m_name,
                                color_name_hint=v_color,
                                color_hex_hint=v_hex,
                                temp_nozzle_hint=fil_nozzle,
                                temp_bed_hint=fil_bed,
                            )
                        )
                    for size_obj in _iter_dict_or_list(var_obj.get("sizes") or var_obj.get("spools")):
                        for code in _extract_eans(size_obj):
                            _add(
                                normalize_openfilament_record(
                                    size_obj,
                                    ean=code,
                                    brand_hint=b_name,
                                    material_hint=m_name,
                                    color_name_hint=v_color,
                                    color_hex_hint=v_hex,
                                    temp_nozzle_hint=fil_nozzle,
                                    temp_bed_hint=fil_bed,
                                )
                            )

    return version, generated_at, list(by_ean.values())


class LocalCacheProvider:
    """Offline-first SQLite cache provider for Open Filament Database entries."""

    name = "local_cache"

    async def lookup(self, session: AsyncSession, ean: str) -> dict[str, Any] | None:
        code = re.sub(r"\D", "", ean or "")
        if not code:
            return None
        row = (
            await session.execute(
                select(FilamentCatalogCache).where(FilamentCatalogCache.ean == code)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        attrs: dict[str, Any] = {
            "ean": row.ean,
            "diameter_mm": row.diameter_mm or DEFAULT_DIAMETER_MM,
        }
        if row.brand:
            attrs["brand"] = row.brand
        if row.material:
            attrs["material"] = row.material
        if row.color_name:
            attrs["color_name"] = row.color_name
        if row.color_hex:
            attrs["color_hex"] = row.color_hex
        if row.tare_weight_g is not None:
            attrs["tare_weight_g"] = row.tare_weight_g
        if row.net_weight_g is not None:
            attrs["net_weight_g"] = row.net_weight_g
        if row.temp_nozzle:
            attrs["temp_nozzle"] = row.temp_nozzle
        if row.temp_bed:
            attrs["temp_bed"] = row.temp_bed
        return {
            "ean": row.ean,
            "valid": is_valid_ean(row.ean),
            "source": self.name,
            "dataset_version": row.dataset_version or "",
            "attributes": attrs,
        }

    async def upsert_entries(
        self,
        session: AsyncSession,
        entries: list[NormalizedFilamentEntry],
        *,
        dataset_version: str = "",
        dataset_generated_at: str = "",
    ) -> int:
        if not entries:
            return 0
        eans = [e.ean for e in entries]
        existing_rows = (
            await session.execute(
                select(FilamentCatalogCache).where(FilamentCatalogCache.ean.in_(eans))
            )
        ).scalars().all()
        existing_by_ean = {r.ean: r for r in existing_rows}
        now = utcnow()
        for entry in entries:
            row = existing_by_ean.get(entry.ean)
            if row is None:
                row = FilamentCatalogCache(
                    ean=entry.ean,
                    source="openfilamentdb",
                    brand=entry.brand,
                    material=entry.material,
                    color_name=entry.color_name,
                    color_hex=entry.color_hex,
                    diameter_mm=entry.diameter_mm,
                    tare_weight_g=entry.tare_weight_g,
                    net_weight_g=entry.net_weight_g,
                    temp_nozzle=entry.temp_nozzle,
                    temp_bed=entry.temp_bed,
                    dataset_version=dataset_version or None,
                    dataset_generated_at=dataset_generated_at or None,
                    raw_json=entry.raw_json,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.source = "openfilamentdb"
                row.brand = entry.brand
                row.material = entry.material
                row.color_name = entry.color_name
                row.color_hex = entry.color_hex
                row.diameter_mm = entry.diameter_mm
                row.tare_weight_g = entry.tare_weight_g
                row.net_weight_g = entry.net_weight_g
                row.temp_nozzle = entry.temp_nozzle
                row.temp_bed = entry.temp_bed
                row.dataset_version = dataset_version or row.dataset_version
                row.dataset_generated_at = dataset_generated_at or row.dataset_generated_at
                row.raw_json = entry.raw_json
                row.updated_at = now
        await session.flush()
        return len(entries)

    async def search(self, session: AsyncSession, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        q = (query or "").strip()
        stmt = select(FilamentCatalogCache).order_by(FilamentCatalogCache.brand, FilamentCatalogCache.material)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(
                FilamentCatalogCache.ean.ilike(like)
                | FilamentCatalogCache.brand.ilike(like)
                | FilamentCatalogCache.material.ilike(like)
                | FilamentCatalogCache.color_name.ilike(like)
            )
        rows = (await session.execute(stmt.limit(max(1, min(limit, 100))))).scalars().all()
        return [
            {
                "ean": r.ean,
                "brand": r.brand,
                "material": r.material,
                "color_name": r.color_name,
                "color_hex": r.color_hex,
                "diameter_mm": r.diameter_mm,
                "tare_weight_g": r.tare_weight_g,
                "temp_nozzle": r.temp_nozzle,
                "temp_bed": r.temp_bed,
                "dataset_version": r.dataset_version,
            }
            for r in rows
        ]


class OpenFilamentDbProvider:
    """Async HTTP provider for Open Filament Database static JSON bundles."""

    name = "openfilamentdb"
    DEFAULT_BASE_URL = "https://api.openfilamentdatabase.org/api/v1"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
        cache: LocalCacheProvider | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or self.DEFAULT_BASE_URL).strip().rstrip("/")
        self.timeout_s = max(1.0, min(float(timeout_s), 15.0))
        self.cache = cache or LocalCacheProvider()
        self._client = client

    def index_url(self) -> str:
        if self.base_url.endswith(".json"):
            return self.base_url
        return f"{self.base_url}/index.json"

    async def _fetch_bundle(self) -> Any:
        url = self.index_url()
        if self._client is not None:
            resp = await self._client.get(url, timeout=self.timeout_s)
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
    ) -> OpenFilamentSyncResult:
        try:
            payload = await self._fetch_bundle()
            version, generated_at, entries = parse_openfilamentdb_bundle(payload)
            count = await self.cache.upsert_entries(
                session,
                entries,
                dataset_version=version,
                dataset_generated_at=generated_at,
            )
            synced_at = utcnow().isoformat()
            await session.commit()
            return OpenFilamentSyncResult(
                ok=True,
                version=version or synced_at[:10],
                generated_at=generated_at,
                count=count,
            )
        except Exception as exc:
            logger.warning("OpenFilamentDB sync failed: %s", exc)
            return OpenFilamentSyncResult(ok=False, error=str(exc))

    async def lookup(self, session: AsyncSession, ean: str) -> dict[str, Any] | None:
        code = re.sub(r"\D", "", ean or "")
        if not code:
            return None
        sync_res = await self.sync_all(session)
        if not sync_res.ok:
            return None
        cached = await self.cache.lookup(session, code)
        if cached is None:
            return None
        cached["source"] = self.name
        return cached


class FilamentLookupChain:
    """Resilient provider chain: local OFD SQLite (`filaments.db`) -> LocalCacheProvider -> bundled local_db -> OpenFilamentDbProvider -> heuristic."""

    def __init__(
        self,
        *,
        ofd_service: FilamentLookupService | None = None,
        cache_provider: LocalCacheProvider | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.ofd_service = ofd_service or FilamentLookupService(
            timeout_s=timeout_s,
            http_client=http_client,
        )
        self.cache_provider = cache_provider or LocalCacheProvider()
        self.timeout_s = timeout_s
        self.http_client = http_client

    async def lookup_ean(
        self,
        session: AsyncSession,
        ean: str,
        *,
        hint_text: str = "",
    ) -> dict[str, Any]:
        code = re.sub(r"\D", "", ean or "")
        if not is_valid_ean(code):
            return {"ean": code, "valid": False, "source": "none", "attributes": {}}

        cfg = await SettingsService.get_effective_filament_config(session)

        # 1. Primary source: local Open Filament Database SQLite (`data/ofd/filaments.db`)
        #    with optional Tier-2 SpoolmanDB-Community field-level merge (controlled by toggles).
        if cfg.openfilamentdb_enabled or cfg.spoolman_community_enabled:
            ofd_hit = self.ofd_service.lookup_gtin(
                code,
                ofd_enabled=cfg.openfilamentdb_enabled,
                spoolman_community_enabled=cfg.spoolman_community_enabled,
            )
            if ofd_hit is not None:
                return ofd_hit

        # 2. Legacy local SQLite cache (offline, zero HTTP calls)
        cached = await self.cache_provider.lookup(session, code)
        if cached is not None:
            return cached

        # 3. Bundled offline filament_db.json
        bundled = lookup_bundled_ean(code, hint_text="")
        if bundled.get("source") == "local_db":
            return bundled

        # 4. Optional Open Filament Database HTTP lookup (only when explicitly enabled)
        if cfg.openfilamentdb_enabled:
            provider = OpenFilamentDbProvider(
                timeout_s=self.timeout_s,
                cache=self.cache_provider,
                client=self.http_client,
            )
            remote = await provider.lookup(session, code)
            if remote is not None:
                return remote

        # 5. Graceful fallback to local heuristic / manual entry
        return lookup_bundled_ean(code, hint_text=hint_text)
