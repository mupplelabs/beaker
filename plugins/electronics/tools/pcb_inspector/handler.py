from __future__ import annotations

import base64
from typing import Any

from app.services.pcb_inspector_service import PcbInspectorService


async def execute(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    board_query = str(payload.get("board_query") or "").strip()
    image_data_url = str(payload.get("image_data_url") or "").strip()

    image_bytes: bytes | None = None
    if image_data_url.startswith("data:image/") and "," in image_data_url:
        try:
            b64_part = image_data_url.split(",", 1)[1]
            image_bytes = base64.b64decode(b64_part)
        except Exception:
            image_bytes = None

    return await PcbInspectorService.analyze_board(
        ctx.session,
        current_user=ctx.user,
        board_query=board_query,
        image_bytes=image_bytes,
        auto_save=False,
    )
