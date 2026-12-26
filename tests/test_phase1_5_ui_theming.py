from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.routers.views import templates
from app.services import (
    AuthService,
    InventoryService,
    get_theme_loader_service,
    parse_theme_header,
    render_icon,
)

EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF]")


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase15_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")

    get_settings.cache_clear()
    await configure_engine(db_url)
    await init_db()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await dispose_engine()
    get_settings.cache_clear()


def test_flat_svg_icon_helper_macro_and_local_branding_assets() -> None:
    svg = str(render_icon("package", size=20, css_class="nav-ic"))
    assert 'stroke="currentColor"' in svg
    assert 'stroke-width="1.75"' in svg
    assert 'fill="none"' in svg
    assert 'viewBox="0 0 24 24"' in svg
    assert 'width="20"' in svg
    assert 'data-icon="package"' in svg
    assert 'aria-hidden="true"' in svg

    labelled = str(render_icon("electronics", aria_label="Electronics module"))
    assert 'data-icon="cpu"' in labelled
    assert 'role="img"' in labelled
    assert 'aria-label="Electronics module"' in labelled

    # Verify reusable Jinja2 macro {% from "macros/icons.html" import icon %}
    tmpl = templates.env.from_string(
        '{% from "macros/icons.html" import icon %}{{ icon("sparkles", size=16) }}'
    )
    rendered_macro = tmpl.render()
    assert 'data-icon="sparkles"' in rendered_macro
    assert 'stroke="currentColor"' in rendered_macro
    assert 'stroke-width="1.75"' in rendered_macro
    assert 'fill="none"' in rendered_macro

    # Verify bundled branding assets & 180x180 opaque RGB Apple Touch Icons
    branding_dir = get_settings().repo_root / "app" / "static" / "branding"
    for svg_name in (
        "beaker-logo-light.svg",
        "beaker-logo-dark.svg",
        "favicon-light.svg",
        "favicon-dark.svg",
        "icons.svg",
    ):
        p = branding_dir / svg_name
        assert p.is_file(), f"Missing {svg_name}"
        assert "<svg" in p.read_text(encoding="utf-8")

    for png_name in (
        "apple-touch-icon.png",
        "apple-touch-icon-light.png",
        "apple-touch-icon-dark.png",
    ):
        png_path = branding_dir / png_name
        assert png_path.is_file(), f"Missing {png_name}"
        with Image.open(png_path) as im:
            assert im.format == "PNG"
            assert im.size == (180, 180)
            assert im.mode == "RGB"  # Opaque PNG without alpha transparency


def test_clean_studio_light_and_deep_charcoal_dark_css_tokens() -> None:
    css_path = get_settings().repo_root / "app" / "static" / "css" / "beaker.css"
    css = css_path.read_text(encoding="utf-8")

    assert "--bg-dark: #141416;" in css
    assert "--surface-dark: #1d1d20;" in css
    assert "--surface-elevated-dark: #27272a;" in css
    assert "--border-dark: #2e2e34;" in css
    assert "--bg-light: #fafafa;" in css
    assert "--surface-light: #ffffff;" in css
    assert "--border-light: #e2e8f0;" in css
    assert "--bg-canvas:" in css
    assert "--bg-surface:" in css
    assert "--border-subtle:" in css
    assert "--btn-primary-bg:" in css
    assert "--footprint-bg:" in css
    assert "--footprint-fg:" in css


def test_parse_theme_header_single_line_and_multiline_branding() -> None:
    single = "/* @theme-name: Compact Slate @base: dark */ :root { --bg-canvas: #111827; }"
    parsed_single = parse_theme_header(single)
    assert parsed_single.theme_name == "Compact Slate"
    assert parsed_single.base == "dark"
    assert parsed_single.app_logo is None
    assert parsed_single.favicon is None
    assert parsed_single.apple_touch_icon is None

    multi = """/*
     * @theme-name: Acme Lab Light
     * @base: light
     * @app-logo: /custom-themes/assets/acme-logo.svg
     * @favicon: assets/acme-fav.svg
     * @apple-touch-icon: /data/custom_themes/assets/acme-180.png
     */
    :root { --accent-primary: #0ea5e9; }
    """
    parsed_multi = parse_theme_header(multi)
    assert parsed_multi.theme_name == "Acme Lab Light"
    assert parsed_multi.base == "light"
    assert parsed_multi.app_logo == "/custom-themes/assets/acme-logo.svg"
    assert parsed_multi.favicon == "assets/acme-fav.svg"
    assert parsed_multi.apple_touch_icon == "/data/custom_themes/assets/acme-180.png"


async def test_views_emoji_free_svg_icons_and_three_way_theme_switcher(client: AsyncClient) -> None:
    # Seed a bin and low-stock item so KPI badges, rows, and drawers render full UI elements
    bin_resp = await client.post("/api/locations", json={"name": "Studio Shelf A1"})
    assert bin_resp.status_code == 201
    loc_id = bin_resp.json()["id"]

    item_resp = await client.post(
        "/api/items",
        json={
            "name": "STM32G031F8P6 MCU",
            "plugin_type": "electronics",
            "category_path": ["Electronics", "Microcontrollers"],
            "storage_location_id": loc_id,
            "initial_quantity": 1,
            "min_quantity": 5,
            "attributes": {"mpn": "STM32G031F8P6", "package": "TSSOP-20", "component_class": "mcu"},
        },
    )
    assert item_resp.status_code == 201
    item_id = item_resp.json()["id"]

    for route in (
        "/",
        "/inventory",
        f"/locations/{loc_id}",
        f"/items/{item_id}",
        f"/items/{item_id}/drawer",
        "/items/capture",
        "/projects",
        "/restock",
        "/admin",
    ):
        resp = await client.get(route)
        assert resp.status_code == 200, f"Failed GET {route}"
        html = resp.text
        # Zero emojis across rendered HTML (⌘ in ⌘K / ⌘F shortcut is allowed)
        stripped = html.replace("⌘K", "").replace("⌘F", "")
        found_emojis = EMOJI_RE.findall(stripped)
        assert not found_emojis, f"Found unexpected emoji/glyph {set(found_emojis)} on {route}"
        assert 'stroke="currentColor"' in html
        assert 'stroke-width="1.75"' in html

    dash_html = (await client.get("/")).text
    assert 'id="beaker-theme-switcher"' in dash_html
    assert 'data-theme-option="system"' in dash_html
    assert 'data-theme-option="light"' in dash_html
    assert 'data-theme-option="dark"' in dash_html
    assert 'data-theme-mode="system"' in dash_html
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in dash_html
    assert 'rel="apple-touch-icon" sizes="180x180"' in dash_html
    assert 'id="beaker-favicon"' in dash_html
    assert 'id="beaker-brand-logo"' in dash_html


async def test_custom_theme_discovery_branding_fallbacks_and_admin_reload(client: AsyncClient) -> None:
    settings = get_settings()
    themes_dir = settings.custom_themes_dir
    assets_dir = settings.custom_theme_assets_dir
    themes_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Initially zero custom themes
    init_list = await client.get("/api/admin/themes")
    assert init_list.status_code == 200
    assert init_list.json()["custom"] == []

    # Create valid custom branding assets on disk
    (assets_dir / "nord-logo.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/></svg>',
        encoding="utf-8",
    )
    (assets_dir / "nord-fav.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16"/></svg>',
        encoding="utf-8",
    )
    Image.new("RGB", (180, 180), (46, 52, 64)).save(assets_dir / "nord-180.png", format="PNG")

    # Theme 1: Valid custom dark theme with custom branding assets
    (themes_dir / "nord-workbench.css").write_text(
        """/*
         * @theme-name: Nord Workbench
         * @base: dark
         * @app-logo: /custom-themes/assets/nord-logo.svg
         * @favicon: assets/nord-fav.svg
         * @apple-touch-icon: /data/custom_themes/assets/nord-180.png
         */
        :root {
          --bg-canvas: #242933;
          --bg-surface: #2e3440;
          --accent-primary: #88c0d0;
        }
        """,
        encoding="utf-8",
    )

    # Theme 2: Custom light theme with missing/unsafe branding paths -> must fall back cleanly to built-ins
    (themes_dir / " unsafe_fallback.css").write_text(
        """/*
         * @theme-name: Safe Studio Fallback
         * @base: light
         * @app-logo: https://evil.example.com/logo.svg
         * @favicon: ../../etc/passwd.svg
         * @apple-touch-icon: assets/does-not-exist.png
         */
        :root { --accent-primary: #0284c7; }
        """,
        encoding="utf-8",
    )

    # Trigger HTMX Reload Custom Themes in /admin
    reload_htmx = await client.post(
        "/admin/themes/reload",
        headers={"HX-Request": "true"},
    )
    assert reload_htmx.status_code == 200
    assert "Nord Workbench" in reload_htmx.text
    assert "Safe Studio Fallback" in reload_htmx.text
    assert "@app-logo" in reload_htmx.text
    assert "@favicon" in reload_htmx.text
    assert "@apple-touch-icon" in reload_htmx.text

    # Verify JSON API reload & parsed branding metadata + fallbacks
    api_reload = await client.post("/api/admin/themes/reload")
    assert api_reload.status_code == 200
    payload = api_reload.json()
    assert payload["count"] == 2
    by_id = {t["id"]: t for t in payload["custom"]}

    nord = by_id["nord-workbench"]
    assert nord["name"] == "Nord Workbench"
    assert nord["base"] == "dark"
    assert nord["branding"]["app_logo"].startswith("/custom-themes/assets/nord-logo.svg")
    assert nord["branding"]["favicon"].startswith("/custom-themes/assets/nord-fav.svg")
    assert nord["branding"]["apple_touch_icon"].startswith("/custom-themes/assets/nord-180.png")

    fallback_theme = by_id["unsafe_fallback"]
    assert fallback_theme["base"] == "light"
    assert fallback_theme["branding"]["app_logo"] == "/static/branding/beaker-logo-light.svg"
    assert fallback_theme["branding"]["favicon"] == "/static/branding/favicon-light.svg"
    assert fallback_theme["branding"]["apple_touch_icon"] == "/static/branding/apple-touch-icon-light.png"

    # Static mounts serve both the custom CSS and custom branding assets
    css_resp = await client.get("/custom-themes/nord-workbench.css")
    assert css_resp.status_code == 200
    assert "--bg-canvas: #242933;" in css_resp.text

    asset_resp = await client.get("/custom-themes/assets/nord-logo.svg")
    assert asset_resp.status_code == 200
    assert "<svg" in asset_resp.text

    # Setting Nord Workbench as the default terminal theme via /admin renders its CSS & branding in base.html
    set_default = await client.post(
        "/api/admin/settings/kiosk",
        json={
            "label_default_format": "62x29mm",
            "kiosk_default_theme": "nord-workbench",
            "kiosk_default_locale": "en",
            "kiosk_auto_logout_seconds": 90,
            "kiosk_force_touch_mode": False,
        },
    )
    assert set_default.status_code == 200
    assert set_default.json()["runtime"]["kiosk.default_theme"] == "nord-workbench"

    home = await client.get("/")
    assert home.status_code == 200
    home_html = home.text
    assert 'data-theme="dark"' in home_html
    assert 'data-theme-mode="nord-workbench"' in home_html
    assert 'data-custom-theme="nord-workbench"' in home_html
    assert "/custom-themes/nord-workbench.css" in home_html
    assert "/custom-themes/assets/nord-logo.svg" in home_html
    assert "/custom-themes/assets/nord-fav.svg" in home_html
    assert "/custom-themes/assets/nord-180.png" in home_html
    assert 'id="topbar-custom-theme-select"' in home_html

    # Unknown custom theme ID is rejected cleanly by API with HTTP 400
    bad_theme = await client.post(
        "/api/admin/settings/kiosk",
        json={
            "label_default_format": "62x29mm",
            "kiosk_default_theme": "nonexistent-theme",
            "kiosk_default_locale": "en",
            "kiosk_auto_logout_seconds": 60,
            "kiosk_force_touch_mode": False,
        },
    )
    assert bad_theme.status_code == 400

    # Reset singleton cache for subsequent tests
    get_theme_loader_service().reload_themes()


async def test_admin_form_theme_modes_and_german_locale_switcher(client: AsyncClient) -> None:
    # Standard POST /admin/themes/reload redirects cleanly to /admin?tab=themes&saved=themes_reloaded
    redir = await client.post("/admin/themes/reload", follow_redirects=False)
    assert redir.status_code == 303
    assert "/admin?tab=themes&saved=themes_reloaded" in redir.headers["location"]

    # Form POST /admin/settings/kiosk supports system, light, and dark modes + DE locale
    save_de = await client.post(
        "/admin/settings/kiosk",
        data={
            "label_default_format": "62x29mm",
            "kiosk_default_theme": "light",
            "kiosk_default_locale": "de",
            "kiosk_auto_logout_seconds": "60",
        },
        follow_redirects=False,
    )
    assert save_de.status_code == 303

    dash_de = await client.get("/")
    assert dash_de.status_code == 200
    assert 'lang="de"' in dash_de.text
    assert 'data-theme="light"' in dash_de.text
    assert 'data-theme-mode="light"' in dash_de.text
    assert "Hell" in dash_de.text
    assert "Dunkel" in dash_de.text
    assert 'title="Bauteil erfassen"' in dash_de.text
    assert 'title="QR-Code scannen"' in dash_de.text
    assert 'title="Werkbank-Tools"' in dash_de.text
    assert "Sidebar einklappen" in dash_de.text
    assert "Sidebar ausklappen" in dash_de.text
    stripped_de = dash_de.text.replace("⌘K", "")
    assert not EMOJI_RE.findall(stripped_de)


async def test_fixed_sidebar_viewport_scroll_bottom_dock_and_panel_left_toggle(
    client: AsyncClient,
) -> None:
    dash = await client.get("/")
    assert dash.status_code == 200
    html = dash.text

    header_start = html.index('<header class="app-topbar')
    header_end = html.index("</header>", header_start) + len("</header>")
    header_html = html[header_start:header_end]

    # 1. BEAKER brand box sits to the LEFT of #sidebar-collapse-btn, synced with sidebarCollapsed
    assert "sidebarCollapsed ? 'is-collapsed' : ''" in header_html
    brand_pos = header_html.index('class="topbar-brand-box"')
    toggle_pos = header_html.index('id="sidebar-collapse-btn"')
    assert brand_pos < toggle_pos
    toggle_end = header_html.index("</button>", toggle_pos)
    toggle_snippet = header_html[toggle_pos:toggle_end]
    assert 'data-icon="panel-left"' in toggle_snippet
    assert 'data-icon="panel-right"' in toggle_snippet
    assert 'data-icon="menu"' not in toggle_snippet
    assert 'title="Collapse sidebar"' in toggle_snippet
    assert "Expand sidebar" in toggle_snippet

    # 2. Sidebar separates scrollable nav (.sidebar-nav-scroll) from pinned bottom dock (.sidebar-bottom-dock)
    sidebar_start = html.index('id="app-left-sidebar"')
    sidebar_end = html.index("</aside>", sidebar_start)
    sidebar_html = html[sidebar_start:sidebar_end]
    nav_scroll_pos = sidebar_html.index('class="sidebar-nav-scroll"')
    bottom_dock_pos = sidebar_html.index('class="sidebar-bottom-dock"')
    assert nav_scroll_pos < bottom_dock_pos
    bottom_dock_html = sidebar_html[bottom_dock_pos:]
    assert 'href="/admin"' in bottom_dock_html
    assert 'id="sidebar-status-footer"' not in bottom_dock_html

    # 3. CSS enforces synced 240px / 56px sidebar & header widths, fixed 100dvh shell, and pinned bottom dock
    css = (get_settings().repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert "height: 100dvh;" in css
    assert "inline-size: 240px;" in css
    assert "inline-size: 56px;" in css
    assert "width: 240px;" in css
    assert "width: 56px;" in css
    assert ".sidebar-nav-scroll" in css
    assert ".sidebar-bottom-dock" in css


async def test_decluttered_four_zone_header_account_dropdown_and_icon_only_actions(
    client: AsyncClient,
) -> None:
    dash = await client.get("/")
    assert dash.status_code == 200
    html = dash.text

    # Extract <header class="app-topbar ...">...</header> and <aside id="app-left-sidebar"...>...</aside>
    header_start = html.index('<header class="app-topbar')
    header_end = html.index("</header>", header_start) + len("</header>")
    header_html = html[header_start:header_end]

    sidebar_start = html.index('id="app-left-sidebar"')
    sidebar_end = html.index("</aside>", sidebar_start) + len("</aside>")
    sidebar_html = html[sidebar_start:sidebar_end]

    # 1. Redundant /admin gear link removed from header (kept in left sidebar); sidebar status card removed
    assert 'href="/admin"' not in header_html
    assert 'href="/admin"' in sidebar_html
    assert 'id="sidebar-status-footer"' not in sidebar_html
    assert "Home-Lab Mode" not in sidebar_html
    assert "Offline-Ready · SQLite WAL" not in sidebar_html
    assert "Disabled (Zero-Dep)" not in sidebar_html
    # Header left zone does not show Home-Lab Mode badge (it appears inside #topbar-user-dropdown & /admin)
    topbar_left_end = header_html.index('<div\n      class="omni-search-region"')
    assert "Home-Lab Mode" not in header_html[:topbar_left_end]

    # 2. Right header actions are icon-only with title + aria-label tooltips (capture viewfinder-plus-sparkle, qr-scan, calculator, user)
    assert "topbar-btn-label" not in header_html
    assert 'id="topbar-capture-btn"' in header_html
    assert 'data-icon="camera"' not in header_html
    assert 'M3 8V6a3 3 0 0 1 3-3h2' in header_html
    assert 'M3 8V6a3 3 0 0 1 3-3h2' in sidebar_html
    assert 'id="topbar-scan-qr-btn"' in header_html
    assert 'data-icon="qr-scan"' in header_html
    assert 'id="topbar-tools-btn"' in header_html
    assert 'data-icon="calculator"' in header_html
    assert 'id="topbar-user-menu-btn"' in header_html
    assert 'data-icon="user"' in header_html

    # 3. Account quick-dropdown bundles 3-way theme switcher and EN/DE language switcher
    assert 'id="topbar-user-dropdown"' in header_html
    assert 'id="beaker-theme-switcher"' in header_html
    assert "/lang/en?" in header_html
    assert "/lang/de?" in header_html

    # 4. Icon-only Capture Mode tabs & Dashboard/Inventory card actions (no prose spans in <main>)
    main_html = html[html.index('<main id="main-content"') :]
    assert 'id="dashboard-all-inventory-btn"' in main_html
    assert 'data-icon="arrow-up-right"' in main_html
    assert "All Inventory →" not in main_html
    assert 'id="dashboard-quick-search-q"' not in main_html
    assert 'id="dashboard-filter-q"' not in main_html
    assert ">Search</button>" not in main_html

    inv_html = (await client.get("/inventory")).text
    assert 'id="inventory-search-submit-btn"' not in inv_html
    assert ">Search</button>" not in inv_html

    # 5. Minimum 44x44 px touch target CSS rule on < 1024px
    css = (get_settings().repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert "min-inline-size: 44px;" in css
    assert "min-block-size: 44px;" in css


async def test_omlx_light_dark_token_calibration_and_footprint_tokens(client: AsyncClient) -> None:
    css = (get_settings().repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")

    # 1. Deep Charcoal Dark (:root) stepped anthracite (#1D1D20 / #141416 / #27272A) & primary button tokens
    root_block = css[css.index(":root {") : css.index('[data-theme="light"]')]
    assert "--bg-dark: #141416;" in root_block
    assert "--surface-dark: #1d1d20;" in root_block
    assert "--surface-elevated-dark: #27272a;" in root_block
    assert "--border-dark: #2e2e34;" in root_block
    assert "--btn-primary-bg: #e5e5e5;" in root_block
    assert "--btn-primary-fg: #141416;" in root_block
    assert "--footprint-bg: #f4f4f5;" in root_block
    assert "--footprint-fg: #18181b;" in root_block

    # 2. Clean Studio Light (:root palette constants + [data-theme="light"] mappings)
    assert "--bg-light: #fafafa;" in root_block
    assert "--surface-light: #ffffff;" in root_block
    assert "--border-light: #e2e8f0;" in root_block
    light_start = css.index('[data-theme="light"]')
    light_block = css[light_start : css.index("}", light_start) + 1]
    assert "--bg-canvas: var(--bg-light);" in light_block
    assert "--bg-surface: var(--surface-light);" in light_block
    assert "--border-subtle: var(--border-light);" in light_block
    assert "--btn-primary-bg: #171717;" in light_block
    assert "--btn-primary-fg: #ffffff;" in light_block
    assert "--footprint-bg: #f8fafc;" in light_block
    assert "--footprint-fg: #0f172a;" in light_block

    # 3. Built-in dark theme uses calibrated Deep Charcoal Dark name
    themes_resp = await client.get("/api/admin/themes")
    assert themes_resp.status_code == 200
    builtins = {t["id"]: t for t in themes_resp.json()["builtin"]}
    assert builtins["light"]["name"] == "Clean Studio Light"
    assert builtins["dark"]["name"] == "Deep Charcoal Dark"

    # 4. Package specs (TO-92, DIP-14, DIP-8) render with calm inv-spec-footprint inline text
    loc_resp = await client.post("/api/locations", json={"name": "Drawer IC-1"})
    loc_id = loc_resp.json()["id"]
    for name, pkg in (("2N2222 Transistor", "TO-92"), ("CD4011BE Gate", "DIP-14"), ("TL072CP OpAmp", "DIP-8")):
        create_resp = await client.post(
            "/api/items",
            json={
                "name": name,
                "plugin_type": "electronics",
                "category_path": ["Electronics", "ICs"],
                "storage_location_id": loc_id,
                "initial_quantity": 4,
                "min_quantity": 2,
                "attributes": {"package": pkg},
            },
        )
        assert create_resp.status_code == 201

    inv_html = (await client.get("/inventory?domain=electronics")).text
    assert 'class="inv-spec-item inv-spec-footprint" data-attr-key="package">TO-92</span>' in inv_html
    assert 'class="inv-spec-item inv-spec-footprint" data-attr-key="package">DIP-14</span>' in inv_html
    assert 'class="inv-spec-item inv-spec-footprint" data-attr-key="package">DIP-8</span>' in inv_html

    dash_html = (await client.get("/")).text

    # 5. Header user-dropdown contains ONLY quick theme/custom-theme/language switchers (no token editor)
    header_html = dash_html[dash_html.index("<header") : dash_html.index("</header>") + len("</header>")]
    assert 'id="topbar-user-dropdown"' in header_html
    assert 'id="beaker-theme-switcher"' in header_html
    assert 'type="color"' not in header_html
    assert "customThemeBuilder" not in header_html


async def test_admin_two_column_settings_and_theme_studio_drawer_save(client: AsyncClient) -> None:
    admin_resp = await client.get("/admin?tab=themes")
    assert admin_resp.status_code == 200
    admin_html = admin_resp.text
    assert 'class="admin-settings-shell"' in admin_html
    assert 'id="admin-tab-kiosk"' in admin_html
    assert 'id="admin-tab-themes"' in admin_html
    assert 'id="admin-tab-llm"' in admin_html
    assert 'id="admin-tab-categories"' in admin_html
    assert 'id="admin-tab-backup"' in admin_html

    # Compact 4-row Appearance & Themes pane + Option 1 Split-View Theme Studio Drawer
    assert 'id="open-theme-studio-btn"' in admin_html
    assert 'id="reload-custom-themes-btn"' in admin_html
    assert 'id="admin-active-branding-status"' in admin_html
    assert 'id="admin-theme-studio-drawer"' in admin_html
    assert 'id="studio-slug-preview"' in admin_html
    assert 'id="preset-clean-light"' in admin_html
    assert 'id="preset-deep-charcoal"' in admin_html
    assert 'id="preset-solarized-lab"' in admin_html
    assert 'id="preset-phosphor-crt"' in admin_html
    assert "DIP-14" in admin_html
    assert "TO-92" in admin_html
    assert 'id="builder-download-css-btn"' in admin_html
    assert 'id="builder-save-theme-btn"' in admin_html

    # Alias ?tab=appearance also resolves to themes tab cleanly
    alias_resp = await client.get("/admin?tab=appearance")
    assert alias_resp.status_code == 200
    assert 'id="admin-tab-themes"' in alias_resp.text

    # 1. Save custom theme via HTMX Theme Studio form (POST /admin/themes/save)
    save_htmx = await client.post(
        "/admin/themes/save",
        data={
            "theme_name": "Studio Anthracite Gold",
            "theme_base": "dark",
            "bg_canvas": "#141416",
            "bg_surface": "#1d1d20",
            "bg_surface_elevated": "#27272a",
            "text_heading": "#fafafa",
            "text_primary": "#e4e4e7",
            "text_muted": "#a1a1aa",
            "border_subtle": "#2e2e34",
            "border_strong": "#454552",
            "btn_primary_bg": "#f59e0b",
            "btn_primary_fg": "#141416",
            "accent_primary": "#f59e0b",
            "status_warn": "#f59e0b",
            "status_ok": "#34d399",
            "footprint_bg": "#fef3c7",
            "footprint_fg": "#18181b",
        },
        headers={"HX-Request": "true"},
    )
    assert save_htmx.status_code == 200
    assert "Studio Anthracite Gold" in save_htmx.text
    assert "studio-anthracite-gold.css" in save_htmx.text
    assert "@app-logo" in save_htmx.text
    assert "@favicon" in save_htmx.text
    assert "@apple-touch-icon" in save_htmx.text

    css_file = get_settings().custom_themes_dir / "studio-anthracite-gold.css"
    assert css_file.is_file()
    saved_css = css_file.read_text(encoding="utf-8")
    assert "@theme-name: Studio Anthracite Gold" in saved_css
    assert "--btn-primary-bg: #f59e0b;" in saved_css
    assert "--footprint-bg: #fef3c7;" in saved_css
    assert "--footprint-fg: #18181b;" in saved_css

    # 2. Save global default theme via Appearance tab & ensure Kiosk form does not overwrite it when omitted
    set_app = await client.post(
        "/admin/settings/appearance",
        data={"kiosk_default_theme": "studio-anthracite-gold"},
        headers={"HX-Request": "true"},
    )
    assert set_app.status_code == 200

    kiosk_save = await client.post(
        "/admin/settings/kiosk",
        data={
            "label_default_format": "62x29mm",
            "kiosk_default_locale": "en",
            "kiosk_auto_logout_seconds": "120",
        },
        headers={"HX-Request": "true"},
    )
    assert kiosk_save.status_code == 200

    home_after = await client.get("/")
    assert 'data-custom-theme="studio-anthracite-gold"' in home_after.text

    # 3. JSON API theme save validates color tokens strictly against CSS injection
    bad_api = await client.post(
        "/api/admin/themes/save",
        json={
            "name": "Injected Theme",
            "base": "dark",
            "tokens": {"--bg-canvas": "#141416; } body { display: none"},
        },
    )
    assert bad_api.status_code == 400

    good_api = await client.post(
        "/api/admin/themes/save",
        json={
            "name": "Clean Daylight Paper",
            "base": "light",
            "tokens": {
                "--bg-canvas": "#f9fafb",
                "--bg-surface": "#ffffff",
                "--border-subtle": "#e5e7eb",
                "--btn-primary-bg": "#111827",
                "--btn-primary-fg": "#ffffff",
                "--footprint-bg": "#f3f4f6",
                "--footprint-fg": "#111827",
            },
        },
    )
    assert good_api.status_code == 200
    assert good_api.json()["theme"]["id"] == "clean-daylight-paper"

    get_theme_loader_service().reload_themes()


async def test_theme_studio_swatch_picker_and_branding_asset_upload_api(client: AsyncClient) -> None:
    import io

    admin_html = (await client.get("/admin?tab=themes")).text

    # 1. Native <input type="color"> is completely replaced by BEAKER Swatch Popover + Upload Cards
    assert 'type="color"' not in admin_html
    assert 'id="beaker-swatch-popover"' in admin_html
    assert 'id="swatch-popover-hex-input"' in admin_html
    assert 'id="swatch-popover-custom-btn"' in admin_html
    assert 'class="beaker-swatch-trigger"' in admin_html
    assert 'id="branding-card-app-logo"' in admin_html
    assert 'id="branding-card-touch-icon"' in admin_html
    assert 'id="branding-card-favicon"' in admin_html
    assert 'id="upload-app-logo-btn"' in admin_html
    assert 'id="upload-touch-icon-btn"' in admin_html
    assert 'id="upload-favicon-btn"' in admin_html

    # 2. Upload valid SVG (@app-logo), 180x180 PNG (@apple-touch-icon), WebP, and ICO (@favicon)
    svg_bytes = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        b'<rect x="3" y="3" width="18" height="18" rx="4" stroke="#33ff66" fill="none"/></svg>'
    )
    logo_up = await client.post(
        "/api/admin/themes/assets",
        data={"slot": "app-logo"},
        files={"file": ("Studio Brand Logo!.svg", svg_bytes, "image/svg+xml")},
    )
    assert logo_up.status_code == 200
    logo_payload = logo_up.json()
    assert logo_payload["uploaded"] is True
    assert logo_payload["filename"] == "studio-brand-logo.svg"
    assert logo_payload["path"] == "/custom-themes/assets/studio-brand-logo.svg"

    png_buf = io.BytesIO()
    Image.new("RGB", (180, 180), (20, 20, 22)).save(png_buf, format="PNG")
    touch_up = await client.post(
        "/api/admin/themes/assets",
        data={"slot": "apple-touch-icon"},
        files={"file": ("touch_180.png", png_buf.getvalue(), "image/png")},
    )
    assert touch_up.status_code == 200
    touch_payload = touch_up.json()
    assert touch_payload["path"] == "/custom-themes/assets/touch_180.png"

    ico_buf = io.BytesIO()
    Image.new("RGBA", (32, 32), (59, 130, 246, 255)).save(ico_buf, format="ICO")
    fav_up = await client.post(
        "/api/admin/themes/assets",
        data={"slot": "favicon"},
        files={"file": ("bench.ico", ico_buf.getvalue(), "image/x-icon")},
    )
    assert fav_up.status_code == 200
    fav_payload = fav_up.json()
    assert fav_payload["path"] == "/custom-themes/assets/bench.ico"

    webp_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (16, 185, 129)).save(webp_buf, format="WEBP")
    webp_up = await client.post(
        "/api/admin/themes/assets",
        data={"slot": "app-logo"},
        files={"file": ("badge.webp", webp_buf.getvalue(), "image/webp")},
    )
    assert webp_up.status_code == 200
    assert webp_up.json()["path"] == "/custom-themes/assets/badge.webp"

    # Uploaded file is immediately served from /custom-themes/assets/
    served_logo = await client.get(logo_payload["path"])
    assert served_logo.status_code == 200
    assert "<svg" in served_logo.text

    # 3. Security validations: reject > 2 MB (413), unsupported ext (400), XSS SVG (400), and fake PNG (400)
    oversize = await client.post(
        "/api/admin/themes/assets",
        files={"file": ("huge.png", b"x" * (2 * 1024 * 1024 + 32), "image/png")},
    )
    assert oversize.status_code == 413

    bad_ext = await client.post(
        "/api/admin/themes/assets",
        files={"file": ("exploit.html", b"<html></html>", "text/html")},
    )
    assert bad_ext.status_code == 400

    xss_svg = await client.post(
        "/api/admin/themes/assets",
        files={"file": ("xss.svg", b'<svg onload="alert(1)"><script>alert(1)</script></svg>', "image/svg+xml")},
    )
    assert xss_svg.status_code == 400

    fake_png = await client.post(
        "/api/admin/themes/assets",
        files={"file": ("not_a_png.png", b"plain text pretending to be png", "image/png")},
    )
    assert fake_png.status_code == 400

    # 4. Saving theme binds uploaded /custom-themes/assets/<filename> paths into CSS header & active branding
    save_branded = await client.post(
        "/admin/themes/save",
        data={
            "theme_name": "Uploaded Branding Theme",
            "theme_base": "dark",
            "app_logo": logo_payload["path"],
            "apple_touch_icon": touch_payload["path"],
            "favicon": fav_payload["path"],
            "bg_canvas": "#141416",
            "bg_surface": "#1d1d20",
            "border_subtle": "#2e2e34",
            "btn_primary_bg": "#e5e5e5",
            "btn_primary_fg": "#141416",
            "footprint_bg": "#f4f4f5",
            "footprint_fg": "#18181b",
        },
        headers={"HX-Request": "true"},
    )
    assert save_branded.status_code == 200

    css_disk = get_settings().custom_themes_dir / "uploaded-branding-theme.css"
    assert css_disk.is_file()
    css_content = css_disk.read_text(encoding="utf-8")
    assert f"@app-logo: {logo_payload['path']}" in css_content
    assert f"@apple-touch-icon: {touch_payload['path']}" in css_content
    assert f"@favicon: {fav_payload['path']}" in css_content

    themes_json = (await client.get("/api/admin/themes")).json()
    saved_entry = next(t for t in themes_json["custom"] if t["id"] == "uploaded-branding-theme")
    assert saved_entry["branding"]["is_custom_logo"] is True
    assert saved_entry["branding"]["is_custom_apple_touch_icon"] is True
    assert saved_entry["branding"]["is_custom_favicon"] is True

    get_theme_loader_service().reload_themes()


async def test_offline_bundled_woff2_fonts_and_theme_studio_typography_tokens(client: AsyncClient) -> None:
    repo = get_settings().repo_root
    fonts_dir = repo / "app" / "static" / "fonts"
    expected_fonts = (
        "inter-latin.woff2",
        "geist-latin.woff2",
        "jetbrains-mono-latin.woff2",
        "ibm-plex-mono-400.woff2",
        "ibm-plex-mono-600.woff2",
    )

    # 1. Verify all 5 bundled .woff2 files exist locally with authentic wOF2 binary headers and HTTP 200 static serving
    for fname in expected_fonts:
        fpath = fonts_dir / fname
        assert fpath.is_file(), f"Missing bundled font {fname}"
        raw = fpath.read_bytes()
        assert raw[:4] == b"wOF2"
        assert len(raw) > 5000
        resp = await client.get(f"/static/fonts/{fname}")
        assert resp.status_code == 200

    # 2. Verify @font-face declarations and zero external font CDNs in beaker.css & base.html
    css = (repo / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert 'font-family: "Inter";' in css
    assert 'font-family: "Geist";' in css
    assert 'font-family: "JetBrains Mono";' in css
    assert 'font-family: "IBM Plex Mono";' in css
    assert "fonts.googleapis.com" not in css
    assert "fonts.gstatic.com" not in css
    assert "--font-sans:" in css
    assert "--font-mono:" in css

    # 3. Verify Typography & Fonts controls in Theme Studio (/admin?tab=themes)
    admin_html = (await client.get("/admin?tab=themes")).text
    assert "fonts.googleapis.com" not in admin_html
    assert 'id="studio-typography-accordion"' in admin_html
    assert 'id="studio-font-sans-select"' in admin_html
    assert 'id="studio-font-sans-custom"' in admin_html
    assert 'id="studio-font-mono-select"' in admin_html
    assert "System Native" in admin_html
    assert "Inter / Studio Sans" in admin_html
    assert "Geometric Sans" in admin_html
    assert "Humanist Sans" in admin_html
    assert "JetBrains Mono" in admin_html
    assert "IBM Plex Mono" in admin_html
    assert "--font-sans:${resolvedFontSans()}; --font-mono:${resolvedFontMono()};" in admin_html

    # 4. Saving theme via HTMX form writes --font-sans and --font-mono into generated :root CSS
    form_save = await client.post(
        "/admin/themes/save",
        data={
            "theme_name": "Geist Plex Bench",
            "theme_base": "dark",
            "bg_canvas": "#141416",
            "bg_surface": "#1d1d20",
            "border_subtle": "#2e2e34",
            "btn_primary_bg": "#e5e5e5",
            "btn_primary_fg": "#141416",
            "footprint_bg": "#f4f4f5",
            "footprint_fg": "#18181b",
            "font_sans": '"Geist", "Avenir Next", sans-serif',
            "font_mono": '"IBM Plex Mono", ui-monospace, monospace',
        },
        headers={"HX-Request": "true"},
    )
    assert form_save.status_code == 200
    css_file = get_settings().custom_themes_dir / "geist-plex-bench.css"
    assert css_file.is_file()
    saved_css = css_file.read_text(encoding="utf-8")
    assert '--font-sans: "Geist", "Avenir Next", sans-serif;' in saved_css
    assert '--font-mono: "IBM Plex Mono", ui-monospace, monospace;' in saved_css

    # 5. JSON API supports both preset keys and custom @font-face stacks, while blocking CSS injection
    api_custom_font = await client.post(
        "/api/admin/themes/save",
        json={
            "name": "Custom Font Stack Lab",
            "base": "light",
            "tokens": {
                "--font-sans": '"CustomLabDisplay", "Inter", sans-serif',
                "--font-mono": "ibm_plex_mono",
            },
        },
    )
    assert api_custom_font.status_code == 200
    custom_css = (get_settings().custom_themes_dir / "custom-font-stack-lab.css").read_text(encoding="utf-8")
    assert '--font-sans: "CustomLabDisplay", "Inter", sans-serif;' in custom_css
    assert '--font-mono: "IBM Plex Mono",' in custom_css

    bad_font = await client.post(
        "/api/admin/themes/save",
        json={
            "name": "Injected Font",
            "base": "dark",
            "tokens": {
                "--font-sans": '"Inter"; } body { background: url(https://evil.example)',
            },
        },
    )
    assert bad_font.status_code == 400

    get_theme_loader_service().reload_themes()


async def test_ai_progress_hud_and_canvas_overlays_use_semantic_theme_tokens(client: AsyncClient) -> None:
    import asyncio
    from unittest.mock import patch

    from app.services.ai_job_service import AiJobService

    repo = get_settings().repo_root
    css = (repo / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")

    # 1. Verify semantic tokens exist in both :root (Dark / Custom base) and [data-theme="light"]
    root_block = css[css.index(":root {") : css.index("\n}\n", css.index(":root {")) + 3]
    light_start = css.index('[data-theme="light"]')
    light_block = css[light_start : css.index("}", light_start) + 1]
    for block in (root_block, light_block):
        for token in (
            "--bg-primary:",
            "--bg-secondary:",
            "--border-faint:",
            "--accent-soft:",
            "--danger:",
            "--danger-soft:",
        ):
            assert token in block, f"Missing {token} in theme token block"

    # 2. Extract floating AI HUD and canvas overlay rules and ensure zero hardcoded dark colors remain
    def _rule_body(selector: str) -> str:
        idx = css.index(f"{selector} {{")
        return css[idx : css.index("}", idx) + 1]

    hud_pos_css = _rule_body(".inspector-ai-progress-hud")
    assert "inset-block-start: 132px" in hud_pos_css

    capsule_css = _rule_body(".inspector-ai-hud-capsule")
    assert "var(--bg-primary) 95%" in capsule_css
    assert "var(--border-faint)" in capsule_css
    assert "var(--radius-lg)" in capsule_css
    assert "var(--shadow-card)" in capsule_css
    assert "backdrop-filter: blur(" in capsule_css
    assert "rgba(15, 23, 42" not in capsule_css

    spinner_css = _rule_body(".inspector-ai-hud-spinner")
    assert "var(--accent)" in spinner_css

    title_css = _rule_body(".inspector-ai-hud-title")
    assert "var(--text-primary)" in title_css
    assert "#f8fafc" not in title_css

    timer_css = _rule_body(".inspector-ai-hud-timer")
    assert "var(--bg-secondary)" in timer_css
    assert "var(--border-faint)" in timer_css
    assert "var(--text-secondary)" in timer_css
    assert "var(--font-mono)" in timer_css
    assert "#38bdf8" not in timer_css

    divider_css = _rule_body(".inspector-ai-hud-divider")
    assert "var(--border-faint)" in divider_css

    cancel_css = _rule_body(".inspector-ai-hud-cancel-btn")
    assert "background: transparent" in cancel_css
    assert "var(--text-secondary)" in cancel_css
    assert "min-block-size: 36px" in cancel_css
    assert "min-inline-size: 36px" in cancel_css

    cancel_hover_idx = css.index(".inspector-ai-hud-cancel-btn:hover:not(:disabled)")
    cancel_hover_css = css[cancel_hover_idx : css.index("}", cancel_hover_idx) + 1]
    assert "var(--danger-soft)" in cancel_hover_css
    assert "var(--danger)" in cancel_hover_css

    danger_css = _rule_body(".btn-danger")
    assert "var(--danger-soft)" in danger_css
    assert "var(--danger)" in danger_css
    assert "#ff7b72" not in danger_css

    bar_css = _rule_body(".inspector-ai-hud-bar")
    assert "inset-inline: 0" in bar_css
    assert "inset-block-end: 0" in bar_css
    assert "block-size: 2px" in bar_css
    assert "background: transparent" in bar_css

    bar_fill_css = _rule_body(".inspector-ai-hud-bar::-webkit-progress-value")
    assert "var(--accent)" in bar_fill_css

    for overlay_sel in (
        ".bbox-html-tag",
        ".bbox-tag-bg",
        ".bbox-tag-text",
        ".bbox-delete-stage-btn",
        ".visual-ai-inline-note",
        ".review-sticky-bar",
    ):
        rule = _rule_body(overlay_sel)
        for forbidden in ("#0f172a", "#f8fafc", "#fca5a5", "rgba(15, 23, 42"):
            assert forbidden not in rule, f"Hardcoded dark color {forbidden} remained in {overlay_sel}"

    # 3. Step-1 upload dropzone shows "Loading image..." / "Bild wird geladen ..." with flat loader icon instead of "Analyzing component..."
    cap_en = (await client.get("/items/capture", headers={"Accept-Language": "en"})).text
    assert 'class="capture-dropzone-spinner"' in cap_en
    busy_en = cap_en[
        cap_en.index('class="capture-dropzone-busy"') : cap_en.index(
            "</div>", cap_en.index('class="capture-dropzone-busy"')
        )
    ]
    assert "Loading image..." in busy_en
    assert "Analyzing component..." not in busy_en

    cap_de = (await client.get("/items/capture", headers={"Cookie": "beaker_locale=de"})).text
    busy_de = cap_de[
        cap_de.index('class="capture-dropzone-busy"') : cap_de.index(
            "</div>", cap_de.index('class="capture-dropzone-busy"')
        )
    ]
    assert "Bild wird geladen ..." in busy_de
    assert "Analysiere Bauteil ..." not in busy_de

    # 4. Verify live rendered active AI progress overlay markup on /items/capture matches flat 1px hairline HUD design
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_llm(self, *args, **kwargs):
        started.set()
        await release.wait()
        return {"detected_items": []}

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_slow_llm):
        start_post = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "10x BC547B TO-92"},
            follow_redirects=False,
        )
        assert start_post.status_code == 303
        target_url = start_post.headers["location"]
        await asyncio.wait_for(started.wait(), timeout=2.0)

        active_resp = await client.get(target_url, headers={"Accept-Language": "en"})
        assert active_resp.status_code == 200
        html = active_resp.text
        assert 'id="inspector-ai-progress-hud"' in html
        assert 'class="inspector-ai-hud-capsule"' in html
        assert 'class="inspector-ai-hud-timer mono"' in html
        assert 'class="inspector-ai-hud-divider"' in html
        assert 'id="ai-job-cancel-btn"' in html
        assert 'title="Cancel AI Analysis"' in html
        assert '<span class="inspector-ai-hud-cancel-label">Cancel</span>' in html
        assert 'class="btn btn-danger inspector-ai-hud-cancel-btn"' not in html
        assert "inspector-ai-hud-model" not in html
        assert html.count('id="ai-job-progress-bar"') == 1
        assert html.count("<progress") == 1
        for forbidden_cls in ("bg-slate-900", "text-white", "border-slate-700"):
            assert forbidden_cls not in html

        release.set()
        job_id = target_url.split("job_id=", 1)[1]
        job = AiJobService.get_job(job_id)
        if job and job.task:
            await job.task


async def test_custom_theme_chip_preview_and_admin_deletion(client: AsyncClient) -> None:
    # 1. Create two custom themes via JSON API
    for name, base, accent in (("Retro Amiga", "light", "#0055aa"), ("CRT Green", "dark", "#33e050")):
        resp = await client.post(
            "/api/admin/themes/save",
            json={"name": name, "base": base, "tokens": {"--accent-primary": accent}},
        )
        assert resp.status_code == 200

    # 2. Verify /admin?tab=themes renders valid non-broken onclick + delete form with hx-confirm
    admin_html = (await client.get("/admin?tab=themes")).text
    assert 'data-custom-theme-id="retro-amiga"' in admin_html
    assert 'onclick="window.previewBeakerCustomTheme(this.dataset.customThemeId)"' in admin_html
    assert 'onclick="window.setBeakerTheme("' not in admin_html
    assert 'data-delete-theme-id="retro-amiga"' in admin_html
    assert 'hx-post="/admin/themes/delete"' in admin_html
    assert "hx-confirm=" in admin_html

    # 3. Set retro-amiga as global default theme, then delete it via HTMX -> resets default to 'system'
    set_def = await client.post(
        "/admin/settings/appearance",
        data={"kiosk_default_theme": "retro-amiga"},
        headers={"HX-Request": "true"},
    )
    assert set_def.status_code == 200

    del_htmx = await client.post(
        "/admin/themes/delete",
        data={"theme_id": "retro-amiga"},
        headers={"HX-Request": "true"},
    )
    assert del_htmx.status_code == 200
    assert "retro-amiga.css" in del_htmx.text
    assert "deleted." in del_htmx.text
    assert 'data-custom-theme-id="retro-amiga"' not in del_htmx.text
    assert 'data-custom-theme-id="crt-green"' in del_htmx.text
    assert not (get_settings().custom_themes_dir / "retro-amiga.css").exists()

    snap = (await client.get("/api/admin/settings")).json()
    assert snap["runtime"]["kiosk.default_theme"] == "system"

    # 4. Built-in themes cannot be deleted; missing themes return 404 on JSON API; valid delete removes file
    for builtin_id in ("system", "light", "dark"):
        bad_del = await client.delete(f"/api/admin/themes/{builtin_id}")
        assert bad_del.status_code == 400

    missing_del = await client.delete("/api/admin/themes/does-not-exist")
    assert missing_del.status_code == 404

    api_del = await client.delete("/api/admin/themes/crt-green")
    assert api_del.status_code == 200
    assert api_del.json()["deleted"] is True
    assert api_del.json()["custom"] == []
    assert not (get_settings().custom_themes_dir / "crt-green.css").exists()


async def test_custom_theme_error_style_guru_header_and_global_override_switch(
    client: AsyncClient,
) -> None:
    amiga_css = (
        "/*\n"
        " * @theme-name: Amiga Workbench 1.3\n"
        " * @base: dark\n"
        " * @error-style: guru\n"
        " */\n"
        ":root {\n"
        "  --bg-canvas: #0055aa;\n"
        "  --accent-primary: #ff8800;\n"
        "}\n"
    )
    css_path = get_settings().custom_themes_dir / "amiga-wb.css"
    css_path.parent.mkdir(parents=True, exist_ok=True)
    css_path.write_text(amiga_css, encoding="utf-8")

    reload_resp = await client.post("/api/admin/themes/reload")
    assert reload_resp.status_code == 200
    custom_list = reload_resp.json()["custom"]
    amiga_entry = next(item for item in custom_list if item["id"] == "amiga-wb")
    assert amiga_entry["error_style"] == "guru"

    # 1. Default = On! Out of the box, Guru Meditation is enabled (checked) on /admin?tab=themes and active on /
    home_default = await client.get("/")
    assert home_default.status_code == 200
    assert 'data-error-style="guru"' in home_default.text

    snap_default = (await client.get("/api/admin/settings")).json()
    assert snap_default["runtime"]["appearance.error_banner_style"] == "guru"
    assert snap_default["runtime"]["appearance.guru_meditation_enabled"] is True

    themes_page = await client.get("/admin?tab=themes")
    assert themes_page.status_code == 200
    assert ">Guru Meditation<" in themes_page.text
    assert "Guru Meditation (Amiga)" not in themes_page.text
    assert 'id="guru-meditation-enabled-toggle"' in themes_page.text
    assert 'id="error-banner-style-standard"' not in themes_page.text
    assert 'id="error-banner-style-guru"' not in themes_page.text
    toggle_pos = themes_page.text.index('id="guru-meditation-enabled-toggle"')
    toggle_tag = themes_page.text[toggle_pos : themes_page.text.index(">", toggle_pos) + 1]
    assert "checked" in toggle_tag

    # 2. Turning the toggle OFF via Appearance form (unchecked checkbox submits guru_meditation_present=1 only)
    off_resp = await client.post(
        "/admin/settings/appearance",
        data={"guru_meditation_present": "1"},
        headers={"HX-Request": "true"},
    )
    assert off_resp.status_code == 200
    off_toggle_pos = off_resp.text.index('id="guru-meditation-enabled-toggle"')
    off_toggle_tag = off_resp.text[off_toggle_pos : off_resp.text.index(">", off_toggle_pos) + 1]
    assert "checked" not in off_toggle_tag

    home_off = await client.get("/")
    assert 'data-error-style="standard"' in home_off.text
    snap_off = (await client.get("/api/admin/settings")).json()
    assert snap_off["runtime"]["appearance.error_banner_style"] == "standard"
    assert snap_off["runtime"]["appearance.guru_meditation_enabled"] is False

    # 3. Saving default theme (Row 1a) does NOT overwrite the Guru Meditation toggle state
    await client.post(
        "/admin/settings/appearance",
        data={"kiosk_default_theme": "light"},
        headers={"HX-Request": "true"},
    )
    snap_after_theme = (await client.get("/api/admin/settings")).json()
    assert snap_after_theme["runtime"]["kiosk.default_theme"] == "light"
    assert snap_after_theme["runtime"]["appearance.guru_meditation_enabled"] is False

    # 4. Turning the toggle back ON via Appearance form restores data-error-style="guru"
    on_resp = await client.post(
        "/admin/settings/appearance",
        data={"guru_meditation_present": "1", "guru_meditation_enabled": "true"},
        headers={"HX-Request": "true"},
    )
    assert on_resp.status_code == 200
    on_toggle_pos = on_resp.text.index('id="guru-meditation-enabled-toggle"')
    on_toggle_tag = on_resp.text[on_toggle_pos : on_resp.text.index(">", on_toggle_pos) + 1]
    assert "checked" in on_toggle_tag

    home_on = await client.get("/")
    assert 'data-theme="light"' in home_on.text
    assert 'data-error-style="guru"' in home_on.text

    # 5. JSON API /api/admin/settings/appearance also supports guru_meditation_enabled boolean toggle
    api_off = await client.post(
        "/api/admin/settings/appearance",
        json={"guru_meditation_enabled": False},
    )
    assert api_off.status_code == 200
    assert api_off.json()["runtime"]["appearance.guru_meditation_enabled"] is False
    assert 'data-error-style="standard"' in (await client.get("/")).text

    api_on = await client.post(
        "/api/admin/settings/appearance",
        json={"guru_meditation_enabled": True},
    )
    assert api_on.status_code == 200
    assert api_on.json()["runtime"]["appearance.guru_meditation_enabled"] is True
    assert 'data-error-style="guru"' in (await client.get("/")).text




