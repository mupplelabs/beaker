---
id: plugin_dev_en
title: "Custom Plugins, Tools & Widgets Developer Guide"
type: guide
tags:
  - help
  - developer
  - plugins
  - tools
  - widgets
  - guide
updated_at: "2026-12-27T01:20:00+00:00"
---

# Custom Plugins, Tools & Widgets Developer Guide

BEAKER supports three modular extension mechanisms that let you add new inventory domains, workbench calculators/reference tables, and dashboard cards without modifying core application code:

1. **Custom Domain Plugins** (`data/custom_plugins/<domain>/`) — Define new inventory domains (attributes, categories, views, capture modes, quick filters, HTTP JSON lookups, and AI extraction prompts).
2. **Custom Workbench Tools** (`data/custom_tools/<tool_id>/`) — Add reference tables (`table`), interactive client-side calculators (`widget`), or stock-aware server-side tools (`python`) to the Workbench Tools drawer.
3. **Custom Dashboard Widgets** (`data/custom_widgets/<widget_id>/`) — Add custom KPI/status cards (`card.html` + optional `provider.py`) to the root dashboard (`GET /`).

> [!NOTE]
> Built-in domain plugins live under `plugins/<domain>/` and can bundle `tools/` and `widgets/` inside their own directory. User-installed custom extensions live under `<DATA_DIR>/custom_plugins/`, `<DATA_DIR>/custom_tools/`, and `<DATA_DIR>/custom_widgets/` (by default `./data/custom_*`).

---

## 1. Custom Domain Plugins

### 1.1 Directory Layout

Create a folder under `data/custom_plugins/<domain>/` (or start from the minimal example in `docs/examples/custom_plugins/hello_world/`):

```text
data/custom_plugins/<domain>/
├── manifest.yaml       # Required: domain metadata, views, attributes, tracking, lookup
├── categories.yaml     # Optional: hierarchical category tree (recommended)
├── prompt.txt          # Optional: Vision/Text LLM extraction prompt
├── locales/            # Optional: i18n translations
│   ├── en.json
│   └── de.json
├── badges/             # Optional: custom SVG/PNG badge assets
├── templates/          # Optional: custom Jinja2 template overrides/partials
└── lookup.py           # Optional: Python lookup provider (requires ALLOW_PLUGIN_LOOKUP_SCRIPTS=true)
```

- **Domain slug rules:** `name` in `manifest.yaml` (or the folder name) must match `^[a-z][a-z0-9_-]{0,63}$`.
- **Reserved built-in domains:** `electronics`, `fasteners`, `filament`, and `literature` cannot be overwritten by custom plugins.

---

### 1.2 `manifest.yaml` Reference

#### Core Metadata
```yaml
name: lab_chemicals
version: "0.1.0"
display_name: Lab Chemicals
display_name_key: plugins.lab_chemicals.display_name
description: Reagents, solvents, and safety-classified lab consumables.
description_key: plugins.lab_chemicals.description
icon: flask-conical          # Lucide icon name (resolved via icon_service)
default_unit: ml
prompt_file: prompt.txt
categories_file: categories.yaml
```

#### Views (`views`)
Controls which inventory views are available and how cards/tables render attributes:
```yaml
views:
  enabled: [list, grid, shelf]   # Allowed: list, grid, shelf (default: [list])
  default: grid                  # Must be in enabled
  card:
    subtitle: formula            # Attribute key shown as card subtitle
    badges: [hazard_class, grade]
    cover_aspect: landscape      # landscape | portrait | square
  table:
    swatch_attr: color_hex       # Optional color swatch column attribute
    swatch_size: md              # sm | md | lg
    subline_attrs: [cas_number]  # Extra attributes shown below item name
```

#### Row Actions (`actions` & `list_view`)
```yaml
actions:
  item_row: [stock_adjust, detail, qr]   # Also supports: rating
list_view:
  inline_actions: [stock_adjust]         # Actions rendered inline in compact list rows (e.g. [lending, rating])
```

#### Stock Tracking (`tracking`)
```yaml
tracking:
  mode: capacity                 # count (default) | fill_level | capacity
  capacity_attr: capacity_ml     # Used in capacity mode
  remaining_attr: remaining_ml   # Used in capacity mode
  consume_steps: [5, 25, 100]    # Quick-consume buttons
  unit: ml
```

#### Capabilities (`capabilities`)
```yaml
capabilities:
  lending: false                 # Enable check-out / return workflow
  rating: false                  # Enable 1..N star ratings (or { enabled: true, max: 5 })
  rating_max: 5                  # 1..10
  pick_by_light: true            # Enable WLED/HTTP shelf LED triggers (default: true)
```

#### Capture & Lookup (`capture`, `lookup`)
```yaml
capture:
  modes: [barcode, photo, text, manual]   # Default: [photo, text, manual]
  default: photo
  barcode_target: cas_number              # Attribute key filled by barcode scanner

lookup:
  provider: lab_chemicals_http            # Built-in: datasheet | isbn | filament_ean, or custom
  target: form                            # form | review
  input_label: "CAS Number"
  input_label_key: plugins.lab_chemicals.capture.cas_label
  placeholder: "67-64-1"
  auto_on_barcode: true
  http_json:                              # No-code declarative HTTP JSON lookup
    url: "https://example.org/api/chem/{query}"
    headers:
      Accept: "application/json"
    timeout_s: 8.0                        # Clamped to 1.0..30.0
    result_path: "data.compound"          # Dot-path into JSON response
    mapping:
      name: "iupac_name"
      attributes.formula: "molecular_formula"
```

> [!TIP]
> If you need custom Python scraping or multi-step API logic in `lookup.py`, implement `register_lookup_providers(registry)`, `get_provider()`, or `PROVIDER` in `lookup.py` and set `ALLOW_PLUGIN_LOOKUP_SCRIPTS=true` in `.env`.

#### Attributes (`attributes`)
Supported attribute `type` values: `string`, `number`, `boolean`, `enum`, `color`, `url`, `multiline`, `footprint`, `rating`.

```yaml
attributes:
  - key: formula
    type: string
    label_key: plugins.lab_chemicals.attributes.formula
    example: "C3H6O"
    placeholder: "C3H6O"
    show_in_table: true
    required: true
  - key: hazard_class
    type: enum
    options: ["None", "Flammable", "Corrosive", "Irritant"]
    show_in_table: true
    inline_edit: true
    table_column: true
  - key: capacity_ml
    type: number
    unit: "ml"
    example: "500"
    searchable: false                    # Exclude from full-text search (default: true)
    normalizers: [strip_hyphens]         # Optional: strip_hyphens | compact_whitespace
```

#### Quick Filters (`quick_filters`)
Filter pills rendered above the inventory list:
```yaml
quick_filters:
  all_label_key: inventory.class_all
  label: "Filter"
  dynamic_attribute: hazard_class        # Optional: auto-generate pills from attribute values
  pills:
    - key: flammable
      label: "Flammable"
      match:
        attribute: hazard_class
        value: "Flammable"
        mode: exact                      # token (default) | exact | contains | regex
```
`match` also supports `category_slug` and `lending_status` (`on_shelf` | `lent_out`).

#### Search, Sorting & Toolbar (`search`)
Configures the 1-row inventory toolbar, status/rating filters, facets, and allowed sort orders:
```yaml
search:
  label: "Search"
  label_key: inventory_filters.search_label_lab_chemicals
  placeholder: "Search formula, CAS, name..."
  placeholder_key: inventory_filters.search_placeholder_lab_chemicals
  status_filter:
    mode: low_stock                      # low_stock | borrowed | attribute | hidden
    # For mode: attribute:
    # attribute: hazard_class
    # value: "Flammable"
    # label: "Flammable only"
  rating_filter: false                   # Override minimum-rating filter visibility
  default_sort: updated_desc
  sort_options:                          # Subset of: updated_desc, name_asc, name_desc, quantity_asc, quantity_desc, rating_desc, rating_asc
    - updated_desc
    - name_asc
    - name_desc
    - quantity_asc
    - quantity_desc
  facets:
    location: true                       # Show/hide location facet filter
    category: true                       # Show/hide category facet filter
```

#### Plugin Settings (`settings`)
Exposed automatically in the Admin UI for this domain:
```yaml
settings:
  - key: api_endpoint
    type: string                         # string | secret | boolean | enum | number
    default: "https://example.org/api"
    label: "API Endpoint"
    description: "Base URL for chemical metadata lookup."
    placeholder: "https://..."
```

---

### 1.3 `categories.yaml`, `prompt.txt`, and `locales/`

**`categories.yaml`:**
```yaml
plugin_type: lab_chemicals
categories:
  - slug: lab_chemicals
    name_en: Lab Chemicals
    name_de: Laborchemikalien
  - slug: lab_chemicals.solvents
    parent_slug: lab_chemicals
    name_en: Solvents
    name_de: Lösungsmittel
    aliases: ["solvent", "lösungsmittel"]
```

**`prompt.txt`:**
Supports `{language_label}` and `{existing_categories}` placeholders:
```text
Extract structured chemical reagent metadata as JSON in {language_label}.
Existing categories:
{existing_categories}
```

**`locales/en.json`** (and `de.json`):
```json
{
  "plugins": {
    "lab_chemicals": {
      "display_name": "Lab Chemicals",
      "description": "Reagents, solvents, and safety-classified lab consumables.",
      "attributes": {
        "formula": "Formula",
        "hazard_class": "Hazard Class",
        "capacity_ml": "Capacity"
      }
    }
  }
}
```

---

### 1.4 ZIP Import, Export & Upload Security

Custom domain plugins can be imported and exported as `.zip` archives via the Admin UI/API:
- The ZIP may contain `manifest.yaml` at the root or inside a single top-level folder (`<domain>/manifest.yaml`).
- Symlinks and path-traversal entries are always rejected.
- By default (`ALLOW_UNSAFE_PLUGIN_UPLOAD=false`), `.py`, `.html`, `.htm`, `.js`, `.mjs`, and `.cjs` files are blocked in ZIP uploads. Declarative plugins (`manifest.yaml`, `categories.yaml`, `prompt.txt`, `locales/*.json`, SVG/PNG badges) import cleanly without changing this setting.

---

## 2. Custom Workbench Tools

### 2.1 Directory Layout

Place custom tools under `data/custom_tools/<tool_id>/` (built-in domain tools live under `plugins/<domain>/tools/<tool_id>/`):

```text
data/custom_tools/ohms_law/
├── tool.yaml           # Required
├── widget.html         # Required for mode: widget and mode: python
├── handler.py          # Required for mode: python
├── table.csv           # Required for mode: table
└── locales/            # Optional (en.json, de.json)
    ├── en.json
    └── de.json
```

### 2.2 `tool.yaml` Reference

```yaml
id: ohms_law
name: "Ohm's Law & Power"
name_key: tools.ohms_law.name
description: "Calculate voltage, current, resistance, and power."
description_key: tools.ohms_law.description
domain: electronics        # "general" or any plugin domain slug
icon: zap
mode: widget               # table | widget | python
order: 50
context_categories:        # Optional: auto-suggest tool on matching item/capture categories
  - Resistors
  - Widerstände
  - electronics.passives.resistors
permissions:
  - item:read
```

### 2.3 Authoring Modes

1. **`mode: table`**
   - Provide `table.csv` with a header row and data rows. BEAKER renders it automatically as a filterable reference table.
2. **`mode: widget`**
   - Provide `widget.html` using Jinja2 + Alpine.js for client-side calculations.
   - Available template variables: `t`, `locale`, `tool`, `tool_name`, `tool_description`, `execute_url`, `icon`.
3. **`mode: python`**
   - Provide both `widget.html` and `handler.py`.
   - `handler.py` must define `execute(payload: dict, context: ToolExecutionContext) -> dict` (sync or `async def`).
   - `context` provides `session` (`AsyncSession`), `user` (`CurrentUserContext`), `locale`, `t`, `inventory_service`, and `eseries_service`.
   - `widget.html` posts JSON to `{{ execute_url }}` (`POST /api/tools/{domain}/{tool_id}/execute`) and renders the returned JSON dict.

Example `handler.py`:
```python
from __future__ import annotations
from typing import Any

async def execute(payload: dict[str, Any], context: Any) -> dict[str, Any]:
    query = str(payload.get("query") or "").strip()
    items = await context.inventory_service.search_items(
        context.session, query=query, locale=context.locale
    )
    return {
        "count": len(items),
        "matches": [{"id": s.item.id, "name": s.item.name} for s in items[:10]],
    }
```

---

## 3. Custom Dashboard Widgets

### 3.1 Directory Layout

Place custom widgets under `data/custom_widgets/<widget_id>/` (built-in domain widgets live under `plugins/<domain>/widgets/<widget_id>/`):

```text
data/custom_widgets/my_workshop_pulse/
├── widget.yaml         # Required
├── card.html           # Required: Jinja2 card partial
├── provider.py         # Optional: server-side data loader
└── locales/            # Optional (en.json, de.json)
    ├── en.json
    └── de.json
```

### 3.2 `widget.yaml` Reference

```yaml
id: my_workshop_pulse
name: "My Workshop Pulse"
name_key: widgets.my_workshop_pulse.name
description: "Quick overview of custom domain stock."
description_key: widgets.my_workshop_pulse.description
domain: general            # "general" or a plugin domain slug
icon: activity
default_visible: false     # Users enable it via "Customize Dashboard"
default_span: half         # half (1 col) | full (2 cols)
order: 200
permissions:
  - item:read
```

> [!IMPORTANT]
> `id` must not collide with any built-in core widget ID (such as `quick_actions`, `restock_alerts`, `recent_activity`, or `wiki`).

### 3.3 `provider.py` and `card.html`

If `provider.py` is present, it must define `get_context(user, context) -> dict` (sync or `async def`). `context` provides `session`, `user`, `locale`, `t`, and `inventory_service`. All keys returned in the dict are passed directly to `card.html`.

`card.html` also receives: `widget`, `widget_name`, `widget_description`, `current_user`, `can` (`user.has_permission`), `locale`, `t`, `icon`, and `api_url`.

Example `provider.py`:
```python
from __future__ import annotations
from typing import Any

async def get_context(user: Any, context: Any) -> dict[str, Any]:
    items = await context.inventory_service.search_items(
        context.session, query="", locale=context.locale
    )
    low = [s for s in items if s.is_low_stock]
    return {"total_count": len(items), "low_count": len(low)}
```

Example `card.html`:
```html
<section class="panel dash-widget-card" data-plugin-widget="{{ widget.id }}">
  <div class="dash-widget-header">
    <div>
      <h2 class="dash-widget-title">
        {{ icon(widget.icon, size=17) }}
        <span>{{ widget_name }}</span>
      </h2>
      <p class="dash-widget-subtitle hide-on-mobile">{{ widget_description }}</p>
    </div>
  </div>
  <div class="dash-mini-metrics">
    <div class="dash-mini-stat">
      <span class="dash-mini-label">Total</span>
      <strong class="mono">{{ total_count }}</strong>
    </div>
    <div class="dash-mini-stat">
      <span class="dash-mini-label">Low Stock</span>
      <strong class="mono">{{ low_count }}</strong>
    </div>
  </div>
</section>
```

---

## 4. Testing & Troubleshooting

1. **Try the starter plugin:**
   ```bash
   cp -r docs/examples/custom_plugins/hello_world data/custom_plugins/
   .venv/bin/uvicorn app.main:app --reload
   ```
   Then open `/inventory?domain=hello_world` and `/items/capture?domain=hello_world`.
2. **Check startup logs:** Invalid YAML files, missing `card.html`/`widget.html`/`handler.py`, or permission mismatches are logged as warnings during `PluginLoaderService`, `ToolLoaderService`, and `DashboardWidgetLoaderService` initialization.
3. **Verify permissions & domain visibility:** Tools and widgets bound to a specific `domain` are automatically hidden when that domain plugin is disabled in Admin Settings or when the user lacks the listed `permissions`.
