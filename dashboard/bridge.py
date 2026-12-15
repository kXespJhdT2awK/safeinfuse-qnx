#!/usr/bin/env python3
"""SafeInfuse dashboard bridge (stdlib only).

QNX telemd (TCP, newline-delimited JSON; QEMU forwards host 7001 -> guest 7000)  <-->  this bridge  <-->  browser
  - serves index.html (and any static file in this folder) on http://127.0.0.1:8080
  - GET  /events : Server-Sent Events, one `data:` per line received from QNX
  - POST /cmd    : body = command text, forwarded to QNX as one line
  - GET  /status : JSON connection status

Usage: python3 bridge.py [--qnx-host 127.0.0.1] [--qnx-port 7001] [--http-port 8080]
"""
import argparse
import json
import mimetypes
import os
import queue
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))


class Hub:
    """Fan-out of lines to all SSE subscribers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.subs = set()

    def subscribe(self):
        q = queue.Queue(maxsize=2000)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, line):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(line)
            except queue.Full:
                # slow client: drop oldest
                try:
                    q.get_nowait()
                    q.put_nowait(line)
                except Exception:
                    pass


class QnxLink:
    """TCP client to telemd with auto-reconnect every 1 s."""

    def __init__(self, host, port, hub):
        self.host, self.port, self.hub = host, port, hub
        self.sock = None
        self.send_lock = threading.Lock()
        self.connected = False
        self.last_error = ""
        self.lines_rx = 0

    def status_line(self):
        return json.dumps({
            "type": "bridge",
            "connected": self.connected,
            "target": f"{self.host}:{self.port}",
            "error": self.last_error,
            "lines_rx": self.lines_rx,
        })

    def _set_connected(self, value, err=""):
        changed = value != self.connected or err != self.last_error
        self.connected, self.last_error = value, err
        if changed:
            self.hub.publish(self.status_line())
            print(f"[bridge] {'connected to' if value else 'disconnected from'} "
                  f"{self.host}:{self.port} {err}", file=sys.stderr, flush=True)

    def run(self):
        while True:
            try:
                s = socket.create_connection((self.host, self.port), timeout=1.0)
                # telemd streams at ~20 Hz; silence means a dead/wrong peer
                # (e.g. macOS AirPlay Receiver also listens on *:7000).
                s.settimeout(3.0)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with self.send_lock:
                    self.sock = s
                buf = b""
                while True:
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        raise ConnectionError("no data for 3 s (wrong service on this port?)")
                    if not chunk:
                        raise ConnectionError("closed by peer")
                    if not self.connected:  # only "connected" once data flows
                        self._set_connected(True)
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.decode("utf-8", "replace").strip()
                        if line:
                            self.lines_rx += 1
                            self.hub.publish(line)
            except Exception as e:  # noqa: BLE001
                with self.send_lock:
                    if self.sock is not None:
                        try:
                            self.sock.close()
                        except Exception:
                            pass
                    self.sock = None
                self._set_connected(False, str(e) or e.__class__.__name__)
                time.sleep(1.0)

    def send(self, cmd):
        with self.send_lock:
            if self.sock is None:
                return False, "not connected to QNX"
            try:
                self.sock.sendall((cmd + "\n").encode())
                return True, "sent"
            except Exception as e:  # noqa: BLE001
                return False, str(e)


ALLOWED_CMDS = ("start", "stop", "ack", "fault", "load")


def make_handler(hub, link):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quieter
            if not self.path.startswith("/events"):
                sys.stderr.write("[http] " + (fmt % args) + "\n")

        def _send(self, code, body, ctype="text/plain; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/events":
                return self._events()
            if path == "/status":
                return self._send(200, link.status_line(), "application/json")
            if path == "/":
                path = "/index.html"
            fname = os.path.normpath(os.path.join(HERE, path.lstrip("/")))
            if not fname.startswith(HERE) or not os.path.isfile(fname) \
                    or fname.endswith(".py"):
                return self._send(404, "not found")
            ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            with open(fname, "rb") as f:
                self._send(200, f.read(), ctype)

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = hub.subscribe()
            try:
                self.wfile.write(f"retry: 1000\ndata: {link.status_line()}\n\n".encode())
                self.wfile.flush()
                last_ping = time.time()
                while True:
                    try:
                        line = q.get(timeout=1.0)
                        out = [f"data: {line}\n\n"]
                        # drain whatever else is queued, one write
                        while len(out) < 200:
                            try:
                                out.append(f"data: {q.get_nowait()}\n\n")
                            except queue.Empty:
                                break
                        self.wfile.write("".join(out).encode())
                        self.wfile.flush()
                    except queue.Empty:
                        pass
                    if time.time() - last_ping > 5:
                        self.wfile.write(f"data: {link.status_line()}\n\n".encode())
                        self.wfile.flush()
                        last_ping = time.time()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(q)
                self.close_connection = True

        def do_POST(self):
            if self.path.split("?", 1)[0] != "/cmd":
                return self._send(404, "not found")
            n = int(self.headers.get("Content-Length") or 0)
            cmd = self.rfile.read(n).decode("utf-8", "replace").strip()
            cmd = " ".join(cmd.split())  # single line, collapse whitespace
            if not cmd or cmd.split()[0] not in ALLOWED_CMDS:
                return self._send(400, json.dumps({"ok": False, "msg": "unknown command"}),
                                  "application/json")
            ok, msg = link.send(cmd)
            print(f"[bridge] cmd '{cmd}' -> {msg}", file=sys.stderr, flush=True)
            self._send(200 if ok else 503, json.dumps({"ok": ok, "msg": msg, "cmd": cmd}),
                       "application/json")

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--qnx-host", default="127.0.0.1")
    ap.add_argument("--qnx-port", type=int, default=7001)
    ap.add_argument("--http-host", default="127.0.0.1")
    ap.add_argument("--http-port", type=int, default=8080)
    a = ap.parse_args()

    hub = Hub()
    link = QnxLink(a.qnx_host, a.qnx_port, hub)
    threading.Thread(target=link.run, daemon=True).start()

    srv = ThreadingHTTPServer((a.http_host, a.http_port), make_handler(hub, link))
    srv.daemon_threads = True
    print(f"[bridge] dashboard on http://{a.http_host}:{a.http_port}  "
          f"(QNX telemd at {a.qnx_host}:{a.qnx_port})", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
