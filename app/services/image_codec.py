from __future__ import annotations

import io
import math
import warnings
from threading import BoundedSemaphore
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from app.memory import trim_memory
from app.schemas.flashcard import CropBox
from app.services.sticker_service import StickerError, sticker

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
# Longest side in pixels; other photos keep up to 1600.
_TARGET_MAX = {"sticker": 768, "avatar": 640}

_sticker_gate = BoundedSemaphore(1)
_photo_gate = BoundedSemaphore(2)
_STYLE_LIMITS: dict[str, dict[str, Any]] = {
    "photo": {
        "gate": _photo_gate,
        "semaphores": {},
        "concurrency": 2,
        "max_waiters": 4,
        "timeout": 3.0,
        "error_code": "IMAGE_PROCESSING_BUSY",
    },
    "sticker": {
        "gate": _sticker_gate,
        "semaphores": {},
        "concurrency": 1,
        "max_waiters": 2,
        "timeout": 2.0,
        "error_code": "STICKER_BUSY",
    },
}


class CardImageError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.status = status


def _style_limit(style: str) -> dict[str, Any]:
    return _STYLE_LIMITS["sticker" if style == "sticker" else "photo"]


def _subsample_jpeg(source: Image.Image, crop: CropBox | None, target_max: int) -> None:
    if crop is None:
        cw, ch = float(source.width), float(source.height)
    else:
        transposed = source.getexif().get(274) in {5, 6, 7, 8}
        cw = source.width * (crop.height if transposed else crop.width)
        ch = source.height * (crop.width if transposed else crop.height)
    if (scale := max(cw, ch) / target_max) >= 2.0:
        source.draft(
            "RGB",
            (max(1, int(source.width / scale)), max(1, int(source.height / scale))),
        )


def prepare_image(data: bytes, crop: CropBox | None = None, *, style: str = "photo") -> bytes:
    limit = _style_limit(style)
    if not limit["gate"].acquire(blocking=False):
        raise CardImageError(limit["error_code"], 429)
    try:
        return _prepare_image(data, crop, style=style)
    finally:
        limit["gate"].release()


def _prepare_image(data: bytes, crop: CropBox | None = None, *, style: str = "photo") -> bytes:
    if not data:
        raise CardImageError("FILE_EMPTY")
    if len(data) > MAX_IMAGE_BYTES:
        raise CardImageError("IMAGE_TOO_LARGE", 413)
    raw_pixels = 0
    source: Image.Image | None = None
    image: Image.Image | None = None
    out_img: Image.Image | None = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data), formats=("JPEG", "PNG"))
            raw_format = source.format
            raw_pixels = source.width * source.height
            if raw_pixels > MAX_IMAGE_PIXELS:
                raise CardImageError("IMAGE_PIXEL_LIMIT_EXCEEDED", 413)
            target_max = _TARGET_MAX.get(style, 1600)
            if raw_format == "JPEG":
                _subsample_jpeg(source, crop, target_max)
            source.load()
            # Rekognition rotates JPEG EXIF coordinates but leaves PNG coordinates raw.
            if raw_format == "JPEG":
                ImageOps.exif_transpose(source, in_place=True)
            if crop is not None:
                w, h = source.size
                left, top = math.floor(crop.left * w), math.floor(crop.top * h)
                right = min(w, max(left + 1, math.ceil((crop.left + crop.width) * w)))
                bottom = min(h, max(top + 1, math.ceil((crop.top + crop.height) * h)))
                image = source.crop((left, top, right, bottom))
                source.close()
                source = None
            else:
                image = source
                source = None
            if raw_format == "PNG":
                ImageOps.exif_transpose(image, in_place=True)
            image.thumbnail((target_max, target_max), Image.Resampling.LANCZOS)
            has_alpha = image.mode in ("RGBA", "LA") or "transparency" in image.info
            output = io.BytesIO()
            if style == "sticker":
                image.info.clear()
                setattr(image, "_exif", None)
                if raw_pixels >= 1_000_000:
                    trim_memory()
                try:
                    out_img = sticker(image)
                except StickerError as exc:
                    raise CardImageError(str(exc), 503 if "MODEL" in str(exc) else 422) from exc
                out_img.save(output, format="PNG", compress_level=6)
                return output.getvalue()

            if has_alpha:
                rgba = image.convert("RGBA")
                try:
                    out_img = Image.new("RGB", rgba.size, "white")
                    out_img.paste(rgba, mask=rgba.getchannel("A"))
                finally:
                    rgba.close()
            else:
                image.info.clear()
                setattr(image, "_exif", None)
                out_img = image if image.mode == "RGB" else image.convert("RGB")
            out_img.save(output, format="JPEG", quality=85, optimize=True)
            return output.getvalue()
    except CardImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise CardImageError("IMAGE_PIXEL_LIMIT_EXCEEDED", 413) from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise CardImageError("INVALID_IMAGE_DATA") from exc
    finally:
        if out_img is not None and out_img is not image:
            out_img.close()
        if source is not None:
            source.close()
        if image is not None:
            image.close()
        if style != "sticker" and raw_pixels >= 1_000_000:
            trim_memory()
