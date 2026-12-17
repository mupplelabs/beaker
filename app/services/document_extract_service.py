"""Offline full-text extraction for cached PDF datasheets and Literature e-books (PDF / EPUB).

Uses `pymupdf` (`fitz`) or `pypdf` automatically when available, and includes a complete
dependency-free Python fallback for PDF (FlateDecode streams, ToUnicode CMaps, TJ kerning spaces,
nested literal strings, octal escapes) and EPUB (ZIP + OPF spine + XHTML parser) so SQLite FTS5
indexing runs 100% offline in `.venv` without external binaries.
"""

from __future__ import annotations

import io
import logging
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_DOCUMENT_BYTES = 35 * 1024 * 1024
MAX_EXTRACTED_CHARS = 250_000

_STREAM_RE = re.compile(rb"stream(?:\r\n|\n|\r)(.*?)(?:\r\n|\n|\r)?endstream", re.DOTALL)
_BT_ET_RE = re.compile(rb"BT\b(.*?)\bET", re.DOTALL)
_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar(.*?)endbfchar", re.DOTALL)
_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange(.*?)endbfrange", re.DOTALL)
_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_HEX_RANGE_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_INFO_TITLE_LIT_RE = re.compile(rb"/Title\s*\(((?:\\.|[^\\()]){1,300})\)")
_INFO_TITLE_HEX_RE = re.compile(rb"/Title\s*<([0-9A-Fa-f\s]{2,600})>")


@dataclass
class ExtractedDocument:
    title: str = ""
    body: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- PDF Extractor


def _utf16_hex(hexstr: str) -> str:
    clean = re.sub(r"\s+", "", hexstr)
    if not clean:
        return ""
    if len(clean) % 2 == 1:
        clean = "0" + clean
    try:
        raw = bytes.fromhex(clean)
    except ValueError:
        return ""
    if len(raw) >= 2 and len(raw) % 2 == 0:
        if raw.startswith(b"\xfe\xff"):
            return raw[2:].decode("utf-16-be", errors="ignore")
        return raw.decode("utf-16-be", errors="ignore")
    return raw.decode("cp1252", errors="ignore")


def _decompress_pdf_stream(raw: bytes) -> bytes:
    stripped = raw.strip(b"\r\n")
    for candidate in (raw, stripped):
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(candidate, wbits)
            except zlib.error:
                continue
    return raw


def _parse_pdf_cmaps(streams: list[bytes]) -> list[tuple[dict[str, str], int]]:
    cmaps: list[tuple[dict[str, str], int]] = []
    for s in streams:
        if b"begincmap" not in s:
            continue
        cmap: dict[str, str] = {}
        width = 4
        for block in _BFCHAR_BLOCK_RE.findall(s):
            for src, dst in _HEX_PAIR_RE.findall(block):
                key = src.decode("ascii", errors="ignore").upper()
                if key:
                    width = len(key)
                    cmap[key] = _utf16_hex(dst.decode("ascii", errors="ignore"))
        for block in _BFRANGE_BLOCK_RE.findall(s):
            for lo, hi, dst in _HEX_RANGE_RE.findall(block):
                lo_i, hi_i = int(lo, 16), int(hi, 16)
                base = int(dst, 16)
                w = len(lo)
                width = w
                for off in range(min(max(0, hi_i - lo_i), 4096) + 1):
                    code_pt = base + off
                    cmap[f"{lo_i + off:0{w}X}"] = chr(code_pt) if 0 < code_pt < 0x110000 else ""
        if cmap:
            cmaps.append((cmap, width))
    return cmaps


def _decode_pdf_hex_string(
    hex_bytes: bytes,
    merged_cmap: dict[str, str],
    widths: tuple[int, ...],
) -> str:
    h = re.sub(rb"\s+", b"", hex_bytes).decode("ascii", errors="ignore").upper()
    if not h:
        return ""
    if h.startswith("FEFF") and len(h) >= 8 and len(h) % 4 == 0:
        return _utf16_hex(h[4:])
    if merged_cmap:
        for w in widths:
            if w > 0 and len(h) % w == 0:
                mapped = [merged_cmap.get(h[i : i + w]) for i in range(0, len(h), w)]
                if any(m is not None for m in mapped):
                    out: list[str] = []
                    for i, m in enumerate(mapped):
                        if m is not None:
                            out.append(m)
                        else:
                            chunk = h[i * w : (i + 1) * w]
                            try:
                                out.append(bytes.fromhex(chunk).decode("cp1252", errors="ignore"))
                            except ValueError:
                                pass
                    return "".join(out)
    if len(h) % 2 == 0:
        try:
            raw = bytes.fromhex(h)
            if b"\x00" in raw and len(raw) % 2 == 0:
                return raw.decode("utf-16-be", errors="ignore")
            return raw.decode("cp1252", errors="ignore")
        except ValueError:
            return ""
    return ""


def _unescape_pdf_literal_bytes(buf: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(buf)
    while i < n:
        ch = buf[i]
        if ch == 0x5C and i + 1 < n:  # backslash
            nxt = buf[i + 1]
            if 0x30 <= nxt <= 0x37:  # octal \ddd
                oct_digits = bytes([nxt])
                j = i + 2
                while j < n and j < i + 4 and 0x30 <= buf[j] <= 0x37:
                    oct_digits += bytes([buf[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
                continue
            esc_map = {
                ord("n"): 0x0A,
                ord("r"): 0x0D,
                ord("t"): 0x09,
                ord("b"): 0x08,
                ord("f"): 0x0C,
                ord("("): ord("("),
                ord(")"): ord(")"),
                ord("\\"): ord("\\"),
            }
            if nxt in (0x0D, 0x0A):  # line continuation
                i += 3 if (nxt == 0x0D and i + 2 < n and buf[i + 2] == 0x0A) else 2
                continue
            out.append(esc_map.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1

    raw = bytes(out)
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="ignore")


def _read_balanced_literal(block: bytes, start: int) -> tuple[bytes, int]:
    """Read a balanced `(...)` PDF literal string starting at `(` index `start`."""
    depth = 1
    i = start + 1
    n = len(block)
    buf = bytearray()
    while i < n and depth > 0:
        b = block[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            buf.append(b)
            buf.append(block[i + 1])
            i += 2
            continue
        if b == 0x28:  # '('
            depth += 1
            buf.append(b)
        elif b == 0x29:  # ')'
            depth -= 1
            if depth > 0:
                buf.append(b)
        else:
            buf.append(b)
        i += 1
    return bytes(buf), i


def _extract_bt_block_text(
    block: bytes,
    merged_cmap: dict[str, str],
    widths: tuple[int, ...],
) -> str:
    """Parse a single `BT ... ET` PDF text object into readable text."""
    pieces: list[str] = []
    pending_items: list[tuple[str, str | float]] = []
    in_array = False
    i = 0
    n = len(block)

    def _flush_items(op: str) -> None:
        if not pending_items:
            if op in ("T*", "Td", "TD"):
                pieces.append("\n")
            return
        if op in ("Tj", "'", '"', "TJ"):
            if op in ("'", '"'):
                pieces.append("\n")
            buf: list[str] = []
            for kind, val in pending_items:
                if kind == "str":
                    buf.append(str(val))
                elif kind == "num" and isinstance(val, float) and val < -140.0:
                    if not buf or not buf[-1].endswith((" ", "\n")):
                        buf.append(" ")
            pieces.append("".join(buf))
        elif op in ("Td", "TD", "T*"):
            pieces.append("\n")
        pending_items.clear()

    while i < n:
        ch = block[i]
        if ch in (0x20, 0x09, 0x0A, 0x0D, 0x00):
            i += 1
            continue
        if ch == 0x25:  # '%' comment
            nl = block.find(b"\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if ch == 0x5B:  # '['
            in_array = True
            pending_items.clear()
            i += 1
            continue
        if ch == 0x5D:  # ']'
            in_array = False
            i += 1
            continue
        if ch == 0x28:  # '(' literal string
            if not in_array:
                pending_items.clear()
            lit_raw, i = _read_balanced_literal(block, i)
            pending_items.append(("str", _unescape_pdf_literal_bytes(lit_raw)))
            continue
        if ch == 0x3C:  # '<' hex string (ignore '<<' dict)
            if i + 1 < n and block[i + 1] == 0x3C:
                i += 2
                continue
            end_gt = block.find(b">", i + 1)
            if end_gt < 0:
                break
            if not in_array:
                pending_items.clear()
            hx = block[i + 1 : end_gt]
            pending_items.append(("str", _decode_pdf_hex_string(hx, merged_cmap, widths)))
            i = end_gt + 1
            continue
        if ch == 0x3E and i + 1 < n and block[i + 1] == 0x3E:  # '>>'
            i += 2
            continue
        if ch == 0x2F:  # '/FontName'
            j = i + 1
            while j < n and block[j] not in b" \t\r\n()<>[]{}/%":
                j += 1
            if not in_array:
                pending_items.clear()
            i = j
            continue

        # Number or operator token
        j = i
        while j < n and block[j] not in b" \t\r\n()<>[]{}/%":
            j += 1
        tok = block[i:j].decode("ascii", errors="ignore")
        i = max(j, i + 1)
        if not tok:
            continue

        if in_array:
            try:
                pending_items.append(("num", float(tok)))
            except ValueError:
                pass
            continue

        if tok in ("Tj", "TJ", "'", '"', "Td", "TD", "T*"):
            _flush_items(tok)
        else:
            # Non-text operator (Tf, Tm, rg, etc.) — clear numeric operands
            try:
                float(tok)
            except ValueError:
                pending_items.clear()

    raw_out = "".join(pieces)
    # Collapse excessive horizontal whitespace while preserving line breaks
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_out.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _extract_pdf_builtin(data: bytes) -> ExtractedDocument:
    clipped = data[:MAX_DOCUMENT_BYTES]
    title = ""
    m_lit = _INFO_TITLE_LIT_RE.search(clipped[:262144]) or _INFO_TITLE_LIT_RE.search(
        clipped[-262144:]
    )
    if m_lit:
        title = _unescape_pdf_literal_bytes(m_lit.group(1)).strip()
    else:
        m_hex = _INFO_TITLE_HEX_RE.search(clipped[:262144]) or _INFO_TITLE_HEX_RE.search(
            clipped[-262144:]
        )
        if m_hex:
            title = _utf16_hex(m_hex.group(1).decode("ascii", errors="ignore")).strip()

    streams = [_decompress_pdf_stream(m.group(1)) for m in _STREAM_RE.finditer(clipped)]
    if not streams and b"BT" in clipped:
        streams = [clipped]

    cmaps = _parse_pdf_cmaps(streams)
    merged_cmap: dict[str, str] = {}
    seen_widths: list[int] = []
    for cm, w in cmaps:
        merged_cmap.update(cm)
        if w not in seen_widths:
            seen_widths.append(w)
    for fallback_w in (4, 2):
        if fallback_w not in seen_widths:
            seen_widths.append(fallback_w)
    widths_tuple = tuple(seen_widths)

    chunks: list[str] = []
    total_chars = 0
    for s in streams:
        if b"begincmap" in s or b"BT" not in s:
            continue
        for bt_match in _BT_ET_RE.finditer(s):
            txt = _extract_bt_block_text(bt_match.group(1), merged_cmap, widths_tuple)
            if txt:
                chunks.append(txt)
                total_chars += len(txt) + 1
                if total_chars >= MAX_EXTRACTED_CHARS:
                    break
        if total_chars >= MAX_EXTRACTED_CHARS:
            break

    body = "\n".join(chunks)[:MAX_EXTRACTED_CHARS].strip()
    return ExtractedDocument(title=title, body=body)


def extract_pdf_document(source: Path | bytes) -> ExtractedDocument:
    """Extract text and optional metadata title from a PDF file or byte buffer."""
    data = source.read_bytes() if isinstance(source, Path) else bytes(source)
    if not data:
        return ExtractedDocument()

    # 1. Optional PyMuPDF (`fitz`) fast path if present
    try:
        import fitz  # type: ignore[import-not-found]

        with fitz.open(stream=data, filetype="pdf") as pdf_doc:
            meta = pdf_doc.metadata or {}
            pages_txt: list[str] = []
            acc = 0
            for page in pdf_doc:
                pt = (page.get_text("text") or "").strip()
                if pt:
                    pages_txt.append(pt)
                    acc += len(pt)
                    if acc >= MAX_EXTRACTED_CHARS:
                        break
            body = "\n\n".join(pages_txt)[:MAX_EXTRACTED_CHARS].strip()
            if body:
                return ExtractedDocument(
                    title=str(meta.get("title") or "").strip(),
                    author=str(meta.get("author") or "").strip(),
                    body=body,
                )
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("PyMuPDF extraction failed, falling back: %s", exc)

    # 2. Optional `pypdf` fast path if present
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(io.BytesIO(data))
        meta = reader.metadata or {}
        pages_txt = []
        acc = 0
        for page in reader.pages:
            pt = (page.extract_text() or "").strip()
            if pt:
                pages_txt.append(pt)
                acc += len(pt)
                if acc >= MAX_EXTRACTED_CHARS:
                    break
        body = "\n\n".join(pages_txt)[:MAX_EXTRACTED_CHARS].strip()
        if body:
            return ExtractedDocument(
                title=str(getattr(meta, "title", "") or "").strip(),
                author=str(getattr(meta, "author", "") or "").strip(),
                body=body,
            )
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("pypdf extraction failed, falling back: %s", exc)

    # 3. Built-in dependency-free stream/CMap PDF parser
    return _extract_pdf_builtin(data)


# --------------------------------------------------------------------------- EPUB Extractor


class _XhtmlTextExtractor(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "head", "svg", "noscript"})
    _BLOCK_TAGS = frozenset(
        {
            "p",
            "div",
            "section",
            "article",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "li",
            "tr",
            "blockquote",
            "pre",
            "br",
            "hr",
            "dt",
            "dd",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower().rsplit(":", 1)[-1]
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower().rsplit(":", 1)[-1]
        if low in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")
        elif self._skip_depth == 0 and low in ("td", "th"):
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def _strip_xhtml_bytes(raw: bytes) -> str:
    parser = _XhtmlTextExtractor()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="ignore")
    parser.feed(text)
    parser.close()
    return parser.get_text()


def extract_epub_document(source: Path | bytes) -> ExtractedDocument:
    """Extract metadata and spine-ordered chapter text from an EPUB archive."""
    buf: Path | io.BytesIO = source if isinstance(source, Path) else io.BytesIO(bytes(source))
    try:
        zf = zipfile.ZipFile(buf, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Invalid EPUB archive: %s", exc)
        return ExtractedDocument()

    with zf:
        names = set(zf.namelist())
        opf_path = ""
        if "META-INF/container.xml" in names:
            try:
                c_root = ET.fromstring(zf.read("META-INF/container.xml"))
                for elem in c_root.iter():
                    if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                        opf_path = elem.attrib["full-path"]
                        break
            except ET.ParseError:
                pass
        if not opf_path or opf_path not in names:
            opf_candidates = [n for n in sorted(names) if n.lower().endswith(".opf")]
            opf_path = opf_candidates[0] if opf_candidates else ""

        title = ""
        author = ""
        subjects: list[str] = []
        ordered_files: list[str] = []

        if opf_path and opf_path in names:
            opf_dir = posixpath.dirname(opf_path)
            try:
                opf_root = ET.fromstring(zf.read(opf_path))
                manifest: dict[str, str] = {}
                spine_ids: list[str] = []
                for elem in opf_root.iter():
                    local = elem.tag.rsplit("}", 1)[-1].lower()
                    if local == "title" and not title and (elem.text or "").strip():
                        title = (elem.text or "").strip()
                    elif local == "creator" and not author and (elem.text or "").strip():
                        author = (elem.text or "").strip()
                    elif local == "subject" and (elem.text or "").strip():
                        subjects.append((elem.text or "").strip())
                    elif local == "item" and elem.attrib.get("id") and elem.attrib.get("href"):
                        mtype = (elem.attrib.get("media-type") or "").lower()
                        href = elem.attrib["href"].split("#", 1)[0]
                        if "html" in mtype or href.lower().endswith((".xhtml", ".html", ".htm")):
                            full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                            manifest[elem.attrib["id"]] = full
                    elif local == "itemref" and elem.attrib.get("idref"):
                        spine_ids.append(elem.attrib["idref"])

                for sid in spine_ids:
                    target = manifest.get(sid)
                    if target and target in names and target not in ordered_files:
                        ordered_files.append(target)
                if not ordered_files:
                    ordered_files = [p for p in manifest.values() if p in names]
            except ET.ParseError:
                pass

        if not ordered_files:
            ordered_files = [
                n
                for n in sorted(names)
                if n.lower().endswith((".xhtml", ".html", ".htm"))
                and not posixpath.basename(n).startswith(".")
            ]

        chapters: list[str] = []
        acc = 0
        for member in ordered_files:
            try:
                raw = zf.read(member)
            except KeyError:
                continue
            ch_txt = _strip_xhtml_bytes(raw)
            if ch_txt:
                chapters.append(ch_txt)
                acc += len(ch_txt) + 2
                if acc >= MAX_EXTRACTED_CHARS:
                    break

        return ExtractedDocument(
            title=title,
            author=author,
            tags=subjects[:12],
            body="\n\n".join(chapters)[:MAX_EXTRACTED_CHARS].strip(),
        )


def extract_document_from_path(path: Path) -> ExtractedDocument:
    """Dispatch text extraction by file extension (`.pdf`, `.epub`, `.md`, `.txt`)."""
    if not path.exists() or not path.is_file():
        return ExtractedDocument()
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_pdf_document(path)
    if suffix == ".epub":
        return extract_epub_document(path)
    if suffix in (".md", ".markdown", ".txt"):
        try:
            txt = path.read_text(encoding="utf-8", errors="replace")[:MAX_EXTRACTED_CHARS].strip()
        except OSError:
            return ExtractedDocument()
        first_line = txt.splitlines()[0].lstrip("# ").strip() if txt else ""
        return ExtractedDocument(title=first_line[:180], body=txt)
    return ExtractedDocument()
