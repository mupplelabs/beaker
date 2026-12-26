---
id: user_guide_en
title: BEAKER Workshop User Guide
type: guide
tags:
  - help
  - guide
  - kiosk
  - inventory
  - wiki
updated_at: "2026-12-15T20:00:00+00:00"
---

# BEAKER Workshop User Guide

Welcome to **BEAKER**, your offline-first workshop inventory, smart-shelf Pick-by-Light kiosk, and LMWiki knowledge base.

## 1. Workflow Dashboard & Customization

The root dashboard (`GET /`) provides an overview of daily workshop operations:

- **Quick Search & Kiosk Actions:** Search part names, MPNs, or scan `BKR:LOC:<id>` QR codes directly.
- **Restock Alerts:** See parts at or below `min_quantity` (or `LOW` / `EMPTY` fill levels) and trigger Pick-by-Light shelf LEDs.
- **Recent Activity & Quick Stock:** Adjust stock with touch-safe `-1` / `+1` buttons.
- **Customize Dashboard:** Click **Customize Dashboard** to show/hide widgets, change order (`↑` / `↓`), switch column width (`half` / `full`), or apply presets (*Workshop Daily* vs. *Intake / Kiosk*). Normal operation stays locked to prevent accidental touches on kiosk screens.

## 2. Multimodal Capture & Inventory

1. Open **Capture** (`+` camera icon) to photograph components, upload an image, or enter text specs.
2. Review extracted MPNs, packages, footprints, and bounding boxes in the 50/50 Inspector.
3. Browse **Inventory** by domain tab (*Electronics*, *Fasteners*) or use **Omni-Search** (`⌘K` / `/`) with filter prefixes such as `class:ic`, `type:fasteners`, or `loc:12`.

## 3. Storage Locations, QR Labels & Pick-by-Light

- Organize racks, drawers, and bins hierarchically under **Storage Locations**.
- Print QR labels (`BKR:LOC:<id>` and `BKR:ITEM:<id>`) formatted for 62×29 mm continuous labels or A4 sheets.
- Trigger ESP32 WLED / HTTP **Pick-by-Light** indicators from any bin, item drawer, BOM, or wiki entity card.

## 4. Projects & BOM Availability

- Create **Projects** with private or public visibility and add components to the **Bill of Materials (BOM)**.
- Check live stock availability, illuminate all BOM bins at once, flag missing items for restock, or check out parts.

## 5. LMWiki & Workshop Notes

- Store circuit notes, calibration guides, and repair logs as portable `.md` files with OKF YAML frontmatter under `./data/wiki/*.md`.
- Link wiki pages with `[[slug]]` and reference live workshop entities via `[[item:1]]`, `[[project:1]]`, and `[[loc:1]]`.
- Import existing `.md` files via drag-and-drop and export any note with 1 click.

```yaml
---
title: NE555 Master Clock Calibration
type: circuit_note
tags: [timer, analog]
---
Built with [[item:1|NE555P]] from [[loc:1]] for [[project:1]].
```

## 6. Custom Plugins, Tools & Widgets

Extend BEAKER with your own inventory domains, Workbench Tools, and Dashboard Widgets. See the [[plugin_dev_en|Custom Plugins, Tools & Widgets Developer Guide]] (`docs/plugin_dev_en.md`).
