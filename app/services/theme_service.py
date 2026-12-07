from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from app.config import Settings, get_settings

ThemeBase = Literal["light", "dark"]

ALLOWED_ASSET_EXTENSIONS = frozenset({".svg", ".png", ".ico", ".webp", ".jpg", ".jpeg"})

_COMMENT_BLOCK_RE = re.compile(r"/\*(.*?)\*/", re.DOTALL)
_HEADER_TAG_RE = re.compile(
    r"@(theme-name|base|app-logo|favicon|apple-touch-icon)\s*:\s*([^\r\n@]+?)(?=\s+@[a-z-]+:|\r|\n|$)",
    re.IGNORECASE,
)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")

RESERVED_THEME_IDS = frozenset({"system", "light", "dark"})


@dataclass(frozen=True)
class ThemeBranding:
    app_logo: str
    favicon: str
    apple_touch_icon: str
    is_custom_logo: bool = False
    is_custom_favicon: bool = False
    is_custom_apple_touch_icon: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ThemeDefinition:
    id: str
    name: str
    base: ThemeBase
    builtin: bool
    filename: str | None = None
    css_url: str | None = None
    branding: ThemeBranding = ThemeBranding(
        app_logo="/static/branding/beaker-logo-light.svg",
        favicon="/static/branding/favicon-light.svg",
        apple_touch_icon="/static/branding/apple-touch-icon-light.png",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "base": self.base,
            "builtin": self.builtin,
            "filename": self.filename,
            "css_url": self.css_url,
            "branding": self.branding.to_dict(),
        }


@dataclass(frozen=True)
class ParsedThemeHeader:
    theme_name: str | None = None
    base: ThemeBase = "light"
    app_logo: str | None = None
    favicon: str | None = None
    apple_touch_icon: str | None = None


def default_branding_for_base(base: ThemeBase) -> ThemeBranding:
    if base == "dark":
        return ThemeBranding(
            app_logo="/static/branding/beaker-logo-dark.svg",
            favicon="/static/branding/favicon-dark.svg",
            apple_touch_icon="/static/branding/apple-touch-icon-dark.png",
        )
    return ThemeBranding(
        app_logo="/static/branding/beaker-logo-light.svg",
        favicon="/static/branding/favicon-light.svg",
        apple_touch_icon="/static/branding/apple-touch-icon-light.png",
    )


def _humanize_stem(stem: str) -> str:
    cleaned = re.sub(r"[-_]+", " ", stem).strip()
    return cleaned.title() if cleaned else "Custom Theme"


def _slugify_stem(stem: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("-", stem.strip().lower()).strip("-_")
    if not slug:
        slug = "custom-theme"
    if slug in RESERVED_THEME_IDS:
        slug = f"custom-{slug}"
    return slug


def parse_theme_header(css_text: str) -> ParsedThemeHeader:
    """Parse lightweight CSS comment metadata headers (@theme-name, @base, @app-logo, @favicon, @apple-touch-icon)."""
    raw_fields: dict[str, str] = {}
    # Scan top comment blocks (first 8 KB is more than enough for theme headers)
    head_slice = (css_text or "")[:8192]
    for block_match in _COMMENT_BLOCK_RE.finditer(head_slice):
        block = block_match.group(1)
        for tag_match in _HEADER_TAG_RE.finditer(block):
            key = tag_match.group(1).strip().lower()
            val = tag_match.group(2).strip().strip("*").strip().strip("\"'").strip()
            if val and key not in raw_fields:
                raw_fields[key] = val

    raw_base = (raw_fields.get("base") or "light").strip().lower()
    base: ThemeBase = "dark" if raw_base == "dark" else "light"

    return ParsedThemeHeader(
        theme_name=raw_fields.get("theme-name") or None,
        base=base,
        app_logo=raw_fields.get("app-logo") or None,
        favicon=raw_fields.get("favicon") or None,
        apple_touch_icon=raw_fields.get("apple-touch-icon") or None,
    )


def normalize_branding_asset_path(
    raw_path: str | None,
    *,
    default_url: str,
    settings: Settings,
    require_exists: bool = True,
) -> tuple[str, bool]:
    """Validate and normalize a theme branding path to a safe local URL with fallback."""
    if not raw_path:
        return default_url, False

    candidate = raw_path.strip().strip("\"'").strip()
    if not candidate:
        return default_url, False

    # Strip query string if present for validation
    clean_part = candidate.split("?", 1)[0].strip()
    low = clean_part.lower()

    # Block external URLs, protocol-relative URLs, data URIs, backslashes, or path traversal
    if (
        "://" in low
        or low.startswith(("//", "javascript:", "data:"))
        or "\\" in clean_part
        or ".." in clean_part.split("/")
    ):
        return default_url, False

    ext = Path(clean_part).suffix.lower()
    if ext not in ALLOWED_ASSET_EXTENSIONS:
        return default_url, False

    # Case 1: Built-in /static/branding/<rel>
    if clean_part.startswith("/static/branding/"):
        rel = clean_part[len("/static/branding/") :].lstrip("/")
        if not rel or ".." in Path(rel).parts:
            return default_url, False
        disk_target = (settings.branding_dir / rel).resolve()
        try:
            disk_target.relative_to(settings.branding_dir.resolve())
        except ValueError:
            return default_url, False
        if require_exists and not disk_target.is_file():
            return default_url, False
        return f"/static/branding/{rel}", True

    # Case 2: Custom theme assets under /custom-themes/assets/<rel>, /data/custom_themes/assets/<rel>, assets/<rel>, or bare <filename>
    prefixes = (
        "/custom-themes/assets/",
        "/data/custom_themes/assets/",
        "./data/custom_themes/assets/",
        "data/custom_themes/assets/",
        "./assets/",
        "assets/",
    )
    rel_asset: str | None = None
    for pref in prefixes:
        if clean_part.startswith(pref):
            rel_asset = clean_part[len(pref) :].lstrip("/")
            break
    if rel_asset is None and not clean_part.startswith("/"):
        rel_asset = clean_part.lstrip("./")

    if not rel_asset or ".." in Path(rel_asset).parts:
        return default_url, False

    assets_root = settings.custom_theme_assets_dir.resolve()
    disk_asset = (assets_root / rel_asset).resolve()
    try:
        disk_asset.relative_to(assets_root)
    except ValueError:
        return default_url, False

    if require_exists and not disk_asset.is_file():
        return default_url, False

    mtime_q = f"?v={int(disk_asset.stat().st_mtime)}" if disk_asset.is_file() else ""
    return f"/custom-themes/assets/{rel_asset}{mtime_q}", True


class ThemeLoaderService:
    """Discovers built-in and drop-in user CSS themes (./data/custom_themes/*.css) and branding metadata."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._custom_themes_cache: list[ThemeDefinition] | None = None

    @property
    def settings(self) -> Settings:
        return get_settings()

    def ensure_directories(self) -> None:
        s = self.settings
        s.custom_themes_dir.mkdir(parents=True, exist_ok=True)
        s.custom_theme_assets_dir.mkdir(parents=True, exist_ok=True)

    def builtin_themes(self) -> list[ThemeDefinition]:
        return [
            ThemeDefinition(
                id="light",
                name="Clean Studio Light",
                base="light",
                builtin=True,
                branding=default_branding_for_base("light"),
            ),
            ThemeDefinition(
                id="dark",
                name="Deep Slate Dark",
                base="dark",
                builtin=True,
                branding=default_branding_for_base("dark"),
            ),
        ]

    def scan_custom_themes(self) -> list[ThemeDefinition]:
        self.ensure_directories()
        s = self.settings
        discovered: list[ThemeDefinition] = []
        seen_ids: set[str] = set()

        for css_file in sorted(s.custom_themes_dir.glob("*.css")):
            if not css_file.is_file():
                continue
            try:
                css_text = css_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            parsed = parse_theme_header(css_text)
            theme_id = _slugify_stem(css_file.stem)
            if theme_id in seen_ids:
                suffix = 2
                while f"{theme_id}-{suffix}" in seen_ids:
                    suffix += 1
                theme_id = f"{theme_id}-{suffix}"
            seen_ids.add(theme_id)

            defaults = default_branding_for_base(parsed.base)
            logo_url, is_custom_logo = normalize_branding_asset_path(
                parsed.app_logo,
                default_url=defaults.app_logo,
                settings=s,
                require_exists=True,
            )
            fav_url, is_custom_fav = normalize_branding_asset_path(
                parsed.favicon,
                default_url=defaults.favicon,
                settings=s,
                require_exists=True,
            )
            touch_url, is_custom_touch = normalize_branding_asset_path(
                parsed.apple_touch_icon,
                default_url=defaults.apple_touch_icon,
                settings=s,
                require_exists=True,
            )

            mtime = int(css_file.stat().st_mtime)
            discovered.append(
                ThemeDefinition(
                    id=theme_id,
                    name=parsed.theme_name or _humanize_stem(css_file.stem),
                    base=parsed.base,
                    builtin=False,
                    filename=css_file.name,
                    css_url=f"/custom-themes/{css_file.name}?v={mtime}",
                    branding=ThemeBranding(
                        app_logo=logo_url,
                        favicon=fav_url,
                        apple_touch_icon=touch_url,
                        is_custom_logo=is_custom_logo,
                        is_custom_favicon=is_custom_fav,
                        is_custom_apple_touch_icon=is_custom_touch,
                    ),
                )
            )

        self._custom_themes_cache = discovered
        return list(discovered)

    def get_custom_themes(self) -> list[ThemeDefinition]:
        if self._custom_themes_cache is None:
            return self.scan_custom_themes()
        return list(self._custom_themes_cache)

    def reload_themes(self) -> list[ThemeDefinition]:
        return self.scan_custom_themes()

    def get_all_themes(self) -> list[ThemeDefinition]:
        return self.builtin_themes() + self.get_custom_themes()

    def is_valid_theme_choice(self, choice: str | None) -> bool:
        clean = (choice or "").strip().lower()
        if clean in ("system", "light", "dark"):
            return True
        return any(t.id == clean for t in self.get_custom_themes())

    def normalize_theme_choice(self, choice: str | None, fallback: str = "system") -> str:
        clean = (choice or "").strip().lower()
        if self.is_valid_theme_choice(clean):
            return clean
        return fallback

    def resolve_theme_context(self, default_choice: str | None) -> dict[str, Any]:
        """Build complete server & client theme registry and fallback branding context for base.html."""
        choice = self.normalize_theme_choice(default_choice, fallback="system")
        builtins = {t.id: t for t in self.builtin_themes()}
        customs = {t.id: t for t in self.get_custom_themes()}

        active_custom: ThemeDefinition | None = customs.get(choice)
        if active_custom is not None:
            initial_base: ThemeBase = active_custom.base
            initial_branding = active_custom.branding
        elif choice == "dark":
            initial_base = "dark"
            initial_branding = builtins["dark"].branding
        else:
            # For both 'light' and 'system' SSR fallback, start on Clean Studio Light;
            # synchronous <head> script upgrades 'system' immediately if prefers-color-scheme: dark.
            initial_base = "light"
            initial_branding = builtins["light"].branding

        registry: dict[str, dict[str, Any]] = {
            "light": builtins["light"].to_dict(),
            "dark": builtins["dark"].to_dict(),
        }
        for cid, ctheme in customs.items():
            registry[cid] = ctheme.to_dict()

        return {
            "default_theme_mode": choice,
            "initial_base_theme": initial_base,
            "active_custom_theme": active_custom,
            "initial_branding": initial_branding,
            "builtin_themes": list(builtins.values()),
            "custom_themes": list(customs.values()),
            "theme_registry": registry,
        }


_theme_loader_singleton: ThemeLoaderService | None = None
_theme_loader_data_dir: Path | None = None


def get_theme_loader_service() -> ThemeLoaderService:
    global _theme_loader_singleton, _theme_loader_data_dir
    current_data_dir = get_settings().data_dir.resolve()
    if _theme_loader_singleton is None or _theme_loader_data_dir != current_data_dir:
        _theme_loader_singleton = ThemeLoaderService()
        _theme_loader_data_dir = current_data_dir
    return _theme_loader_singleton
