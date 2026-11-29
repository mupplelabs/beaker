from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import get_settings
from app.database import get_session_factory
from app.models import ExportStatus, PartLensExportQueue
from app.services.image_service import ImageService


class PartLensSyncService:
    """
    Strictly opt-in pre-annotated Active-Learning export to PartLens (SPEC.md 1 & 7.2).
    Zero imports or runtime dependency on PartLens; no-op when PARTLENS_ENABLED=false.
    """

    @staticmethod
    def build_ingest_payload(
        *,
        plugin_type: str,
        verified_by_user: str,
        item_name: str,
        category_path: list[str],
        ocr_text: str | None,
        attributes: dict[str, Any],
        bbox: list[float] | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        clean_cat = [c for c in category_path if c]
        leaf = clean_cat[-1] if clean_cat else "Component"
        safe_class = "_".join(
            part for part in f"{leaf}_{item_name}".replace("-", "_").split() if part
        )[:64]
        valid_bbox = (
            [round(float(v), 4) for v in bbox[:4]]
            if isinstance(bbox, list) and len(bbox) == 4
            else None
        )
        return {
            "source": "beaker",
            "source_version": settings.app_version,
            "plugin_type": plugin_type,
            "verified_by_user": verified_by_user,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "label": {
                "class_name": safe_class or "Electronics_Component",
                "category_path": clean_cat or ["Electronics"],
                "ocr_text": ocr_text,
                "attributes": attributes,
            },
            "bbox": valid_bbox,
        }

    @classmethod
    async def export_verified_sample(
        cls,
        *,
        item_id: int,
        image_url: str | None,
        payload: dict[str, Any],
    ) -> ExportStatus | None:
        settings = get_settings()
        if not settings.partlens_enabled:
            return None

        img_path = ImageService.resolve_upload_url(image_url)
        if img_path is None:
            return None

        endpoint = f"{settings.partlens_api_url.rstrip('/')}/api/v1/dataset/ingest-annotated"
        headers: dict[str, str] = {}
        if settings.partlens_api_key and settings.partlens_api_key.strip():
            headers["Authorization"] = f"Bearer {settings.partlens_api_key.strip()}"

        status_result = ExportStatus.PENDING
        retry_count = 0

        try:
            img_bytes = img_path.read_bytes()
            annotations_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            files = {
                "image": (img_path.name, img_bytes, "image/jpeg"),
                "annotations.json": ("annotations.json", annotations_bytes, "application/json"),
            }
            resp = await cls._post_ingest(endpoint, headers=headers, files=files)
            if 200 <= resp.status_code < 300:
                status_result = ExportStatus.SENT
            else:
                status_result = ExportStatus.PENDING
                retry_count = 1
        except Exception:
            status_result = ExportStatus.PENDING
            retry_count = 1

        session_factory = get_session_factory()
        async with session_factory() as session:
            queue_entry = PartLensExportQueue(
                item_id=item_id,
                image_path=image_url,
                payload_json=payload,
                status=status_result,
                retry_count=retry_count,
            )
            session.add(queue_entry)
            await session.commit()

        return status_result

    @staticmethod
    async def _post_ingest(
        endpoint: str,
        *,
        headers: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> httpx.Response:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
            return await client.post(endpoint, headers=headers, files=files)
