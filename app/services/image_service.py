from __future__ import annotations

import base64
import io
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from app.config import get_settings


@dataclass
class ProcessedCaptureImage:
    jpeg_bytes: bytes
    width: int
    height: int
    size_kb: float
    mime_type: str = "image/jpeg"


class ImageService:
    """Image orientation, max-1600px LLM scaling, high-res 3200px local preview staging, and upload management."""

    MAX_EDGE_PX = 1600
    JPEG_QUALITY = 85
    MAX_PREVIEW_EDGE_PX = 3200
    PREVIEW_JPEG_QUALITY = 92

    @classmethod
    def decode_data_url(cls, data_url: str) -> bytes:
        raw = (data_url or "").strip()
        if not raw:
            raise ValueError("Empty image data URL.")
        if "," in raw and raw.startswith("data:"):
            _, b64_part = raw.split(",", 1)
        else:
            b64_part = raw
        return base64.b64decode(b64_part)

    @classmethod
    def normalize_and_compress(
        cls,
        raw_bytes: bytes,
        *,
        max_edge: int = MAX_EDGE_PX,
        quality: int = JPEG_QUALITY,
    ) -> ProcessedCaptureImage:
        if not raw_bytes:
            raise ValueError("Empty image payload.")

        with Image.open(io.BytesIO(raw_bytes)) as img:
            oriented = ImageOps.exif_transpose(img)
            if oriented.mode in ("RGBA", "LA") or (
                oriented.mode == "P" and "transparency" in oriented.info
            ):
                rgba = oriented.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            elif oriented.mode != "RGB":
                rgb = oriented.convert("RGB")
            else:
                rgb = oriented.copy()

            w, h = rgb.size
            longest = max(w, h)
            if longest > max_edge:
                scale = max_edge / float(longest)
                new_w = max(1, round(w * scale))
                new_h = max(1, round(h * scale))
                rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)

            out_buf = io.BytesIO()
            rgb.save(out_buf, format="JPEG", quality=quality, optimize=True)
            jpeg_bytes = out_buf.getvalue()
            final_w, final_h = rgb.size

        return ProcessedCaptureImage(
            jpeg_bytes=jpeg_bytes,
            width=final_w,
            height=final_h,
            size_kb=round(len(jpeg_bytes) / 1024.0, 1),
            mime_type="image/jpeg",
        )

    @classmethod
    def save_staged_capture(
        cls,
        processed: ProcessedCaptureImage,
        *,
        raw_bytes: bytes | None = None,
    ) -> str:
        settings = get_settings()
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        filename = f"staged_{uuid.uuid4().hex[:14]}.jpg"
        dest = settings.uploads_dir / filename

        payload_bytes = processed.jpeg_bytes
        if raw_bytes and max(processed.width, processed.height) >= cls.MAX_EDGE_PX:
            try:
                high_res = cls.normalize_and_compress(
                    raw_bytes,
                    max_edge=cls.MAX_PREVIEW_EDGE_PX,
                    quality=cls.PREVIEW_JPEG_QUALITY,
                )
                payload_bytes = high_res.jpeg_bytes
            except Exception:
                payload_bytes = processed.jpeg_bytes

        dest.write_bytes(payload_bytes)
        return f"/uploads/{filename}"

    @classmethod
    def crop_staged_region(
        cls,
        staged_url: str,
        *,
        x: float,
        y: float,
        w: float,
        h: float,
        padding: float = 0.14,
        rotation_deg: int = 0,
    ) -> ProcessedCaptureImage:
        staged_path = cls.resolve_upload_url(staged_url)
        if staged_path is None:
            raise FileNotFoundError("Staged capture image not found.")

        with Image.open(staged_path) as img:
            oriented = ImageOps.exif_transpose(img)
            rgb = oriented.convert("RGB") if oriented.mode != "RGB" else oriented.copy()
            iw, ih = rgb.size

            pad_x = w * max(0.0, min(0.5, padding))
            pad_y = h * max(0.0, min(0.5, padding))
            x0 = max(0.0, min(0.985, x - pad_x))
            y0 = max(0.0, min(0.985, y - pad_y))
            x1 = max(x0 + 0.015, min(1.0, x + w + pad_x))
            y1 = max(y0 + 0.015, min(1.0, y + h + pad_y))

            left = max(0, min(iw - 1, round(x0 * iw)))
            top = max(0, min(ih - 1, round(y0 * ih)))
            right = max(left + 1, min(iw, round(x1 * iw)))
            bottom = max(top + 1, min(ih, round(y1 * ih)))

            cropped = rgb.crop((left, top, right, bottom))
            rot = rotation_deg % 360
            if rot == 90:
                cropped = cropped.transpose(Image.Transpose.ROTATE_270)
            elif rot == 180:
                cropped = cropped.transpose(Image.Transpose.ROTATE_180)
            elif rot == 270:
                cropped = cropped.transpose(Image.Transpose.ROTATE_90)

            cw, ch = cropped.size
            longest = max(cw, ch)
            if longest > cls.MAX_EDGE_PX:
                scale = cls.MAX_EDGE_PX / float(longest)
                cropped = cropped.resize(
                    (max(1, round(cw * scale)), max(1, round(ch * scale))),
                    Image.Resampling.LANCZOS,
                )

            out_buf = io.BytesIO()
            cropped.save(out_buf, format="JPEG", quality=90, optimize=True)
            jpeg_bytes = out_buf.getvalue()
            final_w, final_h = cropped.size

        return ProcessedCaptureImage(
            jpeg_bytes=jpeg_bytes,
            width=final_w,
            height=final_h,
            size_kb=round(len(jpeg_bytes) / 1024.0, 1),
            mime_type="image/jpeg",
        )

    @classmethod
    def save_cropped_preview(
        cls,
        image_url: str | None,
        *,
        x: float,
        y: float,
        w: float,
        h: float,
        padding: float = 0.08,
    ) -> str | None:
        """Crop a normalized [0..1] {x, y, w, h} region from an uploaded image and persist `/uploads/crop_*.jpg`."""
        if not image_url:
            return None
        try:
            cropped = cls.crop_staged_region(
                image_url,
                x=max(0.0, min(0.98, float(x))),
                y=max(0.0, min(0.98, float(y))),
                w=max(0.02, min(1.0, float(w))),
                h=max(0.02, min(1.0, float(h))),
                padding=padding,
            )
        except Exception:
            return None
        settings = get_settings()
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        filename = f"crop_{uuid.uuid4().hex[:14]}.jpg"
        (settings.uploads_dir / filename).write_bytes(cropped.jpeg_bytes)
        return f"/uploads/{filename}"

    @classmethod
    def resolve_upload_url(cls, upload_url: str | None) -> Path | None:
        if not upload_url or not upload_url.startswith("/uploads/"):
            return None
        filename = upload_url.removeprefix("/uploads/").strip()
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        settings = get_settings()
        uploads_root = settings.uploads_dir.resolve()
        candidate = (uploads_root / filename).resolve()
        if candidate.parent != uploads_root or not candidate.is_file():
            return None
        return candidate

    @classmethod
    def finalize_item_image(
        cls,
        *,
        staged_url: str | None = None,
        new_upload_bytes: bytes | None = None,
    ) -> str | None:
        settings = get_settings()
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)

        if new_upload_bytes:
            processed = cls.normalize_and_compress(
                new_upload_bytes,
                max_edge=cls.MAX_PREVIEW_EDGE_PX,
                quality=cls.PREVIEW_JPEG_QUALITY,
            )
            filename = f"item_{uuid.uuid4().hex[:14]}.jpg"
            (settings.uploads_dir / filename).write_bytes(processed.jpeg_bytes)
            return f"/uploads/{filename}"

        staged_file = cls.resolve_upload_url(staged_url)
        if staged_file is not None:
            if staged_file.name.startswith("staged_"):
                final_name = f"item_{staged_file.name.removeprefix('staged_')}"
                final_path = settings.uploads_dir / final_name
                staged_file.replace(final_path)
                return f"/uploads/{final_name}"
            return f"/uploads/{staged_file.name}"

        # Support batch item creation sharing the same staged capture URL after item #1 promoted it
        if staged_url and staged_url.startswith("/uploads/staged_"):
            promoted_name = f"item_{staged_url.removeprefix('/uploads/staged_').strip()}"
            promoted_file = cls.resolve_upload_url(f"/uploads/{promoted_name}")
            if promoted_file is not None:
                return f"/uploads/{promoted_file.name}"

        return None
