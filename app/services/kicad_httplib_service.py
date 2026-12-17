"""Read-only KiCad v8/v9 HTTP Library REST API v1 service (`SCH_IO_HTTP_LIB` JSON schema)."""

from __future__ import annotations

import hmac
import json
from typing import Any

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Category, Item
from app.services.datasheet_provider import local_datasheet_available
from app.services.footprint_service import get_footprint_service
from app.services.inventory_service import InventoryService, ItemSummaryView
from app.services.settings_service import EffectiveKiCadConfig


class KiCadHttpLibService:
    """Formats BEAKER electronics inventory into KiCad v8/v9 HTTP Library v1 JSON payloads."""

    @staticmethod
    def extract_request_token(request: Request) -> str:
        auth_hdr = (request.headers.get("Authorization") or "").strip()
        if auth_hdr:
            parts = auth_hdr.split(None, 1)
            if len(parts) == 2 and parts[0].lower() in ("token", "bearer", "apikey"):
                return parts[1].strip()
            return auth_hdr
        api_key_hdr = (request.headers.get("X-API-Key") or "").strip()
        if api_key_hdr:
            return api_key_hdr
        return ""

    @classmethod
    def enforce_access(cls, request: Request, kicad_cfg: EffectiveKiCadConfig) -> None:
        if not kicad_cfg.enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="KiCad HTTP Library integration is disabled.",
            )
        if kicad_cfg.has_api_token:
            provided = cls.extract_request_token(request)
            if not provided or not hmac.compare_digest(provided, kicad_cfg.api_token):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or missing KiCad HTTP Library API token.",
                    headers={"WWW-Authenticate": "Token"},
                )

    @staticmethod
    def build_httplib_descriptor(
        *,
        root_url: str,
        kicad_cfg: EffectiveKiCadConfig,
        include_plain_token: bool = True,
    ) -> dict[str, Any]:
        token_val = ""
        if kicad_cfg.has_api_token:
            token_val = kicad_cfg.api_token if include_plain_token else kicad_cfg.masked_api_token
        return {
            "meta": {"version": 1.0},
            "name": kicad_cfg.library_name,
            "description": "Live components, footprints, datasheets, and stock levels from BEAKER",
            "source": {
                "type": "REST_API",
                "api_version": "v1",
                "root_url": root_url.rstrip("/"),
                "token": token_val,
                "timeout_parts_seconds": 60,
                "timeout_categories_seconds": 600,
            },
        }

    @classmethod
    def render_httplib_json(
        cls,
        *,
        root_url: str,
        kicad_cfg: EffectiveKiCadConfig,
        include_plain_token: bool = True,
    ) -> str:
        return json.dumps(
            cls.build_httplib_descriptor(
                root_url=root_url,
                kicad_cfg=kicad_cfg,
                include_plain_token=include_plain_token,
            ),
            indent=2,
            ensure_ascii=False,
        )

    @staticmethod
    def resolve_kicad_footprint(item: Item) -> str:
        attrs = item.attributes or {}
        raw_fp = str(attrs.get("footprint") or attrs.get("package") or "").strip()
        if not raw_fp:
            return ""
        if ":" in raw_fp:
            return raw_fp
        resolved = get_footprint_service().resolve_one(raw_fp)
        if resolved and resolved.get("id"):
            return str(resolved["id"])
        return raw_fp

    @staticmethod
    def infer_symbol_and_reference(item: Item, category_slug: str = "") -> tuple[str, str]:
        attrs = item.attributes or {}
        explicit_sym = str(attrs.get("kicad_symbol") or attrs.get("symbol") or "").strip()
        explicit_ref = str(attrs.get("reference_prefix") or "").strip().upper()

        haystack = " ".join(
            [
                str(attrs.get("component_class") or ""),
                category_slug or "",
                item.name or "",
                str(attrs.get("ic_subgroup") or ""),
            ]
        ).lower()

        if "resistor" in haystack or "potentiometer" in haystack:
            sym = (
                "Device:R_Potentiometer"
                if ("potentiometer" in haystack or "trimmer" in haystack)
                else "Device:R"
            )
            ref = "RV" if "Potentiometer" in sym else "R"
        elif "capacitor" in haystack:
            is_pol = any(k in haystack for k in ("electrolytic", "tantalum", "polarized", "elko"))
            sym = "Device:C_Polarized" if is_pol else "Device:C"
            ref = "C"
        elif "inductor" in haystack or "choke" in haystack or "coil" in haystack:
            sym, ref = "Device:L", "L"
        elif "ferrite" in haystack:
            sym, ref = "Device:FerriteBead", "FB"
        elif "led" in haystack:
            sym, ref = "Device:LED", "D"
        elif "zener" in haystack:
            sym, ref = "Device:D_Zener", "D"
        elif "schottky" in haystack:
            sym, ref = "Device:D_Schottky", "D"
        elif "diode" in haystack or "rectifier" in haystack:
            sym, ref = "Device:D", "D"
        elif "mosfet" in haystack or "nmos" in haystack or "pmos" in haystack:
            sym = "Device:Q_PMOS_GDS" if "p-channel" in haystack or "pmos" in haystack else "Device:Q_NMOS_GDS"
            ref = "Q"
        elif "transistor" in haystack or "bjt" in haystack or "npn" in haystack or "pnp" in haystack:
            sym = "Device:Q_PNP_BCE" if "pnp" in haystack else "Device:Q_NPN_BCE"
            ref = "Q"
        elif "crystal" in haystack or "oscillator" in haystack or "quartz" in haystack:
            sym, ref = "Device:Crystal", "Y"
        elif "fuse" in haystack:
            sym, ref = "Device:Fuse", "F"
        elif "switch" in haystack or "button" in haystack or "tactile" in haystack:
            sym, ref = "Switch:SW_Push", "SW"
        elif "connector" in haystack or "header" in haystack or "terminal" in haystack or "socket" in haystack:
            sym, ref = "Connector_Generic:Conn_01x02", "J"
        elif "555" in (str(attrs.get("mpn") or "") + " " + item.name).lower():
            sym, ref = "Timer:NE555P", "U"
        else:
            sym, ref = "Connector_Generic:Conn_01x08", "U"

        if explicit_sym:
            sym = explicit_sym if ":" in explicit_sym else f"Device:{explicit_sym}"
        if explicit_ref:
            ref = explicit_ref
        return sym, ref

    @staticmethod
    def resolve_datasheet_url(item: Item, base_origin: str = "") -> str:
        attrs = item.attributes or {}
        if local_datasheet_available(attrs):
            local_rel = str(attrs.get("datasheet_local") or "").strip()
            if local_rel:
                return f"{base_origin.rstrip('/')}{local_rel}" if base_origin else local_rel
        remote = str(attrs.get("datasheet_url") or "").strip()
        return remote

    @classmethod
    async def list_categories(
        cls,
        session: AsyncSession,
        *,
        locale: str = "en",
    ) -> list[dict[str, str]]:
        cats = (
            await session.execute(
                select(Category)
                .where(Category.plugin_type == "electronics")
                .order_by(Category.id.asc())
            )
        ).scalars().all()
        by_id = {c.id: c for c in cats if c.id is not None}

        def _crumb(cat: Category) -> str:
            parts = [cat.display_name(locale)]
            curr_parent = cat.parent_id
            guard = 0
            while curr_parent is not None and curr_parent in by_id and guard < 10:
                p_cat = by_id[curr_parent]
                parts.append(p_cat.display_name(locale))
                curr_parent = p_cat.parent_id
                guard += 1
            parts.reverse()
            return " / ".join(parts)

        # Include categories that exist in electronics taxonomy
        payload: list[dict[str, str]] = []
        for cat in cats:
            if cat.id is None:
                continue
            crumb = _crumb(cat)
            payload.append(
                {
                    "id": str(cat.id),
                    "name": crumb,
                    "description": f"BEAKER category: {crumb}",
                }
            )
        payload.sort(key=lambda d: d["name"].lower())

        uncat_item = (
            await session.execute(
                select(Item.id)
                .where(Item.plugin_type == "electronics", Item.category_id.is_(None))
                .limit(1)
            )
        ).first()
        if uncat_item is not None or not payload:
            payload.append(
                {
                    "id": "uncategorized",
                    "name": "Uncategorized Electronics",
                    "description": "Electronics components without an assigned category",
                }
            )
        return payload

    @classmethod
    async def list_parts_in_category(
        cls,
        session: AsyncSession,
        category_id: str,
        *,
        locale: str = "en",
    ) -> list[dict[str, str]]:
        clean_cid = (category_id or "").strip().lower()
        summaries = await InventoryService.search_items(
            session,
            plugin_type="electronics",
            locale=locale,
        )
        filtered: list[ItemSummaryView] = []
        if clean_cid == "uncategorized":
            filtered = [s for s in summaries if s.item.category_id is None]
        elif clean_cid.isdigit():
            target_id = int(clean_cid)
            filtered = [s for s in summaries if s.item.category_id == target_id]
        else:
            return []

        parts: list[dict[str, str]] = []
        for s in filtered:
            if s.item.id is None:
                continue
            attrs = s.item.attributes or {}
            mpn = str(attrs.get("mpn") or "").strip()
            fp = str(attrs.get("footprint") or attrs.get("package") or "").strip()
            stock_txt = f"Stock: {s.total_quantity:g} {s.item.unit}"
            desc_bits = [b for b in (mpn, fp, stock_txt) if b]
            parts.append(
                {
                    "id": str(s.item.id),
                    "name": s.item.name,
                    "description": " · ".join(desc_bits),
                }
            )
        return parts

    @classmethod
    async def get_part_detail(
        cls,
        session: AsyncSession,
        part_id: str,
        *,
        base_origin: str = "",
        locale: str = "en",
    ) -> dict[str, Any] | None:
        clean_pid = (part_id or "").strip()
        if not clean_pid.isdigit():
            return None
        summary = await InventoryService.get_item_summary(session, int(clean_pid), locale=locale)
        if summary is None or summary.item.plugin_type != "electronics":
            return None

        item = summary.item
        assert item.id is not None
        attrs = item.attributes or {}
        cat_slug = (summary.category_path or "").strip()
        symbol_id, ref_prefix = cls.infer_symbol_and_reference(item, category_slug=cat_slug)
        footprint_id = cls.resolve_kicad_footprint(item)
        datasheet_url = cls.resolve_datasheet_url(item, base_origin=base_origin)

        mpn = str(attrs.get("mpn") or "").strip()
        manufacturer = str(attrs.get("manufacturer") or "").strip()
        val_str = str(attrs.get("value") or mpn or item.name).strip()
        stock_qty_str = f"{summary.total_quantity:g}"
        stock_display = f"{summary.total_quantity:g} {item.unit}".strip()
        primary_loc = summary.stocks[0][2] if summary.stocks else ""
        desc_str = (
            item.description
            or " · ".join(b for b in (item.name, mpn, footprint_id, f"Stock: {stock_display}") if b)
        ).strip()
        keywords = " ".join(
            b
            for b in (
                mpn,
                manufacturer,
                str(attrs.get("value") or ""),
                str(attrs.get("package") or ""),
                cat_slug.replace("-", " "),
            )
            if b
        ).strip()

        return {
            "id": str(item.id),
            "name": item.name,
            "description": desc_str,
            "symbolIdStr": symbol_id,
            "exclude_from_bom": "False",
            "exclude_from_board": "False",
            "exclude_from_sim": "False",
            "fields": {
                "reference": {"value": ref_prefix, "visible": "True"},
                "value": {"value": val_str, "visible": "True"},
                "footprint": {"value": footprint_id, "visible": "False"},
                "datasheet": {"value": datasheet_url, "visible": "False"},
                "description": {"value": desc_str, "visible": "False"},
                "keywords": {"value": keywords, "visible": "False"},
                "MPN": {"value": mpn, "visible": "False"},
                "Manufacturer": {"value": manufacturer, "visible": "False"},
                "Stock": {"value": stock_display, "visible": "False"},
                "Stock_Quantity": {"value": stock_qty_str, "visible": "False"},
                "Location": {"value": primary_loc, "visible": "False"},
                "Beaker_Code": {"value": item.code or f"#{item.id}", "visible": "False"},
            },
        }
