"""Artwork upload validation without decoding pixel data.

Accepts JPEG, PNG and still WebP. The container format is parsed strictly,
dimensions come from the header, and metadata blocks (EXIF, XMP, IPTC, text
chunks) are removed so uploads cannot leak location or camera data.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

MIME = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


class ImageError(ValueError):
    pass


@dataclass(frozen=True)
class ImageInfo:
    kind: str
    width: int
    height: int

    @property
    def mime(self):
        return MIME[self.kind]


def sniff(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise ImageError("unsupported image format (use JPEG, PNG or WebP)")


_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
# Keep JFIF (APP0), ICC profile (APP2) and Adobe colour transform (APP14).
_JPEG_KEEP_APP = {0xE0, 0xE2, 0xEE}


def _jpeg(data: bytes, strip: bool):
    out = bytearray(b"\xff\xd8")
    i, n = 2, len(data)
    size = None
    while True:
        if i + 4 > n or data[i] != 0xFF:
            raise ImageError("malformed JPEG")
        while i < n and data[i] == 0xFF:  # fill bytes
            i += 1
        if i >= n:
            raise ImageError("malformed JPEG")
        marker = data[i]
        i += 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            raise ImageError("malformed JPEG")
        if marker == 0xD9:
            raise ImageError("JPEG has no image data")
        if i + 2 > n:
            raise ImageError("truncated JPEG")
        length = struct.unpack(">H", data[i:i + 2])[0]
        if length < 2 or i + length > n:
            raise ImageError("truncated JPEG")
        segment = data[i + 2:i + length]
        if marker in _SOF:
            if len(segment) < 6:
                raise ImageError("malformed JPEG frame")
            h, w = struct.unpack(">HH", segment[1:5])
            size = (w, h)
        drop = strip and ((0xE0 <= marker <= 0xEF and marker not in _JPEG_KEEP_APP) or marker == 0xFE)
        if not drop:
            out += bytes((0xFF, marker)) + data[i:i + length]
        i += length
        if marker == 0xDA:  # start of scan: entropy-coded data follows verbatim
            if size is None:
                raise ImageError("JPEG frame header missing")
            eoi = data.rfind(b"\xff\xd9", i)
            if eoi < 0:
                raise ImageError("truncated JPEG")
            # Anything appended after the final EOI (polyglot payloads) is dropped.
            out += data[i:eoi + 2] if strip else data[i:]
            return size, bytes(out)


_PNG_DROP = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}


def _png(data: bytes, strip: bool):
    out = bytearray(data[:8])
    i, n = 8, len(data)
    size, first, ended, animated = None, True, False, False
    while i < n:
        if i + 12 > n:
            raise ImageError("truncated PNG")
        length = struct.unpack(">I", data[i:i + 4])[0]
        ctype = data[i + 4:i + 8]
        end = i + 12 + length
        if length > n or end > n or not ctype.isalpha():
            raise ImageError("malformed PNG")
        body = data[i + 8:i + 8 + length]
        crc = struct.unpack(">I", data[i + 8 + length:end])[0]
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc:
            raise ImageError("PNG checksum mismatch")
        if first:
            if ctype != b"IHDR" or length != 13:
                raise ImageError("malformed PNG header")
            size = struct.unpack(">II", body[:8])
            first = False
        if ctype == b"acTL":
            animated = True
        if not (strip and ctype in _PNG_DROP):
            out += data[i:end]
        i = end
        if ctype == b"IEND":
            ended = True
            break
    if not ended or size is None:
        raise ImageError("truncated PNG")
    if animated:
        raise ImageError("animated PNG is not supported")
    return size, bytes(out)


def _webp(data: bytes, strip: bool):
    n = len(data)
    riff = struct.unpack("<I", data[4:8])[0]
    if riff + 8 != n or n < 20:
        raise ImageError("malformed WebP")
    i = 12
    chunks, size, vp8x = [], None, None
    while i < n:
        if i + 8 > n:
            raise ImageError("truncated WebP")
        ctype = data[i:i + 4]
        length = struct.unpack("<I", data[i + 4:i + 8])[0]
        padded = length + (length & 1)
        if i + 8 + padded > n:
            raise ImageError("truncated WebP")
        body = data[i + 8:i + 8 + length]
        if ctype == b"VP8X":
            if length < 10:
                raise ImageError("malformed WebP")
            flags = body[0]
            if flags & 0x02:
                raise ImageError("animated WebP is not supported")
            w = 1 + int.from_bytes(body[4:7], "little")
            h = 1 + int.from_bytes(body[7:10], "little")
            size, vp8x = (w, h), len(chunks)
        elif ctype == b"VP8 " and size is None:
            if length < 10 or body[3:6] != b"\x9d\x01\x2a":
                raise ImageError("malformed WebP")
            w, h = struct.unpack("<HH", body[6:10])
            size = (w & 0x3FFF, h & 0x3FFF)
        elif ctype == b"VP8L" and size is None:
            if length < 5 or body[0] != 0x2F:
                raise ImageError("malformed WebP")
            bits = int.from_bytes(body[1:5], "little")
            size = ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
        elif ctype in (b"ANIM", b"ANMF"):
            raise ImageError("animated WebP is not supported")
        if not (strip and ctype in (b"EXIF", b"XMP ")):
            chunks.append(bytearray(data[i:i + 8 + padded]))
        i += 8 + padded
    if size is None:
        raise ImageError("WebP has no image data")
    if strip and vp8x is not None:
        chunks[vp8x][8] &= ~(0x08 | 0x04) & 0xFF  # clear EXIF and XMP flags
    payload = b"WEBP" + b"".join(bytes(c) for c in chunks)
    return size, b"RIFF" + struct.pack("<I", len(payload)) + payload


_PARSERS = {"jpeg": _jpeg, "png": _png, "webp": _webp}


def validate(data: bytes, declared_type: str, *, max_bytes: int, min_side: int = 64,
             max_side: int = 10000, max_pixels: int = 40_000_000, strip: bool = True):
    """Validate an upload and return (ImageInfo, cleaned_bytes)."""
    if not data:
        raise ImageError("empty upload")
    if len(data) > max_bytes:
        raise ImageError("image is too large")
    kind = sniff(data)
    if declared_type != MIME[kind]:
        raise ImageError("declared content type does not match the image data")
    try:
        (w, h), cleaned = _PARSERS[kind](data, strip)
    except (struct.error, IndexError):
        raise ImageError("malformed image") from None
    if w < min_side or h < min_side:
        raise ImageError(f"image must be at least {min_side}×{min_side} pixels")
    if w > max_side or h > max_side or w * h > max_pixels:
        raise ImageError("image dimensions are too large")
    return ImageInfo(kind, w, h), cleaned
