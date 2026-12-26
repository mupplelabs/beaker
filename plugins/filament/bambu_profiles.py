"""BambuStudio BBL filament profile tarball cache and `tray_info_idx` lookup."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import posixpath
import re
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

DEFAULT_BAMBU_PROFILE_CACHE_URL = (
    "https://github.com/bambulab/BambuStudio/archive/refs/heads/master.tar.gz"
)
DEFAULT_SYNC_TIMEOUT_SECONDS = 90.0

_BASE_SUFFIX_RE = re.compile(r"\s+@base\s*$", re.IGNORECASE)
_ANY_AT_SUFFIX_RE = re.compile(r"\s+@.*$")

_CACHE_LOCK = threading.Lock()
_CACHE_STATE: tuple[str, int, int, dict[str, dict[str, str]]] | None = None


@dataclass(slots=True)
class BambuProfileCacheSyncResult:
    ok: bool
    path: str = ""
    size_bytes: int = 0
    count: int = 0
    files_parsed: int = 0
    synced_at: str = ""
    error: str = ""


@dataclass(slots=True)
class BambuProfileCacheStatus:
    exists: bool
    path: str
    size_bytes: int = 0
    count: int = 0
    last_synced_at: str = ""


def default_bambu_profile_cache_path() -> Path:
    """Return the default local cache path (`<DATA_DIR>/bambu_tray_info_idx.json`)."""
    return get_settings().data_dir / "bambu_tray_info_idx.json"


def invalidate_profile_cache() -> None:
    """Clear the in-memory `tray_info_idx` lookup cache."""
    global _CACHE_STATE
    with _CACHE_LOCK:
        _CACHE_STATE = None


def _is_bbl_filament_json_member(member_name: str) -> bool:
    """Return True if tar member matches `*/resources/profiles/BBL/filament/*.json` safely."""
    raw = (member_name or "").replace("\\", "/").lstrip("./")
    if not raw or raw.startswith("/"):
        return False
    norm = posixpath.normpath(raw)
    parts = [p for p in norm.split("/") if p]
    if not parts or ".." in parts:
        return False
    if not parts[-1].lower().endswith(".json"):
        return False
    # Require at least one leading archive root directory before `resources/profiles/BBL/filament/...`
    target_seq = ("resources", "profiles", "BBL", "filament")
    for idx in range(1, len(parts) - len(target_seq)):
        if tuple(parts[idx : idx + len(target_seq)]) == target_seq:
            return True
    return False


def _extract_str_or_first(value: Any) -> str:
    """Extract a clean string from a scalar or first non-empty element of a list/tuple."""
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
        return ""
    if isinstance(value, str):
        return value.strip()
    return ""


def _clean_profile_name(raw_name: str) -> tuple[str, bool]:
    """Strip printer/@base suffixes from `name` and return `(cleaned_name, is_base_profile)`."""
    text = (raw_name or "").strip()
    if not text:
        return "", False
    is_base = bool(_BASE_SUFFIX_RE.search(text)) or (" @" not in text)
    cleaned = _ANY_AT_SUFFIX_RE.sub("", text).strip()
    return cleaned, is_base


def _profile_rank(entry: dict[str, str], is_base: bool) -> tuple[int, int, int, int]:
    """Score a parsed profile so base profiles and richer metadata win on duplicate `filament_id`."""
    return (
        1 if is_base else 0,
        1 if entry.get("vendor") else 0,
        1 if entry.get("material") else 0,
        1 if entry.get("profile_name") else 0,
    )


def _parse_tarball_profiles(archive_bytes: bytes) -> tuple[dict[str, dict[str, str]], int]:
    """Extract only `*/resources/profiles/BBL/filament/*.json` from `.tar.gz` and deduplicate."""
    best_by_id: dict[str, tuple[tuple[int, int, int, int], dict[str, str]]] = {}
    files_parsed = 0

    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        for member in tf:
            if not member.isfile() or member.issym() or member.islnk():
                continue
            if not _is_bbl_filament_json_member(member.name):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            files_parsed += 1
            try:
                payload = json.loads(extracted.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue

            filament_id = _extract_str_or_first(payload.get("filament_id")).upper()
            if not filament_id:
                continue

            vendor = _extract_str_or_first(payload.get("filament_vendor"))
            material = _extract_str_or_first(payload.get("filament_type"))
            profile_name, is_base = _clean_profile_name(
                _extract_str_or_first(payload.get("name"))
            )
            entry = {
                "vendor": vendor,
                "profile_name": profile_name,
                "material": material,
            }
            rank = _profile_rank(entry, is_base)
            existing = best_by_id.get(filament_id)
            if existing is None or rank > existing[0]:
                best_by_id[filament_id] = (rank, entry)

    profiles = {fid: item[1] for fid, item in sorted(best_by_id.items())}
    return profiles, files_parsed


class BambuProfileCacheService:
    """Download BambuStudio tarball, extract BBL filament profiles, and cache `tray_info_idx`."""

    def __init__(
        self,
        *,
        cache_path: Path | None = None,
        archive_url: str = DEFAULT_BAMBU_PROFILE_CACHE_URL,
        timeout_s: float = DEFAULT_SYNC_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cache_path = Path(cache_path) if cache_path is not None else None
        self.archive_url = (archive_url or DEFAULT_BAMBU_PROFILE_CACHE_URL).strip()
        self.timeout_s = max(2.0, min(float(timeout_s), 300.0))
        self._http_client = http_client

    @property
    def cache_path(self) -> Path:
        return (
            self._cache_path
            if self._cache_path is not None
            else default_bambu_profile_cache_path()
        )

    def get_status(self) -> BambuProfileCacheStatus:
        path = self.cache_path
        if not path.is_file():
            return BambuProfileCacheStatus(exists=False, path=str(path))
        stat = path.stat()
        fallback_ts = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        count = 0
        last_synced_at = fallback_ts
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
                count = int(meta.get("count") if meta.get("count") is not None else len(profiles))
                if meta.get("last_synced_at"):
                    last_synced_at = str(meta["last_synced_at"])
        except Exception as exc:
            logger.warning("Failed to read Bambu profile cache status %s: %s", path, exc)
        return BambuProfileCacheStatus(
            exists=True,
            path=str(path),
            size_bytes=stat.st_size,
            count=count,
            last_synced_at=last_synced_at,
        )

    def sync_from_tarball_bytes(
        self,
        archive_bytes: bytes,
        *,
        source_url: str = "",
    ) -> BambuProfileCacheSyncResult:
        """Parse BBL filament JSONs from `.tar.gz` bytes and atomically write cache JSON."""
        target = self.cache_path
        tmp_path: Path | None = None
        try:
            profiles, files_parsed = _parse_tarball_profiles(archive_bytes)
            synced_at = datetime.now(timezone.utc).isoformat()
            payload = {
                "meta": {
                    "count": len(profiles),
                    "last_synced_at": synced_at,
                    "source_url": source_url or self.archive_url,
                },
                "profiles": profiles,
            }

            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".bambu_tray_info_idx.",
                suffix=".json.tmp",
                dir=str(target.parent),
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)

            tmp_path.replace(target)
            tmp_path = None
            invalidate_profile_cache()

            stat = target.stat()
            return BambuProfileCacheSyncResult(
                ok=True,
                path=str(target),
                size_bytes=stat.st_size,
                count=len(profiles),
                files_parsed=files_parsed,
                synced_at=synced_at,
            )
        except Exception as exc:
            logger.warning("Bambu profile cache sync failed: %s", exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return BambuProfileCacheSyncResult(ok=False, path=str(target), error=str(exc))

    async def sync_profiles(self, *, url: str | None = None) -> BambuProfileCacheSyncResult:
        """Download BambuStudio `.tar.gz` archive and rebuild `bambu_tray_info_idx.json`."""
        download_url = (url or self.archive_url or DEFAULT_BAMBU_PROFILE_CACHE_URL).strip()
        try:
            if self._http_client is not None:
                resp = await self._http_client.get(download_url, timeout=self.timeout_s)
                resp.raise_for_status()
                archive_bytes = resp.content
            else:
                async with httpx.AsyncClient(
                    timeout=self.timeout_s, follow_redirects=True
                ) as client:
                    resp = await client.get(download_url)
                    resp.raise_for_status()
                    archive_bytes = resp.content

            return await asyncio.to_thread(
                self.sync_from_tarball_bytes,
                archive_bytes,
                source_url=download_url,
            )
        except Exception as exc:
            logger.warning("Bambu profile cache download failed (%s): %s", download_url, exc)
            return BambuProfileCacheSyncResult(
                ok=False,
                path=str(self.cache_path),
                error=str(exc),
            )


def _load_cached_profiles(path: Path) -> dict[str, dict[str, str]]:
    """Load `profiles` map from JSON with mtime/size-based in-memory caching."""
    global _CACHE_STATE
    resolved_str = str(path.resolve())
    if not path.is_file():
        with _CACHE_LOCK:
            if _CACHE_STATE is not None and _CACHE_STATE[0] == resolved_str:
                _CACHE_STATE = None
        return {}

    try:
        stat = path.stat()
    except OSError:
        return {}

    with _CACHE_LOCK:
        if (
            _CACHE_STATE is not None
            and _CACHE_STATE[0] == resolved_str
            and _CACHE_STATE[1] == stat.st_mtime_ns
            and _CACHE_STATE[2] == stat.st_size
        ):
            return _CACHE_STATE[3]

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw_profiles = raw.get("profiles") if isinstance(raw, dict) else None
        if not isinstance(raw_profiles, dict):
            return {}
        parsed: dict[str, dict[str, str]] = {}
        for k, v in raw_profiles.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            key = k.strip().upper()
            if not key:
                continue
            parsed[key] = {
                "vendor": str(v.get("vendor") or "").strip(),
                "profile_name": str(v.get("profile_name") or "").strip(),
                "material": str(v.get("material") or "").strip(),
            }
    except Exception as exc:
        logger.warning("Failed to load Bambu profile cache %s: %s", path, exc)
        return {}

    with _CACHE_LOCK:
        _CACHE_STATE = (resolved_str, stat.st_mtime_ns, stat.st_size, parsed)
    return parsed


def resolve_tray_info(
    tray_info_idx: str | None,
    *,
    cache_path: Path | None = None,
) -> dict[str, str] | None:
    """Resolve `tray_info_idx` (e.g. `GFSNL07`) to `{vendor, profile_name, material}` or `None`."""
    if not isinstance(tray_info_idx, str):
        return None
    key = tray_info_idx.strip().upper()
    if not key:
        return None
    target = Path(cache_path) if cache_path is not None else default_bambu_profile_cache_path()
    profiles = _load_cached_profiles(target)
    hit = profiles.get(key)
    return dict(hit) if hit is not None else None
