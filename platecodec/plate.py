"""Binary plate image model.

A :class:`Plate` is a width x height grid of binary samples where ``1`` means
black ink and ``0`` means white paper.  Canonical packed rows are MSB-first,
one bit per pixel, padded to a whole byte.
"""

from __future__ import annotations

from dataclasses import dataclass

BLACK = 1
WHITE = 0


class PlateError(ValueError):
    pass


class Plate:
    """Mutable binary plate stored as a flat ``width*height`` byte array."""

    __slots__ = ("width", "height", "pixels")

    def __init__(self, width: int, height: int, pixels: bytes | bytearray | None = None):
        if not isinstance(width, int) or not isinstance(height, int):
            raise PlateError("width/height must be ints")
        if width <= 0 or height <= 0:
            raise PlateError("plate dimensions must be positive")
        if width > 65535 or height > 65535:
            raise PlateError("plate dimensions exceed BPL1 u16 range")
        self.width = width
        self.height = height
        if pixels is None:
            self.pixels = bytearray(width * height)
        else:
            if len(pixels) != width * height:
                raise PlateError(
                    f"pixel buffer length {len(pixels)} != {width}*{height}"
                )
            self.pixels = bytearray(pixels)

    # -- construction -------------------------------------------------------

    @classmethod
    def from_rows(cls, rows: list[bytes | bytearray]) -> "Plate":
        if not rows:
            raise PlateError("no rows")
        height = len(rows)
        width = len(rows[0])
        if width == 0:
            raise PlateError("empty row")
        flat = bytearray(width * height)
        for y, row in enumerate(rows):
            if len(row) != width:
                raise PlateError(f"row {y} has width {len(row)}, expected {width}")
            flat[y * width:(y + 1) * width] = row
        return cls(width, height, flat)

    @classmethod
    def from_packed(cls, width: int, height: int, packed: bytes | bytearray) -> "Plate":
        """Unpack MSB-first packed rows produced by :meth:`packed`."""
        row_bytes = (width + 7) // 8
        need = row_bytes * height
        if len(packed) < need:
            raise PlateError(f"packed data {len(packed)} < {need} bytes")
        pixels = bytearray(width * height)
        for y in range(height):
            base = y * row_bytes
            for x in range(width):
                if (packed[base + (x >> 3)] >> (7 - (x & 7))) & 1:
                    pixels[y * width + x] = BLACK
        return cls(width, height, pixels)

    def clone(self) -> "Plate":
        return Plate(self.width, self.height, self.pixels)

    # -- access -------------------------------------------------------------

    def row(self, y: int) -> bytearray:
        if not 0 <= y < self.height:
            raise IndexError(f"row {y} out of range [0,{self.height})")
        return self.pixels[y * self.width:(y + 1) * self.width]

    def set_row(self, y: int, values: bytes | bytearray) -> None:
        if len(values) != self.width:
            raise PlateError("row width mismatch")
        self.pixels[y * self.width:(y + 1) * self.width] = values

    def get(self, x: int, y: int) -> int:
        return self.pixels[y * self.width + x]

    def set(self, x: int, y: int, value: int) -> None:
        self.pixels[y * self.width + x] = 1 if value else 0

    # -- packing / comparison ----------------------------------------------

    def packed_row(self, y: int) -> bytes:
        row = self.row(y)
        out = bytearray((self.width + 7) // 8)
        for x, v in enumerate(row):
            if v:
                out[x >> 3] |= 1 << (7 - (x & 7))
        return bytes(out)

    def packed(self) -> bytes:
        row_bytes = (self.width + 7) // 8
        out = bytearray(row_bytes * self.height)
        for y in range(self.height):
            pr = self.packed_row(y)
            out[y * row_bytes:(y + 1) * row_bytes] = pr
        return bytes(out)

    def row_diff_counts(self, other: "Plate") -> list[int]:
        if other.width != self.width or other.height != self.height:
            raise PlateError("cannot compare plates of different dimensions")
        counts = [0] * self.height
        for y in range(self.height):
            a = self.pixels[y * self.width:(y + 1) * self.width]
            b = other.pixels[y * self.width:(y + 1) * self.width]
            counts[y] = sum(1 for i in range(self.width) if a[i] != b[i])
        return counts

    def total_diff(self, other: "Plate") -> int:
        return sum(self.row_diff_counts(other))

    def equals(self, other: "Plate") -> bool:
        return (
            self.width == other.width
            and self.height == other.height
            and self.pixels == other.pixels
        )

    def invert(self) -> "Plate":
        p = self.clone()
        for i, v in enumerate(p.pixels):
            p.pixels[i] = 1 - v
        return p

    def __repr__(self) -> str:
        return f"Plate({self.width}x{self.height})"


@dataclass
class DiffMap:
    """Per-row XOR statistics between two equal-size plates."""

    counts: list[int]
    total: int

    @classmethod
    def between(cls, a: Plate, b: Plate) -> "DiffMap":
        counts = a.row_diff_counts(b)
        return cls(counts=counts, total=sum(counts))
