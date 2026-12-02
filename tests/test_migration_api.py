"""HTTP API tests for BPL2 migration, segment preview and transplant diagnosis."""

from __future__ import annotations

import base64
import json
import threading
import unittest
import urllib.error
import urllib.request

from plateweb import create_server


class MigrationApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _get(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_migrate_narrow_fixture_recovery_and_arbitrary_anchor_segment(self):
        width, height = 8, 12
        packed = bytes([0x55]) * height
        payload = {
            "source": {
                "kind": "bits",
                "width": width,
                "height": height,
                "packed_b64": base64.b64encode(packed).decode("ascii"),
            },
            "interval": 4,
            "strategy": "edge_restart",
            "recovery": {
                "row": 7,
                "kind": "local_truncate",
                "cut_fraction": 0.5,
                "scenario": "narrow_tail_group",
            },
        }
        status, data = self._post("/api/migrate", payload)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertTrue(data["validation"]["ok"], data["validation"])
        self.assertEqual(data["plate"]["width"], width)
        self.assertEqual(
            base64.b64decode(data["plate"]["packed_b64"]), packed
        )

        recovery = data["recovery"]
        self.assertEqual((recovery["error_start"], recovery["error_end"],
                          recovery["recovered_at"]), (7, 7, 8))
        self.assertEqual(recovery["statuses"][7], "truncated")
        self.assertEqual(recovery["statuses"][8], "recovered")
        self.assertIn(8, recovery["anchors_available"])
        self.assertEqual(recovery["issues"], [])

        package_b64 = data["package"]["package_b64"]
        segment_status, segment_data = self._post(
            "/api/migration/segment",
            {"package_b64": package_b64, "anchor_y": 8},
        )
        self.assertEqual(segment_status, 200, segment_data)
        self.assertTrue(segment_data["ok"])
        segment = segment_data["segment"]
        self.assertEqual(segment["anchor_y"], 8)
        self.assertEqual([r["y"] for r in segment["rows"]], [8, 9, 10, 11])
        self.assertTrue(all(r["identity_ok"] for r in segment["rows"]))
        rendered = base64.b64decode(segment["render_packed_b64"])
        self.assertEqual(len(rendered), (width // 8) * height)
        for y in range(8, 12):
            self.assertEqual(rendered[y], 0x55)

        stop_status, stop_data = self._post(
            "/api/migration/segment",
            {"package_b64": package_b64, "segment_id": 2, "stop_y": 9},
        )
        self.assertEqual(stop_status, 200, stop_data)
        self.assertEqual(
            [r["y"] for r in stop_data["segment"]["rows"]], [8, 9]
        )

    def test_migration_segment_rejects_bad_package(self):
        status, data = self._post(
            "/api/migration/segment",
            {"package_b64": base64.b64encode(b"BPL2-not-a-package").decode("ascii")},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("error", data)

    def test_cross_reference_endpoint_returns_pair_and_diagnosis(self):
        status, data = self._get("/api/migration/cross-reference")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        report = data["report"]
        self.assertTrue(report["wrong_reference"])
        self.assertEqual(report["strict_error_type"], "PixelCRCError")
        self.assertEqual(report["diff_vs_source_origin"], 16)
        self.assertEqual(report["next_restart_y"], 2)
        self.assertEqual(report["subsequent_verified_rows"], [2])
        self.assertEqual(report["statuses"], ["ok", "wrong_reference", "recovered"])

        source = base64.b64decode(data["source_bpl_b64"])
        target = base64.b64decode(data["target_bpl_b64"])
        transplanted = base64.b64decode(data["transplanted_bpl_b64"])
        self.assertTrue(source.startswith(b"BPL1"))
        self.assertTrue(target.startswith(b"BPL1"))
        self.assertTrue(transplanted.startswith(b"BPL1"))
        self.assertEqual(len(source), len(target), len(transplanted))
        rendered = base64.b64decode(report["render_packed_b64"])
        self.assertEqual(len(rendered), 2 * 3)

    def test_migrate_rejects_unknown_sample(self):
        status, data = self._post(
            "/api/migrate",
            {"source": {"kind": "sample", "id": "missing-migration-sample"}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main()
