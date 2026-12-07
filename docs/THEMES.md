# BEAKER Custom User Themes & Configurable Branding (`Phase 1.5`)

BEAKER ships with an offline-first, flicker-free theming and branding architecture built on standard CSS Custom Properties. No frontend build pipeline (Node.js, npm, Sass, or Tailwind rebuild) is required to customize colors or workshop branding.

---

## 1. Built-In Themes & 3-Way Switcher

BEAKER provides two built-in studio palettes alongside automatic OS synchronization:

1. **`System` (Default):** Follows the client device's `prefers-color-scheme` (`light` or `dark`) via a synchronous `<head>` bootstrap script before first paint, updating live whenever the OS color scheme changes.
2. **`Clean Studio Light` (`light`):** High-legibility daylight theme with a `#FAFAFA` canvas, `#FFFFFF` cards, crisp `1px` `#E2E8F0` hairline borders, calm Slate typography, subtle ghost/outline header controls, and disciplined single-accent highlights.
3. **`Deep Slate Dark` (`dark`):** Low-glare `#0F172A` / `#1E293B` workbench palette engineered for dim electronics labs and touch-kiosk terminals.

### Precedence Order
1. **Browser / Terminal Preference:** Persisted locally in `localStorage` (`beaker_theme`) via the 3-way header switcher (`System` / `Light` / `Dark`) or the custom theme selector.
2. **Global Terminal Default (`/admin`):** Configured under **Admin → Kiosk & Labels → Default Terminal Theme** (`System`, `Clean Studio Light`, `Deep Slate Dark`, or any discovered Custom User Theme).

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

| CSS Custom Property | Purpose | Clean Studio Light | Deep Slate Dark |
| :--- | :--- | :--- | :--- |
| `--bg-canvas` | Page background canvas | `#fafafa` | `#0f172a` |
| `--bg-surface` | Cards, topbar, sidebar, panels | `#ffffff` | `#1e293b` |
| `--bg-surface-elevated` | Elevated controls, pills, table headers | `#f8fafc` | `#253248` |
| `--bg-surface-hover` | Interactive hover states | `#f1f5f9` | `#2e3d56` |
| `--bg-input` | Form inputs, selects, code wells | `#ffffff` | `#0b1222` |
| `--border-subtle` | `1px` hairline card & divider borders | `#e2e8f0` | `#334155` |
| `--border-strong` | Hover & focus border emphasis | `#94a3b8` | `#475569` |
| `--text-heading` | Primary headings, active labels, KPI values | `#0f172a` | `#f8fafc` |
| `--text-primary` | Body copy & control labels | `#334155` | `#e2e8f0` |
| `--text-muted` | Secondary metadata & hints | `#64748b` | `#94a3b8` |
| `--accent-primary` | Primary CTA (`+ Capture`), active links & focus rings | `#2563eb` | `#3b82f6` |
| `--accent-primary-hover` | Primary CTA hover fill | `#1d4ed8` | `#60a5fa` |
| `--accent-primary-muted` | Subtle accent badge / pill fill | `rgba(37, 99, 235, 0.09)` | `rgba(59, 130, 246, 0.16)` |
| `--footprint-badge-bg` | High-contrast light surface for dark-line KiCad footprints | `#f8fafc` | `#f8fafc` |
| `--footprint-badge-border` | Border around footprint preview badges | `#cbd5e1` | `#cbd5e1` |

---

## 5. Complete Example Theme

Save the following file as `./data/custom_themes/nord-workbench.css`:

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

  --accent-primary: #88c0d0;
  --accent-primary-hover: #8fbcbb;
  --accent-primary-muted: rgba(136, 192, 208, 0.18);

  /* Keep dark-line KiCad/Part-DB footprint SVGs crisp and legible */
  --footprint-badge-bg: #f8fafc;
  --footprint-badge-border: #cbd5e1;
}
```

---

## 6. Live Reloading Custom Themes

After adding or editing files in `./data/custom_themes/`:

1. Open **`/admin`** and switch to the **Kiosk & Labels** tab.
2. Click **Reload Custom Themes** (or `POST /api/admin/themes/reload`).
3. Discovered themes immediately appear in both the top-bar theme selector and the `/admin` **Default Terminal Theme** dropdown without restarting BEAKER.
