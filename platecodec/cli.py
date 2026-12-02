"""Command line interface for the BPL1 binary plate compressor.

Examples
--------
python -m platecodec.cli selftest
python -m platecodec.cli bench
python -m platecodec.cli encode plate.pbm plate.bpl --mode auto
python -m platecodec.cli decode plate.bpl plate.pbm
python -m platecodec.cli test
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import unittest
from pathlib import Path

from . import samples
from .codec import EncodeOptions, decode_bytes, encode_plate
from .plateio import load_image, write_pbm, write_png


def _cmd_selftest(_args) -> int:
    from .selftest import run_selftest

    ok = run_selftest(verbose=True)
    return 0 if ok else 1


def _cmd_test(_args) -> int:
    root = Path(__file__).resolve().parent.parent
    loader = unittest.TestLoader()
    suite = loader.discover(str(root / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def _cmd_encode(args) -> int:
    plate = load_image(args.input)
    opts = EncodeOptions(mode=args.mode, restart_interval=args.interval)
    t0 = time.perf_counter()
    enc = encode_plate(plate, opts)
    elapsed = (time.perf_counter() - t0) * 1000
    Path(args.output).write_bytes(enc.data)
    summary = enc.to_summary()
    summary["encode_ms"] = round(elapsed, 3)
    summary["input"] = args.input
    summary["output"] = args.output
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # immediate read-back verification
    back = decode_bytes(enc.data)
    if not plate.equals(back):
        print("ERROR: read-back mismatch", file=sys.stderr)
        return 2
    print(f"read-back verified: {plate.width}x{plate.height} exact recovery")
    return 0


def _cmd_decode(args) -> int:
    data = Path(args.input).read_bytes()
    plate = decode_bytes(data)
    if args.output.lower().endswith(".png"):
        write_png(plate, args.output)
    else:
        write_pbm(plate, args.output)
    print(f"decoded {args.input} -> {args.output} ({plate.width}x{plate.height})")
    return 0


def _cmd_inspect(args) -> int:
    data = Path(args.input).read_bytes()
    plate = decode_bytes(data)  # strict validation first
    from .codec import MAGIC, FORMAT_VERSION

    print(f"magic={MAGIC.decode()} version={FORMAT_VERSION} "
          f"size={len(data)} bytes plate={plate.width}x{plate.height}")
    # Re-encode-free structural listing via StreamDecoder records is not
    # retained; decode again through encoder-independent header parse:
    import struct
    from .codec import FRAME_HEADER_SIZE

    w, h = struct.unpack_from("<HH", data, 5)
    interval = data[10]
    print(f"width={w} height={h} restart_interval={interval}")
    print("strict decode + pixel CRC: OK")
    return 0


def _cmd_bench(args) -> int:
    from .bench import main as bench_main

    return bench_main(args.out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="platecodec", description="BPL1 binary plate compressor"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", help="run built-in core self-checks")
    sub.add_parser("test", help="run the unittest suite in tests/")
    sub.add_parser("bench", help="run content/strategy benchmarks and write JSON")

    p_enc = sub.add_parser("encode", help="encode an image (PNG/BMP/PBM) to .bpl")
    p_enc.add_argument("input")
    p_enc.add_argument("output")
    p_enc.add_argument(
        "--mode", choices=["auto", "rle", "edge", "edge_restart", "raw"], default="auto"
    )
    p_enc.add_argument("--interval", type=int, default=8, help="restart interval (edge_restart)")

    p_dec = sub.add_parser("decode", help="decode .bpl to .pbm or .png")
    p_dec.add_argument("input")
    p_dec.add_argument("output")

    p_ins = sub.add_parser("inspect", help="validate and summarize a .bpl file")
    p_ins.add_argument("input")

    p_bench = sub.choices["bench"]
    p_bench.add_argument("--out", default="reports/benchmark.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "selftest":
        return _cmd_selftest(args)
    if args.command == "test":
        return _cmd_test(args)
    if args.command == "bench":
        return _cmd_bench(args)
    if args.command == "encode":
        return _cmd_encode(args)
    if args.command == "decode":
        return _cmd_decode(args)
    if args.command == "inspect":
        return _cmd_inspect(args)
    parser.error(f"unknown command {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
