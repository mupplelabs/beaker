from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Literal
import unicodedata

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.config import get_settings
from app.models import Category


@dataclass(frozen=True)
class SeedCategoryDef:
    slug: str
    parent_slug: str | None
    plugin_type: str
    name_en: str
    name_de: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass
class CategoryResolution:
    matched_category: Category | None
    parent_category: Category | None
    category_slug: str
    category_path: list[str]
    suggested_category_en: str | None
    suggested_category_de: str | None
    is_new_category: bool


# Extra cross-domain bilingual pairs for automatic migration/deduplication and offline fallback translation
_WORKSHOP_BILINGUAL_GLOSSARY: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("Electronics", "Elektronik", ("Electronic Components", "Elektronikbauteile", "Bauteile")),
    ("Passives", "Passive Bauteile", ("Passive Components", "Passive Bauelemente", "Passive")),
    ("Resistors", "Widerstände", ("Resistor", "Widerstand", "SMD Resistors", "SMD-Widerstände")),
    ("Capacitors", "Kondensatoren", ("Capacitor", "Kondensator", "Elko", "Elkos", "MLCC")),
    ("Inductors & Ferrites", "Spulen & Induktivitäten", ("Inductors", "Inductor", "Spulen", "Spule", "Induktivität")),
    ("Crystals & Oscillators", "Quarze & Oszillatoren", ("Crystals", "Crystal", "Quarze", "Quarz", "Oscillators", "Oszillatoren")),
    ("Semiconductors", "Halbleiter", ("Semiconductor", "Diskrete Halbleiter")),
    ("Transistors", "Transistoren", ("Transistor", "MOSFET", "MOSFETs", "BJT")),
    ("Diodes & LEDs", "Dioden & LEDs", ("Diodes", "Diode", "Dioden", "LEDs", "LED", "Leuchtdioden", "Leuchtdiode")),
    ("Integrated Circuits", "Integrierte Schaltkreise", ("Integrated Circuits (ICs)", "Integrierte Schaltkreise (ICs)", "Integrated Circuit", "Integrierter Schaltkreis", "ICs", "IC")),
    ("Analog ICs", "Analog-ICs", ("Analog IC", "Operationsverstärker", "Op-Amps", "OpAmps")),
    ("Logic ICs", "Logik-ICs", ("Logic IC", "Logikbausteine", "Digital Logic")),
    ("Power Management ICs", "Spannungsregler & Power-ICs", ("Power ICs",)),
    ("Voltage Regulators", "Spannungsregler", ("Voltage Regulator", "Linear Regulators")),
    ("Interface & Driver ICs", "Schnittstellen- & Treiber-ICs", ("Driver ICs", "Treiber-ICs", "Interface ICs")),
    ("Microcontrollers", "Mikrocontroller", ("Microcontroller", "MCU", "MCUs")),
    ("Development Boards & Modules", "Entwicklungsboards & Module", ("Development Boards", "Development Board", "Entwicklungsboards", "Entwicklungsboard")),
    ("Sensors", "Sensoren", ("Sensor", "Sensor Modules", "Sensormodule")),
    ("Environmental Sensors", "Umweltsensoren", ("Env Sensors",)),
    ("Displays & Optoelectronics", "Displays & Optoelektronik", ("Displays", "Display", "Optoelectronics", "Optoelektronik")),
    ("Electromechanical", "Elektromechanik", ("Electromechanical Components", "Elektromechanische Bauteile")),
    ("Connectors", "Steckverbinder", ("Connector", "Pin Headers", "Stiftleisten", "Klemmen")),
    ("Switches & Buttons", "Schalter & Taster", ("Switches", "Switch", "Schalter", "Buttons", "Button", "Taster")),
    ("Relays", "Relais", ("Relay",)),
    ("Power Supplies", "Netzteile", ("Power Supply", "Netzteil")),
    ("Batteries", "Batterien & Akkus", ("Battery", "Batterie", "Batterien", "Akku", "Akkus")),
    ("Cables & Wires", "Kabel & Leitungen", ("Cables", "Cable", "Kabel", "Wires", "Wire", "Leitungen", "Draht", "Drähte")),
    ("Motors & Actuators", "Motoren & Aktoren", ("Motors", "Motor", "Motoren", "Actuators", "Aktoren", "Servos")),
    ("Fuses & Protection", "Sicherungen & Schutzbauteile", ("Fuses", "Fuse", "Sicherungen", "Sicherung")),
    ("Filaments", "Filamente", ("Filament", "3D Filament", "3D-Filament")),
    ("Fasteners", "Befestigungsmaterial", ("Fastener", "Schrauben & Muttern", "Screws", "Schrauben")),
    ("Literature", "Literatur", ("Books", "Bücher", "Datasheets", "Datenblätter")),
    ("Tools", "Werkzeuge", ("Tool", "Werkzeug")),
    ("Hardware", "Hardware", ()),
    ("Timers", "Timer-ICs", ("Timer", "Timer ICs")),
)

_GERMAN_WORD_MARKERS: tuple[str, ...] = (
    "elektronik",
    "widerstand",
    "widerstände",
    "widerstaende",
    "kondensator",
    "spule",
    "induktivität",
    "halbleiter",
    "transistoren",
    "dioden",
    "leuchtdiode",
    "schaltkreis",
    "logik",
    "mikrocontroller",
    "entwicklungsboard",
    "sensoren",
    "umwelt",
    "optoelektronik",
    "elektromechanik",
    "steckverbinder",
    "stiftleiste",
    "buchse",
    "klemme",
    "schalter",
    "taster",
    "netzteil",
    "batterie",
    "akku",
    "leitung",
    "draht",
    "drähte",
    "aktoren",
    "sicherung",
    "schutz",
    "bauteil",
    "bauelement",
    "platine",
    "gehäuse",
    "zubehör",
    "werkzeug",
    "schraube",
    "mutter",
    "literatur",
    "bücher",
    "datenblätter",
    "lüfter",
    "kühlkörper",
    "spannungsregler",
    "verstärker",
    "quarz",
    "oszillator",
)

_UMLAUT_ASCII_MAP = str.maketrans(
    {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
        "Ä": "ae",
        "Ö": "oe",
        "Ü": "ue",
    }
)

_UMLAUT_BASE_MAP = str.maketrans(
    {
        "ä": "a",
        "ö": "o",
        "ü": "u",
        "ß": "ss",
    }
)


class CategoryResolverService:
    """Language-neutral bilingual Category Index seeder, resolver, and migration service."""

    @staticmethod
    def slugify_segment(raw: str) -> str:
        text_val = unicodedata.normalize("NFC", (raw or "").strip()).translate(_UMLAUT_ASCII_MAP)
        # Strip parenthetical suffixes when main label precedes them (e.g. "Integrated Circuits (ICs)" -> "integrated_circuits")
        stripped_parens = re.sub(r"\([^)]*\)", " ", text_val).strip()
        if stripped_parens:
            text_val = stripped_parens
        ascii_val = unicodedata.normalize("NFKD", text_val).encode("ascii", "ignore").decode("ascii")
        slug = re.sub(r"[^a-z0-9]+", "_", ascii_val.lower()).strip("_")
        return slug or "category"

    @classmethod
    def build_slug(
        cls,
        parent_slug: str | None,
        segment: str,
        *,
        plugin_type: str = "electronics",
    ) -> str:
        seg = cls.slugify_segment(segment)
        if parent_slug:
            p_clean = parent_slug.strip().lower().strip(".")
            if p_clean.endswith(f".{seg}") or p_clean == seg:
                return p_clean
            return f"{p_clean}.{seg}"
        return seg or (plugin_type or "electronics").strip().lower()

    @staticmethod
    def make_unique_slug(desired: str, taken: set[str]) -> str:
        base = (desired or "category").strip().lower()[:150]
        if base not in taken:
            taken.add(base)
            return base
        counter = 2
        while f"{base}_{counter}" in taken:
            counter += 1
        candidate = f"{base}_{counter}"
        taken.add(candidate)
        return candidate

    @staticmethod
    def normalize_phrase(raw: str) -> str:
        val = unicodedata.normalize("NFC", (raw or "").strip().lower())
        if not val:
            return ""
        val = val.replace("&", " ").replace("+", " ").replace("/", " ").replace("_", " ").replace("-", " ")
        val = re.sub(r"\b(and|und)\b", " ", val)
        val = re.sub(r"[^\w\säöüß]", " ", val)
        return re.sub(r"\s+", " ", val).strip()

    @classmethod
    def _stem_word(cls, word: str) -> set[str]:
        w = word.strip().lower()
        if not w:
            return set()
        forms: set[str] = {w}
        ascii_ae = w.translate(_UMLAUT_ASCII_MAP)
        base_uml = w.translate(_UMLAUT_BASE_MAP)
        forms.add(ascii_ae)

        # Explicit irregular DE/EN electronics plurals
        irregular: dict[str, tuple[str, ...]] = {
            "widerstände": ("widerstand",),
            "widerstaende": ("widerstand",),
            "widerstand": ("widerstände", "widerstaende"),
            "drähte": ("draht",),
            "draehte": ("draht",),
            "bücher": ("buch",),
            "buecher": ("buch",),
            "datenblätter": ("datenblatt",),
            "gehäuse": ("gehaeuse",),
            "relais": ("relay", "relays"),
            "ics": ("ic",),
            "leds": ("led",),
            "mcus": ("mcu",),
            "mosfets": ("mosfet",),
            "elkos": ("elko",),
        }
        if w in irregular:
            forms.update(irregular[w])

        # English plural stripping
        if len(w) > 4 and w.endswith("ies"):
            forms.add(w[:-3] + "y")
        if len(w) > 4 and w.endswith(("ches", "shes", "xes", "zes", "sses")):
            forms.add(w[:-2])
        if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
            forms.add(w[:-1])

        # German plural stripping
        if len(w) > 5 and w.endswith("oren"):
            forms.add(w[:-2])  # kondensatoren -> kondensator, transistoren -> transistor, sensoren -> sensor
        if len(w) > 6 and w.endswith(("itäten", "itaeten")):
            forms.add(re.sub(r"(itäten|itaeten)$", "ität", w))
            forms.add(re.sub(r"(itäten|itaeten)$", "itaet", w))
        if len(w) > 6 and w.endswith("ungen"):
            forms.add(w[:-2])  # sicherungen -> sicherung
        if len(w) > 4 and w.endswith("en"):
            forms.add(w[:-1])  # spulen -> spule, dioden -> diode, platinen -> platine, klemmen -> klemme
            forms.add(w[:-2])
        if len(w) > 4 and w.endswith("e"):
            forms.add(w[:-1])  # schaltkreise -> schaltkreis, bauteile -> bauteil, module -> modul, quarze -> quarz
            if base_uml != w:
                forms.add(base_uml[:-1])  # widerstände -> widerstand

        return {f for f in forms if f}

    @classmethod
    def expand_norm_variants(cls, raw: str | None) -> set[str]:
        if not raw or not raw.strip():
            return set()
        raw_clean = unicodedata.normalize("NFC", raw.strip())
        candidates = [raw_clean]

        # Extract text outside and inside parentheses: "Integrated Circuits (ICs)" -> "Integrated Circuits" + "ICs"
        outside = re.sub(r"\([^)]*\)", " ", raw_clean).strip()
        if outside and outside != raw_clean:
            candidates.append(outside)
        for inside in re.findall(r"\(([^)]+)\)", raw_clean):
            if inside.strip():
                candidates.append(inside.strip())

        variants: set[str] = set()
        for cand in candidates:
            phrase = cls.normalize_phrase(cand)
            if not phrase:
                continue
            variants.add(phrase)
            variants.add(phrase.translate(_UMLAUT_ASCII_MAP))

            words = phrase.split()
            if len(words) == 1:
                variants.update(cls._stem_word(words[0]))
            elif len(words) <= 4:
                # Stem the head/last noun and also stem all tokens for compound phrases ("SMD Resistors", "Analog-ICs")
                last_stems = cls._stem_word(words[-1])
                prefix = " ".join(words[:-1])
                for ls in last_stems:
                    variants.add(f"{prefix} {ls}".strip())
                canonical_tokens = [sorted(cls._stem_word(tok), key=len)[0] for tok in words]
                variants.add(" ".join(canonical_tokens))

        return {v for v in variants if v}

    @classmethod
    def category_match_variants(cls, cat: Category) -> set[str]:
        out: set[str] = set()
        if cat.slug:
            s_low = cat.slug.strip().lower()
            out.add(s_low)
            leaf_slug = s_low.rsplit(".", 1)[-1]
            out.add(leaf_slug)
            out.update(cls.expand_norm_variants(leaf_slug.replace("_", " ")))
        out.update(cls.expand_norm_variants(cat.name_en))
        out.update(cls.expand_norm_variants(cat.name_de))
        for alias in cat.aliases or []:
            out.update(cls.expand_norm_variants(str(alias)))
        return out

    @classmethod
    def detect_label_language(cls, label: str) -> Literal["de", "en", "both"]:
        clean = (label or "").strip()
        if not clean:
            return "en"
        # Short technical acronyms / chip families ("ESP32", "STM32", "PETG", "PLA", "OLED", "SMD", "DIP", "MOSFET")
        if re.fullmatch(r"[A-Z0-9][A-Z0-9\-/+._ ]{0,18}", clean) and any(ch.isdigit() or clean.isupper() for ch in clean):
            if clean.isupper() or any(ch.isdigit() for ch in clean):
                return "both"

        low = unicodedata.normalize("NFC", clean.lower())
        if any(ch in low for ch in "äöüß"):
            return "de"

        vars_set = cls.expand_norm_variants(clean)
        for en_lbl, de_lbl, aliases in _WORKSHOP_BILINGUAL_GLOSSARY:
            en_vars = cls.expand_norm_variants(en_lbl)
            de_vars = cls.expand_norm_variants(de_lbl)
            if vars_set & en_vars and vars_set & de_vars:
                return "both"
            if vars_set & de_vars and not (vars_set & en_vars):
                return "de"
            if vars_set & en_vars and not (vars_set & de_vars):
                return "en"

        if any(marker in low for marker in _GERMAN_WORD_MARKERS):
            return "de"
        if re.search(r"(ung|ungen|keit|heit|bauteile|platinen|klemmen|stecker|buchsen|schalter)\b", low):
            return "de"
        return "en"

    @classmethod
    def lookup_glossary_translation(cls, label: str) -> tuple[str, str, list[str]] | None:
        """Return (name_en, name_de, aliases) if `label` matches a curated seed or workshop glossary entry."""
        vars_set = cls.expand_norm_variants(label)
        if not vars_set:
            return None
        for seed in cls.load_plugin_seed_definitions():
            seed_vars = (
                cls.expand_norm_variants(seed.name_en)
                | cls.expand_norm_variants(seed.name_de)
                | set().union(*(cls.expand_norm_variants(a) for a in seed.aliases))
            )
            if vars_set & seed_vars:
                # Only match when the label corresponds directly to the primary concept, not a distinct narrower specialization
                primary_vars = cls.expand_norm_variants(seed.name_en) | cls.expand_norm_variants(seed.name_de)
                alias_exact = set().union(*(cls.expand_norm_variants(a) for a in seed.aliases))
                if vars_set & (primary_vars | alias_exact):
                    return (seed.name_en, seed.name_de or seed.name_en, list(seed.aliases))

        for en_lbl, de_lbl, aliases in _WORKSHOP_BILINGUAL_GLOSSARY:
            g_vars = (
                cls.expand_norm_variants(en_lbl)
                | cls.expand_norm_variants(de_lbl)
                | set().union(*(cls.expand_norm_variants(a) for a in aliases))
            )
            if vars_set & g_vars:
                return (en_lbl, de_lbl, list(aliases))
        return None

    @classmethod
    def load_plugin_seed_definitions(
        cls,
        repo_root: Path | None = None,
        custom_plugins_dir: Path | None = None,
    ) -> list[SeedCategoryDef]:
        settings = get_settings()
        root = repo_root or settings.repo_root
        plugins_dir = root / "plugins"
        custom_dir = custom_plugins_dir if custom_plugins_dir is not None else settings.custom_plugins_dir

        yaml_files: list[Path] = []
        if plugins_dir.exists():
            yaml_files.extend(sorted(plugins_dir.glob("*/categories.yaml")))
        if custom_dir.exists():
            yaml_files.extend(sorted(custom_dir.glob("*/categories.yaml")))
        if not yaml_files:
            return []

        raw_by_slug: dict[str, SeedCategoryDef] = {}
        for yaml_file in yaml_files:
            domain_default = yaml_file.parent.name
            try:
                doc = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue
            plugin_type = str(doc.get("plugin_type") or domain_default).strip().lower() or domain_default
            entries = doc.get("categories") or []
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                slug = str(entry.get("slug") or "").strip().lower()
                name_en = str(entry.get("name_en") or "").strip()
                if not slug or not name_en:
                    continue
                parent_raw = entry.get("parent_slug")
                parent_slug = str(parent_raw).strip().lower() if parent_raw else None
                name_de_raw = entry.get("name_de")
                name_de = str(name_de_raw).strip() if name_de_raw else None
                raw_aliases = entry.get("aliases") or []
                aliases = tuple(
                    str(a).strip() for a in raw_aliases if isinstance(a, (str, int, float)) and str(a).strip()
                )
                raw_by_slug[slug] = SeedCategoryDef(
                    slug=slug,
                    parent_slug=parent_slug,
                    plugin_type=plugin_type,
                    name_en=name_en,
                    name_de=name_de,
                    aliases=aliases,
                )

        # Topological sort: parents before children
        by_slug = raw_by_slug
        raw_defs = list(raw_by_slug.values())
        ordered: list[SeedCategoryDef] = []
        emitted: set[str] = set()

        def _emit(item: SeedCategoryDef) -> None:
            if item.slug in emitted:
                return
            if item.parent_slug and item.parent_slug in by_slug and item.parent_slug not in emitted:
                _emit(by_slug[item.parent_slug])
            emitted.add(item.slug)
            ordered.append(item)

        for d in raw_defs:
            _emit(d)
        return ordered

    @classmethod
    async def seed_all_plugins(
        cls,
        session: AsyncSession,
        repo_root: Path | None = None,
        custom_plugins_dir: Path | None = None,
    ) -> int:
        """Idempotently load all `plugins/*/categories.yaml` and `custom_plugins/*/categories.yaml` entries into `categories` (`is_system=True`)."""
        defs = cls.load_plugin_seed_definitions(
            repo_root=repo_root,
            custom_plugins_dir=custom_plugins_dir,
        )
        if not defs:
            return 0

        existing_rows = list((await session.execute(select(Category))).scalars().all())
        by_slug: dict[str, Category] = {
            c.slug.strip().lower(): c for c in existing_rows if c.slug and c.slug.strip()
        }
        taken_slugs: set[str] = set(by_slug.keys())
        touched = 0

        for d in defs:
            parent_cat = by_slug.get(d.parent_slug) if d.parent_slug else None
            parent_id = parent_cat.id if parent_cat is not None else None

            cat = by_slug.get(d.slug)
            if cat is None:
                # Check if an existing category under the same parent already matches EN/DE label
                d_vars = cls.expand_norm_variants(d.name_en) | cls.expand_norm_variants(d.name_de)
                for cand in existing_rows:
                    if cand.parent_id == parent_id and (cand.plugin_type or d.plugin_type) == d.plugin_type:
                        c_primary = cls.expand_norm_variants(cand.name_en) | cls.expand_norm_variants(cand.name_de)
                        if c_primary & d_vars:
                            cat = cand
                            break

            if cat is None:
                slug_val = cls.make_unique_slug(d.slug, taken_slugs)
                cat = Category(
                    parent_id=parent_id,
                    slug=slug_val,
                    plugin_type=d.plugin_type,
                    name_en=d.name_en,
                    name_de=d.name_de,
                    aliases=list(d.aliases),
                    is_system=True,
                )
                session.add(cat)
                await session.flush()
                existing_rows.append(cat)
                by_slug[slug_val] = cat
                touched += 1
            else:
                changed = False
                if not (cat.name_en or "").strip():
                    cat.name_en = d.name_en
                    changed = True
                if not (cat.name_de or "").strip() and d.name_de:
                    cat.name_de = d.name_de
                    changed = True
                if not cat.is_system:
                    cat.is_system = True
                    changed = True
                if cat.parent_id is None and parent_id is not None and parent_id != cat.id:
                    cat.parent_id = parent_id
                    changed = True
                merged_aliases = list(dict.fromkeys([*(cat.aliases or []), *d.aliases]))
                if merged_aliases != (cat.aliases or []):
                    cat.aliases = merged_aliases
                    changed = True
                by_slug[d.slug] = cat
                if changed:
                    touched += 1

        await session.commit()
        return touched

    @staticmethod
    def build_localized_chain(
        cat: Category,
        by_id: dict[int, Category],
        locale: str = "en",
    ) -> list[str]:
        parts: list[str] = []
        visited: set[int] = set()
        curr: Category | None = cat
        while curr is not None and curr.id is not None and curr.id not in visited:
            visited.add(curr.id)
            parts.append(curr.display_name(locale))
            curr = by_id.get(curr.parent_id) if curr.parent_id else None
        parts.reverse()
        return parts

    @classmethod
    async def build_prompt_index(
        cls,
        session: AsyncSession,
        *,
        locale: str = "en",
        plugin_type: str = "electronics",
    ) -> list[str]:
        """Return compact `slug => Localized Path (EN / DE)` lines for the LLM system prompt."""
        rows = list((await session.execute(select(Category))).scalars().all())
        filtered = [
            c
            for c in rows
            if c.id is not None and (not plugin_type or (c.plugin_type or "electronics") == plugin_type)
        ]
        by_id = {c.id: c for c in filtered if c.id is not None}
        lines: list[tuple[str, str]] = []
        for c in filtered:
            assert c.id is not None
            loc_path = " > ".join(cls.build_localized_chain(c, by_id, locale=locale))
            other_locale = "en" if (locale or "").lower().startswith("de") else "de"
            alt_leaf = c.display_name(other_locale)
            cur_leaf = c.display_name(locale)
            suffix = f" ({other_locale.upper()}: {alt_leaf})" if alt_leaf and alt_leaf != cur_leaf else ""
            lines.append((loc_path.lower(), f"- {c.slug} => {loc_path}{suffix}"))
        lines.sort(key=lambda pair: pair[0])
        return [line for _, line in lines]

    @classmethod
    def resolve_llm_category(
        cls,
        categories: list[Category],
        *,
        category_slug: str | None = None,
        category_path: list[str] | None = None,
        suggested_category_en: str | None = None,
        suggested_category_de: str | None = None,
        target_language: Literal["en", "de"] = "en",
        plugin_type: str = "electronics",
    ) -> CategoryResolution:
        """Resolve an AI-proposed category against `slug`, `name_en`, `name_de`, and `aliases` before flagging `is_new_category=True`."""
        domain_cats = [
            c
            for c in categories
            if c.id is not None and (not plugin_type or (c.plugin_type or "electronics").strip().lower() == plugin_type.strip().lower())
        ]

        by_id: dict[int, Category] = {c.id: c for c in domain_cats if c.id is not None}
        by_slug: dict[str, Category] = {
            c.slug.strip().lower(): c for c in domain_cats if c.slug and c.slug.strip()
        }
        children_map: dict[int | None, list[Category]] = {}
        variants_by_id: dict[int, set[str]] = {}
        depth_by_id: dict[int, int] = {}

        for c in domain_cats:
            assert c.id is not None
            children_map.setdefault(c.parent_id, []).append(c)
            variants_by_id[c.id] = cls.category_match_variants(c)

        for cid, c in by_id.items():
            depth_by_id[cid] = len(cls.build_localized_chain(c, by_id, locale="en"))

        def _descendants_of(parent_id: int) -> list[Category]:
            acc: list[Category] = []
            stack = list(children_map.get(parent_id, []))
            visited: set[int] = set()
            while stack:
                node = stack.pop(0)
                if node.id is None or node.id in visited:
                    continue
                visited.add(node.id)
                acc.append(node)
                stack.extend(children_map.get(node.id, []))
            acc.sort(key=lambda x: depth_by_id.get(x.id or 0, 99))
            return acc

        def _best_match(pool: list[Category], seg_text: str) -> Category | None:
            seg_vars = cls.expand_norm_variants(seg_text)
            if not seg_vars:
                return None
            # Prefer exact primary EN/DE label match over alias match, then shallowest depth
            primary_hits: list[Category] = []
            alias_hits: list[Category] = []
            for cand in pool:
                if cand.id is None:
                    continue
                prim = cls.expand_norm_variants(cand.name_en) | cls.expand_norm_variants(cand.name_de)
                if seg_vars & prim:
                    primary_hits.append(cand)
                elif seg_vars & variants_by_id.get(cand.id, set()):
                    alias_hits.append(cand)
            if primary_hits:
                primary_hits.sort(key=lambda x: depth_by_id.get(x.id or 0, 99))
                return primary_hits[0]
            if alias_hits:
                alias_hits.sort(key=lambda x: depth_by_id.get(x.id or 0, 99))
                return alias_hits[0]
            return None

        raw_parts = [str(p).strip() for p in (category_path or []) if str(p).strip()]
        clean_slug = (category_slug or "").strip().lower()

        # 1. Exact slug match first (unless raw_parts explicitly proposes a deeper unmatched leaf beneath that slug)
        if clean_slug and clean_slug in by_slug:
            slug_cat = by_slug[clean_slug]
            assert slug_cat.id is not None
            proposes_deeper_child = False
            if raw_parts:
                leaf_vars = cls.expand_norm_variants(raw_parts[-1])
                slug_cat_vars = variants_by_id.get(slug_cat.id, set())
                if leaf_vars and not (leaf_vars & slug_cat_vars):
                    # Check whether leaf matches an existing descendant of slug_cat!
                    desc_hit = _best_match(_descendants_of(slug_cat.id), raw_parts[-1])
                    if desc_hit is not None:
                        slug_cat = desc_hit
                    else:
                        proposes_deeper_child = True

            if not proposes_deeper_child:
                return CategoryResolution(
                    matched_category=slug_cat,
                    parent_category=by_id.get(slug_cat.parent_id) if slug_cat.parent_id else None,
                    category_slug=slug_cat.slug,
                    category_path=cls.build_localized_chain(slug_cat, by_id, locale=target_language),
                    suggested_category_en=slug_cat.name_en or None,
                    suggested_category_de=slug_cat.name_de,
                    is_new_category=False,
                )

        # 2. Normalized path & alias traversal (supports skipped intermediate grouping nodes e.g. Electronics -> Resistors)
        curr_parent: Category | None = None
        unmatched_idx: int | None = None

        for idx, part in enumerate(raw_parts):
            if curr_parent is None:
                hit = _best_match(children_map.get(None, []), part)
                if hit is None:
                    hit = _best_match(domain_cats, part)
            else:
                assert curr_parent.id is not None
                # Also allow duplicate consecutive self-reference if LLM repeated parent concept
                if cls.expand_norm_variants(part) & variants_by_id.get(curr_parent.id, set()):
                    continue
                hit = _best_match(children_map.get(curr_parent.id, []), part)
                if hit is None:
                    hit = _best_match(_descendants_of(curr_parent.id), part)

            if hit is not None:
                curr_parent = hit
            else:
                unmatched_idx = idx
                break

        if raw_parts and unmatched_idx is None and curr_parent is not None:
            return CategoryResolution(
                matched_category=curr_parent,
                parent_category=by_id.get(curr_parent.parent_id) if curr_parent.parent_id else None,
                category_slug=curr_parent.slug,
                category_path=cls.build_localized_chain(curr_parent, by_id, locale=target_language),
                suggested_category_en=curr_parent.name_en or None,
                suggested_category_de=curr_parent.name_de,
                is_new_category=False,
            )

        # 3. Try resolving `suggested_category_en` / `suggested_category_de` against existing categories before flagging new
        search_pool = (
            _descendants_of(curr_parent.id)
            if (curr_parent is not None and curr_parent.id is not None)
            else domain_cats
        )
        for alt_hint in (suggested_category_en, suggested_category_de):
            if alt_hint and alt_hint.strip():
                alt_hit = _best_match(search_pool, alt_hint.strip())
                if alt_hit is not None and (raw_parts is None or unmatched_idx is None or unmatched_idx == len(raw_parts) - 1):
                    return CategoryResolution(
                        matched_category=alt_hit,
                        parent_category=by_id.get(alt_hit.parent_id) if alt_hit.parent_id else None,
                        category_slug=alt_hit.slug,
                        category_path=cls.build_localized_chain(alt_hit, by_id, locale=target_language),
                        suggested_category_en=alt_hit.name_en or None,
                        suggested_category_de=alt_hit.name_de,
                        is_new_category=False,
                    )

        # 4. Genuinely new category branch
        if unmatched_idx is not None:
            new_tail = raw_parts[unmatched_idx:]
        elif raw_parts:
            new_tail = raw_parts
        else:
            fallback_leaf = (
                (suggested_category_de or suggested_category_en or "Elektronik")
                if target_language == "de"
                else (suggested_category_en or suggested_category_de or "Electronics")
            )
            new_tail = [fallback_leaf]

        # If no parent matched at all and domain root exists (e.g. "Electronics"), anchor new single leaf only if raw_parts had root
        prefix_parts = (
            cls.build_localized_chain(curr_parent, by_id, locale=target_language)
            if curr_parent is not None
            else []
        )
        final_path = prefix_parts + new_tail
        leaf_label = new_tail[-1]

        en_sugg = (suggested_category_en or "").strip() or None
        de_sugg = (suggested_category_de or "").strip() or None
        if not en_sugg and not de_sugg:
            glossary_hit = cls.lookup_glossary_translation(leaf_label)
            if glossary_hit:
                en_sugg, de_sugg, _ = glossary_hit
            else:
                detected_lang = cls.detect_label_language(leaf_label)
                if detected_lang == "both":
                    en_sugg = leaf_label
                    de_sugg = leaf_label
                elif detected_lang == "de" or target_language == "de":
                    de_sugg = leaf_label
                else:
                    en_sugg = leaf_label

        parent_slug = curr_parent.slug if curr_parent is not None else None
        if (
            clean_slug
            and clean_slug not in by_slug
            and re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", clean_slug)
            and (not parent_slug or clean_slug.startswith(f"{parent_slug}."))
        ):
            cur_slug: str | None = clean_slug
        else:
            cur_slug = parent_slug
            for idx_seg, seg in enumerate(new_tail):
                seg_for_slug = (en_sugg or de_sugg or seg) if idx_seg == len(new_tail) - 1 else seg
                cur_slug = cls.build_slug(cur_slug, seg_for_slug, plugin_type=plugin_type)

        return CategoryResolution(
            matched_category=None,
            parent_category=curr_parent,
            category_slug=cur_slug or cls.slugify_segment(leaf_label),
            category_path=final_path,
            suggested_category_en=en_sugg,
            suggested_category_de=de_sugg,
            is_new_category=True,
        )

    # ------------------------------------------------------------------
    # Idempotent SQLite Migration & Duplicate Cleanup (Alembic + init_db)
    # ------------------------------------------------------------------
    @classmethod
    def migrate_and_deduplicate_categories_sync(
        cls,
        sync_conn: Any,
        *,
        repo_root: Path | None = None,
    ) -> dict[str, int]:
        """Idempotently upgrade `categories` to the bilingual slug schema and merge DE/EN duplicates."""
        inspector = inspect(sync_conn)
        if not inspector.has_table("categories"):
            return {"migrated": 0, "merged_duplicates": 0, "reassigned_items": 0}

        existing_cols = {col["name"] for col in inspector.get_columns("categories")}
        has_legacy_name = "name" in existing_cols

        if "slug" not in existing_cols:
            sync_conn.execute(text("ALTER TABLE categories ADD COLUMN slug VARCHAR(160)"))
        if "name_en" not in existing_cols:
            sync_conn.execute(text("ALTER TABLE categories ADD COLUMN name_en VARCHAR(120) NOT NULL DEFAULT ''"))
        if "name_de" not in existing_cols:
            sync_conn.execute(text("ALTER TABLE categories ADD COLUMN name_de VARCHAR(120)"))
        if "aliases" not in existing_cols:
            sync_conn.execute(text("ALTER TABLE categories ADD COLUMN aliases JSON NOT NULL DEFAULT '[]'"))
        if "is_system" not in existing_cols:
            sync_conn.execute(text("ALTER TABLE categories ADD COLUMN is_system BOOLEAN NOT NULL DEFAULT 0"))

        select_cols = [
            "id",
            "parent_id",
            "plugin_type",
            "name" if has_legacy_name else "NULL AS name",
            "slug",
            "name_en",
            "name_de",
            "aliases",
            "is_system",
        ]
        raw_rows = sync_conn.execute(
            text(f"SELECT {', '.join(select_cols)} FROM categories ORDER BY id ASC")
        ).mappings().all()

        seed_defs = cls.load_plugin_seed_definitions(repo_root=repo_root)
        seed_by_slug = {d.slug: d for d in seed_defs}

        def _match_seed(plugin_val: str, *labels: str | None, existing_slug: str | None = None) -> SeedCategoryDef | None:
            if existing_slug and existing_slug.strip().lower() in seed_by_slug:
                return seed_by_slug[existing_slug.strip().lower()]
            combined_vars: set[str] = set()
            for lbl in labels:
                combined_vars.update(cls.expand_norm_variants(lbl))
            if not combined_vars:
                return None
            # Match primary labels first, then aliases
            for d in seed_defs:
                if d.plugin_type != plugin_val:
                    continue
                prim = cls.expand_norm_variants(d.name_en) | cls.expand_norm_variants(d.name_de)
                if combined_vars & prim:
                    return d
            for d in seed_defs:
                if d.plugin_type != plugin_val:
                    continue
                al = set().union(*(cls.expand_norm_variants(a) for a in d.aliases))
                if combined_vars & al:
                    return d
            return None

        @dataclass
        class _RowState:
            id: int
            parent_id: int | None
            plugin_type: str
            legacy_name: str
            slug: str
            name_en: str
            name_de: str | None
            aliases: list[str]
            is_system: bool
            target_parent_slug: str | None = None

        rows_by_id: dict[int, _RowState] = {}
        for r in raw_rows:
            cid = int(r["id"])
            raw_aliases = r["aliases"]
            if isinstance(raw_aliases, str):
                try:
                    parsed_al = json.loads(raw_aliases)
                except Exception:
                    parsed_al = []
            elif isinstance(raw_aliases, list):
                parsed_al = raw_aliases
            else:
                parsed_al = []
            clean_aliases = [str(a).strip() for a in parsed_al if str(a).strip()]
            rows_by_id[cid] = _RowState(
                id=cid,
                parent_id=int(r["parent_id"]) if r["parent_id"] is not None else None,
                plugin_type=(str(r["plugin_type"]).strip().lower() if r["plugin_type"] else "electronics"),
                legacy_name=str(r["name"] or "").strip(),
                slug=str(r["slug"] or "").strip().lower(),
                name_en=str(r["name_en"] or "").strip(),
                name_de=str(r["name_de"]).strip() if r["name_de"] else None,
                aliases=clean_aliases,
                is_system=bool(r["is_system"]),
            )

        # Topological order (parents before children)
        ordered_ids: list[int] = []
        visited_ids: set[int] = set()

        def _visit(cid: int) -> None:
            if cid in visited_ids or cid not in rows_by_id:
                return
            visited_ids.add(cid)
            pid = rows_by_id[cid].parent_id
            if pid is not None and pid in rows_by_id and pid != cid:
                _visit(pid)
            ordered_ids.append(cid)

        for cid in sorted(rows_by_id):
            _visit(cid)

        # Step 1: Classify EN/DE labels and compute canonical target slug for every row
        for cid in ordered_ids:
            st = rows_by_id[cid]
            parent_st = rows_by_id.get(st.parent_id) if st.parent_id else None
            parent_slug = parent_st.slug if parent_st else None

            seed_hit = _match_seed(
                st.plugin_type,
                st.name_en,
                st.name_de,
                st.legacy_name,
                existing_slug=st.slug,
            )
            # Only bind to a seed taxonomy entry when top-level or under the matching plugin tree
            if seed_hit is not None and (
                parent_slug is None
                or parent_slug == seed_hit.plugin_type
                or parent_slug.startswith(f"{seed_hit.plugin_type}.")
            ):
                prev_labels = [
                    lbl
                    for lbl in (st.legacy_name, st.name_en, st.name_de)
                    if lbl and lbl not in (seed_hit.name_en, seed_hit.name_de)
                ]
                st.slug = seed_hit.slug
                st.name_en = seed_hit.name_en
                st.name_de = seed_hit.name_de
                st.aliases = list(dict.fromkeys([*st.aliases, *seed_hit.aliases, *prev_labels]))
                st.is_system = True
                st.target_parent_slug = seed_hit.parent_slug
                continue

            raw_label = st.legacy_name or st.name_en or st.name_de or f"category_{st.id}"
            glossary_hit = cls.lookup_glossary_translation(raw_label)
            if glossary_hit is not None:
                g_en, g_de, g_aliases = glossary_hit
                if not st.name_en:
                    st.name_en = g_en
                if not st.name_de:
                    st.name_de = g_de
                # If legacy `name_en` actually contained the German label while `name_de` was unset, normalize both
                elif cls.expand_norm_variants(st.name_en) == cls.expand_norm_variants(g_de) and g_en != g_de:
                    st.name_en = g_en
                    st.name_de = g_de
                st.aliases = list(dict.fromkeys([*st.aliases, *g_aliases]))
            else:
                if not st.name_en and not st.name_de:
                    lang = cls.detect_label_language(raw_label)
                    if lang == "both":
                        st.name_en = raw_label
                        st.name_de = raw_label
                    elif lang == "de":
                        st.name_de = raw_label
                        st.name_en = ""
                    else:
                        st.name_en = raw_label
                        st.name_de = None
                elif st.name_en and not st.name_de and has_legacy_name and st.name_en == st.legacy_name:
                    lang = cls.detect_label_language(st.name_en)
                    if lang == "both":
                        st.name_de = st.name_en
                    elif lang == "de":
                        st.name_de = st.name_en
                        st.name_en = ""

            if not st.slug:
                slug_basis = st.name_en or st.name_de or raw_label
                st.slug = cls.build_slug(parent_slug, slug_basis, plugin_type=st.plugin_type)

        # Step 2: Deduplicate categories that resolved to the same (plugin_type, canonical slug)
        has_items_table = inspector.has_table("items")
        groups: dict[tuple[str, str], list[_RowState]] = {}
        for cid in sorted(rows_by_id):
            st = rows_by_id[cid]
            groups.setdefault((st.plugin_type, st.slug), []).append(st)

        merged_duplicates = 0
        reassigned_items = 0

        for (_ptype, _slug), bucket in groups.items():
            if len(bucket) <= 1:
                continue
            bucket.sort(key=lambda r: r.id)
            survivor = bucket[0]
            for dup in bucket[1:]:
                if not survivor.name_en and dup.name_en:
                    survivor.name_en = dup.name_en
                if not survivor.name_de and dup.name_de:
                    survivor.name_de = dup.name_de
                extra_aliases = [
                    lbl
                    for lbl in (dup.legacy_name, dup.name_en, dup.name_de, *dup.aliases)
                    if lbl and lbl not in (survivor.name_en, survivor.name_de)
                ]
                survivor.aliases = list(dict.fromkeys([*survivor.aliases, *extra_aliases]))
                survivor.is_system = survivor.is_system or dup.is_system
                if not survivor.target_parent_slug and dup.target_parent_slug:
                    survivor.target_parent_slug = dup.target_parent_slug

                if has_items_table:
                    res = sync_conn.execute(
                        text("UPDATE items SET category_id = :keep_id WHERE category_id = :dup_id"),
                        {"keep_id": survivor.id, "dup_id": dup.id},
                    )
                    reassigned_items += int(res.rowcount or 0)

                sync_conn.execute(
                    text(
                        "UPDATE categories SET parent_id = :keep_id "
                        "WHERE parent_id = :dup_id AND id != :keep_id"
                    ),
                    {"keep_id": survivor.id, "dup_id": dup.id},
                )
                for other in rows_by_id.values():
                    if other.parent_id == dup.id and other.id != survivor.id:
                        other.parent_id = survivor.id

                sync_conn.execute(
                    text("DELETE FROM categories WHERE id = :dup_id"),
                    {"dup_id": dup.id},
                )
                rows_by_id.pop(dup.id, None)
                merged_duplicates += 1

        # Step 3: Ensure intermediate system parent nodes exist when existing nodes belong to a seed child
        surviving_by_slug: dict[str, _RowState] = {st.slug: st for st in rows_by_id.values()}
        for st in list(rows_by_id.values()):
            p_slug = st.target_parent_slug
            chain_to_create: list[SeedCategoryDef] = []
            while p_slug and p_slug not in surviving_by_slug and p_slug in seed_by_slug:
                p_def = seed_by_slug[p_slug]
                chain_to_create.append(p_def)
                p_slug = p_def.parent_slug
            for p_def in reversed(chain_to_create):
                gp_state = surviving_by_slug.get(p_def.parent_slug) if p_def.parent_slug else None
                gp_id = gp_state.id if gp_state else None
                ins_cols = ["parent_id", "slug", "plugin_type", "name_en", "name_de", "aliases", "is_system"]
                ins_params: dict[str, Any] = {
                    "parent_id": gp_id,
                    "slug": p_def.slug,
                    "plugin_type": p_def.plugin_type,
                    "name_en": p_def.name_en,
                    "name_de": p_def.name_de,
                    "aliases": json.dumps(list(p_def.aliases), ensure_ascii=False),
                    "is_system": 1,
                }
                if has_legacy_name:
                    ins_cols.append("name")
                    ins_params["name"] = p_def.name_en
                placeholders = ", ".join(f":{k}" for k in ins_cols)
                res_ins = sync_conn.execute(
                    text(f"INSERT INTO categories ({', '.join(ins_cols)}) VALUES ({placeholders})"),
                    ins_params,
                )
                new_id = int(res_ins.lastrowid)
                created_st = _RowState(
                    id=new_id,
                    parent_id=gp_id,
                    plugin_type=p_def.plugin_type,
                    legacy_name=p_def.name_en,
                    slug=p_def.slug,
                    name_en=p_def.name_en,
                    name_de=p_def.name_de,
                    aliases=list(p_def.aliases),
                    is_system=True,
                    target_parent_slug=p_def.parent_slug,
                )
                rows_by_id[new_id] = created_st
                surviving_by_slug[p_def.slug] = created_st

        # Re-link canonical parents for seed entries without creating cycles
        for st in rows_by_id.values():
            if st.target_parent_slug is not None:
                p_st = surviving_by_slug.get(st.target_parent_slug)
                if p_st is not None and p_st.id != st.id:
                    st.parent_id = p_st.id
            elif st.slug in seed_by_slug and seed_by_slug[st.slug].parent_slug is None:
                st.parent_id = None

        # Step 4: Write canonical slugs (uniquified defensively) and bilingual metadata back
        taken_slugs: set[str] = set()
        for cid in sorted(rows_by_id):
            st = rows_by_id[cid]
            final_slug = cls.make_unique_slug(st.slug, taken_slugs)
            sync_conn.execute(
                text(
                    "UPDATE categories SET "
                    "parent_id = :parent_id, "
                    "slug = :slug, "
                    "plugin_type = :plugin_type, "
                    "name_en = :name_en, "
                    "name_de = :name_de, "
                    "aliases = :aliases, "
                    "is_system = :is_system "
                    "WHERE id = :id"
                ),
                {
                    "id": st.id,
                    "parent_id": st.parent_id,
                    "slug": final_slug,
                    "plugin_type": st.plugin_type or "electronics",
                    "name_en": st.name_en or "",
                    "name_de": st.name_de,
                    "aliases": json.dumps(st.aliases, ensure_ascii=False),
                    "is_system": 1 if st.is_system else 0,
                },
            )

        # Step 5: Drop legacy `name` column/index if present and ensure SPEC indexes exist
        if has_legacy_name:
            sync_conn.execute(text("DROP INDEX IF EXISTS ix_categories_name"))
            sync_conn.execute(text("ALTER TABLE categories DROP COLUMN name"))

        sync_conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_categories_slug ON categories(slug)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_categories_name_en ON categories(name_en)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_categories_parent_id ON categories(parent_id)"))
        sync_conn.execute(text("CREATE INDEX IF NOT EXISTS ix_categories_plugin_type ON categories(plugin_type)"))

        return {
            "migrated": len(rows_by_id),
            "merged_duplicates": merged_duplicates,
            "reassigned_items": reassigned_items,
        }
