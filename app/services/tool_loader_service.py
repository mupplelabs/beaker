from __future__ import annotations

import csv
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
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.config import get_settings
from app.models import Category
from app.services.auth_service import CurrentUserContext
from app.services.eseries_stock_service import ESeriesStockService
from app.services.icon_service import render_icon, resolve_icon_name
from app.services.inventory_service import InventoryService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

ToolMode = Literal["table", "widget", "python"]


class ToolError(Exception):
    """Base error for workbench tool discovery and execution."""


class ToolNotFoundError(ToolError):
    """Raised when a requested tool bundle does not exist."""


class ToolPermissionError(ToolError):
    """Raised when the current user lacks permissions required by tool.yaml."""


class ToolExecutionError(ToolError):
    """Raised when a Python tool handler rejects input or fails cleanly."""


@dataclass(frozen=True)
class ToolExecutionContext:
    """Read-only context passed to mode='python' handler.execute(payload, context)."""

    session: AsyncSession
    user: CurrentUserContext
    locale: str
    t: Callable[..., str]
    inventory_service: type[InventoryService] = InventoryService
    eseries_service: type[ESeriesStockService] = ESeriesStockService


@dataclass
class ToolBundle:
    id: str
    name: str
    name_key: str | None
    description: str
    description_key: str | None
    domain: str
    icon: str
    mode: ToolMode
    bundle_dir: Path
    is_custom: bool = False
    order: int = 100
    mobile: bool = True
    context_categories: tuple[str, ...] = field(default_factory=tuple)
    permissions: tuple[str, ...] = field(default_factory=lambda: ("item:read",))
    widget_path: Path | None = None
    table_headers: tuple[str, ...] = field(default_factory=tuple)
    table_rows: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    handler_path: Path | None = None
    _handler_fn: Callable[..., Any] | None = field(default=None, repr=False)

    @property
    def locales_dir(self) -> Path:
        return self.bundle_dir / "locales"

    def resolve_name(self, t: Callable[..., str]) -> str:
        if self.name_key:
            translated = t(self.name_key)
            if translated and translated != self.name_key:
                return translated
        auto_key = f"tools.{self.id}.name"
        translated = t(auto_key)
        if translated and translated != auto_key:
            return translated
        return self.name

    def resolve_description(self, t: Callable[..., str]) -> str:
        if self.description_key:
            translated = t(self.description_key)
            if translated and translated != self.description_key:
                return translated
        auto_key = f"tools.{self.id}.description"
        translated = t(auto_key)
        if translated and translated != auto_key:
            return translated
        return self.description

    def user_can_access(self, user: CurrentUserContext | None) -> bool:
        if user is None:
            return True
        if not user.can_access_plugin(self.domain) and self.domain != "general":
            return False
        if not self.permissions:
            return True
        return all(user.has_permission(perm) for perm in self.permissions)


class ToolLoaderService:
    """
    Discovers and executes declarative Workbench Tool Bundles (SPEC.md Section 8):
      1. Built-in domain tools: plugins/<domain>/tools/<tool_id>/
      2. Persistent user tools: <data_dir>/custom_tools/<tool_id>/
    Supports three authoring modes: 'table' (CSV), 'widget' (HTML/Alpine), and 'python' (stock-aware).
    """

    def __init__(
        self,
        plugins_dir: Path | None = None,
        custom_tools_dir: Path | None = None,
        templates_dir: Path | None = None,
    ) -> None:
        self._explicit_plugins_dir = plugins_dir
        self._explicit_custom_tools_dir = custom_tools_dir
        self._explicit_templates_dir = templates_dir
        self._tools: dict[tuple[str, str], ToolBundle] = {}
        self._by_id: dict[str, ToolBundle] = {}
        self._jinja_env: Environment | None = None
        self.reload_tools()

    @property
    def plugins_dir(self) -> Path:
        if self._explicit_plugins_dir is not None:
            return self._explicit_plugins_dir
        return get_settings().plugins_dir

    @property
    def custom_tools_dir(self) -> Path:
        if self._explicit_custom_tools_dir is not None:
            return self._explicit_custom_tools_dir
        return get_settings().custom_tools_dir

    @property
    def templates_dir(self) -> Path:
        if self._explicit_templates_dir is not None:
            return self._explicit_templates_dir
        return get_settings().repo_root / "app" / "templates"

    def reload_tools(self) -> list[ToolBundle]:
        self._tools.clear()
        self._by_id.clear()
        bundle_dirs: list[Path] = []

        # 1. Built-in domain plugin tools: plugins/<domain>/tools/<tool_id>/tool.yaml
        p_root = self.plugins_dir
        if p_root.exists():
            for domain_dir in sorted(p_root.iterdir()):
                if not domain_dir.is_dir() or domain_dir.name.startswith((".", "_")):
                    continue
                tools_root = domain_dir / "tools"
                if not tools_root.exists():
                    continue
                for candidate in sorted(tools_root.iterdir()):
                    if not candidate.is_dir() or candidate.name.startswith((".", "_")):
                        continue
                    manifest_file = candidate / "tool.yaml"
                    if manifest_file.exists():
                        bundle = self._load_bundle(
                            candidate,
                            default_domain=domain_dir.name,
                            is_custom=False,
                        )
                        if bundle is not None:
                            self._register_bundle(bundle)
                            bundle_dirs.append(bundle.bundle_dir)

        # 2. User custom tools: <data_dir>/custom_tools/<tool_id>/tool.yaml
        c_root = self.custom_tools_dir
        if c_root.exists():
            for candidate in sorted(c_root.iterdir()):
                if not candidate.is_dir() or candidate.name.startswith((".", "_")):
                    continue
                manifest_file = candidate / "tool.yaml"
                if manifest_file.exists():
                    bundle = self._load_bundle(
                        candidate,
                        default_domain="general",
                        is_custom=True,
                    )
                    if bundle is not None:
                        self._register_bundle(bundle)
                        bundle_dirs.append(bundle.bundle_dir)

        # Build Jinja2 environment capable of loading bundle widget.html + core partials
        loaders = [FileSystemLoader(str(self.templates_dir))]
        if bundle_dirs:
            loaders.append(FileSystemLoader([str(d) for d in bundle_dirs]))
        self._jinja_env = Environment(
            loader=ChoiceLoader(loaders),
            autoescape=select_autoescape(["html", "xml"]),
        )
        self._jinja_env.globals["icon"] = render_icon
        return self.list_tools()

    def _register_bundle(self, bundle: ToolBundle) -> None:
        self._tools[(bundle.domain, bundle.id)] = bundle
        self._by_id[bundle.id] = bundle

    def _load_bundle(
        self,
        bundle_dir: Path,
        *,
        default_domain: str,
        is_custom: bool,
    ) -> ToolBundle | None:
        manifest_path = bundle_dir / "tool.yaml"
        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                logger.warning("Ignoring invalid tool.yaml (not a mapping): %s", manifest_path)
                return None

            tool_id = str(raw.get("id") or bundle_dir.name).strip()
            name = str(raw.get("name") or tool_id.replace("_", " ").title()).strip()
            domain = str(raw.get("domain") or default_domain or "general").strip().lower()
            mode_raw = str(raw.get("mode") or "widget").strip().lower()
            if mode_raw not in ("table", "widget", "python"):
                logger.warning("Ignoring tool %s with unsupported mode '%s'", tool_id, mode_raw)
                return None
            mode: ToolMode = mode_raw  # type: ignore[assignment]

            icon = resolve_icon_name(str(raw.get("icon") or "calculator"))
            order = int(raw.get("order") or (200 if is_custom else 100))
            mobile_raw = raw.get("mobile")
            mobile = True if mobile_raw is None else bool(mobile_raw)
            description = str(raw.get("description") or "").strip()
            name_key = str(raw["name_key"]).strip() if raw.get("name_key") else None
            description_key = (
                str(raw["description_key"]).strip() if raw.get("description_key") else None
            )

            ctx_cats_raw = raw.get("context_categories") or []
            ctx_cats = (
                tuple(str(c).strip() for c in ctx_cats_raw if str(c).strip())
                if isinstance(ctx_cats_raw, list)
                else ()
            )
            perms_raw = raw.get("permissions")
            if isinstance(perms_raw, list) and perms_raw:
                perms = tuple(str(p).strip() for p in perms_raw if str(p).strip())
            else:
                perms = ("item:read",)

            widget_path: Path | None = None
            table_headers: tuple[str, ...] = ()
            table_rows: tuple[tuple[str, ...], ...] = ()
            handler_path: Path | None = None
            handler_fn: Callable[..., Any] | None = None

            if mode == "table":
                csv_path = bundle_dir / "table.csv"
                if not csv_path.exists():
                    logger.warning("Skipping table tool %s: missing table.csv", tool_id)
                    return None
                table_headers, table_rows = self._parse_csv_table(csv_path)
                if not table_headers:
                    logger.warning("Skipping table tool %s: empty table.csv", tool_id)
                    return None
            elif mode == "widget":
                w_path = bundle_dir / "widget.html"
                if not w_path.exists():
                    logger.warning("Skipping widget tool %s: missing widget.html", tool_id)
                    return None
                widget_path = w_path
            elif mode == "python":
                w_path = bundle_dir / "widget.html"
                h_path = bundle_dir / "handler.py"
                if not w_path.exists() or not h_path.exists():
                    logger.warning(
                        "Skipping python tool %s: requires widget.html and handler.py",
                        tool_id,
                    )
                    return None
                handler_fn = self._load_python_handler(tool_id, domain, h_path)
                if handler_fn is None:
                    return None
                widget_path = w_path
                handler_path = h_path

            return ToolBundle(
                id=tool_id,
                name=name,
                name_key=name_key,
                description=description,
                description_key=description_key,
                domain=domain,
                icon=icon,
                mode=mode,
                bundle_dir=bundle_dir,
                is_custom=is_custom,
                order=order,
                mobile=mobile,
                context_categories=ctx_cats,
                permissions=perms,
                widget_path=widget_path,
                table_headers=table_headers,
                table_rows=table_rows,
                handler_path=handler_path,
                _handler_fn=handler_fn,
            )
        except Exception as exc:
            logger.warning("Failed to load tool bundle %s: %s", manifest_path, exc)
            return None

    @staticmethod
    def _parse_csv_table(csv_path: Path) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
        text = csv_path.read_text(encoding="utf-8-sig")
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return (), ()
        reader = csv.reader(lines)
        all_rows = [[cell.strip() for cell in row] for row in reader if any(c.strip() for c in row)]
        if not all_rows:
            return (), ()
        headers = tuple(all_rows[0])
        col_count = len(headers)
        body_rows: list[tuple[str, ...]] = []
        for row in all_rows[1:]:
            padded = list(row[:col_count]) + [""] * max(0, col_count - len(row))
            body_rows.append(tuple(padded))
        return headers, tuple(body_rows)

    @staticmethod
    def _load_python_handler(
        tool_id: str,
        domain: str,
        handler_path: Path,
    ) -> Callable[..., Any] | None:
        mod_name = f"beaker_tool_{domain}_{tool_id}"
        spec = importlib.util.spec_from_file_location(mod_name, str(handler_path))
        if spec is None or spec.loader is None:
            logger.warning("Could not create module spec for %s", handler_path)
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        execute_fn = getattr(module, "execute", None)
        if not callable(execute_fn):
            logger.warning("Python tool %s handler.py does not expose execute()", tool_id)
            return None
        return execute_fn

    def list_tools(
        self,
        user: CurrentUserContext | None = None,
        *,
        disabled_domains: set[str] | None = None,
    ) -> list[ToolBundle]:
        ordered = sorted(
            self._tools.values(),
            key=lambda b: (0 if b.domain == "electronics" else 1, b.domain, b.order, b.id),
        )
        if disabled_domains:
            ordered = [b for b in ordered if b.domain not in disabled_domains]
        if user is None:
            return ordered
        return [b for b in ordered if b.user_can_access(user)]

    def get_tool(self, domain: str, tool_id: str) -> ToolBundle | None:
        key = ((domain or "").strip().lower(), (tool_id or "").strip())
        found = self._tools.get(key)
        if found is not None:
            return found
        by_id = self._by_id.get((tool_id or "").strip())
        if by_id and by_id.domain == key[0]:
            return by_id
        return None

    def get_tool_by_id(self, tool_id: str) -> ToolBundle | None:
        return self._by_id.get((tool_id or "").strip())

    def render_tool_widget(
        self,
        bundle: ToolBundle,
        *,
        t: Callable[..., str],
        locale: str,
        extra_ctx: dict[str, Any] | None = None,
    ) -> Markup:
        if bundle.mode == "table" or bundle.widget_path is None:
            return Markup("")
        if self._jinja_env is None:
            self.reload_tools()
        assert self._jinja_env is not None
        source = bundle.widget_path.read_text(encoding="utf-8")
        template = self._jinja_env.from_string(source)
        ctx: dict[str, Any] = {
            "t": t,
            "locale": locale,
            "tool": bundle,
            "tool_name": bundle.resolve_name(t),
            "tool_description": bundle.resolve_description(t),
            "execute_url": f"/api/tools/{bundle.domain}/{bundle.id}/execute",
        }
        if extra_ctx:
            ctx.update(extra_ctx)
        return Markup(template.render(**ctx))

    def build_drawer_tools_context(
        self,
        *,
        user: CurrentUserContext | None,
        t: Callable[..., str],
        locale: str,
        extra_ctx: dict[str, Any] | None = None,
        disabled_domains: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        tools = self.list_tools(user=user, disabled_domains=disabled_domains)
        rendered: list[dict[str, Any]] = []
        for bundle in tools:
            domain_label_key = f"plugins.{bundle.domain}.display_name"
            domain_translated = t(domain_label_key)
            if not domain_translated or domain_translated == domain_label_key:
                nav_key = f"nav.{bundle.domain}"
                nav_translated = t(nav_key)
                domain_label = (
                    nav_translated
                    if (nav_translated and nav_translated != nav_key)
                    else bundle.domain.replace("_", " ").title()
                )
            else:
                domain_label = domain_translated

            widget_html = (
                self.render_tool_widget(bundle, t=t, locale=locale, extra_ctx=extra_ctx)
                if bundle.mode in ("widget", "python")
                else Markup("")
            )
            rendered.append(
                {
                    "id": bundle.id,
                    "domain": bundle.domain,
                    "domain_label": domain_label,
                    "name": bundle.resolve_name(t),
                    "description": bundle.resolve_description(t),
                    "icon": bundle.icon,
                    "mode": bundle.mode,
                    "is_custom": bundle.is_custom,
                    "mobile": bundle.mobile,
                    "context_categories": list(bundle.context_categories),
                    "permissions": list(bundle.permissions),
                    "widget_html": widget_html,
                    "table_headers": list(bundle.table_headers),
                    "table_rows": [list(r) for r in bundle.table_rows],
                    "execute_url": f"/api/tools/{bundle.domain}/{bundle.id}/execute",
                }
            )
        return rendered

    def match_tools_for_category(
        self,
        category_trail: list[Any] | None,
        *,
        plugin_type: str | None = None,
        user: CurrentUserContext | None = None,
        t: Callable[..., str] | None = None,
        disabled_domains: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not category_trail:
            return []

        tokens: set[str] = set()
        for cat in category_trail:
            if isinstance(cat, str):
                if cat.strip():
                    tokens.add(cat.strip().lower())
                continue
            if isinstance(cat, dict):
                slug = str(cat.get("slug") or "").strip().lower()
                name = str(cat.get("name") or "").strip().lower()
                name_en = str(cat.get("name_en") or "").strip().lower()
                name_de = str(cat.get("name_de") or "").strip().lower()
                aliases = cat.get("aliases") or []
            else:
                slug = str(getattr(cat, "slug", "") or "").strip().lower()
                name = str(getattr(cat, "name", "") or "").strip().lower()
                name_en = str(getattr(cat, "name_en", "") or "").strip().lower()
                name_de = str(getattr(cat, "name_de", "") or "").strip().lower()
                aliases = getattr(cat, "aliases", None) or []

            if slug:
                tokens.add(slug)
                tokens.add(slug.split(".")[-1])
            for val in (name, name_en, name_de):
                if val:
                    tokens.add(val)
            for alias in aliases:
                if alias:
                    tokens.add(str(alias).strip().lower())

        if not tokens:
            return []

        translator = t or (lambda k, **_kw: k)
        matched: list[dict[str, Any]] = []
        for bundle in self.list_tools(user=user, disabled_domains=disabled_domains):
            if (
                plugin_type
                and bundle.domain not in (plugin_type.strip().lower(), "general")
            ):
                continue
            if not bundle.context_categories:
                continue
            bundle_targets = {c.strip().lower() for c in bundle.context_categories if c.strip()}
            if tokens.intersection(bundle_targets):
                matched.append(
                    {
                        "id": bundle.id,
                        "domain": bundle.domain,
                        "name": bundle.resolve_name(translator),
                        "description": bundle.resolve_description(translator),
                        "icon": bundle.icon,
                        "mode": bundle.mode,
                    }
                )
        return matched

    async def execute_tool(
        self,
        domain: str,
        tool_id: str,
        payload: dict[str, Any],
        *,
        session: AsyncSession,
        user: CurrentUserContext,
        locale: str = "en",
        t: Callable[..., str] | None = None,
    ) -> dict[str, Any]:
        bundle = self.get_tool(domain, tool_id)
        if bundle is None:
            raise ToolNotFoundError(f"Tool '{domain}/{tool_id}' not found.")
        if bundle.domain != "general" and not await SettingsService.is_plugin_enabled(
            session, bundle.domain
        ):
            raise ToolPermissionError(
                f"Domain plugin '{bundle.domain}' is currently disabled."
            )
        if not bundle.user_can_access(user):
            raise ToolPermissionError(
                f"Insufficient permissions to run tool '{bundle.id}'."
            )
        if bundle.mode != "python" or bundle._handler_fn is None:
            raise ToolExecutionError(
                f"Tool '{bundle.id}' has mode='{bundle.mode}' and does not execute server-side Python."
            )

        ctx = ToolExecutionContext(
            session=session,
            user=user,
            locale=locale,
            t=t or (lambda k, **_kw: k),
        )
        try:
            raw_res = bundle._handler_fn(payload or {}, ctx)
            if inspect.isawaitable(raw_res):
                result = await raw_res
            else:
                result = raw_res
        except ToolExecutionError:
            raise
        except ValueError as exc:
            raise ToolExecutionError(str(exc)) from exc
        except Exception as exc:
            logger.exception("Unhandled error in Python tool %s/%s", domain, tool_id)
            raise ToolExecutionError(f"Tool execution failed: {exc}") from exc

        if not isinstance(result, dict):
            raise ToolExecutionError("Tool handler must return a JSON-serializable dict.")
        return result

    def collect_locale_fragments(self, locale_code: str) -> list[dict[str, Any]]:
        fragments: list[dict[str, Any]] = []
        for bundle in self._tools.values():
            loc_file = bundle.locales_dir / f"{locale_code}.json"
            if not loc_file.exists():
                continue
            try:
                data = json.loads(loc_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    fragments.append(data)
            except Exception as exc:
                logger.warning("Failed to parse tool locale %s: %s", loc_file, exc)
        return fragments


@lru_cache
def get_tool_loader_service() -> ToolLoaderService:
    return ToolLoaderService()
