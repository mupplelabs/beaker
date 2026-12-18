from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session_factory
from app.models import ExportStatus, Item, PartLensExportQueue
from app.services.auth_service import CurrentUserContext
from app.services.image_service import ImageService
from app.services.settings_service import SECRET_MASK, SettingsService

# PartLens Dataset API: POST {api_url}/api/dataset/sample (SaveSampleRequest),
# same wire format as the PartLens ingestion watcher.
PARTLENS_SAMPLE_ENDPOINT = "/api/dataset/sample"
# Every exported sample must land in the PartLens review queue.
PARTLENS_REVIEW_TAG = "needs-review"
PARTLENS_SOURCE_TAG = "beaker-import"

_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


@dataclass
class PartLensConnectionTestOutcome:
    ok: bool
    endpoint: str
    status_code: int | None
    latency_ms: int
    message: str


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

    @staticmethod
    def build_save_sample_body(*, payload: dict[str, Any], image_bytes: bytes, image_path: Path | None = None) -> dict[str, Any]:
        """
        Translates the internal ingest payload into a PartLens `SaveSampleRequest`
        (POST /api/dataset/sample) — the same JSON wire format used by the PartLens
        ingestion watcher: base64 data-URI image, normalized boxes and tags.
        Beaker metadata is mapped as follows:
          * label.class_name        -> boxes[].label
          * label.ocr_text          -> boxes[].part_marking
          * attributes.footprint    -> boxes[].footprint
          * verified_by_user        -> "verified-by:<user>" tag
        The sample is always tagged `needs-review` so it surfaces in PartLens'
        review queue instead of being treated as pre-approved training data.
        """
        label = payload.get("label") if isinstance(payload.get("label"), dict) else {}
        attributes = label.get("attributes") if isinstance(label.get("attributes"), dict) else {}
        class_name = str(label.get("class_name") or "other")
        ocr_text = str(label.get("ocr_text") or "").strip() or None
        bbox = payload.get("bbox")

        boxes: list[dict[str, Any]] = []
        if isinstance(bbox, list) and len(bbox) == 4:
            # Beaker stores bboxes normalized as [ymin, xmin, ymax, xmax] (0.0 - 1.0).
            ymin, xmin, ymax, xmax = (round(float(v), 4) for v in bbox)
            boxes.append(
                {
                    "label": class_name,
                    "xmin": xmin,
                    "ymin": ymin,
                    "xmax": xmax,
                    "ymax": ymax,
                    "confidence": 1.0,
                    "part_marking": ocr_text,
                    "footprint": str(attributes.get("footprint") or "").strip() or None,
                }
            )

        tags = [PARTLENS_REVIEW_TAG, PARTLENS_SOURCE_TAG]
        verified_by = str(payload.get("verified_by_user") or "").strip()
        if verified_by:
            tags.append(f"verified-by:{verified_by}")

        media_type = "image/jpeg"
        if image_path is not None:
            media_type = _MEDIA_TYPES.get(image_path.suffix.lower(), "image/jpeg")
        image_b64 = base64.b64encode(image_bytes).decode("utf-8")

        return {
            "image_base64": f"data:{media_type};base64,{image_b64}",
            "boxes": boxes,
            "split": "train",
            "tags": tags,
        }

    @staticmethod
    def _sample_endpoint(api_url: str) -> str:
        return f"{api_url.rstrip('/')}{PARTLENS_SAMPLE_ENDPOINT}"

    @classmethod
    async def export_verified_sample(
        cls,
        *,
        item_id: int,
        image_url: str | None,
        payload: dict[str, Any],
    ) -> ExportStatus | None:
        session_factory = get_session_factory()
        async with session_factory() as cfg_session:
            eff_cfg = await SettingsService.get_effective_partlens_config(cfg_session)

        if not eff_cfg.enabled:
            return None

        img_path = ImageService.resolve_upload_url(image_url)
        if img_path is None:
            return None

        endpoint = cls._sample_endpoint(eff_cfg.api_url)
        headers: dict[str, str] = {}
        if eff_cfg.api_key and eff_cfg.api_key.strip():
            headers["Authorization"] = f"Bearer {eff_cfg.api_key.strip()}"

        status_result = ExportStatus.PENDING
        retry_count = 0

        try:
            img_bytes = img_path.read_bytes()
            body = cls.build_save_sample_body(
                payload=payload, image_bytes=img_bytes, image_path=img_path
            )
            resp = await cls._post_sample(
                endpoint, headers=headers, body=body, verify=eff_cfg.verify_ssl
            )
            if 200 <= resp.status_code < 300:
                status_result = ExportStatus.SENT
            else:
                status_result = ExportStatus.PENDING
                retry_count = 1
        except Exception:
            status_result = ExportStatus.PENDING
            retry_count = 1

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

    @classmethod
    async def test_connection(
        cls,
        session: AsyncSession,
        *,
        api_url: str | None = None,
        api_key: str | None = None,
    ) -> PartLensConnectionTestOutcome:
        eff = await SettingsService.get_effective_partlens_config(session)
        target_base = ((api_url or "").strip() or eff.api_url or "http://partlens:8000").rstrip("/")
        if api_key is None or api_key.strip() == "":
            resolved_key = eff.api_key if eff.has_secret_key else ""
        elif api_key.strip() == SECRET_MASK:
            resolved_key = eff.api_key
        else:
            resolved_key = api_key.strip()

        headers: dict[str, str] = {}
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"

        endpoint = f"{target_base}/api/health"
        started = time.perf_counter()
        try:
            resp = await cls._get_health(endpoint, headers=headers, verify=eff.verify_ssl)
            latency_ms = max(1, int(round((time.perf_counter() - started) * 1000)))
            if 200 <= resp.status_code < 300:
                return PartLensConnectionTestOutcome(
                    ok=True,
                    endpoint=endpoint,
                    status_code=resp.status_code,
                    latency_ms=latency_ms,
                    message=f"PartLens reachable ({resp.status_code} OK · {latency_ms} ms)",
                )
            return PartLensConnectionTestOutcome(
                ok=False,
                endpoint=endpoint,
                status_code=resp.status_code,
                latency_ms=latency_ms,
                message=f"PartLens returned HTTP {resp.status_code}",
            )
        except Exception as exc:
            latency_ms = max(1, int(round((time.perf_counter() - started) * 1000)))
            return PartLensConnectionTestOutcome(
                ok=False,
                endpoint=endpoint,
                status_code=None,
                latency_ms=latency_ms,
                message=f"Connection failed: {exc}",
            )

    @staticmethod
    def _entry_belongs_to_user(
        entry: PartLensExportQueue,
        item: Item | None,
        current_user: CurrentUserContext,
    ) -> bool:
        if current_user.has_permission("system:admin"):
            return True
        payload = entry.payload_json or {}
        verified_by = str(payload.get("verified_by_user") or "").strip().lower()
        if verified_by and verified_by == current_user.username.lower():
            return True
        if item is not None and item.created_by_user_id and item.created_by_user_id == current_user.id:
            return True
        return False

    @classmethod
    async def get_queue_snapshot(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        limit: int = 50,
    ) -> dict[str, Any]:
        stmt = (
            select(PartLensExportQueue, Item)
            .outerjoin(Item, PartLensExportQueue.item_id == Item.id)
            .order_by(PartLensExportQueue.created_at.desc(), PartLensExportQueue.id.desc())
        )
        rows = (await session.execute(stmt)).all()

        counts = {"pending": 0, "sent": 0, "failed": 0, "total": 0}
        entries: list[dict[str, Any]] = []
        for q_row, item in rows:
            if not cls._entry_belongs_to_user(q_row, item, current_user):
                continue
            status_val = (
                q_row.status.value
                if isinstance(q_row.status, ExportStatus)
                else str(q_row.status or "pending").lower()
            )
            if status_val in counts:
                counts[status_val] += 1
            counts["total"] += 1

            if len(entries) < limit:
                payload = q_row.payload_json or {}
                label = payload.get("label") if isinstance(payload.get("label"), dict) else {}
                cat_path = label.get("category_path") or []
                entries.append(
                    {
                        "id": q_row.id,
                        "item_id": q_row.item_id,
                        "item_name": item.name if item is not None else str(label.get("class_name") or f"Item #{q_row.item_id}"),
                        "plugin_type": str(payload.get("plugin_type") or (item.plugin_type if item else "electronics")),
                        "verified_by_user": str(payload.get("verified_by_user") or "system"),
                        "category_path": " › ".join(str(c) for c in cat_path) if isinstance(cat_path, list) else "",
                        "status": status_val,
                        "retry_count": int(q_row.retry_count or 0),
                        "image_path": q_row.image_path,
                        "created_at": q_row.created_at.strftime("%Y-%m-%d %H:%M:%S") if q_row.created_at else "",
                    }
                )

        return {
            "scope": "all" if current_user.has_permission("system:admin") else "own",
            "counts": counts,
            "retryable_count": counts["pending"] + counts["failed"],
            "entries": entries,
        }

    @classmethod
    async def retry_exports(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        entry_id: int | None = None,
    ) -> dict[str, int]:
        eff_cfg = await SettingsService.get_effective_partlens_config(session)
        endpoint = cls._sample_endpoint(eff_cfg.api_url)
        headers: dict[str, str] = {}
        if eff_cfg.api_key and eff_cfg.api_key.strip():
            headers["Authorization"] = f"Bearer {eff_cfg.api_key.strip()}"

        stmt = (
            select(PartLensExportQueue, Item)
            .outerjoin(Item, PartLensExportQueue.item_id == Item.id)
            .order_by(PartLensExportQueue.id.asc())
        )
        if entry_id is not None:
            stmt = stmt.where(PartLensExportQueue.id == entry_id)
        else:
            stmt = stmt.where(
                PartLensExportQueue.status.in_([ExportStatus.FAILED, ExportStatus.PENDING])
            )

        rows = (await session.execute(stmt)).all()
        attempted = 0
        sent = 0
        failed = 0

        for q_row, item in rows:
            if not cls._entry_belongs_to_user(q_row, item, current_user):
                continue
            if entry_id is None and q_row.status == ExportStatus.SENT:
                continue

            attempted += 1
            img_path = ImageService.resolve_upload_url(q_row.image_path)
            if img_path is None or not img_path.exists():
                q_row.status = ExportStatus.FAILED
                q_row.retry_count = int(q_row.retry_count or 0) + 1
                failed += 1
                continue

            try:
                img_bytes = img_path.read_bytes()
                body = cls.build_save_sample_body(
                    payload=q_row.payload_json or {},
                    image_bytes=img_bytes,
                    image_path=img_path,
                )
                resp = await cls._post_sample(
                    endpoint, headers=headers, body=body, verify=eff_cfg.verify_ssl
                )
                if 200 <= resp.status_code < 300:
                    q_row.status = ExportStatus.SENT
                    sent += 1
                else:
                    q_row.status = ExportStatus.FAILED
                    q_row.retry_count = int(q_row.retry_count or 0) + 1
                    failed += 1
            except Exception:
                q_row.status = ExportStatus.FAILED
                q_row.retry_count = int(q_row.retry_count or 0) + 1
                failed += 1

        if attempted > 0:
            await session.commit()

        return {
            "attempted": attempted,
            "sent": sent,
            "failed": failed,
        }

    @staticmethod
    async def _get_health(
        endpoint: str,
        *,
        headers: dict[str, str],
        verify: bool = True,
    ) -> httpx.Response:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0), verify=verify) as client:
            return await client.get(endpoint, headers=headers)

    @staticmethod
    async def _post_sample(
        endpoint: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any],
        verify: bool = True,
    ) -> httpx.Response:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), verify=verify) as client:
            return await client.post(endpoint, headers=headers, json=body)
