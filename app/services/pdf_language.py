"""Dependency-free PDF text sampling + language detection (CJK ratio) for datasheet caching & FTS5.

Chinese LCSC datasheets usually embed CID fonts (Identity-H) whose glyph codes are only readable via
a ``/ToUnicode`` CMap. We therefore collect bfchar/bfrange mappings from all decoded streams and map
hex strings in ``Tj``/``TJ`` operators through them. Only the first content streams (≈ first 1–2 pages)
are sampled to keep the check cheap.
"""

from __future__ import annotations

import re
import zlib
from typing import Literal

PdfLang = Literal["en", "zh"]

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")
CJK_RATIO_THRESHOLD = 0.15
CJK_MIN_CHARS = 8
MIN_LETTERS_FOR_EN = 40
MAX_SCAN_BYTES = 3 * 1024 * 1024
MAX_CONTENT_STREAMS = 4  # roughly the first 1–2 pages
MAX_SAMPLE_CHARS = 6000

_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar(.*?)endbfchar", re.DOTALL)
_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange(.*?)endbfrange", re.DOTALL)
_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_HEX_RANGE_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_TEXT_OP_RE = re.compile(rb"(\[(?:[^\]]{0,4000})\]\s*TJ|<[0-9A-Fa-f\s]+>\s*Tj|\((?:\\.|[^\\()]){0,400}\)\s*(?:Tj|'|\"))")
_HEX_STR_RE = re.compile(rb"<([0-9A-Fa-f\s]+)>")
_LIT_STR_RE = re.compile(rb"\(((?:\\.|[^\\()]){0,400})\)")
_LANG_RE = re.compile(rb"/Lang\s*\(\s*(zh|cn|en)[^)]*\)", re.IGNORECASE)
_XMP_LANG_RE = re.compile(rb"<dc:language>.*?<rdf:li[^>]*>\s*(zh|cn|en)", re.IGNORECASE | re.DOTALL)


def _utf16(hexstr: str) -> str:
    try:
        return bytes.fromhex(hexstr).decode("utf-16-be", errors="ignore")
    except ValueError:
        return ""


def _decoded_streams(data: bytes) -> list[bytes]:
    out: list[bytes] = []
    for m in _STREAM_RE.finditer(data[:MAX_SCAN_BYTES]):
        raw = m.group(1)
        try:
            out.append(zlib.decompress(raw))
        except zlib.error:
            out.append(raw)
    return out


def _parse_cmaps(streams: list[bytes]) -> tuple[dict[str, str], int]:
    cmap: dict[str, str] = {}
    width = 4
    for s in streams:
        if b"begincmap" not in s:
            continue
        for block in _BFCHAR_BLOCK_RE.findall(s):
            for src, dst in _HEX_PAIR_RE.findall(block):
                key = src.decode().upper()
                width = len(key)
                cmap[key] = _utf16(dst.decode())
        for block in _BFRANGE_BLOCK_RE.findall(s):
            for lo, hi, dst in _HEX_RANGE_RE.findall(block):
                lo_i, hi_i = int(lo, 16), int(hi, 16)
                base = int(dst, 16)
                w = len(lo)
                width = w
                for off in range(min(hi_i - lo_i, 4096) + 1):
                    cmap[f"{lo_i + off:0{w}X}"] = chr(base + off) if base + off < 0x110000 else ""
    return cmap, width


def _decode_hex(hexstr: bytes, cmap: dict[str, str], width: int) -> str:
    h = re.sub(rb"\s+", b"", hexstr).decode().upper()
    if cmap:
        return "".join(cmap.get(h[i:i + width], "") for i in range(0, len(h), width))
    return _utf16(h) if len(h) % 4 == 0 else ""


def _decode_literal(raw: bytes) -> str:
    raw = re.sub(rb"\\([()\\])", rb"\1", raw)
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="ignore")


def extract_pdf_sample_text(
    data: bytes, max_streams: int = MAX_CONTENT_STREAMS, max_chars: int = MAX_SAMPLE_CHARS
) -> str:
    """Return text from the first content streams (≈ first 1–2 pages)."""
    if not data:
        return ""
    streams = _decoded_streams(data)
    cmap, width = _parse_cmaps(streams)
    parts: list[str] = []
    used = 0
    for s in streams:
        if b"begincmap" in s or b"BT" not in s:
            continue
        chunk: list[str] = []
        for op in _TEXT_OP_RE.findall(s):
            for hx in _HEX_STR_RE.findall(op) if b"<" in op else []:
                chunk.append(_decode_hex(hx, cmap, width))
            if b"(" in op:
                chunk.extend(_decode_literal(lit) for lit in _LIT_STR_RE.findall(op))
        text = "".join(chunk).strip()
        if text:
            parts.append(text)
            used += 1
        if used >= max_streams or sum(len(p) for p in parts) >= max_chars:
            break
    return "\n".join(parts)[:max_chars]


def cjk_ratio(text: str) -> tuple[float, int]:
    cjk = len(CJK_RE.findall(text or ""))
    latin = len(LATIN_RE.findall(text or ""))
    total = cjk + latin
    return ((cjk / total) if total else 0.0), cjk


def detect_pdf_language(data: bytes, url: str = "") -> PdfLang | None:
    """'zh' if the sampled text is CJK-heavy, 'en' if clearly Latin, else metadata/URL hints or None."""
    text = extract_pdf_sample_text(data)
    ratio, cjk = cjk_ratio(text)
    if cjk >= CJK_MIN_CHARS and ratio >= CJK_RATIO_THRESHOLD:
        return "zh"
    if len(LATIN_RE.findall(text)) >= MIN_LETTERS_FOR_EN:
        return "en"
    head = data[:MAX_SCAN_BYTES]
    meta = _LANG_RE.search(head) or _XMP_LANG_RE.search(head)
    if meta:
        return "zh" if meta.group(1).lower() in (b"zh", b"cn") else "en"
    url_lang = url_language_hint(url)
    if url_lang:
        return url_lang
    return "en" if text.strip() and cjk == 0 else None


_EN_URL_RE = re.compile(r"[_\-.](?:en|eng)(?=[_\-.]|$)", re.IGNORECASE)
_ZH_URL_RE = re.compile(r"[_\-.](?:cn|zh|chs|zh-cn)(?=[_\-.]|$)", re.IGNORECASE)
_EN_WORD_RE = re.compile(r"english", re.IGNORECASE)
_ZH_WORD_RE = re.compile(r"chinese|中文", re.IGNORECASE)


def url_language_hint(url: str) -> PdfLang | None:
    """Filename/URL heuristic: ``_EN.pdf`` / ``english`` vs ``_CN.pdf`` / ``_ZH.pdf`` / ``中文``."""
    from urllib.parse import unquote, urlsplit

    raw = unquote(url or "")
    path = urlsplit(raw).path or raw
    name = path.rsplit("/", 1)[-1]
    target = name.rsplit(".", 1)[0] if name.lower().endswith(".pdf") else path
    if _ZH_URL_RE.search(target) or _ZH_WORD_RE.search(raw):
        return "zh"
    if _EN_URL_RE.search(target) or _EN_WORD_RE.search(raw):
        return "en"
    return None
