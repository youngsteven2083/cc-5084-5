"""BPL1 -> BPL2 anchored-segment migration and recovery catalog.

The migration preserves a byte-for-byte copy of the historical continuous
BPL1 stream and transcodes its decoded rows into an ``edge_restart`` BPL1
row stream with explicit row-level restart anchors.  The BPL2 envelope
adds a sealed JSON recovery directory containing:

* segment boundaries and physical stream ranges;
* anchor row identities (pixel CRC16 + SHA-256 identity);
* per-row generation and immediate reference identity;
* payload/pixel checksums and segment block checksums.

The original :func:`platecodec.codec.decode_row_payload` predictor is used
for every historical and migrated row.  A block that is incomplete or fails
authentication is never entered into the directory as a usable anchor.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .codec import (
    FLAGS_KNOWN_MASK,
    FRAME_HEADER_SIZE,
    MODE_EDGE,
    MODE_RLE,
    MODE_RAW,
    ROW_PREFIX_SIZE,
    RESTART_FLAG,
    SYNC,
    BlockCRCError,
    FormatError,
    PixelCRCError,
    TruncatedStreamError,
    EncodeOptions,
    crc16,
    decode_row_payload,
    encode_plate,
    max_payload_bytes,
    pack_row,
)
from .plate import Plate

MIGRATION_MAGIC = b"BPL2"
MIGRATION_VERSION = 2
MIGRATION_HEADER_SIZE = 40
CHUNK_MANIFEST = b"MNF1"
CHUNK_LEGACY = b"LEG1"
CHUNK_ROW_STREAM = b"ROW1"
CHUNK_HEADER_SIZE = 12

MIGRATION_SCHEMA = "bpl2-anchored-segment-catalog/v2"

MIGRATION_BAD_STATUSES = {
    "truncated",
    "unconfirmed",
    "crc_fail",
    "decode_fail",
    "pix_mismatch",
    "identity_mismatch",
    "wrong_reference",
    "sync_error",
    "hdr_error",
    "anchor_unavailable",
    "propagated",
    "missing",
}
MIGRATION_GOOD_STATUSES = {"ok", "recovered", "anchor_ok"}


class MigrationError(Exception):
    """Base class for BPL2 migration and catalog errors."""


class MigrationFormatError(MigrationError):
    """The BPL2 container or one of its chunks is malformed."""


class MigrationCatalogError(MigrationError):
    """The recovery directory is inconsistent with its row stream."""


@dataclass
class Bpl1RowRecord:
    y: int
    flags: int
    mode: int
    restart: bool
    payload_len: int
    payload_crc: int
    pixel_crc: int
    reserved: int
    block_offset: int
    payload_offset: int
    block_len: int
    raw_block: bytes
    pixels: bytearray | None = None
    pixel_crc_ok: bool = True


@dataclass
class ParsedBpl1:
    data: bytes
    width: int
    height: int
    interval: int
    header_flags: int
    rows: list[Bpl1RowRecord]
    plate: Plate


def _row_checksums(row: bytes | bytearray, width: int) -> tuple[int, str, bytes]:
    packed = pack_row(row, width)
    return crc16(packed), hashlib.sha256(packed).hexdigest(), packed


def make_row_id(y: int, generation: int, row: bytes | bytearray, width: int) -> str:
    pixel_crc, digest, _ = _row_checksums(row, width)
    return f"bpl2:y{y:05d}:g{generation:03d}:{pixel_crc:04x}:{digest[:24]}"


def canonical_json(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def seal_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    sealed = dict(manifest)
    sealed.pop("manifest_crc16", None)
    sealed["manifest_crc16"] = crc16(canonical_json(sealed))
    return sealed


def verify_manifest_seal(manifest: dict[str, Any]) -> bool:
    stored = manifest.get("manifest_crc16")
    if not isinstance(stored, int):
        return False
    body = {k: v for k, v in manifest.items() if k != "manifest_crc16"}
    return stored == crc16(canonical_json(body))


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        kind
        + struct.pack("<IHH", len(payload), crc16(payload), 0)
        + payload
    )


def _read_chunk(data: bytes, offset: int, expected_kind: bytes) -> tuple[bytes, dict[str, int]]:
    if offset + CHUNK_HEADER_SIZE > len(data):
        raise MigrationFormatError(f"chunk header at {offset} is incomplete")
    kind = bytes(data[offset:offset + 4])
    length, chunk_crc, chunk_flags = struct.unpack_from("<IHH", data, offset + 4)
    payload_start = offset + CHUNK_HEADER_SIZE
    payload_end = payload_start + length
    if payload_end > len(data):
        raise MigrationFormatError(f"chunk {kind!r} payload at {offset} is truncated")
    payload = bytes(data[payload_start:payload_end])
    if kind != expected_kind:
        raise MigrationFormatError(
            f"expected chunk {expected_kind!r} at {offset}, found {kind!r}"
        )
    if chunk_flags != 0:
        raise MigrationFormatError(f"chunk {kind!r} has unsupported flags {chunk_flags}")
    if crc16(payload) != chunk_crc:
        raise MigrationFormatError(f"chunk {kind!r} CRC mismatch")
    return payload, {
        "offset": offset,
        "header_size": CHUNK_HEADER_SIZE,
        "payload_offset": payload_start,
        "length": length,
        "crc16": chunk_crc,
        "end": payload_end,
    }


def parse_bpl1(
    data: bytes | bytearray, *, verify_pixel: bool = True
) -> ParsedBpl1:
    """Parse and authenticate a complete BPL1 stream using the core predictor."""
    data = bytes(data)
    if len(data) < FRAME_HEADER_SIZE:
        raise TruncatedStreamError("BPL1 frame header is incomplete")
    if data[0:4] != b"BPL1":
        raise FormatError(f"bad BPL1 magic {data[0:4]!r}")
    version = data[4]
    if version != 1:
        raise FormatError(f"unsupported BPL1 version {version}")
    width, height = struct.unpack_from("<HH", data, 5)
    header_flags = data[9]
    interval = data[10]
    header_crc = struct.unpack_from("<H", data, 11)[0]
    if crc16(data[4:11]) != header_crc:
        raise FormatError("BPL1 frame header CRC mismatch")
    if width == 0 or height == 0:
        raise FormatError("BPL1 frame has zero width or height")
    if header_flags & ~0x01:
        raise FormatError(f"unsupported BPL1 frame flags 0x{header_flags:02x}")

    rows: list[Bpl1RowRecord] = []
    decoded_rows: list[bytearray] = []
    ref: bytearray | None = None
    off = FRAME_HEADER_SIZE

    for y in range(height):
        if len(data) - off < ROW_PREFIX_SIZE:
            raise TruncatedStreamError(
                f"row {y} prefix incomplete after {len(rows)} complete rows"
            )
        if data[off:off + 2] != SYNC:
            raise FormatError(f"row {y}: bad sync marker at byte {off}")
        flags = data[off + 2]
        payload_len = struct.unpack_from("<H", data, off + 3)[0]
        payload_crc = struct.unpack_from("<H", data, off + 5)[0]
        pixel_crc = struct.unpack_from("<H", data, off + 7)[0]
        reserved = data[off + 9]

        if flags & ~FLAGS_KNOWN_MASK:
            raise FormatError(f"row {y}: unknown flags 0x{flags:02x}")
        if reserved != 0:
            raise FormatError(f"row {y}: reserved byte is nonzero")
        if payload_len > max_payload_bytes(width):
            raise FormatError(
                f"row {y}: payload length {payload_len} exceeds bound "
                f"{max_payload_bytes(width)}"
            )

        block_end = off + ROW_PREFIX_SIZE + payload_len
        if block_end > len(data):
            raise TruncatedStreamError(f"row {y}: block payload is truncated")
        payload = bytes(data[off + ROW_PREFIX_SIZE:block_end])
        if crc16(payload) != payload_crc:
            raise BlockCRCError(y)

        row = decode_row_payload(payload, flags, width, ref, y)
        actual_pixel_crc = crc16(pack_row(row, width))
        pixel_ok = actual_pixel_crc == pixel_crc
        if not pixel_ok and verify_pixel:
            raise PixelCRCError(y)

        record = Bpl1RowRecord(
            y=y,
            flags=flags,
            mode=flags & 0x03,
            restart=bool(flags & RESTART_FLAG),
            payload_len=payload_len,
            payload_crc=payload_crc,
            pixel_crc=pixel_crc,
            reserved=reserved,
            block_offset=off,
            payload_offset=off + ROW_PREFIX_SIZE,
            block_len=ROW_PREFIX_SIZE + payload_len,
            raw_block=bytes(data[off:block_end]),
            pixels=row,
            pixel_crc_ok=pixel_ok,
        )
        rows.append(record)
        decoded_rows.append(row)
        ref = row
        off = block_end

    if off != len(data):
        raise FormatError(f"{len(data) - off} trailing byte(s) after BPL1 rows")

    return ParsedBpl1(
        data=data,
        width=width,
        height=height,
        interval=interval,
        header_flags=header_flags,
        rows=rows,
        plate=Plate.from_rows(decoded_rows),
    )


@dataclass
class MigrationPackage:
    data: bytes
    header: dict[str, int]
    manifest: dict[str, Any]
    manifest_bytes: bytes
    legacy: bytes
    anchored: bytes

    @property
    def width(self) -> int:
        return int(self.manifest["width"])

    @property
    def height(self) -> int:
        return int(self.manifest["height"])

    def to_dict(self) -> dict[str, Any]:
        import base64

        return {
            "format": MIGRATION_SCHEMA,
            "magic": MIGRATION_MAGIC.decode("ascii"),
            "version": MIGRATION_VERSION,
            "width": self.width,
            "height": self.height,
            "interval": int(self.manifest["anchor_interval"]),
            "package_b64": base64.b64encode(self.data).decode("ascii"),
            "manifest": self.manifest,
        }


def build_migration_package(
    manifest: dict[str, Any], legacy: bytes, anchored: bytes
) -> MigrationPackage:
    manifest = seal_manifest(manifest)
    manifest_bytes = json.dumps(
        manifest, ensure_ascii=False, indent=2, sort_keys=False
    ).encode("utf-8")

    manifest_chunk = _chunk(CHUNK_MANIFEST, manifest_bytes)
    legacy_chunk = _chunk(CHUNK_LEGACY, legacy)
    stream_chunk = _chunk(CHUNK_ROW_STREAM, anchored)

    manifest_offset = MIGRATION_HEADER_SIZE
    legacy_offset = manifest_offset + len(manifest_chunk)
    stream_offset = legacy_offset + len(legacy_chunk)

    header = bytearray(MIGRATION_HEADER_SIZE)
    header[0:4] = MIGRATION_MAGIC
    header[4] = MIGRATION_VERSION
    header[5] = 0
    width = int(manifest["width"])
    height = int(manifest["height"])
    interval = int(manifest["anchor_interval"])
    segment_count = int(manifest["segment_count"])
    struct.pack_into("<HH", header, 6, width, height)
    header[10] = interval & 0xFF
    header[11] = 0
    struct.pack_into("<H", header, 12, segment_count)
    struct.pack_into("<H", header, 14, crc16(bytes(header[4:14])))
    struct.pack_into("<II", header, 16, manifest_offset, len(manifest_bytes))
    struct.pack_into("<II", header, 24, legacy_offset, len(legacy))
    struct.pack_into("<II", header, 32, stream_offset, len(anchored))

    data = bytes(header) + manifest_chunk + legacy_chunk + stream_chunk
    header_info = {
        "magic": MIGRATION_MAGIC.decode("ascii"),
        "version": MIGRATION_VERSION,
        "width": width,
        "height": height,
        "interval": interval,
        "segment_count": segment_count,
        "header_crc": struct.unpack_from("<H", header, 14)[0],
        "manifest_offset": manifest_offset,
        "manifest_length": len(manifest_bytes),
        "legacy_offset": legacy_offset,
        "legacy_length": len(legacy),
        "stream_offset": stream_offset,
        "stream_length": len(anchored),
    }
    return MigrationPackage(
        data=data,
        header=header_info,
        manifest=manifest,
        manifest_bytes=manifest_bytes,
        legacy=bytes(legacy),
        anchored=bytes(anchored),
    )


def load_migration_package(data: bytes | bytearray) -> MigrationPackage:
    data = bytes(data)
    if len(data) < MIGRATION_HEADER_SIZE:
        raise MigrationFormatError("BPL2 header is incomplete")
    if data[0:4] != MIGRATION_MAGIC:
        raise MigrationFormatError(f"bad BPL2 magic {data[0:4]!r}")
    version = data[4]
    if version != MIGRATION_VERSION:
        raise MigrationFormatError(f"unsupported BPL2 version {version}")
    width, height = struct.unpack_from("<HH", data, 6)
    interval = data[10]
    segment_count = struct.unpack_from("<H", data, 12)[0]
    stored_header_crc = struct.unpack_from("<H", data, 14)[0]
    if crc16(data[4:14]) != stored_header_crc:
        raise MigrationFormatError("BPL2 header CRC mismatch")
    if width == 0 or height == 0:
        raise MigrationFormatError("BPL2 frame has zero dimensions")

    manifest_offset, manifest_length = struct.unpack_from("<II", data, 16)
    legacy_offset, legacy_length = struct.unpack_from("<II", data, 24)
    stream_offset, stream_length = struct.unpack_from("<II", data, 32)

    manifest_bytes, manifest_chunk_info = _read_chunk(
        data, manifest_offset, CHUNK_MANIFEST
    )
    legacy, legacy_chunk_info = _read_chunk(data, legacy_offset, CHUNK_LEGACY)
    anchored, stream_chunk_info = _read_chunk(
        data, stream_offset, CHUNK_ROW_STREAM
    )
    if manifest_chunk_info["length"] != manifest_length:
        raise MigrationFormatError("manifest length in header does not match chunk")
    if legacy_chunk_info["length"] != legacy_length:
        raise MigrationFormatError("legacy length in header does not match chunk")
    if stream_chunk_info["length"] != stream_length:
        raise MigrationFormatError("row stream length in header does not match chunk")

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationFormatError(f"manifest is not valid UTF-8 JSON: {exc}") from exc
    if not verify_manifest_seal(manifest):
        raise MigrationCatalogError("manifest CRC seal mismatch")
    if manifest.get("schema") != MIGRATION_SCHEMA:
        raise MigrationCatalogError("unknown migration catalog schema")
    if int(manifest["width"]) != width or int(manifest["height"]) != height:
        raise MigrationCatalogError("manifest dimensions disagree with BPL2 header")
    if int(manifest["segment_count"]) != segment_count:
        raise MigrationCatalogError("segment count disagrees with BPL2 header")

    return MigrationPackage(
        data=data,
        header={
            **struct_unpack_header(data),
            "manifest_offset": manifest_offset,
            "manifest_length": manifest_length,
            "legacy_offset": legacy_offset,
            "legacy_length": legacy_length,
            "stream_offset": stream_offset,
            "stream_length": stream_length,
        },
        manifest=manifest,
        manifest_bytes=manifest_bytes,
        legacy=legacy,
        anchored=anchored,
    )


def struct_unpack_header(data: bytes) -> dict[str, int]:
    width, height = struct.unpack_from("<HH", data, 6)
    return {
        "magic": MIGRATION_MAGIC.decode("ascii"),
        "version": data[4],
        "header_flags": data[5],
        "width": width,
        "height": height,
        "interval": data[10],
        "segment_count": struct.unpack_from("<H", data, 12)[0],
        "header_crc": struct.unpack_from("<H", data, 14)[0],
    }


def _build_manifest(
    source: ParsedBpl1,
    anchored: ParsedBpl1,
    legacy: bytes,
    *,
    interval: int,
    strategy: str,
) -> dict[str, Any]:
    w, h = source.width, source.height
    if anchored.width != w or anchored.height != h:
        raise MigrationCatalogError("transcoded stream dimensions changed")
    if len(anchored.rows) != h:
        raise MigrationCatalogError("transcoded stream did not produce all rows")

    row_records: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []

    for segment_id, start_y in enumerate(range(0, h, interval)):
        end_exclusive = min(h, start_y + interval)
        segment_rows: list[dict[str, Any]] = []

        for y in range(start_y, end_exclusive):
            record = anchored.rows[y]
            row = record.pixels
            if row is None:
                raise MigrationCatalogError(f"anchored row {y} has no decoded pixels")
            pixel_crc, row_sha, packed = _row_checksums(row, w)
            row_id = make_row_id(y, segment_id, row, w)

            if y == start_y:
                if not record.restart or record.mode not in (MODE_RLE, MODE_RAW):
                    raise MigrationCatalogError(
                        f"segment {segment_id} anchor y={y} is not an authenticated "
                        "self-contained restart row"
                    )
                reference_y: int | None = None
                reference_row_id: str | None = None
                reference_generation: int | None = None
            else:
                previous = row_records[y - 1]
                reference_y = y - 1
                reference_row_id = previous["row_id"]
                reference_generation = previous["generation"]

            row_manifest = {
                "y": y,
                "generation": segment_id,
                "row_id": row_id,
                "pixel_crc16": pixel_crc,
                "row_sha256": row_sha,
                "row_packed_length": len(packed),
                "mode": record.mode,
                "mode_name": {0: "rle", 1: "edge", 2: "raw"}[record.mode],
                "flags": record.flags,
                "restart": record.restart,
                "payload_len": record.payload_len,
                "payload_crc16": record.payload_crc,
                "block_offset": record.block_offset,
                "payload_offset": record.payload_offset,
                "block_len": record.block_len,
                "reference_y": reference_y,
                "reference_row_id": reference_row_id,
                "reference_generation": reference_generation,
                "verified": record.pixel_crc_ok,
            }
            row_records.append(row_manifest)
            segment_rows.append(row_manifest)

        anchor = row_records[start_y]
        block_blob = b"".join(
            anchored.rows[y].raw_block for y in range(start_y, end_exclusive)
        )
        first = anchored.rows[start_y]
        last = anchored.rows[end_exclusive - 1]
        segment = {
            "segment_id": segment_id,
            "generation": segment_id,
            "start_y": start_y,
            "end_y": end_exclusive - 1,
            "end_exclusive": end_exclusive,
            "row_count": end_exclusive - start_y,
            "anchor_y": start_y,
            "anchor_row_id": anchor["row_id"],
            "anchor_pixel_crc16": anchor["pixel_crc16"],
            "anchor_sha256": anchor["row_sha256"],
            "anchor_block_offset": first.block_offset,
            "anchor_block_len": first.block_len,
            "first_block_offset": first.block_offset,
            "last_block_end": last.block_offset + last.block_len,
            "segment_blocks_crc16": crc16(block_blob),
            "rows": [r["y"] for r in segment_rows],
        }
        segments.append(segment)

    legacy_packed_crc = crc16(legacy)
    anchored_crc = crc16(anchored.data)
    return {
        "schema": MIGRATION_SCHEMA,
        "format": "BPL2",
        "format_version": MIGRATION_VERSION,
        "generator": "platecodec.migration",
        "width": w,
        "height": h,
        "anchor_strategy": strategy,
        "anchor_interval": interval,
        "segment_count": len(segments),
        "row_count": h,
        "legacy_stream": {
            "magic": "BPL1",
            "length": len(legacy),
            "crc16": legacy_packed_crc,
            "sha256": hashlib.sha256(legacy).hexdigest(),
            "note": "byte-for-byte preserved historical continuous row stream",
        },
        "anchored_stream": {
            "magic": "BPL1",
            "strategy": strategy,
            "length": len(anchored.data),
            "crc16": anchored_crc,
            "sha256": hashlib.sha256(anchored.data).hexdigest(),
        },
        "segments": segments,
        "rows": row_records,
    }


def migrate_bpl1_bytes(
    legacy_data: bytes | bytearray,
    *,
    interval: int = 8,
    strategy: str = "edge_restart",
) -> MigrationPackage:
    """Migrate a historical BPL1 stream to a sealed BPL2 anchor catalog."""
    if strategy == "edge_restart":
        if not isinstance(interval, int) or isinstance(interval, bool):
            raise ValueError("interval must be an integer")
        if not 1 <= interval <= 255:
            raise ValueError("edge_restart migration interval must be in [1,255]")
        options = EncodeOptions(mode="edge_restart", restart_interval=interval)
        catalog_interval = interval
    elif strategy == "rle":
        catalog_interval = 1
        options = EncodeOptions(mode="rle", restart_interval=1)
    else:
        raise ValueError(f"unsupported migration strategy {strategy!r}")

    legacy = bytes(legacy_data)
    source = parse_bpl1(legacy)
    anchored_result = encode_plate(source.plate, options)
    anchored = parse_bpl1(anchored_result.data)
    manifest = _build_manifest(
        source,
        anchored,
        legacy,
        interval=catalog_interval,
        strategy=strategy,
    )
    package = build_migration_package(manifest, legacy, anchored_result.data)

    # The migrated catalog must decode back to exactly the historical plate.
    roundtrip = decode_all_migrated(package)
    if not source.plate.equals(roundtrip):
        raise MigrationCatalogError("migrated round-trip does not match historical rows")
    return package


def migrate_bpl1_file(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    *,
    interval: int = 8,
    strategy: str = "edge_restart",
) -> MigrationPackage:
    """Migrate a file and atomically write the complete BPL2 package."""
    input_path = Path(input_path)
    output_path = Path(output_path)
    package = migrate_bpl1_bytes(
        input_path.read_bytes(), interval=interval, strategy=strategy
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(package.data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, output_path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return package


@dataclass
class SegmentRowDecode:
    y: int
    pixels: bytearray
    mode: int
    restart: bool
    payload_len: int
    row_id: str
    identity_ok: bool


@dataclass
class SegmentDecode:
    segment: dict[str, Any]
    rows: list[SegmentRowDecode]
    plate: Plate
    render_packed: bytes

    def to_dict(self) -> dict[str, Any]:
        import base64

        return {
            "segment_id": self.segment["segment_id"],
            "generation": self.segment["generation"],
            "start_y": self.segment["start_y"],
            "end_y": self.segment["end_y"],
            "anchor_y": self.segment["anchor_y"],
            "anchor_row_id": self.segment["anchor_row_id"],
            "rows": [
                {
                    "y": r.y,
                    "mode": r.mode,
                    "restart": r.restart,
                    "payload_len": r.payload_len,
                    "row_id": r.row_id,
                    "identity_ok": r.identity_ok,
                    "packed_b64": base64.b64encode(pack_row(r.pixels, self.plate.width)).decode(),
                }
                for r in self.rows
            ],
            "render_packed_b64": base64.b64encode(self.render_packed).decode("ascii"),
        }


def _find_segment(
    manifest: dict[str, Any],
    *,
    segment_id: int | None = None,
    anchor_y: int | None = None,
) -> dict[str, Any]:
    segments = manifest["segments"]
    if segment_id is not None:
        for segment in segments:
            if segment["segment_id"] == segment_id:
                return segment
        raise MigrationCatalogError(f"unknown segment id {segment_id}")
    if anchor_y is not None:
        for segment in segments:
            if segment["anchor_y"] == anchor_y:
                return segment
        raise MigrationCatalogError(f"no valid segment anchor at y={anchor_y}")
    return segments[0]


def decode_segment(
    package: MigrationPackage,
    *,
    segment_id: int | None = None,
    anchor_y: int | None = None,
    stop_y: int | None = None,
    verify_identity: bool = True,
) -> SegmentDecode:
    """Decode one catalog segment from its authenticated anchor.

    The first block must be the segment's self-contained restart anchor.
    Every later EDGE row uses the core predictor against the preceding
    decoded row; checksums and catalog identities are verified.
    """
    manifest = package.manifest
    width = int(manifest["width"])
    height = int(manifest["height"])
    segment = _find_segment(
        manifest, segment_id=segment_id, anchor_y=anchor_y
    )
    start_y = int(segment["start_y"])
    end_y = int(segment["end_y"])
    if stop_y is not None:
        stop_y = int(stop_y)
        if not start_y <= stop_y <= end_y:
            raise ValueError(
                f"stop_y={stop_y} outside segment [{start_y},{end_y}]"
            )
        decode_end_y = stop_y
    else:
        decode_end_y = end_y

    rows_manifest = {int(r["y"]): r for r in manifest["rows"]}
    start_offset = int(segment["first_block_offset"])
    if stop_y is None:
        end_offset = int(segment["last_block_end"])
    else:
        end_offset = (
            int(rows_manifest[stop_y]["block_offset"])
            + int(rows_manifest[stop_y]["block_len"])
        )
    blob = package.anchored[start_offset:end_offset]

    decoded: list[SegmentRowDecode] = []
    plate = Plate(width, height)
    ref: bytearray | None = None
    off = 0
    y = start_y

    while off < len(blob):
        if len(blob) - off < ROW_PREFIX_SIZE:
            raise MigrationFormatError(f"segment y={y}: incomplete row prefix")
        if blob[off:off + 2] != SYNC:
            raise MigrationFormatError(f"segment y={y}: bad sync marker")
        flags = blob[off + 2]
        payload_len = struct.unpack_from("<H", blob, off + 3)[0]
        payload_crc = struct.unpack_from("<H", blob, off + 5)[0]
        pixel_crc = struct.unpack_from("<H", blob, off + 7)[0]
        reserved = blob[off + 9]
        if flags & ~FLAGS_KNOWN_MASK or reserved != 0:
            raise MigrationFormatError(f"segment y={y}: invalid row header")
        block_end = off + ROW_PREFIX_SIZE + payload_len
        if block_end > len(blob):
            raise MigrationFormatError(f"segment y={y}: truncated row block")
        payload = bytes(blob[off + ROW_PREFIX_SIZE:block_end])
        if crc16(payload) != payload_crc:
            raise BlockCRCError(y)

        row = decode_row_payload(payload, flags, width, ref, y)
        if crc16(pack_row(row, width)) != pixel_crc:
            raise PixelCRCError(y)

        record = rows_manifest[y]
        expected_id = str(record["row_id"])
        actual_id = make_row_id(
            y, int(record["generation"]), row, width
        )
        identity_ok = actual_id == expected_id and int(record["pixel_crc16"]) == pixel_crc
        if verify_identity and not identity_ok:
            raise MigrationCatalogError(
                f"segment y={y}: decoded row identity does not match catalog"
            )

        result = SegmentRowDecode(
            y=y,
            pixels=row,
            mode=flags & 0x03,
            restart=bool(flags & RESTART_FLAG),
            payload_len=payload_len,
            row_id=actual_id,
            identity_ok=identity_ok,
        )
        decoded.append(result)
        plate.set_row(y, row)
        ref = row
        off = block_end
        y += 1
        if y > decode_end_y:
            break

    if len(decoded) != decode_end_y - start_y + 1:
        raise MigrationFormatError(
            f"segment expected {decode_end_y - start_y + 1} rows, got {len(decoded)}"
        )
    return SegmentDecode(
        segment=segment,
        rows=decoded,
        plate=plate,
        render_packed=plate.packed(),
    )


def decode_all_migrated(package: MigrationPackage) -> Plate:
    plate = Plate(package.width, package.height)
    for segment in package.manifest["segments"]:
        decoded = decode_segment(package, segment_id=int(segment["segment_id"]))
        for row in decoded.rows:
            plate.set_row(row.y, row.pixels)
    return plate


@dataclass
class ValidationIssue:
    code: str
    severity: str
    message: str
    y: int | None = None
    segment_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "y": self.y,
            "segment_id": self.segment_id,
        }


@dataclass
class PackageValidation:
    ok: bool
    issues: list[ValidationIssue]
    verified_rows: list[int]
    anchor_y: list[int]
    legacy_decodes: bool
    anchored_decodes: bool
    pixels_match_legacy: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "issues": [i.to_dict() for i in self.issues],
            "verified_rows": self.verified_rows,
            "anchor_y": self.anchor_y,
            "verified_row_count": len(self.verified_rows),
            "legacy_decodes": self.legacy_decodes,
            "anchored_decodes": self.anchored_decodes,
            "pixels_match_legacy": self.pixels_match_legacy,
        }


def validate_package(package: MigrationPackage) -> PackageValidation:
    manifest = package.manifest
    width, height = package.width, package.height
    issues: list[ValidationIssue] = []
    verified: list[int] = []
    anchors: list[int] = []

    if not verify_manifest_seal(manifest):
        issues.append(ValidationIssue("MANIFEST_SEAL", "error", "manifest CRC seal invalid"))

    legacy_info = manifest.get("legacy_stream", {})
    if crc16(package.legacy) != int(legacy_info.get("crc16", -1)):
        issues.append(ValidationIssue("LEGACY_CHECKSUM", "error", "preserved legacy stream CRC mismatch"))
    if hashlib.sha256(package.legacy).hexdigest() != legacy_info.get("sha256"):
        issues.append(ValidationIssue("LEGACY_SHA256", "error", "preserved legacy stream hash mismatch"))

    stream_info = manifest.get("anchored_stream", {})
    if crc16(package.anchored) != int(stream_info.get("crc16", -1)):
        issues.append(ValidationIssue("ANCHORED_CHECKSUM", "error", "anchored row stream CRC mismatch"))
    if hashlib.sha256(package.anchored).hexdigest() != stream_info.get("sha256"):
        issues.append(ValidationIssue("ANCHORED_SHA256", "error", "anchored row stream hash mismatch"))

    try:
        legacy_parsed = parse_bpl1(package.legacy)
        legacy_decodes = True
    except Exception as exc:
        legacy_parsed = None
        legacy_decodes = False
        issues.append(ValidationIssue("LEGACY_DECODE", "error", f"historical stream cannot decode: {exc}"))

    try:
        anchored_parsed = parse_bpl1(package.anchored)
        anchored_decodes = True
    except Exception as exc:
        anchored_parsed = None
        anchored_decodes = False
        issues.append(ValidationIssue("ANCHORED_DECODE", "error", f"migrated stream cannot decode: {exc}"))

    rows_by_y = {int(r["y"]): r for r in manifest.get("rows", [])}
    if len(rows_by_y) != height:
        issues.append(ValidationIssue("ROW_DIRECTORY", "error", "row directory does not cover every y"))

    if anchored_parsed is not None:
        for record in anchored_parsed.rows:
            mr = rows_by_y.get(record.y)
            if mr is None:
                issues.append(ValidationIssue("ROW_MISSING_FROM_CATALOG", "error", "row absent from catalog", record.y))
                continue
            if record.flags != int(mr["flags"]):
                issues.append(ValidationIssue("FLAGS_MISMATCH", "error", "row flags differ from catalog", record.y))
            if record.payload_len != int(mr["payload_len"]):
                issues.append(ValidationIssue("LENGTH_MISMATCH", "error", "payload length differs", record.y))
            if record.payload_crc != int(mr["payload_crc16"]):
                issues.append(ValidationIssue("PAYLOAD_CRC_MISMATCH", "error", "payload CRC differs", record.y))
            if record.pixel_crc != int(mr["pixel_crc16"]):
                issues.append(ValidationIssue("PIXEL_CRC_MISMATCH", "error", "pixel CRC differs", record.y))
            if record.pixels is not None:
                actual_id = make_row_id(
                    record.y, int(mr["generation"]), record.pixels, width
                )
                if actual_id != mr["row_id"]:
                    issues.append(ValidationIssue("ROW_IDENTITY_MISMATCH", "error", "row identity differs", record.y))
                elif record.pixel_crc_ok:
                    verified.append(record.y)

    expected_starts = list(range(0, height, int(manifest["anchor_interval"])))
    segment_list = manifest.get("segments", [])
    if [int(s["start_y"]) for s in segment_list] != expected_starts:
        issues.append(ValidationIssue("SEGMENT_BOUNDARIES", "error", "segment starts do not match anchor interval"))

    previous_end = 0
    for segment in segment_list:
        sid = int(segment["segment_id"])
        start = int(segment["start_y"])
        end_exclusive = int(segment["end_exclusive"])
        anchor_y = int(segment["anchor_y"])
        if start != previous_end or end_exclusive <= start or end_exclusive > height:
            issues.append(ValidationIssue("SEGMENT_RANGE", "error", "segment range is not contiguous", sid))
        previous_end = end_exclusive
        if anchor_y != start:
            issues.append(ValidationIssue("ANCHOR_POSITION", "error", "anchor is not segment start", anchor_y, sid))
        anchor_record = rows_by_y.get(anchor_y)
        if anchor_record is None or not bool(anchor_record.get("restart")):
            issues.append(ValidationIssue("ANCHOR_NOT_RESTART", "error", "catalog anchor lacks restart state", anchor_y, sid))
        elif int(anchor_record["mode"]) not in (MODE_RLE, MODE_RAW):
            issues.append(ValidationIssue("ANCHOR_NOT_SELF_CONTAINED", "error", "anchor uses EDGE prediction", anchor_y, sid))
        if anchor_record is not None and segment.get("anchor_row_id") != anchor_record.get("row_id"):
            issues.append(ValidationIssue("ANCHOR_IDENTITY", "error", "segment anchor identity disagrees", anchor_y, sid))
        anchors.append(anchor_y)

        segment_ys = [int(y) for y in segment.get("rows", [])]
        if segment_ys != list(range(start, end_exclusive)):
            issues.append(ValidationIssue("SEGMENT_ROWS", "error", "segment row list is not contiguous", start, sid))
        for y in range(start, end_exclusive):
            mr = rows_by_y.get(y)
            if mr is None:
                continue
            if y == start:
                if mr.get("reference_y") is not None or mr.get("reference_row_id") is not None:
                    issues.append(ValidationIssue("ANCHOR_REFERENCE", "error", "anchor must have no parent reference", y, sid))
            else:
                if int(mr.get("reference_y", -1)) != y - 1:
                    issues.append(ValidationIssue("REFERENCE_LINEAGE", "error", "reference_y is not immediate previous row", y, sid))
                previous = rows_by_y.get(y - 1)
                if previous is None or mr.get("reference_row_id") != previous.get("row_id"):
                    issues.append(ValidationIssue("REFERENCE_IDENTITY", "error", "reference row identity is inconsistent", y, sid))

    pixels_match = False
    if legacy_parsed is not None and anchored_parsed is not None:
        pixels_match = legacy_parsed.plate.equals(anchored_parsed.plate)
        if not pixels_match:
            issues.append(ValidationIssue("MIGRATION_PIXEL_MISMATCH", "error", "transcoded rows differ from historical stream"))

    return PackageValidation(
        ok=not any(i.severity == "error" for i in issues),
        issues=issues,
        verified_rows=sorted(verified),
        anchor_y=anchors,
        legacy_decodes=legacy_decodes,
        anchored_decodes=anchored_decodes,
        pixels_match_legacy=pixels_match,
    )


# ---------------------------------------------------------------------------
# Truncation / damaged-reference recovery over the catalog layout
# ---------------------------------------------------------------------------


@dataclass
class MigrationRowStatus:
    y: int
    status: str
    mode: int | None = None
    restart: bool = False
    generation: int | None = None
    anchor: bool = False
    block_bytes: int = 0
    error: str | None = None
    diff_vs_expected: int | None = None
    has_render: bool = False


@dataclass
class MigrationRecoveryReport:
    scenario: str
    width: int
    height: int
    statuses: list[str]
    rows: list[MigrationRowStatus]
    render_packed: bytes | None
    fault: dict[str, Any]
    error_start: int | None
    error_end: int | None
    span_rows: int
    recovered_at: int | None
    confirmed_rows: list[int]
    anchors_available: list[int]
    anchors_rejected: list[int]
    notes: list[str] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        import base64

        return {
            "scenario": self.scenario,
            "width": self.width,
            "height": self.height,
            "statuses": self.statuses,
            "rows": [
                {
                    "y": r.y,
                    "status": r.status,
                    "mode": r.mode,
                    "restart": r.restart,
                    "generation": r.generation,
                    "anchor": r.anchor,
                    "block_bytes": r.block_bytes,
                    "error": r.error,
                    "diff_vs_expected": r.diff_vs_expected,
                    "has_render": r.has_render,
                }
                for r in self.rows
            ],
            "render_packed_b64": (
                base64.b64encode(self.render_packed).decode("ascii")
                if self.render_packed is not None
                else None
            ),
            "fault": self.fault,
            "error_start": self.error_start,
            "error_end": self.error_end,
            "span_rows": self.span_rows,
            "recovered_at": self.recovered_at,
            "confirmed_rows": self.confirmed_rows,
            "anchors_available": self.anchors_available,
            "anchors_rejected": self.anchors_rejected,
            "notes": self.notes,
            "issues": self.issues,
        }


def _candidate_block_payload_crc(stream: bytes, off: int, width: int) -> tuple[bool, int, int, int] | None:
    if off + ROW_PREFIX_SIZE > len(stream) or stream[off:off + 2] != SYNC:
        return None
    flags = stream[off + 2]
    if flags & ~FLAGS_KNOWN_MASK or stream[off + 9] != 0:
        return None
    plen = struct.unpack_from("<H", stream, off + 3)[0]
    if plen > max_payload_bytes(width):
        return None
    end = off + ROW_PREFIX_SIZE + plen
    if end > len(stream):
        return None
    stored_crc = struct.unpack_from("<H", stream, off + 5)[0]
    pixel_crc = struct.unpack_from("<H", stream, off + 7)[0]
    payload = stream[off + ROW_PREFIX_SIZE:end]
    return crc16(payload) == stored_crc, flags, plen, pixel_crc


def _resync_next_anchor(
    stream: bytes,
    off: int,
    *,
    width: int,
    manifest: dict[str, Any],
    after_y: int,
) -> tuple[int, int] | None:
    """Find the next authentic catalog anchor at or after ``after_y``."""
    anchor_segments = [
        segment
        for segment in manifest["segments"]
        if int(segment["anchor_y"]) >= after_y
    ]
    start = max(FRAME_HEADER_SIZE, off - ROW_PREFIX_SIZE)
    upper = len(stream) - ROW_PREFIX_SIZE + 1
    for cand_off in range(start, max(start, upper)):
        candidate = _candidate_block_payload_crc(stream, cand_off, width)
        if candidate is None:
            continue
        crc_ok, flags, plen, _pixel_crc = candidate
        if not crc_ok or not (flags & RESTART_FLAG):
            continue
        if (flags & 0x03) not in (MODE_RLE, MODE_RAW):
            continue
        end = cand_off + ROW_PREFIX_SIZE + plen
        payload = bytes(stream[cand_off + ROW_PREFIX_SIZE:end])
        try:
            row = decode_row_payload(
                payload, flags, width, None, after_y
            )
        except Exception:
            continue
        packed = pack_row(row, width)
        pixel_crc = crc16(packed)
        digest = hashlib.sha256(packed).hexdigest()
        for segment in anchor_segments:
            if (
                pixel_crc == int(segment["anchor_pixel_crc16"])
                and digest == segment.get("anchor_sha256")
            ):
                return cand_off, int(segment["anchor_y"])
    return None


def inject_migration_fault(
    package: MigrationPackage,
    *,
    row: int,
    kind: str = "bitflip",
    bits: int = 1,
    seed: int = 42,
    cut_fraction: float = 0.5,
) -> tuple[bytes, dict[str, Any]]:
    manifest = package.manifest
    width, height = package.width, package.height
    if not 0 <= row < height:
        raise ValueError(f"fault row {row} outside [0,{height})")
    row_record = manifest["rows"][row]
    stream = bytearray(package.anchored)
    info: dict[str, Any] = {"kind": kind, "row": row, "seed": seed}

    if kind == "bitflip":
        rng = random.Random(seed)
        mutated = []
        for _ in range(max(1, bits)):
            off = rng.randrange(
                int(row_record["payload_offset"]),
                int(row_record["payload_offset"]) + int(row_record["payload_len"]),
            )
            bit = rng.randrange(8)
            stream[off] ^= 1 << (7 - bit)
            mutated.append({"offset": off, "bit": bit})
        info["mutated_offsets"] = mutated
        return bytes(stream), info

    cut = int(row_record["payload_offset"]) + max(
        1, int(int(row_record["payload_len"]) * float(cut_fraction))
    )
    block_end = int(row_record["block_offset"]) + int(row_record["block_len"])
    info["cut_offset"] = cut

    if kind in ("truncate", "prefix_truncate"):
        info["removed_bytes"] = max(0, len(package.anchored) - cut)
        return bytes(stream[:cut]), info

    if kind in ("tail_truncate", "local_truncate"):
        # Remove only the tail of this row block and keep later segment bytes.
        # This models a narrow tail-group record truncated inside its payload
        # while the next physical restart anchor remains recoverable.
        corrupted = bytes(stream[:cut]) + bytes(stream[block_end:])
        info["removed_block_tail_bytes"] = max(0, block_end - cut)
        later_anchors = [
            int(s["anchor_y"]) for s in manifest["segments"] if int(s["anchor_y"]) > row
        ]
        info["next_anchor_y"] = later_anchors[0] if later_anchors else None
        return corrupted, info

    raise ValueError(f"unknown migration fault kind {kind!r}")


def _row_diff(row: bytes | bytearray, expected: Plate | None, y: int, width: int) -> int | None:
    if expected is None:
        return None
    expected_row = expected.row(y)
    return sum(1 for x in range(width) if row[x] != expected_row[x])


def recover_migration_stream(
    stream: bytes | bytearray,
    manifest: dict[str, Any],
    *,
    expected_plate: Plate | None = None,
    fault: dict[str, Any] | None = None,
    scenario: str = "catalog_recovery",
) -> MigrationRecoveryReport:
    stream = bytes(stream)
    width = int(manifest["width"])
    height = int(manifest["height"])
    rows_by_y = {int(r["y"]): r for r in manifest["rows"]}
    segments = list(manifest["segments"])
    segment_by_y: dict[int, dict[str, Any]] = {}
    anchor_ys = {int(s["anchor_y"]) for s in segments}
    for segment in segments:
        for y in range(int(segment["start_y"]), int(segment["end_y"]) + 1):
            segment_by_y[y] = segment

    statuses = ["missing"] * height
    row_results = [
        MigrationRowStatus(
            y=y,
            status="missing",
            mode=int(rows_by_y[y]["mode"]),
            restart=bool(rows_by_y[y]["restart"]),
            generation=int(rows_by_y[y]["generation"]),
            anchor=y in anchor_ys,
            block_bytes=int(rows_by_y[y]["block_len"]),
        )
        for y in range(height)
    ]
    render = Plate(width, height)
    notes: list[str] = []
    issues: list[dict[str, Any]] = []
    anchors_available: list[int] = []
    anchors_rejected: list[int] = []
    confirmed: list[int] = []
    recovered_at: int | None = None

    def finish_report() -> MigrationRecoveryReport:
        affected = [r.y for r in row_results if r.status in MIGRATION_BAD_STATUSES]
        if affected:
            error_start, error_end = min(affected), max(affected)
            span = error_end - error_start + 1
        else:
            error_start = error_end = None
            span = 0
        if recovered_at is None:
            recovered = next((r.y for r in row_results if r.status == "recovered"), None)
        else:
            recovered = recovered_at
        if expected_plate is not None:
            mismatched = [
                y for y in confirmed
                if row_results[y].diff_vs_expected not in (None, 0)
            ]
            if mismatched:
                issues.append({
                    "code": "CONFIRMED_ROW_MISMATCH",
                    "rows": mismatched,
                    "message": "authenticated rows do not match independent historical decode",
                })
        return MigrationRecoveryReport(
            scenario=scenario,
            width=width,
            height=height,
            statuses=statuses,
            rows=row_results,
            render_packed=render.packed() if confirmed else None,
            fault=fault or {},
            error_start=error_start,
            error_end=error_end,
            span_rows=span,
            recovered_at=recovered,
            confirmed_rows=sorted(confirmed),
            anchors_available=sorted(set(anchors_available)),
            anchors_rejected=sorted(set(anchors_rejected)),
            notes=notes,
            issues=issues,
        )

    try:
        header_width, header_height = struct.unpack_from("<HH", stream, 5)
        header_crc_ok = (
            len(stream) >= FRAME_HEADER_SIZE
            and crc16(stream[4:11])
            == struct.unpack_from("<H", stream, 11)[0]
        )
        if (
            stream[0:4] != b"BPL1"
            or stream[4] != 1
            or not header_crc_ok
            or (header_width, header_height) != (width, height)
        ):
            raise MigrationFormatError("corrupted BPL1 row-stream header")
    except Exception as exc:
        for y in range(height):
            row_results[y].status = "hdr_error"
            row_results[y].error = str(exc)
            statuses[y] = "hdr_error"
        return MigrationRecoveryReport(
            scenario=scenario, width=width, height=height, statuses=statuses,
            rows=row_results, render_packed=None, fault=fault or {},
            error_start=0, error_end=height - 1, span_rows=height,
            recovered_at=None, confirmed_rows=[], anchors_available=[],
            anchors_rejected=[], notes=["row stream header unavailable"],
            issues=[{"code": "HDR_ERROR", "message": str(exc)}],
        )

    fault_row = int(fault["row"]) if fault and "row" in fault else None
    truncate_like = bool(fault and str(fault.get("kind", "")).endswith("truncate"))

    off = FRAME_HEADER_SIZE
    y = 0
    ref: bytearray | None = None
    chain_ok = True
    pending_failure = False

    def mark_bad(
        yy: int,
        status: str,
        error: str,
        *,
        advance_end: int | None = None,
    ) -> None:
        rec = row_results[yy]
        rec.status = status
        rec.error = error
        statuses[yy] = status
        if rec.anchor and yy not in anchors_rejected:
            anchors_rejected.append(yy)
        if fault_row == yy and truncate_like and status in {"crc_fail", "pix_mismatch", "sync_error", "hdr_error"}:
            rec.status = "truncated"
            rec.error = "target tail record is incomplete/unconfirmable; " + error
            statuses[yy] = "truncated"
        notes.append(f"row {yy}: {rec.status} ({error})")
        nonlocal chain_ok, pending_failure
        chain_ok = False
        pending_failure = True

    while y < height:
        rec = row_results[y]
        mr = rows_by_y[y]
        segment = segment_by_y[y]
        is_anchor = y in anchor_ys
        rec.mode = int(mr["mode"])
        rec.restart = bool(mr["restart"])
        rec.generation = int(mr["generation"])
        rec.anchor = is_anchor

        if len(stream) - off < ROW_PREFIX_SIZE:
            rec.status = "truncated" if off < len(stream) else "missing"
            rec.error = "row prefix ends inside available stream"
            statuses[y] = rec.status
            for yy in range(y + 1, height):
                row_results[yy].status = "missing"
                row_results[yy].error = "stream ended before this catalog row"
                statuses[yy] = "missing"
            break

        if stream[off:off + 2] != SYNC:
            resync = _resync_next_anchor(
                stream, off, width=width, manifest=manifest, after_y=y
            )
            if resync is None:
                mark_bad(y, "sync_error", f"bad sync at byte {off}; no later valid anchor")
                for yy in range(y + 1, height):
                    row_results[yy].status = "missing"
                    statuses[yy] = "missing"
                break
            cand_off, cand_y = resync
            if cand_y > y:
                mark_bad(y, "sync_error", f"sync lost at byte {off}; resynced to anchor y={cand_y}")
                for yy in range(y + 1, cand_y):
                    row_results[yy].status = "propagated"
                    row_results[yy].error = "rows skipped while resynchronising to next anchor"
                    statuses[yy] = "propagated"
            off = cand_off
            y = cand_y
            continue

        flags = stream[off + 2]
        plen = struct.unpack_from("<H", stream, off + 3)[0]
        payload_crc = struct.unpack_from("<H", stream, off + 5)[0]
        pixel_crc = struct.unpack_from("<H", stream, off + 7)[0]
        reserved = stream[off + 9]

        if flags & ~FLAGS_KNOWN_MASK or reserved != 0 or plen > max_payload_bytes(width):
            resync = _resync_next_anchor(
                stream, off + ROW_PREFIX_SIZE, width=width,
                manifest=manifest, after_y=y,
            )
            if resync is None:
                mark_bad(y, "hdr_error", f"invalid row header flags=0x{flags:02x} plen={plen}")
                for yy in range(y + 1, height):
                    row_results[yy].status = "missing"
                    statuses[yy] = "missing"
                break
            cand_off, cand_y = resync
            mark_bad(y, "hdr_error", f"invalid row header at byte {off}; resynced to y={cand_y}")
            for yy in range(y + 1, cand_y):
                row_results[yy].status = "propagated"
                statuses[yy] = "propagated"
            off = cand_off
            y = cand_y
            continue

        block_end = off + ROW_PREFIX_SIZE + plen
        if block_end > len(stream):
            rec.status = "truncated"
            rec.error = "declared row block exceeds available bytes"
            statuses[y] = "truncated"
            if is_anchor and y not in anchors_rejected:
                anchors_rejected.append(y)
            for yy in range(y + 1, height):
                row_results[yy].status = "missing"
                row_results[yy].error = "stream truncated before catalog row"
                statuses[yy] = "missing"
            break

        payload = bytes(stream[off + ROW_PREFIX_SIZE:block_end])
        crc_ok = crc16(payload) == payload_crc

        if not chain_ok and not is_anchor:
            if not crc_ok:
                mark_bad(y, "crc_fail", "payload CRC16 mismatch while chain frozen")
            else:
                rec.status = "propagated"
                rec.error = "EDGE row depends on a reference generation broken before the next anchor"
                statuses[y] = "propagated"
            off = block_end
            y += 1
            continue

        if not crc_ok:
            mark_bad(y, "crc_fail", "payload CRC16 mismatch")
            off = block_end
            y += 1
            continue

        try:
            decode_ref = None if is_anchor else ref
            decoded = decode_row_payload(payload, flags, width, decode_ref, y)
            pixel_ok = crc16(pack_row(decoded, width)) == pixel_crc
            actual_id = make_row_id(y, int(mr["generation"]), decoded, width)
            identity_ok = pixel_ok and actual_id == mr["row_id"]
            if not pixel_ok:
                mark_bad(y, "pix_mismatch", "decoded pixel CRC mismatch")
                off = block_end
                y += 1
                continue
            if not identity_ok:
                mark_bad(y, "identity_mismatch", "decoded row identity differs from catalog reference generation")
                off = block_end
                y += 1
                continue
        except Exception as exc:
            mark_bad(y, "decode_fail", f"{type(exc).__name__}: {exc}")
            off = block_end
            y += 1
            continue

        rec.has_render = True
        render.set_row(y, decoded)
        rec.diff_vs_expected = _row_diff(decoded, expected_plate, y, width)
        confirmed.append(y)
        ref = decoded

        if is_anchor:
            anchors_available.append(y)
            if pending_failure:
                rec.status = "recovered"
                if recovered_at is None:
                    recovered_at = y
                notes.append(f"anchor y={y} authenticated and rebuilt reference generation {mr['generation']}")
                pending_failure = False
            else:
                rec.status = "ok"
        else:
            rec.status = "ok"
        statuses[y] = rec.status
        chain_ok = True
        off = block_end
        y += 1

    # Rows inside a failed segment that were not physically walked are
    # propagation candidates until the next catalog anchor already processed.
    for segment in segments:
        start = int(segment["start_y"])
        end_y = int(segment["end_y"])
        anchor_y = int(segment["anchor_y"])
        if anchor_y in anchors_available:
            failure_y = next(
                (yy for yy in range(start, end_y + 1) if row_results[yy].status in MIGRATION_BAD_STATUSES),
                None,
            )
            if failure_y is not None:
                for yy in range(failure_y + 1, end_y + 1):
                    if row_results[yy].status == "missing":
                        row_results[yy].status = "propagated"
                        row_results[yy].error = "error propagation contained by segment anchor"
                        statuses[yy] = "propagated"

    return finish_report()


def run_migration_recovery(
    package: MigrationPackage,
    fault: dict[str, Any],
) -> MigrationRecoveryReport:
    corrupted, fault_info = inject_migration_fault(
        package,
        row=int(fault["row"]),
        kind=str(fault.get("kind", "bitflip")),
        bits=int(fault.get("bits", 1)),
        seed=int(fault.get("seed", 42)),
        cut_fraction=float(fault.get("cut_fraction", 0.5)),
    )
    expected = parse_bpl1(package.legacy).plate
    report = recover_migration_stream(
        corrupted,
        package.manifest,
        expected_plate=expected,
        fault=fault_info,
        scenario=str(fault.get("scenario", fault_info["kind"])),
    )
    report.fault = {**fault, **fault_info}
    return report


# ---------------------------------------------------------------------------
# Cross-file old-segment transplant / wrong-reference diagnosis
# ---------------------------------------------------------------------------


def transplant_bpl1_row(
    source_data: bytes | bytearray,
    target_data: bytes | bytearray,
    row: int,
) -> bytes:
    """Copy one physical BPL1 row block from source into target at same y."""
    source = parse_bpl1(source_data)
    target = parse_bpl1(target_data)
    if source.width != target.width or source.height != target.height:
        raise MigrationError("cannot transplant row between different plate dimensions")
    if not 0 <= row < target.height:
        raise ValueError(f"transplant row {row} out of range")

    out = bytearray(target.data[:FRAME_HEADER_SIZE])
    for record in target.rows:
        if record.y == row:
            out += source.rows[row].raw_block
        else:
            out += target.data[record.block_offset:record.block_offset + record.block_len]
    return bytes(out)


@dataclass
class ReferenceTransplantReport:
    row: int
    width: int
    height: int
    reference_match: bool
    wrong_reference: bool
    strict_error_type: str | None
    stored_pixel_crc: int
    decoded_pixel_crc_under_target_ref: int
    diff_vs_source_origin: int
    diff_vs_target_original: int
    source_reference_id: str
    target_reference_id: str
    next_restart_y: int | None
    subsequent_verified_rows: list[int]
    statuses: list[str]
    candidate_packed: bytes
    render_packed: bytes

    def to_dict(self) -> dict[str, Any]:
        import base64

        return {
            "row": self.row,
            "width": self.width,
            "height": self.height,
            "reference_match": self.reference_match,
            "wrong_reference": self.wrong_reference,
            "strict_error_type": self.strict_error_type,
            "stored_pixel_crc16": self.stored_pixel_crc,
            "decoded_pixel_crc16_under_target_ref": self.decoded_pixel_crc_under_target_ref,
            "diff_vs_source_origin": self.diff_vs_source_origin,
            "diff_vs_target_original": self.diff_vs_target_original,
            "source_reference_id": self.source_reference_id,
            "target_reference_id": self.target_reference_id,
            "next_restart_y": self.next_restart_y,
            "subsequent_verified_rows": self.subsequent_verified_rows,
            "statuses": self.statuses,
            "candidate_packed_b64": base64.b64encode(self.candidate_packed).decode("ascii"),
            "render_packed_b64": base64.b64encode(self.render_packed).decode("ascii"),
        }


def diagnose_reference_transplant(
    source_data: bytes | bytearray,
    target_data: bytes | bytearray,
    transplanted_data: bytes | bytearray | None = None,
    *,
    row: int = 1,
) -> ReferenceTransplantReport:
    source = parse_bpl1(source_data)
    target = parse_bpl1(target_data)
    if transplanted_data is None:
        transplanted_data = transplant_bpl1_row(source_data, target_data, row)
    transplanted = parse_bpl1(transplanted_data, verify_pixel=False)

    if row == 0:
        raise ValueError("row 0 is an anchor and cannot be treated as a reference-dependent transplant")
    source_ref = source.rows[row - 1].pixels
    target_ref = target.rows[row - 1].pixels
    if source_ref is None or target_ref is None:
        raise MigrationError("reference rows were not decoded")

    source_ref_crc, source_ref_digest, _ = _row_checksums(source_ref, source.width)
    target_ref_crc, target_ref_digest, _ = _row_checksums(target_ref, target.width)
    source_reference_id = f"bpl1-ref:y{row - 1}:{source_ref_crc:04x}:{source_ref_digest[:24]}"
    target_reference_id = f"bpl1-ref:y{row - 1}:{target_ref_crc:04x}:{target_ref_digest[:24]}"
    reference_match = source_ref_digest == target_ref_digest

    transplanted_record = transplanted.rows[row]
    candidate = transplanted_record.pixels
    if candidate is None:
        raise MigrationError("transplanted row was not decoded")
    candidate_crc = crc16(pack_row(candidate, target.width))
    source_origin = source.rows[row].pixels
    target_original = target.rows[row].pixels
    if source_origin is None or target_original is None:
        raise MigrationError("original transplant rows were not decoded")

    diff_source = sum(1 for x in range(target.width) if candidate[x] != source_origin[x])
    diff_target = sum(1 for x in range(target.width) if candidate[x] != target_original[x])

    strict_error_type: str | None = None
    try:
        decode_bytes_strict(transplanted_data)
    except Exception as exc:
        strict_error_type = type(exc).__name__

    statuses = ["ok"] * target.height
    statuses[row] = "wrong_reference" if candidate_crc != transplanted_record.pixel_crc else "ok"
    subsequent: list[int] = []
    next_restart: int | None = None
    for y in range(row + 1, target.height):
        rec = transplanted.rows[y]
        if rec.restart and rec.pixel_crc_ok and rec.pixels is not None:
            if next_restart is None:
                next_restart = y
            expected = target.rows[y].pixels
            if expected is not None and rec.pixels == expected:
                subsequent.append(y)
                statuses[y] = "recovered"
            else:
                statuses[y] = "pix_mismatch"
        elif rec.pixel_crc_ok:
            statuses[y] = "ok"
        else:
            statuses[y] = "pix_mismatch"

    wrong_reference = (
        not reference_match
        and candidate_crc != transplanted_record.pixel_crc
        and diff_source > 0
    )
    return ReferenceTransplantReport(
        row=row,
        width=target.width,
        height=target.height,
        reference_match=reference_match,
        wrong_reference=wrong_reference,
        strict_error_type=strict_error_type,
        stored_pixel_crc=transplanted_record.pixel_crc,
        decoded_pixel_crc_under_target_ref=candidate_crc,
        diff_vs_source_origin=diff_source,
        diff_vs_target_original=diff_target,
        source_reference_id=source_reference_id,
        target_reference_id=target_reference_id,
        next_restart_y=next_restart,
        subsequent_verified_rows=subsequent,
        statuses=statuses,
        candidate_packed=pack_row(candidate, target.width),
        render_packed=transplanted.plate.packed(),
    )


def decode_bytes_strict(data: bytes | bytearray) -> Plate:
    from .codec import decode_bytes

    return decode_bytes(bytes(data))


def build_cross_reference_pair(
    width: int = 16, height: int = 3
) -> tuple[bytes, bytes, bytes, ReferenceTransplantReport]:
    """Create the canonical same-payload/different-reference fixture pair."""
    if height < 3:
        raise ValueError("cross-reference pair needs at least three rows")
    stripe = bytearray(width)
    for x in range(width):
        stripe[x] = x & 1

    source_plate = Plate(width, height)
    source_plate.set_row(0, bytearray(width))
    source_plate.set_row(1, bytearray([1]) * width)
    source_plate.set_row(2, stripe)

    target_plate = Plate(width, height)
    target_plate.set_row(0, bytearray([1]) * width)
    target_plate.set_row(1, bytearray(width))
    target_plate.set_row(2, bytearray(stripe))

    source_data = encode_plate(
        source_plate, EncodeOptions(mode="edge_restart", restart_interval=2)
    ).data
    target_data = encode_plate(
        target_plate, EncodeOptions(mode="edge_restart", restart_interval=2)
    ).data

    source_row = parse_bpl1(source_data).rows[1]
    target_row = parse_bpl1(target_data).rows[1]
    source_payload = source_data[source_row.payload_offset:source_row.payload_offset + source_row.payload_len]
    target_payload = target_data[target_row.payload_offset:target_row.payload_offset + target_row.payload_len]
    if source_payload != target_payload:
        raise MigrationCatalogError("cross-reference fixture did not produce identical row payloads")

    transplanted = transplant_bpl1_row(source_data, target_data, 1)
    report = diagnose_reference_transplant(source_data, target_data, transplanted, row=1)
    if not report.wrong_reference or report.next_restart_y != 2:
        raise MigrationCatalogError("cross-reference fixture failed to demonstrate containment")
    return source_data, target_data, transplanted, report


def migration_lab_analysis(
    plate: Plate,
    *,
    interval: int = 8,
    strategy: str = "edge_restart",
    recovery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the legacy edge stream, BPL2 package, validation and optional fault report."""
    legacy = encode_plate(
        plate, EncodeOptions(mode="edge", restart_interval=0)
    ).data
    package = migrate_bpl1_bytes(
        legacy, interval=interval, strategy=strategy
    )
    validation = validate_package(package)
    result: dict[str, Any] = {
        "plate": {
            "width": plate.width,
            "height": plate.height,
            "packed_b64": base64.b64encode(plate.packed()).decode("ascii"),
        },
        "package": package.to_dict(),
        "validation": validation.to_dict(),
        "legacy_size": len(legacy),
        "migrated_size": len(package.data),
        "segment_count": len(package.manifest["segments"]),
    }
    if recovery:
        report = run_migration_recovery(package, recovery)
        result["recovery"] = report.to_dict()
    return result
