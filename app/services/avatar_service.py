from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
from typing import Any
import uuid

from markupsafe import Markup
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import get_settings

MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB
AVATAR_EDGE_PX = 256
VALID_AVATAR_TYPES: tuple[str, ...] = ("initials", "preset", "upload")
ALLOWED_AVATAR_PIL_FORMATS: frozenset[str] = frozenset({"PNG", "JPEG", "WEBP"})

_EXT_TO_MEDIA_TYPE: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class AvatarValidationError(ValueError):
    """Raised when an avatar upload or preset selection fails validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AvatarPreset:
    id: str
    i18n_key: str
    svg_inner: str


# 8 locally bundled flat workshop SVG presets using currentColor (auto light/dark adaptive)
AVATAR_PRESETS: tuple[AvatarPreset, ...] = (
    AvatarPreset(
        id="soldering_iron",
        i18n_key="profile.preset_soldering_iron",
        svg_inner=(
            '<path d="m14.5 5.5 4 4"/>'
            '<path d="m4 20 3.5-1 11-11a1.8 1.8 0 0 0-2.5-2.5l-11 11L4 20Z"/>'
            '<path d="m12 8 4 4"/>'
            '<path d="M18.5 3.5c1.2-1 2.8-.5 2.5 1s-1.5 1.8-1.5 1.8"/>'
        ),
    ),
    AvatarPreset(
        id="microchip",
        i18n_key="profile.preset_microchip",
        svg_inner=(
            '<rect x="6" y="6" width="12" height="12" rx="2"/>'
            '<rect x="9.5" y="9.5" width="5" height="5" rx="0.8"/>'
            '<path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>'
        ),
    ),
    AvatarPreset(
        id="gear",
        i18n_key="profile.preset_gear",
        svg_inner=(
            '<circle cx="12" cy="12" r="3.2"/>'
            '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
            "a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09"
            "a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06"
            "a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09"
            "a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06"
            "a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09"
            "a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06"
            "a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09"
            'a1.65 1.65 0 0 0-1.51 1Z"/>'
        ),
    ),
    AvatarPreset(
        id="nozzle_3d",
        i18n_key="profile.preset_nozzle_3d",
        svg_inner=(
            '<path d="M7 3h10v5H7z"/>'
            '<path d="M6 8h12v3H6z"/>'
            '<path d="m8 11 2.5 5h3L16 11"/>'
            '<path d="M12 16v3"/>'
            '<path d="M5 21h14"/>'
        ),
    ),
    AvatarPreset(
        id="oscilloscope",
        i18n_key="profile.preset_oscilloscope",
        svg_inner=(
            '<rect x="2.5" y="4.5" width="19" height="15" rx="2"/>'
            '<path d="M5.5 12h2l1.6-3.5 2.4 7 1.8-3.5H15"/>'
            '<path d="M17.5 8.5h1M17.5 12h1M17.5 15.5h1"/>'
        ),
    ),
    AvatarPreset(
        id="connector",
        i18n_key="profile.preset_connector",
        svg_inner=(
            '<path d="M9 3v4M15 3v4"/>'
            '<path d="M6.5 7h11v4.5a5.5 5.5 0 0 1-5.5 5.5 5.5 5.5 0 0 1-5.5-5.5V7Z"/>'
            '<path d="M12 17v4"/>'
        ),
    ),
    AvatarPreset(
        id="multimeter",
        i18n_key="profile.preset_multimeter",
        svg_inner=(
            '<rect x="5" y="2.5" width="14" height="19" rx="2"/>'
            '<rect x="7.5" y="5" width="9" height="4.5" rx="0.8"/>'
            '<circle cx="12" cy="14.5" r="2.8"/>'
            '<path d="m12 14.5 1.4-1.4"/>'
        ),
    ),
    AvatarPreset(
        id="beaker_flask",
        i18n_key="profile.preset_beaker_flask",
        svg_inner=(
            '<path d="M9 3h6"/>'
            '<path d="M10 3v4.4L5.4 16.5A2.5 2.5 0 0 0 7.6 20h8.8a2.5 2.5 0 0 0 2.2-3.5L14 7.4V3"/>'
            '<path d="M7 15h10"/>'
        ),
    ),
)

_PRESETS_BY_ID: dict[str, AvatarPreset] = {p.id: p for p in AVATAR_PRESETS}


class AvatarService:
    """Persistent user avatar validation, 256x256 square scaling, workshop SVG presets, and monogram helpers."""

    @classmethod
    def list_presets(cls) -> tuple[AvatarPreset, ...]:
        return AVATAR_PRESETS

    @classmethod
    def get_preset(cls, preset_id: str | None) -> AvatarPreset | None:
        if not preset_id:
            return None
        return _PRESETS_BY_ID.get(preset_id.strip().lower())

    @classmethod
    def validate_preset_id(cls, preset_id: str | None) -> str:
        preset = cls.get_preset(preset_id)
        if preset is None:
            raise AvatarValidationError("invalid_preset", "Unknown workshop avatar preset.")
        return preset.id

    @classmethod
    def render_preset_svg(cls, preset_id: str | None, size: int = 20) -> Markup:
        preset = cls.get_preset(preset_id) or AVATAR_PRESETS[0]
        px = max(12, min(96, int(size)))
        return Markup(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{px}" height="{px}" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" '
            f'stroke-linecap="round" stroke-linejoin="round" class="beaker-avatar-svg" '
            f'data-avatar-preset-icon="{preset.id}" aria-hidden="true">{preset.svg_inner}</svg>'
        )

    @classmethod
    def compute_initials(cls, display_name: str | None, username: str | None = None) -> str:
        source = (display_name or "").strip() or (username or "").strip()
        if not source:
            return "?"
        tokens = [
            "".join(ch for ch in part if ch.isalnum())
            for part in source.replace("_", " ").replace("-", " ").replace(".", " ").split()
        ]
        tokens = [tok for tok in tokens if tok]
        if len(tokens) >= 2:
            return (tokens[0][0] + tokens[-1][0]).upper()
        if len(tokens) == 1:
            return tokens[0][:2].upper()
        alnum = "".join(ch for ch in source if ch.isalnum())
        return (alnum[:2] or "?").upper()

    @classmethod
    def compute_tone_index(cls, seed: str | None) -> int:
        raw = (seed or "beaker").strip().lower().encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        return digest[0] % 6

    @classmethod
    def save_uploaded_avatar(
        cls,
        user_id: int,
        raw_bytes: bytes,
        *,
        previous_filename: str | None = None,
    ) -> str:
        if not raw_bytes:
            raise AvatarValidationError("empty", "Avatar image must not be empty.")
        if len(raw_bytes) > MAX_AVATAR_BYTES:
            raise AvatarValidationError(
                "too_large",
                "Avatar image exceeds the maximum size of 2 MB.",
            )

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                src_format = (img.format or "").upper()
                if src_format not in ALLOWED_AVATAR_PIL_FORMATS:
                    raise AvatarValidationError(
                        "invalid_format",
                        "Unsupported image format. Allowed formats: PNG, JPEG, WebP.",
                    )
                img.load()
                oriented = ImageOps.exif_transpose(img)
                w, h = oriented.size
                if w < 1 or h < 1:
                    raise AvatarValidationError("invalid_format", "Invalid image dimensions.")

                # Center-square crop, then high-quality Lanczos resize to 256x256 px
                side = min(w, h)
                left = max(0, (w - side) // 2)
                top = max(0, (h - side) // 2)
                square = oriented.crop((left, top, left + side, top + side))

                has_alpha = square.mode in ("RGBA", "LA") or (
                    square.mode == "P" and "transparency" in square.info
                )
                if src_format == "WEBP":
                    target_mode = "RGBA" if has_alpha else "RGB"
                    resized = square.convert(target_mode).resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="WEBP", quality=90, method=4)
                    ext = ".webp"
                elif has_alpha or src_format == "PNG":
                    target_mode = "RGBA" if has_alpha else "RGB"
                    resized = square.convert(target_mode).resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="PNG", optimize=True)
                    ext = ".png"
                else:
                    resized = square.convert("RGB").resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="JPEG", quality=90, optimize=True)
                    ext = ".jpg"

                out_bytes = out_buf.getvalue()
        except AvatarValidationError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise AvatarValidationError(
                "invalid_format",
                "Unsupported or corrupted image file. Allowed formats: PNG, JPEG, WebP.",
            ) from exc

        settings = get_settings()
        avatars_root = settings.avatars_dir.resolve()
        avatars_root.mkdir(parents=True, exist_ok=True)

        filename = f"u{int(user_id)}_{uuid.uuid4().hex[:12]}{ext}"
        dest = (avatars_root / filename).resolve()
        if dest.parent != avatars_root:
            raise AvatarValidationError("invalid_format", "Invalid destination avatar filename.")
        dest.write_bytes(out_bytes)

        if previous_filename and previous_filename != filename:
            cls.delete_avatar_file(previous_filename)

        return filename

    @classmethod
    def resolve_avatar_file(cls, filename: str | None) -> tuple[Path, str] | None:
        clean = (filename or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean:
            return None
        ext = Path(clean).suffix.lower()
        media_type = _EXT_TO_MEDIA_TYPE.get(ext)
        if media_type is None:
            return None
        avatars_root = get_settings().avatars_dir.resolve()
        candidate = (avatars_root / clean).resolve()
        if candidate.parent != avatars_root or not candidate.is_file():
            return None
        return candidate, media_type

    @classmethod
    def delete_avatar_file(cls, filename: str | None) -> bool:
        resolved = cls.resolve_avatar_file(filename)
        if resolved is None:
            return False
        path, _ = resolved
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @classmethod
    def extract_user_info(cls, user_or_ctx: Any) -> dict[str, Any]:
        """Normalize CurrentUserContext, User model, dict, or None for template rendering."""
        if user_or_ctx is None:
            return {
                "id": 0,
                "username": "guest",
                "display_name": "Guest",
                "bio": "",
                "avatar_type": "guest",
                "avatar_value": None,
                "is_guest": True,
                "initials": "?",
                "tone": 0,
                "cache_v": "",
            }

        inner = getattr(user_or_ctx, "user", None)
        target = inner if inner is not None else user_or_ctx

        if isinstance(target, dict):
            uid = int(target.get("id") or target.get("user_id") or 0)
            username = str(target.get("username") or "").strip()
            display_name = str(target.get("display_name") or username or "").strip()
            bio = str(target.get("bio") or "").strip()
            avatar_type = str(target.get("avatar_type") or "initials").strip().lower()
            avatar_value = str(target.get("avatar_value") or "").strip() or None
        else:
            uid = int(getattr(target, "id", 0) or 0)
            username = str(getattr(target, "username", "") or "").strip()
            display_name = str(getattr(target, "display_name", "") or username or "").strip()
            bio = str(getattr(target, "bio", "") or "").strip()
            avatar_type = str(getattr(target, "avatar_type", "initials") or "initials").strip().lower()
            raw_val = getattr(target, "avatar_value", None)
            avatar_value = str(raw_val).strip() if raw_val else None

        is_guest = bool(uid <= 0 or not username or username.lower() == "guest")
        if is_guest:
            return {
                "id": 0,
                "username": "guest",
                "display_name": display_name or "Guest",
                "bio": "",
                "avatar_type": "guest",
                "avatar_value": None,
                "is_guest": True,
                "initials": "?",
                "tone": 0,
                "cache_v": "",
            }

        if avatar_type == "upload" and avatar_value:
            resolved = cls.resolve_avatar_file(avatar_value)
            if resolved is None:
                avatar_type = "initials"
                avatar_value = None
        elif avatar_type == "preset":
            if cls.get_preset(avatar_value) is None:
                avatar_type = "initials"
                avatar_value = None
        else:
            avatar_type = "initials"
            avatar_value = None

        return {
            "id": uid,
            "username": username,
            "display_name": display_name or username,
            "bio": bio,
            "avatar_type": avatar_type,
            "avatar_value": avatar_value,
            "is_guest": False,
            "initials": cls.compute_initials(display_name, username),
            "tone": cls.compute_tone_index(username),
            "cache_v": Path(avatar_value).stem if avatar_value else "",
        }
