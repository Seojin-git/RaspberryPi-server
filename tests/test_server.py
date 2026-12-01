from io import BytesIO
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
        self.memo_file = Path(self.tmpdir.name) / "memo.json"
        self.cpu_monitor = server.CpuMonitor()
        self.memo_store = server.MemoStore(self.memo_file)
        self.handler_cls = server.create_handler(self.cpu_monitor, self.memo_store)

    def tearDown(self) -> None:
        self.cpu_monitor.stop()
        self.tmpdir.cleanup()

    def _dispatch_raw(self, raw_request: bytes) -> tuple[int, bytes]:
        client_sock, server_sock = socket.socketpair()
        try:
            client_sock.sendall(raw_request)
            client_sock.shutdown(socket.SHUT_WR)
            self.handler_cls(server_sock, ("127.0.0.1", 12345), DummyServer())
            server_sock.close()
            chunks = []
            while True:
                chunk = client_sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_resp = b"".join(chunks)
            header_part, body = raw_resp.split(b"\r\n\r\n", 1)
            status_line = header_part.splitlines()[0].decode("iso-8859-1")
            status_code = int(status_line.split()[1])
            return status_code, body
        finally:
            client_sock.close()
            try:
                server_sock.close()
            except OSError:
                pass

    def _get(self, path: str) -> tuple[int, bytes]:
        req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode("utf-8")
        return self._dispatch_raw(req)

    def _post_json(self, path: str, payload: dict) -> tuple[int, dict]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: localhost\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8") + body
        status, resp_body = self._dispatch_raw(req)
        return status, json.loads(resp_body.decode("utf-8"))

    def test_index_html_served(self) -> None:
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("공유 메모장", body.decode("utf-8"))

    def test_stats_endpoint(self) -> None:
        status, body = self._get("/api/stats")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertIn("hardware", data)
        self.assertIn("cpu", data["hardware"])
        self.assertIn("memory", data["hardware"])
        self.assertIn("disk", data["hardware"])
        self.assertIn("memo", data)

    def test_memo_save_and_50_char_limit(self) -> None:
        exact_50 = "가" * 50
        status, saved = self._post_json("/api/memo", {"text": exact_50})
        self.assertEqual(status, 200)
        self.assertEqual(saved["text"], exact_50)
        self.assertEqual(saved["length"], 50)

        over_50 = "가" * 51
        status_err, err_body = self._post_json("/api/memo", {"text": over_50})
        self.assertEqual(status_err, 400)
        self.assertIn("50자", err_body["error"])

        status_get, memo_raw = self._get("/api/memo")
        self.assertEqual(status_get, 200)
        self.assertEqual(json.loads(memo_raw.decode("utf-8"))["text"], exact_50)


if __name__ == "__main__":
    unittest.main()
