import json
from pathlib import Path
import socket
import tempfile
import unittest

import server


class DummyServer:
    server_name = "localhost"
    server_port = 8080


class HomeServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.memo_file = Path(self.tmpdir.name) / "data" / "memo.json"
        self.cpu_monitor = server.CpuMonitor()
        self.memo_store = server.MemoStore(self.memo_file)
        self.handler_cls = server.create_handler(self.cpu_monitor, self.memo_store)

    def tearDown(self) -> None:
        self.cpu_monitor.stop()
        self.tmpdir.cleanup()

    def _dispatch_raw(self, raw_request: bytes, handler_cls=None) -> tuple[int, dict[str, str], bytes]:
        cls = handler_cls or self.handler_cls
        client_sock, server_sock = socket.socketpair()
        try:
            client_sock.sendall(raw_request)
            client_sock.shutdown(socket.SHUT_WR)
            cls(server_sock, ("127.0.0.1", 12345), DummyServer())
            server_sock.close()
            chunks = []
            while True:
                chunk = client_sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_resp = b"".join(chunks)
            header_part, body = raw_resp.split(b"\r\n\r\n", 1)
            lines = header_part.decode("iso-8859-1").split("\r\n")
            status_code = int(lines[0].split()[1])
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            return status_code, headers, body
        finally:
            client_sock.close()
            try:
                server_sock.close()
            except OSError:
                pass

    def _get(self, path: str, handler_cls=None) -> tuple[int, dict[str, str], bytes]:
        req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode("utf-8")
        return self._dispatch_raw(req, handler_cls=handler_cls)

    def _post_json(
        self,
        path: str,
        payload: dict,
        extra_headers: dict[str, str] | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, dict[str, str], dict]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {
            "Host": "localhost",
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Connection": "close",
        }
        if extra_headers:
            hdrs.update(extra_headers)
        header_str = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
        req = f"POST {path} HTTP/1.1\r\n{header_str}\r\n".encode("utf-8") + body
        status, resp_headers, resp_body = self._dispatch_raw(req)
        return status, resp_headers, json.loads(resp_body.decode("utf-8"))

    def test_index_html_and_security_headers(self) -> None:
        status, headers, body = self._get("/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("공유 메모장", html)
        self.assertNotIn("style=", html)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertIn("default-src 'none'", headers.get("content-security-policy", ""))
        self.assertEqual(self.handler_cls.timeout, 5)

    def test_stats_endpoint(self) -> None:
        status, headers, body = self._get("/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        data = json.loads(body.decode("utf-8"))
        self.assertIn("hardware", data)
        self.assertIn("cpu", data["hardware"])
        self.assertIn("memory", data["hardware"])
        self.assertIn("disk", data["hardware"])
        self.assertIn("memo", data)

    def test_memo_save_and_50_char_limit(self) -> None:
        exact_50 = "가" * 50
        status, _, saved = self._post_json("/api/memo", {"text": exact_50})
        self.assertEqual(status, 200)
        self.assertEqual(saved["text"], exact_50)
        self.assertEqual(saved["length"], 50)

        over_50 = "가" * 51
        status_err, _, err_body = self._post_json("/api/memo", {"text": over_50})
        self.assertEqual(status_err, 400)
        self.assertIn("50자", err_body["error"])

        status_get, _, memo_raw = self._get("/api/memo")
        self.assertEqual(status_get, 200)
        self.assertEqual(json.loads(memo_raw.decode("utf-8"))["text"], exact_50)

    def test_csrf_protection(self) -> None:
        # Wrong Content-Type rejected with 415
        status_ct, _, _ = self._post_json(
            "/api/memo",
            {"text": "hello"},
            content_type="text/plain",
        )
        self.assertEqual(status_ct, 415)

        # Cross-site Sec-Fetch-Site rejected with 403
        status_sfs, _, _ = self._post_json(
            "/api/memo",
            {"text": "hello"},
            extra_headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status_sfs, 403)

        # Mismatched Origin rejected with 403
        status_origin, _, _ = self._post_json(
            "/api/memo",
            {"text": "hello"},
            extra_headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status_origin, 403)

        # Same-origin browser headers accepted with 200
        status_ok, _, saved = self._post_json(
            "/api/memo",
            {"text": "정상 메모"},
            extra_headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status_ok, 200)
        self.assertEqual(saved["text"], "정상 메모")

    def test_path_traversal_and_sibling_prefix_blocked(self) -> None:
        status1, _, _ = self._get("/static/../server.py")
        self.assertEqual(status1, 404)

        status2, _, _ = self._get("/static/%2e%2e/server.py")
        self.assertEqual(status2, 404)

        # Verify sibling directory with shared prefix ('static_backup') cannot be read
        base = Path(self.tmpdir.name)
        custom_static = base / "static"
        sibling_dir = base / "static_backup"
        custom_static.mkdir()
        sibling_dir.mkdir()
        (custom_static / "index.html").write_text("ok", encoding="utf-8")
        (sibling_dir / "secret.txt").write_text("secret", encoding="utf-8")

        custom_handler = server.create_handler(self.cpu_monitor, self.memo_store, static_dir=custom_static)
        status_sib, _, _ = self._get("/static/../static_backup/secret.txt", handler_cls=custom_handler)
        self.assertEqual(status_sib, 404)

    def test_control_characters_and_log_sanitization(self) -> None:
        for bad_text in ("안녕\x00하세요", "색상\x1b[31m변조", "방향\u202e조작"):
            status, _, err = self._post_json("/api/memo", {"text": bad_text})
            self.assertEqual(status, 400)
            self.assertIn("제어 문자", err["error"])

        escaped = server.sanitize_log_text("GET /\x1b[31m\nFAKE HTTP/1.1")
        self.assertNotIn("\x1b", escaped)
        self.assertNotIn("\n", escaped)
        self.assertIn("\\x1b", escaped)
        self.assertIn("\\x0a", escaped)

    def test_missing_or_negative_content_length_rejected(self) -> None:
        raw_missing = (
            b"POST /api/memo HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            b"Connection: close\r\n\r\n"
        )
        status_missing, _, _ = self._dispatch_raw(raw_missing)
        self.assertEqual(status_missing, 411)

        raw_neg = (
            b"POST /api/memo HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: -10\r\n"
            b"Connection: close\r\n\r\n"
        )
        status_neg, _, _ = self._dispatch_raw(raw_neg)
        self.assertEqual(status_neg, 400)


if __name__ == "__main__":
    unittest.main()
