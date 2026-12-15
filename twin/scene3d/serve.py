#!/usr/bin/env python3
"""Static server for scene3d/ + same-origin proxy of the bridge's /events and /status.

The bridge (ui/twin_bridge.py) sends no CORS headers, so scene.html reads the SSE through
this proxy.  Usage: python3 serve.py [--port 8091] [--bridge http://127.0.0.1:8090]
Then open http://127.0.0.1:8091/studio.html   (or /scene.html?replay=replay_sample.jsonl)
"""
import argparse
import http.client
import os
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


class H(SimpleHTTPRequestHandler):
    bridge = "http://127.0.0.1:8090"

    def log_message(self, fmt, *args):
        if "/events" not in self.path:
            sys.stderr.write("[scene3d] " + (fmt % args) + "\n")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        p = self.path.split("?", 1)[0]
        if p in ("/events", "/status"):
            from urllib.parse import parse_qs
            q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            return self.proxy(p, (q.get("bridge") or [self.bridge])[0])
        return super().do_GET()

    def proxy(self, p, bridge):
        u = urlparse(bridge)
        try:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=10)
            c.request("GET", p)
            r = c.getresponse()
        except Exception as e:  # noqa: BLE001
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(("bridge unreachable: %s" % e).encode())
            return
        self.send_response(r.status)
        self.send_header("Content-Type", r.getheader("Content-Type", "text/plain"))
        self.end_headers()
        try:
            if c.sock:
                c.sock.settimeout(None)
            while True:
                chunk = r.read1(65536) if hasattr(r, "read1") else r.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            c.close()
            self.close_connection = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8091)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--bridge", default="http://127.0.0.1:8090")
    a = ap.parse_args()
    H.bridge = a.bridge
    srv = ThreadingHTTPServer((a.host, a.port), partial(H, directory=HERE))
    srv.daemon_threads = True
    print("[scene3d] http://%s:%d/studio.html  (bridge %s)" % (a.host, a.port, a.bridge), file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
