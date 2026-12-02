"""Minimal dependency-free image input/output for binary plates.

Readers accept the common uncompressed/lossless containers that a user may
feed to the CLI: PNG (8/1-bit grayscale, RGB, RGBA, palette), BMP
(uncompressed 1/4/8/24/32 bpp) and Netpbm P1/P2/P3/P4/P5/P6.  Any
continuous-tone input is thresholded at 128 (luminance) to obtain the binary
plate; the BPL1 compressor itself never sees another compressed format.

Writers produce P4 PBM (native 1-bit) and 8-bit grayscale PNG so decoded
plates can be opened by external image tools.
"""

from __future__ import annotations

import struct
import zlib

from .plate import Plate, BLACK, WHITE


class ImageLoadError(ValueError):
    pass


def _luminance(r: int, g: int, b: int) -> int:
    return (299 * r + 587 * g + 114 * b) // 1000


def _threshold(gray: int, threshold: int = 128, invert: bool = False) -> int:
    ink = BLACK if gray < threshold else WHITE
    return 1 - ink if invert else ink


# ---------------------------------------------------------------------------
# Netpbm
# ---------------------------------------------------------------------------


def _read_pnm(data: bytes) -> Plate:
    pos = 0

    def token() -> bytes:
        nonlocal pos
        while True:
            while pos < len(data) and data[pos] in b" \t\n\r":
                pos += 1
            if pos < len(data) and data[pos] == ord("#"):
                while pos < len(data) and data[pos] not in b"\n\r":
                    pos += 1
                continue
            break
        start = pos
        while pos < len(data) and data[pos] not in b" \t\n\r":
            pos += 1
        return data[start:pos]

    magic = token()
    if magic not in (b"P1", b"P2", b"P3", b"P4", b"P5", b"P6"):
        raise ImageLoadError(f"unknown PNM magic {magic!r}")
    width = int(token())
    height = int(token())
    maxval = 1
    if magic in (b"P2", b"P3", b"P5", b"P6"):
        maxval = int(token())
    # single whitespace after the last header token
    if pos < len(data) and data[pos] in b" \t\n\r":
        pos += 1

    p = Plate(width, height)
    if magic == b"P1":
        for i in range(width * height):
            v = int(token())
            p.pixels[i] = BLACK if v == 1 else WHITE
    elif magic == b"P4":
        row_bytes = (width + 7) // 8
        for y in range(height):
            chunk = data[pos + y * row_bytes:pos + (y + 1) * row_bytes]
            for x in range(width):
                if (chunk[x >> 3] >> (7 - (x & 7))) & 1:
                    p.pixels[y * width + x] = BLACK
        return p
    elif magic == b"P5":
        for i in range(width * height):
            raw = data[pos + i]
            gray = raw * 255 // maxval if maxval > 0 else raw
            p.pixels[i] = _threshold(gray)
    elif magic == b"P2":
        for i in range(width * height):
            gray = int(token()) * 255 // maxval
            p.pixels[i] = _threshold(gray)
    elif magic == b"P6":
        for i in range(width * height):
            r, g, b = data[pos + 3 * i:pos + 3 * i + 3]
            p.pixels[i] = _threshold(_luminance(r, g, b))
    elif magic == b"P3":
        for i in range(width * height):
            r = int(token()); g = int(token()); b = int(token())
            gray = _luminance(r * 255 // maxval, g * 255 // maxval, b * 255 // maxval)
            p.pixels[i] = _threshold(gray)
    return p


# ---------------------------------------------------------------------------
# BMP
# ---------------------------------------------------------------------------


def _read_bmp(data: bytes) -> Plate:
    if data[:2] != b"BM":
        raise ImageLoadError("not a BMP file")
    off = struct.unpack_from("<I", data, 10)[0]
    hdr_size = struct.unpack_from("<I", data, 14)[0]
    width = struct.unpack_from("<i", data, 18)[0]
    height_signed = struct.unpack_from("<i", data, 22)[0]
    planes = struct.unpack_from("<H", data, 26)[0]
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]
    if planes != 1:
        raise ImageLoadError("BMP planes != 1")
    if compression not in (0, 3):
        raise ImageLoadError(f"BMP compression {compression} unsupported")
    top_down = height_signed < 0
    height = abs(height_signed)
    if width <= 0 or height <= 0:
        raise ImageLoadError("bad BMP dimensions")

    palette: list[tuple[int, int, int]] = []
    if bpp <= 8:
        pal_count = struct.unpack_from("<I", data, 46)[0] or (1 << bpp)
        pal_off = 14 + hdr_size
        for i in range(pal_count):
            b, g, r, _a = data[pal_off + 4 * i:pal_off + 4 * i + 4]
            palette.append((r, g, b))

    row_bytes = ((width * bpp + 31) // 32) * 4
    p = Plate(width, height)
    for row in range(height):
        src_y = row if top_down else height - 1 - row
        base = off + src_y * row_bytes
        for x in range(width):
            if bpp == 1:
                byte = data[base + (x >> 3)]
                idx = (byte >> (7 - (x & 7))) & 1
                gray = palette[idx][0] if palette else 0 if idx else 255
            elif bpp == 4:
                byte = data[base + (x >> 1)]
                idx = (byte >> (4 if x & 1 == 0 else 0)) & 0x0F
                gray = palette[idx][0] if idx < len(palette) else 0
            elif bpp == 8:
                idx = data[base + x]
                gray = palette[idx][0] if idx < len(palette) else idx
            elif bpp in (24, 32):
                px = base + x * (bpp // 8)
                b, g, r = data[px], data[px + 1], data[px + 2]
                gray = _luminance(r, g, b)
            else:
                raise ImageLoadError(f"BMP bpp {bpp} unsupported")
            p.pixels[row * width + x] = _threshold(gray)
    return p


# ---------------------------------------------------------------------------
# PNG (subset: non-interlaced, 1/2/4/8-bit gray/palette/RGB/RGBA)
# ---------------------------------------------------------------------------

_PNG_UNFILTER = (
    lambda raw, i, bpp: raw[i],
)


def _png_unfilter(raw: bytes, width: int, height: int, channels: int, bitdepth: int) -> bytes:
    stride = (width * bitdepth + 7) // 8 * channels if bitdepth < 8 else width * channels
    out = bytearray(stride * height)
    prev = bytearray(stride)
    pos = 0
    bpp = max(1, (bitdepth * channels + 7) // 8)
    for y in range(height):
        ftype = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        for i in range(stride):
            left = line[i - bpp] if i >= bpp else 0
            up = prev[i]
            ul = prev[i - bpp] if i >= bpp else 0
            if ftype == 1:  # Sub
                line[i] = (line[i] + left) & 0xFF
            elif ftype == 2:  # Up
                line[i] = (line[i] + up) & 0xFF
            elif ftype == 3:  # Average
                line[i] = (line[i] + ((left + up) // 2)) & 0xFF
            elif ftype == 4:  # Paeth
                a, b, c = left, up, ul
                pred = a + b - c
                pa, pb, pc = abs(pred - a), abs(pred - b), abs(pred - c)
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                line[i] = (line[i] + pr) & 0xFF
            elif ftype != 0:
                raise ImageLoadError(f"PNG filter {ftype} unsupported")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return bytes(out)


def _read_png(data: bytes) -> Plate:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageLoadError("not a PNG file")
    pos = 8
    width = height = bitdepth = colortype = None
    palette: list[tuple[int, int, int]] = []
    idat = bytearray()
    while pos + 12 <= len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bitdepth, colortype, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if comp != 0 or filt != 0:
                raise ImageLoadError("unsupported PNG compression/filter method")
            if interlace != 0:
                raise ImageLoadError("interlaced PNG (Adam7) unsupported by built-in reader")
        elif ctype == b"PLTE":
            for i in range(0, len(chunk), 3):
                palette.append((chunk[i], chunk[i + 1], chunk[i + 2]))
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if width is None:
        raise ImageLoadError("PNG missing IHDR")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colortype)
    if channels is None or bitdepth not in (1, 2, 4, 8, 16):
        raise ImageLoadError(
            f"PNG color type {colortype}/depth {bitdepth} unsupported"
        )
    if bitdepth == 16:
        raise ImageLoadError("16-bit PNG unsupported")
    raw = zlib.decompress(bytes(idat))
    pixels = _png_unfilter(raw, width, height, channels, bitdepth)
    p = Plate(width, height)

    def sample_gray(x: int, y: int) -> int:
        if colortype == 0:
            if bitdepth == 8:
                return pixels[y * width + x]
            byte = pixels[y * ((width * bitdepth + 7) // 8) + (x * bitdepth) // 8]
            shift = 8 - bitdepth - ((x * bitdepth) & 7)
            v = (byte >> shift) & ((1 << bitdepth) - 1)
            return v * 255 // ((1 << bitdepth) - 1)
        if colortype == 3:
            if bitdepth == 8:
                idx = pixels[y * width + x]
            else:
                stride = (width * bitdepth + 7) // 8
                byte = pixels[y * stride + (x * bitdepth) // 8]
                shift = 8 - bitdepth - ((x * bitdepth) & 7)
                idx = (byte >> shift) & ((1 << bitdepth) - 1)
            r, g, b = palette[idx]
            return _luminance(r, g, b)
        stride = width * channels
        i = y * stride + x * channels
        if colortype == 2:
            return _luminance(pixels[i], pixels[i + 1], pixels[i + 2])
        if colortype == 4:
            return pixels[i]
        return _luminance(pixels[i], pixels[i + 1], pixels[i + 2])  # RGBA

    for y in range(height):
        for x in range(width):
            p.pixels[y * width + x] = _threshold(sample_gray(x, y))
    return p


def load_image(path: str) -> Plate:
    with open(path, "rb") as f:
        data = f.read()
    return load_image_bytes(data, path)


def load_image_bytes(data: bytes, name: str = "") -> Plate:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _read_png(data)
    if data[:2] == b"BM":
        return _read_bmp(data)
    if data[:2] in (b"P1", b"P2", b"P3", b"P4", b"P5", b"P6") or data[:1] == b"P":
        return _read_pnm(data)
    raise ImageLoadError(
        f"unsupported image format for {name or 'input'} "
        "(built-in reader supports PNG/BMP/PBM/PGM/PPM)"
    )


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


def write_pbm(plate: Plate, path: str) -> None:
    packed = plate.packed()
    with open(path, "wb") as f:
        f.write(f"P4\n{plate.width} {plate.height}\n".encode("ascii"))
        f.write(packed)


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    chunk = ctype + payload
    crc = zlib.crc32(chunk) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk + struct.pack(">I", crc)


def write_png(plate: Plate, path: str) -> None:
    """Write 8-bit grayscale PNG (black ink -> 0, white paper -> 255)."""
    w, h = plate.width, plate.height
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter: none
        row = plate.row(y)
        for v in row:
            raw.append(0 if v == BLACK else 255)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    data = b"\x89PNG\r\n\x1a\n"
    data += _png_chunk(b"IHDR", ihdr)
    data += _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    data += _png_chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(data)
