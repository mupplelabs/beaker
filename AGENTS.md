# AGENTS.md — Development Guidelines for BEAKER (`mupplelabs/beaker`)

This document defines mandatory engineering and workflow rules for AI coding agents (e.g., Antigravity) implementing `SPEC.md`.

---

## 1. Core Principles
1. **Strict Phase Discipline:** Implement only the currently requested phase from Section 9 of `SPEC.md`. Do **not** write code for Phase 2, 3, or 4 until Phase 1 is fully implemented and verified.
2. **Zero-Dependency on PartLens:** `PARTLENS_ENABLED=false` is the mandatory default. Beaker must have zero imports, database links, or runtime dependencies on `PartLens`. The optional API sync (`POST /api/v1/dataset/ingest-annotated`) must only execute asynchronously when `PARTLENS_ENABLED=true` and the active user holds the `dataset:contribute` permission.
3. **Offline-First Operation:** All frontend assets (HTMX, Alpine.js, `html5-qrcode`, icons) and the Part-DB footprint catalog (`plugins/electronics/data/footprints/`) must be bundled locally inside the repository/container. Do not use external CDN links in production templates.
4. **English-Only Codebase & Docs:** All code comments, commit messages, UI default strings (or i18n base keys), and Markdown documentation must be written in English.

---

## 2. Tech Stack & Architecture
* **Backend:** Python 3.11+, **FastAPI** (async), **SQLModel / SQLAlchemy (async)** + **Alembic**, **Pydantic v2**.
* **Database:** SQLite in WAL mode (`PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;`) as default (`./data/beaker.db` locally, `/data/beaker.db` in Docker). Encapsulate database access in a service/repository layer (`InventoryService`, `AuthService`, `ProjectService`, `RestockService`, `BackupService`) so PostgreSQL remains supported via `DATABASE_URL`.
* **Frontend:** Server-rendered **Jinja2 templates + HTMX + Alpine.js**. **No Node.js / npm / Vite / React / Vue build step.**
* **Cryptography & Security:** Hash passwords and kiosk PINs exclusively using **Argon2id** (`argon2-cffi` / `pwdlib`). All routes must use the FastAPI `get_current_user` dependency from Phase 1 onward (returning the default system admin when `AUTH_MODE=disabled`).
* **Local Development Runtime (macOS / No-Docker Fallback):** Do **not** assume Docker Desktop is installed or running on the local development machine. Always create and use a local Python virtual environment (`.venv`) to install dependencies (`pip install -r requirements.txt`), run Alembic migrations, execute `pytest`, and start the FastAPI server (`uvicorn app.main:app --reload`) using `./data/beaker.db`. Still generate clean `Dockerfile` and `docker-compose.yml` files for production deployment, but skip `docker compose` commands during local verification if the Docker daemon is unavailable.
* **Multimodal Capture First (Electronics MVP):** The primary component capture flow in Phase 1 MUST support image input via mobile camera (`<input type="file" accept="image/*" capture="environment">`), file upload, and live browser webcam snapshot (`getUserMedia`) alongside optional text input. Resize/compress captured images (max 1600px edge, JPEG) before sending to the Dual-Mode Vision-LLM service (`openai_compatible` / `gemini` / `anthropic`) and store confirmed images under `./data/uploads/` (`/data/uploads/` in Docker) linked to `Item.image_path`.

---

## 3. UI Design & Reuse from `mupplelabs/PartLens`
* **Visual Reference:** Before building templates, inspect the public repository `https://github.com/mupplelabs/PartLens` (`frontend/`).
* **Design Tokens:** Adapt the CSS variables, dark-mode color palette (anthracite / deep slate), monospace typography for technical values, and HUD/card aesthetics from PartLens (supplemented by an optional light-mode toggle).
* **Touch-First Kiosk UX:** All interactive kiosk controls (`+1`, `-1`, QR scan, fill-level buttons, PIN pad) must have a minimum touch target of `48x48px`.
* **Resistor Color-Code Widget:** Port the bidirectional 4-/5-band resistor color-code decoder (color bands ↔ resistance value + E-series alignment) from `mupplelabs/PartLens` as a pure client-side Alpine.js/SVG tool inside the electronics module in Phase 1.

---

## 4. Directory Structure

```text
beaker/
├── app/
│   ├── main.py                  # FastAPI app, lifespan (SQLite WAL, bootstrap)
│   ├── config.py                # Pydantic settings (.env)
│   ├── database.py              # Async engine, session, PRAGMA setup
│   ├── models/                  # SQLModel tables (User, Role, StorageLocation, Category, Item, ItemStock, StockTransaction, Project, ProjectBomItem, PartLensExportQueue)
│   ├── schemas/                 # Pydantic request/response & LLM structured output schemas
│   ├── services/                # Business logic (Inventory, Auth, LLM, QR, Backup, Restock, Hardware)
│   ├── routers/                 # HTML views (HTMX) & JSON API endpoints
│   ├── templates/               # Jinja2 templates & HTMX partials
│   └── static/                  # Local CSS, Alpine.js, HTMX, html5-qrcode
├── plugins/
│   └── electronics/             # manifest.yaml, schema.py, prompt.txt, tools/, data/footprints/
├── scripts/
│   └── sync_footprints.py       # Developer maintenance script for offline footprint catalog
├── alembic/                     # Database migrations
├── Dockerfile
├── docker-compose.yml
├── SPEC.md
├── AGENTS.md
└── THIRD_PARTY_NOTICES.md
```

---

## 5. Phase Completion Checklist
* Local Python `.venv` setup, Alembic migrations, and SQLite initialization (`./data/beaker.db`) run cleanly without errors.
* FastAPI application starts cleanly via Uvicorn and serves the Kiosk UI without missing static assets.
* `Dockerfile` and `docker-compose.yml` are present and valid for server deployment (verified via `docker compose` only if Docker is running locally).
* All core workflows of the active phase are verified via automated `pytest` tests.

---

## 6. Local UX Agent Skills & Task Modes (Token-Saving Policy)
Local skills under `.agents/skills/` are **NOT** to be invoked proactively on every edit.
* **`[FIX]` / Bugfix Mode (Default for small fixes):** Minimal-invasive fix only. Reproduce with a test, fix root cause, verify locally in `.venv`, and **skip all UX skills completely**.
* **`[FEAT]` / New Screen Mode:** Only invoke UX skills when designing a **brand-new page or multi-step workflow**, and limit execution to **at most 2 skills** (`ux-preflight` for new layouts, `ux-flows` for multi-step journeys, or `ux-fix` only when explicitly asked to polish UX).
* **Never** invoke `ux-figma-audit`, `ux-methods`, or `ux-justify` unless explicitly requested in the prompt.
* Do **not** commit `.agents/` to version control.