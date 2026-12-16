from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.models import Item, User


async def get_context(user: Any, context: Any) -> dict[str, Any]:
    rows = (
        await context.session.execute(
            select(Item, User)
            .join(User, User.id == Item.lent_to_user_id)
            .where(Item.plugin_type == "literature", Item.lent_to_user_id.is_not(None))
            .order_by(Item.updated_at.desc())
        )
    ).all()
    return {
        "loans_count": len(rows),
        "loans": [{"item": it, "borrower": b} for it, b in rows[:5]],
    }
