from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Item, ItemStock, StockTransaction, TransactionReason, User, utcnow
from app.services.item_event_service import ItemEventService
from app.services.plugin_service import get_plugin_loader_service


class LendingError(ValueError):
    """Raised when a lending or return operation cannot be completed."""


class LendingService:
    """Domain-agnostic lending and return workflow for plugins with capabilities.lending."""

    @staticmethod
    def _ensure_lending_enabled(item: Item | None) -> Item:
        if item is None:
            raise LendingError("Item not found")
        if not get_plugin_loader_service().has_lending(item.plugin_type):
            raise LendingError("Lending is not enabled for this domain")
        return item

    @staticmethod
    async def _log(
        session: AsyncSession,
        item: Item,
        user_id: int,
        reason: TransactionReason,
        note: str,
    ) -> int | None:
        stock = (
            await session.execute(
                select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id)
            )
        ).scalars().first()
        if stock is None:  # StockTransaction requires a location; items without a shelf have no audit row
            return None
        tx = StockTransaction(
            item_id=item.id,
            storage_location_id=stock.storage_location_id,
            user_id=user_id,
            delta=0.0,
            reason=reason,
            note=note[:255],
        )
        session.add(tx)
        await session.flush()
        return tx.id

    @classmethod
    async def lend(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        borrower_id: int,
        actor_id: int,
    ) -> Item:
        item = cls._ensure_lending_enabled(await session.get(Item, item_id))
        borrower = await session.get(User, borrower_id)
        if borrower is None or not borrower.is_active:
            raise LendingError("Borrower not found")
        if item.lent_to_user_id is not None:
            raise LendingError("Item is already lent out")
        item.lent_to_user_id = borrower_id
        item.updated_at = utcnow()
        tx_id = await cls._log(
            session,
            item,
            actor_id,
            TransactionReason.USAGE,
            f"[lend] -> {borrower.display_name}",
        )
        lend_details: dict[str, object] = {
            "action": "lend",
            "borrower_id": borrower_id,
            "borrower_name": borrower.display_name,
        }
        if tx_id is not None:
            lend_details["tx_id"] = tx_id
        await ItemEventService.record_event(
            session,
            item_id=item.id,
            event_type="lending",
            summary=f"Lent to {borrower.display_name}",
            actor_user_id=actor_id,
            details=lend_details,
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def give_back(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        actor_id: int,
    ) -> Item:
        item = cls._ensure_lending_enabled(await session.get(Item, item_id))
        if item.lent_to_user_id is None:
            raise LendingError("Item is not lent out")
        borrower = await session.get(User, item.lent_to_user_id)
        name = borrower.display_name if borrower else str(item.lent_to_user_id)
        item.lent_to_user_id = None
        item.updated_at = utcnow()
        tx_id = await cls._log(
            session,
            item,
            actor_id,
            TransactionReason.INVENTORY,
            f"[return] <- {name}",
        )
        return_details: dict[str, object] = {
            "action": "return",
            "borrower_name": name,
        }
        if tx_id is not None:
            return_details["tx_id"] = tx_id
        await ItemEventService.record_event(
            session,
            item_id=item.id,
            event_type="lending",
            summary=f"Returned from {name}",
            actor_user_id=actor_id,
            details=return_details,
        )
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def notify_overdue_lendings(cls, session: AsyncSession) -> int:
        """Check lent items with an expired ``due_date`` attribute and schedule non-blocking alerts."""
        from datetime import date, datetime

        from app.services.notifications import NotificationService
        from app.services.settings_service import SettingsService

        cfg = await SettingsService.get_effective_notification_config(session)
        if not cfg.on_overdue_lending:
            return 0

        stmt = select(Item).where(Item.lent_to_user_id.is_not(None), Item.deleted_at.is_(None))
        lent_items = list((await session.execute(stmt)).scalars().all())
        if not lent_items:
            return 0

        now_dt = utcnow()
        today = now_dt.date()
        notified = 0
        for item in lent_items:
            attrs = item.attributes if isinstance(item.attributes, dict) else {}
            raw_due = str(attrs.get("due_date") or "").strip()
            if not raw_due:
                continue
            try:
                if "T" in raw_due or " " in raw_due:
                    due_dt = datetime.fromisoformat(raw_due.replace("Z", "+00:00"))
                    is_overdue = due_dt.replace(tzinfo=None) < now_dt.replace(tzinfo=None)
                else:
                    due_d = date.fromisoformat(raw_due[:10])
                    is_overdue = due_d < today
            except ValueError:
                continue
            if not is_overdue:
                continue

            borrower = await session.get(User, item.lent_to_user_id) if item.lent_to_user_id else None
            borrower_name = borrower.display_name if borrower else str(item.lent_to_user_id or "Unknown")
            recipient_email = str(attrs.get("borrower_email") or "").strip()
            if not recipient_email and borrower and getattr(borrower, "email", None):
                recipient_email = str(borrower.email).strip()
            if not recipient_email and borrower and "@" in (borrower.username or ""):
                recipient_email = borrower.username.strip()

            NotificationService.schedule_event(
                "overdue_lending",
                f"Overdue lending: {item.name}",
                f"{item.name} lent to {borrower_name} was due on {raw_due}.",
                recipient_email=recipient_email or None,
                payload={
                    "item_id": item.id,
                    "item_name": item.name,
                    "borrower_id": item.lent_to_user_id,
                    "borrower_name": borrower_name,
                    "due_date": raw_due,
                },
                cfg=cfg,
            )
            notified += 1
        return notified
