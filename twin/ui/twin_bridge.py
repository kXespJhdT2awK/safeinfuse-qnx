#!/usr/bin/env python3
"""TwinPump dashboard bridge (stdlib only).

Three TCP newline-JSON links, each auto-reconnecting:
  A = pump A telemd   (default 127.0.0.1:7001)
  B = pump B telemd   (default 127.0.0.1:7002)
  C = arbiter         (default 127.0.0.1:9600)

HTTP on http://127.0.0.1:8090
  GET  /              index.html (static files in this folder)
  GET  /events        SSE; every line is a JSON object with an added "src":"A|B|C"
                      (bridge status lines: {"type":"bridge","src":"A",...})
  GET  /status        JSON status of all three links
  POST /cmd/{A|B|C}   body = one text line, forwarded to that socket
  POST /vm/{freeze|resume|quit}/{A|B}
                      runs the configured shell command (QEMU monitor stop/cont)

telemd serves ONE TCP client at a time, so while this bridge runs, twin_bench.py
should talk through it (it does so automatically when /status answers).

Usage: python3 twin_bridge.py [--a-port 7001] [--b-port 7002] [--c-port 9600]
         [--http-port 8090] [--freeze-cmd TEMPLATE] [--resume-cmd TEMPLATE]
         [--vm-a qnxvm] [--vm-b qnxvm2]
TEMPLATE may contain {vm}; default uses ssh jumphost -> kvmhost -> QEMU monitor socket.
"""
import argparse
import json
import mimetypes
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULT_MON = ("ssh jumphost 'ssh kvmhost \"echo {verb} | socat - "
               "UNIX-CONNECT:/home/user/{vm}/output/mon.sock\"'")


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = set()

    def subscribe(self):
        q = queue.Queue(maxsize=5000)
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
                try:
                    q.get_nowait()
                    q.put_nowait(line)
                except Exception:
                    pass


def tag(line, src):
    """Insert "src" into a JSON object line without a full re-encode."""
    line = line.strip()
    if line.startswith("{"):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                obj["src"] = src
                return json.dumps(obj, separators=(",", ":"))
        except Exception:
            pass
    return json.dumps({"type": "raw", "src": src, "text": line})


class Link:
    def __init__(self, name, host, port, hub, silence_s=3.0):
        self.name, self.host, self.port, self.hub = name, host, port, hub
        self.silence_s = silence_s
        self.sock = None
        self.send_lock = threading.Lock()
        self.connected = False
        self.last_error = ""
        self.lines_rx = 0

    def status(self):
        return {"type": "bridge", "src": self.name, "connected": self.connected,
                "target": f"{self.host}:{self.port}", "error": self.last_error,
                "lines_rx": self.lines_rx}

    def _set(self, value, err=""):
        changed = value != self.connected or err != self.last_error
        self.connected, self.last_error = value, err
        if changed:
            self.hub.publish(json.dumps(self.status()))
            print(f"[bridge] {self.name} {'up' if value else 'down'} "
                  f"{self.host}:{self.port} {err}", file=sys.stderr, flush=True)

    def run(self):
        while True:
            try:
                s = socket.create_connection((self.host, self.port), timeout=1.0)
                s.settimeout(self.silence_s)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with self.send_lock:
                    self.sock = s
                buf = b""
                while True:
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        raise ConnectionError(f"no data for {self.silence_s:.0f} s")
                    if not chunk:
                        raise ConnectionError("closed by peer")
                    if not self.connected:
                        self._set(True)
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.decode("utf-8", "replace").strip()
                        if line:
                            self.lines_rx += 1
                            self.hub.publish(tag(line, self.name))
            except Exception as e:  # noqa: BLE001
                with self.send_lock:
                    if self.sock is not None:
                        try:
                            self.sock.close()
                        except Exception:
                            pass
                    self.sock = None
                self._set(False, str(e) or e.__class__.__name__)
                time.sleep(0.5)

    def send(self, cmd):
        with self.send_lock:
            if self.sock is None:
                return False, f"{self.name} not connected"
            try:
                self.sock.sendall((cmd + "\n").encode())
                return True, "sent"
            except Exception as e:  # noqa: BLE001
                return False, str(e)


def make_handler(hub, links, vmcfg):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if not self.path.startswith("/events"):
                sys.stderr.write("[http] " + (fmt % args) + "\n")

        def _send(self, code, body, ctype="application/json"):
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
                return self._send(200, json.dumps({k: l.status() for k, l in links.items()}))
            if path == "/":
                path = "/index.html"
            fname = os.path.normpath(os.path.join(HERE, path.lstrip("/")))
            if not fname.startswith(HERE) or not os.path.isfile(fname) or fname.endswith(".py"):
                return self._send(404, "not found", "text/plain")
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
                hello = "".join(f"data: {json.dumps(l.status())}\n\n" for l in links.values())
                self.wfile.write(("retry: 1000\n" + hello).encode())
                self.wfile.flush()
                last_ping = time.time()
                while True:
                    try:
                        out = [f"data: {q.get(timeout=1.0)}\n\n"]
                        while len(out) < 500:
                            try:
                                out.append(f"data: {q.get_nowait()}\n\n")
                            except queue.Empty:
                                break
                        self.wfile.write("".join(out).encode())
                        self.wfile.flush()
                    except queue.Empty:
                        pass
                    if time.time() - last_ping > 5:
                        hello = "".join(f"data: {json.dumps(l.status())}\n\n" for l in links.values())
                        self.wfile.write(hello.encode())
                        self.wfile.flush()
                        last_ping = time.time()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(q)
                self.close_connection = True

        def do_POST(self):
            parts = [p for p in self.path.split("?", 1)[0].split("/") if p]
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            if len(parts) == 2 and parts[0] == "cmd" and parts[1] in links:
                cmd = " ".join(body.split())
                if not cmd:
                    return self._send(400, json.dumps({"ok": False, "msg": "empty"}))
                ok, msg = links[parts[1]].send(cmd)
                print(f"[bridge] cmd {parts[1]} '{cmd}' -> {msg}", file=sys.stderr, flush=True)
                hub.publish(json.dumps({"type": "uicmd", "src": parts[1], "cmd": cmd,
                                        "ok": ok, "t_wall": time.time()}))
                return self._send(200 if ok else 503,
                                  json.dumps({"ok": ok, "msg": msg, "cmd": cmd}))
            if len(parts) == 3 and parts[0] == "vm" and parts[1] in ("freeze", "resume", "quit") \
                    and parts[2] in ("A", "B"):
                verb = {"freeze": "stop", "resume": "cont", "quit": "quit"}[parts[1]]
                tmpl = vmcfg[parts[1]]
                vm = vmcfg["vm"][parts[2]]
                cmd = tmpl.format(vm=vm, verb=verb)
                t0 = time.time()
                try:
                    r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                       timeout=vmcfg["timeout"])
                    ok, out = r.returncode == 0, (r.stdout + r.stderr).strip()[-300:]
                except subprocess.TimeoutExpired:
                    ok, out = False, "timeout"
                dt = (time.time() - t0) * 1000
                print(f"[bridge] vm {parts[1]} {parts[2]} ({vm}) rc_ok={ok} {dt:.0f} ms: {cmd}",
                      file=sys.stderr, flush=True)
                hub.publish(json.dumps({"type": "vm", "src": parts[2], "action": parts[1],
                                        "ok": ok, "ms": round(dt), "t_wall": t0, "out": out}))
                return self._send(200 if ok else 502, json.dumps(
                    {"ok": ok, "action": parts[1], "vm": vm, "ms": round(dt), "out": out}))
            return self._send(404, json.dumps({"ok": False, "msg": "not found"}))

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1", help="host of all three TCP endpoints")
    ap.add_argument("--a-port", type=int, default=7001)
    ap.add_argument("--b-port", type=int, default=7002)
    ap.add_argument("--c-port", type=int, default=9600)
    ap.add_argument("--http-host", default="127.0.0.1")
    ap.add_argument("--http-port", type=int, default=8090)
    ap.add_argument("--vm-a", default="qnxvm")
    ap.add_argument("--vm-b", default="qnxvm2")
    ap.add_argument("--freeze-cmd", default=DEFAULT_MON.replace("{verb}", "stop"),
                    help="shell template, {vm} substituted")
    ap.add_argument("--resume-cmd", default=DEFAULT_MON.replace("{verb}", "cont"),
                    help="shell template, {vm} substituted")
    ap.add_argument("--quit-cmd", default=DEFAULT_MON.replace("{verb}", "quit"),
                    help="power-loss shell template (QEMU monitor quit), {vm} substituted")
    ap.add_argument("--vm-timeout", type=float, default=10.0)
    a = ap.parse_args()

    hub = Hub()
    links = {"A": Link("A", a.host, a.a_port, hub),
             "B": Link("B", a.host, a.b_port, hub),
             "C": Link("C", a.host, a.c_port, hub)}
    for l in links.values():
        threading.Thread(target=l.run, daemon=True).start()
    vmcfg = {"freeze": a.freeze_cmd, "resume": a.resume_cmd, "quit": a.quit_cmd,
             "vm": {"A": a.vm_a, "B": a.vm_b}, "timeout": a.vm_timeout}

    srv = ThreadingHTTPServer((a.http_host, a.http_port), make_handler(hub, links, vmcfg))
    srv.daemon_threads = True
    print(f"[bridge] http://{a.http_host}:{a.http_port}  A:{a.a_port} B:{a.b_port} C:{a.c_port}",
          file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
