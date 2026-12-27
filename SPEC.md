# Project Specification: BEAKER (`mupplelabs/beaker`)
**BEAKER** — **B**in, **E**quipment & **A**sset **K**iosk for **E**lectronics & **R**esources  
*Self-hosted, modular workshop inventory and smart-shelf platform for home labs, makerspaces, and hobby workshops.*

---

## 1. Vision & Ecosystem Context (`mupplelabs`)
Beaker is the central operational and kiosk application for the workshop. It forms the physical and organizational backbone alongside its sister project **PartLens** (`mupplelabs/PartLens`):

* **PartLens (Standalone ML & Training Studio):** Dedicated exclusively to collecting, annotating (bounding-box canvas), and exporting datasets as well as training local computer-vision models.
* **Beaker (Operational & Kiosk Platform):** Manages storage locations, stock levels, users/roles, project BOMs, restock lists, QR/barcode/NFC workflows, hardware control (Pick-by-Light LEDs), and AI-assisted item capture.

### Loose Coupling & Zero-Dependency on PartLens
* **Complete Standalone Operation:** Beaker must have **no hard runtime, build, or database dependencies** on PartLens. It must operate completely autonomously without PartLens being installed or reachable.
* **Opt-In Integration:** Connection to PartLens is strictly optional via environment variables (`PARTLENS_ENABLED=false` by default, `PARTLENS_API_URL`, `PARTLENS_API_KEY`).
* **Standalone Behavior (`PARTLENS_ENABLED=false`):**
  * All AI features run via the built-in Dual-Mode LLM service (local via LM Studio/Ollama or cloud via Gemini/Anthropic).
  * No active-learning export actions or controls are displayed or executed in the *Human-in-the-Loop* review UI.
  * Optional local ONNX models in the electronics plugin (Phase 4) are loaded directly from local files inside Beaker without requiring a running PartLens instance.
* **Pre-Annotated Direct-to-Review API Sync (`PARTLENS_ENABLED=true` + RBAC Check):**
  * When an AI prediction is confirmed or corrected in the *Human-in-the-Loop* review **and the active user holds the `dataset:contribute` permission**, Beaker sends the **pre-labeled sample** to `POST {PARTLENS_API_URL}/api/dataset/sample` (JSON `SaveSampleRequest`: base64 data-URI `image_base64`, normalized `boxes`, `tags`) — the same wire format as the PartLens ingestion watcher.
  * Every exported sample is tagged `needs-review` (plus `beaker-import` and `verified-by:<user>` provenance tags), so it surfaces in PartLens' **Review Queue** instead of being treated as pre-approved training data. Beaker metadata maps as: `label.class_name` → `boxes[].label`, `label.ocr_text` → `boxes[].part_marking`, `attributes.footprint` → `boxes[].footprint`.
  * **Fault Tolerance & Offline Retry Queue:** The API call runs strictly asynchronously in the background (*fire-and-forget*). If PartLens is unreachable, the payload is buffered in a local `PartLensExportQueue` table and retried later without blocking Beaker's save operation. Self-signed PartLens certificates (e.g. FRITZ!NAS over HTTPS) are supported via `PARTLENS_VERIFY_SSL=false` (default `true`).

---

## 2. System Architecture, Tech Stack & Deployment
Beaker is built as a **standalone single-container application** (without Part-DB as a backend):

* **Backend:** Python 3.11+ with **FastAPI** (async, Pydantic v2 validation).
* **Database & ORM:**
  * **SQLite in WAL mode** (`PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;`) as zero-config default (`./data/beaker.db` locally, `/data/beaker.db` in Docker volume).
  * **SQLModel / SQLAlchemy (async)** + **Alembic** migrations, allowing seamless switching to **PostgreSQL** via `DATABASE_URL` for larger makerspaces.
  * **Repository / Service Pattern:** Clean separation via `InventoryService`, `AuthService`, `ProjectService`, `RestockService`, and `BackupService`.
* **Frontend (Kiosk UI):** **Jinja2 templates + HTMX + Alpine.js** (no Node.js build pipeline, minimal latency, touch-optimized for kiosk displays, tablets, and smartphones).
* **Internationalization (i18n):** Server-side and client-side bilingual support (**English `en` as default**, **German `de`**) via JSON locale dictionaries (`app/locales/en.json`, `app/locales/de.json`).
* **In-Browser Camera & Scanner:** `html5-qrcode` (or `@zxing/library`) for QR codes and EAN/ISBN barcodes.
* **Dual-Mode AI Inference Layer:**
  * *Local:* OpenAI-compatible API (`LLM_PROVIDER=openai_compatible`, e.g., LM Studio / Ollama).
  * *Cloud/API:* Google Gemini / Anthropic Claude via official Python SDKs (`LLM_PROVIDER=gemini|anthropic`).
  * *Mandatory:* Structured outputs validated against strict Pydantic schemas, honoring the active workshop locale (`language: "en" | "de"`).
* **Deployment & HTTPS (Secure Context):**
  * Because browser APIs (`html5-qrcode`, `Web NFC`) require a **Secure Context (`HTTPS` or `localhost`)**, the repository includes a `docker-compose.yml` with an optional **Caddy reverse proxy** (automatic local TLS for `beaker.local` / LAN IPs) and a persistent `/data` volume (`beaker.db`, `uploads/`, `backups/`).

---

## 3. UI Design, Theming & Internationalization (i18n)

### 3.1 Visual Language (`mupplelabs` Design System)
To maintain visual cohesion across `mupplelabs`, Beaker's UI is modeled after **PartLens** (`mupplelabs/PartLens`, `frontend/` directory):

* **CSS & Token Reference:** Before building the frontend, inspect CSS variables, color palettes, typography, and component styles in `mupplelabs/PartLens` (`frontend/`) and adapt them as Beaker's design tokens.
* **Color Scheme, System Sync & Custom User Themes:**
  * **System-Synced Theme Switcher (`System` / `Light` / `Dark`):** Defaults to following the client OS preference (`prefers-color-scheme`) via a flicker-free `<head>` bootstrap script, with a 3-way header switcher (`System`, `Light`, `Dark`) persisted per browser/user and an optional default override in `/admin`.
  * **Built-In Themes:**
    * **`Clean Studio Light` (Default Light Theme):** High-legibility daylight palette inspired by modern infrastructure dashboards (`#FAFAFA` canvas, `#FFFFFF` cards with crisp `1px` hairline borders, subtle slate typography, monochrome outline icons, and disciplined single-accent status highlights)[cite: 1, 3].
    * **`Deep Slate Dark` (Workbench Dark Theme):** Low-glare anthracite/slate surfaces (`#0F172A` / `#1E293B`) optimized for dim workbench and kiosk environments[cite: 5, 16].
  * **Custom User CSS Themes (`/data/custom_themes/*.css`):** Users can drop custom CSS token override files into `/data/custom_themes/` (`./data/custom_themes/` locally, preserved across container updates). Each file declares a lightweight metadata header (`/* @theme-name: ... @base: light|dark */`) and overrides CSS custom properties (`--bg-canvas`, `--bg-surface`, `--border-subtle`, `--accent-primary`, etc.)[cite: 3, 5]. Discovered themes appear automatically in the UI theme selector and can be reloaded live via `/admin`.
* **Iconography & Theme-Configurable Branding:**
  * **100% Flat SVG Iconography:** Replace all emoji and bitmap UI icons with a unified, locally bundled monochrome SVG outline icon set (`stroke="currentColor"`, `viewBox="0 0 24 24"`, rendered via a Jinja2 `icon()` helper / local SVG sprite) so icons automatically inherit active theme contrast.
  * **Theme-Configurable App Logo, Favicon & Apple WebApp Icon:** Each built-in and custom user theme can declare custom branding assets in its metadata header (`@app-logo`, `@favicon`, `@apple-touch-icon`) pointing to built-in `/static/branding/` assets or user files under `/data/custom_themes/assets/` (falling back to Beaker's default flat SVG logo, SVG/ICO favicon, and `180x180px` opaque PNG `apple-touch-icon` for iOS Home-Screen kiosk mode).
* **Interaction & Layout Principles:**
  * **HUD & Kiosk Aesthetics:** Clean card grids, compact floating action bars (similar to PartLens's stage HUD), and split-screen review layouts.
  * **Touch-First Ergonomics:** Minimum `48x48px` touch targets for all primary actions (`+1` / `-1`, QR scanner trigger, fill-level buttons, LED trigger, language toggle, kiosk PIN pad).
  * **Typography (4-Tier Scale, `1rem = 16px`):** Clean sans-serif UI font paired with a **monospace font** (`font-mono` / `tabular-nums`) for technical values, component values, MPNs, weights, QR codes (`BKR:LOC:<id>`), and breadcrumb paths, strictly adhering to four semantic tiers in `app/static/css/beaker.css` (without arbitrary inline `font-size` overrides):
    * **Page Titles (`h1`):** `1.25rem` (`20px`, `font-weight: 600`).
    * **Subtitles & Controls (Tabs, Buttons, Inputs, Selects):** `0.8125rem` (`13px`).
    * **Table Headers & Form Labels:** `0.6875rem` (`11px`, `uppercase`, `letter-spacing: 0.04em`).
    * **Primary Row Titles & Numeric Values:** `0.875rem` (`14px`, `font-weight: 500`, `font-mono` for numbers).
    * **Meta Lines & Inline Status:** `0.75rem` (`12px`).
  * **Calm Table Rows & Inline Status:** Avoid bordered pill walls next to titles or inside status columns. Consolidate secondary metadata (visibility, role, owner, description) into a single truncated `·`-separated meta line (`var(--text-muted)`), render status/availability via `.inv-status-inline` (`● Status`), target ~`54–56px` desktop row height, and keep row actions on a single non-wrapping line.

### 3.2 Multi-Language Support (i18n — English & German)
Modeled after `mupplelabs/PartLens`, Beaker supports **English (`en`, default)** and **German (`de`)** natively across the entire stack without external network calls:

* **Locale Resolution Priority:**
  1. Authenticated user's preferred locale (`User.locale`, when set).
  2. Kiosk terminal session / cookie override (`beaker_locale` set via the header language switcher).
  3. Global fallback defined in `.env` (`DEFAULT_LOCALE=en`).
* **Template & Backend Translation (`I18nService`):**
  * Translation dictionaries are stored as flat/nested JSON files under `app/locales/en.json` and `app/locales/de.json`.
  * Jinja2 templates use a global helper `{{ t("kiosk.store_new_item") }}` (falling back gracefully to the English key/value if a translation key is missing).
* **Client-Side Widgets (Alpine.js):**
  * The active locale dictionary is injected into the page context (`window.BEAKER_I18N`) so client-side tools (e.g., Resistor Color-Code Calculator, QR scanner status messages) render seamlessly in the selected language.
* **Plugin Localization:**
  * Each domain plugin may provide optional translation files under `plugins/<module_name>/locales/{en,de}.json` for domain-specific attribute labels and tool UIs.
* **AI / LLM Output Localization:**
  * Every LLM prompt receives the target language (`target_language: "en" | "de"`). While technical identifiers (`mpn`, `package`, `footprint`, `voltage`) remain standardized, `suggested_name`, `description`, and `category_path` are generated in the active language.
* **Bilingual Category Index & Taxonomy Resolution (`CategoryResolverService`):**
  - Categories are keyed by a language-neutral hierarchical `slug` (e.g., `electronics.passives.resistors`) paired with localized labels (`name_en`, `name_de`) and a normalized `aliases` array (e.g., `["Resistor", "Widerstand", "SMD Resistors"]`).
  - Domain plugins ship curated seed taxonomies (`plugins/<domain>/categories.yaml`) loaded idempotently at startup so common categories exist bilingually out of the box.
  - Before flagging an LLM-suggested category as *"New Category"*, `CategoryResolverService` matches the normalized suggestion case-insensitively against `slug`, `name_en`, `name_de`, and `aliases` across both languages to prevent duplicate EN/DE entries (such as `"Resistors"` alongside `"Widerstände"`).

### 3.3 App-Shell, Desktop Master-Detail & Touch-Kiosk Layout
To support both high-density desktop inventory management and glove-/finger-friendly workbench kiosk terminals without maintaining two separate frontends, Beaker uses an **adaptive full-width App-Shell**:

* **Global Top Header (Full-Width):**
  * **Left:** `BEAKER` brand mark + active mode badge (`HOME-LAB MODE` when `AUTH_MODE=disabled`, or active user/role pill when authenticated).
  * **Center:** Global **Omni-Search** (`⌘K` / `/`) querying component names, MPNs/values, and location QR codes (`BKR:LOC:<id>`) simultaneously via HTMX live results (collapses into a search-overlay icon on `< 768px` mobile viewports).
  * **Right:** Primary `+ Capture` trigger, `Scan QR` modal trigger, `Workbench Tools` drawer trigger, Light/Dark theme toggle, `EN ↔ DE` locale switcher, and compact `/admin` settings gear icon (gated by RBAC permissions).
* **Viewport-Driven Responsive & Kiosk Behavior:**
  * Instead of cluttering the top header with a manual mode toggle, Beaker adapts automatically to the device viewport (`< 768px` Smartphone Bottom-Bar & Card-Stacks, `768px–1024px` Tablet Touch layout, `> 1024px` Desktop Master-Detail).
  * For dedicated large-screen workbench terminals (`> 1024px`), **Touch-Kiosk Mode** can be forced globally via `/admin` (*Kiosk & Labels* settings, backed by `SystemSetting`) or per terminal bookmark via `?kiosk=1`.
* **Collapsible Left Navigation Sidebar (Desktop Default, Hidden in Touch-Kiosk Mode):**
  * Houses primary workspace views (`Dashboard`, `Inventory` with domain sub-filters for *Electronics* and Phase 2/3 domain badges for *Filaments*, *Fasteners*, and *Literature*, `Storage Locations`, `Projects & BOMs`, and `Restock List` with live alert counter badge).
  * Automatically collapses in **Touch-Kiosk Mode** (or screens `< 1024px`), replacing the sidebar with a large touch-friendly navigation bar and enforcing `>= 48x48px` touch targets across all action controls.
* **Customizable Workflow Dashboard (`GET /`) & Plugin Widgets:**
  * Instead of a static layout focused solely on initial item capture, the root dashboard (`GET /`) is built as a **modular widget grid** persisted per user (`User.dashboard_layout` JSON, falling back to a global default in `SystemSetting` when `AUTH_MODE=disabled` or unconfigured).
  * **Default Workshop-Daily Widget Order:**
    1. **Quick Search & Kiosk Actions (`quick_actions`):** Focused HTMX search bar (`BKR:LOC:...`, MPN, part name), `Scan QR` modal trigger, and domain quick-filters.
    2. **Restock Alerts (`restock_alerts`):** Compact list of items at or below `min_quantity` (or `LOW`/`EMPTY` fill level) with status badges (`NEEDED`/`ORDERED`) and Pick-by-Light triggers.
    3. **Recent Activity & Quick Stock (`recent_stock`):** Recently accessed or adjusted items with direct `>= 48x48px` HTMX `-1` / `+1` touch booking buttons and location breadcrumbs.
    4. **KPI & Telemetry Overview (`kpi_telemetry`):** Compact metric cards (*Tracked Parts*, *Storage Bins*, *Restock Alerts*, *Offline Footprints / AI Tokens*).
  * **Optional Toggleable Core Widgets (Hidden by Default):**
    * **Quick Capture (`quick_capture`):** Embedded multimodal capture trigger/card for heavy intake sessions.
    * **Pinned Workbench Tools (`pinned_tools`):** Inline embed of user-pinned tools from `plugins/<domain>/tools/` or `/data/custom_tools/`.
  * **Plugin & Custom Dashboard Widgets (`DashboardWidgetLoaderService`):**
    * Domain plugins (`plugins/<domain>/widgets/<widget_id>/`) and user custom directories (`/data/custom_widgets/<widget_id>/`) may contribute declarative dashboard cards (`widget.yaml` + `card.html` + optional `provider.py` + `locales/{en,de}.json`).
    * Plugin widgets automatically appear in the **"Customize Dashboard"** catalog (grouped by domain), respect RBAC `permissions`, and are hidden automatically if their parent plugin is disabled in `/admin`.
  * **Kiosk-Safe Customization Mode:**
    * Locked in normal operation (no accidental drag/reorder on touchscreens).
    * Clicking **"Customize Dashboard"** toggles an inline edit bar allowing users to show/hide widgets, reorder them (`↑` / `↓`), choose column span (`half` vs. `full`), or apply presets (*Workshop Daily* vs. *Intake / Kiosk*).
  * **Master-Detail Views & Slide-Over Drawers:**
    * `Inventory` and `Storage Locations` use full-width master-detail layouts (hierarchical location tree + bin detail panel) paired with a right-hand **Item Detail Drawer** (`-1`/`+1` quick stock actions, bin photo/path, and Phase 2 Pick-by-Light LED trigger hook).
    * Domain calculators (such as the bidirectional 4-/5-band **Resistor Color-Code Calculator**) live inside a global slide-over **`Workbench Tools` Drawer** accessible from any view without obstructing primary capture or inventory workflows.
* **Class-Segregated Inventory Views & Omni-Search Filter Syntax:**
  * The Inventory view strictly separates items by `plugin_type` / item class via top-level domain tabs (*Electronics*, *Filaments*, *Fasteners*, *Literature*) instead of a single mixed global list, allowing each domain to render tailored columns.
  * Omni-Search supports both clickable class filter pills and inline query prefixes (`class:ic`, `type:filament`, `loc:42`).
* **Dark-Mode Footprint Contrast & Selectable Item Preview (`preview_mode`):**
  * Dark-line footprint PNG/SVG previews are rendered on high-contrast light/neutral preview badges in Dark Mode for legibility.
  * Each `Item` supports a user-selectable `preview_mode` (`footprint` default symbol, `crop` auto-cropped bounding-box image from capture, or `upload` custom photo).

---

## 4. Authentication, Multi-User & Permissions (Auth-Ready Core / RBAC)
Beaker provides a **tiered multi-user architecture ("Zero-Friction in Home Labs, Full-RBAC in Makerspaces")**, controlled via `AUTH_MODE`:

### 4.1 Operating Modes & Bootstrap
* **`AUTH_MODE=disabled` (Default for Home-Lab / Solo Use):**
  * No login screen; all kiosk and web views are immediately accessible.
  * A default system admin user (`system` / `Admin` with all permissions including `dataset:contribute`) is automatically assigned to all stock transactions and item creations.
* **`AUTH_MODE=local` (Makerspace / Team Mode):**
  * **First-Run Bootstrap:** If no admin user exists on startup in `local` mode, Beaker creates an initial admin from `ADMIN_INITIAL_USER` + `ADMIN_INITIAL_PASSWORD` in `.env` or presents a one-time browser setup wizard.
  * **Cryptography & Brute-Force Protection:** Passwords and 4-to-6-digit `kiosk_pin_hash` values are hashed with **Argon2id**. The kiosk PIN endpoint enforces rate limiting (max 5 failed attempts per 60 seconds per terminal/IP).
  * **Kiosk User Switching & Auto-Logout:** Fast user switching at workbench terminals via touch PIN pad or **RFID/NFC member badge**. After `KIOSK_AUTO_LOGOUT_SECONDS=60` of inactivity, the terminal reverts to the unauthenticated `guest` view.
* **`AUTH_MODE=oidc` (Optional for Larger Makerspaces):**
  * Integration with external identity providers (Authentik, Keycloak, GitHub) via OpenID Connect / OAuth2 including OIDC group-to-role mapping.

### 4.2 Default Role Matrix (Makerspace Defaults)
| Role | Target Audience | Scope & Key Permissions |
| :--- | :--- | :--- |
| **`guest` (Kiosk Base)** | Visitors / unauthenticated kiosk terminal | Search, QR scan, view locations & stock, optional Pick-by-Light LED trigger (`item:read`, `hardware:trigger`). No stock mutations, no admin access, no PartLens export. |
| **`member` (Member)** | Regular makerspace members | Adjust stock (`+1` / `-1`, fill levels), store new items, borrow books/tools, use project BOMs (`stock:adjust`, `item:create`, `item:lend`, `project:use`). No `dataset:contribute` by default. |
| **`maintainer` (Area Lead)** | Electronics / 3D-printing leads | Manage locations & categories, approve new AI-suggested categories, manage restock orders, configure LED mappings (`hardware:configure`), and **submit verified training data to PartLens** while viewing their own export queue (`location:manage`, `ai:approve_category`, `restock:manage`, `hardware:configure`, `dataset:contribute`). |
| **`admin` (Administrator)** | Board / IT admins | Full access including user, PIN/RFID, and role management (`user:manage`, `role:manage`), backups/imports, and system, LLM, and plugin configuration (`system:admin`, `dataset:contribute`). |

---

## 5. Core Data Model (Core Schema + Multi-Location + Projects + Auth)

### 5.1 Auth & User Entities (Included from Phase 1)
1. **`User`:** `id`, `username` (unique), `display_name`, `email` (optional), `locale` (optional `"en" | "de"`), `password_hash`, `kiosk_pin_hash`, `rfid_uid` (unique, optional), `role_id` (FK `Role`), `is_active`, `created_at`.
2. **`Role`:** `id`, `name` (`guest`, `member`, `maintainer`, `admin`), `description`, `permissions` (JSON array), `allowed_plugin_types` (optional JSON array restricting write permissions to specific workshop domains).

### 5.2 Location, Item & Stock Entities (Multi-Location Ready)
3. **`StorageLocation` (Bin / Drawer / Shelf):**
   * `id`, `parent_id` (hierarchical tree, e.g., *Rack A > Organizer 2 > Bin 14*), `name`, `code` (`BKR:LOC:42`).
   * `image_path` (locally stored photo of drawer/shelf for visual orientation).
   * `hardware_config` (JSON, optional: ESP32 IP/host, LED strip index array `[6, 7]`, default color).
   * `location_type` (Enum: `STANDARD`, `COLLECTION` — supports multi-part trays/foam boards with an annotated overview photo and interactive SVG bounding-box overlays linking `{x, y, w, h, item_id}` directly to item detail drawers).
4. **`Category` (Hierarchical Bilingual Category Index):**
   - `id` (Integer, Primary Key)
   - `parent_id` (FK `Category`, nullable — supports multi-level hierarchies such as `Electronics → Passives → Resistors`)
   - `slug` (String, Unique, Indexed — canonical language-neutral index key, e.g., `"electronics.passives.resistors"`)
   - `plugin_type` (String, Indexed — e.g., `"electronics"`, `"fasteners"`, `"filament"`, `"literature"`)
   - `name_en` (String — canonical English display label, fallback when `name_de` is unset)
   - `name_de` (String, nullable — German display label, fallback to `name_en` when unset)
   - `aliases` (JSON array of strings — synonyms, abbreviations, and singular/plural variants used by `CategoryResolverService`)
   - `is_system` (Boolean, default `false` — `true` for seeded plugin taxonomy entries, `false` for user- or AI-created categories)
5. **`Item` (Item Master Data):**
   * `id`, `plugin_type` (`"electronics"`, `"filament"`, `"fasteners"`, `"literature"`), `name`, `description`.
   * `category_id` (FK `Category`), `unit` (`"pcs"`, `"g"`, `"ml"`), `min_quantity` (global minimum threshold across all locations).
   * `restock_status` (Enum: `OK`, `NEEDED`, `ORDERED`), `restock_note` (supplier URL / order date).
   * `attributes` (JSON/JSONB: domain-specific metadata validated by the plugin schema).
   * `image_path` / `attachments` (datasheets, photos).
   * `created_by_user_id` (FK `User`), `lent_to_user_id` (optional FK `User` for book/tool lending).
   * `preview_mode` (Enum: `FOOTPRINT`, `CROP`, `UPLOAD`, default `FOOTPRINT`).
6. **`ItemStock` (Stock per Location — Multi-Location Support):**
   * Allows storing the same item (e.g., `100nF 0805`) in both an SMD bench bin and a bulk storage reel (single-location items simply have 1 row).
   * `id`, `item_id` (FK `Item`), `storage_location_id` (FK `StorageLocation`), `quantity` (Float/Int), `fill_level` (optional Enum: `FULL`, `MEDIUM`, `LOW`, `EMPTY`).
7. **`StockTransaction` (Audit & Stock History):**
   * `id`, `item_id` (FK `Item`), `storage_location_id` (FK `StorageLocation`), `user_id` (FK `User`), `delta` (+/- quantity), `reason` (`usage`, `restock`, `inventory`, `project_checkout`), `timestamp`.

### 5.3 Projects, BOMs, Export Queue & System Settings
8. **`Project`, `ProjectCollaborator` & `ProjectBomItem`:**
   * `Project`: `id`, `name`, `description`, `owner_user_id` (FK `User`), `visibility` (`"private"` default | `"public"`), `status` (`planning`, `active`, `completed`), `created_at`.
   * `ProjectCollaborator`: `id`, `project_id` (FK `Project`), `user_id` (FK `User`), `role` / `access_level` (`"editor"` | `"viewer"`), `created_at`.
   * `ProjectBomItem`: `id`, `project_id` (FK `Project`), `item_id` (FK `Item`), `required_quantity` (Float/Int), `notes` (e.g., designators `R1, R2, R5`).
9. **`PartLensExportQueue` (Offline Active-Learning Buffer):**
   * `id`, `item_id`, `image_path`, `payload_json`, `status` (`pending`, `sent`, `failed`), `retry_count`, `created_at`.
10. **`SystemSetting` (Dynamic Runtime Configuration):**
    * Stores operational configuration overrides in the database that take precedence over `.env` / `config.py` defaults at runtime without requiring a container restart.
    * `key` (String, Primary Key, e.g., `"llm.provider"`, `"llm.model"`, `"kiosk.auto_logout_seconds"`, `"label.default_format"`, `"partlens.enabled"`).
    * `value_json` (JSON-encoded typed value).
    * `is_secret` (Boolean — when `true`, values are masked as `••••••••` in API/UI responses and only updated when a new non-masked value is submitted).
    * `updated_by_user_id` (FK `User`, nullable for system defaults), `updated_at`.
    * **Security Boundary (`.env`-Only Keys):** Infrastructure and bootstrapping settings (`DATABASE_URL`, `DATA_DIR`, `AUTH_MODE`, `SECRET_KEY`, `ADMIN_INITIAL_*`) remain strictly controlled by `.env` and are displayed **read-only** in the Admin UI to prevent accidental lockouts.
11. **`AiUsageLog` (LLM Token & Latency Telemetry):**
    * `id`, `job_id`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `duration_ms`, `created_at` (aggregated in `/admin`).
### 5.4 Knowledge Base & LMWiki Entities (Phase 2 & 3)
12. **`WikiPage` (OKF-Aligned LMWiki Index — Phase 2):**
    * Derived index mirroring plain Markdown files with YAML frontmatter stored under `/data/wiki/*.md` (which remain the single source of truth).
    * `slug` (String, Primary Key), `title`, `page_type` (`circuit_note`, `repair_log`, `guide`, `reference`), `tags` (JSON array), `linked_item_ids` (JSON array), `linked_project_ids` (JSON array), `linked_location_ids` (JSON array), `updated_at`.
13. **`WikiLink` & `DocumentIndex` (SQLite FTS5 Unified Search — Phase 2 & 3):**
    * `WikiLink`: `source_slug` (FK `WikiPage`), `target_type` (`wiki`, `item`, `project`, `location`), `target_id` (enables instant backlink queries).
    * `DocumentIndex` (SQLite FTS5 virtual table): Unified offline full-text index across LMWiki pages (`/data/wiki/*.md`), static app user guides (`docs/user_guide_{en,de}.md`), and—in Phase 3—extracted text from cached datasheets (`/data/attachments/`) and literature e-books (`/data/literature/`).

---

## 6. Core Functional Modules

### Module A: In-Browser QR Scanning & Location Navigation
* **QR Schema:** `BKR:LOC:<id>` for locations, `BKR:ITEM:<id>` for items/spools.
* **Location Scan Workflow (`BKR:LOC:<id>`):**
  1. Opens the **Location Dashboard** (location photo, breadcrumb path, linked `ItemStock` entries).
  2. **Quick Stock Actions:** Large touch buttons (`+1`, `-1`, custom delta, or fill-level buttons).
  3. **Pick-by-Light Trigger:** *"Illuminate Bin"* button sends an HTTP request to the configured ESP32.
  4. **Contextual Item Creation:** *"Store New Item Here"* pre-selects `storage_location_id`.

### Module B: QR Code Generation & Label Printing
* Automatic QR code generation (`qrcode` / SVG) on location or item creation.
* **Basic Printing:** Print-optimized CSS (`window.print()`) for thermal label printers (e.g., Brother QL `62x29mm`) showing QR code, name, and breadcrumb path.
* **Advanced:** Optional server-side silent printing (CUPS / raw socket / Brother raster).

### Module C: Multimodal Capture, Human-in-the-Loop Review & Active-Learning Export
* **Multimodal Input (Available from Phase 1 for Electronics):**
  * **Smartphone Camera & File Upload:** Touch-friendly capture control (`<input type="file" accept="image/*" capture="environment">`) launching the rear camera directly on mobile devices or opening the file picker on desktop.
  * **Live Webcam Snapshot:** In-browser camera stream (`getUserMedia`) with a one-tap snapshot trigger, optimized for stationary workbench kiosk terminals.
  * **Complementary Text Input:** Optional text/MPN prompt field (usable standalone or as additional context alongside the captured photo).
* **Split-Screen Review Screen:** Every AI-assisted capture (vision analysis or text suggestion) stops in a **Review Screen** before saving (left: captured photo/input, which is stored as `Item.image_path` upon confirmation; right: editable metadata form).
* **Category Approval:** Newly suggested categories are highlighted as *"New Category"* and created in the database only upon confirmation (requires `ai:approve_category`).
* **Role-Based PartLens Export:** Shown only if `PARTLENS_ENABLED=true` **and** the active user holds `dataset:contribute` (checked by default when `AUTH_MODE=disabled`). On save, the verified photo and structured annotation are asynchronously posted (with local `PartLensExportQueue` retry fallback) to `POST {PARTLENS_API_URL}/api/dataset/sample` and tagged `needs-review`.
* **Asynchronous Background AI Jobs:** Capture analysis runs as a cancellable background task (`job_id`) with live progress updates, UI action locking while running, and persistence across view navigation. Token usage is recorded in `AiUsageLog`.
* **Ergonomic Multi-Part Review:** Features a sticky bottom action bar (*Save Selected / Cancel*) to eliminate scrolling on long component lists and one-click per-item removal buttons.

### Module D: Hardware Integration (Pick-by-Light Smart Shelves)
* `LocationHardwareService` communicates asynchronously via HTTP GET/REST (or MQTT) with ESP32/ESP8266 NeoPixel controllers on the local network (`http://<esp-ip>/?b=<box_nr>` or LED index mapping) when locating an item, checking out a project BOM, and turning off (`?b=0`) upon closing the detail view.

### Module E: Restock / Shopping List
* Dedicated view listing all items where `total_quantity <= min_quantity` or `fill_level in (LOW, EMPTY)`.
* Supports status transitions (`NEEDED` → `ORDERED` with order note to prevent duplicate orders), CSV export, and a *"Receive Stock"* action that increments inventory and resets status to `OK`.

### Module F: Project & BOM Management
* Create projects and assign required components (`ProjectBomItem`).
* **Visibility & Collaborator Access Model (`private` vs. `public`):**
  * Projects default to `visibility="private"` (visible only to the project owner, invited `ProjectCollaborator` members, and `system:admin`).
  * Setting `visibility="public"` makes the project and its BOM visible in strict read-only **`Viewer`** mode to all active non-guest workshop members (guests remain blocked unless explicitly granted `project:read_public`), while only the owner, `editor` collaborators, and admins can modify the project, edit BOM lines, flag shortages, or run a checkout.
  * Effective access (`"none" | "viewer" | "editor" | "owner"`) is resolved centrally via `ProjectService.get_effective_project_role(project, user)` and surfaced as visibility (`Private` / `Public`) and role (`Owner` / `Editor` / `Viewer`) badges across `/projects` and `/projects/{id}`.
* **Availability Check:** Traffic-light status per BOM (green = in stock, yellow/red = shortage with 1-click addition to the Restock List).
* **Project Checkout:** 1-click deduction of all available BOM items (with optional Pick-by-Light illumination of all relevant bins).

### Module G: Backup, Restore & Data Portability (CSV / JSON)
* **One-Click & Scheduled Backup:** Consistent SQLite online backup (`sqlite3.Connection.backup()`) + ZIP archive of `uploads/` (accessible via admin UI and optional daily background task to `/data/backups/`).
* **CSV/JSON Import & Export:** Spreadsheet import with column-mapping preview for migrating existing Excel/Google Sheets or Part-DB inventories, plus full inventory export.

### Module H: Admin & Configuration Dialog (`/admin`)
* **Modular, RBAC-Driven Navigation:** The `/admin` route (and settings dialog) dynamically renders tabs based on the active user's permissions. When `AUTH_MODE=disabled`, the default `system` admin has full access to all Phase 1 tabs.
* **Tabbed Configuration Scope by Role & Phase:**
  1. **Master Data & Catalogs (`location:manage`, `ai:approve_category` — Phase 1):**
     * Rename, reorganize, or merge duplicate categories created via AI suggestions.
     * Read-only status overview of the offline footprint catalog (`plugins/electronics/data/footprints/`, count of loaded SVGs).
  2. **Kiosk, Labels & AI Provider (`system:admin` — Phase 1):**
     * **LLM Configuration:** Select `openai_compatible` (LM Studio / Ollama), `gemini`, or `anthropic`, configure `LLM_BASE_URL`, `LLM_MODEL`, and masked `LLM_API_KEY`, plus a **"Test Connection"** button (executes a minimal structured-output health check).
     * **Kiosk & Label Printing:** Configure default label size (e.g., `62x29mm` Brother QL vs. `A4` sheet), default UI theme (`dark` / `light`), default locale (`en` / `de`), a **"Force Touch-Kiosk Mode on Desktop"** toggle (stored in `SystemSetting` to lock large-screen workbench terminals `> 1024px` into Touch-Kiosk layout; overridable per terminal via `?kiosk=1`), and read-only system status (`AUTH_MODE`, `DATABASE_URL`).
  3. **Backup, Restore & Import/Export (`system:admin` — Phase 1):**
     * One-click download of a consistent SQLite online backup + `uploads/` ZIP archive, plus a list of existing snapshots in `/data/backups/`.
     * CSV/JSON import wizard (with column-mapping preview) and full inventory export.
  4. **Hardware & Pick-by-Light (`hardware:configure` — Phase 2):**
     * Global ESP32/MQTT defaults, standard LED highlight color, auto-off timeout, and a **"Test / Turn Off All LEDs"** action.
  5. **PartLens Sync & Export Queue (`dataset:contribute` / `system:admin` — Phase 2):**
     * `PARTLENS_ENABLED` toggle, `PARTLENS_API_URL`, masked `PARTLENS_API_KEY` + connection test.
     * Monitor `PartLensExportQueue` (`pending` / `sent` / `failed` counts) with a **"Retry Failed Exports"** trigger (`maintainer` sees own contributions; `admin` sees all).
  6. **Users, Roles & Plugins (`user:manage`, `role:manage`, `system:admin` — Phases 2–4):**
     * *Phase 2:* Create/deactivate users, set/reset passwords and 4-to-6-digit Kiosk PINs, edit roles, granular `Role.permissions`, and `allowed_plugin_types`, and enable/disable domain plugins.
     * *Phase 3:* RFID/NFC badge enrollment mode (`User.rfid_uid`), OIDC group-to-role mapping, and API keys/rate limits for ISBN/filament external lookups.
     * *Phase 4:* Manage local PartLens `.onnx` model files, confidence thresholds, and vision-LLM fallback rules.

### Module I: LMWiki & Unified Knowledge Base (Phase 2 & 3)
* **OKF Markdown Files as Single Source of Truth (`/data/wiki/*.md`):**
  * Stores workshop notes, circuit ideas, calibration guides, and repair logs as portable `.md` files with YAML frontmatter (`id`, `title`, `type`, `tags`, `entities: {items, projects, locations}`, `sources`, `updated_at`) and bidirectional wikilinks (`[[slug]]`, `[[item:<id>]]`, `[[project:<id>]]`, `[[loc:<id>]]`).
  * `WikiIndexService` synchronizes file changes into SQLite (`WikiPage`, `WikiLink`, `DocumentIndex` FTS5) on startup and on save.
* **Dual-Use UI, Semi-WYSIWYG Editor & Markdown File Portability:**
  * Dedicated **Wiki / Notes** sidebar view (tag/type filters, FTS5 search, Markdown renderer with interactive stock/Pick-by-Light entity cards, and backlinks) plus a contextual **Wiki & Notes** tab in Item Detail Drawers and Project views.
  * **Full-Width Split / Semi-WYSIWYG Markdown Editor:** Switchable between *Split (Editor + Live Preview)*, *Editor Only*, and *Live Preview*, featuring a formatting toolbar (`H2`, `H3`, bold, italic, inline code, code blocks, tables, checklists) and quick-insert autocomplete helpers for `[[slug]]`, `[[item:<id>]]`, `[[project:<id>]]`, and `[[loc:<id>]]`.
  * **Markdown Import & Export:** Drag-and-drop / file-picker upload of `.md` / `.markdown` files (automatically parsing YAML frontmatter metadata into `WikiPage` fields) and 1-click `.md` export with OKF frontmatter.
* **AI Maintenance & Zero External RAG Dependencies:**
  * Exposes `search_knowledge(query, source_type)` and `propose_wiki_page(...)` (creating user-confirmed drafts/updates) for the Beaker Assistant.
  * Uses built-in SQLite FTS5 instead of external services (no AnythingLLM or separate vector database); optional external `/mcp` exposure (via `FastMCP`) is deferred to Phase 3+.

### Module J: Beaker Workshop Assistant (Phase 2 & 3)
* **Hybrid Access (Core Service + Dual UI Entry):**
  * Implemented as a cross-domain `AssistantService` on top of the Dual-Mode LLM layer (`openai_compatible`, `gemini`, `anthropic`), accessible globally via a top-bar **"Ask Beaker"** slide-over drawer and contextually as a tab inside the **Workbench Tools** drawer.
* **Domain & Action Tool-Calling:**
  * *Read Tools:* Inventory & location queries, project BOM availability checks, `search_knowledge(query, source_type)`, `get_beaker_help(topic)` (reading `docs/user_guide_{en,de}.md`), and stock-aware E-series/component matching.
  * *Controlled Action Tools (RBAC-checked + UI confirmation button):* `propose_wiki_page()`, `trigger_pick_by_light(location_id)`, `add_to_restock_list(item_id, qty)`, and `create_project_draft(name, items[])`.
  * *Offline-First Web Search Opt-In:* Optional `web_search(query)` tool (e.g., via local SearXNG), disabled by default (`WEB_SEARCH_ENABLED=false`).

---

## 7. Binding API & Schema Contracts

### 7.1 LLM Structured Output Schema (Pydantic Contract)
Every AI inference call (text or vision) receives `target_language` (`"en"` or `"de"`) and must validate against this schema:
```json
{
  "suggested_name": "ESP32-WROOM-32D",
  "description": "Wi-Fi + Bluetooth + BLE MCU module, 4MB Flash",
  "category_slug": "electronics.microcontrollers.esp32",
  "category_path": ["Electronics", "Microcontrollers", "ESP32"],
  "suggested_category_en": "ESP32",
  "suggested_category_de": "ESP32",
  "is_new_category": false,
  "suggested_unit": "pcs",
  "attributes": {
    "manufacturer": "Espressif",
    "mpn": "ESP32-WROOM-32D",
    "package": "SMD-38",
    "footprint": "ESP32-WROOM-32",
    "voltage": "3.3V"
  },
  "ocr_text": "ESP32-WROOM-32D",
  "confidence": 0.94
}
```

### 7.2 PartLens Pre-Annotated Sample Export (`POST {PARTLENS_API_URL}/api/dataset/sample`)
Beaker builds an **internal ingest payload** (persisted in `PartLensExportQueue.payload_json` for display & retry):
```json
{
  "source": "beaker",
  "source_version": "1.0",
  "plugin_type": "electronics",
  "verified_by_user": "admin",
  "timestamp": "2026-11-29T10:30:00Z",
  "label": {
    "class_name": "IC_Module_ESP32",
    "category_path": ["Electronics", "Microcontrollers", "ESP32"],
    "ocr_text": "ESP32-WROOM-32D",
    "attributes": {
      "package": "SMD-38",
      "mpn": "ESP32-WROOM-32D"
    }
  },
  "bbox": null
}
```
Before sending, it is translated into the PartLens `SaveSampleRequest` JSON body (same format as the PartLens ingestion watcher), optionally with `Authorization: Bearer {PARTLENS_API_KEY}`:
```json
{
  "image_base64": "data:image/jpeg;base64,…",
  "boxes": [
    {
      "label": "IC_Module_ESP32",
      "xmin": 0.21, "ymin": 0.14, "xmax": 0.78, "ymax": 0.83,
      "confidence": 1.0,
      "part_marking": "ESP32-WROOM-32D",
      "footprint": "ESP32-WROOM-32"
    }
  ],
  "split": "train",
  "tags": ["needs-review", "beaker-import", "verified-by:admin"]
}
```
`boxes` is empty when no bounding box was verified. The `needs-review` tag is always set so the sample lands in the PartLens review queue.

---

## 8. Domain Modules & Plugin Architecture

### Extensible Workbench Tools Architecture (Built-In & User-Created Plugins)
To allow users to build and share custom workshop calculators, lookup tables, and stock-aware utilities without modifying Beaker's core codebase, all workbench tools are implemented as declarative **Tool Bundles**:

* **Extensible Dashboard Widgets** (`plugins/<domain>/widgets/` & `/data/custom_widgets/`)
  * Each domain plugin (`plugins/<domain>/widgets/<widget_id>/`) and user custom folder (`/data/custom_widgets/<widget_id>/`) can ship declarative dashboard cards consisting of:
  * `widget.yaml`: Manifest defining `id`, `name`, `domain`, `icon`, `default_visible`, `default_span` (`1` or `2`), and `permissions` (default `["item:read"]`).
  * `card.html`: Jinja2 / HTMX / Alpine.js card fragment styled with Beaker's design tokens.
  * `provider.py` (optional): Exposes `async def get_context(user, context) -> dict` (or mounts an HTMX endpoint `GET /api/widgets/{domain}/{widget_id}`).
  * `locales/{en,de}.json`: Optional widget translations.

* **Discovery Directories:**
  * **Built-In Domain Tools:** `plugins/<domain>/tools/<tool_id>/` (shipped with domain plugins such as `electronics`, `fasteners`, `filament`, and `literature`).
  * **User Custom Tools (Persistent):** `/data/custom_tools/<tool_id>/` (`./data/custom_tools/<tool_id>/` in local `.venv` setups), preserved across Docker container updates.
* **Tool Bundle Structure:**
  ```text
  <tool_id>/
  ├── tool.yaml           # Declarative manifest (metadata, permissions, category filters, execution mode)
  ├── widget.html         # Optional Jinja2 / Alpine.js / HTMX frontend fragment
  ├── table.csv           # Optional zero-code CSV lookup dataset (auto-rendered as searchable kiosk table)
  ├── handler.py          # Optional Python backend handler for stock-aware queries
  └── locales/
      ├── en.json         # English UI strings
      └── de.json         # German UI strings
  ```
* **Declarative Manifest (`tool.yaml`):**
  ```yaml
  id: resistor_decoder
  name: "Resistor Color-Code Decoder"
  domain: electronics                 # Groups tool under domain in Workbench Tools drawer (or "general")
  icon: "cpu"                         # Icon identifier
  mode: widget                        # table | widget | python
  context_categories: ["Resistors"]   # Auto-surfaces tool on matching component detail views
  permissions: ["item:read"]          # RBAC gate (defaults to ["item:read"] for kiosk access)
  ```
* **Three Supported Authoring Tiers:**
  1. **Zero-Code Data / Lookup Tables (`mode: table`):** User provides `tool.yaml` + `table.csv` (e.g., drill tap charts, SMD marking codes, thread pitches). `ToolLoaderService` automatically renders a searchable, touch-friendly table in the *Workbench Tools* drawer.
  2. **Client-Side Interactive Calculators (`mode: widget`):** User provides `tool.yaml` + `widget.html` using Alpine.js and Beaker's CSS design tokens / `window.BEAKER_I18N` (e.g., capacitor code converter, LED series resistor calculator).
  3. **Stock-Aware Python Tools (`mode: python`):** User provides `tool.yaml` + `widget.html` + `handler.py` exposing an async `execute(payload, context)` function with read-only access to `InventoryService` (e.g., voltage divider or RC filter calculator highlighting matching E-series parts currently in stock). Automatically mounted at `POST /api/tools/{domain}/{tool_id}/execute`.
* **UI Integration:** All valid tools discovered at startup (plus a live *"Reload Custom Tools"* trigger in `/admin`) appear grouped by domain in the global slide-over **`Workbench Tools` Drawer** and contextually inside matching item detail views.

1. **Electronics (`electronics` — Phase 1 & 2):**
   * *Phase 1 (Multimodal Vision-LLM + Text Fallback):* Photo of one or more components (via smartphone camera, file upload, or live webcam snapshot) and/or text input → Dual-Mode Vision-LLM extracts markings (OCR), package/footprint (`0805`, `TO-220`, `DIP-14`, `ESP32-WROOM-32D`), technical values, and suggests an existing or new category path (Contract 7.1). The captured photo is saved directly to `Item.image_path` upon confirmation.
   * *Phase 2 (Plugin Extraction & Optical Helpers):* Refactor into `plugins/electronics/`, add automated optical camera detection of resistor color bands, and add stock-aware electronics calculators (voltage divider, LED series resistor, RC filter) suggesting matching in-stock E-series components.
   * *Phase 4 (Local PartLens Pipeline):* Load trained local `.onnx` models from `mupplelabs/PartLens` as a standalone inference provider in Beaker.
   * *Attributes:* `footprint`, `manufacturer`, `mpn`, `package`, `voltage`, `value`, `datasheet_url`.
   * *Offline Footprint Catalog & Workbench Tools:* Bundled locally under `plugins/electronics/data/footprints/` (`index.json` + SVG drawings) derived from `Part-DB/kicad-library-lists` and `Part-DB/kicad-footprint-images` (attributed in `THIRD_PARTY_NOTICES.md`, maintained via `scripts/sync_footprints.py`) with autocomplete + live SVG preview, plus the interactive bidirectional 4-/5-band **Resistor Color-Code Calculator** (ported from `mupplelabs/PartLens`).
   * *Board-Level Capture Rule:* When scanning complete development boards (e.g., ESP32 DevKit, Arduino Nano), the default inventory capture prompt registers the whole board as a single item rather than decomposing onboard SMD passives/regulators; deep PCB sub-component inspection is deferred to a dedicated standalone plugin tool in Phase 2.
   * *Extensible Multi-Repo Footprint Catalog:* `scripts/sync_footprints.py` ingests multiple Part-DB-formatted repositories (`footprints.txt` + `<Library>/<FootprintName>.png|.svg`) configured via `footprint_sources.json` alongside a local `plugins/electronics/data/footprints/custom/` drop-in folder (documented in `docs/FOOTPRINTS.md`).
2. **Filaments (`filament` — Phase 3):** Remaining weight in grams (`gross - tare`), EAN/QR barcode lookup, Web NFC / USB RFID reader (**OpenSpool**, **OpenPrintTag**, **Bambu Lab** MIFARE UID/data). Attributes: `material`, `color_name`, `color_hex`, `diameter`, `tare_weight_g`, `temp_nozzle`, `temp_bed`.
3. **Hardware & Fasteners (`fasteners` — Phase 2):** Photo extraction of head type, drive, standard (`DIN 912`), thread (`M3`), length (`12mm`), material (`A2`) + fill-level quick buttons (`FULL`, `MEDIUM`, `LOW`, `EMPTY`).
4. **Literature & Docs (`literature` — Phase 3):** ISBN barcode scan (`EAN-13`) → OpenLibrary / Google Books API + user lending status (`lent_to_user_id`).

---

## 9. Development Roadmap

| Phase | Milestone | Deliverables & Scope |
| :--- | :--- | :--- |
| **Phase 1: Core & Electronics MVP** | Running Docker container (with optional Caddy HTTPS), SQLite WAL, PartLens-inspired kiosk UI, Auth-ready + Multi-Location schema, QR scanner, and **multimodal Vision-LLM capture** | • FastAPI + SQLModel + Alembic setup (`User`, `Role`, `StorageLocation`, `Category`, `Item`, `ItemStock`, `StockTransaction`, `PartLensExportQueue`, `SystemSetting`, `AiUsageLog`)<br>• `get_current_user` dependency with `AUTH_MODE=disabled` zero-friction default<br>• UI tokens & dark-mode theme adapted from `mupplelabs/PartLens` (`frontend/`) + i18n (`en` / `de`)<br>• In-browser QR scanner (`BKR:LOC:<id>`) + Location Dashboard (`+/-` stock)<br>• QR generator & Print-CSS label printing<br>• **Multimodal Electronics capture** via **smartphone camera (`capture="environment"`), photo upload, live webcam snapshot, or text input → Dual-Mode Vision-LLM (Contract 7.1) + Split-Screen Review** (saving photo to `Item.image_path` & optional `PARTLENS_ENABLED` async sync) + offline Part-DB footprint autocomplete + interactive resistor color-code calculator<br>• Admin & Configuration Dialog (`/admin`) + Restock List + SQLite/ZIP backup & CSV import<br>• Full-width adaptive App-Shell (`base.html`) with global HTMX Omni-Search, collapsible domain sidebar + Touch-Kiosk override (`?kiosk=1` / `/admin` setting), 50/50 Capture/Review split-screen, Master-Detail Location/Inventory views, right-hand Item Detail Drawer, and slide-over `Workbench Tools` drawer (housing the bidirectional Resistor Color-Code Calculator)<br>• Full CRUD for `StorageLocation` and existing `Items`; cancellable background AI capture jobs (with progress indicator, UI lock during execution, and `AiUsageLog` token telemetry); sticky review action bar + quick item deselect; board-level dev-board prompt rule; and strict per-item-class inventory tabs with `class:`/`type:`/`loc:` Omni-Search filters |
| **Phase 1.5: UI Polish & Custom Theming** | Clean Light/Dark theme system, OS theme sync, and drop-in user CSS themes | • Introduce **`Clean Studio Light`** theme (hairline borders, monochrome outline icons, disciplined status accents) alongside **`Deep Slate Dark`**<br>• Add flicker-free 3-way theme switcher (**`System` / `Light` / `Dark`**) syncing with `prefers-color-scheme` and `/admin` defaults<br>• Add custom user CSS theme loader scanning `/data/custom_themes/*.css` (`./data/custom_themes/` locally) with live reload in `/admin`[cite: 17] |
| **Phase 2: Plugin Engine, Hardware, Projects & RBAC** | Modular plugin loading + Pick-by-Light + Vision-LLM + Projects/BOM + Makerspace login | • Refactor electronics fields into `plugins/electronics/` (including `locales/{en,de}.json`) and enable `ToolLoaderService` (`table` / `widget` / `python`) with stock-aware electronics calculators (voltage divider, LED series resistor, RC filter)<br>• **Fasteners plugin** (`plugins/fasteners/`) with fill-level buttons<br>• Vision-LLM photo capture + RBAC-checked (`dataset:contribute`) pre-annotated API sync to PartLens with offline retry queue<br>• ESP32 Pick-by-Light HTTP integration<br>• **Project & BOM management** (availability check & checkout)<br>• Enable `AUTH_MODE=local` (first-run setup, web login, RBAC checks, rate-limited kiosk PIN pad & auto-logout)<br>• Extend `/admin` with User, Kiosk PIN & RBAC Role management, Pick-by-Light defaults, PartLens export queue monitor, and Plugin Manager<br>• Annotated collection photos (`LocationType.COLLECTION` with interactive hover/click SVG bounding-box overlays) + selectable `preview_mode` (`footprint` / `crop` / `upload`)<br>• Multi-repo Part-DB footprint sync (`footprint_sources.json` + `custom/` drop-in folder), dark-mode footprint contrast fix, dynamic plugin inventory columns, Part-DB CSV/JSON export, and standalone PCB Inspector tool<br>• **LMWiki & Knowledge Base Core (Module I):** File-backed Markdown wiki under `/data/wiki/` (OKF YAML frontmatter + `[[slug]]` / `[[item:<id>]]` / `[[project:<id>]]` / `[[loc:<id>]]` wikilinks), `WikiIndexService` with SQLite FTS5 (`DocumentIndex`), Wiki sidebar & contextual item/project tabs, full-width Split/Semi-WYSIWYG Markdown editor with entity quick-inserters, `.md` drag-and-drop upload (YAML frontmatter parsing) & `.md` export, and static app guide indexing (`docs/user_guide_{en,de}.md`)<br>• **Customizable Workflow Dashboard & Plugin Widgets:** Modular widget grid on `GET /` (`User.dashboard_layout` JSON + `SystemSetting` fallback) defaulting to Workshop-Daily widgets (`quick_actions`, `restock_alerts`, `recent_stock`, `kpi_telemetry`) with a kiosk-safe "Customize Dashboard" mode and `DashboardWidgetLoaderService` supporting domain plugin widgets (`plugins/<domain>/widgets/<widget_id>/`) and user widgets (`/data/custom_widgets/<widget_id>/`)|
| **Phase 3: Filament, Literature & RFID Login** | Specialized scanner, API & badge hooks | • **Filament plugin** (weight tracking, EAN scanner, Web NFC / USB RFID for OpenSpool & Bambu Lab)<br>• Kiosk badge login via RFID/NFC UID + optional `AUTH_MODE=oidc`<br>• **Literature plugin** (ISBN scanner + OpenLibrary/Google Books API + lending status)<br>• BOM availability checker (KiCad, EasyEDA, CSV/XLSX import), KiCad v8/v9 HTTP Library API, Home Assistant MQTT/webhook events, official distributor APIs (Mouser/DigiKey/TME), and country/shop-filtered web price search for the Restock List<br>• Multi-tier `DatasheetProvider` chain (official DigiKey, Mouser, and LCSC/jlcsearch APIs with Alldatasheet.com fallback for legacy/obsolete parts), including local PDF download and caching under `/data/attachments/` for offline workbench access<br>• **Beaker Workshop Assistant & Full Knowledge Search (Module J):** Global "Ask Beaker" slide-over drawer + Workbench Tools tab powered by `AssistantService` (tool-calling across inventory, BOMs, Pick-by-Light, restock list, LMWiki draft creation, and `get_beaker_help`), SQLite FTS5 text extraction across cached datasheet PDFs (`/data/attachments/`) and `literature` e-books (`/data/literature/`), optional SearXNG `web_search` (`WEB_SEARCH_ENABLED=false` default), and optional external `/mcp` endpoint (`FastMCP`)|
| **Phase 4: Local PartLens Pipeline** | Cloud-free recognition in electronics module | • Load trained ONNX models from `mupplelabs/PartLens` as a standalone local inference provider in Beaker |
| **Phase 5: Advanced Stock & Component Intelligence** | Automated price/stock tracking, alerting, and component lifecycle prediction | • Extend existing distributor integrations (Mouser, DigiKey, TME, LCSC) with scheduled background price/stock polling, price-drop/restock alerts, and country-specific web price tracking for the Restock List<br>• Implement **BOM health scoring** and end-of-life (EOL) monitoring using distributor lifecycle metadata, alerting on components that are out-of-stock, NRND, or nearing obsolescence<br>• Add `last_used_date` to `ItemStock` and `StockTransaction` to track component usage frequency. Implement "Reorder" and "Low Stock" smart-buttons in the Item Detail view that automatically generate a draft Restock List entry based on the item's typical reorder quantity and recent usage patterns. |