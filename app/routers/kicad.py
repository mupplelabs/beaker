"""Read-only KiCad v8/v9 HTTP Library REST API endpoints (`/api/integrations/kicad/v1/*`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.services.kicad_httplib_service import KiCadHttpLibService
from app.services.settings_service import SettingsService

router = APIRouter(prefix="/api/integrations/kicad", tags=["kicad"])


async def _ensure_electronics_enabled(session: AsyncSession) -> None:
    if not await SettingsService.is_plugin_enabled(session, "electronics"):
        raise HTTPException(status_code=403, detail="Electronics plugin is disabled.")


@router.get("/v1")
@router.get("/v1/")
async def kicad_httplib_root(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    await _ensure_electronics_enabled(session)
    cfg = await SettingsService.get_effective_kicad_config(session)
    KiCadHttpLibService.enforce_access(request, cfg)
    return {"categories": "", "parts": ""}


@router.get("/v1/categories.json")
async def kicad_httplib_categories(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, str]]:
    await _ensure_electronics_enabled(session)
    cfg = await SettingsService.get_effective_kicad_config(session)
    KiCadHttpLibService.enforce_access(request, cfg)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    return await KiCadHttpLibService.list_categories(
        session,
        locale=kiosk_cfg.kiosk_default_locale,
    )


@router.get("/v1/parts/category/{category_id}.json")
async def kicad_httplib_parts_by_category(
    category_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, str]]:
    await _ensure_electronics_enabled(session)
    cfg = await SettingsService.get_effective_kicad_config(session)
    KiCadHttpLibService.enforce_access(request, cfg)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    return await KiCadHttpLibService.list_parts_in_category(
        session,
        category_id,
        locale=kiosk_cfg.kiosk_default_locale,
    )


@router.get("/v1/parts/{part_id}.json")
async def kicad_httplib_part_detail(
    part_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    await _ensure_electronics_enabled(session)
    cfg = await SettingsService.get_effective_kicad_config(session)
    KiCadHttpLibService.enforce_access(request, cfg)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    base_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
    detail = await KiCadHttpLibService.get_part_detail(
        session,
        part_id,
        base_origin=base_origin,
        locale=kiosk_cfg.kiosk_default_locale,
    )
    if detail is None:
        raise HTTPException(status_code=404, detail=f"KiCad part '{part_id}' not found.")
    return detail
