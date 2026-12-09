# BEAKER
**B**in, **E**quipment & **A**sset **K**iosk for **E**lectronics & **R**esources

A self-hosted, offline-first, modular workshop inventory and smart-shelf kiosk platform built for home labs, makerspaces, and hobby workshops.

<img width="1709" height="950" alt="image" src="https://github.com/user-attachments/assets/15310d2a-d132-4c82-b585-60d5fbe99653" />

## Ecosystem (`mupplelabs`)
- **[PartLens](https://github.com/mupplelabs/PartLens)**: Standalone AI dataset annotation & local computer-vision training studio.
- **BEAKER**: Operational workshop kiosk & inventory platform with zero runtime dependency on PartLens (`PARTLENS_ENABLED=false` by default).

## Phase 1 Features (Core & Electronics MVP)
- **SQLite WAL + Async SQLModel + Alembic**: Zero-config local SQLite database (`./data/beaker.db`) with seamless PostgreSQL support via `DATABASE_URL`.
- **PartLens-Inspired Kiosk UI**: Dark-mode-first workbench interface with optional Light-Mode toggle, `>= 48x48px` touch targets, and 100% locally bundled assets (HTMX, Alpine.js, `html5-qrcode`).
- **Bilingual (`en` & `de`)**: Instant server-side and client-side English/German switching plus localized AI output.
- **QR Bin Navigation & Thermal Label Printing**: Scan `BKR:LOC:<id>` or `BKR:ITEM:<id>` codes in-browser and print `62x29mm` QR labels via Print-CSS.
- **AI Text-LLM Capture & Split-Screen Review**: Dual-mode inference (`openai_compatible`, `gemini`, `anthropic`) with offline heuristic fallback, *"New Category"* confirmation, offline Part-DB/KiCad footprint catalog preview, and an interactive bidirectional 4-/5-band resistor color-code & E-series calculator.
- **Restock List, Online Backups & CSV Import**: Track low stock, export shopping lists, create consistent online SQLite + uploads `.zip` backups, and import spreadsheets with interactive column mapping.

## Local Quickstart (macOS / Linux without Docker)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` in your browser. Run tests with:

```bash
.venv/bin/pytest
```

## Docker Deployment

```bash
docker compose up -d --build
# Optional local HTTPS reverse proxy via Caddy (for LAN camera access):
docker compose --profile tls up -d --build
```
