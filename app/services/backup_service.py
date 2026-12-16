from __future__ import annotations

import csv
import io
import json
import sqlite3
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.services.inventory_service import InventoryService

IMPORTABLE_FIELDS: tuple[tuple[str, str], ...] = (
    ("ignore", "Ignore column"),
    ("name", "Item Name *"),
    ("description", "Description"),
    ("quantity", "Quantity"),
    ("min_quantity", "Min Quantity"),
    ("unit", "Unit (pcs/g/ml)"),
    ("location", "Storage Location (Path or Name)"),
    ("category", "Category Path"),
    ("value", "Value (e.g. 4.7kΩ, 100nF)"),
    ("footprint", "Footprint / KiCad ID"),
    ("package", "Package (e.g. 0805, DIP-8)"),
    ("mpn", "MPN / Part Number"),
    ("manufacturer", "Manufacturer"),
    ("voltage", "Voltage Rating"),
    ("datasheet_url", "Datasheet URL"),
)

HEADER_SYNONYMS: dict[str, str] = {
    "name": "name",
    "part": "name",
    "part_name": "name",
    "item": "name",
    "title": "name",
    "bezeichnung": "name",
    "bauteil": "name",
    "description": "description",
    "desc": "description",
    "beschreibung": "description",
    "comment": "description",
    "qty": "quantity",
    "quantity": "quantity",
    "stock": "quantity",
    "amount": "quantity",
    "menge": "quantity",
    "bestand": "quantity",
    "min_quantity": "min_quantity",
    "min_qty": "min_quantity",
    "min_stock": "min_quantity",
    "mindestbestand": "min_quantity",
    "unit": "unit",
    "einheit": "unit",
    "location": "location",
    "storage_location": "location",
    "bin": "location",
    "drawer": "location",
    "lagerort": "location",
    "fach": "location",
    "category": "category",
    "category_path": "category",
    "kategorie": "category",
    "value": "value",
    "wert": "value",
    "footprint": "footprint",
    "kicad_footprint": "footprint",
    "package": "package",
    "gehaeuse": "package",
    "bauform": "package",
    "mpn": "mpn",
    "part_number": "mpn",
    "herstellernummer": "mpn",
    "manufacturer": "manufacturer",
    "mfr": "manufacturer",
    "hersteller": "manufacturer",
    "voltage": "voltage",
    "spannung": "voltage",
    "datasheet": "datasheet_url",
    "datasheet_url": "datasheet_url",
    "instock": "quantity",
    "in_stock": "quantity",
    "mininstock": "min_quantity",
    "min_in_stock": "min_quantity",
    "manufacturer_product_number": "mpn",
}


@dataclass
class CsvPreviewSession:
    token: str
    filename: str
    headers: list[str]
    suggested_mapping: dict[str, str]
    sample_rows: list[dict[str, str]]
    all_rows: list[dict[str, str]]


_CSV_STAGING_CACHE: dict[str, CsvPreviewSession] = {}


class BackupService:
    """Consistent SQLite online backup, ZIP archiving, and CSV/JSON data portability."""

    @staticmethod
    def create_backup_archive() -> Path:
        """Create a consistent SQLite online backup + uploads/ ZIP archive."""
        settings = get_settings()
        settings.backups_dir.mkdir(parents=True, exist_ok=True)
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive_path = settings.backups_dir / f"beaker_backup_{ts}.zip"

        with tempfile.TemporaryDirectory(prefix="beaker_bkp_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            sqlite_src = settings.sqlite_file_path

            with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                if sqlite_src is not None and sqlite_src.exists():
                    snapshot_db = tmp_root / "beaker.db"
                    src_conn = sqlite3.connect(str(sqlite_src))
                    dst_conn = sqlite3.connect(str(snapshot_db))
                    try:
                        with dst_conn:
                            src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                    zf.write(snapshot_db, arcname="beaker.db")

                for file_path in settings.uploads_dir.rglob("*"):
                    if file_path.is_file():
                        rel = file_path.relative_to(settings.uploads_dir)
                        zf.write(file_path, arcname=f"uploads/{rel.as_posix()}")

                manifest = {
                    "app": "beaker",
                    "version": settings.app_version,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "has_sqlite_snapshot": bool(sqlite_src and sqlite_src.exists()),
                }
                zf.writestr("manifest.json", json.dumps(manifest, indent=2))

        return archive_path

    @staticmethod
    def list_backups() -> list[dict[str, Any]]:
        settings = get_settings()
        if not settings.backups_dir.exists():
            return []
        files = sorted(
            settings.backups_dir.glob("beaker_backup_*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return [
            {
                "filename": f.name,
                "size_kb": round(f.stat().st_size / 1024.0, 1),
                "modified_at": datetime.fromtimestamp(
                    f.stat().st_mtime, tz=timezone.utc
                ).strftime("%Y-%m-%d %H:%M UTC"),
            }
            for f in files
        ]

    @staticmethod
    def resolve_backup_file(filename: str) -> Path | None:
        settings = get_settings()
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        candidate = (settings.backups_dir / filename).resolve()
        if candidate.parent != settings.backups_dir.resolve() or not candidate.is_file():
            return None
        return candidate

    @staticmethod
    async def export_inventory_csv(session: AsyncSession) -> str:
        summaries = await InventoryService.search_items(session)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "code",
                "name",
                "description",
                "category",
                "location",
                "quantity",
                "min_quantity",
                "unit",
                "value",
                "footprint",
                "package",
                "mpn",
                "manufacturer",
                "voltage",
                "datasheet_url",
            ]
        )
        for s in summaries:
            it = s.item
            attrs = it.attributes or {}
            unassigned_qty = max(0.0, float(it.unassigned_quantity or 0.0))
            if s.stocks:
                for st, _loc, crumb in s.stocks:
                    writer.writerow(
                        [
                            it.code or "",
                            it.name,
                            it.description or "",
                            s.category_path if s.category_path != "—" else "",
                            crumb,
                            st.quantity,
                            it.min_quantity,
                            it.unit,
                            attrs.get("value", ""),
                            attrs.get("footprint", ""),
                            attrs.get("package", ""),
                            attrs.get("mpn", ""),
                            attrs.get("manufacturer", ""),
                            attrs.get("voltage", ""),
                            attrs.get("datasheet_url", ""),
                        ]
                    )
                if unassigned_qty > 0.0:
                    writer.writerow(
                        [
                            it.code or "",
                            it.name,
                            it.description or "",
                            s.category_path if s.category_path != "—" else "",
                            "",
                            unassigned_qty,
                            it.min_quantity,
                            it.unit,
                            attrs.get("value", ""),
                            attrs.get("footprint", ""),
                            attrs.get("package", ""),
                            attrs.get("mpn", ""),
                            attrs.get("manufacturer", ""),
                            attrs.get("voltage", ""),
                            attrs.get("datasheet_url", ""),
                        ]
                    )
            else:
                writer.writerow(
                    [
                        it.code or "",
                        it.name,
                        it.description or "",
                        s.category_path if s.category_path != "—" else "",
                        "",
                        unassigned_qty,
                        it.min_quantity,
                        it.unit,
                        attrs.get("value", ""),
                        attrs.get("footprint", ""),
                        attrs.get("package", ""),
                        attrs.get("mpn", ""),
                        attrs.get("manufacturer", ""),
                        attrs.get("voltage", ""),
                        attrs.get("datasheet_url", ""),
                    ]
                )
        return buf.getvalue()

    @staticmethod
    async def export_inventory_json(session: AsyncSession) -> str:
        summaries = await InventoryService.search_items(session)
        payload = []
        for s in summaries:
            it = s.item
            payload.append(
                {
                    "id": it.id,
                    "code": it.code,
                    "plugin_type": it.plugin_type,
                    "name": it.name,
                    "description": it.description,
                    "category_path": s.category_path if s.category_path != "—" else None,
                    "unit": it.unit,
                    "min_quantity": it.min_quantity,
                    "unassigned_quantity": max(0.0, float(it.unassigned_quantity or 0.0)),
                    "total_quantity": s.total_quantity,
                    "restock_status": it.restock_status.value,
                    "attributes": it.attributes,
                    "stocks": [
                        {
                            "location_id": loc.id,
                            "location_code": loc.code,
                            "location_path": crumb,
                            "quantity": st.quantity,
                            "fill_level": st.fill_level.value if st.fill_level else None,
                        }
                        for st, loc, crumb in s.stocks
                    ],
                }
            )
        return json.dumps({"version": "1.0", "items": payload}, indent=2, ensure_ascii=False)

    @staticmethod
    async def export_partdb_csv(
        session: AsyncSession,
        *,
        plugin_type: str | None = None,
    ) -> str:
        """Export inventory in Part-DB compatible CSV interchange format."""
        summaries = await InventoryService.search_items(
            session,
            plugin_type=plugin_type,
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Name",
                "Description",
                "Category",
                "Footprint",
                "Storage location",
                "Instock",
                "Mininstock",
                "Manufacturer",
                "Manufacturer product number",
                "Comment",
                "Datasheet",
            ]
        )
        for s in summaries:
            it = s.item
            attrs = it.attributes or {}
            cat_str = (
                s.category_path.replace(" › ", " > ")
                if (s.category_path and s.category_path != "—")
                else ""
            )
            footprint_str = str(attrs.get("footprint") or attrs.get("package") or "")
            mfr_str = str(attrs.get("manufacturer") or "")
            mpn_str = str(attrs.get("mpn") or "")
            datasheet_str = str(attrs.get("datasheet_url") or "")
            comment_parts = [
                f"{k}: {v}"
                for k, v in attrs.items()
                if v
                and k
                not in (
                    "footprint",
                    "manufacturer",
                    "mpn",
                    "datasheet_url",
                    "component_class",
                )
            ]
            comment_str = "; ".join(comment_parts)
            unassigned_qty = max(0.0, float(it.unassigned_quantity or 0.0))

            if s.stocks:
                for st, _loc, crumb in s.stocks:
                    writer.writerow(
                        [
                            it.name,
                            it.description or "",
                            cat_str,
                            footprint_str,
                            crumb.replace(" › ", " > "),
                            st.quantity,
                            it.min_quantity,
                            mfr_str,
                            mpn_str,
                            comment_str,
                            datasheet_str,
                        ]
                    )
                if unassigned_qty > 0.0:
                    writer.writerow(
                        [
                            it.name,
                            it.description or "",
                            cat_str,
                            footprint_str,
                            "",
                            unassigned_qty,
                            it.min_quantity,
                            mfr_str,
                            mpn_str,
                            comment_str,
                            datasheet_str,
                        ]
                    )
            else:
                writer.writerow(
                    [
                        it.name,
                        it.description or "",
                        cat_str,
                        footprint_str,
                        "",
                        unassigned_qty,
                        it.min_quantity,
                        mfr_str,
                        mpn_str,
                        comment_str,
                        datasheet_str,
                    ]
                )
        return buf.getvalue()

    @staticmethod
    async def export_partdb_json(
        session: AsyncSession,
        *,
        plugin_type: str | None = None,
    ) -> str:
        """Export inventory in Part-DB compatible structured JSON format."""
        summaries = await InventoryService.search_items(
            session,
            plugin_type=plugin_type,
        )
        parts: list[dict[str, Any]] = []
        for s in summaries:
            it = s.item
            attrs = it.attributes or {}
            cat_full = (
                s.category_path.replace(" › ", " / ")
                if (s.category_path and s.category_path != "—")
                else "Uncategorized"
            )
            cat_leaf = cat_full.split(" / ")[-1]
            fp_name = str(attrs.get("footprint") or attrs.get("package") or "")
            mfr_name = str(attrs.get("manufacturer") or "")
            mpn_str = str(attrs.get("mpn") or "")

            parameters = [
                {"name": k, "value": str(v)}
                for k, v in attrs.items()
                if v not in (None, "")
                and k not in ("footprint", "manufacturer", "mpn", "datasheet_url")
            ]
            attachments: list[dict[str, str]] = []
            if attrs.get("datasheet_url"):
                attachments.append(
                    {"name": "Datasheet", "url": str(attrs["datasheet_url"]), "type": "datasheet"}
                )
            if it.image_path:
                attachments.append(
                    {"name": "Photo", "url": str(it.image_path), "type": "picture"}
                )

            part_lots = [
                {
                    "storage_location": {
                        "name": loc.name,
                        "full_path": crumb.replace(" › ", " / "),
                        "code": loc.code,
                    },
                    "amount": st.quantity,
                    "instock": st.quantity,
                }
                for st, loc, crumb in s.stocks
            ]
            unassigned_qty = max(0.0, float(it.unassigned_quantity or 0.0))
            if unassigned_qty > 0.0:
                part_lots.append(
                    {
                        "storage_location": None,
                        "amount": unassigned_qty,
                        "instock": unassigned_qty,
                    }
                )

            parts.append(
                {
                    "beaker_code": it.code,
                    "plugin_type": it.plugin_type,
                    "name": it.name,
                    "description": it.description or "",
                    "category": {"name": cat_leaf, "full_path": cat_full},
                    "footprint": {"name": fp_name} if fp_name else None,
                    "manufacturer": {"name": mfr_name} if mfr_name else None,
                    "manufacturer_product_number": mpn_str,
                    "instock": s.total_quantity,
                    "minamount": it.min_quantity,
                    "mass_unit": it.unit,
                    "partLots": part_lots,
                    "parameters": parameters,
                    "attachments": attachments,
                }
            )

        return json.dumps(
            {
                "format": "part-db-compatible",
                "version": "1.0",
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "count": len(parts),
                "parts": parts,
            },
            indent=2,
            ensure_ascii=False,
        )

    @classmethod
    def stage_csv_preview(cls, raw_bytes: bytes, filename: str = "import.csv") -> CsvPreviewSession:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        sample_chunk = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample_chunk, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel

        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        headers = [h.strip() for h in (reader.fieldnames or []) if h and h.strip()]
        rows: list[dict[str, str]] = []
        for raw_row in reader:
            cleaned_row = {
                k.strip(): (v or "").strip()
                for k, v in raw_row.items()
                if k and k.strip()
            }
            if any(cleaned_row.values()):
                rows.append(cleaned_row)

        suggested: dict[str, str] = {}
        for h in headers:
            norm = h.strip().lower().replace(" ", "_").replace("-", "_")
            suggested[h] = HEADER_SYNONYMS.get(norm, "ignore")

        token = uuid.uuid4().hex
        preview = CsvPreviewSession(
            token=token,
            filename=filename,
            headers=headers,
            suggested_mapping=suggested,
            sample_rows=rows[:5],
            all_rows=rows,
        )
        # Keep bounded cache size
        if len(_CSV_STAGING_CACHE) > 25:
            oldest = next(iter(_CSV_STAGING_CACHE))
            _CSV_STAGING_CACHE.pop(oldest, None)
        _CSV_STAGING_CACHE[token] = preview
        return preview

    @staticmethod
    def get_staged_preview(token: str) -> CsvPreviewSession | None:
        return _CSV_STAGING_CACHE.get(token)

    @classmethod
    async def execute_staged_csv_import(
        cls,
        session: AsyncSession,
        *,
        token: str,
        mapping: dict[str, str],
        user_id: int,
        default_location_id: int | None = None,
    ) -> dict[str, int]:
        staged = _CSV_STAGING_CACHE.pop(token, None)
        if staged is None:
            raise ValueError("CSV preview session expired or not found.")

        imported = 0
        skipped = 0

        for row in staged.all_rows:
            mapped: dict[str, str] = {}
            for col_header, target_field in mapping.items():
                if target_field and target_field != "ignore":
                    val = row.get(col_header, "").strip()
                    if val:
                        mapped[target_field] = val

            name = mapped.get("name") or mapped.get("mpn") or mapped.get("value")
            if not name:
                skipped += 1
                continue

            try:
                qty = float(mapped.get("quantity", "0").replace(",", "."))
            except ValueError:
                qty = 0.0

            try:
                min_qty = float(mapped.get("min_quantity", "0").replace(",", "."))
            except ValueError:
                min_qty = 0.0

            loc_id = default_location_id
            if mapped.get("location"):
                loc = await InventoryService.get_or_create_location_path(session, mapped["location"])
                if loc and loc.id is not None:
                    loc_id = loc.id

            cat_parts: list[str] | None = None
            if mapped.get("category"):
                cat_parts = [
                    p.strip()
                    for p in mapped["category"].replace("›", ">").replace("/", ">").split(">")
                    if p.strip()
                ]

            attrs = {
                k: mapped[k]
                for k in (
                    "value",
                    "footprint",
                    "package",
                    "mpn",
                    "manufacturer",
                    "voltage",
                    "datasheet_url",
                )
                if k in mapped
            }

            await InventoryService.create_item(
                session,
                name=name,
                user_id=user_id,
                plugin_type="electronics",
                description=mapped.get("description"),
                category_path=cat_parts,
                allow_create_category=True,
                unit=mapped.get("unit", "pcs"),
                min_quantity=min_qty,
                storage_location_id=loc_id,
                initial_quantity=qty,
                attributes=attrs,
            )
            imported += 1

        return {"imported": imported, "skipped": skipped}
