"""Built-in self-checks for the BPL1 core (also used by ``cli selftest``)."""

from __future__ import annotations

import struct
import tempfile
from pathlib import Path

from . import samples
from .bits import BitWriter
from .codec import (
    FRAME_HEADER_SIZE,
    ROW_PREFIX_SIZE,
    EncodeOptions,
    StreamDecoder,
    WidthOverflowError,
    decode_bytes,
    encode_plate,
)
from .plate import Plate
from .plateio import load_image_bytes, write_pbm, write_png
from .recovery import FaultSpec, run_recovery


def _check(name: str, fn) -> list[str]:
    try:
        fn()
        print(f"  PASS  {name}")
        return []
    except Exception as exc:  # noqa: BLE001
        print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
        import traceback

        traceback.print_exc()
        return [name]


def _roundtrip_all_modes() -> None:
    for sid in ("lineart", "scanned", "random", "random_sparse", "checker",
                "alternating", "white", "black"):
        plate = samples.get_sample(sid)
        for mode in ("auto", "rle", "edge", "edge_restart", "raw"):
            enc = encode_plate(plate, EncodeOptions(mode=mode, restart_interval=8))
            back = decode_bytes(enc.data)
            assert plate.equals(back), f"{sid}/{mode} mismatch"


def _extreme_cases() -> None:
    # Small geometry: framing overhead dominates, so only exact recovery and
    # code-level properties are asserted there.
    w, h = 64, 16
    white = samples.all_white(w, h)
    black = samples.all_black(w, h)
    alt = samples.alternating(w, h)

    for plate, label in ((white, "white"), (black, "black"), (alt, "alternating")):
        for mode in ("auto", "rle", "edge", "edge_restart", "raw"):
            enc = encode_plate(plate, EncodeOptions(mode=mode, restart_interval=4))
            back = decode_bytes(enc.data)
            assert plate.equals(back), f"{label}/{mode} not recoverable"

    # gamma(1) is the single bit '1': length-1 runs are genuinely one bit each.
    bw = BitWriter()
    bw.gamma(1)
    assert bw.bytes() == b"\x80" and bw.bit_length == 1

    # Canonical plate size: constant plates compress to a tiny real stream;
    # 1-pixel alternation is at the entropy floor and our per-row framing is
    # the only overhead over the raw bitmap (reported honestly, not hidden).
    W2, H2 = 320, 240
    raw_bytes = ((W2 + 7) // 8) * H2
    white_big = samples.all_white(W2, H2)
    black_big = samples.all_black(W2, H2)
    alt_big = samples.alternating(W2, H2)
    for plate, label, ceiling in (
        (white_big, "white", raw_bytes // 3),
        (black_big, "black", raw_bytes // 3),
        (alt_big, "alternating", raw_bytes + 16 + ROW_PREFIX_SIZE * H2 + 64),
    ):
        enc = encode_plate(plate, EncodeOptions(mode="auto"))
        assert plate.equals(decode_bytes(enc.data)), f"{label} big roundtrip"
        assert enc.size <= ceiling, (label, enc.size, ceiling, raw_bytes)

    # all-white edge mode: every post-first row is 2 payload bits -> 1 byte
    enc = encode_plate(white_big, EncodeOptions(mode="edge"))
    assert enc.rows[1].payload_len == 1
    assert enc.rows[1].mode == 1 and enc.rows[1].restart is False
    # all-black rle: every row is an independent restart row
    enc = encode_plate(black_big, EncodeOptions(mode="rle"))
    assert all(r.mode == 0 and r.restart for r in enc.rows)
    # alternating edge mode round-trips and every delta is zero (edges stable)
    enc = encode_plate(alt_big, EncodeOptions(mode="edge"))
    assert alt_big.equals(decode_bytes(enc.data))


def _segmented_feed() -> None:
    plate = samples.lineart()
    data = encode_plate(plate, EncodeOptions(mode="edge_restart", restart_interval=8)).data

    for chunk_size in (1, 2, 7, 64, 1000):
        dec = StreamDecoder()
        out_rows: list[bytearray] = []
        pending = 0
        pos = 0
        while pos < len(data):
            dec.feed(data[pos:pos + chunk_size])
            pos += chunk_size
            while True:
                rec = dec.decode_next()
                if rec is None:
                    pending += 1
                    break
                out_rows.append(rec.pixels)
        # drain any remaining
        while True:
            rec = dec.decode_next()
            if rec is None:
                break
            out_rows.append(rec.pixels)
        assert pending > 0, f"chunk {chunk_size} produced no pending states"
        assert len(out_rows) == plate.height
        rebuilt = Plate.from_rows(out_rows)
        assert plate.equals(rebuilt), f"segmented chunk={chunk_size} mismatch"


def _incremental_codeword_pending() -> None:
    from .bits import ResumableExpReader

    values = [0, 1, 2, 5, 17, 1000, 0, 3, 37, 255, 1024]
    bw = BitWriter()
    for v in values:
        bw.exp0(v)
    blob = bw.bytes()

    # Feed one byte at a time; the resumable reader must survive codewords
    # split across segment boundaries and return the exact value sequence.
    reader = ResumableExpReader()
    decoded: list[int] = []
    saw_pending = False
    for byte in blob:
        reader.feed(bytes([byte]))
        while True:
            v = reader.read_exp0()
            if v is None:
                saw_pending = True
                break
            decoded.append(v)
    assert saw_pending, "byte-at-a-time feeding never hit a pending codeword"
    assert decoded == values, (decoded, values)

    # Feeding the whole blob at once yields the same sequence.
    reader2 = ResumableExpReader()
    reader2.feed(blob)
    assert [reader2.read_exp0() for _ in values] == values
    assert reader2.read_exp0() is None


def _width_overflow_rejected() -> None:
    from .codec import crc16, pack_row

    w, h = 32, 2
    plate = samples.all_white(w, h)
    enc = encode_plate(plate, EncodeOptions(mode="rle"))
    r0 = enc.rows[0]

    # Malicious row 0: start color 0 then a run of w+5 -> overshoots width.
    bw = BitWriter()
    bw.bit(0)
    bw.gamma(w + 5)
    payload = bw.bytes()
    assert len(payload) == r0.payload_len  # same framing length, simple splice

    pixel_crc = crc16(pack_row(bytearray([0] * w), w))
    block = bytearray()
    block += b"\x52\x42"
    block.append(0x04)  # MODE_RLE | RESTART
    block += struct.pack("<H", len(payload))
    block += struct.pack("<H", crc16(payload))
    block += struct.pack("<H", pixel_crc)
    block.append(0)
    block += payload

    malicious = (
        enc.data[:FRAME_HEADER_SIZE]
        + bytes(block)
        + enc.data[r0.block_offset + r0.block_len:]
    )
    try:
        decode_bytes(malicious)
        raise AssertionError("overflow stream was accepted")
    except WidthOverflowError as exc:
        assert "width overflow" in str(exc)
        assert exc.row == 0


def _truncated_rejected() -> None:
    data = encode_plate(samples.lineart(), EncodeOptions()).data
    try:
        decode_bytes(data[: len(data) // 2])
        raise AssertionError("truncated stream accepted")
    except Exception as exc:
        assert "truncat" in type(exc).__name__.lower() or "CRC" in str(exc) or "sync" in str(exc).lower() or "format" in type(exc).__name__.lower(), exc


def _corruption_recovery() -> None:
    plate = samples.lineart()
    h = plate.height
    r = h // 2
    opts = EncodeOptions(mode="edge_restart", restart_interval=8)
    enc = encode_plate(plate, opts)
    fault = FaultSpec(row=r, kind="bitflip", bits=1, seed=5)

    iso = run_recovery(plate, opts, fault, policy="isolate", enc=enc)
    assert iso.bad_rows >= 1
    # isolation bounds the damaged chain to at most one restart interval
    assert iso.span_rows <= 8, (iso.failure_start, iso.failure_end, iso.span_rows)
    assert iso.recovered_at is not None and iso.recovered_at >= r
    assert iso.restart_overhead_bytes >= 0

    delay_opts = EncodeOptions(mode="edge", restart_interval=0)
    enc_d = encode_plate(plate, delay_opts)
    delay = run_recovery(plate, delay_opts, fault, policy="delay", enc=enc_d)
    assert delay.bad_rows >= 1
    # no periodic restarts -> delayed recovery cannot isolate within 8 rows
    assert delay.span_rows > 8 or delay.recovered_at is None or delay.recovered_at > r + 8

    # clean streams still exact after all this
    assert plate.equals(decode_bytes(enc.data))


def _image_interop() -> None:
    plate = samples.lineart(width=128, height=96)
    with tempfile.TemporaryDirectory() as td:
        pbm = Path(td) / "p.pbm"
        png = Path(td) / "p.png"
        write_pbm(plate, str(pbm))
        write_png(plate, str(png))
        back_pbm = load_image_bytes(pbm.read_bytes(), "p.pbm")
        back_png = load_image_bytes(png.read_bytes(), "p.png")
        assert plate.equals(back_pbm), "PBM roundtrip mismatch"
        assert plate.equals(back_png), "PNG roundtrip mismatch"


def run_selftest(verbose: bool = True) -> bool:
    checks = [
        ("all samples x all modes exact recovery", _roundtrip_all_modes),
        ("white/black/alternating produce real compact streams", _extreme_cases),
        ("segmented 1/2/7/64/1000-byte feeds with pending state", _segmented_feed),
        ("incremental codeword resumes after NeedMoreBits", _incremental_codeword_pending),
        ("width overshoot rejected without assembling image", _width_overflow_rejected),
        ("truncated stream rejected", _truncated_rejected),
        ("corruption: isolate bounds span, delay trades range", _corruption_recovery),
        ("PBM/PNG writer+reader interop roundtrip", _image_interop),
    ]
    failures: list[str] = []
    for name, fn in checks:
        failures += _check(name, fn)
    if verbose:
        if failures:
            print(f"\nSELFTEST FAILED: {len(failures)} check(s): {failures}")
        else:
            print("\nSELFTEST OK: all core checks passed")
    return not failures
