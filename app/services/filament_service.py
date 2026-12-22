from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Item, ItemStock, RestockStatus, TransactionReason
from app.models.entities import utcnow
from app.services.inventory_service import InventoryService
from plugins.filament.schema import apply_consumption, compute_net_weight


class FilamentService:
    """Spool weight logic. Stock quantity (unit `g`) is the source of truth for the net weight."""

    @staticmethod
    async def _current_net(session: AsyncSession, item: Item) -> tuple[float, int | None]:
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
    async def _set_net(
        cls,
        session: AsyncSession,
        item: Item,
        *,
        new_net: float,
        user_id: int,
        reason: TransactionReason,
        gross: float | None,
        note: str,
    ) -> float:
        current, loc_id = await cls._current_net(session, item)
        delta = round(new_net - current, 1)
        if loc_id is not None:
            await InventoryService.adjust_stock(
                session,
                item_id=item.id,
                storage_location_id=loc_id,
                user_id=user_id,
                delta=delta,
                reason=reason,
                note=note,
            )
        else:
            await InventoryService.adjust_unassigned_stock(session, item_id=item.id, delta=delta)
        await session.refresh(item)
        attrs = dict(item.attributes or {})
        attrs["net_weight_g"] = new_net
        attrs["weight_confirmed"] = True
        tare = attrs.get("tare_weight_g")
        if gross is not None:
            attrs["gross_weight_g"] = gross
        elif tare is not None:
            attrs["gross_weight_g"] = round(new_net + float(tare), 1)
        item.attributes = attrs
        if new_net <= float(item.min_quantity or 0.0) and item.restock_status == RestockStatus.OK:
            item.restock_status = RestockStatus.NEEDED
        item.updated_at = utcnow()
        session.add(item)
        await session.commit()
        return new_net

    @classmethod
    async def consume(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        grams: float,
        user_id: int,
        note: str | None = None,
    ) -> float:
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "filament":
            raise ValueError("Filament item not found")
        current, _ = await cls._current_net(session, item)
        clean_note = (note or "").strip()[:255] or f"filament -{grams:g} g"
        return await cls._set_net(
            session,
            item,
            new_net=apply_consumption(current, grams),
            user_id=user_id,
            reason=TransactionReason.USAGE,
            gross=None,
            note=clean_note,
        )

    @classmethod
    async def weigh(cls, session: AsyncSession, *, item_id: int, gross_g: float, user_id: int) -> float:
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "filament":
            raise ValueError("Filament item not found")
        tare = (item.attributes or {}).get("tare_weight_g")
        if tare in (None, ""):
            raise ValueError("tare_weight_g missing")
        net = compute_net_weight(gross_g, float(tare))
        return await cls._set_net(
            session,
            item,
            new_net=net,
            user_id=user_id,
            reason=TransactionReason.INVENTORY,
            gross=round(float(gross_g), 1),
            note=f"weigh gross {float(gross_g):g} g",
        )
