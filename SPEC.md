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
  * When an AI prediction is confirmed or corrected in the *Human-in-the-Loop* review **and the active user holds the `dataset:contribute` permission**, Beaker sends the **pre-labeled payload** to `POST {PARTLENS_API_URL}/api/v1/dataset/ingest-annotated` (multipart upload: `image` + `annotations.json`).
  * PartLens skips its own auto-annotation pipeline (Stages 0–5) and queues the sample directly into its **Review Queue** (`ready_for_review`).
  * **Fault Tolerance & Offline Retry Queue:** The API call runs strictly asynchronously in the background (*fire-and-forget* with a 3s timeout). If PartLens is unreachable, the payload is buffered in a local `PartLensExportQueue` table and retried later without blocking Beaker's save operation.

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
* **Color Scheme & Themes:**
  * **Dark-Mode-First (Workbench & Kiosk friendly):** High-contrast dark surfaces (anthracite / deep slate) to reduce glare at the workbench, paired with an optional **Light-Mode toggle**.
  * **Semantic Accent Colors:** Primary accent aligned with PartLens; clear color coding for AI confidence, *"New category to be created"*, stock traffic lights (`FULL` / `MEDIUM` / `LOW` / `EMPTY`), and active Pick-by-Light LEDs.
* **Interaction & Layout Principles:**
  * **HUD & Kiosk Aesthetics:** Clean card grids, compact floating action bars (similar to PartLens's stage HUD), and split-screen review layouts.
  * **Touch-First Ergonomics:** Minimum `48x48px` touch targets for all primary actions (`+1` / `-1`, QR scanner trigger, fill-level buttons, LED trigger, language toggle, kiosk PIN pad).
  * **Typography:** Clean sans-serif UI font paired with a **monospace font** for technical values, component values, MPNs, weights, QR codes (`BKR:LOC:<id>`), and breadcrumb paths.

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

### 3.3 App-Shell, Desktop Master-Detail & Touch-Kiosk Layout
To support both high-density desktop inventory management and glove-/finger-friendly workbench kiosk terminals without maintaining two separate frontends, Beaker uses an **adaptive full-width App-Shell**:

* **Global Top Header (Full-Width):**
  * **Left:** `BEAKER` brand mark + active mode badge (`HOME-LAB MODE` when `AUTH_MODE=disabled`, or active user/role pill when authenticated).
  * **Center:** Global **Omni-Search** (`⌘K` / `/`) querying component names, MPNs/values, and location QR codes (`BKR:LOC:<id>`) simultaneously via HTMX live results (collapses into a search-overlay icon on `< 768px` mobile viewports).
  * **Right:** Primary `+ Capture` trigger, `Scan QR` modal trigger, `Workbench Tools` drawer trigger, Light/Dark theme toggle, `EN ↔ DE` locale switcher, and compact `/admin` settings gear icon (gated by RBAC permissions)[cite: 1].
* **Viewport-Driven Responsive & Kiosk Behavior:**
  * Instead of cluttering the top header with a manual mode toggle, Beaker adapts automatically to the device viewport (`< 768px` Smartphone Bottom-Bar & Card-Stacks, `768px–1024px` Tablet Touch layout, `> 1024px` Desktop Master-Detail).
  * For dedicated large-screen workbench terminals (`> 1024px`), **Touch-Kiosk Mode** can be forced globally via `/admin` (*Kiosk & Labels* settings, backed by `SystemSetting`) or per terminal bookmark via `?kiosk=1`[cite: 5].
* **Collapsible Left Navigation Sidebar (Desktop Default, Hidden in Touch-Kiosk Mode):**
  * Houses primary workspace views (`Dashboard`, `Inventory` with domain sub-filters for *Electronics* and Phase 2/3 domain badges for *Filaments*, *Fasteners*, and *Literature*, `Storage Locations`, `Projects & BOMs`, and `Restock List` with live alert counter badge).
  * Automatically collapses in **Touch-Kiosk Mode** (or screens `< 1024px`), replacing the sidebar with a large touch-friendly navigation bar and enforcing `>= 48x48px` touch targets across all action controls.
* **Dashboard (`GET /`) & Split-Screen Capture (`/items/capture`):**
  * The root dashboard presents 4 compact KPI summary cards (`Tracked Parts`, `Storage Bins`, `Restock Alerts`, `Offline Footprints`) above a **50/50 split workspace**: multimodal capture (`Photo / Camera / Webcam` + `Text / MPN`) on the left and live/low-stock items with direct `-1` / `+1` HTMX stock adjustment buttons on the right.
  * `/items/capture` uses a dedicated **50/50 Split-Screen** (capture input & image preview on the left; Human-in-the-Loop review form on the right visible without vertical scrolling).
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
| **`guest` (Kiosk Base)** | Visitors / unauthenticated kiosk terminal | Search, QR scan, view locations & stock, optional Pick-by-Light LED trigger (`item:read`, `hardware:trigger`). No stock mutations, no admin access, no PartLens export[cite: 2]. |
| **`member` (Member)** | Regular makerspace members | Adjust stock (`+1` / `-1`, fill levels), store new items, borrow books/tools, use project BOMs (`stock:adjust`, `item:create`, `item:lend`, `project:use`)[cite: 2]. No `dataset:contribute` by default[cite: 2]. |
| **`maintainer` (Area Lead)** | Electronics / 3D-printing leads | Manage locations & categories, approve new AI-suggested categories, manage restock orders, configure LED mappings (`hardware:configure`), and **submit verified training data to PartLens** while viewing their own export queue (`location:manage`, `ai:approve_category`, `restock:manage`, `hardware:configure`, `dataset:contribute`)[cite: 2]. |
| **`admin` (Administrator)** | Board / IT admins | Full access including user, PIN/RFID, and role management (`user:manage`, `role:manage`), backups/imports, and system, LLM, and plugin configuration (`system:admin`, `dataset:contribute`)[cite: 2]. |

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
4. **`Category` (Category Tree):**
   * `id`, `parent_id`, `name`, `plugin_type` (optional domain filter).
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

### 5.3 Projects, BOMs & Export Queue
8. **`Project` & `ProjectBomItem`:**
   * `Project`: `id`, `name`, `description`, `owner_user_id` (FK `User`), `status` (`planning`, `active`, `completed`), `created_at`.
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
  * **Smartphone Camera & File Upload:** Touch-friendly capture control (`<input type="file" accept="image/*" capture="environment">`) launching the rear camera directly on mobile devices or opening the file picker on desktop[cite: 2].
  * **Live Webcam Snapshot:** In-browser camera stream (`getUserMedia`) with a one-tap snapshot trigger, optimized for stationary workbench kiosk terminals.
  * **Complementary Text Input:** Optional text/MPN prompt field (usable standalone or as additional context alongside the captured photo).
* **Split-Screen Review Screen:** Every AI-assisted capture (vision analysis or text suggestion) stops in a **Review Screen** before saving (left: captured photo/input, which is stored as `Item.image_path` upon confirmation; right: editable metadata form)[cite: 2, 5].
* **Category Approval:** Newly suggested categories are highlighted as *"New Category"* and created in the database only upon confirmation (requires `ai:approve_category`)[cite: 2].
* **Role-Based PartLens Export:** Shown only if `PARTLENS_ENABLED=true` **and** the active user holds `dataset:contribute` (checked by default when `AUTH_MODE=disabled`)[cite: 2]. On save, the verified photo and structured annotation are asynchronously posted (with local `PartLensExportQueue` retry fallback) to `POST {PARTLENS_API_URL}/api/v1/dataset/ingest-annotated`[cite: 2].
* **Asynchronous Background AI Jobs:** Capture analysis runs as a cancellable background task (`job_id`) with live progress updates, UI action locking while running, and persistence across view navigation. Token usage is recorded in `AiUsageLog`.
* **Ergonomic Multi-Part Review:** Features a sticky bottom action bar (*Save Selected / Cancel*) to eliminate scrolling on long component lists and one-click per-item removal buttons.

### Module D: Hardware Integration (Pick-by-Light Smart Shelves)
* `LocationHardwareService` communicates asynchronously via HTTP GET/REST (or MQTT) with ESP32/ESP8266 NeoPixel controllers on the local network (`http://<esp-ip>/?b=<box_nr>` or LED index mapping) when locating an item, checking out a project BOM, and turning off (`?b=0`) upon closing the detail view.

### Module E: Restock / Shopping List
* Dedicated view listing all items where `total_quantity <= min_quantity` or `fill_level in (LOW, EMPTY)`.
* Supports status transitions (`NEEDED` → `ORDERED` with order note to prevent duplicate orders), CSV export, and a *"Receive Stock"* action that increments inventory and resets status to `OK`.

### Module F: Project & BOM Management
* Create projects and assign required components (`ProjectBomItem`).
* **Availability Check:** Traffic-light status per BOM (green = in stock, yellow/red = shortage with 1-click addition to the Restock List).
* **Project Checkout:** 1-click deduction of all available BOM items (with optional Pick-by-Light illumination of all relevant bins).

### Module G: Backup, Restore & Data Portability (CSV / JSON)
* **One-Click & Scheduled Backup:** Consistent SQLite online backup (`sqlite3.Connection.backup()`) + ZIP archive of `uploads/` (accessible via admin UI and optional daily background task to `/data/backups/`).
* **CSV/JSON Import & Export:** Spreadsheet import with column-mapping preview for migrating existing Excel/Google Sheets or Part-DB inventories, plus full inventory export.

### Module H: Admin & Configuration Dialog (`/admin`)
* **Modular, RBAC-Driven Navigation:** The `/admin` route (and settings dialog) dynamically renders tabs based on the active user's permissions. When `AUTH_MODE=disabled`, the default `system` admin has full access to all Phase 1 tabs[cite: 2].
* **Tabbed Configuration Scope by Role & Phase:**
  1. **Master Data & Catalogs (`location:manage`, `ai:approve_category` — Phase 1):**
     * Rename, reorganize, or merge duplicate categories created via AI suggestions.
     * Read-only status overview of the offline footprint catalog (`plugins/electronics/data/footprints/`, count of loaded SVGs)[cite: 2].
  2. **Kiosk, Labels & AI Provider (`system:admin` — Phase 1):**
     * **LLM Configuration:** Select `openai_compatible` (LM Studio / Ollama), `gemini`, or `anthropic`, configure `LLM_BASE_URL`, `LLM_MODEL`, and masked `LLM_API_KEY`, plus a **"Test Connection"** button (executes a minimal structured-output health check).
     * **Kiosk & Label Printing:** Configure default label size (e.g., `62x29mm` Brother QL vs. `A4` sheet), default UI theme (`dark` / `light`), default locale (`en` / `de`), a **"Force Touch-Kiosk Mode on Desktop"** toggle (stored in `SystemSetting` to lock large-screen workbench terminals `> 1024px` into Touch-Kiosk layout; overridable per terminal via `?kiosk=1`), and read-only system status (`AUTH_MODE`, `DATABASE_URL`)[cite: 6].
  3. **Backup, Restore & Import/Export (`system:admin` — Phase 1):**
     * One-click download of a consistent SQLite online backup + `uploads/` ZIP archive, plus a list of existing snapshots in `/data/backups/`[cite: 2].
     * CSV/JSON import wizard (with column-mapping preview) and full inventory export[cite: 2].
  4. **Hardware & Pick-by-Light (`hardware:configure` — Phase 2):**
     * Global ESP32/MQTT defaults, standard LED highlight color, auto-off timeout, and a **"Test / Turn Off All LEDs"** action[cite: 2].
  5. **PartLens Sync & Export Queue (`dataset:contribute` / `system:admin` — Phase 2):**
     * `PARTLENS_ENABLED` toggle, `PARTLENS_API_URL`, masked `PARTLENS_API_KEY` + connection test[cite: 2].
     * Monitor `PartLensExportQueue` (`pending` / `sent` / `failed` counts) with a **"Retry Failed Exports"** trigger (`maintainer` sees own contributions; `admin` sees all)[cite: 2].
  6. **Users, Roles & Plugins (`user:manage`, `role:manage`, `system:admin` — Phases 2–4):**
     * *Phase 2:* Create/deactivate users, set/reset passwords and 4-to-6-digit Kiosk PINs, edit roles, granular `Role.permissions`, and `allowed_plugin_types`, and enable/disable domain plugins[cite: 2].
     * *Phase 3:* RFID/NFC badge enrollment mode (`User.rfid_uid`), OIDC group-to-role mapping, and API keys/rate limits for ISBN/filament external lookups[cite: 2].
     * *Phase 4:* Manage local PartLens `.onnx` model files, confidence thresholds, and vision-LLM fallback rules[cite: 2].

---

## 7. Binding API & Schema Contracts

### 7.1 LLM Structured Output Schema (Pydantic Contract)
Every AI inference call (text or vision) receives `target_language` (`"en"` or `"de"`) and must validate against this schema:
```json
{
  "suggested_name": "ESP32-WROOM-32D",
  "description": "Wi-Fi + Bluetooth + BLE MCU module, 4MB Flash",
  "category_path": ["Electronics", "Microcontrollers", "ESP32"],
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

### 7.2 PartLens Pre-Annotated Ingest Payload (`POST {PARTLENS_API_URL}/api/v1/dataset/ingest-annotated`)
Multipart request (`Authorization: Bearer {PARTLENS_API_KEY}`) containing `image` and `annotations.json`:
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

---

## 8. Domain Modules & Plugin Architecture
Plugins reside declaratively under `plugins/<module_name>/` (`manifest.yaml`, `schema.py`, `prompt.txt`, optional `hooks.py`, `tools/`, and `locales/{en,de}.json`):

1. **Electronics (`electronics` — Phase 1 & 2):**
   * *Phase 1 (Multimodal Vision-LLM + Text Fallback):* Photo of one or more components (via smartphone camera, file upload, or live webcam snapshot) and/or text input → Dual-Mode Vision-LLM extracts markings (OCR), package/footprint (`0805`, `TO-220`, `DIP-14`, `ESP32-WROOM-32D`), technical values, and suggests an existing or new category path (Contract 7.1)[cite: 2, 8]. The captured photo is saved directly to `Item.image_path` upon confirmation[cite: 2].
   * *Phase 2 (Plugin Extraction & Optical Helpers):* Refactor into `plugins/electronics/`, add automated optical camera detection of resistor color bands, and add stock-aware electronics calculators (voltage divider, LED series resistor, RC filter) suggesting matching in-stock E-series components[cite: 2, 4].
   * *Phase 4 (Local PartLens Pipeline):* Load trained local `.onnx` models from `mupplelabs/PartLens` as a standalone inference provider in Beaker[cite: 2].
   * *Attributes:* `footprint`, `manufacturer`, `mpn`, `package`, `voltage`, `value`, `datasheet_url`[cite: 2].
   * *Offline Footprint Catalog & Workbench Tools:* Bundled locally under `plugins/electronics/data/footprints/` (`index.json` + SVG drawings) derived from `Part-DB/kicad-library-lists` and `Part-DB/kicad-footprint-images` (attributed in `THIRD_PARTY_NOTICES.md`, maintained via `scripts/sync_footprints.py`) with autocomplete + live SVG preview, plus the interactive bidirectional 4-/5-band **Resistor Color-Code Calculator** (ported from `mupplelabs/PartLens`)[cite: 2].
   * *Board-Level Capture Rule:* When scanning complete development boards (e.g., ESP32 DevKit, Arduino Nano), the default inventory capture prompt registers the whole board as a single item rather than decomposing onboard SMD passives/regulators; deep PCB sub-component inspection is deferred to a dedicated standalone plugin tool in Phase 2.
   * *Extensible Multi-Repo Footprint Catalog:* `scripts/sync_footprints.py` ingests multiple Part-DB-formatted repositories (`footprints.txt` + `<Library>/<FootprintName>.png|.svg`) configured via `footprint_sources.json` alongside a local `plugins/electronics/data/footprints/custom/` drop-in folder (documented in `docs/FOOTPRINTS.md`).
2. **Filaments (`filament` — Phase 3):** Remaining weight in grams (`gross - tare`), EAN/QR barcode lookup, Web NFC / USB RFID reader (**OpenSpool**, **OpenPrintTag**, **Bambu Lab** MIFARE UID/data). Attributes: `material`, `color_name`, `color_hex`, `diameter`, `tare_weight_g`, `temp_nozzle`, `temp_bed`.
3. **Hardware & Fasteners (`fasteners` — Phase 2):** Photo extraction of head type, drive, standard (`DIN 912`), thread (`M3`), length (`12mm`), material (`A2`) + fill-level quick buttons (`FULL`, `MEDIUM`, `LOW`, `EMPTY`).
4. **Literature & Docs (`literature` — Phase 3):** ISBN barcode scan (`EAN-13`) → OpenLibrary / Google Books API + user lending status (`lent_to_user_id`).

---

# 9. Development Roadmap

| Phase | Milestone | Deliverables & Scope |
| :--- | :--- | :--- |
| **Phase 1: Core & Electronics MVP** | Running Docker container (with optional Caddy HTTPS), SQLite WAL, PartLens-inspired kiosk UI, Auth-ready + Multi-Location schema, QR scanner, and **multimodal Vision-LLM capture** | • FastAPI + SQLModel + Alembic setup (`User`, `Role`, `StorageLocation`, `Category`, `Item`, `ItemStock`, `StockTransaction`, `PartLensExportQueue`, `SystemSetting`)[cite: 2, 3]<br>• `get_current_user` dependency with `AUTH_MODE=disabled` zero-friction default[cite: 2]<br>• UI tokens & dark-mode theme adapted from `mupplelabs/PartLens` (`frontend/`) + i18n (`en` / `de`)[cite: 1, 2]<br>• In-browser QR scanner (`BKR:LOC:<id>`) + Location Dashboard (`+/-` stock)[cite: 2]<br>• QR generator & Print-CSS label printing[cite: 2]<br>• **Multimodal Electronics capture** via **smartphone camera (`capture="environment"`), photo upload, live webcam snapshot, or text input → Dual-Mode Vision-LLM (Contract 7.1) + Split-Screen Review** (saving photo to `Item.image_path` & optional `PARTLENS_ENABLED` async sync) + offline Part-DB footprint autocomplete + interactive resistor color-code calculator[cite: 2, 8]<br>• Admin & Configuration Dialog (`/admin`) + Restock List + SQLite/ZIP backup & CSV import[cite: 2, 3]<br>• Full-width adaptive App-Shell (`base.html`) with global HTMX Omni-Search, collapsible domain sidebar + Touch-Kiosk toggle, 50/50 Capture/Review split-screen, Master-Detail Location/Inventory views, right-hand Item Detail Drawer, and slide-over `Workbench Tools` drawer (housing the bidirectional Resistor Color-Code Calculator)<br>• Full CRUD for `StorageLocation` and existing `Items`; cancellable background AI capture jobs (with progress indicator, UI lock during execution, and `AiUsageLog` token telemetry); sticky review action bar + quick item deselect; board-level dev-board prompt rule; and strict per-item-class inventory tabs with `class:`/`type:`/`loc:` Omni-Search filters |
| **Phase 2: Plugin Engine, Hardware, Projects & RBAC** | Modular plugin loading + Pick-by-Light + Vision-LLM + Projects/BOM + Makerspace login | • Refactor electronics fields into `plugins/electronics/` (including `locales/{en,de}.json`)<br>• **Fasteners plugin** (`plugins/fasteners/`) with fill-level buttons<br>• Vision-LLM photo capture + RBAC-checked (`dataset:contribute`) pre-annotated API sync to PartLens with offline retry queue<br>• ESP32 Pick-by-Light HTTP integration<br>• **Project & BOM management** (availability check & checkout)<br>• Enable `AUTH_MODE=local` (first-run setup, web login, RBAC checks, rate-limited kiosk PIN pad & auto-logout)<br>• Extend /admin with User, Kiosk PIN & RBAC Role management, Pick-by-Light defaults, PartLens export queue monitor, and Plugin Manager<br>• Annotated collection photos (`LocationType.COLLECTION` with interactive hover/click SVG bounding-box overlays) + selectable `preview_mode` (`footprint` / `crop` / `upload`)<br>• Multi-repo Part-DB footprint sync (`footprint_sources.json` + `custom/` drop-in folder), dark-mode footprint contrast fix, dynamic plugin inventory columns, Part-DB CSV/JSON export, and standalone PCB Inspector tool |
| **Phase 3: Filament, Literature & RFID Login** | Specialized scanner, API & badge hooks | • **Filament plugin** (weight tracking, EAN scanner, Web NFC / USB RFID for OpenSpool & Bambu Lab)<br>• Kiosk badge login via RFID/NFC UID + optional `AUTH_MODE=oidc`<br>• **Literature plugin** (ISBN scanner + OpenLibrary/Google Books API + lending status)<br>• BOM availability checker (KiCad, EasyEDA, CSV/XLSX import), KiCad v8/v9 HTTP Library API, Home Assistant MQTT/webhook events, official distributor APIs (Mouser/DigiKey/TME), and country/shop-filtered web price search for the Restock List |
| **Phase 4: Local PartLens Pipeline** | Cloud-free recognition in electronics module | • Load trained ONNX models from `mupplelabs/PartLens` as a standalone local inference provider in Beaker |