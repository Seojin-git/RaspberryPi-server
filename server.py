#!/usr/bin/env python3
"""RaspberryPi-server: Lightweight home server for hardware monitoring & 50-char memo."""

from __future__ import annotations

import argparse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import unicodedata
from urllib.parse import unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
MEMO_FILE = DATA_DIR / "memo.json"
MAX_MEMO_LENGTH = 50
MAX_REQUEST_BYTES = 4096

BIDI_CONTROL_CHARS = frozenset(
    {
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
    }
)

CSP_POLICY = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def sanitize_log_text(text: str) -> str:
    """Escape ASCII/C1 control characters to prevent log/terminal escape injection."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or (0x7F <= code <= 0x9F):
            out.append(f"\\x{code:02x}")
        else:
            out.append(ch)
    return "".join(out)


def contains_forbidden_chars(text: str) -> bool:
    """Return True if text contains disallowed control, surrogate, or BiDi spoofing characters."""
    for ch in text:
        if ch in BIDI_CONTROL_CHARS:
            return True
        if ch in ("\n", "\t"):
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cs"):
            return True
    return False


class CpuMonitor:
    """Samples CPU usage in the background on Linux (/proc/stat) with non-Linux fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cpu_percent: float = 0.0
        self._stop_event = threading.Event()
        self._is_linux = Path("/proc/stat").exists()
        if self._is_linux:
            self._prev_idle, self._prev_total = self._read_proc_stat()
            self._thread = threading.Thread(target=self._sample_loop, daemon=True)
            self._thread.start()

    @staticmethod
    def _read_proc_stat() -> tuple[int, int]:
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                first_line = f.readline()
            parts = [int(x) for x in first_line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            return idle, total
        except OSError:
            return 0, 0

    def _sample_loop(self) -> None:
        while not self._stop_event.wait(1.0):
            idle, total = self._read_proc_stat()
            delta_total = total - self._prev_total
            delta_idle = idle - self._prev_idle
            self._prev_idle, self._prev_total = idle, total
            if delta_total > 0:
                usage = max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0))
                with self._lock:
                    self._cpu_percent = round(usage, 1)

    def get_cpu_percent(self) -> float:
        if self._is_linux:
            with self._lock:
                return self._cpu_percent
        # Fallback for macOS / development environments
        try:
            load1, _, _ = os.getloadavg()
            cores = os.cpu_count() or 1
            return round(min(100.0, (load1 / cores) * 100.0), 1)
        except OSError:
            return 0.0

    def stop(self) -> None:
        self._stop_event.set()


class MemoStore:
    """Thread-safe persistent storage for a single <= 50-character memo."""

    def __init__(self, file_path: Path = MEMO_FILE) -> None:
        self._file_path = file_path
        self._lock = threading.Lock()
        self._ensure_data_dir()

    def _ensure_data_dir(self) -> None:
        self._file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self) -> dict[str, Any]:
        with self._lock:
            return self._read_unlocked()

    def set(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ValueError("메모 텍스트 형식이 올바르지 않습니다.")
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if contains_forbidden_chars(normalized):
            raise ValueError("메모에 허용되지 않는 제어 문자가 포함되어 있습니다.")
        if len(normalized) > MAX_MEMO_LENGTH:
            raise ValueError(f"메모는 {MAX_MEMO_LENGTH}자 이내로만 입력할 수 있습니다. (현재 {len(normalized)}자)")

        payload = {
            "text": normalized,
            "length": len(normalized),
            "max_length": MAX_MEMO_LENGTH,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S") if normalized else None,
        }
        with self._lock:
            self._ensure_data_dir()
            tmp_path = self._file_path.with_suffix(".tmp")
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self._file_path)
        return payload

    def _read_unlocked(self) -> dict[str, Any]:
        if self._file_path.exists():
            try:
                with open(self._file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                text = str(data.get("text", ""))[:MAX_MEMO_LENGTH]
                return {
                    "text": text,
                    "length": len(text),
                    "max_length": MAX_MEMO_LENGTH,
                    "updated_at": data.get("updated_at"),
                }
            except (OSError, json.JSONDecodeError):
                pass
        return {
            "text": "",
            "length": 0,
            "max_length": MAX_MEMO_LENGTH,
            "updated_at": None,
        }


def read_cpu_temp() -> float | None:
    """Read Raspberry Pi / Linux thermal zone temperature in Celsius."""
    thermal_path = Path("/sys/class/thermal/thermal_zone0/temp")
    if thermal_path.exists():
        try:
            raw = thermal_path.read_text(encoding="utf-8").strip()
            return round(int(raw) / 1000.0, 1)
        except (OSError, ValueError):
            pass

    vcgencmd = shutil.which("vcgencmd")
    if vcgencmd:
        try:
            out = subprocess.check_output([vcgencmd, "measure_temp"], text=True, timeout=1.5).strip()
            if "temp=" in out:
                val = out.split("temp=", 1)[1].split("'", 1)[0]
                return round(float(val), 1)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def read_memory_stats() -> dict[str, Any]:
    """Read system RAM usage from /proc/meminfo with macOS fallback."""
    meminfo_path = Path("/proc/meminfo")
    if meminfo_path.exists():
        info: dict[str, int] = {}
        try:
            with open(meminfo_path, "r", encoding="utf-8") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if parts and parts[0].isdigit():
                        info[key] = int(parts[0]) * 1024  # kB -> bytes
            total = info.get("MemTotal", 0)
            available = info.get("MemAvailable", info.get("MemFree", 0))
            used = max(0, total - available)
            percent = round((used / total) * 100.0, 1) if total > 0 else 0.0
            return {
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": available,
                "percent": percent,
            }
        except OSError:
            pass

    # Fallback for macOS local development
    if sys.platform == "darwin":
        try:
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=1.5).strip())
            vm_out = subprocess.check_output(["vm_stat"], text=True, timeout=1.5)
            page_size = 16384
            for line in vm_out.splitlines():
                if "page size of" in line:
                    for token in line.split():
                        if token.isdigit():
                            page_size = int(token)
                            break
            pages: dict[str, int] = {}
            for line in vm_out.splitlines()[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    v_clean = v.strip().rstrip(".")
                    if v_clean.isdigit():
                        pages[k.strip()] = int(v_clean)
            free_like = (
                pages.get("Pages free", 0) + pages.get("Pages inactive", 0) + pages.get("Pages speculative", 0)
            ) * page_size
            available = min(total, free_like)
            used = max(0, total - available)
            percent = round((used / total) * 100.0, 1) if total > 0 else 0.0
            return {
                "total_bytes": total,
                "used_bytes": used,
                "available_bytes": available,
                "percent": percent,
            }
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    return {"total_bytes": 0, "used_bytes": 0, "available_bytes": 0, "percent": 0.0}


def read_disk_stats(path: str = "/") -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    percent = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "percent": percent,
    }


def read_uptime_seconds() -> int | None:
    uptime_path = Path("/proc/uptime")
    if uptime_path.exists():
        try:
            raw = uptime_path.read_text(encoding="utf-8").split()[0]
            return int(float(raw))
        except (OSError, ValueError, IndexError):
            pass
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True, timeout=1.5)
            if "sec =" in out:
                sec_str = out.split("sec =", 1)[1].split(",", 1)[0].strip()
                return max(0, int(time.time()) - int(sec_str))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def read_device_model() -> str:
    model_path = Path("/proc/device-tree/model")
    if model_path.exists():
        try:
            return model_path.read_bytes().rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
        except OSError:
            pass
    return f"{platform.system()} ({platform.machine()})"


def collect_hardware_stats(cpu_monitor: CpuMonitor) -> dict[str, Any]:
    try:
        load1, load5, load15 = os.getloadavg()
        load_avg = [round(load1, 2), round(load5, 2), round(load15, 2)]
    except OSError:
        load_avg = [0.0, 0.0, 0.0]

    return {
        "hostname": socket.gethostname(),
        "model": read_device_model(),
        "uptime_seconds": read_uptime_seconds(),
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cpu": {
            "percent": cpu_monitor.get_cpu_percent(),
            "cores": os.cpu_count() or 1,
            "load_avg": load_avg,
            "temperature_c": read_cpu_temp(),
        },
        "memory": read_memory_stats(),
        "disk": read_disk_stats("/"),
    }


def create_handler(
    cpu_monitor: CpuMonitor,
    memo_store: MemoStore,
    static_dir: Path = STATIC_DIR,
) -> type[BaseHTTPRequestHandler]:
    static_root = static_dir.resolve()

    class HomeServerHandler(BaseHTTPRequestHandler):
        # Socket timeout (seconds) to mitigate Slowloris / hanging connections
        timeout = 5

        def log_message(self, fmt: str, *args: Any) -> None:
            safe_msg = sanitize_log_text(fmt % args)
            safe_addr = sanitize_log_text(self.address_string())
            sys.stdout.write(f"[{self.log_date_time_string()}] {safe_addr} {safe_msg}\n")
            sys.stdout.flush()

        def _send_security_headers(self) -> None:
            self.send_header("Content-Security-Policy", CSP_POLICY)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")

        def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _serve_file(self, file_path: Path) -> None:
            try:
                resolved = file_path.resolve()
                if not resolved.is_relative_to(static_root) or not resolved.is_file():
                    self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                    return
                content = resolved.read_bytes()
                mime_type, _ = mimetypes.guess_type(str(resolved))
                content_type = mime_type or "application/octet-stream"
                if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
                    content_type += "; charset=utf-8"
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(content)
            except OSError:
                self._send_json({"error": "Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def _validate_csrf(self) -> tuple[bool, HTTPStatus, str]:
            content_type = self.headers.get("Content-Type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                return False, HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type은 application/json이어야 합니다."

            sec_fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
            if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
                return False, HTTPStatus.FORBIDDEN, "교차 출처(Cross-Site) 요청은 허용되지 않습니다."

            origin = self.headers.get("Origin", "").strip()
            if origin:
                parsed_origin = urlparse(origin)
                host = self.headers.get("Host", "").strip().lower()
                if not parsed_origin.netloc or not host or parsed_origin.netloc.lower() != host:
                    return False, HTTPStatus.FORBIDDEN, "유효하지 않은 Origin 요청입니다."

            return True, HTTPStatus.OK, ""

        def do_GET(self) -> None:
            raw_path = self.path.split("?", 1)[0]
            path = unquote(raw_path)
            if "\x00" in path:
                self._send_json({"error": "Bad request"}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/stats":
                self._send_json(
                    {
                        "hardware": collect_hardware_stats(cpu_monitor),
                        "memo": memo_store.get(),
                    }
                )
                return
            if path == "/api/memo":
                self._send_json(memo_store.get())
                return
            if path in ("/", "/index.html"):
                self._serve_file(static_root / "index.html")
                return
            if path.startswith("/static/"):
                rel_path = path[len("/static/") :]
                self._serve_file(static_root / rel_path)
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            raw_path = self.path.split("?", 1)[0]
            path = unquote(raw_path)
            if path != "/api/memo":
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                return

            ok, err_status, err_msg = self._validate_csrf()
            if not ok:
                self._send_json({"error": err_msg}, err_status)
                return

            if self.headers.get("Transfer-Encoding"):
                self._send_json({"error": "Content-Length 헤더가 필요합니다."}, HTTPStatus.LENGTH_REQUIRED)
                return

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_json({"error": "Content-Length 헤더가 필요합니다."}, HTTPStatus.LENGTH_REQUIRED)
                return

            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_json({"error": "유효하지 않은 Content-Length입니다."}, HTTPStatus.BAD_REQUEST)
                return

            if content_length < 0:
                self._send_json({"error": "유효하지 않은 Content-Length입니다."}, HTTPStatus.BAD_REQUEST)
                return

            if content_length > MAX_REQUEST_BYTES:
                self._send_json({"error": "요청 크기가 너무 큽니다."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return

            try:
                raw_body = self.rfile.read(content_length) if content_length > 0 else b""
            except (TimeoutError, OSError):
                self._send_json({"error": "요청 본문 읽기 시간이 초과되었습니다."}, HTTPStatus.REQUEST_TIMEOUT)
                return

            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "유효하지 않은 JSON 요청입니다."}, HTTPStatus.BAD_REQUEST)
                return

            if not isinstance(body, dict) or "text" not in body:
                self._send_json({"error": "'text' 필드가 필요합니다."}, HTTPStatus.BAD_REQUEST)
                return

            try:
                saved = memo_store.set(body["text"])
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self._send_json(saved, HTTPStatus.OK)

    return HomeServerHandler


def build_server(host: str, port: int, memo_path: Path = MEMO_FILE) -> tuple[ThreadingHTTPServer, CpuMonitor]:
    cpu_monitor = CpuMonitor()
    memo_store = MemoStore(memo_path)
    handler = create_handler(cpu_monitor, memo_store)
    server = ThreadingHTTPServer((host, port), handler)
    return server, cpu_monitor


def main() -> None:
    default_port = int(os.environ.get("PORT", "8080"))
    parser = argparse.ArgumentParser(description="Raspberry Pi Home Server")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"), help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=default_port, help=f"Bind port (default: {default_port})")
    args = parser.parse_args()

    server, cpu_monitor = build_server(args.host, args.port)

    def shutdown_handler(signum: int, _frame: Any) -> None:
        print(f"\nReceived signal {signum}, shutting down server...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    print(f"RaspberryPi-server listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    finally:
        cpu_monitor.stop()
        server.server_close()


if __name__ == "__main__":
    main()
