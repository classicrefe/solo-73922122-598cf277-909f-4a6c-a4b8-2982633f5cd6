"""PNG validation and crop helpers.

Only 8-bit, single-channel grayscale PNG files (PNG colour type 0, bit
depth 8) are accepted.  Pixel comparisons always operate on decoded pixel
bytes, never on file bytes, so re-encoding the same picture does not count
as a change.
"""

from __future__ import annotations

import hashlib
import io
import struct

from PIL import Image

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ImageValidationError(ValueError):
    """The uploaded file is not an acceptable 8-bit grayscale PNG."""


def _check_png_header(data: bytes) -> None:
    if len(data) < 33 or data[:8] != PNG_SIGNATURE:
        raise ImageValidationError("文件不是 PNG")
    length = struct.unpack(">I", data[8:12])[0]
    chunk_type = data[12:16]
    if chunk_type != b"IHDR" or length != 13:
        raise ImageValidationError("PNG 缺少合法的 IHDR")
    bit_depth = data[24]
    colour_type = data[25]
    if bit_depth != 8:
        raise ImageValidationError(f"PNG 位深为 {bit_depth}，要求 8 位")
    if colour_type != 0:
        raise ImageValidationError(f"PNG 颜色类型为 {colour_type}，要求灰度（0）")


def load_gray_png(data: bytes) -> Image.Image:
    """Validate an upload and return a fully loaded mode-L image."""
    _check_png_header(data)
    try:
        probe = Image.open(io.BytesIO(data))
        if probe.format != "PNG":
            raise ImageValidationError("文件不是 PNG")
        if probe.mode != "L":
            raise ImageValidationError(f"像素模式为 {probe.mode}，要求 8 位灰度")
        probe.verify()
        # verify() leaves the image unusable; reopen for actual pixel access.
        image = Image.open(io.BytesIO(data))
        image.load()
    except ImageValidationError:
        raise
    except Exception as exc:  # Pillow raises several exception types
        raise ImageValidationError(f"PNG 无法解码: {exc}") from exc
    if image.mode != "L" or image.format != "PNG":
        raise ImageValidationError("PNG 解码后不是 8 位灰度图")
    if image.width < 1 or image.height < 1:
        raise ImageValidationError("图像尺寸非法")
    return image


def crop_box(image: Image.Image, box: dict) -> Image.Image:
    left, top = box["x"], box["y"]
    right, bottom = left + box["w"], top + box["h"]
    return image.crop((left, top, right, bottom))


def crop_fingerprint(image: Image.Image, box: dict) -> str:
    """Hash the decoded pixels of one answer box."""
    crop = crop_box(image, box)
    return hashlib.sha256(crop.tobytes()).hexdigest()


def image_fingerprint(image: Image.Image) -> str:
    """Hash the decoded pixels of a whole 8-bit grayscale image (the 样题)."""
    if image.mode != "L":
        raise ImageValidationError("指纹计算要求 8 位灰度图")
    return hashlib.sha256(image.tobytes()).hexdigest()


def crop_png_bytes(image: Image.Image, box: dict) -> bytes:
    crop = crop_box(image, box)
    output = io.BytesIO()
    crop.save(output, format="PNG")
    return output.getvalue()
