"""Primary offline EAN/GTIN lookup and sync for Open Filament Database SQLite (`filaments.db`)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from plugins.filament.schema import (
    DEFAULT_DIAMETER_MM,
    normalize_hex,
    normalize_material,
)
from plugins.filament.spoolman_community import SpoolmanCommunitySyncService

logger = logging.getLogger(__name__)

DEFAULT_OFD_SQLITE_URL = "https://api.openfilamentdatabase.org/sqlite/filaments.db"
DEFAULT_SYNC_TIMEOUT_SECONDS = 60.0
_SQLITE_MAGIC = b"SQLite format 3\x00"
_MERGE_LOOKUP_FIELDS = (
    "tare_weight_g",
    "weight_g",
    "diameter_mm",
    "color_hex",
    "color_name",
    "temp_nozzle",
    "temp_bed",
    "ean",
)
_MERGE_CATALOG_FIELDS = (
    ("spool_weight", "spool_weight"),
    ("weight", "weight"),
    ("diameter", "diameter"),
    ("color_hex", "color_hex"),
    ("name", "name"),
    ("extruder_temp", "extruder_temp"),
    ("bed_temp", "bed_temp"),
    ("ean", "ean"),
)


def _is_empty_value(val: Any) -> bool:
    return val is None or (isinstance(val, str) and not val.strip())

_OFD_LOOKUP_SQL = """
SELECT
    b.name AS brand_name,
    f.name AS filament_name,
    COALESCE(m.material, f.material) AS raw_material,
    v.name AS color_name,
    v.color_hex AS color_hex,
    s.filament_weight AS weight_g,
    s.empty_spool_weight AS tare_weight_g,
    s.diameter AS diameter_mm,
    f.min_print_temperature AS min_print_temp,
    f.max_print_temperature AS max_print_temp,
    f.min_bed_temperature AS min_bed_temp,
    f.max_bed_temperature AS max_bed_temp,
    f.dry_temperature AS dry_temperature,
    f.dry_time AS dry_time,
    f.density AS density,
    f.data_sheet_url AS datasheet_url,
    (COALESCE(s.discontinued, 0) OR COALESCE(v.discontinued, 0) OR COALESCE(f.discontinued, 0)) AS discontinued
FROM size s
JOIN variant v ON v.id = s.variant_id
JOIN filament f ON f.id = v.filament_id
LEFT JOIN brand b ON b.id = f.brand_id
LEFT JOIN material m ON m.id = f.material_id
WHERE s.gtin IS NOT NULL
  AND TRIM(s.gtin) != ''
  AND LTRIM(TRIM(s.gtin), '0') = ?
LIMIT 1
"""


@dataclass(slots=True)
class OfdSqliteSyncResult:
    ok: bool
    path: str = ""
    size_bytes: int = 0
    size_count: int = 0
    synced_at: str = ""
    error: str = ""


@dataclass(slots=True)
class OfdSqliteStatus:
    exists: bool
    path: str
    size_bytes: int = 0
    size_count: int = 0
    updated_at: str = ""


def default_ofd_db_path() -> Path:
    """Return the default local OFD SQLite path (`<DATA_DIR>/ofd/filaments.db`)."""
    return get_settings().data_dir / "ofd" / "filaments.db"


def _clean_str(val: Any, max_len: int = 120) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s[:max_len] if s else None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(str(val).replace(",", "."))
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def _to_num(val: Any) -> int | float | None:
    num = _to_float(val)
    if num is None:
        return None
    return int(num) if num.is_integer() else num


def _format_temp_range(min_val: Any, max_val: Any) -> str | None:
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


def _validate_sqlite_file(path: Path) -> int:
    """Verify SQLite header and required `size` table; return row count in `size`."""
    with path.open("rb") as fh:
        header = fh.read(16)
    if header != _SQLITE_MAGIC:
        raise ValueError("Downloaded file is not a valid SQLite 3 database")
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("SELECT COUNT(*) FROM size").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


class FilamentLookupService:
    """Primary offline EAN/GTIN lookup against local `data/ofd/filaments.db`."""

    name = "openfilamentdb"

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        db_url: str = DEFAULT_OFD_SQLITE_URL,
        timeout_s: float = DEFAULT_SYNC_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        community_service: SpoolmanCommunitySyncService | None = None,
        ofd_enabled: bool = True,
        community_enabled: bool = False,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self.db_url = (db_url or DEFAULT_OFD_SQLITE_URL).strip()
        self.timeout_s = max(2.0, min(float(timeout_s), 300.0))
        self._http_client = http_client
        self.community_service = community_service or SpoolmanCommunitySyncService(
            timeout_s=self.timeout_s,
            http_client=http_client,
        )
        self.ofd_enabled = bool(ofd_enabled)
        self.community_enabled = bool(community_enabled)

    @property
    def db_path(self) -> Path:
        return self._db_path if self._db_path is not None else default_ofd_db_path()

    def get_status(self) -> OfdSqliteStatus:
        path = self.db_path
        if not path.is_file():
            return OfdSqliteStatus(exists=False, path=str(path))
        stat = path.stat()
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        size_count = 0
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT COUNT(*) FROM size").fetchone()
                size_count = int(row[0]) if row else 0
            finally:
                conn.close()
        except sqlite3.Error:
            size_count = 0
        return OfdSqliteStatus(
            exists=True,
            path=str(path),
            size_bytes=stat.st_size,
            size_count=size_count,
            updated_at=updated_at,
        )

    def needs_refresh(self, max_age_hours: int | None = None) -> bool:
        path = self.db_path
        if not path.is_file():
            return True
        if max_age_hours is None or max_age_hours <= 0:
            return False
        age_seconds = time.time() - path.stat().st_mtime
        return age_seconds > (max_age_hours * 3600)

    async def sync_database(self, *, url: str | None = None) -> OfdSqliteSyncResult:
        """Download `filaments.db` atomically via a `.tmp` file and `replace()`."""
        target = self.db_path
        download_url = (url or self.db_url or DEFAULT_OFD_SQLITE_URL).strip()
        tmp_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".filaments.", suffix=".db.tmp", dir=str(target.parent)
            )
            tmp_path = Path(tmp_name)
            try:
                if self._http_client is not None:
                    resp = await self._http_client.get(download_url, timeout=self.timeout_s)
                    resp.raise_for_status()
                    with open(fd, "wb") as out:
                        out.write(resp.content)
                else:
                    async with httpx.AsyncClient(
                        timeout=self.timeout_s, follow_redirects=True
                    ) as client:
                        async with client.stream("GET", download_url) as resp:
                            resp.raise_for_status()
                            with open(fd, "wb") as out:
                                async for chunk in resp.aiter_bytes(chunk_size=65536):
                                    if chunk:
                                        out.write(chunk)
            except BaseException:
                try:
                    import os

                    os.close(fd)
                except OSError:
                    pass
                raise

            size_count = _validate_sqlite_file(tmp_path)
            tmp_path.replace(target)
            tmp_path = None
            stat = target.stat()
            synced_at = datetime.now(timezone.utc).isoformat()
            return OfdSqliteSyncResult(
                ok=True,
                path=str(target),
                size_bytes=stat.st_size,
                size_count=size_count,
                synced_at=synced_at,
            )
        except Exception as exc:
            logger.warning("OFD SQLite sync failed (%s): %s", download_url, exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return OfdSqliteSyncResult(ok=False, path=str(target), error=str(exc))

    async def ensure_database(
        self,
        *,
        max_age_hours: int | None = None,
        url: str | None = None,
    ) -> OfdSqliteSyncResult | None:
        """Download `filaments.db` if missing or older than `max_age_hours`."""
        if not self.needs_refresh(max_age_hours=max_age_hours):
            return None
        return await self.sync_database(url=url)

    def _lookup_tier1_gtin(self, stripped: str, code: str) -> dict[str, Any] | None:
        path = self.db_path
        if not path.is_file():
            return None

        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            try:
                conn = sqlite3.connect(str(path))
            except sqlite3.Error as exc:
                logger.warning("Failed to open OFD SQLite %s: %s", path, exc)
                return None

        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(_OFD_LOOKUP_SQL, (stripped,)).fetchone()
        except sqlite3.Error as exc:
            logger.warning("OFD SQLite query failed on %s: %s", path, exc)
            return None
        finally:
            conn.close()

        if row is None:
            return None

        raw_mat = _clean_str(row["raw_material"], max_len=60)
        material = normalize_material(raw_mat) or raw_mat
        weight_g = _to_float(row["weight_g"])
        tare_weight_g = _to_float(row["tare_weight_g"])
        diameter_mm = _to_float(row["diameter_mm"])
        temp_nozzle = _format_temp_range(row["min_print_temp"], row["max_print_temp"])
        temp_bed = _format_temp_range(row["min_bed_temp"], row["max_bed_temp"])
        dry_temperature = _to_num(row["dry_temperature"])
        dry_time = _to_num(row["dry_time"])
        density = _to_float(row["density"])
        datasheet_url = _clean_str(row["datasheet_url"], max_len=500)
        color_hex = normalize_hex(row["color_hex"])
        brand = _clean_str(row["brand_name"])
        filament_name = _clean_str(row["filament_name"])
        color_name = _clean_str(row["color_name"])
        discontinued = bool(row["discontinued"])

        attrs: dict[str, Any] = {
            "ean": code,
            "discontinued": discontinued,
        }
        if diameter_mm is not None:
            attrs["diameter_mm"] = diameter_mm
        if brand:
            attrs["brand"] = brand
        if filament_name:
            attrs["filament_name"] = filament_name
        if material:
            attrs["material"] = material
        if color_name:
            attrs["color_name"] = color_name
        if color_hex:
            attrs["color_hex"] = color_hex
        if weight_g is not None:
            attrs["weight_g"] = weight_g
            attrs["net_weight_g"] = weight_g
        if tare_weight_g is not None:
            attrs["tare_weight_g"] = tare_weight_g
        if temp_nozzle:
            attrs["temp_nozzle"] = temp_nozzle
        if temp_bed:
            attrs["temp_bed"] = temp_bed
        if dry_temperature is not None:
            attrs["dry_temperature"] = dry_temperature
            attrs["drying_temp"] = int(round(dry_temperature))
        if dry_time is not None:
            attrs["dry_time"] = dry_time
            attrs["drying_time"] = int(round(dry_time))
        if density is not None:
            attrs["density"] = density
        if datasheet_url:
            attrs["datasheet_url"] = datasheet_url

        return {
            "ean": code,
            "valid": True,
            "source": self.name,
            "sources": ["ofd"],
            "attributes": attrs,
        }

    def lookup_gtin(
        self,
        ean: str,
        *,
        ofd_enabled: bool | None = None,
        spoolman_community_enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        """Look up an EAN-13 / UPC-A / GTIN-14 in Tier-1 `filaments.db` with optional Tier-2 merge."""
        code = re.sub(r"\D", "", ean or "")
        stripped = code.lstrip("0")
        if not stripped:
            return None

        use_ofd = self.ofd_enabled if ofd_enabled is None else bool(ofd_enabled)
        use_community = (
            self.community_enabled
            if spoolman_community_enabled is None
            else bool(spoolman_community_enabled)
        )

        tier1 = self._lookup_tier1_gtin(stripped, code) if use_ofd else None

        if not use_community:
            if tier1 is not None:
                tier1["attributes"].setdefault("diameter_mm", DEFAULT_DIAMETER_MM)
                logger.info(
                    "Filament EAN lookup ean=%s source=%s sources=%s merged_fields=[]",
                    code,
                    tier1["source"],
                    tier1["sources"],
                )
            return tier1

        tier2 = self.community_service.lookup_ean(code)
        if tier1 is None:
            if tier2 is not None:
                logger.info(
                    "Filament EAN lookup ean=%s source=%s sources=%s merged_fields=%s",
                    code,
                    tier2["source"],
                    tier2["sources"],
                    sorted((tier2.get("attributes") or {}).keys()),
                )
            return tier2

        merged_fields: list[str] = []
        if tier2 is not None:
            t1_attrs = tier1["attributes"]
            t2_attrs = tier2.get("attributes") or {}
            for field in _MERGE_LOOKUP_FIELDS:
                if _is_empty_value(t1_attrs.get(field)) and not _is_empty_value(t2_attrs.get(field)):
                    t1_attrs[field] = t2_attrs[field]
                    merged_fields.append(field)
                    if field == "weight_g":
                        t1_attrs["net_weight_g"] = t2_attrs[field]
            if merged_fields:
                tier1["sources"] = ["ofd", "spoolman_community"]

        tier1["attributes"].setdefault("diameter_mm", DEFAULT_DIAMETER_MM)
        logger.info(
            "Filament EAN lookup ean=%s source=%s sources=%s merged_fields=%s",
            code,
            tier1["source"],
            tier1["sources"],
            merged_fields,
        )
        return tier1

    def list_manufacturers(
        self,
        *,
        q: str = "",
        limit: int = 100,
        ofd_enabled: bool | None = None,
        spoolman_community_enabled: bool | None = None,
    ) -> list[dict[str, Any]]:
        """List distinct manufacturers (brands) from Tier-1 `filaments.db` and optional Tier-2."""
        max_rows = max(1, min(int(limit), 500))
        merged: dict[str, dict[str, Any]] = {}

        use_ofd = self.ofd_enabled if ofd_enabled is None else bool(ofd_enabled)
        path = self.db_path
        if use_ofd and path.is_file():
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            except sqlite3.Error:
                try:
                    conn = sqlite3.connect(str(path))
                except sqlite3.Error as exc:
                    logger.warning("Failed to open OFD SQLite %s: %s", path, exc)
                    conn = None

            if conn is not None:
                conn.row_factory = sqlite3.Row
                try:
                    q_clean = (q or "").strip().lower()
                    if q_clean:
                        rows = conn.execute(
                            """
                            SELECT b.name AS name, COUNT(DISTINCT v.id) AS count
                            FROM brand b
                            JOIN filament f ON f.brand_id = b.id
                            JOIN variant v ON v.filament_id = f.id
                            WHERE LOWER(b.name) LIKE ?
                            GROUP BY b.id, b.name
                            ORDER BY b.name COLLATE NOCASE ASC
                            LIMIT ?
                            """,
                            (f"%{q_clean}%", max_rows),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT b.name AS name, COUNT(DISTINCT v.id) AS count
                            FROM brand b
                            JOIN filament f ON f.brand_id = b.id
                            JOIN variant v ON v.filament_id = f.id
                            GROUP BY b.id, b.name
                            ORDER BY b.name COLLATE NOCASE ASC
                            LIMIT ?
                            """,
                            (max_rows,),
                        ).fetchall()
                    for r in rows:
                        if r["name"]:
                            key = str(r["name"]).strip().lower()
                            merged[key] = {"name": str(r["name"]), "count": int(r["count"])}
                except sqlite3.Error as exc:
                    logger.warning("OFD SQLite manufacturers query failed on %s: %s", path, exc)
                finally:
                    conn.close()

        use_community = (
            self.community_enabled
            if spoolman_community_enabled is None
            else bool(spoolman_community_enabled)
        )
        if use_community:
            for item in self.community_service.list_manufacturers(q=q, limit=max_rows):
                key = str(item["name"]).strip().lower()
                if key in merged:
                    merged[key]["count"] += int(item.get("count") or 0)
                else:
                    merged[key] = {"name": str(item["name"]), "count": int(item.get("count") or 0)}

        return sorted(merged.values(), key=lambda x: x["name"].lower())[:max_rows]

    def _search_tier1(
        self,
        *,
        manufacturer: str = "",
        material: str = "",
        q: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        path = self.db_path
        if not path.is_file():
            return []
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            try:
                conn = sqlite3.connect(str(path))
            except sqlite3.Error as exc:
                logger.warning("Failed to open OFD SQLite %s: %s", path, exc)
                return []

        conn.row_factory = sqlite3.Row
        try:
            clauses: list[str] = []
            params: list[Any] = []
            mfr_clean = (manufacturer or "").strip().lower()
            mat_clean = (material or "").strip().lower()
            q_clean = (q or "").strip().lower()
            if mfr_clean:
                clauses.append("LOWER(b.name) = ?")
                params.append(mfr_clean)
            if mat_clean:
                clauses.append("LOWER(COALESCE(m.material, f.material, '')) = ?")
                params.append(mat_clean)
            if q_clean:
                for token in q_clean.split():
                    like = f"%{token}%"
                    clauses.append(
                        "(LOWER(COALESCE(b.name, '')) LIKE ? "
                        "OR LOWER(COALESCE(f.name, '')) LIKE ? "
                        "OR LOWER(COALESCE(v.name, '')) LIKE ? "
                        "OR LOWER(COALESCE(m.material, f.material, '')) LIKE ?)"
                    )
                    params.extend([like, like, like, like])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            max_rows = max(1, min(int(limit), 200))
            sql = f"""
                SELECT
                    v.id AS variant_id,
                    b.name AS brand_name,
                    f.name AS filament_name,
                    COALESCE(m.material, f.material) AS raw_material,
                    v.name AS color_name,
                    v.color_hex AS color_hex,
                    MIN(s.filament_weight) AS weight_g,
                    MIN(s.empty_spool_weight) AS tare_weight_g,
                    MIN(s.diameter) AS diameter_mm,
                    f.min_print_temperature AS min_print_temp,
                    f.max_print_temperature AS max_print_temp,
                    f.min_bed_temperature AS min_bed_temp,
                    f.max_bed_temperature AS max_bed_temp,
                    f.density AS density
                FROM variant v
                JOIN filament f ON f.id = v.filament_id
                LEFT JOIN brand b ON b.id = f.brand_id
                LEFT JOIN material m ON m.id = f.material_id
                LEFT JOIN size s ON s.variant_id = v.id
                {where_sql}
                GROUP BY v.id
                ORDER BY b.name COLLATE NOCASE ASC, f.name COLLATE NOCASE ASC, v.name COLLATE NOCASE ASC
                LIMIT ?
            """
            params.append(max_rows)
            rows = conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                raw_mat = _clean_str(r["raw_material"], max_len=60)
                mat_norm = normalize_material(raw_mat) or raw_mat or ""
                hex_clean = normalize_hex(r["color_hex"])
                results.append(
                    {
                        "id": str(r["variant_id"]),
                        "manufacturer": _clean_str(r["brand_name"]) or "",
                        "filament_name": _clean_str(r["filament_name"]) or "",
                        "name": _clean_str(r["color_name"]) or _clean_str(r["filament_name"]) or "",
                        "material": mat_norm,
                        "color_hex": hex_clean.lstrip("#") if hex_clean else None,
                        "diameter": _to_float(r["diameter_mm"]),
                        "weight": _to_float(r["weight_g"]),
                        "spool_weight": _to_float(r["tare_weight_g"]),
                        "extruder_temp": _format_temp_range(r["min_print_temp"], r["max_print_temp"]),
                        "bed_temp": _format_temp_range(r["min_bed_temp"], r["max_bed_temp"]),
                        "density": _to_float(r["density"]),
                        "source": "ofd",
                        "sources": ["ofd"],
                    }
                )
            return results
        except sqlite3.Error as exc:
            logger.warning("OFD SQLite search query failed on %s: %s", path, exc)
            return []
        finally:
            conn.close()

    def search(
        self,
        *,
        manufacturer: str = "",
        material: str = "",
        q: str = "",
        limit: int = 50,
        ofd_enabled: bool | None = None,
        spoolman_community_enabled: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Search filament variants in Tier-1 `filaments.db` with optional Tier-2 merge."""
        max_rows = max(1, min(int(limit), 200))
        use_ofd = self.ofd_enabled if ofd_enabled is None else bool(ofd_enabled)
        tier1_items = (
            self._search_tier1(
                manufacturer=manufacturer,
                material=material,
                q=q,
                limit=max_rows,
            )
            if use_ofd
            else []
        )
        use_community = (
            self.community_enabled
            if spoolman_community_enabled is None
            else bool(spoolman_community_enabled)
        )
        if not use_community:
            for item in tier1_items:
                if item.get("diameter") is None:
                    item["diameter"] = DEFAULT_DIAMETER_MM
            return tier1_items

        tier2_items = self.community_service.search(
            manufacturer=manufacturer,
            material=material,
            q=q,
            limit=max_rows,
        )
        by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        matched_t2_ids: set[str] = set()
        for t2 in tier2_items:
            key = (
                str(t2.get("manufacturer") or "").strip().lower(),
                str(t2.get("material") or "").strip().lower(),
                str(t2.get("name") or "").strip().lower(),
            )
            by_key.setdefault(key, t2)

        for t1 in tier1_items:
            key = (
                str(t1.get("manufacturer") or "").strip().lower(),
                str(t1.get("material") or "").strip().lower(),
                str(t1.get("name") or "").strip().lower(),
            )
            t2 = by_key.get(key)
            if t2 is not None:
                matched_t2_ids.add(str(t2.get("id") or ""))
                merged_any = False
                for t1_field, t2_field in _MERGE_CATALOG_FIELDS:
                    if _is_empty_value(t1.get(t1_field)) and not _is_empty_value(t2.get(t2_field)):
                        t1[t1_field] = t2[t2_field]
                        merged_any = True
                if merged_any:
                    t1["sources"] = ["ofd", "spoolman_community"]
            if t1.get("diameter") is None:
                t1["diameter"] = DEFAULT_DIAMETER_MM

        combined = list(tier1_items)
        for t2 in tier2_items:
            if len(combined) >= max_rows:
                break
            if str(t2.get("id") or "") not in matched_t2_ids:
                combined.append(t2)
        return combined[:max_rows]


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Open Filament Database SQLite cache CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sync_p = sub.add_parser("sync", help="Download filaments.db to local cache")
    sync_p.add_argument("--url", default=DEFAULT_OFD_SQLITE_URL)
    lookup_p = sub.add_parser("lookup", help="Look up an EAN/GTIN locally")
    lookup_p.add_argument("ean")
    sub.add_parser("status", help="Show local filaments.db cache status")

    args = parser.parse_args(argv)
    svc = FilamentLookupService()
    if args.command == "sync":
        res = asyncio.run(svc.sync_database(url=args.url))
        if not res.ok:
            print(f"Sync failed: {res.error}")
            return 1
        print(f"Synced {res.size_count} sizes to {res.path} ({res.size_bytes} bytes)")
        return 0
    if args.command == "lookup":
        hit = svc.lookup_gtin(args.ean)
        if hit is None:
            print("Not found")
            return 1
        import json

        print(json.dumps(hit, indent=2))
        return 0
    status = svc.get_status()
    print(f"exists={status.exists} path={status.path} sizes={status.size_count} bytes={status.size_bytes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
