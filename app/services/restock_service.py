from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Item,
    RestockStatus,
    StorageLocation,
    TransactionReason,
    utcnow,
)
from app.services.inventory_service import InventoryService, ItemSummaryView


@dataclass
class RestockEntry:
    summary: ItemSummaryView
    shortage: float
    primary_location: StorageLocation | None


class RestockService:
    """Restock / shopping list workflow, status transitions, stock receipt, and CSV export."""

    @classmethod
    async def list_restock_items(
        cls,
        session: AsyncSession,
        *,
        locale: str = "en",
    ) -> list[RestockEntry]:
        all_summaries = await InventoryService.search_items(session, locale=locale)
        entries: list[RestockEntry] = []
        for s in all_summaries:
            if s.is_low_stock:
                shortage = max(0.0, s.item.min_quantity - s.total_quantity)
                primary_loc = s.stocks[0][1] if s.stocks else None
                entries.append(
                    RestockEntry(
                        summary=s,
                        shortage=shortage if shortage > 0 else 1.0,
                        primary_location=primary_loc,
                    )
                )
        entries.sort(
            key=lambda e: (
                0 if e.summary.item.restock_status != RestockStatus.ORDERED else 1,
                e.summary.item.name.lower(),
            )
        )
        return entries

    @staticmethod
    async def update_status(
        session: AsyncSession,
        *,
        item_id: int,
        restock_status: RestockStatus,
        restock_note: str | None = None,
    ) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.deleted_at is not None:
            raise ValueError(f"Item {item_id} not found")
        item.restock_status = restock_status
        if restock_note is not None:
            item.restock_note = restock_note.strip() or None
        item.updated_at = utcnow()
        await session.commit()
        await session.refresh(item)
        try:
            from app.services.integrations.home_assistant_service import HomeAssistantService
            from app.services.settings_service import SettingsService

            ha_cfg = await SettingsService.get_effective_ha_config(session)
            HomeAssistantService.schedule_event_from_cfg(
                ha_cfg,
                "restock",
                {
                    "item_id": item.id,
                    "item_code": item.code or "",
                    "item_name": item.name,
                    "restock_status": item.restock_status.value,
                    "restock_note": item.restock_note or "",
                },
            )
        except Exception:
            pass
        return item

    @classmethod
    async def receive_stock(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        quantity: float,
        user_id: int,
        storage_location_id: int | None = None,
        note: str | None = None,
    ) -> Item:
        summary = await InventoryService.get_item_summary(session, item_id)
        if summary is None:
            raise ValueError(f"Item {item_id} not found")

        target_loc_id = storage_location_id
        if target_loc_id is None and summary.stocks:
            target_loc_id = summary.stocks[0][1].id
        if target_loc_id is None:
            locs = await InventoryService.list_locations(session)
            if locs and locs[0].id is not None:
                target_loc_id = locs[0].id
            else:
                default_loc = await InventoryService.create_location(session, name="Inbox Bin")
                target_loc_id = default_loc.id

        assert target_loc_id is not None
        await InventoryService.adjust_stock(
            session,
            item_id=item_id,
            storage_location_id=target_loc_id,
            user_id=user_id,
            delta=abs(float(quantity)),
            reason=TransactionReason.RESTOCK,
            note=note or "Restock received",
        )
        item = await session.get(Item, item_id)
        assert item is not None
        refreshed = await InventoryService.get_item_summary(session, item_id)
        if refreshed and refreshed.total_quantity > item.min_quantity:
            item.restock_status = RestockStatus.OK
            item.updated_at = utcnow()
            await session.commit()
            await session.refresh(item)
        try:
            from app.services.integrations.home_assistant_service import HomeAssistantService
            from app.services.settings_service import SettingsService

            ha_cfg = await SettingsService.get_effective_ha_config(session)
            HomeAssistantService.schedule_event_from_cfg(
                ha_cfg,
                "restock",
                {
                    "item_id": item.id,
                    "item_code": item.code or "",
                    "item_name": item.name,
                    "restock_status": item.restock_status.value,
                    "received_quantity": abs(float(quantity)),
                },
            )
        except Exception:
            pass
        return item

    @classmethod
    async def export_csv(cls, session: AsyncSession) -> str:
        entries = await cls.list_restock_items(session)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "code",
                "name",
                "mpn",
                "manufacturer",
                "value",
                "footprint",
                "current_quantity",
                "min_quantity",
                "suggested_order_qty",
                "unit",
                "restock_status",
                "restock_note",
                "primary_location",
            ]
        )
        for entry in entries:
            it = entry.summary.item
            attrs = it.attributes or {}
            writer.writerow(
                [
                    it.code or "",
                    it.name,
                    attrs.get("mpn", ""),
                    attrs.get("manufacturer", ""),
                    attrs.get("value", ""),
                    attrs.get("footprint", ""),
                    entry.summary.total_quantity,
                    it.min_quantity,
                    entry.shortage,
                    it.unit,
                    it.restock_status.value,
                    it.restock_note or "",
                    entry.primary_location.name if entry.primary_location else "",
                ]
            )
        return buf.getvalue()
