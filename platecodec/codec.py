"""BPL1 format definition, encoder and streaming decoder.

Format overview (all multi-byte integers little-endian):

Frame header (16 bytes)
    ``BPL1`` magic (4) | version u8 (=1) | width u16 | height u16 |
    flags u8 | restart_interval u8 | header_crc16 u16 (over bytes 4..10) |
    reserved u16 | reserved u8.

Row block (one per plate row, in top-to-bottom order)
    sync ``0x52 0x42`` (2) | flags u8 | payload_len u16 |
    payload_crc16 u16 (CRC-CCITT over payload) |
    pixel_crc16 u16 (CRC over the canonical MSB-packed row) |
    reserved u8 | payload (payload_len bytes, bit-packed MSB-first,
    zero-padded to a byte boundary).

``flags`` bits 0..1 select the row payload mode:
    0 = RLE_ABS  : start color bit then Elias-gamma run lengths until width
    1 = EDGE_REF : start-color XOR vs reference row, exp0(edge count), then
                   zig-zag exp0 signed deltas of edge positions versus the
                   aligned edges of the previous reference row
    2 = RAW      : one bit per pixel, MSB-first
bit 2 (``RESTART``) marks an independently coded row that resets the
reference chain for recovery.  The first row of every frame is always an
RLE restart row; the frame's implicit reference before row 0 does not
exist.

Color convention: bit/pixel value ``1`` = black ink, ``0`` = white paper.
The first pixel's color is always the leading ``start`` bit of RLE/EDGE
payloads (EDGE stores ``current_start XOR reference_start``).

Line end: RLE rows end exactly when accumulated run lengths reach ``width``
(an overshoot is a width-overflow rejection); EDGE rows carry an explicit
edge count and the decoder reconstructs exactly ``width`` pixels and then
checks zero padding; RAW rows carry exactly ``width`` pixel bits.
"""

from __future__ import annotations

import binascii
import struct
from dataclasses import dataclass, field

from .bits import BitReader, BitWriter, NeedMoreBits
from .plate import Plate

MAGIC = b"BPL1"
FORMAT_VERSION = 1
SYNC = b"\x52\x42"  # 'RB' = row block

FRAME_HEADER_SIZE = 16
ROW_HEADER_SIZE = 8  # flags..reserved, excluding the 2-byte sync
ROW_PREFIX_SIZE = SYNC.__len__() + ROW_HEADER_SIZE  # 10

MODE_RLE = 0
MODE_EDGE = 1
MODE_RAW = 2
MODE_NAMES = {MODE_RLE: "rle", MODE_EDGE: "edge", MODE_RAW: "raw"}
NAME_TO_MODE = {v: k for k, v in MODE_NAMES.items()}

RESTART_FLAG = 0x04
FLAGS_KNOWN_MASK = 0x07  # mode bits 0-1 + restart bit 2

POLICIES = ("auto", "rle", "edge", "edge_restart", "raw")

_TIE_PREFERENCE = {MODE_RLE: 0, MODE_EDGE: 1, MODE_RAW: 2}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BPLDecodeError(Exception):
    """Base class for BPL1 decoding failures."""


class FormatError(BPLDecodeError):
    """Bad magic/version/framing or unknown mode."""


class BlockCRCError(BPLDecodeError):
    """Row payload checksum mismatch (corrupted row block)."""

    def __init__(self, row: int, message: str = "row payload CRC mismatch"):
        super().__init__(f"row {row}: {message}")
        self.row = row


class PixelCRCError(BPLDecodeError):
    """Decoded pixels do not match the stored pixel checksum."""

    def __init__(self, row: int):
        super().__init__(f"row {row}: decoded pixel CRC mismatch")
        self.row = row


class WidthOverflowError(BPLDecodeError):
    """A run/edge would produce pixels outside the declared row width."""

    def __init__(self, row: int, message: str):
        super().__init__(f"row {row}: width overflow: {message}")
        self.row = row


class TruncatedStreamError(BPLDecodeError):
    """The stream ended before a complete frame/row."""


class NeedMoreData(Exception):
    """Signals a pending segmented read (not an error)."""


def crc16(data: bytes | bytearray) -> int:
    return binascii.crc_hqx(bytes(data), 0) & 0xFFFF


def max_payload_bytes(width: int) -> int:
    """Generous bound for any payload our encoder can emit for ``width``."""
    return (34 * width + 128) // 8


def pack_row(row: bytes | bytearray, width: int) -> bytes:
    out = bytearray((width + 7) // 8)
    for x, v in enumerate(row):
        if v:
            out[x >> 3] |= 1 << (7 - (x & 7))
    return bytes(out)


def edges_of(row: bytes | bytearray) -> list[int]:
    """Positions x in [1, width-1] where row[x] != row[x-1]."""
    return [i for i in range(1, len(row)) if row[i] != row[i - 1]]


# ---------------------------------------------------------------------------
# Row payload codecs
# ---------------------------------------------------------------------------


def build_rle_payload(row: bytes | bytearray) -> BitWriter:
    bw = BitWriter()
    bw.bit(row[0])
    prev = row[0]
    run = 1
    for p in row[1:]:
        if p == prev:
            run += 1
        else:
            bw.gamma(run)
            prev = p
            run = 1
    bw.gamma(run)
    return bw


def build_raw_payload(row: bytes | bytearray) -> BitWriter:
    bw = BitWriter()
    for p in row:
        bw.bit(1 if p else 0)
    return bw


def _edge_prediction(edges: list[int], i: int, prev_current_edge: int | None) -> int:
    if i < len(edges):
        return edges[i]
    if i == 0:
        return 0
    return prev_current_edge + 1  # type: ignore[operator]


def build_edge_payload(row: bytes | bytearray, ref: bytes | bytearray) -> BitWriter:
    cur = edges_of(row)
    ref_edges = edges_of(ref)
    bw = BitWriter()
    bw.bit(row[0] ^ ref[0])  # start-color change versus reference start
    bw.exp0(len(cur))
    for i, e in enumerate(cur):
        if i < len(ref_edges):
            pred = ref_edges[i]
        elif i == 0:
            pred = 0
        else:
            pred = cur[i - 1] + 1
        bw.signed(e - pred)
    return bw


def decode_rle_row(br: BitReader, width: int, row_index: int) -> bytearray:
    row = bytearray(width)
    color = br.bit()
    pos = 0
    while pos < width:
        run = br.gamma()
        if run <= 0:
            raise WidthOverflowError(row_index, "non-positive run length")
        if run > width - pos:
            raise WidthOverflowError(
                row_index,
                f"run length {run} exceeds remaining {width - pos} pixels "
                f"(at x={pos})",
            )
        row[pos:pos + run] = bytes([color]) * run
        pos += run
        color ^= 1
    return row


def decode_raw_row(br: BitReader, width: int) -> bytearray:
    row = bytearray(width)
    for x in range(width):
        row[x] = br.bit()
    return row


def decode_edge_row(
    br: BitReader, width: int, ref: bytes | bytearray, row_index: int
) -> bytearray:
    start = ref[0] ^ br.bit()
    count = br.exp0()
    if count > width - 1:
        raise WidthOverflowError(
            row_index, f"edge count {count} exceeds maximum {width - 1}"
        )
    ref_edges = edges_of(ref)
    edges: list[int] = []
    for i in range(count):
        delta = br.signed()
        if i < len(ref_edges):
            pred = ref_edges[i]
        elif i == 0:
            pred = 0
        else:
            pred = edges[-1] + 1
        pos = pred + delta
        if pos < 1 or pos >= width:
            raise WidthOverflowError(
                row_index,
                f"edge {i} at x={pos} outside row width [1,{width - 1}]",
            )
        if edges and pos <= edges[-1]:
            raise WidthOverflowError(
                row_index, f"edge {i} position {pos} not strictly increasing"
            )
        edges.append(pos)

    row = bytearray(width)
    prev = 0
    color = start
    for e in edges:
        row[prev:e] = bytes([color]) * (e - prev)
        color ^= 1
        prev = e
    row[prev:width] = bytes([color]) * (width - prev)
    return row


def decode_row_payload(
    payload: bytes,
    flags: int,
    width: int,
    ref: bytes | bytearray | None,
    row_index: int = 0,
) -> bytearray:
    mode = flags & 0x03
    br = BitReader(payload)
    try:
        if mode == MODE_RLE:
            row = decode_rle_row(br, width, row_index)
        elif mode == MODE_RAW:
            row = decode_raw_row(br, width)
        elif mode == MODE_EDGE:
            if ref is None:
                raise FormatError(f"row {row_index}: EDGE row has no reference row")
            row = decode_edge_row(br, width, ref, row_index)
        else:  # guarded by flag validation upstream
            raise FormatError(f"row {row_index}: unknown mode {mode}")
        br.require_zero_padding()
    except NeedMoreBits as exc:
        raise BPLDecodeError(
            f"row {row_index}: incomplete codeword inside row payload: {exc}"
        ) from exc
    return row


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


@dataclass
class EncodeOptions:
    mode: str = "auto"
    restart_interval: int = 8

    def validate(self) -> None:
        if self.mode not in POLICIES:
            raise ValueError(f"unknown reference mode {self.mode!r}")
        if not isinstance(self.restart_interval, int) or isinstance(
            self.restart_interval, bool
        ):
            raise ValueError("restart_interval must be an integer")
        if self.restart_interval < 0 or self.restart_interval > 255:
            raise ValueError("restart_interval must be in [0,255]")
        if self.mode == "edge_restart" and self.restart_interval < 1:
            raise ValueError("edge_restart requires restart_interval >= 1")


@dataclass
class RowInfo:
    y: int
    mode: int
    restart: bool
    flags: int
    payload_len: int
    bit_length: int
    block_offset: int
    payload_offset: int
    block_len: int
    candidates: dict[int, int] = field(default_factory=dict)

    @property
    def mode_name(self) -> str:
        return MODE_NAMES[self.mode]

    def to_dict(self) -> dict:
        return {
            "y": self.y,
            "mode": self.mode_name,
            "mode_code": self.mode,
            "restart": self.restart,
            "flags": self.flags,
            "payload_bytes": self.payload_len,
            "bits": self.bit_length,
            "block_bytes": self.block_len,
            "block_offset": self.block_offset,
            "payload_offset": self.payload_offset,
            "candidates": {MODE_NAMES[k]: v for k, v in self.candidates.items()},
        }


@dataclass
class EncodeResult:
    data: bytes
    options: EncodeOptions
    width: int
    height: int
    header: dict
    rows: list[RowInfo]

    @property
    def size(self) -> int:
        return len(self.data)

    def row_mode_counts(self) -> dict[str, int]:
        counts = {name: 0 for name in MODE_NAMES.values()}
        for r in self.rows:
            counts[r.mode_name] += 1
        return counts

    def to_summary(self) -> dict:
        raw_bytes = ((self.width + 7) // 8) * self.height
        payload_bytes = sum(r.payload_len for r in self.rows)
        framing_bytes = FRAME_HEADER_SIZE + sum(r.block_len - r.payload_len for r in self.rows)
        return {
            "mode": self.options.mode,
            "restart_interval": self.options.restart_interval,
            "width": self.width,
            "height": self.height,
            "size_bytes": len(self.data),
            "frame_header_bytes": FRAME_HEADER_SIZE,
            "row_framing_bytes": sum(r.block_len - r.payload_len for r in self.rows),
            "payload_bytes": payload_bytes,
            "raw_bitmap_bytes": raw_bytes,
            "ratio_vs_raw": round(len(self.data) / raw_bytes, 4),
            "bits_per_pixel": round(len(self.data) * 8 / (self.width * self.height), 4),
            "row_mode_counts": self.row_mode_counts(),
            "restart_rows": sum(1 for r in self.rows if r.restart),
        }


def encode_plate(plate: Plate, options: EncodeOptions | None = None) -> EncodeResult:
    opts = options or EncodeOptions()
    opts.validate()
    w, h = plate.width, plate.height

    header = bytearray(FRAME_HEADER_SIZE)
    header[0:4] = MAGIC
    header[4] = FORMAT_VERSION
    struct.pack_into("<HH", header, 5, w, h)
    header[9] = 0
    header[10] = opts.restart_interval if opts.mode == "edge_restart" else 0
    struct.pack_into("<H", header, 11, crc16(bytes(header[4:11])))
    # bytes 13..15 stay zero (reserved)

    out = bytearray(header)
    rows_info: list[RowInfo] = []
    ref: bytearray | None = None

    for y in range(h):
        row = plate.row(y)
        rle_bw = build_rle_payload(row)
        raw_bw = build_raw_payload(row)
        edge_bw = build_edge_payload(row, ref) if ref is not None else None

        candidates: dict[int, int] = {
            MODE_RLE: rle_bw.byte_length(),
            MODE_RAW: raw_bw.byte_length(),
        }
        if edge_bw is not None:
            candidates[MODE_EDGE] = edge_bw.byte_length()

        if y == 0:
            bw, mode_chosen, restart = rle_bw, MODE_RLE, True
        elif opts.mode == "rle":
            bw, mode_chosen, restart = rle_bw, MODE_RLE, True
        elif opts.mode == "raw":
            bw, mode_chosen, restart = raw_bw, MODE_RAW, True
        elif opts.mode == "edge":
            bw, mode_chosen, restart = edge_bw, MODE_EDGE, False  # type: ignore[assignment]
        elif opts.mode == "edge_restart":
            if y % opts.restart_interval == 0:
                bw, mode_chosen, restart = rle_bw, MODE_RLE, True
            else:
                bw, mode_chosen, restart = edge_bw, MODE_EDGE, False  # type: ignore[assignment]
        else:  # auto
            choices = [(rle_bw, MODE_RLE)]
            if edge_bw is not None:
                choices.append((edge_bw, MODE_EDGE))
            choices.append((raw_bw, MODE_RAW))
            bw, mode_chosen = min(
                choices,
                key=lambda item: (
                    item[0].byte_length(),
                    item[0].bit_length,
                    _TIE_PREFERENCE[item[1]],
                ),
            )
            restart = mode_chosen != MODE_EDGE

        payload = bw.bytes()
        flags = mode_chosen | (RESTART_FLAG if restart else 0)

        block_offset = len(out)
        out += SYNC
        rh = bytearray(ROW_HEADER_SIZE)
        rh[0] = flags
        struct.pack_into("<H", rh, 1, len(payload))
        struct.pack_into("<H", rh, 3, crc16(payload))
        struct.pack_into("<H", rh, 5, crc16(pack_row(row, w)))
        rh[7] = 0
        out += rh
        payload_offset = len(out)
        out += payload

        rows_info.append(
            RowInfo(
                y=y,
                mode=mode_chosen,
                restart=restart,
                flags=flags,
                payload_len=len(payload),
                bit_length=bw.bit_length,
                block_offset=block_offset,
                payload_offset=payload_offset,
                block_len=ROW_PREFIX_SIZE + len(payload),
                candidates=candidates,
            )
        )
        ref = row

    header_info = {
        "magic": MAGIC.decode("ascii"),
        "version": FORMAT_VERSION,
        "width": w,
        "height": h,
        "flags": 0,
        "restart_interval": header[10],
        "header_crc": struct.unpack_from("<H", header, 11)[0],
    }
    return EncodeResult(bytes(out), opts, w, h, header_info, rows_info)


# ---------------------------------------------------------------------------
# Streaming decoder (segmented input / pending state / prompt rejection)
# ---------------------------------------------------------------------------


@dataclass
class DecodedRow:
    y: int
    pixels: bytearray
    mode: int
    restart: bool
    payload_len: int
    block_offset: int


class StreamDecoder:
    """Incremental BPL1 reader.

    Feed arbitrary segments with :meth:`feed` and call :meth:`decode_next`.
    It returns a :class:`DecodedRow` when the next row block is complete, or
    ``None`` when more input bytes are required (all partial state is kept in
    the internal buffer).  Structural/checksum/width failures raise
    :class:`BPLDecodeError` immediately; the decoder never returns a partial
    plate after a width violation.
    """

    def __init__(self, data: bytes | bytearray = b"") -> None:
        self.buf = bytearray(data)
        self.header: dict | None = None
        self.rows_done = 0
        self.ref: bytearray | None = None
        self.finished = False
        self.rows: list[DecodedRow] = []

    def feed(self, chunk: bytes | bytearray) -> None:
        if chunk:
            self.buf.extend(chunk)

    def _parse_header(self) -> bool:
        if len(self.buf) < FRAME_HEADER_SIZE:
            return False
        if bytes(self.buf[0:4]) != MAGIC:
            raise FormatError(
                f"bad magic {bytes(self.buf[0:4])!r}, expected {MAGIC!r}"
            )
        version = self.buf[4]
        if version != FORMAT_VERSION:
            raise FormatError(f"unsupported BPL version {version}")
        width, height = struct.unpack_from("<HH", self.buf, 5)
        flags = self.buf[9]
        interval = self.buf[10]
        stored_crc = struct.unpack_from("<H", self.buf, 11)[0]
        calc_crc = crc16(bytes(self.buf[4:11]))
        if stored_crc != calc_crc:
            raise FormatError("frame header CRC mismatch")
        if width == 0 or height == 0:
            raise FormatError("frame has zero width or height")
        if flags & ~0x01:
            raise FormatError(f"unsupported frame flags 0x{flags:02x}")
        self.header = {
            "version": version,
            "width": width,
            "height": height,
            "flags": flags,
            "restart_interval": interval,
        }
        del self.buf[:FRAME_HEADER_SIZE]
        return True

    def decode_next(self) -> DecodedRow | None:
        if self.finished:
            return None
        if self.header is None and not self._parse_header():
            return None

        assert self.header is not None
        width = self.header["width"]
        height = self.header["height"]

        if self.rows_done >= height:
            self.finished = True
            return None

        if len(self.buf) < ROW_PREFIX_SIZE:
            return None  # pending: row sync+header not fully received

        if bytes(self.buf[0:2]) != SYNC:
            raise FormatError(
                f"row {self.rows_done}: bad sync marker "
                f"{bytes(self.buf[0:2])!r}, expected {SYNC!r}"
            )

        flags = self.buf[2]
        payload_len = struct.unpack_from("<H", self.buf, 3)[0]
        payload_crc = struct.unpack_from("<H", self.buf, 5)[0]
        pixel_crc = struct.unpack_from("<H", self.buf, 7)[0]
        reserved = self.buf[9]

        if flags & ~FLAGS_KNOWN_MASK:
            raise FormatError(f"row {self.rows_done}: unknown flags 0x{flags:02x}")
        if reserved != 0:
            raise FormatError(f"row {self.rows_done}: reserved header byte nonzero")
        if payload_len > max_payload_bytes(width):
            raise WidthOverflowError(
                self.rows_done,
                f"declared payload length {payload_len} exceeds bound "
                f"{max_payload_bytes(width)} for width {width}",
            )

        block_end = ROW_PREFIX_SIZE + payload_len
        if len(self.buf) < block_end:
            return None  # pending: payload (and any tail codeword) incomplete

        payload = bytes(self.buf[ROW_PREFIX_SIZE:block_end])
        if crc16(payload) != payload_crc:
            raise BlockCRCError(self.rows_done)

        row = decode_row_payload(payload, flags, width, self.ref, self.rows_done)

        if crc16(pack_row(row, width)) != pixel_crc:
            raise PixelCRCError(self.rows_done)

        y = self.rows_done
        rec = DecodedRow(
            y=y,
            pixels=row,
            mode=flags & 0x03,
            restart=bool(flags & RESTART_FLAG),
            payload_len=payload_len,
            block_offset=0,
        )
        del self.buf[:block_end]
        self.rows_done += 1
        self.ref = row
        self.rows.append(rec)
        return rec

    def decode_all_rows(self) -> list[bytearray]:
        """Drain a fully fed buffer; raise :class:`TruncatedStreamError` if short."""
        rows: list[bytearray] = []
        while True:
            rec = self.decode_next()
            if rec is None:
                if self.finished:
                    break
                raise TruncatedStreamError(
                    f"stream ended after {self.rows_done} rows; "
                    f"{len(self.buf)} buffered byte(s) do not form the next block"
                )
            rows.append(rec.pixels)
        if self.buf:
            raise FormatError(f"{len(self.buf)} trailing byte(s) after final row")
        return rows


def decode_bytes(data: bytes | bytearray) -> Plate:
    """Strict whole-stream decode; returns a fully reconstructed :class:`Plate`."""
    dec = StreamDecoder(data)
    rows = dec.decode_all_rows()
    assert dec.header is not None
    return Plate.from_rows(rows)
