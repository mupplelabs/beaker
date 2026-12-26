from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Item, ItemRating, utcnow
from app.services.plugin_service import get_plugin_loader_service


class RatingError(ValueError):
    """Raised when a community rating operation cannot be completed."""


class RatingService:
    """Multi-user community rating service for plugins with capabilities.rating."""

    @staticmethod
    def _ensure_rating_enabled(item: Item | None) -> tuple[Item, int]:
        if item is None:
            raise RatingError("Item not found")
        loader = get_plugin_loader_service()
        if not loader.has_rating(item.plugin_type):
            raise RatingError("Community rating is not enabled for this domain")
        return item, loader.get_rating_max(item.plugin_type)

    @staticmethod
    async def rate_item(
        session: AsyncSession,
        *,
        item_id: int,
        user_id: int,
        score: int,
    ) -> dict[str, Any]:
        """Submit, update, or clear (score=0) the current user's rating for an item."""
        item, max_score = RatingService._ensure_rating_enabled(
            await session.get(Item, item_id)
        )
        if score < 0 or score > max_score:
            raise RatingError(f"Rating score must be between 0 and {max_score}")

        existing = (
            await session.execute(
                select(ItemRating).where(
                    ItemRating.item_id == item.id,
                    ItemRating.user_id == user_id,
                )
            )
        ).scalar_one_or_none()

        if score == 0:
            if existing is not None:
                await session.delete(existing)
        elif existing is None:
            session.add(
                ItemRating(
                    item_id=item.id,
                    user_id=user_id,
                    score=score,
                )
            )
        else:
            existing.score = score
            existing.updated_at = utcnow()

        await session.flush()
        return await RatingService.get_summary(
            session, item_id, user_id=user_id, max_score=max_score
        )

    @staticmethod
    async def get_summary(
        session: AsyncSession,
        item_id: int,
        *,
        user_id: int | None = None,
        max_score: int = 5,
    ) -> dict[str, Any]:
        summaries = await RatingService.get_summaries_for_items(
            session, [item_id], user_id=user_id, default_max=max_score
        )
        return summaries.get(
            item_id,
            {"avg": None, "count": 0, "user_score": None, "max": max_score},
        )

    @staticmethod
    async def get_summaries_for_items(
        session: AsyncSession,
        item_ids: Sequence[int],
        *,
        user_id: int | None = None,
        default_max: int = 5,
    ) -> dict[int, dict[str, Any]]:
        ids = [int(i) for i in item_ids if i is not None]
        if not ids:
            return {}

        agg_rows = (
            await session.execute(
                select(
                    ItemRating.item_id,
                    func.avg(ItemRating.score),
                    func.count(ItemRating.id),
                )
                .where(ItemRating.item_id.in_(ids))
                .group_by(ItemRating.item_id)
            )
        ).all()

        out: dict[int, dict[str, Any]] = {
            iid: {"avg": None, "count": 0, "user_score": None, "max": default_max}
            for iid in ids
        }
        for iid, avg_val, cnt_val in agg_rows:
            cnt = int(cnt_val or 0)
            out[int(iid)]["count"] = cnt
            out[int(iid)]["avg"] = round(float(avg_val), 1) if cnt > 0 and avg_val is not None else None

        if user_id is not None:
            user_rows = (
                await session.execute(
                    select(ItemRating.item_id, ItemRating.score).where(
                        ItemRating.item_id.in_(ids),
                        ItemRating.user_id == user_id,
                    )
                )
            ).all()
            for iid, sc in user_rows:
                out[int(iid)]["user_score"] = int(sc)

        return out
