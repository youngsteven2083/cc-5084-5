"""High-level analysis orchestration shared by the web UI and benchmarks."""

from __future__ import annotations

import base64
import time

from .codec import POLICIES, EncodeOptions, EncodeResult, encode_plate, decode_bytes
from .plate import Plate
from .recovery import FaultSpec, run_recovery


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def encode_variant(
    plate: Plate, mode: str, interval: int, detailed: bool = False
) -> dict:
    opts = EncodeOptions(mode=mode, restart_interval=interval)
    t0 = time.perf_counter()
    enc = encode_plate(plate, opts)
    t1 = time.perf_counter()
    dec = decode_bytes(enc.data)
    t2 = time.perf_counter()
    diff = plate.row_diff_counts(dec)
    summary = enc.to_summary()
    summary.update(
        {
            "encode_ms": round((t1 - t0) * 1000, 3),
            "decode_ms": round((t2 - t1) * 1000, 3),
            "decoded_packed_b64": b64(dec.packed()),
            "diff_per_row": diff,
            "total_diff": sum(diff),
        }
    )
    if detailed:
        summary["encoded_b64"] = b64(enc.data)
        summary["rows"] = [r.to_dict() for r in enc.rows]
    return summary


def analyze_plate(
    plate: Plate,
    mode: str = "auto",
    interval: int = 8,
    corruption: dict | None = None,
) -> dict:
    if mode not in POLICIES:
        raise ValueError(f"unknown mode {mode!r}")
    interval = int(interval)
    primary = encode_variant(plate, mode, interval, detailed=True)

    variants = [encode_variant(plate, m, interval, detailed=False) for m in POLICIES]

    corruption_report = None
    if corruption:
        fault = FaultSpec(
            row=int(corruption["row"]),
            kind=corruption.get("kind", "bitflip"),
            bits=int(corruption.get("bits", 1)),
            seed=int(corruption.get("seed", 42)),
            cut_fraction=float(corruption.get("cut_fraction", 0.5)),
            drop_bytes=int(corruption.get("drop_bytes", 1)),
        )
        policy = corruption.get("policy", "isolate")
        opts = EncodeOptions(mode=mode, restart_interval=interval)
        rep = run_recovery(plate, opts, fault, policy=policy)
        corruption_report = rep.to_dict()

    return {
        "plate": {
            "width": plate.width,
            "height": plate.height,
            "packed_b64": b64(plate.packed()),
        },
        "primary": primary,
        "variants": variants,
        "corruption": corruption_report,
    }


def run_benchmark_summary() -> dict:
    """Lightweight cached-ish benchmark for the web comparison view."""
    from .bench import benchmark

    return benchmark()
