"""Bambu Lab Implicit FTPS client & `.gcode.3mf` / G-code consumption parser.

Connects to a Bambu Lab printer over Implicit FTPS (port 990, username ``bblp``,
password ``access_code``) to download the active ``.gcode.3mf`` project archive,
extract exact per-filament weights from ``Metadata/slice_info.config``, and
build a compact layer-to-grams lookup table from ``Metadata/plate_<N>.gcode``
for accurate deductions on both finished and failed/cancelled prints.
"""

from __future__ import annotations

import asyncio
import ftplib
import io
import logging
import posixpath
import re
import socket
import ssl
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass, field
from typing import Any

from plugins.filament.schema import normalize_hex, normalize_material

logger = logging.getLogger(__name__)

BAMBU_FTPS_DEFAULT_PORT = 990
BAMBU_FTPS_TIMEOUT_SECONDS = 12.0
MAX_3MF_DOWNLOAD_BYTES = 64 * 1024 * 1024  # 64 MB safety cap
DEFAULT_G_PER_MM_175_PLA = 0.00298  # ~1.75 mm diameter, ~1.24 g/cm^3

_LAYER_NUM_RE = re.compile(r"^;\s*layer\s+num/total_layer_count:\s*(\d+)", re.IGNORECASE)
_ALT_LAYER_RE = re.compile(r"^;\s*LAYER:(\d+)", re.IGNORECASE)
_TOOL_RE = re.compile(r"^T(\d+)\b")
_M620_RE = re.compile(r"^M620\s+S(\d+)A\b")
_G1_E_RE = re.compile(r"\bE([-+]?\d*\.?\d+)")
_G92_E_RE = re.compile(r"\bE([-+]?\d*\.?\d+)")
_PLATE_GCODE_RE = re.compile(r"^Metadata/plate_(\d+)\.gcode$", re.IGNORECASE)


class BambuFtpsError(RuntimeError):
    """Raised when FTPS connection, lookup, or `.gcode.3mf` parsing fails."""


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """`ftplib.FTP_TLS` subclass supporting Implicit FTPS (TLS on connect, port 990)
    and TLS session reuse on data connections required by Bambu Lab firmware.
    """

    def connect(
        self,
        host: str = "",
        port: int = BAMBU_FTPS_DEFAULT_PORT,
        timeout: float = -999,
        source_address: tuple[str, int] | None = None,
    ) -> str:
        if host:
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if source_address is not None:
            self.source_address = source_address

        raw_sock = socket.create_connection(
            (self.host, self.port),
            self.timeout,
            source_address=self.source_address,
        )
        self.sock = self.context.wrap_socket(raw_sock, server_hostname=self.host)
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(
        self, cmd: str, rest: int | None = None
    ) -> tuple[socket.socket, int | None]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=session,
            )
        return conn, size


def _make_bambu_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@dataclass
class SlicedFilamentInfo:
    filament_id: int  # 1-based slicer filament index
    material: str = ""
    color_hex: str = ""
    used_g: float = 0.0
    used_m: float = 0.0
    tray_info_idx: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SlicedFilamentInfo":
        return cls(
            filament_id=int(raw.get("filament_id", 1)),
            material=str(raw.get("material") or ""),
            color_hex=str(raw.get("color_hex") or ""),
            used_g=float(raw.get("used_g") or 0.0),
            used_m=float(raw.get("used_m") or 0.0),
            tray_info_idx=str(raw.get("tray_info_idx") or ""),
        )


@dataclass
class SlicedJobData:
    job_id: str = ""
    file_path: str = ""
    plate_index: int = 1
    filaments: list[SlicedFilamentInfo] = field(default_factory=list)
    # Cumulative grams per filament_id at each layer: {layer_str: {fid_str: grams}}
    layer_cumulative_g: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "file_path": self.file_path,
            "plate_index": self.plate_index,
            "filaments": [f.to_dict() for f in self.filaments],
            "layer_cumulative_g": self.layer_cumulative_g,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SlicedJobData":
        raw_fils = raw.get("filaments") if isinstance(raw.get("filaments"), list) else []
        filaments = [
            SlicedFilamentInfo.from_dict(f) for f in raw_fils if isinstance(f, dict)
        ]
        raw_layers = (
            raw.get("layer_cumulative_g")
            if isinstance(raw.get("layer_cumulative_g"), dict)
            else {}
        )
        layers: dict[str, dict[str, float]] = {}
        for l_key, f_map in raw_layers.items():
            if isinstance(f_map, dict):
                layers[str(l_key)] = {str(k): float(v) for k, v in f_map.items()}
        return cls(
            job_id=str(raw.get("job_id") or ""),
            file_path=str(raw.get("file_path") or ""),
            plate_index=int(raw.get("plate_index", 1) or 1),
            filaments=filaments,
            layer_cumulative_g=layers,
        )

    def grams_at_layer(self, filament_id: int, layer_num: int) -> float | None:
        """Return cumulative grams for `filament_id` at or just before `layer_num`."""
        if not self.layer_cumulative_g or layer_num < 0:
            return None
        fid_key = str(filament_id)
        best_layer = -1
        best_val: float | None = None
        for l_str, f_map in self.layer_cumulative_g.items():
            try:
                l_int = int(l_str)
            except (TypeError, ValueError):
                continue
            if l_int <= layer_num and l_int >= best_layer and fid_key in f_map:
                best_layer = l_int
                best_val = float(f_map[fid_key])
        return best_val


def _parse_plate_index(gcode_file: str, explicit_plate: int | None = None) -> int:
    if explicit_plate is not None and explicit_plate > 0:
        return explicit_plate
    m = re.search(r"plate_(\d+)\.gcode", gcode_file or "", re.IGNORECASE)
    if m:
        try:
            return max(1, int(m.group(1)))
        except ValueError:
            pass
    return 1


def parse_slice_info_xml(
    xml_bytes: bytes, *, plate_index: int = 1
) -> list[SlicedFilamentInfo]:
    """Parse `Metadata/slice_info.config` XML and return filaments for `plate_index`."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise BambuFtpsError(f"Invalid slice_info.config XML: {exc}") from exc

    plates = root.findall(".//plate")
    if not plates:
        return []

    selected_plate = None
    for plate in plates:
        idx_meta = None
        for meta in plate.findall("metadata"):
            if meta.attrib.get("key") == "index":
                try:
                    idx_meta = int(meta.attrib.get("value", "0"))
                except ValueError:
                    idx_meta = None
                break
        if idx_meta == plate_index:
            selected_plate = plate
            break

    if selected_plate is None:
        # Fallback to first plate with filament entries
        for plate in plates:
            if plate.findall("filament"):
                selected_plate = plate
                break

    if selected_plate is None:
        return []

    filaments: list[SlicedFilamentInfo] = []
    for idx, elem in enumerate(selected_plate.findall("filament"), start=1):
        try:
            fid = int(elem.attrib.get("id") or idx)
        except ValueError:
            fid = idx
        try:
            used_g = round(float(elem.attrib.get("used_g") or 0.0), 2)
        except ValueError:
            used_g = 0.0
        try:
            used_m = round(float(elem.attrib.get("used_m") or 0.0), 3)
        except ValueError:
            used_m = 0.0

        raw_type = str(elem.attrib.get("type") or "").strip()
        material = normalize_material(raw_type) or raw_type.upper()
        color_hex = normalize_hex(elem.attrib.get("color") or "") or ""
        tray_info_idx = str(elem.attrib.get("tray_info_idx") or "").strip()

        filaments.append(
            SlicedFilamentInfo(
                filament_id=fid,
                material=material,
                color_hex=color_hex,
                used_g=max(0.0, used_g),
                used_m=max(0.0, used_m),
                tray_info_idx=tray_info_idx,
            )
        )
    return filaments


def parse_gcode_layer_cumulative_g(
    gcode_stream: io.TextIOBase,
    filaments: list[SlicedFilamentInfo],
) -> dict[str, dict[str, float]]:
    """Stream a Bambu plate G-code and compute cumulative grams per filament at each layer."""
    g_per_mm_by_fid: dict[int, float] = {}
    for fil in filaments:
        if fil.used_g > 0 and fil.used_m > 0:
            g_per_mm_by_fid[fil.filament_id] = fil.used_g / (fil.used_m * 1000.0)
        else:
            g_per_mm_by_fid[fil.filament_id] = DEFAULT_G_PER_MM_175_PLA

    known_fids = {fil.filament_id for fil in filaments}
    relative_e = False
    prev_e = 0.0
    current_layer = 0
    current_fid = filaments[0].filament_id if filaments else 1
    cumulative_mm: dict[int, float] = {}
    layer_snapshots: dict[str, dict[str, float]] = {}

    def _record_layer_snapshot(layer_idx: int) -> None:
        if not cumulative_mm:
            return
        snap: dict[str, float] = {}
        for fid, mm in cumulative_mm.items():
            if mm <= 0:
                continue
            factor = g_per_mm_by_fid.get(fid, DEFAULT_G_PER_MM_175_PLA)
            snap[str(fid)] = round(mm * factor, 2)
        if snap:
            layer_snapshots[str(layer_idx)] = snap

    for raw_line in gcode_stream:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith(";"):
            m_layer = _LAYER_NUM_RE.match(line) or _ALT_LAYER_RE.match(line)
            if m_layer:
                new_layer = int(m_layer.group(1))
                if new_layer != current_layer:
                    _record_layer_snapshot(current_layer)
                    current_layer = new_layer
            continue

        # Strip inline comment
        if ";" in line:
            line = line.split(";", 1)[0].strip()
            if not line:
                continue

        if line.startswith("M82"):
            relative_e = False
            continue
        if line.startswith("M83"):
            relative_e = True
            continue
        if line.startswith("G92"):
            m_e = _G92_E_RE.search(line)
            if m_e:
                prev_e = float(m_e.group(1))
            continue

        m_tool = _TOOL_RE.match(line)
        if m_tool:
            tool_idx = int(m_tool.group(1))
            cand_fid = tool_idx + 1
            if tool_idx < 250 and (not known_fids or cand_fid in known_fids):
                current_fid = cand_fid
            continue

        m_m620 = _M620_RE.match(line)
        if m_m620:
            slot_idx = int(m_m620.group(1))
            cand_fid = slot_idx + 1
            if 0 <= slot_idx < 250 and (not known_fids or cand_fid in known_fids):
                current_fid = cand_fid
            continue

        if line.startswith("G1 ") or line.startswith("G0 "):
            m_e = _G1_E_RE.search(line)
            if m_e:
                e_val = float(m_e.group(1))
                if relative_e:
                    delta = e_val
                else:
                    delta = e_val - prev_e
                    prev_e = e_val
                if delta > 0:
                    cumulative_mm[current_fid] = cumulative_mm.get(current_fid, 0.0) + delta

    _record_layer_snapshot(current_layer)
    return layer_snapshots


def parse_sliced_3mf(
    data: bytes,
    *,
    job_id: str = "",
    file_path: str = "",
    gcode_file: str = "",
    plate_index: int | None = None,
) -> SlicedJobData:
    """Parse a `.gcode.3mf` ZIP archive into `SlicedJobData`."""
    resolved_plate = _parse_plate_index(gcode_file, plate_index)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise BambuFtpsError(f"Invalid .gcode.3mf archive: {exc}") from exc

    with zf:
        names = zf.namelist()
        slice_info_name = next(
            (n for n in names if n.lower() == "metadata/slice_info.config"),
            None,
        )
        if not slice_info_name:
            raise BambuFtpsError("Metadata/slice_info.config not found in .gcode.3mf")

        filaments = parse_slice_info_xml(
            zf.read(slice_info_name),
            plate_index=resolved_plate,
        )

        target_gcode = f"Metadata/plate_{resolved_plate}.gcode"
        gcode_name = next(
            (n for n in names if n.lower() == target_gcode.lower()),
            None,
        )
        if gcode_name is None:
            gcode_name = next(
                (n for n in names if _PLATE_GCODE_RE.match(n)),
                None,
            )

        layer_cumulative: dict[str, dict[str, float]] = {}
        if gcode_name:
            with zf.open(gcode_name, "r") as raw_bin:
                text_stream = io.TextIOWrapper(raw_bin, encoding="utf-8", errors="replace")
                layer_cumulative = parse_gcode_layer_cumulative_g(text_stream, filaments)

    return SlicedJobData(
        job_id=job_id,
        file_path=file_path,
        plate_index=resolved_plate,
        filaments=filaments,
        layer_cumulative_g=layer_cumulative,
    )


def _candidate_3mf_paths(gcode_file: str, subtask_name: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        clean = p.strip()
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append(clean)

    gf = (gcode_file or "").strip()
    if gf.lower().endswith((".gcode.3mf", ".3mf")):
        _add(gf)
        base = posixpath.basename(gf)
        _add(f"/cache/{base}")
        _add(f"/{base}")
        _add(f"/sdcard/{base}")

    sn = (subtask_name or "").strip()
    if sn:
        stem = re.sub(r"\.(gcode\.3mf|3mf|gcode)$", "", sn, flags=re.IGNORECASE)
        for ext in (".gcode.3mf", ".3mf"):
            _add(f"/cache/{stem}{ext}")
            _add(f"/{stem}{ext}")
            _add(f"/sdcard/{stem}{ext}")

    return candidates


def _download_3mf_sync(
    *,
    host: str,
    port: int,
    access_code: str,
    gcode_file: str,
    subtask_name: str,
    timeout: float,
) -> tuple[str, bytes]:
    ctx = _make_bambu_ssl_context()
    ftp = ImplicitFTP_TLS(context=ctx)
    try:
        ftp.connect(host=host, port=port, timeout=timeout)
        ftp.login(user="bblp", passwd=access_code)
        ftp.prot_p()

        candidates = _candidate_3mf_paths(gcode_file, subtask_name)
        for path in candidates:
            buf = io.BytesIO()
            try:
                def _write_chunk(chunk: bytes, _buf: io.BytesIO = buf) -> None:
                    if _buf.tell() + len(chunk) > MAX_3MF_DOWNLOAD_BYTES:
                        raise BambuFtpsError("3MF archive exceeds 64 MB limit")
                    _buf.write(chunk)

                ftp.retrbinary(f"RETR {path}", _write_chunk)
                return path, buf.getvalue()
            except ftplib.error_perm:
                continue

        # Fallback: scan /cache, /, and /sdcard for matching or most-recently-modified .gcode.3mf
        sn_lower = (subtask_name or "").strip().lower()
        stem = re.sub(r"\.(gcode\.3mf|3mf|gcode)$", "", sn_lower) if sn_lower else ""
        seen_files: list[str] = []
        all_three_mfs: list[str] = []
        for directory in ("/cache", "/", "/sdcard"):
            try:
                entries = ftp.nlst(directory)
            except ftplib.error_perm:
                continue
            three_mfs = [
                e if e.startswith("/") else posixpath.join(directory, e)
                for e in entries
                if e.lower().endswith((".gcode.3mf", ".3mf"))
            ]
            seen_files.extend(three_mfs)
            all_three_mfs.extend(three_mfs)
            if not three_mfs:
                continue
            if stem:
                for p in three_mfs:
                    if stem in posixpath.basename(p).lower():
                        buf = io.BytesIO()
                        ftp.retrbinary(f"RETR {p}", buf.write)
                        return p, buf.getvalue()

        # If subtask_name (e.g. plate name "SpoolBox_Deckel" or unsaved "(Nicht_gespeichert)")
        # does not match the project filename, pick the most recently modified .gcode.3mf via MDTM.
        if all_three_mfs:
            latest_path: str | None = None
            latest_mtime = ""
            for p in all_three_mfs:
                try:
                    resp = ftp.voidcmd(f"MDTM {p}")
                    # Format: "213 YYYYMMDDHHMMSS"
                    parts = resp.strip().split(None, 1)
                    mtime = parts[1] if len(parts) == 2 else ""
                    if mtime > latest_mtime:
                        latest_mtime = mtime
                        latest_path = p
                except ftplib.error_perm:
                    continue

            if latest_path is None:
                for unsaved_name in ("(nicht_gespeichert)", "(unsaved)"):
                    for p in all_three_mfs:
                        if unsaved_name in posixpath.basename(p).lower():
                            latest_path = p
                            break
                    if latest_path:
                        break

            if latest_path is not None:
                buf = io.BytesIO()
                ftp.retrbinary(f"RETR {latest_path}", buf.write)
                return latest_path, buf.getvalue()

        raise BambuFtpsError(
            f"No matching .gcode.3mf for subtask='{subtask_name}' gcode_file='{gcode_file}' "
            f"(found: {seen_files[:10]})"
        )
    except (OSError, ftplib.Error, ssl.SSLError) as exc:
        raise BambuFtpsError(f"FTPS download failed: {exc}") from exc
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass


async def fetch_and_parse_sliced_job(
    *,
    host: str,
    access_code: str,
    gcode_file: str = "",
    subtask_name: str = "",
    job_id: str = "",
    port: int = BAMBU_FTPS_DEFAULT_PORT,
    timeout: float = BAMBU_FTPS_TIMEOUT_SECONDS,
) -> SlicedJobData:
    """Download `.gcode.3mf` over Implicit FTPS and parse `slice_info.config` + layer G-code."""
    file_path, raw_bytes = await asyncio.to_thread(
        _download_3mf_sync,
        host=host,
        port=port,
        access_code=access_code,
        gcode_file=gcode_file,
        subtask_name=subtask_name,
        timeout=timeout,
    )
    return await asyncio.to_thread(
        parse_sliced_3mf,
        raw_bytes,
        job_id=job_id,
        file_path=file_path,
        gcode_file=gcode_file,
    )
