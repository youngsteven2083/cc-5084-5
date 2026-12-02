"""End-to-end tests for the plateweb HTTP layer.

The server is started on an ephemeral port in a daemon thread; tests exercise
the real JSON contract consumed by plateweb/static/app.js, including the
analyze + corruption path and error mapping.
"""

from __future__ import annotations

import base64
import json
import threading
import unittest
import urllib.error
import urllib.request

from plateweb import create_server
from platecodec import decode_bytes


class WebApiTest(unittest.TestCase):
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

    def _get(self, path: str) -> tuple[int, bytes, dict]:
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read()
                return resp.status, body, dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def _post_json(self, path: str, payload: dict) -> tuple[int, dict]:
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

    def test_index_and_static_assets_served(self) -> None:
        status, html, _ = self._get("/")
        self.assertEqual(status, 200)
        text = html.decode("utf-8")
        self.assertIn("BPL1", text)
        self.assertIn("/static/app.js", text)
        self.assertIn("plateCanvas", text)

        status, js, headers = self._get("/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers.get("Content-Type", ""))
        self.assertIn("/api/analyze", js.decode("utf-8"))

        status, css, _ = self._get("/static/styles.css")
        self.assertEqual(status, 200)
        self.assertIn("plateCanvas", css.decode("utf-8"))

    def test_samples_endpoint(self) -> None:
        status, body, _ = self._get("/api/samples")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        ids = {s["id"] for s in data["samples"]}
        for expected in ("lineart", "scanned", "random", "white", "black", "alternating"):
            self.assertIn(expected, ids)

        status, body, _ = self._get("/api/sample/white?seed=3")
        self.assertEqual(status, 200)
        sample = json.loads(body)["sample"]
        self.assertEqual((sample["width"], sample["height"]), (320, 240))
        packed = base64.b64decode(sample["packed_b64"])
        self.assertEqual(len(packed), (320 // 8) * 240)
        self.assertEqual(packed, b"\x00" * len(packed))

    def test_analyze_sample_roundtrip_contract(self) -> None:
        payload = {
            "source": {"kind": "sample", "id": "lineart", "seed": 7},
            "mode": "edge_restart",
            "interval": 8,
        }
        status, data = self._post_json("/api/analyze", payload)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        plate = data["plate"]
        self.assertEqual((plate["width"], plate["height"]), (320, 240))

        primary = data["primary"]
        self.assertEqual(primary["mode"], "edge_restart")
        self.assertEqual(primary["total_diff"], 0)
        self.assertEqual(len(primary["rows"]), 240)
        self.assertIn("encoded_b64", primary)
        self.assertEqual(len(data["variants"]), 5)
        for v in data["variants"]:
            self.assertEqual(v["total_diff"], 0, v["mode"])

        # The BPL stream handed to the browser must independently decode.
        stream = base64.b64decode(primary["encoded_b64"])
        decoded = decode_bytes(stream)
        original_packed = base64.b64decode(plate["packed_b64"])
        self.assertEqual(decoded.packed(), original_packed)

    def test_analyze_bits_source_and_corruption_isolate(self) -> None:
        w, h = 64, 16
        packed = bytes([0b10101010] * ((w + 7) // 8)) * h
        payload = {
            "source": {
                "kind": "bits", "width": w, "height": h,
                "packed_b64": base64.b64encode(packed).decode("ascii"),
            },
            "mode": "edge_restart",
            "interval": 4,
            "corruption": {
                "row": 8, "kind": "bitflip", "bits": 1,
                "seed": 42, "policy": "isolate",
            },
        }
        status, data = self._post_json("/api/analyze", payload)
        self.assertEqual(status, 200, data)
        report = data["corruption"]
        self.assertIsNotNone(report)
        self.assertEqual(len(report["statuses"]), h)
        self.assertLessEqual(report["span_rows"], 4)
        self.assertIsNotNone(report["render_packed_b64"])
        # isolate with K=4: row 8 fault, next restart at row 12 bounds span
        self.assertEqual(report["recovered_at"], 12)

    def test_analyze_corruption_delay_policy(self) -> None:
        payload = {
            "source": {"kind": "sample", "id": "checker", "seed": 1},
            "mode": "edge",
            "interval": 8,
            "corruption": {
                "row": 120, "kind": "bitflip", "bits": 1,
                "seed": 123, "policy": "delay",
            },
        }
        status, data = self._post_json("/api/analyze", payload)
        self.assertEqual(status, 200, data)
        report = data["corruption"]
        self.assertEqual(report["policy"], "delay")
        self.assertTrue(report["recovered_at"] is not None)

    def test_bad_source_returns_400_envelope(self) -> None:
        status, data = self._post_json(
            "/api/analyze", {"source": {"kind": "sample", "id": "does-not-exist"}}
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("error", data)
        self.assertIn("message", data["error"])

        status, data = self._post_json(
            "/api/analyze",
            {"source": {"kind": "bits", "width": 10, "height": 10,
                        "packed_b64": "!!!not-base64!!!"}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

    def test_unknown_route_404(self) -> None:
        status, body, _ = self._get("/api/nope")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body)["ok"])


if __name__ == "__main__":
    unittest.main()
