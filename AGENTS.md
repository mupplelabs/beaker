# AGENTS.md — Development Guidelines for BEAKER (`mupplelabs/beaker`)

Mandatory engineering and workflow rules for AI coding agents implementing `SPEC.md`.

---

## 1. Core Principles & Token Efficiency (CRITICAL)
1. **Strict Phase Discipline:** Implement **only** the requested phase from Section 9 of `SPEC.md`. Never write code for Phase 2, 3, or 4 during Phase 1.
2. **Targeted Context & File Reads:**
   * **Never read `SPEC.md` in full.** Skip `SPEC.md` completely on `[FIX]` tasks; on `[FEAT]` tasks, read only the specific section referenced in the prompt via `grep` or line range.
   * **Never dump large files** (`app/main.py`, large templates, `SPEC.md`) completely into context—use `grep` or targeted line ranges.
   * **Do NOT fetch `mupplelabs/PartLens` from GitHub**—all design tokens, CSS variables, and the Resistor Color-Code Calculator are already implemented locally in `app/static/` and `app/templates/`.
3. **Targeted Test Runs:** Run only the affected test file (`pytest tests/test_<module>.py`) during iteration; run the full `pytest` suite **only once** right before committing.
4. **Concise Output:** Keep agent responses and status summaries under 5 short bullet points. Never paste large code blocks or file contents into chat replies.
5. **Zero-Dependency on PartLens:** `PARTLENS_ENABLED=false` is default. Zero imports or runtime dependencies on `PartLens`. Async export (`POST /api/dataset/sample`, JSON `SaveSampleRequest` tagged `needs-review`) runs only when `PARTLENS_ENABLED=true` and user holds `dataset:contribute`.
6. **Offline-First & English-Only:** Bundle all frontend assets (HTMX, Alpine.js, `html5-qrcode`) and footprints (`plugins/electronics/data/footprints/`) locally (no CDNs). Write all code, comments, commits, and docs in English.

---

## 2. Tech Stack & Local Runtime (macOS / No-Docker)
* **Stack:** Python 3.11+, async **FastAPI**, async **SQLModel / SQLAlchemy** + **Alembic**, **Pydantic v2**, SQLite WAL (`./data/beaker.db`).
* **Frontend:** Server-rendered **Jinja2 + HTMX + Alpine.js**. **No Node.js / npm / Vite / React / Vue.**
* **Security:** Hash passwords & kiosk PINs with **Argon2id**. All routes use `get_current_user` (returns default admin when `AUTH_MODE=disabled`).
* **Multimodal Capture (Electronics MVP):** Support mobile camera (`capture="environment"`), file upload, and live webcam (`getUserMedia`) + optional text; compress images (max 1600px JPEG) before Vision-LLM (`openai_compatible` / `gemini` / `anthropic`) and save confirmed files under `./data/uploads/` (`Item.image_path`).
* **Local Execution (`.venv`):** Do **not** run `docker` / `docker compose` commands locally. Always use `.venv` (`pip`, `alembic`, `pytest`, `uvicorn app.main:app --reload`) against `./data/beaker.db`, while keeping `Dockerfile` and `docker-compose.yml` valid for deployment.

---

## 3. UI & Kiosk Standards
* **Adaptive App-Shell:** Maintain the full-width top bar, collapsible domain sidebar, Desktop/Touch-Kiosk toggle (`>= 48x48px` touch targets in kiosk mode), and slide-over drawers (`Item Detail`, `Workbench Tools`).
* **Dark-Mode Footprints:** Render dark-line footprint SVGs/PNGs on high-contrast light/neutral preview badges.
* **4-Tier Typography Scale (`1rem = 16px`):** Use only the four standard tiers in `app/static/css/beaker.css` (no arbitrary inline `font-size` overrides or Tailwind utility classes):
  * `1.25rem` (`20px`, `font-weight: 600`): Page titles (`h1`).
  * `0.8125rem` (`13px`): Subtitles, tabs, buttons, inputs, selects, and textareas.
  * `0.6875rem` (`11px`, `uppercase`, `letter-spacing: 0.04em`): Table headers (`th`) and form field labels.
  * `0.875rem` (`14px`, `font-weight: 500`, `font-mono` for numbers): Primary row/item titles and numeric table values.
  * `0.75rem` (`12px`): Secondary `·`-separated meta lines, descriptions, and inline status indicators.
* **Calm Rows & Inline Status (No Badge Walls):** Avoid bordered/colored pill clusters next to titles or in status columns. Combine secondary metadata into a single truncated `·`-separated line (`var(--text-muted)`), use `.inv-status-inline` (`● Status`) for status/availability indicators, keep desktop table rows compact (~`54–56px`), and keep row action controls on a single non-wrapping line (`flex-wrap: nowrap`).

---

## 4. Directory Structure

```text
beaker/
├── app/
│   ├── main.py                  # FastAPI lifespan (SQLite WAL, bootstrap)
│   ├── config.py                # Pydantic settings (.env)
│   ├── database.py              # Async engine, session, PRAGMAs
│   ├── models/                  # User, Role, StorageLocation, Category, Item, ItemStock, StockTransaction, Project, ProjectBomItem, PartLensExportQueue, SystemSetting, AiUsageLog
│   ├── schemas/                 # Pydantic API & LLM structured output schemas
│   ├── services/                # Inventory, Auth, LLM, QR, Backup, Restock, Hardware, Settings
│   ├── routers/                 # HTML views (HTMX) & JSON API endpoints
│   ├── templates/               # Jinja2 templates & HTMX partials
│   └── static/                  # Local CSS, Alpine.js, HTMX, html5-qrcode
├── plugins/electronics/         # manifest.yaml, schema.py, prompt.txt, tools/, data/footprints/
├── scripts/sync_footprints.py   # Offline footprint sync script
├── alembic/                     # DB migrations
├── tests/                       # Pytest test suite
├── Dockerfile
├── docker-compose.yml
├── SPEC.md
└── AGENTS.md
```

---

## 5. Task Modes & Skill Policy (Strict Token Cap)
Local skills under `.agents/skills/` are **NOT** to be invoked proactively.
* **`[FIX]` Mode (Default for bugfixes):** Minimal-invasive fix only. Reproduce with 1 targeted test, fix root cause, verify in `.venv`, and **skip all UX skills and `SPEC.md` reads completely**.
* **`[FEAT]` Mode (New screens/workflows only):** Do **not** invoke `ux-preflight`, `ux-flows`, or `ux-fix` automatically—only run them when explicitly requested in the prompt.
* **Never** invoke `ux-figma-audit`, `ux-methods`, or `ux-justify` unless explicitly asked. Do **not** commit `.agents/`.