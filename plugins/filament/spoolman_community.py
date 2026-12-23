"""Local repository import, SQLite indexing, and lookup for SpoolmanDB-Community."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
import zipfile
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

logger = logging.getLogger(__name__)

DEFAULT_SPOOLMAN_COMMUNITY_ARCHIVE_URL = (
    "https://github.com/icezaza2543/SpoolmanDB-Community/archive/refs/heads/main.zip"
)
DEFAULT_SYNC_TIMEOUT_SECONDS = 90.0
_SQLITE_MAGIC = b"SQLite format 3\x00"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS filaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT,
    product_code TEXT,
    ean TEXT,
    ean_norm TEXT,
    manufacturer TEXT NOT NULL,
    name TEXT NOT NULL,
    material TEXT,
    color_name TEXT,
    color_hex TEXT,
    diameter_mm REAL,
    weight_g REAL,
    tare_weight_g REAL,
    temp_nozzle TEXT,
    temp_bed TEXT,
    density REAL,
    spool_type TEXT,
    source_file TEXT
);

CREATE INDEX IF NOT EXISTS idx_sc_ean_norm ON filaments (ean_norm);
CREATE INDEX IF NOT EXISTS idx_sc_ean_expr ON filaments (LTRIM(TRIM(ean), '0'));
CREATE INDEX IF NOT EXISTS idx_sc_product_code ON filaments (product_code);
CREATE INDEX IF NOT EXISTS idx_sc_public_id ON filaments (public_id);
CREATE INDEX IF NOT EXISTS idx_sc_manufacturer ON filaments (manufacturer);
CREATE INDEX IF NOT EXISTS idx_sc_material ON filaments (material);
"""


@dataclass(slots=True)
class SpoolmanCommunitySyncResult:
    ok: bool
    path: str = ""
    size_bytes: int = 0
    spool_count: int = 0
    files_parsed: int = 0
    synced_at: str = ""
    error: str = ""


@dataclass(slots=True)
class SpoolmanCommunityStatus:
    exists: bool
    path: str
    size_bytes: int = 0
    spool_count: int = 0
    updated_at: str = ""


def default_spoolman_community_db_path() -> Path:
    """Return the default local SpoolmanDB-Community SQLite path (`<DATA_DIR>/spoolman_community.db`)."""
    return get_settings().data_dir / "spoolman_community.db"


def _clean_str(val: Any, max_len: int = 160) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    return s[:max_len] if s else None


def _to_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(str(val).replace(",", "."))
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def _normalize_ean(raw: Any) -> tuple[str | None, str | None]:
    """Return `(digits_only_ean, stripped_ean_without_leading_zeros)`."""
    if raw is None or isinstance(raw, bool):
        return None, None
    digits = re.sub(r"\D", "", str(raw).strip())
    if not digits:
        return None, None
    stripped = digits.lstrip("0")
    if not stripped:
        return None, None
    return digits, stripped


def _extract_first_ean(*sources: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract the first valid EAN/GTIN from candidate dicts in priority order."""
    for src in sources:
        for key in ("ean", "gtin", "barcode", "ean_13", "upc"):
            digits, stripped = _normalize_ean(src.get(key))
            if stripped:
                return digits, stripped
        for list_key in ("eans", "gtins", "barcodes"):
            val = src.get(list_key)
            if isinstance(val, list):
                for item in val:
                    digits, stripped = _normalize_ean(item)
                    if stripped:
                        return digits, stripped
    return None, None


def _format_temp(val: Any) -> str | None:
    """Normalize temperature from int/float, string, list/tuple, or {min, max} dict."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return str(int(round(float(val))))
    if isinstance(val, str):
        s = val.strip()
        return s[:32] if s else None
    if isinstance(val, dict):
        lo = _to_float(val.get("min") if "min" in val else val.get("min_temp"))
        hi = _to_float(val.get("max") if "max" in val else val.get("max_temp"))
        if lo is not None and hi is not None:
            lo_i, hi_i = int(round(lo)), int(round(hi))
            return str(lo_i) if lo_i == hi_i else f"{lo_i}-{hi_i}"
        if lo is not None:
            return str(int(round(lo)))
        if hi is not None:
            return str(int(round(hi)))
        return None
    if isinstance(val, (list, tuple)) and len(val) >= 1:
        lo = _to_float(val[0])
        hi = _to_float(val[1]) if len(val) > 1 else None
        if lo is not None and hi is not None:
            lo_i, hi_i = int(round(lo)), int(round(hi))
            return str(lo_i) if lo_i == hi_i else f"{lo_i}-{hi_i}"
        if lo is not None:
            return str(int(round(lo)))
    return None


def _first_present(*values: Any) -> Any:
    for v in values:
        if v is not None and v != "":
            return v
    return None


def _pick_hex(*sources: dict[str, Any]) -> str | None:
    for src in sources:
        for key in ("color_hex", "hex"):
            norm = normalize_hex(src.get(key))
            if norm:
                return norm
        for list_key in ("color_hexes", "hexes"):
            vals = src.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    norm = normalize_hex(item)
                    if norm:
                        return norm
    return None


def _format_name(template: str | None, color_name: str | None, fallback: str) -> str:
    base = (template or "").strip()
    if "{color_name}" in base:
        return base.replace("{color_name}", (color_name or "").strip()).strip() or fallback
    if base and color_name and color_name.lower() not in base.lower():
        return f"{base} {color_name}".strip()
    return base or color_name or fallback


def _expand_filament_record(
    item: dict[str, Any],
    *,
    default_manufacturer: str,
    source_file: str,
) -> list[dict[str, Any]]:
    """Expand a SpoolmanDB-Community filament definition into normalized rows."""
    manufacturer = _clean_str(item.get("manufacturer")) or default_manufacturer
    raw_material = _clean_str(item.get("material"), max_len=60)
    material = normalize_material(raw_material) or raw_material
    density = _to_float(item.get("density"))
    base_name = _clean_str(item.get("name"))
    base_temp_nozzle = _format_temp(
        _first_present(item.get("extruder_temp"), item.get("temp_nozzle"))
    )
    base_temp_bed = _format_temp(
        _first_present(item.get("bed_temp"), item.get("temp_bed"))
    )
    base_spool_type = _clean_str(item.get("spool_type"), max_len=40)

    raw_colors = item.get("colors")
    colors: list[dict[str, Any]] = (
        [c for c in raw_colors if isinstance(c, dict)]
        if isinstance(raw_colors, list) and raw_colors
        else [{}]
    )

    raw_diameters = item.get("diameters")
    if isinstance(raw_diameters, list) and raw_diameters:
        diameters = [_to_float(d) for d in raw_diameters if _to_float(d) is not None]
    else:
        single_d = _to_float(_first_present(item.get("diameter"), item.get("diameter_mm")))
        diameters = [single_d] if single_d is not None else [None]
    if not diameters:
        diameters = [None]

    rows: list[dict[str, Any]] = []
    for color in colors:
        color_name = _clean_str(
            _first_present(color.get("name"), color.get("color_name"), item.get("color_name"))
        )
        color_hex = _pick_hex(color, item)
        full_name = _format_name(base_name, color_name, material or "Filament")

        raw_weights = _first_present(color.get("weights"), item.get("weights"))
        if isinstance(raw_weights, list) and raw_weights:
            weight_entries: list[dict[str, Any]] = []
            for w in raw_weights:
                if isinstance(w, dict):
                    weight_entries.append(w)
                else:
                    w_num = _to_float(w)
                    if w_num is not None:
                        weight_entries.append({"weight": w_num})
            if not weight_entries:
                weight_entries = [{}]
        else:
            weight_entries = [{}]

        for w_entry in weight_entries:
            weight_g = _to_float(
                _first_present(
                    w_entry.get("weight"),
                    w_entry.get("weight_g"),
                    color.get("weight"),
                    item.get("weight"),
                    item.get("weight_g"),
                )
            )
            tare_weight_g = _to_float(
                _first_present(
                    w_entry.get("spool_weight"),
                    w_entry.get("tare_weight_g"),
                    w_entry.get("empty_spool_weight"),
                    color.get("spool_weight"),
                    item.get("spool_weight"),
                    item.get("tare_weight_g"),
                    item.get("empty_spool_weight"),
                )
            )
            spool_type = (
                _clean_str(w_entry.get("spool_type"), max_len=40) or base_spool_type
            )
            temp_nozzle = (
                _format_temp(
                    _first_present(
                        w_entry.get("extruder_temp"),
                        color.get("extruder_temp"),
                    )
                )
                or base_temp_nozzle
            )
            temp_bed = (
                _format_temp(
                    _first_present(
                        w_entry.get("bed_temp"),
                        color.get("bed_temp"),
                    )
                )
                or base_temp_bed
            )
            ean, ean_norm = _extract_first_ean(w_entry, color, item)
            product_code = _clean_str(
                _first_present(
                    w_entry.get("product_code"),
                    w_entry.get("sku"),
                    w_entry.get("mpn"),
                    color.get("product_code"),
                    color.get("sku"),
                    item.get("product_code"),
                    item.get("sku"),
                    item.get("mpn"),
                ),
                max_len=120,
            )
            public_id = _clean_str(
                _first_present(
                    w_entry.get("public_id"),
                    w_entry.get("id"),
                    color.get("public_id"),
                    color.get("id"),
                    item.get("public_id"),
                    item.get("id"),
                ),
                max_len=120,
            )

            entry_diameters = diameters
            w_dia = _to_float(
                _first_present(w_entry.get("diameter"), w_entry.get("diameter_mm"))
            )
            if w_dia is not None:
                entry_diameters = [w_dia]

            for dia in entry_diameters:
                rows.append(
                    {
                        "public_id": public_id,
                        "product_code": product_code,
                        "ean": ean,
                        "ean_norm": ean_norm,
                        "manufacturer": manufacturer,
                        "name": full_name,
                        "material": material,
                        "color_name": color_name,
                        "color_hex": color_hex,
                        "diameter_mm": dia,
                        "weight_g": weight_g,
                        "tare_weight_g": tare_weight_g,
                        "temp_nozzle": temp_nozzle,
                        "temp_bed": temp_bed,
                        "density": density,
                        "spool_type": spool_type,
                        "source_file": source_file,
                    }
                )
    return rows


def parse_vendor_json_file(path: Path, *, filaments_root: Path) -> list[dict[str, Any]]:
    """Parse a single `filaments/<vendor>/*.json` file into normalized filament rows."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    rel_file = path.relative_to(filaments_root).as_posix()
    vendor_folder = path.parent.name if path.parent != filaments_root else "Unknown"

    if isinstance(raw, dict) and isinstance(raw.get("filaments"), list):
        default_mfr = _clean_str(raw.get("manufacturer")) or vendor_folder
        items = [x for x in raw["filaments"] if isinstance(x, dict)]
    elif isinstance(raw, list):
        default_mfr = vendor_folder
        items = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        default_mfr = _clean_str(raw.get("manufacturer")) or vendor_folder
        items = [raw]
    else:
        return []

    rows: list[dict[str, Any]] = []
    for item in items:
        rows.extend(
            _expand_filament_record(
                item,
                default_manufacturer=default_mfr,
                source_file=rel_file,
            )
        )
    return rows


def _locate_filaments_root(repo_dir: Path) -> Path:
    """Find `filaments/` directory in extracted archive or direct repository checkout."""
    direct = repo_dir / "filaments"
    if direct.is_dir():
        return direct
    for child in sorted(repo_dir.iterdir()):
        if child.is_dir() and (child / "filaments").is_dir():
            return child / "filaments"
    raise FileNotFoundError(f"No 'filaments/' directory found under {repo_dir}")


def _extract_archive(archive_bytes: bytes, dest_dir: Path) -> None:
    """Extract a `.zip` or `.tar.gz` repository archive safely into `dest_dir`."""
    dest_resolved = dest_dir.resolve()
    if archive_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for member in zf.infolist():
                target = (dest_dir / member.filename).resolve()
                if not str(target).startswith(str(dest_resolved)):
                    raise ValueError(f"Unsafe zip member path: {member.filename}")
            zf.extractall(dest_dir)
        return

    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_resolved)):
                raise ValueError(f"Unsafe tar member path: {member.name}")
        tf.extractall(dest_dir, filter="data")


def _validate_sqlite_file(path: Path) -> int:
    with path.open("rb") as fh:
        header = fh.read(16)
    if header != _SQLITE_MAGIC:
        raise ValueError("Generated file is not a valid SQLite 3 database")
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("SELECT COUNT(*) FROM filaments").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _row_to_lookup_dict(row: sqlite3.Row, *, queried_ean: str | None = None) -> dict[str, Any]:
    raw_mat = _clean_str(row["material"], max_len=60)
    material = normalize_material(raw_mat) or raw_mat
    weight_g = _to_float(row["weight_g"])
    tare_weight_g = _to_float(row["tare_weight_g"])
    diameter_mm = _to_float(row["diameter_mm"]) or DEFAULT_DIAMETER_MM
    color_hex = normalize_hex(row["color_hex"])
    ean = _clean_str(row["ean"], max_len=32) or queried_ean

    attrs: dict[str, Any] = {
        "diameter_mm": diameter_mm,
    }
    if ean:
        attrs["ean"] = ean
    if row["manufacturer"]:
        attrs["brand"] = str(row["manufacturer"])
    if row["name"]:
        attrs["filament_name"] = str(row["name"])
    if material:
        attrs["material"] = material
    if row["color_name"]:
        attrs["color_name"] = str(row["color_name"])
    if color_hex:
        attrs["color_hex"] = color_hex
    if weight_g is not None:
        attrs["weight_g"] = weight_g
        attrs["net_weight_g"] = weight_g
    if tare_weight_g is not None:
        attrs["tare_weight_g"] = tare_weight_g
    if row["temp_nozzle"]:
        attrs["temp_nozzle"] = str(row["temp_nozzle"])
    if row["temp_bed"]:
        attrs["temp_bed"] = str(row["temp_bed"])
    if row["density"] is not None:
        attrs["density"] = float(row["density"])
    if row["product_code"]:
        attrs["product_code"] = str(row["product_code"])
    if row["public_id"]:
        attrs["public_id"] = str(row["public_id"])

    return {
        "ean": ean or "",
        "valid": True,
        "source": "spoolman_community",
        "sources": ["spoolman_community"],
        "attributes": attrs,
    }


def _row_to_catalog_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_mat = _clean_str(row["material"], max_len=60)
    mat_norm = normalize_material(raw_mat) or raw_mat or ""
    hex_clean = normalize_hex(row["color_hex"])
    row_id = row["public_id"] or row["product_code"] or str(row["id"])
    return {
        "id": f"sc_{row_id}",
        "public_id": row["public_id"],
        "product_code": row["product_code"],
        "ean": row["ean"],
        "manufacturer": str(row["manufacturer"] or ""),
        "filament_name": str(row["name"] or ""),
        "name": str(row["color_name"] or row["name"] or ""),
        "material": mat_norm,
        "color_hex": hex_clean.lstrip("#") if hex_clean else None,
        "diameter": _to_float(row["diameter_mm"]) or DEFAULT_DIAMETER_MM,
        "weight": _to_float(row["weight_g"]),
        "spool_weight": _to_float(row["tare_weight_g"]),
        "extruder_temp": _clean_str(row["temp_nozzle"], max_len=32),
        "bed_temp": _clean_str(row["temp_bed"], max_len=32),
        "density": _to_float(row["density"]),
        "source": "spoolman_community",
        "sources": ["spoolman_community"],
    }


class SpoolmanCommunitySyncService:
    """Sync, index, and query SpoolmanDB-Community from local `data/spoolman_community.db`."""

    name = "spoolman_community"

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        archive_url: str = DEFAULT_SPOOLMAN_COMMUNITY_ARCHIVE_URL,
        timeout_s: float = DEFAULT_SYNC_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self.archive_url = (archive_url or DEFAULT_SPOOLMAN_COMMUNITY_ARCHIVE_URL).strip()
        self.timeout_s = max(2.0, min(float(timeout_s), 300.0))
        self._http_client = http_client

    @property
    def db_path(self) -> Path:
        return (
            self._db_path
            if self._db_path is not None
            else default_spoolman_community_db_path()
        )

    def _connect_ro(self) -> sqlite3.Connection | None:
        path = self.db_path
        if not path.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            try:
                conn = sqlite3.connect(str(path))
            except sqlite3.Error as exc:
                logger.warning("Failed to open SpoolmanDB-Community SQLite %s: %s", path, exc)
                return None
        conn.row_factory = sqlite3.Row
        return conn

    def get_status(self) -> SpoolmanCommunityStatus:
        path = self.db_path
        if not path.is_file():
            return SpoolmanCommunityStatus(exists=False, path=str(path))
        stat = path.stat()
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        spool_count = 0
        conn = self._connect_ro()
        if conn is not None:
            try:
                row = conn.execute("SELECT COUNT(*) FROM filaments").fetchone()
                spool_count = int(row[0]) if row else 0
                meta_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'synced_at'"
                ).fetchone()
                if meta_row and meta_row[0]:
                    updated_at = str(meta_row[0])
            except sqlite3.Error:
                spool_count = 0
            finally:
                conn.close()
        return SpoolmanCommunityStatus(
            exists=True,
            path=str(path),
            size_bytes=stat.st_size,
            spool_count=spool_count,
            updated_at=updated_at,
        )

    def sync_from_directory(
        self,
        source_dir: Path,
        *,
        source_url: str = "",
    ) -> SpoolmanCommunitySyncResult:
        """Parse `filaments/<vendor>/*.json` recursively and atomically replace `spoolman_community.db`."""
        target = self.db_path
        tmp_path: Path | None = None
        try:
            filaments_root = _locate_filaments_root(Path(source_dir))
            json_files = sorted(
                p for p in filaments_root.rglob("*.json") if p.is_file()
            )
            all_rows: list[dict[str, Any]] = []
            for jf in json_files:
                all_rows.extend(parse_vendor_json_file(jf, filaments_root=filaments_root))

            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".spoolman_community.",
                suffix=".db.tmp",
                dir=str(target.parent),
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            synced_at = datetime.now(timezone.utc).isoformat()
            conn = sqlite3.connect(str(tmp_path))
            try:
                conn.executescript(_SCHEMA_SQL)
                conn.executemany(
                    """
                    INSERT INTO filaments (
                        public_id, product_code, ean, ean_norm,
                        manufacturer, name, material, color_name, color_hex,
                        diameter_mm, weight_g, tare_weight_g,
                        temp_nozzle, temp_bed, density, spool_type, source_file
                    ) VALUES (
                        :public_id, :product_code, :ean, :ean_norm,
                        :manufacturer, :name, :material, :color_name, :color_hex,
                        :diameter_mm, :weight_g, :tare_weight_g,
                        :temp_nozzle, :temp_bed, :density, :spool_type, :source_file
                    )
                    """,
                    all_rows,
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    [
                        ("synced_at", synced_at),
                        ("source_url", source_url or str(source_dir)),
                        ("spool_count", str(len(all_rows))),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            spool_count = _validate_sqlite_file(tmp_path)
            tmp_path.replace(target)
            tmp_path = None
            stat = target.stat()
            return SpoolmanCommunitySyncResult(
                ok=True,
                path=str(target),
                size_bytes=stat.st_size,
                spool_count=spool_count,
                files_parsed=len(json_files),
                synced_at=synced_at,
            )
        except Exception as exc:
            logger.warning("SpoolmanDB-Community directory import failed: %s", exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return SpoolmanCommunitySyncResult(ok=False, path=str(target), error=str(exc))

    async def sync_database(self, *, url: str | None = None) -> SpoolmanCommunitySyncResult:
        """Download repository archive, parse `filaments/<vendor>/*.json`, and replace DB atomically."""
        download_url = (url or self.archive_url or DEFAULT_SPOOLMAN_COMMUNITY_ARCHIVE_URL).strip()
        try:
            if self._http_client is not None:
                resp = await self._http_client.get(download_url, timeout=self.timeout_s)
                resp.raise_for_status()
                archive_bytes = resp.content
            else:
                async with httpx.AsyncClient(
                    timeout=self.timeout_s, follow_redirects=True
                ) as client:
                    resp = await client.get(download_url)
                    resp.raise_for_status()
                    archive_bytes = resp.content

            with tempfile.TemporaryDirectory(prefix="spoolman_community_repo_") as tmp_dir:
                extract_dir = Path(tmp_dir)
                await asyncio.to_thread(_extract_archive, archive_bytes, extract_dir)
                return await asyncio.to_thread(
                    self.sync_from_directory,
                    extract_dir,
                    source_url=download_url,
                )
        except Exception as exc:
            logger.warning("SpoolmanDB-Community sync failed (%s): %s", download_url, exc)
            return SpoolmanCommunitySyncResult(
                ok=False,
                path=str(self.db_path),
                error=str(exc),
            )

    def lookup_ean(self, ean: str) -> dict[str, Any] | None:
        code, stripped = _normalize_ean(ean)
        if not stripped:
            return None
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT * FROM filaments
                WHERE ean_norm = ? OR LTRIM(TRIM(ean), '0') = ?
                LIMIT 1
                """,
                (stripped, stripped),
            ).fetchone()
            return _row_to_lookup_dict(row, queried_ean=code) if row is not None else None
        except sqlite3.Error as exc:
            logger.warning("SpoolmanDB-Community EAN lookup failed: %s", exc)
            return None
        finally:
            conn.close()

    def lookup_product_code(self, product_code: str) -> dict[str, Any] | None:
        cleaned = _clean_str(product_code, max_len=120)
        if not cleaned:
            return None
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT * FROM filaments
                WHERE LOWER(product_code) = LOWER(?)
                LIMIT 1
                """,
                (cleaned,),
            ).fetchone()
            return _row_to_lookup_dict(row) if row is not None else None
        except sqlite3.Error as exc:
            logger.warning("SpoolmanDB-Community product_code lookup failed: %s", exc)
            return None
        finally:
            conn.close()

    def lookup_public_id(self, public_id: str) -> dict[str, Any] | None:
        cleaned = _clean_str(public_id, max_len=120)
        if not cleaned:
            return None
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            row = conn.execute(
                """
                SELECT * FROM filaments
                WHERE LOWER(public_id) = LOWER(?)
                LIMIT 1
                """,
                (cleaned,),
            ).fetchone()
            return _row_to_lookup_dict(row) if row is not None else None
        except sqlite3.Error as exc:
            logger.warning("SpoolmanDB-Community public_id lookup failed: %s", exc)
            return None
        finally:
            conn.close()

    def list_manufacturers(self, *, q: str = "", limit: int = 100) -> list[dict[str, Any]]:
        conn = self._connect_ro()
        if conn is None:
            return []
        try:
            q_clean = (q or "").strip().lower()
            max_rows = max(1, min(int(limit), 500))
            if q_clean:
                rows = conn.execute(
                    """
                    SELECT manufacturer AS name, COUNT(*) AS count
                    FROM filaments
                    WHERE LOWER(manufacturer) LIKE ?
                    GROUP BY LOWER(manufacturer)
                    ORDER BY manufacturer COLLATE NOCASE ASC
                    LIMIT ?
                    """,
                    (f"%{q_clean}%", max_rows),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT manufacturer AS name, COUNT(*) AS count
                    FROM filaments
                    GROUP BY LOWER(manufacturer)
                    ORDER BY manufacturer COLLATE NOCASE ASC
                    LIMIT ?
                    """,
                    (max_rows,),
                ).fetchall()
            return [{"name": str(r["name"]), "count": int(r["count"])} for r in rows if r["name"]]
        except sqlite3.Error as exc:
            logger.warning("SpoolmanDB-Community manufacturers query failed: %s", exc)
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
    ) -> list[dict[str, Any]]:
        conn = self._connect_ro()
        if conn is None:
            return []
        try:
            clauses: list[str] = []
            params: list[Any] = []
            mfr_clean = (manufacturer or "").strip().lower()
            mat_clean = (material or "").strip().lower()
            q_clean = (q or "").strip().lower()
            if mfr_clean:
                clauses.append("LOWER(manufacturer) = ?")
                params.append(mfr_clean)
            if mat_clean:
                clauses.append("LOWER(COALESCE(material, '')) = ?")
                params.append(mat_clean)
            if q_clean:
                for token in q_clean.split():
                    like = f"%{token}%"
                    clauses.append(
                        "(LOWER(COALESCE(manufacturer, '')) LIKE ? "
                        "OR LOWER(COALESCE(name, '')) LIKE ? "
                        "OR LOWER(COALESCE(color_name, '')) LIKE ? "
                        "OR LOWER(COALESCE(material, '')) LIKE ? "
                        "OR LOWER(COALESCE(product_code, '')) LIKE ? "
                        "OR LOWER(COALESCE(public_id, '')) LIKE ? "
                        "OR LOWER(COALESCE(ean, '')) LIKE ?)"
                    )
                    params.extend([like, like, like, like, like, like, like])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            max_rows = max(1, min(int(limit), 200))
            sql = f"""
                SELECT *
                FROM filaments
                {where_sql}
                ORDER BY manufacturer COLLATE NOCASE ASC, name COLLATE NOCASE ASC, color_name COLLATE NOCASE ASC
                LIMIT ?
            """
            params.append(max_rows)
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_catalog_dict(r) for r in rows]
        except sqlite3.Error as exc:
            logger.warning("SpoolmanDB-Community search failed: %s", exc)
            return []
        finally:
            conn.close()
