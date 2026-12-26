---
id: user_guide_de
title: BEAKER Werkstatt-Benutzerhandbuch
type: guide
tags:
  - hilfe
  - handbuch
  - kiosk
  - inventar
  - wiki
updated_at: "2026-12-15T20:00:00+00:00"
---

# BEAKER Werkstatt-Benutzerhandbuch

Willkommen bei **BEAKER**, deiner offline-fähigen Werkstatt-Inventarverwaltung, Pick-by-Light-Kiosk-Steuerung und LMWiki-Wissensdatenbank.

## 1. Workflow-Dashboard & Anpassung

Das Dashboard (`GET /`) bündelt die wichtigsten täglichen Werkstatt-Workflows:

- **Schnellsuche & Kiosk-Aktionen:** Suche nach Bauteilnamen, MPNs oder scanne `BKR:LOC:<id>`-QR-Codes direkt ein.
- **Nachbestell-Warnungen:** Zeigt Bauteile auf oder unter Mindestbestand (`LOW` / `EMPTY`) inkl. Pick-by-Light-Auslöser.
- **Letzte Aktivitäten & Schnellbuchung:** Buche Bestände direkt über touchsichere `-1` / `+1`-Schaltflächen.
- **Dashboard anpassen:** Über **Dashboard anpassen** lassen sich Widgets ein-/ausblenden, umsortieren (`↑` / `↓`), in der Spaltenbreite (`half` / `full`) ändern oder Presets (*Werkstatt-Alltag* vs. *Erfassung / Kiosk*) laden. Im Normalbetrieb bleibt das Layout gegen versehentliche Berührungen gesperrt.

## 2. Multimodale Erfassung & Inventar

1. Öffne **Erfassen** (Kamera-Symbol), um Bauteile zu fotografieren, hochzuladen oder per Text anzulegen.
2. Prüfe erkannte MPNs, Bauformen, Footprints und Bounding-Boxes im 50/50-Inspektor.
3. Durchsuche das **Inventar** getrennt nach Domänen (*Elektronik*, *Befestigungstechnik*) oder per **Omni-Suche** (`⌘K` / `/`) mit Präfixen wie `class:ic`, `type:fasteners` oder `loc:12`.

## 3. Lagerorte, QR-Etiketten & Pick-by-Light

- Verwalte Regale, Schubladen und Fächer hierarchisch unter **Lagerorte**.
- Drucke QR-Etiketten (`BKR:LOC:<id>` und `BKR:ITEM:<id>`) für 62×29 mm Endlosetiketten oder A4-Bögen.
- Aktiviere ESP32-Pick-by-Light-LEDs direkt aus Lagerorten, Bauteil-Drawern, Stücklisten oder Wiki-Entitätskarten.

## 4. Projekte & Stücklisten (BOM)

- Erstelle **Projekte** (privat oder öffentlich) und verwalte benötigte Bauteile in der **Stückliste (BOM)**.
- Prüfe Echtzeit-Verfügbarkeit, beleuchte alle BOM-Lagerfächer gleichzeitig oder buche Bauteile gesammelt aus.

## 5. LMWiki & Werkstatt-Notizen

- Speichere Schaltungsideen, Kalibrieranleitungen und Reparaturprotokolle als portable `.md`-Dateien mit OKF-YAML-Frontmatter unter `./data/wiki/*.md`.
- Vernetze Seiten über `[[slug]]` sowie Live-Entitäten über `[[item:1]]`, `[[project:1]]` und `[[loc:1]]`.
- Importiere `.md`-Dateien per Drag-&-Drop und exportiere jede Notiz mit einem Klick.

```yaml
---
title: NE555 Taktgeber Kalibrierung
type: circuit_note
tags: [timer, analog]
---
Aufbau mit [[item:1|NE555P]] aus [[loc:1]] für [[project:1]].
```

## 6. Custom Plugins, Tools & Widgets

Erweitere BEAKER um eigene Inventar-Domänen, Workbench-Tools und Dashboard-Widgets. Details findest du im [[plugin_dev_de|Entwicklerhandbuch: Custom Plugins, Tools & Widgets]] (`docs/plugin_dev_de.md`).
