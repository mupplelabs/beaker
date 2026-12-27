from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import importlib.util
import inspect
import json
import logging
from pathlib import Path
from typing import Any, Callable, Literal

from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.config import get_settings
from app.models import SystemSetting, User
from app.services.auth_service import CurrentUserContext
from app.services.eseries_stock_service import ESeriesStockService
from app.services.icon_service import render_icon, resolve_icon_name
from app.services.inventory_service import InventoryService
from app.services.restock_service import RestockService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

WidgetSpan = Literal["half", "full"]
DashboardPresetName = Literal["workshop_daily", "intake_kiosk"]

DASHBOARD_DEFAULT_LAYOUT_KEY = "dashboard.default_layout"


class WidgetError(Exception):
    """Base error for dashboard widget discovery and rendering."""


class WidgetNotFoundError(WidgetError):
    """Raised when a requested dashboard widget bundle does not exist or is disabled."""


class WidgetPermissionError(WidgetError):
    """Raised when the current user lacks permissions required by widget.yaml."""


def normalize_widget_span(raw: Any, fallback: WidgetSpan = "half") -> WidgetSpan:
    if isinstance(raw, int):
        return "full" if raw >= 2 else "half"
    s = str(raw or "").strip().lower()
    if s in ("2", "full", "wide", "2/2"):
        return "full"
    if s in ("1", "half", "1/2"):
        return "half"
    return fallback


@dataclass(frozen=True)
class CoreWidgetSpec:
    id: str
    name_key: str
    description_key: str
    icon: str
    default_visible: bool
    default_span: WidgetSpan
    permissions: tuple[str, ...] = ("item:read",)
    domain: str = "core"


CORE_WIDGET_SPECS: tuple[CoreWidgetSpec, ...] = (
    CoreWidgetSpec(
        id="quick_actions",
        name_key="dashboard.widgets.quick_actions.name",
        description_key="dashboard.widgets.quick_actions.desc",
        icon="search",
        default_visible=True,
        default_span="full",
        permissions=("item:read",),
    ),
    CoreWidgetSpec(
        id="restock_alerts",
        name_key="dashboard.widgets.restock_alerts.name",
        description_key="dashboard.widgets.restock_alerts.desc",
        icon="shopping-cart",
        default_visible=True,
        default_span="half",
        permissions=("item:read",),
    ),
    CoreWidgetSpec(
        id="recent_stock",
        name_key="dashboard.widgets.recent_stock.name",
        description_key="dashboard.widgets.recent_stock.desc",
        icon="package",
        default_visible=True,
        default_span="half",
        permissions=("item:read",),
    ),
    CoreWidgetSpec(
        id="kpi_telemetry",
        name_key="dashboard.widgets.kpi_telemetry.name",
        description_key="dashboard.widgets.kpi_telemetry.desc",
        icon="bar-chart",
        default_visible=True,
        default_span="full",
        permissions=("item:read",),
    ),
    CoreWidgetSpec(
        id="quick_capture",
        name_key="dashboard.widgets.quick_capture.name",
        description_key="dashboard.widgets.quick_capture.desc",
        icon="camera",
        default_visible=False,
        default_span="half",
        permissions=("item:create",),
    ),
    CoreWidgetSpec(
        id="pinned_tools",
        name_key="dashboard.widgets.pinned_tools.name",
        description_key="dashboard.widgets.pinned_tools.desc",
        icon="calculator",
        default_visible=False,
        default_span="half",
        permissions=("item:read",),
    ),
    CoreWidgetSpec(
        id="project_tasks",
        name_key="dashboard.widgets.project_tasks.name",
        description_key="dashboard.widgets.project_tasks.desc",
        icon="check-square",
        default_visible=True,
        default_span="half",
        permissions=("item:read",),
    ),
)

CORE_WIDGETS_BY_ID: dict[str, CoreWidgetSpec] = {w.id: w for w in CORE_WIDGETS_BY_ID_LIST} if False else {w.id: w for w in CORE_WIDGET_SPECS}


@dataclass(frozen=True)
class QuickActionSpec:
    id: str
    group: Literal["domains", "sections", "actions"]
    label_key: str
    icon: str
    href: str | None = None
    plugin: str | None = None
    permission: str | None = None
    project_access: bool = False
    is_primary: bool = False
    default_enabled: bool = True


QUICK_ACTIONS_CATALOG: tuple[QuickActionSpec, ...] = (
    QuickActionSpec(
        id="electronics",
        group="domains",
        label_key="nav.domain_electronics",
        icon="cpu",
        href="/items?plugin_type=electronics",
        plugin="electronics",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="fasteners",
        group="domains",
        label_key="nav.domain_fasteners",
        icon="wrench",
        href="/items?plugin_type=fasteners",
        plugin="fasteners",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="filament",
        group="domains",
        label_key="nav.domain_filaments",
        icon="spool",
        href="/items?plugin_type=filament",
        plugin="filament",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="literature",
        group="domains",
        label_key="nav.domain_literature",
        icon="book-open",
        href="/items?plugin_type=literature",
        plugin="literature",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="locations",
        group="sections",
        label_key="nav.locations",
        icon="archive",
        href="/locations",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="projects",
        group="sections",
        label_key="nav.projects",
        icon="clipboard-list",
        href="/projects",
        project_access=True,
        default_enabled=False,
    ),
    QuickActionSpec(
        id="wiki",
        group="sections",
        label_key="nav.wiki",
        icon="book-open",
        href="/wiki",
        default_enabled=True,
    ),
    QuickActionSpec(
        id="restock",
        group="sections",
        label_key="nav.restock",
        icon="shopping-cart",
        href="/restock",
        default_enabled=False,
    ),
    QuickActionSpec(
        id="scan_qr",
        group="actions",
        label_key="nav.scan_qr",
        icon="qr-scan",
        href=None,
        default_enabled=True,
    ),
    QuickActionSpec(
        id="capture",
        group="actions",
        label_key="nav.capture_full",
        icon="camera",
        href="/items/capture",
        permission="item:create",
        is_primary=True,
        default_enabled=True,
    ),
)

QUICK_ACTIONS_BY_ID: dict[str, QuickActionSpec] = {q.id: q for q in QUICK_ACTIONS_CATALOG}
DEFAULT_QUICK_ACTION_ITEMS: tuple[str, ...] = tuple(
    q.id for q in QUICK_ACTIONS_CATALOG if q.default_enabled
)


def normalize_quick_actions_config(raw_config: Any) -> dict[str, Any]:
    """Normalize `quick_actions` widget `config` dict, preserving `config.items`."""
    if isinstance(raw_config, dict) and isinstance(raw_config.get("items"), list):
        items: list[str] = []
        seen: set[str] = set()
        for raw_id in raw_config["items"]:
            aid = str(raw_id or "").strip()
            if aid in QUICK_ACTIONS_BY_ID and aid not in seen:
                seen.add(aid)
                items.append(aid)
        return {"items": items}
    return {"items": list(DEFAULT_QUICK_ACTION_ITEMS)}


@dataclass(frozen=True)
class WidgetProviderContext:
    """Read-only context passed to optional `provider.get_context(user, context)`."""

    session: AsyncSession
    user: CurrentUserContext
    locale: str
    t: Callable[..., str]
    inventory_service: type[InventoryService] = InventoryService
    restock_service: type[RestockService] = RestockService
    eseries_service: type[ESeriesStockService] = ESeriesStockService


@dataclass
class DashboardWidgetBundle:
    id: str
    name: str
    name_key: str | None
    description: str
    description_key: str | None
    domain: str
    icon: str
    default_visible: bool
    default_span: WidgetSpan
    bundle_dir: Path
    card_path: Path
    is_custom: bool = False
    order: int = 100
    permissions: tuple[str, ...] = field(default_factory=lambda: ("item:read",))
    provider_path: Path | None = None
    _provider_fn: Callable[..., Any] | None = field(default=None, repr=False)

    @property
    def locales_dir(self) -> Path:
        return self.bundle_dir / "locales"

    @property
    def span_cols(self) -> int:
        return 2 if self.default_span == "full" else 1

    def resolve_name(self, t: Callable[..., str]) -> str:
        if self.name_key:
            tr = t(self.name_key)
            if tr and tr != self.name_key:
                return tr
        auto_key = f"widgets.{self.id}.name"
        tr = t(auto_key)
        if tr and tr != auto_key:
            return tr
        return self.name

    def resolve_description(self, t: Callable[..., str]) -> str:
        if self.description_key:
            tr = t(self.description_key)
            if tr and tr != self.description_key:
                return tr
        auto_key = f"widgets.{self.id}.description"
        tr = t(auto_key)
        if tr and tr != auto_key:
            return tr
        return self.description

    def user_can_access(
        self,
        user: CurrentUserContext | None,
        *,
        disabled_domains: set[str] | None = None,
    ) -> bool:
        if disabled_domains and self.domain in disabled_domains:
            return False
        if user is None:
            return True
        if self.domain not in ("general", "core", "custom") and not user.can_access_plugin(self.domain):
            return False
        if not self.permissions:
            return True
        return all(user.has_permission(p) for p in self.permissions)


@dataclass
class ResolvedDashboardWidget:
    id: str
    kind: Literal["core", "plugin", "custom"]
    domain: str
    name: str
    description: str
    icon: str
    visible: bool
    span: WidgetSpan
    config: dict[str, Any] = field(default_factory=dict)
    rendered_card_html: Markup | None = None

    @property
    def span_cols(self) -> int:
        return 2 if self.span == "full" else 1


class DashboardWidgetLoaderService:
    """
    Discovers and renders declarative Dashboard Widgets (SPEC.md Sections 3.3 & 8):
      1. Built-in domain widgets: `plugins/<domain>/widgets/<widget_id>/`
      2. Persistent user widgets: `<data_dir>/custom_widgets/<widget_id>/`
    Also manages per-user `User.dashboard_layout` JSON persistence with `SystemSetting` fallback.
    """

    def __init__(
        self,
        plugins_dir: Path | None = None,
        custom_widgets_dir: Path | None = None,
        templates_dir: Path | None = None,
    ) -> None:
        self._explicit_plugins_dir = plugins_dir
        self._explicit_custom_widgets_dir = custom_widgets_dir
        self._explicit_templates_dir = templates_dir
        self._widgets: dict[tuple[str, str], DashboardWidgetBundle] = {}
        self._by_id: dict[str, DashboardWidgetBundle] = {}
        self._jinja_env: Environment | None = None
        self.reload_widgets()

    @property
    def plugins_dir(self) -> Path:
        if self._explicit_plugins_dir is not None:
            return self._explicit_plugins_dir
        return get_settings().plugins_dir

    @property
    def custom_widgets_dir(self) -> Path:
        if self._explicit_custom_widgets_dir is not None:
            return self._explicit_custom_widgets_dir
        return get_settings().custom_widgets_dir

    @property
    def templates_dir(self) -> Path:
        if self._explicit_templates_dir is not None:
            return self._explicit_templates_dir
        return get_settings().repo_root / "app" / "templates"

    def reload_widgets(self) -> list[DashboardWidgetBundle]:
        self._widgets.clear()
        self._by_id.clear()
        bundle_dirs: list[Path] = []

        # 1. Domain plugin widgets: plugins/<domain>/widgets/<widget_id>/widget.yaml
        p_root = self.plugins_dir
        if p_root.exists():
            for domain_dir in sorted(p_root.iterdir()):
                if not domain_dir.is_dir() or domain_dir.name.startswith((".", "_")):
                    continue
                widgets_root = domain_dir / "widgets"
                if not widgets_root.exists():
                    continue
                for candidate in sorted(widgets_root.iterdir()):
                    if not candidate.is_dir() or candidate.name.startswith((".", "_")):
                        continue
                    if (candidate / "widget.yaml").exists():
                        bundle = self._load_bundle(
                            candidate,
                            default_domain=domain_dir.name,
                            is_custom=False,
                        )
                        if bundle is not None:
                            self._register_bundle(bundle)
                            bundle_dirs.append(bundle.bundle_dir)

        # 2. User custom widgets: <data_dir>/custom_widgets/<widget_id>/widget.yaml
        c_root = self.custom_widgets_dir
        if c_root.exists():
            for candidate in sorted(c_root.iterdir()):
                if not candidate.is_dir() or candidate.name.startswith((".", "_")):
                    continue
                if (candidate / "widget.yaml").exists():
                    bundle = self._load_bundle(
                        candidate,
                        default_domain="general",
                        is_custom=True,
                    )
                    if bundle is not None:
                        self._register_bundle(bundle)
                        bundle_dirs.append(bundle.bundle_dir)

        loaders = [FileSystemLoader(str(self.templates_dir))]
        if bundle_dirs:
            loaders.append(FileSystemLoader([str(d) for d in bundle_dirs]))
        self._jinja_env = Environment(
            loader=ChoiceLoader(loaders),
            autoescape=select_autoescape(["html", "xml"]),
        )
        self._jinja_env.globals["icon"] = render_icon
        return self.list_plugin_widgets()

    def _register_bundle(self, bundle: DashboardWidgetBundle) -> None:
        self._widgets[(bundle.domain, bundle.id)] = bundle
        self._by_id[bundle.id] = bundle

    def _load_bundle(
        self,
        bundle_dir: Path,
        *,
        default_domain: str,
        is_custom: bool,
    ) -> DashboardWidgetBundle | None:
        manifest_path = bundle_dir / "widget.yaml"
        card_path = bundle_dir / "card.html"
        if not card_path.exists():
            logger.warning("Ignoring widget %s without card.html", bundle_dir)
            return None

        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                logger.warning("Ignoring invalid widget.yaml (not a mapping): %s", manifest_path)
                return None

            widget_id = str(raw.get("id") or bundle_dir.name).strip()
            if not widget_id or widget_id in CORE_WIDGETS_BY_ID:
                logger.warning("Ignoring invalid or reserved core widget id '%s'", widget_id)
                return None

            name = str(raw.get("name") or widget_id.replace("_", " ").title()).strip()
            domain = str(raw.get("domain") or default_domain or "general").strip().lower()
            icon = resolve_icon_name(str(raw.get("icon") or "layout-dashboard"))
            default_visible = bool(raw.get("default_visible", False))
            default_span = normalize_widget_span(raw.get("default_span"), fallback="half")
            order = int(raw.get("order") or (200 if is_custom else 100))
            description = str(raw.get("description") or "").strip()
            name_key = str(raw["name_key"]).strip() if raw.get("name_key") else None
            description_key = (
                str(raw["description_key"]).strip() if raw.get("description_key") else None
            )

            perms_raw = raw.get("permissions")
            if isinstance(perms_raw, list) and perms_raw:
                perms = tuple(str(p).strip() for p in perms_raw if str(p).strip())
            else:
                perms = ("item:read",)

            provider_path = bundle_dir / "provider.py"
            provider_fn: Callable[..., Any] | None = None
            if provider_path.exists():
                mod_name = f"beaker_widget_{domain}_{widget_id}"
                spec = importlib.util.spec_from_file_location(mod_name, provider_path)
                if spec is None or spec.loader is None:
                    logger.warning("Unable to load provider.py for widget %s", widget_id)
                    return None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                fn = getattr(module, "get_context", None)
                if not callable(fn):
                    logger.warning("Widget %s provider.py must define get_context(user, context)", widget_id)
                    return None
                provider_fn = fn

            return DashboardWidgetBundle(
                id=widget_id,
                name=name,
                name_key=name_key,
                description=description,
                description_key=description_key,
                domain=domain,
                icon=icon,
                default_visible=default_visible,
                default_span=default_span,
                bundle_dir=bundle_dir,
                card_path=card_path,
                is_custom=is_custom,
                order=order,
                permissions=perms,
                provider_path=provider_path if provider_fn is not None else None,
                _provider_fn=provider_fn,
            )
        except Exception as exc:
            logger.warning("Failed to load dashboard widget %s: %s", bundle_dir, exc)
            return None

    def list_plugin_widgets(
        self,
        *,
        user: CurrentUserContext | None = None,
        disabled_domains: set[str] | None = None,
    ) -> list[DashboardWidgetBundle]:
        ordered = sorted(self._by_id.values(), key=lambda b: (b.order, b.domain, b.id))
        return [
            b
            for b in ordered
            if b.user_can_access(user, disabled_domains=disabled_domains)
        ]

    def get_plugin_widget(
        self,
        widget_id: str,
        domain: str | None = None,
    ) -> DashboardWidgetBundle | None:
        if domain:
            hit = self._widgets.get((domain.strip().lower(), widget_id.strip()))
            if hit is not None:
                return hit
        return self._by_id.get(widget_id.strip())

    def collect_locale_fragments(self, locale_code: str) -> list[dict[str, Any]]:
        fragments: list[dict[str, Any]] = []
        for bundle in self._by_id.values():
            loc_file = bundle.locales_dir / f"{locale_code}.json"
            if not loc_file.exists():
                continue
            try:
                data = json.loads(loc_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    fragments.append(data)
            except Exception as exc:
                logger.warning("Failed to parse widget locale %s: %s", loc_file, exc)
        return fragments

    async def render_plugin_widget_card(
        self,
        bundle: DashboardWidgetBundle,
        *,
        session: AsyncSession,
        user: CurrentUserContext,
        locale: str,
        t: Callable[..., str],
        disabled_domains: set[str] | None = None,
    ) -> Markup:
        if disabled_domains and bundle.domain in disabled_domains:
            raise WidgetNotFoundError(f"Plugin domain '{bundle.domain}' is disabled.")
        if not bundle.user_can_access(user, disabled_domains=disabled_domains):
            raise WidgetPermissionError(
                f"Missing required permission for widget '{bundle.id}'."
            )

        provider_data: dict[str, Any] = {}
        if bundle._provider_fn is not None:
            p_ctx = WidgetProviderContext(
                session=session,
                user=user,
                locale=locale,
                t=t,
            )
            res = bundle._provider_fn(user, p_ctx)
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, dict):
                provider_data = res

        card_source = bundle.card_path.read_text(encoding="utf-8")
        env = self._jinja_env or Environment(autoescape=select_autoescape(["html", "xml"]))
        tpl = env.from_string(card_source)
        rendered = tpl.render(
            widget=bundle,
            widget_name=bundle.resolve_name(t),
            widget_description=bundle.resolve_description(t),
            current_user=user,
            can=user.has_permission,
            locale=locale,
            t=t,
            icon=render_icon,
            api_url=f"/api/widgets/{bundle.domain}/{bundle.id}",
            **provider_data,
        )
        return Markup(rendered)

    # =========================================================================
    # Layout Presets, Normalization & User / SystemSetting Persistence
    # =========================================================================

    def build_preset_layout(self, preset: str = "workshop_daily") -> dict[str, Any]:
        norm_preset: DashboardPresetName = (
            "intake_kiosk" if (preset or "").strip().lower() == "intake_kiosk" else "workshop_daily"
        )
        default_qa_cfg = {"items": list(DEFAULT_QUICK_ACTION_ITEMS)}
        if norm_preset == "intake_kiosk":
            entries = [
                {"id": "quick_actions", "visible": True, "span": "full", "config": dict(default_qa_cfg)},
                {"id": "quick_capture", "visible": True, "span": "half"},
                {"id": "recent_stock", "visible": True, "span": "half"},
                {"id": "kpi_telemetry", "visible": True, "span": "full"},
                {"id": "restock_alerts", "visible": False, "span": "half"},
                {"id": "pinned_tools", "visible": False, "span": "half"},
                {"id": "project_tasks", "visible": False, "span": "half"},
            ]
        else:
            entries = [
                {"id": "quick_actions", "visible": True, "span": "full", "config": dict(default_qa_cfg)},
                {"id": "restock_alerts", "visible": True, "span": "half"},
                {"id": "recent_stock", "visible": True, "span": "half"},
                {"id": "project_tasks", "visible": True, "span": "half"},
                {"id": "kpi_telemetry", "visible": True, "span": "full"},
                {"id": "quick_capture", "visible": False, "span": "half"},
                {"id": "pinned_tools", "visible": False, "span": "half"},
            ]

        for bundle in sorted(self._by_id.values(), key=lambda b: (b.order, b.domain, b.id)):
            entries.append(
                {
                    "id": bundle.id,
                    "visible": bool(bundle.default_visible) if norm_preset == "workshop_daily" else False,
                    "span": bundle.default_span,
                }
            )

        return {
            "preset": norm_preset,
            "pinned_tool_ids": ["resistor_decoder"],
            "widgets": entries,
        }

    def normalize_layout_payload(self, raw_layout: Any) -> dict[str, Any]:
        default_base = self.build_preset_layout("workshop_daily")
        if not isinstance(raw_layout, dict):
            return default_base

        preset = str(raw_layout.get("preset") or "custom").strip().lower()
        if preset not in ("workshop_daily", "intake_kiosk", "custom"):
            preset = "custom"

        pinned_raw = raw_layout.get("pinned_tool_ids")
        if isinstance(pinned_raw, list):
            pinned_tools = [str(x).strip() for x in pinned_raw if str(x).strip()]
        else:
            pinned_tools = ["resistor_decoder"]

        raw_widgets = raw_layout.get("widgets")
        normalized_entries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        if isinstance(raw_widgets, list):
            for item in raw_widgets:
                if not isinstance(item, dict):
                    continue
                wid = str(item.get("id") or "").strip()
                if not wid or wid in seen_ids:
                    continue
                core_spec = CORE_WIDGETS_BY_ID.get(wid)
                plug_spec = self._by_id.get(wid)
                fallback_span: WidgetSpan = (
                    core_spec.default_span
                    if core_spec is not None
                    else (plug_spec.default_span if plug_spec is not None else "half")
                )
                seen_ids.add(wid)
                entry_dict: dict[str, Any] = {
                    "id": wid,
                    "visible": bool(item.get("visible", False)),
                    "span": normalize_widget_span(item.get("span"), fallback=fallback_span),
                }
                if wid == "quick_actions":
                    entry_dict["config"] = normalize_quick_actions_config(item.get("config"))
                elif isinstance(item.get("config"), dict) and item["config"]:
                    entry_dict["config"] = dict(item["config"])
                normalized_entries.append(entry_dict)

        # Append any core or newly discovered plugin widgets missing from saved JSON
        for base_entry in default_base["widgets"]:
            bid = base_entry["id"]
            if bid not in seen_ids:
                seen_ids.add(bid)
                normalized_entries.append(dict(base_entry))

        return {
            "preset": preset,
            "pinned_tool_ids": pinned_tools,
            "widgets": normalized_entries,
        }

    async def get_effective_layout_config(
        self,
        session: AsyncSession,
        user: CurrentUserContext,
    ) -> dict[str, Any]:
        """
        Resolve dashboard layout JSON per SPEC.md Section 3.3:
        1. `User.dashboard_layout` when authenticated non-guest user has customized their dashboard.
        2. Global default in `SystemSetting` (`dashboard.default_layout`).
        3. Built-in `workshop_daily` preset.
        """
        if (
            user.user is not None
            and user.role.name != "guest"
            and isinstance(user.user.dashboard_layout, dict)
            and user.user.dashboard_layout.get("widgets")
        ):
            return self.normalize_layout_payload(user.user.dashboard_layout)

        sys_row = (
            await session.execute(
                select(SystemSetting).where(SystemSetting.key == DASHBOARD_DEFAULT_LAYOUT_KEY)
            )
        ).scalar_one_or_none()
        if sys_row is not None and isinstance(sys_row.value_json, dict):
            return self.normalize_layout_payload(sys_row.value_json)

        return self.build_preset_layout("workshop_daily")

    async def save_layout_for_user(
        self,
        session: AsyncSession,
        user: CurrentUserContext,
        layout_payload: dict[str, Any],
        *,
        save_as_global_default: bool = False,
    ) -> dict[str, Any]:
        normalized = self.normalize_layout_payload(layout_payload)
        settings = get_settings()

        if user.user is not None and user.id > 0 and user.role.name != "guest":
            db_user = await session.get(User, user.id)
            if db_user is not None:
                db_user.dashboard_layout = normalized
                session.add(db_user)
                await session.commit()
                await session.refresh(db_user)
                user.user.dashboard_layout = normalized

        if settings.auth_mode == "disabled" or (
            save_as_global_default and user.has_permission("system:admin")
        ):
            await SettingsService.update_many(
                session,
                {DASHBOARD_DEFAULT_LAYOUT_KEY: normalized},
                user_id=user.id if user.id > 0 else None,
            )

        return normalized

    async def reset_layout_for_user(
        self,
        session: AsyncSession,
        user: CurrentUserContext,
        *,
        reset_global_default: bool = False,
    ) -> dict[str, Any]:
        settings = get_settings()
        if user.user is not None and user.id > 0 and user.role.name != "guest":
            db_user = await session.get(User, user.id)
            if db_user is not None:
                db_user.dashboard_layout = None
                session.add(db_user)
                await session.commit()
                user.user.dashboard_layout = None

        if settings.auth_mode == "disabled" or (
            reset_global_default and user.has_permission("system:admin")
        ):
            default_layout = self.build_preset_layout("workshop_daily")
            await SettingsService.update_many(
                session,
                {DASHBOARD_DEFAULT_LAYOUT_KEY: default_layout},
                user_id=user.id if user.id > 0 else None,
            )

        return await self.get_effective_layout_config(session, user)

    async def resolve_dashboard_widgets(
        self,
        session: AsyncSession,
        *,
        user: CurrentUserContext,
        locale: str,
        t: Callable[..., str],
        disabled_domains: set[str] | None = None,
    ) -> tuple[dict[str, Any], list[ResolvedDashboardWidget], list[ResolvedDashboardWidget]]:
        """
        Return `(effective_layout, active_visible_widgets, all_permitted_catalog_widgets)`,
        filtering out disabled plugin domains and widgets outside the user's RBAC permissions.
        """
        disabled = disabled_domains or set()
        layout = await self.get_effective_layout_config(session, user)
        catalog_widgets: list[ResolvedDashboardWidget] = []
        active_widgets: list[ResolvedDashboardWidget] = []

        for entry in layout["widgets"]:
            wid = entry["id"]
            is_vis = bool(entry.get("visible", False))
            span = normalize_widget_span(entry.get("span"), fallback="half")

            core_spec = CORE_WIDGETS_BY_ID.get(wid)
            if core_spec is not None:
                if not all(user.has_permission(p) for p in core_spec.permissions):
                    continue
                entry_config = (
                    normalize_quick_actions_config(entry.get("config"))
                    if wid == "quick_actions"
                    else (dict(entry["config"]) if isinstance(entry.get("config"), dict) else {})
                )
                resolved = ResolvedDashboardWidget(
                    id=core_spec.id,
                    kind="core",
                    domain="core",
                    name=t(core_spec.name_key),
                    description=t(core_spec.description_key),
                    icon=core_spec.icon,
                    visible=is_vis,
                    span=span,
                    config=entry_config,
                )
                catalog_widgets.append(resolved)
                if is_vis:
                    active_widgets.append(resolved)
                continue

            bundle = self._by_id.get(wid)
            if bundle is None:
                continue
            if not bundle.user_can_access(user, disabled_domains=disabled):
                continue

            rendered_html: Markup | None = None
            if is_vis:
                try:
                    rendered_html = await self.render_plugin_widget_card(
                        bundle,
                        session=session,
                        user=user,
                        locale=locale,
                        t=t,
                        disabled_domains=disabled,
                    )
                except Exception as exc:
                    logger.warning("Failed to render dashboard widget %s: %s", bundle.id, exc)
                    rendered_html = Markup(
                        f'<div class="panel"><p style="margin:0;color:var(--text-secondary);">Widget unavailable: {bundle.id}</p></div>'
                    )

            resolved_plug = ResolvedDashboardWidget(
                id=bundle.id,
                kind="custom" if bundle.is_custom else "plugin",
                domain=bundle.domain,
                name=bundle.resolve_name(t),
                description=bundle.resolve_description(t),
                icon=bundle.icon,
                visible=is_vis,
                span=span,
                rendered_card_html=rendered_html,
            )
            catalog_widgets.append(resolved_plug)
            if is_vis:
                active_widgets.append(resolved_plug)

        return layout, active_widgets, catalog_widgets


@lru_cache
def get_dashboard_widget_loader_service() -> DashboardWidgetLoaderService:
    return DashboardWidgetLoaderService()
