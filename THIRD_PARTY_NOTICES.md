# Third-Party Notices & Attributions

BEAKER (`mupplelabs/beaker`) bundles the following open-source datasets and client libraries locally to support 100% offline operation on workshop servers and kiosk terminals:

## 1. Part-DB KiCad Footprint Lists & Footprint Images
* **Upstream Repositories:**
  * https://github.com/Part-DB/kicad-library-lists
  * https://github.com/Part-DB/kicad-footprint-images
* **Usage in BEAKER:** Standardized footprint identifiers (`index.json`) and footprint graphics (`images/`) under `plugins/electronics/data/footprints/` are derived from the upstream Part-DB / KiCad repositories via `scripts/sync_footprints.py` for offline footprint search and preview.
* **License:** Subject to the respective upstream licenses (CC-BY-SA / MIT / KiCad Library Exception).

## 2. Bundled Offline Frontend Libraries (`app/static/vendor/`)
* **HTMX (`htmx.min.js`):** https://htmx.org — Zero-Clause BSD License.
* **Alpine.js (`alpine.min.js`):** https://alpinejs.dev — MIT License.
* **html5-qrcode (`html5-qrcode.min.js`):** https://github.com/mebjas/html5-qrcode — Apache License 2.0.
