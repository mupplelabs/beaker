from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import get_settings

LIBRARY_GROUP_KEYWORDS: dict[str, tuple[str, ...]] = {
    "resistor": ("resistor",),
    "capacitor": ("capacitor",),
    "diode": ("diode",),
    "led": ("led", "opto"),
    "transistor": ("to_sot", "transistor"),
    "ic": ("package_dip", "package_so", "package_qfp", "package_dfn_qfn", "package_bga"),
    "connector": ("connector", "terminalblock"),
    "module": ("rf_module", "mcu_module", "module", "arduino", "custom"),
    "switch": ("button_switch", "relay"),
    "custom": ("custom",),
}

SUPPORTED_IMAGE_EXTS = (".png", ".svg", ".webp")


class FootprintService:
    """100% offline multi-repo Part-DB / KiCad + custom drop-in footprint lookup service."""

    def __init__(self, footprints_dir: Path | None = None) -> None:
        settings = get_settings()
        self.footprints_dir = footprints_dir or settings.footprints_dir
        self.index_file = self.footprints_dir / "index.json"
        self.custom_dir = self.footprints_dir / "custom"
        self._footprints: list[dict[str, Any]] = []
        self._by_key: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def reload(self) -> None:
        self._footprints.clear()
        self._by_key.clear()
        self._loaded = False
        self._ensure_loaded()

    def _register_record(
        self,
        *,
        fp_id: str,
        name: str,
        lib: str,
        img: str | None,
        source: str = "index",
        override: bool = False,
    ) -> None:
        record = {
            "id": fp_id,
            "name": name,
            "library": lib,
            "image": img,
            "source": source,
            "has_image": bool(img),
            "_search": f"{fp_id} {name} {lib}".lower(),
            "_lib_lower": lib.lower(),
            "_name_lower": name.lower(),
            "_id_lower": fp_id.lower(),
        }
        id_low = fp_id.lower()
        if override and id_low in self._by_key:
            self._footprints = [r for r in self._footprints if r["_id_lower"] != id_low]
        elif not override and id_low in self._by_key:
            return

        self._footprints.append(record)
        self._by_key[id_low] = record
        if name:
            existing = self._by_key.get(name.lower())
            if override or existing is None or (not existing["has_image"] and record["has_image"]):
                self._by_key[name.lower()] = record

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True

        if self.index_file.exists():
            payload = json.loads(self.index_file.read_text(encoding="utf-8"))
            entries = payload.get("footprints", [])
            for entry in entries:
                fp_id = str(entry.get("id") or "")
                name = str(entry.get("name") or "")
                lib = str(entry.get("library") or "")
                img = entry.get("image")
                if fp_id:
                    self._register_record(
                        fp_id=fp_id,
                        name=name,
                        lib=lib,
                        img=img,
                        source=str(entry.get("source") or "partdb"),
                        override=False,
                    )

        # Live discovery of local drop-in files under plugins/electronics/data/footprints/custom/
        if self.custom_dir.exists():
            files = sorted(
                (
                    p
                    for p in self.custom_dir.rglob("*")
                    if p.is_file()
                    and p.suffix.lower() in SUPPORTED_IMAGE_EXTS
                    and not p.name.startswith(".")
                ),
                key=lambda p: (0 if p.suffix.lower() == ".svg" else 1, str(p)),
            )
            for p in files:
                rel_custom = p.relative_to(self.custom_dir)
                parts = list(rel_custom.with_suffix("").parts)
                if len(parts) >= 2:
                    lib = parts[-2].removesuffix(".pretty").strip() or "Custom"
                    name = parts[-1].strip()
                else:
                    lib = "Custom"
                    name = parts[0].strip()
                if not name:
                    continue
                fp_id = f"{lib}:{name}"
                rel_img = p.relative_to(self.footprints_dir).as_posix()
                self._register_record(
                    fp_id=fp_id,
                    name=name,
                    lib=lib,
                    img=rel_img,
                    source="custom",
                    override=True,
                )

    @property
    def total_count(self) -> int:
        self._ensure_loaded()
        return len(self._footprints)

    @property
    def image_count(self) -> int:
        self._ensure_loaded()
        return sum(1 for f in self._footprints if f["has_image"])

    @property
    def custom_count(self) -> int:
        self._ensure_loaded()
        return sum(1 for f in self._footprints if f.get("source") == "custom")

    def search(
        self,
        query: str = "",
        group: str = "all",
        limit: int = 60,
        prefer_images: bool = True,
    ) -> list[dict[str, Any]]:
        self._ensure_loaded()
        q = query.strip().lower()
        tokens = [t for t in q.replace(":", " ").replace("_", " ").replace("-", " ").split() if t]
        grp = group.strip().lower()
        lib_prefixes = LIBRARY_GROUP_KEYWORDS.get(grp)

        matches: list[tuple[int, dict[str, Any]]] = []
        for rec in self._footprints:
            if grp == "custom":
                if rec.get("source") != "custom" and rec["_lib_lower"] != "custom":
                    continue
            elif lib_prefixes and not any(k in rec["_lib_lower"] for k in lib_prefixes):
                continue

            score = 0
            if q:
                if rec["_id_lower"] == q or rec["_name_lower"] == q:
                    score += 100
                elif rec["_name_lower"].startswith(q) or rec["_id_lower"].startswith(q):
                    score += 60
                elif q in rec["_search"]:
                    score += 35
                elif tokens and all(tok in rec["_search"] for tok in tokens):
                    score += 20
                else:
                    continue
            if prefer_images and rec["has_image"]:
                score += 10
            if rec.get("source") == "custom":
                score += 5
            matches.append((score, rec))

        matches.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        return [
            {
                "id": m["id"],
                "name": m["name"],
                "library": m["library"],
                "image": m["image"],
                "source": m.get("source", "partdb"),
                "image_url": f"/api/footprints/image?path={m['image']}" if m["image"] else None,
            }
            for _, m in matches[: max(1, min(limit, 250))]
        ]

    def resolve_one(self, identifier: str | None) -> dict[str, Any] | None:
        if not identifier or not identifier.strip():
            return None
        self._ensure_loaded()
        clean = identifier.strip().lower()
        direct = self._by_key.get(clean)
        if direct:
            return {
                "id": direct["id"],
                "name": direct["name"],
                "library": direct["library"],
                "image": direct["image"],
                "source": direct.get("source", "partdb"),
                "image_url": f"/api/footprints/image?path={direct['image']}" if direct["image"] else None,
            }
        candidates = self.search(query=identifier, limit=1, prefer_images=True)
        return candidates[0] if candidates else None

    def resolve_image_file(self, relative_path: str) -> Path | None:
        if not relative_path:
            return None
        base = self.footprints_dir.resolve()
        candidate = (base / relative_path).resolve()
        if not candidate.is_relative_to(base):
            return None
        if candidate.is_file() and candidate.suffix.lower() in SUPPORTED_IMAGE_EXTS:
            return candidate
        return None


@lru_cache
def get_footprint_service() -> FootprintService:
    return FootprintService()
