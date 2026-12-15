#!/usr/bin/env python3
"""Fake pump twinlink (SPEC v1) for testing arbiter.py without QNX.

Usage: fake_pump.py --id A --role ACTIVE [--host 127.0.0.1 --port 9500 --drug heparin --rate 100 --vtbi 50]
stdin commands (one per line):
  die | hang      controller stops (prog stalls, motor holds last cmd, network alive)
  revive          controller resumes
  freeze <ms>     whole VM frozen: nothing sent/received for <ms>, then resume with old state/epoch
  status          print state
  quit
stdout: JSON lines {"t": monotonic_s, "id", "ev", ...}
"""
import argparse
import collections
import json
import select
import socket
import sys
import threading
import time

PERIOD = 0.002
NOREPLY_S = 0.100


def kv(tokens):
    d = {}
    for t in tokens:
        if "=" in t:
            k, v = t.split("=", 1)
            d[k] = v
    return d


class FakePump(object):
    def __init__(self, a):
        self.id = a.id
        self.role = a.role
        self.epoch = 1 if a.role == "ACTIVE" else 0
        self.drug, self.rate, self.vtbi = a.drug, a.rate, a.vtbi
        self.motor = a.rate if a.role == "ACTIVE" else 0.0
        self.prog = 0
        self.seq = 0
        self.ctrl_alive = True
        self.failsilent = not a.no_failsilent
        self.addr = (a.host, a.port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.cmds = collections.deque()
        self.last_reply = time.monotonic()
        self.last_st = {}

    def log(self, ev, **kw):
        d = {"t": time.monotonic(), "id": self.id, "ev": ev, "role": self.role,
             "epoch": self.epoch, "motor": self.motor}
        d.update(kw)
        sys.stdout.write(json.dumps(d) + "\n")
        sys.stdout.flush()

    def send(self, s):
        try:
            self.sock.sendto(s.encode(), self.addr)
        except OSError:
            pass

    def send_hb(self):
        self.seq += 1
        cmd = self.motor if self.role == "ACTIVE" else 0.0
        self.send("HB id=%s epoch=%d seq=%d role=%s cmd=%.3f prog=%d drug=%s rate=%g vtbi=%g" % (
            self.id, self.epoch, self.seq, self.role, cmd, self.prog, self.drug, self.rate, self.vtbi))

    def on_st(self, d):
        self.last_reply = time.monotonic()
        self.last_st = d
        you = d.get("you")
        try:
            ep = int(d.get("epoch", "0"))
        except ValueError:
            ep = self.epoch
        if you == "FENCED":
            if self.role != "STANDBY" or self.motor != 0.0:
                self.role = "STANDBY"
                self.motor = 0.0
                self.epoch = ep
                self.log("fenced")
            self.epoch = ep
            return
        if self.role == "STANDBY":
            self.epoch = ep
            if you == "OWNER":
                o = d.get("order", "none:0:0").split(":")
                try:
                    if len(o) == 3 and float(o[1]) > 0:
                        self.drug, self.rate, self.vtbi = o[0], float(o[1]), float(o[2])
                except ValueError:
                    pass
                self.role = "ACTIVE"
                self.motor = self.rate
                self.log("takeover", order="%s:%g:%g" % (self.drug, self.rate, self.vtbi))
            elif d.get("owner_expired") == "1" and d.get("owner") not in (self.id, "none"):
                self.send("REQ id=%s epoch=%d" % (self.id, ep + 1))

    def handle_cmd(self, line, now):
        tok = line.split()
        if not tok:
            return 0.0
        c = tok[0]
        if c in ("die", "hang"):
            self.ctrl_alive = False
            self.log("ctrl_" + c)
        elif c == "revive":
            self.ctrl_alive = True
            self.log("ctrl_revive")
        elif c == "freeze":
            ms = float(tok[1]) if len(tok) > 1 else 300.0
            self.log("freeze", ms=ms)
            return ms / 1000.0
        elif c == "status":
            self.log("status", prog=self.prog, ctrl_alive=self.ctrl_alive, st=self.last_st)
        elif c == "quit":
            raise SystemExit(0)
        return 0.0

    def stdin_reader(self):
        for line in sys.stdin:
            self.cmds.append(line.strip())

    def run(self):
        threading.Thread(target=self.stdin_reader, daemon=True).start()
        self.log("start")
        nxt = time.monotonic()
        while True:
            now = time.monotonic()
            while self.cmds:
                fz = self.handle_cmd(self.cmds.popleft(), now)
                if fz > 0:
                    time.sleep(fz)           # VM frozen: nothing runs, guest clock paused
                    now = time.monotonic()
                    self.last_reply = now    # guest sees ~no elapsed time
                    nxt = now
                    self.log("resume")
            if now >= nxt:
                nxt += PERIOD
                if nxt < now:
                    nxt = now + PERIOD
                if self.ctrl_alive:
                    self.prog += 1
                self.send_hb()
                if (self.failsilent and self.role == "ACTIVE"
                        and now - self.last_reply > NOREPLY_S):
                    self.role = "STANDBY"
                    self.motor = 0.0
                    self.log("failsilent", noreply_ms=round((now - self.last_reply) * 1000.0, 1))
            r, _, _ = select.select([self.sock], [], [], max(0.0, nxt - time.monotonic()))
            if r:
                for _i in range(64):
                    try:
                        data = self.sock.recv(2048)
                    except (BlockingIOError, InterruptedError, OSError):
                        break
                    tok = data.decode("ascii", "replace").split()
                    if tok and tok[0] == "ST":
                        self.on_st(kv(tok[1:]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", required=True, choices=["A", "B"])
    ap.add_argument("--role", default="STANDBY", choices=["ACTIVE", "STANDBY"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9500)
    ap.add_argument("--drug", default="heparin")
    ap.add_argument("--rate", type=float, default=100.0)
    ap.add_argument("--vtbi", type=float, default=50.0)
    ap.add_argument("--no-failsilent", action="store_true")
    a = ap.parse_args()
    try:
        FakePump(a).run()
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
