"""Corruption injection and reference-recovery experiments.

Two recovery policies are implemented over the same length-framed BPL1 row
stream:

* ``isolate`` (重启行隔离): a failed row breaks the prediction chain; every
  later EDGE row is discarded as ``lost_chain`` until an independently coded
  restart row (RLE/RAW or ``RESTART`` flag) authenticates.  With periodic
  restart rows the failure range is bounded by the restart interval.
* ``delay`` (延迟恢复): the decoder freezes the last authenticated row as the
  reference and keeps decoding following EDGE rows against it.  Each decoded
  row is checked against its stored pixel CRC; matching rows are accepted and
  advance the reference, mismatching rows are kept only as best-effort
  ``unverified`` output.  Full resynchronisation happens at the next valid
  restart block.

Every report records per-row status, the contiguous failure span, the number
of affected rows and the code length occupied by failed/unverified rows plus
the extra restart overhead of the encoding strategy.
"""

from __future__ import annotations

import random
import struct
from dataclasses import dataclass, field

from .codec import (
    FRAME_HEADER_SIZE,
    RESTART_FLAG,
    ROW_PREFIX_SIZE,
    SYNC,
    EncodeOptions,
    EncodeResult,
    RowInfo,
    crc16,
    decode_row_payload,
    encode_plate,
    max_payload_bytes,
    pack_row,
)
from .plate import Plate

# Statuses that mean the row did not come back as a verified correct plate row.
BAD_STATUSES = {
    "crc_fail",
    "decode_fail",
    "pix_mismatch",
    "truncated",
    "missing",
    "sync_error",
    "hdr_error",
    "lost_chain",
    "unverified",
    "corrupt",
}
GOOD_STATUSES = {"ok", "recovered"}


@dataclass
class FaultSpec:
    row: int
    kind: str = "bitflip"  # bitflip | truncate | drop
    bits: int = 1
    seed: int = 42
    cut_fraction: float = 0.5
    drop_bytes: int = 1

    def validate(self, height: int) -> None:
        if not 0 <= self.row < height:
            raise ValueError(f"fault row {self.row} out of range [0,{height})")
        if self.kind not in ("bitflip", "truncate", "drop"):
            raise ValueError(f"unknown fault kind {self.kind!r}")
        if self.bits < 1:
            raise ValueError("bits must be >= 1")


@dataclass
class RowRecovery:
    y: int
    status: str
    physical: str = "ok"
    mode: int | None = None
    restart: bool = False
    payload_bytes: int = 0
    block_bytes: int = 0
    error: str | None = None
    diff_vs_original: int | None = None
    has_render: bool = False


@dataclass
class RecoveryReport:
    policy: str
    fault: dict
    strategy_mode: str
    restart_interval: int
    width: int
    height: int
    stream_size: int
    statuses: list[str]
    rows: list[RowRecovery]
    render_packed: bytes | None
    failure_start: int | None
    failure_end: int | None
    span_rows: int
    bad_rows: int
    recovered_at: int | None
    affected_code_bytes: int
    lost_block_bytes: int
    unverified_block_bytes: int
    restart_overhead_bytes: int
    framing_bytes: int
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        import base64

        return {
            "policy": self.policy,
            "fault": self.fault,
            "strategy_mode": self.strategy_mode,
            "restart_interval": self.restart_interval,
            "width": self.width,
            "height": self.height,
            "stream_size": self.stream_size,
            "statuses": self.statuses,
            "rows": [
                {
                    "y": r.y,
                    "status": r.status,
                    "physical": r.physical,
                    "mode": r.mode,
                    "restart": r.restart,
                    "payload_bytes": r.payload_bytes,
                    "block_bytes": r.block_bytes,
                    "error": r.error,
                    "diff_vs_original": r.diff_vs_original,
                    "has_render": r.has_render,
                }
                for r in self.rows
            ],
            "render_packed_b64": (
                base64.b64encode(self.render_packed).decode("ascii")
                if self.render_packed is not None
                else None
            ),
            "failure_start": self.failure_start,
            "failure_end": self.failure_end,
            "span_rows": self.span_rows,
            "bad_rows": self.bad_rows,
            "recovered_at": self.recovered_at,
            "affected_code_bytes": self.affected_code_bytes,
            "lost_block_bytes": self.lost_block_bytes,
            "unverified_block_bytes": self.unverified_block_bytes,
            "restart_overhead_bytes": self.restart_overhead_bytes,
            "framing_bytes": self.framing_bytes,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# Fault injection (uses the clean block map of the encoder)
# ---------------------------------------------------------------------------


def inject_fault(
    data: bytes, block_map: list[RowInfo], fault: FaultSpec
) -> tuple[bytes, dict]:
    fault.validate(len(block_map))
    info = {"kind": fault.kind, "row": fault.row, "mutated_offsets": []}
    block = block_map[fault.row]
    out = bytearray(data)

    if fault.kind == "bitflip":
        rng = random.Random(fault.seed)
        for _ in range(fault.bits):
            off = rng.randrange(block.payload_offset, block.payload_offset + block.payload_len)
            bit = rng.randrange(8)
            out[off] ^= 1 << (7 - bit)
            info["mutated_offsets"].append({"offset": off, "bit": bit})
        return bytes(out), info

    if fault.kind == "truncate":
        cut = block.payload_offset + max(
            1, int(block.payload_len * fault.cut_fraction)
        )
        info["cut_offset"] = cut
        return bytes(out[:cut]), info

    if fault.kind == "drop":
        start = block.payload_offset
        n = min(fault.drop_bytes, block.payload_len)
        del out[start:start + n]
        info["dropped_bytes"] = n
        info["drop_offset"] = start
        return bytes(out), info

    raise ValueError(fault.kind)  # pragma: no cover


# ---------------------------------------------------------------------------
# Lenient physical scan with sync resynchronisation
# ---------------------------------------------------------------------------


def _candidate_valid(data: bytes, off: int, width: int) -> bool:
    if off + ROW_PREFIX_SIZE > len(data):
        return False
    if data[off:off + 2] != SYNC:
        return False
    flags = data[off + 2]
    if flags & ~0x07 or data[off + 9] != 0:
        return False
    plen = struct.unpack_from("<H", data, off + 3)[0]
    if plen > max_payload_bytes(width):
        return False
    end = off + ROW_PREFIX_SIZE + plen
    if end > len(data):
        return False
    pcrc = struct.unpack_from("<H", data, off + 5)[0]
    return crc16(data[off + ROW_PREFIX_SIZE:end]) == pcrc


def _resync(data: bytes, start: int, width: int) -> int | None:
    for off in range(max(FRAME_HEADER_SIZE - 2, start - 1), len(data) - ROW_PREFIX_SIZE + 1):
        if data[off:off + 2] == SYNC and _candidate_valid(data, off, width):
            return off
    return None


# ---------------------------------------------------------------------------
# Recovery analysis
# ---------------------------------------------------------------------------


def restart_overhead(plate: Plate, opts: EncodeOptions, enc: EncodeResult) -> int:
    """Extra payload bytes of forced RLE restart rows vs hypothetical EDGE."""
    if opts.mode != "edge_restart" or opts.restart_interval < 1:
        return 0
    total = 0
    k = opts.restart_interval
    for y in range(k, plate.height, k):  # y=0 is the mandatory frame start
        info = enc.rows[y]
        if info.mode != 0:  # only count rows the policy actually forced to RLE
            continue
        from .codec import build_edge_payload

        edge_bytes = build_edge_payload(plate.row(y), plate.row(y - 1)).byte_length()
        total += max(0, info.payload_len - edge_bytes)
    return total


def run_recovery(
    plate: Plate,
    opts: EncodeOptions,
    fault: FaultSpec,
    policy: str = "isolate",
    corrupted: bytes | None = None,
    fault_info: dict | None = None,
    enc: EncodeResult | None = None,
) -> RecoveryReport:
    if policy not in ("isolate", "delay"):
        raise ValueError(f"unknown recovery policy {policy!r}")
    opts.validate()
    if enc is None:
        enc = encode_plate(plate, opts)
    if corrupted is None:
        corrupted, fault_info = inject_fault(enc.data, enc.rows, fault)
    fault_info = fault_info or {}

    w, h = plate.width, plate.height
    records: list[RowRecovery] = [
        RowRecovery(y=y, status="missing") for y in range(h)
    ]
    render = Plate(w, h)

    last_verified: bytearray | None = None
    chain_alive = False
    broken = False  # a fault has occurred since the last verified recovery
    off = FRAME_HEADER_SIZE
    y = 0
    notes: list[str] = []

    while y < h:
        rec = records[y]
        clean_info: RowInfo = enc.rows[y]
        rec.block_bytes = clean_info.block_len
        rec.payload_bytes = clean_info.payload_len
        rec.restart = clean_info.restart
        rec.mode = clean_info.mode

        if off + ROW_PREFIX_SIZE > len(corrupted):
            rec.status = "truncated" if off < len(corrupted) else "missing"
            rec.physical = rec.status
            rec.error = "stream ends inside row block header/payload"
            for yy in range(y + 1, h):
                records[yy].status = "missing"
                records[yy].physical = "missing"
            break

        if corrupted[off:off + 2] != SYNC:
            cand = _resync(corrupted, off, w)
            rec.status = "sync_error"
            rec.physical = "sync_error"
            rec.error = "row sync marker lost; framing desynchronised"
            notes.append(f"row {y}: sync lost at byte {off}; resync candidate={cand}")
            if cand is None:
                for yy in range(y + 1, h):
                    records[yy].status = "missing"
                    records[yy].physical = "missing"
                break
            off = cand
            y += 1
            chain_alive = False
            broken = True
            continue

        flags = corrupted[off + 2]
        plen = struct.unpack_from("<H", corrupted, off + 3)[0]
        pcrc = struct.unpack_from("<H", corrupted, off + 5)[0]
        xcrc = struct.unpack_from("<H", corrupted, off + 7)[0]
        reserved = corrupted[off + 9]
        rec.mode = flags & 0x03
        rec.restart = bool(flags & RESTART_FLAG)

        if flags & ~0x07 or reserved != 0 or plen > max_payload_bytes(w):
            rec.status = "hdr_error"
            rec.physical = "hdr_error"
            rec.error = f"invalid row header flags=0x{flags:02x} plen={plen}"
            cand = _resync(corrupted, off + ROW_PREFIX_SIZE, w)
            if cand is None:
                for yy in range(y + 1, h):
                    records[yy].status = "missing"
                    records[yy].physical = "missing"
                break
            off = cand
            y += 1
            chain_alive = False
            broken = True
            continue

        end = off + ROW_PREFIX_SIZE + plen
        if end > len(corrupted):
            rec.status = "truncated"
            rec.physical = "truncated"
            rec.error = "declared payload exceeds available bytes"
            for yy in range(y + 1, h):
                records[yy].status = "missing"
                records[yy].physical = "missing"
            break

        payload = corrupted[off + ROW_PREFIX_SIZE:end]
        crc_ok = crc16(payload) == pcrc

        decoded: bytearray | None = None
        decode_error: str | None = None
        pix_ok = False

        independent = (flags & 0x03) in (0, 2) or bool(flags & RESTART_FLAG)

        if not crc_ok:
            rec.physical = "crc_fail"
            rec.error = "payload CRC16 mismatch"
        else:
            try:
                if independent:
                    ref = None
                elif policy == "isolate":
                    if not chain_alive or last_verified is None:
                        rec.status = "lost_chain"
                        rec.physical = "ok"
                        rec.error = "EDGE row depends on an unavailable reference"
                        off = end
                        y += 1
                        continue
                    ref = last_verified
                else:
                    ref = last_verified
                    if ref is None:
                        raise RuntimeError("delay decoder has no frozen reference")
                decoded = decode_row_payload(payload, flags, w, ref, y)
                pix_ok = crc16(pack_row(decoded, w)) == xcrc
            except Exception as exc:  # decoding rejection -> row failure
                decode_error = f"{type(exc).__name__}: {exc}"
                rec.physical = "decode_fail"
                rec.error = decode_error

        # ---- policy decision ------------------------------------------------
        if rec.status == "lost_chain":
            pass  # set above
        elif not crc_ok:
            rec.status = "corrupt"
            chain_alive = False
            broken = True
        elif decode_error is not None:
            rec.status = "decode_fail"
            chain_alive = False
            broken = True
        elif not pix_ok:
            rec.physical = "pix_mismatch"
            if policy == "delay" and decoded is not None:
                rec.status = "unverified"
                rec.has_render = True
                render.set_row(y, decoded)
                rec.diff_vs_original = sum(
                    1 for x in range(w) if decoded[x] != plate.get(x, y)
                )
                notes.append(
                    f"row {y}: best-effort decode against frozen reference failed "
                    f"pixel checksum ({rec.diff_vs_original} differing pixels)"
                )
            else:
                rec.status = "pix_mismatch"
                chain_alive = False
                broken = True
        else:
            # Authenticated row.
            assert decoded is not None
            rec.has_render = True
            render.set_row(y, decoded)
            rec.diff_vs_original = sum(
                1 for x in range(w) if decoded[x] != plate.get(x, y)
            )
            if broken:
                rec.status = "recovered"
                notes.append(f"row {y}: reference chain recovered and authenticated")
            else:
                rec.status = "ok"
            last_verified = decoded
            chain_alive = True
            broken = False

        off = end
        y += 1

    # Fill diffs for rows without render against ground truth.
    for rec in records:
        if rec.diff_vs_original is None:
            rec.diff_vs_original = w if rec.status in BAD_STATUSES else 0

    affected = [r.y for r in records if r.status in BAD_STATUSES]
    recovered_at = next(
        (r.y for r in records if r.status == "recovered" and r.y > fault.row),
        None,
    )
    if affected:
        f_start, f_end = min(affected), max(affected)
        span = f_end - f_start + 1
    else:
        f_start = f_end = None
        span = 0

    lost_bytes = sum(
        records[y].block_bytes
        for y in affected
        if records[y].status in {
            "crc_fail", "corrupt", "decode_fail", "pix_mismatch",
            "truncated", "missing", "sync_error", "hdr_error", "lost_chain",
        }
    )
    unverified_bytes = sum(
        records[y].block_bytes for y in affected if records[y].status == "unverified"
    )
    affected_code_bytes = sum(records[y].block_bytes for y in affected)
    overhead = restart_overhead(plate, opts, enc)

    return RecoveryReport(
        policy=policy,
        fault=fault.__dict__ | fault_info,
        strategy_mode=opts.mode,
        restart_interval=opts.restart_interval,
        width=w,
        height=h,
        stream_size=len(corrupted),
        statuses=[r.status for r in records],
        rows=records,
        render_packed=render.packed(),
        failure_start=f_start,
        failure_end=f_end,
        span_rows=span,
        bad_rows=len(affected),
        recovered_at=recovered_at,
        affected_code_bytes=affected_code_bytes,
        lost_block_bytes=lost_bytes,
        unverified_block_bytes=unverified_bytes,
        restart_overhead_bytes=overhead,
        framing_bytes=FRAME_HEADER_SIZE + ROW_PREFIX_SIZE * h,
        notes=notes,
    )
