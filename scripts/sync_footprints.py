#!/usr/bin/env python3
"""
Synchronizes multiple Part-DB-formatted footprint repositories and local custom
drop-in drawings (`custom/`) for 100% offline operation in Beaker
(`plugins/electronics/data/footprints/`).

Configuration:
- Default multi-repo config: `plugins/electronics/data/footprints/footprint_sources.json`
- Local drop-in folder:      `plugins/electronics/data/footprints/custom/`

Usage:
  .venv/bin/python scripts/sync_footprints.py
  .venv/bin/python scripts/sync_footprints.py --custom-only
  .venv/bin/python scripts/sync_footprints.py --sources path/to/footprint_sources.json
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGET_DIR = REPO_ROOT / "plugins" / "electronics" / "data" / "footprints"
DEFAULT_SOURCES_FILE = DEFAULT_TARGET_DIR / "footprint_sources.json"
SUPPORTED_IMAGE_EXTS = (".svg", ".png", ".webp")


def load_sources_config(sources_file: Path) -> dict[str, Any]:
    if not sources_file.exists():
        return {
            "version": "1.0",
            "custom_dir": "custom",
            "sources": [
                {
                    "name": "partdb-kicad-official",
                    "enabled": True,
                    "priority": 10,
                    "lists_repo": "https://github.com/Part-DB/kicad-library-lists.git",
                    "images_repo": "https://github.com/Part-DB/kicad-footprint-images.git",
                }
            ],
        }
    data = json.loads(sources_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid footprint sources config in {sources_file}")
    return data


def _scan_image_tree(images_root: Path) -> dict[str, Path]:
    """Index `<Library>:<FootprintName>` and `<FootprintName>` from a Part-DB image tree."""
    img_map: dict[str, Path] = {}
    if not images_root.exists():
        return img_map
    # Prefer SVG over PNG when both exist
    files = sorted(
        (
            p
            for p in images_root.rglob("*")
            if p.is_file()
            and p.suffix.lower() in SUPPORTED_IMAGE_EXTS
            and ".git" not in p.parts
        ),
        key=lambda p: (0 if p.suffix.lower() == ".svg" else 1, str(p)),
    )
    for p in files:
        rel_parts = [
            part.removesuffix(".pretty")
            for part in p.relative_to(images_root).with_suffix("").parts
            if part != "footprints"
        ]
        if len(rel_parts) >= 2:
            fp_key = f"{rel_parts[-2]}:{rel_parts[-1]}"
            img_map.setdefault(fp_key, p)
        img_map.setdefault(p.stem, p)
    return img_map


def _parse_footprints_list(lists_file: Path) -> list[tuple[str, str, str]]:
    """Parse `footprints.txt` lines into `(fp_id, library, name)` tuples."""
    if not lists_file.exists():
        return []
    raw_lines = sorted(
        {
            line.strip()
            for line in lists_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
    )
    parsed: list[tuple[str, str, str]] = []
    for raw in raw_lines:
        line = raw.removesuffix(".kicad_mod")
        if "/" in line:
            lib, name = line.split("/", 1)
        elif ":" in line:
            lib, name = line.split(":", 1)
        else:
            lib, name = "General", line
        lib_clean = lib.removesuffix(".pretty").strip() or "General"
        name_clean = name.strip()
        if not name_clean:
            continue
        parsed.append((f"{lib_clean}:{name_clean}", lib_clean, name_clean))
    return parsed


def index_custom_footprints(custom_dir: Path, target_dir: Path) -> list[dict[str, Any]]:
    """Scan `custom/` drop-in folder without copying/duplicating files."""
    if not custom_dir.exists():
        return []
    files = sorted(
        (
            p
            for p in custom_dir.rglob("*")
            if p.is_file()
            and p.suffix.lower() in SUPPORTED_IMAGE_EXTS
            and not p.name.startswith(".")
        ),
        key=lambda p: (0 if p.suffix.lower() == ".svg" else 1, str(p)),
    )
    entries_by_id: dict[str, dict[str, Any]] = {}
    for p in files:
        rel_to_custom = p.relative_to(custom_dir)
        parts = list(rel_to_custom.with_suffix("").parts)
        if len(parts) >= 2:
            lib = parts[-2].removesuffix(".pretty").strip() or "Custom"
            name = parts[-1].strip()
        else:
            lib = "Custom"
            name = parts[0].strip()
        if not name:
            continue
        fp_id = f"{lib}:{name}"
        rel_to_target = p.relative_to(target_dir).as_posix()
        entries_by_id.setdefault(
            fp_id,
            {
                "id": fp_id,
                "name": name,
                "library": lib,
                "image": rel_to_target,
                "source": "custom",
            },
        )
    return list(entries_by_id.values())


def sync_from_sources(
    *,
    target_dir: Path = DEFAULT_TARGET_DIR,
    sources_file: Path | None = None,
    custom_only: bool = False,
) -> dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    img_out_dir = target_dir / "images"
    img_out_dir.mkdir(parents=True, exist_ok=True)
    index_file = target_dir / "index.json"

    cfg = load_sources_config(sources_file or (target_dir / "footprint_sources.json"))
    custom_subdir_name = str(cfg.get("custom_dir") or "custom").strip() or "custom"
    custom_dir = target_dir / custom_subdir_name
    custom_dir.mkdir(parents=True, exist_ok=True)

    catalog_by_id: dict[str, dict[str, Any]] = {}
    source_names: list[str] = []

    if custom_only:
        # Retain existing non-custom entries from index.json when refreshing custom drop-ins offline
        if index_file.exists():
            existing = json.loads(index_file.read_text(encoding="utf-8"))
            for item in existing.get("footprints", []):
                if item.get("source") == "custom" or str(item.get("image") or "").startswith(
                    f"{custom_subdir_name}/"
                ):
                    continue
                fp_id = str(item.get("id") or "").strip()
                if fp_id:
                    catalog_by_id[fp_id] = dict(item)
            old_src = existing.get("sources") or ([existing["source"]] if existing.get("source") else [])
            source_names.extend(str(s) for s in old_src if str(s) != "custom")
    else:
        raw_sources = [
            s
            for s in (cfg.get("sources") or [])
            if isinstance(s, dict) and s.get("enabled", True)
        ]
        # Sort by priority ascending (lower number = earlier base; higher priority or custom overrides)
        raw_sources.sort(key=lambda s: int(s.get("priority", 100)), reverse=True)

        with tempfile.TemporaryDirectory(prefix="beaker_footprints_") as tmp:
            tmp_path = Path(tmp)
            for idx, src_cfg in enumerate(raw_sources, start=1):
                src_name = str(src_cfg.get("name") or f"source-{idx}").strip()
                branch = str(src_cfg.get("branch") or "").strip()

                # Support either local paths (`lists_dir` / `images_dir`) or remote git URLs (`lists_repo` / `images_repo`)
                if src_cfg.get("lists_dir"):
                    lists_dir = Path(str(src_cfg["lists_dir"])).expanduser().resolve()
                elif src_cfg.get("lists_repo"):
                    lists_dir = tmp_path / f"{idx}_{src_name}_lists"
                    cmd = ["git", "clone", "--depth", "1", "--quiet"]
                    if branch:
                        cmd.extend(["--branch", branch])
                    cmd.extend([str(src_cfg["lists_repo"]), str(lists_dir)])
                    print(f"[{src_name}] Cloning lists {src_cfg['lists_repo']} ...")
                    subprocess.run(cmd, check=True)
                else:
                    lists_dir = None

                if src_cfg.get("images_dir"):
                    images_dir = Path(str(src_cfg["images_dir"])).expanduser().resolve()
                elif src_cfg.get("images_repo"):
                    images_dir = tmp_path / f"{idx}_{src_name}_images"
                    cmd = ["git", "clone", "--depth", "1", "--quiet"]
                    if branch:
                        cmd.extend(["--branch", branch])
                    cmd.extend([str(src_cfg["images_repo"]), str(images_dir)])
                    print(f"[{src_name}] Cloning images {src_cfg['images_repo']} ...")
                    subprocess.run(cmd, check=True)
                else:
                    images_dir = None

                img_map = _scan_image_tree(images_dir) if images_dir else {}
                fp_tuples = (
                    _parse_footprints_list(lists_dir / "footprints.txt")
                    if (lists_dir and (lists_dir / "footprints.txt").exists())
                    else []
                )

                # If an image-only repository has no footprints.txt, synthesize entries from `<Library>:<Name>` keys
                if not fp_tuples and img_map:
                    for key in sorted(k for k in img_map if ":" in k):
                        lib_part, name_part = key.split(":", 1)
                        fp_tuples.append((key, lib_part, name_part))

                for fp_id, lib_clean, name_clean in fp_tuples:
                    img_src = img_map.get(fp_id) or img_map.get(name_clean)
                    rel_img: str | None = None
                    if img_src and img_src.exists():
                        safe_name = f"{lib_clean}__{img_src.name}"
                        dst = img_out_dir / safe_name
                        shutil.copy2(img_src, dst)
                        rel_img = f"images/{safe_name}"

                    prev = catalog_by_id.get(fp_id)
                    # Higher-priority source overrides, or enriches missing image
                    if prev is None or rel_img is not None or not prev.get("image"):
                        catalog_by_id[fp_id] = {
                            "id": fp_id,
                            "name": name_clean,
                            "library": lib_clean,
                            "image": rel_img or (prev.get("image") if prev else None),
                            "source": src_name,
                        }

                source_names.append(src_name)

    # Custom drop-in folder always takes highest precedence
    custom_entries = index_custom_footprints(custom_dir, target_dir)
    for c_entry in custom_entries:
        catalog_by_id[c_entry["id"]] = c_entry
    if custom_entries and "custom" not in source_names:
        source_names.append("custom")

    catalog_sorted = sorted(catalog_by_id.values(), key=lambda item: str(item["id"]).lower())
    matched_images = sum(1 for item in catalog_sorted if item.get("image"))

    payload = {
        "source": ", ".join(source_names) if source_names else "Part-DB & custom",
        "sources": source_names,
        "count": len(catalog_sorted),
        "matched_images": matched_images,
        "custom_count": len(custom_entries),
        "footprints": catalog_sorted,
    }
    index_file.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Part-DB footprint repositories and custom offline drop-in footprints."
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_FILE,
        help="Path to footprint_sources.json",
    )
    parser.add_argument(
        "--target-dir",
        type=Path,
        default=DEFAULT_TARGET_DIR,
        help="Target footprints directory containing index.json, images/, and custom/",
    )
    parser.add_argument(
        "--custom-only",
        action="store_true",
        help="Offline mode: re-index local custom/ drop-in footprints without cloning remote git repos.",
    )
    args = parser.parse_args(argv)

    result = sync_from_sources(
        target_dir=args.target_dir,
        sources_file=args.sources,
        custom_only=args.custom_only,
    )
    print(
        f"Done! Indexed {result['count']} footprints "
        f"({result['matched_images']} with graphics, {result['custom_count']} custom) "
        f"in {args.target_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
