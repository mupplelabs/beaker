#!/usr/bin/env python3
"""
Synchronizes the Part-DB footprint catalog and vector/raster drawings
for 100% offline operation in Beaker (`plugins/electronics/data/footprints/`).

Uses shallow git clones into a temporary directory to avoid GitHub API
rate limits and local SSL certificate issues.

Upstream sources:
- https://github.com/Part-DB/kicad-library-lists
- https://github.com/Part-DB/kicad-footprint-images
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KICAD_LISTS_REPO = "https://github.com/Part-DB/kicad-library-lists.git"
KICAD_IMAGES_REPO = "https://github.com/Part-DB/kicad-footprint-images.git"

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGET_DIR = REPO_ROOT / "plugins" / "electronics" / "data" / "footprints"
IMG_OUT_DIR = TARGET_DIR / "images"
INDEX_FILE = TARGET_DIR / "index.json"


def main() -> int:
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    IMG_OUT_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="beaker_footprints_") as tmp:
        tmp_path = Path(tmp)
        lists_dir = tmp_path / "kicad-library-lists"
        images_dir = tmp_path / "kicad-footprint-images"

        print(f"[1/3] Cloning {KICAD_LISTS_REPO} ...")
        subprocess.run(["git", "clone", "--depth", "1", "--quiet", KICAD_LISTS_REPO, str(lists_dir)], check=True)

        print(f"[2/3] Cloning {KICAD_IMAGES_REPO} ...")
        subprocess.run(["git", "clone", "--depth", "1", "--quiet", KICAD_IMAGES_REPO, str(images_dir)], check=True)

        # Index all available SVG/PNG files in the cloned repository
        img_map: dict[str, Path] = {}
        for p in images_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in (".svg", ".png") and ".git" not in p.parts:
                rel_parts = [
                    part.removesuffix(".pretty")
                    for part in p.relative_to(images_dir).with_suffix("").parts
                    if part != "footprints"
                ]
                if len(rel_parts) >= 2:
                    img_map[f"{rel_parts[-2]}:{rel_parts[-1]}"] = p
                img_map.setdefault(p.stem, p)

        lists_file = lists_dir / "footprints.txt"
        raw_lines = sorted(
            {
                line.strip()
                for line in lists_file.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            }
        )

        print(f"[3/3] Indexing {len(raw_lines)} footprints and copying matched graphics ...")
        catalog: list[dict[str, str | None]] = []
        copied = 0

        for raw in raw_lines:
            line = raw.removesuffix(".kicad_mod")
            if "/" in line:
                lib, name = line.split("/", 1)
            elif ":" in line:
                lib, name = line.split(":", 1)
            else:
                lib, name = "General", line

            lib_clean = lib.removesuffix(".pretty")
            fp_id = f"{lib_clean}:{name}"

            src = img_map.get(fp_id) or img_map.get(name)
            rel_img: str | None = None
            if src and src.exists():
                safe_name = f"{lib_clean}__{src.name}"
                dst = IMG_OUT_DIR / safe_name
                shutil.copy2(src, dst)
                rel_img = f"images/{safe_name}"
                copied += 1

            catalog.append(
                {
                    "id": fp_id,
                    "name": name,
                    "library": lib_clean,
                    "image": rel_img,
                }
            )

        INDEX_FILE.write_text(
            json.dumps(
                {
                    "source": "Part-DB (kicad-library-lists & kicad-footprint-images)",
                    "count": len(catalog),
                    "matched_images": copied,
                    "footprints": catalog,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    print(f"Done! Indexed {len(catalog)} footprints, copied {copied} graphics to {TARGET_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
