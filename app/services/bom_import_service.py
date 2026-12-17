"""Multi-format BOM parser (KiCad XML/Netlist/CSV, EasyEDA CSV/TSV, generic CSV/XLSX) and inventory availability matcher."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Item, Project, RestockStatus, utcnow
from app.services.inventory_service import InventoryService, ItemSummaryView
from app.services.project_service import AvailabilityStatus, ProjectService

BomFormatName = Literal["kicad_xml", "kicad_netlist", "easyeda_csv", "kicad_csv", "csv", "xlsx"]
MatchBasis = Literal["manual", "mpn", "code", "name", "footprint_value", "value", "unmatched"]

MAX_BOM_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 15 * 1024 * 1024
MAX_BOM_ROWS = 2000
STAGED_TTL_SECONDS = 1800
MAX_STAGED_ENTRIES = 40

BOM_IMPORTABLE_FIELDS: tuple[tuple[str, str], ...] = (
    ("ignore", "— Ignore —"),
    ("reference", "Reference / Designator"),
    ("value", "Value / Comment / Part Name"),
    ("footprint", "Footprint / Package"),
    ("mpn", "MPN / Supplier Part #"),
    ("quantity", "Quantity"),
    ("manufacturer", "Manufacturer"),
    ("dnp", "DNP / Exclude"),
)

_HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "reference": (
        "reference",
        "references",
        "ref",
        "refs",
        "designator",
        "designators",
        "refdes",
        "part reference",
        "component reference",
    ),
    "value": (
        "value",
        "val",
        "comment",
        "part",
        "part name",
        "component",
        "device",
        "name",
        "designation",
        "title",
    ),
    "footprint": (
        "footprint",
        "pcb footprint",
        "package",
        "case",
        "housing",
        "footprint_name",
    ),
    "mpn": (
        "mpn",
        "manufacturer part",
        "manufacturer part number",
        "manufacturer_part_number",
        "mfg part",
        "mfg part #",
        "mfg_pn",
        "mfr part",
        "mfr. part #",
        "mfr part #",
        "part number",
        "part_number",
        "partnumber",
        "pn",
        "lcsc",
        "lcsc part",
        "lcsc part #",
        "lcsc part number",
        "supplier part",
    ),
    "quantity": (
        "quantity",
        "qty",
        "qty.",
        "qnty",
        "count",
        "amount",
        "required",
        "required_quantity",
        "pieces",
        "pcs",
    ),
    "manufacturer": (
        "manufacturer",
        "mfg",
        "mfr",
        "brand",
        "vendor",
        "maker",
    ),
    "dnp": (
        "dnp",
        "do not populate",
        "do_not_populate",
        "exclude from bom",
        "exclude_from_bom",
    ),
}

_PACKAGE_TOKEN_RE = re.compile(
    r"\b(0201|0402|0603|0805|1206|1210|1812|2010|2512|"
    r"sot-?23(?:-\d+)?|sot-?223|sot-?89|"
    r"soic-?\d+|sop-?\d+|ssop-?\d+|tssop-?\d+|msop-?\d+|"
    r"qfp-?\d+|lqfp-?\d+|tqfp-?\d+|qfn-?\d+|dfn-?\d+|"
    r"dip-?\d+|pdip-?\d+|to-?92|to-?220|to-?252|to-?263)\b",
    re.IGNORECASE,
)


@dataclass
class StagedBomImport:
    token: str
    project_id: int
    filename: str
    detected_format: BomFormatName
    headers: list[str]
    raw_rows: list[dict[str, str]]
    suggested_mapping: dict[str, str]
    created_at: float = field(default_factory=time.time)


@dataclass
class BomPreviewLine:
    row_index: int
    reference: str
    value: str
    footprint: str
    mpn: str
    manufacturer: str
    required_quantity: float
    matched_item_id: int | None
    matched_item_code: str | None
    matched_item_name: str | None
    match_basis: MatchBasis
    available_quantity: float
    shortage_quantity: float
    status: AvailabilityStatus
    unit: str = "pcs"
    on_restock_list: bool = False


@dataclass
class BomImportPreview:
    staged: StagedBomImport
    active_mapping: dict[str, str]
    lines: list[BomPreviewLine]
    skipped_dnp_count: int = 0

    @property
    def ok_count(self) -> int:
        return sum(1 for ln in self.lines if ln.status == "ok")

    @property
    def partial_count(self) -> int:
        return sum(1 for ln in self.lines if ln.status == "partial")

    @property
    def missing_count(self) -> int:
        return sum(1 for ln in self.lines if ln.status == "missing")

    @property
    def matched_count(self) -> int:
        return sum(1 for ln in self.lines if ln.matched_item_id is not None)

    @property
    def unmatched_count(self) -> int:
        return sum(1 for ln in self.lines if ln.matched_item_id is None)

    @property
    def shortage_count(self) -> int:
        return sum(1 for ln in self.lines if ln.shortage_quantity > 0)


@dataclass
class BomImportCommitResult:
    added_to_bom: int = 0
    flagged_restock: int = 0
    created_items: int = 0


_STAGED_CACHE: dict[str, StagedBomImport] = {}


def _normalize_header_key(header: str) -> str:
    clean = (header or "").strip().lstrip("\ufeff").lower()
    clean = re.sub(r"[\s\-_/]+", " ", clean)
    return clean.strip()


def suggest_bom_column_mapping(headers: list[str]) -> dict[str, str]:
    """Auto-detect canonical BOM fields (`reference`, `value`, `footprint`, `mpn`, `quantity`, etc.)."""
    mapping: dict[str, str] = {}
    used_targets: set[str] = set()

    # Pass 1: exact normalized header matches
    for col in headers:
        norm = _normalize_header_key(col)
        assigned = "ignore"
        for target, synonyms in _HEADER_SYNONYMS.items():
            if target in used_targets:
                continue
            if norm in synonyms:
                assigned = target
                used_targets.add(target)
                break
        mapping[col] = assigned

    # Pass 2: substring matches for still-unmapped canonical fields
    for col in headers:
        if mapping.get(col) != "ignore":
            continue
        norm = _normalize_header_key(col)
        if not norm:
            continue
        for target, synonyms in _HEADER_SYNONYMS.items():
            if target in used_targets:
                continue
            if any(len(syn) >= 3 and syn in norm for syn in synonyms):
                mapping[col] = target
                used_targets.add(target)
                break

    # Fallback: if 'value' was not found, allow 'description' to act as value
    if "value" not in used_targets:
        for col in headers:
            if mapping.get(col) == "ignore" and "desc" in _normalize_header_key(col):
                mapping[col] = "value"
                used_targets.add("value")
                break

    return mapping


def _is_dnp_truthy(raw: str) -> bool:
    norm = (raw or "").strip().lower()
    return norm in ("1", "true", "yes", "dnp", "exclude", "do not populate", "x")


def _derive_quantity(raw_qty: str, raw_ref: str) -> float:
    txt = (raw_qty or "").strip().replace(",", ".")
    if txt:
        m = re.search(r"[-+]?\d*\.?\d+", txt)
        if m:
            try:
                val = float(m.group(0))
                if val > 0:
                    return val
            except ValueError:
                pass

    ref_txt = (raw_ref or "").strip()
    if not ref_txt:
        return 1.0
    tokens = [t.strip() for t in re.split(r"[,;\s]+", ref_txt) if t.strip()]
    total = 0
    for tok in tokens:
        rng = re.fullmatch(r"([A-Za-z]+)(\d+)\s*[-–]\s*\1?(\d+)", tok)
        if rng:
            start_n, end_n = int(rng.group(2)), int(rng.group(3))
            if end_n >= start_n and (end_n - start_n) < 500:
                total += (end_n - start_n) + 1
                continue
        total += 1
    return float(max(1, total))


def _normalize_elec_value(raw: str) -> str:
    txt = (raw or "").strip().lower()
    if not txt:
        return ""
    txt = txt.replace("ω", "ohm").replace("µ", "u").replace("μ", "u")
    txt = re.sub(r"\bohms?\b", "", txt)
    txt = re.sub(r"\s+", "", txt)
    # Normalize trailing 'r' or 'f' on clear numeric passives like 10k -> 10k, 100nf -> 100nf
    return txt.strip("_-.,")


def _extract_footprint_tokens(raw_fp: str) -> set[str]:
    clean = (raw_fp or "").strip()
    if not clean:
        return set()
    tokens: set[str] = set()
    low = clean.lower()
    tokens.add(low)
    if ":" in low:
        tokens.add(low.split(":", 1)[1].strip())
    for m in _PACKAGE_TOKEN_RE.finditer(clean):
        pkg = re.sub(r"-", "", m.group(1).lower())
        tokens.add(pkg)
        tokens.add(m.group(1).lower())
    # Also capture metric/imperial SMD sizes like R_0603_1608Metric -> 0603
    for m_smd in re.finditer(r"(?:^|[_\-\s])(0201|0402|0603|0805|1206|1210|2010|2512)(?:[_\-\s]|$)", low):
        tokens.add(m_smd.group(1))
    return {t for t in tokens if t}


def _decode_text_bytes(raw_bytes: bytes) -> str:
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16", errors="replace")
    if b"\x00" in raw_bytes[:200]:
        try:
            return raw_bytes.decode("utf-16-le")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _find_header_row_index(matrix: list[list[str]]) -> int:
    all_synonyms: set[str] = set()
    for syns in _HEADER_SYNONYMS.values():
        all_synonyms.update(syns)

    best_idx = 0
    best_score = -1
    for idx, row in enumerate(matrix[:15]):
        non_empty = [c.strip() for c in row if c and c.strip()]
        if not non_empty:
            continue
        hits = sum(1 for cell in non_empty if _normalize_header_key(cell) in all_synonyms)
        score = hits * 10 + min(len(non_empty), 8)
        if hits >= 2 and score > best_score:
            best_score = score
            best_idx = idx
        elif best_score < 0 and len(non_empty) >= 2:
            best_idx = idx
            best_score = len(non_empty)
    return best_idx


def _matrix_to_rows(matrix: list[list[str]]) -> tuple[list[str], list[dict[str, str]]]:
    cleaned_matrix = [
        [str(cell or "").strip() for cell in row]
        for row in matrix
        if any(str(cell or "").strip() for cell in row)
    ]
    if not cleaned_matrix:
        raise ValueError("empty_bom_file")

    hdr_idx = _find_header_row_index(cleaned_matrix)
    raw_headers = cleaned_matrix[hdr_idx]
    headers: list[str] = []
    seen: dict[str, int] = {}
    for col_i, h in enumerate(raw_headers):
        label = h.strip().lstrip("\ufeff") or f"Column_{col_i + 1}"
        if label in seen:
            seen[label] += 1
            label = f"{label}_{seen[label]}"
        else:
            seen[label] = 1
        headers.append(label)

    rows: list[dict[str, str]] = []
    for data_row in cleaned_matrix[hdr_idx + 1 : hdr_idx + 1 + MAX_BOM_ROWS]:
        if not any(c.strip() for c in data_row):
            continue
        row_dict: dict[str, str] = {}
        for col_i, h in enumerate(headers):
            row_dict[h] = data_row[col_i].strip() if col_i < len(data_row) else ""
        rows.append(row_dict)

    if not rows:
        raise ValueError("empty_bom_file")
    return headers, rows


def _parse_delimited_bom(raw_bytes: bytes) -> tuple[BomFormatName, list[str], list[dict[str, str]]]:
    text = _decode_text_bytes(raw_bytes)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("empty_bom_file")

    sample = "\n".join(lines[:10])
    tab_cnt = sample.count("\t")
    semi_cnt = sample.count(";")
    comma_cnt = sample.count(",")
    if tab_cnt > max(semi_cnt, comma_cnt):
        delimiter = "\t"
    elif semi_cnt > comma_cnt:
        delimiter = ";"
    else:
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            delimiter = dialect.delimiter
        except csv.Error:
            delimiter = ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    matrix = [list(r) for r in reader]
    headers, rows = _matrix_to_rows(matrix)

    norm_hdrs = {_normalize_header_key(h) for h in headers}
    if "designator" in norm_hdrs and ("comment" in norm_hdrs or "lcsc part" in norm_hdrs or "manufacturer part" in norm_hdrs):
        fmt: BomFormatName = "easyeda_csv"
    elif "reference" in norm_hdrs and "footprint" in norm_hdrs and "value" in norm_hdrs:
        fmt = "kicad_csv"
    else:
        fmt = "csv"
    return fmt, headers, rows


def _col_letters_to_index(cell_ref: str) -> int:
    m = re.match(r"^([A-Za-z]+)", cell_ref or "")
    if not m:
        return -1
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_xlsx_bom(raw_bytes: bytes) -> tuple[BomFormatName, list[str], list[dict[str, str]]]:
    """Dependency-free OOXML (.xlsx) first-sheet reader using Python's stdlib zipfile + ElementTree."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid_xlsx_file") from exc

    with zf:
        total_uncompressed = sum(info.file_size for info in zf.infolist())
        if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ValueError("upload_too_large")

        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts: list[str] = []
                    for t_el in si.iter():
                        if (t_el.tag.endswith("}t") or t_el.tag == "t") and t_el.text:
                            parts.append(t_el.text)
                    shared_strings.append("".join(parts))

        sheet_path = "xl/worksheets/sheet1.xml"
        if sheet_path not in names:
            candidates = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
            if not candidates:
                raise ValueError("invalid_xlsx_file")
            sheet_path = candidates[0]

        ws_root = ET.fromstring(zf.read(sheet_path))
        matrix: list[list[str]] = []
        for row_el in ws_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_cells: list[str] = []
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                col_idx = _col_letters_to_index(c_el.attrib.get("r", ""))
                if col_idx < 0:
                    col_idx = len(row_cells)
                if col_idx > 128:
                    continue
                while len(row_cells) <= col_idx:
                    row_cells.append("")

                cell_type = c_el.attrib.get("t", "")
                val_text = ""
                if cell_type == "inlineStr":
                    parts = [
                        t_el.text
                        for t_el in c_el.iter()
                        if (t_el.tag.endswith("}t") or t_el.tag == "t") and t_el.text
                    ]
                    val_text = "".join(parts)
                else:
                    v_el = next(
                        (ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"),
                        None,
                    )
                    raw_v = (v_el.text or "") if v_el is not None else ""
                    if cell_type == "s" and raw_v.isdigit():
                        s_idx = int(raw_v)
                        val_text = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                    elif cell_type == "b":
                        val_text = "true" if raw_v == "1" else "false"
                    else:
                        val_text = raw_v
                row_cells[col_idx] = val_text.strip()
            matrix.append(row_cells)
            if len(matrix) >= MAX_BOM_ROWS + 20:
                break

    headers, rows = _matrix_to_rows(matrix)
    return "xlsx", headers, rows


def _consolidate_component_records(records: list[dict[str, str]]) -> tuple[list[str], list[dict[str, str]]]:
    """Consolidate per-designator KiCad XML / Netlist `<comp>` entries into grouped BOM rows."""
    headers = ["Reference", "Value", "Footprint", "MPN", "Manufacturer", "Quantity", "DNP"]
    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for rec in records:
        ref = (rec.get("Reference") or "").strip()
        val = (rec.get("Value") or "").strip()
        fp = (rec.get("Footprint") or "").strip()
        mpn = (rec.get("MPN") or "").strip()
        mfg = (rec.get("Manufacturer") or "").strip()
        dnp = (rec.get("DNP") or "").strip()
        key = (mpn.lower(), val.lower(), fp.lower(), dnp.lower())
        if key not in grouped:
            grouped[key] = {
                "refs": [ref] if ref else [],
                "Value": val,
                "Footprint": fp,
                "MPN": mpn,
                "Manufacturer": mfg,
                "count": 1,
                "DNP": dnp,
            }
        else:
            entry = grouped[key]
            if ref:
                entry["refs"].append(ref)
            entry["count"] += 1
            if mfg and not entry["Manufacturer"]:
                entry["Manufacturer"] = mfg

    rows: list[dict[str, str]] = []
    for entry in grouped.values():
        rows.append(
            {
                "Reference": ", ".join(entry["refs"]),
                "Value": entry["Value"],
                "Footprint": entry["Footprint"],
                "MPN": entry["MPN"],
                "Manufacturer": entry["Manufacturer"],
                "Quantity": str(entry["count"]),
                "DNP": entry["DNP"],
            }
        )
    if not rows:
        raise ValueError("empty_bom_file")
    return headers, rows


def _parse_kicad_xml_bom(raw_bytes: bytes) -> tuple[BomFormatName, list[str], list[dict[str, str]]]:
    text = _decode_text_bytes(raw_bytes)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("invalid_kicad_xml") from exc

    records: list[dict[str, str]] = []
    for comp in root.iter():
        tag_bare = comp.tag.rsplit("}", 1)[-1]
        if tag_bare != "comp":
            continue
        ref = (comp.attrib.get("ref") or "").strip()
        val = ""
        fp = ""
        fields_map: dict[str, str] = {}

        for child in comp:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag == "value":
                val = (child.text or "").strip()
            elif ctag == "footprint":
                fp = (child.text or "").strip()
            elif ctag == "fields":
                for f_el in child:
                    if f_el.tag.rsplit("}", 1)[-1] == "field":
                        fname = _normalize_header_key(f_el.attrib.get("name", ""))
                        if fname:
                            fields_map[fname] = (f_el.text or "").strip()
            elif ctag == "property":
                pname = _normalize_header_key(child.attrib.get("name", ""))
                pval = (child.attrib.get("value") or "").strip()
                if pname:
                    fields_map[pname] = pval

        mpn = ""
        for syn in _HEADER_SYNONYMS["mpn"]:
            if fields_map.get(syn):
                mpn = fields_map[syn]
                break
        mfg = ""
        for syn in _HEADER_SYNONYMS["manufacturer"]:
            if fields_map.get(syn):
                mfg = fields_map[syn]
                break
        dnp = ""
        for syn in _HEADER_SYNONYMS["dnp"]:
            if syn in fields_map:
                dnp = fields_map[syn] or "1"
                break

        records.append(
            {
                "Reference": ref,
                "Value": val,
                "Footprint": fp,
                "MPN": mpn,
                "Manufacturer": mfg,
                "DNP": dnp,
            }
        )

    headers, rows = _consolidate_component_records(records)
    return "kicad_xml", headers, rows


def _tokenize_sexpr(text: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch in ("(", ")"):
            tokens.append(ch)
            i += 1
        elif ch == '"':
            buf: list[str] = []
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                elif c == '"':
                    i += 1
                    break
                else:
                    buf.append(c)
                    i += 1
            tokens.append("".join(buf))
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in ("(", ")", '"'):
                i += 1
            tokens.append(text[start:i])
    return tokens


def _parse_sexpr_tree(tokens: list[str]) -> Any:
    stack: list[list[Any]] = [[]]
    for tok in tokens:
        if tok == "(":
            new_list: list[Any] = []
            stack[-1].append(new_list)
            stack.append(new_list)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok)
    return stack[0][0] if stack[0] else []


def _parse_kicad_netlist_bom(raw_bytes: bytes) -> tuple[BomFormatName, list[str], list[dict[str, str]]]:
    text = _decode_text_bytes(raw_bytes)
    tree = _parse_sexpr_tree(_tokenize_sexpr(text))
    if not isinstance(tree, list) or not tree or tree[0] != "export":
        raise ValueError("invalid_kicad_netlist")

    records: list[dict[str, str]] = []
    for section in tree[1:]:
        if not isinstance(section, list) or not section or section[0] != "components":
            continue
        for comp in section[1:]:
            if not isinstance(comp, list) or not comp or comp[0] != "comp":
                continue
            ref = ""
            val = ""
            fp = ""
            fields_map: dict[str, str] = {}
            for node in comp[1:]:
                if not isinstance(node, list) or len(node) < 2:
                    continue
                head = str(node[0])
                if head == "ref":
                    ref = str(node[1]).strip()
                elif head == "value":
                    val = str(node[1]).strip()
                elif head == "footprint":
                    fp = str(node[1]).strip()
                elif head == "property":
                    pname = ""
                    pval = ""
                    for sub in node[1:]:
                        if isinstance(sub, list) and len(sub) >= 2:
                            if sub[0] == "name":
                                pname = _normalize_header_key(str(sub[1]))
                            elif sub[0] == "value":
                                pval = str(sub[1]).strip()
                    if pname:
                        fields_map[pname] = pval
                elif head == "fields":
                    for f_node in node[1:]:
                        if isinstance(f_node, list) and f_node and f_node[0] == "field":
                            fname = ""
                            fval = ""
                            for part in f_node[1:]:
                                if isinstance(part, list) and len(part) >= 2 and part[0] == "name":
                                    fname = _normalize_header_key(str(part[1]))
                                elif isinstance(part, str):
                                    fval = part.strip()
                            if fname:
                                fields_map[fname] = fval

            mpn = next((fields_map[s] for s in _HEADER_SYNONYMS["mpn"] if fields_map.get(s)), "")
            mfg = next((fields_map[s] for s in _HEADER_SYNONYMS["manufacturer"] if fields_map.get(s)), "")
            dnp = next((fields_map[s] or "1" for s in _HEADER_SYNONYMS["dnp"] if s in fields_map), "")
            records.append(
                {
                    "Reference": ref,
                    "Value": val,
                    "Footprint": fp,
                    "MPN": mpn,
                    "Manufacturer": mfg,
                    "DNP": dnp,
                }
            )

    headers, rows = _consolidate_component_records(records)
    return "kicad_netlist", headers, rows


class BomImportService:
    """Parse multi-EDA BOM files, match against local BEAKER inventory, and import or restock."""

    @staticmethod
    def clear_staged_cache() -> None:
        _STAGED_CACHE.clear()

    @staticmethod
    def parse_bom_bytes(
        filename: str,
        raw_bytes: bytes,
    ) -> tuple[BomFormatName, list[str], list[dict[str, str]]]:
        if not raw_bytes:
            raise ValueError("empty_bom_file")
        if len(raw_bytes) > MAX_BOM_UPLOAD_BYTES:
            raise ValueError("upload_too_large")

        ext = Path(filename or "bom.csv").suffix.lower()
        head_strip = raw_bytes[:512].lstrip()

        if ext == ".xlsx" or raw_bytes[:4] == b"PK\x03\x04":
            return _parse_xlsx_bom(raw_bytes)
        if ext == ".xml" or head_strip.startswith(b"<?xml") or head_strip.startswith(b"<export"):
            return _parse_kicad_xml_bom(raw_bytes)
        if ext == ".net" or head_strip.startswith(b"(export"):
            return _parse_kicad_netlist_bom(raw_bytes)
        if ext in (".csv", ".tsv", ".txt", ""):
            return _parse_delimited_bom(raw_bytes)
        raise ValueError("unsupported_bom_format")

    @classmethod
    def stage_upload(
        cls,
        *,
        project_id: int,
        filename: str,
        raw_bytes: bytes,
    ) -> StagedBomImport:
        now = time.time()
        expired = [k for k, v in _STAGED_CACHE.items() if (now - v.created_at) > STAGED_TTL_SECONDS]
        for k in expired:
            _STAGED_CACHE.pop(k, None)
        while len(_STAGED_CACHE) >= MAX_STAGED_ENTRIES:
            oldest_key = min(_STAGED_CACHE, key=lambda k: _STAGED_CACHE[k].created_at)
            _STAGED_CACHE.pop(oldest_key, None)

        fmt, headers, raw_rows = cls.parse_bom_bytes(filename, raw_bytes)
        suggested = suggest_bom_column_mapping(headers)
        token = uuid.uuid4().hex
        staged = StagedBomImport(
            token=token,
            project_id=project_id,
            filename=Path(filename or "bom.csv").name[:180],
            detected_format=fmt,
            headers=headers,
            raw_rows=raw_rows,
            suggested_mapping=suggested,
            created_at=now,
        )
        _STAGED_CACHE[token] = staged
        return staged

    @staticmethod
    def get_staged(token: str, project_id: int | None = None) -> StagedBomImport | None:
        staged = _STAGED_CACHE.get((token or "").strip())
        if staged is None:
            return None
        if (time.time() - staged.created_at) > STAGED_TTL_SECONDS:
            _STAGED_CACHE.pop(staged.token, None)
            return None
        if project_id is not None and staged.project_id != project_id:
            return None
        return staged

    @staticmethod
    def _match_row_against_inventory(
        *,
        mpn: str,
        value: str,
        footprint: str,
        summaries: list[ItemSummaryView],
    ) -> tuple[ItemSummaryView | None, MatchBasis]:
        clean_mpn = (mpn or "").strip().lower()
        clean_val = (value or "").strip()
        clean_val_low = clean_val.lower()
        norm_val = _normalize_elec_value(clean_val)
        fp_tokens = _extract_footprint_tokens(footprint)

        # 1. Exact MPN or BEAKER Item Code match
        if clean_mpn and len(clean_mpn) >= 2:
            for s in summaries:
                attrs = s.item.attributes or {}
                item_mpn = str(attrs.get("mpn") or "").strip().lower()
                item_lcsc = str(attrs.get("lcsc") or "").strip().lower()
                item_code = (s.item.code or "").strip().lower()
                if clean_mpn in (item_mpn, item_lcsc) and clean_mpn:
                    return s, "mpn"
                if item_code and clean_mpn == item_code:
                    return s, "code"

        # 2. Exact Item Name match (against MPN or Value)
        for probe in (clean_mpn, clean_val_low):
            if not probe or len(probe) < 2:
                continue
            for s in summaries:
                if s.item.name.strip().lower() == probe:
                    return s, "name"

        # 3. Combined Value + Footprint / Package match (e.g. Value=10k + Footprint=R_0603_1608Metric)
        if norm_val and fp_tokens:
            for s in summaries:
                attrs = s.item.attributes or {}
                it_val = _normalize_elec_value(str(attrs.get("value") or ""))
                it_fp_raw = f"{attrs.get('footprint') or ''} {attrs.get('package') or ''} {s.item.name}"
                it_fp_tokens = _extract_footprint_tokens(it_fp_raw)
                fp_overlap = bool(fp_tokens & it_fp_tokens)
                if not fp_overlap:
                    continue
                if it_val and it_val == norm_val:
                    return s, "footprint_value"
                # Also check value token inside item name (e.g. "10k 0603 SMD Resistor")
                name_norm_tokens = {
                    _normalize_elec_value(tok)
                    for tok in re.split(r"[\s,/()\-]+", s.item.name)
                    if tok.strip()
                }
                if norm_val in name_norm_tokens:
                    return s, "footprint_value"

        # 4. Unambiguous Value or MPN substring match
        if clean_mpn and len(clean_mpn) >= 4:
            mpn_hits = [
                s
                for s in summaries
                if clean_mpn in str((s.item.attributes or {}).get("mpn") or "").lower()
                or clean_mpn in s.item.name.lower()
            ]
            if len(mpn_hits) == 1:
                return mpn_hits[0], "mpn"

        if norm_val and len(norm_val) >= 2 and not fp_tokens:
            val_hits = [
                s
                for s in summaries
                if _normalize_elec_value(str((s.item.attributes or {}).get("value") or "")) == norm_val
            ]
            if len(val_hits) == 1:
                return val_hits[0], "value"

        return None, "unmatched"

    @classmethod
    async def evaluate_preview(
        cls,
        session: AsyncSession,
        staged: StagedBomImport,
        *,
        mapping_override: dict[str, str] | None = None,
        locale: str = "en",
    ) -> BomImportPreview:
        valid_targets = {k for k, _ in BOM_IMPORTABLE_FIELDS}
        active_mapping: dict[str, str] = {}
        source_map = mapping_override if mapping_override else staged.suggested_mapping
        for hdr in staged.headers:
            chosen = (source_map.get(hdr) or "ignore").strip().lower()
            active_mapping[hdr] = chosen if chosen in valid_targets else "ignore"

        summaries = await InventoryService.search_items(session, locale=locale)
        lines: list[BomPreviewLine] = []
        skipped_dnp = 0

        for idx, raw_row in enumerate(staged.raw_rows):
            extracted: dict[str, list[str]] = {}
            for hdr, target in active_mapping.items():
                if target == "ignore":
                    continue
                cell = (raw_row.get(hdr) or "").strip()
                if cell:
                    extracted.setdefault(target, []).append(cell)

            dnp_val = " ".join(extracted.get("dnp", []))
            if _is_dnp_truthy(dnp_val):
                skipped_dnp += 1
                continue

            ref = ", ".join(extracted.get("reference", []))
            val = " ".join(extracted.get("value", []))
            fp = " ".join(extracted.get("footprint", []))
            mpn = " ".join(extracted.get("mpn", []))
            mfg = " ".join(extracted.get("manufacturer", []))
            qty_raw = " ".join(extracted.get("quantity", []))

            if not any((ref, val, mpn)):
                continue

            req_qty = _derive_quantity(qty_raw, ref)
            matched_summary, basis = cls._match_row_against_inventory(
                mpn=mpn,
                value=val,
                footprint=fp,
                summaries=summaries,
            )

            if matched_summary is not None and matched_summary.item.id is not None:
                avail = max(0.0, float(matched_summary.total_quantity or 0.0))
                shortage = max(0.0, req_qty - avail)
                if avail >= req_qty:
                    st: AvailabilityStatus = "ok"
                elif avail > 0:
                    st = "partial"
                else:
                    st = "missing"
                lines.append(
                    BomPreviewLine(
                        row_index=idx,
                        reference=ref,
                        value=val,
                        footprint=fp,
                        mpn=mpn,
                        manufacturer=mfg,
                        required_quantity=req_qty,
                        matched_item_id=int(matched_summary.item.id),
                        matched_item_code=matched_summary.item.code or f"#{matched_summary.item.id}",
                        matched_item_name=matched_summary.item.name,
                        match_basis=basis,
                        available_quantity=avail,
                        shortage_quantity=shortage,
                        status=st,
                        unit=matched_summary.item.unit or "pcs",
                        on_restock_list=matched_summary.item.restock_status != RestockStatus.OK,
                    )
                )
            else:
                lines.append(
                    BomPreviewLine(
                        row_index=idx,
                        reference=ref,
                        value=val,
                        footprint=fp,
                        mpn=mpn,
                        manufacturer=mfg,
                        required_quantity=req_qty,
                        matched_item_id=None,
                        matched_item_code=None,
                        matched_item_name=None,
                        match_basis="unmatched",
                        available_quantity=0.0,
                        shortage_quantity=req_qty,
                        status="missing",
                        unit="pcs",
                        on_restock_list=False,
                    )
                )

        return BomImportPreview(
            staged=staged,
            active_mapping=active_mapping,
            lines=lines,
            skipped_dnp_count=skipped_dnp,
        )

    @classmethod
    async def commit_preview(
        cls,
        session: AsyncSession,
        *,
        project: Project,
        preview: BomImportPreview,
        selected_rows: set[int] | None = None,
        manual_item_overrides: dict[int, str] | None = None,
        action_mode: Literal["import_bom", "push_missing_restock"] = "import_bom",
        create_missing_items: bool = False,
        flag_shortages_on_restock: bool = False,
        user_id: int | None = None,
    ) -> BomImportCommitResult:
        assert project.id is not None
        result = BomImportCommitResult()
        overrides = manual_item_overrides or {}

        for ln in preview.lines:
            if selected_rows is not None and ln.row_index not in selected_rows:
                continue

            target_item: Item | None = None
            override_ref = (overrides.get(ln.row_index) or "").strip()
            if override_ref:
                target_item = await ProjectService.resolve_item_reference(session, override_ref)
            elif ln.matched_item_id is not None:
                target_item = await session.get(Item, ln.matched_item_id)

            # Recompute real shortage if user manually overrode the item
            shortage = ln.shortage_quantity
            if target_item is not None and target_item.id is not None and target_item.id != ln.matched_item_id:
                sum_view = await InventoryService.get_item_summary(session, target_item.id)
                avail_now = max(0.0, float(sum_view.total_quantity if sum_view else 0.0))
                shortage = max(0.0, ln.required_quantity - avail_now)

            should_create_stub = (
                target_item is None
                and (create_missing_items or action_mode == "push_missing_restock")
            )
            if should_create_stub:
                part_title_parts = [p for p in (ln.value or ln.mpn, ln.footprint.split(":")[-1] if ln.footprint else "") if p]
                part_name = " ".join(part_title_parts).strip()[:200] or ln.reference or "Imported Component"
                attrs: dict[str, Any] = {}
                if ln.mpn:
                    attrs["mpn"] = ln.mpn
                if ln.value:
                    attrs["value"] = ln.value
                if ln.footprint:
                    attrs["footprint"] = ln.footprint
                if ln.manufacturer:
                    attrs["manufacturer"] = ln.manufacturer

                target_item = await InventoryService.create_item(
                    session,
                    name=part_name,
                    user_id=int(user_id if (user_id and user_id > 0) else project.owner_user_id),
                    plugin_type="electronics",
                    description=f"Imported from BOM ({preview.staged.filename})",
                    unit="pcs",
                    min_quantity=ln.required_quantity if (action_mode == "push_missing_restock" or flag_shortages_on_restock) else 0.0,
                    attributes=attrs,
                )
                shortage = ln.required_quantity
                result.created_items += 1

            if action_mode == "import_bom":
                if target_item is not None and target_item.id is not None:
                    await ProjectService.add_bom_item(
                        session,
                        project.id,
                        item_id=target_item.id,
                        required_quantity=ln.required_quantity,
                        notes=ln.reference[:255] if ln.reference else None,
                    )
                    result.added_to_bom += 1

                if flag_shortages_on_restock and target_item is not None and shortage > 0:
                    if target_item.restock_status == RestockStatus.OK:
                        target_item.restock_status = RestockStatus.NEEDED
                    note_piece = f"{project.name}: short by {shortage:g}"
                    if ln.reference:
                        note_piece += f" ({ln.reference})"
                    existing_note = (target_item.restock_note or "").strip()
                    if note_piece not in existing_note:
                        merged_note = f"{existing_note}; {note_piece}".strip("; ")
                        target_item.restock_note = merged_note[:512]
                    target_item.updated_at = utcnow()
                    await session.commit()
                    result.flagged_restock += 1

            elif action_mode == "push_missing_restock":
                if target_item is not None and target_item.id is not None and shortage > 0:
                    if target_item.restock_status == RestockStatus.OK:
                        target_item.restock_status = RestockStatus.NEEDED
                    if target_item.min_quantity <= 0:
                        target_item.min_quantity = shortage
                    note_piece = f"{project.name}: need {shortage:g}"
                    if ln.reference:
                        note_piece += f" ({ln.reference})"
                    existing_note = (target_item.restock_note or "").strip()
                    if note_piece not in existing_note:
                        merged_note = f"{existing_note}; {note_piece}".strip("; ")
                        target_item.restock_note = merged_note[:512]
                    target_item.updated_at = utcnow()
                    await session.commit()
                    result.flagged_restock += 1

                    # Also ensure the item is linked on the project BOM so tracking stays connected
                    await ProjectService.add_bom_item(
                        session,
                        project.id,
                        item_id=target_item.id,
                        required_quantity=ln.required_quantity,
                        notes=ln.reference[:255] if ln.reference else None,
                    )
                    result.added_to_bom += 1

        _STAGED_CACHE.pop(preview.staged.token, None)
        return result
