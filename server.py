#!/usr/bin/env python3
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import socket
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from logging.handlers import TimedRotatingFileHandler
from threading import Lock
from urllib.parse import urlparse

PORT = int(os.environ.get("PORT", "8765"))
MAX_READINGS = 45000
MAX_LOG_LINES = 1000
DATA_TIMEOUT_SECONDS = 20
REQUEST_TIMEOUT_SECONDS = 5
MAX_BODY_BYTES = 1024 * 1024
state_lock = Lock()
last_data_received = None
readings = deque(maxlen=MAX_READINGS)
modem_logs = deque(maxlen=MAX_LOG_LINES)
DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(DIR, "server_errors.log")
MEASUREMENT_RE = re.compile(r"ts=([0-9]+\.[0-9]+);[ \t]*(-?[0-9]+\.[0-9]{2})[ \t]*;")
BEGIN_RE = re.compile(rb"^@BEGIN@ ([1-9][0-9]{0,9})\n", re.MULTILINE)
WS_LIMIT = 8192
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def setup_logging():
    logger = logging.getLogger("flow_server")
    if logger.handlers:
        return logger
    logger.setLevel(logging.ERROR)
    handler = TimedRotatingFileHandler(
        LOG_FILE, when="midnight", backupCount=0, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    return logger


log = setup_logging()


def parse_line(line):
    match = MEASUREMENT_RE.match(line)
    if not match:
        return None

    # Keep the ESP's UTC timestamp, including milliseconds; never substitute receive time.
    ts = float(match.group(1))
    if not 0 < ts < 253402300800:
        return None

    flow = float(match.group(2))
    return (ts, flow) if math.isfinite(flow) else None


def store_stream_record(data, complete):
    global last_data_received
    raw = data.decode("utf-8", errors="backslashreplace")
    line = raw[:-1] if raw.endswith("\n") else raw
    parsed = parse_line(line) if complete else None
    now = datetime.now(timezone.utc)
    with state_lock:
        modem_logs.append({"ts": int(now.timestamp()), "recv_at": now.isoformat(), "raw": line})
        last_data_received = None if complete and line.split(";", 1)[0] == "status=NO_DATA" else time.monotonic()
        if parsed:
            readings.append({"ts": parsed[0], "flow": parsed[1], "recv_at": now.isoformat()})


def process_packets(data, last_seq):
    # The sketch ends each binary message after a whole packet. Markers at
    # line starts also separate multiple records batched in one message.
    markers = list(BEGIN_RE.finditer(data))
    prefix = data[:markers[0].start()] if markers else data
    if prefix:
        store_stream_record(prefix, False)
    for i, marker in enumerate(markers):
        stop = markers[i + 1].start() if i + 1 < len(markers) else len(data)
        body = data[marker.end():stop]
        seq = int(marker[1])
        valid_seq = last_seq < seq <= 0xffffffff
        store_stream_record(body, valid_seq)
        if valid_seq:
            last_seq = seq  # ACK means processed, including raw-only records.
    return last_seq


class Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT_SECONDS

    def read_body(self):
        global last_data_received
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers:
            self.send_error(400, "Unsupported transfer encoding")
            return None
        if not lengths:
            self.send_error(411)
            return None
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            self.send_error(400, "Invalid Content-Length")
            return None
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY_BYTES)) or int(digits) > MAX_BODY_BYTES:
            self.send_error(413)
            return None

        length = int(digits)
        deadline = time.monotonic() + self.timeout
        data = bytearray()
        try:
            while len(data) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(65536, length - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                with state_lock:
                    last_data_received = time.monotonic()
        except socket.timeout:
            pass  # Keep received bytes for the raw log, even after a timeout.
        finally:
            self.connection.settimeout(self.timeout)
        return data.decode("utf-8", errors="replace"), len(data) == length

    def log_message(self, fmt, *args):
        try:
            if len(args) >= 2 and int(args[1]) >= 400:
                log.error("%s", args[0])
        except (ValueError, TypeError):
            pass

    def do_POST(self):
        try:
            if urlparse(self.path).path != "/api/data":
                self.send_error(404)
                return

            result = self.read_body()
            if result is None:
                return
            body, complete = result
            new_logs = deque(maxlen=MAX_LOG_LINES)
            new_readings = deque(maxlen=MAX_READINGS)
            recv_at = datetime.now(timezone.utc).isoformat()
            recv_ts = int(datetime.now(timezone.utc).timestamp())

            for record in body.splitlines(keepends=True):
                line = record.rstrip("\r\n")
                new_logs.append({"ts": recv_ts, "recv_at": recv_at, "raw": line})
                parsed = parse_line(line) if complete else None
                if not parsed:
                    continue
                ts, flow = parsed
                new_readings.append({"ts": ts, "flow": flow, "recv_at": recv_at})

            with state_lock:
                modem_logs.extend(new_logs)
                readings.extend(new_readings)

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b"OK")
        except (ConnectionError, socket.timeout):
            return
        except Exception:
            log.exception("POST /api/data failed")
            self.send_error(500)

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path == "/api/stream":
                self.stream()
                return

            if path == "/api/status":
                with state_lock:
                    remaining = 0 if last_data_received is None else max(
                        0, DATA_TIMEOUT_SECONDS - (time.monotonic() - last_data_received)
                    )
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "data_on": remaining > 0,
                    "expires_in_ms": int(remaining * 1000),
                }).encode("utf-8"))
                return

            if path in ("/api/readings", "/api/readings/latest", "/api/readings/hour", "/api/logs"):
                with state_lock:
                    if path == "/api/readings/latest":
                        points = list(islice(reversed(readings), 1000))
                        points.reverse()
                        snapshot = {"points": points, "total": len(readings)}
                    else:
                        snapshot = list(modem_logs if path == "/api/logs" else readings)
                if path == "/api/readings/hour":
                    end = time.time()
                    start = end - 3600
                    points = sorted((r for r in snapshot if start < r["ts"] <= end),
                                    key=lambda r: r["ts"])
                    snapshot = {"start": start, "end": end, "points": points, "total": len(snapshot)}
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(json.dumps(snapshot).encode("utf-8"))
                return

            if path in ("/", "/index.html"):
                with open(os.path.join(DIR, "index.html"), "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(404)
        except (ConnectionError, socket.timeout):
            return
        except Exception:
            log.exception("GET %s failed", self.path)
            self.send_error(500)

    def stream(self):
        key = self.headers.get("Sec-WebSocket-Key", "").strip()
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except (ValueError, binascii.Error):
            valid_key = False
        if (not valid_key or self.headers.get("Sec-WebSocket-Version") != "13"
                or self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in [s.strip().lower() for s in self.headers.get("Connection", "").split(",")]):
            self.send_error(400, "WebSocket upgrade required")
            return
        self.close_connection = True
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Connection", "Upgrade")
        self.send_header("Upgrade", "websocket")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(
            hashlib.sha1(key.encode("ascii") + WS_GUID).digest()).decode("ascii"))
        self.end_headers()
        self.connection.settimeout(DATA_TIMEOUT_SECONDS)

        def take(n):
            data = self.rfile.read(n)
            if len(data) != n:
                raise EOFError
            return data

        def reply(op, data):
            self.wfile.write(bytes((0x80 | op, len(data))) + data)

        last_seq, kind = 0, None
        message = bytearray()
        try:
            while True:
                first, second = take(2)
                fin, op, size = first & 128, first & 15, second & 127
                if first & 0x70 or not second & 128 or op not in (0, 1, 2, 8, 9, 10):
                    raise ValueError
                if op >= 8 and (not fin or size > 125):
                    raise ValueError
                if size >= 126:
                    size = int.from_bytes(take(2 if size == 126 else 8), "big")
                if size > WS_LIMIT or (op < 8 and len(message) + size > WS_LIMIT):
                    reply(8, (1009).to_bytes(2, "big"))
                    return
                mask = take(4)
                data = bytes(v ^ mask[i % 4] for i, v in enumerate(take(size)))
                if op == 8:
                    reply(8, (1000).to_bytes(2, "big"))
                    return
                if op == 9:
                    reply(10, data)
                    continue
                if op == 10:
                    continue
                if (op == 0) != (kind is not None):
                    raise ValueError
                if op:
                    kind = op
                message.extend(data)
                if fin:
                    if kind == 2:
                        last_seq = process_packets(message, last_seq)
                    elif message == b"CHECK":
                        reply(1, f"ACK {last_seq}".encode("ascii"))
                    else:
                        raise ValueError
                    message.clear()
                    kind = None
        except (EOFError, ConnectionError, socket.timeout):
            pass
        except ValueError:
            reply(8, (1002).to_bytes(2, "big"))
        finally:
            if kind == 2 and message:
                store_stream_record(message, False)


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ip = local_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Browser:  http://127.0.0.1:{PORT}/")
    print(f"Modem POST http://{ip}:{PORT}/api/data")
    print(f"Errors:   {LOG_FILE}")
    server.serve_forever()


if __name__ == "__main__":
    main()
