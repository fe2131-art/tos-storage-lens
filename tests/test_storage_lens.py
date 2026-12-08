import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from storage_lens import (  # noqa: E402
    StorageLens,
    ThreadingTCPHTTPServer,
    ThreadingUnixHTTPServer,
    make_handler,
    valid_tos_auth,
)


class StorageLensTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "shared"
        (self.root / "photos" / "2026").mkdir(parents=True)
        (self.root / "docs").mkdir()
        (self.root / "photos" / "2026" / "a.jpg").write_bytes(b"a" * 100)
        (self.root / "photos" / "b.jpg").write_bytes(b"b" * 50)
        (self.root / "docs" / "note.txt").write_bytes(b"hello")
        self.lens = StorageLens(self.base / "data", configured_roots=[self.root])

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self):
        status, payload = self.lens.start_scan(["root-1"])
        self.assertEqual(status, 202, payload)
        deadline = time.time() + 10
        while time.time() < deadline:
            scan = self.lens.status_payload()["scan"]
            if scan and scan["status"] in {"completed", "failed"}:
                self.assertEqual(scan["status"], "completed", scan)
                return scan
            time.sleep(0.02)
        self.fail("scan did not finish")

    def test_scan_summary_and_growth(self):
        first = self.run_scan()
        status, summary = self.lens.summary_payload("latest")
        self.assertEqual(status, 200)
        self.assertEqual(summary["scan"]["id"], first["id"])
        self.assertEqual(summary["totals"]["bytes"], 155)
        self.assertEqual(summary["totals"]["files"], 3)
        self.assertEqual(summary["largest_files"][0]["bytes"], 100)
        folders = {item["path"]: item for item in summary["folders"]}
        self.assertEqual(folders[str(self.root / "photos")]["bytes"], 150)
        self.assertEqual(folders[str(self.root / "photos" / "2026")]["bytes"], 100)

        (self.root / "photos" / "2026" / "c.jpg").write_bytes(b"c" * 25)
        self.run_scan()
        history = self.lens.history_payload()
        self.assertEqual(len(history["scans"]), 2)
        self.assertIsNotNone(history["compared"])
        growth = {item["path"]: item for item in history["growth"]}
        self.assertEqual(growth[str(self.root / "photos")]["bytes_delta"], 25)
        self.assertEqual(growth[str(self.root / "photos" / "2026")]["bytes_delta"], 25)

    def test_history_survives_reopen(self):
        self.run_scan()
        reopened = StorageLens(self.base / "data", configured_roots=[self.root])
        status, summary = reopened.summary_payload("latest")
        self.assertEqual(status, 200)
        self.assertEqual(summary["totals"]["bytes"], 155)
        self.assertEqual(len(reopened.history_payload()["scans"]), 1)

    def test_symlinks_are_not_followed(self):
        outside = self.base / "outside.bin"
        outside.write_bytes(b"x" * 1000)
        try:
            os.symlink(outside, self.root / "link.bin")
            os.symlink(self.root / "photos", self.root / "photo-link")
        except OSError:
            self.skipTest("symlinks unavailable")
        self.run_scan()
        _, summary = self.lens.summary_payload("latest")
        # Only the link entries themselves are counted, never target bytes.
        self.assertLess(summary["totals"]["bytes"], 1000)
        self.assertEqual(summary["totals"]["dirs"], 3)

    def test_tos_auth_validation(self):
        good = {
            "Cookie": "TMSESSNAME=abc; X-Csrf-Token=token-1;",
            "X-Csrf-Token": "token-1",
        }
        self.assertTrue(valid_tos_auth(good))
        self.assertFalse(valid_tos_auth({"Cookie": good["Cookie"]}))
        self.assertFalse(
            valid_tos_auth(
                {"Cookie": good["Cookie"], "X-Csrf-Token": "different"}
            )
        )
        self.assertFalse(
            valid_tos_auth(
                {
                    "Cookie": "X-Csrf-Token=token-1;",
                    "X-Csrf-Token": "token-1",
                }
            )
        )

    def test_http_api_and_auth_gate(self):
        webui = self.base / "webui"
        webui.mkdir()
        (webui / "index.html").write_text("<h1>Storage Lens</h1>", encoding="utf-8")
        handler = make_handler(self.lens, webui, require_tos_auth=True)
        server = ThreadingTCPHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            base = f"http://127.0.0.1:{port}/v2/proxy/storage-lens-fe2131art"
            with urllib.request.urlopen(base + "/health", timeout=5) as response:
                self.assertEqual(json.load(response)["status"], "ok")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(base + "/roots", timeout=5)
            self.assertEqual(caught.exception.code, 401)

            request = urllib.request.Request(base + "/roots")
            request.add_header(
                "Cookie", "TMSESSNAME=abc; X-Csrf-Token=token-1;"
            )
            request.add_header("X-Csrf-Token", "token-1")
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.load(response)
            self.assertEqual(payload["roots"][0]["id"], "root-1")
            self.assertTrue(payload["roots"][0]["accessible"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()


class UnixSocketTest(unittest.TestCase):
    def test_health_over_unix_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "shared"
            root.mkdir()
            lens = StorageLens(base / "data", configured_roots=[root])
            handler = make_handler(lens, base, require_tos_auth=True)
            socket_path = base / "api.sock"
            server = ThreadingUnixHTTPServer(str(socket_path), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(str(socket_path))
                    client.sendall(
                        b"GET /health HTTP/1.1\r\nHost: tos\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    response = b""
                    while True:
                        chunk = client.recv(4096)
                        if not chunk:
                            break
                        response += chunk
                self.assertIn(b"200 OK", response)
                self.assertIn(b'"status": "ok"', response)
            finally:
                server.shutdown()
                server.server_close()
