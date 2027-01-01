from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
import jinja2
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_session
from app.models import User, to_utc_iso
from app.models import (
    AiUsageLog,
    Category,
    FillLevel,
    Item,
    ItemPreviewMode,
    ItemStock,
    LocationHierarchyType,
    LocationType,
    RestockStatus,
    StorageLocation,
    TransactionReason,
    WikiPage,
    WikiTargetType,
)
from app.schemas.llm import CropAnalyzeRequest, DetectedBox, LLMCaptureResult
from app.services.llm_service import CaptureInferenceOutcome
from app.services import (
    ALL_PERMISSIONS,
    AiJobService,
    AuthError,
    AuthService,
    AvatarService,
    BackupService,
    CurrentUserContext,
    FLASH_COOKIE_NAME,
    ImageService,
    ProjectService,
    InvalidCredentialsError,
    InventoryService,
    LLMService,
    LocationHardwareService,
    LocationHasStockError,
    MCP_PERMISSION_CHOICES,
    McpClientService,
    OIDC_STATE_COOKIE_NAME,
    OIDCError,
    PINRateLimitError,
    PartLensSyncService,
    ProcessedCaptureImage,
    QrService,
    RFIDDisabledError,
    RFIDRateLimitError,
    RestockService,
    SetupAlreadyCompletedError,
    SettingsService,
    enforce_plugin_write_access,
    get_current_user,
    get_dashboard_widget_loader_service,
    get_footprint_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_theme_loader_service,
    get_tool_loader_service,
    normalize_plugin_domain,
    render_icon,
    require_any_permission,
    require_permission,
    WikiAccessService,
    WikiIndexService,
)
from app.services.rating_service import RatingService
from app.services.backup_service import IMPORTABLE_FIELDS
from app.services.i18n_service import LOCALE_COOKIE_NAME

router = APIRouter(tags=["views"])

_settings = get_settings()
templates = Jinja2Templates(directory=str(_settings.repo_root / "app" / "templates"))


def build_views_template_loader(plugins: list[Any] | None = None) -> jinja2.ChoiceLoader:
    """Build a ChoiceLoader with core templates first and plugin_slots/<domain>/ overrides."""
    core_loader = jinja2.FileSystemLoader(str(_settings.repo_root / "app" / "templates"))
    if plugins is None:
        plugins = get_plugin_loader_service().list_plugins()
    slot_loaders: dict[str, jinja2.FileSystemLoader] = {}
    for plugin in plugins:
        t_dir = getattr(plugin, "templates_dir", None)
        if t_dir is not None and t_dir.is_dir():
            slot_loaders[plugin.name] = jinja2.FileSystemLoader(str(t_dir))
    loaders: list[jinja2.BaseLoader] = [core_loader]
    if slot_loaders:
        loaders.append(jinja2.PrefixLoader({"plugin_slots": jinja2.PrefixLoader(slot_loaders)}))
    return jinja2.ChoiceLoader(loaders)


def refresh_plugin_template_loader(plugins: list[Any] | None = None) -> None:
    """Refresh the Jinja2 ChoiceLoader for plugin template slots and clear template cache."""
    templates.env.loader = build_views_template_loader(plugins)
    if templates.env.cache is not None:
        templates.env.cache.clear()


refresh_plugin_template_loader()


def _format_qty(val: float | int | None) -> str:
    if val is None:
        return "0"
    f = float(val)
    if f.is_integer():
        return str(int(f))
    return f"{f:.2f}".rstrip("0").rstrip(".")


def _new_guru_code() -> str:
    h = uuid.uuid4().hex.upper()
    return f"{h[:8]}.{h[8:16]}"


@jinja2.pass_context
def _jinja_can(ctx: Any, permission: str) -> bool:
    cu = ctx.get("current_user")
    if cu is None:
        return False
    if hasattr(cu, "has_permission"):
        return bool(cu.has_permission(permission))
    role = getattr(cu, "role", None)
    perms = set((getattr(role, "permissions", None) or []) if role is not None else [])
    return "system:admin" in perms or permission in perms


def _jinja_user_avatar(*args: Any, **kwargs: Any) -> Any:
    return templates.env.get_template("macros/avatar.html").module.user_avatar(*args, **kwargs)


def _serialize_picker_locations(
    locations: list[Any] | None,
    loc_crumbs: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Serialize StorageLocation models into compact JSON dicts for location_picker.html."""
    if not locations:
        return []
    crumbs = loc_crumbs or {}
    out: list[dict[str, Any]] = []
    for loc in locations:
        lid = getattr(loc, "id", None)
        if lid is None:
            continue
        ht = getattr(loc, "hierarchy_type", None)
        ht_val = ht.value if hasattr(ht, "value") else (str(ht) if ht else "cabinet")
        out.append(
            {
                "id": int(lid),
                "parent_id": int(loc.parent_id) if getattr(loc, "parent_id", None) is not None else None,
                "name": getattr(loc, "name", "") or "",
                "code": getattr(loc, "code", None) or "",
                "hierarchy_type": ht_val.lower(),
                "image_path": getattr(loc, "image_path", None) or None,
                "visual_bbox": getattr(loc, "visual_bbox", None) or None,
                "crumb": crumbs.get(int(lid), getattr(loc, "name", "") or ""),
            }
        )
    return out


templates.env.filters["qty"] = _format_qty
templates.env.filters["utc_iso"] = to_utc_iso
templates.env.globals["icon"] = render_icon
templates.env.globals["render_svg_icon"] = render_icon
templates.env.globals["new_guru_code"] = _new_guru_code
templates.env.globals["can"] = _jinja_can
templates.env.globals["avatar_user_info"] = AvatarService.extract_user_info
templates.env.globals["avatar_preset_svg"] = AvatarService.render_preset_svg
templates.env.globals["avatar_uploaded_svg"] = AvatarService.render_uploaded_svg
templates.env.globals["avatar_presets"] = AvatarService.list_presets
templates.env.globals["avatar_color_swatches"] = AvatarService.list_color_swatches
templates.env.globals["user_avatar"] = _jinja_user_avatar
templates.env.globals["serialize_picker_locations"] = _serialize_picker_locations


async def _resolve_view_locale(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
) -> str:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    return get_i18n_service().resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )


async def _base_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    active_nav: str = "dashboard",
    **extra: Any,
) -> dict[str, Any]:
    settings = get_settings()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    llm_cfg = await SettingsService.get_effective_llm_config(session)
    partlens_cfg = await SettingsService.get_effective_partlens_config(session)
    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    restock_entries = await RestockService.list_restock_items(session, locale=locale)
    total_items_q = (
        await session.execute(select(func.count(Item.id)).where(Item.deleted_at.is_(None)))
    ).scalar_one()
    domain_rows = (
        await session.execute(
            select(func.lower(Item.plugin_type), func.count(Item.id))
            .where(Item.deleted_at.is_(None))
            .group_by(func.lower(Item.plugin_type))
        )
    ).all()
    domain_counts: dict[str, int] = {
        "electronics": 0,
        "filament": 0,
        "fasteners": 0,
        "literature": 0,
    }
    for _p in get_plugin_loader_service().list_plugins():
        domain_counts.setdefault(_p.name, 0)
    for d_key, d_cnt in domain_rows:
        norm_k = (d_key or "electronics").strip().lower()
        domain_counts[norm_k] = domain_counts.get(norm_k, 0) + int(d_cnt or 0)

    total_bins_q = (await session.execute(select(func.count(StorageLocation.id)))).scalar_one()
    if WikiAccessService._is_unrestricted(current_user):
        total_wiki_q = (await session.execute(select(func.count(WikiPage.slug)))).scalar_one()
    else:
        all_wiki_rows = list((await session.execute(select(WikiPage))).scalars().all())
        total_wiki_q = len(
            await WikiAccessService.filter_readable_pages(session, all_wiki_rows, current_user)
        )
    wiki_categories_list = await WikiIndexService.list_categories(session)
    wiki_category_labels: dict[str, str] = {
        c.slug: c.display_name(locale) for c in wiki_categories_list
    }

    def _wiki_cat_label(raw_slug: str | None) -> str:
        key = (raw_slug or "").strip().lower()
        if key in wiki_category_labels:
            return wiki_category_labels[key]
        return wiki_category_labels.get("general") or t_fn("wiki.type_general")

    can_manage_wiki_categories = current_user.role.name != "guest" and current_user.has_any_permission(
        "wiki:manage_categories",
        "wiki:write",
        "system:admin",
    )
    fp_srv = get_footprint_service()
    active_ai_job = AiJobService.get_running_job_for_user(current_user.id)
    pending_review_job = None
    if active_ai_job is None:
        cand_job = await AiJobService.get_or_restore_unconsumed_job_for_user(
            session, current_user.id
        )
        if (
            cand_job is not None
            and cand_job.status == "completed"
            and cand_job.outcome is not None
            and not cand_job.consumed
        ):
            pending_review_job = cand_job
    can_access_admin = current_user.has_any_permission(
        "system:admin",
        "location:manage",
        "ai:approve_category",
        "hardware:configure",
        "user:manage",
        "role:manage",
        "dataset:contribute",
        "item:restore",
        "item:purge",
    )
    can_manage_locations = current_user.has_permission("location:manage")
    can_update_items = current_user.has_any_permission("item:update", "location:manage")
    can_delete_items = current_user.has_permission("item:delete")
    can_restore_items = current_user.has_permission("item:restore")
    can_purge_items = current_user.has_permission("item:purge")
    can_create_items = current_user.has_permission("item:create")
    can_adjust_stock = current_user.has_permission("stock:adjust")
    can_trigger_hardware = current_user.has_permission("hardware:trigger")
    can_configure_hardware = current_user.has_permission("hardware:configure")
    can_use_projects = current_user.has_permission("project:use")
    can_view_projects = current_user.has_any_permission("project:read", "project:use", "project:read_public")
    kiosk_qp = request.query_params.get("kiosk", "").strip().lower()
    if kiosk_qp in ("1", "true", "yes", "on"):
        force_kiosk_mode = True
    elif kiosk_qp in ("0", "false", "no", "off"):
        force_kiosk_mode = False
    else:
        force_kiosk_mode = kiosk_cfg.kiosk_force_touch_mode

    theme_loader = get_theme_loader_service()
    raw_user_theme = (
        (current_user.user.theme_preference or "").strip().lower()
        if (current_user.is_authenticated and current_user.username != "guest")
        else ""
    )
    resolved_user_theme = (
        raw_user_theme
        if (raw_user_theme and theme_loader.is_valid_theme_choice(raw_user_theme))
        else None
    )
    theme_ctx = theme_loader.resolve_theme_context(
        resolved_user_theme or kiosk_cfg.kiosk_default_theme,
        global_error_style=kiosk_cfg.error_banner_style,
    )

    auth_flash_message = ""
    raw_flash = request.cookies.get(FLASH_COOKIE_NAME)
    if raw_flash:
        request.state.beaker_clear_flash_cookie = True
        flash_data = AuthService.decode_flash_cookie(raw_flash)
        if flash_data and flash_data.get("type") == "forbidden":
            blocked_path = str(flash_data.get("path") or "").strip()
            auth_flash_message = (
                t_fn("auth.forbidden_redirect_toast", path=blocked_path)
                if blocked_path
                else t_fn("auth.forbidden_redirect_toast_generic")
            )

    ctx: dict[str, Any] = {
        "request": request,
        "current_user": current_user,
        "auth_flash_message": auth_flash_message,
        "locale": locale,
        "t": t_fn,
        "t_en": i18n.make_translator("en"),
        "i18n_json": json.dumps(i18n.get_client_dictionary(locale), ensure_ascii=False),
        "settings": settings,
        "kiosk_cfg": kiosk_cfg,
        "app_timezone": kiosk_cfg.system_timezone,
        "timezone_options": SettingsService.SYSTEM_TIMEZONE_OPTIONS,
        "theme_ctx": theme_ctx,
        "user_theme_preference": resolved_user_theme,
        "theme_registry_json": json.dumps(theme_ctx["theme_registry"], ensure_ascii=False),
        "custom_themes": theme_ctx["custom_themes"],
        "builtin_themes": theme_ctx["builtin_themes"],
        "llm_provider_label": llm_cfg.provider,
        "llm_model_label": llm_cfg.model,
        "llm_initial_models": LLMService.get_initial_model_options(llm_cfg.provider, llm_cfg.model),
        "auto_llm_on_empty_prescan": llm_cfg.auto_llm_on_empty_prescan,
        "force_kiosk_mode": force_kiosk_mode,
        "can": current_user.has_permission,
        "can_access_admin": can_access_admin,
        "can_manage_locations": can_manage_locations,
        "can_update_items": can_update_items,
        "can_delete_items": can_delete_items,
        "can_restore_items": can_restore_items,
        "can_purge_items": can_purge_items,
        "can_create_items": can_create_items,
        "can_adjust_stock": can_adjust_stock,
        "can_trigger_hardware": can_trigger_hardware,
        "can_configure_hardware": can_configure_hardware,
        "can_use_projects": can_use_projects,
        "can_view_projects": can_view_projects,
        "can_manage_wiki_categories": can_manage_wiki_categories,
        "wiki_categories": wiki_categories_list,
        "wiki_category_labels": wiki_category_labels,
        "wiki_cat_label": _wiki_cat_label,
        "active_nav": active_nav,
        "active_ai_job": active_ai_job,
        "ai_job_running": active_ai_job is not None,
        "pending_review_job": pending_review_job,
        "pending_review_count": pending_review_job.review_part_count if pending_review_job else 0,
        "restock_count": len(restock_entries),
        "global_item_count": int(total_items_q or 0),
        "electronics_item_count": domain_counts["electronics"],
        "domain_counts": domain_counts,
        "global_bin_count": int(total_bins_q or 0),
        "wiki_page_count": int(total_wiki_q or 0),
        "footprint_total": fp_srv.total_count,
        "footprint_images": fp_srv.image_count,
        "partlens_enabled": partlens_cfg.enabled,
        "plugin_states": plugin_states,
        "can_write_plugin": (
            lambda dom: plugin_states.get(normalize_plugin_domain(dom), True)
            and current_user.can_access_plugin(dom)
        ),
        "has_lending": lambda dom: get_plugin_loader_service().has_lending(dom),
        "has_rating": lambda dom: get_plugin_loader_service().has_rating(dom),
        "rating_max": lambda dom: get_plugin_loader_service().get_rating_max(dom),
        "has_pick_by_light": lambda dom: get_plugin_loader_service().has_pick_by_light(dom),
        "has_table_actions": lambda dom: get_plugin_loader_service().has_table_actions(
            dom,
            can_adjust=current_user.has_permission("stock:adjust"),
            can_lend=current_user.has_permission("item:lend"),
        ),
        "plugin_badge_url": lambda dom, val: get_plugin_loader_service().get_badge_url(dom, val),
        "loaded_plugins": [
            p
            for p in get_plugin_loader_service().list_plugins()
            if plugin_states.get(p.name, True)
        ],
        "domain_categories_map": await _build_domain_categories_map(session, locale=locale),
        "plugin_display_label": lambda p: _plugin_display_label(p, t_fn),
        "workbench_tools": get_tool_loader_service().build_drawer_tools_context(
            user=current_user,
            t=t_fn,
            locale=locale,
            disabled_domains=disabled_domains,
        ),
        "assistant_web_search_enabled": (
            await SettingsService.get_effective_assistant_config(session)
        ).can_web_search,
    }
    ctx.update(extra)
    return ctx


async def _render_forbidden_view(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    required_permission: str | None = None,
    detail: str | None = None,
    active_nav: str = "dashboard",
) -> HTMLResponse:
    eff_detail = detail or (
        f"Missing required permission: {required_permission}"
        if required_permission
        else "Forbidden"
    )
    accept = (request.headers.get("accept") or "").lower()
    if request.headers.get("HX-Request") == "true" or "application/json" in accept:
        raise HTTPException(status_code=403, detail=eff_detail)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav=active_nav,
        required_permission=required_permission,
        forbidden_detail=eff_detail,
    )
    return templates.TemplateResponse(
        request,
        "forbidden.html",
        ctx,
        status_code=403,
        headers={"X-Error-Detail": eff_detail},
    )


def _safe_next_url(raw_next: str | None, fallback: str = "/") -> str:
    cand = (raw_next or "").strip()
    if not cand or not cand.startswith("/") or cand.startswith("//") or cand.startswith("/\\"):
        return fallback
    parsed = urlsplit(cand)
    if parsed.scheme or parsed.netloc:
        return fallback
    return cand


def _safe_auth_next_url(raw_next: str | None, fallback: str = "/") -> str:
    safe_next = _safe_next_url(raw_next, fallback=fallback)
    if urlsplit(safe_next).path in ("/login", "/setup"):
        return fallback
    return safe_next


async def _active_user_names(session: AsyncSession) -> dict[int, str]:
    rows = (
        await session.execute(
            select(User.id, User.display_name)
            .where(User.is_active == True, User.username != "guest")  # noqa: E712
            .order_by(User.display_name)
        )
    ).all()
    return {int(uid): name for uid, name in rows}


async def _enforce_view_item_write(
    session: AsyncSession,
    current_user: CurrentUserContext,
    item_id: int,
) -> Item:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    await enforce_plugin_write_access(session, current_user, item.plugin_type)
    return item


def _location_filter_group(loc: StorageLocation) -> str:
    ht = InventoryService.coerce_hierarchy_type(loc.hierarchy_type) or LocationHierarchyType.CABINET
    if ht == LocationHierarchyType.ROOM:
        return "room"
    if ht == LocationHierarchyType.COLLECTION or loc.location_type == LocationType.COLLECTION:
        return "collection"
    if ht in (LocationHierarchyType.CABINET, LocationHierarchyType.SHELF):
        return "cabinet"
    return "bin"


async def _build_location_master_detail_data(
    session: AsyncSession,
    selected_id: int | None = None,
    *,
    require_selected: bool = False,
    locale: str = "en",
) -> dict[str, Any]:
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)

    count_rows = (
        await session.execute(
            select(ItemStock.storage_location_id, func.count(ItemStock.id)).group_by(
                ItemStock.storage_location_id
            )
        )
    ).all()
    counts_by_loc = {int(lid): int(cnt) for lid, cnt in count_rows if lid is not None}

    children_map: dict[int | None, list[StorageLocation]] = {}
    by_id: dict[int, StorageLocation] = {}
    for loc in locations:
        if loc.id is not None:
            by_id[loc.id] = loc
        children_map.setdefault(loc.parent_id, []).append(loc)
    for bucket in children_map.values():
        bucket.sort(key=lambda x: x.name.lower())

    descendant_ids_by_loc: dict[int, list[int]] = {}
    aggregate_counts_by_loc: dict[int, int] = {}
    memo_guard: set[int] = set()

    def _collect_subtree(loc_id: int) -> tuple[list[int], int]:
        if loc_id in descendant_ids_by_loc:
            return descendant_ids_by_loc[loc_id], aggregate_counts_by_loc[loc_id]
        if loc_id in memo_guard:
            return [], counts_by_loc.get(loc_id, 0)
        memo_guard.add(loc_id)
        desc: list[int] = []
        agg = counts_by_loc.get(loc_id, 0)
        for ch in children_map.get(loc_id, []):
            if ch.id is None:
                continue
            desc.append(ch.id)
            sub_desc, sub_agg = _collect_subtree(ch.id)
            desc.extend(sub_desc)
            agg += sub_agg
        descendant_ids_by_loc[loc_id] = desc
        aggregate_counts_by_loc[loc_id] = agg
        return desc, agg

    for lid in by_id:
        _collect_subtree(lid)

    tree_nodes: list[dict[str, Any]] = []
    tree_nodes_client: list[dict[str, Any]] = []
    visited: set[int] = set()

    def _walk(parent_id: int | None, depth: int, ancestors: list[int]) -> None:
        for node in children_map.get(parent_id, []):
            if node.id is None or node.id in visited:
                continue
            visited.add(node.id)
            kids = children_map.get(node.id, [])
            ht = InventoryService.coerce_hierarchy_type(node.hierarchy_type) or LocationHierarchyType.CABINET
            fgroup = _location_filter_group(node)
            crumb_str = loc_crumbs.get(node.id, node.name)
            search_hay = f"{node.name} {node.code or ''} {node.description or ''} {crumb_str}".lower()
            desc_ids = descendant_ids_by_loc.get(node.id, [])
            agg_cnt = aggregate_counts_by_loc.get(node.id, counts_by_loc.get(node.id, 0))
            tree_nodes.append(
                {
                    "loc": node,
                    "id": node.id,
                    "parent_id": node.parent_id,
                    "ancestor_ids": list(ancestors),
                    "descendant_ids": desc_ids,
                    "depth": depth,
                    "has_children": bool(kids),
                    "child_count": len(kids),
                    "direct_item_count": counts_by_loc.get(node.id, 0),
                    "item_count": agg_cnt,
                    "hierarchy_type": ht.value,
                    "custom_type_label": node.custom_type_label,
                    "filter_group": fgroup,
                    "breadcrumb": crumb_str,
                    "search_text": search_hay,
                }
            )
            tree_nodes_client.append(
                {
                    "id": node.id,
                    "parent_id": node.parent_id,
                    "ancestors": list(ancestors),
                    "descendants": desc_ids,
                    "group": fgroup,
                    "htype": ht.value,
                    "q": search_hay,
                }
            )
            _walk(node.id, depth + 1, [*ancestors, node.id])

    _walk(None, 0, [])
    # Include any orphaned nodes defensively
    for loc in locations:
        if loc.id is not None and loc.id not in visited:
            ht = InventoryService.coerce_hierarchy_type(loc.hierarchy_type) or LocationHierarchyType.CABINET
            fgroup = _location_filter_group(loc)
            crumb_str = loc_crumbs.get(loc.id, loc.name)
            search_hay = f"{loc.name} {loc.code or ''} {loc.description or ''} {crumb_str}".lower()
            agg_cnt = aggregate_counts_by_loc.get(loc.id, counts_by_loc.get(loc.id, 0))
            tree_nodes.append(
                {
                    "loc": loc,
                    "id": loc.id,
                    "parent_id": None,
                    "ancestor_ids": [],
                    "descendant_ids": [],
                    "depth": 0,
                    "has_children": False,
                    "child_count": 0,
                    "direct_item_count": counts_by_loc.get(loc.id, 0),
                    "item_count": agg_cnt,
                    "hierarchy_type": ht.value,
                    "custom_type_label": node.custom_type_label,
                    "filter_group": fgroup,
                    "breadcrumb": crumb_str,
                    "search_text": search_hay,
                }
            )
            tree_nodes_client.append(
                {
                    "id": loc.id,
                    "parent_id": None,
                    "ancestors": [],
                    "descendants": [],
                    "group": fgroup,
                    "htype": ht.value,
                    "q": search_hay,
                }
            )

    selected_loc: StorageLocation | None = None
    if selected_id is not None:
        selected_loc = by_id.get(selected_id)
        if selected_loc is None and require_selected:
            raise HTTPException(status_code=404, detail="Storage location not found")
    if selected_loc is None and tree_nodes and not require_selected:
        selected_loc = tree_nodes[0]["loc"]

    selected_ancestor_ids: list[int] = []
    if selected_loc is not None and selected_loc.id is not None:
        curr_p = selected_loc.parent_id
        seen_anc: set[int] = set()
        while curr_p is not None and curr_p in by_id and curr_p not in seen_anc:
            seen_anc.add(curr_p)
            selected_ancestor_ids.append(curr_p)
            curr_p = by_id[curr_p].parent_id
        selected_ancestor_ids.reverse()

    child_locs: list[StorageLocation] = []
    stock_rows: list[Any] = []
    direct_stock_rows: list[Any] = []
    qr_svg = ""
    recent_tx: list[Any] = []
    breadcrumb = ""
    excluded_parent_ids: set[int] = set()
    total_stock_qty = 0.0
    direct_stock_qty = 0.0
    selected_ht = "cabinet"
    is_container = False
    can_generate_grid = False
    selected_spotlight: dict[str, Any] | None = None
    cabinet_child_boxes: list[dict[str, Any]] = []
    child_qr_previews: dict[int, str] = {}
    valid_parent_candidates: list[StorageLocation] = []
    parent_allows_root = True

    if selected_loc is not None and selected_loc.id is not None:
        sid = selected_loc.id
        sel_ht_enum = InventoryService.coerce_hierarchy_type(selected_loc.hierarchy_type) or LocationHierarchyType.CABINET
        selected_ht = sel_ht_enum.value
        breadcrumb = loc_crumbs.get(sid, selected_loc.name)
        child_locs = children_map.get(sid, [])
        is_container = (
            sel_ht_enum
            in (
                LocationHierarchyType.ROOM,
                LocationHierarchyType.CABINET,
                LocationHierarchyType.SHELF,
                LocationHierarchyType.DRAWER,
                LocationHierarchyType.COLLECTION,
            )
            or selected_loc.location_type == LocationType.COLLECTION
            or bool(child_locs)
            or bool(selected_loc.image_path)
        )
        can_generate_grid = True

        stock_rows = await InventoryService.get_location_stocks(
            session,
            sid,
            locale=locale,
            include_descendants=True,
        )
        direct_stock_rows = [r for r in stock_rows if r.location.id == sid]
        total_stock_qty = sum(float(r.stock.quantity or 0.0) for r in stock_rows)
        direct_stock_qty = sum(float(r.stock.quantity or 0.0) for r in direct_stock_rows)
        qr_svg = QrService.generate_svg(selected_loc.code or f"BKR:LOC:{sid}", box_size=6, border=2)
        recent_tx = await InventoryService.list_recent_transactions(session, limit=8, location_id=sid)
        excluded_parent_ids = {sid} | set(descendant_ids_by_loc.get(sid, []))
        selected_spotlight = InventoryService.resolve_location_spotlight(by_id, selected_loc)

        for ch in child_locs:
            if ch.id is None:
                continue
            ch_ht = InventoryService.coerce_hierarchy_type(ch.hierarchy_type) or LocationHierarchyType.BIN
            ch_hw = ch.hardware_config or {}
            cabinet_child_boxes.append(
                {
                    "id": ch.id,
                    "name": ch.name,
                    "code": ch.code or f"BKR:LOC:{ch.id}",
                    "hierarchy_type": ch_ht.value,
                    "custom_type_label": ch.custom_type_label,
                    "visual_bbox": ch.visual_bbox,
                    "item_count": aggregate_counts_by_loc.get(ch.id, counts_by_loc.get(ch.id, 0)),
                    "pbl_mapped": bool(ch_hw.get("box") or ch_hw.get("leds")),
                    "led_color": ch_hw.get("color") or "#00e5ff",
                }
            )
            if len(child_qr_previews) < 32:
                child_qr_previews[ch.id] = QrService.generate_svg(
                    ch.code or f"BKR:LOC:{ch.id}",
                    box_size=3,
                    border=1,
                )

        valid_parent_candidates = [
            cand
            for cand in locations
            if cand.id is not None and cand.id not in excluded_parent_ids
        ]

    linkable_items: list[dict[str, Any]] = []
    if selected_loc is not None and (
        selected_loc.location_type == LocationType.COLLECTION
        or selected_ht == LocationHierarchyType.COLLECTION.value
    ):
        all_it_rows = (
            await session.execute(select(Item.id, Item.code, Item.name).order_by(Item.name))
        ).all()
        linkable_items = [
            {"id": int(r[0]), "code": r[1] or f"ITM-{r[0]}", "name": r[2]}
            for r in all_it_rows
            if r[0] is not None
        ]

    return {
        "locations": locations,
        "loc_crumbs": loc_crumbs,
        "counts_by_loc": counts_by_loc,
        "aggregate_counts_by_loc": aggregate_counts_by_loc,
        "tree_nodes": tree_nodes,
        "tree_nodes_client": tree_nodes_client,
        "selected_ancestor_ids": selected_ancestor_ids,
        "location": selected_loc,
        "selected_location_id": selected_loc.id if selected_loc else None,
        "selected_hierarchy_type": selected_ht,
        "is_container_location": is_container,
        "can_generate_grid": can_generate_grid,
        "excluded_parent_ids": excluded_parent_ids,
        "valid_parent_candidates": valid_parent_candidates,
        "parent_allows_root": parent_allows_root,
        "total_stock_qty": total_stock_qty,
        "direct_stock_qty": direct_stock_qty,
        "direct_stock_rows": direct_stock_rows,
        "breadcrumb": breadcrumb,
        "child_locations": child_locs,
        "cabinet_child_boxes": cabinet_child_boxes,
        "child_qr_previews": child_qr_previews,
        "selected_spotlight": selected_spotlight,
        "stock_rows": stock_rows,
        "linkable_items": linkable_items,
        "qr_svg": qr_svg,
        "recent_transactions": recent_tx,
    }


async def _save_upload(upload: UploadFile | None, prefix: str = "img") -> str | None:
    if upload is None or not upload.filename:
        return None
    raw = await upload.read()
    if not raw:
        return None
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"):
        suffix = ".jpg"
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{prefix}_{uuid.uuid4().hex[:12]}{suffix}"
    dest = settings.uploads_dir / safe_name
    dest.write_bytes(raw)
    return f"/uploads/{safe_name}"


@router.get("/lang/{locale}")
async def switch_language_redirect(
    locale: str,
    next_url: str = Query(default="/", alias="next"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    i18n = get_i18n_service()
    normalized = i18n.normalize_locale(locale) or "en"
    await AuthService.persist_user_locale(session, current_user, normalized)
    target = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"
    resp = RedirectResponse(url=target, status_code=303)
    resp.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=normalized,
        max_age=60 * 60 * 24 * 365,
        path="/",
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/omni-search", response_class=HTMLResponse)
async def omni_search_htmx(
    request: Request,
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    clean_q = q.strip()
    matched_locations: list[StorageLocation] = []
    matched_items: list[Any] = []
    loc_crumbs: dict[int, str] = {}
    loc_spotlights: dict[int, dict[str, Any]] = {}
    item_spotlights: dict[int, dict[str, Any]] = {}
    parsed_q = InventoryService.parse_search_query(clean_q)
    target_domain = (
        parsed_q.type_filters[0]
        if parsed_q.type_filters and parsed_q.type_filters[0] in _get_valid_inventory_domains()
        else "electronics"
    )

    if clean_q:
        all_locs = await InventoryService.list_locations(session)
        by_loc_id = {loc.id: loc for loc in all_locs if loc.id is not None}
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        ql = clean_q.lower()
        for loc in all_locs:
            assert loc.id is not None
            if parsed_q.loc_ids and loc.id in parsed_q.loc_ids:
                matched_locations.append(loc)
                continue
            if parsed_q.loc_terms:
                hay_loc = f"{loc.name} {loc.code or ''} {loc_crumbs.get(loc.id, '')}".lower()
                if all(lt in hay_loc for lt in parsed_q.loc_terms):
                    matched_locations.append(loc)
                continue
            if not parsed_q.class_filters and not parsed_q.type_filters:
                hay = f"{loc.name} {loc.code or ''} {loc.description or ''} {loc_crumbs.get(loc.id, '')}".lower()
                if ql in hay or (parsed_q.free_terms and all(ft in hay for ft in parsed_q.free_terms)):
                    matched_locations.append(loc)
            if len(matched_locations) >= 6:
                break
        matched_locations = matched_locations[:6]
        for mloc in matched_locations:
            if mloc.id is not None:
                sp = InventoryService.resolve_location_spotlight(by_loc_id, mloc)
                if sp is not None:
                    loc_spotlights[mloc.id] = sp
        locale = await _resolve_view_locale(request, session, current_user)
        matched_items = (await InventoryService.search_items(session, query=clean_q, locale=locale))[:8]
        for s_it in matched_items:
            if s_it.item.id is not None and s_it.stocks:
                p_loc_obj = by_loc_id.get(s_it.stocks[0][1].id or 0) or s_it.stocks[0][1]
                sp_it = InventoryService.resolve_location_spotlight(
                    by_loc_id,
                    p_loc_obj,
                    item_id=s_it.item.id,
                )
                if sp_it is not None:
                    item_spotlights[s_it.item.id] = sp_it
        matched_wiki = await WikiIndexService.search_knowledge(
            session,
            clean_q,
            limit=5,
            current_user=current_user,
        )
        from app.services.help_service import HelpService

        matched_help = await HelpService.search_guides(
            session,
            clean_q,
            locale=locale,
            limit=3,
        )
    else:
        matched_wiki = []
        matched_help = []

    ctx = await _base_context(
        request,
        session,
        current_user,
        q=clean_q,
        target_domain=target_domain,
        matched_locations=matched_locations,
        matched_items=matched_items,
        matched_wiki=matched_wiki,
        matched_help=matched_help,
        loc_crumbs=loc_crumbs,
        loc_spotlights=loc_spotlights,
        item_spotlights=item_spotlights,
    )
    return templates.TemplateResponse(request, "partials/omni_search_results.html", ctx)


@router.get("/", response_class=HTMLResponse)
async def kiosk_dashboard(
    request: Request,
    q: str = Query(default=""),
    category_id: str = Query(default=""),
    location_id: str = Query(default=""),
    batch_created: int | None = Query(default=None),
    customize: str = Query(default=""),
    layout_saved: int = Query(default=0),
    layout_reset: int = Query(default=0),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(location_id) if location_id.strip().isdigit() else None

    # Allow scanning BKR:LOC:<id> or BKR:ITEM:<id> directly into the search bar
    if q.strip().upper().startswith("BKR:"):
        parsed = QrService.parse_code(q)
        if parsed.kind == "location" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/locations/{parsed.entity_id}", status_code=303)
        if parsed.kind == "item" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/items/{parsed.entity_id}", status_code=303)

    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    items = await InventoryService.search_items(
        session,
        query=q,
        category_id=cat_int,
        location_id=loc_int,
        locale=locale,
    )
    if not q.strip() and cat_int is None and loc_int is None:
        recent_quota = min(5, max(3, int(batch_created or 0)))
        max_rows = 5
        recent_slice = items[:recent_quota]
        seen_ids = {s.item.id for s in recent_slice if s.item.id is not None}
        low_stock_rest = [
            s for s in items if s.is_low_stock and s.item.id not in seen_ids
        ]
        seen_ids.update(s.item.id for s in low_stock_rest if s.item.id is not None)
        other_rest = [s for s in items if s.item.id not in seen_ids]
        dashboard_items = (recent_slice + low_stock_rest + other_rest)[:max_rows]
    else:
        dashboard_items = items[:5]

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session, locale=locale)
    literature_cat_paths = await InventoryService.build_category_paths(
        session, locale=locale, plugin_type="literature"
    )
    lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
    literature_default_category_id = next(
        (c.id for c in lit_cats if (c.slug or "").strip().lower() == "literature"),
        None,
    )
    restock_entries = await RestockService.list_restock_items(session, locale=locale)
    ai_total_tokens_raw = (
        await session.execute(select(func.coalesce(func.sum(AiUsageLog.total_tokens), 0)))
    ).scalar_one()

    plugin_states = await SettingsService.get_plugin_states(session)
    disabled_domains = {k for k, v in plugin_states.items() if not v}
    widget_loader = get_dashboard_widget_loader_service()
    eff_layout, active_widgets, catalog_widgets = await widget_loader.resolve_dashboard_widgets(
        session,
        user=current_user,
        locale=locale,
        t=t_fn,
        disabled_domains=disabled_domains,
    )
    pinned_ids = set(eff_layout.get("pinned_tool_ids") or [])
    all_drawer_tools = get_tool_loader_service().build_drawer_tools_context(
        user=current_user,
        t=t_fn,
        locale=locale,
        disabled_domains=disabled_domains,
    )
    pinned_workbench_tools = [dt for dt in all_drawer_tools if dt["id"] in pinned_ids]
    can_customize_dash = current_user.role.name != "guest" and current_user.has_permission("item:read")
    customize_open = can_customize_dash and customize.strip().lower() in ("1", "true", "yes", "on")

    from app.services.dashboard_widget_service import (
        DEFAULT_QUICK_ACTION_ITEMS,
        QUICK_ACTIONS_CATALOG,
    )

    quick_actions_catalog: list[dict[str, Any]] = []
    for qa in QUICK_ACTIONS_CATALOG:
        if qa.plugin and not plugin_states.get(qa.plugin, True):
            continue
        if qa.plugin and not current_user.can_access_plugin(qa.plugin):
            continue
        if qa.permission and not current_user.has_permission(qa.permission):
            continue
        if qa.project_access and not (
            current_user.has_permission("project:use")
            or current_user.has_permission("project:read")
            or current_user.has_permission("project:read_public")
        ):
            continue
        quick_actions_catalog.append(
            {
                "id": qa.id,
                "group": qa.group,
                "label": t_fn(qa.label_key),
                "icon": qa.icon,
                "href": qa.href,
                "plugin": qa.plugin,
                "is_primary": qa.is_primary,
                "default_enabled": qa.default_enabled,
            }
        )

    catalog_json = json.dumps(
        [
            {
                "id": cw.id,
                "kind": cw.kind,
                "domain": cw.domain,
                "name": cw.name,
                "description": cw.description,
                "visible": cw.visible,
                "span": cw.span,
                "config": cw.config,
            }
            for cw in catalog_widgets
        ],
        ensure_ascii=False,
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="dashboard",
        items=dashboard_items,
        all_filtered_count=len(items),
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        literature_cat_paths=literature_cat_paths,
        literature_default_category_id=literature_default_category_id,
        q=q,
        selected_category_id=cat_int,
        selected_location_id=loc_int,
        batch_created=batch_created,
        total_items_count=len(items),
        total_locations_count=len(locations),
        dashboard_layout=eff_layout,
        active_dashboard_widgets=active_widgets,
        active_widget_ids={w.id for w in active_widgets},
        dashboard_catalog_widgets=catalog_widgets,
        dashboard_catalog_json=catalog_json,
        quick_actions_catalog=quick_actions_catalog,
        default_quick_action_items=list(DEFAULT_QUICK_ACTION_ITEMS),
        dashboard_restock_entries=restock_entries,
        dashboard_project_tasks=await ProjectService.list_open_tasks_for_user(
            session, current_user, limit=6
        ),
        ai_total_tokens=int(ai_total_tokens_raw or 0),
        pinned_workbench_tools=pinned_workbench_tools,
        can_customize_dashboard=can_customize_dash,
        customize_open=customize_open,
        layout_saved=bool(layout_saved),
        layout_reset=bool(layout_reset),
        filament_catalog_enabled=bool(
            (await SettingsService.get_effective_filament_config(session)).openfilamentdb_enabled
        ),
    )

    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "inventory-results":
        return templates.TemplateResponse(request, "partials/dashboard_items_table.html", ctx)
    return templates.TemplateResponse(request, "dashboard.html", ctx)


async def _build_domain_categories_map(
    session: AsyncSession,
    *,
    locale: str = "en",
) -> dict[str, list[str]]:
    all_cats = await InventoryService.list_categories(session)
    full_paths = await InventoryService.build_category_paths(session, locale=locale)
    by_domain: dict[str, list[str]] = {}
    for cat in all_cats:
        if cat.id is None or cat.id not in full_paths:
            continue
        dom = (cat.plugin_type or "electronics").strip().lower() or "electronics"
        path_str = " > ".join(full_paths[cat.id])
        if path_str:
            by_domain.setdefault(dom, [])
            if path_str not in by_domain[dom]:
                by_domain[dom].append(path_str)
    for dom in by_domain:
        by_domain[dom].sort()
    return by_domain


def _get_valid_inventory_domains() -> tuple[str, ...]:
    names = tuple(p.name for p in get_plugin_loader_service().list_plugins())
    return names or ("electronics", "filament", "fasteners", "literature")


def _plugin_display_label(plugin: Any, t_fn: Any) -> str:
    if plugin.name == "filament":
        lbl = t_fn("nav.domain_filaments")
        if lbl and lbl != "nav.domain_filaments":
            return lbl
    elif plugin.name in ("electronics", "fasteners", "literature"):
        nav_key = f"nav.domain_{plugin.name}"
        lbl = t_fn(nav_key)
        if lbl and lbl != nav_key:
            return lbl
    if plugin.display_name_key:
        lbl = t_fn(plugin.display_name_key)
        if lbl and lbl != plugin.display_name_key:
            return lbl
    return plugin.display_name or plugin.name.title()


def _normalize_inventory_domain(raw_domain: str | None, fallback: str = "electronics") -> str:
    dom = (raw_domain or "").strip().lower()
    if dom == "filaments":
        dom = "filament"
    elif dom == "fastener":
        dom = "fasteners"
    return dom if dom in _get_valid_inventory_domains() else fallback


@router.get("/inventory", response_class=HTMLResponse)
@router.get("/items", response_class=HTMLResponse, include_in_schema=False)
async def inventory_master_view(
    request: Request,
    q: str = Query(default=""),
    domain: str = Query(default=""),
    plugin_type: str = Query(default=""),
    class_filter: str = Query(default="", alias="class"),
    color_group: str = Query(default=""),
    match_hex: str = Query(default=""),
    category_id: str = Query(default=""),
    location_id: str = Query(default=""),
    low_only: str = Query(default=""),
    min_rating: str = Query(default=""),
    sort: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if q.strip().upper().startswith("BKR:"):
        parsed = QrService.parse_code(q)
        if parsed.kind == "location" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/locations/{parsed.entity_id}", status_code=303)
        if parsed.kind == "item" and parsed.entity_id is not None:
            return RedirectResponse(url=f"/items/{parsed.entity_id}", status_code=303)

    parsed_q = InventoryService.parse_search_query(q)
    raw_dom = _normalize_inventory_domain(domain or plugin_type, fallback="")

    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(location_id) if location_id.strip().isdigit() else None
    only_low = low_only.strip().lower() in ("1", "true", "on", "yes")
    clean_class = (class_filter or "").strip().lower()
    clean_color_group = (color_group or "").strip().lower()
    if clean_color_group in ("", "all"):
        clean_color_group = ""

    # Strict per-item-class inventory view: never render a mixed 'all' table
    valid_domains = _get_valid_inventory_domains()
    if raw_dom in valid_domains:
        clean_domain = raw_dom
    elif parsed_q.type_filters and parsed_q.type_filters[0] in valid_domains:
        clean_domain = parsed_q.type_filters[0]
    elif cat_int is not None:
        selected_cat = await session.get(Category, cat_int)
        clean_domain = _normalize_inventory_domain(selected_cat.plugin_type if selected_cat else None)
    else:
        clean_domain = "electronics"

    locale = await _resolve_view_locale(request, session, current_user)
    plugin_loader = get_plugin_loader_service()
    t_domain = get_i18n_service().make_translator(locale)
    status_filter_cfg = plugin_loader.get_status_filter_config(clean_domain, t_domain)
    rating_filter_enabled = plugin_loader.is_rating_filter_enabled(clean_domain)
    rating_max = plugin_loader.get_rating_max(clean_domain)
    sort_options = plugin_loader.get_sort_options(clean_domain)
    default_sort = plugin_loader.get_default_sort(clean_domain)
    req_sort = (sort or "").strip().lower()
    selected_sort = req_sort if req_sort in sort_options else default_sort
    search_label = plugin_loader.get_search_label(clean_domain, t_domain)
    search_placeholder = plugin_loader.get_search_placeholder(clean_domain, t_domain)
    search_facets = plugin_loader.get_search_facets_config(clean_domain)

    clean_min_rating = (min_rating or "").strip().lower()
    if clean_min_rating and clean_min_rating != "unrated":
        try:
            r_num = float(clean_min_rating)
            if r_num <= 0 or r_num > rating_max:
                clean_min_rating = ""
        except ValueError:
            clean_min_rating = ""

    effective_min_rating = clean_min_rating
    if not effective_min_rating and plugin_loader.has_rating(clean_domain):
        if parsed_q.rating_unrated:
            effective_min_rating = "unrated"
        elif parsed_q.rating_min is not None:
            effective_min_rating = str(parsed_q.rating_min)

    items = await InventoryService.search_items(
        session,
        query=q,
        category_id=cat_int,
        location_id=loc_int,
        plugin_type=clean_domain,
        class_filter=clean_class or None,
        locale=locale,
    )
    if only_low and status_filter_cfg.get("visible", True):
        items = [
            s for s in items
            if InventoryService.matches_status_filter(s, status_filter_cfg)
        ]

    item_ratings_map = (
        await RatingService.get_summaries_for_items(
            session,
            [s.item.id for s in items if s.item.id is not None],
            user_id=current_user.id,
            default_max=rating_max,
        )
        if plugin_loader.has_rating(clean_domain)
        else {}
    )
    items = InventoryService.filter_and_sort_summaries(
        items,
        sort_by=selected_sort,
        min_rating=effective_min_rating if plugin_loader.has_rating(clean_domain) else "",
        ratings_map=item_ratings_map,
    )

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(
        session,
        locale=locale,
        plugin_type=clean_domain,
    )
    color_group_chips: list[dict[str, Any]] = []
    clean_match_hex = ""
    color_match_map: dict[int, dict[str, Any]] = {}
    if clean_domain == "filament":
        from plugins.filament.color_groups import (
            COLOR_GROUPS,
            classify_color_group,
            color_match_percent,
            delta_e_cie76,
            get_color_group_label,
            get_color_group_swatch,
        )
        from plugins.filament.schema import normalize_hex

        clean_match_hex = normalize_hex(match_hex) or ""

        group_counts: dict[str, int] = {}
        filtered_by_color: list[Any] = []
        for s in items:
            attrs = s.item.attributes or {}
            grp = classify_color_group(attrs.get("color_hex"), attrs.get("color_name"))
            if grp:
                group_counts[grp] = group_counts.get(grp, 0) + 1
            if not clean_color_group or grp == clean_color_group:
                filtered_by_color.append(s)

        if len(items) > 0 or clean_color_group:
            for grp in COLOR_GROUPS:
                cnt = group_counts.get(grp, 0)
                if cnt > 0 or grp == clean_color_group:
                    color_group_chips.append(
                        {
                            "key": grp,
                            "label": get_color_group_label(grp, locale),
                            "swatch": get_color_group_swatch(grp),
                            "count": cnt,
                        }
                    )
        if clean_color_group:
            items = filtered_by_color
        if clean_match_hex:
            de_raw_by_id: dict[int, float] = {}
            for s in items:
                if s.item.id is None:
                    continue
                attrs = s.item.attributes or {}
                de = delta_e_cie76(clean_match_hex, attrs.get("color_hex"))
                if de is not None:
                    de_raw_by_id[s.item.id] = de
                    color_match_map[s.item.id] = {
                        "delta_e": round(de, 1),
                        "percent": color_match_percent(de),
                        "is_close": de <= 12.0,
                    }
            items.sort(
                key=lambda s: (
                    (0, de_raw_by_id[s.item.id])
                    if (s.item.id is not None and s.item.id in de_raw_by_id)
                    else (1, float("inf"))
                )
            )
    else:
        clean_color_group = ""

    plugin_table_columns = plugin_loader.get_table_columns(
        clean_domain,
        t_domain,
    )

    plugin_manifest = plugin_loader.get_plugin(clean_domain)
    extra_pill_values: list[str] = []
    if plugin_manifest and plugin_manifest.quick_filters.dynamic_attribute:
        dyn_attr = plugin_manifest.quick_filters.dynamic_attribute
        dyn_rows = (
            await session.execute(
                select(Item.attributes).where(
                    Item.deleted_at.is_(None),
                    func.lower(Item.plugin_type) == clean_domain,
                )
            )
        ).scalars().all()
        for raw_attrs in dyn_rows:
            dyn_val = str((raw_attrs or {}).get(dyn_attr) or "").strip()
            if dyn_val:
                extra_pill_values.append(dyn_val)
    quick_filter_pills = plugin_loader.get_quick_filter_pills(
        clean_domain,
        t_domain,
        extra_values=extra_pill_values,
    )
    quick_filters_aria_label = plugin_loader.get_quick_filters_label(
        clean_domain,
        t_domain,
    )
    active_filament_tab = (request.query_params.get("tab") or "library").strip().lower()
    if active_filament_tab not in ("library", "ams", "queue"):
        active_filament_tab = "library"

    bambu_ams_enabled = False
    bambu_cfg = None
    bambu_ams_snapshot = None
    bambu_ams_snapshots: list[Any] = []
    ams_units: list[dict[str, Any]] = []
    ams_printers: list[str] = []
    ams_queue_rows: list[dict[str, Any]] = []
    ams_pending_events: list[Any] = []
    ams_filament_spools: list[Any] = []
    printer_names: dict[str, str] = {}
    if (
        clean_domain == "filament"
        and await SettingsService.is_plugin_enabled(session, "filament")
        and current_user.can_access_plugin("filament")
    ):
        printer_names = await SettingsService.get_bambu_printer_name_map(session)
        bambu_cfg = await SettingsService.get_effective_bambu_config(session)
        bambu_ams_enabled = bool(bambu_cfg.enabled and (bambu_cfg.host or "").strip())
        if bambu_ams_enabled:
            from app.services.integrations.ams_sync_service import AmsSyncService
            from app.services.integrations.bambu_service import BambuService

            bambu_ams_snapshots = await BambuService.get_all_ams_snapshots(
                session, include_when_disabled=False
            )
            bambu_ams_snapshot = bambu_ams_snapshots[0] if bambu_ams_snapshots else None
            ams_pending_events = await AmsSyncService.list_pending_events(session)
            ams_filament_spools = await AmsSyncService.list_filament_spools(session)
            if (
                not printer_names
                and bambu_cfg
                and bambu_cfg.printers_count == 0
                and bambu_cfg.printer_name
                and bambu_cfg.printer_name != bambu_cfg.serial
            ):
                printer_names = {(bambu_cfg.serial or "default"): bambu_cfg.printer_name}
            ams_units, ams_printers = BambuService.build_ams_units_view(
                bambu_ams_snapshots, ams_pending_events, printer_names=printer_names
            )
            ams_queue_rows = BambuService.build_ams_queue_rows(
                bambu_ams_snapshots, ams_pending_events, printer_names=printer_names
            )

    from urllib.parse import urlencode

    def _inv_url(
        *,
        q_val: str = q,
        loc_val: int | None = loc_int,
        cat_val: int | None = cat_int,
        cls_val: str = clean_class,
        low_val: bool = only_low,
        rating_val: str = clean_min_rating,
        sort_val: str = selected_sort,
        cg_val: str = clean_color_group,
        match_val: str = clean_match_hex,
    ) -> str:
        params: list[tuple[str, str]] = [("domain", clean_domain)]
        if cls_val:
            params.append(("class", cls_val))
        if cg_val:
            params.append(("color_group", cg_val))
        if match_val:
            params.append(("match_hex", match_val))
        if loc_val is not None:
            params.append(("location_id", str(loc_val)))
        if cat_val is not None:
            params.append(("category_id", str(cat_val)))
        if low_val:
            params.append(("low_only", "1"))
        if rating_val:
            params.append(("min_rating", rating_val))
        if sort_val and sort_val != default_sort:
            params.append(("sort", sort_val))
        if q_val.strip():
            params.append(("q", q_val.strip()))
        return f"/inventory?{urlencode(params)}"

    active_filter_chips: list[dict[str, str]] = []
    if loc_int is not None:
        loc_label = loc_crumbs.get(loc_int) or next(
            (loc.name for loc in locations if loc.id == loc_int),
            str(loc_int),
        )
        active_filter_chips.append(
            {
                "key": "location_id",
                "prefix": t_domain("inventory_filters.chip_location"),
                "value": loc_label,
                "remove_url": _inv_url(loc_val=None),
            }
        )
    if cat_int is not None:
        cat_parts = cat_paths.get(cat_int)
        cat_label = " › ".join(cat_parts) if cat_parts else str(cat_int)
        active_filter_chips.append(
            {
                "key": "category_id",
                "prefix": t_domain("inventory_filters.chip_category"),
                "value": cat_label,
                "remove_url": _inv_url(cat_val=None),
            }
        )
    if clean_class:
        pill_label_map = dict(quick_filter_pills)
        cls_label = pill_label_map.get(clean_class, clean_class)
        active_filter_chips.append(
            {
                "key": "class",
                "prefix": t_domain("inventory_filters.chip_class"),
                "value": cls_label,
                "remove_url": _inv_url(cls_val=""),
            }
        )
    if clean_color_group:
        cg_label = next(
            (c["label"] for c in color_group_chips if c["key"] == clean_color_group),
            clean_color_group,
        )
        active_filter_chips.append(
            {
                "key": "color_group",
                "prefix": t_domain("inventory_filters.chip_color"),
                "value": cg_label,
                "remove_url": _inv_url(cg_val=""),
            }
        )
    if clean_match_hex:
        active_filter_chips.append(
            {
                "key": "match_hex",
                "prefix": "Match",
                "value": clean_match_hex,
                "swatch": clean_match_hex,
                "remove_url": _inv_url(match_val=""),
            }
        )
    if only_low and status_filter_cfg.get("visible", True):
        active_filter_chips.append(
            {
                "key": "low_stock",
                "prefix": "",
                "value": status_filter_cfg["label"],
                "remove_url": _inv_url(low_val=False),
            }
        )
    if clean_min_rating and rating_filter_enabled:
        r_label = (
            t_domain("inventory_filters.rating_unrated")
            if clean_min_rating == "unrated"
            else t_domain("inventory_filters.rating_at_least", score=clean_min_rating)
        )
        active_filter_chips.append(
            {
                "key": "min_rating",
                "prefix": t_domain("inventory_filters.chip_rating"),
                "value": r_label,
                "remove_url": _inv_url(rating_val=""),
            }
        )
    if q.strip():
        active_filter_chips.append(
            {
                "key": "q",
                "prefix": t_domain("inventory_filters.chip_search"),
                "value": f'"{q.strip()}"',
                "remove_url": _inv_url(q_val=""),
            }
        )

    clear_all_filters_url = f"/inventory?domain={clean_domain}"

    def url_with_params(**updates: Any) -> str:
        """Preserve active query parameters while updating or removing specific keys."""
        merged: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        normalized_updates: dict[str, str | None] = {}
        for k, v in updates.items():
            key = "class" if k == "class_" else k
            normalized_updates[key] = None if v in (None, "") else str(v)

        normalized_updates.setdefault("domain", clean_domain)

        for k, v in request.query_params.multi_items():
            if k == "plugin_type":
                continue
            if k in normalized_updates:
                if k not in seen_keys:
                    seen_keys.add(k)
                    new_val = normalized_updates[k]
                    if new_val is not None:
                        merged.append((k, new_val))
            elif v != "":
                merged.append((k, v))

        for k, new_val in normalized_updates.items():
            if k not in seen_keys and new_val is not None:
                merged.append((k, new_val))

        return f"/inventory?{urlencode(merged)}"

    is_htmx_swap = (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "inventory-table-stage"
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        selected_domain=clean_domain,
        selected_class=clean_class,
        selected_color_group=clean_color_group,
        selected_match_hex=clean_match_hex,
        color_match_map=color_match_map,
        color_group_chips=color_group_chips,
        quick_filter_pills=quick_filter_pills,
        quick_filters_aria_label=quick_filters_aria_label,
        active_filter_chips=active_filter_chips,
        clear_all_filters_url=clear_all_filters_url,
        url_with_params=url_with_params,
        is_htmx_swap=is_htmx_swap,
        active_filament_tab=active_filament_tab,
        selected_plugin=get_plugin_loader_service().get_plugin(clean_domain),
        plugin_table_columns=plugin_table_columns,
        user_names=(
            await _active_user_names(session)
            if (
                get_plugin_loader_service().has_lending(clean_domain)
                or (
                    not clean_domain
                    and any(
                        p.capabilities.lending
                        for p in get_plugin_loader_service().list_plugins()
                    )
                )
            )
            else {}
        ),
        items=items,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        q=q,
        selected_category_id=cat_int,
        selected_location_id=loc_int,
        low_only=only_low,
        search_label=search_label,
        search_placeholder=search_placeholder,
        status_filter_cfg=status_filter_cfg,
        rating_filter_enabled=rating_filter_enabled,
        rating_max=rating_max,
        selected_min_rating=clean_min_rating,
        sort_options=sort_options,
        selected_sort=selected_sort,
        default_sort=default_sort,
        search_facets=search_facets,
        bambu_ams_enabled=bambu_ams_enabled,
        bambu_cfg=bambu_cfg,
        bambu_ams_snapshot=bambu_ams_snapshot,
        bambu_ams_snapshots=bambu_ams_snapshots,
        ams_units=ams_units,
        ams_printers=ams_printers,
        printer_names=printer_names,
        ams_queue_rows=ams_queue_rows,
        ams_pending_events=ams_pending_events,
        ams_filament_spools=ams_filament_spools,
        ams_storage_locations=await AmsSyncService.list_relocate_locations(session)
        if bambu_ams_enabled
        else [],
        item_ratings_map=item_ratings_map,
    )
    if is_htmx_swap:
        return templates.TemplateResponse(request, "partials/inventory_table.html", ctx)
    return templates.TemplateResponse(request, "inventory.html", ctx)


@router.get("/locations", response_class=HTMLResponse)
async def locations_index(
    request: Request,
    selected: int | None = Query(default=None),
    deleted: str = Query(default=""),
    error: str = Query(default=""),
    tab: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    md_data = await _build_location_master_detail_data(
        session,
        selected_id=selected,
        require_selected=False,
        locale=locale,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        loc_deleted=bool(deleted),
        loc_error=error,
        loc_initial_tab=tab if tab in ("overview", "items", "labels") else "",
        **md_data,
    )
    return templates.TemplateResponse(request, "locations.html", ctx)


@router.post("/locations/create")
async def create_location_form(
    name: str = Form(...),
    parent_id: str = Form(default=""),
    description: str = Form(default=""),
    location_type: str = Form(default="STANDARD"),
    hierarchy_type: str = Form(default=""),
    custom_type_label: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    from urllib.parse import quote

    p_id = int(parent_id) if parent_id.strip().isdigit() else None
    img_path = await _save_upload(photo, prefix="loc")
    raw_lt = location_type.strip().upper()
    raw_ht = hierarchy_type.strip().lower()
    if raw_ht == "collection" or raw_lt == "COLLECTION":
        loc_type = LocationType.COLLECTION
    else:
        loc_type = LocationType.STANDARD
    try:
        loc = await InventoryService.create_location(
            session,
            name=name,
            parent_id=p_id,
            description=description,
            image_path=img_path,
            location_type=loc_type,
            hierarchy_type=raw_ht or None,
            custom_type_label=custom_type_label,
        )
    except ValueError as exc:
        target = f"/locations/{p_id}?error={quote(str(exc))}" if p_id else f"/locations?error={quote(str(exc))}"
        return RedirectResponse(url=target, status_code=303)
    return RedirectResponse(url=f"/locations/{loc.id}", status_code=303)


@router.get("/locations/{location_id}", response_class=HTMLResponse)
async def location_dashboard(
    location_id: int,
    request: Request,
    saved: str = Query(default=""),
    error: str = Query(default=""),
    delete_blocked: str = Query(default=""),
    tab: str = Query(default=""),
    grid_created: int = Query(default=0),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    md_data = await _build_location_master_detail_data(
        session,
        selected_id=location_id,
        require_selected=True,
        locale=locale,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        loc_saved=saved,
        loc_error=error,
        loc_delete_blocked=bool(delete_blocked),
        loc_initial_tab=tab if tab in ("overview", "items", "labels") else "",
        loc_grid_created=grid_created,
        **md_data,
    )
    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "location-detail-pane":
        return templates.TemplateResponse(request, "partials/location_detail_pane.html", ctx)
    return templates.TemplateResponse(request, "locations.html", ctx)


@router.post("/locations/{location_id}/update")
async def update_location_form(
    location_id: int,
    name: str = Form(...),
    parent_id: str = Form(default=""),
    description: str = Form(default=""),
    location_type: str = Form(default=""),
    hierarchy_type: str = Form(default=""),
    custom_type_label: str = Form(default=""),
    clear_photo: str = Form(default=""),
    clear_visual_bbox: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    from urllib.parse import quote

    p_id = int(parent_id) if parent_id.strip().isdigit() else None
    img_path = await _save_upload(photo, prefix=f"loc{location_id}")
    should_clear = clear_photo.lower() in ("true", "1", "on", "yes")
    should_clear_bbox = clear_visual_bbox.lower() in ("true", "1", "on", "yes")
    loc_type: LocationType | None = None
    if location_type.strip().upper() in ("STANDARD", "COLLECTION"):
        loc_type = LocationType(location_type.strip().upper())
    raw_ht = hierarchy_type.strip().lower() or None
    try:
        await InventoryService.update_location(
            session,
            location_id,
            name=name,
            parent_id=p_id,
            description=description,
            image_path=img_path,
            clear_image=should_clear,
            location_type=loc_type,
            hierarchy_type=raw_ht,
            custom_type_label=custom_type_label,
            clear_visual_bbox=should_clear_bbox,
        )
    except ValueError as exc:
        if "not found" in str(exc).lower() and str(location_id) in str(exc):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return RedirectResponse(
            url=f"/locations/{location_id}?error={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse(url=f"/locations/{location_id}?saved=updated", status_code=303)


@router.post("/locations/{location_id}/reparent")
async def reparent_location_form(
    location_id: int,
    parent_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    from urllib.parse import quote

    loc = await InventoryService.get_location(session, location_id)
    if loc is None:
        raise HTTPException(status_code=404, detail="Storage location not found")
    p_id = int(parent_id) if parent_id.strip().isdigit() else None
    try:
        await InventoryService.update_location(
            session,
            location_id,
            name=loc.name,
            parent_id=p_id,
            description=loc.description,
        )
    except ValueError as exc:
        return RedirectResponse(
            url=f"/locations/{location_id}?error={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse(url=f"/locations/{location_id}?saved=updated", status_code=303)


@router.post("/locations/{location_id}/generate-grid")
async def generate_location_grid_form(
    location_id: int,
    request: Request,
    rows: int = Form(...),
    cols: int = Form(...),
    naming_style: str = Form(default="alpha"),
    prefix: str = Form(default=""),
    child_hierarchy_type: str = Form(default="bin"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    from urllib.parse import quote

    locale = await _resolve_view_locale(request, session, current_user)
    try:
        created = await InventoryService.generate_location_grid(
            session,
            location_id,
            rows=rows,
            cols=cols,
            naming_style=naming_style,
            prefix=prefix,
            child_hierarchy_type=child_hierarchy_type.strip().lower() or None,
            locale=locale,
        )
    except ValueError as exc:
        if "not found" in str(exc).lower() and str(location_id) in str(exc):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return RedirectResponse(
            url=f"/locations/{location_id}?error={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/locations/{location_id}?saved=grid&grid_created={len(created)}",
        status_code=303,
    )


@router.post("/locations/{location_id}/delete")
async def delete_location_form(
    location_id: int,
    confirm_remove_stock: str = Form(default=""),
    confirm_safe_delete: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    truthy = ("true", "1", "on", "yes")
    force_delete = (
        confirm_remove_stock.lower() in truthy
        or confirm_safe_delete.lower() in truthy
    )
    try:
        await InventoryService.delete_location(session, location_id, force=force_delete)
    except LocationHasStockError:
        return RedirectResponse(url=f"/locations/{location_id}?delete_blocked=1", status_code=303)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return RedirectResponse(url="/locations?deleted=1", status_code=303)


@router.post("/locations/{location_id}/photo")
async def update_location_photo(
    location_id: int,
    photo: UploadFile = File(...),
    return_tab: str = Form(default="labels"),
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("location:manage")),
) -> RedirectResponse:
    loc = await InventoryService.get_location(session, location_id)
    if loc is None:
        raise HTTPException(status_code=404, detail="Storage location not found")
    img_path = await _save_upload(photo, prefix=f"loc{location_id}")
    if img_path:
        loc.image_path = img_path
        await session.commit()
    eff_tab = return_tab if return_tab in ("overview", "items", "labels") else "labels"
    return RedirectResponse(url=f"/locations/{location_id}?tab={eff_tab}&saved=photo", status_code=303)


@router.get("/items/capture", response_class=HTMLResponse)
async def capture_item_view(
    request: Request,
    location_id: int | None = Query(default=None),
    domain: str = Query(default=""),
    plugin_type: str = Query(default=""),
    tab: str = Query(default=""),
    prefill_value: str = Query(default=""),
    brand: str = Query(default=""),
    name: str = Query(default=""),
    material: str = Query(default=""),
    color_hex: str = Query(default=""),
    color_name: str = Query(default=""),
    ams_printer_id: str = Query(default=""),
    ams_slot_index: str = Query(default=""),
    ams_ams_id: str = Query(default=""),
    ams_queue_id: str = Query(default=""),
    job_id: str = Query(default=""),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_permission("item:create"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:create",
            active_nav="capture",
        )
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    fp_service = get_footprint_service()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    cat_paths = await InventoryService.build_category_paths(session, locale=locale)
    literature_cat_paths = await InventoryService.build_category_paths(
        session, locale=locale, plugin_type="literature"
    )
    lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
    literature_default_category_id = next(
        (c.id for c in lit_cats if (c.slug or "").strip().lower() == "literature"),
        None,
    )
    t_fn = i18n.make_translator(locale)

    req_tab = (tab or "").strip().lower()
    req_dom_raw = (domain or plugin_type or "").strip().lower()
    explicit_location_id = location_id
    job = (
        await AiJobService.get_or_restore_job(session, job_id.strip(), current_user.id)
        if job_id.strip()
        else (
            None
            if req_tab == "ams" or req_dom_raw in {"filament", "literature"}
            else await AiJobService.get_or_restore_unconsumed_job_for_user(session, current_user.id)
        )
    )

    req_dom = (domain or plugin_type or ("filament" if req_tab == "ams" else "")).strip().lower()
    if req_dom:
        capture_domain = _normalize_capture_domain(req_dom)
        if not await SettingsService.is_plugin_enabled(session, capture_domain):
            return await _render_forbidden_view(
                request,
                session,
                current_user,
                detail=f"Domain plugin '{capture_domain}' is disabled",
                active_nav="capture",
            )
        if not current_user.can_access_plugin(capture_domain):
            return await _render_forbidden_view(
                request,
                session,
                current_user,
                required_permission=f"plugin:{capture_domain}",
                active_nav="capture",
            )
    else:
        plugin_states_map = await SettingsService.get_plugin_states(session)
        candidates = [
            p.name
            for p in get_plugin_loader_service().list_plugins()
            if plugin_states_map.get(p.name, True) and current_user.can_access_plugin(p.name)
        ]
        if not candidates:
            return await _render_forbidden_view(
                request,
                session,
                current_user,
                required_permission="plugin:electronics",
                active_nav="capture",
            )
        capture_domain = candidates[0]
    extra_review_ctx: dict[str, Any] = {
        "explicit_location_id": explicit_location_id,
        "capture_domain": capture_domain,
        "capture_tab": req_tab,
    }
    filament_prefill: dict[str, str] = {}
    if any(
        (v or "").strip()
        for v in (brand, name, material, color_hex, color_name, ams_printer_id, ams_slot_index, ams_ams_id, ams_queue_id)
    ):
        from plugins.filament.schema import normalize_hex as _norm_hex, normalize_material as _norm_mat

        if brand.strip():
            filament_prefill["brand"] = brand.strip()
        if name.strip():
            filament_prefill["name"] = name.strip()
        if material.strip():
            filament_prefill["material"] = _norm_mat(material.strip()) or material.strip().upper()
        if color_hex.strip():
            filament_prefill["color_hex"] = _norm_hex(color_hex.strip()) or color_hex.strip()
        if color_name.strip():
            filament_prefill["color_name"] = color_name.strip()
        if ams_printer_id.strip():
            filament_prefill["ams_printer_id"] = ams_printer_id.strip()
        if ams_slot_index.strip():
            filament_prefill["ams_slot_index"] = ams_slot_index.strip()
        if ams_ams_id.strip():
            filament_prefill["ams_ams_id"] = ams_ams_id.strip()
        if ams_queue_id.strip():
            filament_prefill["ams_queue_id"] = ams_queue_id.strip()
    extra_review_ctx["filament_prefill"] = filament_prefill
    if await SettingsService.is_plugin_enabled(session, "filament") and current_user.can_access_plugin("filament"):
        from app.services.integrations.ams_sync_service import AmsSyncService

        bambu_cfg = await SettingsService.get_effective_bambu_config(session)
        bambu_ams_enabled = bool(bambu_cfg.enabled and (bambu_cfg.host or "").strip())
        filament_cfg = await SettingsService.get_effective_filament_config(session)
        extra_review_ctx["filament_catalog_enabled"] = bool(filament_cfg.openfilamentdb_enabled)
        extra_review_ctx["bambu_cfg"] = bambu_cfg
        extra_review_ctx["bambu_ams_enabled"] = bambu_ams_enabled
        if bambu_ams_enabled:
            pending_events = await AmsSyncService.list_pending_events(session)
            extra_review_ctx["ams_pending_events"] = pending_events
            extra_review_ctx["pending_ams_spools"] = len(pending_events)
        else:
            extra_review_ctx["ams_pending_events"] = []
            extra_review_ctx["pending_ams_spools"] = 0
    else:
        extra_review_ctx["bambu_ams_enabled"] = False
        extra_review_ctx["pending_ams_spools"] = 0
        extra_review_ctx["filament_catalog_enabled"] = False
    if error == "empty":
        extra_review_ctx["capture_error"] = t_fn("capture.error_empty_input")
    elif error == "invalid_image":
        extra_review_ctx["capture_error"] = t_fn("capture.error_invalid_image")

    if job is not None:
        if location_id is None and job.storage_location_id is not None:
            location_id = job.storage_location_id
        if not req_dom and getattr(job, "plugin_type", None):
            extra_review_ctx["capture_domain"] = job.plugin_type
        extra_review_ctx["capture_job"] = job
        extra_review_ctx["prompt_text"] = job.prompt_text
        extra_review_ctx["staged_image_url"] = job.staged_image_url
        extra_review_ctx["image_meta"] = job.image_meta
        if job.status == "running":
            placeholder = _build_analyzing_placeholder_draft(
                t_fn,
                plugin_type=getattr(job, "plugin_type", "electronics"),
            )
            extra_review_ctx["ai_job_running"] = True
            extra_review_ctx["active_ai_job"] = job
            extra_review_ctx["draft"] = placeholder
            extra_review_ctx["draft_items"] = [placeholder]
            extra_review_ctx["detections"] = []
        elif job.status == "completed" and job.outcome is not None and not job.consumed:
            extra_review_ctx["outcome"] = job.outcome
            extra_review_ctx["draft"] = job.outcome.result
            extra_review_ctx["draft_items"] = job.outcome.items
            extra_review_ctx["detections"] = job.outcome.detections
            extra_review_ctx["fp_resolved"] = job.fp_resolved
            extra_review_ctx["fp_map"] = job.fp_map
            extra_review_ctx["saved_inspector_state"] = job.inspector_state
        elif job.status == "failed" and not job.consumed:
            extra_review_ctx["capture_error"] = job.error_message or t_fn("capture.fallback_notice")

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        literature_cat_paths=literature_cat_paths,
        literature_default_category_id=literature_default_category_id,
        preselected_location_id=location_id,
        prefill_value=prefill_value,
        footprint_total=fp_service.total_count,
        footprint_images=fp_service.image_count,
        **extra_review_ctx,
    )
    return templates.TemplateResponse(request, "capture.html", ctx)


def _build_prescan_resistor_outcome(
    raw_json: str,
    existing_cat_paths: Any = None,
) -> CaptureInferenceOutcome | None:
    cleaned = (raw_json or "").strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except Exception:
        return None
    if not isinstance(parsed, list) or not parsed:
        return None

    raw_paths = (
        existing_cat_paths.values()
        if isinstance(existing_cat_paths, dict)
        else (existing_cat_paths or [])
    )
    known_norm: set[str] = set()
    matched_resistor_path: list[str] | None = None
    for path in raw_paths:
        if isinstance(path, str):
            orig_parts = [p.strip() for p in path.replace("›", ">").split(">") if p.strip()]
        elif isinstance(path, (list, tuple)):
            orig_parts = [str(p).strip() for p in path if str(p).strip()]
        else:
            continue
        if orig_parts:
            low_parts = [p.lower() for p in orig_parts]
            known_norm.add(" > ".join(low_parts))
            if low_parts[-1] in ("resistors", "widerstände", "widerstaende"):
                matched_resistor_path = orig_parts
    resistor_cat = matched_resistor_path or ["Electronics", "Resistors"]
    is_new_cat = bool(known_norm) and (matched_resistor_path is None)

    items: list[LLMCaptureResult] = []
    detections: list[DetectedBox] = []
    default_fp = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"

    e24_base = (
        1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
        3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
    )

    def _nearest_e24(ohms_val: float) -> float:
        if not ohms_val or ohms_val <= 0:
            return 0.0
        import math

        exp = math.floor(math.log10(ohms_val))
        best = ohms_val
        min_err = float("inf")
        for d in (exp - 1, exp, exp + 1):
            scale = 10.0 ** d
            for b_val in e24_base:
                cand = float(f"{b_val * scale:.6g}")
                err = abs(cand - ohms_val) / ohms_val
                if err < min_err:
                    min_err = err
                    best = cand
        return best

    def _parse_ohms(entry_dict: dict[str, Any]) -> float:
        raw_ohms = entry_dict.get("e24Ohms") or entry_dict.get("ohms")
        try:
            if raw_ohms is not None and float(raw_ohms) > 0:
                return float(raw_ohms)
        except (TypeError, ValueError):
            pass
        val_txt = str(entry_dict.get("value") or "").split("±")[0].strip().lower()
        val_txt = val_txt.replace("ohms", "").replace("ohm", "").replace("ω", "").replace(",", ".").strip()
        import re

        m = re.match(r"^(\d+(?:\.\d+)?)\s*([rkmg])?$", val_txt)
        if m:
            num = float(m.group(1))
            unit = m.group(2) or "r"
            mult = {"g": 1e9, "m": 1e6, "k": 1e3, "r": 1.0}[unit]
            return num * mult
        return 0.0

    def _extract_rect(b_dict: dict[str, Any]) -> tuple[float, float, float, float] | None:
        try:
            x0 = max(0.0, min(1.0, float(b_dict.get("xmin", 0.0))))
            y0 = max(0.0, min(1.0, float(b_dict.get("ymin", 0.0))))
            x1 = max(x0 + 0.01, min(1.0, float(b_dict.get("xmax", 1.0))))
            y1 = max(y0 + 0.01, min(1.0, float(b_dict.get("ymax", 1.0))))
            return (x0, y0, x1, y1)
        except (TypeError, ValueError):
            return None

    # Normalize entries and auto-group ungrouped entries by E24 value (preserving pre-grouped entries)
    grouped_entries: list[dict[str, Any]] = []
    flat_buckets: dict[str, list[dict[str, Any]]] = {}
    flat_order: list[str] = []

    for entry in parsed[:60]:
        if not isinstance(entry, dict):
            continue
        raw_sub_boxes = entry.get("boxes")
        if isinstance(raw_sub_boxes, list) and len(raw_sub_boxes) > 0:
            rects: list[tuple[float, float, float, float]] = []
            for sb in raw_sub_boxes[:40]:
                if isinstance(sb, dict):
                    r = _extract_rect(sb)
                    if r is not None:
                        rects.append(r)
            if rects:
                grouped_entries.append({"meta": entry, "members": [entry], "rects": rects})
            continue

        r_single = _extract_rect(entry)
        if r_single is None:
            continue
        b_mode = 5 if entry.get("bandMode") == 5 else 4
        e24_val = _nearest_e24(_parse_ohms(entry))
        bucket_key = f"{b_mode}:{e24_val:g}" if e24_val > 0 else f"raw:{str(entry.get('value') or '').strip()}"
        if bucket_key not in flat_buckets:
            flat_buckets[bucket_key] = []
            flat_order.append(bucket_key)
        flat_buckets[bucket_key].append({"entry": entry, "rect": r_single})

    for b_key in flat_order:
        bucket = flat_buckets[b_key]
        member_dicts = [m["entry"] for m in bucket]
        rects = [m["rect"] for m in bucket]
        # Majority vote over value/name/bands across members in this E24 group
        val_counts: dict[str, int] = {}
        winner_meta = member_dicts[0]
        best_cnt = -1
        for md in member_dicts:
            v_key = str(md.get("value") or "").strip()
            val_counts[v_key] = val_counts.get(v_key, 0) + 1
            if val_counts[v_key] > best_cnt:
                best_cnt = val_counts[v_key]
                winner_meta = md
        grouped_entries.append({"meta": winner_meta, "members": member_dicts, "rects": rects})

    for grp in grouped_entries[:40]:
        entry = grp["meta"]
        rects = grp["rects"]
        if not rects:
            continue

        val_str = str(entry.get("value") or "").strip()
        name_str = str(entry.get("name") or "").strip() or (
            f"{val_str.split('±')[0].strip().replace('Ω', 'Ohm')} Resistor"
            if val_str
            else "Through-Hole Resistor"
        )
        desc_str = str(entry.get("description") or "").strip()
        pkg_str = str(entry.get("package") or "Axial").strip() or "Axial"
        fp_str = str(entry.get("footprint") or default_fp).strip() or default_fp
        band_mode = 5 if entry.get("bandMode") == 5 else 4
        body_type = "metal" if entry.get("bodyType") == "metal" else "carbon"
        raw_bands = entry.get("bands")
        bands_list = (
            [str(b) for b in raw_bands if isinstance(b, str)][:5]
            if isinstance(raw_bands, list)
            else []
        )

        grp_idx = len(items) + 1
        grp_boxes: list[DetectedBox] = []
        for xmin, ymin, xmax, ymax in rects:
            box = DetectedBox(
                group_index=grp_idx,
                label=name_str,
                ymin=round(ymin, 4),
                xmin=round(xmin, 4),
                ymax=round(ymax, 4),
                xmax=round(xmax, 4),
                ocr_text=None,
                package=pkg_str,
                confidence=0.95,
            )
            grp_boxes.append(box)
            detections.append(box)

        first_box = grp_boxes[0]
        items.append(
            LLMCaptureResult(
                ocr_text=None,
                suggested_name=name_str,
                description=desc_str,
                category_slug="electronics.passives.resistors",
                category_path=list(resistor_cat),
                suggested_category_en="Resistors",
                suggested_category_de="Widerstände",
                is_new_category=is_new_cat,
                suggested_unit="pcs",
                detected_quantity=len(grp_boxes),
                attributes={
                    "component_class": "resistor",
                    "value": val_str,
                    "package": pkg_str,
                    "footprint": fp_str,
                    "resistor_band_mode": band_mode,
                    "resistor_body_type": body_type,
                    "resistor_bands": bands_list,
                },
                bbox=[first_box.ymin, first_box.xmin, first_box.ymax, first_box.xmax],
                boxes=grp_boxes,
                confidence=0.95,
            )
        )

    if not items:
        return None

    return CaptureInferenceOutcome(
        result=items[0],
        provider_used="client-resistor-prescan",
        items=items,
        detections=detections,
        latency_ms=8,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        used_fallback=False,
    )


def _normalize_capture_domain(raw_domain: str | None) -> str:
    clean = (raw_domain or "electronics").strip().lower()
    if clean in _get_valid_inventory_domains():
        return clean
    return "electronics"


def _resolve_saved_item_plugin(
    explicit_plugin: str | None,
    category_slug: str | None,
    category_parts: list[str],
    fastener_attrs: dict[str, str],
) -> str:
    clean_p = (explicit_plugin or "").strip().lower()
    slug_low = (category_slug or "").strip().lower()
    root_low = category_parts[0].lower() if category_parts else ""
    if clean_p == "fasteners" or slug_low.startswith("fasteners"):
        return "fasteners"
    if any(tok in root_low for tok in ("fastener", "eisenwaren", "schraub", "verbindungselement")):
        return "fasteners"
    if clean_p in ("filament", "literature"):
        return clean_p
    if clean_p and clean_p != "electronics" and clean_p in _get_valid_inventory_domains():
        return clean_p
    if any(bool(v) for v in fastener_attrs.values()):
        return "fasteners"
    return "electronics"


def _is_fill_level_domain(domain: str) -> bool:
    norm = (domain or "").strip().lower()
    plugin = get_plugin_loader_service().get_plugin(norm)
    return plugin is not None and plugin.tracking.mode == "fill_level"


def _parse_fill_level_opt(raw_val: str | None, *, default_for_fasteners: bool = False) -> FillLevel | None:
    clean = (raw_val or "").strip().upper()
    if clean in ("FULL", "MEDIUM", "LOW", "EMPTY"):
        return FillLevel(clean)
    if default_for_fasteners:
        return FillLevel.FULL
    return None


def _build_analyzing_placeholder_draft(
    t_fn: Any,
    plugin_type: str = "electronics",
) -> LLMCaptureResult:
    eff_plugin = _normalize_capture_domain(plugin_type)
    if eff_plugin == "fasteners":
        return LLMCaptureResult(
            plugin_type="fasteners",
            ocr_text=None,
            suggested_name=t_fn("capture.analyzing_status"),
            description="",
            category_slug="fasteners.screws_bolts",
            category_path=[t_fn("plugins.fasteners.display_name")],
            is_new_category=False,
            suggested_unit="pcs",
            detected_quantity=1,
            fill_level="FULL",
            attributes={},
            bbox=None,
            boxes=[],
            confidence=0.0,
        )
    return LLMCaptureResult(
        plugin_type=eff_plugin,
        ocr_text=None,
        suggested_name=t_fn("capture.analyzing_status"),
        description="",
        category_path=["Electronics"],
        is_new_category=False,
        suggested_unit="pcs",
        detected_quantity=1,
        attributes={
            "component_class": "other",
            "value": "",
            "package": "",
            "footprint": "",
        },
        bbox=None,
        boxes=[],
        confidence=0.0,
    )


def _build_empty_offline_inspector_outcome(
    t_fn: Any,
    plugin_type: str = "electronics",
) -> CaptureInferenceOutcome:
    eff_plugin = _normalize_capture_domain(plugin_type)
    if eff_plugin == "fasteners":
        starter = LLMCaptureResult(
            plugin_type="fasteners",
            ocr_text=None,
            suggested_name=t_fn("capture.manual_part_default_name", num=1),
            description="",
            category_slug="fasteners.screws_bolts",
            category_path=[t_fn("plugins.fasteners.display_name")],
            is_new_category=False,
            suggested_unit="pcs",
            detected_quantity=1,
            fill_level="FULL",
            attributes={},
            bbox=None,
            boxes=[],
            confidence=0.0,
        )
    else:
        starter = LLMCaptureResult(
            plugin_type=eff_plugin,
            ocr_text=None,
            suggested_name=t_fn("capture.manual_part_default_name", num=1),
            description="",
            category_path=["Electronics"],
            is_new_category=False,
            suggested_unit="pcs",
            detected_quantity=1,
            attributes={
                "component_class": "other",
                "value": "",
                "package": "",
                "footprint": "",
            },
            bbox=None,
            boxes=[],
            confidence=0.0,
        )
    return CaptureInferenceOutcome(
        result=starter,
        provider_used="client-offline-prescan",
        items=[starter],
        detections=[],
        latency_ms=4,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        used_fallback=False,
    )


async def _resolve_auto_llm_on_empty(session: AsyncSession, raw_flag: str) -> bool:
    cleaned = (raw_flag or "").strip().lower()
    if cleaned in ("false", "0", "no", "off"):
        return False
    if cleaned in ("true", "1", "yes", "on"):
        return True
    llm_cfg = await SettingsService.get_effective_llm_config(session)
    return bool(llm_cfg.auto_llm_on_empty_prescan)


def _merge_prescan_with_llm_outcome(
    prescan: CaptureInferenceOutcome,
    llm_outcome: CaptureInferenceOutcome,
) -> CaptureInferenceOutcome:
    """Keep individual pre-scanned axial resistor boxes while retaining non-overlapping non-resistor LLM items."""

    def _overlaps_any_prescan(bbox: list[float] | None) -> bool:
        if not bbox or len(bbox) != 4:
            return False
        by0, bx0, by1, bx1 = bbox
        b_area = max(1e-6, (bx1 - bx0) * (by1 - by0))
        for p_det in prescan.detections:
            ix0 = max(bx0, p_det.xmin)
            iy0 = max(by0, p_det.ymin)
            ix1 = min(bx1, p_det.xmax)
            iy1 = min(by1, p_det.ymax)
            if ix1 > ix0 and iy1 > iy0:
                inter = (ix1 - ix0) * (iy1 - iy0)
                p_area = max(1e-6, (p_det.xmax - p_det.xmin) * (p_det.ymax - p_det.ymin))
                if inter / min(b_area, p_area) >= 0.25:
                    return True
        return False

    merged_items: list[LLMCaptureResult] = list(prescan.items)
    merged_dets: list[DetectedBox] = list(prescan.detections)

    for llm_it in llm_outcome.items:
        cls_lower = str((llm_it.attributes or {}).get("component_class") or "").lower()
        cat_joined = " > ".join(llm_it.category_path).lower()
        is_res_or_ind = cls_lower in ("resistor", "inductor") or any(
            kw in cat_joined for kw in ("resistor", "widerst", "inductor", "induktiv")
        )
        if is_res_or_ind or _overlaps_any_prescan(llm_it.bbox):
            continue
        new_grp = len(merged_items) + 1
        reindexed_boxes: list[DetectedBox] = []
        for b in llm_it.boxes:
            nb = b.model_copy(update={"group_index": new_grp})
            reindexed_boxes.append(nb)
            merged_dets.append(nb)
        merged_items.append(llm_it.model_copy(update={"boxes": reindexed_boxes}))

    return CaptureInferenceOutcome(
        result=merged_items[0],
        provider_used=llm_outcome.provider_used,
        items=merged_items,
        detections=merged_dets,
        latency_ms=llm_outcome.latency_ms,
        prompt_tokens=llm_outcome.prompt_tokens,
        completion_tokens=llm_outcome.completion_tokens,
        total_tokens=llm_outcome.total_tokens,
        job_id=llm_outcome.job_id,
        used_fallback=llm_outcome.used_fallback,
        warning=llm_outcome.warning,
    )


@router.post("/items/capture/settings/auto-llm")
async def toggle_capture_auto_llm_setting_route(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    enabled = True
    try:
        payload = await request.json()
        if isinstance(payload, dict) and "enabled" in payload:
            raw_val = payload["enabled"]
            enabled = (
                raw_val
                if isinstance(raw_val, bool)
                else str(raw_val).strip().lower() not in ("false", "0", "no", "off")
            )
    except Exception:
        pass
    await SettingsService.update_many(
        session,
        {"capture.auto_llm_on_empty_prescan": bool(enabled)},
        user_id=current_user.id,
    )
    return JSONResponse({"ok": True, "auto_llm_on_empty_prescan": bool(enabled)})


@router.post("/items/capture/jobs", response_class=HTMLResponse)
async def start_capture_job_route(
    request: Request,
    prompt_text: str = Form(default=""),
    plugin_type: str = Form(default="electronics"),
    storage_location_id: str = Form(default=""),
    prescan_resistors_json: str = Form(default=""),
    prescan_only: str = Form(default=""),
    auto_llm_on_empty: str = Form(default=""),
    camera_image: UploadFile | None = File(default=None),
    upload_image: UploadFile | None = File(default=None),
    webcam_image_base64: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    target_lang = "de" if locale == "de" else "en"
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    loc_err_qs = f"&location_id={loc_int}" if loc_int is not None else ""
    is_htmx = request.headers.get("HX-Request") == "true"

    eff_plugin = await enforce_plugin_write_access(
        session, current_user, _normalize_capture_domain(plugin_type)
    )
    # If a job is already running for this user, only attach to it when no instant client pre-scan hits exist
    has_client_prescan_hits = (
        eff_plugin == "electronics"
        and bool(prescan_resistors_json.strip())
        and _build_prescan_resistor_outcome(prescan_resistors_json) is not None
    )
    existing_running = AiJobService.get_running_job_for_user(current_user.id)
    if existing_running is not None and has_client_prescan_hits:
        AiJobService.cancel_job(existing_running.job_id)
        existing_running = None
    if existing_running is not None:
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            cat_paths = await InventoryService.build_category_paths(session, locale=locale)
            placeholder = _build_analyzing_placeholder_draft(t_fn)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_job=existing_running,
                active_ai_job=existing_running,
                ai_job_running=True,
                draft=placeholder,
                draft_items=[placeholder],
                detections=[],
                staged_image_url=existing_running.staged_image_url,
                image_meta=existing_running.image_meta,
                prompt_text=existing_running.prompt_text,
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths,
                preselected_location_id=existing_running.storage_location_id,
            )
            resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
            resp.headers["HX-Trigger"] = json.dumps(
                {"beakerAiJobState": {"running": True, "jobId": existing_running.job_id}}
            )
            return resp
        return RedirectResponse(url=f"/items/capture?job_id={existing_running.job_id}", status_code=303)

    raw_bytes: bytes | None = None
    invalid_img = False
    if camera_image is not None and camera_image.filename:
        data = await camera_image.read()
        if data:
            raw_bytes = data
    elif upload_image is not None and upload_image.filename:
        data = await upload_image.read()
        if data:
            raw_bytes = data
    elif webcam_image_base64.strip():
        try:
            raw_bytes = ImageService.decode_data_url(webcam_image_base64)
        except Exception:
            invalid_img = True

    if invalid_img and not prompt_text.strip():
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            cat_paths = await InventoryService.build_category_paths(session, locale=locale)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_error=t_fn("capture.error_invalid_image"),
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths,
                preselected_location_id=loc_int,
            )
            return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        return RedirectResponse(url=f"/items/capture?error=invalid_image{loc_err_qs}", status_code=303)

    if not raw_bytes and not prompt_text.strip():
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            cat_paths = await InventoryService.build_category_paths(session, locale=locale)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_error=t_fn("capture.error_empty_input"),
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths,
                preselected_location_id=loc_int,
            )
            return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        return RedirectResponse(url=f"/items/capture?error=empty{loc_err_qs}", status_code=303)

    staged_image_url: str | None = None
    processed_img: ProcessedCaptureImage | None = None
    if raw_bytes:
        try:
            processed_img = ImageService.normalize_and_compress(raw_bytes)
            staged_image_url = ImageService.save_staged_capture(processed_img, raw_bytes=raw_bytes)
        except Exception:
            if not prompt_text.strip():
                if is_htmx:
                    locations = await InventoryService.list_locations(session)
                    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
                    cat_paths = await InventoryService.build_category_paths(session)
                    ctx = await _base_context(
                        request,
                        session,
                        current_user,
                        active_nav="capture",
                        capture_error=t_fn("capture.error_invalid_image"),
                        locations=locations,
                        loc_crumbs=loc_crumbs,
                        cat_paths=cat_paths,
                        preselected_location_id=loc_int,
                    )
                    return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
                return RedirectResponse(url=f"/items/capture?error=invalid_image{loc_err_qs}", status_code=303)

    await AiJobService.clear_persisted_session_for_user(session, current_user.id)
    eff_auto_llm_empty = await _resolve_auto_llm_on_empty(session, auto_llm_on_empty)
    need_offline_inspector = bool(prescan_resistors_json.strip()) or (
        bool(staged_image_url) and not eff_auto_llm_empty
    )
    cat_paths_prescan = (
        await InventoryService.build_category_paths(session, locale=locale)
        if need_offline_inspector
        else None
    )
    prescan_outcome = (
        _build_prescan_resistor_outcome(prescan_resistors_json, cat_paths_prescan)
        if eff_plugin == "electronics"
        else None
    )
    direct_inspector_outcome: CaptureInferenceOutcome | None = None
    if prescan_outcome is not None:
        # As soon as >= 1 component is detected by the offline resistor scan, ALWAYS open the Inspector so the user decides!
        direct_inspector_outcome = prescan_outcome
    elif staged_image_url and not eff_auto_llm_empty:
        # 0 offline hits + automatic LLM disabled -> load photo directly into Inspector without calling the LLM!
        direct_inspector_outcome = _build_empty_offline_inspector_outcome(t_fn, plugin_type=eff_plugin)

    if direct_inspector_outcome is not None:
        fp_srv = get_footprint_service()
        fp_resolved = fp_srv.resolve_one(
            direct_inspector_outcome.result.attributes.get("footprint")
            or direct_inspector_outcome.result.attributes.get("package")
        )
        fp_map: dict[int, dict[str, Any] | None] = {
            idx: fp_srv.resolve_one(
                ditem.attributes.get("footprint") or ditem.attributes.get("package")
            )
            for idx, ditem in enumerate(direct_inspector_outcome.items)
        }
        fast_job = await AiJobService.register_completed_job(
            session,
            user_id=current_user.id,
            prompt_text=prompt_text,
            plugin_type=eff_plugin,
            storage_location_id=loc_int,
            target_language=target_lang,  # type: ignore[arg-type]
            staged_image_url=staged_image_url,
            image_meta=processed_img,
            outcome=direct_inspector_outcome,
            fp_resolved=fp_resolved,
            fp_map=fp_map,
        )
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_domain=fast_job.plugin_type,
                capture_job=fast_job,
                prompt_text=prompt_text,
                outcome=direct_inspector_outcome,
                draft=direct_inspector_outcome.result,
                draft_items=direct_inspector_outcome.items,
                detections=direct_inspector_outcome.detections,
                fp_resolved=fp_resolved,
                fp_map=fp_map,
                staged_image_url=staged_image_url,
                image_meta=processed_img,
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths_prescan or {},
                preselected_location_id=loc_int,
                prefill_value="",
            )
            resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
            resp.headers["HX-Trigger"] = json.dumps(
                {"beakerAiJobState": {"running": False, "jobId": fast_job.job_id}}
            )
            return resp
        return RedirectResponse(url=f"/items/capture?job_id={fast_job.job_id}", status_code=303)

    job = AiJobService.start_job(
        user_id=current_user.id,
        prompt_text=prompt_text,
        plugin_type=eff_plugin,
        storage_location_id=loc_int,
        target_language=target_lang,  # type: ignore[arg-type]
        staged_image_url=staged_image_url,
        image_meta=processed_img,
        image_bytes=processed_img.jpeg_bytes if processed_img else None,
    )

    if is_htmx:
        locations = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        cat_paths = cat_paths_prescan or await InventoryService.build_category_paths(session, locale=locale)
        placeholder = _build_analyzing_placeholder_draft(t_fn, plugin_type=eff_plugin)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            capture_domain=eff_plugin,
            capture_job=job,
            active_ai_job=job,
            ai_job_running=True,
            draft=placeholder,
            draft_items=[placeholder],
            detections=[],
            staged_image_url=staged_image_url,
            image_meta=processed_img,
            prompt_text=prompt_text,
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=loc_int,
        )
        resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        resp.headers["HX-Trigger"] = json.dumps(
            {"beakerAiJobState": {"running": True, "jobId": job.job_id}}
        )
        return resp
    return RedirectResponse(url=f"/items/capture?job_id={job.job_id}", status_code=303)


@router.get("/items/capture/jobs/{job_id}/poll", response_class=HTMLResponse)
async def poll_capture_job_htmx(
    job_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> HTMLResponse:
    job = await AiJobService.get_or_restore_job(session, job_id, current_user.id)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)

    if job is not None and job.status == "running":
        if request.headers.get("HX-Target") == "inspector-ai-progress-hud":
            ctx_hud = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_job=job,
                active_ai_job=job,
                ai_job_running=True,
                prompt_text=job.prompt_text,
                preselected_location_id=job.storage_location_id,
            )
            return templates.TemplateResponse(request, "partials/capture_job_progress.html", ctx_hud)

        locations = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        cat_paths = await InventoryService.build_category_paths(session, locale=locale)
        placeholder = _build_analyzing_placeholder_draft(t_fn)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            capture_job=job,
            active_ai_job=job,
            ai_job_running=True,
            draft=placeholder,
            draft_items=[placeholder],
            detections=[],
            staged_image_url=job.staged_image_url,
            image_meta=job.image_meta,
            prompt_text=job.prompt_text,
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=job.storage_location_id,
        )
        return templates.TemplateResponse(request, "partials/capture_review.html", ctx)

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session, locale=locale)

    outcome = job.outcome if (job and job.status == "completed") else None
    capture_error: str | None = None
    capture_cancelled = False
    if job is None:
        capture_error = "AI capture job expired or not found."
    elif job.status == "cancelled":
        capture_cancelled = True
    elif job.status == "failed":
        capture_error = job.error_message or t_fn("capture.fallback_notice")

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        capture_domain=(outcome.result.plugin_type if outcome and outcome.result else (job.plugin_type if job else "electronics")),
        capture_job=job,
        saved_inspector_state=job.inspector_state if job else None,
        prompt_text=job.prompt_text if job else "",
        outcome=outcome,
        draft=outcome.result if outcome else None,
        draft_items=outcome.items if outcome else [],
        detections=outcome.detections if outcome else [],
        fp_resolved=job.fp_resolved if job else None,
        fp_map=job.fp_map if job else {},
        staged_image_url=job.staged_image_url if job else None,
        image_meta=job.image_meta if job else None,
        capture_error=capture_error,
        capture_cancelled=capture_cancelled,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        preselected_location_id=job.storage_location_id if job else None,
        prefill_value="",
    )
    resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
    resp.headers["HX-Retarget"] = "#capture-review-stage"
    resp.headers["HX-Reswap"] = "innerHTML"
    resp.headers["HX-Trigger"] = json.dumps(
        {"beakerAiJobState": {"running": False, "jobId": job_id}}
    )
    return resp


@router.post("/items/capture/jobs/{job_id}/cancel")
async def cancel_capture_job_route(
    job_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    job = await AiJobService.cancel_job(job_id, user_id=current_user.id)
    await AiJobService.clear_persisted_session_for_user(session, current_user.id)
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    target_lang = "de" if locale == "de" else "en"

    offline_job = None
    offline_outcome = None
    if job is not None and job.staged_image_url:
        offline_outcome = _build_empty_offline_inspector_outcome(t_fn)
        offline_job = await AiJobService.register_completed_job(
            session,
            user_id=current_user.id,
            prompt_text=job.prompt_text,
            storage_location_id=job.storage_location_id,
            target_language=target_lang,  # type: ignore[arg-type]
            staged_image_url=job.staged_image_url,
            image_meta=job.image_meta,
            outcome=offline_outcome,
            fp_resolved=None,
            fp_map={0: None},
        )

    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "capture-review-stage"
    ):
        locations = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        cat_paths = await InventoryService.build_category_paths(session, locale=locale)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            capture_job=offline_job,
            outcome=offline_outcome,
            draft=offline_outcome.result if offline_outcome else None,
            draft_items=offline_outcome.items if offline_outcome else [],
            detections=[],
            prompt_text=job.prompt_text if job else "",
            staged_image_url=job.staged_image_url if job else None,
            image_meta=job.image_meta if job else None,
            capture_cancelled=True,
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=job.storage_location_id if job else None,
            prefill_value="",
        )
        resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        resp.headers["HX-Trigger"] = json.dumps(
            {"beakerAiJobState": {"running": False, "jobId": offline_job.job_id if offline_job else job_id}}
        )
        return resp
    referer = request.headers.get("referer") or "/items/capture"
    return RedirectResponse(url=referer, status_code=303)


@router.post("/items/capture/jobs/{job_id}/state")
async def save_capture_inspector_state_route(
    job_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, Any]:
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Empty inspector state payload.")
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON inspector state.") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Inspector state must be a JSON object.")

    saved_job = await AiJobService.save_inspector_state(
        session,
        user_id=current_user.id,
        job_id=job_id.strip(),
        state=parsed,
    )
    if saved_job is None:
        return {"ok": False, "reason": "not_active"}
    return {
        "ok": True,
        "job_id": saved_job.job_id,
        "updated_at": saved_job.inspector_state.get("updatedAt") if saved_job.inspector_state else None,
    }


@router.get("/items/capture/llm-models")
async def capture_list_llm_models_route(
    request: Request,
    provider: str = "",
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, Any]:
    prov = (
        provider  # type: ignore[assignment]
        if provider in ("openai_compatible", "gemini", "anthropic")
        else None
    )
    outcome = await LLMService.list_provider_models(
        session,
        provider=prov,  # type: ignore[arg-type]
        self_origin=str(request.base_url),
    )
    return {
        "ok": True,
        "provider": outcome.provider,
        "models": outcome.models,
        "selected_model": outcome.selected_model,
        "source": outcome.source,
    }


@router.post("/items/capture/jobs/reanalyze-ai", response_class=HTMLResponse)
async def reanalyze_capture_with_ai_route(
    request: Request,
    job_id: str = Form(default=""),
    staged_image_url: str = Form(default=""),
    prompt_text: str = Form(default=""),
    plugin_type: str = Form(default=""),
    storage_location_id: str = Form(default=""),
    provider_override: str = Form(default=""),
    model_override: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    target_lang = "de" if locale == "de" else "en"
    is_htmx = request.headers.get("HX-Request") == "true"

    existing_running = AiJobService.get_running_job_for_user(current_user.id)
    if existing_running is not None:
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            cat_paths = await InventoryService.build_category_paths(session, locale=locale)
            placeholder = _build_analyzing_placeholder_draft(t_fn)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_job=existing_running,
                active_ai_job=existing_running,
                ai_job_running=True,
                draft=placeholder,
                draft_items=[placeholder],
                detections=[],
                staged_image_url=existing_running.staged_image_url,
                image_meta=existing_running.image_meta,
                prompt_text=existing_running.prompt_text,
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths,
                preselected_location_id=existing_running.storage_location_id,
            )
            resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
            resp.headers["HX-Trigger"] = json.dumps(
                {"beakerAiJobState": {"running": True, "jobId": existing_running.job_id}}
            )
            return resp
        return RedirectResponse(url=f"/items/capture?job_id={existing_running.job_id}", status_code=303)

    prev_job = None
    if job_id.strip():
        prev_job = await AiJobService.get_or_restore_job(session, job_id.strip(), current_user.id)
    if prev_job is None:
        prev_job = await AiJobService.get_or_restore_unconsumed_job_for_user(session, current_user.id)

    eff_staged_url = staged_image_url.strip() or (
        prev_job.staged_image_url if (prev_job and prev_job.staged_image_url) else ""
    )
    eff_prompt = prompt_text.strip() or (
        prev_job.prompt_text if (prev_job and prev_job.prompt_text) else ""
    )
    loc_int = (
        int(storage_location_id)
        if storage_location_id.strip().isdigit()
        else (prev_job.storage_location_id if prev_job else None)
    )

    staged_path = ImageService.resolve_upload_url(eff_staged_url) if eff_staged_url else None
    raw_bytes = staged_path.read_bytes() if staged_path is not None else None

    if not raw_bytes and not eff_prompt:
        if is_htmx:
            locations = await InventoryService.list_locations(session)
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            cat_paths = await InventoryService.build_category_paths(session, locale=locale)
            ctx = await _base_context(
                request,
                session,
                current_user,
                active_nav="capture",
                capture_error=t_fn("capture.error_empty_input"),
                locations=locations,
                loc_crumbs=loc_crumbs,
                cat_paths=cat_paths,
                preselected_location_id=loc_int,
            )
            return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        return RedirectResponse(url=f"/items/capture?error=empty{loc_err_qs}", status_code=303)

    processed_img: ProcessedCaptureImage | None = None
    if raw_bytes:
        try:
            processed_img = ImageService.normalize_and_compress(raw_bytes)
        except Exception:
            if not eff_prompt:
                if is_htmx:
                    locations = await InventoryService.list_locations(session)
                    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
                    cat_paths = await InventoryService.build_category_paths(session)
                    ctx = await _base_context(
                        request,
                        session,
                        current_user,
                        active_nav="capture",
                        capture_error=t_fn("capture.error_invalid_image"),
                        locations=locations,
                        loc_crumbs=loc_crumbs,
                        cat_paths=cat_paths,
                        preselected_location_id=loc_int,
                    )
                    return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
                return RedirectResponse(url=f"/items/capture?error=invalid_image{loc_err_qs}", status_code=303)

    await AiJobService.consume_for_user(session, current_user.id)
    await AiJobService.clear_persisted_session_for_user(session, current_user.id)

    clean_prov_override = (
        provider_override.strip()
        if provider_override.strip() in ("openai_compatible", "gemini", "anthropic")
        else None
    )
    clean_model_override = model_override.strip() or None
    eff_plugin = _normalize_capture_domain(
        plugin_type.strip() or (prev_job.plugin_type if prev_job else "electronics")
    )

    job = AiJobService.start_job(
        user_id=current_user.id,
        prompt_text=eff_prompt,
        plugin_type=eff_plugin,
        storage_location_id=loc_int,
        target_language=target_lang,  # type: ignore[arg-type]
        staged_image_url=eff_staged_url or None,
        image_meta=processed_img,
        image_bytes=processed_img.jpeg_bytes if processed_img else None,
        provider_override=clean_prov_override,
        model_override=clean_model_override,
    )

    if is_htmx:
        locations = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        cat_paths = await InventoryService.build_category_paths(session, locale=locale)
        placeholder = _build_analyzing_placeholder_draft(t_fn, plugin_type=eff_plugin)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            capture_domain=eff_plugin,
            capture_job=job,
            active_ai_job=job,
            ai_job_running=True,
            draft=placeholder,
            draft_items=[placeholder],
            detections=[],
            staged_image_url=eff_staged_url or None,
            image_meta=processed_img,
            prompt_text=eff_prompt,
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=loc_int,
        )
        resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        resp.headers["HX-Trigger"] = json.dumps(
            {"beakerAiJobState": {"running": True, "jobId": job.job_id}}
        )
        return resp
    return RedirectResponse(url=f"/items/capture?job_id={job.job_id}", status_code=303)


@router.post("/items/capture/lookup", response_class=HTMLResponse)
async def capture_lookup_route(
    request: Request,
    query: str = Form(default=""),
    provider: str = Form(default=""),
    plugin_type: str = Form(default="electronics"),
    storage_location_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    """Resolve a code/query via the unified LookupRegistry and render capture_review."""
    from app.services.lookup_service import (
        LookupProviderNotFoundError,
        get_lookup_registry,
        stage_remote_image,
    )

    eff_plugin = _normalize_capture_domain(plugin_type)
    await enforce_plugin_write_access(session, current_user, eff_plugin)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    is_htmx = request.headers.get("HX-Request") == "true"

    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session, locale=locale)

    plugin = get_plugin_loader_service().get_plugin(eff_plugin)
    eff_provider = provider.strip().lower() or (
        plugin.lookup.provider if plugin and plugin.lookup and plugin.lookup.provider else ""
    )
    clean_query = query.strip()

    async def _render_error(msg: str) -> Response:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            capture_domain=eff_plugin,
            capture_error=msg,
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=loc_int,
        )
        tpl = "partials/capture_review.html" if is_htmx else "capture.html"
        return templates.TemplateResponse(request, tpl, ctx)

    if not clean_query:
        return await _render_error(t_fn("capture.error_empty_input"))
    if not eff_provider:
        return await _render_error(t_fn("capture.lookup_no_provider"))

    registry = get_lookup_registry()
    try:
        result = await registry.lookup(session, eff_provider, clean_query, domain=eff_plugin)
    except LookupProviderNotFoundError:
        return await _render_error(t_fn("capture.lookup_no_provider"))

    if not result.found:
        return await _render_error(result.error or t_fn("capture.lookup_not_found"))

    default_unit = plugin.default_unit if plugin else "pcs"
    default_cat = [plugin.display_name] if plugin else [eff_plugin.title()]
    draft = result.to_capture_result(
        eff_plugin,
        default_unit=default_unit,
        default_category_path=default_cat,
    )
    if plugin and plugin.capture.barcode_target:
        target_key = plugin.capture.barcode_target
        if not draft.attributes.get(target_key):
            draft.attributes[target_key] = result.query or clean_query

    eff_staged_url = result.staged_image_url or ""
    if not result.local_image_path and result.image_url:
        local_staged = await stage_remote_image(result.image_url)
        if local_staged:
            eff_staged_url = local_staged

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        capture_domain=eff_plugin,
        draft=draft,
        draft_items=[draft],
        detections=[],
        staged_image_url=eff_staged_url,
        prompt_text=result.query or clean_query,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        preselected_location_id=loc_int,
        lookup_result=result.to_dict(),
    )
    tpl = "partials/capture_review.html" if is_htmx else "capture.html"
    return templates.TemplateResponse(request, tpl, ctx)


@router.post("/items/capture/jobs/dismiss")
async def dismiss_capture_review_route(
    request: Request,
    return_to: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> Response:
    await AiJobService.consume_for_user(session, current_user.id)
    if request.headers.get("HX-Request") == "true":
        locale = await _resolve_view_locale(request, session, current_user)
        locations = await InventoryService.list_locations(session)
        loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
        cat_paths = await InventoryService.build_category_paths(session, locale=locale)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="capture",
            locations=locations,
            loc_crumbs=loc_crumbs,
            cat_paths=cat_paths,
            preselected_location_id=None,
            prefill_value="",
        )
        resp = templates.TemplateResponse(request, "partials/capture_review.html", ctx)
        resp.headers["HX-Trigger"] = json.dumps(
            {"beakerInspectorDismissed": {"userId": current_user.id}}
        )
        return resp
    target_url = return_to.strip()
    if not target_url.startswith("/") or target_url.startswith("//"):
        target_url = "/items/capture"
    return RedirectResponse(url=target_url, status_code=303)


@router.post("/items/capture/analyze", response_class=HTMLResponse)
async def analyze_capture_htmx(
    request: Request,
    prompt_text: str = Form(default=""),
    plugin_type: str = Form(default="electronics"),
    storage_location_id: str = Form(default=""),
    prescan_resistors_json: str = Form(default=""),
    prescan_only: str = Form(default=""),
    auto_llm_on_empty: str = Form(default=""),
    camera_image: UploadFile | None = File(default=None),
    upload_image: UploadFile | None = File(default=None),
    webcam_image_base64: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> HTMLResponse:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    target_lang = "de" if locale == "de" else "en"
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(session, locale=locale)

    raw_bytes: bytes | None = None
    capture_error: str | None = None

    if camera_image is not None and camera_image.filename:
        data = await camera_image.read()
        if data:
            raw_bytes = data
    elif upload_image is not None and upload_image.filename:
        data = await upload_image.read()
        if data:
            raw_bytes = data
    elif webcam_image_base64.strip():
        try:
            raw_bytes = ImageService.decode_data_url(webcam_image_base64)
        except Exception:
            capture_error = t_fn("capture.error_invalid_image")

    if not raw_bytes and not prompt_text.strip() and not capture_error:
        capture_error = t_fn("capture.error_empty_input")

    staged_image_url: str | None = None
    processed_img: ProcessedCaptureImage | None = None
    if raw_bytes and not capture_error:
        try:
            processed_img = ImageService.normalize_and_compress(raw_bytes)
            staged_image_url = ImageService.save_staged_capture(processed_img, raw_bytes=raw_bytes)
        except Exception:
            capture_error = t_fn("capture.error_invalid_image")

    outcome = None
    draft = None
    draft_items: list[Any] = []
    detections: list[Any] = []
    fp_resolved = None
    fp_map: dict[int, dict[str, Any] | None] = {}

    eff_plugin = await enforce_plugin_write_access(
        session, current_user, _normalize_capture_domain(plugin_type)
    )
    if not capture_error or prompt_text.strip():
        eff_auto_llm_sync = await _resolve_auto_llm_on_empty(session, auto_llm_on_empty)
        prescan_outcome = (
            _build_prescan_resistor_outcome(prescan_resistors_json, cat_paths)
            if eff_plugin == "electronics"
            else None
        )
        if prescan_outcome is not None:
            outcome = prescan_outcome
        elif staged_image_url and not eff_auto_llm_sync:
            outcome = _build_empty_offline_inspector_outcome(t_fn, plugin_type=eff_plugin)
        else:
            plugin_kw = {"plugin_type": eff_plugin} if eff_plugin != "electronics" else {}
            llm_outcome = await LLMService.capture_multimodal(
                session=session,
                prompt_text=prompt_text,
                image_bytes=processed_img.jpeg_bytes if processed_img else None,
                mime_type="image/jpeg",
                target_language=target_lang,  # type: ignore[arg-type]
                **plugin_kw,
            )
            outcome = llm_outcome
        draft = outcome.result
        draft_items = outcome.items
        detections = outcome.detections
        fp_srv = get_footprint_service()
        fp_resolved = fp_srv.resolve_one(
            draft.attributes.get("footprint") or draft.attributes.get("package")
        )
        for idx, ditem in enumerate(draft_items):
            fp_map[idx] = fp_srv.resolve_one(
                ditem.attributes.get("footprint") or ditem.attributes.get("package")
            )
        sync_job = await AiJobService.register_completed_job(
            session,
            user_id=current_user.id,
            prompt_text=prompt_text,
            plugin_type=draft.plugin_type or eff_plugin,
            storage_location_id=loc_int,
            target_language=target_lang,  # type: ignore[arg-type]
            staged_image_url=staged_image_url,
            image_meta=processed_img,
            outcome=outcome,
            fp_resolved=fp_resolved,
            fp_map=fp_map,
        )
    else:
        sync_job = None

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="capture",
        capture_domain=(draft.plugin_type if draft and draft.plugin_type else eff_plugin),
        capture_job=sync_job,
        prompt_text=prompt_text,
        outcome=outcome,
        draft=draft,
        draft_items=draft_items,
        detections=detections,
        fp_resolved=fp_resolved,
        fp_map=fp_map,
        staged_image_url=staged_image_url,
        image_meta=processed_img,
        capture_error=capture_error,
        locations=locations,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        preselected_location_id=loc_int,
        prefill_value="",
    )
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(request, "partials/capture_review.html", ctx)
    return templates.TemplateResponse(request, "capture.html", ctx)


@router.post("/items/capture/analyze-crop")
async def capture_analyze_crop_endpoint(
    payload: CropAnalyzeRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> dict[str, Any]:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    target_lang = "de" if locale == "de" else "en"

    try:
        cropped = ImageService.crop_staged_region(
            payload.staged_image_url,
            x=payload.x,
            y=payload.y,
            w=payload.w,
            h=payload.h,
            padding=payload.padding,
            rotation_deg=payload.rotation_deg,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to crop region: {exc}") from exc

    hint = payload.prompt_hint.strip()
    eff_crop_plugin = await enforce_plugin_write_access(
        session, current_user, _normalize_capture_domain(payload.plugin_type)
    )
    crop_plugin_kw = {"plugin_type": eff_crop_plugin} if eff_crop_plugin != "electronics" else {}
    outcome = await LLMService.capture_multimodal(
        session=session,
        prompt_text=hint,
        image_bytes=cropped.jpeg_bytes,
        mime_type="image/jpeg",
        target_language=target_lang,  # type: ignore[arg-type]
        record_usage=True,
        is_crop=True,
        **crop_plugin_kw,
    )
    draft = outcome.result
    resolved_plugin = draft.plugin_type or eff_crop_plugin
    fp_srv = get_footprint_service()
    fp_resolved = (
        fp_srv.resolve_one(draft.attributes.get("footprint") or draft.attributes.get("package"))
        if resolved_plugin == "electronics"
        else None
    )
    resolved_fp_id = (
        ((fp_resolved.get("id") if fp_resolved else "") or str(draft.attributes.get("footprint") or ""))
        if resolved_plugin == "electronics"
        else ""
    )
    attrs = dict(draft.attributes or {})
    if resolved_fp_id and not attrs.get("footprint"):
        attrs["footprint"] = resolved_fp_id

    return {
        "ok": True,
        "ocr_text": draft.ocr_text or "",
        "suggested_name": draft.suggested_name,
        "description": draft.description,
        "category_slug": draft.category_slug or "",
        "category_path": draft.category_path,
        "category_path_str": " > ".join(draft.category_path),
        "suggested_category_en": draft.suggested_category_en or "",
        "suggested_category_de": draft.suggested_category_de or "",
        "is_new_category": draft.is_new_category,
        "suggested_unit": draft.suggested_unit,
        "attributes": attrs,
        "confidence": draft.confidence,
        "plugin_type": resolved_plugin,
        "fill_level": draft.fill_level or attrs.get("fill_level") or ("FULL" if _is_fill_level_domain(resolved_plugin) else None),
        "footprint_resolved": {
            "id": resolved_fp_id,
            "image_url": fp_resolved.get("image_url", "") if fp_resolved else "",
            "library": fp_resolved.get("library", "") if fp_resolved else "",
        },
        "telemetry": {
            "provider_used": outcome.provider_used,
            "latency_ms": outcome.latency_ms,
            "prompt_tokens": outcome.prompt_tokens,
            "completion_tokens": outcome.completion_tokens,
            "total_tokens": outcome.total_tokens,
            "used_fallback": outcome.used_fallback,
            "warning": outcome.warning,
        },
    }


@router.post("/items/create")
async def create_item_form(
    request: Request,
    background_tasks: BackgroundTasks,
    name: str = Form(...),
    plugin_type: str = Form(default="electronics"),
    description: str = Form(default=""),
    category_id: str = Form(default=""),
    category_slug: str = Form(default=""),
    category_path_str: str = Form(default=""),
    suggested_category_en: str = Form(default=""),
    suggested_category_de: str = Form(default=""),
    approve_new_category: str = Form(default="true"),
    unit: str = Form(default="pcs"),
    min_quantity: float = Form(default=0.0),
    storage_location_id: str = Form(default=""),
    initial_quantity: float = Form(default=1.0),
    fill_level: str = Form(default=""),
    attr_component_class: str = Form(default=""),
    attr_value: str = Form(default=""),
    attr_footprint: str = Form(default=""),
    attr_package: str = Form(default=""),
    attr_mpn: str = Form(default=""),
    attr_manufacturer: str = Form(default=""),
    attr_voltage: str = Form(default=""),
    attr_datasheet_url: str = Form(default=""),
    attr_thread: str = Form(default=""),
    attr_length: str = Form(default=""),
    attr_standard: str = Form(default=""),
    attr_material: str = Form(default=""),
    attr_head_type: str = Form(default=""),
    attr_drive: str = Form(default=""),
    staged_image_url: str = Form(default=""),
    ocr_text: str = Form(default=""),
    bbox_json: str = Form(default=""),
    contribute_to_partlens: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> RedirectResponse:
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    cat_parts = [
        p.strip()
        for p in category_path_str.replace("›", ">").replace("/", ">").split(">")
        if p.strip()
    ]
    can_approve = (
        approve_new_category.lower() in ("true", "1", "on", "yes")
        and current_user.has_permission("ai:approve_category")
    )

    override_bytes: bytes | None = None
    if photo is not None and photo.filename:
        raw_override = await photo.read()
        if raw_override:
            override_bytes = raw_override

    try:
        img_path = ImageService.finalize_item_image(
            staged_url=staged_image_url.strip() or None,
            new_upload_bytes=override_bytes,
        )
    except Exception:
        img_path = ImageService.finalize_item_image(staged_url=staged_image_url.strip() or None)

    fastener_attrs = {
        "thread": attr_thread.strip(),
        "length": attr_length.strip(),
        "standard": attr_standard.strip(),
        "material": attr_material.strip(),
        "head_type": attr_head_type.strip(),
        "drive": attr_drive.strip(),
    }
    eff_plugin = _resolve_saved_item_plugin(
        plugin_type,
        category_slug,
        cat_parts,
        fastener_attrs,
    )
    await enforce_plugin_write_access(session, current_user, eff_plugin)
    if eff_plugin == "fasteners":
        attrs = {k: v for k, v in fastener_attrs.items() if v}
    elif eff_plugin not in ("electronics", "filament", "literature"):
        form_data = await request.form()
        plugin_def = get_plugin_loader_service().get_plugin(eff_plugin)
        attrs = {}
        if plugin_def is not None:
            for attr_def in plugin_def.attributes:
                raw_v = str(form_data.get(f"attr_{attr_def.key}") or "").strip()
                if raw_v:
                    attrs[attr_def.key] = raw_v
        for fk, fv in form_data.items():
            if fk.startswith("attr_") and not fk.startswith("attr_component_") and str(fv or "").strip():
                k_clean = fk.removeprefix("attr_").strip()
                if k_clean and k_clean not in attrs:
                    attrs[k_clean] = str(fv).strip()
    else:
        attrs = {
            "component_class": attr_component_class.strip(),
            "value": attr_value.strip(),
            "footprint": attr_footprint.strip(),
            "package": attr_package.strip(),
            "mpn": attr_mpn.strip(),
            "manufacturer": attr_manufacturer.strip(),
            "voltage": attr_voltage.strip(),
            "datasheet_url": attr_datasheet_url.strip(),
        }
    parsed_fill = _parse_fill_level_opt(
        fill_level,
        default_for_fasteners=_is_fill_level_domain(eff_plugin),
    )

    crop_url: str | None = None
    if img_path and bbox_json.strip():
        try:
            raw_b = json.loads(bbox_json)
            if isinstance(raw_b, list) and len(raw_b) == 4:
                ymin, xmin, ymax, xmax = [float(x) for x in raw_b]
                crop_url = ImageService.save_cropped_preview(
                    img_path,
                    x=xmin,
                    y=ymin,
                    w=max(0.02, xmax - xmin),
                    h=max(0.02, ymax - ymin),
                )
        except Exception:
            crop_url = None

    eff_preview_mode = (
        (ItemPreviewMode.CROP if crop_url else (ItemPreviewMode.UPLOAD if img_path else ItemPreviewMode.FOOTPRINT))
        if eff_plugin != "electronics"
        else ItemPreviewMode.FOOTPRINT
    )
    item = await InventoryService.create_item(
        session,
        name=name,
        user_id=current_user.id,
        plugin_type=eff_plugin,
        description=description,
        category_id=cat_int,
        category_slug=category_slug.strip() or None,
        category_path=cat_parts or None,
        suggested_category_en=suggested_category_en.strip() or None,
        suggested_category_de=suggested_category_de.strip() or None,
        allow_create_category=can_approve,
        unit=unit,
        min_quantity=min_quantity,
        storage_location_id=loc_int,
        initial_quantity=initial_quantity,
        fill_level=parsed_fill,
        attributes=attrs,
        image_path=img_path,
        crop_image_path=crop_url,
        preview_mode=eff_preview_mode,
    )
    await AiJobService.consume_for_user(session, current_user.id)

    eff_partlens = await SettingsService.get_effective_partlens_config(session)
    should_contribute = contribute_to_partlens.lower() in ("true", "1", "on", "yes")
    if (
        eff_partlens.enabled
        and current_user.has_permission("dataset:contribute")
        and should_contribute
        and item.image_path
        and item.id is not None
    ):
        summary = await InventoryService.get_item_summary(session, item.id)
        resolved_cats = (
            [p.strip() for p in summary.category_path.split("›") if p.strip()]
            if summary and summary.category_path
            else (cat_parts or ["Electronics"])
        )
        parsed_bbox: list[float] | None = None
        if bbox_json.strip():
            try:
                raw_b = json.loads(bbox_json)
                if isinstance(raw_b, list) and len(raw_b) == 4:
                    parsed_bbox = [float(x) for x in raw_b]
            except Exception:
                parsed_bbox = None
        payload = PartLensSyncService.build_ingest_payload(
            plugin_type=item.plugin_type,
            verified_by_user=current_user.username,
            item_name=item.name,
            category_path=resolved_cats,
            ocr_text=ocr_text.strip() or None,
            attributes=item.attributes or {},
            bbox=parsed_bbox,
        )
        background_tasks.add_task(
            PartLensSyncService.export_verified_sample,
            item_id=item.id,
            image_url=item.image_path,
            payload=payload,
        )

    return RedirectResponse(url=f"/items/{item.id}", status_code=303)


@router.post("/items/create-batch")
async def create_items_batch_form(
    request: Request,
    background_tasks: BackgroundTasks,
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> RedirectResponse:
    form = await request.form()
    staged_image_url = str(form.get("staged_image_url") or "").strip()
    contribute_raw = str(form.get("contribute_to_partlens") or "").strip()
    should_contribute = contribute_raw.lower() in ("true", "1", "on", "yes")

    try:
        item_count = max(0, min(250, int(str(form.get("item_count") or "0"))))
    except ValueError:
        item_count = 0

    override_bytes: bytes | None = None
    if photo is not None and photo.filename:
        raw_override = await photo.read()
        if raw_override:
            override_bytes = raw_override

    try:
        shared_img_path = ImageService.finalize_item_image(
            staged_url=staged_image_url or None,
            new_upload_bytes=override_bytes,
        )
    except Exception:
        shared_img_path = ImageService.finalize_item_image(staged_url=staged_image_url or None)

    settings = get_settings()
    created_ids: list[int] = []
    default_plugin = _normalize_capture_domain(str(form.get("plugin_type") or "electronics"))
    save_as_collection = str(form.get("save_as_collection") or "").strip().lower() in (
        "true",
        "1",
        "on",
        "yes",
    )
    collection_name_raw = str(form.get("collection_name") or "").strip()
    collection_parent_raw = str(form.get("collection_parent_location_id") or "").strip()
    collection_parent_id = int(collection_parent_raw) if collection_parent_raw.isdigit() else None

    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    collection_loc: StorageLocation | None = None
    collection_anns: list[dict[str, Any]] = []
    compartment_seq = 0

    if save_as_collection:
        eff_collection_name = collection_name_raw or t_fn("capture.collection_default_name")
        collection_loc = await InventoryService.create_location(
            session,
            name=eff_collection_name,
            parent_id=collection_parent_id,
            image_path=shared_img_path,
            location_type=LocationType.COLLECTION,
        )

    def _fget(base: str, index: int, default: str = "") -> str:
        val = form.get(f"{base}__{index}")
        if val is None and index == 0 and item_count <= 1:
            val = form.get(base)
        return str(val if val is not None else default)

    for idx in range(item_count):
        inc = _fget("include", idx, "true" if (idx == 0 and item_count == 1 and form.get("include__0") is None) else "").lower()
        if inc not in ("true", "1", "on", "yes"):
            continue
        name = _fget("name", idx).strip()
        if not name:
            continue

        description = _fget("description", idx).strip()
        cat_slug = _fget("category_slug", idx).strip() or None
        sugg_cat_en = _fget("suggested_category_en", idx).strip() or None
        sugg_cat_de = _fget("suggested_category_de", idx).strip() or None
        cat_str = _fget("category_path_str", idx)
        cat_parts = [
            p.strip()
            for p in cat_str.replace("›", ">").replace("/", ">").split(">")
            if p.strip()
        ]
        approve_raw = _fget("approve_new_category", idx, "true")
        can_approve = (
            approve_raw.lower() in ("true", "1", "on", "yes")
            and current_user.has_permission("ai:approve_category")
        )

        loc_str = _fget("storage_location_id", idx).strip()
        loc_int = int(loc_str) if loc_str.isdigit() else None

        try:
            init_qty = max(0.0, float(_fget("initial_quantity", idx, "1") or "1"))
        except ValueError:
            init_qty = 1.0
        try:
            min_qty = max(0.0, float(_fget("min_quantity", idx, "0") or "0"))
        except ValueError:
            min_qty = 0.0

        unit = _fget("unit", idx, "pcs").strip() or "pcs"
        fastener_attrs = {
            "thread": _fget("attr_thread", idx).strip(),
            "length": _fget("attr_length", idx).strip(),
            "standard": _fget("attr_standard", idx).strip(),
            "material": _fget("attr_material", idx).strip(),
            "head_type": _fget("attr_head_type", idx).strip(),
            "drive": _fget("attr_drive", idx).strip(),
        }
        item_plugin = _resolve_saved_item_plugin(
            _fget("plugin_type", idx, default_plugin),
            cat_slug,
            cat_parts,
            fastener_attrs,
        )
        await enforce_plugin_write_access(session, current_user, item_plugin)
        if item_plugin == "fasteners":
            attrs = {k: v for k, v in fastener_attrs.items() if v}
        elif item_plugin not in ("electronics", "filament", "literature"):
            plugin_def = get_plugin_loader_service().get_plugin(item_plugin)
            attrs = {}
            if plugin_def is not None:
                for attr_def in plugin_def.attributes:
                    raw_v = _fget(f"attr_{attr_def.key}", idx).strip()
                    if raw_v:
                        attrs[attr_def.key] = raw_v
        else:
            attrs = {
                "component_class": _fget("attr_component_class", idx).strip(),
                "value": _fget("attr_value", idx).strip(),
                "footprint": _fget("attr_footprint", idx).strip(),
                "package": _fget("attr_package", idx).strip(),
                "mpn": _fget("attr_mpn", idx).strip(),
                "manufacturer": _fget("attr_manufacturer", idx).strip(),
                "voltage": _fget("attr_voltage", idx).strip(),
                "datasheet_url": _fget("attr_datasheet_url", idx).strip(),
            }
        parsed_fill = _parse_fill_level_opt(
            _fget("fill_level", idx),
            default_for_fasteners=_is_fill_level_domain(item_plugin),
        )
        ocr_val = _fget("ocr_text", idx).strip()
        bbox_raw_str = _fget("bbox_json", idx).strip()
        batch_crop_url: str | None = None
        parsed_coords: tuple[float, float, float, float] | None = None
        if bbox_raw_str:
            try:
                raw_b = json.loads(bbox_raw_str)
                if isinstance(raw_b, list) and len(raw_b) == 4:
                    ymin, xmin, ymax, xmax = [max(0.0, min(1.0, float(x))) for x in raw_b]
                    parsed_coords = (ymin, xmin, ymax, xmax)
                    if shared_img_path:
                        batch_crop_url = ImageService.save_cropped_preview(
                            shared_img_path,
                            x=xmin,
                            y=ymin,
                            w=max(0.02, xmax - xmin),
                            h=max(0.02, ymax - ymin),
                        )
            except Exception:
                batch_crop_url = None

        eff_target_loc_id = loc_int
        child_bin_id: int | None = None
        if collection_loc is not None and collection_loc.id is not None:
            compartment_seq += 1
            if parsed_coords is not None:
                c_ymin, c_xmin, c_ymax, c_xmax = parsed_coords
                bx = round(max(0.0, min(0.99, c_xmin)), 4)
                by = round(max(0.0, min(0.99, c_ymin)), 4)
                bw = round(max(0.01, min(1.0 - bx, c_xmax - c_xmin)), 4)
                bh = round(max(0.01, min(1.0 - by, c_ymax - c_ymin)), 4)
            else:
                bx, by, bw, bh = 0.05, 0.05, 0.25, 0.25
                c_ymin, c_xmin, c_ymax, c_xmax = by, bx, round(by + bh, 4), round(bx + bw, 4)

            bin_prefix = t_fn("capture.collection_compartment_prefix", num=compartment_seq)
            child_bin_name = f"{bin_prefix} — {name}"[:120]
            child_bin = await InventoryService.create_location(
                session,
                name=child_bin_name,
                parent_id=collection_loc.id,
                description="bin",
                image_path=batch_crop_url or shared_img_path,
                location_type=LocationType.STANDARD,
                visual_bbox={
                    "x": bx,
                    "y": by,
                    "w": bw,
                    "h": bh,
                    "ymin": round(c_ymin, 4),
                    "xmin": round(c_xmin, 4),
                    "ymax": round(c_ymax, 4),
                    "xmax": round(c_xmax, 4),
                },
            )
            child_bin_id = child_bin.id
            eff_target_loc_id = child_bin.id

        eff_preview_mode = (
            (
                ItemPreviewMode.CROP
                if batch_crop_url
                else (ItemPreviewMode.UPLOAD if shared_img_path else ItemPreviewMode.FOOTPRINT)
            )
            if item_plugin != "electronics"
            else ItemPreviewMode.FOOTPRINT
        )
        item = await InventoryService.create_item(
            session,
            name=name,
            user_id=current_user.id,
            plugin_type=item_plugin,
            description=description,
            category_slug=cat_slug,
            category_path=cat_parts or None,
            suggested_category_en=sugg_cat_en,
            suggested_category_de=sugg_cat_de,
            allow_create_category=can_approve,
            unit=unit,
            min_quantity=min_qty,
            storage_location_id=eff_target_loc_id,
            initial_quantity=init_qty,
            fill_level=parsed_fill,
            attributes=attrs,
            image_path=shared_img_path,
            crop_image_path=batch_crop_url,
            preview_mode=eff_preview_mode,
        )
        if item.id is not None:
            created_ids.append(item.id)
            if collection_loc is not None and collection_loc.id is not None:
                if parsed_coords is not None:
                    a_ymin, a_xmin, a_ymax, a_xmax = parsed_coords
                    ax = round(max(0.0, min(0.99, a_xmin)), 4)
                    ay = round(max(0.0, min(0.99, a_ymin)), 4)
                    aw = round(max(0.01, min(1.0 - ax, a_xmax - a_xmin)), 4)
                    ah = round(max(0.01, min(1.0 - ay, a_ymax - a_ymin)), 4)
                else:
                    ax, ay, aw, ah = 0.05, 0.05, 0.25, 0.25
                collection_anns.append(
                    {
                        "id": uuid.uuid4().hex[:12],
                        "x": ax,
                        "y": ay,
                        "w": aw,
                        "h": ah,
                        "item_id": item.id,
                        "bin_location_id": child_bin_id,
                        "fill_level": parsed_fill.value if parsed_fill else None,
                        "label": item.name,
                        "code": item.code or f"ITM-{item.id}",
                    }
                )

        eff_partlens = await SettingsService.get_effective_partlens_config(session)
        if (
            eff_partlens.enabled
            and current_user.has_permission("dataset:contribute")
            and should_contribute
            and item.image_path
            and item.id is not None
        ):
            parsed_bbox: list[float] | None = None
            if bbox_raw_str:
                try:
                    b_arr = json.loads(bbox_raw_str)
                    if isinstance(b_arr, list) and len(b_arr) == 4:
                        parsed_bbox = [float(x) for x in b_arr]
                except Exception:
                    parsed_bbox = None
            summary = await InventoryService.get_item_summary(session, item.id)
            resolved_cats = (
                [p.strip() for p in summary.category_path.split("›") if p.strip()]
                if summary and summary.category_path
                else (cat_parts or ["Electronics"])
            )
            payload = PartLensSyncService.build_ingest_payload(
                plugin_type=item.plugin_type,
                verified_by_user=current_user.username,
                item_name=item.name,
                category_path=resolved_cats,
                ocr_text=ocr_val or None,
                attributes=item.attributes or {},
                bbox=parsed_bbox,
            )
            background_tasks.add_task(
                PartLensSyncService.export_verified_sample,
                item_id=item.id,
                image_url=item.image_path,
                payload=payload,
            )

    if collection_loc is not None and collection_loc.id is not None:
        refreshed_col = await session.get(StorageLocation, collection_loc.id)
        if refreshed_col is not None:
            refreshed_col.collection_annotations = collection_anns
            await session.commit()

    await AiJobService.consume_for_user(session, current_user.id)
    if collection_loc is not None and collection_loc.id is not None:
        return RedirectResponse(url=f"/locations/{collection_loc.id}", status_code=303)
    if len(created_ids) == 1:
        return RedirectResponse(url=f"/items/{created_ids[0]}", status_code=303)
    if len(created_ids) > 1:
        return RedirectResponse(url=f"/?batch_created={len(created_ids)}", status_code=303)
    return RedirectResponse(url="/items/capture", status_code=303)


async def _render_inventory_row_response(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    item_id: int,
) -> HTMLResponse:
    """Render a single inventory table row partial for HTMX updates."""
    locale = await _resolve_view_locale(request, session, current_user)
    summary = await InventoryService.get_item_summary(session, item_id, locale=locale)
    if summary is None:
        raise HTTPException(status_code=404, detail="Item not found")
    row_domain = (summary.item.plugin_type or "electronics").strip().lower()
    row_plugin = get_plugin_loader_service().get_plugin(row_domain)
    plugin_cols = get_plugin_loader_service().get_table_columns(
        row_domain,
        get_i18n_service().make_translator(locale),
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        s=summary,
        selected_domain=row_domain,
        selected_plugin=row_plugin,
        plugin_table_columns=plugin_cols,
        printer_names=(
            await SettingsService.get_bambu_printer_name_map(session)
            if row_domain == "filament"
            else {}
        ),
        item_ratings_map=(
            await RatingService.get_summaries_for_items(
                session,
                [item_id],
                user_id=current_user.id,
                default_max=get_plugin_loader_service().get_rating_max(row_domain),
            )
            if get_plugin_loader_service().has_rating(row_domain)
            else {}
        ),
    )
    return templates.TemplateResponse(request, "partials/inventory_item_row.html", ctx)


async def _render_item_drawer_response(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    item_id: int,
    *,
    item_saved: bool = False,
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    summary = await InventoryService.get_item_summary(session, item_id, locale=locale)
    if summary is None:
        raise HTTPException(status_code=404, detail="Item not found")

    fp_resolved = get_footprint_service().resolve_one(
        (summary.item.attributes or {}).get("footprint")
        or (summary.item.attributes or {}).get("package")
    )
    item_qr_svg = QrService.generate_svg(
        summary.item.code or f"BKR:ITEM:{item_id}",
        box_size=3,
        border=1,
    )
    category_path = await InventoryService.resolve_category_chain(
        session,
        summary.item.category_id,
        locale=locale,
    )
    contextual_tools = get_tool_loader_service().match_tools_for_category(
        category_path,
        plugin_type=summary.item.plugin_type,
        user=current_user,
        t=get_i18n_service().make_translator(locale),
    )
    from app.services.item_event_service import ItemEventService

    recent_tx = await InventoryService.list_recent_transactions(session, limit=6, item_id=item_id)
    item_timeline = await ItemEventService.list_timeline(session, item_id=item_id, limit=30)
    all_locs = await InventoryService.list_locations(session)
    by_loc_id = {loc.id: loc for loc in all_locs if loc.id is not None}
    stock_spotlights: dict[int, dict[str, Any]] = {}
    for _st, loc_used, _crumb in summary.stocks:
        if loc_used.id is not None:
            resolved_loc = by_loc_id.get(loc_used.id) or loc_used
            sp = InventoryService.resolve_location_spotlight(
                by_loc_id,
                resolved_loc,
                item_id=item_id,
            )
            if sp is not None:
                stock_spotlights[loc_used.id] = sp
    primary_spotlight = (
        stock_spotlights.get(summary.stocks[0][1].id or 0)
        if summary.stocks
        else None
    )
    await WikiIndexService.sync_all(session)
    linked_wiki_pages = await WikiIndexService.get_pages_for_entity(
        session,
        WikiTargetType.ITEM.value,
        item_id,
        current_user=current_user,
    )
    can_write_wiki = (
        current_user.role.name != "guest"
        and current_user.has_any_permission("wiki:write", "item:create", "item:update", "system:admin")
    )
    current_url = request.headers.get("HX-Current-URL") or request.headers.get("referer") or ""
    current_path = urlsplit(current_url).path.rstrip("/") if current_url else ""
    is_on_item_detail_page = current_path == f"/items/{item_id}"
    from app.services.distributors.config import get_effective_distributor_config

    loc_crumbs: dict[int, str] = {}
    for lid in by_loc_id:
        parts: list[str] = []
        visited: set[int] = set()
        curr = by_loc_id.get(lid)
        while curr is not None and curr.id is not None and curr.id not in visited:
            visited.add(curr.id)
            parts.append(curr.name)
            curr = by_loc_id.get(curr.parent_id) if curr.parent_id else None
        loc_crumbs[lid] = " › ".join(reversed(parts))

    distributor_cfg = await get_effective_distributor_config(session)
    item_delete_impact = await InventoryService.get_item_delete_impact(session, item_id)
    t_drawer = get_i18n_service().make_translator(locale)
    drawer_plugin = get_plugin_loader_service().get_plugin(summary.item.plugin_type)
    drawer_form_fields = get_plugin_loader_service().get_form_fields(
        summary.item.plugin_type,
        t=t_drawer,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        summary=summary,
        item=summary.item,
        item_plugin=drawer_plugin,
        item_form_fields=drawer_form_fields,
        item_rating_summary=(
            await RatingService.get_summary(
                session,
                item_id,
                user_id=current_user.id,
                max_score=get_plugin_loader_service().get_rating_max(summary.item.plugin_type),
            )
            if get_plugin_loader_service().has_rating(summary.item.plugin_type)
            else None
        ),
        item_delete_impact=item_delete_impact,
        category_path=category_path,
        contextual_tools=contextual_tools,
        fp_resolved=fp_resolved,
        item_qr_svg=item_qr_svg,
        distributor_cfg=distributor_cfg,
        item_saved=item_saved,
        is_on_item_detail_page=is_on_item_detail_page,
        recent_transactions=recent_tx,
        item_timeline=item_timeline,
        item_event_types=ItemEventService.MANUAL_EVENT_TYPES,
        linked_wiki_pages=linked_wiki_pages,
        can_write_wiki=can_write_wiki,
        stock_spotlights=stock_spotlights,
        primary_spotlight=primary_spotlight,
        locations=all_locs,
        loc_crumbs=loc_crumbs,
        user_names=(
            await _active_user_names(session)
            if (drawer_plugin and drawer_plugin.capabilities.lending)
            else {}
        ),
    )
    return templates.TemplateResponse(request, "partials/item_detail_drawer.html", ctx)


@router.get("/items/{item_id}/drawer", response_class=HTMLResponse)
async def item_detail_drawer_partial(
    item_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    return await _render_item_drawer_response(
        request,
        session,
        current_user,
        item_id,
    )


@router.post("/items/{item_id}/update")
async def update_item_form(
    item_id: int,
    request: Request,
    name: str = Form(...),
    description: str = Form(default=""),
    category_id: str = Form(default=""),
    category_path_str: str = Form(default=""),
    approve_new_category: str = Form(default="true"),
    unit: str | None = Form(default=None),
    min_quantity: str = Form(default=""),
    preview_mode: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:update", "location:manage")
    ),
) -> Response:
    await _enforce_view_item_write(session, current_user, item_id)
    existing_item = await session.get(Item, item_id)
    if existing_item is None:
        raise HTTPException(status_code=404, detail="Item not found")

    form_data = await request.form()
    cat_int = int(category_id) if category_id.strip().isdigit() else None
    cat_parts = [
        p.strip()
        for p in category_path_str.replace("›", ">").replace("/", ">").split(">")
        if p.strip()
    ]
    can_approve = (
        approve_new_category.lower() in ("true", "1", "on", "yes")
        and current_user.has_permission("ai:approve_category")
    )
    img_path = await _save_upload(photo, prefix=f"item{item_id}")
    eff_domain = (existing_item.plugin_type or "electronics").strip().lower()
    attrs: dict[str, Any] = {}
    for k, v in form_data.items():
        if k.startswith("attr_") and isinstance(v, str):
            sub_key = k.removeprefix("attr_")
            val = v.strip()
            if eff_domain == "literature" and sub_key == "pages" and val.isdigit():
                attrs[sub_key] = int(val)
            elif eff_domain == "literature" and sub_key == "tags":
                from app.services.literature_service import normalize_literature_tags

                attrs[sub_key] = normalize_literature_tags(val)
            elif eff_domain == "filament" and sub_key == "default_storage_location_id":
                attrs[sub_key] = int(val) if (val.isdigit() and int(val) > 0) else None
            elif eff_domain == "filament" and sub_key in ("diameter_mm", "tare_weight_g", "gross_weight_g", "net_weight_g") and val:
                try:
                    attrs[sub_key] = float(val.replace(",", "."))
                except ValueError:
                    attrs[sub_key] = val
            else:
                attrs[sub_key] = val

    if eff_domain == "literature":
        attrs["short_description"] = description.strip()
        if "lent_to_user_id" in form_data:
            raw_lent = str(form_data.get("lent_to_user_id") or "").strip()
            if raw_lent == "":
                existing_item.lent_to_user_id = None
            elif raw_lent.isdigit():
                existing_item.lent_to_user_id = int(raw_lent)

    if _is_fill_level_domain(eff_domain) and "fill_level" in form_data:
        raw_fill = str(form_data.get("fill_level") or "").strip().upper()
        if raw_fill in ("FULL", "MEDIUM", "LOW", "EMPTY"):
            stock_row = (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == item_id).order_by(ItemStock.id.asc())
                )
            ).scalars().first()
            if stock_row is not None:
                stock_row.fill_level = FillLevel(raw_fill)
            else:
                attrs["fill_level"] = raw_fill

    parsed_min_qty = existing_item.min_quantity
    if min_quantity.strip():
        try:
            parsed_min_qty = max(0.0, float(min_quantity.replace(",", ".")))
        except ValueError:
            pass
    eff_unit = unit.strip() if (unit is not None and unit.strip()) else existing_item.unit

    parsed_pm: ItemPreviewMode | None = None
    if preview_mode.strip().upper() in ("FOOTPRINT", "CROP", "UPLOAD"):
        parsed_pm = ItemPreviewMode(preview_mode.strip().upper())

    try:
        await InventoryService.update_item(
            session,
            item_id,
            name=name,
            description=description,
            category_id=cat_int,
            category_path=cat_parts if (cat_int is None and category_path_str.strip()) else None,
            allow_create_category=can_approve,
            unit=eff_unit,
            min_quantity=parsed_min_qty,
            attributes=attrs,
            image_path=img_path,
            preview_mode=parsed_pm,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc).lower() else 400,
            detail=str(exc),
        ) from exc

    if request.headers.get("HX-Request") == "true":
        resp = await _render_item_drawer_response(
            request,
            session,
            current_user,
            item_id,
            item_saved=True,
        )
        resp.headers["HX-Trigger"] = "beakerItemUpdated"
        return resp
    return RedirectResponse(url=f"/items/{item_id}?saved=1", status_code=303)


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail_view(
    item_id: int,
    request: Request,
    edit: str | None = Query(default=None),
    saved: int = Query(default=0),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    summary = await InventoryService.get_item_summary(session, item_id, locale=locale)
    if summary is None:
        raise HTTPException(status_code=404, detail="Item not found")

    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    cat_paths = await InventoryService.build_category_paths(
        session,
        locale=locale,
        plugin_type=summary.item.plugin_type,
    )
    category_path = await InventoryService.resolve_category_chain(
        session,
        summary.item.category_id,
        locale=locale,
    )
    contextual_tools = get_tool_loader_service().match_tools_for_category(
        category_path,
        plugin_type=summary.item.plugin_type,
        user=current_user,
        t=get_i18n_service().make_translator(locale),
    )
    fp_resolved = get_footprint_service().resolve_one(
        (summary.item.attributes or {}).get("footprint")
        or (summary.item.attributes or {}).get("package")
    )
    qr_svg = QrService.generate_svg(summary.item.code or f"BKR:ITEM:{item_id}", box_size=6, border=2)
    recent_tx = await InventoryService.list_recent_transactions(session, limit=10, item_id=item_id)
    await WikiIndexService.sync_all(session)
    linked_wiki_pages = await WikiIndexService.get_pages_for_entity(
        session,
        WikiTargetType.ITEM.value,
        item_id,
        current_user=current_user,
    )
    can_write_wiki = (
        current_user.role.name != "guest"
        and current_user.has_any_permission("wiki:write", "item:create", "item:update", "system:admin")
    )
    can_edit = current_user.has_any_permission("item:update", "location:manage")
    is_edit = (
        bool(edit and str(edit).strip().lower() not in ("0", "false", "no", "off"))
        and can_edit
    )
    by_loc_id = {loc.id: loc for loc in locations if loc.id is not None}
    stock_spotlights: dict[int, dict[str, Any]] = {}
    for _st, loc_used, _crumb in summary.stocks:
        if loc_used.id is not None:
            resolved_loc = by_loc_id.get(loc_used.id) or loc_used
            sp = InventoryService.resolve_location_spotlight(
                by_loc_id,
                resolved_loc,
                item_id=item_id,
            )
            if sp is not None:
                stock_spotlights[loc_used.id] = sp
    primary_spotlight = (
        stock_spotlights.get(summary.stocks[0][1].id or 0)
        if summary.stocks
        else None
    )

    from app.services.distributors.config import get_effective_distributor_config

    distributor_cfg = await get_effective_distributor_config(session)
    item_delete_impact = await InventoryService.get_item_delete_impact(session, item_id)
    t_detail = get_i18n_service().make_translator(locale)
    detail_plugin = get_plugin_loader_service().get_plugin(summary.item.plugin_type)
    detail_form_fields = get_plugin_loader_service().get_form_fields(
        summary.item.plugin_type,
        t=t_detail,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="inventory",
        summary=summary,
        item=summary.item,
        item_plugin=detail_plugin,
        item_form_fields=detail_form_fields,
        item_delete_impact=item_delete_impact,
        category_path=category_path,
        contextual_tools=contextual_tools,
        locations=locations,
        distributor_cfg=distributor_cfg,
        loc_crumbs=loc_crumbs,
        cat_paths=cat_paths,
        fp_resolved=fp_resolved,
        qr_svg=qr_svg,
        recent_transactions=recent_tx,
        edit_mode=is_edit,
        item_saved=bool(saved),
        linked_wiki_pages=linked_wiki_pages,
        can_write_wiki=can_write_wiki,
        stock_spotlights=stock_spotlights,
        primary_spotlight=primary_spotlight,
        user_names=(
            await _active_user_names(session)
            if (detail_plugin and detail_plugin.capabilities.lending)
            else {}
        ),
        item_rating_summary=(
            await RatingService.get_summary(
                session,
                item_id,
                user_id=current_user.id,
                max_score=get_plugin_loader_service().get_rating_max(summary.item.plugin_type),
            )
            if get_plugin_loader_service().has_rating(summary.item.plugin_type)
            else None
        ),
    )
    return templates.TemplateResponse(request, "item_detail.html", ctx)


@router.post("/items/{item_id}/preview-mode", response_class=HTMLResponse)
async def update_item_preview_mode_htmx(
    item_id: int,
    request: Request,
    preview_mode: str = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:update", "location:manage")
    ),
) -> Response:
    await _enforce_view_item_write(session, current_user, item_id)
    pm_clean = (preview_mode or "FOOTPRINT").strip().upper()
    try:
        mode = ItemPreviewMode(pm_clean)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid preview_mode '{pm_clean}'") from exc

    try:
        await InventoryService.set_item_preview_mode(session, item_id, mode)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if request.headers.get("HX-Request") == "true":
        resp = await _render_item_drawer_response(
            request,
            session,
            current_user,
            item_id,
            item_saved=True,
        )
        resp.headers["HX-Trigger"] = "beakerItemUpdated"
        return resp
    return RedirectResponse(url=f"/items/{item_id}?saved=1", status_code=303)


@router.post("/stocks/adjust", response_class=HTMLResponse)
async def adjust_stock_htmx(
    request: Request,
    item_id: int = Form(...),
    storage_location_id: str = Form(default=""),
    delta: float = Form(default=0.0),
    fill_level: str = Form(default=""),
    view_mode: str = Form(default="location_row"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    await _enforce_view_item_write(session, current_user, item_id)
    loc_raw = storage_location_id.strip()
    loc_int = int(loc_raw) if loc_raw.isdigit() else None
    parsed_fill: FillLevel | None = None
    if fill_level.strip().upper() in ("FULL", "MEDIUM", "LOW", "EMPTY"):
        parsed_fill = FillLevel(fill_level.strip().upper())

    if loc_int is not None:
        await InventoryService.adjust_stock(
            session,
            item_id=item_id,
            storage_location_id=loc_int,
            user_id=current_user.id,
            delta=delta,
            fill_level=parsed_fill,
            reason=TransactionReason.USAGE if delta < 0 else TransactionReason.INVENTORY,
        )
    else:
        await InventoryService.adjust_unassigned_stock(
            session,
            item_id=item_id,
            delta=delta,
        )

    if request.headers.get("HX-Request") != "true":
        referer = request.headers.get("referer") or f"/items/{item_id}"
        return RedirectResponse(url=referer, status_code=303)

    locale = await _resolve_view_locale(request, session, current_user)
    if loc_int is None or view_mode in ("dashboard_card", "dashboard_row", "inventory_row", "item_drawer"):
        summary = await InventoryService.get_item_summary(session, item_id, locale=locale)
        if summary is None:
            return HTMLResponse("")
        if view_mode == "dashboard_row":
            ctx = await _base_context(request, session, current_user, s=summary)
            return templates.TemplateResponse(request, "partials/dashboard_item_row.html", ctx)
        if view_mode == "inventory_row":
            return await _render_inventory_row_response(request, session, current_user, item_id)
        if view_mode == "item_drawer":
            return await _render_item_drawer_response(
                request,
                session,
                current_user,
                item_id,
            )
        ctx = await _base_context(request, session, current_user, s=summary)
        return templates.TemplateResponse(request, "partials/item_card.html", ctx)

    rows = await InventoryService.get_location_stocks(session, loc_int, locale=locale)
    matched = next((r for r in rows if r.item.id == item_id), None)
    if matched is None:
        return HTMLResponse("")
    ctx = await _base_context(request, session, current_user, row=matched)
    return templates.TemplateResponse(request, "partials/location_stock_row.html", ctx)


@router.post("/items/{item_id}/consume", response_class=HTMLResponse)
async def consume_item_capacity(
    item_id: int,
    request: Request,
    amount: float = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("stock:adjust")),
) -> Response:
    await _enforce_view_item_write(session, current_user, item_id)
    if amount <= 0 or amount > 1_000_000:
        raise HTTPException(status_code=422, detail="amount must be between 0 and 1000000")

    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Item not found")

    stock_row = (
        await session.execute(
            select(ItemStock).where(ItemStock.item_id == item_id).order_by(ItemStock.id.asc())
        )
    ).scalars().first()

    plugin = get_plugin_loader_service().get_plugin(item.plugin_type or "")
    rem_attr = plugin.tracking.remaining_attr if (plugin and plugin.tracking) else None
    attrs = dict(item.attributes or {})
    old_rem: float | None = None
    if rem_attr:
        raw_rem = attrs.get(rem_attr)
        if raw_rem is not None and raw_rem != "":
            try:
                old_rem = float(raw_rem)
            except (TypeError, ValueError):
                old_rem = None
        if old_rem is None:
            old_rem = float(stock_row.quantity if stock_row is not None else (item.unassigned_quantity or 0.0))

    if stock_row is not None:
        await InventoryService.adjust_stock(
            session,
            item_id=item_id,
            storage_location_id=stock_row.storage_location_id,
            user_id=current_user.id,
            delta=-amount,
            reason=TransactionReason.USAGE,
        )
    else:
        await InventoryService.adjust_unassigned_stock(
            session,
            item_id=item_id,
            delta=-amount,
        )

    if rem_attr and old_rem is not None:
        item = await session.get(Item, item_id)
        if item is not None:
            attrs = dict(item.attributes or {})
            new_rem = max(0.0, round(old_rem - amount, 4))
            attrs[rem_attr] = int(new_rem) if new_rem.is_integer() else new_rem
            item.attributes = attrs
            await session.commit()

    if request.headers.get("HX-Request") == "true":
        resp = await _render_item_drawer_response(request, session, current_user, item_id)
        resp.headers["HX-Trigger"] = "beakerItemUpdated"
        return resp

    referer = request.headers.get("referer") or f"/items/{item_id}"
    return RedirectResponse(url=referer, status_code=303)


@router.get("/labels/print", response_class=HTMLResponse)
async def print_label_view(
    request: Request,
    entity_type: str = Query(..., alias="type"),
    entity_id: int = Query(..., alias="id"),
    label_format: str = Query(default="", alias="format"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    effective_format = (
        label_format.lower()
        if label_format.lower() in ("62x29mm", "a4")
        else kiosk_cfg.label_default_format
    )
    if entity_type == "location":
        loc = await InventoryService.get_location(session, entity_id)
        if loc is None:
            raise HTTPException(status_code=404, detail="Location not found")
        crumbs = await InventoryService.build_location_breadcrumbs(session)
        code = loc.code or f"BKR:LOC:{loc.id}"
        title = loc.name
        subtitle = crumbs.get(entity_id, loc.name)
        meta_line = loc.description or ""
        back_url = f"/locations/{entity_id}"
    elif entity_type == "item":
        locale = await _resolve_view_locale(request, session, current_user)
        summary = await InventoryService.get_item_summary(session, entity_id, locale=locale)
        if summary is None:
            raise HTTPException(status_code=404, detail="Item not found")
        code = summary.item.code or f"BKR:ITEM:{summary.item.id}"
        title = summary.item.name
        subtitle = summary.category_path
        attrs = summary.item.attributes or {}
        meta_parts = [str(attrs[k]) for k in ("value", "package", "mpn") if attrs.get(k)]
        meta_line = " · ".join(meta_parts)
        back_url = f"/items/{entity_id}"
    else:
        raise HTTPException(status_code=400, detail="Unsupported label type")

    qr_svg = QrService.generate_svg(code, box_size=7, border=1)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="locations",
        entity_type=entity_type,
        entity_id=entity_id,
        label_format=effective_format,
        label_code=code,
        label_title=title,
        label_subtitle=subtitle,
        label_meta=meta_line,
        qr_svg=qr_svg,
        back_url=back_url,
    )
    return templates.TemplateResponse(request, "label_print.html", ctx)


@router.get("/restock", response_class=HTMLResponse)
async def restock_view(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    from app.services.distributors.config import get_effective_distributor_config

    locale = await _resolve_view_locale(request, session, current_user)
    entries = await RestockService.list_restock_items(session, locale=locale)
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    distributor_cfg = await get_effective_distributor_config(session)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="restock",
        entries=entries,
        locations=locations,
        loc_crumbs=loc_crumbs,
        distributor_cfg=distributor_cfg,
    )
    return templates.TemplateResponse(request, "restock.html", ctx)


@router.post("/restock/{item_id}/status")
async def update_restock_status_form(
    item_id: int,
    restock_status: str = Form(...),
    restock_note: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> RedirectResponse:
    await _enforce_view_item_write(session, current_user, item_id)
    status_enum = RestockStatus(restock_status)
    await RestockService.update_status(
        session,
        item_id=item_id,
        restock_status=status_enum,
        restock_note=restock_note,
    )
    return RedirectResponse(url="/restock", status_code=303)


@router.post("/restock/{item_id}/receive")
async def receive_restock_form(
    item_id: int,
    quantity: float = Form(...),
    storage_location_id: str = Form(default=""),
    note: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("restock:manage")),
) -> RedirectResponse:
    await _enforce_view_item_write(session, current_user, item_id)
    loc_int = int(storage_location_id) if storage_location_id.strip().isdigit() else None
    await RestockService.receive_stock(
        session,
        item_id=item_id,
        quantity=quantity,
        user_id=current_user.id,
        storage_location_id=loc_int,
        note=note,
    )
    return RedirectResponse(url="/restock", status_code=303)


def _build_admin_permission_groups(
    all_permissions: tuple[str, ...] | list[str],
) -> list[dict[str, Any]]:
    inv_order = (
        "item:read",
        "item:create",
        "item:update",
        "item:delete",
        "item:restore",
        "item:purge",
        "item:lend",
        "stock:adjust",
        "restock:manage",
    )
    loc_hw_order = ("location:manage", "hardware:trigger", "hardware:configure")
    proj_ai_order = (
        "project:read_public",
        "project:read",
        "project:use",
        "wiki:read",
        "wiki:write",
        "wiki:manage_categories",
        "ai:approve_category",
        "dataset:contribute",
    )
    sys_order = ("user:manage", "role:manage", "system:admin")

    perm_set = set(all_permissions)
    assigned: set[str] = set()

    def _collect(preferred: tuple[str, ...], prefixes: tuple[str, ...]) -> list[str]:
        items: list[str] = []
        for p in preferred:
            if p in perm_set and p not in assigned:
                items.append(p)
                assigned.add(p)
        for p in all_permissions:
            if p not in assigned and p.startswith(prefixes):
                items.append(p)
                assigned.add(p)
        return items

    inv_perms = _collect(inv_order, ("item:", "stock:", "restock:"))
    loc_hw_perms = _collect(loc_hw_order, ("location:", "hardware:"))
    proj_ai_perms = _collect(proj_ai_order, ("project:", "ai:", "dataset:", "wiki:"))
    sys_perms = _collect(sys_order, ("user:", "role:", "system:"))
    for p in all_permissions:
        if p not in assigned:
            sys_perms.append(p)
            assigned.add(p)

    return [
        {
            "key": "inventory",
            "label_key": "admin.perm_group_inventory",
            "icon": "package",
            "permissions": inv_perms,
        },
        {
            "key": "locations_hw",
            "label_key": "admin.perm_group_locations_hw",
            "icon": "lightbulb",
            "permissions": loc_hw_perms,
        },
        {
            "key": "projects_ai",
            "label_key": "admin.perm_group_projects_ai",
            "icon": "sparkles",
            "permissions": proj_ai_perms,
        },
        {
            "key": "users_system",
            "label_key": "admin.perm_group_users_system",
            "icon": "shield",
            "permissions": sys_perms,
        },
    ]


async def _admin_context(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    tab: str = "",
    sub: str = "",
    saved: str = "",
    error: str = "",
    merged: int | None = None,
    translated: int | None = None,
    imported: int | None = None,
    skipped: int | None = None,
    backup_created: str = "",
    saved_theme_name: str = "",
    deleted_theme_name: str = "",
    hardware_results: list[Any] | None = None,
    partlens_retry_stats: dict[str, int] | None = None,
    partlens_test_outcome: Any = None,
    open_create_user_modal: bool = False,
    open_create_role_modal: bool = False,
    edit_user_id: int | None = None,
    open_role_id: int | None = None,
    reset_link_user_id: int | None = None,
    reset_link_url: str = "",
    trash_domain: str = "",
    trash_bulk_summary: str = "",
) -> dict[str, Any]:
    is_sys_admin = current_user.has_permission("system:admin")
    can_manage_cats = current_user.has_any_permission(
        "location:manage",
        "ai:approve_category",
        "system:admin",
    )
    can_manage_users = current_user.has_any_permission("user:manage", "system:admin")
    can_manage_roles = current_user.has_any_permission("role:manage", "system:admin")
    can_view_partlens = current_user.has_any_permission("dataset:contribute", "system:admin")
    can_view_trash = current_user.has_any_permission("item:restore", "item:purge", "system:admin")

    allowed_tabs: list[str] = []
    if is_sys_admin:
        allowed_tabs.extend(["kiosk", "themes", "llm"])
    if can_manage_cats:
        allowed_tabs.append("categories")
    if is_sys_admin:
        allowed_tabs.append("backup")
    if current_user.has_permission("hardware:configure"):
        allowed_tabs.append("hardware")
    if is_sys_admin:
        allowed_tabs.append("distributors")
    if can_view_partlens:
        allowed_tabs.append("partlens")
    if can_manage_users or can_manage_roles or is_sys_admin:
        allowed_tabs.append("users")
    if is_sys_admin:
        allowed_tabs.append("plugins")
        allowed_tabs.append("notifications")
    if can_view_trash:
        allowed_tabs.append("trash")

    allowed_users_subtabs: list[str] = []
    if can_manage_users:
        allowed_users_subtabs.append("users")
    if can_manage_roles:
        allowed_users_subtabs.append("roles")
    if is_sys_admin:
        allowed_users_subtabs.append("oidc")

    tab_aliases = {
        "general": "kiosk",
        "appearance": "themes",
        "ai": "llm",
        "catalogs": "categories",
        "data": "backup",
        "pick-by-light": "hardware",
        "bambu": "hardware",
        "home-assistant": "hardware",
        "ha": "hardware",
        "smarthome": "hardware",
        "procurement": "distributors",
        "distributor": "distributors",
        "region": "distributors",
        "export-queue": "partlens",
        "dataset": "partlens",
        "rbac": "users",
        "roles": "users",
        "permissions": "users",
        "oidc": "users",
        "sso": "users",
        "module": "plugins",
        "modules": "plugins",
        "domain-plugins": "plugins",
        "kicad": "plugins",
        "notification": "notifications",
        "smtp": "notifications",
        "webhook": "notifications",
        "papierkorb": "trash",
        "audit": "trash",
        "audit-log": "trash",
    }
    raw_tab = (tab or "").strip().lower()
    norm_tab = tab_aliases.get(raw_tab, raw_tab)
    active_tab = norm_tab if norm_tab in allowed_tabs else allowed_tabs[0]

    raw_sub = (sub or "").strip().lower()
    if not raw_sub and raw_tab in ("roles", "rbac", "permissions"):
        raw_sub = "roles"
    elif not raw_sub and raw_tab in ("oidc", "sso"):
        raw_sub = "oidc"
    if allowed_users_subtabs:
        active_users_subtab = (
            raw_sub if raw_sub in allowed_users_subtabs else allowed_users_subtabs[0]
        )
    else:
        active_users_subtab = "users"

    llm_cfg = await SettingsService.get_effective_llm_config(session)
    llm_profiles = await SettingsService.get_all_llm_profiles_public(session)
    for _prov_key, _prof_dict in llm_profiles.items():
        _prof_dict["initial_models"] = LLMService.get_initial_model_options(
            _prov_key, str(_prof_dict.get("model") or "")
        )
    llm_initial_models = LLMService.get_initial_model_options(llm_cfg.provider, llm_cfg.model)
    ai_telemetry = await LLMService.get_usage_telemetry(session) if is_sys_admin else None
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    readonly_env = SettingsService.get_readonly_env_info()
    category_stats = await InventoryService.list_categories_with_stats(session, locale=locale)
    missing_translation_count = sum(1 for v in category_stats if v.missing_translation)
    wiki_category_stats = await WikiIndexService.list_categories_with_counts(session)
    backups = BackupService.list_backups() if is_sys_admin else []
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    hardware_cfg = await LocationHardwareService.get_effective_config(session)
    hardware_mapped_count = sum(
        1 for loc in locations if LocationHardwareService.resolve_target(loc, hardware_cfg) is not None
    )

    admin_users = (
        await AuthService.list_users_with_roles(session)
        if (can_manage_users or is_sys_admin)
        else []
    )
    admin_roles = (
        await AuthService.list_roles_with_counts(session)
        if (can_manage_users or can_manage_roles or is_sys_admin)
        else []
    )

    plugin_states = await SettingsService.get_plugin_states(session)
    plugin_loader = get_plugin_loader_service()
    all_plugins = plugin_loader.list_plugins()
    admin_plugins: list[dict[str, Any]] = []
    orphaned_plugins: list[dict[str, Any]] = []
    if is_sys_admin or can_manage_roles:
        item_counts_raw = (
            await session.execute(
                select(func.lower(Item.plugin_type), func.count(Item.id))
                .where(Item.deleted_at.is_(None))
                .group_by(func.lower(Item.plugin_type))
            )
        ).all()
        cat_counts_raw = (
            await session.execute(
                select(func.lower(Category.plugin_type), func.count(Category.id))
                .group_by(func.lower(Category.plugin_type))
            )
        ).all()
        p_counts = {str(k or "").lower(): int(v or 0) for k, v in item_counts_raw}
        c_counts = {str(k or "").lower(): int(v or 0) for k, v in cat_counts_raw}
        for p in all_plugins:
            disp = (
                t_fn(p.display_name_key)
                if p.display_name_key and t_fn(p.display_name_key) != p.display_name_key
                else p.display_name
            )
            desc = (
                t_fn(p.description_key)
                if p.description_key and t_fn(p.description_key) != p.description_key
                else p.description
            )
            plugin_settings_ui = await SettingsService.get_plugin_settings_for_ui(
                session, p.name, t_fn=t_fn
            )
            admin_plugins.append(
                {
                    "name": p.name,
                    "version": p.version,
                    "display_name": disp,
                    "description": desc,
                    "icon": p.icon,
                    "default_unit": p.default_unit,
                    "attributes_count": len(p.attributes),
                    "tools_count": len(p.tools),
                    "items_count": p_counts.get(p.name, 0),
                    "categories_count": c_counts.get(p.name, 0),
                    "enabled": plugin_states.get(p.name, True),
                    "is_custom": p.is_custom,
                    "settings": plugin_settings_ui,
                }
            )
        orphaned_plugins = await plugin_loader.get_orphaned_domains(session)

    from app.services.distributors.config import get_effective_distributor_config
    from app.services.distributors.loader import get_distributor_loader_service

    distributor_cfg = await get_effective_distributor_config(session)
    distributor_plugins = [
        {
            "id": dp.id,
            "name": dp.name,
            "description": dp.description,
            "supports_datasheet": dp.supports_datasheet,
            "credential_fields": dp.credential_fields,
            "countries": dp.countries,
            "currency": dp.currency,
            "is_custom": dp.is_custom,
            "enabled": distributor_cfg.is_provider_enabled(dp.id, default=dp.enabled_by_default),
            "configured": distributor_cfg.is_provider_configured(dp),
            "status": distributor_cfg.provider_status(dp),
        }
        for dp in get_distributor_loader_service().list_plugins()
    ]
    partlens_cfg = await SettingsService.get_effective_partlens_config(session)
    oidc_cfg = await SettingsService.get_effective_oidc_config(session)
    kicad_cfg = await SettingsService.get_effective_kicad_config(session)
    literature_cfg = await SettingsService.get_effective_literature_config(session)
    filament_cfg = await SettingsService.get_effective_filament_config(session)
    from plugins.filament.bambu_profiles import BambuProfileCacheService
    from plugins.filament.ofd_sqlite import FilamentLookupService
    from plugins.filament.spoolman_community import SpoolmanCommunitySyncService

    ofd_status = FilamentLookupService().get_status()
    spoolman_community_status = SpoolmanCommunitySyncService().get_status()
    bambu_profile_cache_status = BambuProfileCacheService().get_status()
    bambu_cfg = await SettingsService.get_effective_bambu_config(session)
    notifications_cfg = await SettingsService.get_effective_notification_config(session)
    bambu_printers = await SettingsService.list_bambu_printer_views(session)
    from app.services.integrations.ams_sync_service import AmsSyncService
    from app.services.integrations.bambu_service import BambuService

    bambu_ams_snapshot = await BambuService.get_last_ams_snapshot(
        session, include_when_disabled=True
    )
    ams_pending_events = await AmsSyncService.list_pending_events(session)
    ams_filament_spools = list(
        (
            await session.execute(
                select(Item)
                .where(Item.plugin_type == "filament", Item.deleted_at.is_(None))
                .order_by(Item.name.asc())
            )
        )
        .scalars()
        .all()
    )
    ha_cfg = await SettingsService.get_effective_ha_config(session)
    assistant_cfg = await SettingsService.get_effective_assistant_config(session)
    mcp_servers = (
        [
            McpClientService.serialize_server(s, mask_secrets=True)
            for s in await McpClientService.list_servers(session)
        ]
        if is_sys_admin
        else []
    )
    active_ai_subtab = "mcp" if raw_sub == "mcp" else "llm"
    base_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
    kicad_root_url = f"{base_origin}/api/integrations/kicad"
    kicad_httplib_preview = json.dumps(
        {
            "meta": {"version": 1.0},
            "name": kicad_cfg.library_name,
            "description": "Live components, footprints, datasheets, and stock levels from BEAKER",
            "source": {
                "type": "REST_API",
                "api_version": "v1",
                "root_url": kicad_root_url,
                "token": kicad_cfg.api_token if kicad_cfg.has_api_token else "",
                "timeout_parts_seconds": 60,
                "timeout_categories_seconds": 600,
            },
        },
        indent=2,
        ensure_ascii=False,
    )
    oidc_default_callback_url = f"{base_origin}/auth/oidc/callback"
    partlens_queue = (
        await PartLensSyncService.get_queue_snapshot(session, current_user=current_user)
        if can_view_partlens
        else {"scope": "own", "counts": {"pending": 0, "sent": 0, "failed": 0, "total": 0}, "retryable_count": 0, "entries": []}
    )
    trash_allowed_plugins: set[str] | None = None
    if not is_sys_admin and current_user.role.allowed_plugin_types:
        trash_allowed_plugins = {
            str(p).strip().lower() for p in current_user.role.allowed_plugin_types if str(p).strip()
        }
    norm_trash_domain = (trash_domain or "").strip().lower()
    if norm_trash_domain == "all":
        norm_trash_domain = ""
    trash_items = (
        await InventoryService.list_deleted_items(
            session,
            plugin_type=norm_trash_domain or None,
            allowed_plugins=trash_allowed_plugins,
        )
        if can_view_trash
        else []
    )
    audit_logs = (
        await InventoryService.list_audit_logs(
            session,
            plugin_type=norm_trash_domain or None,
            allowed_plugins=trash_allowed_plugins,
            limit=100,
        )
        if can_view_trash
        else []
    )
    trash_domains = [
        p.name
        for p in all_plugins
        if trash_allowed_plugins is None or p.name.lower() in trash_allowed_plugins
    ]

    return await _base_context(
        request,
        session,
        current_user,
        active_nav="admin",
        hardware_cfg=hardware_cfg,
        hardware_mapped_count=hardware_mapped_count,
        hardware_results=hardware_results,
        allowed_tabs=allowed_tabs,
        active_tab=active_tab,
        allowed_users_subtabs=allowed_users_subtabs,
        active_users_subtab=active_users_subtab,
        is_sys_admin=is_sys_admin,
        can_manage_cats=can_manage_cats,
        can_manage_users=can_manage_users,
        can_manage_roles=can_manage_roles,
        can_view_partlens=can_view_partlens,
        admin_users=admin_users,
        admin_roles=admin_roles,
        all_permissions=ALL_PERMISSIONS,
        permission_groups=_build_admin_permission_groups(ALL_PERMISSIONS),
        admin_plugins=admin_plugins,
        orphaned_plugins=orphaned_plugins,
        distributor_cfg=distributor_cfg,
        distributor_plugins=distributor_plugins,
        partlens_cfg=partlens_cfg,
        oidc_cfg=oidc_cfg,
        oidc_default_callback_url=oidc_default_callback_url,
        kicad_cfg=kicad_cfg,
        literature_cfg=literature_cfg,
        filament_cfg=filament_cfg,
        ofd_status=ofd_status,
        spoolman_community_status=spoolman_community_status,
        bambu_profile_cache_status=bambu_profile_cache_status,
        kicad_root_url=kicad_root_url,
        kicad_httplib_preview=kicad_httplib_preview,
        bambu_cfg=bambu_cfg,
        bambu_printers=bambu_printers,
        bambu_ams_snapshot=bambu_ams_snapshot,
        ams_pending_events=ams_pending_events,
        ams_filament_spools=ams_filament_spools,
        ams_storage_locations=await AmsSyncService.list_relocate_locations(session),
        ha_cfg=ha_cfg,
        notifications_cfg=notifications_cfg,
        assistant_cfg=assistant_cfg,
        mcp_servers=mcp_servers,
        mcp_permission_choices=list(MCP_PERMISSION_CHOICES),
        active_ai_subtab=active_ai_subtab,
        partlens_queue=partlens_queue,
        partlens_retry_stats=partlens_retry_stats,
        partlens_test_outcome=partlens_test_outcome,
        llm_cfg=llm_cfg,
        llm_profiles=llm_profiles,
        llm_initial_models=llm_initial_models,
        ai_telemetry=ai_telemetry,
        kiosk_cfg=kiosk_cfg,
        readonly_env=readonly_env,
        category_stats=category_stats,
        missing_translation_count=missing_translation_count,
        wiki_category_stats=wiki_category_stats,
        backups=backups,
        locations=locations,
        loc_crumbs=loc_crumbs,
        saved=saved,
        error_msg=error,
        merged_count=merged,
        translated_count=translated,
        imported_count=imported,
        skipped_count=skipped,
        backup_created=backup_created,
        saved_theme_name=saved_theme_name,
        deleted_theme_name=deleted_theme_name,
        open_create_user_modal=open_create_user_modal,
        open_create_role_modal=open_create_role_modal,
        edit_user_id=edit_user_id,
        open_role_id=open_role_id,
        reset_link_user_id=reset_link_user_id,
        reset_link_url=reset_link_url,
        can_view_trash=can_view_trash,
        trash_items=trash_items,
        audit_logs=audit_logs,
        trash_domain_filter=norm_trash_domain,
        trash_domains=trash_domains,
        trash_bulk_summary=trash_bulk_summary,
    )


@router.get("/admin", response_class=HTMLResponse)
async def admin_dialog_view(
    request: Request,
    tab: str = Query(default=""),
    sub: str = Query(default=""),
    saved: str = Query(default=""),
    error: str = Query(default=""),
    create_modal: str = Query(default=""),
    domain: str = Query(default=""),
    trash_summary: str = Query(default=""),
    merged: int | None = Query(default=None),
    translated: int | None = Query(default=None),
    imported: int | None = Query(default=None),
    skipped: int | None = Query(default=None),
    backup_created: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission(
            "system:admin",
            "location:manage",
            "ai:approve_category",
            "hardware:configure",
            "user:manage",
            "role:manage",
            "dataset:contribute",
            "item:restore",
            "item:purge",
        )
    ),
) -> HTMLResponse:
    ctx = await _admin_context(
        request,
        session,
        current_user,
        tab=tab,
        sub=sub,
        saved=saved,
        error=error,
        merged=merged,
        translated=translated,
        imported=imported,
        skipped=skipped,
        backup_created=backup_created,
        open_create_user_modal=(create_modal == "user"),
        open_create_role_modal=(create_modal == "role"),
        trash_domain=domain,
        trash_bulk_summary=trash_summary,
    )
    return templates.TemplateResponse(request, "admin.html", ctx)


@router.get("/admin/data")
async def legacy_data_portability_redirect(
    imported: int | None = Query(default=None),
    skipped: int | None = Query(default=None),
    backup_created: str = Query(default=""),
    _current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    params = ["tab=backup"]
    if imported is not None:
        params.append(f"imported={imported}")
    if skipped is not None:
        params.append(f"skipped={skipped}")
    if backup_created:
        params.append(f"backup_created={backup_created}")
    return RedirectResponse(url=f"/admin?{'&'.join(params)}", status_code=303)


def _parse_optional_checkbox_bool(value: str, present_marker: str = "") -> bool | None:
    if present_marker.strip().lower() in ("true", "1", "on", "yes"):
        return value.strip().lower() in ("true", "1", "on", "yes")
    clean = value.strip().lower()
    if clean in ("true", "1", "on", "yes"):
        return True
    if clean in ("false", "0", "off", "no"):
        return False
    return None


@router.post("/admin/settings/llm")
async def save_llm_settings_form(
    request: Request,
    provider: str = Form(...),
    base_url: str = Form(default="http://localhost:1234/v1"),
    model: str = Form(...),
    api_key: str = Form(default=""),
    clear_api_key: str = Form(default=""),
    auto_llm_on_empty_prescan: str = Form(default=""),
    verify_ssl_present: str = Form(default=""),
    verify_ssl: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    prov = provider if provider in ("openai_compatible", "gemini", "anthropic") else "openai_compatible"
    eff_verify_ssl = _parse_optional_checkbox_bool(verify_ssl, verify_ssl_present)
    await SettingsService.save_llm_provider_settings(
        session,
        provider=prov,
        base_url=base_url,
        model=model,
        api_key=api_key,
        clear_api_key=clear_api_key.lower() in ("true", "1", "on", "yes"),
        auto_llm_on_empty_prescan=auto_llm_on_empty_prescan.lower() in ("true", "1", "on", "yes"),
        verify_ssl=eff_verify_ssl,
        user_id=current_user.id,
    )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="llm", saved="llm")
        return templates.TemplateResponse(request, "partials/admin_tab_llm.html", ctx)
    return RedirectResponse(url="/admin?tab=llm&saved=llm", status_code=303)


@router.post("/admin/llm/test", response_class=HTMLResponse)
async def test_llm_connection_htmx(
    request: Request,
    provider: str = Form(default=""),
    base_url: str = Form(default=""),
    model: str = Form(default=""),
    api_key: str = Form(default=""),
    verify_ssl_present: str = Form(default=""),
    verify_ssl: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    i18n = get_i18n_service()
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    target_lang: Literal["en", "de"] = "de" if locale == "de" else "en"
    prov = (
        provider  # type: ignore[assignment]
        if provider in ("openai_compatible", "gemini", "anthropic")
        else None
    )
    eff_verify_ssl = _parse_optional_checkbox_bool(verify_ssl, verify_ssl_present)
    outcome = await LLMService.test_connection(
        session,
        provider=prov,  # type: ignore[arg-type]
        base_url=base_url or None,
        model=model or None,
        api_key=api_key or None,
        verify_ssl=eff_verify_ssl,
        self_origin=str(request.base_url),
        lang=target_lang,
    )
    ctx = await _base_context(request, session, current_user, active_nav="admin", test_outcome=outcome)
    return templates.TemplateResponse(request, "partials/llm_test_result.html", ctx)


@router.post("/admin/settings/kiosk")
async def save_kiosk_settings_form(
    request: Request,
    label_default_format: str = Form(default="62x29mm"),
    kiosk_default_theme: str | None = Form(default=None),
    kiosk_default_locale: str = Form(default="en"),
    system_timezone: str = Form(default="auto"),
    kiosk_auto_logout_seconds: int = Form(default=60),
    kiosk_force_touch_mode: str = Form(default=""),
    kiosk_rfid_enabled_present: str = Form(default=""),
    kiosk_rfid_enabled: str | None = Form(default=None),
    auth_allow_guest_present: str = Form(default=""),
    auth_allow_guest: str | None = Form(default=None),
    wiki_sync_interval_seconds: int | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    force_touch_bool = kiosk_force_touch_mode.strip().lower() in ("true", "1", "yes", "on")
    updates: dict[str, Any] = {
        "label.default_format": "a4" if label_default_format.lower() == "a4" else "62x29mm",
        "kiosk.default_locale": "de" if kiosk_default_locale.lower() == "de" else "en",
        "system.timezone": SettingsService.normalize_timezone(system_timezone, fallback="auto"),
        "kiosk.auto_logout_seconds": max(10, int(kiosk_auto_logout_seconds)),
        "kiosk.force_touch_mode": force_touch_bool,
    }
    if kiosk_rfid_enabled_present.strip().lower() in ("true", "1", "yes", "on"):
        updates["kiosk.rfid_enabled"] = (kiosk_rfid_enabled or "").strip().lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
    elif kiosk_rfid_enabled is not None and kiosk_rfid_enabled.strip():
        updates["kiosk.rfid_enabled"] = kiosk_rfid_enabled.strip().lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
    if wiki_sync_interval_seconds is not None:
        updates["wiki_sync_interval_seconds"] = max(0, min(86400, int(wiki_sync_interval_seconds)))
    if auth_allow_guest_present.strip().lower() in ("true", "1", "yes", "on"):
        updates["auth.allow_guest"] = (auth_allow_guest or "").strip().lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
    elif auth_allow_guest is not None and auth_allow_guest.strip():
        updates["auth.allow_guest"] = auth_allow_guest.strip().lower() not in (
            "false",
            "0",
            "no",
            "off",
        )
    if kiosk_default_theme is not None and kiosk_default_theme.strip():
        updates["kiosk.default_theme"] = get_theme_loader_service().normalize_theme_choice(
            kiosk_default_theme,
            fallback="system",
        )
    await SettingsService.update_many(
        session,
        updates,
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="kiosk", saved="kiosk")
        return templates.TemplateResponse(request, "partials/admin_tab_kiosk.html", ctx)
    return RedirectResponse(url="/admin?tab=kiosk&saved=kiosk", status_code=303)


@router.post("/admin/settings/notifications")
async def save_notification_settings_form(
    request: Request,
    webhook_enabled: str | None = Form(default=None),
    webhook_url: str = Form(default=""),
    webhook_method: str = Form(default="POST"),
    webhook_headers_json: str | None = Form(default=None),
    clear_webhook_headers: str | None = Form(default=None),
    smtp_enabled: str | None = Form(default=None),
    smtp_host: str = Form(default=""),
    smtp_port: int = Form(default=587),
    smtp_security: str = Form(default="starttls"),
    smtp_user: str = Form(default=""),
    smtp_password: str | None = Form(default=None),
    clear_smtp_password: str | None = Form(default=None),
    smtp_from: str = Form(default=""),
    on_low_stock: str | None = Form(default=None),
    on_overdue_lending: str | None = Form(default=None),
    on_ams_unknown_spool: str | None = Form(default=None),
    on_project_task_created: str | None = Form(default=None),
    on_project_task_overdue: str | None = Form(default=None),
    lending_default_due_days: int | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
):
    await SettingsService.save_notification_settings(
        session,
        webhook_enabled=(webhook_enabled == "true"),
        webhook_url=webhook_url,
        webhook_method=webhook_method,
        webhook_headers_json=webhook_headers_json,
        clear_webhook_headers=(clear_webhook_headers == "true"),
        smtp_enabled=(smtp_enabled == "true"),
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=smtp_security,
        smtp_user=smtp_user,
        smtp_password=smtp_password,
        clear_smtp_password=(clear_smtp_password == "true"),
        smtp_from=smtp_from,
        on_low_stock=(on_low_stock == "true"),
        on_overdue_lending=(on_overdue_lending == "true"),
        on_ams_unknown_spool=(on_ams_unknown_spool == "true"),
        on_project_task_created=(on_project_task_created == "true"),
        on_project_task_overdue=(on_project_task_overdue == "true"),
        lending_default_due_days=lending_default_due_days,
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="notifications", saved="notifications"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_notifications.html", ctx)
    return RedirectResponse(url="/admin?tab=notifications&saved=notifications", status_code=303)


@router.post("/admin/notifications/test-webhook", response_class=HTMLResponse)
async def test_notification_webhook(
    request: Request,
    webhook_url: str = Form(default=""),
    webhook_method: str = Form(default="POST"),
    webhook_headers_json: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    from app.services.notifications import NotificationService
    from app.services.settings_service import SECRET_MASK, EffectiveNotificationConfig

    stored = await SettingsService.get_effective_notification_config(session)
    eff_headers = stored.webhook_headers_json
    if webhook_headers_json is not None and webhook_headers_json.strip() not in ("", SECRET_MASK):
        eff_headers = webhook_headers_json.strip()
    test_cfg = EffectiveNotificationConfig(
        webhook_enabled=True,
        webhook_url=(webhook_url or stored.webhook_url).strip(),
        webhook_method="GET" if str(webhook_method).strip().upper() == "GET" else "POST",
        webhook_headers_json=eff_headers,
        has_webhook_headers=bool(eff_headers.strip()),
        masked_webhook_headers=SECRET_MASK if eff_headers.strip() else "",
        smtp_enabled=stored.smtp_enabled,
        smtp_host=stored.smtp_host,
        smtp_port=stored.smtp_port,
        smtp_security=stored.smtp_security,
        smtp_user=stored.smtp_user,
        smtp_password=stored.smtp_password,
        has_smtp_password=stored.has_smtp_password,
        masked_smtp_password=stored.masked_smtp_password,
        smtp_from=stored.smtp_from,
        on_low_stock=stored.on_low_stock,
        on_overdue_lending=stored.on_overdue_lending,
        on_ams_unknown_spool=stored.on_ams_unknown_spool,
        on_project_task_created=stored.on_project_task_created,
        on_project_task_overdue=stored.on_project_task_overdue,
    )
    ok, detail = await NotificationService.send_webhook(
        "BEAKER Test Notification",
        "This is a test webhook from BEAKER /admin.",
        payload={"source": "admin_test"},
        cfg=test_cfg,
        ignore_enabled=True,
    )
    ctx = await _admin_context(request, session, current_user, tab="notifications")
    ctx["notif_test_result"] = {
        "ok": ok,
        "message": f"Webhook OK ({detail})" if ok else f"Webhook error: {detail}",
    }
    return templates.TemplateResponse(request, "partials/admin_tab_notifications.html", ctx)


@router.post("/admin/notifications/test-email", response_class=HTMLResponse)
async def test_notification_email(
    request: Request,
    smtp_host: str = Form(default=""),
    smtp_port: int = Form(default=587),
    smtp_security: str = Form(default="starttls"),
    smtp_user: str = Form(default=""),
    smtp_password: str | None = Form(default=None),
    smtp_from: str = Form(default=""),
    test_email_to: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    from app.services.notifications import NotificationService
    from app.services.settings_service import SECRET_MASK, EffectiveNotificationConfig

    stored = await SettingsService.get_effective_notification_config(session)
    eff_pw = stored.smtp_password
    if smtp_password is not None and smtp_password.strip() not in ("", SECRET_MASK):
        eff_pw = smtp_password.strip()
    clean_sec = str(smtp_security or stored.smtp_security or "starttls").strip().lower()
    if clean_sec not in ("starttls", "ssl", "none"):
        clean_sec = "starttls"
    test_cfg = EffectiveNotificationConfig(
        webhook_enabled=stored.webhook_enabled,
        webhook_url=stored.webhook_url,
        webhook_method=stored.webhook_method,
        webhook_headers_json=stored.webhook_headers_json,
        has_webhook_headers=stored.has_webhook_headers,
        masked_webhook_headers=stored.masked_webhook_headers,
        smtp_enabled=True,
        smtp_host=(smtp_host or stored.smtp_host).strip(),
        smtp_port=int(smtp_port or stored.smtp_port or 587),
        smtp_security=clean_sec,  # type: ignore[arg-type]
        smtp_user=(smtp_user or stored.smtp_user).strip(),
        smtp_password=eff_pw,
        has_smtp_password=bool(eff_pw),
        masked_smtp_password=SECRET_MASK if eff_pw else "",
        smtp_from=(smtp_from or stored.smtp_from).strip(),
        on_low_stock=stored.on_low_stock,
        on_overdue_lending=stored.on_overdue_lending,
        on_ams_unknown_spool=stored.on_ams_unknown_spool,
        on_project_task_created=stored.on_project_task_created,
        on_project_task_overdue=stored.on_project_task_overdue,
    )
    target = (test_email_to or "").strip() or (getattr(current_user.user, "email", None) or "")
    ok, detail = await NotificationService.send_email(
        target,
        "BEAKER Test Email",
        "This is a test email from BEAKER /admin.",
        cfg=test_cfg,
        ignore_enabled=True,
    )
    ctx = await _admin_context(request, session, current_user, tab="notifications")
    ctx["test_email_to"] = target
    ctx["notif_test_result"] = {
        "ok": ok,
        "message": f"Email OK ({detail})" if ok else f"Email error: {detail}",
    }
    return templates.TemplateResponse(request, "partials/admin_tab_notifications.html", ctx)


@router.post("/admin/settings/appearance")
async def save_appearance_settings_form(
    request: Request,
    kiosk_default_theme: str | None = Form(default=None),
    guru_meditation_present: str | None = Form(default=None),
    guru_meditation_enabled: str | None = Form(default=None),
    error_banner_style: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    updates: dict[str, Any] = {}
    if kiosk_default_theme is not None and kiosk_default_theme.strip():
        updates["kiosk.default_theme"] = get_theme_loader_service().normalize_theme_choice(
            kiosk_default_theme,
            fallback="system",
        )
    if error_banner_style is not None and error_banner_style.strip():
        low_style = error_banner_style.strip().lower()
        updates["appearance.error_banner_style"] = (
            "standard" if low_style in ("standard", "false", "0", "off", "no") else "guru"
        )
    elif guru_meditation_present is not None or guru_meditation_enabled is not None:
        is_enabled = (
            guru_meditation_enabled is not None
            and guru_meditation_enabled.strip().lower() in ("true", "1", "on", "yes", "guru")
        )
        updates["appearance.error_banner_style"] = "guru" if is_enabled else "standard"
    if updates:
        await SettingsService.update_many(
            session,
            updates,
            user_id=current_user.id,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="themes",
            saved="appearance",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
    return RedirectResponse(url="/admin?tab=themes&saved=appearance", status_code=303)


@router.post("/admin/themes/reload")
async def reload_custom_themes_admin_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    get_theme_loader_service().reload_themes()
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="themes",
            saved="themes_reloaded",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
    return RedirectResponse(url="/admin?tab=themes&saved=themes_reloaded", status_code=303)


@router.post("/admin/themes/save")
async def save_custom_theme_admin_form(
    request: Request,
    theme_name: str = Form(default=""),
    theme_base: str = Form(default="dark"),
    app_logo: str = Form(default=""),
    favicon: str = Form(default=""),
    apple_touch_icon: str = Form(default=""),
    bg_canvas: str = Form(default=""),
    bg_surface: str = Form(default=""),
    bg_surface_elevated: str = Form(default=""),
    text_heading: str = Form(default=""),
    text_primary: str = Form(default=""),
    text_muted: str = Form(default=""),
    border_subtle: str = Form(default=""),
    border_strong: str = Form(default=""),
    btn_primary_bg: str = Form(default=""),
    btn_primary_fg: str = Form(default=""),
    accent_primary: str = Form(default=""),
    status_warn: str = Form(default=""),
    status_ok: str = Form(default=""),
    footprint_bg: str = Form(default=""),
    footprint_fg: str = Form(default=""),
    font_sans: str = Form(default=""),
    font_mono: str = Form(default=""),
    error_style: str = Form(default="standard"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    norm_base = "dark" if theme_base.strip().lower() == "dark" else "light"
    norm_err_style = "guru" if error_style.strip().lower() == "guru" else "standard"
    tokens = {
        "--bg-canvas": bg_canvas,
        "--bg-surface": bg_surface,
        "--bg-surface-elevated": bg_surface_elevated,
        "--text-heading": text_heading,
        "--text-primary": text_primary,
        "--text-muted": text_muted,
        "--border-subtle": border_subtle,
        "--border-strong": border_strong,
        "--btn-primary-bg": btn_primary_bg,
        "--btn-primary-fg": btn_primary_fg,
        "--accent-primary": accent_primary,
        "--amber": status_warn,
        "--emerald": status_ok,
        "--footprint-bg": footprint_bg,
        "--footprint-fg": footprint_fg,
        "--font-sans": font_sans,
        "--font-mono": font_mono,
    }
    try:
        created = get_theme_loader_service().save_custom_theme(
            name=theme_name,
            base=norm_base,  # type: ignore[arg-type]
            tokens=tokens,
            app_logo=app_logo,
            favicon=favicon,
            apple_touch_icon=apple_touch_icon,
            error_style=norm_err_style,  # type: ignore[arg-type]
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="themes",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
        return RedirectResponse(url="/admin?tab=themes", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="themes",
            saved="theme_saved",
            saved_theme_name=created.name,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
    return RedirectResponse(url="/admin?tab=themes&saved=theme_saved", status_code=303)


@router.post("/admin/themes/delete")
async def delete_custom_theme_admin_form(
    request: Request,
    theme_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    loader = get_theme_loader_service()
    try:
        deleted = loader.delete_custom_theme(theme_id)
    except (ValueError, FileNotFoundError) as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="themes",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
        return RedirectResponse(url="/admin?tab=themes", status_code=303)

    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    if kiosk_cfg.kiosk_default_theme == deleted.id:
        await SettingsService.update_many(
            session,
            {"kiosk.default_theme": "system"},
            user_id=current_user.id,
        )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="themes",
            saved="theme_deleted",
            deleted_theme_name=deleted.filename or deleted.name,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_appearance.html", ctx)
    return RedirectResponse(url="/admin?tab=themes&saved=theme_deleted", status_code=303)


@router.post("/admin/categories/create")
async def create_category_admin_form(
    request: Request,
    category_path_str: str = Form(...),
    name_de: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    parts = [
        p.strip()
        for p in category_path_str.replace("›", ">").replace("/", ">").split(">")
        if p.strip()
    ]
    if parts:
        await enforce_plugin_write_access(session, current_user, "electronics")
        clean_de = name_de.strip() or None
        sugg_en = parts[-1] if clean_de else None
        await InventoryService.ensure_category_path(
            session,
            parts,
            plugin_type="electronics",
            suggested_category_en=sugg_en,
            suggested_category_de=clean_de,
            strict_hierarchy=True,
        )
        await session.commit()
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="category_created",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=categories&saved=category_created", status_code=303)


@router.post("/admin/categories/{category_id}/rename")
async def rename_category_admin_form(
    request: Request,
    category_id: int,
    name: str = Form(default=""),
    name_en: str | None = Form(default=None),
    name_de: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    existing_cat = await session.get(Category, category_id)
    if existing_cat is not None:
        await enforce_plugin_write_access(session, current_user, existing_cat.plugin_type)
    try:
        await InventoryService.rename_category(
            session,
            category_id=category_id,
            new_name=name or None,
            name_en=name_en,
            name_de=name_de,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=categories&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="category_renamed",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=categories&saved=category_renamed", status_code=303)


@router.post("/admin/wiki-categories/create")
async def create_wiki_category_admin_form(
    request: Request,
    name_de: str = Form(default=""),
    name_en: str = Form(default=""),
    slug: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    try:
        await WikiIndexService.create_category(
            session,
            name_de=name_de,
            name_en=name_en,
            slug=slug.strip() or None,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=catalogs&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="wiki_category_created",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=catalogs&saved=wiki_category_created", status_code=303)


@router.post("/admin/wiki-categories/{slug}/rename")
async def rename_wiki_category_admin_form(
    request: Request,
    slug: str,
    name_de: str = Form(default=""),
    name_en: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    try:
        await WikiIndexService.rename_category(
            session,
            slug=slug,
            name_de=name_de,
            name_en=name_en,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=catalogs&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="wiki_category_renamed",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=catalogs&saved=wiki_category_renamed", status_code=303)


@router.post("/admin/wiki-categories/{slug}/delete")
async def delete_wiki_category_admin_form(
    request: Request,
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    try:
        await WikiIndexService.delete_category(session, slug=slug)
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=catalogs&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="wiki_category_deleted",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=catalogs&saved=wiki_category_deleted", status_code=303)


@router.post("/admin/categories/auto-translate")
async def auto_translate_categories_admin_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    locale = await _resolve_view_locale(request, session, current_user)
    target_lang: Literal["en", "de"] = "de" if locale.startswith("de") else "en"
    result = await LLMService.auto_translate_missing_categories(session, lang=target_lang)
    translated_cnt = int(result.get("translated_count") or 0)
    warn_txt = str(result.get("warning") or "").strip()

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            translated=translated_cnt,
            error=warn_txt,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)

    from urllib.parse import quote

    err_qs = f"&error={quote(warn_txt)}" if warn_txt else ""
    return RedirectResponse(
        url=f"/admin?tab=categories&translated={translated_cnt}{err_qs}",
        status_code=303,
    )


@router.post("/admin/categories/move")
async def move_category_admin_form(
    request: Request,
    category_id: int = Form(...),
    new_parent_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    target_cat = await session.get(Category, category_id)
    if target_cat is not None:
        await enforce_plugin_write_access(session, current_user, target_cat.plugin_type)
    parent_val: int | None = int(new_parent_id) if new_parent_id.strip() else None
    try:
        await InventoryService.move_category(
            session,
            category_id=category_id,
            new_parent_id=parent_val,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=categories&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            saved="category_moved",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(url="/admin?tab=categories&saved=category_moved", status_code=303)


@router.post("/admin/categories/merge")
async def merge_categories_admin_form(
    request: Request,
    source_category_id: int = Form(...),
    target_category_id: int = Form(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("location:manage", "ai:approve_category", "system:admin")
    ),
) -> Response:
    src_cat = await session.get(Category, source_category_id)
    if src_cat is not None:
        await enforce_plugin_write_access(session, current_user, src_cat.plugin_type)
    try:
        stats = await InventoryService.merge_categories(
            session,
            source_category_id=source_category_id,
            target_category_id=target_category_id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="categories",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
        from urllib.parse import quote

        return RedirectResponse(
            url=f"/admin?tab=categories&error={quote(str(exc))}",
            status_code=303,
        )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="categories",
            merged=stats["moved_items"],
        )
        return templates.TemplateResponse(request, "partials/admin_tab_categories.html", ctx)
    return RedirectResponse(
        url=f"/admin?tab=categories&merged={stats['moved_items']}",
        status_code=303,
    )


@router.post("/admin/backups/create")
async def create_backup_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    archive = BackupService.create_backup_archive()
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="backup",
            backup_created=archive.name,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)
    return RedirectResponse(url=f"/admin?tab=backup&backup_created={archive.name}", status_code=303)


@router.post("/admin/import/preview", response_class=HTMLResponse)
async def preview_csv_htmx(
    request: Request,
    csv_file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> HTMLResponse:
    raw = await csv_file.read()
    staged = BackupService.stage_csv_preview(raw, filename=csv_file.filename or "import.csv")
    locations = await InventoryService.list_locations(session)
    loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="admin",
        staged=staged,
        importable_fields=IMPORTABLE_FIELDS,
        locations=locations,
        loc_crumbs=loc_crumbs,
    )
    return templates.TemplateResponse(request, "partials/csv_preview.html", ctx)


@router.post("/admin/import/confirm")
async def confirm_csv_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    form = await request.form()
    token = str(form.get("token") or "")
    default_loc_raw = str(form.get("default_location_id") or "")
    default_loc = int(default_loc_raw) if default_loc_raw.isdigit() else None

    mapping: dict[str, str] = {}
    for key, val in form.items():
        if key.startswith("map__"):
            col_header = key.removeprefix("map__")
            mapping[col_header] = str(val)

    try:
        stats = await BackupService.execute_staged_csv_import(
            session,
            token=token,
            mapping=mapping,
            user_id=current_user.id,
            default_location_id=default_loc,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="backup",
                error=str(exc),
            )
            return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="backup",
            imported=stats["imported"],
            skipped=stats["skipped"],
        )
        return templates.TemplateResponse(request, "partials/admin_tab_backup.html", ctx)

    return RedirectResponse(
        url=f"/admin?tab=backup&imported={stats['imported']}&skipped={stats['skipped']}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Phase 2: First-Run Setup Wizard, Web Login/Logout, Kiosk PIN Pad & Admin Tabs
# ---------------------------------------------------------------------------


@router.get("/setup", response_class=HTMLResponse)
async def first_run_setup_view(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if get_settings().auth_mode != "local" or not await AuthService.needs_initial_setup(session):
        return RedirectResponse(url="/", status_code=303)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="setup",
        form_username="admin",
        form_display_name="",
        form_email="",
        setup_error="",
    )
    return templates.TemplateResponse(request, "setup.html", ctx)


@router.post("/setup")
@router.post("/auth/setup", include_in_schema=False)
async def complete_first_run_setup_form(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(default=""),
    email: str = Form(default=""),
    password: str = Form(...),
    kiosk_pin: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if get_settings().auth_mode != "local" or not await AuthService.needs_initial_setup(session):
        raise HTTPException(
            status_code=403,
            detail="Initial administrator setup has already been completed.",
        )
    try:
        created_ctx = await AuthService.complete_initial_setup(
            session,
            username=username,
            display_name=display_name or username,
            password=password,
            kiosk_pin=kiosk_pin.strip() or None,
            email=email.strip() or None,
            locale=None,
        )
    except AuthError as exc:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="setup",
            form_username=username,
            form_display_name=display_name,
            form_email=email,
            setup_error=str(exc),
        )
        return templates.TemplateResponse(request, "setup.html", ctx, status_code=400)

    redirect = RedirectResponse(url="/", status_code=303)
    AuthService.set_session_cookie(redirect, username=created_ctx.username, auth_method="password")
    return redirect


@router.get("/login", response_class=HTMLResponse)
async def login_view(
    request: Request,
    next_url: str = Query(default="/", alias="next"),
    mode: str = Query(default="password"),
    oidc_error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if get_settings().auth_mode == "disabled":
        return RedirectResponse(url="/", status_code=303)
    if await AuthService.needs_initial_setup(session):
        return RedirectResponse(url="/setup", status_code=303)

    safe_next = _safe_auth_next_url(next_url, fallback="/")
    auth_tab = "pin" if mode.strip().lower() == "pin" else "password"
    oidc_cfg = await SettingsService.get_effective_oidc_config(session)
    oidc_enabled = bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="login",
        next_url=safe_next,
        auth_tab=auth_tab,
        form_username="",
        login_error=oidc_error.strip(),
        pin_error="",
        oidc_cfg=oidc_cfg,
        oidc_enabled=oidc_enabled,
    )
    return templates.TemplateResponse(request, "login.html", ctx)


@router.post("/auth/login")
@router.post("/login", include_in_schema=False)
async def login_password_form(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next_url: str = Form(default="/", alias="next"),
    kiosk_session: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    safe_next = _safe_auth_next_url(next_url, fallback="/")
    if get_settings().auth_mode == "disabled":
        return RedirectResponse(url=safe_next, status_code=303)

    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    is_kiosk = (
        kiosk_session.strip().lower() in ("1", "true", "yes", "on")
        or kiosk_cfg.kiosk_force_touch_mode
        or request.query_params.get("kiosk", "").strip().lower() in ("1", "true")
    )
    try:
        auth_ctx = await AuthService.authenticate_password(
            session,
            username=username,
            password=password,
            kiosk_session=is_kiosk,
        )
    except InvalidCredentialsError as exc:
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="password",
            form_username=username,
            login_error=str(exc),
            pin_error="",
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    if auth_ctx.user.mfa_enabled and auth_ctx.user.totp_secret:
        mfa_token = AuthService.create_mfa_challenge_token(
            user_id=auth_ctx.user.id,
            username=auth_ctx.username,
            kiosk_session=is_kiosk,
            next_url=safe_next,
        )
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="password",
            form_username=auth_ctx.username,
            login_error="",
            pin_error="",
            mfa_token=mfa_token,
            mfa_username=auth_ctx.username,
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx)

    redirect = RedirectResponse(url=safe_next, status_code=303)
    AuthService.set_session_cookie(
        redirect,
        username=auth_ctx.username,
        auth_method="password",
        kiosk_session=is_kiosk,
    )
    return redirect


@router.post("/auth/login/mfa")
async def login_mfa_form(
    request: Request,
    mfa_token: str = Form(default=""),
    mfa_code: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if get_settings().auth_mode == "disabled":
        return RedirectResponse(url="/", status_code=303)

    locale = await _resolve_view_locale(request, session, current_user)
    challenge = AuthService.verify_mfa_challenge_token(mfa_token)
    if not challenge:
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url="/",
            auth_tab="password",
            form_username="",
            login_error=get_i18n_service().translate("auth.mfa_challenge_expired", locale=locale),
            pin_error="",
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    safe_next = _safe_auth_next_url(str(challenge.get("next") or "/"), fallback="/")
    from app.models import User

    user = await session.get(User, int(challenge["uid"]))
    if user is None or not user.is_active:
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="password",
            form_username="",
            login_error=get_i18n_service().translate("auth.mfa_challenge_expired", locale=locale),
            pin_error="",
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    ok = await AuthService.verify_login_mfa(session, user=user, code=mfa_code)
    if not ok:
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="password",
            form_username=user.username,
            login_error=get_i18n_service().translate("auth.mfa_invalid_code", locale=locale),
            pin_error="",
            mfa_token=mfa_token,
            mfa_username=user.username,
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    redirect = RedirectResponse(url=safe_next, status_code=303)
    AuthService.set_session_cookie(
        redirect,
        username=user.username,
        auth_method="password",
        kiosk_session=bool(challenge.get("k")),
    )
    return redirect


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_view(
    request: Request,
    token: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    validated = await AuthService.validate_password_reset_token(session, token)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="login",
        token_valid=bool(validated),
        reset_username=validated[1].username if validated else "",
        reset_token=token,
        reset_error="",
        reset_success=False,
    )
    return templates.TemplateResponse(request, "reset_password.html", ctx)


@router.post("/reset-password", response_class=HTMLResponse)
async def reset_password_submit(
    request: Request,
    token: str = Form(default=""),
    new_password: str = Form(default=""),
    confirm_password: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    locale = await _resolve_view_locale(request, session, current_user)
    validated = await AuthService.validate_password_reset_token(session, token)
    if validated is None:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            token_valid=False,
            reset_username="",
            reset_token="",
            reset_error=get_i18n_service().translate("auth.reset_password_invalid", locale=locale),
            reset_success=False,
        )
        return templates.TemplateResponse(request, "reset_password.html", ctx, status_code=400)

    _, target_user = validated
    if new_password != confirm_password:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            token_valid=True,
            reset_username=target_user.username,
            reset_token=token,
            reset_error=get_i18n_service().translate("auth.reset_password_mismatch", locale=locale),
            reset_success=False,
        )
        return templates.TemplateResponse(request, "reset_password.html", ctx, status_code=400)

    try:
        await AuthService.consume_password_reset_token(
            session,
            raw_token=token,
            new_password=new_password,
        )
    except InvalidCredentialsError:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            token_valid=False,
            reset_username="",
            reset_token="",
            reset_error=get_i18n_service().translate("auth.reset_password_invalid", locale=locale),
            reset_success=False,
        )
        return templates.TemplateResponse(request, "reset_password.html", ctx, status_code=400)
    except AuthError as exc:
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            token_valid=True,
            reset_username=target_user.username,
            reset_token=token,
            reset_error=str(exc),
            reset_success=False,
        )
        return templates.TemplateResponse(request, "reset_password.html", ctx, status_code=400)

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="login",
        token_valid=False,
        reset_username=target_user.username,
        reset_token="",
        reset_error="",
        reset_success=True,
    )
    return templates.TemplateResponse(request, "reset_password.html", ctx)


@router.post("/auth/pin")
async def login_kiosk_pin_form(
    request: Request,
    pin: str = Form(default=""),
    username: str = Form(default=""),
    next_url: str = Form(default="/", alias="next"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    safe_next = _safe_auth_next_url(next_url, fallback="/")
    wants_json = (
        request.headers.get("HX-Request") == "true"
        or "application/json" in (request.headers.get("accept") or "").lower()
    )
    client_key = AuthService.resolve_client_key(request)
    try:
        auth_ctx = await AuthService.authenticate_kiosk_pin(
            session,
            pin=pin,
            client_key=client_key,
            username=username.strip() or None,
        )
    except PINRateLimitError as exc:
        if wants_json:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(exc.retry_after_seconds)},
                content={
                    "detail": str(exc),
                    "retry_after_seconds": exc.retry_after_seconds,
                },
            )
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="pin",
            form_username=username,
            login_error="",
            pin_error=str(exc),
        )
        return templates.TemplateResponse(
            request,
            "login.html",
            ctx,
            status_code=429,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except InvalidCredentialsError as exc:
        if wants_json:
            return JSONResponse(
                status_code=401,
                content={
                    "detail": str(exc),
                    "attempts_remaining": exc.attempts_remaining,
                },
            )
        err_text = str(exc)
        if exc.attempts_remaining is not None:
            err_text = f"{err_text} ({exc.attempts_remaining} attempt(s) remaining)"
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="pin",
            form_username=username,
            login_error="",
            pin_error=err_text,
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    if request.headers.get("HX-Request") == "true":
        resp = Response(status_code=204, headers={"HX-Redirect": safe_next})
        AuthService.set_session_cookie(
            resp,
            username=auth_ctx.username,
            auth_method="pin",
            kiosk_session=True,
        )
        return resp
    if "application/json" in (request.headers.get("accept") or "").lower():
        resp_json = JSONResponse(
            content={
                "ok": True,
                "username": auth_ctx.username,
                "display_name": auth_ctx.display_name,
                "role": auth_ctx.role.name,
                "redirect": safe_next,
            }
        )
        AuthService.set_session_cookie(
            resp_json,
            username=auth_ctx.username,
            auth_method="pin",
            kiosk_session=True,
        )
        return resp_json

    redirect = RedirectResponse(url=safe_next, status_code=303)
    AuthService.set_session_cookie(
        redirect,
        username=auth_ctx.username,
        auth_method="pin",
        kiosk_session=True,
    )
    return redirect


@router.post("/auth/rfid")
async def login_kiosk_rfid_form(
    request: Request,
    rfid_uid: str = Form(default=""),
    next_url: str = Form(default="/", alias="next"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    safe_next = _safe_auth_next_url(next_url, fallback="/")
    wants_json = (
        request.headers.get("HX-Request") == "true"
        or "application/json" in (request.headers.get("accept") or "").lower()
    )
    client_key = AuthService.resolve_client_key(request)
    try:
        auth_ctx = await AuthService.authenticate_kiosk_rfid(
            session,
            rfid_uid=rfid_uid,
            client_key=client_key,
        )
    except RFIDDisabledError as exc:
        if wants_json:
            return JSONResponse(
                status_code=403,
                content={
                    "detail": str(exc),
                    "fallback_to_pin": True,
                },
            )
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="pin",
            form_username="",
            login_error="",
            pin_error=str(exc),
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=403)
    except RFIDRateLimitError as exc:
        if wants_json:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(exc.retry_after_seconds)},
                content={
                    "detail": str(exc),
                    "retry_after_seconds": exc.retry_after_seconds,
                    "fallback_to_pin": True,
                },
            )
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="pin",
            form_username="",
            login_error="",
            pin_error=str(exc),
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(
            request,
            "login.html",
            ctx,
            status_code=429,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except InvalidCredentialsError as exc:
        if wants_json:
            return JSONResponse(
                status_code=401,
                content={
                    "detail": str(exc),
                    "attempts_remaining": exc.attempts_remaining,
                    "fallback_to_pin": True,
                },
            )
        oidc_cfg = await SettingsService.get_effective_oidc_config(session)
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="login",
            next_url=safe_next,
            auth_tab="pin",
            form_username="",
            login_error="",
            pin_error=str(exc),
            oidc_cfg=oidc_cfg,
            oidc_enabled=bool(get_settings().auth_mode == "oidc" or oidc_cfg.is_configured),
        )
        return templates.TemplateResponse(request, "login.html", ctx, status_code=401)

    if request.headers.get("HX-Request") == "true":
        resp = Response(status_code=204, headers={"HX-Redirect": safe_next})
        AuthService.set_session_cookie(
            resp,
            username=auth_ctx.username,
            auth_method="rfid",
            kiosk_session=True,
        )
        return resp
    if "application/json" in (request.headers.get("accept") or "").lower():
        resp_json = JSONResponse(
            content={
                "ok": True,
                "username": auth_ctx.username,
                "display_name": auth_ctx.display_name,
                "role": auth_ctx.role.name,
                "auth_method": "rfid",
                "redirect": safe_next,
            }
        )
        AuthService.set_session_cookie(
            resp_json,
            username=auth_ctx.username,
            auth_method="rfid",
            kiosk_session=True,
        )
        return resp_json

    redirect = RedirectResponse(url=safe_next, status_code=303)
    AuthService.set_session_cookie(
        redirect,
        username=auth_ctx.username,
        auth_method="rfid",
        kiosk_session=True,
    )
    return redirect


@router.get("/auth/oidc/login")
async def oidc_login_redirect(
    request: Request,
    next_url: str = Query(default="/", alias="next"),
    session: AsyncSession = Depends(get_session),
) -> Response:
    from urllib.parse import quote

    if get_settings().auth_mode == "disabled":
        return RedirectResponse(url="/", status_code=303)

    safe_next = _safe_auth_next_url(next_url, fallback="/")
    callback_url = f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback"
    try:
        authorize_url, state_cookie = await AuthService.build_oidc_login_redirect(
            session,
            redirect_uri=callback_url,
            next_url=safe_next,
        )
    except OIDCError as exc:
        return RedirectResponse(
            url=f"/login?next={quote(safe_next, safe='/')}&oidc_error={quote(str(exc))}",
            status_code=303,
        )

    redirect = RedirectResponse(url=authorize_url, status_code=302)
    redirect.set_cookie(
        key=OIDC_STATE_COOKIE_NAME,
        value=state_cookie,
        max_age=600,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return redirect


@router.get("/auth/oidc/callback")
async def oidc_callback_route(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
) -> Response:
    from urllib.parse import quote

    if error:
        msg = (error_description or error).strip()
        resp_err = RedirectResponse(
            url=f"/login?oidc_error={quote(f'OIDC sign-in failed: {msg}')}",
            status_code=303,
        )
        resp_err.delete_cookie(key=OIDC_STATE_COOKIE_NAME, path="/")
        return resp_err

    callback_url = f"{request.url.scheme}://{request.url.netloc}/auth/oidc/callback"
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    is_kiosk = bool(
        kiosk_cfg.kiosk_force_touch_mode
        or request.query_params.get("kiosk", "").strip().lower() in ("1", "true")
    )
    state_cookie = request.cookies.get(OIDC_STATE_COOKIE_NAME)
    try:
        auth_ctx, raw_next = await AuthService.complete_oidc_callback(
            session,
            code=code,
            state=state,
            state_cookie=state_cookie,
            redirect_uri=callback_url,
            kiosk_session=is_kiosk,
        )
    except (OIDCError, AuthError) as exc:
        resp_fail = RedirectResponse(
            url=f"/login?oidc_error={quote(str(exc))}",
            status_code=303,
        )
        resp_fail.delete_cookie(key=OIDC_STATE_COOKIE_NAME, path="/")
        return resp_fail

    safe_next = _safe_auth_next_url(raw_next, fallback="/")
    redirect = RedirectResponse(url=safe_next, status_code=303)
    redirect.delete_cookie(key=OIDC_STATE_COOKIE_NAME, path="/")
    AuthService.set_session_cookie(
        redirect,
        username=auth_ctx.username,
        auth_method="oidc",
        kiosk_session=is_kiosk,
    )
    return redirect


@router.post("/auth/logout")
@router.get("/auth/logout", include_in_schema=False)
@router.post("/logout", include_in_schema=False)
@router.get("/logout", include_in_schema=False)
async def logout_form(
    session: AsyncSession = Depends(get_session),
) -> Response:
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    allow_guest = get_settings().auth_mode == "disabled" or kiosk_cfg.auth_allow_guest
    target_url = "/" if allow_guest else "/login"
    redirect = RedirectResponse(url=target_url, status_code=303)
    AuthService.clear_session_cookies(redirect)
    return redirect


# --- /admin Tab: Users, Roles & Domain Plugins ---


@router.post("/admin/users/create")
async def create_admin_user_form(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(default=""),
    email: str = Form(default=""),
    role_id: int = Form(...),
    password: str = Form(default=""),
    kiosk_pin: str = Form(default=""),
    rfid_uid: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    try:
        await AuthService.create_user(
            session,
            username=username,
            display_name=display_name or username,
            role_id=role_id,
            password=password if password else None,
            kiosk_pin=kiosk_pin.strip() or None,
            rfid_uid=rfid_uid.strip() or None,
            email=email.strip() or None,
            is_active=True,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                error=str(exc),
                open_create_user_modal=True,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
        return RedirectResponse(
            url=f"/admin?tab=users&create_modal=user&error={quote(str(exc))}",
            status_code=303,
        )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="users", sub="users", saved="user_created")
        users_html = templates.env.get_template("partials/admin_tab_users.html").render(ctx)
        if request.headers.get("HX-Target") == "admin-pane-users":
            users_html += (
                f'\n<span id="admin-subtab-users-count" class="project-tab-counter mono" hx-swap-oob="outerHTML">'
                f'{len(ctx["admin_users"])}</span>'
            )
            if ctx.get("can_manage_roles"):
                roles_ctx = {**ctx, "saved": "", "error_msg": "", "open_create_role_modal": False}
                roles_html = templates.env.get_template("partials/admin_tab_roles.html").render(roles_ctx)
                users_html += f'\n<div id="admin-pane-roles" hx-swap-oob="innerHTML">{roles_html}</div>'
        return HTMLResponse(users_html)
    return RedirectResponse(url="/admin?tab=users&saved=user_created", status_code=303)


@router.post("/admin/users/{user_id}/update")
async def update_admin_user_form(
    user_id: int,
    request: Request,
    display_name: str | None = Form(default=None),
    email: str | None = Form(default=None),
    role_id: int | None = Form(default=None),
    password: str = Form(default=""),
    kiosk_pin: str = Form(default=""),
    clear_kiosk_pin: str = Form(default=""),
    rfid_uid: str = Form(default=""),
    clear_rfid_uid: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    try:
        await AuthService.update_user(
            session,
            user_id,
            actor_user_id=current_user.id,
            display_name=display_name,
            email=email,
            role_id=role_id,
            new_password=password if password else None,
            new_kiosk_pin=kiosk_pin.strip() or None,
            clear_kiosk_pin=clear_kiosk_pin.strip().lower() in ("1", "true", "on", "yes"),
            new_rfid_uid=rfid_uid.strip() or None,
            clear_rfid_uid=clear_rfid_uid.strip().lower() in ("1", "true", "on", "yes"),
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                error=str(exc),
                edit_user_id=user_id,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
        return RedirectResponse(url=f"/admin?tab=users&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="users", saved="user_updated")
        users_html = templates.env.get_template("partials/admin_tab_users.html").render(ctx)
        if request.headers.get("HX-Target") == "admin-pane-users" and ctx.get("can_manage_roles"):
            roles_ctx = {**ctx, "saved": "", "error_msg": "", "open_create_role_modal": False}
            roles_html = templates.env.get_template("partials/admin_tab_roles.html").render(roles_ctx)
            users_html += f'\n<div id="admin-pane-roles" hx-swap-oob="innerHTML">{roles_html}</div>'
        return HTMLResponse(users_html)
    return RedirectResponse(url="/admin?tab=users&saved=user_updated", status_code=303)


@router.post("/admin/users/{user_id}/reset-link")
async def create_admin_user_reset_link_form(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    try:
        _, raw_token = await AuthService.create_password_reset_token(
            session,
            user_id=user_id,
            ttl_hours=24,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                error=str(exc),
                edit_user_id=user_id,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
        return RedirectResponse(url=f"/admin?tab=users&error={quote(str(exc))}", status_code=303)

    base = str(request.base_url).rstrip("/")
    reset_url = f"{base}/reset-password?token={raw_token}"

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="users",
            edit_user_id=user_id,
            reset_link_user_id=user_id,
            reset_link_url=reset_url,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
    return RedirectResponse(url="/admin?tab=users", status_code=303)


@router.post("/admin/users/{user_id}/toggle-active")
async def toggle_admin_user_active_form(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote
    from app.models import User, to_utc_iso

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        await AuthService.update_user(
            session,
            user_id,
            actor_user_id=current_user.id,
            is_active=not target.is_active,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="users", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
        return RedirectResponse(url=f"/admin?tab=users&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="users", saved="user_updated")
        users_html = templates.env.get_template("partials/admin_tab_users.html").render(ctx)
        if request.headers.get("HX-Target") == "admin-pane-users" and ctx.get("can_manage_roles"):
            roles_ctx = {**ctx, "saved": "", "error_msg": "", "open_create_role_modal": False}
            roles_html = templates.env.get_template("partials/admin_tab_roles.html").render(roles_ctx)
            users_html += f'\n<div id="admin-pane-roles" hx-swap-oob="innerHTML">{roles_html}</div>'
        return HTMLResponse(users_html)
    return RedirectResponse(url="/admin?tab=users&saved=user_updated", status_code=303)


@router.post("/admin/users/{user_id}/reset-link")
async def create_admin_user_reset_link_form(
    user_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("user:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    try:
        _, raw_token = await AuthService.create_password_reset_token(
            session,
            user_id=user_id,
            ttl_hours=24,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                error=str(exc),
                edit_user_id=user_id,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
        return RedirectResponse(url=f"/admin?tab=users&error={quote(str(exc))}", status_code=303)

    base = str(request.base_url).rstrip("/")
    reset_url = f"{base}/reset-password?token={raw_token}"

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="users",
            edit_user_id=user_id,
            reset_link_user_id=user_id,
            reset_link_url=reset_url,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_users.html", ctx)
    return RedirectResponse(url="/admin?tab=users", status_code=303)


@router.post("/admin/settings/oidc")
async def update_admin_oidc_settings_form(
    request: Request,
    issuer_url: str = Form(default=""),
    client_id: str = Form(default=""),
    client_secret: str = Form(default=""),
    clear_client_secret: str = Form(default=""),
    scopes: str = Form(default="openid profile email"),
    role_claim: str = Form(default="groups"),
    role_map_json: str = Form(default=""),
    redirect_uri: str = Form(default=""),
    default_role: str = Form(default="member"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote

    try:
        await SettingsService.save_oidc_settings(
            session,
            issuer_url=issuer_url,
            client_id=client_id,
            client_secret=client_secret if client_secret else None,
            clear_client_secret=clear_client_secret.strip().lower() in ("1", "true", "on", "yes"),
            scopes=scopes,
            role_claim=role_claim,
            role_map_json=role_map_json,
            redirect_uri=redirect_uri,
            default_role=default_role,
            user_id=current_user.id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request, session, current_user, tab="users", sub="oidc", error=str(exc)
            )
            return templates.TemplateResponse(request, "partials/admin_tab_oidc.html", ctx)
        return RedirectResponse(
            url=f"/admin?tab=users&sub=oidc&error={quote(str(exc))}",
            status_code=303,
        )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="users", sub="oidc", saved="oidc_updated"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_oidc.html", ctx)
    return RedirectResponse(url="/admin?tab=users&sub=oidc&saved=oidc_updated", status_code=303)


@router.post("/admin/settings/kicad")
async def update_admin_kicad_settings_form(
    request: Request,
    enabled: str = Form(default=""),
    enabled_present: str = Form(default=""),
    library_name: str = Form(default="BEAKER Workshop Inventory"),
    api_token: str = Form(default=""),
    clear_api_token: str = Form(default=""),
    generate_new_token: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    is_enabled = (
        enabled.strip().lower() in ("1", "true", "on", "yes")
        if enabled_present
        else True
    )
    await SettingsService.save_kicad_settings(
        session,
        enabled=is_enabled,
        library_name=library_name,
        api_token=api_token if api_token else None,
        clear_api_token=clear_api_token.strip().lower() in ("1", "true", "on", "yes"),
        generate_new_token=generate_new_token.strip().lower() in ("1", "true", "on", "yes"),
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="kicad_updated"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=kicad_updated", status_code=303)


@router.post("/admin/settings/literature")
async def update_admin_literature_settings_form(
    request: Request,
    preferred_provider: str = Form(default=""),
    merge_fallback: str = Form(default=""),
    merge_fallback_present: str = Form(default=""),
    web_fallback: str = Form(default="auto"),
    web_fallback_order: str = Form(default=""),
    google_books_api_key: str = Form(default=""),
    clear_google_books_api_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    is_merge = (
        merge_fallback.strip().lower() in ("1", "true", "on", "yes")
        if merge_fallback_present
        else True
    )
    await SettingsService.save_literature_settings(
        session,
        preferred_provider=preferred_provider,
        merge_fallback=is_merge,
        web_fallback=web_fallback,
        web_fallback_order=web_fallback_order,
        google_books_api_key=google_books_api_key if google_books_api_key else None,
        clear_google_books_api_key=clear_google_books_api_key.strip().lower() in ("1", "true", "on", "yes"),
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="literature_updated"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=literature_updated", status_code=303)


@router.post("/admin/settings/filament")
async def update_admin_filament_settings_form(
    request: Request,
    openfilamentdb_enabled: str = Form(default=""),
    openfilamentdb_enabled_present: str = Form(default=""),
    spoolman_community_enabled: str = Form(default=""),
    spoolman_community_enabled_present: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    current_cfg = await SettingsService.get_effective_filament_config(session)
    is_enabled = (
        openfilamentdb_enabled.strip().lower() in ("1", "true", "on", "yes")
        if openfilamentdb_enabled_present
        else current_cfg.openfilamentdb_enabled
    )
    is_community_enabled = (
        spoolman_community_enabled.strip().lower() in ("1", "true", "on", "yes")
        if spoolman_community_enabled_present
        else current_cfg.spoolman_community_enabled
    )
    await SettingsService.save_filament_settings(
        session,
        openfilamentdb_enabled=is_enabled,
        spoolman_community_enabled=is_community_enabled,
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="filament_updated"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=filament_updated", status_code=303)


@router.post("/admin/filament/ofd/sync")
async def sync_admin_ofd_sqlite(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from plugins.filament.ofd_sqlite import FilamentLookupService

    res = await FilamentLookupService().sync_database()
    saved_key = "ofd_sqlite_synced" if res.ok else ""
    err_msg = "" if res.ok else (res.error or "OFD SQLite sync failed")
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved=saved_key, error=err_msg
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    if res.ok:
        return RedirectResponse(url="/admin?tab=plugins&saved=ofd_sqlite_synced", status_code=303)
    return RedirectResponse(url=f"/admin?tab=plugins&error={quote(err_msg)}", status_code=303)


@router.post("/admin/filament/spoolman-community/sync")
async def sync_admin_spoolman_community(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from plugins.filament.spoolman_community import SpoolmanCommunitySyncService

    res = await SpoolmanCommunitySyncService().sync_database()
    saved_key = "spoolman_community_synced" if res.ok else ""
    err_msg = "" if res.ok else (res.error or "SpoolmanDB-Community sync failed")
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved=saved_key, error=err_msg
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    if res.ok:
        return RedirectResponse(
            url="/admin?tab=plugins&saved=spoolman_community_synced", status_code=303
        )
    return RedirectResponse(url=f"/admin?tab=plugins&error={quote(err_msg)}", status_code=303)


@router.get("/admin/kicad/beaker.kicad_httplib")
async def download_kicad_httplib_file(
    request: Request,
    session: AsyncSession = Depends(get_session),
    _current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    kicad_cfg = await SettingsService.get_effective_kicad_config(session)
    literature_cfg = await SettingsService.get_effective_literature_config(session)
    base_origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
    payload = json.dumps(
        {
            "meta": {"version": 1.0},
            "name": kicad_cfg.library_name,
            "description": "Live components, footprints, datasheets, and stock levels from BEAKER",
            "source": {
                "type": "REST_API",
                "api_version": "v1",
                "root_url": f"{base_origin}/api/integrations/kicad",
                "token": kicad_cfg.api_token if kicad_cfg.has_api_token else "",
                "timeout_parts_seconds": 60,
                "timeout_categories_seconds": 600,
            },
        },
        indent=2,
        ensure_ascii=False,
    )
    return Response(
        content=payload + "\n",
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="beaker.kicad_httplib"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/admin/roles/create")
async def create_admin_role_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("role:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    form = await request.form()
    name = str(form.get("name") or "").strip()
    description = str(form.get("description") or "").strip()
    perms = [str(p) for p in form.getlist("permissions") if str(p).strip()]
    plugins = [str(p) for p in form.getlist("allowed_plugin_types") if str(p).strip()]

    try:
        await AuthService.create_role(
            session,
            name=name,
            description=description,
            permissions=perms,
            allowed_plugin_types=plugins or None,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                sub="roles",
                error=str(exc),
                open_create_role_modal=True,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_roles.html", ctx)
        return RedirectResponse(
            url=f"/admin?tab=users&sub=roles&create_modal=role&error={quote(str(exc))}",
            status_code=303,
        )

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="users", sub="roles", saved="role_saved")
        roles_html = templates.env.get_template("partials/admin_tab_roles.html").render(ctx)
        if request.headers.get("HX-Target") == "admin-pane-roles":
            roles_html += (
                f'\n<span id="admin-subtab-roles-count" class="project-tab-counter mono" hx-swap-oob="outerHTML">'
                f'{len(ctx["admin_roles"])}</span>'
            )
            if ctx.get("can_manage_users"):
                users_ctx = {**ctx, "saved": "", "error_msg": "", "open_create_user_modal": False}
                users_html = templates.env.get_template("partials/admin_tab_users.html").render(users_ctx)
                roles_html += f'\n<div id="admin-pane-users" hx-swap-oob="innerHTML">{users_html}</div>'
        return HTMLResponse(roles_html)
    return RedirectResponse(url="/admin?tab=users&sub=roles&saved=role_saved", status_code=303)


@router.post("/admin/roles/{role_id}/update")
async def update_admin_role_form(
    role_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("role:manage", "system:admin")
    ),
) -> Response:
    from urllib.parse import quote

    form = await request.form()
    description = str(form.get("description") or "").strip()
    perms = [str(p) for p in form.getlist("permissions") if str(p).strip()]
    plugins = [str(p) for p in form.getlist("allowed_plugin_types") if str(p).strip()]

    try:
        await AuthService.update_role(
            session,
            role_id,
            description=description,
            permissions=perms,
            allowed_plugin_types=plugins or None,
            update_allowed_plugins=True,
        )
    except AuthError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(
                request,
                session,
                current_user,
                tab="users",
                sub="roles",
                error=str(exc),
                open_role_id=role_id,
            )
            return templates.TemplateResponse(request, "partials/admin_tab_roles.html", ctx)
        return RedirectResponse(url=f"/admin?tab=users&sub=roles&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="users", sub="roles", saved="role_saved")
        return templates.TemplateResponse(request, "partials/admin_tab_roles.html", ctx)
    return RedirectResponse(url="/admin?tab=users&sub=roles&saved=role_saved", status_code=303)


# --- /admin Tab: Domain Plugins ---


@router.post("/admin/plugins/{domain}/toggle")
async def toggle_admin_plugin_form(
    domain: str,
    request: Request,
    enabled: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote

    is_enabled = enabled.strip().lower() in ("1", "true", "on", "yes")
    try:
        await SettingsService.set_plugin_enabled(
            session,
            domain=domain,
            enabled=is_enabled,
            user_id=current_user.id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="plugins", saved="plugin_toggled")
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugin_toggled", status_code=303)


@router.post("/admin/plugins/reload")
async def reload_admin_plugins_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    get_footprint_service().reload()
    get_i18n_service().reload()

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="plugins",
            saved="plugins_reloaded",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugins_reloaded", status_code=303)


@router.post("/admin/plugins/import")
async def import_admin_plugin_form(
    request: Request,
    file: UploadFile = File(...),
    overwrite: str = Form(default="true"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote
    from app.services.category_resolver_service import CategoryResolverService
    from app.services.plugin_service import PluginImportError

    raw_bytes = await file.read()
    loader = get_plugin_loader_service()
    overwrite_flag = overwrite.strip().lower() in ("1", "true", "on", "yes")
    try:
        loader.import_plugin_zip(raw_bytes, overwrite=overwrite_flag)
        await CategoryResolverService.seed_all_plugins(
            session,
            repo_root=get_settings().repo_root,
            custom_plugins_dir=loader.custom_plugins_dir,
        )
        get_tool_loader_service().reload_tools()
        get_dashboard_widget_loader_service().reload_widgets()
        get_footprint_service().reload()
        get_i18n_service().reload()
    except PluginImportError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="plugin_imported"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugin_imported", status_code=303)


@router.post("/admin/plugins/{domain}/delete")
async def delete_admin_plugin_form(
    domain: str,
    request: Request,
    purge_data: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote
    from app.services.plugin_service import PluginImportError

    do_purge = purge_data.strip().lower() in ("1", "true", "on", "yes")
    loader = get_plugin_loader_service()
    try:
        loader.delete_custom_plugin(domain)
        if do_purge:
            await loader.purge_domain_data(session, domain, allow_active=True)
        get_tool_loader_service().reload_tools()
        get_dashboard_widget_loader_service().reload_widgets()
        get_footprint_service().reload()
        get_i18n_service().reload()
    except PluginImportError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="plugin_deleted"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugin_deleted", status_code=303)


@router.post("/admin/plugins/{domain}/purge")
async def purge_admin_plugin_data_form(
    domain: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote
    from app.services.plugin_service import PluginImportError

    try:
        await get_plugin_loader_service().purge_domain_data(session, domain)
    except PluginImportError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="plugin_purged"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugin_purged", status_code=303)


@router.post("/admin/plugins/{domain}/settings")
async def update_admin_plugin_settings_form(
    domain: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    from urllib.parse import quote

    form = await request.form()
    plugin = get_plugin_loader_service().get_plugin((domain or "").strip().lower())
    if plugin is None:
        err = f"Unknown domain plugin '{domain}'."
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=err)
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(err)}", status_code=303)

    values: dict[str, Any] = {}
    clear_keys: set[str] = set()
    for s in plugin.settings:
        if f"clear__{s.key}" in form and str(form.get(f"clear__{s.key}") or "").strip().lower() in (
            "1",
            "true",
            "on",
            "yes",
        ):
            clear_keys.add(s.key)
            continue
        if s.setting_type == "boolean":
            if f"present__{s.key}" in form:
                values[s.key] = str(form.get(f"setting__{s.key}") or "").strip().lower() in (
                    "1",
                    "true",
                    "on",
                    "yes",
                )
        elif f"setting__{s.key}" in form:
            values[s.key] = form.get(f"setting__{s.key}")

    try:
        await SettingsService.save_plugin_settings(
            session,
            domain=plugin.name,
            values=values,
            clear_keys=clear_keys,
            user_id=current_user.id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            ctx = await _admin_context(request, session, current_user, tab="plugins", error=str(exc))
            return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
        return RedirectResponse(url=f"/admin?tab=plugins&error={quote(str(exc))}", status_code=303)

    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request, session, current_user, tab="plugins", saved="plugin_settings_updated"
        )
        return templates.TemplateResponse(request, "partials/admin_tab_plugins.html", ctx)
    return RedirectResponse(url="/admin?tab=plugins&saved=plugin_settings_updated", status_code=303)


# --- /admin Tab: PartLens Sync & Export Queue ---


@router.post("/admin/settings/partlens")
async def save_partlens_settings_form(
    request: Request,
    partlens_enabled: str = Form(default=""),
    partlens_api_url: str = Form(default="http://partlens:8000"),
    partlens_api_key: str = Form(default=""),
    clear_api_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("system:admin")),
) -> Response:
    enabled_bool = partlens_enabled.strip().lower() in ("1", "true", "on", "yes")
    await SettingsService.save_partlens_settings(
        session,
        enabled=enabled_bool,
        api_url=partlens_api_url,
        api_key=partlens_api_key,
        clear_api_key=clear_api_key.strip().lower() in ("1", "true", "on", "yes"),
        user_id=current_user.id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(request, session, current_user, tab="partlens", saved="partlens")
        return templates.TemplateResponse(request, "partials/admin_tab_partlens.html", ctx)
    return RedirectResponse(url="/admin?tab=partlens&saved=partlens", status_code=303)


@router.post("/admin/partlens/test", response_class=HTMLResponse)
async def test_partlens_connection_htmx(
    request: Request,
    partlens_api_url: str = Form(default=""),
    partlens_api_key: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("dataset:contribute", "system:admin")
    ),
) -> HTMLResponse:
    outcome = await PartLensSyncService.test_connection(
        session,
        api_url=partlens_api_url or None,
        api_key=partlens_api_key or None,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="admin",
        partlens_test_outcome=outcome,
    )
    return templates.TemplateResponse(request, "partials/partlens_test_result.html", ctx)


@router.post("/admin/partlens/retry")
async def retry_partlens_exports_form(
    request: Request,
    entry_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("dataset:contribute", "system:admin")
    ),
) -> Response:
    parsed_entry_id = int(entry_id) if entry_id.strip().isdigit() else None
    stats = await PartLensSyncService.retry_exports(
        session,
        current_user=current_user,
        entry_id=parsed_entry_id,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="partlens",
            saved="partlens_retried",
            partlens_retry_stats=stats,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_partlens.html", ctx)
    return RedirectResponse(url="/admin?tab=partlens&saved=partlens_retried", status_code=303)


@router.post("/items/{item_id}/delete")
async def soft_delete_item_form(
    item_id: int,
    request: Request,
    reason: str = Form(default=""),
    next_query: str = Query(default="", alias="next"),
    return_to_query: str = Query(default="", alias="return_to"),
    next_form: str = Form(default="", alias="next"),
    return_to_form: str = Form(default="", alias="return_to"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:delete")),
) -> Response:
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status_code=404, detail=f"Item #{item_id} not found.")
    item_domain = _normalize_inventory_domain(item.plugin_type)
    await enforce_plugin_write_access(session, current_user, item.plugin_type)
    await InventoryService.soft_delete_item(
        session,
        item_id,
        user_id=current_user.id,
        reason=reason,
    )
    default_redirect = f"/items?plugin_type={item_domain}"
    raw_next = next_form or return_to_form or next_query or return_to_query
    redirect_url = _safe_next_url(raw_next, fallback=default_redirect)
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=200, headers={"HX-Redirect": redirect_url})
    return RedirectResponse(url=redirect_url, status_code=303)


@router.get("/admin/trash/filter", response_class=HTMLResponse)
async def filter_admin_trash_htmx(
    request: Request,
    domain: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(
        require_any_permission("item:restore", "item:purge", "system:admin")
    ),
) -> HTMLResponse:
    ctx = await _admin_context(
        request,
        session,
        current_user,
        tab="trash",
        trash_domain=domain,
    )
    return templates.TemplateResponse(request, "partials/admin_tab_trash.html", ctx)


def _allowed_trash_plugins(current_user: CurrentUserContext) -> set[str] | None:
    if not current_user.has_permission("system:admin") and current_user.role.allowed_plugin_types:
        return {
            str(p).strip().lower()
            for p in current_user.role.allowed_plugin_types
            if str(p).strip()
        }
    return None


async def _parse_bulk_trash_payload(
    request: Request,
) -> tuple[list[int], str, bool, bool, str, bool]:
    """Parse bulk-trash request from JSON or Form data.

    Returns (item_ids, domain, force, empty_trash, reason, is_json).
    """
    content_type = (request.headers.get("content-type") or "").lower()
    is_json = "application/json" in content_type
    raw_ids: list[Any] = []
    if is_json:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        raw_val = payload.get("item_ids") or []
        if isinstance(raw_val, list):
            raw_ids = raw_val
        elif isinstance(raw_val, str):
            raw_ids = [part.strip() for part in raw_val.split(",") if part.strip()]
        domain = str(payload.get("domain") or "")
        force = bool(payload.get("force", False))
        empty_trash = bool(payload.get("empty_trash", False))
        reason = str(payload.get("reason") or "")
    else:
        form = await request.form()
        for val in form.getlist("item_ids"):
            s = str(val).strip()
            if "," in s:
                raw_ids.extend(part.strip() for part in s.split(",") if part.strip())
            elif s:
                raw_ids.append(s)
        domain = str(form.get("domain") or "")
        force = str(form.get("force") or "").strip().lower() in ("1", "true", "yes", "on")
        empty_trash = str(form.get("empty_trash") or "").strip().lower() in ("1", "true", "yes", "on")
        reason = str(form.get("reason") or "")

    item_ids: list[int] = []
    for raw in raw_ids:
        try:
            iid = int(raw)
        except (TypeError, ValueError):
            continue
        if iid > 0:
            item_ids.append(iid)
    return item_ids, domain, force, empty_trash, reason, is_json


@router.post("/admin/trash/bulk-restore")
async def bulk_restore_trash_items(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:restore")),
) -> Response:
    item_ids, domain, _force, _empty_trash, reason, is_json = await _parse_bulk_trash_payload(request)
    allowed_plugins = _allowed_trash_plugins(current_user)
    res = await InventoryService.bulk_restore_items(
        session,
        item_ids,
        user_id=current_user.id,
        allowed_plugins=allowed_plugins,
        reason=reason,
    )
    i18n = get_i18n_service()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    summary = (
        t_fn("admin.trash_bulk_none_selected")
        if not item_ids
        else t_fn(
            "admin.trash_bulk_restore_summary",
            restored=res["restored_count"],
            skipped=res["skipped_count"],
        )
    )
    if is_json and request.headers.get("HX-Request") != "true":
        return JSONResponse({"ok": True, "summary": summary, **res})
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="trash",
            saved="bulk_restored" if res["restored_count"] > 0 else "",
            error=summary if res["restored_count"] == 0 and not item_ids else "",
            trash_domain=domain,
            trash_bulk_summary=summary if (res["restored_count"] > 0 or item_ids) else "",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_trash.html", ctx)
    qs = f"&domain={quote(domain)}" if domain else ""
    return RedirectResponse(
        url=f"/admin?tab=trash&saved=bulk_restored&trash_summary={quote(summary)}{qs}",
        status_code=303,
    )


@router.post("/admin/trash/bulk-purge")
async def bulk_purge_trash_items(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:purge")),
) -> Response:
    item_ids, domain, force, empty_trash, reason, is_json = await _parse_bulk_trash_payload(request)
    allowed_plugins = _allowed_trash_plugins(current_user)
    if empty_trash:
        norm_domain = (domain or "").strip().lower()
        if norm_domain == "all":
            norm_domain = ""
        deleted_rows = await InventoryService.list_deleted_items(
            session,
            plugin_type=norm_domain or None,
            allowed_plugins=allowed_plugins,
        )
        item_ids = [int(row["id"]) for row in deleted_rows]

    res = await InventoryService.bulk_purge_items(
        session,
        item_ids,
        user_id=current_user.id,
        allowed_plugins=allowed_plugins,
        force=force,
        reason=reason,
    )
    i18n = get_i18n_service()
    kiosk_cfg = await SettingsService.get_effective_kiosk_config(session)
    locale = i18n.resolve_locale(
        request=request,
        user=current_user.user,
        default_locale_override=kiosk_cfg.kiosk_default_locale,
    )
    t_fn = i18n.make_translator(locale)
    summary = (
        t_fn("admin.trash_bulk_none_selected")
        if not item_ids
        else t_fn(
            "admin.trash_bulk_purge_summary",
            purged=res["purged_count"],
            skipped=res["skipped_count"],
        )
    )
    if is_json and request.headers.get("HX-Request") != "true":
        return JSONResponse({"ok": True, "summary": summary, **res})
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="trash",
            saved="bulk_purged" if res["purged_count"] > 0 else "",
            error=summary if res["purged_count"] == 0 else "",
            trash_domain=domain,
            trash_bulk_summary=summary if res["purged_count"] > 0 else "",
        )
        return templates.TemplateResponse(request, "partials/admin_tab_trash.html", ctx)
    qs = f"&domain={quote(domain)}" if domain else ""
    return RedirectResponse(
        url=f"/admin?tab=trash&saved=bulk_purged&trash_summary={quote(summary)}{qs}",
        status_code=303,
    )


@router.post("/admin/trash/{item_id}/restore")
async def restore_item_form(
    item_id: int,
    request: Request,
    domain: str = Form(default=""),
    reason: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:restore")),
) -> Response:
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is None:
        raise HTTPException(status_code=404, detail=f"Deleted item #{item_id} not found.")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(
            status_code=403,
            detail=f"Missing required permission: plugin:{item.plugin_type}",
        )
    await InventoryService.restore_item(
        session,
        item_id,
        user_id=current_user.id,
        reason=reason,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="trash",
            saved="item_restored",
            trash_domain=domain,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_trash.html", ctx)
    qs = f"&domain={quote(domain)}" if domain else ""
    return RedirectResponse(url=f"/admin?tab=trash&saved=item_restored{qs}", status_code=303)


@router.post("/admin/trash/{item_id}/purge")
async def purge_item_form(
    item_id: int,
    request: Request,
    domain: str = Form(default=""),
    reason: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:purge")),
) -> Response:
    item = await session.get(Item, item_id)
    if item is None or item.deleted_at is None:
        raise HTTPException(status_code=404, detail=f"Deleted item #{item_id} not found.")
    if not current_user.can_access_plugin(item.plugin_type):
        raise HTTPException(
            status_code=403,
            detail=f"Missing required permission: plugin:{item.plugin_type}",
        )
    await InventoryService.purge_item(
        session,
        item_id,
        user_id=current_user.id,
        reason=reason,
    )
    if request.headers.get("HX-Request") == "true":
        ctx = await _admin_context(
            request,
            session,
            current_user,
            tab="trash",
            saved="item_purged",
            trash_domain=domain,
        )
        return templates.TemplateResponse(request, "partials/admin_tab_trash.html", ctx)
    qs = f"&domain={quote(domain)}" if domain else ""
    return RedirectResponse(url=f"/admin?tab=trash&saved=item_purged{qs}", status_code=303)
