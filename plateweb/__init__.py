"""Local web server for the BPL1 compression comparison window.

Run with ``python -m plateweb`` and open the printed URL.  The server is a
thin transport over the platecodec core: every encode/decode/recovery result
is produced by the same Python kernel used by the CLI and tests; the browser
only renders plates and per-row differences.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from platecodec import samples
from platecodec.analysis import analyze_plate
from platecodec.bench import benchmark, render_text_report
from platecodec.migration import (
    MigrationError,
    build_cross_reference_pair,
    decode_segment,
    load_migration_package,
    migration_lab_analysis,
)
from platecodec.plate import Plate

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
SPEC_PATH = ROOT / "SPEC.md"

MAX_DIM = 4096
MAX_PIXELS = 4_000_000

_BENCH_LOCK = threading.Lock()
_BENCH_CACHE: dict | None = None


def plate_from_source(src: dict) -> Plate:
    kind = src.get("kind")
    if kind == "sample":
        sid = src.get("id")
        if sid not in {s["id"] for s in samples.list_samples()}:
            raise ValueError(f"unknown sample id {sid!r}")
        seed = src.get("seed")
        return samples.get_sample(sid, int(seed) if seed is not None else None)
    if kind == "bits":
        try:
            width = int(src["width"])
            height = int(src["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("bits source requires integer width/height") from exc
        if not (1 <= width <= MAX_DIM and 1 <= height <= MAX_DIM):
            raise ValueError(f"dimensions exceed UI limit {MAX_DIM}px")
        if width * height > MAX_PIXELS:
            raise ValueError(f"plate too large: {width}x{height} > {MAX_PIXELS} pixels")
        try:
            packed = base64.b64decode(src["packed_b64"], validate=True)
        except Exception as exc:
            raise ValueError("packed_b64 is not valid base64") from exc
        return Plate.from_packed(width, height, packed)
    raise ValueError(f"unknown source kind {kind!r}")


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


class PlateHandler(BaseHTTPRequestHandler):
    server_version = "BPL1PlateWeb/1.0"

    def log_message(self, fmt: str, *args) -> None:  # quiet by default
        return

    # -- helpers ------------------------------------------------------------

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, data: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_static(self, rel: str) -> None:
        base = STATIC_DIR.resolve()
        target = (base / rel).resolve()
        if base not in target.parents and target != base:
            self._send_json({"ok": False, "error": {"message": "forbidden"}}, 403)
            return
        if not target.is_file():
            self._send_json({"ok": False, "error": {"message": "not found"}}, 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(target.suffix, "application/octet-stream")
        self._send_bytes(target.read_bytes(), ctype)

    def _error(self, exc: Exception, status: int = 400) -> None:
        self._send_json(
            {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}},
            status,
        )

    # -- GET ----------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self._send_static("index.html")
            elif path.startswith("/static/"):
                self._send_static(path[len("/static/"):])
            elif path == "/api/samples":
                self._send_json({"ok": True, "samples": samples.list_samples()})
            elif path.startswith("/api/sample/"):
                sid = path.rsplit("/", 1)[-1]
                seed = query.get("seed", [None])[0]
                plate = samples.get_sample(sid, int(seed) if seed else None)
                self._send_json(
                    {
                        "ok": True,
                        "sample": {
                            "id": sid,
                            "width": plate.width,
                            "height": plate.height,
                            "packed_b64": base64.b64encode(plate.packed()).decode("ascii"),
                        },
                    }
                )
            elif path == "/api/bench":
                refresh = query.get("refresh", ["0"])[0] == "1"
                global _BENCH_CACHE
                with _BENCH_LOCK:
                    if refresh or _BENCH_CACHE is None:
                        _BENCH_CACHE = benchmark()
                    report = _BENCH_CACHE
                self._send_json(
                    {
                        "ok": True,
                        "report": report,
                        "text": render_text_report(report),
                    }
                )
            elif path == "/api/migration/cross-reference":
                source_bpl, target_bpl, transplanted_bpl, report = (
                    build_cross_reference_pair()
                )
                self._send_json({
                    "ok": True,
                    "source_bpl_b64": base64.b64encode(source_bpl).decode("ascii"),
                    "target_bpl_b64": base64.b64encode(target_bpl).decode("ascii"),
                    "transplanted_bpl_b64": base64.b64encode(transplanted_bpl).decode("ascii"),
                    "report": report.to_dict(),
                })
            elif path in ("/SPEC.md", "/spec"):
                if SPEC_PATH.is_file():
                    self._send_bytes(SPEC_PATH.read_bytes(), "text/markdown; charset=utf-8")
                else:
                    self._send_json({"ok": False, "error": {"message": "SPEC.md missing"}}, 404)
            else:
                self._send_json({"ok": False, "error": {"message": f"unknown path {path}"}}, 404)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 500)

    # -- POST ---------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 64 * 1024 * 1024:
                raise ValueError("request body empty or too large")
            raw = self.rfile.read(length)
            req = json.loads(raw.decode("utf-8"))

            if path == "/api/analyze":
                plate = plate_from_source(req.get("source") or {})
                mode = req.get("mode", "auto")
                interval = int(req.get("interval", 8))
                corruption = req.get("corruption")
                result = analyze_plate(plate, mode=mode, interval=interval, corruption=corruption)
                result["ok"] = True
                result["source_label"] = req.get("source_label", "")
                self._send_json(result)
                return

            if path == "/api/migrate":
                plate = plate_from_source(req.get("source") or {})
                interval = int(req.get("interval", 8))
                strategy = str(req.get("strategy", "edge_restart"))
                recovery = req.get("recovery")
                if recovery is not None and not isinstance(recovery, dict):
                    raise ValueError("recovery must be an object")
                result = migration_lab_analysis(
                    plate,
                    interval=interval,
                    strategy=strategy,
                    recovery=recovery,
                )
                result["ok"] = True
                result["source_label"] = req.get("source_label", "")
                self._send_json(result)
                return

            if path == "/api/migration/segment":
                package_b64 = req.get("package_b64")
                if not isinstance(package_b64, str) or not package_b64:
                    raise ValueError("package_b64 is required")
                package = load_migration_package(base64.b64decode(package_b64, validate=True))
                segment = decode_segment(
                    package,
                    segment_id=_optional_int(req.get("segment_id")),
                    anchor_y=_optional_int(req.get("anchor_y")),
                    stop_y=_optional_int(req.get("stop_y")),
                    verify_identity=bool(req.get("verify_identity", True)),
                )
                self._send_json({
                    "ok": True,
                    "segment": segment.to_dict(),
                    "package": {
                        "width": package.width,
                        "height": package.height,
                        "interval": int(package.manifest["anchor_interval"]),
                        "segment_count": int(package.manifest["segment_count"]),
                        "segments": package.manifest["segments"],
                    },
                })
                return

            self._send_json({"ok": False, "error": {"message": f"unknown path {path}"}}, 404)
        except (
            ValueError,
            KeyError,
            json.JSONDecodeError,
            base64.binascii.Error,
            MigrationError,
        ) as exc:
            self._error(exc, 400)
        except Exception as exc:  # noqa: BLE001
            self._error(exc, 500)


def create_server(host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), PlateHandler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse
    import webbrowser

    parser = argparse.ArgumentParser(description="BPL1 binary plate comparison window")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="open a browser on launch")
    args = parser.parse_args(argv)

    server = None
    port = args.port
    for _ in range(20):
        try:
            server = create_server(args.host, port)
            break
        except OSError:
            port += 1
    if server is None:
        print(f"could not bind port {args.port}..{args.port + 19}")
        return 1
    url = f"http://{args.host}:{server.server_address[1]}/"
    print("BPL1 binary plate compression window")
    print(f"  interface: {url}")
    print("  spec:      /SPEC.md")
    print("  press Ctrl+C to stop")
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
