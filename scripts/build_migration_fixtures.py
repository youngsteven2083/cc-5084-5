#!/usr/bin/env python3
"""Generate deterministic BPL2 migration fixtures and expected recovery reports.

The script writes only repository-owned test artifacts under
``tests/fixtures/migration/``.  It uses the same production codec and migration
walker as the test suite; running it again must produce byte-identical files.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from platecodec import samples  # noqa: E402
from platecodec.codec import EncodeOptions, decode_bytes, encode_plate  # noqa: E402
from platecodec.migration import (  # noqa: E402
    build_cross_reference_pair,
    decode_all_migrated,
    inject_migration_fault,
    load_migration_package,
    migrate_bpl1_bytes,
    migrate_bpl1_file,
    recover_migration_stream,
)

FIXTURE_DIR = ROOT / "tests" / "fixtures" / "migration"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_artifact(name: str, data: bytes, artifacts: list[dict[str, object]]) -> Path:
    path = FIXTURE_DIR / name
    path.write_bytes(data)
    artifacts.append({
        "name": name,
        "path": str(path.relative_to(ROOT)),
        "size_bytes": len(data),
        "sha256": sha256_bytes(data),
    })
    return path


def write_json_artifact(
    name: str, payload: dict[str, object], artifacts: list[dict[str, object]]
) -> Path:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")
    return write_artifact(name, data, artifacts)


def recovery_snapshot(report: object) -> dict[str, object]:
    return report.to_dict()  # type: ignore[attr-defined]


def main() -> int:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    artifacts: list[dict[str, object]] = []
    expectations: dict[str, object] = {}

    # Scenario 1: genuinely narrow 8-pixel rows, K=4.  The fault removes the
    # tail of the last row in segment y=4..7; y=8 is the next authentic anchor.
    narrow_plate = samples.horizontal_stripes(8, 12)
    narrow_legacy = encode_plate(
        narrow_plate, EncodeOptions(mode="edge", restart_interval=0)
    ).data
    narrow_package = migrate_bpl1_bytes(narrow_legacy, interval=4)
    narrow_legacy_path = write_artifact(
        "narrow_tail_group_legacy.bpl", narrow_legacy, artifacts
    )
    write_artifact(
        "narrow_tail_group.bpl2", narrow_package.data, artifacts
    )

    local_corrupt, local_info = inject_migration_fault(
        narrow_package,
        row=7,
        kind="local_truncate",
        cut_fraction=0.5,
    )
    write_artifact(
        "narrow_tail_group_local_truncated.bpl", local_corrupt, artifacts
    )
    local_report = recover_migration_stream(
        local_corrupt,
        narrow_package.manifest,
        expected_plate=narrow_plate,
        fault=local_info,
        scenario="narrow_tail_group_local",
    )
    assert local_report.error_start == 7
    assert local_report.error_end == 7
    assert local_report.recovered_at == 8
    assert local_report.statuses[7] == "truncated"
    assert local_report.statuses[8] == "recovered"
    assert 7 not in local_report.anchors_available
    assert 8 in local_report.anchors_available
    assert not local_report.issues
    expectations["narrow_tail_group_local"] = recovery_snapshot(local_report)

    # Prefix cut inside the y=8 anchor record: that anchor is unconfirmable and
    # must never be listed as an available recovery anchor.
    prefix_corrupt, prefix_info = inject_migration_fault(
        narrow_package,
        row=8,
        kind="prefix_truncate",
        cut_fraction=0.25,
    )
    write_artifact(
        "narrow_tail_group_prefix_truncated_at_anchor.bpl",
        prefix_corrupt,
        artifacts,
    )
    prefix_report = recover_migration_stream(
        prefix_corrupt,
        narrow_package.manifest,
        expected_plate=narrow_plate,
        fault=prefix_info,
        scenario="narrow_anchor_prefix_truncation",
    )
    assert prefix_report.recovered_at is None
    assert prefix_report.statuses[8] == "truncated"
    assert prefix_report.statuses[9:12] == ["missing", "missing", "missing"]
    assert 8 in prefix_report.anchors_rejected
    assert 8 not in prefix_report.anchors_available
    assert prefix_report.confirmed_rows == list(range(8))
    assert not prefix_report.issues
    expectations["narrow_anchor_prefix_truncation"] = recovery_snapshot(prefix_report)

    # Scenario 2: long all-white rows.  A deliberately interrupted first
    # output is discarded by an atomic retry; the retried package must be
    # byte-identical and every row must match independent BPL1 decode.
    long_plate = samples.all_white(256, 24)
    long_legacy = encode_plate(
        long_plate, EncodeOptions(mode="edge", restart_interval=0)
    ).data
    long_package = migrate_bpl1_bytes(long_legacy, interval=8)
    long_legacy_path = write_artifact(
        "long_white_rows_legacy.bpl", long_legacy, artifacts
    )
    long_package_path = write_artifact(
        "long_white_rows.bpl2", long_package.data, artifacts
    )
    partial_path = FIXTURE_DIR / "long_white_rows.conversion_interrupted.partial"
    partial_path.write_bytes(long_package.data[: len(long_package.data) // 2])
    artifacts.append({
        "name": partial_path.name,
        "path": str(partial_path.relative_to(ROOT)),
        "size_bytes": partial_path.stat().st_size,
        "sha256": sha256_bytes(partial_path.read_bytes()),
        "note": "deliberately incomplete interrupted conversion output; not a BPL2 file",
    })

    with tempfile.TemporaryDirectory(prefix="bpl2-retry-") as temp_dir:
        retry_path = Path(temp_dir) / "long_white_rows_retry.bpl2"
        retry_package = migrate_bpl1_file(
            long_legacy_path, retry_path, interval=8, strategy="edge_restart"
        )
        retry_data = retry_path.read_bytes()
        retry_loaded = load_migration_package(retry_data)
        independent_plate = decode_bytes(long_legacy)
        migrated_plate = decode_all_migrated(retry_loaded)
        assert long_plate.equals(independent_plate)
        assert long_plate.equals(migrated_plate)
        assert retry_data == long_package.data == long_package_path.read_bytes()
        expectations["long_white_retry"] = {
            "width": long_plate.width,
            "height": long_plate.height,
            "interval": 8,
            "legacy_sha256": sha256_bytes(long_legacy),
            "canonical_bpl2_sha256": sha256_bytes(long_package.data),
            "retry_bpl2_sha256": sha256_bytes(retry_data),
            "retry_byte_identical": retry_data == long_package.data,
            "independent_decode_matches": True,
            "migrated_decode_matches": True,
            "confirmed_rows": list(range(long_plate.height)),
        }

    # Scenario 3: damaged EDGE reference at y=10 inside segment y=8..15, K=8.
    # CRC failure stops the chain; y11..15 propagate; authentic y=16 recovers.
    damaged_plate = samples.horizontal_stripes(32, 32)
    damaged_legacy = encode_plate(
        damaged_plate, EncodeOptions(mode="edge", restart_interval=0)
    ).data
    damaged_package = migrate_bpl1_bytes(damaged_legacy, interval=8)
    write_artifact(
        "damaged_reference_legacy.bpl", damaged_legacy, artifacts
    )
    write_artifact(
        "damaged_reference.bpl2", damaged_package.data, artifacts
    )
    damaged_corrupt, damaged_info = inject_migration_fault(
        damaged_package,
        row=10,
        kind="bitflip",
        bits=1,
        seed=7,
    )
    write_artifact(
        "damaged_reference_bitflip.bpl", damaged_corrupt, artifacts
    )
    damaged_report = recover_migration_stream(
        damaged_corrupt,
        damaged_package.manifest,
        expected_plate=damaged_plate,
        fault=damaged_info,
        scenario="damaged_edge_reference",
    )
    assert damaged_report.error_start == 10
    assert damaged_report.error_end == 15
    assert damaged_report.recovered_at == 16
    assert damaged_report.statuses[10] == "crc_fail"
    assert damaged_report.statuses[11:16] == ["propagated"] * 5
    assert damaged_report.statuses[16] == "recovered"
    assert not damaged_report.issues
    expectations["damaged_edge_reference"] = recovery_snapshot(damaged_report)

    # Cross-file transplant pair: identical y=1 EDGE payload, different y=0
    # reference identities.  The transplanted source block is diagnosed as a
    # wrong reference; y=2 RLE restart remains independently verified.
    source_bpl, target_bpl, transplanted_bpl, cross_report = (
        build_cross_reference_pair()
    )
    write_artifact("cross_ref_white_source.bpl", source_bpl, artifacts)
    write_artifact("cross_ref_black_target.bpl", target_bpl, artifacts)
    write_artifact("cross_ref_transplanted.bpl", transplanted_bpl, artifacts)

    source_bpl2 = migrate_bpl1_bytes(source_bpl, interval=2)
    target_bpl2 = migrate_bpl1_bytes(target_bpl, interval=2)
    write_artifact("cross_ref_white_source.bpl2", source_bpl2.data, artifacts)
    write_artifact("cross_ref_black_target.bpl2", target_bpl2.data, artifacts)
    assert cross_report.wrong_reference is True
    assert cross_report.strict_error_type == "PixelCRCError"
    assert cross_report.diff_vs_source_origin == 16
    assert cross_report.next_restart_y == 2
    assert cross_report.subsequent_verified_rows == [2]
    assert cross_report.statuses == ["ok", "wrong_reference", "recovered"]
    expectations["cross_reference_transplant"] = cross_report.to_dict()

    manifest = {
        "schema": "bpl2-migration-fixture-manifest/v1",
        "generated_by": "scripts/build_migration_fixtures.py",
        "deterministic": True,
        "fixture_directory": str(FIXTURE_DIR.relative_to(ROOT)),
        "artifacts": artifacts,
        "expected": expectations,
    }
    write_json_artifact("migration_fixtures.json", manifest, artifacts)
    print(f"wrote {len(artifacts)} migration fixture artifacts to {FIXTURE_DIR}")
    for artifact in artifacts:
        print(f"  {artifact['name']}: {artifact['size_bytes']} B {artifact['sha256'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
