# Offline Footprint Catalog & Custom Drop-In Footprints

Beaker bundles electronic package and KiCad footprint graphics locally under `plugins/electronics/data/footprints/` so component autocomplete, capture review, and inventory badges operate **100% offline** with zero runtime CDN or GitHub requests.

---

## 1. Directory Layout

```text
plugins/electronics/data/footprints/
├── footprint_sources.json   # Multi-repository sync configuration
├── index.json               # Offline catalog index loaded by FootprintService
├── images/                  # Synced SVG / PNG drawings from upstream repositories
└── custom/                  # Drop-in folder for user / workshop custom footprints
```

---

## 2. Adding Custom Drop-In Footprints (`custom/`)

You can add proprietary module drawings, breakout boards, or custom KiCad footprints without running Git or modifying `index.json`:

1. Drop `.svg`, `.png`, or `.webp` files into `plugins/electronics/data/footprints/custom/`:
   * **Flat file:** `custom/ESP32_DevKitC_V4.svg` → indexed as `Custom:ESP32_DevKitC_V4`
   * **Library subfolder:** `custom/MyModules/Buck_MP1584.svg` → indexed as `MyModules:Buck_MP1584`
2. `FootprintService` discovers files in `custom/` automatically on startup (or when clicking **Reload Custom Tools** in `/admin`), giving custom footprints priority over upstream entries with the same ID.
3. Optionally persist custom entries into `index.json` offline without network access:
   ```bash
   .venv/bin/python scripts/sync_footprints.py --custom-only
   ```

---

## 3. Multi-Repository Upstream Sync (`footprint_sources.json`)

To ingest footprints from multiple Part-DB-formatted repositories (`footprints.txt` + `<Library>/<FootprintName>.svg|.png`), edit `plugins/electronics/data/footprints/footprint_sources.json`:

```json
{
  "version": "1.0",
  "custom_dir": "custom",
  "sources": [
    {
      "name": "partdb-kicad-official",
      "enabled": true,
      "priority": 10,
      "lists_repo": "https://github.com/Part-DB/kicad-library-lists.git",
      "images_repo": "https://github.com/Part-DB/kicad-footprint-images.git",
      "branch": "master"
    },
    {
      "name": "workshop-extra-footprints",
      "enabled": true,
      "priority": 5,
      "lists_dir": "/path/to/local/library-lists",
      "images_dir": "/path/to/local/footprint-images"
    }
  ]
}
```

* **Priority:** Lower numbers have higher precedence (`priority: 5` overrides `priority: 10`; `custom/` always has top precedence).
* **Local or Remote Sources:** Each source supports either Git URLs (`lists_repo` / `images_repo`) or local filesystem paths (`lists_dir` / `images_dir`). If a source provides images without a `footprints.txt`, entries are synthesized automatically from `<Library>/<FootprintName>.svg|.png`.
* **Run Full Sync:**
  ```bash
  .venv/bin/python scripts/sync_footprints.py
  ```

---

## 4. Dark-Mode Contrast Standard

Many KiCad / Part-DB IC footprint renders (`DIP-8`, `SOIC-8`, `TQFP-32`) use dark `#000000` / `#18181b` vector strokes on a transparent background. Beaker always renders footprint drawings inside high-contrast neutral preview containers (`--footprint-badge-bg`, `--footprint-badge-border`, `.item-thumb-footprint`, `.footprint-preview-badge`, `.drawer-thumb-72`) so dark-line IC packages remain legible across both **Deep Charcoal Dark** and **Clean Studio Light** themes.
