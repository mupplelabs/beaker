# BEAKER
**B**in, **E**quipment & **A**sset **K**iosk for **E**lectronics & **R**esources

A self-hosted, modular workshop inventory & smart-shelf platform built for home labs, makerspaces, and dad-caves.

## Ecosystem (`mupplelabs`)
- **[PartLens](https://github.com/mupplelabs/PartLens)**: Standalone AI dataset annotation & local model training studio.
- **Beaker**: The workshop kiosk & inventory platform (starting with LLM-assisted capture, transitioning to local PartLens pipelines).

## Core Modules (Roadmap)
1. **Electronics (MVP)**: Component tracking, footprints, QR-coded storage bins, and LLM-assisted categorization.
2. **Filaments**: Spool weight tracking, barcode/QR scanning, and NFC/RFID tag support (Bambu Lab / OpenSpool).
3. **Hardware & Fasteners**: Screws, nuts, and small parts with fill-level quick actions.
4. **Literature & Docs**: ISBN lookup, datasheets, and lending status.
5. **Plugin System**: Declarative domain extensions (`manifest.yaml` + Pydantic schemas).
