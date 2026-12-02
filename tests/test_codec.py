"""Comprehensive BPL1 codec tests: required edge cases, segmented input,
prompt width rejection, recovery strategies and image interop."""

import struct
import tempfile
import unittest
from pathlib import Path

from platecodec import samples
from platecodec.bits import BitWriter, ResumableExpReader
from platecodec.codec import (
    FRAME_HEADER_SIZE,
    ROW_PREFIX_SIZE,
    EncodeOptions,
    StreamDecoder,
    WidthOverflowError,
    decode_bytes,
    encode_plate,
    crc16,
    pack_row,
    MAGIC,
)
from platecodec.plate import Plate
from platecodec.plateio import load_image_bytes, write_pbm, write_png
from platecodec.recovery import FaultSpec, inject_fault, run_recovery


def encode_decode(plate, mode="auto", interval=8):
    enc = encode_plate(plate, EncodeOptions(mode=mode, restart_interval=interval))
    return enc, decode_bytes(enc.data)


class TestRequiredExtremes(unittest.TestCase):
    def test_all_white_all_black_alternating_recover_all_modes(self):
        for sid in ("white", "black", "alternating", "checker"):
            plate = samples.get_sample(sid)
            for mode in ("auto", "rle", "edge", "edge_restart", "raw"):
                with self.subTest(sid=sid, mode=mode):
                    enc, back = encode_decode(plate, mode, interval=4)
                    self.assertTrue(plate.equals(back), f"{sid}/{mode}")
                    self.assertEqual(enc.data[:4], MAGIC)

    def test_constant_plates_are_real_compact_streams(self):
        for sid, ceiling_ratio in (("white", 0.35), ("black", 0.35)):
            plate = samples.get_sample(sid)
            enc, back = encode_decode(plate, "auto")
            raw = ((plate.width + 7) // 8) * plate.height
            self.assertLess(enc.size, raw * ceiling_ratio)
            self.assertTrue(plate.equals(back))

    def test_short_runs_are_one_bit_gamma(self):
        bw = BitWriter()
        for _ in range(8):
            bw.gamma(1)
        self.assertEqual(bw.bytes(), b"\xff")
        self.assertEqual(bw.bit_length, 8)

    def test_alternating_stream_is_valid_and_decodes(self):
        plate = samples.alternating(96, 32)
        enc, back = encode_decode(plate, "edge")
        self.assertTrue(plate.equals(back))
        # every post-first row is EDGE with zero deltas
        edge_rows = [r for r in enc.rows if r.mode == 1]
        self.assertEqual(len(edge_rows), plate.height - 1)


class TestSampleRoundtrips(unittest.TestCase):
    def test_every_registered_sample_every_mode(self):
        for spec in samples.list_samples():
            plate = samples.get_sample(spec["id"])
            for mode in ("auto", "rle", "edge", "edge_restart", "raw"):
                with self.subTest(sample=spec["id"], mode=mode):
                    _, back = encode_decode(plate, mode)
                    self.assertEqual(
                        plate.row_diff_counts(back),
                        [0] * plate.height,
                        msg=f"{spec['id']}/{mode} must be lossless",
                    )

    def test_seeded_variants(self):
        for seed in (0, 1, 42, 999):
            for sid in ("lineart", "scanned", "random"):
                plate = samples.get_sample(sid, seed=seed)
                _, back = encode_decode(plate, "auto")
                self.assertTrue(plate.equals(back), f"{sid} seed {seed}")


class TestSegmentedReader(unittest.TestCase):
    def test_chunked_feeding_matches_whole_stream(self):
        plate = samples.lineart()
        data = encode_plate(
            plate, EncodeOptions(mode="edge_restart", restart_interval=8)
        ).data
        for chunk in (1, 2, 3, 13, 64, 4096):
            with self.subTest(chunk=chunk):
                dec = StreamDecoder()
                rows = []
                pending = 0
                pos = 0
                while pos < len(data):
                    dec.feed(data[pos:pos + chunk])
                    pos += chunk
                    while True:
                        rec = dec.decode_next()
                        if rec is None:
                            pending += 1
                            break
                        rows.append(rec.pixels)
                while True:
                    rec = dec.decode_next()
                    if rec is None:
                        break
                    rows.append(rec.pixels)
                self.assertGreater(pending, 0)
                self.assertEqual(len(rows), plate.height)
                self.assertTrue(plate.equals(Plate.from_rows(rows)))

    def test_resumable_codeword_reader_byte_segments(self):
        values = [0, 1, 2, 3, 17, 31, 64, 1000, 65535, 0, 7]
        bw = BitWriter()
        for v in values:
            bw.exp0(v)
        blob = bw.bytes()
        reader = ResumableExpReader()
        out = []
        pending_seen = False
        for byte in blob:
            reader.feed(bytes([byte]))
            while True:
                v = reader.read_exp0()
                if v is None:
                    pending_seen = True
                    break
                out.append(v)
        self.assertTrue(pending_seen)
        self.assertEqual(out, values)

    def test_decoder_returns_pending_on_empty_and_partial_header(self):
        dec = StreamDecoder()
        self.assertIsNone(dec.decode_next())
        dec.feed(b"BPL")  # incomplete frame header
        self.assertIsNone(dec.decode_next())
        bad_header = (
            b"BPL1"
            + bytes([1])
            + struct.pack("<HH", 10, 10)
            + bytes([0, 0])          # flags, interval
            + struct.pack("<H", 0xFFFF)  # wrong header CRC
            + b"\x00\x00\x00"        # reserved
        )
        self.assertEqual(len(bad_header), FRAME_HEADER_SIZE)
        dec.feed(bad_header[3:])  # complete the 16-byte header with bad CRC
        with self.assertRaises(Exception):
            dec.decode_next()


class TestRejection(unittest.TestCase):
    def _malicious_rle_overflow(self, width=32, height=2, overshoot=5):
        plate = samples.all_white(width, height)
        enc = encode_plate(plate, EncodeOptions(mode="rle"))
        r0 = enc.rows[0]
        bw = BitWriter()
        bw.bit(0)
        bw.gamma(width + overshoot)
        payload = bw.bytes()
        block = bytearray(b"\x52\x42")
        block.append(0x04)
        block += struct.pack("<H", len(payload))
        block += struct.pack("<H", crc16(payload))
        block += struct.pack("<H", crc16(pack_row(bytearray(width), width)))
        block.append(0)
        block += payload
        return (
            enc.data[:FRAME_HEADER_SIZE]
            + bytes(block)
            + enc.data[r0.block_offset + r0.block_len:]
        )

    def test_rle_run_overshoot_rejected(self):
        with self.assertRaises(WidthOverflowError) as ctx:
            decode_bytes(self._malicious_rle_overflow())
        self.assertEqual(ctx.exception.row, 0)

    def test_edge_position_outside_width_rejected(self):
        w, h = 16, 3
        ref = samples.all_white(w, h)
        enc = encode_plate(ref, EncodeOptions(mode="edge"))
        # Craft row 1 EDGE payload: start diff 0, count 1, delta -> pos w+3
        from platecodec.bits import BitWriter as BW

        bw = BW()
        bw.bit(0)          # start same as white ref
        bw.exp0(1)         # one edge
        bw.signed(w + 3)   # predicted 0 (ref has no edges, i==0) -> pos w+3
        payload = bw.bytes()
        r1 = enc.rows[1]
        block = bytearray(b"\x52\x42")
        block.append(0x01)  # MODE_EDGE
        block += struct.pack("<H", len(payload))
        block += struct.pack("<H", crc16(payload))
        block += struct.pack("<H", crc16(pack_row(Plate(w, h).row(1), w)))
        block.append(0)
        block += payload
        malicious = (
            enc.data[: enc.rows[1].block_offset]
            + bytes(block)
            + enc.data[r1.block_offset + r1.block_len:]
        )
        # row0 block sits between header and row1 offset; splice at row1 start
        with self.assertRaises(WidthOverflowError):
            decode_bytes(malicious)

    def test_bad_magic_rejected(self):
        data = bytearray(encode_plate(samples.get_sample("white")).data)
        data[0:4] = b"XXXX"
        with self.assertRaises(Exception):
            decode_bytes(bytes(data))

    def test_corrupt_payload_crc_detected_by_strict_decoder(self):
        res = encode_plate(samples.lineart())
        data = bytearray(res.data)
        off = res.rows[5].payload_offset
        data[off] ^= 0x01  # flip one payload bit of row 5
        with self.assertRaises(Exception):
            decode_bytes(bytes(data))

    def test_truncated_stream_rejected(self):
        data = encode_plate(samples.lineart()).data
        with self.assertRaises(Exception):
            decode_bytes(data[: len(data) // 3])


class TestRecovery(unittest.TestCase):
    def test_isolate_bounds_span_to_restart_interval(self):
        plate = samples.lineart()
        r = plate.height // 2
        opts = EncodeOptions(mode="edge_restart", restart_interval=8)
        enc = encode_plate(plate, opts)
        rep = run_recovery(
            plate, opts, FaultSpec(row=r, kind="bitflip", seed=7),
            policy="isolate", enc=enc,
        )
        self.assertGreaterEqual(rep.bad_rows, 1)
        self.assertLessEqual(rep.span_rows, 8)
        self.assertIsNotNone(rep.recovered_at)
        self.assertGreaterEqual(rep.recovered_at, r)
        self.assertEqual(len(rep.render_packed), ((plate.width + 7) // 8) * plate.height)
        self.assertGreaterEqual(rep.restart_overhead_bytes, 0)

    def test_pure_edge_delay_vs_isolate_tradeoff(self):
        plate = samples.get_sample("scanned")
        r = plate.height // 2
        opts = EncodeOptions(mode="edge")
        enc = encode_plate(plate, opts)
        fault = FaultSpec(row=r, kind="bitflip", seed=9)
        iso = run_recovery(plate, opts, fault, policy="isolate", enc=enc)
        delay = run_recovery(plate, opts, fault, policy="delay", enc=enc)
        # isolate without periodic restarts loses the whole tail
        self.assertEqual(iso.failure_end, plate.height - 1)
        self.assertIsNone(iso.recovered_at)
        # delay produces best-effort rows and accounting numbers
        self.assertGreater(delay.affected_code_bytes, 0)
        self.assertGreaterEqual(delay.unverified_block_bytes, 0)
        self.assertEqual(delay.restart_overhead_bytes, 0)

    def test_checker_delay_self_heals_on_aligned_rows(self):
        plate = samples.checkerboard(64, 32)
        r = 10
        opts = EncodeOptions(mode="edge")
        enc = encode_plate(plate, opts)
        rep = run_recovery(
            plate, opts, FaultSpec(row=r, kind="bitflip", seed=3),
            policy="delay", enc=enc,
        )
        self.assertIsNotNone(rep.recovered_at)
        self.assertLessEqual(rep.span_rows, 4)

    def test_truncate_fault_marks_tail_missing(self):
        plate = samples.lineart()
        opts = EncodeOptions(mode="edge_restart", restart_interval=8)
        enc = encode_plate(plate, opts)
        fault = FaultSpec(row=100, kind="truncate", cut_fraction=0.5)
        bad, info = inject_fault(enc.data, enc.rows, fault)
        rep = run_recovery(plate, opts, fault, policy="isolate", corrupted=bad,
                           fault_info=info, enc=enc)
        self.assertIn(rep.statuses[100], ("truncated", "missing"))
        self.assertEqual(rep.statuses[-1], "missing")

    def test_drop_byte_resyncs(self):
        plate = samples.lineart()
        opts = EncodeOptions(mode="edge_restart", restart_interval=8)
        enc = encode_plate(plate, opts)
        fault = FaultSpec(row=50, kind="drop", drop_bytes=1)
        bad, info = inject_fault(enc.data, enc.rows, fault)
        rep = run_recovery(plate, opts, fault, policy="isolate", corrupted=bad,
                           fault_info=info, enc=enc)
        # scanner must survive and still classify a later restart recovery
        self.assertTrue(any(s in ("ok", "recovered") for s in rep.statuses))


class TestImageInterop(unittest.TestCase):
    def test_pbm_and_png_roundtrip(self):
        plate = samples.lineart(seed=3, width=128, height=96)
        with tempfile.TemporaryDirectory() as td:
            pbm = Path(td) / "x.pbm"
            png = Path(td) / "x.png"
            write_pbm(plate, str(pbm))
            write_png(plate, str(png))
            self.assertTrue(load_image_bytes(pbm.read_bytes()).equals(plate))
            self.assertTrue(load_image_bytes(png.read_bytes()).equals(plate))

    def test_png_reader_handles_our_writer_bytes(self):
        plate = samples.random_binary(seed=5, width=64, height=48, density=0.3)
        from platecodec.plateio import write_png

        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            write_png(plate, f.name)
            back = load_image_bytes(Path(f.name).read_bytes(), "x.png")
        self.assertTrue(back.equals(plate))


if __name__ == "__main__":
    unittest.main(verbosity=2)
