"""Bounded image sanitization for dispute evidence (OD-7).

Evidence images routinely carry EXIF/IPTC/XMP metadata — GPS coordinates,
device identifiers, timestamps, thumbnails — that must never be served to
another party. This module re-encodes an uploaded image through Pillow
(decoding pixels only, never metadata) and returns fresh bytes with:

* orientation applied to pixels (EXIF orientation baked in, tag dropped),
* all metadata segments stripped (EXIF, XMP, IPTC, ICC profiles, comments,
  thumbnails, PNG text chunks),
* the result re-opened and verified metadata-free before it is returned.

Everything is bounded and fail-closed: oversized inputs, decompression
bombs, animated or unsupported formats, and truncated data raise
:class:`ImageRejectedError` instead of producing a derivative. Callers must
never fall back to the original bytes when this raises.

Pillow's ImageMath is deliberately never used (CVE-2026-137940, see the
pip-audit ignore in CI): only bounded decode/re-encode operations.
"""

from __future__ import annotations

import io
import warnings

from PIL import Image, ImageOps

MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_DIMENSION_PX = 8192
MAX_PIXELS = 25_000_000
MAX_OUTPUT_BYTES = 12 * 1024 * 1024

_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
_JPEG_QUALITY = 90


class ImageRejectedError(ValueError):
    """The image cannot be safely sanitized; serve nothing."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_bounds(image: Image.Image) -> None:
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ImageRejectedError("invalid_dimensions")
    if max(width, height) > MAX_DIMENSION_PX or width * height > MAX_PIXELS:
        raise ImageRejectedError("image_too_large")


def _clean_image(image: Image.Image) -> Image.Image:
    """Copy pixels into a metadata-free image in a servable mode."""
    if image.mode == "P":
        mode = "RGBA" if "transparency" in image.info else "RGB"
        return image.convert(mode)
    if image.mode == "LA":
        return image.convert("RGBA")
    if image.mode in {"RGB", "RGBA", "L", "CMYK", "I"}:
        clean = Image.new(image.mode, image.size)
        clean.paste(image)
        return clean
    raise ImageRejectedError("unsupported_mode")


def _verify(clean_bytes: bytes, *, expected_format: str, expected_size: tuple[int, int]) -> None:
    """Re-open the derivative and prove it carries no metadata."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with Image.open(io.BytesIO(clean_bytes)) as check:
                if check.format != expected_format or check.size != expected_size:
                    raise ImageRejectedError("verification_failed")
                if getattr(check, "n_frames", 1) != 1:
                    raise ImageRejectedError("verification_failed")
                if len(check.getexif()) != 0:
                    raise ImageRejectedError("metadata_survived_encoding")
                for key in ("exif", "icc_profile", "xml", "iptc", "comment", "jpeg"):
                    if key in check.info:
                        raise ImageRejectedError("metadata_survived_encoding")
        except ImageRejectedError:
            raise
        except Exception as exc:  # unidentifiable output must never ship
            raise ImageRejectedError("verification_failed") from exc
    if b"http://ns.adobe.com/xap/1.0/" in clean_bytes or b"Exif\x00\x00" in clean_bytes:
        raise ImageRejectedError("metadata_survived_encoding")


def sanitize_evidence_image(data: bytes) -> tuple[bytes, str]:
    """Return ``(sanitized_bytes, content_type)`` or raise ImageRejectedError."""
    if not data:
        raise ImageRejectedError("empty_image")
    if len(data) > MAX_INPUT_BYTES:
        raise ImageRejectedError("image_too_large")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with Image.open(io.BytesIO(data)) as image:
                source_format = image.format
                if source_format not in _ALLOWED_FORMATS:
                    raise ImageRejectedError("unsupported_format")
                if getattr(image, "n_frames", 1) != 1:
                    raise ImageRejectedError("animated_image_rejected")
                _check_bounds(image)
                # Bake orientation into pixels; the tag itself is dropped
                # because the copy below is built from pixels only.
                transposed = ImageOps.exif_transpose(image)
                clean = _clean_image(transposed)
                expected_size = clean.size
        except ImageRejectedError:
            raise
        except Image.DecompressionBombWarning as exc:
            raise ImageRejectedError("decompression_bomb") from exc
        except Exception as exc:
            raise ImageRejectedError("undecodable_image") from exc

    buffer = io.BytesIO()
    try:
        if source_format == "JPEG":
            save_image = clean if clean.mode != "RGBA" else clean.convert("RGB")
            if save_image.mode == "P":
                save_image = save_image.convert("RGB")
            save_image.save(buffer, format="JPEG", quality=_JPEG_QUALITY)
            content_type = "image/jpeg"
        else:
            clean.save(buffer, format=source_format)
            content_type = "image/png" if source_format == "PNG" else "image/webp"
    except Exception as exc:
        raise ImageRejectedError("encode_failed") from exc

    clean_bytes = buffer.getvalue()
    if len(clean_bytes) > MAX_OUTPUT_BYTES:
        raise ImageRejectedError("image_too_large")
    _verify(clean_bytes, expected_format=source_format, expected_size=expected_size)
    return clean_bytes, content_type
