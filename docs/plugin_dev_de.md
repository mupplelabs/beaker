---
id: plugin_dev_de
title: "Entwicklerhandbuch: Custom Plugins, Tools & Widgets"
type: guide
tags:
  - hilfe
  - entwickler
  - plugins
  - tools
  - widgets
  - anleitung
updated_at: "2026-12-27T01:20:00+00:00"
---

# Entwicklerhandbuch: Custom Plugins, Tools & Widgets

BEAKER bietet drei modulare Erweiterungsmechanismen, mit denen sich neue Inventar-Domänen, Workbench-Rechner/Referenztabellen und Dashboard-Karten ohne Änderungen am Kerncode hinzufügen lassen:

1. **Custom Domain Plugins** (`data/custom_plugins/<domain>/`) – Definieren neue Inventar-Domänen (Attribute, Kategorien, Ansichten, Erfassungsmodi, Schnellfilter, HTTP-JSON-Lookups und KI-Extraktions-Prompts).
2. **Custom Workbench Tools** (`data/custom_tools/<tool_id>/`) – Ergänzen Referenztabellen (`table`), interaktive Client-Rechner (`widget`) oder bestandsbewusste Server-Tools (`python`) im Workbench-Tools-Drawer.
3. **Custom Dashboard Widgets** (`data/custom_widgets/<widget_id>/`) – Fügen eigene KPI- und Statuskarten (`card.html` + optional `provider.py`) zum Haupt-Dashboard (`GET /`) hinzu.

> [!NOTE]
> Eingebaute Domain-Plugins liegen unter `plugins/<domain>/` und können `tools/` sowie `widgets/` direkt im Plugin-Ordner bündeln. Benutzerdefinierte Erweiterungen liegen unter `<DATA_DIR>/custom_plugins/`, `<DATA_DIR>/custom_tools/` und `<DATA_DIR>/custom_widgets/` (Standard: `./data/custom_*`).

---

## 1. Custom Domain Plugins

### 1.1 Verzeichnisstruktur

Lege einen Ordner unter `data/custom_plugins/<domain>/` an (oder kopiere das Minimalbeispiel aus `docs/examples/custom_plugins/hello_world/`):

```text
data/custom_plugins/<domain>/
├── manifest.yaml       # Erforderlich: Domänen-Metadaten, Ansichten, Attribute, Tracking, Lookup
├── categories.yaml     # Optional: hierarchischer Kategoriebaum (empfohlen)
├── prompt.txt          # Optional: Vision-/Text-LLM-Extraktions-Prompt
├── locales/            # Optional: i18n-Übersetzungen
│   ├── en.json
│   └── de.json
├── badges/             # Optional: eigene SVG/PNG-Badge-Grafiken
├── templates/          # Optional: eigene Jinja2-Partials
└── lookup.py           # Optional: Python-Lookup-Provider (erfordert ALLOW_PLUGIN_LOOKUP_SCRIPTS=true)
```

- **Regeln für den Domain-Slug:** `name` in `manifest.yaml` (bzw. der Ordnername) muss dem Muster `^[a-z][a-z0-9_-]{0,63}$` entsprechen.
- **Reservierte Built-in-Domänen:** `electronics`, `fasteners`, `filament` und `literature` können nicht durch Custom Plugins überschrieben werden.

---

### 1.2 `manifest.yaml` Referenz

#### Basis-Metadaten
```yaml
name: lab_chemicals
version: "0.1.0"
display_name: Lab Chemicals
display_name_key: plugins.lab_chemicals.display_name
description: Reagenzien, Lösungsmittel und Laborverbrauchsmaterial.
description_key: plugins.lab_chemicals.description
icon: flask-conical          # Lucide-Icon-Name (aufgelöst über icon_service)
default_unit: ml
prompt_file: prompt.txt
categories_file: categories.yaml
```

#### Ansichten (`views`)
Steuert verfügbare Inventar-Ansichten sowie die Darstellung in Karten und Tabellen:
```yaml
views:
  enabled: [list, grid, shelf]   # Erlaubt: list, grid, shelf (Standard: [list])
  default: grid                  # Muss in enabled enthalten sein
  card:
    subtitle: formula            # Attribut-Key für den Karten-Untertitel
    badges: [hazard_class, grade]
    cover_aspect: landscape      # landscape | portrait | square
  table:
    swatch_attr: color_hex       # Optionales Farbfeld-Attribut in der Tabelle
    swatch_size: md              # sm | md | lg
    subline_attrs: [cas_number]  # Zusätzliche Attribute unter dem Artikelnamen
```

#### Zeilen-Aktionen (`actions` & `list_view`)
```yaml
actions:
  item_row: [stock_adjust, detail, qr]   # Unterstützt außerdem: rating
list_view:
  inline_actions: [stock_adjust]         # Aktionen direkt in der kompakten Listen-Zeile (z. B. [lending, rating])
```

#### Bestandsführung (`tracking`)
```yaml
tracking:
  mode: capacity                 # count (Standard) | fill_level | capacity
  capacity_attr: capacity_ml     # Verwendet im Modus capacity
  remaining_attr: remaining_ml   # Verwendet im Modus capacity
  consume_steps: [5, 25, 100]    # Schnellverbrauch-Buttons
  unit: ml
```

#### Fähigkeiten (`capabilities`)
```yaml
capabilities:
  lending: false                 # Ausleih-/Rückgabe-Workflow aktivieren
  rating: false                  # 1..N Sterne-Bewertung (oder { enabled: true, max: 5 })
  rating_max: 5                  # 1..10
  pick_by_light: true            # WLED/HTTP-Regal-LED-Trigger aktivieren (Standard: true)
```

#### Erfassung & Lookup (`capture`, `lookup`)
```yaml
capture:
  modes: [barcode, photo, text, manual]   # Standard: [photo, text, manual]
  default: photo
  barcode_target: cas_number              # Attribut-Key für gescannte Barcodes

lookup:
  provider: lab_chemicals_http            # Built-in: datasheet | isbn | filament_ean, oder Custom
  target: form                            # form | review
  input_label: "CAS-Nummer"
  input_label_key: plugins.lab_chemicals.capture.cas_label
  placeholder: "67-64-1"
  auto_on_barcode: true
  http_json:                              # Deklarativer HTTP-JSON-Lookup ohne Python-Code
    url: "https://example.org/api/chem/{query}"
    headers:
      Accept: "application/json"
    timeout_s: 8.0                        # Begrenzt auf 1.0..30.0
    result_path: "data.compound"          # Punkt-Pfad in der JSON-Antwort
    mapping:
      name: "iupac_name"
      attributes.formula: "molecular_formula"
```

> [!TIP]
> Für komplexe Scraping- oder mehrstufige API-Abfragen in `lookup.py` implementiere `register_lookup_providers(registry)`, `get_provider()` oder `PROVIDER` und setze `ALLOW_PLUGIN_LOOKUP_SCRIPTS=true` in `.env`.

#### Attribute (`attributes`)
Unterstützte Attribut-Typen (`type`): `string`, `number`, `boolean`, `enum`, `color`, `url`, `multiline`, `footprint`, `rating`.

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
    searchable: false                    # Von der Volltextsuche ausschließen (Standard: true)
    normalizers: [strip_hyphens]         # Optional: strip_hyphens | compact_whitespace
```

#### Schnellfilter (`quick_filters`)
Filter-Pills oberhalb der Inventarliste:
```yaml
quick_filters:
  all_label_key: inventory.class_all
  label: "Filter"
  dynamic_attribute: hazard_class        # Optional: Pills dynamisch aus Werten erzeugen
  pills:
    - key: flammable
      label: "Entzündlich"
      match:
        attribute: hazard_class
        value: "Flammable"
        mode: exact                      # token (Standard) | exact | contains | regex
```
`match` unterstützt außerdem `category_slug` und `lending_status` (`on_shelf` | `lent_out`).

#### Suche, Sortierung & Toolbar (`search`)
Konfiguriert die einzeilige Inventar-Toolbar, Status-/Bewertungsfilter, Facetten und erlaubte Sortierungen:
```yaml
search:
  label: "Suche"
  label_key: inventory_filters.search_label_lab_chemicals
  placeholder: "Suche nach Formel, CAS, Name..."
  placeholder_key: inventory_filters.search_placeholder_lab_chemicals
  status_filter:
    mode: low_stock                      # low_stock | borrowed | attribute | hidden
    # Bei mode: attribute:
    # attribute: hazard_class
    # value: "Flammable"
    # label: "Nur entzündlich"
  rating_filter: false                   # Sichtbarkeit des Mindestbewertungs-Filters überschreiben
  default_sort: updated_desc
  sort_options:                          # Auswahl aus: updated_desc, name_asc, name_desc, quantity_asc, quantity_desc, rating_desc, rating_asc
    - updated_desc
    - name_asc
    - name_desc
    - quantity_asc
    - quantity_desc
  facets:
    location: true                       # Standort-Filter ein-/ausblenden
    category: true                       # Kategorie-Filter ein-/ausblenden
```

#### Plugin-Einstellungen (`settings`)
Werden automatisch im Admin-Bereich für die Domäne angezeigt:
```yaml
settings:
  - key: api_endpoint
    type: string                         # string | secret | boolean | enum | number
    default: "https://example.org/api"
    label: "API-Endpunkt"
    description: "Basis-URL für chemische Metadaten."
    placeholder: "https://..."
```

---

### 1.3 `categories.yaml`, `prompt.txt` und `locales/`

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
Unterstützt die Platzhalter `{language_label}` und `{existing_categories}`:
```text
Extract structured chemical reagent metadata as JSON in {language_label}.
Existing categories:
{existing_categories}
```

**`locales/de.json`** (und `en.json`):
```json
{
  "plugins": {
    "lab_chemicals": {
      "display_name": "Laborchemikalien",
      "description": "Reagenzien, Lösungsmittel und Laborverbrauchsmaterial.",
      "attributes": {
        "formula": "Summenformel",
        "hazard_class": "Gefahrenklasse",
        "capacity_ml": "Kapazität"
      }
    }
  }
}
```

---

### 1.4 ZIP-Import, Export & Upload-Sicherheit

Custom Domain Plugins können im Admin-Bereich / per API als `.zip`-Archiv importiert und exportiert werden:
- `manifest.yaml` kann direkt im ZIP-Root oder in einem einzelnen Top-Level-Ordner (`<domain>/manifest.yaml`) liegen.
- Symlinks und Path-Traversal-Pfade werden grundsätzlich abgelehnt.
- Standardmäßig (`ALLOW_UNSAFE_PLUGIN_UPLOAD=false`) sind `.py`, `.html`, `.htm`, `.js`, `.mjs` und `.cjs` in ZIP-Uploads blockiert. Deklarative Plugins (`manifest.yaml`, `categories.yaml`, `prompt.txt`, `locales/*.json`, SVG/PNG-Badges) lassen sich ohne Änderung dieser Einstellung importieren.

---

## 2. Custom Workbench Tools

### 2.1 Verzeichnisstruktur

Lege eigene Tools unter `data/custom_tools/<tool_id>/` ab (eingebaute Domain-Tools liegen unter `plugins/<domain>/tools/<tool_id>/`):

```text
data/custom_tools/ohms_law/
├── tool.yaml           # Erforderlich
├── widget.html         # Erforderlich für mode: widget und mode: python
├── handler.py          # Erforderlich für mode: python
├── table.csv           # Erforderlich für mode: table
└── locales/            # Optional (en.json, de.json)
    ├── en.json
    └── de.json
```

### 2.2 `tool.yaml` Referenz

```yaml
id: ohms_law
name: "Ohmsches Gesetz & Leistung"
name_key: tools.ohms_law.name
description: "Berechnung von Spannung, Strom, Widerstand und Leistung."
description_key: tools.ohms_law.description
domain: electronics        # "general" oder ein beliebiger Plugin-Domain-Slug
icon: zap
mode: widget               # table | widget | python
order: 50
context_categories:        # Optional: automatische Empfehlung bei passenden Kategorien
  - Resistors
  - Widerstände
  - electronics.passives.resistors
permissions:
  - item:read
```

### 2.3 Die drei Tool-Modi

1. **`mode: table`**
   - Erfordert `table.csv` mit Kopfzeile und Datenzeilen. BEAKER rendert automatisch eine filterbare Referenztabelle.
2. **`mode: widget`**
   - Erfordert `widget.html` mit Jinja2 + Alpine.js für rein clientseitige Berechnungen.
   - Verfügbare Template-Variablen: `t`, `locale`, `tool`, `tool_name`, `tool_description`, `execute_url`, `icon`.
3. **`mode: python`**
   - Erfordert `widget.html` und `handler.py`.
   - `handler.py` muss `execute(payload: dict, context: ToolExecutionContext) -> dict` definieren (synchron oder `async def`).
   - `context` liefert `session` (`AsyncSession`), `user` (`CurrentUserContext`), `locale`, `t`, `inventory_service` und `eseries_service`.
   - `widget.html` sendet JSON per `POST` an `{{ execute_url }}` (`/api/tools/{domain}/{tool_id}/execute`) und stellt das zurückgegebene JSON-Dict dar.

Beispiel `handler.py`:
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

### 3.1 Verzeichnisstruktur

Lege eigene Widgets unter `data/custom_widgets/<widget_id>/` ab (eingebaute Domain-Widgets liegen unter `plugins/<domain>/widgets/<widget_id>/`):

```text
data/custom_widgets/my_workshop_pulse/
├── widget.yaml         # Erforderlich
├── card.html           # Erforderlich: Jinja2-Karten-Partial
├── provider.py         # Optional: serverseitiger Daten-Loader
└── locales/            # Optional (en.json, de.json)
    ├── en.json
    └── de.json
```

### 3.2 `widget.yaml` Referenz

```yaml
id: my_workshop_pulse
name: "Mein Werkstatt-Puls"
name_key: widgets.my_workshop_pulse.name
description: "Schnellübersicht über den Bestand einer Custom-Domäne."
description_key: widgets.my_workshop_pulse.description
domain: general            # "general" oder ein Plugin-Domain-Slug
icon: activity
default_visible: false     # Benutzer aktivieren es über „Dashboard anpassen“
default_span: half         # half (1 Spalte) | full (2 Spalten)
order: 200
permissions:
  - item:read
```

> [!IMPORTANT]
> `id` darf nicht mit einer Core-Widget-ID kollidieren (z. B. `quick_actions`, `restock_alerts`, `recent_activity`, `wiki`).

### 3.3 `provider.py` und `card.html`

Wenn `provider.py` vorhanden ist, muss sie `get_context(user, context) -> dict` definieren (synchron oder `async def`). `context` stellt `session`, `user`, `locale`, `t` und `inventory_service` bereit. Alle Keys des zurückgegebenen Dicts stehen direkt in `card.html` zur Verfügung.

Zusätzlich erhält `card.html`: `widget`, `widget_name`, `widget_description`, `current_user`, `can` (`user.has_permission`), `locale`, `t`, `icon` und `api_url`.

Beispiel `provider.py`:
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

Beispiel `card.html`:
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
      <span class="dash-mini-label">Gesamt</span>
      <strong class="mono">{{ total_count }}</strong>
    </div>
    <div class="dash-mini-stat">
      <span class="dash-mini-label">Niedriger Bestand</span>
      <strong class="mono">{{ low_count }}</strong>
    </div>
  </div>
</section>
```

---

## 4. Testen & Fehlersuche

1. **Starter-Plugin testen:**
   ```bash
   cp -r docs/examples/custom_plugins/hello_world data/custom_plugins/
   .venv/bin/uvicorn app.main:app --reload
   ```
   Danach `/inventory?domain=hello_world` und `/items/capture?domain=hello_world` öffnen.
2. **Start-Logs prüfen:** Ungültige YAML-Dateien, fehlende `card.html`/`widget.html`/`handler.py` oder fehlende Berechtigungen werden beim Laden von `PluginLoaderService`, `ToolLoaderService` und `DashboardWidgetLoaderService` als Warnung protokolliert.
3. **Berechtigungen & Sichtbarkeit prüfen:** Tools und Widgets einer bestimmten `domain` werden automatisch ausgeblendet, sobald das zugehörige Domain-Plugin in den Admin-Einstellungen deaktiviert ist oder dem Benutzer eine der angegebenen `permissions` fehlt.
