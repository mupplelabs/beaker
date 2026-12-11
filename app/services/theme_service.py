from __future__ import annotations

import io
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image, UnidentifiedImageError

from app.config import Settings, get_settings

ThemeBase = Literal["light", "dark"]
ErrorBannerStyle = Literal["standard", "guru"]


def normalize_error_style(value: str | None) -> ErrorBannerStyle:
    clean = (value or "").strip().lower()
    return "guru" if clean == "guru" else "standard"

ALLOWED_ASSET_EXTENSIONS = frozenset({".svg", ".png", ".ico", ".webp", ".jpg", ".jpeg"})
ALLOWED_UPLOAD_ASSET_EXTENSIONS = frozenset({".svg", ".png", ".ico", ".webp"})
MAX_BRANDING_ASSET_BYTES = 2 * 1024 * 1024  # 2 MB
_SVG_DANGEROUS_RE = re.compile(
    r"<\s*script\b|javascript:|vbscript:|\bon[a-z0-9_]+\s*=",
    re.IGNORECASE,
)


class BrandingAssetTooLargeError(ValueError):
    """Raised when an uploaded theme branding asset exceeds MAX_BRANDING_ASSET_BYTES."""

_COMMENT_BLOCK_RE = re.compile(r"/\*(.*?)\*/", re.DOTALL)
_HEADER_TAG_RE = re.compile(
    r"@(theme-name|base|app-logo|favicon|apple-touch-icon|error-style)\s*:\s*([^\r\n@]+?)(?=\s+@[a-z-]+:|\r|\n|$)",
    re.IGNORECASE,
)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_SAFE_COLOR_RE = re.compile(
    r"^(?:#[0-9a-fA-F]{3,8}|(?:rgb|hsl)a?\(\s*[0-9.,%\s/]+\s*\))$"
)
_SAFE_FONT_STACK_RE = re.compile(r"""^[a-zA-Z0-9\s,\-_"'.]{1,240}$""")

RESERVED_THEME_IDS = frozenset({"system", "light", "dark"})

FONT_SANS_PRESETS: dict[str, str] = {
    "system_native": '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, Helvetica, Arial, sans-serif',
    "inter_studio": '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    "geometric_sans": '"Geist", "Avenir Next", "Century Gothic", "Helvetica Neue", sans-serif',
    "humanist_sans": '"Gill Sans", "Optima", "Candara", "Segoe UI", "Trebuchet MS", sans-serif',
}

FONT_MONO_PRESETS: dict[str, str] = {
    "system_mono": 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Monaco, Consolas, monospace',
    "jetbrains_mono": '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    "ibm_plex_mono": '"IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
}

FONT_TOKEN_KEYS: frozenset[str] = frozenset({"--font-sans", "--font-mono"})

BUILDER_TOKEN_PRESETS: dict[ThemeBase, dict[str, str]] = {
    "light": {
        "--bg-canvas": "#fafafa",
        "--bg-surface": "#ffffff",
        "--bg-surface-elevated": "#f4f4f5",
        "--text-heading": "#09090b",
        "--text-primary": "#18181b",
        "--text-muted": "#71717a",
        "--border-subtle": "#e2e8f0",
        "--border-strong": "#cbd5e1",
        "--btn-primary-bg": "#171717",
        "--btn-primary-fg": "#ffffff",
        "--accent-primary": "#2563eb",
        "--amber": "#d97706",
        "--emerald": "#10b981",
        "--footprint-bg": "#f8fafc",
        "--footprint-fg": "#0f172a",
        "--font-sans": FONT_SANS_PRESETS["inter_studio"],
        "--font-mono": FONT_MONO_PRESETS["jetbrains_mono"],
    },
    "dark": {
        "--bg-canvas": "#141416",
        "--bg-surface": "#1d1d20",
        "--bg-surface-elevated": "#27272a",
        "--text-heading": "#fafafa",
        "--text-primary": "#e4e4e7",
        "--text-muted": "#a1a1aa",
        "--border-subtle": "#2e2e34",
        "--border-strong": "#3f3f46",
        "--btn-primary-bg": "#e5e5e5",
        "--btn-primary-fg": "#141416",
        "--accent-primary": "#3b82f6",
        "--amber": "#d97706",
        "--emerald": "#34d399",
        "--footprint-bg": "#f4f4f5",
        "--footprint-fg": "#18181b",
        "--font-sans": FONT_SANS_PRESETS["inter_studio"],
        "--font-mono": FONT_MONO_PRESETS["jetbrains_mono"],
    },
}

BUILDER_TOKEN_KEYS: tuple[str, ...] = tuple(BUILDER_TOKEN_PRESETS["dark"].keys())


def _sanitize_header_line(value: str | None) -> str:
    if not value:
        return ""
    cleaned = re.sub(r"[\r\n\x00-\x1f]+", " ", value).replace("*/", "").replace("/*", "").strip()
    return cleaned


def validate_css_color_token(prop: str, value: str) -> str:
    candidate = (value or "").strip()
    if not _SAFE_COLOR_RE.match(candidate):
        raise ValueError(f"Invalid CSS color value for {prop}: {value!r}")
    return candidate


def validate_css_font_stack(prop: str, value: str) -> str:
    candidate = re.sub(r"\s+", " ", (value or "").strip())
    low_key = candidate.lower()
    if prop == "--font-sans" and low_key in FONT_SANS_PRESETS:
        return FONT_SANS_PRESETS[low_key]
    if prop == "--font-mono" and low_key in FONT_MONO_PRESETS:
        return FONT_MONO_PRESETS[low_key]
    if (
        not candidate
        or not _SAFE_FONT_STACK_RE.match(candidate)
        or candidate.count('"') % 2 != 0
        or candidate.count("'") % 2 != 0
    ):
        raise ValueError(f"Invalid CSS font-family stack for {prop}: {value!r}")
    return candidate


def build_custom_theme_css(
    *,
    name: str,
    base: ThemeBase = "dark",
    tokens: Mapping[str, str] | None = None,
    app_logo: str | None = None,
    favicon: str | None = None,
    apple_touch_icon: str | None = None,
    error_style: ErrorBannerStyle = "standard",
) -> str:
    """Format a validated Beaker Custom Theme CSS stylesheet from metadata + token values."""
    clean_name = _sanitize_header_line(name)
    if not clean_name:
        raise ValueError("Theme name is required.")

    norm_base: ThemeBase = "dark" if str(base).strip().lower() == "dark" else "light"
    preset = dict(BUILDER_TOKEN_PRESETS[norm_base])
    if tokens:
        for key in BUILDER_TOKEN_KEYS:
            raw_val = tokens.get(key)
            if raw_val is not None and str(raw_val).strip():
                if key in FONT_TOKEN_KEYS:
                    preset[key] = validate_css_font_stack(key, str(raw_val))
                else:
                    preset[key] = validate_css_color_token(key, str(raw_val))

    header_lines = [
        "/*",
        f" * @theme-name: {clean_name}",
        f" * @base: {norm_base}",
    ]
    clean_logo = _sanitize_header_line(app_logo)
    clean_fav = _sanitize_header_line(favicon)
    clean_touch = _sanitize_header_line(apple_touch_icon)
    if clean_logo:
        header_lines.append(f" * @app-logo: {clean_logo}")
    if clean_fav:
        header_lines.append(f" * @favicon: {clean_fav}")
    if clean_touch:
        header_lines.append(f" * @apple-touch-icon: {clean_touch}")
    if normalize_error_style(error_style) == "guru":
        header_lines.append(" * @error-style: guru")
    header_lines.append(" */")

    body_lines = [
        "",
        ":root {",
        "  /* Surfaces & Typography */",
        f"  --bg-canvas: {preset['--bg-canvas']};",
        f"  --bg-surface: {preset['--bg-surface']};",
        f"  --bg-surface-elevated: {preset['--bg-surface-elevated']};",
        "  --bg-surface-hover: var(--bg-surface-elevated);",
        "  --bg-input: var(--bg-canvas);",
        f"  --text-heading: {preset['--text-heading']};",
        f"  --text-primary: {preset['--text-primary']};",
        f"  --text-muted: {preset['--text-muted']};",
        "",
        "  /* Hairline Borders */",
        f"  --border-subtle: {preset['--border-subtle']};",
        "  --border-default: var(--border-subtle);",
        f"  --border-strong: {preset['--border-strong']};",
        "",
        "  /* Primary Button, Accent & Status */",
        f"  --btn-primary-bg: {preset['--btn-primary-bg']};",
        f"  --btn-primary-fg: {preset['--btn-primary-fg']};",
        f"  --btn-primary-hover: {preset['--btn-primary-bg']};",
        f"  --accent-primary: {preset['--accent-primary']};",
        f"  --amber: {preset['--amber']};",
        f"  --emerald: {preset['--emerald']};",
        f"  --accent: {preset['--emerald']};",
        "",
        "  /* Footprint & Package Symbols (TO-92, DIP-14, DIP-8, SMD) */",
        f"  --footprint-bg: {preset['--footprint-bg']};",
        f"  --footprint-fg: {preset['--footprint-fg']};",
        "  --footprint-border: var(--border-subtle);",
        "  --footprint-badge-bg: var(--footprint-bg);",
        "  --footprint-badge-fg: var(--footprint-fg);",
        "  --footprint-badge-border: var(--footprint-border);",
        "",
        "  /* Typography & Fonts (Offline-First Local Stacks) */",
        f"  --font-sans: {preset['--font-sans']};",
        f"  --font-mono: {preset['--font-mono']};",
        "}",
        "",
    ]
    return "\n".join(header_lines + body_lines)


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
    error_style: ErrorBannerStyle = "standard"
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
            "error_style": self.error_style,
            "branding": self.branding.to_dict(),
        }


@dataclass(frozen=True)
class ParsedThemeHeader:
    theme_name: str | None = None
    base: ThemeBase = "light"
    app_logo: str | None = None
    favicon: str | None = None
    apple_touch_icon: str | None = None
    error_style: ErrorBannerStyle = "standard"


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
        error_style=normalize_error_style(raw_fields.get("error-style")),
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
                name="Deep Charcoal Dark",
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
                    error_style=parsed.error_style,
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

    def save_custom_theme(
        self,
        *,
        name: str,
        slug: str | None = None,
        base: ThemeBase = "dark",
        tokens: Mapping[str, str] | None = None,
        app_logo: str | None = None,
        favicon: str | None = None,
        apple_touch_icon: str | None = None,
        error_style: ErrorBannerStyle = "standard",
    ) -> ThemeDefinition:
        """Write a validated Custom Theme CSS file into custom_themes_dir and reload the registry."""
        self.ensure_directories()
        css_text = build_custom_theme_css(
            name=name,
            base=base,
            tokens=tokens,
            app_logo=app_logo,
            favicon=favicon,
            apple_touch_icon=apple_touch_icon,
            error_style=error_style,
        )
        safe_slug = _slugify_stem(slug or name)
        themes_root = self.settings.custom_themes_dir.resolve()
        target_path = (themes_root / f"{safe_slug}.css").resolve()
        try:
            target_path.relative_to(themes_root)
        except ValueError as exc:
            raise ValueError("Invalid custom theme target path.") from exc

        target_path.write_text(css_text, encoding="utf-8")
        discovered = self.reload_themes()
        for item in discovered:
            if item.filename == target_path.name or item.id == safe_slug:
                return item
        raise RuntimeError(f"Saved custom theme '{target_path.name}' could not be loaded.")

    def delete_custom_theme(self, theme_id_or_filename: str) -> ThemeDefinition:
        """Delete an installed Custom Theme CSS file from custom_themes_dir and reload the registry."""
        self.ensure_directories()
        clean = (theme_id_or_filename or "").strip().lower()
        if not clean or clean in RESERVED_THEME_IDS:
            raise ValueError("Built-in themes cannot be deleted.")

        discovered = self.scan_custom_themes()
        target: ThemeDefinition | None = None
        for item in discovered:
            fname_low = (item.filename or "").lower()
            if item.id == clean or fname_low == clean or fname_low == f"{clean}.css":
                target = item
                break

        if target is None or not target.filename:
            raise FileNotFoundError(f"Custom theme '{theme_id_or_filename}' was not found.")

        themes_root = self.settings.custom_themes_dir.resolve()
        target_path = (themes_root / Path(target.filename).name).resolve()
        try:
            target_path.relative_to(themes_root)
        except ValueError as exc:
            raise ValueError("Invalid custom theme path.") from exc

        if target_path.suffix.lower() != ".css" or not target_path.is_file():
            raise FileNotFoundError(f"Custom theme file '{target.filename}' does not exist.")

        target_path.unlink()
        self.reload_themes()
        return target

    def save_branding_asset(
        self,
        *,
        filename: str,
        content: bytes,
        slot: str = "",
    ) -> dict[str, Any]:
        """Validate (.svg, .png, .ico, .webp, <= 2 MB) and save a theme branding asset into custom_theme_assets_dir."""
        self.ensure_directories()
        if not content:
            raise ValueError("Uploaded branding file is empty.")
        if len(content) > MAX_BRANDING_ASSET_BYTES:
            raise BrandingAssetTooLargeError("Branding file exceeds the 2 MB maximum size limit.")

        raw_name = Path((filename or "").replace("\\", "/")).name
        ext = Path(raw_name).suffix.lower()
        if ext not in ALLOWED_UPLOAD_ASSET_EXTENSIONS:
            raise ValueError(
                "Unsupported branding file format. Allowed formats: .svg, .png, .ico, .webp."
            )

        if ext == ".svg":
            try:
                svg_text = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Invalid UTF-8 SVG file.") from exc
            if "<svg" not in svg_text.lower():
                raise ValueError("SVG file does not contain a valid <svg> root element.")
            if _SVG_DANGEROUS_RE.search(svg_text):
                raise ValueError("SVG file contains disallowed script or event handler attributes.")
        else:
            expected_formats = {
                ".png": {"PNG"},
                ".ico": {"ICO", "PNG"},
                ".webp": {"WEBP"},
            }[ext]
            try:
                with Image.open(io.BytesIO(content)) as im:
                    fmt = (im.format or "").upper()
                    im.verify()
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                raise ValueError(f"Invalid or corrupted {ext} image file.") from exc
            if fmt not in expected_formats:
                raise ValueError(
                    f"File content ({fmt or 'unknown'}) does not match '{ext}' extension."
                )

        raw_stem = Path(raw_name).stem or (slot or "branding-asset")
        safe_stem = re.sub(r"[^a-z0-9_-]+", "-", raw_stem.strip().lower()).strip("-_") or "branding-asset"
        safe_filename = f"{safe_stem}{ext}"

        assets_root = self.settings.custom_theme_assets_dir.resolve()
        target_path = (assets_root / safe_filename).resolve()
        try:
            target_path.relative_to(assets_root)
        except ValueError as exc:
            raise ValueError("Invalid branding asset destination path.") from exc

        target_path.write_bytes(content)
        mtime = int(target_path.stat().st_mtime)
        self.reload_themes()

        clean_slot = slot.strip().lower() if slot else ""
        canonical_url = f"/custom-themes/assets/{safe_filename}"
        return {
            "uploaded": True,
            "filename": safe_filename,
            "path": canonical_url,
            "url": canonical_url,
            "preview_url": f"{canonical_url}?v={mtime}",
            "size_bytes": len(content),
            "slot": clean_slot,
        }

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

    def resolve_theme_context(
        self,
        default_choice: str | None,
        *,
        global_error_style: str | None = "standard",
    ) -> dict[str, Any]:
        """Build complete server & client theme registry and fallback branding context for base.html."""
        choice = self.normalize_theme_choice(default_choice, fallback="system")
        norm_global_err = normalize_error_style(global_error_style)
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

        initial_error_style: ErrorBannerStyle = (
            "guru"
            if (
                norm_global_err == "guru"
                or (active_custom is not None and active_custom.error_style == "guru")
            )
            else "standard"
        )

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
            "global_error_banner_style": norm_global_err,
            "initial_error_style": initial_error_style,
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
