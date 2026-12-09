# BEAKER Custom User Themes & Configurable Branding (`Phase 1.5`)

BEAKER ships with an offline-first, flicker-free theming and branding architecture built on standard CSS Custom Properties. No frontend build pipeline (Node.js, npm, Sass, or Tailwind rebuild) is required to customize colors or workshop branding.

---

## 1. Built-In Studio Palettes & 3-Way Switcher

BEAKER provides two monochrome-first studio palettes calibrated for clear surface hierarchy alongside automatic OS synchronization:

1. **`System` (Default):** Follows the client device's `prefers-color-scheme` (`light` or `dark`) via a synchronous `<head>` bootstrap script before first paint, updating live whenever the OS color scheme changes.
2. **`Clean Studio Light` (`light`):** High-legibility daylight theme with a `#FAFAFA` canvas, `#FFFFFF` cards, crisp `1px` `#E2E8F0` hairline borders, monochrome `#171717` primary CTA buttons, and calm zinc typography.
3. **`Deep Charcoal Dark` (`dark`):** Stepped anthracite workbench palette (`#141416` canvas, `#1D1D20` cards, `#27272A` elevated controls, `#2E2E34` hairline borders, `#E5E5E5` primary CTA buttons) engineered without harsh pure-black glare.

### Everyday Dropdown vs. System Settings (`/admin?tab=themes`)
1. **Top-Bar Account Dropdown (Everyday Quick Switch):** Dedicated strictly to quick switching between `System | Light | Dark`, installed Custom Themes, and `EN / DE` language — persisted locally in `localStorage` (`beaker_theme`).
2. **`/admin?tab=themes` → `Appearance & Themes` (`system:admin`):** Calm 4-row settings section for configuring the **Global Default Theme** (`SystemSetting` `kiosk.default_theme`), viewing/reloading discovered `/data/custom_themes/*.css` chips, inspecting active `@app-logo`, `@favicon`, and `@apple-touch-icon` paths, and launching the split-view **`Theme Studio`** slide-over drawer (**`Open Theme Studio ↗`**).

---

## 2. Custom User CSS Themes Directory Layout

Drop `.css` token override files into `custom_themes/` inside BEAKER's `DATA_DIR` (preserved across container upgrades):

```text
data/                             # ./data locally, /data inside Docker container
└── custom_themes/
    ├── nord-workbench.css        # Served at /custom-themes/nord-workbench.css
    ├── solarized-studio.css      # Served at /custom-themes/solarized-studio.css
    └── assets/                   # Served at /custom-themes/assets/...
        ├── lab-logo.svg
        ├── lab-favicon.svg
        └── lab-touch-180.png     # 180x180 px opaque PNG for iOS Home-Screen WebApp
```

---

## 3. Metadata & Branding Header Specification

Each `.css` file in `custom_themes/` declares a CSS comment block at the top of the file with `@key: value` directives:

| Header Tag | Required | Values / Format | Fallback Behavior |
| :--- | :--- | :--- | :--- |
| `@theme-name` | Recommended | Human-readable display name (e.g. `Nord Workbench`) | Humanized filename stem (`nord-workbench.css` → `Nord Workbench`) |
| `@base` | Recommended | `light` or `dark` | `light` (`Clean Studio Light` base tokens & contrast rules) |
| `@app-logo` | Optional | Local path under `/custom-themes/assets/...`, `assets/...`, or `/static/branding/...` | `/static/branding/beaker-logo-{light,dark}.svg` |
| `@favicon` | Optional | Local SVG/PNG/ICO path under `/custom-themes/assets/...` or `/static/branding/...` | `/static/branding/favicon-{light,dark}.svg` |
| `@apple-touch-icon` | Optional | Local `180×180 px` opaque PNG under `/custom-themes/assets/...` | `/static/branding/apple-touch-icon-{light,dark}.png` (`180×180` opaque RGB PNG) |

### Security & Offline Fallback Rules
* External URLs (`https://...`, `//...`), `data:` / `javascript:` URIs, path traversal (`..`), unsupported extensions, or missing files on disk are automatically rejected and fall back cleanly to BEAKER's built-in flat SVG logos/favicons and `180×180 px` opaque PNG Apple Touch Icons.
* Both relative asset paths (`assets/lab-logo.svg` or `lab-logo.svg`) and explicit container/mount paths (`/data/custom_themes/assets/lab-logo.svg` or `/custom-themes/assets/lab-logo.svg`) normalize automatically to `/custom-themes/assets/lab-logo.svg`.
* `base.html` binds these assets dynamically into `<link rel="icon">`, `<link rel="apple-touch-icon" sizes="180x180">`, `<meta name="apple-mobile-web-app-capable" content="yes">`, and the top-bar brand mark, updating live when switching themes.

---

## 4. Design Tokens Reference (CSS Custom Properties)

Override `:root` variables in your custom `.css` file (loaded immediately after `beaker.css` with equal specificity so `:root` overrides apply cleanly without `!important`):

| CSS Custom Property | Purpose | Clean Studio Light | Deep Charcoal Dark |
| :--- | :--- | :--- | :--- |
| `--bg-canvas` | Page background canvas | `#fafafa` | `#141416` |
| `--bg-surface` | Cards, topbar, sidebar, panels | `#ffffff` | `#1d1d20` |
| `--bg-surface-elevated` | Elevated controls, active nav pills, table headers | `#f4f4f5` | `#27272a` |
| `--bg-surface-hover` | Interactive hover states | `#eaecef` | `#303036` |
| `--bg-input` | Form inputs, selects, code wells | `#ffffff` | `#141416` |
| `--border-subtle` | `1px` hairline card & divider borders | `#e2e8f0` | `#2e2e34` |
| `--border-strong` | Hover & focus border emphasis | `#cbd5e1` | `#45454f` |
| `--text-heading` | Primary headings, active labels, KPI values | `#0f172a` | `#fafafa` |
| `--text-primary` | Body copy & control labels | `#27272a` | `#e4e4e7` |
| `--text-muted` | Secondary metadata & hints | `#64748b` | `#a1a1aa` |
| `--btn-primary-bg` | High-contrast primary button background | `#171717` | `#e5e5e5` |
| `--btn-primary-fg` | High-contrast primary button label/icon color | `#ffffff` | `#141416` |
| `--accent-primary` | Focus rings, accent links, and status highlights | `#2563eb` | `#3b82f6` |
| `--footprint-bg` | Surface for package chips (`TO-92`, `DIP-14`, `DIP-8`, SMD) & KiCad footprints | `#f8fafc` | `#f4f4f5` |
| `--footprint-fg` | Foreground stroke/text for package chips & vector footprint symbols | `#0f172a` | `#18181b` |
| `--font-sans` | UI typography stack (bundled `Inter`, `Geist`, or custom `@font-face` stack) | `"Inter", -apple-system, ...` | `"Inter", -apple-system, ...` |
| `--font-mono` | Technical values (MPNs, stock, `BKR:LOC:*` QR codes, footprints: bundled `JetBrains Mono`, `IBM Plex Mono`) | `"JetBrains Mono", ui-monospace, ...` | `"JetBrains Mono", ui-monospace, ...` |

---

## 5. Complete Example Theme

Save the following file as `./data/custom_themes/nord-workbench.css` (or generate and save it directly via **`/admin` → `Appearance & Themes` → Custom Theme Builder**):

```css
/*
 * @theme-name: Nord Workbench
 * @base: dark
 * @app-logo: /custom-themes/assets/lab-logo.svg
 * @favicon: /custom-themes/assets/lab-favicon.svg
 * @apple-touch-icon: /custom-themes/assets/lab-touch-180.png
 */

:root {
  --bg-canvas: #242933;
  --bg-surface: #2e3440;
  --bg-surface-elevated: #3b4252;
  --bg-surface-hover: #434c5e;
  --bg-input: #1f242d;

  --border-subtle: #434c5e;
  --border-strong: #616e88;

  --text-heading: #eceff4;
  --text-primary: #e5e9f0;
  --text-muted: #9aa5b8;

  --btn-primary-bg: #eceff4;
  --btn-primary-fg: #242933;
  --accent-primary: #88c0d0;

  /* High-contrast package & footprint symbols (TO-92, DIP-14, DIP-8, SMD) */
  --footprint-bg: #f8fafc;
  --footprint-fg: #1e293b;
}
```

---

## 6. Managing Themes & Using Theme Studio (`/admin?tab=themes`)

1. Open **`/admin?tab=themes`** (`system:admin` role) in the left Settings Sidebar (**`Appearance & Themes`**).
2. **Global Default Theme:** Select `System`, `Clean Studio Light`, `Deep Charcoal Dark`, or any installed Custom Theme and save to `SystemSetting`.
3. **Reload Custom Themes:** Click **Reload Custom Themes** (or `POST /api/admin/themes/reload`) after dropping `.css` files into `./data/custom_themes/`.
4. **Open Theme Studio (`Open Theme Studio ↗`):** Launches the split-view **Theme Studio** slide-over drawer featuring 4 starter presets (*Clean Light*, *Deep Charcoal*, *Solarized Lab*, *Phosphor CRT*), a custom `260px` BEAKER Swatch Color Picker popover, direct file upload cards (`POST /api/admin/themes/assets`, `.svg`/`.png`/`.ico`/`.webp`, max 2 MB) for `@app-logo`, `@apple-touch-icon`, and `@favicon`, interactive real-time preview of KPI cards, low-stock badges, and `DIP-14` / `TO-92` footprint chips, plus **Download `.css`** and **Save to `/data/custom_themes/`**.
