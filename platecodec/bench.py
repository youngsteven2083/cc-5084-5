"""Benchmark: code lengths and reference-strategy overhead across content.

Produces ``reports/benchmark.json`` with full numbers and prints a readable
table.  All round trips are verified for exact recovery; corruption studies
measure failure spans and extra code length for the two recovery policies.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import samples
from .analysis import encode_variant
from .codec import EncodeOptions, encode_plate
from .plate import Plate
from .recovery import FaultSpec, run_recovery

BENCH_CONTENT = [
    ("lineart", 7),
    ("scanned", 11),
    ("random", 1),
    ("random_sparse", 2),
    ("checker", None),
    ("alternating", None),
    ("white", None),
    ("black", None),
]
BENCH_MODES = ["auto", "rle", "edge", "edge_restart", "raw"]
INTERVAL = 8


def benchmark(progress=None) -> dict:
    content_results = []
    for sid, seed in BENCH_CONTENT:
        plate = samples.get_sample(sid, seed)
        row = {"id": sid, "name": samples.REGISTRY[[s["id"] for s in samples.REGISTRY].index(sid)]["name"],
               "width": plate.width, "height": plate.height, "modes": {}}
        for mode in BENCH_MODES:
            v = encode_variant(plate, mode, INTERVAL)
            assert v["total_diff"] == 0, f"roundtrip mismatch for {sid}/{mode}"
            row["modes"][mode] = {
                "size_bytes": v["size_bytes"],
                "payload_bytes": v["payload_bytes"],
                "framing_bytes": v["row_framing_bytes"] + v["frame_header_bytes"],
                "ratio_vs_raw": v["ratio_vs_raw"],
                "bpp": v["bits_per_pixel"],
                "row_mode_counts": v["row_mode_counts"],
                "restart_rows": v["restart_rows"],
                "encode_ms": v["encode_ms"],
                "decode_ms": v["decode_ms"],
            }
        content_results.append(row)
        if progress:
            progress(f"content {sid} done")

    # Corruption / recovery matrix on representative contents.
    corruption_matrix = []
    for sid, seed, fault_row_frac in [
        ("lineart", 7, 0.5),
        ("scanned", 11, 0.5),
        ("random", 1, 0.5),
        ("alternating", None, 0.5),
        ("checker", None, 0.25),
    ]:
        plate = samples.get_sample(sid, seed)
        r = int(plate.height * fault_row_frac)
        for strategy, interval in [("edge", 0), ("edge_restart", INTERVAL)]:
            opts = EncodeOptions(mode=strategy, restart_interval=interval or INTERVAL)
            enc = encode_plate(plate, opts)
            for kind in ("bitflip",):
                fault = FaultSpec(row=r, kind=kind, bits=1, seed=123)
                for policy in ("isolate", "delay"):
                    rep = run_recovery(plate, opts, fault, policy=policy, enc=enc)
                    corruption_matrix.append(
                        {
                            "content": sid,
                            "fault_row": r,
                            "fault_kind": kind,
                            "strategy": strategy,
                            "interval": interval,
                            "policy": policy,
                            "stream_size": rep.stream_size,
                            "failure_start": rep.failure_start,
                            "failure_end": rep.failure_end,
                            "span_rows": rep.span_rows,
                            "bad_rows": rep.bad_rows,
                            "recovered_at": rep.recovered_at,
                            "affected_code_bytes": rep.affected_code_bytes,
                            "lost_block_bytes": rep.lost_block_bytes,
                            "unverified_block_bytes": rep.unverified_block_bytes,
                            "restart_overhead_bytes": rep.restart_overhead_bytes,
                        }
                    )
        if progress:
            progress(f"corruption matrix {sid} done")

    return {
        "format": "BPL1",
        "interval_default": INTERVAL,
        "content": content_results,
        "corruption_matrix": corruption_matrix,
    }


def render_text_report(report: dict) -> str:
    lines = []
    lines.append("BPL1 benchmark — code length by content and reference mode")
    header = f"{'content':<15}{'raw':>7}" + "".join(f"{m:>14}" for m in BENCH_MODES)
    lines.append(header)
    for row in report["content"]:
        raw = ((row["width"] + 7) // 8) * row["height"]
        line = f"{row['id']:<15}{raw:>7}"
        for m in BENCH_MODES:
            line += f"{row['modes'][m]['size_bytes']:>14}"
        lines.append(line)
    lines.append("")
    lines.append("ratios vs raw bitmap:")
    for row in report["content"]:
        line = f"{row['id']:<15}" + "".join(
            f"{row['modes'][m]['ratio_vs_raw']:>14.3f}" for m in BENCH_MODES
        )
        lines.append(line)
    lines.append("")
    lines.append("Corruption recovery matrix (single payload bit flip):")
    lines.append(
        f"{'content':<13}{'strat':<14}{'policy':<9}{'row':>5}"
        f"{'span':>6}{'bad':>5}{'recover':>8}{'affBytes':>9}{'restartOh':>10}"
    )
    for c in report["corruption_matrix"]:
        lines.append(
            f"{c['content']:<13}{c['strategy']:<14}{c['policy']:<9}{c['fault_row']:>5}"
            f"{c['span_rows']:>6}{c['bad_rows']:>5}"
            f"{str(c['recovered_at']):>8}{c['affected_code_bytes']:>9}"
            f"{c['restart_overhead_bytes']:>10}"
        )
    return "\n".join(lines)


def main(out_path: str = "reports/benchmark.json") -> int:
    t0 = time.perf_counter()
    report = benchmark(print)
    report["elapsed_seconds"] = round(time.perf_counter() - t0, 3)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(render_text_report(report))
    print(f"\nfull report written to {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
