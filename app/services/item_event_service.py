from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import (
    ItemEvent,
    StockTransaction,
    StorageLocation,
    User,
    to_utc_iso,
    utcnow,
)


class ItemEventError(ValueError):
    """Raised when an item lifecycle event cannot be recorded."""


class ItemEventService:
    """Domain-agnostic lifecycle and timeline event service for inventory items (#67)."""

    VALID_EVENT_TYPES: tuple[str, ...] = (
        "created",
        "updated",
        "stock",
        "location",
        "lending",
        "maintenance",
        "calibration",
        "status",
        "note",
    )

    MANUAL_EVENT_TYPES: tuple[str, ...] = (
        "maintenance",
        "calibration",
        "status",
        "note",
    )

    @classmethod
    async def record_event(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        event_type: str,
        summary: str,
        actor_user_id: int | None = None,
        details: dict[str, Any] | None = None,
        commit: bool = False,
    ) -> ItemEvent:
        clean_type = (event_type or "").strip().lower()
        if clean_type not in cls.VALID_EVENT_TYPES:
            raise ItemEventError(f"Unsupported event_type '{event_type}'")
        clean_summary = (summary or "").strip()
        if not clean_summary:
            raise ItemEventError("Event summary must not be empty")

        event = ItemEvent(
            item_id=item_id,
            actor_user_id=actor_user_id if (actor_user_id and actor_user_id > 0) else None,
            event_type=clean_type,
            summary=clean_summary[:255],
            details=dict(details or {}),
            created_at=utcnow(),
        )
        session.add(event)
        if commit:
            await session.commit()
            await session.refresh(event)
        return event

    @classmethod
    async def list_timeline(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        event_type: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clean_filter = (event_type or "").strip().lower() or None
        stmt = (
            select(ItemEvent, User)
            .outerjoin(User, ItemEvent.actor_user_id == User.id)
            .where(ItemEvent.item_id == item_id)
            .order_by(ItemEvent.created_at.desc(), ItemEvent.id.desc())
            .limit(max(1, limit))
        )
        if clean_filter:
            stmt = stmt.where(ItemEvent.event_type == clean_filter)

        rows = (await session.execute(stmt)).all()
        recorded_tx_ids: set[int] = set()
        timeline: list[dict[str, Any]] = []

        for ev, usr in rows:
            ev_details = dict(ev.details or {})
            tx_id = ev_details.get("tx_id")
            if isinstance(tx_id, int):
                recorded_tx_ids.add(tx_id)
            timeline.append(
                {
                    "id": f"ev-{ev.id}",
                    "event_type": ev.event_type,
                    "summary": ev.summary,
                    "details": ev_details,
                    "actor_name": usr.display_name if usr else None,
                    "actor_user_id": ev.actor_user_id,
                    "created_at": ev.created_at,
                    "created_at_iso": to_utc_iso(ev.created_at),
                    "source": "event",
                }
            )

        # Include legacy StockTransaction rows not yet mirrored in ItemEvent
        if clean_filter in (None, "stock"):
            tx_stmt = (
                select(StockTransaction, StorageLocation, User)
                .join(StorageLocation, StockTransaction.storage_location_id == StorageLocation.id)
                .outerjoin(User, StockTransaction.user_id == User.id)
                .where(StockTransaction.item_id == item_id)
                .order_by(StockTransaction.timestamp.desc(), StockTransaction.id.desc())
                .limit(max(1, limit))
            )
            tx_rows = (await session.execute(tx_stmt)).all()
            for tx, loc, usr in tx_rows:
                if tx.id in recorded_tx_ids:
                    continue
                delta_str = f"{'+' if tx.delta > 0 else ''}{tx.delta:g}"
                summary = f"{loc.name} · {tx.reason.value} ({delta_str})"
                if tx.note:
                    summary = f"{summary} — {tx.note}"
                timeline.append(
                    {
                        "id": f"tx-{tx.id}",
                        "event_type": "stock",
                        "summary": summary[:255],
                        "details": {
                            "tx_id": tx.id,
                            "location": loc.name,
                            "delta": tx.delta,
                            "reason": tx.reason.value,
                            "note": tx.note,
                        },
                        "actor_name": usr.display_name if usr else None,
                        "actor_user_id": tx.user_id,
                        "created_at": tx.timestamp,
                        "created_at_iso": to_utc_iso(tx.timestamp),
                        "source": "stock_tx",
                    }
                )

        timeline.sort(
            key=lambda row: row["created_at"] or datetime.min,
            reverse=True,
        )
        return timeline[: max(1, limit)]
